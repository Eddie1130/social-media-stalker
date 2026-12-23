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
| cycle、stop | 週期進入時重試未完成提交，正常或例外離開時合併寫回，停止時也會寫回。若後續寫回或停止失敗，保留原始例外並另記安全錯誤分類 |

監控恢復時，`pollAccount` 將 `pendingRecovery` 與完整的本輪結果一起提交，再發布通知。此選填欄位保留中斷起點、涵蓋判斷、時間與原收件人 ID。下次輪詢該帳號時，會先以原 ID 和時間重試未完成的通知，收件人限於仍有訂閱的原名單。發布成功後在下一次提交清除待發紀錄。舊版不會主動重播此欄位，回滾前應確認待發紀錄已清空。

只有提交成功才能清除 dirty。X 貼文事件在批次完成前可能重建，沿用相同事件 ID。這項保證依賴下游收據去重。手動工作與狀態通知的發檔和狀態轉換仍為分開操作，沒有跨檔交易保證。

## 配送收據與寫入失敗

`PersonalDelivery`、`XDelivery`、`ManualDelivery` 在收據 rename 後同步目錄。首次建立 `.required` 時先確保收據已落盤，再以獨佔模式建立並同步標記檔，最後再次同步目錄。這會增加 X 和手動配送的目錄同步成本。

只有在 `beforeRequest` 尚未授權傳送時，才能確定準備失敗的請求尚未送出。若提交 `inflight` 失敗，立即清除記憶體標記並同步補寫，完成前不交還控制權給 Broker。若補寫也失敗，保留兩個錯誤並拒絕本次傳送。若此時當機且磁碟仍有 `inflight`，重啟依舊隔離為 `uncertain`，避免憑推測自動重送。已授權後的模糊錯誤不得套用準備失敗的處理。

## PersonalDelivery 邊界

- 接收事件後先提交有變更的 delivery.json，再由呼叫端刪除來源事件。檔案同步、rename 和目錄同步都成功後才更新內容快取。相同快照不重寫。
- 傳送前提交 inflight。準備失敗時不得發送，補寫成功後可以重試。已知拒絕要立即清除已提交的 inflight，成功則立即提交 seen 與成員收據。純清理與未開始的重試可合併到 drain 結尾。
- 重啟看到 inflight 時保留 uncertain。重播事件與相簿合併不得覆蓋這些任務。若程序在準備完成後、收據落盤前終止，無法僅憑本機資料判定遠端是否已收件。此時不自動重送，仍需人工核對。

## 離線驗證範圍

執行 `npm test`。針對性案例位於 `test/node/` 的 `persistence-barriers`、`telegram-album`、`manual-download`、`x-delivery` 與 `x-watch` 測試檔。合成資料測試涵蓋 rename 前後、首次標記目錄同步失敗、補寫失敗後立即 SIGKILL、X 恢復通知重播、例外離開週期、事件重播及相簿合併。子程序在 X 發檔及移除 blob 前後、Telegram 準備前後、模擬送出後與收據提交後接受 SIGKILL。這些測試沒有模擬斷電、所有系統呼叫中斷點或真實 Telegram 回應。
