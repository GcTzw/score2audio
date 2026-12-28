"""Regression tests for v005 real-score findings (Rewrite the Stars):
- P0: MEASURE_TIMELINE_CORRUPTION catches cross-voice non-dyadic forward/backup + fake 6:4 time-modification (MuseScore 2009/1320)
- P0: MuseScore error hint extraction from stderr/stdout and platform MuseScore app logs
- P0: Windows temp-dir cleanup retry (`_temp_dir_safe`) resists locked `crop.mpos.stderr.log` without masking errors
- P0: `remove_spurious_marks` controlled patch op + ornament/fermata tracking in `score_diff` and `semantics`
- P1: `diagnose_midi_anomalies` pinpoints excess NoteOns, rapid 60ms trill flutter, transient fermata tempo drops, and velocity jumps
- P1: SMuFL vector PDF tempo (`♩=125`) & glyph inventory (`smuflMarks`) extraction
- P1: Bundle `context_summary` clef tracking (`active_clefs`, `last_clef_change_measure`) and wider OMR left margin
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image, ImageDraw

from score2audio.adapters.musescore import extract_musescore_failure_hint, parse_musescore_error_text
from score2audio.audit.semantics import summarize_semantics
from score2audio.audit.vector_ref import _extract_generic_smufl
from score2audio.bundle.packer import _temp_dir_safe
from score2audio.pipeline import apply_patch_to_job, audit_job, diff_job, ingest_job, pack_job
from score2audio.verify.midi_oracle import diagnose_midi_anomalies, read_midi
from score2audio.workspace import write_json_atomic
from score2audio.xml_score import read_score_file

_M22_TIMELINE_CORRUPTION_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>6</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>24</duration><voice>1</voice><type>whole</type><staff>1</staff></note>
      <backup><duration>24</duration></backup>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>24</duration><voice>5</voice><type>whole</type><staff>2</staff></note>
    </measure>
    <!-- Mirrors real m22: every voice <= 23/6 < 4 beats, yet non-dyadic forward (11/6, 17/6) + fake 6:4 + clef at 23/6 -->
    <measure number="22">
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><time-modification><actual-notes>6</actual-notes><normal-notes>4</normal-notes><normal-type>eighth</normal-type></time-modification><staff>1</staff></note>
      <backup><duration>4</duration></backup>
      <forward><duration>17</duration><voice>4</voice><staff>1</staff></forward>
      <note><pitch><step>B</step><alter>-1</alter><octave>4</octave></pitch><duration>6</duration><voice>4</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>23</duration></backup>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>3</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>3</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>3</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>3</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <backup><duration>12</duration></backup>
      <forward><duration>11</duration><voice>6</voice><staff>2</staff></forward>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>3</duration><voice>6</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>3</duration><voice>6</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>3</duration><voice>6</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>3</duration><voice>6</voice><type>eighth</type><staff>2</staff></note>
      <attributes><clef number="2"><sign>F</sign><line>4</line></clef></attributes>
    </measure>
  </part>
</score-partwise>
"""

_SPURIOUS_MARKS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <direction><direction-type><dynamics><mf/></dynamics></direction-type><staff>1</staff><sound dynamics="80"/></direction>
      <direction><direction-type><dynamics><p/></dynamics></direction-type><staff>2</staff><sound dynamics="45"/></direction>
      <note>
        <pitch><step>B</step><alter>-1</alter><octave>4</octave></pitch>
        <duration>16</duration><voice>1</voice><type>whole</type><staff>1</staff>
        <notations><ornaments><trill-mark/></ornaments></notations>
      </note>
      <backup><duration>16</duration></backup>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>16</duration><voice>5</voice><type>whole</type><staff>2</staff></note>
    </measure>
    <measure number="2">
      <note>
        <pitch><step>A</step><octave>4</octave></pitch>
        <duration>16</duration><voice>1</voice><type>whole</type><staff>1</staff>
        <notations><ornaments><inverted-mordent/></ornaments><fermata type="upright"/></notations>
      </note>
      <backup><duration>16</duration></backup>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>16</duration><voice>5</voice><type>whole</type><staff>2</staff></note>
    </measure>
  </part>
</score-partwise>
"""


def _build_diag_midi(dest: Path) -> Path:
    """Build a 2-bar MIDI at 125 BPM with:
    - Bar 1 (0..1920 ticks): rapid 60ms trill flutter (6 extra notes between Bb4=70 and C5=72) + bass F3=53 (vel=80)
    - Bar 2 (1920..3840 ticks): transient tempo drop 125 -> 62.5 BPM + velocity jump 80 -> 40
    """
    tpq = 480

    def _varlen(v: int) -> bytes:
        out = [v & 0x7F]
        v >>= 7
        while v:
            out.append((v & 0x7F) | 0x80)
            v >>= 7
        return bytes(reversed(out))

    events: list[tuple[int, bytes]] = []
    # 125 BPM = 480,000 us/quarter = 0x075300
    events.append((0, b"\xFF\x51\x03\x07\x53\x00"))
    # Bass F3 at bar 1
    events.append((0, bytes([0x90, 53, 80])))
    events.append((1900, bytes([0x80, 53, 0])))
    # Rapid ~60ms trill flutter at 125 BPM: 60ms = 60 ticks (60/480 * 480ms = 60ms!)
    for idx in range(7):
        t0 = idx * 60
        p = 70 if idx % 2 == 0 else 72
        events.append((t0, bytes([0x90, p, 80])))
        events.append((t0 + 50, bytes([0x80, p, 0])))

    # Bar 2: transient fermata drop to 62.5 BPM (960,000 us/quarter = 0x0EA600) + velocity drop to 40
    events.append((1920, b"\xFF\x51\x03\x0E\xA6\x00"))
    events.append((1920, bytes([0x90, 69, 40])))
    events.append((1920, bytes([0x90, 48, 40])))
    events.append((3800, bytes([0x80, 69, 0])))
    events.append((3800, bytes([0x80, 48, 0])))
    events.append((3840, b"\xFF\x51\x03\x07\x53\x00"))

    events.sort(key=lambda x: x[0])
    trk = bytearray()
    cur = 0
    for tick, ev in events:
        dt = max(0, tick - cur)
        cur = tick
        trk.extend(_varlen(dt))
        trk.extend(ev)
    trk.extend(b"\x00\xFF\x2F\x00")
    dest.write_bytes(b"MThd" + struct.pack(">IHHH", 6, 0, 1, tpq) + b"MTrk" + struct.pack(">I", len(trk)) + bytes(trk))
    return dest


class TestV005Hardening(unittest.TestCase):
    def test_p0_timeline_corruption_catches_m22_non_dyadic_forward_and_fake_tuplet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "m22.musicxml"
            score.write_text(_M22_TIMELINE_CORRUPTION_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")
            rep, _ = audit_job(ws)

            corr = [i for i in rep.quality_issues if i.code == "MEASURE_TIMELINE_CORRUPTION"]
            self.assertEqual(len(corr), 1)
            self.assertEqual(corr[0].severity, "blocker")
            self.assertEqual(corr[0].measure_ordinal, 2)
            self.assertEqual(corr[0].measure, "22")
            self.assertEqual(rep.blocker_count, 1)

    def test_p0_musescore_error_parser_reads_stderr_and_app_log_fallback(self) -> None:
        sample_log = (
            "2026-12-28T14:54:19.113 | ERROR | main_thread | ConverterController::convertFile | "
            "failed load notation, err: [2009] <b>Element outside measure</b>: Full score, measure 22, staff 2. "
            "Found at: 23/24. Expected between 0 and 122/128., path: D:/score/playback.musicxml\n"
            "2026-12-28T14:54:19.123 | ERROR | main_thread | ConsoleApp::processConverter | failed convert, error: [1320]\n"
        )
        hint = parse_musescore_error_text(sample_log)
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("第 22 小節譜表 2", hint)
        self.assertIn("2009", hint)
        self.assertNotIn("<b>", hint)

        # Fallback to platform MuseScore app log when process stderr/stdout are 0 bytes
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            run_dir = d / "run"
            run_dir.mkdir()
            (run_dir / "rhythm-preflight.stderr.log").write_bytes(b"")
            (run_dir / "rhythm-preflight.stdout.log").write_bytes(b"")
            app_logs = d / "ms-logs"
            app_logs.mkdir()
            (app_logs / "MuseScore_261228.log").write_text(sample_log, encoding="utf-8")

            found = extract_musescore_failure_hint(
                run_dir,
                "rhythm-preflight",
                run_dir / "playback.musicxml",
                app_log_dir=app_logs,
            )
            self.assertIsNotNone(found)
            assert found is not None
            self.assertIn("第 22 小節譜表 2", found)

    def test_p0_temp_dir_safe_retries_locked_files_and_preserves_original_error(self) -> None:
        calls = {"n": 0}
        real_rmtree = __import__("shutil").rmtree

        def flaky_rmtree(path, ignore_errors=False):
            calls["n"] += 1
            if calls["n"] < 3 and not ignore_errors:
                raise PermissionError("WinError 32: crop.mpos.stderr.log is locked")
            return real_rmtree(path, ignore_errors=ignore_errors)

        with patch("score2audio.bundle.packer.shutil.rmtree", side_effect=flaky_rmtree):
            with patch("score2audio.bundle.packer.time.sleep"):
                with _temp_dir_safe(prefix="s2a-test-") as td:
                    (td / "crop.mpos.stderr.log").write_text("busy", encoding="utf-8")
                    created = td
        self.assertGreaterEqual(calls["n"], 3)
        self.assertFalse(created.exists())

        # Ensure an exception raised inside the block is NOT masked by a permanently locked file
        def always_locked(path, ignore_errors=False):
            if not ignore_errors:
                raise PermissionError("locked")
            return real_rmtree(path, ignore_errors=True)

        with patch("score2audio.bundle.packer.shutil.rmtree", side_effect=always_locked):
            with patch("score2audio.bundle.packer.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "original-boom"):
                    with _temp_dir_safe(prefix="s2a-test-"):
                        raise RuntimeError("original-boom")

    def test_p0_remove_spurious_marks_semantics_and_ornament_fermata_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "marks.musicxml"
            score.write_text(_SPURIOUS_MARKS_XML, encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job")

            # Verify semantics surfaces ornaments & fermatas before patching
            active = ws.resolve_internal(manifest.active_musicxml)
            assert active is not None
            root, ns, _ = read_score_file(active)
            sem0 = summarize_semantics(root, ns, score_sha256=manifest.active_sha256 or "")
            self.assertEqual(len(sem0.dynamics), 2)
            self.assertEqual(len(sem0.ornaments), 2)
            self.assertEqual(len(sem0.fermatas), 1)

            # Reject stale before lock
            bad_patch = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "bad-lock",
                        "op": "remove_spurious_marks",
                        "target": {"measure": 1},
                        "before": {"dynamics": ["f"], "ornaments": ["trill-mark"], "holds": 0},
                        "after": {"keep_dynamics": []},
                        "confidence": 0.98,
                        "evidence": "Should reject wrong dynamics lock.",
                    }
                ],
            }
            rep_bad, _ = apply_patch_to_job(ws, write_json_atomic(d / "bad.json", bad_patch))
            self.assertEqual(rep_bad.status, "rejected")

            # Apply valid remove_spurious_marks on both measures (keep only mf on m1; remove trill, mordent, fermata)
            good_patch = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "clean-m1",
                        "op": "remove_spurious_marks",
                        "target": {"measure": 1},
                        "before": {"dynamics": ["mf", "p"], "ornaments": ["trill-mark"], "holds": 0},
                        "after": {"keep_dynamics": ["mf"]},
                        "confidence": 0.98,
                        "evidence": "Keep only printed mf; remove spurious p and trill-mark.",
                    },
                    {
                        "id": "clean-m2",
                        "op": "remove_spurious_marks",
                        "target": {"measure": 2},
                        "before": {"dynamics": [], "ornaments": ["inverted-mordent"], "holds": 1},
                        "after": {"keep_dynamics": []},
                        "confidence": 0.98,
                        "evidence": "Remove spurious inverted-mordent and fermata.",
                    },
                ],
            }
            rep_ok, _ = apply_patch_to_job(ws, write_json_atomic(d / "good.json", good_patch))
            self.assertEqual(rep_ok.status, "applied", rep_ok.errors)
            # BOTH m1 AND m2 MUST appear in changed_measures (m2 had only ornament+fermata changes!)
            self.assertEqual(rep_ok.changed_measures, [1, 2])
            assert rep_ok.diff_summary is not None
            self.assertGreaterEqual(rep_ok.diff_summary["structural_changes"], 4)

            diff_data, _, _ = diff_job(ws)
            m2_kinds = {ch["kind"] for ch in diff_data["measures"][1]["structural_changes"]}
            self.assertEqual(m2_kinds, {"ornaments", "fermatas"})

            # Verify cleaned semantics has 1 dynamic (mf), 0 ornaments, 0 fermatas
            active2 = ws.resolve_internal(ws.load_manifest().active_musicxml)
            assert active2 is not None
            r2, ns2, _ = read_score_file(active2)
            sem1 = summarize_semantics(r2, ns2, score_sha256=ws.load_manifest().active_sha256 or "")
            self.assertEqual([x["marks"] for x in sem1.dynamics], [["mf"]])
            self.assertEqual(sem1.ornaments, [])
            self.assertEqual(sem1.fermatas, [])

    def test_p1_midi_diagnostics_pinpoints_trills_fermata_drops_and_velocity_jumps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "marks.musicxml"
            score.write_text(_SPURIOUS_MARKS_XML, encoding="utf-8")
            mid = _build_diag_midi(d / "diag.mid")
            root, ns, _ = read_score_file(score)
            mdata = read_midi(mid)
            diag = diagnose_midi_anomalies(root, ns, mdata)

            self.assertEqual(len(diag["excess_note_on_measures"]), 1)
            self.assertEqual(diag["excess_note_on_measures"][0]["measure"], 1)
            self.assertEqual(diag["excess_note_on_measures"][0]["excess"], 6)
            self.assertIn("trill-mark", diag["excess_note_on_measures"][0]["ornaments_in_measure"])

            self.assertEqual(len(diag["rapid_alternation_measures"]), 1)
            self.assertEqual(diag["rapid_alternation_measures"][0]["measure"], 1)

            self.assertEqual(len(diag["transient_tempo_drops"]), 1)
            self.assertEqual(diag["transient_tempo_drops"][0]["measure"], 2)
            self.assertTrue(diag["transient_tempo_drops"][0]["has_fermata"])

            self.assertEqual(len(diag["velocity_jump_measures"]), 1)
            self.assertEqual(diag["velocity_jump_measures"][0]["measure"], 2)

    def test_p1_smufl_vector_tempo_extraction_and_bundle_clef_context(self) -> None:
        # 1. Verify _extract_generic_smufl detects Leland/SMuFL quarter=125 tempo on measure 1
        class _FakePage:
            width = 600.0
            lines = (
                # 10 horizontal staff lines (top 5: y=100..120, bot 5: y=160..180)
                [{"x0": 40.0, "x1": 560.0, "top": float(y), "bottom": float(y), "width": 520.0, "height": 0.1}
                 for y in (100, 105, 110, 115, 120, 160, 165, 170, 175, 180)]
                # Vertical barlines at x=300 and x=560
                + [{"x0": float(x), "x1": float(x), "top": 100.0, "bottom": 180.0, "width": 0.5, "height": 80.0}
                   for x in (300, 560)]
            )
            chars = [
                # Two SMuFL noteheads (m1 and m2)
                {"text": "\ue0a4", "x0": 120.0, "x1": 128.0, "top": 110.0},
                {"text": "\ue0a4", "x0": 360.0, "x1": 368.0, "top": 110.0},
                # Metronome mark above m1: ♩ = 125
                {"text": "\ueca5", "x0": 80.0, "x1": 88.0, "top": 72.0},
                {"text": "=", "x0": 92.0, "x1": 98.0, "top": 74.0},
                {"text": "1", "x0": 102.0, "x1": 107.0, "top": 74.0},
                {"text": "2", "x0": 108.0, "x1": 113.0, "top": 74.0},
                {"text": "5", "x0": 114.0, "x1": 119.0, "top": 74.0},
            ]

        class _FakePdf:
            pages = [_FakePage()]

        pages, tempi = _extract_generic_smufl(_FakePdf())
        self.assertEqual(pages, [[1, 1]])
        self.assertEqual(tempi, [{"ordinal": 1, "quarterBpm": 125}])

        # 2. Verify bundle context_summary exposes active_clefs & last_clef_change_measure
        #    and OMR crop left margin preserves a preceding clef marker left of box.x0
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "clef.musicxml"
            score.write_text(_SPURIOUS_MARKS_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")

            im = Image.new("RGB", (600, 500), (255, 255, 255))
            draw = ImageDraw.Draw(im)
            # Draw blue marker at x = 200 - 40 = 160 (left of measure 2 x0=200 -> preceding clef zone!)
            draw.rectangle((158, 180, 166, 200), fill=(20, 40, 220))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            sheet_xml = """<?xml version="1.0" encoding="UTF-8"?>
<sheet number="1"><page id="1"><system id="1">
  <part id="1">
    <staff id="1"><lines><line id="1"><point x="60" y="120"/><point x="540" y="120"/></line></lines></staff>
    <staff id="2"><lines><line id="5"><point x="60" y="240"/><point x="540" y="240"/></line></lines></staff>
  </part>
  <stack id="1" left="60" right="200"/>
  <stack id="2" left="200" right="360"/>
</system></page></sheet>
"""
            omr_dir = ws.root / "omr-audiveris"
            omr_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(omr_dir / "score.omr", "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("sheet#1/sheet#1.xml", sheet_xml.encode("utf-8"))
                zf.writestr("sheet#1/BINARY.png", buf.getvalue())

            bundle, bundle_path, _ = pack_job(ws, extra_suspect_measures=[2])
            item = bundle.items[0]
            self.assertEqual(item.context_summary["active_clefs"], {"1": "G2", "2": "F4"})
            self.assertEqual(item.context_summary["last_clef_change_measure"], {"1": 1, "2": 1})
            assert item.source_crop_path is not None
            crop_img = Image.open(bundle_path.parent / item.source_crop_path).convert("RGB")
            raw = crop_img.tobytes()
            has_blue = any(raw[i] < 60 and raw[i + 1] < 80 and raw[i + 2] > 180 for i in range(0, len(raw), 3))
            self.assertTrue(has_blue, "Expected preceding clef marker left of box.x0 to be visible in crop")


if __name__ == "__main__":
    unittest.main()
