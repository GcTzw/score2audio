# Score2Audio｜譜到聲

將使用者提供的五線譜 PDF 轉換成 MusicXML 與演奏音檔，並逐步驗證音高、節奏、表情及播放結果。**本機優先**：私人樂譜與錄音留在本機，不需上傳到網站。此版本是實驗預覽，不能保證任意 PDF 或真人表情完全一致。

## 專案結構

| 目錄 | 功能 |
| --- | --- |
| [engine](engine/README.md) | .NET 8 CLI v0.3.1，Audiveris PDF 辨識、MusicXML 檢查、MuseScore 音訊匯出及連音群前置檢查 |
| [review-panel](review-panel/README.md) | 離線 HTML 並排檢核與具來源依據的速度修正 |
| [playback-review](playback-review/README.md) | r2 自動續跑、MIDI 獨立標準與播放驗收 |
| [Audio Review A2](playback-review/AUDIO-REVIEW.md) | 本機參考音檔比對、音域與雙向對齊覆蓋率 |
| [docs](docs/Score2Audio-SRS.md) | 原始需求與規劃 |

## Windows 開發者快速開始

安裝 .NET 8 SDK、Python 3.11+、Audiveris、MuseScore Studio 4、FFmpeg。安裝相依元件後可離線處理樂譜。

```powershell
dotnet publish engine/src/score2audio.csproj -c Release -r win-x64 --self-contained false -o engine/bin
py -m pip install -r review-panel/requirements.txt
py -m pip install -r playback-review/requirements-audio-review.txt
.\engine\bin\score2audio.exe --help
```

依 [engine README](engine/README.md) 和 [review-panel README](review-panel/README.md) 設定本機工具路徑，先使用附帶的自製測試譜。再使用 [playback-review README](playback-review/README.md) 的自動續跑指令（從 playback-review 目錄執行，設定實際 exe 路徑）。音訊比較可選用本機使用者有權使用的固定參考檔；不擷取網站錄音。

```powershell
py playback-review/tests/test_alignment_coverage.py
```

## 目前限制

- 目前流程含人工確認與規則式驗收，不是已完成的全自動 AI 校譜。PianoMode 交叉比對為可選工作流程，尚非所有 PDF 都能自動雙引擎比對。
- PDF 音頭總數相同不代表音高、起拍、時值與連音相同；需要獨立來源證據。無獨立播放標準的結果僅是試聽。
- A2 比對指標不是逐音正確率、也不是對真人演奏的一致度百分比；資料不同編曲或對齊不足時不可作全曲排名。
- Windows 完整整合、任意版型、多樂器、真人表情驗證仍待改善。

## 資料隔離

專案僅保留程式、文件、自製測試素材。不要將購買或上傳的譜、原始音訊、衍生 MusicXML、MIDI、試聽 MP3 或包含裁圖的 HTML 加入 git；輸入及工作目錄使用 repo 外部路徑。不要提交 API 金鑰或下載的第三方工具。範例樂譜僅供測試；原始碼授權尚未選定。
