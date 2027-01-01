"""Second-round walk-forward research with NTU-inspired controls.

This is a research diagnostic, not a deployable portfolio backtest. Signals are
formed after each session close using data available through that close. Each
selected cohort is measured close-to-close over 5/20 sessions. Cohorts overlap.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

import swing_ml
from swing_data_sources import CHIP_FEATURE_NAMES, build_chip_features, download_chip_history
from swing_scanner import TW_STOCK_NAMES, TW_ETF_NAMES, _extract_ticker_frame

OUT = Path("backtest-results-v2")
OUT.mkdir(exist_ok=True)
EVALUATION_START = "2021-01-01"
MAX_EVAL_DAYS = 252
SEEDS = (42, 64, 128, 256, 512)
ROUND_TRIP_COST = {"stocks": 0.00585, "etfs": 0.00385}


def download_frames(tickers):
    raw = yf.download(
        tickers=tickers, period="10y", interval="1d", group_by="ticker",
        auto_adjust=True, threads=True, progress=False, timeout=30,
    )
    result = {}
    for ticker in tickers:
        frame = _extract_ticker_frame(raw, ticker)
        if len(frame) >= 260:
            result[ticker] = frame
    return result


def download_benchmark():
    raw = yf.download("0050.TW", period="10y", interval="1d",
                      auto_adjust=True, progress=False, timeout=30)
    frame = _extract_ticker_frame(raw, "0050.TW")
    if frame.empty:
        raise RuntimeError("無法下載 0050.TW，不能驗證 MA60 市場濾網")
    close = frame["Close"]
    return (close > close.rolling(60, min_periods=60).mean()).astype(bool)


def market_is_bull(regime, day):
    idx = regime.index
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    key = pd.Timestamp(day).tz_localize(None).normalize()
    pos = idx.searchsorted(key, side="right") - 1
    if pos < 0:
        return False
    return bool(regime.iloc[pos]) if pd.notna(regime.iloc[pos]) else False


def baseline_score(sample, vol_floor):
    f = sample["features"]
    annual_vol = max(float(f[4]) * np.sqrt(252.0), vol_floor)
    return (0.5 * float(f[2]) + 0.5 * float(f[3])) / annual_vol


def run_one(frames, regime, horizon, top_n, vol_floor, cost, seed, chip_features):
    def augmented(sample):
        base = sample["features"]
        frame = chip_features.get(sample["ticker"])
        if frame is None or sample["date"] not in frame.index:
            extra = np.zeros(len(CHIP_FEATURE_NAMES), dtype=float)
        else:
            row = frame.loc[sample["date"], list(CHIP_FEATURE_NAMES)]
            extra = np.nan_to_num(row.to_numpy(dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
        return np.concatenate([base, extra])
    samples, by_date = swing_ml._prepare_samples(frames, horizon)
    days = sorted(d for d in by_date if d >= pd.Timestamp(EVALUATION_START))[-MAX_EVAL_DAYS:]
    ml_returns, base_returns = [], []
    daily_ml, daily_base = [], []
    selected_days = 0
    train_counts = []
    rng = np.random.default_rng(seed)

    for day in days:
        if not market_is_bull(regime, day):
            continue
        candidates = by_date[day]
        train = [s for s in samples if s["label_end_date"] < day]
        if len(train) < 500 or len(candidates) < top_n:
            continue
        train_x = np.vstack([augmented(s) for s in train])
        train_y = np.asarray([s["forward_return"] for s in train], dtype=float)
        test_x = np.vstack([augmented(s) for s in candidates])

        # Ridge is deterministic; seed-specific bootstrap rows test training stability.
        if seed != 42:
            boot = rng.integers(0, len(train_y), size=len(train_y))
            x_fit, y_fit = train_x[boot], train_y[boot]
        else:
            x_fit, y_fit = train_x, train_y
        prediction = swing_ml._fit_ridge_predict(x_fit, y_fit, test_x, alpha=10.0)

        ml_idx = np.argsort(-prediction)[:top_n]
        base_scores = np.asarray([baseline_score(s, vol_floor) for s in candidates])
        base_idx = np.argsort(-base_scores)[:top_n]

        # Conservative round-trip friction estimate: fees both sides + sell tax.
        m = [candidates[int(i)]["forward_return"] - cost for i in ml_idx]
        b = [candidates[int(i)]["forward_return"] - cost for i in base_idx]
        ml_returns.extend(m)
        base_returns.extend(b)
        daily_ml.append(float(np.mean(m)))
        daily_base.append(float(np.mean(b)))
        train_counts.append(len(train))
        selected_days += 1

    if not selected_days:
        return {"status": "insufficient_data", "evaluated_days": 0}
    m = np.asarray(ml_returns)
    b = np.asarray(base_returns)
    return {
        "status": "ok", "seed": seed, "evaluated_days": selected_days,
        "selected_stock_days": len(ml_returns),
        "mean_training_samples": float(np.mean(train_counts)),
        "ml_mean_net_return_pct": float(m.mean() * 100),
        "baseline_mean_net_return_pct": float(b.mean() * 100),
        "difference_pct_points": float((m.mean() - b.mean()) * 100),
        "ml_win_rate_pct": float((m > 0).mean() * 100),
        "baseline_win_rate_pct": float((b > 0).mean() * 100),
        "ml_daily_mean_net_return_pct": float(np.mean(daily_ml) * 100),
        "baseline_daily_mean_net_return_pct": float(np.mean(daily_base) * 100),
        "ml_worst_pick_pct": float(m.min() * 100),
        "baseline_worst_pick_pct": float(b.min() * 100),
    }


def run_group(name, tickers, top_n, regime):
    frames = download_frames(tickers)
    chip_raw, chip_meta = download_chip_history(
        list(frames), start_date="2016-01-01",
        end_date=datetime.now(timezone.utc).date().isoformat(),
    ) if frames else ({}, {"provider": "FinMind v4", "requested_tickers": 0})
    chip_features = {
        ticker: build_chip_features(frame, chip_raw.get(ticker, {}))
        for ticker, frame in frames.items()
    }
    is_etf = name == "etfs"
    floor = 0.12 if is_etf else 0.15
    cost = ROUND_TRIP_COST[name]
    group = {
        "group": name, "requested_tickers": len(tickers),
        "downloaded_tickers": len(frames),
        "date_start": min((str(f.index.min().date()) for f in frames.values()), default=None),
        "date_end": max((str(f.index.max().date()) for f in frames.values()), default=None),
        "baseline_volatility_floor": floor,
        "estimated_round_trip_cost_pct": cost * 100,
        "chip_data": chip_meta,
        "horizons": {},
    }
    for horizon in (5, 20):
        runs = [run_one(frames, regime, horizon, min(top_n, len(frames)), floor, cost, seed, chip_features)
                for seed in SEEDS] if frames else []
        valid = [r for r in runs if r.get("status") == "ok"]
        if valid:
            keys = ("ml_mean_net_return_pct", "baseline_mean_net_return_pct",
                    "difference_pct_points", "ml_win_rate_pct", "baseline_win_rate_pct")
            summary = {k: float(np.mean([r[k] for r in valid])) for k in keys}
            summary["seed_std_difference_pct_points"] = float(
                np.std([r["difference_pct_points"] for r in valid], ddof=0))
            summary["seed_runs"] = runs
            summary["status"] = "ok"
        else:
            summary = {"status": "insufficient_data", "seed_runs": runs}
        group["horizons"][str(horizon)] = summary
    return group


def main():
    regime = download_benchmark()
    stocks = run_group("stocks", list(TW_STOCK_NAMES), 5, regime)
    etfs = run_group("etfs", list(TW_ETF_NAMES), 3, regime)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "method": "walk-forward Ridge regression; matured labels only; 0050 close > MA60 gate; top-N; 5 bootstrap seeds; FinMind lagged institutional/margin/short-balance features",
        "ntu_research_adaptations": [
            "Strict chronological walk-forward; training-only fitting; no future label before prediction date.",
            "Relative volume, momentum, volatility, moving-average distance, ATR, RSI and intraday/range features reused from the first-round feature set.",
            "Separate model groups and consistent date folds; five seed runs with bootstrap resampling to assess training-sample sensitivity.",
            "NTU-inspired institutional, margin and short-balance features are fetched from FinMind and lagged by one trading session; global-market features are not yet included."
        ],
        "evaluation_window": f"{EVALUATION_START} onward; at most {MAX_EVAL_DAYS} dates",
        "cost_assumptions": "Stocks 0.585% round-trip; ETFs 0.385% round-trip, approximating 0.1425% fee per side plus sell-side tax. No broker discount.",
        "limitations": [
            "Overlapping forward-return cohorts; returns are per selected stock-date, not a capital-constrained portfolio equity curve.",
            "No position sizing, liquidity constraints, partial fills, stop-loss execution or cash drag.",
            "Current scanner universe creates survivorship bias; Yahoo adjusted history may be incomplete.",
            "0050 regime is applied using same-day close, so execution is assumed no earlier than the next session.",
            "Five seeds use bootstrap resampling of training rows; they are sensitivity checks, not independent market regimes.",
            "FinMind historical values may be revised after initial publication; one-session lag reduces same-day publication risk but cannot eliminate later data revisions.",
            "Missing chip observations are represented as neutral zero values plus source-availability flags; coverage must be inspected before interpreting model weights.",
            "NTU project predicts intraday direction; this project predicts 5/20-session returns, so its reported score is not directly comparable."
        ],
        "stocks": stocks, "etfs": etfs,
    }
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    rows = []
    for group in (stocks, etfs):
        for horizon, result in group["horizons"].items():
            rows.append({"group": group["group"], "horizon_sessions": horizon,
                         "downloaded_tickers": group["downloaded_tickers"],
                         "status": result["status"],
                         "ml_mean_net_return_pct": result.get("ml_mean_net_return_pct"),
                         "baseline_mean_net_return_pct": result.get("baseline_mean_net_return_pct"),
                         "difference_pct_points": result.get("difference_pct_points"),
                         "ml_win_rate_pct": result.get("ml_win_rate_pct"),
                         "baseline_win_rate_pct": result.get("baseline_win_rate_pct"),
                         "seed_std_difference_pct_points": result.get("seed_std_difference_pct_points")})
    pd.DataFrame(rows).to_csv(OUT / "summary.csv", index=False, encoding="utf-8-sig")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
