# flight-price-alert
自動搜尋便宜機票

每 4 小時用 [SerpAPI Google Flights](https://serpapi.com/google-flights-api) 查一次機票價格，存成歷史紀錄；
當價格明顯低於近期水準時，自動開一個 GitHub Issue（GitHub 會寄 email 通知你）。
全部跑在 GitHub Actions 上，不需要自己的電腦開著。

## 運作方式

1. `.github/workflows/check-prices.yml` 每 4 小時執行 `src/flight_alert.py`（也可在 Actions 頁手動執行）。
2. 程式讀取 `config.yaml` 的每一組搜尋，對日期區間內的每一天查價，並依航空公司、轉機次數、允許的轉機地過濾。
3. 結果存到 `data/history/<出發>-<抵達>/<出發日>.csv`，並 commit 回 repo。
4. 警示規則：取每次執行的最低價為一筆樣本，同航線同出發日累積 **≥ 30 筆**後，
   若本次最低價 **< 近期平均 − 1.5 × 標準差**，就開 Issue。同一航班 **24 小時內不重複通知**（紀錄在 `data/alerts_sent.json`）。
   這些數字都可在 `config.yaml` 的 `settings` 調整。

## 第一次設定

1. **加入 SerpAPI 金鑰**：repo → Settings → Secrets and variables → Actions → New repository secret
   - Name：`SERPAPI_KEY`，Secret：你在 serpapi.com 帳號頁面的 API key
2. **確認 Actions 可寫入**：Settings → Actions → General → Workflow permissions → 選 **Read and write permissions** → Save
3. **開啟設定頁（GitHub Pages）**：Settings → Pages → Source 選 **Deploy from a branch** → Branch 選 `main`、資料夾選 `/docs` → Save。
   約 1 分鐘後網址會顯示在同一頁（`https://<帳號>.github.io/<repo>/`）。
4. **確認會收到通知**：repo 右上角 Watch 設為 All Activity（或至少 Issues），並確認 GitHub 帳號的 email 通知已開啟。
5. **試跑**：Actions → Check flight prices → Run workflow（可勾選「試跑」）。

### 選用：另外寄 email

如果想除了 Issue 之外再收一封 email，可自行新增這些 secrets（Gmail 需使用「應用程式密碼」，不要用帳號密碼）：
`SMTP_USER`、`SMTP_PASSWORD`、`ALERT_EMAIL_TO`（可選 `SMTP_HOST`、`SMTP_PORT`，預設 smtp.gmail.com:465；
若要用這兩個，也需要加到 workflow 的 env）。沒設定就不會寄。

## 修改搜尋條件

- **設定頁**：打開 GitHub Pages 網址，填表後按「複製 YAML 並開啟 GitHub 編輯頁」貼上存檔；
  或自行建立只限此 repo、只有 Contents 讀寫權限的 fine-grained token，在設定頁一鍵存檔（權杖只存在你的瀏覽器）。
- **直接編輯**：在 GitHub 上打開 `config.yaml` → 鉛筆圖示 → 修改 → Commit changes。

## 票價圖表

設定頁上方有「📈 查看票價圖表」連結（`https://<帳號>.github.io/<repo>/chart.html`）。
每次 Actions 執行後會把紀錄匯出成 `docs/prices.json`，圖表頁讀取它來畫圖：X 軸是抓取時間（台灣時間），Y 軸是每人票價，
可選航線/出發日、時間範圍（最近 7 天、30 天、全部或自訂日期）與航空公司，並顯示警示門檻虛線（累積 30 筆後才出現）。
不需要額外金鑰，也不會多用 SerpAPI 查詢。

## SerpAPI 用量

每 4 小時 = 每天 6 次 = 每月約 180 次「每組搜尋 × 每個出發日」。
例如 2 組搜尋各查 3 個日期 = 每月約 1,080 次。設定頁會即時顯示預估用量，請對照你的 SerpAPI 方案額度。
要降低頻率可改 workflow 的 `cron`（例如 `0 */8 * * *` = 每 8 小時）。

## 本機測試

```bash
pip install -r requirements.txt pytest
pytest -q
SERPAPI_KEY=xxx python src/flight_alert.py --dry-run
```
