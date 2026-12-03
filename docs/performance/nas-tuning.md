# NAS Performance, I/O Tuning & Measurement / NAS 效能架構、I/O 調校與量測指南

[返回文件索引](../README.md)

本文件整併原效能基準、I/O 調校與媒體下載最佳化紀錄，保留現行有效的架構原則、tmpfs 快取設定、VPN 健康檢查參數與量測方法。

---

## 1. 現行效能與負載隔離設計

- **非同步持久化與狀態寫入（`AsyncStateStore`）**：單檔序列交易、寫入成功才發布；驗證錯誤不鎖死 store，實際持久化錯誤才進入 failed。
- **封存進度與背壓控制**：
  - 正常維持 **3 個並行下載 worker**；持續 I/O 或 event-loop 延遲壓力下降至 1 個，恢復具備遲滯；背壓發布者僅消費新 checkpoint 觀測，避免閒置或啟動慢速值長期卡死於低並行。
  - IG catalog 下載工作不逐件等待 1000 ms 合併計時器，於批次完成前 flush；有待辦帳號約 5 秒續抓並跳過重跑 discovery。
  - 歷史探索被背壓抑制時仍保留每 60 秒進度機會，不暫停 Story、LIVE 或互動操作。
- **減少空閒磁碟寫入**：
  - X 帳號池每 30 秒檢查時，若僅更新 `checkedAt`／`poolNextAt` 不重複寫入完整 `worker.json`；帳號可用性、錯誤與重試決策仍耐久落盤。
  - Telegram 個人派送跳過內容相同的收據快照；正式送達、inflight、uncertain 與新任務變更維持同步落盤。
  - IG／X 主健康檔在業務狀態未變時分別以 30 秒／15 秒作為空閒心跳寫入上限（supervisor 15 秒）；錯誤、停止與狀態切換立即發布。
- **Telegram 派送隔離與互動優先**：唯一 poller／API limiter 與單一 delivery 子程序分離，通過授權與 webhook 檢查才派送；子程序保留非敏感 Local Bot API endpoint 以維持 2 GiB 上限，媒體採串流傳送。按鈕確認與選單回覆優先於背景媒體上傳。
- **TikTok Catalog 單一寫入者**：單一 SQLite owner 搭配可恢復的獨立 browser 子程序，IPC 等待期間 cooperative pump 處理最多 3 個持續媒體下載工作，避免第二個 DB writer。
- **有界效能指標**：JS／Python 皆維持有界 metrics（樣本數 N、histogram 分位數與安全維度），不保存訊息內容、URL 或憑證。

---

## 2. Chromium 快取 tmpfs 與 VPN 健康檢查調校

### 2.1 Chromium 快取與 `/tmp` 掛載

- `docker/compose.watch.yml`（`ig-watch`）與 `docker/compose.tiktok.yml`（`tiktok-catalog`）將 Chromium 的 `Default/Cache`（32 MiB）、`Default/Code Cache`（32 MiB）、`GPUCache`、`Dawn` caches 與 shader caches 掛載為有上限的 tmpfs。
- `ig-watch` 的 `/tmp` 掛載為 128 MiB tmpfs，`tiktok-catalog` 保留 256 MiB tmpfs，避免 shared-memory fallback 或暫存檔寫入容器可寫層。
- **持久化保留**：Cookies、Local Storage、Session Storage、History 與整個 profile volume 維持持久化；原磁碟快取僅被掛載遮蔽，不直接刪除。
- **容量與記憶體提醒**：tmpfs 按實際用量消耗 RAM，在記憶體壓力下仍可能觸發 swap，應與 `swapOutPages` 一起觀察。僅靠 Chromium `--disk-cache-size` 參數無法保證實體硬上限，須以掛載點強制限制。
- **套用與回復**：tmpfs 變更無須重建映像；更新 `tiktok-catalog` 時不可使用 `--no-deps`，應依 [TikTok Catalog 維護指南](../operations/tiktok-catalog.md) 套用。回復時移除新增的 tmpfs 掛載並重建受影響服務（保留原 TikTok `/tmp` 掛載）。

### 2.2 VPN Healthcheck 間隔與 Docker Metadata 寫入

- NAS Docker 24.0.2 在每次 healthcheck 結束都會寫入容器設定 checkpoint（`.tmp-config.v2.json`／`.tmp-hostconfig.json` fsync）。
- `tiktok-vpn` 將 Docker healthcheck interval 調整為 **30 秒**（保留原本 Test、5s Timeout、10s StartPeriod、3 Retries），不改動 Gluetun 內部連線監控、防火牆或復原機制；實測使該容器設定檔更新頻率減少約 75%。
- **重建 VPN 注意事項**：`tiktok-catalog` 共用 VPN network namespace，重建 VPN 會改變 hostname，可能使持久 profile 殘留指向舊 hostname 的 `SingletonLock`／`SingletonCookie`／`SingletonSocket` symlink，導致 `TIKTOK_BROWSER_START_FAILED`。清理方式見 [NAS 執行環境](../operations/nas.md#tiktok-catalog-搬遷後瀏覽器無法啟動)。

---

## 3. NAS I/O 與服務健康量測方式

### 3.1 磁碟與程序 I/O 量測

在 NAS 專案目錄執行（需讀取 root 程序與 Docker 日誌 metadata 權限）：

```sh
sudo python3 scripts/measure-nas-io.py --interval 10 --samples 60
```

工具僅讀取 `/proc` 計數與 Docker 檔案 metadata（不讀日誌內容、環境變數或 cookies），以 monotonic 時間換算 KiB/s 並核對 PID 與 starttime。

| 輸出欄位 | 判讀注意事項 |
| --- | --- |
| `disks` | 各實體／區塊層計數；**不可**把 `sata`、`partition`、`md`、`dm` 各層或 RAID 成員相加。 |
| `processCountersNotAdditive` | 定位線索，含已回收子程序；不可加總，也不直接等同特定磁碟寫入，短命程序可能漏記。 |
| `changedLogFiles` | 偵測日誌檔 inode、大小或 mtime 變動；`growthBytes=0` 仍可能有資料庫覆寫，不等於實體寫入位元組數。 |
| `changedMetadataFiles` | Docker `config.v2.json`／`hostconfig.json` 變動，用於辨識健康檢查等管理層寫入。 |
| `swapInPages`／`swapOutPages` | 取樣期間的實際換頁量（累積 swap 用量本身不代表當下正在換頁）。 |

> 量測請避開建置、部署與大型匯出；前後比較須涵蓋完整輪詢週期並對照下載量與服務健康，不以短測宣稱固定節省比例。

### 3.2 24 小時唯讀服務健康觀測

主機一般帳號讀取 root 擁有的健康檔可能出現 `readError`，建議透過既有映像以無網路、唯讀掛載執行（不啟動第二份 Bot／worker）：

```sh
umask 077
timeout 86400 docker run --rm --init --network none --log-driver none \
  -v "$PWD/scripts/collect-nas-performance.py:/observer.py:ro" \
  -v "$PWD/data/watch:/state:ro" -v "$PWD/data/control:/control:ro" \
  --entrypoint python social-media-stalker-tiktok-catalog:latest \
  /observer.py --root / --interval 60 > data/backups/observe-24h.jsonl
```

啟動後確認輸出中 `readError=false` 且時間戳持續前進，輸出僅含聚合健康與去識別化摘要（含 `storageBlocked`）。
