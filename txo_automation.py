"""
TXO 結算價自動化核心腳本

用法（每個交易日 Mon-Fri 都跑，不限結算日）：
    python txo_automation.py predict_am   # 約 07:00，盤後/夜盤收盤後的預測更新
    python txo_automation.py predict_pm   # 約 14:00，日盤收盤後的預測更新（一定要用當天CSV）
    python txo_automation.py closing      # 只在真正結算日排程（週三/週五），收盤後結算播報（含重試）
    python txo_automation.py intraday_pcp # 日盤/夜盤期間排程（例如每30分鐘），用永豐Shioaji即時報價
                                           # 算盤中PCP隱含價，寫進網頁、變動夠大才寄信提醒（見 shioaji_config.json）

predict_am/predict_pm 都會找「最近一個還沒結算的契約」播報，平常交易日也會有內容；
只有 predict_am 算出來的最近契約「到期日剛好是今天」時，才會存 pending_prediction.json
給 closing_report() 用，回測仍然只在真正結算日才會有記錄。

資料來源說明見同資料夾的「資料擷取方式.md」。
6 種預測方法（Max Pain / PCP隱含 / OI重心 / 成交量加權 / 歷史偏誤修正 / 夜盤隱含價）與加權邏輯，
對應 HTML 裡的 analyzeContract() / computeWeights() / computeEnsemble() / computeHistoricalBias()。
"""

import os
import sys
import json
import csv
import subprocess
import io
import re
import time
import smtplib
import shutil
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone

import market_day
import vol_har
from pathlib import Path
from urllib import request, parse

PROJECT_DIR = Path(__file__).resolve().parent
HISTORY_FILE = PROJECT_DIR / "backtest_history.json"
EMAIL_CONFIG_FILE = PROJECT_DIR / "email_config.json"  # 不進 git（見 .gitignore），裡面存 Gmail 應用程式密碼
HTML_FILE = PROJECT_DIR / "TXO結算價預測 (1).html"
BUYER_HTML_FILE = PROJECT_DIR / "buyer.html"
SHIOAJI_CONFIG_FILE = PROJECT_DIR / "shioaji_config.json"  # 不進 git，裡面存永豐 API Key/Secret
INTRADAY_STATE_FILE = PROJECT_DIR / "intraday_pcp_state.json"  # 不進 git，只是拿來跟上次比對用的暫存值
DASHBOARD_URL = "https://graaflee.github.io/txo-settlement-predictor/"  # GitHub Pages，網頁以 index.html 發布
# 第一公式專案的紙上追蹤檔（只讀）：9:10 更新預測要用它記的 9:00 期貨價，dashboard 的方向訊號小卡也讀它
# 雲端早上那班（private repo opt-notice-cloud）用環境變數指到它自己的 paper_track.csv
PAPER_TRACK_FILE = Path(os.environ.get("PAPER_TRACK_FILE")
                        or Path.home() / "Documents" / "Claude基本功" / "first_formula_bot" / "paper_track.csv")
TAIPEI = timezone(timedelta(hours=8))
REVIEW_STATE_FILE = PROJECT_DIR / "review_state.json"  # 記錄寄過哪一季的檢視報告（2026-12-28 起由雲端下午寄，要進版控）
# 2026-12-28 每天 3 封整合：清晨預測不再單獨寄信，存成 am_report.json 進版控，
# 由 private repo opt-notice-cloud 附在 08:46 的選擇權信裡；9:10 更新預測也由它併進第一公式那封。
AM_REPORT_FILE = PROJECT_DIR / "am_report.json"
MERGE_UNTIL = (17, 0)  # 結算日下午等結算價合併成一封，等到這個時間還沒有就分開寄
# 2026-12-21 雲端 am：07:00 播報改由 GitHub Actions 跑（筆電晚上會登出，runner 跟著停）。
# am_done.json 進版控，記錄今天的 am 是誰寄的，雲端／筆電開跑前先 pull 再看，避免重複寄信。
AM_DONE_FILE = PROJECT_DIR / "am_done.json"
# 2026-12-23 雲端 afternoon：日盤收盤（pm）、盤後結算（closing）也改由 GitHub Actions 先跑，誰寄出的記在這裡。
AFTERNOON_DONE_FILE = PROJECT_DIR / "afternoon_done.json"
AFTERNOON_CLOUD_FROM = "2026/12/24"  # 12/23 結算日仍由筆電舊版 runner 做，隔天登入載入新版後才由雲端接手
MARKET_HOLIDAYS_FILE = PROJECT_DIR / "market_holidays.json"  # 證交所休市日（只列平日），每年 12 月補隔年；所有專案都讀這一份
MARKET_TODAY_FILE = PROJECT_DIR / "market_today.json"  # 今天有沒有開盤（雲端 am 寫，讀法見 market_day.py）
IN_CLOUD = os.environ.get("GITHUB_ACTIONS") == "true"
DRY_RUN = os.environ.get("TXO_DRY_RUN") == "1"  # 只印出信件內文：不寄信、不 commit/push、不寫 am_done.json
GIT_EXTRA_FILES = ["pending_prediction.json", "am_done.json", "afternoon_done.json", "vol_history.json",
                   "am_report.json", "review_state.json", "buyer.html", "market_today.json", "market_holidays.json"]  # 雲端 am 寫、筆電 mid/closing 讀，所以要進版控
REVIEW_WINDOW = 25            # 季檢視的判斷依據：最近幾次結算
REVIEW_BASELINE_RATIO = 1.2   # 主預測平均誤差超過簡單基準這個倍數就建議重評
INTRADAY_ALERT_THRESHOLD = 150  # 盤中隱含價比上次查詢變動達到這個點數才寄信提醒

# 另一個 Claude session 維護的券商信件情報資料庫（見該目錄的 README.md）。
# 這批資料要靠 LLM 讀 Gmail/PDF 才能更新，不是本腳本能自動維護的，只負責讀取現有內容；
# 讀不到檔案或當天沒資料都安靜略過，不影響本腳本主流程。
BROKER_REPORTS_DIR = Path.home() / "Documents" / "Claude基本功" / "broker-reports"
BROKER_RELEVANT_KEYWORDS = ("大盤", "指數期貨", "選擇權")


def get_broker_context(date_str):
    """讀 broker-reports/records/YYYY-MM.json，抓出跟大盤/指數期貨/選擇權相關、
    日期符合的報告摘要，當作播報信裡的質化補充參考。date_str 格式 'YYYY/MM/DD'。"""
    try:
        date_dash = date_str.replace("/", "-")
        year_month = date_dash[:7]
        record_file = BROKER_REPORTS_DIR / "records" / f"{year_month}.json"
        if not record_file.exists():
            return []
        records = json.loads(record_file.read_text(encoding="utf-8"))
        return [
            r for r in records
            if r.get("date") == date_dash
            and any(kw in (r.get("category") or "") for kw in BROKER_RELEVANT_KEYWORDS)
        ]
    except Exception:
        return []


def format_broker_context(items):
    if not items:
        return ""
    lines = [f"- [{b.get('broker','?')}] {b.get('subject','')}：{b.get('summary','')}" for b in items]
    return "\n【當天券商報告參考（另一套 Gmail 抓信系統維護，非本腳本自動更新）】\n" + "\n".join(lines)


def update_html_snapshot(csv_data, date_str):
    """把早盤播報抓到的最新 CSV 資料同步進網頁：更新 RAW_DATA、預設契約、契約選擇按鈕、
    交易日期，效果等同於使用者手動在網頁上傳同一份 CSV（複用同樣的欄位格式與按鈕產生規則，
    對應 HTML 裡的 rebuildContractButtons()）。找不到 HTML 檔案或寫入失敗都只印警告，不中斷主流程。"""
    if not HTML_FILE.exists():
        print(f"（找不到 {HTML_FILE.name}，略過網頁同步。）")
        return
    try:
        html = HTML_FILE.read_text(encoding="utf-8")
        lines = html.split("\n")

        contracts = sorted(csv_data.keys())
        if not contracts:
            print("（CSV 沒有解析出任何契約，略過網頁同步。）")
            return
        first_contract = contracts[0]

        raw_data_json = json.dumps(csv_data, ensure_ascii=False)
        found_raw_data = found_current = found_header_date = found_bar = False

        buttons_html = []
        for i, key in enumerate(contracts):
            expiry = csv_data[key].get("expiry", "") or ""
            exp_fmt = f"{expiry[4:6]}/{expiry[6:8]}" if len(expiry) == 8 else ""
            active = " active" if i == 0 else ""
            buttons_html.append(
                f'    <button class="contract-btn{active}" data-contract="{key}" onclick="selectContract(this)">'
                f'{key}<br><span style="font-size:9px;opacity:.6">{exp_fmt}</span></button>'
            )

        out_lines = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("const RAW_DATA = "):
                out_lines.append(f"const RAW_DATA = {raw_data_json};")
                found_raw_data = True
            elif line.startswith("let currentContract = "):
                out_lines.append(f"let currentContract = '{first_contract}';")
                found_current = True
            elif '<span id="headerDateVal">' in line:
                display_date = date_str.replace("/", " / ")
                out_lines.append(re.sub(r'(<span id="headerDateVal">)[^<]*(</span>)',
                                         rf'\g<1>{display_date}\g<2>', line))
                found_header_date = True
            elif line.strip() == '<div class="contract-bar">':
                out_lines.append(line)          # <div class="contract-bar">
                i += 1
                out_lines.append(lines[i])       # <label>選擇契約</label>
                i += 1
                while lines[i].strip() != "</div>":
                    i += 1
                out_lines.extend(buttons_html)
                out_lines.append(lines[i])       # </div>
                found_bar = True
            else:
                out_lines.append(line)
            i += 1

        if not (found_raw_data and found_current and found_header_date and found_bar):
            print(f"（網頁同步：找不到預期的標記位置 raw_data={found_raw_data} "
                  f"current={found_current} header_date={found_header_date} bar={found_bar}，"
                  "已放棄寫入避免弄壞檔案。）")
            return

        HTML_FILE.write_text("\n".join(out_lines), encoding="utf-8")
        print(f"（已同步網頁快照：{len(contracts)} 個契約，交易日期 {date_str}）")
    except Exception as e:
        print(f"（網頁同步失敗，不影響回測紀錄本身：{e}）")


def sync_bt_history_to_html():
    """把 backtest_history.json 的內容烘進網頁的 BAKED_BT_HISTORY，使用者在自己電腦打開網頁時
    （見 HTML 裡的 mergeBakedBtHistory()）會自動併入瀏覽器的 localStorage，不用手動同步。
    跟 update_html_snapshot() 分開處理：盤後結算播報沒有重新抓 CSV，不需要走那條路徑，
    只需要更新回測歷史這一個標記。"""
    if not HTML_FILE.exists():
        return
    try:
        html = HTML_FILE.read_text(encoding="utf-8")
        lines = html.split("\n")
        history = load_history()
        history_json = json.dumps(history, ensure_ascii=False)
        found = False
        for i, line in enumerate(lines):
            if line.startswith("const BAKED_BT_HISTORY = "):
                lines[i] = f"const BAKED_BT_HISTORY = {history_json};"
                found = True
                break
        if not found:
            print("（網頁同步：找不到 BAKED_BT_HISTORY 標記，略過回測歷史同步。）")
            return
        HTML_FILE.write_text("\n".join(lines), encoding="utf-8")
        print(f"（已同步 {len(history)} 筆回測歷史進網頁）")
    except Exception as e:
        print(f"（回測歷史同步失敗，不影響紀錄本身：{e}）")


# ============================================================
# 盤中即時 PCP（永豐 Shioaji API）
# 2026-09-17 新增：TAIFEX 的未沖銷契約數（OI）本質上是收盤清算後才產生的每日數字，
# 不管哪家券商 API 都不可能有「盤中即時 OI」，所以 Max Pain / OI重心 / 歷史偏誤修正
# 這 3 個方法沒辦法靠 Shioaji 變成盤中即時。但 PCP隱含價只需要買權/賣權的即時報價，
# Shioaji 有免費的盤中即時行情，剛好補上這塊——純粹是資訊性的獨立指標，
# 不納入 Ensemble/權重計算（那套機制仍然只根據每日一次的正式回測紀錄運作），
# 只在網頁上多顯示一個「盤中隱含價」，並在變動夠大時額外寄信提醒。
# ============================================================

def find_nearest_txo_chain(api, today):
    """動態掃過 Shioaji 目前所有選擇權分類，抓出「臺指選擇權」家族
    （underlying_code == 'IX0001'，涵蓋月選 TXO 與所有週選分類）合約，
    回傳到期日 >= today 最近的一組 (到期日, {履約價: call合約}, {履約價: put合約})。
    不寫死 TXO/TX4/TX5/TXX/TXY 這些週選 root 代碼——台期所每週都會捲動出新的分類，
    寫死代碼過一週就會失效，用 underlying_code 動態辨識才不會每週要改一次。"""
    contracts = []
    for cat in list(api.Contracts.Options):
        try:
            items = list(cat)
        except Exception:
            continue
        if items and getattr(items[0], "underlying_code", None) == "IX0001":
            contracts.extend(items)

    future_dates = sorted(set(c.delivery_date for c in contracts if c.delivery_date >= today))
    if not future_dates:
        return None, {}, {}
    nearest = future_dates[0]
    chain = [c for c in contracts if c.delivery_date == nearest]
    calls = {c.strike_price: c for c in chain if str(c.option_right).endswith("Call")}
    puts = {c.strike_price: c for c in chain if str(c.option_right).endswith("Put")}
    return nearest, calls, puts


def quote_price(snap):
    """優先用最新成交價；今天這檔還沒成交（close==0）就退而求其次用買賣報價中點；
    兩邊都沒有（完全沒人掛單）就回傳 None，這個履約價不納入 PCP 平均。"""
    if snap.close and snap.close > 0:
        return snap.close
    if snap.buy_price and snap.sell_price and snap.buy_price > 0 and snap.sell_price > 0:
        return (snap.buy_price + snap.sell_price) / 2
    return None


def compute_intraday_pcp(api, calls, puts):
    """跟 analyze_contract() 的 PCP 公式一樣：履約價 + 買權價 - 賣權價，取所有有效履約價的平均。
    回傳 (隱含價或None, 有效履約價數量)。"""
    strikes = sorted(set(calls) & set(puts))
    if not strikes:
        return None, 0
    snap_contracts = [calls[k] for k in strikes] + [puts[k] for k in strikes]
    snaps = api.snapshots(snap_contracts)
    price_by_code = {s.code: quote_price(s) for s in snaps}
    implied = []
    for k in strikes:
        cp = price_by_code.get(calls[k].code)
        pp = price_by_code.get(puts[k].code)
        if cp is not None and pp is not None:
            implied.append(k + cp - pp)
    if not implied:
        return None, 0
    return js_round(sum(implied) / len(implied)), len(implied)


def update_html_intraday_pcp(value, contract_label, ts_str):
    """把查到的盤中隱含價烘進網頁的 INTRADAY_PCP；要不要顯示由網頁依開啟當下的時間判斷
    （只顯示今天查的、契約還沒結算的值）。找不到標記或寫入失敗都只印警告，不影響主流程。"""
    if not HTML_FILE.exists():
        return
    try:
        lines = HTML_FILE.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            if line.startswith("const INTRADAY_PCP = "):
                data = {"contract": contract_label, "value": value, "ts": ts_str}
                lines[i] = f"const INTRADAY_PCP = {json.dumps(data)};"
                HTML_FILE.write_text("\n".join(lines), encoding="utf-8")
                return
        print("（網頁同步：找不到 INTRADAY_PCP 標記，略過盤中隱含價同步。）")
    except Exception as e:
        print(f"（盤中隱含價網頁同步失敗，不影響紀錄本身：{e}）")


def intraday_pcp_check():
    if not SHIOAJI_CONFIG_FILE.exists():
        print(f"（找不到 {SHIOAJI_CONFIG_FILE.name}，略過盤中PCP檢查。）")
        return
    try:
        cfg = json.loads(SHIOAJI_CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, KeyError) as e:
        print(f"（{SHIOAJI_CONFIG_FILE.name} 格式不對，略過盤中PCP檢查：{e}）")
        return

    # 出差期間不呼叫 Shioaji（共用出差日曆 ~/.shioaji_shared/trips.json，與第一公式專案共用）；
    # 同一時間只允許一個專案登入（跨程序鎖），避免兩邊互相逾時。守則模組載入失敗時寧可略過也不登入。
    try:
        from shioaji_guard import shioaji_session, TripModeError, LockTimeout
    except ImportError as e:
        print(f"（找不到 shioaji_guard，為避免違反出差規定，略過盤中PCP檢查：{e}）")
        return

    today = datetime.now(TAIPEI)  # 台灣時間；電腦在國外時網頁的「今天」判斷才對得上
    # 結算日 13:30 之後，當天到期的契約已經結算，改查下一個
    first_day = today.date() + timedelta(days=1 if (today.hour, today.minute) >= (13, 30) else 0)
    try:
        with shioaji_session(cfg["api_key"], cfg["secret_key"]) as api:
            time.sleep(5)  # 等合約表非同步載入完成
            nearest, calls, puts = find_nearest_txo_chain(api, first_day)
            if nearest is None:
                print("目前抓不到任何臺指選擇權合約鏈，略過。")
                return
            value, n_strikes = compute_intraday_pcp(api, calls, puts)
    except TripModeError as e:
        print(f"（{e}，略過盤中PCP檢查。）")
        return
    except LockTimeout as e:
        print(f"（{e}，這次略過，下次排程再試。）")
        return

    if value is None:
        print(f"{nearest} 這個契約目前沒有任何履約價同時有買權/賣權報價（可能非交易時段），略過。")
        return

    contract_label = nearest.strftime("%Y/%m/%d")
    now_str = today.strftime("%Y/%m/%d %H:%M")

    state = {}
    if INTRADAY_STATE_FILE.exists():
        try:
            state = json.loads(INTRADAY_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    prev_value = state.get("value") if state.get("contract") == contract_label else None
    diff = (value - prev_value) if prev_value is not None else None

    diff_note = f"，較上次 {diff:+.0f} 點" if diff is not None else "（本契約第一次記錄）"
    print(f"[{now_str}] {contract_label} 契約盤中隱含價：{value}（{n_strikes} 檔履約價有效）{diff_note}")

    sync_remote()
    update_html_intraday_pcp(value, contract_label, now_str)

    INTRADAY_STATE_FILE.write_text(json.dumps(
        {"contract": contract_label, "value": value, "ts": now_str}, ensure_ascii=False, indent=2
    ), encoding="utf-8")

    if diff is not None and abs(diff) >= INTRADAY_ALERT_THRESHOLD:
        direction = "上漲" if diff > 0 else "下跌"
        msg = (f"【盤中異動】{now_str}\n"
               f"契約：{contract_label} 結算\n"
               f"盤中隱含價從 {prev_value:.0f} {direction}到 {value:.0f}（比上次查詢 {diff:+.0f} 點，"
               f"達到提醒門檻 {INTRADAY_ALERT_THRESHOLD} 點）\n"
               f"（盤中即時查詢，僅供參考，不是結算價預測紀錄）")
        print(msg)
        send_email(f"【盤中異動】TXO 隱含價{direction} {abs(diff):.0f} 點 → {value:.0f}（{today:%H:%M}）", msg)

    git_commit_and_push(f"盤中PCP {now_str} {contract_label} {value}")


def send_email(subject, body):
    """用 Gmail SMTP 寄一封通知信給自己，讓手機上的 Gmail app 推播出來。
    設定檔不存在或內容不完整時，只印出警告、不讓整支腳本因為寄信失敗而中斷。"""
    if DRY_RUN:
        print(f"（dry-run：不寄信。標題：{subject}）")
        return False
    if not EMAIL_CONFIG_FILE.exists():
        print(f"（找不到 {EMAIL_CONFIG_FILE.name}，略過寄信。請照說明建立這個檔案。）")
        return False
    try:
        cfg = json.loads(EMAIL_CONFIG_FILE.read_text(encoding="utf-8"))
        from_email, app_password, to_email = cfg["from_email"], cfg["app_password"], cfg["to_email"]
    except (json.JSONDecodeError, KeyError) as e:
        print(f"（{EMAIL_CONFIG_FILE.name} 格式不對，略過寄信：{e}）")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_email
    msg["To"] = to_email
    msg.set_content(body + f"\n\nDashboard：{DASHBOARD_URL}"
                    + ("\n（由雲端 GitHub Actions 寄出）" if IN_CLOUD else ""))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(from_email, app_password)
            server.send_message(msg)
        print("（已寄出通知信）")
        return True
    except Exception as e:
        print(f"（寄信失敗，不影響回測紀錄本身：{e}）")
        return False


def git_run(*args):
    return subprocess.run(["git", *args], cwd=PROJECT_DIR, capture_output=True, text=True, encoding="utf-8")


def sync_remote():
    """把遠端的新 commit 併進本機（pull --rebase）。在產生任何檔案變更「之前」呼叫，這次的網頁快照
    就會疊在最新版本上。2026-12-05 發現：別的地方直接推了回補記錄到 GitHub，之後本機每次 push 都被拒絕，
    雲端 dashboard 停了好幾天。併不起來（衝突）就還原成原狀；回傳 (成功與否, 錯誤訊息)。"""
    try:
        pull = git_run("pull", "--rebase")
        if pull.returncode == 0:
            return True, ""
        git_run("rebase", "--abort")  # 沒有進行中的 rebase 時這行只會回錯誤碼，無副作用
        err = pull.stderr.strip() or pull.stdout.strip()
    except Exception as e:
        err = str(e)
    print(f"（git 同步遠端失敗，不影響主流程：{err}）")
    return False, err


def git_commit_and_push(message):
    """排程跑完後，把這次產生的變更（網頁快照、回測歷史）commit + push 回 GitHub。
    2026-09-09 發現：網頁的即時資料只存在工作目錄裡、從沒進版控，導致一次 git revert
    意外把當天排程剛同步的資料洗掉。加這個之後，每次排程跑完都會留下一個版本快照，
    之後任何 git 操作要動到這兩個檔案，都至少有紀錄可以救回來。
    這一步失敗（沒網路、git 沒設定等）不影響主流程（此時播報跟寄信都已經做完了），但 push 不上去代表
    雲端 dashboard 停在舊資料，所以要寄信通知。"""
    if DRY_RUN:
        print(f"（dry-run：不 commit/push。原本的訊息：{message}）")
        return
    try:
        shutil.copyfile(HTML_FILE, PROJECT_DIR / "index.html")
        subprocess.run(["git", "add", "TXO結算價預測 (1).html", "index.html", "backtest_history.json"],
                        cwd=PROJECT_DIR, check=True, capture_output=True, text=True, encoding="utf-8")
        # 存在的就加入、已追蹤但被刪掉的（closing 消化完 pending）也要記下刪除；兩者皆非就略過，
        # 不然 git add 會因為 pathspec 對不到檔案而整個失敗。
        extras = [p for p in GIT_EXTRA_FILES
                  if (PROJECT_DIR / p).exists() or git_run("ls-files", "--", p).stdout.strip()]
        if extras:
            subprocess.run(["git", "add", "-A", "--", *extras],
                           cwd=PROJECT_DIR, check=True, capture_output=True, text=True, encoding="utf-8")
        commit = subprocess.run(["git", "commit", "-m", message],
                                 cwd=PROJECT_DIR, capture_output=True, text=True, encoding="utf-8")
        if commit.returncode != 0:
            out = commit.stdout + commit.stderr
            if "nothing to commit" in out or "no changes added to commit" in out:
                print("（git：這次沒有變更需要 commit）")
            else:
                print(f"（git commit 失敗，不影響主流程：{commit.stderr.strip() or commit.stdout.strip()}）")
            return
        push = git_run("push")
        err = push.stderr.strip()
        if push.returncode != 0:
            # 執行期間遠端剛好又有新 commit：同步後再推一次
            ok, sync_err = sync_remote()
            if ok:
                push = git_run("push")
                err = push.stderr.strip()
            else:
                err = f"{err}\n\n同步遠端也失敗：{sync_err}"
        if push.returncode != 0:
            print(f"（已本機 commit，但 push 失敗，雲端 dashboard 沒有更新：{err}）")
            send_email("[TXO automation FAILED] dashboard push",
                       f"已在本機 commit「{message}」，但推不上 GitHub，雲端 dashboard 停在舊資料。\n\n{err}")
        else:
            print("（已自動 commit + push 這次的網頁快照與回測歷史）")
    except Exception as e:
        print(f"（git 自動 commit 失敗，不影響主流程：{e}）")


def fmt_or_dash(v):
    """None 顯示成「—」，數字四捨五入成整數字串，讓播報訊息裡不會冒出 Python 的 None 字樣。"""
    return "—" if v is None else f"{v:.0f}"


def js_round(x):
    """比照 JS 的 Math.round()：永遠四捨五入（round half up），跟 Python 內建 round() 的
    banker's rounding（round half to even）不同，避免兩邊算出差 1 點的數字。"""
    import math
    return math.floor(x + 0.5) if x >= 0 else math.ceil(x - 0.5)

OPT_DATA_URL = "https://www.taifex.com.tw/cht/3/optDataDown"
SETTLE_PRICE_URL = "https://www.taifex.com.tw/cht/5/optIndxFSP"  # 選擇權專用結算價頁面（不是期貨的 futIndxFSP，那個沒有週五 F 系列契約）
HEADERS = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/x-www-form-urlencoded"}


# ============================================================
# 資料下載與解析
# ============================================================

def http_post(url, fields, attempts=3):
    """2026-12-21 雲端 dry-run 時台期所期貨 CSV 讀取逾時一次（同一支程式幾分鐘前 0.3 秒就回來），
    所以逾時／連線錯誤時隔幾秒重試，最後一次仍失敗才把例外丟出去。"""
    data = parse.urlencode(fields).encode("utf-8")
    for i in range(attempts):
        try:
            req = request.Request(url, data=data, headers=HEADERS, method="POST")
            with request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except OSError:  # 含 TimeoutError、URLError、連線被重設
            if i == attempts - 1:
                raise
            time.sleep(5 * (i + 1))


def fetch_txo_csv(date_str):
    """下載指定日期(YYYY/MM/DD)的 TXO 選擇權盤後 CSV，回傳 {契約: {calls:{}, puts:{}, expiry: str}}。
    若當天沒有交易資料（假日、尚未公布），回傳 None。"""
    raw = http_post(OPT_DATA_URL, {
        "down_type": "1",
        "commodity_id": "TXO",
        "commodity_id2": "",
        "queryStartDate": date_str,
        "queryEndDate": date_str,
    })
    text = raw.decode("big5", errors="ignore")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return None

    header = rows[0]
    idx = {name: header.index(name) for name in
           ["契約", "到期月份(週別)", "履約價", "買賣權", "成交量", "結算價",
            "未沖銷契約數", "交易時段", "契約到期日", "開盤價", "最高價", "最低價", "收盤價",
            "最後最佳買價", "最後最佳賣價"]
           if name in header}

    def to_num(v):
        v = v.strip()
        if v in ("", "-"):
            return None
        try:
            n = float(v)
            return None if n < 0 else n
        except ValueError:
            return None

    result = {}
    for row in rows[1:]:
        if len(row) < 10:
            continue
        if row[idx["交易時段"]].strip() != "一般":
            continue
        contract = row[idx["到期月份(週別)"]].strip()
        if not contract:
            continue
        if contract not in result:
            result[contract] = {"calls": {}, "puts": {}, "expiry": row[idx["契約到期日"]].strip()}
        try:
            strike = int(float(row[idx["履約價"]]))
        except ValueError:
            continue
        entry = {
            "s": to_num(row[idx["結算價"]]),
            "v": to_num(row[idx["成交量"]]) or 0,
            "oi": to_num(row[idx["未沖銷契約數"]]) or 0,
            "b": to_num(row[idx["最後最佳買價"]]),
            "a": to_num(row[idx["最後最佳賣價"]]),
            "c": to_num(row[idx["收盤價"]]),
        }
        opt_type = row[idx["買賣權"]].strip()
        if opt_type == "買權":
            result[contract]["calls"][strike] = entry
        elif opt_type == "賣權":
            result[contract]["puts"][strike] = entry
    return result if result else None


def fetch_night_session_implied(date_str):
    """抓同一份 CSV 裡'盤後'(夜盤)列的資料，用跟日盤 PCP 隱含價一樣的公式（履約價 + 買權收盤 - 賣權收盤，
    取平均），算出夜盤的隱含現貨價，回傳 {契約: 夜盤隱含價}，供早盤播報跟日盤 PCP 隱含價比較當隔夜方向參考。
    夜盤沒有未沖銷契約數，所以不能算 Max Pain / OI重心，只能算這個。單一選擇權的原始收盤價本身沒有參考意義，
    不直接使用。"""
    raw = http_post(OPT_DATA_URL, {
        "down_type": "1",
        "commodity_id": "TXO",
        "commodity_id2": "",
        "queryStartDate": date_str,
        "queryEndDate": date_str,
    })
    text = raw.decode("big5", errors="ignore")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return {}
    header = rows[0]
    idx = {name: header.index(name) for name in
           ["到期月份(週別)", "履約價", "買賣權", "收盤價", "交易時段"] if name in header}

    by_contract = {}
    for row in rows[1:]:
        if len(row) < 10 or row[idx["交易時段"]].strip() != "盤後":
            continue
        contract = row[idx["到期月份(週別)"]].strip()
        close = row[idx["收盤價"]].strip()
        if close in ("", "-"):
            continue
        try:
            strike = int(float(row[idx["履約價"]]))
            price = float(close)
        except ValueError:
            continue
        opt_type = row[idx["買賣權"]].strip()
        by_contract.setdefault(contract, {"calls": {}, "puts": {}})
        if opt_type == "買權":
            by_contract[contract]["calls"][strike] = price
        elif opt_type == "賣權":
            by_contract[contract]["puts"][strike] = price

    result = {}
    for contract, sides in by_contract.items():
        implied = [k + sides["calls"][k] - sides["puts"][k]
                   for k in sides["calls"] if k in sides["puts"]]
        if implied:
            result[contract] = js_round(sum(implied) / len(implied))
    return result


FUT_DATA_URL = "https://www.taifex.com.tw/cht/3/futDataDown"


def fetch_tx_night_close(date_str):
    return fetch_tx_close(date_str, "盤後")


def fetch_tx_close(date_str, session):
    """session：「盤後」=夜盤、「一般」=日盤(13:45 收盤)。
    「簡單基準」用夜盤：指定日期(YYYY/MM/DD)台指期(TX)近月合約夜盤('盤後')收盤價，也就是前一晚 15:00 到當天 05:00 的最後一筆成交。
    不需要選擇權資料、也不用 Shioaji，來源是台期所期貨盤後 CSV（跟選擇權 CSV 同一個下載端點家族，夜盤歸屬日規則相同）。
    2026-11-12 歷史回補 370 個結算日顯示：Ensemble 的結算價預測誤差比這個基準大（MAE 277 vs 200 點），所以放在旁邊當對照。
    近月 = 當天檔案裡最早到期的 6 位數月份契約（排除價差單等非單式契約）。查不到或夜盤無成交回傳 None。"""
    raw = http_post(FUT_DATA_URL, {
        "down_type": "1",
        "commodity_id": "TX",
        "commodity_id2": "",
        "queryStartDate": date_str,
        "queryEndDate": date_str,
    })
    rows = list(csv.reader(io.StringIO(raw.decode("big5", errors="ignore"))))
    if len(rows) < 2:
        return None
    header = rows[0]
    try:
        i_month, i_close, i_sess = (header.index("到期月份(週別)"), header.index("收盤價"), header.index("交易時段"))
    except ValueError:
        return None
    cands = []
    for row in rows[1:]:
        if len(row) <= max(i_month, i_close, i_sess) or row[i_sess].strip() != session:
            continue
        month = row[i_month].strip()
        if not (len(month) == 6 and month.isdigit()):
            continue
        try:
            cands.append((month, float(row[i_close])))
        except ValueError:
            continue  # '-' 代表該契約夜盤沒成交
    if not cands:
        return None
    cands.sort()
    return cands[0][1]


def update_html_baseline(value, date_str):
    """把當下的簡單基準烘進網頁的 BASELINE_NOW（預測卡片顯示用）。找不到標記或寫入失敗只印警告。"""
    if not HTML_FILE.exists():
        return
    try:
        lines = HTML_FILE.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            if line.startswith("const BASELINE_NOW = "):
                lines[i] = "const BASELINE_NOW = " + json.dumps({"date": date_str, "value": value}, ensure_ascii=False) + ";"
                HTML_FILE.write_text("\n".join(lines), encoding="utf-8")
                return
        print("（網頁同步：找不到 BASELINE_NOW 標記，略過簡單基準同步。）")
    except Exception as e:
        print(f"（簡單基準同步失敗，不影響預測本身：{e}）")


def update_html_night_implied(night_map, date_str):
    """把當天的夜盤隱含價 {契約: 值} 烘進網頁的 NIGHT_IMPLIED（主預測卡片用；沒有它網頁只能退回六法 Ensemble）。
    空的 dict 也照寫，避免沿用前一天的舊值。找不到標記或寫入失敗只印警告。"""
    if not HTML_FILE.exists():
        return
    try:
        lines = HTML_FILE.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            if line.startswith("let NIGHT_IMPLIED = "):
                lines[i] = (f"let NIGHT_IMPLIED = {json.dumps(night_map)};  "
                            f"let NIGHT_IMPLIED_DATE = '{date_str}';")
                HTML_FILE.write_text("\n".join(lines), encoding="utf-8")
                return
        print("（網頁同步：找不到 NIGHT_IMPLIED 標記，略過夜盤隱含價同步。）")
    except Exception as e:
        print(f"（夜盤隱含價同步失敗，不影響預測本身：{e}）")


# ============================================================
# 9:10 更新預測 + 方向訊號小卡（2026-12-18）
# ============================================================
# 更新預測 = 清晨夜盤隱含價 + (9:00 期貨價 - 夜盤收盤價)。回測 369 個結算日：平均誤差 194 -> 158 點，每年都改善，
# 公式沒有任何要調的參數。9:00 期貨價與夜盤收盤價都讀第一公式的紙上追蹤檔，不用另外登入永豐。
# 方向訊號小卡只是顯示紙上追蹤的現況（第一公式專案的規則已凍結，回測沒有顯著優勢），不影響任何預測。

PAPER_RULES = ["1", "2", "3", "0"]  # 趨勢、夜盤殘差、雙確認、第一公式（午後順勢不在小卡上）


def paper_cost_points(price):
    """跟 first_formula_bot/paper_track.py 的 cost_points 一致：1 口微台一次來回的成本（點）。
    手續費單邊 10 元、期交稅十萬分之二（買賣各一次）、滑價每邊 1 點，微台每點 10 元。"""
    return 2 * 10 / 10 + 2 * 0.00002 * price + 2 * 1.0


def load_paper_rows():
    if not PAPER_TRACK_FILE.exists():
        return None
    with open(PAPER_TRACK_FILE, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def paper_through(rows):
    """累計損益算到哪一天：最後一筆已結算列的日期（YYYY-MM-DD），沒有就是 None。"""
    return max((r["date"] for r in rows if r["status"] == "settled"), default=None)


def paper_through_line(through):
    return f"累計至 {through[5:7]}/{through[8:10]}\n" if through else ""


def provisional_settle(stats, sig, px9, day):
    """7:00 寄信時前一個交易日那筆還沒結算（第一公式 9:05 才結算），先用期交所日盤收盤價試算
    趨勢/夜盤殘差/雙確認：方向 ×（13:45 收盤 − 9:00 價）扣成本，算法同 paper_track.settle_pending。
    第一公式有停損停利要分 K 模擬，不試算。只用在信件文字，不寫回任何紀錄。
    回傳 (新的統計, 收盤價)；抓不到收盤價回傳 None。day 是 'YYYY/MM/DD'。"""
    try:
        close = fetch_tx_close(day, "一般")
        if close is None:
            return None
        out = {k: dict(v) for k, v in stats.items()}
        for k in ("1", "2", "3"):
            d = int(float(sig[k]))
            if d:
                out[k]["n"] += 1
                out[k]["total"] += round((d * (close - float(px9)) - paper_cost_points(float(px9))) * 10)
        return out, close
    except Exception as e:
        print(f"（前一日試算略過：{e}）")
        return None


def provisional_foot(day, close):
    return (f"累計已含 {day[5:]}：用期交所日盤收盤價 {close:,.0f} 先行試算（1 口微台假設，已扣成本），"
            "9:05 第一公式才正式結算。")


def paper_stats(rows):
    """各規則已結算的筆數與累計損益（1 口微台、元、已扣成本），算法同 paper_track.rule_stats。"""
    out = {}
    for k in PAPER_RULES:
        items = [(float(r[f"g{k}"]), float(r["px9"])) for r in rows
                 if r["status"] == "settled" and r.get(f"g{k}", "") != ""]
        out[k] = {"n": len(items),
                  "total": round(sum(g - paper_cost_points(px) for g, px in items) * 10)}
    return out


def set_html_const(name, obj):
    """把網頁裡 `const NAME = ...;` 那一行整行換成新的 JSON；找不到標記只印警告。"""
    try:
        lines = HTML_FILE.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            if line.startswith(f"const {name} = "):
                lines[i] = f"const {name} = {json.dumps(obj, ensure_ascii=False)};"
                HTML_FILE.write_text("\n".join(lines), encoding="utf-8")
                return True
        print(f"（網頁同步：找不到 {name} 標記，略過。）")
    except Exception as e:
        print(f"（網頁同步 {name} 失敗，不影響主流程：{e}）")
    return False


def read_html_const(name):
    """讀網頁裡 `const NAME = {...};` 那一行的 JSON；找不到或解析失敗回傳 None。"""
    try:
        for line in HTML_FILE.read_text(encoding="utf-8").split("\n"):
            if line.startswith(f"const {name} = "):
                return json.loads(line[len(f"const {name} = "):].rstrip().rstrip(";"))
    except Exception as e:
        print(f"（讀網頁 {name} 失敗：{e}）")
    return None


def paper_text_from_html(today_str, skip_rules=()):
    """雲端讀不到筆電上的 paper_track.csv 時，改用網頁裡 9:10 寫好的 PAPER_SIGNALS（已公開在 dashboard）
    產生 7:00 的「最新一筆」段落。PAPER_SIGNALS 是 9:10 當下的訊號與累計，到隔天 7:00 之間 csv 裡
    這四條規則的內容不會再變（結算在隔天 8:05），所以內容跟讀 csv 一樣。"""
    ps = read_html_const("PAPER_SIGNALS")
    if not ps or not ps.get("asof"):
        return ""
    asof = ps["asof"].replace("-", "/")
    stale = asof < today_str
    if stale:
        head = (f"紙上追蹤方向訊號（最新一筆是 {asof}，第一公式專案；回測無顯著優勢，僅供記錄）\n"
                f"※ 今天的訊號 9:05 才會算出，這封還沒有；下面是上一個交易日的訊號。")
    else:
        head = f"紙上追蹤方向訊號（{today_str}，第一公式專案；回測無顯著優勢，僅供記錄）"
    if ps.get("status") == "skipped":
        return f"\n{head}\n{asof if stale else '今天'} 是月結算日，不記錄訊號。\n"
    word = {1: "做多", -1: "做空", 0: "不交易"}
    stats, through, prov = ps["stats"], ps.get("through"), None
    if stale and "0" in skip_rules and ps.get("status") == "pending" and ps.get("px9"):
        prov = provisional_settle(stats, ps["sig"], ps["px9"], asof)
        if prov:
            stats, through = prov[0], ps["asof"]
    lines = []
    for k, label in [("1", "趨勢"), ("2", "夜盤殘差"), ("3", "雙確認"), ("0", "第一公式")]:
        if k in skip_rules:
            continue
        st = stats[k]
        sign = "+" if st["total"] >= 0 else "-"
        lines.append(f"- {label}：{word[int(ps['sig'][k])]}　累計 {sign}{abs(st['total']):,} 元（{st['n']}/100 筆）")
    foot = ("訊號用當天 9:00 進場價計算；累計只含已結算的交易日（1 口微台假設，已扣成本），"
            + ("該筆要到下一個交易日早上才結算。" if stale or ps.get("status") == "pending" else "該筆已結算。"))
    if prov:
        foot = provisional_foot(asof, prov[1])
    return f"\n{head}\n" + paper_through_line(through) + "\n".join(lines) + f"\n{foot}\n"


def paper_signal_text(today_str, latest=False, skip_rules=()):
    """播報附的紙上追蹤段落（14:00、9:10 用當天的列；7:00 因為當天訊號 9:05 才算，latest=True 改附最新一筆）（只讀第一公式的 paper_track.csv）。
    訊號是今天 9:05 算好的；累計損益只含已結算的列，今天這筆要到下一個交易日早上才結算。
    讀不到檔或今天沒有列就回傳空字串，不影響播報。"""
    try:
        rows = load_paper_rows()
        if not rows:
            # 14:00 只能附今天的訊號：網頁上那筆不是今天（筆電 9:10 沒跑）就不附
            asof = (read_html_const("PAPER_SIGNALS") or {}).get("asof")
            if not latest and asof != today_str.replace("/", "-"):
                return ""
            return paper_text_from_html(today_str, skip_rules)
        iso = today_str.replace("/", "-")
        row = next((r for r in rows if r["date"] == iso), None)
        stale = False
        if row is None and latest:
            past = [r for r in rows if r["date"] < iso and r["status"] != "skipped"]
            row = past[-1] if past else None
            stale = row is not None
        if row is None:
            return ""
        if stale:
            head = (f"紙上追蹤方向訊號（最新一筆是 {row['date'].replace('-', '/')}，第一公式專案；回測無顯著優勢，僅供記錄）\n"
                    f"※ 今天的訊號 9:05 才會算出，這封還沒有；下面是上一個交易日的訊號。")
        else:
            head = f"紙上追蹤方向訊號（{today_str}，第一公式專案；回測無顯著優勢，僅供記錄）"
        if row["status"] == "skipped":
            return f"\n{head}\n今天是月結算日，不記錄訊號。\n"
        stats, through, prov = paper_stats(rows), paper_through(rows), None
        if stale and "0" in skip_rules and row["status"] == "pending" and row.get("px9"):
            prov = provisional_settle(stats, {k: row[f"r{k}"] for k in PAPER_RULES}, row["px9"],
                                      row["date"].replace("-", "/"))
            if prov:
                stats, through = prov[0], row["date"]
        word = {1: "做多", -1: "做空", 0: "不交易"}
        names = [("1", "趨勢"), ("2", "夜盤殘差"), ("3", "雙確認"), ("0", "第一公式")]
        lines = []
        for k, label in names:
            if k in skip_rules:
                continue
            st = stats[k]
            sign = "+" if st["total"] >= 0 else "-"
            lines.append(f"- {label}：{word[int(float(row[f'r{k}']))]}　累計 {sign}{abs(st['total']):,} 元（{st['n']}/100 筆）")
        foot = ("訊號用當天 9:00 進場價計算；累計只含已結算的交易日（1 口微台假設，已扣成本），"
                + ("該筆要到下一個交易日早上才結算。" if stale or row["status"] == "pending" else "該筆已結算。"))
        if prov:
            foot = provisional_foot(row["date"].replace("-", "/"), prov[1])
        return f"\n{head}\n" + paper_through_line(through) + "\n".join(lines) + f"\n{foot}\n"
    except Exception as e:
        print(f"（紙上追蹤段落略過：{e}）")
        return ""


def midday_job():
    """runner 在 9:10 以後執行：烘入方向訊號小卡；結算日再算 9:10 更新預測。
    今天的紙上追蹤列還沒出現（第一公式 9:05 才寄信）就回傳 False，runner 10 分鐘後重試。"""
    rows = load_paper_rows()
    if rows is None:
        print("（找不到第一公式的 paper_track.csv，略過方向訊號與 9:10 更新。）")
        return True
    today = datetime.now(TAIPEI).strftime("%Y-%m-%d")
    row = next((r for r in rows if r["date"] == today), None)
    if row is None:
        print(f"（紙上追蹤還沒有 {today} 的列，稍後重試。）")
        return False
    sync_remote()
    rows = load_paper_rows()  # sync 不會動它，但它是別的程式寫的，這裡再讀一次最新的
    row = next(r for r in rows if r["date"] == today)

    sig = {k: int(float(row[f"r{k}"])) for k in PAPER_RULES} if row["status"] != "skipped" else None
    set_html_const("PAPER_SIGNALS", {"asof": today, "status": row["status"], "sig": sig, "stats": paper_stats(rows),
                                    "through": paper_through(rows),
                                    "px9": float(row["px9"]) if row.get("px9") else None})

    note = ""
    pending_file = PROJECT_DIR / "pending_prediction.json"
    if pending_file.exists() and row["status"] != "skipped" and row.get("px9") and row.get("night_close"):
        pending = json.loads(pending_file.read_text(encoding="utf-8"))
        pred = pending["pred"]
        if pending["date"] == today.replace("-", "/") and pred.get("ns") is not None and "upd9" not in pred:
            px9, nc = float(row["px9"]), float(row["night_close"])
            upd = js_round(pred["ns"] + (px9 - nc))
            pred["upd9"] = upd
            pending_file.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
            set_html_const("INTRADAY_UPDATE", {"date": today, "contract": pending["contract"], "value": upd,
                                               "px9": px9, "night_close": nc})
            shift = px9 - nc
            msg = f"""【TXO 盤中更新】{today.replace('-', '/')} 9:10
契約：{pending['contract']}（今天結算）

更新預測：{upd}
= 清晨夜盤隱含價 {pred['ns']} + (9:00 期貨價 {px9:.0f} - 夜盤收盤 {nc:.0f})
  期貨從夜盤收盤到 9:00 {'漲' if shift > 0 else '跌' if shift < 0 else '平'} {abs(shift):.0f} 點，預測跟著平移 {upd - pred['ns']:+d} 點。

回測 369 個結算日：清晨預測平均誤差 194 點，9:00 更新後 158 點（每年都改善）。
結算價以 13:30 為準，這只是依期貨漲跌更新的盤中參考。
{paper_signal_text(today.replace('-', '/'))}"""
            print(msg)  # 2026-12-28 起不單獨寄信，由雲端第一公式那封附上
            note = f" 9:10 更新預測 {upd}"
    git_commit_and_push(f"9:10 方向訊號與更新預測 {today}{note}")
    return True


# ============================================================
# 方向訊號預覽（2026-12-29）：06:51 先給趨勢和觸發價位、8:46 補夜盤殘差與雙確認
# ============================================================
# 只寫網頁的 SIGNAL_PREVIEW，不動 PAPER_SIGNALS（那是 9:05 的正式紀錄，清晨信的前一日試算要讀它）。
# 規則同 first_formula_bot/paper_track.py（夜盤殘差門檻固定 ±20 點），和 8:46 選擇權通知的 ATR 門檻不同。
# 用期交所資料重算 2026/11/12~12/28 共 27 天，昨收、趨勢方向、夜盤收盤和紙上追蹤紀錄一致。
SIGNAL_RESID_MIN = 20
OPT_PAPER_FILE = Path(os.environ.get("OPT_PAPER_FILE") or PAPER_TRACK_FILE.with_name("opt_buyer_paper.csv"))


def _sign(x):
    return (x > 0) - (x < 0)


def is_monthly_settlement(day):
    return day.weekday() == 2 and 15 <= day.day <= 21


def near_month_close(bars, date_str, session):
    """近月合約收盤價。月結算日日盤取次月（跟第一公式用的近月連續合約一致）。"""
    months = sorted(bars.get(date_str, {}).get(session, {}))
    if session == "一般" and is_monthly_settlement(datetime.strptime(date_str, "%Y/%m/%d")):
        months = months[1:]
    return bars[date_str][session][months[0]][2] if months else None


def trend_inputs(bars, today_str):
    """回傳 (前一交易日, 昨收, 20 日均線)；資料不足回傳 None。today_str 是 'YYYY/MM/DD'。"""
    past = sorted(d for d in bars if d < today_str and "一般" in bars[d])[-20:]
    closes = [near_month_close(bars, d, "一般") for d in past]
    if len(closes) < 20 or None in closes:
        return None
    return past[-1], closes[-1], sum(closes) / len(closes)


def preview_stats(today_iso):
    """累計損益：網頁上最後一次正式紀錄，前一筆還沒結算就用期交所收盤價試算（第一公式不試算）。"""
    ps = read_html_const("PAPER_SIGNALS")
    if not ps:
        return None
    stats, through, trial = ps["stats"], ps.get("through"), None
    if ps.get("asof", "") < today_iso and ps.get("status") == "pending" and ps.get("px9") and ps.get("sig"):
        prov = provisional_settle(stats, ps["sig"], ps["px9"], ps["asof"].replace("-", "/"))
        if prov:
            stats, through, trial = prov[0], ps["asof"], ps["asof"]
    return {"stats": stats, "through": through, "trial": trial}


def signal_preview_am(day, bars=None):
    """06:51：趨勢、夜盤收盤（觸發價位由網頁算）、累計。回傳寫進網頁的內容，資料不足回傳 None。"""
    today_str, iso = day.strftime("%Y/%m/%d"), day.strftime("%Y-%m-%d")
    if bars is None:
        bars = vol_har.fetch_bars(http_post, day - timedelta(days=50), day)
    trend = trend_inputs(bars, today_str)
    totals = preview_stats(iso)
    if trend is None or totals is None:
        print("（方向訊號預覽：資料不足，略過。）")
        return None
    prev_date, prev_close, ma20 = trend
    obj = {"date": iso, "stage": "am", "monthly": is_monthly_settlement(day),
           "prev_date": prev_date.replace("/", "-"), "prev_close": prev_close, "ma20": round(ma20, 1),
           "night_close": near_month_close(bars, today_str, "盤後"), "open": None,
           "sig": {"1": _sign(prev_close - ma20), "2": None, "3": None}, **totals}
    set_html_const("SIGNAL_PREVIEW", obj)
    return obj


BUYER_PAPER_FIELDS = [
    "date", "mode", "settle_type", "expiry", "atr14", "resid_min",
    "prev_close", "ma20", "night_close", "open", "resid",
    "r1", "r2", "direction", "side",
    "atm_strike", "atm_px", "pick_strike", "is_otm",
    "pick_last", "pick_bid", "pick_ask", "pick_vol",
    "sl_pct", "est_sl_px", "est_max_risk_ntd", "note",
    "status", "entry_px", "exit_px", "exit_reason",
    "settle_fsp", "net_pts", "net_ntd", "r_mult", "data_src",
]


def sync_buyer_playbook_html(paper_path=None, html_path=BUYER_HTML_FILE):
    """把 opt_buyer_paper.csv 的最新實盤紙上追蹤紀錄注入雲端互動面板 buyer.html。"""
    pp = Path(paper_path) if paper_path else OPT_PAPER_FILE
    hp = Path(html_path)
    if not pp.exists() or not hp.exists():
        return False
    try:
        with open(pp, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            for k in BUYER_PAPER_FIELDS:
                r.setdefault(k, "")
            if not r["status"]:
                r["status"] = "no_trade" if str(r.get("direction") or "0") == "0" else "pending"
                if r["status"] == "no_trade" and not r["exit_reason"]:
                    r["exit_reason"] = "無交易"
        rows.sort(key=lambda r: r.get("date", ""))
        payload = {
            "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M"),
            "rows": rows,
        }
        html = hp.read_text(encoding="utf-8")
        pattern = r"(/\* LIVE_PAPER_DATA_START \*/\s*const LIVE_PAPER = ).*?(;\s*/\* LIVE_PAPER_DATA_END \*/)"
        if not re.search(pattern, html, flags=re.S):
            print(f"（純買方互動面板 {hp.name} 找不到 LIVE_PAPER_DATA_START 標記，略過同步。）")
            return False
        data_js = json.dumps(payload, ensure_ascii=False)
        new_html = re.sub(pattern, lambda m: f"{m.group(1)}{data_js}{m.group(2)}", html, count=1, flags=re.S)
        hp.write_text(new_html, encoding="utf-8")
        print(f"（已同步 {len(rows)} 筆實盤紙上追蹤紀錄至 {hp.name}）")
        return True
    except Exception as e:
        print(f"（純買方互動面板同步失敗，不影響主流程：{e}）")
        return False


def signal_preview_open(day):
    """8:46：用選擇權通知剛記下的 8:45 開盤價與夜盤收盤（opt_buyer_paper.csv）算夜盤殘差與雙確認。
    今天沒有那一列（出差、啟動太晚、抓不到開盤）回傳 None，網頁維持清晨版。"""
    iso = day.strftime("%Y-%m-%d")
    row = None
    if OPT_PAPER_FILE.exists():
        with open(OPT_PAPER_FILE, encoding="utf-8", newline="") as f:
            row = next((r for r in csv.DictReader(f) if r["date"] == iso), None)
    if not row or not all(row.get(k) for k in ("open", "night_close", "prev_close", "ma20")):
        print(f"（方向訊號：{OPT_PAPER_FILE.name} 沒有 {iso} 的開盤資料，不更新。）")
        return None
    base = read_html_const("SIGNAL_PREVIEW")
    if not base or base.get("date") != iso:
        totals = preview_stats(iso)
        if totals is None:
            return None
        base = {"date": iso, "monthly": is_monthly_settlement(day), "prev_date": None, **totals}
    prev_close, ma20 = float(row["prev_close"]), float(row["ma20"])
    open_px, night = float(row["open"]), float(row["night_close"])
    resid = open_px - night
    r1 = _sign(prev_close - ma20)
    r2 = _sign(resid) if abs(resid) >= SIGNAL_RESID_MIN else 0
    obj = {**base, "stage": "open", "prev_close": prev_close, "ma20": ma20, "night_close": night,
           "open": open_px, "sig": {"1": r1, "2": r2, "3": r1 if r1 == r2 else 0}}
    set_html_const("SIGNAL_PREVIEW", obj)
    return obj


BUYER_PAPER_FIELDS = [
    "date", "mode", "settle_type", "expiry", "atr14", "resid_min",
    "prev_close", "ma20", "night_close", "open", "resid",
    "r1", "r2", "direction", "side",
    "atm_strike", "atm_px", "pick_strike", "is_otm",
    "pick_last", "pick_bid", "pick_ask", "pick_vol",
    "sl_pct", "est_sl_px", "est_max_risk_ntd", "note",
    "status", "entry_px", "exit_px", "exit_reason",
    "settle_fsp", "net_pts", "net_ntd", "r_mult", "data_src",
]


def sync_buyer_playbook_html(paper_path=None, html_path=BUYER_HTML_FILE):
    """把 opt_buyer_paper.csv 的最新實盤紙上追蹤紀錄注入雲端互動面板 buyer.html。"""
    pp = Path(paper_path) if paper_path else OPT_PAPER_FILE
    hp = Path(html_path)
    if not pp.exists() or not hp.exists():
        return False
    try:
        with open(pp, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            for k in BUYER_PAPER_FIELDS:
                r.setdefault(k, "")
            if not r["status"]:
                r["status"] = "no_trade" if str(r.get("direction") or "0") == "0" else "pending"
                if r["status"] == "no_trade" and not r["exit_reason"]:
                    r["exit_reason"] = "無交易"
        rows.sort(key=lambda r: r.get("date", ""))
        payload = {
            "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M"),
            "rows": rows,
        }
        html = hp.read_text(encoding="utf-8")
        pattern = r"(/\* LIVE_PAPER_DATA_START \*/\s*const LIVE_PAPER = ).*?(;\s*/\* LIVE_PAPER_DATA_END \*/)"
        if not re.search(pattern, html, flags=re.S):
            print(f"（純買方互動面板 {hp.name} 找不到 LIVE_PAPER_DATA_START 標記，略過同步。）")
            return False
        data_js = json.dumps(payload, ensure_ascii=False)
        new_html = re.sub(pattern, lambda m: f"{m.group(1)}{data_js}{m.group(2)}", html, count=1, flags=re.S)
        hp.write_text(new_html, encoding="utf-8")
        print(f"（已同步 {len(rows)} 筆實盤紙上追蹤紀錄至 {hp.name}）")
        return True
    except Exception as e:
        print(f"（純買方互動面板同步失敗，不影響主流程：{e}）")
        return False


def fetch_settlement_prices(year, month):
    """查詢台期所「臺指選擇權（TXO）最後結算價」表，回傳 {契約: 最後結算價}。
    這個表同時涵蓋週三(W系列)、週五(F系列，2025-06-27上市)、月選共 3 種結算契約，
    不能用期貨的 futIndxFSP 頁面（那個只涵蓋 TX 期貨傳統的週三/月結算，沒有週五選擇權）。"""
    raw = http_post(SETTLE_PRICE_URL, {
        "start_year": str(year),
        "start_month": f"{month:02d}",
        "end_year": str(year),
        "end_month": f"{month:02d}",
        "commodityIds": "2",
    })
    text = raw.decode("big5", errors="ignore")
    rows = re.findall(
        r'<TD[^>]*align=middle>(\d{4}/\d{2}/\d{2})</TD>\s*<TD[^>]*align=middle>\s*([\w]+)\s*</TD>\s*<TD[^>]*align=right>([\d.]+)</TD>',
        text,
    )
    return {contract.strip(): float(price) for _date, contract, price in rows}


# ============================================================
# 5 種方法計算（對應 HTML 的 analyzeContract）
# ============================================================

def analyze_contract(data):
    calls, puts = data["calls"], data["puts"]
    all_strikes = sorted(set(calls) | set(puts))
    if not all_strikes:
        return None

    # 1) Max Pain
    pain = []
    for ts in all_strikes:
        total = 0
        for k in all_strikes:
            coi = calls.get(k, {}).get("oi", 0)
            poi = puts.get(k, {}).get("oi", 0)
            if ts > k:
                total += (ts - k) * coi
            if ts < k:
                total += (k - ts) * poi
        pain.append((ts, total))
    min_pain = min(p for _, p in pain)
    max_pain_strike = next(ts for ts, p in pain if p == min_pain)

    # 2) PCP implied price
    implied = []
    for k in all_strikes:
        cs, ps = calls.get(k, {}).get("s"), puts.get(k, {}).get("s")
        if cs and ps and cs > 0 and ps > 0:
            implied.append(k + cs - ps)
    implied_price = js_round(sum(implied) / len(implied)) if implied else None

    # 3) OI-weighted center
    call_oi_sum = sum(calls.get(k, {}).get("oi", 0) for k in all_strikes)
    put_oi_sum = sum(puts.get(k, {}).get("oi", 0) for k in all_strikes)
    call_center = js_round(sum(k * calls.get(k, {}).get("oi", 0) for k in all_strikes) / call_oi_sum) if call_oi_sum else None
    put_center = js_round(sum(k * puts.get(k, {}).get("oi", 0) for k in all_strikes) / put_oi_sum) if put_oi_sum else None
    oi_center = js_round((call_center + put_center) / 2) if call_center and put_center else None

    # 3b) Volume-weighted center
    call_v_sum = sum(calls.get(k, {}).get("v", 0) for k in all_strikes)
    put_v_sum = sum(puts.get(k, {}).get("v", 0) for k in all_strikes)
    call_vcenter = js_round(sum(k * calls.get(k, {}).get("v", 0) for k in all_strikes) / call_v_sum) if call_v_sum else None
    put_vcenter = js_round(sum(k * puts.get(k, {}).get("v", 0) for k in all_strikes) / put_v_sum) if put_v_sum else None
    vol_center = js_round((call_vcenter + put_vcenter) / 2) if call_vcenter and put_vcenter else None

    return {
        "maxPainStrike": max_pain_strike,
        "impliedPrice": implied_price,
        "oiCenter": oi_center,
        "volCenter": vol_center,
        "expiry": data["expiry"],
    }


def compute_historical_bias(history, max_pain_strike, n=10):
    if max_pain_strike is None:
        return None
    done = [r for r in history if r.get("actual") is not None and r.get("pred", {}).get("mp") is not None][-n:]
    if len(done) < 2:
        return None
    avg_bias = sum(r["actual"] - r["pred"]["mp"] for r in done) / len(done)
    return js_round(max_pain_strike + avg_bias)


def compute_weights(history, n=10):
    done = [r for r in history if r.get("actual") is not None][-n:]
    if len(done) < 2:
        return {"w1": 1/6, "w2": 1/6, "w3": 1/6, "w4": 1/6, "w5": 1/6, "w6": 1/6, "source": "equal"}

    # 只用「這個方法真的有給過預測值」的那幾筆算 MAE，不要把缺值當成誤差 0（不然一個方法
    # 還沒累積出真實預測值時，會被 inverse-MAE 誤判成「完美」，把權重拉爆）。
    # 一筆預測值都沒有的方法，直接給權重 0，不參與 inverse-MAE 計算。
    keys = ["mp", "pcp", "oi", "vw", "hb", "ns"]
    mae = []
    has_data = []
    for key in keys:
        errs = [abs(r["pred"][key] - r["actual"]) for r in done if r["pred"].get(key) is not None]
        if errs:
            mae.append(sum(errs) / len(errs))
            has_data.append(True)
        else:
            mae.append(None)
            has_data.append(False)

    eps = 1
    inv = [1 / (m + eps) if has_data[i] else 0 for i, m in enumerate(mae)]
    inv_sum = sum(inv)
    if inv_sum == 0:
        return {"w1": 1/6, "w2": 1/6, "w3": 1/6, "w4": 1/6, "w5": 1/6, "w6": 1/6, "source": "equal"}
    weights = {f"w{i+1}": inv[i] / inv_sum for i in range(6)}
    weights["source"] = f"基於近 {len(done)} 筆回測"
    return weights


def compute_ensemble(mp, pcp, oi, vw, hb, ns, weights):
    inputs = [mp, pcp, oi, vw, hb, ns]
    ws = [weights["w1"], weights["w2"], weights["w3"], weights["w4"], weights["w5"], weights["w6"]]
    total, wsum = 0, 0
    for val, w in zip(inputs, ws):
        if val is not None:
            total += val * w
            wsum += w
    return js_round(total / wsum) if wsum > 0 else None


# ============================================================
# 歷史檔讀寫
# ============================================================

def load_history():
    if HISTORY_FILE.exists():
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    return []


def save_history(history):
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")


# ============================================================
# 判斷今天是否為結算日、要結算哪個契約
# ============================================================

def find_nearest_contract(csv_data, today):
    """在 csv_data（{契約: {...expiry}}）裡找到期日 >= 今天、且最接近今天的契約。
    回傳 (contract, expiry_date)；找不到（例如資料是舊的、全部已過期）回傳 (None, None)。
    2026-09-09 起取代 find_todays_settling_contract()：預測不再限定「今天正好結算」，
    平常交易日也要能找到「最近一個還沒結算的週選」來持續更新預測。"""
    candidates = []
    for contract, data in csv_data.items():
        expiry_str = data.get("expiry", "") or ""
        if len(expiry_str) != 8:
            continue
        try:
            expiry_date = datetime.strptime(expiry_str, "%Y%m%d")
        except ValueError:
            continue
        if expiry_date.date() >= today.date():
            candidates.append((expiry_date, contract))
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1], candidates[0][0]


def fetch_latest_csv(start_date, max_back_days=5):
    """從 start_date 開始往前找最近一份有資料的 CSV（跳過假日/尚未公布的日子）。"""
    d = start_date
    for _ in range(max_back_days):
        date_str = d.strftime("%Y/%m/%d")
        data = fetch_txo_csv(date_str)
        if data:
            return date_str, data
        d -= timedelta(days=1)
    return None, None


# ============================================================
# Step 4：每個交易日兩次的預測更新播報
# 2026-09-09 改版：不再限定「今天正好結算才播報」，改成每個交易日跑兩次——
#   predict_am()：約 07:00（盤後/夜盤收盤後），用最新可得的盤後 CSV（通常是前一交易日）
#   predict_pm()：約 14:00（日盤收盤後），一定要用「今天自己」的 CSV，資料還沒公布就先跳過等重試
# 兩次都預測「最近一個還沒結算的契約」，不是只有結算日當天才有東西可報。
# 只有 predict_am() 在算出來的最近契約「到期日剛好是今天」時，才會寫 pending_prediction.json
# 給 closing_report() 用——這樣回測書籍仍然只在真正的結算日才會有記錄（維持原本的設計），
# predict_pm() 純粹是資訊性的更新，完全不碰 pending_prediction.json，兩者不會互相覆蓋。
# ============================================================

def generate_prediction_report(session_label, use_today_csv, save_pending):
    sync_remote()
    today = datetime.now(TAIPEI)

    if use_today_csv:
        date_str = today.strftime("%Y/%m/%d")
        data = fetch_txo_csv(date_str)
        if not data:
            print(f"{date_str} 的盤後 CSV 尚未公布，稍後排程會再試一次，暫不播報。")
            return False
    else:
        date_str, data = fetch_latest_csv(today)
        if not data:
            print("找不到最近的盤後 CSV，無法產生播報。")
            return False

    contract, expiry_date = find_nearest_contract(data, today)
    if not contract:
        print(f"{date_str} 的 CSV 裡找不到任何尚未到期的契約，略過播報。")
        return False
    is_settlement_today = expiry_date.date() == today.date()

    update_html_snapshot(data, date_str)
    sync_bt_history_to_html()

    analysis = analyze_contract(data[contract])
    history = load_history()
    weights = compute_weights(history)
    hb = compute_historical_bias(history, analysis["maxPainStrike"])

    # 注意：要用「今天」的日期查夜盤，不是 date_str。台期所的夜盤歸屬日規則是
    # 「T-1 15:00 ~ T 05:00」算在 T 的盤後資料裡，所以「今天開盤前的那個晚上」要查今天的檔案
    # （2026-08-26 實測發現查錯日期的 bug）。
    night_map = fetch_night_session_implied(today.strftime("%Y/%m/%d"))
    night_implied = night_map.get(contract)
    update_html_night_implied(night_map, today.strftime("%Y/%m/%d"))

    ens = compute_ensemble(analysis["maxPainStrike"], analysis["impliedPrice"],
                            analysis["oiCenter"], analysis["volCenter"], hb, night_implied, weights)

    # 主預測（2026-12-09 起）：用夜盤隱含價，沒有夜盤資料才退回六法 Ensemble。
    # 逐筆回放 355 個結算日，平均誤差 207 點，六法 Ensemble 是 295 點。
    main = night_implied if night_implied is not None else ens
    main_label = "夜盤隱含價" if night_implied is not None else "無夜盤資料，改用六法 Ensemble"
    stale_note = ""
    if use_today_csv and night_implied is not None:
        stale_note = (f"\n※ 夜盤是今天清晨收盤的資料，還沒反映今天日盤；"
                      f"今天日盤收盤的 PCP隱含價是 {fmt_or_dash(analysis['impliedPrice'])}")

    # 簡單基準：台指期夜盤收盤（不納入 Ensemble，只當對照；抓不到不影響主流程）
    baseline = None
    try:
        baseline = fetch_tx_night_close(today.strftime("%Y/%m/%d"))
    except Exception as e:
        print(f"（簡單基準（台指期夜盤收盤）抓取失敗，不影響預測：{e}）")
    if baseline is not None:
        update_html_baseline(js_round(baseline), today.strftime("%Y/%m/%d"))

    if save_pending and not is_market_holiday(today):  # 清晨那次順便更新方向訊號預覽
        try:
            signal_preview_am(today)
        except Exception as e:
            print(f"（方向訊號預覽略過，不影響預測：{e}）")

    if night_implied is None:
        night_line = "（無夜盤資料可算隱含價，可能夜盤成交清淡）"
    elif analysis["impliedPrice"] is not None:
        chg = night_implied - analysis["impliedPrice"]
        direction = "漲" if chg > 0 else ("跌" if chg < 0 else "平")
        night_line = (f"夜盤隱含價比日盤 PCP隱含價 "
                      f"{analysis['impliedPrice']} {direction} {abs(chg):.0f} 點")
    else:
        night_line = ""

    broker_context = format_broker_context(get_broker_context(date_str))
    contract_line = (f"{contract}（今天結算，用 {date_str} 資料計算）" if is_settlement_today
                      else f"{contract}（{expiry_date.strftime('%m/%d')} 結算，用 {date_str} 資料計算）")

    # 波動預測只放 7:00 那封（用今天清晨收盤的夜盤）
    vol_block = "" if use_today_csv else vol_har.vol_text(today.strftime('%Y/%m/%d'),
                                                        PROJECT_DIR / vol_har.HISTORY_NAME, http_post)
    paper_block = paper_signal_text(today.strftime('%Y/%m/%d'), latest=not use_today_csv,
                                     skip_rules=("0",) if not use_today_csv else ())
    msg = f"""【TXO {session_label}播報】{today.strftime('%Y/%m/%d')}
最近待結算契約：{contract_line}

主預測（{main_label}）：{fmt_or_dash(main)}{stale_note}

參考：六法 Ensemble {fmt_or_dash(ens)}
- Max Pain：{fmt_or_dash(analysis['maxPainStrike'])}（權重 {weights['w1']*100:.0f}%）
- PCP隱含：{fmt_or_dash(analysis['impliedPrice'])}（權重 {weights['w2']*100:.0f}%）
- OI重心：{fmt_or_dash(analysis['oiCenter'])}（權重 {weights['w3']*100:.0f}%）
- 成交量加權：{fmt_or_dash(analysis['volCenter'])}（權重 {weights['w4']*100:.0f}%）
- 歷史偏誤修正：{fmt_or_dash(hb)}（權重 {weights['w5']*100:.0f}%）
- 夜盤隱含價：{fmt_or_dash(night_implied)}（權重 {weights['w6']*100:.0f}%）{'　' + night_line if night_line else ''}
- 簡單基準（台指期夜盤收盤，不納入 Ensemble）：{fmt_or_dash(js_round(baseline) if baseline is not None else None)}

權重依據：{weights['source']}
{broker_context}{vol_block}{paper_block}
"""
    print(msg)
    if save_pending:  # 只有 am：不寄信，存成報告給 08:46 那封附上（這個檔案是公開的，不放券商報告摘要）
        sent = False
        save_am_report(today, contract, is_settlement_today, main, night_implied,
                       msg.replace(broker_context, "") if broker_context else msg)
        mark_am_done(today)
    else:
        sent = send_email(f"【TXO {session_label}播報】{contract}{'（今天結算）' if is_settlement_today else ''}", msg)
    if use_today_csv and sent:
        mark_job_done("pm", today)

    if is_settlement_today and save_pending:
        pending = {
            "date": today.strftime("%Y/%m/%d"),
            "contract": contract,
            "pred": {
                "mp": analysis["maxPainStrike"],
                "pcp": analysis["impliedPrice"],
                "oi": analysis["oiCenter"],
                "vw": analysis["volCenter"],
                "hb": hb,
                "ns": night_implied,
                "ens": ens,
                "main": main,
                "bn": js_round(baseline) if baseline is not None else None,
            },
            "actual": None,
        }
        pending_file = PROJECT_DIR / "pending_prediction.json"
        pending_file.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
        print("（今天是這個契約的結算日，已存下預測值供盤後結算比對）")

    git_commit_and_push(f"{session_label} {today.strftime('%Y/%m/%d')} {contract}")
    return True


def is_market_holiday(day):
    """週末或休市日回傳 True。判斷只寫在 market_day.py，所有專案共用。"""
    return market_day.is_closed(day)


def write_market_today(day):
    """清晨由雲端寫出「今天有沒有開盤」並推上 GitHub，其他專案都讀這一份。"""
    iso = day.strftime("%Y-%m-%d")
    days = json.loads(MARKET_HOLIDAYS_FILE.read_text(encoding="utf-8")).get(str(day.year))
    if days is None:
        print(f"::warning::{MARKET_HOLIDAYS_FILE.name} 還沒有 {day.year} 年，今天只用週末判斷")
    closed = day.weekday() >= 5 or iso in (days or [])
    rec = {"date": iso, "open": not closed, "reason": "休市日" if closed else ""}
    try:
        old = json.loads(MARKET_TODAY_FILE.read_text(encoding="utf-8"))
    except Exception:
        old = {}
    if old.get("date") == iso and old.get("suspected"):
        rec["suspected"] = old["suspected"]
    if rec == old or DRY_RUN:
        return
    MARKET_TODAY_FILE.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    git_commit_and_push(f"今天{'休市' if closed else '有開盤'} {iso}")


def push_suspected():
    """早上那班發現完全沒有 K 棒時，把「疑似臨時休市」寫進 market_today.json。沒有標記就什麼都不做。"""
    iso = datetime.now(TAIPEI).strftime("%Y-%m-%d")
    mark = market_day._read(market_day.SUSPECT) or {}
    if mark.get("date") != iso:
        print("今天沒有疑似休市標記。")
        return
    MARKET_TODAY_FILE.write_text(json.dumps({"date": iso, "open": True, "reason": "", "suspected": mark["by"]},
                                            ensure_ascii=False, indent=2), encoding="utf-8")
    git_commit_and_push(f"疑似臨時休市 {iso}")


def close_day(iso, reason):
    """確定臨時休市（颱風假）：補進年度清單並推上 GitHub，所有專案下一次檢查就會停。"""
    datetime.strptime(iso, "%Y-%m-%d")
    ok, err = sync_remote()
    if not ok:
        sys.exit(f"同步 GitHub 失敗，沒有寫入：{err}")
    data = json.loads(MARKET_HOLIDAYS_FILE.read_text(encoding="utf-8"))
    data[iso[:4]] = sorted(set(data.get(iso[:4], [])) | {iso})
    MARKET_HOLIDAYS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if iso == datetime.now(TAIPEI).strftime("%Y-%m-%d"):
        MARKET_TODAY_FILE.write_text(json.dumps({"date": iso, "open": False, "reason": reason},
                                                ensure_ascii=False, indent=2), encoding="utf-8")
    git_commit_and_push(f"休市 {iso} {reason}")


def am_done_today(day):
    """am_done.json 記的是今天就回傳記錄（dict），否則 None。"""
    try:
        rec = json.loads(AM_DONE_FILE.read_text(encoding="utf-8"))
        return rec if rec.get("date") == day.strftime("%Y/%m/%d") else None
    except Exception:
        return None


def save_am_report(day, contract, settle_today, main, ns, body):
    """清晨預測存檔；ns、settle_today 給 9:05 那封算結算日的更新預測用。"""
    if DRY_RUN:
        print(f"（dry-run：不寫 {AM_REPORT_FILE.name}）")
        return
    AM_REPORT_FILE.write_text(json.dumps({
        "date": day.strftime("%Y/%m/%d"), "contract": contract, "settle_today": settle_today,
        "main": main, "ns": ns, "body": body.strip(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def mark_am_done(day):
    if DRY_RUN:
        print("（dry-run：不寫 am_done.json）")
        return
    AM_DONE_FILE.write_text(json.dumps({
        "date": day.strftime("%Y/%m/%d"),
        "by": "cloud" if IN_CLOUD else "laptop",
        "at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def job_done_today(name, day):
    """am / pm / closing 今天是否已經有人寄出；有就回傳記錄（dict），否則 None。"""
    if name == "am":
        return am_done_today(day)
    try:
        rec = json.loads(AFTERNOON_DONE_FILE.read_text(encoding="utf-8")).get(name) or {}
        return rec if rec.get("date") == day.strftime("%Y/%m/%d") else None
    except Exception:
        return None


def mark_job_done(name, day):
    """記下今天的 pm / closing 已寄出（只在信真的寄出後呼叫）。"""
    if DRY_RUN:
        print(f"（dry-run：不寫 {AFTERNOON_DONE_FILE.name}）")
        return
    try:
        data = json.loads(AFTERNOON_DONE_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data[name] = {
        "date": day.strftime("%Y/%m/%d"),
        "by": "cloud" if IN_CLOUD else "laptop",
        "at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
    }
    AFTERNOON_DONE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def settlement_date():
    """今天需要做 closing 就回傳今天的日期字串，否則回傳 pending 裡的日期或 None。
    結算已記錄（pending 已刪）也算需要：信可能還沒寄出，由 job_done_today 判斷要不要補寄。"""
    today_str = datetime.now(TAIPEI).strftime("%Y/%m/%d")
    if any(r["date"] == today_str and r.get("actual") is not None for r in load_history()):
        return today_str
    try:
        return json.loads((PROJECT_DIR / "pending_prediction.json").read_text(encoding="utf-8")).get("date")
    except Exception:
        return None


def collect_mail(func):
    """執行 func，但把它要寄的信攔下來回傳 (標題, 內文)，沒有要寄就回傳 None。
    對 func 來說等於「信沒寄出」，所以不會標記完成；中途當掉時照原本的補寄流程走。失敗通知信照寄。"""
    box, real = [], send_email

    def hold(subject, body):
        if subject.startswith("[TXO automation FAILED]"):
            return real(subject, body)
        box.append((subject, body))
        return False

    globals()["send_email"] = hold
    try:
        func()
    except Exception as e:
        print(f"{getattr(func, '__name__', func)} 發生例外，稍後重試：{e!r}")
    finally:
        globals()["send_email"] = real
    return box[-1] if box else None


def send_held(held, now):
    """把攔下來的 pm / closing 併成一封寄出；寄成功才標記完成並推上 GitHub。"""
    if not held:
        return False
    names = [n for n in ("closing", "pm") if n in held]
    subject = held[names[0]][0]
    body = "\n\n".join(held[n][1].strip() if i == 0 else
                       "────────────\n以下是今天日盤收盤資料（結算價公布前算出，供對照）\n\n" + held[n][1].strip()
                       for i, n in enumerate(names))
    if not send_email(subject, body):
        return False
    for n in names:
        mark_job_done(n, now)
    git_commit_and_push(f"下午播報已寄出 {now:%Y/%m/%d}")
    return True


def afternoon_backup():
    """本機 16:00 的檢查（opt-notice-cloud 的 local_backup.py 呼叫）：雲端都寄了就結束，缺的才補寄一次。
    成功回傳 True；失敗時最後一行印出原因，給警示信用。"""
    now = datetime.now(TAIPEI)
    if is_market_holiday(now) or market_day.suspected(now):
        print("今天休市或疑似臨時休市，沒有下午的信。")
        return True
    sync_remote()
    jobs = {"pm": predict_pm}
    if settlement_date() == now.strftime("%Y/%m/%d"):
        jobs["closing"] = closing_report
    label = {"pm": "日盤收盤資料", "closing": "結算價"}

    def missing():
        return [n for n in jobs if not job_done_today(n, now)]
    need = missing()
    if not need:
        print("雲端已寄出")
        return True
    held = {n: m for n in need if (m := collect_mail(jobs[n]))}
    sync_remote()
    need = missing()
    if not need:
        print("雲端剛剛已寄出")
        return True
    if any(n not in held for n in need):
        print("抓不到" + "、".join(label[n] for n in need if n not in held) + "（台期所可能還沒公布），沒有補寄")
        return False
    if not send_held({n: held[n] for n in need}, now):
        print("資料有抓到，但信寄不出去")
        return False
    print("已由本機補寄")
    return True


def cloud_quarterly_review():
    """每季一次，跟著下午那班寄；失敗不影響當天播報，隔天會再試。"""
    try:
        before = REVIEW_STATE_FILE.read_text(encoding="utf-8") if REVIEW_STATE_FILE.exists() else ""
        if quarterly_review() and REVIEW_STATE_FILE.exists() and REVIEW_STATE_FILE.read_text(encoding="utf-8") != before:
            git_commit_and_push("季檢視已寄出")
    except Exception as e:
        print(f"（季檢視略過，明天再試：{e!r}）")


def afternoon_cloud(sleep_sec=600):
    """GitHub Actions 進入點：14:00 起每 10 分鐘試 pm。結算日等 15:00 的結算價，兩段併成一封；
    到 MERGE_UNTIL 還等不到就把已有的先寄，另一段照舊單獨寄。都寄出就結束。
    提早觸發（13:50 前）或休市直接結束。時間到還沒完成回傳 False，讓 workflow 標紅；筆電 15:30 起會接手。"""
    now = datetime.now(TAIPEI)
    if is_market_holiday(now):
        print(f"{now:%Y/%m/%d} 休市，不跑下午播報。")
        return True
    if now.strftime("%Y/%m/%d") < AFTERNOON_CLOUD_FROM and not DRY_RUN:
        print(f"雲端下午播報從 {AFTERNOON_CLOUD_FROM} 開始，今天仍由筆電做。")
        return True
    if (now.hour, now.minute) < (13, 50) and not DRY_RUN:
        print("還沒到 13:50，不跑下午播報。")
        return True
    held = {}
    while True:
        sync_remote()
        now = datetime.now(TAIPEI)
        hm, today_str = (now.hour, now.minute), now.strftime("%Y/%m/%d")
        if (not DRY_RUN and settlement_date() == today_str
                and not job_done_today("pm", now) and not job_done_today("closing", now)):
            if hm < MERGE_UNTIL:
                for name, func, start in (("pm", predict_pm, (14, 0)), ("closing", closing_report, (15, 0))):
                    if hm >= start and name not in held:
                        mail = collect_mail(func)
                        if mail:
                            held[name] = mail
                if len(held) < 2 or not send_held(held, now):
                    print(f"結算日合併中：已備妥 {list(held)}，{sleep_sec} 秒後再試。", flush=True)
                    time.sleep(sleep_sec)
                    continue
            else:
                send_held(held, now)  # 先寄已備妥的；沒寄成的由下面的單獨流程補
        jobs = [("pm", predict_pm, (14, 0), (18, 0))]
        if settlement_date() == today_str:
            jobs.append(("closing", closing_report, (15, 0), (19, 0)))
        waiting, missed = [], []
        for name, func, start, end in jobs:
            done = job_done_today(name, now)
            if done:
                print(f"今天的 {name} 已經由 {done.get('by')} 在 {done.get('at')} 寄出。")
                continue
            if hm >= end:
                missed.append(name)
                continue
            if hm >= start:
                try:
                    func()
                except Exception as e:
                    print(f"{name} 發生例外，稍後重試：{e!r}")
                if DRY_RUN or job_done_today(name, now):
                    continue
            waiting.append(name)
        if DRY_RUN or not waiting:
            if missed and market_day.suspected(now):
                print(f"今天疑似臨時休市，沒有收盤資料是正常的：{missed}")
                return True
            if missed:
                print(f"::error::時間窗已過仍未寄出：{missed}")
            if not missed:
                cloud_quarterly_review()
            return not missed
        print(f"等待中：{waiting}，{sleep_sec} 秒後再試。", flush=True)
        time.sleep(sleep_sec)


def predict_am_cloud():
    """GitHub Actions 排程進入點：休市日或今天已經有人寄過 am 就直接結束（回傳 True 表示不用重試）。"""
    today = datetime.now(TAIPEI)
    sync_remote()
    try:
        write_market_today(today)
    except Exception as e:
        print(f"::warning::market_today.json 沒寫成，其他專案會改看年度清單：{e!r}")
    if is_market_holiday(today):
        print(f"{today:%Y/%m/%d} 休市，不跑 am。")
        return True
    done = am_done_today(today)
    if done:
        print(f"今天的 am 已經由 {done.get('by')} 在 {done.get('at')} 寄出，略過。")
        return True
    return predict_am()


def predict_am():
    """約 07:00 執行：盤後/夜盤收盤後的預測更新。save_pending=True——只有這個時段的執行
    會在結算日寫 pending_prediction.json 給 closing_report() 用。"""
    return generate_prediction_report("盤後收盤", use_today_csv=False, save_pending=True)


def predict_pm():
    """約 14:00 執行：日盤收盤後的預測更新，一定要用當天自己的 CSV（還沒公布就先跳過等重試）。
    save_pending=False——2026-09-09 發現：這個時段如果也寫 pending_prediction.json，
    跟它自己的 14:00/14:30/15:00 重試、以及 closing_report() 的 15:00/16:00/17:00 重試
    時間點重疊，可能出現「回測先消化掉早上那筆並刪除檔案，這裡的重試又重新寫一份新的，
    回測下一次重試又把它當成新資料再記一次」的重複記錄。只讓 predict_am() 寫這個檔案就
    不會有這個問題，predict_pm() 純粹是資訊性更新。"""
    return generate_prediction_report("早盤收盤", use_today_csv=True, save_pending=False)


METHOD_NAMES = {"mp": "Max Pain", "pcp": "PCP隱含", "oi": "OI重心",
                 "vw": "成交量加權", "hb": "歷史偏誤修正", "ns": "夜盤隱含價"}
POSITION_BASED = {"mp", "oi", "vw"}   # 部位型：反映前一天收盤的舊部位
FORWARD_LOOKING = {"pcp", "ns"}       # 前瞻型：反映即時/接近結算時點的市場預期


def build_discrepancy_report(record, history, n=10):
    """比對這次結算誤差跟近期回測歷史，判斷趨勢、方法排名，產生類似人工分析的差異報告文字。
    邏輯是把 2026-08-26/08-28 兩次手動分析時用的推論方式（趨勢盤中部位型方法系統性落後、
    比較近期哪個方法最準）寫成規則，不是每次都重新用 LLM 分析。"""
    pred, actual = record["pred"], record["actual"]
    errs = {k: (pred[k] - actual) for k in METHOD_NAMES if pred.get(k) is not None}
    lines = []

    # 1) 這次表現排名
    ranked_this = sorted(errs.items(), key=lambda kv: abs(kv[1]))
    if ranked_this:
        best_key, best_err = ranked_this[0]
        worst_key, worst_err = ranked_this[-1]
        lines.append(f"這次最準：{METHOD_NAMES[best_key]}（誤差 {best_err:+.0f} 點）；"
                     f"最差：{METHOD_NAMES[worst_key]}（誤差 {worst_err:+.0f} 點）")

    # 2) 趨勢判斷：看最近幾次「已結算」的實際價格是否連續同向
    done = [r for r in history if r.get("actual") is not None]
    recent_actuals = [r["actual"] for r in done[-4:]]
    trend = None
    if len(recent_actuals) >= 3:
        diffs = [recent_actuals[i + 1] - recent_actuals[i] for i in range(len(recent_actuals) - 1)]
        if all(d > 0 for d in diffs):
            trend = "up"
        elif all(d < 0 for d in diffs):
            trend = "down"
    if trend == "up":
        lines.append(f"近 {len(recent_actuals)} 個結算日連續上漲（{recent_actuals[0]:.0f} → {recent_actuals[-1]:.0f}），屬於連續趨勢盤。")
    elif trend == "down":
        lines.append(f"近 {len(recent_actuals)} 個結算日連續下跌（{recent_actuals[0]:.0f} → {recent_actuals[-1]:.0f}），屬於連續趨勢盤。")

    # 3) 部位型 vs 前瞻型 系統性偏差判斷（只在確認是趨勢盤時才下這個結論，避免亂歸因）
    if trend is not None and errs:
        pos_errs = [errs[k] for k in errs if k in POSITION_BASED]
        fwd_errs = [errs[k] for k in errs if k in FORWARD_LOOKING]
        if pos_errs and fwd_errs:
            pos_avg = sum(pos_errs) / len(pos_errs)
            fwd_avg = sum(fwd_errs) / len(fwd_errs)
            if abs(pos_avg) > abs(fwd_avg) * 1.3:
                direction = "低估" if pos_avg < 0 else "高估"
                lines.append(f"部位型方法（Max Pain/OI重心/成交量加權）平均{direction} {abs(pos_avg):.0f} 點，"
                             f"比前瞻型方法（PCP隱含/夜盤隱含價，平均誤差 {fwd_avg:+.0f} 點）差不少——"
                             f"符合「連續趨勢盤時部位型方法系統性落後」的已知模式。")

    # 4) 近期（近 n 筆）各方法平均表現排名
    window = done[-n:]
    if len(window) >= 2:
        method_mae = {}
        for key in METHOD_NAMES:
            vals = [abs(r["pred"][key] - r["actual"]) for r in window if r["pred"].get(key) is not None]
            if vals:
                method_mae[key] = sum(vals) / len(vals)
        if method_mae:
            best_recent = min(method_mae, key=method_mae.get)
            worst_recent = max(method_mae, key=method_mae.get)
            lines.append(f"近 {len(window)} 筆回測平均表現：「{METHOD_NAMES[best_recent]}」最好"
                         f"（平均誤差 {method_mae[best_recent]:.0f} 點），"
                         f"「{METHOD_NAMES[worst_recent]}」最差（平均誤差 {method_mae[worst_recent]:.0f} 點）。")

    return "\n".join(f"- {l}" for l in lines) if lines else "（回測紀錄還不夠多，之後累積更多筆才能看出趨勢）"


# ============================================================
# Step 5：盤後結算播報
# ============================================================
# 重試策略：不在單一次執行裡用 time.sleep() 卡著等（雲端排程 session 一次執行時間有限，
# 不適合裡面睡 1-2 小時），改成排程本身在收盤後那個時段設定多個觸發時間點（例如
# 15:00 / 16:00 / 17:00），每次執行只試一次；已經記錄過的話會自動跳過，不會重複入帳。

def send_closing_mail(record, history, today):
    """產生並寄出結算信；寄成功才記 closing 已完成。history 要已包含 record。"""
    pred, settle_price, contract = record["pred"], record["actual"], record["contract"]
    errs = {k: (pred[k] - settle_price if pred.get(k) is not None else None) for k in ["mp", "pcp", "oi", "vw", "hb", "ns", "ens", "bn", "upd9"]}
    # 2026-12-09 之前存的預測沒有 main，當時的主預測就是 Ensemble
    main = pred.get("main", pred.get("ens"))
    errs["main"] = main - settle_price if main is not None else None

    new_weights = compute_weights(history)
    discrepancy = build_discrepancy_report(record, history)
    broker_context = format_broker_context(get_broker_context(record["date"]))

    def fmt(v):
        return "—" if v is None else f"{v:+.0f}"

    upd_line = f"- 9:10 更新預測（{pred['upd9']}）：{fmt(errs['upd9'])}\n" if pred.get("upd9") is not None else ""
    msg = f"""【TXO 結算日盤後播報】{today.strftime('%Y/%m/%d')}
契約：{contract}　實際結算價：{settle_price:.0f}

主預測：{fmt_or_dash(main)}　誤差 {fmt(errs['main'])}

各方法誤差（預測 - 實際）：
- Max Pain：{fmt(errs['mp'])}
- PCP隱含：{fmt(errs['pcp'])}
- OI重心：{fmt(errs['oi'])}
- 成交量加權：{fmt(errs['vw'])}
- 歷史偏誤修正：{fmt(errs['hb'])}
- 夜盤隱含價：{fmt(errs['ns'])}
- 六法 Ensemble：{fmt(errs['ens'])}
- 簡單基準（台指期夜盤收盤）：{fmt(errs['bn'])}
{upd_line}
六法 Ensemble 權重（參考）：MP {new_weights['w1']*100:.0f}% / PCP {new_weights['w2']*100:.0f}% / OI {new_weights['w3']*100:.0f}% / 量加權 {new_weights['w4']*100:.0f}% / 偏誤修正 {new_weights['w5']*100:.0f}% / 夜盤 {new_weights['w6']*100:.0f}%
（{new_weights['source']}）

【差異分析】
{discrepancy}
{broker_context}
"""
    print(msg)
    sent = send_email(f"【TXO盤後播報】{contract} 結算 {settle_price:.0f}", msg)
    if sent:
        mark_job_done("closing", today)


def closing_report(max_retries=1, retry_interval_sec=0):
    sync_remote()
    pending_file = PROJECT_DIR / "pending_prediction.json"
    if not pending_file.exists():
        # 可能是同一天稍早已經成功執行過（pending 用完會被刪除），檢查歷史檔避免誤判成失敗
        history = load_history()
        today_str = datetime.now(TAIPEI).strftime("%Y/%m/%d")
        record = next((r for r in history if r["date"] == today_str and r.get("actual") is not None), None)
        if record is not None:
            now = datetime.now(TAIPEI)
            if job_done_today("closing", now):
                print(f"今天（{today_str}）的盤後結算已經記錄過了，不用重複執行。")
                return True
            # 結算記錄了但信沒寄出（寄信失敗，或記錄的那一邊沒有寄信設定）：只補寄信，不重複記錄
            print(f"今天（{today_str}）的盤後結算已記錄，但信還沒寄出，補寄。")
            send_closing_mail(record, history, now)
            git_commit_and_push(f"盤後結算補寄信 {today_str}")
            return True
        else:
            print("找不到今天的早盤預測紀錄（pending_prediction.json），無法產生盤後播報。請確認早盤播報有先執行過、且有 commit/push 回 repo。")
        return False

    pending = json.loads(pending_file.read_text(encoding="utf-8"))
    contract = pending["contract"]
    today = datetime.now(TAIPEI)

    settle_price = None
    for attempt in range(max_retries):
        prices = fetch_settlement_prices(today.year, today.month)
        if contract in prices:
            settle_price = prices[contract]
            break
        if attempt < max_retries - 1:
            time.sleep(retry_interval_sec)

    if settle_price is None:
        print(f"今天（{contract}）的結算價目前還查不到，稍後排程會再試一次。如果到收盤後好幾個小時都還是這樣，可能要手動上台期所官網確認。")
        return False

    history = load_history()
    record = {**pending, "actual": settle_price}
    history.append(record)
    save_history(history)
    sync_bt_history_to_html()

    send_closing_mail(record, history, today)
    pending_file.unlink()

    git_commit_and_push(f"盤後結算 {record['date']} {contract} 實際{settle_price:.0f}")
    return True


# ============================================================
# 季檢視報告（2026-12-09 定的規則，之後照表操作，不要看到結果才改標準）
# ============================================================
# 每季：看主預測、簡單基準、六法 Ensemble 的平均誤差，只看不改。
# 觸發重評（看最近 REVIEW_WINDOW 次結算）：主預測誤差超過簡單基準的 REVIEW_BASELINE_RATIO 倍，或輸給六法。
# 每年（寄第四季報告時）：做一次完整回放重評。
# 結算/夜盤制度改變、資料來源異常這類觸發無法自動判斷。

def previous_quarter(day):
    q = (day.month - 1) // 3 + 1
    return (day.year - 1, 4) if q == 1 else (day.year, q - 1)


def build_review(history, year, quarter):
    """回傳 (信件標題, 內文)。只用到該季季末為止的紀錄，晚幾天寄結果也一樣。"""
    end = f"{year}/{quarter * 3:02d}/31"
    start = f"{year}/{quarter * 3 - 2:02d}/01"
    rows = []
    for r in history:
        p = r.get("pred", {})
        main = p["ns"] if p.get("ns") is not None else p.get("ens")  # 主預測的規則
        act = r.get("actual")
        if not act or r["date"] > end or None in (main, p.get("bn"), p.get("ens")):
            continue
        em, eb, ee = abs(main - act), abs(p["bn"] - act), abs(p["ens"] - act)
        rows.append((r["date"], bool(r.get("backfilled")), em, eb, ee,
                     em / act * 100, eb / act * 100, ee / act * 100))

    def mae(part):
        return [sum(x[i] for x in part) / len(part) for i in (2, 3, 4)]

    def line(label, part):
        if not part:
            return f"- {label}：沒有紀錄"
        m, b, e = mae(part)
        mp, bp, ep = [sum(x[i] for x in part) / len(part) for i in (5, 6, 7)]
        return (f"- {label}（{len(part)} 筆，{part[0][0]}~{part[-1][0]}）："
                f"主預測 {m:.0f} ({mp:.2f}%)｜簡單基準 {b:.0f} ({bp:.2f}%)｜六法 {e:.0f} ({ep:.2f}%)｜主預測÷基準 {m / b:.2f}")

    recent = rows[-REVIEW_WINDOW:]
    reasons = []
    if len(recent) < REVIEW_WINDOW:
        verdict = f"紀錄不足 {REVIEW_WINDOW} 筆，這次不判斷"
    else:
        m, b, e = mae(recent)
        if m > b * REVIEW_BASELINE_RATIO:
            reasons.append(f"主預測誤差是簡單基準的 {m / b:.2f} 倍（門檻 {REVIEW_BASELINE_RATIO}）")
        if m > e:
            reasons.append(f"主預測（{m:.0f}）輸給六法 Ensemble（{e:.0f}）")
        verdict = "建議重評：" + "；".join(reasons) if reasons else "正常，主預測維持夜盤隱含價"

    live = [(abs(r["pred"]["upd9"] - r["actual"]),
             abs((r["pred"]["ns"] if r["pred"].get("ns") is not None else r["pred"]["ens"]) - r["actual"]),
             r["actual"])
            for r in history if r.get("pred", {}).get("upd9") is not None and r.get("actual")
            and r["date"] <= end]
    upd_line = (f"\n9:10 更新預測實際入帳 {len(live)} 筆："
                f"更新後 {sum(x[0] for x in live) / len(live):.0f} ({sum(x[0] / x[2] * 100 for x in live) / len(live):.2f}%)｜"
                f"同樣這幾筆的清晨預測 {sum(x[1] for x in live) / len(live):.0f} ({sum(x[1] / x[2] * 100 for x in live) / len(live):.2f}%)（回測是 158 vs 194）\n"
                if len(live) >= 5 else "")
    tag = "需重評" if reasons else ("年度重評" if quarter == 4 else "")
    subject = f"【TXO 季檢視{'｜' + tag if tag else ''}】{year} Q{quarter}"
    annual = "\n※ 第四季同時是年度重評時點：請找 Claude 做一次完整回放，決定要不要換方法。\n" if quarter == 4 else ""
    body = f"""【TXO 季檢視】{year} Q{quarter}
結論：{verdict}
{annual}
平均誤差（點 / MAPE%，越小越好）
{line('本季', [x for x in rows if x[0] >= start])}
{line(f'近 {REVIEW_WINDOW} 筆（判斷依據）', recent)}
{line('近 100 筆', rows[-100:])}

{upd_line}近 {REVIEW_WINDOW} 筆裡有 {sum(x[1] for x in recent)} 筆是事後回補重建的紀錄。
誤差大小跟著行情波動走，請看彼此的相對值，不要跟前幾季的點數比。
自動檢查不到的情況：結算或夜盤制度改變、資料來源異常，遇到時不必等下一季。
"""
    return subject, body


def quarterly_review():
    """新的一季開始後寄上一季的檢視報告，每季一次。寄失敗回傳 False（runner 稍後重試）。"""
    year, quarter = previous_quarter(datetime.now(TAIPEI))
    label = f"{year}Q{quarter}"
    try:
        sent = json.loads(REVIEW_STATE_FILE.read_text(encoding="utf-8")).get("last", "")
    except Exception:
        sent = ""
    if sent >= label:
        return True
    sync_remote()
    subject, body = build_review(load_history(), year, quarter)
    print(body)
    if not send_email(subject, body):
        return False
    REVIEW_STATE_FILE.write_text(json.dumps({"last": label}), encoding="utf-8")
    return True


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "predict_am":
        predict_am()
    elif mode == "predict_am_cloud":  # GitHub Actions 用；失敗回傳非 0，讓 workflow 標紅並通知
        sys.exit(0 if predict_am_cloud() else 1)
    elif mode == "afternoon_cloud":  # GitHub Actions 用：下午的 pm + closing
        sys.exit(0 if afternoon_cloud() else 1)
    elif mode == "predict_pm":
        predict_pm()
    elif mode == "closing":
        closing_report()
    elif mode == "intraday_pcp":
        intraday_pcp_check()
    elif mode in ("midday", "signals_open") and is_market_holiday(datetime.now(TAIPEI)):
        print("今天休市，不更新網頁。")
    elif mode == "afternoon_backup":  # 本機 16:00 檢查，缺信才補寄
        sys.exit(0 if afternoon_backup() else 1)
    elif mode == "push_suspected":  # opt-notice-cloud 早上那班最後呼叫
        push_suspected()
    elif mode == "close_day" and len(sys.argv) == 4:  # 颱風假：python txo_automation.py close_day 2027-07-10 颱風假
        close_day(sys.argv[2], sys.argv[3])
    elif mode == "midday":  # 手動補跑 9:10 的方向訊號與更新預測
        midday_job()
    elif mode == "signals_open":  # 8:46 選擇權通知之後更新夜盤殘差、雙確認與純買方互動面板
        today = datetime.now(TAIPEI)
        sync_remote()
        updated_sig = bool(signal_preview_open(today))
        updated_buyer = bool(sync_buyer_playbook_html())
        if updated_sig or updated_buyer:
            git_commit_and_push(f"8:46 方向訊號與純買方面板 {today:%Y-%m-%d}")
    elif mode == "review":  # 只預覽目前這一季的檢視報告，不寄信、不記錄
        today = datetime.now(TAIPEI)
        print("\n".join(build_review(load_history(), today.year, (today.month - 1) // 3 + 1)))
    else:
        print("用法：python txo_automation.py [predict_am|predict_am_cloud|predict_pm|closing|afternoon_cloud|intraday_pcp|review|midday|signals_open|push_suspected|close_day 日期 原因]")
        sys.exit(1)
