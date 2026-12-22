"""Persistence and state transitions for panel order submission outcomes."""

from __future__ import annotations

from typing import Any

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_chat_id as _normalize_chat_id
from ..models import safe_float as _safe_float
from ..models import safe_int as _safe_int
from ..storage.storage import (
    CONFIG_LOCK,
    ORDERS_LOCK,
    claim_order_for_panel_submission,
    get_order_data,
    load_config,
    order_transaction,
    resolve_service_number_by_panel_uid,
    update_order_fields,
    update_order_fields_on_conn,
    upsert_order_data,
)
from .engine import BUYER_STATE_FAILED, BUYER_STATE_PANEL_CREATED, BUYER_STATE_REFUNDED


def submission_is_active(order_id: str) -> bool:
    """Revalidate the exclusive submission claim after external calls."""
    order = get_order_data(order_id)
    return bool(
        order
        and order.get("panel_add_submitted")
        and order.get("status_stop_reason") == "panel_add_in_flight"
        and order.get("panel_order_id") is None
        and not _is_order_refundedish(order)
    )


def store_fallback_decision(
    order_id_funpay: str,
    fallback_used: bool | None = None,
    fallback_reason: str | None = None,
) -> None:
    """Persist fallback usage decision when an order record already exists."""
    if not get_order_data(order_id_funpay):
        return
    if fallback_used is True:
        update_order_fields(order_id_funpay, fallback_used=True, fallback_reason=fallback_reason)
    elif fallback_reason:
        update_order_fields(order_id_funpay, fallback_used=False, fallback_reason=fallback_reason)


def mark_fallback_blocked_state(
    order_id_funpay: str,
    primary_error: Any,
    fallback_reason: str | None,
) -> None:
    """Persist fallback block reason and stop reason before initiating refund/manual flow."""
    if fallback_reason is not None:
        store_fallback_decision(order_id_funpay, fallback_used=False, fallback_reason=fallback_reason)
    update_order_fields(
        order_id_funpay,
        panel_status=None,
        status_stop_reason=fallback_reason or str(primary_error or "primary_rejected"),
        updated_at=rt.now_str(),
    )


def record_fallback_attempt(
    order_id_funpay: str,
    fallback_service_number: int,
    fallback_reason: str | None,
) -> None:
    """Persist metadata before submitting an order to the fallback panel."""
    update_order_fields(
        str(order_id_funpay),
        panel_add_service_number=fallback_service_number,
        fallback_reason=fallback_reason,
        updated_at=rt.now_str(),
    )


def mark_fallback_rejected_state(
    order_id_funpay: str,
    fallback_reason: str | None,
) -> None:
    """Persist fallback rejection status after the fallback panel also declined the order."""
    store_fallback_decision(order_id_funpay, fallback_used=False, fallback_reason=fallback_reason)
    update_order_fields(
        order_id_funpay,
        panel_status=None,
        status_stop_reason="fallback_rejected",
        updated_at=rt.now_str(),
    )


def _resolve_target_panel_binding(service_number: Any, panel_uid: str | None) -> tuple[int, str | None, bool]:
    clean_uid = str(panel_uid or "").strip() or None
    parsed_num = _safe_int(service_number)
    fallback_num = parsed_num if parsed_num is not None and parsed_num > 0 else 1
    if not clean_uid:
        return fallback_num, None, True
    with CONFIG_LOCK:
        cfg = load_config()
    resolved_num, exists = resolve_service_number_by_panel_uid(cfg, clean_uid, fallback_service_number=fallback_num)
    return resolved_num, clean_uid, exists


def persist_created_order_records(
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    service_number: int,
    lot_price: float,
    fallback_used: bool,
    fallback_reason: str | None,
    panel_uid: str | None = None,
) -> None:
    """Atomically store a newly created panel order while preserving existing refund status."""
    with CONFIG_LOCK, ORDERS_LOCK, order_transaction() as conn:
        resolved_service_number, clean_panel_uid, panel_exists = _resolve_target_panel_binding(service_number, panel_uid)
        existing = get_order_data(order_id_funpay, conn=conn)
        already_refunded = bool(existing and _is_order_refundedish(existing))
        panel_deleted = bool(clean_panel_uid and not panel_exists)
        if existing is not None and already_refunded:
            resolved_status = existing.get("status") or "canceled"
            resolved_panel_status = existing.get("panel_status") or "canceled"
            resolved_flow_state = BUYER_STATE_REFUNDED
            resolved_stop_reason = None
        elif panel_deleted:
            resolved_status = "unknown"
            resolved_panel_status = "manual_check"
            resolved_flow_state = BUYER_STATE_FAILED
            resolved_stop_reason = "panel_deleted"
        else:
            resolved_status = "pending"
            resolved_panel_status = "pending"
            resolved_flow_state = BUYER_STATE_PANEL_CREATED
            resolved_stop_reason = None

        extra_upsert: dict[str, Any] = {}
        if not existing or _safe_float(existing.get("summa"), 0.0) <= 0.0:
            extra_upsert["summa"] = float(lot_price)
        if clean_panel_uid:
            extra_upsert["panel_uid"] = clean_panel_uid
        upsert_order_data(
            buyer_chat_id,
            order_id_funpay,
            panel_order_id,
            resolved_status,
            0.0,
            link_,
            real_amount,
            resolved_service_number,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            funpay_status=None,
            conn=conn,
            **extra_upsert,
        )
        update_kwargs: dict[str, Any] = {
            "buyer_flow_state": resolved_flow_state,
            "panel_order_id": panel_order_id,
            "panel_status": resolved_panel_status,
            "saved_link": None,
            "status_stop_reason": resolved_stop_reason,
            "status_last_error": "panel_deleted" if panel_deleted and not already_refunded else None,
            "total_quantity": int(real_amount or 0),
            "done_quantity": 0,
            "left_quantity": int(real_amount or 0),
            "progress_percent": 0,
            "updated_at": rt.now_str(),
        }
        if clean_panel_uid:
            update_kwargs["panel_uid"] = clean_panel_uid
        updated = update_order_fields_on_conn(conn, order_id_funpay, **update_kwargs)
        if not updated:
            raise RuntimeError(f"update_order_fields returned False for order #{order_id_funpay}")


def mark_persist_failure_state(
    order_id_str: str,
    panel_order_id: int,
    service_number: int,
    link_: str,
    exc: Exception,
    *,
    panel_uid: str | None = None,
    app_state: rt.AppState | None = None,
) -> None:
    """Clear in-memory waiting state and lock the order into manual_check after DB persist failure."""
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_str, None)
    try:
        with CONFIG_LOCK, ORDERS_LOCK:
            resolved_service_number, clean_panel_uid, _ = _resolve_target_panel_binding(service_number, panel_uid)
            update_kwargs: dict[str, Any] = {
                "service_number": int(resolved_service_number or 1),
                "status": "unknown",
                "buyer_flow_state": BUYER_STATE_FAILED,
                "panel_status": "manual_check",
                "status_stop_reason": "persist_failed_after_add",
                "status_last_error": str(exc),
                "candidate_panel_order_id": panel_order_id,
                "saved_link": link_,
                "customer_url": link_,
                "updated_at": rt.now_str(),
            }
            if clean_panel_uid:
                update_kwargs["panel_uid"] = clean_panel_uid
            current = get_order_data(order_id_str)
            if current and _is_order_refundedish(current):
                update_kwargs = {"candidate_panel_order_id": panel_order_id, "updated_at": rt.now_str()}
            update_order_fields(order_id_str, **update_kwargs)
    except Exception as inner_ex:
        rt.logger.error(f"Failed to update persist_failed_after_add status for #{order_id_str}: {inner_ex}")


def mark_transport_error_state(
    order_id_str: str,
    buyer_chat_id: Any,
    service_number: Any,
    service_id: Any,
    real_amount: Any,
    link_: str,
    primary_error: Any,
    lot_price: Any = 0,
    lot_title: str = "",
    fallback_reason: str | None = None,
    *,
    panel_uid: str | None = None,
    app_state: rt.AppState | None = None,
) -> None:
    """Ensure an order record exists and mark it manual_check after an ambiguous add error."""
    target_state = app_state if app_state is not None else rt.STATE
    with CONFIG_LOCK, ORDERS_LOCK:
        resolved_service_number, clean_panel_uid, _ = _resolve_target_panel_binding(service_number, panel_uid)
        order_record = get_order_data(order_id_str)
        if order_record and _is_order_refundedish(order_record):
            return
        if not order_record:
            try:
                seed_fields: dict[str, Any] = {
                    "chat_id": _normalize_chat_id(buyer_chat_id),
                    "lot_title": lot_title or "—",
                    "service_id": int(service_id or 0),
                    "quantity": int(real_amount or 0),
                    "summa": float(lot_price or 0),
                }
                if clean_panel_uid:
                    seed_fields["panel_uid"] = clean_panel_uid
                claim_order_for_panel_submission(
                    order_id_str,
                    saved_link=link_,
                    service_number=int(resolved_service_number or 1),
                    seed_fields=seed_fields,
                )
            except Exception as ex:
                rt.logger.warning(f"Failed to create minimal manual-check record for order #{order_id_str}: {ex}")

        update_kwargs: dict[str, Any] = {
            "service_number": int(resolved_service_number or 1),
            "status": "unknown",
            "buyer_flow_state": BUYER_STATE_FAILED,
            "saved_link": link_,
            "customer_url": link_,
            "status_last_error": str(primary_error or "unknown"),
            "status_stop_reason": "transport_error_after_add",
            "panel_status": "manual_check",
            "updated_at": rt.now_str(),
        }
        if clean_panel_uid:
            update_kwargs["panel_uid"] = clean_panel_uid
        if fallback_reason:
            update_kwargs["fallback_reason"] = fallback_reason
        update_order_fields(order_id_str, **update_kwargs)
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_str, None)
