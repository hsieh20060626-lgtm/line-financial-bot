"""Unit tests for TWSE trading-day guard on /check_emergency."""
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "test-channel-secret")
os.environ.setdefault("ADMIN_USER_ID", "U123456789012345678901234")
os.environ.setdefault("CRON_SECRET", "test-cron-secret")

import app as bot  # noqa: E402
import shared_cache  # noqa: E402
import twse_calendar  # noqa: E402


class TwseTradingDayTests(unittest.TestCase):
    def setUp(self):
        with shared_cache._LOCK:
            shared_cache._CACHE.clear()

    def test_weekend_and_builtin_2026_2027_holidays_blocked_without_network(self):
        with patch("twse_calendar.requests.get") as mock_get:
            sat = twse_calendar.check_twse_trading_day("2026-12-26")
            sun = twse_calendar.check_twse_trading_day("2026-12-27")
            const_day = twse_calendar.check_twse_trading_day("2026-12-25")
            lny_settle = twse_calendar.check_twse_trading_day("2026-02-12")
            yr2027_makeup = twse_calendar.check_twse_trading_day("2027-12-31")
            mock_get.assert_not_called()

        self.assertFalse(sat["is_trading_day"])
        self.assertEqual(sat["source"], "weekday")
        self.assertFalse(sun["is_trading_day"])
        self.assertFalse(const_day["is_trading_day"])
        self.assertIn("行憲紀念日", const_day["reason"])
        self.assertFalse(lny_settle["is_trading_day"])
        self.assertIn("結算交割", lny_settle["reason"])
        self.assertFalse(yr2027_makeup["is_trading_day"])

    def test_twse_api_ignores_active_trading_milestones_and_catches_api_holidays(self):
        fake_resp = MagicMock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {
            "stat": "ok",
            "data": [
                ["2028-01-03", "國曆新年開始交易日", "國曆新年開始交易。"],
                ["2028-01-24", "農曆春節前最後交易日", "25日與26日市場無交易"],
                ["2028-01-25", "市場無交易，僅辦理結算交割作業", ""],
                ["2028-07-18", "颱風假（台北市停班停課）", "臨時休市"],
            ],
        }
        with patch("twse_calendar.requests.get", return_value=fake_resp) as mock_get:
            open_day = twse_calendar.check_twse_trading_day("2028-01-03")
            last_trade_day = twse_calendar.check_twse_trading_day("2028-01-24")
            settle_day = twse_calendar.check_twse_trading_day("2028-01-25")
            typhoon_day = twse_calendar.check_twse_trading_day("2028-07-18")
            # Cached 24h per year -> only 1 upstream HTTP call for all 4 checks
            self.assertEqual(mock_get.call_count, 1)

        self.assertTrue(open_day["is_trading_day"])
        self.assertTrue(last_trade_day["is_trading_day"])
        self.assertFalse(settle_day["is_trading_day"])
        self.assertEqual(settle_day["source"], "twse_api")
        self.assertFalse(typhoon_day["is_trading_day"])
        self.assertIn("颱風假", typhoon_day["reason"])

    def test_api_failure_falls_back_gracefully_for_regular_weekday(self):
        with patch("twse_calendar.requests.get", side_effect=OSError("network down")):
            res = twse_calendar.check_twse_trading_day("2026-12-28")
        self.assertTrue(res["is_trading_day"])
        self.assertEqual(res["source"], "builtin_fallback")

    def test_check_emergency_route_skips_non_trading_day_unless_forced(self):
        client = bot.app.test_client()
        non_trading = {
            "is_trading_day": False,
            "date": "2026-12-25",
            "reason": "台股休市（行憲紀念日）",
            "source": "builtin_2026_2027",
        }
        triggered_payload = {
            "triggered": True,
            "should_send": True,
            "level": "yellow",
            "mode": "premarket",
            "triggers": ["測試觸發"],
            "card": {"bubble": {"type": "bubble"}, "alt": "alert", "text": "alert"},
        }
        with patch.object(bot, "CRON_SECRET", "unit-cron-secret"):
            # Normal scheduled call on a holiday -> skipped, never calls check_emergency or push
            with (
                patch("twse_calendar.check_twse_trading_day", return_value=non_trading),
                patch("emergency_alert.check_emergency") as mock_check,
                patch.object(bot, "_push_to_admin") as mock_push,
            ):
                resp = client.get(
                    "/check_emergency?mode=premarket",
                    headers={"X-Cron-Secret": "unit-cron-secret"},
                )
                self.assertEqual(resp.status_code, 200)
                body = resp.get_json()
                self.assertEqual(body["status"], "skipped")
                self.assertTrue(body["skipped"])
                self.assertFalse(body["sent"])
                self.assertIn("行憲紀念日", body["reason"])
                mock_check.assert_not_called()
                mock_push.assert_not_called()

            # Explicit ?force=1 bypasses the trading-day guard
            with (
                patch("twse_calendar.check_twse_trading_day", return_value=non_trading) as mock_cal,
                patch("emergency_alert.check_emergency", return_value=triggered_payload) as mock_check,
                patch.object(bot, "_push_to_admin") as mock_push,
            ):
                resp_force = client.get(
                    "/check_emergency?mode=premarket&force=1",
                    headers={"X-Cron-Secret": "unit-cron-secret"},
                )
                self.assertEqual(resp_force.status_code, 200)
                body_force = resp_force.get_json()
                self.assertEqual(body_force["status"], "success")
                self.assertTrue(body_force["sent"])
                mock_cal.assert_not_called()
                mock_check.assert_called_once()
                mock_push.assert_called_once()

    def test_manual_line_emergency_command_still_works_on_holidays(self):
        fake_res = {
            "triggered": False,
            "should_send": True,
            "level": "ok",
            "mode": "all",
            "triggers": [],
            "card": {"bubble": {"type": "bubble"}, "alt": "ok", "text": "ok"},
        }
        with patch("emergency_alert.check_emergency", return_value=fake_res) as mock_check:
            reply, _ = bot.handle_command("緊急檢查", user_id=bot.ADMIN_USER_ID)
        self.assertIsInstance(reply, dict)
        mock_check.assert_called_once_with(mode="all", force_report=True, respect_cooldown=False)


if __name__ == "__main__":
    unittest.main()
