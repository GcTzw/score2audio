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
    watchTimer: null,
    lastWatchKey: null,
  };

  function clearWatchTimer() {
    if (state.watchTimer) {
      clearTimeout(state.watchTimer);
      state.watchTimer = null;
    }
  }

  async function copyTextToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "readonly");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    ta.remove();
    return ok;
  }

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
    clearWatchTimer();
    state.activeJobId = null;
    state.activeJob = null;
    state.lastWatchKey = null;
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

    // Watch panel
    renderWatchStatus(detail);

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
      const versionedAudioUrl = `${audioUrl}&v=${encodeURIComponent(String(m.version))}`;
      if (player.getAttribute("data-src-key") !== versionedAudioUrl) {
        player.setAttribute("data-src-key", versionedAudioUrl);
        player.src = versionedAudioUrl;
      }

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
      renderPlaybackEvidence(audioMeta, v);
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

    renderA2Comparison(detail);
  }

  function renderPlaybackEvidence(box, v) {
    box.replaceChildren();
    const failed = v.status === "playback_mismatch" || v.exit_code !== 0;
    const failures = v.midi_check?.failures || [];
    const level = v.evidence_level || v.status;
    const labels = {
      verified_oracle: "獨立 MIDI 驗收通過",
      human_verified: "人工確認來源＋獨立 MIDI 驗收通過",
      structure_verified: "結構檢核通過（非獨立驗收）",
      cross_checked: "跨辨識結構檢核（非獨立驗收）",
      preview_ready: "僅試聽，尚未獨立驗收",
    };
    const unavailable = Boolean(v.midi_error) || !v.midi_check || !v.midi_path;
    const trusted = !failed && !unavailable && !failures.length &&
      (level === "verified_oracle" || level === "human_verified");
    const caption = failed ? "驗收未通過，保留診斷試聽" :
      unavailable || failures.length ? labels.preview_ready : labels[level] || labels.preview_ready;
    box.appendChild(el("span", "badge " + (failed ? "blocker" : trusted ? "ok" : "warning"), caption));
    if (v.audio_check) {
      box.appendChild(el("span", "", `長度 ${v.audio_check.seconds}s · 峰值 ${v.audio_check.peakDb} dB（FFmpeg 聲音檢查）`));
    }
    if (v.error) box.appendChild(el("p", "muted", v.error));
    if (v.midi_error) {
      box.appendChild(el("p", "muted", `MIDI 證據不可用：${v.midi_error}`));
    } else if (!v.midi_check || !v.midi_path) {
      box.appendChild(el("p", "muted", "尚無可解析的 MIDI 播放證據。"));
    }
    if (failures.length) {
      box.appendChild(el("p", "muted", `MIDI 檢核失敗項目：${failures.length}`));
      for (const failure of failures.slice(0, 3)) {
        box.appendChild(el("p", "muted", `${failure.kind || "MIDI"}：${failure.detail || "請檢視驗收報告。"}`));
      }
    }
    box.appendChild(el("span", "muted", v.review_note || ""));
  }

  function renderWatchStatus(detail) {
    const w = detail.watch || {};
    const panel = document.getElementById("watchPanel");
    const badge = document.getElementById("watchStatusBadge");
    const stopBtn = document.getElementById("btnStopWatch");
    const detailEl = document.getElementById("watchStatusDetail");

    panel.classList.toggle("watching", Boolean(w.active));
    if (w.active) {
      badge.className = "badge ok";
      badge.textContent = `● 監聽中（已觸發 ${w.events_count || 0} 次）`;
      stopBtn.classList.remove("hidden");
    } else {
      badge.className = "badge";
      badge.textContent = "未監聽";
      stopBtn.classList.add("hidden");
    }

    const parts = [];
    if (w.edit_file_rel) parts.push(`監聽檔：${w.edit_file_rel}`);
    if (w.last_error) {
      parts.push(`錯誤：${w.last_error}`);
    } else if (w.last_event) {
      parts.push(`最新狀態：${w.last_event}`);
    }
    detailEl.textContent = parts.join(" · ");

    const watchKey = `${detail.job_id}:${detail.manifest.version}:${w.events_count || 0}:${w.last_error || ""}`;
    state.lastWatchKey = watchKey;

    clearWatchTimer();
    if (w.active) {
      scheduleWatchPoll(detail.job_id);
    }
  }

  function scheduleWatchPoll(jobId) {
    clearWatchTimer();
    state.watchTimer = setTimeout(async () => {
      if (state.activeJobId !== jobId) return;
      if (state.busy) {
        scheduleWatchPoll(jobId);
        return;
      }
      try {
        const latest = await apiGet(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (state.activeJobId !== jobId) return;
        const w = latest.watch || {};
        const nextKey = `${latest.job_id}:${latest.manifest.version}:${w.events_count || 0}:${w.last_error || ""}`;
        if (nextKey !== state.lastWatchKey) {
          await loadJobs();
          renderJobDetail(latest);
          if (w.last_error) {
            showToast(w.last_error, true);
          } else if (w.last_event) {
            showToast(w.last_event);
          }
          return;
        }
        if (w.active) {
          scheduleWatchPoll(jobId);
        } else {
          renderWatchStatus(latest);
        }
      } catch (_) {
        if (state.activeJobId === jobId) {
          scheduleWatchPoll(jobId);
        }
      }
    }, 2000);
  }

  function renderA2Comparison(detail) {
    const box = document.getElementById("a2Stage");
    box.replaceChildren();
    const v = detail.verification;
    const comp = v && v.audio_comparison;
    if (!comp) {
      box.classList.add("hidden");
      return;
    }

    const head = el("div", "a2-stage-head");
    head.appendChild(el("h4", "", "參考音訊聲學比對（A2 診斷報告）"));
    if (comp.status === "not_compared") {
      head.appendChild(el("span", "badge warning", "未執行比對"));
      box.appendChild(head);
      box.appendChild(el("p", "muted", comp.reason || "無法執行參考音訊比對（請確認已安裝 audio-review 選配套件）。"));
      box.classList.remove("hidden");
      return;
    }

    // Never promote unscoped aligned metrics to whole-track similarity.
    const whole = comp.similarity_scope === "whole_track_diagnostic" &&
      !comp.alignment_review_required ? comp.whole_track_similarity : null;
    const matched = comp.similarity_scope === "matched_sections_only" ?
      comp.alignment_coverage?.matched_only_metrics : null;
    const reviewReq = !whole;
    head.appendChild(
      el("span", "badge " + (reviewReq ? "warning" : "ok"), reviewReq ? "建議人工複檢" : "聲學對齊良好")
    );
    box.appendChild(head);

    const fmtPct = (x) => (typeof x === "number" ? `${(x * 100).toFixed(1)}%` : "-");
    const fmtSec = (x) => (typeof x === "number" ? `${x.toFixed(2)}s` : "-");
    const strip = el("div", "metric-strip");
    const metrics = whole || matched;
    const scopeLabel = whole ? "全曲診斷" : matched ? "僅匹配片段" : "不可評估";
    box.appendChild(el("p", "muted", whole
      ? "全曲特徵相似度僅供診斷，並非逐音正確率。"
      : "全曲相似度不可評估；若有分數，僅代表匹配片段，不能用來判定全曲正確率。"));
    const pairs = [
      [`和聲相似度（${scopeLabel}）`, fmtPct(metrics?.chroma_similarity)],
      [`音域音高相似度（${scopeLabel}）`, fmtPct(metrics?.pitch_energy_similarity)],
      ["參考檔有效覆蓋", fmtPct(comp.alignment_coverage?.reference?.supported_active_fraction)],
      ["候選檔有效覆蓋", fmtPct(comp.alignment_coverage?.candidate?.supported_active_fraction)],
      ["時間誤差 P95（診斷）", fmtSec(comp.timing_offset_abs_p95_sec)],
    ];
    for (const [label, val] of pairs) {
      const m = el("div", "metric-box");
      m.appendChild(el("div", "metric-label", label));
      m.appendChild(el("div", "metric-val", val));
      strip.appendChild(m);
    }
    box.appendChild(strip);

    const suspects = Array.isArray(v.suspect_measures_from_audio) ? v.suspect_measures_from_audio : [];
    const chipRow = el("div", "measure-chips");
    const localization = comp.candidate_measure_localization;
    if (localization && localization.status === "unavailable") {
      chipRow.appendChild(el("span", "muted", localization.reason || "無法可靠定位小節。"));
      for (const range of localization.candidate_ranges_sec || []) {
        chipRow.appendChild(el("span", "measure-chip", `${fmtSec(range[0])}–${fmtSec(range[1])}`));
      }
    } else if (localization && localization.status === "approximate_written_order" && suspects.length) {
      chipRow.appendChild(el("span", "muted", "A2 直行時間估算的可疑小節："));
      for (const mNum of suspects) {
        chipRow.appendChild(el("span", "measure-chip", `第 ${mNum} 小節`));
      }
      const btnRepack = el("button", "btn secondary sm", "針對這些小節補切雙邊裁圖");
      btnRepack.type = "button";
      btnRepack.addEventListener("click", () => handlePack(suspects, "audio_a2"));
      chipRow.appendChild(btnRepack);
    } else if (localization && localization.status === "no_suspect_ranges") {
      chipRow.appendChild(el("span", "muted", "未偵測到明顯的音域偏移或覆蓋缺口時間。"));
    } else {
      chipRow.appendChild(el("span", "muted", "舊版報告未確認小節定位，請重新執行 A2 比對。"));
    }
    box.appendChild(chipRow);

    if (Array.isArray(comp.warnings) && comp.warnings.length) {
      box.appendChild(el("p", "a2-warning-note", `提示：${comp.warnings[0]}`));
    }
    box.classList.remove("hidden");
  }

  async function selectJob(jobId) {
    try {
      clearWatchTimer();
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

  async function handlePack(extraMeasures = null, extraSource = "manual") {
    if (!state.activeJobId || state.busy) return;
    try {
      const payload = Array.isArray(extraMeasures) && extraMeasures.length
        ? { extra_suspect_measures: extraMeasures, extra_measure_source: extraSource }
        : {};
      const task = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/pack`, payload);
      const detail = await pollTask(task.task_id);
      await loadJobs();
      renderJobDetail(detail);
      if (Array.isArray(extraMeasures) && extraMeasures.length) {
        showToast(`已針對第 ${extraMeasures.join("、")} 小節補切雙邊裁圖！`);
        document.getElementById("cardAudit").scrollIntoView({ behavior: "smooth", block: "start" });
      } else {
        showToast("已產生雙邊裁圖、AI 檢核包與離線審核頁！");
      }
    } catch (err) {
      setBanner(false);
      showToast(`產生檢核包失敗：${err.message}`, true);
    }
  }

  async function fetchAiAssistant() {
    if (!state.activeJobId) return null;
    return apiGet(`/api/jobs/${encodeURIComponent(state.activeJobId)}/ai-assistant`);
  }

  async function handleCopyAiPrompt() {
    if (!state.activeJobId) return;
    try {
      const data = await fetchAiAssistant();
      if (!data) return;
      const copied = await copyTextToClipboard(data.prompt_text);
      if (copied) {
        const tip = data.has_zip
          ? "已複製 AI 審譜提示詞！請連同 ai-review-pack.zip 貼給您的訂閱 AI。"
          : "已複製 AI 審譜提示詞！（建議先於第 2 步下載 ai-review-pack.zip 一併附上）";
        showToast(tip);
      } else {
        showAiPromptModal(data);
      }
    } catch (err) {
      showToast(`產生提示詞失敗：${err.message}`, true);
    }
  }

  function showAiPromptModal(data) {
    const wrap = el("div");
    wrap.appendChild(
      el(
        "p",
        "muted",
        data.has_zip
          ? "將以下提示詞與第 2 步下載的 ai-review-pack.zip 一起貼給 ChatGPT / Claude / Gemini，再把回傳的 JSON 貼回第 3 步套用。"
          : "提示：尚未產生 ai-review-pack.zip，建議先於第 2 步點「產生雙邊裁圖與檢核包」下載後一併傳給 AI。"
      )
    );
    const ta = el("textarea", "prompt-preview");
    ta.readOnly = true;
    ta.value = data.prompt_text;
    wrap.appendChild(ta);
    const actions = el("div", "action-bar");
    const btnCopy = el("button", "btn primary", "複製全部提示詞");
    btnCopy.type = "button";
    btnCopy.addEventListener("click", async () => {
      const ok = await copyTextToClipboard(data.prompt_text);
      showToast(ok ? "已複製到剪貼簿！" : "請手動全選複製上方文字。", !ok);
    });
    actions.appendChild(btnCopy);
    wrap.appendChild(actions);
    openModal("訂閱 AI 審譜提示詞（已自動綁定現行 SHA-256）", wrap);
  }

  async function handlePreviewAiPrompt() {
    if (!state.activeJobId) return;
    try {
      const data = await fetchAiAssistant();
      if (data) showAiPromptModal(data);
    } catch (err) {
      showToast(`讀取提示詞失敗：${err.message}`, true);
    }
  }

  async function handleLoadPatchTemplate() {
    if (!state.activeJobId) return;
    try {
      const data = await fetchAiAssistant();
      if (!data) return;
      const textarea = document.getElementById("patchTextarea");
      textarea.value = JSON.stringify(data.patch_template, null, 2);
      textarea.focus();
      showToast("已帶入綁定現行 SHA-256 的空白補丁範本。");
    } catch (err) {
      showToast(`帶入範本失敗：${err.message}`, true);
    }
  }

  async function handleStartWatch(launchMuseScore) {
    if (!state.activeJobId || state.busy) return;
    try {
      const res = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/watch/start`, {
        launch_musescore: launchMuseScore,
        auto_render: document.getElementById("watchAutoRender").checked,
        format: document.getElementById("renderFormat").value,
        tempo: Number(document.getElementById("renderTempo").value),
        strict: false,
        min_confidence: Number(document.getElementById("minConfidence").value),
      });
      renderJobDetail(res.job);
      showToast(
        launchMuseScore
          ? "已開啟 MuseScore 並開始監聽存檔！修改後按 Ctrl+S 即自動更新。"
          : "已開始監聽 inbox/（支援 confirmed.musicxml 與 approved-patch.json）。"
      );
    } catch (err) {
      showToast(`啟動監聽失敗：${err.message}`, true);
    }
  }

  async function handleStopWatch() {
    if (!state.activeJobId) return;
    try {
      const res = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/watch/stop`, {});
      renderJobDetail(res.job);
      showToast("已停止自動存檔監聽。");
    } catch (err) {
      showToast(`停止監聽失敗：${err.message}`, true);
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
      const refAudioEl = document.getElementById("refAudioInput");
      let refAudioUploadId = null;
      if (refAudioEl && refAudioEl.files.length) {
        setBanner(true, "正在上傳本機參考音訊至工作站...");
        refAudioUploadId = (await apiUploadFile(refAudioEl.files[0])).upload_id;
      }
      const task = await apiPostJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/render`, {
        format: document.getElementById("renderFormat").value,
        tempo: Number(document.getElementById("renderTempo").value),
        strict: document.getElementById("renderStrict").checked,
        reference_audio_upload_id: refAudioUploadId,
      });
      const detail = await pollTask(task.task_id);
      await loadJobs();
      renderJobDetail(detail);
      if (detail.verification && detail.verification.exit_code === 0) {
        const v = detail.verification;
        const independent = v.status === "verified_oracle" && !v.midi_error &&
          v.midi_path && v.midi_check && !(v.midi_check.failures || []).length;
        if (refAudioUploadId && v.audio_comparison?.status !== "compared_not_certified") {
          showToast("音檔已產出，但參考音訊比對未完成，請查看報告。", true);
        } else {
          showToast(independent ? "獨立 MIDI 驗收通過，可立即試聽！" :
            "音檔已產出，請查看證據層級及診斷後試聽。");
        }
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
  document.getElementById("btnPack").addEventListener("click", () => handlePack(null));
  document.getElementById("btnCopyAiPrompt").addEventListener("click", handleCopyAiPrompt);
  document.getElementById("btnPreviewAiPrompt").addEventListener("click", handlePreviewAiPrompt);
  document.getElementById("btnLoadPatchTemplate").addEventListener("click", handleLoadPatchTemplate);
  document.getElementById("btnOpenMuseScoreWatch").addEventListener("click", () => handleStartWatch(true));
  document.getElementById("btnWatchOnly").addEventListener("click", () => handleStartWatch(false));
  document.getElementById("btnStopWatch").addEventListener("click", handleStopWatch);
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
  const refAudioEl = document.getElementById("refAudioInput");
  const clearRefBtn = document.getElementById("btnClearRefAudio");
  refAudioEl.addEventListener("change", () => {
    clearRefBtn.classList.toggle("hidden", !refAudioEl.files.length);
  });
  clearRefBtn.addEventListener("click", () => {
    refAudioEl.value = "";
    clearRefBtn.classList.add("hidden");
  });

  // Initial load
  loadDoctor(false);
  loadJobs();
})();
