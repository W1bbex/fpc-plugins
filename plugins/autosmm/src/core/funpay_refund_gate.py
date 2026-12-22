"""FunPay refund gating and periodic batch status synchronization."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import get_effective_funpay_status as _get_effective_funpay_status
from ..models import is_order_refundedish as _is_order_refundedish
from ..storage.storage import get_order_data, load_orders_data, update_order_fields
from .buyer_messages import send_buyer_message
from .engine import BUYER_STATE_REFUNDED

BUYER_REFUND_BLOCK_TEXT = "По этому заказу оформлен возврат.\nАвтоматическое выполнение недоступно."
BUYER_FUNPAY_UNAVAILABLE_TEXT = (
    "⏳ Не удалось проверить статус заказа на FunPay (сервис временно недоступен).\n"
    "Пожалуйста, повторите попытку через 1-2 минуты."
)

FUNPAY_STATUS_RECENT_CHECK_SECONDS = 1800
FUNPAY_STATUS_RECOVERY_CLOSED_SECONDS = 43200
FUNPAY_STATUS_RECOVERY_MAX_ORDERS = 120
FUNPAY_STATUS_BATCH_SIZE = 10


class RefundGateResult:
    """Tri-state result of refund gating: OK (proceed), REFUNDED (abort), or ERROR (check failed)."""

    __slots__ = ("blocked", "status", "error")

    def __init__(self, blocked: bool, status: str = "ok", error: str | None = None) -> None:
        self.blocked = bool(blocked)
        self.status = str(status)  # "ok", "refunded", "error"
        self.error = error

    @property
    def is_refunded(self) -> bool:
        return self.status == "refunded"

    @property
    def is_error(self) -> bool:
        return self.status == "error"

    def __bool__(self) -> bool:
        return self.blocked

    def __repr__(self) -> str:
        return f"RefundGateResult(blocked={self.blocked}, status={self.status!r}, error={self.error!r})"


def parse_dt_or_none(value: Any) -> datetime | None:
    """Parse an ISO-like timestamp string into datetime, returning None on invalid input."""
    raw_value = str(value or "").strip()
    if not raw_value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(raw_value, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw_value)
    except ValueError:
        return None


def _funpay_status_needs_recheck(order_record: dict[str, Any], min_age_seconds: int) -> bool:
    from .funpay_sync import seconds_since_checked_at

    checked_age = seconds_since_checked_at(order_record.get("funpay_status_checked_at"))
    if checked_age is None:
        return True
    return checked_age >= int(min_age_seconds)


def _refresh_funpay_status_for_order(
    c: Cardinal | None,
    order_record: dict[str, Any] | None,
    force_check: bool = False,
) -> dict[str, Any]:
    """Refresh FunPay status for one stored order without blocking or inventing state on errors."""
    from .funpay_sync import apply_funpay_status_update, fetch_funpay_status_via_cardinal

    if not isinstance(order_record, dict):
        return {}
    order_id_funpay = str(
        order_record.get("order_id") or order_record.get("order_id_funpay") or ""
    ).strip().lstrip("#")
    if not order_id_funpay:
        return dict(order_record)

    latest_order = get_order_data(order_id_funpay) or dict(order_record)
    if not force_check and not _funpay_status_needs_recheck(latest_order, FUNPAY_STATUS_RECENT_CHECK_SECONDS):
        return {**latest_order, "_funpay_check_ok": True}

    account = getattr(c, "account", None)
    if c is None or not callable(getattr(account, "get_order", None)):
        return {**latest_order, "_funpay_check_ok": None}

    result = fetch_funpay_status_via_cardinal(c, order_id_funpay)
    if not result.get("ok"):
        rt.logger.warning(
            f"FUNPAY STATUS REFRESH FAILED: order=#{order_id_funpay}, "
            f"error={result.get('error')}, detail={result.get('detail')}"
        )
        return {
            **latest_order,
            "_funpay_check_ok": False,
            "_funpay_check_error": str(result.get("error") or "fetch_failed"),
        }

    updated = apply_funpay_status_update(
        order_id_funpay,
        latest_order,
        str(result.get("funpay_status") or ""),
        checked_at=rt.now_str(),
        source="refund_gate_refresh",
        refund_source="refund_gate_refresh",
        swallow_save_error=True,
    )
    if isinstance(updated, dict):
        updated["_funpay_check_ok"] = True
    return updated


def _notify_buyer_safe(c: Cardinal | None, chat_id: int | None, order_id: str, text: str) -> None:
    if chat_id is None or c is None:
        return
    try:
        send_buyer_message(c, chat_id, text)
    except Exception as ex:
        rt.logger.warning(f"REFUND GATE NOTIFY FAILED: order=#{order_id}, error={ex}")


def _mark_refund_blocked(order_id: str) -> None:
    if not order_id:
        return
    try:
        update_order_fields(
            order_id,
            buyer_flow_state=BUYER_STATE_REFUNDED,
            saved_link=None,
            updated_at=rt.now_str(),
        )
    except (sqlite3.Error, OSError) as ex:
        rt.logger.warning(f"REFUND GATE SAVE FAILED: order=#{order_id}, error={ex}")
    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link.pop(order_id, None)


def apply_refund_gate(
    c: Cardinal | None,
    order_record: dict[str, Any] | None,
    notify_chat_id: int | None = None,
    force_check: bool = False,
    block_on_error: bool = False,
) -> RefundGateResult:
    """Evaluate FunPay refund status. Return RefundGateResult (falsy if OK, truthy if blocked)."""
    if not isinstance(order_record, dict):
        return RefundGateResult(blocked=False, status="ok")

    latest_order = _refresh_funpay_status_for_order(c, order_record, force_check=force_check)
    if not isinstance(latest_order, dict) or not latest_order:
        latest_order = order_record

    order_id_funpay = str(
        latest_order.get("order_id")
        or latest_order.get("order_id_funpay")
        or order_record.get("order_id")
        or order_record.get("order_id_funpay")
        or ""
    ).strip().lstrip("#")

    if block_on_error and latest_order.get("_funpay_check_ok") is False:
        err = str(latest_order.get("_funpay_check_error") or "fetch_failed")
        rt.logger.warning(f"REFUND GATE BLOCKED ON ERROR: order=#{order_id_funpay}, error={err}")
        _notify_buyer_safe(c, notify_chat_id, order_id_funpay, BUYER_FUNPAY_UNAVAILABLE_TEXT)
        return RefundGateResult(blocked=True, status="error", error=err)

    if not _is_order_refundedish(latest_order):
        return RefundGateResult(blocked=False, status="ok")

    _mark_refund_blocked(order_id_funpay)
    _notify_buyer_safe(c, notify_chat_id, order_id_funpay, BUYER_REFUND_BLOCK_TEXT)
    return RefundGateResult(blocked=True, status="refunded")


def _collect_funpay_status_candidates(all_orders: list[dict[str, Any]], recovery: bool = False) -> list[dict[str, Any]]:
    open_candidates: list[dict[str, Any]] = []
    closed_candidates: list[dict[str, Any]] = []

    for order_record in all_orders:
        if not str(order_record.get("order_id") or ""):
            continue
        effective_status = _get_effective_funpay_status(order_record)
        if effective_status == "refunded":
            continue
        if effective_status in (None, "open", "partially_refunded"):
            if _funpay_status_needs_recheck(order_record, FUNPAY_STATUS_RECENT_CHECK_SECONDS):
                open_candidates.append(order_record)
        elif recovery and effective_status == "closed":
            if _funpay_status_needs_recheck(order_record, FUNPAY_STATUS_RECOVERY_CLOSED_SECONDS):
                closed_candidates.append(order_record)

    def _sort_key(rec: dict[str, Any]) -> tuple[bool, datetime, int]:
        checked_dt = parse_dt_or_none(rec.get("funpay_status_checked_at"))
        return (checked_dt is not None, checked_dt or datetime.min, int(rec.get("created_at") or 0))

    open_sorted = sorted(open_candidates, key=_sort_key)
    if not recovery:
        return open_sorted
    return (open_sorted + sorted(closed_candidates, key=_sort_key))[:FUNPAY_STATUS_RECOVERY_MAX_ORDERS]


def _sync_funpay_chunk(
    chunk_records: list[dict[str, Any]],
    chunk_ids: list[str],
    batch_results: dict[str, Any],
    *,
    checked_at: str,
    sync_type: str,
    target_state: rt.AppState,
) -> None:
    from .funpay_sync import apply_funpay_status_update

    for order_record, order_id_funpay in zip(chunk_records, chunk_ids, strict=True):
        if not target_state.running:
            break
        if not order_id_funpay:
            continue
        result = batch_results.get(order_id_funpay) or {
            "ok": False,
            "error": "missing_batch_result",
            "detail": "Order missing from batch check response",
        }
        if not result.get("ok"):
            rt.logger.warning(
                f"FUNPAY STATUS SYNC FAILED: order=#{order_id_funpay}, source={sync_type}, "
                f"error={result.get('error')}, detail={result.get('detail')}"
            )
            continue
        new_status = str(result.get("funpay_status") or "")
        fresh_record = get_order_data(order_id_funpay) or order_record
        if _get_effective_funpay_status(fresh_record) == "refunded" and new_status == "open":
            continue
        apply_funpay_status_update(
            order_id_funpay,
            fresh_record,
            new_status,
            checked_at=checked_at,
            source=sync_type,
            refund_source=sync_type,
        )
        rt.logger.info(f"FUNPAY STATUS SYNC: order=#{order_id_funpay}, status={new_status}, source={sync_type}")


def run_funpay_status_sync(
    c: Cardinal,
    recovery: bool = False,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    """Synchronize FunPay order statuses in batches for open (and on recovery, closed) orders."""
    from .funpay_sync import fetch_funpay_statuses_batch

    target_state = app_state if app_state is not None else rt.STATE
    try:
        all_orders = load_orders_data()
    except (sqlite3.Error, OSError, ValueError) as ex:
        rt.logger.error(f"Failed loading orders for funpay status sync: {ex}")
        return

    candidates = _collect_funpay_status_candidates(all_orders, recovery=recovery)
    if not candidates:
        return
    sync_type = "recovery-check" if recovery else "background funpay sync"
    rt.logger.info(f"FUNPAY STATUS SYNC: {sync_type}, orders={len(candidates)}")

    for start in range(0, len(candidates), FUNPAY_STATUS_BATCH_SIZE):
        if not target_state.running:
            break
        chunk_records = candidates[start : start + FUNPAY_STATUS_BATCH_SIZE]
        chunk_ids = [str(rec.get("order_id") or "").strip().lstrip("#") for rec in chunk_records]
        batch_results = fetch_funpay_statuses_batch(c, chunk_ids)
        _sync_funpay_chunk(
            chunk_records,
            chunk_ids,
            batch_results,
            checked_at=rt.now_str(),
            sync_type=sync_type,
            target_state=target_state,
        )
