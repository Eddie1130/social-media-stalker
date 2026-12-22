# 封存、追蹤關係與網頁檢視器

[返回 README](../../README.md) · [文件索引](../README.md)

Instagram、X 與 TikTok 的工作程序將媒體、貼文資訊與追蹤關係保存到 `downloads/`。Archive Viewer v2 以唯讀方式呈現三平台封存、關係快照、CSV 匯出與監控狀態。

```mermaid
flowchart LR
    Workers["Instagram、X、TikTok 工作程序"] --> Media["內容封存 downloads"]
    Workers --> Relations["關係 SQLite"]
    Relations -->|"唯讀查詢"| Csv["關係 CSV 與觀測摘要"]
    Workers --> State["監控健康檔與進度"]
    Media --> Viewer["Archive Viewer v2"]
    Relations --> Viewer
    State --> Viewer
    Viewer --> Cache["限定容量的頭像快取"]
```

## 官方計數與封存狀態

各平台會在既有查詢中順帶採集官方計數。Telegram 狀態頁用這些數目提供覆蓋率參考。封存完成仍由可及分頁和媒體的處理結果判定。官方回應省略欄位時，保留上一筆有效數值與它的觀測時間。

| 平台 | 可比對的內容 |
| --- | --- |
| Instagram | 官方貼文數對照已封存的主網格貼文。僅出現在 Reels 分頁的貼文分開計數，來源未能確認的舊紀錄保留為未知。 |
| X | 官方貼文數對照唯一貼文 ID，自有媒體貼文另與 Media 計數比對。純轉發單獨計數；封存頭像與橫幅另於「頭像紀錄」／「橫幅紀錄」分頁與帳號頁頂部呈現，不計入官方貼文數。 |
| TikTok | 作品數與公開讚好數對照各類 `ready` 數。轉發和待處理項目另外統計。 |

## 關係資料庫與變動規則

三個平台分別寫入 `downloads/relationships/{instagram,x,tiktok}.sqlite3`。共用的 [relationship_archive.py](../../shared/relationship_archive.py) 由平台工作程序執行原地遷移，查詢端以 SQLite `mode=ro` 開啟。

| 資料表 | 內容 |
| --- | --- |
| `snapshots` | 帳號、方向、觀測時間、預期人數、成員與完整度。 |
| `member_profiles` | 依成員 ID 合併的名稱、簡介、頭像、計數、建帳日期與可用旗標。 |
| `snapshot_diagnostics` | 掃描結果與錯誤分類。 |
| `checkpoint_receipts` | 以 `observation_id` 防止同一次掃描的重試重複寫入。 |
| `changes` | 新增、移除、改名與該筆變動的信心等級。 |

- `exact` 表示掃描正常結束且去重人數符合預期。`near_complete` 表示正常結束且達到覆蓋率門檻，或為符合門檻的聯集觀測。
- `capped` 代表確認觸及平台名單上限，`privacy_restricted` 代表平台明確限制清單可見度，`partial` 代表掃描中斷、出現錯誤或覆蓋不足。
- 只使用完整或接近完整的快照計算變動。完整快照之間的變動信心為 `high`。準完整快照觀測到的新增與改名可立即記錄，連續兩次合格觀測皆缺席才記錄移除，信心為 `medium`。
- 兩個方向的快照各自選取，互追為採用名單的 ID 交集。最近一次技術失敗時，查詢結果可同時提供上一次合格名單與最近一次掃描；名單受隱私限制時採用最新可見性結果。

## CSV 匯出

共用 CLI 將追蹤者與追蹤中名單匯出為 UTF-8 BOM CSV，另附每個方向的觀測時間、覆蓋率及變動摘要 JSON。CSV 依名單交集標記互追，並包含封存中的可用頭像網址。

```sh
python3 shared/relationship_export.py downloads/relationships/x.sqlite3 alice --output ./exports
```

## Archive Viewer v2

首頁提供 Instagram、X、TikTok 與監控狀態四個入口。選定平台後可依帳號瀏覽封存，貼文工具列提供即時搜尋、快速排序選單、升降冪反轉按鈕與篩選抽屜，條件與網址參數同步，日期以 JST 解讀。貼文支援發布時間、檔案時間、檔案大小與媒體數量共 8 種雙向排序（缺失時間或無檔案項目排在最後並維持確定性次要排序）。桌機採側欄導覽，手機採底部導覽與篩選抽屜。關係頁的 Viewed 標記保存在目前瀏覽器。

| 路徑 | 資料 |
| --- | --- |
| `/health` | 無需登入的程序和索引就緒狀態，包含最近成功時間、快取摘要與 `viewerEnabled` 開關狀態。 |
| `/api/status` | 各服務的心跳、帳號串流進度、官方計數、歷史回補和直播狀態。缺少來源資料時呈現未知。 |
| `/api/accounts`、`/api/posts`、`/api/posts/{id}` | 平台與帳號摘要、可篩選的貼文索引與詳情。 |
| `/media/{hash}` | 封存媒體，支援 HEAD 與 Range。 |
| `/api/relationships/{targets,members,changes,export.csv}` | 關係目標、成員、變動及 UTF-8 BOM CSV。 |
| `/api/profiles`、`/api/avatar/{platform}/{id}` | 限於所選關係快照成員的詳情補查，以及經驗證的頭像代理。 |

檢視器以唯讀掛載讀取 `downloads/`、`data/watch/`、`data/control/`、`data/watchdog/` 與匯出服務狀態。SQLite 一律用 `mode=ro` 開啟。索引刷新失敗時保留上一份有效索引。頭像透過平台 CDN 白名單下載（無 Cookie），會檢查大小與圖片格式；預設寫入 `/cache/avatars`（主機 `data/viewer/avatars/`）保留 30 天，上限 500 MB 或 50,000 個檔案，超限時依上次存取時間淘汰。若於 `.env` 設定 `AVATAR_LOCAL_ARCHIVE_ENABLED=1`，則改由單一寫入者 `archive-viewer` 將 Instagram、X、TikTok 三平台關係成員頭像（優先補齊追蹤中與最近異動對象）持久化至單一 SQLite 封存庫 `/cache/avatars.sqlite3`（主機 `data/viewer/avatars.sqlite3`，以去簽章路徑雜湊去重且不落地帶簽章網址），搭配 `AVATAR_LOCAL_ARCHIVE_SYNC_INTERVAL_SECONDS`（預設 `600`）、`AVATAR_LOCAL_ARCHIVE_DELAY_MS`（預設 `500`）、`AVATAR_LOCAL_ARCHIVE_BATCH_SIZE`（預設 `200`）與 `AVATAR_LOCAL_ARCHIVE_RETRY_HOURS`（預設 `24`）低速背景補抓，避免 CDN 簽章過期破圖並避開海量碎檔 I/O。已過期且無補查來源的頭像會顯示字首。

即時成員補查使用相應平台在 `/watch` 下的受控 Unix socket。標準 Compose 啟動唯讀 Viewer，已有的 socket 可供補查，其他情況直接使用封存資料。需要 X 補查時，可在有 `twscrape` 的執行環境獨立啟動 `python -m viewer.x_profile_worker`，並以 `ARCHIVE_VIEWER_X_SOCKET` 及 `X_ACCOUNTS_DB` 指定 socket 和既有帳號池。

### NAS 部署

1. 設定 `ARCHIVE_VIEWER_HOST`、`ARCHIVE_VIEWER_ACCESS_TEAM_DOMAIN` 及 `ARCHIVE_VIEWER_ACCESS_AUD`。`HOST` 使用不含協定或路徑的主機名，例如 `viewer.example.com`。
2. 建立 `data/viewer/`，讓 `ARCHIVE_VIEWER_USER` 可寫入。預設以容器 UID `0:0` 及 `DAC_OVERRIDE` 讀取不同擁有者的 `0600` 檔案與 `0700` 目錄，並以 `NET_BIND_SERVICE` 在舊版 NAS 核心監聽容器內的 80 連接埠。來源掛載及容器根目錄維持唯讀。
3. 執行下列指令。Viewer 是選用服務，僅在 `archive-viewer` profile 啟用。

   ```sh
   ./igctl preflight --profile archive-viewer
   ./igctl --profile archive-viewer config --quiet
   DOCKER_BUILDKIT=0 ./igctl --profile archive-viewer build archive-viewer
   ./igctl --profile archive-viewer up -d --no-build archive-viewer
   ```

4. 將 Cloudflare Tunnel 的 Viewer 主機路由指向 `http://archive-viewer:80`（或設定的 `ARCHIVE_VIEWER_PORT`）。此預設值沿用原型的 Tunnel origin。Viewer 不會公開主機連接埠，頁面、API 和媒體都會在 origin 驗證 Access JWT；正式環境預設為關閉（fail-closed），須由擁有者於 Telegram Bot 輸入 `/viewer` 選擇開啟才會開放瀏覽與存取（`/health` 維持運作供容器健康檢查與看門狗監測，關閉時頁面回傳 503 提示頁、API 與媒體回傳 503 `VIEWER_DISABLED`）。
5. 確認 `/health` 索引就緒、刷新時間與 `viewerEnabled` 狀態；由管理員在 Telegram 輸入 `/viewer` 開啟後，從已授權瀏覽器比對監控狀態與 Telegram，抽查三平台媒體 Range 播放、關係快照、頭像與 CSV，使用完畢可再以 `/viewer` 關閉。

### 本機離線開發

本機使用獨立測試資料目錄。明確啟用 dev bypass 時，服務僅可綁定 `127.0.0.1`。

```sh
python3 -m pip install -r viewer/requirements.txt
ARCHIVE_VIEWER_DEV_BYPASS=1 ARCHIVE_VIEWER_BIND=127.0.0.1 \
  ARCHIVE_VIEWER_DOWNLOAD_ROOT=./downloads ARCHIVE_VIEWER_WATCH_ROOT=./data/watch \
  ARCHIVE_VIEWER_CONTROL_ROOT=./data/control ARCHIVE_VIEWER_WATCHDOG_ROOT=./data/watchdog \
  ARCHIVE_VIEWER_EXPORT_ROOT=./data/exports ARCHIVE_VIEWER_CACHE_ROOT=./data/viewer \
  python3 -m viewer.server
```

雙視口瀏覽器測試使用獨立的暫存資料與 loopback 服務。已安裝 Playwright Chromium 時可省略 `VIEWER_CHROMIUM_PATH`。

```sh
VIEWER_E2E=1 VIEWER_CHROMIUM_PATH=/path/to/chromium node --test test/node/viewer-e2e-smoke.test.mjs
```
