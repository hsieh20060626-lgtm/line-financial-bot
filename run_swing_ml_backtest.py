"""Run real Taiwan-stock historical walk-forward tests for the experimental swing ML model.

Research-only: downloads adjusted daily OHLCV, splits stocks/ETFs, and writes JSON/CSV.
This is a ranking diagnostic, not a portfolio P&L simulation.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import yfinance as yf

import swing_ml
from swing_scanner import TW_STOCK_NAMES, TW_ETF_NAMES, _extract_ticker_frame

OUT = Path("backtest-results")
OUT.mkdir(exist_ok=True)


def download_universe(tickers):
    raw = yf.download(
        tickers=tickers, period="10y", interval="1d", group_by="ticker",
        auto_adjust=True, threads=True, progress=False, timeout=30,
    )
    frames = {}
    for ticker in tickers:
        frame = _extract_ticker_frame(raw, ticker)
        if len(frame) >= 260:
            frames[ticker] = frame
    return frames


def run_group(label, tickers, top_n):
    frames = download_universe(tickers)
    details = {
        "group": label, "requested_tickers": len(tickers),
        "downloaded_tickers": len(frames),
        "date_start": min((str(x.index.min().date()) for x in frames.values()), default=None),
        "date_end": max((str(x.index.max().date()) for x in frames.values()), default=None),
        "horizons": {},
    }
    for horizon in (5, 20):
        result = swing_ml.walk_forward_backtest(
            frames, horizon=horizon, top_n=min(top_n, len(frames)),
            min_train_samples=500, ridge_alpha=10.0,
            evaluation_start="2021-01-01", max_eval_days=252,
        ) if frames else {"status": "insufficient_data", "message": "No valid OHLCV frames"}
        details["horizons"][str(horizon)] = result
    return details


def main():
    stock = run_group("stocks_top5", list(TW_STOCK_NAMES), 5)
    etf = run_group("etfs_top3", list(TW_ETF_NAMES), 3)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Yahoo Finance via yfinance; auto_adjust=True; daily OHLCV; period=10y",
        "evaluation_window": "2021-01-01 onward; at most latest 252 evaluation dates",
        "method": "walk-forward Ridge ML vs 60/120d risk-adjusted momentum; training labels must mature before prediction date",
        "important_limitations": [
            "Ranking diagnostic with overlapping 5/20-session forward labels; not investable portfolio P&L.",
            "No fees, slippage, taxes, or position sizing.",
            "This first run does not yet apply the 0050 > MA60 market regime gate from production scanner.",
            "Universe is current scanner constituents, so survivorship bias is present.",
            "Yahoo adjusted OHLCV history and ticker coverage can be incomplete; inspect counts/date ranges.",
            "Baseline volatility floor in swing_ml is currently 0.15 for both groups; ETF baseline does not yet match production's 0.12 floor."
        ],
        "stocks": stock, "etfs": etf,
    }
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    rows = []
    for group in (stock, etf):
        for horizon, result in group["horizons"].items():
            rows.append({
                "group": group["group"], "horizon_sessions": horizon,
                "downloaded_tickers": group["downloaded_tickers"],
                "status": result.get("status"),
                "evaluated_days": result.get("evaluated_days"),
                "ml_mean_return_pct": result.get("model_topn_mean_return_pct"),
                "baseline_mean_return_pct": result.get("baseline_topn_mean_return_pct"),
                "difference_pct_points": result.get("mean_return_difference_pct_points"),
                "ml_win_rate_pct": result.get("model_topn_win_rate_pct"),
                "baseline_win_rate_pct": result.get("baseline_topn_win_rate_pct"),
                "message": result.get("message"),
            })
    pd.DataFrame(rows).to_csv(OUT / "summary.csv", index=False, encoding="utf-8-sig")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
