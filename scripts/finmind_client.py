"""
finmind_client.py
==================
精簡版 FinMind 客戶端：只包含低估值篩選器階段二（深入檢核）會用到的三個資料集。
（本檔內容取自「台股波段 AI Agent 儀表板」的 fetch_data.py，只保留必要部分。）

額度用盡（HTTP 402）會拋出訊息含「額度已用盡」的 RuntimeError，value_screener 看到就會停止
後續深入檢核，不會一路重試把額度耗光。
"""
from __future__ import annotations

import os
import time

import pandas as pd
import requests

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"

DATASETS = {
    "per": "TaiwanStockPER",
    "financial_statements": "TaiwanStockFinancialStatements",
    "balance_sheet": "TaiwanStockBalanceSheet",
}


def resolve_token(config: dict) -> str:
    """優先用環境變數 FINMIND_TOKEN（GitHub Actions 的 secret），其次 config 的 finmind.token
    （範例檔裡的 YOUR_FINMIND_TOKEN 佔位字串視為沒填）。沒有 token 也能跑，只是 FinMind 額度較低。"""
    env = os.environ.get("FINMIND_TOKEN", "").strip()
    if env:
        return env
    tok = str((config.get("finmind") or {}).get("token", "") or "").strip()
    return "" if tok.startswith("YOUR_") else tok


def fetch_dataset(dataset: str, stock_id: str, start_date: str, token: str,
                  retries: int = 3, backoff: float = 1.5) -> pd.DataFrame:
    params = {"dataset": dataset, "data_id": stock_id, "start_date": start_date}
    if token:
        params["token"] = token

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(FINMIND_URL, params=params, timeout=20)
            if resp.status_code == 402:
                raise RuntimeError(
                    f"[{dataset}] FinMind 額度已用盡 (HTTP 402)。"
                    "請稍後再試、註冊/升級帳號，或降低抓取頻率。"
                )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("status") != 200 and "data" not in payload:
                raise RuntimeError(f"[{dataset}] API 回應異常: {payload.get('msg')}")
            return pd.DataFrame(payload.get("data", []))
        except Exception as e:  # noqa: BLE001
            last_err = e
            if "額度已用盡" in str(e):
                raise  # 額度用盡不重試
            if attempt < retries:
                time.sleep(backoff ** attempt)
    raise RuntimeError(f"[{dataset}] 抓取失敗，已重試 {retries} 次: {last_err}")
