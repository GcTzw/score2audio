/* Score2Audio v2 Studio GUI — Pure DOM API frontend (zero innerHTML, CSRF-protected) */
(() => {
  "use strict";

  const tokenMeta = document.querySelector('meta[name="s2a-token"]');
  const SESSION_TOKEN = tokenMeta ? tokenMeta.getAttribute("content") || "" : "";

  const state = {
    jobs: [],
    activeJobId: null,
    activeJob: null,
    selectedMainFile: null,
    doctor: null,
    busy: false,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showToast(msg, isError = false) {
    const stack = document.getElementById("toastStack");
    const item = el("div", "toast" + (isError ? " error" : ""), msg);
    stack.appendChild(item);
    setTimeout(() => item.remove(), 4200);
  }

  function setBanner(visible, text = "") {
    const banner = document.getElementById("taskBanner");
    const label = document.getElementById("taskBannerText");
    state.busy = visible;
    label.textContent = text;
    banner.classList.toggle("hidden", !visible);
  }

  async function apiGet(url) {
    const res = await fetch(url, { credentials: "same-origin" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiPostJson(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Score2Audio-Token": SESSION_TOKEN,
      },
      body: JSON.stringify(payload || {}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiUploadFile(file) {
    const res = await fetch("/api/upload", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "X-Score2Audio-Token": SESSION_TOKEN,
        "X-Filename": encodeURIComponent(file.name),
      },
      body: file,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function pollTask(taskId) {
    while (true) {
      const task = await apiGet(`/api/tasks/${encodeURIComponent(taskId)}`);
      setBanner(true, task.message || "處理中...");
      if (task.status === "done") {
        setBanner(false);
        return task.result;
      }
      if (task.status === "error") {
        setBanner(false);
        throw new Error(task.error || "任務失敗");
      }
      await new Promise((r) => setTimeout(r, 600));
    }
  }

  function openModal(title, contentNode) {
    document.getElementById("modalTitle").textContent = title;
    const body = document.getElementById("modalBody");
    body.replaceChildren(contentNode);
    document.getElementById("modalBackdrop").classList.remove("hidden");
  }

  function closeModal() {
    document.getElementById("modalBackdrop").classList.add("hidden");
  }

  function renderEngineBar(doc) {
    const bar = document.getElementById("engineBar");
    bar.replaceChildren();
    if (!doc || !doc.tools) return;
    for (const key of ["audiveris", "musescore", "ffmpeg"]) {
      const info = doc.tools[key];
      if (!info) continue;
      const chip = el("span", "engine-chip" + (info.found ? "" : " missing"));
      chip.appendChild(el("span", "dot"));
      const label = key === "musescore" ? "MuseScore 4" : (key === "audiveris" ? "Audiveris" : "FFmpeg");
      chip.appendChild(document.createTextNode(label));
      chip.title = info.found ? (info.path || "已安裝") : (info.install_hint || "未安裝");
      bar.appendChild(chip);
    }
  }

  async function loadDoctor(refresh = false) {
    try {
      const doc = await apiGet("/api/doctor" + (refresh ? "?refresh=1" : ""));
      state.doctor = doc;
      renderEngineBar(doc);
      return doc;
    } catch (err) {
      showToast(`環境檢查失敗：${err.message}`, true);
      return null;
    }
  }

  function renderJobList() {
    const list = document.getElementById("jobList");
    list.replaceChildren();
    if (!state.jobs.length) {
      list.appendChild(el("p", "muted", "尚無工作紀錄，請點選上方按鈕匯入樂譜。"));
      return;
    }
    for (const job of state.jobs) {
      const btn = el("button", "job-item" + (job.job_id === state.activeJobId ? " active" : ""));
      btn.type = "button";
      btn.appendChild(el("div", "job-item-title", job.source_name || job.job_id));
      const meta = el("div", "job-item-meta");
      meta.appendChild(el("span", "badge " + job.state, job.state));
      meta.appendChild(el("span", "", `v${String(job.version).padStart(3, "0")}`));
      btn.appendChild(meta);
      btn.addEventListener("click", () => selectJob(job.job_id));
      list.appendChild(btn);
    }
  }

  async function loadJobs() {
    try {
      const data = await apiGet("/api/jobs");
      state.jobs = data.jobs || [];
      document.getElementById("workspaceFoot").textContent = `工作目錄：${data.workspace_root || ""}`;
      renderJobList();
    } catch (err) {
      showToast(`載入工作列表失敗：${err.message}`, true);
    }
  }

  function showIngestView() {
    state.activeJobId = null;
    state.activeJob = null;
    document.getElementById("viewIngest").classList.remove("hidden");
    document.getElementById("viewJob").classList.add("hidden");
    renderJobList();
  }

  function updateStepper(detail) {
    const m = detail.manifest;
    const stepMap = {
      INGESTED: 1,
      AUDITED: 2,
      BUNDLED: 2,
      PATCH_PROPOSED: 3,
      PATCH_VALIDATED: 3,
      SEMANTIC_REVIEWED: 3,
      NEEDS_HUMAN_REVIEW: 2,
      BLOCKED: 2,
      RENDERED: 4,
      VERIFIED: 4,
    };
    const activeStep = stepMap[m.state] || 1;
    const items = document.querySelectorAll("#jobStepper li");
    items.forEach((li) => {
      const n = Number(li.getAttribute("data-step"));
      li.classList.remove("done", "current");
      if (n < activeStep || (activeStep === 4 && n === 4 && detail.verification && detail.verification.exit_code === 0)) {
        li.classList.add("done");
      } else if (n === activeStep) {
        li.classList.add("current");
      }
    });
  }

  function renderJobDetail(detail) {
    state.activeJobId = detail.job_id;
    state.activeJob = detail;
    document.getElementById("viewIngest").classList.add("hidden");
    document.getElementById("viewJob").classList.remove("hidden");
    renderJobList();

    const m = detail.manifest;
    const srcName = (m.source_input || "").split(/[\\/]/).pop() || detail.job_id;
    document.getElementById("jobTitle").textContent = srcName;
    document.getElementById("jobMeta").textContent =
      `Job: ${detail.job_id} · 版本 v${String(m.version).padStart(3, "0")} · SHA ${(m.active_sha256 || "").slice(0, 12)}`;

    const stateTag = document.getElementById("jobStateTag");
    stateTag.textContent = m.state;
    stateTag.className = "state-tag " + m.state;
    updateStepper(detail);

    // Audit & Bundle
    const audit = detail.audit;
    const metrics = document.getElementById("auditMetrics");
    metrics.replaceChildren();
    const issueList = document.getElementById("issueList");
    issueList.replaceChildren();

    const zipLink = document.getElementById("linkDownloadZip");
    const panelLink = document.getElementById("linkOpenPanel");
    if (detail.zip_path) {
      zipLink.href = `/api/jobs/${encodeURIComponent(detail.job_id)}/file?path=${encodeURIComponent(detail.zip_path)}&download=1`;
      zipLink.classList.remove("hidden");
    } else {
      zipLink.classList.add("hidden");
    }
    if (detail.panel_path) {
      panelLink.href = `/api/jobs/${encodeURIComponent(detail.job_id)}/file?path=${encodeURIComponent(detail.panel_path)}`;
      panelLink.classList.remove("hidden");
    } else {
      panelLink.classList.add("hidden");
    }

    if (audit) {
      const totalQ = audit.quality_issue_count || 0;
      document.getElementById("auditSummaryText").textContent =
        totalQ === 0
          ? "確定性稽核通過，無阻斷性辨識疑點，可直接進入渲染或語意複核。"
          : `共檢出 ${totalQ} 項辨識疑點；建議產生雙邊裁圖並以 AI 補丁或人工修正。`;

      const metricPairs = [
        ["總小節數", String(audit.measure_count)],
        ["品質疑點", String(totalQ)],
        ["連音建議", String((audit.rhythm_advisories || []).length)],
        ["原譜對照", audit.reference_compared ? "已比對" : "未提供"],
      ];
      for (const [k, v] of metricPairs) {
        const box = el("div", "metric-box");
        box.appendChild(el("div", "metric-label", k));
        box.appendChild(el("div", "metric-val", v));
        metrics.appendChild(box);
      }

      const cropMap = new Map();
      if (detail.bundle && Array.isArray(detail.bundle.items) && detail.bundle_dir) {
        for (const bi of detail.bundle.items) {
          cropMap.set(bi.issue_id, bi);
        }
      }

      const allIssues = [...(audit.quality_issues || []), ...(audit.rhythm_advisories || [])];
      if (!allIssues.length) {
        issueList.appendChild(el("div", "result-box ok", "沒有發現結構、八度或音頭數疑點。"));
      } else {
        for (const iss of allIssues) {
          const row = el("div", "issue-row");
          const head = el("div", "issue-head");
          head.appendChild(el("span", "badge " + iss.severity, iss.code));
          head.appendChild(el("span", "", `${iss.issue_id || ""} · 第 ${iss.measure} 小節（p.${iss.page}）`));
          row.appendChild(head);
          row.appendChild(el("div", "issue-detail", iss.detail));

          const bItem = cropMap.get(iss.issue_id);
          if (bItem && (bItem.source_crop_path || bItem.rendered_crop_path)) {
            const pair = el("div", "crop-pair");
            const makeFigure = (title, rel) => {
              const fig = el("figure", "crop-frame");
              fig.appendChild(el("figcaption", "", title));
              if (rel) {
                const fullRel = `${detail.bundle_dir}/${rel}`;
                const imgUrl = `/api/jobs/${encodeURIComponent(detail.job_id)}/file?path=${encodeURIComponent(fullRel)}`;
                const img = el("img");
                img.src = imgUrl;
                img.alt = title;
                img.addEventListener("click", () => {
                  const big = el("img");
                  big.src = imgUrl;
                  big.alt = title;
                  openModal(`${iss.issue_id} · ${title}`, big);
                });
                fig.appendChild(img);
              } else {
                fig.appendChild(el("p", "muted", "未提供裁圖"));
              }
              return fig;
            };
            pair.appendChild(makeFigure("原譜局部裁圖", bItem.source_crop_path));
            pair.appendChild(makeFigure("MuseScore 辨識渲染", bItem.rendered_crop_path));
            row.appendChild(pair);
          }
          issueList.appendChild(row);
        }
      }
    } else {
      document.getElementById("auditSummaryText").textContent = "尚未執行稽核。";
    }

    // Semantics
    const semBox = document.getElementById("semanticsBox");
    if (detail.semantics) {
      semBox.replaceChildren();
      const s = detail.semantics;
      semBox.appendChild(
        el(
          "div",
          "",
          `演奏語意摘要：速度記號 ${(s.tempo_marks || []).length} 處 · 反覆/跳段 ${(s.repeats_and_endings || []).length} 處 · 力度 ${(s.dynamics || []).length} 處 · 踏板 ${(s.pedals || []).length} 處 · 八度 ${(s.octave_shifts || []).length} 處 · 歌詞誤判疑慮 ${(s.dynamic_like_lyrics || []).length} 處 · 隱藏力度覆寫 ${(s.unprinted_dynamic_overrides || []).length} 處`
        )
      );
      semBox.classList.remove("hidden");
    } else {
      semBox.classList.add("hidden");
    }

    // Verification & Audio player
    const audioStage = document.getElementById("audioStage");
    const renderBox = document.getElementById("renderResultBox");
    const v = detail.verification;
    if (v && v.audio_path) {
      const audioUrl = `/api/jobs/${encodeURIComponent(detail.job_id)}/file?path=${encodeURIComponent(v.audio_path)}`;
      const player = document.getElementById("audioPlayer");
      player.src = audioUrl;

      const dlAudio = document.getElementById("linkDownloadAudio");
      dlAudio.href = `${audioUrl}&download=1`;

      const dlMidi = document.getElementById("linkDownloadMidi");
      if (v.midi_path) {
        dlMidi.href = `/api/jobs/${encodeURIComponent(detail.job_id)}/file?path=${encodeURIComponent(v.midi_path)}&download=1`;
        dlMidi.classList.remove("hidden");
      } else {
        dlMidi.classList.add("hidden");
      }

      const audioMeta = document.getElementById("audioMeta");
      audioMeta.replaceChildren();
      audioMeta.appendChild(el("span", "badge ok", v.status));
      if (v.audio_check) {
        audioMeta.appendChild(
          el("span", "", `長度 ${v.audio_check.seconds}s · 峰值 ${v.audio_check.peakDb} dB（FFmpeg 驗證通過）`)
        );
      }
      audioMeta.appendChild(el("span", "muted", v.review_note || ""));
      audioStage.classList.remove("hidden");
      renderBox.classList.add("hidden");
    } else if (v && v.error) {
      audioStage.classList.add("hidden");
      renderBox.className = "result-box error";
      renderBox.textContent = `[${v.status}] ${v.error}`;
      renderBox.classList.remove("hidden");
    } else {
      audioStage.classList.add("hidden");
      renderBox.classList.add("hidden");
    }
  }

  async function selectJob(jobId) {
    try {
      const detail = await apiGet(`/api/jobs/${encodeURIComponent(jobId)}`);
      renderJobDetail(detail);
    } catch (err) {
      showToast(`讀取工作失敗：${err.message}`, true);
    }
  }

  // Dropzone wiring
  function setupDropzone() {
    const dz = document.getElementById("mainDropzone");
    const input = document.getElementById("mainFileInput");
    const chip = document.getElementById("mainFileChip");
    const startBtn = document.getElementById("btnStartIngest");

    const pickFile = (file) => {
      if (!file) return;
      state.selectedMainFile = file;
      const kb = (file.size / 1024).toFixed(1);
      chip.textContent = `${file.name}（${kb} KiB）`;
      chip.classList.remove("hidden");
      startBtn.disabled = false;
    };

    dz.addEventListener("click", () => input.click());
    dz.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        input.click();
      }
    });
    input.addEventListener("change", () => pickFile(input.files[0]));
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      if (e.dataTransfer && e.dataTransfer.files.length) {
        pickFile(e.dataTransfer.files[0]);
      }
    });
  }

  // Action handlers
  async function handleStartIngest() {
    if (!state.selectedMainFile || state.busy) return;
    try {
      setBanner(true, "正在上傳樂譜檔案至本機工作站...");
      const mainUp = await apiUploadFile(state.selectedMainFile);

      const srcPdfEl = document.getElementById("sourcePdfInput");
      const refJsonEl = document.getElementById("refJsonInput");
      let sourcePdfId = null;
      let refJsonId = null;
      if (srcPdfEl.files.length) {
        sourcePdfId = (await apiUploadFile(srcPdfEl.files[0])).upload_id;
      }
      if (refJsonEl.files.length) {
        refJsonId = (await apiUploadFile(refJsonEl.files[0])).upload_id;
      }

      const task = await apiPostJson("/api/jobs/ingest", {
        upload_id: mainUp.upload_id,
        source_pdf_upload_id: sourcePdfId,
        reference_upload_id: refJsonId,
        omr_engine: document.getElementById("omrEngine").value,
        pdf_dpi: Number(document.getElementById("pdfDpi").value),
        auto_vector_ref: document.getElementById("autoVectorRef").checked,
      });
      const detail = await pollTask(task.task_id);
      await loadJobs();
      renderJobDetail(detail);
      showToast("匯入與確定性稽核完成！");
    } catch (err) {
      setBanner(false);
      showToast(`匯入失敗：${err.message}`, true);
    }
  }

  async function handlePack() {
    if (!state.activeJobId || state.busy) return;
    try {
      const task = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/pack`, {});
      const detail = await pollTask(task.task_id);
      await loadJobs();
      renderJobDetail(detail);
      showToast("已產生雙邊裁圖、AI 檢核包與離線審核頁！");
    } catch (err) {
      setBanner(false);
      showToast(`產生檢核包失敗：${err.message}`, true);
    }
  }

  async function handleApplyPatch() {
    if (!state.activeJobId || state.busy) return;
    const fileInput = document.getElementById("patchFileInput");
    const textarea = document.getElementById("patchTextarea");
    const resultBox = document.getElementById("patchResultBox");
    try {
      let uploadId = null;
      if (fileInput.files.length) {
        uploadId = (await apiUploadFile(fileInput.files[0])).upload_id;
      }
      const res = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/apply-patch`, {
        upload_id: uploadId,
        patch_text: uploadId ? null : textarea.value,
        min_confidence: Number(document.getElementById("minConfidence").value),
        require_human: document.getElementById("requireHuman").checked,
      });
      const rep = res.apply_report;
      resultBox.classList.remove("hidden", "ok", "error");
      if (rep.status === "applied") {
        resultBox.classList.add("ok");
        resultBox.textContent = `補丁套用成功！已套用 ${(rep.applied_operation_ids || []).length} 項，待人工覆核 ${(rep.deferred_operation_ids || []).length} 項。`;
        textarea.value = "";
        fileInput.value = "";
      } else if (rep.status === "deferred_to_human") {
        resultBox.textContent = `全部 ${(rep.deferred_operation_ids || []).length} 項補丁已暫緩交由人工覆核。`;
      } else {
        resultBox.classList.add("error");
        resultBox.textContent = `補丁被把關拒絕：${(rep.errors || []).join("；")}`;
      }
      await loadJobs();
      renderJobDetail(res.job);
    } catch (err) {
      resultBox.className = "result-box error";
      resultBox.textContent = `補丁套用錯誤：${err.message}`;
      resultBox.classList.remove("hidden");
    }
  }

  async function handleSemantics() {
    if (!state.activeJobId || state.busy) return;
    try {
      const res = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/semantics`, {});
      renderJobDetail(res.job);
      showToast("已更新演奏語意摘要。");
    } catch (err) {
      showToast(`語意摘要失敗：${err.message}`, true);
    }
  }

  async function handleRender() {
    if (!state.activeJobId || state.busy) return;
    try {
      const task = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/render`, {
        format: document.getElementById("renderFormat").value,
        tempo: Number(document.getElementById("renderTempo").value),
        strict: document.getElementById("renderStrict").checked,
      });
      const detail = await pollTask(task.task_id);
      await loadJobs();
      renderJobDetail(detail);
      if (detail.verification && detail.verification.exit_code === 0) {
        showToast("音檔渲染與驗證完成，可立即試聽！");
      } else {
        showToast("渲染未通過嚴格把關，請查看下方說明。", true);
      }
    } catch (err) {
      setBanner(false);
      showToast(`渲染失敗：${err.message}`, true);
    }
  }

  async function handleOpenDoctor() {
    const doc = await loadDoctor(true);
    if (!doc) return;
    const wrap = el("div");
    wrap.appendChild(
      el("p", "muted", `Score2Audio ${doc.app_version} · ${doc.os_name} (${doc.arch}) · Python ${doc.python_version}`)
    );
    const tbl = el("table", "diag-table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of ["工具", "狀態", "路徑／安裝建議"]) hr.appendChild(el("th", "", h));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el("tbody");
    for (const [name, st] of Object.entries(doc.tools || {})) {
      const tr = el("tr");
      tr.appendChild(el("td", "mono", name));
      tr.appendChild(el("td", "", st.found ? "已就緒" : "未安裝"));
      tr.appendChild(el("td", "mono", st.found ? (st.path || "") : (st.install_hint || "")));
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
    openModal("本機環境診斷（score2audio doctor）", wrap);
  }

  async function handleRunSelftest() {
    if (state.busy) return;
    try {
      const task = await apiPostJson("/api/selftest", { include_omr: false });
      const rep = await pollTask(task.task_id);
      const wrap = el("div");
      wrap.appendChild(el("p", "", `總結狀態：${String(rep.overall || "").toUpperCase()}`));
      const tbl = el("table", "diag-table");
      const tbody = el("tbody");
      for (const chk of rep.checks || []) {
        const tr = el("tr");
        tr.appendChild(el("td", "mono", chk.name));
        tr.appendChild(el("td", "", `${chk.status.toUpperCase()} (${chk.elapsed_sec}s)`));
        tr.appendChild(el("td", "", chk.detail));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      wrap.appendChild(tbl);
      openModal("實機跨平台自測結果（SelfTest）", wrap);
    } catch (err) {
      setBanner(false);
      showToast(`自測執行失敗：${err.message}`, true);
    }
  }

  // Wire events
  setupDropzone();
  document.getElementById("btnNewJob").addEventListener("click", showIngestView);
  document.getElementById("btnStartIngest").addEventListener("click", handleStartIngest);
  document.getElementById("btnPack").addEventListener("click", handlePack);
  document.getElementById("btnApplyPatch").addEventListener("click", handleApplyPatch);
  document.getElementById("btnSemantics").addEventListener("click", handleSemantics);
  document.getElementById("btnRender").addEventListener("click", handleRender);
  document.getElementById("btnDoctor").addEventListener("click", handleOpenDoctor);
  document.getElementById("btnSelftest").addEventListener("click", handleRunSelftest);
  document.getElementById("btnCloseModal").addEventListener("click", closeModal);
  document.getElementById("modalBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "modalBackdrop") closeModal();
  });
  document.getElementById("minConfidence").addEventListener("input", (e) => {
    document.getElementById("confValue").textContent = Number(e.target.value).toFixed(2);
  });

  // Initial load
  loadDoctor(false);
  loadJobs();
})();
