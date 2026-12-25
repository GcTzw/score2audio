# Score2Audio v0.3 Preview｜離線校譜

先定位疑點，不替使用者改譜。不含生成式 AI 模型或任何 API。v0.2 可繼續獨立使用；本 ZIP 不包含付費譜或由其產生的 MusicXML／音檔。

## Windows 使用

解壓縮，用 PowerShell 進到本資料夾。執行檔需要 **Windows x64 與 .NET 8 Runtime**。僅校譜的 MusicXML 路徑不需要 Audiveris 或 MuseScore。要從 PDF 辨識需另裝 Audiveris，要輸出音檔需另裝 MuseScore 4，參見 [既有轉檔參數](../README-v0.2.md)。Windows 已打包，但沒有在 Windows 實機執行過。

### 已有兩份辨識結果：先做差異報告

```powershell
.\bin\score2audio.exe .\a.musicxml --review-only --compare-score .\b.musicxml --out .\review
```

新工作資料夾有 `review.md`、`report.json`、`recognized.musicxml`。兩份結果不同只代表有疑點，不表示哪份正確。小節數或編號不一致時不硬做逐音符對齊。同一小節可比音高、起拍、時值、譜表和裝飾音標記，不檢查所有演奏符號。

### 對照數位 PDF（可選）

先安裝 Python 3.11+ 和 pdfplumber：`py -m pip install pdfplumber`。相依套件裝好後，即可斷網再處理付費譜。

```powershell
py .\tools\vector_review.py .\score.pdf .\reference.json
.\bin\score2audio.exe .\result.musicxml --review-only --reference-counts .\reference.json --source-pdf .\score.pdf --strict --out .\review
```

若從 PDF 直接跑 Audiveris，第一個參數改成 `score.pdf`、移除 `--source-pdf`，指向 Audiveris 執行檔。要直接轉音檔可拿掉 `--review-only`；搭配 `--strict` 時，偵測到疑點會停止音訊匯出並保留辨識譜。僅校譜時 `--strict` 有疑點回傳 4，但仍寫出報告，不需啟動 MuseScore。

- 向量對照目前只支援已測試的 MuseScore 3.4.x／4.3.x 排版，以及一種 Musicnotes Doremi 排版。無法辨認的版型會拒絕建立對照。封面及空白頁請先移除，對照與轉檔須用同一份 PDF。
- Musicnotes Doremi 的明確四分音符速度標記是候選，不保證時刻；其他版型的速度不宣稱可檢查。未比對是否所有同值速度標記都在正確起拍。
- 合併候選須在音頭數序列能唯一對齊時才列出。對不上的時候只回報總小節數差異，不猜位置。音頭相同仍可能音高或節奏錯誤。
- 沒有自動校正，也沒有第三方網路呼叫。使用 PianoMode 作第二來源時，付費譜仍請確定在網路隔離的瀏覽器完成；本工具不代開網站或控制外部程式是否連網。

## 驗證與發布門檻

- 真實檔案（同一份已知測試譜，不是盲測）：PianoMode 133 對 136 小節，定位原譜第 1–2、5–6、131–132 小節三組合併候選；Audiveris 找到第 65 小節 11 對 10 個音頭；兩者都提示第 1、43 小節速度。以原先人工校過的版本當控制，未報上述錯誤。單次比對核心約 0.1 秒，不含辨識或人工核對。
- 隨機植入 32 個合成病例，在檢查程式執行時不提供答案：8 份無變更、8 份多音頭、8 份兩節合併、8 份速度標記遺失。指定警示 24/24，控制組 0/8 誤報；另有 5 項校譜的邊界測試，以及既有 19 項 CLI 契約測試。不是跨曲目盲測，不可當實際辨識準確率。
- **已跨過「可以做實驗版」的功能門檻，還沒跨過正式取代人工校譜的門檻。** 警示讓這首的 Audiveris 校對從掃描 136 個小節縮小為優先看 3 處；尚未實測使用者人工校對時間、不同排版誤報率或本機視覺 AI 的成效。後續應用同曲不同版本、另外數首未見譜做人工與輔助校對測時，再決定要不要接入 AI 建議。缺證據就不自動修改。

重跑合成回歸（建置專案後）：
```powershell
py .\tests\review.py dotnet .\src\bin\Release\net8.0\score2audio.dll
```

附帶的兩頁自製譜可直接測，不需 Python 或外部引擎（在 Windows 上仍要 .NET 8）：

```powershell
.\bin\score2audio.exe .\samples\Practice-two-pages.musicxml --review-only --reference-counts .\samples\Practice-two-pages-reference.json --source-pdf .\samples\Practice-two-pages.pdf --strict --out .\demo-review
```

交付驗證：Linux 的實際 Audiveris → MuseScore 轉檔仍成功，自製單頁範例約 14 秒 MP3 可解碼且非靜音。用真實測試輸出的 MusicXML 驗證嚴格模式會保留辨識譜、不啟動 MuseScore。共 56 項自動檢查（19 舊＋37 新）。Windows x64 PE 已建置但沒有實機驗證。
