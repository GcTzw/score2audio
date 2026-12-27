"""Validated, atomic, guardrailed declarative patch engine (score2audio-patch-v1 & legacy tempo-patch-v1)."""
from __future__ import annotations

import copy
from fractions import Fraction
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from pydantic import ValidationError

from score2audio.audit.rules import inspect_quality, inspect_unprinted_dynamics
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import (
    PatchApplyReport,
    PatchAuthor,
    PatchBindings,
    PatchOperation,
    PatchTarget,
    ScorePatchV1,
)
from score2audio.workspace import read_json_limited, sha256_bytes, sha256_file
from score2audio.xml_score import (
    NoteEvent,
    extract_measure_events,
    get_measures,
    iter_measure_states,
    parse_fraction,
    read_score_bytes,
    serialize_score,
    split_ns,
    voice_durations_in_measure,
)

LEGACY_TEMPO_SCHEMA = "score2audio-tempo-patch-v1"
VALID_STEPS = frozenset("ABCDEFG")
VALID_DYNAMICS = frozenset(
    {"ppp", "pp", "p", "mp", "mf", "f", "ff", "fff", "fp", "sf", "sfz", "fz", "rfz"}
)
VALID_ARTICULATIONS = frozenset({"staccato", "accent", "tenuto", "strong-accent", "staccatissimo"})
VALID_BEAT_UNITS = frozenset({"whole", "half", "quarter", "eighth", "16th", "32nd", "64th"})
VALID_MUSICXML_NOTE_TYPES = frozenset(
    {"maxima", "long", "breve", "whole", "half", "quarter", "eighth", "16th", "32nd", "64th", "128th", "256th"}
)
_ENDING_NUM_RE = re.compile(r"^[1-9][0-9]*(?:,\s*[1-9][0-9]*)*$")
VALID_NOTE_TYPES = {
    Fraction(4, 1): "whole",
    Fraction(2, 1): "half",
    Fraction(1, 1): "quarter",
    Fraction(1, 2): "eighth",
    Fraction(1, 4): "16th",
    Fraction(1, 8): "32nd",
    Fraction(1, 16): "64th",
}


def has_tempo_in_measure(bar: ET.Element, ns: str) -> bool:
    return bool(
        bar.findall(f".//{ns}metronome")
        or any("tempo" in s.attrib for s in bar.findall(f".//{ns}sound"))
    )


def safe_tempo_positions(bar: ET.Element, ns: str, inherited_divisions: int) -> dict[Fraction, int]:
    """Stable tempo insertion anchors in the forward-moving first XML voice only."""
    d = inherited_divisions
    t = Fraction(0)
    begun = False
    candidates: dict[Fraction, int] = {}
    for i, e in enumerate(bar):
        _, kind = split_ns(e.tag)
        if kind == "attributes" and e.find(ns + "divisions") is not None:
            if begun:
                return {}
            d = int(e.findtext(ns + "divisions") or "0")
            if not 0 < d <= 16384:
                return {}
        elif kind == "backup":
            break
        elif kind in ("note", "forward"):
            if not begun:
                candidates[Fraction(0)] = i
            begun = True
            if kind == "note" and (
                e.find(ns + "chord") is not None or e.find(ns + "grace") is not None
            ):
                continue
            dur = int(e.findtext(ns + "duration", "0") or "0")
            if dur < 0 or d <= 0:
                return {}
            if (
                kind == "note"
                and e.find(ns + "pitch") is not None
                and (e.findtext(ns + "staff") or "1") == "1"
                and t <= 32
            ):
                candidates.setdefault(t, i)
            t += Fraction(dur, d)
    return candidates


def approved_tempo_candidates(reference: dict, measure_count: int) -> dict[int, int]:
    if reference.get("schema") != "score2audio-review-v2":
        raise Score2AudioError(ExitCode.INPUT_ERROR, "速度修正需要向量速度對照資料（score2audio-review-v2）。")
    pages = reference.get("pages", [])
    if (
        not isinstance(pages, list)
        or any(
            not isinstance(p, list) or any(type(v) is not int or v < 0 for v in p)
            for p in pages
        )
        or sum(map(len, pages)) != measure_count
    ):
        raise Score2AudioError(ExitCode.INPUT_ERROR, "原譜與辨識譜小節數不一致；不能靠序號套用。")
    result: dict[int, int | None] = {}
    for item in reference.get("tempoCandidates", []):
        if not isinstance(item, dict):
            continue
        i, b = item.get("ordinal"), item.get("quarterBpm")
        if type(i) is not int or type(b) is not int or not 1 <= i <= measure_count or not 15 <= b <= 300:
            continue
        result[i] = None if i in result else b
    return {k: v for k, v in result.items() if v is not None}


def parse_patch_document(
    raw: dict,
    *,
    score_bytes: bytes,
    pdf_path: Path | None = None,
    reference_path: Path | None = None,
) -> tuple[ScorePatchV1, bool]:
    """Parse either score2audio-patch-v1 or legacy score2audio-tempo-patch-v1 (returns (patch, is_legacy))."""
    if raw.get("schema") == LEGACY_TEMPO_SCHEMA:
        return _convert_legacy_tempo_patch(raw, score_bytes=score_bytes, pdf_path=pdf_path, reference_path=reference_path), True
    try:
        patch = ScorePatchV1.model_validate(raw)
    except ValidationError as exc:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"補丁格式驗證失敗：{exc}") from exc
    return patch, False


def _convert_legacy_tempo_patch(
    raw: dict,
    *,
    score_bytes: bytes,
    pdf_path: Path | None,
    reference_path: Path | None,
) -> ScorePatchV1:
    """Strictly validate and convert a legacy v0.3 score2audio-tempo-patch-v1 into ScorePatchV1."""
    if pdf_path is None or reference_path is None:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "舊版速度修正單需要提供 --pdf 與 --reference。")
    ref = read_json_limited(reference_path, max_bytes=1_024_000)
    score_hash = sha256_bytes(score_bytes)
    pdf_hash = sha256_file(pdf_path)
    ref_hash = sha256_file(reference_path)
    if raw.get("musicxmlSha256") != score_hash:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "這張修正單不是給這一版 MusicXML。")
    if raw.get("pdfSha256") != pdf_hash or raw.get("pdfSha256") != str(ref.get("sourceSha256", "")).lower():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "修正單、PDF 與對照檔不符。")
    if raw.get("referenceSha256") != ref_hash:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "修正單使用的向量對照檔已變更。")

    root, ns, measure_count = read_score_bytes(score_bytes)
    bars = get_measures(root, ns)
    approved = approved_tempo_candidates(ref, measure_count)

    ops_raw = raw.get("operations")
    if not isinstance(ops_raw, list) or not 0 < len(ops_raw) <= 64:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "修正單須含 1–64 個實際變更。")

    seen: set[int] = set()
    converted: list[PatchOperation] = []
    for idx, op in enumerate(ops_raw, 1):
        if not isinstance(op, dict) or set(op.keys()) != {
            "ordinal",
            "quarterBpm",
            "offsetNumerator",
            "offsetDenominator",
        }:
            raise Score2AudioError(ExitCode.INPUT_ERROR, "不支援這個修正項目。")
        ordinal = op["ordinal"]
        bpm = op["quarterBpm"]
        num = op["offsetNumerator"]
        den = op["offsetDenominator"]
        if (
            any(type(v) is not int for v in (ordinal, bpm, num, den))
            or ordinal in seen
            or not 0 <= num <= 524288
            or not 1 <= den <= 16384
            or not 1 <= ordinal <= len(bars)
        ):
            raise Score2AudioError(ExitCode.INPUT_ERROR, "小節、速度或起拍值無效，或同一小節被重複指定。")
        if approved.get(ordinal) != bpm or has_tempo_in_measure(bars[ordinal - 1], ns):
            raise Score2AudioError(ExitCode.INPUT_ERROR, f"第 {ordinal} 小節已有速度記號，或速度值沒有原譜對照依據。")
        seen.add(ordinal)
        offset = Fraction(num, den)
        converted.append(
            PatchOperation(
                id=f"legacy-tempo-{idx:03d}",
                op="set_tempo",
                target=PatchTarget(measure=ordinal, onset_quarter=str(offset)),
                after={"beat_unit": "quarter", "bpm": bpm},
                confidence=1.0,
                evidence=f"Legacy tempo-patch-v1 approved tempo candidate ♩={bpm} at offset {offset}",
            )
        )
    return ScorePatchV1(
        author=PatchAuthor(kind="human", pass_name="legacy_tempo_patch"),
        bindings=PatchBindings(
            pdf_sha256=pdf_hash,
            base_musicxml_sha256=score_hash,
            reference_sha256=ref_hash,
        ),
        operations=converted,
    )


def _find_target_note(
    measure: ET.Element,
    ns: str,
    divisions: int,
    target: PatchTarget,
) -> NoteEvent:
    events, _ = extract_measure_events(measure, ns, divisions, ordinal=target.measure)
    onset = parse_fraction(target.onset_quarter) if target.onset_quarter is not None else None
    matches = [
        e
        for e in events
        if (target.staff is None or e.staff == target.staff)
        and (target.voice is None or e.voice == target.voice)
        and (onset is None or e.onset == onset)
    ]
    idx = target.note_index if target.note_index is not None else 0
    if not matches or idx >= len(matches):
        raise ValueError(
            f"找不到目標音符（measure={target.measure}, staff={target.staff}, voice={target.voice}, onset={target.onset_quarter}, index={idx}）。"
        )
    return matches[idx]


def _check_before_pitch(ev: NoteEvent, before: dict | None) -> None:
    if not before:
        raise ValueError("修改音高必須提供 before 樂觀鎖以防錯位修改。")
    if ev.step != str(before.get("step", "")).upper():
        raise ValueError(f"before.step 不符：實際 {ev.step}，補丁預期 {before.get('step')}。")
    if ev.alter != int(before.get("alter", 0)):
        raise ValueError(f"before.alter 不符：實際 {ev.alter}，補丁預期 {before.get('alter', 0)}。")
    if ev.octave != int(before.get("octave")):
        raise ValueError(f"before.octave 不符：實際 {ev.octave}，補丁預期 {before.get('octave')}。")


def _apply_single_op(
    root: ET.Element,
    ns: str,
    op: PatchOperation,
    *,
    strict_tempo_anchors: bool = False,
) -> set[int]:
    """Apply one validated operation in-place on `root`. Returns set of touched measure ordinals."""
    states = iter_measure_states(root, ns)
    m_ord = op.target.measure
    if not 1 <= m_ord <= len(states):
        raise ValueError(f"小節序號超出範圍：{m_ord}（全曲 {len(states)} 小節）。")
    st = states[m_ord - 1]
    bar = st.element
    after = op.after or {}
    touched_rhythm: set[int] = set()

    if op.op == "set_tempo":
        bpm = after.get("bpm") or after.get("quarterBpm")
        if type(bpm) is not int or not 15 <= bpm <= 600:
            raise ValueError(f"速度值無效：{bpm}（須為 15–600 的整數）。")
        if has_tempo_in_measure(bar, ns) and not after.get("overwrite_existing", False):
            raise ValueError(f"第 {m_ord} 小節已有速度記號，預設不允許覆寫。")
        onset = parse_fraction(op.target.onset_quarter or "0")
        anchors = safe_tempo_positions(bar, ns, st.divisions)
        where = anchors.get(onset)
        if where is None:
            if strict_tempo_anchors:
                raise ValueError(f"第 {m_ord} 小節的拍點 {onset} 不是安全的插入位置。")
            # Fallback to measure start only if onset == 0
            if onset != 0:
                raise ValueError(f"第 {m_ord} 小節的拍點 {onset} 不是安全的插入位置。")
            where = 0
            for idx_el, child in enumerate(bar):
                if split_ns(child.tag)[1] in ("print", "attributes"):
                    where = idx_el + 1
        beat_unit = str(after.get("beat_unit", "quarter")).strip()
        if beat_unit not in VALID_BEAT_UNITS:
            raise ValueError(f"不支援的拍值單位 beat_unit：{beat_unit}")
        direction = ET.Element(ns + "direction", {"placement": "above"})
        dt = ET.SubElement(direction, ns + "direction-type")
        metro = ET.SubElement(dt, ns + "metronome")
        ET.SubElement(metro, ns + "beat-unit").text = beat_unit
        ET.SubElement(metro, ns + "per-minute").text = str(bpm)
        ET.SubElement(direction, ns + "sound", {"tempo": str(bpm)})
        bar.insert(where, direction)
        return touched_rhythm

    if op.op == "set_note_pitch":
        ev = _find_target_note(bar, ns, st.divisions, op.target)
        _check_before_pitch(ev, op.before)
        step = str(after.get("step", "")).upper()
        if step not in VALID_STEPS:
            raise ValueError(f"無效的音名 step：{step}")
        alter = int(after.get("alter", 0))
        if alter not in (-2, -1, 0, 1, 2):
            raise ValueError(f"無效的升降記號 alter：{alter}")
        octave = int(after.get("octave"))
        if not 0 <= octave <= 9:
            raise ValueError(f"無效的八度 octave：{octave}")
        pitch_el = ev.element.find(ns + "pitch")
        if pitch_el is None:
            raise ValueError("目標元素沒有 <pitch>。")
        step_el = pitch_el.find(ns + "step")
        if step_el is None:
            step_el = ET.SubElement(pitch_el, ns + "step")
        step_el.text = step
        alter_el = pitch_el.find(ns + "alter")
        if alter == 0:
            if alter_el is not None:
                pitch_el.remove(alter_el)
        else:
            if alter_el is None:
                alter_el = ET.Element(ns + "alter")
                pitch_el.insert(1, alter_el)
            alter_el.text = str(alter)
        oct_el = pitch_el.find(ns + "octave")
        if oct_el is None:
            oct_el = ET.SubElement(pitch_el, ns + "octave")
        oct_el.text = str(octave)
        return touched_rhythm

    if op.op == "set_note_duration":
        ev = _find_target_note(bar, ns, st.divisions, op.target)
        if op.before and "duration_quarter" in op.before:
            if ev.duration != parse_fraction(op.before["duration_quarter"]):
                raise ValueError(f"before.duration_quarter 不符：實際 {ev.duration}。")
        new_q = parse_fraction(after["duration_quarter"])
        if new_q <= 0:
            raise ValueError("時值必須大於 0。")
        raw_dur = new_q * st.divisions
        if raw_dur.denominator != 1:
            raise ValueError(f"新時值 {new_q} 無法以當前 divisions={st.divisions} 精確表示。")
        dur_el = ev.element.find(ns + "duration")
        if dur_el is None:
            dur_el = ET.SubElement(ev.element, ns + "duration")
        dur_el.text = str(raw_dur.numerator)
        if "type" in after:
            note_type_str = str(after["type"]).strip()
            if note_type_str not in VALID_MUSICXML_NOTE_TYPES:
                raise ValueError(f"不支援的音符時值類型：{note_type_str}")
            t_el = ev.element.find(ns + "type")
            if t_el is None:
                t_el = ET.SubElement(ev.element, ns + "type")
            t_el.text = note_type_str
        elif new_q in VALID_NOTE_TYPES:
            t_el = ev.element.find(ns + "type")
            if t_el is not None:
                t_el.text = VALID_NOTE_TYPES[new_q]
        touched_rhythm.add(m_ord)
        return touched_rhythm

    if op.op == "add_note_or_rest":
        dur_q = parse_fraction(after["duration_quarter"])
        if dur_q <= 0:
            raise ValueError("新增音符／休止符時值必須大於 0。")
        raw_dur = dur_q * st.divisions
        if raw_dur.denominator != 1:
            raise ValueError(f"時值 {dur_q} 無法以 divisions={st.divisions} 精確表示。")
        note = ET.Element(ns + "note")
        if after.get("chord"):
            ET.SubElement(note, ns + "chord")
        if after.get("rest"):
            ET.SubElement(note, ns + "rest")
        else:
            step = str(after.get("step", "")).upper()
            if step not in VALID_STEPS:
                raise ValueError(f"無效的音名：{step}")
            octave = int(after["octave"])
            if not 0 <= octave <= 9:
                raise ValueError(f"無效的八度 octave：{octave}")
            alter = int(after.get("alter", 0))
            if alter not in (-2, -1, 0, 1, 2):
                raise ValueError(f"無效的升降記號 alter：{alter}")
            p = ET.SubElement(note, ns + "pitch")
            ET.SubElement(p, ns + "step").text = step
            if alter != 0:
                ET.SubElement(p, ns + "alter").text = str(alter)
            ET.SubElement(p, ns + "octave").text = str(octave)
        ET.SubElement(note, ns + "duration").text = str(raw_dur.numerator)
        ET.SubElement(note, ns + "voice").text = str(op.target.voice or "1")
        note_type = after.get("type") or VALID_NOTE_TYPES.get(dur_q)
        if note_type:
            note_type_str = str(note_type).strip()
            if note_type_str not in VALID_MUSICXML_NOTE_TYPES:
                raise ValueError(f"不支援的音符時值類型：{note_type_str}")
            ET.SubElement(note, ns + "type").text = note_type_str
        ET.SubElement(note, ns + "staff").text = str(op.target.staff or "1")
        bar.append(note)
        touched_rhythm.add(m_ord)
        return touched_rhythm

    if op.op == "remove_note_or_rest":
        ev = _find_target_note(bar, ns, st.divisions, op.target)
        if op.before and "step" in op.before:
            _check_before_pitch(ev, op.before)
        bar.remove(ev.element)
        touched_rhythm.add(m_ord)
        return touched_rhythm

    if op.op == "set_tuplet_group":
        actual = int(after["actual_notes"])
        normal = int(after["normal_notes"])
        if not (2 <= actual <= 15 and 1 <= normal <= 15):
            raise ValueError("連音群比例不合理。")
        ev = _find_target_note(bar, ns, st.divisions, op.target)
        tm = ev.element.find(ns + "time-modification")
        if after.get("clear", False):
            if tm is not None:
                ev.element.remove(tm)
        else:
            if tm is None:
                tm = ET.SubElement(ev.element, ns + "time-modification")
            for tag_name, val in (("actual-notes", actual), ("normal-notes", normal)):
                sub = tm.find(ns + tag_name)
                if sub is None:
                    sub = ET.SubElement(tm, ns + tag_name)
                sub.text = str(val)
        if "tuplet_type" in after:
            tt = str(after["tuplet_type"])
            if tt not in ("start", "stop"):
                raise ValueError("tuplet_type 必須為 start 或 stop。")
            nots = ev.element.find(ns + "notations")
            if nots is None:
                nots = ET.SubElement(ev.element, ns + "notations")
            ET.SubElement(nots, ns + "tuplet", {"type": tt})
        touched_rhythm.add(m_ord)
        return touched_rhythm

    if op.op == "set_key_signature":
        fifths = int(after["fifths"])
        if not -7 <= fifths <= 7:
            raise ValueError("調號 fifths 須介於 -7 與 7。")
        attr = bar.find(ns + "attributes")
        if attr is None:
            attr = ET.Element(ns + "attributes")
            bar.insert(0, attr)
        key_el = attr.find(ns + "key")
        if key_el is None:
            key_el = ET.SubElement(attr, ns + "key")
        f_el = key_el.find(ns + "fifths")
        if f_el is None:
            f_el = ET.SubElement(key_el, ns + "fifths")
        f_el.text = str(fifths)
        return touched_rhythm

    if op.op == "set_time_signature":
        beats = int(after["beats"])
        beat_type = int(after["beat_type"])
        if not (1 <= beats <= 32 and beat_type in (1, 2, 4, 8, 16, 32)):
            raise ValueError(f"無效的拍號：{beats}/{beat_type}")
        attr = bar.find(ns + "attributes")
        if attr is None:
            attr = ET.Element(ns + "attributes")
            bar.insert(0, attr)
        time_el = attr.find(ns + "time")
        if time_el is None:
            time_el = ET.SubElement(attr, ns + "time")
        for tag_name, val in (("beats", beats), ("beat-type", beat_type)):
            sub = time_el.find(ns + tag_name)
            if sub is None:
                sub = ET.SubElement(time_el, ns + tag_name)
            sub.text = str(val)
        return touched_rhythm

    if op.op == "set_clef":
        sign = str(after["sign"]).upper()
        line = int(after["line"])
        if sign not in ("G", "F", "C") or not 1 <= line <= 5:
            raise ValueError(f"無效的譜號：{sign} line={line}")
        staff_num = str(op.target.staff or "1")
        attr = bar.find(ns + "attributes")
        if attr is None:
            attr = ET.Element(ns + "attributes")
            bar.insert(0, attr)
        clef_el = next((c for c in attr.findall(ns + "clef") if c.attrib.get("number", "1") == staff_num), None)
        if clef_el is None:
            clef_el = ET.SubElement(attr, ns + "clef", {"number": staff_num})
        for tag_name, val in (("sign", sign), ("line", str(line))):
            sub = clef_el.find(ns + tag_name)
            if sub is None:
                sub = ET.SubElement(clef_el, ns + tag_name)
            sub.text = val
        return touched_rhythm

    if op.op == "set_octave_shift":
        shift_type = str(after["type"])
        if shift_type not in ("up", "down", "stop"):
            raise ValueError("octave-shift type 須為 up / down / stop。")
        size = int(after.get("size", 8))
        if size not in (8, 15):
            raise ValueError("octave-shift size 須為 8 或 15。")
        direction = ET.Element(ns + "direction")
        dt = ET.SubElement(direction, ns + "direction-type")
        attrs = {"type": shift_type, "size": str(size)}
        if "number" in after:
            num_val = int(after["number"])
            if not 1 <= num_val <= 8:
                raise ValueError("octave-shift number 須介於 1 與 8。")
            attrs["number"] = str(num_val)
        ET.SubElement(dt, ns + "octave-shift", attrs)
        ET.SubElement(direction, ns + "staff").text = str(op.target.staff or "1")
        if shift_type == "stop":
            bar.append(direction)
        else:
            bar.insert(0, direction)
        return touched_rhythm

    if op.op == "set_dynamic":
        mark = str(after["mark"]).lower().strip()
        if mark not in VALID_DYNAMICS:
            raise ValueError(f"不支援的力度記號：{mark}")
        if after.get("print_object") == "no":
            raise ValueError("禁止寫入譜面未印出的隱藏力度覆寫。")
        direction = ET.Element(ns + "direction", {"placement": "below"})
        dt = ET.SubElement(direction, ns + "direction-type")
        dyn = ET.SubElement(dt, ns + "dynamics")
        ET.SubElement(dyn, ns + mark)
        ET.SubElement(direction, ns + "staff").text = str(op.target.staff or "1")
        bar.insert(0, direction)
        return touched_rhythm

    if op.op == "set_pedal":
        ptype = str(after["type"])
        if ptype not in ("start", "stop", "change", "continue"):
            raise ValueError(f"無效的踏板型別：{ptype}")
        direction = ET.Element(ns + "direction", {"placement": "below"})
        dt = ET.SubElement(direction, ns + "direction-type")
        ET.SubElement(dt, ns + "pedal", {"type": ptype, "line": "yes"})
        ET.SubElement(direction, ns + "staff").text = str(op.target.staff or "2")
        if ptype == "stop":
            bar.append(direction)
        else:
            bar.insert(0, direction)
        return touched_rhythm

    if op.op == "set_articulation":
        art = str(after["mark"]).lower().strip()
        if art not in VALID_ARTICULATIONS:
            raise ValueError(f"不支援的奏法記號：{art}")
        ev = _find_target_note(bar, ns, st.divisions, op.target)
        nots = ev.element.find(ns + "notations")
        if nots is None:
            nots = ET.SubElement(ev.element, ns + "notations")
        arts = nots.find(ns + "articulations")
        if arts is None:
            arts = ET.SubElement(nots, ns + "articulations")
        ET.SubElement(arts, ns + art)
        return touched_rhythm

    if op.op == "set_repeat_or_ending":
        before = op.before or {}
        loc = str(after.get("location") or before.get("location") or "right").strip()
        if loc not in ("left", "right"):
            raise ValueError("barline location 須為 left 或 right。")

        action = str(after.get("action") or "").strip().lower()
        remove_ending = bool(after.get("remove_ending", False)) or (
            action == "remove" and ("ending_number" in before or "ending_type" in before)
        )
        remove_repeat = bool(after.get("remove_repeat", False)) or (
            action == "remove" and "repeat" in before
        )

        if remove_ending or remove_repeat:
            matching_barlines = [
                bl for bl in bar.findall(ns + "barline") if (bl.attrib.get("location") or "right") == loc
            ]
            if not matching_barlines:
                raise ValueError(f"第 {m_ord} 小節的 {loc} 小節線找不到可移除的反覆或房號標記。")

            removed_any = False
            if remove_ending:
                exp_num = str(before["ending_number"]).strip() if "ending_number" in before else None
                exp_type = str(before["ending_type"]).strip() if "ending_type" in before else None
                found_ending = False
                for bl in matching_barlines:
                    for end_el in list(bl.findall(ns + "ending")):
                        cur_num = (end_el.attrib.get("number") or "").strip()
                        cur_type = (end_el.attrib.get("type") or "").strip()
                        if exp_num is not None and cur_num != exp_num:
                            continue
                        if exp_type is not None and cur_type != exp_type:
                            continue
                        bl.remove(end_el)
                        found_ending = True
                        removed_any = True
                if not found_ending:
                    raise ValueError(
                        f"第 {m_ord} 小節（{loc}）找不到符合 before 鎖定的房號標記"
                        f"（number={exp_num or '*'}, type={exp_type or '*'}）。"
                    )

            if remove_repeat:
                exp_rep = str(before["repeat"]).strip() if "repeat" in before else None
                found_rep = False
                for bl in matching_barlines:
                    for rep_el in list(bl.findall(ns + "repeat")):
                        cur_dir = (rep_el.attrib.get("direction") or "").strip()
                        if exp_rep is not None and cur_dir != exp_rep:
                            continue
                        bl.remove(rep_el)
                        found_rep = True
                        removed_any = True
                if not found_rep:
                    raise ValueError(
                        f"第 {m_ord} 小節（{loc}）找不到符合 before 鎖定的反覆標記（direction={exp_rep or '*'}）。"
                    )

            if not removed_any:
                raise ValueError("移除操作未變更任何小節線標記。")

            # Clean up barline container only if empty or carrying solely a regular bar-style;
            # preserve light-heavy final barlines, fermatas, or other notations.
            for bl in matching_barlines:
                children = list(bl)
                if not children or (
                    len(children) == 1
                    and split_ns(children[0].tag)[1] == "bar-style"
                    and (children[0].text or "").strip().lower() == "regular"
                ):
                    bar.remove(bl)
            return touched_rhythm

        if "repeat" not in after and "ending_number" not in after:
            raise ValueError("set_repeat_or_ending 須指定 repeat、ending_number，或 remove_ending/remove_repeat。")

        barline = ET.Element(ns + "barline", {"location": loc})
        if "repeat" in after:
            rep_dir = str(after["repeat"])
            if rep_dir not in ("forward", "backward"):
                raise ValueError("repeat direction 須為 forward 或 backward。")
            ET.SubElement(barline, ns + "repeat", {"direction": rep_dir})
        if "ending_number" in after:
            e_type = str(after.get("ending_type", "start"))
            if e_type not in ("start", "stop", "discontinue"):
                raise ValueError("ending_type 須為 start / stop / discontinue。")
            e_num = str(after["ending_number"]).strip()
            if not _ENDING_NUM_RE.fullmatch(e_num):
                raise ValueError(f"無效的反覆房號 ending_number：{e_num}")
            ET.SubElement(barline, ns + "ending", {"number": e_num, "type": e_type})
        if loc == "left":
            bar.insert(0, barline)
        else:
            bar.append(barline)
        return touched_rhythm

    raise ValueError(f"未實作的操作：{op.op}")


def apply_patch_bytes(
    score_bytes: bytes,
    raw_patch: dict,
    *,
    pdf_path: Path | None = None,
    reference_path: Path | None = None,
    audit_report_sha256: str | None = None,
    min_confidence: float = 0.85,
    require_human: bool = False,
    enforce_duration_conservation: bool = True,
) -> tuple[bytes | None, PatchApplyReport]:
    """Validate and atomically apply a declarative patch to MusicXML bytes."""
    base_sha = sha256_bytes(score_bytes)
    try:
        patch_sha = sha256_bytes(
            json.dumps(raw_patch, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        )
    except (TypeError, ValueError) as exc:
        return None, PatchApplyReport(
            status="rejected",
            patch_sha256="invalid",
            base_musicxml_sha256=base_sha,
            errors=[f"補丁包含無效 JSON 數值：{exc}"],
        )

    try:
        patch, is_legacy = parse_patch_document(
            raw_patch,
            score_bytes=score_bytes,
            pdf_path=pdf_path,
            reference_path=reference_path,
        )
    except Score2AudioError as exc:
        return None, PatchApplyReport(
            status="rejected",
            patch_sha256=patch_sha,
            base_musicxml_sha256=base_sha,
            errors=[exc.message],
        )

    errors: list[str] = []

    # 1. Verify cryptographic bindings
    if patch.bindings.base_musicxml_sha256.lower() != base_sha.lower():
        errors.append("base_musicxml_sha256 與目前 MusicXML 不符（補丁屬於舊版本）。")
    if patch.bindings.pdf_sha256 and pdf_path is not None:
        if patch.bindings.pdf_sha256.lower() != sha256_file(pdf_path).lower():
            errors.append("pdf_sha256 與原始 PDF 不符。")
    if patch.bindings.reference_sha256 and reference_path is not None:
        if patch.bindings.reference_sha256.lower() != sha256_file(reference_path).lower():
            errors.append("reference_sha256 與向量對照檔不符。")
    if patch.bindings.audit_report_sha256 and audit_report_sha256 is not None:
        if patch.bindings.audit_report_sha256.lower() != audit_report_sha256.lower():
            errors.append("audit_report_sha256 與最新稽核報告不符。")

    if errors:
        return None, PatchApplyReport(
            status="rejected",
            patch_sha256=patch_sha,
            base_musicxml_sha256=base_sha,
            errors=errors,
            questions_for_human=patch.questions_for_human,
        )

    # 2. Split operations by confidence / human-approval gate
    to_apply: list[PatchOperation] = []
    deferred: list[PatchOperation] = []
    for op in patch.operations:
        if require_human or op.confidence < min_confidence:
            deferred.append(op)
        else:
            to_apply.append(op)

    if not to_apply:
        return None, PatchApplyReport(
            status="deferred_to_human",
            patch_sha256=patch_sha,
            base_musicxml_sha256=base_sha,
            deferred_operation_ids=[o.id for o in deferred],
            questions_for_human=patch.questions_for_human,
        )

    # 3. Apply atomically on a deep copy
    root, ns, _ = read_score_bytes(score_bytes)
    working = copy.deepcopy(root)
    pre_octave_errors = {
        (i.code, i.measure_ordinal, i.staff)
        for i in inspect_quality(working, ns).issues
        if i.code in ("OCTAVE_NO_STOP", "OCTAVE_NO_START")
    }
    touched_rhythm_measures: set[int] = set()

    for op in to_apply:
        try:
            touched = _apply_single_op(working, ns, op, strict_tempo_anchors=is_legacy)
            touched_rhythm_measures.update(touched)
        except (ValueError, KeyError, TypeError, Score2AudioError) as exc:
            errors.append(f"[{op.id}] {exc}")

    # 4. Post-application structural invariants
    if not errors and enforce_duration_conservation and touched_rhythm_measures:
        states = iter_measure_states(working, ns)
        for m_ord in sorted(touched_rhythm_measures):
            st = states[m_ord - 1]
            if st.implicit:
                continue
            totals = voice_durations_in_measure(st.element, ns, st.divisions)
            expected = st.expected_quarters
            for voice, total in totals.items():
                if total != expected:
                    errors.append(
                        f"小節 {m_ord} 聲線 {voice} 套用補丁後總拍數為 {total}，違反拍號 {st.beats}/{st.beat_type}（預期 {expected} 拍）。"
                    )

    if not errors:
        post_octave_errors = {
            (i.code, i.measure_ordinal, i.staff)
            for i in inspect_quality(working, ns).issues
            if i.code in ("OCTAVE_NO_STOP", "OCTAVE_NO_START")
        }
        newly_broken_octaves = post_octave_errors - pre_octave_errors
        if newly_broken_octaves:
            errors.append(f"套用補丁後產生未配對的八度記號：{sorted(newly_broken_octaves)}")

        if inspect_unprinted_dynamics(working, ns) and any(o.op == "set_dynamic" for o in to_apply):
            errors.append("套用補丁後出現未印出的隱藏力度覆寫。")

    if errors:
        return None, PatchApplyReport(
            status="rejected",
            patch_sha256=patch_sha,
            base_musicxml_sha256=base_sha,
            errors=errors,
            deferred_operation_ids=[o.id for o in deferred],
            questions_for_human=patch.questions_for_human,
        )

    out_bytes = serialize_score(working, ns)
    # Final roundtrip sanity check
    read_score_bytes(out_bytes)
    out_sha = sha256_bytes(out_bytes)
    return out_bytes, PatchApplyReport(
        status="applied",
        patch_sha256=patch_sha,
        base_musicxml_sha256=base_sha,
        output_musicxml_sha256=out_sha,
        applied_operation_ids=[o.id for o in to_apply],
        deferred_operation_ids=[o.id for o in deferred],
        questions_for_human=patch.questions_for_human,
    )
