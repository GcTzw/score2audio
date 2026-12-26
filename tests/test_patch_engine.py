"""Guardrail and functional tests for score2audio-patch-v1 and legacy tempo-patch-v1."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

from score2audio.audit.rules import inspect_quality
from score2audio.patch.engine import apply_patch_bytes
from score2audio.workspace import sha256_bytes, sha256_file
from score2audio.xml_score import extract_measure_events, read_score_bytes

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestPatchEngine(unittest.TestCase):
    def test_legacy_14_tempo_patch_guardrails(self) -> None:
        ex = FIXTURES / "review-panel" / "example"
        token = json.loads((ex / "example-patch.json").read_text(encoding="utf-8"))
        score_path = ex / "recognized.musicxml"
        pdf_path = ex / "Demo-Source.pdf"
        ref_path = ex / "reference.json"
        score_bytes = score_path.read_bytes()

        # Valid patch succeeds
        out_bytes, rep = apply_patch_bytes(
            score_bytes,
            token,
            pdf_path=pdf_path,
            reference_path=ref_path,
        )
        self.assertEqual(rep.status, "applied")
        self.assertIsNotNone(out_bytes)

        # 10 invalid mutations must all be rejected
        mutations = [
            lambda p: p.update(schema="made-up"),
            lambda p: p.update(musicxmlSha256="0" * 64),
            lambda p: p.update(pdfSha256="0" * 64),
            lambda p: p.update(referenceSha256="0" * 64),
            lambda p: p["operations"][0].update(quarterBpm=73),
            lambda p: p["operations"][0].update(offsetNumerator=1, offsetDenominator=2),
            lambda p: p["operations"][0].update(offsetDenominator=0),
            lambda p: p["operations"].append(dict(p["operations"][0])),
            lambda p: p["operations"][0].update(deleteNote=3),
            lambda p: p["operations"][0].update(ordinal=True),
        ]
        for idx, mut in enumerate(mutations):
            bad = deepcopy(token)
            mut(bad)
            res_bytes, res_rep = apply_patch_bytes(
                score_bytes,
                bad,
                pdf_path=pdf_path,
                reference_path=ref_path,
            )
            self.assertEqual(res_rep.status, "rejected", f"mutation {idx} should reject")
            self.assertIsNone(res_bytes)

        # Reject overriding existing tempo
        xml = ET.fromstring(score_bytes)
        ET.SubElement(xml.find("part/measure"), "sound", tempo="55")  # type: ignore[arg-type]
        existing_bytes = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
        bad_existing = deepcopy(token)
        bad_existing["musicxmlSha256"] = sha256_bytes(existing_bytes)
        res_bytes, res_rep = apply_patch_bytes(
            existing_bytes,
            bad_existing,
            pdf_path=pdf_path,
            reference_path=ref_path,
        )
        self.assertEqual(res_rep.status, "rejected")
        self.assertIsNone(res_bytes)

    def test_v1_pitch_tempo_dynamic_pedal_octave_and_duration_conservation(self) -> None:
        score_path = FIXTURES / "playback-review" / "example-expression" / "clean.musicxml"
        score_bytes = score_path.read_bytes()
        base_sha = sha256_bytes(score_bytes)

        root, ns, _ = read_score_bytes(score_bytes)
        events_m1, _ = extract_measure_events(root.find(ns + "part/" + ns + "measure"), ns, 4)  # type: ignore[arg-type]
        first = events_m1[0]
        assert first.step is not None and first.octave is not None

        # Valid multi-operation AI patch
        patch = {
            "schema_version": "score2audio-patch-v1",
            "author": {"kind": "ai", "model": "gemini-pro", "pass_name": "symbol_visual_review"},
            "bindings": {"base_musicxml_sha256": base_sha},
            "operations": [
                {
                    "id": "op-pitch",
                    "op": "set_note_pitch",
                    "target": {
                        "measure": 1,
                        "staff": first.staff,
                        "voice": first.voice,
                        "onset_quarter": str(first.onset),
                        "note_index": 0,
                    },
                    "before": {"step": first.step, "alter": first.alter, "octave": first.octave},
                    "after": {"step": first.step, "alter": 1, "octave": first.octave},
                    "confidence": 0.95,
                    "evidence": "Source crop clearly shows a sharp accidental.",
                },
                {
                    "id": "op-oct-start",
                    "op": "set_octave_shift",
                    "target": {"measure": 1, "staff": "1"},
                    "after": {"type": "down", "size": 8},
                    "confidence": 0.92,
                    "evidence": "8va starts at measure 1.",
                },
                {
                    "id": "op-oct-stop",
                    "op": "set_octave_shift",
                    "target": {"measure": 2, "staff": "1"},
                    "after": {"type": "stop", "size": 8},
                    "confidence": 0.92,
                    "evidence": "8va closes at measure 2.",
                },
                {
                    "id": "op-dyn",
                    "op": "set_dynamic",
                    "target": {"measure": 1, "staff": "1"},
                    "after": {"mark": "mf"},
                    "confidence": 0.90,
                    "evidence": "Printed mf dynamic.",
                },
                {
                    "id": "op-low-conf",
                    "op": "set_pedal",
                    "target": {"measure": 2, "staff": "2"},
                    "after": {"type": "start"},
                    "confidence": 0.60,
                    "evidence": "Blurry pedal mark; defer to human.",
                },
            ],
        }
        out_bytes, rep = apply_patch_bytes(score_bytes, patch, min_confidence=0.85)
        self.assertEqual(rep.status, "applied", rep.errors)
        self.assertEqual(rep.applied_operation_ids, ["op-pitch", "op-oct-start", "op-oct-stop", "op-dyn"])
        self.assertEqual(rep.deferred_operation_ids, ["op-low-conf"])
        assert out_bytes is not None

        # Verify modified note pitch and paired octave shifts
        new_root, new_ns, _ = read_score_bytes(out_bytes)
        new_ev, _ = extract_measure_events(new_root.find(new_ns + "part/" + new_ns + "measure"), new_ns, 4)  # type: ignore[arg-type]
        self.assertEqual(new_ev[0].alter, 1)
        self.assertEqual(inspect_quality(new_root, new_ns).issues, [])

    def test_v1_rejects_stale_before_duration_violation_and_unpaired_octave(self) -> None:
        score_path = FIXTURES / "playback-review" / "example-expression" / "clean.musicxml"
        score_bytes = score_path.read_bytes()
        base_sha = sha256_bytes(score_bytes)

        # 1. Stale `before` optimistic lock
        bad_before = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": base_sha},
            "operations": [
                {
                    "id": "op-1",
                    "op": "set_note_pitch",
                    "target": {"measure": 1, "staff": "1", "voice": "1", "onset_quarter": "0"},
                    "before": {"step": "A", "alter": 0, "octave": 7},
                    "after": {"step": "B", "alter": 0, "octave": 7},
                    "confidence": 0.99,
                    "evidence": "Wrong before snapshot.",
                }
            ],
        }
        _, rep = apply_patch_bytes(score_bytes, bad_before)
        self.assertEqual(rep.status, "rejected")

        # 2. Duration violation (turning a quarter note in 4/4 into a half note without adjusting rest -> 5/4)
        bad_dur = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": base_sha},
            "operations": [
                {
                    "id": "op-dur",
                    "op": "set_note_duration",
                    "target": {"measure": 1, "staff": "1", "voice": "1", "onset_quarter": "0"},
                    "after": {"duration_quarter": "2"},
                    "confidence": 0.95,
                    "evidence": "Invalid beat overflow.",
                }
            ],
        }
        _, rep = apply_patch_bytes(score_bytes, bad_dur, enforce_duration_conservation=True)
        self.assertEqual(rep.status, "rejected")
        self.assertTrue(any("總拍數" in e for e in rep.errors))

        # 3. Unpaired octave shift rejected
        bad_oct = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": base_sha},
            "operations": [
                {
                    "id": "op-oct",
                    "op": "set_octave_shift",
                    "target": {"measure": 1, "staff": "1"},
                    "after": {"type": "down", "size": 8},
                    "confidence": 0.95,
                    "evidence": "Missing stop.",
                }
            ],
        }
        _, rep = apply_patch_bytes(score_bytes, bad_oct)
        self.assertEqual(rep.status, "rejected")
        self.assertTrue(any("八度記號" in e for e in rep.errors))

        # 4. Hidden dynamic override rejected
        bad_dyn = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": base_sha},
            "operations": [
                {
                    "id": "op-dyn",
                    "op": "set_dynamic",
                    "target": {"measure": 1, "staff": "1"},
                    "after": {"mark": "ff", "print_object": "no"},
                    "confidence": 0.95,
                    "evidence": "Hidden dynamic attempt.",
                }
            ],
        }
        _, rep = apply_patch_bytes(score_bytes, bad_dyn)
        self.assertEqual(rep.status, "rejected")

        # 5. Require-human defers even high-confidence ops
        good_dyn = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": base_sha},
            "operations": [
                {
                    "id": "op-dyn",
                    "op": "set_dynamic",
                    "target": {"measure": 1, "staff": "1"},
                    "after": {"mark": "p"},
                    "confidence": 0.99,
                    "evidence": "Printed p.",
                }
            ],
        }
        out, rep = apply_patch_bytes(score_bytes, good_dyn, require_human=True)
        self.assertIsNone(out)
        self.assertEqual(rep.status, "deferred_to_human")
        self.assertEqual(rep.deferred_operation_ids, ["op-dyn"])


if __name__ == "__main__":
    unittest.main()
