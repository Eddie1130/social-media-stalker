# Offline Benchmark Suite／離線效能基準測試套件

> 對應 Epic #24 工單 T01（#28）；所有測試資料皆為合成匿名資料（`alice`～`judy`），不讀取正式環境狀態或呼叫任何外部 API。

## 執行方式

```bash
# 執行全部基準測試（每組獨立子程序執行 3 次取中位數）
npm run bench

# 僅執行 X Pending 排程測試並指定佇列規模
node bench/run-bench.mjs --suite=x-pending --sizes=100,1000,10000,50000 --runs=3

# 輸出 JSON 結果以便前後比較（bench/results/ 已列入 .gitignore）
node bench/run-bench.mjs --out=bench/results/before.json
node bench/run-bench.mjs --out=bench/results/after.json
node bench/compare.mjs bench/results/before.json bench/results/after.json
```

## 涵蓋套件

- `x-pending`：比較 `legacy`（全量排序）與 `indexed`（持續維護優先佇列，T04）在各規模下的 wall time、CPU time、peak RSS 與輸出 checksum 一致性。
- `state-store`：量測 `AtomicStateStore.transact()` 在 `64 KiB`、`512 KiB`、`2 MiB` 狀態下的序列化、複製與寫入成本（T07）。
- `tiktok-scan`：比較四 lane 各自掃描事件目錄與單次統一掃描（T12）的磁碟讀取次數與 CPU 成本。
- `x-persist`：量測 `x-watch.persist()`（`atomic()` + `syncDirectory()`）在 `1,000`、`10,000` 筆 pending 狀態下的寫入位元組、CPU 與 event loop 延遲。
- `ingest-personal`：量測 `ingestPersonalEvents()` 批次讀取、寫入與刪除個人事件檔的吞吐與 CPU 成本。
