# 封存匯出與 Cloudflare Tunnel 部署指南

[返回 README](../../README.md) · [文件索引](../README.md) · [Telegram 控制與操作](telegram.md)

封存匯出服務（`archive-export`＋`archive-tunnel`）為選用元件，預設透過 Docker Compose profile 關閉。啟用後，白名單使用者可在 Telegram 帳號選單點擊「📦 匯出全部封存」，查看檔案數、估算容量與已知缺失後確認打包，取得有效期 **24 小時**的 HTTPS 下載連結。

---

## 一、安全隔離架構與 24 小時生命週期

`archive-export` 對所有原始封存、watch 狀態與 controller 設定皆採**唯讀掛載**，僅對 `/exports` 擁有寫入權限，且不持有 Bot Token 或平台 Cookies；容器不映射任何主機埠，僅由同 Docker 網路內的 `cloudflared`（`read_only: true`、`cap_drop: [ALL]`）轉發 `/files/<43字元隨機token>`。

```mermaid
flowchart LR
    User["Telegram 使用者"] -->|"1. 帳號選單申請匯出"| Bot["stalker-telegram<br/>（寫入 settings.json、唯讀 /exports）"]
    Bot <-->|"請求與 reports.json 交付"| Exporter["archive-export :8090<br/>（無主機開埠、無 Bot Token）"]
    Sources["downloads/、data/watch/、data/control/<br/>（全部唯讀掛載）"] -->|"唯讀掃描與打包"| Exporter
    Exporter <-->|"寫入 ZIP64 與 state.json"| ExpDir["data/exports/"]
    Exporter <-->|"內部 HTTP :8090"| Tunnel["archive-tunnel<br/>cloudflared（read_only + cap_drop ALL）"]
    Tunnel <-->|"HTTPS /files/{token}<br/>（Bypass Cache）"| User
```

### 申請、打包與過期清理時序

```mermaid
sequenceDiagram
    participant U as Telegram 使用者
    participant B as stalker-telegram
    participant E as archive-export
    participant T as archive-tunnel

    U->>B: 點擊「📦 匯出全部封存」
    B->>E: 預覽檔案數、估算容量與缺失清單
    U->>B: 按「確認匯出」
    B->>E: 寫入排隊申請（每人最多 1 筆未完成；全系統循序打包）
    alt 已有同帳號未到期有效 ZIP（X 須為含 ALT 新版）
        E->>E: 直接重用既有 ZIP，簽發申請者獨立 24h Token（不延長原期限）
    else 需建立新快照
        E->>E: 檢查可用空間 >= 來源總大小 + 開銷 + 1 GiB
        E->>E: 以 ZIP64 + ZIP_STORED 建立快照、export-manifest.json 與 X-ALT.txt
    end
    E-->>B: 寫入 reports.json，獨立於輪詢立即配送連結
    B-->>U: 回傳 HTTPS 下載連結（有效 24 小時）
    U->>T: GET / HEAD / Byte-Range 續傳下載
    T->>E: 驗證 Token 與期限（不超過 8 併發連線）
    Note over E: 24 小時到期後拒絕新下載；活動連線歸零後自動清除暫存 ZIP（不刪原始封存）
```

---

## 二、匯出權限與內容規則

- **權限邊界**：
  - 一般白名單使用者僅能匯出目前訂閱的帳號（包含訂閱前的既有封存）；管理員可由主選單進入「管理員封存匯出」直接列出既有封存帳號（不進背景佇列或先發等待訊息）。
  - 通知開關不影響匯出權限。取消訂閱、重新訂閱的新 generation、移除白名單或取消匯出，均會立即撤銷該申請者舊連結，不影響其他申請者。
- **ZIP 格式與內容**：
  - 使用 **ZIP64＋`ZIP_STORED`**（支援超過 4 GiB、原樣保存不重複壓縮不轉碼）。
  - 包含自動監控保存的媒體、caption／貼文文字與安全篩選後的 `export-manifest.json`。TikTok 納入已完成的 LIVE MP4，排除錄製／轉檔中檔案與重複分段（完整原檔仍在時）。
  - **X 圖片／GIF ALT**：自動產生 `X-ALT.txt` 並在 `export-manifest.json` 的每筆貼文以 `mediaAlt` 記錄 `{file, altText}`（含引用與轉發）；不為無 ALT 圖片自動補字，舊版未含 ALT 的 X ZIP 不供新申請重用。
  - **嚴格排除**：手動下載快取、`.part`、登入憑證、Cookies、SQLite、內部狀態與含 CDN 網址的原始 metadata。
- **快照與缺失處理**：
  - 開始打包時固定檔案清單，監控照常運作（非檔案系統原子快照）；打包期間若發生異動或無法讀取，將可讀檔案照常匯出並標示「封存不完整」與附上 `缺失清單.txt`。
  - 檔案以 directory descriptors 及 `O_NOFOLLOW` 開啟，拒絕路徑穿越、symlink 與跨帳號路徑。

---

## 三、Docker 與 Cloudflare Tunnel 部署（Mac 與 NAS 通用）

`igctl` 已納入 `docker/compose.export.yml`，Mac（Docker Desktop）與 Linux NAS 共用同一套設定。

### 1. 設定 `.env`

| 變數 | 預設值 | 說明 |
| --- | --- | --- |
| `ARCHIVE_EXPORT_ENABLED` | `0` | 完成 HTTPS Tunnel 部署後改為 `1` 以於 Telegram 顯示匯出按鈕 |
| `ARCHIVE_EXPORT_BASE_URL` | `https://download.example.com` | 對外公開的 HTTPS 下載網址前綴（勿帶尾端斜線） |
| `IG_EXPORT_DIR` | `./data/exports` | 暫存 ZIP、token 狀態與健康檔目錄（須有足夠空間） |
| `CLOUDFLARE_TUNNEL_TOKEN_FILE` | `./data/cloudflare/tunnel-token` | 單行 Cloudflare Tunnel Token 檔案路徑（權限 `0600`） |

```dotenv
ARCHIVE_EXPORT_ENABLED=1
ARCHIVE_EXPORT_BASE_URL=https://download.example.com
IG_EXPORT_DIR=./data/exports
CLOUDFLARE_TUNNEL_TOKEN_FILE=./data/cloudflare/tunnel-token
```

### 2. 建立並啟動 `archive-export`

```sh
./igctl --profile archive-export build archive-export
./igctl --profile archive-export up -d --no-deps archive-export
```

### 3. 設定 Cloudflare Tunnel

採官方 remotely-managed Tunnel（參考 [Cloudflare Tunnel 文件](https://developers.cloudflare.com/tunnel/get-started/)）：

1. 於 Cloudflare Dashboard 的 **Networking → Tunnels** 建立專用 Tunnel（例如 `social-media-stalker`）。
2. 將 Tunnel Token 以單行文字寫入 `data/cloudflare/tunnel-token`（目錄 `0700`、檔案 `0600`），**切勿貼入聊天室、命令參數、Git 或文件**。
3. 新增公開 hostname（例如 `download.example.com`），Origin Service 設為 **`http://archive-export:8090`**，其餘路由維持 404。
4. 為該 hostname 的 `/files/*` 設定 **Bypass cache**（不可套用 Cache Everything 或覆寫 `no-store`），亦不可記錄完整 token URL 或將 `/downloads`／`/exports` 公開為靜態目錄。
5. 啟動 Tunnel 並重建 `stalker-telegram` 以掛載匯出狀態與啟用選單：

```sh
./igctl --profile archive-export --profile archive-tunnel up -d --no-deps archive-tunnel stalker-telegram
./igctl --profile archive-export --profile archive-tunnel ps archive-export archive-tunnel stalker-telegram
```

- Tunnel 容器固定使用 `--loglevel fatal`，避免將帶 token 的 URL 寫入容器日誌；切勿於正式下載期間開啟 debug。
- Docker 內部另有 `http://archive-tunnel:2000/ready` 健康端點，未對外暴露。

### 4. Mac 與 NAS 切換原則

同一下載 hostname 不可同時連接兩套不同儲存的匯出服務，否則下載請求可能落到沒有該 ZIP 的主機。移轉前先停止舊端，私下複製封存、`data/watch/`、`data/control/`、`data/exports/` 後再啟動新端。

---

## 四、驗證、故障排除與停用

### 離線驗證

```sh
npm test
npm run test:export
./igctl --profile archive-export --profile archive-tunnel config --quiet
```

正式上線後請在 Telegram 實測申請一個實際帳號：確認 ZIP 可解壓且不含憑證、HTTP HEAD 大小正確、Range 續傳正常，並實測超過 4 GiB 封存之長連線穩定性。

### 常見故障排除

| 現象 | 檢查與處理 |
| --- | --- |
| Telegram 帳號選單未出現「📦 匯出全部封存」 | 確認 `.env` 已設 `ARCHIVE_EXPORT_ENABLED=1`、`archive-export` 健康（`data/exports/health.json` 120 秒內更新），並已重建 `stalker-telegram` |
| 打包被拒或中途停止 | 檢查 `IG_EXPORT_DIR` 剩餘空間是否大於「來源總大小＋開銷＋1 GiB 保留空間」 |
| 下載連結回傳 404 或失效 | 確認連結未超過 24 小時、申請者未退訂／取消匯出，且 Cloudflare Tunnel 僅指向擁有該 ZIP 的單一主機 |
| 外部無法連線或 502 | 檢查 Cloudflare Dashboard connector health、`archive-export` 容器健康狀態，以及 Tunnel Origin 是否設為 `http://archive-export:8090` |
| 服務拒絕啟動（missing state） | `data/exports/` 存在 `.required` 卻找不到 `state.json`；從備份還原，**勿直接刪除 `.required`** |

### 安全停用

先於 `.env` 設 `ARCHIVE_EXPORT_ENABLED=0` 並重建 `stalker-telegram`，再停止 `archive-tunnel` 與 `archive-export`。清理暫存狀態前須先停止匯出服務並確認無使用中的下載連結；切勿刪除原始 `downloads/` 封存。
