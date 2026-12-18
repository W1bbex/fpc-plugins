"""Order status polling, batch panel checks, and order reference lookup."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import (
    get_effective_funpay_status as _get_effective_funpay_status,
)
from ..models import (
    is_order_refundedish as _is_order_refundedish,
)
from ..models import (
    optional_float,
)
from ..models import (
    safe_float as _safe_float,
)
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
    BUYER_STATE_WAITING_LINK,
)
from .funpay_sync import FUNPAY_STATUS_SYNC_INTERVAL_SECONDS, _run_funpay_status_sync
from .panel_api import (
    _fetch_batch_order_status,
    _fetch_single_order_status,
)
from .panel_balances import get_cached_service_balance
from .panel_status_parser import _build_status_result_from_entry

STATUS_BATCH_SIZE = 50
STATUS_BATCH_INTERVAL_SECONDS = 300
INCORRECT_ORDER_ID_MAX_ATTEMPTS = 3
COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS = 5
COMPLETION_NOTIFY_RETRY_BASE_SECONDS = 60.0
COMPLETION_NOTIFY_RETRY_MAX_SECONDS = 3600.0

_STATUS_SEQ_LOCK = threading.RLock()
_STATUS_SEQ_COUNTER = 0
_STATUS_SEQ_SEEDED_DB: Optional[str] = None
_STATUS_RESTORE_EPOCH = 0


def current_status_restore_epoch() -> int:
    """Return the monotonic backup-restore generation counter for status polling."""
    with _STATUS_SEQ_LOCK:
        return _STATUS_RESTORE_EPOCH


def notify_orders_restored(
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    state: Optional[rt.AppState] = None,
) -> int:
    """Advance the restore epoch and resync status_applied_seq floor right after backup restore."""
    global _STATUS_RESTORE_EPOCH
    target_state = state if state is not None else rt.STATE
    with _STATUS_SEQ_LOCK:
        _STATUS_RESTORE_EPOCH += 1
        sync_status_seq_floor(force=True, paths=paths)
        epoch = _STATUS_RESTORE_EPOCH
    with target_state.context_lock:
        target_state.status_restore_epoch = epoch
    return epoch


def sync_status_seq_floor(
    *,
    force: bool = False,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Seed the in-process sequence counter from the highest persisted status_applied_seq."""
    global _STATUS_SEQ_COUNTER, _STATUS_SEQ_SEEDED_DB
    target_paths = paths if paths is not None else rt.PATHS
    raw_db = db_path if db_path is not None else target_paths.db_path
    db_key = os.path.normcase(os.path.abspath(str(raw_db))) if raw_db else None
    with _STATUS_SEQ_LOCK:
        if db_key and (force or _STATUS_SEQ_SEEDED_DB != db_key):
            try:
                max_seq = get_max_status_applied_seq(db_path=raw_db, paths=target_paths)
                if max_seq > _STATUS_SEQ_COUNTER:
                    _STATUS_SEQ_COUNTER = max_seq
                _STATUS_SEQ_SEEDED_DB = db_key
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                rt.logger.debug(f"Не удалось прочитать max status_applied_seq из БД: {exc}")
        return _STATUS_SEQ_COUNTER


def _next_order_status_seq_with_epoch() -> Tuple[int, int]:
    global _STATUS_SEQ_COUNTER
    with _STATUS_SEQ_LOCK:
        sync_status_seq_floor()
        _STATUS_SEQ_COUNTER += 1
        return _STATUS_SEQ_COUNTER, _STATUS_RESTORE_EPOCH


def _next_order_status_seq() -> int:
    seq, _epoch = _next_order_status_seq_with_epoch()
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
    order_id_funpay = str(order_record.get("order_id"))
    latest_initial = get_order_data(order_id_funpay)
    if latest_initial is None or _is_order_refundedish(latest_initial):
        rt.logger.info(f"STATUS APPLY SKIPPED FOR REFUNDED/MISSING ORDER: order=#{order_id_funpay}")
        return

    mapped_status = str(result.get("status", "unknown") or "unknown").lower()
    charge = optional_float(result.get("charge"))
    raw_res_cur = result.get("currency")
    if raw_res_cur not in (None, ""):
        currency = normalize_currency_code(raw_res_cur)
    else:
        srv_num = _safe_int(order_record.get("service_number")) or 1
        srv_balance = get_cached_service_balance(srv_num)
        panel_currency = srv_balance.get("currency")
        if panel_currency not in (None, ""):
            currency = normalize_currency_code(panel_currency)
        else:
            currency = normalize_currency_code(order_record.get("currency") or "RUB")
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

        fields = {
            "status": mapped_status,
            "status_last_checked_at": rt.now_str(),
            "status_last_error": None,
            "incorrect_order_id_attempts": 0,
            "status_applied_seq": applied_seq,
            "updated_at": rt.now_str(),
            **progress_fields,
        }
        fields["status_stop_reason"] = "unknown_status" if mapped_status == "unknown" else None
        if fx_info is not None and fx_info.get("charge_known") is not False:
            latest_summa = latest.get("summa") if latest.get("summa") not in (None, "") else raw_lot_summa
            spent_rub_val = fx_info["spent_rub"]
            sale_unchanged = (
                latest.get("summa") == latest_initial.get("summa")
                and normalize_currency_code(latest.get("sale_currency"))
                == normalize_currency_code(latest_initial.get("sale_currency"))
            )
            net_profit_val = fx_info["net_profit"] if sale_unchanged else None
            fields.update(
                analytics.build_order_charge_fields(
                    latest_summa,
                    fx_info["spent"],
                    sale_currency=latest.get("sale_currency"),
                    currency=fx_info["currency"],
                    net_profit=net_profit_val,
                    spent_rub=spent_rub_val,
                    fx_rate_to_rub=fx_info["fx_rate_to_rub"],
                    fallback_chistota=_safe_float(latest.get("chistota"), 0.0),
                    charge_known=True,
                )
            )
        else:
            existing_charge_known = (
                latest.get("charge_known") is True
                or optional_float(latest.get("spent_rub")) is not None
                or _safe_float(latest.get("spent"), 0.0) > 0.0
            )
            if not existing_charge_known:
                fields.update(
                    {
                        "charge_known": False,
                        "spent_rub": None,
                        "fx_rate_to_rub": None,
                        "chistota": 0.0,
                    }
                )

        if not update_order_fields(order_id_funpay, **fields):
            rt.logger.error(f"STATUS WRITE FAILED: order=#{order_id_funpay}")
            return
        order_record.update(latest)
        order_record.update(fields)

    if mapped_status == "completed":
        _send_completion_notification_if_needed(c, order_record)
    elif mapped_status == "partial":
        _send_manual_check_alert_once(order_record, "заказ выполнен частично (partial)")
    elif mapped_status == "fail":
        _send_manual_check_alert_once(order_record, "панель вернула ошибку выполнения заказа (fail)")
    elif mapped_status == "canceled":
        _send_manual_check_alert_once(order_record, "заказ отменён на панели (canceled)")
    elif mapped_status == "unknown":
        _send_manual_check_alert_once(order_record, "не удалось подтвердить состояние заказа")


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
            fields.update({
                "status": "unknown",
                "status_stop_reason": "incorrect_order_id",
            })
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
    rt.logger.warning(f"STATUS CHECK RESULT: order=#{order_id_funpay}, service=#{service_number}, error={error_code}, detail={detail}")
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
    return str(error_code or "").strip().lower() in ("timeout", "rate_limited", "network_error", "invalid_json", "http_error", "unknown")


def _save_batch_failure_for_chunk(chunk: List[Dict], error_code: Any, detail: Any) -> None:
    batch_error = f"batch_{str(error_code or 'unknown').strip().lower() or 'unknown'}"
    checked_at = rt.now_str()
    for order_record in chunk:
        order_id_funpay = str(order_record.get("order_id") or "")
        if not order_id_funpay:
            continue
        latest = get_order_data(order_id_funpay)
        if latest is None or _is_order_refundedish(latest):
            continue
        update_order_fields(order_id_funpay, status_last_error=batch_error, status_last_checked_at=checked_at)
        order_record["status_last_error"] = batch_error
        order_record["status_last_checked_at"] = checked_at
    rt.logger.warning(f"BATCH STATUS SOFT FAIL: error={batch_error}, detail={detail}")


_NON_FALLBACK_BATCH_ERRORS = frozenset({
    "invalid_api_key",
    "invalid_key",
    "missing_api_key",
    "user_inactive",
    "service_inactive",
})


def _fallback_chunk_to_single_status(
    c: "Cardinal",
    chunk: List[Dict],
    error_code: Any,
    detail: Any,
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    target_state = app_state if app_state is not None else rt.STATE
    _save_batch_failure_for_chunk(chunk, error_code, detail)
    normalized_error = str(error_code or "").strip().lower()
    if normalized_error in _NON_FALLBACK_BATCH_ERRORS:
        return
    for order_record in chunk:
        if not target_state.running:
            break
        try:
            _sync_single_order_status(c, order_record, background_sync=True)
        except Exception as ex:
            rt.logger.warning(
                f"SINGLE STATUS FALLBACK FAILED: order=#{order_record.get('order_id')}, error={ex}"
            )


def _check_pending_orders_batch(
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_data()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Ошибка при загрузке orders для batch status: {ex}")
        return

    pending_orders = [
        r for r in all_orders
        if str(r.get("status", "unknown") or "unknown").lower() == "pending"
        and not _is_order_refundedish(r)
        and _safe_int(r.get("id_zakaz")) is not None
    ]
    if not pending_orders:
        return

    grouped: Dict[int, List[Dict]] = {}
    for order_record in pending_orders:
        grouped.setdefault(int(order_record.get("service_number") or 1), []).append(order_record)

    for service_number, orders_group in grouped.items():
        if target_state.stop_event.is_set():
            return
        current_cfg = load_config()
        filtered_group: List[Dict] = []
        for candidate in orders_group:
            mismatched, order_uid, current_uid = _is_order_panel_uid_mismatched(
                candidate,
                current_cfg,
                service_number,
            )
            if mismatched:
                _mark_order_unknown(
                    candidate,
                    "panel_mismatch",
                    f"service=#{service_number} order_panel_uid={order_uid} current_panel_uid={current_uid}",
                    alert_reason=(
                        f"панель #{service_number} удалена или заменена на другую; "
                        f"статус заказа нужно проверить вручную"
                    ),
                    panel_status="manual_check",
                )
            else:
                filtered_group.append(candidate)
        if not filtered_group:
            continue
        for start_idx in range(0, len(filtered_group), STATUS_BATCH_SIZE):
            if target_state.stop_event.is_set():
                return
            chunk = filtered_group[start_idx:start_idx + STATUS_BATCH_SIZE]
            order_ids = [oid for oid in (_safe_int(r.get("id_zakaz")) for r in chunk) if oid is not None]
            if not order_ids:
                continue

            batch_seq, batch_epoch = _next_order_status_seq_with_epoch()
            result = _fetch_batch_order_status(service_number, order_ids)
            if target_state.stop_event.is_set():
                return
            if not result.get("ok"):
                error_code = result.get("error", "unknown")
                detail = result.get("detail", "")
                if _is_batch_transport_error(error_code):
                    rt.logger.warning(f"BATCH STATUS RETRY: service=#{service_number}, orders={order_ids}, error={error_code}, detail={detail}")
                    batch_seq, batch_epoch = _next_order_status_seq_with_epoch()
                    retry_result = _fetch_batch_order_status(service_number, order_ids)
                    if target_state.stop_event.is_set():
                        return
                    if not retry_result.get("ok"):
                        _fallback_chunk_to_single_status(
                            c,
                            chunk,
                            retry_result.get("error", error_code),
                            retry_result.get("detail", detail),
                            app_state=target_state,
                        )
                        continue
                    result = retry_result
                else:
                    _fallback_chunk_to_single_status(
                        c, chunk, error_code, detail, app_state=target_state
                    )
                    continue

            entries = result.get("entries", {}) or {}
            for order_record in chunk:
                if target_state.stop_event.is_set():
                    return
                order_oid = _safe_int(order_record.get("id_zakaz"))
                if order_oid is None:
                    continue
                order_key = str(order_oid)
                entry = entries.get(order_key)
                if entry is None:
                    rt.logger.warning(f"BATCH STATUS MISSING ENTRY: service=#{service_number}, order={order_key}. Перехожу на single status.")
                    _sync_single_order_status(c, order_record, background_sync=True)
                    continue

                entry_result = _build_status_result_from_entry(entry)
                if entry_result.get("ok"):
                    _apply_status_result(
                        c,
                        order_record,
                        entry_result,
                        background_sync=True,
                        request_seq=batch_seq,
                        request_epoch=batch_epoch,
                    )
                    continue

                entry_error = entry_result.get("error", "unknown")
                rt.logger.warning(
                    f"BATCH STATUS ENTRY ERROR: order={order_record.get('order_id')}, "
                    f"service=#{service_number}, error={entry_error}, detail={entry_result.get('detail')}"
                )
                _handle_panel_status_error(
                    c,
                    order_record,
                    service_number,
                    entry_error,
                    entry_result.get("detail", ""),
                    background_sync=True,
                    request_seq=batch_seq,
                    request_epoch=batch_epoch,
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
    """Retry buyer completion notifications for completed open orders that failed to deliver."""
    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_data()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Ошибка при загрузке orders для доотправки completion-уведомлений: {ex}")
        return 0

    candidates: List[Dict[str, Any]] = []
    candidate_ids = set()
    for order_record in all_orders:
        if not isinstance(order_record, dict):
            continue
        order_id = str(order_record.get("order_id") or "").strip()
        if not order_id:
            continue
        if str(order_record.get("status") or "").strip().lower() != "completed":
            continue
        if bool(order_record.get("completed_notification_sent", False)):
            continue
        if _is_order_refundedish(order_record) or _get_effective_funpay_status(order_record) != "open":
            continue
        if order_record.get("chat_id") in (None, ""):
            continue
        candidates.append(order_record)
        candidate_ids.add(order_id)

    with target_state.context_lock:
        stale_ids = [oid for oid in target_state.completion_notify_retries if oid not in candidate_ids]
        for stale_id in stale_ids:
            target_state.completion_notify_retries.pop(stale_id, None)

    if not candidates:
        return 0

    now_ts = time.monotonic() if now_monotonic is None else float(now_monotonic)
    delivered = 0
    for order_record in candidates:
        if not target_state.running or target_state.stop_event.is_set():
            break
        notify_state = str(order_record.get("completion_notify_state") or "").strip().lower()
        lease_until = optional_float(order_record.get("completion_notify_lease_until")) or 0.0
        if notify_state == "sending" and time.time() < lease_until:
            continue
        order_id = str(order_record.get("order_id") or "").strip()
        with target_state.context_lock:
            retry_info = dict(target_state.completion_notify_retries.get(order_id) or {})
        prev_attempts = int(retry_info.get("attempts", 0) or 0)
        if prev_attempts >= COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS:
            continue
        if now_ts < float(retry_info.get("next_retry_at", 0.0) or 0.0):
            continue

        sent = _send_completion_notification_if_needed(c, order_record)
        if sent is True or bool(order_record.get("completed_notification_sent", False)):
            with target_state.context_lock:
                target_state.completion_notify_retries.pop(order_id, None)
            delivered += 1
            continue

        latest = get_order_data(order_id)
        if (
            latest is None
            or bool(latest.get("completed_notification_sent", False))
            or _is_order_refundedish(latest)
            or _get_effective_funpay_status(latest) != "open"
            or str(latest.get("status") or "").strip().lower() != "completed"
        ):
            with target_state.context_lock:
                target_state.completion_notify_retries.pop(order_id, None)
            continue

        attempts = prev_attempts + 1
        backoff = min(
            COMPLETION_NOTIFY_RETRY_MAX_SECONDS,
            COMPLETION_NOTIFY_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
        )
        with target_state.context_lock:
            target_state.completion_notify_retries[order_id] = {
                "attempts": attempts,
                "next_retry_at": now_ts + backoff,
            }

    return delivered


def _retry_pending_welcome_prompts(
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
    now_monotonic: Optional[float] = None,
) -> int:
    """Retry initial payment/link prompts for open orders awaiting a buyer link after send failure."""
    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_data()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Ошибка при загрузке orders для доотправки приветствий: {ex}")
        return 0

    candidates: List[Dict[str, Any]] = []
    candidate_ids = set()
    for order_record in all_orders:
        if not isinstance(order_record, dict):
            continue
        order_id = str(order_record.get("order_id") or "").strip()
        if not order_id:
            continue
        if bool(order_record.get("welcome_prompt_sent", False)):
            continue
        if not order_record.get("welcome_prompt_pending"):
            if not (
                "welcome_prompt_pending" not in order_record
                and order_record.get("chat_id") in (None, "")
                and order_record.get("buyer_flow_state") == BUYER_STATE_WAITING_LINK
                and _get_effective_funpay_status(order_record) == "open"
                and (_safe_int(order_record.get("service_id")) or 0) > 0
            ):
                continue
            update_order_fields(order_id, welcome_prompt_pending=True)
        candidates.append(order_record)
        candidate_ids.add(order_id)

    with target_state.context_lock:
        stale_ids = [oid for oid in target_state.welcome_prompt_retries if oid not in candidate_ids]
        for stale_id in stale_ids:
            target_state.welcome_prompt_retries.pop(stale_id, None)

    if not candidates:
        return 0

    now_ts = time.monotonic() if now_monotonic is None else float(now_monotonic)
    cfg = load_config()
    delivered = 0
    for order_record in candidates:
        if not target_state.running or target_state.stop_event.is_set():
            break
        order_id = str(order_record.get("order_id") or "").strip()
        with target_state.context_lock:
            retry_info = dict(target_state.welcome_prompt_retries.get(order_id) or {})
        prev_attempts = int(retry_info.get("attempts", 0) or 0)
        if prev_attempts >= COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS:
            continue
        if now_ts < float(retry_info.get("next_retry_at", 0.0) or 0.0):
            continue

        with rt.get_order_lock(order_id, state=target_state):
            latest = get_order_data(order_id)
            if (
                latest is None
                or not bool(latest.get("welcome_prompt_pending", False))
                or bool(latest.get("welcome_prompt_sent", False))
            ):
                with target_state.context_lock:
                    target_state.welcome_prompt_retries.pop(order_id, None)
                continue

            flow_state = str(latest.get("buyer_flow_state") or "").strip().lower()
            fp_status = _get_effective_funpay_status(latest)
            if (
                _is_order_refundedish(latest)
                or fp_status not in (None, "open")
                or flow_state != BUYER_STATE_WAITING_LINK
            ):
                update_order_fields(order_id, welcome_prompt_pending=False)
                with target_state.context_lock:
                    target_state.welcome_prompt_retries.pop(order_id, None)
                continue

        try:
            if not _deliver_welcome_prompt(c, order_id, cfg, app_state=target_state):
                continue
            with target_state.context_lock:
                target_state.welcome_prompt_retries.pop(order_id, None)
            delivered += 1
        except Exception as exc:
            attempts = prev_attempts + 1
            backoff = min(
                COMPLETION_NOTIFY_RETRY_MAX_SECONDS,
                COMPLETION_NOTIFY_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
            )
            with target_state.context_lock:
                target_state.welcome_prompt_retries[order_id] = {
                    "attempts": attempts,
                    "next_retry_at": now_ts + backoff,
                }
            rt.logger.warning(f"Повторная отправка приветствия по заказу #{order_id} не удалась: {exc}")

    return delivered


def start_order_checking(
    c: "Cardinal",
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Run startup recovery sync followed by the periodic batch status polling loop."""
    target_state = app_state if app_state is not None else rt.STATE
    rt.logger.info("Запуск batch status мониторинга pending-заказов")
    _record_plugin_start_state()

    try:
        _run_funpay_status_sync(c, recovery=True, app_state=target_state)
    except Exception as ex:
        rt.logger.error(f"Ошибка в recovery-check funpay status: {ex}")

    try:
        from .funpay_events import reconcile_missed_funpay_orders, replay_pending_inbox_events

        replay_pending_inbox_events(c, app_state=target_state)
        reconcile_missed_funpay_orders(c, app_state=target_state)
    except Exception as ex:
        rt.logger.error(f"Ошибка в стартовой синхронизации inbox/заказов: {ex}")

    last_funpay_status_sync_ts = time.time()

    while target_state.running and not target_state.stop_event.is_set():
        try:
            from .funpay_events import replay_pending_inbox_events

            replay_pending_inbox_events(c, app_state=target_state)
        except Exception as ex:
            rt.logger.error(f"Ошибка при воспроизведении event_inbox: {ex}")
        if not target_state.running or target_state.stop_event.is_set():
            break

        try:
            _retry_pending_completion_notifications(c, app_state=target_state)
        except Exception as ex:
            rt.logger.error(f"Ошибка при повторной отправке completion-уведомлений: {ex}")
        if not target_state.running or target_state.stop_event.is_set():
            break

        try:
            _retry_pending_welcome_prompts(c, app_state=target_state)
        except Exception as ex:
            rt.logger.error(f"Ошибка при повторной отправке приветствий покупателям: {ex}")
        if not target_state.running or target_state.stop_event.is_set():
            break

        try:
            _check_pending_orders_batch(c, app_state=target_state)
        except Exception as ex:
            rt.logger.error(f"Ошибка в batch status мониторинге: {ex}")
        if not target_state.running or target_state.stop_event.is_set():
            break

        rt.prune_stale_contexts(state=target_state)

        try:
            if time.time() - last_funpay_status_sync_ts >= FUNPAY_STATUS_SYNC_INTERVAL_SECONDS:
                from .funpay_events import reconcile_missed_funpay_orders

                _run_funpay_status_sync(c, recovery=False, app_state=target_state)
                reconcile_missed_funpay_orders(c, app_state=target_state)
                last_funpay_status_sync_ts = time.time()
        except Exception as ex:
            rt.logger.error(f"Ошибка в background funpay status sync: {ex}")

        try:
            _maybe_notify_telemetry_guest_expiring(c)
        except Exception as ex:
            rt.logger.error(f"Ошибка проверки гостевого режима телеметрии: {ex}")

        rt.wait_with_stop(STATUS_BATCH_INTERVAL_SECONDS, step=1.0, state=target_state)


def _normalize_order_ref_for_lookup(raw_ref: Any) -> str:
    return str(raw_ref or "").strip().lstrip("#").upper()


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

    def _caller_can_access(order_record: Dict) -> bool:
        if buyer_id in (None, "") and buyer_chat_id in (None, ""):
            return True
        if callable(access_checker):
            return bool(access_checker(order_record, buyer_id, buyer_chat_id))
        buyer_match = buyer_id not in (None, "") and str(order_record.get("buyer_id")) == str(buyer_id)
        chat_match = buyer_chat_id not in (None, "") and str(order_record.get("chat_id")) == str(buyer_chat_id)
        return bool(buyer_match or chat_match)

    def _collect_matches(fields: Tuple[str, ...], normalize_value: bool) -> List[Dict]:
        result: List[Dict] = []
        for order_record in all_orders:
            for field_name in fields:
                raw_val = order_record.get(field_name)
                value = _normalize_order_ref_for_lookup(raw_val) if normalize_value else str(raw_val or "").strip()
                if value and value == ref:
                    if _caller_can_access(order_record):
                        result.append(order_record)
                    break
        return result

    searches = (
        (("panel_order_id", "twiboost_id", "id_zakaz"), False),
        (("order_id", "order_id_funpay"), True),
    ) if ref.isdigit() else (
        (("order_id", "order_id_funpay"), True),
        (("panel_order_id", "twiboost_id", "id_zakaz"), False),
    )
    for field_group, should_normalize in searches:
        matches = _collect_matches(field_group, should_normalize)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            rt.logger.warning("ORDER REF AMBIGUOUS: ref=%s matched %s local records", ref, len(matches))
            return None
    return None
