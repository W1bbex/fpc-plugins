"""Buyer check and refill command handlers for incoming FunPay chat messages."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from ..models import is_order_refundedish as _is_order_refundedish
from ..models import resolve_panel_order_id
from ..models import safe_int as _safe_int
from ..runtime import now_str as _now_str
from ..storage.storage import get_order_data, load_config, update_order_fields
from .buyer_messages import (
    ORDER_NOT_FOUND_TEXT,
    format_buyer_lot_title,
    format_buyer_progress,
    human_panel_status,
)
from .buyer_state import buyer_can_access_order
from .engine import (
    BUYER_STATE_FAILED,
    BUYER_STATE_WAITING_CONFIRM,
    get_buyer_flow_state,
)
from .funpay_sync import apply_refund_gate
from .order_status_apply import next_order_status_seq_with_epoch
from .orders import (
    apply_status_result,
    find_order_by_any_order_ref,
    is_order_panel_uid_mismatched,
)
from .panel_api import extract_service_credentials, fetch_single_order_status
from .panel_errors import sanitize_secret_text, validate_api_key_for_action
from .panel_http import panel_api_json

logger = logging.getLogger("FPC.autosmm")

REFILL_UNAVAILABLE_TEXT = (
    "Рефилл недоступен для этого заказа.\n\n"
    "Возможные причины:\n"
    "услуга не поддерживает гарантию, заказ ещё выполняется или срок гарантии истёк."
)
_REFILL_UNAVAILABLE_TEXT = REFILL_UNAVAILABLE_TEXT

BUYER_COMMAND_COOLDOWN_SECONDS = 5.0
_BUYER_COMMAND_COOLDOWN_MAX_ENTRIES = 1000
_BUYER_COMMAND_COOLDOWNS: dict[tuple[str, str], float] = {}
_BUYER_COMMAND_COOLDOWN_LOCK = threading.Lock()


def reset_buyer_command_cooldowns() -> None:
    """Clear in-memory buyer command cooldown timestamps (used by tests and reset paths)."""
    with _BUYER_COMMAND_COOLDOWN_LOCK:
        _BUYER_COMMAND_COOLDOWNS.clear()


def _acquire_buyer_command_cooldown(command_name: str, msg_author_id: Any, msg_chat_id: int) -> int:
    """Record command usage or return remaining wait seconds when buyer is rate-limited."""
    buyer_key = str(msg_author_id if msg_author_id not in (None, "") else msg_chat_id)
    key = (command_name, buyer_key)
    now = time.monotonic()
    with _BUYER_COMMAND_COOLDOWN_LOCK:
        expires_at = _BUYER_COMMAND_COOLDOWNS.get(key)
        if expires_at is not None and expires_at > now:
            return max(1, int(math.ceil(expires_at - now)))
        if len(_BUYER_COMMAND_COOLDOWNS) >= _BUYER_COMMAND_COOLDOWN_MAX_ENTRIES:
            expired_keys = [k for k, ts in _BUYER_COMMAND_COOLDOWNS.items() if ts <= now]
            for expired_key in expired_keys:
                _BUYER_COMMAND_COOLDOWNS.pop(expired_key, None)
            while len(_BUYER_COMMAND_COOLDOWNS) >= _BUYER_COMMAND_COOLDOWN_MAX_ENTRIES:
                _BUYER_COMMAND_COOLDOWNS.pop(next(iter(_BUYER_COMMAND_COOLDOWNS)), None)
        _BUYER_COMMAND_COOLDOWNS[key] = now + BUYER_COMMAND_COOLDOWN_SECONDS
        return 0


def resolve_buyer_command_order(
    c: Cardinal,
    raw_ref: str,
    msg_author_id: Any,
    msg_chat_id: int,
) -> dict[str, Any] | None:
    """Resolve an order reference belonging to the buyer or send ORDER_NOT_FOUND_TEXT."""
    found = find_order_by_any_order_ref(
        raw_ref,
        buyer_id=msg_author_id,
        buyer_chat_id=msg_chat_id,
        access_checker=buyer_can_access_order,
    )
    if not found or not buyer_can_access_order(found, msg_author_id, msg_chat_id):
        c.send_message(msg_chat_id, ORDER_NOT_FOUND_TEXT)
        return None
    return found


def _resolve_order_with_cooldown(
    c: Cardinal,
    raw_ref: str,
    msg_author_id: Any,
    msg_chat_id: int,
    command_name: str,
) -> dict[str, Any] | None:
    found = resolve_buyer_command_order(c, raw_ref, msg_author_id, msg_chat_id)
    if not found:
        return None
    wait_sec = _acquire_buyer_command_cooldown(command_name, msg_author_id, msg_chat_id)
    if wait_sec > 0:
        c.send_message(msg_chat_id, f"⏳ Подождите {wait_sec} сек. перед повторной командой «{command_name}».")
        return None
    return found


def handle_buyer_check_command(
    c: Cardinal,
    msg_text: str,
    msg_author_id: Any,
    msg_chat_id: int,
) -> bool:
    """Handle buyer status check command (`чек <order_id>`)."""
    match = re.match(r"^чек\s+(.+?)\s*$", msg_text, re.IGNORECASE)
    if not match:
        return False

    found = _resolve_order_with_cooldown(c, match.group(1).strip(), msg_author_id, msg_chat_id, "чек")
    if not found:
        return True

    if _is_order_refundedish(found):
        progress_text = format_buyer_progress(found)
        c.send_message(
            msg_chat_id,
            f"📦 {format_buyer_lot_title(found)}\n\nСтатус: недоступен после возврата\nПрогресс: {progress_text}",
        )
        return True

    panel_order_id = resolve_panel_order_id(found)
    if panel_order_id is None:
        state = get_buyer_flow_state(found)
        if state == BUYER_STATE_WAITING_CONFIRM:
            c.send_message(msg_chat_id, "Ссылка ожидает подтверждения. Напишите + или -.")
        elif state == BUYER_STATE_FAILED:
            c.send_message(msg_chat_id, "Заказ передан на ручную проверку. Пожалуйста, дождитесь ответа продавца.")
        else:
            c.send_message(msg_chat_id, "Заказ ещё не запущен. Отправьте ссылку для запуска.")
        return True

    parsed_service_number = _safe_int(found.get("service_number"))
    service_number = parsed_service_number if (parsed_service_number is not None and parsed_service_number > 0) else 1
    cfg = load_config()
    mismatched, _order_uid, _current_uid = is_order_panel_uid_mismatched(found, cfg, service_number)
    if mismatched:
        c.send_message(msg_chat_id, "Панель этого заказа была изменена или удалена. Напишите продавцу для проверки.")
        return True
    req_seq, req_epoch = next_order_status_seq_with_epoch()
    result = fetch_single_order_status(service_number, panel_order_id)
    order_id_funpay = str(found.get("order_id") or found.get("order_id_funpay") or "")
    if result.get("ok"):
        apply_status_result(c, found, result, request_seq=req_seq, request_epoch=req_epoch)
        found = get_order_data(order_id_funpay) or found
        status_text = human_panel_status(found)
        quantity_text = format_buyer_progress(found)
        c.send_message(
            msg_chat_id,
            f"📦 {format_buyer_lot_title(found)}\n\nСтатус: {status_text}\nПрогресс: {quantity_text}\n\n"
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


def _is_successful_refill_response(rr: Any, rdata: Any, invalid_json: bool) -> bool:
    """Validate HTTP status and JSON body for a panel refill response."""
    http_status = getattr(rr, "status_code", None)
    if http_status is not None and not (200 <= int(http_status) < 300):
        return False
    if invalid_json or not isinstance(rdata, dict):
        raise ValueError("panel did not return refill JSON")
    refill_id = rdata.get("refill")
    status_value = rdata.get("status", 0)
    has_error = bool(rdata.get("error")) or isinstance(refill_id, dict)
    return (not has_error) and (
        (refill_id not in (None, "", 0, "0", False))
        or str(status_value).lower() in ("1", "true", "success")
    )


def handle_buyer_refill_command(
    c: Cardinal,
    msg_text: str,
    msg_author_id: Any,
    msg_chat_id: int,
) -> bool:
    """Handle buyer refill request command (`рефилл <order_id>`)."""
    match = re.match(r"^рефилл\s+(.+?)\s*$", msg_text, re.IGNORECASE)
    if not match:
        return False

    found = _resolve_order_with_cooldown(c, match.group(1).strip(), msg_author_id, msg_chat_id, "рефилл")
    if not found:
        return True

    if apply_refund_gate(c, found, notify_chat_id=msg_chat_id, force_check=True, block_on_error=True):
        return True

    panel_order_id = resolve_panel_order_id(found)
    if panel_order_id is None:
        c.send_message(msg_chat_id, "Заказ ещё не запущен. Рефилл будет доступен только после запуска заказа.")
        return True

    service_number = _safe_int(found.get("service_number"))
    if service_number is None:
        c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
        return True

    cfg = load_config()
    mismatched, _order_uid, _current_uid = is_order_panel_uid_mismatched(found, cfg, service_number)
    if mismatched:
        c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
        return True
    api_url, api_key, config_err = extract_service_credentials(cfg, service_number)
    if config_err or not api_url or validate_api_key_for_action(service_number, "refill", api_key):
        c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
        return True

    try:
        rr, rdata, _raw_text, invalid_json = panel_api_json(
            api_url,
            {"key": api_key, "action": "refill", "order": panel_order_id},
            timeout=15,
        )
        if _is_successful_refill_response(rr, rdata, invalid_json):
            c.send_message(
                msg_chat_id,
                f"🔄 Рефилл запрошен.\n\nID заказа в сервисе: {panel_order_id}\n\n"
                f"Если услуга поддерживает гарантию, панель обработает запрос автоматически.",
            )
        else:
            c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
    except Exception as exc:
        safe_err = sanitize_secret_text(exc, api_key)
        logger.warning(f"Refill error for order panel={panel_order_id}: {safe_err}")
        c.send_message(msg_chat_id, "Не удалось запросить рефилл. Попробуйте позже или напишите продавцу.")
    return True
