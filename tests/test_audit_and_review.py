"""Regression tests for deterministic audit rules, rhythm tuplet inspection, dual-engine compare, and semantics."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import random
import tempfile
import unittest
from xml.etree import ElementTree as ET

from score2audio.audit.compare import compare_scores
from score2audio.audit.rules import inspect_quality, inspect_rhythm, inspect_unprinted_dynamics
from score2audio.audit.semantics import summarize_semantics
from score2audio.xml_score import read_score_file

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestAuditAndReview(unittest.TestCase):
    def test_legacy_37_review_contracts_including_32_hidden_cases(self) -> None:
        pdf = FIXTURES / "engine-samples" / "Practice-two-pages.pdf"
        digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
        task_base = ET.parse(FIXTURES / "engine-samples" / "Practice-two-pages.musicxml")
        base_m = task_base.getroot().find("part/measure")
        assert base_m is not None
        rng = random.Random(31027)

        def make(counts: list[int], tempi: dict[int, int]) -> ET.Element:
            root = copy.deepcopy(task_base.getroot())
            part = root.find("part")
            assert part is not None
            for old in list(part):
                part.remove(old)
            for i, count in enumerate(counts, 1):
                m = ET.SubElement(part, "measure", number=str(i))
                if i == 1:
                    attr = base_m.find("attributes")
                    assert attr is not None
                    m.append(copy.deepcopy(attr))
                if i in tempi:
                    ET.SubElement(ET.SubElement(m, "direction"), "sound", tempo=str(tempi[i]))
                base_note = base_m.find("note")
                assert base_note is not None
                for k in range(count):
                    n = copy.deepcopy(base_note)
                    if k:
                        n.insert(0, ET.Element("chord"))
                    m.append(n)
            return root

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)

            def run_case(
                counts: list[int],
                actual: list[int],
                tempos: dict[int, int],
                written: dict[int, int],
                *,
                compare_el: ET.Element | None = None,
                bad_digest: bool = False,
            ) -> set[tuple[str, str]]:
                ref = d / "ref.json"
                ref.write_text(
                    json.dumps(
                        {
                            "schema": "score2audio-review-v2",
                            "sourceSha256": "0" * 64 if bad_digest else digest,
                            "pages": [counts],
                            "tempoCandidates": [{"ordinal": k, "quarterBpm": v} for k, v in tempos.items()],
                        }
                    ),
                    encoding="utf-8",
                )
                root = make(actual, written)
                q = inspect_quality(root, "", reference_path=ref, source_pdf=pdf)
                issues = list(q.issues)
                if compare_el is not None:
                    issues.extend(compare_scores(root, "", compare_el, ""))
                return {(i.code, i.measure) for i in issues}

            workloads = []
            answers = {}
            for ix in range(32):
                counts = [rng.randrange(4, 9) for _ in range(rng.randrange(9, 20))]
                k = rng.randrange(1, len(counts))
                typ = ("clean", "extra", "merge", "tempo")[ix // 8]
                tempos = {k: 95}
                written = dict(tempos)
                actual = counts[:]
                expected: set[tuple[str, str]] = set()
                if typ == "extra":
                    actual[k - 1] += 1
                    expected.add(("NOTE_HEAD_COUNT", str(k)))
                if typ == "merge":
                    actual[k - 1 : k + 1] = [sum(actual[k - 1 : k + 1])]
                    expected.update([("TOTAL_MEASURE_COUNT", "-"), ("MERGED_MEASURE_CANDIDATE", str(k))])
                if typ == "tempo":
                    written = {}
                    expected.add(("TEMPO_MARK_REVIEW", str(k)))
                workloads.append((ix, counts, actual, tempos, written))
                answers[ix] = expected

            rng.shuffle(workloads)
            for ix, counts, actual, tempos, written in workloads:
                got = run_case(counts, actual, tempos, written)
                self.assertEqual(got, answers[ix], f"case {ix} mismatch")

            # Edge cases
            self.assertEqual(run_case([7, 0, 7], [7, 7], {}, {}), {("TOTAL_MEASURE_COUNT", "-")})
            self.assertEqual(run_case([6, 6], [6, 6], {1: 95}, {2: 95}), {("TEMPO_MARK_REVIEW", "1")})
            self.assertEqual(run_case([6], [6], {}, {}, bad_digest=True), {("INVALID_REFERENCE", "-")})

            other = make([4, 5], {})
            note_el = other.find("part/measure/note")
            assert note_el is not None
            staff = note_el.find("staff")
            if staff is None:
                staff = ET.SubElement(note_el, "staff")
            staff.text = "2"
            self.assertEqual(
                run_case([4, 5], [4, 5], {}, {}, compare_el=other),
                {("ENGINE_NOTE_DISAGREEMENT", "1")},
            )
            self.assertEqual(
                run_case([4, 5], [4, 5], {}, {}, compare_el=make([4], {})),
                {("ENGINE_BAR_COUNT", "-")},
            )

    def test_tuplet_rhythm_advisories(self) -> None:
        tuplet_dir = FIXTURES / "engine-samples" / "tuplet"
        bad_root, bad_ns, _ = read_score_file(tuplet_dir / "bad-equal-total.musicxml")
        needs, advs = inspect_rhythm(bad_root, bad_ns)
        self.assertTrue(needs)
        self.assertEqual([a.code for a in advs], ["TUPLET_SCOPE_REVIEW", "TUPLET_SCOPE_REVIEW"])

        for good_name in ("good-triplets.musicxml", "good-mixed-triplets.musicxml"):
            g_root, g_ns, _ = read_score_file(tuplet_dir / good_name)
            g_needs, g_advs = inspect_rhythm(g_root, g_ns)
            self.assertTrue(g_needs)
            self.assertEqual(g_advs, [], f"{good_name} should have no rhythm advisories")

    def test_semantics_detects_dynamic_like_lyrics_and_unprinted_overrides(self) -> None:
        expr_dir = FIXTURES / "playback-review" / "example-expression"
        lyr_root, lyr_ns, _ = read_score_file(expr_dir / "lyric-only.musicxml")
        sem = summarize_semantics(lyr_root, lyr_ns, score_sha256="abc")
        self.assertTrue(any(d["text"].lower() == "ff" for d in sem.dynamic_like_lyrics))

        ov_root, ov_ns, _ = read_score_file(expr_dir / "override-only.musicxml")
        self.assertTrue(len(inspect_unprinted_dynamics(ov_root, ov_ns)) >= 1)

        cl_root, cl_ns, _ = read_score_file(expr_dir / "clean.musicxml")
        self.assertEqual(inspect_unprinted_dynamics(cl_root, cl_ns), [])


if __name__ == "__main__":
    unittest.main()
