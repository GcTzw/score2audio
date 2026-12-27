"""Build a self-contained, zero-network offline HTML review & AI-patch approval panel."""
from __future__ import annotations

import base64
import hashlib
import html
import json
from pathlib import Path

from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import IssueBundleV1, ScorePatchV1
from score2audio.workspace import safe_child_path

MAX_CROP_IMAGE_BYTES = 10 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _resolve_crop_path(bundle_dir: Path, rel_path: str | None) -> Path | None:
    if not rel_path:
        return None
    resolved = safe_child_path(bundle_dir, rel_path)
    if resolved.suffix.lower() != ".png":
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"裁圖僅允許 PNG 檔案：{rel_path}")
    return resolved


def _img_data_uri(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    size = path.stat().st_size
    if size <= len(_PNG_SIGNATURE) or size > MAX_CROP_IMAGE_BYTES:
        return None
    raw = path.read_bytes()
    if not raw.startswith(_PNG_SIGNATURE):
        return None
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _safe_json_for_script(payload: dict) -> str:
    """Serialize JSON so it cannot break out of a <script> element or inject HTML comments."""
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("]]>", "]]\\>")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_offline_panel(
    *,
    bundle: IssueBundleV1,
    bundle_dir: Path,
    out_html: Path,
    proposed_patch: ScorePatchV1 | None = None,
    diff_report: dict | None = None,
) -> Path:
    """Render a standalone offline HTML panel with side-by-side crops and AI patch approve/reject UI."""
    resolved_bundle_dir = Path(bundle_dir).resolve()
    diff_by_measure: dict[int, dict] = {}
    if isinstance(diff_report, dict) and isinstance(diff_report.get("measures"), list):
        for entry in diff_report["measures"]:
            if isinstance(entry, dict) and isinstance(entry.get("measure_ordinal"), int):
                diff_by_measure[entry["measure_ordinal"]] = entry

    items_payload = []
    for item in bundle.items:
        src_path = _resolve_crop_path(resolved_bundle_dir, item.source_crop_path)
        prev_ren_path = _resolve_crop_path(resolved_bundle_dir, item.previous_rendered_crop_path)
        ren_path = _resolve_crop_path(resolved_bundle_dir, item.rendered_crop_path)
        items_payload.append(
            {
                "issueId": item.issue_id,
                "code": item.code,
                "severity": item.severity,
                "page": item.page,
                "measureOrdinal": item.measure_ordinal,
                "measureLabel": item.measure_label,
                "detail": item.detail,
                "sourceImage": _img_data_uri(src_path),
                "previousRenderedImage": _img_data_uri(prev_ren_path),
                "renderedImage": _img_data_uri(ren_path),
                "cropNote": item.crop_note,
                "context": item.context_summary,
                "allowedOps": item.allowed_ops,
                "measureDiff": diff_by_measure.get(item.measure_ordinal) if item.measure_ordinal else None,
            }
        )

    patch_payload = proposed_patch.model_dump(mode="json") if proposed_patch else None
    payload = {
        "jobId": bundle.job_id,
        "bindings": bundle.bindings.model_dump(mode="json"),
        "items": items_payload,
        "proposedPatch": patch_payload,
        "diffSummary": diff_report.get("summary") if isinstance(diff_report, dict) else None,
    }
    safe_json = _safe_json_for_script(payload)

    style_body = """
  :root { --bg:#f5f4ef; --card:#fff; --ink:#1f2421; --muted:#5c6661; --accent:#08776e; --warn:#b54708; --border:#d9ddd8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--bg); color:var(--ink); }
  header { background:#16302b; color:#fff; padding:14px 20px; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; }
  header h1 { margin:0; font-size:18px; }
  .layout { display:grid; grid-template-columns:320px 1fr; min-height:calc(100vh - 60px); }
  @media (max-width:860px) { .layout { grid-template-columns:1fr; } }
  aside { border-right:1px solid var(--border); background:#fbfbf8; padding:12px; overflow:auto; }
  main { padding:18px; overflow:auto; }
  .item-btn { width:100%; text-align:left; background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:8px; cursor:pointer; }
  .item-btn.active { border-color:var(--accent); box-shadow:0 0 0 2px rgba(8,119,110,.18); }
  .item-detail { font-size:12px; color:var(--muted); margin-top:4px; }
  .badge { display:inline-block; font-size:11px; padding:2px 7px; border-radius:999px; background:#e7f3f1; color:var(--accent); font-weight:600; margin-right:6px; }
  .badge.warn { background:#fef3c7; color:var(--warn); }
  .grid-2 { display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-top:12px; }
  .grid-3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:14px; margin-top:12px; }
  @media (max-width:860px) { .grid-2, .grid-3 { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px; margin-bottom:14px; }
  .card h2, .card h3 { margin-top:0; }
  .muted { color:var(--muted); }
  .crop-title { display:block; margin-bottom:6px; }
  img { max-width:100%; height:auto; border:1px solid var(--border); border-radius:6px; background:#fff; }
  .op-row { border:1px solid var(--border); border-radius:8px; padding:10px; margin:8px 0; display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }
  .op-evidence { font-size:13px; margin:4px 0; }
  .op-actions { display:flex; gap:6px; flex-shrink:0; }
  .btn { background:var(--accent); color:#fff; border:none; border-radius:7px; padding:8px 14px; font-weight:600; cursor:pointer; }
  .btn.secondary { background:#fff; color:var(--ink); border:1px solid var(--border); }
  pre { background:#f3f5f4; padding:10px; border-radius:6px; overflow:auto; font-size:12px; }
"""

    script_body = f"""
const DATA = {safe_json};
const decisions = Object.create(null);
if (DATA.proposedPatch && Array.isArray(DATA.proposedPatch.operations)) {{
  for (const op of DATA.proposedPatch.operations) {{
    if (op && typeof op.id === "string") {{
      decisions[op.id] = op.confidence >= 0.85 ? "approve" : "defer";
    }}
  }}
}}
let selectedIdx = 0;

function el(tag, className, text) {{
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}}

function isSafePngDataUri(value) {{
  return typeof value === "string" && value.startsWith("data:image/png;base64,");
}}

function renderList() {{
  const root = document.getElementById("issueList");
  root.replaceChildren();
  if (!Array.isArray(DATA.items) || !DATA.items.length) {{
    root.appendChild(el("p", "muted", "無疑點項目。"));
    return;
  }}
  DATA.items.forEach((it, idx) => {{
    const btn = el("button", "item-btn" + (idx === selectedIdx ? " active" : ""));
    btn.type = "button";
    const head = el("div");
    head.appendChild(el("span", "badge" + (it.severity === "blocker" ? " warn" : ""), it.code));
    head.appendChild(document.createTextNode(`第 ${{it.measureLabel}} 小節（p.${{it.page}}）`));
    btn.appendChild(head);
    btn.appendChild(el("div", "item-detail", it.detail));
    btn.addEventListener("click", () => {{
      selectedIdx = idx;
      renderList();
      renderDetail();
    }});
    root.appendChild(btn);
  }});
}}

function renderCropColumn(title, dataUri, fallbackText) {{
  const col = el("div");
  col.appendChild(el("strong", "crop-title", title));
  if (isSafePngDataUri(dataUri)) {{
    const img = el("img");
    img.src = dataUri;
    img.alt = title;
    col.appendChild(img);
  }} else {{
    col.appendChild(el("p", "muted", fallbackText));
  }}
  return col;
}}

function renderDetail() {{
  const pane = document.getElementById("detailPane");
  pane.replaceChildren();
  const it = Array.isArray(DATA.items) ? DATA.items[selectedIdx] : null;
  if (!it) {{
    pane.appendChild(el("div", "card", "請從左側選擇疑點。"));
    return;
  }}

  const infoCard = el("div", "card");
  infoCard.appendChild(el("h2", "", `${{it.issueId}} · ${{it.code}}（第 ${{it.measureLabel}} 小節）`));
  infoCard.appendChild(el("p", "", it.detail));
  const hasBefore = isSafePngDataUri(it.previousRenderedImage);
  const grid = el("div", hasBefore ? "grid-3" : "grid-2");
  grid.appendChild(renderCropColumn("原譜局部裁圖", it.sourceImage, it.cropNote || "未提供原譜裁圖"));
  if (hasBefore) {{
    grid.appendChild(renderCropColumn("修補前 MuseScore 渲染", it.previousRenderedImage, "未提供修補前裁圖"));
    grid.appendChild(renderCropColumn("修補後 MuseScore 渲染", it.renderedImage, "未提供修補後裁圖"));
  }} else {{
    grid.appendChild(renderCropColumn("MuseScore 辨識渲染", it.renderedImage, "未提供辨識渲染裁圖"));
  }}
  infoCard.appendChild(grid);
  pane.appendChild(infoCard);

  if (it.measureDiff) {{
    const diffCard = el("div", "card");
    diffCard.appendChild(el("h3", "", "修補前後音高與起音差異（Pitch / Onset Diff）"));
    diffCard.appendChild(el("pre", "", JSON.stringify(it.measureDiff, null, 2)));
    pane.appendChild(diffCard);
  }}

  const ops = (DATA.proposedPatch && Array.isArray(DATA.proposedPatch.operations) ? DATA.proposedPatch.operations : []).filter(
    o => o && (o.issue_id === it.issueId || (o.target && o.target.measure === it.measureOrdinal))
  );
  const patchCard = el("div", "card");
  patchCard.appendChild(el("h3", "", "AI 提議的受控補丁"));
  if (!ops.length) {{
    patchCard.appendChild(
      el("p", "muted", "此疑點目前沒有 AI 補丁建議。如需修改請以 MuseScore 另存為 inbox/confirmed.musicxml。")
    );
  }} else {{
    for (const op of ops) {{
      const state = decisions[op.id] || "defer";
      const row = el("div", "op-row");
      const body = el("div");
      const meta = el("div");
      meta.appendChild(el("strong", "", op.id));
      meta.appendChild(document.createTextNode(" · "));
      meta.appendChild(el("code", "", op.op));
      meta.appendChild(document.createTextNode(`（信心度 ${{(Number(op.confidence) * 100).toFixed(0)}}%）`));
      body.appendChild(meta);
      body.appendChild(el("div", "op-evidence", op.evidence));
      body.appendChild(el("pre", "", JSON.stringify({{target: op.target, before: op.before, after: op.after}}, null, 2)));
      row.appendChild(body);

      const actions = el("div", "op-actions");
      const approveBtn = el("button", "btn" + (state === "approve" ? "" : " secondary"), "核准");
      approveBtn.type = "button";
      approveBtn.addEventListener("click", () => {{
        decisions[op.id] = "approve";
        renderDetail();
      }});
      const rejectBtn = el("button", "btn" + (state === "reject" ? "" : " secondary"), "拒絕");
      rejectBtn.type = "button";
      rejectBtn.addEventListener("click", () => {{
        decisions[op.id] = "reject";
        renderDetail();
      }});
      actions.appendChild(approveBtn);
      actions.appendChild(rejectBtn);
      row.appendChild(actions);
      patchCard.appendChild(row);
    }}
  }}
  pane.appendChild(patchCard);
}}

document.getElementById("downloadBtn").addEventListener("click", () => {{
  const approvedOps = ((DATA.proposedPatch && DATA.proposedPatch.operations) || [])
    .filter(op => op && decisions[op.id] === "approve")
    .map(op => Object.assign({{}}, op, {{confidence: 1.0}}));
  const out = {{
    schema_version: "score2audio-patch-v1",
    job_id: DATA.jobId,
    author: {{kind: "hybrid", model: DATA.proposedPatch && DATA.proposedPatch.author ? DATA.proposedPatch.author.model : null, pass_name: "human_panel_review"}},
    bindings: DATA.bindings,
    operations: approvedOps,
    questions_for_human: []
  }};
  const blob = new Blob([JSON.stringify(out, null, 2)], {{type: "application/json"}});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "approved-patch.json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}});

renderList();
renderDetail();
"""

    style_hash = base64.b64encode(hashlib.sha256(style_body.encode("utf-8")).digest()).decode("ascii")
    script_hash = base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
    csp = (
        "default-src 'none'; "
        "img-src data:; "
        f"style-src 'sha256-{style_hash}'; "
        f"script-src 'sha256-{script_hash}'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none';"
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta http-equiv="Content-Security-Policy" content="{csp}" />
<title>Score2Audio v2 離線校譜與 AI 補丁審核</title>
<style>{style_body}</style>
</head>
<body>
<header>
  <div>
    <h1>Score2Audio v2 離線並排檢核與 AI 補丁審核</h1>
    <small>Job: {html.escape(bundle.job_id)} · 完全離線執行（零外部網路請求）</small>
  </div>
  <div>
    <button class="btn" id="downloadBtn" type="button">下載已核准補丁 (approved-patch.json)</button>
  </div>
</header>
<div class="layout">
  <aside id="issueList"></aside>
  <main id="detailPane"></main>
</div>
<script>{script_body}</script>
</body>
</html>
"""
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return out_html
