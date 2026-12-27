# 文件總覽（Documentation Index）

[返回 README](../README.md)

## 依使用情境導覽

```mermaid
flowchart LR
    Start["你想做什麼？"] --> Deploy["首次安裝與啟動"]
    Start --> Daily["了解選單、通知與下載"]
    Start --> Platform["設定單一平台或排障"]
    Start --> NAS["NAS 部署、備份與效能調校"]
    Start --> Dev["研究系統架構與開發測試"]

    Deploy --> R1["README.md → operations/telegram.md"]
    Daily --> R2["operations/telegram.md<br/>architecture/telegram-message-formats.md"]
    Platform --> R3["operations/instagram.md<br/>operations/x.md<br/>operations/tiktok.md + tiktok-catalog.md"]
    NAS --> R4["operations/nas.md<br/>operations/archive-export.md<br/>performance/nas-tuning.md"]
    Dev --> R5["architecture/overview.md<br/>architecture/archive-viewer.md"]
```

---

## 系統架構與介面（`docs/architecture/`）

| 文件 | 說明 |
| --- | --- |
| [SQLite 切換與回滾](operations/sqlite-state.md) | X 與 Telegram 狀態匯入、匯出、異常復原與驗收 |
| [ADR 001　X 與 Telegram 狀態增量寫入](architecture/adr-001-incremental-state.md) | SQLite WAL 基準、單一寫入者、遷移及回滾條件（#36–38） |
| [專案架構與完整細節圖表](architecture/overview.md) | 全專案運作原理全景圖、Compose 疊加、容器網路與儲存拓撲、Telegram IPC 隔離配送、各平台模組管線與 CI 結構 |
| [全平台 Telegram 內容通知格式總覽](architecture/telegram-message-formats.md) | Instagram、X、TikTok 自動與手動下載 Telegram 通知格式、長文補發與媒體顯示比例規範 |
| [封存、追蹤關係與網頁檢視器](architecture/archive-viewer.md) | 三平台封存與關係快照、監控狀態、Viewer v2 API 與 NAS 部署 |

## 平台整合與日常維運（`docs/operations/`）

| 文件 | 說明 |
| --- | --- |
| [Telegram 控制面與 Local Bot API](operations/telegram.md) | 私人選單、白名單授權、多使用者收據、告警與恢復清理、不確定傳送保護、相簿封存檔配送與 400 診斷、Local Bot API 遷移與看門狗備援 |
| [Instagram 操作與封存細節](operations/instagram.md) | 封存目錄與舊版遷移、網路唯讀防護、手動下載與 DASH 合併、`checkpoint_required` 處理與追蹤關係 |
| [X／Twitter 整合](operations/x.md) | FxTwitter／twscrape 雙引擎、缺口補抓決策、帳號池建立與故障恢復、圖片 ALT 擷取、歷史回補、媒體配送重試與故障排除 |
| [TikTok 整合](operations/tiktok.md) | 共用 VPN、LIVE 錄影、Catalog 內容與追蹤關係、人工登入、`archive_links.py` 與 `rotate_recording.py` |
| [TikTok Catalog 可靠性與排障](operations/tiktok-catalog.md) | 匿名／登入雙 Context 隔離、Profile 排他鎖、SQLite 保護、NAS 無中斷套用、關係掃描退避與每日上限、空本文決策樹與備援來源 |
| [封存匯出](operations/archive-export.md) | ZIP64 打包、24 小時 HTTPS 下載生命週期、Cloudflare Tunnel 安全隔離部署與常見排障 |
| [NAS 執行環境與維運](operations/nas.md) | 看門狗遷移與告警門檻、開機自動恢復、快速疊層部署 SOP、Docker named volumes 與 SQLite 備份還原、CPU CFS 與搬遷排障 |

## 效能與 I/O 調校（`docs/performance/`）

| 文件 | 說明 |
| --- | --- |
| [媒體處理與快取驗證（#43）](performance/media-reuse.md) | 串流下載、硬連結重用、合成媒體驗證與限制 |
| [NAS 效能架構、I/O 調校與量測](performance/nas-tuning.md) | 非同步寫入、I/O 背壓狀態機與門檻、Chromium tmpfs 快取分層、VPN healthcheck 與量測指令 |
| [#35 合併寫入與當機復原](performance/persistence-barriers.md) | X 恢復通知、Telegram 與手動配送收據、補寫失敗和當機測試 |
| [Issue #24 效能優化目標與量測口徑](performance/optimization-targets.md) | Committed／Stretch 分級目標、四層報告口徑、等價工作負載定義與不可壓縮成本清單 |
| [NAS 24 小時優化前效能基線報告（2026-12）](performance/baseline-2026-12.md) | DS224+ 25.45 小時實機採樣結果、各容器 CPU／RAM 排行、磁碟與 Swap 數據及優化 Gate 結論 |
| [狀態檔盤點與寫入儀表化（T03 / #30）](performance/state-inventory.md) | 全系統狀態檔高頻小變更 vs 低頻設定盤點、`writeSnapshot`／`atomic()` 匿名寫入儀表規格與 NAS 24h 量測表 |
| [Chromium 記憶體、洩漏與磁碟快取剖析報告（T14 / #41）](performance/chromium-profile.md) | `tiktok-catalog` 與 `ig-watch` 子程序 PSS／CPU 實測拆解、CDP／匿名 context 洩漏稽核、快取移出 HDD 規劃與可回收量估計 |
| [NAS 效能分階段量測與回滾手冊（#46）](performance/rollout-runbook.md) | T19 分階段 24h／72h 部署順序、#45 壓測與故障注入結果、零重複／零遺失對帳、停損條件與開關／映像／SQLite→JSON 回滾程序（待實測） |
| [Issue #24 最終效能對照報告範本（#47）](performance/report-issue-24.md) | T20 四層分開效能對照（Algorithm／Worker／End-to-end／Whole-system）、未達標項與不可壓縮成本報告範本（待實測填入） |
| [瀏覽器效能彙總工具（#53、#60）](../scripts/analyze-browserless.py) | `python3 scripts/analyze-browserless.py --docker {容器樣本} --pss {程序樣本}` 分開讀取兩個 JSONL 時間窗。可只指定一項，檔名使用 `-` 時從標準輸入讀取。 |
| [IG 與 TikTok HTTP 擷取試行（#50）](performance/browserless-trial.md) | 單一目標、身分隔離、回退、量測與停用條件 |

## 歷史變更歸檔

- [歷史變更紀錄（2026-11 及以前）](changelog-archive-2026-11.md)（最新紀錄見 [CHANGELOG.md](../CHANGELOG.md)）
