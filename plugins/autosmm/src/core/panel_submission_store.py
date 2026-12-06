"""Persistence and state transitions for panel order submission outcomes."""

from __future__ import annotations

from typing import Any, Dict, Optional

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_chat_id as _normalize_chat_id
from ..storage.storage import (
    ORDERS_LOCK,
    claim_order_for_panel_submission,
    get_order_data,
    order_transaction,
    update_order_fields,
    update_order_fields_on_conn,
    upsert_order_data,
)
from .engine import BUYER_STATE_FAILED, BUYER_STATE_PANEL_CREATED, BUYER_STATE_REFUNDED


def store_fallback_decision(
    order_id_funpay: str,
    fallback_used: Optional[bool] = None,
    fallback_reason: Optional[str] = None,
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
    fallback_reason: Optional[str],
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
    fallback_reason: Optional[str],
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
    fallback_reason: Optional[str],
) -> None:
    """Persist fallback rejection status after the fallback panel also declined the order."""
    store_fallback_decision(order_id_funpay, fallback_used=False, fallback_reason=fallback_reason)
    update_order_fields(
        order_id_funpay,
        panel_status=None,
        status_stop_reason="fallback_rejected",
        updated_at=rt.now_str(),
    )


def persist_created_order_records(
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    service_number: int,
    lot_price: float,
    fallback_used: bool,
    fallback_reason: Optional[str],
) -> None:
    """Atomically store a newly created panel order while preserving existing refund status."""
    with ORDERS_LOCK, order_transaction() as conn:
        existing = get_order_data(order_id_funpay, conn=conn)
        already_refunded = bool(existing and _is_order_refundedish(existing))
        resolved_status = (
            (existing.get("status") or "canceled")
            if (existing is not None and already_refunded)
            else "pending"
        )
        resolved_panel_status = (
            (existing.get("panel_status") or "canceled")
            if (existing is not None and already_refunded)
            else "pending"
        )
        upsert_order_data(
            buyer_chat_id,
            order_id_funpay,
            panel_order_id,
            resolved_status,
            float(lot_price),
            link_,
            real_amount,
            service_number,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            funpay_status=None,
            conn=conn,
        )
        updated = update_order_fields_on_conn(
            conn,
            order_id_funpay,
            buyer_flow_state=BUYER_STATE_REFUNDED if already_refunded else BUYER_STATE_PANEL_CREATED,
            panel_order_id=panel_order_id,
            panel_status=resolved_panel_status,
            saved_link=None,
            status_stop_reason=None,
            status_last_error=None,
            total_quantity=int(real_amount or 0),
            done_quantity=0,
            left_quantity=int(real_amount or 0),
            progress_percent=0,
            updated_at=rt.now_str(),
        )
        if not updated:
            raise RuntimeError(f"update_order_fields returned False for order #{order_id_funpay}")


def mark_persist_failure_state(
    order_id_str: str,
    panel_order_id: int,
    service_number: int,
    link_: str,
    exc: Exception,
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Clear in-memory waiting state and lock the order into manual_check after DB persist failure."""
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_str, None)
    try:
        update_order_fields(
            order_id_str,
            service_number=int(service_number or 1),
            status="unknown",
            buyer_flow_state=BUYER_STATE_FAILED,
            panel_status="manual_check",
            status_stop_reason="persist_failed_after_add",
            status_last_error=str(exc),
            candidate_panel_order_id=panel_order_id,
            saved_link=link_,
            customer_url=link_,
            updated_at=rt.now_str(),
        )
    except Exception as inner_ex:
        rt.logger.error(f"Не удалось обновить статус persist_failed_after_add для #{order_id_str}: {inner_ex}")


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
    fallback_reason: Optional[str] = None,
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Ensure an order record exists and mark it manual_check after an ambiguous add error."""
    target_state = app_state if app_state is not None else rt.STATE
    order_record = get_order_data(order_id_str)
    if not order_record:
        try:
            claim_order_for_panel_submission(
                order_id_str,
                saved_link=link_,
                service_number=int(service_number or 1),
                seed_fields={
                    "chat_id": _normalize_chat_id(buyer_chat_id),
                    "lot_title": lot_title or "—",
                    "service_id": int(service_id or 0),
                    "quantity": int(real_amount or 0),
                    "summa": float(lot_price or 0),
                },
            )
        except Exception as ex:
            rt.logger.warning(f"Не удалось создать минимальную запись manual-check для заказа #{order_id_str}: {ex}")

    update_kwargs: Dict[str, Any] = {
        "service_number": int(service_number or 1),
        "status": "unknown",
        "buyer_flow_state": BUYER_STATE_FAILED,
        "saved_link": link_,
        "customer_url": link_,
        "status_last_error": str(primary_error or "unknown"),
        "status_stop_reason": "transport_error_after_add",
        "panel_status": "manual_check",
        "updated_at": rt.now_str(),
    }
    if fallback_reason:
        update_kwargs["fallback_reason"] = fallback_reason
    update_order_fields(order_id_str, **update_kwargs)
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_str, None)
