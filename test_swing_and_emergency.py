"""Unit tests for admin-only ATR trade plan, TW Stock+ETF swing scanner, and 2-tier emergency alerts."""
import os
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "test-channel-secret")
os.environ.setdefault("ADMIN_USER_ID", "U123456789012345678901234")
os.environ.setdefault("CRON_SECRET", "test-cron-secret")

from linebot.v3.messaging import FlexContainer  # noqa: E402

import app as bot  # noqa: E402
import emergency_alert  # noqa: E402
import indicators  # noqa: E402
import shared_cache  # noqa: E402
import swing_scanner  # noqa: E402
from market_analysis import format_market_analysis  # noqa: E402


def _make_ohlcv(start_price=100.0, end_price=140.0, periods=150):
    dates = pd.bdate_range("2026-01-01", periods=periods)
    close = pd.Series(np.linspace(start_price, end_price, periods), index=dates)
    return pd.DataFrame(
        {
            "Open": close - 0.5,
            "High": close + 1.5,
            "Low": close - 1.5,
            "Close": close,
            "Volume": np.full(periods, 500_000.0),
        },
        index=dates,
    )


def _assert_valid_flex_bubble(testcase, bubble):
    testcase.assertIsInstance(bubble, dict)
    testcase.assertEqual(bubble.get("type"), "bubble")
    parsed = FlexContainer.from_dict(bubble)
    testcase.assertIsNotNone(parsed)


class SwingAndEmergencyTests(unittest.TestCase):
    def setUp(self):
        with shared_cache._LOCK:
            shared_cache._CACHE.clear()
        with emergency_alert._ALERT_LOCK:
            emergency_alert._SENT_ALERTS.clear()

    def test_indicators_include_atr_bollinger_kd_and_swing_plan(self):
        daily = indicators.calculate_daily_indicators(_make_ohlcv(100, 140, 150))
        self.assertIsNotNone(daily["atr14"])
        self.assertGreater(daily["atr14"], 0)
        self.assertIsNotNone(daily["bollinger"]["mid"])
        self.assertIsNotNone(daily["kd"]["k"])

        plan_unheld = indicators.compute_swing_plan(daily, "unheld")
        self.assertIsNotNone(plan_unheld)
        self.assertLess(plan_unheld["stop_loss"], plan_unheld["entry_low"])
        self.assertGreater(plan_unheld["target_1"], plan_unheld["entry_high"])

        plan_held = indicators.compute_swing_plan(daily, "held")
        self.assertIsNotNone(plan_held)
        self.assertFalse(plan_held["breached_trailing"])
        self.assertIn("續抱", plan_held["defense_status"])

        # Sharp drop below trailing stop & MA60 triggers breached status
        down_df = _make_ohlcv(150, 100, 150)
        down_daily = indicators.calculate_daily_indicators(down_df)
        plan_breached = indicators.compute_swing_plan(down_daily, "held")
        self.assertIsNotNone(plan_breached)
        self.assertTrue(plan_breached["breached_ma60"])
        self.assertIn("跌破", plan_breached["defense_status"])

    def test_market_analysis_trade_plan_is_admin_preview_gated_and_valid_flex(self):
        daily = indicators.calculate_daily_indicators(_make_ohlcv(100, 140, 150))
        sample = {
            "symbol": "2330",
            "market": "TW",
            "as_of": "2026-12-23",
            "source": "Yahoo Finance",
            "generated_at": "2026-12-24T00:00:00+00:00",
            "stale": False,
            "technical": {"daily": daily, "weekly": {"trend": "bullish"}},
            "fundamental": {"available": False, "is_etf": False, "missing_fields": []},
            "chips": {"available": False, "reason": "無資料"},
            "news": [],
            "ai": {"text": "測試解讀"},
            "score": {
                "score": 72.0,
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
        regular_out = format_market_analysis(sample, position="unheld", show_trade_plan=False)
        admin_unheld = format_market_analysis(sample, position="unheld", show_trade_plan=True)
        admin_held = format_market_analysis(sample, position="held", show_trade_plan=True)

        self.assertNotIn("波段價位與風控參考", regular_out["text"])
        self.assertIn("波段價位與風控參考", admin_unheld["text"])
        self.assertIn("收盤初始止損", admin_unheld["text"])
        self.assertIn("移動防守線", admin_held["text"])

        _assert_valid_flex_bubble(self, regular_out["bubble"])
        _assert_valid_flex_bubble(self, admin_unheld["bubble"])
        _assert_valid_flex_bubble(self, admin_held["bubble"])

    def test_swing_scanner_separates_stocks_and_etfs_and_formats_valid_flex(self):
        frames = {
            "0050.TW": _make_ohlcv(80, 110, 150),
            "0052.TW": _make_ohlcv(100, 145, 150),
            "2330.TW": _make_ohlcv(1000, 1400, 150),
            "2308.TW": _make_ohlcv(300, 480, 150),
            "1301.TW": _make_ohlcv(100, 60, 150),  # Downtrend laggard must not be eligible
        }
        batch = pd.concat(frames, axis=1)
        with (
            patch("swing_scanner._download_universe", return_value=batch),
            patch("swing_scanner._fetch_twse_daily_quotes", return_value={}),
            patch("swing_scanner.fetch_us_regime_snapshot", return_value={}),
        ):
            scan = swing_scanner.run_swing_scan(force_refresh=True)

        self.assertTrue(scan["market_bull"])
        stock_codes = [item["code"] for item in scan["top_stocks"]]
        etf_codes = [item["code"] for item in scan["top_etfs"]]
        self.assertIn("2308", stock_codes)
        self.assertIn("2330", stock_codes)
        self.assertNotIn("1301", stock_codes)
        self.assertIn("0052", etf_codes)
        self.assertNotIn("0052", stock_codes)

        # Target must be above entry_high and stop_loss below entry_low for every candidate
        for item in scan["top_stocks"] + scan["top_etfs"]:
            self.assertGreater(item["target_1"], item["entry_high"])
            self.assertLess(item["stop_loss"], item["entry_low"])

        card = swing_scanner.format_swing_report(scan)
        _assert_valid_flex_bubble(self, card["bubble"])
        self.assertIn("強勢個股 Top-5", card["text"])
        self.assertIn("強勢 ETF Top-3", card["text"])
        self.assertIn("目標", card["text"])
        self.assertNotIn("移停", card["text"])

    def test_twse_repair_fills_missing_etf_bar_and_stale_guard_filters_unrepaired(self):
        full_stock = _make_ohlcv(100, 140, 150)
        # Drop the last trading bar on 0050.TW (simulating Yahoo missing ETF latest day)
        missing_day = full_stock.index[-1]
        lagging_etf = _make_ohlcv(80, 100, 150).iloc[:-1]
        lagging_other = _make_ohlcv(90, 120, 150).iloc[:-1]

        twse_day = {
            "0050": {"Open": 100.5, "High": 102.0, "Low": 99.5, "Close": 101.5, "Volume": 1_000_000.0},
        }
        with patch("swing_scanner._fetch_twse_daily_quotes", return_value=twse_day):
            repaired = swing_scanner._repair_with_twse(
                {"2330.TW": full_stock, "0050.TW": lagging_etf, "0052.TW": lagging_other},
                now=missing_day.to_pydatetime().replace(hour=12, tzinfo=swing_scanner.TW_TZ),
            )
        # 0050 was repaired with TWSE's bar; 0052 remained one day behind
        self.assertEqual(repaired["0050.TW"].index[-1].date(), missing_day.date())
        self.assertAlmostEqual(float(repaired["0050.TW"]["Close"].iloc[-1]), 101.5)
        self.assertLess(repaired["0052.TW"].index[-1].date(), missing_day.date())

        # Known TWSE holiday (2026-12-25) after 14:30 must NOT be added to repair dates
        holiday_now = swing_scanner.datetime(2026, 12, 25, 16, 0, tzinfo=swing_scanner.TW_TZ)
        dates_on_holiday = swing_scanner._repair_dates({"0050.TW": full_stock}, now=holiday_now)
        self.assertNotIn(pd.Timestamp("2026-12-25"), dates_on_holiday)

    def test_gemini_shock_classifier_formats_list_affected_sectors_cleanly(self):
        fake_resp = unittest.mock.MagicMock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"is_major_shock": true, "summary": "測試重大事件", "affected_sectors": ["半導體", "AI伺服器", "晶片供應鏈"]}'
                            }
                        ]
                    }
                }
            ]
        }
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "unit-test-key"}),
            patch("emergency_alert.requests.post", return_value=fake_resp),
        ):
            verdict = emergency_alert._classify_shock_news_with_gemini([{"title": "測試標題"}])
        self.assertTrue(verdict["is_major_shock"])
        self.assertEqual(verdict["affected_sectors"], "半導體、AI伺服器、晶片供應鏈")

    def test_emergency_alert_triggers_on_sox_or_nvda_crash_and_dedupes_same_day(self):
        fake_quotes = {
            "SOX": {"symbol": "^SOX", "close": 4500.0, "change_pct": -5.2, "as_of": "2026-12-23"},
            "NVDA": {"symbol": "NVDA", "close": 120.0, "change_pct": -7.4, "as_of": "2026-12-23"},
            "TSM": {"symbol": "TSM", "close": 180.0, "change_pct": -6.5, "as_of": "2026-12-23"},
            "VIX": {"symbol": "^VIX", "close": 28.5, "change_pct": 24.0, "as_of": "2026-12-23"},
        }
        with (
            patch("emergency_alert._fetch_premarket_quotes", return_value=fake_quotes),
            patch("emergency_alert._fetch_search_items", return_value=[]),
        ):
            first = emergency_alert.check_emergency(mode="premarket", respect_cooldown=True)
            second = emergency_alert.check_emergency(mode="premarket", respect_cooldown=True)

        self.assertTrue(first["triggered"])
        self.assertEqual(first["level"], "yellow")
        self.assertTrue(first["should_send"])
        self.assertIn("開盤恐慌市價殺出", first["card"]["text"])
        _assert_valid_flex_bubble(self, first["card"]["bubble"])
        # Same-day cooldown suppresses duplicate notification
        self.assertTrue(second["triggered"])
        self.assertFalse(second["should_send"])

    def test_emergency_alert_close_stop_triggers_red_and_skips_stale_bars(self):
        today = emergency_alert._today_tw()
        fake_scan = {
            "as_of": today,
            "market_bull": False,
            "benchmark": {
                "close": 180.0,
                "ma60": 190.0,
                "day_ret_pct": -3.6,
                "days_below_ma60": 2,
                "stale": False,
            },
            "top_stocks": [
                {
                    "ticker": "2330.TW",
                    "code": "2330",
                    "name": "台積電",
                    "is_etf": False,
                    "close": 950.0,
                    "ma20": 1020.0,
                    "day_ret_pct": -6.8,
                    "hard_breach_line": 980.0,
                    "stale": False,
                }
            ],
            "top_etfs": [],
            "all_analyzed": {},
        }
        with patch("emergency_alert.run_swing_scan", return_value=fake_scan):
            res = emergency_alert.check_emergency(mode="close_stop", respect_cooldown=False)

        self.assertTrue(res["triggered"])
        self.assertEqual(res["level"], "red")
        self.assertTrue(res["should_send"])
        self.assertIn("0050", res["card"]["text"])
        self.assertIn("2330", res["card"]["text"])
        _assert_valid_flex_bubble(self, res["card"]["bubble"])

        # Stale benchmark date must not re-fire scheduled close_stop alerts
        stale_scan = dict(fake_scan, as_of="2020-01-02")
        with patch("emergency_alert.run_swing_scan", return_value=stale_scan):
            stale_res = emergency_alert.check_emergency(mode="close_stop", force_report=False, respect_cooldown=False)
        self.assertFalse(stale_res["triggered"])
        self.assertFalse(stale_res["should_send"])

    def test_emergency_alert_stays_silent_when_all_clear_and_valid_flex(self):
        calm_quotes = {
            "SOX": {"symbol": "^SOX", "close": 5000.0, "change_pct": 0.4, "as_of": "2026-12-23"},
            "NVDA": {"symbol": "NVDA", "close": 140.0, "change_pct": -0.8, "as_of": "2026-12-23"},
        }
        with (
            patch("emergency_alert._fetch_premarket_quotes", return_value=calm_quotes),
            patch("emergency_alert._fetch_search_items", return_value=[]),
        ):
            res = emergency_alert.check_emergency(mode="premarket", respect_cooldown=True)

        self.assertFalse(res["triggered"])
        self.assertEqual(res["level"], "ok")
        self.assertFalse(res["should_send"])
        _assert_valid_flex_bubble(self, res["card"]["bubble"])

    def test_swing_tracker_records_evaluates_and_formats_valid_scorecard(self):
        import swing_tracker

        with swing_tracker._MEMORY_LOCK:
            swing_tracker._MEMORY_RECORDS.clear()

        # Build 90 business days: flat 100 for 65 days, signal on day 64, then rallies +25% and drops to trigger trail
        dates = pd.bdate_range("2026-06-01", periods=90)
        closes = [100.0] * 65 + [102.0, 108.0, 115.0, 122.0, 125.0, 114.0] + [112.0] * 19
        df_win = pd.DataFrame(
            {
                "Open": closes,
                "High": [c + 1.0 for c in closes],
                "Low": [c - 1.0 for c in closes],
                "Close": closes,
                "Volume": [500_000.0] * len(dates),
            },
            index=dates,
        )
        df_bench = pd.DataFrame(
            {
                "Open": [100.0] * len(dates),
                "High": [101.0] * len(dates),
                "Low": [99.0] * len(dates),
                "Close": [100.0] * len(dates),
                "Volume": [1_000_000.0] * len(dates),
            },
            index=dates,
        )
        pick_date = dates[64].strftime("%Y-%m-%d")
        rec = swing_tracker.normalize_record({
            "pick_id": f"{swing_tracker.iso_week(pick_date)}|2330",
            "week": swing_tracker.iso_week(pick_date),
            "pick_date": pick_date,
            "code": "2330",
            "name": "台積電",
            "kind": "個股",
            "regime": "實戰",
            "rank": 1,
            "signal_close": 100.0,
            "stop": 92.0,
            "target": 112.0,
            "atr": 3.0,
            "status": "待進場",
        })
        settled = swing_tracker.evaluate_record(rec, {"2330.TW": df_win, "0050.TW": df_bench})
        # High close 125 -> trail = 125 - 3.2*3 = 115.4 -> next close 114 triggers 移動停利出場
        self.assertEqual(settled["status"], "移動停利出場")
        self.assertTrue(settled["hit_target"])
        self.assertAlmostEqual(settled["entry_price"], 102.0)
        self.assertAlmostEqual(settled["exit_price"], 114.0)
        self.assertGreater(settled["net_ret_pct"], 10.0)
        self.assertGreater(settled["excess_pct"], 10.0)

        # Scorecard Flex validity for both empty and populated states
        empty_card = swing_tracker.format_scorecard([], sheet_ok=True)
        _assert_valid_flex_bubble(self, empty_card["bubble"])
        pop_card = swing_tracker.format_scorecard([settled], sheet_ok=False)
        _assert_valid_flex_bubble(self, pop_card["bubble"])
        self.assertIn("勝率", pop_card["text"])
        self.assertIn("Apps Script", pop_card["text"])

    def test_admin_commands_and_routes_enforce_strict_admin_access(self):
        # Non-admin blocked from 波段選股, 選股績效, and 緊急檢查
        text_swing, _ = bot.handle_command("波段選股", user_id="U99999999999999999999999")
        text_perf, _ = bot.handle_command("選股績效", user_id="U99999999999999999999999")
        text_emerg, _ = bot.handle_command("緊急檢查", user_id="U99999999999999999999999")
        self.assertIn("管理員測試中", text_swing)
        self.assertIn("管理員測試中", text_perf)
        self.assertIn("管理員測試中", text_emerg)

        # Admin menu exposes all three buttons
        _, admin_quick = bot.handle_command("管理員", user_id=bot.ADMIN_USER_ID)
        labels = [item.action.label for item in admin_quick]
        self.assertIn("波段選股", labels)
        self.assertIn("選股績效", labels)
        self.assertIn("緊急檢查", labels)

        # HTTP cron routes reject unauthorized callers and stay silent on all-clear
        client = bot.app.test_client()
        with patch.object(bot, "CRON_SECRET", "unit-cron-secret"):
            self.assertEqual(client.get("/push_swing").status_code, 403)
            self.assertEqual(client.get("/sync_swing").status_code, 403)
            self.assertEqual(client.get("/check_emergency").status_code, 403)

            # /sync_swing skips on non-trading day without touching LINE push
            with (
                patch(
                    "twse_calendar.check_twse_trading_day",
                    return_value={"is_trading_day": False, "date": "2026-12-25", "reason": "台股休市（行憲紀念日）", "source": "builtin_2026_2027"},
                ),
                patch.object(bot, "_push_to_admin") as mock_push,
            ):
                resp_skip = client.get(
                    "/sync_swing?mode=open",
                    headers={"X-Cron-Secret": "unit-cron-secret"},
                )
                self.assertEqual(resp_skip.status_code, 200)
                body_skip = resp_skip.get_json()
                self.assertEqual(body_skip["status"], "skipped")
                self.assertFalse(body_skip["sent"])
                mock_push.assert_not_called()

            all_clear = {
                "triggered": False,
                "should_send": False,
                "level": "ok",
                "mode": "premarket",
                "triggers": [],
                "card": {"bubble": {"type": "bubble"}, "alt": "ok", "text": "ok"},
            }
            with (
                patch("emergency_alert.check_emergency", return_value=all_clear),
                patch.object(bot, "_push_to_admin") as mock_push,
            ):
                resp = client.get(
                    "/check_emergency?mode=premarket",
                    headers={"X-Cron-Secret": "unit-cron-secret"},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(resp.get_json()["sent"])
                mock_push.assert_not_called()


    def test_us_tw_three_tier_regime_and_swing_card_snapshot(self):
        us_bull = {
            "SP500": {"symbol": "^GSPC", "close": 6100.0, "change_pct": 0.8, "ma60": 5950.0, "above_ma60": True, "as_of": "2026-12-24"},
            "NASDAQ": {"symbol": "^IXIC", "close": 20100.0, "change_pct": 1.2, "ma60": 19500.0, "above_ma60": True, "as_of": "2026-12-24"},
            "SOX": {"symbol": "^SOX", "close": 5200.0, "change_pct": 2.6, "ma60": 5000.0, "above_ma60": True, "as_of": "2026-12-24"},
            "TSM": {"symbol": "TSM", "close": 205.0, "change_pct": 3.1, "ma60": 195.0, "above_ma60": True, "as_of": "2026-12-24"},
            "VIX": {"symbol": "^VIX", "close": 14.5, "change_pct": -5.0, "ma60": 16.0, "above_ma60": False, "as_of": "2026-12-24"},
        }
        us_bear_sox_down = {
            "SP500": {"symbol": "^GSPC", "close": 5600.0, "change_pct": -1.4, "ma60": 5900.0, "above_ma60": False, "as_of": "2026-12-24"},
            "SOX": {"symbol": "^SOX", "close": 4600.0, "change_pct": -2.8, "ma60": 4900.0, "above_ma60": False, "as_of": "2026-12-24"},
        }

        green = swing_scanner.classify_regime(True, us_bull)
        self.assertEqual(green["level"], "green")
        self.assertIn("雙多", green["label"])
        self.assertIn("勿市價追高", green["overnight_hint"])

        yellow_tw_weak = swing_scanner.classify_regime(False, us_bull)
        self.assertEqual(yellow_tw_weak["level"], "yellow")
        self.assertIn("台弱美強", yellow_tw_weak["label"])

        yellow_us_weak = swing_scanner.classify_regime(True, us_bear_sox_down)
        self.assertEqual(yellow_us_weak["level"], "yellow")
        self.assertIn("台強美弱", yellow_us_weak["label"])
        self.assertIn("恐慌殺出", yellow_us_weak["overnight_hint"])

        red = swing_scanner.classify_regime(False, us_bear_sox_down)
        self.assertEqual(red["level"], "red")
        self.assertIn("雙空", red["label"])

        fallback_bull = swing_scanner.classify_regime(True, {})
        self.assertEqual(fallback_bull["level"], "green")
        fallback_bear = swing_scanner.classify_regime(False, {})
        self.assertEqual(fallback_bear["level"], "red")

        fake_scan = {
            "as_of": "2026-12-24",
            "generated_at": "2026-12-25 08:00",
            "loaded_stocks": 53,
            "loaded_etfs": 13,
            "stale_codes": [],
            "market_bull": False,
            "us_market": us_bull,
            "regime": yellow_tw_weak,
            "benchmark": {"close": 100.0, "ma60": 105.0, "days_below_ma60": 3, "as_of": "2026-12-24", "stale": False},
            "top_stocks": [],
            "top_etfs": [],
            "weak_alerts": [],
            "all_analyzed": {},
        }
        card = swing_scanner.format_swing_report(fake_scan)
        _assert_valid_flex_bubble(self, card["bubble"])
        self.assertIn("台弱美強", card["text"])
        self.assertIn("美股收盤速報", card["text"])
        self.assertIn("2026-12-24", card["text"])
        self.assertIn("勿市價追高", card["text"])
        self.assertIn("台弱美強", card["alt"])

    def test_emergency_news_radar_interleaves_tw_and_us_english_sources(self):
        import news

        self.assertIn("hl=en-US&gl=US&ceid=US:en", news._feed_url("Nvidia ban", lang="en-US"))
        self.assertIn("hl=zh-TW&gl=TW&ceid=TW:zh-Hant", news._feed_url("台積電"))

        seen_langs = []

        def fake_fetch(query, source_label, limit=5, lang="zh-TW"):
            seen_langs.append(lang)
            if lang == "en-US":
                return [
                    {"title": "US chip ban fears hit Nvidia", "published": "2026-12-26 20:00", "source": source_label},
                ]
            return [
                {"title": "輝達面臨新規利空", "published": "2026-12-26 21:00", "source": source_label},
            ]

        captured_headlines = []

        def fake_classify(headlines):
            captured_headlines.extend(headlines)
            return {"is_major_shock": True, "summary": "美國半導體新規衝擊輝達", "affected_sectors": "半導體"}

        with (
            patch("emergency_alert._fetch_premarket_quotes", return_value={}),
            patch("emergency_alert._fetch_search_items", side_effect=fake_fetch),
            patch("emergency_alert._classify_shock_news_with_gemini", side_effect=fake_classify),
        ):
            res = emergency_alert.check_emergency(mode="premarket", respect_cooldown=False)

        self.assertIn("zh-TW", seen_langs)
        self.assertIn("en-US", seen_langs)
        # Deduplicated + interleaved: TW first, then US English
        self.assertEqual([h["title"] for h in captured_headlines], ["輝達面臨新規利空", "US chip ban fears hit Nvidia"])
        self.assertTrue(res["triggered"])
        self.assertEqual(res["level"], "yellow")
        self.assertIn("美國半導體新規衝擊輝達", res["card"]["text"])


if __name__ == "__main__":
    unittest.main()
