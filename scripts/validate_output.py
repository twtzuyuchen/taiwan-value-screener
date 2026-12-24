#!/usr/bin/env python3
"""部署前產出驗證：確認 screener 產出的 HTML／CSV 是「真的跑成功」才放行部署。

背景：value_screener.py 在全市場估值資料一檔都抓不到時會直接失敗（exit 2），
但「部分資料集失敗／用到舊快取／資料日期過舊」時仍會產出頁面並照樣部署，
等於用降級的結果蓋掉上一次成功的頁面。本腳本在 workflow 部署前檢查：

1. HTML／CSV 存在且非空、HTML 不是示範資料頁。
2. 頁面含產出時間、估值資料日期、全市場檔數，且產出時間是今天（台北時間，
   容許跨午夜差一天）、資料日期在最近 --max-data-age-days 天內
   （涵蓋週末與連假；超過視為資料過舊或抓取失敗）。
3. 全市場普通股檔數 >= --min-universe（上市＋上櫃合計約一千六百多檔；
   只抓到單一市場時會明顯低於此值，視為部分抓取失敗）。
4. 頁面沒有資料降級提醒（資料集 0 筆、必要欄位比對不到、條件被自動略過、
   使用舊快取）。任一出現都不部署，保留上一次成功的頁面並讓 workflow 紅燈。
5. 候選檔數合理（<= --max-candidates）；0 檔本身不算失敗——只要上面
   1~4 都通過，就代表資料抓取正常、是真的沒有股票通過篩選，照常部署。
6. CSV 表頭正確、列數不少於候選檔數（CSV 另含未入選的自選股）、代號不重複。

用法（workflow 部署前）：
    python scripts/validate_output.py --html docs/index.html --csv docs/value_screen.csv
驗證不過時 exit 1 並逐條印出原因；通過時印出摘要並 exit 0。
"""

import argparse
import csv
import datetime as dt
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

# 頁面出現這些字樣代表資料抓取降級（見 templates/value_screen_template.html 的提醒區塊）
DEGRADED_MARKERS = [
    "資料集取得 0 筆",
    "必要欄位比對不到",
    "下列條件已自動略過",
    "（舊快取）",
]
DEMO_MARKER = "這是示範資料"
EMPTY_CANDIDATES_MARKER = "目前沒有股票通過全部篩選條件"

_META_RE = re.compile(
    r"產出時間：(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}"
    r"(?:｜估值資料日期：(\d{4}-\d{2}-\d{2}))?"
    r"｜全市場普通股 (\d+) 檔"
)
_CANDIDATES_RE = re.compile(r"候選清單（(\d+) 檔）")


def validate(html_path, csv_path, today=None, min_universe=1000,
             max_candidates=100, max_data_age_days=7, min_html_bytes=10_000):
    """回傳 (errors, summary)；errors 為空代表通過。summary 是解析到的關鍵數字。"""
    errors = []
    summary = {}
    today = today or dt.datetime.now(ZoneInfo("Asia/Taipei")).date()

    html_path, csv_path = Path(html_path), Path(csv_path)
    if not html_path.is_file():
        return [f"HTML 不存在：{html_path}"], summary
    if html_path.stat().st_size < min_html_bytes:
        errors.append(f"HTML 檔案過小（{html_path.stat().st_size} bytes < {min_html_bytes}），疑似產出不完整")
    html = html_path.read_text(encoding="utf-8", errors="replace")

    if DEMO_MARKER in html:
        errors.append("HTML 是示範資料頁，不可部署")
    for marker in DEGRADED_MARKERS:
        if marker in html:
            errors.append(f"頁面含資料降級提醒「{marker}」，資料抓取不完整，不部署降級結果")

    m = _META_RE.search(html)
    if not m:
        errors.append("HTML 找不到產出時間／全市場檔數，疑似不是 screener 的正常產出")
        return errors, summary
    generated_date = dt.date.fromisoformat(m.group(1))
    data_date = dt.date.fromisoformat(m.group(2)) if m.group(2) else None
    universe = int(m.group(3))
    summary.update(generated_date=str(generated_date),
                   data_date=str(data_date) if data_date else None,
                   universe_size=universe)

    generated_age = (today - generated_date).days
    if not 0 <= generated_age <= 1:
        errors.append(f"產出時間 {generated_date} 不是今天（台北時間 {today}），疑似舊產出")
    if data_date is None:
        errors.append("頁面沒有估值資料日期，代表估值資料未取得")
    else:
        data_age = (today - data_date).days
        if data_age < 0:
            errors.append(f"估值資料日期 {data_date} 在未來（今天 {today}），資料異常")
        elif data_age > max_data_age_days:
            errors.append(f"估值資料日期 {data_date} 距今 {data_age} 天，超過 {max_data_age_days} 天，"
                          "疑似抓到舊資料或資料源未更新")
    if universe < min_universe:
        errors.append(f"全市場普通股只有 {universe} 檔（門檻 {min_universe}），"
                      "疑似只抓到上市或上櫃其中一邊的部分資料")

    cm = _CANDIDATES_RE.search(html)
    if not cm:
        errors.append("HTML 找不到候選清單檔數")
        candidates = None
    else:
        candidates = int(cm.group(1))
        summary["candidates"] = candidates
        if candidates > max_candidates:
            errors.append(f"候選 {candidates} 檔超過上限 {max_candidates}，產出異常")
        if candidates == 0 and EMPTY_CANDIDATES_MARKER not in html:
            errors.append("候選 0 檔但頁面沒有「目前沒有股票通過」的說明，產出不一致")

    if not csv_path.is_file():
        errors.append(f"CSV 不存在：{csv_path}")
    elif not csv_path.read_bytes().strip(b"\xef\xbb\xbf \t\r\n"):
        errors.append(f"CSV 是空檔：{csv_path}")
    else:
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        if not rows or rows[0][:2] != ["代號", "名稱"]:
            errors.append(f"CSV 表頭異常：{rows[0][:4] if rows else '（無內容）'}")
        else:
            data_rows = [r for r in rows[1:] if r and r[0].strip()]
            summary["csv_rows"] = len(data_rows)
            codes = [r[0].strip() for r in data_rows]
            if len(set(codes)) != len(codes):
                errors.append("CSV 有重複的股票代號")
            if candidates is not None and len(data_rows) < candidates:
                errors.append(f"CSV 列數 {len(data_rows)} 少於候選檔數 {candidates}，產出不一致")

    return errors, summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="部署前驗證低估值篩選產出（HTML／CSV）")
    ap.add_argument("--html", default="docs/index.html")
    ap.add_argument("--csv", default="docs/value_screen.csv")
    ap.add_argument("--min-universe", type=int, default=1000,
                    help="全市場普通股檔數下限，低於此值視為部分抓取失敗")
    ap.add_argument("--max-candidates", type=int, default=100,
                    help="候選檔數上限（對應 config screener.max_candidates）")
    ap.add_argument("--max-data-age-days", type=int, default=7,
                    help="估值資料日期距今最多幾天（涵蓋週末與連假）")
    ap.add_argument("--today", default=None, help="覆蓋「今天」（YYYY-MM-DD，測試用）")
    args = ap.parse_args(argv)

    today = dt.date.fromisoformat(args.today) if args.today else None
    errors, summary = validate(args.html, args.csv, today=today,
                                min_universe=args.min_universe,
                                max_candidates=args.max_candidates,
                                max_data_age_days=args.max_data_age_days)
    if errors:
        print("✗ 產出驗證未通過，不部署（保留上一次成功的頁面）：")
        for e in errors:
            print(f"   - {e}")
        return 1
    print("✓ 產出驗證通過："
          f"產出 {summary['generated_date']}｜估值資料日期 {summary['data_date']}｜"
          f"全市場 {summary['universe_size']} 檔｜候選 {summary['candidates']} 檔｜"
          f"CSV {summary['csv_rows']} 列")
    if summary["candidates"] == 0:
        print("  （候選 0 檔，但資料抓取正常，是真的沒有股票通過篩選，照常部署）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
