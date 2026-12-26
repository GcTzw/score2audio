"""Dual-OMR score comparator for measure-by-measure disagreement localization."""
from __future__ import annotations

from xml.etree import ElementTree as ET

from score2audio.models import Issue
from score2audio.xml_score import extract_measure_events, get_measures


def _event_tuples(measure: ET.Element, ns: str, divisions: int) -> tuple[list[tuple], int]:
    events, next_div = extract_measure_events(measure, ns, divisions)
    tuples = sorted(
        (
            e.onset,
            e.duration,
            e.midi_pitch,
            e.staff,
            e.grace,
        )
        for e in events
        if e.midi_pitch is not None
    )
    return tuples, next_div


def compare_scores(
    primary_root: ET.Element,
    primary_ns: str,
    alt_root: ET.Element,
    alt_ns: str,
) -> list[Issue]:
    """Compare primary and secondary OMR MusicXML outputs without assuming either is gold."""
    aa = get_measures(primary_root, primary_ns)
    bb = get_measures(alt_root, alt_ns)
    issues: list[Issue] = []

    if len(aa) != len(bb):
        issues.append(
            Issue(
                code="ENGINE_BAR_COUNT",
                severity="blocker",
                measure="-",
                page=0,
                detail=(
                    f"主辨識 {len(aa)} 小節，第二來源 {len(bb)} 小節；"
                    "不直接按序比音符。請先用原譜定位差異。"
                ),
            )
        )
        return issues

    if [m.attrib.get("number") for m in aa] != [m.attrib.get("number") for m in bb]:
        issues.append(
            Issue(
                code="ENGINE_BAR_NUMBERING",
                severity="blocker",
                measure="-",
                page=0,
                detail="兩份小節編號不一致；略過逐節比對，避免整首錯位。",
            )
        )
        return issues

    da = 1
    db = 1
    page = 1
    for i, (ma, mb) in enumerate(zip(aa, bb), 1):
        if i > 1 and any(p.attrib.get("new-page") == "yes" for p in ma.findall(primary_ns + "print")):
            page += 1
        label = ma.attrib.get("number", "?")
        la, da = _event_tuples(ma, primary_ns, da)
        lb, db = _event_tuples(mb, alt_ns, db)
        if la != lb:
            issues.append(
                Issue(
                    code="ENGINE_NOTE_DISAGREEMENT",
                    severity="blocker",
                    measure=label,
                    measure_ordinal=i,
                    page=page,
                    detail=(
                        f"第 {i} 個小節的音高／起拍／時值／譜表不同"
                        f"（{len(la)} 對 {len(lb)} 個音）；請對照原譜，不能判定哪份正確。"
                    ),
                )
            )
    return issues


def extract_measure_event_summary(
    root: ET.Element, ns: str, measure_ordinal: int
) -> list[dict]:
    """Return human/AI-readable event summary for one measure of an alternate OMR score."""
    measures = get_measures(root, ns)
    if not 1 <= measure_ordinal <= len(measures):
        return []
    div = 1
    for idx, m in enumerate(measures, 1):
        events, div = extract_measure_events(m, ns, div, ordinal=idx)
        if idx == measure_ordinal:
            return [
                {
                    "onset_quarter": str(e.onset),
                    "duration_quarter": str(e.duration),
                    "step": e.step,
                    "alter": e.alter,
                    "octave": e.octave,
                    "midi_pitch": e.midi_pitch,
                    "staff": e.staff,
                    "voice": e.voice,
                    "grace": e.grace,
                    "chord": e.chord,
                }
                for e in events
                if e.midi_pitch is not None
            ]
    return []
