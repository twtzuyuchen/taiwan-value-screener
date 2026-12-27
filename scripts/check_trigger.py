"""觸發式排程的輕量檢查：決定今天要不要跑全量低估值篩選。

規則（任一成立才跑）：
  a) 崩盤觸發：加權指數收盤較 5 個交易日前跌幅 >= 8%；
  b) VIX 恐慌觸發：美股 VIX 最近一個已收盤交易日 >= 40，
     或 VIX >= 30 且加權指數 5 個交易日跌幅 >= 5%；
  c) 保底：距上次成功執行 >= 30 天（含首次無狀態紀錄）。
a、b 共用 10 個交易日冷卻，避免恐慌期間天天全量掃描。

VIX 只當「全球恐慌、值得提前掃描」的輔助訊號，不當買賣訊號：
歷史回測（1990-2026）VIX 觸及 30／40 後標普與台股後續報酬
確實偏高，但 VIX 跌到 14 就賣出會錯過後續漲幅、長期大幅
落後大盤，故不採「VIX 14 賣出」。VIX >= 30 單獨出現太頻繁
（2000 年後台股交易日口徑約每年 3.3 次冷卻後事件），
所以 30 要搭配台股已跌 5%，40 才單獨觸發。

指數資料源：Yahoo Finance chart API（^TWII）優先，失敗 fallback
台灣證交所 FMTQIK 月資料。VIX 資料源：Yahoo（^VIX）優先，
失敗 fallback CBOE 官方 VIX_History.csv；VIX 抓不到或資料
超過 7 天未更新時只忽略 VIX 條件，其餘規則照常。
加權指數兩源都失敗時，保底到期仍跑，否則不跑並印警告
（不讓檢查失敗變成天天全量燒額度）。

只用標準函式庫，不新增相依套件。狀態存 trigger_state.json，
全量成功部署後由 workflow 以 --record 更新並 commit 回 repo
（本 repo 結果原本只走 Pages artifact，狀態檔是唯一新增的 commit）。

用法：
  python scripts/check_trigger.py                 # 檢查，輸出 should_run/reason
  python scripts/check_trigger.py --record crash  # 成功後更新狀態檔
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import urllib.request

CRASH_DROP = -0.08          # 5 個交易日跌幅門檻
VIX_PANIC = 30.0            # VIX 恐慌門檻（需搭配台股跌幅）
VIX_PANIC_HIGH = 40.0       # VIX 極端恐慌門檻（單獨觸發）
VIX_TW_DROP = -0.05         # VIX >= 30 時要求的台股 5 交易日跌幅
VIX_MAX_AGE_DAYS = 7        # VIX 資料超過此天數視為過期、忽略
LOOKBACK_TRADING_DAYS = 5
COOLDOWN_TRADING_DAYS = 10  # 崩盤觸發後冷卻（超過才可再觸發）
BASELINE_DAYS = 30          # 保底間隔（日曆天）
EPS = 1e-9                  # 恰 -8% 的浮點誤差容忍

YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII"
             "?range=3mo&interval=1d")
TWSE_URL = ("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK"
            "?date={yyyymm}01&response=json")
VIX_YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX"
                 "?range=1mo&interval=1d")
VIX_CBOE_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
TAIPEI = dt.timezone(dt.timedelta(hours=8))


def _http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_get_text(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_yahoo(get_json=_http_get_json, url=YAHOO_URL):
    """回傳 [(date, close), ...] 依日期排序。"""
    data = get_json(url)
    result = data["chart"]["result"][0]
    stamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    series = []
    for ts, close in zip(stamps, closes):
        if close is None:
            continue
        day = dt.datetime.fromtimestamp(ts, tz=TAIPEI).date()
        series.append((day, float(close)))
    return _clean(series)


def _parse_twse_month(payload):
    fields = payload.get("fields") or []
    close_idx = next((i for i, f in enumerate(fields) if "加權" in f), 4)
    series = []
    for row in payload.get("data") or []:
        # 日期為民國年：115/12/24
        y, m, d = (int(x) for x in row[0].split("/"))
        close = float(str(row[close_idx]).replace(",", ""))
        series.append((dt.date(y + 1911, m, d), close))
    return series


def fetch_twse(get_json=_http_get_json, today=None):
    """抓本月＋上月 FMTQIK，湊足 5 交易日回看與冷卻計算所需長度。"""
    today = today or dt.datetime.now(TAIPEI).date()
    first = today.replace(day=1)
    prev = (first - dt.timedelta(days=1)).replace(day=1)
    series = []
    for month in (prev, first):
        payload = get_json(TWSE_URL.format(yyyymm=month.strftime("%Y%m")))
        series += _parse_twse_month(payload)
    return _clean(series)


def _clean(series):
    by_day = {day: close for day, close in series if close and close > 0}
    return sorted(by_day.items())


def fetch_index_series(today=None):
    """Yahoo 優先、證交所 fallback；都失敗回傳 None。"""
    for name, fn in (("Yahoo", lambda: fetch_yahoo()),
                     ("證交所 FMTQIK", lambda: fetch_twse(today=today))):
        try:
            series = fn()
            if len(series) >= LOOKBACK_TRADING_DAYS + 1:
                return series
            print(f"警告：{name} 指數資料不足（{len(series)} 筆）")
        except Exception as exc:  # noqa: BLE001 - 檢查腳本不因抓取失敗崩潰
            print(f"警告：{name} 指數抓取失敗：{exc}")
    return None


def parse_cboe_vix_csv(text):
    """CBOE VIX_History.csv（DATE,OPEN,HIGH,LOW,CLOSE）-> [(date, close)]。"""
    series = []
    for line in text.splitlines()[1:]:
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            day = dt.datetime.strptime(parts[0], "%m/%d/%Y").date()
            series.append((day, float(parts[4])))
        except ValueError:
            continue
    return _clean(series)


def fetch_vix(get_json=_http_get_json, get_text=_http_get_text):
    """回傳最近一個已收盤美股交易日的 (date, VIX close)；抓不到回 None。

    台北下午檢查時，美股當日尚未開盤，Yahoo 最新一筆即前一個
    美股交易日收盤。VIX 只是輔助訊號，失敗時回 None 忽略即可，
    不影響崩盤與保底判定。
    """
    today = dt.datetime.now(TAIPEI).date()
    for name, fn in (("Yahoo ^VIX", lambda: fetch_yahoo(get_json, VIX_YAHOO_URL)),
                     ("CBOE", lambda: parse_cboe_vix_csv(get_text(VIX_CBOE_URL)))):
        try:
            # 只取已收盤的美股交易日（日期早於台北今天），不用盤中值
            series = [(d, c) for d, c in fn() if d < today]
            if series:
                return series[-1]
            print(f"警告：{name} VIX 資料為空")
        except Exception as exc:  # noqa: BLE001 - 輔助訊號失敗不擋主規則
            print(f"警告：{name} VIX 抓取失敗：{exc}")
    return None


def vix_panic(vix, ret_5d, today):
    """VIX 恐慌條件是否成立。vix 為 (date, close) 或 None。"""
    if not vix:
        return False
    vix_date, vix_close = vix
    if not (0 <= (today - vix_date).days <= VIX_MAX_AGE_DAYS):
        return False
    if vix_close >= VIX_PANIC_HIGH:
        return True
    return vix_close >= VIX_PANIC and ret_5d <= VIX_TW_DROP + EPS


def load_state(path):
    try:
        state = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except Exception:  # noqa: BLE001 - 無狀態檔視為首次
        return {}


def _parse_date(value):
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def decide(series, state, today, vix=None):
    """回傳 dict：should_run / reason / return_5d / latest_date / vix。"""
    last_run = _parse_date(state.get("last_run_date"))
    baseline_due = last_run is None or (today - last_run).days >= BASELINE_DAYS

    if not series or len(series) < LOOKBACK_TRADING_DAYS + 1:
        if baseline_due:
            return {"should_run": True, "reason": "baseline",
                    "return_5d": None, "latest_date": None, "vix": vix}
        return {"should_run": False, "reason": "fetch_failed",
                "return_5d": None, "latest_date": None, "vix": vix}

    latest_date, latest_close = series[-1]
    base_close = series[-1 - LOOKBACK_TRADING_DAYS][1]
    ret = latest_close / base_close - 1

    crash = ret <= CRASH_DROP + EPS
    panic = vix_panic(vix, ret, today)
    if crash or panic:
        last_crash = _parse_date(state.get("last_crash_trigger_date"))
        if last_crash is None:
            cooldown_ok = True
        else:
            # 以交易日計：上次觸發日之後、至最新交易日為止的交易日數
            elapsed = sum(1 for day, _ in series if last_crash < day <= latest_date)
            # 觸發日早於序列範圍時 elapsed 會低估，但序列長約 3 個月，
            # 早於範圍代表遠超過冷卻期
            if last_crash < series[0][0]:
                elapsed = COOLDOWN_TRADING_DAYS + 1
            cooldown_ok = elapsed > COOLDOWN_TRADING_DAYS
        if cooldown_ok:
            return {"should_run": True,
                    "reason": "crash" if crash else "vix_panic",
                    "return_5d": ret, "latest_date": latest_date, "vix": vix}
        if baseline_due:
            return {"should_run": True, "reason": "baseline",
                    "return_5d": ret, "latest_date": latest_date, "vix": vix}
        return {"should_run": False, "reason": "crash_cooldown",
                "return_5d": ret, "latest_date": latest_date, "vix": vix}

    if baseline_due:
        return {"should_run": True, "reason": "baseline",
                "return_5d": ret, "latest_date": latest_date, "vix": vix}
    return {"should_run": False, "reason": "no_trigger",
            "return_5d": ret, "latest_date": latest_date, "vix": vix}


def record(path, reason, today):
    """全量成功後更新狀態；保底/手動不重置崩盤冷卻。"""
    state = load_state(path)
    state["last_run_date"] = today.isoformat()
    if reason in ("crash", "vix_panic"):
        # VIX 恐慌與崩盤共用冷卻，狀態欄位沿用舊名以相容既有狀態檔
        state["last_crash_trigger_date"] = today.isoformat()
    state.setdefault("last_crash_trigger_date", None)
    state["last_reason"] = reason
    pathlib.Path(path).write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return state


def main(argv=None):
    parser = argparse.ArgumentParser(description="觸發式排程檢查")
    parser.add_argument("--state", default="trigger_state.json")
    parser.add_argument("--today", default=None, help="YYYY-MM-DD，預設台北今天")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""),
                        help="GitHub event 名稱；workflow_dispatch 永遠跑")
    parser.add_argument("--record", default=None, metavar="REASON",
                        help="更新狀態檔（crash/vix_panic/baseline/manual）後結束")
    args = parser.parse_args(argv)

    today = (_parse_date(args.today) if args.today
             else dt.datetime.now(TAIPEI).date())
    if today is None:
        print(f"錯誤：--today 格式不正確：{args.today}")
        return 2

    if args.record:
        state = record(args.state, args.record, today)
        print(f"已更新狀態檔 {args.state}：{state}")
        return 0

    if args.event == "workflow_dispatch":
        result = {"should_run": True, "reason": "manual",
                  "return_5d": None, "latest_date": None, "vix": None}
    else:
        result = decide(fetch_index_series(today=today),
                        load_state(args.state), today, vix=fetch_vix())

    ret = result["return_5d"]
    ret_text = f"{ret:+.2%}" if ret is not None else "無資料"
    vix = result.get("vix")
    vix_text = f"{vix[1]:.2f}（{vix[0]}）" if vix else "無資料"
    print(f"should_run={str(result['should_run']).lower()} "
          f"reason={result['reason']} 5交易日漲跌={ret_text} "
          f"最新交易日={result['latest_date']} VIX={vix_text}")
    if result["reason"] == "fetch_failed":
        print("警告：指數抓取失敗且保底未到期，本次不跑全量")

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"should_run={str(result['should_run']).lower()}\n")
            fh.write(f"reason={result['reason']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
