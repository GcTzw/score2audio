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
| `TUPLET_SCOPE_REVIEW` | advisory | Contiguous 3:2 notes continue after a closed triplet marker | Inspect crop; fix grouping via `set_tuplet_group` if misread; always gated by MuseScore MIDI preflight. |
| `ENGINE_NOTE_DISAGREEMENT` | blocker | Primary and secondary OMR engines disagree in this measure | Inspect crop + `alt_engine_events`; arbitrate strictly against original PDF crop. |
| `TOTAL_MEASURE_COUNT` / `MERGED_MEASURE_CANDIDATE` | blocker | Missing barline merged two source measures into one | Inspect candidate crop; if structural split is complex, hand off to MuseScore via `panel`. |
| `UNPRINTED_DYNAMIC_OVERRIDE` | warning | Hidden `sound@dynamics` without printed `<dynamics>` | Check source crop; replace with printed `set_dynamic` only if genuinely printed. |
| `AUDIO_SUSPECT_MEASURE` | warning | A2 acoustic comparison flagged register or low-coverage interval | Inspect crop for `8va` shift, wrong accidental, or repeat mismatch; never invent notes from audio alone. |
