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
    voice_timeline_ends_in_measure,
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
_PITCH_TOKEN_RE = re.compile(r"^([A-Ga-g])(##|bb|#|b)?([0-9])$")
VALID_NOTE_TYPES = {
    Fraction(4, 1): "whole",
    Fraction(2, 1): "half",
    Fraction(1, 1): "quarter",
    Fraction(1, 2): "eighth",
    Fraction(1, 4): "16th",
    Fraction(1, 8): "32nd",
    Fraction(1, 16): "64th",
}
DOTTED_NOTE_TYPES = {
    Fraction(6, 1): ("whole", 1),
    Fraction(3, 1): ("half", 1),
    Fraction(3, 2): ("quarter", 1),
    Fraction(3, 4): ("eighth", 1),
    Fraction(3, 8): ("16th", 1),
    Fraction(3, 16): ("32nd", 1),
}


def _parse_pitch_token(token: str) -> tuple[str, int, int]:
    m = _PITCH_TOKEN_RE.fullmatch(token.strip())
    if not m:
        raise ValueError(f"無效的音高字串：{token}（範例：C4、F#4、Ab4、Bb3）。")
    step = m.group(1).upper()
    acc = m.group(2) or ""
    alter = {"": 0, "#": 1, "##": 2, "b": -1, "bb": -2}[acc]
    octave = int(m.group(3))
    return step, alter, octave


_VALID_BEAM_VALUES = frozenset({"begin", "continue", "end", "forward hook", "backward hook"})
_VALID_STEM_VALUES = frozenset({"up", "down", "none", "double"})
_BEAM_LEVELS_BY_TYPE = {"eighth": 1, "16th": 2, "32nd": 3, "64th": 4}


def _parse_explicit_beams(spec: dict[str, Any], ev_idx: int) -> list[str] | None:
    """Parse optional explicit beam specification ('begin', 'begin,begin', ['begin','end'], or 'none')."""
    if "beams" in spec:
        raw = spec["beams"]
    elif "beam" in spec:
        raw = spec["beam"]
    else:
        return None
    if raw is None:
        return None
    if raw is False:
        return []
    if isinstance(raw, str):
        stripped = raw.strip().lower()
        if not stripped or stripped == "none":
            return []
        tokens = [tok.strip().lower() for tok in stripped.split(",") if tok.strip()]
    elif isinstance(raw, list):
        tokens = [str(tok).strip().lower() for tok in raw if str(tok).strip()]
    else:
        raise ValueError(f"after.events[{ev_idx}].beam 格式無效。")
    if len(tokens) > 4:
        raise ValueError(f"after.events[{ev_idx}].beam 最多支援 4 層連桿。")
    for tok in tokens:
        if tok not in _VALID_BEAM_VALUES:
            raise ValueError(f"after.events[{ev_idx}] 含不支援的連桿值：{tok}")
    return tokens


def _is_dyadic_fraction(value: Fraction) -> bool:
    return value.denominator > 0 and (value.denominator & (value.denominator - 1)) == 0


def _infer_written_type_and_dots(written_dur: Fraction) -> tuple[str | None, int]:
    if written_dur in VALID_NOTE_TYPES:
        return VALID_NOTE_TYPES[written_dur], 0
    if written_dur in DOTTED_NOTE_TYPES:
        return DOTTED_NOTE_TYPES[written_dur]
    return None, 0


def _resolve_tuplet_metadata_for_voice(parsed_events: list[dict[str, Any]]) -> None:
    """Resolve explicit and inferred 3:2 tuplet ratios, note types, and start/stop brackets."""
    # 1. Explicit time-modification on events: infer written <type>/<dot> from dur * actual / normal
    for meta in parsed_events:
        if meta["actual_notes"] is not None and meta["normal_notes"] is not None:
            if not meta["explicit_type"]:
                written = meta["dur"] * Fraction(meta["actual_notes"], meta["normal_notes"])
                nt, dt = _infer_written_type_and_dots(written)
                if nt is not None:
                    meta["note_type"] = nt
                    if not meta["explicit_dots"]:
                        meta["dots"] = dt

    # 2. Auto-infer closed 3:2 triplet runs (e.g. three 1/6-quarter 16th triplets or 1/3+1/6)
    idx = 0
    n = len(parsed_events)
    while idx < n:
        ev = parsed_events[idx]
        if ev["actual_notes"] is not None or _is_dyadic_fraction(ev["dur"]):
            idx += 1
            continue
        written_3_2 = ev["dur"] * Fraction(3, 2)
        nt_3_2, _ = _infer_written_type_and_dots(written_3_2)
        if nt_3_2 is None or not _is_dyadic_fraction(ev["onset"]):
            idx += 1
            continue

        group = [idx]
        g_start = ev["onset"]
        g_end = ev["onset"] + ev["dur"]
        j = idx + 1
        closed = False
        while j < n:
            nxt = parsed_events[j]
            if nxt["actual_notes"] is not None or nxt["onset"] != g_end:
                break
            nxt_written = nxt["dur"] * Fraction(3, 2)
            nxt_nt, _ = _infer_written_type_and_dots(nxt_written)
            if nxt_nt is None:
                break
            group.append(j)
            g_end = nxt["onset"] + nxt["dur"]
            j += 1
            if len(group) >= 2 and _is_dyadic_fraction(g_end) and _is_dyadic_fraction(g_end - g_start):
                closed = True
                break

        if closed:
            for pos, gi in enumerate(group):
                m = parsed_events[gi]
                m["actual_notes"] = 3
                m["normal_notes"] = 2
                if not m["tuplet_type"]:
                    if pos == 0:
                        m["tuplet_type"] = "start"
                    elif pos == len(group) - 1:
                        m["tuplet_type"] = "stop"
                if not m["explicit_type"]:
                    nt, dt = _infer_written_type_and_dots(m["dur"] * Fraction(3, 2))
                    if nt is not None:
                        m["note_type"] = nt
                        if not m["explicit_dots"]:
                            m["dots"] = dt
            idx = j
        else:
            idx += 1

    # 3. Fail closed if any non-dyadic duration still lacks time-modification
    for ev_idx, meta in enumerate(parsed_events):
        if not _is_dyadic_fraction(meta["dur"]) and meta["actual_notes"] is None:
            raise ValueError(
                f"after.events[{ev_idx}] 非二進位時值 {meta['dur']} 缺少連音比例（time-modification）；"
                "請補齊閉合的連音群組或在事件中明確指定 actual_notes 與 normal_notes。"
            )


def _compute_auto_beams(
    events_meta: list[dict[str, Any]],
    *,
    beats: int,
    beat_type: int,
) -> list[list[str]]:
    """Compute meter-aware MusicXML beam levels for consecutive short notes within each beat group."""
    result: list[list[str]] = [[] for _ in events_meta]
    if beat_type == 8 and beats >= 6 and beats % 3 == 0:
        group_len = Fraction(3, 2)  # Compound meter (6/8, 9/8, 12/8): dotted-quarter beat groups
    elif beat_type > 0:
        group_len = Fraction(4, beat_type)
    else:
        group_len = Fraction(1)

    runs: list[list[int]] = []
    cur_run: list[int] = []
    cur_group_idx: int | None = None

    for idx, meta in enumerate(events_meta):
        if meta["is_rest"] or meta["explicit_beams"] is not None:
            if cur_run:
                runs.append(cur_run)
                cur_run = []
                cur_group_idx = None
            continue
        max_lvl = _BEAM_LEVELS_BY_TYPE.get(meta["note_type"] or "", 0)
        onset: Fraction = meta["onset"]
        dur: Fraction = meta["dur"]
        g_idx = int(onset // group_len)
        fits_group = (onset + dur) <= (g_idx + 1) * group_len
        if max_lvl <= 0 or not fits_group:
            if cur_run:
                runs.append(cur_run)
                cur_run = []
                cur_group_idx = None
            continue

        if cur_run:
            prev = events_meta[cur_run[-1]]
            contiguous = (prev["onset"] + prev["dur"] == onset) and (prev["staff"] == meta["staff"])
            if contiguous and g_idx == cur_group_idx:
                cur_run.append(idx)
            else:
                runs.append(cur_run)
                cur_run = [idx]
                cur_group_idx = g_idx
        else:
            cur_run = [idx]
            cur_group_idx = g_idx

    if cur_run:
        runs.append(cur_run)

    for run in runs:
        if len(run) < 2:
            continue
        levels_in_run = [_BEAM_LEVELS_BY_TYPE[events_meta[i]["note_type"]] for i in run]
        for pos, ev_idx in enumerate(run):
            my_lvl = levels_in_run[pos]
            beams: list[str] = []
            # Level 1 spans the entire run
            if pos == 0:
                beams.append("begin")
            elif pos == len(run) - 1:
                beams.append("end")
            else:
                beams.append("continue")
            # Levels 2..my_lvl (16th / 32nd / 64th)
            for lvl in range(2, my_lvl + 1):
                prev_has = pos > 0 and levels_in_run[pos - 1] >= lvl
                next_has = pos < len(run) - 1 and levels_in_run[pos + 1] >= lvl
                if prev_has and next_has:
                    beams.append("continue")
                elif next_has:
                    beams.append("begin")
                elif prev_has:
                    beams.append("end")
                else:
                    beams.append("forward hook" if pos == 0 else "backward hook")
            result[ev_idx] = beams

    return result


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


def _octave_anchors(st, ns, staff):
    bar = st.element
    events, _ = extract_measure_events(bar, ns, st.divisions)
    anchors = {}
    positions = {el: i for i, el in enumerate(bar)}
    for event in events:
        if event.staff != staff or event.grace:
            continue
        if not event.chord:
            anchors.setdefault(event.onset, positions[event.element])
        end = event.onset + event.duration
        if end == st.expected_quarters:
            anchors[end] = positions[event.element] + 1
    return anchors


def _direction_offset_quarters(direction: ET.Element, ns: str, div: int) -> Fraction:
    raw = direction.findtext(ns + "offset")
    if raw is None or not raw.strip():
        return Fraction(0)
    try:
        return Fraction(raw.strip()) / max(1, div)
    except (ValueError, ZeroDivisionError):
        return Fraction(0)


def _set_direction_offset(direction: ET.Element, ns: str, ticks: int) -> None:
    """Set or remove <offset> in MusicXML DTD order (after direction-type, before footnote/level/voice/staff/sound)."""
    existing = direction.find(ns + "offset")
    if ticks == 0:
        if existing is not None:
            direction.remove(existing)
        return
    if existing is not None:
        existing.text = str(ticks)
        return
    off_el = ET.Element(ns + "offset")
    off_el.text = str(ticks)
    insert_idx = 0
    for idx, child in enumerate(list(direction)):
        _, local = split_ns(child.tag)
        if local == "direction-type":
            insert_idx = idx + 1
    direction.insert(insert_idx, off_el)


def _measure_direction_anchors(st, ns: str, staff: str | None) -> dict[Fraction, int]:
    """Map exact XML cursor times (note onsets and event ends) to child indices in bar."""
    bar = st.element
    events, _ = extract_measure_events(bar, ns, st.divisions)
    positions = {el: i for i, el in enumerate(bar)}
    onset_anchors: dict[Fraction, int] = {}
    end_anchors: dict[Fraction, int] = {}
    for event in events:
        if event.grace:
            continue
        if staff is not None and event.staff != staff:
            continue
        pos = positions[event.element]
        if not event.chord:
            onset_anchors.setdefault(event.onset, pos)
        end = event.onset + event.duration
        # Updating on chord notes as well ensures end_anchors points right after the last chord tone
        end_anchors[end] = pos + 1
    anchors = dict(end_anchors)
    anchors.update(onset_anchors)
    if st.expected_quarters in end_anchors:
        anchors[st.expected_quarters] = end_anchors[st.expected_quarters]
    return anchors


def _replace_octave_boundaries(st, ns, op):
    """Place directions at actual XML cursor positions, including before a backup."""
    bar = st.element
    staff = op.target.staff or "1"
    directions = []
    snapshot = []
    for direction in bar.findall(ns + "direction"):
        shifts = direction.findall(f"{ns}direction-type/{ns}octave-shift")
        if not shifts:
            continue
        if len(direction.findall(f"{ns}direction-type/*")) != 1 or direction.find(ns + "sound") is not None:
            raise ValueError("無法移除混合記號的八度線。")
        snapshot.append([direction.findtext(ns + "staff"), shifts[0].get("type"), shifts[0].get("number")])
        directions.append(direction)
    if snapshot != (op.before or {}).get("shifts"):
        raise ValueError("before.shifts 與原八度線不符。")
    boundaries = (op.after or {}).get("boundaries")
    if not isinstance(boundaries, list):
        raise ValueError("須提供 boundaries 清單。")
    for direction in directions:
        bar.remove(direction)
    anchors = _octave_anchors(st, ns, staff)
    previous = Fraction(-1)
    pending = []
    for pair in boundaries:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("八度線需指定 [拍位, 類型]。")
        onset = parse_fraction(str(pair[0]))
        kind = pair[1]
        if (kind not in ("up", "down", "stop") or onset not in anchors
                or not 0 <= onset <= st.expected_quarters or onset < previous
                or (onset == st.expected_quarters and kind != "stop")):
            raise ValueError("八度線須依序對齊譜表音符或小節終點。")
        previous = onset
        direction = ET.Element(ns + "direction")
        dt = ET.SubElement(direction, ns + "direction-type")
        ET.SubElement(dt, ns + "octave-shift", {"type": kind, "number": "1", "size": "8"})
        ET.SubElement(direction, ns + "staff").text = staff
        pending.append((anchors[onset], direction))
    for pos, direction in sorted(reversed(pending), key=lambda item: -item[0]):
        bar.insert(pos, direction)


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

    if op.op == "replace_octave_boundaries":
        _replace_octave_boundaries(st, ns, op)
        return touched_rhythm

    if op.op == "restore_printed_notation":
        mark = after.get("mark")
        if mark not in ("arpeggiate", "fermata"):
            raise ValueError("僅支援 arpeggiate 或 fermata。")
        events, _ = extract_measure_events(bar, ns, st.divisions)
        candidates = [e for e in events if e.staff == op.target.staff and e.midi_pitch is not None]
        if len(candidates) != (op.before or {}).get("note_count"):
            raise ValueError("譜表音符數與 before.note_count 不符。")
        if "voice" in op.target.model_fields_set and op.target.voice:
            candidates = [e for e in candidates if e.voice == op.target.voice]
        if op.target.onset_quarter is not None:
            onset = parse_fraction(op.target.onset_quarter)
            candidates = [e for e in candidates if e.onset == onset]
        idx = op.target.note_index or 0
        if idx >= len(candidates):
            raise ValueError("找不到演奏記號的目標音符。")
        note = candidates[idx].element
        if note.find(f"{ns}notations/{ns}{mark}") is not None:
            raise ValueError("目標記號已存在。")
        notations = note.find(ns + "notations")
        if notations is None:
            notations = ET.SubElement(note, ns + "notations")
        attrs = {}
        if "direction" in after:
            if mark != "arpeggiate" or after["direction"] not in ("up", "down"):
                raise ValueError("琶音方向須為 up 或 down。")
            attrs["direction"] = after["direction"]
        ET.SubElement(notations, ns + mark, attrs)
        return touched_rhythm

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

    if op.op == "replace_measure_voice":
        target_voice = str(op.target.voice or "1").strip()
        target_staff = str(op.target.staff or "1").strip()
        raw_events = after.get("events")
        if not isinstance(raw_events, list):
            raise ValueError("replace_measure_voice 的 after.events 必須為事件清單。")

        # Extract existing timeline events grouped per voice (keeping chord tones glued to root)
        direction_times = {}
        existing_events, effective_div = extract_measure_events(
            bar, ns, st.divisions, ordinal=m_ord, direction_times=direction_times
        )
        anchored: dict[ET.Element, tuple[Fraction, Fraction, bool]] = {}
        for d, eff_t in direction_times.items():
            is_oct = (
                d.find(f"{ns}direction-type/{ns}octave-shift") is not None
                and d.find(ns + "offset") is None
            )
            base_t = eff_t - _direction_offset_quarters(d, ns, effective_div)
            if is_oct or base_t > 0:
                anchored[d] = (base_t, eff_t, is_oct)
        before = op.before or {}
        existing_target_notes = [e for e in existing_events if e.voice == target_voice and not e.grace]
        if "note_count" in before and len(existing_target_notes) != int(before["note_count"]):
            staff_counts: dict[str, int] = {}
            for _ev in existing_target_notes:
                staff_counts[_ev.staff] = staff_counts.get(_ev.staff, 0) + 1
            cross_hint = ""
            if len(staff_counts) > 1:
                breakdown = "、".join(f"譜表 {s} 有 {c} 個" for s, c in sorted(staff_counts.items()))
                cross_hint = f"（跨譜表分佈：{breakdown}）"
            raise ValueError(
                f"before.note_count 不符：聲線 {target_voice} 實際有 {len(existing_target_notes)} 個音符／休止符{cross_hint}，"
                f"補丁預期 {before['note_count']}。"
            )
        if "event_count" in before:
            actual_ev_cnt = sum(1 for e in existing_target_notes if not e.chord)
            if actual_ev_cnt != int(before["event_count"]):
                raise ValueError(
                    f"before.event_count 不符：聲線 {target_voice} 實際有 {actual_ev_cnt} 個起拍事件，"
                    f"補丁預期 {before['event_count']}。"
                )
        if "total_quarters" in before:
            cur_totals = voice_durations_in_measure(bar, ns, st.divisions)
            actual_tot = cur_totals.get(target_voice, Fraction(0))
            if actual_tot != parse_fraction(before["total_quarters"]):
                raise ValueError(
                    f"before.total_quarters 不符：聲線 {target_voice} 實際為 {actual_tot} 拍，"
                    f"補丁預期 {before['total_quarters']}。"
                )

        # Build new event groups for target_voice: first parse metadata so tuplet inference & auto-beaming see the whole voice
        auto_beam = bool(after.get("auto_beam", True))
        parsed_events: list[dict[str, Any]] = []
        prev_end = Fraction(0)
        for ev_idx, spec in enumerate(raw_events):
            if not isinstance(spec, dict):
                raise ValueError(f"after.events[{ev_idx}] 必須為物件。")
            onset_q = parse_fraction(spec.get("onset", prev_end))
            if onset_q < 0:
                raise ValueError(f"after.events[{ev_idx}] 的 onset 不可小於 0。")
            if onset_q < prev_end:
                raise ValueError(
                    f"after.events[{ev_idx}] 的 onset={onset_q} 與前一事件結束時間 {prev_end} 重疊。"
                )
            if "dur" not in spec and "duration_quarter" not in spec:
                raise ValueError(f"after.events[{ev_idx}] 缺少 dur（或 duration_quarter）。")
            dur_q = parse_fraction(spec.get("dur", spec.get("duration_quarter")))
            if dur_q <= 0:
                raise ValueError(f"after.events[{ev_idx}] 時值必須大於 0。")
            raw_dur = dur_q * effective_div
            if raw_dur.denominator != 1:
                raise ValueError(
                    f"after.events[{ev_idx}] 時值 {dur_q} 無法以當前 divisions={effective_div} 精確表示。"
                )
            raw_onset_ticks = onset_q * effective_div
            if raw_onset_ticks.denominator != 1:
                raise ValueError(
                    f"after.events[{ev_idx}] onset={onset_q} 無法以當前 divisions={effective_div} 精確表示。"
                )
            ev_staff = str(spec.get("staff") or target_staff).strip()
            is_rest = bool(spec.get("rest", False))

            # Optional explicit tuplet ratio / bracket on event
            raw_actual = spec.get("actual_notes")
            raw_normal = spec.get("normal_notes")
            if (raw_actual is None) != (raw_normal is None):
                raise ValueError(f"after.events[{ev_idx}] 須同時提供 actual_notes 與 normal_notes。")
            actual_notes: int | None = None
            normal_notes: int | None = None
            if raw_actual is not None and raw_normal is not None:
                actual_notes = int(raw_actual)
                normal_notes = int(raw_normal)
                if not (2 <= actual_notes <= 16 and 1 <= normal_notes <= 16):
                    raise ValueError(
                        f"after.events[{ev_idx}] 連音比例超出範圍：{actual_notes}:{normal_notes}。"
                    )
            raw_tuplet = spec.get("tuplet_type", spec.get("tuplet"))
            tuplet_type = str(raw_tuplet or "").strip().lower()
            if tuplet_type and tuplet_type not in ("start", "stop"):
                raise ValueError(f"after.events[{ev_idx}] 無效的 tuplet_type：{tuplet_type}（須為 start 或 stop）。")

            # Infer note type and dots cleanly
            inferred_type, inferred_dots = _infer_written_type_and_dots(dur_q)
            explicit_type = "type" in spec and spec["type"] is not None
            explicit_dots = "dots" in spec and spec["dots"] is not None
            note_type = str(spec["type"]).strip() if explicit_type else inferred_type
            if note_type is not None and note_type not in VALID_MUSICXML_NOTE_TYPES:
                raise ValueError(f"不支援的音符時值類型：{note_type}")
            dots = int(spec["dots"]) if explicit_dots else (0 if explicit_type else inferred_dots)
            if not 0 <= dots <= 2:
                raise ValueError(f"dots 須介於 0 與 2：{dots}")
            tie_spec = str(spec.get("tie") or "").strip().lower()
            if tie_spec and tie_spec not in ("start", "stop", "both"):
                raise ValueError(f"無效的 tie 類型：{tie_spec}（須為 start/stop/both）。")
            staccato = bool(spec.get("staccato", False))

            print_object = spec.get("print_object", True)
            if not isinstance(print_object, bool):
                raise ValueError(f"after.events[{ev_idx}].print_object 須為布林值。")
            stem_spec = str(spec.get("stem") or "").strip().lower()
            if stem_spec and stem_spec not in _VALID_STEM_VALUES:
                raise ValueError(f"不支援的符幹方向：{stem_spec}（須為 up/down/none/double）。")
            explicit_beams = _parse_explicit_beams(spec, ev_idx)

            pitch_tokens: list[str] = []
            if not is_rest:
                if "pitches" in spec and spec["pitches"] is not None:
                    if not isinstance(spec["pitches"], list) or not spec["pitches"]:
                        raise ValueError(f"after.events[{ev_idx}].pitches 須為非空字串清單。")
                    pitch_tokens = [str(tok).strip() for tok in spec["pitches"]]
                elif "pitch" in spec and spec["pitch"] is not None:
                    pitch_tokens = [tok.strip() for tok in str(spec["pitch"]).split(",") if tok.strip()]
                if not pitch_tokens:
                    raise ValueError(f"after.events[{ev_idx}] 非休止符事件須提供 pitch 或 pitches。")

            pitch_ties = spec.get("pitch_ties", {})
            if not isinstance(pitch_ties, dict) or any(
                token not in pitch_tokens or state not in ("start", "stop", "both", "")
                for token, state in pitch_ties.items()
            ):
                raise ValueError("pitch_ties 須以該和弦的音名指定 start、stop、both 或空字串。")
            parsed_events.append(
                {
                    "onset": onset_q,
                    "dur": dur_q,
                    "raw_dur": raw_dur.numerator,
                    "staff": ev_staff,
                    "is_rest": is_rest,
                    "note_type": note_type,
                    "dots": dots,
                    "explicit_type": explicit_type,
                    "explicit_dots": explicit_dots,
                    "actual_notes": actual_notes,
                    "normal_notes": normal_notes,
                    "tuplet_type": tuplet_type,
                    "tie": tie_spec,
                    "pitch_ties": pitch_ties,
                    "staccato": staccato,
                    "print_object": print_object,
                    "stem": stem_spec,
                    "explicit_beams": explicit_beams,
                    "pitch_tokens": pitch_tokens,
                }
            )
            prev_end = onset_q + dur_q

        _resolve_tuplet_metadata_for_voice(parsed_events)

        auto_beams = (
            _compute_auto_beams(parsed_events, beats=st.beats, beat_type=st.beat_type)
            if auto_beam
            else [[] for _ in parsed_events]
        )

        # Build XML <note> elements in strict MusicXML DTD element order
        new_groups: list[tuple[Fraction, Fraction, str, list[ET.Element]]] = []
        for ev_idx, meta in enumerate(parsed_events):
            group_elems: list[ET.Element] = []
            ev_beams = meta["explicit_beams"] if meta["explicit_beams"] is not None else auto_beams[ev_idx]
            if meta["is_rest"]:
                n_el = ET.Element(ns + "note")
                if not meta["print_object"]:
                    n_el.set("print-object", "no")
                ET.SubElement(n_el, ns + "rest")
                ET.SubElement(n_el, ns + "duration").text = str(meta["raw_dur"])
                ET.SubElement(n_el, ns + "voice").text = target_voice
                if meta["note_type"]:
                    ET.SubElement(n_el, ns + "type").text = meta["note_type"]
                for _ in range(meta["dots"]):
                    ET.SubElement(n_el, ns + "dot")
                if meta["actual_notes"] is not None and meta["normal_notes"] is not None:
                    tm_el = ET.SubElement(n_el, ns + "time-modification")
                    ET.SubElement(tm_el, ns + "actual-notes").text = str(meta["actual_notes"])
                    ET.SubElement(tm_el, ns + "normal-notes").text = str(meta["normal_notes"])
                ET.SubElement(n_el, ns + "staff").text = meta["staff"]
                if meta["tuplet_type"]:
                    nots = ET.SubElement(n_el, ns + "notations")
                    ET.SubElement(nots, ns + "tuplet", {"type": meta["tuplet_type"]})
                group_elems.append(n_el)
            else:
                staccato = meta["staccato"]
                for p_idx, tok in enumerate(meta["pitch_tokens"]):
                    tie_spec = meta["pitch_ties"].get(tok, meta["tie"])
                    step, alter, octave = _parse_pitch_token(tok)
                    n_el = ET.Element(ns + "note")
                    if not meta["print_object"]:
                        n_el.set("print-object", "no")
                    if p_idx > 0:
                        ET.SubElement(n_el, ns + "chord")
                    p_el = ET.SubElement(n_el, ns + "pitch")
                    ET.SubElement(p_el, ns + "step").text = step
                    if alter != 0:
                        ET.SubElement(p_el, ns + "alter").text = str(alter)
                    ET.SubElement(p_el, ns + "octave").text = str(octave)
                    ET.SubElement(n_el, ns + "duration").text = str(meta["raw_dur"])
                    if tie_spec in ("stop", "both"):
                        ET.SubElement(n_el, ns + "tie", {"type": "stop"})
                    if tie_spec in ("start", "both"):
                        ET.SubElement(n_el, ns + "tie", {"type": "start"})
                    ET.SubElement(n_el, ns + "voice").text = target_voice
                    if meta["note_type"]:
                        ET.SubElement(n_el, ns + "type").text = meta["note_type"]
                    for _ in range(meta["dots"]):
                        ET.SubElement(n_el, ns + "dot")
                    if meta["actual_notes"] is not None and meta["normal_notes"] is not None:
                        tm_el = ET.SubElement(n_el, ns + "time-modification")
                        ET.SubElement(tm_el, ns + "actual-notes").text = str(meta["actual_notes"])
                        ET.SubElement(tm_el, ns + "normal-notes").text = str(meta["normal_notes"])
                    if meta["stem"]:
                        ET.SubElement(n_el, ns + "stem").text = meta["stem"]
                    ET.SubElement(n_el, ns + "staff").text = meta["staff"]
                    if p_idx == 0 and ev_beams:
                        for b_lvl, b_val in enumerate(ev_beams, 1):
                            b_el = ET.SubElement(n_el, ns + "beam", {"number": str(b_lvl)})
                            b_el.text = b_val
                    has_tuplet_mark = bool(meta["tuplet_type"]) and p_idx == 0
                    if tie_spec or has_tuplet_mark or (staccato and p_idx == 0):
                        nots = ET.SubElement(n_el, ns + "notations")
                        if tie_spec in ("stop", "both"):
                            ET.SubElement(nots, ns + "tied", {"type": "stop"})
                        if tie_spec in ("start", "both"):
                            ET.SubElement(nots, ns + "tied", {"type": "start"})
                        if has_tuplet_mark:
                            ET.SubElement(nots, ns + "tuplet", {"type": meta["tuplet_type"]})
                        if staccato and p_idx == 0:
                            arts = ET.SubElement(nots, ns + "articulations")
                            ET.SubElement(arts, ns + "staccato")
                    group_elems.append(n_el)

            new_groups.append((meta["onset"], meta["dur"], meta["staff"], group_elems))

        # Group untouched voices preserving their original <note> elements & onsets
        voice_groups: dict[str, list[tuple[Fraction, Fraction, str, list[ET.Element]]]] = {}
        for ev in existing_events:
            if ev.voice == target_voice:
                continue
            v_list = voice_groups.setdefault(ev.voice, [])
            if ev.chord and v_list and v_list[-1][0] == ev.onset:
                v_list[-1][3].append(ev.element)
            else:
                v_list.append((ev.onset, Fraction(0) if ev.grace else ev.duration, ev.staff, [ev.element]))

        if new_groups:
            voice_groups[target_voice] = new_groups

        # Preserve non-voice elements in place: leading elements before notes, trailing right barlines after notes
        leading: list[ET.Element] = []
        trailing: list[ET.Element] = []
        for child in list(bar):
            _, local = split_ns(child.tag)
            if child in anchored or local in ("note", "backup", "forward"):
                continue
            if local == "barline" and (child.attrib.get("location") or "right") != "left":
                trailing.append(child)
            else:
                leading.append(child)

        # Rebuild measure children with exact <backup>/<forward> timeline alignment
        rebuilt: list[ET.Element] = list(leading)
        cursor = Fraction(0)
        sorted_voices = sorted(voice_groups.keys(), key=lambda v: (int(v) if v.isdigit() else 999, v))
        for v_idx, v_name in enumerate(sorted_voices):
            if v_idx > 0 and cursor > 0:
                bk_ticks = cursor * effective_div
                if bk_ticks.denominator != 1:
                    raise ValueError(f"無法以 divisions={effective_div} 精確重建 backup（{cursor} 拍）。")
                bk = ET.Element(ns + "backup")
                ET.SubElement(bk, ns + "duration").text = str(bk_ticks.numerator)
                rebuilt.append(bk)
                cursor = Fraction(0)

            for onset_q, dur_q, ev_staff, elems in voice_groups[v_name]:
                if onset_q > cursor:
                    fw_ticks = (onset_q - cursor) * effective_div
                    if fw_ticks.denominator != 1:
                        raise ValueError(
                            f"無法以 divisions={effective_div} 精確重建 forward（{onset_q - cursor} 拍）。"
                        )
                    fw = ET.Element(ns + "forward")
                    ET.SubElement(fw, ns + "duration").text = str(fw_ticks.numerator)
                    ET.SubElement(fw, ns + "voice").text = v_name
                    ET.SubElement(fw, ns + "staff").text = ev_staff
                    rebuilt.append(fw)
                    cursor = onset_q
                elif onset_q < cursor:
                    bk_ticks = (cursor - onset_q) * effective_div
                    if bk_ticks.denominator != 1:
                        raise ValueError(
                            f"無法以 divisions={effective_div} 精確重建 backup（{cursor - onset_q} 拍）。"
                        )
                    bk = ET.Element(ns + "backup")
                    ET.SubElement(bk, ns + "duration").text = str(bk_ticks.numerator)
                    rebuilt.append(bk)
                    cursor = onset_q
                rebuilt.extend(elems)
                cursor += dur_q

        rebuilt.extend(trailing)
        bar[:] = rebuilt
        for direction, (base_t, eff_t, is_oct) in reversed(list(anchored.items())):
            staff = (direction.findtext(ns + "staff") or "1").strip()
            if is_oct:
                pos = _octave_anchors(st, ns, staff).get(base_t)
                if pos is None:
                    raise ValueError("重建聲部後找不到原八度線拍位，請先移除並於重建後還原。")
                bar.insert(pos, direction)
                continue
            staff_anchors = _measure_direction_anchors(st, ns, staff)
            pos = staff_anchors.get(base_t)
            if pos is None:
                any_anchors = _measure_direction_anchors(st, ns, None)
                pos = any_anchors.get(base_t)
                if pos is None:
                    candidates = [(t, p) for t, p in staff_anchors.items() if t <= base_t]
                    if not candidates:
                        candidates = [(t, p) for t, p in any_anchors.items() if t <= base_t]
                    if candidates:
                        anchor_t, pos = max(candidates, key=lambda item: item[0])
                    else:
                        anchor_t = Fraction(0)
                        pos = len(leading)
                    delta_ticks = (eff_t - anchor_t) * effective_div
                    if delta_ticks.denominator == 1:
                        _set_direction_offset(direction, ns, delta_ticks.numerator)
            bar.insert(pos, direction)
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
            insert_idx = len(bar)
            for idx, child in enumerate(list(bar)):
                _, local = split_ns(child.tag)
                if local == "barline" and (child.attrib.get("location") or "right") != "left":
                    insert_idx = idx
                    break
            bar.insert(insert_idx, direction)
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

    if op.op == "remove_spurious_marks":
        from collections import Counter

        before = op.before or {}
        after = op.after or {}
        if not any(k in before for k in ("dynamics", "ornaments", "holds", "fermatas")):
            raise ValueError(
                "remove_spurious_marks 須在 before 至少鎖定 dynamics、ornaments 或 holds（fermatas）之一。"
            )

        # Collect current marks in this measure
        actual_dynamics: list[str] = []
        for d_el in bar.findall(ns + "direction"):
            for dt in d_el.findall(ns + "direction-type"):
                for dyn in dt.findall(ns + "dynamics"):
                    for mark_el in dyn:
                        actual_dynamics.append(split_ns(mark_el.tag)[1])

        actual_ornaments: list[str] = []
        actual_holds = 0
        for note_el in bar.findall(ns + "note"):
            for nots in note_el.findall(ns + "notations"):
                for orn in nots.findall(ns + "ornaments"):
                    for orn_child in orn:
                        actual_ornaments.append(split_ns(orn_child.tag)[1])
                actual_holds += len(nots.findall(ns + "fermata"))
        for bl in bar.findall(ns + "barline"):
            actual_holds += len(bl.findall(ns + "fermata"))

        # Verify optimistic before locks
        if "dynamics" in before:
            exp_dyn = [str(x).strip() for x in before["dynamics"]] if isinstance(before["dynamics"], list) else None
            if exp_dyn is None or Counter(actual_dynamics) != Counter(exp_dyn):
                raise ValueError(
                    f"第 {m_ord} 小節 before.dynamics 不符：實際為 {sorted(actual_dynamics)}，補丁預期 {sorted(exp_dyn or [])}。"
                )
        if "ornaments" in before:
            exp_orn = [str(x).strip() for x in before["ornaments"]] if isinstance(before["ornaments"], list) else None
            if exp_orn is None or Counter(actual_ornaments) != Counter(exp_orn):
                raise ValueError(
                    f"第 {m_ord} 小節 before.ornaments 不符：實際為 {sorted(actual_ornaments)}，補丁預期 {sorted(exp_orn or [])}。"
                )
        if "holds" in before or "fermatas" in before:
            raw_h = before.get("holds", before.get("fermatas"))
            if isinstance(raw_h, bool) or not isinstance(raw_h, int) or raw_h != actual_holds:
                raise ValueError(
                    f"第 {m_ord} 小節 before.holds 不符：實際有 {actual_holds} 個延長記號，補丁預期 {raw_h}。"
                )

        # 1. Prune dynamics if keep_dynamics specified (or remove_dynamics=True)
        if "keep_dynamics" in after or after.get("remove_dynamics"):
            raw_keep = after.get("keep_dynamics", [])
            if not isinstance(raw_keep, list):
                raise ValueError("after.keep_dynamics 須為力度字串清單。")
            keep_dyn_counter = Counter(str(x).strip() for x in raw_keep if str(x).strip())
            for d_el in list(bar.findall(ns + "direction")):
                removed_dyn_in_dir = False
                kept_dyn_in_dir = False
                for dt in list(d_el.findall(ns + "direction-type")):
                    for dyn in list(dt.findall(ns + "dynamics")):
                        for mark_el in list(dyn):
                            m_name = split_ns(mark_el.tag)[1]
                            if keep_dyn_counter[m_name] > 0:
                                keep_dyn_counter[m_name] -= 1
                                kept_dyn_in_dir = True
                            else:
                                dyn.remove(mark_el)
                                removed_dyn_in_dir = True
                        if len(dyn) == 0:
                            dt.remove(dyn)
                    if len(dt) == 0:
                        d_el.remove(dt)
                if removed_dyn_in_dir and not kept_dyn_in_dir:
                    for snd in list(d_el.findall(ns + "sound")):
                        if "dynamics" in snd.attrib:
                            del snd.attrib["dynamics"]
                            if not snd.attrib and len(snd) == 0:
                                d_el.remove(snd)
                if not d_el.findall(ns + "direction-type") and not d_el.findall(ns + "sound"):
                    bar.remove(d_el)

        # 2. Prune ornaments (defaults to removing all ornaments locked in before.ornaments unless keep_ornaments given)
        if "keep_ornaments" in after or after.get("remove_ornaments") or (before.get("ornaments")):
            raw_keep_orn = after.get("keep_ornaments", [])
            if not isinstance(raw_keep_orn, list):
                raise ValueError("after.keep_ornaments 須為裝飾音字串清單。")
            keep_orn_counter = Counter(str(x).strip() for x in raw_keep_orn if str(x).strip())
            for note_el in bar.findall(ns + "note"):
                for nots in list(note_el.findall(ns + "notations")):
                    for orn in list(nots.findall(ns + "ornaments")):
                        for orn_child in list(orn):
                            o_name = split_ns(orn_child.tag)[1]
                            if keep_orn_counter[o_name] > 0:
                                keep_orn_counter[o_name] -= 1
                            else:
                                orn.remove(orn_child)
                        if len(orn) == 0:
                            nots.remove(orn)
                    if len(nots) == 0:
                        note_el.remove(nots)

        # 3. Prune fermatas / holds (defaults to removing all holds locked in before.holds unless keep_holds given)
        has_before_holds = ("holds" in before and int(before["holds"]) > 0) or (
            "fermatas" in before and int(before["fermatas"]) > 0
        )
        if "keep_holds" in after or "keep_fermatas" in after or after.get("remove_holds") or has_before_holds:
            keep_holds = int(after.get("keep_holds", after.get("keep_fermatas", 0)))
            if keep_holds < 0:
                raise ValueError("after.keep_holds 不可小於 0。")
            kept_so_far = 0
            for note_el in bar.findall(ns + "note"):
                for nots in list(note_el.findall(ns + "notations")):
                    for ferm in list(nots.findall(ns + "fermata")):
                        if kept_so_far < keep_holds:
                            kept_so_far += 1
                        else:
                            nots.remove(ferm)
                    if len(nots) == 0:
                        note_el.remove(nots)
            for bl in list(bar.findall(ns + "barline")):
                for ferm in list(bl.findall(ns + "fermata")):
                    if kept_so_far < keep_holds:
                        kept_so_far += 1
                    else:
                        bl.remove(ferm)
                if len(bl) == 0:
                    bar.remove(bl)

        return touched_rhythm

    raise ValueError(f"未實作的操作：{op.op}")


def apply_patch_bytes(
    score_bytes: bytes,
    raw_patch: dict,
    *,
    pdf_path: Path | None = None,
    reference_path: Path | None = None,
    require_reference_binding: bool = False,
    audit_report_sha256: str | None = None,
    accepted_base_sha256s: set[str] | None = None,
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
    allowed_bases = {base_sha.lower()} | {s.lower() for s in (accepted_base_sha256s or set())}
    if patch.bindings.base_musicxml_sha256.lower() not in allowed_bases:
        errors.append("base_musicxml_sha256 與目前 MusicXML 不符（補丁屬於舊版本）。")
    if patch.bindings.pdf_sha256 and pdf_path is not None:
        if patch.bindings.pdf_sha256.lower() != sha256_file(pdf_path).lower():
            errors.append("pdf_sha256 與原始 PDF 不符。")
    if reference_path is not None:
        if patch.bindings.reference_sha256:
            if patch.bindings.reference_sha256.lower() != sha256_file(reference_path).lower():
                errors.append("reference_sha256 與指定的對照／盲讀檔不符（可能使用了舊版讀譜）。")
        elif require_reference_binding:
            errors.append("已指定 --reference 對照檔，但補丁缺少 bindings.reference_sha256 雜湊綁定。")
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

    # 2b. Guard against duplicate replace_measure_voice targeting the same (measure, voice)
    seen_voice_replaces: dict[tuple[int, str], str] = {}
    for op in to_apply:
        if op.op == "replace_measure_voice":
            v_key = (op.target.measure, str(op.target.voice or "1").strip())
            if v_key in seen_voice_replaces:
                prev_id = seen_voice_replaces[v_key]
                errors.append(
                    f"[{op.id}] 同份補丁重複以 replace_measure_voice 覆寫第 {v_key[0]} 小節聲線 {v_key[1]}"
                    f"（前次操作：{prev_id}）；若該聲線跨譜表，請合併為單一操作並在各事件指定 staff，避免後者靜默覆寫前者。"
                )
            else:
                seen_voice_replaces[v_key] = op.id

    if errors:
        return None, PatchApplyReport(
            status="rejected",
            patch_sha256=patch_sha,
            base_musicxml_sha256=base_sha,
            errors=errors,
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
            ends = voice_timeline_ends_in_measure(st.element, ns, st.divisions)
            events, _ = extract_measure_events(st.element, ns, st.divisions, ordinal=m_ord)
            min_onsets: dict[str, Fraction] = {}
            for ev in events:
                if ev.grace:
                    continue
                prev_min = min_onsets.get(ev.voice)
                if prev_min is None or ev.onset < prev_min:
                    min_onsets[ev.voice] = ev.onset
            expected = st.expected_quarters
            for voice in sorted(set(totals) | set(ends)):
                total = totals.get(voice, Fraction(0))
                end_pos = ends.get(voice, Fraction(0))
                if total > expected or end_pos > expected:
                    errors.append(
                        f"小節 {m_ord} 聲線 {voice} 套用補丁後總拍數為 {total}（時間軸終點 {end_pos} 拍），"
                        f"超過拍號 {st.beats}/{st.beat_type}（預期 {expected} 拍）。"
                    )
                    continue
                # Full-bar voices without forward gaps must conserve exact measure duration;
                # secondary voices starting partway via <forward> are valid as long as end_pos <= expected.
                has_forward_offset = min_onsets.get(voice, Fraction(0)) > 0 or end_pos > total
                if not has_forward_offset and total != expected:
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
