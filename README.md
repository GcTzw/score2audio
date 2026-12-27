# Score2Audio v2｜譜到聲

> 本機優先、跨平台（Windows / macOS / Linux）的五線譜轉驗證音檔工作站。  
> 以**確定性樂譜稽核與驗證護欄**為核心，搭配**本機 Studio GUI** 與**訂閱制 AI 視覺／樂理校對（免 API Key、不上傳整份原譜）**，把 PDF／MusicXML 精準轉換為可試聽、可驗證的 MP3 / WAV 演奏音檔。

---

## 目錄

1. [為什麼需要 Score2Audio v2？](#為什麼需要-score2audio-v2)
2. [系統需求與快速安裝（Windows / macOS / Linux）](#系統需求與快速安裝windows--macos--linux)
3. [一鍵啟動本機 Studio GUI（推薦新手）](#一鍵啟動本機-studio-gui推薦新手)
4. [如何安裝並連接「訂閱制 AI」使用（免額外買 API Key）](#如何安裝並連接訂閱制-ai使用免額外買-api-key)
   - [路線 A｜網頁版／App 訂閱 AI（ChatGPT / Claude / Gemini）— 零設定](#路線-a網頁版app-訂閱-aichatgpt--claude--gemini-零設定)
   - [路線 B｜支援 MCP 的桌面 AI（Claude Desktop / Cursor / Windsurf）](#路線-b支援-mcp-的桌面-aiclaude-desktop--cursor--windsurf)
   - [路線 C｜支援本地 Agent Skill 的訂閱 AI（Antigravity / Claude Code / Codex / Gemini CLI）](#路線-c支援本地-agent-skill-的訂閱-aiantigravity--claude-code--codex--gemini-cli)
5. [命令列（CLI）常用指令速查](#命令列cli常用指令速查)
6. [實機環境健檢與端到端自測](#實機環境健檢與端到端自測)
7. [資安防護與版權／隱私隔離](#資安防護與版權隱私隔離)
8. [開發與自動化測試](#開發與自動化測試)

---

## 為什麼需要 Score2Audio v2？

直接拿 OMR（光學樂譜辨識）轉出的 MusicXML 播放，常會遇到**漏升記號、8va 八度線錯配、連音拍值錯誤、無聲或表情失效**等問題。Score2Audio v2 透過四層確定性護欄解決這些痛點：

- **確定性初篩與雙邊裁圖**：自動比對向量 PDF 音頭（或雙 OMR 引擎差異）、八度配對與連音群，只把「有疑點的小節」切出原譜 vs MuseScore 渲染對照圖。
- **受控宣告式補丁（`score2audio-patch-v1`）**：AI 無法隨意覆寫整份樂譜，只能送出白名單補丁，並由本機引擎把關 **SHA-256 指紋綁定、樂觀鎖 `before` 快照、小節拍數守恆與八度成對檢查**。
- **獨立驗收與聲學比對（Fail-Closed）**：強制執行連音 MIDI 前置檢查、FFmpeg 非靜音驗證、獨立 MIDI Oracle（證據缺失一律擋下 `midi.unavailable`），並支援本機 **A2 參考音訊聲學比對**反推可疑小節。
- **零原譜外洩**：所有工作檔與音訊皆留在你的電腦；交給 AI 協作的 `ai-review-pack.zip` 只包含問題小節局部裁圖與 XML 片段，絕不含整份付費樂譜 PDF。

完整架構設計見 [docs/Score2Audio-v2-SDD.md](docs/Score2Audio-v2-SDD.md)。

---

## 系統需求與快速安裝（Windows / macOS / Linux）

### 步驟 1：安裝外部引擎與 Python 3.11+

需要 **Python 3.11+**（已實測相容至 Python 3.14）、**MuseScore Studio 4**、**FFmpeg**；若要辨識 PDF 樂譜，另需 **Audiveris**。

#### Windows（建議使用命令提示字元 `cmd`）

```bat
:: 1. 安裝外部引擎（亦可使用各官網安裝程式）
winget install MuseScore.MuseScore
winget install Gyan.FFmpeg
:: Audiveris 請至 https://github.com/Audiveris/audiveris/releases 下載 Windows 安裝檔

:: 2. 下載專案並建立獨立虛擬環境
git clone https://github.com/GcTzw/score2audio.git
cd score2audio
python -m venv .venv
.venv\Scripts\activate

:: 3. 安裝完整功能（含 PDF 裁圖、A2 參考音訊比對、MCP Server）
pip install -e ".[all]"
```

> **Windows 提醒**：在 CMD 啟用虛擬環境請用 `.venv\Scripts\activate`（PowerShell 用 `.\.venv\Scripts\Activate.ps1`），不要輸入 Linux 的 `source`。

#### macOS / Linux

```bash
# 1. 安裝外部引擎（以 macOS Homebrew 為例）
brew install --cask musescore audiveris
brew install ffmpeg

# 2. 下載專案並建立獨立虛擬環境
git clone https://github.com/GcTzw/score2audio.git
cd score2audio
python3 -m venv .venv
source .venv/bin/activate

# 3. 安裝完整功能（亦可用 uv pip install -e ".[all]"）
pip install -e ".[all]"
```

### 選用依賴套件一覽

| 安裝組合 | 指令範例 | 包含功能 |
| --- | --- | --- |
| 核心 | `pip install -e .` | CLI、本機 Studio GUI、規則稽核、補丁引擎、MIDI Oracle、離線面板 |
| 視覺裁圖 | `pip install -e ".[pdf-vision]"` | 向量 PDF 音頭擷取（`pypdfium2` + `pdfplumber`）、原譜／渲染雙邊裁圖 |
| 聲學比對 | `pip install -e ".[audio-review]"` | A2 本機參考音訊比對與可疑小節反推（`numpy` + `scipy`） |
| AI MCP 介面 | `pip install -e ".[mcp]"` | 給 Claude Desktop / Cursor 等桌面訂閱 AI 呼叫的本機 `score2audio-mcp` |
| **全部建議（推薦）** | `pip install -e ".[all]"` | 一次安裝上述所有核心＋`pdf-vision`＋`audio-review`＋`mcp` |
| 第二 OMR 引擎（選配） | `pip install -e ".[alt-omr-homr]"` 或 `".[alt-omr-oemer]"` | 掃描譜雙 OMR 交叉比對定位 |

### 步驟 2：檢查環境是否就緒

```bash
score2audio doctor
```

看到 `audiveris`、`musescore`、`ffmpeg` 皆為 `[OK]` 即表示安裝完成！

---

## 一鍵啟動本機 Studio GUI（推薦新手）

不需要背任何命令列參數，只要在虛擬環境內執行：

```bash
score2audio gui
# 或直接執行：
score2audio-gui
```

程式會**嚴格僅在本機 `127.0.0.1` 啟動**（預設連接埠 `8765`，零外部連線）並自動開啟你的瀏覽器：

1. **步驟 1｜拖放匯入**：拖放 `.pdf` / `.musicxml` / `.mxl` 即可自動執行 OMR 與確定性稽核。
2. **步驟 2｜稽核與雙邊裁圖**：一鍵產生原譜 vs MuseScore 並排裁圖（點擊放大）、下載不含原譜的 `ai-review-pack.zip` 或開啟離線審核頁。
3. **步驟 3｜受控補丁、MuseScore 修譜與語意檢查（選填）**：
   - **訂閱 AI 助手**：一鍵 **「複製 AI 審譜提示詞」**（自動帶入目前版本的 SHA-256 綁定與疑點摘要）或 **「帶入空白補丁範本」**，貼上 AI 回傳的 JSON 即可套用。
   - **MuseScore 即時修譜＋自動重跑（Watch）**：不想貼 JSON 時，點 **「用 MuseScore 開啟並監聽存檔」**，在 MuseScore 改譜按 `Ctrl+S` 後，GUI 會自動建立新版本、重新稽核與渲染試聽。
4. **步驟 4｜渲染試聽與 A2 參考音訊比對**：
   - 一鍵渲染 MP3 / WAV，內建支援進度拖曳的播放器與 MIDI 下載。
   - 可選填上傳你本機的合法原曲錄音進行 **A2 聲學比對**，系統會列出和聲／音域相似度並反推可疑小節，按一下即可 **「針對這些小節補切雙邊裁圖」**。
5. **右上角工具列**：即時顯示三個外部引擎燈號，並可一鍵執行 `環境診斷（Doctor）` 與 `一鍵自測（SelfTest）`。

自訂連接埠或工作檔存放位置：

```bash
score2audio gui --port 8765 --workspace "D:\Scores\score2audio-jobs"
```

---

## 如何安裝並連接「訂閱制 AI」使用（免額外買 API Key）

你已經有訂閱 **ChatGPT Plus/Pro、Claude Pro/Max、Gemini AI Pro/Ultra、Cursor、Claude Code、Codex 或 Antigravity** 嗎？Score2Audio v2 專為訂閱制用戶設計，**完全不需要另外購買按量計費的 API Key**，依你使用的工具選擇以下任一種接法即可：

---

### 路線 A｜網頁版／App 訂閱 AI（ChatGPT / Claude / Gemini）— 零設定

**適用對象**：使用網頁版或手機／桌面 App 的 ChatGPT、Claude、Gemini 訂閱用戶（**不需要安裝額外外掛或 MCP**）。

1. 啟動本機 GUI：`score2audio gui`，匯入你的樂譜。
2. 在第 2 步點 **「產生雙邊裁圖與檢核包」** → 點 **「下載 AI 檢核包 (.zip)」**（取得 `ai-review-pack.zip`）。
3. 在第 3 步點 **「複製 AI 審譜提示詞」**（系統已自動填好當前樂譜的 `base_musicxml_sha256`、疑點清單與把關規則）。
4. 開啟你的 ChatGPT / Claude / Gemini 聊天視窗，**上傳 `ai-review-pack.zip`**（若該 AI 不支援直接解讀 `.zip`，先解壓後把裡面的 `issue-bundle.json` 與疑點裁圖 `.png` 拖進聊天視窗），再貼上剛複製的提示詞送出。
5. 把 AI 回覆的 `score2audio-patch-v1` JSON **直接貼回 GUI 第 3 步的文字框**，按 **「驗證並套用補丁」**。
6. 系統會自動驗證 SHA-256、拍數守恆與八度配對，通過後即可到第 4 步渲染試聽。

---

### 路線 B｜支援 MCP 的桌面 AI（Claude Desktop / Cursor / Windsurf）

**適用對象**：希望 AI **直接幫你操作本機 Score2Audio 工具鏈**（自動跑匯入 → 稽核 → 裁圖 → 補丁 → 語意檢查 → 渲染）的桌面訂閱用戶。

#### 1. 安裝含 MCP 的套件

在你的虛擬環境內確認已安裝 `mcp` 選配套件：

```bash
pip install -e ".[all]"
```

#### 2. 取得 `score2audio-mcp` 的絕對路徑

- **Windows（CMD）**：
  ```bat
  where score2audio-mcp
  ```
  常見路徑範例：`D:\ProjectSaveFolder\score2audio\.venv\Scripts\score2audio-mcp.exe`
- **macOS / Linux**：
  ```bash
  which score2audio-mcp
  ```
  常見路徑範例：`/Users/你的帳號/score2audio/.venv/bin/score2audio-mcp`

#### 3. 設定安全工作區並加入 MCP 設定檔

> **重要資安建議**：務必設定環境變數 `SCORE2AUDIO_MCP_ROOT`，將 AI 可存取的檔案範圍鎖定在你的樂譜工作資料夾內（例如 `D:\Scores`），避免 AI 讀寫電腦其他目錄。

**Claude Desktop 設定檔位置**：
- Windows：`%APPDATA%\Claude\claude_desktop_config.json`
- macOS：`~/Library/Application Support/Claude/claude_desktop_config.json`

**Windows 範例**（請把路徑改成你電腦上的實際路徑，注意 JSON 反斜線需寫成 `\\`）：

```json
{
  "mcpServers": {
    "score2audio": {
      "command": "D:\\ProjectSaveFolder\\score2audio\\.venv\\Scripts\\score2audio-mcp.exe",
      "env": {
        "SCORE2AUDIO_MCP_ROOT": "D:\\Scores"
      }
    }
  }
}
```

**macOS / Linux 範例**：

```json
{
  "mcpServers": {
    "score2audio": {
      "command": "/Users/yourname/score2audio/.venv/bin/score2audio-mcp",
      "env": {
        "SCORE2AUDIO_MCP_ROOT": "/Users/yourname/Scores"
      }
    }
  }
}
```

> **Cursor / Windsurf 用戶**：將同一段 `mcpServers` 設定貼入專案的 `.cursor/mcp.json`（或全域 MCP 設定）即可。

#### 4. 重新啟動桌面 AI 並開始使用

重啟後你會看到 8 個本機工具已載入（`score2audio_doctor`、`score2audio_ingest`、`score2audio_audit`、`score2audio_pack`、`score2audio_apply_patch`、`score2audio_semantics`、`score2audio_render_verify`、`score2audio_panel`）。直接用自然語言下指令即可：

> 「請先用 `score2audio_doctor` 檢查我的環境，然後幫我把 `D:\Scores\my-piece.pdf` 匯入到 `D:\Scores\job-01`，跑稽核與雙邊裁圖，針對有疑點的小節做視覺校對並用受控補丁修正，最後渲染成 MP3。」

---

### 路線 C｜支援本地 Agent Skill 的訂閱 AI（Antigravity / Claude Code / Codex / Gemini CLI）

**適用對象**：使用具終端機執行能力的訂閱型 AI 開發／代理工具。

本專案已內建完整 Agent Skill：
- 主規則檔：[`skills/score2audio/SKILL.md`](skills/score2audio/SKILL.md)
- 自動同步之補丁 Schema：[`skills/score2audio/references/patch-schema.json`](skills/score2audio/references/patch-schema.json)
- 錯誤碼與處置對照：[`skills/score2audio/references/error-codes.md`](skills/score2audio/references/error-codes.md)

**安裝方式**：
1. 先依上方步驟安裝好 `.venv` 與 `pip install -e ".[all]"`，並確保 `score2audio` 在啟動 AI 的終端機 `PATH` 中可用。
2. 依你使用的 AI 工具載入 Skill：
   - **直接於專案目錄開啟**（Antigravity / Claude Code / Codex CLI / Gemini CLI）：AI 可直接讀取 `skills/score2audio/SKILL.md` 並依 6 階段護欄流程操作 `score2audio` CLI。
   - **全域安裝（讓你在任意資料夾都能呼叫）**：將 `skills/score2audio` 資料夾複製或軟連結至對應工具的全域 skills 目錄（例如 `~/.claude/skills/score2audio`、`~/.codex/skills/score2audio` 或 `~/.gemini/skills/score2audio`）。
3. 提醒 AI：「請依照 `score2audio` skill 的流程，將 `<樂譜路徑>` 轉換並驗證成 MP3，工作目錄請建在 repo 之外。」

---

## 命令列（CLI）常用指令速查

```bash
# 1. 匯入 PDF / MusicXML 到不可變工作目錄（掃描譜可加 --alt-omr homr）
score2audio ingest "score.pdf" --job "D:\Scores\job-01" --json

# 2. 確定性初篩（八度線、音頭對照、合併小節、連音提醒、雙引擎差異）
score2audio audit "D:\Scores\job-01" --json

# 3. 切出疑點小節局部裁圖與 XML 片段（產生 ai-review-pack.zip，不含整份 PDF）
score2audio pack "D:\Scores\job-01" --json
# 若要針對特定小節補切裁圖（例如 A2 反推的小節）：
score2audio pack "D:\Scores\job-01" --extra-measure 12 --extra-measure 24 --json

# 4. 驗證並原子套用 AI（或人工）產出的 score2audio-patch-v1 補丁
score2audio apply "D:\Scores\job-01" --patch "./patch.json" --min-confidence 0.85 --json

# 5. 匯出演奏語意摘要（反覆、速度、踏板、歌詞／力度混淆、隱藏力度覆寫）
score2audio semantics "D:\Scores\job-01" --json

# 6. MIDI 前置檢查、MuseScore 渲染與分層驗收（可選 --reference-audio 或 --oracle）
score2audio render "D:\Scores\job-01" --format mp3 --strict --json
score2audio render "D:\Scores\job-01" --format mp3 --reference-audio "D:\Scores\ref.mp3" --json

# 7. 產生零外部連線的離線並排 HTML 審核頁，或啟動 inbox/ 存檔自動續跑
score2audio panel "D:\Scores\job-01" --patch "./patch.json"
score2audio watch "D:\Scores\job-01"
```

---

## 建立獨立逐音基準

使用 `score2audio oracle` 從原譜裁圖獨立讀譜，先固定答案，再比較候選 MIDI。詳見[讀譜格式、局部驗收和全曲編譯](docs/oracle-builder.md)。

## 實機環境健檢與端到端自測

```bash
# 檢查外部引擎路徑與 Python 選配套件
score2audio doctor

# 執行實機端到端自檢（測試中文空白路徑渲染、FFmpeg 解碼、連音前置、MIDI Oracle v2 與雙邊裁圖）
score2audio selftest --out selftest-report.json

# 一併測試 Audiveris 實際轉譯 PDF
score2audio selftest --include-omr --out selftest-report.json
```

---

## 資安防護與版權／隱私隔離

- **本機優先與嚴格隔離**：GUI 嚴格僅綁定 `127.0.0.1`，具備 DNS Rebinding 防護、每階段 CSRF Token + Origin 驗證、無 `unsafe-inline` 嚴格 CSP 與零 `innerHTML`；MCP Server 支援 `SCORE2AUDIO_MCP_ROOT` 根目錄鎖定。
- **反惡意輸入護欄**：阻斷 XML XXE / 內部 DTD、MXL Zip Bomb、PDF 頁數超限（`MAX_PDF_PAGES = 100`）、高像素解壓炸彈（`MAX_IMAGE_PIXELS = 40M`）與 Windows `.bat/.cmd` 參數注入。
- **資料與版權隔離**：請勿將購買或私人樂譜 PDF、衍生 MusicXML、MIDI、音檔或含裁圖的 HTML 加入 git；所有工作目錄請放在 repo 外部路徑（GUI 預設的 `score2audio-gui-jobs/` 已加入 `.gitignore`）。
- 完整安全通報與稽核紀錄請參閱 [SECURITY.md](SECURITY.md) 與 [docs/SECURITY-AUDIT.md](docs/SECURITY-AUDIT.md)。

---

## 開發與自動化測試

```bash
# Windows (CMD)
set PYTHONPATH=src;.
python -m unittest discover -s tests -v

# macOS / Linux
PYTHONPATH=src:. python3 -m unittest discover -s tests -v

# 若已安裝 pytest
pytest -v -m "not real_engines"
```
