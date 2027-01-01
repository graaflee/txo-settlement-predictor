"""雲端 am（2026-12-21）相關邏輯的檢查：休市判斷、runner 排程、am_done 標記、紙上追蹤段落的網頁備援。
不連網、不寄信、不動 git。用法：python test_cloud_am.py
"""
import sys
import json
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import txo_automation as ta
import txo_runner as tr

ok = True


def check(name, got, want):
    global ok
    good = got == want
    ok = ok and good
    print(f"{'OK  ' if good else 'FAIL'} {name}" + ("" if good else f"\n     預期：{want!r}\n     實際：{got!r}"))


T = ta.TAIPEI

# 1) 休市判斷
check("12/25（五）行憲紀念日休市", ta.is_market_holiday(datetime(2026, 12, 25, tzinfo=T)), True)
check("12/24（四）照常開盤", ta.is_market_holiday(datetime(2026, 12, 24, tzinfo=T)), False)
check("12/26（六）週末", ta.is_market_holiday(datetime(2026, 12, 26, tzinfo=T)), True)
check("2027/1/1（五）休市", ta.is_market_holiday(datetime(2027, 1, 1, tzinfo=T)), True)
check("2028 年還沒資料→只看週末", ta.is_market_holiday(datetime(2028, 1, 3, tzinfo=T)), False)

# 2) runner 排程：休市日整天不跑
mon = datetime(2026, 12, 21, 7, 35, tzinfo=T)
check("平日 07:35 該跑 am", tr.due_jobs(mon, {}, None), ["am"])
check("休市日 07:35 什麼都不跑", tr.due_jobs(mon, {}, None, holiday=True), [])

# 3) am_done 標記
with tempfile.TemporaryDirectory() as d:
    orig = ta.AM_DONE_FILE
    ta.AM_DONE_FILE = Path(d) / "am_done.json"
    try:
        check("沒有標記檔→None", ta.am_done_today(mon), None)
        ta.mark_am_done(mon)
        rec = ta.am_done_today(mon)
        check("寫入後今天查得到", (rec or {}).get("date"), "2026/12/21")
        check("在筆電上 by=laptop", (rec or {}).get("by"), "laptop")
        check("隔天查不到", ta.am_done_today(datetime(2026, 12, 22, tzinfo=T)), None)
    finally:
        ta.AM_DONE_FILE = orig

# 4) 紙上追蹤段落：網頁 PAPER_SIGNALS 備援要跟讀 csv 的結果一模一樣
ps = ta.read_html_const("PAPER_SIGNALS")
rows = ta.load_paper_rows()
if ps and rows:
    nxt = datetime.strptime(ps["asof"], "%Y-%m-%d")
    # 用 asof 的「下一個平日」當作 7:00 那封的日期
    from datetime import timedelta
    nxt += timedelta(days=1)
    while ta.is_market_holiday(nxt):
        nxt += timedelta(days=1)
    day = nxt.strftime("%Y/%m/%d")
    from_csv = ta.paper_signal_text(day, latest=True, skip_rules=("0",))
    from_html = ta.paper_text_from_html(day, skip_rules=("0",))
    check(f"{day} 07:00 段落：網頁備援＝讀 csv", from_html, from_csv)
    check("段落沒有第一公式行", "第一公式：" in from_html, False)
    print(from_html)
else:
    print("SKIP 紙上追蹤比對（讀不到 paper_track.csv 或網頁 PAPER_SIGNALS）")

# 5) 讀不到 csv 時 paper_signal_text 會自動改用網頁
orig = ta.PAPER_TRACK_FILE
ta.PAPER_TRACK_FILE = Path(tempfile.gettempdir()) / "no_such_paper_track.csv"
try:
    txt = ta.paper_signal_text("2026/12/22", latest=True, skip_rules=("0",))
    check("讀不到 csv→仍有段落", bool(txt.strip()), True)
finally:
    ta.PAPER_TRACK_FILE = orig

# 6) 下午：備援時間、完成標記、雲端流程（全部用假的寄信與抓資料）
at = lambda h, m: datetime(2026, 12, 23, h, m, tzinfo=T)
S = {"am": True, "mid": True}
check("17:09 筆電還不接手", tr.due_jobs(at(17, 9), S, "2026/12/23"), [])
check("17:10 結算日接手 pm+closing", tr.due_jobs(at(17, 10), S, "2026/12/23"), ["pm", "closing"])
check("17:10 非結算日只有 pm", tr.due_jobs(at(17, 10), S, None), ["pm"])

SAVED = {k: getattr(ta, k) for k in ("PROJECT_DIR", "AFTERNOON_DONE_FILE", "HISTORY_FILE", "sync_remote", "git_commit_and_push",
                                     "send_email", "fetch_settlement_prices", "sync_bt_history_to_html", "predict_pm", "datetime", "time",
                                     "REVIEW_STATE_FILE", "AM_REPORT_FILE", "quarterly_review")}
with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    clock = [datetime(2026, 12, 30, 14, 0, tzinfo=T)]  # 週三結算日

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    class FakeTime:
        @staticmethod
        def sleep(sec):
            from datetime import timedelta
            clock[0] += timedelta(seconds=sec)

    mails, bodies, mail_ok = [], [], [True]

    def fake_mail(subject, body):
        mails.append((clock[0].strftime("%H:%M"), subject))
        bodies.append(body)
        return mail_ok[0]

    def fake_pm():
        if clock[0].hour == 14 and clock[0].minute < 40:
            return False
        if ta.send_email("pm", "PM內文"):
            ta.mark_job_done("pm", clock[0])
        return True

    def reset():
        mails.clear()
        bodies.clear()
        mail_ok[0] = True
        clock[0] = datetime(2026, 12, 30, 14, 0, tzinfo=T)
        (d / "afternoon_done.json").unlink(missing_ok=True)
        (d / "h.json").write_text("[]", encoding="utf-8")
        (d / "pending_prediction.json").write_text(json.dumps({"date": "2026/12/30", "contract": "X", "pred": {
            "mp": 1, "pcp": 2, "oi": 3, "vw": 4, "hb": 5, "ns": 6, "ens": 7, "main": 6, "bn": 8}, "actual": None}), encoding="utf-8")

    try:
        ta.PROJECT_DIR, ta.AFTERNOON_DONE_FILE, ta.HISTORY_FILE = d, d / "afternoon_done.json", d / "h.json"
        ta.REVIEW_STATE_FILE, ta.AM_REPORT_FILE = d / "review_state.json", d / "am_report.json"
        ta.quarterly_review = lambda: True
        ta.sync_remote = lambda: (True, "")
        ta.git_commit_and_push = lambda m: None
        ta.sync_bt_history_to_html = lambda: None
        ta.fetch_settlement_prices = lambda y, m: {"X": 10.0}
        ta.send_email, ta.predict_pm, ta.datetime, ta.time = fake_mail, fake_pm, FakeDT, FakeTime

        reset()
        check("結算日雲端成功", ta.afternoon_cloud(), True)
        check("結算日只在 15:00 寄一封合併信", mails, [("15:00", "【TXO盤後播報】X 結算 10")])
        check("合併信先結算、後收盤資料", 0 <= bodies[0].find("實際結算價：10") < bodies[0].find("PM內文"), True)
        check("兩段都標完成", [bool(ta.job_done_today(n, clock[0])) for n in ("pm", "closing")], [True, True])
        check("再跑一次不重寄", (ta.afternoon_cloud(), len(mails)), (True, 1))
        check("結算只記一筆", len(ta.load_history()), 1)

        reset()
        (d / "pending_prediction.json").unlink()
        check("非結算日只寄 pm", (ta.afternoon_cloud(), [m[1] for m in mails]), (True, ["pm"]))

        reset()
        clock[0] = datetime(2026, 12, 30, 15, 0, tzinfo=T)
        mail_ok[0] = False
        ta.closing_report()
        check("記錄了但信沒寄出→不標完成", ta.job_done_today("closing", clock[0]), None)
        check("pending 刪了仍視為今天要做 closing", ta.settlement_date(), "2026/12/30")
        mail_ok[0] = True
        ta.closing_report()
        check("另一邊補寄後標完成", bool(ta.job_done_today("closing", clock[0])), True)
        check("補寄不重複記錄", len(ta.load_history()), 1)

        reset()
        late = lambda y, m: {"X": 10.0} if clock[0].hour >= 18 else {}
        ta.fetch_settlement_prices = late
        check("結算價 18:00 才有→分開寄且各一封", (ta.afternoon_cloud(), mails),
              (True, [("17:00", "pm"), ("18:00", "【TXO盤後播報】X 結算 10")]))

        reset()
        ta.fetch_settlement_prices = lambda y, m: {"X": 10.0}
        fake = ta.send_email

        def flaky(subject, body):
            mail_ok[0] = (clock[0].hour, clock[0].minute) >= (15, 20)
            return fake(subject, body)
        ta.send_email = flaky
        check("寄信暫時失敗→15:20 補寄成功", (ta.afternoon_cloud(), mails[-1][0]), (True, "15:20"))
        check("補寄後結算仍只記一筆", len(ta.load_history()), 1)
        ta.send_email = fake

        reset()
        clock[0] = datetime(2026, 12, 30, 16, 0, tzinfo=T)
        ta.market_day.suspected = lambda day: False
        ta.fetch_settlement_prices = lambda y, m: {"X": 10.0}
        check("本機下午：結算日全缺→補一封合併信", (ta.afternoon_backup(), mails), (True, [("16:00", "【TXO盤後播報】X 結算 10")]))
        check("本機下午：已寄就不再寄", (ta.afternoon_backup(), len(mails)), (True, 1))
        reset()
        clock[0] = datetime(2026, 12, 30, 16, 0, tzinfo=T)
        ta.fetch_settlement_prices = lambda y, m: {}
        check("本機下午：結算價沒公布→不寄半封、回報失敗", (ta.afternoon_backup(), mails), (False, []))

        ta.save_am_report(clock[0], "X", True, 6, 6, "內文\n")
        rep = json.loads(ta.AM_REPORT_FILE.read_text(encoding="utf-8"))
        check("am_report 欄位", (rep["date"], rep["settle_today"], rep["ns"], rep["body"]), ("2026/12/30", True, 6, "內文"))

        reset()
        ta.fetch_settlement_prices = lambda y, m: {}
        check("結算價一直沒有→19:00 回報失敗", ta.afternoon_cloud(), False)
        check("結算價一直沒有→pm 仍有寄", [m[1] for m in mails], ["pm"])
        clock[0] = datetime(2026, 12, 30, 6, 0, tzinfo=T)
        check("太早觸發直接結束", ta.afternoon_cloud(), True)
        clock[0] = datetime(2026, 12, 25, 14, 0, tzinfo=T)
        mails.clear()
        check("休市日不寄", (ta.afternoon_cloud(), mails), (True, []))
    finally:
        for k, v in SAVED.items():
            setattr(ta, k, v)

print("\n全部通過" if ok else "\n有項目失敗")
# 5) 方向訊號預覽（06:51／8:46）：用假資料，不連網
with tempfile.TemporaryDirectory() as d:
    from datetime import timedelta
    orig = (ta.HTML_FILE, ta.OPT_PAPER_FILE, ta.fetch_tx_close)
    ta.HTML_FILE = Path(d) / "page.html"
    ta.HTML_FILE.write_text(
        'const PAPER_SIGNALS = {"asof": "2026-12-28", "status": "pending", "sig": {"1": -1, "2": -1, "3": -1, "0": 0},'
        ' "stats": {"1": {"n": 1, "total": 0}, "2": {"n": 1, "total": 0}, "3": {"n": 1, "total": 0},'
        ' "0": {"n": 1, "total": 0}}, "through": "2026-12-24", "px9": 100.0};\nconst SIGNAL_PREVIEW = null;\n',
        encoding="utf-8")
    ta.OPT_PAPER_FILE = Path(d) / "opt.csv"
    ta.fetch_tx_close = lambda day, session: 90.0
    try:
        today = datetime(2026, 12, 29, 6, 50, tzinfo=T)
        bars = {}
        for i in range(1, 31):
            day = (today - timedelta(days=i)).strftime("%Y/%m/%d")
            row = [0, 0, 100.0 if i > 1 else 80.0, 1]
            bars[day] = {"一般": {"202701": row, "202702": row}}
        bars["2026/12/29"] = {"盤後": {"202701": [0, 0, 500.0, 1]}}
        am = ta.signal_preview_am(today, bars)
        check("清晨版趨勢做空", am["sig"], {"1": -1, "2": None, "3": None})
        check("清晨版昨收與夜盤收盤", (am["prev_close"], am["night_close"]), (80.0, 500.0))
        check("清晨版累計含前一日試算", (am["through"], am["trial"], am["stats"]["1"]["n"]), ("2026-12-28", "2026-12-28", 2))
        check("第一公式不試算", am["stats"]["0"]["n"], 1)
        check("沒有開盤列→不更新", ta.signal_preview_open(today), None)

        def opened(px):
            ta.OPT_PAPER_FILE.write_text(
                f"date,open,night_close,prev_close,ma20\n2026-12-29,{px},500,80,99\n", encoding="utf-8")
            return ta.signal_preview_open(today)["sig"]

        check("開盤 -20 → 殘差、雙確認做空", opened(480), {"1": -1, "2": -1, "3": -1})
        check("開盤 -19 → 不交易", opened(481), {"1": -1, "2": 0, "3": 0})
        check("開盤 +20 → 與趨勢反向", opened(520), {"1": -1, "2": 1, "3": 0})
        check("PAPER_SIGNALS 沒被改", ta.read_html_const("PAPER_SIGNALS")["asof"], "2026-12-28")
    finally:
        ta.HTML_FILE, ta.OPT_PAPER_FILE, ta.fetch_tx_close = orig

sys.exit(0 if ok else 1)
