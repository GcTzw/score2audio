"""Audio availability must not be confused with evidence of correct playback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from tests.helpers import make_fake_engines, make_fake_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "tests/fixtures/playback-review/example-expression"


@pytest.mark.parametrize("mode", ["midi-error", "missing-midi", "bad-midi", ""])
def test_strict_preview_reports_midi_evidence(mode: str) -> None:
    with tempfile.TemporaryDirectory() as folder:
        d = Path(folder)
        _, synth = make_fake_engines(d)
        ff = make_fake_ffmpeg(d)
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), MODE=mode)
        job = d / "job"
        ingest = subprocess.run(
            [sys.executable, "-m", "score2audio", "ingest",
             str(EX / "clean.musicxml"), "--job", str(job)],
            env=env, capture_output=True, timeout=30,
        )
        assert ingest.returncode == 0, ingest.stderr
        run = subprocess.run(
            [sys.executable, "-m", "score2audio", "render", str(job),
             "--strict", "--musescore", str(synth), "--ffmpeg", str(ff), "--json"],
            env=env, capture_output=True, timeout=30,
        )
        assert run.returncode == 0, run.stderr
        report = json.loads(run.stdout)
        persisted = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
        assert persisted["status"] == report["status"] == "preview_ready"
        assert (job / report["audio_path"]).is_file()
        if mode:
            assert report["evidence_level"] == "preview_ready"
            assert report["midi_path"] is None
            assert report["midi_check"] is None
            assert report["midi_error"]
            assert persisted["midi_error"] == report["midi_error"]
        else:
            assert report["midi_check"]["coverage"]
            assert report["midi_error"] is None


def test_studio_evidence_dom() -> None:
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed (optional Studio DOM regression)")
    run = subprocess.run(
        [node, str(ROOT / "tests/studio_evidence_dom.cjs"),
         str(ROOT / "src/score2audio/ui/gui_assets/app.js")],
        capture_output=True, timeout=30,
    )
    assert run.returncode == 0, run.stdout + run.stderr
