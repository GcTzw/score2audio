# Score2Audio · 速度修正預覽

這是 **v0.3 的可選附加工具**。只補原譜有依據、但辨識漏掉的四分音符速度。原譜、原始 MusicXML 和原有 v0.3 執行檔都不修改。不自動改音符、節奏、八度或小節線。

## 先用自製範例

雙擊 `example\Demo.html`。左側選疑點，對照原譜，指定開始位置，再按「確認這一處」；可以撤銷。第 1 小節的 72 從小節開頭開始，第 3 小節的 96 在距小節開頭 2 個四分音符處。下載修正單後，目錄內的 `example-patch.json` 也是同一組已確認的示例。

## 用自己的 PDF

需要 Python 3.11+、可命令列匯出 .mpos／SVG／PNG 的 MuseScore 4，以及先前的 v0.3。安裝附加套件後，可斷網再處理譜：

```powershell
py -m pip install -r .\requirements.txt
```

在 v0.3 先用 `tools\vector_review.py` 產生原譜的 `reference.json`，再以 `--reference-counts reference.json --review-only` 產出 `report.json`。保留同資料夾內該次的 `recognized.musicxml`。本版的速度修正需要支援的向量版型以及 v0.3 實際找出的速度候選；沒有依據就只顯示疑點，不提供修正。

用附加工具產生自己的 HTML。請代入原始 PDF、原工作資料夾、同一份對照檔及 MuseScore 的實際路徑：

```powershell
py .\panel.py --pdf ".\example\Demo-Source.pdf" --report ".\example\report.json" --reference ".\example\reference.json" --musescore "C:\Program Files\MuseScore 4\bin\MuseScore4.exe" --out ".\我的校譜.html"
```

1. **預覽**：在 HTML 裡選開始位置、確認並下載 JSON。程式只提供小節開頭或首個正向上譜表聲線的音符起拍，沒有預設拍點。畫面上的選項不等於音樂上正確，請以左側原譜為準。
2. **另存**：執行下列指令（範例用自製檔；換成自己的檔案時四個輸入都要對應）。如果先省略 `--apply`、`--score2audio` 和 `--export`，只會印出變更預覽，不寫任何檔案。
3. **嚴格重驗**：加上 `--apply` 後，程式會驗證修正單與 PDF、對照檔、原始 MusicXML 的指紋，寫入新的資料夾，然後跑 v0.3。加上 `--export` 才在通過檢查後匯出 MP3；仍有疑點時，保留副本跟報告、不出音檔。檢查摘要是 `檢查結果.json`。

```powershell
py .\tempo_patch.py --score ".\example\recognized.musicxml" --pdf ".\example\Demo-Source.pdf" --reference ".\example\reference.json" --patch ".\example\example-patch.json" --apply ".\demo-corrected" --score2audio "C:\Score2Audio\bin\score2audio.exe" --musescore "C:\Program Files\MuseScore 4\bin\MuseScore4.exe" --export
```

輸出資料夾須是新路徑。若原本就有速度記號、原譜與辨識的小節數不符、同小節有多個候選，或選到不能安全插入的位置，程式拒絕套用。找不到拍點時，請在 MuseScore 的副本手動改，不要填近似值。人工可以在 MuseScore 另存修正版，再用 v0.3 的 `--source-pdf`、`--reference-counts` 與 `--strict` 重跑。

## 實測

- 《From Now On》：從並排畫面選擇、確認後下載修正單。第 1 小節開頭補 95；第 43 小節開頭後半個四分音符補 110。檢查 MuseScore 的 MIDI，速度事件在第 0、168.5 個四分拍；原始 MusicXML 的指紋未變，修正版除了兩個速度標記的元素以外內容相同。第 65 小節仍有音頭疑點，因此成功阻止 MP3 出檔。
- 自製兩頁譜：兩處速度修正通過嚴格檢查，成功匯出可解碼、非靜音的 MP3。14 個防呆檢查（錯原檔指紋、拒絕覆寫／非法起拍／任意速度等）通過。
- 桌機與手機寬度都實測選起拍、確認、撤銷及下載 JSON，瀏覽器沒有發出外部網路請求。測試在 Linux 執行，尚未在使用者的 Windows 上跑 Python 套件與指定路徑。
- 測試 ZIP 只有自製譜。另發的實譜 HTML 包含原譜裁圖，請留作自用。從那份 HTML 下載的 JSON 只能套到同一版檔案，不能拿去套自製範例或另一次辨識的結果。

`py .\test_guardrails.py` 可以重跑不需 MuseScore 的防呆檢查。
