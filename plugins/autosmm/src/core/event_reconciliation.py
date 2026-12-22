"""FunPay missed-sale pagination and reconciliation against persistent event inbox."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from types import SimpleNamespace
from typing import Any

from .. import runtime as rt
from ..storage import db_inbox
from ..storage.storage import get_order_data, load_config
from .engine import is_lot_match_no_match
from .event_inbox_sync import new_order_payload, record_inbox_failure

logger = logging.getLogger("FPC.autosmm")

_NON_AUTOSMM_CACHE_MAX = 1000
_NON_AUTOSMM_CACHE_TTL = 3600
_MAX_SALES_PAGES = 10


def _fetch_sales_page(get_sales: Callable[..., Any], cursor: str | None) -> tuple[bool, str | None, Any]:
    kwargs: dict[str, Any] = {"include_paid": True, "include_closed": False, "include_refunded": False}
    if cursor is not None:
        kwargs["start_from"] = cursor
    try:
        try:
            raw = get_sales(**kwargs)
        except TypeError:
            raw = get_sales() if cursor is None else get_sales(start_from=cursor)
    except Exception as exc:
        logger.warning("FunPay get_sales reconciliation failed: %s", exc)
        return False, None, ()

    if isinstance(raw, tuple) and len(raw) > 1 and isinstance(raw[1], (list, tuple)):
        raw_cursor, sales = raw[:2]
        next_cursor = raw_cursor.strip() if isinstance(raw_cursor, str) else None
        return True, next_cursor, sales
    if isinstance(raw, (list, tuple)):
        return True, None, raw
    logger.warning("FunPay get_sales reconciliation returned an invalid response")
    return False, None, ()


def _iter_sales_for_reconciliation(get_sales: Callable[..., Any], state: rt.AppState) -> Iterator[Any]:
    with state.context_lock:
        cursor = state.sales_reconcile_cursor
        generation = state.lot_mapping_generation
    seen = {cursor}
    for _ in range(_MAX_SALES_PAGES):
        if not state.running or state.stop_event.is_set():
            return
        ok, cursor, sales = _fetch_sales_page(get_sales, cursor)
        if not ok:
            return
        yield from sales
        with state.context_lock:
            if not state.running or state.stop_event.is_set() or state.lot_mapping_generation != generation:
                return
            state.sales_reconcile_cursor = cursor if cursor and cursor not in seen else None
        if not cursor or cursor in seen:
            return
        seen.add(cursor)


def _check_non_autosmm_cache(state: rt.AppState, order_id: str) -> tuple[bool, int]:
    with state.context_lock:
        checked_at = state.checked_non_autosmm_order_ids.get(order_id)
        if checked_at is not None and time.monotonic() - checked_at < _NON_AUTOSMM_CACHE_TTL:
            return True, state.lot_mapping_generation
        return False, state.lot_mapping_generation


def _remember_non_autosmm(state: rt.AppState, order_id: str, expected_generation: int) -> None:
    with state.context_lock:
        if state.lot_mapping_generation != expected_generation:
            return
        state.checked_non_autosmm_order_ids.pop(order_id, None)
        if len(state.checked_non_autosmm_order_ids) >= _NON_AUTOSMM_CACHE_MAX:
            oldest_key = next(iter(state.checked_non_autosmm_order_ids), None)
            if oldest_key is not None:
                state.checked_non_autosmm_order_ids.pop(oldest_key, None)
        state.checked_non_autosmm_order_ids[order_id] = time.monotonic()


def _enqueue_and_handle_sale(
    c: Any,
    order_obj: Any,
    order_id: str,
    *,
    handle_new_order: Callable[[Any, Any], None],
    failure_fn: Callable[[str, str], str],
) -> bool:
    raw_key = f"new_order:{order_id}"
    inbox_key: str | None = raw_key
    claim_token: str | None = None
    try:
        inserted = db_inbox.enqueue_inbox_event(raw_key, "new_order", new_order_payload(order_obj, order_id))
        if not inserted:
            return False
        claim_token = db_inbox.claim_inbox_event(raw_key)
        if claim_token is None:
            return False
    except (sqlite3.Error, OSError, ValueError, TypeError):
        logger.warning("Failed enqueueing reconcile inbox event for order #%s", order_id, exc_info=True)
        inbox_key = None

    try:
        handle_new_order(c, SimpleNamespace(order=order_obj))
        if inbox_key:
            try:
                db_inbox.mark_inbox_event_done(inbox_key, claim_token=claim_token)
            except (sqlite3.Error, OSError):
                logger.warning("Failed marking reconciled inbox event done: %s", inbox_key, exc_info=True)
        return True
    except Exception as exc:
        logger.warning("Reconcile order #%s failed: %s", order_id, exc)
        if inbox_key:
            try:
                if claim_token is not None:
                    db_inbox.release_inbox_event_claim(inbox_key, claim_token=claim_token)
                failure_fn(inbox_key, str(exc))
            except (sqlite3.Error, OSError):
                logger.warning("Failed recording reconcile failure for %s", inbox_key, exc_info=True)
        return False


def _reconcile_single_sale(
    c: Any,
    order_obj: Any,
    state: rt.AppState,
    *,
    map_status_fn: Callable[[Any], str | None],
    resolve_lot: Callable[[Any, Any], dict[str, Any]],
    handle_new_order: Callable[[Any, Any], None],
    failure_fn: Callable[[str, str], str],
) -> bool:
    raw_status = getattr(order_obj, "status", None)
    mapped_fp = map_status_fn(raw_status) if raw_status is not None else None
    if mapped_fp not in (None, "open"):
        return False

    order_id = str(getattr(order_obj, "id", "") or "").strip().lstrip("#")
    if not order_id:
        return False

    is_cached_non_autosmm, generation = _check_non_autosmm_cache(state, order_id)
    if is_cached_non_autosmm or get_order_data(order_id) is not None:
        return False

    lot_result = resolve_lot(getattr(order_obj, "description", ""), getattr(order_obj, "amount", 1))
    if not lot_result.get("ok") and is_lot_match_no_match(lot_result):
        _remember_non_autosmm(state, order_id, generation)
        return False

    return _enqueue_and_handle_sale(
        c,
        order_obj,
        order_id,
        handle_new_order=handle_new_order,
        failure_fn=failure_fn,
    )


def reconcile_missed_funpay_orders(
    c: Any,
    *,
    app_state: rt.AppState | None = None,
    map_status_fn: Callable[[Any], str | None],
    resolve_lot: Callable[[Any, Any], dict[str, Any]],
    handle_new_order: Callable[[Any, Any], None],
    record_failure: Callable[[str, str], str] | None = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
) -> int:
    """Reconcile open paid FunPay sales missing from SQLite (e.g., missed runner events)."""
    target_state = app_state if app_state is not None else rt.STATE
    account = getattr(c, "account", None)
    get_sales_fn = getattr(account, "get_sales", None)
    if not callable(get_sales_fn):
        return 0

    failure_fn = record_failure or (
        lambda key, err: record_inbox_failure(key, err, config_loader=config_loader)
    )
    recovered = 0
    for order_obj in _iter_sales_for_reconciliation(get_sales_fn, target_state):
        if not target_state.running or target_state.stop_event.is_set():
            break
        if _reconcile_single_sale(
            c,
            order_obj,
            target_state,
            map_status_fn=map_status_fn,
            resolve_lot=resolve_lot,
            handle_new_order=handle_new_order,
            failure_fn=failure_fn,
        ):
            recovered += 1
    return recovered
