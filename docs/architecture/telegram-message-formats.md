# 全平台 Telegram 內容通知格式總覽

[返回 README](../../README.md) · [文件索引](../README.md) · [Telegram 控制與操作](../operations/telegram.md)

本文件規範本專案跨平台（Instagram、X/twitter、TikTok）所有**自動監控與手動連結下載的媒體內容通知格式**、超長文案分段規則，以及影片／圖片顯示比例（Aspect Ratio）傳送標準。

> - 所有範例均使用虛構帳號 `@target_user`、`@orig_author` 與虛構 ID。
> - 本文件聚焦「媒體內容通知」；系統告警自動刪訊、每日摘要（HKT 20:00）、X 歷史回補進度與 ZIP 匯出通知行為請見 [Telegram 控制與操作指南](../operations/telegram.md)、[X 整合說明](../operations/x.md) 與 [封存匯出](../operations/archive-export.md)。

---

## 一、跨平台統一規範與處理流程

1. **固定兩行類型與 ID 標頭**：
   - 第 1 行：`@{監控帳號}`
   - 第 2 行：`[{Platform} {Type}]`（保留 `[Instagram ...]`、`[X/twitter ...]`、`[TikTok ...]` 命名）
   - 第 3 行：`{Content ID / Room ID}`（固定獨立一行，避免 9:16 直式媒體窄氣泡觸發不規則自動折行；無 ID 類型如 `[TikTok Profile]` 則省略此行）
2. **統一英文欄位標籤與 JST 時間格式**：
   - 統一使用日本標準時間（`YYYY-MM-DD HH:MM:SS JST`），由 `src/shared/time-jst.mjs`、`tiktok/catalog_worker.py` 與 `tiktok/worker.py` 產出。
   - 缺時間備援：一般發佈類型顯示 `Published: Unknown`，截取時間類型顯示 `Captured: Unknown`。
   - 轉發／讚好類型（X Repost、TikTok Repost / Like）以 `Captured: {JST}` 記錄首次偵測時間，並將 `Original: {JST}`（若可取得）緊接置於正下方，再接 `Author: @{orig_author}`。
   - 精選標題：`Highlight: {title}`；TikTok 個人資料：`Username: {nickname}`、`Bio: {bio}`。
3. **超長文案與連結保護（1024 字元上限）**：
   - 共用模組：`src/telegram/telegram-text.mjs`（`TELEGRAM_CAPTION_LIMIT = 1024`、`TELEGRAM_MESSAGE_LIMIT = 4000`）。
   - 當帶媒體訊息的完整文字超過 1024 字元時，第 1 組媒體的第 1 個項目附加前 1024 字元（保護 UTF-16 emoji surrogate pair 不被切半），剩餘文字與末尾原始連結在所有媒體相簿傳送完成後，自動以 `sendMessage`（停用連結預覽）依序補發。
4. **相簿與群組規則**：
   - 單則內容超過 10 件媒體時，依每組最多 10 件拆分為多個 `sendMediaGroup`；僅第 1 組第 1 個項目附加 caption，後續群組不重複附加。

```mermaid
flowchart LR
    Input["組合完整通知文字<br/>標頭＋時間＋內文＋來源連結"] --> CheckLen{"帶媒體且長度<br/>> 1024 字元？"}
    CheckLen -->|"否"| SingleCap["第 1 組第 1 件媒體<br/>附加完整 caption"]
    CheckLen -->|"是"| SplitCap["以 UTF-16 安全切分<br/>前 1024 字元作為第 1 組 caption"]
    SingleCap --> Group["媒體依每組最多 10 件分組<br/>循序送出 sendPhoto / sendVideo / sendMediaGroup"]
    SplitCap --> Group
    Group --> HasRest{"有剩餘文字<br/>與末尾連結？"}
    HasRest -->|"是"| FollowUp["依 4000 字元上限分段<br/>sendMessage（停用連結預覽）依序補發"]
    HasRest -->|"否"| Done["更新該使用者傳送收據"]
    FollowUp --> Done
```

---

## 二、Instagram

### 1. Story（自動監控）
- **來源程式**：`src/instagram/story-media.mjs`、`src/telegram/telegram-delivery.mjs`
- **傳送方式**：`sendPhoto` / `sendVideo`（影片附 `width`、`height`、`supports_streaming: true`）

```text
@target_user
[Instagram Story]
1234567890123456789
2026-10-16 01:00:00 JST
https://www.instagram.com/stories/target_user/1234567890123456789/
```

*(若 `story.id` 帶 `_userId` 後綴，Story 連結會自動擷取底線前的 media pk 組成標準連結。)*

### 2. Post / Reel（自動監控）
- **來源程式**：`src/instagram/catalog-api.mjs`、`src/instagram/catalog-watch.mjs`、`src/instagram/watch-media.mjs`、`src/telegram/telegram-delivery.mjs`
- **傳送方式**：`sendPhoto` / `sendVideo` / `sendMediaGroup`（超長時接續補發 `sendMessage`）

```text
@target_user
[Instagram Post]
1234567890123456789
2026-10-16 01:00:00 JST
{貼文內文}
https://www.instagram.com/p/{shortcode}/
```

*(來自獨立 Reels 分頁的新項目將第 2 行替換為 `[Instagram Reel]` 並使用 `https://www.instagram.com/reel/{shortcode}/`，沿用既有 Post 通知開關與去重。)*

### 3. Highlight（自動監控）
- **來源程式**：`src/instagram/catalog-watch.mjs`、`src/telegram/telegram-delivery.mjs`
- **傳送方式**：`sendPhoto` / `sendVideo` / `sendMediaGroup`

```text
@target_user
[Instagram Highlight]
18000000000000000
2026-10-16 01:00:00 JST
Highlight: {Highlight title}
https://www.instagram.com/stories/highlights/18000000000000000/
```

### 4. 手動連結下載（Post / Story / Highlight）
- **來源程式**：`src/instagram/manual-media.mjs`、`src/instagram/manual-jobs.mjs`、`src/instagram/manual-delivery.mjs`
- **規則**：全面套用與自動監控相同的標準格式；超過 1024 字元自動於所有媒體送出後補發 `sendMessage`。

```text
@target_user
[Instagram Post]
1234567890123456789
2026-10-16 01:00:00 JST
{貼文內文}
https://www.instagram.com/p/{shortcode}/
```

*(手動下載 Story / Highlight 分別顯示 `[Instagram Story]` / `[Instagram Highlight]`；Highlight 標題行格式為 `Highlight: {title}`。)*

---

## 三、X / Twitter

- **來源程式**：`src/x/x-delivery.mjs`、`src/x/x-watch.mjs`、`src/x/x-model.mjs`
- **適用範圍**：自動監控與手動連結下載皆採用同一套標準格式（舊佇列進行中收據保留既有 offset 續傳）。

### 1. Post / Reply（自動監控與手動下載）

```text
@target_user
[X/twitter Post]
1900000000000000000
2026-10-16 01:00:00 JST
{貼文內文}
https://x.com/target_user/status/1900000000000000000
```

*(回覆類型將第 2 行替換為 `[X/twitter Reply]`。)*

### 2. Repost（自動監控與手動下載）

```text
@target_user
[X/twitter Repost]
1900000000000000000
Captured: 2026-10-16 02:00:00 JST
Original: 2026-10-16 01:00:00 JST
Author: @orig_author
{原文內文}
https://x.com/orig_author/status/1900000000000000000
```

*(若無法取得原文發佈時間，則省略 `Original: ...` 一行。)*

### 3. Quote（自動監控與手動下載）

```text
@target_user
[X/twitter Quote]
1900000000000000002
2026-10-16 01:00:00 JST
{引用評論內文}
https://x.com/target_user/status/1900000000000000002
────────────
Quote
@orig_author
[X/twitter Post]
1900000000000000001
2026-10-16 00:00:00 JST
{被引用原文}
https://x.com/orig_author/status/1900000000000000001
```

---

## 四、TikTok

### 1. LIVE 開播錄影中（`start`）與錄影完成影片（`video`）
- **來源程式**：`tiktok/worker.py`、`src/tiktok/tiktok-delivery.mjs`
- **開播／錄影中（`start`，純文字，錄影完成送出影片後自動清除）**：

```text
@target_user
[TikTok Live Recording]
7400000000000000001
2026-10-16 01:00:00 JST
https://www.tiktok.com/@target_user/live
```

- **錄影完成影片（`video`，附於影片 caption）**：

```text
@target_user
[TikTok Live]
7400000000000000001
2026-10-16 01:00:00 JST
https://www.tiktok.com/@target_user/live
```

### 2. Post / Story（自動監控與手動下載）
- **來源程式**：`tiktok/catalog_worker.py`、`src/tiktok/tiktok-content-files.mjs`、`src/tiktok/tiktok-delivery.mjs`

```text
@target_user
[TikTok Post]
7400000000000000001
2026-10-16 01:00:00 JST
{貼文內文}
https://www.tiktok.com/@target_user/video/7400000000000000001
```

*(Story 類型將第 2 行替換為 `[TikTok Story]`；手動下載保留展開後的原始 canonical 連結。)*

### 3. Repost / Like（自動監控）
- **來源程式**：`tiktok/catalog_worker.py`、`src/tiktok/tiktok-content-files.mjs`、`src/tiktok/tiktok-delivery.mjs`

```text
@target_user
[TikTok Repost]
7400000000000000001
Captured: 2026-10-16 02:00:00 JST
Original: 2026-10-16 01:00:00 JST
Author: @orig_author
{原文內文}
https://www.tiktok.com/@orig_author/video/7400000000000000001
```

*(公開讚好類型將第 2 行替換為 `[TikTok Like]`；若無法取得原文時間則省略 `Original: ...`。)*

### 4. Profile 個人資料變更
- **來源程式**：`tiktok/catalog_worker.py`

```text
@target_user
[TikTok Profile]
Captured: 2026-10-16 02:00:00 JST
Username: {Nickname}
Bio: {Bio}
https://www.tiktok.com/@target_user
```

---

## 五、媒體比例與上傳規範

為確保 Telegram 在 16:9、9:16、4:5、1:1 或旋轉影片／圖片下皆以正確比例顯示，本機媒體上傳前會依下列決策流程探測並視需要自動降級為 `document`：

```mermaid
flowchart TD
    Media["本機封存媒體檔案"] --> Kind{"檔案類型"}
    Kind -->|"圖片"| ImgProbe["imageDimensions()<br/>解析 PNG / JPEG（含 EXIF 旋轉）/ WebP"]
    ImgProbe --> ImgCheck{"符合 <= 10 MB、<br/>w+h <= 10000、比例 <= 20:1？"}
    ImgCheck -->|"是"| SendPhoto["以 sendPhoto / 相簿 photo 傳送"]
    ImgCheck -->|"否"| SendDoc["自動降級為 sendDocument<br/>保留原始解析度與順序"]

    Kind -->|"影片"| VidProbe["videoAttributes() + videoPreview()<br/>ffprobe 計算 SAR 與 90°/270° 旋轉（30s）<br/>擷取等比例 JPEG thumbnail（60s，優先 -ss 1）"]
    VidProbe --> VidOk{"探測與預覽<br/>產生成功？"}
    VidOk -->|"是"| SendVid["以 sendVideo / 相簿 video 傳送<br/>附帶 width、height、duration、thumbnail"]
    VidOk -->|"超時"| RetryVid["記錄錯誤並延後重試<br/>避免裸送無寬高影片"]
    VidOk -->|"否"| SendDoc
    SendPhoto & SendVid --> Api400{"Telegram 回傳<br/>400 格式拒收？"}
    Api400 -->|"是"| SendDoc
    Api400 -->|"否"| Done["傳送完成並記錄 Telegram 接受維度"]
```

| 平台與管線 | 影片處理 | 圖片處理 |
| :--- | :--- | :--- |
| **TikTok Content**<br>(`src/tiktok/tiktok-delivery.mjs`, `src/tiktok/tiktok-content-files.mjs`) | 透過 `src/shared/video-attributes.mjs` 寫入 `width`、`height`、`duration` 並產生等比例 JPEG `thumbnail`（`attach://thumb{index}`，不附加 `cover`）；探測／縮圖超時時延後重試避免裸送，遭 Telegram 400 拒收時自動降級為 `document`，送出後記錄 Telegram 回傳接受維度。 | 解析 PNG、JPEG（含 EXIF Orientation 5–8 寬高互換）與 WebP（VP8 / VP8L / VP8X）；不符大小或比例限制時改走 `document`。 |
| **TikTok LIVE**<br>(`src/tiktok/tiktok-delivery.mjs`) | 同上，對所有單段與多段 LIVE 錄影檔探測真實顯示寬高與時長（30s 超時），擷取 `-ss 1`（備援第 0 幀）等比例 JPEG `thumbnail`（`thumb0`、`thumb1`…，60s 超時），超時自動重試不裸送並於送出後核對記錄 Telegram 接受的寬高與縮圖尺寸。 | — |
| **X / Twitter（自動與手動）**<br>(`src/x/x-delivery.mjs`, `src/instagram/manual-delivery.mjs`) | 透過 `ManualDelivery.prototype.upload` 執行 `videoAttributes()` 與 `videoPreview()`；探測失敗或遭拒時整組降級為 `document`。 | `albumPlan()` 優先讀取本機檔真實 `imageDimensions()`（含 EXIF Orientation）並套用 `photoFitsTelegram()` 判定 `photo` 或 `document`。 |
| **Instagram 手動下載**<br>(`src/instagram/manual-delivery.mjs`) | 同 X，使用 `videoAttributes()` 與 `videoPreview()` 傳送正確比例影片與封面。 | 同 X，`albumPlan()` 依本機檔真實顯示尺寸與比例決定 `photo` 或 `document`，支援 400 降級為 `document`。 |
| **Instagram 自動監控**<br>(`src/instagram/story-media.mjs`, `src/instagram/catalog-api.mjs`, `src/instagram/catalog-watch.mjs`, `src/telegram/telegram-delivery.mjs`) | 保留來源 API 的有效正整數 `width` 與 `height`（`1..32768`），並透過 `sendVideo` / `sendMediaGroup` 透傳給 Telegram。 | 直接傳送經 CDN 白名單驗證的圖片 URL。 |

---

## 六、快速對照表

| 平台 | 內容類型 | 第 2 行標籤 | 第 3 行 ID | 時間與補充欄位 | 超過 1024 字元 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Instagram | Story（自動／手動） | `[Instagram Story]` | `{storyId}` | `{JST}` + Story URL | 自動補發 `sendMessage` |
| Instagram | Post（自動／手動） | `[Instagram Post]` | `{postId}` | `{JST}` + Post URL | 自動補發 `sendMessage` |
| Instagram | Reel（獨立 Reels 自動監控） | `[Instagram Reel]` | `{reelId}` | `{JST}` + Reel URL | 自動補發 `sendMessage` |
| Instagram | Highlight（自動／手動） | `[Instagram Highlight]` | `{highlightId}` | `{JST}` → `Highlight: {title}` + URL | 自動補發 `sendMessage` |
| X/twitter | Post（自動／手動） | `[X/twitter Post]` | `{statusId}` | `{JST}` + URL | 自動補發 `sendMessage` |
| X/twitter | Reply（自動／手動） | `[X/twitter Reply]` | `{statusId}` | `{JST}` + URL | 自動補發 `sendMessage` |
| X/twitter | Repost（自動／手動） | `[X/twitter Repost]` | `{statusId}` | `Captured:` → `Original:` → `Author:` + URL | 自動補發 `sendMessage` |
| X/twitter | Quote（自動／手動） | `[X/twitter Quote]` | `{statusId}` | `{JST}` + URL（`────────────` 後附原文區塊） | 自動補發 `sendMessage` |
| TikTok | Live (`start`) | `[TikTok Live Recording]` | `{roomId}` | `{JST}` + Live URL | — |
| TikTok | Live (`video`) | `[TikTok Live]` | `{roomId}` | `{JST}` + Live URL | 1024 字元上限 |
| TikTok | Post（自動／手動） | `[TikTok Post]` | `{videoId}` | `{JST}` + URL | 自動補發 `sendMessage` |
| TikTok | Story | `[TikTok Story]` | `{storyId}` | `{JST}` + URL | 自動補發 `sendMessage` |
| TikTok | Repost | `[TikTok Repost]` | `{videoId}` | `Captured:` → `Original:` → `Author:` + URL | 自動補發 `sendMessage` |
| TikTok | Like | `[TikTok Like]` | `{videoId}` | `Captured:` → `Original:` → `Author:` + URL | 自動補發 `sendMessage` |
| TikTok | Profile | `[TikTok Profile]` | *(無)* | `Captured:` → `Username:` / `Bio:` + URL | 自動補發 `sendMessage` |
