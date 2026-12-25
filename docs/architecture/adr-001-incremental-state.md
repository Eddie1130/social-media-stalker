# ADR 001　X 與 Telegram 狀態增量寫入（#36）

2026-12-24 · **採用可選 SQLite 後端，正式環境仍預設 JSON。** 當資料量達一萬筆，兩條路徑只更新一筆時，WAL 增量都低於 JSON 重寫量的 5%。一千筆時兩者都未達標。NAS 寫入量未全面達標，暫不自動切換。詳見[切換與回滾](../operations/sqlite-state.md)。

## 基準

在專案根目錄執行 [`node bench/incremental-state.mjs`](../../bench/incremental-state.mjs)。本次環境為 macOS arm64、Node 22.20.0、SQLite 3.50.4，使用 #37、#38 的實際持久化後端。使用暫存目錄與合成資料，無網路、媒體或正式狀態存取。

| 工作負載 | 初始筆數 | JSON p50 / p95（ms） | SQLite p50 / p95（ms） | JSON 總 bytes | WAL 新增 bytes | 減量 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| X pending | 1,000 | 9.913 / 10.056 | 0.085 / 0.195 | 4,044,720 | 688,072 | 82.99% |
| X pending | 10,000 | 12.796 / 14.069 | 0.071 / 0.119 | 40,494,720 | 675,712 | 98.33% |
| X pending | 100,000 | 30.006 / 31.992 | 0.057 / 0.101 | 407,694,720 | 675,712 | 99.83% |
| IG 個人配送 seen | 1,000 | 4.952 / 5.271 | 0.075 / 0.112 | 1,097,025 | 296,672 | 72.96% |
| IG 個人配送 seen | 10,000 | 8.133 / 14.836 | 0.056 / 0.097 | 11,087,490 | 362,592 | 96.73% |
| IG 個人配送 seen | 100,000 | 37.028 / 38.798 | 0.046 / 0.071 | 113,687,955 | 387,312 | 99.66% |

每格來自一次執行的 30 次獨立提交。排除初始匯入與無變更輪詢。X 每次更改一筆重試時間、嘗試時間與次數，含兩個排程索引。配送每次新增一筆收據。JSON 呼叫現行 XWatcher 與 PersonalDelivery 的 persist，保留序列化、同步與更名成本。SQLite 以預編譯語句在寫入交易內提交，包含變更追蹤成本，不含啟動重建。

僅基準測試在匯入後清空 WAL 並停用自動 checkpoint，以便統計 WAL 檔案增量。JSON 加總每次快照大小。兩者都未計入檔案系統中繼資料、裝置快取與寫入放大，亦未計入 WAL 回寫主檔。NAS 驗收須用相同事件回放、相同時間窗，涵蓋 checkpoint，分別統計 X 非媒體與配送狀態實際寫入量，並比較佇列進度、錯誤與 lastSuccess。

## NAS 實測

在 NAS 的 Linux x64、Node 22.23.5、SQLite 3.54.1 上，隔離容器使用合成資料與資料卷上的暫存目錄。下表為同一輪的 /proc/self/io 中 write_bytes 增量，SQLite 包含最後一次 FULL checkpoint。這是 Linux 歸給該程序的寫入量，會受檔案系統及同時運作的負載影響，無法直接換算硬碟實體寫入或整個正式服務的節省量。

| 工作負載 | 初始筆數 | JSON bytes | SQLite bytes | 減量 |
| --- | ---: | ---: | ---: | ---: |
| X pending | 1,000 | 33,726,464 | 11,100,160 | 67.09% |
| X pending | 10,000 | 69,894,144 | 13,139,968 | 81.20% |
| X pending | 100,000 | 441,389,056 | 16,662,528 | 96.22% |
| IG 個人配送 seen | 1,000 | 12,800,000 | 14,217,216 | 增加 11.07% |
| IG 個人配送 seen | 10,000 | 24,420,352 | 14,942,208 | 38.81% |
| IG 個人配送 seen | 100,000 | 125,599,744 | 15,294,464 | 87.82% |

一千筆配送的另一輪量測也出現約 24% 增幅。小型狀態下，WAL 同步與 checkpoint 的成本足以抵銷縮小寫入範圍的收益。保留 FULL 和送出前的持久化保證。後續可針對非送出邊界的更新合併交易，另測實際事件分布下的寫入量。

在無網路的唯讀容器中，以唯讀方式掛載五份來源 JSON，在獨立記憶體檔案系統建立測試庫。X 與四份配送狀態匯入後再匯出均逐欄相符。初次測試缺少可寫暫存目錄時發生 SQLite 錯誤，採用 temp_store=MEMORY 後，在同樣無可寫 /tmp 的條件下通過。另以 SIGKILL 測試匯入中斷、送出前後與收據提交後的重啟行為，未使用正式 Bot 傳送測試訊息。

## 驅動與耐久性

- 採 [node:sqlite](https://nodejs.org/download/release/v24.22.2/docs/api/sqlite.html) 的 DatabaseSync。Node 22.5 引入，22.13 起免實驗旗標，22.20 實測仍有實驗性警告。兩個 Dockerfile 都追蹤 node:22-bookworm-slim，NAS 兩個服務皆實測為 22.23.5。僅在選用 SQLite 時載入並檢查版本及 API，無支援就中止。JSON 路徑維持原 Node 要求。better-sqlite3 需匹配 Node ABI、平台與架構的原生模組，linux/amd64 缺預建檔時還需編譯工具鏈，暫不引入。
- 每個寫入連線設定並讀回 WAL 與 synchronous=FULL。依 [SQLite 同步規格](https://sqlite.org/pragma.html#pragma_synchronous)，FULL 每次提交多一次 WAL 同步，NORMAL 多數提交零同步，主要在 checkpoint 同步，斷電可能遺失已確認收據。現行 atomic 每次同步暫存檔再更名，X 額外同步目錄。保留這些 JSON 保證，SQLite 不用 NORMAL。實際同步系統呼叫數依 VFS 而異。
- 正式保留自動 checkpoint，避免長讀交易。viewer、export、status 如需直接查庫只用 mode=ro 或 readOnly，確保 [WAL 共用檔可讀](https://sqlite.org/wal.html#read_only_databases)。備份用 online backup，關閉來源後檢查副本。不可單拷主檔。

## 單一寫入者與遷移契約

1. #37 由 x-watch 獨寫 `data/watch/x/worker.sqlite`。保留現有排程器與 heap，持久化帳號及 pending 插入順序以保留同分排序。pending 以 (name,key) 為主鍵，保存 lane、at、last_attempt、retry_at、recipients_json、event_ref、attempts 及其餘欄位，建立 (lane,retry_at)、(lane,last_attempt,at) 索引。另存 seen、history_jobs、依序排列的 history_archive_keys 和其餘 v2 狀態。先同步不可變事件，再提交引用，回收時須保護保留的 JSON 引用。
2. #38 由 stalker-telegram 的 delivery 子程序獨寫 `data/control/delivery.sqlite`。父程序與 --once 不可同時開寫。分隔 delivery.json、manual-delivery.json、x-delivery.json、tiktok/x-delivery.json 四個來源的鍵空間。seen 用主鍵查詢，送出前先提交 inflight，成功後同一交易記錄收據與進度並清除 inflight。重啟時殘留 inflight 轉 uncertain，禁止自動重送。仍可能需要人工確認 Telegram 是否收到。
3. 各庫及 WAL、SHM、匯出暫存檔與原狀態留在同一掛載點。沿用 atomic-state-store 的交易序列與錯誤封鎖原則，明確記錄變更鍵，避免每次掃描整份狀態。開關分別為 `STATE_BACKEND_X` 和 `STATE_BACKEND_DELIVERY`，預設 json。
4. 停止對應寫入者，先備份並依原規則驗證 JSON、.required 和事件引用。首次匯入在同一交易寫入所有資料、schema 版本與完成標記，未提交可重試。已完成不得再次匯入舊 JSON。完成後以外部必要標記防止遺失資料庫時誤建空庫。啟動驗證 quick_check、版本與必要表，任何損壞均停機，禁止自動回退。
5. 回滾先停寫，從唯讀一致快照匯出最新 JSON 到獨立目錄，驗證 v2 與四份配送狀態、收據和引用。保留原 JSON，逐檔同步與原子更名，全組驗證完成才切回 json 並重啟。再次切換須以最新 JSON 重新遷移到新庫，禁止沿用過期標記。
6. 上線前以相同輸入比對 X 選取、事件、重啟順序與匯出結果。配送用 mock 在請求前後與收據提交前後注入 SIGKILL，驗證重啟後無重送。兩者都需測試匯入中斷、重跑、缺檔、損庫與回滾。
