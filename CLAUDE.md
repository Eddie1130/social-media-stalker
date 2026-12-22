# CLAUDE.md — 專案開發與維運快速入口

所有開發、測試、安全與 NAS 同步規範以已納入 Git 的 **[AGENTS.md](AGENTS.md)** 為準（包含單一寫入者契約、改動範圍→驗證與 NAS 部署矩陣、架構不變量、高危踩坑清單、`CHANGELOG.md` 月度歸檔規則與完成檢核清單）。

## 快速文件地圖

- **文件總覽**：[docs/README.md](docs/README.md)（繁體中文為主）
- **架構與通知**：[overview.md](docs/architecture/overview.md)、[telegram-message-formats.md](docs/architecture/telegram-message-formats.md)、[archive-viewer.md](docs/architecture/archive-viewer.md)（檢視器原型在 `wip/archive-viewer-v1`）
- **平台與維運**：[telegram.md](docs/operations/telegram.md)、[instagram.md](docs/operations/instagram.md)、[x.md](docs/operations/x.md)、[tiktok.md](docs/operations/tiktok.md)、[tiktok-catalog.md](docs/operations/tiktok-catalog.md)、[archive-export.md](docs/operations/archive-export.md)、[nas.md](docs/operations/nas.md)
- **NAS 效能調校**：[nas-tuning.md](docs/performance/nas-tuning.md)

## X 帳號池

- 僅在沒有歷史或關係作業時執行 `sync-status` 同步已設定的 `X_COOKIE_FILE`。維運命令 `status` 保持唯讀。
- 讀取失敗時帳號數為 `null`，不得據此解除疑似停權退避。保留每日頁數預算及端點鎖。詳見 [X 維運](docs/operations/x.md)。

## 常用驗證命令

```sh
npm test                  # JS 語法檢查 + test/node/*.test.mjs
npm run test:python       # test/python/ 全量離線單元測試（勿用 -s test）
npm run test:export       # test/runtime/runtime_export.py
./igctl preflight         # 驗證 Compose 與主機 CPU CFS quota 相容性
./igctl config --quiet    # 驗證合併後 Compose 語法
```

## Watchdog 維護

- [首次更名部署](docs/operations/nas.md#看門狗服務更名遷移) 先建置新服務映像。輪詢上限 60 秒，自身心跳期限 180 秒。Telegram 備援須沿用已達門檻且允許通知的事件，保留個別收件者重試。
- Resolver 使用單調時鐘計算持鎖時間，超過 180 秒由 HTTP 與心跳檔同步回報異常。修改後執行 `node --test test/node/watchdog.test.mjs` 和 `python3 -m unittest discover -s test/python -p test_resolver_heartbeat.py`。

## 不可忘記的 TikTok Catalog 專屬速查

- **NAS 部署**：`ssh nas` 先 `export PATH=/usr/local/bin:/usr/bin:/bin:$PATH`；**禁止 `./igctl up --no-deps tiktok-catalog`**（須納入 `tiktok-vpn`）；僅改程式碼時用既有映像快速疊層，完整建置用 `DOCKER_BUILDKIT=0`。
- **Profile 互斥鎖**：`tiktok-catalog` 與 `tiktok-login` 經 `.catalog-owner.lock` 互斥；勿刪運行中鎖檔或未知 owner 的 Chromium `Singleton*` symlink。
- **SQLite 完整性**：一律用 online `backup()` 複製到記憶體、先關閉來源連線再跑 `pragma quick_check`。
- **匿名與登入隔離**：公開貼文預設匿名非持久 context（`TIKTOK_CATALOG_ANONYMOUS_POSTS=1`），其餘維持持久登入 context；禁止把登入 Cookie 複製到匿名 context，設 `0` 重建即可無痛回復。
- **驗收標準**：不可只看 Docker `healthy`，須核對各串流 `lastSuccess`、錯誤分類、SQLite 與佇列進度。
