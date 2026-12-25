# X 與 Telegram 狀態遷移（#37、#38）

[架構決策與基準](../architecture/adr-001-incremental-state.md) · [文件總覽](../README.md)

兩個開關獨立設定於 Compose 的 `.env`，預設都是 `json`。使用 Node 22.13 以上且須支援 `node:sqlite`。設定錯誤、資料庫損壞、必要檔案缺失或已有寫入者時，應停止檢查，禁止以空狀態重建。

| 開關 | 唯一寫入者 | 主機預設目錄 | 遷移來源 |
| --- | --- | --- | --- |
| `STATE_BACKEND_X=sqlite` | x-watch | `data/watch/x/worker.sqlite` | worker.json v1 或 v2，含 pending 事件引用 |
| `STATE_BACKEND_DELIVERY=sqlite` | stalker-telegram 的配送子程序 | `data/control/delivery.sqlite` | delivery.json、manual-delivery.json、x-delivery.json、tiktok/x-delivery.json |

## 切換

1. 確認 `./igctl preflight`、`./igctl config --quiet` 通過。先核對 Telegram 無上傳、X 無歷史工作、TikTok 無 LIVE。避免更動 VPN。記錄 lastSuccess、錯誤類別、pending、收據與每小時寫入基準。
2. 停止對應服務，依備份規則保留原始 JSON、.required、X 的 pending 目錄及其他運行資料。確認可還原。使用自訂 IG_DATA_DIR 時，以下路徑須一併調整。
3. 一次只改一個開關。X 使用 `./igctl up -d --no-build x-watch`，配送使用 `./igctl up -d --no-build --no-deps stalker-telegram`。配送不可用 --once 模式。SQLite 會在首次啟動時驗證來源並用單一交易匯入，四份配送資料同時提交。原 JSON 留在原地，此後不再更新。
4. 未提交的匯入可用相同設定重試。完成後以庫內版本及 migration 紀錄識別，外部 .sqlite.required 防止誤建。保留 .sqlite.lock、.sqlite.importing、WAL、SHM 與所有必要標記，不可手動解鎖。每次啟動檢查 quick_check。TikTok LIVE 以唯讀連線查詢告警，不寫入控制目錄。
5. 驗證 X 各串流 lastSuccess 前進、pending 與歷史工作無異常，Telegram 的 pollOk、telegramOk、deliveryReady 正常。若請求送出結果不明，重啟後 inflight 會轉成 uncertain，應人工核對，避免重送。另以同時段、同工作量比較 NAS 非媒體寫入，合成測試不能替代正式驗收。

## 匯出和回滾

先停止對應服務。下列命令在專案根目錄執行，輸出目錄必須尚未存在，且位於來源同一掛載點。僅執行需要的那一行。

```sh
node scripts/export-state.mjs worker data/watch/x data/watch/x/rollback
node scripts/export-state.mjs delivery data/control data/control/rollback
```

匯出使用唯讀交易，驗證 quick_check 與 X 引用，再以暫存目錄寫入、回讀比對及更名。成功會顯示 STATE_EXPORT_OK。輸出僅含 JSON 和對應必要標記。X 仍依賴原目錄的 pending 事件檔。匯出中斷不會改動來源，重新執行時請選新目錄。

保持服務停止，另外備份目前 JSON 與完整資料庫。SQLite 備份採 online backup，關閉來源後驗證副本。將匯出的各份 JSON 在原目錄逐檔原子替換，保留既有 .required 並為新檔補齊標記。逐檔比對匯出內容，確認後將已停止使用的整組 SQLite 檔案及其標記移入同分割區獨立備份目錄，禁止刪除。只要正式路徑仍有資料庫或必要標記，json 模式會拒絕啟動，避免讀到過期收據。

最後把對應開關設回 `json`，依切換步驟重建服務並重查業務指標。再次切換到 SQLite 要從最新 JSON 重新匯入，不可放回舊資料庫。不要直接複製執行中的 SQLite 主檔。
