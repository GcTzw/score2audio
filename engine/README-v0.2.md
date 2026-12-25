# 譜到聲 Score2Audio

本機把雙手鋼琴五線譜 PDF 轉成可校訂的 MusicXML 與練琴用 MP3／WAV。此版本是 CLI v0.2 原型。需求、驗收與後續里程碑見 [需求規格](docs/Score2Audio-SRS.md)。

## Windows 快速開始

1. 安裝 [.NET 8 Runtime x64](https://dotnet.microsoft.com/en-us/download/dotnet/8.0/runtime)、[Audiveris](https://github.com/Audiveris/audiveris/releases) 和 [MuseScore Studio](https://github.com/musescore/MuseScore/releases)。Audiveris 建議選有 console 的 Windows 安裝版本，方便看到日誌；兩套工具請先各開一次，完成所需的初始設定。
2. 解開 ZIP，在含 `bin` 的目錄開啟 PowerShell。按實際安裝路徑填入兩套工具的 exe，不是捷徑或 .bat。
3. 用附的示範譜先驗證，再換成自己的 PDF。

```powershell
$env:SCORE2AUDIO_AUDIVERIS = 'C:\實際安裝位置\Audiveris.exe'
$env:SCORE2AUDIO_MUSESCORE = 'C:\實際安裝位置\MuseScore4.exe'
.\bin\score2audio.exe "samples\Practice-Demo.pdf" --format mp3
.\bin\score2audio.exe "samples\Practice-Demo.musicxml" --format wav --tempo 76
```

輸出位於 `score2audio-output` 下新建的工作資料夾；成功時會印出演奏檔的完整路徑。PDF 辨識結果請先對照原譜；在 MuseScore 開啟 `recognized.musicxml`、修訂並另存成 MusicXML，就能將修正版直接傳給 CLI。已有可播放速度的樂譜不會被 `--tempo` 覆寫。

```powershell
.\bin\score2audio.exe "我的修正版.musicxml" --format mp3 --out "C:\Piano\練習音檔"
```

真實 PDF 若報錯，可查看工作資料夾的 `report.json`、`audiveris.*.log` 和 `musescore.*.log`。輸出分出多首、沒有音符或格式有問題不會當成功。報告不證明每個音與跨頁順序都正確。目前沒有 WPF 視窗、不支援手寫／總譜、不上傳樂譜。工具與音源沒有隨包分發。

## 從原始碼建置

```powershell
dotnet build src -c Release
dotnet publish src -c Release -r win-x64 --self-contained false -o bin
```

Linux 模擬整合測試（驗證流程契約，非辨識率）：

```sh
python3 tests/smoke.py dotnet src/bin/Release/net8.0/score2audio.dll
```

驗證紀錄及尚未驗收項目見 [驗證紀錄](docs/Verification.md)。建議不把私人樂譜、輸出音檔、日誌或機器路徑提交到 Git；已附 `.gitignore` 做基本排除。

## v0.2：讀譜解析度與校對警示

- `--pdf-dpi 300|350|400`：預設仍是 300。較高解析度會變慢，不一定讀得更準。
- `--strict`：碰到八度記號只開不關、來源與轉換結果的小節／音頭數有差異時，停止匯出音檔。仍保留 MusicXML 與報告讓人校訂。不加此選項可輸出試聽版，報告照樣記疑點。
- `--reference-counts`：另提供來自 PDF 向量內容的獨立逐頁、逐小節音頭數。CLI 對 PDF 會核對對照 JSON 內的 SHA-256，避免拿錯版本。未提供這個參數時，只做 MusicXML 結構檢查，不能自動定位漏音。
- 音頭數相同仍可能有音高、時值、聲部、和弦或跨頁錯讀；這不是逐音驗收，也不會自動猜補音符。遇到 8va／8vb 問題，應對照 PDF 找到實際結束位置，不應假設在小節末結束。

### Windows 範例

先安裝依賴並設定 Audiveris 和 MuseScore 路徑（見前文）。若要產製對照 JSON，另需 Python 3.11+ 和 `pdfplumber`，可用 `python -m pip install pdfplumber`。目前只接受已驗證過的 MuseScore 3.4.x／4.3.x 向量版面；不是所有同版號譜面都一定符合。掃描或無法驗證版面時，工具會拒絕產生對照檔，請用人工校對。

```powershell
python tools/vector_note_counts.py "我的樂譜.pdf" "note-counts.json"
.\bin\score2audio.exe "我的樂譜.pdf" --pdf-dpi 400 --reference-counts "note-counts.json" --strict
```

不需 Python 就能使用 CLI、調 DPI 和檢查八度記號。詳見 [v0.2 對照結果](docs/Recognition-v0.2.md)。
