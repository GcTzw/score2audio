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


def _measure_event_groups(measure_el, ns: str, divisions: int, ordinal: int) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """Group sounding non-grace notes by (staff, voice, onset_quarter_str)."""
    events, _ = extract_measure_events(measure_el, ns, divisions, ordinal=ordinal)
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for ev in events:
        if ev.grace or ev.midi_pitch is None:
            continue
        if ev.element.attrib.get("print-object") == "no":
            continue
        is_tie_stop = any(t.attrib.get("type") == "stop" for t in ev.element.findall(ns + "tie"))
        key = (ev.staff, ev.voice, str(ev.onset))
        groups.setdefault(key, []).append(
            {
                "midi": ev.midi_pitch,
                "pitch": _format_pitch(ev.step, ev.alter, ev.octave, ev.midi_pitch),
                "duration": str(ev.duration),
                "tie_stop": is_tie_stop,
            }
        )
    for vals in groups.values():
        vals.sort(key=lambda item: (item["midi"], item["duration"], item["tie_stop"]))
    return groups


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
    """Compare two MusicXML/MXL versions measure-by-measure, highlighting pitch, onset, and duration deltas."""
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

        if b_groups == a_groups:
            continue

        pitch_changes: list[dict[str, Any]] = []
        duration_changes: list[dict[str, Any]] = []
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
                duration_changes.append(
                    {
                        "staff": staff,
                        "voice": voice,
                        "onset": onset_str,
                        "pitches": [e["pitch"] for e in a_evs],
                        "before_durations": [e["duration"] for e in b_evs],
                        "after_durations": [e["duration"] for e in a_evs],
                    }
                )
                total_duration_changes += len(a_evs)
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
            "added_notes": total_added,
            "removed_notes": total_removed,
            "before_note_ons": expected_sounding_note_ons(b_root, b_ns),
            "after_note_ons": expected_sounding_note_ons(a_root, a_ns),
        },
        "measures": measure_diffs,
        "midi_diff": midi_diff,
    }
