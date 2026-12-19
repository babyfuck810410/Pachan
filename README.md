# 整站下載器（手機版）

手機不能直接爬別人的網站（瀏覽器跨網域限制），所以流程是：
**伺服器負責下載 → 手機網頁 App 操作並下載 ZIP。**

## 一、部署到雲端（任選一個支援 Docker 的平台）
1. 把這個資料夾推到 GitHub。
2. 在 Render / Railway / Fly.io 等平台建立 **Docker Web Service** 指向該 repo。
3. 設定環境變數 `ACCESS_PASSWORD`（必設，你自己的存取密碼）。
4. 建議 RAM 至少 1 GB（Chromium 吃記憶體）；太小會在渲染模式崩潰。
5. 部署完成後會得到 `https://xxx.example.com`。

可選環境變數：`MAX_PAGES_CAP`（預設 100）、`MAX_DEPTH_CAP`（預設 3）。

## 二、在手機安裝
- **iPhone**：Safari 開網址 → 分享 → 加入主畫面
- **Android**：Chrome 開網址 → 選單 → 安裝應用程式

## 三、Android 也可以完全在手機上跑（Termux）
```
pkg install python
pip install flask requests beautifulsoup4
ACCESS_PASSWORD=你的密碼 ALLOW_PRIVATE=1 python app.py
```
瀏覽器開 http://localhost:8000。Termux 無法執行 Playwright，
請取消勾選「用 Playwright 渲染」。

## 輸出 ZIP 內容
raw/（原生代碼）、rendered/（渲染後 HTML）、site/（離線可開）、structure.txt、manifest.json

## 安全
伺服器會擋掉內網/本機位址（防 SSRF），並以密碼保護；請勿公開密碼。
請只下載你自己的網站或有權備份的內容。

## HTML5 遊戲模式
遊戲素材多半是 JS 執行時才載入的，一般爬取抓不到。勾選「HTML5 遊戲模式」後：
1. 用 Chromium 實際開啟遊戲，等待你設定的秒數，自動點擊畫面中央觸發「點擊開始」，
   並把期間所有網路請求（圖片、音效、JSON、wasm、字型…）原樣存下，路徑與原站一致。
2. 再掃描所有 JS/JSON/HTML 內的素材路徑補抓（Termux 沒有瀏覽器時只做這一步）。
3. 保留 script，不改寫 JS，查詢字串（?v=3）會去掉，方便離線讀取。

**離線遊玩**：遊戲不能直接雙擊 index.html（瀏覽器會擋 fetch/wasm），要用本機伺服器：
```
cd site && python -m http.server 8080
```
再開 http://localhost:8080 。

限制：寫死在 JS 裡的外部 CDN 網址不會被改寫（會存在 `_external/`，但遊戲仍會去連原網址）；
需要登入、WebSocket 即時傳來的資料、用字串拼接才產生的素材路徑（Termux 掃描模式）可能漏抓。

## 需要登入的網站／遊戲
網頁的「需要登入？」區塊有兩種方式：
1. **帳密自動登入**（需要 Playwright）：填帳號、密碼，必要時填登入頁網址。程式會開瀏覽器自動填表送出，
   之後用登入後的連線下載。密碼只在記憶體中使用，不寫入日誌或檔案。不支援驗證碼與雙重驗證。
2. **貼 Cookie**：在電腦瀏覽器登入後，從開發者工具複製 Cookie（name=value; name2=value2）。
   Cookie 只會送往目標網域，不會送給第三方 CDN。

提醒：線上遊戲的邏輯與存檔多半在伺服器端，下載到的素材不代表能離線玩；
請只備份你自己的帳號、且授權允許備份的內容。

## 即時畫面預覽
使用 Playwright 渲染或遊戲模式時，下載期間網頁會每秒更新一張瀏覽器截圖（登入頁、載入畫面、遊戲畫面），
可以直接看到遊戲是否卡在「點擊開始」或登入。一般模式（不渲染）沒有畫面可看。

## 遠端瀏覽器模式
勾選「遠端瀏覽器」後，伺服器開一個 Chromium，畫面即時顯示在手機上，你直接操作：
- **點一下**＝點擊；**手指拖曳／滑鼠滾輪**＝捲動；桌面瀏覽器可直接用鍵盤輸入（會送出真實按鍵事件，遊戲也能用）。
- 手機輸入文字：寫在下方輸入框按「送出文字」；另有 Enter／刪除／Tab 按鈕。
- 上一頁／下一頁／重新整理／網址列可用；網站開新分頁時會自動切過去。
- 登入直接在畫面上手動完成即可（可處理驗證碼、雙重驗證）。
- 按「停止」後打包下載。畫面大小可選手機／平板／桌機。

**錄製內容**（ZIP）：
- `raw/<網域>/<路徑>`：瀏覽器收到的每個 GET 200 回應原樣存檔（圖片、JS、JSON、wasm、音效、字型…，含第三方網域）。素材的查詢字串（`?v=3`）會去掉；頁面則以雜湊區分。
- `rendered/`：每次頁面載入完成時與結束時的 DOM 快照。
- `session.jsonl`：操作紀錄。**輸入的文字只記字數，不記內容**（可能是密碼）。
- `manifest.json`：所有請求清單（含 POST、狀態碼、對應檔案）。`structure.txt`：檔案樹。
- 不會錄 Cookie 或請求標頭。

限制：同時只能一個任務；閒置 5 分鐘或總長 30 分鐘自動結束；錄製容量預設 500 MB（`REMOTE_MAX_MB`）。
按鍵是「按下＋放開」，無法長按；WebSocket 訊息不會被錄下來。
同樣有 SSRF 防護與密碼保護，請只用在你自己的網站或有權備份的內容。

## 部署到 Google Cloud Run（有免費額度）
1. 建立 Google Cloud 專案並啟用帳單（需要信用卡）。**先到「帳單 → 預算與快訊」設一個 US$1 的快訊**，
   預算只會通知，不會自動停止花費。
2. 開啟 Cloud Shell（網頁右上角 `>_`），選單 ⋮ → Upload 上傳這個 zip，然後：
   ```
   unzip site-downloader-web.zip && cd site-downloader-web
   export ACCESS_PASSWORD='你的存取密碼'
   bash deploy_cloudrun.sh
   ```
3. 完成後會印出 `https://….run.app` 網址，手機開啟即可。

**重點**
- 免費額度（CPU 一直配給模式）：每月 240,000 vCPU 秒、450,000 GiB 秒。預設 2 vCPU / 4 GiB 約可用 **31 小時／月**；
  想用更久可改 `CPU=1 MEMORY=2Gi bash deploy_cloudrun.sh`（約 62 小時，但較吃力）。
- 只要實例在跑就計時，最後一次操作後約 15 分鐘才會縮到 0。用完請按「停止」並下載 ZIP。
- **實例縮到 0 或重啟後，暫存檔與任務紀錄都會消失**，所以務必在打包完成後立刻下載。
- 暫存檔存在記憶體裡，`REMOTE_MAX_MB`（預設 400）加上 Chromium 不能超過容器記憶體。
- 更新程式：改完再跑一次 `bash deploy_cloudrun.sh`。不用時可刪除服務：`gcloud run services delete site-downloader --region asia-east1`。
