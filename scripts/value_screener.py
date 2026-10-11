"""
value_screener.py
==================
低估值台股篩選器（兩階段）。

階段一：全市場初篩（只用證交所 TWSE／櫃買中心 TPEx 的免費公開 OpenAPI，不需 API key、
        一次抓全市場，不吃 FinMind 額度）
    資料：個股本益比／股價淨值比／殖利率、每日收盤行情（成交值）、每月營收（年增率）、
          公司基本資料（產業別、發行股數→市值）
    漏斗：全市場 → 流動性與規模 → 獲利為正 → 營收年增率不衰退 → 估值夠便宜
    評分：本益比、股價淨值比、殖利率三個指標，在「同產業」（同業家數太少則用全市場）
          內換算成 0~100 的便宜程度百分位，再加權平均成 value_score。
          另外用絕對門檻（預設 PE≤15、PB≤1.5、殖利率≥4%）數「便宜訊號」個數，作為通過條件。

階段二：深入檢核（FinMind，只對初篩前 N 名＋自選股進行，節省額度；自選股的資料
        通常已被每日儀表板抓過、直接讀快取）
    檢核：① 本益比在自身近3年歷史的位階（越低越便宜）
          ② ROCE 是否高於資金成本（優先用「隱含借款利率」，抓不到再用保底門檻）
          ③ 近4季合計 EPS 是否為正（比初篩的 PE>0 更嚴格）
    另外附上「價值陷阱」旗標：只是描述風險的提示（例如本益比極低可能是景氣高峰獲利、
    殖利率過高可能是一次性配息），不是買賣建議。

設計原則（與專案其他模組一致）：
    - 規則式、公開透明，沒有黑箱，也不產出任何買進／賣出文字，只是縮小研究範圍的參考。
    - 任何資料集抓不到都只會降級（欄位顯示「—」＋診斷訊息），不會讓整個流程中斷。
    - 官方 OpenAPI 的欄位名稱可能微調，這裡用「候選名稱＋關鍵字」容錯比對；比對不到的
      欄位會列在頁面最下方的「資料診斷」區，方便對照調整 FIELD_SPECS。
    - 資料網址可在 config 的 screener.endpoints 覆蓋，官方改版時不必改程式碼。

獨立使用（不依賴儀表板）：
    python scripts/value_screener.py --config config/config.yaml --output-dir output/screener
    python scripts/value_screener.py --demo            # 不連網，示範資料
    python scripts/value_screener.py --no-deep         # 只做階段一
    python scripts/value_screener.py --max-pe 12 --min-yield 5 --top 30
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import ssl
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yaml

from capital_returns import _pick_type, compute_roce_history

# ----------------------------------------------------------------------------
# 設定預設值（可被 config 的 screener: 區塊與命令列參數覆蓋）
# ----------------------------------------------------------------------------
DEFAULT_ENDPOINTS = {
    # 上市（證交所 TWSE OpenAPI）
    "valuation_twse": "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
    "quotes_twse": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "revenue_twse": "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
    "info_twse": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
    # 上櫃（櫃買中心 TPEx OpenAPI）
    "valuation_tpex": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
    "quotes_tpex": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
    "revenue_tpex": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
    "info_tpex": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
}

DEFAULT_SCREENER_CONFIG = {
    "enabled": True,
    # --- 階段一：流動性與規模 ---
    "min_trade_value_ntd": 10_000_000,       # 最近一個交易日成交值下限（單日值，僅作流動性粗篩）
    "min_market_cap_ntd": 3_000_000_000,     # 市值下限（需有發行股數資料，缺資料時略過此條件）
    # --- 階段一：品質 ---
    "min_revenue_yoy_pct": 0.0,              # 最新月營收年增率下限（0 = 不衰退）
    "require_revenue_data": True,            # 查不到營收資料的個股是否剔除
    # --- 階段一：估值（絕對門檻，用來數「便宜訊號」）---
    "max_pe": 15.0,
    "max_pb": 1.5,
    "min_dividend_yield_pct": 4.0,
    "min_cheap_signals": 2,                  # 三個訊號至少幾個成立才進入候選
    "weights": {"pe": 0.4, "pb": 0.3, "yield": 0.3},
    "industry_min_peers": 8,                 # 同產業家數少於此值時，改與全市場比較
    "max_candidates": 100,                   # 頁面／CSV 列出的候選檔數上限
    # --- 階段二：深入檢核 ---
    "deep_dive": {
        "enabled": True,
        "top_n": 30,                         # 對初篩分數前 N 名做深入檢核（自選股一律檢核）
        "own_history_max_percentile": 30.0,  # 自身PE位階 ≤ 此值視為「相對自己便宜」
        "min_history_points": 120,           # PE 歷史至少幾筆才計算位階
        "fallback_hurdle_roce_pct": 8.0,     # 抓不到借款利率時，ROCE 的保底門檻
        "cache_max_age_hours": 20,           # FinMind 快取多久內視為新鮮、直接沿用
        "sleep_between_stocks_sec": 0.3,
        "roce": {"years": 5, "volatility_cv_threshold": 0.3},
    },
    # --- 價值陷阱旗標門檻 ---
    "flags": {"very_low_pe": 5.0, "very_high_yield_pct": 8.0},
    "request_timeout_sec": 25,
    "endpoints": {},
}

# 證交所產業別代碼 → 名稱（OpenAPI 的「產業別」欄位多半是數字代碼）
INDUSTRY_CODE_MAP = {
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維", "05": "電機機械",
    "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙工業", "10": "鋼鐵工業", "11": "橡膠工業",
    "12": "汽車工業", "14": "建材營造", "15": "航運業", "16": "觀光餐旅", "17": "金融保險",
    "18": "貿易百貨", "19": "綜合企業", "20": "其他", "21": "化學工業", "22": "生技醫療",
    "23": "油電燃氣", "24": "半導體", "25": "電腦及週邊", "26": "光電", "27": "通信網路",
    "28": "電子零組件", "29": "電子通路", "30": "資訊服務", "31": "其他電子", "32": "文化創意",
    "33": "農業科技", "34": "電子商務", "35": "綠能環保", "36": "數位雲端", "37": "運動休閒",
    "38": "居家生活", "80": "管理股票",
}
FINANCIAL_INDUSTRIES = {"金融保險"}

# ----------------------------------------------------------------------------
# 欄位容錯對照：標準欄位 → (精確候選名稱[已正規化], 關鍵字組合備援[全部出現才算], 排除關鍵字)
# 正規化規則見 _norm_key：小寫、移除空白與常見標點符號。
# ----------------------------------------------------------------------------
FIELD_SPECS: dict[str, dict[str, tuple]] = {
    "valuation": {
        "code": (["code", "證券代號", "股票代號", "公司代號", "securitiescompanycode", "stockno", "stockcode"], [["代號"]], []),
        "name": (["name", "證券名稱", "股票名稱", "公司名稱", "companyname", "stockname"], [["名稱"]], []),
        "pe": (["peratio", "本益比", "priceearningratio", "per", "pe"], [["本益比"], ["pe", "ratio"]], ["同業", "產業"]),
        "pb": (["pbratio", "股價淨值比", "pricebookratio", "pbr", "pb"], [["淨值比"], ["pb", "ratio"], ["book"]], []),
        "dy": (["dividendyield", "殖利率", "殖利率%", "yieldratio", "yield"], [["殖利率"], ["yield"]], []),
        "date": (["date", "資料日期", "日期", "出表日期"], [["日期"], ["date"]], []),
    },
    "quotes": {
        "code": (["code", "證券代號", "股票代號", "securitiescompanycode", "stockno"], [["代號"]], []),
        "close": (["closingprice", "收盤價", "close", "收盤"], [["收盤"], ["close"]], []),
        "volume": (["tradevolume", "成交股數", "tradingshares", "成交量", "volume"], [["成交", "股數"], ["trading", "shares"], ["volume"]], []),
        "value": (["tradevalue", "成交金額", "transactionamount", "成交值", "amount"], [["成交", "金額"], ["amount"], ["tradevalue"]], []),
    },
    "revenue": {
        "code": (["公司代號", "code", "證券代號", "companycode"], [["代號"]], []),
        "name": (["公司名稱", "name", "companyname"], [["名稱"]], []),
        "industry": (["產業別", "industry", "industrycode"], [["產業"], ["industry"]], []),
        "ym": (["資料年月", "yearmonth", "年月"], [["年月"]], []),
        "rev": (["營業收入當月營收", "當月營收", "revenue"], [["當月營收"]], ["累計"]),
        "rev_ly": (["營業收入去年當月營收", "去年當月營收"], [["去年", "當月營收"]], ["累計", "增減"]),
        "yoy": (["營業收入去年同月增減", "去年同月增減", "去年同月增減%", "revenueyoy", "yoy"], [["去年同月", "增減"]], ["累計"]),
        "mom": (["營業收入上月比較增減", "上月比較增減"], [["上月比較", "增減"]], ["累計"]),
        "cum_yoy": (["累計營業收入前期比較增減", "前期比較增減"], [["累計", "前期", "增減"], ["累計", "去年", "增減"]], []),
    },
    "info": {
        "code": (["公司代號", "code", "證券代號", "securitiescompanycode"], [["代號"]], []),
        "name": (["公司簡稱", "公司名稱", "name", "companyname"], [["簡稱"], ["名稱"]], []),
        "industry": (["產業別", "industry", "industrycode"], [["產業"], ["industry"]], []),
        "shares": (["已發行普通股數或tdr原股發行股數", "已發行普通股數", "發行股數", "issuedshares", "paidinshares"],
                   [["發行", "股數"], ["issued", "shares"]], ["特別股"]),
    },
}

DATASET_KIND = {
    "valuation_twse": "valuation", "valuation_tpex": "valuation",
    "quotes_twse": "quotes", "quotes_tpex": "quotes",
    "revenue_twse": "revenue", "revenue_tpex": "revenue",
    "info_twse": "info", "info_tpex": "info",
}
REQUIRED_FIELDS = {"valuation": ["code", "pe", "pb", "dy"], "quotes": ["code", "close", "value"],
                   "revenue": ["code", "yoy"], "info": ["code"]}


# ----------------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------------
def _norm_key(s) -> str:
    return re.sub(r"[\s_\-\(\)（）\[\]%％/／:：,，.。、'\"]+", "", str(s)).lower()


def _to_float(x) -> float | None:
    if x is None:
        return None
    if isinstance(x, (int, float, np.integer, np.floating)):
        v = float(x)
        return None if (math.isnan(v) or math.isinf(v)) else v
    s = str(x).strip().replace(",", "").replace("，", "").replace("%", "").replace("％", "")
    if s in ("", "-", "--", "---", "N/A", "n/a", "NA", "X", "x", "－", "—", "null", "None"):
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return None if (math.isnan(v) or math.isinf(v)) else v


def _parse_any_date(x) -> str | None:
    """支援 20260911／1150911（民國）／115/09/11／2026-09-11，回傳 YYYY-MM-DD 或 None。"""
    if x is None:
        return None
    s = re.sub(r"[^\d]", "", str(x).split(" ")[0]) if re.search(r"\d", str(x)) else ""
    try:
        if len(s) == 8:
            return dt.date(int(s[:4]), int(s[4:6]), int(s[6:8])).isoformat()
        if len(s) == 7:
            return dt.date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7])).isoformat()
    except ValueError:
        return None
    return None


def _parse_ym(x) -> str | None:
    """資料年月：11508（民國）或 202608 → '2026/08'。"""
    if x is None:
        return None
    s = re.sub(r"[^\d]", "", str(x))
    try:
        if len(s) == 5:
            return f"{int(s[:3]) + 1911}/{s[3:5]}"
        if len(s) == 6:
            return f"{s[:4]}/{s[4:6]}"
    except ValueError:
        return None
    return None


def _clean_code(x) -> str:
    return str(x).strip().replace("　", "").replace(" ", "")


def _is_common_stock(code: str) -> bool:
    """一般上市櫃普通股：4位數字，排除 00 開頭（ETF）與 91 開頭（TDR）。"""
    return bool(re.fullmatch(r"\d{4}", code)) and not code.startswith("00") and not code.startswith("91")


def _industry_name(raw) -> str:
    s = str(raw).strip() if raw is not None else ""
    if not s or s.lower() == "nan":
        return "未分類"
    if re.fullmatch(r"\d{1,2}", s):
        return INDUSTRY_CODE_MAP.get(s.zfill(2), s)
    return s


def _fmt(v, nd=2):
    return "—" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{nd}f}"


# ----------------------------------------------------------------------------
# 資料抓取（同日快取、失敗時退回舊快取）
# ----------------------------------------------------------------------------
class _RelaxedStrictAdapter(requests.adapters.HTTPAdapter):
    """部分政府網站憑證缺 Subject Key Identifier，在 OpenSSL 3 的嚴格模式下會驗證失敗。
    這個轉接器只關掉「X509 嚴格模式」旗標，憑證鏈與主機名稱仍然照常驗證（不是關閉 TLS 驗證）。"""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        if hasattr(ssl, "VERIFY_X509_STRICT"):
            ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def _http_get_json(url: str, timeout: int, retries: int = 3, backoff: float = 1.5):
    headers = {"User-Agent": "Mozilla/5.0 (taiwan-stock-dashboard value screener)", "Accept": "application/json"}
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
            except requests.exceptions.SSLError:
                s = requests.Session()
                s.mount("https://", _RelaxedStrictAdapter())
                resp = s.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(backoff ** attempt)
    raise RuntimeError(f"{last_err}")


def fetch_raw(name: str, url: str, cache_dir: str, timeout: int = 25,
              http_get=None, today: dt.date | None = None) -> tuple[list[dict], dict]:
    """抓一個 OpenAPI 端點，回傳 (records, meta)。
    快取：{cache_dir}/screener_raw/{name}_{YYYYMMDD}.json；今天已有快取就直接用；
    抓取失敗時退回最近一份舊快取（meta['stale']=True，並註明日期）。"""
    http_get = http_get or _http_get_json
    today = today or dt.date.today()
    raw_dir = Path(cache_dir) / "screener_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    today_path = raw_dir / f"{name}_{today.strftime('%Y%m%d')}.json"
    meta = {"name": name, "url": url, "source": None, "stale": False, "error": None, "rows": 0}

    if today_path.exists():
        try:
            data = json.loads(today_path.read_text(encoding="utf-8"))
            meta.update(source="cache_today", rows=len(data))
            return data, meta
        except Exception:  # noqa: BLE001
            pass
    try:
        data = http_get(url, timeout)
        if not isinstance(data, list):
            raise RuntimeError(f"回應不是 JSON 陣列（型別 {type(data).__name__}）")
        today_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        meta.update(source="live", rows=len(data))
        return data, meta
    except Exception as e:  # noqa: BLE001
        meta["error"] = str(e)[:300]
        older = sorted(raw_dir.glob(f"{name}_*.json"), reverse=True)
        for p in older:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                stamp = p.stem.rsplit("_", 1)[-1]
                meta.update(source=f"stale_cache_{stamp}", stale=True, rows=len(data))
                return data, meta
            except Exception:  # noqa: BLE001
                continue
        meta["source"] = "unavailable"
        return [], meta


def _match_field(keys_norm: dict[str, str], spec: tuple) -> str | None:
    """keys_norm: {正規化名稱: 原始名稱}。先精確、再關鍵字備援。"""
    exact, token_groups, excludes = spec
    for cand in exact:
        n = _norm_key(cand)
        if n in keys_norm:
            return keys_norm[n]
    ex = [_norm_key(e) for e in excludes]
    for group in token_groups:
        toks = [_norm_key(t) for t in group]
        for nk, orig in keys_norm.items():
            if all(t in nk for t in toks) and not any(e in nk for e in ex):
                return orig
    return None


def standardize(records: list[dict], kind: str) -> tuple[pd.DataFrame, dict]:
    """把某資料集的原始記錄轉成標準欄位 DataFrame，回傳 (df, diagnostics)。"""
    specs = FIELD_SPECS[kind]
    diag = {"matched": {}, "unmatched": [], "sample_keys": [], "rows": len(records)}
    if not records:
        diag["unmatched"] = list(specs.keys())
        return pd.DataFrame(columns=list(specs.keys())), diag
    all_keys: dict[str, str] = {}
    for rec in records[:50]:
        for k in rec.keys():
            all_keys.setdefault(_norm_key(k), k)
    diag["sample_keys"] = list(all_keys.values())[:30]

    mapping: dict[str, str | None] = {f: _match_field(all_keys, sp) for f, sp in specs.items()}
    # 同一個原始欄位不重複被兩個標準欄位使用（例如 rev 與 rev_ly 的關鍵字重疊）
    used: dict[str, str] = {}
    for f in specs:
        src = mapping[f]
        if src is not None and src in used:
            mapping[f] = None
        elif src is not None:
            used[src] = f
    diag["matched"] = {f: s for f, s in mapping.items() if s}
    diag["unmatched"] = [f for f, s in mapping.items() if s is None]

    text_fields = {"code", "name", "industry", "date", "ym"}
    out = {}
    for f, src in mapping.items():
        if src is None:
            out[f] = [None] * len(records)
        elif f in text_fields:
            out[f] = [rec.get(src) for rec in records]
        else:
            out[f] = [_to_float(rec.get(src)) for rec in records]
    df = pd.DataFrame(out)
    if "code" in df:
        df["code"] = df["code"].map(lambda x: _clean_code(x) if x is not None else "")
        df = df[df["code"] != ""].drop_duplicates("code", keep="last").reset_index(drop=True)
    return df, diag


def load_market_data(cache_dir: str, endpoints: dict, timeout: int = 25, http_get=None) -> dict:
    """抓並標準化全部 8 個資料集。回傳 {'frames': {name: df}, 'metas': {...}, 'diagnostics': [...]}。"""
    frames, metas, diags = {}, {}, []
    for name, url in endpoints.items():
        kind = DATASET_KIND.get(name)
        if kind is None:
            continue
        records, meta = fetch_raw(name, url, cache_dir, timeout=timeout, http_get=http_get)
        df, d = standardize(records, kind)
        frames[name] = df
        metas[name] = meta
        missing_required = [f for f in REQUIRED_FIELDS[kind] if f in d["unmatched"]]
        diags.append({
            "dataset": name, "url": url, "source": meta["source"], "stale": meta["stale"],
            "error": meta["error"], "rows": d["rows"], "unmatched": d["unmatched"],
            "missing_required": missing_required, "sample_keys": d["sample_keys"],
        })
    return {"frames": frames, "metas": metas, "diagnostics": diags}


# ----------------------------------------------------------------------------
# 組合全市場宇宙
# ----------------------------------------------------------------------------
def build_universe(frames: dict[str, pd.DataFrame]) -> tuple[pd.DataFrame, dict]:
    """把上市櫃的估值／行情／營收／基本資料用代號合併成一張表。
    回傳 (universe_df, availability)，availability 記錄各面向資料是否真的取得（供漏斗判斷是否略過）。"""
    def _concat(prefix_kind: str, extra: dict | None = None) -> pd.DataFrame:
        parts = []
        for suffix, market in (("twse", "上市"), ("tpex", "上櫃")):
            df = frames.get(f"{prefix_kind}_{suffix}")
            if df is not None and not df.empty:
                d = df.copy()
                d["market"] = market
                parts.append(d)
        return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()

    val = _concat("valuation")
    qt = _concat("quotes")
    rev = _concat("revenue")
    info = _concat("info")

    availability = {
        "valuation": not val.empty and val[["pe", "pb", "dy"]].notna().any().any(),
        "quotes": not qt.empty and qt["close"].notna().any(),
        "trade_value": not qt.empty and "value" in qt and qt["value"].notna().any(),
        "revenue": not rev.empty and rev["yoy"].notna().any(),
        # 市值＝收盤價×發行股數，兩者缺一就算不出來，不能拿來當條件
        "shares": (not info.empty and "shares" in info and info["shares"].notna().any()
                   and not qt.empty and qt["close"].notna().any()),
    }
    if val.empty:
        return pd.DataFrame(), availability

    uni = val[["code", "name", "market", "pe", "pb", "dy", "date"]].copy()
    uni = uni[uni["code"].map(_is_common_stock)].reset_index(drop=True)

    if not qt.empty:
        uni = uni.merge(qt[["code", "close", "volume", "value"]], on="code", how="left")
    else:
        uni[["close", "volume", "value"]] = np.nan
    if not rev.empty:
        r = rev[["code", "industry", "ym", "rev", "yoy", "cum_yoy"]].rename(columns={"industry": "industry_rev"})
        uni = uni.merge(r, on="code", how="left")
    else:
        uni[["industry_rev", "ym", "rev", "yoy", "cum_yoy"]] = None
    if not info.empty:
        i = info[["code", "industry", "shares"]].rename(columns={"industry": "industry_info", "name": "name_info"})
        uni = uni.merge(i, on="code", how="left")
    else:
        uni[["industry_info", "shares"]] = None

    ind_raw = uni["industry_info"].where(uni["industry_info"].notna(), uni["industry_rev"])
    uni["industry"] = ind_raw.map(_industry_name)
    uni["shares"] = pd.to_numeric(uni["shares"], errors="coerce")
    uni["close"] = pd.to_numeric(uni["close"], errors="coerce")
    uni["market_cap"] = uni["close"] * uni["shares"]
    uni["data_date"] = uni["date"].map(_parse_any_date)
    uni["rev_ym"] = uni["ym"].map(_parse_ym)
    for c in ["pe", "pb", "dy", "close", "value", "yoy", "cum_yoy", "market_cap"]:
        uni[c] = pd.to_numeric(uni[c], errors="coerce")
    uni["name"] = uni["name"].fillna("").astype(str).str.strip()
    return uni.drop(columns=["date", "ym", "industry_rev", "industry_info"], errors="ignore"), availability


# ----------------------------------------------------------------------------
# 階段一：篩選與評分
# ----------------------------------------------------------------------------
def _cheapness(series: pd.Series, higher_is_cheaper: bool) -> pd.Series:
    """群組內的便宜程度 0~100（100 = 群組內最便宜）。群組只有 1 檔回傳 50。"""
    valid = series.dropna()
    n = len(valid)
    out = pd.Series(np.nan, index=series.index)
    if n == 0:
        return out
    if n == 1:
        out.loc[valid.index] = 50.0
        return out
    r = valid.rank(method="average", ascending=not higher_is_cheaper)
    out.loc[valid.index] = (n - r) / (n - 1) * 100
    return out


def score_cheapness(pool: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """對「合格宇宙」算 PE／PB／殖利率的同業便宜百分位與加權 value_score。"""
    pool = pool.copy()
    min_peers = int(cfg["industry_min_peers"])
    w = cfg["weights"]
    pe_v = pool["pe"].where(pool["pe"] > 0)
    pb_v = pool["pb"].where(pool["pb"] > 0)
    dy_v = pool["dy"].where(pool["dy"] >= 0)
    pool["_pe"], pool["_pb"], pool["_dy"] = pe_v, pb_v, dy_v

    for col, src, hic in (("pe_cheap", "_pe", False), ("pb_cheap", "_pb", False), ("dy_cheap", "_dy", True)):
        market_wide = _cheapness(pool[src], hic)
        pool[col] = market_wide
        pool[col + "_basis"] = "全市場"
        for ind, grp in pool.groupby("industry"):
            if ind == "未分類":
                continue
            if grp[src].notna().sum() >= min_peers:
                pool.loc[grp.index, col] = _cheapness(grp[src], hic)
                pool.loc[grp.index, col + "_basis"] = "同產業"

    parts = {"pe": pool["pe_cheap"], "pb": pool["pb_cheap"], "yield": pool["dy_cheap"]}
    num = sum(parts[k].fillna(0) * float(w.get(k, 0)) for k in parts)
    den = sum(parts[k].notna().astype(float) * float(w.get(k, 0)) for k in parts)
    n_metrics = sum(parts[k].notna().astype(int) for k in parts)
    pool["value_score"] = (num / den.replace(0, np.nan)).round(1)
    pool.loc[n_metrics < 2, "value_score"] = np.nan
    # 同業比較基準：三個指標都用同產業才標「同產業」，否則「混合／全市場」
    bases = pool[["pe_cheap_basis", "pb_cheap_basis", "dy_cheap_basis"]]
    pool["compare_basis"] = np.where((bases == "同產業").all(axis=1), "同產業",
                                     np.where((bases == "同產業").any(axis=1), "部分同產業", "全市場"))

    pool["sig_pe"] = (pool["pe"] > 0) & (pool["pe"] <= cfg["max_pe"])
    pool["sig_pb"] = (pool["pb"] > 0) & (pool["pb"] <= cfg["max_pb"])
    pool["sig_dy"] = pool["dy"] >= cfg["min_dividend_yield_pct"]
    pool["cheap_signals"] = pool[["sig_pe", "sig_pb", "sig_dy"]].sum(axis=1).astype(int)
    return pool.drop(columns=["_pe", "_pb", "_dy", "pe_cheap_basis", "pb_cheap_basis", "dy_cheap_basis"])


def stage1_flags(row: pd.Series, cfg: dict) -> list[str]:
    """階段一可判斷的價值陷阱旗標（只是風險提示，不是結論）。"""
    f = []
    fl = cfg["flags"]
    if pd.notna(row.get("pe")) and 0 < row["pe"] < fl["very_low_pe"]:
        f.append(f"本益比僅 {row['pe']:.1f}：可能是景氣高峰、一次性業外收益墊高獲利，需確認獲利可持續性")
    if pd.notna(row.get("dy")) and row["dy"] >= fl["very_high_yield_pct"]:
        f.append(f"殖利率 {row['dy']:.1f}% 偏高：留意是否為一次性配息或獲利衰退導致股價下跌")
    if pd.notna(row.get("yoy")) and pd.notna(row.get("cum_yoy")) and row["yoy"] >= 0 > row["cum_yoy"]:
        f.append(f"單月營收年增 {row['yoy']:.1f}% 但累計營收年增 {row['cum_yoy']:.1f}% 仍為負：轉強尚待確認")
    if row.get("industry") in FINANCIAL_INDUSTRIES:
        f.append("金融保險業：PB／ROCE 的判讀方式與一般產業不同，本篩選的 ROCE 檢核參考價值有限")
    if pd.notna(row.get("market_cap")) and row["market_cap"] < 5_000_000_000:
        f.append("市值偏小（<50億）：流動性與資訊透明度風險較高")
    return f


def screen_universe(uni: pd.DataFrame, availability: dict, cfg: dict,
                    watchlist_ids: list[str] | None = None) -> dict:
    """依序套用漏斗，回傳 {'funnel', 'candidates', 'watch_rows', 'pool_size', 'skipped_filters'}。"""
    watchlist_ids = [str(s) for s in (watchlist_ids or [])]
    funnel: list[dict] = []
    skipped: list[str] = []
    if uni.empty:
        return {"funnel": [{"label": "全市場有估值資料", "remaining": 0, "note": "估值資料集取得失敗"}],
                "candidates": pd.DataFrame(), "watch_rows": pd.DataFrame(), "pool_size": 0,
                "skipped_filters": ["全部（估值資料集取得失敗）"], "scored": pd.DataFrame()}

    # 每檔股票各條件的通過旗標（用於自選股逐項顯示為何被篩掉）
    u = uni.copy()
    funnel.append({"label": "全市場有估值資料（上市＋上櫃普通股）", "remaining": len(u), "note": ""})

    # 1. 流動性與規模
    u["ok_liquidity"] = True
    notes = []
    if availability.get("trade_value"):
        u["ok_liquidity"] &= (u["value"] >= cfg["min_trade_value_ntd"]).fillna(False)
        notes.append(f"成交值≥{cfg['min_trade_value_ntd'] / 1e6:.0f}百萬")
    else:
        skipped.append("成交值門檻（行情資料集未取得）")
    if availability.get("shares"):
        u["ok_liquidity"] &= (u["market_cap"] >= cfg["min_market_cap_ntd"]).fillna(False)
        notes.append(f"市值≥{cfg['min_market_cap_ntd'] / 1e8:.0f}億")
    else:
        skipped.append("市值門檻（缺公司基本資料的發行股數或行情收盤價，無法計算市值）")
    # 2. 獲利為正
    u["ok_profit"] = (u["pe"] > 0).fillna(False)
    # 3. 營收
    if availability.get("revenue"):
        ok = (u["yoy"] >= cfg["min_revenue_yoy_pct"])
        missing = u["yoy"].isna()
        u["ok_revenue"] = ok | (missing & (not cfg["require_revenue_data"]))
    else:
        u["ok_revenue"] = True
        skipped.append("營收年增率條件（月營收資料集未取得）")

    s1 = u[u["ok_liquidity"]]
    funnel.append({"label": "流動性與規模", "remaining": len(s1), "note": "、".join(notes) or "（已略過）"})
    s2 = s1[s1["ok_profit"]]
    funnel.append({"label": "獲利為正（本益比有值且>0，作為 EPS>0 的代理）", "remaining": len(s2), "note": ""})
    s3 = s2[s2["ok_revenue"]]
    funnel.append({"label": "營收年增率不衰退",
                   "remaining": len(s3), "note": f"最新月營收年增率≥{cfg['min_revenue_yoy_pct']:.0f}%"
                   if availability.get("revenue") else "（已略過）"})

    # 同業百分位以「流動性＋獲利合格」的宇宙為母體（不含營收條件，避免營收篩選扭曲同業分佈）
    scored = score_cheapness(s2.copy(), cfg) if len(s2) else pd.DataFrame()
    if len(scored):
        scored["ok_revenue"] = scored["ok_revenue"].astype(bool)
        s4 = scored[scored["ok_revenue"] & (scored["cheap_signals"] >= cfg["min_cheap_signals"])
                    & scored["value_score"].notna()]
    else:
        s4 = pd.DataFrame()
    funnel.append({"label": "估值夠便宜", "remaining": len(s4),
                   "note": f"PE≤{cfg['max_pe']:g}、PB≤{cfg['max_pb']:g}、殖利率≥{cfg['min_dividend_yield_pct']:g}% "
                           f"三項至少 {cfg['min_cheap_signals']} 項成立，並有有效估值分數"})

    if len(s4):
        cand = s4.sort_values(["value_score", "cheap_signals"], ascending=False).head(int(cfg["max_candidates"])).copy()
        cand["flags"] = cand.apply(lambda r: stage1_flags(r, cfg), axis=1)
    else:
        cand = pd.DataFrame()

    # 自選股：不論有沒有通過，都列出逐項檢核結果
    watch_rows = pd.DataFrame()
    if watchlist_ids:
        w = u[u["code"].isin(watchlist_ids)].copy()
        if len(scored):
            w = w.merge(scored[["code", "pe_cheap", "pb_cheap", "dy_cheap", "value_score", "cheap_signals",
                                "sig_pe", "sig_pb", "sig_dy", "compare_basis"]], on="code", how="left")
        else:
            for c in ["pe_cheap", "pb_cheap", "dy_cheap", "value_score", "cheap_signals", "compare_basis"]:
                w[c] = np.nan
        w["flags"] = w.apply(lambda r: stage1_flags(r, cfg), axis=1)
        w["stage1_fail"] = w.apply(lambda r: _fail_reasons(r, availability, cfg), axis=1)
        watch_rows = w
    return {"funnel": funnel, "candidates": cand, "watch_rows": watch_rows, "pool_size": len(s2),
            "skipped_filters": skipped, "scored": scored}


def _fail_reasons(r: pd.Series, availability: dict, cfg: dict) -> list[str]:
    reasons = []
    if not r.get("ok_liquidity", True):
        reasons.append("未達流動性／市值門檻")
    if not r.get("ok_profit", True):
        reasons.append("本益比無值或為負（近期可能虧損）")
    if availability.get("revenue") and not r.get("ok_revenue", True):
        yoy = r.get("yoy")
        reasons.append(f"最新月營收年增率 {yoy:.1f}% 低於門檻" if pd.notna(yoy) else "查無月營收資料")
    if r.get("ok_liquidity", True) and r.get("ok_profit", True):
        cs = r.get("cheap_signals")
        if pd.notna(cs) and cs < cfg["min_cheap_signals"]:
            reasons.append(f"便宜訊號僅 {int(cs)} 項（需 {cfg['min_cheap_signals']} 項）")
    return reasons


# ----------------------------------------------------------------------------
# 階段二：FinMind 深入檢核
# ----------------------------------------------------------------------------
_EPS_TYPE_CANDIDATES = ["EPS", "BasicEarningsPerShare", "Basic_Earnings_Per_Share", "每股盈餘", "基本每股盈餘"]


def default_deep_loader(config: dict, cache_dir: str, max_age_hours: float):
    """回傳 loader(stock_id) -> {'per','financial','balance'}。先讀快取（新鮮就沿用，
    通常是每日儀表板剛抓過的同一份），過期或不存在才向 FinMind 抓並寫回快取。
    額度用盡（HTTP 402）會拋出 RuntimeError，由呼叫端停止後續深入檢核。"""
    try:  # 獨立 repo：用本專案自帶的精簡 FinMind 客戶端
        from finmind_client import DATASETS, fetch_dataset, resolve_token
    except ImportError:  # 內嵌在台股儀表板 repo 時：沿用 fetch_data.py
        from fetch_data import DATASETS, fetch_dataset

        def resolve_token(cfg: dict) -> str:
            return cfg.get("finmind", {}).get("token", "") or os.environ.get("FINMIND_TOKEN", "")
    token = resolve_token(config)
    today = dt.date.today()
    fm = config.get("finmind", {})
    starts = {
        "per": (today - dt.timedelta(days=fm.get("valuation_lookback_days", 1095))).isoformat(),
        "financial_statements": (today - dt.timedelta(days=fm.get("roce_lookback_days", 2200))).isoformat(),
        "balance_sheet": (today - dt.timedelta(days=fm.get("roce_lookback_days", 2200))).isoformat(),
    }

    def _get(stock_id: str, key: str) -> pd.DataFrame:
        path = Path(cache_dir) / f"{stock_id}_{key}.csv"
        if path.exists() and (time.time() - path.stat().st_mtime) < max_age_hours * 3600:
            try:
                return pd.read_csv(path)
            except Exception:  # noqa: BLE001
                pass
        df = fetch_dataset(DATASETS[key], stock_id, starts[key], token)
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        df.to_csv(path, index=False, encoding="utf-8-sig")
        return df

    def loader(stock_id: str) -> dict:
        return {"per": _get(stock_id, "per"),
                "financial": _get(stock_id, "financial_statements"),
                "balance": _get(stock_id, "balance_sheet")}
    return loader


def _eps_ttm(financial_df: pd.DataFrame) -> float | None:
    t = _pick_type(financial_df, _EPS_TYPE_CANDIDATES)
    if t is None:
        return None
    d = financial_df[financial_df["type"] == t].copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d["value"] = pd.to_numeric(d["value"], errors="coerce")
    d = d.dropna(subset=["date", "value"]).sort_values("date")
    if len(d) < 4:
        return None
    return round(float(d["value"].tail(4).sum()), 2)


def deep_dive_one(stock_id: str, row: dict, loader, dcfg: dict) -> dict:
    """單檔深入檢核。每項檢核狀態：True=通過、False=未通過、None=資料不足（不當作失敗）。"""
    res: dict = {"deep_done": True, "deep_error": None, "own_pe_pct": None, "own_pe_median": None,
                 "own_pb_pct": None, "pe_vs_median_pct": None, "roce_latest": None, "roce_avg": None,
                 "roce_trend": None, "roce_basis": None, "borrow_rate": None, "eps_ttm": None,
                 "chk_history": None, "chk_roce": None, "chk_eps": None, "deep_flags": [],
                 "history_note": None, "roce_note": None}
    try:
        data = loader(stock_id)
    except Exception as e:  # noqa: BLE001
        res.update(deep_done=False, deep_error=str(e)[:200])
        return res

    # ① 自身歷史 PE／PB 位階（定義與個股卡片的 per_percentile 一致：歷史上 ≤ 目前值的比例，越低越便宜）
    per_df = data.get("per")
    if per_df is not None and not per_df.empty and "PER" in per_df.columns:
        d = per_df.copy()
        if "date" in d.columns:
            d = d.sort_values("date")
        pers = pd.to_numeric(d["PER"], errors="coerce")
        pers = pers[pers > 0].dropna()
        if len(pers) >= int(dcfg["min_history_points"]):
            cur = row.get("pe") if pd.notna(row.get("pe")) else float(pers.iloc[-1])
            res["own_pe_pct"] = round(float((pers <= cur).mean() * 100), 1)
            med = float(pers.median())
            res["own_pe_median"] = round(med, 1)
            res["pe_vs_median_pct"] = round((cur - med) / med * 100, 1) if med else None
            res["chk_history"] = res["own_pe_pct"] <= float(dcfg["own_history_max_percentile"])
        else:
            res["history_note"] = f"本益比歷史僅 {len(pers)} 筆（需 {dcfg['min_history_points']}），不計算位階"
        if "PBR" in d.columns:
            pbs = pd.to_numeric(d["PBR"], errors="coerce")
            pbs = pbs[pbs > 0].dropna()
            if len(pbs) >= int(dcfg["min_history_points"]):
                cur_pb = row.get("pb") if pd.notna(row.get("pb")) else float(pbs.iloc[-1])
                res["own_pb_pct"] = round(float((pbs <= cur_pb).mean() * 100), 1)
    else:
        res["history_note"] = "取不到本益比歷史資料"

    # ② ROCE vs 資金成本
    fin_df, bal_df = data.get("financial"), data.get("balance")
    roce = compute_roce_history(fin_df if fin_df is not None else pd.DataFrame(),
                                bal_df if bal_df is not None else pd.DataFrame(), dcfg.get("roce"))
    if roce.get("available") and roce.get("latest_roce_pct") is not None:
        res["roce_latest"] = roce["latest_roce_pct"]
        res["roce_avg"] = roce.get("avg_roce_pct")
        res["roce_trend"] = (roce.get("trend") or {}).get("direction")
        last = roce["years"][-1]
        rate = last.get("implied_borrowing_rate_pct")
        if roce.get("cost_of_capital_available") and rate is not None and last.get("value_creating") is not None:
            res["borrow_rate"] = rate
            res["chk_roce"] = bool(last["value_creating"])
            res["roce_basis"] = f"對照隱含借款利率 {rate}%"
            res["roce_basis_short"] = f"vs 借款利率 {rate:g}%"
        else:
            hurdle = float(dcfg["fallback_hurdle_roce_pct"])
            res["chk_roce"] = roce["latest_roce_pct"] >= hurdle
            res["roce_basis"] = f"對照保底門檻 {hurdle:g}%（借款利率無法計算）"
            res["roce_basis_short"] = f"vs 保底門檻 {hurdle:g}%"
    else:
        res["roce_note"] = roce.get("reason") or "ROCE 資料不足"

    # ③ 近4季 EPS
    eps = _eps_ttm(fin_df) if fin_df is not None and not fin_df.empty else None
    res["eps_ttm"] = eps
    if eps is not None:
        res["chk_eps"] = eps > 0

    # 深入階段追加的旗標
    if res["roce_trend"] == "下降":
        res["deep_flags"].append("ROCE 近年趨勢下降：便宜可能反映資本報酬率惡化")
    if res["chk_roce"] is False:
        res["deep_flags"].append("ROCE 未高於資金成本：資本運用未必淨創造價值")
    if res["chk_eps"] is False:
        res["deep_flags"].append(f"近4季合計 EPS {eps} ≤ 0：本益比若有值，多半來自較舊的獲利資料")
    return res


def verdict_from_checks(res: dict) -> tuple[str, int]:
    """(結論標籤, 排序用 tier)。只彙整已知的檢核；None 不算失敗也不算通過。"""
    if not res.get("deep_done"):
        return "未深入檢核", 3
    checks = [res.get("chk_history"), res.get("chk_roce"), res.get("chk_eps")]
    known = [c for c in checks if c is not None]
    if not known:
        return "資料不足", 3
    if any(c is False for c in known):
        return "有項目未通過", 2
    if len(known) == 3:
        return "全部通過", 0
    return "已知項目通過（部分資料不足）", 1


def run_deep_dive(rows: list[dict], loader, dcfg: dict, log=print) -> None:
    """就地把深入檢核結果寫進每個 row dict。額度用盡就停止，剩下的標記為未深入。"""
    quota_hit = False
    for i, row in enumerate(rows):
        sid = row["code"]
        if quota_hit:
            row.update(deep_done=False, deep_error="FinMind 額度已用盡，未深入檢核")
        else:
            row.update(deep_dive_one(sid, row, loader, dcfg))
            if row.get("deep_error") and "額度已用盡" in row["deep_error"]:
                quota_hit = True
                log(f"  ✗ FinMind 額度用盡，停止深入檢核（已處理 {i} 檔）")
            elif i < len(rows) - 1 and dcfg.get("sleep_between_stocks_sec"):
                time.sleep(float(dcfg["sleep_between_stocks_sec"]))
        row["verdict"], row["tier"] = verdict_from_checks(row)


# ----------------------------------------------------------------------------
# 組裝結果 / 輸出
# ----------------------------------------------------------------------------
DEEP_DEFAULTS = {
    "deep_error": None, "own_pe_pct": None, "own_pe_median": None, "own_pb_pct": None, "pe_vs_median_pct": None,
    "roce_latest": None, "roce_avg": None, "roce_trend": None, "roce_basis": None, "roce_basis_short": None,
    "borrow_rate": None,
    "eps_ttm": None, "chk_history": None, "chk_roce": None, "chk_eps": None, "deep_flags": [],
    "history_note": None, "roce_note": None, "in_shortlist": True,
}


DEEP_COPY_KEYS = [k for k in DEEP_DEFAULTS if k not in ("deep_flags", "in_shortlist")] + ["deep_done", "verdict", "tier"]


def _row_to_dict(r: pd.Series, is_watch: bool) -> dict:
    def g(k):
        v = r.get(k)
        return None if v is None or (isinstance(v, float) and math.isnan(v)) else v
    d = {
        "code": r["code"], "name": r.get("name", ""), "market": g("market"), "industry": g("industry"),
        "close": g("close"), "pe": g("pe"), "pb": g("pb"), "dy": g("dy"),
        "yoy": g("yoy"), "cum_yoy": g("cum_yoy"), "rev_ym": g("rev_ym"),
        "market_cap": g("market_cap"), "trade_value": g("value"),
        "value_score": g("value_score"), "cheap_signals": int(r["cheap_signals"]) if g("cheap_signals") is not None else None,
        "sig_pe": bool(r["sig_pe"]) if g("sig_pe") is not None else None,
        "sig_pb": bool(r["sig_pb"]) if g("sig_pb") is not None else None,
        "sig_dy": bool(r["sig_dy"]) if g("sig_dy") is not None else None,
        "pe_cheap": g("pe_cheap"), "pb_cheap": g("pb_cheap"), "dy_cheap": g("dy_cheap"),
        "compare_basis": g("compare_basis"), "flags": list(r.get("flags") or []),
        "stage1_fail": list(r.get("stage1_fail") or []), "is_watch": is_watch,
        "deep_done": False, "verdict": "未深入檢核", "tier": 3,
    }
    for k, v in DEEP_DEFAULTS.items():
        d[k] = list(v) if isinstance(v, list) else v
    return d


def _fmt_money_yi(v):
    return None if v is None else round(v / 1e8, 1)


def run_value_screen(config: dict, cache_dir: str, watchlist: list[dict] | None = None,
                     overrides: dict | None = None, loader=None, http_get=None,
                     no_deep: bool = False, log=print) -> dict:
    """主流程：抓資料 → 階段一 → 階段二 → 彙整成可交給樣板／CSV 的結果字典。"""
    cfg = _merge_cfg(config.get("screener", {}), overrides)
    watchlist = watchlist if watchlist is not None else config.get("watchlist", [])
    watch_ids = [str(w["stock_id"]) for w in watchlist]
    watch_names = {str(w["stock_id"]): w.get("name", "") for w in watchlist}

    endpoints = {**DEFAULT_ENDPOINTS, **(cfg.get("endpoints") or {})}
    log("  抓取 TWSE／TPEx 全市場公開資料…")
    market = load_market_data(cache_dir, endpoints, timeout=int(cfg["request_timeout_sec"]), http_get=http_get)
    uni, availability = build_universe(market["frames"])
    for d in market["diagnostics"]:
        flag = "✓" if d["rows"] and not d["missing_required"] else "✗"
        extra = f"（缺必要欄位：{d['missing_required']}）" if d["missing_required"] else ""
        extra += f"（使用舊快取）" if d["stale"] else ""
        extra += f" 錯誤：{d['error']}" if d["error"] and not d["stale"] else ""
        log(f"    {flag} {d['dataset']:16s} {d['rows']:5d} 筆{extra}")

    result = screen_universe(uni, availability, cfg, watch_ids)
    cand_rows = [_row_to_dict(r, r["code"] in watch_ids) for _, r in result["candidates"].iterrows()]
    cand_ids = {r["code"] for r in cand_rows}

    watch_dicts = []
    wr = result["watch_rows"]
    found = set()
    if len(wr):
        for _, r in wr.iterrows():
            d = _row_to_dict(r, True)
            d["in_shortlist"] = r["code"] in cand_ids
            watch_dicts.append(d)
            found.add(r["code"])
    for sid in watch_ids:
        if sid not in found:
            watch_dicts.append({"code": sid, "name": watch_names.get(sid, ""), "market": None, "industry": None,
                                "close": None, "pe": None, "pb": None, "dy": None, "yoy": None, "cum_yoy": None,
                                "rev_ym": None, "market_cap": None, "trade_value": None, "value_score": None,
                                "cheap_signals": None, "sig_pe": None, "sig_pb": None, "sig_dy": None,
                                "pe_cheap": None, "pb_cheap": None, "dy_cheap": None, "compare_basis": None,
                                "flags": [], "stage1_fail": ["全市場估值資料中查無此代號（資料集未取得或代號有誤）"],
                                "is_watch": True, "deep_done": False,
                                "verdict": "未深入檢核", "tier": 3,
                                **{k: (list(v) if isinstance(v, list) else v) for k, v in DEEP_DEFAULTS.items()},
                                "in_shortlist": False})
    for d in watch_dicts:
        if not d.get("name"):
            d["name"] = watch_names.get(d["code"], "")

    # 階段二
    dcfg = cfg["deep_dive"]
    deep_info = {"enabled": bool(dcfg.get("enabled")) and not no_deep and len(uni) > 0, "attempted": 0, "ok": 0, "note": None}
    if deep_info["enabled"]:
        if loader is None:
            loader = default_deep_loader(config, cache_dir, float(dcfg["cache_max_age_hours"]))
        top_rows = cand_rows[: int(dcfg["top_n"])]
        todo: dict[str, list[dict]] = {}
        for r in top_rows + watch_dicts:
            todo.setdefault(r["code"], []).append(r)
        # 同一檔（例如既是候選又是自選）只抓一次，結果同步寫入所有引用的 dict
        unique_rows = [rows_[0] for rows_ in todo.values()]
        log(f"  階段二深入檢核：{len(unique_rows)} 檔（前 {len(top_rows)} 名候選＋自選股）")
        run_deep_dive(unique_rows, loader, dcfg, log=log)
        for rows_ in todo.values():
            for other in rows_[1:]:
                for k in DEEP_COPY_KEYS:
                    other[k] = rows_[0][k]
                other["deep_flags"] = list(rows_[0].get("deep_flags", []))
        deep_info["attempted"] = len(unique_rows)
        deep_info["ok"] = sum(1 for r in unique_rows if r.get("deep_done"))
        if deep_info["ok"] < deep_info["attempted"]:
            errs = {r.get("deep_error") for r in unique_rows if r.get("deep_error")}
            deep_info["note"] = f"{deep_info['attempted'] - deep_info['ok']} 檔深入檢核失敗：{'；'.join(sorted(e for e in errs if e))[:300]}"
    else:
        deep_info["note"] = ("全市場估值資料未取得，略過深入檢核（避免白白消耗 FinMind 額度）" if len(uni) == 0
                             else "深入檢核已停用（config screener.deep_dive.enabled 或 --no-deep）")
    for r in cand_rows + watch_dicts:
        r["all_flags"] = r["flags"] + r["deep_flags"]
        r["market_cap_yi"] = _fmt_money_yi(r["market_cap"])

    # 排序：深入檢核結論 tier 優先，再依估值分數
    cand_rows.sort(key=lambda r: (r["tier"], -(r["value_score"] or 0)))
    watch_dicts.sort(key=lambda r: (-(r["value_score"] or -1), r["code"]))

    data_dates = sorted({d for d in (uni["data_date"].dropna().unique().tolist() if len(uni) else [])})
    return {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "data_date": data_dates[-1] if data_dates else None,
        "cfg": cfg, "funnel": result["funnel"], "pool_size": result["pool_size"],
        "skipped_filters": result["skipped_filters"],
        "candidates": cand_rows, "watchlist": watch_dicts, "deep": deep_info,
        "diagnostics": market["diagnostics"], "availability": {k: bool(v) for k, v in availability.items()},
        "universe_size": len(uni), "is_demo": False,
    }


def _deep_merge(base: dict, over: dict | None) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def _merge_cfg(user_cfg: dict | None, overrides: dict | None) -> dict:
    return _deep_merge(_deep_merge(DEFAULT_SCREENER_CONFIG, user_cfg), overrides)


CSV_COLUMNS = [
    ("code", "代號"), ("name", "名稱"), ("market", "市場"), ("industry", "產業"), ("close", "收盤價"),
    ("pe", "本益比"), ("pb", "股價淨值比"), ("dy", "殖利率%"), ("yoy", "最新月營收年增%"),
    ("cum_yoy", "累計營收年增%"), ("market_cap_yi", "市值(億)"), ("value_score", "估值分數"),
    ("cheap_signals", "便宜訊號數"), ("compare_basis", "同業比較基準"), ("own_pe_pct", "自身PE位階%"),
    ("own_pe_median", "自身PE中位數"), ("roce_latest", "最新ROCE%"), ("roce_trend", "ROCE趨勢"),
    ("roce_basis", "ROCE對照基準"), ("eps_ttm", "近4季EPS"), ("verdict", "深入檢核結論"),
    ("is_watch", "自選股"), ("flag_text", "風險旗標"),
]


def export_csv(result: dict, path: Path) -> Path:
    rows = []
    seen = set()
    for r in result["candidates"] + [w for w in result["watchlist"] if w["code"] not in {c["code"] for c in result["candidates"]}]:
        if r["code"] in seen:
            continue
        seen.add(r["code"])
        rows.append({**r, "flag_text": "；".join(r.get("all_flags", []))})
    df = pd.DataFrame(rows)
    for key, _ in CSV_COLUMNS:
        if key not in df.columns:
            df[key] = None
    df = df[[k for k, _ in CSV_COLUMNS]].rename(columns=dict(CSV_COLUMNS))
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False, encoding="utf-8-sig")
    return path


def render_value_screen(result: dict, template_dir: str, output_dir: str, is_demo: bool = False,
                        csv_name: str = "value_screen.csv", write_csv: bool = True,
                        output_name: str = "value_screen.html", back_link: str | None = "index.html") -> Path:
    """back_link：頁首「回總覽頁」連結；None 或空字串則不顯示（獨立 repo 時用）。"""
    from jinja2 import Environment, FileSystemLoader
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    if write_csv:
        export_csv(result, out / csv_name)
    env = Environment(loader=FileSystemLoader(template_dir))
    ctx = {**result, "is_demo": is_demo, "csv_name": csv_name if write_csv else None, "back_link": back_link or None}
    html = env.get_template("value_screen_template.html").render(**ctx)
    p = out / output_name
    p.write_text(html, encoding="utf-8")
    return p


# ----------------------------------------------------------------------------
# 示範資料（不連網）
# ----------------------------------------------------------------------------
def demo_frames(extra_ids: list[str] | None = None, seed: int = 7) -> tuple[dict, dict]:
    """產生一份合成的全市場原始記錄（模擬官方欄位名稱），走完整的標準化流程，用於 --demo 與測試。
    extra_ids：確保這些代號（通常是自選股）出現在合成宇宙中。"""
    rng = np.random.default_rng(seed)
    inds = ["24", "25", "28", "26", "21", "10", "14", "17", "22", "02", "03", "05", "31", "15"]
    n = 360
    codes = [str(1101 + i * 5) for i in range(n)]
    extra_ids = [str(x) for x in (extra_ids or []) if _is_common_stock(str(x))]
    for e in extra_ids:
        if e not in codes:
            codes.append(e)
    names = {c: f"示範{c}" for c in codes}
    val_t, val_o, q_t, q_o, rev_t, rev_o, info_t, info_o = [], [], [], [], [], [], [], []
    for i, c in enumerate(codes):
        is_otc = (i % 3 == 0)
        ind = inds[i % len(inds)]
        price = float(np.round(np.exp(rng.normal(3.6, 0.8)), 2))
        profitable = rng.random() > 0.12
        pe = float(np.round(np.exp(rng.normal(2.7, 0.55)), 2)) if profitable else None
        pb = float(np.round(np.exp(rng.normal(0.45, 0.6)), 2))
        dy = float(np.round(max(0.0, rng.normal(3.6, 2.2)), 2))
        shares = float(np.round(rng.uniform(0.8e8, 12e8)))
        value = float(np.round(np.exp(rng.normal(17.8, 1.4))))
        yoy = float(np.round(rng.normal(8, 22), 2))
        date = "1150930"
        pe_s = "" if pe is None else f"{pe:.2f}"
        if is_otc:
            val_o.append({"Date": date, "SecuritiesCompanyCode": c, "CompanyName": names[c], "PriceEarningRatio": pe_s,
                          "DividendPerShare": "1", "YieldRatio": f"{dy:.2f}", "PriceBookRatio": f"{pb:.2f}"})
            q_o.append({"Date": date, "SecuritiesCompanyCode": c, "CompanyName": names[c], "Close": f"{price:.2f}",
                        "TradingShares": f"{int(value / price)}", "TransactionAmount": f"{int(value)}"})
            rev_o.append({"出表日期": date, "資料年月": "11509", "公司代號": c, "公司名稱": names[c], "產業別": ind,
                          "營業收入-當月營收": "1000", "營業收入-去年當月營收": "900",
                          "營業收入-去年同月增減(%)": f"{yoy}", "累計營業收入-前期比較增減(%)": f"{yoy - 3:.2f}"})
            info_o.append({"公司代號": c, "公司簡稱": names[c], "產業別": ind, "已發行普通股數或TDR原股發行股數": f"{int(shares)}"})
        else:
            val_t.append({"Date": date, "Code": c, "Name": names[c], "PEratio": pe_s, "DividendYield": f"{dy:.2f}", "PBratio": f"{pb:.2f}"})
            q_t.append({"Date": date, "Code": c, "Name": names[c], "TradeVolume": f"{int(value / price)}", "TradeValue": f"{int(value)}",
                        "ClosingPrice": f"{price:.2f}"})
            rev_t.append({"出表日期": date, "資料年月": "11509", "公司代號": c, "公司名稱": names[c], "產業別": ind,
                          "營業收入-當月營收": "1000", "營業收入-去年當月營收": "900",
                          "營業收入-去年同月增減(%)": f"{yoy}", "累計營業收入-前期比較增減(%)": f"{yoy - 3:.2f}"})
            info_t.append({"公司代號": c, "公司簡稱": names[c], "產業別": ind, "已發行普通股數或TDR原股發行股數": f"{int(shares)}"})
    # ETF 與 TDR 各塞一檔，驗證會被排除
    val_t.append({"Date": "1150930", "Code": "0050", "Name": "元大台灣50", "PEratio": "", "DividendYield": "2.5", "PBratio": "1.0"})
    val_t.append({"Date": "1150930", "Code": "9103", "Name": "示範TDR", "PEratio": "8", "DividendYield": "6", "PBratio": "0.8"})
    raw = {"valuation_twse": val_t, "valuation_tpex": val_o, "quotes_twse": q_t, "quotes_tpex": q_o,
           "revenue_twse": rev_t, "revenue_tpex": rev_o, "info_twse": info_t, "info_tpex": info_o}
    frames, diags = {}, {}
    for name, recs in raw.items():
        frames[name], diags[name] = standardize(recs, DATASET_KIND[name])
    return frames, raw


def demo_deep_loader(seed: int = 11, pe_map: dict | None = None, pb_map: dict | None = None):
    """合成 FinMind 長格式資料（與 compute_roce_history 預期的 type 名稱一致）。
    pe_map／pb_map：讓合成的歷史序列「結尾」落在階段一的當前值附近，位階才有意義。"""
    pe_map, pb_map = pe_map or {}, pb_map or {}

    def loader(stock_id: str) -> dict:
        rng = np.random.default_rng(int(stock_id) + seed)
        # PER / PBR 日資料約 3 年（以隨機游走產生，再整體平移使結尾落在當前值±15%）
        dates = pd.bdate_range(end=dt.date.today(), periods=750)
        pe_now = pe_map.get(stock_id) or float(np.exp(rng.normal(2.6, 0.3)))
        pb_now = pb_map.get(stock_id) or 1.2
        def _ar1(n, phi, sigma):
            x = np.zeros(n)
            for i in range(1, n):
                x[i] = phi * x[i - 1] + rng.normal(0, sigma)
            return x
        shift = rng.normal(0.08, 0.2)   # 歷史水位相對現在的平均偏移（多半略高於現在）
        pe_path = _ar1(len(dates), 0.992, 0.025)
        pe = np.clip(pe_now * np.exp(shift + pe_path - pe_path[-1] + rng.normal(0, 0.0, len(dates))), 2, 120)
        pb_path = _ar1(len(dates), 0.992, 0.02)
        pb = np.clip(pb_now * np.exp(shift * 0.6 + pb_path - pb_path[-1]), 0.2, 8)
        per_df = pd.DataFrame({"date": dates.strftime("%Y-%m-%d"), "stock_id": stock_id,
                               "dividend_yield": 3.5, "PER": pe.round(2), "PBR": pb.round(2)})
        # 年度 / 季度財報，2020~今年
        qdates = pd.date_range("2020-03-31", dt.date.today(), freq="QE")
        scale = float(np.exp(rng.normal(21, 0.6)))
        quality = rng.uniform(-0.02, 0.12)
        fin_rows, bal_rows = [], []
        for d in qdates:
            ds = d.strftime("%Y-%m-%d")
            fin_rows += [
                {"date": ds, "stock_id": stock_id, "type": "OperatingIncome", "value": scale * (0.05 + quality) / 4 * rng.uniform(0.7, 1.3), "origin_name": "營業利益"},
                {"date": ds, "stock_id": stock_id, "type": "InterestExpense", "value": scale * 0.004 * rng.uniform(0.8, 1.2), "origin_name": "利息費用"},
                {"date": ds, "stock_id": stock_id, "type": "EPS", "value": float(np.round((quality + 0.02) * 12 * rng.uniform(0.6, 1.4), 2)), "origin_name": "基本每股盈餘"},
            ]
            bal_rows += [
                {"date": ds, "stock_id": stock_id, "type": "TotalAssets", "value": scale * 1.0, "origin_name": "資產總計"},
                {"date": ds, "stock_id": stock_id, "type": "CurrentLiabilities", "value": scale * 0.3, "origin_name": "流動負債"},
                {"date": ds, "stock_id": stock_id, "type": "ShorttermBorrowings", "value": scale * 0.12, "origin_name": "短期借款"},
                {"date": ds, "stock_id": stock_id, "type": "LongtermBorrowings", "value": scale * 0.10, "origin_name": "長期借款"},
            ]
        return {"per": per_df, "financial": pd.DataFrame(fin_rows), "balance": pd.DataFrame(bal_rows)}
    return loader


def run_demo_screen(config: dict, watchlist: list[dict] | None = None, overrides: dict | None = None,
                    no_deep: bool = False, log=print) -> dict:
    """示範模式：用合成的官方格式原始資料走完整條流程（含欄位容錯比對與階段二）。"""
    import tempfile
    watchlist = watchlist if watchlist is not None else config.get("watchlist", [])
    ids = [str(w["stock_id"]) for w in watchlist]
    _, raw = demo_frames(ids)
    pe_map, pb_map = {}, {}
    for name in ("valuation_twse", "valuation_tpex"):
        for rec in raw[name]:
            code = rec.get("Code") or rec.get("SecuritiesCompanyCode")
            pe_map[code] = _to_float(rec.get("PEratio") or rec.get("PriceEarningRatio"))
            pb_map[code] = _to_float(rec.get("PBratio") or rec.get("PriceBookRatio"))

    def fake_get(url, timeout):
        for name, u in {**DEFAULT_ENDPOINTS, **((config.get("screener") or {}).get("endpoints") or {})}.items():
            if u == url:
                return raw[name]
        raise RuntimeError("unknown demo url")

    with tempfile.TemporaryDirectory() as tmp:
        res = run_value_screen({**config, "screener": {**(config.get("screener") or {})}}, tmp, watchlist=watchlist,
                               overrides=overrides, loader=demo_deep_loader(pe_map=pe_map, pb_map=pb_map), http_get=fake_get,
                               no_deep=no_deep, log=log)
    res["is_demo"] = True
    return res


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="低估值台股篩選器（獨立執行；也由 daily_update.py 呼叫）")
    ap.add_argument("--config", default=None, help="config.yaml 路徑（可省略，省略時用預設值且不含自選股）")
    ap.add_argument("--cache-dir", default="output/cache")
    ap.add_argument("--template-dir", default="templates")
    ap.add_argument("--output-dir", default="output")
    ap.add_argument("--output-name", default="value_screen.html", help="輸出 HTML 檔名（獨立 repo 發佈到 Pages 首頁時用 index.html）")
    ap.add_argument("--back-link", default=None,
                    help="頁首「回總覽頁」連結（網址或檔名）；省略時用 config 的 screener.back_link_url，仍沒有就不顯示")
    ap.add_argument("--demo", action="store_true", help="使用合成示範資料，不連網")
    ap.add_argument("--allow-empty", action="store_true",
                    help="全市場估值資料一檔都抓不到時，仍然輸出（含診斷訊息的）空白頁；預設會直接失敗並結束，"
                         "避免在排程中用空白頁蓋掉上一次成功的結果")
    ap.add_argument("--no-deep", action="store_true", help="只做階段一（不呼叫 FinMind）")
    ap.add_argument("--csv-only", action="store_true", help="只輸出 CSV，不產生 HTML")
    ap.add_argument("--top", type=int, default=None, help="候選檔數上限（screener.max_candidates）")
    ap.add_argument("--max-pe", type=float, default=None)
    ap.add_argument("--max-pb", type=float, default=None)
    ap.add_argument("--min-yield", type=float, default=None, help="殖利率下限（%%）")
    ap.add_argument("--min-signals", type=int, default=None, help="三個便宜訊號至少成立幾個")
    ap.add_argument("--min-revenue-yoy", type=float, default=None)
    args = ap.parse_args()

    config: dict = {}
    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    overrides = {k: v for k, v in {
        "max_candidates": args.top, "max_pe": args.max_pe, "max_pb": args.max_pb,
        "min_dividend_yield_pct": args.min_yield, "min_cheap_signals": args.min_signals,
        "min_revenue_yoy_pct": args.min_revenue_yoy}.items() if v is not None}

    if args.demo:
        result = run_demo_screen(config, overrides=overrides, no_deep=args.no_deep)
    else:
        result = run_value_screen(config, args.cache_dir, overrides=overrides, no_deep=args.no_deep)

    if result.get("universe_size", 0) == 0 and not args.demo and not args.allow_empty:
        print("✗ 一檔估值資料都沒抓到（網路、網址或官方改版）。不輸出頁面，避免蓋掉上一次的結果；診斷如下：")
        for d in result["diagnostics"]:
            print(f"   - {d['dataset']}: {d['rows']} 筆｜來源 {d['source']}｜錯誤 {d['error']}｜缺欄位 {d['missing_required']}")
        raise SystemExit(2)

    if args.csv_only:
        p = export_csv(result, Path(args.output_dir) / "value_screen.csv")
    else:
        back = args.back_link or (config.get("screener") or {}).get("back_link_url") or None
        p = render_value_screen(result, args.template_dir, args.output_dir, is_demo=args.demo,
                                output_name=args.output_name, back_link=back)
    print(f"候選 {len(result['candidates'])} 檔 -> {p}")


if __name__ == "__main__":
    main()
