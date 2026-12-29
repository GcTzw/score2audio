"""Source-independent controls for A2 localization after playback jumps."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from score2audio.pipeline import ingest_job, render_and_verify_job
from score2audio.verify.midi_oracle import map_seconds_to_measures
from tests.helpers import make_fake_engines, make_fake_ffmpeg


def score_xml(*, left="", right="", middle=""):
    return f"""<score-partwise version="4.0">
    <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
    <part id="P1">
    <measure number="1"><attributes><divisions>1</divisions>
    <time><beats>4</beats><beat-type>4</beat-type></time></attributes>
    {left}<note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration><type>whole</type></note></measure>
    <measure number="2">{middle}<note><pitch><step>D</step><octave>4</octave></pitch><duration>4</duration><type>whole</type></note>{right}</measure>
    <measure number="3"><note><pitch><step>E</step><octave>4</octave></pitch><duration>4</duration><type>whole</type></note></measure>
    </part></score-partwise>"""


class TestA2Localization(unittest.TestCase):
    def test_repeat_cannot_localize_using_written_order(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "score.musicxml"
            path.write_text(score_xml(
                left='<barline location="left"><repeat direction="forward"/></barline>',
                right='<barline location="right"><repeat direction="backward"/></barline>',
            ), encoding="utf-8")
            midi = {"ticksPerQuarter": 480, "tempos": [(0, 120)], "ticks": 9600}
            # Actual performance: 1,2,1,2,3. 4.25s is bar 1, not bar 3.
            with self.assertRaisesRegex(ValueError, "反覆"):
                map_seconds_to_measures(path, midi, [(4.25, 4.75), (8.25, 8.75)])

    def test_straight_through_control(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "score.musicxml"
            path.write_text(score_xml(), encoding="utf-8")
            midi = {"ticksPerQuarter": 480, "tempos": [(0, 120)], "ticks": 5760}
            self.assertEqual(map_seconds_to_measures(path, midi, [(4.25, 4.75)]), [3])

    def test_sound_jump_cannot_localize(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "score.musicxml"
            path.write_text(score_xml(middle='<direction><sound dacapo="yes"/></direction>'), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "跳段"):
                map_seconds_to_measures(path, {"ticksPerQuarter": 480, "tempos": [(0, 120)]}, [(2.1, 2.5)])

    def test_integration_keeps_comparison_and_timestamp_hints(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            path = d / "score.musicxml"
            path.write_text(score_xml(
                left='<barline location="left"><repeat direction="forward"/></barline>',
                right='<barline location="right"><repeat direction="backward"/></barline>',
            ), encoding="utf-8")
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            job, _ = ingest_job(path, d / "job")
            # Mock only the expensive audio comparison; exercise the real pipeline.
            comp = {
                "status": "compared_not_certified",
                "aligned_chroma_similarity": 0.9,
                "alignment_coverage": {"candidate": {"unsupported_intervals": [
                    {"start_sec": 4.25, "end_sec": 4.75},
                ]}},
            }
            with patch("score2audio.pipeline.compare_audio_files", return_value=comp):
                report, report_path = render_and_verify_job(job, strict=False, musescore_exe=synth,
                                                   ffmpeg_exe=ff, reference_audio=d / "reference.wav")
            self.assertEqual(report.status, "preview_ready")
            self.assertEqual(report.audio_comparison["aligned_chroma_similarity"], 0.9)
            self.assertEqual(report.suspect_measures_from_audio, [])
            loc = report.audio_comparison["candidate_measure_localization"]
            self.assertEqual(loc["status"], "unavailable")
            self.assertEqual(loc["candidate_ranges_sec"], [[4.25, 4.75]])
            self.assertIn("反覆", loc["reason"])

            saved = json.loads((report_path.parent / "audio-compare-a2.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["candidate_measure_localization"], loc)

    def test_endings_and_jump_symbols_cannot_localize(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "score.musicxml"
            for markup in (
                '<barline location="right"><ending number="1" type="stop"/></barline>',
                '<direction><direction-type><segno/></direction-type></direction>',
                '<direction><direction-type><coda/></direction-type></direction>',
            ):
                with self.subTest(markup=markup):
                    path.write_text(score_xml(middle=markup), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        map_seconds_to_measures(path, {"ticksPerQuarter": 480, "tempos": [(0, 120)]}, [(2.1, 2.5)])

    def test_integration_straight_and_unavailable_midi(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            path = d / "score.musicxml"
            path.write_text(score_xml(), encoding="utf-8")
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            for mode, expected_status, measures in (
                ("", "approximate_written_order", [2]),
                ("missing-midi", "unavailable", []),
                ("bad-midi", "unavailable", []),
                ("midi-error", "unavailable", []),
            ):
                with self.subTest(mode=mode):
                    job, _ = ingest_job(path, d / ("job-" + (mode or "straight")))
                    comp = {
                        "status": "compared_not_certified",
                        "aligned_chroma_similarity": 0.8,
                        "alignment_coverage": {"candidate": {"unsupported_intervals": [
                            {"start_sec": 2.7, "end_sec": 3.2},
                        ]}},
                    }
                    with patch.dict(os.environ, MODE=mode), patch(
                        "score2audio.pipeline.compare_audio_files", return_value=comp
                    ):
                        report, _ = render_and_verify_job(
                            job, strict=False, musescore_exe=synth, ffmpeg_exe=ff,
                            reference_audio=d / "reference.wav"
                        )
                    self.assertEqual(report.status, "preview_ready")
                    self.assertEqual(report.audio_comparison["status"], "compared_not_certified")
                    self.assertEqual(report.suspect_measures_from_audio, measures)
                    loc = report.audio_comparison["candidate_measure_localization"]
                    self.assertEqual(loc["status"], expected_status)
                    self.assertEqual(loc["candidate_ranges_sec"], [[2.7, 3.2]])
                    if mode:
                        self.assertIn("MIDI", loc["reason"])
