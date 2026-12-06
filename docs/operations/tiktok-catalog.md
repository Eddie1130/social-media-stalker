# TikTok Catalog 可靠性、NAS 部署與排障指南

[返回 README](../../README.md) · [文件索引](../README.md) · [TikTok 整合說明](tiktok.md) · [NAS 執行環境](nas.md)

本文件彙整 `tiktok-catalog` 的可靠度與保護機制、匿名／登入雙 Context 隔離設計、NAS 無中斷套用程序、SQLite 線上完整性檢查、HTTP 200 空本文排障流程，以及公開貼文備援監控來源對照。

---

## 1. 現行可靠性與雙 Context 隔離設計

為降低帳號風控並確保長時間穩定運行，`tiktok-catalog` 在單一常駐 Chromium 內隔離「匿名公開查詢」與「持久登入查詢」，並與互動登入容器透過核心檔案鎖互斥：

```mermaid
flowchart TB
    Lock[".catalog-owner.lock（核心 flock 排他鎖）<br/>確保 catalog 與 tiktok-login 不會同時開啟 Profile"]
    Lock -.->|"互斥"| Login["tiktok-login（人工登入／解 CAPTCHA）"]
    Lock --> Catalog["tiktok-catalog（單一 SQLite 寫入者）"]

    subgraph Chromium["常駐普通 Chromium（tiktok-catalog-profile＋32 MiB tmpfs 快取）"]
        Anon["獨立非持久匿名 Context<br/>不載入帳號 Cookies<br/>（TIKTOK_CATALOG_ANONYMOUS_POSTS=1）"]
        Persist["持久登入 Context<br/>保留人工登入 Session 與裝置 Token"]
    end

    AnonRel["匿名關係掃描執行緒<br/>純 Python 簽章＋curl_cffi Chrome TLS<br/>跨工作階段游標接續（不觸碰登入態）"]

    Catalog -->|"公開貼文清單／單篇補查"| Anon
    Catalog -->|"Story／Repost／Profile／Like"| Persist
    Catalog -->|"公開 Relationships（預設 anonymous）"| AnonRel
    Catalog -->|"SQLite BUSY 退避＋交易 rollback 保護"| DB["data/watch/tiktok/catalog/catalog.sqlite"]
```

### 核心保護機制摘要

- **Profile 排他鎖（`.catalog-owner.lock`）**：catalog reader 與手動登入共用核心 `flock` 鎖檔，程序結束自動釋放，鎖檔本身不含 cookies，**切勿在運行中刪除或替換**。跨容器／舊 hostname 殘留的 Chromium `Singleton*` symlink 仍須人工核實後清理，不自動猜測 owner 已退出。
- **瀏覽器子程序群組清理**：browser worker 退出或逾時前清除整個程序群組（含忽略 SIGTERM 的孫程序）並 reap，防止殘留程序持有 stdout 導致管線永久阻塞。
- **SQLite 鎖退避與交易保護**：遇到 `BUSY`／`LOCKED` 以 1–30 秒可取消退避重試；寫入失敗先 rollback 再記錄錯誤，避免把未提交頁面的新 cursor／baseline 誤寫入狀態；非 busy DB 錯誤明確上拋。健康檢查納入 `storageBlocked`，不會掩蓋本機儲存阻塞。
- **停止預算與資源邊界**：Compose 停止寬限為 `2m`（高於 `ffprobe` 60 秒上限及 browser reap／checkpoint 所需時間）。NAS 不支援 CPU CFS quota 時維持 `TIKTOK_CATALOG_CPU_LIMIT=0`。
- **HTTP Cache 實體硬上限**：當 profile 下 `Default/Cache` 與 `Default/Code Cache` 皆為掛載點時（NAS 各設 32 MiB tmpfs），普通 transport 直接使用該處作為 cache root，避免 `/tmp` 被快取塞滿。
- **追蹤關係排程節流**：`tiktok/catalog_relationships.py` 預設採 `TIKTOK_RELATIONSHIP_MODE=anonymous`（由 `catalog_relationship_client.py` 與 `catalog_tiktok_signer.py` 透過 `curl_cffi` Chrome TLS impersonation 於單一背景執行緒執行純唯讀匿名查詢，不觸碰登入 Cookie 或常駐 Chromium，主執行緒維持 `tiktok.sqlite3` 單一寫入者邊界）；遇到單頁上游 `HTTP 200 / 0 bytes` 空本文時自動換新匿名工作階段重試原游標，成功讀取即歸零，同一游標連續兩次回空、真實上游 `HTTP 429`、明確私密（`10222`）或游標停滯即立即停止，確保部分快照絕不產生錯誤取消追蹤事件。必要時可於 `.env` 設 `TIKTOK_RELATIONSHIP_MODE=browser` 回退舊版登入瀏覽器對話框模式，或設 `TIKTOK_RELATIONSHIPS_ENABLED=0` 獨立停用。
- **安全診斷日誌**：失敗日誌輸出結構化 `failureCode`／`failureCategory`、子程序例外類型與來源位置，以及 `browserDiagnostic.postResponse`（`stage`、`status`、`declaredBytes`、`readBytes`、`providerChars`），絕不輸出原始 payload、URL 或 cookies。

### Catalog 核心調校參數速查

| 變數（`.env`） | 預設值 | 說明 |
| --- | --- | --- |
| `TIKTOK_CATALOG_ANONYMOUS_POSTS` | `1` | 公開貼文改用匿名非持久 context；設 `0` 並重建容器即可回復登入查詢，無須動資料庫 |
| `TIKTOK_CATALOG_BROWSER` | `1` | 啟用瀏覽器備援讀取（`0` 為純 HTTP） |
| `TIKTOK_CATALOG_FREEZE_IDLE` | `1` | 請求間暫停頁面腳本（NAS 可設 `0`） |
| `TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS` | `3600` | 定期重建瀏覽器釋放記憶體（`0` 停用） |
| `TIKTOK_CATALOG_QUERY_TIMEOUT_SECONDS` | `180` | 單次完整瀏覽器查詢逾時上限 |
| `TIKTOK_CATALOG_POST_REQUEST_GAP_SECONDS` | `0` | 全帳號兩次排程貼文查詢最短間隔（例如設 `120` 放慢查詢） |
| `TIKTOK_CATALOG_POST_POLL_TEST_SECONDS` | `0` | 單帳號貼文輪詢測試間隔（`0` 沿用預設 300 秒） |
| `TIKTOK_RELATIONSHIPS_ENABLED` | `1` | 每日追蹤關係收集開關 |
| `TIKTOK_RELATIONSHIP_MODE` | `anonymous` | 追蹤關係抓取模式：`anonymous`（無瀏覽器匿名簽章＋跨工作階段游標接續，背景執行緒不阻塞主內容監控）或 `browser`（既有登入對話框捲動回退） |
| `TIKTOK_RELATIONSHIP_PAGE_SIZE` | `20` | 匿名關係分頁單頁請求筆數（允許 `1–30`；實測超過 `30` 上游固定回 `100002`） |
| `TIKTOK_RELATIONSHIP_PAGE_DELAY_SECONDS` | `1.5` | 匿名關係相鄰分頁最短間隔秒數（自動附加 `0–0.5s` 隨機抖動） |
| `TIKTOK_RELATIONSHIP_ROTATE_DELAY_SECONDS` | `1.0` | 遇空本文切換新匿名工作階段前的短暫緩衝秒數 |
| `TIKTOK_RELATIONSHIP_MAX_PAGES` | `550` | 單次匿名關係掃描頁數上限（預設 `20 × 550` 足夠涵蓋約 `10,000` 筆公開分頁窗口） |
| `TIKTOK_RELATIONSHIP_MAX_SESSION_ROTATIONS` | `40` | 單次掃描因空本文最多切換匿名工作階段次數（同一游標連續兩次回空仍立即停止） |
| `TIKTOK_RELATIONSHIP_SCAN_TIMEOUT_SECONDS` | `1800` | 單次匿名關係掃描總時間上限（秒） |
| `TIKTOK_RELATIONSHIP_REGION` | `US` | 匿名工作階段初始化的預設地區碼（頁面 `app-context` 有提供時自動覆蓋） |
| `TIKTOK_RELATIONSHIPS_COOLDOWN_SECONDS` | `180` | 跨方向／跨帳號追蹤關係掃描全域冷卻（秒） |
| `TIKTOK_RELATIONSHIP_TRACE` | `1` | 關係掃描期間於診斷記錄去識別化網路／DOM 追蹤摘要（`1` 啟用、`0` 停用；`browser` 模式適用） |
| `TIKTOK_RELATIONSHIP_FRESH_BROWSER` | `0` | 每次關係掃描前強制關閉重開全新 Chromium（`0` 沿用工作階段、`1` 強制重建；`browser` 模式診斷對照用） |
| `TIKTOK_RELATIONSHIP_MAX_DAILY_SCANS` | `4` | 單一帳號單方向每 24 小時最多關係掃描次數（於主 `.env` 設定，`0` 停用次數上限，完成與私密重查的冷卻仍適用） |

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

- **僅應用程式碼變動時**：優先以既有映像作為基底疊加精簡 `COPY` 層（範例見 [NAS 執行環境：快速疊層部署 SOP](nas.md#快速疊層部署與更新-sop)），避免全量重跑 `apt`／`pip`／Playwright 拖慢 NAS I/O。
- **需要執行完整或子層建置時**：NAS 既有快取為 legacy builder，勿與 BuildKit 輪流切換，也不要使用 `--no-cache`：

```sh
DOCKER_BUILDKIT=0 ./igctl build tiktok-catalog
./igctl up -d --no-build tiktok-vpn tiktok-catalog
./igctl ps -a
```

- **相依服務（如 `stalker-telegram`）hash 漂移、不希望連帶重建時**：先確認僅需替換 catalog，再執行：

```sh
./igctl stop tiktok-catalog
./igctl rm -f tiktok-catalog  # 不加 -v；只移除已停止的容器
./igctl up -d --no-build --no-recreate tiktok-vpn tiktok-catalog
```

- **禁止使用 `up --no-deps tiktok-catalog`**：`igctl` 會主動攔截，且 NAS Compose 2.20 無法正確解析 `network_mode: service:tiktok-vpn`。

---

## 3. 驗證與故障排查

### 3.1 基本健康與 SQLite 線上完整性檢查

```sh
./igctl logs --since 15m --tail 100 tiktok-catalog
docker inspect social-media-stalker-tiktok-catalog-1 --format 'state={{json .State}} restart={{.RestartCount}} image={{.Image}}'
docker stats --no-stream social-media-stalker-tiktok-catalog-1
./igctl exec -T tiktok-catalog python -c 'import sqlite3; s=sqlite3.connect("file:/app/state/tiktok/catalog/catalog.sqlite?mode=ro",uri=True); b=sqlite3.connect(":memory:"); s.backup(b,pages=64,sleep=.05); s.close(); print(b.execute("pragma quick_check").fetchall())'
```

> 務必透過 SQLite online `backup()` 複製到記憶體後再執行 `pragma quick_check`，切勿直接在正式 DB 長時間持有讀鎖。

### 3.2 故障分類與空本文（`HTTP 200 / 0 bytes`）排查決策樹

排查時依序分層：**build／Compose／啟動 → Chromium 初始化／IPC → OOM／exit → health heartbeat → 查詢／HTTP／驗證 → SQLite／磁碟**。

```mermaid
flowchart TD
    Fail["Catalog 查詢失敗或狀態未前進"] --> StartOk{"容器運行中且<br/>Chromium 成功啟動？"}
    StartOk -->|"否：TIKTOK_BROWSER_START_FAILED"| LockCheck["檢查 Profile 是否殘留舊 hostname 的<br/>SingletonLock / Socket / Cookie symlink"]
    StartOk -->|"是"| Diag["檢視日誌 failureCode 與<br/>browserDiagnostic.postResponse"]
    Diag --> Case{"錯誤分類"}
    Case -->|"TIKTOK_CAPTCHA_REQUIRED"| ManualLogin["停止 catalog → 啟動 tiktok-login<br/>透過 noVNC 人工完成驗證"]
    Case -->|"HTTP 403"| Check403["確認 VPN 出口、帳號可見性與登入狀態<br/>（403 不等同 CAPTCHA）"]
    Case -->|"status=200 且 readBytes=0<br/>（stage=provider_empty）"| Empty["單次先觀察退避重試；<br/>持續全空時對照兩組 VPN 出口"]
    Empty --> SwitchVPN["確認無 LIVE 錄影後切換 VPN 出口<br/>必要時調高 POST_REQUEST_GAP_SECONDS"]
    Case -->|"storageBlocked=true"| Disk["檢查磁碟空間、權限與 SQLite quick_check"]
```

- `HTTP 403` 不等同 CAPTCHA；`HTTP 200` 空內容不等同成功。
- Docker `unhealthy` 不會觸發 restart policy，`unless-stopped` 也不會恢復手動停止的容器。
- 判斷服務是否真正刷新，須核對各串流 `lastSuccess` 前進、`consecutiveFailures=0`、`pending` 消化與 `manualRequired=false`，不可只看容器心跳燈號。
- 健康資料保存各帳號的 `officialCounts` 與各類內容 `ready`、`pending`、`unresolved` 計數。作品數及公開讚好數可對照 `post` 與 `like`，官方數字優先取自 `statsV2`。
- **追蹤關係抓取（預設 `anonymous` 模式）**：由 `tiktok/catalog_relationship_client.py` 搭配純 Python 簽章模組 `tiktok/catalog_tiktok_signer.py` 與 `curl_cffi`（Chrome TLS impersonation），經由 `tiktok-vpn` 出口以完全匿名的新工作階段呼叫白名單唯讀端點（`/api/user/detail/`、`/api/user/list/`），絕不觸碰登入 Cookie 或常駐 Chromium，且於單一背景執行緒非阻塞執行、由主執行緒統一寫入 `downloads/relationships/tiktok.sqlite3`。同一游標首次遇 `HTTP 200 / 0 bytes` 空本文或無資料封套時立即切換新匿名工作階段接續原游標，成功讀取即歸零；同一游標連續兩次回空、真實上游 `HTTP 429`、WAF challenge、明確私密（`statusCode=10222`，7 天重查）或游標停滯即立即停止。診斷額外記錄去識別化欄位 `mode`、`pageSize`、`sessionsUsed`、`sessionRotations`、`emptyRecoveries` 與 `durationMs`。公開分頁窗口上限設為 `10,000` 筆（`PLATFORM_CAP=10000`，累計 profile 記憶體上限 `16 MiB`），觸頂標記為 `capped`；完整讀到底且覆蓋率達 `95%` 以上才標記為 `near_complete` 參與異動比對，其餘部分／未達標覆蓋快照僅補充已見成員與 `member_profiles`，絕不產生誤刪事件。
- **追蹤關係回退（`TIKTOK_RELATIONSHIP_MODE=browser`）**：保留既有登入瀏覽器對話框捲動路徑作為回退選項：掃描前 `park()` 開啟乾淨分頁、放行圖片／字型／預熱白名單 GET、點開前等待初始化 7 秒、捲動觸發官方簽章分頁，結束後 `park()` 並恢復預設防護。跨方向／跨帳號皆共用全域冷卻（預設 `180` 秒）、持久退避階梯（`5m → 15m → 1h → 3h → 6h → 12h`，大型部分掃描至少 `15m`，含 `0–15%` 抖動）與每 24 小時上限（預設 `4` 次）。
- noVNC 畫面看到 `Something went wrong` 可能是因為 catalog 為避免重複查詢而主動攔截網頁自身的清單請求，應以 catalog 自身送出的清單回應與各帳號 `lastSuccess` 為準。
- 切換 VPN 出口重建容器後，請確認 `tiktok-catalog`、`tiktok-watch`、`tiktok-browser-resolver` 均指向新 VPN 容器 ID；若遇到舊 hostname 的 Chromium 鎖定，依 [NAS 執行環境：搬遷後瀏覽器無法啟動](nas.md#tiktok-catalog-搬遷後瀏覽器無法啟動) 清理失效 symlink。

### 3.3 追蹤關係掃描網路與 DOM 追蹤（De-identified Trace）

`tiktok/catalog_relationship_trace.py` 會在關係掃描啟用 `TIKTOK_RELATIONSHIP_TRACE=1` 時，將單次掃描的去識別化診斷附加於 `snapshot_diagnostics.details` 與 `TIKTOK_RELATIONSHIP_SNAPSHOT` 日誌的 `trace` 欄位（總序列化大小硬上限 **4,096 bytes**）：

- **環境變數**：
  - `TIKTOK_RELATIONSHIP_TRACE`（預設 `1`）：啟用／停用關係掃描追蹤收集，不改變既有請求守衛放行／封鎖規則。
  - `TIKTOK_RELATIONSHIP_FRESH_BROWSER`（預設 `0`）：設為 `1` 時，每次關係掃描前先關閉既有瀏覽器再啟動全新 Chromium（釋放 Profile 鎖並重置狀態），用於排查工作階段複用與空回應關聯。
- **追蹤欄位摘要**：
  - `freshBrowser`、`browserAgeS`、`scanIndex`：本次掃描是否新建瀏覽器、瀏覽器存活秒數與累計關係掃描序號。
  - `marks`：關鍵時間里程碑（毫秒：`navigated`、`hydrated`、`clicked`、`end`）。
  - `allowed`／`blocked`／`blockedOtherKeys`：守衛放行計數（`{METHOD} {host}`）與封鎖計數（`{reason} {METHOD} {host} {path}`，最多 30 組、超額計入 `blockedOtherKeys`）。
  - `userList`／`userListDropped`／`failed`：`/api/user/list/` 回應（最多保留前 6 筆＋後 6 筆）之狀態碼、`scene`、`contentLength`、`contentType`、`server`、回應標頭名稱、query 參數**鍵名**、`x-*` 請求標頭名稱、`verifySignal`（是否出現 `bdturing`／`verify` 標頭）、實際讀取位元組 `bytes` 與網路失敗碼。
  - `cookies`：僅記錄 `msToken`、`ttwid`、`s_v_web_id`、`_waftokenid`、`bm_s`、`bm_lso`、`odin_tt` 的存在與剩餘 TTL 秒數、`sessionid` 僅記錄是否存在，以及 `msTokenChanged`（記憶體雜湊比對布林值）。
  - `dom`：點擊後檢查可見 `[role="dialog"]` 數、成員連結數、CAPTCHA／登入彈窗旗標與錯誤文字分類（僅類別標籤）。
- **去識別化保證**：路徑中的 `/@username`、長數字 ID 與 24+ 字元權杖分別正規化為 `/@{user}`、`{n}`、`{x}`；非 TikTok／ByteDance／Akamai 白名單網域一律歸為 `other`；全程**不保留** query 值、帳號名、`secUid`、Cookie 值、雜湊字串或回應本文，並在輸出前執行最終字串清理檢查。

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
