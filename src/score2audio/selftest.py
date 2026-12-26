"""Real-engine cross-platform self-test runner for Windows, macOS, and Linux."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from score2audio.config import locate_tool, run_doctor
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import DoctorReport
from score2audio.pipeline import (
    audit_job,
    ingest_job,
    pack_job,
    panel_job,
    render_and_verify_job,
)
from score2audio.workspace import write_json_atomic

MINIMAL_SYNTHETIC_SCORE = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <key><fifths>0</fifths></key>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <direction placement="above">
        <direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>100</per-minute></metronome></direction-type>
        <sound tempo="100"/>
      </direction>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>quarter</type><staff>1</staff></note>
      <backup><duration>16</duration></backup>
      <note><pitch><step>C</step><octave>3</octave></pitch><duration>16</duration><voice>5</voice><type>whole</type><staff>2</staff></note>
    </measure>
  </part>
</score-partwise>
"""


class SelfTestCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: Literal["passed", "failed", "skipped"]
    elapsed_sec: float
    detail: str


class SelfTestReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-selftest-v1"] = "score2audio-selftest-v1"
    overall: Literal["passed", "partial", "failed"]
    doctor: DoctorReport
    checks: list[SelfTestCheck] = Field(default_factory=list)


def _auto_fixtures_dir(supplied: Path | None) -> Path | None:
    if supplied is not None:
        return supplied.resolve() if supplied.is_dir() else None
    cwd_cand = Path.cwd() / "tests" / "fixtures"
    if cwd_cand.is_dir():
        return cwd_cand.resolve()
    repo_cand = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
    if repo_cand.is_dir():
        return repo_cand.resolve()
    return None


def _run_check(name: str, fn) -> SelfTestCheck:
    t0 = time.monotonic()
    try:
        status, detail = fn()
        return SelfTestCheck(
            name=name,
            status=status,
            elapsed_sec=round(time.monotonic() - t0, 3),
            detail=detail,
        )
    except Exception as exc:
        return SelfTestCheck(
            name=name,
            status="failed",
            elapsed_sec=round(time.monotonic() - t0, 3),
            detail=f"{type(exc).__name__}: {exc}",
        )


def run_selftest(
    *,
    fixtures_dir: Path | None = None,
    musescore_exe: str | Path | None = None,
    ffmpeg_exe: str | Path | None = None,
    audiveris_exe: str | Path | None = None,
    include_omr: bool = False,
    out_report: Path | None = None,
) -> SelfTestReport:
    """Run real-engine cross-platform verification checks on the current machine."""
    doc = run_doctor(probe_versions=True)
    ms_path, _ = locate_tool("musescore", supplied=musescore_exe, required=False)
    ff_path, _ = locate_tool("ffmpeg", supplied=ffmpeg_exe, required=False)
    aud_path, _ = locate_tool("audiveris", supplied=audiveris_exe, required=False)
    fx = _auto_fixtures_dir(fixtures_dir)
    pkg_map = {p.name: p.installed for p in doc.optional_packages}

    checks: list[SelfTestCheck] = []

    with tempfile.TemporaryDirectory(prefix="s2a selftest ") as td:
        tmp = Path(td)

        # 1. CJK + space path + MuseScore MP3 & WAV render + FFmpeg volumedetect
        def check_unicode_render():
            if ms_path is None:
                return "skipped", "MuseScore 4 未安裝，略過真實渲染測試。"
            score_dir = tmp / "測試 鋼琴"
            score_dir.mkdir(parents=True, exist_ok=True)
            score_file = score_dir / "自製 練習.musicxml"
            score_file.write_text(MINIMAL_SYNTHETIC_SCORE, encoding="utf-8")

            ws, _ = ingest_job(score_file, tmp / "job 渲染測試", auto_vector_ref=False)
            mp3_rep, _ = render_and_verify_job(
                ws,
                fmt="mp3",
                strict=True,
                musescore_exe=ms_path,
                ffmpeg_exe=ff_path,
            )
            if mp3_rep.exit_code != ExitCode.OK:
                return "failed", f"MP3 渲染失敗：{mp3_rep.error or mp3_rep.status}"

            wav_rep, _ = render_and_verify_job(
                ws,
                fmt="wav",
                strict=True,
                musescore_exe=ms_path,
                ffmpeg_exe=ff_path,
            )
            if wav_rep.exit_code != ExitCode.OK:
                return "failed", f"WAV 渲染失敗：{wav_rep.error or wav_rep.status}"

            ff_note = "含 FFmpeg volumedetect 通過" if mp3_rep.audio_check else "FFmpeg 未安裝，僅通過二進位標頭檢查"
            return "passed", f"中文空白路徑 MP3 與 WAV 渲染成功（{ff_note}）。"

        checks.append(_run_check("unicode_render_and_ffmpeg", check_unicode_render))

        # 2. Tuplet preflight gate (bad blocked vs good passed)
        def check_tuplet_preflight():
            if ms_path is None:
                return "skipped", "MuseScore 4 未安裝，略過連音群前置測試。"
            if fx is None or not (fx / "engine-samples" / "tuplet").is_dir():
                return "skipped", "找不到 tests/fixtures/engine-samples/tuplet，請加上 --fixtures。"

            tdir = fx / "engine-samples" / "tuplet"
            ws_good, _ = ingest_job(tdir / "good-triplets.musicxml", tmp / "tuplet-good", auto_vector_ref=False)
            good_rep, _ = render_and_verify_job(ws_good, fmt="mp3", strict=True, musescore_exe=ms_path, ffmpeg_exe=ff_path)
            if good_rep.rhythm_preflight != "passed" or good_rep.exit_code != ExitCode.OK:
                return "failed", f"good-triplets 應通過前置，實際：{good_rep.rhythm_preflight} / {good_rep.error}"

            ws_bad, _ = ingest_job(tdir / "bad-equal-total.musicxml", tmp / "tuplet-bad", auto_vector_ref=False)
            bad_audit, _ = audit_job(ws_bad)
            if [a.code for a in bad_audit.rhythm_advisories] != ["TUPLET_SCOPE_REVIEW", "TUPLET_SCOPE_REVIEW"]:
                return "failed", f"bad-equal-total 未檢出預期 2 項 TUPLET_SCOPE_REVIEW：{bad_audit.rhythm_advisories}"

            bad_rep, _ = render_and_verify_job(ws_bad, fmt="mp3", strict=True, musescore_exe=ms_path, ffmpeg_exe=ff_path)
            if bad_rep.rhythm_preflight != "blocked" or bad_rep.exit_code != ExitCode.AUDIT_OR_OMR_BLOCKED:
                return "failed", f"bad-equal-total 應在 MIDI 前置被阻擋，實際：{bad_rep.rhythm_preflight} / exit={bad_rep.exit_code}"

            return "passed", "good-triplets 通過且 bad-equal-total 成功於 MIDI 前置攔截。"

        checks.append(_run_check("tuplet_preflight", check_tuplet_preflight))

        # 3. MIDI Oracle v2 expression verification
        def check_midi_oracle():
            if ms_path is None:
                return "skipped", "MuseScore 4 未安裝，略過 MIDI Oracle 測試。"
            if fx is None or not (fx / "playback-review" / "example-expression").is_dir():
                return "skipped", "找不到 tests/fixtures/playback-review/example-expression。"

            edir = fx / "playback-review" / "example-expression"
            oracle = edir / "oracle.json"
            ws_clean, _ = ingest_job(edir / "clean.musicxml", tmp / "oracle-clean", auto_vector_ref=False)
            clean_rep, _ = render_and_verify_job(
                ws_clean,
                fmt="mp3",
                strict=True,
                musescore_exe=ms_path,
                ffmpeg_exe=ff_path,
                oracle_path=oracle,
            )
            if clean_rep.status != "verified_oracle" or clean_rep.exit_code != ExitCode.OK:
                return "failed", f"clean.musicxml 未通過 MIDI Oracle v2：{clean_rep.status} / {clean_rep.midi_check}"

            ws_noped, _ = ingest_job(edir / "no-pedal.musicxml", tmp / "oracle-nopedal", auto_vector_ref=False)
            noped_rep, _ = render_and_verify_job(
                ws_noped,
                fmt="mp3",
                strict=True,
                musescore_exe=ms_path,
                ffmpeg_exe=ff_path,
                oracle_path=oracle,
            )
            if noped_rep.status != "playback_mismatch":
                return "failed", f"no-pedal.musicxml 應被 MIDI Oracle 攔下，實際：{noped_rep.status}"

            return "passed", "clean.musicxml 通過 MIDI Oracle v2，且 no-pedal.musicxml 正確攔截。"

        checks.append(_run_check("midi_oracle_expression", check_midi_oracle))

        # 4. Side-by-side crops (pdfplumber + pypdfium2 + MuseScore) & offline HTML panel
        def check_crops_and_panel():
            if ms_path is None:
                return "skipped", "MuseScore 4 未安裝，略過並排裁圖測試。"
            if not (pkg_map.get("pdfplumber") and pkg_map.get("pypdfium2")):
                return "skipped", "尚未安裝 pdf-vision 選配套件（pdfplumber / pypdfium2）。"
            if fx is None or not (fx / "review-panel" / "example").is_dir():
                return "skipped", "找不到 tests/fixtures/review-panel/example。"

            ex = fx / "review-panel" / "example"
            ws, _ = ingest_job(
                ex / "recognized.musicxml",
                tmp / "panel-test",
                source_pdf=ex / "Demo-Source.pdf",
                reference_path=ex / "reference.json",
                auto_vector_ref=False,
            )
            audit_job(ws)
            bundle, _, zip_p = pack_job(ws, musescore_exe=ms_path, create_zip=True)
            n_src = sum(1 for i in bundle.items if i.source_crop_path)
            n_ren = sum(1 for i in bundle.items if i.rendered_crop_path)
            with_both_crops = [i for i in bundle.items if i.source_crop_path and i.rendered_crop_path]
            if not with_both_crops:
                return "failed", f"未成功產生原譜與 MuseScore 雙邊裁圖（source={n_src}, rendered={n_ren}）。"
            html_out = panel_job(ws, musescore_exe=ms_path)
            if not html_out.is_file() or "data:image/png;base64,iVBOR" not in html_out.read_text(encoding="utf-8"):
                return "failed", "離線 HTML 面板未嵌入 PNG 裁圖。"
            return "passed", f"雙邊裁圖（{len(with_both_crops)} 項）、ai-review-pack.zip 與離線 HTML 皆成功產生。"

        checks.append(_run_check("side_by_side_crop_and_panel", check_crops_and_panel))

        # 5. Optional real Audiveris PDF OMR check
        def check_pdf_omr():
            if not include_omr:
                return "skipped", "未指定 --include-omr，略過 Audiveris 實際轉 PDF 測試。"
            if aud_path is None:
                return "skipped", "Audiveris 未安裝，略過 PDF OMR 測試。"
            if fx is None or not (fx / "engine-samples" / "Practice-Demo.pdf").is_file():
                return "skipped", "找不到 tests/fixtures/engine-samples/Practice-Demo.pdf。"

            ws, manifest = ingest_job(
                fx / "engine-samples" / "Practice-Demo.pdf",
                tmp / "omr-test",
                omr_exe=aud_path,
                auto_vector_ref=False,
                timeout=300,
            )
            rep, _ = audit_job(ws)
            return "passed", f"Audiveris 成功轉譯 PDF（{rep.measure_count} 小節，SHA={manifest.active_sha256[:10]}）。"

        checks.append(_run_check("audiveris_pdf_omr", check_pdf_omr))

    if any(c.status == "failed" for c in checks):
        overall: Literal["passed", "partial", "failed"] = "failed"
    elif all(c.status == "passed" for c in checks):
        overall = "passed"
    else:
        overall = "partial"

    report = SelfTestReport(overall=overall, doctor=doc, checks=checks)
    if out_report is not None:
        write_json_atomic(out_report, report)
    return report
