"""Retry schedulers for pending completion notifications and initial welcome prompts."""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import runtime as rt
from ..models import (
    get_effective_funpay_status as _get_effective_funpay_status,
)
from ..models import (
    is_order_refundedish as _is_order_refundedish,
)
from ..models import optional_float
from ..models import safe_int as _safe_int
from ..services.notifications import _send_completion_notification_if_needed
from ..storage.storage import get_order_data, load_config, load_orders_data, update_order_fields
from .buyer_delivery import _deliver_welcome_prompt
from .engine import BUYER_STATE_WAITING_LINK

COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS = 5
COMPLETION_NOTIFY_RETRY_BASE_SECONDS = 60.0
COMPLETION_NOTIFY_RETRY_MAX_SECONDS = 3600.0


def _prune_stale_retries(
    retry_map: Dict[str, Dict[str, Any]],
    active_ids: set[str],
    lock: Any,
) -> None:
    with lock:
        for stale_id in [oid for oid in retry_map if oid not in active_ids]:
            retry_map.pop(stale_id, None)


def _check_retry_budget(
    retry_map: Dict[str, Dict[str, Any]],
    order_id: str,
    now_ts: float,
    lock: Any,
) -> Optional[int]:
    with lock:
        retry_info = dict(retry_map.get(order_id) or {})
    prev_attempts = int(retry_info.get("attempts", 0) or 0)
    if prev_attempts >= COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS:
        return None
    if now_ts < float(retry_info.get("next_retry_at", 0.0) or 0.0):
        return None
    return prev_attempts


def _schedule_next_retry(
    retry_map: Dict[str, Dict[str, Any]],
    order_id: str,
    prev_attempts: int,
    now_ts: float,
    lock: Any,
) -> int:
    attempts = prev_attempts + 1
    backoff = min(
        COMPLETION_NOTIFY_RETRY_MAX_SECONDS,
        COMPLETION_NOTIFY_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
    )
    with lock:
        retry_map[order_id] = {
            "attempts": attempts,
            "next_retry_at": now_ts + backoff,
        }
    return attempts


def _clear_retry_entry(retry_map: Dict[str, Dict[str, Any]], order_id: str, lock: Any) -> None:
    with lock:
        retry_map.pop(order_id, None)


def _is_completion_retry_candidate(order_record: Any) -> bool:
    if not isinstance(order_record, dict):
        return False
    order_id = str(order_record.get("order_id") or "").strip()
    if not order_id:
        return False
    if str(order_record.get("status") or "").strip().lower() != "completed":
        return False
    if bool(order_record.get("completed_notification_sent", False)):
        return False
    if _is_order_refundedish(order_record) or _get_effective_funpay_status(order_record) != "open":
        return False
    return order_record.get("chat_id") not in (None, "")


def _is_completion_still_pending(latest: Optional[Mapping[str, Any]]) -> bool:
    if latest is None or bool(latest.get("completed_notification_sent", False)):
        return False
    if _is_order_refundedish(latest) or _get_effective_funpay_status(latest) != "open":
        return False
    return str(latest.get("status") or "").strip().lower() == "completed"


def _retry_single_completion(
    c: Any,
    order_record: Dict[str, Any],
    target_state: rt.AppState,
    now_ts: float,
    *,
    send_fn: Callable[[Any, Dict[str, Any]], Any],
) -> bool:
    notify_state = str(order_record.get("completion_notify_state") or "").strip().lower()
    lease_until = optional_float(order_record.get("completion_notify_lease_until")) or 0.0
    if notify_state == "sending" and time.time() < lease_until:
        return False

    order_id = str(order_record.get("order_id") or "").strip()
    prev_attempts = _check_retry_budget(
        target_state.completion_notify_retries,
        order_id,
        now_ts,
        target_state.context_lock,
    )
    if prev_attempts is None:
        return False

    sent = send_fn(c, order_record)
    if sent is True or bool(order_record.get("completed_notification_sent", False)):
        _clear_retry_entry(target_state.completion_notify_retries, order_id, target_state.context_lock)
        return True

    latest = get_order_data(order_id)
    if not _is_completion_still_pending(latest):
        _clear_retry_entry(target_state.completion_notify_retries, order_id, target_state.context_lock)
        return False

    _schedule_next_retry(
        target_state.completion_notify_retries,
        order_id,
        prev_attempts,
        now_ts,
        target_state.context_lock,
    )
    return False


def retry_pending_completion_notifications(
    c: Any,
    *,
    app_state: Optional[rt.AppState] = None,
    now_monotonic: Optional[float] = None,
    send_fn: Callable[[Any, Dict[str, Any]], Any] = _send_completion_notification_if_needed,
    load_orders_fn: Callable[[], List[Dict[str, Any]]] = load_orders_data,
) -> int:
    """Retry buyer completion notifications for completed open orders that failed to deliver."""
    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_fn()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Ошибка при загрузке orders для доотправки completion-уведомлений: {ex}")
        return 0

    candidates = [rec for rec in all_orders if _is_completion_retry_candidate(rec)]
    candidate_ids = {str(rec.get("order_id") or "").strip() for rec in candidates}
    _prune_stale_retries(target_state.completion_notify_retries, candidate_ids, target_state.context_lock)
    if not candidates:
        return 0

    now_ts = time.monotonic() if now_monotonic is None else float(now_monotonic)
    delivered = 0
    for order_record in candidates:
        if not target_state.running or target_state.stop_event.is_set():
            break
        if _retry_single_completion(c, order_record, target_state, now_ts, send_fn=send_fn):
            delivered += 1
    return delivered


def _is_legacy_missing_chat_welcome_candidate(order_record: Mapping[str, Any]) -> bool:
    return (
        "welcome_prompt_pending" not in order_record
        and order_record.get("chat_id") in (None, "")
        and order_record.get("buyer_flow_state") == BUYER_STATE_WAITING_LINK
        and _get_effective_funpay_status(order_record) == "open"
        and (_safe_int(order_record.get("service_id")) or 0) > 0
    )


def _collect_welcome_candidates(all_orders: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], set[str]]:
    candidates: List[Dict[str, Any]] = []
    candidate_ids: set[str] = set()
    for order_record in all_orders:
        if not isinstance(order_record, dict):
            continue
        order_id = str(order_record.get("order_id") or "").strip()
        if not order_id or bool(order_record.get("welcome_prompt_sent", False)):
            continue
        if not order_record.get("welcome_prompt_pending"):
            if not _is_legacy_missing_chat_welcome_candidate(order_record):
                continue
            update_order_fields(order_id, welcome_prompt_pending=True)
        candidates.append(order_record)
        candidate_ids.add(order_id)
    return candidates, candidate_ids


def _is_welcome_still_eligible(order_id: str, target_state: rt.AppState) -> bool:
    with rt.get_order_lock(order_id, state=target_state):
        latest = get_order_data(order_id)
        if (
            latest is None
            or not bool(latest.get("welcome_prompt_pending", False))
            or bool(latest.get("welcome_prompt_sent", False))
        ):
            _clear_retry_entry(target_state.welcome_prompt_retries, order_id, target_state.context_lock)
            return False

        flow_state = str(latest.get("buyer_flow_state") or "").strip().lower()
        fp_status = _get_effective_funpay_status(latest)
        if _is_order_refundedish(latest) or fp_status not in (None, "open") or flow_state != BUYER_STATE_WAITING_LINK:
            update_order_fields(order_id, welcome_prompt_pending=False)
            _clear_retry_entry(target_state.welcome_prompt_retries, order_id, target_state.context_lock)
            return False
    return True


def _retry_single_welcome(
    c: Any,
    order_id: str,
    cfg: Dict[str, Any],
    target_state: rt.AppState,
    now_ts: float,
    *,
    deliver_fn: Callable[..., bool],
) -> bool:
    prev_attempts = _check_retry_budget(
        target_state.welcome_prompt_retries,
        order_id,
        now_ts,
        target_state.context_lock,
    )
    if prev_attempts is None or not _is_welcome_still_eligible(order_id, target_state):
        return False
    try:
        if not deliver_fn(c, order_id, cfg, app_state=target_state):
            return False
        _clear_retry_entry(target_state.welcome_prompt_retries, order_id, target_state.context_lock)
        return True
    except Exception as exc:
        _schedule_next_retry(
            target_state.welcome_prompt_retries,
            order_id,
            prev_attempts,
            now_ts,
            target_state.context_lock,
        )
        rt.logger.warning(f"Повторная отправка приветствия по заказу #{order_id} не удалась: {exc}")
        return False


def retry_pending_welcome_prompts(
    c: Any,
    *,
    app_state: Optional[rt.AppState] = None,
    now_monotonic: Optional[float] = None,
    config_loader: Callable[[], Dict[str, Any]] = load_config,
    deliver_fn: Callable[..., bool] = _deliver_welcome_prompt,
    load_orders_fn: Callable[[], List[Dict[str, Any]]] = load_orders_data,
) -> int:
    """Retry initial payment/link prompts for open orders awaiting a buyer link after send failure."""
    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_fn()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Ошибка при загрузке orders для доотправки приветствий: {ex}")
        return 0

    candidates, candidate_ids = _collect_welcome_candidates(all_orders)
    _prune_stale_retries(target_state.welcome_prompt_retries, candidate_ids, target_state.context_lock)
    if not candidates:
        return 0

    now_ts = time.monotonic() if now_monotonic is None else float(now_monotonic)
    cfg = config_loader()
    delivered = 0
    for order_record in candidates:
        if not target_state.running or target_state.stop_event.is_set():
            break
        order_id = str(order_record.get("order_id") or "").strip()
        if _retry_single_welcome(c, order_id, cfg, target_state, now_ts, deliver_fn=deliver_fn):
            delivered += 1
    return delivered
