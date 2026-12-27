---
name: score2audio
description: Convert a local sheet music PDF or MusicXML into a verified audio performance by interleaving deterministic Score2Audio v2 CLI tools with targeted AI visual/musical review and guardrailed declarative patches. Use on Windows, macOS, or Linux when converting scores, auditing OMR errors, applying score patches, or verifying playback.
---
# Score2Audio v2 — Hybrid Tool + AI Score-to-Audio Workflow

Use this skill to turn a local piano score (`.pdf`, `.musicxml`, or `.mxl`) into verified playable audio while preserving strict accuracy guardrails and local privacy.

## Non-Negotiable Guardrails

1. **Never edit raw MusicXML directly or rewrite a full score from memory.** All AI edits MUST be emitted as a validated `score2audio-patch-v1` JSON file (conforming to `references/patch-schema.json`) and applied via `score2audio apply`.
2. **Never guess notes you cannot clearly see.** If a cropped measure image is blurry, missing, or musically ambiguous, set `confidence < 0.85` or put the ambiguity in `questions_for_human` and open the offline review panel (`score2audio panel`) for the user to decide.
3. **Never overwrite source files or fake verification.** Keep job directories outside the git repository; never claim "note-for-note verified" when `status` is `preview_ready` (no independent oracle).
4. **Loop cap:** At most **2 automatic AI patch rounds** per stage. If blockers remain after 2 rounds, stop, generate the offline HTML panel, and hand off cleanly to the user.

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
- If `status == "rejected"`, inspect `errors` (e.g., beat-duration conservation failure or stale `before` lock), fix the patch, and retry (at most 2 rounds).
- After applying a patch, inspect the auto-generated `diff_report` (`patch-rNNN-diff.json`) or run `score2audio diff "<job_dir>" --panel --json` to verify exact `pitch_changes`, `duration_changes`, `tie_changes`, and `structural_changes` alongside 3-way (`source` / `before` / `after`) crops — coverage counts alone cannot catch 1-step pitch slips.
- Re-run `score2audio audit "<job_dir>" --json` to confirm the targeted issues are cleared.
- If a remaining `warning` or `advisory` (such as a genuine extreme bass note in `CLEF_REGISTER_ANOMALY`) has been visually verified against the source crop as faithful to the original score, record a measure-XML-hash-bound acknowledgement via `score2audio ack "<job_dir>" --measure <ord> --code <CODE> --note "<reason>" --json` (blockers can never be acknowledged, and editing that measure automatically invalidates the acknowledgement).
- If `status == "deferred_to_human"` or blockers remain after 2 rounds, run `score2audio panel "<job_dir>" --patch "<patch_file>"` and ask the user to review the offline HTML and save `approved-patch.json` (or `confirmed.musicxml`) into `<job_dir>/inbox/`.

### Step 5 — AI Active Enhancement Pass 2: Performance Semantics Review (Tool -> AI -> Gate)
```bash
score2audio semantics "<job_dir>" --json
```
Inspect the structured semantics summary:
- Check `repeats_and_endings`: verify forward/backward repeats and 1st/2nd endings are properly paired. To remove a spurious OMR ending/repeat while keeping final barlines intact, emit `set_repeat_or_ending` with a `before` lock (e.g. `before: {"location": "left", "ending_number": "1", "ending_type": "start"}`) and `after: {"location": "left", "remove_ending": true}` (or `"remove_repeat": true`).
- Check `tempo_marks`: verify explicit printed tempos are present and placed at the intended measures.
- Check `dynamic_like_lyrics`: confirm lyrics such as `"ff"` or `"mp"` were not misclassified as dynamics.
- Check `unprinted_dynamic_overrides`: flag any hidden `sound@dynamics` overrides not backed by printed score markings.
- Check `pedals` and `octave_shifts`: verify start/stop pairing.
- If concrete semantic fixes are evidenced by the source score, emit a second `score2audio-patch-v1` (with `author.pass_name = "semantic_review"`) and apply via `score2audio apply`. Do NOT invent expressive markings absent from the original score.

### Step 6 — Render, MIDI Preflight & Layered Verification (Deterministic Tool + Optional Audio Re-Check)
```bash
score2audio render "<job_dir>" --format mp3 --strict --json
```
- `--strict` blocks on `blocker`-severity issues by default (`--fail-on blocker`); pass `--fail-on warning` to also gate on warnings, or `--no-strict` to produce a diagnostic preview while preserving all audit findings.
- Pass `--oracle "<oracle.json>"` only for an independently authored complete reference. See [Oracle builder](../../docs/oracle-builder.md) in the repository. Use `oracle prepare` on the source PDF and give a fresh reader only the original and blank source pack. Never derive the reference from candidate XML, patches, renders, MIDI, or comparison results. Import and audit the reading before compiling it. For partial references use `oracle compare --measure` and report the selected scope only.
- Pass `--reference-audio "<local_recording>"` only when the user supplies a licensed local audio file.
- If `rhythm_preflight == "blocked"`, inspect the MuseScore preflight log and affected tuplet measures (`TUPLET_SCOPE_REVIEW`), pack crops, and either propose a targeted tuplet patch or hand off to the user.
- If `status == "playback_mismatch"` with `midi.playback_coverage`, `midi.playback_overlength`, or `midi.note_coverage`, inspect `midi_check.coverage` and `midi_check.failures`: fix spurious endings/repeats, multi-voice overflows, or silent voices and re-render.
- If `suspect_measures_from_audio` is non-empty (from A2 acoustic comparison), run `score2audio pack "<job_dir>" --extra-measure <m1> ... --extra-source audio_a2 --json` once to visually inspect those exact measures for register (`8va`) or missing-note errors, without ever copying notes blindly from the recording. For manual spot checks without A2 reference audio, omit `--extra-source` (defaults to `manual` -> `MANUAL_REVIEW_MEASURE`).

## Final Report Format to User
Always state clearly:
1. Final verification status (`verified_oracle` vs `preview_ready` vs `needs_review` vs `blocked`) and output paths.
2. Summary of every applied AI patch operation (measure, change, evidence) and any deferred/human questions.
3. Remaining limitations (e.g., whether an independent oracle or reference audio was used).
