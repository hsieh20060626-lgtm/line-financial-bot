"""Regression tests for market data, ETF fallback, chips parsing, and Yahoo backoff."""
import unittest
from unittest.mock import Mock, patch

import pandas as pd

import chips_analysis
import market_data
import shared_cache
from fundamental import _is_known_tw_etf
from market_analysis import format_market_analysis


class MarketDataAndETFTests(unittest.TestCase):
    def setUp(self):
        with shared_cache._LOCK:
            shared_cache._CACHE.clear()

    def test_taiwan_benchmarks_do_not_request_unsupported_yahoo_txf(self):
        requested_symbols = []

        class FakeTicker:
            def __init__(self, symbol):
                requested_symbols.append(symbol)

            def history(self, **kwargs):
                index = pd.date_range("2026-11-10", periods=2, freq="D")
                return pd.DataFrame(
                    {
                        "Open": [100.0, 101.0],
                        "High": [101.0, 102.0],
                        "Low": [99.0, 100.0],
                        "Close": [100.0, 101.0],
                        "Volume": [1000, 1200],
                    },
                    index=index,
                )

        with (
            patch("market_data.yf.Ticker", side_effect=FakeTicker),
            patch("market_data._fetch_finmind_taifex", return_value=None),
        ):
            result = market_data.fetch_benchmarks("TW")

        self.assertIn("TAIEX", result)
        self.assertNotIn("TX=F", requested_symbols)

    def test_yahoo_failure_ttl_backs_off_longer_for_auth_and_rate_limit_errors(self):
        self.assertEqual(
            shared_cache.yahoo_failure_ttl(RuntimeError("HTTP Error 401: Invalid Crumb")),
            900,
        )
        self.assertEqual(
            shared_cache.yahoo_failure_ttl(RuntimeError("429 Too Many Requests")),
            900,
        )
        self.assertEqual(
            shared_cache.yahoo_failure_ttl(RuntimeError("Read timed out"), transient_ttl=60),
            60,
        )

    def test_taiwan_etf_fallback_covers_common_00_codes_without_misclassifying_stocks(self):
        for code in ("0050.TW", "0056.TW", "00878.TW", "006208.TW", "00679B.TWO", "00981A.TW"):
            with self.subTest(code=code):
                self.assertTrue(_is_known_tw_etf(code, "TW"))

        for code, market in (("2330.TW", "TW"), ("2881A.TW", "TW"), ("NVDA", "US"), ("0050", "US")):
            with self.subTest(code=code, market=market):
                self.assertFalse(_is_known_tw_etf(code, market))

    def test_fetch_stock_chips_accepts_suffixed_and_lettered_tw_codes(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "data": [
                {"date": "2026-12-23", "name": "Foreign_Investor", "buy": 2000, "sell": 500},
                {"date": "2026-12-23", "name": "Investment_Trust", "buy": 300, "sell": 100},
            ]
        }

        with patch("chips_analysis.requests.get", return_value=response) as mock_get:
            result_tw = chips_analysis.fetch_stock_chips("2330.TW", token="fake")
            result_etf = chips_analysis.fetch_stock_chips("00981A", token="fake")

        self.assertTrue(result_tw["available"])
        self.assertEqual(result_tw["foreign_net"], 1500.0)
        self.assertTrue(result_etf["available"])
        sent_ids = [call.kwargs["params"]["data_id"] for call in mock_get.call_args_list]
        self.assertEqual(sent_ids, ["2330", "00981A"])

    def test_format_market_analysis_omits_us_proxy_disclaimer_for_tw_stocks(self):
        sample = {
            "symbol": "2330",
            "market": "TW",
            "as_of": "2026-12-23",
            "source": "Yahoo Finance",
            "generated_at": "2026-12-24T00:00:00+00:00",
            "stale": False,
            "technical": {"daily": {"trend": "bullish"}, "weekly": {"trend": "bullish"}},
            "fundamental": {"available": False, "is_etf": False, "missing_fields": []},
            "chips": {"available": False, "reason": "無資料"},
            "news": [],
            "ai": {"text": "測試解讀"},
            "score": {
                "score": 70.0,
                "signal": "偏多",
                "data_completeness": 80.0,
                "applicable_weight": 100.0,
                "not_applicable_dimensions": [],
                "dimensions": {
                    "technical": (75.0, ["偏多"]),
                    "fundamental": (None, ["缺失"]),
                    "chips": (None, ["缺失"]),
                    "market": (60.0, ["平盤"]),
                    "news": (None, ["無新聞"]),
                },
            },
        }
        tw_out = format_market_analysis(sample, position="unheld")
        self.assertNotIn("美股籌碼面使用量價代理指標", tw_out["text"])

        us_sample = {**sample, "symbol": "AAPL", "market": "US"}
        us_out = format_market_analysis(us_sample, position="unheld")
        self.assertIn("美股籌碼面使用量價代理指標", us_out["text"])


if __name__ == "__main__":
    unittest.main()
