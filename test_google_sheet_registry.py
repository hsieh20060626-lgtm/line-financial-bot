import unittest
from unittest.mock import Mock, patch

import requests

from google_sheet_registry import get_customer_ids, list_customers, register_customer


class GoogleSheetRegistryTests(unittest.TestCase):
    def test_empty_user_id_is_ignored(self):
        session = Mock()
        self.assertFalse(register_customer("", session=session))
        session.post.assert_not_called()

    def test_missing_endpoint_is_ignored(self):
        with patch.dict("os.environ", {}, clear=True):
            session = Mock()
            self.assertFalse(register_customer("U-test", session=session))
            session.post.assert_not_called()

    def test_posts_legacy_add_payload(self):
        with patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec", "GOOGLE_SHEET_API_SECRET": "test-secret"}):
            session = Mock()
            response = Mock(status_code=200)
            response.json.return_value = {
                "status": "success",
                "verified": True,
                "added": True,
            }
            session.post.return_value = response
            self.assertTrue(register_customer("U-test", session=session))
            session.post.assert_called_once_with(
                "https://example.test/exec",
                json={"action": "add", "userId": "U-test", "apiSecret": "test-secret"},
                timeout=15,
            )
            response.raise_for_status.assert_called_once()


    def test_missing_api_secret_fails_closed(self):
        with patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec"}, clear=True):
            session = Mock()
            self.assertFalse(register_customer("U-test", session=session))
            session.post.assert_not_called()

    def test_http_error_does_not_raise_to_webhook(self):
        with patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec", "GOOGLE_SHEET_API_SECRET": "test-secret"}):
            session = Mock()
            response = Mock()
            response.raise_for_status.side_effect = requests.HTTPError()
            session.post.return_value = response
            self.assertFalse(register_customer("U-test", session=session))

    def test_reads_and_deduplicates_existing_user_ids(self):
        with patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec", "GOOGLE_SHEET_API_SECRET": "test-secret"}):
            session = Mock()
            response = Mock()
            response.json.return_value = {"userIds": ["U1234567890", "U1234567890", "bad", "", "Uabcdefghij"]}
            session.post.return_value = response
            self.assertEqual(
                get_customer_ids(session=session),
                ["U1234567890", "Uabcdefghij"],
            )
            session.post.assert_called_once_with(
                "https://example.test/exec", json={"action": "get", "apiSecret": "test-secret"}, timeout=8
            )

    def test_malformed_recipient_response_fails_closed(self):
        with patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec", "GOOGLE_SHEET_API_SECRET": "test-secret"}):
            session = Mock()
            response = Mock()
            response.json.return_value = {"users": ["U1234567890"]}
            session.post.return_value = response
            with self.assertRaises(RuntimeError):
                get_customer_ids(session=session)

    def test_read_http_error_fails_closed(self):
        with patch.dict("os.environ", {"GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec", "GOOGLE_SHEET_API_SECRET": "test-secret"}):
            session = Mock()
            response = Mock()
            response.raise_for_status.side_effect = requests.HTTPError()
            session.post.return_value = response
            with self.assertRaises(RuntimeError):
                get_customer_ids(session=session)


    def test_list_customers_retries_transient_503_then_succeeds(self):
        env = {
            "GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec",
            "GOOGLE_SHEET_API_SECRET": "test-secret",
        }
        with patch.dict("os.environ", env), patch("google_sheet_registry.time.sleep") as sleep:
            session = Mock()
            failed = Mock(status_code=503, headers={"Content-Type": "text/html"}, url="https://script.google.com/macros/s/id/exec", text="temporarily unavailable")
            failed.raise_for_status.side_effect = requests.HTTPError(response=failed)
            success = Mock()
            success.json.return_value = {
                "status": "success",
                "customers": ["U1234567890"],
                "blockedCustomers": ["Uabcdefghij"],
            }
            session.post.side_effect = [failed, success]

            result = list_customers(session=session)

            self.assertEqual(result, {
                "customers": ["U1234567890"],
                "blocked_customers": ["Uabcdefghij"],
            })
            self.assertEqual(session.post.call_count, 2)
            sleep.assert_called_once_with(1)

    def test_list_customers_403_logs_status_and_redacts_sensitive_values(self):
        env = {
            "GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec",
            "GOOGLE_SHEET_API_SECRET": "super-secret-value",
        }
        with patch.dict("os.environ", env):
            session = Mock()
            failed = Mock(
                status_code=403,
                headers={"Content-Type": "text/html"},
                url="https://script.google.com/macros/s/deployment-id/exec",
                text="Forbidden U1234567890 super-secret-value",
            )
            failed.raise_for_status.side_effect = requests.HTTPError(response=failed)
            session.post.return_value = failed

            with self.assertLogs("google_sheet_registry", level="ERROR") as captured:
                with self.assertRaisesRegex(RuntimeError, "HTTPError"):
                    list_customers(session=session)

            log_output = "\\n".join(captured.output)
            self.assertIn("status=403", log_output)
            self.assertIn("[LINE_UID]", log_output)
            self.assertIn("[REDACTED]", log_output)
            self.assertNotIn("U1234567890", log_output)
            self.assertNotIn("super-secret-value", log_output)
            session.post.assert_called_once()

    def test_list_customers_does_not_retry_client_errors(self):
        env = {
            "GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec",
            "GOOGLE_SHEET_API_SECRET": "test-secret",
        }
        with patch.dict("os.environ", env), patch("google_sheet_registry.time.sleep") as sleep:
            session = Mock()
            failed = Mock(status_code=404, headers={}, url="https://example.test/exec", text="not found")
            failed.raise_for_status.side_effect = requests.HTTPError(response=failed)
            session.post.return_value = failed

            with self.assertRaisesRegex(RuntimeError, "HTTPError"):
                list_customers(session=session)

            session.post.assert_called_once()
            sleep.assert_not_called()

    def test_is_customer_blocked_still_fails_closed_after_api_failure(self):
        env = {
            "GOOGLE_SHEET_WEB_APP_URL": "https://example.test/exec",
            "GOOGLE_SHEET_API_SECRET": "test-secret",
        }
        with patch.dict("os.environ", env), patch("google_sheet_registry.time.sleep"):
            session = Mock()
            failed = Mock(status_code=403, headers={}, url="https://example.test/exec", text="Forbidden")
            failed.raise_for_status.side_effect = requests.HTTPError(response=failed)
            session.post.return_value = failed

            from google_sheet_registry import is_customer_blocked
            with self.assertRaisesRegex(RuntimeError, "HTTPError"):
                is_customer_blocked("U1234567890", session=session)
            self.assertEqual(session.post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
