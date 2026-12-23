# X／Twitter 監控與歷史封存

[返回 README](../../README.md) · [文件索引](../README.md) · [Telegram 控制與操作](telegram.md)

X 功能直接整合於現有 Node.js／Docker 架構（`x-watch`），與 Instagram、TikTok 共用同一個 Telegram Bot、白名單與下載根目錄。系統採用**雙引擎協作**：日常監控與單篇連結下載使用 FxTwitter（免登入）；全量歷史回補、停機缺口補抓與每日追蹤關係快照則由獨立 Python 子程序透過 `twscrape` 帳號池執行，兩者並行且共用同一套媒體下載佇列。

---

## 一、雙引擎架構與缺口自動補抓原理

```mermaid
flowchart LR
    Ctrl["data/control/<br/>訂閱清單與回補請求（唯讀）"] --> Watch["src/x/x-watch.mjs<br/>Node.js 主排程與下載佇列"]
    Watch -->|"日常輪詢／單篇連結（免登入）"| Fx["FxTwitter API"]
    Watch -->|"歷史回補／缺口補抓／追蹤關係"| Py["Python 子程序（twscrape 0.21.0）<br/>x_history_worker.py / x_relationships.py"]
    Py <--> Pool["data/x-accounts/accounts.db<br/>X 登入帳號池"]
    Fx & Py -->|"寫入貼文 JSON、ALT 與待下載項目"| Pending["data/watch/x/pending/<br/>與 worker.json"]
    Pending -->|"共用有界並行下載"| Archive["downloads/x/{帳號}/<br/>posts/、media/ 與 relationships/x.sqlite3"]
    Watch -->|"寫入待配送事件"| Events["data/watch/x/events/ → stalker-telegram"]
```

### 停機恢復與自動缺口判斷流程

服務重啟或經歷一段停機時間後，`x-watch` 會先以日常 FxTwitter 輪詢取得近期最多 100 筆貼文，再依下列決策決定是否排入「監控缺口補抓」：

```mermaid
flowchart TD
    Wake["恢復輪詢：FxTwitter 取得近期最多 100 筆"] --> Check{"非空清單且未滿 100 筆，<br/>或已接回上次最新原創／回覆／引用貼文？"}
    Check -->|"是（已涵蓋空窗）"| Quiet["安靜封存停機期間新貼文<br/>不逐篇補發通知"]
    Check -->|"否（清單已滿未接回、或回傳空清單）"| Gap["排入「監控缺口補抓」任務<br/>自動合併尚未執行的缺口日期範圍"]
    Gap --> NextPoll["後續每次成功輪詢重新檢查<br/>若已涵蓋則自動撤銷未開始的缺口任務"]
```

> 這是基於近期清單的涵蓋判斷，不保證 X 提供的資料完整無缺；使用者主動點擊的「一鍵歷史回補」與已經執行中的任務不會被自動取消。

---

## 二、啟動、升級與環境變數

升級前請保留並備份既有 `data/`、`downloads/`、`.env` 與 `.env.telegram`：

```sh
./igctl build x-watch stalker-telegram
./igctl up -d --force-recreate stalker-telegram x-watch
./igctl logs -f x-watch stalker-telegram
```

`igctl` 會自動載入 `docker/compose.x.yml`。`x-watch` 透過 `network_mode: service:tiktok-vpn` 共用 Surfshark VPN 出口（所有 FxTwitter、`twscrape` 與媒體下載連線皆經由 VPN 傳出；若日後重建 `tiktok-vpn`，須連同 `x-watch` 一併重建）。X 功能需要 `IG_TELEGRAM_CONTROL=1`（預設值）；若設為 `0`，`x-watch` 會保持停用。

| 變數（`.env`） | 預設值 | 用途 |
| --- | --- | --- |
| `X_ENABLED` | `1` | 設為 `0` 停用 X Worker 與傳送；既有設定與檔案保留 |
| `X_TARGET_USERNAMES` | 空白 | 逗號分隔初始帳號，僅於**全新 Telegram 設定初始化**時匯入擁有者 |
| `X_CHECK_INTERVAL_SECONDS` | `300` | 日常 FxTwitter 輪詢間隔（`60–86400` 秒） |
| `X_AVATAR_ENABLED`／`X_AVATAR_INTERVAL_SECONDS` | `1`／`3600` | 頭像高畫質版本追蹤與靜默歷史封存開關與補查間隔（`300–86400` 秒） |
| `X_HEADER_ENABLED`／`X_HEADER_INTERVAL_SECONDS` | `1`／`3600` | 橫幅（`header_photo`）1500×500 高畫質版本追蹤與靜默歷史封存開關與補查間隔（`300–86400` 秒） |
| `X_WORK_INTERVAL_SECONDS` | `5` | 內部工作迴圈間隔（`1–60` 秒），不影響輪詢週期 |
| `X_SCHEDULER` | `legacy` | Pending 排程實作：`legacy`（每輪全量排序）或 `indexed`（持續維護優先佇列＋歷史 key 反向索引，Epic #24 T04） |
| `X_EVENT_DRIVEN` | `0` | 事件驅動排程開關：`0`（固定 `X_WORK_INTERVAL_SECONDS` 間隔）或 `1`（有待處理工作時立即續跑、閒置依最早到期時間睡眠上限 60s，Epic #24 T06） |
| `X_HISTORY_ENABLED` | `1` | 設為 `0` 暫停歷史回補任務並保留佇列；日常監控照常運行 |
| `X_HISTORY_MODE` | `deep` | 歷史搜尋模式（`deep`、`balanced`、`fast`） |
| `X_HISTORY_JITTER_MIN`／`X_HISTORY_JITTER_MAX` | `1.5`／`3.5` | 完成每個搜尋視窗後的隨機間隔（秒），降低連發風控且不大幅拖延進度 |
| `X_HISTORY_MAX_CONSECUTIVE_FAILURES` | `3` | 連續失敗視窗上限（達標即觸發 `X_SEARCH_CIRCUIT_OPEN` 熔斷中止；`0` 停用） |
| `X_RELATIONSHIPS_ENABLED` | `1` | 設為 `0` 暫停追蹤者／追蹤中快照 |
| `X_FOLLOWING_INTERVAL_SECONDS` | `86400` | 自動掃描 `following` 間隔（預設 1 天；僅數百筆、風險低） |
| `X_FOLLOWERS_INTERVAL_SECONDS` | `604800` | 自動掃描 `followers` 間隔（預設 7 天；設 `0` 僅限手動觸發） |
| `X_RELATIONSHIP_PAGE_DELAY_MIN`／`MAX` | `3.0`／`7.0` | 追蹤關係每頁之間的隨機停頓（秒），避免零延遲連發數百頁 |
| `X_RELATIONSHIP_DAILY_PAGE_BUDGET` | `300` | 追蹤關係 UTC 單日全域頁數上限（達標即保存游標至隔日續傳；`0` 不限制） |
| `X_ACCOUNTS_DIR` | `./data/x-accounts` | 主機端 `twscrape` 帳號池目錄（內含 `accounts.db`） |
| `X_POOL_MIN_ACTIVE` | `1` | 帳號池最低可用帳號門檻（`1–100`）；低於門檻或 `active=0` 時告警 |
| `X_POOL_ALERT_COOLDOWN_SECONDS` | `3600` | 帳號池短時間震盪重發告警冷卻秒數（`0–604800`）；等級升級（`low → empty`）不受冷卻延遲 |
| `X_CPU_LIMIT` | `0.5` | X 容器 CPU 核心上限（NAS 不支援 CFS quota 時須設為 `0`） |
| `X_MEMORY_LIMIT` | `768m` | 整個 X 容器（含 Python 子程序）的記憶體上限 |
| `X_NODE_OPTIONS` | `--max-old-space-size=384` | 限制 Node.js 舊世代 heap，保留記憶體給 Python 子程序 |
| `ARCHIVE_PRESSURE_ENABLED` | `1` | 啟用共用 NAS I/O 背壓降載 |

修改 `.env` 後執行 `./igctl up -d --force-recreate x-watch stalker-telegram` 套用。

---

## 三、Telegram 操作、ALT 擷取與傳送規則

在 Bot 私人聊天使用 `/menu` 進入 **X / Twitter**，或直接輸入指令：

- `/xadd alice`：新增個人 X 訂閱。
- **細項通知開關**：每個帳號可分別開關原創（Post）、轉發（Repost）、回覆（Reply）、引用（Quote）通知；關閉通知仍持續封存。
- **一鍵歷史回補**：於帳號選單觸發，自動取得帳號建立日期並回補至啟動當天，無須手動填日期。
- **手動連結下載**：直接貼上 `x.com`、`twitter.com` 或 `fxtwitter.com` 的單篇貼文連結（或 `/download <連結>`），每則訊息 IG／X 合計最多 10 個連結，不須先訂閱亦不受自動通知開關限制。貼帳號首頁時會先詢問是否加入訂閱。
- **媒體配送失敗**：Telegram 開始上傳前若暫時讀不到封存檔，會以 1、3、6 秒的間隔重試原分組。若已收到 `X_LOCAL_FILE_UNAVAILABLE`，可重新貼上貼文連結發起新的手動下載。NAS 日誌的 `X_MEDIA_PREPARE_FAILED` 會記錄安全的錯誤分類與是否會再試。
- **引用貼文與圖片 ALT 保存**：
  - 引用貼文（Quote）會同時保留被引用原文作者、ID、時間與連結，於通知與手動下載一致呈現（格式見 [Telegram 內容通知格式總覽](../architecture/telegram-message-formats.md)）。
  - FxTwitter 與 `twscrape` 都會逐張保存圖片／GIF 的 `altText`（來自來源 `ext_alt_text`）於本機貼文 JSON；申請 ZIP 封存匯出時會自動整理為 `X-ALT.txt` 與 `export-manifest.json` 的 `mediaAlt` 欄位。
  - **舊封存純補抓圖片 ALT（防倒退）**：針對歷史已封存但缺 `altText` 的舊貼文，可透過 `x_history_worker.py alt-backfill` 只補查 metadata、**不重新下載圖片**，並於寫回前核對貼文 ID、作者、URL 配置與本機圖片大小／檔頭簽章／SHA-256；若 API 重查省略 ALT，**絕不覆蓋先前已保存的有效 ALT**：
    ```sh
    ./igctl exec -T x-watch python3 /app/x_worker/x_history_worker.py alt-backfill \
      --username alice --root /downloads --accounts-db /app/x-accounts/accounts.db \
      --state /app/state/x/alt-backfill-alice.json --limit 100
    ```
    （支援 `--post-id <id>`、`--dry-run` 與 `--force`；遇帳號池限流時安全保留 checkpoint 並回傳 exit code `2`。）
- **檔案上傳上限**：透過 `igctl` 內建 Local Bot API 時單檔上限為 **2,000 MB**（若改用雲端 Bot API 則為 50 MB）；超過上限的檔案保留於本機並於聊天室回報。單則超過 10 件媒體分組傳送，超長文案自動接續補發文字。
- **頭像與橫幅（`header_photo`）版本追蹤與去重**：啟用 `X_AVATAR_ENABLED=1` 與 `X_HEADER_ENABLED=1`（預設）時，`x-watch` 會先於每次日常 FxTwitter 時間軸輪詢中零額外請求地提取目標帳號頭像與橫幅；若帳號無貼文或時間軸未帶個人資料欄位則共用一次 FxTwitter Profile API 查詢定時補查。頭像自動去除 `_normal`／`_200x200`／`_400x400` 等後綴抓取原圖（白名單 `pbs.twimg.com/profile_images/`，404 自動回退 `_400x400` 與原回應版本，安全略過預設頭像）；橫幅優先抓取 `pbs.twimg.com/profile_banners/{userId}/{bannerId}/1500x500` 高畫質版本（404 依序回退 `1080x360`、`600x200` 與基礎網址，無橫幅則安全略過）。版本識別優先採用路徑中的 `profile_image_id`／`profile_banner_id`，否則改以正規化路徑 SHA-256 雜湊值去重，採靜默歷史封存（不發送 Telegram 通知），分別原子寫入 `avatar/history.json` 與 `header/history.json`，並同步納入 ZIP 封存匯出與 Archive Viewer。
- **多人與基準規則**：首次成功輪詢只建立基準並靜默封存，不補發既有貼文；新訂閱者加入已被監控的帳號也不重送舊內容。移除最後一位訂閱者才停止後續輪詢，已存檔案保留。

---

## 四、設定與維運 twscrape 帳號池

日常 FxTwitter／vxTwitter 抓取與單篇手動下載不需要帳號池；**歷史回補、停機缺口補抓與追蹤關係快照**需要至少一個有效的 X 登入 session。憑證僅由管理員於主機端操作，絕不透過 Telegram、命令列參數或 Git 傳送或保存。

> **重要**：`twscrape` 自動帳密登入目前會觸發 X 反機器人攔截（**error 366**）而失敗。新增或替換帳號時請務必採用「**手動瀏覽器登入 ＋ `add-cookie` 匯入**」，切勿執行 `twscrape login_accounts`。

### 4.1 安全檢查帳號池狀態（不外洩帳密與帳號名稱）

可透過輔助腳本 `./scripts/x-pool.sh`（或直接執行 `x_history_worker.py status --detail`）唯讀檢查帳號池計數與匿名化槽位診斷（僅回傳槽位序號、`active`、`hasCookies`、`hasProxy`、`activeLocks` 與固定列舉 `errorCategory`，絕不輸出使用者名稱、Cookie 或代理帳密）：

```sh
./scripts/x-pool.sh status --detail
```

範例輸出（已去識別化）：

```json
{
  "status": "unavailable",
  "total": 3,
  "active": 0,
  "inactive": 3,
  "locked": 0,
  "available": 0,
  "nextAvailableAt": null,
  "slots": [
    {"index": 1, "active": false, "locked": false, "activeLocks": 0, "nextUnlockAt": null, "hasCookies": true, "hasProxy": false, "errorCategory": "suspended_or_locked", "lastUsed": "2026-12-20 10:00:00"}
  ]
}
```

### 4.2 手動瀏覽器登入並透過 `add-cookie` 新增帳號（逐步操作）

若既有 `accounts.db` 來自其他機器，請先停止原程序（或使用 SQLite online backup，勿直接複製仍有未提交 WAL 的主檔），再放入 `X_ACCOUNTS_DIR`。欲補入新帳號（不須刪除既有停權槽位，`twscrape` 僅會選用 `active=1` 帳號）：

1. **於一般瀏覽器手動登入 X**：在獨立瀏覽器設定檔開啟 `https://x.com`，手動完成登入與任何圖形／信箱驗證（確認可正常瀏覽時間軸與搜尋頁）。
2. **匯出 `auth_token` 與 `ct0`**：
   - 方法 A（開發者工具）：開啟 DevTools → **Application → Cookies → `https://x.com`**，僅複製 `auth_token` 與 `ct0` 兩個值（或存成權限 `0600` 的暫存檔，格式可為 `auth_token=...; ct0=...`、JSON 物件 `{"auth_token":"...","ct0":"..."}`、瀏覽器 Cookie 擴充匯出的 JSON 陣列或 Netscape `cookies.txt`；若同時含 `x.com` 與 `twitter.com`，系統自動優先採用 `x.com`）。
   - 方法 B（Cookie 擴充匯出）：以可信任的本機瀏覽器擴充匯出 `x.com` 的 JSON 或 Netscape `cookies.txt` 暫存檔並設為 `chmod 600`。
3. **執行安全匯入（自動停機寫入、檢查狀態並重啟 `x-watch`）**：
   - **互動式遮蔽輸入**（推薦，終端不會回顯 Cookie）：
     ```sh
     ./scripts/x-pool.sh add-cookie --account archive04
     ```
   - **從本機暫存檔匯入**（透過 `stdin` 導流，Cookie 不會進入 `ps` 或容器參數；匯入後請立即刪除暫存檔）：
     ```sh
     chmod 600 /tmp/x-new-cookie.json
     ./scripts/x-pool.sh add-cookie --account archive04 --cookie-file /tmp/x-new-cookie.json
     rm -f /tmp/x-new-cookie.json
     ```
   - 若不想由腳本自動重啟容器，可改用底層指令：
     ```sh
     ./igctl stop x-watch
     ./igctl run --rm --no-deps x-watch python3 /app/x_worker/x_history_worker.py add-cookie \
       --accounts-db /app/x-accounts/accounts.db --account archive04
     ./igctl run --rm -T --no-deps x-watch python3 /app/x_worker/x_history_worker.py status \
       --accounts-db /app/x-accounts/accounts.db --detail
     ./igctl up -d --no-build tiktok-vpn x-watch
     ```
4. **確認自動恢復**：確認輸出 `active >= 1`、`available >= 1` 後，`x-watch` 將於 30 秒內自動偵測恢復、清除 Telegram 帳號池告警，並自動續跑先前延後的歷史回補、缺口補抓與追蹤關係掃描。

### 4.3 帳號池保護、告警與降級規則

- **`--account` 命名與代理綁定**：`archive04` 為本機帳號池識別名稱，切勿將真實 Cookie 放入命令列參數或 Git。`add-cookie`／`import-cookie` 亦支援 `--proxy <http|https|socks5|socks5h URL|none>` 與 `--user-agent "<UA>"`，可為每個帳號綁定獨立的靜態住宅／ISP 代理與固定指紋（請勿使用免費公開代理；輸出 JSON 僅顯示 `hasProxy` 不外洩帳密）。
- **同步與恢復**：若 worker 環境已設定 `X_COOKIE_FILE`，且沒有歷史或關係作業在執行，排程會以 `sync-status` 先同步再讀取帳號數，空池也可恢復。一般 `status` 仍為唯讀。停用帳號的損壞鎖只在 `--detail` 顯示 `invalidLocks=true`，啟用帳號的損壞鎖仍會令檢查失敗。
- **讀取失敗**：`pool.status=error` 時帳號數為 `null`，暫停派發新作業。疑似停權退避期間，只有確認空池後重新有帳號可用才會提前續跑。一般鎖到期、讀取失敗後恢復，以及每日頁數預算耗盡均不觸發提早續跑。
- **中斷匯入**：若腳本已要求停止原本運行的服務，收到 HUP、INT 或 TERM 時會嘗試恢復服務。若主機斷電或程序被強制終止，請用 `./igctl ps x-watch` 檢查。
- **保留端點冷卻鎖**：重匯 Cookie（`add-cookie`／`import-cookie` 或 `X_COOKIE_FILE` 同步）與子程序重啟皆明確保留 `accounts.db` 既有的各端點 rate-limit `locks`，不解鎖冷卻中端點以避免立即再觸發 429；`X_COOKIE_FILE` 透過內容＋`mtime_ns` 雜湊標記防止子程序重啟誤將已失效 Cookie 重新啟用。
- **過濾內嵌貼文避免污染分頁**：`x_archive.py` 透過 `PrimaryTweetAPI` 解析 `twscrape` 原始回應，僅將 `TimelineTweet` 主貼文 ID 納入搜尋結果與 `limit` 計數（若回應缺主貼文結構則 fail-closed 報錯），避免內嵌的 quote／parent 貼文誤算為該頁結果或觸發假分頁上限。
- **告警、去重與冷卻**：帳號池計數每 30 秒唯讀更新（啟動時立即重讀）。當 `active=0` 或 `active < X_POOL_MIN_ACTIVE` 連續 3 次檢查（約 60 秒）時透過既定 Telegram 告警路由（`noticeKey: 'pool'`）通知 Bot 擁有者，同等級狀態去重不洗版、震盪重發受 `X_POOL_ALERT_COOLDOWN_SECONDS`（預設 3600 秒）節流、冷卻期間暫緩降級通知，等級升級（如 `low → empty`）立即就地更新；恢復至 `active >= X_POOL_MIN_ACTIVE` 時發出恢復通知（自動清理原告警訊息）。
- **`active=0` 顯式優雅降級與自動續跑**：當 `active=0` 時，日常 FxTwitter／vxTwitter 監控與手動連結不受影響且容器維持健康；歷史回補（含缺口補抓）與追蹤關係掃描皆在排程層直接延後並標示 `X_NO_ACCOUNT_AVAILABLE`（不重複啟動 Python 子程序空轉、不消耗重試次數、不寫入或誤標不完整快照、且 `x_relationships.py` 仍會安全重播先前已完成但未提交的 pending 觀測），Archive Viewer 與 `x/health.json` 同步顯示 `pool.degraded=true` 與 `relationships.status=deferred`。一旦補入有效帳號使 `active >= 1` 且 `available >= 1`，延後中的歷史回補與追蹤關係掃描將於下一次檢查自動續跑。

---

## 五、歷史回補、追蹤關係與故障恢復

### 歷史回補行為與防封熔斷
- 全系統同時只執行一個使用 `accounts.db` 的 Python 作業：**歷史回補與追蹤關係掃描嚴格互斥**（歷史回補優先，絕不並發搶帳號池）。相同目標且已涵蓋日期範圍的進行中任務會共用，其餘排隊。日期範圍於入列時固定（UTC），中斷重啟不會悄悄延長。
- 使用者申請的回補會在**同一則通知**更新開始、進度（至少間隔 1 分鐘）與最終結果；進度頁顯示四輪搜尋完成數、日期視窗百分比與後續封存待處理**貼文篇數**（搜尋 100% 不等於媒體下載完畢）。限流或資料不足時 ETA 顯示「暫時無法估算」。
- 網路／HTTP 暫時錯誤、搜尋逾時或子程序失敗最多重試 6 次，其餘錯誤 3 次（退避上限 1 小時）；自動缺口回補不發開始／成功通知，僅於最終失敗、部分完成或缺少建立日期時提醒。
- **防封熔斷與禁止錯誤拆窗**：只有資料品質警示（如接近視窗上限或高重複率）才二元拆窗；若遇到 `AbortReqError`／`XClIdParseError`（如 X 停權帳號於 `SearchTimeline` 回傳空 HTTP 404 導致交易 ID 失敗，歸類為 `X_ACCOUNT_SUSPECTED_BANNED`）或連續失敗達 `X_HISTORY_MAX_CONSECUTIVE_FAILURES`（`X_SEARCH_CIRCUIT_OPEN`），立刻熔斷停止並通知管理員，絕不再拆窗或自動循環空撞。
- 「搜尋完成」不保證 X 歷史完全無缺：搜尋不可見、已刪除、受保護帳號或 API 缺頁等可能導致部分區段無法補齊，系統會標示「部分完成」。
- `x/health.json` 回報去重貼文、純轉發與自有媒體貼文數，並保存從既有查詢取得的官方計數。歷史作業也在 SQLite `meta` 與摘要 JSON 保存計數。官方 Posts 包含原創、回覆、引用與轉發，Telegram 用它作為覆蓋率參考。

### 分級追蹤關係封存
- 啟用 `X_RELATIONSHIPS_ENABLED=1`（預設）時，`x_worker/x_relationships.py` 會透過 `twscrape` 帳號池為已訂閱帳號掃描追蹤關係，並經 [`shared/relationship_archive.py`](../../shared/relationship_archive.py) 寫入 `downloads/relationships/x.sqlite3`。排程到期時間持久化於 `worker.json`，容器重啟不會重複觸發。
- **分級週期與每日預算**：預設每日自動掃描 `following`（`X_FOLLOWING_INTERVAL_SECONDS=86400`）、每 7 天自動掃描 `followers`（`X_FOLLOWERS_INTERVAL_SECONDS=604800`，設 `0` 可改為僅手動觸發）；每頁之間隨機停頓 `3–7` 秒，且受 `X_RELATIONSHIP_DAILY_PAGE_BUDGET=300` 保護，超額即保存 checkpoint 於隔日 UTC 續傳（exit code `6`）。若遇疑似停權熔斷（exit code `7`）會退避 6 小時並透過 Telegram 告警。
- 若需針對特定目標手動執行一次 `followers` 快照（不受週期或 `X_FOLLOWERS_INTERVAL_SECONDS=0` 限制）：
  ```sh
  ./igctl exec -T x-watch python3 /app/x_worker/x_relationships.py \
    alice /downloads /app/x-accounts/accounts.db /app/state/x --kinds followers
  ```
- 終止訊號後遇到空尾頁即可結束。GraphQL 錯誤跨續跑保留，限流或暫時逾時時保留可用游標，由帳號池排程恢復。最終觀測經 SQLite 交易提交後才清除 checkpoint。`X_RELATIONSHIP_PAGE_SIZE` 可設 1–100，預設 20。調高前可用一輪實測比較各頁筆數與帳號池冷卻狀況。

### 錯誤重試與常見故障排除

| 狀況 | 系統行為與處理方式 |
| --- | --- |
| FxTwitter HTTP 404／408／429／5xx 或網路錯誤 | 時間軸 `count=100` 遇 404／5xx 先降回 `count=20`；前 2 次連續可恢復失敗靜默處理，連續 3 次輪詢失敗才告警一次，並切換至 `api.vxtwitter.com` 個人頁輕量降級備援（以 15 分鐘時間桶避開 24 小時邊緣快取，維持頭像、官方計數與新貼文計數偵測、保持容器健康且不重複告警）；無論累計失敗次數或備援成敗，時間軸失敗後一律固定以 `X_CHECK_INTERVAL_SECONDS`（預設 5 分鐘）重試、不再指數退避（啟動與輪詢亦會自動將既有狀態檔中過長的失敗重試時間收斂至 5 分鐘內）；頭像／橫幅個人頁補查失敗同樣固定每 5 分鐘重試（成功後維持 1 小時週期）；單篇手動連結下載遇 404／5xx 同步回退至 `api.vxtwitter.com/{user}/status/{id}`；橫幅（`header_photo`）與完整時間軸內容待 FxTwitter 恢復或未來選配付費 API 時補齊 |
| 媒體下載失敗 | 連續 3 次失敗才發單一彙整告警，恢復清除；磁碟滿、權限或非法路徑則立即告警 |
| `twscrape` 帳號池全滅（`active=0`）或自動登入 error 366 | 日常 FxTwitter／vxTwitter 監控不受影響；歷史回補與追蹤關係掃描自動延後並透過 Telegram 告警。切勿使用 `twscrape` 自動登入，請依第四節執行 `./scripts/x-pool.sh status --detail` 檢查並透過手動瀏覽器登入＋`./scripts/x-pool.sh add-cookie` 補入新帳號，恢復後所有延後任務自動續跑 |
| 歷史回補一直顯示等待 | 確認 `x-watch` 運行中、`X_HISTORY_ENABLED=1`，並執行 `./scripts/x-pool.sh status --detail` 檢查帳號池有效數與鎖定狀態 |
| NAS 啟動報 `NanoCPUs can not be set` | 於 NAS `.env` 設定 `X_CPU_LIMIT=0` 後重建容器（見 [NAS 執行環境](nas.md#cpu-cfs-相容設定)） |
| 資源不足導致 OOM | 預設 `768m` / `0.5 CPU` 以 J4125／6 GB NAS 為起點；大量回補若超限請調高上限或設 `X_HISTORY_ENABLED=0` 暫停，**勿刪狀態檔** |

---

## 六、檔案結構與備份

```text
downloads/
  x/
    alice/
      posts/<貼文ID>.json          # 日常／回補共用原始資料、ALT 與本機 manifest
      posts/<貼文ID>.txt
      media/<來源ID>_<序號>.jpg    # 圖片序號自 1 起算，影片／GIF 自 1001 起算
      avatar/<序號>_<JST時間>_<版本ID>.jpg  # 高畫質頭像歷史版本（含 .png / .webp）
      avatar/history.json          # 頭像版本清單與變更／回退紀錄
      header/<序號>_<JST時間>_<版本ID>.jpg  # 高畫質橫幅（header_photo）歷史版本（含 .png / .webp）
      header/history.json          # 橫幅版本清單與變更／回退紀錄
      alice_archive.sqlite         # Python 歷史回補 metadata 與搜尋 checkpoint
      alice_posts.jsonl            # Python 歷史匯出
      alice_summary.json / alice_media_urls.txt / media_manifest.json / extract.md
    manual/alice/
      posts/<貼文ID>.json / .txt
      media/<來源ID>_<序號>.jpg
  relationships/
    x.sqlite3
```

- **狀態檔案**：`data/watch/x/worker.json`（含 `.required`）、`pending/`（逐筆按需載入記憶體之待下載 payload）、`jobs/`、`events/`，以及 `data/control/x-delivery.json`（含 `.required`）。請**整份備份整個 `data/watch/x/`**，切勿只備份 `worker.json` 或透過刪除狀態檔來重試通知。

---

## 七、本機驗證

```sh
npm test
npm run test:python
python3 -m unittest discover -s test/python -p test_x_history.py -v
./igctl config --quiet
```

離線測試使用固定模擬回應驗證權限、基準、佇列、ALT 與傳送收據，無法取代真實 FxTwitter／X API 與 `accounts.db` 登入有效性驗證。
