# NAS 24 小時優化前效能基線報告（2026-12）

> 對應 Epic #24 工單 T02（#29）・量測對象：Synology DS224+（Celeron J4125 x86_64，實機 5,776 MiB RAM + 2,047 MiB Swap）
> 基線版本：`main` `e6e7eb8`（未部署 Wave 1／Wave 2 任何優化）
> 採樣工具：`scripts/collect-nas-performance.py --interval 60 --samples 1440 --docker --system`（唯讀匿名採樣，未重啟任何容器，error log 0 bytes）

---

## 1. 採樣摘要

- **時間窗口（UTC+8）**：`2026-12-22 16:34:56` → `2026-12-23 18:02:03`（跨度 **25.45 小時**）
- **有效樣本數**：**1,417 筆**（約每 65 秒一筆，含 `docker stats` 執行耗時）

---

## 2. Whole-system 全系統資源基線

| 指標 | Min | Median | P95 | Max | 備註 |
| --- | ---: | ---: | ---: | ---: | --- |
| System Load (1m) | — | **8.67** | **13.36** | **20.86** | 4 核 J4125 長期超載 |
| `MemAvailable` (MiB) | 1,270 | 1,878 | — | 2,567 | 總 RAM 5,776 MiB |
| `SwapUsed` (MiB) | 1,584 | **1,705** | — | **1,956** | 總 Swap 2,047 MiB，持續高壓 |
| Swap 換頁總量（25.45h） | — | — | — | — | SwapIn **379,647 pages**（~1.45 GiB）／SwapOut **620,102 pages**（~2.37 GiB） |
| 實體磁碟寫入（`dm-1` / `md2`） | — | — | — | — | **407,503 MiB（~398 GiB）**・平均 **4,554 KiB/s**・**238.4 IOPS** |

---

## 3. Worker-level 各容器資源排行（Median / P95 / Max）

| 排名 | 容器 | CPU % (med / p95 / max) | RAM MiB (med / p95 / max) | 主要技術棧 |
| ---: | --- | ---: | ---: | --- |
| 1 | `tiktok-catalog-1` | **68.27 / 266.15 / 323.09** | **920.7 / 1,113.1 / 1,278.0** | Python + Playwright Chromium |
| 2 | `ig-watch-1` | **3.75 / 183.14 / 323.02** | **636.0 / 857.8 / 1,020.0** | Node + Playwright Chromium |
| 3 | `archive-viewer-1` | 1.00 / 42.32 / 136.91 | **578.8 / 607.3 / 669.0** | Python Web Viewer |
| 4 | `stalker-telegram-1` | 2.58 / 3.70 / 38.22 | 215.4 / 253.6 / 278.9 | Node 控制面 + Delivery Broker |
| 5 | `x-watch-1` | 0.01 / 20.89 / 44.74 | 150.7 / 164.4 / 227.7 | Node + Python twscrape worker |
| 6 | `social-media-stalker-watchdog-1` | 0.00 / 0.58 / 6.33 | 77.4 / 82.5 / 89.6 | Node 看門狗 |
| 7 | `tiktok-watch-1` | 0.01 / 3.41 / 17.62 | 70.1 / 77.2 / 83.3 | Python LIVE Recorder |
| 8 | `tiktok-vpn-1` | 0.88 / 5.37 / 13.22 | 46.2 / 48.3 / 61.2 | Gluetun VPN |
| 9 | `tiktok-browser-resolver-1` | 0.01 / 17.32 / 64.65 | 39.0 / 42.8 / 55.1 | Python + Playwright Chromium |
| 10 | `archive-tunnel-1` | 0.27 / 0.41 / 2.50 | 20.8 / 23.6 / 26.6 | cloudflared |
| 11 | `archive-export-1` | 0.06 / 0.80 / 16.71 | 14.8 / 19.7 / 27.4 | Python Export Service |
| 12 | `telegram-bot-api-1` | 1.01 / 1.83 / 2.68 | 9.5 / 15.7 / 22.2 | C++ Local Bot API |

**群組歸納（中位數合計）**：
- **Chromium 容器群**（`tiktok-catalog` + `ig-watch` + `tiktok-browser-resolver`）：RAM **1,595.7 MiB**（peak 合計 **2,353.1 MiB**），CPU 中位數 **72.03%**（尖峰皆破 300%）。
- **Node 常駐服務**（`stalker-telegram` + `x-watch` + `watchdog`）：RAM **443.5 MiB**（佔全體 stalker 容器約 16%），CPU 中位數 **2.59%**。

---

## 4. 業務健康觀測與異常發現

- `x-watch`：`readErrors = 0`，日常 `pendingTotal` 為 `0–1`（未處於大型歷史回補期）。
- `stalker-telegram`：`readErrors = 0`，`pending` 最大 3 筆，但 25 小時內 `telegramOk = 0.0%`（須後續追查哪一條子配送串流持續回報非 OK）。
- `tiktok-catalog`：`readErrors = 1,417`（採樣腳本預設查詢 `data/watch/tiktok/catalog/health.json`，需核對 NAS 實際健康檔路徑後補測）。

---

## 5. 對 Epic #24 與延伸議題的決策結論

1. **第一優先：Chromium 剖析與 Browserless-first（#41 T14、#42 T15、#50）**：
   - `tiktok-catalog` 單一容器即可把 4 核 CPU 壓至長期高負載，`tiktok-catalog` + `ig-watch` 佔去 1.60 GiB 常駐 RAM 並造成 Swap 長期維持 1.7 GiB 以上。
   - 下一步應優先使用 `scripts/measure-nas-io.py` 定位 25 小時 **398 GiB 磁碟寫入**與 `tiktok-catalog` 高 CPU 的實際來源。
2. **Rust core 重寫 Gate（#48 T21、#49）目前判定為 No-Go（低優先）**：
   - Node 常駐服務合計僅佔 ~16% RAM 與 < 3% 中位數 CPU，未達原訂「Node 常駐 ≥ 20% 且為主要 CPU 瓶頸」門檻；在 Chromium 與磁碟寫入瓶頸解決前，投入 2–3 個月重寫 Rust 的邊際效益過低。
3. **Wave 1（PR #51）與 Wave 2 的定位**：
   - Wave 1（T04 X 優先佇列、T07 `AtomicStateStore` COW）與 Wave 2（T05/T06/T08/T12）主要保護大型歷史回補／高積壓情境下的 CPU 與非媒體寫入，應先完成部署驗證後，再把主要工程時間投入 T14／T15／#50。
