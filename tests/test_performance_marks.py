from xml.etree import ElementTree as ET

import pytest

from score2audio.adapters.musescore import parse_musescore_error_text
from score2audio.audit.semantics import summarize_semantics
from score2audio.audit.vector_ref import _tempo_marks
from score2audio.models import PatchOperation
from score2audio.patch.engine import _apply_single_op
from score2audio.verify.midi_oracle import summarize_midi
from score2audio.verify.oracle_builder import Reading, build_timeline
from score2audio.verify.score_diff import diff_scores


def test_explicit_roll_preserves_strict_comparison_and_repeats():
    reading = Reading(pdf_sha256="a"*64, playback_order=[1, 1], measures=[dict(
        measure=1, time_signature="4/4", source_crop="x", crop_sha256="b"*64,
        events=[dict(staff="1", voice="1", onset="0", duration="4", pitch=p, confidence=1)
                for p in ("C4", "E4", "G4")],
        arpeggios=[dict(onset="0", pitches=[60, 64, 67], direction="up", max_spread="1/4")])])
    oracle = build_timeline(reading)
    notes = [(t+i*12, p, 80, 0) for t in (0, 400) for i, p in enumerate([60, 64, 67])]
    midi = dict(ticksPerQuarter=100, ticks=800, pedals=[], tempos=[], notes=notes)
    assert not summarize_midi(midi, oracle)["failures"]
    assert summarize_midi(midi, dict(oracle, arpeggios=[]))["failures"]
    for bad in (notes[:-1], notes + notes[:1], notes[:-1]+[(426, 67, 80, 0)],
                notes[:-1]+[(405, 67, 80, 0)], notes[:-1]+[(424, 68, 80, 0)]):
        assert summarize_midi(dict(midi, notes=bad), oracle)["failures"]
    reading.measures[0].arpeggios[0].pitches = [60, 60]
    with pytest.raises(ValueError):
        build_timeline(reading)


def test_voice_ties_and_anchored_octave_across_systems(tmp_path):
    root = ET.fromstring("""<score-partwise><part id="P1"><measure number="1">
    <note><rest/><duration>4</duration></note></measure><measure number="2">
    <print new-system="yes"/><note><rest/><duration>4</duration></note>
    </measure></part></score-partwise>""")

    def apply(name, measure, before, after):
        op = PatchOperation(id="test", op=name, target=dict(measure=measure),
                            before=before, after=after, evidence="test", confidence=1)
        _apply_single_op(root, "", op)

    apply("replace_measure_voice", 1, dict(note_count=1), dict(events=[
        dict(dur="1", rest=True), dict(dur="3", pitches=["C4", "E4"], pitch_ties={"E4": "start"})]))
    assert len(root.findall(".//tie")) == len(root.findall(".//tied")) == 1
    assert root.find(".//note[tie]/pitch/step").text == "E"
    apply("replace_octave_boundaries", 1, dict(shifts=[]), dict(boundaries=[["1", "down"]]))
    apply("replace_octave_boundaries", 2, dict(shifts=[]), dict(boundaries=[["4", "stop"]]))
    apply("replace_measure_voice", 1, dict(note_count=3), dict(events=[
        dict(dur="1", rest=True), dict(dur="3", pitches=["C4", "E4"], pitch_ties={"E4": "start"})]))
    assert root.find(".//offset") is None
    assert root.findall(".//measure")[0][1].tag == "direction"
    before, after = tmp_path / "a.musicxml", tmp_path / "b.musicxml"
    ET.ElementTree(root).write(before)
    apply("restore_printed_notation", 1, dict(note_count=2), dict(mark="arpeggiate"))
    ET.ElementTree(root).write(after)
    assert diff_scores(before, after)["changed_measures"] == [1]
    with pytest.raises(ValueError):
        apply("restore_printed_notation", 1, dict(note_count=2), dict(mark="arpeggiate"))


def test_wedges_tempo_and_spanner():
    root = ET.fromstring("""<score-partwise><part><measure><direction><direction-type>
    <wedge type="crescendo"/></direction-type></direction></measure><measure>
    <direction><direction-type><wedge type="stop"/><wedge type="diminuendo"/>
    </direction-type></direction></measure></part></score-partwise>""")
    report = summarize_semantics(root, "", score_sha256="c"*64)
    assert report.wedges[0]["end_measure"] == 2
    assert report.wedges[0]["end_onset"] == "0"
    oracle = dict(schema="score2audio-playback-oracle-v1", noteOns=[[0, 60], [4, 64]],
                  velocityGap=[[[0, 60], [4, 64], 12]])
    midi = dict(ticksPerQuarter=10, ticks=80, tempos=[], pedals=[],
                notes=[(0, 60, 60, 0), (40, 64, 80, 0)])
    assert not summarize_midi(midi, oracle)["failures"]
    midi["notes"][1] = (40, 64, 60, 0)
    assert summarize_midi(midi, oracle)["failures"][0]["kind"] == "expression.velocity"
    assert [w["issue"] for w in report.wedge_issues] == ["missing_stop"]
    direction = root.findall(".//direction-type")[-1]
    ET.SubElement(direction, "wedge", type="stop")
    report = summarize_semantics(root, "", score_sha256="d"*64)
    assert [w["issue"] for w in report.wedge_issues] == ["nonpositive_span"]
    assert "Spanner::setTick2" in parse_musescore_error_text("Spanner::setTick2 | ASSERT FAILED: f >= m_tick")
    page = type("Page", (), {"chars": [dict(text=c, x0=i*6, x1=i*6+5, top=10)
                                      for i, c in enumerate("\ueca5\t=\t96")]})
    assert _tempo_marks(page, [50], [[0, 100]], [0]) == [{"ordinal": 1, "quarterBpm": 96}]


def test_double_stem_and_split_voices_preserve_the_other_voice():
    root = ET.fromstring("""<score-partwise><part id="P1"><measure number="1">
    <note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration>
    <voice>1</voice><stem>double</stem></note></measure></part></score-partwise>""")

    def replace(voice, count, events):
        op = PatchOperation(id="split", op="replace_measure_voice", target=dict(measure=1, voice=voice),
                            before=dict(note_count=count), after=dict(events=events),
                            evidence="test", confidence=1)
        _apply_single_op(root, "", op)

    replace("1", 1, [dict(dur="4", pitch="C4", stem="up")])
    replace("2", 0, [dict(dur="2", pitch="C4", stem="down"), dict(dur="2", rest=True)])
    assert [s.text for s in root.findall(".//stem")] == ["up", "down"]
    assert root.findtext(".//backup/duration") == "4"
    replace("2", 2, [])
    replace("1", 1, [dict(dur="4", pitch="C4", stem="double")])
    assert len(root.findall(".//note")) == 1
    assert root.findtext(".//stem") == "double"
    assert root.find(".//backup") is None
