"""Regression tests for repeat/ending audit, multi-voice backup/forward overflow,
controlled barline removal patches, and strict MIDI playback coverage gating.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from score2audio.audit.rules import inspect_measure_duration_overflows, inspect_repeats_and_endings
from score2audio.patch.engine import apply_patch_bytes
from score2audio.pipeline import apply_patch_to_job, audit_job, ingest_job
from score2audio.workspace import sha256_bytes, write_json_atomic
from score2audio.xml_score import read_score_file
from tests.helpers import make_fake_engines, make_fake_ffmpeg

ROOT = Path(__file__).resolve().parents[1]

_SPURIOUS_ENDINGS_AND_OVERFLOW_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <key><fifths>-4</fifths></key>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <barline location="left">
        <bar-style>regular</bar-style>
        <ending number="1" type="start"/>
      </barline>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>D</step><alter>-1</alter><octave>3</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <measure number="2">
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <barline location="right">
        <ending number="1" type="stop"/>
      </barline>
    </measure>
    <measure number="3">
      <barline location="left">
        <bar-style>regular</bar-style>
        <ending number="2" type="start"/>
      </barline>
      <!-- Voice 1 overflows 6/8 (3 quarters): 6+2+2+6 = 16 / 4 = 4 quarters -->
      <note><pitch><step>D</step><alter>-1</alter><octave>5</octave></pitch><duration>6</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>2</duration><voice>1</voice><type>eighth</type><staff>1</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>2</duration><voice>1</voice><type>eighth</type><staff>1</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>6</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <backup><duration>16</duration></backup>
      <!-- Voice 2 only has 1 quarter note, but forward=10 puts its end at 14/4 = 3.5 quarters (> 3) -->
      <forward><duration>10</duration><voice>2</voice><staff>1</staff></forward>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>2</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>14</duration></backup>
      <note><pitch><step>D</step><alter>-1</alter><octave>3</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <measure number="4">
      <note><pitch><step>A</step><alter>-1</alter><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <barline location="right">
        <bar-style>light-heavy</bar-style>
        <ending number="1" type="discontinue"/>
      </barline>
    </measure>
  </part>
</score-partwise>
"""

_VALID_REPEAT_ENDINGS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <time><beats>6</beats><beat-type>8</beat-type></time>
      </attributes>
      <barline location="left">
        <ending number="1" type="start"/>
      </barline>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/></note>
      <barline location="right">
        <bar-style>light-heavy</bar-style>
        <ending number="1" type="stop"/>
        <repeat direction="backward"/>
      </barline>
    </measure>
    <measure number="2">
      <barline location="left">
        <ending number="2" type="start"/>
      </barline>
      <note><pitch><step>D</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/></note>
      <barline location="right">
        <bar-style>light-heavy</bar-style>
        <ending number="2" type="discontinue"/>
      </barline>
    </measure>
  </part>
</score-partwise>
"""

_CLEAN_FOUR_BAR_6_8_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <time><beats>6</beats><beat-type>8</beat-type></time>
      </attributes>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/></note>
    </measure>
    <measure number="2">
      <note><pitch><step>D</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/></note>
    </measure>
    <measure number="3">
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/></note>
    </measure>
    <measure number="4">
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/></note>
      <barline location="right"><bar-style>light-heavy</bar-style></barline>
    </measure>
  </part>
</score-partwise>
"""


class TestRepeatOverflowAndCoverage(unittest.TestCase):
    def test_audit_detects_spurious_endings_and_multivoice_forward_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "spurious.musicxml"
            score.write_text(_SPURIOUS_ENDINGS_AND_OVERFLOW_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")
            rep, _ = audit_job(ws)

            repeat_issues = [i for i in rep.quality_issues if i.code == "REPEAT_ENDING_STRUCTURE"]
            repeat_measures = {i.measure_ordinal for i in repeat_issues}
            self.assertEqual(repeat_measures, {1, 2, 3, 4}, repeat_issues)

            overflow_issues = [i for i in rep.quality_issues if i.code == "MEASURE_DURATION_OVERFLOW"]
            overflow_voices = {(i.measure_ordinal, i.voice) for i in overflow_issues}
            self.assertIn((3, "1"), overflow_voices)
            self.assertIn((3, "2"), overflow_voices)

            # Valid paired 1st/2nd endings with backward repeat must produce zero repeat issues
            valid = d / "valid.musicxml"
            valid.write_text(_VALID_REPEAT_ENDINGS_XML, encoding="utf-8")
            v_root, v_ns, _ = read_score_file(valid)
            self.assertEqual(inspect_repeats_and_endings(v_root, v_ns), [])
            self.assertEqual(inspect_measure_duration_overflows(v_root, v_ns), [])

    def test_patch_removes_spurious_endings_preserving_final_barline_and_locks_before(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "spurious.musicxml"
            score.write_text(_SPURIOUS_ENDINGS_AND_OVERFLOW_XML, encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job")
            audit_job(ws)

            # Wrong before lock must be rejected
            bad_patch = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "rm-bad",
                        "op": "set_repeat_or_ending",
                        "target": {"measure": 1},
                        "before": {"location": "left", "ending_number": "9", "ending_type": "start"},
                        "after": {"location": "left", "remove_ending": True},
                        "confidence": 0.99,
                        "evidence": "Testing stale ending lock rejection.",
                    }
                ],
            }
            _, bad_rep = apply_patch_bytes(
                ws.resolve_internal(manifest.active_musicxml).read_bytes(),  # type: ignore[union-attr]
                bad_patch,
            )
            self.assertEqual(bad_rep.status, "rejected")

            # Valid patch removes all 4 spurious endings while preserving light-heavy final barline
            good_patch = {
                "schema_version": "score2audio-patch-v1",
                "job_id": manifest.job_id,
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "rm-m1",
                        "op": "set_repeat_or_ending",
                        "target": {"measure": 1},
                        "before": {"location": "left", "ending_number": "1", "ending_type": "start"},
                        "after": {"location": "left", "remove_ending": True},
                        "confidence": 0.98,
                        "evidence": "Source crop has no 1st ending bracket.",
                    },
                    {
                        "id": "rm-m2",
                        "op": "set_repeat_or_ending",
                        "target": {"measure": 2},
                        "before": {"location": "right", "ending_number": "1", "ending_type": "stop"},
                        "after": {"location": "right", "remove_ending": True},
                        "confidence": 0.98,
                        "evidence": "Source crop has no ending stop.",
                    },
                    {
                        "id": "rm-m3",
                        "op": "set_repeat_or_ending",
                        "target": {"measure": 3},
                        "before": {"location": "left", "ending_number": "2", "ending_type": "start"},
                        "after": {"location": "left", "remove_ending": True},
                        "confidence": 0.98,
                        "evidence": "Source crop has no 2nd ending bracket.",
                    },
                    {
                        "id": "rm-m4",
                        "op": "set_repeat_or_ending",
                        "target": {"measure": 4},
                        "before": {"location": "right", "ending_number": "1", "ending_type": "discontinue"},
                        "after": {"location": "right", "remove_ending": True},
                        "confidence": 0.98,
                        "evidence": "Source crop has final double barline only.",
                    },
                ],
            }
            patch_file = d / "remove-endings.json"
            write_json_atomic(patch_file, good_patch)
            rep, _ = apply_patch_to_job(ws, patch_file)
            self.assertEqual(rep.status, "applied", rep.errors)
            self.assertEqual(len(rep.applied_operation_ids), 4)

            # Re-audit: zero REPEAT_ENDING_STRUCTURE issues remain
            audit2, _ = audit_job(ws)
            self.assertEqual(
                [i for i in audit2.quality_issues if i.code == "REPEAT_ENDING_STRUCTURE"],
                [],
            )

            # Confirm final light-heavy barline was preserved while regular carrier barlines were removed
            updated_xml = ws.resolve_internal(ws.load_manifest().active_musicxml).read_text(encoding="utf-8")  # type: ignore[union-attr]
            self.assertNotIn("<ending", updated_xml)
            self.assertIn("<bar-style>light-heavy</bar-style>", updated_xml)
            self.assertNotIn("<bar-style>regular</bar-style>", updated_xml)

    def test_strict_render_blocks_truncated_midi_playback_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            score = d / "clean4.musicxml"
            score.write_text(_CLEAN_FOUR_BAR_6_8_XML, encoding="utf-8")
            env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))

            job_short = d / "job-short"
            p = subprocess.run(
                [sys.executable, "-m", "score2audio", "ingest", str(score), "--job", str(job_short)],
                env=env,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)

            # Simulated MuseScore skips most of the piece (1 quarter vs 12 expected sounding quarters)
            p = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "score2audio",
                    "render",
                    str(job_short),
                    "--strict",
                    "--musescore",
                    str(synth),
                    "--ffmpeg",
                    str(ff),
                    "--json",
                ],
                env=dict(env, MODE="short-midi"),
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p.returncode, 4, (p.stdout, p.stderr))
            report = json.loads(p.stdout)
            self.assertEqual(report["status"], "playback_mismatch")
            self.assertEqual(report["midi_check"]["failures"][0]["kind"], "midi.playback_coverage")
            self.assertLess(report["midi_check"]["coverage"]["sounding_coverage_ratio"], 0.8)
            manifest = json.loads((job_short / "job-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["state"], "NEEDS_HUMAN_REVIEW")

            # Normal full-length MIDI passes cleanly
            p_ok = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "score2audio",
                    "render",
                    str(job_short),
                    "--strict",
                    "--musescore",
                    str(synth),
                    "--ffmpeg",
                    str(ff),
                    "--json",
                ],
                env=env,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p_ok.returncode, 0, (p_ok.stdout, p_ok.stderr))
            ok_report = json.loads(p_ok.stdout)
            self.assertEqual(ok_report["status"], "preview_ready")
            self.assertGreaterEqual(ok_report["midi_check"]["coverage"]["sounding_coverage_ratio"], 1.0)


if __name__ == "__main__":
    unittest.main()
