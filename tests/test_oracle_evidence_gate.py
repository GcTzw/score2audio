"""An audio file cannot pass independent verification without parsed MIDI evidence."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import make_fake_engines, make_fake_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "tests/fixtures/playback-review/example-expression"


class TestOracleEvidenceGate(unittest.TestCase):
    def test_missing_or_corrupt_midi_never_becomes_verified(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
            for mode in ("midi-error", "missing-midi", "bad-midi"):
                with self.subTest(mode=mode):
                    job = d / mode
                    p = subprocess.run([sys.executable, "-m", "score2audio", "ingest",
                                        str(EX / "clean.musicxml"), "--job", str(job)],
                                       env=env, capture_output=True, timeout=30)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    p = subprocess.run([sys.executable, "-m", "score2audio", "render", str(job),
                                        "--strict", "--oracle", str(EX / "oracle.json"),
                                        "--musescore", str(synth), "--ffmpeg", str(ff), "--json"],
                                       env=dict(env, MODE=mode), capture_output=True, timeout=30)
                    self.assertEqual(p.returncode, 4, (p.stdout, p.stderr))
                    report = json.loads(p.stdout)
                    self.assertEqual(report["status"], "playback_mismatch")
                    self.assertEqual(report["midi_check"]["failures"][0]["kind"], "midi.unavailable")
                    self.assertIsNone(report["midi_path"])
                    manifest = json.loads((job / "job-manifest.json").read_text())
                    self.assertEqual(manifest["state"], "NEEDS_HUMAN_REVIEW")


if __name__ == "__main__":
    unittest.main()
