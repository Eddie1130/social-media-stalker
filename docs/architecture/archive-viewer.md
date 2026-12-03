# 封存、追蹤關係與網頁檢視器

[返回 README](../../README.md) · [文件索引](../README.md)

本文件說明 `main` 已上線的**三平台內容與追蹤關係 SQLite 封存架構**，以及存放於備份分支 `wip/archive-viewer-v1` 的**唯讀網頁檢視器原型設計與改善審查**。

> **現況說明**：
> - **追蹤關係收集器（`main` 已啟用）**：Instagram、X 與 TikTok 三個平台皆已內建每日追蹤者／追蹤中快照收集，各自寫入 `downloads/relationships/{instagram,x,tiktok}.sqlite3`。
> - **網頁檢視器原型（位於 `wip/archive-viewer-v1`）**：唯讀網頁介面（`demo/` 與 `viewer-profile-socket.mjs`）目前獨立保存於備份分支待重構，其追蹤關係頁面原型目前已對接 Instagram 與 X。

```mermaid
flowchart LR
    MediaWatch["Instagram、X、TikTok<br/>內容監控（main）"] -->|"寫入媒體、文案與時間"| MediaArchive["內容封存<br/>downloads/instagram、x、tiktok"]
    FollowWatch["Instagram、X、TikTok<br/>追蹤關係收集器（main）"] -->|"寫入快照與可用帳號欄位"| FollowDB["追蹤關係封存<br/>downloads/relationships/*.sqlite3"]
    MediaArchive -->|"背景掃描建立記憶體索引"| Viewer["唯讀檢視器原型<br/>archive-viewer（wip 分支）"]
    FollowDB -->|"唯讀查詢（原型對接 IG／X）"| Viewer
    Csv["既有 X CSV"] -->|"依成員 ID 補充欄位"| Viewer
    Browser["瀏覽器<br/>最新封存／追蹤關係"] <-->|"網頁、API、媒體"| Access["Cloudflare Access<br/>與 Tunnel"]
    Access <--> Viewer
    Viewer <-->|"缺少欄位時才補查<br/>透過本機 Unix socket"| Sessions["NAS 既有登入<br/>IG 監控／X 查詢服務"]
```

---

## 1. 內容封存與檢視索引

各平台的監控將下載的圖片、影片及可取得的貼文資訊寫入 NAS 的 `downloads/`。檢視器以唯讀方式掃描這些檔案，把同一則貼文或同一場直播的媒體整理成卡片：

- 標題優先使用封存文案的第一行，日期優先使用封存記錄的發文或錄影時間；缺少記錄時才退回檔案修改時間。
- 排除 Synology 自動產生的 `@eaDir` 與 `SYNOFILE_THUMB`，避免將縮圖與其產生時間誤顯為貼文。
- 貼文索引保存於記憶體，每次掃描完成後等待 15 分鐘再執行下一輪；初次索引尚未完成時，貼文與媒體 API 暫時回傳 `503`，背景更新期間則繼續提供上一份可用索引。

---

## 2. 追蹤關係封存（`main` 現行架構）

Instagram（`src/instagram/ig-relationships.mjs`）、X（`x_worker/x_relationships.py`）與 TikTok（`tiktok/catalog_relationships.py`）的收集器皆呼叫共用的 [`shared/relationship_archive.py`](../../shared/relationship_archive.py)，完成一輪後約一天再掃描「追蹤者（`followers`）」與「追蹤中（`following`）」，兩個方向各自保存快照，時間可不同步。

可在 `.env` 設定 `IG_RELATIONSHIPS_ENABLED=0`、`X_RELATIONSHIPS_ENABLED=0` 或 `TIKTOK_RELATIONSHIPS_ENABLED=0` 暫停個別平台。TikTok 網頁端名單可能受平台限制只提供前 5,000 筆。

| SQLite 資料表 | 保存內容 |
| --- | --- |
| `snapshots` | 目標帳號、關係方向、觀測時間（Unix 秒）、預期人數、完整狀態，以及成員 ID 與帳號名稱。 |
| `member_profiles` | 名單回應已提供的顯示名稱、頭像網址、簡介、計數或其他可用欄位。每個平台按成員 ID 保留一份，可供多份名單共用。 |
| `snapshot_diagnostics` | 分頁與收集結果的診斷資訊，用來追查名單為何不完整。 |
| `checkpoint_receipts` | 透過 `observation_id` 記錄已提交快照，確保續跑重試具冪等性。 |
| `changes` | 相鄰兩次**完整快照**之間的新增、移除及改名紀錄。 |

### 快照判定與按需補查流程

```mermaid
sequenceDiagram
    participant Collector as 平台追蹤關係收集器
    participant DB as relationships/*.sqlite3
    participant Viewer as 網頁檢視器原型
    participant Socket as 本機 Unix Socket（IG / X 登入）

    Collector->>Collector: 分頁掃描 followers / following
    alt 掃描完成且去重人數符合預期
        Collector->>DB: 寫入完整快照（complete=1）並與上一筆完整快照計算 changes
    else 遭截斷、受權限限制或分頁錯誤
        Collector->>DB: 寫入部分快照（complete=0）與 diagnostics，保留既有完整基準
    end

    Viewer->>DB: /api/relationships 讀取各方向最新完整（或部分）快照與 member_profiles
    Viewer->>Viewer: 僅當缺頭像／數值的卡片進入可視區
    Viewer->>Socket: /api/profiles 按需即時補查（最多 8 位，上限 45 秒）
    Socket-->>Viewer: 回傳即時欄位（僅暫存記憶體，不寫入新檔）
```

---

## 3. 網頁檢視器功能設計（`wip/archive-viewer-v1`）

- **最新封存**：透過 `/api/posts` 依平台、帳號與關鍵字篩選，每次回傳 60 筆。選擇 X 後可搭配 JST 起訖日期以及原創貼文、轉發、回覆或引用篩選；點開卡片可檢視文案、原文連結與媒體播放。
- **追蹤關係**：透過 `/api/relationships` 一次取得所選平台的名單及已有詳情。每個方向優先採用最新完整快照；若尚未有完整快照，則使用最新部分快照並標示已取得／預期人數。「互相追蹤」為兩份所選名單依成員 ID 的交集。
- **帳號詳情補查**：優先使用 SQLite 已有欄位，X 另支援舊 CSV 補缺。缺少頭像或追蹤者數的卡片進入可視區域時，`/api/profiles` 才經由本機 Unix socket 透過 NAS 既有登入即時補查；結果僅暫存於記憶體，不寫入新的個人資料檔。
- **數字與日期排序**：先排列已有資料，最多即時補查 8 位成員（等待上限 45 秒）；缺值者置於末尾並顯示覆蓋筆數。

### 相關程式位置

| 功能 | 狀態與位置 |
| --- | --- |
| 收集追蹤名單 | `main`：[Instagram](../../src/instagram/ig-relationships.mjs)、[X](../../x_worker/x_relationships.py)、[TikTok](../../tiktok/catalog_relationships.py) |
| 寫入關係快照 | `main`：[shared/relationship_archive.py](../../shared/relationship_archive.py) |
| 檢視器原型 | `wip/archive-viewer-v1`：`demo/archive_viewer.py`、`demo/viewer_access.py`、`demo/viewer_profiles.py`、`demo/viewer/`、`demo/compose.viewer.yml` |

若需檢視分支內的原型程式，可在不切換工作分支的情況下用唯讀指令查看：

```sh
git show wip/archive-viewer-v1:demo/compose.viewer.yml
```

---

## 4. 已知問題與待改進項目（2026-12-02 審查）

> 本節整理自原型審查，作為重構併回 `main` 前的必要修正清單；NAS 實際索引耗時、Tunnel 驗證、瀏覽器播放與真實登入補查須於部署環境驗收。

### 4.1 優先修正

| 順序 | 問題與影響 | 建議修正與驗收重點 |
| --- | --- | --- |
| 1．封存索引中斷 | `archived_posts()` 允許無媒體但有純空白文案的 X 貼文通過，標題分支讀取空的 `files[0]` 拋出 `IndexError`；`refresh_catalog()` 未捕捉導致背景執行緒終止，`/health` 仍回 204。 | 先正規化文案並略過同時缺文案與媒體的記錄；健康端點分開回報程序存活、索引可用性、上次成功時間與略過筆數。 |
| 2．帶錯名單誤標完整 | X 分頁收集判定 `finished` 時未排除回應中的 `errors`，若最後一頁帶錯但人數湊巧符合預期，可能被標為完整並影響 `changes` 基準。 | 整次掃描與續跑期間保留影響名單的錯誤，無法確認完整時維持部分快照，避免誤算取消追蹤差異。 |
| 3．X 續跑進度清除過早 | `collect()` 先刪 checkpoint 再呼叫 `save()`；若 SQLite 寫入失敗將遺失續跑游標。 | 待交易提交成功後再清除 checkpoint，配合 `observation_id` 冪等收據讓重試安全無重複。 |

### 4.2 關係頁資料品質與效能改進

- **補上 TikTok 追蹤關係檢視**：將已收集的 `downloads/relationships/tiktok.sqlite3` 納入檢視器關係頁。
- **顯示各方向觀測時間**：回傳並顯示「追蹤者」與「追蹤中」各自採用的快照時間，以及更新的部分掃描覆蓋率，並在互追數旁標示為所選兩份名單的交集。
- **按欄位補查與合併**：X `lookup()` 依所需欄位決定是否呼叫 socket，合併時保留 SQLite 已知的 `0` 與 `false`，避免被舊 CSV 覆蓋。
- **縮小 `/api/profiles` 查詢範圍**：先鎖定指定目標的兩份快照驗證成員資格，再查詢必要欄位，移除整批重建全平台 `relationships(platform)` 的呼叫。
- **離線排序沿用封存數字**：Instagram socket 不可用時，仍允許依 SQLite 已封存數字排序，僅停用即時補查並保留離線提示。
- **確認來源端的授權邊界**：檢視器原型（`demo/viewer_access.py`）已引入 Cloudflare Access 環境變數（`ARCHIVE_VIEWER_ACCESS_TEAM_DOMAIN`、`ARCHIVE_VIEWER_ACCESS_AUD`），部署時須實測無效／過期憑證無法存取 API 與媒體，並確認 NAS 容器網路隔離邊界。

### 4.3 GUI 規劃：動態牆原位閱讀與官方嵌入

- 將卡片從「整張按鈕開對話框」改為單欄貼文串，直接在原位展開文案、翻閱相簿或播放影片，僅放大媒體時開啟對話框。
- **三平台呈現原則**：
  - **Instagram**：多圖保序左右翻頁、文案就地展開；公開且允許嵌入的貼文／Reel 可提供官方嵌入，已過期 Story 直接使用 NAS 媒體。
  - **X**：文字在前、媒體在後，純文字收起封面；有來源資料才標示轉發者／原作者／引用；公開貼文可提供官方嵌入。
  - **TikTok**：直式影片卡片內播放，LIVE 錄影維持原比例並標示錄製時間；有確切貼文 ID 可提供官方 Embed Player，歷史直播錄影固定使用 NAS 檔案。
- **互動順序**：一律先立即顯示 NAS 封存內容，提供「顯示官方貼文（隔離頁面按需載入，符合 CSP）」與「前往原文」，並始終保留「看封存版本」與捲動／頁次狀態。
