# Issue #24 效能優化目標與量測口徑（Optimization Targets & Measurement Methodology）

> 對應 Epic：#24（工單 T00 / #27）
> 目標硬體：Synology DS224+（Celeron J4125 x86_64；實機 6 GB RAM + 2 GB Swap）

---

## 1. 統一目標（Committed vs Stretch）

原始 Epic 標題記載「50% 資源消耗」，內文記載「10% 資源（−90%）」與「100× 處理效能」。為避免驗收歧義，本文件將目標分為兩級：

| 指標 | Committed（承諾目標） | Stretch（挑戰目標） | 適用層級 |
| --- | --- | --- | --- |
| 佇列排程吞吐（50k pending） | ≥ 50× | ≥ 100× | Algorithm |
| 單次狀態序列化／持久化 CPU | −60% | −90% | Algorithm / Worker |
| 非媒體磁碟寫入（Non-media disk writes） | −80% | −99% | Worker / Whole-system |
| 重複檔案系統掃描（Redundant FS ops） | −80% | −99% | Worker |
| Idle CPU 使用率 | −70% | −99% | Whole-system |
| 平均 CPU 時間（等價工作負載） | −50% | −90% | Worker / Whole-system |
| 平均與峰值 RAM（PSS/RSS） | −30%～−50% | −90%（須搭配 Browserless-first #50） | Whole-system |
| 內部排程延遲（Event loop p95） | −70% | −95% | Worker |
| 既有功能、畫質、監控頻率、安全性 | **100% 保留** | **100% 保留** | All |

> 若未能達成 Stretch 目標，最終報告須以實測數據說明實際改善幅度、剩餘瓶頸與理論上限，不得在缺乏實測證據下宣稱達標。

---

## 2. 四層分開報告口徑（避免混用倍數）

所有前後對照報告必須嚴格區分以下四層，**禁止將 Algorithm 層的加速倍數直接等同為端到端或全系統倍數**：

1. **Algorithm-level（演算法層）**：純本機離線 microbenchmark（例如 `archivePending()` 選取 50 筆任務、`AtomicStateStore.transact()`、`TikTokDelivery` 事件目錄掃描）。單位：`ms`、CPU `ms`、`rounds/s`、Peak RSS `MiB`。
2. **Worker-level（單一 Worker 層）**：單一容器在等價工作負載下的 CPU time（cgroup `cpu.stat`）、PSS/RSS、非媒體寫入 bytes、IOPS、event loop p95。
3. **End-to-end（端到端業務層）**：從事件產生到封存完成或 Telegram 送達的吞吐（`posts/min`、`events/min`）與延遲（`p50`/`p95`/`p99`），同時記錄外部請求率（`requests/min`）以證明未違反限速約束。
4. **Whole-system（全系統層）**：NAS 上所有 `social-media-stalker-*` 容器合計 CPU、PSS/RSS、實體磁碟寫入（`/proc/diskstats`）與 Swap 活動（`pswpin`/`pswpout`）。

---

## 3. 等價工作負載（Equivalent Workload）定義

### 3.1 離線 Benchmark 情境（`npm run bench`）

- **X Pending Scheduling**：10 個合成帳號（`alice`～`jack`），200 輪排程，每輪最多取 50 筆，佇列規模 `100`、`1,000`、`10,000`、`50,000`、`100,000`；分佈為 5% live、90% quiet、5% 延遲 retry，另附 5 個進行中歷史任務（各含 2,000 筆 `archiveKeys`）。每組獨立子程序執行 3 次取中位數。
- **AtomicStateStore Transaction**：狀態檔大小 `64 KiB`、`512 KiB`、`2 MiB`，各執行 200 次 `transact()`（含無變更空轉與小欄位變更各半），量測 wall time、CPU time、peak RSS、write bytes 與 `fsync` 次數。
- **Telegram / TikTok Event Scan**：事件目錄含 `100`、`1,000`、`5,000` 個 JSON 事件檔（notice/video/content/story 混合），比較單次掃描 vs 四 lane 各自掃描的讀取次數與 CPU time。

### 3.2 NAS 正式環境觀測情境（≥ 24 小時）

1. Idle operation（無回補、無 LIVE）
2. Normal monitoring（日常 Story/Post/X/TikTok 輪詢）
3. Historical backfill（單一或多個目標歷史回補中）
4. Large pending queues（pending ≥ 1,000）
5. Concurrent media downloads（受 `archive-pressure` 控管）
6. Telegram delivery backlog（多筆媒體或長相簿排隊）
7. TikTok LIVE recording（即時錄影中）
8. Worker restart and recovery（單一 worker 重啟至首次 `lastSuccess` 恢復時間）

---

## 4. 不可壓縮成本清單（Irreducible Costs）

以下成本受物理限制或 Epic Hard Constraints 約束，不可透過犧牲品質或提高請求率壓縮：

| 成本項目 | 不可壓縮原因 |
| --- | --- |
| 外部平台 API 輪詢速率 | Hard constraint 禁止提高平台請求率；受限於 `X_CHECK_INTERVAL_SECONDS` 與各平台防封號間隔 |
| 媒體 CDN 下載頻寬與磁碟寫入 | Hard constraint 禁止降低媒體畫質或減少擷取內容，媒體檔案本身位元組數固定 |
| TikTok LIVE 即時串流與 FFmpeg 封裝 | 受直播實時碼率與串流時長決定 |
| Chromium 最低常駐記憶體 | 只要維持瀏覽器擷取路徑，Chromium 程序群即有基礎 PSS 下限；進一步壓縮須走 Browserless-first（#50） |
| 耐久性寫入底線（Write-ahead barrier） | 送出 Telegram 通知、刪除事件檔或釋放 pending blob 前必須落盤，確保當機無重複通知與零資料遺失 |
