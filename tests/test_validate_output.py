"""validate_output.py 的單元測試（合成 HTML／CSV，不連網）。

跑法：python tests/test_validate_output.py（與 test_value_screener.py 相同慣例，
全部通過 exit 0，任一失敗 exit 1）。
"""
import sys, tempfile, datetime as dt, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import validate_output as vo

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if not cond else ""))
    if not cond: fails.append(name)

TODAY = dt.date(2026, 12, 24)  # 週四

def make_html(generated="2026-12-24 19:35", data_date="2026-12-24", universe=1680,
              candidates=12, extra=""):
    meta_date = f"｜估值資料日期：{data_date}" if data_date else ""
    empty_note = ("<div>目前沒有股票通過全部篩選條件（或資料集取得失敗，見上方提醒）。"
                  "</div>" if candidates == 0 else "")
    body = (f"<div class='meta'>產出時間：{generated}{meta_date}｜全市場普通股 {universe} 檔</div>"
            f"<h2>2. 候選清單（{candidates} 檔）</h2>{empty_note}{extra}")
    # 補足長度到 min_html_bytes 以上，模擬真實頁面大小
    return "<html><body>" + body + "<!--" + "x" * 12000 + "--></body></html>"

def make_csv(codes):
    lines = ["代號,名稱,市場"] + [f"{c},示範{c},上市" for c in codes]
    return "\n".join(lines) + "\n"

def run(html, csv_text, **kw):
    with tempfile.TemporaryDirectory() as tmp:
        hp = pathlib.Path(tmp) / "index.html"
        cp = pathlib.Path(tmp) / "value_screen.csv"
        if html is not None: hp.write_text(html, encoding="utf-8")
        if csv_text is not None: cp.write_text(csv_text, encoding="utf-8-sig")
        return vo.validate(hp, cp, today=TODAY, **kw)

codes12 = [str(1101 + i) for i in range(12)]

# 正常產出
errs, s = run(make_html(), make_csv(codes12 + ["2330"]))  # CSV 另含未入選自選股
check("normal output passes", errs == [], errs)
check("summary parsed", s["universe_size"] == 1680 and s["candidates"] == 12 and s["csv_rows"] == 13, s)

# 真的 0 檔入選（資料正常）→ 通過
errs, s = run(make_html(candidates=0), make_csv(["2330", "2317"]))
check("zero candidates with healthy data passes", errs == [], errs)

# 0 檔但資料集失敗 → 紅燈（與上一項區分）
errs, _ = run(make_html(candidates=0, extra="<b>資料／條件提醒：</b>以下資料集取得 0 筆：valuation_twse"),
              make_csv([]))
check("zero candidates from fetch failure fails", any("降級" in e for e in errs), errs)

# 部分抓取：只剩單一市場
errs, _ = run(make_html(universe=860), make_csv(codes12))
check("partial universe fails", any("部分資料" in e for e in errs), errs)

# 資料日期過舊／缺失／未來
errs, _ = run(make_html(data_date="2026-12-10"), make_csv(codes12))
check("stale data_date fails", any("超過" in e for e in errs), errs)
errs, _ = run(make_html(data_date=None), make_csv(codes12))
check("missing data_date fails", any("沒有估值資料日期" in e for e in errs), errs)
errs, _ = run(make_html(data_date="2026-12-25"), make_csv(codes12))
check("future data_date fails", any("未來" in e for e in errs), errs)
# 週末＋連假容忍：資料日期 4 天前仍通過
errs, _ = run(make_html(data_date="2026-12-20"), make_csv(codes12))
check("data_date within holiday window passes", errs == [], errs)

# 產出時間不是今天
errs, _ = run(make_html(generated="2026-12-22 19:35"), make_csv(codes12))
check("old generated_at fails", any("不是今天" in e for e in errs), errs)

# 降級提醒各型
for marker in vo.DEGRADED_MARKERS:
    errs, _ = run(make_html(extra=f"<div>{marker}</div>"), make_csv(codes12))
    check(f"degraded marker fails: {marker}", errs != [], errs)

# 示範資料頁
errs, _ = run(make_html(extra="<div>⚠ 這是示範資料（合成的假股票）</div>"), make_csv(codes12))
check("demo page fails", any("示範" in e for e in errs), errs)

# 候選超過上限
errs, _ = run(make_html(candidates=150), make_csv([str(1101 + i) for i in range(150)]))
check("too many candidates fails", any("超過上限" in e for e in errs), errs)

# HTML 缺檔／過小／格式不符
errs, _ = run(None, make_csv(codes12))
check("missing html fails", any("不存在" in e for e in errs), errs)
errs, _ = run("<html>hi</html>", make_csv(codes12))
check("tiny html fails", errs != [], errs)

# CSV 缺檔／空檔／表頭異常／列數少於候選／重複代號
errs, _ = run(make_html(), None)
check("missing csv fails", any("CSV 不存在" in e for e in errs), errs)
errs, _ = run(make_html(), "")
check("empty csv fails", any("空檔" in e for e in errs), errs)
errs, _ = run(make_html(), "foo,bar\n1,2\n")
check("bad csv header fails", any("表頭" in e for e in errs), errs)
errs, _ = run(make_html(), make_csv(codes12[:5]))
check("csv rows fewer than candidates fails", any("少於候選" in e for e in errs), errs)
errs, _ = run(make_html(candidates=2), make_csv(["2330", "2330"]))
check("duplicate csv codes fails", any("重複" in e for e in errs), errs)

# CLI exit code
with tempfile.TemporaryDirectory() as tmp:
    hp = pathlib.Path(tmp) / "index.html"; cp = pathlib.Path(tmp) / "value_screen.csv"
    hp.write_text(make_html(), encoding="utf-8")
    cp.write_text(make_csv(codes12), encoding="utf-8-sig")
    check("cli ok exit 0", vo.main(["--html", str(hp), "--csv", str(cp),
                                    "--today", "2026-12-24"]) == 0)
    hp.write_text(make_html(universe=100), encoding="utf-8")
    check("cli bad exit 1", vo.main(["--html", str(hp), "--csv", str(cp),
                                     "--today", "2026-12-24"]) == 1)

print("\nFAILS:", fails)
sys.exit(1 if fails else 0)
