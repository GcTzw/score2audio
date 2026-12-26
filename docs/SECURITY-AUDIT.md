# Score2Audio v2 資安檢測與修補報告

- **受測版本**：`score2audio` 2.0.0a1（基準 commit `4dc457b`）
- **檢測範圍**：`src/score2audio/**` 全部模組、`pyproject.toml`、`.github/workflows/ci.yml`、`skills/score2audio/references/patch-schema.json`
- **檢測方式**：全原始碼人工白箱稽核（OWASP / CWE 常見弱點：XSS、路徑穿越、命令注入、XXE/XML 炸彈、Zip 炸彈、DoS、MCP 權限邊界、供應鏈與 CI 權限）＋ 自動化安全回歸測試（`tests/test_security.py`）＋ CI SAST/SCA（Bandit + pip-audit）

---

## 一、總覽摘要

| 嚴重度 | 發現數 | 已修補 | 說明 |
| :--- | :---: | :---: | :--- |
| **高 (High)** | 3 | 3 | 離線 HTML 面板 DOM XSS、任意本機讀檔／路徑穿越、Windows `.bat/.cmd` 命令注入（BatBadBut） |
| **中 (Medium)** | 4 | 4 | XML 全文 DTD/ENTITY 檢查與原始 `ET.parse`、MXL 解壓炸彈與路徑穿越、MCP 無路徑邊界與未限流 JSON、模型／補丁／MIDI 邊界驗證 |
| **低 (Low)** | 2 | 2 | 依賴版本 CVE 下限（Pillow）、CI 最小權限與自動化資安掃描 |

---

## 二、詳細弱點與修補清單

### [HIGH-1] 離線 HTML 審核面板 DOM XSS 與 `unsafe-inline` CSP（CWE-79）
- **位置**：`src/score2audio/ui/panel_builder.py`
- **成因**：
  1. `renderList()` 與 `renderDetail()` 以 `innerHTML` 搭配 template literal 直接插入未跳脫的 `it.detail`、`it.code`、`it.cropNote`、`op.id`、`op.evidence`、`JSON.stringify(...)`。
  2. 使用行內事件 `onclick="setDecision('${op.id}','approve')"`，惡意或受 Prompt Injection 汙染的補丁/問題描述可直接注入任意 JavaScript。
  3. `<meta http-equiv="Content-Security-Policy">` 原先設定 `script-src 'unsafe-inline'`，使注入腳本可被瀏覽器執行。
- **修補措施**：
  1. 全面改用純 DOM API（`document.createElement`、`.textContent`、`addEventListener`），完全移除 `innerHTML` 與行內 `onclick` / `style` 屬性。
  2. `_safe_json_for_script()` 除跳脫 `</` 外，亦跳脫 `<!--`、`]]>`、`\u2028`、`\u2029` 並停用 `NaN`/`Infinity`。
  3. 升級為嚴格 **SHA-256 Hash CSP**：`default-src 'none'; img-src data:; style-src 'sha256-...'; script-src 'sha256-...'; object-src 'none'; base-uri 'none'; form-action 'none';`，完全移除 `'unsafe-inline'`。
- **回歸測試**：`tests/test_security.py::TestPanelSecurity::test_offline_panel_blocks_xss_and_uses_hash_csp`

---

### [HIGH-2] 路徑穿越與任意本機檔案讀取（CWE-22）
- **位置**：`src/score2audio/ui/panel_builder.py`、`src/score2audio/workspace.py`、`src/score2audio/pipeline.py`、`src/score2audio/cli.py`
- **成因**：
  1. `panel_builder.py` 直接拼接 `bundle_dir / item.source_crop_path` 並 base64 嵌入 HTML；若 `issue-bundle.json` 遭竄改為 `../../secret`，可將任意本機檔案內容靜默外洩進 `review-panel.html`。
  2. `JobWorkspace.resolve_rel()` 未限制相對路徑必須留在工作目錄內，且接受任意絕對路徑；遭竄改的 `job-manifest.json` 可將 `active_musicxml`、`latest_audit_report`、`latest_bundle` 指向系統其他位置。
  3. `JobWorkspace.create(job_id=...)` 與 `save_version(label=...)` 未檢查特殊字元與 `..`。
- **修補措施**：
  1. 新增 `safe_child_path(root, rel)` 與 `validate_safe_token()`，阻擋絕對路徑、Windows 磁碟機前綴、`..` 穿越、NUL 位元組與跳脫目錄的符號連結（symlink）。
  2. `panel_builder.py` 強制裁圖路徑位於 `bundle_dir` 內、副檔名必須為 `.png`、檢查檔案大小上限（10 MiB）與 PNG 魔數檔頭（`\x89PNG\r\n\x1a\n`）。
  3. `JobWorkspace` 新增 `resolve_internal()` 供工作區內部檔案使用；`resolve_rel()` 預設 `allow_external=False`，僅對外部來源 `pdf_path`/`reference_path` 明確開啟 `allow_external=True`。
  4. `write_json_atomic()` 改用 `os.O_CREAT | os.O_EXCL` 與 `0o600` 權限建立暫存檔（防止 symlink 預佔攻擊），失敗時自動清理暫存檔。
- **回歸測試**：`tests/test_security.py::TestPanelSecurity::test_panel_rejects_crop_path_traversal_and_non_png_files`、`TestWorkspaceAndManifestSecurity`

---

### [HIGH-3] Windows `.bat` / `.cmd` 命令注入風險（BatBadBut / CVE-2024-24576, CWE-78）
- **位置**：`src/score2audio/adapters/base.py`、`src/score2audio/verify/audio_compare.py`
- **成因**：
  1. `build_popen_args()` 在 Windows 呼叫 `.bat`/`.cmd` 時使用 `cmd.exe /d /s /c "{subprocess.list2cmdline(cmd)}"`。`list2cmdline` 不會跳脫 `cmd.exe` 中繼字元（`& | < > ^ % ! " \r \n`），若使用者樂譜檔名含上述字元即可能觸發命令注入。
  2. `run_external_tool()` 的 `label` 直接拼入日誌檔名，未檢查路徑穿越；且 `audio_compare.py` 未經 `build_popen_args()`。
- **修補措施**：
  1. 全平台拒絕外部工具參數內含 NUL 位元組（`\x00`）。
  2. Windows 呼叫 `.bat`/`.cmd` 時，強制攔截含 `& | < > ^ % ! " \r \n` 的參數並回傳 `ExitCode.INPUT_ERROR`（保留正常路徑與括號相容性如 `Program Files (x86)`）。
  3. `run_external_tool()` 驗證 `label` 僅允許 `^[A-Za-z0-9._-]+$`；`audio_compare.decode_audio()` 統一經由 `build_popen_args()` 啟動 FFmpeg。
- **回歸測試**：`tests/test_security.py::TestSubprocessAndMidiSecurity`

---

### [MEDIUM-1] XML 實體檢查僅限前 64 KiB 與原始 `ET.parse` 呼叫（CWE-611 / CWE-776）
- **位置**：`src/score2audio/xml_score.py`、`src/score2audio/verify/midi_oracle.py`、`src/score2audio/bundle/packer.py`
- **成因**：
  1. `_parse_xml_bytes_safe()` 僅對 `data[:65536]` 檢查 `<!ENTITY`，攻擊者可填入超過 64 KiB 註解繞過檢查；且單次 `<!DOCTYPE[^>]*>` 正則無法安全處理含內部子集 `[ ... ]` 的 DOCTYPE。
  2. `midi_oracle.source_expression_issues()` 與 `bundle/packer.py` 直接呼叫 `ET.parse()`，繞過安全解析器。
- **修補措施**：
  1. 公開 `parse_xml_bytes_safe()` 與 `parse_xml_file_safe()`，對**整份文件**掃描並拒絕 `<!ENTITY`、`<!ELEMENT`、`<!ATTLIST`、`<!NOTATION`、內部 DTD 子集（`<!DOCTYPE...[`）與 NUL 位元組，僅剝除安全外部 DTD 宣告（保留標準 Recordare MusicXML 相容性）。
  2. 將 `source_expression_issues()` 改用 `read_score_file()`，`packer.py` 的 SVG/MPOS 解析改用 `parse_xml_file_safe()`；全專案 `src/` 不再存在任何未受保護的 `ET.parse` 呼叫。
- **回歸測試**：`tests/test_security.py::TestXmlAndMxlSecurity`

---

### [MEDIUM-2] MXL 壓縮檔解壓炸彈與索引路徑穿越（CWE-409 / CWE-22）
- **位置**：`src/score2audio/xml_score.py`
- **成因**：
  1. 讀取 `.mxl` 時信任 zip 標頭宣告的 `file_size`，隨後直接 `zf.read()` 全量讀入記憶體，無法抵禦偽造標頭的 Zip Bomb。
  2. 未限制 zip 項目總數與壓縮比，亦未驗證 `META-INF/container.xml` 內 `full-path` 是否含 `..` 或絕對路徑。
- **修補措施**：
  1. 限制 `MAX_MXL_ENTRIES = 256`。
  2. 新增 `_validate_zip_entry_path()` 攔截絕對路徑、反斜線、NUL 與 `..`。
  3. 新增 `_read_zip_member_limited()` 以 64 KiB 串流方式讀取並即時驗證解壓上限，超過 1 MiB 且壓縮比大於 `100x` 立即拒絕。
- **回歸測試**：`tests/test_security.py::TestXmlAndMxlSecurity::test_mxl_blocks_zip_bomb_entry_flood_and_path_traversal`

---

### [MEDIUM-3] MCP Server 缺乏檔案系統邊界與補丁 JSON 驗證（CWE-284 / CWE-400）
- **位置**：`src/score2audio/mcp_server.py`
- **成因**：
  1. 所有 MCP 工具預設接受任意本機路徑，若 AI 代理受間接 Prompt Injection 影響，可能存取工作區外檔案。
  2. `score2audio_apply_patch` 未限制 `patch_json` 大小、未拒絕 `NaN`/`Infinity`，且未確認目標為既有工作目錄即寫入固定暫存檔 `mcp-incoming-patch.json`。
- **修補措施**：
  1. 新增 `SCORE2AUDIO_MCP_ROOT` 環境變數（與 `create_server(allowed_root=...)`）與 `resolve_mcp_path()`，啟用時強制將所有 MCP 路徑限制在允許根目錄內。
  2. 新增 `parse_mcp_patch_json()` 限制 2 MB 上限、拒絕 `NaN`/`Infinity` 與非物件 JSON，並先驗證 `ws.load_manifest()` 存在後才以唯一檔名寫入並在 `finally` 自動清理。
- **回歸測試**：`tests/test_security.py::TestModelsPatchAndMcpSecurity::test_mcp_root_confinement_and_patch_json_bounds`

---

### [MEDIUM-4] 資料模型、補丁引擎、MIDI 與音訊驗證之輸入邊界與 DoS 防護（CWE-20 / CWE-400）
- **位置**：`src/score2audio/models.py`、`src/score2audio/patch/engine.py`、`src/score2audio/xml_score.py`、`src/score2audio/verify/midi_oracle.py`、`src/score2audio/adapters/musescore.py`、`src/score2audio/audit/rules.py`、`src/score2audio/pipeline.py`
- **修補措施**：
  1. `models.py`：為 `PatchOperation.id`、`issue_id`、`job_id` 加上安全白名單正則 `^[A-Za-z0-9._-]+$`；限制 `before`/`after` 最多 32 鍵、巢狀深度 ≤ 4、序列化 ≤ 8 KiB 且禁止 `NaN`/`Infinity`（已同步更新 `skills/score2audio/references/patch-schema.json`）。
  2. `patch/engine.py`：驗證 `beat_unit`、音符 `type`、`add_note_or_rest` 的 `octave`/`alter`、`octave-shift` `number`、`ending_number` 白名單；舊版參考檔改用 `read_json_limited()`；禁止 `NaN`。
  3. `workspace.py` / `audit/rules.py`：所有 `json.loads()` 加上 `parse_constant` 拒絕 `NaN`/`Infinity`/`-Infinity`。
  4. `xml_score.py`：`parse_fraction()` 限制長度 ≤ 32、分母 ≤ 16384；安全處理非有限值 `<duration>NaN/inf</duration>` 不再崩潰。
  5. `verify/midi_oracle.py`：`read_midi()` 改在讀取前檢查 16 MiB 上限，並全面補齊陣列邊界檢查防止截斷 MIDI 觸發未捕獲 `IndexError`。
  6. `adapters/musescore.py`：`validate_midi_file()` 加上 16 MiB 上限；`validate_audio_file()` 改用檔頭／區段串流讀取，避免大音檔造成記憶體耗盡。
  7. `pipeline.py::watch_job()`：捕捉畸形 JSON 造成的 `Score2AudioError`，寫入 `latest.json` 而不中斷監視器。
- **回歸測試**：`tests/test_security.py` 全數驗證。

---

### [LOW-1 & LOW-2] 供應鏈依賴 CVE 下限與 CI/CD 最小權限（CWE-1104 / CWE-250）
- **位置**：`pyproject.toml`、`.github/workflows/ci.yml`、`SECURITY.md`
- **修補措施**：
  1. `pyproject.toml` 將核心相依套件安全下限全面升級：
     - `Pillow>=13.0.0`（排除 `CVE-2026-112900`、`CVE-2026-112398`、`CVE-2026-96639` 等 40+ 項嚴重／高風險漏洞）
     - `click>=8.3.3`（排除 `CVE-2026-7246` / `PYSEC-2026-2132`）
     - `pydantic>=2.14.2`（排除 `CVE-2026-133424`、`CVE-2026-133428`、`CVE-2026-133429`）
  2. `.github/workflows/ci.yml` 加上最上層最小權限 `permissions: contents: read`，並新增獨立 `security` 工作定期執行 `bandit -r src -ll`（SAST）與隔離執行期依賴的 `pip-audit --no-deps --disable-pip`（SCA 依賴漏洞掃描）。針對尚待上游釋出 `Pillow 13.1.0` 修補之 `CVE-2026-137940`（`GHSA-rr9w-vmjp-9cg9`，僅影響 `PIL.ImageMath`），因本專案完全未使用 `ImageMath`，已加上明確範圍的 VEX 例外註記。
  3. 新增 `SECURITY.md` 記錄威脅模型、內建防線、`SCORE2AUDIO_MCP_ROOT` 安全部署指引與漏洞回報管道。

---

## 三、驗證結果

- 本機單元與資安回歸測試：`PYTHONPATH=src:. python3 -m unittest discover -s tests -v`（新增 16 項資安測試，涵蓋以上所有弱點類型）
- Schema 同步檢查：`skills/score2audio/references/patch-schema.json` 與 `ScorePatchV1.model_json_schema()` 完全一致
- GitHub Actions CI：跨平台（Ubuntu / macOS / Windows × Python 3.11 / 3.12）6 個測試矩陣 + `security`（Bandit + pip-audit）掃描工作
