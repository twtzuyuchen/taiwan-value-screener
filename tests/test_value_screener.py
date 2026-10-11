import sys, json, tempfile, datetime as dt, time, os
import pathlib; ROOT = pathlib.Path(__file__).resolve().parent.parent; sys.path.insert(0, str(ROOT / "scripts"))
import numpy as np, pandas as pd
import value_screener as vs

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if not cond else ""))
    if not cond: fails.append(name)

# --- helpers
check("to_float comma", vs._to_float("1,234.5") == 1234.5)
check("to_float dash", vs._to_float("--") is None and vs._to_float("") is None and vs._to_float(None) is None)
check("to_float pct", vs._to_float("3.5%") == 3.5)
check("date roc7", vs._parse_any_date("1150911") == "2026-09-11")
check("date roc slash", vs._parse_any_date("115/09/11") == "2026-09-11")
check("date iso", vs._parse_any_date("2026-09-11") == "2026-09-11")
check("date 8", vs._parse_any_date("20260911") == "2026-09-11")
check("date bad", vs._parse_any_date("abc") is None and vs._parse_any_date("1151345") is None)
check("ym", vs._parse_ym("11508") == "2026/08" and vs._parse_ym("202608") == "2026/08")
check("common stock", vs._is_common_stock("2330") and not vs._is_common_stock("0050") and not vs._is_common_stock("9103")
      and not vs._is_common_stock("00878") and not vs._is_common_stock("2330A") and vs._is_common_stock("6488"))
check("industry map", vs._industry_name("24") == "半導體" and vs._industry_name("5") == "電機機械" and vs._industry_name(None) == "未分類" and vs._industry_name("奇怪業") == "奇怪業")

# --- standardize with alternate / drifted field names
recs = [{" 證券代號 ": "2330 ", "證券名稱": "台積電", "本益比(PE)": "20.5", "股價淨值比 (PB)": "5.1", "殖利率(%)": "1.5", "日期": "1150930"},
        {" 證券代號 ": "2002", "證券名稱": "中鋼", "本益比(PE)": "", "股價淨值比 (PB)": "0.9", "殖利率(%)": "N/A", "日期": "1150930"}]
df, diag = vs.standardize(recs, "valuation")
check("drift valuation matched", not diag["unmatched"], diag["unmatched"])
check("drift valuation values", df.loc[df.code == "2330", "pe"].iloc[0] == 20.5 and pd.isna(df.loc[df.code == "2002", "pe"].iloc[0]))
check("drift code stripped", set(df.code) == {"2330", "2002"})

# revenue: yoy must not grab 累計 field; cum_yoy must grab cumulative; rev vs rev_ly distinct
rrec = [{"公司代號": "2330", "公司名稱": "台積電", "產業別": "24", "資料年月": "11509",
         "營業收入-當月營收": "100", "營業收入-上月營收": "90", "營業收入-去年當月營收": "80",
         "營業收入-上月比較增減(%)": "11.1", "營業收入-去年同月增減(%)": "25.0",
         "累計營業收入-當月累計營收": "800", "累計營業收入-去年累計營收": "700", "累計營業收入-前期比較增減(%)": "14.3"}]
rdf, rdiag = vs.standardize(rrec, "revenue")
row = rdf.iloc[0]
check("revenue yoy", row.yoy == 25.0, row.to_dict())
check("revenue cum_yoy", row.cum_yoy == 14.3, row.to_dict())
check("revenue rev", row.rev == 100 and row.rev_ly == 80, row.to_dict())
check("revenue mom", row.mom == 11.1)

# English variants for quotes
qrec = [{"Code": "2330", "TradeVolume": "1,000", "TradeValue": "500,000,000", "ClosingPrice": "600.00"}]
qdf, qd = vs.standardize(qrec, "quotes")
check("quotes ok", qdf.iloc[0].value == 5e8 and qdf.iloc[0].close == 600 and qd["unmatched"] == [], qd)
# TPEx variant
qrec2 = [{"SecuritiesCompanyCode": "6488", "Close": "500", "TradingShares": "1000", "TransactionAmount": "500000"}]
qdf2, qd2 = vs.standardize(qrec2, "quotes")
check("quotes tpex ok", qdf2.iloc[0].value == 500000 and qdf2.iloc[0].close == 500, qd2)

# empty + garbage
e, ed = vs.standardize([], "valuation")
check("empty ok", e.empty and set(ed["unmatched"]) >= {"code", "pe"})
g, gd = vs.standardize([{"foo": 1}], "valuation")
check("garbage no crash", g.empty and "code" in gd["unmatched"])

# --- fetch_raw: cache today / stale fallback
with tempfile.TemporaryDirectory() as tmp:
    calls = []
    def ok_get(url, timeout): calls.append(url); return [{"a": 1}]
    def bad_get(url, timeout): raise RuntimeError("boom")
    d1, m1 = vs.fetch_raw("x", "u", tmp, http_get=ok_get)
    check("fetch live", m1["source"] == "live" and len(d1) == 1)
    d2, m2 = vs.fetch_raw("x", "u", tmp, http_get=bad_get)
    check("fetch today cache (no http)", m2["source"] == "cache_today")
    yesterday = dt.date.today() + dt.timedelta(days=1)
    d3, m3 = vs.fetch_raw("x", "u", tmp, http_get=bad_get, today=yesterday)
    check("fetch stale fallback", m3["stale"] and m3["error"] == "boom" and len(d3) == 1, m3)
    d4, m4 = vs.fetch_raw("nope", "u", tmp, http_get=bad_get)
    check("fetch unavailable", m4["source"] == "unavailable" and d4 == [])
    d5, m5 = vs.fetch_raw("nl", "u", tmp, http_get=lambda u, t: {"error": "x"})
    check("non-list response -> unavailable", m5["source"] == "unavailable" and "不是 JSON 陣列" in (m5["error"] or ""))

# --- independent re-implementation of stage 1 for equivalence
cfg = vs._merge_cfg({}, {})
frames, raw = vs.demo_frames(["2330", "1234"], seed=3)
uni, avail = vs.build_universe(frames)
check("ETF/TDR excluded", not uni.code.isin(["0050", "9103"]).any())
check("avail all true", all(avail.values()), avail)
res = vs.screen_universe(uni, avail, cfg, ["2330", "9999"])

u = uni.copy()
liq = (u.value >= cfg["min_trade_value_ntd"]) & (u.market_cap >= cfg["min_market_cap_ntd"])
s1 = u[liq]; s2 = s1[s1.pe > 0]; s3 = s2[s2.yoy >= 0]
check("funnel n0", res["funnel"][0]["remaining"] == len(u))
check("funnel n1", res["funnel"][1]["remaining"] == len(s1))
check("funnel n2", res["funnel"][2]["remaining"] == len(s2))
check("funnel n3", res["funnel"][3]["remaining"] == len(s3))
# independent cheapness: industry-relative (>=8 peers) else market
def cheap_ref(grp_vals, higher):
    v = grp_vals.dropna()
    n = len(v)
    out = {}
    for idx, x in v.items():
        if n == 1: out[idx] = 50.0; continue
        better = (v > x).sum() if higher else (v < x).sum()
        ties = (v == x).sum()
        rank = better + (ties + 1) / 2          # average rank, 1 = cheapest
        out[idx] = (n - rank) / (n - 1) * 100
    return pd.Series(out)
pool = s2.copy()
ref = {}
for col, hi, src in (("pe", False, pool.pe.where(pool.pe > 0)), ("pb", False, pool.pb.where(pool.pb > 0)), ("dy", True, pool.dy.where(pool.dy >= 0))):
    series = cheap_ref(src, hi).reindex(pool.index)
    for ind, grp in pool.groupby("industry"):
        if ind != "未分類" and src.loc[grp.index].notna().sum() >= cfg["industry_min_peers"]:
            series.loc[grp.index] = cheap_ref(src.loc[grp.index], hi).reindex(grp.index)
    ref[col] = series
w = cfg["weights"]
num = sum(ref[k].fillna(0) * w[m] for k, m in (("pe", "pe"), ("pb", "pb"), ("dy", "yield")))
den = sum(ref[k].notna() * w[m] for k, m in (("pe", "pe"), ("pb", "pb"), ("dy", "yield")))
ref_score = (num / den).round(1)
scored = res["scored"].set_index("code")
mism = 0
for idx, r in pool.iterrows():
    a = ref_score.loc[idx]; b = scored.loc[r.code, "value_score"]
    if not (pd.isna(a) and pd.isna(b)) and abs(a - b) > 0.051: mism += 1
check("value_score matches independent impl", mism == 0, f"{mism} mismatches of {len(pool)}")
sig = ((pool.pe > 0) & (pool.pe <= cfg["max_pe"])).astype(int) + ((pool.pb > 0) & (pool.pb <= cfg["max_pb"])).astype(int) + (pool.dy >= cfg["min_dividend_yield_pct"]).astype(int)
ref_final = set(pool.loc[(sig >= cfg["min_cheap_signals"]) & (pool.yoy >= 0) & ref_score.notna(), "code"])
got_final = set(res["candidates"].code)
check("candidate set matches (capped at max)", got_final <= ref_final and (len(got_final) == min(len(ref_final), cfg["max_candidates"])), f"{len(got_final)} vs {len(ref_final)}")
check("candidates sorted by score", list(res["candidates"].value_score) == sorted(res["candidates"].value_score, reverse=True))
check("funnel n4", res["funnel"][4]["remaining"] == len(ref_final))
wr = res["watch_rows"]
check("watch rows present for found", "2330" in set(wr.code))

# --- degraded datasets
for drop in (["revenue_twse", "revenue_tpex"], ["info_twse", "info_tpex"], ["quotes_twse", "quotes_tpex"]):
    fr = {k: (v if k not in drop else v.iloc[0:0]) for k, v in frames.items()}
    u2, a2 = vs.build_universe(fr)
    r2 = vs.screen_universe(u2, a2, cfg, ["2330"])
    check(f"degrade {drop[0]}: no crash, skipped noted", len(r2["skipped_filters"]) >= 1 and r2["funnel"][-1]["remaining"] >= 0, r2["skipped_filters"])
fr = {k: v.iloc[0:0] for k, v in frames.items()}
u3, a3 = vs.build_universe(fr)
r3 = vs.screen_universe(u3, a3, cfg, ["2330"])
check("no valuation at all -> empty result no crash", u3.empty and len(r3["candidates"]) == 0)
# valuation only
fr = {k: (v if k.startswith("valuation") else v.iloc[0:0]) for k, v in frames.items()}
u4, a4 = vs.build_universe(fr)
r4 = vs.screen_universe(u4, a4, cfg, [])
check("valuation only works", len(r4["skipped_filters"]) == 3 and len(r4["candidates"]) > 0, r4["skipped_filters"])

# --- deep dive
dcfg = cfg["deep_dive"]
good = vs.demo_deep_loader(pe_map={"1101": 10.0}, pb_map={"1101": 1.0})
r = vs.deep_dive_one("1101", {"pe": 10.0, "pb": 1.0}, good, dcfg)
check("deep one runs", r["deep_done"] and r["own_pe_pct"] is not None and r["roce_latest"] is not None and r["eps_ttm"] is not None, r)
check("deep roce basis borrow", r["roce_basis"] and "借款利率" in r["roce_basis"], r["roce_basis"])
def raising(sid): raise RuntimeError("[per] FinMind 額度已用盡 (HTTP 402)")
rows = [{"code": "1101", "pe": 10, "pb": 1}, {"code": "1102", "pe": 10, "pb": 1}, {"code": "1103", "pe": 10, "pb": 1}]
calls = []
def quota_after_one(sid):
    calls.append(sid)
    if len(calls) >= 2: raise RuntimeError("[per] FinMind 額度已用盡 (HTTP 402)")
    return good(sid)
vs.run_deep_dive(rows, quota_after_one, {**dcfg, "sleep_between_stocks_sec": 0}, log=lambda *a: None)
check("quota stops further calls", len(calls) == 2 and rows[0]["deep_done"] and not rows[1]["deep_done"] and not rows[2]["deep_done"] and "額度" in rows[2]["deep_error"])
check("verdicts for failed", rows[2]["verdict"] == "未深入檢核" and rows[2]["tier"] == 3)
def other_err(sid): raise RuntimeError("timeout")
rows = [{"code": "1101", "pe": 10, "pb": 1}, {"code": "1102", "pe": 10, "pb": 1}]
vs.run_deep_dive(rows, lambda s: other_err(s) if s == "1101" else good(s), {**dcfg, "sleep_between_stocks_sec": 0}, log=lambda *a: None)
check("non-quota error doesn't stop", not rows[0]["deep_done"] and rows[1]["deep_done"])
# empty data -> unknown not fail
r = vs.deep_dive_one("1101", {"pe": 10, "pb": 1}, lambda s: {"per": pd.DataFrame(), "financial": pd.DataFrame(), "balance": pd.DataFrame()}, dcfg)
v, tier = vs.verdict_from_checks(r)
check("empty deep data -> 資料不足 tier3", v == "資料不足" and tier == 3, (v, tier))
# short history
short = lambda s: {"per": pd.DataFrame({"date": pd.date_range("2026-01-01", periods=30).strftime("%Y-%m-%d"), "PER": 10.0}), "financial": pd.DataFrame(), "balance": pd.DataFrame()}
r = vs.deep_dive_one("1101", {"pe": 10, "pb": 1}, short, dcfg)
check("short history -> None + note", r["own_pe_pct"] is None and "30" in (r["history_note"] or ""))
# verdict logic
check("verdict all pass", vs.verdict_from_checks({"deep_done": True, "chk_history": True, "chk_roce": True, "chk_eps": True}) == ("全部通過", 0))
check("verdict partial", vs.verdict_from_checks({"deep_done": True, "chk_history": True, "chk_roce": None, "chk_eps": True})[1] == 1)
check("verdict fail", vs.verdict_from_checks({"deep_done": True, "chk_history": True, "chk_roce": False, "chk_eps": None})[1] == 2)
# percentile definition: matches analyze.py per_percentile
pers = pd.Series(np.arange(1, 201, dtype=float))
perdf = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=200).strftime("%Y-%m-%d"), "PER": pers})
r = vs.deep_dive_one("1101", {"pe": 50.0, "pb": 1}, lambda s: {"per": perdf, "financial": pd.DataFrame(), "balance": pd.DataFrame()}, dcfg)
check("own pct = share of history <= current", r["own_pe_pct"] == 25.0 and r["chk_history"] is True, r["own_pe_pct"])
# ROCE fallback hurdle when no interest data
fin = pd.DataFrame([{"date": f"{y}-{m}-28", "type": "OperatingIncome", "value": 100.0} for y in range(2020, 2026) for m in ("03", "06", "09", "12")])
bal = pd.DataFrame([{"date": f"{y}-{m}-28", "type": t, "value": v} for y in range(2020, 2026) for m in ("03", "06", "09", "12") for t, v in (("TotalAssets", 3000.0), ("CurrentLiabilities", 1000.0))])
r = vs.deep_dive_one("1101", {"pe": 10, "pb": 1}, lambda s: {"per": pd.DataFrame(), "financial": fin, "balance": bal}, dcfg)
# annual ebit 400 / capital 2000 = 20%
check("ROCE fallback hurdle", abs(r["roce_latest"] - 20.0) < 0.01 and r["chk_roce"] is True and "保底" in r["roce_basis"], r)

# --- full pipeline: watchlist missing code, no_deep, flags
cfgfull = {"watchlist": [{"stock_id": "2330", "name": "台積電"}, {"stock_id": "ABCD", "name": "不存在"}], "screener": {}}
with tempfile.TemporaryDirectory() as tmp:
    res_full = vs.run_demo_screen(cfgfull, no_deep=True, log=lambda *a: None)
w9999 = [w for w in res_full["watchlist"] if w["code"] == "ABCD"][0]
check("missing watch code handled", w9999["stage1_fail"] and w9999["verdict"] == "未深入檢核")
check("no_deep → no deep done", not any(c["deep_done"] for c in res_full["candidates"]) and res_full["deep"]["enabled"] is False)
res_deep = vs.run_demo_screen(cfgfull, log=lambda *a: None)
check("deep → some done", sum(1 for c in res_deep["candidates"] if c["deep_done"]) == min(30, len(res_deep["candidates"])), sum(1 for c in res_deep["candidates"] if c["deep_done"]))
tiers = [c["tier"] for c in res_deep["candidates"]]
check("candidates sorted by tier", tiers == sorted(tiers))
# overrides tighten
res_t = vs.run_demo_screen(cfgfull, overrides={"max_pe": 5, "max_pb": 0.5, "min_dividend_yield_pct": 9, "min_cheap_signals": 3}, no_deep=True, log=lambda *a: None)
check("tighter thresholds → fewer", len(res_t["candidates"]) < len(res_full["candidates"]))
# render
with tempfile.TemporaryDirectory() as out:
    p = vs.render_value_screen(res_deep, str(ROOT / "templates"), out, is_demo=True)
    html = p.read_text(encoding="utf-8")
    check("html no leftover braces", "{{" not in html and "{%" not in html)
    check("csv written", (p.parent / "value_screen.csv").exists())
    # empty result renders
    empty_res = {**res_deep, "candidates": [], "watchlist": [], "funnel": [{"label": "x", "remaining": 0, "note": ""}]}
    p2 = vs.render_value_screen(empty_res, str(ROOT / "templates"), out, is_demo=False)
    check("empty render ok", "目前沒有股票通過" in p2.read_text(encoding="utf-8"))
    # degraded diagnostics render
    r_bad = vs.run_value_screen({"watchlist": [], "screener": {}}, out, http_get=lambda u, t: (_ for _ in ()).throw(RuntimeError("blocked")), log=lambda *a: None)
    p3 = vs.render_value_screen(r_bad, str(ROOT / "templates"), out)
    h3 = p3.read_text(encoding="utf-8")
    check("all-fail run no crash + warns", r_bad["universe_size"] == 0 and "取得 0 筆" in h3 and "blocked" in h3)

# --- finmind_client / default loader (獨立 repo 專用)
import finmind_client as fc
os.environ.pop("FINMIND_TOKEN", None)
check("token placeholder ignored", fc.resolve_token({"finmind": {"token": "YOUR_FINMIND_TOKEN"}}) == "")
check("token from config", fc.resolve_token({"finmind": {"token": "abc"}}) == "abc")
os.environ["FINMIND_TOKEN"] = "envtok"
check("token env wins", fc.resolve_token({"finmind": {"token": "abc"}}) == "envtok")
os.environ.pop("FINMIND_TOKEN")
calls = []
def fake_fetch(dataset, stock_id, start, token, **kw):
    calls.append((dataset, stock_id, token))
    return pd.DataFrame({"date": ["2026-01-01"], "PER": [10.0]})
orig = fc.fetch_dataset
fc.fetch_dataset = fake_fetch
try:
    with tempfile.TemporaryDirectory() as tmp:
        ld = vs.default_deep_loader({"finmind": {"token": "T"}}, tmp, 20)
        ld("2330"); n1 = len(calls)
        ld("2330"); n2 = len(calls)
        check("default loader fetches 3 datasets then uses cache", n1 == 3 and n2 == 3, (n1, n2))
        check("default loader passes token", all(c[2] == "T" for c in calls))
        old = time.time() - 48 * 3600
        for f in os.listdir(tmp): os.utime(os.path.join(tmp, f), (old, old))
        ld("2330")
        check("stale cache refetched", len(calls) == 6, len(calls))
finally:
    fc.fetch_dataset = orig
# 402 does not retry
import requests
class R:
    status_code = 402
orig_get = requests.get
cnt = {"n": 0}
def g402(*a, **k): cnt["n"] += 1; return R()
requests.get = g402
try:
    try: fc.fetch_dataset("TaiwanStockPER", "2330", "2020-01-01", "")
    except RuntimeError as e: msg = str(e)
    check("402 raises quota error without retry", "額度已用盡" in msg and cnt["n"] == 1, cnt)
finally:
    requests.get = orig_get
# back link rendering
with tempfile.TemporaryDirectory() as out:
    p = vs.render_value_screen(res_deep, str(ROOT / "templates"), out, output_name="index.html", back_link=None)
    h = p.read_text(encoding="utf-8")
    check("no back link when None", "回總覽頁" not in h and p.name == "index.html")
    p = vs.render_value_screen(res_deep, str(ROOT / "templates"), out, back_link="https://example.com/")
    check("back link when given", 'href="https://example.com/"' in p.read_text(encoding="utf-8"))

print("\nFAILS:", fails)
sys.exit(1 if fails else 0)
