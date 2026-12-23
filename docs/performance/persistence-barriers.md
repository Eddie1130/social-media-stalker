# #35 合併寫入與當機復原

X 實際狀態檔為 `x/worker.json`。量測時應以成功替換此檔的次數計算，分開統計 payload、事件及目錄同步。工單所列的 `x/state.json` 並非目前的寫入路徑。24 小時寫入次數減少 80% 仍需在等價負載下驗證。

## XWatcher 提交時機

| 呼叫位置 | 提交規則 |
| --- | --- |
| 建構與舊版遷移 | 先同步新 blob 所在目錄，再提交 worker，最後回收孤立檔 |
| pollAccount、pollAvatar、archiveProfileMedia | 取得結果、失敗退避、頭像及橫幅紀錄維持立即提交。帳號重試時間上限修正可以延後 |
| refreshArchiveCoverage、setRelationshipDue | 週期內的 coverage 與明確允許延後的排程可合併。獨立 coverage 掃描和正式關係掃描的截止時間仍立即提交 |
| syncRequests、retainLegacyManualRequests、manualRequests | 申請、遷移及手動工作結果保留原提交點 |
| importHistory、hydrateArchiveProgress、startNextHistory、finishHistories | 保留每百筆匯入、匯入結束及工作狀態轉換的檢查點 |
| refreshPool | 帳號池狀態或重排決策有變更時提交 |
| archivePending、emit | 發布前先提交已標記的變更。時間戳與完成項目在批次結尾提交，之後才能刪除 blob。事件檔每次 rename 後同步事件目錄，新建目錄時再同步上層 |
| cycle、stop | 週期進入時重試未完成提交，離開時由 finally 合併寫回，正常停止時也會寫回 |

只有提交成功才能清除 dirty。X 貼文事件在批次完成前可能重建，沿用相同事件 ID。這項保證依賴下游收據去重。手動工作與狀態通知的發檔和狀態轉換仍為分開操作，沒有跨檔交易保證。

## PersonalDelivery 邊界

- 接收事件後先提交有變更的 delivery.json，再由呼叫端刪除來源事件。檔案同步、rename 和目錄同步都成功後才更新內容快取。相同快照不重寫。
- 傳送前提交 inflight。準備失敗時不得發送，可安全重試。已知拒絕要立即清除已提交的 inflight，成功則立即提交 seen 與成員收據。純清理與未開始的重試可合併到 drain 結尾。
- 重啟看到 inflight 時保留 uncertain。重播事件與相簿合併不得覆蓋這些任務。若程序在準備完成後、收據落盤前終止，無法僅憑本機資料判定遠端是否已收件。此時不自動重送，仍需人工核對。

## 離線驗證範圍

執行 `node --test test/node/persistence-barriers.test.mjs test/node/telegram-album.test.mjs`。合成資料測試涵蓋 rename 與目錄同步失敗、例外離開週期、事件重播及相簿合併。子程序在 X 發檔及移除 blob 前後、Telegram 準備前後、模擬送出後與收據提交後接受 SIGKILL。這些測試沒有模擬斷電、所有系統呼叫中斷點或真實 Telegram 回應。
