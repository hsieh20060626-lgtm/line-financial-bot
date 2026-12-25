"""Technical indicators for swing-trading analysis.

Input: a pandas DataFrame containing OHLCV columns (case-insensitive).
The module computes daily and resampled weekly indicators. It does not make
investment recommendations or fetch market data.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import numpy as np
import pandas as pd
import ta


PERIODS = (5, 10, 20, 60)


def _normalise_ohlcv(data: pd.DataFrame) -> pd.DataFrame:
    if data is None or not isinstance(data, pd.DataFrame) or data.empty:
        raise ValueError("行情資料為空，無法計算技術指標。")

    frame = data.copy()
    # yfinance may return MultiIndex columns, e.g. ('Close', '2330.TW').
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = [
            next((str(part) for part in col if str(part).lower() in
                  {"open", "high", "low", "close", "adj close", "volume"}),
                 str(col[0]))
            for col in frame.columns
        ]

    aliases = {str(col).strip().lower(): col for col in frame.columns}
    rename = {}
    for wanted in ("Open", "High", "Low", "Close", "Volume"):
        source = aliases.get(wanted.lower())
        if source is None:
            raise ValueError(f"行情資料缺少必要欄位：{wanted}")
        rename[source] = wanted
    frame = frame.rename(columns=rename)
    frame = frame[["Open", "High", "Low", "Close", "Volume"]]
    for col in frame.columns:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["Close"]).sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]
    if frame.empty:
        raise ValueError("沒有可用的收盤價資料。")
    return frame


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    result = 100 - (100 / (1 + rs))
    result = result.mask((avg_loss == 0) & (avg_gain > 0), 100)
    result = result.mask((avg_gain == 0) & (avg_loss > 0), 0)
    result = result.mask((avg_gain == 0) & (avg_loss == 0), 50)
    return result


def calculate_indicators(data: pd.DataFrame, timeframe: str = "daily") -> Dict[str, Any]:
    """Calculate MA, RSI, MACD, ATR, Bollinger, KD and volume/trend context for an OHLCV frame."""
    frame = _normalise_ohlcv(data)
    close = frame["Close"]
    high = frame["High"]
    low = frame["Low"]
    volume = frame["Volume"]

    for period in PERIODS:
        frame[f"MA{period}"] = close.rolling(period, min_periods=period).mean()

    frame["RSI14"] = _rsi(close, 14)
    ema12 = close.ewm(span=12, adjust=False, min_periods=12).mean()
    ema26 = close.ewm(span=26, adjust=False, min_periods=26).mean()
    frame["MACD"] = ema12 - ema26
    frame["MACD_signal"] = frame["MACD"].ewm(
        span=9, adjust=False, min_periods=9
    ).mean()
    frame["MACD_hist"] = frame["MACD"] - frame["MACD_signal"]
    frame["Volume_MA20"] = volume.rolling(20, min_periods=20).mean()
    frame["Volume_ratio"] = frame["Volume"] / frame["Volume_MA20"].replace(0, np.nan)
    frame["High20"] = high.rolling(20, min_periods=5).max()
    frame["Low20"] = low.rolling(20, min_periods=5).min()

    # Optional volatility/oscillator indicators via ta; guard short frames gracefully.
    atr14_val = np.nan
    bb_high_val, bb_mid_val, bb_low_val = np.nan, np.nan, np.nan
    kd_k_val, kd_d_val = np.nan, np.nan
    if len(frame) >= 15 and high.notna().all() and low.notna().all():
        try:
            atr_series = ta.volatility.AverageTrueRange(
                high=high, low=low, close=close, window=14
            ).average_true_range()
            atr14_val = atr_series.iloc[-1]
        except Exception:
            atr14_val = np.nan
        try:
            stoch = ta.momentum.StochasticOscillator(
                high=high, low=low, close=close, window=14, smooth_window=3
            )
            kd_k_val = stoch.stoch().iloc[-1]
            kd_d_val = stoch.stoch_signal().iloc[-1]
        except Exception:
            kd_k_val, kd_d_val = np.nan, np.nan
    if len(frame) >= 20:
        try:
            bb = ta.volatility.BollingerBands(close=close, window=20, window_dev=2)
            bb_high_val = bb.bollinger_hband().iloc[-1]
            bb_mid_val = bb.bollinger_mavg().iloc[-1]
            bb_low_val = bb.bollinger_lband().iloc[-1]
        except Exception:
            bb_high_val, bb_mid_val, bb_low_val = np.nan, np.nan, np.nan

    last = frame.iloc[-1]
    previous = frame.iloc[-2] if len(frame) > 1 else None
    ma20 = last.get("MA20", np.nan)
    ma60 = last.get("MA60", np.nan)
    close_value = last["Close"]

    ma_values = [last.get(f"MA{p}", np.nan) for p in PERIODS]
    valid_ma = all(pd.notna(value) for value in ma_values)
    bullish_stack = valid_ma and ma_values[0] > ma_values[1] > ma_values[2] > ma_values[3]
    bearish_stack = valid_ma and ma_values[0] < ma_values[1] < ma_values[2] < ma_values[3]

    if pd.notna(ma20) and pd.notna(ma60):
        if close_value > ma20 > ma60:
            trend = "bullish"
        elif close_value < ma20 < ma60:
            trend = "bearish"
        else:
            trend = "mixed"
    elif pd.notna(ma20):
        trend = "above_ma20" if close_value > ma20 else "below_ma20"
    else:
        trend = "insufficient_data"

    def number(value: Any) -> Optional[float]:
        return None if pd.isna(value) else round(float(value), 4)

    def direction(current: Any, prior: Any) -> Optional[str]:
        if pd.isna(current) or pd.isna(prior):
            return None
        if current > prior:
            return "rising"
        if current < prior:
            return "falling"
        return "flat"

    return {
        "timeframe": timeframe,
        "as_of": str(frame.index[-1].date()) if hasattr(frame.index[-1], "date") else str(frame.index[-1]),
        "bars": int(len(frame)),
        "data_sufficient": bool(len(frame) >= 60),
        "close": number(close_value),
        "moving_averages": {f"MA{p}": number(last.get(f"MA{p}")) for p in PERIODS},
        "price_vs_ma20": (
            "above" if pd.notna(ma20) and close_value > ma20 else
            "below" if pd.notna(ma20) else None
        ),
        "price_vs_ma60": (
            "above" if pd.notna(ma60) and close_value > ma60 else
            "below" if pd.notna(ma60) else None
        ),
        "ma_alignment": (
            "bullish" if bullish_stack else "bearish" if bearish_stack else "mixed_or_insufficient"
        ),
        "rsi14": number(last.get("RSI14")),
        "macd": number(last.get("MACD")),
        "macd_signal": number(last.get("MACD_signal")),
        "macd_histogram": number(last.get("MACD_hist")),
        "macd_histogram_direction": direction(
            last.get("MACD_hist"), previous.get("MACD_hist") if previous is not None else np.nan
        ),
        "volume": number(last.get("Volume")),
        "volume_ma20": number(last.get("Volume_MA20")),
        "volume_ratio": number(last.get("Volume_ratio")),
        "atr14": number(atr14_val),
        "bollinger": {
            "high": number(bb_high_val),
            "mid": number(bb_mid_val),
            "low": number(bb_low_val),
        },
        "kd": {
            "k": number(kd_k_val),
            "d": number(kd_d_val),
        },
        "high20": number(last.get("High20")),
        "low20": number(last.get("Low20")),
        "trend": trend,
    }


def calculate_daily_indicators(data: pd.DataFrame) -> Dict[str, Any]:
    return calculate_indicators(data, timeframe="daily")


def resample_weekly(data: pd.DataFrame) -> pd.DataFrame:
    """Aggregate daily bars into Friday-ending weekly OHLCV bars."""
    frame = _normalise_ohlcv(data)
    weekly = frame.resample("W-FRI", label="right", closed="right").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }).dropna(subset=["Close"])

    # Exclude the current partial week until Friday close. This is conservative
    # around holiday-shortened weeks because no exchange calendar is available.
    last_daily_date = pd.Timestamp(frame.index[-1]).date()
    if last_daily_date.weekday() != 4 and not weekly.empty:
        current_week_end = pd.Timestamp(frame.index[-1]).to_period("W-FRI").end_time.date()
        if weekly.index[-1].date() == current_week_end:
            weekly = weekly.iloc[:-1]
    return weekly


def calculate_weekly_indicators(data: pd.DataFrame) -> Dict[str, Any]:
    weekly = resample_weekly(data)
    return calculate_indicators(weekly, timeframe="weekly")


def compare_timeframes(daily: Dict[str, Any], weekly: Dict[str, Any]) -> Dict[str, Any]:
    daily_trend = daily.get("trend")
    weekly_trend = weekly.get("trend")
    aligned = daily_trend in {"bullish", "bearish"} and daily_trend == weekly_trend
    conflicting = (
        daily_trend in {"bullish", "bearish"}
        and weekly_trend in {"bullish", "bearish"}
        and daily_trend != weekly_trend
    )
    if aligned:
        interpretation = "daily_weekly_aligned"
    elif conflicting:
        interpretation = "daily_weekly_conflict"
    else:
        interpretation = "insufficient_or_mixed"
    return {
        "daily_trend": daily_trend,
        "weekly_trend": weekly_trend,
        "aligned": bool(aligned),
        "conflicting": bool(conflicting),
        "interpretation": interpretation,
    }


def analyze_technical_indicators(data: pd.DataFrame) -> Dict[str, Any]:
    """Return daily + weekly indicators and their trend agreement."""
    daily = calculate_daily_indicators(data)
    weekly = calculate_weekly_indicators(data)
    return {
        "daily": daily,
        "weekly": weekly,
        "timeframe_comparison": compare_timeframes(daily, weekly),
        "source_note": "Indicators are calculated from the supplied OHLCV data; verify its source and update time.",
        "caveat": "The latest weekly candle may be incomplete until the trading week closes.",
    }


def compute_swing_plan(daily: Dict[str, Any], position: str) -> Optional[Dict[str, Any]]:
    """Compute backtest-aligned ATR swing reference levels (entry, stop-loss, trailing stop).

    Parameters align with the 10-year Taiwan backtest:
    - Initial EOD stop-loss: close - 2.8 * ATR(14)
    - First swing target reference: close + 3.5 * ATR(14) (no hard cap; prefer trailing stop)
    - Trailing stop defense: max(close, high20) - 3.2 * ATR(14) or MA60 lifeline
    """
    if position not in ("held", "unheld") or not isinstance(daily, dict):
        return None
    close = daily.get("close")
    atr14 = daily.get("atr14")
    if close is None or atr14 is None or close <= 0 or atr14 <= 0:
        return None

    mas = daily.get("moving_averages") or {}
    ma5 = mas.get("MA5")
    ma10 = mas.get("MA10")
    ma20 = mas.get("MA20")
    ma60 = mas.get("MA60")
    high20 = daily.get("high20") or close

    close_f = float(close)
    atr_f = float(atr14)

    if position == "unheld":
        anchor = float(ma10) if ma10 is not None else close_f - 0.5 * atr_f
        if anchor >= close_f:
            anchor = close_f - 0.5 * atr_f
        entry_low = max(close_f - 1.5 * atr_f, anchor)
        if ma5 is not None and entry_low > float(ma5):
            entry_low = max(close_f - 1.5 * atr_f, min(float(ma5), close_f - 0.5 * atr_f))
        entry_low = round(max(0.01, entry_low), 2)
        entry_high = round(close_f, 2)
        stop_loss = round(max(0.01, close_f - 2.8 * atr_f), 2)
        target_1 = round(close_f + 3.5 * atr_f, 2)
        return {
            "position": "unheld",
            "close": round(close_f, 2),
            "atr14": round(atr_f, 2),
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": stop_loss,
            "target_1": target_1,
            "ma60": round(float(ma60), 2) if ma60 is not None else None,
            "below_ma60": bool(ma60 is not None and close_f < float(ma60)),
        }

    anchor_high = max(close_f, float(high20))
    trailing_stop = round(max(0.01, anchor_high - 3.2 * atr_f), 2)
    hard_stop = round(max(0.01, close_f - 2.8 * atr_f), 2)
    ma60_val = round(float(ma60), 2) if ma60 is not None else None
    ma20_val = round(float(ma20), 2) if ma20 is not None else None
    breached_trailing = close_f < trailing_stop
    breached_ma60 = bool(ma60_val is not None and close_f < ma60_val)
    if breached_trailing or breached_ma60:
        defense_status = "⚠️ 收盤已跌破防守線，建議減碼或執行停損"
    else:
        defense_status = "✅ 仍在波段防守線上方，可依移動停利續抱"
    return {
        "position": "held",
        "close": round(close_f, 2),
        "atr14": round(atr_f, 2),
        "anchor_high": round(anchor_high, 2),
        "trailing_stop": trailing_stop,
        "hard_stop": hard_stop,
        "ma20": ma20_val,
        "ma60": ma60_val,
        "breached_trailing": breached_trailing,
        "breached_ma60": breached_ma60,
        "defense_status": defense_status,
    }

