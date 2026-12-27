"""End-to-end checks with the independently specified two-bar test MIDI."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from score2audio.cli import cli
from score2audio.verify import oracle_builder as builder
from score2audio.workspace import write_json_atomic
from tests.test_midi_oracle_and_a2 import _build_smf


def run(*args, code=0):
    result = CliRunner().invoke(cli, ["oracle", *map(str, args), "--json"])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.output) if code != 2 else result.output


@pytest.fixture
def pack(tmp_path):
    pdf = tmp_path / "score.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    root = tmp_path / "獨立讀譜"

    def crop(source, box, dest):
        dest.write_bytes(b"crop")
        return dest

    with patch.object(builder, "_extract_source_boxes", return_value=[1, 2]), \
            patch.object(builder, "_render_source_crop", side_effect=crop):
        run("prepare", pdf, "--out", root)
        run("prepare", pdf, "--out", root, code=2)
    draft = json.loads((root / "reading.json").read_text(encoding="utf-8"))
    draft.update(author="tester", source="human", release_early="1/100",
                 pedalTransitions=[[1, 1, 0], [5, 0, 0]], requireTempo=[[0, 120]])
    for row, pitch in zip(draft["measures"], ["C4", "E4"]):
        row.update(time_signature="4/4", key_fifths=0, review_status="independent", events=[
            dict(staff="1", voice="1", pitch=pitch, onset="0", duration="1", confidence=1),
            dict(staff="1", voice="1", rest=True, onset="1", duration="3", confidence=1),
        ])
    midi = tmp_path / "test.mid"
    midi.write_bytes(_build_smf())
    return root, draft, midi


def snapshot(root, draft):
    return run("import", root, write_json_atomic(root / "work.json", draft))


def test_complete_oracle(pack):
    root, draft, midi = pack
    assert snapshot(root, draft)["revision"] == 1
    assert run("audit", root)["status"] == "ready"
    for version in ("v1", "v2"):
        run("compile", root, "--format", version)
        compiled = json.loads((root / "oracle.json").read_text(encoding="utf-8"))
        assert compiled["noteOns"] == [["0", 60], ["4", 64]]
        assert compiled["provenance"]["pdf_sha256"] == draft["pdf_sha256"]
        assert run("compare", root, midi, "--format", version)["status"] == "verified_oracle"
    draft["measures"][1]["events"][0]["pitch"] = "F4"
    assert snapshot(root, draft)["revision"] == 2
    report = run("compare", root, midi, "--panel", code=4)
    assert [(x["measure"], x["kind"]) for x in report["differences"]] == [(2, "missing"), (2, "extra")]
    assert "data:image/png;base64," in Path(report["panel"]).read_text(encoding="utf-8")


def test_partial_and_tampering(pack):
    root, draft, midi = pack
    draft["measures"][0].update(events=[], review_status="pending")
    snapshot(root, draft)
    assert run("audit", root, code=4)["pending"] == [1]
    run("compile", root, code=2)
    assert not (root / "oracle.json").exists()
    assert run("compare", root, midi, "--measure", 2)["status"] == "partial_match"
    run("compare", root, midi, "--measure", 2, "--format", "v2", code=2)
    (root / "reading-0001.json").write_text("{}")
    run("audit", root, code=2)
    (root / "crops/m0002-source.png").write_bytes(b"changed")
    run("import", root, root / "work.json", code=2)


def test_render_binds_oracle_to_source(pack, tmp_path):
    from score2audio.errors import Score2AudioError
    from score2audio.pipeline import ingest_job, render_and_verify_job
    from tests.helpers import make_fake_engines, make_fake_ffmpeg

    root, draft, _ = pack
    score = tmp_path / "two.musicxml"
    measure = """<measure number="{}"><attributes><divisions>1</divisions>
    <time><beats>4</beats><beat-type>4</beat-type></time></attributes>
    <note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration>
    <voice>1</voice><type>whole</type></note></measure>"""
    score.write_text('<score-partwise><part id="P1">' + measure.format(1) + measure.format(2)
                     + '</part></score-partwise>', encoding="utf-8")
    draft["requireTempo"] = []
    for row in draft["measures"]:
        row.update(review_status="human_confirmed", reviewer="reader",
                   events=[dict(row["events"][0], pitch="C4", duration="4")])
    snapshot(root, draft)
    run("compile", root)
    job, _ = ingest_job(score, tmp_path / "job", source_pdf=tmp_path / "score.pdf", auto_vector_ref=False)
    _, synth = make_fake_engines(tmp_path)
    opts = dict(oracle_path=root / "oracle.json", musescore_exe=synth, ffmpeg_exe=make_fake_ffmpeg(tmp_path))
    report, _ = render_and_verify_job(job, **opts)
    assert report.status == "verified_oracle"
    assert report.evidence_level == "human_verified"
    other, _ = ingest_job(score, tmp_path / "unbound")
    with pytest.raises(Score2AudioError, match="PDF"):
        render_and_verify_job(other, **opts)


def test_pickup_ties_chords_and_repeats(pack):
    root, draft, _ = pack
    first, second = draft["measures"]
    note = first["events"][0]
    first.update(length="1/2", events=[dict(note, duration="1/2", tie="start"),
                                      dict(note, duration="1/2", pitch="Eb4")])
    second["events"][0].update(pitch="C4", tie="stop")
    draft["playback_order"] = [1, 2, 1, 2]
    draft["pedalTransitions"] = []
    snapshot(root, draft)
    expected = builder.compile_reading(root, "v2")
    assert expected["noteOns"] == [["0", 60], ["0", 63], ["9/2", 60], ["9/2", 63]]
    assert ["149/100", "3/2", 60, 0] in expected["releaseWindows"]
    second["events"][0].update(pitch="D4")
    snapshot(root, draft)
    assert run("audit", root, code=4)["errors"]


@pytest.mark.parametrize("change", [
    {"onset": "1/2"}, {"duration": "5"}, {"confidence": .7}, {"pitch": "Z4"},
    {"tie": "start"}, {"rest": True},
])
def test_invalid_reading_is_blocked(pack, change):
    root, draft, _ = pack
    draft["measures"][0]["events"][0].update(change)
    snapshot(root, draft)
    assert run("audit", root, code=4)["errors"]
    run("compile", root, code=2)
