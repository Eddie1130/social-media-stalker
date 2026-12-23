# 媒體處理與快取驗證（#43）

## 已有的串流路徑

- IG 的 `watch-media.mjs` 負責排程，`story-media.mjs` 建立訊息。實際下載在 `story-archive.mjs`，與 X 的 `x-archive.mjs` 都透過 pipeline 寫入相鄰暫存檔，只保留最多 32 bytes 檔頭。X 比對原檔時分塊讀取。
- TikTok Catalog 以 256 KiB 分塊下載，LIVE 逐塊接收。封裝與分段維持 FFmpeg `-c copy`，暫存 MP4 和分段目錄留在目的檔旁。既有 hard link 與下載限制不變。
- Telegram 配送仍由子程序驗證路徑並以 `openAsBlob` 讀取檔案。圖片尺寸解析最多讀取 512 KiB。

## 程序內重用

Node 與 TikTok 分段程序各自用裝置、inode、檔案大小與奈秒級 mtime 辨識檔案，最多保留 256 筆成功探測。Node 在逾時設定相同時合併並行請求，縮圖另比對輸出尺寸與取幀策略，最多保留 32 張，每張小於 200,000 bytes。失敗可以重試。Python 分段使用原始容器秒數，Telegram 使用顯示尺寸與取整後的秒數，兩種結果不可互換。

## 本機驗證與限制

以 FFmpeg testsrc2 產生 640×360、30 fps、SAR 4:3 的 MPEG-4 影片（3 秒及 60 秒）。與修改前比較，兩個樣本的原檔 SHA-256、ffprobe 串流參數、顯示尺寸 853×360、時長及 JPEG SHA-256 均一致。重新執行 `npm test` 和 `npm run test:python` 可驗證工具呼叫次數、換檔失效、縮圖淘汰及分段行為。

- 快取淘汰、重啟或跨程序後仍可能重新探測。Telegram 唯讀掛載下載目錄，未新增 sidecar、SQLite 或共用縮圖寫入者。
- 尚須獨立量測大檔全管線與子程序的 peak RSS，並比對更多格式的分段輸出。合成樣本無法證明整體記憶體為常數。既有 NAS 基線與採樣流程維持原狀。
