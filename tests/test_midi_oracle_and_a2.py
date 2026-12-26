"""Tests for MIDI Oracle v1/v2, seconds-to-measure reverse lookup, and A2 alignment coverage."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from score2audio.verify.midi_oracle import (
    map_seconds_to_measures,
    read_midi,
    source_expression_issues,
    summarize_midi,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _vlq(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    return bytes(reversed(out))


def _build_smf(tpq: int = 480, bpm: int = 120) -> bytes:
    """Build a synthetic 2-bar 4/4 MIDI with two notes, tempo, and sustain pedal."""
    mpq = int(round(60_000_000 / bpm))
    trk = bytearray()
    # Set tempo at tick 0
    trk += _vlq(0) + bytes([0xFF, 0x51, 0x03]) + mpq.to_bytes(3, "big")
    # Pedal down at beat 1 (tick 480)
    # Note 1: C4 (60) at beat 0 -> release at beat 1 (tick 479)
    trk += _vlq(0) + bytes([0x90, 60, 80])
    trk += _vlq(479) + bytes([0x80, 60, 0])
    trk += _vlq(1) + bytes([0xB0, 64, 127])
    # Note 2: E4 (64) at beat 4 (measure 2, tick 1920) -> release at beat 5 (tick 2399)
    trk += _vlq(1440) + bytes([0x90, 64, 95])
    trk += _vlq(479) + bytes([0x80, 64, 0])
    # Pedal up at beat 5 (tick 2400)
    trk += _vlq(1) + bytes([0xB0, 64, 0])
    # End of track
    trk += _vlq(0) + bytes([0xFF, 0x2F, 0x00])

    hdr = (
        b"MThd"
        + (6).to_bytes(4, "big")
        + (0).to_bytes(2, "big")
        + (1).to_bytes(2, "big")
        + tpq.to_bytes(2, "big")
    )
    return hdr + b"MTrk" + len(trk).to_bytes(4, "big") + bytes(trk)


class TestMidiOracleAndA2(unittest.TestCase):
    def test_midi_oracle_v2_passes_and_blocks_faults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mid = Path(td) / "test.mid"
            mid.write_bytes(_build_smf(tpq=480, bpm=120))
            parsed = read_midi(mid)

            oracle = {
                "schema": "score2audio-playback-oracle-v2",
                "noteOns": [[0, 60], [4, 64]],
                "releaseWindows": [["99/100", 1, 60, 0], ["499/100", 5, 64, 0]],
                "pedalTransitions": [[1, 1, 0], [5, 0, 0]],
                "pedalToleranceQuarter": "1/100",
                "requireTempo": [[0, 120]],
                "velocityGap": [[[0, 60], [4, 64], 10]],
                "velocityStable": [],
                "forbidUnprintedDynamics": True,
            }
            res = summarize_midi(parsed, oracle)
            self.assertEqual(res["failures"], [])

            # Wrong pitch fails
            bad_oracle = dict(oracle, noteOns=[[0, 61], [4, 64]])
            bad_res = summarize_midi(parsed, bad_oracle)
            self.assertEqual([f["kind"] for f in bad_res["failures"]], ["pitch/onset"])

            # Map seconds back to measures (at 120 BPM, 1 beat = 0.5s, bar 1 = 0..2s, bar 2 = 2..4s)
            score = FIXTURES / "playback-review" / "example-expression" / "clean.musicxml"
            self.assertEqual(map_seconds_to_measures(score, parsed, [(2.1, 2.5)]), [2])
            self.assertEqual(map_seconds_to_measures(score, parsed, [(0.1, 0.4), (2.2, 2.8)]), [1, 2])

    def test_source_expression_issues_blocks_override_only(self) -> None:
        expr_dir = FIXTURES / "playback-review" / "example-expression"
        opt = {"forbidUnprintedDynamics": True}
        self.assertEqual(source_expression_issues(expr_dir / "clean.musicxml", opt), [])
        issues = source_expression_issues(expr_dir / "override-only.musicxml", opt)
        self.assertEqual([i["kind"] for i in issues], ["expression.unprinted_dynamic"])

    def test_a2_alignment_coverage_controls_when_numpy_available(self) -> None:
        try:
            import numpy as np  # type: ignore[import-not-found]
            import scipy  # noqa: F401
        except ImportError:
            self.skipTest("numpy/scipy optional audio-review extra not installed")

        from score2audio.verify.audio_compare import compute_coverage, summarize_alignment

        def feat(bins: list[int]) -> dict:
            pitch = np.eye(85)[bins]
            chroma = np.eye(12)[np.asarray(bins) % 12]
            n = len(bins)
            return {
                "pitch": pitch,
                "chroma": chroma,
                "db": np.zeros(n),
                "flux": np.zeros(n),
                "start": 0.0,
                "end": (n - 1) * 0.1,
                "duration": n * 0.1,
                "n": n,
            }

        a = feat([12] * 100)
        b = feat([24] * 100)
        xy = np.column_stack((np.arange(100), np.arange(100)))
        z = summarize_alignment(a, b, xy)
        self.assertEqual(z["aligned_chroma_similarity"], 1)
        self.assertEqual(z["aligned_pitch_energy_similarity"], 0)
        self.assertIsNone(z["whole_track_similarity"])
        self.assertTrue(z["alignment_review_required"])

        extra = feat([12] * 50 + [17] * 20 + [12] * 50)
        path = np.array([(k, k) for k in range(50)] + [(49, k) for k in range(50, 70)] + [(k, k + 20) for k in range(50, 100)])
        c = compute_coverage(a, extra, path)
        self.assertEqual(c["reference"]["supported_active_fraction"], 1)
        self.assertEqual(c["candidate"]["supported_active_fraction"], 0.8333)


if __name__ == "__main__":
    unittest.main()
