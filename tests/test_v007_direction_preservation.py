"""Regression tests for v007 direction timeline preservation during replace_measure_voice
and MusicXML DTD-safe set_pedal stop placement before right barlines."""
from __future__ import annotations

from fractions import Fraction
import unittest

from score2audio.patch.engine import apply_patch_bytes
from score2audio.workspace import sha256_bytes
from score2audio.xml_score import extract_measure_events, read_score_bytes


def _cross_measure_pedal_score() -> bytes:
    """Two-measure 6/8 score (divisions=8, expected=3 quarters) with cross-measure pedal
    starting at measure 1 beat 0 and stopping at measure 2 end before a right double barline,
    plus a mid-measure dynamic at beat 3/2 in measure 2."""
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="9">
      <attributes>
        <divisions>8</divisions>
        <key><fifths>-3</fifths></key>
        <time><beats>6</beats><beat-type>8</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <direction placement="below">
        <direction-type><pedal type="start" line="yes"/></direction-type>
        <staff>2</staff>
      </direction>
      <note><pitch><step>B</step><alter>-1</alter><octave>5</octave></pitch><duration>24</duration><tie type="start"/><voice>1</voice><type>half</type><dot/><staff>1</staff><notations><tied type="start"/></notations></note>
      <backup><duration>24</duration></backup>
      <note><pitch><step>E</step><alter>-1</alter><octave>3</octave></pitch><duration>24</duration><voice>5</voice><type>half</type><dot/><staff>2</staff></note>
    </measure>
    <measure number="10">
      <note><pitch><step>B</step><alter>-1</alter><octave>5</octave></pitch><duration>12</duration><tie type="stop"/><voice>1</voice><type>quarter</type><dot/><staff>1</staff><notations><tied type="stop"/></notations></note>
      <direction placement="below">
        <direction-type><dynamics><mf/></dynamics></direction-type>
        <staff>1</staff>
      </direction>
      <note><pitch><step>B</step><alter>-1</alter><octave>5</octave></pitch><duration>8</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>A</step><alter>-1</alter><octave>3</octave></pitch><duration>4</duration><voice>1</voice><type>eighth</type><staff>1</staff></note>
      <backup><duration>24</duration></backup>
      <note><pitch><step>E</step><alter>-1</alter><octave>3</octave></pitch><duration>12</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
      <note><pitch><step>F</step><octave>3</octave></pitch><duration>12</duration><voice>5</voice><type>quarter</type><dot/><staff>2</staff></note>
      <direction placement="below">
        <direction-type><pedal type="stop" line="yes"/></direction-type>
        <staff>2</staff>
      </direction>
      <barline location="right"><bar-style>light-light</bar-style></barline>
    </measure>
  </part>
</score-partwise>
"""
    return xml.encode("utf-8")


class TestV007DirectionPreservation(unittest.TestCase):
    def test_replace_measure_voice_preserves_end_pedal_and_mid_bar_dynamic(self) -> None:
        score = _cross_measure_pedal_score()
        patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "m2v1-tie",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "1", "voice": "1"},
                    "before": {"note_count": 3},
                    "after": {
                        "events": [
                            {"onset": "0", "dur": "3/2", "pitches": ["Bb5"], "tie": "both"},
                            {"onset": "3/2", "dur": "1", "pitches": ["Bb5"], "tie": "stop"},
                            {"onset": "5/2", "dur": "1/2", "pitches": ["Ab3"]},
                        ]
                    },
                    "confidence": 0.96,
                    "evidence": "Add in-measure tie on Bb5 without shifting end-of-bar pedal stop.",
                }
            ],
        }
        new_bytes, rep = apply_patch_bytes(score, patch)
        self.assertEqual(rep.status, "applied", rep.errors)
        assert new_bytes is not None

        root, ns, _ = read_score_bytes(new_bytes)
        m2 = root.findall(f".//{ns}measure")[1]
        dir_times: dict = {}
        extract_measure_events(m2, ns, 8, ordinal=2, direction_times=dir_times)

        pedal_stops = [
            (d, t) for d, t in dir_times.items()
            if d.find(f"{ns}direction-type/{ns}pedal[@type='stop']") is not None
        ]
        self.assertEqual(len(pedal_stops), 1)
        pedal_el, pedal_t = pedal_stops[0]
        # Pedal stop must stay at measure end (3 quarters), NOT drift to beat 0
        self.assertEqual(pedal_t, Fraction(3))
        # Must stay before the right double barline
        children = list(m2)
        barline = m2.find(f"{ns}barline[@location='right']")
        self.assertIsNotNone(barline)
        self.assertLess(children.index(pedal_el), children.index(barline))

        # Mid-bar dynamic must remain at 3/2 quarters
        dyn_dirs = [
            t for d, t in dir_times.items()
            if d.find(f"{ns}direction-type/{ns}dynamics") is not None
        ]
        self.assertEqual(dyn_dirs, [Fraction(3, 2)])

    def test_replace_measure_voice_preserves_mid_bar_direction_via_offset_when_sustained(self) -> None:
        score = _cross_measure_pedal_score()
        # Replace both voices with a single 3-quarter sustained note so 3/2 is no longer a note onset
        patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "m2v1-hold",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "1", "voice": "1"},
                    "before": {"note_count": 3},
                    "after": {
                        "events": [
                            {"onset": "0", "dur": "3", "pitches": ["Bb5"], "tie": "stop"},
                        ]
                    },
                    "confidence": 0.95,
                    "evidence": "Sustain whole bar on staff 1.",
                },
                {
                    "id": "m2v5-hold",
                    "op": "replace_measure_voice",
                    "target": {"measure": 2, "staff": "2", "voice": "5"},
                    "before": {"note_count": 2},
                    "after": {
                        "events": [
                            {"onset": "0", "dur": "3", "pitches": ["Eb3"]},
                        ]
                    },
                    "confidence": 0.95,
                    "evidence": "Sustain whole bar on staff 2.",
                },
            ],
        }
        new_bytes, rep = apply_patch_bytes(score, patch)
        self.assertEqual(rep.status, "applied", rep.errors)
        assert new_bytes is not None

        root, ns, _ = read_score_bytes(new_bytes)
        m2 = root.findall(f".//{ns}measure")[1]
        dir_times: dict = {}
        extract_measure_events(m2, ns, 8, ordinal=2, direction_times=dir_times)

        # Mid-bar dynamic retains exact effective time 3/2 via <offset>12</offset>
        dyn_items = [
            (d, t) for d, t in dir_times.items()
            if d.find(f"{ns}direction-type/{ns}dynamics") is not None
        ]
        self.assertEqual(len(dyn_items), 1)
        self.assertEqual(dyn_items[0][1], Fraction(3, 2))
        self.assertEqual(dyn_items[0][0].findtext(f"{ns}offset"), "12")

        # End pedal stop stays at 3 quarters
        pedal_items = [
            t for d, t in dir_times.items()
            if d.find(f"{ns}direction-type/{ns}pedal[@type='stop']") is not None
        ]
        self.assertEqual(pedal_items, [Fraction(3)])

    def test_set_pedal_stop_inserts_before_right_barline(self) -> None:
        score = _cross_measure_pedal_score()
        patch = {
            "schema_version": "score2audio-patch-v1",
            "bindings": {"base_musicxml_sha256": sha256_bytes(score)},
            "operations": [
                {
                    "id": "p2-stop",
                    "op": "set_pedal",
                    "target": {"measure": 2, "staff": "2"},
                    "after": {"type": "stop"},
                    "confidence": 0.95,
                    "evidence": "Insert pedal stop before double barline.",
                }
            ],
        }
        new_bytes, rep = apply_patch_bytes(score, patch)
        self.assertEqual(rep.status, "applied", rep.errors)
        assert new_bytes is not None

        root, ns, _ = read_score_bytes(new_bytes)
        m2 = root.findall(f".//{ns}measure")[1]
        children = list(m2)
        barline = m2.find(f"{ns}barline[@location='right']")
        self.assertIsNotNone(barline)
        self.assertEqual(children[-1], barline)


if __name__ == "__main__":
    unittest.main()
