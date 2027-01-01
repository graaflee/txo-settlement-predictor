"""今天有沒有開盤：所有專案共用的唯一判斷。

答案只放在公開 repo graaflee/txo-settlement-predictor：
  market_holidays.json  年度休市日。補隔年、補颱風假都只改這一份（用 python txo_automation.py close_day 日期 原因）。
  market_today.json     每天清晨由雲端 am 寫出的今天結果；疑似臨時休市也記在這裡。
讀取順序：GitHub 最新版 → 上次下載的清單 → 程式旁邊的備份 → 只看週末（會印出警告）。

這個檔案的正本在 TXO 專案；private repo 裡的是原樣複本（test_market_day.py 會比對），不要在那邊改。
"""
import json
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

URL = "https://raw.githubusercontent.com/graaflee/txo-settlement-predictor/master/"
BACKUP = Path(__file__).resolve().parent / "market_holidays.json"
CACHE = Path.home() / ".market_day_holidays.json"
SUSPECT = Path.home() / ".market_day_suspect.json"  # 同一台機器上，前一支程式發現今天完全沒有資料
_memo = {}


def _iso(day):
    return day.strftime("%Y-%m-%d") if isinstance(day, (date, datetime)) else str(day).replace("/", "-")


def _fetch(name):
    """抓 GitHub 上的檔案，同一支程式 5 分鐘內不重抓。失敗回傳 None。"""
    hit = _memo.get(name)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    data = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(URL + name, timeout=8) as r:
                data = json.loads(r.read().decode("utf-8"))
            break
        except Exception as e:
            print(f"（讀不到 {name}：{type(e).__name__}）")
    _memo[name] = (time.monotonic(), data)
    return data


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _year_list(year):
    remote = _fetch("market_holidays.json")
    if remote and year in remote:
        try:
            if _read(CACHE) != remote:
                CACHE.write_text(json.dumps(remote, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        return remote[year]
    for path in (CACHE, BACKUP):
        data = _read(path)
        if data and year in data:
            print(f"（改用備份的休市日清單：{path}）")
            return data[year]
    return None


def closed_reason(day):
    """確定休市就回傳原因，有開盤回傳空字串。疑似臨時休市不算（見 suspected）。"""
    iso = _iso(day)
    if date.fromisoformat(iso).weekday() >= 5:
        return "週末"
    today = _fetch("market_today.json") or {}
    if today.get("date") == iso and today.get("open") is False:
        return today.get("reason") or "休市"
    days = _year_list(iso[:4])
    if days is None:
        print(f"（警告：休市日清單沒有 {iso[:4]} 年，只看週末；請補 TXO 專案的 market_holidays.json）")
        return ""
    return "休市日" if iso in days else ""


def is_closed(day):
    return bool(closed_reason(day))


def suspected(day):
    """今天是否有程式回報「完全沒有 K 棒」。可能是颱風假，也可能只是資料中斷，
    所以只用來避免重複寄「抓不到資料」的信；停損盯盤不可以因為這個停下來。"""
    iso = _iso(day)
    if (_read(SUSPECT) or {}).get("date") == iso:
        return True
    today = _fetch("market_today.json") or {}
    return today.get("date") == iso and bool(today.get("suspected"))


def mark_suspected(day, by):
    try:
        SUSPECT.write_text(json.dumps({"date": _iso(day), "by": by}, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        print(f"（疑似休市標記寫不進去：{e}）")
