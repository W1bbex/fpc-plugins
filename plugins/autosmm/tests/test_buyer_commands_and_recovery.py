"""Behavioral tests for buyer commands (!ссылка, !отмена, !смм, !команды) and startup recovery."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from src import runtime as rt  # noqa: E402
from src.core import buyer_commands as bc  # noqa: E402
from src.core import buyer_recovery as br  # noqa: E402


def _make_cardinal(sent: list[tuple[int, str]]):
    return SimpleNamespace(
        account=SimpleNamespace(refund=mock.Mock()),
        send_message=lambda cid, text: sent.append((cid, text)),
    )


class TestBuyerCommands:
    def test_resolve_order_for_action_covers_explicit_active_and_empty_paths(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        o1 = {"order_id": "FP-1", "buyer_id": 1, "chat_id": 10, "buyer_flow_state": "waiting_link"}
        o2 = {"order_id": "FP-2", "buyer_id": 1, "chat_id": 10, "buyer_flow_state": "waiting_link"}

        # Explicit match & miss
        with mock.patch.object(bc, "get_buyer_orders", return_value=[o1]):
            assert bc._resolve_buyer_order_for_action(c, 1, 10, "FP-1", command_name="!ссылка") == o1
            assert bc._resolve_buyer_order_for_action(c, 1, 10, "FP-404", command_name="!ссылка") is None

        # Multiple active orders -> lists choices
        sent.clear()
        with mock.patch.object(bc, "get_buyer_orders", return_value=[o1, o2]):
            assert bc._resolve_buyer_order_for_action(c, 1, 10, None, command_name="!ссылка") is None
            assert sent
            assert bc._resolve_buyer_order_for_action(c, 1, 10, None, command_name="!отмена") is None

        # No active orders
        sent.clear()
        with mock.patch.object(bc, "get_buyer_orders", return_value=[]):
            assert bc._resolve_buyer_order_for_action(c, 1, 10, None, command_name="!ссылка") is None
            assert sent[-1][1] == bc.ORDER_NOT_FOUND_TEXT
            assert bc._resolve_buyer_order_for_action(c, 1, 10, None, command_name="!другое") is None
            assert "пока нет" in sent[-1][1]

        # Non-action command with 1 vs many records
        with mock.patch.object(bc, "get_buyer_orders", return_value=[o1]):
            assert bc._resolve_buyer_order_for_action(c, 1, 10, None, command_name="!другое") == o1
        with mock.patch.object(bc, "get_buyer_orders", return_value=[o1, o2]):
            assert bc._resolve_buyer_order_for_action(c, 1, 10, None, command_name="!другое") is None

    def test_smm_commands_and_link_transitions(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        state = rt.AppState(running=True)

        assert not bc.handle_buyer_smm_command(c, "привет", 1, 10)
        with mock.patch.object(bc, "get_buyer_orders", return_value=[]):
            assert bc.handle_buyer_smm_command(c, "!смм", 1, 10)
        assert sent

        assert not bc.handle_buyer_commands_command(c, "привет", 1, 10)
        with mock.patch.object(bc, "load_config", return_value={"messages": {}}):
            assert bc.handle_buyer_commands_command(c, "!help", 1, 10)

        # Link command: missing, blocked by refund gate, pause vs select
        assert not bc.handle_buyer_link_command(c, "hello", 1, 10, app_state=state)
        with mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=None):
            assert bc.handle_buyer_link_command(c, "!ссылка", 1, 10, app_state=state)

        rec = {"order_id": "FP-L1", "buyer_id": 1, "chat_id": 10, "buyer_flow_state": "waiting_link"}
        with (
            mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=rec),
            mock.patch.object(bc, "get_order_data", return_value=rec),
            mock.patch.object(bc, "apply_refund_gate", return_value=True),
        ):
            assert bc.handle_buyer_link_command(c, "!ссылка FP-L1", 1, 10, app_state=state)

        with (
            mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=rec),
            mock.patch.object(bc, "get_order_data", return_value=rec),
            mock.patch.object(bc, "apply_refund_gate", return_value=False),
            mock.patch.object(bc, "transition_waiting_state", return_value=True) as trans_mock,
        ):
            assert bc.handle_buyer_link_command(c, "!ссылка FP-L1", 1, 10, app_state=state)
            assert bc.handle_buyer_link_command(c, "!ссылка", 1, 10, app_state=state)
        assert trans_mock.call_count == 2

    def test_cancel_command_pauses_or_blocks_and_handles_refund_failures(self):
        sent: list[tuple[int, str]] = []
        c = _make_cardinal(sent)
        state = rt.AppState(running=True)

        assert not bc.handle_buyer_cancel_command(c, "hello", 1, 10, app_state=state)
        with mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=None):
            assert bc.handle_buyer_cancel_command(c, "!отмена", 1, 10, app_state=state)

        # Already submitted / post-panel blocked
        post = {"order_id": "FP-P1", "buyer_id": 1, "chat_id": 10, "buyer_flow_state": "panel_created", "panel_order_id": 99}
        with (
            mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=post),
            mock.patch.object(bc, "get_order_data", return_value=post),
            mock.patch.object(bc, "load_config", return_value={"allow_buyer_cancel_before_panel_order": True}),
        ):
            assert bc.handle_buyer_cancel_command(c, "!отмена FP-P1", 1, 10, app_state=state)
        assert "уже передан в работу" in sent[-1][1]

        # Auto-cancel disabled -> pauses link input
        waiting = {"order_id": "FP-W1", "buyer_id": 1, "chat_id": 10, "buyer_flow_state": "waiting_link"}
        with (
            mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=waiting),
            mock.patch.object(bc, "get_order_data", return_value=waiting),
            mock.patch.object(bc, "load_config", return_value={"allow_buyer_cancel_before_panel_order": False}),
            mock.patch.object(bc, "apply_refund_gate", return_value=False),
            mock.patch.object(bc, "transition_waiting_state", return_value=True),
        ):
            assert bc.handle_buyer_cancel_command(c, "!отмена FP-W1", 1, 10, app_state=state)
        assert "Заказ FunPay не отменён" in sent[-1][1]

        # Auto-cancel enabled -> refund exception notifies admin & buyer
        with (
            mock.patch.object(bc, "_claim_buyer_refund", return_value=True),
            mock.patch.object(c.account, "refund", side_effect=RuntimeError("fp err")),
            mock.patch.object(bc, "send_admin_order_alert") as alert_mock,
        ):
            bc._execute_buyer_refund(c, "FP-W1", 1, 10, state)
        alert_mock.assert_called_once()
        assert sent[-1][1] == bc.BUYER_AUTO_CANCEL_FAILED_TEXT

        # Claim lost -> unavailable notice
        with mock.patch.object(bc, "_claim_buyer_refund", return_value=False):
            bc._execute_buyer_refund(c, "FP-W1", 1, 10, state)
        assert sent[-1][1] == bc.BUYER_AUTO_CANCEL_UNAVAILABLE_TEXT

        # _can_buyer_refund_pre_panel edge guards
        assert bc._can_buyer_refund_pre_panel(c, "bad", 1, 10) == (False, {})  # type: ignore[arg-type]
        assert bc._can_buyer_refund_pre_panel(c, {}, 1, 10) == (False, {})
        with (
            mock.patch.object(bc, "get_order_data", return_value=waiting),
            mock.patch.object(bc, "fetch_funpay_status_via_cardinal", return_value={"ok": False, "error": "down"}),
        ):
            assert bc._can_buyer_refund_pre_panel(c, waiting, 1, 10)[0] is False
        with (
            mock.patch.object(bc, "get_order_data", return_value=waiting),
            mock.patch.object(bc, "fetch_funpay_status_via_cardinal", return_value={"ok": True, "funpay_status": "closed"}),
            mock.patch.object(bc, "update_order_fields", return_value=True),
        ):
            assert bc._can_buyer_refund_pre_panel(c, waiting, 1, 10)[0] is False

        # Refund detected during pre-panel check records refund_detected_at and refund_source
        with (
            mock.patch.object(bc, "get_order_data", return_value=waiting),
            mock.patch.object(bc, "fetch_funpay_status_via_cardinal", return_value={"ok": True, "funpay_status": "refunded"}),
            mock.patch.object(bc, "update_order_fields", return_value=True) as upd_mock,
        ):
            assert bc._can_buyer_refund_pre_panel(c, waiting, 1, 10, app_state=state)[0] is False
        assert upd_mock.call_args.kwargs["refund_source"] == "buyer_cancel_check"
        assert upd_mock.call_args.kwargs["refund_detected_at"]

        # handle_buyer_cancel_command re-reads order after apply_refund_gate and blocks panel_add_submitted
        submitted = {**waiting, "panel_add_submitted": True}
        sent.clear()
        with (
            mock.patch.object(bc, "_resolve_buyer_order_for_action", return_value=waiting),
            mock.patch.object(bc, "get_order_data", side_effect=[waiting, submitted]),
            mock.patch.object(bc, "load_config", return_value={"allow_buyer_cancel_before_panel_order": False}),
            mock.patch.object(bc, "apply_refund_gate", return_value=False),
        ):
            assert bc.handle_buyer_cancel_command(c, "!отмена FP-W1", 1, 10, app_state=state)
        assert "уже передан в работу" in sent[-1][1]


class TestBuyerRecovery:
    def test_recovery_handles_db_error_interrupted_submit_and_async_worker_edges(self):
        state = rt.AppState(running=True)

        # DB load error exits cleanly
        with mock.patch.object(br, "load_orders_data", side_effect=sqlite3.OperationalError("locked")):
            br.recover_buyer_flow_runtime(None, app_state=state)

        # Non-dict / empty ID / interrupted panel_add_in_flight / refunded skipped
        assert br._restore_single_waiting_order("bad", state) is None
        assert br._restore_single_waiting_order({}, state) is None
        assert br._restore_single_waiting_order(
            {"order_id": "FP-MID", "status_stop_reason": "panel_add_in_flight", "buyer_flow_state": "waiting_link"},
            state,
        ) is None
        assert br._restore_single_waiting_order(
            {"order_id": "FP-DONE", "buyer_flow_state": "completed"},
            state,
        ) is None
        with (
            mock.patch.object(br, "apply_refund_gate", return_value=False),
            mock.patch.object(br, "build_waiting_context_from_order", return_value=None),
        ):
            assert br._restore_single_waiting_order({"order_id": "FP-BADCTX", "buyer_flow_state": "waiting_link"}, state) is None

        # Async refund check stops cleanly when not running or on exception
        stopped = rt.AppState(running=False)
        br._verify_recovered_orders_refund_async(SimpleNamespace(), ["FP-1"], app_state=stopped)

        with mock.patch.object(br, "fetch_funpay_statuses_batch", side_effect=RuntimeError("boom")):
            br._verify_recovered_orders_refund_async(SimpleNamespace(), ["FP-1"], app_state=state)

        with (
            mock.patch.object(br, "fetch_funpay_statuses_batch", return_value={"FP-1": {"ok": False}, "FP-2": {"ok": True, "funpay_status": "open"}}),
            mock.patch.object(br, "get_order_data", return_value={"order_id": "FP-2", "panel_order_id": 5, "buyer_flow_state": "panel_created"}),
            mock.patch.object(br, "apply_funpay_status_update") as upd_mock,
        ):
            br._verify_recovered_orders_refund_async(SimpleNamespace(), ["FP-1", "FP-2"], app_state=state)
        upd_mock.assert_not_called()
