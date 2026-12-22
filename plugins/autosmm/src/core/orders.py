"""Order status synchronization, single-order checks, and order reference lookup."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import safe_int as _safe_int
from ..services.notifications import send_completion_notification_if_needed
from ..services.telemetry import maybe_notify_telemetry_guest_expiring
from ..storage.storage import (
    STATE_LOCK,
    get_order_data,
    load_autosmm_state,
    load_config,
    load_orders_data,
    save_autosmm_state,
)
from .buyer_delivery import deliver_welcome_prompt
from .funpay_sync import run_funpay_status_sync
from .order_polling import (
    NON_FALLBACK_BATCH_ERRORS,
    STATUS_BATCH_INTERVAL_SECONDS,
    STATUS_BATCH_SIZE,
    check_pending_orders_batch,
    fallback_chunk_to_single_status,
    is_batch_transport_error,
    run_order_checking_loop,
    save_batch_failure_for_chunk,
)
from .order_retries import (
    COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS,
    COMPLETION_NOTIFY_RETRY_BASE_SECONDS,
    COMPLETION_NOTIFY_RETRY_MAX_SECONDS,
    retry_pending_completion_notifications,
    retry_pending_welcome_prompts,
)
from .order_status_apply import (
    INCORRECT_ORDER_ID_MAX_ATTEMPTS,
    apply_status_result,
    current_status_restore_epoch,
    notify_orders_restored,
    sync_status_seq_floor,
)
from .order_status_apply import (
    handle_incorrect_order_id as _handle_incorrect_order_id,
)
from .order_status_apply import (
    handle_panel_status_error as _handle_panel_status_error,
)
from .order_status_apply import (
    is_stale_status_update as _is_stale_status_update,
)
from .order_status_apply import (
    mark_order_unknown as _mark_order_unknown,
)
from .order_status_apply import (
    next_order_status_seq as next_order_status_seq,
)
from .order_status_apply import (
    next_order_status_seq_with_epoch as _next_order_status_seq_with_epoch,
)
from .panel_api import fetch_batch_order_status, fetch_single_order_status

__all__ = [
    "COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS",
    "COMPLETION_NOTIFY_RETRY_BASE_SECONDS",
    "COMPLETION_NOTIFY_RETRY_MAX_SECONDS",
    "INCORRECT_ORDER_ID_MAX_ATTEMPTS",
    "STATUS_BATCH_INTERVAL_SECONDS",
    "STATUS_BATCH_SIZE",
    "NON_FALLBACK_BATCH_ERRORS",
    "apply_status_result",
    "_check_pending_orders_batch",
    "_fallback_chunk_to_single_status",
    "find_order_by_any_order_ref",
    "_handle_incorrect_order_id",
    "_handle_panel_status_error",
    "_is_batch_transport_error",
    "_is_order_panel_uid_mismatched",
    "_is_stale_status_update",
    "_mark_order_unknown",
    "next_order_status_seq",
    "_next_order_status_seq_with_epoch",
    "_record_plugin_start_state",
    "_retry_pending_completion_notifications",
    "_retry_pending_welcome_prompts",
    "_save_batch_failure_for_chunk",
    "_sync_single_order_status",
    "check_order_status",
    "current_status_restore_epoch",
    "is_order_panel_uid_mismatched",
    "notify_orders_restored",
    "start_order_checking",
    "sync_status_seq_floor",
]


def _record_plugin_start_state() -> None:
    with STATE_LOCK:
        state = load_autosmm_state()
        state["last_plugin_start_at"] = rt.now_str()
        save_autosmm_state(state)


def is_order_panel_uid_mismatched(
    order_record: Mapping[str, Any],
    cfg: Any,
    service_number: int,
) -> tuple[bool, str, str]:
    """Return True when a panel-tracked order belongs to a deleted or replaced panel."""
    order_panel_uid = str(order_record.get("panel_uid") or "").strip()
    if not order_panel_uid:
        return False, "", ""
    services = cfg.get("services") if isinstance(cfg, Mapping) else None
    service_raw = services.get(str(service_number)) if isinstance(services, Mapping) else None
    if not isinstance(service_raw, Mapping):
        return True, order_panel_uid, "<missing>"
    current_panel_uid = str(service_raw.get("panel_uid") or "").strip()
    if current_panel_uid and current_panel_uid != order_panel_uid:
        return True, order_panel_uid, current_panel_uid
    return False, order_panel_uid, current_panel_uid


_is_order_panel_uid_mismatched = is_order_panel_uid_mismatched


def _sync_single_order_status(c: Cardinal, order_record: dict[str, Any], background_sync: bool = False) -> None:
    if not order_record or _is_order_refundedish(order_record):
        return
    if str(order_record.get("status", "unknown") or "unknown").lower() != "pending":
        return

    panel_order_id = _safe_int(order_record.get("id_zakaz"))
    if panel_order_id is None:
        return
    service_number = int(order_record.get("service_number") or 1)
    order_id_funpay = str(order_record.get("order_id"))

    req_seq, req_epoch = _next_order_status_seq_with_epoch()
    mismatched, order_uid, current_uid = _is_order_panel_uid_mismatched(
        order_record,
        load_config(),
        service_number,
    )
    if mismatched:
        _mark_order_unknown(
            order_record,
            "panel_mismatch",
            f"service=#{service_number} order_panel_uid={order_uid} current_panel_uid={current_uid}",
            alert_reason=(
                f"панель #{service_number} удалена или заменена на другую; "
                f"статус заказа нужно проверить вручную"
            ),
            request_seq=req_seq,
            request_epoch=req_epoch,
            panel_status="manual_check",
        )
        return

    result = fetch_single_order_status(service_number, panel_order_id)
    if result.get("ok"):
        apply_status_result(
            c,
            order_record,
            result,
            background_sync=background_sync,
            request_seq=req_seq,
            request_epoch=req_epoch,
        )
        return

    error_code = result.get("error", "unknown")
    detail = result.get("detail", "")
    rt.logger.warning(
        f"STATUS CHECK RESULT: order=#{order_id_funpay}, service=#{service_number}, error={error_code}, detail={detail}"
    )
    _handle_panel_status_error(
        c,
        order_record,
        service_number,
        error_code,
        detail,
        background_sync=background_sync,
        request_seq=req_seq,
        request_epoch=req_epoch,
    )


def _is_batch_transport_error(error_code: Any) -> bool:
    return is_batch_transport_error(error_code)


def _save_batch_failure_for_chunk(chunk: list[dict[str, Any]], error_code: Any, detail: Any) -> None:
    save_batch_failure_for_chunk(chunk, error_code, detail)


def _fallback_chunk_to_single_status(
    c: Cardinal,
    chunk: list[dict[str, Any]],
    error_code: Any,
    detail: Any,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    fallback_chunk_to_single_status(
        c,
        chunk,
        error_code,
        detail,
        app_state=app_state,
        sync_single_fn=_sync_single_order_status,
    )


def _check_pending_orders_batch(
    c: Cardinal,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    check_pending_orders_batch(
        c,
        app_state=app_state,
        load_orders_fn=load_orders_data,
        config_loader=load_config,
        is_mismatched_fn=_is_order_panel_uid_mismatched,
        mark_unknown_fn=_mark_order_unknown,
        next_seq_epoch_fn=_next_order_status_seq_with_epoch,
        fetch_batch_fn=fetch_batch_order_status,
        sync_single_fn=_sync_single_order_status,
        apply_status_fn=apply_status_result,
        handle_error_fn=_handle_panel_status_error,
    )


def check_order_status(
    c: Cardinal,
    panel_order_id: int,
    buyer_chat_id: int,
    link: str,
    order_id_funpay: str,
    attempt: int = 1,
) -> None:
    """Perform a single status sync right after order creation; further checks run in batch."""
    del panel_order_id, buyer_chat_id, link, attempt
    order_record = get_order_data(order_id_funpay)
    if not order_record:
        rt.logger.warning(f"Order {order_id_funpay} not found during check_order_status.")
        return

    _sync_single_order_status(c, order_record)


def _retry_pending_completion_notifications(
    c: Cardinal,
    *,
    app_state: rt.AppState | None = None,
    now_monotonic: float | None = None,
) -> int:
    return retry_pending_completion_notifications(
        c,
        app_state=app_state,
        now_monotonic=now_monotonic,
        send_fn=send_completion_notification_if_needed,
        load_orders_fn=load_orders_data,
    )


def _retry_pending_welcome_prompts(
    c: Cardinal,
    *,
    app_state: rt.AppState | None = None,
    now_monotonic: float | None = None,
) -> int:
    return retry_pending_welcome_prompts(
        c,
        app_state=app_state,
        now_monotonic=now_monotonic,
        config_loader=load_config,
        deliver_fn=deliver_welcome_prompt,
        load_orders_fn=load_orders_data,
    )


def start_order_checking(
    c: Cardinal,
    *,
    app_state: rt.AppState | None = None,
    replay_inbox_fn: Callable[..., Any] | None = None,
    reconcile_orders_fn: Callable[..., Any] | None = None,
    check_telemetry_fn: Callable[..., Any] | None = None,
) -> None:
    """Run startup recovery sync followed by the periodic batch status polling loop."""
    run_order_checking_loop(
        c,
        app_state=app_state,
        record_start_fn=_record_plugin_start_state,
        run_funpay_sync_fn=run_funpay_status_sync,
        retry_completions_fn=_retry_pending_completion_notifications,
        retry_welcomes_fn=_retry_pending_welcome_prompts,
        check_batch_fn=_check_pending_orders_batch,
        check_telemetry_fn=check_telemetry_fn or maybe_notify_telemetry_guest_expiring,
        replay_inbox_fn=replay_inbox_fn,
        reconcile_orders_fn=reconcile_orders_fn,
    )


def _normalize_order_ref_for_lookup(raw_ref: Any) -> str:
    return str(raw_ref or "").strip().lstrip("#").upper()


def _caller_can_access_order(
    order_record: dict[str, Any],
    buyer_id: Any,
    buyer_chat_id: Any,
    access_checker: Any | None,
) -> bool:
    if buyer_id in (None, "") and buyer_chat_id in (None, ""):
        return False
    if callable(access_checker):
        return bool(access_checker(order_record, buyer_id, buyer_chat_id))
    rec_buyer_id = order_record.get("buyer_id")
    rec_chat_id = order_record.get("chat_id")
    buyer_match = (
        buyer_id not in (None, "")
        and rec_buyer_id not in (None, "")
        and str(rec_buyer_id) == str(buyer_id)
    )
    chat_match = (
        buyer_chat_id not in (None, "")
        and rec_chat_id not in (None, "")
        and str(rec_chat_id) == str(buyer_chat_id)
    )
    return bool(buyer_match or chat_match)


def _collect_matching_orders(
    all_orders: list[dict[str, Any]],
    fields: tuple[str, ...],
    ref: str,
    *,
    normalize_value: bool,
    buyer_id: Any,
    buyer_chat_id: Any,
    access_checker: Any | None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for order_record in all_orders:
        for field_name in fields:
            raw_val = order_record.get(field_name)
            value = _normalize_order_ref_for_lookup(raw_val) if normalize_value else str(raw_val or "").strip()
            if value and value == ref:
                if _caller_can_access_order(order_record, buyer_id, buyer_chat_id, access_checker):
                    result.append(order_record)
                break
    return result


def find_order_by_any_order_ref(
    raw_ref: Any,
    *,
    buyer_id: Any = None,
    buyer_chat_id: Any = None,
    access_checker: Any | None = None,
) -> dict[str, Any] | None:
    """Find a unique order matching either FunPay ID or panel ID without guessing on collisions."""
    ref = _normalize_order_ref_for_lookup(raw_ref)
    if not ref:
        return None
    all_orders = [order for order in load_orders_data() if isinstance(order, dict)]
    searches = (
        (("panel_order_id", "twiboost_id", "id_zakaz"), False),
        (("order_id", "order_id_funpay"), True),
    ) if ref.isascii() and ref.isdigit() else (
        (("order_id", "order_id_funpay"), True),
        (("panel_order_id", "twiboost_id", "id_zakaz"), False),
    )
    for field_group, should_normalize in searches:
        matches = _collect_matching_orders(
            all_orders,
            field_group,
            ref,
            normalize_value=should_normalize,
            buyer_id=buyer_id,
            buyer_chat_id=buyer_chat_id,
            access_checker=access_checker,
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            rt.logger.warning("ORDER REF AMBIGUOUS: ref=%s matched %s local records", ref, len(matches))
            return None
    return None
