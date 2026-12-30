---
name: score2audio
description: Convert a local sheet music PDF or MusicXML into a verified audio performance by interleaving deterministic Score2Audio v2 CLI tools with targeted AI visual/musical review and guardrailed declarative patches. Use on Windows, macOS, or Linux when converting scores, auditing OMR errors, applying score patches, or verifying playback.
---
# Score2Audio v2 — Hybrid Tool + AI Score-to-Audio Workflow

Use this skill to turn a local piano score (`.pdf`, `.musicxml`, or `.mxl`) into verified playable audio while preserving strict accuracy guardrails and local privacy.

## Non-Negotiable Guardrails

1. **Never edit raw MusicXML directly or rewrite a full score from memory.** All AI edits MUST be emitted as a validated `score2audio-patch-v1` JSON file (conforming to `references/patch-schema.json`) and applied via `score2audio apply`.
2. **Never guess notes you cannot clearly see.** If a cropped measure image is blurry, missing, or musically ambiguous, set `confidence < 0.85` or put the ambiguity in `questions_for_human` and open the offline review panel (`score2audio panel`) for the user to decide.
3. **Never overwrite source files or fake verification.** Keep job directories outside the git repository; never claim "note-for-note verified" unless `evidence_level` is `verified_oracle` or `human_verified`.
4. **Loop cap:** At most **2 automatic AI patch rounds** per stage. If blockers remain after 2 rounds, stop, generate the offline HTML panel, and hand off cleanly to the user.
5. **Strict context isolation for independent oracle reading:** The main agent (which has seen OMR MusicXML, audit reports, patches, diffs, rendered crops, or MIDI) MUST NEVER author or edit the independent reading (`work.json`) itself. Always delegate source-only reading to a **fresh, clean-context subagent** (never fork/inherit conversation history) — or if the host tool has no subagents, hand off to a brand-new separate chat or human reader. An AI reader MUST set `source: "independent_ai"` and `review_status: "independent"` (or `"pending"`); NEVER forge `review_status: "human_confirmed"`.

## Step-by-Step Interleaved Workflow

### Step 0 — Environment Check (Deterministic Tool)
Run:
```bash
score2audio doctor --json
```
- Verify OS (`Windows` / `Darwin` / `Linux`) and confirm required engines (`musescore`, `ffmpeg`, plus `audiveris` or `homr`/`oemer` if input is `.pdf`).
- If a required tool is missing, show the user its exact OS-specific `install_hint` from the JSON output and stop until installed.

### Step 1 — Ingest & Initial Translation (Deterministic Tool)
Create a fresh job directory outside any git repo (never reuse an existing directory):
```bash
score2audio ingest "<input_score>" --job "<job_dir>" --json
```
- For scanned PDFs where a secondary OMR engine (`homr` or `oemer`) is installed, pass `--alt-omr homr` (or `--alt-omr oemer`) so dual-engine disagreement can localize errors automatically without vector fonts.
- If the user has an explicit vector reference JSON or second MusicXML, pass `--reference` or `--compare-score`.

### Step 2 — Deterministic Audit (Deterministic Tool)
```bash
score2audio audit "<job_dir>" --json
```
- Inspect `quality_issues` and `rhythm_advisories` (consult `references/error-codes.md`).
- If `quality_issue_count == 0` and `rhythm_advisories` is empty, skip directly to **Step 5 (AI Semantic Review)**.

### Step 3 — Extract Minimal-Disclosure Issue Bundle (Deterministic Tool)
```bash
score2audio pack "<job_dir>" --json
```
- Read the generated `issue-bundle.json`.
- For each issue item, inspect ONLY its local `source_crop_path`, `rendered_crop_path`, `measure_xml`, `context_summary`, and `alt_engine_events` (if present). Do not read or transmit unrelated pages.

### Step 4 — AI Active Enhancement Pass 1: Visual & Symbol Proofing (AI -> Deterministic Gate)
Compare each suspect measure's original crop against the recognized MusicXML and rendered crop:
- Focus on high-impact OMR errors: missing accidentals (`set_note_pitch`), octave shifts (`set_octave_shift`), wrong durations/tuplets (`set_note_duration`, `set_tuplet_group`), multi-voice overflows or voice collapses (`replace_measure_voice`, specifying `target.staff`, `target.voice`, `before` lock such as `note_count`/`total_quarters`, and `after.events` with `onset`/`dur`/`pitch` or `rest: true` plus optional `beam`/`stem`/`print_object` and `after.auto_beam` — the engine automatically rebuilds exact `<backup>`/`<forward>` timelines and meter-aware beams), missing tempo marks (`set_tempo`), or key/time signature errors (`set_key_signature`, `set_time_signature`).
- Check `crop_status` on each bundle item: only treat visual inspection as full side-by-side when `crop_status == "ok"` (both `source_crop_path` and `rendered_crop_path` present). If `crop_status == "partial"`, read `crop_note` and do not assume missing source crops match the rendered crop.
- Write a strict `score2audio-patch-v1` JSON file using the exact `bindings` from `issue-bundle.json` (never alter hashes).
- Every `set_note_pitch` or `remove_note_or_rest` MUST include an exact `before` snapshot matching the XML.
- Every operation MUST include realistic `confidence` (`0.0`–`1.0`) and concise `evidence`.

Apply through the deterministic gate:
```bash
score2audio apply "<job_dir>" --patch "<patch_file>" --min-confidence 0.85 --json
```
- If `status == "rejected"`, inspect `errors` (e.g., beat-duration conservation failure, stale `before` lock, or duplicate `(measure, voice)` `replace_measure_voice` targeting a cross-staff voice — merge cross-staff events for the same voice into one operation with per-event `staff`), fix the patch, and retry (at most 2 rounds).
- In `replace_measure_voice`, closed 3:2 triplets (such as three `1/6`-quarter 16th triplets) automatically infer `<type>`, `<time-modification>`, and `<notations><tuplet type="start|stop"/>`; for other ratios (e.g., 5:4, 6:4), provide `actual_notes`, `normal_notes`, and `tuplet_type` (`"start"` / `"stop"`) on each event.
- Single patches support up to 512 operations; for large full-score repairs you may also pass `--patch batch1.json --patch batch2.json` to validate and apply multiple batches atomically in one version. When deriving patches from a frozen independent reading (`reading-NNNN.json`), pass `--reference "<ref_dir>/reading-NNNN.json"` and bind `bindings.reference_sha256` to the `reading_sha256` returned by `oracle import` / `oracle audit` so stale readings are rejected.
- After applying a patch, inspect the auto-generated `diff_report` (`patch-rNNN-diff.json`) or run `score2audio diff "<job_dir>" --panel --json` to verify exact `pitch_changes`, `duration_changes`, `tie_changes`, and `structural_changes` alongside 3-way (`source` / `before` / `after`) crops — coverage counts alone cannot catch 1-step pitch slips.
- Re-run `score2audio audit "<job_dir>" --json` to confirm the targeted issues are cleared.
- If a remaining `warning` or `advisory` (such as a genuine extreme bass note in `CLEF_REGISTER_ANOMALY`) has been visually verified against the source crop as faithful to the original score, record a measure-XML-hash-bound acknowledgement via `score2audio ack "<job_dir>" --measure <ord> --code <CODE> --note "<reason>" --json` (blockers can never be acknowledged, and editing that measure automatically invalidates the acknowledgement).
- If `status == "deferred_to_human"` or blockers remain after 2 rounds, run `score2audio panel "<job_dir>" --patch "<patch_file>"` and ask the user to review the offline HTML and save `approved-patch.json` (or `confirmed.musicxml`) into `<job_dir>/inbox/`.

### Step 5 — AI Active Enhancement Pass 2: Performance Semantics Review (Tool -> AI -> Gate)
```bash
score2audio semantics "<job_dir>" --json
```
Inspect the structured semantics summary:

- Review `source_review` against the crops. Check ending numbers above the staff and repeat dots before interpreting lower lines as endings. Inspect pedal hooks below the staff, lyric positions, and supported dynamic glyphs. Missing glyphs alone never justify removal.
- Use `pitch_ties` on individual pitches in `replace_measure_voice` events. For `restore_printed_notation`, lock the staff's pitched note count and locate the printed arpeggiate or fermata by onset. Use `replace_octave_boundaries` with a complete `before.shifts` snapshot and beat-aligned `after.boundaries`. Check both sides of system breaks.
- Inspect `wedge_issues` and verify printed crescendo or diminuendo endpoints via independent velocity relations. Record source-backed rolls in measure `arpeggios` with onset, MIDI pitches, direction and max_spread in quarters before freezing the reading. Keep candidate timing out of the independent reading.
- Check `note_review` for partial chord ties and short notes. Confirm low ledger lines are fully visible before approving pitch.
- When `midi_check.onset_shift` is present, check both start measures and the preceding bar for `MEASURE_DURATION_UNDERFILL` before fixing individual deltas. Recompare all notes after correcting timing.
- Check `repeats_and_endings`: verify forward/backward repeats and 1st/2nd endings are properly paired. To remove a spurious OMR ending/repeat while keeping final barlines intact, emit `set_repeat_or_ending` with a `before` lock (e.g. `before: {"location": "left", "ending_number": "1", "ending_type": "start"}`) and `after: {"location": "left", "remove_ending": true}` (or `"remove_repeat": true`).
- Check `tempo_marks`: verify explicit printed tempos are present and placed at the intended measures (cross-check `tempoCandidates` from `reference.vector.json` when available).
- Check `ornaments`, `fermatas`, and `dynamics` density: Audiveris often hallucinates trills, inverted mordents, fermatas, or excess `p`/`f` dynamics from lyrics or non-music glyphs. Cross-check against source crops and (for vector PDFs) `smuflMarks` / glyph font positions in `reference.vector.json`. Remove verified false markings safely via `remove_spurious_marks` with exact `before` locks (`dynamics`, `ornaments`, `holds`) and `after` (`keep_dynamics`, optional `keep_ornaments` / `keep_holds`).
- Check `dynamic_like_lyrics`: confirm lyrics such as `"ff"` or `"mp"` were not misclassified as dynamics.
- Check `unprinted_dynamic_overrides`: flag any hidden `sound@dynamics` overrides not backed by printed score markings.
- Check `pedals` and `octave_shifts`: verify start/stop pairing.
- If concrete semantic fixes are evidenced by the source score, emit a second `score2audio-patch-v1` (with `author.pass_name = "semantic_review"`) and apply via `score2audio apply`. Do NOT invent expressive markings absent from the original score.

### Step 6 — Render, MIDI Preflight & Layered Verification (Deterministic Tool + Diagnostics)
```bash
score2audio render "<job_dir>" --format mp3 --strict --json
```
- `--strict` blocks on `blocker`-severity issues by default (`--fail-on blocker`); pass `--fail-on warning` to also gate on warnings, or `--no-strict` to produce a diagnostic preview while preserving all audit findings.
- Pass `--oracle "<oracle.json>"` only for an independently authored complete reference produced via **Step 7** below.
- Pass `--reference-audio "<local_recording>"` only when the user supplies a licensed local audio file.
- If `rhythm_preflight == "blocked"`, inspect the error hint (which extracts the failing measure from MuseScore stderr/app logs) and affected tuplet/timeline measures (`TUPLET_SCOPE_REVIEW` / `MEASURE_TIMELINE_CORRUPTION`), pack crops, and either rebuild the voice via `replace_measure_voice` or hand off to the user.
- If `status == "playback_mismatch"` with `midi.playback_coverage`, `midi.playback_overlength`, or `midi.note_coverage`, inspect `midi_check.coverage` and `midi_check.failures`: fix spurious endings/repeats, multi-voice overflows, or silent voices and re-render.
- **Inspect `midi_check.diagnostics` even when coverage passes:** check `excess_note_on_measures` and `rapid_alternation_measures` (rapid 60ms flutter from fake trills/mordents), `transient_tempo_drops` (sudden half-speed dips from fake fermatas), and `velocity_jump_measures` (sudden >= 30 MIDI velocity swings from fake dynamics). Cross-check flagged measures against source crops and clean spurious marks via `remove_spurious_marks`.
- If `suspect_measures_from_audio` is non-empty (from A2 acoustic comparison), run `score2audio pack "<job_dir>" --extra-measure <m1> ... --extra-source audio_a2 --json` once to visually inspect those exact measures for register (`8va`) or missing-note errors, without ever copying notes blindly from the recording. For manual spot checks without A2 reference audio, omit `--extra-source` (defaults to `manual` -> `MANUAL_REVIEW_MEASURE`).

### Step 7 — Independent Note-by-Note Oracle Verification (Default for Full Conversions; Isolated Subagent Protocol)
Run this step by default for full-fidelity PDF conversions; skip it ONLY when the user explicitly requests a quick listening preview (`preview_ready` / `structure_verified`). See [`docs/oracle-builder.md`](../../docs/oracle-builder.md) for full schema rules.

1. **Prepare a source-only pack (Main Agent):**
   ```bash
   score2audio oracle prepare "<input_pdf>" --out "<ref_dir>" --json
   ```
   Keep `<ref_dir>` separate from `<job_dir>`.
2. **Spawn a clean-context blind-reader subagent (Context Firewall):**
   - Launch a **fresh subagent with zero inherited conversation history** (do NOT fork the current session). If your host AI client does not support subagents, stop and ask the user to open a brand-new chat (or perform human reading) using only `<ref_dir>`.
   - **Allowed inputs for the blind-reader subagent ONLY:**
     - `<ref_dir>/crops/mNNNN-source.png` (for the requested measure range or full score)
     - `<ref_dir>/reading.json` (blank template)
     - Format specification (`docs/oracle-builder.md` or `score2audio schema reading`)
   - **Strictly forbidden in the subagent prompt or file access:**
     - NEVER reveal `<job_dir>`, OMR MusicXML, patches, `patch-diff.json`, MuseScore rendered crops, candidate MIDI, audit issues, or hints about suspected pitches/errors.
   - **Required provenance in `work.json`:**
     - The blind-reader subagent writes `<ref_dir>/work.json` with `source: "independent_ai"`, `author: "<model-or-role>"`, and per-measure `review_status: "independent"` (or `"pending"` whenever illegible or `confidence < 0.85`).
     - NEVER set `review_status: "human_confirmed"` or invent a `reviewer` name on behalf of a human.
3. **Freeze, audit, and compare (Main Agent):**
   ```bash
   score2audio oracle import "<ref_dir>" "<ref_dir>/work.json" --json
   # For scoped spot checks (selected measures only -> partial_match):
   score2audio oracle audit "<ref_dir>" --measure <m1> --measure <m2> --json
   score2audio oracle compare "<ref_dir>" "<candidate_mid>" --measure <m1> --measure <m2> --panel --job "<job_dir>" --json
   # For complete score verification (all measures ready -> verified_oracle):
   score2audio oracle audit "<ref_dir>" --json
   score2audio oracle compile "<ref_dir>" --format v1 --json
   score2audio render "<job_dir>" --format mp3 --strict --oracle "<ref_dir>/oracle.json" --json
   ```
4. **No reverse contamination:** If `oracle compare` reports `playback_mismatch`, NEVER feed `comparison.json` or candidate MIDI back to the blind-reader subagent to "adjust the reference" toward the candidate. Inspect `comparison.html` against the original source crop: either patch `<job_dir>` if the candidate score is wrong, or ask the user to adjudicate/confirm the measure if the reading itself has a typo.
5. **Separate repair basis from final verification oracle (no shared blind spots):** If an `independent_ai` reading was used to generate repair patches for `<job_dir>`, that reading becomes a **repair basis** and MUST NOT be reused to claim final independent verification (shared misreadings — such as inner-voice echo notes, in-measure ties, hollow half/dotted-half noteheads, or sustained notes beneath rests — will report false "0 diff"). Final independent verification must come from a separate blind reader who did not participate in patching (or human confirmation), explicitly checking per voice: hollow noteheads, in-measure ties, sustained tones under rests, and release timestamps.

## Final Report Format to User
Always state clearly:
1. Final verification `status` (`verified_oracle` / `preview_ready` / `needs_review` / `blocked`), `evidence_level` (`preview_ready` / `structure_verified` / `cross_checked` / `verified_oracle` / `human_verified`), and output paths.
2. Summary of every applied AI patch operation (measure, change, evidence), any `score2audio ack` acknowledgements, and any deferred/human questions.
3. Oracle verification scope (skipped quick preview vs partial measures vs full score), differences found, pending measures, and remaining limitations (e.g., `independent_ai` vs `human_confirmed`, or whether reference audio was used).
