"""Optional FinMind historical chip-data adapter for Taiwan swing research.

Uses the public FinMind v4 API. No credentials are required for the anonymous
quota; FINMIND_TOKEN may be supplied as a GitHub Actions secret to raise quota.
All chip features are shifted by one trading session before joining price bars,
so the model never relies on same-day chip figures that may be published later.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import numpy as np
import pandas as pd
import requests

API_URL = "https://api.finmindtrade.com/api/v4/data"
DATASETS = {
    "institutional": "TaiwanStockInstitutionalInvestorsBuySell",
    "margin": "TaiwanStockMarginPurchaseShortSale",
    "short_balance": "TaiwanDailyShortSaleBalances",
}
CHIP_FEATURE_NAMES = (
    "foreign_net_buy_5d_to_volume",
    "trust_net_buy_5d_to_volume",
    "dealer_net_buy_5d_to_volume",
    "margin_balance_change_5d_pct",
    "short_balance_change_5d_pct",
    "sbl_balance_change_5d_pct",
    "institutional_available",
    "margin_available",
    "short_balance_available",
)


def _request_dataset(session: requests.Session, dataset: str, ticker: str,
                     start_date: str, end_date: str, token: str | None,
                     timeout: int = 15) -> pd.DataFrame:
    params = {"dataset": dataset, "data_id": ticker,
              "start_date": start_date, "end_date": end_date}
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            response = session.get(API_URL, params=params, headers=headers, timeout=timeout)
            response.raise_for_status()
            payload: dict[str, Any] = response.json()
            if payload.get("status") not in (None, 200, "200"):
                raise RuntimeError(f"FinMind {dataset}/{ticker}: {payload.get('msg', payload)}")
            rows = payload.get("data", [])
            return pd.DataFrame(rows)
        except Exception as exc:  # retry transient network / rate-limit errors
            last_error = exc
            if attempt < 1:
                time.sleep(0.75)
    raise RuntimeError(f"FinMind query failed: {dataset}/{ticker}: {last_error}")


def download_chip_history(tickers: list[str], start_date: str, end_date: str,
                          token: str | None = None, pause_seconds: float = 0.15,
                          max_workers: int = 4
                          ) -> tuple[dict[str, dict[str, pd.DataFrame]], dict[str, Any]]:
    """Download three daily chip datasets per ticker with bounded concurrency.

    The scanner universe requests at most 198 calls (66 tickers x 3 datasets),
    below FinMind's documented anonymous hourly quota. Each worker owns its
    Session; bounded timeouts keep stalled requests from consuming the job limit.
    """
    token = token or os.getenv("FINMIND_TOKEN")
    result: dict[str, dict[str, pd.DataFrame]] = {}
    errors: list[str] = []
    counts = {key: 0 for key in DATASETS}

    def fetch_one(ticker: str):
        per_ticker: dict[str, pd.DataFrame] = {}
        failures: list[str] = []
        with requests.Session() as session:
            for key, dataset in DATASETS.items():
                try:
                    per_ticker[key] = _request_dataset(session, dataset, ticker, start_date, end_date, token)
                except Exception as exc:
                    failures.append(str(exc))
                    per_ticker[key] = pd.DataFrame()
                time.sleep(pause_seconds)
        return ticker, per_ticker, failures

    workers = max(1, min(int(max_workers), len(tickers) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_one, ticker): ticker for ticker in tickers}
        for future in as_completed(futures):
            ticker = futures[future]
            try:
                key, per_ticker, failures = future.result()
            except Exception as exc:
                key = ticker
                per_ticker = {name: pd.DataFrame() for name in DATASETS}
                failures = [str(exc)]
            result[key] = per_ticker
            errors.extend(failures)
            for dataset_key, frame in per_ticker.items():
                counts[dataset_key] += len(frame)
            if len(result) % 10 == 0 or len(result) == len(tickers):
                print(f"FinMind progress: {len(result)}/{len(tickers)} tickers", flush=True)

    result = {ticker: result[ticker] for ticker in tickers if ticker in result}
    meta = {
        "provider": "FinMind v4",
        "token_configured": bool(token),
        "requested_tickers": len(tickers),
        "completed_tickers": len(result),
        "worker_count": workers,
        "rows_by_dataset": counts,
        "failed_queries": len(errors),
        "errors_sample": errors[:20],
        "note": "FinMind anonymous quota is documented as 300 requests/hour; registered token 600/hour. "
                "This run makes up to three requests per ticker, with four bounded workers by default.",
    }
    return result, meta


def _date_frame(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty or "date" not in frame.columns:
        return pd.DataFrame()
    out = frame.copy()
    out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.normalize()
    return out.dropna(subset=["date"]).sort_values("date").set_index("date")


def build_chip_features(price_frame: pd.DataFrame,
                        datasets: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Return lagged, normalized features indexed to price dates; missing != zero."""
    index = pd.DatetimeIndex(price_frame.index)
    if index.tz is not None:
        index = index.tz_localize(None)
    index = index.normalize()
    out = pd.DataFrame(index=index)
    volume = pd.Series(price_frame["Volume"].to_numpy(dtype=float), index=index)
    avg_volume = volume.rolling(20, min_periods=10).mean().replace(0, np.nan)

    inst = _date_frame(datasets.get("institutional", pd.DataFrame()))
    if not inst.empty and {"name", "buy", "sell"}.issubset(inst.columns):
        inst["net"] = pd.to_numeric(inst["buy"], errors="coerce").fillna(0) - pd.to_numeric(inst["sell"], errors="coerce").fillna(0)
        for col, names in (
            ("foreign_net_buy_5d_to_volume", {"Foreign_Investor"}),
            ("trust_net_buy_5d_to_volume", {"Investment_Trust"}),
            ("dealer_net_buy_5d_to_volume", {"Dealer", "Dealer_self", "Dealer_Hedging"}),
        ):
            daily = inst[inst["name"].isin(names)].groupby(level=0)["net"].sum()
            out[col] = daily.reindex(index).rolling(5, min_periods=3).sum() / avg_volume
        out["institutional_available"] = out.index.isin(inst.index).astype(float)
    else:
        for col in CHIP_FEATURE_NAMES[:3]:
            out[col] = np.nan
        out["institutional_available"] = 0.0

    margin = _date_frame(datasets.get("margin", pd.DataFrame()))
    if not margin.empty and "MarginPurchaseTodayBalance" in margin.columns:
        balance = pd.to_numeric(margin["MarginPurchaseTodayBalance"], errors="coerce").groupby(level=0).last().reindex(index)
        out["margin_balance_change_5d_pct"] = balance.pct_change(5)
        out["margin_available"] = out.index.isin(margin.index).astype(float)
    else:
        out["margin_balance_change_5d_pct"] = np.nan
        out["margin_available"] = 0.0

    short = _date_frame(datasets.get("short_balance", pd.DataFrame()))
    if not short.empty and "MarginShortSalesCurrentDayBalance" in short.columns:
        balance = pd.to_numeric(short["MarginShortSalesCurrentDayBalance"], errors="coerce").groupby(level=0).last().reindex(index)
        out["short_balance_change_5d_pct"] = balance.pct_change(5)
        out["short_balance_available"] = out.index.isin(short.index).astype(float)
        if "SBLShortSalesCurrentDayBalance" in short.columns:
            sbl = pd.to_numeric(short["SBLShortSalesCurrentDayBalance"], errors="coerce").groupby(level=0).last().reindex(index)
            out["sbl_balance_change_5d_pct"] = sbl.pct_change(5)
        else:
            out["sbl_balance_change_5d_pct"] = np.nan
    else:
        out["short_balance_change_5d_pct"] = np.nan
        out["sbl_balance_change_5d_pct"] = np.nan
        out["short_balance_available"] = 0.0

    # Lag every observed value one trading bar: features at close t use chip data
    # known no later than the previous session. Availability flags follow the lag.
    for col in CHIP_FEATURE_NAMES:
        if col not in out:
            out[col] = np.nan
        out[col] = out[col].shift(1)

    # A missing prior-session observation means the source was not yet available,
    # not an unknown availability state. Keep numeric feature values as NaN.
    for col in ("institutional_available", "margin_available", "short_balance_available"):
        out[col] = out[col].fillna(0.0)
    return out.loc[:, CHIP_FEATURE_NAMES]
