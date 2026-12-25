# Score2Audio r2 + Audio Review A2 (實驗版)

此更新接在原本 Playback Review r2 的 MP3 產出後。不改原 PDF、MusicXML、音訊或既有驗收規則。本 repo 已合併 r2 與 A2，不需另外套用 ZIP。依然需要原本的 Score2Audio / MuseScore / FFmpeg。Python 3.11+，額外依賴 NumPy、SciPy。初次可在未載入私人樂譜的環境安裝依賴，之後離線執行。

```powershell
py -m pip install -r requirements-audio-review.txt
py .\audio_compare.py --reference-audio ".\human.wav" --candidate ".\performance.mp3" --out ".\compare-A2.json"
```

FFmpeg 不在 PATH 時加 `--ffmpeg "C:\\FFmpeg\\bin\\ffmpeg.exe"`。只接受本機檔案（可解碼的音訊/影片），不擷取網站音訊。直接評估版可用舊 MP3，不需要重新轉譜。既有 resume.py 呼叫額外加 `--reference-audio ".\human.wav"`；成功渲染且 MIDI 驗收未阻擋時，會在該 run 產生 `音訊比對.json` 並在 latest.json 的 checks.performanceComparison 記錄參考及候選檔雜湊。若比較失敗，留下 not_compared，不會將其當成驗收成功；原本 preview_ready/oracle_pass 的語義不變。

## 指標及決策

- 首尾低音量區域裁切、16 kHz 單聲道、100 ms hop，固定版本的受限動態時間校正。先驗證是否同一編曲，才適合比較。
- 音級／音高能量相似度是 0–1 的頻譜特徵餘弦相似度，**不能解釋為逐音正確率**。未辨識每個音符；錄音音色、踏板、背景伴奏都會影響結果。
- 相對時間偏差（中位、P95）、有效時長、時間扭曲比例與音頭頻譜變化相關，不能被高對齊相似度掩蓋。
- 相對力度：平滑音量包絡相關與相對 dB 誤差。無法從混音直接確定指法、踏板或精確 MIDI velocity。
- 最不相似的十個 5 秒區段，提供候選與參考時間軸，作為回查原 PDF 的候選，不是自動改音的證據。
- 比對每版需固定真人參考 SHA-256、比較器版本、編曲及參數。保留原始檔及每次結果；不為拉高分數而猜補缺失音符。真實偏差需回查 PDF、雙辨識器、MusicXML/MIDI，人工確認疑點。錄音自由速度/力度與譜面正確性分開評估，不把演奏者個人表情當成識譜錯誤。

## 實測狀態
tests/test_audio_compare.py 使用既有的同曲三版 MP3，確認相同音檔可得 1.0、之前版本可區別、音量及首端靜音不混淆成不同音符，裁短對照會標警告。重新執行測試會在本機產生 reports/baseline-validation.json（不納入 Git）。這不是與真人錄音的分數；沒有真人參考檔之前不得宣稱改善。Linux 測試；Windows 安裝、完整 PDF→MP3 自動續跑與真人實測待驗證。

```powershell
py tests/test_audio_compare.py ".\latest.mp3" ".\earlier.mp3" ".\intermediate.mp3"
```


## A2：音域與對齊覆蓋率（2026-12-25）
本版為完整的 A1→A2 累積補丁，直接覆蓋原 r2 對應檔案即可。JSON schema 改為 v2，不與 v1 分數混用。
- 不只檢查音級（例如 C），也檢查保留八度音域的頻譜特徵；音級相似而音域差異明顯時，標出可能的音域區段，但不自動改譜。
- 參考與候選各自計算有效演奏的對齊支持比例；列出至少 0.5 秒的低信心/可能音域差異區段。門檻是暫定診斷值，不能證明有缺音。
- 支持比例任一低於 95%、連續低信心達 2 秒，或 A1 既有時序/時長等檢查需人工確認時，whole_track_similarity 為 null、similarity_scope 為 matched_sections_only。舊 aligned_* 全軌診斷值僅供除錯，不能當作排名。matched_only_metrics 是符合暫定門檻的樣本（有選擇偏差），必須與雙向覆蓋率同時閱讀。
- latest.json 加入版本、比對範圍與 alignmentReviewRequired，不影響既有 oracle/preview 狀態。未做任何自動補音或音訊修改。

已通過四組無聲抽象特徵的控制測試（八度差、局部差、同源、候選額外區段），亦通過五組 A1 既有音訊回歸；裁短 15% 的故障控制全曲比對值被抑制，參考/候選支持率為 87.05% / 91.86%，並輸出雙向低信心時段。這些是比較工具的控制測試，不是曲目正確率或真人相似度。尚未取得真人參考檔；Linux CLI 測試不等於 Windows 完整轉譜流程驗收。

```powershell
py tests/test_alignment_coverage.py
```
