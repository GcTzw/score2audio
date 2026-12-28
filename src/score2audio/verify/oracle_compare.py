"""Local comparison of a frozen reading against a candidate MIDI."""
from __future__ import annotations

import base64
from bisect import bisect_right
from fractions import Fraction
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from score2audio.bundle.packer import _render_musescore_crops
from score2audio.verify.midi_oracle import read_midi, summarize_midi
from score2audio.verify.oracle_builder import Reading, audit, build_timeline
from score2audio.workspace import JobWorkspace, sha256_file


def compare(reading: Reading, midi: Path, selected: set[int], version: str) -> dict:
    if selected and version != "v1":
        raise ValueError("局部比對只驗收音高與起音，請使用 v1。")
    check = audit(reading, selected)
    if check["status"] != "ready":
        raise ValueError(f"讀譜資料尚未就緒：{check}")
    expected = build_timeline(reading, selected, v2=version == "v2")
    actual = read_midi(midi)
    spans = expected["measureSpans"]
    starts = [Fraction(span["start"]) for span in spans]
    ends = [Fraction(span["end"]) for span in spans]

    def locate(time: Fraction) -> dict | None:
        index = bisect_right(starts, time) - 1
        if index < 0 or time >= ends[index]:
            return None
        return spans[index]

    if selected:
        actual["notes"] = [
            note for note in actual["notes"]
            if locate(Fraction(note[0], actual["ticksPerQuarter"])) is not None
        ]
        if not actual["notes"] and not expected["noteOns"]:
            raise ValueError("所選範圍雙方皆無起音，無法驗證。")
    result = summarize_midi(actual, expected)
    differences = []
    for failure in result["failures"]:
        if failure["kind"] == "arpeggio":
            span = locate(Fraction(failure["onset"]))
            failure["measure"] = span["measure"] if span else None
        if failure["kind"] != "pitch/onset":
            continue
        for kind in ("missing", "extra"):
            for beat, pitch, count in failure[kind]:
                time = Fraction(beat)
                span = locate(time)
                differences.append({
                    "kind": kind, "quarter": beat, "pitch": pitch, "count": count,
                    "measure": span["measure"] if span else None,
                    "offset": str(time - Fraction(span["start"])) if span else None,
                })
    if result["failures"]:
        status = "playback_mismatch"
    else:
        status = "partial_match" if selected else "verified_oracle"
    return {"status": status, "format": version, "audit": check, "measures": sorted(selected),
            "midi_sha256": sha256_file(midi), "differences": differences, "midi_check": result}


def compare_panel(root: Path, reading: Reading, report: dict, job: Path | None) -> str:
    """Embed only affected bars, or the selected bars on a successful spot check."""
    targets = {d["measure"] for d in report["differences"] if d["measure"]}
    targets.update(f["measure"] for f in report["midi_check"]["failures"]
                   if f["kind"] == "arpeggio" and f.get("measure"))
    if not targets:
        targets.update(report["measures"])
    html = ['<!doctype html><html lang="zh-Hant"><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            '<title>Oracle 逐音複核</title><style>body{font:16px/1.6 sans-serif;margin:3vw}',
            'section{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(270px,100%),1fr));gap:1rem}',
            'img{max-width:100%}pre{white-space:pre-wrap}</style>',
            f'<h1>逐音複核 · {report["status"]}</h1>',
            '<p>位置以小節序號及四分音符拍表示。音高以 MIDI 編號表示。</p>']
    shift = report["midi_check"].get("onset_shift")
    if shift:
        html.append(f'<p>優先核對第 {shift["actual_start_measure"]} 至 {shift["expected_start_measure"]} 小節附近。'
                    f'從預期第 {shift["expected_start"]} 拍起，連續 {shift["matching_onsets"]} 組起音'
                    f'偏移 {shift["offset_quarters"]} 拍（實際減預期）。</p>')
    with TemporaryDirectory() as tmp:
        columns = {}
        if job:
            ws = JobWorkspace(job)
            manifest = ws.load_manifest()
            if reading.pdf_sha256 != manifest.pdf_sha256:
                raise ValueError("候選工作與原譜 PDF 雜湊不同。")
            for name, rel, suffix in [("初次辨識", manifest.recognized_musicxml, "before"),
                                      ("目前版本", manifest.active_musicxml, "after")]:
                score = ws.resolve_internal(rel)
                if score:
                    columns[name] = _render_musescore_crops(
                        None, score, len(reading.measures), targets, Path(tmp), crop_suffix=suffix,
                    )
        for n in sorted(targets):
            row = reading.measures[n - 1]
            html.append(f"<h2>第 {n} 小節</h2><section>")
            images = {"原譜": root / row.source_crop}
            images.update({name: paths.get(n) for name, paths in columns.items()})
            for name, path in images.items():
                if path is None:
                    html.append(f"<div>{name} · 缺少裁圖</div>")
                    continue
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                html.append(f'<div>{name}<br><img alt="{name}" src="data:image/png;base64,{encoded}"></div>')
            html.append("<div>獨立讀譜<ul>")
            for event in row.events:
                text = f"{event.staff}/{event.voice} · {event.onset} · {event.pitch or '休止'} · {event.duration}"
                html.append(f"<li>{escape(text)}</li>")
            html.append("</ul></div></section>")
            for delta in report["differences"]:
                if delta["measure"] == n:
                    html.append(f'<p>{delta["kind"]} · 全曲 {delta["quarter"]} 拍 · MIDI {delta["pitch"]} × {delta["count"]}</p>')
    html.append("<h2>完整差異</h2><pre>" + escape(str(report["midi_check"]["failures"])) + "</pre></html>")
    return "".join(html)
