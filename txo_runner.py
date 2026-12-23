"""
TXO 自動化常駐程式：Windows 登入後自動啟動（開機啟動資料夾），取代工作排程器。

工作排程器啟動的程序在這台電腦上看不到專案資料夾（2026-09-23 起所有排程失敗），
但使用者桌面 session 裡跑的程式正常，所以改成登入後在桌面 session 常駐，自己判斷時間點執行：
  am      平日 07:30~13:30 之間，登入後第一次成功就好（預測更新；結算日會存 pending_prediction.json）
  pm      平日 15:30~18:00（雲端 14:00 起先做），每 10 分鐘試一次直到成功（日盤收盤 CSV 公布後才會成功）
  closing 平日 15:30~19:00（雲端 15:00 起先做），今天是結算日才跑，每 10 分鐘試一次直到記錄成功
  mid     平日 09:10~13:30，讀第一公式的紙上追蹤檔：更新 dashboard 方向訊號小卡；結算日再寄 9:10 更新預測
          （今天的紙上追蹤列還沒出現就每 10 分鐘重試）
  review  平日 09:00~18:00，新的一季開始後寄上一季的檢視報告（每季一次，寄過就直接結束）
失敗（丟例外）時寄信通知，每個工作每天最多寄一次。
2026-12-21 起：am 平常由 GitHub Actions 在 07:00 寄（.github/workflows/am-cloud.yml），這裡先 pull、
看 am_done.json 是今天就略過，雲端沒寄成才自己補跑。
2026-12-23 起：pm、closing 也一樣，由 afternoon-cloud.yml 先做，看 afternoon_done.json 決定要不要補跑。market_holidays.json 列的休市日整天不跑。
"""

import sys
import json
import time
import socket
import subprocess
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = PROJECT_DIR / "runner_state.json"
LOG_FILE = PROJECT_DIR / "runner.log"
LOCK_PORT = 47831
RETRY_SEC = 600
LOOP_SEC = 30

WINDOWS = {
    "am": ((7, 30), (13, 30)),
    "pm": ((15, 30), (18, 0)),
    "closing": ((15, 30), (19, 0)),
    "mid": ((9, 10), (13, 30)),
    "review": ((9, 0), (18, 0)),
}


# 台灣無日光節約，固定 UTC+8。電腦在國外或改了時區時，時間窗仍以台灣時間為準。
TAIPEI = timezone(timedelta(hours=8))


def in_window(name, now):
    start, end = WINDOWS[name]
    return start <= (now.hour, now.minute) < end


def due_jobs(now, state, pending_date, holiday=False):
    """回傳此刻該執行的工作名稱清單（純函式，方便測試）。holiday：今天是否休市（market_holidays.json）。"""
    if now.weekday() >= 5 or holiday:
        return []
    jobs = []
    for name in ("am", "mid", "pm", "closing", "review"):
        if state.get(name) or not in_window(name, now):
            continue
        if name == "closing" and pending_date != now.strftime("%Y/%m/%d"):
            continue
        jobs.append(name)
    return jobs


def log(msg):
    print(f"{datetime.now(TAIPEI):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def load_state(today):
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if state.get("date") == today:
            return state
    except Exception:
        pass
    return {"date": today}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    sys.stdout = sys.stderr = open(LOG_FILE, "a", buffering=1, encoding="utf-8")

    # 單一執行個體：綁住本機埠，已有另一份在跑就直接結束
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        log("已有另一份 runner 在執行，結束。")
        return

    # 背景執行沒有 console：避免 git 等子程序一直閃黑視窗
    _orig_run = subprocess.run

    def _quiet_run(*a, **kw):
        kw.setdefault("creationflags", 0x08000000)
        return _orig_run(*a, **kw)

    subprocess.run = _quiet_run

    sys.path.insert(0, str(PROJECT_DIR))
    import txo_automation as ta

    funcs = {"am": ta.predict_am, "pm": ta.predict_pm, "closing": ta.closing_report, "review": ta.quarterly_review, "mid": ta.midday_job}
    last_try = {}
    last_sync = 0
    log("runner 啟動")

    holiday_cache = {}
    while True:
        now = datetime.now(TAIPEI)
        today = now.strftime("%Y/%m/%d")
        state = load_state(today)
        if today not in holiday_cache:
            holiday_cache[today] = ta.is_market_holiday(now)
            if holiday_cache[today] and now.weekday() < 5:
                log("今天休市，不跑任何工作")
        # 結算日與否要看雲端寫的 pending / 結算記錄，closing 時間窗內定期先拉遠端再判斷
        if (now.weekday() < 5 and not holiday_cache[today] and not state.get("closing")
                and in_window("closing", now) and time.time() - last_sync >= RETRY_SEC):
            last_sync = time.time()
            ta.sync_remote()
        for name in due_jobs(now, state, ta.settlement_date(), holiday_cache[today]):
            if time.time() - last_try.get(name, 0) < RETRY_SEC:
                continue
            last_try[name] = time.time()
            if name in ("am", "pm", "closing"):
                # 這三個平常由 GitHub Actions 寄；先拉遠端，今天已經寄過就只標記完成。
                # 拉下來的同時也拿到雲端寫的 pending_prediction.json，後面的 mid / closing 才讀得到。
                ta.sync_remote()
                done = ta.job_done_today(name, now)
                if done:
                    state[name] = True
                    save_state(state)
                    log(f"{name} 完成（已由 {done.get('by')} 在 {done.get('at')} 寄出，略過）")
                    continue
            log(f"執行 {name}")
            try:
                ok = funcs[name]()
            except Exception:
                err = traceback.format_exc()
                log(f"{name} 發生例外：\n{err}")
                if not state.get(f"{name}_alerted"):
                    state[f"{name}_alerted"] = True
                    save_state(state)
                    ta.send_email(f"[TXO automation FAILED] {name}",
                                  f"runner 執行 {name} 時發生例外：\n\n{err}")
                continue
            if ok:
                state[name] = True
                save_state(state)
                log(f"{name} 完成")
            else:
                log(f"{name} 尚未成功（資料可能還沒公布），稍後重試")
        time.sleep(LOOP_SEC)


if __name__ == "__main__":
    main()
