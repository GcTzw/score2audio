"""Tests for the cross-platform `score2audio selftest` runner."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from score2audio.selftest import run_selftest
from tests.helpers import make_fake_engines, make_fake_ffmpeg


class TestSelfTest(unittest.TestCase):
    def test_selftest_skips_cleanly_when_no_engines_installed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "selftest-report.json"
            rep = run_selftest(out_report=out_json)
            self.assertEqual(rep.schema_version, "score2audio-selftest-v1")
            self.assertIn(rep.overall, ("partial", "passed"))
            self.assertTrue(out_json.is_file())
            loaded = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema_version"], "score2audio-selftest-v1")

    def test_selftest_runs_unicode_render_and_omr_with_simulated_engines(self) -> None:
        fixtures = Path(__file__).resolve().parent / "fixtures"
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            omr, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            import os

            old_score = os.environ.get("TEST_SCORE")
            os.environ["TEST_SCORE"] = str(fixtures / "engine-samples" / "Practice-Demo.musicxml")
            try:
                rep = run_selftest(
                    fixtures_dir=fixtures,
                    musescore_exe=synth,
                    ffmpeg_exe=ff,
                    audiveris_exe=omr,
                    include_omr=True,
                )
            finally:
                if old_score is None:
                    os.environ.pop("TEST_SCORE", None)
                else:
                    os.environ["TEST_SCORE"] = old_score

            by_name = {c.name: c for c in rep.checks}
            self.assertEqual(by_name["unicode_render_and_ffmpeg"].status, "passed", by_name["unicode_render_and_ffmpeg"].detail)
            self.assertEqual(by_name["audiveris_pdf_omr"].status, "passed", by_name["audiveris_pdf_omr"].detail)


if __name__ == "__main__":
    unittest.main()
