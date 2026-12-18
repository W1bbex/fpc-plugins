"""FunPay incoming order/message event dispatching and buyer utility commands."""

from __future__ import annotations

import collections
import hashlib
import logging
import re
import sqlite3
import threading
import time
import zlib
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple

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
from ..services.currency import normalize_currency_code
from ..services.notifications import _send_lot_match_manual_alert
from ..storage import db_inbox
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

_REFILL_UNAVAILABLE_TEXT = (
    "Рефилл недоступен для этого заказа.\n\n"
    "Возможные причины:\n"
    "услуга не поддерживает гарантию, заказ ещё выполняется или срок гарантии истёк."
)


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
    order_desc = order_.description
    order_amount = order_.amount
    order_price = order_.price
    parsed_sid = _safe_int(lot_result.get("service_id"))
    parsed_amt = _safe_int(lot_result.get("real_amount"))
    parsed_srv = _safe_int(lot_result.get("service_number"))
    service_id = parsed_sid if parsed_sid is not None else 0
    real_amount = parsed_amt if parsed_amt is not None else 0
    srv_number = parsed_srv if parsed_srv is not None else 1
    matched_lot_key = lot_result.get("lot_key")
    matched_lot_title = lot_result.get("lot_title") or order_desc

    created = _upsert_buyer_flow_order_record(
        chat_id=buyer_chat_id,
        buyer_id=buyer_id,
        buyer_username=buyer_username,
        order_id_funpay=str(order_id),
        lot_title=matched_lot_title,
        order_price=order_price,
        order_amount=order_amount,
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

    now_ts = time.time()
    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link[str(order_id)] = {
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

    order_record = get_order_data(str(order_id)) or {}
    msg_payment = _render_welcome_prompt_message(
        cfg,
        order_record,
        extra={
            "buyer_username": buyer_username,
            "lot_title": matched_lot_title,
            "orderDesc": matched_lot_title,
            "order_id_funpay": order_id,
            "order_price": order_price,
            "orderPrice": order_price,
            "order_amount": order_amount,
            "orderAmount": order_amount,
            "currency": _sale_currency(order_) or "RUB",
            "total_quantity": real_amount,
            "done_quantity": 0,
            "left_quantity": real_amount,
            "progress_percent": 0,
            "funpay_status": "open",
            "panel_status": "",
        },
    )
    if _normalize_chat_id(buyer_chat_id) is None:
        logger.info("BUYER PROMPT PENDING: missing buyer_chat_id for order=#%s", order_id)
        return
    try:
        _deliver_welcome_prompt(c, str(order_id), cfg, app_state=rt.STATE, rendered_text=msg_payment)
    except Exception as exc:
        logger.warning("Не удалось отправить приветствие покупателю по заказу #%s: %s", order_id, exc)


def _sale_timestamp(value: Any) -> Optional[int]:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        timestamp = value.timestamp() if isinstance(value, datetime) else value
        if type(timestamp) in (float, int) and 0 < timestamp <= time.time() + 86400:
            return int(timestamp)
    except (ValueError, OSError, OverflowError):
        logger.warning("Не удалось прочитать время продажи FunPay")
    return None


def _sale_currency(order: Any) -> Optional[str]:
    currency = getattr(order, "currency", None)
    if currency is None:
        return None
    return normalize_currency_code(getattr(currency, "code", None) or getattr(currency, "name", currency))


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


_EVENT_WORKER_COUNT = 4
_EVENT_SHARD_QUEUE_MAXSIZE = 512
_EVENT_CRITICAL_OVERFLOW_MAXSIZE = 512
_EVENT_ENQUEUE_TIMEOUT_SECONDS = 0.25
_EVENT_WORKERS_LOCK = threading.RLock()
_MEMORY_INBOX_SPILL_MAX = 256
_MEMORY_INBOX_SPILL_LOCK = threading.Lock()
_MEMORY_INBOX_SPILL: "collections.OrderedDict[str, Tuple[str, Dict[str, Any]]]" = collections.OrderedDict()
_NON_AUTOSMM_CACHE_MAX = 1000
_NON_AUTOSMM_CACHE_TTL = 3600
_MAX_SALES_PAGES = 10


class _ShardMailbox:
    """Thread-safe bounded shard mailbox with backpressure, drain, and post-timeout abort."""

    def __init__(self, maxsize: int, critical_overflow: int) -> None:
        self._maxsize = max(1, int(maxsize))
        self._hard_limit = self._maxsize + max(0, int(critical_overflow))
        self._cond = threading.Condition()
        self._items: Deque[Tuple[Cardinal, Any, Optional[str]]] = collections.deque()
        self._unfinished = 0
        self._closed = False
        self._draining = False
        self._aborted = False

    def qsize(self) -> int:
        with self._cond:
            return len(self._items)

    def enqueue(
        self,
        item: Tuple[Cardinal, Any, Optional[str]],
        *,
        timeout: float = 0.0,
        allow_critical_overflow: bool = False,
    ) -> str:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while len(self._items) >= self._maxsize and not self._closed and not self._aborted:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

            if self._closed or self._aborted:
                return "closed"

            if len(self._items) < self._maxsize:
                self._items.append(item)
                self._unfinished += 1
                self._cond.notify_all()
                return "ok"

            if allow_critical_overflow and len(self._items) < self._hard_limit:
                self._items.append(item)
                self._unfinished += 1
                self._cond.notify_all()
                return "overflow"

            return "full"

    def pop_next(self) -> Optional[Tuple[Cardinal, Any, Optional[str]]]:
        with self._cond:
            while True:
                if self._aborted:
                    return None
                if self._items:
                    item = self._items.popleft()
                    self._cond.notify_all()
                    return item
                if self._draining or self._closed:
                    return None
                self._cond.wait()

    def task_done(self) -> None:
        with self._cond:
            if self._unfinished > 0:
                self._unfinished -= 1
            self._cond.notify_all()

    def wait_all_done(self, deadline: float) -> bool:
        with self._cond:
            while self._unfinished > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def begin_drain(self) -> None:
        with self._cond:
            self._closed = True
            self._draining = True
            self._cond.notify_all()

    def abort_and_drain_items(self) -> List[Tuple[Cardinal, Any, Optional[str]]]:
        with self._cond:
            self._closed = True
            self._draining = True
            self._aborted = True
            items = list(self._items)
            if items:
                self._items.clear()
                self._unfinished = max(0, self._unfinished - len(items))
            self._cond.notify_all()
            return items

    def abort(self) -> int:
        return len(self.abort_and_drain_items())


_SHARD_QUEUES: List[_ShardMailbox] = []
_EVENT_WORKERS: List[threading.Thread] = []
_LINGERING_WORKERS: List[threading.Thread] = []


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
    if isinstance(e, NewOrderEvent):
        order_obj = getattr(e, "order", None)
        buyer_username = str(getattr(order_obj, "buyer_username", "") or getattr(order_obj, "buyer_name", "") or "").strip().lower()
        if buyer_username:
            return f"user:{buyer_username}"
        raw_chat_id = getattr(order_obj, "chat_id", None)
        if isinstance(raw_chat_id, int):
            return f"chat:{raw_chat_id}"
        order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
        return f"order:{order_id}" if order_id else "default"
    if OrderStatusChangedEvent is not None and isinstance(e, OrderStatusChangedEvent):
        order_obj = getattr(e, "order", None)
        buyer_username = str(getattr(order_obj, "buyer_username", "") or getattr(order_obj, "buyer_name", "") or "").strip().lower()
        if buyer_username:
            return f"user:{buyer_username}"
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


def clear_memory_inbox_spill() -> None:
    """Clear emergency in-memory inbox spill buffer (used in isolated tests)."""
    with _MEMORY_INBOX_SPILL_LOCK:
        _MEMORY_INBOX_SPILL.clear()


def _spool_inbox_event_in_memory(event_key: str, event_type: str, payload: Dict[str, Any]) -> bool:
    with _MEMORY_INBOX_SPILL_LOCK:
        if event_key in _MEMORY_INBOX_SPILL:
            return True
        if len(_MEMORY_INBOX_SPILL) >= _MEMORY_INBOX_SPILL_MAX:
            return False
        _MEMORY_INBOX_SPILL[event_key] = (event_type, dict(payload))
        return True


def _flush_memory_inbox_spill() -> int:
    with _MEMORY_INBOX_SPILL_LOCK:
        snapshot = list(_MEMORY_INBOX_SPILL.items())
    if not snapshot:
        return 0
    flushed = 0
    for key, (ev_type, ev_payload) in snapshot:
        try:
            db_inbox.enqueue_inbox_event(key, ev_type, ev_payload)
        except (sqlite3.Error, OSError) as exc:
            logger.debug("Deferred flushing memory spill %s to event_inbox: %s", key, exc)
            break
        except (ValueError, TypeError) as exc:
            logger.warning("Dropping malformed memory spill entry %s: %s", key, exc)
            with _MEMORY_INBOX_SPILL_LOCK:
                _MEMORY_INBOX_SPILL.pop(key, None)
            continue
        with _MEMORY_INBOX_SPILL_LOCK:
            _MEMORY_INBOX_SPILL.pop(key, None)
        flushed += 1
    return flushed


def _persist_inbox_event(
    event_key: str,
    event_type: str,
    payload: Dict[str, Any],
    *,
    allow_memory_spill: bool = False,
) -> Tuple[Optional[str], bool]:
    try:
        db_inbox.enqueue_inbox_event(event_key, event_type, payload)
        return event_key, False
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("Failed persisting %s to event_inbox (%s): %s", event_type, event_key, exc)
        if allow_memory_spill:
            return None, _spool_inbox_event_in_memory(event_key, event_type, payload)
        return None, False


def _notify_admin_dead_letter(event_key: str, error_text: str) -> None:
    try:
        cfg = load_config()
        notification_chat_id = cfg.get("notification_chat_id")
        if not notification_chat_id or rt.STATE.bot is None:
            return
        from ..tg.common import h, send_tg_notification

        kb = None
        try:
            from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton("📥 Очередь сбоев", callback_data="asmm:inbox_dead_letters"))
        except ImportError:
            kb = None

        clipped = str(error_text or "неизвестная ошибка")[:250]
        text = (
            "⚠️ <b>Событие перемещено в dead_letter</b>\n\n"
            f"Ключ: <code>{h(event_key)}</code>\n"
            f"Причина: <code>{h(clipped)}</code>\n\n"
            "Откройте «📁 Бэкап / файлы → 📥 Очередь сбоев», чтобы повторить или очистить событие."
        )
        send_tg_notification(notification_chat_id, text, reply_markup=kb, parse_mode="HTML")
    except Exception as exc:
        logger.warning("Failed sending dead_letter notification for %s: %s", event_key, exc)


def _record_inbox_failure(event_key: str, error_text: str) -> str:
    status = db_inbox.record_inbox_event_failure(event_key, error_text)
    if status == "dead_letter":
        _notify_admin_dead_letter(event_key, error_text)
    return status


def _shard_worker_loop(mailbox: _ShardMailbox) -> None:
    while True:
        item = mailbox.pop_next()
        if item is None:
            return
        inbox_key: Optional[str] = None
        try:
            c, e, inbox_key = item
            _dispatch_event_sync(c, e)
            if inbox_key:
                try:
                    db_inbox.mark_inbox_event_done(inbox_key)
                except (sqlite3.Error, OSError) as db_exc:
                    logger.warning("Failed removing processed inbox event %s: %s", inbox_key, db_exc)
        except Exception as exc:
            logger.exception(f"Unhandled exception in AutoSMM event worker: {exc}")
            if inbox_key:
                try:
                    _record_inbox_failure(inbox_key, str(exc))
                except (sqlite3.Error, OSError) as db_exc:
                    logger.warning("Failed recording inbox failure %s: %s", inbox_key, db_exc)
        finally:
            mailbox.task_done()


def _ensure_event_workers_locked() -> None:
    if len(_SHARD_QUEUES) == _EVENT_WORKER_COUNT and len(_EVENT_WORKERS) == _EVENT_WORKER_COUNT:
        if all(worker.is_alive() for worker in _EVENT_WORKERS):
            return
    if not _SHARD_QUEUES or len(_SHARD_QUEUES) != _EVENT_WORKER_COUNT:
        _SHARD_QUEUES[:] = [
            _ShardMailbox(_EVENT_SHARD_QUEUE_MAXSIZE, _EVENT_CRITICAL_OVERFLOW_MAXSIZE)
            for _ in range(_EVENT_WORKER_COUNT)
        ]
    rebuilt_workers: List[threading.Thread] = []
    for idx in range(_EVENT_WORKER_COUNT):
        existing = _EVENT_WORKERS[idx] if idx < len(_EVENT_WORKERS) else None
        if existing is not None and existing.is_alive():
            rebuilt_workers.append(existing)
            continue
        worker = threading.Thread(
            target=_shard_worker_loop,
            args=(_SHARD_QUEUES[idx],),
            name=f"autosmm-event-worker-{idx}",
            daemon=True,
        )
        worker.start()
        rebuilt_workers.append(worker)
    _EVENT_WORKERS[:] = rebuilt_workers


def start_event_workers() -> None:
    """Start or verify sharded background worker threads for FunPay event dispatch."""
    with _EVENT_WORKERS_LOCK:
        _ensure_event_workers_locked()


def flush_event_queue(timeout: float = 5.0) -> bool:
    """Wait up to `timeout` seconds for all currently queued FunPay events to complete."""
    with _EVENT_WORKERS_LOCK:
        mailboxes = list(_SHARD_QUEUES)
    deadline = time.monotonic() + max(0.0, float(timeout))
    for mailbox in mailboxes:
        if not mailbox.wait_all_done(deadline):
            return False
    return True


def stop_event_workers(*, drain: bool = True, timeout: float = 5.0) -> bool:
    """Stop all sharded FunPay event workers cleanly and prevent post-timeout execution."""
    with _EVENT_WORKERS_LOCK:
        mailboxes = list(_SHARD_QUEUES)
        workers = list(_EVENT_WORKERS)
        _SHARD_QUEUES.clear()
        _EVENT_WORKERS.clear()
        live_lingering = [
            worker
            for worker in _LINGERING_WORKERS
            if callable(getattr(worker, "is_alive", None)) and worker.is_alive()
        ]
        _LINGERING_WORKERS[:] = live_lingering
        wait_workers = workers + [w for w in live_lingering if w not in workers]

    if drain:
        for mailbox in mailboxes:
            mailbox.begin_drain()
    else:
        for mailbox in mailboxes:
            mailbox.abort()

    deadline = time.monotonic() + max(0.0, float(timeout))
    current = threading.current_thread()
    for worker in wait_workers:
        is_alive_fn = getattr(worker, "is_alive", None)
        if worker is current or (callable(is_alive_fn) and not is_alive_fn()):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        join_fn = getattr(worker, "join", None)
        if callable(join_fn):
            join_fn(timeout=max(0.05, remaining))

    aborted_items: List[Tuple[Cardinal, Any, Optional[str]]] = []
    for mailbox in mailboxes:
        aborted_items.extend(mailbox.abort_and_drain_items())
    total_dropped = len(aborted_items)
    if drain and aborted_items:
        for item_c, item_e, item_inbox_key in aborted_items:
            if item_inbox_key is not None:
                continue
            item_my_id = getattr(getattr(item_c, "account", None), "id", None)
            serialized_item = _serialize_critical_event(item_e) or _serialize_buyer_message_event(item_e, item_my_id)
            if serialized_item is not None:
                _persist_inbox_event(*serialized_item, allow_memory_spill=False)
    if drain:
        _flush_memory_inbox_spill()
    if total_dropped > 0:
        logger.warning(
            "Aborted %s queued FunPay event(s) during worker shutdown (drain=%s)",
            total_dropped,
            drain,
        )

    still_alive: List[threading.Thread] = []
    for worker in wait_workers:
        is_alive_fn = getattr(worker, "is_alive", None)
        if worker is not current and callable(is_alive_fn) and is_alive_fn():
            still_alive.append(worker)
    if still_alive:
        with _EVENT_WORKERS_LOCK:
            for worker in still_alive:
                if worker not in _LINGERING_WORKERS:
                    _LINGERING_WORKERS.append(worker)
    return not still_alive


def _json_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    name = getattr(value, "name", None)
    if isinstance(name, str) and name:
        return name
    return str(value)


def _new_order_payload(order: Any, order_id: str) -> Dict[str, Any]:
    return {
        "id": order_id,
        "description": str(getattr(order, "description", "") or ""),
        "amount": _json_scalar(getattr(order, "amount", None)),
        "price": _json_scalar(getattr(order, "price", None)),
        "chat_id": _json_scalar(getattr(order, "chat_id", None)),
        "buyer_id": _json_scalar(getattr(order, "buyer_id", None)),
        "buyer_username": str(getattr(order, "buyer_username", None) or getattr(order, "buyer_name", None) or ""),
        "status": _json_scalar(getattr(order, "status", None)),
        "date": _sale_timestamp(getattr(order, "date", None)),
        "currency": _sale_currency(order),
    }


def _serialize_critical_event(e: Any) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    if isinstance(e, NewOrderEvent):
        order_obj = getattr(e, "order", None)
        order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
        if not order_id:
            return None
        return f"new_order:{order_id}", "new_order", _new_order_payload(order_obj, order_id)
    if OrderStatusChangedEvent is not None and isinstance(e, OrderStatusChangedEvent):
        order_obj = getattr(e, "order", None)
        order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
        if not order_id:
            return None
        status_val = _json_scalar(getattr(order_obj, "status", None))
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
    if isinstance(e, NewMessageEvent):
        msg = getattr(e, "message", None)
        if msg is None or getattr(msg, "author_id", None) != 0 or getattr(msg, "i_am_seller", None) is False:
            return None
        msg_type = getattr(msg, "type", None)
        type_name = getattr(msg_type, "name", None) or (str(msg_type) if isinstance(msg_type, str) else None)
        if not type_name:
            return None
        msg_text = str(getattr(msg, "text", "") or "")
        msg_id = _json_scalar(getattr(msg, "id", None))
        chat_id = _json_scalar(getattr(msg, "chat_id", None))
        if msg_id not in (None, ""):
            key_suffix = str(msg_id)
        else:
            key_suffix = hashlib.sha256(f"{chat_id}:{type_name}:{msg_text}".encode("utf-8")).hexdigest()[:16]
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
    return None


def _serialize_buyer_message_event(e: Any, my_id: Any = None) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    if not isinstance(e, NewMessageEvent):
        return None
    msg = getattr(e, "message", None)
    if msg is None:
        return None
    author_id = getattr(msg, "author_id", None)
    if author_id == 0 or (my_id is not None and author_id == my_id):
        return None
    msg_text = str(getattr(msg, "text", "") or "")
    msg_id = _json_scalar(getattr(msg, "id", None))
    chat_id = _json_scalar(getattr(msg, "chat_id", None))
    author = str(getattr(msg, "author", None) or "")
    if msg_id not in (None, ""):
        key_suffix = str(msg_id)
    else:
        key_suffix = hashlib.sha256(f"{chat_id}:{author_id}:{msg_text}".encode("utf-8")).hexdigest()[:16]
    return (
        f"buyer_msg:{key_suffix}",
        "buyer_msg",
        {
            "id": msg_id,
            "text": msg_text,
            "author_id": _json_scalar(author_id),
            "author": author,
            "chat_id": chat_id,
        },
    )


def replay_pending_inbox_events(
    c: Cardinal,
    *,
    app_state: Optional[rt.AppState] = None,
    limit: int = 50,
) -> int:
    """Replay durable critical FunPay events left pending due to queue saturation or shutdown."""
    target_state = app_state if app_state is not None else rt.STATE
    _flush_memory_inbox_spill()
    try:
        entries = db_inbox.list_pending_inbox_events(limit=limit)
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("Failed listing event_inbox: %s", exc)
        return 0
    if not entries:
        return 0

    processed = 0
    my_id = getattr(getattr(c, "account", None), "id", None)
    for item in entries:
        if not target_state.running or target_state.stop_event.is_set():
            break
        event_key = item["event_key"]
        event_type = item["event_type"]
        payload = item.get("payload") or {}
        try:
            if event_type == "new_order":
                oid = str(payload.get("id") or "").strip().lstrip("#")
                if not oid or get_order_data(oid) is not None:
                    db_inbox.mark_inbox_event_done(event_key)
                    continue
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
                _handle_new_order_event(c, SimpleNamespace(order=order_ns))
                db_inbox.mark_inbox_event_done(event_key)
                processed += 1
            elif event_type == "order_status":
                order_ns = SimpleNamespace(
                    id=payload.get("id"),
                    status=payload.get("status"),
                    buyer_username=payload.get("buyer_username") or "",
                )
                _sync_funpay_status_from_order_event(
                    c,
                    SimpleNamespace(order=order_ns),
                    raise_on_transient=True,
                )
                db_inbox.mark_inbox_event_done(event_key)
                processed += 1
            elif event_type == "sys_msg":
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
                _handle_new_message_event(c, SimpleNamespace(message=msg_ns), my_id)
                db_inbox.mark_inbox_event_done(event_key)
                processed += 1
            elif event_type == "buyer_msg":
                msg_ns = SimpleNamespace(
                    id=payload.get("id"),
                    text=payload.get("text") or "",
                    author_id=payload.get("author_id"),
                    author=payload.get("author") or "",
                    chat_id=payload.get("chat_id"),
                )
                _handle_new_message_event(c, SimpleNamespace(message=msg_ns), my_id)
                db_inbox.mark_inbox_event_done(event_key)
                processed += 1
            else:
                _record_inbox_failure(event_key, f"unsupported event_type={event_type}")
        except Exception as exc:
            logger.warning("Inbox replay failed for %s: %s", event_key, exc)
            try:
                _record_inbox_failure(event_key, str(exc))
            except (sqlite3.Error, OSError):
                pass
    return processed


def _iter_sales_for_reconciliation(get_sales: Callable[..., Any], state: rt.AppState) -> Iterator[Any]:
    with state.context_lock:
        cursor = state.sales_reconcile_cursor
        generation = state.lot_mapping_generation
    seen = {cursor}
    for _ in range(_MAX_SALES_PAGES):
        if not state.running or state.stop_event.is_set():
            return
        kwargs: Dict[str, Any] = {"include_paid": True, "include_closed": False, "include_refunded": False}
        if cursor is not None:
            kwargs["start_from"] = cursor
        try:
            try:
                raw = get_sales(**kwargs)
            except TypeError:
                raw = get_sales() if cursor is None else get_sales(start_from=cursor)
        except Exception as exc:
            logger.warning("FunPay get_sales reconciliation failed: %s", exc)
            return

        if isinstance(raw, tuple) and len(raw) > 1 and isinstance(raw[1], (list, tuple)):
            raw_cursor, sales = raw[:2]
            cursor = raw_cursor.strip() if isinstance(raw_cursor, str) else None
        elif isinstance(raw, (list, tuple)):
            cursor, sales = None, raw
        else:
            logger.warning("FunPay get_sales reconciliation returned an invalid response")
            return
        yield from sales
        with state.context_lock:
            if not state.running or state.stop_event.is_set() or state.lot_mapping_generation != generation:
                return
            state.sales_reconcile_cursor = cursor if cursor and cursor not in seen else None
        if not cursor or cursor in seen:
            return
        seen.add(cursor)


def reconcile_missed_funpay_orders(
    c: Cardinal,
    *,
    app_state: Optional[rt.AppState] = None,
) -> int:
    """Reconcile open paid FunPay sales missing from SQLite (e.g., missed runner events)."""
    target_state = app_state if app_state is not None else rt.STATE
    account = getattr(c, "account", None)
    get_sales_fn = getattr(account, "get_sales", None)
    if not callable(get_sales_fn):
        return 0

    recovered = 0
    for order_obj in _iter_sales_for_reconciliation(get_sales_fn, target_state):
        if not target_state.running or target_state.stop_event.is_set():
            break
        raw_status = getattr(order_obj, "status", None)
        mapped_fp = _map_cardinal_order_status_to_funpay_status(raw_status) if raw_status is not None else None
        if mapped_fp not in (None, "open"):
            continue

        order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
        if not order_id:
            continue

        with target_state.context_lock:
            checked_at = target_state.checked_non_autosmm_order_ids.get(order_id)
            if checked_at is not None and time.monotonic() - checked_at < _NON_AUTOSMM_CACHE_TTL:
                continue
            generation = target_state.lot_mapping_generation

        if get_order_data(order_id) is not None:
            continue

        order_desc = getattr(order_obj, "description", "")
        order_amount = getattr(order_obj, "amount", 1)
        lot_result = resolve_lot_by_description(order_desc, order_amount)
        if not lot_result.get("ok") and _is_lot_match_no_match(lot_result):
            with target_state.context_lock:
                if target_state.lot_mapping_generation != generation:
                    continue
                target_state.checked_non_autosmm_order_ids.pop(order_id, None)
                if len(target_state.checked_non_autosmm_order_ids) >= _NON_AUTOSMM_CACHE_MAX:
                    oldest_key = next(iter(target_state.checked_non_autosmm_order_ids), None)
                    if oldest_key is not None:
                        target_state.checked_non_autosmm_order_ids.pop(oldest_key, None)
                target_state.checked_non_autosmm_order_ids[order_id] = time.monotonic()
            continue

        inbox_key: Optional[str] = None
        synthetic_event = SimpleNamespace(order=order_obj)
        try:
            inbox_key = f"new_order:{order_id}"
            db_inbox.enqueue_inbox_event(
                inbox_key,
                "new_order",
                _new_order_payload(order_obj, order_id),
            )
        except (sqlite3.Error, OSError, ValueError, TypeError):
            inbox_key = None

        try:
            _handle_new_order_event(c, synthetic_event)
            if inbox_key:
                try:
                    db_inbox.mark_inbox_event_done(inbox_key)
                except (sqlite3.Error, OSError):
                    pass
            recovered += 1
        except Exception as exc:
            logger.warning("Reconcile order #%s failed: %s", order_id, exc)
            if inbox_key:
                try:
                    _record_inbox_failure(inbox_key, str(exc))
                except (sqlite3.Error, OSError):
                    pass
    return recovered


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

    shard_key = _resolve_event_shard_key(e)
    with _EVENT_WORKERS_LOCK:
        if not target_state.running:
            return
        _ensure_event_workers_locked()
        shard_idx = zlib.crc32(shard_key.encode("utf-8")) % len(_SHARD_QUEUES)
        target_mailbox = _SHARD_QUEUES[shard_idx]

    outcome = target_mailbox.enqueue(
        (c, e, inbox_key),
        timeout=_EVENT_ENQUEUE_TIMEOUT_SECONDS,
        allow_critical_overflow=is_critical,
    )
    if outcome == "overflow":
        logger.warning(
            "EVENT QUEUE OVERFLOW (shard=%s, size=%s): accepted critical %s",
            shard_idx,
            target_mailbox.qsize(),
            type(e).__name__,
        )
    elif outcome == "full":
        if inbox_key:
            logger.warning(
                "EVENT QUEUE FULL (shard=%s, size=%s): deferred critical %s to event_inbox (%s)",
                shard_idx,
                target_mailbox.qsize(),
                type(e).__name__,
                inbox_key,
            )
        elif is_critical and serialized is not None:
            retry_key, spooled = _persist_inbox_event(*serialized, allow_memory_spill=True)
            if retry_key or spooled:
                logger.warning(
                    "EVENT QUEUE FULL (shard=%s, size=%s): preserved critical %s (db=%s, spill=%s)",
                    shard_idx,
                    target_mailbox.qsize(),
                    type(e).__name__,
                    bool(retry_key),
                    spooled,
                )
            else:
                logger.error(
                    "EVENT QUEUE FULL (shard=%s, size=%s): dropping %s",
                    shard_idx,
                    target_mailbox.qsize(),
                    type(e).__name__,
                )
        else:
            my_id = getattr(getattr(c, "account", None), "id", None)
            buyer_serialized = _serialize_buyer_message_event(e, my_id)
            if buyer_serialized is not None:
                b_key, spooled = _persist_inbox_event(*buyer_serialized, allow_memory_spill=True)
                if b_key or spooled:
                    logger.warning(
                        "EVENT QUEUE FULL (shard=%s, size=%s): deferred buyer message (db=%s, spill=%s)",
                        shard_idx,
                        target_mailbox.qsize(),
                        bool(b_key),
                        spooled,
                    )
                else:
                    logger.error(
                        "EVENT QUEUE FULL (shard=%s, size=%s): dropping %s",
                        shard_idx,
                        target_mailbox.qsize(),
                        type(e).__name__,
                    )
            else:
                logger.error(
                    "EVENT QUEUE FULL (shard=%s, size=%s): dropping %s",
                    shard_idx,
                    target_mailbox.qsize(),
                    type(e).__name__,
                )
    elif outcome == "closed":
        logger.debug(
            "EVENT QUEUE CLOSED (shard=%s): skipped %s during shutdown",
            shard_idx,
            type(e).__name__,
        )
