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

    def test_panel_api_status_normalization_and_unknown_error_classification(self):
        self.assertEqual(panel_status_parser._normalize_runtime_status("Partially Completed"), "partial")
        self.assertEqual(panel_status_parser._normalize_runtime_status("Completed"), "completed")

        err_status = panel_errors._classify_panel_api_result(
            action="status",
            payload={"error": "Unexpected panel error"},
            raw_text='{"error":"Unexpected panel error"}',
        )
        self.assertEqual(err_status["error"], "unknown")
        self.assertEqual(err_status["error_class"], "UNKNOWN_ERROR")

    def test_panel_api_rate_limit_classification_on_429_and_text(self):
        rate_429 = panel_errors._classify_panel_api_result(
            action="status",
            response=SimpleNamespace(status_code=429),
            payload={"error": "Too many requests"},
            raw_text='{"error":"Too many requests"}',
        )
        self.assertEqual(rate_429["error"], "rate_limited")
        self.assertEqual(rate_429["error_class"], "TRANSPORT_ERROR")

        rate_txt = panel_errors._classify_panel_api_result(
            action="add",
            response=SimpleNamespace(status_code=200),
            payload={"error": "Rate limit exceeded"},
            raw_text='{"error":"Rate limit exceeded"}',
        )
        self.assertEqual(rate_txt["error"], "rate_limited")

    def test_panel_http_redacts_api_key_in_debug_logs(self):
        import logging

        secret = "SUPER_SECRET_KEY_VALUE_123456"
        records = []

        class _MemHandler(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("FPC.autosmm")
        orig_level = logger.level
        handler = _MemHandler()
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        fake_resp = SimpleNamespace(
            status_code=200,
            text=f'{{"error":"bad key={secret} token {secret}"}}',
            json=lambda: {"error": f"bad key={secret}"},
        )
        try:
            with patch("src.core.panel_http.requests.post", return_value=fake_resp):
                panel_http._panel_api_json(
                    f"https://panel.example/api/v2?key={secret}",
                    {"key": secret, "action": "status", "order": 1},
                    timeout=5,
                )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(orig_level)
        joined_logs = "\n".join(records)
        self.assertNotIn(secret, joined_logs)

    def test_transport_error_balance_note_handles_nan_balance(self):
        _note, risk_status = panel_errors._build_transport_error_balance_note(
            {"ok": True, "balance": float("nan"), "currency": "RUB"},
            {"ok": True, "balance": 10.0, "currency": "RUB"},
        )
        self.assertEqual(risk_status, "manual_check_balance_unavailable")

    def test_extract_service_credentials_rejects_ftp_scheme(self):
        bad_url, bad_key, bad_err = panel_api._extract_service_credentials(
            {"services": {"1": {"api_url": "ftp://panel.example/api/v2", "api_key": "REALKEY12345"}}},
            1,
        )
        self.assertIsNone(bad_url)
        self.assertEqual(bad_key, "")
        self.assertTrue(bool(bad_err))

    def test_panel_api_request_rejects_url_with_userinfo(self):
        with patch("src.core.panel_http.requests.post") as post_mock:
            with self.assertRaises(ValueError):
                panel_http._panel_api_request("https://user@panel.example/api/v2", {"action": "balance"})
            post_mock.assert_not_called()

    def test_normalize_runtime_status_maps_refunded_to_canceled(self):
        self.assertEqual(panel_status_parser._normalize_runtime_status("Refunded"), "canceled")
        self.assertEqual(panel_status_parser._normalize_runtime_status("partially refunded"), "partial")
        self.assertEqual(panel_status_parser._normalize_runtime_status("order refunded"), "canceled")

    def test_finalize_created_order_normalizes_prefixed_api_key(self):
        from src.core import panel_submission_outcomes

        with (
            patch.object(panel_submission_outcomes, "persist_created_order_records"),
            patch.object(panel_submission_outcomes, "schedule_single_panel_balance_refresh"),
            patch.object(panel_submission_outcomes, "get_order_data", return_value={"order_id": "FP-KEY"}),
            patch.object(panel_submission_outcomes, "_is_order_refundedish", return_value=False),
            patch.object(panel_submission_outcomes, "check_order_status"),
            patch.object(panel_submission_outcomes, "send_buyer_order_confirmation"),
            patch.object(panel_submission_outcomes, "send_order_started_notification") as notify_mock,
        ):
            panel_submission_outcomes.finalize_created_order(
                c=SimpleNamespace(),
                cfg={"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "api_key=CLEANKEY123"}}},
                order_id_funpay="FP-KEY",
                buyer_chat_id=100,
                panel_order_id=999,
                link_="https://t.me/test",
                lot_price=10.0,
                real_amount=100,
                service_number=1,
            )
        notify_mock.assert_called_once()
        self.assertEqual(notify_mock.call_args.args[4], "CLEANKEY123")

    def test_panel_service_config_and_smm_order_dto_contracts(self):
        from src.models import OrderRecord, PanelServiceConfig, SmmOrderDTO

        panel_cfg = PanelServiceConfig.from_dict(
            {
                "api_url": "https://panel.example.com/api/v2",
                "api_key": "secret123",
                "name": "Main Panel",
                "currency": "rub",
            }
        )
        self.assertEqual(panel_cfg.api_url, "https://panel.example.com/api/v2")
        self.assertEqual(panel_cfg["api_key"], "secret123")
        self.assertEqual(panel_cfg.get("currency"), "RUB")
        self.assertEqual(panel_cfg.to_dict()["name"], "Main Panel")

        app_cfg = {"services": {"1": panel_cfg}}
        url, key, err = panel_api._extract_service_credentials(app_cfg, 1)
        self.assertIsNone(err)
        self.assertEqual(url, "https://panel.example.com/api/v2")
        self.assertEqual(key, "secret123")

        order_rec = OrderRecord(
            order_id="ORD-99",
            buyer_username="customer1",
            lot_title="Followers",
            service_number=1,
            panel_order_id=5555,
            status="processing",
            quantity=100,
            total_quantity=100,
            done_quantity=60,
            left_quantity=40,
            progress_percent=60,
        )
        dto = order_rec.to_dto()
        self.assertIsInstance(dto, SmmOrderDTO)
        self.assertEqual(dto.order_id, "ORD-99")
        self.assertEqual(dto["panel_order_id"], 5555)
        self.assertEqual(dto.get("buyer_username"), "customer1")
        self.assertEqual(dto.done_quantity, 60)
        self.assertEqual(dto.progress_percent, 60)
        serialized = dto.to_dict()
        self.assertEqual(serialized["order_id"], "ORD-99")
        self.assertEqual(serialized["quantity"], 100)

    def test_refill_and_cancel_do_not_retry_with_get_on_network_or_invalid_response(self):
        for action in ("refill", "cancel"):
            for exc_cls in (panel_http.requests.exceptions.Timeout, panel_http.requests.exceptions.ConnectionError):
                with self.subTest(action=action, exc=exc_cls.__name__):
                    with (
                        patch.object(panel_http.requests, "post", side_effect=exc_cls("network fail")),
                        patch.object(panel_http.requests, "get") as get_mock,
                    ):
                        with self.assertRaises(exc_cls):
                            panel_http._panel_api_request("https://example.invalid", {"action": action, "key": "test"})
                    get_mock.assert_not_called()

            html_resp = SimpleNamespace(status_code=200, text="<html>502 Bad Gateway</html>", json=lambda: (_ for _ in ()).throw(ValueError("not json")))
            with self.subTest(action=action, case="invalid_json_html"):
                with (
                    patch.object(panel_http.requests, "post", return_value=html_resp),
                    patch.object(panel_http.requests, "get") as get_mock,
                ):
                    res = panel_http._panel_api_request("https://example.invalid", {"action": action, "key": "test"})
                self.assertIs(res, html_resp)
                get_mock.assert_not_called()

    def test_refill_and_cancel_use_get_only_when_post_method_is_rejected(self):
        for action in ("refill", "cancel"):
            for status_code in (405, 501):
                with self.subTest(action=action, status_code=status_code):
                    rejected = SimpleNamespace(status_code=status_code, text="", json=lambda: {})
                    accepted = SimpleNamespace(status_code=200, text='{"ok": true}', json=lambda: {"ok": True})
                    with (
                        patch.object(panel_http.requests, "post", return_value=rejected),
                        patch.object(panel_http.requests, "get", return_value=accepted) as get_mock,
                    ):
                        res = panel_http._panel_api_request("https://example.invalid", {"action": action, "key": "test"})
                    self.assertIs(res, accepted)
                    get_mock.assert_called_once()

    def test_panel_status_parser_edge_variants(self):
        self.assertEqual(panel_status_parser._normalize_runtime_status(""), "unknown")
        self.assertEqual(panel_status_parser._normalize_runtime_status("Partial"), "partial")
        self.assertEqual(panel_status_parser._normalize_runtime_status("Cancelled"), "canceled")
        self.assertEqual(panel_status_parser._normalize_runtime_status("Error: bad"), "fail")
        self.assertEqual(panel_status_parser._normalize_runtime_status("In progress"), "pending")
        self.assertEqual(panel_status_parser._normalize_runtime_status("SomethingElse"), "unknown")

        inc = panel_status_parser._build_status_result_from_entry({"error": "Incorrect order ID"})
        self.assertFalse(inc["ok"])
        self.assertEqual(inc["error"], "incorrect_order_id")

        funds = panel_status_parser._build_status_result_from_entry({"error": "Not enough funds"})
        self.assertFalse(funds["ok"])
        self.assertEqual(funds["error"], "insufficient_funds")

        str_ok = panel_status_parser._build_status_result_from_entry("Completed")
        self.assertTrue(str_ok["ok"])
        self.assertEqual(str_ok["status"], "completed")
        self.assertIsNone(str_ok["charge"])

        dict_missing_charge = panel_status_parser._build_status_result_from_entry({"status": "Completed"})
        self.assertTrue(dict_missing_charge["ok"])
        self.assertIsNone(dict_missing_charge["charge"])

        dict_zero_charge = panel_status_parser._build_status_result_from_entry({"status": "Completed", "charge": "0"})
        self.assertTrue(dict_zero_charge["ok"])
        self.assertEqual(dict_zero_charge["charge"], "0")

        unknown_entry = panel_status_parser._build_status_result_from_entry({"foo": "bar"})
        self.assertFalse(unknown_entry["ok"])
        self.assertEqual(unknown_entry["error"], "unknown")

        nested = panel_status_parser._extract_batch_status_entries({"orders": {"10": {"status": "Completed"}}}, [10, 20])
        self.assertEqual(nested, {"10": {"status": "Completed"}})

        mapped_dict = panel_status_parser._extract_batch_status_entries({"a": {"order": 10, "status": "Pending"}}, [10])
        self.assertEqual(mapped_dict, {"10": {"order": 10, "status": "Pending"}})

        mapped_list = panel_status_parser._extract_batch_status_entries([{"id": 20, "status": "Partial"}, "bad"], [20])
        self.assertEqual(mapped_list, {"20": {"id": 20, "status": "Partial"}})
        self.assertEqual(panel_status_parser._extract_batch_status_entries("oops", [10]), {})

    def test_panel_single_and_batch_status_and_balance_risk_check(self):
        cfg = {"services": {"1": {"api_url": "https://example.invalid/api/v2", "api_key": "valid-key-123"}}}
        ok_resp = SimpleNamespace(status_code=200)

        with patch.object(panel_api, "_panel_api_json", return_value=(ok_resp, {"error": "Incorrect order ID"}, "", False)):
            res_inc = panel_api._panel_single_status(1, 55, config=cfg)
        self.assertEqual(res_inc["error"], "incorrect_order_id")

        with patch.object(panel_api, "_panel_api_json", side_effect=panel_http.requests.exceptions.Timeout("t")):
            res_to = panel_api._panel_single_status(1, 55, config=cfg)
        self.assertEqual(res_to["error"], "timeout")

        with patch.object(panel_api, "_panel_api_json", side_effect=panel_http.requests.exceptions.ConnectionError("net")):
            res_net = panel_api._panel_single_status(1, 55, config=cfg)
        self.assertEqual(res_net["error"], "network_error")

        with patch.object(panel_api, "_panel_api_json", return_value=(ok_resp, {"error": "Invalid API key"}, "", False)):
            res_err = panel_api._panel_single_status(1, 55, config=cfg)
        self.assertFalse(res_err["ok"])

        with patch.object(
            panel_api,
            "_panel_api_json",
            return_value=(ok_resp, {"1": {"status": "Completed"}, "2": {"status": "Pending"}}, "", False),
        ):
            batch_ok = panel_api._panel_batch_status(1, [1, 2], config=cfg)
        self.assertTrue(batch_ok["ok"])
        self.assertIn("1", batch_ok["entries"])

        with patch.object(panel_api, "_panel_api_json", return_value=(ok_resp, {"error": "Incorrect order ID"}, "", False)):
            batch_inc = panel_api._panel_batch_status(1, [1, 2], config=cfg)
        self.assertEqual(batch_inc["error"], "incorrect_order_id")

        with patch.object(panel_api, "_panel_api_json", side_effect=panel_http.requests.exceptions.Timeout("t")):
            batch_to = panel_api._panel_batch_status(1, [1, 2], config=cfg)
        self.assertEqual(batch_to["error"], "timeout")

        with patch.object(panel_api, "load_config", return_value={"services": {}}):
            self.assertEqual(panel_api._get_panel_balance_for_risk_check(9)["error"], "service_not_found")

        with patch.object(panel_api, "load_config", return_value={"services": {"1": {"api_url": "ftp://bad", "api_key": "k"}}}):
            self.assertEqual(panel_api._get_panel_balance_for_risk_check(1)["error"], "invalid_api_url")

        with (
            patch.object(panel_api, "load_config", return_value=cfg),
            patch.object(panel_api, "_panel_api_json", return_value=(ok_resp, {"balance": "42.5", "currency": "usd"}, "", False)),
        ):
            bal_ok = panel_api._get_panel_balance_for_risk_check(1)
        self.assertTrue(bal_ok["ok"])
        self.assertEqual(bal_ok["text"], "42.50 USD")

        with (
            patch.object(panel_api, "load_config", return_value=cfg),
            patch.object(panel_api, "_panel_api_json", return_value=(ok_resp, {}, "", True)),
        ):
            bal_bad = panel_api._get_panel_balance_for_risk_check(1)
        self.assertFalse(bal_bad["ok"])

    def test_batch_entry_rate_limited_and_transient_errors_stay_soft(self):
        from src.core import panel_status_parser

        rate_res = panel_status_parser._build_status_result_from_entry({"error": "Too many requests"})
        self.assertFalse(rate_res["ok"])
        self.assertEqual(rate_res["error"], "rate_limited")

        status_rate_res = panel_status_parser._build_status_result_from_entry({"status": "Rate limit exceeded"})
        self.assertFalse(status_rate_res["ok"])
        self.assertEqual(status_rate_res["error"], "rate_limited")

        timeout_res = panel_status_parser._build_status_result_from_entry({"error": "Gateway timeout"})
        self.assertFalse(timeout_res["ok"])
        self.assertEqual(timeout_res["error"], "timeout")

    def test_transport_error_balance_note_distinguishes_increase_and_zero_delta(self):
        inc_note, inc_code = panel_errors._build_transport_error_balance_note(
            {"ok": True, "balance": 100.0, "currency": "RUB"},
            {"ok": True, "balance": 115.5, "currency": "RUB"},
        )
        self.assertEqual(inc_code, "manual_check_balance_increased")
        self.assertIn("+15.50 RUB", inc_note)
        self.assertIn("Баланс увеличился", inc_note)
        self.assertNotIn("Разница: 0", inc_note)

        same_note, same_code = panel_errors._build_transport_error_balance_note(
            {"ok": True, "balance": 100.0, "currency": "RUB"},
            {"ok": True, "balance": 100.0, "currency": "RUB"},
        )
        self.assertEqual(same_code, "manual_check_balance_unchanged")
        self.assertIn("Разница: 0", same_note)

