"""Unit tests for security hardening, FX chart precision, admin UID hiding, and GAS caches."""
import json
import os
import pathlib
import unittest
from urllib.parse import parse_qs, unquote, urlparse
from unittest.mock import Mock, patch

import pandas as pd

os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "test-channel-secret")
os.environ.setdefault("ADMIN_USER_ID", "U123456789012345678901234")
os.environ.setdefault("CRON_SECRET", "test-cron-secret")

import app as bot  # noqa: E402
import google_sheet_registry as registry  # noqa: E402


class BotSecurityAndStabilityTests(unittest.TestCase):
    def setUp(self):
        with registry._registered_cache_lock:
            registry._registered_cache.clear()
        with registry._block_status_cache_lock:
            registry._block_status_cache.clear()

    def test_gitignore_excludes_env_and_keeps_env_example(self):
        gitignore = pathlib.Path(".gitignore").read_text(encoding="utf-8")
        self.assertIn(".env", gitignore.splitlines())
        self.assertIn("!.env.example", gitignore.splitlines())
        self.assertTrue(pathlib.Path(".env.example").is_file())

    def test_fx_history_chart_preserves_four_decimals_and_non_negative_y_axis(self):
        dates = pd.date_range("2026-11-01", periods=5, freq="B")
        hist = pd.DataFrame({"Close": [0.2112, 0.2134, 0.2098, 0.2145, 0.2161]}, index=dates)

        url = bot.build_history_chart_url(hist, series_label="匯率", decimals=4)
        self.assertIsNotNone(url)
        self.assertLessEqual(len(url), 1900)

        parsed = urlparse(url)
        cfg = json.loads(unquote(parse_qs(parsed.query)["c"][0]))
        data_points = cfg["data"]["datasets"][0]["data"]
        self.assertEqual(data_points, [0.2112, 0.2134, 0.2098, 0.2145, 0.2161])
        self.assertGreaterEqual(cfg["options"]["scales"]["y"]["min"], 0.0)
        self.assertLess(cfg["options"]["scales"]["y"]["min"], 0.2098)
        self.assertGreater(cfg["options"]["scales"]["y"]["max"], 0.2161)

    def test_cron_auth_supports_headers_and_handles_line_429_cleanly(self):
        client = bot.app.test_client()

        with patch.object(bot, "CRON_SECRET", "unit-cron-secret"):
            # Missing or wrong secret -> 403
            self.assertEqual(client.get("/push_news").status_code, 403)
            self.assertEqual(
                client.get("/push_news", headers={"X-Cron-Secret": "wrong"}).status_code,
                403,
            )

            # Header X-Cron-Secret works
            with patch.object(bot, "push_news", return_value="ok"):
                resp = client.get("/push_news", headers={"X-Cron-Secret": "unit-cron-secret"})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_data(as_text=True), "ok")

                # Authorization Bearer header works
                resp_bearer = client.post(
                    "/push_news",
                    headers={"Authorization": "Bearer unit-cron-secret"},
                )
                self.assertEqual(resp_bearer.status_code, 200)

                # Legacy query param remains backward-compatible
                resp_query = client.get("/push_news?key=unit-cron-secret")
                self.assertEqual(resp_query.status_code, 200)

            # LINE 429 quota exceeded -> HTTP 429 with clear message (not 500)
            quota_exc = RuntimeError("Too Many Requests")
            quota_exc.status = 429
            with (
                patch.object(bot, "news_recipients", return_value=["U" + "1" * 32]),
                patch.object(bot, "fetch_news", return_value=[{"title": "t", "link": "https://example.com"}]),
                patch.object(bot.MessagingApi, "multicast", side_effect=quota_exc),
            ):
                resp_429 = client.get(
                    "/push_news",
                    headers={"X-Cron-Secret": "unit-cron-secret"},
                )
                self.assertEqual(resp_429.status_code, 429)
                self.assertIn("本月推播額度已達上限", resp_429.get_data(as_text=True))

    def test_customer_management_hides_uid_and_uses_admin_postbacks(self):
        target_uid = "U987654321098765432109876"
        with (
            patch("google_sheet_registry.list_customers", return_value={"customers": [target_uid], "blocked_customers": []}),
            patch.object(bot, "get_line_display_name", return_value="王小明"),
        ):
            text, quick = bot.handle_command("客戶管理", user_id=bot.ADMIN_USER_ID)

        self.assertIn("1. 王小明", text)
        self.assertNotIn(target_uid, text)
        self.assertNotIn(target_uid[:5], text)
        self.assertEqual(quick[0].action.type, "postback")
        self.assertEqual(quick[0].action.data, f"adm|disable_ask|{target_uid}")

        # Non-admin postback is rejected
        denied_text, _, _ = bot.handle_postback_data(f"adm|disable_ask|{target_uid}", None, user_id="U000000000000000000000000")
        self.assertIn("僅限管理員", denied_text)

        # Admin ask + confirm flow hides UID and calls delete_customer
        with (
            patch.object(bot, "get_line_display_name", return_value="王小明"),
            patch("google_sheet_registry.delete_customer") as mock_delete,
        ):
            ask_text, ask_quick, _ = bot.handle_postback_data(
                f"adm|disable_ask|{target_uid}", None, user_id=bot.ADMIN_USER_ID
            )
            self.assertIn("王小明", ask_text)
            self.assertNotIn(target_uid, ask_text)
            self.assertEqual(ask_quick[0].action.data, f"adm|disable_ok|{target_uid}")

            done_text, _, _ = bot.handle_postback_data(
                f"adm|disable_ok|{target_uid}", None, user_id=bot.ADMIN_USER_ID
            )
            self.assertIn("已停用", done_text)
            mock_delete.assert_called_once_with(target_uid)

    def test_register_customer_caches_verified_uid_and_clears_on_invalidation(self):
        uid = "U11111111112222222222"
        fake_response = Mock()
        fake_response.raise_for_status.return_value = None
        fake_response.json.return_value = {"status": "success", "verified": True, "added": False}

        with (
            patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec", "GOOGLE_SHEET_API_SECRET": "sec"}),
            patch("google_sheet_registry.requests.post", return_value=fake_response) as mock_post,
        ):
            self.assertTrue(registry.register_customer(uid))
            self.assertTrue(registry.register_customer(uid))
            self.assertEqual(mock_post.call_count, 1)

            registry.invalidate_customer_block_cache(uid)
            self.assertTrue(registry.register_customer(uid))
            self.assertEqual(mock_post.call_count, 2)

    def test_is_customer_blocked_warms_cache_for_all_fetched_customers(self):
        uid_a = "U11111111110000000001"
        uid_b = "U11111111110000000002"
        with patch(
            "google_sheet_registry.list_customers",
            return_value={"customers": [uid_a], "blocked_customers": [uid_b]},
        ) as mock_list:
            self.assertFalse(registry.is_customer_blocked(uid_a))
            self.assertTrue(registry.is_customer_blocked(uid_b))
            self.assertEqual(mock_list.call_count, 1)


if __name__ == "__main__":
    unittest.main()
