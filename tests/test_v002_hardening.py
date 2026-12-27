"""Regression tests for P0-P2 v002 findings:
- P0: replace_measure_voice multi-voice backup/forward timeline reconstruction
- P1: strict mode blocker vs warning (--fail-on) gating
- P1: MIDI overlength & note-on coverage checks
- P1: three-state crop_status (ok/partial/unavailable) + Audiveris .omr fallback source crops
- P2: Audiveris version probe filtering CLI errors
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image

from score2audio.bundle.packer import build_issue_bundle
from score2audio.config import _extract_clean_version, _probe_version
from score2audio.pipeline import apply_patch_to_job, audit_job, ingest_job, pack_job, render_and_verify_job
from score2audio.workspace import write_json_atomic
from score2audio.xml_score import extract_measure_events, read_score_file, voice_timeline_ends_in_measure
from tests.helpers import make_fake_engines, make_fake_ffmpeg

ROOT = Path(__file__).resolve().parents[1]

_M41_OVERFLOW_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="40">
      <attributes>
        <divisions>12</divisions>
        <key><fifths>-4</fifths></key>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <!-- Collapsed voice 1: 18 + 6 + 6 + 18 = 48 ticks = 4 quarters (overflows 6/8 = 3 quarters) -->
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><chord/><pitch><step>A</step><alter>-1</alter><octave>4</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><chord/><pitch><step>C</step><octave>5</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>6</duration><voice>1</voice><type>eighth</type><staff>1</staff></note>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>6</duration><voice>1</voice><type>eighth</type><staff>1</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <backup><duration>48</duration></backup>
      <!-- Voice 2 shifted via forward so end = 48 ticks = 4 quarters -->
      <forward><duration>30</duration><voice>2</voice><staff>1</staff></forward>
      <note><pitch><step>A</step><alter>-1</alter><octave>4</octave></pitch><duration>6</duration><voice>2</voice><type>eighth</type><staff>1</staff></note>
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>6</duration><voice>2</voice><type>eighth</type><staff>1</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>6</duration><voice>2</voice><type>eighth</type><staff>1</staff></note>
      <backup><duration>48</duration></backup>
      <!-- Bass staff voice 5 untouched (3 quarters exact) -->
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>18</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>18</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
    </measure>
  </part>
</score-partwise>
"""

_MINOR_WARNING_ONLY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>16</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
      </attributes>
      <!-- Tiny 1/16 quarter overflow (< 1/4 beat): warning only, not blocker -->
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>65</duration><voice>1</voice><type>whole</type></note>
    </measure>
  </part>
</score-partwise>
"""

_SIXTEEN_NOTE_CLEAN_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
      </attributes>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>D</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
    </measure>
    <measure number="2">
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
    </measure>
    <measure number="3">
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
    </measure>
    <measure number="4">
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>D</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type></note>
    </measure>
  </part>
</score-partwise>
"""


def _make_fake_omr_archive(dest: Path, measure_boxes: list[tuple[int, int, int, int]]) -> Path:
    """Create a minimal Audiveris .omr zip archive with sheet#1/sheet#1.xml and sheet#1/BINARY.png."""
    img = Image.new("RGB", (600, 300), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    measures_xml = "\n".join(
        f'        <measure id="{idx}"><bounds x="{x}" y="{y}" w="{w}" h="{h}"/></measure>'
        for idx, (x, y, w, h) in enumerate(measure_boxes, 1)
    )
    sheet_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<sheet number="1">
  <page id="1">
    <system id="1">
{measures_xml}
    </system>
  </page>
</sheet>
"""
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("sheet#1/sheet#1.xml", sheet_xml.encode("utf-8"))
        zf.writestr("sheet#1/BINARY.png", buf.getvalue())
    return dest


class TestV002Hardening(unittest.TestCase):
    def test_p2_audiveris_version_probe_filters_cli_error(self) -> None:
        bad_err = 'WARN  []                      Main 323  | Error in command line: "--version" is not a valid option'
        self.assertIsNone(_extract_clean_version("audiveris", bad_err, 1))
        self.assertIsNone(_extract_clean_version("audiveris", bad_err, 0))
        self.assertEqual(
            _extract_clean_version("audiveris", "INFO  [] Main 10 | Audiveris 5.11.0-beta\n", 0),
            "Audiveris 5.11.0-beta",
        )

        # Executable test (Linux/macOS shebang; Windows uses .py handled by extract test above)
        if platform.system().lower() != "windows":
            with tempfile.TemporaryDirectory() as td:
                fake_aud = Path(td) / "audiveris"
                fake_aud.write_text(
                    f"#!{sys.executable}\n"
                    "import sys\n"
                    "if '--version' in sys.argv:\n"
                    "    sys.stderr.write('WARN [] Main 323 | Error in command line: \"--version\" is not a valid option\\n')\n"
                    "    sys.exit(1)\n"
                    "print('INFO [] Main 12 | Audiveris 5.11.0')\n",
                    encoding="utf-8",
                )
                fake_aud.chmod(0o755)
                self.assertEqual(_probe_version("audiveris", fake_aud), "Audiveris 5.11.0")

    @patch("score2audio.bundle.packer._render_musescore_crops", return_value={})
    def test_p1_crop_status_partial_and_omr_archive_fallback(self, _render) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "overflow.musicxml"
            score.write_text(_M41_OVERFLOW_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")
            audit_rep, audit_path = audit_job(ws)
            self.assertGreater(audit_rep.blocker_count, 0)

            # 1. Without vector PDF and without .omr archive, fake rendered crop alone -> partial + crop_note preserved
            bundle_dir1 = d / "bundle-partial"
            crops_dir1 = bundle_dir1 / "crops"
            crops_dir1.mkdir(parents=True, exist_ok=True)
            # With no musescore_exe & no pdf & no .omr -> unavailable with note
            b_unavail, _, _ = build_issue_bundle(
                job_id="test-job",
                score_path=ws.resolve_internal(ws.load_manifest().active_musicxml),  # type: ignore[arg-type]
                audit_report=audit_rep,
                audit_report_sha256="abc",
                out_dir=bundle_dir1,
            )
            self.assertEqual(b_unavail.items[0].crop_status, "unavailable")
            self.assertIsNotNone(b_unavail.items[0].crop_note)

            # 2. Place Audiveris .omr archive into ws.root / "omr-audiveris" -> pack_job extracts m0001-source.png
            omr_dir = ws.root / "omr-audiveris"
            omr_dir.mkdir(parents=True, exist_ok=True)
            _make_fake_omr_archive(omr_dir / "score.omr", [(40, 40, 220, 140)])
            bundle2, _, _ = pack_job(ws)
            self.assertEqual(bundle2.items[0].source_crop_path, "crops/m0001-source.png")
            # Without MuseScore rendered crop, source-only must be marked "partial" (never "ok") with explicit note
            self.assertEqual(bundle2.items[0].crop_status, "partial")
            self.assertIsNotNone(bundle2.items[0].crop_note)

    def test_p1_strict_mode_distinguishes_blocker_vs_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)

            # 1. Minor warning-only score (< 1/4 beat overflow): passes --strict (fail_on=blocker), fails --fail-on warning
            warn_score = d / "warn.musicxml"
            warn_score.write_text(_MINOR_WARNING_ONLY_XML, encoding="utf-8")
            ws_w, _ = ingest_job(warn_score, d / "job-warn")
            a_w, _ = audit_job(ws_w)
            self.assertEqual(a_w.blocker_count, 0)
            self.assertEqual(a_w.warning_count, 1)

            v_ok, _ = render_and_verify_job(ws_w, strict=True, fail_on="blocker", musescore_exe=synth, ffmpeg_exe=ff)
            self.assertEqual(v_ok.exit_code, 0, v_ok)

            v_blk, _ = render_and_verify_job(ws_w, strict=True, fail_on="warning", musescore_exe=synth, ffmpeg_exe=ff)
            self.assertEqual(v_blk.exit_code, 4)
            self.assertEqual(v_blk.status, "needs_review")
            self.assertIn("MEASURE_DURATION_OVERFLOW", v_blk.error or "")

            # 2. Severe multi-voice overflow (>= 1/4 beat): blocker_count > 0 -> blocked by default --strict
            blk_score = d / "blk.musicxml"
            blk_score.write_text(_M41_OVERFLOW_XML, encoding="utf-8")
            ws_b, _ = ingest_job(blk_score, d / "job-blk")
            v_sev, _ = render_and_verify_job(ws_b, strict=True, musescore_exe=synth, ffmpeg_exe=ff)
            self.assertEqual(v_sev.exit_code, 4)
            self.assertIn("MEASURE_DURATION_OVERFLOW", v_sev.error or "")

    def test_p1_midi_overlength_and_note_coverage_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            score = d / "clean16.musicxml"
            score.write_text(_SIXTEEN_NOTE_CLEAN_XML, encoding="utf-8")
            env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))

            job = d / "job-cov"
            p = subprocess.run(
                [sys.executable, "-m", "score2audio", "ingest", str(score), "--job", str(job)],
                env=env,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)

            # Overlength MIDI (no repeats, > 105% and >= 2 quarters over) -> blocked with midi.playback_overlength
            p_long = subprocess.run(
                [
                    sys.executable, "-m", "score2audio", "render", str(job),
                    "--strict", "--musescore", str(synth), "--ffmpeg", str(ff), "--json",
                ],
                env=dict(env, MODE="long-midi"),
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p_long.returncode, 4, (p_long.stdout, p_long.stderr))
            rep_long = json.loads(p_long.stdout)
            kinds_long = {f["kind"] for f in rep_long["midi_check"]["failures"]}
            self.assertIn("midi.playback_overlength", kinds_long)

            # Dropped notes (1 noteOn vs 16 expected) -> blocked with midi.note_coverage
            p_drop = subprocess.run(
                [
                    sys.executable, "-m", "score2audio", "render", str(job),
                    "--strict", "--musescore", str(synth), "--ffmpeg", str(ff), "--json",
                ],
                env=dict(env, MODE="drop-notes"),
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p_drop.returncode, 4, (p_drop.stdout, p_drop.stderr))
            rep_drop = json.loads(p_drop.stdout)
            kinds_drop = {f["kind"] for f in rep_drop["midi_check"]["failures"]}
            self.assertIn("midi.note_coverage", kinds_drop)

            # Clean matching MIDI -> passes exit 0 with full coverage metadata
            p_ok = subprocess.run(
                [
                    sys.executable, "-m", "score2audio", "render", str(job),
                    "--strict", "--musescore", str(synth), "--ffmpeg", str(ff), "--json",
                ],
                env=env,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(p_ok.returncode, 0, (p_ok.stdout, p_ok.stderr))
            rep_ok = json.loads(p_ok.stdout)
            cov = rep_ok["midi_check"]["coverage"]
            self.assertEqual(cov["expected_note_ons"], 16)
            self.assertEqual(cov["actual_note_ons"], 16)
            self.assertEqual(cov["note_on_coverage_ratio"], 1.0)

    def test_p0_replace_measure_voice_fixes_multivoice_overflow_and_preserves_other_voices(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "m41.musicxml"
            score.write_text(_M41_OVERFLOW_XML, encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job-m41")
            a1, _ = audit_job(ws)
            self.assertEqual(a1.blocker_count, 2)  # voice 1 and voice 2 overflow

            # 1. Stale before.note_count lock is rejected
            bad_patch = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "bad-lock",
                        "op": "replace_measure_voice",
                        "target": {"measure": 1, "staff": "1", "voice": "1"},
                        "before": {"note_count": 99},
                        "after": {"events": [{"onset": "0", "dur": "3", "pitch": "F4"}]},
                        "confidence": 0.95,
                        "evidence": "Testing stale lock.",
                    }
                ],
            }
            bad_file = d / "bad.json"
            write_json_atomic(bad_file, bad_patch)
            bad_rep, _ = apply_patch_to_job(ws, bad_file)
            self.assertEqual(bad_rep.status, "rejected")

            # 2. Valid multi-voice fix for m41: voice 1 = 3 beats, voice 2 = 3 beats (with rest + eighths + dotted quarter)
            fix_patch = {
                "schema_version": "score2audio-patch-v1",
                "job_id": manifest.job_id,
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "fix-v1",
                        "op": "replace_measure_voice",
                        "target": {"measure": 1, "staff": "1", "voice": "1"},
                        "before": {"total_quarters": "4"},
                        "after": {
                            "events": [
                                {"onset": "0", "dur": "3/2", "pitch": "F4,Ab4,C5"},
                                {"onset": "3/2", "dur": "1/2", "pitch": "Ab4"},
                                {"onset": "2", "dur": "1/2", "pitch": "G4"},
                                {"onset": "5/2", "dur": "1/2", "pitch": "F4"},
                            ]
                        },
                        "confidence": 0.96,
                        "evidence": "原譜第40小節上聲部為附點四分和弦接三個八分音符（共3拍）。",
                    },
                    {
                        "id": "fix-v2",
                        "op": "replace_measure_voice",
                        "target": {"measure": 1, "staff": "1", "voice": "2"},
                        "before": {"note_count": 3},
                        "after": {
                            "events": [
                                {"onset": "0", "dur": "1/2", "rest": True},
                                {"onset": "1/2", "dur": "1/2", "pitch": "C4"},
                                {"onset": "1", "dur": "1/2", "pitch": "C4"},
                                {"onset": "3/2", "dur": "3/2", "pitch": "F4"},
                            ]
                        },
                        "confidence": 0.96,
                        "evidence": "原譜第40小節內聲部為八分休止符接兩個八分C4與附點四分F4（共3拍）。",
                    },
                ],
            }
            fix_file = d / "fix.json"
            write_json_atomic(fix_file, fix_patch)
            rep, _ = apply_patch_to_job(ws, fix_file)
            self.assertEqual(rep.status, "applied", rep.errors)

            # Re-audit: zero blockers, zero overflows, bass voice 5 untouched!
            a2, _ = audit_job(ws)
            self.assertEqual(a2.blocker_count, 0, a2.quality_issues)
            self.assertEqual(a2.quality_issue_count, 0)

            active_path = ws.resolve_internal(ws.load_manifest().active_musicxml)
            assert active_path is not None
            r2, ns2, _ = read_score_file(active_path)
            m1 = list(r2.iter(ns2 + "measure"))[0]
            ends = voice_timeline_ends_in_measure(m1, ns2, 12)
            self.assertEqual({k: str(v) for k, v in ends.items()}, {"1": "3", "2": "3", "5": "3"})
            evs, _ = extract_measure_events(m1, ns2, 12)
            v5_pitches = [(e.step, e.octave) for e in evs if e.voice == "5"]
            self.assertEqual(v5_pitches, [("F", 2), ("C", 3)])


if __name__ == "__main__":
    unittest.main()
