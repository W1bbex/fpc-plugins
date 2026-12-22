"""Batch order status polling, single-status fallback, and monitoring loop."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import Any

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import safe_int as _safe_int
from ..storage.storage import (
    ORDERS_LOCK,
    get_order_data,
    load_config,
    load_orders_data,
    update_order_fields,
)
from .funpay_sync import FUNPAY_STATUS_SYNC_INTERVAL_SECONDS
from .panel_status_parser import build_status_result_from_entry

STATUS_BATCH_SIZE = 50
STATUS_BATCH_INTERVAL_SECONDS = 300

NON_FALLBACK_BATCH_ERRORS = frozenset({
    "invalid_api_key",
    "invalid_key",
    "missing_api_key",
    "rate_limited",
    "user_inactive",
    "service_inactive",
})


def is_batch_transport_error(error_code: Any) -> bool:
    """Return True for transient transport errors eligible for an immediate batch retry."""
    return str(error_code or "").strip().lower() in (
        "timeout",
        "network_error",
        "invalid_json",
        "http_error",
        "unknown",
    )


def save_batch_failure_for_chunk(chunk: list[dict[str, Any]], error_code: Any, detail: Any) -> None:
    """Record a soft batch status check failure across all active orders in a chunk."""
    batch_error = f"batch_{str(error_code or 'unknown').strip().lower() or 'unknown'}"
    checked_at = rt.now_str()
    for order_record in chunk:
        order_id_funpay = str(order_record.get("order_id") or "")
        if not order_id_funpay:
            continue
        with ORDERS_LOCK:
            latest = get_order_data(order_id_funpay)
            if (
                latest is None
                or _is_order_refundedish(latest)
                or str(latest.get("status") or "").strip().lower() == "completed"
            ):
                continue
            if not update_order_fields(order_id_funpay, status_last_error=batch_error, status_last_checked_at=checked_at):
                continue
            order_record["status_last_error"] = batch_error
            order_record["status_last_checked_at"] = checked_at
    rt.logger.warning(f"BATCH STATUS SOFT FAIL: error={batch_error}, detail={detail}")


def fallback_chunk_to_single_status(
    c: Any,
    chunk: list[dict[str, Any]],
    error_code: Any,
    detail: Any,
    *,
    app_state: rt.AppState | None = None,
    sync_single_fn: Callable[..., None],
) -> None:
    """Persist batch error metadata and fall back to per-order status requests when allowed."""
    target_state = app_state if app_state is not None else rt.STATE
    save_batch_failure_for_chunk(chunk, error_code, detail)
    normalized_error = str(error_code or "").strip().lower()
    if normalized_error in NON_FALLBACK_BATCH_ERRORS:
        return
    for order_record in chunk:
        if not target_state.running:
            break
        try:
            sync_single_fn(c, order_record, background_sync=True)
        except Exception as ex:
            rt.logger.warning(
                f"SINGLE STATUS FALLBACK FAILED: order=#{order_record.get('order_id')}, error={ex}"
            )


def _group_pending_orders_by_service(all_orders: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for order_record in all_orders:
        if (
            str(order_record.get("status", "unknown") or "unknown").lower() == "pending"
            and not _is_order_refundedish(order_record)
            and _safe_int(order_record.get("id_zakaz")) is not None
        ):
            grouped.setdefault(int(order_record.get("service_number") or 1), []).append(order_record)
    return grouped


def _filter_group_for_panel_uid(
    orders_group: list[dict[str, Any]],
    cfg: Any,
    service_number: int,
    *,
    is_mismatched_fn: Callable[..., tuple[bool, str, str]],
    mark_unknown_fn: Callable[..., None],
    next_seq_epoch_fn: Callable[[], tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for candidate in orders_group:
        mismatched, order_uid, current_uid = is_mismatched_fn(candidate, cfg, service_number)
        if mismatched:
            seq_kwargs: dict[str, int] = {}
            if next_seq_epoch_fn is not None:
                req_seq, req_epoch = next_seq_epoch_fn()
                seq_kwargs["request_seq"] = req_seq
                seq_kwargs["request_epoch"] = req_epoch
            mark_unknown_fn(
                candidate,
                "panel_mismatch",
                f"service=#{service_number} order_panel_uid={order_uid} current_panel_uid={current_uid}",
                alert_reason=(
                    f"панель #{service_number} удалена или заменена на другую; "
                    f"статус заказа нужно проверить вручную"
                ),
                panel_status="manual_check",
                **seq_kwargs,
            )
        else:
            filtered.append(candidate)
    return filtered


def _fetch_batch_chunk_with_retry(
    c: Any,
    service_number: int,
    chunk: list[dict[str, Any]],
    order_ids: list[int],
    target_state: rt.AppState,
    *,
    next_seq_epoch_fn: Callable[[], tuple[int, int]],
    fetch_batch_fn: Callable[[int, list[int]], dict[str, Any]],
    sync_single_fn: Callable[..., None],
) -> tuple[dict[str, Any], int, int] | None:
    batch_seq, batch_epoch = next_seq_epoch_fn()
    result = fetch_batch_fn(service_number, order_ids)
    if target_state.stop_event.is_set():
        return None
    if result.get("ok"):
        return result, batch_seq, batch_epoch

    error_code = result.get("error", "unknown")
    detail = result.get("detail", "")
    if not is_batch_transport_error(error_code):
        fallback_chunk_to_single_status(
            c, chunk, error_code, detail, app_state=target_state, sync_single_fn=sync_single_fn
        )
        return None

    rt.logger.warning(
        f"BATCH STATUS RETRY: service=#{service_number}, orders={order_ids}, error={error_code}, detail={detail}"
    )
    batch_seq, batch_epoch = next_seq_epoch_fn()
    retry_result = fetch_batch_fn(service_number, order_ids)
    if target_state.stop_event.is_set():
        return None
    if retry_result.get("ok"):
        return retry_result, batch_seq, batch_epoch

    fallback_chunk_to_single_status(
        c,
        chunk,
        retry_result.get("error", error_code),
        retry_result.get("detail", detail),
        app_state=target_state,
        sync_single_fn=sync_single_fn,
    )
    return None


def _apply_batch_chunk_entries(
    c: Any,
    service_number: int,
    chunk: list[dict[str, Any]],
    entries: Mapping[str, Any],
    batch_seq: int,
    batch_epoch: int,
    target_state: rt.AppState,
    *,
    sync_single_fn: Callable[..., None],
    apply_status_fn: Callable[..., None],
    handle_error_fn: Callable[..., None],
) -> None:
    for order_record in chunk:
        if target_state.stop_event.is_set():
            return
        order_oid = _safe_int(order_record.get("id_zakaz"))
        if order_oid is None:
            continue
        order_key = str(order_oid)
        entry = entries.get(order_key)
        if entry is None:
            rt.logger.warning(
                f"BATCH STATUS MISSING ENTRY: service=#{service_number}, order={order_key}. Falling back to single status."
            )
            sync_single_fn(c, order_record, background_sync=True)
            continue

        entry_result = build_status_result_from_entry(entry)
        if entry_result.get("ok"):
            apply_status_fn(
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
        handle_error_fn(
            c,
            order_record,
            service_number,
            entry_error,
            entry_result.get("detail", ""),
            background_sync=True,
            request_seq=batch_seq,
            request_epoch=batch_epoch,
        )


def check_pending_orders_batch(
    c: Any,
    *,
    app_state: rt.AppState | None = None,
    load_orders_fn: Callable[[], list[dict[str, Any]]] = load_orders_data,
    config_loader: Callable[[], Any] = load_config,
    is_mismatched_fn: Callable[..., tuple[bool, str, str]],
    mark_unknown_fn: Callable[..., None],
    next_seq_epoch_fn: Callable[[], tuple[int, int]],
    fetch_batch_fn: Callable[[int, list[int]], dict[str, Any]],
    sync_single_fn: Callable[..., None],
    apply_status_fn: Callable[..., None],
    handle_error_fn: Callable[..., None],
) -> None:
    """Poll all pending orders in service-grouped batches with UID mismatch checks."""
    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_fn()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Failed to load orders for batch status: {ex}")
        return

    grouped = _group_pending_orders_by_service(all_orders)
    if not grouped:
        return

    for service_number, orders_group in grouped.items():
        if target_state.stop_event.is_set():
            return
        filtered_group = _filter_group_for_panel_uid(
            orders_group,
            config_loader(),
            service_number,
            is_mismatched_fn=is_mismatched_fn,
            mark_unknown_fn=mark_unknown_fn,
            next_seq_epoch_fn=next_seq_epoch_fn,
        )
        for start_idx in range(0, len(filtered_group), STATUS_BATCH_SIZE):
            if target_state.stop_event.is_set():
                return
            chunk = filtered_group[start_idx:start_idx + STATUS_BATCH_SIZE]
            order_ids = [oid for oid in (_safe_int(r.get("id_zakaz")) for r in chunk) if oid is not None]
            if not order_ids:
                continue

            fetched = _fetch_batch_chunk_with_retry(
                c,
                service_number,
                chunk,
                order_ids,
                target_state,
                next_seq_epoch_fn=next_seq_epoch_fn,
                fetch_batch_fn=fetch_batch_fn,
                sync_single_fn=sync_single_fn,
            )
            if fetched is None:
                continue
            result, batch_seq, batch_epoch = fetched
            entries = result.get("entries", {}) or {}
            _apply_batch_chunk_entries(
                c,
                service_number,
                chunk,
                entries,
                batch_seq,
                batch_epoch,
                target_state,
                sync_single_fn=sync_single_fn,
                apply_status_fn=apply_status_fn,
                handle_error_fn=handle_error_fn,
            )


def _run_safe_step(error_label: str, step_fn: Callable[[], Any]) -> None:
    try:
        step_fn()
    except Exception as ex:
        rt.logger.error(f"{error_label}: {ex}")


def _should_continue(target_state: rt.AppState) -> bool:
    return bool(target_state.running and not target_state.stop_event.is_set())


def _run_startup_recovery(
    c: Any,
    target_state: rt.AppState,
    *,
    run_funpay_sync_fn: Callable[..., Any],
    replay_inbox_fn: Callable[..., Any] | None = None,
    reconcile_orders_fn: Callable[..., Any] | None = None,
) -> None:
    _run_safe_step(
        "Ошибка в recovery-check funpay status",
        lambda: run_funpay_sync_fn(c, recovery=True, app_state=target_state),
    )

    def _startup_inbox_and_reconcile() -> None:
        if replay_inbox_fn is not None:
            replay_inbox_fn(c, app_state=target_state)
        if reconcile_orders_fn is not None:
            reconcile_orders_fn(c, app_state=target_state)

    _run_safe_step("Ошибка в стартовой синхронизации inbox/заказов", _startup_inbox_and_reconcile)


def _run_monitoring_iteration(
    c: Any,
    target_state: rt.AppState,
    last_funpay_sync_ts: float,
    *,
    run_funpay_sync_fn: Callable[..., Any],
    retry_completions_fn: Callable[..., Any],
    retry_welcomes_fn: Callable[..., Any],
    check_batch_fn: Callable[..., Any],
    check_telemetry_fn: Callable[..., Any],
    replay_inbox_fn: Callable[..., Any] | None = None,
    reconcile_orders_fn: Callable[..., Any] | None = None,
) -> float:
    def _replay_inbox() -> None:
        if replay_inbox_fn is not None:
            replay_inbox_fn(c, app_state=target_state)

    ordered_steps: tuple[tuple[str, Callable[[], Any]], ...] = (
        ("Ошибка при воспроизведении event_inbox", _replay_inbox),
        ("Ошибка при повторной отправке completion-уведомлений", lambda: retry_completions_fn(c, app_state=target_state)),
        ("Ошибка при повторной отправке приветствий покупателям", lambda: retry_welcomes_fn(c, app_state=target_state)),
        ("Ошибка в batch status мониторинге", lambda: check_batch_fn(c, app_state=target_state)),
    )
    for error_label, step_fn in ordered_steps:
        _run_safe_step(error_label, step_fn)
        if not _should_continue(target_state):
            return last_funpay_sync_ts

    rt.prune_stale_contexts(state=target_state)

    def _periodic_funpay_sync() -> None:
        nonlocal last_funpay_sync_ts
        if time.monotonic() - last_funpay_sync_ts < FUNPAY_STATUS_SYNC_INTERVAL_SECONDS:
            return
        run_funpay_sync_fn(c, recovery=False, app_state=target_state)
        if reconcile_orders_fn is not None:
            reconcile_orders_fn(c, app_state=target_state)
        last_funpay_sync_ts = time.monotonic()

    _run_safe_step("Ошибка в background funpay status sync", _periodic_funpay_sync)
    _run_safe_step("Ошибка проверки гостевого режима телеметрии", lambda: check_telemetry_fn(c))
    rt.wait_with_stop(STATUS_BATCH_INTERVAL_SECONDS, step=1.0, state=target_state)
    return last_funpay_sync_ts


def run_order_checking_loop(
    c: Any,
    *,
    app_state: rt.AppState | None = None,
    record_start_fn: Callable[[], None],
    run_funpay_sync_fn: Callable[..., Any],
    retry_completions_fn: Callable[..., Any],
    retry_welcomes_fn: Callable[..., Any],
    check_batch_fn: Callable[..., Any],
    check_telemetry_fn: Callable[..., Any],
    replay_inbox_fn: Callable[..., Any] | None = None,
    reconcile_orders_fn: Callable[..., Any] | None = None,
) -> None:
    """Run startup recovery sync followed by the periodic batch status polling loop."""
    target_state = app_state if app_state is not None else rt.STATE
    rt.logger.info("Starting batch status monitoring for pending orders")
    record_start_fn()
    _run_startup_recovery(
        c,
        target_state,
        run_funpay_sync_fn=run_funpay_sync_fn,
        replay_inbox_fn=replay_inbox_fn,
        reconcile_orders_fn=reconcile_orders_fn,
    )

    last_funpay_sync_ts = time.monotonic()
    while _should_continue(target_state):
        last_funpay_sync_ts = _run_monitoring_iteration(
            c,
            target_state,
            last_funpay_sync_ts,
            run_funpay_sync_fn=run_funpay_sync_fn,
            retry_completions_fn=retry_completions_fn,
            retry_welcomes_fn=retry_welcomes_fn,
            check_batch_fn=check_batch_fn,
            check_telemetry_fn=check_telemetry_fn,
            replay_inbox_fn=replay_inbox_fn,
            reconcile_orders_fn=reconcile_orders_fn,
        )
