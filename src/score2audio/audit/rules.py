"""Deterministic MusicXML audit rules (Quality + Rhythm + v2 structural guardrails)."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
from pathlib import Path
from xml.etree import ElementTree as ET

from score2audio.models import Issue
from score2audio.workspace import _reject_json_constant, sha256_file
from score2audio.xml_score import (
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
