"""Order status synchronization, single-order checks, and order reference lookup."""

from __future__ import annotations

import os
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Tuple

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import optional_float
from ..models import safe_float as _safe_float
from ..models import safe_int as _safe_int
from ..services import analytics
from ..services.currency import compute_order_profit_rub, normalize_currency_code
from ..services.notifications import (
    _send_completion_notification_if_needed,
    _send_manual_check_alert_once,
)
from ..services.telemetry import _maybe_notify_telemetry_guest_expiring
from ..storage.storage import (
    ORDERS_LOCK,
    STATE_LOCK,
    _load_autosmm_state,
    _save_autosmm_state,
    get_max_status_applied_seq,
    get_order_data,
    load_config,
    load_orders_data,
    update_order_fields,
)
from .buyer_delivery import _deliver_welcome_prompt
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_PANEL_CREATED,
)
from .funpay_sync import _run_funpay_status_sync
from .order_polling import (
    _NON_FALLBACK_BATCH_ERRORS,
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
from .panel_api import _fetch_batch_order_status, _fetch_single_order_status
from .panel_balances import get_cached_service_balance

INCORRECT_ORDER_ID_MAX_ATTEMPTS = 3

_SOFT_STATUS_ERRORS = (
    "timeout",
    "rate_limited",
    "network_error",
    "http_error",
    "invalid_json",
    "user_inactive",
    "service_inactive",
    "insufficient_funds",
    "unsupported_action",
)

__all__ = [
    "COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS",
    "COMPLETION_NOTIFY_RETRY_BASE_SECONDS",
    "COMPLETION_NOTIFY_RETRY_MAX_SECONDS",
    "INCORRECT_ORDER_ID_MAX_ATTEMPTS",
    "STATUS_BATCH_INTERVAL_SECONDS",
    "STATUS_BATCH_SIZE",
    "_NON_FALLBACK_BATCH_ERRORS",
    "_apply_status_result",
    "_check_pending_orders_batch",
    "_fallback_chunk_to_single_status",
    "_find_order_by_any_order_ref",
    "_handle_incorrect_order_id",
    "_handle_panel_status_error",
    "_is_batch_transport_error",
    "_is_order_panel_uid_mismatched",
    "_is_stale_status_update",
    "_mark_order_unknown",
    "_next_order_status_seq",
    "_next_order_status_seq_with_epoch",
    "_record_plugin_start_state",
    "_retry_pending_completion_notifications",
    "_retry_pending_welcome_prompts",
    "_save_batch_failure_for_chunk",
    "_sync_single_order_status",
    "check_order_status",
    "current_status_restore_epoch",
    "notify_orders_restored",
    "start_order_checking",
    "sync_status_seq_floor",
]


def current_status_restore_epoch(*, state: Optional[rt.AppState] = None) -> int:
    """Return the monotonic backup-restore generation counter for status polling."""
    seq_state = (state if state is not None else rt.STATE).order_seq
    with seq_state.lock:
        return seq_state.restore_epoch


def notify_orders_restored(
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    state: Optional[rt.AppState] = None,
) -> int:
    """Advance the restore epoch and resync status_applied_seq floor right after backup restore."""
    target_state = state if state is not None else rt.STATE
    seq_state = target_state.order_seq
    with seq_state.lock:
        seq_state.restore_epoch += 1
        sync_status_seq_floor(force=True, paths=paths, state=target_state)
        epoch = seq_state.restore_epoch
    with target_state.context_lock:
        target_state.status_restore_epoch = epoch
    return epoch


def sync_status_seq_floor(
    *,
    force: bool = False,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    state: Optional[rt.AppState] = None,
) -> int:
    """Seed the in-process sequence counter from the highest persisted status_applied_seq."""
    target_state = state if state is not None else rt.STATE
    seq_state = target_state.order_seq
    target_paths = paths if paths is not None else rt.PATHS
    raw_db = db_path if db_path is not None else target_paths.db_path
    db_key = os.path.normcase(os.path.abspath(str(raw_db))) if raw_db else None
    with seq_state.lock:
        if db_key and (force or seq_state.seeded_db != db_key):
            try:
                max_seq = get_max_status_applied_seq(db_path=raw_db, paths=target_paths)
                if max_seq > seq_state.counter:
                    seq_state.counter = max_seq
                seq_state.seeded_db = db_key
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                rt.logger.debug(f"Не удалось прочитать max status_applied_seq из БД: {exc}")
        return seq_state.counter


def _next_order_status_seq_with_epoch(*, state: Optional[rt.AppState] = None) -> Tuple[int, int]:
    target_state = state if state is not None else rt.STATE
    seq_state = target_state.order_seq
    with seq_state.lock:
        sync_status_seq_floor(state=target_state)
        seq_state.counter += 1
        return seq_state.counter, seq_state.restore_epoch


def _next_order_status_seq(*, state: Optional[rt.AppState] = None) -> int:
    seq, _epoch = _next_order_status_seq_with_epoch(state=state)
    return seq


def _is_stale_status_update(
    latest: Mapping[str, Any],
    *,
    mapped_status: Optional[str] = None,
    request_seq: Optional[int] = None,
    request_epoch: Optional[int] = None,
    allow_completed_regression: bool = False,
) -> Optional[str]:
    if request_epoch is not None:
        current_epoch = current_status_restore_epoch()
        if request_epoch != current_epoch:
            return f"restore_epoch_changed ({request_epoch} != {current_epoch})"
    last_applied_seq = _safe_int(latest.get("status_applied_seq")) or 0
    if request_seq is not None and request_seq < last_applied_seq:
        return f"stale_seq ({request_seq} < {last_applied_seq})"
    current_status = str(latest.get("status") or "").strip().lower()
    if (
        not allow_completed_regression
        and current_status == "completed"
        and mapped_status in (None, "pending", "unknown")
    ):
        return f"completed_regression ({current_status} -> {mapped_status})"
    return None


def _record_plugin_start_state() -> None:
    with STATE_LOCK:
        state = _load_autosmm_state()
        state["last_plugin_start_at"] = rt.now_str()
        _save_autosmm_state(state)


def _is_order_panel_uid_mismatched(
    order_record: Mapping[str, Any],
    cfg: Any,
    service_number: int,
) -> Tuple[bool, str, str]:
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


def _mark_order_unknown(
    order_record: Dict,
    stop_reason: str,
    log_detail: str,
    alert_reason: str = "не удалось подтвердить состояние заказа",
    *,
    request_seq: Optional[int] = None,
    request_epoch: Optional[int] = None,
    panel_status: Optional[str] = None,
) -> None:
    order_id_funpay = str(order_record.get("order_id"))
    fields: Dict[str, Any] = {
        "status": "unknown",
        "status_stop_reason": stop_reason,
        "status_last_error": stop_reason,
        "status_last_checked_at": rt.now_str(),
        "status_applied_seq": request_seq if request_seq is not None else _next_order_status_seq(),
    }
    if panel_status:
        fields["panel_status"] = panel_status
    with ORDERS_LOCK:
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            return
        stale_reason = _is_stale_status_update(
            latest,
            mapped_status="unknown",
            request_seq=request_seq,
            request_epoch=request_epoch,
        )
        if stale_reason:
            rt.logger.info(f"ORDER UNKNOWN SKIPPED ({stale_reason}): order=#{order_id_funpay}")
            return
        rt.logger.error(f"ORDER STATUS UNKNOWN: order=#{order_id_funpay}, reason={stop_reason}, detail={log_detail}")
        if not update_order_fields(order_id_funpay, **fields):
            rt.logger.error(f"ORDER STATUS UNKNOWN WRITE FAILED: order=#{order_id_funpay}")
            return
        order_record.update(latest)
        order_record.update(fields)
    _send_manual_check_alert_once(order_record, alert_reason)


def _resolve_status_currency(result: Mapping[str, Any], order_record: Mapping[str, Any]) -> str:
    raw_res_cur = result.get("currency")
    if raw_res_cur not in (None, ""):
        return normalize_currency_code(raw_res_cur)
    srv_num = _safe_int(order_record.get("service_number")) or 1
    srv_balance = get_cached_service_balance(srv_num)
    panel_currency = srv_balance.get("currency")
    if panel_currency not in (None, ""):
        return normalize_currency_code(panel_currency)
    return normalize_currency_code(order_record.get("currency") or "RUB")


def _build_status_progress_fields(
    mapped_status: str,
    result: Mapping[str, Any],
    latest: Mapping[str, Any],
    order_record: Mapping[str, Any],
) -> Dict[str, Any]:
    progress_fields: Dict[str, Any] = {"panel_status": mapped_status}
    remains_value = _safe_int(result.get("remains"))
    total_quantity = _safe_int(
        latest.get("total_quantity")
        or latest.get("quantity")
        or order_record.get("total_quantity")
        or order_record.get("quantity")
    ) or 0
    if remains_value is not None:
        progress_fields["left_quantity"] = max(0, remains_value)
        if total_quantity:
            done_quantity = max(0, total_quantity - progress_fields["left_quantity"])
            progress_fields["done_quantity"] = done_quantity
            progress_fields["progress_percent"] = int(max(0, min(100, round((done_quantity / total_quantity) * 100))))
    elif mapped_status == "completed" and total_quantity:
        progress_fields["done_quantity"] = total_quantity
        progress_fields["left_quantity"] = 0
        progress_fields["progress_percent"] = 100

    if mapped_status == "completed":
        progress_fields["buyer_flow_state"] = BUYER_STATE_COMPLETED
    elif mapped_status in ("fail", "canceled", "partial", "unknown"):
        progress_fields["buyer_flow_state"] = BUYER_STATE_FAILED
    else:
        progress_fields["buyer_flow_state"] = BUYER_STATE_PANEL_CREATED
    return progress_fields


def _build_status_financial_fields(
    fx_info: Optional[Mapping[str, Any]],
    latest: Mapping[str, Any],
    latest_initial: Mapping[str, Any],
    raw_lot_summa: Any,
) -> Dict[str, Any]:
    if fx_info is not None and fx_info.get("charge_known") is not False:
        latest_summa = latest.get("summa") if latest.get("summa") not in (None, "") else raw_lot_summa
        sale_unchanged = (
            latest.get("summa") == latest_initial.get("summa")
            and normalize_currency_code(latest.get("sale_currency"))
            == normalize_currency_code(latest_initial.get("sale_currency"))
        )
        return analytics.build_order_charge_fields(
            latest_summa,
            fx_info["spent"],
            sale_currency=latest.get("sale_currency"),
            currency=fx_info["currency"],
            net_profit=fx_info["net_profit"] if sale_unchanged else None,
            spent_rub=fx_info["spent_rub"],
            fx_rate_to_rub=fx_info["fx_rate_to_rub"],
            fallback_chistota=_safe_float(latest.get("chistota"), 0.0),
            charge_known=True,
        )
    existing_charge_known = (
        latest.get("charge_known") is True
        or optional_float(latest.get("spent_rub")) is not None
        or _safe_float(latest.get("spent"), 0.0) > 0.0
    )
    if existing_charge_known:
        return {}
    return {
        "charge_known": False,
        "spent_rub": None,
        "fx_rate_to_rub": None,
        "chistota": 0.0,
    }


_STATUS_MANUAL_ALERT_REASONS = {
    "partial": "заказ выполнен частично (partial)",
    "fail": "панель вернула ошибку выполнения заказа (fail)",
    "canceled": "заказ отменён на панели (canceled)",
    "unknown": "не удалось подтвердить состояние заказа",
}


def _dispatch_status_notifications(c: "Cardinal", order_record: Dict[str, Any], mapped_status: str) -> None:
    if mapped_status == "completed":
        _send_completion_notification_if_needed(c, order_record)
        return
    reason = _STATUS_MANUAL_ALERT_REASONS.get(mapped_status)
    if reason:
        _send_manual_check_alert_once(order_record, reason)


def _apply_status_result(
    c: "Cardinal",
    order_record: Dict,
    result: Dict,
    background_sync: bool = False,
    *,
    request_seq: Optional[int] = None,
    request_epoch: Optional[int] = None,
    allow_completed_regression: bool = False,
) -> None:
    del background_sync
    order_id_funpay = str(order_record.get("order_id"))
    latest_initial = get_order_data(order_id_funpay)
    if latest_initial is None or _is_order_refundedish(latest_initial):
        rt.logger.info(f"STATUS APPLY SKIPPED FOR REFUNDED/MISSING ORDER: order=#{order_id_funpay}")
        return

    mapped_status = str(result.get("status", "unknown") or "unknown").lower()
    charge = optional_float(result.get("charge"))
    currency = _resolve_status_currency(result, order_record)
    raw_lot_summa = (
        latest_initial.get("summa")
        if latest_initial.get("summa") not in (None, "")
        else order_record.get("summa")
    )

    fx_info: Optional[Dict[str, Any]] = None
    if charge is not None and charge >= 0:
        try:
            fx_info = compute_order_profit_rub(
                raw_lot_summa,
                charge,
                currency,
                sale_currency=latest_initial.get("sale_currency"),
            )
        except (ValueError, TypeError) as ex:
            rt.logger.error(f"Не удалось рассчитать затраты/профит для заказа #{order_id_funpay}: {ex}")

    with ORDERS_LOCK:
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            rt.logger.info(f"STATUS APPLY SKIPPED AFTER CONCURRENT REFUND: order=#{order_id_funpay}")
            return
        stale_reason = _is_stale_status_update(
            latest,
            mapped_status=mapped_status,
            request_seq=request_seq,
            request_epoch=request_epoch,
            allow_completed_regression=allow_completed_regression,
        )
        if stale_reason:
            rt.logger.info(f"STATUS APPLY SKIPPED ({stale_reason}): order=#{order_id_funpay}")
            return

        applied_seq = request_seq if request_seq is not None else _next_order_status_seq()
        now_text = rt.now_str()
        fields: Dict[str, Any] = {
            "status": mapped_status,
            "status_last_checked_at": now_text,
            "status_last_error": None,
            "incorrect_order_id_attempts": 0,
            "status_applied_seq": applied_seq,
            "updated_at": now_text,
            "status_stop_reason": "unknown_status" if mapped_status == "unknown" else None,
            **_build_status_progress_fields(mapped_status, result, latest, order_record),
            **_build_status_financial_fields(fx_info, latest, latest_initial, raw_lot_summa),
        }

        if not update_order_fields(order_id_funpay, **fields):
            rt.logger.error(f"STATUS WRITE FAILED: order=#{order_id_funpay}")
            return
        order_record.update(latest)
        order_record.update(fields)

    _dispatch_status_notifications(c, order_record, mapped_status)


def _handle_incorrect_order_id(
    order_record: Dict[str, Any],
    *,
    request_seq: Optional[int] = None,
    request_epoch: Optional[int] = None,
) -> None:
    """Retry bounded times on the order's assigned panel before stopping as unknown."""
    order_id_funpay = str(order_record.get("order_id"))
    reached_limit = False
    attempts = 0
    with ORDERS_LOCK:
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            return
        stale_reason = _is_stale_status_update(
            latest,
            mapped_status="unknown",
            request_seq=request_seq,
            request_epoch=request_epoch,
        )
        if stale_reason:
            rt.logger.info(f"INCORRECT ORDER ID SKIPPED ({stale_reason}): order=#{order_id_funpay}")
            return
        attempts = int(latest.get("incorrect_order_id_attempts", 0) or 0) + 1
        fields: Dict[str, Any] = {
            "incorrect_order_id_attempts": attempts,
            "status_last_error": "incorrect_order_id",
            "status_last_checked_at": rt.now_str(),
            "status_applied_seq": request_seq if request_seq is not None else _next_order_status_seq(),
        }
        if attempts >= INCORRECT_ORDER_ID_MAX_ATTEMPTS:
            reached_limit = True
            fields.update({"status": "unknown", "status_stop_reason": "incorrect_order_id"})
        if not update_order_fields(order_id_funpay, **fields):
            rt.logger.error(f"INCORRECT ORDER ID WRITE FAILED: order=#{order_id_funpay}")
            return
        order_record.update(latest)
        order_record.update(fields)

    if reached_limit:
        rt.logger.warning(
            f"ORDER STATUS STOPPED: order #{order_id_funpay} переведён в unknown после {attempts} попыток lookup по incorrect order id"
        )
        _send_manual_check_alert_once(order_record, "не удалось подтвердить состояние заказа")
    else:
        rt.logger.warning(
            f"ORDER STATUS RETRY: order #{order_id_funpay}, попытка {attempts}/{INCORRECT_ORDER_ID_MAX_ATTEMPTS}"
        )


def _handle_panel_status_error(
    c: "Cardinal",
    order_record: Dict,
    service_number: int,
    error_code: str,
    detail: Any,
    background_sync: bool = False,
    *,
    request_seq: Optional[int] = None,
    request_epoch: Optional[int] = None,
) -> None:
    del c, service_number, background_sync
    if error_code == "incorrect_order_id":
        _handle_incorrect_order_id(order_record, request_seq=request_seq, request_epoch=request_epoch)
        return
    if error_code in _SOFT_STATUS_ERRORS:
        order_id_funpay = str(order_record.get("order_id"))
        with ORDERS_LOCK:
            latest = get_order_data(order_id_funpay)
            if latest is None or _is_order_refundedish(latest):
                return
            if _is_stale_status_update(
                latest,
                mapped_status=None,
                request_seq=request_seq,
                request_epoch=request_epoch,
            ):
                return
            update_order_fields(
                order_id_funpay,
                status_last_error=error_code,
                status_last_checked_at=rt.now_str(),
            )
        return
    _mark_order_unknown(order_record, "status_unknown", detail, request_seq=request_seq, request_epoch=request_epoch)


def _sync_single_order_status(c: "Cardinal", order_record: Dict, background_sync: bool = False) -> None:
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

    result = _fetch_single_order_status(service_number, panel_order_id)
    if result.get("ok"):
        _apply_status_result(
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


def _save_batch_failure_for_chunk(chunk: List[Dict], error_code: Any, detail: Any) -> None:
    save_batch_failure_for_chunk(chunk, error_code, detail)


def _fallback_chunk_to_single_status(
    c: "Cardinal",
    chunk: List[Dict],
    error_code: Any,
    detail: Any,
    *,
    app_state: Optional[rt.AppState] = None,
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
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    check_pending_orders_batch(
        c,
        app_state=app_state,
        load_orders_fn=load_orders_data,
        config_loader=load_config,
        is_mismatched_fn=_is_order_panel_uid_mismatched,
        mark_unknown_fn=_mark_order_unknown,
        next_seq_epoch_fn=_next_order_status_seq_with_epoch,
        fetch_batch_fn=_fetch_batch_order_status,
        sync_single_fn=_sync_single_order_status,
        apply_status_fn=_apply_status_result,
        handle_error_fn=_handle_panel_status_error,
    )


def check_order_status(
    c: "Cardinal",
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
        rt.logger.warning(f"Заказ {order_id_funpay} не найден при check_order_status.")
        return

    _sync_single_order_status(c, order_record)


def _retry_pending_completion_notifications(
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
    now_monotonic: Optional[float] = None,
) -> int:
    return retry_pending_completion_notifications(
        c,
        app_state=app_state,
        now_monotonic=now_monotonic,
        send_fn=_send_completion_notification_if_needed,
        load_orders_fn=load_orders_data,
    )


def _retry_pending_welcome_prompts(
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
    now_monotonic: Optional[float] = None,
) -> int:
    return retry_pending_welcome_prompts(
        c,
        app_state=app_state,
        now_monotonic=now_monotonic,
        config_loader=load_config,
        deliver_fn=_deliver_welcome_prompt,
        load_orders_fn=load_orders_data,
    )


def start_order_checking(
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
    replay_inbox_fn: Optional[Callable[..., Any]] = None,
    reconcile_orders_fn: Optional[Callable[..., Any]] = None,
    check_telemetry_fn: Optional[Callable[..., Any]] = None,
) -> None:
    """Run startup recovery sync followed by the periodic batch status polling loop."""
    run_order_checking_loop(
        c,
        app_state=app_state,
        record_start_fn=_record_plugin_start_state,
        run_funpay_sync_fn=_run_funpay_status_sync,
        retry_completions_fn=_retry_pending_completion_notifications,
        retry_welcomes_fn=_retry_pending_welcome_prompts,
        check_batch_fn=_check_pending_orders_batch,
        check_telemetry_fn=check_telemetry_fn or _maybe_notify_telemetry_guest_expiring,
        replay_inbox_fn=replay_inbox_fn,
        reconcile_orders_fn=reconcile_orders_fn,
    )


def _normalize_order_ref_for_lookup(raw_ref: Any) -> str:
    return str(raw_ref or "").strip().lstrip("#").upper()


def _caller_can_access_order(
    order_record: Dict,
    buyer_id: Any,
    buyer_chat_id: Any,
    access_checker: Optional[Any],
) -> bool:
    if buyer_id in (None, "") and buyer_chat_id in (None, ""):
        return True
    if callable(access_checker):
        return bool(access_checker(order_record, buyer_id, buyer_chat_id))
    buyer_match = buyer_id not in (None, "") and str(order_record.get("buyer_id")) == str(buyer_id)
    chat_match = buyer_chat_id not in (None, "") and str(order_record.get("chat_id")) == str(buyer_chat_id)
    return bool(buyer_match or chat_match)


def _collect_matching_orders(
    all_orders: List[Dict],
    fields: Tuple[str, ...],
    ref: str,
    *,
    normalize_value: bool,
    buyer_id: Any,
    buyer_chat_id: Any,
    access_checker: Optional[Any],
) -> List[Dict]:
    result: List[Dict] = []
    for order_record in all_orders:
        for field_name in fields:
            raw_val = order_record.get(field_name)
            value = _normalize_order_ref_for_lookup(raw_val) if normalize_value else str(raw_val or "").strip()
            if value and value == ref:
                if _caller_can_access_order(order_record, buyer_id, buyer_chat_id, access_checker):
                    result.append(order_record)
                break
    return result


def _find_order_by_any_order_ref(
    raw_ref: Any,
    *,
    buyer_id: Any = None,
    buyer_chat_id: Any = None,
    access_checker: Optional[Any] = None,
) -> Optional[Dict]:
    """Find a unique order matching either FunPay ID or panel ID without guessing on collisions."""
    ref = _normalize_order_ref_for_lookup(raw_ref)
    if not ref:
        return None
    all_orders = [order for order in load_orders_data() if isinstance(order, dict)]
    searches = (
        (("panel_order_id", "twiboost_id", "id_zakaz"), False),
        (("order_id", "order_id_funpay"), True),
    ) if ref.isdigit() else (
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
