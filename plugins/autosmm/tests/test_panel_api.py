import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.core import panel_api, panel_balances, panel_errors, panel_http, panel_status_parser


class PanelApiTests:
    def test_vingboost_balance_reaches_transport_with_fake_dns_address(self):
        url = "https://vingboost.com/api/v2"
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"balance": "12.34"})
        fake_dns_reply = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.19.0.113", 443))]
        with (
            patch("socket.getaddrinfo", return_value=fake_dns_reply) as resolve_dns,
            patch.object(panel_http.requests, "get", return_value=response) as get,
        ):
            result = panel_balances.fetch_service_balance_payload(1, {"api_url": url, "api_key": "valid-test-key"})
        assert result["balance_value"] == 12.34
        resolve_dns.assert_not_called()
        get.assert_called_once()

    def test_balance_uses_configured_loopback_endpoint(self):
        data = {"action": "balance", "key": "valid-test-key"}
        url = "https://127.0.0.1:9443/api/v2"
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"balance": "0"})
        with patch.object(panel_http.requests, "post", return_value=response) as post:
            result = panel_http._panel_api_request(url, data)
        assert result is response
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

        assert result["ok"]
        assert result["balance_text"] == "99.80 USD"
        post.assert_not_called()
        get.assert_called_once_with(
            current_url,
            params={"key": key, "action": "balance"},
            headers=panel_http.PANEL_API_HEADERS,
            timeout=6,
            allow_redirects=False,
        )

    def test_vingboost_order_creation_keeps_post(self):
        response = SimpleNamespace(status_code=200, text="", json=lambda: {"order": 42})
        data = {"key": "valid-test-key", "action": "add"}
        url = "https://vingboost.com/api/v2"
        with (
            patch.object(panel_http.requests, "post", return_value=response) as post,
            patch.object(panel_http.requests, "get") as get,
        ):
            assert panel_http._panel_api_request(url, data) is response
        post.assert_called_once_with(url, data=data, headers=panel_http.PANEL_API_HEADERS, timeout=15)
        get.assert_not_called()

    def test_create_order_uses_passed_configuration(self):
        cfg = {"services": {"1": {"api_url": "https://example.invalid", "api_key": "valid-key-123"}}}
        response = SimpleNamespace(status_code=200)
        with patch.object(panel_api, "panel_api_json", return_value=(response, {"order": 42}, "", False)) as request:
            ok, order_id, _ = panel_api._panel_send_order(None, 1, 10, "https://example.com", 100, config=cfg)
        assert ok
        assert order_id == 42
        assert request.call_args.args[1]["action"] == "add"

    def test_add_timeout_does_not_retry_with_get(self):
        error = panel_http.requests.exceptions.Timeout("timeout")
        with patch.object(panel_http.requests, "post", side_effect=error), patch.object(panel_http.requests, "get") as get:
            with pytest.raises(panel_http.requests.exceptions.Timeout):
                panel_http._panel_api_request("https://example.invalid", {"action": "add", "key": "test"})
        get.assert_not_called()

    def test_batch_result_preserves_order_identifiers(self):
        payload = {"123": {"status": "Completed"}, "456": {"status": "Pending"}}
        result = panel_status_parser.extract_batch_status_entries(payload, [123, 456])
        assert result == payload
        assert panel_status_parser.build_status_result_from_entry(result["123"])["status"] == "completed"

    def test_add_uses_get_when_post_method_is_rejected(self):
        rejected = SimpleNamespace(status_code=405, text="", json=dict)
        accepted = SimpleNamespace(status_code=200, text="", json=lambda: {"order": 42})
        with patch.object(panel_http.requests, "post", return_value=rejected), patch.object(panel_http.requests, "get", return_value=accepted) as get:
            assert panel_http._panel_api_request("https://example.invalid", {"action": "add"}) is accepted
        get.assert_called_once()

    def test_single_status_accepts_panel_order_id_and_uses_modern_user_agent(self):
        cfg = {"services": {"1": {"api_url": "https://example.invalid", "api_key": "valid-key-123"}}}
        response = SimpleNamespace(status_code=200)
        with patch.object(panel_api, "panel_api_json", return_value=(response, {"status": "Completed"}, "", False)) as request:
            result = panel_api._panel_single_status(1, panel_order_id=9001, config=cfg)
        assert result["ok"]
        assert result["status"] == "completed"
        assert request.call_args.args[1]["order"] == 9001
        assert "MSIE 5.01" not in panel_http.PANEL_API_HEADERS.get("User-Agent", "")


class PanelApiHardeningTests:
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
        assert classified.get("error") == "invalid_json"
        assert classified.get("error_class") != "PANEL_ERROR"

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
        assert not res.get("ok")
        assert res.get("error") != "incorrect_order_id"

    def test_missing_service_config_returns_service_inactive_instead_of_keyerror(self):
        res = panel_api._panel_single_status(
            99,
            100,
            config={"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "k"}}},
        )
        assert not res.get("ok")
        assert res.get("error") == "service_inactive"

    def test_api_key_is_redacted_from_error_details_and_logs(self, caplog):
        import logging
        from unittest import mock

        import requests

        secret = "SUPER_SECRET_API_KEY_987"
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": secret}}}
        with (
            mock.patch.object(
                panel_http.requests,
                "post",
                side_effect=requests.RequestException(
                    f"Failed request to https://panel.example/api/v2?key={secret}&action=status"
                ),
            ),
            caplog.at_level(logging.ERROR),
        ):
            res = panel_api._panel_single_status(1, 123, config=cfg)
        combined = repr(res) + "\n" + caplog.text
        assert secret not in combined
        sanitized = panel_errors.sanitize_secret_text(
            f"key={secret}&action=cancel",
            secret,
        )
        assert secret not in sanitized

    def test_panel_api_status_normalization_and_unknown_error_classification(self):
        assert panel_status_parser.normalize_runtime_status("Partially Completed") == "partial"
        assert panel_status_parser.normalize_runtime_status("Completed") == "completed"

        err_status = panel_errors.classify_panel_api_result(
            action="status",
            payload={"error": "Unexpected panel error"},
            raw_text='{"error":"Unexpected panel error"}',
        )
        assert err_status["error"] == "unknown"
        assert err_status["error_class"] == "UNKNOWN_ERROR"

    def test_panel_api_rate_limit_classification_on_429_and_text(self):
        rate_429 = panel_errors.classify_panel_api_result(
            action="status",
            response=SimpleNamespace(status_code=429),
            payload={"error": "Too many requests"},
            raw_text='{"error":"Too many requests"}',
        )
        assert rate_429["error"] == "rate_limited"
        assert rate_429["error_class"] == "TRANSPORT_ERROR"

        rate_txt = panel_errors.classify_panel_api_result(
            action="add",
            response=SimpleNamespace(status_code=200),
            payload={"error": "Rate limit exceeded"},
            raw_text='{"error":"Rate limit exceeded"}',
        )
        assert rate_txt["error"] == "rate_limited"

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
                panel_http.panel_api_json(
                    f"https://panel.example/api/v2?key={secret}",
                    {"key": secret, "action": "status", "order": 1},
                    timeout=5,
                )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(orig_level)
        joined_logs = "\n".join(records)
        assert secret not in joined_logs

    def test_transport_error_balance_note_handles_nan_balance(self):
        _note, risk_status = panel_errors.build_transport_error_balance_note(
            {"ok": True, "balance": float("nan"), "currency": "RUB"},
            {"ok": True, "balance": 10.0, "currency": "RUB"},
        )
        assert risk_status == "manual_check_balance_unavailable"

    def test_extract_service_credentials_rejects_ftp_scheme(self):
        bad_url, bad_key, bad_err = panel_api.extract_service_credentials(
            {"services": {"1": {"api_url": "ftp://panel.example/api/v2", "api_key": "REALKEY12345"}}},
            1,
        )
        assert bad_url is None
        assert bad_key == ""
        assert bool(bad_err)

    def test_panel_api_request_rejects_url_with_userinfo(self):
        with patch("src.core.panel_http.requests.post") as post_mock:
            with pytest.raises(ValueError):
                panel_http._panel_api_request("https://user@panel.example/api/v2", {"action": "balance"})
            post_mock.assert_not_called()

    def test_normalize_runtime_status_maps_refunded_to_canceled(self):
        assert panel_status_parser.normalize_runtime_status("Refunded") == "canceled"
        assert panel_status_parser.normalize_runtime_status("partially refunded") == "partial"
        assert panel_status_parser.normalize_runtime_status("order refunded") == "canceled"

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
        assert notify_mock.call_args.args[4] == "CLEANKEY123"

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
        assert panel_cfg.api_url == "https://panel.example.com/api/v2"
        assert panel_cfg["api_key"] == "secret123"
        assert panel_cfg.get("currency") == "RUB"
        assert panel_cfg.to_dict()["name"] == "Main Panel"

        app_cfg = {"services": {"1": panel_cfg}}
        url, key, err = panel_api.extract_service_credentials(app_cfg, 1)
        assert err is None
        assert url == "https://panel.example.com/api/v2"
        assert key == "secret123"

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
        assert isinstance(dto, SmmOrderDTO)
        assert dto.order_id == "ORD-99"
        assert dto["panel_order_id"] == 5555
        assert dto.get("buyer_username") == "customer1"
        assert dto.done_quantity == 60
        assert dto.progress_percent == 60
        serialized = dto.to_dict()
        assert serialized["order_id"] == "ORD-99"
        assert serialized["quantity"] == 100

    def test_refill_and_cancel_do_not_retry_with_get_on_network_or_invalid_response(self):
        for action in ("refill", "cancel"):
            for exc_cls in (panel_http.requests.exceptions.Timeout, panel_http.requests.exceptions.ConnectionError):
                with (
                    patch.object(panel_http.requests, "post", side_effect=exc_cls("network fail")),
                    patch.object(panel_http.requests, "get") as get_mock,
                ):
                    with pytest.raises(exc_cls):
                        panel_http._panel_api_request("https://example.invalid", {"action": action, "key": "test"})
                get_mock.assert_not_called()

            html_resp = SimpleNamespace(status_code=200, text="<html>502 Bad Gateway</html>", json=lambda: (_ for _ in ()).throw(ValueError("not json")))
            with (
                patch.object(panel_http.requests, "post", return_value=html_resp),
                patch.object(panel_http.requests, "get") as get_mock,
            ):
                res = panel_http._panel_api_request("https://example.invalid", {"action": action, "key": "test"})
            assert res is html_resp, (action, "invalid_json_html")
            get_mock.assert_not_called()

    def test_refill_and_cancel_use_get_only_when_post_method_is_rejected(self):
        for action in ("refill", "cancel"):
            for status_code in (405, 501):
                rejected = SimpleNamespace(status_code=status_code, text="", json=dict)
                accepted = SimpleNamespace(status_code=200, text='{"ok": true}', json=lambda: {"ok": True})
                with (
                    patch.object(panel_http.requests, "post", return_value=rejected),
                    patch.object(panel_http.requests, "get", return_value=accepted) as get_mock,
                ):
                    res = panel_http._panel_api_request("https://example.invalid", {"action": action, "key": "test"})
                assert res is accepted, (action, status_code)
                get_mock.assert_called_once()

    def test_panel_status_parser_edge_variants(self):
        assert panel_status_parser.normalize_runtime_status("") == "unknown"
        assert panel_status_parser.normalize_runtime_status("Partial") == "partial"
        assert panel_status_parser.normalize_runtime_status("Cancelled") == "canceled"
        assert panel_status_parser.normalize_runtime_status("Error: bad") == "fail"
        assert panel_status_parser.normalize_runtime_status("In progress") == "pending"
        assert panel_status_parser.normalize_runtime_status("SomethingElse") == "unknown"

        inc = panel_status_parser.build_status_result_from_entry({"error": "Incorrect order ID"})
        assert not inc["ok"]
        assert inc["error"] == "incorrect_order_id"

        funds = panel_status_parser.build_status_result_from_entry({"error": "Not enough funds"})
        assert not funds["ok"]
        assert funds["error"] == "insufficient_funds"

        str_ok = panel_status_parser.build_status_result_from_entry("Completed")
        assert str_ok["ok"]
        assert str_ok["status"] == "completed"
        assert str_ok["charge"] is None

        dict_missing_charge = panel_status_parser.build_status_result_from_entry({"status": "Completed"})
        assert dict_missing_charge["ok"]
        assert dict_missing_charge["charge"] is None

        dict_zero_charge = panel_status_parser.build_status_result_from_entry({"status": "Completed", "charge": "0"})
        assert dict_zero_charge["ok"]
        assert dict_zero_charge["charge"] == "0"

        unknown_entry = panel_status_parser.build_status_result_from_entry({"foo": "bar"})
        assert not unknown_entry["ok"]
        assert unknown_entry["error"] == "unknown"

        nested = panel_status_parser.extract_batch_status_entries({"orders": {"10": {"status": "Completed"}}}, [10, 20])
        assert nested == {"10": {"status": "Completed"}}

        mapped_dict = panel_status_parser.extract_batch_status_entries({"a": {"order": 10, "status": "Pending"}}, [10])
        assert mapped_dict == {"10": {"order": 10, "status": "Pending"}}

        mapped_list = panel_status_parser.extract_batch_status_entries([{"id": 20, "status": "Partial"}, "bad"], [20])
        assert mapped_list == {"20": {"id": 20, "status": "Partial"}}
        assert panel_status_parser.extract_batch_status_entries("oops", [10]) == {}

    def test_panel_single_and_batch_status_and_balance_risk_check(self):
        cfg = {"services": {"1": {"api_url": "https://example.invalid/api/v2", "api_key": "valid-key-123"}}}
        ok_resp = SimpleNamespace(status_code=200)

        with patch.object(panel_api, "panel_api_json", return_value=(ok_resp, {"error": "Incorrect order ID"}, "", False)):
            res_inc = panel_api._panel_single_status(1, 55, config=cfg)
        assert res_inc["error"] == "incorrect_order_id"

        with patch.object(panel_api, "panel_api_json", side_effect=panel_http.requests.exceptions.Timeout("t")):
            res_to = panel_api._panel_single_status(1, 55, config=cfg)
        assert res_to["error"] == "timeout"

        with patch.object(panel_api, "panel_api_json", side_effect=panel_http.requests.exceptions.ConnectionError("net")):
            res_net = panel_api._panel_single_status(1, 55, config=cfg)
        assert res_net["error"] == "network_error"

        with patch.object(panel_api, "panel_api_json", return_value=(ok_resp, {"error": "Invalid API key"}, "", False)):
            res_err = panel_api._panel_single_status(1, 55, config=cfg)
        assert not res_err["ok"]

        with patch.object(
            panel_api,
            "panel_api_json",
            return_value=(ok_resp, {"1": {"status": "Completed"}, "2": {"status": "Pending"}}, "", False),
        ):
            batch_ok = panel_api._panel_batch_status(1, [1, 2], config=cfg)
        assert batch_ok["ok"]
        assert "1" in batch_ok["entries"]

        with patch.object(panel_api, "panel_api_json", return_value=(ok_resp, {"error": "Incorrect order ID"}, "", False)):
            batch_inc = panel_api._panel_batch_status(1, [1, 2], config=cfg)
        assert batch_inc["error"] == "incorrect_order_id"

        with patch.object(panel_api, "panel_api_json", side_effect=panel_http.requests.exceptions.Timeout("t")):
            batch_to = panel_api._panel_batch_status(1, [1, 2], config=cfg)
        assert batch_to["error"] == "timeout"

        with patch.object(panel_api, "load_config", return_value={"services": {}}):
            assert panel_api.get_panel_balance_for_risk_check(9)["error"] == "service_not_found"

        with patch.object(panel_api, "load_config", return_value={"services": {"1": {"api_url": "ftp://bad", "api_key": "k"}}}):
            assert panel_api.get_panel_balance_for_risk_check(1)["error"] == "invalid_api_url"

        with (
            patch.object(panel_api, "load_config", return_value=cfg),
            patch.object(panel_api, "panel_api_json", return_value=(ok_resp, {"balance": "42.5", "currency": "usd"}, "", False)),
        ):
            bal_ok = panel_api.get_panel_balance_for_risk_check(1)
        assert bal_ok["ok"]
        assert bal_ok["text"] == "42.50 USD"

        with (
            patch.object(panel_api, "load_config", return_value=cfg),
            patch.object(panel_api, "panel_api_json", return_value=(ok_resp, {}, "", True)),
        ):
            bal_bad = panel_api.get_panel_balance_for_risk_check(1)
        assert not bal_bad["ok"]

    def test_batch_entry_rate_limited_and_transient_errors_stay_soft(self):
        from src.core import panel_status_parser

        rate_res = panel_status_parser.build_status_result_from_entry({"error": "Too many requests"})
        assert not rate_res["ok"]
        assert rate_res["error"] == "rate_limited"

        status_rate_res = panel_status_parser.build_status_result_from_entry({"status": "Rate limit exceeded"})
        assert not status_rate_res["ok"]
        assert status_rate_res["error"] == "rate_limited"

        timeout_res = panel_status_parser.build_status_result_from_entry({"error": "Gateway timeout"})
        assert not timeout_res["ok"]
        assert timeout_res["error"] == "timeout"

    def test_transport_error_balance_note_distinguishes_increase_and_zero_delta(self):
        inc_note, inc_code = panel_errors.build_transport_error_balance_note(
            {"ok": True, "balance": 100.0, "currency": "RUB"},
            {"ok": True, "balance": 115.5, "currency": "RUB"},
        )
        assert inc_code == "manual_check_balance_increased"
        assert "+15.50 RUB" in inc_note
        assert "Баланс увеличился" in inc_note
        assert "Разница: 0" not in inc_note

        same_note, same_code = panel_errors.build_transport_error_balance_note(
            {"ok": True, "balance": 100.0, "currency": "RUB"},
            {"ok": True, "balance": 100.0, "currency": "RUB"},
        )
        assert same_code == "manual_check_balance_unchanged"
        assert "Разница: 0" in same_note

    def test_panel_api_send_single_and_batch_error_and_parse_paths(self):
        from unittest import mock

        import requests as _req

        empty_cfg = {"services": {}}
        ok_send, oid, detail = panel_api._panel_send_order(None, 1, 10, "https://x", 100, config=empty_cfg)
        assert not ok_send and oid is None and detail["error"] == "service_inactive"

        bad_key_cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "short"}}}
        ok_send2, _, detail2 = panel_api._panel_send_order(None, 1, 10, "https://x", 100, config=bad_key_cfg)
        assert not ok_send2 and detail2["error"] == "user_inactive"

        valid_cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "valid_api_key_123456"}}}
        resp_ok = mock.MagicMock(status_code=200)
        with mock.patch.object(panel_api, "panel_api_json", return_value=(resp_ok, {"order": "not-an-int"}, "", False)):
            ok_parse, oid_parse, detail_parse = panel_api._panel_send_order(None, 1, 10, "https://x", 100, config=valid_cfg)
            assert not ok_parse and oid_parse is None and detail_parse["error"] == "unknown"

        with mock.patch.object(panel_api, "panel_api_json", side_effect=_req.exceptions.Timeout("timed out")):
            ok_to, _, detail_to = panel_api._panel_send_order(None, 1, 10, "https://x", 100, config=valid_cfg)
            assert not ok_to and detail_to["error"] == "timeout"
            assert panel_api._panel_single_status(1, 55, config=valid_cfg)["error"] == "timeout"

        with mock.patch.object(panel_api, "panel_api_json", side_effect=_req.exceptions.ConnectionError("down")):
            assert panel_api._panel_single_status(1, 55, config=valid_cfg)["error"] == "network_error"

        with mock.patch.object(panel_api, "panel_api_json", side_effect=ValueError("bad value")):
            assert panel_api._panel_single_status(1, 55, config=valid_cfg)["error"] == "unknown"

        assert panel_api._panel_single_status(1, 55, config=empty_cfg)["error"] == "service_inactive"
        assert panel_api._panel_single_status(1, 55, config=bad_key_cfg)["error"] == "user_inactive"
        assert panel_api._panel_batch_status(1, [55, 56], config=empty_cfg)["error"] == "service_inactive"
        assert panel_api._panel_batch_status(1, [55, 56], config=bad_key_cfg)["error"] == "user_inactive"

        with mock.patch.object(panel_api, "panel_api_json", return_value=(resp_ok, {"error": "Incorrect order ID"}, "Incorrect order ID", False)):
            assert panel_api._panel_single_status(1, 55, config=valid_cfg)["error"] == "incorrect_order_id"
            assert panel_api._panel_batch_status(1, [55, 56], config=valid_cfg)["error"] == "incorrect_order_id"

        with mock.patch.object(panel_api, "panel_api_json", return_value=(resp_ok, {"error": "Rate limit exceeded"}, "Rate limit exceeded", False)):
            assert panel_api._panel_single_status(1, 55, config=valid_cfg)["ok"] is False
            assert panel_api._panel_batch_status(1, [55, 56], config=valid_cfg)["ok"] is False

    def test_panel_api_json_masks_short_key_and_redacts_body_before_truncation(self, caplog):
        import logging
        from unittest.mock import MagicMock

        short_key = "ab12cd34"
        resp_short = MagicMock(status_code=200, headers={}, text='{"order": 1}', content=b'{"order": 1}')
        resp_short.json.return_value = {"order": 1}
        with (
            patch.object(panel_http, "_execute_panel_api_request", return_value=(resp_short, None)),
            caplog.at_level(logging.DEBUG, logger="FPC.autosmm"),
        ):
            panel_http.panel_api_json("https://panel.example/api/v2", {"action": "add", "key": short_key})
        assert "ab12***" not in caplog.text
        assert short_key not in caplog.text

        caplog.clear()
        long_key = "LONG_SECRET_KEY_VALUE_123456"
        # Place secret straddling character offset 600 and inside a JSON field near the start.
        padded_body = f'{{"api_key":"{long_key}","pad":"' + ("x" * 585) + long_key + '"}'
        resp_long = MagicMock(status_code=200, headers={}, text=padded_body, content=padded_body.encode("utf-8"))
        resp_long.json.return_value = {"api_key": long_key}
        with (
            patch.object(panel_http, "_execute_panel_api_request", return_value=(resp_long, None)),
            caplog.at_level(logging.DEBUG, logger="FPC.autosmm"),
        ):
            panel_http.panel_api_json("https://panel.example/api/v2", {"action": "add", "key": long_key})
        assert long_key not in caplog.text
        assert "LONG_SECRET" not in caplog.text

    def test_add_rejects_bool_and_non_positive_order_ids(self):
        valid_cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "valid_api_key_123456"}}}
        resp_ok = SimpleNamespace(status_code=200)
        for bad_payload in ({"order": True}, {"order": False}, {"order": 0}, {"order": -5}):
            with patch.object(panel_api, "panel_api_json", return_value=(resp_ok, bad_payload, "", False)):
                ok, oid, detail = panel_api._panel_send_order(None, 1, 10, "https://x", 100, config=valid_cfg)
            assert not ok
            assert oid is None
            assert detail["error"] == "unknown"

    def test_status_classifies_http_429_401_403_before_incorrect_order_id_text(self):
        valid_cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "valid_api_key_123456"}}}
        for code, expected in ((429, "rate_limited"), (401, "http_error"), (403, "http_error")):
            resp = SimpleNamespace(status_code=code)
            payload = {"error": "order not found"}
            with patch.object(panel_api, "panel_api_json", return_value=(resp, payload, "order not found", False)):
                single = panel_api._panel_single_status(1, 55, config=valid_cfg)
                batch = panel_api._panel_batch_status(1, [55, 56], config=valid_cfg)
            assert single["error"] == expected
            assert batch["error"] == expected

    def test_balance_risk_check_rejects_http_error_with_balance_field(self):
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "valid_api_key_123456"}}}
        err_resp = SimpleNamespace(status_code=500)
        with (
            patch.object(panel_api, "load_config", return_value=cfg),
            patch.object(panel_api, "panel_api_json", return_value=(err_resp, {"balance": 0}, "", False)),
        ):
            res = panel_api.get_panel_balance_for_risk_check(1)
        assert res["ok"] is False

    def test_build_status_result_prefers_explicit_status_over_extra_note_text(self):
        parsed = panel_status_parser.build_status_result_from_entry(
            {"status": "Completed", "charge": "1.25", "note": "previously hit rate limit"}
        )
        assert parsed["ok"] is True
        assert parsed["status"] == "completed"
        assert parsed["charge"] == "1.25"

    def test_panel_api_json_decodes_post_payload_once_and_disables_get_redirects(self):
        ok_resp = SimpleNamespace(status_code=200, text='{"status":"Completed"}', json=lambda: {"status": "Completed"})
        with (
            patch.object(panel_http.requests, "post", return_value=ok_resp),
            patch.object(panel_http, "_decode_panel_response_payload", wraps=panel_http._decode_panel_response_payload) as spy,
        ):
            resp, payload, _raw, invalid = panel_http.panel_api_json(
                "https://panel.example/api/v2", {"key": "k", "action": "status", "order": 1}
            )
        assert resp is ok_resp
        assert payload == {"status": "Completed"}
        assert invalid is False
        assert spy.call_count == 1

        fallback_resp = SimpleNamespace(status_code=405, text="", json=dict)
        get_resp = SimpleNamespace(status_code=200, text='{"balance":"5"}', json=lambda: {"balance": "5"})
        with (
            patch.object(panel_http.requests, "post", return_value=fallback_resp),
            patch.object(panel_http.requests, "get", return_value=get_resp) as get_mock,
        ):
            panel_http.panel_api_json("https://panel.example/api/v2", {"key": "secret", "action": "balance"})
        assert get_mock.call_args.kwargs["allow_redirects"] is False

