# 雲端 am（07:00 盤後收盤播報）設計稿

> 2026-12-21 草案；同日實作（am-cloud.yml），待設定 secrets 後正式啟用。目的：筆電晚上登出／睡眠時，07:00 的播報照樣寄出。
> 範圍只有 am，mid（9:10）、pm、closing、review 仍留在筆電 runner。

## 背景
- 過去兩週 am 幾乎都是 08:00 前後登入才補跑。原因是每晚拔電源後會登出、睡眠，runner 跟著被關掉（12/21 系統事件確認）。
- 筆電喚醒排程行不通：電腦用的是新式待命、睡眠時網路斷線，用電池時不允許喚醒，而且帳號已經登出。
- 可行性測試（12/21，[run 50720252838](https://github.com/graaflee/txo-settlement-predictor/actions/runs/50720252838)）：GitHub Actions 抓台期所 4 種資料都成功，數字跟本機一致。am 不需要 Shioaji。

## 整體流程
```
06:47 / 07:13 / 07:41（台北）GitHub Actions 排程
  └─ checkout → 今天休市？→ 是：結束
             → am_done.json 已是今天？→ 是：結束（筆電或前一次排程已寄）
             → 從 secrets 產生 email_config.json（只在執行環境，不進 git）
             → python txo_automation.py predict_am
                  寄信 + 更新網頁快照 + 結算日寫 pending_prediction.json + 寫 am_done.json
                  → commit + push（github-actions bot）

筆電登入 → runner
  └─ am 時間窗內：先 git pull，am_done.json 是今天 → 直接標記完成，不再寄
                   不是今天（雲端失敗或沒跑）→ 照舊自己跑 am（保留為備援）
  └─ mid / pm / closing / review：照舊，開始前 pull 就會拿到雲端寫的 pending_prediction.json
```

## 要處理的衝突點
| # | 問題 | 處理 |
|---|---|---|
| 1 | `pending_prediction.json` 現在列在 .gitignore 裡。結算日由 am 寫出，筆電的 mid（9:10 盤中更新）和 closing（15:00 結算）都要讀它 | 從 .gitignore 移除，改成進版控。`git_commit_and_push` 一併 `git add -A -- pending_prediction.json`，closing 刪檔時刪除動作也會一起 commit |
| 2 | 雲端和筆電都可能跑 am，造成重複寄信 | 新增 `am_done.json`（`{"date","by","at"}`）放進版控。雙方開跑前先 pull 再檢查；寄完信後才寫入並 push。兩邊幾乎同時跑仍可能各寄一封，影響只是多一封信 |
| 3 | 紙上追蹤段落讀的是筆電上的 `first_formula_bot/paper_track.csv` | **不必把 csv 推上 repo**。9:10 的 mid 已經把最新訊號和累計寫進公開網頁的 `PAPER_SIGNALS`（asof、status、各規則訊號、筆數、累計）。讀不到 csv 時改從 HTML 讀這段，產生一樣的「最新一筆」段落，不會多公開任何資料 |
| 4 | 券商報告摘要讀的是筆電的 broker-reports 資料夾 | 雲端讀不到，`get_broker_context` 本來就會回傳空值，信裡少這段而已 |
| 5 | runner 只跳過週末，不認得國定假日（12/25、2027/1/1 都會空跑） | 新增 `market_holidays.json`（照證交所「市場開休市日期」整理，也包含「市場無交易，僅辦理結算交割」的日子）。雲端 am 和 runner 的 `due_jobs` 都先檢查；每年 12 月證交所公布隔年日程後要更新一次 |
| 6 | 雲端用 GITHUB_TOKEN push 後，GitHub Pages 會不會重建 | 要實測（見測試步驟 3）。如果不會重建，改成 workflow 結束前呼叫 Pages 重建 API，或換成 fine-grained PAT |
| 7 | GitHub 排程可能延遲，偶爾整個跳過 | 排三次並避開整點/半點（06:47、07:13、07:41；2026-12-22 原本 07:00、07:30 兩次都沒觸發才改），由 `am_done.json` 擋重複；全部失敗時，筆電登入後照舊補跑（約 08:10） |

## 檔案變更
- `.github/workflows/am-cloud.yml`（新增）：cron `47 22 * * 0-4`、`13 23 * * 0-4`、`41 23 * * 0-4`（UTC 週日到週四 = 台北週一到週五），另外保留 workflow_dispatch 方便手動跑；`permissions: contents: write`；`concurrency` 設成同時只跑一份。
- `txo_automation.py`
  - `predict_am()` 成功後寫 `am_done.json`。
  - 新增 CLI `predict_am_cloud`：先做休市和 am_done 檢查，再呼叫 `predict_am()`。
  - `git_commit_and_push()` 加入 `pending_prediction.json`、`am_done.json`。
  - `paper_signal_text()` 讀不到 csv 時，改從 HTML 的 `PAPER_SIGNALS` 讀。
  - 新增 `is_market_holiday(date)`。
- `txo_runner.py`：`due_jobs` 遇到休市日回傳空清單；am 開跑前檢查 `am_done.json`。
- `.gitignore`：移除 `pending_prediction.json`。
- `market_holidays.json`（新增）：2026、2027 兩年。
- `test_verify.py`：補 due_jobs 休市、am_done 跳過、PAPER_SIGNALS 備援的測試。
- `feasibility.yml`：正式版上線後刪除。

## Secrets（要你自己在 GitHub 設定，Claude 不經手密碼）
repo → Settings → Secrets and variables → Actions：
- `EMAIL_FROM`、`EMAIL_APP_PASSWORD`、`EMAIL_TO`（跟筆電 email_config.json 的三個欄位相同）

repo 是公開的，但 secrets 有加密，執行記錄會自動遮蔽。workflow 只在執行時寫出 email_config.json，用完即丟，不會 commit。

## 上線前的測試步驟
1. 單元測試（本機）：休市判斷、am_done、PAPER_SIGNALS 備援。
2. 手動觸發雲端 am，先加一個 dry-run 參數：不寄信、不 push，只印出信件內文，跟筆電同一天的輸出比對。
3. 手動觸發一次真的寄信 + push：確認收到信、Pages 有更新、筆電 runner pull 後看到 am_done 會跳過。
4. 找一個結算日（週三或週五）觀察：雲端寫 pending → 筆電 9:10 盤中更新 → 15:00 closing 都正常。
5. 跑一週後檢查排程實際延遲，再決定三次排程要不要減少。

## 待決定
- 休市日要完全不寄，還是寄一封短短的「今天休市」？（建議不寄）
- 雲端版信件要不要在結尾註明「由雲端寄出」，方便分辨來源？（建議要）

## 2026-12-23 更新：觸發方式與下午播報
- GitHub 自己的 schedule 從 12/21 到 12/23 一次都沒觸發，屬於平台端問題。改由 Claude 雲端排程準時 push `cloud_trigger/am.txt`、`cloud_trigger/afternoon.txt` 來啟動 workflow，schedule 留作備用。
- pm、closing 也搬上雲端（`afternoon-cloud.yml`）：14:00 起每 10 分鐘試一次，結算日 15:00 起再試 closing。誰寄出的記在 `afternoon_done.json`，信真的寄出才寫。
- 筆電 runner 改當備援：am 07:30 起、pm 和 closing 15:30 起，先 pull 看完成標記，今天沒寄出才自己跑。mid、review 仍只在筆電。
- 結算已記錄但信沒寄出時，另一邊會補寄，不會重複記錄。
- 雲端讀不到券商報告資料夾，信裡會少「當天券商報告參考」這段。
