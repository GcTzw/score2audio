"""Vector PDF reference extractor supporting MuseScore, Musicnotes/Doremi, and general SMuFL layouts."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import itertools
from pathlib import Path
import re
import statistics

from score2audio.errors import ExitCode, Score2AudioError
from score2audio.workspace import sha256_file
from score2audio.xml_score import MAX_PDF_PAGES

def staff_candidates(lines: list[dict]) -> list[dict]:
    """Recover complete five-line groups when long expression lines interfere."""
    if len(lines) % 10 == 0:
        return lines
    keep = []
    i = 0
    while i + 5 <= len(lines):
        group = lines[i:i + 5]
        gap = (group[-1]["top"] - group[0]["top"]) / 4
        if gap > 1 and all(
            abs(line["top"] - group[0]["top"] - j * gap) < gap * 0.1
            and abs(line["x0"] - group[0]["x0"]) < gap
            and abs(line["x1"] - group[0]["x1"]) < gap
            for j, line in enumerate(group)
        ):
            keep.extend(group)
            i += 5
        else:
            i += 1
    # Never silently discard an entire damaged staff.
    return keep if len(keep) % 10 == 0 and len(lines) - len(keep) < 5 else []


# Standard SMuFL codepoints (Bravura, Leland, Petaluma, Finale Maestro, etc.)
SMUFL_NOTEHEADS = frozenset(chr(x) for x in (0xE0A2, 0xE0A3, 0xE0A4))
SMUFL_TREBLE_CLEF = "\ue050"
SMUFL_BASS_CLEF = "\ue062"
SMUFL_QUARTER_METRONOME = "\ueca5"


def _require_pdfplumber():
    try:
        import pdfplumber  # type: ignore[import-not-found]
    except ImportError as exc:
        raise Score2AudioError(
            ExitCode.MISSING_DEPENDENCY,
            "向量 PDF 解析需要 pdfplumber。請安裝：`uv pip install 'score2audio[pdf-vision]'`",
        ) from exc
    return pdfplumber


def _tempo_marks(page, tops, barlines, sys_bases):
    tempi = []
    # Extract SMuFL metronome tempo marks (e.g., Leland / Bravura ♩ = 125)
    for q in page.chars:
        if q["text"] not in (SMUFL_QUARTER_METRONOME, "\U0001d15f", "\u2669"):
            continue
        cand_sys = [
            s_i
            for s_i, yt in enumerate(tops)
            if 0 <= yt - q["top"] <= 65
        ]
        if not cand_sys:
            continue
        s_i = min(cand_sys, key=lambda idx_s: abs(tops[idx_s] - q["top"]))
        nearby = sorted(
            (
                c
                for c in page.chars
                if abs(c["top"] - q["top"]) <= 12
                and q["x1"] - 2.0 <= c["x0"] <= q["x1"] + 65.0
                and c["text"].strip()
            ),
            key=lambda c: c["x0"],
        )
        joined_txt = "".join(c["text"].strip() for c in nearby)
        m_bpm = re.match(r"=?(\d{2,3})", joined_txt)
        if not m_bpm or "=" not in joined_txt[:4]:
            continue
        bpm = int(m_bpm.group(1))
        xs = barlines[s_i]
        bar = max(0, min(len(xs) - 2, bisect_right(xs, q["x0"]) - 1))
        if 15 <= bpm <= 600:
            tempi.append({"ordinal": sys_bases[s_i] + bar + 1, "quarterBpm": bpm})
    return tempi


def _extract_musescore_legacy(pdf, mode: str, tempi: list[dict] | None = None) -> list[list[int]]:
    pages: list[list[int]] = []
    for i, page in enumerate(pdf.pages, 1):
        treble = sorted(c["top"] for c in page.chars if c["text"] == SMUFL_TREBLE_CLEF and c["x0"] < page.width * 0.14)
        bass = sorted(c["top"] for c in page.chars if c["text"] == SMUFL_BASS_CLEF and c["x0"] < page.width * 0.14)
        heads = [c for c in page.chars if c["text"] in SMUFL_NOTEHEADS]
        if not heads or not treble or len(treble) != len(bass) or any(not 15 < b - g < 70 for g, b in zip(treble, bass)):
            raise ValueError(f"第 {i} 頁無法確認雙譜表或可用音頭字形；未產生對照。")
        centers = [(a + b) / 2 if mode == "ms3" else a + 13 for a, b in zip(treble, bass)]
        xs: list[list[float]] = [[] for _ in centers]
        for h in heads:
            j = min(range(len(centers)), key=lambda idx: abs(h["top"] - centers[idx]))
            xs[j].append(h["x0"])
        counts: list[int] = []
        ends: list[float] = []
        barlines, sys_bases = [], []
        for j, (g, b) in enumerate(zip(treble, bass)):
            bars = sorted(
                {
                    round(l["x0"], 2)
                    for l in page.lines
                    if l["width"] < 1
                    and (
                        abs(l["top"] - (b - 22.55)) < 1 and abs(l["height"] - 20.4) < 0.3
                        if mode == "ms3"
                        else abs(l["top"] - (g - 30.17)) < 0.5 and l["height"] > 25
                    )
                }
            )
            merged: list[float] = []
            for x in bars:
                if merged and x - merged[-1] < 6:
                    merged[-1] = x
                else:
                    merged.append(x)
            if len(merged) < 2 or merged[0] > page.width * 0.14 or merged[-1] < page.width * 0.85:
                raise ValueError(f"第 {i} 頁第 {j + 1} 譜行小節線無法定位；未產生對照。")
            barlines.append(merged)
            sys_bases.append(sum(map(len, pages)) + len(counts))
            ends.append(merged[-1])
            bins = [sum(x - 0.01 <= h < y - 0.01 for h in xs[j]) for x, y in itertools.pairwise(merged)]
            if sum(bins) != len(xs[j]):
                raise ValueError(f"第 {i} 頁第 {j + 1} 譜行有音頭無法分配；未產生對照。")
            counts.extend(bins)
        if max(abs(x - statistics.median(ends)) for x in ends) > 10 or sum(counts) != len(heads):
            raise ValueError(f"第 {i} 頁排版或音頭數未通過檢查；未產生對照。")
        if tempi is not None:
            tempi.extend(_tempo_marks(page, [g - 30.17 for g in treble], barlines, sys_bases))
        pages.append(counts)
    return pages


def _extract_generic_smufl(pdf) -> tuple[list[list[int]], list[dict]]:
    """Generic SMuFL grand-staff vector extractor (MuseScore 4.x, Dorico, Finale, Sibelius)."""
    pages: list[list[int]] = []
    tempi: list[dict] = []
    for p_num, page in enumerate(pdf.pages, 1):
        # Join touching horizontal staff lines into full-width staff lines.
        groups: dict[float, list[tuple[float, float]]] = {}
        for l in page.lines:
            if l["width"] >= 20 and l["height"] < 0.25:
                groups.setdefault(round(l["top"], 2), []).append((l["x0"], l["x1"]))
        staff_lines: list[dict] = []
        for y, spans in sorted(groups.items()):
            joined: list[tuple[float, float]] = []
            for a, b in sorted(spans):
                if joined and a - joined[-1][1] < 1.5:
                    joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
                else:
                    joined.append((a, b))
            staff_lines.extend({"x0": a, "x1": b, "top": y} for a, b in joined if b - a > page.width * 0.35)
        staff_lines = staff_candidates(staff_lines)
        if not staff_lines or len(staff_lines) % 10 != 0:
            raise ValueError(f"第 {p_num} 頁不是可確認的 SMuFL 鋼琴雙譜表向量排版。")

        heads = [c for c in page.chars if c["text"] in SMUFL_NOTEHEADS]
        if not heads:
            raise ValueError(f"第 {p_num} 頁找不到 SMuFL 音頭字元。")

        systems: list[tuple[float, float, float, float, list[float]]] = []
        for idx in range(0, len(staff_lines), 10):
            top5 = staff_lines[idx : idx + 5]
            bot5 = staff_lines[idx + 5 : idx + 10]
            x0, x1 = top5[0]["x0"], top5[0]["x1"]
            yt, yb = top5[0]["top"], bot5[-1]["top"]
            raw_bars = [
                l["x0"]
                for l in page.lines
                if l["width"] < 1.0
                and x0 - 1.0 <= l["x0"] <= x1 + 1.0
                and abs(l["top"] - yt) <= 1.2
                and (abs(l["bottom"] - yb) <= 1.8 or abs(l["bottom"] - bot5[0]["top"]) <= 1.8)
            ]
            if not raw_bars or max(raw_bars) < x1 - 7:
                raise ValueError(f"第 {p_num} 頁小節線無法確認。")
            xs: list[float] = []
            for x in sorted([x0] + raw_bars):
                if xs and x - xs[-1] < 5:
                    xs[-1] = x
                else:
                    xs.append(x)
            if len(xs) > 2 and xs[1] - x0 < 65:
                first = xs[1]
                dots = [
                    c["x0"]
                    for c in page.chars
                    if c["text"] == "\ue044" and yt - 5 < c["top"] < yb + 18
                ]
                if any(0 < x - first < 6 for x in dots) and not any(0 < first - x < 8 for x in dots):
                    xs.pop(1)
            if len(xs) < 2:
                raise ValueError(f"第 {p_num} 頁譜行缺少有效小節線。")
            systems.append((x0, x1, yt, yb, xs))

        page_counts: list[int] = []
        sys_heads: list[list[dict]] = [[] for _ in systems]
        for h in heads:
            # SMuFL noteheads are centred on the glyph origin, not the font box.
            matrix = h.get("matrix")
            y = page.height - matrix[5] if matrix and not getattr(page, "rotation", 0) else h["top"]
            best_i = min(
                range(len(systems)),
                key=lambda s_i: abs(y - (systems[s_i][2] + systems[s_i][3]) / 2),
            )
            sys_heads[best_i].append(h)

        sys_bases: list[int] = []
        base_before_page = sum(map(len, pages))
        for s_i, (_, _, _, _, xs) in enumerate(systems):
            sys_bases.append(base_before_page + len(page_counts))
            bins = [sum(a - 2 <= h["x0"] < b - 2 for h in sys_heads[s_i]) for a, b in itertools.pairwise(xs)]
            if sum(bins) != len(sys_heads[s_i]):
                raise ValueError(f"第 {p_num} 頁有音頭超出小節範圍。")
            page_counts.extend(bins)
        pages.append(page_counts)

        tempi.extend(_tempo_marks(page, [s[2] for s in systems], [s[4] for s in systems], sys_bases))
    return pages, tempi


def _extract_doremi(pdf) -> tuple[list[list[int]], list[dict]]:
    pages: list[list[int]] = []
    tempi: list[dict] = []
    for page in pdf.pages:
        coords: dict[float, set[float]] = defaultdict(set)
        for l in page.lines:
            if l["width"] < 1 and abs(l["height"] - 69.92) < 0.25:
                coords[round(l["top"], 1)].add(round(l["x0"], 2))
        rows = sorted(coords)
        chars = page.chars
        heads = [c for c in chars if c["fontname"].endswith("+Doremi") and c["text"] in ("Ï", "w", "ú")]
        if len(rows) not in (4, 5) or not heads or any(y - x < 80 for x, y in itertools.pairwise(rows)):
            raise ValueError(f"第 {page.page_number} 頁不符合已驗證的向量排版。掃描譜、封面及空白頁不能當對照。")
        boundaries: list[tuple[list[float], int]] = []
        result: list[int] = []
        for i, y in enumerate(rows):
            xs: list[float] = []
            for x in sorted(coords[y]):
                if xs and x - xs[-1] < 4:
                    xs[-1] = x
                else:
                    xs.append(x)
            left, right = xs[0], xs[-1]
            if len(xs) < 2 or left > page.width * 0.18 or right < page.width * 0.86:
                raise ValueError(f"第 {page.page_number} 頁譜行邊界異常。")
            hs = [h for h in heads if min(range(len(rows)), key=lambda j: abs(h["top"] - rows[j] - 31)) == i]
            bins = [sum(x - 2 <= h["x0"] < z - 2 for h in hs) for x, z in itertools.pairwise(xs)]
            if sum(bins) != len(hs):
                raise ValueError(f"第 {page.page_number} 頁有無法定位的音頭。")
            boundaries.append((xs, sum(map(len, pages)) + len(result)))
            result.extend(bins)
        if sum(result) != len(heads):
            raise ValueError("音頭定位不一致。")
        pages.append(result)
        for q in chars:
            if q["text"] != "q" or not q["fontname"].endswith("+Doremi"):
                continue
            valid = [(i, y) for i, y in enumerate(rows) if 8 <= y - q["top"] <= 55]
            if len(valid) != 1:
                continue
            candidates = sorted(
                (
                    c
                    for c in chars
                    if abs(c["top"] - (q["top"] - 5.65)) < 1.5
                    and q["x1"] - 1.2 <= c["x0"] <= q["x0"] + 29
                    and c["fontname"].endswith("+TimesNewRomanPS-BoldMT")
                    and c["text"].strip()
                ),
                key=lambda c: c["x0"],
            )
            token = "".join(c["text"] for c in candidates)
            if not re.fullmatch(r"=\d{2,3}", token):
                continue
            bpm = int(token[1:])
            xs, base = boundaries[valid[0][0]]
            bar = bisect_right(xs, q["x0"]) - 1
            if 0 <= bar < len(xs) - 1 and 15 <= bpm <= 600:
                tempi.append({"ordinal": base + bar + 1, "quarterBpm": bpm})
    return pages, tempi


def extract_vector_reference(pdf_path: Path) -> dict:
    """Attempt vector PDF reference extraction (MuseScore, Doremi, or generic SMuFL)."""
    pdfplumber = _require_pdfplumber()
    digest = sha256_file(pdf_path)
    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) > MAX_PDF_PAGES:
            raise Score2AudioError(
                ExitCode.INPUT_ERROR,
                f"PDF 頁數（{len(pdf.pages)} 頁）超過安全上限（{MAX_PDF_PAGES} 頁）。",
            )
        creator = str(pdf.metadata.get("Creator", ""))
        if creator.startswith("MuseScore Version: 3.4."):
            pages = _extract_musescore_legacy(pdf, "ms3")
            return {
                "schema": "score2audio-review-v2",
                "sourceSha256": digest,
                "layout": "MuseScore 3.4 (verified vector layout)",
                "tempoCoverage": "not_supported",
                "pages": pages,
                "tempoCandidates": [],
            }
        if creator.startswith("MuseScore Studio Version: 4.3."):
            tempi = []
            pages = _extract_musescore_legacy(pdf, "ms4", tempi)
            return {
                "schema": "score2audio-review-v2",
                "sourceSha256": digest,
                "layout": "MuseScore 4.3 (verified vector layout)",
                "tempoCoverage": "explicit-quarter-equals-candidates-only",
                "pages": pages,
                "tempoCandidates": tempi,
            }
        # Try Doremi first if Doremi font appears; otherwise try generic SMuFL grand-staff layout.
        first_chars = pdf.pages[0].chars if pdf.pages else []
        if any(c.get("fontname", "").endswith("+Doremi") for c in first_chars):
            pages, tempi = _extract_doremi(pdf)
            layout = "Musicnotes Doremi (validated vector layout)"
            coverage = "explicit-quarter-equals-candidates-only"
        elif any(c.get("text") in SMUFL_NOTEHEADS for c in first_chars):
            pages, tempi = _extract_generic_smufl(pdf)
            layout = "SMuFL grand-staff vector layout"
            coverage = "explicit-quarter-equals-candidates-only"
            all_chars = [c.get("text", "") for pg in pdf.pages for c in pg.chars]
            smufl_marks = {
                "trills": sum(1 for ch in all_chars if ch in ("\ue566", "\ue59d", "\ue59e")),
                "mordents": sum(1 for ch in all_chars if ch in ("\ue56c", "\ue56d", "\ue56e", "\ue56f")),
                "fermatas": sum(1 for ch in all_chars if ch in ("\ue4c0", "\ue4c1", "\ue4c2", "\ue4c3", "\ue4c4", "\ue4c5")),
                "repeatDots": sum(1 for ch in all_chars if ch == "\ue044"),
                "dynamicsGlyphs": sum(1 for ch in all_chars if "\ue520" <= ch <= "\ue53f"),
            }
        else:
            raise ValueError("此 PDF 不含已支援的向量樂譜字型（可能為掃描譜或未支援排版）。")

    if not pages:
        raise ValueError("沒有可辨識的正譜頁。")
    out = {
        "schema": "score2audio-review-v2",
        "sourceSha256": digest,
        "layout": layout,
        "tempoCoverage": coverage,
        "pages": pages,
        "tempoCandidates": tempi,
    }
    if layout == "SMuFL grand-staff vector layout":
        out["smuflMarks"] = smufl_marks
    return out
