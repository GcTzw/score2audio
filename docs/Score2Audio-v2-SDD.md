# Score2Audio v2.0 軟體設計文件（SDD）與重寫計畫

> **文件狀態**：初版設計草案（待確認關鍵決策後啟動實作）  
> **目標版本**：Score2Audio v2.0（整體重寫架構）  
> **目標平台**：Windows 10/11（x64）、macOS 13+（Apple Silicon / Intel），並相容 Linux（CI 與雲端 Agent）  
> **核心定位**：本機優先的「五線譜 PDF → MusicXML → 音檔」確定性工具鏈，結合**可重複使用的 AI Skill 混合工作流**（確定性工具轉譯／驗收 × 訂閱型 AI 主動視覺與樂理補強）

---

## 1. 改版動機與核心原則

### 1.1 為什麼選擇整體重寫（而非在 v0.3.1 上局部修補）

現有 `score2audio` 專案（[`engine`](file:///home/antigravity/GcTzw/score2audio/engine)、[`review-panel`](file:///home/antigravity/GcTzw/score2audio/review-panel)、[`playback-review`](file:///home/antigravity/GcTzw/score2audio/playback-review)）已驗證了極具價值的領域規則，但架構上累積了四個結構性瓶頸：

1. **雙執行環境割裂**：核心編排用 C# / .NET 8（僅約 750 行 XML/子程序程式碼），而向量分析、並排 HTML、補丁、續跑、MIDI 驗收與音訊比對全在 Python，導致使用者在 Windows 與 macOS 上必須同時安裝與維護 `.NET + Python + Java(Audiveris) + MuseScore + FFmpeg`。
2. **模組重複與入口分散**：`tempo_patch.py` 與 `midi_evidence.py` 在不同目錄存在重複副本，入口分散在 `score2audio.exe`、`panel.py`、`tempo_patch.py`、`resume.py`、`audio_compare.py`，不利於封裝為單一 AI Skill。
3. **跨平台與版型覆蓋受限**：操作指引與路徑邏輯偏向 Windows，尚未原生支援 macOS `.app` 結構；原譜對照目前僅支援特定 MuseScore 3.4/4.3 與 Musicnotes/Doremi 向量排版。
4. **AI 主動補強介面尚未成形**：[`playback-review/SPEC.md`](file:///home/antigravity/GcTzw/score2audio/playback-review/SPEC.md) 規劃了 AI 在辨識修正、語意審查與驗收階段的介入，但目前僅支援「速度記號」結構化補丁，缺乏「局部疑點裁圖包」與「通用受控補丁」契約。

### 1.2 必須保留的工程資產與不可妥協原則（Invariants）

重寫不是推翻領域知識，以下既有核心原則全部升級保留：

> [!IMPORTANT]
> **五大系統不變量**
> 1. **確定性工具是守門員，AI 是精細校譜師**：絕不允許 AI 自由重寫整份 MusicXML。AI 的所有建議必須輸出為宣告式白名單補丁（`score-patch-v1`），通過本機指紋、拍數守恆、XML 結構與 MuseScore MIDI 前置驗證才能生效。
> 2. **本機優先與最小揭露隱私**：私人樂譜 PDF 絕不上傳雲端。即便是網頁版訂閱 AI（Google AI Pro / ChatGPT），本機工具也只打包「有疑點的小節局部裁圖與 XML 片段」供 AI 審閱。
> 3. **不可變快照與完整稽核鏈**：永不覆寫原始 PDF、原始辨識譜或前次成果；每輪驗證與補丁均保留 SHA-256 指紋與獨立 run 目錄，可完整回溯每次變更來源（工具 / AI / 人工）。
> 4. **誠實分級，絕不虛報正確率**：無獨立真值或驗證未過時，絕不輸出最終成品或宣稱「逐音正確」；嚴格區分 `blocked`、`needs_review`、`preview_ready`、`verified_oracle`。
> 5. **Windows 與 macOS 一等公民**：所有指令、路徑偵測、UTF-8／中文空白路徑處理、無頭渲染與自動化測試在雙平台行為一致。

---

## 2. 系統架構與技術選型

### 2.1 技術棧重評估：統一為單一 Python 3.11+ 套件

| 考量面向 | 舊架構（.NET 8 + Python 混編） | **新架構（純 Python 3.11+ 統一套件）** | 決策理由 |
| --- | --- | --- | --- |
| **安裝與維護成本** | 需裝 .NET 8＋Python＋第三方工具 | **只需 Python 3.11+（透過 `uv` 一鍵安裝）**＋第三方音樂引擎 | 減少一個完整 Runtime，Win/macOS 安裝門檻大降 |
| **效能** | XML 解析 ~5ms | `lxml` 解析 300 小節 MusicXML < 30ms | 瓶頸在 Audiveris/MuseScore（數秒至數十秒），XML 語言差異無感 |
| **生態整合** | PDF/影像/音訊/OMR/MCP 仍在 Python | 原生整合 `pdfplumber`、`pypdfium2`、`Pillow`、`numpy`、`scipy`、可選 `homr`/`oemer`、官方 `mcp` SDK | 消除跨語言進程呼叫與 schema 同步成本 |
| **CLI 與型別安全** | 手寫參數解析與 JSON 字典 | `Typer`（CLI）＋ `Pydantic v2`（嚴格 JSON Schema 驗證與自動輸出 JSON Schema 給 AI） | Pydantic Schema 可直接作為 AI 結構化輸出規範 |
| **跨平台發佈** | 需分別 build `.exe` 與管理 Python scripts | `pyproject.toml` + `uv tool install`（開發者/Agent）；後續可透過 PyInstaller 打包免環境單檔（一般使用者） | Windows/macOS/Linux 單一程式碼路徑 |

### 2.2 高層系統架構圖

```mermaid
flowchart TD
    subgraph UserAI["使用者與訂閱型 AI 介面層"]
        AgentAI["本機 Agent / CLI 訂閱 AI (Antigravity, Gemini CLI, Claude Code, Codex)"]
        WebAI["網頁訂閱 AI (Google AI Pro Gems, ChatGPT Custom GPTs)"]
        Human["人工審查 (離線並排 HTML / MuseScore 4)"]
    end

    subgraph SkillLayer["Skill 與協定橋接層"]
        SkillMD["SKILL.md (標準流程與護欄)"]
        MCP["score2audio MCP Server (選配)"]
        Packer["AI Bundle 打包/回寫橋接 (pack-for-ai / watch)"]
    end

    subgraph Core["Score2Audio v2.0 統一核心 (Python 3.11+)"]
        CLI["統一 CLI 入口 (score2audio)"]
        State["Job State Machine 與不可變版本庫"]
        Ingest["Stage 1: OMR 與向量基準層"]
        Audit["Stage 2: 確定性規則稽核引擎"]
        Crop["Stage 3: 疑點局部裁圖打包器"]
        Patch["Stage 4: score-patch-v1 驗證與套用器"]
        Render["Stage 5: 渲染與 MIDI 前置閘門"]
        Verify["Stage 6: MIDI Oracle v2 與 A2 音訊驗收"]
        Panel["離線並排檢核與 AI Patch 審核 HTML 產生器"]
    end

    subgraph External["本機外部引擎 (跨平台自動偵測)"]
        Audiveris["Audiveris (主 OMR)"]
        AltOMR["可選副 OMR (homr / oemer)"]
        MuseScore["MuseScore Studio 4 (MIDI/SVG/PNG/MP3/WAV)"]
        FFmpeg["FFmpeg (音訊解碼與音量檢核)"]
    end

    AgentAI --> SkillMD
    SkillMD --> CLI
    AgentAI --> MCP
    MCP --> CLI
    WebAI <--> Packer
    Packer <--> CLI
    Human <--> Panel
    Panel <--> CLI

    CLI --> State
    State --> Ingest --> Audit --> Crop --> Patch --> Render --> Verify
    Verify -->|"異常時段反查小節"| Crop
    Ingest --> Audiveris
    Ingest --> AltOMR
    Crop --> MuseScore
    Render --> MuseScore
    Verify --> FFmpeg
```

### 2.3 目標專案目錄結構

```text
score2audio/
├── pyproject.toml                     # 單一套件設定、CLI entrypoint (score2audio)、選配依賴組
├── .agents/
│   └── environment.json               # 雲端/協作環境自動安裝設定
├── skills/
│   ├── score2audio/
│   │   ├── SKILL.md                   # 本機 Agent 標準 Skill（Antigravity / Gemini CLI / Claude Code / Codex）
│   │   └── references/
│   │       ├── patch-schema.json      # 由 Pydantic 自動匯出的 score-patch-v1 JSON Schema
│   │       └── error-codes.md         # 錯誤碼與處置策略速查表
│   └── web-ai-templates/
│       ├── gemini-gem-instructions.md # 供 Google AI Pro (Gems) 貼上的固定 Skill 提示詞
│       └── chatgpt-gpt-instructions.md# 供 ChatGPT (Custom GPTs / Projects) 貼上的提示詞
├── src/score2audio/
│   ├── __init__.py
│   ├── cli.py                         # 統一 CLI（doctor / init / run / audit / pack / apply / render / verify / watch）
│   ├── config.py                      # 跨平台路徑偵測（Win/macOS/Linux）與設定檔讀取
│   ├── models/                        # Pydantic v2 資料契約（manifest, issue, bundle, patch, report）
│   ├── workspace.py                   # 不可變 Job 目錄管理、SHA-256 雜湊鏈、狀態機
│   ├── adapters/
│   │   ├── base.py                    # ExternalTool / OMREngine Protocol、安全子程序與逾時樹終止
│   │   ├── audiveris.py               # Audiveris CLI 封裝
│   │   ├── alt_omr.py                 # 可選第二 OMR 引擎（homr / oemer）介面
│   │   ├── musescore.py               # MuseScore 4 CLI（MIDI / WAV / MP3 / SVG / PNG / MPOS）
│   │   └── ffmpeg.py                  # FFmpeg 解碼與 volumedetect
│   ├── xml/
│   │   ├── reader.py                  # 安全 XML/MXL 讀取（防 XXE、大小與壓縮比率限制）
│   │   ├── model.py                   # MusicXML 小節、聲部、拍點 Fraction 精確時間軸解析
│   │   └── serializer.py              # 保留未修改元素結構的穩定序列化
│   ├── audit/
│   │   ├── vector_ref.py              # 向量 PDF 解析（SMuFL 通用字型 + MuseScore + Doremi）
│   │   ├── rules.py                   # 確定性規則：八度線、音頭對照、合併小節 DP、小節拍數守恆、連音群、調/拍號異常
│   │   ├── compare.py                 # 雙 OMR 引擎逐小節事件差異比對
│   │   └── semantics.py               # 演奏語意檢查（反覆結構、速度落點、隱藏力度覆寫、踏板配對）
│   ├── bundle/
│   │   ├── crops.py                   # 原譜 PDF 裁圖（pypdfium2）＋ MuseScore 渲染裁圖對齊（.mpos + .svg）
│   │   └── packer.py                  # 產生 issue-bundle.json 與 ai-review-pack.zip
│   ├── patch/
│   │   ├── validator.py               # score-patch-v1 防呆護欄驗證器（指紋、白名單、拍數守恆、無衝突）
│   │   └── applier.py                 # 宣告式補丁套用器（產出新版本 MusicXML + diff 摘要）
│   ├── verify/
│   │   ├── midi_oracle.py             # SMF 剖析＋獨立 MIDI 播放標準 v2（起拍、放鍵窗、踏板、力度穩定與階差）
│   │   └── audio_compare.py           # A2 音訊比對（音級＋八度音域、雙向對齊覆蓋率、異常時段反查）
│   ├── ui/
│   │   ├── panel_builder.py           # 離線單檔 HTML 並排校譜＋AI Patch 審核介面
│   │   └── assets/                    # 離線 HTML/CSS/JS 模板（零外部網路請求）
│   └── mcp_server.py                  # 選配本機 MCP Server（直接暴露工具給支援 MCP 的 AI Client）
├── tests/
│   ├── fixtures/                      # 自製合成測試譜（無付費素材）
│   ├── unit/                          # 規則、Patch 護欄、MIDI 解析、A2 抽象特徵控制測試
│   ├── integration/                   # 模擬引擎完整狀態機、跨平台路徑、雙引擎比對測試
│   └── e2e_real_engines/              # 需真實 MuseScore/FFmpeg 的標記測試（pytest -m real_engines）
└── docs/
    └── ...
```

---

## 3. 跨平台設計（Windows + macOS）

### 3.1 統一外部工具探索順序

每個外部工具（`audiveris`、`musescore`、`ffmpeg`、可選 `homr`/`oemer`）皆遵守一致的解析優先順序：

1. CLI 明確旗標（如 `--musescore`）
2. 環境變數（`SCORE2AUDIO_MUSESCORE`、`SCORE2AUDIO_AUDIVERIS`、`SCORE2AUDIO_FFMPEG`）
3. 使用者設定檔（Windows: `%APPDATA%\score2audio\config.toml`；macOS: `~/Library/Application Support/score2audio/config.toml`；Linux: `~/.config/score2audio/config.toml`）
4. **OS 預設安裝路徑自動探測**：
   - **macOS**：
     - MuseScore 4：`/Applications/MuseScore 4.app/Contents/MacOS/mscore`、`~/Applications/MuseScore 4.app/Contents/MacOS/mscore`
     - Audiveris：`/Applications/Audiveris.app/Contents/MacOS/Audiveris`
     - FFmpeg：`/opt/homebrew/bin/ffmpeg`、`/usr/local/bin/ffmpeg`
   - **Windows**：
     - MuseScore 4：`%ProgramFiles%\MuseScore 4\bin\MuseScore4.exe`、`%LOCALAPPDATA%\Programs\MuseScore 4\bin\MuseScore4.exe`
     - Audiveris：`%ProgramFiles%\Audiveris\Audiveris.exe`
     - FFmpeg：`%ProgramFiles%\FFmpeg\bin\ffmpeg.exe`、Chocolatey / Winget / Scoop 常見路徑
5. 系統 `PATH` 搜尋（`shutil.which`）

### 3.2 環境自檢指令：`score2audio doctor`

`score2audio doctor [--json]` 供使用者與 AI Skill 在啟動任何任務前呼叫，回報：
- 作業系統與架構（`win-x64`、`macos-arm64`、`macos-x64`、`linux-x64`）
- Python 版本與選配套件狀態（`core`、`pdf-vision`、`audio-review`、`alt-omr`、`mcp`）
- 各外部引擎的偵測路徑、實際版本號與**快速自檢結果**（例如 MuseScore 4 是否能無頭輸出極小測試 MIDI）
- 若缺依賴，直接輸出對應 OS 的安裝指令（macOS 顯示 `brew install --cask musescore` / `brew install ffmpeg`；Windows 顯示 `winget install ...`）

### 3.3 跨平台執行細節護欄

- **子程序安全**：一律傳遞 `list[str]` 給 `subprocess.run`（`shell=False`），絕不拼接 shell 字串；完整支援中文、全形符號與含空白路徑。
- **逾時與程序樹終止**：Windows 使用 Job Object / `taskkill /T /F`，macOS/Linux 使用 `start_new_session=True`＋`os.killpg`，避免超時留下孤兒 Java/MuseScore 進程。
- **無頭渲染相容**：Linux 自動注入 `QT_QPA_PLATFORM=offscreen`（或透過 `xvfb-run`）；macOS 處理 MuseScore CLI 啟動時可能殘留的 GUI 實例衝突提示；Windows 明確檢查是否有開啟中的 MuseScore 鎖檔。

---

## 4. 核心混合工作流：工具轉譯 × AI 主動補強

本系統最核心的價值，在於將「確定性工具的零幻覺驗證」與「訂閱型 AI 的高階視覺與樂理理解」交錯串聯，形成可收斂、可中止、可稽核的狀態機。

### 4.1 工作流狀態機

```mermaid
stateDiagram-v2
    [*] --> INGESTED: "1. PDF 轉譯 (主 OMR + 副 OMR/向量基準)"
    INGESTED --> AUDITED: "2. 確定性規則與雙引擎初篩"
    AUDITED --> RENDERED: "0 疑點且不需 AI 補審"
    AUDITED --> BUNDLED: "存在疑點 -> 3. 切出局部裁圖包"
    BUNDLED --> PATCH_PROPOSED: "4a. AI 主動補強 (符號視覺校譜)"
    PATCH_PROPOSED --> PATCH_VALIDATED: "4b. 本機防呆驗證 + 套用 + 拍數檢查"
    PATCH_VALIDATED --> BUNDLED: "驗證退件或仍有疑點 (未達輪次上限)"
    PATCH_VALIDATED --> NEEDS_HUMAN_REVIEW: "信心不足 / 退件達上限 / 結構衝突"
    PATCH_VALIDATED --> SEMANTIC_REVIEWED: "5. AI 語意審查 (速度/踏板/力度/反覆)"
    SEMANTIC_REVIEWED --> RENDERED: "6a. MIDI 前置通過 + 固定版本渲染 WAV/MP3"
    SEMANTIC_REVIEWED --> NEEDS_HUMAN_REVIEW: "MIDI 前置阻擋或語意衝突"
    NEEDS_HUMAN_REVIEW --> PATCH_VALIDATED: "人工於並排 HTML 核准或 MuseScore 存確認稿"
    RENDERED --> VERIFIED: "6b. MIDI Oracle + FFmpeg + A2 驗收通過"
    RENDERED --> BUNDLED: "A2 異常時段反查小節 (未達輪次上限)"
    RENDERED --> NEEDS_HUMAN_REVIEW: "驗收未過或無獨立標準降級確認"
    VERIFIED --> [*]
```

### 4.2 六大階段詳細分工（工具 vs AI）

| 階段 | 執行主體 | 輸入 | 核心動作 | 強制阻擋門檻（Gate） | 輸出物 |
| --- | --- | --- | --- | --- | --- |
| **1. 轉譯（Ingest）** | **工具** | 原始 PDF | 跑主 OMR（Audiveris）；若為向量 PDF 同時萃取 `reference.json`（擴充 SMuFL 字型）；若為掃描譜或啟用高精度模式，並跑可選第二 OMR（`homr`/`oemer`） | 空檔、加密 PDF、多首分裂、漏頁、無法解析 XML | `recognized.musicxml`、`alt.musicxml`（選）、`reference.json`（選） |
| **2. 初篩（Audit）** | **工具** | `recognized.musicxml`＋基準資料 | 執行全套確定性規則：八度線未閉合、原譜音頭數比對、唯一合併小節 DP、小節總拍數守恆檢查、三連音範圍提示、調號／拍號突變、雙引擎逐小節事件差異 | 無（此階段產出完整結構化疑點清單，並標記 severity：`blocker` / `warning`） | `audit-report.json` |
| **3. 切片（Bundle）** | **工具** | 原始 PDF＋MusicXML＋`audit-report.json` | 僅針對有疑點的小節（含前後 1 小節上下文），裁出原譜高解析 PNG、MuseScore 渲染 PNG（透過 `.mpos`＋`.svg` 座標對齊）與該小節精簡 MusicXML 片段 | 若頁面幾何或 `.mpos` 座標無法安全對齊，標記 `crop_unavailable` 並退回整頁低風險檢視 | `issue-bundle.json`＋`crops/*.png`（網頁模式另包 `ai-review-pack.zip`） |
| **4. 符號補強（AI Pass 1）** | **AI → 工具驗證** | `issue-bundle` | **AI 主動看並排裁圖與小節 XML**：判讀漏讀的升降記號、八度錯置、漏音／多音、錯誤時值與連音、合併小節線、漏讀速度／調號，產出 `score-patch.json`（含 `confidence` 與文字依據）。<br>**工具接手**：驗證 SHA-256、白名單操作、小節拍數守恆後套用產生新版 `vN.musicxml` | 任一補丁違反指紋、拍數守恆、覆蓋非法欄位或信心 `< 0.80` → **拒絕套用**，回傳結構化錯誤給 AI 重試（最多 2 輪），仍無法解決則轉人工並排 HTML | `score-patch-rN.json`、`candidate-vN.musicxml`、`patch-apply-report.json` |
| **5. 語意審查（AI Pass 2）** | **AI → 工具驗證** | `candidate-vN.musicxml`＋曲目結構摘要＋關鍵頁裁圖 | **AI 主動審查演奏語意**：檢查全曲反覆記號與 1./2. 房子配對、D.S./Coda 跳段、速度記號落點、踏板起訖、力度標記是否誤將歌詞當力度（如 `ff` 歌詞）、8va 影響範圍；若有歧義，產出「人機提問清單」（借鏡 Soundslice）。<br>**工具接手**：執行 MusicXML 規則檢查＋**MuseScore MIDI 前置試讀** | 語意補丁若捏造原譜沒有的符號或導致 MuseScore 無法產生合法 MIDI → 阻擋並保留日誌 | `semantic-patch.json`、`rhythm-check.mid`、`playback-ready.musicxml` |
| **6. 渲染與驗收（Render & Verify）** | **工具（＋異常回查 AI）** | `playback-ready.musicxml`＋選用 `oracle.json`／`reference-audio` | 以固定版 MuseScore 匯出 WAV＋MP3＋MIDI；跑 FFmpeg 完整解碼與音量檢查；若有 `oracle.json` 跑逐事件 MIDI Oracle v2；若有本機參考錄音跑 **A2 音域＋雙向覆蓋率比對**。若 A2 發現高確定度異常時段，自動對映時間軸回查對應小節，生成補充 `issue-bundle` 讓 AI 複核一次 | 音訊解碼失敗、靜音、MIDI Oracle 不符一律不釋出成品；無獨立真值時明確標示 `preview_ready` | `performance.wav`、`performance.mp3`、`performance.mid`、`verification-report.json` |

---

## 5. 核心資料契約（Data Contracts）

所有契約均以 **Pydantic v2** 定義，並自動匯出 JSON Schema 供 AI 讀取與檢核。

### 5.1 通用受控補丁格式：`score-patch-v1`

將現有 [`tempo_patch.py`](file:///home/antigravity/GcTzw/score2audio/review-panel/tempo_patch.py) 的嚴格防呆精神泛化為完整的宣告式修譜指令集。**不允許任意 XML XPath 注入或整小節自由替換**，只允許經過驗證的音樂語意操作：

```json
{
  "schema": "score2audio-patch-v1",
  "jobId": "20261226-143012-a1b2c3d4",
  "author": {
    "kind": "ai",
    "model": "gemini-pro",
    "pass": "symbol_visual_review"
  },
  "bindings": {
    "pdfSha256": "...",
    "baseMusicxmlSha256": "...",
    "auditReportSha256": "..."
  },
  "operations": [
    {
      "id": "op-001",
      "issueId": "ISS-004",
      "op": "set_note_pitch",
      "target": { "measure": 12, "staff": 1, "voice": "1", "onsetQuarter": "3/2", "noteIndex": 0 },
      "before": { "step": "F", "alter": 0, "octave": 5 },
      "after": { "step": "F", "alter": 1, "octave": 5 },
      "confidence": 0.96,
      "evidence": "原譜第 12 小節第 2 拍後半高音譜表 F5 前有明確升記號，辨識結果漏讀。"
    },
    {
      "id": "op-002",
      "issueId": "ISS-007",
      "op": "set_tempo",
      "target": { "measure": 43, "onsetQuarter": "1/2" },
      "after": { "beatUnit": "quarter", "bpm": 110 },
      "confidence": 0.98,
      "evidence": "原譜第 43 小節第 1 拍後半標記 ♩=110，與向量候選一致。"
    }
  ],
  "questionsForHuman": [
    {
      "issueId": "ISS-011",
      "measure": 65,
      "question": "原譜第 65 小節左手第二拍和弦內音印刷模糊，疑似 A3 或 G3，請對照紙本確認。",
      "options": ["A3", "G3", "跳過並保留原辨識"]
    }
  ]
}
```

#### 白名單操作型別（`op`）

| 類別 | 允許操作（`op`） | 核心防呆檢核 |
| --- | --- | --- |
| **音高與調性** | `set_note_pitch`、`set_key_signature`、`set_clef`、`set_octave_shift` | 必須提供 `before` 且與基礎 MusicXML 完全一致；八度記號必須成對起訖 |
| **節奏與小節** | `set_note_duration`、`add_note_or_rest`、`remove_note_or_rest`、`set_tuplet_group`、`split_measure`、`merge_measures`、`set_time_signature` | 套用後該小節所有聲線的精確分數總拍數（`Fraction`）**必須等於該小節拍號長度**（弱起小節除外） |
| **速度與表情** | `set_tempo`、`set_dynamic`、`set_pedal`、`set_articulation`、`set_repeat_or_ending` | 不允許使用 `print-object="no"` 隱藏力度覆寫；速度須在合理範圍（15–600 BPM）且不重複覆蓋已確認速度 |

#### 補丁驗證護欄（`PatchValidator`）
1. **指紋強制綁定**：`pdfSha256`、`baseMusicxmlSha256`、`auditReportSha256` 任一不符立即拒絕（Exit Code `2`），防止把舊版補丁套在新檔上。
2. **樂觀鎖（`before` 斷言）**：修改或刪除既有音符時，`before` 必須精確匹配目標小節當前狀態，避免 AI 憑記憶錯位修改。
3. **原子性與零破壞**：所有操作先在記憶體副本套用並完整通過 `validate_measure_durations()`＋`validate_xml_schema()`＋`rhythm_inspect()`，全部通過才寫入新版本 `candidate-vN.musicxml`；任何一項失敗則**整批拒絕**並回傳逐筆錯誤清單。
4. **信心門檻分流**：預設 `confidence >= 0.85` 才允許自動套用（可設定為 `--require-human-approval` 全量人工核准）；低於門檻的操作自動移入 `pending_human_review`，渲染在並排 HTML 中供使用者一鍵勾選。

### 5.2 局部疑點封包格式：`issue-bundle-v1`

確保訂閱型 AI 只讀取最少、最精準的上下文（省 Token、保隱私、大幅提高多模態辨識精準度）：

- `manifest.json`：曲目基本資訊（調號、拍號、頁數、小節數、已啟用檢查項目）
- `issues[]`：每筆疑點包含：
  - `issueId`、`code`、`severity`、`page`、`measure`、`detail`
  - `sourceCropPath`（原譜 PDF 該小節含左右邊距的高解析 PNG，約 250–300 DPI）
  - `renderedCropPath`（MuseScore 當前辨識譜的同小節裁圖 PNG）
  - `measureXml`（僅該小節的精簡 MusicXML，外加前後小節的調號／拍號／延音線摘要）
  - `altEngineEvents`（若啟用第二 OMR 引擎，附上該小節另一引擎的事件清單供 AI 交叉參考）
  - `allowedOps`（針對此錯誤類型建議與允許的操作清單）

---

## 6. 雙模式可重複使用 Skill 設計（給訂閱型 AI 使用）

為了讓你的專案同時服務「能執行本機指令的訂閱型 AI」與「純網頁／App 對話的訂閱型 AI（Google AI Pro / ChatGPT）」，Skill 分為兩個互補模式，**共用同一套規則與資料契約**：

### 6.1 模式 A：本機 Agent Skill（`SKILL.md` ＋ 選配 MCP Server）

- **適用對象**：Antigravity、Gemini CLI、Claude Code、Codex CLI、以及任何支援 Agent Skills / MCP 的桌面端訂閱型 AI。
- **安裝方式**：將 `skills/score2audio/` 放入專案或使用者全域 skills 目錄，並於本機安裝 `score2audio` CLI（`uv tool install`）。
- **AI 執行 SOP（寫入 `SKILL.md`）**：
  1. 執行 `score2audio doctor --json`，確認本機 OS（Win/macOS）與 Audiveris / MuseScore 4 / FFmpeg 就緒。
  2. 執行 `score2audio ingest "<pdf>" --out "<job_dir>" --json` 與 `score2audio audit "<job_dir>" --json`。
  3. 若有疑點，執行 `score2audio pack "<job_dir>" --json` 產生局部裁圖包；**逐批讀取疑點小節的原譜裁圖與辨識裁圖**（禁止一次亂猜全譜）。
  4. 產出符合 `patch-schema.json` 的 `score-patch.json`，呼叫 `score2audio apply "<job_dir>" --patch "<path>" --json`。若驗證器退件，依回傳錯誤修正（最多 2 輪）；若圖面模糊或仍有衝突，立刻呼叫 `score2audio panel "<job_dir>"` 生成並排 HTML 並請使用者決定。
  5. 符號階段過關後，讀取 `score2audio semantics-summary "<job_dir>" --json` 進行 AI 演奏語意審查，必要時補出 `semantic-patch.json`。
  6. 呼叫 `score2audio render-verify "<job_dir>" --json` 完成 MIDI 前置、WAV/MP3 渲染與分層驗收；向使用者回報最終等級（`verified_oracle` 或 `preview_ready`）、AI 實際修訂摘要與未解決風險。

### 6.2 模式 B：網頁訂閱型 AI 橋接模式（Google AI Pro Gems / ChatGPT Custom GPTs）

- **適用對象**：只在瀏覽器或手機／桌面 App 使用 Google AI Pro（Gemini / Gems）或 ChatGPT（Plus / Pro / Custom GPTs）的使用者，無法讓 AI 直接操作本機硬碟。
- **零摩擦操作流程**：
  1. 本機執行一次 `score2audio start "<score.pdf>" --job "<job_dir>" --mode web-ai`：
     - 自動跑完 OMR、確定性規則稽核、與局部疑點切片。
     - 在 `<job_dir>/for-ai/` 產出精簡的 `ai-review-pack.zip`（**僅含疑點小節裁圖＋精簡 JSON，不含整份 PDF**），並啟動檔案監視器（升級版 [`resume.py`](file:///home/antigravity/GcTzw/score2audio/playback-review/resume.py)）。
  2. 使用者把 `ai-review-pack.zip`（或單張裁圖＋JSON）拖進預先設好的 **Score2Audio Gemini Gem / ChatGPT Custom GPT**（載入 `skills/web-ai-templates/*.md` 系統提示詞）。
  3. 訂閱型 AI 依 Skill 指示逐張看圖比對，向使用者解釋發現的錯誤，並輸出可直接下載的 `score-patch.json`（若有不確定處會直接發問確認後再輸出）。
  4. 使用者將 `score-patch.json` 存進 `<job_dir>/inbox/`，本機監視器偵測完成寫入後，**自動執行驗證 → 套用 → MIDI 前置 → 渲染 MP3/WAV → 驗收**；若仍有需要人工確認的項目，自動開啟或更新離線並排 HTML 檢核畫面。

### 6.3 升級版離線並排 HTML（人工最終拍板介面）

將現有 [`review-panel/panel.py`](file:///home/antigravity/GcTzw/score2audio/review-panel/panel.py) 升級為「**通用疑點檢核＋AI Patch 審核器**」：
- 保留「完全離線、零外部網路請求、原譜與辨識並排放大」優點。
- 新增 **AI 建議審核卡片**：逐筆顯示 AI 在每個疑點小節提出的變更（`before` → `after`、信心度、理由），使用者可點選「核准 / 拒絕 / 轉交 MuseScore 手修」，最後匯出經人工簽核的 `approved-patch.json` 給本機續跑。

---

## 7. 辨識準確率補強設計（彌補單一 OMR 短板）

為了拉近與 Soundslice / SmartScore 64 在複雜鋼琴譜上的辨識差距，同時守住本機免費開源原則，採取三層互補策略：

1. **向量 PDF 基準解析擴充（零辨識誤差的免費金礦）**：
   - 在 `audit/vector_ref.py` 新增 **SMuFL 通用字型剖析器**（支援 Bravura、Leland、Petaluma、Emmentaler 等現代打譜軟體標準字型編碼），自動涵蓋 MuseScore 4、Dorico、Finale、Sibelius 匯出的原生 PDF，不只提取逐小節音頭數與速度候選，還可進一步提取**調號、拍號、升降記號與力度字元位置**作為原譜真值證據。
2. **可插拔雙 OMR 交叉比對（解決掃描譜沒有向量基準的問題）**：
   - 保留 Audiveris 作為預設主引擎（對印刷排版與多頁結構穩定），另將深度學習開源 OMR（`homr` 或 `oemer`）封裝為選配外掛 `alt_omr`。
   - 遇到掃描譜時，雙引擎各自產出 MusicXML，由 `audit/compare.py` 逐小節比對音高／起拍／時值差異——**凡是兩引擎意見不一致的小節，自動進入 `issue-bundle` 交由多模態 AI 看圖裁決**，精準把 AI 算力花在真正有疑點的小節上。
3. **A2 音訊異常反查閉環（有參考錄音時）**：
   - 當使用者提供合法本機參考音檔時，[`audio_compare.py`](file:///home/antigravity/GcTzw/score2audio/playback-review/audio_compare.py) 標出的「八度音域異常區段」或「雙向低信心 5 秒區段」，透過 `performance.mid` 的 tempo map 精確反推對應的小節範圍，自動切圖回拋給 AI 複檢（例如快速抓出整段漏讀的 `8va` 或跨小節臨時記號）。

---

## 8. 安全性與測試驗收策略

### 8.1 安全護欄清單
- **輸入限制**：PDF ≤ 100 MiB、MusicXML ≤ 32 MiB、JSON ≤ 5 MiB、MXL 解壓總量 ≤ 32 MiB（防 ZIP Bomb 與路徑穿越）。
- **XML 安全**：禁用外部實體與 DTD（`defusedxml` 或 `lxml` 安全解析參數 `resolve_entities=False, no_network=True`）。
- **零憑證硬編碼**：所有本機工具不呼叫付費雲端 API、不需要 API Key、不回傳遙測；所有 AI 推理皆由使用者既有的訂閱型 AI 介面執行。

### 8.2 四層自動化驗證金字塔

| 層級 | 測試範圍 | 執行條件 | 驗收標準 |
| --- | --- | --- | --- |
| **L1 單元與反例護欄** | 遷移並擴充所有既有檢查（`Quality`、`Rhythm`、`Review`、`midi_evidence`、`audio_compare`）＋新增 `score-patch-v1` 30+ 項破壞性反例（竄改指紋、違反拍數、非法操作、越界目標、低信心攔截） | 純離線 Python（毫秒～數秒） | 100% 通過，乾淨控制 0 誤報，所有破壞性反例皆正確阻擋 |
| **L2 流程與狀態機模擬** | 模擬 OMR / MuseScore / FFmpeg 與模擬 AI Patch 回傳，測完整 `ingest → audit → pack → apply → render → verify` 與重試／降級人工流程 | 純離線 Python | 對應舊版 `smoke.py`＋`review.py` 全數通過，且驗證不覆寫與中斷恢復 |
| **L3 跨平台真實引擎 CI** | GitHub Actions 矩陣（`windows-latest`、`macos-latest`、`ubuntu-latest`）安裝 MuseScore 4＋FFmpeg，跑合成測試譜（含 6/8 三連音、踏板、同鍵重奏、歌詞 `ff` 反例、中文空白路徑） | 需 MuseScore 4＋FFmpeg | 雙平台 MIDI Oracle v2 逐事件通過、MP3 可解碼且非靜音 |
| **L4 AI Skill 準確率基準** | 選取 5–10 首涵蓋不同版型（原生向量譜、清晰掃描譜、含 8va／連音／變速／踏板）的公開版權或自製測試譜，對比「純 OMR」vs「工具＋Google AI Pro / ChatGPT Skill 補強後」的錯音數、拍數錯誤數與人工耗時 | 本機＋訂閱型 AI 實測 | 記錄真實前後對比數據；AI 補丁「惡化率（把對的改錯）」目標為 0%（靠規則護欄與信心門檻守住） |

---

## 9. 分階段重寫與遷移計畫

### 9.1 既有程式碼資產遷移對照

| 現有檔案 | 去向（v2.0 對應模組） | 處理方式 |
| --- | --- | --- |
| [`engine/src/Program.cs`](file:///home/antigravity/GcTzw/score2audio/engine/src/Program.cs) | `cli.py` + `adapters/` + `workspace.py` | 重寫為 Python 跨平台 CLI 與安全子程序層，移除 .NET 依賴 |
| [`engine/src/Quality.cs`](file:///home/antigravity/GcTzw/score2audio/engine/src/Quality.cs)、[`Review.cs`](file:///home/antigravity/GcTzw/score2audio/engine/src/Review.cs)、[`Rhythm.cs`](file:///home/antigravity/GcTzw/score2audio/engine/src/Rhythm.cs) | `audit/rules.py`、`audit/compare.py` | 完整移植全部規則與 DP 合併小節演算法，並補上小節拍數守恆與語意檢查 |
| [`engine/tools/vector_review.py`](file:///home/antigravity/GcTzw/score2audio/engine/tools/vector_review.py) | `audit/vector_ref.py` | 重構並擴充 SMuFL 通用字型支援 |
| [`review-panel/tempo_patch.py`](file:///home/antigravity/GcTzw/score2audio/review-panel/tempo_patch.py)（含重複副本） | `patch/validator.py` + `patch/applier.py` | 去重複並泛化為 `score-patch-v1` 通用補丁引擎 |
| [`review-panel/panel.py`](file:///home/antigravity/GcTzw/score2audio/review-panel/panel.py) | `bundle/crops.py` + `ui/panel_builder.py` | 拆離裁圖引擎供 AI 打包共用；HTML 升級支援審核 AI 補丁 |
| [`playback-review/resume.py`](file:///home/antigravity/GcTzw/score2audio/playback-review/resume.py) | `cli.py (watch)` + `workspace.py` | 升級為完整狀態機監視器（同時接收 `score-patch.json` 與 `confirmed.musicxml`） |
| [`playback-review/midi_evidence.py`](file:///home/antigravity/GcTzw/score2audio/playback-review/midi_evidence.py)（含重複副本） | `verify/midi_oracle.py` | 去重複並納入統一套件 |
| [`playback-review/audio_compare.py`](file:///home/antigravity/GcTzw/score2audio/playback-review/audio_compare.py) | `verify/audio_compare.py` | 保留 A2 演算法，新增「異常時間段 → 小節編號反查」介面 |
| 既有 `samples/` 與所有測試反例 | `tests/fixtures/` + `tests/` | 100% 保留為回歸基準，確保重寫零退化 |

### 9.2 實作里程碑（Phased Roadmap）

| 階段 | 目標與核心交付物 | 完成門檻（Exit Criteria） |
| --- | --- | --- |
| **Phase 1｜核心骨架與跨平台平權** | 建立 `pyproject.toml` 與 `src/score2audio/`；移植 `Quality`/`Review`/`Rhythm`/向量對照/`midi_oracle`/`audio_compare`；實作 `doctor`（Win + macOS 自動偵測）、`ingest`、`audit`、`render`、`verify` | 舊版所有離線測試案例全數移植並以 `pytest` 通過；Win + macOS 皆可跑通 `doctor` 與模擬／實機渲染 |
| **Phase 2｜通用補丁與 AI 切片打包器** | 實作 `score-patch-v1`（驗證器＋套用器＋30+ 防呆反例測試）與 `pack`（原譜／MuseScore 局部裁圖＋`issue-bundle.json`＋`ai-review-pack.zip`） | 人工構造多類錯誤（升降記號、八度、連音、速度、踏板），能自動切圖、套用合規補丁並擋下所有非法補丁 |
| **Phase 3｜雙模式 Skill 與自動續跑閉環** | 撰寫 `skills/score2audio/SKILL.md`、自動匯出 `patch-schema.json`、實作 `watch` 續跑與升級版並排審核 HTML；撰寫 Google AI Pro（Gem）與 ChatGPT（Custom GPT）範本 | 用真實訂閱型 AI（網頁版與本機 Agent 各至少 1 條路徑）走完 2–3 首測試譜的完整「工具 → AI 補強 → 工具驗收」閉環 |
| **Phase 4｜辨識強化與雙引擎比對** | 擴充 SMuFL 向量對照；接入選配第二 OMR（`homr`/`oemer`）Adapter 與 A2 異常時段反查小節回圈；加上選配 `mcp_server.py` | 掃描譜無向量對照時，雙引擎差異定位能精準抓出錯音小節交由 AI 修正，並在基準測試中量化精準度提升 |
| **Phase 5｜跨平台 CI 與發布打包** | 建立 GitHub Actions（Windows / macOS / Linux）測試矩陣與版本發佈流程（`uv` 套件＋文件化一鍵安裝指引） | 三平台 CI 全綠，新機器從零安裝到產出第一份驗證音檔步驟清晰可重現 |

---

## 10. 已確認的設計決策

1. **單一技術棧**：已確認全面統一為純 Python 3.11+（`uv` 管理），移除 `.NET 8` 層。
2. **清爽重構**：已確認於新分支 `v2/rewrite` 清爽重寫專案根目錄（保留既有測試素材於 `tests/fixtures/`，舊版完整保留於 `main` 分支歷史）。
3. **訂閱型 AI 首要模式（本地優先）**：優先完整交付 **模式 A（本機 Agent CLI ＋ `skills/score2audio/SKILL.md` ＋ 選配 MCP Server）**；網頁訂閱 AI 範本（Gems / Custom GPTs）列為後續擴充。
4. **選配第二 OMR 引擎**：納入可插拔 `OMREngine` 介面與 `homr` / `oemer` 選配外掛（`optional-dependencies`），支援掃描譜雙引擎交叉比對定位疑點。
