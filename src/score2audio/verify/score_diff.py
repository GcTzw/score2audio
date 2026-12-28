"""Structured MusicXML & MIDI diff engine for post-patch pitch/onset verification."""
from __future__ import annotations

from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import Any

from score2audio.verify.midi_oracle import read_midi
from score2audio.workspace import sha256_file
from score2audio.xml_score import (
    expected_sounding_note_ons,
    extract_measure_events,
    iter_measure_states,
    read_score_file,
)

_MIDI_NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")


def _format_pitch(step: str | None, alter: int, octave: int | None, midi: int | None) -> str:
    if step and octave is not None:
        acc = "#" * alter if alter > 0 else ("b" * (-alter) if alter < 0 else "")
        return f"{step}{acc}{octave}"
    if midi is not None:
        return f"{_MIDI_NAMES[midi % 12]}{(midi // 12) - 1}"
    return "?"


def _midi_name(midi: int) -> str:
    return f"{_MIDI_NAMES[midi % 12]}{(midi // 12) - 1}"


def _note_tie_state(note_el, ns: str) -> str:
    types = {
        (t.attrib.get("type") or "").strip().lower()
        for t in note_el.findall(ns + "tie")
    }
    has_start = "start" in types
    has_stop = "stop" in types
    if has_start and has_stop:
        return "both"
    if has_start:
        return "start"
    if has_stop:
        return "stop"
    return "none"


def _measure_event_groups(measure_el, ns: str, divisions: int, ordinal: int) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """Group sounding non-grace notes by (staff, voice, onset_quarter_str)."""
    events, _ = extract_measure_events(measure_el, ns, divisions, ordinal=ordinal)
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for ev in events:
        if ev.grace or ev.midi_pitch is None:
            continue
        if ev.element.attrib.get("print-object") == "no":
            continue
        tie_state = _note_tie_state(ev.element, ns)
        key = (ev.staff, ev.voice, str(ev.onset))
        groups.setdefault(key, []).append(
            {
                "midi": ev.midi_pitch,
                "pitch": _format_pitch(ev.step, ev.alter, ev.octave, ev.midi_pitch),
                "duration": str(ev.duration),
                "tie": tie_state,
            }
        )
    for vals in groups.values():
        vals.sort(key=lambda item: (item["midi"], item["duration"], item["tie"]))
    return groups


def _measure_structure_snapshot(measure_el, ns: str, divisions: int) -> dict[str, list[dict[str, Any]]]:
    """Capture canonical structural markings in a measure (barlines, repeats/endings, clefs, keys, times, tempos, 8va, dynamics, pedals)."""
    barlines: list[dict[str, Any]] = []
    for bl in measure_el.findall(ns + "barline"):
        loc = (bl.attrib.get("location") or "right").strip()
        style = (bl.findtext(ns + "bar-style") or "").strip() or None
        rep = bl.find(ns + "repeat")
        rep_dir = (rep.attrib.get("direction") or "").strip() if rep is not None else None
        end = bl.find(ns + "ending")
        end_num = (end.attrib.get("number") or "").strip() if end is not None else None
        end_type = (end.attrib.get("type") or "").strip() if end is not None else None
        if any((style, rep_dir, end_num, end_type)):
            barlines.append(
                {
                    "location": loc,
                    "bar_style": style,
                    "repeat": rep_dir,
                    "ending_number": end_num,
                    "ending_type": end_type,
                }
            )
    barlines.sort(key=lambda x: (x["location"], str(x["ending_number"] or ""), str(x["ending_type"] or ""), str(x["repeat"] or "")))

    clefs: list[dict[str, Any]] = []
    keys: list[dict[str, Any]] = []
    times: list[dict[str, Any]] = []
    for attr in measure_el.findall(ns + "attributes"):
        for c in attr.findall(ns + "clef"):
            clefs.append(
                {
                    "staff": (c.attrib.get("number") or "1").strip(),
                    "sign": (c.findtext(ns + "sign") or "").strip(),
                    "line": (c.findtext(ns + "line") or "").strip(),
                    "octave_change": (c.findtext(ns + "clef-octave-change") or "").strip() or None,
                }
            )
        for k in attr.findall(ns + "key"):
            keys.append(
                {
                    "fifths": (k.findtext(ns + "fifths") or "").strip(),
                    "mode": (k.findtext(ns + "mode") or "").strip() or None,
                }
            )
        for tm in attr.findall(ns + "time"):
            times.append(
                {
                    "beats": (tm.findtext(ns + "beats") or "").strip(),
                    "beat_type": (tm.findtext(ns + "beat-type") or "").strip(),
                }
            )

    tempos: list[dict[str, Any]] = []
    octave_shifts: list[dict[str, Any]] = []
    dynamics: list[dict[str, Any]] = []
    pedals: list[dict[str, Any]] = []
    direction_times = {}
    extract_measure_events(measure_el, ns, divisions, direction_times=direction_times)
    wedges = []
    for d, onset in direction_times.items():
        staff = (d.findtext(ns + "staff") or "1").strip()
        snd = d.find(ns + "sound")
        if snd is not None and "tempo" in snd.attrib:
            tempos.append({"tempo": snd.attrib["tempo"].strip()})
        for dt in d.findall(ns + "direction-type"):
            for metro in dt.findall(ns + "metronome"):
                tempos.append(
                    {
                        "beat_unit": (metro.findtext(ns + "beat-unit") or "").strip(),
                        "per_minute": (metro.findtext(ns + "per-minute") or "").strip(),
                    }
                )
            for wedge in dt.findall(ns + "wedge"):
                wedges.append(dict(staff=staff, onset=str(onset), type=wedge.get("type"),
                                   number=wedge.get("number", "1")))
            for sh in dt.findall(ns + "octave-shift"):
                octave_shifts.append(
                    {
                        "staff": staff,
                        "onset": str(onset),
                        "number": (sh.attrib.get("number") or "1").strip(),
                        "type": (sh.attrib.get("type") or "").strip(),
                        "size": (sh.attrib.get("size") or "8").strip(),
                    }
                )
            for dyn in dt.findall(ns + "dynamics"):
                marks = sorted(ch.tag.split("}")[-1] for ch in dyn)
                if marks:
                    dynamics.append({"staff": staff, "marks": marks})
            for ped in dt.findall(ns + "pedal"):
                pedals.append({"staff": staff, "type": (ped.attrib.get("type") or "").strip()})

    ornaments: list[dict[str, Any]] = []
    fermatas: list[dict[str, Any]] = []
    arpeggios = []
    for idx, n_el in enumerate(measure_el.findall(ns + "note")):
        n_staff = (n_el.findtext(ns + "staff") or "1").strip()
        n_voice = (n_el.findtext(ns + "voice") or "1").strip()
        for nots in n_el.findall(ns + "notations"):
            for arp in nots.findall(ns + "arpeggiate"):
                arpeggios.append(dict(staff=n_staff, voice=n_voice, note_index=idx,
                                      direction=arp.get("direction"), number=arp.get("number", "1")))
            for orn in nots.findall(ns + "ornaments"):
                tags = sorted(ch.tag.split("}")[-1] for ch in orn)
                if tags:
                    ornaments.append({"staff": n_staff, "voice": n_voice, "marks": tags})
            for ferm in nots.findall(ns + "fermata"):
                fermatas.append(
                    {
                        "staff": n_staff,
                        "voice": n_voice,
                        "type": (ferm.attrib.get("type") or "upright").strip(),
                        "shape": (ferm.text or "normal").strip() or "normal",
                    }
                )
    for bl in measure_el.findall(ns + "barline"):
        loc = (bl.attrib.get("location") or "right").strip()
        for ferm in bl.findall(ns + "fermata"):
            fermatas.append(
                {
                    "location": loc,
                    "type": (ferm.attrib.get("type") or "upright").strip(),
                    "shape": (ferm.text or "normal").strip() or "normal",
                }
            )

    return {
        "barlines": barlines,
        "clefs": clefs,
        "keys": keys,
        "times": times,
        "tempos": tempos,
        "octave_shifts": octave_shifts,
        "dynamics": dynamics,
        "pedals": pedals,
        "wedges": wedges,
        "arpeggios": arpeggios,
        "ornaments": ornaments,
        "fermatas": fermatas,
    }


def diff_midi_files(before_midi: Path, after_midi: Path) -> dict[str, Any]:
    """Compare two SMF MIDI files by exact (quarter_offset, midi_pitch) NoteOn multisets."""
    b_data = read_midi(before_midi)
    a_data = read_midi(after_midi)
    bq = b_data["ticksPerQuarter"]
    aq = a_data["ticksPerQuarter"]

    b_counter = Counter((Fraction(t, bq), p) for t, p, _, _ in b_data["notes"])
    a_counter = Counter((Fraction(t, aq), p) for t, p, _, _ in a_data["notes"])

    removed_raw = b_counter - a_counter
    added_raw = a_counter - b_counter

    # Pair onset-matched pitch substitutions where same beat has both removed & added pitches
    rem_by_q: dict[Fraction, list[int]] = {}
    for (q_off, p), cnt in sorted(removed_raw.items()):
        rem_by_q.setdefault(q_off, []).extend([p] * cnt)
    add_by_q: dict[Fraction, list[int]] = {}
    for (q_off, p), cnt in sorted(added_raw.items()):
        add_by_q.setdefault(q_off, []).extend([p] * cnt)

    pitch_substitutions: list[dict[str, Any]] = []
    removed_only: list[dict[str, Any]] = []
    added_only: list[dict[str, Any]] = []

    for q_off in sorted(set(rem_by_q) | set(add_by_q)):
        r_list = sorted(rem_by_q.get(q_off, []))
        a_list = sorted(add_by_q.get(q_off, []))
        if r_list and a_list:
            pitch_substitutions.append(
                {
                    "quarter": str(q_off),
                    "before_midi": r_list,
                    "after_midi": a_list,
                    "before_pitches": [_midi_name(p) for p in r_list],
                    "after_pitches": [_midi_name(p) for p in a_list],
                }
            )
        elif r_list:
            removed_only.append(
                {
                    "quarter": str(q_off),
                    "midi": r_list,
                    "pitches": [_midi_name(p) for p in r_list],
                }
            )
        elif a_list:
            added_only.append(
                {
                    "quarter": str(q_off),
                    "midi": a_list,
                    "pitches": [_midi_name(p) for p in a_list],
                }
            )

    return {
        "before_midi": str(before_midi),
        "after_midi": str(after_midi),
        "before_note_ons": len(b_data["notes"]),
        "after_note_ons": len(a_data["notes"]),
        "before_quarters": str(Fraction(b_data["ticks"], bq)),
        "after_quarters": str(Fraction(a_data["ticks"], aq)),
        "pitch_substitution_onsets": len(pitch_substitutions),
        "removed_note_ons": sum(removed_raw.values()),
        "added_note_ons": sum(added_raw.values()),
        "pitch_substitutions": pitch_substitutions,
        "removed_only": removed_only,
        "added_only": added_only,
    }


def diff_scores(
    before_path: Path,
    after_path: Path,
    *,
    before_midi: Path | None = None,
    after_midi: Path | None = None,
) -> dict[str, Any]:
    """Compare two MusicXML/MXL versions measure-by-measure, highlighting pitch, duration, tie, onset, and structural deltas."""
    b_root, b_ns, b_count = read_score_file(before_path)
    a_root, a_ns, a_count = read_score_file(after_path)
    b_states = iter_measure_states(b_root, b_ns)
    a_states = iter_measure_states(a_root, a_ns)

    changed_measures: list[int] = []
    measure_diffs: list[dict[str, Any]] = []
    total_pitch_changes = 0
    total_added = 0
    total_removed = 0
    total_duration_changes = 0
    total_tie_changes = 0
    total_structural_changes = 0

    max_count = max(b_count, a_count)
    for idx in range(max_count):
        ordinal = idx + 1
        b_st = b_states[idx] if idx < b_count else None
        a_st = a_states[idx] if idx < a_count else None
        label = (a_st.number if a_st else (b_st.number if b_st else str(ordinal)))

        b_groups = (
            _measure_event_groups(b_st.element, b_ns, b_st.divisions, ordinal) if b_st is not None else {}
        )
        a_groups = (
            _measure_event_groups(a_st.element, a_ns, a_st.divisions, ordinal) if a_st is not None else {}
        )
        b_struct = _measure_structure_snapshot(b_st.element, b_ns, b_st.divisions) if b_st is not None else {}
        a_struct = _measure_structure_snapshot(a_st.element, a_ns, a_st.divisions) if a_st is not None else {}

        structural_changes: list[dict[str, Any]] = []
        for kind in (
            "barlines",
            "clefs",
            "keys",
            "times",
            "tempos",
            "octave_shifts",
            "dynamics",
            "pedals",
            "wedges",
            "arpeggios",
            "ornaments",
            "fermatas",
        ):
            b_val = b_struct.get(kind, [])
            a_val = a_struct.get(kind, [])
            if b_val != a_val:
                structural_changes.append({"kind": kind, "before": b_val, "after": a_val})
        total_structural_changes += len(structural_changes)

        if b_groups == a_groups and not structural_changes:
            continue

        pitch_changes: list[dict[str, Any]] = []
        duration_changes: list[dict[str, Any]] = []
        tie_changes: list[dict[str, Any]] = []
        added: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []

        all_keys = sorted(
            set(b_groups) | set(a_groups),
            key=lambda k: (k[0], k[1], Fraction(k[2])),
        )
        for staff, voice, onset_str in all_keys:
            b_evs = b_groups.get((staff, voice, onset_str), [])
            a_evs = a_groups.get((staff, voice, onset_str), [])
            if b_evs == a_evs:
                continue

            b_pitches = [e["midi"] for e in b_evs]
            a_pitches = [e["midi"] for e in a_evs]
            if b_evs and a_evs and b_pitches != a_pitches:
                # Same onset has different pitches (catches 1-step pitch slips even when note count is identical!)
                pitch_changes.append(
                    {
                        "staff": staff,
                        "voice": voice,
                        "onset": onset_str,
                        "before": [e["pitch"] for e in b_evs],
                        "after": [e["pitch"] for e in a_evs],
                        "before_midi": b_pitches,
                        "after_midi": a_pitches,
                    }
                )
                total_pitch_changes += max(len(b_evs), len(a_evs))
            elif b_evs and a_evs and b_pitches == a_pitches:
                b_durs = [e["duration"] for e in b_evs]
                a_durs = [e["duration"] for e in a_evs]
                b_ties = [e["tie"] for e in b_evs]
                a_ties = [e["tie"] for e in a_evs]
                if b_durs != a_durs:
                    duration_changes.append(
                        {
                            "staff": staff,
                            "voice": voice,
                            "onset": onset_str,
                            "pitches": [e["pitch"] for e in a_evs],
                            "before_durations": b_durs,
                            "after_durations": a_durs,
                        }
                    )
                    total_duration_changes += len(a_evs)
                if b_ties != a_ties:
                    tie_changes.append(
                        {
                            "staff": staff,
                            "voice": voice,
                            "onset": onset_str,
                            "pitches": [e["pitch"] for e in a_evs],
                            "before_ties": b_ties,
                            "after_ties": a_ties,
                        }
                    )
                    total_tie_changes += len(a_evs)
            elif a_evs and not b_evs:
                added.append(
                    {
                        "staff": staff,
                        "voice": voice,
                        "onset": onset_str,
                        "pitches": [e["pitch"] for e in a_evs],
                        "midi": a_pitches,
                        "durations": [e["duration"] for e in a_evs],
                    }
                )
                total_added += len(a_evs)
            elif b_evs and not a_evs:
                removed.append(
                    {
                        "staff": staff,
                        "voice": voice,
                        "onset": onset_str,
                        "pitches": [e["pitch"] for e in b_evs],
                        "midi": b_pitches,
                        "durations": [e["duration"] for e in b_evs],
                    }
                )
                total_removed += len(b_evs)

        changed_measures.append(ordinal)
        measure_diffs.append(
            {
                "measure_ordinal": ordinal,
                "measure_label": label,
                "pitch_changes": pitch_changes,
                "duration_changes": duration_changes,
                "tie_changes": tie_changes,
                "structural_changes": structural_changes,
                "added": added,
                "removed": removed,
            }
        )

    midi_diff: dict[str, Any] | None = None
    if before_midi is not None and after_midi is not None and before_midi.is_file() and after_midi.is_file():
        midi_diff = diff_midi_files(before_midi, after_midi)

    return {
        "schema_version": "score2audio-diff-v1",
        "before_path": str(before_path),
        "after_path": str(after_path),
        "before_sha256": sha256_file(before_path),
        "after_sha256": sha256_file(after_path),
        "before_measure_count": b_count,
        "after_measure_count": a_count,
        "changed_measures": changed_measures,
        "summary": {
            "changed_measure_count": len(changed_measures),
            "pitch_changes": total_pitch_changes,
            "duration_changes": total_duration_changes,
            "tie_changes": total_tie_changes,
            "structural_changes": total_structural_changes,
            "added_notes": total_added,
            "removed_notes": total_removed,
            "before_note_ons": expected_sounding_note_ons(b_root, b_ns),
            "after_note_ons": expected_sounding_note_ons(a_root, a_ns),
        },
        "measures": measure_diffs,
        "midi_diff": midi_diff,
    }
