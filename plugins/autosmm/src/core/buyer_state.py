"""Buyer dialog state persistence, order ownership, and waiting-context transitions."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_funpay_status as _normalize_funpay_status
from ..models import safe_float
from ..storage import db_orders
from ..storage.storage import ORDERS_LOCK, order_transaction
from .buyer_messages import buyer_selection_key
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_LINK_PAUSED,
    BUYER_STATE_PANEL_CREATED,
    BUYER_STATE_REFUNDED,
    BUYER_STATE_WAITING_CONFIRM,
    BUYER_STATE_WAITING_LINK,
    get_buyer_flow_state,
    has_panel_order,
    state_from_step,
    step_from_state,
)


def _buyer_order_is_protected(order_record: dict[str, Any]) -> bool:
    """Keep duplicate events from resetting an order that needs to retain its state."""
    stop_reason = str(order_record.get("status_stop_reason") or "").strip().lower()
    panel_status = str(order_record.get("panel_status") or "").strip().lower()
    protected_states = {
        BUYER_STATE_REFUNDED,
        BUYER_STATE_PANEL_CREATED,
        BUYER_STATE_COMPLETED,
        BUYER_STATE_FAILED,
        BUYER_STATE_WAITING_CONFIRM,
        BUYER_STATE_LINK_PAUSED,
    }
    return (
        _is_order_refundedish(order_record)
        or has_panel_order(order_record)
        or bool(order_record.get("panel_add_submitted"))
        or panel_status == "manual_check"
        or stop_reason in ("panel_add_in_flight", "transport_error_after_add", "persist_failed_after_add")
        or get_buyer_flow_state(order_record) in protected_states
    )


def _build_buyer_flow_record(
    base: dict[str, Any],
    *,
    chat_id: int,
    buyer_id: Any,
    buyer_username: Any,
    order_id_str: str,
    lot_title: str,
    order_price: Any,
    order_amount: Any,
    service_id: int,
    real_amount: int,
    service_number: int,
    funpay_status: str,
    state: str,
    saved_link: str | None,
    lot_key: str | None,
    sale_created_at: int | None,
    sale_currency: str | None,
    welcome_prompt_pending: bool,
    now_str_val: str,
) -> dict[str, Any]:
    origin_ts = time.time() if sale_created_at is None else sale_created_at
    resolved_lot_key = lot_key if lot_key not in (None, "") else base.get("lot_key")
    resolved_fp_status = (
        _normalize_funpay_status(base.get("funpay_status"))
        or _normalize_funpay_status(funpay_status)
        or "open"
    )
    effective_saved_link = saved_link if saved_link not in (None, "") else base.get("saved_link")
    quantity = int(real_amount or 0)
    merged = {
        **base,
        "chat_id": chat_id,
        "buyer_id": buyer_id,
        "buyer_username": buyer_username or "",
        "order_id": order_id_str,
        "lot_title": lot_title or base.get("lot_title") or base.get("service_name") or "",
        "service_name": lot_title or base.get("service_name") or "—",
        "service_id": service_id,
        "quantity": quantity,
        "total_quantity": quantity,
        "done_quantity": 0,
        "left_quantity": quantity,
        "progress_percent": 0,
        "order_amount": order_amount,
        "order_price": order_price,
        "service_number": service_number,
        "funpay_status": resolved_fp_status,
        "buyer_flow_state": state,
        "saved_link": effective_saved_link,
        "spent": safe_float(base.get("spent", 0.0), 0.0),
        "summa": safe_float(order_price if order_price not in (None, "") else base.get("summa", 0.0), 0.0),
        "chistota": safe_float(base.get("chistota", 0.0), 0.0),
        "currency": str(base.get("currency", "RUB") or "RUB"),
        "created_at": int(safe_float(base.get("created_at"), origin_ts)),
        "date": base.get("date") or base.get("date_str") or now_str_val,
        "last_prompt_ts": now_str_val,
        "updated_at": now_str_val,
        "completed_notification_sent": bool(base.get("completed_notification_sent", False)),
        "id_zakaz": base.get("id_zakaz"),
        "panel_order_id": base.get("panel_order_id"),
        "status": base.get("status") or "pending",
        "customer_url": effective_saved_link or base.get("customer_url") or "",
    }
    if not base:
        merged["imported_at"] = now_str_val
        if sale_created_at is not None:
            merged["date"] = datetime.fromtimestamp(sale_created_at).strftime("%Y-%m-%d %H:%M:%S")
        if sale_currency:
            merged["sale_currency"] = sale_currency
        if welcome_prompt_pending:
            merged["welcome_prompt_pending"] = True
    if resolved_lot_key not in (None, ""):
        merged["lot_key"] = resolved_lot_key
    if effective_saved_link in (None, ""):
        merged.pop("saved_link", None)
    return merged


def upsert_buyer_flow_order_record(
    chat_id: int,
    buyer_id: Any,
    buyer_username: Any,
    order_id_funpay: str,
    lot_title: str,
    order_price: Any,
    order_amount: Any,
    service_id: int,
    real_amount: int,
    service_number: int,
    funpay_status: str = "open",
    state: str = BUYER_STATE_WAITING_LINK,
    saved_link: str | None = None,
    lot_key: str | None = None,
    sale_created_at: int | None = None,
    sale_currency: str | None = None,
    welcome_prompt_pending: bool = False,
    create_only: bool = False,
) -> bool:
    """Persist the buyer-flow order without resetting an already protected order."""
    order_id_str = str(order_id_funpay)
    with ORDERS_LOCK, order_transaction() as conn:
        base = db_orders.get_order(order_id_str, conn=conn) or {}
        if base and (create_only or _buyer_order_is_protected(base)):
            return False
        merged = _build_buyer_flow_record(
            base,
            chat_id=chat_id,
            buyer_id=buyer_id,
            buyer_username=buyer_username,
            order_id_str=order_id_str,
            lot_title=lot_title,
            order_price=order_price,
            order_amount=order_amount,
            service_id=service_id,
            real_amount=real_amount,
            service_number=service_number,
            funpay_status=funpay_status,
            state=state,
            saved_link=saved_link,
            lot_key=lot_key,
            sale_created_at=sale_created_at,
            sale_currency=sale_currency,
            welcome_prompt_pending=welcome_prompt_pending,
            now_str_val=rt.now_str(),
        )
        return db_orders.upsert_order_dict(merged, conn=conn) is not None


def save_waiting_context(data: dict[str, Any], state: str | None = None, saved_link_marker: Any = "__keep__") -> bool:
    """Persist buyer flow state and link changes from a waiting context dictionary."""
    if not isinstance(data, dict):
        return False
    order_id = str(data.get("order_id_funpay") or data.get("order_id") or "")
    if not order_id:
        return False
    if state:
        data["state"] = state
        data["step"] = step_from_state(state)
    else:
        state = data.get("state") or state_from_step(data.get("step"))
    fields: dict[str, Any] = {"buyer_flow_state": state, "updated_at": rt.now_str()}
    if saved_link_marker != "__keep__":
        fields["saved_link"] = saved_link_marker
        if saved_link_marker in (None, ""):
            data.pop("link", None)
        else:
            data["link"] = saved_link_marker
    elif data.get("link"):
        fields["saved_link"] = data.get("link")
    with ORDERS_LOCK, order_transaction() as conn:
        current = db_orders.get_order(order_id, conn=conn)
        if not current or is_post_panel_or_refunded(current):
            return False
        return db_orders.update_order_fields(order_id, conn=conn, **fields)


def build_waiting_context_from_order(order_record: dict[str, Any]) -> dict[str, Any] | None:
    """Build an in-memory waiting context dictionary from a persisted order record."""
    if not isinstance(order_record, dict):
        return None
    order_id = str(order_record.get("order_id") or "")
    if not order_id:
        return None
    state = get_buyer_flow_state(order_record)
    now_ts = time.time()
    raw_created = order_record.get("created_at")
    try:
        created_ts = float(raw_created) if raw_created not in (None, "") else now_ts
    except (TypeError, ValueError):
        created_ts = now_ts
    if created_ts <= 0:
        created_ts = now_ts
    return {
        "buyer_id": order_record.get("buyer_id"),
        "chat_id": order_record.get("chat_id"),
        "buyer_username": order_record.get("buyer_username") or "",
        "service_id": order_record.get("service_id"),
        "real_amount": int(order_record.get("quantity") or order_record.get("total_quantity") or 0),
        "order_id_funpay": order_id,
        "price": order_record.get("summa") or order_record.get("order_price") or 0,
        "service_number": order_record.get("service_number", 1),
        "lot_key": order_record.get("lot_key"),
        "lot_title": order_record.get("lot_title") or order_record.get("service_name") or "",
        "state": state,
        "step": step_from_state(state),
        "link": order_record.get("saved_link") or order_record.get("customer_url") or "",
        "created_ts": created_ts,
        "updated_ts": now_ts,
    }


def _set_selected_order_for_buyer(
    buyer_id: Any,
    chat_id: Any,
    order_id: Any,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    target_state = app_state if app_state is not None else rt.STATE
    if order_id not in (None, ""):
        with target_state.context_lock:
            target_state.buyer_order_selection[buyer_selection_key(buyer_id, chat_id)] = str(order_id)


def clear_selected_order_for_buyer(
    buyer_id: Any,
    chat_id: Any,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        target_state.buyer_order_selection.pop(buyer_selection_key(buyer_id, chat_id), None)


def transition_waiting_state(
    ctx: dict[str, Any],
    order_id: str,
    buyer_id: Any,
    chat_id: Any,
    state: str,
    saved_link_marker: Any = "__keep__",
    select_order: bool = True,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Update waiting context, persist buyer flow state, and update active selection."""
    target_state = app_state if app_state is not None else rt.STATE
    local_ctx = dict(ctx)
    now_ts = time.time()
    local_ctx.setdefault("created_ts", now_ts)
    local_ctx["updated_ts"] = now_ts
    if not save_waiting_context(local_ctx, state=state, saved_link_marker=saved_link_marker):
        return False
    with target_state.context_lock:
        target_state.waiting_for_link[order_id] = dict(local_ctx)
    ctx.clear()
    ctx.update(local_ctx)
    if select_order:
        _set_selected_order_for_buyer(buyer_id, chat_id, order_id, app_state=target_state)
    else:
        clear_selected_order_for_buyer(buyer_id, chat_id, app_state=target_state)
    return True


def buyer_owns_order(order_record: dict[str, Any], buyer_id: Any, chat_id: Any) -> bool:
    """Check whether a buyer_id or chat_id owns the given order record."""
    if not isinstance(order_record, dict):
        return False
    buyer_match = buyer_id not in (None, "") and str(order_record.get("buyer_id")) == str(buyer_id)
    chat_match = chat_id not in (None, "") and str(order_record.get("chat_id")) == str(chat_id)
    return bool(buyer_match or chat_match)


buyer_can_access_order = buyer_owns_order


def get_buyer_orders(buyer_id: Any, chat_id: Any) -> list[dict[str, Any]]:
    """Return all orders owned by the buyer sorted from newest to oldest."""
    result = [
        order_record
        for order_record in db_orders.list_orders_for_buyer(buyer_id, chat_id)
        if isinstance(order_record, dict) and buyer_owns_order(order_record, buyer_id, chat_id)
    ]
    result.sort(key=lambda item: safe_float(item.get("created_at"), 0.0), reverse=True)
    return result


def is_post_panel_or_refunded(order_record: dict[str, Any]) -> bool:
    """Return True once an order has been submitted to a panel or refunded."""
    state = get_buyer_flow_state(order_record)
    return _is_order_refundedish(order_record) or bool(order_record.get("panel_add_submitted")) or has_panel_order(order_record) or state in (
        BUYER_STATE_PANEL_CREATED,
        BUYER_STATE_COMPLETED,
        BUYER_STATE_FAILED,
        BUYER_STATE_REFUNDED,
    )


def get_waiting_candidates_for_message(buyer_id: Any, chat_id: int) -> list[dict[str, Any]]:
    """Return active waiting orders for the buyer that can accept a link/confirmation."""
    return [
        r
        for r in get_buyer_orders(buyer_id, chat_id)
        if get_buyer_flow_state(r) in (BUYER_STATE_WAITING_LINK, BUYER_STATE_WAITING_CONFIRM)
        and not has_panel_order(r)
    ]


def choose_waiting_candidate(
    buyer_id: Any,
    chat_id: int,
    candidates: list[dict[str, Any]],
    *,
    app_state: rt.AppState | None = None,
) -> dict[str, Any] | None:
    """Select the active waiting order matching explicit selection or a sole candidate."""
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        selected = target_state.buyer_order_selection.get(buyer_selection_key(buyer_id, chat_id))
    if selected:
        for order_record in candidates:
            if str(order_record.get("order_id")) == str(selected):
                return order_record
    return candidates[0] if len(candidates) == 1 else None
