"""Deterministic MusicXML audit rules (Quality + Rhythm + v2 structural guardrails)."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
import math
from pathlib import Path
from xml.etree import ElementTree as ET

from score2audio.models import Issue
from score2audio.workspace import _reject_json_constant, sha256_file
from score2audio.xml_score import (
    _STEP_TO_SEMITONE,
    _safe_int_duration,
    _safe_positive_divisions,
    extract_measure_events,
    get_measures,
    iter_measure_states,
    split_ns,
    voice_durations_in_measure,
    voice_timeline_ends_in_measure,
)

MAX_REFERENCE_BYTES = 1024 * 1024


def _equals_bpm(text: str | None, bpm: int) -> bool:
    if text is None:
        return False
    try:
        return Decimal(text.strip()) == Decimal(bpm)
    except InvalidOperation:
        return False


def unique_merged_pairs(src: list[int], observed: list[int]) -> list[tuple[int, int]] | None:
    """Return merged measure candidates only if every count is explained by one unique monotonic pairing."""
    m, n = len(src), len(observed)
    diff = m - n
    if diff < 1 or diff > 16 or n > 4096:
        return None
    paths = [[0] * (diff + 1) for _ in range(n + 1)]
    paths[n][diff] = 1
    for j in range(n - 1, -1, -1):
        for d in range(diff + 1):
            i = j + d
            count = paths[j + 1][d] if src[i] == observed[j] else 0
            if d < diff and src[i] > 0 and src[i + 1] > 0 and src[i] + src[i + 1] == observed[j]:
                count += paths[j + 1][d + 1]
            paths[j][d] = min(2, count)
    if paths[0][0] != 1:
        return None
    delta = 0
    result: list[tuple[int, int]] = []
    for j in range(n):
        i = j + delta
        if src[i] == observed[j] and paths[j + 1][delta] == 1:
            continue
        result.append((i, j))
        delta += 1
    return result


def inspect_rhythm(root: ET.Element, ns: str) -> tuple[bool, list[Issue]]:
    """Detect tuplets needing MIDI preflight and emit narrow TUPLET_SCOPE_REVIEW advisories."""
    advisories: list[Issue] = []
    needs = any(True for _ in root.iter(ns + "time-modification")) or any(
        True for _ in root.iter(ns + "tuplet")
    )
    if not needs:
        return False, advisories

    page = 1
    for ordinal, m in enumerate(get_measures(root, ns), 1):
        if ordinal > 1 and any(p.attrib.get("new-page") == "yes" for p in m.findall(ns + "print")):
            page += 1
        label = m.attrib.get("number", "?")
        groups: dict[tuple[str, str], list[ET.Element]] = {}
        for n in m.findall(ns + "note"):
            if (
                n.find(ns + "chord") is not None
                or n.find(ns + "grace") is not None
                or n.attrib.get("print-object") == "no"
            ):
                continue
            staff = n.findtext(ns + "staff") or "1"
            voice = n.findtext(ns + "voice") or "1"
            groups.setdefault((staff, voice), []).append(n)

        for (staff, voice), notes in groups.items():
            elems = []
            for n in notes:
                tm = n.find(ns + "time-modification")
                ratio: tuple[int, int] | None = None
                has_normal_type = False
                if tm is not None:
                    has_normal_type = tm.find(ns + "normal-type") is not None
                    try:
                        ac = int(tm.findtext(ns + "actual-notes") or "")
                        no = int(tm.findtext(ns + "normal-notes") or "")
                        ratio = (ac, no)
                    except ValueError:
                        ratio = None
                marks = [
                    t
                    for nots in n.findall(ns + "notations")
                    for t in nots.findall(ns + "tuplet")
                ]
                elems.append(
                    {
                        "ratio": ratio,
                        "start": any(t.attrib.get("type") == "start" for t in marks),
                        "stop": any(t.attrib.get("type") == "stop" for t in marks),
                        "type": n.findtext(ns + "type") or "",
                        "dots": len(n.findall(ns + "dot")),
                        "has_normal_type": has_normal_type,
                    }
                )

            for i in range(len(elems) - 1):
                prev = elems[i]
                if not prev["stop"] or prev["ratio"] != (3, 2):
                    continue
                j = i + 1
                while (
                    j < len(elems)
                    and elems[j]["ratio"] == prev["ratio"]
                    and not elems[j]["start"]
                    and not elems[j]["stop"]
                ):
                    j += 1
                run_len = j - i - 1
                if run_len < 1 or run_len % 3 == 0:
                    continue
                first = elems[i + 1]
                if not first["type"]:
                    continue
                if any(
                    x["type"] != first["type"]
                    or x["dots"] != first["dots"]
                    or x["has_normal_type"]
                    for x in elems[i + 1 : j]
                ):
                    continue
                advisories.append(
                    Issue(
                        code="TUPLET_SCOPE_REVIEW",
                        severity="advisory",
                        measure=label,
                        measure_ordinal=ordinal,
                        page=page,
                        staff=staff,
                        voice=voice,
                        detail=(
                            f"第 {ordinal} 個小節，譜表 {staff}／聲線 {voice}："
                            f"三連音標記已結束，後面仍接 {run_len} 個同形音保留 3:2；"
                            "請對照原譜分組。這不是自動修正。"
                        ),
                    )
                )
    return True, advisories


def inspect_unprinted_dynamics(root: ET.Element, ns: str) -> list[Issue]:
    """Detect hidden/unprinted dynamic overrides (e.g. sound@dynamics without printed <dynamics>)."""
    issues: list[Issue] = []
    states = iter_measure_states(root, ns)
    for st in states:
        for e in st.element:
            _, local = split_ns(e.tag)
            if local == "direction" and any("dynamics" in s.attrib for s in e.findall(ns + "sound")):
                has_printed = any(
                    split_ns(child.tag)[1] == "dynamics"
                    and child.attrib.get("print-object") != "no"
                    and len(child) > 0
                    for dt in e.findall(ns + "direction-type")
                    if dt.attrib.get("print-object") != "no"
                    for child in dt
                )
                if e.attrib.get("print-object") == "no" or not has_printed:
                    issues.append(
                        Issue(
                            code="UNPRINTED_DYNAMIC_OVERRIDE",
                            severity="warning",
                            measure=st.number,
                            measure_ordinal=st.ordinal,
                            page=st.page,
                            detail=f"第 {st.ordinal} 個小節含譜面未印出的隱藏力度覆寫。",
                        )
                    )
            elif (local == "sound" and "dynamics" in e.attrib) or (
                local == "note" and "dynamics" in e.attrib
            ):
                issues.append(
                    Issue(
                        code="UNPRINTED_DYNAMIC_OVERRIDE",
                        severity="warning",
                        measure=st.number,
                        measure_ordinal=st.ordinal,
                        page=st.page,
                        detail=f"第 {st.ordinal} 個小節含未印出的力度屬性覆寫。",
                    )
                )
    return issues


def inspect_measure_underfills(root: ET.Element, ns: str) -> list[Issue]:
    """Review short interior bars only when a simple meter is explicit."""
    states = iter_measure_states(root, ns)
    issues = []
    metered = False
    for st in states:
        for time in st.element.findall(f"{ns}attributes/{ns}time"):
            metered = (len(time.findall(ns + "beats")) == 1
                       and all((time.findtext(ns + key) or "").isdigit()
                               and int(time.findtext(ns + key)) > 0 for key in ("beats", "beat-type")))
        if not metered or st.implicit or st.number == "0" or st.ordinal in (1, len(states)):
            continue
        ends = []
        events, _ = extract_measure_events(st.element, ns, st.divisions, forward_ends=ends)
        ends.extend(ev.onset + ev.duration for ev in events if not ev.grace)
        span = max(ends, default=Fraction(0))
        if 0 < span < st.expected_quarters:
            issues.append(Issue(
                code="MEASURE_DURATION_UNDERFILL", severity="warning", measure=st.number,
                measure_ordinal=st.ordinal, page=st.page,
                detail=f"全小節最遠終點 {span} 拍，拍號預期 {st.expected_quarters} 拍，"
                       f"短少 {st.expected_quarters - span} 拍（四分音符）。請核對休止、分割小節及後續起音偏移。",
            ))
    return issues


def inspect_measure_duration_overflows(root: ET.Element, ns: str) -> list[Issue]:
    """Flag measures where any voice exceeds the active time signature (by note sum or backup/forward timeline end)."""
    issues: list[Issue] = []
    for st in iter_measure_states(root, ns):
        totals = voice_durations_in_measure(st.element, ns, st.divisions)
        ends = voice_timeline_ends_in_measure(st.element, ns, st.divisions)
        expected = st.expected_quarters
        voices = sorted(set(totals) | set(ends))
        for voice in voices:
            total = totals.get(voice, Fraction(0))
            end_pos = ends.get(voice, Fraction(0))
            effective = max(total, end_pos)
            if effective > expected:
                overflow = effective - expected
                sev = "blocker" if overflow >= Fraction(1, 4) else "warning"
                extra_note = (
                    f"（含 forward/backup 時間軸終點達 {end_pos} 拍，音符累加 {total} 拍）"
                    if end_pos > total
                    else f"（總時值 {total} 拍）"
                )
                issues.append(
                    Issue(
                        code="MEASURE_DURATION_OVERFLOW",
                        severity=sev,  # type: ignore[arg-type]
                        measure=st.number,
                        measure_ordinal=st.ordinal,
                        page=st.page,
                        voice=voice,
                        detail=(
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）聲線 {voice} "
                            f"超過拍號 {st.beats}/{st.beat_type}（{expected} 拍）{extra_note}。"
                        ),
                    )
                )
    return issues


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def inspect_measure_timeline_corruption(root: ET.Element, ns: str) -> list[Issue]:
    """Detect cross-voice non-dyadic forward/backup misalignment and fractured fake-tuplet timelines (MuseScore 2009/1320)."""
    issues: list[Issue] = []
    for st in iter_measure_states(root, ns):
        events, _ = extract_measure_events(st.element, ns, st.divisions, ordinal=st.ordinal)
        bad_voices: dict[str, list[str]] = {}
        for ev in events:
            if ev.grace:
                continue
            has_tm = ev.element.find(ns + "time-modification") is not None
            # A regular (non-tuplet) note placed at a non-dyadic fractional beat (e.g. 11/6, 17/6 via <forward>)
            # signals broken cross-voice OMR alignment that causes MuseScore [2009] Element outside measure.
            if not has_tm and not _is_power_of_two(ev.onset.denominator):
                bad_voices.setdefault(ev.voice, []).append(f"{ev.onset}拍")

        # Also catch trailing/mid-bar <attributes><clef> placed at a non-dyadic cursor position
        div = max(1, st.divisions)
        t = Fraction(0)
        bad_attr_ticks: list[str] = []
        for ch in st.element:
            _, loc = split_ns(ch.tag)
            if loc == "attributes":
                d_val = _safe_positive_divisions(ch.findtext(ns + "divisions"))
                if d_val is not None:
                    div = d_val
                if ch.find(ns + "clef") is not None and not _is_power_of_two(t.denominator):
                    bad_attr_ticks.append(f"{t}拍")
            elif loc == "backup":
                t -= Fraction(_safe_int_duration(ch.findtext(ns + "duration")), div)
            elif loc == "forward":
                t += Fraction(_safe_int_duration(ch.findtext(ns + "duration")), div)
            elif loc == "note":
                if ch.find(ns + "chord") is None and ch.find(ns + "grace") is None:
                    t += Fraction(_safe_int_duration(ch.findtext(ns + "duration")), div)

        # Also catch voices ending at a non-dyadic remainder < expected when they contain unclosed fake time-modification
        has_any_tuplet_mark = st.element.find(f".//{ns}tuplet") is not None
        if not has_any_tuplet_mark:
            ends = voice_timeline_ends_in_measure(st.element, ns, st.divisions)
            tm_voices = {ev.voice for ev in events if ev.element.find(ns + "time-modification") is not None}
            for v in sorted(tm_voices):
                end_q = ends.get(v, Fraction(0))
                if end_q > 0 and end_q < st.expected_quarters and not _is_power_of_two(end_q.denominator):
                    bad_voices.setdefault(v, []).append(f"落點{end_q}拍")

        if bad_voices or bad_attr_ticks:
            parts = []
            if bad_voices:
                summary = "、".join(
                    f"聲線 {v}（{', '.join(pos[:3])}）" for v, pos in sorted(bad_voices.items())
                )
                parts.append(f"非二進位分數錯位：{summary}")
            if bad_attr_ticks:
                parts.append(f"譜號屬性落於異常拍點（{', '.join(bad_attr_ticks[:2])}）")
            first_voice = sorted(bad_voices)[0] if bad_voices else None
            issues.append(
                Issue(
                    code="MEASURE_TIMELINE_CORRUPTION",
                    severity="blocker",
                    measure=st.number,
                    measure_ordinal=st.ordinal,
                    page=st.page,
                    voice=first_voice,
                    detail=(
                        f"第 {st.ordinal} 個小節（印刷 {st.number}）出現跨聲部時間軸錯位或假連音殘缺"
                        f"（{'；'.join(parts)}）；可能導致 MuseScore 匯出失敗（2009/1320），建議以 replace_measure_voice 重建該小節聲線。"
                    ),
                )
            )
    return issues


def inspect_repeats_and_endings(root: ET.Element, ns: str) -> list[Issue]:
    """Detect orphaned, unclosed, overlapping, or repeat-less `<ending>` / `<repeat>` structures."""
    issues: list[Issue] = []
    states = iter_measure_states(root, ns)
    total_repeats = sum(1 for _ in root.iter(ns + "repeat"))
    # open_ending: (ending_number, start_ordinal, start_label, start_page, saw_backward_repeat)
    open_ending: tuple[str, int, str, int, bool] | None = None
    flagged_ordinals: set[tuple[int, str]] = set()

    def _emit(ordinal: int, label: str, page: int, tag: str, detail: str) -> None:
        key = (ordinal, tag)
        if key in flagged_ordinals:
            return
        flagged_ordinals.add(key)
        issues.append(
            Issue(
                code="REPEAT_ENDING_STRUCTURE",
                severity="blocker",
                measure=label,
                measure_ordinal=ordinal,
                page=page,
                detail=detail,
            )
        )

    for st in states:
        barlines = st.element.findall(ns + "barline")
        # Order left barlines before right barlines within the same measure
        ordered = sorted(
            barlines,
            key=lambda b: 0 if (b.attrib.get("location") or "right") == "left" else 1,
        )
        for bl in ordered:
            rep = bl.find(ns + "repeat")
            rep_dir = rep.attrib.get("direction") if rep is not None else None
            if rep_dir == "backward" and open_ending is not None:
                open_ending = (
                    open_ending[0],
                    open_ending[1],
                    open_ending[2],
                    open_ending[3],
                    True,
                )

            end = bl.find(ns + "ending")
            if end is None:
                continue
            e_num = (end.attrib.get("number") or "?").strip()
            e_type = (end.attrib.get("type") or "").strip()

            if e_type == "start":
                if open_ending is not None:
                    o_num, o_ord, o_lbl, o_page, _ = open_ending
                    _emit(
                        o_ord,
                        o_lbl,
                        o_page,
                        "unclosed",
                        f"第 {o_ord} 個小節（印刷 {o_lbl}）開啟的第 {o_num} 房未閉合，"
                        f"即於第 {st.ordinal} 個小節開啟第 {e_num} 房。",
                    )
                open_ending = (e_num, st.ordinal, st.number, st.page, rep_dir == "backward")
                if total_repeats == 0:
                    _emit(
                        st.ordinal,
                        st.number,
                        st.page,
                        "no_repeat_start",
                        f"第 {st.ordinal} 個小節（印刷 {st.number}）標記了第 {e_num} 房起點，"
                        "但全曲沒有任何反覆記號（repeat）；疑似 OMR 誤辨，可能導致 MuseScore 跳過大段小節。",
                    )
            elif e_type in ("stop", "discontinue"):
                if open_ending is None:
                    _emit(
                        st.ordinal,
                        st.number,
                        st.page,
                        "stray_close",
                        f"第 {st.ordinal} 個小節（印刷 {st.number}）出現孤立的第 {e_num} 房結束（{e_type}），"
                        "前面沒有對應起點。",
                    )
                else:
                    o_num, o_ord, o_lbl, o_page, saw_back = open_ending
                    if o_num != e_num:
                        _emit(
                            st.ordinal,
                            st.number,
                            st.page,
                            "mismatch_close",
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）結束第 {e_num} 房，"
                            f"但先前於第 {o_ord} 個小節開啟的是第 {o_num} 房。",
                        )
                    if total_repeats == 0:
                        _emit(
                            st.ordinal,
                            st.number,
                            st.page,
                            "no_repeat_close",
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）標記了第 {e_num} 房結束（{e_type}），"
                            "但全曲沒有任何反覆記號（repeat）；疑似 OMR 誤辨。",
                        )
                    elif e_type == "stop" and o_num == "1" and not saw_back:
                        _emit(
                            st.ordinal,
                            st.number,
                            st.page,
                            "missing_backward_repeat",
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）結束第 1 房，"
                            "但區段內缺少向後反覆記號（repeat backward），播放可能跳段或錯亂。",
                        )
                    open_ending = None

    if open_ending is not None:
        o_num, o_ord, o_lbl, o_page, _ = open_ending
        _emit(
            o_ord,
            o_lbl,
            o_page,
            "unclosed_eof",
            f"第 {o_ord} 個小節（印刷 {o_lbl}）開啟的第 {o_num} 房直到曲末皆未閉合。",
        )

    return issues


_MIDI_NOTE_NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")


def _midi_to_name(midi: int) -> str:
    return f"{_MIDI_NOTE_NAMES[midi % 12]}{(midi // 12) - 1}"


def _median_float(values: list[int]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _clef_label(sign: str, line: int) -> str:
    if sign == "G" and line == 2:
        return "高音譜號（G2）"
    if sign == "F" and line == 4:
        return "低音譜號（F4）"
    return f"{sign}{line} 譜號"


def inspect_register_and_texture(root: ET.Element, ns: str) -> list[Issue]:
    """Detect extreme clef/register shifts (CLEF_REGISTER_ANOMALY) and isolated accompaniment drops (STAFF_TEXTURE_DROP)."""
    states = iter_measure_states(root, ns)
    if not states:
        return []

    issues: list[Issue] = []
    flagged_register: set[tuple[int, str]] = set()
    # Active clef per staff: (sign, line, clef_octave_change)
    active_clefs: dict[str, tuple[str, int, int]] = {"1": ("G", 2, 0), "2": ("F", 4, 0)}
    # Active octave-shift semitone offset applied to sounding -> written pitch per (staff, shift_number)
    active_oct_shifts: dict[tuple[str, str], int] = {}

    # Per-measure summary for cross-measure comparisons
    measure_records: list[dict] = []
    all_staves_seen: set[str] = set()

    for st in states:
        div = max(1, st.divisions)
        t = Fraction(0)
        prev_t = Fraction(0)
        clef_changed_staffs: set[str] = set()
        has_time_or_key_change = False
        has_structural_break = st.implicit or st.number == "0"
        if st.element.find(f".//{ns}fermata") is not None:
            has_structural_break = True
        for bl in st.element.findall(ns + "barline"):
            if bl.find(ns + "repeat") is not None or bl.find(ns + "ending") is not None:
                has_structural_break = True
            bs = (bl.findtext(ns + "bar-style") or "").strip().lower()
            if bs in ("light-light", "light-heavy", "heavy-light", "heavy-heavy"):
                has_structural_break = True

        # Per-staff collected note info: list of (written_midi, sounding_midi, onset, duration, clef_sign, clef_line)
        staff_notes: dict[str, list[tuple[int, int, Fraction, Fraction, str, int]]] = {}

        for child in st.element:
            _, local = split_ns(child.tag)
            if local == "attributes":
                d_val = _safe_positive_divisions(child.findtext(ns + "divisions"))
                if d_val is not None:
                    div = d_val
                if st.ordinal > 1 and (child.find(ns + "time") is not None or child.find(ns + "key") is not None):
                    has_time_or_key_change = True
                for clef_el in child.findall(ns + "clef"):
                    c_staff = clef_el.attrib.get("number") or "1"
                    sign = (clef_el.findtext(ns + "sign") or "").strip().upper()
                    line_txt = (clef_el.findtext(ns + "line") or "").strip()
                    if sign and line_txt.isdigit():
                        oct_chg = 0
                        oc_txt = (clef_el.findtext(ns + "clef-octave-change") or "").strip()
                        if oc_txt:
                            try:
                                oct_chg = int(oc_txt)
                            except ValueError:
                                oct_chg = 0
                        prev_clef = active_clefs.get(c_staff)
                        new_clef = (sign, int(line_txt), oct_chg)
                        if st.ordinal > 1 and prev_clef != new_clef:
                            clef_changed_staffs.add(c_staff)
                        active_clefs[c_staff] = new_clef
            elif local == "direction":
                d_staff = child.findtext(ns + "staff") or "1"
                for dt in child.findall(ns + "direction-type"):
                    for shift in dt.findall(ns + "octave-shift"):
                        s_key = (d_staff, shift.attrib.get("number", "1"))
                        s_type = (shift.attrib.get("type") or "").strip().lower()
                        try:
                            size = int(shift.attrib.get("size", "8"))
                        except ValueError:
                            size = 8
                        octaves = 2 if size >= 15 else 1
                        if s_type == "down":
                            # 8va: written lower than sounding
                            active_oct_shifts[s_key] = -12 * octaves
                        elif s_type == "up":
                            # 8vb: written higher than sounding
                            active_oct_shifts[s_key] = 12 * octaves
                        elif s_type == "stop":
                            active_oct_shifts.pop(s_key, None)
            elif local == "backup":
                dur = _safe_int_duration(child.findtext(ns + "duration"))
                t -= Fraction(dur, div)
            elif local == "forward":
                dur = _safe_int_duration(child.findtext(ns + "duration"))
                t += Fraction(dur, div)
            elif local == "note":
                is_chord = child.find(ns + "chord") is not None
                is_grace = child.find(ns + "grace") is not None
                dur_val = _safe_int_duration(child.findtext(ns + "duration"))
                dur_q = Fraction(dur_val, div) if not is_grace else Fraction(0)
                onset = prev_t if is_chord else t
                staff = child.findtext(ns + "staff") or "1"
                all_staves_seen.add(staff)

                if not is_grace and child.attrib.get("print-object") != "no":
                    pitch_el = child.find(ns + "pitch")
                    if pitch_el is not None:
                        step = (pitch_el.findtext(ns + "step") or "").strip().upper()
                        oct_txt = pitch_el.findtext(ns + "octave")
                        alter_txt = pitch_el.findtext(ns + "alter")
                        alter = 0
                        if alter_txt:
                            try:
                                af = float(alter_txt)
                                alter = int(round(af)) if math.isfinite(af) else 0
                            except ValueError:
                                alter = 0
                        if step in _STEP_TO_SEMITONE and oct_txt is not None:
                            try:
                                octave = int(oct_txt)
                            except ValueError:
                                octave = None
                            if octave is not None:
                                sounding_midi = 12 * (octave + 1) + _STEP_TO_SEMITONE[step] + alter
                                c_sign, c_line, c_oct = active_clefs.get(
                                    staff, ("F", 4, 0) if staff == "2" else ("G", 2, 0)
                                )
                                oct_delta = sum(
                                    delta for (s_id, _), delta in active_oct_shifts.items() if s_id == staff
                                )
                                written_midi = sounding_midi - (12 * c_oct) + oct_delta
                                staff_notes.setdefault(staff, []).append(
                                    (written_midi, sounding_midi, onset, dur_q, c_sign, c_line)
                                )
                if not is_chord:
                    prev_t = t
                    if not is_grace:
                        t += dur_q

        # Check 1A: Extreme written ledger lines for the active clef
        staff_stats: dict[str, dict] = {}
        for staff, entries in sorted(staff_notes.items()):
            extreme: list[tuple[int, str, int]] = []
            for written_midi, sounding_midi, _onset, _dur, c_sign, c_line in entries:
                if c_sign == "F" and c_line == 4 and (written_midi >= 72 or written_midi <= 26):
                    extreme.append((sounding_midi, c_sign, c_line))
                elif c_sign == "G" and c_line == 2 and (written_midi <= 48 or written_midi >= 96):
                    extreme.append((sounding_midi, c_sign, c_line))
            if extreme and (st.ordinal, staff) not in flagged_register:
                flagged_register.add((st.ordinal, staff))
                lo_m = min(x[0] for x in extreme)
                hi_m = max(x[0] for x in extreme)
                c_sign, c_line = extreme[0][1], extreme[0][2]
                span_str = _midi_to_name(lo_m) if lo_m == hi_m else f"{_midi_to_name(lo_m)}–{_midi_to_name(hi_m)}"
                issues.append(
                    Issue(
                        code="CLEF_REGISTER_ANOMALY",
                        severity="warning",
                        measure=st.number,
                        measure_ordinal=st.ordinal,
                        page=st.page,
                        staff=staff,
                        detail=(
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）譜表 {staff} 在{_clef_label(c_sign, c_line)}下"
                            f"出現 {len(extreme)} 個極端加線音符（{span_str}，MIDI {lo_m}–{hi_m}）；"
                            "疑似譜號漏辨或音域偏移（如誤升高/降八度），請對照原譜複核。"
                        ),
                    )
                )

            written_list = [x[0] for x in entries]
            onsets = {x[2] for x in entries}
            max_dur = max((x[3] for x in entries), default=Fraction(0))
            staff_stats[staff] = {
                "median": _median_float(written_list),
                "note_count": len(entries),
                "distinct_onsets": len(onsets),
                "max_dur": max_dur,
            }

        measure_records.append(
            {
                "state": st,
                "clef_changed": clef_changed_staffs,
                "has_structural_break": has_structural_break or has_time_or_key_change,
                "staff_stats": staff_stats,
            }
        )

    # Check 1B: Abrupt isolated single-measure register jump (>= 14 semitones spike vs both neighbors)
    n_bars = len(measure_records)
    for idx in range(1, n_bars - 1):
        rec_prev = measure_records[idx - 1]
        rec_cur = measure_records[idx]
        rec_next = measure_records[idx + 1]
        st = rec_cur["state"]
        for staff, cur_stat in sorted(rec_cur["staff_stats"].items()):
            if (st.ordinal, staff) in flagged_register:
                continue
            if staff in rec_cur["clef_changed"] or staff in rec_next["clef_changed"]:
                continue
            prev_stat = rec_prev["staff_stats"].get(staff)
            next_stat = rec_next["staff_stats"].get(staff)
            if not prev_stat or not next_stat:
                continue
            if cur_stat["note_count"] < 2 or prev_stat["note_count"] < 2 or next_stat["note_count"] < 2:
                continue
            d_prev = cur_stat["median"] - prev_stat["median"]
            d_next = cur_stat["median"] - next_stat["median"]
            if (d_prev >= 14.0 and d_next >= 14.0) or (d_prev <= -14.0 and d_next <= -14.0):
                flagged_register.add((st.ordinal, staff))
                direction = "偏高" if d_prev > 0 else "偏低"
                delta_min = int(round(min(abs(d_prev), abs(d_next))))
                issues.append(
                    Issue(
                        code="CLEF_REGISTER_ANOMALY",
                        severity="warning",
                        measure=st.number,
                        measure_ordinal=st.ordinal,
                        page=st.page,
                        staff=staff,
                        detail=(
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）譜表 {staff} 無換譜號，"
                            f"但中位音高較前後相鄰小節突然{direction}約 {delta_min} 半音；"
                            "疑似音域偏移或譜號誤辨，請對照原譜複核。"
                        ),
                    )
                )

    # Check 2: Isolated accompaniment texture drop (e.g., busy inner accompaniment voice omitted in one bar)
    if len(all_staves_seen) >= 2 and n_bars >= 3:
        for idx in range(1, n_bars - 1):
            rec_prev = measure_records[idx - 1]
            rec_cur = measure_records[idx]
            rec_next = measure_records[idx + 1]
            if rec_cur["has_structural_break"]:
                continue
            st = rec_cur["state"]
            half_bar = st.expected_quarters / 2
            for staff, cur_stat in sorted(rec_cur["staff_stats"].items()):
                if cur_stat["distinct_onsets"] != 1 or cur_stat["max_dur"] < half_bar:
                    continue
                prev_stat = rec_prev["staff_stats"].get(staff)
                next_stat = rec_next["staff_stats"].get(staff)
                if not prev_stat or not next_stat:
                    continue
                p_on = prev_stat["distinct_onsets"]
                n_on = next_stat["distinct_onsets"]
                if min(p_on, n_on) < 4 or max(p_on, n_on) < 6 or (p_on + n_on) < 10:
                    continue
                other_active = any(
                    o_staff != staff and o_stat["distinct_onsets"] >= 3
                    for o_staff, o_stat in rec_cur["staff_stats"].items()
                )
                if not other_active:
                    continue
                issues.append(
                    Issue(
                        code="STAFF_TEXTURE_DROP",
                        severity="advisory",
                        measure=st.number,
                        measure_ordinal=st.ordinal,
                        page=st.page,
                        staff=staff,
                        detail=(
                            f"第 {st.ordinal} 個小節（印刷 {st.number}）譜表 {staff} 驟降為單一長音"
                            f"（前後小節分別為 {prev_stat['distinct_onsets']} / {next_stat['distinct_onsets']} 個起音），"
                            "但另一譜表仍持續行進；疑似整層內聲部伴奏漏辨，請目視對照原譜確認。"
                        ),
                    )
                )

    return issues


@dataclass
class QualityResult:
    issues: list[Issue]
    reference_compared: bool


def inspect_quality(
    root: ET.Element,
    ns: str,
    *,
    reference_path: Path | None = None,
    source_pdf: Path | None = None,
) -> QualityResult:
    """Run deterministic notation checks (octave shifts, vector reference counts, tempo candidates)."""
    issues: list[Issue] = []
    pages: list[list[tuple[str, int, int]]] = [[]]
    open_shifts: dict[tuple[str, str], tuple[str, int, int]] = {}
    ordinal = 0

    for part in root.findall(ns + "part"):
        for measure in part.findall(ns + "measure"):
            ordinal += 1
            if pages[-1] and any(p.attrib.get("new-page") == "yes" for p in measure.findall(ns + "print")):
                pages.append([])
            number = measure.attrib.get("number", "?")
            heads = sum(1 for n in measure.findall(ns + "note") if n.find(ns + "pitch") is not None)
            pages[-1].append((number, heads, ordinal))
            cur_page = len(pages)

            for direction in measure.findall(ns + "direction"):
                staff = direction.findtext(ns + "staff") or "1"
                for dt in direction.findall(ns + "direction-type"):
                    for shift in dt.findall(ns + "octave-shift"):
                        key = (staff, shift.attrib.get("number", "1"))
                        stype = shift.attrib.get("type")
                        if stype in ("up", "down"):
                            if key in open_shifts:
                                prev_num, prev_page, prev_ord = open_shifts[key]
                                issues.append(
                                    Issue(
                                        code="OCTAVE_NO_STOP",
                                        severity="blocker",
                                        measure=prev_num,
                                        measure_ordinal=prev_ord,
                                        page=prev_page,
                                        staff=staff,
                                        detail=f"譜表 {staff} 的八度記號已重新開始，前一個未結束。",
                                    )
                                )
                            open_shifts[key] = (number, cur_page, ordinal)
                        elif stype == "stop":
                            if key not in open_shifts:
                                issues.append(
                                    Issue(
                                        code="OCTAVE_NO_START",
                                        severity="blocker",
                                        measure=number,
                                        measure_ordinal=ordinal,
                                        page=cur_page,
                                        staff=staff,
                                        detail=f"譜表 {staff} 的八度結束記號找不到起點。",
                                    )
                                )
                            else:
                                del open_shifts[key]

    for (staff, _), (m_num, m_page, m_ord) in open_shifts.items():
        issues.append(
            Issue(
                code="OCTAVE_NO_STOP",
                severity="blocker",
                measure=m_num,
                measure_ordinal=m_ord,
                page=m_page,
                staff=staff,
                detail=f"譜表 {staff} 的八度記號缺少結束。",
            )
        )

    if reference_path is None:
        return QualityResult(issues=issues, reference_compared=False)

    try:
        ref_file = Path(reference_path)
        if not ref_file.is_file():
            raise ValueError("找不到對照檔。")
        if ref_file.stat().st_size > MAX_REFERENCE_BYTES:
            raise ValueError("超過 1 MiB。")
        payload = json.loads(
            ref_file.read_text(encoding="utf-8-sig"),
            parse_constant=_reject_json_constant,
        )
        if not isinstance(payload, dict):
            raise ValueError("對照檔不是 JSON 物件。")
        schema = payload.get("schema")
        if schema not in ("score2audio-noteheads-v1", "score2audio-review-v2"):
            raise ValueError("版本不符。")
        if schema == "score2audio-review-v2" and source_pdf is None:
            raise ValueError("向量對照需要原 PDF；MusicXML 輸入請加 --source-pdf。")
        if source_pdf is not None:
            actual_hash = sha256_file(source_pdf)
            ref_hash = str(payload.get("sourceSha256", "")).strip()
            if actual_hash.lower() != ref_hash.lower():
                raise ValueError("對照檔與輸入的 PDF 不相符。")
        raw_pages = payload.get("pages")
        if (
            not isinstance(raw_pages, list)
            or not raw_pages
            or any(
                not isinstance(p, list)
                or not p
                or any(type(v) is not int or v < 0 for v in p)
                for p in raw_pages
            )
        ):
            raise ValueError("對照資料沒有有效的小節。")
        expected: list[list[int]] = raw_pages

        if schema == "score2audio-review-v2":
            _inspect_vector(root, ns, pages, expected, payload, issues)
            return QualityResult(issues=issues, reference_compared=True)

        if len(pages) != len(expected):
            issues.append(
                Issue(
                    code="PAGE_COUNT",
                    severity="blocker",
                    measure="-",
                    page=0,
                    detail=f"來源 {len(expected)} 頁；MusicXML 有 {len(pages)} 頁。",
                )
            )
        for p_idx in range(min(len(pages), len(expected))):
            page_bars = pages[p_idx]
            exp_bars = expected[p_idx]
            if len(page_bars) != len(exp_bars):
                issues.append(
                    Issue(
                        code="MEASURE_COUNT",
                        severity="blocker",
                        measure="-",
                        page=p_idx + 1,
                        detail=f"來源 {len(exp_bars)} 小節；MusicXML 有 {len(page_bars)} 小節；此頁不逐小節比對。",
                    )
                )
                continue
            for m_idx, (num, heads, m_ord) in enumerate(page_bars):
                if heads != exp_bars[m_idx]:
                    issues.append(
                        Issue(
                            code="NOTE_HEAD_COUNT",
                            severity="blocker",
                            measure=num,
                            measure_ordinal=m_ord,
                            page=p_idx + 1,
                            detail=f"來源 {exp_bars[m_idx]} 個；辨識 {heads} 個。",
                        )
                    )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        issues.append(
            Issue(
                code="INVALID_REFERENCE",
                severity="blocker",
                measure="-",
                page=0,
                detail=f"無法使用音頭對照：{exc}",
            )
        )
        return QualityResult(issues=issues, reference_compared=False)

    return QualityResult(issues=issues, reference_compared=True)


def _inspect_vector(
    root: ET.Element,
    ns: str,
    pages: list[list[tuple[str, int, int]]],
    expected: list[list[int]],
    payload: dict,
    issues: list[Issue],
) -> None:
    from_pdf = [(heads, p_idx + 1) for p_idx, page in enumerate(expected) for heads in page]
    actual = [bar for page in pages for bar in page]
    bars = get_measures(root, ns)

    if len(from_pdf) != len(actual):
        issues.append(
            Issue(
                code="TOTAL_MEASURE_COUNT",
                severity="blocker",
                measure="-",
                page=0,
                detail=f"原譜 {len(from_pdf)} 小節；MusicXML {len(actual)} 小節。略過直接按序比對。",
            )
        )
        merged = unique_merged_pairs([h for h, _ in from_pdf], [h for _, h, _ in actual])
        if merged:
            for first, cand in merged:
                issues.append(
                    Issue(
                        code="MERGED_MEASURE_CANDIDATE",
                        severity="blocker",
                        measure=str(first + 1),
                        measure_ordinal=first + 1,
                        page=from_pdf[first][1],
                        detail=(
                            f"原譜第 {first + 1}–{first + 2} 個小節的音頭數合計等於 "
                            f"MusicXML 第 {cand + 1} 個小節；疑似小節線漏辨。"
                        ),
                    )
                )
    else:
        comparable = len(pages) == 1 or [len(p) for p in pages] == [len(p) for p in expected]
        if not comparable:
            issues.append(
                Issue(
                    code="PAGE_LAYOUT_MISMATCH",
                    severity="blocker",
                    measure="-",
                    page=0,
                    detail="顯式換頁與原譜不一致；不按序比對音頭或速度位置。",
                )
            )
        else:
            for idx, ((exp_heads, exp_page), (act_num, act_heads, act_ord)) in enumerate(
                zip(from_pdf, actual), 1
            ):
                if act_heads != exp_heads:
                    issues.append(
                        Issue(
                            code="NOTE_HEAD_COUNT",
                            severity="blocker",
                            measure=act_num,
                            measure_ordinal=act_ord,
                            page=exp_page,
                            detail=f"原譜第 {idx} 個小節 {exp_heads} 個音頭；MusicXML {act_heads} 個。",
                        )
                    )

    tempi = payload.get("tempoCandidates")
    if not isinstance(tempi, list):
        return
    aligned = len(from_pdf) == len(actual) and (
        len(pages) == 1 or [len(p) for p in pages] == [len(p) for p in expected]
    )
    for t in tempi:
        if not isinstance(t, dict):
            raise ValueError("速度候選項目格式無效。")
        ord_val = t.get("ordinal")
        bpm = t.get("quarterBpm")
        if (
            type(ord_val) is not int
            or type(bpm) is not int
            or not 1 <= ord_val <= len(from_pdf)
            or not 15 <= bpm <= 600
        ):
            raise ValueError("速度候選的位置或數值無效。")
        scope = [bars[ord_val - 1]] if aligned else bars
        matched = False
        for m in scope:
            if any(_equals_bpm(s.attrib.get("tempo"), bpm) for s in m.iter(ns + "sound")):
                matched = True
                break
            for metro in m.iter(ns + "metronome"):
                if (
                    metro.findtext(ns + "beat-unit") == "quarter"
                    and metro.find(ns + "beat-unit-dot") is None
                    and _equals_bpm(metro.findtext(ns + "per-minute"), bpm)
                ):
                    matched = True
                    break
            if matched:
                break
        if not matched:
            issues.append(
                Issue(
                    code="TEMPO_MARK_REVIEW",
                    severity="blocker",
                    measure=str(ord_val),
                    measure_ordinal=ord_val,
                    page=from_pdf[ord_val - 1][1],
                    detail=(
                        f"原譜第 {ord_val} 個小節疑似有 ♩＝{bpm}；"
                        f"MusicXML {'該節' if aligned else '全曲'}未見同值，請確認數值及起拍。"
                    ),
                )
            )


def assign_issue_ids(issues: list[Issue], *, prefix: str = "ISS") -> list[Issue]:
    for i, item in enumerate(issues, 1):
        item.issue_id = f"{prefix}-{i:03d}"
    return issues
