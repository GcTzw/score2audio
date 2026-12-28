from fractions import Fraction
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from score2audio.audit.rules import inspect_measure_underfills
from score2audio.audit.semantics import summarize_semantics
from score2audio.audit.source_marks import system_marks
from score2audio.audit.vector_ref import staff_candidates
from score2audio.verify.midi_oracle import summarize_midi


def test_short_bar_uses_furthest_end_and_respects_free_meter():
    meter = "<time><beats>4</beats><beat-type>4</beat-type></time>"
    short = "<note><rest/><duration>7</duration></note>"
    skip = "<forward><duration>1</duration></forward>"
    xml = f"""<score-partwise><part>
    <measure><attributes><divisions>2</divisions>{meter}</attributes>{short}</measure>
    <measure number="118">{short}</measure>
    <measure>{short}{skip}</measure>
    <measure>{short}<backup><duration>7</duration></backup>
    <note><rest/><duration>8</duration><voice>2</voice></note></measure>
    <measure implicit="yes">{short}</measure>
    <measure><attributes><time><senza-misura/></time></attributes>{short}</measure>
    <measure><attributes>{meter}</attributes>{short}</measure>
    </part></score-partwise>"""
    issue, = inspect_measure_underfills(ET.fromstring(xml), "")
    assert issue.measure == "118" and issue.severity == "warning"
    assert "1/2" in issue.detail


def test_shift_keeps_raw_deltas_and_distinguishes_boundary():
    gold = {"schema": "score2audio-playback-oracle-v1",
            "measureSpans": [{"measure": i + 1, "start": 4*i, "end": 4*i+4} for i in range(4)],
            "noteOns": [[4+i, 60+i] for i in range(8)]}
    actual = dict(notes=[(7+2*i, 60+i, 80, 0) for i in range(8)], ticksPerQuarter=2,
                  ticks=24, tempos=[], pedals=[])
    result = summarize_midi(actual, gold)
    shift = result["onset_shift"]
    assert shift["actual_start_measure"] == 1 and shift["expected_start_measure"] == 2
    assert shift["offset_quarters"] == "-1/2" and shift["matching_onsets"] == 8
    assert len(result["failures"][0]["missing"]) == 8
    actual["notes"] = actual["notes"][:4]
    assert "onset_shift" not in summarize_midi(actual, gold)


def test_semantic_review_partial_tie_and_short_note():
    root = ET.fromstring("""<score-partwise><part><measure>
    <attributes><divisions>8</divisions></attributes>
    <note><pitch><step>C</step><octave>4</octave></pitch><duration>8</duration><tie type="start"/></note>
    <note><chord/><pitch><step>E</step><octave>4</octave></pitch><duration>1</duration></note>
    </measure></part></score-partwise>""")
    summary = summarize_semantics(root, "", score_sha256="0"*64)
    assert [row["kind"] for row in summary.note_review] == ["short_note", "partial_chord_tie"]
    assert Fraction(summary.note_review[0]["duration"]) == Fraction(1, 8)


def test_long_line_and_pedal_hooks_are_separate_from_staves_and_lyrics():
    lines = [dict(top=y+i*5, x0=0, x1=100) for y in (10, 60) for i in range(5)]
    assert staff_candidates(lines + [dict(top=93, x0=0, x1=100)]) == lines
    assert not staff_candidates(lines[:-1])
    curves = [dict(x0=x, x1=x+40, width=40, height=6, top=95,
                   pts=[(x, 95), (x+2, 101), (x+38, 101), (x+40, 95)]) for x in (10, 50)]
    page = SimpleNamespace(page_number=1, curves=curves,
                           chars=[dict(text=t, x0=15, top=45) for t in ("p", "\ue52c")])
    marks = list(system_marks(page, [0, 50, 100], 10, 80, 1))
    assert [(m["measure"], m["value"]) for m in marks] == [
        (1, "mp"), (1, "start"), (2, "change"), (2, "stop")]
