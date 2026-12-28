"""Experimental, leakage-safe ML ranking research for the Taiwan swing scanner.

This module is deliberately separate from the production scanner. It uses only the
project's existing NumPy/Pandas dependencies and a regularized linear model so the
first experiment is reproducible without adding a heavy runtime dependency.

Labels are forward close-to-close returns over 5 or 20 trading sessions. Every
walk-forward training sample must have fully matured (label_end_date < prediction
date), preventing overlapping future information from entering a prediction.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

import numpy as np
import pandas as pd

FEATURE_NAMES = (
    "ret_5", "ret_20", "ret_60", "ret_120",
    "volatility_20", "relative_volume_20",
    "ma20_gap", "ma60_gap", "atr_pct",
    "rsi_14", "intraday_return", "range_pct",
)
MIN_HISTORY = 121


def _safe_ratio(numerator: float, denominator: float) -> float:
    if not np.isfinite(numerator) or not np.isfinite(denominator) or denominator == 0:
        return float("nan")
    return float(numerator / denominator)


def _feature_at(frame: pd.DataFrame, i: int) -> np.ndarray | None:
    """Build features using bars through i only; all price fields are adjusted OHLC."""
    if i < MIN_HISTORY:
        return None
    required = ("Open", "High", "Low", "Close", "Volume")
    if any(column not in frame.columns for column in required):
        return None

    close = frame["Close"].to_numpy(dtype=float)
    high = frame["High"].to_numpy(dtype=float)
    low = frame["Low"].to_numpy(dtype=float)
    open_ = frame["Open"].to_numpy(dtype=float)
    volume = frame["Volume"].to_numpy(dtype=float)
    current = close[i]
    if not np.isfinite(current) or current <= 0:
        return None

    returns = pd.Series(close[: i + 1]).pct_change()
    vol20 = float(returns.iloc[-20:].std(ddof=1))
    prior_volume = volume[i - 20:i]
    mean_volume = float(np.nanmean(prior_volume)) if len(prior_volume) else float("nan")
    ma20 = float(np.nanmean(close[i - 19:i + 1]))
    ma60 = float(np.nanmean(close[i - 59:i + 1]))

    # True-range ATR uses only the current and previous completed bars.
    prev_close = close[i - 1]
    tr_window = np.maximum(
        high[i - 13:i + 1] - low[i - 13:i + 1],
        np.maximum(
            np.abs(high[i - 13:i + 1] - close[i - 14:i]),
            np.abs(low[i - 13:i + 1] - close[i - 14:i]),
        ),
    )
    atr_pct = float(np.nanmean(tr_window) / current)

    delta = np.diff(close[i - 14:i + 1])
    gains = np.clip(delta, 0, None)
    losses = np.clip(-delta, 0, None)
    avg_gain = float(np.mean(gains))
    avg_loss = float(np.mean(losses))
    rsi = 100.0 if avg_loss == 0 and avg_gain > 0 else (
        50.0 if avg_gain == 0 and avg_loss == 0 else
        100.0 - 100.0 / (1.0 + avg_gain / avg_loss) if avg_loss > 0 else 0.0
    )

    values = np.array([
        _safe_ratio(current, close[i - 5]) - 1.0,
        _safe_ratio(current, close[i - 20]) - 1.0,
        _safe_ratio(current, close[i - 60]) - 1.0,
        _safe_ratio(current, close[i - 120]) - 1.0,
        vol20,
        _safe_ratio(volume[i], mean_volume),
        _safe_ratio(current, ma20) - 1.0,
        _safe_ratio(current, ma60) - 1.0,
        atr_pct,
        rsi / 100.0,
        _safe_ratio(current, open_[i]) - 1.0,
        _safe_ratio(high[i] - low[i], current),
    ], dtype=float)
    if not np.all(np.isfinite(values)):
        return None
    return values


def _prepare_samples(
    frames: dict[str, pd.DataFrame], horizon: int
) -> tuple[list[dict[str, Any]], dict[pd.Timestamp, list[dict[str, Any]]]]:
    """Create point-in-time feature rows and forward labels for each ticker."""
    samples: list[dict[str, Any]] = []
    by_date: dict[pd.Timestamp, list[dict[str, Any]]] = defaultdict(list)
    for ticker, raw in frames.items():
        if raw is None or raw.empty or len(raw) <= MIN_HISTORY + horizon:
            continue
        frame = raw.sort_index()
        dates = pd.DatetimeIndex(frame.index)
        if dates.tz is not None:
            dates = dates.tz_localize(None)
        dates = dates.normalize()
        close = frame["Close"].to_numpy(dtype=float)
        for i in range(MIN_HISTORY, len(frame) - horizon):
            features = _feature_at(frame, i)
            if features is None:
                continue
            start, end = close[i], close[i + horizon]
            if not np.isfinite(start) or not np.isfinite(end) or start <= 0:
                continue
            sample = {
                "ticker": ticker,
                "date": pd.Timestamp(dates[i]),
                "label_end_date": pd.Timestamp(dates[i + horizon]),
                "features": features,
                "forward_return": float(end / start - 1.0),
            }
            samples.append(sample)
            by_date[sample["date"]].append(sample)
    return samples, by_date


def _fit_ridge_predict(
    train_x: np.ndarray, train_y: np.ndarray, predict_x: np.ndarray, alpha: float
) -> np.ndarray:
    """Standardized ridge regression with an unpenalized intercept."""
    mean = np.mean(train_x, axis=0)
    scale = np.std(train_x, axis=0)
    scale[scale < 1e-9] = 1.0
    x = (train_x - mean) / scale
    xp = (predict_x - mean) / scale
    y_mean = float(np.mean(train_y))
    yc = train_y - y_mean
    gram = x.T @ x + alpha * np.eye(x.shape[1])
    weights = np.linalg.solve(gram, x.T @ yc)
    return xp @ weights + y_mean


def walk_forward_backtest(
    frames: dict[str, pd.DataFrame],
    horizon: int = 20,
    top_n: int = 5,
    min_train_samples: int = 500,
    ridge_alpha: float = 10.0,
    evaluation_start: str | None = None,
    max_eval_days: int | None = 120,
) -> dict[str, Any]:
    """Compare ML ranking with existing 60/120d risk-adjusted momentum ranking.

    Only training labels whose end date is strictly before the evaluation date are
    eligible. The returned scores are research metrics, not realized live returns.
    """
    if horizon not in (5, 20):
        raise ValueError("horizon must be 5 or 20 trading sessions")
    if top_n < 1 or min_train_samples < 1 or ridge_alpha < 0:
        raise ValueError("top_n/min_train_samples must be positive and ridge_alpha nonnegative")

    samples, by_date = _prepare_samples(frames, horizon)
    dates = sorted(by_date)
    if evaluation_start:
        start = pd.Timestamp(evaluation_start)
        dates = [day for day in dates if day >= start]
    if max_eval_days is not None:
        dates = dates[-max_eval_days:]

    model_returns: list[float] = []
    baseline_returns: list[float] = []
    model_daily: list[float] = []
    baseline_daily: list[float] = []
    evaluated_days = 0
    training_counts: list[int] = []

    for day in dates:
        candidates = by_date[day]
        train = [s for s in samples if s["label_end_date"] < day]
        if len(train) < min_train_samples or len(candidates) < top_n:
            continue
        train_x = np.vstack([s["features"] for s in train])
        train_y = np.asarray([s["forward_return"] for s in train], dtype=float)
        test_x = np.vstack([s["features"] for s in candidates])
        predictions = _fit_ridge_predict(train_x, train_y, test_x, ridge_alpha)

        # Match the scanner's current risk-adjusted 60/120-day momentum formula.
        baseline_scores = []
        for sample in candidates:
            f = sample["features"]
            vol = max(float(f[4]) * np.sqrt(252.0), 0.15)
            baseline_scores.append((0.5 * float(f[2]) + 0.5 * float(f[3])) / vol)

        model_idx = np.argsort(-predictions)[:top_n]
        base_idx = np.argsort(-np.asarray(baseline_scores))[:top_n]
        model_day = [candidates[int(i)]["forward_return"] for i in model_idx]
        base_day = [candidates[int(i)]["forward_return"] for i in base_idx]
        model_returns.extend(model_day)
        baseline_returns.extend(base_day)
        model_daily.append(float(np.mean(model_day)))
        baseline_daily.append(float(np.mean(base_day)))
        training_counts.append(len(train))
        evaluated_days += 1

    if not evaluated_days:
        return {
            "status": "insufficient_data",
            "horizon": horizon,
            "evaluated_days": 0,
            "training_samples": len(samples),
            "message": "歷史資料不足以建立無資料洩漏的 walk-forward 訓練與驗證區間。",
        }

    model_mean = float(np.mean(model_returns))
    baseline_mean = float(np.mean(baseline_returns))
    return {
        "status": "ok",
        "horizon": horizon,
        "top_n": top_n,
        "evaluated_days": evaluated_days,
        "training_samples": len(samples),
        "mean_training_samples": float(np.mean(training_counts)),
        "model_topn_mean_return_pct": model_mean * 100.0,
        "baseline_topn_mean_return_pct": baseline_mean * 100.0,
        "model_topn_win_rate_pct": float(np.mean(np.asarray(model_returns) > 0) * 100.0),
        "baseline_topn_win_rate_pct": float(np.mean(np.asarray(baseline_returns) > 0) * 100.0),
        "model_daily_topn_mean_return_pct": float(np.mean(model_daily) * 100.0),
        "baseline_daily_topn_mean_return_pct": float(np.mean(baseline_daily) * 100.0),
        "mean_return_difference_pct_points": (model_mean - baseline_mean) * 100.0,
        "feature_names": list(FEATURE_NAMES),
        "note": "未扣交易成本；為歷史研究結果，不代表未來績效。",
    }


def rank_latest_candidates(
    frames: dict[str, pd.DataFrame],
    horizon: int = 20,
    min_train_samples: int = 500,
    ridge_alpha: float = 10.0,
) -> list[dict[str, Any]]:
    """Return experimental ML rankings for latest bars; does not alter production scan."""
    if horizon not in (5, 20):
        raise ValueError("horizon must be 5 or 20")
    samples, _ = _prepare_samples(frames, horizon)
    latest: list[dict[str, Any]] = []
    for ticker, frame in frames.items():
        if frame is None or frame.empty:
            continue
        ordered = frame.sort_index()
        features = _feature_at(ordered, len(ordered) - 1)
        if features is not None:
            latest.append({
                "ticker": ticker,
                "date": str(pd.Timestamp(ordered.index[-1]).date()),
                "features": features,
                "close": float(ordered["Close"].iloc[-1]),
            })

    # A sample is mature only after its forward label end date precedes the latest
    # prediction date shared by the supplied universe.
    if not latest:
        return []
    prediction_date = min(pd.Timestamp(item["date"]) for item in latest)
    train = [s for s in samples if s["label_end_date"] < prediction_date]
    if len(train) < min_train_samples:
        return []
    train_x = np.vstack([s["features"] for s in train])
    train_y = np.asarray([s["forward_return"] for s in train], dtype=float)
    test_x = np.vstack([item["features"] for item in latest])
    predictions = _fit_ridge_predict(train_x, train_y, test_x, ridge_alpha)
    ranked = []
    for item, prediction in zip(latest, predictions):
        ranked.append({
            "ticker": item["ticker"],
            "date": item["date"],
            "close": round(item["close"], 4),
            "predicted_return_pct": round(float(prediction) * 100.0, 3),
        })
    return sorted(ranked, key=lambda item: item["predicted_return_pct"], reverse=True)
