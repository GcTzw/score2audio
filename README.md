# Score2Audio v2｜譜到聲

本機優先、跨平台（Windows / macOS / Linux）的五線譜轉驗證音檔工具鏈，透過**確定性工具轉譯／驗收**與**可重複使用的 AI Agent Skill 主動視覺及樂理補強**交錯協作，在不將私人整份 PDF 上傳雲端的前提下提升轉譜精準度。

完整設計規格見 [docs/Score2Audio-v2-SDD.md](docs/Score2Audio-v2-SDD.md)。

## 核心特色

- **單一純 Python 3.11+ 架構**：移除舊版 `.NET 8` 雙棧依賴與重複程式碼，收斂為統一 `score2audio` CLI 與選配本機 MCP Server。
- **Windows ＋ macOS 一等公民**：自動探測兩大平台的 `MuseScore 4`、`Audiveris`、`FFmpeg` 與選配副 OMR 引擎路徑，內建 `score2audio doctor --json` 環境健檢。
- **確定性護欄守門**：SHA-256 檔案指紋綁定、不可變工作版本庫、向量 PDF（MuseScore / Doremi / SMuFL）與雙 OMR 差異定位、連音群 MIDI 前置檢查、MIDI Oracle v2 與 A2 音域／雙向覆蓋率比對。
- **受控宣告式補丁（`score2audio-patch-v1`）**：AI 不直接自由改寫 MusicXML，只能透過白名單操作＋`before` 樂觀鎖＋小節拍數守恆驗證套用；低信心或衝突自動轉交離線並排 HTML 人工拍板。
- **本地 Agent Skill 優先**：內建 [`skills/score2audio/SKILL.md`](skills/score2audio/SKILL.md)（含自動產生的 JSON Schema 與錯誤碼對照），可直接交由支援本機工具的訂閱型 AI（Antigravity、Gemini CLI、Claude Code、Codex CLI 等）重複執行。

## 快速安裝（Windows / macOS / Linux）

需要 Python 3.11+，以及本機外部引擎 **MuseScore Studio 4**、**FFmpeg**，轉 PDF 另需 **Audiveris**（可選搭 `homr` 或 `oemer` 作為第二 OMR 引擎）。

```bash
# 基本安裝（核心 CLI、規則引擎、補丁引擎、MIDI Oracle、離線面板）
uv pip install -e .

# 完整建議安裝（含向量 PDF 解析／裁圖、A2 音訊比對、本機 MCP Server）
uv pip install -e ".[all]"

# 選配第二 OMR 引擎（掃描譜雙引擎交叉比對）
uv pip install -e ".[alt-omr-homr]"   # 或 .[alt-omr-oemer]

# 檢查跨平台環境與外部引擎路徑
score2audio doctor

# 啟動本機友善圖形介面（僅綁定 127.0.0.1，自動開啟瀏覽器）
score2audio gui
```

## 本機圖形介面（Studio GUI）

不想操作命令列時，可直接執行 `score2audio gui`（或 `score2audio-gui`），會在本機 `127.0.0.1` 啟動零外部網路請求的圖形工作站並自動開啟預設瀏覽器：

- **拖放匯入**：直接拖放 PDF / MusicXML / MXL 並自動執行 OMR 與確定性稽核。
- **並排裁圖檢視**：一鍵產生原譜與 MuseScore 雙邊裁圖（點擊可放大）、下載不含原譜的 `ai-review-pack.zip` 或開啟獨立離線審核頁。
- **補丁套用與語意檢查**：貼上或上傳 `score-patch.json` 並即時檢視把關結果與演奏語意摘要。
- **即時渲染與內建試聽**：一鍵輸出 MP3 / WAV，驗證通過後直接在頁面內建播放器試聽與下載。
- **環境診斷與一鍵自測**：頂部即時顯示 Audiveris / MuseScore 4 / FFmpeg 狀態，可一鍵執行 `doctor` 與 `selftest`。

```bash
# 預設綁定 127.0.0.1:8765，工作檔存於 ./score2audio-gui-jobs
score2audio gui

# 自訂連接埠或工作資料夾
score2audio gui --port 8765 --workspace "D:\Scores\jobs"
```

## 常用指令（工具 × AI 混合閉環）

```bash
# 1. 匯入 PDF / MusicXML 到不可變工作目錄（掃描譜可加 --alt-omr homr）
score2audio ingest "score.pdf" --job "./job-01" --json

# 2. 確定性初篩（八度線、音頭對照、合併小節、連音提醒、雙引擎差異）
score2audio audit "./job-01" --json

# 3. 切出疑點小節局部裁圖與 XML 片段（不含整份 PDF）
score2audio pack "./job-01" --json

# 4. 驗證並原子套用 AI（或人工）產出的 score2audio-patch-v1 補丁
score2audio apply "./job-01" --patch "./patch.json" --min-confidence 0.85 --json

# 5. 匯出演奏語意摘要供 AI 第二輪審查（反覆、速度、踏板、歌詞／力度混淆）
score2audio semantics "./job-01" --json

# 6. MIDI 前置檢查、MuseScore 渲染與分層驗收
score2audio render "./job-01" --format mp3 --strict --json

# 若需人工拍板：產生零外部連線的離線並排 HTML，或啟動 inbox/ 自動續跑
score2audio panel "./job-01" --patch "./patch.json"
score2audio watch "./job-01"
```

## 實機環境驗證（Windows / macOS）

安裝完外部引擎（MuseScore 4、FFmpeg，轉 PDF 另裝 Audiveris）與 Python 套件後，直接執行單一自檢指令，自動驗證中文空白路徑渲染、FFmpeg 音量解碼、連音群 MIDI 前置、MIDI Oracle v2 與雙邊裁圖面板：

```bash
# 檢查外部引擎路徑與 Python 選配套件
score2audio doctor

# 執行實機端到端自檢並輸出報告（若也要測 Audiveris 轉 PDF 請加上 --include-omr）
score2audio selftest --out selftest-report.json
```

## 測試

```bash
python3 -m unittest discover -s tests -v
# 若已安裝 pytest：
pytest -v -m "not real_engines"
```

## 資料隔離

專案僅保留程式、文件、Skill 範本與自製測試素材（`tests/fixtures/`）。請勿將購買或私人樂譜 PDF、衍生 MusicXML、MIDI、音檔或含裁圖的 HTML 加入 git；所有工作目錄請放在 repo 外部路徑。
