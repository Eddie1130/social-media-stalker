# TikTok Catalog 可靠性、NAS 部署與排障指南

[返回文件索引](../README.md) · [TikTok 整合說明](tiktok.md)

本文件整併原 TikTok catalog 可靠性修復、NAS 無中斷套用程序、匿名公開貼文與空本文排障流程，以及公開貼文備援監控來源摘要。

---

## 1. 現行可靠性與保護機制

- **Profile 排他鎖（`.catalog-owner.lock`）**：catalog reader 與手動登入共用核心 `flock` 鎖檔，程序結束自動釋放，鎖檔本身不含 cookies，**切勿在運行中刪除或替換**。跨容器／舊 hostname 殘留的 Chromium `Singleton*` symlink 仍須人工核實後清理，不自動猜測 owner 已退出。
- **瀏覽器子程序群組清理**：browser worker 退出或逾時前清除整個程序群組（含忽略 SIGTERM 的孫程序）並 reap，防止殘留程序持有 stdout 導致管線永久阻塞。
- **SQLite 鎖退避與交易保護**：遇到 `BUSY`／`LOCKED` 以 1–30 秒可取消退避重試；寫入失敗先 rollback 再記錄錯誤，避免把未提交頁面的新 cursor／baseline 誤寫入狀態；非 busy DB 錯誤明確上拋。健康檢查納入 `storageBlocked`，不會掩蓋本機儲存阻塞。
- **停止預算與資源邊界**：Compose 停止寬限為 `2m`（高於 `ffprobe` 60 秒上限及 browser reap／checkpoint 所需時間）。NAS 不支援 CPU CFS quota 時維持 `TIKTOK_CATALOG_CPU_LIMIT=0`。
- **HTTP Cache 實體硬上限**：當 profile 下 `Default/Cache` 與 `Default/Code Cache` 皆為掛載點時（NAS 各設 32 MiB tmpfs），普通 transport 直接使用該處作為 cache root，避免 `/tmp` 被快取塞滿。
- **安全診斷日誌**：失敗日誌輸出結構化 `failureCode`／`failureCategory`、子程序例外類型與來源位置，以及 `browserDiagnostic.postResponse`（`stage`、`status`、`declaredBytes`、`readBytes`、`providerChars`），不輸出原始 payload、URL 或 cookies。
- **匿名公開貼文查詢（`TIKTOK_CATALOG_ANONYMOUS_POSTS`）**：預設 `1`，公開貼文（含單篇查詢）改用同一 Chromium 的獨立非持久匿名 context，不載入帳號 cookies；Story、轉發、profile 與 like 維持原持久登入 context。設為 `0` 並重建 catalog 容器即可回復登入查詢，無須更動資料庫或 profile。

---

## 2. NAS 安全部署與無中斷套用

### 2.1 部署前檢查

部署前確認本機與 NAS 程式碼一致、備份重要狀態並保留舊映像 tag；**不要**以還原舊通知收據或舊 SQLite 來回退程式碼。

```sh
cd /volume1/docker/social-media-stalker
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
git status --short
git rev-parse HEAD
./igctl preflight
./igctl config --quiet
./igctl config --hash tiktok-vpn
docker inspect social-media-stalker-tiktok-vpn-1 --format '{{index .Config.Labels "com.docker.compose.config-hash"}}'
```

- `./igctl preflight` 會檢查整個專案的 Compose 與 CPU quota 相容性；若有自訂 `--env-file`，部署時須使用同一檔案。
- **確認 VPN config hash 一致**：若 hash 不同，先釐清差異並確認 LIVE 沒有正在錄影或上傳，取得同意後再排程重建 VPN。

### 2.2 建置與套用原則

- **僅應用程式碼變動時**：依 [AGENTS.md](../../AGENTS.md) 規範，優先以既有映像作為基底疊加精簡 `COPY` 層，避免全量重跑 `apt`／`pip`／Playwright 拖慢 NAS I/O。
- **需要執行完整或子層建置時**：NAS 既有快取為 legacy builder，勿與 BuildKit 輪流切換，也不要使用 `--no-cache`：

```sh
DOCKER_BUILDKIT=0 ./igctl build tiktok-catalog
./igctl up -d --no-build tiktok-vpn tiktok-catalog
./igctl ps -a
```

- **相依服務（如 `ig-telegram`）hash 漂移、不希望連帶重建時**：先確認僅需替換 catalog，再執行：

```sh
./igctl stop tiktok-catalog
./igctl rm -f tiktok-catalog  # 不加 -v；只移除已停止的容器
./igctl up -d --no-build --no-recreate tiktok-vpn tiktok-catalog
```

- **禁止使用 `up --no-deps tiktok-catalog`**：`igctl` 會攔截，且 NAS Compose 2.20 無法正確解析 `network_mode: service:tiktok-vpn`。

---

## 3. 驗證與排障

### 3.1 基本健康與 SQLite 線上完整性檢查

```sh
./igctl logs --since 15m --tail 100 tiktok-catalog
docker inspect social-media-stalker-tiktok-catalog-1 --format 'state={{json .State}} restart={{.RestartCount}} image={{.Image}}'
docker stats --no-stream social-media-stalker-tiktok-catalog-1
./igctl exec -T tiktok-catalog python -c 'import sqlite3; s=sqlite3.connect("file:/app/state/tiktok/catalog/catalog.sqlite?mode=ro",uri=True); b=sqlite3.connect(":memory:"); s.backup(b,pages=64,sleep=.05); s.close(); print(b.execute("pragma quick_check").fetchall())'
```

> 務必透過 SQLite online `backup()` 複製到記憶體後再做 `pragma quick_check`，不要直接在正式 DB 長時間持有讀鎖。

### 3.2 故障分類原則

排查時依序區分：**build／Compose／啟動 → Chromium 初始化／IPC → OOM／exit → health heartbeat → 查詢／HTTP／驗證 → SQLite／磁碟**。

- `HTTP 403` 不等同 CAPTCHA；`HTTP 200` 空內容不等同成功。
- Docker `unhealthy` 不會觸發 restart policy，`unless-stopped` 也不會恢復手動停止的容器。
- 判斷服務是否真正刷新，須核對各串流 `lastSuccess` 前進、`consecutiveFailures=0`、`pending` 消化與 `manualRequired=false`，不可只看容器心跳燈號。

### 3.3 貼文收到空本文（`HTTP 200 / 0 bytes`）排查步驟

若失敗日誌的 `browserDiagnostic.postResponse` 顯示 `status=200`、`declaredBytes=0`、`readBytes=0`（`stage=provider_empty`），代表貼文清單回應確為空本文：

> 注意：noVNC 畫面看到 `Something went wrong` 可能是因為 catalog 為避免重複查詢而主動攔截網頁自身的清單請求，應以 catalog 自身送出的清單回應與各帳號 `lastSuccess` 為準。

1. **先觀察退避重試**：單次空本文不重設游標或通知收據，由既有退避排程重試。
2. **多串流持續回空時對照 VPN 出口**：使用相同映像、帳號與匿名設定，從兩個隔離的 VPN 出口各做一次唯讀測試（歷史對照曾出現單一出口全回 0 bytes、另一出口正常回傳 20 筆）。
3. **切換 VPN 出口**：確認 LIVE 未在錄影後套用新出口，待 VPN 啟動並確認出口 IP 後，驗證 `tiktok-catalog`、`tiktok-watch`、`tiktok-browser-resolver` 均指向新 VPN 容器 ID；若遇到舊 hostname 的 Chromium 鎖定，依 [NAS 執行環境](nas.md#tiktok-catalog-搬遷後瀏覽器無法啟動) 清理失效 symlink。
4. **需要放慢貼文查詢頻率時**：可調整 `TIKTOK_CATALOG_POST_REQUEST_GAP_SECONDS`（例如 `120`，全帳號兩次排程貼文查詢至少間隔 2 分鐘，涵蓋分頁與重試；設回 `0` 恢復原排程）。

---

## 4. 公開貼文備援與官方／第三方來源對照

當瀏覽器抓取受出口或風控影響時，已知替代來源的規格與限制摘要如下（均未繞過平台驗證）：

| 來源 | 適用性與核心限制 |
| --- | --- |
| **TikTok Display API** | 需應用核准且**目標創作者親自 OAuth 授權** `video.list`；提供依發佈時間倒序的公開影片清單（每頁最多 20 筆），不提供原檔下載或相片輪播清單，且無法由監看者帳號代他人授權。 |
| **TikTok Research API** | 可依帳號查公開影片，但僅限核准的研究機構，且官方明載新影片進入索引可延遲達 **48 小時**，不適合分鐘級監控。 |
| **Content Posting API Webhook** | 僅追蹤經該合作流程發佈的貼文，不涵蓋一般帳號自發貼文。 |
| **Data Portability API** | 限 EEA／英國使用者且須創作者授權與應用審核。 |
| **Creator Embed / RSSHub** | 僅抓取公開創作者嵌入頁精選的最多 10 支近期影片，無完整歷史分頁，可作自架第二近期訊號。 |
| **RSS.app / Apify Clockworks** | 免登入追蹤公開個人頁；屬外部託管服務，需另實測更新延遲、相片覆蓋與費用，且接入 Telegram 仍需以貼文 ID 做去重與差異比對。 |
| **TikTok App 個別推播通知** | 官方支援針對特定帳號開啟貼文推播，可作為人工補查與漏訊對照訊號。 |
