"""FunPay order status synchronization, refund gating, and live chat status detection."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

import requests

try:
    from FunPayAPI import enums
except ImportError:
    enums = None

try:
    from FunPayAPI.common.utils import RegularExpressions as _FunPayRegularExpressions
except ImportError:
    _FunPayRegularExpressions = None

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import (
    get_effective_funpay_status as _get_effective_funpay_status,
)
from ..models import (
    normalize_chat_id as _normalize_chat_id,
)
from ..models import (
    normalize_funpay_status as _normalize_funpay_status,
)
from ..storage.storage import (
    ORDERS_LOCK,
    get_order_data,
    update_order_fields,
)
from .engine import BUYER_STATE_REFUNDED
from .funpay_refund_gate import (
    BUYER_FUNPAY_UNAVAILABLE_TEXT as BUYER_FUNPAY_UNAVAILABLE_TEXT,
)
from .funpay_refund_gate import (
    BUYER_REFUND_BLOCK_TEXT as BUYER_REFUND_BLOCK_TEXT,
)
from .funpay_refund_gate import (
    FUNPAY_STATUS_BATCH_SIZE as FUNPAY_STATUS_BATCH_SIZE,
)
from .funpay_refund_gate import (
    FUNPAY_STATUS_RECENT_CHECK_SECONDS as FUNPAY_STATUS_RECENT_CHECK_SECONDS,
)
from .funpay_refund_gate import (
    FUNPAY_STATUS_RECOVERY_CLOSED_SECONDS as FUNPAY_STATUS_RECOVERY_CLOSED_SECONDS,
)
from .funpay_refund_gate import (
    FUNPAY_STATUS_RECOVERY_MAX_ORDERS as FUNPAY_STATUS_RECOVERY_MAX_ORDERS,
)
from .funpay_refund_gate import (
    RefundGateResult as RefundGateResult,
)
from .funpay_refund_gate import (
    apply_refund_gate as apply_refund_gate,
)
from .funpay_refund_gate import (
    parse_dt_or_none as _parse_dt_or_none,
)
from .funpay_refund_gate import (
    run_funpay_status_sync as run_funpay_status_sync,
)
from .links import normalize_incoming_text
from .refunds import attempt_panel_cancel_after_funpay_refund

FUNPAY_STATUS_SYNC_INTERVAL_SECONDS = 1800


class FunPayTransientSyncError(RuntimeError):
    """Raised when live FunPay status confirmation hits a temporary fetch error."""


_FALLBACK_ORDER_ID_RE = re.compile(r"#([A-Za-z0-9]+)")
_MESSAGE_TYPE_NAME_TO_FUNPAY_STATUS: dict[str, str] = {
    "ORDER_CONFIRMED": "closed",
    "ORDER_CONFIRMED_BY_ADMIN": "closed",
    "REFUND": "refunded",
    "REFUND_BY_ADMIN": "refunded",
    "PARTIAL_REFUND": "partially_refunded",
    "ORDER_REOPENED": "open",
}


def seconds_since_checked_at(value: Any) -> float | None:
    dt_value = _parse_dt_or_none(value)
    if not dt_value:
        return None
    return max(0.0, (datetime.now() - dt_value).total_seconds())


def _extract_order_id_from_system_message(message_text: str) -> str | None:
    text_ = normalize_incoming_text(message_text)
    if not text_:
        return None
    if _FunPayRegularExpressions is not None:
        try:
            match = _FunPayRegularExpressions().ORDER_ID.search(text_)
            if match:
                return str(match.group(0)).lstrip("#")
        except Exception as ex:
            rt.logger.debug(f"RegularExpressions.ORDER_ID fallback: {ex}")
    fallback_match = _FALLBACK_ORDER_ID_RE.search(text_)
    if fallback_match:
        return fallback_match.group(1)
    return None


extract_order_id_from_system_message = _extract_order_id_from_system_message


def _resolve_message_type_funpay_status(msg_type: Any) -> str | None:
    if msg_type is None:
        return None
    message_types = getattr(enums, "MessageTypes", None)
    if message_types is not None:
        for enum_name, normalized in _MESSAGE_TYPE_NAME_TO_FUNPAY_STATUS.items():
            candidate = getattr(message_types, enum_name, None)
            if candidate is not None and msg_type == candidate:
                return normalized
    type_name = getattr(msg_type, "name", None)
    if isinstance(type_name, str):
        return _MESSAGE_TYPE_NAME_TO_FUNPAY_STATUS.get(type_name)
    return None


def _extract_funpay_status_from_event_message(message: Any) -> tuple[str | None, str | None]:
    """Extract FunPay order status strictly from FunPay system messages (author_id == 0)."""
    if message is None or getattr(message, "author_id", None) != 0:
        return None, None
    # Reject system events where the current account acted as the buyer rather than seller.
    if getattr(message, "i_am_seller", None) is False:
        return None, None

    funpay_status = _resolve_message_type_funpay_status(getattr(message, "type", None))
    if not funpay_status:
        return None, None

    order_id = _extract_order_id_from_system_message(getattr(message, "text", "") or "")
    if not order_id:
        return None, None
    return funpay_status, order_id


def _is_funpay_status_regression(previous_status: str | None, normalized_status: str) -> bool:
    if previous_status == "refunded" and normalized_status != "refunded":
        return True
    return previous_status == "partially_refunded" and normalized_status in ("open", "closed")


def _drop_waiting_for_link(order_id_funpay: str) -> None:
    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link.pop(str(order_id_funpay), None)


def _cancel_panel_after_refund(updated_order: dict[str, Any], order_id_funpay: str, source: str) -> None:
    try:
        attempt_panel_cancel_after_funpay_refund(updated_order, source=source)
    except (requests.RequestException, sqlite3.Error, OSError, ValueError, TypeError) as ex:
        rt.logger.warning(f"PANEL CANCEL AFTER REFUND FAILED: order=#{order_id_funpay}, source={source}, error={ex}")


def apply_funpay_status_update(
    order_id_funpay: str,
    order_record: dict[str, Any],
    new_funpay_status: str,
    *,
    checked_at: str,
    source: str,
    refund_source: str,
    swallow_save_error: bool = False,
    on_refund_cancel: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Persist verified FunPay order status and trigger optional panel cancellation on full refund."""
    normalized_status = _normalize_funpay_status(new_funpay_status)
    if not normalized_status:
        return dict(order_record)

    is_refund_transition = normalized_status in ("refunded", "partially_refunded")
    with ORDERS_LOCK:
        previous_status = _get_effective_funpay_status(get_order_data(order_id_funpay)) or _get_effective_funpay_status(order_record)
        if _is_funpay_status_regression(previous_status, normalized_status):
            rt.logger.info(
                f"FUNPAY STATUS REGRESSION BLOCKED: order=#{order_id_funpay}, "
                f"{previous_status}->{normalized_status}, source={source}"
            )
            return dict(order_record)

        fields: dict[str, Any] = {"funpay_status": normalized_status, "funpay_status_checked_at": checked_at}
        if is_refund_transition and normalized_status != previous_status:
            fields.update(
                {
                    "refund_detected_at": checked_at,
                    "refund_source": refund_source,
                    "buyer_flow_state": BUYER_STATE_REFUNDED,
                    "saved_link": None,
                    "updated_at": checked_at,
                }
            )
        try:
            update_order_fields(order_id_funpay, **fields)
        except (sqlite3.Error, OSError) as ex:
            if not swallow_save_error:
                raise
            rt.logger.warning(f"FUNPAY STATUS SAVE FAILED: order=#{order_id_funpay}, source={source}, error={ex}")
            if is_refund_transition:
                _drop_waiting_for_link(order_id_funpay)
            return {**order_record, **fields}

        if is_refund_transition:
            _drop_waiting_for_link(order_id_funpay)
        updated_order = get_order_data(order_id_funpay) or dict(order_record)
        updated_order.update(fields)

    if normalized_status == "refunded" and previous_status != "refunded":
        if on_refund_cancel is not None:
            on_refund_cancel(updated_order)
        else:
            _cancel_panel_after_refund(updated_order, order_id_funpay, source)
    return updated_order


def sync_funpay_status_from_event(c: Cardinal | None, message: Any) -> bool:
    """Apply FunPay status updates from authentic FunPay system chat messages."""
    del c
    funpay_status, order_id = _extract_funpay_status_from_event_message(message)
    if not funpay_status or not order_id:
        return False

    cancel_payload: dict[str, Any] | None = None

    def _defer_cancel(payload: dict[str, Any]) -> None:
        nonlocal cancel_payload
        cancel_payload = payload

    with rt.get_order_lock(order_id):
        order_data = get_order_data(order_id)
        if not order_data:
            rt.logger.info(f"FUNPAY STATUS LIVE: order #{order_id} not found in AutoSMM DB (status={funpay_status})")
            return True

        stored_chat_id = _normalize_chat_id(order_data.get("chat_id"))
        msg_chat_id = _normalize_chat_id(getattr(message, "chat_id", None))
        if stored_chat_id is not None and msg_chat_id is not None and stored_chat_id != msg_chat_id:
            rt.logger.warning(
                f"FUNPAY STATUS LIVE REJECTED: chat_id mismatch for order=#{order_id} "
                f"(stored={stored_chat_id}, event={msg_chat_id})"
            )
            return False

        apply_funpay_status_update(
            order_id,
            order_data,
            funpay_status,
            checked_at=rt.now_str(),
            source="funpay_live",
            refund_source="funpay_message",
            on_refund_cancel=_defer_cancel,
        )
        rt.logger.info(f"FUNPAY STATUS LIVE: order #{order_id} updated to '{funpay_status}'")

    if cancel_payload is not None:
        _cancel_panel_after_refund(cancel_payload, order_id, "funpay_live")
    return True


def sync_funpay_status_from_order_event(
    c: Cardinal,
    event: Any,
    *,
    raise_on_transient: bool = False,
) -> bool:
    """Synchronize AutoSMM order status when Cardinal emits OrderStatusChangedEvent."""
    order_obj = getattr(event, "order", None)
    order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
    if not order_id:
        return False

    order_data = get_order_data(order_id)
    if not order_data:
        return False

    mapped_status = map_cardinal_order_status_to_funpay_status(getattr(order_obj, "status", None))
    if not mapped_status:
        return False

    # Cardinal's OrderShortcut from get_sales() folds PARTIALLY_REFUNDED into REFUNDED;
    # confirm via full order fetch before irreversible full-refund cancellation.
    if mapped_status == "refunded":
        confirm = fetch_funpay_status_via_cardinal(c, order_id)
        if not confirm.get("ok"):
            err_code = str(confirm.get("error") or "confirm_failed")
            rt.logger.warning(
                f"FUNPAY ORDER STATUS EVENT CONFIRM FAILED: order=#{order_id}, "
                f"error={err_code}, detail={confirm.get('detail')}"
            )
            if raise_on_transient:
                raise FunPayTransientSyncError(
                    f"FunPay confirm failed for order #{order_id}: {err_code}"
                )
            return False
        mapped_status = str(confirm.get("funpay_status") or mapped_status)

    cancel_payload: dict[str, Any] | None = None

    def _defer_cancel(payload: dict[str, Any]) -> None:
        nonlocal cancel_payload
        cancel_payload = payload

    with rt.get_order_lock(order_id):
        fresh_order_data = get_order_data(order_id) or order_data
        apply_funpay_status_update(
            order_id,
            fresh_order_data,
            mapped_status,
            checked_at=rt.now_str(),
            source="order_status_event",
            refund_source="order_status_event",
            on_refund_cancel=_defer_cancel,
        )
        rt.logger.info(f"FUNPAY ORDER STATUS EVENT: order #{order_id} updated to '{mapped_status}'")

    if cancel_payload is not None:
        _cancel_panel_after_refund(cancel_payload, order_id, "order_status_event")
    return True


def map_cardinal_order_status_to_funpay_status(order_status: Any) -> str | None:
    order_statuses = getattr(enums, "OrderStatuses", None)
    if order_statuses is not None:
        status_mapping = {
            getattr(order_statuses, "PAID", None): "open",
            getattr(order_statuses, "CLOSED", None): "closed",
            getattr(order_statuses, "REFUNDED", None): "refunded",
            getattr(order_statuses, "PARTIALLY_REFUNDED", None): "partially_refunded",
        }
        for candidate, normalized in status_mapping.items():
            if candidate is not None and order_status == candidate:
                return normalized

    raw_status = str(order_status or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw_status.endswith(".paid") or raw_status == "paid":
        return "open"
    if raw_status.endswith(".closed") or raw_status == "closed":
        return "closed"
    if raw_status.endswith(".refunded") or raw_status == "refunded":
        return "refunded"
    if "partially_refunded" in raw_status:
        return "partially_refunded"
    return None


def _parse_fetched_order_status(order_data: Any, order_id_funpay: str) -> dict[str, Any]:
    if order_data is None:
        return {
            "ok": False,
            "error": "order_not_found",
            "detail": f"Заказ #{order_id_funpay} не найден в ответе FunPay",
        }
    normalized_status = map_cardinal_order_status_to_funpay_status(getattr(order_data, "status", None))
    if not normalized_status:
        return {
            "ok": False,
            "error": "unknown_funpay_status",
            "detail": f"Не удалось сопоставить order.status для заказа #{order_id_funpay}",
        }
    return {"ok": True, "funpay_status": normalized_status}


def fetch_funpay_status_via_cardinal(c: Cardinal, order_id_funpay: str) -> dict[str, Any]:
    """Fetch current FunPay order status via Cardinal account client."""
    account = getattr(c, "account", None)
    get_order_fn = getattr(account, "get_order", None)
    if not callable(get_order_fn):
        return {
            "ok": False,
            "error": "cardinal_client_unavailable",
            "detail": "c.account.get_order is not available",
        }
    try:
        order_data = get_order_fn(order_id_funpay)
        return _parse_fetched_order_status(order_data, order_id_funpay)
    except Exception as ex:
        return {"ok": False, "error": "cardinal_error", "detail": str(ex)}


def fetch_funpay_statuses_batch(c: Cardinal, order_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch FunPay order statuses via get_orders_by_ids (up to 10 per call) with single-order fallback."""
    clean_ids = [str(oid).strip().lstrip("#") for oid in order_ids if str(oid).strip()]
    if not clean_ids:
        return {}

    account = getattr(c, "account", None)
    batch_fn = getattr(account, "get_orders_by_ids", None)
    results: dict[str, dict[str, Any]] = {}

    if callable(batch_fn):
        for start in range(0, len(clean_ids), FUNPAY_STATUS_BATCH_SIZE):
            chunk = clean_ids[start : start + FUNPAY_STATUS_BATCH_SIZE]
            try:
                raw_batch = batch_fn(*chunk)
                if not isinstance(raw_batch, dict):
                    raise TypeError(f"Unexpected get_orders_by_ids return type: {type(raw_batch).__name__}")
                normalized_map = {str(k).strip().lstrip("#"): v for k, v in raw_batch.items()}
                for oid in chunk:
                    if oid in normalized_map:
                        results[oid] = _parse_fetched_order_status(normalized_map[oid], oid)
                    else:
                        results[oid] = fetch_funpay_status_via_cardinal(c, oid)
            except Exception as ex:
                rt.logger.warning(f"FUNPAY BATCH FETCH FAILED (chunk={chunk}): {ex}")
                for oid in chunk:
                    results[oid] = fetch_funpay_status_via_cardinal(c, oid)
        return results

    for oid in clean_ids:
        results[oid] = fetch_funpay_status_via_cardinal(c, oid)
    return results
