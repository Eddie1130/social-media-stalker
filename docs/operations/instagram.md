# Instagram 操作與封存細節

[返回 README](../../README.md) · [文件索引](../README.md) · [Telegram 控制與操作](telegram.md)

本文件說明 Instagram 監控與封存（`ig-watch`、`ig-check`、`ig-login`）的運作管線、目錄佈局與舊版遷移、手動連結下載、`checkpoint_required` 暫停與解除，以及每日追蹤關係快照。

> 跨平台的 Telegram 私人選單、白名單授權、每日摘要與 Local Bot API 遷移細節，請參閱 [Telegram 控制與操作指南](telegram.md)；通知文案排版與圖片／影片比例規範見 [全平台 Telegram 內容通知格式總覽](../architecture/telegram-message-formats.md)。

---

## 一、運作管線與網路唯讀防護

`ig-watch` 由監督程序（`src/instagram/watch-supervisor.mjs`）啟動並監管主工作程序（`src/instagram/watch-media.mjs`）。所有背景監控、手動連結下載與追蹤關係查詢**共用同一個持久 Chromium Profile（`data/profile/`）並循序執行**，避免同時開啟多個瀏覽器鎖死 Profile。每筆請求皆經 `src/instagram/network-guard.mjs` 唯讀允許清單把關，明確阻擋已知的 Story seen／read mutation。

```mermaid
flowchart TB
    Sup["watch-supervisor.mjs<br/>監控心跳、逾時與退避重啟"] -->|"spawn"| Main["watch-media.mjs<br/>多帳號排程＋I/O 背壓控流"]
    Main -->|"高優先權：於安全邊界插隊"| Manual["手動連結下載（manual-jobs.mjs）<br/>Post／Reel／Story／Highlight＋FFmpeg DASH 合併"]
    Main -->|"依 IG_CHECK_INTERVAL_SECONDS"| Story["Story 輪詢（fetch-story.mjs）"]
    Main -->|"依 IG_POSTS / HIGHLIGHTS 間隔"| Catalog["貼文與精選 GraphQL 掃描（catalog-watch.mjs）"]
    Main -->|"每輪完成後約 24 小時"| Rel["追蹤關係分頁掃描（ig-relationships.mjs）"]

    Manual & Story & Catalog & Rel -->|"循序共用單一 Profile"| Guard["network-guard.mjs<br/>唯讀白名單＋阻擋 Story seen／read"]
    Guard -->|"寫入媒體與 manifest"| Archive["downloads/instagram/<br/>與 downloads/relationships/instagram.sqlite3"]
    Main -->|"寫入待配送事件與健康檔"| State["data/watch/"]
```

---

## 二、封存目錄結構與命名規則

Docker 預設將主機 `IG_DOWNLOAD_DIR`（預設 `./downloads`）掛載至容器 `/downloads`。

```text
downloads/
  instagram/
    alice/
      stories/20261016_013000_JST_123456.mp4
      posts/00001_20261016_013000_JST/
        01.jpg
        02.mp4
        caption.txt
      highlight/01_旅行/
        001_20261016_013000_JST.jpg
      avatar/
        00001_20261203_220000_JST_345678901234.jpg
        history.json
    manual/<username>/<post|story|highlight>/<content-id>/
      001_<media-id>.jpg
      002_<media-id>.mp4
      manifest.json
  relationships/
    instagram.sqlite3
```

- **檔名時間與格式**：檔名採用發佈時間的 JST（Story 無發佈時間時退回偵測時間）。圖片保留實際副檔名（`.jpg`、`.png`、`.webp`）。
- **編號與文案更新**：貼文與精選編號在首次發現時建立並持久保存；既有精選資料夾維持原本名稱。文案編輯會更新 `caption.txt`，不重送媒體。
- **首次靜默基準**：新訂閱帳號首次貼文、獨立 Reels、頭像與精選掃描會安靜下載可存取的歷史內容，不逐篇發送通知；之後的新發現才送出通知（頭像採靜默歷史封存）。加入訂閱當下仍存活的 Story 則可立即通知。
- **獨立 Reels 分頁自動掃描**：透過分離的首頁（`PolarisProfileReelsTabContentQuery`）與分頁（`PolarisProfileReelsTabContentQuery_connection`）唯讀 GraphQL 查詢掃描 Reels 分頁，並經 `network-guard.mjs` 白名單、嚴格 schema 驗證、cursor／media 去重與 `REELS_MAX_PAGES`（120 頁）上限保護；若 Reel 已由主格貼文封存則自動共用 ID 去重不重複下載或通知，僅獨立 Reels 分頁獨有項目會自動補齊並封存。Telegram 選單的「歷史內容已封存」狀態會即時核對 Posts、Reels、Highlights 全量歷史完成標記（`historyCompleted`）、頭像基準及零待下載／零失敗，不再因舊快取誤隱藏回補按鈕。
- **頭像版本追蹤與去重**：定期透過唯讀 `PolarisProfilePageContentQuery` 取得最高畫質頭像（驗證 `.cdninstagram.com`／`.fbcdn.net` 主機白名單），優先以 `profile_pic_id` 作為版本識別；若來源缺漏則改以 `uid` 與剝離輪換簽章參數後的 CDN 路徑雜湊值（SHA-256）去重，並將變更與回退紀錄原子寫入 `avatar/history.json`（同步納入 ZIP 封存匯出）。
- **永久保留**：內容在 Instagram 上遭刪除或過期後，本機已保存的檔案不會自動刪除；反之，若手動刪除已標記成功的檔案，系統也不會自動補回。
- **輪播相簿傳送**：新貼文輪播會依原始順序打包為 Telegram 相簿（每組最多 10 件），僅第 1 組附帶文案。啟用 Local Bot API 且整組已封存時，直接傳送封存檔。Story 與 Highlight 維持逐則通知。

### 排程、隔離與背壓

- **循序與帳號隔離**：帳號輪巡為循序執行，帳號間預設間隔 2 秒。每個帳號有獨立的重試退避、下載佇列、編號與基準狀態；單一帳號查詢失敗或歷史檔受損不會影響其他帳號，且受損歷史絕不會以空狀態覆寫（每 5 分鐘重試並反映於健康檔）。
- **歷史續抓與最新頁優先**：基準完成後，每次貼文間隔都會優先檢查最新一頁貼文，同時保留歷史分頁 checkpoint 繼續補齊。
- **並行與背壓**：各帳號下載佇列使用有界並行（預設 3，受 `ARCHIVE_PRESSURE_ENABLED=1` 背壓調控，NAS I/O 忙碌時自動降至 1 並節制歷史探索，詳見 [NAS 效能與 I/O 調校](../performance/nas-tuning.md)），單次配送預算為 90 秒。
- **下載驗證**：每個檔案下載均驗證 CDN 主機、重導向、檔案大小與檔頭簽章，完成後才從 `.part` 原子改名。失敗的 Story 會在 7 天後退休並保留未解告警；貼文與精選則持續保留待重試。
- **tmpfs 快取保護**：`docker/compose.watch.yml` 將 `ig-watch` 的 Chromium `Default/Cache`（64 MiB）、`Default/Code Cache`（32 MiB）、GPU／Shader 快取及 `/tmp`（128 MiB）掛載至 tmpfs，登入憑證與 Cookies 維持保存在持久的 `data/profile/`。

---

## 三、登入、Session 自檢與 `checkpoint_required` 處理

### 建立或更新登入工作階段

```sh
# 若正在監控，先停止 ig-watch 以免共用同一 Profile 衝突
./igctl stop ig-watch

docker compose --profile login build ig-login
docker compose --profile login run --rm --service-ports ig-login
```

在瀏覽器開啟 `http://127.0.0.1:6080/vnc.html?autoconnect=true&resize=scale`（遠端主機請先執行 `ssh -L 6080:127.0.0.1:6080 <user>@<host>`），輸入 `.env` 的 `VNC_PASSWORD`（至少 8 字元）並以**專用小號**登入。完成後於終端按 `Ctrl-C`，等待出現 `LOGIN_BROWSER_STOPPED`，再做自檢：

```sh
docker compose build ig-check
docker compose run --rm ig-check
docker compose run --rm ig-check node /app/src/instagram/guard-selftest.mjs
```

確認輸出 `SESSION_OK` 與 `GUARD_SELFTEST_PASS` 後再啟動 `./igctl up -d ig-watch`。

### `checkpoint_required` 暫停與解除流程

當 Instagram 回傳 HTTP 400 `checkpoint_required`（或共用登入失效）時，系統會保護帳號避免反覆觸發風控：

```mermaid
flowchart TD
    Req["ig-watch 查詢 Instagram"] --> Err{"回傳 HTTP 400<br/>checkpoint_required？"}
    Err -->|"否"| Normal["正常封存與排程"]
    Err -->|"是"| Lock["寫入 /app/state/instagram-checkpoint.json<br/>立即排入 Telegram 告警並暫停全部 IG 查詢"]
    Lock --> Stop["管理員停止 ig-watch<br/>啟動 ig-login 透過 noVNC 完成驗證"]
    Stop --> Close["Ctrl-C 關閉 ig-login（等待 LOGIN_BROWSER_STOPPED）"]
    Close --> Start["./igctl up -d ig-watch"]
    Start --> Clear["./igctl exec -T ig-watch rm -f /app/state/instagram-checkpoint.json"]
    Clear --> Resume["恢復正常輪詢，異常通知自動清除"]
```

---

## 四、手動連結下載

在 Bot 私人聊天直接貼上 Instagram 貼文、Reel、Story、Highlight 或分享連結（或使用 `/download <連結>`），每則訊息 IG／X 合計最多 10 個連結：

- **貼文／Reel**：下載完整輪播（維持原順序，`img_index` 與追蹤參數不會截斷內容），Reel 存放於 `manual/<username>/post/<content-id>/`。
- **Story**：精準下載指定 Story；已過期或刪除的 Story 若命中既有完整手動快取仍可回傳。
- **Highlight**：每次重新整理集合清單並下載全部可存取項目，已完整保存的檔案直接重用。
- **帳號首頁連結**：Bot 會詢問「加入 `@account`／取消」，避免誤觸發整帳號全量下載。
- **高畫質 DASH 合併**：自動選取最高解析度／位元率；遇到影音分離的 DASH 串流時，以 FFmpeg `-c copy` 無損合併（暫存空間須容納來源軌與合併檔）。單一來源上限 2 GB、單次傳輸逾時 5 分鐘、最多嘗試 3 次。
- **優先排程與快取**：背景任務完成當前安全邊界後優先處理手動下載，結束後接續背景 checkpoint。重複貼同一連結會重用經大小與簽章驗證的本機檔案，並建立獨立傳送收據；手動下載不受自動通知開關影響，也不會自動訂閱來源帳號。

---

## 五、每日追蹤關係封存

`ig-watch` 在啟用 `IG_RELATIONSHIPS_ENABLED=1`（預設開啟）時，會沿用已登入的 Chromium 瀏覽器，針對已訂閱帳號分頁掃描 `followers` 與 `following` 名單（每批最多 3 頁並透過 GraphQL 核對官方總數），完成一輪後約 24 小時再執行下一輪，透過 [`shared/relationship_archive.py`](../../shared/relationship_archive.py) 寫入 `downloads/relationships/instagram.sqlite3`。

- 列表會保存顯示名稱、頭像與帳號旗標。正常結束但有重複及缺口時可對兩個方向補掃，`IG_RELATIONSHIP_RECHECK_MAX_COUNT` 預設 3,000 人，`IG_RELATIONSHIP_RECHECK_DELAY_MS` 預設 30 秒。`IG_RELATIONSHIP_FOLLOWING_ORDER_ENABLED=1` 可試用時間排序，預設關閉。聯集達標時為準完整快照。掃描截斷或出錯時保留部分快照與診斷。
- `IG_PROFILE_ENRICH_ENABLED=1` 在前景排程空檔補查明確公開的成員，依互追、追蹤中、追蹤者排序。`IG_PROFILE_ENRICH_BATCH_SIZE`（上限 50）、`IG_PROFILE_ENRICH_DELAY_MS`（`1,000–60,000` 毫秒）、`IG_PROFILE_ENRICH_DAILY_LIMIT`（上限 50,000）、`IG_PROFILE_ENRICH_TTL_DAYS` 預設分別為 20、8,000 毫秒、400 次和 30 天；因前景輪詢或手動下載讓步中斷（`yield`）時會依經過時間保守退回未執行的每日配額。遇限流、登入異常或連續結構異常時，依 `IG_PROFILE_ENRICH_COOLDOWN_MINUTES`（預設 360 分鐘）持久化冷卻。以 `IG_PROFILE_ENRICHMENT` 日誌觀察請求量與熔斷原因；若背景補查異常，會於 `IG_PROFILE_ENRICHMENT_FAILED` 依階段（`state_restore`／`archive_read`／`state_save`／`fetch`／`validate`／`archive_write`）輸出經遮罩的錯誤碼與統計，且不影響主監控健康狀態。
- `catalog-{id}.json` 與監控健康資料保存官方貼文計數。主網格、Reels 獨有貼文及來源未知的舊貼文分開統計，Telegram 狀態顯示同口徑參考數。
- 欲暫停 Instagram 追蹤關係收集，於 `.env` 設定 `IG_RELATIONSHIPS_ENABLED=0` 並重建 `ig-watch`。

---

## 六、舊版封存目錄遷移（Upgrading Existing Downloads）

升級自早期根目錄直接放置 `stories/`、`posts/`、`highlight/` 的部署時：

1. 先停止舊 watcher 並私下備份整個 `data/` 與 `downloads/`。
2. 首次啟動新版本時，`src/instagram/archive-layout.mjs` 會依數字帳號 ID 自動將舊資料夾與舊 `downloads/manual/` 遷移至 `downloads/instagram/`，並以 journal 記錄搬移進度與 `data/watch/archive-layout.json`（含 `.required` 標記）。
3. 帳號目錄依**數字 ID** 維持穩定（即使日後改名亦維持原目錄）；帳號名稱若與 `stories`、`posts`、`highlight` 撞名則改用 `<username>_<ID>`。
4. 若遇到來源歸屬不明、symlink 或目的地檔案衝突，遷移會**安全停止且不覆寫任何檔案**；請依錯誤訊息以備份釐清後再重啟。切勿手動搬移帳號目錄或刪除 `archive-layout.json`／`.required`。

---

## 七、常用環境變數與診斷排障

| 變數（`.env`） | 預設值 | 用途 |
| --- | --- | --- |
| `IG_TARGET_USERNAMES` | 範例值 | 首次啟動匯入擁有者的初始帳號（逗號分隔、免 `@`） |
| `IG_CHECK_INTERVAL_SECONDS` | `300` | Story 檢查間隔（範圍 `60–86400` 秒） |
| `IG_CATALOG_ENABLED` | `1` | 設為 `0` 停用貼文／Reels／頭像／精選掃描，保留 Story 封存 |
| `IG_POSTS_INTERVAL_SECONDS`／`IG_HIGHLIGHTS_INTERVAL_SECONDS` | `900` | 貼文／精選掃描間隔（範圍 `300–86400` 秒） |
| `IG_REELS_ENABLED`／`IG_REELS_INTERVAL_SECONDS` | `1`／`900` | 獨立 Reels 分頁自動掃描開關與間隔（`300–86400` 秒） |
| `IG_AVATAR_ENABLED`／`IG_AVATAR_INTERVAL_SECONDS` | `1`／`3600` | 頭像高畫質版本追蹤與歷史封存開關與間隔（`300–86400` 秒） |
| `IG_POSTS_DOC_ID`／`IG_POSTS_PAGE_DOC_ID` | 內建 GraphQL ID | Instagram 調整貼文私有查詢 ID 時可於此覆寫 |
| `IG_REELS_DOC_ID`／`IG_REELS_PAGE_DOC_ID`／`IG_PROFILE_DOC_ID` | 內建 GraphQL ID | Instagram 調整 Reels／Profile 私有查詢 ID 時可於此覆寫 |
| `IG_RELATIONSHIPS_ENABLED` | `1` | 每日追蹤者／追蹤中快照開關（`0` 停用） |
| `ARCHIVE_PRESSURE_ENABLED` | `1` | 共用 NAS I/O 背壓控制 |
| `VNC_PASSWORD`／`NOVNC_BIND_ADDRESS`／`NOVNC_PORT` | 必填／`127.0.0.1`／`6080` | 互動登入 noVNC 設定（維持 loopback＋SSH tunnel） |

### 診斷與日誌核對

- **核對日誌關鍵字**：`WATCH_MEDIA_STARTED` 確認 `archiveEnabled:true` 與 `catalogEnabled:true`；`STORY_ARCHIVE_SAVED`／`CATALOG_MEDIA_SAVED` 確認檔案確實落地（`STORY_MEDIA_SENT` 僅代表通知送出）；`CATALOG_STATUS` 確認基準完成與待辦進度。
- **單次測試 Story 擷取（不傳 Telegram）**：
  ```sh
  docker compose run --rm -e IG_TARGET_USERNAME=alice -e IG_TARGET_USER_ID= -e IG_TARGET_USERNAMES= ig-check node /app/src/instagram/fetch-story.mjs
  ```
- **單次完整檢查（須先停止常駐 `ig-watch`）**：
  ```sh
  ./igctl stop ig-watch
  ./igctl run --rm ig-watch node /app/src/instagram/watch-media.mjs --once
  ./igctl up -d ig-watch
  ```
- **狀態保護檔**：`data/watch/archive-<target>.json`、`catalog-<target>.json`、`manual/jobs/` 與各自 `.required` 標記皆屬關鍵狀態，請與 `data/control/`、`data/profile/` 一同私密備份，**切勿刪除狀態檔來重試下載**。
