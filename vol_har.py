"""台指期(TX)日盤波動預測：HAR + 夜盤振幅，給 7:00 的【TXO 盤後收盤播報】用。

預測目標是當天日盤的真實區間 TR = max(高-低, |高-昨收|, |低-昨收|)，只估震盪大小、不分方向。
模型：ln TR% = b0 + b1*ln TR%(前1日) + b2*(前5日平均) + b3*(前22日平均) + b4*ln 夜盤振幅%，
每天用當天以前的全部資料重新估計，預測值含對數偏差修正 exp(s²/2)。
2022/01~2026/12 樣本外回測（1,206 天）：平均誤差 138 點，同期 ATR14 是 168 點。

歷史存在 vol_history.json（每列 [日期, TR點, 昨收, 夜盤振幅點]），每次只向期交所補抓缺的日期。
台指期用當天成交量最大的月合約，昨收取同一合約，避開換約價差。
"""

import csv
import io
import json
import math
from datetime import datetime, timedelta

HISTORY_NAME = "vol_history.json"
FUT_DATA_URL = "https://www.taifex.com.tw/cht/3/futDataDown"
LAGS = (1, 5, 22)


def parse_bars(raw, bars):
    """期交所期貨 CSV -> bars[日期][時段][月份] = [高, 低, 收, 量]（只收單式月合約）。"""
    rows = list(csv.reader(io.StringIO(raw.decode("big5", errors="ignore"))))
    if len(rows) < 2:
        return bars
    header = rows[0]
    ix = [header.index(n) for n in ("交易日期", "到期月份(週別)", "最高價", "最低價", "收盤價", "成交量", "交易時段")]
    for r in rows[1:]:
        if len(r) <= max(ix):
            continue
        d, m, hi, lo, c, v, s = (r[i].strip() for i in ix)
        if not (len(m) == 6 and m.isdigit()):
            continue
        try:
            vol = float(v)
            hi, lo = float(hi), float(lo)
        except ValueError:
            continue
        try:
            close = float(c)
        except ValueError:
            close = None  # 夜盤列的收盤價缺漏不影響振幅
        bars.setdefault(d, {}).setdefault(s, {})[m] = [hi, lo, close, vol]
    return bars


def fetch_bars(http_post, start, end):
    bars = {}
    a = start
    while a <= end:
        b = min(a + timedelta(days=27), end)
        parse_bars(http_post(FUT_DATA_URL, {
            "down_type": "1", "commodity_id": "TX", "commodity_id2": "",
            "queryStartDate": a.strftime("%Y/%m/%d"), "queryEndDate": b.strftime("%Y/%m/%d"),
        }), bars)
        a = b + timedelta(days=1)
    return bars


def new_rows(bars, after):
    """日期 > after 且有日盤資料的列。前一日取 bars 裡的上一個日盤日。"""
    days = sorted(d for d in bars if "一般" in bars[d])
    out = []
    for p, d in zip(days, days[1:]):
        if d <= after:
            continue
        cur, prv = bars[d]["一般"], bars[p]["一般"]
        month = max(cur, key=lambda k: cur[k][3])
        if month not in prv or prv[month][2] is None:
            continue
        hi, lo = cur[month][0], cur[month][1]
        pc = prv[month][2]
        night = bars[d].get("盤後", {}).get(month)
        out.append([d, max(hi - lo, abs(hi - pc), abs(lo - pc)), pc, night[0] - night[1] if night else None])
    return out


def tonight_range(bars, today):
    """今天清晨收盤的夜盤 (振幅點, 同合約前一日日盤收盤)；沒有資料回傳 None。"""
    night = bars.get(today, {}).get("盤後")
    prev_days = sorted(d for d in bars if d < today and "一般" in bars[d])
    if not night or not prev_days:
        return None
    month = max(night, key=lambda k: night[k][3])
    prv = bars[prev_days[-1]]["一般"]
    if month not in prv or prv[month][2] is None:
        return None
    return night[month][0] - night[month][1], prv[month][2], prev_days[-1]


def _solve(a, b):
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _features(log_tr, t, night_pct):
    return [1.0] + [sum(log_tr[t - n:t]) / n for n in LAGS] + [math.log(max(night_pct, 0.01))]


def forecast_pct(rows, night_pct):
    """用 rows（當天以前的歷史）估計，回傳今天的預測 TR%。"""
    log_tr = [math.log(r[1] / r[2] * 100) for r in rows]
    xs, ys = [], []
    for t in range(max(LAGS), len(rows)):
        prior = rows[t][3] / rows[t][2] * 100 if rows[t][3] is not None else rows[t - 1][1] / rows[t - 1][2] * 100
        xs.append(_features(log_tr, t, prior))
        ys.append(log_tr[t])
    k = len(xs[0])
    xtx = [[sum(x[i] * x[j] for x in xs) for j in range(k)] for i in range(k)]
    xty = [sum(x[i] * y for x, y in zip(xs, ys)) for i in range(k)]
    beta = _solve(xtx, xty)
    resid = [y - sum(b * v for b, v in zip(beta, x)) for x, y in zip(xs, ys)]
    mean = sum(resid) / len(resid)
    s2 = sum((e - mean) ** 2 for e in resid) / len(resid)
    today = _features(log_tr, len(rows), night_pct)
    return math.exp(sum(b * v for b, v in zip(beta, today)) + s2 / 2)


def atr(rows, n=14):
    value = sum(r[1] for r in rows[:n]) / n
    for r in rows[n:]:
        value += (r[1] - value) / n
    return value


def recent_mae(rows, days=60):
    """最近 days 天的實際平均誤差（點），每天只用當天以前的資料估計。"""
    errs = []
    for t in range(len(rows) - days, len(rows)):
        d, tr, pc, night = rows[t]
        if night is None:
            continue
        errs.append(abs(forecast_pct(rows[:t], night / pc * 100) * pc / 100 - tr))
    return sum(errs) / len(errs)


def vol_text(today, path, http_post):
    """today：'YYYY/MM/DD'。回傳信件段落；任何一步失敗都回傳空字串，不影響播報。"""
    try:
        if not path.exists():
            return ""
        rows = [r for r in json.loads(path.read_text(encoding="utf-8")) if r[0] < today]
        last = rows[-1][0]
        bars = fetch_bars(http_post, datetime.strptime(last, "%Y/%m/%d"), datetime.strptime(today, "%Y/%m/%d"))
        added = [r for r in new_rows(bars, last) if r[0] < today]
        rows += added
        night = tonight_range(bars, today)
        if night is None:
            print("（波動預測略過：還沒有今天的夜盤資料。）")
            return ""
        night_range, prev_close, prev_day = night
        if rows[-1][0] != prev_day:
            print(f"（波動預測略過：歷史只到 {rows[-1][0]}，前一個交易日是 {prev_day}。）")
            return ""
        if added:
            path.write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
        pct = forecast_pct(rows, night_range / prev_close * 100)
        return (f"\n台指期今日日盤波動預測（HAR＋夜盤振幅；是台指期，不是選擇權）\n"
                f"- 預測真實區間 TR：約 {pct * prev_close / 100:,.0f} 點（{pct:.1f}%，對前一日收盤 {prev_close:,.0f}）\n"
                f"- 對照 ATR14：{atr(rows):,.0f} 點　夜盤振幅：{night_range:,.0f} 點\n"
                f"- 近 60 個交易日平均誤差：{recent_mae(rows):,.0f} 點\n"
                f"TR 含對昨收的跳空，只估震盪大小、不分漲跌方向。\n")
    except Exception as e:
        print(f"（波動預測段落略過：{e}）")
        return ""
