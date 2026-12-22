"""Behavioral tests for buyer check (`чек`) and refill (`рефилл`) commands."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from src.core import buyer_info_commands as bic  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_buyer_cooldowns():
    bic.reset_buyer_command_cooldowns()
    yield
    bic.reset_buyer_command_cooldowns()


def _make_cardinal(sent: list[tuple[int, str]]):
    return SimpleNamespace(send_message=lambda cid, text: sent.append((cid, text)))


class TestBuyerCheckCommand:
    def test_ignores_unrelated_text_and_reports_missing_order(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        assert not bic.handle_buyer_check_command(c, "привет", 10, 100)
        with mock.patch.object(bic, "find_order_by_any_order_ref", return_value=None):
            assert bic.handle_buyer_check_command(c, "чек FP-404", 10, 100)
        assert sent == [(100, bic.ORDER_NOT_FOUND_TEXT)]

    def test_handles_refunded_and_pre_launch_states(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        base = {"order_id": "FP-1", "buyer_id": 10, "chat_id": 100, "lot_name": "Лот"}

        cases = [
            ({**base, "status": "refunded", "funpay_status": "refunded"}, "недоступен после возврата"),
            ({**base, "buyer_flow_state": "waiting_confirm", "panel_order_id": None}, "подтверждения"),
            ({**base, "buyer_flow_state": "failed", "panel_order_id": None}, "ручную проверку"),
            ({**base, "buyer_flow_state": "waiting_link", "panel_order_id": None}, "Отправьте ссылку"),
        ]
        for order, expected in cases:
            bic.reset_buyer_command_cooldowns()
            sent.clear()
            with mock.patch.object(bic, "resolve_buyer_command_order", return_value=order):
                assert bic.handle_buyer_check_command(c, "чек FP-1", 10, 100)
            assert expected in sent[0][1]

    def test_live_status_success_and_error(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        order = {"order_id": "FP-LIVE", "buyer_id": 10, "chat_id": 100, "panel_order_id": 555, "service_number": 2, "status": "pending"}

        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "next_order_status_seq_with_epoch", return_value=(7, 0)),
            mock.patch.object(bic, "fetch_single_order_status", return_value={"ok": True, "status": "completed"}),
            mock.patch.object(bic, "apply_status_result") as apply_mock,
            mock.patch.object(bic, "get_order_data", return_value={**order, "status": "completed"}),
        ):
            assert bic.handle_buyer_check_command(c, "чек 555", 10, 100)
        apply_mock.assert_called_once()
        assert apply_mock.call_args.kwargs["request_seq"] == 7
        assert apply_mock.call_args.kwargs["request_epoch"] == 0
        assert "Статус:" in sent[0][1]

        bic.reset_buyer_command_cooldowns()
        sent.clear()
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "next_order_status_seq_with_epoch", return_value=(8, 0)),
            mock.patch.object(bic, "fetch_single_order_status", return_value={"ok": False, "error": "timeout"}),
            mock.patch.object(bic, "update_order_fields") as upd_mock,
        ):
            assert bic.handle_buyer_check_command(c, "чек 555", 10, 100)
        upd_mock.assert_called_once()
        assert "Не удалось проверить статус" in sent[0][1]

    def test_check_blocks_replaced_panel_uid_and_passes_request_epoch(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        order = {
            "order_id": "FP-UID",
            "buyer_id": 10,
            "chat_id": 100,
            "panel_order_id": 555,
            "service_number": 1,
            "panel_uid": "uid-old",
            "status": "pending",
        }
        cfg_replaced = {"services": {"1": {"panel_uid": "uid-new", "api_url": "https://p.example", "api_key": "KEY123456"}}}
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "load_config", return_value=cfg_replaced),
            mock.patch.object(bic, "fetch_single_order_status") as fetch_mock,
        ):
            assert bic.handle_buyer_check_command(c, "чек 555", 10, 100)
        fetch_mock.assert_not_called()
        assert "изменена или удалена" in sent[0][1]

        bic.reset_buyer_command_cooldowns()
        cfg_same = {"services": {"1": {"panel_uid": "uid-old", "api_url": "https://p.example", "api_key": "KEY123456"}}}
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "load_config", return_value=cfg_same),
            mock.patch.object(bic, "next_order_status_seq_with_epoch", return_value=(11, 3)),
            mock.patch.object(bic, "fetch_single_order_status", return_value={"ok": True, "status": "completed"}),
            mock.patch.object(bic, "apply_status_result") as apply_mock,
            mock.patch.object(bic, "get_order_data", return_value={**order, "status": "completed"}),
        ):
            assert bic.handle_buyer_check_command(c, "чек 555", 10, 100)
        assert apply_mock.call_args.kwargs["request_seq"] == 11
        assert apply_mock.call_args.kwargs["request_epoch"] == 3


class TestBuyerRefillCommand:
    def test_ignores_unrelated_text_and_handles_missing_or_unstarted_order(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        assert not bic.handle_buyer_refill_command(c, "чек 1", 10, 100)
        with mock.patch.object(bic, "resolve_buyer_command_order", return_value=None):
            assert bic.handle_buyer_refill_command(c, "рефилл 1", 10, 100)
        assert sent == []

        unstarted = {"order_id": "FP-NEW", "buyer_id": 10, "chat_id": 100, "panel_order_id": None}
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=unstarted),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл FP-NEW", 10, 100)
        assert "ещё не запущен" in sent[0][1]

        bic.reset_buyer_command_cooldowns()
        no_srv = {"order_id": "FP-NOSRV", "buyer_id": 10, "chat_id": 100, "panel_order_id": 77, "service_number": None}
        sent.clear()
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=no_srv),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 77", 10, 100)
        assert sent == [(100, bic.REFILL_UNAVAILABLE_TEXT)]

    def test_refill_success_error_and_exception_redaction(self, caplog):
        import logging

        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        secret = "SUPER_SECRET_REFILL_KEY_999"
        order = {"order_id": "FP-REF", "buyer_id": 10, "chat_id": 100, "panel_order_id": 777, "service_number": 1}
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": secret}}}

        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
            mock.patch.object(bic, "load_config", return_value=cfg),
            mock.patch.object(bic, "panel_api_json", return_value=(None, {"refill": 42}, "", False)),
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 777", 10, 100)
        assert "Рефилл запрошен" in sent[-1][1]

        bic.reset_buyer_command_cooldowns()
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
            mock.patch.object(bic, "load_config", return_value=cfg),
            mock.patch.object(bic, "panel_api_json", return_value=(None, {"error": "not supported"}, "", False)),
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 777", 10, 100)
        assert sent[-1] == (100, bic.REFILL_UNAVAILABLE_TEXT)

        bic.reset_buyer_command_cooldowns()
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
            mock.patch.object(bic, "load_config", return_value=cfg),
            mock.patch.object(bic, "panel_api_json", return_value=(None, None, "<html>", True)),
            caplog.at_level(logging.WARNING, logger="FPC.autosmm"),
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 777", 10, 100)
        assert "Не удалось запросить рефилл" in sent[-1][1]

        bic.reset_buyer_command_cooldowns()
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
            mock.patch.object(bic, "load_config", return_value=cfg),
            mock.patch.object(bic, "panel_api_json", side_effect=RuntimeError(f"boom key={secret}")),
            caplog.at_level(logging.WARNING, logger="FPC.autosmm"),
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 777", 10, 100)
        assert secret not in caplog.text

    def test_refill_blocks_replaced_panel_uid_and_non_2xx_http_status(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        order = {
            "order_id": "FP-REF-UID",
            "buyer_id": 10,
            "chat_id": 100,
            "panel_order_id": 777,
            "service_number": 1,
            "panel_uid": "uid-old",
        }
        cfg_replaced = {"services": {"1": {"panel_uid": "uid-new", "api_url": "https://p.example", "api_key": "KEY123456"}}}
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "apply_refund_gate", return_value=False),
            mock.patch.object(bic, "load_config", return_value=cfg_replaced),
            mock.patch.object(bic, "panel_api_json") as api_mock,
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 777", 10, 100)
        api_mock.assert_not_called()
        assert sent[-1] == (100, bic.REFILL_UNAVAILABLE_TEXT)

        cfg_same = {"services": {"1": {"panel_uid": "uid-old", "api_url": "https://p.example", "api_key": "KEY123456"}}}
        for bad_code in (429, 500):
            bic.reset_buyer_command_cooldowns()
            with (
                mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
                mock.patch.object(bic, "apply_refund_gate", return_value=False),
                mock.patch.object(bic, "load_config", return_value=cfg_same),
                mock.patch.object(bic, "panel_api_json", return_value=(SimpleNamespace(status_code=bad_code), {"refill": 1}, "", False)),
            ):
                assert bic.handle_buyer_refill_command(c, "рефилл 777", 10, 100)
            assert sent[-1] == (100, bic.REFILL_UNAVAILABLE_TEXT)

    def test_per_buyer_cooldown_blocks_rapid_check_and_refill_spam(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        order = {"order_id": "FP-CD", "buyer_id": 42, "chat_id": 420, "panel_order_id": 123, "service_number": 1}
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "KEY123456"}}}

        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "next_order_status_seq_with_epoch", return_value=(1, 0)),
            mock.patch.object(bic, "fetch_single_order_status", return_value={"ok": True, "status": "pending"}) as fetch_mock,
            mock.patch.object(bic, "apply_status_result"),
            mock.patch.object(bic, "get_order_data", return_value=order),
        ):
            assert bic.handle_buyer_check_command(c, "чек 123", 42, 420)
            assert bic.handle_buyer_check_command(c, "чек 123", 42, 420)
        assert fetch_mock.call_count == 1
        assert "Подождите" in sent[-1][1]

        sent.clear()
        with (
            mock.patch.object(bic, "resolve_buyer_command_order", return_value=order),
            mock.patch.object(bic, "apply_refund_gate", return_value=False) as gate_mock,
            mock.patch.object(bic, "load_config", return_value=cfg),
            mock.patch.object(bic, "panel_api_json", return_value=(None, {"refill": 7}, "", False)) as api_mock,
        ):
            assert bic.handle_buyer_refill_command(c, "рефилл 123", 42, 420)
            assert bic.handle_buyer_refill_command(c, "рефилл 123", 42, 420)
        assert gate_mock.call_count == 1
        assert api_mock.call_count == 1
        assert "Подождите" in sent[-1][1]
