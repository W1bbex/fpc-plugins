"""Atomic lease claims, transitions, and service-number migrations for orders."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from .. import runtime as rt
from ..models import (
    BuyerFlowState,
    get_effective_funpay_status,
    is_refunded_funpay_status,
    optional_float,
    resolve_panel_order_id,
    safe_int,
)
from .db import connect
from .db_order_mapper import (
    UPSERT_ORDER_SQL,
    build_panel_submission_seed,
)
from .db_order_mapper import (
    prepare_order_params as _prepare_order_params,
)
from .db_order_mapper import (
    row_to_order_dict as _row_to_order_dict,
)
from .db_orders import (
    COMPLETION_NOTIFY_LEASE_SECONDS,
    WELCOME_PROMPT_LEASE_SECONDS,
    fetch_order_on_conn,
    save_order_on_conn,
    update_order_fields_on_conn,
)

_TERMINAL_OR_BLOCKED_PANEL_STATES = frozenset({
    BuyerFlowState.LINK_PAUSED.value,
    BuyerFlowState.PANEL_CREATED.value,
    BuyerFlowState.COMPLETED.value,
    BuyerFlowState.FAILED.value,
    BuyerFlowState.REFUNDED.value,
})


def run_atomic_order_transition(
    order_id: str,
    transition_fn: Callable[[dict[str, Any]], bool],
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    reload_row: bool = True,
) -> tuple[bool, dict[str, Any] | None, bool]:
    """Execute a read-modify-write transition under `BEGIN IMMEDIATE` and return `(updated, snapshot, found)`."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False, None, False
    with connect(db_path, paths=paths) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = fetch_order_on_conn(conn, target_id)
        if current is None:
            return False, None, False
        if not transition_fn(current):
            return False, current, True
        saved = save_order_on_conn(conn, current, reload_row=reload_row)
        if saved is None:
            return False, current, True
        return True, saved, True


def mark_order_refunded_atomic(
    order_id: str,
    *,
    detected_at: str | None = None,
    source: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[bool, dict[str, Any] | None, bool]:
    """Atomically mark an order refunded and return `(updated, snapshot, found)`."""
    ts_now = detected_at or rt.now_str()
    src = source or "refund_mark"

    def _apply(current: dict[str, Any]) -> bool:
        if is_refunded_funpay_status(get_effective_funpay_status(current)):
            return False
        current["funpay_status"] = "refunded"
        current["buyer_flow_state"] = BuyerFlowState.REFUNDED.value
        current.pop("saved_link", None)
        current["refund_detected_at"] = ts_now
        current["refund_source"] = src
        current["updated_at"] = ts_now
        return True

    return run_atomic_order_transition(order_id, _apply, db_path=db_path, paths=paths, reload_row=True)


def _can_claim_completion_notification(current: Mapping[str, Any], epoch_now: float) -> bool:
    if str(current.get("status") or "").strip().lower() != "completed":
        return False
    if bool(current.get("completed_notification_sent", False)):
        return False
    notify_state = str(current.get("completion_notify_state") or "").strip().lower()
    if notify_state == "sent":
        return False
    if get_effective_funpay_status(current) != "open":
        return False
    if notify_state == "sending":
        lease_until = optional_float(current.get("completion_notify_lease_until")) or 0.0
        if epoch_now < lease_until:
            return False
    return True


def claim_completion_notification(
    order_id: str,
    db_path: str | None = None,
    *,
    lease_seconds: float = COMPLETION_NOTIFY_LEASE_SECONDS,
    now_ts: float | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Atomically acquire a bounded 'sending' lease before delivering buyer completion notice."""
    ts_now = rt.now_str()
    epoch_now = float(time.time() if now_ts is None else now_ts)
    lease_ttl = max(1.0, float(lease_seconds))

    def _claim(current: dict[str, Any]) -> bool:
        if not _can_claim_completion_notification(current, epoch_now):
            return False
        current["completed_notification_sent"] = False
        current["completion_notify_state"] = "sending"
        current["completion_notify_lease_until"] = epoch_now + lease_ttl
        current["completion_notify_token"] = uuid.uuid4().hex
        current["buyer_flow_state"] = BuyerFlowState.COMPLETED.value
        current["panel_status"] = "completed"
        current["updated_at"] = ts_now
        return True

    updated, snapshot, _found = run_atomic_order_transition(
        order_id, _claim, db_path=db_path, paths=paths, reload_row=True
    )
    return updated, snapshot


def claim_welcome_prompt(order_id: str) -> dict[str, Any] | None:
    """Atomically acquire a bounded lease before sending the initial welcome prompt."""
    now = time.time()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = fetch_order_on_conn(conn, order_id)
        if order is None:
            return None
        if (
            not order.get("welcome_prompt_pending")
            or order.get("welcome_prompt_sent")
            or get_effective_funpay_status(order) != "open"
            or order.get("buyer_flow_state") != BuyerFlowState.WAITING_LINK.value
            or (optional_float(order.get("welcome_prompt_lease_until")) or 0) > now
        ):
            return None
        order["welcome_prompt_token"] = uuid.uuid4().hex
        order["welcome_prompt_lease_until"] = now + WELCOME_PROMPT_LEASE_SECONDS
        if not update_order_fields_on_conn(
            conn,
            order_id,
            {
                "welcome_prompt_token": order["welcome_prompt_token"],
                "welcome_prompt_lease_until": order["welcome_prompt_lease_until"],
            },
        ):
            return None
        return order


def update_claimed_order_fields(order_id: str, token_field: str, token: Any, **fields: Any) -> bool:
    """Update order fields only if `token_field` still matches the caller's lease token."""
    if not token:
        return False
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = fetch_order_on_conn(conn, order_id)
        if order is None or order.get(token_field) != token:
            return False
        return update_order_fields_on_conn(conn, order_id, fields)


def mark_completion_notification_sent(
    order_id: str,
    *,
    claim_token: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Commit completion notification as delivered after network send succeeds."""
    ts_now = rt.now_str()

    def _mark(current: dict[str, Any]) -> bool:
        if claim_token is not None and current.get("completion_notify_token") != claim_token:
            return False
        current["completed_notification_sent"] = True
        current["completion_notify_state"] = "sent"
        for transient_key in (
            "completion_notify_lease_until",
            "completion_notify_token",
            "completion_notify_text",
            "completion_notify_chunks_sent",
        ):
            current.pop(transient_key, None)
        current["updated_at"] = ts_now
        return True

    updated, _snapshot, _found = run_atomic_order_transition(
        order_id, _mark, db_path=db_path, paths=paths, reload_row=False
    )
    return updated


def release_completion_notification_claim(
    order_id: str,
    *,
    claim_token: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Release an active 'sending' lease on delivery failure so retries can re-claim it."""
    ts_now = rt.now_str()

    def _release(current: dict[str, Any]) -> bool:
        if bool(current.get("completed_notification_sent", False)):
            return False
        if str(current.get("completion_notify_state") or "").strip().lower() == "sent":
            return False
        if claim_token is not None and current.get("completion_notify_token") != claim_token:
            return False
        current["completed_notification_sent"] = False
        current["completion_notify_state"] = "pending"
        current.pop("completion_notify_lease_until", None)
        current.pop("completion_notify_token", None)
        current["updated_at"] = ts_now
        return True

    updated, _snapshot, _found = run_atomic_order_transition(
        order_id, _release, db_path=db_path, paths=paths, reload_row=False
    )
    return updated


def claim_manual_check_alert(
    order_id: str,
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Atomically claim one-shot admin manual-check alert for an order."""
    ts_now = rt.now_str()

    def _claim(current: dict[str, Any]) -> bool:
        if bool(current.get("manual_check_alert_sent", False)):
            return False
        current["manual_check_alert_sent"] = True
        current["updated_at"] = ts_now
        return True

    updated, snapshot, _found = run_atomic_order_transition(
        order_id, _claim, db_path=db_path, paths=paths, reload_row=True
    )
    return updated, snapshot


def _panel_submission_block_reason(current: Mapping[str, Any]) -> str | None:
    if is_refunded_funpay_status(get_effective_funpay_status(current)):
        return "refunded"
    if resolve_panel_order_id(current) is not None:
        return "panel_created"
    flow_state = str(current.get("buyer_flow_state") or "").strip().lower()
    stop_reason = str(current.get("status_stop_reason") or "").strip().lower()
    panel_status_val = str(current.get("panel_status") or "").strip().lower()
    if (
        bool(current.get("panel_add_submitted"))
        or flow_state in _TERMINAL_OR_BLOCKED_PANEL_STATES
        or panel_status_val == "manual_check"
        or stop_reason in ("panel_add_in_flight", "transport_error_after_add", "persist_failed_after_add")
    ):
        return "already_submitted"
    return None


def claim_order_for_panel_submission(
    order_id: str,
    *,
    saved_link: str,
    expected_saved_link: str | None = None,
    service_number: Any,
    seed_fields: Mapping[str, Any] | None = None,
    attempted_at: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Atomically claim a pre-panel order and persist in-flight submission state before API add."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False, "invalid_order_id", None

    ts_now = attempted_at or rt.now_str()
    parsed_svc = safe_int(service_number)
    svc_num = parsed_svc if parsed_svc is not None else 1
    with connect(db_path, paths=paths) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = fetch_order_on_conn(conn, target_id)
        if current is not None:
            block_reason = _panel_submission_block_reason(current)
            if block_reason is not None:
                return False, block_reason, current
            if expected_saved_link is not None and current.get("saved_link") != expected_saved_link:
                return False, "link_changed", current
            merged = dict(current)
        else:
            if expected_saved_link is not None:
                return False, "order_missing", None
            merged = build_panel_submission_seed(target_id, svc_num, seed_fields, ts_now)

        merged.update(
            {
                "order_id": target_id,
                "panel_add_submitted": True,
                "panel_add_attempted_at": ts_now,
                "panel_add_service_number": svc_num,
                "buyer_flow_state": BuyerFlowState.FAILED.value,
                "status": "unknown",
                "panel_status": "manual_check",
                "status_stop_reason": "panel_add_in_flight",
                "saved_link": saved_link,
                "customer_url": saved_link,
                "updated_at": ts_now,
            }
        )
        prepared = _prepare_order_params(merged)
        if prepared is None:
            return False, "invalid_order_id", None
        conn.execute(UPSERT_ORDER_SQL, prepared)
        snapshot = fetch_order_on_conn(conn, str(prepared[0])) or dict(merged)
    return True, "claimed", snapshot


def _remap_order_service_numbers(order: dict[str, Any], old_num: int, new_num: int, target_uid: str) -> bool:
    order_uid = str(order.get("panel_uid") or "").strip()
    if order_uid and target_uid and order_uid != target_uid:
        return False
    changed = False
    if safe_int(order.get("service_number")) == old_num:
        order["service_number"] = new_num
        if target_uid and not order_uid:
            order["panel_uid"] = target_uid
        changed = True
    if safe_int(order.get("panel_add_service_number")) == old_num:
        order["panel_add_service_number"] = new_num
        changed = True
    return changed


def rename_orders_service_number(
    old_service_number: int,
    new_service_number: int,
    db_path: str | None = None,
    *,
    panel_uid: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Update order service_number references atomically when a panel number is renamed."""
    old_num = safe_int(old_service_number)
    new_num = safe_int(new_service_number)
    if old_num is None or new_num is None or old_num == new_num:
        return 0
    target_uid = str(panel_uid or "").strip()
    ts_now = rt.now_str()
    updated = 0
    with connect(db_path, paths=paths) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute("SELECT * FROM orders").fetchall():
            order = _row_to_order_dict(row)
            if not _remap_order_service_numbers(order, old_num, new_num, target_uid):
                continue
            order["updated_at"] = ts_now
            if save_order_on_conn(conn, order, reload_row=False) is not None:
                updated += 1
    return updated


def claim_panel_refund_cancel(
    order_id: str,
    attempted_at: str | None = None,
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Atomically claim the one-shot panel cancel attempt slot after a FunPay refund."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False
    ts_value = str(attempted_at or rt.now_str())
    with connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            UPDATE orders
            SET panel_refund_cancel_attempted_at = ?, updated_at = ?
            WHERE order_id = ?
              AND (panel_refund_cancel_attempted_at IS NULL OR TRIM(panel_refund_cancel_attempted_at) = '')
            """,
            (ts_value, ts_value, target_id),
        )
        return int(cursor.rowcount or 0) > 0
