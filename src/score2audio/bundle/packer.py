"""Build minimal-disclosure issue bundles (measure crops + XML snippets) for AI review."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Iterator, Literal
from xml.etree import ElementTree as ET
import zipfile

from PIL import Image, ImageDraw

from score2audio.adapters.musescore import MuseScoreAdapter
from score2audio.audit.compare import extract_measure_event_summary
from score2audio.models import (
    AllowedPatchOp,
    AuditReport,
    Issue,
    IssueBundleItem,
    IssueBundleV1,
    PatchBindings,
    ScorePatchV1,
)
from score2audio.workspace import utc_now_iso, write_json_atomic
from score2audio.xml_score import (
    MAX_PDF_PAGES,
    MAX_XML_BYTES,
    iter_measure_states,
    parse_xml_bytes_safe,
    parse_xml_file_safe,
    read_score_file,
)

CROP_DPI = 144
SOURCE_ZOOM = 2.7
MAX_IMAGE_PIXELS = 40_000_000
MAX_OMR_ZIP_ENTRIES = 512
MAX_OMR_PNG_BYTES = 32 * 1024 * 1024


@contextmanager
def _temp_dir_safe(prefix: str = "s2a-crops-") -> Iterator[Path]:
    """Temporary directory with Windows file-lock retry cleanup that never masks the original error."""
    td = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield td
    finally:
        for delay in (0.0, 0.1, 0.25, 0.5):
            if delay > 0:
                time.sleep(delay)
            try:
                shutil.rmtree(td)
                break
            except OSError:
                continue
        else:
            shutil.rmtree(td, ignore_errors=True)


def _open_image_safe(path: Path | io.BytesIO) -> Image.Image:
    """Open an image while enforcing a strict pixel-count cap against decompression bombs."""
    prev_limit = Image.MAX_IMAGE_PIXELS
    effective = MAX_IMAGE_PIXELS if prev_limit is None else min(prev_limit, MAX_IMAGE_PIXELS)
    Image.MAX_IMAGE_PIXELS = effective
    try:
        im = Image.open(path)
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit
    if im.width * im.height > MAX_IMAGE_PIXELS:
        im.close()
        raise ValueError(f"影像像素數超過安全上限（{MAX_IMAGE_PIXELS} 像素）。")
    return im


@dataclass(frozen=True)
class CropBox:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    ledger_depth: float = 0.0


_CODE_TO_ALLOWED_OPS: dict[str, list[AllowedPatchOp]] = {
    "NOTE_HEAD_COUNT": [
        "set_note_pitch",
        "add_note_or_rest",
        "remove_note_or_rest",
        "set_note_duration",
        "replace_measure_voice",
    ],
    "TEMPO_MARK_REVIEW": ["set_tempo"],
    "TUPLET_SCOPE_REVIEW": ["set_tuplet_group", "set_note_duration", "replace_measure_voice"],
    "OCTAVE_NO_STOP": ["set_octave_shift", "replace_octave_boundaries"],
    "OCTAVE_NO_START": ["set_octave_shift", "replace_octave_boundaries"],
    "MERGED_MEASURE_CANDIDATE": ["set_note_duration", "set_time_signature"],
    "ENGINE_NOTE_DISAGREEMENT": [
        "set_note_pitch",
        "set_note_duration",
        "add_note_or_rest",
        "remove_note_or_rest",
        "replace_measure_voice",
        "set_key_signature",
        "replace_octave_boundaries",
        "set_octave_shift",
    ],
    "MEASURE_DURATION_UNDERFILL": ["replace_measure_voice", "set_note_duration", "add_note_or_rest"],
    "MEASURE_DURATION_OVERFLOW": [
        "replace_measure_voice",
        "set_note_duration",
        "add_note_or_rest",
        "remove_note_or_rest",
        "set_tuplet_group",
    ],
    "MEASURE_TIMELINE_CORRUPTION": [
        "replace_measure_voice",
        "set_note_duration",
        "set_tuplet_group",
    ],
    "REPEAT_ENDING_STRUCTURE": ["set_repeat_or_ending"],
    "UNPRINTED_DYNAMIC_OVERRIDE": ["set_dynamic", "remove_spurious_marks"],
    "AUDIO_SUSPECT_MEASURE": [
        "restore_printed_notation",
        "replace_octave_boundaries",
        "set_note_pitch",
        "set_note_duration",
        "add_note_or_rest",
        "remove_note_or_rest",
        "replace_measure_voice",
        "remove_spurious_marks",
        "set_clef",
        "set_octave_shift",
        "set_tempo",
        "set_repeat_or_ending",
        "set_pedal",
    ],
    "MANUAL_REVIEW_MEASURE": [
        "restore_printed_notation",
        "replace_octave_boundaries",
        "set_note_pitch",
        "set_note_duration",
        "add_note_or_rest",
        "remove_note_or_rest",
        "replace_measure_voice",
        "remove_spurious_marks",
        "set_clef",
        "set_octave_shift",
        "set_tempo",
        "set_dynamic",
        "set_pedal",
        "set_articulation",
        "set_repeat_or_ending",
    ],
    "CLEF_REGISTER_ANOMALY": [
        "set_note_pitch",
        "replace_measure_voice",
        "set_clef",
        "set_octave_shift",
    ],
    "STAFF_TEXTURE_DROP": [
        "replace_measure_voice",
        "add_note_or_rest",
        "set_note_duration",
        "set_note_pitch",
    ],
}


def allowed_ops_for_code(code: str) -> list[AllowedPatchOp]:
    return list(
        _CODE_TO_ALLOWED_OPS.get(
            code,
            ["set_note_pitch", "set_note_duration", "set_tempo", "set_dynamic", "set_pedal"],
        )
    )


def _close(a: float, b: float, tol: float = 0.75) -> bool:
    return abs(a - b) <= tol


def _extract_source_boxes(pdf_path: Path, *, evidence: list | None = None) -> list[CropBox] | None:
    try:
        from score2audio.audit.vector_ref import staff_candidates
        import pdfplumber  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        out: list[CropBox] = []
        with pdfplumber.open(pdf_path) as doc:
            if len(doc.pages) > MAX_PDF_PAGES:
                return None
            for page in doc.pages:
                groups: dict[float, list[tuple[float, float]]] = {}
                for l in page.lines:
                    if l["width"] >= 20 and l["height"] < 0.15:
                        groups.setdefault(round(l["top"], 2), []).append((l["x0"], l["x1"]))
                lines: list[dict] = []
                for y, spans in sorted(groups.items()):
                    joined: list[tuple[float, float]] = []
                    for a, b in sorted(spans):
                        if joined and a - joined[-1][1] < 1:
                            joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
                        else:
                            joined.append((a, b))
                    lines.extend({"x0": a, "x1": b, "top": y} for a, b in joined if b - a > page.width * 0.35)
                lines = staff_candidates(lines)
                if not lines or len(lines) % 10 != 0:
                    return None
                for i in range(0, len(lines), 10):
                    top, bottom = lines[i : i + 5], lines[i + 5 : i + 10]
                    x0, x1 = top[0]["x0"], top[0]["x1"]
                    yt, yb = top[0]["top"], bottom[-1]["top"]
                    raw = [
                        l["x0"]
                        for l in page.lines
                        if l["width"] < 0.9
                        and x0 - 0.8 <= l["x0"] <= x1 + 0.8
                        and _close(l["top"], yt)
                        and (_close(l["bottom"], yb, 1.3) or _close(l["bottom"], bottom[0]["top"], 1.3))
                    ]
                    if not raw or max(raw) < x1 - 7:
                        return None
                    xs: list[float] = []
                    for x in sorted([x0] + raw):
                        if xs and x - xs[-1] < 5:
                            xs[-1] = x
                        else:
                            xs.append(x)
                    if len(xs) > 2 and xs[1] - x0 < 65:
                        # The opening repeat barline to the right of clef/key/time is not
                        # a separate measure. Require SMuFL repeat dots to its right.
                        first = xs[1]
                        dots = [
                            c["x0"]
                            for c in page.chars
                            if c["text"] == "\ue044" and yt - 5 < c["top"] < yb + 18
                        ]
                        if any(0 < x - first < 6 for x in dots) and not any(0 < first - x < 8 for x in dots):
                            xs.pop(1)
                    for a, b in zip(xs, xs[1:]):
                        gap = (yb - bottom[0]["top"]) / 4
                        depth = max((line["top"] - yb for line in page.lines
                                     if a <= line["x0"] < b and line["height"] < 0.2
                                     and gap <= line["width"] <= 4 * gap
                                     and yb < line["top"] <= yb + 10 * gap), default=0.0)
                        out.append(CropBox(page.page_number - 1, a, yt, b, yb, depth))
                    if evidence is not None:
                        from score2audio.audit.source_marks import system_marks
                        evidence.extend(system_marks(page, xs, yt, yb, len(out) - len(xs) + 2))
        return out or None
    except Exception:
        return None


def _save_framed_crop(
    im: Image.Image,
    bounds: tuple[float, float, float, float],
    highlight: tuple[float, float, float, float] | None,
    dest: Path,
) -> Path:
    x0, y0, x1, y1 = [int(round(v)) for v in bounds]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(im.width, x1), min(im.height, y1)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("裁圖框超出影像邊界。")
    clip = im.crop((x0, y0, x1, y1)).convert("RGB")
    if highlight:
        a, b, c, d = highlight
        a, b = max(2, int(round(a - x0))), max(2, int(round(b - y0)))
        c, d = min(clip.width - 2, int(round(c - x0))), min(clip.height - 2, int(round(d - y0)))
        if a < c and b < d:
            ImageDraw.Draw(clip).rectangle((a, b, c, d), outline="#08776e", width=3)
    clip.thumbnail((1800, 1300))
    dest.parent.mkdir(parents=True, exist_ok=True)
    clip.save(dest, format="PNG", optimize=True)
    return dest


def _render_source_crop(pdf_path: Path, box: CropBox, dest: Path) -> Path | None:
    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
    except ImportError:
        return None
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        if len(doc) > MAX_PDF_PAGES or not 0 <= box.page < len(doc):
            return None
        page = doc[box.page]
        try:
            w, h = page.get_size()
            box_h = max(1.0, box.y1 - box.y0)
            left = max(0.0, box.x0 - 52.0)
            right = min(float(w), box.x1 + 31.0)
            top = max(0.0, box.y0 - max(54.0, box_h * 0.28))
            bottom = min(float(h), box.y1 + max(64.0, box_h * 0.36, box.ledger_depth + 24))
            im = page.render(scale=SOURCE_ZOOM, crop=(left, h - bottom, w - right, top)).to_pil()
            if im.width * im.height > MAX_IMAGE_PIXELS:
                return None
            local = (
                (box.x0 - left) * SOURCE_ZOOM,
                (box.y0 - top - 34.0) * SOURCE_ZOOM,
                (box.x1 - left) * SOURCE_ZOOM,
                (box.y1 - top + max(28.0, box.ledger_depth + 10)) * SOURCE_ZOOM,
            )
            return _save_framed_crop(im, (0, 0, im.width, im.height), local, dest)
        finally:
            page.close()
    finally:
        doc.close()


def _render_musescore_crops(
    musescore_exe: str | Path | None,
    score_path: Path,
    measure_count: int,
    ordinals: set[int],
    crops_dir: Path,
    *,
    crop_suffix: str = "rendered",
) -> dict[int, Path]:
    if not ordinals:
        return {}
    try:
        ms = MuseScoreAdapter(musescore_exe)
    except Exception:
        return {}

    rendered: dict[int, Path] = {}
    with _temp_dir_safe(prefix="s2a-crops-") as tmp:
        for suffix in (".mpos", ".svg", ".png"):
            try:
                ms.export(
                    score_path,
                    tmp / f"engraved{suffix}",
                    log_dir=tmp,
                    label=f"crop{suffix}",
                    dpi=CROP_DPI,
                    timeout=180,
                )
            except Exception:
                return {}

        def _page_map(suffix: str) -> dict[int, Path]:
            out: dict[int, Path] = {}
            for f in tmp.glob(f"engraved*{suffix}"):
                m = re.fullmatch(r"engraved(?:-(\d+))?" + re.escape(suffix), f.name)
                if m:
                    out[int(m.group(1) or 1) - 1] = f
            return out

        pngs, svgs = _page_map(".png"), _page_map(".svg")
        if not pngs or pngs.keys() != svgs.keys() or len(pngs) > MAX_PDF_PAGES:
            return {}
        geoms: dict[int, tuple[float, float]] = {}
        try:
            for p_idx, svg_path in svgs.items():
                root = parse_xml_file_safe(svg_path)
                _, _, w, h = map(float, (root.attrib.get("viewBox") or "0 0 0 0").split())
                if w <= 0 or h <= 0:
                    return {}
                with _open_image_safe(pngs[p_idx]) as im:
                    geoms[p_idx] = (im.width / w, im.height / h)

            mpos_path = tmp / "engraved.mpos"
            if not mpos_path.is_file():
                return {}
            elements = parse_xml_file_safe(mpos_path).findall("elements/element")
            if len(elements) != measure_count:
                return {}

            for ord_num in sorted(ordinals):
                if not 1 <= ord_num <= len(elements):
                    continue
                el = elements[ord_num - 1]
                p_idx = int(el.attrib["page"])
                sx, sy = geoms[p_idx]
                x, y, w, h = (float(el.attrib[k]) * 100.0 / CROP_DPI for k in ("x", "y", "sx", "sy"))
                box = CropBox(p_idx, x * sx, y * sy, (x + w) * sx, (y + h) * sy)
                dest = crops_dir / f"m{ord_num:04d}-{crop_suffix}.png"
                with _open_image_safe(pngs[p_idx]) as im:
                    _save_framed_crop(
                        im,
                        (box.x0 - 64, box.y0 - 67, box.x1 + 53, box.y1 + 56),
                        (box.x0, box.y0 - 42, box.x1, box.y1 + 33),
                        dest,
                    )
                rendered[ord_num] = dest
        except Exception:
            return {}
    return rendered


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    """Safely stream a zip entry with decompression-bomb ratio and byte-cap checks."""
    if info.filename.startswith("/") or info.filename.startswith("\\") or ".." in Path(info.filename).parts:
        raise ValueError(f"不安全的壓縮檔路徑：{info.filename}")
    if info.file_size > max_bytes:
        raise ValueError(f"壓縮檔項目超過上限：{info.filename}")
    if info.compress_size > 0 and info.file_size > info.compress_size * 100 and info.file_size > 1_000_000:
        raise ValueError(f"壓縮檔項目壓縮比異常：{info.filename}")
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            buf = stream.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError(f"解壓縮內容超過上限：{info.filename}")
            chunks.append(buf)
    return b"".join(chunks)


def _extract_omr_sheet_boxes(sheet_xml: bytes, sheet_idx: int) -> list[CropBox]:
    """Parse measure bounding boxes from one Audiveris sheet#N.xml file.

    Supports both legacy ``measure/bounds`` / ``measure/stack`` and Audiveris 5.x
    ``system/stack`` with ``staff/lines/line/point`` vertical geometry.
    """
    root = parse_xml_bytes_safe(sheet_xml)
    systems_with_y: list[tuple[float, list[CropBox]]] = []
    for sys_el in root.iter("system"):
        # Compute vertical span of the system from its staves (staff/bounds or staff/[lines/]line/point) or own bounds
        y_vals: list[float] = []
        for staff_el in sys_el.iter("staff"):
            sb = staff_el.find("bounds")
            if sb is not None:
                try:
                    sy = float(sb.attrib["y"])
                    sh = float(sb.attrib.get("h") or sb.attrib.get("height") or "0")
                    if sh > 0:
                        y_vals.extend([sy, sy + sh])
                except (KeyError, ValueError):
                    pass
            for line_el in staff_el.iter("line"):
                for pt in line_el.iter("point"):
                    if "y" in pt.attrib:
                        try:
                            y_vals.append(float(pt.attrib["y"]))
                        except ValueError:
                            pass
        if not y_vals:
            sys_b = sys_el.find("bounds")
            if sys_b is not None:
                try:
                    sy = float(sys_b.attrib["y"])
                    sh = float(sys_b.attrib.get("h") or sys_b.attrib.get("height") or "0")
                    if sh > 0:
                        y_vals.extend([sy, sy + sh])
                except (KeyError, ValueError):
                    pass
        sys_y0 = min(y_vals) if y_vals else 0.0
        sys_y1 = max(y_vals) if y_vals else 0.0

        sys_measures: list[CropBox] = []
        for m_el in sys_el.findall(".//measure"):
            if m_el.attrib.get("dummy", "").lower() == "true":
                continue
            mb = m_el.find("bounds")
            if mb is not None:
                try:
                    mx = float(mb.attrib["x"])
                    my = float(mb.attrib["y"])
                    mw = float(mb.attrib.get("w") or mb.attrib.get("width") or "0")
                    mh = float(mb.attrib.get("h") or mb.attrib.get("height") or "0")
                    if mw > 0 and mh > 0:
                        sys_measures.append(CropBox(sheet_idx, mx, my, mx + mw, my + mh))
                        continue
                except (KeyError, ValueError):
                    pass
            stack = m_el.find("stack")
            if stack is not None and sys_y1 > sys_y0:
                try:
                    left = float(stack.attrib["left"])
                    right = float(stack.attrib["right"])
                    if right > left:
                        sys_measures.append(CropBox(sheet_idx, left, sys_y0, right, sys_y1))
                        continue
                except (KeyError, ValueError):
                    pass
            if "left" in m_el.attrib and "right" in m_el.attrib and sys_y1 > sys_y0:
                try:
                    left = float(m_el.attrib["left"])
                    right = float(m_el.attrib["right"])
                    if right > left:
                        sys_measures.append(CropBox(sheet_idx, left, sys_y0, right, sys_y1))
                except ValueError:
                    pass

        # Audiveris 5.x stores measure horizontal spans as direct <stack left="..." right="..."/> children of <system>
        if not sys_measures and sys_y1 > sys_y0:
            stack_els = sys_el.findall("stack") or sys_el.findall(".//stack")
            for stack in stack_els:
                if stack.attrib.get("dummy", "").lower() == "true":
                    continue
                if "left" not in stack.attrib or "right" not in stack.attrib:
                    continue
                try:
                    left = float(stack.attrib["left"])
                    right = float(stack.attrib["right"])
                    if right > left:
                        sys_measures.append(CropBox(sheet_idx, left, sys_y0, right, sys_y1))
                except ValueError:
                    pass

        if sys_measures:
            sys_measures.sort(key=lambda b: b.x0)
            systems_with_y.append((sys_y0, sys_measures))

    systems_with_y.sort(key=lambda item: item[0])
    boxes: list[CropBox] = []
    for _, sys_measures in systems_with_y:
        boxes.extend(sys_measures)
    return boxes


def _render_omr_source_crops(
    omr_archive_path: Path | None,
    measure_count: int | None,
    ordinals: set[int] | None,
    crops_dir: Path,
) -> dict[int, Path]:
    """Fallback source crop extractor for scanned PDFs using Audiveris .omr archive sheet PNG + XML."""
    if ordinals == set() or omr_archive_path is None or not omr_archive_path.is_file():
        return {}
    if not zipfile.is_zipfile(omr_archive_path):
        return {}

    rendered: dict[int, Path] = {}
    try:
        with zipfile.ZipFile(omr_archive_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_OMR_ZIP_ENTRIES:
                return {}
            sheet_xmls: dict[int, zipfile.ZipInfo] = {}
            sheet_pngs: dict[int, zipfile.ZipInfo] = {}
            for info in infos:
                m_sheet = re.match(r"^sheet#(\d+)/(.+)$", info.filename)
                if not m_sheet:
                    continue
                s_num = int(m_sheet.group(1))
                rel = m_sheet.group(2)
                if rel == f"sheet#{s_num}.xml" or (rel.endswith(".xml") and s_num not in sheet_xmls):
                    sheet_xmls[s_num] = info
                elif rel.lower() == "binary.png":
                    sheet_pngs[s_num] = info
                elif rel.lower() == "gray.png" and (
                    s_num not in sheet_pngs or not sheet_pngs[s_num].filename.lower().endswith("/binary.png")
                ):
                    sheet_pngs[s_num] = info
                elif rel.lower().endswith(".png") and s_num not in sheet_pngs:
                    sheet_pngs[s_num] = info

            if not sheet_xmls or len(sheet_xmls) > MAX_PDF_PAGES:
                return {}

            all_boxes: list[CropBox] = []
            for s_num in sorted(sheet_xmls):
                xml_bytes = _read_zip_member_bounded(zf, sheet_xmls[s_num], MAX_XML_BYTES)
                boxes = _extract_omr_sheet_boxes(xml_bytes, s_num)
                if ordinals is None and (not boxes or s_num not in sheet_pngs):
                    return {}
                all_boxes.extend(boxes)

            if measure_count is not None and len(all_boxes) != measure_count:
                return {}
            if ordinals is None:
                if len(all_boxes) > 5000:
                    return {}
                ordinals = set(range(1, len(all_boxes) + 1))

            by_sheet: dict[int, list[tuple[int, CropBox]]] = {}
            for ord_num in sorted(ordinals):
                if 1 <= ord_num <= len(all_boxes):
                    box = all_boxes[ord_num - 1]
                    by_sheet.setdefault(box.page, []).append((ord_num, box))

            for s_num, entries in by_sheet.items():
                png_info = sheet_pngs.get(s_num)
                if png_info is None:
                    continue
                png_bytes = _read_zip_member_bounded(zf, png_info, MAX_OMR_PNG_BYTES)
                with _open_image_safe(io.BytesIO(png_bytes)) as raw_im:
                    im = raw_im.convert("RGB")
                for ord_num, box in entries:
                    box_w = max(1.0, box.x1 - box.x0)
                    box_h = max(1.0, box.y1 - box.y0)
                    pad_left = max(48.0, box_w * 0.24)
                    pad_right = max(24.0, box_w * 0.14)
                    pad_top = max(72.0, box_h * 0.40)
                    pad_bottom = max(96.0, box_h * 0.58)
                    dest = crops_dir / f"m{ord_num:04d}-source.png"
                    _save_framed_crop(
                        im,
                        (box.x0 - pad_left, box.y0 - pad_top, box.x1 + pad_right, box.y1 + pad_bottom),
                        (box.x0, box.y0 - pad_top * 0.45, box.x1, box.y1 + pad_bottom * 0.80),
                        dest,
                    )
                    rendered[ord_num] = dest
    except Exception:
        return {}
    return rendered


def _compute_clef_context_by_measure(states, ns: str) -> list[tuple[dict[str, str], dict[str, int]]]:
    """Track active clefs (e.g. {'1': 'G2', '2': 'F4'}) and the last measure ordinal each staff changed clef."""
    active: dict[str, str] = {"1": "G2", "2": "F4"}
    last_change: dict[str, int] = {"1": 1, "2": 1}
    out: list[tuple[dict[str, str], dict[str, int]]] = []
    for st in states:
        for attr in st.element.findall(ns + "attributes"):
            for clef_el in attr.findall(ns + "clef"):
                staff = (clef_el.attrib.get("number") or "1").strip()
                sign = (clef_el.findtext(ns + "sign") or "").strip().upper()
                line = (clef_el.findtext(ns + "line") or "").strip()
                if sign and line:
                    new_clef = f"{sign}{line}"
                    if active.get(staff) != new_clef or st.ordinal == 1:
                        active[staff] = new_clef
                        last_change[staff] = st.ordinal
        out.append((dict(active), dict(last_change)))
    return out


def build_issue_bundle(
    *,
    job_id: str,
    score_path: Path,
    audit_report: AuditReport,
    audit_report_sha256: str,
    out_dir: Path,
    pdf_path: Path | None = None,
    alt_score_path: Path | None = None,
    omr_archive_path: Path | None = None,
    previous_score_path: Path | None = None,
    musescore_exe: str | Path | None = None,
    extra_suspect_measures: list[int] | None = None,
    extra_measure_source: Literal["manual", "audio_a2"] = "manual",
    create_zip: bool = False,
) -> tuple[IssueBundleV1, Path, Path | None]:
    """Create a minimal-disclosure issue bundle containing only suspect measures and crops."""
    out_dir.mkdir(parents=True, exist_ok=True)
    crops_dir = out_dir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)

    root, ns, measure_count = read_score_file(score_path)
    states = iter_measure_states(root, ns)
    clef_contexts = _compute_clef_context_by_measure(states, ns)
    alt_parsed = read_score_file(alt_score_path) if (alt_score_path and alt_score_path.is_file()) else None

    all_issues: list[Issue] = list(audit_report.quality_issues) + list(audit_report.rhythm_advisories)
    if extra_suspect_measures:
        existing_ords = {i.measure_ordinal for i in all_issues if i.measure_ordinal}
        next_idx = len(all_issues) + 1
        for m_ord in sorted(set(extra_suspect_measures)):
            if 1 <= m_ord <= measure_count and m_ord not in existing_ords:
                st = states[m_ord - 1]
                if extra_measure_source == "audio_a2":
                    issue_id = f"AUD-{next_idx:03d}"
                    code = "AUDIO_SUSPECT_MEASURE"
                    detail = f"A2 音訊比對標出第 {m_ord} 小節對應時段信心偏低或音域異常，請比對原譜複核。"
                else:
                    issue_id = f"MAN-{next_idx:03d}"
                    code = "MANUAL_REVIEW_MEASURE"
                    detail = f"手動指定第 {m_ord} 小節進行原譜與辨識渲染並排複核。"
                all_issues.append(
                    Issue(
                        issue_id=issue_id,
                        code=code,
                        severity="warning",
                        measure=st.number,
                        measure_ordinal=m_ord,
                        page=st.page,
                        detail=detail,
                    )
                )
                next_idx += 1

    target_ordinals = {i.measure_ordinal for i in all_issues if i.measure_ordinal and 1 <= i.measure_ordinal <= measure_count}
    source_boxes = _extract_source_boxes(pdf_path) if (pdf_path and pdf_path.is_file()) else None
    if source_boxes is not None and len(source_boxes) != measure_count:
        source_boxes = None
    omr_source_crops: dict[int, Path] = {}
    if source_boxes is None and omr_archive_path is not None:
        omr_source_crops = _render_omr_source_crops(omr_archive_path, measure_count, target_ordinals, crops_dir)
    rendered_crops = _render_musescore_crops(musescore_exe, score_path, measure_count, target_ordinals, crops_dir)
    previous_rendered_crops: dict[int, Path] = {}
    if previous_score_path is not None and previous_score_path.is_file():
        try:
            _, _, prev_count = read_score_file(previous_score_path)
            if prev_count == measure_count:
                previous_rendered_crops = _render_musescore_crops(
                    musescore_exe,
                    previous_score_path,
                    prev_count,
                    target_ordinals,
                    crops_dir,
                    crop_suffix="before",
                )
        except Exception:
            previous_rendered_crops = {}

    items: list[IssueBundleItem] = []
    for idx, issue in enumerate(all_issues, 1):
        issue_id = issue.issue_id or f"ISS-{idx:03d}"
        m_ord = issue.measure_ordinal
        measure_xml: str | None = None
        ctx: dict = {}
        alt_events: list[dict] = []
        src_crop_rel: str | None = None
        prev_ren_crop_rel: str | None = None
        ren_crop_rel: str | None = None
        crop_note: str | None = None

        if m_ord and 1 <= m_ord <= measure_count:
            st = states[m_ord - 1]
            active_clefs, last_clef_change = clef_contexts[m_ord - 1]
            measure_xml = ET.tostring(st.element, encoding="unicode")
            ctx = {
                "page": st.page,
                "divisions": st.divisions,
                "time_signature": f"{st.beats}/{st.beat_type}",
                "key_fifths": st.fifths,
                "expected_quarters": str(st.expected_quarters),
                "active_clefs": active_clefs,
                "last_clef_change_measure": last_clef_change,
                "prev_measure_label": states[m_ord - 2].number if m_ord > 1 else None,
                "next_measure_label": states[m_ord].number if m_ord < measure_count else None,
            }
            if alt_parsed is not None:
                alt_events = extract_measure_event_summary(alt_parsed[0], alt_parsed[1], m_ord)

            if source_boxes is not None and pdf_path is not None:
                dest = crops_dir / f"m{m_ord:04d}-source.png"
                if not dest.exists():
                    created = _render_source_crop(pdf_path, source_boxes[m_ord - 1], dest)
                    if created:
                        src_crop_rel = created.relative_to(out_dir).as_posix()
                else:
                    src_crop_rel = dest.relative_to(out_dir).as_posix()
            elif m_ord in omr_source_crops:
                src_crop_rel = omr_source_crops[m_ord].relative_to(out_dir).as_posix()
            else:
                crop_note = "缺少原譜局部裁圖（未取得向量 PDF 小節幾何或 Audiveris .omr 座標）；請以 MusicXML 片段與原譜紙本/PDF 對照。"

            if m_ord in previous_rendered_crops:
                prev_ren_crop_rel = previous_rendered_crops[m_ord].relative_to(out_dir).as_posix()
            if m_ord in rendered_crops:
                ren_crop_rel = rendered_crops[m_ord].relative_to(out_dir).as_posix()

        if src_crop_rel and ren_crop_rel:
            crop_status = "ok"
            effective_note = None
        elif src_crop_rel or ren_crop_rel:
            crop_status = "partial"
            if not src_crop_rel:
                effective_note = crop_note or "缺少原譜局部裁圖，僅有 MuseScore 辨識渲染圖；請對照原譜 PDF／紙本。"
            else:
                effective_note = "缺少 MuseScore 辨識渲染圖，僅有原譜局部裁圖。"
        else:
            crop_status = "unavailable"
            effective_note = crop_note or "原譜與 MuseScore 渲染裁圖皆無法產生。"

        items.append(
            IssueBundleItem(
                issue_id=issue_id,
                code=issue.code,
                severity=issue.severity,
                page=issue.page,
                measure_ordinal=m_ord,
                measure_label=issue.measure,
                detail=issue.detail,
                source_crop_path=src_crop_rel,
                previous_rendered_crop_path=prev_ren_crop_rel,
                rendered_crop_path=ren_crop_rel,
                crop_status=crop_status,  # type: ignore[arg-type]
                crop_note=effective_note,
                measure_xml=measure_xml,
                context_summary=ctx,
                alt_engine_events=alt_events,
                allowed_ops=allowed_ops_for_code(issue.code),
            )
        )

    bundle = IssueBundleV1(
        job_id=job_id,
        created_at_utc=utc_now_iso(),
        bindings=PatchBindings(
            pdf_sha256=audit_report.pdf_sha256,
            base_musicxml_sha256=audit_report.score_sha256,
            audit_report_sha256=audit_report_sha256,
            reference_sha256=audit_report.reference_sha256,
        ),
        measure_count=measure_count,
        total_issues=len(items),
        items=items,
    )
    bundle_path = write_json_atomic(out_dir / "issue-bundle.json", bundle)

    zip_path: Path | None = None
    if create_zip:
        zip_path = out_dir / "ai-review-pack.zip"
        schema_json = json.dumps(ScorePatchV1.model_json_schema(), ensure_ascii=False, indent=2)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(bundle_path, arcname="issue-bundle.json")
            zf.writestr("patch-schema.json", schema_json)
            for crop_file in sorted(crops_dir.glob("*.png")):
                zf.write(crop_file, arcname=f"crops/{crop_file.name}")

    return bundle, bundle_path, zip_path
