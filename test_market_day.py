"""market_day.py（所有專案共用的休市判斷）的檢查。不連網、不寄信、不動 git。用法：python test_market_day.py
本機有其他專案時，順便比對它們的 market_day.py 複本和正本是否一致。"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import market_day as md
import txo_automation as ta

ok = True


def check(name, got, want):
    global ok
    ok = ok and got == want
    print(f"{'OK  ' if got == want else 'FAIL'} {name}" + ("" if got == want else f"（預期 {want!r}，實際 {got!r}）"))


LIST = {"2027": ["2027-01-01", "2027-02-05"]}
with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    md.CACHE, md.SUSPECT, md.BACKUP = d / "cache.json", d / "s.json", d / "backup.json"
    web = {}

    def net(today=None, holidays=None):
        web.clear()
        web.update({"market_today.json": today, "market_holidays.json": holidays})
    md._fetch = lambda name: web.get(name)

    net(None, LIST)
    check("元旦休市", md.closed_reason("2027-01-01"), "休市日")
    check("農曆年休市（斜線日期也可）", md.is_closed("2027/02/05"), True)
    check("週六", md.closed_reason("2027-01-02"), "週末")
    check("1/4 有開盤", md.is_closed("2027-01-04"), False)
    net({"date": "2027-07-12", "open": False, "reason": "颱風假"}, LIST)
    check("颱風假：今天那份說休市", md.closed_reason("2027-07-12"), "颱風假")
    check("昨天的颱風假不影響今天", md.is_closed("2027-07-13"), False)
    net({"date": "2027-07-12", "open": True, "suspected": "第一公式"}, LIST)
    check("疑似休市不算休市（盯盤照跑）", (md.is_closed("2027-07-12"), md.suspected("2027-07-12")), (False, True))
    net(None, None)
    check("斷網：用上次下載的清單", md.is_closed("2027-01-01"), True)
    md.CACHE.unlink()
    md.BACKUP.write_text(json.dumps(LIST), encoding="utf-8")
    check("斷網又沒下載過：用備份", md.is_closed("2027-01-01"), True)
    check("清單沒有 2028 年：照平日並警告", md.is_closed("2028-01-03"), False)
    check("還沒標記", md.suspected("2027-07-12"), False)
    md.mark_suspected("2027-07-12", "x")
    check("同一台標記後看得到，隔天失效", (md.suspected("2027-07-12"), md.suspected("2027-07-13")), (True, False))

    from datetime import datetime
    pushed = []
    ta.MARKET_TODAY_FILE, ta.git_commit_and_push = d / "today.json", pushed.append
    at = lambda *a: datetime(*a, 6, 50, tzinfo=ta.TAIPEI)
    today = lambda: json.loads(ta.MARKET_TODAY_FILE.read_text(encoding="utf-8"))
    ta.write_market_today(at(2027, 1, 1))
    check("元旦寫出休市", today()["open"], False)
    ta.write_market_today(at(2027, 1, 4))
    ta.write_market_today(at(2027, 1, 4))
    check("1/4 寫出有開盤，重跑不重複推送", (today()["open"], len(pushed)), (True, 2))

home = Path(__file__).resolve().parent
mine = (home / "market_day.py").read_bytes().replace(b"\r\n", b"\n")
for other in ("C:/opt_notice_cloud", "C:/tw_premarket_screening"):
    p = Path(other) / "market_day.py"
    if p.exists():
        check(f"{other} 的複本和正本一致", p.read_bytes().replace(b"\r\n", b"\n") == mine, True)

print("\n全部通過" if ok else "\n有項目失敗")
sys.exit(0 if ok else 1)
