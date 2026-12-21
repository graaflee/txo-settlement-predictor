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
mon = datetime(2026, 12, 21, 7, 5, tzinfo=T)
check("平日 07:05 該跑 am", tr.due_jobs(mon, {}, None), ["am"])
check("休市日 07:05 什麼都不跑", tr.due_jobs(mon, {}, None, holiday=True), [])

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

print("\n全部通過" if ok else "\n有項目失敗")
sys.exit(0 if ok else 1)
