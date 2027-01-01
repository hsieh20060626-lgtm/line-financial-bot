import numpy as np
import pandas as pd

from swing_data_sources import CHIP_FEATURE_NAMES, build_chip_features


def _price_frame(days):
    return pd.DataFrame({
        "Open": np.arange(days, dtype=float) + 100,
        "High": np.arange(days, dtype=float) + 102,
        "Low": np.arange(days, dtype=float) + 99,
        "Close": np.arange(days, dtype=float) + 101,
        "Volume": np.full(days, 100_000.0),
    }, index=pd.date_range("2024-01-02", periods=days, freq="B"))


def test_chip_features_are_lagged_one_trading_session():
    prices = _price_frame(12)
    dates = prices.index.strftime("%Y-%m-%d")
    inst = pd.DataFrame([
        {"date": d, "name": "Foreign_Investor", "buy": 20_000, "sell": 0}
        for d in dates
    ])
    margin = pd.DataFrame([
        {"date": d, "MarginPurchaseTodayBalance": 1000 + i * 100}
        for i, d in enumerate(dates)
    ])
    short = pd.DataFrame([
        {"date": d, "MarginShortSalesCurrentDayBalance": 500 + i * 10,
         "SBLShortSalesCurrentDayBalance": 800 + i * 20}
        for i, d in enumerate(dates)
    ])
    result = build_chip_features(prices, {
        "institutional": inst, "margin": margin, "short_balance": short,
    })
    assert tuple(result.columns) == CHIP_FEATURE_NAMES
    # Availability observed on day 0 first becomes usable on day 1.
    assert result.iloc[0]["institutional_available"] == 0
    assert result.iloc[1]["institutional_available"] == 1
    # A positive foreign net-buy signal from day 0 is never visible on day 0.
    assert np.isnan(result.iloc[0]["foreign_net_buy_5d_to_volume"])
    assert result.iloc[10]["foreign_net_buy_5d_to_volume"] > 0
    assert result.iloc[6]["margin_balance_change_5d_pct"] > 0


def test_missing_chip_sources_are_not_fabricated_as_available():
    prices = _price_frame(8)
    result = build_chip_features(prices, {})
    assert (result["institutional_available"].fillna(0) == 0).all()
    assert (result["margin_available"].fillna(0) == 0).all()
    assert (result["short_balance_available"].fillna(0) == 0).all()
    assert result[list(CHIP_FEATURE_NAMES[:6])].isna().all().all()
