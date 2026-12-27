"""Build minimal-disclosure issue bundles (measure crops + XML snippets) for AI review."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import tempfile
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
from score2audio.xml_score import MAX_PDF_PAGES, iter_measure_states, parse_xml_file_safe, read_score_file

CROP_DPI = 144
SOURCE_ZOOM = 2.7
MAX_IMAGE_PIXELS = 40_000_000


def _open_image_safe(path: Path) -> Image.Image:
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


_CODE_TO_ALLOWED_OPS: dict[str, list[AllowedPatchOp]] = {
    "NOTE_HEAD_COUNT": [
        "set_note_pitch",
        "add_note_or_rest",
        "remove_note_or_rest",
        "set_note_duration",
    ],
    "TEMPO_MARK_REVIEW": ["set_tempo"],
    "TUPLET_SCOPE_REVIEW": ["set_tuplet_group", "set_note_duration"],
    "OCTAVE_NO_STOP": ["set_octave_shift"],
    "OCTAVE_NO_START": ["set_octave_shift"],
    "MERGED_MEASURE_CANDIDATE": ["set_note_duration", "set_time_signature"],
    "ENGINE_NOTE_DISAGREEMENT": [
        "set_note_pitch",
        "set_note_duration",
        "add_note_or_rest",
        "remove_note_or_rest",
        "set_key_signature",
        "set_octave_shift",
    ],
    "MEASURE_DURATION_OVERFLOW": ["set_note_duration", "add_note_or_rest", "remove_note_or_rest", "set_tuplet_group"],
    "REPEAT_ENDING_STRUCTURE": ["set_repeat_or_ending"],
    "UNPRINTED_DYNAMIC_OVERRIDE": ["set_dynamic"],
    "AUDIO_SUSPECT_MEASURE": [
        "set_note_pitch",
        "set_octave_shift",
        "set_tempo",
        "set_repeat_or_ending",
        "set_pedal",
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


def _extract_source_boxes(pdf_path: Path) -> list[CropBox] | None:
    try:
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
                        out.append(CropBox(page.page_number - 1, a, yt, b, yb))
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
            left = max(0.0, box.x0 - 39.0)
            right = min(float(w), box.x1 + 31.0)
            top = max(0.0, box.y0 - 46.0)
            bottom = min(float(h), box.y1 + 31.0)
            im = page.render(scale=SOURCE_ZOOM, crop=(left, h - bottom, w - right, top)).to_pil()
            if im.width * im.height > MAX_IMAGE_PIXELS:
                return None
            local = (
                (box.x0 - left) * SOURCE_ZOOM,
                (box.y0 - top - 34.0) * SOURCE_ZOOM,
                (box.x1 - left) * SOURCE_ZOOM,
                (box.y1 - top + 16.0) * SOURCE_ZOOM,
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
) -> dict[int, Path]:
    if not ordinals:
        return {}
    try:
        ms = MuseScoreAdapter(musescore_exe)
    except Exception:
        return {}

    rendered: dict[int, Path] = {}
    with tempfile.TemporaryDirectory(prefix="s2a-crops-") as td:
        tmp = Path(td)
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
                dest = crops_dir / f"m{ord_num:04d}-rendered.png"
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


def build_issue_bundle(
    *,
    job_id: str,
    score_path: Path,
    audit_report: AuditReport,
    audit_report_sha256: str,
    out_dir: Path,
    pdf_path: Path | None = None,
    alt_score_path: Path | None = None,
    musescore_exe: str | Path | None = None,
    extra_suspect_measures: list[int] | None = None,
    create_zip: bool = False,
) -> tuple[IssueBundleV1, Path, Path | None]:
    """Create a minimal-disclosure issue bundle containing only suspect measures and crops."""
    out_dir.mkdir(parents=True, exist_ok=True)
    crops_dir = out_dir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)

    root, ns, measure_count = read_score_file(score_path)
    states = iter_measure_states(root, ns)
    alt_parsed = read_score_file(alt_score_path) if (alt_score_path and alt_score_path.is_file()) else None

    all_issues: list[Issue] = list(audit_report.quality_issues) + list(audit_report.rhythm_advisories)
    if extra_suspect_measures:
        existing_ords = {i.measure_ordinal for i in all_issues if i.measure_ordinal}
        next_idx = len(all_issues) + 1
        for m_ord in sorted(set(extra_suspect_measures)):
            if 1 <= m_ord <= measure_count and m_ord not in existing_ords:
                st = states[m_ord - 1]
                all_issues.append(
                    Issue(
                        issue_id=f"AUD-{next_idx:03d}",
                        code="AUDIO_SUSPECT_MEASURE",
                        severity="warning",
                        measure=st.number,
                        measure_ordinal=m_ord,
                        page=st.page,
                        detail=f"A2 音訊比對標出第 {m_ord} 小節對應時段信心偏低或音域異常，請比對原譜複核。",
                    )
                )
                next_idx += 1

    target_ordinals = {i.measure_ordinal for i in all_issues if i.measure_ordinal and 1 <= i.measure_ordinal <= measure_count}
    source_boxes = _extract_source_boxes(pdf_path) if (pdf_path and pdf_path.is_file()) else None
    if source_boxes is not None and len(source_boxes) != measure_count:
        source_boxes = None
    rendered_crops = _render_musescore_crops(musescore_exe, score_path, measure_count, target_ordinals, crops_dir)

    items: list[IssueBundleItem] = []
    for idx, issue in enumerate(all_issues, 1):
        issue_id = issue.issue_id or f"ISS-{idx:03d}"
        m_ord = issue.measure_ordinal
        measure_xml: str | None = None
        ctx: dict = {}
        alt_events: list[dict] = []
        src_crop_rel: str | None = None
        ren_crop_rel: str | None = None
        crop_note: str | None = None

        if m_ord and 1 <= m_ord <= measure_count:
            st = states[m_ord - 1]
            measure_xml = ET.tostring(st.element, encoding="unicode")
            ctx = {
                "page": st.page,
                "divisions": st.divisions,
                "time_signature": f"{st.beats}/{st.beat_type}",
                "key_fifths": st.fifths,
                "expected_quarters": str(st.expected_quarters),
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
            else:
                crop_note = "未取得向量小節幾何或缺少 pdfplumber/pypdfium2；請以 MusicXML 片段與原譜紙本/PDF 對照。"

            if m_ord in rendered_crops:
                ren_crop_rel = rendered_crops[m_ord].relative_to(out_dir).as_posix()

        crop_status = "ok" if (src_crop_rel or ren_crop_rel) else "unavailable"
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
                rendered_crop_path=ren_crop_rel,
                crop_status=crop_status,  # type: ignore[arg-type]
                crop_note=crop_note if crop_status == "unavailable" else None,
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
