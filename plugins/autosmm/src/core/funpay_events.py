"""FunPay incoming order/message event dispatching and buyer utility commands."""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from cardinal import Cardinal

try:
    from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent, OrderStatusChangedEvent
except ImportError:
    from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent

    OrderStatusChangedEvent = None

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_chat_id as _normalize_chat_id
from ..models import safe_int as _safe_int
from ..runtime import now_str as _now_str
from ..services.notifications import _send_lot_match_manual_alert
from ..storage.storage import get_order_data, load_config, update_order_fields
from .buyer_commands import (
    _handle_buyer_cancel_command,
    _handle_buyer_commands_command,
    _handle_buyer_link_command,
    _handle_buyer_smm_command,
)
from .buyer_delivery import _deliver_welcome_prompt, _resolve_buyer_chat_target
from .buyer_flow import _handle_buyer_flow_message
from .buyer_messages import (
    BUYER_LOT_MATCH_MANUAL_TEXT,
    BUYER_LOT_MATCH_MANUAL_UNNOTIFIED_TEXT,
    ORDER_NOT_FOUND_TEXT,
    _format_buyer_lot_title,
    _format_buyer_progress,
    _human_panel_status,
    _render_welcome_prompt_message,
    _send_buyer_message,
)
from .buyer_state import (
    _buyer_can_access_order,
    _upsert_buyer_flow_order_record,
)
from .engine import (
    BUYER_STATE_FAILED,
    BUYER_STATE_WAITING_CONFIRM,
    BUYER_STATE_WAITING_LINK,
    _get_buyer_flow_state,
    _get_panel_order_id,
    _is_lot_match_ambiguous,
    _is_lot_match_no_match,
    resolve_lot_by_description,
)
from .event_inbox_sync import (
    new_order_payload as _new_order_payload,
)
from .event_inbox_sync import (
    notify_admin_dead_letter as _notify_admin_dead_letter_impl,
)
from .event_inbox_sync import (
    reconcile_missed_funpay_orders as _reconcile_missed_funpay_orders_impl,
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
    _ShardMailbox,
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
from .funpay_sync import (
    _apply_refund_gate,
    _map_cardinal_order_status_to_funpay_status,
    _sync_funpay_status_from_event,
    _sync_funpay_status_from_order_event,
)
from .links import normalize_incoming_text
from .orders import _apply_status_result, _find_order_by_any_order_ref, _next_order_status_seq
from .panel_api import (
    _extract_service_credentials,
    _fetch_single_order_status,
)
from .panel_errors import (
    _sanitize_secret_text,
    _validate_api_key_for_action,
)
from .panel_http import _panel_api_json

logger = logging.getLogger("FPC.autosmm")

_EVENT_WORKER_COUNT = DEFAULT_EVENT_WORKER_COUNT
_EVENT_SHARD_QUEUE_MAXSIZE = DEFAULT_EVENT_SHARD_QUEUE_MAXSIZE
_EVENT_CRITICAL_OVERFLOW_MAXSIZE = DEFAULT_EVENT_CRITICAL_OVERFLOW_MAXSIZE
_EVENT_ENQUEUE_TIMEOUT_SECONDS = DEFAULT_EVENT_ENQUEUE_TIMEOUT_SECONDS

_REFILL_UNAVAILABLE_TEXT = (
    "Рефилл недоступен для этого заказа.\n\n"
    "Возможные причины:\n"
    "услуга не поддерживает гарантию, заказ ещё выполняется или срок гарантии истёк."
)

__all__ = [
    "_EVENT_CRITICAL_OVERFLOW_MAXSIZE",
    "_EVENT_ENQUEUE_TIMEOUT_SECONDS",
    "_EVENT_SHARD_QUEUE_MAXSIZE",
    "_EVENT_WORKER_COUNT",
    "_ShardMailbox",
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


def _resolve_buyer_command_order(
    c: Cardinal,
    raw_ref: str,
    msg_author_id: Any,
    msg_chat_id: int,
) -> Optional[Dict[str, Any]]:
    found = _find_order_by_any_order_ref(
        raw_ref,
        buyer_id=msg_author_id,
        buyer_chat_id=msg_chat_id,
        access_checker=_buyer_can_access_order,
    )
    if not found or not _buyer_can_access_order(found, msg_author_id, msg_chat_id):
        c.send_message(msg_chat_id, ORDER_NOT_FOUND_TEXT)
        return None
    return found


def _handle_buyer_check_command(
    c: Cardinal,
    msg_text: str,
    msg_author_id: Any,
    msg_chat_id: int,
) -> bool:
    match = re.match(r"^чек\s+(.+?)\s*$", msg_text, re.IGNORECASE)
    if not match:
        return False

    found = _resolve_buyer_command_order(c, match.group(1).strip(), msg_author_id, msg_chat_id)
    if not found:
        return True

    if _is_order_refundedish(found):
        progress_text = _format_buyer_progress(found)
        c.send_message(
            msg_chat_id,
            f"📦 {_format_buyer_lot_title(found)}\n\nСтатус: недоступен после возврата\nПрогресс: {progress_text}",
        )
        return True

    panel_order_id = _get_panel_order_id(found)
    if panel_order_id is None:
        state = _get_buyer_flow_state(found)
        if state == BUYER_STATE_WAITING_CONFIRM:
            c.send_message(msg_chat_id, "Ссылка ожидает подтверждения. Напишите + или -.")
        elif state == BUYER_STATE_FAILED:
            c.send_message(msg_chat_id, "Заказ передан на ручную проверку. Пожалуйста, дождитесь ответа продавца.")
        else:
            c.send_message(msg_chat_id, "Заказ ещё не запущен. Отправьте ссылку для запуска.")
        return True

    parsed_service_number = _safe_int(found.get("service_number"))
    service_number = parsed_service_number if (parsed_service_number is not None and parsed_service_number > 0) else 1
    req_seq = _next_order_status_seq()
    result = _fetch_single_order_status(service_number, panel_order_id)
    order_id_funpay = str(found.get("order_id") or found.get("order_id_funpay") or "")
    if result.get("ok"):
        _apply_status_result(c, found, result, request_seq=req_seq)
        found = get_order_data(order_id_funpay) or found
        status_text = _human_panel_status(found)
        quantity_text = _format_buyer_progress(found)
        c.send_message(
            msg_chat_id,
            f"📦 {_format_buyer_lot_title(found)}\n\nСтатус: {status_text}\nПрогресс: {quantity_text}\n\n"
            f"Пожалуйста, не злоупотребляйте командой.\nМы уведомим вас, когда заказ будет завершён.",
        )
        return True

    if order_id_funpay:
        update_order_fields(
            order_id_funpay,
            status_last_error=result.get("error") or "status_error",
            status_last_checked_at=_now_str(),
            updated_at=_now_str(),
        )
    c.send_message(msg_chat_id, "Не удалось проверить статус. Попробуйте позже или напишите продавцу.")
    return True


def _handle_buyer_refill_command(
    c: Cardinal,
    msg_text: str,
    msg_author_id: Any,
    msg_chat_id: int,
) -> bool:
    match = re.match(r"^рефилл\s+(.+?)\s*$", msg_text, re.IGNORECASE)
    if not match:
        return False

    found = _resolve_buyer_command_order(c, match.group(1).strip(), msg_author_id, msg_chat_id)
    if not found:
        return True
    if _apply_refund_gate(
        c,
        found,
        notify_chat_id=msg_chat_id,
        force_check=True,
        block_on_error=True,
    ):
        return True

    panel_order_id = _get_panel_order_id(found)
    if panel_order_id is None:
        c.send_message(msg_chat_id, "Заказ ещё не запущен. Рефилл будет доступен только после запуска заказа.")
        return True

    service_number = _safe_int(found.get("service_number"))
    if service_number is None:
        c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
        return True

    cfg = load_config()
    api_url, api_key, config_err = _extract_service_credentials(cfg, service_number)
    if config_err or not api_url or _validate_api_key_for_action(service_number, "refill", api_key):
        c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
        return True

    try:
        _rr, rdata, _raw_text, invalid_json = _panel_api_json(
            api_url,
            {"key": api_key, "action": "refill", "order": panel_order_id},
            timeout=15,
        )
        if invalid_json or not isinstance(rdata, dict):
            raise ValueError("панель не вернула JSON рефилла")
        refill_id = rdata.get("refill")
        status_value = rdata.get("status", 0)
        has_error = bool(rdata.get("error")) or isinstance(refill_id, dict)
        refill_ok = (not has_error) and (
            (refill_id not in (None, "", 0, "0", False))
            or str(status_value).lower() in ("1", "true", "success")
        )
        if refill_ok:
            c.send_message(
                msg_chat_id,
                f"🔄 Рефилл запрошен.\n\nID заказа в сервисе: {panel_order_id}\n\n"
                f"Если услуга поддерживает гарантию, панель обработает запрос автоматически.",
            )
        else:
            c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
    except Exception as exc:
        safe_err = _sanitize_secret_text(exc, api_key)
        logger.warning(f"Ошибка рефилла для заказа panel={panel_order_id}: {safe_err}")
        c.send_message(msg_chat_id, "Не удалось запросить рефилл. Попробуйте позже или напишите продавцу.")
    return True


def _handle_new_message_event(c: Cardinal, e: NewMessageEvent, my_id: Any) -> None:
    if e.message.author_id == my_id:
        return

    msg_text = normalize_incoming_text(e.message.text or "")
    msg_author_id = e.message.author_id
    msg_chat_id = e.message.chat_id
    logger.info(f"Новое сообщение от {e.message.author}: {msg_text}")

    if msg_author_id == 0:
        _sync_funpay_status_from_event(c, e.message)
        return

    for handler in (
        _handle_buyer_commands_command,
        _handle_buyer_smm_command,
        _handle_buyer_link_command,
        _handle_buyer_cancel_command,
        _handle_buyer_check_command,
        _handle_buyer_refill_command,
        _handle_buyer_flow_message,
    ):
        if handler(c, msg_text, msg_author_id, msg_chat_id):
            return


def _handle_unmatched_order(
    c: Cardinal,
    order_id: Any,
    order_desc: str,
    order_price: Any,
    order_amount: Any,
    buyer_chat_id: int,
    buyer_id: Any,
    buyer_username: Any,
    lot_result: dict,
    *,
    sale_created_at: Optional[int] = None,
    sale_currency: Optional[str] = None,
) -> None:
    if _is_lot_match_no_match(lot_result):
        logger.info(
            "AUTO SMM SKIP NON-AUTOSMM ORDER: order=%s, description=%r",
            order_id,
            str(order_desc or "")[:300],
        )
        return

    error_code = str(lot_result.get("error") or "no_match")
    stop_reason = "lot_match_ambiguous" if _is_lot_match_ambiguous(lot_result) else "lot_match_failed"
    if get_order_data(str(order_id)) is not None:
        logger.info("DUPLICATE UNMATCHED NEW_ORDER SKIPPED: order=%s", order_id)
        return
    logger.warning("LOT MATCH MANUAL CHECK: order=%s, error=%s", order_id, error_code)
    created = _upsert_buyer_flow_order_record(
        chat_id=buyer_chat_id,
        buyer_id=buyer_id,
        buyer_username=buyer_username,
        order_id_funpay=str(order_id),
        lot_title=str(order_desc or "SMM-заказ"),
        order_price=order_price,
        order_amount=order_amount,
        service_id=0,
        real_amount=0,
        service_number=0,
        funpay_status="open",
        state=BUYER_STATE_FAILED,
        saved_link=None,
        sale_created_at=sale_created_at,
        sale_currency=sale_currency,
        create_only=True,
    )
    if created is False:
        logger.info("DUPLICATE UNMATCHED NEW_ORDER SKIPPED ON UPSERT: order=%s", order_id)
        return
    update_order_fields(
        str(order_id),
        status="unknown",
        buyer_flow_state=BUYER_STATE_FAILED,
        status_stop_reason=stop_reason,
        updated_at=_now_str(),
    )
    seller_notified = bool(_send_lot_match_manual_alert(order_id, order_desc, lot_result))
    if _normalize_chat_id(buyer_chat_id) is not None:
        _send_buyer_message(
            c,
            buyer_chat_id,
            BUYER_LOT_MATCH_MANUAL_TEXT if seller_notified else BUYER_LOT_MATCH_MANUAL_UNNOTIFIED_TEXT,
        )
    else:
        logger.warning("UNMATCHED ORDER BUYER MESSAGE SKIPPED: missing buyer_chat_id for order=#%s", order_id)


def _build_waiting_link_entry(
    *,
    order_id: Any,
    buyer_id: Any,
    buyer_chat_id: int,
    buyer_username: str,
    service_id: int,
    real_amount: int,
    order_price: Any,
    srv_number: int,
    matched_lot_key: Any,
    matched_lot_title: Any,
) -> Dict[str, Any]:
    now_ts = time.time()
    return {
        "buyer_id": buyer_id,
        "chat_id": buyer_chat_id,
        "buyer_username": buyer_username,
        "service_id": service_id,
        "real_amount": real_amount,
        "order_id_funpay": str(order_id),
        "price": order_price,
        "service_number": srv_number,
        "lot_key": matched_lot_key,
        "lot_title": matched_lot_title,
        "state": BUYER_STATE_WAITING_LINK,
        "step": "await_link",
        "created_ts": now_ts,
        "updated_ts": now_ts,
    }


def _build_welcome_extra(
    order_: Any,
    *,
    buyer_username: str,
    matched_lot_title: Any,
    real_amount: int,
) -> Dict[str, Any]:
    return {
        "buyer_username": buyer_username,
        "lot_title": matched_lot_title,
        "orderDesc": matched_lot_title,
        "order_id_funpay": order_.id,
        "order_price": order_.price,
        "orderPrice": order_.price,
        "order_amount": order_.amount,
        "orderAmount": order_.amount,
        "currency": _sale_currency(order_) or "RUB",
        "total_quantity": real_amount,
        "done_quantity": 0,
        "left_quantity": real_amount,
        "progress_percent": 0,
        "funpay_status": "open",
        "panel_status": "",
    }


def _persist_and_notify_matched_order(
    c: Cardinal,
    cfg: Dict[str, Any],
    order_: Any,
    buyer_chat_id: int,
    buyer_id: Any,
    buyer_username: str,
    lot_result: Dict[str, Any],
) -> None:
    order_id = order_.id
    existing_order = get_order_data(str(order_id))
    if existing_order is not None:
        logger.info(
            "DUPLICATE NEW_ORDER EVENT SKIPPED: order=#%s already exists (state=%s, funpay_status=%s)",
            order_id,
            existing_order.get("buyer_flow_state"),
            existing_order.get("funpay_status"),
        )
        return
    parsed_sid = _safe_int(lot_result.get("service_id"))
    parsed_amt = _safe_int(lot_result.get("real_amount"))
    parsed_srv = _safe_int(lot_result.get("service_number"))
    service_id = parsed_sid if parsed_sid is not None else 0
    real_amount = parsed_amt if parsed_amt is not None else 0
    srv_number = parsed_srv if parsed_srv is not None else 1
    matched_lot_key = lot_result.get("lot_key")
    matched_lot_title = lot_result.get("lot_title") or order_.description

    created = _upsert_buyer_flow_order_record(
        chat_id=buyer_chat_id,
        buyer_id=buyer_id,
        buyer_username=buyer_username,
        order_id_funpay=str(order_id),
        lot_title=matched_lot_title,
        order_price=order_.price,
        order_amount=order_.amount,
        service_id=service_id,
        real_amount=real_amount,
        service_number=srv_number,
        lot_key=matched_lot_key,
        funpay_status="open",
        state=BUYER_STATE_WAITING_LINK,
        sale_created_at=_sale_timestamp(getattr(order_, "date", None)),
        sale_currency=_sale_currency(order_),
        welcome_prompt_pending=True,
        create_only=True,
    )
    if created is False:
        logger.info("DUPLICATE NEW_ORDER EVENT SKIPPED ON UPSERT: order=#%s", order_id)
        return

    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link[str(order_id)] = _build_waiting_link_entry(
            order_id=order_id,
            buyer_id=buyer_id,
            buyer_chat_id=buyer_chat_id,
            buyer_username=buyer_username,
            service_id=service_id,
            real_amount=real_amount,
            order_price=order_.price,
            srv_number=srv_number,
            matched_lot_key=matched_lot_key,
            matched_lot_title=matched_lot_title,
        )

    order_record = get_order_data(str(order_id)) or {}
    msg_payment = _render_welcome_prompt_message(
        cfg,
        order_record,
        extra=_build_welcome_extra(
            order_,
            buyer_username=buyer_username,
            matched_lot_title=matched_lot_title,
            real_amount=real_amount,
        ),
    )
    if _normalize_chat_id(buyer_chat_id) is None:
        logger.info("BUYER PROMPT PENDING: missing buyer_chat_id for order=#%s", order_id)
        return
    try:
        _deliver_welcome_prompt(c, str(order_id), cfg, app_state=rt.STATE, rendered_text=msg_payment)
    except Exception as exc:
        logger.warning("Не удалось отправить приветствие покупателю по заказу #%s: %s", order_id, exc)


def _handle_new_order_event(c: Cardinal, e: NewOrderEvent) -> None:
    order_ = e.order
    raw_status = getattr(order_, "status", None)
    if _map_cardinal_order_status_to_funpay_status(raw_status) not in (None, "open"):
        return
    order_id = order_.id
    order_desc = order_.description
    order_amount = order_.amount
    order_price = order_.price
    logger.info(f"Новый заказ #{order_id}: {order_desc}, x{order_amount}")

    # Match the lot before any FunPay API calls so non-AutoSMM orders trigger zero HTTP requests.
    lot_result = resolve_lot_by_description(order_desc, order_amount)
    if not lot_result.get("ok"):
        if _is_lot_match_no_match(lot_result):
            logger.info(
                "AUTO SMM SKIP NON-AUTOSMM ORDER: order=%s, description=%r",
                order_id,
                str(order_desc or "")[:300],
            )
            return
        buyer_chat_id, buyer_id, buyer_username = _resolve_buyer_chat_target(c, order_)
        _handle_unmatched_order(
            c, order_id, order_desc, order_price, order_amount, buyer_chat_id, buyer_id, buyer_username, lot_result,
            sale_created_at=_sale_timestamp(getattr(order_, "date", None)), sale_currency=_sale_currency(order_),
        )
        return

    cfg = load_config()
    buyer_chat_id, buyer_id, buyer_username = _resolve_buyer_chat_target(c, order_)
    _persist_and_notify_matched_order(c, cfg, order_, buyer_chat_id, buyer_id, buyer_username, lot_result)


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
        _sync_funpay_status_from_order_event(c, e, raise_on_transient=True)


def _serialize_critical_event(e: Any) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    return _serialize_critical_event_impl(
        e,
        new_order_cls=NewOrderEvent,
        order_status_cls=OrderStatusChangedEvent,
        new_message_cls=NewMessageEvent,
    )


def _serialize_buyer_message_event(e: Any, my_id: Any = None) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    return _serialize_buyer_message_event_impl(e, my_id, new_message_cls=NewMessageEvent)


def _notify_admin_dead_letter(
    event_key: str,
    error_text: str,
    *,
    notify_fn: Optional[Callable[[Any, str, str], None]] = None,
) -> None:
    _notify_admin_dead_letter_impl(event_key, error_text, config_loader=load_config, notify_fn=notify_fn)


def _record_inbox_failure(
    event_key: str,
    error_text: str,
    *,
    notify_fn: Optional[Callable[[Any, str, str], None]] = None,
) -> str:
    return _record_inbox_failure_impl(event_key, error_text, config_loader=load_config, notify_fn=notify_fn)


def _worker_dispatch(c: Cardinal, e: Any) -> None:
    _dispatch_event_sync(c, e)


def _worker_record_failure(event_key: str, error_text: str) -> str:
    return _record_inbox_failure(event_key, error_text)


def _persist_aborted_items(aborted_items: List[Tuple[Any, Any, Optional[str]]]) -> None:
    for item_c, item_e, item_inbox_key in aborted_items:
        if item_inbox_key is not None:
            continue
        item_my_id = getattr(getattr(item_c, "account", None), "id", None)
        serialized_item = _serialize_critical_event(item_e) or _serialize_buyer_message_event(item_e, item_my_id)
        if serialized_item is not None:
            _persist_inbox_event(*serialized_item, allow_memory_spill=False)


def start_event_workers(
    *,
    dead_letter_notify_fn: Optional[Callable[[Any, str, str], None]] = None,
) -> None:
    """Start or verify sharded background worker threads for FunPay event dispatch."""
    def _record_failure(event_key: str, error_text: str) -> str:
        return _record_inbox_failure(event_key, error_text, notify_fn=dead_letter_notify_fn)

    _start_event_workers_impl(
        worker_count=_EVENT_WORKER_COUNT,
        queue_maxsize=_EVENT_SHARD_QUEUE_MAXSIZE,
        critical_overflow=_EVENT_CRITICAL_OVERFLOW_MAXSIZE,
        dispatch_fn=_worker_dispatch,
        record_failure_fn=_record_failure if dead_letter_notify_fn is not None else _worker_record_failure,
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
    app_state: Optional[rt.AppState] = None,
    limit: int = 50,
    dead_letter_notify_fn: Optional[Callable[[Any, str, str], None]] = None,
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
        sync_order_status=_sync_funpay_status_from_order_event,
        record_failure=_record_failure if dead_letter_notify_fn is not None else _record_inbox_failure,
        config_loader=load_config,
    )


def reconcile_missed_funpay_orders(
    c: Cardinal,
    *,
    app_state: Optional[rt.AppState] = None,
    dead_letter_notify_fn: Optional[Callable[[Any, str, str], None]] = None,
) -> int:
    """Reconcile open paid FunPay sales missing from SQLite (e.g., missed runner events)."""
    def _record_failure(event_key: str, error_text: str) -> str:
        return _record_inbox_failure(event_key, error_text, notify_fn=dead_letter_notify_fn)

    return _reconcile_missed_funpay_orders_impl(
        c,
        app_state=app_state,
        map_status_fn=_map_cardinal_order_status_to_funpay_status,
        resolve_lot=resolve_lot_by_description,
        handle_new_order=_handle_new_order_event,
        record_failure=_record_failure if dead_letter_notify_fn is not None else _record_inbox_failure,
        config_loader=load_config,
    )


def _handle_full_queue_event(
    c: Cardinal,
    e: Any,
    shard_idx: Optional[int],
    qsize: int,
    *,
    is_critical: bool,
    inbox_key: Optional[str],
    serialized: Optional[Tuple[str, str, Dict[str, Any]]],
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
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Enqueue FunPay NewMessageEvent, NewOrderEvent, and OrderStatusChangedEvent without blocking Runner."""
    del args
    target_state = app_state if app_state is not None else rt.STATE
    if not target_state.running or not _is_supported_event(e):
        return

    inbox_key: Optional[str] = None
    serialized: Optional[Tuple[str, str, Dict[str, Any]]] = None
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
