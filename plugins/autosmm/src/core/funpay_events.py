"""FunPay incoming order/message event dispatching and buyer utility commands."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

try:
    from FunPayAPI.updater.events import (
        NewMessageEvent,
        NewOrderEvent,
        OrderStatusChangedEvent,
    )
except ImportError:
    from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent

    OrderStatusChangedEvent = None

from .. import runtime as rt
from ..storage.storage import load_config
from .buyer_commands import (
    handle_buyer_cancel_command,
    handle_buyer_commands_command,
    handle_buyer_link_command,
    handle_buyer_smm_command,
)
from .buyer_flow import handle_buyer_flow_message
from .buyer_info_commands import (
    handle_buyer_check_command as _handle_buyer_check_command,
)
from .buyer_info_commands import (
    handle_buyer_refill_command as _handle_buyer_refill_command,
)
from .engine import resolve_lot_by_description
from .event_inbox_sync import (
    new_order_payload as _new_order_payload,
)
from .event_inbox_sync import (
    record_inbox_failure as _record_inbox_failure_impl,
)
from .event_inbox_sync import (
    replay_pending_inbox_events as _replay_pending_inbox_events_impl,
)
from .event_inbox_sync import (
    sale_currency as _sale_currency,
)
from .event_inbox_sync import (
    sale_timestamp as _sale_timestamp,
)
from .event_inbox_sync import (
    serialize_buyer_message_event as _serialize_buyer_message_event_impl,
)
from .event_inbox_sync import (
    serialize_critical_event as _serialize_critical_event_impl,
)
from .event_queue import (
    DEFAULT_EVENT_CRITICAL_OVERFLOW_MAXSIZE,
    DEFAULT_EVENT_ENQUEUE_TIMEOUT_SECONDS,
    DEFAULT_EVENT_SHARD_QUEUE_MAXSIZE,
    DEFAULT_EVENT_WORKER_COUNT,
    ShardMailbox,
    clear_memory_inbox_spill,
    enqueue_to_shard,
    flush_event_queue,
)
from .event_queue import (
    flush_memory_inbox_spill as _flush_memory_inbox_spill,
)
from .event_queue import (
    persist_inbox_event as _persist_inbox_event,
)
from .event_queue import (
    start_event_workers as _start_event_workers_impl,
)
from .event_queue import (
    stop_event_workers as _stop_event_workers_impl,
)
from .event_reconciliation import (
    reconcile_missed_funpay_orders as _reconcile_missed_funpay_orders_impl,
)
from .funpay_order_intake import (
    handle_new_order_event as _handle_new_order_event,
)
from .funpay_sync import (
    extract_order_id_from_system_message,
    map_cardinal_order_status_to_funpay_status,
    sync_funpay_status_from_event,
    sync_funpay_status_from_order_event,
)
from .links import normalize_incoming_text

logger = logging.getLogger("FPC.autosmm")

_EVENT_WORKER_COUNT = DEFAULT_EVENT_WORKER_COUNT
_EVENT_SHARD_QUEUE_MAXSIZE = DEFAULT_EVENT_SHARD_QUEUE_MAXSIZE
_EVENT_CRITICAL_OVERFLOW_MAXSIZE = DEFAULT_EVENT_CRITICAL_OVERFLOW_MAXSIZE
_EVENT_ENQUEUE_TIMEOUT_SECONDS = DEFAULT_EVENT_ENQUEUE_TIMEOUT_SECONDS
_WORKER_CALLBACKS: dict[str, Callable[[Any, str, str], None] | None] = {"dead_letter_notify_fn": None}

__all__ = [
    "_EVENT_CRITICAL_OVERFLOW_MAXSIZE",
    "_EVENT_ENQUEUE_TIMEOUT_SECONDS",
    "_EVENT_SHARD_QUEUE_MAXSIZE",
    "_EVENT_WORKER_COUNT",
    "ShardMailbox",
    "_flush_memory_inbox_spill",
    "_new_order_payload",
    "_persist_inbox_event",
    "_sale_currency",
    "_sale_timestamp",
    "auto_smm_handler",
    "clear_memory_inbox_spill",
    "flush_event_queue",
    "reconcile_missed_funpay_orders",
    "replay_pending_inbox_events",
    "start_event_workers",
    "stop_event_workers",
]


def _handle_new_message_event(c: Cardinal, e: NewMessageEvent, my_id: Any) -> None:
    if e.message.author_id == my_id:
        return

    msg_text = normalize_incoming_text(e.message.text or "")
    msg_author_id = e.message.author_id
    msg_chat_id = e.message.chat_id
    logger.info(f"New message from {e.message.author}: {msg_text}")

    if msg_author_id == 0:
        sync_funpay_status_from_event(c, e.message)
        return

    for handler in (
        handle_buyer_commands_command,
        handle_buyer_smm_command,
        handle_buyer_link_command,
        handle_buyer_cancel_command,
        _handle_buyer_check_command,
        _handle_buyer_refill_command,
        handle_buyer_flow_message,
    ):
        if handler(c, msg_text, msg_author_id, msg_chat_id):
            return


def _is_supported_event(e: Any) -> bool:
    if isinstance(e, (NewMessageEvent, NewOrderEvent)):
        return True
    return OrderStatusChangedEvent is not None and isinstance(e, OrderStatusChangedEvent)


def _is_critical_event(e: Any) -> bool:
    if isinstance(e, NewOrderEvent):
        return True
    if OrderStatusChangedEvent is not None and isinstance(e, OrderStatusChangedEvent):
        return True
    if isinstance(e, NewMessageEvent):
        msg = getattr(e, "message", None)
        return getattr(msg, "author_id", None) == 0
    return False


def _resolve_event_shard_key(e: Any) -> str:
    if isinstance(e, NewMessageEvent):
        msg = getattr(e, "message", None)
        author = str(getattr(msg, "author", "") or "").strip().lower()
        author_id = getattr(msg, "author_id", None)
        if author and author_id != 0 and author != "funpay":
            return f"user:{author}"
        chat_id = getattr(msg, "chat_id", None)
        if chat_id is not None:
            return f"chat:{chat_id}"
        order_id = extract_order_id_from_system_message(str(getattr(msg, "text", "") or ""))
        if order_id:
            return f"order:{order_id}"
        return "default"
    if isinstance(e, NewOrderEvent) or (OrderStatusChangedEvent is not None and isinstance(e, OrderStatusChangedEvent)):
        order_obj = getattr(e, "order", None)
        buyer_username = str(getattr(order_obj, "buyer_username", "") or getattr(order_obj, "buyer_name", "") or "").strip().lower()
        if buyer_username:
            return f"user:{buyer_username}"
        if isinstance(e, NewOrderEvent):
            raw_chat_id = getattr(order_obj, "chat_id", None)
            if isinstance(raw_chat_id, int):
                return f"chat:{raw_chat_id}"
        order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
        return f"order:{order_id}" if order_id else "default"
    return "default"


def _dispatch_event_sync(c: Cardinal, e: Any) -> None:
    if isinstance(e, NewMessageEvent):
        my_id = getattr(getattr(c, "account", None), "id", None)
        _handle_new_message_event(c, e, my_id)
    elif isinstance(e, NewOrderEvent):
        _handle_new_order_event(c, e)
    elif OrderStatusChangedEvent is not None and isinstance(e, OrderStatusChangedEvent):
        sync_funpay_status_from_order_event(c, e, raise_on_transient=True)


def _serialize_critical_event(e: Any) -> tuple[str, str, dict[str, Any]] | None:
    return _serialize_critical_event_impl(
        e,
        new_order_cls=NewOrderEvent,
        order_status_cls=OrderStatusChangedEvent,
        new_message_cls=NewMessageEvent,
    )


def _serialize_buyer_message_event(e: Any, my_id: Any = None) -> tuple[str, str, dict[str, Any]] | None:
    return _serialize_buyer_message_event_impl(e, my_id, new_message_cls=NewMessageEvent)


def _record_inbox_failure(
    event_key: str,
    error_text: str,
    *,
    notify_fn: Callable[[Any, str, str], None] | None = None,
) -> str:
    return _record_inbox_failure_impl(event_key, error_text, config_loader=load_config, notify_fn=notify_fn)


def _worker_dispatch(c: Cardinal, e: Any) -> None:
    _dispatch_event_sync(c, e)


def _worker_record_failure(event_key: str, error_text: str) -> str:
    return _record_inbox_failure(event_key, error_text, notify_fn=_WORKER_CALLBACKS["dead_letter_notify_fn"])


def _persist_aborted_items(aborted_items: list[tuple[Any, Any, str | None]]) -> None:
    for item_c, item_e, item_inbox_key in aborted_items:
        if item_inbox_key is not None:
            continue
        item_my_id = getattr(getattr(item_c, "account", None), "id", None)
        serialized_item = _serialize_critical_event(item_e) or _serialize_buyer_message_event(item_e, item_my_id)
        if serialized_item is not None:
            _persist_inbox_event(*serialized_item, allow_memory_spill=False)


def start_event_workers(
    *,
    dead_letter_notify_fn: Callable[[Any, str, str], None] | None = None,
) -> None:
    """Start or verify sharded background worker threads for FunPay event dispatch."""
    if dead_letter_notify_fn is not None:
        _WORKER_CALLBACKS["dead_letter_notify_fn"] = dead_letter_notify_fn
    cached_notify_fn = _WORKER_CALLBACKS["dead_letter_notify_fn"]

    def _record_failure(event_key: str, error_text: str) -> str:
        return _record_inbox_failure(event_key, error_text, notify_fn=cached_notify_fn)

    _start_event_workers_impl(
        worker_count=_EVENT_WORKER_COUNT,
        queue_maxsize=_EVENT_SHARD_QUEUE_MAXSIZE,
        critical_overflow=_EVENT_CRITICAL_OVERFLOW_MAXSIZE,
        dispatch_fn=_worker_dispatch,
        record_failure_fn=_record_failure if cached_notify_fn is not None else _worker_record_failure,
    )


def stop_event_workers(*, drain: bool = True, timeout: float = 5.0) -> bool:
    """Stop all sharded FunPay event workers cleanly and prevent post-timeout execution."""
    return _stop_event_workers_impl(
        drain=drain,
        timeout=timeout,
        on_aborted_items=_persist_aborted_items if drain else None,
    )


def replay_pending_inbox_events(
    c: Cardinal,
    *,
    app_state: rt.AppState | None = None,
    limit: int = 50,
    dead_letter_notify_fn: Callable[[Any, str, str], None] | None = None,
) -> int:
    """Replay durable critical FunPay events left pending due to queue saturation or shutdown."""
    def _record_failure(event_key: str, error_text: str) -> str:
        return _record_inbox_failure(event_key, error_text, notify_fn=dead_letter_notify_fn)

    return _replay_pending_inbox_events_impl(
        c,
        app_state=app_state,
        limit=limit,
        handle_new_order=_handle_new_order_event,
        handle_new_message=_handle_new_message_event,
        sync_order_status=sync_funpay_status_from_order_event,
        record_failure=_record_failure if dead_letter_notify_fn is not None else _record_inbox_failure,
        config_loader=load_config,
    )


def reconcile_missed_funpay_orders(
    c: Cardinal,
    *,
    app_state: rt.AppState | None = None,
    dead_letter_notify_fn: Callable[[Any, str, str], None] | None = None,
) -> int:
    """Reconcile open paid FunPay sales missing from SQLite (e.g., missed runner events)."""
    def _record_failure(event_key: str, error_text: str) -> str:
        return _record_inbox_failure(event_key, error_text, notify_fn=dead_letter_notify_fn)

    return _reconcile_missed_funpay_orders_impl(
        c,
        app_state=app_state,
        map_status_fn=map_cardinal_order_status_to_funpay_status,
        resolve_lot=resolve_lot_by_description,
        handle_new_order=_handle_new_order_event,
        record_failure=_record_failure if dead_letter_notify_fn is not None else _record_inbox_failure,
        config_loader=load_config,
    )


def _handle_full_queue_event(
    c: Cardinal,
    e: Any,
    shard_idx: int | None,
    qsize: int,
    *,
    is_critical: bool,
    inbox_key: str | None,
    serialized: tuple[str, str, dict[str, Any]] | None,
) -> None:
    if inbox_key:
        logger.warning(
            "EVENT QUEUE FULL (shard=%s, size=%s): deferred critical %s to event_inbox (%s)",
            shard_idx,
            qsize,
            type(e).__name__,
            inbox_key,
        )
        return
    fallback_serialized = (
        serialized
        if (is_critical and serialized is not None)
        else _serialize_buyer_message_event(e, getattr(getattr(c, "account", None), "id", None))
    )
    if fallback_serialized is not None:
        persisted_key, spooled = _persist_inbox_event(*fallback_serialized, allow_memory_spill=True)
        if persisted_key or spooled:
            label = "critical " + type(e).__name__ if is_critical else "buyer message"
            logger.warning(
                "EVENT QUEUE FULL (shard=%s, size=%s): preserved %s (db=%s, spill=%s)",
                shard_idx,
                qsize,
                label,
                bool(persisted_key),
                spooled,
            )
            return
    logger.error("EVENT QUEUE FULL (shard=%s, size=%s): dropping %s", shard_idx, qsize, type(e).__name__)


def auto_smm_handler(
    c: Cardinal,
    e: Any,
    *args: Any,
    app_state: rt.AppState | None = None,
) -> None:
    """Enqueue FunPay NewMessageEvent, NewOrderEvent, and OrderStatusChangedEvent without blocking Runner."""
    del args
    target_state = app_state if app_state is not None else rt.STATE
    if not target_state.running or not _is_supported_event(e):
        return

    inbox_key: str | None = None
    serialized: tuple[str, str, dict[str, Any]] | None = None
    is_critical = _is_critical_event(e)
    if is_critical:
        serialized = _serialize_critical_event(e)
        if serialized is not None:
            inbox_key, _ = _persist_inbox_event(*serialized, allow_memory_spill=False)

    shard_idx, outcome, qsize = enqueue_to_shard(
        _resolve_event_shard_key(e),
        (c, e, inbox_key),
        worker_count=_EVENT_WORKER_COUNT,
        queue_maxsize=_EVENT_SHARD_QUEUE_MAXSIZE,
        critical_overflow=_EVENT_CRITICAL_OVERFLOW_MAXSIZE,
        timeout=_EVENT_ENQUEUE_TIMEOUT_SECONDS,
        allow_critical_overflow=is_critical,
        dispatch_fn=_worker_dispatch,
        record_failure_fn=_worker_record_failure,
        is_running_fn=lambda: target_state.running,
    )
    if outcome == "overflow":
        logger.warning(
            "EVENT QUEUE OVERFLOW (shard=%s, size=%s): accepted critical %s",
            shard_idx,
            qsize,
            type(e).__name__,
        )
    elif outcome == "full":
        _handle_full_queue_event(
            c,
            e,
            shard_idx,
            qsize,
            is_critical=is_critical,
            inbox_key=inbox_key,
            serialized=serialized,
        )
    elif outcome == "closed":
        logger.debug("EVENT QUEUE CLOSED (shard=%s): skipped %s during shutdown", shard_idx, type(e).__name__)
