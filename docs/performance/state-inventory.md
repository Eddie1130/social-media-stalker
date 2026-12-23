# 狀態檔盤點與寫入儀表化（T03 / #30）

> 對應 Epic：#24（工單 T03 / #30）・前置依賴：T01（#28）、T02（#29）
> 目標：量化所有 JSON 狀態檔的大小、寫入頻率與序列化／`fsync` 成本，區分「高頻小變更」與「低頻設定」，作為 T07（#34）–T11（#38）優化優先順序與驗收依據。

---

## 1. 寫入儀表化架構與安全不變量

狀態檔寫入集中於兩個共用原語：`src/shared/error-monitor.mjs` 的同步 `atomic(file, value)` 與 `src/shared/atomic-state-store.mjs` 的非同步 `writeSnapshot(file, value, preSerialized, meta)`。

- **匿名白名單分類（`classifyStateFile(file)`）**：於 `src/shared/performance-metrics.mjs` 內將檔案路徑映射至 21 個固定白名單類別（見第 2 節，對外匯出唯讀凍結陣列 `STATE_CATEGORIES`），**絕不**記錄任何檔案內容、真實帳號名稱、私人網域或本機路徑；傳入非白名單 `category` 或非法 `now` 時間戳時 fail-closed 拋出 `INVALID_STATE_WRITE_METRIC`。
- **記錄維度**：以 `${category}:${mode}`（`mode` 為 `atomic` 或 `snapshot`，最多 42 條固定上限）累計：
  - `count`（總寫入次數）、`errors`（寫入失敗次數；任何寫入／清理失敗皆保證計入 `errors` 且不掩蓋原始例外）
  - `bytesSum`、`bytesMax`、`lastBytes`（UTF-8 位元組數）
  - `stringifyMsSum`、`stringifyMsMax`（`JSON.stringify` 耗時；`AtomicStateStore.transact()` 自動透過 `meta.stringifyMs` 傳入預序列化耗時，直接傳入 `preSerialized` 而未提供 `meta.stringifyMs` 的呼叫端則為 `0`）
  - `fsyncMsSum`、`fsyncMsMax`（檔案本體 `fs.fsyncSync`／`handle.sync` 耗時；**不含** `x-watch.mjs`／`x-pending-store.mjs` 外部獨立呼叫的 `syncDirectory()` 目錄同步耗時）
  - `totalMsSum`、`totalMsMax`（完整寫入含外部預序列化、暫存檔與 `rename` 耗時，保證 `totalMs >= stringifyMs + fsyncMs`）
  - `firstAt`、`lastAt`（經有限非負驗證之毫秒時間戳，供換算每小時寫入次數與 CPU ms/小時）
- **節流聚合輸出與防線**：`PerformanceMetrics.stateWriteSnapshot()` 預設以 `stateWriteThrottleMs = 1000` 快取聚合結果並對回傳結構執行 `Object.freeze`（防呼叫端突變污染快取），隨 `performanceSnapshot().stateWrites` 輸出至健康檔（`stalker-telegram` 的 `control/health.json` 與 `telegram-delivery-worker` IPC health 已自動收錄；`x/health.json` 與 `ig` `health.json` 將於 #35／#42 合併後接線以避免平行開發衝突）。
- **開銷驗證狀態（尚未驗證／Unverified）**：目前尚未驗證 `< 1% CPU` 驗收門檻。先前的本機 wall-clock 迴圈微基準無法取代等價工作負載的 CPU time（如 `process.cpuUsage()` 或 NAS 實機對照），待以等價工作負載完成啟用 vs 停用儀表化之 CPU 對照量測後再填入結論。

---

## 2. 全系統狀態檔靜態盤點與分類

### 2.1 高頻小變更（優先減寫、合併提交或結構拆分）

| 類別（`category`） | 檔名模式（匿名佔位符） | 寫入模組與單一寫入者 | 寫入原語 | 變更特性 | 對應工單 |
| --- | --- | --- | --- | --- | --- |
| `x_worker` | `x/worker.json` | `src/x/x-watch.mjs` (`x-watch`) | `atomic`（外部另呼叫 `syncDirectory`） | 高頻小變更：pending 佇列、history metadata、pool 狀態、重試時間戳 | T08 (#35) |
| `telegram_delivery` | `delivery.json`、`manual-delivery.json` | `src/telegram/telegram-delivery.mjs`、`src/instagram/manual-delivery.mjs` (`stalker-telegram`) | `atomic` | 高頻小變更：IG 個人與手動配送 pending、receipts、inflight、retry | T08 (#35) |
| `x_delivery` | `x-delivery.json` | `src/x/x-delivery.mjs` (`stalker-telegram`) | `atomic` | 高頻小變更：X 配送 pending、receipts、inflight、retry | T08 (#35) |
| `tiktok_delivery` | `tiktok/x-delivery.json` | `src/tiktok/tiktok-delivery.mjs`（繼承 `XDelivery`，`stalker-telegram`） | `atomic` | 高頻小變更：TikTok 配送 pending、receipts、inflight、retry | T08 (#35) |
| `ig_catalog` | `catalog-{target}.json` | `src/instagram/catalog-watch.mjs` (`ig-watch`) | `atomic`／`AtomicStateStore` | 高頻小變更：貼文 seen、封存進度、caption／avatar retry | T09 (#36)／T10 (#37) |
| `ig_story_watch` | `watch-media-{target}.json` | `src/instagram/watch-story.mjs` (`ig-watch`) | `atomic` | 高頻小變更：Story seen、media retry、cursor | T09 (#36)／T10 (#37) |
| `ig_story_archive` | `archive-{target}.json` | `src/instagram/story-archive.mjs` (`ig-watch`) | `atomic` | 高頻小變更：Story NAS 封存進度與 7 天重試紀錄 | T09 (#36)／T10 (#37) |
| `ig_relationships` | `relationships/instagram-{id}.json` | `src/instagram/ig-relationships.mjs` (`ig-watch`) | `writeSnapshot` | 中高頻變更：followers／following 游標與分頁進度 | T09 (#36) |
| `ig_profile_enrichment` | `relationships/instagram-profile-enrichment.json` | `src/instagram/ig-profile-enrichment.mjs` (`ig-watch`) | `writeSnapshot` | 中頻小變更：帳號補齊佇列與退避狀態 | T09 (#36) |
| `ig_manual` | `manual/cache.json`、`manual/jobs/{id}.json` | `src/instagram/manual-jobs.mjs` (`ig-watch`) | `atomic` | 事件驅動：手動下載任務狀態與封存快取索引 | T09 (#36) |
| `x_job` | `x/jobs/{id}.json` | `src/x/x-watch.mjs` (`x-watch`) | `atomic` | 歷史回補期間中頻更新任務報告 | T08 (#35) |
| `x_pending_blob` | `x/pending/{sha256}.json` | `src/x/x-pending-store.mjs` (`x-watch`) | `atomic` | 單筆事件寫入一次（已拆分大 payload） | T08 (#35) |
| `event_queue` | `events/{sha256}.json`、`outbox/{id}.json` | `src/telegram/telegram-events.mjs`、`src/shared/error-monitor.mjs`、各 worker | `atomic` | 單筆事件佇列（寫前界線保護，消費後刪除） | T12 (#39) |

### 2.2 低頻設定、結構與心跳檔（保持 JSON）

| 類別（`category`） | 檔名模式（匿名佔位符） | 寫入模組與單一寫入者 | 寫入原語 | 變更特性與處置建議 |
| --- | --- | --- | --- | --- |
| `settings` | `settings.json` | `src/telegram/telegram-settings.mjs` (`stalker-telegram`) | `AtomicStateStore` (`writeSnapshot`)／`atomic` | 低頻設定（使用者選單／管理指令觸發），已由 T07 (#34) COW 保護；**保持 JSON** |
| `archive_layout` | `archive-layout.json` | `src/instagram/archive-layout.mjs` (`ig-watch`) | `atomic` | 極低頻目錄映射與一次性遷移；**保持 JSON** |
| `issues` | `monitor/issues.json` | `src/shared/error-monitor.mjs` (`ig-watch` supervisor) | `atomic` | 僅於告警狀態轉換或失敗計數變動時寫入；**保持 JSON** |
| `telegram_rate` | `api-rate.json` | `src/telegram/telegram-client.mjs` (`stalker-telegram`) | `atomic` | 僅於觸發 HTTP 429 `retry_after` 時寫入；**保持 JSON** |
| `media_manifest` | `manifest.json`、`media_manifest.json`、`posts/{id}.json`、`history.json` | `src/instagram/manual-jobs.mjs`、`src/x/x-archive.mjs`、`src/instagram/catalog-watch.mjs` | `atomic` | 封存清單與頭像歷史檔；**保持 JSON** |
| `health` | `health.json` | `src/shared/health-writer.mjs`、`src/telegram/telegram-control.mjs`、`src/x/x-watch.mjs`、`src/instagram/watch-*.mjs`、`src/shared/watchdog.mjs` | `writeSnapshot`／`atomic`（經 `createHealthWriter` 節流） | 易失心跳檔，已採 15–30s 節流與內容去重；**保持 JSON** |
| `watchdog` | `watchdog-state/delivery.json`、`watchdog-state/issues.json`、`watchdog*.json` | `src/shared/watchdog.mjs`、`src/shared/watchdog-monitor.mjs` | `atomic` | 看門狗配送與告警狀態，低頻寫入；**保持 JSON** |

---

## 3. NAS 24 小時實測盤點表（待部署後採樣填入）

> 狀態：**尚未採樣**（本機開發階段未部署至 NAS，亦未干擾運行中的 NAS 量測）。
> 部署後透過 `scripts/collect-nas-performance.py` 連續收集 24 小時 `health.json` 中的 `performance.stateWrites.categories`，依下列公式彙整：
> - `寫入/小時` = `Δcount / (Δhours)`
> - `CPU ms/小時` = `ΔstringifyMsSum / (Δhours)`
> - `fsync ms/小時` = `ΔfsyncMsSum / (Δhours)`

| 檔案類別（`category`） | 模式（`mode`） | 典型／峰值大小（bytes） | 寫入／小時 | Stringify CPU ms／小時 | Fsync ms／小時 | 實測優先級 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `x_worker` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `telegram_delivery` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `x_delivery` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `tiktok_delivery` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `ig_catalog` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `ig_story_watch` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `ig_story_archive` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `ig_relationships` | `snapshot` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `ig_profile_enrichment` | `snapshot` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `ig_manual` | `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 待判定 |
| `settings` | `snapshot` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 低頻 JSON |
| `health` | `snapshot` / `atomic` | 待 NAS 24h 採樣 | 待採樣 | 待採樣 | 待採樣 | 節流心跳 |
