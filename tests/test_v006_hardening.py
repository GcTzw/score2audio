"""Regression tests for v006 hardening:
- P0: replace_measure_voice preserves/infers tuplet <type>, <time-modification>, and <tuplet>
  so rebuilding 16th-note triplets (1/6 quarter) passes MEASURE_TIMELINE_CORRUPTION cleanly.
- P0: duplicate (measure, voice) replace_measure_voice ops in one patch or across batches are
  rejected instead of silently overwriting cross-staff voices, and cross-staff note_count
  mismatches report per-staff breakdown.
- P1: ScorePatchV1 supports up to 512 operations and apply_patches_to_job validates & applies
  multiple patch batches atomically in one version.
- P1: oracle import/audit expose reading_sha256 and apply --reference enforces bindings.reference_sha256.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

from click.testing import CliRunner

from score2audio.audit.rules import inspect_measure_timeline_corruption
from score2audio.cli import cli
from score2audio.models import PatchBindings, PatchOperation, PatchTarget, ScorePatchV1
from score2audio.patch.engine import apply_patch_bytes
from score2audio.pipeline import apply_patch_to_job, apply_patches_to_job, audit_job, ingest_job
from score2audio.workspace import sha256_bytes, sha256_file, write_json_atomic
from score2audio.xml_score import read_score_bytes


def _score_6_8_with_div12(*, cross_staff_voice1: bool = False) -> bytes:
    """Synthetic 2-measure 6/8 score (divisions=12, expected_quarters=3)."""
    if cross_staff_voice1:
        m2_notes = """
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>2</staff></note>
      <backup><duration>36</duration></backup>
      <note><pitch><step>A</step><octave>2</octave></pitch><duration>36</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
"""
    else:
        m2_notes = """
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>18</duration><voice>1</voice><type>quarter</type><dot/><staff>1</staff></note>
      <backup><duration>36</duration></backup>
      <note><pitch><step>A</step><octave>2</octave></pitch><duration>36</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
"""
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>12</divisions>
        <key><fifths>-4</fifths></key>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>36</duration><voice>1</voice><type>half</type><dot/><staff>1</staff></note>
      <backup><duration>36</duration></backup>
      <note><pitch><step>A</step><alter>-1</alter><octave>2</octave></pitch><duration>36</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <measure number="2">
      {m2_notes}
    </measure>
  </part>
</score-partwise>
"""
    return xml.encode("utf-8")


class TestV006Hardening(unittest.TestCase):
    def test_p0_replace_measure_voice_infers_16th_triplet_and_passes_timeline_audit(self) -> None:
        score = _score_6_8_with_div12()
        patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "m2v1-triplet",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "1", "voice": "1"},
                    "before": {"note_count": 2},
                    "after": {
                        "events": [
                            {"onset": "0", "dur": "3/2", "pitches": ["C5"]},
                            {"onset": "3/2", "dur": "1/6", "pitches": ["C5"]},
                            {"onset": "5/3", "dur": "1/6", "pitches": ["Db5"]},
                            {"onset": "11/6", "dur": "1/6", "pitches": ["C5"]},
                            {"onset": "2", "dur": "1/2", "pitches": ["Ab4"]},
                            {"onset": "5/2", "dur": "1/2", "rest": True},
                        ]
                    },
                    "confidence": 0.95,
                    "evidence": "Rebuild 16th-note triplet (3x 1/6 quarter) on beat 4.",
                }
            ],
        }
        new_bytes, rep = apply_patch_bytes(score, patch)
        self.assertEqual(rep.status, "applied", rep.errors)
        assert new_bytes is not None

        root, ns, _ = read_score_bytes(new_bytes)
        # Timeline corruption audit must report 0 issues after rebuild
        timeline_issues = inspect_measure_timeline_corruption(root, ns)
        self.assertEqual(timeline_issues, [])

        m2 = root.findall(f".//{ns}measure")[1]
        v1_notes = [n for n in m2.findall(f"{ns}note") if n.findtext(f"{ns}voice") == "1"]
        self.assertEqual(len(v1_notes), 6)

        # Notes 1, 2, 3 are the 16th-note triplet
        for idx, expected_tuplet in ((1, "start"), (2, None), (3, "stop")):
            n_el = v1_notes[idx]
            self.assertEqual(n_el.findtext(f"{ns}type"), "16th")
            tm = n_el.find(f"{ns}time-modification")
            self.assertIsNotNone(tm)
            self.assertEqual(tm.findtext(f"{ns}actual-notes"), "3")
            self.assertEqual(tm.findtext(f"{ns}normal-notes"), "2")
            # DTD order: <time-modification> must appear before <staff>
            tags = [c.tag for c in list(n_el)]
            self.assertLess(tags.index(f"{ns}time-modification"), tags.index(f"{ns}staff"))
            tup = n_el.find(f"{ns}notations/{ns}tuplet")
            if expected_tuplet is None:
                self.assertIsNone(tup)
            else:
                self.assertIsNotNone(tup)
                self.assertEqual(tup.attrib.get("type"), expected_tuplet)

        # Explicit non-standard tuplet (5:4) with unclosed non-dyadic error check
        bad_patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "m2v1-unclosed",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "1", "voice": "1"},
                    "before": {"note_count": 2},
                    "after": {
                        "events": [
                            {"onset": "0", "dur": "1/6", "pitches": ["C5"]},
                        ]
                    },
                    "confidence": 0.95,
                    "evidence": "Single unclosed 1/6 note without tuplet ratio.",
                }
            ],
        }
        _, bad_rep = apply_patch_bytes(score, bad_patch)
        self.assertEqual(bad_rep.status, "rejected")
        self.assertTrue(any("time-modification" in e for e in bad_rep.errors))

    def test_p0_duplicate_replace_measure_voice_and_cross_staff_breakdown(self) -> None:
        score = _score_6_8_with_div12(cross_staff_voice1=True)

        # 1. Duplicate (measure=2, voice=1) across staff 1 & staff 2 in same patch must be rejected
        dup_patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "m2v1-s1",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "1", "voice": "1"},
                    "before": {"note_count": 2},
                    "after": {"events": [{"onset": "0", "dur": "3", "pitches": ["E4"]}]},
                    "confidence": 0.95,
                    "evidence": "Staff 1 overwrite.",
                },
                {
                    "id": "m2v1-s2",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "2", "voice": "1"},
                    "before": {"note_count": 1},
                    "after": {"events": []},
                    "confidence": 0.95,
                    "evidence": "Duplicate voice 1 overwrite on staff 2.",
                },
            ],
        }
        _, dup_rep = apply_patch_bytes(score, dup_patch)
        self.assertEqual(dup_rep.status, "rejected")
        self.assertTrue(any("重複以 replace_measure_voice" in e for e in dup_rep.errors), dup_rep.errors)

        # 2. Cross-staff note_count mismatch must include per-staff breakdown
        mismatch_patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "m2v1-bad-count",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "1", "voice": "1"},
                    "before": {"note_count": 1},
                    "after": {"events": [{"onset": "0", "dur": "3", "pitches": ["E4"]}]},
                    "confidence": 0.95,
                    "evidence": "Forgot staff 2 note in voice 1.",
                }
            ],
        }
        _, mis_rep = apply_patch_bytes(score, mismatch_patch)
        self.assertEqual(mis_rep.status, "rejected")
        self.assertTrue(any("跨譜表分佈" in e for e in mis_rep.errors), mis_rep.errors)

    def test_p1_patch_cap_512_and_atomic_multi_batch_apply(self) -> None:
        # 1. Model accepts > 128 operations (e.g. 150) up to 512
        ops = [
            PatchOperation(
                id=f"op-{i:03d}",
                op="set_tempo",
                target=PatchTarget(measure=1),
                after={"bpm": 72},
                confidence=0.95,
                evidence="Batch capacity check.",
            )
            for i in range(150)
        ]
        model = ScorePatchV1(bindings=PatchBindings(base_musicxml_sha256="abc123"), operations=ops)
        self.assertEqual(len(model.operations), 150)

        # 2. Multi-batch atomic apply via apply_patches_to_job & CLI
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score_path = d / "score.musicxml"
            score_bytes = _score_6_8_with_div12()
            score_path.write_bytes(score_bytes)
            ws, _ = ingest_job(score_path, d / "job")
            audit_job(ws)
            active_path = ws.resolve_internal(ws.load_manifest().active_musicxml)
            assert active_path is not None
            base_sha = sha256_file(active_path)

            b1 = d / "batch1.json"
            b2 = d / "batch2.json"
            write_json_atomic(
                b1,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {"base_musicxml_sha256": base_sha},
                    "operations": [
                        {
                            "id": "m1v1",
                            "op": "replace_measure_voice",
                            "target": {"measure": 1, "staff": "1", "voice": "1"},
                            "before": {"note_count": 1},
                            "after": {"events": [{"onset": "0", "dur": "3", "pitches": ["D5"]}]},
                            "confidence": 0.95,
                            "evidence": "Batch 1 edits measure 1.",
                        }
                    ],
                },
            )
            write_json_atomic(
                b2,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {"base_musicxml_sha256": base_sha},
                    "operations": [
                        {
                            "id": "m2v1",
                            "op": "replace_measure_voice",
                            "target": {"measure": 2, "staff": "1", "voice": "1"},
                            "before": {"note_count": 2},
                            "after": {"events": [{"onset": "0", "dur": "3", "pitches": ["F5"]}]},
                            "confidence": 0.95,
                            "evidence": "Batch 2 edits measure 2.",
                        }
                    ],
                },
            )

            # First verify atomic rollback if batch 2 conflicts with batch 1 on same (measure, voice)
            b2_conflict = d / "batch2_conflict.json"
            write_json_atomic(
                b2_conflict,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {"base_musicxml_sha256": base_sha},
                    "operations": [
                        {
                            "id": "m1v1-dup",
                            "op": "replace_measure_voice",
                            "target": {"measure": 1, "staff": "1", "voice": "1"},
                            "before": {"note_count": 1},
                            "after": {"events": [{"onset": "0", "dur": "3", "pitches": ["E5"]}]},
                            "confidence": 0.95,
                            "evidence": "Conflicts with batch 1.",
                        }
                    ],
                },
            )
            rej_rep, _ = apply_patches_to_job(ws, [b1, b2_conflict])
            self.assertEqual(rej_rep.status, "rejected")
            self.assertEqual(ws.load_manifest().ai_patch_rounds, 0)

            # Now apply valid 2-batch sequence atomically via CLI
            runner = CliRunner()
            res = runner.invoke(
                cli,
                ["apply", str(ws.root), "--patch", str(b1), "--patch", str(b2), "--json"],
            )
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertEqual(ws.load_manifest().ai_patch_rounds, 1)
            active = ws.resolve_internal(ws.load_manifest().active_musicxml)
            assert active is not None
            root, ns, _ = read_score_bytes(active.read_bytes())
            steps = [m.findtext(f"{ns}note/{ns}pitch/{ns}step") for m in root.findall(f".//{ns}measure")]
            self.assertEqual(steps, ["D", "F"])

    def test_p1_reference_sha256_binding_enforced_on_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score_path = d / "score.musicxml"
            score_bytes = _score_6_8_with_div12()
            score_path.write_bytes(score_bytes)
            ws, _ = ingest_job(score_path, d / "job")
            active_path = ws.resolve_internal(ws.load_manifest().active_musicxml)
            assert active_path is not None
            base_sha = sha256_file(active_path)

            reading_v1 = d / "reading-0001.json"
            reading_v2 = d / "reading-0002.json"
            reading_v1.write_text('{"revision": 1, "m110": ["Eb5", "G5"]}\n', encoding="utf-8")
            reading_v2.write_text('{"revision": 2, "m110": ["F5", "Ab5"]}\n', encoding="utf-8")
            sha_v1 = sha256_file(reading_v1)
            sha_v2 = sha256_file(reading_v2)

            # Patch bound to reading_v1 must be rejected when --reference points to reading_v2
            stale_patch = d / "stale.json"
            write_json_atomic(
                stale_patch,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {
                        "base_musicxml_sha256": base_sha,
                        "reference_sha256": sha_v1,
                    },
                    "operations": [
                        {
                            "id": "m1-t",
                            "op": "set_tempo",
                            "target": {"measure": 1},
                            "after": {"bpm": 72},
                            "confidence": 0.95,
                            "evidence": "Stale reading binding.",
                        }
                    ],
                },
            )
            rep_stale, _ = apply_patch_to_job(ws, stale_patch, reference_path=reading_v2)
            self.assertEqual(rep_stale.status, "rejected")
            self.assertTrue(any("reference_sha256" in e for e in rep_stale.errors))

            # Patch missing reference_sha256 must also be rejected when --reference is explicitly passed
            unbound_patch = d / "unbound.json"
            write_json_atomic(
                unbound_patch,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {"base_musicxml_sha256": base_sha},
                    "operations": [
                        {
                            "id": "m1-t2",
                            "op": "set_tempo",
                            "target": {"measure": 1},
                            "after": {"bpm": 72},
                            "confidence": 0.95,
                            "evidence": "Missing reference_sha256.",
                        }
                    ],
                },
            )
            rep_unbound, _ = apply_patch_to_job(ws, unbound_patch, reference_path=reading_v2)
            self.assertEqual(rep_unbound.status, "rejected")
            self.assertTrue(any("缺少 bindings.reference_sha256" in e for e in rep_unbound.errors))

            # Patch bound to reading_v2 succeeds cleanly
            fresh_patch = d / "fresh.json"
            write_json_atomic(
                fresh_patch,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {
                        "base_musicxml_sha256": base_sha,
                        "reference_sha256": sha_v2,
                    },
                    "operations": [
                        {
                            "id": "m1-t3",
                            "op": "set_tempo",
                            "target": {"measure": 1},
                            "after": {"bpm": 72},
                            "confidence": 0.95,
                            "evidence": "Bound to reading-0002.",
                        }
                    ],
                },
            )
            rep_ok, _ = apply_patch_to_job(ws, fresh_patch, reference_path=reading_v2)
            self.assertEqual(rep_ok.status, "applied", rep_ok.errors)


if __name__ == "__main__":
    unittest.main()
