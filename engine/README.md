# Score2Audio 0.3.1 預覽｜匯出前檢查連音群

這是 v0.3 小更新，保留原有的辨識、MusicXML 檢查及匯出參數。**只加檢查，不猜著調拍、不自動改譜。** 遇到有連音群的譜時，先讓 MuseScore 試讀並建立 MIDI。建立不了，就停在音訊匯出之前。報告會列出可疑的三連音分組，另存的原始辨識譜可以繼續用來校譜。

## 為什麼要這一關？

《Perfect》第一次轉出的辨識譜有兩處三連音分組不對。整節的拍數和音符頭數都沒變，舊檢查沒有攔住；直到 MuseScore 嘗試匯出才拒絕。加入這一關後，原辨識譜在 MIDI 檢查就被擋住，修正版正常匯出。這並不是逐音、逐表情的驗收。

## 如何試

請另解壓到新資料夾，不必覆蓋以前的 v0.3。附的執行檔是 Windows x64，需要 .NET 8 Runtime；轉 PDF 仍需 Audiveris，匯出音訊與 MIDI 前置檢查需要 MuseScore 4。

```powershell
$env:SCORE2AUDIO_MUSESCORE = 'C:\Program Files\MuseScore 4\bin\MuseScore4.exe'
.\bin\score2audio.exe ".\samples\tuplet\bad-equal-total.musicxml" --strict --out ".\測試輸出"
.\bin\score2audio.exe ".\samples\tuplet\good-triplets.musicxml" --strict --out ".\測試輸出"
.\bin\score2audio.exe ".\samples\tuplet\good-mixed-triplets.musicxml" --strict --out ".\測試輸出"
```

在自動續跑工具裡，把原本的 `--score2audio` 路徑換成這版執行檔即可。若還有疑點，修完再存為 `confirmed.musicxml`，原工作可自行續跑。新檢查不需要連網，也沒有 AI。

- `report.json` 的 `rhythmAdvisories` 用來定位可疑的三連音標記，有頁碼、譜表與聲線。合法的特殊寫法不一定有錯，所以這欄**本身不阻擋**、不當作正確性判定。
- `rhythmPreflight` 為 `passed`、`blocked`、`not_run` 或 `not_needed`。僅核對的 `--review-only` 不啟動 MuseScore；有連音群時寫提示但不宣稱已驗證播放。
- 前置失敗時保留 `recognized.musicxml` 與 `rhythm-preflight.*.log`，不啟動 MP3／WAV 匯出。包括 MuseScore 版本、無法啟動等問題也會阻擋，失敗並不表示每次都是譜錯。
- 能建立 MIDI 只證明渲染可讀；如果辨識程式把合法的節奏讀成另一個也能播的寫法，還是要和原譜比。

## 實測範圍

- 自製三份雙聲部 6/8 測試譜：每小節兩手合計都分別是 3 個四分音符；錯例擋下、一般的三連音與混合時值三連音皆通過。兩份通過樣本的 22 個 MIDI 起拍／音高事件各以手工標準完整比對。
- 真實譜《Perfect》：PianoMode 未修辨識譜報出第 **122、125 個小節**（紙面編號 **121、124**）的分組疑點，原譜音頭對照沒有報錯，但 MIDI 檢查攔截，未啟動音訊匯出。人工修正版通過，產出可解碼的 4:15 MP3。
- 不包含付費 PDF 或其衍生檔。Linux 完成真實渲染與驗證；Windows x64 執行檔已建置，未在實機上起動。
