# Changelog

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

## 2026-12-05｜Archive Viewer 貼文頁快速排序與多維度排序

- **後端多維度與確定性排序（`viewer/catalog_index.py`）**：`/api/posts` 的 `sort` 參數由原本 3 種擴充至 8 種雙向排序——發布時間（`published_desc`／`published_asc`）、檔案時間（`file_desc`／`file_asc`）、檔案大小（`size_desc`／`size_asc`）與媒體數量（`media_desc`／`media_asc`）；於索引建置期預計算 `total_size` 與 `media_count`，缺失時間與無媒體檔案在大小排序中統一排在最後，並補齊次要排序鍵與無 `None` 比較風險，確保分頁穩定。
- **前端主畫面快速排序與方向切換（`viewer/web/`）**：在 Instagram、X 與 TikTok 帳號封存頁的主工具列直接新增排序下拉選單與一鍵升降冪反轉按鈕，免開篩選抽屜即可即時切換，並與篩選抽屜、條件標籤及網址 `?sort=` 參數雙向同步；非法 `sort` 查詢值自動回退預設值。
- **測試與文件**：於 `test/python/test_viewer_index.py`、`test/python/test_viewer_integration.py`、`test/node/viewer-frontend-core.test.mjs` 與 `test/node/viewer-e2e-smoke.test.mjs` 補齊單元、HTTP 與桌機／手機雙視口瀏覽器 E2E 驗證，並同步更新 `docs/architecture/archive-viewer.md`。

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
