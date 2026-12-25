# Chromium 記憶體（PSS／RSS）、洩漏與磁碟快取剖析報告（T14 / #41）

> 對應 Epic：#24・子工單：T14（#41），為 T15（#42）與 #50 提供實證輸入。
> 量測對象：Synology DS224+（Celeron J4125 x86_64，5,776 MiB RAM + 2,047 MiB Swap）
> 基線參考：[NAS 24 小時優化前效能基線報告](baseline-2026-12.md)

---

## 1. 實機子程序 PSS／RSS 與 CPU 時間剖析

### 1.1 `tiktok-catalog`（容器啟動 16 分鐘快照，長駐型瀏覽器）

24 小時基線：`CPU med 68.27% / P95 266.15% / max 323.09%`；`RAM med 920.7 MiB / P95 1,113.1 MiB / max 1,278.0 MiB`。

啟動 16 分鐘（~960s wall time）之 `/proc/<pid>/smaps` 與 `/proc/<pid>/stat` 拆解：

| 元件／子程序 | 數量 | PSS (MiB) | RSS (MiB) | Swap (MiB) | 16m 累積 CPU (s) | 觀察與定性 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `playwright/driver/node` | 1 | **232.5** | 234.3 | 3.7 | **141.3** | **最大單一記憶體與 IPC 瓶頸**：CDP 事件與 `route("**/*")` 回呼全數流經 Node driver |
| `chrome`（Browser 主程序） | 1 | **141.8** | 199.6 | 0.0 | **187.3** | 瀏覽器核心 Floor + 頻繁導航與分頁重建 |
| `catalog_browser_worker.py` | 1 | 68.3 | 73.4 | 1.3 | **110.2** | Python Playwright sync driver 跨進程逐請求執行 `guard(route)` |
| `chrome --type=gpu-process` | 1 | 45.0 | 102.2 | 0.0 | 55.4 | 軟體／X11 合成（搭配 `Xvfb`） |
| `chrome` NetworkService | 1 | 44.5 | 91.0 | 0.0 | 61.1 | 網路層與磁碟快取（32 MiB tmpfs 已滿 100%） |
| `chrome --type=renderer` | **4** | **82.7** | 331.5 | 0.0 | 4.9 | **多餘 renderer 殘留**（雙 context 未銷毀 + 舊頁未釋放） |
| `Xvfb :98` | 1 | 25.8 | 34.8 | 0.0 | 7.4 | 虛擬顯示伺服 |
| `chrome` StorageService | 1 | 21.2 | 65.5 | 0.0 | 3.9 | Cookie／IndexedDB／LocalStorage 寫入 |
| `catalog_worker.py`（主排程） | 1 | 12.7 | 17.9 | 12.9 | 7.6 | SQLite 排程與媒體下載協調，本身極輕量 |
| `zygote` ×2 + `crashpad` ×2 | 4 | 15.3 | 62.5 | 0.0 | 0.5 | 基礎行程開銷 |
| **合計** | **17** | **690.0** | — | **17.9** | **579.6s** | **60% 單核等價持續消耗，且隨運行時間繼續爬升至 920–1,278 MiB** |

### 1.2 `ig-watch`（抓取期間快照，短生命週期按需啟動）

24 小時基線：`CPU med 3.75% / P95 183.14% / max 323.02%`；`RAM med 636.0 MiB / P95 857.8 MiB / max 1,020.0 MiB`。

抓取 `fetch-catalog.mjs` 執行中之 `/proc/<pid>/smaps` 拆解：

| 元件／子程序 | 數量 | PSS (MiB) | RSS (MiB) | Swap (MiB) | 觀察與定性 |
| --- | ---: | ---: | ---: | ---: | --- |
| `chromium`（Browser 主程序） | 1 | 192.4 | 259.8 | 0.0 | 短生命週期，查詢完即 `context.close()` 歸零 |
| `node watch-media.mjs` | 1 | 120.9 | 155.8 | 1.1 | 常駐排程與媒體封存 |
| `node fetch-catalog.mjs` | 1 | 54.8 | 89.7 | 0.0 | 單次抓取子程序 |
| `chromium` NetworkService | 1 | 46.1 | 108.4 | 0.0 | 網路與快取 |
| `chromium` gpu-process | 1 | 38.2 | 75.8 | 0.0 | Headless GPU 行程 |
| `chromium` zygote ×2 + StorageService | 3 | 56.5 | 185.3 | 0.0 | 基礎行程 |
| `node watch-supervisor.mjs` | 1 | 21.3 | 55.9 | 18.2 | 常駐監管 |
| **抓取中合計** | **11** | **533.6** | — | **19.3** | **閒置時無 Chromium 行程，無長駐洩漏** |

---

## 2. 洩漏、生命週期與高 CPU 稽核結果

### 2.1 `tiktok-catalog`（`tiktok/catalog_regular_browser.py`、`tiktok/catalog_worker.py`、`tiktok/catalog_browser_worker.py`）

1. **CDP `Network.enable` 與 `ServiceWorker.enable` 未停用（已實證洩漏與高 CPU 主因）**
   - `RegularBrowserTransport.guard_workers()` 呼叫 `cdp.send("Network.enable")`、`cdp.send("ServiceWorker.enable")` 並綁定 `cdp.on("ServiceWorker.workerRegistrationUpdated", ...)`；每次 `park()` 也對空頁面呼叫 `cdp.send("Network.enable")` 且**從未停用**。
   - 後果：Chromium 持續把每筆網路事件與緩衝區 metadata 透過 CDP 推給 `playwright/driver/node`，造成 Node driver 啟動 16 分鐘即累積 **232.5 MiB PSS** 與 **141.3s CPU**。
   - 解法：`ServiceWorker` 清理完畢後立即 `ServiceWorker.disable`；`Network.enable` 傳入 `maxTotalBufferSize: 0, maxResourceBufferSize: 0, maxPostDataSize: 0`（不保留回應主體緩衝），且 `park()` 後若無需攔截則不保留冗餘 CDP 事件流。
2. **1 秒即 `park()` 摧毀頁面，導致每次輪詢強制完整重載 TikTok 首頁**
   - `catalog_browser_worker.py` 的 `serve(..., idle_seconds=1)` 在無新 job 僅 1 秒後就呼叫 `session.idle()` → `browser.park()` 關閉頁面並清空 `self.name = None`。
   - 4 個目標 ×（`story` 120s + `post` 300s + `repost` 300s + `profile` 1800s）導致頻繁出現 `park()` → 重開 page → 完整 `page.goto("https://www.tiktok.com/@{user}")` → 數百個資源觸發跨進程 Python `guard(route)` IPC → 1 秒後又被 `park()` 殺掉的惡性循環。
   - 解法：引入兩段式閒置控制：查詢後先 `pause()`（凍結 JS，CPU ≈ 0%），在 `TIKTOK_CATALOG_PAGE_IDLE_SECONDS`（預設 `30s`）內保留同目標／同身分頁面免重複導航；超過才 `park()`；超過 `CHROMIUM_IDLE_RELEASE_SECONDS`（預設 `180s`）則完整 `close()` 關閉 Chromium 與 Xvfb 釋放全部記憶體。
   - #42 修正後，兩個閒置門檻都從查詢結束並暫停或停放頁面後起算。停放不重設瀏覽器閒置時間，瀏覽器年齡另計。
3. **`anonymous_context` 永不關閉（殘留多個 renderer）**
   - `select_anonymous(True)` 建立 `anonymous_context` 後保留至整支瀏覽器結束（1 小時），切換回登入 context 時僅 `park()` 留著空頁與 `route("**/*")`，造成多餘 renderer 常駐。
   - 解法：啟用按需建立、用完即毀（`TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT=1`），離開匿名模式或 `park()` 時直接 `anonymous_context.close()`。
   - 匿名頁面停放時，登入 context 的空白頁會套用完整 worker 防護。等下一次登入查詢才檢查並還原 Cookie，再導覽。身分切換失敗會關閉該瀏覽器。
4. **無 RSS 上限受控回收**
   - 原僅有時間上限 `TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS=3600`（且閒置時不會觸發檢查），未監控實際記憶體膨脹。
   - 解法：在查詢外檢查 Chromium 行程群組與 Xvfb 的 RSS 合計。達到 `TIKTOK_CATALOG_BROWSER_MAX_RSS_MB`（預設 768 MiB）後，須確認同範圍的 PSS 也達門檻才回收，避免重複計入共用頁面。初次導覽完成 30 秒後才開始確認 PSS，之後每個瀏覽器最多每 30 秒讀一次 PSS，優先用 `smaps_rollup`，檔案不存在時讀 `smaps`。略過已退出或無法解析的行程，無可用 PSS 時保留年齡與閒置回收。
   - 此門檻不含獨立的 Playwright driver，也不代表容器的總用量。驗收時需另看 driver 與容器的長期 PSS。若暖機後持續超標，仍可能重複回收。
   - Python 的 `browser_restart` 指標以 `reason` 區分傳輸中斷（`transport`）、閒置停放失敗（`park`）與記憶體超標（`memory`）。計數代表觸發回收，不能用來判定下一次啟動成功。
5. **非必要資源阻擋缺口**
   - `BrowserTransport.guard()` 僅擋 `("image", "media", "font")`，未擋 `stylesheet`。對非關係對話框的 API 型擷取（`post`／`repost`／`story`／`profile`／`like`），CSS 樣式表非必要且增加 layout／paint CPU。
   - 解法：非 `allow_relationship_assets` 時改為阻擋 `("image", "media", "font", "stylesheet")`；關係對話框掃描維持原策略以確保 `offsetWidth`/`offsetHeight` 量測正常。
6. **`parse_contract` 錯誤分類過寬**
   - `tiktok/catalog_errors.py` 將所有未命中的錯誤（含 `TIKTOK_BROWSER_START_FAILED`、`TIKTOK_POST_FETCH_FAILED`、`TIKTOK_HTTP_REJECTED`）一律歸為 `parse_contract`，掩蓋真實瀏覽器啟動與網路故障。

### 2.2 `ig-watch`（`src/instagram/fetch-*.mjs`、`network-guard.mjs`、`catalog-api.mjs`）

- **生命週期**：所有抓取腳本（`fetch-catalog.mjs`、`fetch-story.mjs`、`fetch-manual.mjs`、`target-user.mjs`、`check-session.mjs`）均採單次 `launchPersistentContext` → 單一 `page` → `finally { await context.close(); }`，**無未關閉 Page、無 CDP session 洩漏、無 `page.on('response')` 閉包持有 body**。
- **資源阻擋**：`installNetworkGuard`（`blockSubresources: true`）與 `installCatalogGuard` 已阻擋 `['script', 'image', 'media', 'font', 'stylesheet']`，覆蓋率完整。
- **缺口**：啟動參數僅傳 `['--no-sandbox', '--disable-dev-shm-usage']`，未停用 Safe Browsing 自動更新、元件更新、UMA metrics、背景連線與 GPU shader 磁碟快取，導致每次冷啟動仍對 HDD `/data/profile` 產生大量背景 I/O。

---

## 3. 磁碟快取與 Profile HDD 寫入稽核

24 小時基線量測全機磁碟寫入達 **398 GiB（4,554 KiB/s、238 IOPS）**。實機檢查兩個瀏覽器 profile 目錄：

### 3.1 `tiktok-catalog`（`/data/catalog-profile`）

- `Default/Cache` 原掛載 `32m` tmpfs，**實機已達 100%（32M／32M，Avail 0）**，造成快取頻繁驅逐重寫。
- 仍在 HDD（`/dev/vg1/volume_1`）上的非認證可拋棄／高頻寫入目錄：
  - `Safe Browsing`：**18 MiB**
  - `component_crx_cache`：**8.5 MiB**
  - `CertificateRevocation`：**8.3 MiB**
  - `segmentation_platform`：**2.5 MiB**
  - `Default/History`（28 MiB）、`Default/DIPS-wal`（4.0 MiB）、`BrowserMetrics-spare.pma`（4.0 MiB）、`Default/Service Worker`、`Default/Shared Dictionary`、`Default/Site Characteristics Database`、`Default/Network Action Predictor`

### 3.2 `ig-watch`（`/data/profile`）與 `tiktok-browser-resolver`

- `ig-watch` 仍在 HDD 上的非認證可拋棄目錄：`segmentation_platform`（**21 MiB**）、`Default/History`（24 MiB）、`BrowserMetrics-spare.pma`（4.0 MiB）、`Default/Site Characteristics Database`（2.4 MiB）、`Default/shared_proto_db`（1.3 MiB）、`Default/Service Worker`（924 KiB）。
- `tiktok-browser-resolver` 的 `/tmp` 與 `/data/profile/Default/Cache` 原本**完全未掛載 tmpfs**。
- **必須保留於持久 Volume（不可移入 tmpfs）**：`Default/Cookies`、`Default/Local Storage`、`Default/Session Storage`、`Default/Preferences`、`Local State`、`.cookie-version`、`.catalog-owner.lock`。

---

## 4. 元件 Floor 與可回收量估計（供 T15 / #42 驗收基準）

| 容器 | 現況 Floor / 平均 PSS | T15（#42）優化手段 | 預期回收量與目標 |
| --- | --- | --- | --- |
| `tiktok-catalog` | 常駐 690–920 MiB（峰值 1,278 MiB）；CPU med 68.3% | 關閉冗餘 CDP 緩衝、匿名 context 用完即毀、閒置 `CHROMIUM_IDLE_RELEASE_SECONDS=180` 釋放整支 Chromium、短暫保頁減少 `page.goto`、RSS 初篩與 PSS 確認 768 MiB 回收、擋 `stylesheet`、快取移出 HDD | **閒置期 PSS 降至 ~20–30 MiB（−95%+）**；長跑 72h PSS 斜率 ≈ 0；工作期平均 PSS 預估下降 **60%–75%**（依監控目標輪詢密度）；CPU 預估顯著下降 |
| `ig-watch` | 閒置 ~142 MiB（純 Node）；抓取中 ~534 MiB | 補齊精簡 Chromium flags 停用背景更新／metrics、擴充 tmpfs 移出非認證快取 | 降低冷啟動 CPU 與 HDD 非媒體寫入；常駐無洩漏 |
| `tiktok-browser-resolver` | ~39 MiB（閒置） | 補齊 `/tmp` 與 `Cache`/`Code Cache` tmpfs | 消除 LIVE 解析器快取寫入 HDD |

> 若需將活躍期 Chromium PSS 進一步壓至 10% 以下，須進入下一階段 **#50（Browserless-first + 按需瀏覽器）**。
