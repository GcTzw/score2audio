"""Regression tests for v004 real-score findings (P0-P2):
- P0 #1: STAFF_TEXTURE_DROP catches isolated accompaniment drop with asymmetric neighbors (4 vs 6 onsets, like m124/m125/m126)
- P0 #2: .omr source crop vertical padding preserves deep low-bass ledger lines without clipping
- P1 #3: diff_scores & 3-way diff panel include structural-only edits (e.g., set_repeat_or_ending)
- P1 #4: diff_scores classifies tie-only edits into tie_changes rather than duration_changes
- P2 #5: Hash-bound review-ack (`score2audio ack`): acknowledges warnings, forbids blockers, auto-invalidates on measure edit
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from PIL import Image, ImageDraw

from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import ReviewAckEntry, ReviewAckFile
from score2audio.pipeline import (
    ack_warning_in_job,
    apply_patch_to_job,
    audit_job,
    clear_review_acks_in_job,
    diff_job,
    ingest_job,
    pack_job,
    render_and_verify_job,
)
from score2audio.workspace import write_json_atomic
from tests.helpers import make_fake_engines, make_fake_ffmpeg

ROOT = Path(__file__).resolve().parents[1]

_ASYMMETRIC_TEXTURE_DROP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <!-- m1: Left hand has 4 distinct onsets (like m124) -->
    <measure number="124">
      <attributes>
        <divisions>4</divisions>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>2</duration><voice>5</voice><type>eighth</type><staff>2</staff></note>
      <note><pitch><step>A</step><octave>3</octave></pitch><duration>6</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
    </measure>
    <!-- m2: Left hand drops to 1 sustained bass note while RH has 4 onsets (like m125!) -->
    <measure number="125">
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>3</duration><voice>1</voice><type>eighth</type><dot/><staff>1</staff></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>3</duration><voice>1</voice><type>eighth</type><dot/><staff>1</staff></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>3</duration><voice>1</voice><type>eighth</type><dot/><staff>1</staff></note>
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>3</duration><voice>1</voice><type>eighth</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <!-- m3: Left hand has 6 distinct onsets (like m126) -->
    <measure number="126">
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
    <!-- m4: Genuine cadence bar where RH also slows down to 2 onsets -> must NOT trigger -->
    <measure number="127">
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>6</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><pitch><step>F</step><octave>4</octave></pitch><duration>6</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>F</step><octave>2</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <!-- m5: Busy left hand resumes -->
    <measure number="128">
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
  </part>
</score-partwise>
"""

_STRUCTURAL_AND_TIE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <barline location="left"><ending number="1" type="start"/></barline>
      <attributes>
        <divisions>4</divisions>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>A</step><alter>-1</alter><octave>2</octave></pitch><duration>12</duration><tie type="start"/><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <measure number="2">
      <note><pitch><step>D</step><octave>5</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <!-- Same pitch & duration, only tie will be added in patch -->
      <note><pitch><step>A</step><alter>-1</alter><octave>2</octave></pitch><duration>6</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
      <note><pitch><step>E</step><alter>-1</alter><octave>3</octave></pitch><duration>6</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
    </measure>
  </part>
</score-partwise>
"""

_WARNING_AND_BLOCKER_ACK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <!-- m1: Genuine ultra-low Db1 (MIDI 25) -> CLEF_REGISTER_ANOMALY warning -->
    <measure number="77">
      <attributes>
        <divisions>4</divisions>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>D</step><alter>-1</alter><octave>1</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <!-- m2: Genuine ultra-low Db1 (MIDI 25) -> second CLEF_REGISTER_ANOMALY warning -->
    <measure number="106">
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>12</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <backup><duration>12</duration></backup>
      <note><pitch><step>D</step><alter>-1</alter><octave>1</octave></pitch><duration>12</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
  </part>
</score-partwise>
"""


class TestV004Hardening(unittest.TestCase):
    def test_p0_texture_drop_catches_asymmetric_4_and_6_neighbors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "tex.musicxml"
            score.write_text(_ASYMMETRIC_TEXTURE_DROP_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")
            rep, _ = audit_job(ws)

            tex_issues = [i for i in rep.quality_issues if i.code == "STAFF_TEXTURE_DROP"]
            self.assertEqual(len(tex_issues), 1)
            self.assertEqual(tex_issues[0].measure_ordinal, 2)
            self.assertEqual(tex_issues[0].measure, "125")
            self.assertEqual(tex_issues[0].staff, "2")
            self.assertEqual(tex_issues[0].severity, "advisory")
            # m4 (cadence bar with RH=2 onsets) must NOT trigger
            self.assertFalse(any(i.measure_ordinal == 4 for i in tex_issues))

    def test_p0_omr_crop_vertical_padding_preserves_deep_low_bass_ledger_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "low.musicxml"
            score.write_text(_WARNING_AND_BLOCKER_ACK_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job")
            audit_job(ws)

            # Build a sheet PNG (600x600) with staff lines y=120..280 (box_h=160)
            # and a distinctive red marker at y = 280 + 50 = 330 (deep below bass staff, like Db1 ledger lines!)
            # Under the old 18% pad_y (~28.8px -> y_max=312), y=330 was completely clipped!
            im = Image.new("RGB", (600, 600), (255, 255, 255))
            draw = ImageDraw.Draw(im)
            draw.rectangle((140, 328, 160, 336), fill=(220, 20, 20))
            buf = io.BytesIO()
            im.save(buf, format="PNG")

            sheet_xml = """<?xml version="1.0" encoding="UTF-8"?>
<sheet number="1"><page id="1"><system id="1">
  <part id="1">
    <staff id="1"><lines><line id="1"><point x="60" y="120"/><point x="540" y="120"/></line></lines></staff>
    <staff id="2"><lines><line id="5"><point x="60" y="280"/><point x="540" y="280"/></line></lines></staff>
  </part>
  <stack id="1" left="60" right="300"/>
  <stack id="2" left="300" right="540"/>
</system></page></sheet>
"""
            omr_dir = ws.root / "omr-audiveris"
            omr_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(omr_dir / "score.omr", "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("sheet#1/sheet#1.xml", sheet_xml.encode("utf-8"))
                zf.writestr("sheet#1/BINARY.png", buf.getvalue())

            bundle, bundle_path, _ = pack_job(ws)
            crop_rel = bundle.items[0].source_crop_path
            self.assertIsNotNone(crop_rel)
            assert crop_rel is not None
            crop_img = Image.open(bundle_path.parent / crop_rel).convert("RGB")
            # Confirm the deep-bass red marker (y=330) is preserved inside the crop!
            raw = crop_img.tobytes()
            has_red_marker = any(
                raw[i] > 180 and raw[i + 1] < 60 and raw[i + 2] < 60
                for i in range(0, len(raw), 3)
            )
            self.assertTrue(has_red_marker, "Expected deep bass ledger-line marker at y=330 to be visible in crop")

    def test_p1_diff_tracks_structural_only_changes_and_separates_tie_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = make_fake_engines(d)
            score = d / "struct_tie.musicxml"
            score.write_text(_STRUCTURAL_AND_TIE_XML, encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job")

            # Patch:
            # - m1: structural-only edit (remove spurious ending on left barline; zero note changes!)
            # - m2: tie-only edit on voice 5 onset 0 (same pitch Ab2, same dur 3/2, add tie="stop")
            patch_data = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": manifest.active_sha256},
                "operations": [
                    {
                        "id": "op-rm-end",
                        "op": "set_repeat_or_ending",
                        "target": {"measure": 1},
                        "before": {"location": "left", "ending_number": "1", "ending_type": "start"},
                        "after": {"location": "left", "remove_ending": True},
                        "confidence": 0.99,
                        "evidence": "Remove spurious OMR ending bracket.",
                    },
                    {
                        "id": "op-tie-m2",
                        "op": "replace_measure_voice",
                        "target": {"measure": 2, "staff": "2", "voice": "5"},
                        "before": {"note_count": 2, "total_quarters": "3"},
                        "after": {
                            "events": [
                                {"onset": "0", "dur": "3/2", "pitch": "Ab2", "tie": "stop"},
                                {"onset": "3/2", "dur": "3/2", "pitch": "Eb3"},
                            ]
                        },
                        "confidence": 0.98,
                        "evidence": "Add cross-bar tie stop on Ab2 without changing pitch or duration.",
                    },
                ],
            }
            p_file = write_json_atomic(d / "p.json", patch_data)
            rep, _ = apply_patch_to_job(ws, p_file)
            self.assertEqual(rep.status, "applied", rep.errors)
            # BOTH m1 (structural-only) and m2 (tie-only) MUST appear in changed_measures!
            self.assertEqual(rep.changed_measures, [1, 2])
            assert rep.diff_summary is not None
            self.assertEqual(rep.diff_summary["structural_changes"], 1)
            self.assertEqual(rep.diff_summary["tie_changes"], 1)
            self.assertEqual(rep.diff_summary["duration_changes"], 0)
            self.assertEqual(rep.diff_summary["pitch_changes"], 0)

            diff_data, _, panel_path = diff_job(ws, build_panel=True, musescore_exe=synth)
            m1_diff = next(m for m in diff_data["measures"] if m["measure_ordinal"] == 1)
            m2_diff = next(m for m in diff_data["measures"] if m["measure_ordinal"] == 2)
            self.assertEqual(m1_diff["structural_changes"][0]["kind"], "barlines")
            self.assertEqual(m2_diff["tie_changes"][0]["before_ties"], ["none"])
            self.assertEqual(m2_diff["tie_changes"][0]["after_ties"], ["stop"])
            self.assertEqual(m2_diff["duration_changes"], [])
            self.assertIsNotNone(panel_path)
            assert panel_path is not None
            html_txt = panel_path.read_text(encoding="utf-8")
            self.assertIn("structural_changes", html_txt)
            self.assertIn("tie_changes", html_txt)

    def test_p2_hash_bound_ack_silences_verified_warnings_forbids_blockers_and_invalidates_on_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)

            # 1. Start with two genuine Db1 warnings (m1 & m2)
            score = d / "ack_test.musicxml"
            score.write_text(_WARNING_AND_BLOCKER_ACK_XML, encoding="utf-8")
            ws, manifest = ingest_job(score, d / "job")
            a0, _ = audit_job(ws)
            self.assertEqual(a0.warning_count, 2)
            self.assertEqual(a0.acknowledged_count, 0)

            # Strict --fail-on warning blocks before ack
            v_blk, _ = render_and_verify_job(ws, strict=True, fail_on="warning", musescore_exe=synth, ffmpeg_exe=ff)
            self.assertEqual(v_blk.exit_code, ExitCode.AUDIT_OR_OMR_BLOCKED)

            # 2. Acknowledge m1 via CLI `score2audio ack` and m2 via Python helper
            env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
            p = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "score2audio",
                    "ack",
                    str(ws.root),
                    "--measure",
                    "1",
                    "--code",
                    "CLEF_REGISTER_ANOMALY",
                    "--note",
                    "原譜確為 Db1 低音八度",
                    "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["remaining_warnings"], 1)
            self.assertEqual(out["acknowledged_count"], 1)

            ack_warning_in_job(ws, measure_ordinal=2, code="CLEF_REGISTER_ANOMALY", note="原譜確為 Db1")
            a1, _ = audit_job(ws)
            self.assertEqual(a1.warning_count, 0)
            self.assertEqual(a1.acknowledged_count, 2)
            self.assertEqual(a1.acknowledged_issues[0]["ack_note"], "原譜確為 Db1 低音八度")

            # Now --strict --fail-on warning passes!
            v_ok, _ = render_and_verify_job(ws, strict=True, fail_on="warning", musescore_exe=synth, ffmpeg_exe=ff)
            self.assertEqual(v_ok.exit_code, ExitCode.OK, v_ok)

            # 3. Editing m1 (changing its XML hash) must auto-invalidate m1's ack while preserving m2's ack!
            patch_m1 = {
                "schema_version": "score2audio-patch-v1",
                "bindings": {"base_musicxml_sha256": ws.load_manifest().active_sha256},
                "operations": [
                    {
                        "id": "op-touch-m1",
                        "op": "set_note_pitch",
                        "target": {"measure": 1, "staff": "2", "voice": "5", "onset_quarter": "0", "note_index": 0},
                        "before": {"step": "D", "alter": -1, "octave": 1},
                        "after": {"step": "C", "alter": 0, "octave": 1},
                        "confidence": 0.95,
                        "evidence": "Touch m1 pitch to verify hash invalidation.",
                    }
                ],
            }
            p_file = write_json_atomic(d / "touch_m1.json", patch_m1)
            apply_patch_to_job(ws, p_file)
            a2, _ = audit_job(ws)
            self.assertEqual(a2.warning_count, 1)
            self.assertEqual(a2.quality_issues[0].measure_ordinal, 1)
            self.assertEqual(a2.acknowledged_count, 1)
            self.assertEqual(a2.acknowledged_issues[0]["measure_ordinal"], 2)

            # 4. Clear acks restores m2 warning too
            clear_review_acks_in_job(ws)
            a3, _ = audit_job(ws)
            self.assertEqual(a3.warning_count, 2)
            self.assertEqual(a3.acknowledged_count, 0)

            # 5. Blockers can NEVER be acknowledged via API OR via hand-tampered review-ack.json!
            blk_score = d / "blk.musicxml"
            blk_score.write_text(_STRUCTURAL_AND_TIE_XML, encoding="utf-8")
            ws_b, _ = ingest_job(blk_score, d / "job-blk")
            with self.assertRaises(Score2AudioError) as ctx:
                ack_warning_in_job(
                    ws_b,
                    measure_ordinal=1,
                    code="REPEAT_ENDING_STRUCTURE",
                    note="attempt to silence blocker",
                )
            self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR)

            # Even if tampered directly into review-ack.json with matching measure hash, blocker stays active!
            from score2audio.pipeline import _measure_xml_sha256
            from score2audio.xml_score import iter_measure_states, read_score_file

            b_active = ws_b.resolve_internal(ws_b.load_manifest().active_musicxml)
            assert b_active is not None
            b_root, b_ns, _ = read_score_file(b_active)
            m1_sha = _measure_xml_sha256(iter_measure_states(b_root, b_ns)[0].element)
            tampered = ReviewAckFile(
                entries=[
                    ReviewAckEntry(
                        measure_ordinal=1,
                        code="REPEAT_ENDING_STRUCTURE",
                        measure_xml_sha256=m1_sha,
                        note="tampered blocker ack",
                        created_at_utc="2026-12-27T00:00:00Z",
                    )
                ]
            )
            write_json_atomic(ws_b.review_ack_path, tampered)
            a_blk, _ = audit_job(ws_b)
            self.assertGreater(a_blk.blocker_count, 0)
            self.assertEqual(a_blk.acknowledged_count, 0)


if __name__ == "__main__":
    unittest.main()
