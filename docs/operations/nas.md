# NAS 執行環境、部署 SOP 與維運排障

[返回 README](../../README.md) · [文件索引](../README.md) · [NAS 效能與 I/O 調校](../performance/nas-tuning.md)

正式環境運行於 Synology NAS（`/volume1/docker/social-media-stalker`）。本文件記錄 DSM SSH 環境注意、開機自動恢復、快速疊層部署 SOP、完整備份與還原、CPU CFS 相容設定，以及搬遷與日常維運排障。

> 在 DSM 非互動 SSH 環境執行 `docker`／`git` 指令前，通常須先補上 PATH：
> ```sh
> export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
> ```

---

## 一、NAS 開機自動恢復 TikTok

於 DSM **控制台 → 工作排程器 → 新增 → 觸發的任務 → 使用者定義的指令碼**，事件選「**開機**」，執行帳號選擇具 Docker 存取權的 NAS 使用者（例如 `<your-nas-user>`），填入：

```sh
/bin/sh /volume1/docker/social-media-stalker/scripts/restore-tiktok-after-boot.sh
```

腳本只操作既有容器，共用 20 分鐘等待上限，依下列順序確保 VPN、解析器與共用 Telegram 就緒後才啟動相依服務：

```mermaid
flowchart LR
    Boot["NAS 開機觸發排程<br/>restore-tiktok-after-boot.sh"] --> WaitVPN["等待 tiktok-vpn 容器健康"]
    WaitVPN --> WaitRes["等待 tiktok-browser-resolver<br/>HTTP 127.0.0.1:8787 就緒"]
    WaitRes --> WaitTG["等待共用 stalker-telegram<br/>容器健康"]
    WaitTG --> StartTT["依序啟動既有<br/>tiktok-watch 與 tiktok-catalog"]
    Boot -.->|"獨立錄影分支"| Standalone["等待獨立 VPN 後啟動<br/>tiktok-recorder-record-only"]
```

- 退出碼 `1` 代表超過 20 分鐘仍有至少一組未完成，DSM 任務輸出會列出等待中的服務。
- 建立後可在 DSM 手動測試執行一次；若計畫開機後讓 TikTok 維持停機，請先暫時停用此排程任務。

---

## 二、快速疊層部署與更新 SOP

NAS 磁碟 I/O 較慢，直接重跑全量 `docker build`（重裝 `apt-get`／`npm ci`／`pip`／Playwright）會大幅拉長建置時間並影響正在運作的服務。更新前先檢查本機與 NAS 的 Git 狀態，再依變更類型選擇更新路徑：

```mermaid
flowchart TD
    Sync["同步前檢查兩端 git status 與 HEAD<br/>（禁止直接 git reset --hard 或覆蓋 .env*）"] --> Pull["工作目錄乾淨時 git pull --ff-only<br/>（有衝突先備份比對）"]
    Pull --> Preflight["執行 ./igctl preflight 與 ./igctl config --quiet"]
    Preflight --> ChangeType{"本次變動是否包含<br/>Dockerfile* 或套件鎖定檔？"}
    ChangeType -->|"僅改 src/ 或 export_service/（已 bind mount）"| RestartOnly["直接重啟受影響服務<br/>./igctl up -d --no-build {service}"]
    ChangeType -->|"僅改打進映像的應用程式碼（如 tiktok/、x_worker/）"| Overlay["既有映像快速疊層建置<br/>FROM 現有映像 + 精簡 COPY 層"]
    Overlay --> UpNoBuild["./igctl up -d --no-build 啟動受影響服務"]
    ChangeType -->|"有改 Dockerfile*／package*.json／requirements*.txt 或無既有映像"| FullBuild["DOCKER_BUILDKIT=0 ./igctl build {service}<br/>再 up -d 啟動"]
    RestartOnly & UpNoBuild & FullBuild --> Verify["核對 ps、healthcheck、日誌與 lastSuccess"]
```

### 既有映像快速疊層範例（以 `tiktok-catalog` 為例）

```sh
CTX=$(mktemp -d)
mkdir -p "$CTX/tiktok" "$CTX/shared"
cp tiktok/*.py "$CTX/tiktok/"
cp shared/relationship_archive.py "$CTX/shared/"

docker build --pull=false -t social-media-stalker-tiktok-catalog:latest -f - "$CTX" <<'EOF'
FROM social-media-stalker-tiktok-catalog:latest
COPY tiktok/ /app/tiktok/
COPY shared/ /app/shared/
EOF

rm -rf "$CTX"
./igctl up -d --no-build tiktok-vpn tiktok-catalog
./igctl ps -a
```

> 含匯出與 Tunnel 的完整啟動指令請帶上 profile：`./igctl --profile archive-export --profile archive-tunnel up -d --no-build`。更新 `tiktok-catalog` 時切勿使用 `--no-deps`（原因見 [TikTok Catalog 指南](tiktok-catalog.md#22-建置與套用原則)）。

---

## 三、完整備份與災難復原

僅複製專案目錄（`data/`、`downloads/`、`logs/`）**不包含**三個關鍵 Docker named volumes（`social-media-stalker_telegram-local-data`、`social-media-stalker_tiktok-browser-profile`、`social-media-stalker_tiktok-catalog-profile`），其中 `cookies.json` 也不等於完整瀏覽器 Profile。

### 建議備份清單與安全指令

1. **檔案系統與 Hard Link**：同步 `downloads/` 時務必使用 `rsync -aH` 以保留 TikTok 的 hard link 去重。
2. **SQLite 線上熱備份（不鎖死寫入者）**：
   ```sh
   mkdir -p data/backups
   ./igctl exec -T tiktok-catalog python -c 'import sqlite3; s=sqlite3.connect("file:/app/state/tiktok/catalog/catalog.sqlite?mode=ro",uri=True); d=sqlite3.connect("/app/state/tiktok/catalog/catalog.sqlite.bak"); s.backup(d,pages=64,sleep=.05); d.close(); s.close()'
   ```
   （`downloads/relationships/*.sqlite3` 與 `data/x-accounts/accounts.db` 建議同樣於停止對應 Worker 或使用 `sqlite3 .backup` 備份，勿直接複製仍有未提交 WAL 的主檔。）
3. **Docker Named Volumes 備份（須先停止對應容器避免寫入中斷）**：
   ```sh
   for vol in social-media-stalker_telegram-local-data social-media-stalker_tiktok-browser-profile social-media-stalker_tiktok-catalog-profile; do
     docker run --rm -v "${vol}:/src:ro" -v "$PWD/data/backups:/dst" alpine \
       tar -czf "/dst/${vol}.tar.gz" -C /src .
   done
   ```
4. **切勿執行 `./igctl down -v`**，也不要將 `.env*`、Cookies、收據與資料庫備份納入公開位置或 Git。

---

## 四、NAS 專屬設定與專案名稱規範

### CPU CFS 相容設定

若 NAS Docker 核心不支援 CPU CFS quota／period，啟動時會報 `NanoCPUs can not be set`。請於 **NAS 本機 `.env`**（勿提交至 Git）設定：

```dotenv
X_CPU_LIMIT=0
TIKTOK_CATALOG_CPU_LIMIT=0
```

`0` 會停用兩個服務的 CPU 配額（保留記憶體限制）；套用前先以 `./igctl preflight` 驗證，不須重建映像即可執行 `up -d --no-build`。

### TikTok Catalog 的 NAS 資源與環境設定

- NAS `.env` 可使用 `TIKTOK_CATALOG_FREEZE_IDLE=0` 保持帳號切換時腳本可執行；每輪結束仍會切回 `about:blank` 釋放記憶體。
- `docker/compose.tiktok.yml` 將 `/tmp` 掛載為 256 MiB tmpfs，並將 Chromium 快取掛載為 32 MiB tmpfs；登入 Profile 維持保存於 named volume。
- 若將 `TIKTOK_CATALOG_MEMORY_LIMIT` 調至主機 `/proc/meminfo` 的 MemTotal（例如 6 GB RAM 主機約 `6056730624` bytes），硬體記憶體變動時須重新核對。舊核心上動態調高 RAM 限制須先調高 RAM+swap 總額再調高 RAM，並核對實際 cgroup 數值而非只看 `docker inspect`。
- `gallery-dl` 以函式庫呼叫時使用不輸出私密資料的客製 `LoggerAdapter`，避免解析失敗觸發缺少 `traceback` 的 `AttributeError`。

### Compose 專案名稱

`docker-compose.yml` 預設專案名稱為 `social-media-stalker`（容器命名 `social-media-stalker-<服務名稱>-1`）。切勿以 `COMPOSE_PROJECT_NAME` 或 `-p` 切回舊名稱 `ig-story-stalker`，以免誤啟動舊資料卷產生雙重 writer。

### 看門狗服務更名遷移

看門狗服務已由舊名稱（`ig-watchdog`）更名為 `social-media-stalker-watchdog`，並擴充為獨立監測全部 stalker 服務。既有持久化狀態目錄 `data/watchdog/` 完全相容且不須搬遷，但升級部署時須停止並移除舊服務殘留容器（避免雙重看門狗同時讀寫 `data/watchdog/`）：

```sh
./igctl preflight
./igctl config --quiet
# 首次更名後 Compose 使用新的映像名稱，必須先建置。
DOCKER_BUILDKIT=0 ./igctl build social-media-stalker-watchdog
./igctl up -d --no-build --remove-orphans social-media-stalker-watchdog ig-watch stalker-telegram
```

看門狗每隔 `WATCHDOG_POLL_INTERVAL_SECONDS` 秒輪詢（預設 30，上限 60），自身及同伴心跳期限為 180 秒。Telegram 直連備援沿用連續失敗門檻與冷卻期。Viewer 首次回應 503 且 `ready=false` 時已納入監控。明確設定 `ARCHIVE_EXPORT_ENABLED=0` 或 `WATCHDOG_ARCHIVE_VIEWER_ENABLED=0` 會忽略對應服務的舊心跳與容器快照。

Resolver 取得解析鎖後若 180 秒仍未完成，HTTP `/health` 回傳 503，心跳檔記錄 `stuck`。閒置及排隊時間不計。即使舊映像已有心跳檔，仍須以既有映像疊層更新 `tiktok/browser-resolver/resolver.py` 並執行 `./igctl up -d --no-build tiktok-vpn tiktok-browser-resolver`（詳見本文件「快速疊層部署與更新 SOP」）。若需在維護期間暫時靜音個別服務告警，可於 NAS `.env` 設定 `WATCHDOG_MUTED_SERVICES`（逗號分隔服務名稱）。

---

## 五、高頻維運排障

### 搬遷後 Telegram 無回應

健康檢查的 `pollOk` 僅代表 API 輪詢成功，不保證訊息被處理。若搬遷時未帶走原 `telegram-local-data` volume，新實例產生的 `update_id` 可能小於 `data/control/settings.json` 內記錄的 `offset`，導致控制器靜默略過所有新訊息：

1. 確認 Bot 身分、私人聊天白名單、未殘留舊 Webhook，且沒有其他機器同時登入同一 Bot 的 Local Bot API。
2. 停止唯一的 `stalker-telegram` 後，以不含 `offset` 的 `getUpdates` 查詢實際待收編號（勿使用負 offset）。
3. 確認編號斷層後，先備份 `data/control/settings.json`，僅在停止期間修正 `offset` 並保留所有訂閱與收據。
4. 重啟後驗證 `offset` 前進、回覆佇列清空，並實測 `/menu`。

### TikTok Catalog 搬遷或重建 VPN 後瀏覽器無法啟動

`TIKTOK_BROWSER_START_FAILED` 常見於 profile 複製或重建 `tiktok-vpn`（導致 hostname 改變）後，持久 Profile 殘留指向舊 hostname／PID 的 `SingletonLock`、`SingletonSocket`、`SingletonCookie` symlink：

1. 停止 `tiktok-catalog` 與任何 `tiktok-login` 容器，確認沒有任何瀏覽器 writer。
2. 確認確實是失效的舊 hostname symlink 後，備份並只移除這三個鎖定連結；**保留 Cookies、`.cookie-version`、`Default/` 與其餘資料，切勿刪除整個 Profile**。
3. 若曾以臨時容器測試同一個 Profile，結束後也須再次清理該臨時容器留下的鎖定連結。
4. 重啟後確認各帳號 `consecutiveFailures=0`、`lastSuccess` 更新且容器健康。

### Cookie 版本相同仍失去登入狀態

`.cookie-version` 相同僅表示來源檔案未變，不保證瀏覽器內仍持有有效登入 Cookies（可能導致 Profile／Story 成功，但貼文 API 回傳 HTTP 200 空內容）。啟動時程式會核對實際瀏覽器 Cookies：版本相同但缺登入 Cookie 時會自動補齊缺少名稱並保留裝置 Token；若已持有人工登入 Session 則完整保留。部署驗證務必核對各串流 `lastSuccess` 晚於部署時間且失敗數歸零。

### Telegram 按鈕延遲原因

NAS 實測 7 KB 設定檔單次 fsync 約 137–1168 ms，遠高於 Local Bot API 暖機後的 3–5 ms。系統已透過 15 秒健康檔 heartbeat、共用 API 排程不預支未來時段、互動回覆優先於媒體上傳，以及將可重放按鈕確認併入下一筆選單 checkpoint 來壓低延遲。日誌中的 `TELEGRAM_REPLY_SENT`（`queueMs`、`elapsedMs`）僅涵蓋本機控制器處理耗時，不含使用者點擊至 Telegram 送達本機的網路延遲。
