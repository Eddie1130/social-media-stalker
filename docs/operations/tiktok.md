# TikTok LIVE 錄影與內容監控整合指南

[返回 README](../../README.md) · [文件索引](../README.md) · [TikTok Catalog 可靠性與排障](tiktok-catalog.md) · [Telegram 控制與操作](telegram.md)

本專案提供兩組互不干擾的 TikTok 服務，共用同一個 `tiktok-vpn`（Surfshark OpenVPN）網路命名空間與 Telegram Bot：

- **LIVE 錄影鏈（`tiktok-watch`＋`tiktok-browser-resolver`）**：即時監控開播、並行錄製直播為 faststart MP4、超大影片自動 stream copy 分段，並推送開播與錄影完成通知。
- **內容監控鏈（`tiktok-catalog`＋`tiktok-login`）**：監控貼文／照片輪播、轉發、Story、個人資料變更、選用公開讚好、每日追蹤關係快照，以及聊天室手動貼連結下載。

---

## 一、共用 VPN 網路與雙工作負載架構

```mermaid
flowchart TB
    subgraph VPN["tiktok-vpn（Gluetun / Surfshark OpenVPN，禁止未經 VPN 外洩）"]
        Net["共享網路命名空間＋轉發本機 noVNC :6081"]
    end

    subgraph LiveChain["LIVE 錄影鏈（獨立運行，不受 Catalog 重啟影響）"]
        Resolver["tiktok-browser-resolver<br/>127.0.0.1:8787（獨立 Profile Volume）"]
        Watch["tiktok-watch（linux/amd64）<br/>開播偵測、無上限並行錄影與 FFmpeg 轉檔分段"]
        Watch -->|"串流解析備援"| Resolver
    end

    subgraph CatalogChain["內容與關係監控鏈（共用 tiktok-catalog-profile）"]
        Catalog["tiktok-catalog<br/>單一 SQLite 寫入者＋常駐 Chromium＋gallery-dl"]
        Login["tiktok-login（profile: tiktok-login）<br/>noVNC :6081 人工登入與 CAPTCHA 驗證"]
        Catalog -.->|"經 .catalog-owner.lock 互斥"| Login
    end

    VPN -.->|"network_mode: service:tiktok-vpn"| LiveChain & CatalogChain
    Cookies["data/tiktok/cookies.json<br/>（LIVE 可選獨立 Cookie 檔）"] -->|"唯讀"| Resolver & Watch & Catalog & Login
    Watch -->|"downloads/tiktok/{帳號}/live/"| DL["downloads/"]
    Catalog -->|"downloads/tiktok/ 與 relationships/tiktok.sqlite3"| DL
```

> IG 與 X 不經過此 VPN。`tiktok-watch` 映像上游（[tiktok-live-recorder](https://github.com/Michele0303/tiktok-live-recorder)，MIT 授權見 [tiktok/LICENSE](../../tiktok/LICENSE)）固定於驗證過的 `linux/amd64` digest；ARM 主機需 Docker 模擬支援。

---

## 二、私密設定與首次啟動

### 1. VPN、Local Bot API 與 Cookies

- **`.env.tiktok`**（範本 `.env.tiktok.example`，權限 `0600`）：填入 Surfshark OpenVPN service 憑證（`OPENVPN_USER`、`OPENVPN_PASSWORD`、`SERVER_COUNTRIES`）及 Local Bot API 所需的 `TELEGRAM_API_ID`、`TELEGRAM_API_HASH`。
- **TikTok Cookies**（`data/tiktok/cookies.json`，目錄權限 `0700`）：支援名稱對值物件格式，匯入時亦支援 Chrome 陣列格式。
- **LIVE 獨立 Cookie（選用）**：若希望 `tiktok-watch` 使用獨立帳號 Cookie，於 `.env` 設定 `TIKTOK_LIVE_WATCH_COOKIE_PATH=./data/tiktok/live-watch-cookies.json`（權限 `0600`），此設定僅套用於直播錄影 Worker。
- **既有 Telegram Bot 遷移**：若從雲端 Bot API 首次切換，請先依 [Telegram 控制指南：Local Bot API 遷移](telegram.md#五local-bot-api-與從雲端-api-首次遷移)完成雲端 `logOut`。

### 2. 啟動與升級服務

若已有直播正在錄影或上傳，請待錄影結束再重建 `tiktok-vpn`。更新 `tiktok-catalog` 時**切勿**使用 `--no-deps tiktok-catalog`（`igctl` 會主動攔截，因為 `network_mode: service:tiktok-vpn` 必須納入 VPN 服務）：

```sh
./igctl preflight
./igctl config --quiet
./igctl build tiktok-watch tiktok-browser-resolver tiktok-catalog stalker-telegram
./igctl up -d telegram-bot-api tiktok-vpn tiktok-browser-resolver tiktok-watch tiktok-catalog stalker-telegram
./igctl ps
```

日常單獨升級 `tiktok-catalog` 與 `x-watch` 請使用：

```sh
./igctl build tiktok-catalog
./igctl up -d --no-build tiktok-vpn tiktok-catalog x-watch
```

---

## 三、LIVE 錄影行為與恢復

- **Telegram 操作**：在私人聊天輸入 `/ttadd alice` 新增訂閱，於帳號選單獨立切換「開播通知」與「完成後傳送影片」（預設皆開啟）。關閉通知不中斷本機錄影；最後一位訂閱者退訂後，正在錄影的場次會錄完再停止監控，既有檔案不刪除。
- **並行與解析**：多人訂閱同一帳號只錄一次；所有開播帳號同時錄製（無並行場數硬上限，視主機網路／磁碟／RAM 而定）。保留 `native API → TikRec / browser resolver` 備援與直播結束再確認；瀏覽器解析串行，MP4 轉檔與分段採獨立序列佇列。
- **手動連結支援**：分享連結帶有數字 `room_id` 且依帳號查無房間時，Worker 可透過該 `room_id` 驗證房間確實屬於指定帳號且開播中後錄製。
- **大檔無損分段**：完整錄影存放於 `downloads/tiktok/<帳號>/live/<錄影開始時間>_JST_<直播ID>.mp4`（時間為本機偵測開錄的 JST）。超過 **1,900 MB** 時保留原檔並額外以 FFmpeg stream copy 產生 `_parts/` 分段，不重新編碼。
- **中斷與恢復**：`data/watch/tiktok/captures/` 保存錄影中 metadata、`processing/` 保存待轉檔工作、`events/` 保存待傳事件、`data/control/tiktok/x-delivery.json` 保存個人收據。強制停止重啟後會嘗試轉檔保留的原始片段並通知中斷；停機期間無法補錄直播。

---

## 四、帳號內容監控（`tiktok-catalog`）與追蹤關係

### 監控範圍與封存策略
- **支援項目**：貼文／照片輪播、轉發（Repost）、Story、個人資料變更（含 A→B→A 回復皆保存快照）、選用公開讚好（預設關閉），以及聊天室直接貼上的 `/@帳號/video/ID`、`/@帳號/photo/ID`、`vm.tiktok.com`、`vt.tiktok.com`、`tiktok.com/t/` 手動連結下載。
- **起始排程間隔**：Story 120 秒、貼文／轉發 300 秒、個人資料 1,800 秒、公開讚好 600 秒（遇限流或錯誤各自獨立退避，不清空其他類型歷史）。
- **首次靜默基準與改名穩定**：貼文與轉發首次逐頁靜默封存建立基準；Story 加入時若仍存活則即時通知。帳號改名仍沿用數字 user ID 對應資料夾；若舊帳號名無法再解析，請於 Telegram 改訂閱新名稱。
- **批次下載與單筆待補查（`unresolved`）**：每輪最多派工 50 筆（派工期限 15 秒，已啟動的下載會跑完）、最多 3 個並行下載工作（Story 優先、同原作 ID 循序去重，受 `ARCHIVE_PRESSURE_ENABLED` 背壓調控）。若單筆項目缺播放網址但有有效 ID，會獨立存入 SQLite 為 `unresolved` 並退避補查，不卡住同頁分頁前進，亦於 `/status` 顯示「N 筆待補查」。
- **連續 3 次告警原則**：可恢復的查詢、下載、補查與轉檔錯誤連續失敗 3 次才告警，恢復後自動刪除原異常訊息；CAPTCHA、登入失效、磁碟滿或權限問題則立即通知。
- **每日追蹤關係封存**：啟用 `TIKTOK_RELATIONSHIPS_ENABLED=1`（預設）時，`tiktok/catalog_relationships.py` 透過已登入的 Catalog 瀏覽器每輪完成後約 24 小時掃描追蹤者與追蹤中名單，寫入 `downloads/relationships/tiktok.sqlite3`（TikTok 網頁端可能僅回傳前 5,000 筆）。

### 封存目錄與 Hard Link 去重架構

為避免多帳號轉發同一原作重複佔用磁碟空間，Catalog 採 `account-media-flat`（version 3）佈局，將原作媒體統一放在帳號的平面 `media/` 下，各分類目錄透過 hard link 指向同一份實體檔案：

```mermaid
flowchart LR
    Orig["downloads/tiktok/{帳號}/media/{原作ID}_01.mp4<br/>（唯一實體檔案，跨帳號同原作共享 inode）"]
    Posts["posts/{ID}/metadata.json、caption.txt<br/>＋硬連結指向媒體"]
    Reposts["reposts/{ID}/metadata.json、caption.txt<br/>＋硬連結指向媒體"]
    Stories["stories/{ID}/..."]
    Likes["likes/{ID}/..."]
    Parts["超大影片超過 1900 MB 額外產生 _parts/"]

    Posts -.->|"hard link"| Orig
    Reposts -.->|"hard link"| Orig
    Stories -.->|"hard link"| Orig
    Likes -.->|"hard link"| Orig
    Orig --> Parts
```

- **聊天室手動連結**：另存於 `downloads/tiktok/manual/<帳號>/posts/<ID>/`（媒體快取位於 `manual/<帳號>/media/`）。
- **低資源與快取控制**：Catalog 僅保留單一工作分頁、攔截圖片／影音／字型、關閉 Back/Forward Cache，每輪排程結束切回 `about:blank` 釋放 renderer 記憶體，並依 `TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS`（預設 3,600 秒）定期重建瀏覽器。`Default/Cache` 與 `Default/Code Cache` 掛載為 32 MiB tmpfs（詳見 [NAS 效能與 I/O 調校](../performance/nas-tuning.md)）。
- **SQLite 狀態**：`data/watch/tiktok/catalog/catalog.sqlite` 與 `.required` 不可刪除；備份請停止 Catalog 或使用 SQLite online backup。

---

## 五、HTTP 403／CAPTCHA 與人工登入（`tiktok-login`）

遭遇 `TIKTOK_BROWSER_HTTP_403` 或 `TIKTOK_CAPTCHA_REQUIRED` 時，系統會鎖定受影響工作階段並保留狀態，不會清空歷史。需要透過 noVNC 完成人工登入或驗證時：

```sh
# 1. 先停止 tiktok-catalog（與 tiktok-login 共用 profile 並以 .catalog-owner.lock 互斥；LIVE worker 不需停止）
./igctl stop tiktok-catalog

# 2. 啟動互動登入容器
./igctl --profile tiktok-login build tiktok-login
./igctl --profile tiktok-login run --rm tiktok-login
```

1. 開啟 `http://127.0.0.1:6081/vnc.html`（遠端 NAS 先建立 SSH tunnel：`ssh -L 6081:127.0.0.1:6081 <user>@<nas>`），輸入 `.env` 的 `VNC_PASSWORD`。
2. 完成 TikTok 登入或驗證後按 `Ctrl-C` 等待容器完全退出。
3. 重新啟動 `./igctl up -d --no-build tiktok-vpn tiktok-catalog`。

> 登入結果保存於獨立 `tiktok-catalog-profile` named volume。更深入的匿名公開貼文模式、空本文排查與 Profile 鎖處理，請見 [TikTok Catalog 可靠性與排障指南](tiktok-catalog.md)。

---

## 六、維運輔助工具

### 1. 修復搬移後失去的 Hard Link（`tiktok/archive_links.py`）

搬移檔案若未加 `rsync -aH` 保留 hard link，可用本工具檢查並原子修復（僅在 SHA-256 完全相同時建立 hard link，不改動不同內容或 symlink）：

```sh
# 先預覽（報告檔須為尚不存在的檔名）
python3 tiktok/archive_links.py --root downloads --report /tmp/tiktok-links-preview.jsonl

# 正式套用前須停止 tiktok-catalog
./igctl stop tiktok-catalog
python3 tiktok/archive_links.py --root downloads --report /tmp/tiktok-links-apply.jsonl --apply
./igctl up -d --no-build tiktok-vpn tiktok-catalog
```

### 2. 修復橫躺的 LIVE 錄影檔（`scripts/rotate_recording.py`）

部分 TikTok LIVE 串流編碼時像素旋轉 90° 但未帶 rotation metadata，導致播放器顯示橫躺。`scripts/rotate_recording.py` 會以 FFmpeg 逆時針旋轉畫面（`libx264 crf=20 +faststart`、音訊 `-c:a copy`），預設以 hard link 保留原檔為 `.<檔名>.orig.mp4`：

```sh
# 先用 --dry-run 預覽指令（NAS 可在含 ffmpeg 的容器內執行）
python3 scripts/rotate_recording.py --rotate 90 --dry-run /downloads/tiktok/alice/live/20261123_180256_JST_7400000000000000001.mp4

# 實際逆時針旋轉 90 度（支援 90 / 180 / 270；加 --no-keep-original 不留原檔備份）
python3 scripts/rotate_recording.py --rotate 90 /downloads/tiktok/alice/live/20261123_180256_JST_7400000000000000001.mp4
```

---

## 七、TikTok 環境變數速查表

> Compose 變數替換（如 CPU／RAM、ports、volume 路徑與部分開關）讀取根目錄 **`.env`**；容器內部 `env_file` 憑證讀取 **`.env.tiktok`**。若兩份檔案同時定義相同變數，以 `.env` 傳入 Compose `environment:` 的值為準。

| 變數 | 設定檔 | 預設值 | 用途 |
| --- | --- | --- | --- |
| `OPENVPN_USER` / `OPENVPN_PASSWORD` / `SERVER_COUNTRIES` | `.env.tiktok` | `Japan` | Surfshark OpenVPN 憑證與出口國家 |
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | `.env.tiktok` | 必填 | Local Bot API 憑證 |
| `TIKTOK_TARGET_USERNAMES` | `.env` | 空白 | 首次初始化匯入擁有者的初始 TikTok 訂閱 |
| `TIKTOK_LIVE_WATCH_COOKIE_PATH` | `.env` | `./data/tiktok/cookies.json` | 專供 `tiktok-watch` 使用的獨立 Cookie 檔路徑 |
| `TIKTOK_LOGIN_BIND_ADDRESS` / `TIKTOK_LOGIN_PORT` | `.env` | `127.0.0.1` / `6081` | 互動登入 noVNC 綁定位址與連接埠 |
| `TIKTOK_CATALOG_CPU_LIMIT` / `TIKTOK_CATALOG_MEMORY_LIMIT` | `.env` | `2.0` / `1536m` | Catalog 資源上限（NAS 無 CFS quota 時 CPU 設 `0`） |
| `TIKTOK_CATALOG_BROWSER` | `.env` | `1` | 啟用瀏覽器讀取器（`0` 僅 HTTP） |
| `TIKTOK_CATALOG_ANONYMOUS_POSTS` | `.env` | `1` | 公開貼文採獨立匿名 context；`0` 改回持久登入 context |
| `TIKTOK_CATALOG_FREEZE_IDLE` | `.env` | `1` | 請求間凍結頁面腳本（NAS 環境可設 `0`） |
| `TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS` | `.env` | `3600` | 瀏覽器定時重建週期（`0` 停用，範圍 `300–86400`） |
| `TIKTOK_CATALOG_QUERY_TIMEOUT_SECONDS` | `.env` | `180` | 單次瀏覽器查詢總超時上限 |
| `TIKTOK_CATALOG_POST_REQUEST_GAP_SECONDS` | `.env` | `0` | 全帳號排程貼文查詢最短間隔秒數（限流調慢用） |
| `TIKTOK_CATALOG_POST_POLL_TEST_SECONDS` | `.env` | `0` | 單帳號貼文輪詢測試間隔（`0` 維持原排程） |
| `TIKTOK_RELATIONSHIPS_ENABLED` | `.env` | `1` | 每日追蹤者／追蹤中快照開關 |
| `ARCHIVE_PRESSURE_ENABLED` | `.env` | `1` | 共用 NAS I/O 背壓控制 |

---

## 八、本機驗證

```sh
npm test
npm run test:python
python3 -m unittest discover -s test/python -p 'test_tiktok*.py' -v
python3 -m compileall -q tiktok
./igctl config --quiet
```

（若本機安裝 `ruff`，另可執行 `ruff check tiktok/catalog*.py test/python/test_tiktok_catalog.py`。）離線測試涵蓋 FFmpeg 轉檔分段、分頁 checkpoint、去重與通知邏輯，但無法取代真實 VPN、TikTok 直播與登入工作階段的線上驗證。
