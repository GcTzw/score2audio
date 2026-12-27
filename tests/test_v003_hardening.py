"""Regression tests for v003 real-score findings (P0-P2):
- P0 #1: Audiveris 5.11 .omr system/stack + staff/lines/line/point auto-crop extraction
- P0 #2: CLEF_REGISTER_ANOMALY (extreme ledger lines & register jump, 8va-safe) + STAFF_TEXTURE_DROP (non-blocking advisory)
- P1 #3: score2audio diff + automatic patch-rNNN-diff.json pitch-only detection + MIDI NoteOn diff + 3-way HTML panel
- P1 #4: Manual --extra-measure labeled MANUAL_REVIEW_MEASURE (MAN-xxx), A2 labeled AUDIO_SUSPECT_MEASURE (AUD-xxx)
- P2 #5: replace_measure_voice meter-aware auto-beaming (6/8 compound & 16th level-2), explicit beams, stem, and hidden alignment rests
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

from PIL import Image

from score2audio.bundle.packer import _extract_omr_sheet_boxes
from score2audio.pipeline import apply_patch_to_job, audit_job, diff_job, ingest_job, pack_job, render_and_verify_job
from score2audio.verify.score_diff import diff_midi_files, diff_scores
from score2audio.workspace import write_json_atomic
from score2audio.xml_score import read_score_file
from tests.helpers import make_fake_engines, make_fake_ffmpeg

ROOT = Path(__file__).resolve().parents[1]


def _make_simple_midi(dest: Path, notes: list[tuple[int, int, int]]) -> Path:
    """Create a minimal SMF format-0 MIDI with (delta_tick_from_start, pitch, duration_ticks) entries."""
    tpq = 480
    events: list[tuple[int, bytes]] = []
    for start_t, pitch, dur_t in notes:
        events.append((start_t, bytes([0x90, pitch, 80])))
        events.append((start_t + dur_t, bytes([0x80, pitch, 0])))
    events.sort(key=lambda x: x[0])

    def _varlen(v: int) -> bytes:
        out = [v & 0x7F]
        v >>= 7
        while v:
            out.append((v & 0x7F) | 0x80)
            v >>= 7
        return bytes(reversed(out))

    trk = bytearray()
    # Set tempo 120 BPM
    trk.extend(b"\x00\xFF\x51\x03\x07\xA1\x20")
    cur = 0
    for tick, ev in events:
        dt = max(0, tick - cur)
        cur = tick
        trk.extend(_varlen(dt))
        trk.extend(ev)
    trk.extend(b"\x00\xFF\x2F\x00")

    header = b"MThd" + struct.pack(">IHHH", 6, 0, 1, tpq)
    track = b"MTrk" + struct.pack(">I", len(trk)) + bytes(trk)
    dest.write_bytes(header + track)
    return dest


def _make_audiveris_511_omr(dest: Path, pages: int = 2) -> Path:
    """Build a synthetic Audiveris 5.11 .omr archive using direct <system>/<stack> + <staff><lines><line><point>."""
    img = Image.new("RGB", (800, 1000), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in range(1, pages + 1):
            # Intentionally place bottom system before top system in XML to verify vertical y-sorting
            sheet_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<sheet number="{p}">
  <page id="{p}">
    <system id="2">
      <part id="1">
        <staff id="3">
          <lines>
            <line id="1"><point x="60" y="520"/><point x="740" y="520"/></line>
            <line id="5"><point x="60" y="560"/><point x="740" y="560"/></line>
          </lines>
        </staff>
        <staff id="4">
          <lines>
            <line id="1"><point x="60" y="640"/><point x="740" y="640"/></line>
            <line id="5"><point x="60" y="680"/><point x="740" y="680"/></line>
          </lines>
        </staff>
      </part>
      <stack id="4" left="60" right="280"/>
      <stack id="5" left="280" right="500"/>
      <stack id="6" left="500" right="740"/>
      <stack id="99" dummy="true" left="740" right="760"/>
    </system>
    <system id="1">
      <part id="1">
        <staff id="1">
          <lines>
            <line id="1"><point x="60" y="120"/><point x="740" y="120"/></line>
            <line id="5"><point x="60" y="160"/><point x="740" y="160"/></line>
          </lines>
        </staff>
        <staff id="2">
          <lines>
            <line id="1"><point x="60" y="240"/><point x="740" y="240"/></line>
            <line id="5"><point x="60" y="280"/><point x="740" y="280"/></line>
          </lines>
        </staff>
      </part>
      <stack id="1" left="60" right="280"/>
      <stack id="2" left="280" right="500"/>
      <stack id="3" left="500" right="740"/>
    </system>
  </page>
</sheet>
"""
            zf.writestr(f"sheet#{p}/sheet#{p}.xml", sheet_xml.encode("utf-8"))
            zf.writestr(f"sheet#{p}/BINARY.png", png_bytes)
    return dest


def _make_n_measure_score(n_measures: int) -> str:
    bars = []
    for i in range(1, n_measures + 1):
        attrs = (
            "<attributes><divisions>4</divisions><time><beats>6</beats><beat-type>8</beat-type></time>"
            "<staves>2</staves>"
            '<clef number="1"><sign>G</sign><line>2</line></clef>'
            '<clef number="2"><sign>F</sign><line>4</line></clef></attributes>'
            if i == 1
            else ""
        )
        bars.append(
            f'<measure number="{i}">{attrs}'
            "<note><pitch><step>C</step><octave>5</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>"
            "<backup><duration>12</duration></backup>"
            "<note><pitch><step>F</step><octave>3</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>"
            "</measure>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<score-partwise version="4.0">'
        '<part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>'
        f'<part id="P1">{"".join(bars)}</part></score-partwise>'
    )


_REGISTER_AND_TEXTURE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <!-- m1: Normal 6/8 piano with 6 left-hand eighth notes -->
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>A</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
    </measure>
    <!-- m2: Bass clef extreme ledger-line shift (like m121/m124: F5/C6/F6 in Bass Clef!) -->
    <measure number="2">
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>5</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>6</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>6</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>6</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>5</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>6</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
    </measure>
    <!-- m3: Normal busy left hand again -->
    <measure number="3">
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>G</step><octave>2</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>D</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>G</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>B</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>D</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>G</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
    </measure>
    <!-- m4: Missing inner accompaniment layer (like m125: left hand drops to 1 dotted half while RH moves!) -->
    <measure number="4">
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <!-- m5: Normal busy left hand resumes + legitimate 8va high treble C7 (must NOT false-positive!) -->
    <measure number="5">
      <direction><direction-type><octave-shift type="down" size="8" number="1"/></direction-type><staff>1</staff></direction>
      <note><pitch><step>C</step><octave>7</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>B</step><octave>6</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>A</step><octave>6</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <direction><direction-type><octave-shift type="stop" size="8" number="1"/></direction-type><staff>1</staff></direction>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>A</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
    </measure>
  </part>
</score-partwise>
"""


class TestV003Hardening(unittest.TestCase):
    def test_p0_audiveris_511_system_stack_and_nested_staff_lines_crops(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "twelve.musicxml"
            score.write_text(_make_n_measure_score(12), encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")

            omr_dir = ws.root / "omr-audiveris"
            omr_dir.mkdir(parents=True, exist_ok=True)
            omr_path = _make_audiveris_511_omr(omr_dir / "score.omr", pages=2)

            # Verify direct box extraction sorts systems top-to-bottom and excludes dummy stack
            with zipfile.ZipFile(omr_path, "r") as zf:
                boxes_p1 = _extract_omr_sheet_boxes(zf.read("sheet#1/sheet#1.xml"), 1)
            self.assertEqual(len(boxes_p1), 6)
            self.assertEqual(boxes_p1[0].y0, 120.0)
            self.assertEqual(boxes_p1[0].y1, 280.0)
            self.assertEqual(boxes_p1[3].y0, 520.0)
            self.assertEqual(boxes_p1[3].y1, 680.0)

            # End-to-end pack_job with manual --extra-measure on m1 and m12 must extract source crops from .omr
            bundle, _, _ = pack_job(ws, extra_suspect_measures=[1, 12])
            self.assertEqual(len(bundle.items), 2)
            self.assertEqual(bundle.items[0].source_crop_path, "crops/m0001-source.png")
            self.assertEqual(bundle.items[1].source_crop_path, "crops/m0012-source.png")
            self.assertEqual(bundle.items[0].code, "MANUAL_REVIEW_MEASURE")
            self.assertTrue(bundle.items[0].issue_id.startswith("MAN-"))
            self.assertNotIn("A2", bundle.items[0].detail)

    def test_p0_clef_register_anomaly_and_texture_drop_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "reg_tex.musicxml"
            score.write_text(_REGISTER_AND_TEXTURE_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")
            rep, _ = audit_job(ws)

            reg_issues = [i for i in rep.quality_issues if i.code == "CLEF_REGISTER_ANOMALY"]
            self.assertEqual(len(reg_issues), 1)
            self.assertEqual(reg_issues[0].measure_ordinal, 2)
            self.assertEqual(reg_issues[0].staff, "2")
            self.assertEqual(reg_issues[0].severity, "warning")

            tex_issues = [i for i in rep.quality_issues if i.code == "STAFF_TEXTURE_DROP"]
            self.assertEqual(len(tex_issues), 1)
            self.assertEqual(tex_issues[0].measure_ordinal, 4)
            self.assertEqual(tex_issues[0].staff, "2")
            self.assertEqual(tex_issues[0].severity, "advisory")

            # Legitimate 8va C7 on m5 must NOT trigger CLEF_REGISTER_ANOMALY
            self.assertFalse(any(i.measure_ordinal == 5 for i in rep.quality_issues))

            # Advisory texture drop + warning register anomaly do NOT block default --strict (--fail-on blocker)
            self.assertEqual(rep.blocker_count, 0)
            self.assertEqual(rep.warning_count, 1)

    def test_p1_manual_vs_audio_a2_extra_measure_labeling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "clean.musicxml"
            score.write_text(_make_n_measure_score(3), encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")

            # Default CLI pack --extra-measure -> MANUAL_REVIEW_MEASURE / MAN-xxx
            env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
            p = subprocess.run(
                [sys.executable, "-m", "score2audio", "pack", str(ws.root), "--extra-measure", "2", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            b_manual = json.loads(Path(out["bundle_path"]).read_text(encoding="utf-8"))
            self.assertEqual(b_manual["items"][0]["code"], "MANUAL_REVIEW_MEASURE")
            self.assertTrue(b_manual["items"][0]["issue_id"].startswith("MAN-"))
            self.assertNotIn("A2", b_manual["items"][0]["detail"])

            # Explicit --extra-source audio_a2 -> AUDIO_SUSPECT_MEASURE / AUD-xxx
            p2 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "score2audio",
                    "pack",
                    str(ws.root),
                    "--extra-measure",
                    "2",
                    "--extra-source",
                    "audio_a2",
                    "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            out2 = json.loads(p2.stdout)
            b_a2 = json.loads(Path(out2["bundle_path"]).read_text(encoding="utf-8"))
            self.assertEqual(b_a2["items"][0]["code"], "AUDIO_SUSPECT_MEASURE")
            self.assertTrue(b_a2["items"][0]["issue_id"].startswith("AUD-"))
            self.assertIn("A2", b_a2["items"][0]["detail"])

    def test_p1_patch_diff_catches_pitch_slip_with_same_coverage_and_builds_3way_panel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = make_fake_engines(d)
            score = d / "pitch_slip.musicxml"
            score.write_text(_make_n_measure_score(2), encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job")

            # Apply a 1-step pitch change on m2 staff 2 voice 5 (F3 -> G3): note count stays identical!
            patch_data = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "op-pitch-1",
                        "op": "set_note_pitch",
                        "target": {"measure": 2, "staff": "2", "voice": "5", "onset_quarter": "0", "note_index": 0},
                        "before": {"step": "F", "alter": 0, "octave": 3},
                        "after": {"step": "G", "alter": 0, "octave": 3},
                        "confidence": 0.96,
                        "evidence": "Correct bass pitch by 1 staff step.",
                    }
                ],
            }
            p_file = write_json_atomic(d / "p.json", patch_data)
            apply_rep, _ = apply_patch_to_job(ws, p_file)
            self.assertEqual(apply_rep.status, "applied")
            self.assertEqual(apply_rep.changed_measures, [2])
            self.assertIsNotNone(apply_rep.diff_report)
            assert apply_rep.diff_summary is not None
            self.assertEqual(apply_rep.diff_summary["pitch_changes"], 1)
            self.assertEqual(apply_rep.diff_summary["before_note_ons"], apply_rep.diff_summary["after_note_ons"])

            # Verify MIDI pitch substitution diff (same NoteOn count, 3 pitch changes like m121)
            m_before = _make_simple_midi(d / "before.mid", [(0, 55, 240), (240, 61, 240), (480, 67, 240)])
            m_after = _make_simple_midi(d / "after.mid", [(0, 53, 240), (240, 60, 240), (480, 65, 240)])
            mdiff = diff_midi_files(m_before, m_after)
            self.assertEqual(mdiff["before_note_ons"], 3)
            self.assertEqual(mdiff["after_note_ons"], 3)
            self.assertEqual(mdiff["pitch_substitution_onsets"], 3)
            self.assertEqual(mdiff["pitch_substitutions"][0]["before_pitches"], ["G3"])
            self.assertEqual(mdiff["pitch_substitutions"][0]["after_pitches"], ["F3"])

            # Verify diff_job with --panel generates 3-way HTML panel including measureDiff
            diff_data, diff_path, panel_path = diff_job(
                ws,
                before_midi=m_before,
                after_midi=m_after,
                build_panel=True,
                musescore_exe=synth,
            )
            self.assertTrue(diff_path.is_file())
            self.assertEqual(diff_data["changed_measures"], [2])
            self.assertEqual(diff_data["measures"][0]["pitch_changes"][0]["before"], ["F3"])
            self.assertEqual(diff_data["measures"][0]["pitch_changes"][0]["after"], ["G3"])
            self.assertIsNotNone(panel_path)
            assert panel_path is not None
            html_text = panel_path.read_text(encoding="utf-8")
            self.assertIn("grid-3", html_text)
            self.assertIn("修補前後音高與起音差異", html_text)
            self.assertIn("Content-Security-Policy", html_text)

    def test_p2_replace_measure_voice_beaming_stem_and_hidden_rests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "six_eight.musicxml"
            score.write_text(_make_n_measure_score(1), encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job")

            # Rebuild voice 1 in 6/8 with:
            # - Group 1 (0..3/2): 2 eighths + 2 sixteenths -> auto-beamed level 1 (begin/continue/continue/end) + level 2 (begin/end on sixteenths)
            # - Group 2 (3/2..3): hidden alignment rest (print_object=False) + 2 eighths with stem="up" and explicit beam override
            patch_data = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "op-beam-1",
                        "op": "replace_measure_voice",
                        "target": {"measure": 1, "staff": "1", "voice": "1"},
                        "before": {"note_count": 1, "total_quarters": "3"},
                        "after": {
                            "divisions": 4,
                            "events": [
                                {"onset": "0", "dur": "1/2", "pitch": "A4", "stem": "up"},
                                {"onset": "1/2", "dur": "1/2", "pitch": "B4", "stem": "up"},
                                {"onset": "1", "dur": "1/4", "pitch": "C5", "stem": "up"},
                                {"onset": "5/4", "dur": "1/4", "pitch": "D5", "stem": "up"},
                                {"onset": "3/2", "dur": "1/2", "rest": True, "print_object": False},
                                {"onset": "2", "dur": "1/2", "pitch": "E5", "stem": "down", "beam": "begin"},
                                {"onset": "5/2", "dur": "1/2", "pitch": "F5", "stem": "down", "beam": "end"},
                            ],
                        },
                        "confidence": 0.95,
                        "evidence": "Rebuild 6/8 voice with compound beaming, stems, and hidden alignment rest.",
                    }
                ],
            }
            p_file = write_json_atomic(d / "beam.json", patch_data)
            rep, _ = apply_patch_to_job(ws, p_file)
            self.assertEqual(rep.status, "applied", rep.errors)

            manifest2 = ws.load_manifest()
            active = ws.resolve_internal(manifest2.active_musicxml)
            assert active is not None
            root, ns, _ = read_score_file(active)
            m1 = root.find(f".//{ns}measure")
            assert m1 is not None
            v1_notes = [n for n in m1.findall(ns + "note") if (n.findtext(ns + "voice") or "1") == "1"]
            self.assertEqual(len(v1_notes), 7)

            # Check level-1 & level-2 auto-beams in beat group 1 (notes 0..3)
            def _beams(note_el) -> list[tuple[str, str]]:
                return [(b.attrib.get("number", ""), b.text or "") for b in note_el.findall(ns + "beam")]

            self.assertEqual(_beams(v1_notes[0]), [("1", "begin")])
            self.assertEqual(_beams(v1_notes[1]), [("1", "continue")])
            self.assertEqual(_beams(v1_notes[2]), [("1", "continue"), ("2", "begin")])
            self.assertEqual(_beams(v1_notes[3]), [("1", "end"), ("2", "end")])
            self.assertEqual(v1_notes[0].findtext(ns + "stem"), "up")

            # Check hidden alignment rest (note 4)
            self.assertIsNotNone(v1_notes[4].find(ns + "rest"))
            self.assertEqual(v1_notes[4].attrib.get("print-object"), "no")

            # Check explicit beams & stem on notes 5..6
            self.assertEqual(_beams(v1_notes[5]), [("1", "begin")])
            self.assertEqual(_beams(v1_notes[6]), [("1", "end")])
            self.assertEqual(v1_notes[5].findtext(ns + "stem"), "down")

            # Verify valid MusicXML DTD order: stem before staff, beam after staff
            tags = [el.tag.split("}")[-1] for el in list(v1_notes[2])]
            self.assertLess(tags.index("stem"), tags.index("staff"))
            self.assertLess(tags.index("staff"), tags.index("beam"))


if __name__ == "__main__":
    unittest.main()
