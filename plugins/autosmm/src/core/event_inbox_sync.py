"""Inbox event serialization, dead-letter notifications, replay, and missed-sale reconciliation."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from .. import runtime as rt
from ..services.currency import normalize_currency_code
from ..storage import db_inbox
from ..storage.storage import get_order_data, load_config
from .event_queue import flush_memory_inbox_spill

logger = logging.getLogger("FPC.autosmm")


def sale_timestamp(value: Any) -> int | None:
    """Convert FunPay order timestamp/datetime/ISO string to bounded Unix seconds."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        timestamp = value.timestamp() if isinstance(value, datetime) else value
        if type(timestamp) in (float, int) and 0 < timestamp <= time.time() + 86400:
            return int(timestamp)
    except (ValueError, OSError, OverflowError):
        logger.warning("Failed to parse FunPay sale timestamp")
    return None


def sale_currency(order: Any) -> str | None:
    """Extract normalized currency code from a FunPay order object."""
    currency = getattr(order, "currency", None)
    if currency is None:
        return None
    return normalize_currency_code(getattr(currency, "code", None) or getattr(currency, "name", currency))


def json_scalar(value: Any) -> Any:
    """Coerce enum-like or custom objects into JSON-serializable scalars."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    name = getattr(value, "name", None)
    if isinstance(name, str) and name:
        return name
    return str(value)


def new_order_payload(order: Any, order_id: str) -> dict[str, Any]:
    """Serialize a FunPay order into a durable JSON inbox payload."""
    return {
        "id": order_id,
        "description": str(getattr(order, "description", "") or ""),
        "amount": json_scalar(getattr(order, "amount", None)),
        "price": json_scalar(getattr(order, "price", None)),
        "chat_id": json_scalar(getattr(order, "chat_id", None)),
        "buyer_id": json_scalar(getattr(order, "buyer_id", None)),
        "buyer_username": str(getattr(order, "buyer_username", None) or getattr(order, "buyer_name", None) or ""),
        "status": json_scalar(getattr(order, "status", None)),
        "date": sale_timestamp(getattr(order, "date", None)),
        "currency": sale_currency(order),
    }


def _serialize_order_status_event(e: Any) -> tuple[str, str, dict[str, Any]] | None:
    order_obj = getattr(e, "order", None)
    order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
    if not order_id:
        return None
    status_val = json_scalar(getattr(order_obj, "status", None))
    status_key = str(status_val or "unknown").strip().lower()
    return (
        f"order_status:{order_id}:{status_key}",
        "order_status",
        {
            "id": order_id,
            "status": status_val,
            "buyer_username": str(
                getattr(order_obj, "buyer_username", None) or getattr(order_obj, "buyer_name", None) or ""
            ),
        },
    )


def _serialize_sys_message_event(e: Any) -> tuple[str, str, dict[str, Any]] | None:
    msg = getattr(e, "message", None)
    if msg is None or getattr(msg, "author_id", None) != 0 or getattr(msg, "i_am_seller", None) is False:
        return None
    msg_type = getattr(msg, "type", None)
    type_name = getattr(msg_type, "name", None) or (str(msg_type) if isinstance(msg_type, str) else None)
    if not type_name:
        return None
    msg_text = str(getattr(msg, "text", "") or "")
    msg_id = json_scalar(getattr(msg, "id", None))
    chat_id = json_scalar(getattr(msg, "chat_id", None))
    if msg_id not in (None, ""):
        key_suffix = str(msg_id)
    else:
        key_suffix = hashlib.sha256(f"{chat_id}:{type_name}:{msg_text}".encode()).hexdigest()[:16]
    return (
        f"sys_msg:{key_suffix}",
        "sys_msg",
        {
            "id": msg_id,
            "text": msg_text,
            "author_id": 0,
            "author": str(getattr(msg, "author", None) or "FunPay"),
            "i_am_seller": getattr(msg, "i_am_seller", None),
            "chat_id": chat_id,
            "type_name": str(type_name),
        },
    )


def serialize_critical_event(
    e: Any,
    *,
    new_order_cls: Any,
    order_status_cls: Any,
    new_message_cls: Any,
) -> tuple[str, str, dict[str, Any]] | None:
    """Serialize critical order/system events for durable `event_inbox` persistence."""
    if isinstance(e, new_order_cls):
        order_obj = getattr(e, "order", None)
        order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
        if not order_id:
            return None
        return f"new_order:{order_id}", "new_order", new_order_payload(order_obj, order_id)
    if order_status_cls is not None and isinstance(e, order_status_cls):
        return _serialize_order_status_event(e)
    if isinstance(e, new_message_cls):
        return _serialize_sys_message_event(e)
    return None


def serialize_buyer_message_event(
    e: Any,
    my_id: Any = None,
    *,
    new_message_cls: Any,
) -> tuple[str, str, dict[str, Any]] | None:
    """Serialize an incoming buyer message for queue-overflow or shutdown recovery."""
    if not isinstance(e, new_message_cls):
        return None
    msg = getattr(e, "message", None)
    if msg is None:
        return None
    author_id = getattr(msg, "author_id", None)
    if author_id == 0 or (my_id is not None and author_id == my_id):
        return None
    msg_text = str(getattr(msg, "text", "") or "")
    msg_id = json_scalar(getattr(msg, "id", None))
    chat_id = json_scalar(getattr(msg, "chat_id", None))
    author = str(getattr(msg, "author", None) or "")
    if msg_id not in (None, ""):
        key_suffix = str(msg_id)
    else:
        key_suffix = hashlib.sha256(f"{chat_id}:{author_id}:{msg_text}".encode()).hexdigest()[:16]
    return (
        f"buyer_msg:{key_suffix}",
        "buyer_msg",
        {
            "id": msg_id,
            "text": msg_text,
            "author_id": json_scalar(author_id),
            "author": author,
            "chat_id": chat_id,
        },
    )


def notify_admin_dead_letter(
    event_key: str,
    error_text: str,
    *,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    notify_fn: Callable[[Any, str, str], None] | None = None,
) -> None:
    """Alert admin via callback when an inbox event exhausts retries and enters dead_letter."""
    try:
        if notify_fn is None:
            return
        cfg = config_loader()
        notification_chat_id = cfg.get("notification_chat_id")
        if not notification_chat_id or rt.STATE.bot is None:
            return
        notify_fn(notification_chat_id, event_key, error_text)
    except Exception as exc:
        logger.warning("Failed sending dead_letter notification for %s: %s", event_key, exc)


def record_inbox_failure(
    event_key: str,
    error_text: str,
    *,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    notify_fn: Callable[[Any, str, str], None] | None = None,
) -> str:
    """Increment inbox attempt counter and notify admin if event moves to dead_letter."""
    status = db_inbox.record_inbox_event_failure(event_key, error_text)
    if status == "dead_letter":
        notify_admin_dead_letter(event_key, error_text, config_loader=config_loader, notify_fn=notify_fn)
    return status


def _replay_new_order(
    c: Any,
    event_key: str,
    payload: Mapping[str, Any],
    handle_new_order: Callable[[Any, Any], None],
    claim_token: str | None = None,
) -> bool:
    oid = str(payload.get("id") or "").strip().lstrip("#")
    if not oid or get_order_data(oid) is not None:
        db_inbox.mark_inbox_event_done(event_key, claim_token=claim_token)
        return False
    order_ns = SimpleNamespace(
        id=oid,
        description=payload.get("description") or "",
        amount=payload.get("amount"),
        price=payload.get("price"),
        chat_id=payload.get("chat_id"),
        buyer_id=payload.get("buyer_id"),
        buyer_username=payload.get("buyer_username") or "",
        status=payload.get("status"),
        date=payload.get("date"),
        currency=payload.get("currency"),
    )
    handle_new_order(c, SimpleNamespace(order=order_ns))
    db_inbox.mark_inbox_event_done(event_key, claim_token=claim_token)
    return True


def _replay_order_status(
    c: Any,
    event_key: str,
    payload: Mapping[str, Any],
    sync_order_status: Callable[..., Any],
    claim_token: str | None = None,
) -> bool:
    order_ns = SimpleNamespace(
        id=payload.get("id"),
        status=payload.get("status"),
        buyer_username=payload.get("buyer_username") or "",
    )
    sync_order_status(c, SimpleNamespace(order=order_ns), raise_on_transient=True)
    db_inbox.mark_inbox_event_done(event_key, claim_token=claim_token)
    return True


def _replay_sys_msg(
    c: Any,
    event_key: str,
    payload: Mapping[str, Any],
    my_id: Any,
    handle_new_message: Callable[[Any, Any, Any], None],
    claim_token: str | None = None,
) -> bool:
    type_name = payload.get("type_name")
    msg_type = SimpleNamespace(name=type_name) if type_name else None
    msg_ns = SimpleNamespace(
        id=payload.get("id"),
        text=payload.get("text") or "",
        author_id=0,
        author=payload.get("author") or "FunPay",
        i_am_seller=payload.get("i_am_seller"),
        chat_id=payload.get("chat_id"),
        type=msg_type,
    )
    handle_new_message(c, SimpleNamespace(message=msg_ns), my_id)
    db_inbox.mark_inbox_event_done(event_key, claim_token=claim_token)
    return True


def _replay_buyer_msg(
    c: Any,
    event_key: str,
    payload: Mapping[str, Any],
    my_id: Any,
    handle_new_message: Callable[[Any, Any, Any], None],
    claim_token: str | None = None,
) -> bool:
    msg_ns = SimpleNamespace(
        id=payload.get("id"),
        text=payload.get("text") or "",
        author_id=payload.get("author_id"),
        author=payload.get("author") or "",
        chat_id=payload.get("chat_id"),
    )
    handle_new_message(c, SimpleNamespace(message=msg_ns), my_id)
    db_inbox.mark_inbox_event_done(event_key, claim_token=claim_token)
    return True


def _replay_single_entry(
    c: Any,
    item: Mapping[str, Any],
    *,
    my_id: Any,
    handle_new_order: Callable[[Any, Any], None],
    handle_new_message: Callable[[Any, Any, Any], None],
    sync_order_status: Callable[..., Any],
    failure_fn: Callable[[str, str], str],
) -> bool:
    event_key = item["event_key"]
    event_type = item["event_type"]
    payload = item.get("payload") or {}
    claim_token = item.get("claim_token")
    try:
        if event_type == "new_order":
            return _replay_new_order(c, event_key, payload, handle_new_order, claim_token=claim_token)
        if event_type == "order_status":
            return _replay_order_status(c, event_key, payload, sync_order_status, claim_token=claim_token)
        if event_type == "sys_msg":
            return _replay_sys_msg(c, event_key, payload, my_id, handle_new_message, claim_token=claim_token)
        if event_type == "buyer_msg":
            return _replay_buyer_msg(c, event_key, payload, my_id, handle_new_message, claim_token=claim_token)
        if claim_token is not None:
            db_inbox.release_inbox_event_claim(event_key, claim_token=claim_token)
        failure_fn(event_key, f"unsupported event_type={event_type}")
    except Exception as exc:
        logger.warning("Inbox replay failed for %s: %s", event_key, exc)
        try:
            if claim_token is not None:
                db_inbox.release_inbox_event_claim(event_key, claim_token=claim_token)
            failure_fn(event_key, str(exc))
        except (sqlite3.Error, OSError):
            logger.warning("Failed recording inbox failure for %s", event_key, exc_info=True)
    return False


def _release_remaining_claims(entries: list[dict[str, Any]], start_idx: int) -> None:
    for leftover in entries[start_idx:]:
        token = leftover.get("claim_token")
        if token is None:
            continue
        try:
            db_inbox.release_inbox_event_claim(leftover["event_key"], claim_token=token)
        except (sqlite3.Error, OSError):
            logger.warning("Failed releasing inbox claim for %s", leftover.get("event_key"), exc_info=True)


def replay_pending_inbox_events(
    c: Any,
    *,
    app_state: rt.AppState | None = None,
    limit: int = 50,
    handle_new_order: Callable[[Any, Any], None],
    handle_new_message: Callable[[Any, Any, Any], None],
    sync_order_status: Callable[..., Any],
    record_failure: Callable[[str, str], str] | None = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
) -> int:
    """Replay durable critical FunPay events left pending due to queue saturation or shutdown."""
    target_state = app_state if app_state is not None else rt.STATE
    flush_memory_inbox_spill()
    try:
        entries = db_inbox.claim_pending_inbox_events(limit=limit)
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("Failed claiming event_inbox: %s", exc)
        return 0
    if not entries:
        return 0

    failure_fn = record_failure or (
        lambda key, err: record_inbox_failure(key, err, config_loader=config_loader)
    )
    processed = 0
    my_id = getattr(getattr(c, "account", None), "id", None)
    for idx, item in enumerate(entries):
        if not target_state.running or target_state.stop_event.is_set():
            _release_remaining_claims(entries, idx)
            break
        if _replay_single_entry(
            c,
            item,
            my_id=my_id,
            handle_new_order=handle_new_order,
            handle_new_message=handle_new_message,
            sync_order_status=sync_order_status,
            failure_fn=failure_fn,
        ):
            processed += 1
    return processed
