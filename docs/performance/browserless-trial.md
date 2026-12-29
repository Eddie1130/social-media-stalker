# IG 與 TikTok HTTP 擷取試行（#50）

此分支供隔離試驗，未完成正式驗收。預設沿用既有路徑。每次只選一個目標及一類工作。試驗前核對排程、帳號、請求額度及工作目錄，禁止重複啟動正式監控、Telegram poller 或第二個資料庫寫入者。

## 模式與身分

| 平台 | 類型 | 模式開關 |
| --- | --- | --- |
| IG | 貼文 | `IG_POSTS_FETCH_MODE` |
| IG | 精選清單與內容 | `IG_HIGHLIGHT_FETCH_MODE` |
| IG | 限時動態 | `IG_STORY_FETCH_MODE` |
| TikTok | 貼文 | `TIKTOK_CATALOG_POST_FETCH_MODE` |
| TikTok | 限時動態 | `TIKTOK_CATALOG_STORY_FETCH_MODE` |
| TikTok | 轉發 | `TIKTOK_CATALOG_REPOST_FETCH_MODE` |
| TikTok | 個人檔案 | `TIKTOK_CATALOG_PROFILE_FETCH_MODE` |

各欄預設 `browser`。使用 `http` 時只走直接請求，`auto` 僅限可確認尚未送出的錯誤回退一次。已送出、逾時而狀態不明、限流、驗證挑戰及資料不完整時不可切換路徑重試。Compose 讀取 `.env` 的同名設定。TikTok 關係繼續由原有 `TIKTOK_RELATIONSHIP_MODE` 管理，LIVE 與 X 不受此表控制。

### Instagram

- `IG_HTTP_TEST_TARGET_ID` 為單一數字目標。其他目標保留原有模式。這個 ID 不代表登入帳號。
- `IG_HTTP_SESSION_FILE` 指向容器內既有授權檔的絕對路徑。僅在隔離容器中唯讀掛載一個權限為 0400 或 0600 的一般檔案。JSON 必須包含 `sessionid`、`csrftoken`、`lsd`、`fbDtsg` 字串。不得將值放入專案、環境變數、日誌或工單。程式不從正式 Chromium 設定檔匯出憑證。
- `IG_HTTP_ALLOW_FALLBACK` 預設 0。設為 1 且使用 auto 時，僅初次 DNS 解析失敗可用同一授權檔在暫存瀏覽器回退。父程序共用五分鐘冷卻。試行登入失效或遇驗證挑戰時，該檔案版本會暫停，狀態存於目標狀態目錄的 `ig-http-trial-pause.json`。只有人工完成登入後才能換檔。單純修改檔案時間也會改變版本，不可用來解除暫停。
- 核對 `IG_FETCH_TRANSPORT` 的種類、模式、結果、回退與耗時，另對照實際 API 請求量。Story 缺少有效發佈或到期時間、遺漏媒體時，試行路徑拒絕發佈結果。

### TikTok

Profile 僅以登入身分讀取一次指定目標的個人頁，禁止分頁、單筆媒體參數與跨身分回退。必須核對使用者 ID、名稱、暱稱、簡介及頭像路徑。驗證時比對兩條路徑的內容與可用統計，排除採集時間欄位。取得個人頁不代表公開貼文或轉發清單可用。

- `TIKTOK_CATALOG_HTTP_TEST_TARGET` 只接受一個小寫目標名稱，其他目標沿用舊路徑。保留 `TIKTOK_CATALOG_BROWSER=1` 與 `TIKTOK_CATALOG_ANONYMOUS_POSTS=1`。匿名貼文不讀取登入憑證，登入工作使用原有唯讀 Cookie 來源。驗證挑戰交由人工處理，不自動解答。
- 試行中的匿名請求遇到驗證挑戰時，`anonymousManualRequired` 會暫停該工作階段的匿名貼文，登入工作可繼續。登入身分遇到挑戰時，`manualRequired` 會暫停同一 SessionProvider 的所有工作，包括其他目標的匿名貼文，避免透過切換身分繞過驗證。兩者均需人工處理。
- 每輪直接請求最多讀取一次目標頁和一次清單，單筆詳情最多一次。HTTP 在交給網路函式庫前就扣除請求額度，因此實際 DNS 解析失敗、連線中斷或逾時都不回退。只有扣額前明確辨識的傳輸錯誤可觸發 auto 回退。`TIKTOK_CATALOG_FALLBACK_COOLDOWN_SECONDS` 預設 300，範圍 1 至 86400。保留 VPN 與 profile 互斥鎖。
- 核對健康檔的 `fetchCounters`、`manualRequired`、`anonymousManualRequired`。計數隨子程序重啟歸零，跨程序須分段統計。HTTP 計數不包含瀏覽器內部資源。關係掃描須另查完整性、部分結果和收據，不能從一般串流健康推論。

## 驗證及回滾

1. 本機執行 `npm test`、`npm run test:python`。另在裝有固定版本 gallery-dl 的環境執行擷取整合測試，檢查有無跳過。NAS 離線驗證使用現有映像、唯讀候選原始碼、獨立暫存目錄及停用網路的容器。
2. 真實試行必須沿用既有登入授權及平台請求間隔，不能與同一排程重複輪詢。記錄版本、時間窗、工作量、缺樣、請求頻率、回退分母及成功時間。使用[彙總工具](../../scripts/analyze-browserless.py)分開比較容器資源與 PSS，並對照[部署及回滾手冊](rollout-runbook.md)。
3. 每類至少穩定觀察 72 小時，登入路徑另需 2–4 週觀察。未經證實者維持 browser。核對資料與媒體完全一致、無錯誤游標、關係誤報、重複通知及唯讀違規。回退率以回退作業除以 auto 作業計算，須低於 5%，無樣本不能判定通過。
4. 發現異常就停止該試行，將該類設定還原 browser，在隔離環境重建相應試行程序。保留狀態、收據與鎖，檢查 lastSuccess 恢復、佇列持續前進及無重複配送。驗證前不合併 main 或替換 NAS 正式服務。

## 如何判讀 TikTok 瀏覽器重啟（#61）

在相同主程序的兩筆健康樣本間計算 `browserLifecycle` 各欄差值。主程序重啟時須另開窗口，不能直接扣除前一筆。新欄位也會出現在 NAS 採樣的 `services.tt.browserLifecycle`。舊版缺欄位代表未知。若出現 `browserLifecycleInvalid`，捨棄該筆生命週期數值，保留其他健康指標。

- `navigation.chrome_spawns` 計算成功建立的 Chromium 程序，`launches` 計算完成初始化的傳輸層。另看 `launchFailures`。一次啟動失敗仍可能已建立 Chromium。
- `closes` 按閒置、年齡、記憶體、傳輸、身分切換及其他原因記錄關閉嘗試。另看 `closeFailures`。被強制終止的程序可能來不及送出最後一筆。
- `supervisor` 的 starts、startFailures、timeouts、disconnects、invalidSnapshots 屬於 Python 子程序與 IPC，不能再加到 Chromium 啟動數。子程序更換後，父程序保留先前已收到的累計值。
- `navigation.goto_attempts` 與 `goto_successes` 分別代表導覽呼叫與正常返回，後者可能含錯誤 HTTP 狀態。以各串流 lastSuccess 核對內容擷取。
- `queries` 依工作類型統計 count、errors、pageReuses、elapsedMs、pythonCpuMs。每個工作包含內部重試，CPU 只計 Python 子程序。需搭配程序 PSS、整體容器 CPU 與真實請求量判讀。

正常停機時健康檔只保留時間與停止狀態，因此也可能缺少最後的關閉計數。以停止前的最後有效快照為準。

## 閒置開銷（#62）

閒置檢查先處理閒置釋放和最長生命週期。只有瀏覽器明確回報尚在 PSS 冷卻期時，才略過該次閒置 RSS 掃描。原本的查詢前檢查及 PSS 確認仍保留。合成測試中，冷啟動後每秒檢查一次、RSS 偏高且第一次 PSS 未達門檻時，前 60 次閒置檢查只需掃一次 RSS。第 60 秒再次確認 PSS，達到門檻仍正常回收。

`TIKTOK_CATALOG_FREEZE_IDLE` 只控制目前頁面的腳本暫停及恢復，沒有釋放 Chromium 記憶體。離線計時器測試不能推估真站的 CPU 節省，不應與記憶體掃描調整同時試行。

## 清單一致性（#54、#58）

以固定版本 gallery-dl 重播 `test/python/test_catalog_trial_parity.py`。匿名 Post、登入 Story 及 Repost 各自比對兩頁，確認作者、順序、時間、影片來源、相簿及下一頁游標相同。Repost 的原作者可與目標不同。缺少時間、作者或可用媒體時，HTTP 及候選回退整頁失敗。原瀏覽器的損壞媒體修復佇列保留。瀏覽器 Post 清單也拒絕任何重導。

單次 HTTP 清單作業若收到空回應，可由該工作前後的 `http_requests` 增量判斷階段。1 次代表個人頁，2 次代表清單。不可用跨工作累計直接推論。遇空回應立即停止，不增加重試。合成資料一致不代表實站的非空媒體可正常封存。

以 `test/python/test_catalog_trial_rollback.py` 驗證 Post、Story、Repost 的回滾。續頁送出後收到空回應，保留原游標和成功時間。關閉試行、以 browser 重新開啟原測試資料庫，退避期結束後從原頁繼續。確認錯誤清除、事件唯一，重播後不重複下載或排隊。此測試使用暫存 SQLite 及模擬傳輸，不含實際 Telegram 配送。

## 分級回收與頁面重用（#64、#65）

下列開關各自預設為 0。僅在隔離環境將單項設為 1，測完以 0 重建試行程序，再做組合與停用演練。維持正式瀏覽器設定。

- `TIKTOK_CATALOG_STAGED_RECLAIM` 使用既有閒置檢查的 PSS 樣本。RSS 達門檻且登入頁 PSS 達門檻的 90% 但仍低於硬上限時，先記下壓力。僅在下一次同身分登入查詢原已需要導航時，先停放再導航。可重用的頁面不提早丟棄，匿名、關係和身分切換走原流程。硬上限預設 768 MiB，仍優先回收。健康檔 `browserLifecycle.reclaim` 的 triggers、parks、failures 分別計算標記次數、停放正常返回與失敗，無法直接換算釋放量。
- `TIKTOK_CATALOG_VERIFY_REUSE` 加強既有同身分、同目標頁面重用。在讀取前後核對頁面、context、網址、導航回應及主文件是否改變。同網址重載、重導或身分不符時拒絕沿用。每次重新讀取內容，Profile 與關係仍強制導航。停用此檢查仍保留原有重用。

本機以 Chromium 145、空白設定檔、攔截的合成頁面測試。依序關閉、同時開啟、還原。每輪依序執行同目標 Story、Repost、Repost、Post、Post、Story，再換目標執行 Story、Repost。在第 2、5、6 次後注入 RSS 880、PSS 700 MiB，最後注入 PSS 768 MiB。三輪各 8 次查詢、4 次導航、4 次重用、0 次失敗，硬回收均生效。開啟時有 2 次標記，只有切換目標前停放 1 次。

另以相同與不同目標各做 8 輪合成壓力測試。異目標查詢可見 Chromium CPU 時間中位由 102.72 增至 144.38 ms，導航均為 1 次。實驗使用注入壓力，CPU 可能漏計短命程序。尚無足夠證據支持啟用。正式基線、隔離重播均不得抵候選版的長期觀察。
