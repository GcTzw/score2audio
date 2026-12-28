# Score2Audio v2 Error & Audit Code Reference

## CLI Exit Codes

| Exit Code | Meaning | Agent Action |
| --- | --- | --- |
| `0` | Success | Proceed to next stage or present final verified output. |
| `2` | Invalid input, CLI argument, or rejected patch | Read error message / `errors[]`; fix patch or input path. |
| `3` | Missing external dependency (`audiveris`, `musescore`, `ffmpeg`, etc.) | Run `score2audio doctor --json` and report OS-specific install hint. |
| `4` | OMR failure, strict audit blocker, MIDI preflight blocked, or oracle mismatch | Run `score2audio pack` to inspect suspect measures; apply patch or hand off via `score2audio panel`. |
| `5` | MuseScore render failed or audio failed validation/volumedetect | Inspect `musescore.stderr.log` in the run directory. |
| `6` | Filesystem / overwrite / lock error | Use a new job directory or verify no active `watch.lock` process. |
| `130` | Cancelled by user | Stop cleanly. |

## Audit Issue Codes

| Code | Severity | Typical Cause | Recommended AI / Tool Action |
| --- | --- | --- | --- |
| `NOTE_HEAD_COUNT` | blocker | Recognized notehead count differs from vector PDF reference | Inspect crop; fix missing/extra note or chord via `add_note_or_rest` / `remove_note_or_rest` / `set_note_duration`. |
| `TEMPO_MARK_REVIEW` | blocker | Source PDF has `♩=BPM` missing in MusicXML | Verify crop & onset; apply `set_tempo`. |
| `OCTAVE_NO_STOP` / `OCTAVE_NO_START` | blocker | Unpaired `8va` / `8vb` start or stop | Inspect crop across affected measures; add matching `set_octave_shift`. |
| `REPEAT_ENDING_STRUCTURE` | blocker | Orphaned, unclosed, overlapping, or repeat-less `<ending>` bracket | Inspect crop; remove spurious OMR ending via `set_repeat_or_ending` (`after: {"location": "...", "remove_ending": true}` with `before` lock) or complete missing `<repeat>`. |
| `MEASURE_DURATION_OVERFLOW` | blocker (≥ 1/4 beat) / warning | Voice note sum or `backup`/`forward` timeline end exceeds time signature | Inspect crop & measure XML; rebuild affected voice via `replace_measure_voice` (with `before` lock and exact `onset`/`dur`/`pitch` events) or hand off to MuseScore via `panel`. |
| `MEASURE_TIMELINE_CORRUPTION` | blocker | Cross-voice non-dyadic `<forward>`/`<backup>` misalignment, fake unclosed `<time-modification>`, or clef placed at abnormal fractional beat (causes MuseScore 2009/1320) | Inspect crop & measure XML; consolidate and rebuild fractured voices via `replace_measure_voice`. |
| `TUPLET_SCOPE_REVIEW` | advisory | Contiguous 3:2 notes continue after a closed triplet marker | Inspect crop; fix grouping via `set_tuplet_group` if misread; always gated by MuseScore MIDI preflight. |
| `ENGINE_NOTE_DISAGREEMENT` | blocker | Primary and secondary OMR engines disagree in this measure | Inspect crop + `alt_engine_events`; arbitrate strictly against original PDF crop. |
| `TOTAL_MEASURE_COUNT` / `MERGED_MEASURE_CANDIDATE` | blocker | Missing barline merged two source measures into one | Inspect candidate crop; if structural split is complex, hand off to MuseScore via `panel`. |
| `UNPRINTED_DYNAMIC_OVERRIDE` | warning | Hidden `sound@dynamics` without printed `<dynamics>` | Check source crop; replace with printed `set_dynamic` only if genuinely printed. |
| `CLEF_REGISTER_ANOMALY` | warning | Extreme ledger lines for active clef (e.g., bass clef ≥ C5 / treble clef ≤ C3) or abrupt ≥ 14-semitone single-measure register jump without clef change | Inspect source crop; fix missed clef change (`set_clef`), `8va`/`8vb` (`set_octave_shift`), or shifted pitches (`set_note_pitch` / `replace_measure_voice`), or record `score2audio ack` if verified faithful to the source score. |
| `STAFF_TEXTURE_DROP` | advisory | One staff abruptly drops to a single sustained note between active accompaniment neighbors (both ≥ 4 onsets, max ≥ 6, sum ≥ 10) while the other staff stays active | Visually compare source crop for an omitted inner accompaniment voice; never blocks `--strict`. |
| `AUDIO_SUSPECT_MEASURE` | warning | A2 acoustic comparison flagged register or low-coverage interval (`--extra-source audio_a2`) | Inspect crop for `8va` shift, wrong accidental, or repeat mismatch; never invent notes from audio alone. |
| `MANUAL_REVIEW_MEASURE` | warning | Manually requested measure inspection (`--extra-measure` without A2 reference audio) | Inspect side-by-side source and rendered crops; apply targeted patch only if crop shows a real error. |
