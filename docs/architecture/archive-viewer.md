# 封存、追蹤關係與網頁檢視器

[返回 README](../../README.md) · [文件索引](../README.md)

Instagram、X 與 TikTok 的工作程序將媒體、貼文資訊與追蹤關係保存到 `downloads/`。本輪提供共用的唯讀關係查詢與 CSV 匯出。網頁檢視器原型保留於 `wip/archive-viewer-v1`，待後續整合。

```mermaid
flowchart LR
    Workers["Instagram、X、TikTok 工作程序"] --> Media["內容封存 downloads"]
    Workers --> Relations["關係 SQLite"]
    Relations -->|"唯讀查詢"| Csv["關係 CSV 與觀測摘要"]
```

## 官方計數與封存狀態

各平台會在既有查詢中順帶採集官方計數。Telegram 狀態頁用這些數目提供覆蓋率參考。封存完成仍由可及分頁和媒體的處理結果判定。官方回應省略欄位時，保留上一筆有效數值與它的觀測時間。

| 平台 | 可比對的內容 |
| --- | --- |
| Instagram | 官方貼文數對照已封存的主網格貼文。僅出現在 Reels 分頁的貼文分開計數，來源未能確認的舊紀錄保留為未知。 |
| X | 官方貼文數對照唯一貼文 ID，自有媒體貼文另與 Media 計數比對。純轉發單獨計數。 |
| TikTok | 作品數與公開讚好數對照各類 `ready` 數。轉發和待處理項目另外統計。 |

## 關係資料庫與變動規則

三個平台分別寫入 `downloads/relationships/{instagram,x,tiktok}.sqlite3`。共用的 [relationship_archive.py](../../shared/relationship_archive.py) 由平台工作程序執行原地遷移，查詢端以 SQLite `mode=ro` 開啟。

| 資料表 | 內容 |
| --- | --- |
| `snapshots` | 帳號、方向、觀測時間、預期人數、成員與完整度。 |
| `member_profiles` | 依成員 ID 合併的名稱、簡介、頭像、計數、建帳日期與可用旗標。 |
| `snapshot_diagnostics` | 掃描結果與錯誤分類。 |
| `checkpoint_receipts` | 以 `observation_id` 防止同一次掃描的重試重複寫入。 |
| `changes` | 新增、移除、改名與該筆變動的信心等級。 |

- `exact` 表示掃描正常結束且去重人數符合預期。`near_complete` 表示正常結束且達到覆蓋率門檻，或為符合門檻的聯集觀測。
- `capped` 代表確認觸及平台名單上限，`privacy_restricted` 代表平台明確限制清單可見度，`partial` 代表掃描中斷、出現錯誤或覆蓋不足。
- 只使用完整或接近完整的快照計算變動。完整快照之間的變動信心為 `high`。準完整快照觀測到的新增與改名可立即記錄，連續兩次合格觀測皆缺席才記錄移除，信心為 `medium`。
- 兩個方向的快照各自選取，互追為採用名單的 ID 交集。最近一次技術失敗時，查詢結果可同時提供上一次合格名單與最近一次掃描；名單受隱私限制時採用最新可見性結果。

## CSV 匯出

共用 CLI 將追蹤者與追蹤中名單匯出為 UTF-8 BOM CSV，另附每個方向的觀測時間、覆蓋率及變動摘要 JSON。CSV 依名單交集標記互追，並包含封存中的可用頭像網址。

```sh
python3 shared/relationship_export.py downloads/relationships/x.sqlite3 alice --output ./exports
```

## 網頁檢視器原型

`wip/archive-viewer-v1` 的 `demo/` 有貼文瀏覽與 Instagram／X 關係頁的原型。後續整合將使用本文件的三平台唯讀查詢與 CSV 模組，並驗證 Cloudflare Access 授權、媒體索引、頭像按需更新和快取流程。
