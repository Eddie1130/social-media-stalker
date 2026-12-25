# Telegram 控制面、多使用者選單與 Local Bot API 指南

[返回 README](../../README.md) · [文件索引](../README.md) · [內容通知格式總覽](../architecture/telegram-message-formats.md)

本專案三個平台共用同一個 Telegram Bot（`stalker-telegram`），透過本機 `telegram-bot-api`（Local Bot API，單檔上限 2,000 MB）提供私人聊天選單、個人化訂閱與通知開關、手動連結下載，以及異常自動清理與看門狗備援告警。

---

## 一、運作架構與隔離邊界

`stalker-telegram` 主程序負責唯一收訊輪詢（`getUpdates`）、白名單權限檢查、選單互動回覆與 `data/control/settings.json` 唯一寫入；實際媒體上傳則交由 `DeliveryBroker` 以子程序隔離執行，並透過排程器確保**選單按鈕回覆永遠優先於背景媒體上傳**。`social-media-stalker-watchdog` 獨立監測全套 stalker 容器，當控制服務或輪詢心跳異常時會啟動獨立備援路徑直接告警。

```mermaid
flowchart LR
    User["核准的 Telegram 使用者<br/>私人聊天"] <-->|"指令／按鈕／媒體通知"| LocalAPI["telegram-bot-api :8081<br/>Local Bot API（單檔上限 2000 MB）"]
    LocalAPI <-->|"getUpdates 與互動回覆優先"| Main["stalker-telegram 主程序<br/>權限驗證＋選單路由＋唯一設定寫入"]
    Main <-->|"IPC 隔離邊界<br/>realpath 白名單驗證"| Worker["DeliveryBroker 配送子程序<br/>讀取待配送事件與封存檔上傳"]
    Worker -->|"串流／file:// 傳送"| LocalAPI
    Main <-->|"讀寫"| Ctrl["data/control/<br/>settings.json、delivery.json、收據"]
    Worker -->|"唯讀媒體與事件"| State["downloads/ + data/watch/"]
    Watchdog["social-media-stalker-watchdog<br/>監測全服務心跳與健康檔"] -.->|"控制服務失效時直連備援"| LocalAPI
```

---

## 二、私人選單與常用操作

僅限**核准使用者的私人聊天**操作；群組訊息、未知使用者、以及聊天對象與傳送者不符的按鈕回呼會一律被忽略。每位核准使用者都必須先向 Bot 傳送 `/start`，Bot 才能主動推送訊息。

| 操作 | 指令或選單位置 |
| --- | --- |
| 開啟主選單／檢視個人狀態 | `/start`、`/menu`、`/status` |
| 快速新增訂閱 | `/igadd alice`、`/xadd alice`、`/ttadd alice` |
| 手動下載連結 | 直接貼上支援連結，或 `/download <連結>`（IG／X 單則訊息合計最多 10 個連結） |
| 取消輸入提示 | 按「返回選單」按鈕，或傳送 `/menu` |
| 調整通知開關與每日摘要 | 主選單「通知」或各平台帳號選單 |
| 匯出既有封存（選用） | 帳號選單「📦 匯出全部封存」；擁有者可由主選單進入「管理員封存匯出」 |
| 開關 Archive Viewer（僅擁有者） | `/viewer`（選擇開啟或關閉，預設關閉；即時寫入 `settings.json` 並立即生效） |

- **主選單入口**：僅保留「Instagram」、「X／Twitter」、「TikTok」、「通知」與「狀態」五個主入口（啟用匯出時，擁有者額外顯示「管理員封存匯出」）。
- **原訊息更新**：切換頁面、調整開關、重新整理與帳號輸入皆直接編輯既有選單訊息；原訊息遭刪除或無法編輯時才建立新訊息。
- **每日摘要**：於「通知」內獨立開關，預設關閉；啟用後於**香港時間每日 20:00** 發送。

---

## 三、擁有者、白名單與多使用者訂閱規則

### 權限設定（`.env.telegram`）

| 變數 | 說明 |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | BotFather 產生的 Bot Token |
| `TELEGRAM_CHAT_ID` | 測試訊息與舊版單一目的地目標；若為正數私人使用者 ID 且未設擁有者時，自動作為擁有者 |
| `TELEGRAM_OWNER_USER_ID` | 擁有者的**數字使用者 ID**（若舊 `TELEGRAM_CHAT_ID` 為負數群組 ID 時必填） |
| `TELEGRAM_ALLOWED_USER_IDS` | 其他核准使用者的數字 ID（逗號分隔）；修改後須重建 `stalker-telegram` |
| `IG_TELEGRAM_CONTROL` | 位於 `.env`，Compose 預設 `1`。設為 `0` 會切回舊版單一目的地模式，此時 X 與 TikTok 控制停用，且選單設定不會回寫 `.env` |
| `TELEGRAM_DISPATCHER` | 位於 `.env`，Compose 預設 `lanes`（四條 TikTok lane 各自掃描）。設為 `unified` 啟用單次掃描＋`(size, mtimeMs)` 快取的統一事件分派器（Epic #24 T12） |
| `TELEGRAM_EVENT_WATCH` | 位於 `.env`，Compose 預設 `1`（使用 `fs.watch` 作為 IG／X／manual／TikTok 事件目錄喚醒訊號並搭配定期全量對帳，watch 失敗自動降級純輪詢；Epic #24 T13）。設為 `0` 可立即回滾為每秒純輪詢 |
| `TELEGRAM_RECONCILE_INTERVAL_MS` | 位於 `.env`，Compose 預設 `30000`（單位 ms，允許範圍 `1000`～`300000`），決定 `fs.watch` 正常運作時的定期全量對帳間隔 |

### 多使用者與通知開關行為

- **共用抓取、獨立收據**：多人訂閱同一個帳號時，平台 Worker 只擷取與封存一次；每位使用者的通知開關、訂閱 generation 與傳送收據完全獨立。
- **關閉通知不停止封存**：關閉個人媒體總開關或單一帳號通知，本機仍會持續封存。重新開啟通知時會保留各帳號細項設定，且**不補發關閉期間已經偵測或排隊的內容**（僅後續新偵測的內容才通知）。
- **首次匯入與退訂**：初次啟動會將環境變數中的初始帳號清單匯入擁有者設定，之後修改 `.env` 不會覆寫已儲存設定；新使用者從空清單開始。撤銷白名單者會停止接收通知且不再貢獻至主動監看清單，既有本機封存保留。
- **帳號異常與共用異常分級**：
  - 單一帳號異常僅通知有訂閱該帳號的使用者。
  - IG 名單與帳號詳情補查失敗記錄於監控日誌。配送程序會清除舊版留下的待送告警，仍處理已送出通知的恢復事件。
  - 共用登入失效、磁碟空間不足或服務異常會通知所有核准使用者，但**技術細節與修復指令僅顯示給擁有者**，其他使用者僅看到精簡的服務暫時不可用提示。
  - 已發出通知的異常恢復時，系統會依保存的訊息 ID **自動刪除原異常訊息**而不另發恢復洗版訊息（升級前未保存訊息 ID 或超過 Telegram 可刪除時限的舊訊息除外）。

---

## 四、傳送狀態、429 冷卻與不確定結果處理

Telegram 傳送採用持久化收據，單一使用者傳送失敗或封鎖 Bot 不會影響其他使用者。當網路逾時或容器在媒體上傳中途重啟時，因無法確認 Telegram 是否已收下該組媒體，系統會將該組標記為 `uncertain` 而**不盲目重送**，並請使用者確認聊天室（若確定沒收到，重新貼連結即可建立新請求）。

```mermaid
stateDiagram-v2
    [*] --> Pending: Worker 寫入待配送事件
    Pending --> Inflight: DeliveryBroker 準備檔案並呼叫 API
    Inflight --> Acked: 收到 Telegram 成功回應（寫入個人收據）
    Inflight --> Cooldown429: 收到 HTTP 429 Too Many Requests
    Cooldown429 --> Pending: 共用冷卻到期後自動重試
    Inflight --> Uncertain: 網路逾時或上傳中途容器重啟
    Uncertain --> [*]: 停止自動重送並提示使用者檢查聊天室
    Acked --> [*]
```

- **唯一 Poller 原則**：同一組 `TELEGRAM_BOT_TOKEN` 同時只能有一個 `stalker-telegram` 輪詢。若偵測到既有 Webhook，系統會直接回報設定錯誤，**不會**自動刪除 Webhook。
- **429 共用冷卻**：一般選單與媒體請求共用持久化冷卻時間；`social-media-stalker-watchdog` 備援路徑則保留獨立冷卻狀態。
- **相簿 400**：`stalker-telegram` 的 `TELEGRAM_ALBUM_REJECTED` 記錄白名單內的 Bot API 描述。若回應含有媒體項次，`item` 為該組 API 請求中的項次。無法辨識的描述記為 `unrecognized`，避免把網址、憑證或訊息內容寫入日誌。
- **Instagram 貼文相簿**：Local Bot API 優先讀取已完整封存的相簿分組，由配送程序驗證每件檔案，再交給 DeliveryBroker 的路徑白名單檢查。全組可用時可避開 Telegram 代抓 CDN；任一檔案尚未就緒時整組沿用 CDN 網址。

---

## 五、Local Bot API 與從雲端 API 首次遷移

`igctl` 預設將所有平台與看門狗指向內部網路的 `TELEGRAM_BOT_API_URL=http://telegram-bot-api:8081`（不對外開埠，並唯讀掛載 `/downloads`），藉此解除雲端 Bot API 的 50 MB 上傳限制，提升至 **2,000 MB**。其中 TikTok 可直接透過共用磁碟的 `file://` 路徑傳送大檔，避免將整部錄影檔讀入 Node 記憶體。

> **重要**：若你的 Bot 原本正在使用官方雲端 Bot API，切換至 Local Bot API 前必須先停止所有使用同一個 Token 的舊服務並執行一次雲端 `logOut`。依 Telegram 規範，登出後短時間內無法立即切回雲端 API。

```sh
# 1. 檢查 Compose 設定並建置相關服務
./igctl config --quiet
./igctl build ig-watch social-media-stalker-watchdog stalker-telegram tiktok-watch tiktok-browser-resolver

# 2. 停止會使用同一 Bot 的既有服務（若有錄影進行中請先等錄影完成）
./igctl stop ig-watch social-media-stalker-watchdog stalker-telegram

# 3. 執行官方雲端 API logOut（需 Node.js 22+）
node scripts/migrate-telegram-local.mjs

# 4. 僅在確認 logOut 成功後，啟動 Local Bot API 與各服務
./igctl up -d telegram-bot-api stalker-telegram ig-watch social-media-stalker-watchdog x-watch
./igctl ps
```

- `logOut` 只切換 Bot API 登入端點，不會刪除既有訊息。
- 搬遷主機時請務必一併保留 `telegram-local-data` named volume，避免新的 `update_id` 小於 `data/control/settings.json` 記錄的 `offset` 導致 Bot 略過訊息（排障步驟見 [NAS 執行環境：搬遷後 Telegram 無回應](nas.md#搬遷後-telegram-無回應)）。

---

## 六、關鍵狀態檔案與備份注意

| 路徑 | 內容與注意事項 |
| --- | --- |
| `data/control/settings.json` 與 `.required` | 個人訂閱、通知開關、Telegram `offset`、手動下載申請與匯出收據 |
| `data/control/delivery.json`、`manual-delivery.json`、`x-delivery.json`、`tiktok/x-delivery.json` | 各平台與手動下載的個人傳送收據（附 `.required` 保護標記） |
| `data/control/health.json` | 控制器心跳與 `pollOk` 狀態 |
| `data/watch/telegram-events/` | 跨容器待配送事件（可能含簽章媒體 URL 與使用者 ID） |
| Docker Volume `telegram-local-data` | Local Bot API 內部工作資料與 `update_id` 序列 |

**切勿刪除 `.required` 標記或任何收據檔案來嘗試重送訊息**；所有狀態與備份皆屬私人資料，不可提交至 Git 或貼於公開排障紀錄。
