"""Status update sequencing, persistence, and error handling for AutoSMM panel polling."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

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
    send_completion_notification_if_needed,
    send_manual_check_alert_once,
)
from ..storage.storage import (
    ORDERS_LOCK,
    get_max_status_applied_seq,
    get_order_data,
    update_order_fields,
)
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_PANEL_CREATED,
)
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

_STATUS_MANUAL_ALERT_REASONS = {
    "partial": "заказ выполнен частично (partial)",
    "fail": "панель вернула ошибку выполнения заказа (fail)",
    "canceled": "заказ отменён на панели (canceled)",
    "unknown": "не удалось подтвердить состояние заказа",
}


def current_status_restore_epoch(*, state: rt.AppState | None = None) -> int:
    """Return the monotonic backup-restore generation counter for status polling."""
    seq_state = (state if state is not None else rt.STATE).order_seq
    with seq_state.lock:
        return seq_state.restore_epoch


def _read_max_status_seq(raw_db: Any, target_paths: rt.AutoSMMPaths) -> int | None:
    """Query the highest persisted status_applied_seq outside seq_state.lock."""
    try:
        return get_max_status_applied_seq(db_path=raw_db, paths=target_paths)
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        rt.logger.debug(f"Failed to read max status_applied_seq from DB: {exc}")
        return None


def notify_orders_restored(
    *,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> int:
    """Advance the restore epoch and resync status_applied_seq floor right after backup restore."""
    target_state = state if state is not None else rt.STATE
    target_paths = paths if paths is not None else rt.PATHS
    seq_state = target_state.order_seq
    raw_db = target_paths.db_path
    db_key = os.path.normcase(os.path.abspath(str(raw_db))) if raw_db else None
    max_seq = _read_max_status_seq(raw_db, target_paths) if db_key else None
    with seq_state.lock:
        seq_state.restore_epoch += 1
        if max_seq is not None:
            if max_seq > seq_state.counter:
                seq_state.counter = max_seq
            seq_state.seeded_db = db_key
        else:
            seq_state.seeded_db = None
        epoch = seq_state.restore_epoch
    with target_state.context_lock:
        target_state.status_restore_epoch = epoch
    return epoch


def sync_status_seq_floor(
    *,
    force: bool = False,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> int:
    """Seed the in-process sequence counter from the highest persisted status_applied_seq."""
    target_state = state if state is not None else rt.STATE
    seq_state = target_state.order_seq
    target_paths = paths if paths is not None else rt.PATHS
    raw_db = db_path if db_path is not None else target_paths.db_path
    db_key = os.path.normcase(os.path.abspath(str(raw_db))) if raw_db else None
    with seq_state.lock:
        if not db_key or (not force and seq_state.seeded_db == db_key):
            return seq_state.counter
        observed_epoch = seq_state.restore_epoch
    # Keep DB reads strictly outside seq_state.lock so seq_state.lock stays a leaf lock
    # and cannot form an ABBA cycle with ORDERS_LOCK / db.get_db_lock().
    max_seq = _read_max_status_seq(raw_db, target_paths)
    with seq_state.lock:
        if max_seq is not None and (force or seq_state.seeded_db != db_key or seq_state.restore_epoch == observed_epoch):
            if max_seq > seq_state.counter:
                seq_state.counter = max_seq
            seq_state.seeded_db = db_key
        return seq_state.counter


def next_order_status_seq_with_epoch(*, state: rt.AppState | None = None) -> tuple[int, int]:
    """Allocate the next monotonic status sequence number paired with the current restore epoch."""
    target_state = state if state is not None else rt.STATE
    seq_state = target_state.order_seq
    raw_db = rt.PATHS.db_path
    db_key = os.path.normcase(os.path.abspath(str(raw_db))) if raw_db else None
    for _attempt in range(3):
        with seq_state.lock:
            if not db_key or seq_state.seeded_db == db_key:
                seq_state.counter += 1
                return seq_state.counter, seq_state.restore_epoch
            observed_epoch = seq_state.restore_epoch
        max_seq = _read_max_status_seq(raw_db, rt.PATHS)
        with seq_state.lock:
            if seq_state.restore_epoch != observed_epoch:
                continue
            if max_seq is not None:
                if max_seq > seq_state.counter:
                    seq_state.counter = max_seq
                seq_state.seeded_db = db_key
            seq_state.counter += 1
            return seq_state.counter, seq_state.restore_epoch
    with seq_state.lock:
        seq_state.counter += 1
        return seq_state.counter, seq_state.restore_epoch


def next_order_status_seq(*, state: rt.AppState | None = None) -> int:
    """Allocate the next monotonic status sequence number."""
    seq, _epoch = next_order_status_seq_with_epoch(state=state)
    return seq


def is_stale_status_update(
    latest: Mapping[str, Any],
    *,
    mapped_status: str | None = None,
    request_seq: int | None = None,
    request_epoch: int | None = None,
    allow_completed_regression: bool = False,
) -> str | None:
    """Return a non-empty reason string if applying this update would regress or race persisted state."""
    if request_epoch is not None:
        current_epoch = current_status_restore_epoch()
        if request_epoch != current_epoch:
            return f"restore_epoch_changed ({request_epoch} != {current_epoch})"
    last_applied_seq = _safe_int(latest.get("status_applied_seq")) or 0
    if request_seq is not None and request_seq <= last_applied_seq:
        return f"stale_seq ({request_seq} <= {last_applied_seq})"
    current_status = str(latest.get("status") or "").strip().lower()
    if (
        not allow_completed_regression
        and current_status in ("completed", "canceled", "fail")
        and mapped_status in (None, "pending", "unknown")
    ):
        return f"terminal_regression ({current_status} -> {mapped_status})"
    return None


def mark_order_unknown(
    order_record: dict[str, Any],
    stop_reason: str,
    log_detail: str,
    alert_reason: str = "не удалось подтвердить состояние заказа",
    *,
    request_seq: int | None = None,
    request_epoch: int | None = None,
    panel_status: str | None = None,
) -> None:
    """Transition an order to `unknown`, persist the stop reason, and alert the admin once."""
    order_id_funpay = str(order_record.get("order_id"))
    fields: dict[str, Any] = {
        "status": "unknown",
        "status_stop_reason": stop_reason,
        "status_last_error": stop_reason,
        "status_last_checked_at": rt.now_str(),
        "status_applied_seq": request_seq if request_seq is not None else next_order_status_seq(),
    }
    if panel_status:
        fields["panel_status"] = panel_status
    with ORDERS_LOCK:
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            return
        stale_reason = is_stale_status_update(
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
    send_manual_check_alert_once(order_record, alert_reason)


def _resolve_status_currency(result: Mapping[str, Any], order_record: Mapping[str, Any]) -> str:
    raw_res_cur = result.get("currency")
    if raw_res_cur not in (None, ""):
        return normalize_currency_code(raw_res_cur)
    srv_num = _safe_int(order_record.get("service_number")) or 1
    panel_currency = get_cached_service_balance(srv_num).get("currency")
    if panel_currency not in (None, ""):
        return normalize_currency_code(panel_currency)
    return normalize_currency_code(order_record.get("currency") or "RUB")


def _build_status_progress_fields(
    mapped_status: str,
    result: Mapping[str, Any],
    latest: Mapping[str, Any],
    order_record: Mapping[str, Any],
) -> dict[str, Any]:
    progress_fields: dict[str, Any] = {"panel_status": mapped_status}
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
    fx_info: Mapping[str, Any] | None,
    latest: Mapping[str, Any],
    latest_initial: Mapping[str, Any],
    raw_lot_summa: Any,
) -> dict[str, Any]:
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
    return {"charge_known": False, "spent_rub": None, "fx_rate_to_rub": None, "chistota": 0.0}


def _dispatch_status_notifications(c: Cardinal, order_record: dict[str, Any], mapped_status: str) -> None:
    if mapped_status == "completed":
        send_completion_notification_if_needed(c, order_record)
        return
    reason = _STATUS_MANUAL_ALERT_REASONS.get(mapped_status)
    if reason:
        send_manual_check_alert_once(order_record, reason)


def apply_status_result(
    c: Cardinal,
    order_record: dict[str, Any],
    result: dict[str, Any],
    background_sync: bool = False,
    *,
    request_seq: int | None = None,
    request_epoch: int | None = None,
    allow_completed_regression: bool = False,
) -> None:
    """Persist a panel status poll result atomically and trigger follow-up notifications."""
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

    fx_info: dict[str, Any] | None = None
    if charge is not None and charge >= 0:
        try:
            fx_info = compute_order_profit_rub(
                raw_lot_summa,
                charge,
                currency,
                sale_currency=latest_initial.get("sale_currency"),
            )
        except (ValueError, TypeError, ArithmeticError) as ex:
            rt.logger.error(f"Failed to compute cost/profit for order #{order_id_funpay}: {ex}")

    with ORDERS_LOCK:
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            rt.logger.info(f"STATUS APPLY SKIPPED AFTER CONCURRENT REFUND: order=#{order_id_funpay}")
            return
        stale_reason = is_stale_status_update(
            latest,
            mapped_status=mapped_status,
            request_seq=request_seq,
            request_epoch=request_epoch,
            allow_completed_regression=allow_completed_regression,
        )
        if stale_reason:
            rt.logger.info(f"STATUS APPLY SKIPPED ({stale_reason}): order=#{order_id_funpay}")
            return

        applied_seq = request_seq if request_seq is not None else next_order_status_seq()
        now_text = rt.now_str()
        fields: dict[str, Any] = {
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


def handle_incorrect_order_id(
    order_record: dict[str, Any],
    *,
    request_seq: int | None = None,
    request_epoch: int | None = None,
) -> None:
    """Retry bounded times on the order's assigned panel before stopping as unknown."""
    order_id_funpay = str(order_record.get("order_id"))
    reached_limit = False
    attempts = 0
    with ORDERS_LOCK:
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            return
        stale_reason = is_stale_status_update(
            latest,
            mapped_status="unknown",
            request_seq=request_seq,
            request_epoch=request_epoch,
        )
        if stale_reason:
            rt.logger.info(f"INCORRECT ORDER ID SKIPPED ({stale_reason}): order=#{order_id_funpay}")
            return
        attempts = int(latest.get("incorrect_order_id_attempts", 0) or 0) + 1
        fields: dict[str, Any] = {
            "incorrect_order_id_attempts": attempts,
            "status_last_error": "incorrect_order_id",
            "status_last_checked_at": rt.now_str(),
            "status_applied_seq": request_seq if request_seq is not None else next_order_status_seq(),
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
            f"ORDER STATUS STOPPED: order #{order_id_funpay} marked unknown after {attempts} incorrect order id attempts"
        )
        send_manual_check_alert_once(order_record, "не удалось подтвердить состояние заказа")
    else:
        rt.logger.warning(
            f"ORDER STATUS RETRY: order #{order_id_funpay}, attempt {attempts}/{INCORRECT_ORDER_ID_MAX_ATTEMPTS}"
        )


def handle_panel_status_error(
    c: Cardinal,
    order_record: dict[str, Any],
    service_number: int,
    error_code: str,
    detail: Any,
    background_sync: bool = False,
    *,
    request_seq: int | None = None,
    request_epoch: int | None = None,
) -> None:
    """Apply soft/retryable status errors or escalate permanent errors to manual check."""
    del c, service_number, background_sync
    if error_code == "incorrect_order_id":
        handle_incorrect_order_id(order_record, request_seq=request_seq, request_epoch=request_epoch)
        return
    if error_code in _SOFT_STATUS_ERRORS:
        order_id_funpay = str(order_record.get("order_id"))
        with ORDERS_LOCK:
            latest = get_order_data(order_id_funpay)
            if latest is None or _is_order_refundedish(latest):
                return
            if is_stale_status_update(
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
    mark_order_unknown(order_record, "status_unknown", detail, request_seq=request_seq, request_epoch=request_epoch)
