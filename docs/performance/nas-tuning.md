# NAS 效能架構、I/O 調校與量測指南

[返回 README](../../README.md) · [文件索引](../README.md) · [NAS 執行環境](../operations/nas.md)

本文件說明 `social-media-stalker` 在低資源 NAS（如 J4125／6 GB RAM、傳統硬碟 RAID）上的效能隔離架構、I/O 背壓狀態機、Chromium tmpfs 快取掛載、VPN healthcheck 調校，以及標準化的磁碟與 24 小時健康量測方法。

---

## 1. 效能與負載隔離設計

- **非同步持久化寫入（`src/shared/atomic-state-store.mjs`）**：單檔序列交易、寫入成功才發布；驗證錯誤不鎖死 store，實際持久化 I/O 錯誤才進入 failed。
- **減少空閒磁碟寫入**：
  - X 帳號池每 30 秒檢查時，僅更新 `checkedAt`／`poolNextAt` 不重寫完整 `worker.json`。
  - Telegram 個人配送跳過內容未變的收據快照；正式送達、inflight、uncertain 與新任務維持即時耐久落盤。
  - IG／X 主健康檔在業務狀態未變時分別以 30 秒／15 秒作為空閒心跳寫入上限（supervisor 15 秒）；錯誤、停止與狀態切換立即寫入。
- **Telegram 互動優先與 IPC 隔離**：主程序（唯一 Poller 與 API 限流）與媒體配送子程序分離，確保按鈕確認與選單回覆不被背景大檔上傳阻塞。
- **TikTok Catalog 單一寫入者**：單一 SQLite owner 搭配可恢復的獨立 browser 子程序，IPC 等待期間以 cooperative pump 處理最多 3 個媒體下載工作，避免第二個 DB writer。
- **有界效能指標（`src/shared/performance-metrics.mjs`）**：JS 與 Python 皆維持有界 metrics（樣本數 N、histogram 分位數與安全維度），絕不保存訊息內容、URL 或憑證。

---

## 2. 共用 I/O 背壓控制（`ARCHIVE_PRESSURE_ENABLED`）

當 `.env` 啟用 `ARCHIVE_PRESSURE_ENABLED=1`（預設開啟）時，`stalker-telegram` 會啟動 `createPressurePublisher`（`src/shared/archive-pressure.mjs`），每 **5 秒**取樣本機與跨容器新觀測到的 `settings_commit`（fsync 延遲）、`event_loop` 延遲及最舊互動請求等待時間，並將決策原子寫入 `data/watch/io-pressure.json`（權限 `0600`），供 IG、X 與 TikTok Worker 讀取。

```mermaid
stateDiagram-v2
    [*] --> Level3
    Level3: Level 3（正常全速）<br/>downloadConcurrency = 3<br/>allowHistoricalDiscovery = true
    Level2: Level 2（緩步恢復中）<br/>downloadConcurrency = 2<br/>allowHistoricalDiscovery = false
    Level1: Level 1（高壓降載保護）<br/>downloadConcurrency = 1<br/>allowHistoricalDiscovery = false

    Level3 --> Level1: 連續 3 次高壓<br/>checkpoint > 500ms 或 loop > 200ms 或互動等待 > 1000ms
    Level2 --> Level1: 連續 3 次高壓
    Level1 --> Level2: 連續 6 次低壓<br/>checkpoint < 250ms 且 loop < 100ms 且互動等待 < 500ms
    Level2 --> Level3: 連續 6 次低壓
```

- **Fail-closed 安全機制**：若 `io-pressure.json` 缺失、格式損毀或超過 **30 秒**未更新，讀取端保守回落為 `downloadConcurrency = 1`、`allowHistoricalDiscovery = false`。
- **即時監控優先**：即使歷史探索被背壓暫緩，IG Catalog 仍保留每 60 秒進度機會，且 **Story、TikTok LIVE 與 Telegram 互動操作永遠不因背壓暫停**。
- 欲完全關閉動態背壓並固定維持 3 並行，於 `.env` 設 `ARCHIVE_PRESSURE_ENABLED=0` 並重建受影響服務。

---

## 3. Chromium 快取 tmpfs 與 VPN Healthcheck 調校

### 3.1 Chromium 快取與 `/tmp` 掛載分層

僅靠 Chromium `--disk-cache-size` 參數無法保證實體磁碟硬上限，因此 `docker/compose.watch.yml`（`ig-watch`）與 `docker/compose.tiktok.yml`（`tiktok-catalog`）將拋棄式快取目錄以 tmpfs 掛載遮蔽，避免大量隨機小檔寫入 NAS 硬碟：

```mermaid
flowchart LR
    subgraph Persistent["持久化儲存（Host Bind Mount / Docker Named Volume）"]
        Auth["Cookies、Local Storage、Session Storage、History、登入 Token"]
    end

    subgraph TmpfsLayer["記憶體 tmpfs 掛載（覆蓋於 Profile 子路徑，重啟自動清空）"]
        IGCache["ig-watch：<br/>/tmp (128 MiB)<br/>Default/Cache (64 MiB)<br/>Default/Code Cache (32 MiB)<br/>GPU / Dawn / Shader Caches (各 8 MiB)"]
        TTCache["tiktok-catalog：<br/>/tmp (256 MiB)<br/>Default/Cache (32 MiB)<br/>Default/Code Cache (32 MiB)<br/>GPU / Dawn / Shader Caches (各 8 MiB)"]
    end

    Persistent ---|"登入狀態完整保留"| Browser["Chromium 執行期 Profile"]
    TmpfsLayer ---|"快取寫入全留 RAM，不寫硬碟"| Browser
```

- **原檔安全**：原磁碟上的舊快取僅被 tmpfs 掛載點遮蔽，不會自動刪除；登入憑證完全保留於持久化儲存。
- **記憶體提醒**：tmpfs 按實際用量消耗 RAM，在主機記憶體吃緊時仍可能觸發 swap，務必連同 `swapOutPages` 一起觀察。
- **套用與回復**：tmpfs 掛載調整無須重建映像；更新 `tiktok-catalog` 時不可使用 `--no-deps`，須使用 `./igctl up -d --no-build tiktok-vpn tiktok-catalog`（詳見 [TikTok Catalog 指南](../operations/tiktok-catalog.md)）。

### 3.2 VPN Healthcheck 間隔與 Docker Metadata 寫入

- NAS Docker 24.0.2 在每次 healthcheck 結束都會對容器設定檔執行 checkpoint（`.tmp-config.v2.json`／`.tmp-hostconfig.json` fsync）。
- `tiktok-vpn` 將 Docker healthcheck `interval` 調整為 **30 秒**（保留原本探針、5s Timeout、10s StartPeriod、3 Retries），不影響 Gluetun 內部連線守護與防火牆，實測可將該容器設定檔更新頻率降低約 75%。
- **重建提醒**：重建 `tiktok-vpn` 會改變共用 network namespace 的 hostname，可能讓持久 Profile 殘留指向舊 hostname 的 `Singleton*` symlink；若觸發 `TIKTOK_BROWSER_START_FAILED`，依 [NAS 執行環境](../operations/nas.md#tiktok-catalog-搬遷或重建-vpn-後瀏覽器無法啟動) 清理。

---

## 4. NAS I/O 與 24 小時服務健康量測

### 4.1 磁碟與程序 I/O 量測（`scripts/measure-nas-io.py`）

於 NAS 專案目錄執行（需 root 權限讀取 `/proc` 計數與 Docker 日誌 metadata；不讀日誌內容、環境變數或 Cookies）：

```sh
sudo python3 scripts/measure-nas-io.py --interval 10 --samples 60
```

| 輸出欄位 | 判讀注意事項 |
| --- | --- |
| `disks` | 各實體／區塊層計數；**不可**把 `sata`、`partition`、`md`、`dm` 各層或 RAID 成員相加。 |
| `processCountersNotAdditive` | 定位線索（含已回收子程序）；不可加總，也不直接等同特定磁碟寫入，短命程序可能漏記。 |
| `changedLogFiles` | 偵測日誌檔 inode、大小或 mtime 變動；`growthBytes=0` 仍可能有就地覆寫，不等於實體寫入量。 |
| `changedMetadataFiles` | Docker `config.v2.json`／`hostconfig.json` 變動，用來辨識健康檢查等管理層寫入。 |
| `swapInPages`／`swapOutPages` | 取樣期間的實際換頁量（累積 swap 用量本身不代表當下正在換頁）；若持續出現高 `swapOutPages`，代表 RAM 吃緊，應檢查 `TIKTOK_CATALOG_MEMORY_LIMIT` 或 tmpfs 佔用。 |

> 量測時請避開映像建置、部署與大型 ZIP 匯出；前後比較須涵蓋完整輪詢週期並對照下載量與服務健康，不以短時間樣本推斷固定節省比例。

### 4.2 24 小時唯讀服務健康觀測（`scripts/collect-nas-performance.py`）

主機一般帳號讀取 root 擁有的健康檔可能出現 `readError`，建議透過既有映像以無網路、唯讀掛載執行（不會啟動第二份 Bot 或 Worker）：

```sh
umask 077
timeout 86400 docker run --rm --init --network none --log-driver none \
  -v "$PWD/scripts/collect-nas-performance.py:/observer.py:ro" \
  -v "$PWD/data/watch:/state:ro" -v "$PWD/data/control:/control:ro" \
  --entrypoint python social-media-stalker-tiktok-catalog:latest \
  /observer.py --root / --interval 60 > data/backups/observe-24h.jsonl
```

啟動後確認輸出中 `readError=false` 且時間戳持續前進，輸出僅含聚合健康與去識別化摘要（含 `storageBlocked` 與各平台指標）。
