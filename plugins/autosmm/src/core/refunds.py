"""FunPay refund execution, local refund state recording, and optional SMM panel cancellation."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import (
    get_effective_funpay_status as _get_effective_funpay_status,
)
from ..models import (
    is_order_refundedish as _is_order_refundedish,
)
from ..models import resolve_panel_order_id
from ..services.notifications import send_admin_order_alert
from ..storage import db_order_claims
from ..storage.storage import (
    ORDERS_LOCK,
    claim_panel_refund_cancel,
    get_order_data,
    load_config,
    update_order_fields,
)
from .buyer_messages import send_buyer_message
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_PANEL_CREATED,
    BUYER_STATE_REFUNDED,
    has_panel_order,
)
from .panel_errors import (
    normalize_api_key,
    sanitize_secret_text,
    validate_api_key_for_action,
)
from .panel_http import panel_api_json


def _resolve_panel_cancel_target(
    order_record: dict[str, Any] | None,
    source: str,
) -> tuple[str, Any, Any, str, str] | None:
    if not isinstance(order_record, dict):
        return None
    order_id_funpay = str(order_record.get("order_id") or "")
    if not order_id_funpay or _get_effective_funpay_status(order_record) != "refunded":
        return None
    cfg = load_config()
    if not bool(cfg.get("try_panel_cancel_after_funpay_refund", False)):
        rt.logger.info(f"PANEL CANCEL SKIPPED: order=#{order_id_funpay}, source={source}, reason=disabled_by_config")
        return None
    if order_record.get("panel_refund_cancel_attempted_at"):
        return None
    panel_order_id, service_number = resolve_panel_order_id(order_record), order_record.get("service_number")
    if panel_order_id is None or service_number in (None, ""):
        rt.logger.info(f"PANEL CANCEL SKIPPED: order=#{order_id_funpay}, source={source}, reason=missing_order_or_service")
        return None
    service_cfg = (cfg.get("services") or {}).get(str(service_number))
    if not isinstance(service_cfg, dict):
        rt.logger.info(f"PANEL CANCEL SKIPPED: order=#{order_id_funpay}, source={source}, reason=service_not_found, service=#{service_number}")
        return None
    api_url = str(service_cfg.get("api_url") or "").strip()
    api_key = normalize_api_key(service_cfg.get("api_key"))
    if not api_url or not api_key or validate_api_key_for_action(service_number, "cancel", api_key):
        rt.logger.info(
            f"PANEL CANCEL SKIPPED: order=#{order_id_funpay}, source={source}, reason=service_credentials_missing_or_invalid, service=#{service_number}"
        )
        return None
    return order_id_funpay, panel_order_id, service_number, api_url, api_key


def attempt_panel_cancel_after_funpay_refund(order_record: dict[str, Any] | None, source: str = "funpay_refund") -> bool:
    """Attempt best-effort panel order cancellation once when FunPay records a full refund."""
    target = _resolve_panel_cancel_target(order_record, source)
    if target is None:
        return False
    order_id_funpay, panel_order_id, service_number, api_url, api_key = target
    if not claim_panel_refund_cancel(order_id_funpay, attempted_at=rt.now_str()):
        return False
    try:
        response, payload, raw_text, _invalid_json = panel_api_json(
            api_url, {"key": api_key, "action": "cancel", "orders": str(panel_order_id)}, timeout=10,
        )
        response_text = (raw_text or "").strip()
        if len(response_text) > 300:
            response_text = response_text[:300] + "…"
        status_code = getattr(response, "status_code", None)
        status_label = f"HTTP {status_code}" if status_code is not None else "HTTP unknown"
        safe_result = sanitize_secret_text(payload if payload is not None else (response_text or status_label), api_key)
        update_order_fields(order_id_funpay, panel_refund_cancel_result=f"{status_label}: {safe_result}")
        rt.logger.info(
            f"PANEL CANCEL ATTEMPT: order=#{order_id_funpay}, source={source}, service=#{service_number}, "
            f"panel_order={panel_order_id}, http_status={status_code}, result={safe_result}"
        )
        return True
    except (requests.RequestException, sqlite3.Error, OSError, ValueError, TypeError) as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        try:
            update_order_fields(order_id_funpay, panel_refund_cancel_result=f"error: {safe_ex}")
        except (sqlite3.Error, OSError, ValueError, TypeError) as db_ex:
            rt.logger.warning(f"Failed saving panel_refund_cancel_result for order #{order_id_funpay}: {db_ex}")
        rt.logger.warning(
            f"PANEL CANCEL FAILED: order=#{order_id_funpay}, source={source}, service=#{service_number}, "
            f"panel_order={panel_order_id}, error={safe_ex}"
        )
        return False


def mark_order_refunded(
    order_id_funpay: str,
    detected_at: str | None = None,
    source: str | None = None,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Mark an order as refunded locally and trigger optional panel cancellation outside the lock."""
    target_state = app_state if app_state is not None else rt.STATE
    with ORDERS_LOCK:
        updated, order_snapshot, found = db_order_claims.mark_order_refunded_atomic(
            str(order_id_funpay),
            detected_at=detected_at,
            source=source,
        )
        if not found:
            rt.logger.warning(f"Order #{order_id_funpay} not found in database.")
            return False
        if not updated:
            return False
        with target_state.context_lock:
            target_state.waiting_for_link.pop(str(order_id_funpay), None)

    # Release ORDERS_LOCK before performing external SMM panel HTTP calls.
    attempt_panel_cancel_after_funpay_refund(order_snapshot, source=source or "refund_mark")
    return True


def _persist_and_notify_auto_refund(
    c: Cardinal,
    order_id_funpay: str,
    buyer_chat_id: int,
    reason: str,
    detailed_reason: str,
    *,
    success_bot_action: str,
    success_title: str,
    target_state: rt.AppState,
) -> None:
    rt.logger.info(
        f"Order #{order_id_funpay} refunded for buyer {buyer_chat_id}. Reason: {reason}. Details: {detailed_reason}"
    )
    try:
        updated_ok = update_order_fields(
            order_id_funpay, funpay_status="refunded", buyer_flow_state=BUYER_STATE_REFUNDED,
            saved_link=None, status_stop_reason=None, refund_detected_at=rt.now_str(),
            refund_source="auto_refund", updated_at=rt.now_str(),
        )
        if not updated_ok:
            rt.logger.error(f"REFUND STATE PERSIST FAILED: order #{order_id_funpay} refunded on FunPay, DB returned False.")
    except sqlite3.Error as db_ex:
        rt.logger.error(f"Failed recording refund status in SQLite for #{order_id_funpay}: {db_ex}")
    with target_state.context_lock:
        target_state.waiting_for_link.pop(str(order_id_funpay), None)
    try:
        send_buyer_message(c, buyer_chat_id, f"❌ Ваши средства возвращены по причине: {reason}")
    except Exception as msg_ex:
        rt.logger.warning(f"Failed notifying buyer about refund #{order_id_funpay}: {msg_ex}")
    try:
        send_admin_order_alert(
            order_id_funpay=order_id_funpay, reason=reason, bot_action=success_bot_action,
            action="дополнительных действий не требуется", title=success_title,
        )
    except Exception as alert_ex:
        rt.logger.warning(f"Failed sending admin refund alert #{order_id_funpay}: {alert_ex}")


def _mark_order_failed_if_non_terminal(order_id_funpay: str) -> None:
    """Record BUYER_STATE_FAILED only if the order has not concurrently reached a refunded/panel state."""
    with ORDERS_LOCK:
        current = get_order_data(order_id_funpay)
        if current is not None and (
            _is_order_refundedish(current)
            or has_panel_order(current)
            or current.get("buyer_flow_state")
            in (BUYER_STATE_REFUNDED, BUYER_STATE_PANEL_CREATED, BUYER_STATE_COMPLETED)
        ):
            rt.logger.info(
                f"Skipped setting FAILED for order #{order_id_funpay} due to concurrent state "
                f"(buyer_flow_state={current.get('buyer_flow_state')}, funpay_status={current.get('funpay_status')})"
            )
            return
        update_order_fields(order_id_funpay, buyer_flow_state=BUYER_STATE_FAILED, updated_at=rt.now_str())


def _handle_auto_refund_failure(
    order_id_funpay: str,
    reason: str,
    detailed_reason: str,
    ex: Exception,
    *,
    failure_bot_action: str,
    failure_admin_action: str,
    failure_title: str,
) -> None:
    rt.logger.error(f"Failed refunding order #{order_id_funpay}: {ex}. Details: {detailed_reason}")
    try:
        _mark_order_failed_if_non_terminal(order_id_funpay)
    except sqlite3.Error as db_ex:
        rt.logger.error(f"Failed updating error status in SQLite for order #{order_id_funpay}: {db_ex}")
    try:
        send_admin_order_alert(
            order_id_funpay=order_id_funpay, reason=reason, bot_action=failure_bot_action,
            action=failure_admin_action, title=failure_title,
        )
    except Exception as alert_ex:
        rt.logger.warning(f"Failed sending admin refund-failure alert #{order_id_funpay}: {alert_ex}")


def refund_order(
    c: Cardinal,
    order_id_funpay: str,
    buyer_chat_id: int,
    reason: str,
    detailed_reason: str | None = None,
    bot_action: str | None = None,
    admin_action: str | None = None,
    success_title: str = "↩️ Выполнен возврат средств",
    failure_title: str = "⚠️ Заказ требует ручной проверки",
    *,
    app_state: rt.AppState | None = None,
) -> None:
    """Process FunPay refund (when enabled) and emit short seller alerts with full log context."""
    target_state = app_state if app_state is not None else rt.STATE
    auto_refunds = bool(load_config().get("auto_refunds", False))
    details = reason if detailed_reason is None else detailed_reason
    order_data = get_order_data(order_id_funpay)
    if order_data and _is_order_refundedish(order_data):
        rt.logger.info(f"Order #{order_id_funpay} already refunded. Skipping.")
        return

    if not auto_refunds:
        rt.logger.warning(f"Manual refund required for order #{order_id_funpay}. Details: {details}")
        _mark_order_failed_if_non_terminal(order_id_funpay)
        send_admin_order_alert(
            order_id_funpay=order_id_funpay, reason=reason,
            bot_action=bot_action or "автоматический возврат отключён",
            action=admin_action or "выполните возврат вручную", title=failure_title,
        )
        return

    try:
        c.account.refund(order_id_funpay)
    except Exception as ex:
        _handle_auto_refund_failure(
            order_id_funpay, reason, details, ex,
            failure_bot_action=bot_action or "автоматический возврат не выполнен",
            failure_admin_action=admin_action or "выполните возврат вручную", failure_title=failure_title,
        )
        return
    _persist_and_notify_auto_refund(
        c, order_id_funpay, buyer_chat_id, reason, details,
        success_bot_action=f"{bot_action}; затем возврат выполнен автоматически" if bot_action else "возврат выполнен автоматически",
        success_title=success_title, target_state=target_state,
    )
