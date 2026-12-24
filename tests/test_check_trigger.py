"""check_trigger.py 的離線單元測試（合成指數序列、網路 mock，不連網）。

跑法：python tests/test_check_trigger.py（與其他測試相同慣例，
全部通過 exit 0，任一失敗 exit 1）。
"""
import sys, json, tempfile, datetime as dt, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_trigger as ct

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if not cond else ""))
    if not cond: fails.append(name)

TODAY = dt.date(2026, 12, 24)  # 週四

def weekdays_ending(end, n):
    days, day = [], end
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day -= dt.timedelta(days=1)
    return list(reversed(days))

def series(closes, end=TODAY):
    return list(zip(weekdays_ending(end, len(closes)), closes))

# 近期跑過、未觸發的基準狀態
RECENT = {"last_run_date": "2026-12-20", "last_crash_trigger_date": None}

# 恰 -8%（100 -> 92）觸發
r = ct.decide(series([100, 99, 98, 96, 94, 92]), RECENT, TODAY)
check("exactly -8% triggers crash", r["should_run"] and r["reason"] == "crash", r)

# -7.9% 不觸發
r = ct.decide(series([100, 99, 98, 96, 94, 92.1]), RECENT, TODAY)
check("-7.9% does not trigger", not r["should_run"] and r["reason"] == "no_trigger", r)

# 冷卻內不重觸發：上次觸發在 5 個交易日前，今天又跌 >=8%
days = weekdays_ending(TODAY, 16)
closes = [110] * 10 + [100, 99, 98, 96, 94, 92]
state = {"last_run_date": days[-6].isoformat(),
         "last_crash_trigger_date": days[-6].isoformat()}
r = ct.decide(list(zip(days, closes)), state, TODAY)
check("crash within cooldown does not retrigger",
      not r["should_run"] and r["reason"] == "crash_cooldown", r)

# 冷卻後觸發：上次觸發在 11 個交易日前
state = {"last_run_date": days[-12].isoformat(),
         "last_crash_trigger_date": days[-12].isoformat()}
r = ct.decide(list(zip(days, closes)), state, TODAY)
check("crash after cooldown triggers", r["should_run"] and r["reason"] == "crash", r)

# 恰 10 個交易日仍在冷卻（要超過 10）
state = {"last_run_date": days[-11].isoformat(),
         "last_crash_trigger_date": days[-11].isoformat()}
r = ct.decide(list(zip(days, closes)), state, TODAY)
check("exactly 10 trading days still cooling down", not r["should_run"], r)

# 保底到期：距上次執行 30 天、市場平穩
state = {"last_run_date": "2026-11-24", "last_crash_trigger_date": None}
r = ct.decide(series([100, 100, 100, 100, 100, 100]), state, TODAY)
check("baseline due at 30 days", r["should_run"] and r["reason"] == "baseline", r)

# 保底未到期：29 天
state = {"last_run_date": "2026-11-25", "last_crash_trigger_date": None}
r = ct.decide(series([100, 100, 100, 100, 100, 100]), state, TODAY)
check("baseline not due at 29 days", not r["should_run"], r)

# 無狀態檔（首次）觸發保底
r = ct.decide(series([100, 100, 100, 100, 100, 100]), {}, TODAY)
check("no state triggers baseline", r["should_run"] and r["reason"] == "baseline", r)

# 抓取失敗且保底未到期：不跑
r = ct.decide(None, RECENT, TODAY)
check("fetch failed + baseline not due -> no run",
      not r["should_run"] and r["reason"] == "fetch_failed", r)

# 抓取失敗但保底到期：仍跑
r = ct.decide(None, {}, TODAY)
check("fetch failed + baseline due -> run", r["should_run"], r)

# 保底執行不重置崩盤冷卻；崩盤執行更新觸發日
with tempfile.TemporaryDirectory() as tmp:
    p = pathlib.Path(tmp) / "trigger_state.json"
    p.write_text(json.dumps({"last_run_date": "2026-11-20",
                             "last_crash_trigger_date": "2026-12-10"}))
    ct.record(p, "baseline", TODAY)
    s = json.loads(p.read_text())
    check("baseline record keeps crash date",
          s["last_run_date"] == "2026-12-24"
          and s["last_crash_trigger_date"] == "2026-12-10"
          and s["last_reason"] == "baseline", s)
    ct.record(p, "crash", TODAY)
    s = json.loads(p.read_text())
    check("crash record updates crash date",
          s["last_crash_trigger_date"] == "2026-12-24", s)

# Yahoo 解析（mock get_json，含 null close）
def fake_yahoo(url):
    base = dt.datetime(2026, 12, 17, 13, 30, tzinfo=ct.TAIPEI)
    stamps = [int((base + dt.timedelta(days=i)).timestamp()) for i in range(6)]
    return {"chart": {"result": [{"timestamp": stamps,
            "indicators": {"quote": [{"close": [100, 99, None, 96, 94, 92]}]}}]}}
s = ct.fetch_yahoo(get_json=fake_yahoo)
check("yahoo parse skips null", len(s) == 5 and s[-1][1] == 92, s)

# 證交所 FMTQIK 解析（民國年、千分位）
def fake_twse(url):
    return {"fields": ["日期", "成交股數", "成交金額", "成交筆數",
                       "發行量加權股價指數", "漲跌點數"],
            "data": [["115/12/23", "1", "2", "3", "28,000.50", "-10"],
                     ["115/12/24", "1", "2", "3", "27,500.25", "-500"]]}
s = ct.fetch_twse(get_json=fake_twse, today=TODAY)
check("twse parse roc year + commas",
      s[-1] == (dt.date(2026, 12, 24), 27500.25), s)

# 手動觸發永遠跑
rc = ct.main(["--event", "workflow_dispatch", "--state", "/nonexistent/x.json"])
check("manual dispatch always runs", rc == 0, rc)

print(f"\n{len(fails)} failures" if fails else "\nall passed")
sys.exit(1 if fails else 0)
