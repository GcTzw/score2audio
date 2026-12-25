"""Linux CLI contract tests. Fake executables test orchestration, not OMR or synthesis."""
import hashlib, json, os, pathlib, subprocess, sys, tempfile, xml.etree.ElementTree as ET, zipfile

runner = sys.argv[1:]
if not runner:
    raise SystemExit("usage: python3 tests/smoke.py dotnet src/bin/Release/net8.0/score2audio.dll")
runner = [str(pathlib.Path(a).resolve()) if pathlib.Path(a).exists() else a for a in runner]
fixture = pathlib.Path(__file__).resolve().parents[1] / "samples" / "Practice-Demo.musicxml"

with tempfile.TemporaryDirectory(prefix="score2audio ") as td:
    d = pathlib.Path(td)
    score = d / "測試 鋼琴.musicxml"
    score.write_bytes(fixture.read_bytes())
    pdf = d / "完整 樂曲.pdf"
    pdf.write_bytes(b"%PDF-1.4\nsynthetic input used only by fake OMR\n")
    omr = d / "fake omr"
    synth = d / "fake synth"
    omr.write_text("""#!/usr/bin/env python3
import os, pathlib, shutil, sys, time
assert sys.argv[-2] == '--'
out = pathlib.Path(sys.argv[sys.argv.index('-output')+1])
mode = os.environ.get('MODE')
if mode == 'timeout':
    time.sleep(10)
if mode == 'error':
    sys.exit(42)
shutil.copyfile(os.environ['TEST_SCORE'], out/'score.musicxml')
if mode == 'split':
    shutil.copyfile(os.environ['TEST_SCORE'], out/'second.musicxml')
""")
    synth.write_text("""#!/usr/bin/env python3
import os, pathlib, sys, wave
out = pathlib.Path(sys.argv[2])
assert sys.argv[1] == '-o' and pathlib.Path(sys.argv[3]).exists()
mode = os.environ.get('MODE')
if mode == 'bad-audio':
    out.write_bytes(b'not an audio file')
elif out.suffix == '.wav':
    with wave.open(str(out), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes((b'\x00\x00' if mode == 'silent' else b'\x01\x00')*800)
else:
    out.write_bytes(bytes([255, 251, 144, 100]) + bytes(400))
""".replace(chr(0), "\\x00").replace(chr(1), "\\x01"))
    omr.chmod(0o755)
    synth.chmod(0o755)
    count = 0
    def check(inp, expected=0, extra=(), mode="", expected_tempo=None):
        global count
        count += 1
        out = d / f"job-{count}"
        proc = subprocess.run([*runner, str(inp), "--out", str(out), "--audiveris", str(omr),
                               "--musescore", str(synth), *extra], env={**os.environ, "TEST_SCORE":str(score), "MODE":mode},
                              text=True, capture_output=True, timeout=20)
        assert proc.returncode == expected, (proc.args, proc.returncode, proc.stdout, proc.stderr)
        if out.exists():
            job, = out.iterdir()
            report = json.loads((job/"report.json").read_text())
            assert report["exitCode"] == expected
            assert report["reviewStatus"] == "unverified"
            if expected == 0:
                assert pathlib.Path(proc.stdout.strip()).is_file()
                assert (job/"recognized.musicxml").exists()
                if expected_tempo is not None:
                    assert ET.parse(job/"playback.musicxml").find(".//sound").attrib["tempo"] == str(expected_tempo)
            else:
                assert not list(job.glob("performance.*"))
            return job
    check(pdf, expected_tempo=88)
    check(score, extra=("--format", "wav", "--tempo", "72"), expected_tempo=72)
    marked = d/"marked.musicxml"
    marked.write_text(score.read_text().replace("</attributes>", "</attributes><direction><direction-type><words>Tempo</words></direction-type><sound tempo='119'/></direction>"))
    check(marked, extra=("--tempo", "72"), expected_tempo=119)
    mxl = d/"compressed.mxl"
    with zipfile.ZipFile(mxl,"w") as z:
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="demo.xml" media-type="application/vnd.recordare.musicxml+xml"/></rootfiles></container>')
        z.write(score,"demo.xml")
    check(mxl)
    check(pdf, 4, mode="split")
    check(pdf, 4, mode="error")
    check(pdf, 4, extra=("--timeout", "1"), mode="timeout")
    check(score, 5, mode="bad-audio")
    check(score, 5, extra=("--format", "wav"), mode="silent")
    check(d/"not-there.pdf", 2)
    bad = d/"bad.pdf"; bad.write_bytes(b"a")
    check(bad, 2)
    broken = d/"broken.musicxml"; broken.write_text("<notxml")
    check(broken, 4)
    missing = subprocess.run([*runner, str(score), "--musescore", str(d/"not-a-tool")], capture_output=True)
    assert missing.returncode == 3, missing
    ref = d/"counts.json"
    ref.write_text(json.dumps({"schema":"score2audio-noteheads-v1", "sourceSha256":hashlib.sha256(pdf.read_bytes()).hexdigest(), "pages":[[6,2]]}))
    good = check(pdf, extra=("--strict", "--reference-counts", str(ref), "--pdf-dpi", "400"))
    good_report = json.loads((good/"report.json").read_text())
    assert good_report["referenceCompared"] and good_report["qualityIssueCount"] == 0 and good_report["pdfDpi"] == 400
    ref.write_text(json.dumps({"schema":"score2audio-noteheads-v1", "sourceSha256":hashlib.sha256(pdf.read_bytes()).hexdigest(), "pages":[[6,3]]}))
    wrong = check(pdf, 4, extra=("--strict", "--reference-counts", str(ref)))
    assert (wrong/"recognized.musicxml").exists()
    assert json.loads((wrong/"report.json").read_text())["qualityIssues"][0]["Code"] == "NOTE_HEAD_COUNT"
    demo = check(pdf, extra=("--reference-counts", str(ref)))
    assert json.loads((demo/"report.json").read_text())["qualityIssueCount"] == 1
    ref.write_text('{"schema":"score2audio-noteheads-v1","sourceSha256":"wrong","pages":[[6,2]]}')
    wrong = check(pdf, 4, extra=("--strict", "--reference-counts", str(ref)))
    assert json.loads((wrong/"report.json").read_text())["qualityIssues"][0]["Code"] == "INVALID_REFERENCE"
    octaves = d/"ottava.musicxml"
    octaves.write_text(score.read_text().replace('<barline location="left">','<direction><direction-type><octave-shift type="down" size="8"/></direction-type><staff>1</staff></direction><barline location="left">'))
    interrupted = check(octaves, 4, extra=("--strict",))
    assert json.loads((interrupted/"report.json").read_text())["qualityIssues"][0]["Code"] == "OCTAVE_NO_STOP"
    closed = d/"ottava-closed.musicxml"
    closed.write_text(octaves.read_text().replace('<barline location="right">','<direction><direction-type><octave-shift type="stop" size="8"/></direction-type><staff>1</staff></direction><barline location="right">'))
    closed_job = check(closed, extra=("--strict",))
    assert json.loads((closed_job/"report.json").read_text())["qualityIssueCount"] == 0
    score_same = score.read_bytes() == fixture.read_bytes()
    assert score_same and pdf.read_bytes().startswith(b"%PDF-1.4")
    print(f"{count+1} checks passed; external engines simulated.")
