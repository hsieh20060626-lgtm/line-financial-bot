"""Tests for the isolated swing ML research module."""
import unittest

import numpy as np
import pandas as pd

import swing_ml


def _synthetic_universe(count=8, periods=390):
    rng = np.random.default_rng(20261229)
    dates = pd.bdate_range("2024-01-02", periods=periods)
    frames = {}
    for number in range(count):
        daily_returns = rng.normal(0.0005 + number * 0.00008, 0.012, periods)
        close = (70.0 + number * 9.0) * np.cumprod(1.0 + daily_returns)
        open_ = close * (1.0 + rng.normal(0.0, 0.003, periods))
        high = np.maximum(open_, close) * 1.012
        low = np.minimum(open_, close) * 0.988
        volume = rng.lognormal(13.0 + number * 0.02, 0.25, periods)
        frames[f"{2000 + number}.TW"] = pd.DataFrame(
            {"Open": open_, "High": high, "Low": low, "Close": close, "Volume": volume},
            index=dates,
        )
    return frames


class SwingMLTests(unittest.TestCase):
    def test_features_use_only_current_and_prior_bars(self):
        frame = _synthetic_universe(count=1, periods=260)["2000.TW"]
        before = swing_ml._feature_at(frame, 180)
        changed = frame.copy()
        changed.iloc[181:, changed.columns.get_loc("Close")] *= 4.0
        changed.iloc[181:, changed.columns.get_loc("High")] *= 4.0
        after = swing_ml._feature_at(changed, 180)
        np.testing.assert_allclose(before, after, rtol=0, atol=0)

    def test_walk_forward_returns_metrics_without_lookahead(self):
        result = swing_ml.walk_forward_backtest(
            _synthetic_universe(),
            horizon=20,
            top_n=5,
            min_train_samples=100,
            evaluation_start="2025-01-01",
            max_eval_days=25,
        )
        self.assertEqual(result["status"], "ok")
        self.assertGreater(result["evaluated_days"], 0)
        self.assertEqual(result["horizon"], 20)
        self.assertEqual(len(result["feature_names"]), 12)
        self.assertGreater(result["training_samples"], 100)
        self.assertTrue(np.isfinite(result["model_topn_mean_return_pct"]))
        self.assertTrue(np.isfinite(result["baseline_topn_mean_return_pct"]))

    def test_latest_rank_returns_sorted_scores_when_training_data_is_sufficient(self):
        result = swing_ml.rank_latest_candidates(
            _synthetic_universe(),
            horizon=5,
            min_train_samples=100,
        )
        self.assertEqual(len(result), 8)
        scores = [item["predicted_return_pct"] for item in result]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_insufficient_history_fails_closed(self):
        short = _synthetic_universe(count=5, periods=100)
        result = swing_ml.walk_forward_backtest(short, horizon=20, min_train_samples=10)
        self.assertEqual(result["status"], "insufficient_data")
        self.assertEqual(result["evaluated_days"], 0)
        self.assertEqual(swing_ml.rank_latest_candidates(short, horizon=20, min_train_samples=10), [])

    def test_rejects_unsupported_horizon(self):
        with self.assertRaises(ValueError):
            swing_ml.walk_forward_backtest(_synthetic_universe(), horizon=10)


if __name__ == "__main__":
    unittest.main()
