# Repository Architecture & Detailed Diagrams / 專案架構與完整細節圖表

> **Scope / 範圍**: Comprehensive architecture, Compose overlays, container networking, storage layout, IPC boundaries, JS/Python module dependencies, and test/CI topology for `social-media-stalker`.  
> 本文件涵蓋 `social-media-stalker` 的整體架構、Compose 疊加關係、容器網路與儲存拓撲、IPC 安全邊界、各平台 JS／Python 模組相依性、選用封存檢視器與匯出管線，以及測試與 CI 流程。

---

## 1. Deployment, Compose Overlays & Storage Topology / 容器部署、Compose 疊加與儲存拓撲

The entrypoint [`igctl`](../../igctl) merges `docker-compose.yml` with the Compose overlays in `docker/` (`compose.watch.yml`, `compose.health.yml`, `compose.x.yml`, `compose.tiktok.yml`, and `compose.export.yml`) and validates host CPU CFS quota compatibility via `./igctl preflight`.  
管理入口 [`igctl`](../../igctl) 會合併 `docker-compose.yml` 與 `docker/` 下的疊加 Compose 設定檔，並在 `preflight` 檢查主機 CPU CFS quota 支援度。

```mermaid
flowchart TB
    subgraph ControlCLI["Orchestration & Host CLI / 編排與控制入口"]
        igctl["igctl (merges 6 compose files + preflight CPU quota check)"]
        envfiles["Env configs: .env / .env.telegram / .env.tiktok"]
        igctl --> envfiles
    end

    subgraph CoreServices["Shared Control, Bot API & Watchdog / 共用控制與監控守護"]
        tgapi["telegram-bot-api (aiogram/telegram-bot-api:10.3 | :8081 Local Bot API)"]
        tgbot["stalker-telegram (Dockerfile.telegram | Node 22 + FFmpeg)"]
        watchdog["ig-watchdog (Dockerfile.watchdog | Node 22)"]
        tgbot <-->|"HTTP :8081"| tgapi
    end

    subgraph IGServices["Instagram Services / Instagram 服務群"]
        igwatch["ig-watch (Dockerfile + compose.health.yml | watch-supervisor.mjs | tmpfs caches)"]
        igcheck["ig-check (Dockerfile | check-session.mjs / guard-selftest.mjs)"]
        iglogin["ig-login (profile: login | Dockerfile.login | Xvfb + Fluxbox + noVNC :6080)"]
    end

    subgraph XServices["X / Twitter Service / X 服務"]
        xwatch["x-watch (Dockerfile.x | Node 22 + venv twscrape 0.21.0 | 0.5 CPU / 768m)"]
    end

    subgraph TikTokVPN["TikTok Shared VPN Namespace / TikTok 共享 VPN 網路 (network_mode: service:tiktok-vpn)"]
        ttvpn["tiktok-vpn (qmcgaw/gluetun:latest | Surfshark OpenVPN | /dev/net/tun | :6081)"]
        ttresolver["tiktok-browser-resolver (Playwright Chromium | 127.0.0.1:8787)"]
        ttwatch["tiktok-watch (Dockerfile.tiktok | linux/amd64 | tiktok-live-recorder base)"]
        ttcatalog["tiktok-catalog (Dockerfile.tiktok-catalog target=catalog | gallery-dl + Playwright + Xvfb | tmpfs caches | 2.0 CPU / 1536m)"]
        ttlogin["tiktok-login (profile: tiktok-login | target=login | noVNC :6081)"]
        ttwatch -->|"HTTP 127.0.0.1:8787"| ttresolver
    end

    subgraph ExportAndViewer["Optional Export & Viewer Services / 選用匯出與檢視器服務"]
        exporter["archive-export (profile: archive-export | Dockerfile.export | Python 3.12 | :8090)"]
        tunnel["archive-tunnel (profile: archive-tunnel | cloudflared:2026.2.0 | read_only + cap_drop ALL)"]
        viewer["archive-viewer (demo/compose.viewer.yml | profile: archive-viewer | read_only)"]
        xprof["x-viewer-profiles (demo/compose.viewer.yml | profile: archive-viewer | read_only)"]
        tunnel -->|"Proxy :8090"| exporter
    end

    subgraph Storage["Host Bind Mounts & Named Volumes / 主機掛載目錄與具名儲存卷"]
        d_prof["data/profile/ (IG Chromium Profile)"]
        d_ctrl["data/control/ (user settings, delivery receipts, .broker-upload, health.json)"]
        d_watch["data/watch/ (queues, archive indexes, monitor/health.json, platform health.json, unix sockets)"]
        d_wd["data/watchdog/ (alert state & watchdog health.json)"]
        d_x["data/x-accounts/accounts.db (twscrape account pool)"]
        d_tt["data/tiktok/cookies.json"]
        d_exp["data/exports/ (ZIP archives, link state & export health.json)"]
        d_cf["data/cloudflare/tunnel-token"]
        d_vrel["data/viewer/relationships/ (read-only relationship CSV/DB)"]
        dl_dir["downloads/ (instagram/ , x/ , tiktok/ , relationships/*.sqlite3)"]
        logs_dir["logs/ (local audit & GUI logs)"]
        vol_tg["Volume: telegram-local-data"]
        vol_ttb["Volume: tiktok-browser-profile"]
        vol_ttc["Volume: tiktok-catalog-profile"]
    end

    igwatch & xwatch & ttwatch & ttcatalog -->|"Read subscriptions & control requests"| d_ctrl
    igwatch & xwatch & ttwatch & ttcatalog -->|"Write progress, events & health"| d_watch
    igwatch & xwatch & ttwatch & ttcatalog -->|"Archive media & SQLite"| dl_dir
    tgbot <-->|"Read/write settings & receipts"| d_ctrl
    tgbot -->|"Read pending delivery events"| d_watch
    tgbot -->|"Read archived media for upload"| dl_dir
    tgbot -->|"Check health & alerts"| d_wd
    tgapi --> vol_tg
    tgapi -->|"Read-only"| dl_dir
    watchdog <-->|"Read/write alerts"| d_wd
    watchdog -->|"Monitor control & watch health"| d_watch
    watchdog -->|"Read-only"| d_ctrl
    igwatch & igcheck & iglogin <--> d_prof
    igwatch & igcheck & iglogin --> logs_dir
    xwatch <--> d_x
    ttresolver & ttwatch & ttcatalog & ttlogin -->|"Read-only"| d_tt
    ttresolver <--> vol_ttb
    ttcatalog & ttlogin <--> vol_ttc
    exporter -->|"Read-only"| dl_dir
    exporter -->|"Read-only"| d_watch
    exporter -->|"Read-only"| d_ctrl
    exporter <--> d_exp
    tgbot -->|"Read-only export status"| d_exp
    tunnel -->|"Read-only"| d_cf
    viewer -->|"Read-only"| dl_dir
    viewer -->|"Read-only"| d_watch
    viewer -->|"Read-only"| d_vrel
    xprof --> d_watch
    xprof <--> d_x
```

---

## 2. Telegram Control Plane, IPC Broker & Watchdog / Telegram 控制面、IPC 隔離配送與看門狗

`stalker-telegram` (`src/telegram-control.mjs`) isolates media upload and user eligibility validation inside a forked child process (`src/telegram-delivery-worker.mjs`) managed by `DeliveryBroker` (`src/telegram-delivery-broker.mjs`). `ig-watchdog` (`src/watchdog.mjs`) monitors overall health independently and can send direct fallback alerts when the control plane is unavailable.  
`stalker-telegram` 透過 `DeliveryBroker` 以 `fork()` 隔離出獨立配送子進程，並於 IPC 層驗證受保護環境變數、受款資格指紋與檔案路徑白名單；`ig-watchdog` 則獨立監測健康狀態並在必要時經 `telegram-fallback.mjs` 發送備援通知。

```mermaid
flowchart LR
    subgraph TelegramControl["stalker-telegram Main Process (src/telegram-control.mjs)"]
        tctrl["telegram-control.mjs (polling updates & state coordination)"]
        tmenu["telegram-menu.mjs (menu routing & user authorization)"]
        pmenu["platform-menu.mjs"]
        xmenu["x-menu.mjs"]
        ttmenu["tiktok-menu.mjs"]
        tclient["telegram-client.mjs (Bot API client & rate limiting)"]
        tep["telegram-endpoint.mjs (Local/Cloud URL & file size limits)"]
        treplies["telegram-replies.mjs (reply flush & message editing)"]
        tstore["telegram-state-store.mjs / atomic-state-store.mjs"]
        tset["telegram-settings.mjs (target-config.mjs / x-settings.mjs / tiktok-settings.mjs)"]
        astat["admin-status.mjs -> platform-status.mjs -> x-history-status.mjs / x-status.mjs"]
        aexp["archive-export.mjs (export requests & status ingestion)"]

        tctrl --> tmenu & tclient & treplies & tstore & tset & astat & aexp
        tmenu --> pmenu & xmenu & ttmenu & tset & aexp
        tclient --> tep
        tstore --> tset
    end

    subgraph BrokerBoundary["IPC Delivery Isolation Boundary (fork + filtered env + realpath allowlist)"]
        broker["telegram-delivery-broker.mjs (DeliveryBroker)"]
        dworker["telegram-delivery-worker.mjs (Child Process via IPC)"]
        broker <-->|"IPC: settings / prepare / prepared / request / result / health"| dworker
    end

    subgraph DeliveryWorkers["Delivery Modules inside Worker / 子進程內部配送模組"]
        tupload["telegram-upload.mjs (prepareUploads)"]
        igdeliv["telegram-delivery.mjs (IG Story / Catalog delivery & daily digest)"]
        mdeliv["manual-delivery.mjs (manual link albums & failure text)"]
        xdeliv["x-delivery.mjs (X posts & chunked text delivery)"]
        ttdeliv["tiktok-delivery.mjs + tiktok-content-files.mjs (TikTok LIVE & content)"]
        tnotices["telegram-notices.mjs (recipient tracking & message ID cleanup)"]
        vattr["video-attributes.mjs (ffmpeg / ffprobe dimensions & thumbnails)"]

        dworker --> tupload & igdeliv & mdeliv & xdeliv & ttdeliv
        igdeliv & xdeliv & ttdeliv --> tnotices
        mdeliv & xdeliv & ttdeliv --> vattr
    end

    subgraph WatchdogProc["ig-watchdog Container (src/watchdog.mjs)"]
        wd["watchdog.mjs (monitors /app/state & /app/control)"]
        wdfb["telegram-fallback.mjs (direct fallback alerts on control failure)"]
        wd --> wdfb
    end

    tctrl --> broker
    broker -->|"client.call() + openAsBlob"| tclient
    dworker <-->|"Event-driven: read data/watch events & update receipts"| d_ctrl_watch["data/control + data/watch"]
    wd -->|"Write /app/watchdog-state/health.json"| wdfb
```

---

## 3. Instagram & X/Twitter Worker Pipelines / Instagram 與 X／Twitter 內部模組與管線

- **Instagram (`ig-watch`, `ig-check`, `ig-login`)**: Supervised by `watch-supervisor.mjs` (`compose.health.yml`), `watch-media.mjs` coordinates Story polling, GraphQL Catalog scanning, manual link downloading (`ffmpeg` DASH mux), relationship snapshots (`relationship_archive.py`), and the live viewer profile Unix socket (`viewer-profile-socket.mjs`). All Instagram browser requests pass through `network-guard.mjs` to block Story seen/read mutations.
- **X / Twitter (`x-watch`)**: `x-watch.mjs` polls timelines and single posts via FxTwitter, and spawns Python workers using `/opt/x-python` (`twscrape==0.21.0`) for history backfill (`x_history_worker.py`, `x_archive.py`), JSONL media extraction (`extract_x_archive.py`), and relationship snapshots (`x_relationships.py`).

```mermaid
flowchart TB
    subgraph IGSubsystem["Instagram Subsystem (ig-watch / ig-check / ig-login)"]
        sup["watch-supervisor.mjs (monitors stdout JSON, deadlines, watchdog heartbeat & backoff restart)"]
        wm["watch-media.mjs (multi-target loop, rate limiter & event publisher)"]
        sup -->|"spawn detached node"| wm

        subgraph IG_Story["Story Fetch & Archive Pipeline / Story 擷取與封存"]
            ws["watch-story.mjs (save / fetchStories)"]
            fs["fetch-story.mjs (Playwright Chromium)"]
            ng["network-guard.mjs (allowlist + blocks seen/read mutations)"]
            tu["target-user.mjs / targets.mjs (ID resolution, session & checkpoint checks)"]
            sa["story-archive.mjs / story-media.mjs / archive-batch.mjs"]
            al["archive-layout.mjs (legacy directory migration & stable ID layout)"]
            ws -->|"spawn"| fs
            fs --> ng & tu
            wm --> ws & sa & al
        end

        subgraph IG_Catalog["Posts & Highlights Catalog Pipeline / 貼文與精選掃描"]
            cw["catalog-watch.mjs (CatalogWatcher)"]
            fc["fetch-catalog.mjs"]
            capi["catalog-api.mjs (GraphQL POST_DOC / PAGE_DOC)"]
            vps["viewer-profile-socket.mjs (viewer-instagram.sock)"]
            aprog["archive-progress.mjs"]
            cw -->|"spawn"| fc
            fc --> capi & vps
            cw --> aprog & sa
        end

        subgraph IG_Manual["Manual Link Download Pipeline / 手動連結下載"]
            mj["manual-jobs.mjs (+ ffmpeg DASH stream copy mux)"]
            fm["fetch-manual.mjs"]
            mm["manual-media.mjs / manual-files.mjs / instagram-links.mjs"]
            mj -->|"spawn"| fm
            fm --> mm & capi & tu
        end

        subgraph IG_Rel["IG Relationships / 追蹤關係封存"]
            igr["ig-relationships.mjs (followers / following paginated scan)"]
            igr -->|"spawn python3"| relpy["relationship_archive.py -> downloads/relationships/instagram.sqlite3"]
        end

        subgraph IG_Auth["Session Check & Login / 登入與檢查 (ig-check / ig-login)"]
            cs["check-session.mjs"] --> ng
            gs["guard-selftest.mjs"] --> ng
            loginsh["start-login.sh -> login.mjs -> login-shutdown.mjs"]
        end

        wm --> cw & mj & igr & vps
    end

    subgraph XSubsystem["X / Twitter Subsystem (x-watch)"]
        xw["x-watch.mjs (XWatcher: FxTwitter polling, single-post fetch, history scheduling)"]
        xm["x-model.mjs (post, timeline & link normalization)"]
        xa["x-archive.mjs (media validation & download)"]
        xp["x-pending-store.mjs (durable pending store)"]
        xs["x-status.mjs (progress & ETA formatting)"]

        xw --> xm & xa & xp & xs
        xw -->|"spawn python3 (twscrape 0.21.0 + accounts.db)"| xhw["x_history_worker.py -> x_archive.py (ArchiveDB)"]
        xw -->|"spawn python3 (JSONL media extraction)"| xex["extract_x_archive.py"]
        xw -->|"spawn python3"| xrel["x_relationships.py -> relationship_archive.py -> downloads/relationships/x.sqlite3"]
    end
```

---

## 4. TikTok VPN, LIVE Recorder, Catalog & Resolver / TikTok VPN、LIVE 錄影與內容監控

All TikTok containers share the OpenVPN network namespace of `tiktok-vpn`. LIVE recording uses `tiktok/worker.py` + patched `tiktok/vendor/` modules + `tiktok-browser-resolver` (`:8787`), while post/photo/repost/story/profile/relationship archiving is driven by `tiktok/catalog_worker.py` coordinating `gallery-dl` (`1.32.19`) and a single Playwright Chromium subprocess (`catalog_query.py` -> `catalog_browser_worker.py`).  
所有 TikTok 服務共用 `tiktok-vpn` 網路命名空間；LIVE 錄影與瀏覽器串流解析分別由 `tiktok-watch` 與 `tiktok-browser-resolver` 負責，而貼文、照片、轉發、Story 與追蹤關係則由 `tiktok-catalog` 統籌執行。

```mermaid
flowchart TB
    subgraph VPN["tiktok-vpn (Gluetun / Surfshark OpenVPN)"]
        vpnnode["Shared network namespace + forwards noVNC :6081"]
    end

    subgraph LiveStack["LIVE Stream Resolution & Recording (tiktok-browser-resolver + tiktok-watch)"]
        resolver["tiktok/browser-resolver/resolver.py (:8787 | Playwright Chromium resolves room_enter)"]
        ttworker["tiktok/worker.py (/app/integration_worker.py)"]
        v_api["tiktok/vendor/tiktok_api.py"]
        v_rec["tiktok/vendor/tiktok_recorder.py"]
        ttffmpeg["ffmpeg / ffprobe (faststart MP4 & segmented recording)"]

        ttworker -->|"HTTP 127.0.0.1:8787"| resolver
        ttworker --> v_api & v_rec & ttffmpeg
        ttffmpeg -->|"Save to downloads/tiktok/<username>/live/"| tt_live_out["LIVE MP4 Archives"]
    end

    subgraph CatalogStack["Catalog Monitoring & Download (tiktok-catalog + tiktok-login)"]
        cworker["tiktok/catalog_worker.py (SQLite Catalog owner, poll loop & heartbeat)"]
        csched["tiktok/catalog_scheduler.py (ArchiveCoordinator)"]
        cprov["tiktok/catalog_provider.py (gallery-dl 1.32.19 JSON bridge)"]
        cquery["tiktok/catalog_query.py (BrowserWorker subprocess IPC)"]
        cbw["tiktok/catalog_browser_worker.py -> catalog_browser.py / catalog_regular_browser.py (Xvfb + Chromium)"]
        cmedia["tiktok/catalog_media.py (ffmpeg / ffprobe processing & splitting)"]
        clayout["tiktok/catalog_layout.py + archive_links.py (layout migration & integrity links)"]
        crel["tiktok/catalog_relationships.py -> relationship_archive.py"]
        cinfra["catalog_errors.py / catalog_metrics.py / catalog_pressure.py / catalog_profile.py"]
        clogin["tiktok/start-catalog-login.sh -> tiktok/catalog_login.py (tiktok-login noVNC :6081)"]

        cworker --> csched & cprov & cquery & cmedia & clayout & crel & cinfra
        cquery -->|"Popen stdin/stdout JSON"| cbw
        clogin -->|"Shares tiktok-catalog-profile"| cbw
        crel -->|"Write"| tt_rel_db["downloads/relationships/tiktok.sqlite3"]
    end

    VPN -.->|"network_mode: service:tiktok-vpn"| LiveStack & CatalogStack
```

---

## 5. Export Service, Archive Viewer, Shared Infra, Ops Scripts & CI / 匯出、檢視器、共用層、維運腳本與測試

This layer covers on-demand 24-hour HTTPS ZIP exports (`export_service/` + `cloudflared`), the read-only archive & relationship viewer (`demo/`), shared observability/backpressure primitives, NAS operations scripts (`scripts/`), and CI/unit/runtime tests.  
本層涵蓋隨需 24 小時 ZIP 匯出服務、唯讀封存與追蹤關係檢視器、跨平台共用基礎模組、NAS 效能／復原腳本，以及 GitHub Actions CI 與離線／執行期測試。

```mermaid
flowchart LR
    subgraph ExportPipeline["Optional ZIP Export Pipeline (export_service/)"]
        expsrv["export_service/server.py (:8090 | ExportService + DownloadServer Byte-Range HTTP)"]
        expsnap["export_service/snapshot.py (Snapshot ZIP builder & 24h link generator)"]
        cftunnel["archive-tunnel (cloudflared reading tunnel-token)"]
        expsrv --> expsnap
        cftunnel -->|"Forward"| expsrv
    end

    subgraph ViewerPipeline["Read-Only Archive & Relationship Viewer (demo/)"]
        av["demo/archive_viewer.py (serves viewer UI, media & relationship snapshots)"]
        avprof["demo/viewer_profiles.py (loads CSV/SQLite + on-demand Unix socket lookups)"]
        xprofw["demo/x_profile_worker.py (Unix socket lookup via twscrape accounts.db)"]
        avui["demo/viewer/ (static frontend assets)"]
        av --> avprof & avui
        avprof -->|"Unix socket"| xprofw
        avprof -->|"viewer-instagram.sock"| igsock["ig-watch (viewer-profile-socket.mjs)"]
    end

    subgraph SharedInfra["Shared Infrastructure Modules / 共用基礎設施模組"]
        em["src/error-monitor.mjs (Issues tracking, checkpoint alerts & JSON logs)"]
        hw["src/health-writer.mjs (throttled atomic health.json writer)"]
        ap["src/archive-pressure.mjs (NAS I/O pressure sampling & backpressure)"]
        pm["src/performance-metrics.mjs (timing metrics)"]
        te["src/telegram-events.mjs (cross-container event directory)"]
        tj["src/time-jst.mjs (JST filename & display formatting)"]
        reldb["relationship_archive.py (SQLite: snapshots, snapshot_diagnostics, member_profiles, changes, checkpoint_receipts)"]
    end

    subgraph OpsScripts["Operations & Maintenance Scripts (scripts/)"]
        s_perf["collect-nas-performance.py (aggregate NAS metrics)"]
        s_io["measure-nas-io.py (measure NAS disk I/O deltas)"]
        s_mig["migrate-telegram-local.mjs (migrate to Local Bot API)"]
        s_boot["restore-tiktok-after-boot.sh (restore TikTok stack after NAS reboot)"]
        s_rot["rotate_recording.py (ffmpeg recording rotation)"]
    end

    subgraph CITests["CI Workflow & Test Suite (.github/workflows/ci.yml + test/)"]
        ci["CI (ubuntu-latest | Node 22 + Python 3.12)"]
        t_node["npm test: node --check src/*.mjs + node --test (test/*.test.mjs)"]
        t_x["unittest: test_x_history.py (offline X history verification)"]
        t_exp["npm run test:export: test/runtime_export.py"]
        t_py["Additional Python tests: test_catalog_*.py / test_tiktok*.py / test_relationship_archive.py / test_archive_viewer.py / test_igctl_preflight.py / test_measure_nas_io.py / test_rotate_recording.py / runtime_*.py"]
        ci --> t_node & t_x
    end
```

---

## 6. Reference Index / 相關檔案索引

- **Orchestration & Config / 編排與設定**: [`igctl`](../../igctl), [`docker-compose.yml`](../../docker-compose.yml), `docker/`, [`package.json`](../../package.json), [`x_worker/requirements.txt`](../../x_worker/requirements.txt), [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)
- **Main Documentation / 主要文件**: [`README.md`](../../README.md), [`docs/README.md`](../README.md), [`docs/operations/instagram.md`](../operations/instagram.md), [`docs/operations/x.md`](../operations/x.md), [`docs/operations/tiktok.md`](../operations/tiktok.md), [`docs/operations/tiktok-catalog.md`](../operations/tiktok-catalog.md), [`docs/operations/archive-export.md`](../operations/archive-export.md), [`docs/operations/nas.md`](../operations/nas.md), [`docs/architecture/archive-viewer.md`](archive-viewer.md), [`docs/architecture/telegram-message-formats.md`](telegram-message-formats.md), [`docs/performance/nas-tuning.md`](../performance/nas-tuning.md)
- **Relationship SQLite Engine / 追蹤關係資料庫**: [`shared/relationship_archive.py`](../../shared/relationship_archive.py) (`downloads/relationships/{instagram,x,tiktok}.sqlite3`)
