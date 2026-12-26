"""End-to-end CLI smoke tests (fake engines), issue bundler privacy, offline panel, and watch auto-resume."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from xml.etree import ElementTree as ET
import zipfile

from score2audio.cli import main as cli_main
from score2audio.pipeline import (
    apply_patch_to_job,
    audit_job,
    ingest_job,
    pack_job,
    panel_job,
    render_and_verify_job,
    semantics_job,
    watch_job,
)
from score2audio.workspace import JobWorkspace, sha256_file

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _make_fake_engines(d: Path) -> tuple[Path, Path]:
    omr = d / "fake omr"
    synth = d / "fake synth"
    omr.write_text(
        """#!/usr/bin/env python3
import os, pathlib, shutil, sys, time
assert sys.argv[-2] == '--'
out = pathlib.Path(sys.argv[sys.argv.index('-output') + 1])
mode = os.environ.get('MODE', '')
if mode == 'timeout':
    time.sleep(10)
if mode == 'error':
    sys.exit(42)
shutil.copyfile(os.environ['TEST_SCORE'], out / 'score.musicxml')
if mode == 'split':
    shutil.copyfile(os.environ['TEST_SCORE'], out / 'second.musicxml')
""",
        encoding="utf-8",
    )
    synth.write_text(
        """#!/usr/bin/env python3
import os, pathlib, sys, wave
out = pathlib.Path(sys.argv[sys.argv.index('-o') + 1])
inp = pathlib.Path(sys.argv[-1])
assert inp.exists()
mode = os.environ.get('MODE', '')
if mode == 'bad-audio':
    out.write_bytes(b'not an audio file')
elif out.suffix == '.mid':
    # Minimal valid SMF with one C4 note-on/off
    trk = bytes([0x00, 0x90, 0x3C, 0x50, 0x83, 0x60, 0x80, 0x3C, 0x00, 0x00, 0xFF, 0x2F, 0x00])
    hdr = b'MThd' + (6).to_bytes(4, 'big') + (0).to_bytes(2, 'big') + (1).to_bytes(2, 'big') + (480).to_bytes(2, 'big')
    out.write_bytes(hdr + b'MTrk' + len(trk).to_bytes(4, 'big') + trk)
elif out.suffix == '.wav':
    with wave.open(str(out), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes((b'\\x00\\x00' if mode == 'silent' else b'\\x01\\x00') * 800)
else:
    out.write_bytes(bytes([255, 251, 144, 100]) + bytes(400))
""",
        encoding="utf-8",
    )
    omr.chmod(0o755)
    synth.chmod(0o755)
    return omr, synth


class TestPipelineSmokeAndHybridFlow(unittest.TestCase):
    def test_legacy_smoke_cli_contracts(self) -> None:
        fixture = FIXTURES / "engine-samples" / "Practice-Demo.musicxml"
        with tempfile.TemporaryDirectory(prefix="score2audio ") as td:
            d = Path(td)
            score = d / "測試 鋼琴.musicxml"
            score.write_bytes(fixture.read_bytes())
            pdf = d / "完整 樂曲.pdf"
            pdf.write_bytes(b"%PDF-1.4\nsynthetic input used only by fake OMR\n")
            omr, synth = _make_fake_engines(d)
            count = 0

            def run_check(
                inp: Path,
                expected: int = 0,
                extra: tuple[str, ...] = (),
                mode: str = "",
                expected_tempo: int | None = None,
            ) -> Path | None:
                nonlocal count
                count += 1
                out = d / f"job-{count}"
                env = {
                    **os.environ,
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                    "TEST_SCORE": str(score),
                    "MODE": mode,
                }
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "score2audio",
                        "run",
                        str(inp),
                        "--out",
                        str(out),
                        "--audiveris",
                        str(omr),
                        "--musescore",
                        str(synth),
                        *extra,
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(proc.returncode, expected, (proc.args, proc.stdout, proc.stderr))
                if out.exists() and list(out.iterdir()):
                    (job,) = out.iterdir()
                    if expected == 0:
                        audio_p = Path(proc.stdout.strip())
                        self.assertTrue(audio_p.is_file())
                        if expected_tempo is not None:
                            pb = audio_p.parent / "playback.musicxml"
                            sound = ET.parse(pb).find(".//sound")
                            assert sound is not None
                            self.assertEqual(sound.attrib["tempo"], str(expected_tempo))
                    return job
                return None

            run_check(pdf, expected_tempo=88)
            run_check(score, extra=("--format", "wav", "--tempo", "72"), expected_tempo=72)

            marked = d / "marked.musicxml"
            marked.write_text(
                score.read_text(encoding="utf-8").replace(
                    "</attributes>",
                    "</attributes><direction><direction-type><words>Tempo</words></direction-type><sound tempo='119'/></direction>",
                ),
                encoding="utf-8",
            )
            run_check(marked, extra=("--tempo", "72"), expected_tempo=119)

            mxl = d / "compressed.mxl"
            with zipfile.ZipFile(mxl, "w") as z:
                z.writestr(
                    "META-INF/container.xml",
                    '<container><rootfiles><rootfile full-path="demo.xml" media-type="application/vnd.recordare.musicxml+xml"/></rootfiles></container>',
                )
                z.write(score, "demo.xml")
            run_check(mxl)

            run_check(pdf, expected=4, mode="split")
            run_check(pdf, expected=4, mode="error")
            run_check(pdf, expected=4, extra=("--timeout", "1"), mode="timeout")
            run_check(score, expected=5, mode="bad-audio")
            run_check(score, expected=5, extra=("--format", "wav"), mode="silent")
            run_check(d / "not-there.pdf", expected=2)
            bad = d / "bad.pdf"
            bad.write_bytes(b"a")
            run_check(bad, expected=2)
            broken = d / "broken.musicxml"
            broken.write_text("<notxml", encoding="utf-8")
            run_check(broken, expected=4)

            # Missing musescore tool returns 3
            self.assertEqual(
                cli_main(["run", str(score), "--out", str(d / "missing-ms"), "--musescore", str(d / "not-a-tool")]),
                3,
            )

            # Reference counts + strict mode + octave checks
            ref = d / "counts.json"
            ref.write_text(
                json.dumps(
                    {
                        "schema": "score2audio-noteheads-v1",
                        "sourceSha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
                        "pages": [[6, 2]],
                    }
                ),
                encoding="utf-8",
            )
            run_check(pdf, expected=0, extra=("--strict", "--reference-counts", str(ref), "--pdf-dpi", "400"))

            ref.write_text(
                json.dumps(
                    {
                        "schema": "score2audio-noteheads-v1",
                        "sourceSha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
                        "pages": [[6, 3]],
                    }
                ),
                encoding="utf-8",
            )
            run_check(pdf, expected=4, extra=("--strict", "--reference-counts", str(ref)))
            run_check(pdf, expected=0, extra=("--reference-counts", str(ref)))

            octaves = d / "ottava.musicxml"
            octaves.write_text(
                score.read_text(encoding="utf-8").replace(
                    '<barline location="left">',
                    '<direction><direction-type><octave-shift type="down" size="8"/></direction-type><staff>1</staff></direction><barline location="left">',
                ),
                encoding="utf-8",
            )
            run_check(octaves, expected=4, extra=("--strict",))

            closed = d / "ottava-closed.musicxml"
            closed.write_text(
                octaves.read_text(encoding="utf-8").replace(
                    '<barline location="right">',
                    '<direction><direction-type><octave-shift type="stop" size="8"/></direction-type><staff>1</staff></direction><barline location="right">',
                ),
                encoding="utf-8",
            )
            run_check(closed, expected=0, extra=("--strict",))

            # Source files remain untouched
            self.assertEqual(score.read_bytes(), fixture.read_bytes())

    def test_hybrid_ai_workflow_bundle_privacy_panel_and_watch(self) -> None:
        ex = FIXTURES / "review-panel" / "example"
        score_src = ex / "recognized.musicxml"
        pdf_src = ex / "Demo-Source.pdf"
        ref_src = ex / "reference.json"

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = _make_fake_engines(d)
            job_dir = d / "hybrid-job"

            # Stage 1: Ingest
            ws, manifest = ingest_job(
                score_src,
                job_dir,
                source_pdf=pdf_src,
                reference_path=ref_src,
                auto_vector_ref=False,
            )
            # Stage 2: Audit detects missing tempo marks
            audit_rep, _ = audit_job(ws)
            self.assertGreater(audit_rep.quality_issue_count, 0)
            self.assertTrue(any(i.code == "TEMPO_MARK_REVIEW" for i in audit_rep.quality_issues))

            # Stage 3: Pack minimal-disclosure bundle + zip (must NEVER include full source PDF)
            bundle, bundle_path, zip_path = pack_job(ws, create_zip=True)
            self.assertEqual(bundle.total_issues, audit_rep.quality_issue_count)
            assert zip_path is not None and zip_path.is_file()
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                self.assertIn("issue-bundle.json", names)
                self.assertIn("patch-schema.json", names)
                self.assertFalse(any(n.endswith(".pdf") for n in names))

            # Stage 4: AI proposes score-patch-v1 fixing both tempo marks (m1=72, m3=96 at offset 2)
            ai_patch = {
                "schema_version": "score2audio-patch-v1",
                "job_id": manifest.job_id,
                "author": {"kind": "ai", "model": "gemini-pro", "pass_name": "symbol_visual_review"},
                "bindings": bundle.bindings.model_dump(mode="json"),
                "operations": [
                    {
                        "id": "op-m1-tempo",
                        "issue_id": bundle.items[0].issue_id,
                        "op": "set_tempo",
                        "target": {"measure": 1, "onset_quarter": "0"},
                        "after": {"beat_unit": "quarter", "bpm": 72},
                        "confidence": 0.96,
                        "evidence": "Source score shows quarter=72 at start of measure 1.",
                    },
                    {
                        "id": "op-m3-tempo",
                        "issue_id": bundle.items[-1].issue_id,
                        "op": "set_tempo",
                        "target": {"measure": 3, "onset_quarter": "2"},
                        "after": {"beat_unit": "quarter", "bpm": 96},
                        "confidence": 0.95,
                        "evidence": "Source score shows quarter=96 at beat 3 of measure 3.",
                    },
                ],
            }
            patch_file = d / "ai-patch.json"
            patch_file.write_text(json.dumps(ai_patch, ensure_ascii=False, indent=2), encoding="utf-8")

            # Offline HTML panel renders with strict CSP & zero external URLs
            html_path = panel_job(ws, patch_path=patch_file)
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn("default-src 'none'", html_text)
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            self.assertIn("op-m1-tempo", html_text)

            # Stage 4b + 5 + 6 via `watch` auto-resume listener
            watch_result: dict = {}

            def run_watcher() -> None:
                rc, res = watch_job(
                    ws,
                    fmt="mp3",
                    musescore_exe=synth,
                    wait_seconds=10,
                    poll_interval=0.1,
                    settle_seconds=0.15,
                )
                watch_result["rc"] = rc
                watch_result["res"] = res

            t = threading.Thread(target=run_watcher, daemon=True)
            t.start()
            time.sleep(0.2)
            (ws.inbox_dir / "score-patch.json").write_bytes(patch_file.read_bytes())
            t.join(timeout=8)

            self.assertEqual(watch_result.get("rc"), 0, watch_result)
            self.assertEqual(watch_result["res"]["status"], "preview_ready")
            self.assertIsNotNone(watch_result["res"]["audio_path"])

            # Verify semantics runs cleanly on patched score
            sem, _ = semantics_job(ws)
            self.assertEqual(len(sem.tempo_marks), 2)


if __name__ == "__main__":
    unittest.main()
