# NAS 效能分階段量測與回滾手冊（#46）

> **文件狀態**：離線維護手冊（對應 [工單 #46](https://github.com/Eddie1130/social-media-stalker/issues/46)／Epic #24 T19），**尚待實測與驗收**。
> 本文件僅供日後核准的維護窗口使用。現有基線量測期間維持原採樣、負載、設定與服務，**不得插入測試、重啟或切換**。各階段實測證據與前後對照請填入[四層效能報告（#47）](report-issue-24.md)。

---

## 1. 開始前檢查清單（Pre-flight Gate）

在放行任何一個階段前，必須逐項確認以下條件；**任一前置證據不足時立即暫停，不得推進**：

1. **離線驗證與壓力 Gate（#45）**：
   - 確認候選 SHA 已通過 [#45](https://github.com/Eddie1130/social-media-stalker/issues/45) 的完整離線測試與 CI，且可於本機重跑：
     - `npm test`（語法檢查＋`test/node/*.test.mjs`）
     - `npm run test:python`（`test/python/`）
     - `npm run test:export`（`test/runtime/runtime_export.py`）
     - `./igctl preflight` 與 `./igctl config --quiet`
     - 單獨執行 `node bench/pending-stress.mjs`，避免其他測試干擾計時。
   - 2026-12-24 本機離線整合結果（Node 22.20.0）
     - XPendingIndex 合成負載維持 100,000 筆待辦，8,000 批共選取 400,000 次。事件迴圈延遲 p99 為 3.47 ms，最大 111.80 ms，初次重建耗時 110.90 ms。此數據不涵蓋 NAS 或網路配送。
     - `npm test` 涵蓋 12 項寫入失敗（開檔、部分寫入、同步、替換各注入 ENOSPC／EIO／EROFS），以及 X 恢復通知、X 與 Telegram 個人配送共 8 個檔案替換點前後的 16 項 SIGKILL 測試。重啟時隔離送達結果不明的收據。仍須另驗斷電耐久性及真實送達。
     - 個人通知以輪詢為對照，正常監看、漏通知及監看失效後降級的順序與去重結果相同。實機 inotify、跨平台配送與後續 SQLite 遷移仍待驗收。
   - 核對 100k pending 的 event loop `p99 < 50 ms`、故障注入（crash／強制終止恢復）及適用的遷移往返測試。
2. **基線保護與現場狀態盤點**：
   - 等現行基線觀測窗口完整結束後，才開始進入階段部署。
   - 逐階段記錄：**前版 SHA**、**候選 SHA**、**受影響服務**、**實際生效的非機密開關**、**映像 ID／digest** 與**可回退的本機 tag**。
   - 確認目前**沒有進行中的 TikTok LIVE 錄影或大型媒體上傳**。
   - 依[維運 SOP 第二、三節](../operations/nas.md)確認備份（含 `downloads/`、`data/`、`.env*`、named volumes 與 SQLite online backup）、跨容器單一寫入者邊界，以及前版程式讀取現行狀態的能力。
   - **去識別化鐵律**：不得把憑證、真實帳號、Cookie、私人網域、原始事件或帶簽章 CDN 網址寫入任何報告或紀錄。
3. **版本隔離與 Git 同步**：
   - 核對本機與 NAS 的 `HEAD` 與 `git status --short`。只有在工作目錄乾淨且可快轉至該階段指定版本時，才使用 `git pull --ff-only`；**禁止** `git reset --hard`、`git clean` 或覆蓋未知修改。
   - 若主線已包含其他無法隔離的變更，先停下準備可獨立回退的版本，**不把混合變更歸功於單一階段**。
4. **映像回退 Tag 與安全邊界保護**：
   - 在疊層或重建映像前，先為該階段受影響的現行映像建立日期化本機回退 tag（範例）：
     ```bash
     docker images --digests --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Digest}}'
     # 先將 IMAGE_ID 設為執行中容器的映像 ID，ROLLBACK_TAG 設為全新回退標籤
     docker tag "${IMAGE_ID:?}" "${ROLLBACK_TAG:?}"
     ```
   - 按[部署矩陣](../../AGENTS.md)執行 `./igctl preflight` 與 `./igctl config --quiet`，**只套用該階段受影響服務**，並核對容器實際載入的程式版本（bind mount 程式須確認程序已重新載入）。
   - 保留所有既有安全與架構不變量：登入狀態、匿名／登入雙 Context 隔離、IG 唯讀 guard、Telegram 白名單、`DeliveryBroker` 子程序隔離、VPN 與 `.catalog-owner.lock` 鎖。
   - **共享 `tiktok-vpn` network namespace 的服務（`tiktok-browser-resolver`、`tiktok-watch`、`tiktok-catalog`、`x-watch` 與手動 profile `tiktok-login`）皆須連同 `tiktok-vpn` 管理**，禁止對其中任一服務執行 `./igctl up --no-deps`。若 `tiktok-vpn` 需重建，先停止本階段、確認無 LIVE 錄影／上傳與 `tiktok-login` 執行，再依序一併重建全部共享常駐服務（避免 `tiktok-browser-resolver` 殘留於舊 VPN namespace 而失效）：
     ```bash
     ./igctl up -d --no-build --force-recreate tiktok-vpn tiktok-browser-resolver tiktok-watch tiktok-catalog x-watch
     ```

---

## 2. 標準 24 小時量測程序（Before / After Protocol）

為符合 [Issue #24 效能優化目標與量測口徑](optimization-targets.md)，每個階段皆須在相同硬體（Synology DS224+）與等價工作負載下，保留前後各至少 **24 小時**觀測窗口（Stage F `#42` 另須 **72 小時** PSS 斜率觀測）：

1. **唯讀匿名系統與容器採樣**（詳見 [NAS 效能架構、I/O 調校與量測](nas-tuning.md)）：
   ```bash
   # 24h 容器與全系統唯讀採樣（於 NAS 專案根目錄執行，須帶 --root "$PWD" 以覆蓋預設 /app；每筆完成後等待 60 秒，共 1,440 筆）
   mkdir -p logs &&
     window=$(mktemp -d logs/perf.XXXXXXXX) &&
     python3 scripts/collect-nas-performance.py --root "$PWD" --interval 60 --samples 1440 --docker --system --output "$window/samples.jsonl"

   # 必要時補做短時磁碟與程序 I/O 剖析（唯讀、需 root 讀取 /proc 與 Docker metadata；依 --interval 秒數與 --samples 次數控制時長，預設 10s × 6）
   sudo python3 scripts/measure-nas-io.py --interval 10 --samples 60
   ```
   > 採樣器會附加寫入，每個窗口使用獨立新目錄並記錄路徑。依首末筆 `at` 時間戳核實跨度，分列總筆數、各指標有效筆數及缺樣原因。基線報告的 1,417 筆僅代表報告所取區間，若改採完整檔案須重新統計。該報告的 Catalog 健康檔全數讀取失敗，須另核對容器內 `/app/state/tiktok/catalog/health.json`，不得將缺樣視為正常。
   >
   > 採樣器未收集 PSS。Stage F 另須定期依容器列舉程序，讀取各 PID 的 `/proc/{pid}/smaps_rollup`（不支援時加總 `smaps` 的 `Pss:`），依容器加總並記錄時間、權限錯誤及程序退出造成的缺樣。Docker 記憶體數值不能代替 PSS。
   >
   > **權限與路徑備註**：`collect-nas-performance.py` 預設 `--root /app`（容器內路徑），於 NAS 主機執行時必須指定 `--root "$PWD"`（指向含 `data/watch` 與 `data/control` 的專案目錄）；若主機一般帳號讀取健康檔遇 `readError` 且僅需服務健康摘要，可改採 [nas-tuning.md](nas-tuning.md) §4.2 的無網路唯讀容器掛載方式（傳入 `--root /`）。`measure-nas-io.py` 不支援 `--duration`，僅透過 `--interval` 與 `--samples`（均須 `≥ 1`）控制總採樣區間。
2. **業務健康指標核對（不可只看 Docker `healthy`）**：
   - 各串流 `lastSuccess` 是否按既定排程推進（IG、X、TikTok LIVE／Catalog、Telegram、Export／Viewer）。
   - 錯誤分類與計數（`catalog_errors`、`error-monitor`、無新增未知錯誤或 `parse_contract` 暴增）。
   - 佇列進出與最老待辦年齡（`pendingTotal`、`retry`、`inflight`、`uncertain`）。
   - 去識別化日誌核對（確認無 OOM、無 `EROFS`、無鎖衝突、無憑證外洩）。
3. **等價負載標註**：
   - 按[等價工作負載](optimization-targets.md)八種情境（Idle、Normal monitoring、Historical backfill、Large pending queues、Concurrent media downloads、Telegram delivery backlog、TikTok LIVE recording、Worker restart）記錄該窗口涵蓋範圍、缺樣時段、計畫外重啟與跨窗待辦；未涵蓋的情境明確標為「待補」。

---

## 3. 分階段部署順序與驗收矩陣（Stage A – G）

依下表順序逐步放行。**每步獨立 24 小時觀測、可單獨回滾**。下表所列為工單驗收條件，**所有實測結果均為待測（`TBD`）**。Feature Flag 只涵蓋指定功能，其餘程式碼與映像維持對應版本。

> 只更新 bind mount 內容時，`up -d --no-build` 可能沿用原程序。若程序未重載，確認無進行中工作後以 `./igctl restart` 指定受影響服務，並核對啟動時間與健康指標。若 Compose 設定或環境變數有變，須以 `up` 套用並核實容器已重建。回退時同樣適用。
>
> **開關狀態區分**：
> - **現行已存在開關**（已在 `.env.example`／`.env.tiktok.example` 定義）：`X_SCHEDULER`、`X_EVENT_DRIVEN`、`TELEGRAM_DISPATCHER`、`CHROMIUM_IDLE_RELEASE_SECONDS`、`TIKTOK_CATALOG_PAGE_IDLE_SECONDS`、`TIKTOK_CATALOG_BROWSER_MAX_RSS_MB`、`TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT`、`TIKTOK_CATALOG_BLOCK_STYLESHEET`。
> - **工單規劃開關**（尚待 #36–#38 實作與驗證，**驗證前禁止切換**）：`STATE_BACKEND_X`、`STATE_BACKEND_DELIVERY`。

| 階段 | 對應工單 | 受影響服務與套用方式 | 核對項目（驗收條件，結果待測） | 獨立回退途徑 |
| --- | --- | --- | --- | --- |
| **A** | T07 (#34)／T08 (#35) | `x-watch`、`stalker-telegram`、`ig-watch`、`social-media-stalker-watchdog`（bind mount：`up -d --no-build`） | 1 MiB `transact()` CPU 降 ≥60%，clone 隔離維持。24h X 狀態成功替換次數降 ≥80%，各 write-ahead barrier 前後強制終止無重複通知或資料遺失 | 切回相容前版程式與映像，保留最新收據 |
| **B** | T04 (#31)／T05 (#32) | `x-watch`（bind mount：`up -d --no-build`＋開關 `X_SCHEDULER=indexed`） | 隨機 10k 操作選取序列與 `legacy` 完全一致。50k pending × 200 輪耗時與 CPU 加速均 ≥50×，峰值 RSS 降 ≥50%。10k history jobs 的 cycle 非網路 CPU 降 ≥80% | #31 切回 `X_SCHEDULER=legacy`；#32 另退回前版程式 |
| **C** | T06 (#33) | `x-watch`（bind mount：`up -d --no-build`＋開關 `X_EVENT_DRIVEN=1`） | 假時鐘空閒 1h 喚醒數 ≤ 到期事件數 + 60。積壓 mock 封存吞吐提升，CDN 請求／分 ≤ 舊上限，即時通知 p95 不劣化 | 切回 `X_EVENT_DRIVEN=0` 並重載 `x-watch` |
| **D** | T12 (#39)／T13 (#40) | `stalker-telegram`（bind mount：`up -d --no-build`＋開關 `TELEGRAM_DISPATCHER=unified`） | 每事件讀取解析 1 次，影片上傳中 Story p95 不劣化。閒置掃描次數降 ≥90%，模擬 `fs.watch` 失效仍 100% 送達 | #39 切回 `TELEGRAM_DISPATCHER=lanes`；#40 另驗證輪詢降級或退版 |
| **E** | T10 (#37)／T11 (#38) | `x-watch`、`stalker-telegram`（須先通過 **#36 Go Gate**，依最終實作套用） | 等 #36 Go。X 選取與事件等價，NAS 非媒體寫入降 ≥95%。配送狀態寫入降 ≥95%，強制終止後無重送且保留 `uncertain` | 先驗證第 5.3 節 SQLite → JSON 匯出工具再切換。若 #36 為 No-Go，附決策紀錄並標記本階段「不適用」 |
| **F** | T15 (#42) | `tiktok-catalog`（快速疊層 `COPY`＋連同 `tiktok-vpn` 檢查）、`ig-watch`、`tiktok-browser-resolver`（Compose tmpfs 掛載） | 另需 **72h** 觀測：PSS 斜率 ≈ 0、平均 PSS 降 ≥70%、同期擷取數一致、`guard-selftest` 與 catalog 測試通過 | 退回前版相容程式、映像 tag 與掛載設定，**保留所有登入資料與 named volumes** |
| **G** | T16 (#43)／T17 (#44) | 媒體處理相關容器與（視評估結果）`tiktok-browser-resolver`（依實際變更套用） | 同媒體 `ffprobe` 僅 1 次，大檔峰值 RSS 不隨檔案大小增加，hash 與串流參數一致。比較常駐與按需 24h 成本並附評估；若實作按需路徑須通過 Python 測試 | 按實際變更退回前版程式／映像，保留媒體檔、hard link 與索引 |

> **工單細項核對備註**：
> - **#35 路徑對照**：實作以 [XWatcher](../../src/x/x-watch.mjs) 的 `x/worker.json` 為準（工單文字寫作 `x/state.json`）；統計狀態替換次數時須分開計算 payload、事件與目錄同步。
> - **#42 斜率判定**：工單未明訂「PSS 斜率 ≈ 0」的數值容差；實測時須記錄實際斜率（`MiB/h`）、72 小時取樣範圍、回歸擬合方式與最終判定依據。

---

## 4. 對帳口徑與停損條件（Reconciliation & Abort Criteria）

### 4.1 零重複、零遺失對帳原則

- 在受控環境內依**事件 ID、收件對象與預期配送單位**核對來源事件、封存成果、配送收據與待辦佇列。
- 明確分開計算：合法分段（如超過 1024 字元之長文切分）、重試、跨窗完成與額外成功配送。公開／專案報告只保留匿名彙總計數。
- 缺少收據或遠端傳送結果不明時，一律保留於 `uncertain` 供人工查核，**禁止盲目重送**。
- 每個階段皆須證明**重複通知 = 0**、**資料遺失 = 0**；尚有未決 `uncertain` 或未解釋差異時不得算通過。

### 4.2 立即停損條件（任一觸發即停止放行並保留現場）

- 出現任何確認的重複通知或封存資料遺失。
- 出現登入失效、匿名／登入 Context 串流污染、IG 唯讀 guard 異常或白名單權限異常。
- 任一核心串流停滯超過排程週期且無法自癒，或佇列只進不出、最老待辦持續老化。
- 容器觸發 OOM、Swap 較基線持續惡化、tmpfs 滿載或出現 `EROFS`／SQLite 鎖損壞徵兆。
- 無法確認前版與現行狀態相容性時，**先暫停受影響的單一寫入者，切勿覆寫現行資料**。
- 若僅是觀測證據不足（例如缺樣或無對等負載），則**先補證，不推進下一階段**。

---

## 5. 回滾作業手冊（Rollback Procedures）

> **絕對禁止事項**：不得透過 `git reset --hard`、`git clean`、刪除 named volumes（禁止 `./igctl down -v`）、回放舊收據或直接 `cp` 運行中的 SQLite 主檔進行回滾。

### 5.1 路徑一：Feature Flag 切回（適用 Stage B／C／D／部分 F）

1. 核對該階段啟用前的原有效值，並檢查 `.env` 與 `.env.tiktok` 是否存在同名變數覆寫（Compose 變數替換以 `.env` 傳入 `environment:` 為準）。
2. 將目標開關切回前值（例如 `X_SCHEDULER=legacy`、`X_EVENT_DRIVEN=0`、`TELEGRAM_DISPATCHER=lanes`）。
3. 確認無 LIVE 錄影／上傳後，執行 `./igctl preflight && ./igctl config --quiet`，僅重載受影響服務（`./igctl up -d --no-build <service>`）。
4. 檢查容器環境變數與健康檔，確認實際生效開關已切回。

### 5.2 路徑二：映像回退 Tag 與 Bind Mount 程式回退（適用無完整開關或疊層映像變更）

1. 核對第 1 節記錄的前版 SHA、映像 ID／digest 與本機回退 tag（`<service-image>:pre-stage-<X>-<YYYYMMDD>`）。
2. 若涉及映像回退，確認回退 tag 指向正確的 Image ID，並還原該服務的映像參照（例如重新 tag 回部署目標名或以 Compose 指定前版映像）。
3. 若涉及 bind mount 程式碼（`src/`、`export_service/`），以乾淨安全的方式切換至記錄的相容前版 commit（不破壞未追蹤資料與既有本機設定），確認程式碼與映像版本匹配。
4. 確認無 LIVE 錄影／上傳，執行 `./igctl preflight && ./igctl config --quiet` 後套用受影響服務（涉及任一共享 `tiktok-vpn` namespace 之服務皆不可使用 `--no-deps`；若重建 `tiktok-vpn`，須連同 `tiktok-browser-resolver`、`tiktok-watch`、`tiktok-catalog`、`x-watch` 一併重建，詳見第 1 節）。
5. 核對執行中容器的 Image ID、程式雜湊與生效開關。

### 5.3 路徑三：SQLite → JSON 狀態匯出與降級（待 #36–#38 提供並驗證工具）

> **警示**：`STATE_BACKEND_X=json` 與 `STATE_BACKEND_DELIVERY=json` 目前僅為工單規劃值；**在對應匯出工具與開關尚未於離線測試完整驗證前，禁止進入 Stage E 或執行切換**。

1. **停止唯一寫入者**：停止對應服務（`x-watch` 或 `stalker-telegram`），確認程序已完全退出、無殘留寫入鎖。
2. **保留現場備份**：使用 SQLite online `backup()` 保留當前資料庫完整快照，並完整保留原 JSON 檔案（不覆蓋）。**嚴禁直接 `cp` 運行中的 `.sqlite3` 主檔而遺漏 `-wal`／`-shm`**。
3. **同分割區匯出與往返驗證**：從最新一致快照匯出至同分割區暫存檔（避免跨掛載點 `EXDEV`），逐項核對檔案完整性、筆數、鍵值、`pending`、`retry`、`seen`、`inflight`、`uncertain` 與收據的往返等價性。
4. **授權寫入者原子替換**：確認往返等價無誤後，由授權寫入者以原子 `rename` 替換目標 JSON 狀態檔。
5. **切換開關並啟動**：依實作將 `STATE_BACKEND_X=json` 或 `STATE_BACKEND_DELIVERY=json` 設回 `json`，經 `./igctl preflight` 後啟動服務並驗證。

### 5.4 回退後驗證與現場封存

回退完成後必須逐項確認：
- [ ] 執行中程式版本、映像 ID 與非機密開關與目標回退點完全一致。
- [ ] 登入狀態與匿名／登入隔離維持完整。
- [ ] 各受影響串流皆完成至少一輪 `lastSuccess` 推進。
- [ ] 錯誤分類、佇列進度與零重複／零遺失對帳無新增異常。
- [ ] 記錄回退原因、恢復耗時（MTTR）與未決差異；**保留失敗窗口的原始觀測檔，重新量測必須另開新窗口**。

---

## 6. 分階段執行紀錄範本（維護窗口填寫，全佔位符）

每個階段實際執行時複製以下區塊並填入實測紀錄（**禁止填入未經實測的推測值**）：

```markdown
### Stage {A|B|C|D|E|F|G}（工單 {#XX}）

- **執行日期（UTC+8）**：TBD
- **前版 SHA / 候選 SHA**：`{prev_sha}` → `{candidate_sha}`
- **受影響服務**：`{services}`
- **回退映像 Tag 與 Image ID**：`{image}:pre-stage-{X}-{YYYYMMDD}` (`{image_id}`)
- **變更的非機密開關**：`{FLAG=before -> after}`
- **前置檢查**：#45 離線測試 `[ ]`｜無 LIVE 錄影／上傳 `[ ]`｜備份完成 `[ ]`｜`preflight` 通過 `[ ]`
- **Before 窗口**：`{start}` → `{end}`（樣本數 `TBD`，來源檔案 `{before_file}`）
- **After 窗口**：`{start}` → `{end}`（樣本數 `TBD`，來源檔案 `{after_file}`）
- **業務指標核對**：`lastSuccess` 正常 `[ ]`｜錯誤分類無惡化 `[ ]`｜重複通知數 `TBD`｜資料遺失數 `TBD`｜未決 `uncertain` `TBD`
- **是否觸發回滾**：`否 / 是（原因：TBD，MTTR：TBD）`
- **階段結論**：`Pending / Go / No-Go / Not Applicable`（摘要填入 `report-issue-24.md`）
```
