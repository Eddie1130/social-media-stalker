# Documentation Index / 文件總覽

[返回 README](../README.md)

## Architecture / 系統架構與介面 (`docs/architecture/`)

| 文件 | 說明 |
| --- | --- |
| [專案架構與完整細節圖表](architecture/overview.md) | Compose 疊加、容器網路與儲存拓撲、Telegram IPC 隔離配送、各平台模組管線與 CI 結構 |
| [全平台 Telegram 內容通知格式總覽](architecture/telegram-message-formats.md) | Instagram、X、TikTok 自動與手動下載 Telegram 通知格式、長文補發與媒體比例規範 |
| [封存、追蹤關係與網頁檢視器](architecture/archive-viewer.md) | 唯讀封存檢視器與追蹤關係 SQLite 架構、API、即時補查流程及待改善審查項目 |

## Operations / 平台整合與日常維運 (`docs/operations/`)

| 文件 | 說明 |
| --- | --- |
| [NAS 執行環境與維運](operations/nas.md) | NAS 開機恢復、Compose 專案名、CPU CFS 相容設定、搬遷排障與 Telegram 按鈕延遲說明 |
| [Instagram 操作與封存細節](operations/instagram.md) | 完整封存規則、舊版遷移、私人選單、手動下載與傳送狀態 |
| [X／Twitter 整合](operations/x.md) | 啟用設定、twscrape 帳號池、歷史回補與故障恢復 |
| [TikTok 整合](operations/tiktok.md) | TikTok LIVE、VPN、cookies、Local Bot API 遷移與基本 catalog 行為 |
| [TikTok Catalog 可靠性與排障](operations/tiktok-catalog.md) | Profile 排他鎖、SQLite 保護、NAS 無中斷套用、空本文排障與替代來源對照 |
| [封存匯出](operations/archive-export.md) | ZIP64 打包、24 小時 HTTPS 下載連結、Cloudflare Tunnel 與 Mac／NAS 部署 |

## Performance / 效能與 I/O 調校 (`docs/performance/`)

| 文件 | 說明 |
| --- | --- |
| [NAS 效能架構、I/O 調校與量測](performance/nas-tuning.md) | 非同步狀態寫入、背壓並行、Chromium tmpfs 快取掛載、VPN healthcheck 調校與量測指令 |

## Changelog Archive / 歷史變更歸檔

- [歷史變更紀錄（2026-11 及以前）](changelog-archive-2026-11.md)（最新紀錄見 [CHANGELOG.md](../CHANGELOG.md)）
