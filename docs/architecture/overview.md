# 專案架構與完整細節圖表

[返回 README](../../README.md) · [文件索引](../README.md)

本文件說明 `social-media-stalker` 的端到端運作原理、Compose 疊加與容器網路／儲存拓撲、Telegram 控制面與 IPC 隔離配送、三大平台內部模組管線，以及匯出服務、共用基礎設施、維運腳本與 CI 測試結構。

---

## 1. 全專案運作原理全景圖（端到端控制流、資料流與隔離邊界）

整個系統採用**「單一控制面＋多平台獨立 Worker＋檔案系統安全邊界＋獨立看門狗」**的設計，確保單一平台異常、VPN 斷線或瀏覽器重啟都不會阻塞 Telegram 互動選單，也不會造成資料遺失或跨平台干擾：

1. **互動與授權層**：所有白名單使用者皆透過同一個 Telegram Bot（經內部 `telegram-bot-api` Local Bot API，單檔上限 2,000 MB）發送指令、切換通知或貼上連結。`stalker-telegram` 是唯一輪詢 Bot 更新並寫入 `data/control/settings.json` 的寫入者。
2. **跨容器同步與監控層**：各平台 Worker（`ig-watch`、`x-watch`、`tiktok-watch`、`tiktok-catalog`）以**唯讀**方式讀取 `data/control/` 取得目前所有使用者的聯集訂閱清單與待下載連結，各自在專屬網路與執行環境中抓取內容。同一帳號即使多人訂閱也只抓取並封存一次。
3. **先落地、後事件配送**：各平台 Worker 一律先將媒體與文案寫入 `downloads/`，將追蹤關係快照寫入 `downloads/relationships/*.sqlite3`，再把待配送事件寫入 `data/watch/` 並更新健康檔。即使使用者關閉通知，本機封存仍持續進行。
4. **IPC 隔離配送與看門狗**：`stalker-telegram` 透過 `DeliveryBroker` 以子程序隔離執行媒體上傳，為每位訂閱者獨立維護傳送收據（`data/control/`），並套用 I/O 背壓與互動回覆優先排程；`social-media-stalker-watchdog` 作為獨立容器監測全套 stalker 服務的健康狀態，支援已知降級豁免、去重冷卻與恢復通知，若控制面失效可直接走備援告警通知擁有者。
5. **選用對外匯出**：需要打包歷史檔案時，啟用 `archive-export`（唯讀掛載 `downloads/`、`data/watch/`、`data/control/`）與 `archive-tunnel`（`cloudflared`），提供 24 小時單次隨機 token HTTPS 下載連結。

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

---

## 2. 容器部署、Compose 疊加與儲存拓撲

管理入口 [`igctl`](../../igctl) 會以 `--project-directory .` 合併根目錄的 [`docker-compose.yml`](../../docker-compose.yml) 與 `docker/` 下的 5 份疊加檔（`compose.watch.yml`、`compose.health.yml`、`compose.x.yml`、`compose.tiktok.yml`、`compose.export.yml`），並透過 `./igctl preflight` 在部署前檢查主機是否支援 Docker CPU CFS quota。

```mermaid
flowchart TB
    subgraph ControlCLI["編排與主機管理入口"]
        igctl["igctl（合併 6 份 Compose 檔＋preflight CPU 配額檢查）"]
        envfiles["環境設定檔：.env / .env.telegram / .env.tiktok"]
        igctl --> envfiles
    end

    subgraph CoreServices["共用控制面、Bot API 與看門狗"]
        tgapi["telegram-bot-api（aiogram/telegram-bot-api:10.3 | :8081）"]
        tgbot["stalker-telegram（docker/Dockerfile.telegram | Node 22 + FFmpeg）"]
        watchdog["social-media-stalker-watchdog（docker/Dockerfile.watchdog | Node 22）"]
        tgbot <-->|"HTTP :8081"| tgapi
    end

    subgraph IGServices["Instagram 服務群"]
        igwatch["ig-watch（docker/Dockerfile + compose.health.yml | tmpfs 快取）"]
        igcheck["ig-check（docker/Dockerfile | check-session / guard-selftest）"]
        iglogin["ig-login（profile: login | docker/Dockerfile.login | noVNC :6080）"]
    end

    subgraph XServices["X / Twitter 服務"]
        xwatch["x-watch（docker/Dockerfile.x | Node 22 + twscrape 0.21.0 | 0.5 CPU / 768m）"]
    end

    subgraph TikTokVPN["TikTok 共享 VPN 命名空間（network_mode: service:tiktok-vpn）"]
        ttvpn["tiktok-vpn（qmcgaw/gluetun:latest | Surfshark OpenVPN | :6081）"]
        ttresolver["tiktok-browser-resolver（Playwright Chromium | 127.0.0.1:8787）"]
        ttwatch["tiktok-watch（docker/Dockerfile.tiktok | linux/amd64 | LIVE 錄影）"]
        ttcatalog["tiktok-catalog（docker/Dockerfile.tiktok-catalog target=catalog | tmpfs 快取 | 2.0 CPU / 1536m）"]
        ttlogin["tiktok-login（profile: tiktok-login | target=login | noVNC :6081）"]
        ttwatch -->|"HTTP 127.0.0.1:8787"| ttresolver
    end

    subgraph ExportServices["選用匯出服務（預設由 profile 關閉）"]
        exporter["archive-export（profile: archive-export | docker/Dockerfile.export | :8090）"]
        tunnel["archive-tunnel（profile: archive-tunnel | cloudflared:2026.2.0 | read_only）"]
        tunnel -->|"代理轉發 :8090"| exporter
    end

    subgraph Storage["主機 Bind Mounts 與 Docker Named Volumes"]
        d_prof["data/profile/（IG Chromium Profile）"]
        d_ctrl["data/control/（個人設定、收據、.broker-upload、health.json）"]
        d_watch["data/watch/（佇列、封存索引、平台 health.json、io-pressure.json）"]
        d_wd["data/watchdog/（告警狀態與 watchdog health.json）"]
        d_x["data/x-accounts/accounts.db（twscrape 帳號池）"]
        d_tt["data/tiktok/cookies.json（可選 live-watch-cookies.json）"]
        d_exp["data/exports/（ZIP 檔、連結狀態與 export health.json）"]
        d_cf["data/cloudflare/tunnel-token"]
        dl_dir["downloads/（instagram/、x/、tiktok/、relationships/*.sqlite3）"]
        logs_dir["logs/（本機稽核與 GUI 日誌）"]
        vol_tg["Volume: telegram-local-data"]
        vol_ttb["Volume: tiktok-browser-profile"]
        vol_ttc["Volume: tiktok-catalog-profile"]
    end

    igwatch & xwatch & ttwatch & ttcatalog -->|"唯讀訂閱與申請"| d_ctrl
    igwatch & xwatch & ttwatch & ttcatalog -->|"寫入進度、事件與健康"| d_watch
    igwatch & xwatch & ttwatch & ttcatalog -->|"寫入媒體與關係 SQLite"| dl_dir
    tgbot <-->|"讀寫設定與收據"| d_ctrl
    tgbot -->|"讀取待配送事件"| d_watch
    tgbot -->|"唯讀媒體檔"| dl_dir
    tgbot -->|"讀取看門狗狀態"| d_wd
    tgapi --> vol_tg
    tgapi -->|"唯讀"| dl_dir
    watchdog <-->|"讀寫告警"| d_wd
    watchdog -->|"監測健康"| d_watch
    watchdog -->|"唯讀"| d_ctrl
    watchdog -->|"唯讀"| d_exp
    igwatch & igcheck & iglogin <--> d_prof
    igwatch & igcheck & iglogin --> logs_dir
    xwatch <--> d_x
    ttresolver & ttwatch & ttcatalog & ttlogin -->|"唯讀"| d_tt
    ttresolver <--> vol_ttb
    ttcatalog & ttlogin <--> vol_ttc
    exporter -->|"唯讀"| dl_dir & d_watch & d_ctrl
    exporter <--> d_exp
    tgbot -->|"唯讀匯出報告"| d_exp
    tunnel -->|"唯讀"| d_cf
```

唯讀網頁封存檢視器位於 `viewer/`，透過 `archive-viewer` profile 啟用。部署與 API 見 [封存、追蹤關係與網頁檢視器](archive-viewer.md)。

---

## 3. Telegram 控制面、IPC 隔離配送與看門狗

`stalker-telegram`（`src/telegram/telegram-control.mjs`）以 `DeliveryBroker`（`src/telegram/telegram-delivery-broker.mjs`）透過 `fork()` 建立獨立配送子程序（`src/telegram/telegram-delivery-worker.mjs`），在 IPC 邊界驗證過濾後的環境變數、收件資格與檔案 `realpath` 白名單，避免背景媒體上傳阻塞選單按鈕回覆。`social-media-stalker-watchdog`（`src/shared/watchdog.mjs` 與 `src/shared/watchdog-monitor.mjs`）則獨立監測所有 stalker 服務的健康檔與選用 HTTP 健康端點，對已知降級狀態不洗版告警，在控制服務失效時經 `src/telegram/telegram-fallback.mjs` 直接發送備援告警。

```mermaid
flowchart LR
    subgraph TelegramControl["stalker-telegram 主程序（src/telegram/telegram-control.mjs）"]
        tctrl["telegram-control.mjs<br/>輪詢更新、背壓發布與狀態協調"]
        tmenu["telegram-menu.mjs<br/>選單路由與白名單授權"]
        pmenu["platform-menu.mjs"]
        xmenu["src/x/x-menu.mjs"]
        ttmenu["src/tiktok/tiktok-menu.mjs"]
        tclient["telegram-client.mjs<br/>API 用戶端與 429 排程"]
        tep["telegram-endpoint.mjs<br/>Local／Cloud 端點與大小上限"]
        treplies["telegram-replies.mjs<br/>互動回覆優先與原訊息編輯"]
        tstore["telegram-state-store.mjs<br/>src/shared/atomic-state-store.mjs"]
        tset["telegram-settings.mjs<br/>整合 IG／X／TikTok 個人設定"]
        astat["admin-status.mjs → platform-status.mjs<br/>src/x/x-history-status.mjs / x-status.mjs"]
        aexp["src/shared/archive-export.mjs<br/>匯出請求與報告匯入"]

        tctrl --> tmenu & tclient & treplies & tstore & tset & astat & aexp
        tmenu --> pmenu & xmenu & ttmenu & tset & aexp
        tclient --> tep
        tstore --> tset
    end

    subgraph BrokerBoundary["IPC 配送隔離邊界（fork＋受限環境＋realpath 白名單）"]
        broker["telegram-delivery-broker.mjs<br/>DeliveryBroker"]
        dworker["telegram-delivery-worker.mjs<br/>隔離配送子程序"]
        broker <-->|"IPC：settings / prepare / request / result / health"| dworker
    end

    subgraph DeliveryModules["子程序內部配送模組"]
        tupload["telegram-upload.mjs（prepareUploads）"]
        igdeliv["telegram-delivery.mjs（IG 通知與每日摘要）"]
        mdeliv["src/instagram/manual-delivery.mjs（手動相簿與降級）"]
        xdeliv["src/x/x-delivery.mjs（X 貼文與分段文字）"]
        ttdeliv["src/tiktok/tiktok-delivery.mjs + tiktok-content-files.mjs"]
        tnotices["telegram-notices.mjs（異常訊息追蹤與恢復自動刪除）"]
        vattr["src/shared/video-attributes.mjs（ffprobe 比例與封面）"]

        dworker --> tupload & igdeliv & mdeliv & xdeliv & ttdeliv
        igdeliv & xdeliv & ttdeliv --> tnotices
        mdeliv & xdeliv & ttdeliv --> vattr
    end

    subgraph WatchdogProc["social-media-stalker-watchdog 容器（src/shared/watchdog.mjs）"]
        wd["watchdog.mjs + watchdog-monitor.mjs（監控全套服務健康與告警路由）"]
        wdfb["src/telegram/telegram-fallback.mjs（直接備援告警）"]
        wd --> wdfb
    end

    tctrl --> broker
    broker -->|"client.call()＋openAsBlob"| tclient
    dworker <-->|"讀取待配送事件並更新個人收據"| d_ctrl_watch["data/control + data/watch"]
    wd -->|"寫入 /app/watchdog-state/health.json"| wdfb
```

---

## 4. Instagram 與 X／Twitter 內部模組與管線

- **Instagram（`ig-watch`、`ig-check`、`ig-login`）**：由 `src/instagram/watch-supervisor.mjs` 監管 `src/instagram/watch-media.mjs` 的心跳、超時與退避重啟；內部循序共用同一個登入 Chromium Profile，負責 Story 輪詢、GraphQL 貼文／精選掃描、手動連結下載（含 FFmpeg DASH stream copy 合併）與每日追蹤關係快照。所有瀏覽器請求皆經過 `src/instagram/network-guard.mjs` 唯讀允許清單，阻擋已知的 Story seen／read 寫入請求。
- **X／Twitter（`x-watch`）**：`src/x/x-watch.mjs` 透過 FxTwitter 進行日常時間軸監控與單篇連結下載，並視需求派發 `/opt/x-python`（`twscrape==0.21.0`）子程序處理歷史回補（`x_worker/x_history_worker.py`）、JSONL 媒體擷取（`x_worker/extract_x_archive.py`）與追蹤關係快照（`x_worker/x_relationships.py`）。

```mermaid
flowchart TB
    subgraph IGSubsystem["Instagram 子系統（src/instagram/）"]
        sup["watch-supervisor.mjs<br/>監控 stdout JSON、期限、心跳與退避重啟"]
        wm["watch-media.mjs<br/>多帳號輪巡、背壓控流與事件發布"]
        sup -->|"spawn detached node"| wm

        subgraph IG_Story["Story 擷取與封存"]
            ws["watch-story.mjs（save / fetchStories）"]
            fs["fetch-story.mjs（Playwright Chromium）"]
            ng["network-guard.mjs（允許清單＋阻擋已讀）"]
            tu["target-user.mjs / targets.mjs（ID 解析與 checkpoint 檢查）"]
            sa["story-archive.mjs / story-media.mjs / src/shared/archive-batch.mjs"]
            al["archive-layout.mjs（舊目錄遷移與穩定 ID 佈局）"]
            ws -->|"spawn"| fs
            fs --> ng & tu
            wm --> ws & sa & al
        end

        subgraph IG_Catalog["貼文與精選掃描"]
            cw["catalog-watch.mjs（CatalogWatcher）"]
            fc["fetch-catalog.mjs"]
            capi["catalog-api.mjs（GraphQL POST_DOC / PAGE_DOC）"]
            aprog["src/shared/archive-progress.mjs"]
            cw -->|"spawn"| fc
            fc --> capi & ng
            cw --> aprog & sa
        end

        subgraph IG_Manual["手動連結下載"]
            mj["manual-jobs.mjs（FFmpeg DASH stream copy 合併）"]
            fm["fetch-manual.mjs"]
            mm["manual-media.mjs / manual-files.mjs / instagram-links.mjs"]
            mj -->|"spawn"| fm
            fm --> mm & capi & tu
        end

        subgraph IG_Rel["追蹤關係封存"]
            igr["ig-relationships.mjs（followers / following 分頁掃描）"]
            igr -->|"spawn python3"| relpy["shared/relationship_archive.py → instagram.sqlite3"]
        end

        subgraph IG_Auth["登入與自檢（ig-check / ig-login）"]
            cs["check-session.mjs"] --> ng
            gs["guard-selftest.mjs"] --> ng
            loginsh["scripts/start-login.sh → login.mjs → login-shutdown.mjs"]
        end

        wm --> cw & mj & igr
    end

    subgraph XSubsystem["X / Twitter 子系統（src/x/ + x_worker/）"]
        xw["src/x/x-watch.mjs<br/>FxTwitter 輪詢、單篇抓取、缺口偵測與回補排程"]
        xm["src/x/x-model.mjs（貼文、引用與連結正規化）"]
        xa["src/x/x-archive.mjs（媒體驗證、ALT 保存與下載）"]
        xp["src/x/x-pending-store.mjs（持久化待辦媒體佇列）"]
        xs["src/x/x-status.mjs（精簡進度與 ETA 估算）"]

        xw --> xm & xa & xp & xs
        xw -->|"spawn python3（twscrape 0.21.0）"| xhw["x_worker/x_history_worker.py → x_archive.py"]
        xw -->|"spawn python3（JSONL 擷取）"| xex["x_worker/extract_x_archive.py"]
        xw -->|"spawn python3"| xrel["x_worker/x_relationships.py → shared/relationship_archive.py → x.sqlite3"]
    end
```

---

## 5. TikTok VPN、LIVE 錄影與內容監控管線

所有 TikTok 容器均共用 `tiktok-vpn`（Gluetun + Surfshark OpenVPN）網路命名空間。LIVE 錄影由 `tiktok-watch` 搭配 `tiktok-browser-resolver`（`127.0.0.1:8787`）執行；帳號貼文、照片、轉發、Story、個人資料變更、手動連結與追蹤關係由 `tiktok-catalog` 單一 SQLite 寫入者協調 `gallery-dl` 與常駐瀏覽器子程序執行。

```mermaid
flowchart TB
    subgraph VPN["tiktok-vpn（Gluetun / Surfshark OpenVPN）"]
        vpnnode["共享網路命名空間＋轉發本機 noVNC :6081"]
    end

    subgraph LiveStack["LIVE 串流解析與錄影（tiktok-browser-resolver + tiktok-watch）"]
        resolver["tiktok/browser-resolver/resolver.py<br/>127.0.0.1:8787 Playwright 解析 room_enter"]
        ttworker["tiktok/worker.py（容器入口 /app/integration_worker.py）"]
        v_api["tiktok/vendor/tiktok_api.py"]
        v_rec["tiktok/vendor/tiktok_recorder.py"]
        ttffmpeg["FFmpeg / FFprobe（faststart MP4 與 1900 MB 串流分段）"]

        ttworker -->|"HTTP 127.0.0.1:8787"| resolver
        ttworker --> v_api & v_rec & ttffmpeg
        ttffmpeg -->|"寫入 downloads/tiktok/{帳號}/live/"| tt_live_out["LIVE MP4 封存"]
    end

    subgraph CatalogStack["Catalog 內容監控與下載（tiktok-catalog + tiktok-login）"]
        cworker["tiktok/catalog_worker.py<br/>SQLite Catalog 單一寫入者、排程與心跳"]
        csched["tiktok/catalog_scheduler.py（ArchiveCoordinator）"]
        cprov["tiktok/catalog_provider.py（gallery-dl 介面橋接）"]
        cquery["tiktok/catalog_query.py（BrowserWorker 子程序 IPC）"]
        cbw["tiktok/catalog_browser_worker.py → catalog_browser.py / catalog_regular_browser.py"]
        cmedia["tiktok/catalog_media.py（FFmpeg / FFprobe 處理與分段）"]
        clayout["tiktok/catalog_layout.py + archive_links.py（平面佈局與 hard link）"]
        crel["tiktok/catalog_relationships.py → shared/relationship_archive.py"]
        cinfra["catalog_errors.py / catalog_metrics.py / catalog_pressure.py / catalog_profile.py"]
        clogin["tiktok/start-catalog-login.sh → tiktok/catalog_login.py（noVNC :6081）"]

        cworker --> csched & cprov & cquery & cmedia & clayout & crel & cinfra
        cquery -->|"Popen stdin/stdout JSON"| cbw
        clogin -->|"經 .catalog-owner.lock 互斥共用 Profile"| cbw
        crel -->|"寫入"| tt_rel_db["downloads/relationships/tiktok.sqlite3"]
    end

    VPN -.->|"network_mode: service:tiktok-vpn"| LiveStack & CatalogStack
```

---

## 6. 匯出服務、共用基礎設施、維運腳本與 CI 測試結構

本層涵蓋選用的 24 小時 HTTPS ZIP 匯出服務（`export_service/`＋`cloudflared`）、跨平台共用基礎設施（`src/shared/`＋`shared/`）、NAS 維運與量測腳本（`scripts/`），以及 GitHub Actions CI 與三層測試套件（`test/{node,python,runtime}/`）。

```mermaid
flowchart LR
    subgraph ExportPipeline["選用 ZIP 匯出管線（export_service/）"]
        expsrv["export_service/server.py<br/>:8090 ExportService＋Byte-Range HTTP"]
        expsnap["export_service/snapshot.py<br/>ZIP64 快照打包、X-ALT.txt 與 24h Token"]
        cftunnel["archive-tunnel（cloudflared 讀取 tunnel-token）"]
        expsrv --> expsnap
        cftunnel -->|"內部轉發 :8090"| expsrv
    end

    subgraph SharedInfra["共用基礎設施（src/shared/ + shared/）"]
        em["src/shared/error-monitor.mjs（異常追蹤、checkpoint 告警與安全日誌）"]
        hw["src/shared/health-writer.mjs（節流原子寫入 health.json）"]
        ap["src/shared/archive-pressure.mjs（NAS I/O 背壓取樣與降載）"]
        pm["src/shared/performance-metrics.mjs（有界效能指標與分位數）"]
        te["src/telegram/telegram-events.mjs（跨容器事件目錄）"]
        tj["src/shared/time-jst.mjs（JST 檔名與顯示時間格式）"]
        reldb["shared/relationship_archive.py<br/>SQLite：snapshots / member_profiles / changes / diagnostics / receipts"]
    end

    subgraph OpsScripts["維運與效能腳本（scripts/）"]
        s_perf["scripts/collect-nas-performance.py（24h 聚合健康觀測）"]
        s_io["scripts/measure-nas-io.py（NAS 磁碟／程序 I/O 增量量測）"]
        s_mig["scripts/migrate-telegram-local.mjs（Telegram 切換 Local Bot API）"]
        s_boot["scripts/restore-tiktok-after-boot.sh（NAS 開機依序恢復 TikTok）"]
        s_rot["scripts/rotate_recording.py（修正橫躺 TikTok LIVE 錄影檔）"]
        s_login["scripts/start-login.sh（IG noVNC 登入啟動腳本）"]
    end

    subgraph CITests["CI 與三層測試套件（.github/workflows/ci.yml + test/）"]
        ci["GitHub Actions CI（ubuntu-latest | Node 22 + Python 3.12）"]
        t_node["npm test：node --check src/*/*.mjs＋test/node/*.test.mjs"]
        t_py["npm run test:python：unittest discover -s test/python"]
        t_exp["npm run test:export：test/runtime/runtime_export.py"]
        t_rt["手動執行期測試：test/runtime/runtime_*.py"]
        ci --> t_node & t_py & t_exp
    end
```

---

## 7. 相關檔案索引

- **編排與設定**：[`igctl`](../../igctl)、[`docker-compose.yml`](../../docker-compose.yml)、`docker/`、[`package.json`](../../package.json)、[`x_worker/requirements.txt`](../../x_worker/requirements.txt)、[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)
- **主要文件**：[`README.md`](../../README.md)、[`docs/README.md`](../README.md)、[`docs/operations/telegram.md`](../operations/telegram.md)、[`docs/operations/instagram.md`](../operations/instagram.md)、[`docs/operations/x.md`](../operations/x.md)、[`docs/operations/tiktok.md`](../operations/tiktok.md)、[`docs/operations/tiktok-catalog.md`](../operations/tiktok-catalog.md)、[`docs/operations/archive-export.md`](../operations/archive-export.md)、[`docs/operations/nas.md`](../operations/nas.md)、[`docs/architecture/archive-viewer.md`](archive-viewer.md)、[`docs/architecture/telegram-message-formats.md`](telegram-message-formats.md)、[`docs/performance/nas-tuning.md`](../performance/nas-tuning.md)
- **追蹤關係引擎**：[`shared/relationship_archive.py`](../../shared/relationship_archive.py)（輸出至 `downloads/relationships/{instagram,x,tiktok}.sqlite3`）
