# Changelog

## 2026-12-30｜TikTok 分級回收與頁面重用驗證（#64、#65）

- 新增預設關閉的回收與重用驗證選項，保留硬性門檻、同目標重用及身分隔離。隔離重播未增加導航，但未證明 CPU 或記憶體收益。

## 2026-12-29｜TikTok 清單試行完整性（#54、#58）

- 直接請求與候選回退均檢查使用者、作者、時間和媒體，不接受損壞頁面。瀏覽器 Post 清單拒絕重導。補上三種串流非空分頁、失敗及預算測試。

## 2026-12-28｜TikTok Profile 單一目標試行（#63）

- 加入預設停用的 Profile HTTP 模式，限定登入身分與單次請求，檢查目標、個人檔案欄位與頭像路徑。新增合成資料與瀏覽器路徑對照測試。

## 2026-12-28｜減少閒置記憶體掃描（#62）

- 在 PSS 尚不可重查的冷卻期，略過無法觸發回收的閒置 RSS 掃描。查詢前檢查、停放、逾時與回收門檻均維持原設定。

## 2026-12-28｜TikTok 瀏覽器重啟歸因（#61）

- 將 Chromium 啟動、導航與回收原因、每類工作耗時及 Python CPU 經既有 IPC 傳入健康檔與 NAS 彙總。分開記錄子程序逾時與斷線，保留閒置關閉訊號。新增匿名與登入頁面間暫停及恢復的離線測試。

## 2026-12-27｜補驗 TikTok 試行暫停範圍（#56）

- 增加登入挑戰後所有擷取均停止送出的測試，說明匿名挑戰與登入挑戰的不同影響，以及 DNS 錯誤已扣除請求額度時的處理方式。

## 2026-12-27｜IG 與 TikTok 逐類試行 HTTP 擷取（#50）

- IG 貼文、精選、限時動態與 TikTok 貼文、Story、Repost 可限定單一目標試行，預設沿用原有瀏覽器路徑。失敗時依身分暫停或退避，只有確認尚未發送的傳輸失敗才可受控回退。
- 補上 TikTok 子程序計數、匿名身分與登入身分隔離、IG 試行憑證暫停及離線驗證。操作限制與驗收方式見[試行手冊](docs/performance/browserless-trial.md)。

## 2026-12-26｜NAS 瀏覽器量測彙總（#53、#60）

- 新增 `scripts/analyze-browserless.py`，分開計算容器與程序樣本的時間範圍、缺值、分位數、觀測到的啟動次數下限與 PSS 斜率。量測跨度與業務驗收分開判斷。

## 2026-12-26｜隔離 TikTok 匿名貼文並驗證分頁游標（#54）

- 直接擷取匿名貼文時不再讀取登入 Cookie 或瀏覽器設定檔，也不會在失敗時轉用持久登入身分。解析與提交前都會檢查續頁游標，拒絕非數字、過長及僅前導零不同的重複值。

## 2026-12-26｜擷取路徑離線驗證與初步量測（#50）

- 新增 IG Catalog 唯讀攔截、異常分頁與限時動態／精選媒體測試。TikTok 公開貼文使用兩頁合成資料比對直接請求及瀏覽器介面，另驗證匿名瀏覽器失敗時不切換登入身分。
- 離線核對發現，關閉 TikTok 瀏覽器仍可能載入登入 Cookie，非數字下頁游標也可能通過頁面檢查。兩項均待 #54 處理，正式擷取設定未變。
- #53 沿用 #46 容器樣本並開始補採程序 PSS。初期觀察到一次 TikTok 追蹤關係掃描因 HTTP 429 回傳部分結果，須與一般串流分開驗收。

## 2026-12-25｜修正 X 事件驅動排程於關係掃描延後時觸發 100ms 忙等高 CPU

- **排除不可執行之關係掃描與過期計時器喚醒（`src/x/x-watch.mjs`、`test/node/x-scheduler.test.mjs`）**：
  - `XWatcher.nextWakeDelayMs()` 僅在追蹤關係實際可執行（無執行中子程序、無可執行歷史任務、帳號池非 `error`／非空池且未處於退避期）時納入 `relationshipDue`，並僅納入未來的 `poolNextAt`（限啟用歷史或關係掃描）與 `relationshipPoolRetryAt`，同時補齊停用頭像／橫幅時不掃描其未完成紀錄。
  - 修正 NAS 啟用 `X_EVENT_DRIVEN=1` 且 X 帳號池 `active=0` 時，因延後中的過期 `relationshipDue` 造成每 100ms 持續喚醒（`wakesLastHour=4096`、`x-watch` CPU ~76%）的問題，並新增對應回歸測試。

## 2026-12-24｜X 與 Telegram SQLite 增量狀態（#36–38）

- 新增 [ADR 001](docs/architecture/adr-001-incremental-state.md)、[實際後端基準](bench/incremental-state.mjs) 與 [切換、匯出和回滾指引](docs/operations/sqlite-state.md)。兩個開關獨立，預設維持 JSON。
- X 以 WAL 交易保存 pending、seen、歷史工作及封存鍵，保留排程順序與來源 JSON 引用。配送子程序分隔四個來源，以主鍵查詢收據，恢復未確認的 inflight。TikTok LIVE 唯讀查詢告警。
- 增加 JSON 與 SQLite 差異比對、匯出、損庫、寫入互斥、匯入中斷與配送 SIGKILL 測試，避免重複事件覆蓋尚未確認的配送狀態。
- NAS 五份唯讀來源在隔離容器內匯入再匯出均相符。實測 10 萬筆時 X 程序寫入量減少 96.22%，個人配送減少 87.82%，1 千筆配送則增加 11.07%，暫不切換正式後端。唯讀容器缺少可寫暫存目錄時，以記憶體暫存避免 SQLite 排序失敗。

## 2026-12-24｜第一階段離線整合與故障復原測試（#30、#40、#45）

- 修復狀態草稿建立巢狀快照及陣列排序時遺失後續寫入的問題，交易結束後拒絕透過保留的元素修改狀態。
- 修正 TikTok 退避事件占滿批次、配送拋錯造成空轉，以及不確定收據漏記重試期限。X 配送拋錯也會短暫退避。
- 新增輪詢與目錄監看配送順序比對、12 項寫入故障及 16 項程序中斷測試。CI 增加 10 萬筆 X 待辦壓測。離線結果與限制見[量測手冊](docs/performance/rollout-runbook.md)。

## 2026-12-24｜複核 #46、#47 量測程序

- 分開採樣窗口，補充健康檔缺樣、PSS 採集與容器重載檢查。依實際基準腳本修正輪數、規模、RSS 和延遲統計口徑。

## 2026-12-23｜TikTok Catalog 身分切換錯誤與冷啟動回收（#42）

- 身分切換失敗時保留原始錯誤分類，避免清理例外掩蓋傳輸中斷。瀏覽器關閉訊息經包裝後仍可辨識，重啟指標加入原因。
- 初次導覽完成後等待 30 秒再確認 PSS。讀取彙總檔時找到有效欄位即停止，舊核心仍累加完整 `smaps`。

## 2026-12-23｜TikTok Catalog 瀏覽器回收與身分切換（#42）

- 匿名頁面停放後重新套用登入頁防護，下一次登入查詢先還原 Cookie。切換失敗時關閉瀏覽器，避免沿用未完成初始化的頁面。
- 頁面與瀏覽器閒置時間從查詢收尾後起算。RSS 達門檻後以 PSS 確認，略過損壞或消失的行程資料。新增模擬身分切換、時鐘與 Linux `/proc` 測試。

## 2026-12-23｜Telegram 事件目錄 `fs.watch` 喚醒與定期對帳（#40）

- **檔案事件喚醒＋定期對帳＋自動降級輪詢（`src/telegram/event-wake.mjs`、`src/telegram/event-dispatcher.mjs`、`src/telegram/telegram-delivery-worker.mjs`、`src/telegram/telegram-delivery-broker.mjs`、`src/x/x-delivery.mjs`、`src/tiktok/tiktok-delivery.mjs`、`.env.example`、`docker/compose.watch.yml`、`docs/operations/telegram.md`、`test/node/event-wake.test.mjs`）**：
  - 新增 `DirectoryWakeSource`，以 `fs.watch` 作為 IG 個人事件（`telegram-events`）、手動下載任務（`manual/jobs`）、X 事件（`x/events`）與 TikTok 事件（`tiktok/events`）目錄的低延遲喚醒訊號，不作為唯一投遞來源。
  - 保留定期全量對帳（`TELEGRAM_RECONCILE_INTERVAL_MS`，預設 `30000` ms）以防遺漏事件，並在 `fs.watch` 同步拋錯或非同步錯誤事件時立即關閉 watcher 並自動降級為 `1000` ms 純輪詢（可透過 `TELEGRAM_EVENT_WATCH=0` 一鍵回滾）。
  - 以單調 `epoch` 防遺失喚醒、於設定變更與 X／TikTok 手動完成時即時喚醒對應迴圈、為 `TikTokEventDispatcher` 補上 `invalidate()` 避免節流吞掉新喚醒，並針對 `PersonalDelivery` 被 `blockedPosts` 阻擋的任務避免忙迴圈；維持原有持久化收據、復原邊界與白名單／Broker 隔離。

## 2026-12-23｜#35 審查後修正配送準備失敗與 X 恢復通知

- 個人、X 及手動配送在收據替換後同步目錄，首次建立 `.required` 時同步標記與目錄。送出準備失敗立即補寫，補寫也失敗時拒絕傳送，重啟仍依磁碟標記保守處理。
- X 保留週期原始例外，另記寫回失敗。恢復通知隨完整輪詢結果保存為選填的 `pendingRecovery`，可用相同事件 ID 重播。新增雙重故障、重啟及傳送準備相關測試，詳見[復原邊界](docs/performance/persistence-barriers.md)。

## 2026-12-23｜X 與 Telegram 合併寫入復原（#35）

- X 提交失敗保留待寫標記，發布事件前重試，週期內合併 coverage 更新。事件目錄新建時才額外同步上層，失敗會重試。
- PersonalDelivery 在目錄同步成功後更新快取，送出準備失敗時允許重試，重播事件及相簿時保留結果不明的任務。新增暫存資料故障注入與 SIGKILL 測試，詳見[復原邊界](docs/performance/persistence-barriers.md)。

## 2026-12-23｜修正 ig-watch 重複的 Chromium tmpfs 掛載

- 移除覆蓋 `segmentation_platform` 的 8 MiB 設定，保留 32 MiB 與 `mode=700`，並加入掛載唯一性與規格回歸測試。
- 補強掛載路徑比對，加入同一路徑省略選項時仍須計入重複掛載的合成測例。
## 2026-12-23｜狀態檔寫入儀表化與靜態盤點文件（#30）

- **共用狀態寫入匿名儀表化（`src/shared/performance-metrics.mjs`、`src/shared/atomic-state-store.mjs`、`src/shared/error-monitor.mjs`、`test/node/performance-metrics.test.mjs`）**：
  - 於 `PerformanceMetrics` 新增 21 類唯讀白名單匿名分類器 `classifyStateFile()`（區分 `watchdog-state/delivery.json`、`tiktok/x-delivery.json`、`x-delivery.json`、`api-rate.json` 等實際路徑）、`recordStateWrite()`（驗證非負有限 `now` 時間戳與 `totalMs >= stringifyMs + fsyncMs`）與預設 1 秒快取節流且深層凍結回傳值之 `stateWriteSnapshot()`，隨 `snapshot().stateWrites` 輸出至健康檔（絕不輸出內容或真實路徑）。
  - 在 `writeSnapshot()`（含 `AtomicStateStore.transact()` 預序列化耗時傳遞與失敗保護）與 `atomic()` 接入寫入量測；`< 1% CPU` 開銷門檻目前標記為尚未驗證（待等價工作負載 CPU 對照），並補齊合成路徑、故障注入與隱私／不可變防線回歸測試。
  - 順帶修正 `AtomicStateStore` COW 草稿在父陣列變更（如 `push`／`shift`）後，先前已取得之陣列元素子 proxy 後續寫入遭 `ensureCopy()` 清空 `children` 而靜默遺失的正確性缺陷，並補齊巢狀 proxy 徹底解包與交易完成後草稿撤銷鎖定（`COW_DRAFT_FINALIZED`）以杜絕 `DataCloneError` 與交易後未落盤篡改（`test/node/atomic-state-store.test.mjs` 含 `test`／`production` 雙環境驗證）。
- **狀態檔盤點表（`docs/performance/state-inventory.md`、`docs/README.md`）**：
  - 靜態盤點全系統狀態檔並標記高頻小變更（`x_worker`、`telegram_delivery`、`ig_catalog`、`ig_story_*`、`ig_relationships` 等）vs 低頻設定（`settings`、`archive_layout`、`issues` 等保持 JSON），預留 NAS 24 小時實測欄位待部署後採樣填入。
## 2026-12-23｜補齊 Epic #24 分階段量測回滾手冊與四層效能報告範本（#46、#47，離線文件準備）

- **分階段量測與回滾手冊（`docs/performance/rollout-runbook.md`）**：
  - 補齊 Stage A–G（#34/#35 → #31/#32 → #33 → #39/#40 → #37/#38 → #42 → #43/#44）的離線前置 Gate、24h／72h 唯讀匿名量測步驟、業務健康與零重複／零遺失對帳口徑、停損條件、三條獨立回滾路徑（Feature Flag、映像回退 tag 與 bind mount、待 #36–#38 驗證之 SQLite → JSON 匯出）及階段執行紀錄佔位符範本。
- **最終效能對照報告範本與文件索引（`docs/performance/report-issue-24.md`、`docs/README.md`）**：
  - 建立四層分開對照（Algorithm／Worker／End-to-end／Whole-system）、Stage A–G 彙總、未達標項與不可壓縮成本分析及回歸檢核範本（所有優化後欄位皆以 `TBD`／佔位符標示，尚待 #45 與 #46 實測完成後填入，不宣稱驗收或結案）。
## 2026-12-23｜修正硬連結並行探測的換檔競態（#43）

- 探測路徑被替換時，所有共用該工作的呼叫者都會捨棄結果。等待者另行檢查自己的路徑。TikTok 拒絕零秒時長，慢探測不再阻塞其他檔案。

## 2026-12-23｜媒體探測與縮圖重用（#43）

- Node 合併同檔並行探測與縮圖工作，縮圖快取上限由 256 張降至 32 張。TikTok LIVE 與 Catalog 分段各自在程序內重用影片時長。詳見[驗證範圍](docs/performance/media-reuse.md)。

## 2026-12-23｜修正 Archive Viewer 唯讀容器建立頭像覆蓋索引時觸發 SQLite `disk I/O error`

- **頭像 SQLite 改用記憶體暫存排序並補齊失敗連線清理（`viewer/avatar_store.py`、`test/python/test_viewer_avatar_store.py`）**：
  - 在 `_open_archive_db()` 執行 `SCHEMA` 前設定 `PRAGMA temp_store=MEMORY`（與 `shared/relationship_export.py`、`viewer/catalog_index.py` 一致），並於初始化異常時關閉連線，修正 `archive-viewer`（`read_only: true` 且無 `/tmp` tmpfs）對既有大量資料的 `avatars.sqlite3` 建立 `idx_avatars_platform_account_source` 索引時因無法建立磁碟暫存檔觸發 `SQLITE_IOERR_GETTEMPPATH`（`disk I/O error`）而開機崩潰循環的問題。

## 2026-12-23｜Chromium 剖析、有界瀏覽器生命週期與快取移出 HDD（#41、#42）

- **Chromium PSS／洩漏／快取剖析報告（`docs/performance/chromium-profile.md`、`docs/README.md`）**：
  - 完成 DS224+ 實機 `/proc/<pid>/smaps` 與累積 CPU 拆解，定位 `tiktok-catalog` 高 CPU 與高記憶體主因（CDP `Network.enable`／`ServiceWorker.enable` 未關閉導致 `playwright/driver/node` 吃 232.5 MiB PSS 與 141s CPU、1 秒 `park()` 造成無止境 `page.goto()` 重載、匿名 context 永不釋放殘留多餘 renderer、`Default/Cache` 32 MiB tmpfs 滿載）。
- **TikTok Catalog 有界瀏覽器生命週期與錯誤分類修正（`tiktok/catalog_regular_browser.py`、`tiktok/catalog_worker.py`、`tiktok/catalog_browser.py`、`tiktok/catalog_errors.py`、`.env.tiktok.example`、`test/python/test_catalog_anonymous.py`、`test/python/test_tiktok_catalog.py`）**：
  - 修正 CDP 洩漏：`guard_workers()` 清理完畢後立即停用 `ServiceWorker.disable` 並移除事件監聽；`Network.enable` 以零緩衝參數（`maxTotalBufferSize: 0`）避免無上限累積網路事件。
  - 新增兩段式閒置控制與 RSS 受控回收：短暫保留已凍結頁面（`TIKTOK_CATALOG_PAGE_IDLE_SECONDS=30`）避免同目標重複導航，逾時先 `park()`，再逾 `CHROMIUM_IDLE_RELEASE_SECONDS=180` 完整關閉 Chromium＋Xvfb；並於安全點檢查行程樹 RSS 上限（`TIKTOK_CATALOG_BROWSER_MAX_RSS_MB=768`）。
  - 匿名 context 預設改為按需建立、用完即毀（`TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT=1`）；一般 API 擷取預設阻擋 `stylesheet`（`TIKTOK_CATALOG_BLOCK_STYLESHEET=1`，關係對話框保留 layout）。
  - 修正 `catalog_errors.py` 過度歸類為 `parse_contract` 的問題：將 `TIKTOK_BROWSER_START_FAILED`、`TIKTOK_POST_FETCH_FAILED`、`TIKTOK_HTTP_REJECTED`、`TIKTOK_STOPPING` 歸類至對應的 `transport`／`network`／`http`／`stopping`。
- **Instagram Chromium 輕量化參數與三容器快取移出 HDD（`src/instagram/chromium-args.mjs`、`src/instagram/fetch-*.mjs`、`src/instagram/target-user.mjs`、`src/instagram/check-session.mjs`、`src/instagram/guard-selftest.mjs`、`docker/compose.tiktok.yml`、`docker/compose.watch.yml`）**：
  - 抽取共用 `INSTAGRAM_CHROMIUM_ARGS`，停用背景連線、元件更新、Safe Browsing 自動更新、UMA metrics 與 GPU shader 磁碟快取。
  - 擴大 `tiktok-catalog` `Default/Cache` tmpfs 至 `64m`，並將 `tiktok-catalog`、`ig-watch`、`tiktok-browser-resolver` 的純快取／遙測目錄（`Safe Browsing`、`component_crx_cache`、`CertificateRevocation`、`segmentation_platform`、`Service Worker`、`Shared Dictionary`）移入有界 tmpfs，保留所有登入認證檔於持久 volume。

## 2026-12-23｜NAS 磁碟 I/O 寫入放大與 SQLite 鎖爭用首波優化（#29、#30、#36）

- **TikTok Catalog SQLite 與心跳降 I/O（`tiktok/catalog_worker.py`、`tiktok/worker.py`、`test/python/test_catalog_sqlite.py`）**：
  - `catalog.sqlite` 改以 `PRAGMA journal_mode=TRUNCATE` 與 `PRAGMA synchronous=NORMAL` 運行（完整相容唯讀 `:ro` 容器讀取），消除每次 `commit()` 在 btrfs CoW 觸發的 journal 建刪與目錄 metadata 寫入放大。
  - `tiktok/worker.py` 的 `atomic()` 支援 `sync` 與 `mode` 參數；`tiktok-watch` 與 `tiktok-catalog` 的易失性心跳檔 `health.json` 改以 `sync=False` 寫出（持久狀態與事件檔維持 `fsync`），且 `tiktok/catalog/health.json` 設為 `0644` 供唯讀匿名基線採樣腳本讀取。
- **Archive Export 空轉心跳降寫入（`export_service/server.py`、`test/runtime/runtime_export.py`）**：
  - `export_service` 的 `HEARTBEAT_INTERVAL` 調整為 `30` 秒（Docker healthcheck 門檻 `120` 秒），且 `health.json` 心跳改為 `sync=False`（不再每 15 秒觸發檔案＋目錄雙 `fsync`），持久檔 `state.json`／`reports.json` 維持嚴格雙 `fsync`。
- **Telegram 無效聊天室告警防呆（`src/telegram/telegram-client.mjs`、`src/telegram/telegram-delivery-broker.mjs`、`src/telegram/telegram-delivery-worker.mjs`、`src/telegram/telegram-delivery.mjs`、`test/node/telegram-experience.test.mjs`）**：
  - `TelegramClient` 辨識 `chat not found`、`user is deactivated` 與 `bot was blocked by the user` 並透傳 `chatUnavailable` 旗標。
  - `PersonalDelivery` 對無法送達的系統告警／每日摘要（`alert`／`summary`）在遇 `chatUnavailable` 或 400／403 失敗達 5 次時記錄 `PERSONAL_DELIVERY_DROPPED` 並移出待送佇列，避免單一無效白名單帳號將全站 `telegramOk` 永遠拉黑（媒體通知仍維持嚴格重試）。
- **Archive Viewer 降低背景全量掃描讀盤（`viewer/server.py`、`viewer/avatar_store.py`、`docker/compose.viewer.yml`、`.env.example`、`test/python/test_viewer_integration.py`、`test/python/test_viewer_avatar_store.py`）**：
  - `ARCHIVE_VIEWER_INDEX_INTERVAL_SECONDS` 預設值由 `300` 秒調整為 `900` 秒（與 `viewer/server.py` 一致）。
  - 當管理員透過 `/viewer` 關閉檢視器且首次索引已完成時，背景執行緒跳過全量磁碟掃描並每 30 秒檢查開關狀態，啟用後立即恢復刷新。
  - `viewer/avatar_store.py` 新增 `idx_avatars_platform_account_source` 覆蓋索引，讓 `_collect_candidates()` 改走 Covering Index Scan，消除每 10 分鐘全表掃描 578 MiB 含 BLOB `avatars` 主表造成的高讀盤。
- **IG Watch Chromium 暫存資料庫移入 tmpfs（`docker/compose.watch.yml`）**：
  - 將不含登入憑證的高頻寫入目錄（`segmentation_platform`、`Site Characteristics Database`、`Sessions`、`Sessions_Encrypted`、`shared_proto_db`）掛載為有界 tmpfs，避免每次子行程啟動 Chromium 觸發數十 MiB 實體磁碟寫入與 btrfs CoW 放大。

## 2026-12-23｜Epic #24 效能優化第二波：合併持久化、統一事件分派、X 排序消除與事件驅動排程（#32、#33、#35、#39）

- **寫前界線與持久化合併提交（`src/x/x-watch.mjs`、`src/telegram/telegram-delivery.mjs`）**：
  - 引入 `markDirty()`／`flushDirty()` 與 `persist({ barrier })`：所有外部可見副作用（發送 Telegram 通知、寫入 `inflight`／`seen`、刪除 pending payload）維持嚴格 write-ahead barrier，將無外部副作用的清理與內部排程時間戳合併至週期尾端單次落盤。
- **統一 Telegram TikTok 事件分派器（`src/telegram/event-dispatcher.mjs`、`src/tiktok/tiktok-delivery.mjs`、`src/telegram/telegram-delivery-worker.mjs`、`src/telegram/telegram-control.mjs`、`docker/compose.watch.yml`、`.env.example`、`docs/operations/telegram.md`）**：
  - 新增 `TikTokEventDispatcher`（由 `TELEGRAM_DISPATCHER=lanes|unified` 控制，預設 `lanes`），以單次目錄掃描與 `(size, mtimeMs)` 快取將事件分派至 4 條獨立 lane 佇列，避免重複讀取與解析，同時維持大檔影片不阻塞 Story／通知與 malformed backoff。
  - `telegram-control.mjs` 改以 `SettingsStore.version` 偵測設定異動，省去每次交易兩次全量 `JSON.stringify`。
- **NAS 24 小時優化前效能基線報告（`docs/performance/baseline-2026-12.md`、`docs/README.md`）**：
  - 完成 DS224+ 25.45 小時（1,417 筆）唯讀匿名基線採樣與分析，確認 Chromium 容器群（`tiktok-catalog` + `ig-watch` + `resolver`）佔用 ~1.60 GiB RAM 與主要 CPU／磁碟寫入，據此確立 T14／T15／#50 為最高優先、Rust 重寫（#49）目前維持 No-Go。
- **X Worker O(n) 排序消除與事件驅動排程（`src/x/x-watch.mjs`、`src/x/x-pending-index.mjs`、`src/x/x-scheduler.mjs`、`docker/compose.x.yml`、`.env.example`、`docs/operations/x.md`）**：
  - 以單趟 `findEarliestHistory()` 與 `topHistoryJobs(50)` 取代 `hasRunnableHistory`、`startNextHistory` 與 `health()` 的全量歷史排序。
  - 新增 `X_EVENT_DRIVEN=0|1`（預設 `0`）事件驅動排程與可中斷睡眠，有待處理任務時立即續跑（仍受 15 秒預算與 `archive-pressure` 並行上限節流，不提高外部 API 頻率），無工作時依最早到期排程睡眠（上限 60 秒）；並透過 `fs.watch` 監看 `settings.json`（僅在 `xRequests`／`xTargets`／`allowedIds` 異動時喚醒，失敗自動降級 60 秒安全網）及 `WakeCounter` 於 `x/health.json` 輸出 `scheduler.wakesLastHour` 指標。
  - `bench/run-bench.mjs` 補齊 `x-persist`（`x-watch` 狀態落盤＋目錄同步）與 `ingest-personal`（`ingestPersonalEvents` 批次匯入）兩項離線基準測試。

## 2026-12-22｜Epic #24 效能優化第一波：目標口徑、基線工具、X 優先佇列與狀態儲存 COW（#27–#29、#31、#34）

- **效能目標與離線基準測試（`docs/performance/optimization-targets.md`、`bench/`、`package.json`、`scripts/collect-nas-performance.py`、`test/python/test_collect_nas_performance.py`）**：
  - 統一 Epic #24 的 Committed／Stretch 目標與四層分開報告口徑（Algorithm／Worker／End-to-end／Whole-system），並明列不可壓縮成本。
  - 擴充 `scripts/collect-nas-performance.py`（`--docker`、`--system`、`--samples`、`--output`）以唯讀匿名方式收集容器資源、記憶體／Swap、磁碟計數與 X／TikTok 串流健康摘要。
  - 新增 `npm run bench`（`bench/run-bench.mjs`、`bench/compare.mjs`）提供獨立子程序、三次取中位數的離線基準測試套件（涵蓋 X pending 排程、`AtomicStateStore` 與事件目錄掃描）。
- **X Pending 持續維護優先佇列與歷史索引（`src/x/x-pending-index.mjs`、`src/x/x-watch.mjs`、`docker/compose.x.yml`、`.env.example`、`test/node/x-pending-index.test.mjs`）**：
  - 新增 `XPendingIndex`（live／quiet／retry 三個 binary min-heap＋lazy deletion＋有界自動壓縮）與 `XHistoryKeyIndex`（增量歷史 key 反向索引），透過 `X_SCHEDULER=legacy|indexed` 開關控制（預設 `legacy` 以便 NAS 24 小時基線收斂後漸進切換與一鍵回滾）。
  - 經 10,000 次隨機動態操作 differential 測試驗證 `indexed` 與 `legacy` 每輪選取順序完全一致。
- **AtomicStateStore Copy-On-Write 與預序列化優化（`src/shared/atomic-state-store.mjs`、`test/node/atomic-state-store.test.mjs`）**：
  - 以輕量 COW draft proxy 取代每輪全樹 `structuredClone`，無變更交易（no-op）零複製、零序列化；`writeSnapshot()` 支援重用已序列化字串消除重複 `JSON.stringify`，並維持錯誤隔離與外部替換物件獨立性。

## 2026-12-22｜Archive Viewer 新增管理員 `/viewer` 即時開關控制（Fail-Closed）

- **Telegram 管理員 `/viewer` 控制面板（`src/telegram/telegram-menu.mjs`、`src/telegram/telegram-settings.mjs`、`test/node/telegram-control.test.mjs`）**：
  - 僅允許擁有者（`ownerId`）輸入 `/viewer` 開啟 Archive Viewer 控制面板並透過按鈕即時切換開啟／關閉，狀態持久化至 `data/control/settings.json` 的 `viewer` 欄位；一般白名單使用者無法開啟面板或觸發 `viewer:*` 回呼。
- **Archive Viewer 唯讀設定守衛（`viewer/access.py`、`viewer/server.py`、`test/python/test_viewer_access.py`、`test/python/test_viewer_integration.py`）**：
  - 新增 `ViewerControlGate`，以 `(dev, ino, mtime_ns, size)` 快取讀取唯讀 `/control/settings.json`，正式環境強制 fail-closed（未設定、缺檔或設為關閉時一律停用，切換後免重啟立即生效）。
  - 關閉時維持 `/health` 正常回傳並附加 `viewerEnabled` 欄位（避免觸發 Docker healthcheck 與看門狗誤報）；通過 Access JWT 驗證後的頁面請求回傳 503 提示頁，API、靜態資源與媒體請求回傳 503 `VIEWER_DISABLED`。
- **文件同步（`docs/architecture/archive-viewer.md`、`docs/operations/telegram.md`）**：
  - 補充 `/viewer` 管理員指令、fail-closed 行為與部署驗證說明。

## 2026-12-22｜修正看門狗漏報與重複通知（#26）

- Resolver 偵測持鎖超時，心跳寫入失敗後重試。Viewer 首次回傳未就緒的 503 即納入監控，明確停用的匯出與檢視服務忽略殘留狀態。
- Telegram 直連備援共用失敗門檻與冷卻期。輪詢間隔上限為 60 秒，補充首次更名的映像建置步驟與回歸測試。

## 2026-12-22｜X 帳號池恢復與維運修正（PR #25）

- 空池可在閒置檢查時同步更新的 Cookie。讀取失敗或一般端點解鎖不會提早解除停權退避，補入帳號也不會重設每日預算。
- 隔離停用帳號損壞的 locks，節流告警降級，並在匯入中斷時嘗試恢復原先運行的 x-watch。

## 2026-12-21｜更名並升級 `social-media-stalker-watchdog` 為全服務獨立看門狗並修復自身健康檢查

- **看門狗更名與全服務獨立監控（`src/shared/watchdog-monitor.mjs`、`src/shared/watchdog.mjs`、`docker/compose.health.yml`、`docker/compose.tiktok.yml`、`docker/compose.export.yml`、`tiktok/browser-resolver/resolver.py`、`viewer/status_collector.py`）**：
  - 將 `ig-watchdog` 全面更名為 `social-media-stalker-watchdog`（含 Compose 服務、跨模組參照、Archive Viewer 狀態頁、`AGENTS.md`、文件與 `.env.example`），沿用既有 `data/watchdog/` 目錄與 `WATCHDOG_STATE_DIR`（向後相容 `IG_WATCHDOG_DIR`）以無痛遷移。
  - 擴充為不依賴其他 Worker 的獨立容器，同時監測 `ig-watch`、`stalker-telegram`、`x-watch`、`tiktok-watch`、`tiktok-catalog`、`tiktok-browser-resolver`（新增原子心跳檔）、`telegram-bot-api` 與選用的 `archive-export`（`/exports:ro`）、`archive-viewer`（HTTP `/health` 自動發現或強制監控），並支援可選主機端唯讀容器快照（`WATCHDOG_CONTAINER_STATUS_FILE`，Docker socket 維持留在主機端）。
  - 嚴守單一寫入者邊界：`data/control/` 與 `data/exports/` 維持 `:ro`；服務異常與恢復經既有 Telegram 告警路由（`telegram-events/` 與 `PersonalDelivery` 自動清理）派送，`stalker-telegram` 失聯時維持直連備援告警。
- **修復看門狗自身健康檢查與防告警洗版（`src/shared/watchdog-monitor.mjs`、`src/shared/watchdog.mjs`、`docker/compose.health.yml`、`test/node/watchdog.test.mjs`、`test/python/test_viewer_status.py`）**：
  - 修正原健康檢查因綁定 `(h.activeIssues||0)===0` 與 `h.telegramOk` 導致受監測服務有異常時看門狗自身被誤判長期 `unhealthy` 的缺陷；改以 `node /app/src/shared/watchdog.mjs --healthcheck` 檢查自身心跳新鮮度、`phase` 與 `selfOk`，僅在看門狗本身故障、停滯或退出時才回報不健康。
  - 導入已知降級狀態豁免（如 `x-watch` 於 twscrape 帳號池 `active=0` 時延後關係掃描或啟用 vxTwitter 備援、`tiktok-catalog` 單一串流暫時重試／待補查、`ig-watch` 既有子異常與 `archive-viewer` 快取續服），搭配啟動寬限期、連續失敗門檻、去重冷卻（預設 15 分鐘）與維護靜音清單（`WATCHDOG_MUTED_SERVICES`），防止告警洗版並於恢復時發送恢復／清理事件。

## 2026-12-21｜X twscrape 帳號池全滅（`active=0`）監控告警、優雅降級自動續跑與維運工具（Issue #22）

- **帳號池健康監控、低水位門檻告警、去重冷卻與恢復通知（`src/x/x-watch.mjs`、`docker/compose.x.yml`、`.env.example`、`viewer/status_collector.py`）**：
  - `refreshPool()` 完整保留並發布 `total`、`active`、`inactive`、`locked`、`available`、`minActive` 與 `degraded` 欄位至 `x/health.json`（啟動時立即重讀 `accounts.db`），新增 `X_POOL_MIN_ACTIVE`（預設 `1`）與 `X_POOL_ALERT_COOLDOWN_SECONDS`（預設 `3600`）環境變數。
  - 當 `active=0` 或 `active < X_POOL_MIN_ACTIVE` 連續 3 次檢查時透過既定 Telegram 告警路由（`noticeKey: 'pool'`）通知 Bot 擁有者，明確區分日常 FxTwitter／vxTwitter 監控不受影響與歷史／關係任務已延後；支援低水位→耗盡即時升級、同等級去重、震盪冷卻節流，以及 `active >= X_POOL_MIN_ACTIVE` 恢復通知。Archive Viewer `StatusCollector` 同步將 `pool.degraded` 反映於 `x-watch` 服務狀態與去識別化 `pool` 摘要，不誤報容器故障。
- **歷史回補與追蹤關係顯式優雅降級與自動續跑（`src/x/x-watch.mjs`、`x_worker/x_relationships.py`）**：
  - 修正已知 `active=0` 時 `startNextHistory()` 與 `pollRelationships()` 仍反覆啟動 Python 子程序撞錯的問題：改為在排程層直接延後（標示 `X_NO_ACCOUNT_AVAILABLE`、不消耗重試次數、不發假「已開始」通知、不洗版等待進度事件、不推移關係到期排程），並於 `x/health.json` 發布 `relationships.status=deferred` 狀態；`x_relationships.py` 入口亦於呼叫 `twscrape` 前先以唯讀檢查 `pool_status`，`active=0` 時先安全重播任何已完成未提交的 pending 觀測再直接回傳 exit code `4`，確保零資料遺失且絕不將不完整快照標記為完整。
  - 修正先前 `active=0`（`nextAvailableAt=null`）後補入新帳號時因 `knownUnlock=false` 未即時喚醒關係掃描的缺陷：一旦 `refreshPool()` 偵測到 `active >= 1` 且 `available >= 1`，立即喚醒所有延後中的顯式歷史回補、停機缺口補抓與追蹤關係掃描（含先前 exit code `4` 或 `7` 退避後歷經 `active=0` 並補入新帳號的情境）。
- **去識別化維運工具、瀏覽器 Cookie 陣列匯入與營運文件（`x_worker/x_account_pool.py`、`x_worker/x_history_worker.py`、`scripts/x-pool.sh`、`docs/operations/x.md`）**：
  - `x_history_worker.py status` 新增 `--detail` 匿名化逐槽位診斷（安全分類 `errorCategory` 如 `suspended_or_locked`／`login_challenge_366`／`auth_expired`，絕不輸出使用者名稱、Cookie、代理帳密或原始錯誤本文），並為 `import-cookie` 補上 `add-cookie` 別名；`parse_cookie_input()` 擴充支援瀏覽器擴充匯出的 JSON 陣列格式（`x.com` 優先於 `twitter.com`）。
  - 新增主機端輔助腳本 `scripts/x-pool.sh`（支援 `status --detail` 與 `add-cookie`，拒絕命令列傳入 Cookie 與 symlink 檔案並透過 `stdin`／遮蔽提示寫入），並於 `docs/operations/x.md` 補齊 `twscrape` 自動登入 error 366 說明與手動瀏覽器登入＋`add-cookie` 逐步操作手冊，及對應 Node／Python 離線測試。

## 2026-12-16｜X 日常輪詢與頭像／橫幅補查移除指數退避，改為固定 5 分鐘重試

- **移除日常時間軸與頭像／橫幅檢查指數退避並收斂既有狀態（`src/x/x-watch.mjs`、`test/node/x-watch.test.mjs`、`test/node/x-avatar.test.mjs`、`docs/operations/x.md`）**：
  - 時間軸 `pollAccount()` 失敗後不再依 `failures` 做指數退避（原最長 60 分鐘），亦移除 `fallbackProfileCheck()` 的 10／15 分鐘退避上限覆寫，改為無論累計失敗次數或 vxTwitter 備援成敗皆固定於 `X_CHECK_INTERVAL_SECONDS`（預設 5 分鐘）後重試，同時完整保留 `count=100 → 20` 降級、前 2 次可恢復錯誤靜默、單次告警、缺口補抓、vxTwitter 降級備援與恢復重置邏輯。
  - 頭像／橫幅 `pollAvatar()` 補查失敗改以固定 5 分鐘（`300s`）重試取代指數退避，正常成功週期維持 1 小時，vxTwitter 頭像備援維持不變。
  - 啟動與輪詢階段自動將既有 `worker.json` 中處於失敗狀態且 `nextAt` 過長的帳號（含時間軸、頭像與橫幅）安全收斂至最多 5 分鐘內重試，且不影響健康帳號既定排程。

## 2026-12-15｜X 日常監控與手動連結補齊 vxTwitter 輕量容錯備援與降級健康檢查

- **FxTwitter 時間軸／個人頁／單篇連結容錯與 vxTwitter 輕量備援（`src/x/x-model.mjs`、`src/x/x-watch.mjs`、`docker/compose.x.yml`、`test/node/x-watch.test.mjs`、`test/node/x-avatar.test.mjs`、`docs/operations/x.md`）**：
  - 將日常時間軸 `count=100 → count=20` 降級條件由僅限 `X_HTTP_404` 擴充至涵蓋 `X_HTTP_5xx`；當時間軸連續 3 次可恢復失敗時，改以 15 分鐘時間桶查詢 `api.vxtwitter.com/{user}?t={bucket}`（繞過 Cloudflare 24 小時舊快取並以 `fetched_on` 防呆避免陳舊頭像／計數倒退），在 FxTwitter 短暫中斷期間持續維護頭像追蹤、官方計數與新貼文數異動偵測（偵測到增量時將退避上限收斂至 10 分鐘，否則 15 分鐘，不再卡滿 1 小時），且維持單次告警不洗版 Telegram。
  - `pollAvatar()` 於 FxTwitter 個人頁端點失敗時自動以 vxTwitter 補查頭像與官方計數，並保留既有橫幅（`header_photo`）狀態不誤判清空；`manualRequests()` 於 FxTwitter 單篇端點回傳可恢復錯誤時回退 `api.vxtwitter.com/{user}/status/{id}`（保留文字、原圖、影片、`altText` 與引用貼文 `qrt`）。
  - `x/health.json` 新增 `fallback` 與 `fallbackActive` 欄位，同步調整 `docker/compose.x.yml` 健康檢查條件為 `!t.failures || t.fallbackActive`，使單一帳號上游短暫波動且由備援接手時不誤判整個 `x-watch` 容器不健康，雙源皆失效或程序卡死仍如實回報異常。

## 2026-12-14｜TikTok LIVE 斷流重連、狀態分級告警與去識別化日誌修復

- **TikTok LIVE 房間狀態區分與統一串流錯誤處理（`tiktok/vendor/tiktok_recorder.py`、`tiktok/vendor/tiktok_api.py`）**：
  - 明確區分 `liveRoom.status`（`2` 直播中、`3` 主播暫停、`4` 已結束與未知狀態），日誌輸出實際 `status` 與 HTTP 狀態碼，並遮蔽所有網址查詢參數、Cookie 與簽章 token。
  - 修正切換串流候選時 `_stream_retry_failures` 未歸零導致後續候選零重試的缺陷；將 FFmpeg HLS 讀取改為擷取並去識別化 `stderr` 後統一拋出 `StreamError`，與 FLV 共用重試、完場確認與實際協定 `stage` 紀錄。
  - 錄影中途斷流且房間尚未結束時，立即封存已完成分段並於 75 秒觀察窗口內以 `2s → 5s → 10s → 15s` 指數退避重新解析 `room_id` 與候選網址（納入原閒置之 `_get_stream_urls_from_user_room_api()` 作為備援），輪換 FLV／HLS 協定並以 `_part2` 等獨立分段檔續錄，避免追加覆寫損檔；正常完場（`status=4`）維持零延遲即時轉檔。
- **告警分級、去識別化日誌與殘留告警清理（`tiktok/worker.py`、`src/tiktok/tiktok-delivery.mjs`、`test/python/test_tiktok.py`、`test/node/tiktok.test.mjs`）**：
  - 移除 `logging.disable(logging.CRITICAL)`，改掛 `RedactingLogFilter` 保留 `INFO`/`WARNING`/`ERROR` 日誌並對訊息與 traceback 全程遮蔽簽章參數與 Cookie；`tiktok-delivery.mjs` 補上 `TIKTOK_NOTICE_UPDATED` 結構化日誌（僅記 `noticeKey`/`messageId`/`resolved`，不含內文）。
  - 實作告警分級：觀察窗口內房間轉為 `status=4` 結束或持續 `status=3` 暫停時改發單次 `ℹ️` 資訊通知（附保留秒數與 JST 時間，不留下未解決置頂告警）；僅於 `status=2` 逾時仍無法恢復、WAF／憑證攔截或磁碟異常時觸發 `🚨` 告警。啟動後首次健康輪詢同步唯讀檢查並自動清除跨重啟殘留的 `live-monitor` 舊告警。

## 2026-12-12｜Telegram 相簿封存檔配送與拒收診斷

- `sendMediaGroup` 收到 400 時記錄 `TELEGRAM_ALBUM_REJECTED`，辨識常見 Bot API 錯誤描述及回應中的媒體項次。日誌僅使用固定描述，重試與配送收據沿用原流程。
- Instagram 貼文相簿使用 Local Bot API 且全組已封存時，由配送程序驗證並傳送本機檔案。使用雲端 API 或本機檔案未齊全時沿用 CDN 網址配送。

## 2026-12-09｜全專案深度審查 Phase 1 高危修復與 Phase 2 死碼清理及 NAS 效能優化

- **Telegram 控制面、共用層與 TikTok Node 配送修復與降載（`src/telegram/`、`src/shared/`、`src/tiktok/`）**：
  - `telegram-delivery-broker.mjs` 補列 `TELEGRAM_DELIVERY_CANCELLED`、修正大小寫不敏感 `file:` 與 `cover` 驗證並於啟動時清理殘留 `.broker-upload/`；`telegram-delivery-worker.mjs` 為 `personal` 事件補上單檔 `try/catch` 隔離、異常立即設 `stopping=true` 並節流健康 IPC 上報。
  - `tiktok-delivery.mjs` 與 `tiktok-content-files.mjs` 修正跨 lane `ENOENT` 假報錯、壞檔退避、`manualDone` 涵蓋 `requestIds`、冷卻中回報 `ok=false`、全面改用 `pathToFileURL()` 並將 `tikTokContentPlan()` 移出收件人迴圈；`telegram-settings.mjs` 修正非 owner 使用者被強制開啟 TikTok `like` 通知，`tiktok-settings.mjs` 補齊 `tiktokRequests` 驗證。
  - `telegram-control.mjs` 與 `telegram-replies.mjs` 改以 `reports.json` mtime/size 檢查消除 `ARCHIVE_EXPORT_ENABLED=1` 時每 250ms 空跑 `transact()`，修正 `earlyAcknowledged` 條目洩漏並對 `completedHistoryPanels` 加上 `catalog-*.json` 變動檢查；`telegram-client.mjs` 防護非物件 JSON 回應並於喚醒時中止過期 slot timer。
  - `archive-pressure.mjs` 改為狀態變動立即寫、未變動 15 秒節流寫盤且 `PressureSampler` 優先採 `recentP95`；`atomic-state-store.mjs` 序列化 `recover()`、快取 `serialized` 並避免多餘 `fs.rm`；`error-monitor.mjs` 清理失敗 `.tmp` 並批次清除關係告警；`video-attributes.mjs` 加入 `(path, mtimeMs, size)` 短生命 LRU 快取；`watchdog.mjs` 補環境變數路徑與損毀容錯；`platform-status.mjs`／`admin-status.mjs`／`telegram-menu.mjs`／`tiktok-links.mjs`／`telegram-delivery.mjs` 補齊原型安全、`m.tiktok.com`、過期 Story 檢查與單輪 `catalog` 快取，並移除 `archive-export.mjs` 不可達 `owner` 死分支。
- **Instagram 子系統修復與效能優化（`src/instagram/`）**：
  - 統一 `PROFILE_ENRICH_MAX_BATCH` 與 `IG_PROFILE_DOC_ID` 透傳至 `ig-relationships.mjs`、`fetch-catalog.mjs` 與 `installCatalogGuard`；`watch-story.mjs:save()` 改走含 `fsync` 的 `atomic()`；全面補齊 `targets.mjs`、`fetch-manual.mjs`、`fetch-catalog.mjs` 與 `target-user.mjs` 的 `checkpoint_required`／`/checkpoint` 偵測。
  - `manual-jobs.mjs` 補上 DASH `.video`/`.audio` 暫存檔清理、壞檔偵測與 progressive fallback，並快取已終結 job 與單次遷移大幅降低 `due()` 每秒同步掃盤；`fetch-story.mjs`、`check-session.mjs`、`login.mjs` 全面啟用 `serviceWorkers: 'block'`，移除 `fetch-story.mjs` 原始 `bodyPreview` 日誌並先驗 Guard 後寫檔；`story-media.mjs` 對未知 `media_type` 改 fail-closed；`watch-media.mjs` 納入別名與 `checkpointFile` 容錯；`ig-relationships.mjs` 補子進程 timeout 與安全 stderr；`archive-layout.mjs` 補 stale lock 回收，並清理 `CATALOG_HTTP_DIAGNOSTIC`、廢棄 `.form` 等死碼。
- **X／Twitter 跨語言子系統修復與效能優化（`src/x/`、`x_worker/`）**：
  - 修復 `x_worker/x_archive.py` 中 `retain_photo_alt()` 在真實 `twscrape` `@dataclass` 下因 `dataclasses.asdict()` 丟棄 `altText` 的嚴重缺陷（新增真實 dataclass 回歸測試），修正 self-repost 大小寫比對、`ArchiveDB.export()` 原子寫入、UTC 日期轉換、`PRAGMA busy_timeout`、API timeout 與 `search_progress` 快取。
  - `x_account_pool.py` 與 `x_history_worker.py` 改用 `BEGIN IMMEDIATE`、`PRAGMA user_version=4`、`x.com` cookie 優先序、`0o600` 暫存檔、symlink 檢查、per-endpoint `pool_status` 與 `SIGTERM` 優雅處理；`extract_x_archive.py` 移除未用獨立下載器死碼並改為串流讀寫 JSONL 與原子產出 `extract.md`；`x_relationships.py` 防止 `A→B→A` 游標循環並容錯壞 checkpoint／`NULL details`；`x_alt_backfill.py` 排除 `User` 節點、支援 `ext_alt_text` 並改為批次節流寫盤。
  - `src/x/x-model.mjs` 修正 `buildHeaderCandidate` 僅含 `avatar_url` 誤判為空、支援 `/i/status/<id>` 與排除 `.m3u8`；`src/x/x-watch.mjs` 將 `json()` 串流納入 `try/catch` 並處理 HTTP 204、補子進程 timeout 與 `relationshipProcess` 錯誤清理及 `SIGTERM` 停止、保護運行中 `enqueueHistory` 與 `gapAnchor`、保留磁碟錯誤碼立即告警、完成後釋放 `archiveKeys` 並改用 `Set` 與節流寫 job；`src/x/x-delivery.mjs` 補單檔隔離、退避不佔配額、修正 `captionMode=false` 文案洩漏並傳入 `fileResolver`；`src/x/x-menu.mjs` 剝除中文標點並移除死匯出 `xMainMenu`。
- **TikTok Catalog、LIVE Worker 與 Browser Resolver 修復與優化（`tiktok/`）**：
  - `catalog_scheduler.py` 攔截 `account_media()` 的 `LayoutError`、`refresh_one()` 重讀 DB 防 Lost Update、`select_stream()` 批次讀庫；`catalog_worker.py` 修正 `monitorOnly` 保留 `unresolved` (`publishedAt=0`)、`streams.reason` 嚴格白名單、補傳 `kind`、`caption.txt` 原子寫入、`outbox` 含收件人去重、關閉 `requests.Session`、防停機心跳覆寫與兩段式 `ready_items` 消除 `USE TEMP B-TREE FOR ORDER BY`；`catalog_layout.py` 改固定副檔名 `O(1)` 檢查取代全目錄 `glob()`。
  - `catalog_relationship_client.py`、`catalog_relationships.py` 與 `catalog_tiktok_signer.py` 修復 `duplicate_request` 死迴圈、session 輪替洩漏、非 200 WAF 偵測、關機前持久化已完成掃描、暫時性錯誤改短退避與簽章編碼／長度防護；`catalog_regular_browser.py`、`catalog_login.py`、`catalog_query.py` 與 `catalog_browser_worker.py` 修復 `killpg` 孤兒進程、雙 context 關閉、`Singleton*` 清理、24 MiB IPC 上限、570s 逾時與 worker `stdout` 隔離。
  - `tiktok/worker.py` 修正重啟恢復檔名碰撞、豁免合法短尾段、補 `.part.mp4` 清理、指數退避、daemon `processor`、無效 `captures` 清理與 `vendor/tiktok_api.py` 補上 HTTP `timeout=20`；`tiktok/browser-resolver/resolver.py` 移除日誌中真實 `@{user}`、補陳舊 `Singleton*` 清理並阻擋重資源拉流，`Dockerfile` 改用 `python:3.12-slim-bookworm` 與釘版 `playwright==1.58.0`。
- **Archive Viewer、Export 匯出、共用 SQLite 與部署基礎設施修復與強化（`viewer/`、`export_service/`、`shared/`、`docker/`、`igctl`、`scripts/`）**：
  - `viewer/` 修復 `AvatarSQLiteArchive` 跨鎖未提交交易／漏 `rollback()` 並補 `(platform, size)` 覆蓋索引；`AvatarCache` 無鎖讀 `health()`、鎖外 `prune()` 與覆蓋清理舊副檔名；`status_collector.py` 補 `-wal`/`-shm` symlink 檢查、修正 `workerDeadline` 缺省與加入簽章快取；`catalog_index.py` 按帳號分桶索引並單次開啟 TikTok `catalog.sqlite`；`server.py` 與 `access.py` 導入固定執行緒池、`ETag`/`304` 與未知 `kid` 限流刷新；前端修正 `localMediaUrl` regex、`tiktok.js` 切分頁不重建 `<video>`、`AbortSignal.any` Safari 相容、增量翻頁、`/api/accounts` 請求去重與重複 CSS 清理。
  - `export_service/` 補 `DownloadServer` socket timeout 防 Slowloris、`ENOSPC` 先刪 `.part` 再 `persist()`、鎖外執行 `preview()`、快取 `settings.json`、排除 Synology `@eaDir`／`SYNOFILE_THUMB*`、修正 IG highlight URL `highlight:` 前綴、`Snapshot.add()` 已收錄短路並移除不可達 `ExportService.accounts()` 死碼；`shared/relationship_*.py` 修正 `open_database()` 例外防洩漏、`json_patch` 清空 `bio`/`avatar`、減少無變動 `member_profiles` 寫放大與補齊 `snapshots` 複合索引。
  - 部署與維運：移除 `docker/compose.export.yml` 與 `.env.example` 誤入之真實個人網域改用佔位符；`compose.tiktok.yml` 為 `tiktok-catalog` 補掛 `.env.tiktok`、全組補 `logging` 上限與 `tiktok-browser-resolver` healthcheck；清理 `compose.watch.yml` 冗餘設定與合併 Dockerfile 重複層；`igctl` 讓 `preflight` 涵蓋 `--profile '*'` 並擴充 `--no-deps` 防護至全部 `tiktok-vpn` 附屬服務；更新 `scripts/restore-tiktok-after-boot.sh` 納入 `x-watch` 並移除外部舊容器阻塞；強化 `scripts/start-login.sh`（`umask 077`、`-localhost`、`trap` 清理）並修補 `scripts/rotate_recording.py` 與測試檔未關閉 SQLite `ResourceWarning`。

## 2026-12-07｜修正 Archive Viewer 健康檢查遭頭像 SQLite 鎖阻塞與索引失敗重試過久

- **無鎖讀取頭像封存健康摘要（`viewer/avatar_store.py`、`test/python/test_viewer_avatar_store.py`）**：將 `AvatarSQLiteArchive.health()` 改為直接讀取原子替換的 `self.summary` 快照而不搶佔 `self.lock`，避免背景執行全表統計或 SQLite `commit()` 時阻塞 `/health` 導致 Docker healthcheck 逾時（`TimeoutError`／`5s`）。
- **縮短初始未就緒時的索引重試間隔（`viewer/server.py`、`test/python/test_viewer_integration.py`）**：`ViewerServer._refresh()` 於初始索引尚未建立（`index.current is None`）且 `refresh()` 失敗（如遇 `SQLITE_BUSY`）時，改以 `min(interval, 15)` 秒快速重試而非直接等待完整 `interval`（300–900 秒），讓容器能迅速恢復 `ready: true` 與 `healthy`。

## 2026-12-07｜修正 Archive Viewer X 頭像／橫幅紀錄與 Lightbox 圖片放大至全螢幕

- **修正 X 頭像紀錄與橫幅紀錄縮圖溢出至全螢幕（`viewer/web/styles/x.css`）**：為 `.x-avatar-tile` 與 `.x-header-tile` 補上 `position: relative;`，修正其內層 `.archive-thumbnail`（`position: absolute; inset: 0;`）因找不到定位父層而直接向視口擴張覆蓋全螢幕的問題。
- **修正 Lightbox 圖片與影片尺寸規則（`viewer/web/styles/base.css`）**：將 `.lightbox-stage img, .lightbox-stage video` 由 `width: 100%` 改為 `width: auto; height: auto; max-width: 100%; max-height: 100%;`，並為 `.lightbox-stage` 補上 `min-width: 0; min-height: 0;` 與內距留白，避免點開圖片開啟 Lightbox 時，將原尺寸較小的頭像或橫幅強制拉伸放大至全螢幕。

## 2026-12-07｜Telegram 過期通知刪除防卡死與 TikTok Catalog 唯讀 SQLite 鎖爭用緩解

- **Telegram 超過 48 小時通知刪除防無限重試（`src/telegram/telegram-client.mjs`、`src/telegram/telegram-fallback.mjs`、`test/node/telegram-experience.test.mjs`）**：將 `deleteMessage` 遇 `400 Bad Request: message can't be deleted`（含 `message can't be deleted for everyone`）比照 `message to delete not found` 視為終態完成，避免 `recovery` 恢復通知或 watchdog fallback 清理超過 48 小時之舊告警訊息時每 30 秒無限重試、持續寫盤並推高 `api_http` 錯誤次數。
- **TikTok Catalog 與追蹤關係唯讀 SQLite 鎖爭用緩解（`export_service/snapshot.py`、`tiktok/catalog_relationships.py`、`shared/relationship_export.py`）**：維持 `catalog.sqlite` 原有 5 秒寫入 timeout 與相容 `:ro` bind mount 之 rollback journal 模式，將唯讀讀取端 `busy_timeout` 調高至 `15,000 ms`，並將 `export_service/snapshot.py` 讀取 TikTok 紀錄改為 `fetchall()` 後立即關閉連線再於連線外解析 JSON，大幅縮短 SHARED 鎖持有時間以降低 `archive-viewer`／`archive-export` 與 `tiktok-catalog` 之間的 `SQLITE_BUSY` 衝突。

## 2026-12-07｜NAS I/O 背壓改為階梯式降載與放寬磁碟寫入門檻

- **階梯式背壓降載與 HDD 友善門檻（`src/shared/archive-pressure.mjs`、`test/node/archive-pressure.test.mjs`）**：將 `PressureController` 降載曲線由原本直接跳降 `3 → 1` 改為階梯式 `3 → 2 → 1`，並將 `settings_commit`（`checkpointP95Ms`）門檻由 `> 500 ms`／`< 250 ms` 放寬為 `> 1,000 ms` 降載／`< 500 ms` 恢復，保留 `eventLoopP95Ms > 200 ms` 與 `oldestInteractiveMs > 1,000 ms` 的嚴格保護，避免 NAS 傳統硬碟一般背景寫入就把下載並行度長期釘死在 `1`。

## 2026-12-07｜X 與 TikTok 永久失效媒體停止無限重試

- **X 媒體永久失效處理（`src/x/x-watch.mjs`、`test/node/x-watch.test.mjs`）**：當貼文本身仍存在但附帶媒體於 X CDN 回傳 `404`（`X_HTTP_404`）或 `410`（`X_HTTP_410`）時，在經 1 次重試（5 分鐘）確認非暫時性邊緣快取異常且剩餘失敗項目全屬永久失效後，不再拋出 `X_MEDIA_DOWNLOAD_INCOMPLETE` 卡住佇列與觸發封存告警，改為記錄 `X_MEDIA_GONE`、保留已封存的貼文文字與可用媒體、對即時訂閱者照常發出通知並移出 `pending` 佇列；若混有其他暫時性錯誤（如 `503`）則維持原有重試與告警機制。
- **TikTok 待補查永久缺失媒體自動結案（`tiktok/catalog_worker.py`、`test/python/test_tiktok_catalog.py`）**：針對 `unresolved` 項目（如轉發內容原影片已被移除或設私密導致 `TIKTOK_VIDEO_URL_MISSING`／`TIKTOK_ITEM_IDENTITY_OR_MEDIA_INVALID` 等內容失效錯誤），於 `repair()` 連續補查失敗達 6 次且非網路／需人工介入錯誤時，自動標記為 `unavailable` 並停止無限重試（同時清除 `repairAlerted` 並發送恢復通知，讓待補查計數歸零）；若後續輪詢又取得有效媒體則會自動重新排入 `pending`。

## 2026-12-06｜X 防封機制補強：歷史／關係嚴格互斥、分級週期、熔斷與獨立代理綁定

- **歷史回補與追蹤關係嚴格互斥與排程持久化（`src/x/x-watch.mjs`、`test/node/x-watch.test.mjs`）**：修正先前歷史回補與追蹤關係掃描同時並發搶佔同一個 `accounts.db` 帳號池的問題，改由 `x-watch` 全域互斥排程（歷史回補優先，不拖延回補進度）；同步將關係排程 `relationshipDue` 持久化至 `worker.json` 避免容器重啟重打，並新增關係 exit code `6`（每日頁數預算達標延至隔日）與 `7`（疑似停權退避 6 小時並發 Telegram 告警），歷史作業收到防封熔斷錯誤碼即刻中止不再自動空撞。
- **歷史搜尋防封熔斷與移除錯誤遞迴拆窗（`x_worker/x_archive.py`、`x_worker/x_history_worker.py`、`test/python/test_x_enhancements.py`）**：移除未分類錯誤觸發的遞迴二元拆窗（保留資料異常拆窗），新增 `X_ACCOUNT_SUSPECTED_BANNED`（攔截 `AbortReqError`／`XClIdParseError` 如停權帳號於 `SearchTimeline` 回空 404）與 `X_SEARCH_CIRCUIT_OPEN`（預設連續 3 視窗失敗即熔斷）；將視窗預設延遲微調為 `1.5–3.5` 秒（可透過 `X_HISTORY_MODE`、`X_HISTORY_JITTER_MIN`／`MAX`、`X_HISTORY_MAX_CONSECUTIVE_FAILURES` 調整）。
- **追蹤關係分級掃描、每頁隨機延遲與每日頁數預算（`x_worker/x_relationships.py`、`test/python/test_x_relationships.py`）**：預設每日僅自動掃描低消耗的 `following`（`X_FOLLOWING_INTERVAL_SECONDS=86400`），大型 `followers` 改為每 7 天自動掃描一次（`X_FOLLOWERS_INTERVAL_SECONDS=604800`，設 `0` 僅支援 `--kinds followers` 手動觸發）；新增每頁 `3–7` 秒隨機停頓（`X_RELATIONSHIP_PAGE_DELAY_MIN`／`MAX`）、UTC 單日全域頁數上限（`X_RELATIONSHIP_DAILY_PAGE_BUDGET=300`，超額保留 checkpoint 隔日續傳）與 `AbortReqError` 停權熔斷（exit code `7`）。
- **帳號池獨立 Proxy 與 User-Agent 綁定與新建資料庫相容修正（`x_worker/x_account_pool.py`、`x_worker/x_history_worker.py`、`docker/compose.x.yml`、`.env.example`、`docs/operations/x.md`）**：`import-cookie` 擴充選用 `--proxy`（驗證 `http`/`https`/`socks5`/`socks5h` 或 `none` 清除，絕不輸出帳密）與 `--user-agent`，並移除新建 `accounts` 資料表時多餘且不相容於 `twscrape 0.21.0` `Account.from_rs` 的 `inactive_reason` 欄位（既有資料庫於寫入時自動 `DROP COLUMN` 清理，避免觸發 `TypeError` 導致帳號被誤鎖 15 分鐘）；同時將 `x-watch` 切換為 `network_mode: service:tiktok-vpn`，讓 X 所有對外請求統一走 Surfshark VPN 出口，同步更新 Compose 變數與營運文件。

## 2026-12-06｜IG 公開帳號追查配額上限與讓步退額修正，及三平台可選 SQLite 頭像本機封存

- **IG 公開帳號詳情追查放寬上限與修正 `yield` 配額預扣（`src/instagram/ig-profile-enrichment.mjs`、`test/node/ig-relationships.test.mjs`、`docs/operations/instagram.md`）**：完成 Issue #6 48 小時零風控驗收結案後，將 `IG_PROFILE_ENRICH_DAILY_LIMIT` 程式硬上限由 `1,000` 放寬至 `50,000`（`IG_PROFILE_ENRICH_BATCH_SIZE` 上限放寬至 `50`，預設值仍維持保守安全基準），並修正背景追查因前景輪詢、手動下載或背壓讓步中斷（`yield`）時整批預扣不退回的問題：未啟動瀏覽器前讓步全額退還，抓取中途讓步則依實際經過時間與下界延遲保守退回未執行配額。
- **三平台可選 SQLite 本機頭像封存（`viewer/avatar_store.py`、`viewer/relationships_api.py`、`viewer/server.py`、`docker/compose.viewer.yml`、`.env.example`、`docs/architecture/archive-viewer.md`、`test/python/test_viewer_avatar_store.py`）**：新增選用開關 `AVATAR_LOCAL_ARCHIVE_ENABLED=1`（預設 `0` 維持原散檔 LRU 快取）；啟用後由 `archive-viewer` 作為單一寫入者建立 `/cache/avatars.sqlite3`（WAL 模式），跨 Instagram、X 與 TikTok 唯讀關係庫背景低速補抓有效頭像（優先追蹤中與異動成員，以去簽章路徑雜湊去重且不保存原始帶簽章網址，連續暫時錯誤自動退避），同時於 `/api/avatar/{platform}/{id}` 直接秒讀 SQLite 避免 CDN 簽章過期破圖並免除十餘萬碎檔 I/O 與備份負擔。

## 2026-12-06｜TikTok 樣本 C 每頁 30 筆與 1 筆成員對照（Issue #4）

- 同一 NAS VPN 出口下，每頁 30 筆在第 334 頁收到 `hasMore=false`，取得 9,969 名。每頁 1 筆依使用者指示停在第 5,313 頁，已取得 5,300 名，且全部出現在 30 筆結果中。1 筆這輪尚未讀到末頁，不能判斷整份成員集合是否一致。
- 每頁 1 筆有 13 頁回報 `hasMore=true` 並提供可前進的游標，但省略成員清單。測試逐頁標記缺口後接續。停止位置、成員 ID 與統計保存在本機，未寫入正式封存。

## 2026-12-06｜Archive Viewer v2 GUI 美觀與雙端互動細節打磨（Issue #11）

- **設計系統、圖示與雙端殼層（`viewer/web/styles/{tokens,base}.css`、`viewer/web/lib/icons.js`、`viewer/web/components/{shell,filter-bar}.js`）**：改用系統現代無襯線字體與收斂標題字重消除英文字重黏連；以純 DOM inline SVG 圖示取代風格不一的 Unicode 符號；統一全站 `<select>` 自訂箭頭與內距、按鈕／超連結微過渡回饋與圓角帳號選單；實作主題三態圖示（跟隨系統／淺色／深色）並於桌機側欄收合時保留切換鈕；手機版底部導覽改採輕量圖示膠囊、隱藏重複返回／入口按鈕並取消整塊雙排篩選列 sticky 釋放可視空間，桌機篩選面板改為右側完整抽屜並以分隔線整理分組。
- **首頁、監控狀態與格式化修正（`viewer/web/pages/{home,status}.js`、`viewer/web/styles/{home-status,status}.css`、`viewer/web/lib/format.js`）**：修正桌機首頁 2×2 入口卡片左右不等寬及卡片色條圓角毛邊，帳號覆蓋率補上百分比顯示與統一進度條；`formatRelative` 針對 5 秒內改顯示「剛剛」（消除「`0 秒後`」），新增 `formatBytes` 與 `formatRecordedAt`；監控頁服務卡片將時間拆為相對時間＋JST 次行避免孤兒字斷行、頭像快取改以人類可讀容量呈現、追蹤關係完整度統一中文化與色系徽章、總覽橫幅依整體健康狀態動態變色，並區分平台分段頁籤與狀態篩選膠囊。
- **三平台原生感與 Relationships 精修（`viewer/web/pages/{archive-platform,instagram,x,tiktok,relationships}.js`、`viewer/web/styles/{archive-platform,instagram,x,tiktok,relationships}.css`）**：Instagram 修正貼文 Modal 標題與文案重複顯示、限動圓環點開後遺失頭像、輪播加入兩側箭頭與圓點指示器及自訂 Story 進度條；X 調整頭像自然跨騎 Banner 下緣、時間軸封邊圓角、精簡 ALT 徽章並保留 44px 觸控熱區與捲動後顯示的固定回頂端鈕；TikTok 修正 LIVE 錄影時間與檔案大小格式、卡片去重以及播放器「前往原文」按鈕化並移至底部；Relationships 修正成員卡齊平、已檢視狀態柔和降噪、手機五頁籤橫向捲動防拉爆與頂部返回鍵對齊。

## 2026-12-06｜TikTok 追蹤關係正式切換為無瀏覽器匿名簽章與跨工作階段游標接續（Issue #4）

- **純 Python 請求簽章與匿名關係掃描客戶端（`tiktok/catalog_tiktok_signer.py`、`tiktok/catalog_relationship_client.py`）**：將 Issue #4 PoC 驗證結果轉為正式實作——以純 Python 移植 `X-Dynosaur`／`X-Bogus`／`X-Gnarly` 簽章演算法（經跨語言測試向量位元組比對一致），搭配 `curl_cffi==0.17.0`（Chrome TLS impersonation）透過既有 `tiktok-vpn` 出口建立完全匿名工作階段，嚴格限定 `www.tiktok.com` 白名單唯讀路徑，絕不讀取登入 Cookie 或佔用常駐 Chromium。
- **跨工作階段游標接續與保守完整度規則（`tiktok/catalog_relationship_client.py`、`tiktok/catalog_relationships.py`）**：同一游標首次遇 `HTTP 200 / 0 bytes` 空本文或無資料封套時自動重建匿名工作階段重試原游標，成功讀取即歸零；同一游標連續兩次回空、真實上游 `HTTP 429`、WAF challenge、私密碼 `10222`（7 天重查）或游標停滯即立即停止並保留已收成員。依實測結果將每頁請求預設為 `20`（上限夾於 `1–30`，避開 `>30` 回 `100002`）、公開分頁窗口 `PLATFORM_CAP` 調為 `10,000`、累計 profile 記憶體上限調為 `16 MiB`、容忍 `maxCursor=-1`，診斷補充去識別化欄位 `mode`、`pageSize`、`sessionsUsed`、`sessionRotations`、`emptyRecoveries` 與 `durationMs`；未達 `95%` 或未讀到底之快照維持 `partial`／`capped`，確保絕不產生錯誤取消追蹤事件。
- **非阻塞背景執行緒與可回退設定（`tiktok/catalog_relationships.py`、`tiktok/catalog_worker.py`、`docker/Dockerfile.tiktok-catalog`、`docker/compose.tiktok.yml`）**：預設 `TIKTOK_RELATIONSHIP_MODE=anonymous` 於單一背景執行緒執行網路分頁、由主執行緒統一寫入 `downloads/relationships/tiktok.sqlite3`（維持單一 SQLite 寫入者邊界、不阻塞主內容輪詢，收到 `SIGTERM` 時優雅中止並還原未完成排程槽位）；大型部分掃描（`>=50` 頁）遇瞬時重試至少退避 15 分鐘；保留 `TIKTOK_RELATIONSHIP_MODE=browser` 一鍵回退路徑，同步更新 `.env.example`、`.env.tiktok.example`、`docs/operations/tiktok-catalog.md` 與離線測試。

## 2026-12-06｜TikTok 樣本 C 每頁 30 筆邊界驗證（Issue #4）

- 固定樣本 C 與 NAS TikTok VPN 出口。20 筆對照正常，之後逐一測試 31 至 50 筆，20 個值均在首頁回 HTTP 200、應用狀態 `100002`，且沒有成員名單。30 筆首頁實收 30 名，該輪第二頁收到轉接器 `429`，未完成分頁驗證。
- 間隔至少 10 分鐘後重測，30 筆的連續兩頁各實收 30 名，第二頁 30 名全為新成員，兩頁游標皆前進；31 筆再度回 `100002`。在本次樣本與讀取路徑下，30 筆是可正常翻頁的最大實測請求值。未測其他帳號的同類上限，也未寫入正式封存。

## 2026-12-06｜TikTok 樣本 C 每頁 1 筆與 50 筆短測（Issue #4）

- 固定樣本 C 與 NAS TikTok VPN 出口，分別以新匿名工作階段測試。每頁請求 50 筆時，首個名單回應為 HTTP 200、應用狀態碼 `100002`，沒有成員清單。每頁請求 1 筆時，連續 10 頁各回 1 筆、游標持續前進，共取得 10 名不重複成員，第 10 頁仍回報 `hasMore=true`。短測未量到每頁 1 筆的最終頁數，也無法比對 50 筆的成員集合。未將資料寫入正式封存。
- 另一次以 50 筆重查樣本 C 首頁，重新取得 HTTP 200 與 `100002`。回應中的 `status_msg` 為空字串，沒有成員欄位。未找到 TikTok 對這個網頁端點的 `100002` 公開定義，因此保留為原因未知的應用錯誤。

## 2026-12-06｜TikTok 大型公開名單 500 頁上限對照（Issue #4）

- 固定樣本 C、NAS TikTok VPN 出口與唯讀讀取流程，將每頁請求從 20 筆改為 10 筆，逐頁確認實收上限為 10 筆。第 500、501、999 頁皆回報 `hasMore=true`，第 1,000 頁回傳 6 筆及 `hasMore=false`。此讀取路徑可超過 500 頁。
- 每頁 20 筆的基準在第 500 頁取得 9,966 名，每頁 10 筆的對照在第 1,000 頁取得 9,965 名（頁面顯示 88,100 名）。兩輪成員 ID 交集 9,965 名，20 筆基準獨有 1 名，10 筆對照獨有 0 名。兩個頁面大小的末頁都落在約 10,000 筆的分頁窗口，尚未驗證其他帳號是否有相同上限。去重 ID 另存本機私有檔案，未寫入正式封存。

## 2026-12-06｜TikTok 大型公開粉絲名單讀至上游末頁（Issue #4）

- 樣本 C 從首頁重掃，在本機私有資料庫逐頁保存成員 ID 和游標。第 492 頁首次收到應用狀態 `10101`，當時已保存 9,790 名。等待至少 15 分鐘後，從原游標接續成功，第 500 頁明確回報 `hasMore=false`，共取得 9,966／88,100 名（11.31%）。這驗證樣本 C 的此條公開讀取路徑能讀到近一萬名，尚無法據此判定所有帳號的統一上限。
- 本機去重匯出有 9,966 個成員 ID，與暫存資料庫一致，涵蓋上一輪保存的全部 5,009 個 ID。未寫入正式封存。

## 2026-12-06｜TikTok 大型公開粉絲名單 5,000 名門檻試測（Issue #4）

- 使用 NAS 的同一 TikTok VPN 出口測試樣本 C（頁面顯示 88,100 名粉絲）。第 251 頁累計取得 5,009 名不重複成員，TikTok 仍回報有下一頁。測試依門檻停止，本條讀取路徑的名單可超過 5,000 名，整份名單的上限尚未量測。
- 八次回空均由新匿名工作階段從原游標成功接續。5,009 筆公開成員 ID 已以字串格式去重，存放在本機權限為 `0600` 的檔案，未寫入正式封存。

## 2026-12-06｜TikTok 樣本 B 成員集合重現性驗證（Issue #4）

- 原先兩輪僅保存成員計數，無法回溯比對。以同一 NAS VPN 出口及接續規則新跑兩輪，間隔 15 分鐘。兩輪皆在第 199 頁回報 `hasMore=false`，各取得 3,956／4,179 名；本機記憶體內逐一比對成員 ID，交集 3,956 名、雙方各自獨有 0 名，重疊率 100%。紀錄僅保留彙總值，未寫入正式封存。

## 2026-12-06｜TikTok 樣本 B 多次工作階段接續重測（Issue #4）

- 與上一輪相隔至少 15 分鐘，以相同 PoC 和 NAS TikTok VPN 出口重測。第 18、41、68、102、136、177、195 頁回空，七次均用新匿名工作階段接續原游標，送出接續請求耗時 5.5 至 7.7 秒，沒有兩次連續回空。
- 兩輪均在第 199 頁回報 `hasMore=false`，各取得 3,956 名不重複成員。頁面粉絲數由 4,180 降至 4,179，覆蓋率由 94.64% 變為 94.66%。重測比上一輪多換一次，成員數相同；測試紀錄只保留計數，未比對兩輪成員身分。NAS 正式服務與封存未改動。

## 2026-12-05｜TikTok 樣本 B 多次工作階段接續（Issue #4）

- 在 NAS 的同一 TikTok VPN 出口執行唯讀 PoC。游標第一次回空時切換工作階段，若成功讀取該頁便歸零；同一游標連續兩次回空才停止接續。三個離線情境驗證多次接續、第二次連續回空停止、到達末頁及真正的上游 429 停止。
- 樣本 B 在第 25、55、81、99、134、170 頁回空，六次均在新工作階段成功接續原游標，從回空到送出原游標請求耗時 5.5 至 13.1 秒。第 199 頁回報 `hasMore=false`，累計 3,956／4,180 名（94.64%），使用七個匿名工作階段，全程未發生兩次連續回空。因收錄數比顯示計數少 224，結果維持部分名單。NAS 服務和正式封存未改動。

## 2026-12-05｜TikTok 關係名單同 NAS VPN 出口唯讀對照（Issue #4）

- 本機 PoC 經現有 NAS TikTok VPN 出口測試，對 #4 原樣本與樣本 B 各跑兩輪。每輪首次回空後僅切換一次匿名工作階段，四輪均成功從原游標接續，從回空到送出原游標請求約 5.5 至 7.3 秒。四輪最後均再次回空並停止，所有成員只作測試用途。
- #4 兩輪皆於第 57 頁累計 1,137／1,175 名（96.77%），接續分別增加 539、519 名。兩輪取得的成員都包含在正式掃描器的 1,146 名近完整快照中。正式掃描器在 23:04（香港時間）正常排程讀到名單末尾，覆蓋率 97.53%，成員集合與前一份 1,146 名近完整快照完全一致。樣本 B 兩輪取得 1,058／4,180 名（25.31%）及 1,318／4,180 名（31.53%），分別新增 499、440 名，兩輪都包含歷史部分快照的 30 名。樣本 B 最新正式快照仍為空。
- 本次對照使用既有正式快照與獨立匿名讀取，未更動 NAS 服務、登入 Profile 或正式封存。結果支持在後續設計中使用接續結果補充已看到的成員，完整度與取消追蹤判定仍須依正式快照驗證。

## 2026-12-05｜修正 X 媒體準備暫時失敗時過早結案

- Telegram 在送出媒體前遇到暫時性讀取錯誤時，沿用原本的媒體分組，在 1、3、6 秒後分別重試。讀取失敗日誌記錄安全的原因代碼，方便區分檔案一時找不到與權限問題。

## 2026-12-05｜補齊 X／Twitter 頭像與橫幅（`header_photo`）版本追蹤與歷史封存

- **頭像與橫幅模型及高畫質下載（`src/x/x-model.mjs`、`src/x/x-archive.mjs`）**：新增頭像（`validXAvatarUrl`、`isDefaultXAvatarUrl`、`originalXAvatarUrl`、`xAvatarCandidateUrls`、`xAvatarVersionId`、`extractFxAvatar`、`normalizeFxProfileAvatar`）與橫幅（`validXHeaderUrl`、`canonicalXHeaderUrl`、`xHeaderCandidateUrls`、`xHeaderVersionId`、`extractFxHeader`、`normalizeFxProfileHeader`）解析，以及 `XArchive.downloadAvatar`／`downloadHeader` 與 `writeAvatarHistory`／`writeHeaderHistory`。頭像僅允許 `pbs.twimg.com/profile_images/` 白名單並去除縮圖尺寸後綴抓取原圖（404 回退 `_400x400` 與原回應版本，略過預設頭像）；橫幅僅允許 `pbs.twimg.com/profile_banners/` 白名單並優先抓取 `/1500x500` 高畫質版本（404 依序回退 `/1080x360`、`/600x200` 與基礎網址，無橫幅則安全略過）。皆優先以路徑數字 ID、次以正規化路徑 SHA-256 去重，經 magic bytes 與不可變連結原子發布至 `downloads/x/{帳號}/{avatar,header}/`。
- **日常零額外請求追蹤與補查（`src/x/x-watch.mjs`、`docker/compose.x.yml`、`.env.example`）**：新增 `X_AVATAR_ENABLED`／`X_AVATAR_INTERVAL_SECONDS` 與 `X_HEADER_ENABLED`／`X_HEADER_INTERVAL_SECONDS`（預設 `1`／`3600`）。有貼文帳號直接從日常 FxTwitter 時間軸回應提取頭像與橫幅零額外請求；無貼文或未帶個人資料欄位的帳號則共用一次 FxTwitter Profile API 查詢補查，錯誤獨立隔離於 `avatar.failures`／`header.failures` 不影響貼文監控與容器健康，採靜默歷史封存並記錄變更、回退與清除至各自 `history.json`。
- **封存匯出與 Archive Viewer 整合（`export_service/snapshot.py`、`viewer/catalog_index.py`、`viewer/web/`）**：ZIP 封存匯出納入 `x/{帳號}/{avatar,header}/` 與 `history.json`（含零貼文純頭像／橫幅帳號）；Archive Viewer 索引 X `avatar` 與 `header` 類型，自動於 X 帳號頁頂部顯示真實封存頭像與橫幅並新增「頭像紀錄」與「橫幅紀錄」分頁（支援點擊頂部頭像／橫幅直達），且維持貼文官方口徑與媒體牆不計入頭像與橫幅。
- **測試與文件**：新增 `test/node/x-avatar.test.mjs`，擴充 `test/node/viewer-x-view.test.mjs`、`test/runtime/runtime_export.py` 與 `test/python/test_viewer_index.py`，並更新 `docs/operations/x.md` 與 `docs/architecture/archive-viewer.md`。

## 2026-12-05｜修正 Archive Viewer X 貼文封存數對照口徑不一致

- **統一 X 封存貼文分子口徑（`viewer/web/pages/home.js`、`viewer/web/pages/x.js`）**：修正 `/x` 平台列表頁（原本未計入 `repost`）與 `/x/{account}` 帳號頁（原本僅計入 `post + quote`、未計入 `reply` 與 `repost`）在對照官方 `statuses_count` 時的分子落差，統一改為 `post + quote + reply + repost`，與 `/status` 監控狀態頁之 `uniquePosts` 及 X 官方口徑一致，並於 `test/node/viewer-x-view.test.mjs` 補齊單元測試。

## 2026-12-05｜清理 Telegram 舊版 IG 背景告警

- IG 名單與帳號詳情補查失敗已改由日誌記錄。Telegram 跳過舊版遺留的待送告警，保留已送出通知的識別紀錄及恢復事件清理。NAS 查到一則舊補查告警因收件聊天找不到而反覆收到 HTTP 400，同日 IG 背景補查已成功寫入新資料。

## 2026-12-05｜TikTok 公開粉絲名單空回應冷卻測試（Issue #4）

- 本機匿名分頁在讀取 25 頁、498 名不重複成員後，第 26 頁重現上游 HTTP 200 零位元組本文。以同一工作階段和游標，在每次收到空回應後分別等 60、180、300 秒才重查，三次均回空。最後一次距首次失敗約 9 分鐘，期間有兩次探測。
- 獨立重測在第 30 頁首次回空，之前取得 578 名不重複成員。保留同一匿名工作階段並連續 600 秒不發請求，重查原游標及首頁均仍回上游 HTTP 200 零位元組本文。為維持對照，僅延長本機轉接器的工作階段保留時間。這次觀察涵蓋到 10 分鐘，實際恢復時間未量得。
- 延長測試在第 43 頁首次回空，之前取得 837 名不重複成員。同一匿名工作階段與游標分別在無請求 15、30、60 分鐘後重查，皆回上游 HTTP 200 零位元組本文。第三次距首次失敗約 105 分鐘。同出口另開匿名工作階段，每頁請求 30 筆、至少間隔 9 秒，首頁可讀，累計 508 名後第 18 頁回空。NAS 既有快照另記錄此名單回空後分別相隔 11 分 39 秒及 17 分 46 秒取得 97.53% 覆蓋率。
- 同一工作階段再等待 120 分鐘後，原游標仍回上游 HTTP 200 零位元組本文，距首次失敗約 3 小時 45 分鐘。這兩小時沒有使用該工作階段發出其他請求，其間曾由同出口另開工作階段測試名單。
- 跨工作階段游標測試使用另一份公開 following 名單。兩個獨立匿名工作階段用相同游標取得完全相同的 20 名成員，新工作階段的下一游標亦有前進。這次驗證游標可跨工作階段使用，尚未驗證 #4 失敗的第 43 頁能以此方式恢復。
- 本機接續原型以另一輪 #4 公開粉絲名單實測。前 32 頁取得 638 名後，第 33 頁收到上游 HTTP 200 零位元組本文。等待 5 分鐘，僅換一次匿名工作階段，原游標直接取得 19 名新成員，最後在第 58 頁到達清單末尾，共 1,146／1,175 名（97.53%）。原型保守標為部分結果，沒有寫入正式封存。另一份公開 following 名單的故障注入測試從第 2 頁接續，到底取得 64／65 名。四個離線情境驗證接續去重、再次回空即停止、游標重複即停止及數量不足維持部分結果。
- 同一 #4 公開粉絲名單的短等待對照中，設定等待 10 秒的一輪在空回應約 13.4 秒後重送原游標，接續 3 頁並新增 59 名。另一輪在第 37 頁回空時已取得 717 名，設定零額外等待，約 3.6 秒後在新匿名工作階段送出原游標，接續 3 頁並新增 60 名，累計 777 名後按測試上限停止。3.6 秒是該輪觀察值，包含新工作階段啟動。
- 零額外等待覆蓋率實測納入 #4 與另外三份公開粉絲名單，每份最多換一次匿名工作階段。觸發零位元組空回應的三份名單均接續成功，送出原游標耗時 3.8 至 4.3 秒。以本輪頁面顯示的粉絲數為分母，#4 取得 1,037／1,175 名（88.26%，接續新增 499 名，轉接器回報另一種 HTTP 429 後停止），其他樣本分別取得 1,278／4,180 名（30.57%，接續新增 699 名）、1,560／88,100 名（1.77%，接續新增 800 名）及 460／139,400 名（0.33%，遇到 HTTP 200 但應用狀態未成功，未觸發接續）。沒有名單讀到末尾，亦無案例達到 100 頁上限。測試使用本機網路，未寫入正式封存。

## 2026-12-05｜Archive Viewer 貼文頁快速排序與多維度排序

- **後端多維度與確定性排序（`viewer/catalog_index.py`）**：`/api/posts` 的 `sort` 參數由原本 3 種擴充至 8 種雙向排序——發布時間（`published_desc`／`published_asc`）、檔案時間（`file_desc`／`file_asc`）、檔案大小（`size_desc`／`size_asc`）與媒體數量（`media_desc`／`media_asc`）；於索引建置期預計算 `total_size` 與 `media_count`，缺失時間與無媒體檔案在大小排序中統一排在最後，並補齊次要排序鍵與無 `None` 比較風險，確保分頁穩定。
- **前端主畫面快速排序與方向切換（`viewer/web/`）**：在 Instagram、X 與 TikTok 帳號封存頁的主工具列直接新增排序下拉選單與一鍵升降冪反轉按鈕，免開篩選抽屜即可即時切換，並與篩選抽屜、條件標籤及網址 `?sort=` 參數雙向同步；非法 `sort` 查詢值自動回退預設值。
- **測試與文件**：於 `test/python/test_viewer_index.py`、`test/python/test_viewer_integration.py`、`test/node/viewer-frontend-core.test.mjs` 與 `test/node/viewer-e2e-smoke.test.mjs` 補齊單元、HTTP 與桌機／手機雙視口瀏覽器 E2E 驗證，並同步更新 `docs/architecture/archive-viewer.md`。

## 2026-12-05｜TikTok 公開關係名單替代來源試測（Issue #4）

- TikAPI 使用官方 Sandbox 憑證及文件樣本測試 `followers`／`following`。兩個端點皆回 HTTP 200 與 30 筆示範資料，帶入 `nextCursor` 後回傳相同名單與游標。SocQ 訪客 Playground 的兩種名單各顯示 1 筆示範資料，原始 JSON 的任務 ID 帶有 `sample_` 前綴，無憑證 REST 檢查皆回 HTTP 403。兩個供應商的正式名單覆蓋率仍待驗證。
- Pew 於 2024 年 4 月對 664 位公開 following 名單的受訪者記錄約 94% 的整體蒐集覆蓋率。公開報告提供歷史方法與彙總數據，目前未找到可逐帳號核對成員的公開資料。
- `sangzun-han/Tiktok-Api` 的 followers／following 實作在匿名工作階段呼叫同一個 `/api/user/list/`。原始碼將零位元組本文歸入可重試的節流例外，這個分類未證明平台實際限流。
- 本機即時試跑 `sangzun-han/Tiktok-Api`（`d438d72`）。兩個公開樣本皆取得 followers 與 following，需翻頁的名單均驗證第二頁有新成員。一份公開 following 名單在 `hasMore=false` 時取得 64／65 名。另一條由 NAS 唯讀歷史紀錄挑選、近七天曾回空的公開 followers 名單，在每頁請求 20 筆、間隔至少 3.5 秒的單次掃描中取得 26 頁、518／1,175 名不重複成員（44.1%）；第 27 頁再次收到上游 HTTP 200 零位元組本文，轉接器回報 HTTP 429，掃描隨即停止。先前每頁請求 50 筆的單次試跑在首頁收到應用狀態碼 `100002`。測試使用本機網路，未改動 NAS 服務或正式資料。

## 2026-12-05｜TikTok 追蹤關係兩項單一變數對照實驗與結論更正（Issue #4）

- **更正前日過度斷言**：2026-12-04 將 `empty_response`（`HTTP 200 / 0 bytes`）歸因為「邊緣／風控層動態靜默限流」僅為排除法推論（`x-janus-mini-api-forward` 標頭為相關性而非因果證據），尚未取得直接因果證明；同步重開 Issue #4 並補充實測紀錄。
- **實驗一（攔截重複預載請求對照，固定首爾出口）**：對 5 條公開追蹤名單進行 ABAB 交叉對照，`block_preload=0`（10 樣本：0 成功、10 次 `200 / 0 bytes`）與 `block_preload=1`（攔截網頁自動發出的 `/api/post/item_list/` 與點擊前 `/api/user/list/`；10 樣本：0 成功、10 次 `200 / 0 bytes`）無差異，排除單純重複預載請求為原因。
- **實驗二（VPN 出口對照，固定 `block_preload=0` 與同一登入 Profile，不切換正式 VPN）**：以獨立臨時日本東京出口（`37.19.205.168`）對照現行首爾出口（`61.97.243.108`），兩出口之同場匿名 `post` 均為 4/4 成功，但登入態追蹤關係名單於東京出口為 0/10 成功（10 次 `200 / 0 bytes`）、首爾出口為 0/15 成功（15 次 `200 / 0 bytes`），排除單純首爾出口 IP 被封為原因，問題範圍縮小至登入工作階段／帳號層或 `/api/user/list/` 端點本身的風控與請求節奏。

## 2026-12-05｜Archive Viewer v2（Issue #11）

- 新增獨立的唯讀 Archive Viewer 服務，透過 Cloudflare Access 驗證頁面、API 與媒體，提供可篩選的封存索引與 Range 串流。
- 提供手機和桌機導覽、三平台封存頁、監控狀態、關係與變動檢視、CSV 匯出及具備 TTL 與 LRU 上限的頭像快取。
- Viewer 容器沿用原型的 Tunnel origin 連接埠 80，確保既有 Tunnel 路由可指向新版服務。
- Viewer 一次讀取 X 封存紀錄即可建立索引與貼文脈絡，並重用此次掃描已取得的媒體檔案資訊。封存路徑只索引需要 NFC 正規化的別名，避免大量缺檔時反覆掃描。
- TikTok 封存依原始列序排列已投影的紀錄，關係查詢使用 SQLite 記憶體暫存，避免唯讀容器的 SQLite 暫存檔錯誤。

## 2026-12-04｜修正 TikTok 關係掃描跨重啟排程

- 持久化每個方向的下次掃描時間、連續失敗次數與近期掃描嘗試。重啟後保留退避階梯、抖動與冷卻，並依目前設定檢查滾動 24 小時上限。上限為 `0` 時仍保留完成與私密冷卻。

## 2026-12-04｜修正 TikTok 追蹤關係持久化退避、每日掃描上限與隨機抖動（Issue #4）

- **實地對照觀察（Round A vs Round B）**：透過 `RelationshipTrace` 排除簽章缺失、CAPTCHA（零驗證訊號）、Cookie 過期、Telemetry POST 差異與單純瀏覽器複用劣化（複用第 6 次掃描仍完整跑完 39 頁，強制重開 `FRESH_BROWSER=1` 仍有 58.3% 空回應）；當時推測為平台邊緣／風控層靜默限流（空回應均帶 `x-janus-mini-api-forward` 且缺 `bd-tt-error-code`），但屬推論而非已證實根因（續見 2026-12-05 兩項對照實驗）。
- **持久化退避與每日掃描上限**：於 `tiktok/catalog_relationships.py` 新增 `restore_stream_state()` 與 `TRANSIENT_BACKOFF_STEPS`（`5m → 15m → 1h → 3h → 6h → 12h`），於容器重啟時從 `downloads/relationships/tiktok.sqlite3` 唯讀恢復連續空回應／逾時退避、已完成串流之 24 小時冷卻、7 天私密重查與過去 24 小時掃描次數；於 `tiktok/catalog_worker.py`、`docker/compose.tiktok.yml`、`.env.example` 與 `.env.tiktok.example` 接入 `TIKTOK_RELATIONSHIP_MAX_DAILY_SCANS`（預設 `4`）與 0–15% 隨機抖動，避免重啟或連續空回應時每小時高頻撞擊風控，並維持部分／空快照不產生錯誤移除事件之保證。

## 2026-12-04｜新增 TikTok 追蹤關係去識別化網路與 DOM 追蹤及全新瀏覽器 A/B 開關

- **新增去識別化關係掃描追蹤模組**：新增 `tiktok/catalog_relationship_trace.py`（`RelationshipTrace`），並接入 `catalog_browser.py`、`catalog_regular_browser.py`、`catalog_relationships.py` 與 `catalog_worker.py`，在不更動既有請求守衛放行／封鎖規則的前提下，於 `snapshot_diagnostics` 與 `TIKTOK_RELATIONSHIP_SNAPSHOT` 記錄 `freshBrowser`、`browserAgeS`、`scanIndex`、階段時間戳、`allowed`／`blocked` 請求摘要、`/api/user/list/` 標頭與參數鍵名（含 `verifySignal` 與 `requestfailed`）、關鍵 Cookie TTL 與 `msTokenChanged`，以及對話框 DOM 探針計數與文字類別；所有帳號、路徑 ID、query 值、Cookie 與回應本文皆經正規化與遮罩清理且強制上限 4,096 bytes。
- **新增全新瀏覽器診斷切換開關**：新增環境變數 `TIKTOK_RELATIONSHIP_TRACE`（預設 `1`）與 `TIKTOK_RELATIONSHIP_FRESH_BROWSER`（預設 `0`，設 `1` 時於每次關係掃描前關閉並重建 Chromium 以驗證工作階段複用與 `empty_response` 的關聯），同步更新 `docker/Dockerfile.tiktok-catalog`、`docker/compose.tiktok.yml`、`.env.example`、`.env.tiktok.example`、`docs/operations/tiktok-catalog.md` 與 `test/python/test_tiktok_relationship_trace.py`。

## 2026-12-04｜修正 IG 公開帳號詳情補查守衛誤判、階段錯誤分類與監控隔離

- **修正 `profile-enrich` 守衛誤判背景遙測 POST 導致每次必敗**：於 `src/instagram/fetch-catalog.mjs` 移除 `profile-enrich` 獨有的 `guard.blockedWrite` 失敗判定（與其他 `catalog` 查詢及 `fetch-story.mjs` 一致），解決載入 `/accounts/edit/` 時 Instagram 內嵌腳本固定發出 `POST /ajax/qm/` 雖已遭 `installCatalogGuard` 正常攔截卻被誤判為 `CATALOG_GUARD_INVARIANT_FAILED` 的問題；所有未白名單化的非 GET／HEAD 請求仍由 `installCatalogGuard` 嚴格 `abort` 並持續計入 `guard.blockedWrite`，`blockedReadReceipt` 與 `allowedQuery` 範圍不變量維持 fail-closed。
- **細分補查失敗階段與遮罩診斷資訊**：於 `src/instagram/ig-profile-enrichment.mjs` 新增 `classifyEnrichmentFailure()` 並逐段追蹤 `state_restore`、`archive_read`、`state_save`、`fetch`、`validate` 與 `archive_write`，取代原先吞掉例外的單一 `IG_PROFILE_ENRICH_STATE_OR_ARCHIVE_ERROR`，僅保留白名單安全錯誤碼、系統錯誤碼、內建錯誤型別及純數字計數，不輸出帳號、ID、URL、路徑或原始 payload。
- **隔離背景補查事件以免誤觸主監控 unhealthy 與全域廣播**：於 `src/shared/error-monitor.mjs` 將 `IG_PROFILE_ENRICHMENT_FAILED` 納入 `eventIssue()` 略過清單（比照 `IG_RELATIONSHIP_FETCH_FAILED`／`IG_RELATIONSHIP_ARCHIVE_FAILED`），並擴充 `clearRelationshipAlerts()` 於重啟時靜默清除殘留的 `event:IG_PROFILE_ENRICHMENT_FAILED`，避免次要背景補查失敗將 `ig-watch` 主容器卡成 `unhealthy` 或因無帳號欄位觸發全域警報廣播；同步更新 `test/node/ig-relationships.test.mjs`、`test/node/error-monitor.test.mjs` 與 `docs/operations/instagram.md`。

## 2026-12-04｜補齊 X 關係成員 `relationship_counts` 與 `tweet_counts` 解析

- **補齊 X 2026 GraphQL 關係成員計數欄位**：於 `x_worker/x_relationships.py` 的 `profile_fields()` 新增解析 `relationship_counts.followers`、`relationship_counts.following` 與 `tweet_counts.tweets`（優先於舊版 `legacy`／`public_metrics`），解決現行 X `Followers`/`Following` GraphQL 移除 `legacy` 物件後導致成員 `followers`、`following`、`posts` 無法寫入 `member_profiles` 的問題；同步新增 `test/python/test_x_relationships.py` 單元測試。

## 2026-12-04｜補齊 FxTwitter 時間軸 `author.statuses` 官方貼文計數解析

- **修正 X 官方貼文計數缺漏**：於 `src/x/x-model.mjs` 的 `fxOfficialCounts()` 補上 FxTwitter `/2/profile/{name}/statuses` 實際回傳欄位 `author.statuses`（與既有 `author.tweets`／`author.statuses_count` 並存），確保日常 X 輪詢即會同步更新 `officialCounts.posts` 並顯示於 Telegram 狀態面板；同步擴充 `test/node/x-watch.test.mjs`。

## 2026-12-04｜修復 TikTok 關係對話框空本文、多頁捲動與私密清單識別

- **定位並解決 HTTP 200 空本文根因**：於 `tiktok/catalog_browser.py`、`tiktok/catalog_regular_browser.py` 與 `tiktok/catalog_worker.py` 在關係掃描期間（`allow_relationship_assets=True`）強制乾淨重載目標頁，僅放行 `image`、`font` 與頁面初始化所需的白名單唯讀 GET 預載（`/api/post/item_list/` 及預熱期 `/api/user/list/`，以利前端刷新 `X-Ms-Token`，進入對話框掃描後仍嚴格隔離方向與 `secUid`，全程封鎖 `media`、所有非 GET 與非白名單 `/api/*`），掃描結束立即重置並 `park()`。
- **修復多頁捲動、重複游標、跨掃描冷卻與重載卡死**：升級 `scroll_relationship_dialog()` 鎖定最內層可捲動清單容器、支援上推回彈＋最後一筆成員 `scrollIntoView`、派發 `scroll` 事件、1.2 秒溫和捲動節流與真實滑鼠滾輪穩定觸發後續分頁；於 `tiktok/catalog_browser.py` 在點開名單前自動以 `Escape` 關閉非驗證／非登入的無害預置浮層（避免誤報 `dialog_busy`）、將點擊與單頁等候放寬至 20 秒（含未就緒 DOM 重捲與 6s/13s 兩次補捲）、掃描時間預算提升至 420 秒（`tiktok/catalog_query.py` 關係查詢上限 510 秒）；於 `tiktok/catalog_worker.py` 在進入關係掃描前一律先 `park()` 換開乾淨分頁避免同／跨頁重載卡死 `Page.goto` 120 秒；於 `tiktok/catalog_relationships.py` 新增 `seen_requested_cursors` 冪等略過重複游標、容忍 `maxCursor: null`、將官方刪除佔位項（`id="0", uniqueId=""`）記為 `unavailableRows`、為 TikTok 完整翻完清單（`end_of_list` 且零錯誤）套用 `near_complete_ratio=0.95` 以啟用異動追蹤，並新增跨方向全域冷卻（`TIKTOK_RELATIONSHIPS_COOLDOWN_SECONDS=180`）防止背靠背掃描觸發 TikTok 軟限流。
- **修復嵌套彈窗與官方私密碼辨識**：於 `catalog_relationships.py` 直接將 TikTok 隱私限制碼 `statusCode=10222` 判為 `privacy_restricted`，並修正 `dialog_reason()` 支援 TikTok 嵌套雙 `[role="dialog"]`（`count > 0`），放寬 `platform_cap` 上限容差。
- **測試與文件**：於 `test/python/test_tiktok_relationships.py` 補齊 `10222` 私密碼、重複游標、`maxCursor=None`、`allow_relationship_assets`、嵌套彈窗、`SessionProvider` 前置 `park()`、全域冷卻與 `near_complete` 覆蓋率測試，同步更新 `docs/operations/tiktok-catalog.md`。

## 2026-12-04｜TikTok 關係掃描等待個人頁初始化

- 關係掃描在點開名單前額外等待 7 秒。NAS 同一登入及 VPN 的對照中，追蹤者從空本文變為 30 筆回應，網頁可見 29 位成員。

## 2026-12-04｜TikTok 關係空回應隔離與退避

- 關係名單請求只在對應帳號與方向的對話框掃描期間放行。空本文、逾時另排延後重試，快照診斷保存 HTTP 狀態及本文位元組數。

## 2026-12-04｜TikTok 關係名單保留可識別成員

- TikTok 名單同頁含可辨識和格式異常的成員時，保留可辨識資料並將快照標為部分。診斷另記錄略過筆數與平台數字狀態碼，方便區分登入後的格式或回應問題。

## 2026-12-04｜修正 TikTok 直播錄影上傳 Telegram 影片比例壓扁與多段縮圖命名問題

- **拉長探測與縮圖超時並改為超時重試**：於 `src/shared/video-attributes.mjs` 將 `ffprobe`／`ffmpeg` 預設超時由 10s／15s 提升至 30s／60s（解決大檔冷快取與磁碟高負載時逾時並靜默回傳 `null`、導致裸送無寬高影片被 Telegram 壓扁的問題），縮圖改為優先擷取 `-ss 1`（長度不足或無效時自動回退第 0 幀）並回報安全錯誤碼與耗時。
- **對齊 TikTok `sendVideo` 參數與修正多段縮圖命名**：於 `src/tiktok/tiktok-delivery.mjs` 移除多餘的 `cover` 欄位、統一以 `attach://thumb{index}` 附加等比例 JPEG 縮圖（同步修正多段 LIVE 錄影產生 `thumbnail1` 被 `telegram-delivery-broker.mjs` 拒收的缺陷）；當 `ffprobe` 或縮圖擷取發生超時時改為排程重試（最多 3 次）而非裸送無寬高影片。
- **補齊 Telegram 影片接受維度日誌**：擴充 `src/x/x-delivery.mjs` 的 `send()` 回呼並在 `src/tiktok/tiktok-delivery.mjs` 記錄 `TIKTOK_VIDEO_PROBE_FAILED`、`TIKTOK_VIDEO_PREVIEW_FAILED` 與 `TIKTOK_VIDEO_SENT`（記錄送出與 Telegram 回應實際接受的 `width`/`height`/`duration` 與縮圖尺寸，不含敏感資料）。
- **測試與文件**：更新 `test/node/tiktok.test.mjs`、`test/node/video-attributes.test.mjs` 與 `docs/architecture/telegram-message-formats.md`。

## 2026-12-04｜三平台官方計數與關係快照

- Instagram、X 與 TikTok 保存既有平台查詢回傳的官方計數，Telegram 顯示同口徑封存數。回補完成仍由可及資料的處理結果判定。
- 共用關係 SQLite 原地升級，支援成員詳情、分級完整度、退追防抖、冪等快照收據及唯讀 CSV 匯出。
- TikTok 透過登入瀏覽器的名單對話框收集分頁並區分私密方向。X 修正終止判定及限流續跑。Instagram 擴充補掃及公開成員詳情補查，加入持久化冷卻。

## 2026-12-03｜Instagram 與 X 封存增強（Reels、頭像版本追蹤、內嵌過濾、ALT 補抓與端點冷卻保留）

- **Instagram 獨立 Reels 分頁自動掃描**：
  - 於 `src/instagram/catalog-api.mjs`、`src/instagram/fetch-catalog.mjs`、`src/instagram/catalog-watch.mjs` 與 `src/instagram/watch-media.mjs` 新增獨立 Reels 分頁自動掃描，嚴格分離首頁（`PolarisProfileReelsTabContentQuery`）與分頁（`PolarisProfileReelsTabContentQuery_connection`）查詢參數，加入嚴格 schema 驗證、cursor／media 去重、`REELS_MAX_PAGES=120` 頁數上限、與主格 `posts.records` 共用 ID 去重及摘要頁單篇 `reelMedia` 補查；新獨立 Reel 以 `[Instagram Reel]` 與 `/reel/{code}/` 通知並納入 ZIP 匯出。
  - 為過去已完成歷史貼文／精選封存的既有帳號補上一次性自動歷史 Reels 全量回補（不受訂閱時間 `cutoff` 截斷、靜默封存不洗版）。
  - 修正 Instagram「歷史內容已完全封存」判定（`src/telegram/platform-status.mjs`、`src/telegram/telegram-menu.mjs`、`src/telegram/telegram-control.mjs`）：改以各串流真實無截斷全量完成（`posts`、`reels`、`highlights` 的 `historyCompleted === true`、`avatar.baseline === true`、零待下載、零失敗、文案與頭像歷史全落地且 `catalog.historyAt >= sub.historyAt`）為準，並以版本化 scope（`ig:v2`）與即時重驗取代不可逆快取，避免未回補或新增封存類型時誤隱藏「一鍵歷史回補」按鈕。
  - 強化 `src/instagram/network-guard.mjs` 唯讀允許清單（`READONLY_GRAPHQL_OPERATIONS`、`validateReadOnlyCatalogSpec` 與 `/api/graphql` 精確變數比對），所有 catalog 請求一律通過唯讀防護檢查。
- **Instagram 頭像版本追蹤與去重**：
  - 透過唯讀 `PolarisProfilePageContentQuery` 定期封存高畫質頭像至 `downloads/instagram/<account>/avatar/`，驗證 `.cdninstagram.com`／`.fbcdn.net` 主機白名單；優先以 `profile_pic_id` 識別版本，缺漏時改以 `uid` 與剝離輪換簽章參數後的 CDN 路徑雜湊值（SHA-256）去重，並原子寫入 `avatar/history.json`（含變更與回退紀錄）及納入 ZIP 匯出。
- **X／Twitter 過濾內嵌貼文避免污染分頁**：
  - 於 `x_worker/x_archive.py` 新增 `extract_primary_tweet_ids`、`primary_tweets_from_response`、`retain_photo_alt` 與 `PrimaryTweetAPI`，僅保留 `TimelineTweet` 主貼文 ID 計入搜尋與時間軸分頁邊界（缺主貼文結構時 fail-closed 拋出 `X_UNSUPPORTED_TIMELINE_SCHEMA`），避免內嵌 quote／parent 貼文污染結果與 `limit`。
- **X／Twitter 舊封存純補抓圖片 ALT（防倒退）**：
  - 新增 `x_worker/x_alt_backfill.py` 與 `x_history_worker.py alt-backfill` 子命令，僅補查貼文 metadata 不重新下載圖片，寫回前核對貼文 ID、作者、URL 配置、本機圖片大小／檔頭簽章／SHA-256 及並發修改檢查；API 重查省略 ALT 時絕不覆蓋先前已保存的有效 ALT，並同步讓 `export_service/snapshot.py` 讀取寫回後的 `altText`／`altBackfill`。
- **X／Twitter 重匯 Cookie／重啟保留端點冷卻**：
  - 新增 `x_worker/x_account_pool.py` 與 `x_history_worker.py import-cookie` 子命令（支援 Netscape／JSON／Cookie header），更新憑證並重新啟用帳號時明確保留 `accounts.db` 既有的各端點 rate-limit `locks`，並以 `(cookies, mtime_ns)` SHA-256 marker 防止子程序重啟誤重啟已失效帳號。
- **測試與文件**：新增 `test/node/ig-reels-avatar.test.mjs`、`test/python/test_x_enhancements.py` 與 `test/runtime/runtime_export.py` 匯出案例（並修正 `test_x_enhancements.py`／`test_x_history.py` 無安裝 `twscrape` 時 stub 缺 `__spec__` 導致 CI `find_spec` 報錯）；更新 `docker/compose.watch.yml`、`.env.example`、`docs/operations/instagram.md`、`docs/operations/x.md`、`docs/architecture/telegram-message-formats.md` 與 `todo.md`。

## 2026-12-03｜全面審查與改進專案文件、補齊全景架構與各頁解說圖表

- **語言統一與私人資訊佔位化**：全面將 `docs/` 與 `README.md` 統一為繁體中文為主（保留技術專有名詞與指令），改寫原為英文主體的 `docs/operations/instagram.md`，並將文件中殘留的私人網域、NAS 使用者帳號與本機絕對路徑替換為標準佔位符。
- **補齊端到端運作原理全景圖與各文件專屬圖表**：
  - 於 [README.md](README.md) 與 [docs/architecture/overview.md](docs/architecture/overview.md) 新增全專案運作原理與資料／隔離邊界全景 Mermaid 圖。
  - 為全部 12 份 `docs/` 文件各自補上對應主題的流程圖、架構圖、狀態機或時序圖（涵蓋訊息切分與媒體比例降級、追蹤關係補查時序、Telegram IPC 與傳送狀態機、IG checkpoint 流程、X 雙引擎與缺口補抓、TikTok VPN 與 hard link 結構、Catalog 雙 Context 隔離與排障決策樹、ZIP 匯出生命週期、NAS 開機恢復與快速疊層 SOP、I/O 背壓狀態機與 Chromium tmpfs 分層）。
- **結構重整與內容補缺**：
  - 獨立抽出跨平台 [Telegram 控制面與 Local Bot API 指南](docs/operations/telegram.md)，解除原先散落於 Instagram 與 TikTok 文件的重複與混雜。
  - 重整 [docs/operations/tiktok.md](docs/operations/tiktok.md)：移除一次性歷史部署流水帳與矛盾的 `--no-deps tiktok-catalog` 指令，補上 `scripts/rotate_recording.py` 橫躺錄影修復工具、TikTok 追蹤關係封存與完整環境變數表。
  - 於 [docs/operations/nas.md](docs/operations/nas.md) 補上快速疊層部署 SOP、Docker named volumes 與 SQLite 線上備份指令及 DSM `PATH` 注意事項；於 [docs/performance/nas-tuning.md](docs/performance/nas-tuning.md) 補上 `ARCHIVE_PRESSURE_ENABLED` 具體門檻與 Fail-closed 規則。
  - 於各平台文件補齊三平台追蹤關係封存、X 圖片 ALT、IG `checkpoint_required` 處理及排障速查表。
- **強化並納入 Git 追蹤開發指引（`AGENTS.md`、`CLAUDE.md`、`.gitignore`）**：從 `.gitignore` 移除 `AGENTS.md` 使其正式由 Git 追蹤，並整合跨容器單一寫入者契約、改動範圍對應驗證／NAS 部署矩陣、核心架構不變量、歷史實證＋架構預判高危踩坑清單、`CHANGELOG.md` 僅保留近一個月與月度歸檔規則、安全診斷日誌及任務完成定義（DoD）；精簡 `CLAUDE.md` 直接指向 `AGENTS.md` 避免雙份規則漂移，並同步更新 NAS 的 `AGENTS.md`。
- **修正過時路徑、失效指令與數值錯誤**：
  - 全面更新 `overview.md` 與 `telegram-message-formats.md` 中未隨目錄重構更新的 `src/*/*.mjs`、`x_worker/`、`shared/`、`scripts/`、`docker/` 與 `test/*/` 路徑，修正 CI 圖表並標明 `demo/` 位於 `wip/archive-viewer-v1` 分支。
  - 修正 `x.md`、`tiktok.md` 中因 `test/` 分層而靜默執行 0 測試的 `unittest` 指令與 `ruff` 路徑，修正 `x.md` 過時的 50 MB 限制、`tiktok-catalog.md` 的 `ig-telegram` 筆誤，以及 `nas-tuning.md` 中 `ig-watch` `Default/Cache` 實際為 64 MiB 的數值。

## 2026-12-03｜專案目錄分層重構與歷史變更歸檔

- **根目錄歸類（`x_worker/`、`shared/`、`docker/`、`scripts/`）**：
  - 將 X Python 模組（`x_archive.py`、`extract_x_archive.py`、`x_history_worker.py`、`x_relationships.py`）與 `requirements-x.txt` 移至 `x_worker/`。
  - 將跨平台追蹤關係 SQLite 模組移至 `shared/relationship_archive.py`，將 `start-login.sh` 移至 `scripts/start-login.sh`。
  - 保留根目錄 `docker-compose.yml`，將全部 8 份 `Dockerfile*` 與 5 份疊加 `compose.*.yml` 移至 `docker/`，更新 `igctl` 加上 `--project-directory .` 載入。
- **`src/` 與 `test/` 分層**：
  - 將 `src/` 下 68 支 `.mjs` 依領域分為 `src/{instagram,telegram,x,tiktok,shared}/`，同步重寫模組相對 import、容器 `/app/src/...` 入口路徑與 Compose／Dockerfile 指令。
  - 將 `test/` 分為 `test/node/`、`test/python/`、`test/runtime/`，更新 `package.json`（新增 `test:python`）與 `.github/workflows/ci.yml` 納入全量不需憑證的 Python 單元測試與匯出測試。
- **精簡 `CHANGELOG.md`**：將 2026-11 月及更早的歷史變更紀錄歸檔至 [docs/changelog-archive-2026-11.md](docs/changelog-archive-2026-11.md)。

## 2026-12-03｜清理過時分支、設定檔與本機快取

- 更新 `CLAUDE.md` 的文件路徑指向重整後的 `docs/operations/tiktok-catalog.md` 與 `docs/operations/nas.md`。
- 整理 `.gitignore` 與 `.dockerignore`：補入 `.mypy_cache/`、`.ruff_cache/`、整理 `.env.*.example` 例外與結尾換行，並移除與實際 Git 追蹤狀態衝突的 `todo.md` 忽略條目。
- 將 `package.json` 與 `package-lock.json` 套件名稱對齊為 `social-media-stalker` 並更新三平台說明。
- 刪除已合併的 `format-fix/quote-telegram-format` 分支，並整合與 `origin/main`（`2069124`）的歷史分歧。

## 2026-12-03｜整理與分類 `docs/` 文件並移除過時檔案

- 依用途重整 `docs/` 目錄為 `docs/architecture/`、`docs/operations/`、`docs/performance/`，並新增 [文件總覽](docs/README.md)。
- 合併精簡重疊文件：
  - 將原 NAS 效能基準、I/O 調校與媒體下載前後比較整併為 [NAS 效能與 I/O 調校指南](docs/performance/nas-tuning.md)。
  - 將原 TikTok catalog 可靠性紀錄、匿名查詢與公開貼文監控研究整併為 [TikTok Catalog 可靠性與排障指南](docs/operations/tiktok-catalog.md)。
  - 將封存檢視器說明與 2026-12-02 審查建議整併為 [封存、追蹤關係與網頁檢視器](docs/architecture/archive-viewer.md)。
- 搬移並更新連結：`docs/architecture/overview.md`、`docs/operations/{nas,instagram,x,tiktok,archive-export}.md`；同步更新 `README.md` 與 `todo.md`。
- 刪除已過時或已完成的一次性計畫與歷史快照：`docs/superpowers/`（2026-11-15 NAS 效能開發計畫與規格）、`docs/tiktok-content-research.md`、`docs/nas-container-errors-research-20261117.md`、`docs/tiktok-stability-research-20261117.md`、`docs/tiktok-stability-incidents-20261117.csv` 及 `docs/tiktok-anonymous-observation-20261120.md`。

## 2026-12-03｜清理未使用程式碼與遺留模組精簡

- 移除已確認零引用的安全死碼與未使用 import：`src/manual-delivery.mjs`（`CLOUD_FILE_LIMIT`）、`src/telegram-delivery.mjs`（未使用的 `kinds` import）、`src/watch-supervisor.mjs`（未使用的 `atomic` import）及 `tiktok/catalog_query.py`（未使用的 `BrowserWorker.poll_results`）。
- 精簡正式環境已不再呼叫的遺留程式碼：
  - `src/watch-story.mjs` 移除舊版單目標純文字 Story watcher（`ingest`、`drain`、`main` 及相依 import），僅保留 `watch-media.mjs` 使用的 `save` 與 `fetchStories`，並移除過時的 `test/target-startup.test.mjs`。
  - `src/x-status.mjs` 移除正式環境未使用的 `formatXHistory`、`compactXHistory` 與 6 個專屬 helper，僅保留 `simpleXHistory`，並將 `test/x-status.test.mjs` 的安全與邊界測試對應至 `simpleXHistory`。
  - `tiktok/catalog_pressure.py` 移除未使用的 Python 端 `PressureController`（背壓計算統一由 Node 端輸出），並將 `test/test_catalog_pressure.py` 改為直接驗證 `archive_limits` 的快取與 fail-closed 行為。
  - `src/x-delivery.mjs` 移除 `xTextChunks` 薄包裝並直接呼叫 `src/telegram-text.mjs` 的 `textChunks`，同步更新 `test/x-delivery.test.mjs`。

## 2026-12-03｜統一三平台 Telegram 內容通知格式與媒體比例修正

- 統一 Instagram、X/twitter、TikTok 自動監控與手動連結下載的內容通知格式，所有類型標籤與 ID 統一固定拆為兩行（例如 `[Instagram Highlight]\n{id}`、`[X/twitter Repost]\n{id}`、`[X/twitter Quote]\n{id}`、`[TikTok Story]\n{id}`、`[TikTok Like]\n{id}`、`[TikTok Live]\n{room}`、`[TikTok Profile]`），保留 `[X/twitter ...]` 命名，避免直式媒體窄氣泡自動折行不一致。
- 修正 Instagram Highlight 改用標準 JST 時間格式、標題與精選連結；調整 X/twitter Repost 與 TikTok Repost／Like 改用「截取時間」緊接「原文時間」置於原作者與內文上方，並補齊 X 手動下載引用貼文的原文資訊。
- 新增共用文案切分模組 `src/telegram-text.mjs`，讓 Instagram 自動監控、Instagram 手動下載、TikTok 內容與 X 一致採用 1024 字元標題上限，超長文案與末尾連結自動補發為後續文字訊息。
- 修正 TikTok 內容影片（含 9:16、16:9 等比例）未帶 `width`、`height`、`duration`、`thumbnail`、`cover` 導致 Telegram 顯示變形的問題，並補上 Instagram 影片寬高透傳及 PNG／JPEG（含 EXIF 方向）／WebP 圖片顯示比例檢查。
- 補齊 Instagram 自動監控 Story 連結（`https://www.instagram.com/stories/{user}/{pk}/`），將三平台內容通知欄位標籤全面英文化（`Captured:`、`Original:`、`Author:`、`Highlight:`、`Username:`、`Bio:`、`Published: Unknown`、`Captured: Unknown`），並區分 TikTok LIVE 開播通知 `[TikTok Live Recording]` 與錄影完成 `[TikTok Live]` 且附上直播連結。
- 新增 [全平台 Telegram 內容通知格式總覽](docs/architecture/telegram-message-formats.md)（中英雙語），彙整三平台自動與手動下載訊息格式、長文補發與媒體比例規範。

## 2026-12-02｜專案架構與細節圖表文件

- 新增 [專案架構與完整細節圖表](docs/architecture/overview.md)（原 `docs/architecture-diagrams.md`），以五張 Mermaid 架構圖彙整 Compose 疊加、容器網路與儲存拓撲、Telegram IPC 隔離配送與看門狗、Instagram／X／TikTok 內部模組管線，以及匯出服務、唯讀檢視器、維運腳本與測試／CI 結構。

## 2026-12-02｜封存、追蹤關係與檢視器審查

- 補充貼文動態牆設計、三平台官方嵌入的適用條件，以及原文失效時切回封存的互動方式。
- 記錄空白文案中止索引、帶錯名單被標為完整、帳號補查讀取範圍過大等改善與驗收方式（已整併至 [封存、追蹤關係與網頁檢視器](docs/architecture/archive-viewer.md)）。

## 2026-12-02｜X 貼文檢視篩選

- 檢視器排除 Synology 自動產生的縮圖與索引目錄，避免出現重複卡片與縮圖產生時間。
- X 封存支援 JST 起訖日期、原創貼文、轉發、回覆及引用篩選，可與帳號及搜尋一起使用。

## 2026-12-01｜NAS TikTok Catalog 部署

- 以既有映像重建並部署 `tiktok-catalog`（`ed1771567aa0`）。容器內 `worker.py` 與 `relationship_archive.py` 的 SHA-256 均與 NAS 工作目錄一致，健康檢查通過。Compose 同時重建了相依的 `stalker-telegram` 容器，健康檢查通過並確認仍包含 X 轉發截取時間修正。

## 2026-12-01｜NAS 容器版本盤點

- 比對執行中容器與 NAS 工作目錄的程式雜湊。`tiktok-catalog` 仍內含舊版 `worker.py` 和 `relationship_archive.py`。`ig-watch`、`ig-watchdog`、`x-watch` 裡的共用 `x-delivery.mjs` 與本機不同，送出 X 通知的 `stalker-telegram` 已載入修正。
- NAS 另有獨立 `tiktok-vpn` 專案的舊錄影服務持續運作。盤點期間也觀察到一個檢視器臨時容器標記為 unhealthy，正式檢視器為 healthy。盤點未重啟服務。

## 2026-12-01｜檢視器實際封存

- 追蹤關係封存保留名單回應已提供的帳號卡片欄位，每個成員只保存一份。檢視器整批讀取封存欄位與既有 X CSV，把即時查詢留給缺少的資料。
- 檢視器透過本機 Unix socket 使用既有 Instagram 與 X 登入工作階段查詢個人資料，查詢結果只留在記憶體。
- 追蹤關係卡片按需載入既有 X 匯出資料及可選的官方個人資料 API，並提供依數量與日期排序。新查詢結果只保留在記憶體。
- 追蹤關係頁改用 NAS 封存目錄中的 Instagram 與 X 資料庫，並標示未完成的快照。
- 首頁為純影片封存顯示影片預覽，Instagram 封面保留原始比例。
- 移除正式前端的示範資料備援並更新腳本網址，避免載入舊版時顯示虛構資料。
- 透過唯讀來源顯示 NAS 的 Instagram、X、TikTok 封存媒體，並匯入既有 X 追蹤關係 CSV。正式網址使用 Cloudflare Access。

## 2026-12-01｜X 轉發通知時間

- NAS 的轉發通知仍使用「發佈時間未知」。改用監控首次偵測該轉發的事件時間，顯示「截取時間」及 JST。原文時間可用時另行顯示。

## 2026-12-01｜封存檢視器示範

- 新增 NAS 專用 Compose 設定，透過 Nginx 提供唯讀示範頁及媒體。
- 新增 X 追蹤關係示範，可依帳號檢視追蹤者、追蹤中與互相追蹤，並搜尋及排序。
- 示範頁支援即時搜尋標題、文案與帳號，可搭配平台和帳號篩選。
- 新增本機唯讀網頁示範，使用虛構帳號呈現跨平台動態、平台與帳號篩選、貼文相簿及直播影片播放。

---

更早期的歷史變更紀錄已歸檔至 [歷史變更紀錄（2026-11 及以前）](docs/changelog-archive-2026-11.md)。
