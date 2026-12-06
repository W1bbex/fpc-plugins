"""Startup recovery of active buyer waiting flows and async refund verification."""

from __future__ import annotations

import sqlite3
import threading
from typing import TYPE_CHECKING, List, Optional

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..storage.storage import get_order_data, load_orders_data
from .buyer_messages import BUYER_ACTIVE_PRE_PANEL_STATES
from .buyer_state import _build_waiting_context_from_order
from .engine import _get_buyer_flow_state, _has_panel_order
from .funpay_sync import (
    FUNPAY_STATUS_BATCH_SIZE,
    _apply_funpay_status_update,
    _apply_refund_gate,
    _fetch_funpay_statuses_batch,
)


def _verify_recovered_orders_refund_async(
    c: "Cardinal",
    order_ids: List[str],
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Verify FunPay refund status in the background for orders restored at startup."""
    target_state = app_state if app_state is not None else rt.STATE
    if not order_ids or not target_state.running or target_state.stop_event.is_set():
        return
    try:
        for start in range(0, len(order_ids), FUNPAY_STATUS_BATCH_SIZE):
            if not target_state.running or target_state.stop_event.is_set():
                return
            chunk = order_ids[start : start + FUNPAY_STATUS_BATCH_SIZE]
            batch_results = _fetch_funpay_statuses_batch(c, chunk)
            checked_at = rt.now_str()
            for order_id in chunk:
                if not target_state.running or target_state.stop_event.is_set():
                    return
                res = batch_results.get(order_id) or {}
                if not res.get("ok"):
                    continue
                with rt.get_order_lock(order_id, state=target_state):
                    latest = get_order_data(order_id)
                    if not latest or _has_panel_order(latest):
                        continue
                    if _get_buyer_flow_state(latest) not in BUYER_ACTIVE_PRE_PANEL_STATES:
                        continue
                    _apply_funpay_status_update(
                        order_id,
                        latest,
                        str(res.get("funpay_status") or ""),
                        checked_at=checked_at,
                        source="startup_recovery_async",
                        refund_source="startup_recovery_async",
                        swallow_save_error=True,
                    )
    except Exception as exc:
        rt.logger.warning(f"BUYER FLOW ASYNC REFUND CHECK FAILED: {exc}")


def _recover_buyer_flow_runtime(
    c: Optional["Cardinal"] = None,
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Restore in-memory waiting contexts on startup without synchronous FunPay HTTP blocking."""
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        target_state.waiting_for_link.clear()
    recovered = 0
    pending_refund_check_ids: List[str] = []
    try:
        all_orders = load_orders_data()
    except (sqlite3.Error, OSError, ValueError, TypeError) as ex:
        rt.logger.error(f"BUYER FLOW RECOVERY FAILED: cannot load orders_data: {ex}")
        return
    for order_record in all_orders:
        if not isinstance(order_record, dict):
            continue
        order_id = str(order_record.get("order_id") or "")
        if not order_id:
            continue
        state = _get_buyer_flow_state(order_record)
        if (
            order_record.get("status_stop_reason") == "panel_add_in_flight"
            and not _has_panel_order(order_record)
            and not _is_order_refundedish(order_record)
        ):
            rt.logger.warning(
                f"BUYER FLOW RECOVERY: order #{order_id} was interrupted mid-submit (panel_add_in_flight); "
                "manual check required"
            )
            continue
        if state not in BUYER_ACTIVE_PRE_PANEL_STATES:
            continue
        # Evaluate only locally persisted refund state during startup; schedule remote FunPay verification async.
        if _apply_refund_gate(None, order_record, notify_chat_id=None, force_check=False):
            continue
        ctx = _build_waiting_context_from_order(order_record)
        if ctx:
            with target_state.context_lock:
                target_state.waiting_for_link[order_id] = ctx
            recovered += 1
            pending_refund_check_ids.append(order_id)
    if recovered:
        rt.logger.info(f"BUYER FLOW RECOVERY: restored {recovered} active waiting orders")
    if c is not None and pending_refund_check_ids and target_state.running and not target_state.stop_event.is_set():
        worker = threading.Thread(
            target=_verify_recovered_orders_refund_async,
            args=(c, pending_refund_check_ids),
            kwargs={"app_state": target_state},
            name="autosmm-recovery-refund-check",
            daemon=True,
        )
        rt.register_background_thread(worker, state=target_state)
        worker.start()
