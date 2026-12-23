# Issue #24 最終效能對照報告範本（#47）

> **文件狀態**：**報告範本（Template — 待實測數據填入）**。
> 對應 Epic #24 工單 T20（[#47](https://github.com/Eddie1130/social-media-stalker/issues/47)），相依於 T18（[#45](https://github.com/Eddie1130/social-media-stalker/issues/45) 離線壓力與回歸測試）與 T19（[#46](https://github.com/Eddie1130/social-media-stalker/issues/46) NAS 分階段 24 小時前後對照）。
> **驗收聲明**：目前尚未完成全階段實機 24h／72h 量測，本文件**不宣稱任何目標達標、驗收通過或工單結案**。所有標記 `TBD` 或 `{placeholder}` 之欄位須待實際量測完成後填入可重現的實測數據。

---

## 1. 報告摘要與量測環境（Status & Environment）

- **目標硬體**：Synology DS224+（Celeron J4125 x86_64；實機 5,776 MiB RAM + 2,047 MiB Swap）
- **優化前基線版本（Before）**：`main` `e6e7eb8`（已實測記錄於 [NAS 24 小時優化前效能基線報告（2026-12）](baseline-2026-12.md) 與 [Chromium 剖析報告（T14 / #41）](chromium-profile.md)）
- **優化後候選版本（After）**：`{candidate_sha}`（`TBD`）
- **部署與量測手冊**：[NAS 效能分階段量測與回滾手冊（#46）](rollout-runbook.md)
- **目標與口徑規範**：[Issue #24 效能優化目標與量測口徑](optimization-targets.md)
- **去識別化聲明**：本報告僅收錄匿名化彙總指標，不含真實社群帳號、私人網域、個人 NAS 帳號名、Cookie、Token、原始私人 payload 或帶簽章 CDN URL。

---

## 2. Committed vs Stretch 目標對照總覽

> **嚴禁混用層級**：Algorithm 層的局部加速倍數不得直接宣稱為 End-to-end 或 Whole-system 加速倍數。

| 指標 | Committed 目標 | Stretch 目標 | 適用層級 | 優化前基線（`e6e7eb8`） | 優化後實測（`{candidate_sha}`） | 實際變化 | 判定 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 佇列排程吞吐（50k pending） | ≥ 50× | ≥ 100× | Algorithm | `TBD`（待 `npm run bench` 紀錄） | `TBD` | `TBD` | `TBD` |
| 單次狀態序列化／持久化 CPU | −60% | −90% | Algorithm / Worker | `TBD` | `TBD` | `TBD` | `TBD` |
| 非媒體磁碟寫入（Non-media disk writes） | −80% | −99% | Worker / Whole-system | 全盤 25.45h 寫入 407,503 MiB（非媒體拆分 `TBD`） | `TBD` | `TBD` | `TBD` |
| 重複檔案系統掃描（Redundant FS ops） | −80% | −99% | Worker | `TBD` | `TBD` | `TBD` | `TBD` |
| Idle CPU 使用率 | −70% | −99% | Whole-system | `TBD`（待純閒置窗口拆分） | `TBD` | `TBD` | `TBD` |
| 平均 CPU 時間（等價工作負載） | −50% | −90% | Worker / Whole-system | `TBD`（須量測累積 CPU 時間差，另見第 3.2 節使用率） | `TBD` | `TBD` | `TBD` |
| 平均與峰值 RAM（PSS/RSS） | −30%～−50% | −90%（須搭配 #50） | Whole-system | `TBD`（第 3.4 節容器記憶體統計無法代替 PSS/RSS） | `TBD` | `TBD` | `TBD` |
| 內部排程延遲（Event loop p95） | −70% | −95% | Worker | `TBD` | `TBD` | `TBD` | `TBD` |
| 既有功能、畫質、監控頻率、安全性 | **100% 保留** | **100% 保留** | All | 基準行為 | `TBD` | `TBD` | `TBD` |

---

## 3. 四層分開效能對照（Four-Layer Comparison）

### 3.1 Layer 1：Algorithm-level（演算法層，本機離線 `npm run bench`）

> 執行環境：`{bench_host_os_cpu_node}`；每組獨立子程序執行 3 次取中位數（口徑見 [optimization-targets.md](optimization-targets.md) §3.1）。

> [基準腳本](../../bench/run-bench.mjs)的 `peakRssMiB` 取自程序當下的 RSS，峰值須另外量測。100k 規模需加參數，腳本的 p95 也無法驗證 #45 的 p99。

| 基準情境 | 規模／參數 | Before（wall / CPU / RSS） | After（wall / CPU / RSS） | 加速倍數／降幅 | 備註／命令 |
| --- | --- | --- | --- | --- | --- |
| X Pending Scheduling | `100` pending × 200 輪 | `TBD` | `TBD` | `TBD` | `npm run bench` |
| X Pending Scheduling | `1,000` pending × 200 輪 | `TBD` | `TBD` | `TBD` | `npm run bench` |
| X Pending Scheduling | `10,000` pending × 200 輪 | `TBD` | `TBD` | `TBD` | `npm run bench` |
| X Pending Scheduling | `50,000` pending × 200 輪 | `TBD` | `TBD` | `TBD` | Gate：≥ 50×、RSS −50% |
| X Pending Scheduling | `100,000` pending × 200 輪 | `TBD` | `TBD` | `TBD` | `npm run bench -- --suite=x-pending --sizes=100000`，另測 p99 < 50 ms（#45） |
| `AtomicStateStore.transact()` | `64 KiB` / `512 KiB` / `2 MiB` × 200 | `TBD` | `TBD` | `TBD` | 記錄寫入量，測試替身未呼叫 `fsync` |
| `x-persist`（狀態落盤＋目錄同步） | 1k／10k 各 20 輪（#35） | `TBD` | `TBD` | `TBD` | 僅測狀態與目錄同步，payload／事件另測 |
| Telegram / TikTok 事件目錄掃描 | `100` / `1,000` 事件檔 | `TBD` | `TBD` | `TBD` | 單次掃描 vs 四 lane（#39） |
| `ingest-personal` 批次匯入 | 100／500 筆，每批 100 筆 | `TBD` | `TBD` | `TBD` | `bench/run-bench.mjs` |
| 媒體處理／`ffprobe` 快取與串流（#43） | 大檔＋重複媒體 | `TBD` | `TBD` | `TBD` | 峰值 RSS 不隨檔大成長 |

---

### 3.2 Layer 2：Worker-level（單一容器層，NAS ≥ 24h 等價負載）

> 基線欄位引自 [baseline-2026-12.md](baseline-2026-12.md)（`e6e7eb8`，25.45h，1,417 筆）；PSS、cgroup `cpu.stat`、非媒體寫入 bytes、IOPS 與 event loop p95 待各階段實測補齊。

| 容器 | Before CPU % (med / p95 / max) | After CPU % (med / p95 / max) | Before RAM MiB (med / p95 / max) | After RAM / PSS MiB (med / p95 / max) | 非媒體寫入 & IOPS (Before → After) | Event Loop p95 (Before → After) |
| --- | --- | --- | --- | --- | --- | --- |
| `tiktok-catalog-1` | 68.27 / 266.15 / 323.09 | `TBD` | 920.7 / 1,113.1 / 1,278.0 | `TBD` | `TBD` | `N/A (Python)` |
| `ig-watch-1` | 3.75 / 183.14 / 323.02 | `TBD` | 636.0 / 857.8 / 1,020.0 | `TBD` | `TBD` | `TBD` |
| `archive-viewer-1` | 1.00 / 42.32 / 136.91 | `TBD` | 578.8 / 607.3 / 669.0 | `TBD` | `TBD` | `N/A (Python)` |
| `stalker-telegram-1` | 2.58 / 3.70 / 38.22 | `TBD` | 215.4 / 253.6 / 278.9 | `TBD` | `TBD` | `TBD` |
| `x-watch-1` | 0.01 / 20.89 / 44.74 | `TBD` | 150.7 / 164.4 / 227.7 | `TBD` | `TBD` | `TBD` |
| `social-media-stalker-watchdog-1` | 0.00 / 0.58 / 6.33 | `TBD` | 77.4 / 82.5 / 89.6 | `TBD` | `TBD` | `TBD` |
| `tiktok-watch-1` | 0.01 / 3.41 / 17.62 | `TBD` | 70.1 / 77.2 / 83.3 | `TBD` | `TBD` | `N/A (Python)` |
| `tiktok-vpn-1` | 0.88 / 5.37 / 13.22 | `TBD` | 46.2 / 48.3 / 61.2 | `TBD` | `TBD` | `N/A (Gluetun)` |
| `tiktok-browser-resolver-1` | 0.01 / 17.32 / 64.65 | `TBD` | 39.0 / 42.8 / 55.1 | `TBD` | `TBD` | `N/A (Python)` |
| `archive-tunnel-1` | 0.27 / 0.41 / 2.50 | `TBD` | 20.8 / 23.6 / 26.6 | `TBD` | `TBD` | `N/A (cloudflared)` |
| `archive-export-1` | 0.06 / 0.80 / 16.71 | `TBD` | 14.8 / 19.7 / 27.4 | `TBD` | `TBD` | `N/A (Python)` |
| `telegram-bot-api-1` | 1.01 / 1.83 / 2.68 | `TBD` | 9.5 / 15.7 / 22.2 | `TBD` | `TBD` | `N/A (C++)` |

> **Stage F（#42）72 小時 PSS 斜率專項紀錄**：
> - 取樣區間：`{start_72h}` → `{end_72h}`（`TBD`）
> - `tiktok-catalog` PSS 斜率：`TBD MiB/h`（擬合方法與判定依據：`TBD`）
> - `ig-watch` PSS 斜率：`TBD MiB/h`（擬合方法與判定依據：`TBD`）

---

### 3.3 Layer 3：End-to-end（端到端業務層）

> 須同時記錄外部平台請求率（`requests/min`），證明未違反不提高請求率之 Hard Constraint。

| 觀測情境（對照 `optimization-targets.md` §3.2） | 吞吐（`posts/min` 或 `events/min`） Before → After | 端到端延遲（`p50` / `p95` / `p99`） Before → After | 外部請求率（`req/min`） Before → After | 重複通知 / 資料遺失 | 覆蓋狀態 |
| --- | --- | --- | --- | --- | --- |
| 1. Idle operation（無回補、無 LIVE） | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 2. Normal monitoring（日常輪詢） | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 3. Historical backfill（歷史回補） | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 4. Large pending queues（`pending ≥ 1,000`） | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 5. Concurrent media downloads | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 6. Telegram delivery backlog（含影片上傳中 Story） | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 7. TikTok LIVE recording | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |
| 8. Worker restart & recovery（至首次 `lastSuccess`） | `TBD` | `TBD` | `TBD` | `TBD` | `待測` |

---

### 3.4 Layer 4：Whole-system（全系統層，DS224+ ≥ 24h）

| 指標 | Before 基線（`e6e7eb8`，25.45h / 1,417 筆） | After 實測（`{candidate_sha}`，`TBD`） | 實際變化 | 備註 |
| --- | --- | --- | --- | --- |
| System Load (1m)（med / p95 / max） | 8.67 / 13.36 / 20.86 | `TBD` | `TBD` | 4 核 J4125 |
| `MemAvailable` MiB（min / med / max） | 1,270 / 1,878 / 2,567 | `TBD` | `TBD` | 總 RAM 5,776 MiB |
| `SwapUsed` MiB（min / med / max） | 1,584 / 1,705 / 1,956 | `TBD` | `TBD` | 總 Swap 2,047 MiB |
| Swap 換頁總量（SwapIn / SwapOut） | 379,647 / 620,102 pages（~1.45 / ~2.37 GiB） | `TBD` | `TBD` | 須標準化為每 24h |
| 實體磁碟寫入（`dm-1` / `md2`） | 407,503 MiB（平均 4,554 KiB/s、238.4 IOPS） | `TBD` | `TBD` | 須標準化為每 24h 並區分媒體／非媒體 |
| Chromium 各容器 RAM 中位數之和／最大值之和 | 1,595.7 / 2,353.1 MiB | `TBD` | `TBD` | `tiktok-catalog` + `ig-watch` + `resolver` |
| Node 常駐服務 RAM／CPU 各容器中位數之和 | 443.5 MiB / 2.59% | `TBD` | `TBD` | `stalker-telegram` + `x-watch` + `watchdog` |

> 上述分組數字由各容器統計值相加。若需整組同時峰值或中位數，先按每筆時間戳加總各容器用量，再計算統計值。

---

## 4. 分階段部署對照彙總（Stage A – G，對應 #46）

> 各階段詳細操作紀錄與回退點見 [rollout-runbook.md](rollout-runbook.md)。

| 階段 | 工單 | SHA（前 → 後） | 觀測窗口（時數／樣本數） | 關鍵指標變化（Before → After） | 重複通知 / 資料遺失 | 回滾紀錄 | 結論 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A | #34／#35 | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` | `Pending` |
| B | #31／#32 | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` | `Pending` |
| C | #33 | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` | `Pending` |
| D | #39／#40 | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` | `Pending` |
| E | #37／#38 | `TBD` | `TBD` | `TBD`（相依 #36 Go/No-Go） | `TBD` | `TBD` | `Pending` |
| F | #42 | `TBD` | `TBD`（含 72h PSS） | `TBD` | `TBD` | `TBD` | `Pending` |
| G | #43／#44 | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` | `Pending` |

---

## 5. 未達標項分析、剩餘瓶頸與理論上限（Gap Analysis）

> 依 Epic #24 與 [#47](https://github.com/Eddie1130/social-media-stalker/issues/47) 要求，凡未達 Stretch（100×／−90%）或 Committed 目標之項目，均須於實測後在此誠實揭露實際幅度、剩餘瓶頸、理論上限與進一步優化成本。

| 指標／項目 | 目標（Committed / Stretch） | 實際改善幅度 | 剩餘瓶頸 | 理論上限／不可壓縮成本（對照 `optimization-targets.md` §4） | 進一步優化成本與延伸工單 |
| --- | --- | --- | --- | --- | --- |
| Whole-system RAM（−90% Stretch） | −30%～−50% / −90% | `TBD` | Chromium 常駐／按需程序群基礎記憶體佔用 | 只要維持瀏覽器擷取路徑，即存在 Chromium 基礎 PSS floor（見 `chromium-profile.md` §4） | 需改為 Browserless-first＋按需瀏覽器（延伸工單 **#50**，高工程與反爬維護成本） |
| End-to-end 吞吐 | 依情境實測，100× 僅適用於 50k 排程 | `TBD` | 外部平台 API 限速、防封號輪詢間隔與媒體 CDN 下載頻寬 | Hard Constraint 禁止提高平台請求率或降低媒體畫質 | 物理與平台規則上限，無法透過內部排程突破 |
| 非媒體磁碟寫入（−99% Stretch） | −80% / −99% | `TBD` | Write-ahead barrier 耐久性落盤、SQLite／狀態檔提交 | 確保當機零重複通知與零資料遺失之耐久性寫入底線 | 視 **#36** Go/No-Go 決定是否推進 SQLite 狀態後端（#37／#38） |
| Node 核心重寫評估（CPU／RAM） | — | `TBD` | 基線期 Node 群佔專案容器 RAM 約 16% 與 <3% 中位數 CPU | 非主要瓶頸（Chromium 與磁碟 I/O 為主因） | **#48／#49** 目前判定 No-Go；投入 2–3 個月重寫 Rust 邊際效益過低（視部署後實測複審） |
| `{其他未達標項}` | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` |

---

## 6. 功能、資料完整性與安全性回歸檢核（待實測勾選）

- [ ] **零重複通知**：所有階段受控對帳皆證明重複通知 = 0，無未解釋 `uncertain`。
- [ ] **零資料遺失**：封存媒體、關係快照（`relationships/*.sqlite3`）、`catalog.sqlite`、狀態檔與收據完整無損。
- [ ] **既有功能與畫質 100% 保留**：跨平台通知格式、1024 字元切分、影片／圖片顯示比例與原畫質維持不變。
- [ ] **安全與單一寫入者邊界**：`data/control/`、`downloads/`、`data/exports/`、`catalog.sqlite` 單一寫入者不變；IG 唯讀 guard、Telegram 白名單、匿名／登入雙 Context 隔離、`DeliveryBroker` IPC 隔離皆通過驗證。
- [ ] **離線測試矩陣全數通過**：`npm test`、`npm run test:python`、`npm run test:export`、`./igctl preflight`、`./igctl config --quiet`、`npm audit`。

---

## 7. 最終結案前文件與規範同步清單（對應 #47 收尾待辦）

以下項目須於 #46 全部階段實測完成並確認最終定案的架構／開關後再行更新（**離線範本階段不預先修改執行規範**）：

- [ ] `CLAUDE.md` 與 `AGENTS.md`：若正式導入新的持久架構不變量（如 write-ahead barrier、SQLite 單一寫入者擴展規則），同步增補規範。
- [ ] `docs/architecture/*`：依最終啟用的事件分派、排程與儲存架構更新架構圖與說明。
- [ ] `.env.example`／`.env.tiktok.example`：核對所有正式保留的效能開關與預設值。
- [ ] `docs/README.md` 與 `CHANGELOG.md`：更新最終報告摘要並確認 `CHANGELOG.md` 是否須執行月度歸檔（僅保留最近一個月）。
