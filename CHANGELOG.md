# Changelog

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

## 2026-11-30｜文件帳號遮蔽

- 遮蔽文件與變更紀錄中的監控帳號名稱。
- 在 `CLAUDE.md` 與 `AGENTS.md` 明訂所有專案檔案須使用遮蔽或虛構的社群帳號名稱。
- 本機合併保留 X 引用原文資訊，轉發通知維持爬取時間與原文時間。

## 2026-11-29｜NAS 整合版 TikTok LIVE 錄影 Cookie

- 在同一 VPN 出口比對 `mxxxxxxx3` 的直播請求，整合版原 Cookie 的直播串流 API 回傳 `4003110`，已驗證可用的 Cookie 回傳狀態 0 及串流資料。新增 `TIKTOK_LIVE_WATCH_COOKIE_PATH` 設定，NAS 只為 `tiktok-watch` 選用獨立 Cookie 檔。
- NAS 驗證：Compose 設定通過，僅重建整合版 worker。容器為 healthy，mxxxxxxx3 顯示錄影中，原始錄影檔六秒內由 2,627,885 增至 3,680,183 位元組。舊錄影容器啟動時間未變。

## 2026-11-29｜NAS 整合版 TikTok LIVE 錄影失敗診斷

- 舊 `tiktok-recorder` 於 20:32 HKT 為 `mxxxxxxx3` 啟動 FLV 錄影。同期整合版 `tiktok-watch` 在直播串流 API 的 `4003110` 限制後呼叫瀏覽器備援。解析器連續六次未收到 `room/enter`，也未取得串流網址，未建立該場錄影。兩套服務使用不同 Surfshark 出口，尚未確認出口是否造成差異。查核期間未重啟服務。

## 2026-11-29｜NAS TikTok 錄影服務出口確認

- 已停止 `tiktok-recorder-record-only`。舊版 `tiktok-recorder` 與整合版 `tiktok-watch` 使用各自的 Gluetun 容器，供應商皆為 Surfshark。從兩個錄影容器實測，當下的公網 IPv4 出口不同。

## 2026-11-29｜恢復舊版 NAS TikTok 錄影及 Telegram API

- 依使用者指示啟動舊 `tiktok-recorder` 與 `telegram-bot-api`。兩個容器均在運作，從錄影容器呼叫 Telegram `getMe` 回傳 HTTP 200、`ok=true`。未實測影片上傳。
- NAS 網路查核：兩個舊錄影容器共用舊版 `tiktok-browser-resolver` 的 VPN 網路；整合版 `tiktok-watch` 與自己的解析器共用另一個 VPN 網路。

## 2026-11-29｜NAS TikTok 錄影容器確認

- `tiktok-recorder-record-only` 正在執行，與已停止的 `tiktok-recorder` 共用錄影輸出目錄。舊容器啟用了 `-telegram`，但它指向的 `127.0.0.1:8081` 無法連線，對應的舊 Telegram API 容器已停止。現行整合版 `tiktok-watch` 與 `stalker-telegram` 均為 healthy。

## 2026-11-29｜NAS TikTok LIVE 瀏覽器解析驗證

- NAS 上的 `tiktok-watch` 和 `tiktok-vpn` 均為 healthy，監控容器可取得解析器 `/health` 的成功回應。對兩個當下處於「監看中」的帳號呼叫 `/resolve`，分別於 78.3 秒及 45.9 秒後收到 HTTP 502。兩次都未觀察到 `room/enter`，也沒有取得串流。兩個帳號當時的開播狀態未獨立確認，仍需用已確認開播的帳號驗證。

## 2026-11-28｜X 引用貼文通知格式審查

- 審查 `c3fefda` 時發現，引用原文區塊重複使用外層貼文的 ID、時間、內文及連結，外層連結也未出現在分隔線前。現有 31 項 X 投遞測試皆通過，但引用格式案例把重複的資料列為預期結果。此分支未合併、未部署。
- 修正引用通知，分別顯示引用貼文與原文的資料及連結。舊佇列仍可顯示已保存的原文作者與內文。

## 2026-11-28｜Instagram 與 X 名單續抓及差額證據

- 11 月 30 日 23:32 JST 從 NAS 快照重建完整對照：nxxxxxxxxx_ 的 `count=200` 於 11 月 29 日 18:52 JST 在第 1,193 頁結束，封存 24,703／30,257，少於前一輪 `count=50` 的 24,750／30,255（同為 1,193 頁）。相較前兩輪，`200` 輪新增觀察到 1,758 個 ID，三輪合併 27,868 個，約為該輪總數的 92.1%。最新標準輪為 23,100／30,260。自動比對報告留空，本次直接從 SQLite 核對。
- 11 月 29 日大型 IG 追蹤者對照：修正空頁仍帶新游標且 `has_more=true` 時提前停止，並讓指定的測試 `count` 隨單輪進度保存及寫入診斷。NAS 對 nxxxxxxxxx_ 完成三輪各 12 頁的抽樣，`count=50`、`50`、`200` 分別取得 266、259、264 個唯一 ID，三輪每頁最多都只有 25 筆。「200」輪在前兩輪以外新觀察到 9 個 ID，需走完整輪才能判斷最終覆蓋率。
- 11 月 29 日 14:43 HKT 比對 NAS 大型 IG 追蹤者快照：nxxxxxxxxx_ 本輪第 1,193 頁結束，封存 24,750／30,255，較上輪新增觀察到 15,474 個 ID，兩輪合併 26,110 個。sxxxxxxxx_ 本輪第 610 頁結束，封存 12,583／27,696，較上輪新增觀察到 1,459 個 ID，兩輪合併 24,017 個。兩輪都收到 `has_more=false` 且沒有續頁游標，最後一頁分別有 25 筆及 0 筆。合併數僅供測試評估。
- 11 月 29 日 HKT 查核：IG mxxxxxxxxx6 上輪於 11 月 28 日 22:12 封存 37,490／69,298。最後回應含 0 個帳號、沒有續頁游標，且 `has_more=false`，符合「原始回應確認無帳號項目」的驗收條件。依使用者指示，將其餘兩份超標追蹤者名單 nxxxxxxxxx_、sxxxxxxxx_ 的本輪重抓移到當下，沿用單一瀏覽器排程。

- 確認先前貼文輪詢的 HTTP 404 來自 X 的 FxTwitter，現已恢復。IG 從網頁名單端點收到 325 筆、46 筆重複，`@1xxxxo` 只取得 279 個不同帳號。X 的 _xxxxxx1、txxxxxp 追蹤者名單曾收到結尾指令，去重前後都是 190、2,793，API 總數是 192、2,805。後續診斷發現結尾指令可出現在仍有續頁游標的回應。
- IG 追蹤者及追蹤中掃描保存游標和名單進度，暫時錯誤會退避續抓。個人資料總數於首尾重新查詢，中間頁重用上一次精確值，減少長名單請求。
- IG、X 新快照附頁數、原始筆數、重複及終止原因。未通過完整核對的快照繼續標為部分，避免產生錯誤移除事件。
- 正式 NAS 重現 FxTwitter 對 txxxxxp 的 100 筆貼文請求回 404，20 筆請求回 200；已加入 20 筆備援並維持舊貼文錨點的缺口檢查。
- IG 名單每次啟動瀏覽器最多處理三頁，頁間保留間隔。網路防護只放行同一帳號同一方向的下一頁。若後續頁失敗，前面成功的游標及成員會先保存。

- NAS 驗證：IG 追蹤者三頁試跑為 75 筆原始項目、69 個不同帳號，仍有下一頁；正式 txxxxxp、mxxxxxxxxx6 的追蹤中分別完整寫入 135／135、164／164。X 四份追蹤中快照均有平台明確結尾且符合總數。

- X 個別方向已有當日結尾紀錄時，另一方向限流續抓不再重抓該方向，減少重複快照與帳號池請求。NAS 已觀察到正式貼文輪詢的 20 筆備援成功。

- IG 小型追蹤者名單差超過 10 筆且首尾總數一致時，最多比較三輪，保存各輪統計和合併觀察結果，避免將多輪名單當成完整變更基準。NAS 唯讀抽樣在三次掃描後找到 320 個不同帳號。
- X 直接保留原始回應中的終止指令，包含函式庫可能濾掉的無成員結尾頁，避免把已結束的續抓誤判為未確認游標。

- 14:35 HKT 查到 X 長名單的舊快照：nxxxxxxxxi 走到 28,539／28,639，該段 API 總數只變動 2；mxxxxxxxxxxxxxi 走到 32,035／32,146，該段 API 總數只變動 5。總數變化不足以單獨解釋差額。新版正在依 Followers 佇列限流續抓，等原始終止頁證據。

- 15:14 HKT 正式快照：IG 1xxxxo 三輪合併 321／327，差 6；txxxxxp 前兩輪 844／880，第三輪仍在跑。X 的 nxxxxxxxxi 新一輪續抓至 16,665／28,640，與舊高覆蓋快照重疊 16,663 個 ID。txxxxxp 已在正式貼文輪詢實際觸發 20 筆備援。

- 15:16 HKT 比對 X txxxxxp 的兩輪追蹤者快照。兩次個人資料總數都是 2,805，回傳的 2,793 個 ID 與名稱完全相同。兩輪一致證實當下取得的名單可重現，平台是否還會回傳其他成員須由後續續頁驗證。

- 15:22 HKT 確認 IG 四個進行中的追蹤者掃描均更新了磁碟檢查點。txxxxxp 第三輪到第 42 頁，另外三個大型名單分別到第 112、112、91 頁。

- 15:26 HKT 比對 X nxxxxxxxxi 的續抓前後快照。原有 16,665 個 ID 全數保留，本輪增加 7,316 個，累計 23,981／28,640。IG txxxxxp 第三輪到第 51 頁時找到前兩輪未回傳的 24 個 ID，三輪合計 868／880，仍在擷取。

- 15:30 HKT 讀取 IG txxxxxp 第三輪第 60 頁的檢查點，三輪合計找到 872／880 個不同帳號，差 8 筆。第三輪尚未收到名單結尾，已封存快照仍為 844／880。

- 15:36 HKT IG txxxxxp 的第三輪已封存，前兩輪的 844 個 ID 全數保留，新增 29 個，合計 873／880，差 7 筆。三輪首尾個人資料總數皆為 880，每輪均收到 880 筆原始項目，去重後分別為 712、726、663。

- 15:42 HKT X nxxxxxxxxi 本輪保存 573 頁、28,540 個不同帳號，個人資料總數為 28,640。比上一輪高覆蓋快照多 2 個 ID、少 1 個，差額仍為 100。擷取函式結束時仍有未確認的游標，未取得平台明確的名單結尾。X mxxxxxxxxxxxxxi 已開始新一輪。

- X 續抓記錄原始翻頁的停止證據，區分重複游標、連續空白頁仍有游標，以及沒有游標而被函式庫濾掉的回應，並保留實際回應數和錯誤標示。這些停止原因仍以部分名單封存。

- 15:58 HKT NAS 新版首次寫入 X 翻頁診斷。mxxxxxxxxxxxxxi 從保存的 2,614 個 ID 續抓到 9,940／32,149，新增 7,326 個且未遺失既有 ID。147 頁回應都有名單項目，最後一頁仍提供游標，工作因帳號池限流而暫停。

- 16:01 HKT 查核三個大型 IG 追蹤者名單。nxxxxxxxxx_、sxxxxxxxx_、mxxxxxxxxx6 的檢查點分別有 638、640、576 筆重複項目，其已保存的 220、220、202 個游標各自皆不同。重複帳號已在游標持續前進時出現，最終差額待平台結尾及個人資料總數複核。

- 16:13 HKT X nxxxxxxxxi 新一輪抓到 7,349 筆，期間收到過 Bottom 結束指令，但最後一頁仍有游標，實際因帳號池限流而退避。修正為只有最後回應的結尾指令且無後續游標才算明確結尾，並保留較早出現指令的標示。

- 16:18 HKT 查核 IG 最近兩小時的正式日誌：最新貼文輪詢成功 36 次，沒有貼文錯誤或 HTTP 404。期間兩次追蹤者擷取暫時失敗，兩個帳號後續均有快照或續抓進度寫入。

- 16:33 HKT X txxxxxp 的新版診斷確認收到 57 個名單頁和 3 個連續空白頁，最後仍有續頁游標。函式庫在這裡停止，封存 2,793／2,805。新增最多三次續抓空白頁後方游標的處理，仍使用既有帳號池及限流，並以測試驗證後續確實可能出現新帳號。

- 16:53 HKT X txxxxxp 正式執行三次空白頁續抓，多向後查了 9 頁，合計收到連續 12 個空白頁。兩輪封存的 2,793 個 ID 與名稱完全相同，兩輪首尾個人資料總數均為 2,805。最後仍有游標，維持部分封存，平台尚未提供可確認的結尾。

- X 帳號池用盡時，名單排程統一退避，下一輪優先處理最早到期的目標，避免前面的長名單反覆耗盡共享配額。單一請求逾時只延後該目標。調整前 Mikuru 停在 9,940 筆近一小時，期間 Nao 持續取得新頁。

- 17:18 HKT 新排程解除首輪共享退避後，X nxxxxxxxxi 從 15,419 續抓至 22,732／28,640，新增 7,313 個 ID，既有 ID 全數保留。新增的 147 頁均有資料；再次遇到帳號池限流，等待第二輪確認 mxxxxxxxxxxxxxi 能輪到續抓。

- 17:35 HKT 新排程的第二個共享窗口輪到 X mxxxxxxxxxxxxxi，從 9,940 續抓至 17,265／32,149。147 個有資料的頁面新增 7,325 個 ID，既有 ID 全數保留，確認兩份大型名單已能輪替續抓。

- 20:15 HKT 確認三份 X 追蹤者名單都以 12 個連續空白頁且仍有游標停止。txxxxxp 2,794／2,806，差 12；nxxxxxxxxi 28,540／28,641，差 101；mxxxxxxxxxxxxxi 32,041／32,149，差 108。各輪已收名單沒有重複 ID，個人資料首尾總數最多只變動 1。
- IG nxxxxxxxxx_、sxxxxxxxx_ 的首輪已在回應無下一頁游標時封存。前者 515 頁共 12,118 筆原始項目、10,636 個不同 ID，差 19,614；後者 1,101 頁共 25,974 筆原始項目、22,558 個不同 ID，差 5,142。個人資料總數各只增加 3。mxxxxxxxxx6 保留第 1,201 頁的續抓進度，已取得 24,673 個不同 ID。

- IG 名單封存附上停止頁的分頁旗標、帳號筆數及游標是否存在。當平台表示有更多資料卻沒有續頁游標，該輪標為 `continuation_cursor_missing`，即使筆數吻合仍保持部分封存。

- 20:58 HKT IG 停止頁診斷已部署至 NAS，映像 `08802e2bbc18`。完整建置停在系統套件設定，改用現有健康映像僅替換已驗證檔案，保留 Chromium 版本。426 項 Node 測試通過，容器健康且貼文輪詢成功。mxxxxxxxxx6 保留第 1,510 頁、30,901 個 ID；切換後首次續抓遇到瀏覽器或網路錯誤，依既有排程退避。

- 21:18 HKT IG mxxxxxxxxx6 在新版服務重試成功，檢查點從第 1,510 頁推進至第 1,522 頁、31,139 個不同 ID，新增 238 個。新版五個 IG 目標的最新貼文均已有輪詢成功記錄。

- 21:33 HKT 從正式 IG 擷取抽查 mxxxxxxxxx6 三個續頁回應。每頁 25 筆，均有游標、`has_more=true`、`big_list=true`，兩個限制旗標皆為 false。確認新版能讀取正式分頁旗標，停止頁仍待取得。

- 21:37 HKT 用隔離封存再測 X txxxxxp。追蹤者、追蹤中各自連續收到 12 個無帳號頁，掃描原始資料未找到任何 `TimelineUser` 項目。正式封存未被替換。依更新的驗收門檻，短缺不超過 10% 或有原始回應證實已無帳號項目即可接受。全部 X 已封存名單和九份 IG／X 追蹤中名單符合；IG nxxxxxxxxx_、sxxxxxxxx_ 的追蹤者分別短缺 64.84%、18.56%，mxxxxxxxxx6 還在續抓。

- 21:42 HKT 核對 IG 追蹤者檢查點。nxxxxxxxxx_、sxxxxxxxx_ 上輪已封存，沒有可重播的舊游標，下一輪分別排在 11 月 29 日 17:42、19:57 HKT。mxxxxxxxxx6 已用原有游標續抓至第 1,621 頁、33,116 個不同 ID。

## 2026-11-28｜Instagram 名單改用個人資料 API 總數

- 追蹤者與追蹤中名單一律以已登入的個人資料 API 的總數核對，並驗證帳號 ID 和使用者名稱。移除 HTML 摘要計數。資料來源失敗時，不會用 HTML 摘要判定快照完整。

- 14:05 HKT 查 NAS：IG 健康，兩個追蹤者快照為 278／327、724／880；另外三個尚未寫入追蹤者快照。五個追蹤中快照均早於總數來源切換。X 四個最新追蹤中快照均完整，追蹤者為 190／192、2,793／2,805、28,539／28,639、32,035／32,146，均為部分。X 健康探針因 txxxxxp 貼文輪詢回 HTTP 404 失敗，程序與名單日誌仍在運行。

## 2026-11-28｜Instagram 名單總數來源核對

- 10:51 HKT 查 NAS，追蹤者仍在續頁，尚無已完成寫入的追蹤者快照，IG 容器健康、無開啟告警。目前每個帳號在一輪抓取結束後才寫入 SQLite。
- 五個追蹤中帳號與使用者手機 App 讀數比對後，txxxxxp、sxxxxxxxx_、mxxxxxxxxx6 的已擷取筆數與手機一致；1xxxxo、nxxxxxxxxx_ 各差 2 筆。網頁顯示總數和手機 App 並非每個帳號都相同，比對未在同一時間或同一登入視角完成。

- 同一個 NAS 登入工作階段即時核對五個 Instagram 個人資料，HTML 的 og:description 仍回 221／143／238／204／165，而頁面使用的個人資料 GraphQL 回 213／135／238／202／164，與使用者手機 App 五個讀數完全一致。差異已定位為兩個 Instagram 回應來源，平台內部更新規則未公開。

## 2026-11-28｜三平台名單擷取修正

- Instagram 以個人資料頁精確總數核對名單，遇到縮寫再用獨立唯讀 profile GraphQL。兩種名單各自排程，追蹤中改用較大分頁以減少重複。NAS 驗證已寫入名單快照，平台回傳筆數小於顯示總數時仍標部分。
- X 按時間線項目的穩定 ID 保存不可用的帳號，名稱未知時保留空值。帳號池限流時保存前頁游標並等待 15 分鐘後續抓。NAS 已核對多個追蹤中名單完整，較長的追蹤者掃描會退避續抓。
- TikTok 修正效能記錄拒絕新查詢類型而遮蔽結果的問題。加入原生個人資料名單初頁作備援，保留平台空回應的部分狀態與可核對的總數。
- 正式驗證：三個容器皆健康。IG 200 筆分頁試跑及正式封存皆為 135／143，另一帳號為 164／165。X 至少四個追蹤中名單通過總數核對，另已提交 4,908 筆的追蹤者部分快照。TikTok 既有登入存在，直接請求和網頁原生請求皆觀測到 HTTP 200 空本文，已寫入帶總數的部分紀錄。

## 2026-11-28｜NAS 追蹤名單部署與 IG 告警修正

- NAS 保留基底 `8d37f68` 與既有修改，備份後套用追蹤名單功能。從原正式映像建置並更新 `ig-watch`、`x-watch`、`tiktok-catalog`，保留 VPN 和 Telegram 容器。
- X 首批快照寫入成功，首個帳號追蹤者為 2,793／2,806，追蹤中為 418／419，均保留為部分。IG 名單查詢回 HTTP 404，TikTok 首輪亦未寫入名單快照。
- IG 名單封存失敗保留於日誌。監督程序不再將這些事件列為媒體監控異常，並在啟動時解除此前誤記的告警狀態。

## 2026-11-27｜追蹤名單封存

- 新增 IG、X、TikTok 追蹤者與追蹤中名單掃描。以 SQLite 儲存快照，只有通過分頁及筆數核對的快照會產生新增、移除或改名紀錄。
- Instagram 沿用瀏覽器唯讀防護，X 沿用 twscrape 帳號池，TikTok 沿用 Catalog 登入。TikTok 網頁來源可能截斷長名單，仍需核對實際訂閱帳號的完整率。

## 2026-11-27｜X 封存匯出加入 ALT

- Telegram X 匯出 ZIP 新增 `X-ALT.txt`，並在 `export-manifest.json` 的貼文紀錄加入 `mediaAlt`，以封存檔案路徑對應作者的 ALT。從已保存 twscrape／FxTwitter 原始資料擷取，涵蓋引用、轉發及 GIF，保留 Unicode 與換行；不匯出內部原始 JSON 或 CDN 簽名網址。無 ALT 時明確說明，不自動生成或回抓。
- X 舊版 ZIP 不再供新申請重用，新版繼續共用有效快取，舊下載連結維持原有效期。新增四項回歸案例，28 項匯出測試通過；`npm audit --omit=dev` 無已知漏洞。
- 規範及需求兩項平行審查均無阻擋發現；以 Python 內建 trace 量測新增 ALT 擷取函式的行覆蓋率為 89.5%。NAS 隔離容器的既有測試集加本次案例共 27 項全部通過，並以四個帳號的真實封存確認 ALT 可對應至媒體檔案。
- 部署：NAS 保留基底 `8d37f68` 及原有未提交修改，先備份後套用 `aad0976` 功能補丁，兩個執行程式的 NAS／容器雜湊與本機一致；僅透過 `igctl` 重啟 `archive-export`，已載入 ALT 匯出版本 1，容器為 `healthy`、重啟計數 0，近期日誌無錯誤。未更動平台監控、Bot 或正式資料。

## 2026-11-27｜X 圖片 ALT 保存範圍核對

- 啟用 ALT 匯出前核對程式碼：X 媒體正規化未獨立保留 ALT 欄位，貼文文字檔、Telegram 通知及 Markdown 未輸出作者的圖片替代文字。貼文 JSON 保留 `event.raw`，歷史 JSONL／SQLite 保留解析後的 `raw_twscrape`，其中包含上游解析模型的 ALT。
- 調查當時 Telegram 封存匯出僅納入媒體與貼文文字檔，貼文 JSON 不納入，匯出紀錄亦無 ALT 欄位；後續已加入 ALT 匯出，見上節部署紀錄。
- 改以 `192.168.0.14` 成功 SSH 至 NAS，正式目錄為基底 `8d37f68` 加既有未提交變更；核對相關程式，X worker 與匯出容器皆健康。最初唯讀抽查 200 份正式貼文 JSON，全部可解析，找到 65 個 `altText` 欄位，其中 2 個為非空文字，位於 `event.raw.raw_twscrape.media.photos[].altText`。這份抽查確認內部歷史封存具有 ALT，但不能用來推論擷取完整率；本次未變更執行程式或重啟服務。
- 進一步核對 NAS 安裝的 twscrape 為 `0.21.0`，並參照 [twscrape v0.21.0 模型](https://github.com/vladkens/twscrape/blob/v0.21.0/twscrape/models.py) 與 [FxTwitter 圖片處理](https://github.com/FxEmbed/FxEmbed/blob/b6f3202e28c37e692f5ebfde4304fde91cb18944/packages/atmosphere/src/helpers/media.ts)：兩者逐張處理回傳圖片，直接將 `ext_alt_text` 映射至 `altText`，沒有 ALT 抽樣或筆數上限。更正先前「部分保存」用詞：抽查非空 ALT 數量不能代表擷取率；空值也不能單憑封存判定為漏抓。
- 全量唯讀統計 NAS 四個歷史 SQLite，共 32,105 篇貼文；包含巢狀引用及轉發，按圖片 URL（移除 query）去重後為 16,810 張圖片，其中 2,141 張有非空 ALT，14,669 張為空值或 null，缺少 `altText` 欄位為 0。這是當時已保存資料的統計，並非相對 X 全站原文的完整率。
- 全量掃描訂閱及手動封存共 31,958 份貼文 JSON，無解析錯誤；來源為 twscrape 的 31,775 份、FxTwitter 的 178 份，其餘 5 份無法按 `event.raw` 判定來源。圖片 URL 去重後，twscrape 為 16,747 張，其中 2,141 張有非空 ALT、14,606 張為空值或 null；FxTwitter 為 248 張，全部未含 ALT 欄位。兩來源聯集為 16,991 張，2,141 張有非空 ALT。非空照片 ALT 欄位出現 2,621 次（引用／轉發會重複），另有 3 次動畫 ALT；不可將出現次數與去重圖片數混用。
- 從歷史資料庫挑選兩篇已知有圖片 ALT 的貼文，唯讀即時查詢公開 FxTwitter API；兩篇均回 HTTP／API 200，分別回傳 1 張及 4 張圖片，每篇各 1 個非空 ALT，且文字均與歷史封存一致。既有 FxTwitter 封存中的 0 筆 ALT 不能解讀成該 API 不支援 ALT，也不能據此判定既有 248 張圖片曾有 ALT 而漏抓。
- 歷史 SQLite 補算所有媒體類型：16,810 張圖片中 2,141 張有 ALT，22 個動畫 GIF 中 3 個有 ALT，1,559 個影片中 0 個有 ALT；去重後共有 2,144 個媒體保存非空 ALT。

## 2026-11-27｜Telegram 指令調整

- 將 Instagram 新增訂閱指令由 `/add` 改為 `/igadd`，移除 `/xhistory` 與 `/cancel` 的註冊及處理。X 歷史回補保留帳號選單按鈕；輸入提示改以返回選單按鈕取消，亦可使用 `/menu`。同步更新文件及指令、權限與回補回歸測試。
- 驗證：本機 416 項 Node 測試全數通過。NAS 以基底 `8d37f68` 加本次未提交補丁部署，先備份並保留既有修改，只重啟 `stalker-telegram`；容器為 `healthy`、重啟計數 0，四個程式檔的容器內雜湊與本機一致。直接讀回 Telegram `getMyCommands`，確認只有 `menu`、`status`、`igadd`、`ttadd`、`xadd`。

## 重點摘要（2026-11-16 至 2026-11-27）

- **11/27｜NAS 開機復原：** NAS 重開後，TikTok 服務因共用 VPN 尚未就緒而停機。正式 Catalog、LIVE、兩組解析器及獨立錄影已恢復。復原腳本已在 NAS 實跑成功，DSM 開機排程仍待管理員註冊。
- **11/23–11/27｜TikTok LIVE 錄影：** 啟用獨立純存檔錄影，統一 Telegram 開播通知與錄影說明為帳號、房間 ID、開始時間（JST）三行。兩段側向錄影已轉正，旋轉工具也修正了檔案置換失敗時可能失去原封存路徑的問題。
- **11/18–11/23｜TikTok Catalog 穩定性：** 修正 SQLite 鎖競爭、Chromium 清理與重複貼文請求，將貼文查詢隔離到匿名工作階段。已確認 HTTP 200 空本文可在手動瀏覽重現。遇到空本文會保留游標並依排程退避重試，NAS 觀測到的兩波集中失敗後均已恢復，上游成因仍待確認。
- **11/19–11/25｜Telegram 通知與操作：** 統一各平台媒體通知的帳號、類型與 JST 時間格式，調整 X 引用貼文顯示。手動下載共用進度訊息，封存匯出在同一則訊息更新進度並提供下載連結。
- **11/17–11/21｜Instagram、X 與歷史封存：** NAS 恢復 Instagram 查詢，遇到帳號驗證要求時會告警並暫停查詢。修正 X 封存預計完成時間隨查看時間漂移的問題，並處理匯出將等價日文路徑及空白說明檔誤報為缺失的情況。
- **11/16–11/19｜下載與匯出效能：** 修正共享下載背壓與 Instagram 逐件存檔等待，並為 TikTok 單帳號匯出使用既有索引。NAS 四帳號的匯出讀取與 JSON 處理中位數由 144 ms 降至 33 ms。

## 2026-11-27

- 追查 NAS TikTok 停機。NAS 於 11 月 26 日 09:38:22 HKT 開機，Docker 對正式 Catalog、LIVE 和瀏覽器解析器均留下 `cannot join network of a non running container`，指向其共用的 VPN 容器。VPN 隨後恢復，但依賴容器仍停在 `exited`；獨立錄影與解析器也停止。11 月 27 日約 13:27 HKT，核對兩組 VPN 及原容器的網路綁定後，依序啟動原有解析器、Catalog 與兩套錄影服務。

- 13:30 HKT 確認正式 Catalog、LIVE 容器回到 `healthy`，四帳號皆已完成復原後首次貼文查詢，兩組解析器均回 HTTP 200；獨立錄影器已開始查詢兩個帳號。

- 新增 NAS 開機復原腳本，按兩組獨立 VPN 的健康狀態和解析器 HTTP 回應依序啟動既有 TikTok 服務。已用延遲就緒測試驗證兩組啟動順序，並在 NAS 以 `Eddie` 帳號實跑成功。DSM 觸發任務仍待管理員在工作排程器註冊。

## 2026-11-27

- 審查 TikTok LIVE Telegram 格式分支時，以暫存檔確認錄影旋轉工具若在最後一次檔案置換失敗，原封存路徑會消失，影片只留在 `.orig` 備份。分支暫緩合併。

- 修正錄影旋轉工具，改用同目錄的獨立暫存空間及原子置換，並以隱藏檔保存原始錄影，避免納入封存匯出。FFmpeg 測試驗證非正方形像素的 `16:9` 影片旋轉 90° 或 270° 後為 `9:16`，旋轉 180° 保持 `16:9`。

## 2026-11-25

- TikTok LIVE 的 Telegram 開播通知及錄影說明統一為三行，依序顯示帳號、直播房間 ID 和錄影開始時間（JST）。

- 11 月 23 日 17:10 的 `@mxxxxxxxxxxxxs` LIVE 錄影（`TK_mxxxxxxxxxxxxs_2026.11.23_18-02-56.mp4`）畫面實際旋轉約 90 度但無旋轉中繼資料，於 Telegram 顯示為側向。以人臉滾轉角確認同日 `18-17-05` 亦有相同問題，其餘日期及同日後段錄影正常。新增 `scripts/rotate_recording.py`，以 `--rotate 90`（逆時針）重新編碼影片並保留 `.orig` 原檔，將兩檔轉正。

- X／Twitter 引用貼文的 Telegram 標準訊息改為在本文與引用之間加入分隔線，並將「引用」標示改為英文 `Quote`（無作者時為 `Quoted post`）。

## 2026-11-23

- 22:54 HKT 啟動 NAS 獨立 `tiktok-vpn` 專案的 VPN、瀏覽器解析器及 `tiktok-recorder-record-only`，沿用 `@mxxxxxxxxxxxxs`、`@mxxxxxxx3` 與原有存檔目錄。兩帳號首次查詢均回未開播，解析器健康端點回 HTTP 200。獨立錄影使用純存檔模式，原獨立 Bot API 維持停止，避免同一 Telegram Bot 同時使用兩個 API 伺服器。

- 比對 NAS 在 17:10–18:40 左右送出的 `@mxxxxxxxxxxxxs` LIVE 影片。17:10 後有四個不同的錄影檔於 17:31:24、17:53:14、18:29:19、18:40:28 HKT 完成，另有一個在 17:09:53 完成。五檔均有各自的 Telegram 成功交付收據，檔案大小低於自動分段門檻；LIVE 和 VPN 容器未重啟，VPN 日誌未見重連。已完成事件未保留房間 ID，無法分辨主播多次開播或同一直播的錄影中斷後重開。

- 核對 NAS 最新 `@mxxxxxxxxxxxxs` LIVE 錄影（18:38:41 HKT 開始），已封存為 87.664 秒、約 13 MB 的 H.264／AAC MP4，Telegram 有成功交付收據，無待轉檔工作。FFmpeg 完整解碼成功；影片幀的呈現時間戳有 4 次回退，最大 159 毫秒，影像及音訊封包的解碼時間戳均持續遞增。檔案可讀，未驗證是否涵蓋整場直播。

- 複查 NAS Catalog 自 11 月 21 日 23:39 HKT 啟動以來的保留日誌。11 月 22 日共 49 筆貼文 HTTP 200 空本文，集中於 16:13–16:49 與 19:14–19:47 兩波（各 24 筆、四帳號各 6 筆），另有 17:57 一筆。自最後一筆 19:47:56 至隔日 16:22:48，約 20 小時 35 分鐘未再記錄貼文空本文。11 月 23 日僅記錄兩筆限時動態查詢錯誤（網路及 provider 各一）。複查時四個帳號共 16 條串流均無連續失敗，Catalog、VPN、LIVE 容器健康且未重啟。

## 2026-11-22

- 核對 NAS 容器從 11 月 21 日 23:39:06 HKT 啟動起的日誌。首次 `TIKTOK_EMPTY_RESPONSE` 在隔日 16:13:42，距啟動 16 小時 34 分 36 秒；此前僅記錄一筆不同類型的貼文 `TIKTOK_PROVIDER_FAILED`，發生於 04:04:25。

- NAS 部署後，TikTok Catalog 健康探針因貼文串流連續失敗而轉為 `unhealthy`。首爾 Surfshark OpenVPN UDP 出口 `61.97.243.108` 上的貼文 API 曾回 HTTP 200、宣告與實讀均為 0 bytes。`@mxxxxxxxxxxxxs`、`@nxxxxxxxxi` 各連續失敗 6 次，分別於 17:20:35、17:21:17 HKT 按既有排程恢復。正式容器未重啟，原 VPN 出口及輪詢設定維持不變。以相同映像及同一出口、獨立 Chromium 除錯埠及全新匿名工作階段查詢兩帳號，各取得 20 筆貼文。Catalog 健康狀態恢復，當時四個帳號的各串流失敗計數為 0。

- NAS 日誌共確認 24 筆貼文空本文，發生於 16:13:42–16:49:21 HKT，四個帳號均受影響。17:28:37 HKT 已看到四帳號恢復後的新一輪貼文成功紀錄，Catalog 仍為 `healthy`，重啟數為 0。工作映像中的 Catalog worker、瀏覽器與 provider 檔案指紋均與本機相同。

- NAS 四帳號各連續收到 6 次空本文，從首次失敗到首次確認成功相隔 62 分 47 秒至 63 分 33 秒。第六次空本文後約 32 分鐘的排程重試成功，TikTok 實際何時開始可回傳有效清單未能確定。

## 2026-11-21

- 將共用 Telegram Bot 的 Compose 服務改名為 `stalker-telegram`，同步更新相依服務、維運指令及備援通知。

### Telegram 媒體通知

- 統一 Instagram Story、Instagram Post、X 貼文／回覆／轉發／引用及 TikTok 貼文／轉發的通知開頭。依序顯示帳號、方括號類型與可用的媒體 ID、JST 發佈時間，再接內容。轉發時間缺失時顯示「發佈時間未知」，並在內容區保留原作者與原文時間。

### Telegram 封存匯出

- 在同一則訊息顯示估算、確認、排隊與打包進度，以及完成後的下載連結。估算期間隱藏按鈕，打包期間按實際處理速度更新預計剩餘時間。

### 文件

- 將 NAS 容器故障與健康狀態告警方案記錄在 `todo.md`，包含監控範圍、告警緩衝、恢復通知與驗證案例。

- 盤點 Compose 服務的健康檢查。常駐服務中，`telegram-bot-api`、`tiktok-browser-resolver` 和選用的 `archive-tunnel` 未在 Compose 明訂探測。`tiktok-login` 是按需啟用的登入工具，不需常駐。現有 Docker 健康狀態與跨服務告警是兩項不同的能力。

- 核對 `ig-watchdog` 的職責。它檢查 Instagram 主監控與 Telegram 控制服務的心跳，轉送已排入佇列的警報，並在 Telegram 控制服務失聯時直接發送備援通知。Instagram worker 卡住時由主監控觸發容器重啟。

- 核對 NAS 上 `@nxxxxxxxxx_` 的例行檢查。23:03 HKT 成功取得精選清單，23:08 完成精選內容與貼文檢查。當時貼文沒有下一頁、待查精選與待下載媒體均為 0，沒有查詢失敗。「例行檢查新內容」會在取得精選清單後、完成精選內容檢查前顯示。

- 釐清 Telegram 監控狀態。Instagram 初次貼文與精選搜尋完成後，例行掃描若仍有下一頁貼文或待查精選，且沒有待下載媒體，會顯示「首次搜尋已完成，例行檢查新內容」。例行掃描清單清空後，會顯示「已完成，持續監控新內容」。

- 評估 Redis 的效能用途。封存匯出預覽每次都重新收集檔案清單，適合先量測 NAS 掃描耗時和同帳號的重複預覽頻率。若快取命中有實際效益，優先試用短效程序內快取；有多程序共用需求時再評估 Redis。此次只做程式碼評估，未取得 NAS 效能數據。

- 在 README 新增 Mermaid 架構圖與資料流說明，呈現 Telegram 指令、平台擷取、本機封存與通知配送的關係。

### NAS 正式部署

- 將正式服務切回 NAS 的 `8d37f68`，停止本機監控、Bot、封存及除錯容器。保留 NAS 設定、資料卷與部署前的檔案備份。
- NAS 原有 Instagram 登入失效。備份原有 profile 並遷移本機已驗證的 profile 後，NAS 已成功查詢限時動態、貼文、精選清單和精選內容。
- NAS 的東京 VPN 出口可取得 TikTok 限時動態和個人資料，但四個帳號的貼文與轉發均回傳空本文。已備份 VPN 設定與 Catalog SQLite，將出口切換到首爾，並提早重試八條受影響的串流，保留既有游標與封存進度。四個帳號均已在首爾出口成功查詢貼文與轉發，Catalog 不再有連續失敗。

### 本機 Instagram 診斷

- 偵測到 Instagram HTTP 400 `checkpoint_required` 時，第一次出現就排入 Telegram 告警，並持久化暫停共用登入的查詢。完成手動驗證後可解除暫停。

- 使用者完成 Instagram 自拍驗證後，已關閉並移除本機暫用 noVNC 容器。確認該容器已退出後，移開其遺留的 Chromium profile 鎖並重啟監控。20:39 HKT 實測 `@txxxxxp` 的限時動態、貼文和精選查詢均成功，`ig-watch` 與 `ig-watchdog` 均為 `healthy`。

- 在本機 noVNC 開啟 Instagram 後，畫面導向 `/accounts/suspended/`，顯示需要上傳自拍以驗證帳號身分。

- 20:03 HKT，`@txxxxxp` 的限時動態查詢收到 Instagram HTTP 400 `checkpoint_required`，回應只有 `message` 和 `status`，無法確認驗證類型。同輪精選查詢遇到登入初始化頁面重新導向。Docker 仍回報 `healthy`，兩項首次失敗仍待重試。較早四次監控重啟均由 worker 進度逾時觸發，時間與 Mac 睡眠期間的喚醒重合。診斷期間未重啟服務或更動登入資料。

### TikTok Catalog 穩定性修正

- 減少 Chromium 對貼文清單的重複請求。已攔截 TikTok 頁面順帶發出的清單請求，每次排程只放行 Catalog 主動發出的查詢。貼文使用獨立的匿名瀏覽器工作階段，其他內容可繼續使用原有登入工作階段，切換時無須重啟 Chromium。
- 將 HTTP 200、本文 0 bytes 記為 `TIKTOK_EMPTY_RESPONSE`，區分有效的空清單、個人頁 HTTP 403 和解析失敗。空本文時保留貼文游標與上次成功時間，交由排程從約一分鐘開始退避重試，取得有效清單後恢復原速。另修正 Chromium 關閉及重建時的 profile 鎖清理，只清理確認屬於已退出程序的鎖。
- 用相同映像與匿名設定同步對照兩個 VPN 出口，其中一個回 0 bytes，首爾出口回傳 20 筆貼文。固定首爾出口與五個帳號的短期降速對照仍不足以判定頻率的影響。本機已恢復每帳號約五分鐘一次的貼文輪詢，NAS 正式服務維持停止。
- 恢復原速後，截至 18:11 HKT，五個帳號共成功輪詢貼文 97 次。兩次空本文分別在約 57 秒與 55 秒後自動恢復，期間沒有換出口。隔離 Chromium 測試另重現四次連續空本文，重啟 Chromium 與重開 SQLite 後仍保留進度，有效回應恢復後成功封存測試貼文，沒有重複排入通知。
- 這段觀測支持本機 Catalog 在目前設定下基本穩定，長期運行期間的新貼文封存與通知仍待實際發布驗證。`@ixxxxxxxxxxxa` 的 LIVE 查房仍未取得房間 ID。

- 最終檢查截至 20:08 HKT。本機原速連續運行約 3 小時 33 分鐘，五個帳號各成功輪詢貼文 42 次，合計 210 次。四次 HTTP 200 空本文均在同一 VPN 出口於 55–66 秒內自動恢復；一次個人頁解析錯誤及一次限流訊號亦各於下一次排程恢復。Catalog 與 VPN 皆健康、重啟 0 次，20 條 Catalog 串流的連續失敗計數均為 0。

- 截至 18:05:54 HKT，原速監控超過 90 分鐘，五帳號各完成 18 次成功貼文輪詢，合計 90 次；兩次空本文均在約一分鐘內恢復。另核對 23 分鐘內的 47 份全串流心跳，每帳號成功更新貼文與轉發各 4–5 次、限時動態 11 次及個人資料 1 次，期間未觀察到連續失敗或需手動處理的狀態。

- 使用本機運行映像在無外網容器內實測 Chromium、瀏覽器子程序與 Catalog。測試伺服器回傳四次 HTTP 200、0 bytes，第二次失敗後重啟瀏覽器子程序並重開 SQLite。共收到七次貼文查詢，四次退避期間未提前重送。有效清單恢復後成功封存測試貼文，下一輪未重複排入通知。來源回應及媒體下載均使用測試資料。

- 以暫存 SQLite 模擬四次連續貼文空本文。原速設定下依序退避 60、120、240、480 秒，第二次失敗後重開 SQLite 仍保留失敗次數、游標與既有資料。模擬有效回應後成功封存新貼文，下一輪資料相同時未產生重複通知；測試只寫入本機暫存通知佇列。

- 比對兩次貼文空本文與同期的成功時間。@mxxxxxxxxxxxxs 在 @mxxxxxxx3 失敗後約 0.8 秒、在 @ixxxxxxxxxxxa 失敗後約 23 秒均成功輪詢，兩次都早於原失敗帳號的重試。觀測到同一出口仍能正常回應其他帳號，未見整批貼文串流同時停擺。

- @ixxxxxxxxxxxa 在空本文重試恢復後，17:41:46 HKT 的下一輪正常貼文輪詢也成功。17:42 的 Catalog 心跳顯示五帳號的貼文、轉發、限時動態及個人資料共 20 條串流均無連續失敗。新增每 30 秒記錄全串流心跳的本機觀測。

- 將同一首爾出口的五帳號降速與原速各取最初 14 分 56 秒比對，分別觀測到 5 次和 14 次貼文成功，兩段均無空本文。新增維持相同訂閱名單並避開歷史補抓的頻率對照步驟。

- 恢復原速後截至 17:38:54 HKT，五帳號累計 63 次成功貼文輪詢及兩次 HTTP 200、0 bytes。第二次發生於 @ixxxxxxxxxxxa，17:35:51 失敗，17:36:46 重試成功（55 秒）。兩次皆在同一 VPN 出口恢復，當下各帳號無待重試的貼文錯誤。

- 恢復原速後，@mxxxxxxx3 於 17:16:13 HKT 首次收到 HTTP 200、0 bytes，保留前次成功紀錄並排程重試；17:17:10 成功恢復，約 57 秒。VPN 無重連或出口變更。

- 同一 LIVE worker、同一 VPN 的未開播對照：@axxxxxxm 取得房間 ID，後續狀態查詢明確回未開播；@ixxxxxxxxxxxa 仍在帳號查房時未取得房間 ID。後者的直播狀態保持未確認。

- 核對上游 Michele0303/tiktok-live-recorder。`main`／`develop` 的帳號查房從 TikRec 取得簽署後，仍向 TikTok 房間 API 讀取 `roomId`；本機已實測該流程回 `19881007`。上游未合併的 PR #464 提議以需要獨立授權的 Euler Stream 查房作備援，PR #482 處理非 JSON 回應。上游 issue #469 另記錄已知房間 ID 可用於手動錄影。未發現上游對該錯誤碼的明確定義或可直接驗證的自動查房修正。

- 依使用者指示，16:35 HKT 恢復本機 Catalog 原有貼文輪詢頻率（全帳號間隔設回 `0`），保留五帳號及首爾出口 `84.233.167.72`。先前降速只有短期樣本，未用來判定空本文根因。

- 修正 LIVE 手動分享連結備援：依帳號查不到房間時，可使用連結攜帶的唯一數字房間 ID，但必須向 TikTok 核實房主及開播狀態才錄影。補上房主相符及不符的測試。16:41 HKT 已套用本機 LIVE worker；本機和 NAS AMD64 候選映像 `af24dba42ac8` 各通過 13 項離線測試。NAS 正式服務仍停。同出口實測 @ixxxxxxxxxxxa 的原生 LIVE API 各種正常請求形式仍回 `user_not_found`，Chromium 的直播頁房間請求曾回 403；Catalog 的公開個人頁有同名帳號，但未提供房間 ID。

- 16:20:31 HKT 本機啟動貼文降速對照（全帳號共用 120 秒間隔）。保留五個訂閱、Chromium profile、首爾出口 `84.233.167.72`，比對確認 VPN／LIVE／Telegram 容器沒有重建。切換前五帳號觀測到 23 次成功及 2 次空本文，含新帳號的歷史補抓。切換後首輪 Chromium 實測五帳號均 HTTP 200，各 8–20 筆，網路請求相隔 126.49–145.04 秒。125 項本機離線測試通過。NAS 已同步程式並驗證 AMD64 候選映像 `a8c50597c196`，五項重點測試通過，NAS 服務維持停止、預設間隔為 0。

- 為同出口及同訂閱數的貼文降速對照新增選用的全帳號間隔。啟用時，前一筆排程貼文查詢完成後才開始計算間隔；等待期間仍可排程其他串流，並限制貼文解析的即時重送。

- 本機 @ixxxxxxxxxxxa 的 LIVE 異常定位於房間查詢。原生及備援請求均曾收到 HTTP 200、平台代碼 `19881007`／`user_not_found`，未取得房間 ID；既有 Chromium resolver 健康，但實測該直播頁未觀察到進房請求或串流，因此回 502。Catalog 已取得同名的帳號資料，LIVE 其餘四帳號仍在監看。現有資訊無法確認該帳號當時是否開播。

- 16:10:54 HKT，@ixxxxxxxxxxxa 在歷史下載佇列清空後，貼文 API 又回 HTTP 200、實讀 0 bytes。與 16:05 @axxxxxxm 的失敗皆發生在出口 `84.233.167.72`。貼文空本文與 LIVE 房間查詢是不同的故障，後續分開觀測。

- 16:09 HKT 核對 @ixxxxxxxxxxxa 歷史補抓完成：68 則貼文、130 則轉發、1 筆個人資料，224 個檔案均已存在且非空，合計約 2.09 GiB。各串流已完成基線、回到首頁游標，無待下載及待通知項目；原本四帳號同期持續更新。

- 15:59 HKT 新增第五個訂閱 @ixxxxxxxxxxxa 並觸發歷史補抓。在首爾出口 `84.233.167.72` 下，既有四帳號在喚醒後前兩小時合計 97 次成功貼文輪詢，無空本文。補抓期間確認新帳號 68 則舊貼文已封存，另抽驗三個正式封存影片可讀。16:05:27 @axxxxxxm 的貼文 API 首次在新出口回 0 bytes，16:06:29 排程重試恢復；期間無 VPN 變更。帳號數及歷史補抓同時變動，單次空本文不足以判定原因。

- 以闔蓋為界分段核對：休眠前首爾出口 `61.97.243.106` 共 434 次成功貼文輪詢、1 次空本文及 3 次個人頁解析失敗。喚醒後首爾出口 `84.233.167.72` 首小時 49 次成功、無貼文失敗；同一分鐘內曾觀測到四帳號各成功一次。兩段均沿用約五分鐘的個別帳號輪詢間隔。

- Mac 於 10:56 HKT 闔蓋休眠，14:01 完整喚醒。期間採樣不連續，Catalog 曾短暫標為 unhealthy；喚醒後四條貼文串流於 14:02 恢復，Catalog 與 VPN 容器均未重啟。OpenVPN 在休眠期間重新連線，14:02 核實首爾出口已從 `61.97.243.106` 換為 `84.233.167.72`。被動擷取下一輪四筆貼文 API 皆為 HTTP 200，實讀 176,387–524,419 bytes、各有 8–20 筆貼文。已安排貼文觀測接續至 11 月 22 日 14:02，分別核對兩段出口。

- 本機新增唯讀容器日誌觀測，精確記錄貼文空本文與解析失敗。10:20 HKT 個人頁解析失敗後，同一帳號的下一次貼文輪詢恢復；截至 10:26 累計 411 次成功貼文輪詢、一筆空本文與三筆個人頁解析失敗。

- 約 8 小時 21 分鐘後首度再遇貼文清單空本文。@mxxxxxxxxxxxxs 於 10:07:37 HKT 的 HTTP 200 宣告及實讀皆為 0 bytes，Catalog 保留上次成功時間並記為失敗。10:08 的排程重試回傳 429,122 bytes、20 筆貼文。另以同一 Chromium 被動觀察，四個帳號頁面自身的貼文清單請求遭本機規則攔截，noVNC 可顯示 `Something went wrong`，而 Catalog 的獨立清單請求仍可成功。

- 修正 X 封存 ETA 的 CI 測試，接受日期與時間之間的一般空格及細空格，並保留對香港時間數值的驗證。

- 本機 Catalog 與 Telegram 容器讀到相同的訂閱設定，四個帳號的貼文、限時動態、轉發與個人資料通知皆已啟用。兩個容器的健康檢查均通過。

- 08:48 HKT 再遇一次個人頁嵌入 JSON 解析失敗（@nxxxxxxxxi 的貼文輪詢），未進入貼文清單請求。08:48:45 的排程重試已成功，失敗計數歸零。Chrome profile 主程序於 08:49:02 啟動，時間晚於此錯誤，無法由這筆紀錄判定由定期重開造成。

- 06:19–08:21 HKT 的 123 筆全串流快照顯示，四帳號的貼文、限時動態、轉發和個人資料皆持續更新，未取樣到串流失敗、心跳停滯或儲存阻塞。自新版部署起累計 312 次成功貼文輪詢，沒有空本文樣本。

- 重新核對本機 Catalog 與現行 VPN 容器共用網路，Gluetun 保存的出口仍為 `61.97.243.106`。同步出口對照的紀錄補上實際設定的 OpenVPN 主機與出口 IP，避免只靠 IP 地理標籤辨識。

- 六小時本機觀測：首爾出口下四帳號合計 286 次成功貼文輪詢，當時容器日誌沒有空本文或網路失敗。Catalog／VPN 均健康、重啟數為 0，尚無自然發布的封存樣本。

- 降速對照基線：同一首爾出口、四帳號、251 次成功貼文輪詢。各帳號成功間隔中位數約 300 秒，整體約 48 次成功輪詢／小時，任一 60 秒內最多 3 次。統計取自成功輪詢時間戳；瀏覽器 HTTP 請求總量須從網路紀錄另行核對。

- 本機 Catalog 正式資料庫的唯讀記憶體快照通過 SQLite `quick_check`。資料庫保留 744 筆已封存貼文，當時無待下載或待通知項目。

- 以部署映像、真 Chromium 和隔離的 loopback HTTP 樣本驗證貼文空本文復原。首個 HTTP 200 回 0 bytes，診斷經瀏覽器子程序傳到 Catalog，保留原游標並退避 60 秒。退避期間沒有第二次請求，下一輪取得有效空清單後清除失敗並恢復五分鐘排程，未產生通知。

- 在隔離暫存目錄驗證 Catalog 到 Telegram 的交付格式。實際部署映像產生的新貼文事件和影片檔由本機 Telegram 容器同版的交付模組處理，模擬兩位訂閱者各收到一次影片，重新載入同一事件後零重送。未使用正式資料或連線發送訊息。

- 本機觀測追加唯讀 Catalog 健康檔取樣與 Docker 生命週期事件，涵蓋四帳號的 16 條串流、心跳新鮮度、儲存阻塞與人工介入旗標。健康檔取樣自約 06:20 HKT 開始，原有貼文觀測繼續覆蓋部署後的完整視窗。

- 核對本機貼文測試輪詢開關為 `0`。可靠性指南補充其同時影響個別帳號排程與重試，後續若須驗證降速，應單獨調整全體貼文清單請求的間隔。

- 四小時線上觀測：截至 05:48 HKT，首爾出口下四個帳號共記錄 191 次成功貼文輪詢，未觀察到貼文 API 空本文。個人頁曾有一次 JSON 解析失敗並自行恢復，其後四個帳號的失敗計數均為 0，Catalog 容器重啟數為 0。

- NAS 已準備 AMD64 候選映像 `verified-local-20261121`（`d70db0a05ea7`）。磁碟環境下舊批次測試在 15 秒內只完成 24/50 項，改用 Catalog 原有 tmpfs 模式後，NAS 122 項離線測試及兩組真 Chromium 測試全部通過。NAS 正式服務仍停，`latest` 維持 `870cbc038a53`。

- 在本機 Git 忽略的 `data/catalog-local/compose.yml` 保存 noVNC、空 cookies 與既有 Chromium profile 的重建設定。Compose 等價檢查確認僅兩個 bind 來源從暫存目錄移到本機資料目錄；24 小時觀測期間未切換正在運行的容器。

- 三小時線上觀測：同一首爾出口下新版共 143 次成功貼文輪詢，無貼文 API 空本文，帳號的最長成功間隔 370 秒。Catalog 與 VPN 健康、重啟數為 0，暫無新貼文封存樣本。

- 修正本機穩定性觀測的計時基準。初始觀測比 01:46:47 版部署早約 62 分鐘啟動，已安排唯讀程序在原觀測結束後接續，目標覆蓋部署後完整 24 小時。

- 在 Catalog 可靠性指南補上已實測的空本文診斷、隔離出口對照、VPN 切換與同一 Chromium profile 恢復流程，以及只在持續復發時才採用的限速對照。

- 新版兩小時驗證：約 95 次成功貼文查詢，無貼文清單 HTTP 200 空本文。@mxxxxxxxxxxxxs 03:47:00 有一次個人頁嵌入 JSON 解析失敗，未進入貼文 API，03:47:48 依舊有排程自行恢復。線上仍未見新發布封存樣本。

- 首爾出口下以暫存資料庫驗證一筆已發布公開影片的完整 Catalog 封存。前兩個 CDN 候選回 403，現有備援經 302 後下載成功。ffprobe 確認約 19.4 MB HEVC、88.43 秒，第二次封存重用同一檔案且無新 HTTP 請求。未改正式庫或發送 Telegram。

- 首小時驗證：新版於首爾出口運行約 62 分鐘，共 49 次成功貼文查詢、無新貼文空回應；各帳號最長成功間隔 324–347 秒。另有一次 Story 解析錯誤及一次轉發回應被拒；本段沒有新貼文入庫。

- 02:35 HKT 首爾出口下新版已觀測 40 次成功貼文查詢，約 49 分鐘內貼文無空回應。期間另有一筆 Story 解析失敗，不計入貼文空回應；觀測仍在進行。

- 以本機實際部署映像在無網路 Linux 容器完成 123 項 Catalog 測試，全部通過。真 Chromium 的 profile 重啟、匿名／登入隔離，以及空本文／正常 JSON／截斷傳輸的三組離線驗證均通過；Node 全套 406 項通過。

- 02:23 HKT 本機完整串流比對：四個帳號的貼文、Story、轉發和個人資料共 16 條串流，皆在 01:46 部署後成功更新，當時所有失敗計數為 0，游標均回首頁。本段沒有新的待封存資料和通知 outbox。

- 02:13 HKT 首爾出口下，01:46 上線版本已觀測到 23 次成功貼文輪詢，四帳號連續失敗為 0。該窗沒有新貼文封存紀錄，暫不能以真實新發布驗證下載與送達。

- 01:46 HKT 新版部署後四帳號各完成兩輪貼文查詢，部署後日誌未見失敗。較早 01:36 的唯讀快照曾記錄 @nxxxxxxxxi 一次暫時空回應，隨排程自行恢復；首爾期間尚非零錯誤，未啟動降速對照。

- 01:46 HKT Chromium 關閉修正版上線後，四個帳號首輪均成功更新 lastSuccess，沒有空回應；沿用首爾 VPN，不執行降速或減少帳號的實驗。

- 首爾出口恢復後觀測到至少 21 次成功貼文輪詢。01:46 HKT 本機套用 Chromium 正常關閉修正，同一 VPN／profile，四帳號暫無失敗，noVNC 握手成功。若空回應復發，優先固定出口及帳號數，比對全體貼文請求限速，再考慮縮減帳號。

- Catalog 關閉時先讓 browser worker 正常關閉 Chromium，再回收殘留程序群組；只在子程序退出、profile lease 仍持有且原鎖身分吻合時清理自己建立的 Singleton 連結。123 項測試中 120 通過、3 跳過，離線真 Chromium 強制退出後使用不同 hostname 重啟同一 profile 成功。

- 首爾出口已就緒後重新使用原 profile。修復舊 SingletonLock 後四個帳號皆完成貼文重試並清零，保留原 SQLite、cookies 匯入策略及 noVNC；這輪首次恢復無需建立新 profile，仍待多輪觀測。

- 同版 Chromium、全新匿名 profile、同帳號同期出口對照：設定 `al-tia.prod.surfshark.com` 的出口 `172.216.14.22` 回 HTTP 200、0 bytes，設定 `kr-seo.prod.surfshark.com` 的出口 `61.97.243.106` 回傳 20 筆貼文。正式本機切到首爾後 Chromium 被舊 VPN hostname 的 SingletonLock 擋住；確認 volume 無使用者並持有離線 lease 後備份三個殘留連結，同一 profile 正常重開。

- 01:06 HKT 本機部署貼文清單預載去重，保留同一 VPN 與 profile。首筆輪詢 @mxxxxxxx3 在 01:11:21 仍回 HTTP 200、實讀 0 bytes；同段 HAR 顯示 31 個貼文請求在本機被攔截、只有一次貼文 GET 取得 HTTP 回應。嵌入頁觀測移到同 VPN 的獨立唯讀容器。

- Catalog 在所有頁面導覽中攔截貼文清單預載；專門輪詢每次只放行自己的明確 GET。Chromium 隔離測試確認上游只收到一次 GET、正常 Cookie 仍存在、內部識別標記已移除。121 項測試中 118 通過、3 跳過。

- 嵌入頁單篇交叉驗證：@mxxxxxxx3 的 13 條影片均已在 Catalog 封存或首頁基線；@nxxxxxxxxi 的 13 條有 10 條在首頁基線，另核實一條未收錄影片的作者與 ID 相符，但發布日期為 2025-05-23。確認嵌入頁能在貼文清單受阻時取得個別影片，也確認首次出現的連結不能直接視為新發布。

- 啟動同一 VPN 的公開嵌入頁唯讀對照，每 20 分鐘比對四個帳號，記錄影片／相片連結數、新出現連結及 Catalog 後續收錄時間，不修改正式資料或通知。首次四個帳號均取得影片連結；測試仍未確認更新時效或相片覆蓋。

- 00:51 HKT 只更新本機 Catalog 映像，沿用 VPN 和 profile，取消貼文空回應立即重送；部署後首輪四帳號仍收到零位元組。唯讀探測同一 VPN 的公開嵌入頁：四帳號皆 HTTP 200、可辨識 8–13 條影片連結，但未找到相片連結，且與已封存最新 10 筆的重疊為 0–8。未設為正式替代來源。

- 貼文定期輪詢收到空本文後直接使用既有持久化退避，取消同一輪 1–3 秒內第二次查詢。保留其他查詢與手動單篇原有有限重試、貼文成功間隔和游標。Catalog 測試 121 項，118 通過、3 跳過。

- @mxxxxxxx3 在 00:42:29 成功後，00:48:03 下一輪正常貼文查詢又回傳 HTTP 200、實讀 0 bytes。同一出口曾恢復單次查詢，但 10 分鐘安靜期與背景請求攔截未能維持穩定。

- 同一薩格勒布 VPN 容器下，修正版安靜期擷取到 44 筆在 Chromium 被攔截的貼文請求，沒有貼文端點 HTTP 回應，31 筆帳號頁成功。錯峰後三帳號仍回空，@mxxxxxxx3 於 00:42:29 成功提交，同輪 HAR 實讀 483,312 bytes。開始延長唯讀觀測以驗證持續性。

- 第一輪固定出口的四個排定重試全部仍回空。00:28 HKT 本機套用貼文背景請求攔截修正版，沿用同一 VPN 容器、出口和 profile，重啟 Catalog Chromium，noVNC 可連線。重新排定 10 分鐘安靜期及四帳號 75 秒錯峰對照。120 項 Catalog 測試共 117 通過、3 跳過，另以隔離 Chromium 實測攔截和放行行為。NAS 已同步來源，容器維持停機。

- Catalog 的 Chromium 在 Story、轉發、個人資料與單篇查詢期間攔截頁面順帶發出的貼文清單請求。專門貼文輪詢保留既有流程。新增請求路由及匿名／登入切換回歸測試。

- 固定出口錯峰對照發現：即使貼文排程尚未恢復，Chromium 已記錄 31 筆貼文清單請求。其他內容查詢導覽帳號頁時也可能由 TikTok 頁面發起貼文請求，因此暫緩貼文排程未形成真正的端點安靜期。首筆錯峰重試仍回空。

- 本機貼文空回應再次影響四個帳號。保持薩格勒布出口及 Chromium profile，執行一次性固定出口對照：貼文暫停約 10 分鐘後按 75 秒錯峰重試，保存 SQLite 狀態變化。程式和正常輪詢設定維持原值。

- 本機 Catalog 從手動檢視恢復。VPN 由首爾切換至薩格勒布，新建 Chromium profile 並維持空 cookies 匯入；驗證出口、Chromium、noVNC 和四個帳號心跳後重新排程貼文失敗項目。

## 2026-11-20

- 對齊第二輪 HAR 的貼文與相鄰請求。三筆 Story 與頁面 eligibility 查詢均和貼文請求在數十毫秒內發起，playlist 也多次近乎同時；未找到所有空回應之前都出現的單一會話請求。HAR 暫缺同一端點的非空成功樣本，未確認相鄰請求與空回應有因果關係。

- 第二輪手動 Chromium HAR 在 Catalog 暫停期間捕捉到 6 筆由網頁腳本發起的貼文 API 請求，全部 HTTP 200、宣告 0 bytes、Chromium 實讀 0 bytes。五筆 TikTok 主文件均為 HTTP 200，證實本輪貼文空回應可在手動瀏覽重現。

- 比對本機手動 Chromium HAR 與 Catalog 日誌：手動擷取含 15 筆貼文清單 HTTP 200，但 HAR 的內容長度是擷取器固定填入的 0，無法確認手動回應本文。較早的 Catalog 貼文失敗則確認宣告 0 bytes、實讀 0 bytes、解碼為 0 字元。手動 HAR 另記錄一筆帳號頁 HTTP 403。

- 本機暫停 Catalog 查詢程序時也暫停了 Playwright 的網路請求放行。解除舊控制連線並保留 Chromium 後，瀏覽器可載入一般 HTTPS。手動擷取 HAR 記錄到 TikTok 主文件 HTTP 403，Catalog 繼續暫停。

- 本機首爾出口 23:35:58 HKT 生效後，23:42:50 第一筆貼文 HTTP 200 空回應復發，間隔 6 分 52 秒。複查時四條貼文及一條 Story 有失敗狀態，Catalog 心跳和 noVNC 握手正常，未見新 403。

- 本機貼文空回應後採用手動恢復流程：VPN 從薩格勒布切換至首爾並驗證新出口。原 profile 重建時 Chromium 啟動失敗，保留原 profile，改用全新 volume 及空 cookie 匯入重試；noVNC 已接到新 Chromium。

- 23:33 HKT 複查本機 Catalog：薩格勒布出口 23:12:57 生效，現行容器第一筆貼文空回應在 23:28:52，距出口切換約 16 分鐘。四條貼文均連敗 3 次，Story、轉發與個人資料目前無失敗紀錄；此次日誌未見新 403。

- 本機以暫時 Compose override 將 noVNC 接至 Catalog 自己的 Xvfb，使手動觀察與實際排程共用同一個 Chromium 視窗。已驗證 noVNC HTTP、Chromium CDP 和 VNC RFB 握手，保留 Catalog 專用空 cookies 匯入設定。

- 手動 Chromium 在 VPN 重啟後顯示 `ERR_CONNECTION_CLOSED`。確認 VPN healthy 後只重建 noVNC 容器，以同容器的獨立 Chromium 測試一般 HTTPS、TikTok 登入頁及公開個人頁，均取得 HTTP 200。持久 profile 的視窗仍待逐頁確認。

- 本機 VPN 改至 `al-tia.prod.surfshark.com` 後複查。OpenVPN 已連線、VPN healthy、noVNC HTTP 200。手動 Chromium 容器內的一般 HTTPS 和 TikTok 首頁、登入頁及公開個人頁均回傳 HTTP 200；Gluetun IP 資料來源標示出口為 Zagreb。

- 清除本機 Catalog Chromium 的 TikTok cookies，經暫時 Compose override 停用舊 cookies 匯入後立即重試。原先 Story、轉發及多數個人資料的網路錯誤已清除；後續四條匿名貼文查詢另回報 `TIKTOK_EMPTY_RESPONSE`。LIVE 使用原有 cookie 掛載。

- 以唯讀 Chromium CDP 事件監看本機 Catalog 實際重試 @axxxxxxm 個人資料。首爾 VPN 下 TikTok 主文件回傳 HTTP 403，Chromium 隨後回報 `ERR_HTTP_RESPONSE_CODE_FAILURE`；此案例確認為頁面導覽 HTTP 拒絕，非貼文 API 空回應。

- 本機 Telegram 再次無回覆時，暫停輪詢後使用無游標的 getUpdates 檢查，確認兩筆擁有者更新都低於已儲存的游標。保留設定備份，將游標對齊最早待收更新並重啟本機 Bot。

- 結束手動 Chromium 並以首爾 VPN 恢復本機 Catalog。將 Instagram、X、watchdog、封存匯出及 tunnel 暫時全切換至本機 Docker，確認 NAS 兩個相關專案無運行中容器。本機 IG 與 X worker healthy，但本機設定尚無這兩個平台的訂閱；Catalog 心跳正常、四個 TikTok 訂閱已載入，部分內容查詢仍有失敗紀錄。

- 本機 noVNC 斷線時 VPN 仍 healthy，手動 Chromium 容器已退出。原容器重啟再次失敗；確認 profile 無占用後備份殘留鎖並重建手動容器，驗證 noVNC 和容器內 TikTok 首頁的 HTTP 回應均為 200。

- 確認 GitHub Actions 最近四次 CI 均在 X 封存 ETA 測試失敗。Runner 在日期與時間之間輸出 U+2009 細空格，測試只接受一般空格。本機同一測試檔 19 項通過。

- 本機 TikTok VPN 改用 Surfshark 首爾 OpenVPN TCP。重新建立 VPN、解析器、LIVE 與手動 Chromium；Chromium 容器確認使用首爾出口，Catalog 在手動檢視期間暫停。

- 本機 TikTok Catalog 的 Story、轉發及個人資料查詢在 Chromium 導覽公開個人頁時出現 `ERR_HTTP_RESPONSE_CODE_FAILURE`，對外顯示 `TIKTOK_NETWORK_FAILED`。同一容器內未帶 cookies 的 HTTP 探測對 TikTok 首頁及公開個人頁均取得 HTTP 200 與非空內容。VPN 與 LIVE healthy，瀏覽器導覽失敗的確切 HTTP 狀態仍未取得。

- 追查切換至本機後 Telegram Bot 未回覆：確認兩端使用同一 Bot，本機輪詢心跳正常且無 webhook，但本機更新游標高於 NAS 停機游標，授權清單亦不同。已備份並將本機游標對齊 NAS 停機值，重啟本機 Bot，待新私聊指令驗證。

- 將 TikTok 執行環境切換至本機 Docker。停止 NAS 正式 TikTok 服務、共用 Telegram 相依服務及獨立錄影專案；本機啟動 VPN、解析器、LIVE、Catalog 和 Telegram 相依服務，使用本機設定及新瀏覽器 profiles。四個帳號已進入 LIVE 監看，Catalog 初期部分 Story 查詢遇到 `TIKTOK_NETWORK_FAILED`。

- 比對部署中的 TikTok 容器設定。舊本機 Catalog 為 ARM64、2 CPU、1536 MiB、開啟閒置凍結；NAS 為 AMD64、不限 CPU、約 5.64 GiB、停用閒置凍結。兩端 LIVE 映像 ID 亦不同。NAS 另有獨立 Compose 專案的 recorder，其參數與正式 LIVE worker 重疊兩個帳號，兩專案使用不同 VPN 容器；尚未確認是否影響查詢。

- 比對本機與 NAS 的 TikTok 服務。已核對的兩個 Dockerfile、Compose 設定，以及 NAS 容器內六個 LIVE／Catalog 模組與本機檔案指紋一致。兩邊的清單有相同四個帳號。本機除錯 worker 已停止，NAS LIVE healthy，Catalog 心跳正常但四條貼文及四條轉發查詢有失敗紀錄。

- 關閉 TikTok 貼文清單的每小時低頻測試，恢復正常輪詢、分頁與失敗重試排程。

- 21:51 HKT 唯讀複查 TikTok：VPN 與 LIVE worker healthy，四個目標均在檢查或監看，狀態快照未顯示錄影。@mxxxxxxxxxxxxs 的近期解析仍曾遇到 room enter HTTP 403 且未取得串流網址。Catalog unhealthy，近期貼文與轉發查詢回報 TIKTOK_EMPTY_RESPONSE，部分貼文回應為 HTTP 200、本文 0 bytes。

- 20:52 HKT 依使用者要求重連 TikTok VPN，核實公網出口 IP 已更換。依實際命名空間檢查，VPN 重啟後三個相依服務仍留在舊網路，重新啟動 LIVE worker、解析器及 catalog 後已全部確認接上新網路。VPN healthy。

- 追查 @mxxxxxxxxxxxxs LIVE 告警：NAS resolver 在 20:34–20:49 HKT 的最近十筆查詢均無串流候選，其中五次觀測到 room enter HTTP 403。這確認串流來源取得失敗，未確認 403 的上游原因或是否為 CAPTCHA。

- 唯讀核對 @mxxxxxxxxxxxxs 的 LIVE 告警：tiktok-watch 容器 healthy、重啟 0 次，帳號狀態為「檢查／錄影異常，重試中」。告警沒有底層錯誤分類，未確認直播狀態、是否漏錄或與 catalog CAPTCHA 有關。

- 19:42 HKT 複查 Telegram CAPTCHA 告警：四條 Story、四條轉發、三條個人資料目前為 `TIKTOK_CAPTCHA_REQUIRED`，@nxxxxxxxxi 個人資料仍無失敗。四條匿名貼文維持 `TIKTOK_EMPTY_RESPONSE`，尚無證據將較早的空回應歸因於這波 CAPTCHA。

- 19:38 HKT 複查 TikTok 每小時輪詢測試：四個目標各完成三次測試輪詢，最後成功均仍停在部署前，最新錯誤皆為 `TIKTOK_EMPTY_RESPONSE`。catalog unhealthy、重啟 0 次，下一輪排在 20:06–20:12。

- NAS 啟用 TikTok 貼文清單低頻測試。每帳號輪詢、分頁續查及失敗重試至少相隔 3,600 秒，停用同一次貼文清單查詢的立即重試。Story、轉發、個人資料及手動單篇下載沿用原排程。Compose 可設 `TIKTOK_CATALOG_POST_POLL_TEST_SECONDS=0` 恢復原排程。NAS 映像 `870cbc038a53`，只替換 catalog 容器。TikTok 測試 91 項通過。

- 16:59:57 HKT 唯讀複查：四條貼文串流在 16:50–16:53 曾成功，隨後均再次出現空回應，連敗 1–3 次；catalog healthy、重啟 0 次。

- NAS 貼文恢復追蹤：16:46 HKT 四條貼文串流均已清零且無容器重啟。@nxxxxxxxxi 與另一條串流在第 9 次空回應後約 32 分鐘、即各自排定重試時間恢復。另兩條最後一筆失敗至已確認成功相隔約 47 分鐘，首次成功時間因最新成功欄位會覆寫而未能確定。無證據顯示 32 分鐘是上游解除限制的固定時間。

- 唯讀比對 TikTok 貼文連續失敗與部署。11/19 23:22–23:32 已有密集空本文，早於匿名部署。11/20 10:56 啟動的同一映像未重啟，14:05–14:08 四條貼文相繼回空，16:35 兩條自行恢復；@nxxxxxxxxi 最後成功 14:02:28，已連敗 9 次，16:14:46 仍回空。四條串流均為首頁游標、無回補，指數退避在近期變更前已存在。匿名切換對失敗率的影響仍未有同時對照證據。

- 補查 TikTok 免登入監看候選，記錄 RSS.app、RSSHub、Apify Clockworks 與 tiktok-dlp 的資料來源、通知及封存限制。見 [TikTok 貼文監看研究](docs/tiktok-post-monitoring-research-20261120.md)。

- 調查 TikTok 公開貼文監看。Display API 需要目標帳號授權，Research API 新影片索引最長可延遲 48 小時。以 `@nxxxxxxxxi` 的既有 NAS 觀測為基礎，記錄匿名來源的限制、回補方式與驗收指標。見 [TikTok 貼文監看研究](docs/tiktok-post-monitoring-research-20261120.md)。

- NAS 的 TikTok LIVE 瀏覽器解析健康端點正常，實測 `@tiktok` 透過瀏覽器網路請求取得 1 個串流候選網址。此次驗證涵蓋解析，未測試播放或錄影。

- 移除 X／Twitter 指定日期回補按鈕及日期範圍指令入口，保留一鍵完整歷史封存。

- 修正匯出將 Unicode 等價日文路徑及空白 caption.txt 誤報為缺失；Instagram 舊封存完成判斷改依掃描、媒體與說明狀態。

- 調查 NAS 匯出缺失：Instagram 28 項媒體為 NFC／NFD 等價路徑誤報，4 項為原始說明空白且雜湊相符的 caption.txt 誤報；歷史按鈕另受 monitorOnly 與缺少 historyAt 影響。

- 匿名公開貼文已部署並完成受控重啟與 Cookie 隔離測試；後續仍有 HTTP 200 零位元組及限流，容器運行正常但貼文取得尚不可靠。測試、備份、版本與限制見 docs/tiktok-anonymous-observation-20261120.md。

- NAS 匿名擴大測試 @nxxxxxxxxi：三個獨立空 Cookie context（原生、正式 guard、原生重測）皆由網頁取得有效清單，catalog provider 各取得 20 筆。第四個獨立匿名 context 加正式 guard，第一／二頁各 20 筆、交集 0、游標推進。未使用登入 Cookie、未寫正式資料庫；先前逾時未重現，仍未證實登入狀態為唯一原因或長期穩定。

- NAS 隔離對照：以相同 catalog provider、guard 與 post_response 流程測試匿名及複製現有登入 Cookie 的暫存 Chromium，兩者皆 TimeoutError；原工作階段未修改。此測試未記錄逾時細部階段，不能證明 Cookie 為唯一原因，亦不能與先前網頁原生清單成功等同。

- NAS 獨立匿名 Chromium（初始 Cookie 0）測試 @nxxxxxxxxi：網頁原生 post/item_list 回應 HTTP 200、statusCode 0、19 筆；未見 Something went wrong，DOM 影片連結仍為 0。@tiktok 未觀察到清單回應，結果不確定。僅證實匿名瀏覽器單次清單取得成功，未改正式 catalog。

- Instagram、X、TikTok 完成歷史封存後，Telegram 帳號選單會移除一鍵回補按鈕，並在訊息顯示已封存。

- NAS 同一 VPN 出口匿名測試：yt-dlp 2026.10.26 查詢故障帳號與公開對照均回報 unable to extract；先前 tt-dlp 首頁查詢亦未成功。未更換正式工具。

- Telegram 手動下載支援 Instagram、X、TikTok 貼文與直播共用進度通知，整批交付後自動刪除。

## 2026-11-19

- Telegram 手動下載 Instagram 連結時，入列通知不附返回按鈕；多連結共用進度訊息，整批處理完畢後自動刪除。

- Telegram 接受 TikTok LIVE 分享短連結與直播網址，可單次錄影並回傳給提出要求的使用者；同一帳號共用錄影，離線時回覆結果。

- TikTok 監看媒體附說明，IG 精選與 LIVE 多段錄影使用相簿，直播各段保留顯示比例及封面。

- IG 與 TikTok 新增訂閱預設監看新內容，帳號選單可申請歷史回補。

- Telegram 一般使用者固定接收媒體、停用每日摘要。

- 23:22–23:30 HKT 在正式 catalog 原 Chromium／VPN 工作階段被動觀察四個個人頁面。排定重試前 25 筆網站腳本貼文清單回應中，24 筆 HTTP 200、本文 0 bytes，1 筆含 19 個項目。23:30–23:32 四條 catalog 重試均為 HTTP 200、實讀 0 bytes。樣本未見明確 CAPTCHA；現有讀取防護仍啟用，未確定上游成因。
- TikTok 單帳號匯出沿用 catalog 的狀態／username 索引，在 SQL 篩選歷史名稱並保留資料列順序與非 ready 資料夾。NAS 記憶體快照四個帳號共 2,972 筆逐筆比對一致，中位讀取及 JSON 處理由 144 ms 降至 33 ms。13:53 HKT 零長度回應後，四條貼文串流均在 363 秒內有成功紀錄；故障後第 23 秒樣本有一條貼文串流失敗，第 83 秒樣本四條失敗計數已全部歸零。
- 正式 NAS 診斷映像在 13:40 HKT 啟動，13:56 已捕捉首筆自然貼文失敗：HTTP 200、application/json、宣告長度 0、Chromium 實讀 0 bytes、provider 收到 0 字元。空本文在瀏覽器可見的 HTTP 回應層已存在；目前無法識別是哪個上游節點產生。當次核對四條貼文均已成功輪詢過，容器 healthy、RestartCount=0。
- 貼文 HTTP 空回應診斷：只在 /api/post/item_list/ 讀取失敗或最終空回應時附加隨機識別碼、狀態、白名單 MIME、宣告與 Chromium 實讀長度、provider 字元數或讀取錯誤類型。缺少長度保留 null，正文及 URL 不加入診斷。正式基底 8281505aa598 的獨立診斷映像 404e0f0c833a 已通過斷網真 Chromium 空本文／JSON／截斷傳輸實測。
- 過夜日誌交叉核對：57 次空回應全部來自貼文，四個目標分別佔 12、13、16、16 次；最長異常亦涉及全部四個目標。兩筆 ERR_INSUFFICIENT_RESOURCES 相隔約兩秒，對應同一次後續瀏覽器失聯；31 次失聯中僅一次在前五分鐘有此錯誤。
- NAS catalog 映像 8281505aa598 在 13 小時 45 分鐘內有四段 unhealthy，均自行恢復。最長一段為 04:18–04:48 HKT，該段連同前兩分鐘的 15 次輪詢失敗全為 post HTTP 200 空白回應，樣本中貼文距上次成功最長 36 分 31 秒。其餘時段涉及導航或請求逾時、瀏覽器失聯及 JSON 解碼失敗。兩次 Chromium ERR_INSUFFICIENT_RESOURCES 的具體資源仍未確定。

## 2026-11-18

- 修正 TikTok catalog 的 SQLite 鎖競爭。正式 NAS 曾因慢讀交易使兩次 commit 失敗而退出。BUSY／LOCKED 現在 rollback 後可取消退避；頁面提交失敗保留原 cursor，手動工作、修復及重新整理保留重試預算。受控停止不會消耗業務重試，取消的 future 不會令清理再次失敗。
- 清除 browser worker 結束後仍持有 IPC pipe 的子程序；reader 與 login 共用 profile 排他鎖。heartbeat 寫入失敗會安全停止並回報非零狀態，診斷保留例外分類與位置。storageBlocked 納入健康檢查與去識別化觀測。
- Chromium HTTP cache 曾在 256 MiB 的 /tmp 內佔用約 221 MB。普通 transport 改用既有的兩個 32 MiB profile cache 掛載；獨立執行保留暫存快取。catalog 停止預算從 45 秒改為 2 分鐘，以容納既有 60 秒 ffprobe 等待與瀏覽器清理。
- 增加唯讀 Compose／CPU quota preflight、阻止 catalog 使用不相容的 --no-deps。排除約 19.9 GiB 的 NAS 匯入副本，實測既有 legacy builder 重用 apt、pip 及 Playwright 快取。
- 本機 Python 共 201 項（198 通過、3 跳過），Node 398 項通過。原容器 exited(0) 的停止來源仍未知。歷次故障注入、部署、資料核對與剩餘限制見 docs/tiktok-catalog-reliability.md。

## 2026-11-17

- 更新 todo.md：保留 viewer／追蹤關係監控需求，新增 TikTok／X 安全錯誤診斷、Docker 歷史事件、跨平台進度與資源觀測、Telegram 400 及 tunnel 待查項目，整理已完成調查與舊 bridge 停用結果；依使用者要求將原被忽略的 todo.md 納入版本控制。

- 14:56–14:57 HKT 即時唯讀健康核查：TikTok 最近一小時 10 筆查詢失敗、部分串流重複，當下 16 串流連敗皆為 0、pending=0；X 待辦 256→248、保存 8695→8703，查詢 failures=0；IG activeIssues=0 且有近期成功查詢，Telegram pollOk/telegramOk/deliveryReady=true、pending=0。現存核心容器 RestartCount 均為 0；X／Telegram 近期建立時間對應既有 ETA 修正部署，未見反覆崩潰證據。未改動服務。

- 修正 X 封存 ETA 隨查看時間漂移：完成時間以最新進度時間計算，沒有新進度時保持固定；預測時間已過或超過五分鐘未更新時顯示無法估算。新增固定／更新／陳舊進度及預測過期回歸測試，先確認兩項測試失敗再修正；398 項 Node 測試通過，程式審查通過。仍使用整段任務平均篇數耗時，不代表下載加速。 已同步 NAS（基底 bb7e581 加未提交修正），來源 SHA-256 a167af6e007c；Compose 驗證通過，僅重啟 ig-telegram／x-watch，X 恢復 running、pending 1197→1186，兩端既有修改保留。

- X 下載／完成時間唯讀診斷：NAS `bb7e581` 的 x-watch healthy，mxxxxxxxxxxxxxi 封存進度 7694→7719／8951，待辦無重試紀錄、failed=0，共享並行上限 3。確認 ETA 使用自封存開始的平均篇數耗時，且以每次查看的 now 加上剩餘時間；固定進度重播時，60 秒後顯示完成時間亦延後 60 秒。按 manifest mtime 統計，截至約 14:02 HKT，最近／前一個半小時為 455／749 篇、550／928 件媒體、435／870 MB；這是保存產物統計，非網路頻寬量測。較早／較新各 50 篇媒體抽樣分別約 12／62 MB，篇數不等於下載工作量；尚不能歸因 CDN 限速或 NAS 磁碟。未修改程式或重啟服務。

- 依使用者要求停止 NAS 舊 x-archive-bridge，將容器 restart policy 由 unless-stopped 改為 no；13:49:17 HKT 已確認 exited、running=false、restart=no。保留容器及既有資料，未改動其他服務；日後以舊 Compose 重建仍可能套回原重啟設定。

- 完成全 NAS 41 個容器唯讀錯誤調查：19 個運行中僅舊 x-archive-bridge unhealthy，確認主機狀態目錄消失、容器仍持有 deleted lock，SQLite 無法開啟後 worker 結束但 HTTP 存活；另區分 TikTok browser、Telegram 400、IG 已解除錯誤、tunnel／停止訊號。使用者確認剩餘 TikTok repost 為來源端不可存取。未修復或重啟服務，詳見 docs/nas-container-errors-research-20261117.md。

- 完成 NAS TikTok catalog 唯讀穩定性調查：合併 2259 個跨平台每分鐘樣本，辨識 74 段應用健康異常及 74 次觀測恢復（非精確 Docker 紅燈次數），附完整時間表及比較。既有備份 13/16 串流為 browser transport 連敗；核實實際資源上限與範本不同、Docker 歷史事件僅餘 256 筆，未修改或重啟服務。詳見 docs/tiktok-stability-research-20261117.md。

## 2026-11-16

- 提交既有 NAS I/O 調整：Chromium 暫存快取改用有上限 tmpfs，TikTok VPN Docker 健康檢查改為 30 秒，新增校正後的唯讀 I/O 量測工具及對照紀錄；4 項量測工具測試與 Python 審查通過。全部剩餘修改提交前，396 項 Node、10 項 TikTok worker 測試通過，npm audit 0 漏洞；NAS 程式與設定雜湊一致、Compose config 通過。

- NAS 下載加速後短測：182.7 秒保存 124 件／33900974 bytes，對照修改前 20 分鐘 18 件／4707163 bytes；共享並行維持 3。IG／Telegram／X／TikTok catalog 皆 healthy，Telegram pending=0、X pending=[0,0,0]、TikTok pending=0／unresolved=1。樣本長度與負載不同，不宣稱固定加速倍數；詳見 docs/media-download-before-after.md。

- 下載加速修正已提交並部署 NAS `9e2904d`（RED `b10dbf8`）：本機 396 項 Node 測試、NAS 隔離無網路容器 52 項相關測試全通過；npm audit 0 漏洞，兩輪程式審查通過。NAS Git 快進同步，既有修改保留，Compose config 通過，僅重啟 ig-telegram／ig-watch；X／TikTok 透過共享背壓摘要取得修正。部署前 20 分鐘保存 18 件／4707163 bytes，30 秒磁碟寫入約 3155 KiB/s、write await 約 25.6 ms；部署後實測另記比較文件。

- 修復下載吞吐：背壓不再反覆使用舊 startup／idle checkpoint，保留持續 event-loop 壓力保護；IG 封存派工不等待逐件 1000 ms 保存計時器，批次結束仍等待耐久 checkpoint；待辦每約 5 秒再處理，維持原有 Instagram 查詢頻率。媒體與 caption 失敗保存 60 秒重試期限，保留 TikTok 持續下載機制及共享背壓。

- 完成媒體下載部署前後比較，詳見 docs/media-download-before-after.md：核對 NAS 部署前來源備份及 observer。TikTok 部署前約一小時 pending 固定 653，部署後約一小時 624→294，12:19:50 首次為 0；更正不能依並行 3→1 推論所有平台實際變慢。IG／X 缺少部署前下載計數，僅能確認機制差異，不能量化降速比例。

- 跨平台下載診斷：X 與 TikTok 內容封存同樣讀取共享背壓，當下並行上限為 1；X 工作迴圈預設 5 秒，TikTok 使用可持續補入工作的 coordinator，沒有 IG 同樣約五分鐘才再跑封存的排程。兩者未使用 IG catalog 的 ArchiveProgress 每件等待；NAS X 三個帳號 pending=0，TikTok pending=0、unresolved=1。IG 手動下載與 TikTok LIVE 錄影未接入此背壓；未量測其實際吞吐，不能推論完全不受共享 NAS 資源影響。

- 補查 Git 部署紀錄：41a1b44 的 docs/nas-performance-baseline.md 記載 5cbc047 已於 2026-11-16 10:24–10:28 HKT 上線。該提交把 IG 固定並行 3 改為背壓控制 1–3，並加入 ArchiveProgress 預設 1000 ms 的合併等待；catalog 每件 await 完成才繼續，並行 1 時無法有效合併。這是程式層級的減速因素，首次實際觸發仍無歷史切換紀錄。

- Instagram 慢速時間線：15 秒封存批次於 2026-11-14 23:41 香港時間的 ba4ac1f 加入（當時並行 3）；可降至並行 1 的預設背壓於 2026-11-16 10:08 的 5cbc047 加入。NAS 現存容器日誌從 11-16 18:13 起，18:15–18:20 已呈現約 5 分鐘完成 5 件；無法由現存資料確定首次降速或降至並行 1 的精確時間。

- Instagram 下載診斷：NAS 背壓狀態為 downloadConcurrency=1；歷史封存每輪下載預算 15 秒，輪詢約 5 分鐘。UTC 13:31–13:57 待辦由 1978 降至 1960（約 41 件／小時），最近圖片從開始至保存約 2.8–4.3 秒，包含網路、磁碟同步與狀態保存，尚未拆分耗時。確認為低背景處理吞吐；未更改執行設定。

- TikTok LIVE 影片改為 `🎥 TikTok LIVE recording` 加檔名，新增錄影採參考專案 `TK_帳號_YYYY.MM.DD_HH-mm-ss.mp4`（日本時間）命名；不再額外傳送錄影完成文字。
- 錄影開始通知以每段錄影保存 Telegram message ID；錄影停止且轉檔工作保存後自動刪除（轉檔失敗亦清理），支援重啟重試及先收到清理事件，避免誤刪下一段通知。
- LIVE 影片傳送實際顯示尺寸、長度與等比例 JPEG 縮圖／封面；保留原影片。
- 恢復收到串流資料時清除中斷警告，涵蓋同一段錄影重新連線。
- NAS 確認 mxxxxxxxxxxxxs 香港時間 18:31:01 開始的錄影長 581.932 秒（約 18:40:43 結束），18:43:47 同 room ID 再次錄影；原影片 640×1280。歷史事件送達後刪除，無法由現存資料還原當時全部通知文字或判斷中斷原因。
- 驗證：391 項 Node 測試、15 項 TikTok 傳送測試及 10 項 Python worker 測試。
- NAS 已部署至基底 `c3ddf2b` 加本次未提交修正；容器內程式雜湊與本機一致，`ig-telegram`／`tiktok-watch` 均 healthy，Compose config 通過、啟動日誌無錯誤。實際 18:31 錄影的容器內 probe 回傳 640×1280、582 秒，等比例 JPEG 產生成功（7127 bytes）；尚未目視驗證下一段新錄影在 Telegram 的實際顯示。
