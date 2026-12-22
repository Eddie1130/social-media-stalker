# Repository Guidelines

本專案自架 Instagram、X／Twitter 與 TikTok 監控、媒體封存、追蹤關係快照及 Telegram 通知服務。完整架構圖與文件地圖見 [docs/README.md](docs/README.md) 與 [docs/architecture/overview.md](docs/architecture/overview.md)。

## 1. 正式環境與 NAS 同步（必須遵守）

- 主要服務運行於 NAS `/volume1/docker/social-media-stalker`；本機主要用於開發與離線測試。使用 `ssh nas` 存取時，DSM 非互動環境須補上 PATH：`ssh nas 'export PATH=/usr/local/bin:/usr/bin:/bin:$PATH; cd /volume1/docker/social-media-stalker && git status --short'`。
- 修改程式、Docker／Compose 或其他影響執行行為的檔案後，必須同步至 NAS 並依變更重啟或疊層更新受影響服務；若同步或部署受阻，必須明確回報尚未部署的內容及原因。
- 同步前先檢查本機與 NAS 的 Git 狀態與 `HEAD`，保留兩端既有修改。已推送且 NAS 工作目錄乾淨時使用 `git pull --ff-only`；有衝突先備份並檢查差異，**禁止** `git reset --hard`、`git clean` 或覆蓋未知修改。
- 勿將本機 `.env*`、cookies、profile、資料庫或執行狀態覆蓋至 NAS，除非任務明確要求遷移；不要在本機啟動同一 Bot／監控服務的第二份正式實例。
- 在 NAS 使用 `./igctl` 管理服務；部署前必跑 `./igctl preflight`（檢查 CPU CFS quota 相容性）。匯出與 tunnel 須帶 `--profile archive-export --profile archive-tunnel`。**禁止執行 `./igctl up --no-deps tiktok-catalog`**（須納入 `tiktok-vpn`，因共用其 network namespace）。
- **優先既有映像快速疊層取代全量建置**：僅改 bind mount（`src/`、`export_service/`）直接 `./igctl up -d --no-build`；僅改打進映像的程式碼（`tiktok/`、`x_worker/`、`shared/`）時，以既有映像為 `FROM` 搭配精簡暫存 context 疊加 `COPY` 層（`docker build --pull=false -t <image> -f - "$CTX"`）再 `up -d --no-build`；僅相依套件、`Dockerfile*` 變更或無既有映像時才全量建置（NAS 維持 `DOCKER_BUILDKIT=0`）。
- 部署後不可只看 Docker `healthy`，須核對實際業務指標（各串流 `lastSuccess`、錯誤分類、佇列進度與日誌），並回報 NAS 實際部署版本與驗證結果。

## 2. 改動範圍 → 驗證與 NAS 套用矩陣

| 改動範圍 | 必跑本機驗證（Node 22+ / Python 3） | NAS 套用方式 |
| --- | --- | --- |
| `src/{instagram,telegram,x,tiktok,shared}/` | `npm test`（語法檢查＋`test/node/*.test.mjs`） | `git pull` 後直接 `./igctl up -d --no-build <service>` |
| `export_service/` | `npm run test:export`（`test/runtime/runtime_export.py`） | `git pull` 後 `./igctl --profile archive-export up -d --no-deps archive-export` |
| `tiktok/`、`x_worker/`、`shared/` | `npm run test:python`（`test/python/`，**勿用 `-s test`**） | 既有映像快速疊層 `COPY` ＋ `./igctl up -d --no-build` |
| `docker/`、`docker-compose.yml`、套件鎖定檔 | `./igctl preflight`、`./igctl config --quiet` ＋對應測試 | `DOCKER_BUILDKIT=0 ./igctl build <service>` ＋ `up -d` |
| `docs/`、`README.md`、`AGENTS.md`、`CLAUDE.md` | 相對連結、Mermaid 語法與隱私詞檢查 | `git pull --ff-only`（無須重啟容器） |

> 單獨執行 X 歷史測試：`python3 -m unittest discover -s test/python -p test_x_history.py -v`。離線測試無法取代真實登入、VPN、直播及 Telegram 大檔傳送驗證，回報時須說明驗證範圍。

## 3. 跨容器單一寫入者與核心架構不變量

- **單一寫入者邊界（違反會在容器內觸發 `EROFS` 或損庫）**：
  - `data/control/`：**僅 `stalker-telegram` 可寫**（所有 platform workers、`social-media-stalker-watchdog`、`archive-export` 皆 `:ro`）。
  - `downloads/`：**僅各平台 workers 可寫**（`stalker-telegram`、`telegram-bot-api`、`archive-export` 皆 `:ro`）。
  - `data/exports/`：**僅 `archive-export` 可寫**（`stalker-telegram` 為 `:ro`）。
  - `catalog.sqlite`：**僅 `tiktok-catalog` 主程序單一寫入**，禁止第二個寫入程序。
- **Telegram 通知與媒體比例不變量**：跨平台內容通知必須維持固定兩行標頭（`[Platform Type]\n{ID}`）、英文欄位標籤＋JST 時間，超長文案經 `src/telegram/telegram-text.mjs`（1024 字元切分），影片／圖片經 `src/shared/video-attributes.mjs` 附加顯示寬高與封面（見 [telegram-message-formats.md](docs/architecture/telegram-message-formats.md)）。
- **IPC 隔離配送邊界**：媒體上傳須維持在 `DeliveryBroker` 子程序與 `realpath` 白名單內，**禁止移回 `stalker-telegram` 主程序**以免阻塞按鈕回覆。
- **NAS 硬碟友善與背壓**：新增持久化狀態一律使用 `src/shared/atomic-state-store.mjs`，健康檔使用 `src/shared/health-writer.mjs` 節流寫入，下載並行遵守 `src/shared/archive-pressure.mjs`，禁止在輪詢迴圈引入無節流同步 `fsync`。
- **TikTok 雙 Context 與 Profile 鎖**：公開貼文預設匿名非持久 context（`TIKTOK_CATALOG_ANONYMOUS_POSTS=1`），禁止把登入 Cookie 複製到匿名 context；`tiktok-catalog` 與 `tiktok-login` 透過 `.catalog-owner.lock` 互斥，禁止刪除運行中鎖檔或未知 owner 的 Chromium `Singleton*` symlink。
- **三平台共用追蹤關係引擎**：皆經 `shared/relationship_archive.py` 寫入 `downloads/relationships/{instagram,x,tiktok}.sqlite3`，修改 schema 須三平台同步驗證並維持 `observation_id` 冪等收據。

## 4. 專案專屬高危踩坑清單（歷史實證＋架構預判）

- **`.env` 與 `.env.tiktok` 同名變數覆寫**：Compose 變數替換讀 `.env`，容器 `env_file` 讀 `.env.tiktok`，兩邊同名時以 `.env` 傳入 `environment:` 為準；新增環境變數時同步更新 `.env*.example` 與文件。
- **重建 `tiktok-vpn` 連鎖風險**：重建前先確認無 LIVE 錄影／上傳；重建會改變共享 network namespace 的 hostname，易殘留舊 Chromium `Singleton*` 鎖導致 `TIKTOK_BROWSER_START_FAILED`，且所有共用該 VPN network namespace 的 TikTok 與 X 容器皆須重新掛載至新 VPN 容器 ID（務必一併重建：`./igctl up -d --no-build tiktok-vpn tiktok-watch tiktok-catalog x-watch`）。
- **跨架構與第三方目錄**：`tiktok-watch` 強制 `platform: linux/amd64`（Apple Silicon 建置須留意模擬）；非必要勿隨意修改 `tiktok/vendor/`。
- **網頁檢視器**：正式實作位於 `viewer/`，透過 `archive-viewer` profile 啟用。`wip/archive-viewer-v1` 保存歷史原型。
- **跨掛載點破壞 Hard Link 與原子 `rename`（預判）**：TikTok 去重依賴同掛載點內 hard link，狀態寫入依賴同目錄 `tmp → rename`；切勿將 `downloads/` 或 `data/` 子目錄拆到不同 volume，搬移須用 `rsync -aH`，避免觸發 `EXDEV` 或空間倍增。
- **tmpfs 膨脹觸發 NAS OOM／Swap（預判）**：`ig-watch` 與 `tiktok-catalog` 的 `/tmp` 及 Chromium 快取掛載為 tmpfs（消耗實體 RAM）；大檔下載、DASH 合併、FFmpeg 轉檔或 ZIP 暫存**必須**放在 `/downloads` 或 `/exports` 同分割區，嚴禁寫入容器 `/tmp` 或容器可寫層。
- **目錄搬移與容器絕對路徑脫節（預判）**：搬移 `src/*/*.mjs`、`x_worker/` 或 `shared/` 檔案時，除更新相對 import 外，必查 `docker/Dockerfile*`、`docker/compose.*.yml` 的 `command:`、`igctl` 與 Python `sys.path`（如 `/app/shared`），避免離線測試通過但容器報 `ERR_MODULE_NOT_FOUND`。
- **平台 API 改版回傳空結果被誤判為成功（預判）**：IG GraphQL `doc_id`、FxTwitter 或 TikTok 網頁回應改版時常回 HTTP 200 空清單或結構變動；解析器**嚴禁**把缺欄位／未知結構當成「無新內容」，必須 fail-closed 拋錯，避免誤標完整快照或污染 cursor。
- **SQLite WAL 鎖爭用與直接複製損檔（預判）**：系統含 5+ 個 SQLite 檔（`catalog.sqlite`、`accounts.db`、`relationships/*.sqlite3`）；查詢工具一律以 `mode=ro` 或 online `backup()` 讀取（檢查 `quick_check` 前先關閉來源連線），嚴禁執行中直接 `cp` 單一主檔遺漏 `-wal`/`-shm`。
- **Telegram `update_id` 斷層與雙 Poller 衝突（預判）**：遷移未帶 `telegram-local-data` volume 或本機誤啟正式 Token，會導致 `409 Conflict` 或新 `update_id < settings.json.offset`（容器 `healthy` 卻不回應）；除錯一律用 mock 或測試 Bot。
- **狀態檔 Schema 升級中斷風險（預判）**：`worker.json`、`settings.json`、`archive-layout.json` 與 `catalog.sqlite` 遷移須具備冪等性與原子提交，解析或遷移失敗時**嚴禁以空物件覆蓋原檔**。

## 5. 程式風格、文件、安全與備份規則

- **程式與 Commit 風格**：JS 兩格縮排、ESM、分號、camelCase、kebab-case 檔名（`npm run check`）；Python 四格縮排、snake_case、PascalCase。Commit 採 `fix:`、`feat:`、`perf:`、`docs:`、`refactor:` 前綴，聚焦單一目的；提交前跑 `npm audit`（Python 相依變動時跑 `pip audit`）。
- **文件與 `CHANGELOG.md` 歸檔規範**：專案文件統一以**繁體中文為主**（保留專有名詞、欄位與指令）；Mermaid 節點佔位符用 `{token}`、`{帳號}` 等大括號避免被 HTML 解析器吞掉。每次變更程式、文件結構或有新發現均須更新 `CHANGELOG.md`；**`CHANGELOG.md` 僅保留最近一個月的紀錄**，超過一個月的舊紀錄應按月份歸檔至 `docs/changelog-archive-YYYY-MM.md`，並於 `CHANGELOG.md` 底部與 `docs/README.md` 維護連結。
- **去識別化與安全日誌鐵律**：禁止在任何專案檔案寫入真實社群帳號、私人網域、個人 NAS 帳號名或本機絕對路徑，一律改用佔位符（`alice`、`@target_user`、`txxxxxp`、`download.example.com`、`<your-nas-user>`）。日誌與錯誤診斷（`error-monitor.mjs`、`catalog_errors.py`）嚴禁輸出原始私人 payload、帶簽章 CDN URL、cookies、token 或訊息內容；保留 IG 唯讀防護（`network-guard.mjs`）與 Telegram 白名單驗證。
- **資料保護與備份**：禁止 `./igctl down -v`，切勿刪除 `.required` 標記、索引或收據重試。備份須含 `downloads/`（`rsync -aH`）、`data/`、`.env*` 與三個 named volumes（`telegram-local-data`、`tiktok-browser-profile`、`tiktok-catalog-profile`），SQLite 使用 online backup。

## 6. 任務完成定義（Definition of Done）

1. 依第 2 節矩陣通過對應離線測試（變動 Compose／設定時通過 `./igctl preflight` 與 `./igctl config --quiet`）。
2. 檢查 `git diff` 確認無真實帳號、私人網域、個人路徑、憑證或無關改動。
3. 功能、環境變數或架構變動已同步更新對應 `docs/`、`docs/README.md` 與 `CHANGELOG.md`（並確認是否需月度歸檔）。
4. 影響執行行為的變更已同步至 NAS 並驗證實際業務指標（未同步或未部署時明確回報原因與待辦）。
