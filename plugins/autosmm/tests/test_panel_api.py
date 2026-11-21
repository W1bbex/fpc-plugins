import socket
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.core import panel_api, panel_balances, panel_errors, panel_http, panel_status_parser


class PanelApiTests(unittest.TestCase):
    def test_vingboost_balance_reaches_transport_with_fake_dns_address(self):
        url = "https://vingboost.com/api/v2"
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"balance": "12.34"})
        fake_dns_reply = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.19.0.113", 443))]
        with (
            patch("socket.getaddrinfo", return_value=fake_dns_reply) as resolve_dns,
            patch.object(panel_http.requests, "get", return_value=response) as get,
        ):
            result = panel_balances.fetch_service_balance_payload(1, {"api_url": url, "api_key": "valid-test-key"})
        self.assertEqual(result["balance_value"], 12.34)
        resolve_dns.assert_not_called()
        get.assert_called_once()

    def test_balance_uses_configured_loopback_endpoint(self):
        data = {"action": "balance", "key": "valid-test-key"}
        url = "https://127.0.0.1:9443/api/v2"
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"balance": "0"})
        with patch.object(panel_http.requests, "post", return_value=response) as post:
            result = panel_http._panel_api_request(url, data)
        self.assertIs(result, response)
        post.assert_called_once_with(url, data=data, headers=panel_http.PANEL_API_HEADERS, timeout=15)

    def test_balance_uses_current_endpoint_for_saved_vingboost_url(self):
        legacy_url = "https://vingboost.ru/api/v2"
        current_url = "https://vingboost.com/api/v2"
        key = "valid-test-key"
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"balance": "99.80", "currency": "USD"})
        rejected = SimpleNamespace(status_code=400, text="", json=lambda: {"error": "user_inactive"})

        with (
            patch.object(panel_http.requests, "post", return_value=rejected) as post,
            patch.object(panel_http.requests, "get", return_value=response) as get,
        ):
            result = panel_balances.fetch_service_balance_payload(1, {"api_url": legacy_url, "api_key": key})

        self.assertTrue(result["ok"])
        self.assertEqual(result["balance_text"], "99.80 USD")
        post.assert_not_called()
        get.assert_called_once_with(
            current_url, params={"key": key, "action": "balance"}, headers=panel_http.PANEL_API_HEADERS, timeout=6
        )

    def test_vingboost_order_creation_keeps_post(self):
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"order": 42})
        data = {"key": "valid-test-key", "action": "add"}
        url = "https://vingboost.com/api/v2"
        with (
            patch.object(panel_http.requests, "post", return_value=response) as post,
            patch.object(panel_http.requests, "get") as get,
        ):
            self.assertIs(panel_http._panel_api_request(url, data), response)
        post.assert_called_once_with(url, data=data, headers=panel_http.PANEL_API_HEADERS, timeout=15)
        get.assert_not_called()

    def test_create_order_uses_passed_configuration(self):
        cfg = {"services": {"1": {"api_url": "https://example.invalid", "api_key": "valid-key-123"}}}
        response = SimpleNamespace(status_code=200)
        with patch.object(panel_api, "_panel_api_json", return_value=(response, {"order": 42}, "", False)) as request:
            ok, order_id, _ = panel_api._panel_send_order(None, 1, 10, "https://example.com", 100, config=cfg)
        self.assertTrue(ok)
        self.assertEqual(order_id, 42)
        self.assertEqual(request.call_args.args[1]["action"], "add")

    def test_add_timeout_does_not_retry_with_get(self):
        error = panel_http.requests.exceptions.Timeout("timeout")
        with patch.object(panel_http.requests, "post", side_effect=error), patch.object(panel_http.requests, "get") as get:
            with self.assertRaises(panel_http.requests.exceptions.Timeout):
                panel_http._panel_api_request("https://example.invalid", {"action": "add", "key": "test"})
        get.assert_not_called()

    def test_batch_result_preserves_order_identifiers(self):
        payload = {"123": {"status": "Completed"}, "456": {"status": "Pending"}}
        result = panel_status_parser._extract_batch_status_entries(payload, [123, 456])
        self.assertEqual(result, payload)
        self.assertEqual(panel_status_parser._build_status_result_from_entry(result["123"])["status"], "completed")

    def test_add_uses_get_when_post_method_is_rejected(self):
        rejected = SimpleNamespace(status_code=405, text="", json=lambda: {})
        accepted = SimpleNamespace(status_code=200, text="", json=lambda: {"order": 42})
        with patch.object(panel_http.requests, "post", return_value=rejected), patch.object(panel_http.requests, "get", return_value=accepted) as get:
            self.assertIs(panel_http._panel_api_request("https://example.invalid", {"action": "add"}), accepted)
        get.assert_called_once()

    def test_single_status_accepts_panel_order_id_and_uses_modern_user_agent(self):
        cfg = {"services": {"1": {"api_url": "https://example.invalid", "api_key": "valid-key-123"}}}
        response = SimpleNamespace(status_code=200)
        with patch.object(panel_api, "_panel_api_json", return_value=(response, {"status": "Completed"}, "", False)) as request:
            result = panel_api._panel_single_status(1, panel_order_id=9001, config=cfg)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(request.call_args.args[1]["order"], 9001)
        self.assertNotIn("MSIE 5.01", panel_http.PANEL_API_HEADERS.get("User-Agent", ""))


class PanelApiHardeningTests(unittest.TestCase):
    def test_html_error_page_with_invalid_url_text_is_not_classified_as_panel_error(self):
        from unittest import mock

        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "TOPSECRET_KEY_1"}}}
        raw_html = "<html><body>502 Bad Gateway: invalid url / service not found</body></html>"
        classified = panel_errors._classify_panel_payload_result(
            action="status",
            payload=None,
            raw_text=raw_html,
            text_for_match=raw_html.lower(),
            http_status=502,
            invalid_json=True,
        )
        self.assertEqual(classified.get("error"), "invalid_json")
        self.assertNotEqual(classified.get("error_class"), "PANEL_ERROR")

        with mock.patch.object(
            panel_http.requests,
            "post",
            return_value=mock.MagicMock(
                status_code=502,
                text=raw_html,
                json=mock.MagicMock(side_effect=ValueError("No JSON")),
            ),
        ):
            res = panel_api._panel_single_status(1, 999, config=cfg)
        self.assertFalse(res.get("ok"))
        self.assertNotEqual(res.get("error"), "incorrect_order_id")

    def test_missing_service_config_returns_service_inactive_instead_of_keyerror(self):
        res = panel_api._panel_single_status(
            99,
            100,
            config={"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "k"}}},
        )
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("error"), "service_inactive")

    def test_api_key_is_redacted_from_error_details_and_logs(self):
        from unittest import mock
        import requests

        secret = "SUPER_SECRET_API_KEY_987"
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": secret}}}
        with mock.patch.object(
            panel_http.requests,
            "post",
            side_effect=requests.RequestException(
                f"Failed request to https://panel.example/api/v2?key={secret}&action=status"
            ),
        ):
            with self.assertLogs(level="ERROR") as captured:
                res = panel_api._panel_single_status(1, 123, config=cfg)
        combined = repr(res) + "\n" + "\n".join(captured.output)
        self.assertNotIn(secret, combined)
        sanitized = panel_errors._sanitize_secret_text(
            f"key={secret}&action=cancel",
            secret,
        )
        self.assertNotIn(secret, sanitized)

