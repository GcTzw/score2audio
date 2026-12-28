"""Extract structured performance semantics summary for AI Pass 2 review."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
import re
from xml.etree import ElementTree as ET

from score2audio.audit.rules import inspect_unprinted_dynamics
from score2audio.models import SemanticsSummary
from score2audio.xml_score import extract_measure_events, iter_measure_states, split_ns

_DYNAMIC_LIKE_RE = re.compile(
    r"^(ppp|pp|p|mp|mf|f|ff|fff|fp|sf|sfz|fz|rfz|cresc\.?|dim\.?|rit\.?|accel\.?)$",
    re.IGNORECASE,
)


def summarize_semantics(root: ET.Element, ns: str, *, score_sha256: str) -> SemanticsSummary:
    states = iter_measure_states(root, ns)
    tempo_marks: list[dict] = []
    repeats_and_endings: list[dict] = []
    dynamics: list[dict] = []
    pedals: list[dict] = []
    octave_shifts: list[dict] = []
    ornaments: list[dict] = []
    fermatas: list[dict] = []
    dynamic_like_lyrics: list[dict] = []
    key_and_time_changes: list[dict] = []

    prev_fifths: int | None = None
    prev_time: tuple[int, int] | None = None

    wedges, wedge_issues = [], []
    active_wedges = {}
    note_review = []
    for st in states:
        groups = defaultdict(list)
        direction_times = {}
        events, _ = extract_measure_events(st.element, ns, st.divisions, direction_times=direction_times)
        for ev in events:
            if ev.grace or ev.midi_pitch is None:
                continue
            groups[ev.staff, ev.voice, ev.onset].append(ev)
            if 0 < ev.duration < Fraction(1, 4) and ev.element.find(ns + "time-modification") is None:
                note_review.append(dict(measure=st.ordinal, staff=ev.staff, voice=ev.voice,
                                        onset=str(ev.onset), kind="short_note", duration=str(ev.duration)))
        for (staff, voice, onset), group in groups.items():
            for side in ("start", "stop"):
                tied = sum(any(t.get("type") == side for t in ev.element.findall(ns + "tie"))
                           for ev in group)
                if 0 < tied < len(group):
                    note_review.append(dict(measure=st.ordinal, staff=staff, voice=voice, onset=str(onset),
                                            kind="partial_chord_tie", side=side, tied=tied, total=len(group)))
        if prev_fifths != st.fifths or prev_time != (st.beats, st.beat_type):
            key_and_time_changes.append(
                {
                    "measure": st.ordinal,
                    "label": st.number,
                    "page": st.page,
                    "fifths": st.fifths,
                    "time": f"{st.beats}/{st.beat_type}",
                }
            )
            prev_fifths = st.fifths
            prev_time = (st.beats, st.beat_type)

        for barline in st.element.findall(ns + "barline"):
            loc = barline.attrib.get("location", "right")
            rep = barline.find(ns + "repeat")
            end = barline.find(ns + "ending")
            if rep is not None or end is not None:
                repeats_and_endings.append(
                    {
                        "measure": st.ordinal,
                        "label": st.number,
                        "location": loc,
                        "repeat": rep.attrib.get("direction") if rep is not None else None,
                        "ending_number": end.attrib.get("number") if end is not None else None,
                        "ending_type": end.attrib.get("type") if end is not None else None,
                    }
                )
            for ferm in barline.findall(ns + "fermata"):
                fermatas.append(
                    {
                        "measure": st.ordinal,
                        "label": st.number,
                        "location": loc,
                        "type": ferm.attrib.get("type", "upright"),
                    }
                )

        for direction in st.element.findall(ns + "direction"):
            staff = direction.findtext(ns + "staff") or "1"
            sound = direction.find(ns + "sound")
            if sound is not None and "tempo" in sound.attrib:
                tempo_marks.append(
                    {
                        "measure": st.ordinal,
                        "label": st.number,
                        "bpm": sound.attrib.get("tempo"),
                        "staff": staff,
                    }
                )
            for dt in direction.findall(ns + "direction-type"):
                for child in dt:
                    _, local = split_ns(child.tag)
                    if local == "dynamics":
                        marks = [split_ns(c.tag)[1] for c in child]
                        if marks:
                            dynamics.append(
                                {
                                    "measure": st.ordinal,
                                    "label": st.number,
                                    "staff": staff,
                                    "marks": marks,
                                }
                            )
                    elif local == "pedal":
                        pedals.append(
                            {
                                "measure": st.ordinal,
                                "label": st.number,
                                "staff": staff,
                                "type": child.attrib.get("type"),
                            }
                        )
                    elif local == "wedge":
                        number = child.get("number", "1")
                        kind = child.get("type")
                        key = staff, number
                        mark = dict(measure=st.ordinal, staff=staff, number=number, type=kind)
                        mark["onset"] = str(direction_times[direction])
                        wedges.append(mark)
                        if kind in ("crescendo", "diminuendo"):
                            if key in active_wedges:
                                wedge_issues.append(dict(active_wedges[key], issue="overlap"))
                            active_wedges[key] = mark
                        elif key not in active_wedges:
                            wedge_issues.append(dict(mark, issue="missing_start"))
                        elif kind == "stop":
                            start = active_wedges.pop(key)
                            start["end_measure"] = st.ordinal
                            start["end_onset"] = mark["onset"]
                            if (start["measure"] == st.ordinal
                                    and Fraction(mark["onset"]) <= Fraction(start["onset"])):
                                wedge_issues.append(dict(start, issue="nonpositive_span"))
                    elif local == "octave-shift":
                        octave_shifts.append(
                            {
                                "measure": st.ordinal,
                                "label": st.number,
                                "staff": staff,
                                "type": child.attrib.get("type"),
                                "size": child.attrib.get("size", "8"),
                                "onset": str(direction_times[direction]),
                            }
                        )
                    elif local in ("segno", "coda"):
                        repeats_and_endings.append(
                            {
                                "measure": st.ordinal,
                                "label": st.number,
                                "jump_symbol": local,
                            }
                        )

        for note in st.element.findall(ns + "note"):
            n_staff = note.findtext(ns + "staff") or "1"
            n_voice = note.findtext(ns + "voice") or "1"
            for nots in note.findall(ns + "notations"):
                for orn in nots.findall(ns + "ornaments"):
                    marks = [split_ns(c.tag)[1] for c in orn]
                    if marks:
                        ornaments.append(
                            {
                                "measure": st.ordinal,
                                "label": st.number,
                                "staff": n_staff,
                                "voice": n_voice,
                                "marks": marks,
                            }
                        )
                for ferm in nots.findall(ns + "fermata"):
                    fermatas.append(
                        {
                            "measure": st.ordinal,
                            "label": st.number,
                            "staff": n_staff,
                            "voice": n_voice,
                            "type": ferm.attrib.get("type", "upright"),
                        }
                    )
            for lyr in note.findall(ns + "lyric"):
                txt = (lyr.findtext(ns + "text") or "").strip()
                if txt and _DYNAMIC_LIKE_RE.match(txt):
                    dynamic_like_lyrics.append(
                        {
                            "measure": st.ordinal,
                            "label": st.number,
                            "text": txt,
                            "note": "歌詞字樣與力度／速度縮寫相同，確認未誤轉為力度記號。",
                        }
                    )

    unprinted = [i.model_dump(mode="json") for i in inspect_unprinted_dynamics(root, ns)]
    return SemanticsSummary(
        score_sha256=score_sha256,
        measure_count=len(states),
        tempo_marks=tempo_marks,
        repeats_and_endings=repeats_and_endings,
        dynamics=dynamics,
        pedals=pedals,
        note_review=note_review,
        wedges=wedges,
        wedge_issues=wedge_issues + [dict(m, issue="missing_stop") for m in active_wedges.values()],
        octave_shifts=octave_shifts,
        ornaments=ornaments,
        fermatas=fermatas,
        dynamic_like_lyrics=dynamic_like_lyrics,
        unprinted_dynamic_overrides=unprinted,
        key_and_time_changes=key_and_time_changes,
    )
