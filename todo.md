# 待辦事項

## 功能

- [~] 建立媒體 viewer。
- [~] 監控 follower／following 變化。

## 穩定性調查（2026-11-17）

- [ ] TikTok catalog：補上安全錯誤分類碼、帳號／內容類型、查詢耗時、browser 子程序退出狀態及 generation，定位重複查詢失敗的原因；日誌不得包含憑證、私人 URL 或回應內容。
- [ ] X watch：保留 fatal 的安全例外類型、程式位置與檔案錯誤碼，避免只留下 X_OPERATION_FAILED；分開統計 HTTP 404／429／5xx、下載錯誤及程序退出。
- [ ] 持久化 Docker 健康切換、start／die／restart／oom 事件，保留容器 ID、服務及部署版本，區分部署與異常重啟。
- [ ] 同步記錄查詢新鮮度、下載佇列／完成數、Telegram 派送狀態及 NAS CPU／記憶體／磁碟等待，連續觀測 24–48 小時；有明確證據後才做單一變因測試。
- [ ] Telegram：針對 API 400 保存安全分類及對應工作識別，確認是否影響最終派送，不記錄訊息內容或收件者私人資料。
- [ ] 檢查其他專案 cloudflared tunnel 的 origin connection refused，確認已停止後端的路由是否仍需保留。

## Redis 效能評估（2026-11-21）

- [ ] 在 NAS 量測封存匯出預覽的檔案掃描耗時（p50／p95）及同帳號短時間內的重複預覽頻率。每次預覽目前都會重新收集檔案清單。見 [匯出預覽](export_service/server.py#L134)。
- [ ] 若掃描耗時明顯且重複預覽頻繁，先測試短效程序內快取，只存檔案數、總容量及缺失數等摘要，並比較命中率和預覽延遲。正式打包仍須重新建立快照。見 [匯出打包](export_service/server.py#L262)。
- [ ] 若多個程序需要共用預覽摘要，再評估 Redis。比較跨程序快取的延遲改善、記憶體用量及維運成本，並確認 Redis 無法連線時仍可即時掃描。
- [ ] 用現有瀏覽器查詢及媒體下載指標定位平台輪詢的耗時，並量測 SQLite 查詢及鎖等待後再決定是否需要調整資料庫。

此次評估依據程式碼，SSH 連線中斷，尚未取得 NAS 實測數據。

## 已確認事項

- [x] 完成 NAS 41 個容器的唯讀錯誤調查（歷史調查紀錄見 `CHANGELOG.md` 2026-11-17 條目）。
- [x] 停止舊 x-archive-bridge，設為 restart=no；保留容器及資料。日後重建舊 Compose 時仍須留意原有重啟設定。
- [x] 使用者以 Chrome 確認 mxxxxxxxxxxxxs 的 1 筆 repost 影片在 TikTok 端也無法存取；列為來源端問題，系統待補查標記尚未調整。
- [x] 14:56–14:57 HKT 核查：TikTok 最近一小時 10 筆查詢失敗涉及多個帳號，並非上述 repost；當下皆恢復、pending=0。X 待辦 256→248，IG 有近期成功查詢，Telegram pending=0；未見持續停滯或反覆崩潰證據。這是當次快照，不能取代持續觀測。

現行 TikTok catalog 維護與排障見 [TikTok Catalog 可靠性與排障指南](docs/operations/tiktok-catalog.md)（2026-11-17 單次事件報告已於文件整理時清理，摘要保留於 `CHANGELOG.md`）。

## 監控 NAS 上的專案容器

- [x] 獨立看門狗（`social-media-stalker-watchdog`）支援直接監測各服務健康檔與 HTTP 健康端點，並可選讀取主機端唯讀 Compose 狀態快照（`WATCHDOG_CONTAINER_STATUS_FILE`，Docker socket 維持留在主機端）。
- [ ] 維護應常駐的服務清單。只有啟用時才納入 `archive-export` 與 `archive-tunnel`。排除臨時使用的 `tiktok-login`，並允許在維護期間暫停個別服務的告警。
- [ ] 區分容器退出、消失或反覆重啟，以及容器仍在運行但 Docker 回報 `unhealthy`。部署或短暫故障先給約兩分鐘緩衝，異常持續才透過現有 Telegram 告警路徑通知一次。先前已發出告警的服務恢復後，再通知一次。
- [ ] 對已有健康檢查的服務直接採用 Docker 健康狀態。對 Telegram Bot API、TikTok Browser Resolver 與啟用中的 `archive-tunnel`，先確認映像是否已有可用探測，再補上缺少的服務探測。
- [ ] 由 NAS 的獨立通知檢查 `social-media-stalker-watchdog` 本身與排程是否仍在運作。各服務與 Docker 繼續負責重試及重啟。
- [ ] 驗證容器退出、持續 `unhealthy`、短暫重啟、故障恢復、維護暫停及選用服務未啟用時的告警行為。

## Instagram 與 X 封存增強（2026-12-03）

> 設計思路參考自授權參考專案架構（`SocialArchiveCore`），已整合至本專案既有架構內並維持 fail-closed 解析與唯讀防護不變量。

- [x] **Instagram 獨立 Reels 分頁自動掃描**：補齊目前獨立 Reels 分頁不在自動掃描範圍的限制（見 [catalog-api.mjs](src/instagram/catalog-api.mjs) 與 [docs/operations/instagram.md](docs/operations/instagram.md)）。分離首頁與後續分頁查詢參數，納入嚴格 schema 驗證、cursor／media 去重、page budget 上限與 `network-guard.mjs` 唯讀允許清單檢查。
- [x] **Instagram 頭像版本追蹤與去重**：封存帳號高畫質頭像並記錄歷史變更。優先以 `profile_pic_id` 作為版本識別；若來源缺漏則改以 `uid` 與剝離輪換簽章參數後的 CDN 路徑雜湊值（SHA-256）去重，並驗證 `.cdninstagram.com`／`.fbcdn.net` 主機白名單。
- [x] **X／Twitter 過濾內嵌貼文避免污染分頁**：檢視 [x_archive.py](x_worker/x_archive.py) 解析 `twscrape` 回應的流程，僅將 `TimelineTweet` 主貼文 ID 納入搜尋結果與分頁邊界，避免內嵌的 quote／parent 貼文誤算為該頁結果。
- [x] **X／Twitter 舊封存純補抓圖片 ALT（防倒退）**：針對歷史已封存但缺 `altText` 的舊貼文提供僅補查 metadata、不重新下載圖片的補抓機制，核對貼文身分與本機檔案完整性後寫回；若 API 重查省略 ALT，絕不覆蓋先前已保存的有效 ALT。
- [x] **X／Twitter 重匯 Cookie／重啟保留端點冷卻**：檢視 [x_history_worker.py](x_worker/x_history_worker.py) 與帳號池管理流程，確認重新匯入 Cookie 或子程序重啟時，仍保留 `accounts.db` 既有的各端點 rate-limit 鎖，避免誤解鎖立即再觸發 429。

> 暫緩不列待辦：**Instagram 跨重啟持久化請求限速窗口**目前暫不實作，待實際遇到頻繁 429 或 `checkpoint_required` 等風控問題時再評估導入。
