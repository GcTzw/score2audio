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
6. [建立獨立逐音基準與驗證等級（Oracle Builder）](#建立獨立逐音基準與驗證等級oracle-builder)
7. [實機環境健檢與端到端自測](#實機環境健檢與端到端自測)
8. [資安防護與版權／隱私隔離](#資安防護與版權隱私隔離)
9. [開發與自動化測試](#開發與自動化測試)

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

重啟後你會看到 10 個本機工具已載入（`score2audio_doctor`、`score2audio_ingest`、`score2audio_audit`、`score2audio_pack`、`score2audio_diff`、`score2audio_ack`、`score2audio_apply_patch`、`score2audio_semantics`、`score2audio_render_verify`、`score2audio_panel`）。直接用自然語言下指令即可：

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

# 2. 確定性初篩（八度線、反覆/房號、多聲部超拍、譜號音域異常、伴奏層漏音、音頭對照與雙引擎差異）
score2audio audit "D:\Scores\job-01" --json
# 若要連 warning 一併視為阻擋門檻：
score2audio audit "D:\Scores\job-01" --strict --fail-on warning --json

# 3. 切出疑點小節局部裁圖與 XML 片段（自動支援向量 PDF 與 Audiveris .omr 裁圖，不含整份 PDF）
score2audio pack "D:\Scores\job-01" --json
# 手動指定小節複核（標記為 MANUAL_REVIEW_MEASURE）：
score2audio pack "D:\Scores\job-01" --extra-measure 121 --extra-measure 125 --json
# 若為 A2 參考音訊反推的疑點小節：
score2audio pack "D:\Scores\job-01" --extra-measure 12 --extra-source audio_a2 --json

# 4. 驗證並原子套用 AI（或人工）產出的 score2audio-patch-v1 補丁（自動輸出 patch-rNNN-diff.json）
score2audio apply "D:\Scores\job-01" --patch "./patch.json" --min-confidence 0.85 --json

# 4b. 比對修補前後差異（音高 / 時值 / 延音 / 結構改動）並產生「原譜 / 修補前 / 修補後」三欄驗證 HTML
score2audio diff "D:\Scores\job-01" --panel --json

# 4c. 對「已目視原譜確認無誤」的 warning / advisory 加上綁定該小節 XML 雜湊的複核註記（嚴格禁止靜音 blocker）
score2audio ack "D:\Scores\job-01" --measure 78 --code CLEF_REGISTER_ANOMALY --note "原譜確為 Db1 低音八度" --json
score2audio ack "D:\Scores\job-01" --list --json

# 5. 匯出演奏語意摘要（反覆、速度、踏板、歌詞／力度混淆、隱藏力度覆寫）
score2audio semantics "D:\Scores\job-01" --json

# 6. MIDI 前置檢查、MuseScore 渲染與分層驗收（可選 --reference-audio 或 --oracle）
score2audio render "D:\Scores\job-01" --format mp3 --strict --json
score2audio render "D:\Scores\job-01" --format mp3 --strict --fail-on warning --json
score2audio render "D:\Scores\job-01" --format mp3 --reference-audio "D:\Scores\ref.mp3" --json
score2audio render "D:\Scores\job-01" --format mp3 --strict --oracle "D:\Scores\reference\oracle.json" --json

# 7. 產生零外部連線的離線並排 HTML 審核頁，或啟動 inbox/ 存檔自動續跑
score2audio panel "D:\Scores\job-01" --patch "./patch.json"
score2audio watch "D:\Scores\job-01"
```

---

## 建立獨立逐音基準與驗證等級（Oracle Builder）

一般的 MIDI 拍長與起音數覆蓋率只能確認「有沒有少彈或多彈」，但若沒有**獨立於 OMR 之外的標準答案**，仍無法保證每個音高與起音都與原譜逐音一致。

`score2audio oracle` 提供一套**來源隔離、雜湊防篡改**的獨立讀譜與逐音驗收流程（完整欄位規格請見 [`docs/oracle-builder.md`](docs/oracle-builder.md)）：

> **獨立性原則**：交給讀譜者（人工或全新 AI 對話）時，只能提供 `oracle prepare` 產出的原譜裁圖與空白 `reading.json`，**絕不可**把 OMR 產出的 MusicXML、補丁或候選 MIDI 混給讀譜者，避免「自己改考卷」。
>
> **修譜依據與最終驗收基準分離**：若某份 `independent_ai` 盲讀被用來產生修譜補丁，該份讀譜即成為「修譜依據」，**不可再直接拿來宣稱最終獨立驗收通過**（否則雙方共同誤讀會被「零差異」掩蓋）。最終驗收應由未參與修譜的獨立讀譜者或人工確認，並逐聲部重點檢查空心符頭（二分／附點二分）、小節內延音線、休止符下方的持續長音與放音時刻。

### 標準操作流程（5 步驟）

```bash
# 1. 從原譜 PDF 切出所有小節原譜裁圖並建立空白讀譜表（與 OMR 辨識音符完全隔離）
score2audio oracle prepare "D:\Scores\score.pdf" --out "D:\Scores\reference" --json

# 2. 複製 reading.json 為 work.json，請人工或獨立讀譜者逐節填入拍號、調號與音符／休止事件
#    （可用 `score2audio schema reading` 檢視完整 JSON Schema）

# 3. 匯入讀譜草稿（支援分批提交；會寫入不可變編號快照 reading-0001.json 並驗證所有裁圖 SHA-256）
score2audio oracle import "D:\Scores\reference" "D:\Scores\reference\work.json" --json

# 4. 稽核讀譜表（檢查涵蓋率、信心門檻 >= 0.85、每聲部拍值守恆、和弦不重複與跨小節延音閉合）
score2audio oracle audit "D:\Scores\reference" --json
# 若目前只讀完特定幾小節，可先做局部稽核與局部 MIDI 抽驗（成功回報 partial_match）：
score2audio oracle audit "D:\Scores\reference" --measure 30 --measure 31 --json
score2audio oracle compare "D:\Scores\reference" "D:\Scores\candidate.mid" --measure 30 --measure 31 --panel --job "D:\Scores\job-01" --json

# 5. 全曲讀譜就緒後，編譯為 oracle.json（v1 驗音高/起音/速度/力度差；v2 另驗放鍵區間與踏板）並交給 render 嚴格驗收
score2audio oracle compile "D:\Scores\reference" --format v1 --json
score2audio oracle compare "D:\Scores\reference" "D:\Scores\candidate.mid" --format v1 --panel --job "D:\Scores\job-01" --json
score2audio render "D:\Scores\job-01" --format mp3 --strict --oracle "D:\Scores\reference\oracle.json" --json
```

- 若 `audit` 列出 `MEASURE_DURATION_UNDERFILL`，請先核對該小節的休止符與聲部終點。這項警告只檢查有明確單一拍號的內部小節，略過首尾、隱含小節與第 0 小節。即使 MIDI 覆蓋率達 100%，辨識譜本身仍可能少拍。
- `midi_check.onset_shift` 標出最長的連續同音高組合偏移（搜尋前後兩拍，至少六組起音，至少一半與原位置不同）。`offset_quarters` 以實際位置減預期位置，負數代表提早。先從兩個起點附近查起，修正後重跑完整比對。
- `semantics` 的 `note_review` 列出和弦內部分延音及短於十六分音符的非連音音符。`source_review` 會在原譜雜湊相符且向量小節數一致時，比對支援的力度字形、列出缺少對應字形的裝飾音與延長記號，並提示全譜找不到反覆點的反覆房。掃描譜、未支援字型或特殊排版可能漏報。
- `pedal_candidate` 以譜表下方折線推測踩踏、換踏和放踏位置，座標為 PDF 點。請先對照原譜，再以獨立的 v2 `pedalTransitions` 驗收 MIDI。所有候選僅供複核，不會自動修改樂譜。
- 若原譜明示琶音，可在獨立讀譜的小節加入 `"arpeggios": [{"onset":"0","pitches":[60,64,67],"direction":"up","max_spread":"1/4"}]`。拍位與展開上限均以四分音符為單位。第一音須準時，其餘各音依 `up` 或 `down` 依序起奏，展開上限最多一拍，且須落在小節內。未指定的音仍逐音精確比對。報告的 `matched_arpeggios` 列出實際展開長度。
- `replace_measure_voice` 可在事件中用 `"pitch_ties":{"E4":"start"}` 只延長和弦中的指定音。`restore_printed_notation` 用 `before.note_count` 鎖定該譜表有音高的音符數，指定 `target.staff`、`onset_quarter` 及 `after.mark`（`arpeggiate` 或 `fermata`）。
- `replace_octave_boundaries` 會替換整個小節的八度線端點。`before.shifts` 依 XML 順序列出原有的 [譜表、類型、編號]，例如 `[["1","down","1"]]`。`after.boundaries` 以 `[["3/2","down"],["4","stop"]]` 指定目標譜表的拍位與類型。可在不同小節分別放置起點與終點，產生的八度線編號為 1、大小為 8。
- `semantics` 的 `wedges` 和 `wedge_issues` 記錄漸強弱線的拍位、缺失端點、重疊及長度異常。可用獨立讀譜的 `velocityGap` 驗收指定起音的力度差。
- `oracle compare --panel` 會產出離線可開的 `comparison.html`；加上 `--job <job_dir>` 會在同一頁面並排顯示「原譜裁圖 / 初次辨識 / 目前版本 / 獨立讀譜事件 / 差異明細」。
- `render --oracle` 會強制核對 `oracle.json` 的 `provenance.pdf_sha256` 與小節數是否與當前工作完全一致，防止誤拿別份樂譜的基準檔驗收。

### 渲染報告的驗證證據等級（`evidence_level`）

成功渲染後，`verification-report.json` 會依實際完成的證據深度回報 `evidence_level`：

| `evidence_level` | 意義與達成條件 |
| --- | --- |
| `preview_ready` | 完成音訊渲染與基本檢查，尚未通過無疑點嚴格模式或尚缺獨立基準（僅供試聽）。 |
| `structure_verified` | `--strict` 渲染通過、0 稽核疑點與連音提醒、且 MIDI 播放覆蓋率驗證通過。 |
| `cross_checked` | 符合 `structure_verified`，且額外完成第二套 OMR 引擎（`--alt-omr` / `--compare-score`）交叉比對。 |
| `verified_oracle` | 通過與原譜 PDF 雜湊綁定的全曲獨立 `oracle.json` MIDI 逐音驗收。 |
| `human_verified` | 通過全曲 `oracle.json` 驗收，且讀譜表中**全部小節皆標記為 `human_confirmed`（具名人工覆核）**。 |

---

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
# 推薦：使用 pytest 執行完整測試套件（含 unittest 與 oracle builder 測試）
pytest -v -m "not real_engines"

# Windows (CMD) 亦可使用 unittest 執行標準單元測試
set PYTHONPATH=src;.
python -m unittest discover -s tests -v

# macOS / Linux
PYTHONPATH=src:. python3 -m unittest discover -s tests -v
```

---

## 授權與第三方工具（License & Third-Party Tools）

- **本專案授權**：Score2Audio 採用 [**GNU Affero General Public License v3.0 (AGPL-3.0)**](LICENSE) 釋出。任何人可自由使用、修改與散佈，但若修改並散佈或透過網路提供服務（SaaS），須依 AGPL-3.0 條款公開對應原始碼。
- **核心與常用選用 Python 套件**（皆為寬鬆授權）：`click`（BSD-3-Clause）、`pydantic`（MIT）、`Pillow`（MIT-CMU）、`pdfplumber`（MIT）、`pypdfium2`（Apache-2.0 / BSD-3-Clause）、`numpy`（BSD-3-Clause）、`scipy`（BSD-3-Clause）、`mcp`（MIT）。
- **外部獨立工具與選用 OMR 引擎**（未內嵌於本倉庫，由使用者自行安裝，各自適用原授權）：
  - `Audiveris`：AGPL-3.0
  - `MuseScore 4`：GPL-3.0
  - `FFmpeg`：LGPL-2.1+ 或 GPL-2.0+ / GPL-3.0（視發行版本而定）
  - `homr`（`[alt-omr-homr]`）：AGPL-3.0（程式碼附閉源 App 附加許可；訓練碼為 AGPL-3.0，模型權重為 CC BY-SA 4.0）
  - `oemer`（`[alt-omr-oemer]`）：MIT（程式碼；預訓練權重之商用授權請另行確認上游說明）
- **著作權提醒**：軟體授權不包含您輸入之樂譜 PDF 或其衍生作品的著作權；使用前請確認相關樂譜之合法授權。

