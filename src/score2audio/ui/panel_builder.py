"""Build a self-contained, zero-network offline HTML review & AI-patch approval panel."""
from __future__ import annotations

import base64
import html
import json
from pathlib import Path

from score2audio.models import IssueBundleV1, ScorePatchV1


def _img_data_uri(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    raw = path.read_bytes()
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def build_offline_panel(
    *,
    bundle: IssueBundleV1,
    bundle_dir: Path,
    out_html: Path,
    proposed_patch: ScorePatchV1 | None = None,
) -> Path:
    """Render a standalone offline HTML panel with side-by-side crops and AI patch approve/reject UI."""
    items_payload = []
    for item in bundle.items:
        src_path = (bundle_dir / item.source_crop_path) if item.source_crop_path else None
        ren_path = (bundle_dir / item.rendered_crop_path) if item.rendered_crop_path else None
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
                "renderedImage": _img_data_uri(ren_path),
                "cropNote": item.crop_note,
                "context": item.context_summary,
                "allowedOps": item.allowed_ops,
            }
        )

    patch_payload = proposed_patch.model_dump(mode="json") if proposed_patch else None
    payload = {
        "jobId": bundle.job_id,
        "bindings": bundle.bindings.model_dump(mode="json"),
        "items": items_payload,
        "proposedPatch": patch_payload,
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    doc = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline';" />
<title>Score2Audio v2 離線校譜與 AI 補丁審核</title>
<style>
  :root {{ --bg:#f5f4ef; --card:#fff; --ink:#1f2421; --muted:#5c6661; --accent:#08776e; --warn:#b54708; --border:#d9ddd8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--bg); color:var(--ink); }}
  header {{ background:#16302b; color:#fff; padding:14px 20px; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; }}
  header h1 {{ margin:0; font-size:18px; }}
  .layout {{ display:grid; grid-template-columns:320px 1fr; min-height:calc(100vh - 60px); }}
  @media (max-width:860px) {{ .layout {{ grid-template-columns:1fr; }} }}
  aside {{ border-right:1px solid var(--border); background:#fbfbf8; padding:12px; overflow:auto; }}
  main {{ padding:18px; overflow:auto; }}
  .item-btn {{ width:100%; text-align:left; background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:8px; cursor:pointer; }}
  .item-btn.active {{ border-color:var(--accent); box-shadow:0 0 0 2px rgba(8,119,110,.18); }}
  .badge {{ display:inline-block; font-size:11px; padding:2px 7px; border-radius:999px; background:#e7f3f1; color:var(--accent); font-weight:600; }}
  .badge.warn {{ background:#fef3c7; color:var(--warn); }}
  .grid-2 {{ display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-top:12px; }}
  @media (max-width:860px) {{ .grid-2 {{ grid-template-columns:1fr; }} }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px; margin-bottom:14px; }}
  img {{ max-width:100%; height:auto; border:1px solid var(--border); border-radius:6px; background:#fff; }}
  .op-row {{ border:1px solid var(--border); border-radius:8px; padding:10px; margin:8px 0; display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }}
  .btn {{ background:var(--accent); color:#fff; border:none; border-radius:7px; padding:8px 14px; font-weight:600; cursor:pointer; }}
  .btn.secondary {{ background:#fff; color:var(--ink); border:1px solid var(--border); }}
  pre {{ background:#f3f5f4; padding:10px; border-radius:6px; overflow:auto; font-size:12px; }}
</style>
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
<script>
const DATA = {safe_json};
const decisions = {{}};
if (DATA.proposedPatch && Array.isArray(DATA.proposedPatch.operations)) {{
  for (const op of DATA.proposedPatch.operations) {{
    decisions[op.id] = op.confidence >= 0.85 ? "approve" : "defer";
  }}
}}
let selectedIdx = 0;

function renderList() {{
  const root = document.getElementById("issueList");
  root.innerHTML = "";
  if (!DATA.items.length) {{
    root.innerHTML = "<p>無疑點項目。</p>";
    return;
  }}
  DATA.items.forEach((it, idx) => {{
    const btn = document.createElement("button");
    btn.className = "item-btn" + (idx === selectedIdx ? " active" : "");
    btn.innerHTML = `<div><span class="badge ${{it.severity === "blocker" ? "warn" : ""}}">${{it.code}}</span> 第 ${{it.measureLabel}} 小節（p.${{it.page}}）</div><div style="font-size:12px;color:#5c6661;margin-top:4px;">${{it.detail}}</div>`;
    btn.onclick = () => {{ selectedIdx = idx; renderList(); renderDetail(); }};
    root.appendChild(btn);
  }});
}}

function renderDetail() {{
  const pane = document.getElementById("detailPane");
  const it = DATA.items[selectedIdx];
  if (!it) {{ pane.innerHTML = "<div class='card'>請從左側選擇疑點。</div>"; return; }}
  const ops = (DATA.proposedPatch && DATA.proposedPatch.operations || []).filter(
    o => o.issue_id === it.issueId || (o.target && o.target.measure === it.measureOrdinal)
  );
  let htmlOut = `<div class="card">
    <h2 style="margin-top:0;">${{it.issueId}} · ${{it.code}}（第 ${{it.measureLabel}} 小節）</h2>
    <p>${{it.detail}}</p>
    <div class="grid-2">
      <div><strong>原譜局部裁圖</strong><br/>${{it.sourceImage ? `<img src="${{it.sourceImage}}" alt="原譜裁圖"/>` : `<p style="color:#5c6661;">${{it.cropNote || "未提供原譜裁圖"}}</p>`}}</div>
      <div><strong>MuseScore 辨識渲染</strong><br/>${{it.renderedImage ? `<img src="${{it.renderedImage}}" alt="辨識渲染"/>` : `<p style="color:#5c6661;">未提供辨識渲染裁圖</p>`}}</div>
    </div>
  </div>`;

  htmlOut += `<div class="card"><h3 style="margin-top:0;">AI 提議的受控補丁</h3>`;
  if (!ops.length) {{
    htmlOut += `<p style="color:#5c6661;">此疑點目前沒有 AI 補丁建議。如需修改請以 MuseScore 另存為 inbox/confirmed.musicxml。</p>`;
  }} else {{
    for (const op of ops) {{
      const state = decisions[op.id] || "defer";
      htmlOut += `<div class="op-row">
        <div>
          <strong>${{op.id}}</strong> · <code>${{op.op}}</code>（信心度 ${{(op.confidence * 100).toFixed(0)}}%）
          <div style="font-size:13px;margin:4px 0;">${{op.evidence}}</div>
          <pre>${{JSON.stringify({{target: op.target, before: op.before, after: op.after}}, null, 2)}}</pre>
        </div>
        <div>
          <button class="btn ${{state === "approve" ? "" : "secondary"}}" onclick="setDecision('${{op.id}}','approve')">核准</button>
          <button class="btn ${{state === "reject" ? "" : "secondary"}}" onclick="setDecision('${{op.id}}','reject')">拒絕</button>
        </div>
      </div>`;
    }}
  }}
  htmlOut += `</div>`;
  pane.innerHTML = htmlOut;
}}

window.setDecision = function(opId, val) {{
  decisions[opId] = val;
  renderDetail();
}};

document.getElementById("downloadBtn").onclick = () => {{
  const approvedOps = ((DATA.proposedPatch && DATA.proposedPatch.operations) || [])
    .filter(op => decisions[op.id] === "approve")
    .map(op => Object.assign({{}}, op, {{confidence: 1.0}}));
  const out = {{
    schema_version: "score2audio-patch-v1",
    job_id: DATA.jobId,
    author: {{kind: "hybrid", model: DATA.proposedPatch ? DATA.proposedPatch.author.model : null, pass_name: "human_panel_review"}},
    bindings: DATA.bindings,
    operations: approvedOps,
    questions_for_human: []
  }};
  const blob = new Blob([JSON.stringify(out, null, 2)], {{type: "application/json"}});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "approved-patch.json";
  a.click();
}};

renderList();
renderDetail();
</script>
</body>
</html>
"""
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return out_html
