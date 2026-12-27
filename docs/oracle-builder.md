# 獨立逐音驗證

## 先讀原譜，再接觸候選檔案

讓另一位讀譜者或全新 AI 工作階段只看原始 PDF、來源裁圖及空白讀譜表。已經看過候選譜、補丁或 MIDI 的工作階段適合做差異複核。獨立性依賴讀譜流程，雜湊用於偵測檔案變更。不要把候選事件匯入作為標準答案。

```powershell
score2audio oracle prepare "D:\Scores\score.pdf" --out "D:\Scores\reference" --json
score2audio schema reading
```

使用新目錄。向量 PDF 使用 pdf-vision，無法定位時會在暫存目錄執行 Audiveris，只匯出原譜影像與小節座標所裁出的 PNG。準備完成後，核對分頁、小節總數、譜號及弱起。自動分框若有合併或缺失，需先解決分框問題。保存空白包，另複製 `reading.json` 為 `work.json` 填寫。比對後的工作目錄含候選資訊，勿交給獨立讀譜者。

## 填寫與封存

根層填 `author`、`source`（human、independent_ai 或 editor）。保留 PDF 與各裁圖的 SHA-256、路徑和從 1 開始的序號。下例是一個教學小節，只展示應在該小節補入的欄位。

```json
{
  "time_signature": "4/4",
  "key_fifths": 0,
  "review_status": "human_confirmed",
  "reviewer": "覆核者姓名",
  "events": [
    {"staff":"1","voice":"1","onset":"0","duration":"1","pitch":"C4","confidence":1},
    {"staff":"1","voice":"1","onset":"1","duration":"3","rest":true,"confidence":1}
  ]
}
```

- `onset` 是小節內起點，`duration` 是記譜時值，用四分音符為單位的整數或分數字串。6/8 通常為 3。弱起或不完整小節可用 `length` 指定實際長度，例如 `"1/2"`。
- 各聲部從 0 填到小節結束，空拍明列休止。和弦每音一筆，使用相同譜表、聲部、位置與時值。音高填實際發聲音高，包含調號、臨時記號和八度，如 `Bb3`。延音以 `tie` 的 start、both、stop 串起同聲部、同頻道、同音高的連續事件。連奏弧線不合併起音。
- `playback_order` 以工具序號明列實際播放順序，包含反覆和房號。例如 `[1,2,3,2,4]`。每個原譜小節至少出現一次。
- 小節初始為 pending。獨立讀完可標 independent。信心低於 0.85 時由人工複核，填入 human_confirmed 與 reviewer。遇到疑點請保留 pending。
- 每次 import 提交完整表，包含待確認的小節。系統留存編號快照，current.json 記錄作者、來源、時間、版本與雜湊。audit 及 compare 讀取最近一次匯入，修改 work.json 後要重新 import。請保留每次驗收使用的編譯檔與報告，後續編譯或比對會更新同名輸出。

```powershell
$refDir = "D:\Scores\reference"
score2audio oracle import $refDir "$refDir\work.json" --json
score2audio oracle audit $refDir --measure 30 --measure 31 --json
score2audio oracle compare $refDir "D:\Scores\candidate.mid" --measure 30 --measure 31 --panel --job "D:\Scores\job-01" --json
```

## 局部與全曲

局部比對使用 v1。指定工具序號，包含該小節每次播放的位置。請先填好選取範圍之前所有小節的拍號和必要的實際長度。被選小節需要完整的音符與休止，其他小節可待確認。區段起點若承接外部延音，依讀譜表的 stop 或 both 處理。驗收範圍僅含選段內的起音，成功回報 partial_match。

`comparison.json` 記錄缺音、多音、全曲起點、小節序號及小節內偏移。`--panel` 產生可離線開啟的 comparison.html，`--job` 可加入同一 PDF 工作目錄中的初次辨識與目前版本裁圖。請使用與該版本對應的 MIDI。面板聚焦音高與起音差異，放鍵、速度及踏板等差異見完整報告。MIDI 驗收不判別左右手歸屬或音訊波形。

```powershell
score2audio oracle audit $refDir --json
score2audio oracle compile $refDir --format v1 --json
score2audio oracle compare $refDir "D:\Scores\candidate.mid" --format v1 --panel --json
score2audio render "D:\Scores\job-01" --format mp3 --strict --oracle "$refDir\oracle.json" --json
```

全曲編譯要求所有小節就緒。v1 精確比對每個音高與起音，包括同時起音的次數。選填根層 `requireTempo`、`velocityGap`。v2 另要求根層或每個音的最後一段指定 `release_early`，最早放鍵點為記譜終點減去此值，最晚為記譜終點。請依演奏規格設定。頻道 `channel` 預設為 0。根層 `pedalTransitions` 為 [全曲拍點, 踩下 1 或放開 0, 頻道] 的陣列，明確無踏板才填空陣列。可加 `velocityStable`。力度與速度格式參見[既有 v2 範例](../tests/fixtures/playback-review/example-expression/oracle.json)。compile 和 compare 各自接受 `--format v2`。

render 會比對新基準的 PDF 雜湊與小節數。驗證結果保留既有 status，成功報告另列 evidence_level。依可用證據分為 preview_ready、structure_verified、cross_checked（另有第二辨識引擎）、verified_oracle、human_verified（基準逐節記錄人工確認且 MIDI 通過）。人工確認比例依讀譜表的聲明計算。局部驗收無法取得全曲等級。
