# Social Media Stalker

自架的 Instagram、X／Twitter 與 TikTok 監控及封存工具。訂閱帳號後，自動將可存取的內容保存到本機，並透過同一個 Telegram Bot 接收通知、下載連結內容及管理個人訂閱。

適合以 Docker 長期運行，提供持久化佇列、重試、I/O 背壓控制、健康檢查與獨立看門狗。Instagram 使用手動登入的 Chromium 工作階段與唯讀網路防護；X 使用 FxTwitter 日常監控，歷史回補另需 twscrape 帳號池；TikTok 透過共享 VPN 同時支援 LIVE 錄影與帳號內容監控。

> [!IMPORTANT]
> Instagram 請使用專用小號，避免主要帳號因驗證、鎖定或停權受到影響。本工具依賴非官方介面與第三方服務；平台變更可能使功能失效。僅處理你有權存取的內容，並遵守平台條款及適用規範。阻擋已讀請求的網路防護不代表匿名保證。

## 目錄

- [功能與平台](#功能與平台)
- [系統運作原理與全景架構](#系統運作原理與全景架構)
- [部署前準備](#部署前準備)
- [快速開始](#快速開始)
- [Telegram 操作](#telegram-操作)
- [設定參考](#設定參考)
- [封存與資料目錄](#封存與資料目錄)
- [日常維護與升級](#日常維護與升級)
- [故障排除](#故障排除)
- [開發驗證](#開發驗證)
- [詳細文件與參考](#詳細文件與參考)

## 功能與平台

| 平台 | 自動監控／封存 | 手動操作 | 必要 worker |
| --- | --- | --- | --- |
| Instagram | Story、貼文輪播、精選動態、每日追蹤關係 | 貼文、Reel、Story、精選及分享連結下載 | `ig-watch` |
| X／Twitter | 新貼文、媒體（含 ALT）、停機缺口自動補抓、每日追蹤關係 | 單篇連結下載、一鍵全量歷史回補 | `x-watch` |
| TikTok | LIVE 錄影、貼文／照片、轉發、Story、個人資料變更、每日追蹤關係；可選公開讚好 | 影片、照片及短分享連結下載 | `tiktok-watch`（LIVE）、`tiktok-catalog`（內容／連結） |

- **共用 Bot、個人設定**：白名單使用者各自管理訂閱與通知；同帳號內容只擷取一次，傳送收據按使用者保存。
- **本機封存獨立運作**：關閉通知不會停止下載；取消最後一位訂閱者才停止該帳號後續監控，既有檔案保留。
- **可恢復的背景工作**：下載與傳送分開記錄，重啟後可繼續處理；Telegram 回應遺失時採不確定保護而不盲目重送。
- **選用 ZIP 匯出**：在 Telegram 申請單一帳號的既有封存，透過 HTTPS 連結下載，有效期 24 小時（需啟用匯出服務及 Cloudflare Tunnel）。

Instagram 首次貼文／精選掃描會安靜下載可存取歷史，之後的新發現才發媒體通知；加入時仍可讀取的 Story 可立即通知。獨立 Reels 分頁不在自動掃描範圍，但可貼連結下載。已過期或刪除且未保存的內容無法保證恢復。

### 追蹤者與追蹤中名單封存

既有訂閱的 Instagram、X 和 TikTok 帳號會各自掃描追蹤者與追蹤中名單，完成一輪後約一天再掃描。Instagram 沿用已登入的瀏覽器，X 使用現有 twscrape 帳號池，TikTok 使用已登入的 Catalog 瀏覽器。可在 Compose 的 `.env` 設定 `IG_RELATIONSHIPS_ENABLED=0`、`X_RELATIONSHIPS_ENABLED=0` 或 `TIKTOK_RELATIONSHIPS_ENABLED=0` 暫停個別平台。

封存位於 `downloads/relationships/`，每個平台各有一個 SQLite 檔。`snapshots` 保存擷取時間（Unix 秒）、平台回報總數、完整狀態和帳號 ID／使用者名稱；第一次完整掃描建立基準，後續 `changes` 記錄新增、移除和改名。名單受權限或平台截斷、抓取失敗或總數不一致時，已取得的資料會保存為部分快照，完整基準維持原樣。TikTok 網頁端可能只提供前 5,000 筆（參見 [traktok 實作](https://github.com/JBGruber/traktok/blob/main/R/api_hidden.r)）。

## 系統運作原理與全景架構

本專案採用「**唯一控制面＋多平台獨立 Worker＋先封存後配送＋檔案系統安全邊界**」設計：

1. **單一互動入口**：`stalker-telegram` 是唯一輪詢 Telegram Bot API 與寫入個人設定（`data/control/`）的服務；媒體上傳另由 IPC 子程序 `DeliveryBroker` 隔離執行，讓按鈕選單回覆優先於大檔上傳。
2. **唯讀訂閱、各自隔離擷取**：三大平台 Worker 唯讀讀取 `data/control/` 取得所有訂閱者的聯集清單與手動下載請求，各自於專屬網路／瀏覽器環境執行（Instagram 經 `network-guard` 阻擋已讀；X 採 FxTwitter＋twscrape 雙引擎；TikTok 共享 Gluetun Surfshark OpenVPN）。
3. **先落地、後通知**：Worker 一律先將媒體寫入 `downloads/`（追蹤關係寫入 `downloads/relationships/*.sqlite3`），再將待配送事件與健康狀態寫入 `data/watch/`；`stalker-telegram` 再依每位使用者的通知開關與傳送收據分別配送。
4. **看門狗與選用對外匯出**：`social-media-stalker-watchdog` 作為獨立容器監測所有 stalker 服務（`ig-watch`、`x-watch`、`tiktok-watch`、`tiktok-catalog`、`tiktok-browser-resolver`、`stalker-telegram` 與選用的 `archive-export`、`archive-viewer`），於異常時經現有 Telegram 路徑告警並於恢復時清理，控制面失效時直連備援；選用的 `archive-export` 全程唯讀掛載既有封存並透過無主機開埠的 `archive-tunnel` 提供 24 小時 HTTPS 下載。

```mermaid
flowchart TB
    User["核准的 Telegram 使用者<br/>私人聊天指令、選單、連結下載與匯出申請"]

    subgraph TelegramLayer["Telegram 閘道與控制面（共用單一 Bot）"]
        TGAPI["telegram-bot-api<br/>Local Bot API :8081（單檔上限 2000 MB）"]
        Control["stalker-telegram 主程序<br/>唯一 Poller、權限檢查、選單狀態與背壓發布"]
        Broker["DeliveryBroker IPC 隔離子程序<br/>路徑白名單驗證、FFmpeg 比例探測、相簿分組上傳"]
        Watchdog["social-media-stalker-watchdog<br/>獨立全服務健康監測與備援告警"]
        Control <-->|"IPC 隔離邊界"| Broker
        Control <-->|"HTTP :8081"| TGAPI
        Broker -->|"串流／file:// 上傳"| TGAPI
        Watchdog -.->|"控制面異常時直連備援"| TGAPI
    end

    User <-->|"指令、按鈕、媒體通知、下載連結"| TGAPI

    subgraph SharedState["共享檔案邊界（單一寫入者原則）"]
        CtrlDir["data/control/<br/>個人訂閱、通知開關、傳送收據（僅 Control 可寫）"]
        WatchDir["data/watch/<br/>任務佇列、待配送事件、健康檔、io-pressure.json"]
        Downloads["downloads/<br/>instagram/、x/、tiktok/ 媒體封存<br/>relationships/*.sqlite3 追蹤關係"]
    end

    Control <-->|"讀寫設定與收據"| CtrlDir
    Broker -->|"讀取待配送事件與封存檔"| WatchDir
    Broker -->|"唯讀讀取媒體"| Downloads
    Watchdog -->|"唯讀監測健康檔"| WatchDir
    Watchdog -->|"唯讀監測心跳"| CtrlDir

    subgraph Workers["三平台獨立監控與封存 Workers（唯讀讀取訂閱，先封存後發事件）"]
        direction LR
        IG["ig-watch（Instagram）<br/>監督程序＋已登入 Chromium<br/>network-guard 阻擋已讀<br/>Story／Post／Highlight／手動／關係"]
        X["x-watch（X / Twitter）<br/>FxTwitter 日常輪詢與單篇下載<br/>Python twscrape 歷史回補與關係"]
        subgraph TTVPN["tiktok-vpn（Gluetun Surfshark OpenVPN 共享網路）"]
            TTLive["tiktok-watch＋browser-resolver<br/>LIVE 即時串流解析與 FFmpeg 錄影分段"]
            TTCat["tiktok-catalog<br/>匿名公開貼文＋持久登入 Chromium<br/>Post／Repost／Story／Profile／關係"]
        end
    end

    CtrlDir -->|"唯讀讀取聯集訂閱與下載請求"| IG & X & TTLive & TTCat
    IG & X & TTLive & TTCat -->|"先落地封存媒體與 SQLite"| Downloads
    IG & X & TTLive & TTCat -->|"寫入進度、事件與健康心跳"| WatchDir

    subgraph OptionalExport["選用：隨需 ZIP 匯出服務（profile 預設關閉）"]
        Exporter["archive-export :8090<br/>ZIP64 打包與 24h Token 連結"]
        Tunnel["archive-tunnel<br/>cloudflared（無主機開埠）"]
        Exporter <-->|"內部 HTTP :8090"| Tunnel
    end

    Downloads & WatchDir & CtrlDir -->|"全部唯讀掛載"| Exporter
    Tunnel -.->|"HTTPS /files/{token}"| User
```

更細部的容器網路、內部模組相依與測試管線圖表請見 [專案架構與完整細節圖表](docs/architecture/overview.md)。

## 部署前準備

| 項目 | 用途 |
| --- | --- |
| Docker Engine／Docker Desktop 與 Compose v2 | 執行服務；主機需有足夠下載與錄影空間 |
| Telegram Bot token、私人 chat ID | 共用選單與通知；先向 Bot 傳送 `/start` |
| Telegram API ID／hash | `igctl` 預設使用的 Local Bot API，填入 `.env.tiktok` |
| 專用 Instagram 帳號 | 啟用 Instagram 時，手動建立登入工作階段 |
| Surfshark OpenVPN service 憑證、TikTok cookies、`/dev/net/tun` | 啟用 TikTok 時使用；LIVE worker 為 `linux/amd64`，ARM 主機需模擬支援 |
| twscrape `accounts.db` | X 歷史回補與追蹤關係所需；一般監控與單篇下載不需登入 |

日常監控在 Docker 內運行，不需要主機安裝 Node.js 或 Python。本機測試與 Telegram Local Bot API 遷移腳本需要 Node.js 22 以上及 Python 3。

## 快速開始

以下命令均在專案根目錄執行。先建立共用 Telegram 服務，再啟動需要的平台。

### 1. 建立設定檔

全新安裝執行；既有部署請保留原檔，對照範本補上缺少設定。

```sh
cp .env.example .env
cp .env.telegram.example .env.telegram
cp .env.tiktok.example .env.tiktok
chmod 600 .env .env.telegram .env.tiktok
```

編輯以下欄位：

| 檔案 | 必填／初始設定 |
| --- | --- |
| `.env` | `VNC_PASSWORD` 改為唯一且至少 8 字元的密碼；Instagram 初始訂閱填入 `IG_TARGET_USERNAMES=alice,bob`，不用 `@` |
| `.env.telegram` | `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`；若 chat ID 是群組負數，另填擁有者的數字 `TELEGRAM_OWNER_USER_ID` |
| `.env.tiktok` | `TELEGRAM_API_ID`、`TELEGRAM_API_HASH`；啟用 TikTok 時另填 VPN 憑證並準備 cookies |

即使只使用 Instagram，`igctl` 也會載入 Local Bot API 設定，因此仍需 `.env.tiktok` 的 API ID／hash。VPN 憑證只在啟動 TikTok 服務時使用。

```sh
./igctl preflight
./igctl config --quiet
```

`preflight` 會檢查主機是否支援 Docker CPU CFS quota；`config --quiet` 驗證合併後的 Compose 語法。

### 2. 建立 Instagram 登入工作階段

若不使用 Instagram，可跳到下一步。

```sh
docker compose --profile login build ig-login
docker compose --profile login run --rm --service-ports ig-login
```

開啟 `http://127.0.0.1:6080/vnc.html?autoconnect=true&resize=scale`（遠端主機先建立 `ssh -L 6080:127.0.0.1:6080 user@your-server`），輸入 `.env` 的 VNC 密碼並以專用小號登入 Instagram。完成後在終端按 `Ctrl-C`，等到出現 `LOGIN_BROWSER_STOPPED`；登入資料保存在 `data/profile/`。請勿同時讓多個瀏覽器命令使用同一 profile。

若 Instagram 回傳 HTTP 400 `checkpoint_required`，監控會立即告警並暫停查詢（重啟維持暫停）。完成登入驗證並關閉 `ig-login` 後，啟動 `ig-watch` 並執行 `./igctl exec -T ig-watch rm -f /app/state/instagram-checkpoint.json` 解除暫停（詳見 [Instagram 操作細節](docs/operations/instagram.md#三登入session-自檢與-checkpoint_required-處理)）。

檢查登入及網路防護：

```sh
docker compose build ig-check
docker compose run --rm ig-check
docker compose run --rm ig-check node /app/src/instagram/guard-selftest.mjs
```

預期分別看到 `SESSION_OK` 與 `GUARD_SELFTEST_PASS`。

### 3. 啟動共用 Telegram 服務

**從雲端 API 切換既有 Bot 前**，先停止其他使用同一 token 的服務，完成 [Local Bot API 遷移](docs/operations/telegram.md#五local-bot-api-與從雲端-api-首次遷移)及雲端 `logOut`。同一 Bot 只能有一個收訊 poller。

完成必要遷移後：

```sh
./igctl up -d telegram-bot-api
./igctl build ig-watch social-media-stalker-watchdog stalker-telegram
./igctl run --rm ig-watch node /app/src/instagram/watch-media.mjs --test-telegram
./igctl up -d stalker-telegram social-media-stalker-watchdog
```

測試只傳送文字，不會擷取或傳送 Story。它使用 `TELEGRAM_CHAT_ID`；正常私人選單配送則使用各核准使用者的私人聊天。

### 4. 啟動需要的平台

**Instagram：**

```sh
./igctl up -d ig-watch
```

**X／Twitter：**

```sh
./igctl up -d --build x-watch
```

在 Telegram 傳送 `/xadd alice`。歷史回補與追蹤關係另需有效的 twscrape 帳號池，請依 [X 整合說明](docs/operations/x.md)設定。

**TikTok：**先完成 [VPN、cookies 與登入設定](docs/operations/tiktok.md)，再執行：

```sh
./igctl up -d --build tiktok-vpn tiktok-browser-resolver tiktok-watch tiktok-catalog
```

在 Telegram 傳送 `/ttadd alice`。LIVE 錄影與內容監控由不同 worker 處理；手動連結下載需要 `tiktok-catalog`，不用先訂閱帳號。

### 5. 確認運行

```sh
./igctl ps
./igctl logs -f ig-watch social-media-stalker-watchdog stalker-telegram
```

在 Bot 私人聊天傳送 `/start` 或 `/menu`，以 `/status` 查看訂閱與狀態。查看其他平台日誌時，將服務名稱換成 `x-watch`、`tiktok-watch` 或 `tiktok-catalog`。

`igctl` 會合併 `docker-compose.yml` 與 `docker/compose.{watch,health,x,tiktok,export}.yml`。匯出與 tunnel 服務預設透過 profile 關閉。

## Telegram 操作

只有核准使用者的私人聊天可以操作；每位使用者都必須先向 Bot 傳送 `/start`。完整授權、選單行為與看門狗備援規則見 [Telegram 控制與操作指南](docs/operations/telegram.md)。

| 操作 | 指令／選單 |
| --- | --- |
| 開啟選單／查看狀態 | `/menu`、`/status` |
| 新增三平台訂閱 | `/igadd alice`、`/xadd alice`、`/ttadd alice` 或「新增帳號」 |
| 下載連結 | 直接貼上連結，或 `/download <連結>` |
| X 歷史回補 | 帳號選單「一鍵歷史回補」，自動封存完整歷史 |
| 調整通知／取消訂閱 | 對應平台的帳號選單 |
| 每日摘要 | 主選單「通知」啟用；預設關閉，啟用後於香港時間每日 20:00 發送 |
| 取消輸入 | 按返回選單按鈕，或傳送 `/menu` |
| 匯出已保存內容 | 帳號選單「📦 匯出全部封存」；需先完成匯出部署 |

### 手動連結下載

- **Instagram**：支援貼文、Reel、Story、精選及分享連結；貼文／Reel 下載完整輪播，精選下載整個可存取集合；帳號首頁會先詢問是否加入訂閱。IG／X 每則訊息合計最多 10 個連結。
- **X／Twitter**：支援 `x.com`、`twitter.com`、`fxtwitter.com` 單篇狀態連結。
- **TikTok**：支援 `/@帳號/video/ID`、`/@帳號/photo/ID` 與 `vm.tiktok.com`、`vt.tiktok.com`、`tiktok.com/t/` 分享連結，不須先訂閱亦不受自動通知開關影響。
- 檔案一律先下載至本機再由 Telegram 上傳，並自動探測影片／圖片真實顯示比例與產生等比例封面；詳見 [Instagram 手動下載細節](docs/operations/instagram.md#四手動連結下載) 與 [Telegram 內容通知格式總覽](docs/architecture/telegram-message-formats.md)。

## 設定參考

以下為常用設定；平台專屬調校請查看 `.env*.example` 及各平台操作指南。

| 變數 | 檔案 | 預設／行為 |
| --- | --- | --- |
| `IG_TARGET_USERNAMES` | `.env` | 初始 Instagram 訂閱（逗號分隔）；非空時優先於舊版單帳號變數 |
| `IG_CHECK_INTERVAL_SECONDS` | `.env` | Story 間隔 `300` 秒；範圍 `60–86400` |
| `IG_CATALOG_ENABLED` | `.env` | `1`；設為 `0` 停用貼文／精選掃描，保留 Story 封存 |
| `IG_POSTS_INTERVAL_SECONDS`／`IG_HIGHLIGHTS_INTERVAL_SECONDS` | `.env` | 各 `900` 秒；範圍 `300–86400` |
| `IG_POSTS_DOC_ID`／`IG_POSTS_PAGE_DOC_ID` | `.env` | Instagram 私有 GraphQL 查詢 ID（平台變動時可覆寫） |
| `IG_RELATIONSHIPS_ENABLED`／`X_RELATIONSHIPS_ENABLED`／`TIKTOK_RELATIONSHIPS_ENABLED` | `.env` | 各預設 `1`；設 `0` 暫停該平台每日追蹤關係快照 |
| `ARCHIVE_PRESSURE_ENABLED` | `.env` | `1`；啟用 NAS 共用 I/O 背壓控制 |
| `IG_DOWNLOAD_DIR`／`IG_DATA_DIR`／`IG_LOG_DIR` | `.env` | `./downloads`／`./data`／`./logs` |
| `VNC_PASSWORD`／`NOVNC_BIND_ADDRESS`／`NOVNC_PORT` | `.env` | 登入必填（至少 8 字元）／`127.0.0.1`／`6080` |
| `TIKTOK_LOGIN_BIND_ADDRESS`／`TIKTOK_LOGIN_PORT` | `.env` | `127.0.0.1`／`6081`（TikTok 互動登入 noVNC） |
| `TIKTOK_LIVE_WATCH_COOKIE_PATH` | `.env` | 選用；指定專供 `tiktok-watch` 使用的獨立 Cookie 檔 |
| `IG_TELEGRAM_CONTROL` | `.env` | Compose 預設 `1`；`0` 切回舊版單一目的地模式 |
| `TELEGRAM_BOT_TOKEN`／`TELEGRAM_CHAT_ID` | `.env.telegram` | Bot 憑證及測試／舊版目的地 |
| `TELEGRAM_OWNER_USER_ID`／`TELEGRAM_ALLOWED_USER_IDS` | `.env.telegram` | 擁有者與其他核准使用者的數字 ID |
| `TELEGRAM_API_ID`／`TELEGRAM_API_HASH` | `.env.tiktok` | Local Bot API 所需 |
| `ARCHIVE_EXPORT_ENABLED`／`ARCHIVE_EXPORT_BASE_URL` | `.env` | `0`／HTTPS 匯出網址前綴；完成 Tunnel 部署後啟用 |

修改設定後重建受影響服務：

```sh
./igctl up -d --force-recreate ig-watch stalker-telegram
```

## 封存與資料目錄

預設主機目錄結構如下（修改 `IG_DATA_DIR`、`IG_DOWNLOAD_DIR` 或 `IG_LOG_DIR` 時以實際掛載為準）：

```text
downloads/
  instagram/
    alice/
      stories/
      posts/                  # 輪播媒體與 caption.txt
      highlight/
    manual/<username>/        # 手動下載與 manifest.json
  x/
    alice/                    # posts/、media/ 與歷史回補 SQLite/JSONL
    manual/<username>/
  tiktok/
    <username>/
      live/                   # 完成的 LIVE MP4（大檔另含 _parts/）
      media/                  # 原作平面媒體（跨帳號 hard link 共用）
      posts/ reposts/ stories/ profile/ likes/
    manual/<username>/        # 手動連結下載與快取
  relationships/              # instagram.sqlite3、x.sqlite3、tiktok.sqlite3

data/
  profile/                    # Instagram 登入 Chromium Profile
  control/                    # 個人設定、Bot offset、傳送收據及冷卻狀態
  watch/                      # 封存索引、下載佇列、平台健康及 io-pressure.json
  watchdog/                   # 告警與傳送狀態
  x-accounts/                 # twscrape accounts.db
  tiktok/                     # TikTok cookies（可選獨立 LIVE cookies）
  exports/                    # 選用 ZIP、申請與連結狀態
  cloudflare/                 # 選用 Cloudflare Tunnel token
logs/                         # 本機稽核與 GUI 日誌
```

**備份提醒**：請一併備份 `downloads/`（用 `rsync -aH` 保留 TikTok hard link）、`data/`、`.env*` 與三個 Docker named volumes（`telegram-local-data`、`tiktok-browser-profile`、`tiktok-catalog-profile`），詳見 [NAS 完整備份與還原指南](docs/operations/nas.md#三完整備份與災難復原)。所有設定、Cookies、資料庫與收據皆為私人資料，切勿提交至 Git。

## 日常維護與升級

```sh
# 查看服務／追蹤日誌
./igctl ps
./igctl logs -f ig-watch social-media-stalker-watchdog stalker-telegram

# 重新建置並建立更新後的服務（NAS 僅改程式碼時請優先使用快速疊層部署）
./igctl up -d --build --force-recreate ig-watch social-media-stalker-watchdog stalker-telegram

# 停止整套服務，保留 named volumes（切勿加 -v）
./igctl down
```

升級前先停止舊 watcher 並備份；切勿刪除 `.required`、封存索引或傳送收據來重試下載。舊版 Instagram 封存自動遷移規則見 [舊版封存目錄遷移](docs/operations/instagram.md#六舊版封存目錄遷移upgrading-existing-downloads)；NAS 快速疊層更新 SOP 見 [NAS 執行環境](docs/operations/nas.md#二快速疊層部署與更新-sop)。

### 診斷命令

```sh
# 對指定 Instagram 帳號執行一次 Story 擷取（不傳 Telegram）
docker compose run --rm -e IG_TARGET_USERNAME=alice -e IG_TARGET_USER_ID= -e IG_TARGET_USERNAMES= ig-check node /app/src/instagram/fetch-story.mjs

# 執行一次完整 Instagram 檢查（須先停止常駐 ig-watch）
./igctl stop ig-watch
./igctl run --rm ig-watch node /app/src/instagram/watch-media.mjs --once
./igctl up -d ig-watch

# 測試 watchdog 告警路徑（會排入測試告警）
./igctl exec social-media-stalker-watchdog node /app/src/shared/watchdog.mjs --self-test
```

> **從舊版看門狗服務遷移**：原看門狗服務已更名為 `social-media-stalker-watchdog` 並擴充為監測全套 stalker 容器；既有狀態目錄仍沿用 `data/watchdog/`。升級時先執行 `./igctl preflight`、`./igctl config --quiet` 和 `DOCKER_BUILDKIT=0 ./igctl build social-media-stalker-watchdog` 建置新名稱的映像，再以 `./igctl up -d --no-build --remove-orphans social-media-stalker-watchdog` 啟動新服務並清除舊孤兒容器（詳細步驟見 [NAS 執行環境：看門狗服務更名遷移](docs/operations/nas.md#看門狗服務更名遷移)）。

## 故障排除

| 現象／日誌 | 檢查與處理 |
| --- | --- |
| `SESSION_INVALID` | 停止 `ig-watch`，重新執行 `ig-login` 登入，以 `ig-check` 驗證後重啟 |
| `checkpoint_required`（HTTP 400） | 停止 `ig-watch` → `ig-login` 完成驗證並關閉 → 啟動 `ig-watch` → 刪除 `/app/state/instagram-checkpoint.json` |
| `BOOTSTRAP_TOKEN_ERROR`／GraphQL 錯誤 | Instagram 私有查詢可能變動，檢查日誌並視需要更新 `IG_POSTS_DOC_ID` |
| Bot 不回應／搬遷後無反應 | 確認私人聊天與白名單、無舊 Webhook、無第二份 poller；搬遷未帶 volume 時依 [NAS 指南](docs/operations/nas.md#搬遷後-telegram-無回應) 檢查 `offset` |
| X 回補一直等待 | 啟動 `x-watch` 並檢查 `accounts.db` 有效帳號數與限流狀態（見 [X 指南](docs/operations/x.md)） |
| TikTok 403／CAPTCHA／HTTP 200 空本文 | 檢查 VPN 出口、Cookies 與 `tiktok-login` 人工驗證（見 [TikTok Catalog 排障](docs/operations/tiktok-catalog.md)） |
| `TIKTOK_BROWSER_START_FAILED` | 重建 VPN 或搬遷後可能殘留舊 hostname 的 Chromium `Singleton*` 鎖，依 [NAS 指南](docs/operations/nas.md#tiktok-catalog-搬遷或重建-vpn-後瀏覽器無法啟動) 清理 |
| `NanoCPUs can not be set`（NAS） | 主機不支援 CPU CFS quota，於 NAS `.env` 設 `X_CPU_LIMIT=0`、`TIKTOK_CATALOG_CPU_LIMIT=0` |
| 有通知但找不到本機檔 | `STORY_MEDIA_SENT` 僅代表配送；核對 `STORY_ARCHIVE_SAVED`／`CATALOG_MEDIA_SAVED` 與主機實際掛載 |
| 磁碟、權限或 `.required` 錯誤 | 保留狀態與備份並排除根因，**切勿刪除索引或 `.required` 繞過保護** |

## 開發驗證

```sh
npm ci
npm test
npm run test:python
npm run test:export
./igctl config --quiet
```

`npm test` 執行 JavaScript 語法檢查與 `test/node/` 測試；`npm run test:python` 執行 `test/python/` 全部離線單元測試；`npm run test:export` 執行匯出執行期測試。離線測試通過不代表真實登入、平台介面、VPN、直播或 Telegram 大檔傳送已驗證。

## 詳細文件與參考

完整分類與情境閱讀導覽見 [文件總覽](docs/README.md)。

| 分類／文件 | 內容 |
| --- | --- |
| [專案架構與完整細節圖表](docs/architecture/overview.md) | 端到端運作原理全景圖、Compose 疊加、容器網路與儲存拓撲、Telegram IPC 與三平台內部管線 |
| [Telegram 內容通知格式總覽](docs/architecture/telegram-message-formats.md) | 三平台自動與手動下載訊息格式、長文補發與媒體比例規範 |
| [封存、追蹤關係與網頁檢視器](docs/architecture/archive-viewer.md) | 三平台追蹤關係 SQLite、Archive Viewer v2 與部署方式 |
| [Telegram 控制面與 Local Bot API](docs/operations/telegram.md) | 私人選單、多使用者授權、每日摘要、收據與 429 機制、Local Bot API 遷移 |
| [Instagram 操作與封存細節](docs/operations/instagram.md) | 封存佈局與舊版遷移、手動下載與 DASH 合併、`checkpoint_required` 處理與追蹤關係 |
| [X／Twitter 整合](docs/operations/x.md) | 雙引擎架構、缺口自動補抓、twscrape 帳號池、ALT 擷取、歷史回補與排障 |
| [TikTok 整合](docs/operations/tiktok.md) | 共用 VPN、LIVE 錄影、Catalog 內容與追蹤關係、hard link 修復與橫躺錄影旋轉工具 |
| [TikTok Catalog 可靠性與排障](docs/operations/tiktok-catalog.md) | 匿名／登入雙 Context 隔離、Profile 鎖、SQLite 保護、空本文決策樹與備援來源 |
| [封存匯出](docs/operations/archive-export.md) | ZIP64 打包、24 小時 HTTPS 下載、Cloudflare Tunnel 安全部署與排障 |
| [NAS 執行環境與維運](docs/operations/nas.md) | 開機自動恢復、快速疊層部署 SOP、named volumes 備份還原、CFS 相容與搬遷排障 |
| [NAS 效能與 I/O 調校](docs/performance/nas-tuning.md) | 非同步寫入、背壓狀態機門檻、Chromium tmpfs 分層、VPN healthcheck 與量測指令 |

參考專案：[tiktok-live-recorder](https://github.com/Michele0303/tiktok-live-recorder)、[twscrape](https://github.com/vladkens/twscrape)、[TelegramSocialDownloader](https://github.com/Senachi124/TelegramSocialDownloader)。

此專案為實驗性個人自動化工具，需隨平台介面變動維護。目前沒有專案整體授權；內含 TikTok 程式碼的授權見 [tiktok/LICENSE](tiktok/LICENSE)。
