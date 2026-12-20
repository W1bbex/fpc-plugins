"""Buyer check and refill command handlers for incoming FunPay chat messages."""

from __future__ import annotations

import logging
import re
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
from .orders import (
    apply_status_result,
    find_order_by_any_order_ref,
    next_order_status_seq,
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

    found = resolve_buyer_command_order(c, match.group(1).strip(), msg_author_id, msg_chat_id)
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
    req_seq = next_order_status_seq()
    result = fetch_single_order_status(service_number, panel_order_id)
    order_id_funpay = str(found.get("order_id") or found.get("order_id_funpay") or "")
    if result.get("ok"):
        apply_status_result(c, found, result, request_seq=req_seq)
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

    found = resolve_buyer_command_order(c, match.group(1).strip(), msg_author_id, msg_chat_id)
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
    api_url, api_key, config_err = extract_service_credentials(cfg, service_number)
    if config_err or not api_url or validate_api_key_for_action(service_number, "refill", api_key):
        c.send_message(msg_chat_id, _REFILL_UNAVAILABLE_TEXT)
        return True

    try:
        _rr, rdata, _raw_text, invalid_json = panel_api_json(
            api_url,
            {"key": api_key, "action": "refill", "order": panel_order_id},
            timeout=15,
        )
        if invalid_json or not isinstance(rdata, dict):
            raise ValueError("panel did not return refill JSON")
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
        safe_err = sanitize_secret_text(exc, api_key)
        logger.warning(f"Refill error for order panel={panel_order_id}: {safe_err}")
        c.send_message(msg_chat_id, "Не удалось запросить рефилл. Попробуйте позже или напишите продавцу.")
    return True
