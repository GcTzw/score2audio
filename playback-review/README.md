# Score2Audio 自動續跑預覽

**開始後不用再輸第二條指令。** 校譜完成，在 MuseScore 另存為工作資料夾的 `confirmed.musicxml`；或把並排 HTML 裡確認並下載的 `score-tempo-patch.json` 存到同一資料夾。工具察覺文件完成寫入後，會另存本次快照、嚴格重驗、渲染及驗聲。下方附 Windows 操作範例。這項工具不改任何原始 PDF、辨識譜或校譜畫面。

## Windows：啟動一次，之後只存檔

準備 Python 3.11+、既有 Score2Audio v0.3（Windows x64、.NET 8 Runtime）、MuseScore 4，以及 FFmpeg。以下命令未在使用者電腦執行；相同工具和參數已在 Linux 測試。安裝先完成，處理譜時可斷網。沒有額外 Python 套件。

```powershell
py .\resume.py --pdf ".\example\自製原譜.pdf" --reference ".\example\原譜對照.json" --job ".\我這次的試跑" --score2audio "C:\Score2Audio\bin\score2audio.exe" --musescore "C:\Program Files\MuseScore 4\bin\MuseScore4.exe" --ffmpeg "C:\FFmpeg\bin\ffmpeg.exe" --oracle ".\example\播放標準.json"
```

- 用 MuseScore 看要校的 MusicXML。用附帶案例測試時，可先將 `仍有音頭差異.musicxml` 存為工作資料夾下的 `confirmed.musicxml`，讓它顯示問題；再用 `仍有音高差異.musicxml` 測試「音頭數正確、播放音高錯」，最後換成 `核對完成-自製譜.musicxml`。這三步都用同一個程式，不必重新啟動。要強制測完整序列，等每次看到狀態再覆存。
- 要試 **HTML 確認速度的路線**，將命令中的 PDF 與對照檔改為 `example-tempo\Demo-Source.pdf` 和 `example-tempo\reference.json`，拿掉 `--oracle`，另選一個新的工作資料夾，再加 `--original ".\example-tempo\recognized.musicxml"`。開啟 `example-tempo\Demo.html`，確認與試譜一致的速度（第 1 小節開頭 72，第 3 小節距開頭兩個四分音符 96），把下載的 `score-tempo-patch.json` 存進工作資料夾。也可用內附 `example-patch.json` 改存成該檔名；啟動中的工具會直接驗證、套用成新的確認稿再續跑。若還有其他疑點，請在 MuseScore 修完，再存成同一份 `confirmed.musicxml`，不要疊用舊修正單。
- 要試 **自己的譜**，先用 v0.3 產出對應的 `reference.json`（支援的向量譜），以及校譜用的 MusicXML／HTML。換掉範例路徑、不使用自製譜的 `--oracle`。若要接收 HTML 修正單，`--original` 必須是生成該 HTML 當時的那份 `recognized.musicxml`。
- 結果在工作資料夾 `latest.json`，各版本在 `run-*`。只有通過該次驗收才有頂層 `可試聽.mp3`。若被擋下，可回去修同一份稿，再覆存確認檔。原譜正確性沒核實的真實輸入只會標 `preview_ready`，不宣稱逐音正確。成功後等候器自行退出；逾時或 Ctrl+C 也會退出。

## 這次實測

| 清單 | 結果 |
|---|---|
| 已另存，但音頭數少一顆 | v0.3 擋住，沒有啟動出檔 |
| 音頭數相同，換掉一顆音 | 嚴格稿檢沒抓到，但獨立 MIDI 標準拒絕發布 |
| 同一個等候器，第三次存正確版 | 24 個播放起拍／音高事件、重複段落、兩個速度位置、強弱對比皆過，MP3 能解碼且非靜音 |
| HTML 的速度修正單 | 存進工作資料夾自動另存確認稿、出檔及驗聲 |
| 真實譜無獨立標準 | 僅能報告檢查證據，仍是試聽，不是全曲驗收 |

詳見 [長期方向與驗收](SPEC.md)。這一版先做自動接續及可查驗的輸出證據，不假稱已接入 AI，也不認為一個模型「聽起來像」就等於通過。

## 播放驗收第二版：同樣音高、同樣起音，仍可能是錯的

用上方 Windows 指令，但改用 `example-expression/clean.pdf`、`example-expression/reference.json`、`example-expression/oracle.json`，工作資料夾用新的。聆聽器啟動後，依序另存以下任一 MusicXML 為 `confirmed.musicxml`。每次等 `latest.json` 更新後再另存：

1. `short.musicxml`：第一音提前放鍵，起拍及每小節總拍數仍一致。
2. `no-pedal.musicxml`：音符沒變，漏踩踏板。
3. `fake-ff.musicxml`：把第一節歌詞的 ff 混成力度，驗收能抓到突然變強。
4. `override-only.musicxml`：含譜面沒寫出的力度覆寫；此次固定引擎沒有將其播進 MIDI，另由 MusicXML 規則攔下。
5. `clean.musicxml`：歌詞 ff 不影響力度，第二節真正的 mp 生效。這份通過後才會有 `可試聽.mp3`。

其他兩份是獨立控制，不可直接用上述 clean 的標準比對：`lyric-only.musicxml` 沒有 mp；`unison.musicxml` 首拍則有兩個聲部彈同一鍵。它們由 `tests/verify.py` 使用各自的手寫預期測試。測試用 MuseScore Studio 4.7.8 的 MIDI；放鍵檢查允許每拍尾端約 1% 誤差，踏板允許 1/100 拍（記錄二元開關，不驗半踏）；同鍵同時彈能檢查事件數和留下的鍵長，不能從合併後的 MIDI 歸因到個別聲部。無曲目專用的獨立標準時仍是「試聽版」；這不是自動從 PDF 讀對力度，也不是直接聽 MP3 驗出每個音。

Linux 從同一等候器依序完成實測。Windows 這份操作說明尚未實機跑過。此 ZIP 不內含引擎或舊版的 Windows 執行檔，也不包含私人樂譜。
