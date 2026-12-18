"""SQLite order persistence and atomic order state transitions."""

from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from .. import runtime as rt
from ..models import (
    BuyerFlowState,
    OrderRecord,
    get_effective_funpay_status,
    is_refunded_funpay_status,
    normalize_chat_id,
    normalize_funpay_status,
    optional_float,
    resolve_panel_order_id,
    safe_float,
    safe_int,
)
from .db import _connect, _json_loads_optional
from .db_order_mapper import (
    _KNOWN_ORDER_KEYS,
    _NULLABLE_TEXT_FIELDS,
    _UPSERT_ORDER_SQL,
    apply_partial_order_fields,
    build_panel_submission_seed,
)
from .db_order_mapper import (
    apply_fallback_fields as _apply_fallback_fields,
)
from .db_order_mapper import (
    apply_partial_order_field as _apply_partial_order_field,
)
from .db_order_mapper import (
    normalize_fallback_pair as _normalize_fallback_pair,
)
from .db_order_mapper import (
    prepare_order_params as _prepare_order_params,
)
from .db_order_mapper import (
    row_to_order_dict as _row_to_order_dict,
)

logger = logging.getLogger("FPC.autosmm")

COMPLETION_NOTIFY_LEASE_SECONDS = 120.0
WELCOME_PROMPT_LEASE_SECONDS = 300.0

__all__ = [
    "COMPLETION_NOTIFY_LEASE_SECONDS",
    "WELCOME_PROMPT_LEASE_SECONDS",
    "_KNOWN_ORDER_KEYS",
    "_NULLABLE_TEXT_FIELDS",
    "_UPSERT_ORDER_SQL",
    "_apply_fallback_fields",
    "_apply_partial_order_field",
    "_normalize_fallback_pair",
    "_prepare_order_params",
    "_row_to_order_dict",
    "_update_order_fields_on_conn",
    "claim_completion_notification",
    "claim_manual_check_alert",
    "claim_order_for_panel_submission",
    "claim_panel_refund_cancel",
    "claim_welcome_prompt",
    "delete_all_orders",
    "get_max_status_applied_seq",
    "get_order",
    "get_order_record",
    "list_order_records",
    "list_orders",
    "mark_completion_notification_sent",
    "mark_order_refunded_atomic",
    "release_completion_notification_claim",
    "rename_orders_service_number",
    "replace_all_orders",
    "update_claimed_order_fields",
    "update_order_fields",
    "upsert_order",
    "upsert_order_dict",
]


def _fetch_order_on_conn(conn: sqlite3.Connection, target_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (target_id,)).fetchone()
    return _row_to_order_dict(row) if row is not None else None


def _save_order_on_conn(
    conn: sqlite3.Connection,
    order: Mapping[str, Any],
    *,
    reload_row: bool = True,
) -> Optional[Dict[str, Any]]:
    prepared = _prepare_order_params(order)
    if prepared is None:
        return None
    target_id = str(prepared[0])
    conn.execute(_UPSERT_ORDER_SQL, prepared)
    if not reload_row:
        return dict(order)
    return _fetch_order_on_conn(conn, target_id) or dict(order)


def _run_atomic_order_transition(
    order_id: str,
    transition_fn: Callable[[Dict[str, Any]], bool],
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    reload_row: bool = True,
) -> Tuple[bool, Optional[Dict[str, Any]], bool]:
    target_id = str(order_id or "").strip()
    if not target_id:
        return False, None, False
    with _connect(db_path, paths=paths) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = _fetch_order_on_conn(conn, target_id)
        if current is None:
            return False, None, False
        if not transition_fn(current):
            return False, current, True
        saved = _save_order_on_conn(conn, current, reload_row=reload_row)
        if saved is None:
            return False, current, True
        return True, saved, True


def get_order(
    order_id: str,
    db_path: Optional[str] = None,
    *,
    conn: Optional[sqlite3.Connection] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch a single order by FunPay order ID."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return None
    if conn is not None:
        return _fetch_order_on_conn(conn, target_id)
    with _connect(db_path, read_only=True, paths=paths) as owned_conn:
        return _fetch_order_on_conn(owned_conn, target_id)


def list_orders(
    db_path: Optional[str] = None,
    *,
    status: Optional[str] = None,
    exclude_statuses: Optional[Iterable[str]] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[Dict[str, Any]]:
    """Return orders ordered by creation timestamp, optionally filtered by status."""
    clauses: List[str] = []
    params: List[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(str(status))
    if exclude_statuses:
        excluded = [str(item) for item in exclude_statuses]
        placeholders = ", ".join("?" for _ in excluded)
        clauses.append(f"status NOT IN ({placeholders})")
        params.extend(excluded)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM orders {where_sql} ORDER BY created_at ASC, rowid ASC"
    with _connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_order_dict(row) for row in rows]


def get_order_record(
    order_id: str,
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Optional[OrderRecord]:
    """Fetch a single order and return a strongly typed OrderRecord."""
    data = get_order(order_id, db_path=db_path, paths=paths)
    return OrderRecord.from_dict(data) if data is not None else None


def list_order_records(
    db_path: Optional[str] = None,
    *,
    status: Optional[str] = None,
    exclude_statuses: Optional[Iterable[str]] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[OrderRecord]:
    """Return orders as strongly typed OrderRecords."""
    return [
        OrderRecord.from_dict(d)
        for d in list_orders(db_path=db_path, status=status, exclude_statuses=exclude_statuses, paths=paths)
    ]


def replace_all_orders(
    orders: Iterable[Mapping[str, Any]],
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Replace all rows in the orders table within one atomic transaction."""
    with _connect(db_path, paths=paths) as conn:
        conn.execute("DELETE FROM orders")
        params_list = [
            prepared
            for item in (orders or [])
            if isinstance(item, Mapping) and (prepared := _prepare_order_params(item)) is not None
        ]
        if params_list:
            conn.executemany(_UPSERT_ORDER_SQL, params_list)
    return True


def upsert_order_dict(
    order: Mapping[str, Any],
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[Dict[str, Any]]:
    """Insert or update an order row from a full dictionary."""
    if conn is None:
        with _connect(db_path, paths=paths) as owned_conn:
            return upsert_order_dict(order, conn=owned_conn)
    return _save_order_on_conn(conn, order, reload_row=True)


def _resolve_upsert_funpay_status(
    existing: Mapping[str, Any],
    is_refunded: bool,
    funpay_status: Optional[str],
) -> str:
    existing_fp = normalize_funpay_status(existing.get("funpay_status"))
    if existing_fp == "refunded" or is_refunded:
        return "refunded"
    if existing_fp == "partially_refunded" and normalize_funpay_status(funpay_status) != "refunded":
        return existing_fp
    return normalize_funpay_status(funpay_status) or existing_fp or "open"


def _upsert_order_on_conn(
    conn: sqlite3.Connection,
    chat_id: int,
    order_id: str,
    panel_order_id: Optional[int],
    status: str,
    chistota: float,
    customer_url: str,
    quantity: int,
    service_number: int,
    is_refunded: bool = False,
    fallback_used: Optional[bool] = False,
    fallback_reason: Optional[str] = None,
    funpay_status: Optional[str] = None,
    **extra_fields: Any,
) -> Dict[str, Any]:
    target_id = str(order_id or "").strip()
    existing = _fetch_order_on_conn(conn, target_id) or {}

    existing_summa = safe_float(existing.get("summa"), 0.0)
    existing_spent = safe_float(existing.get("spent"), 0.0)
    existing_chistota = safe_float(existing.get("chistota"), 0.0)
    incoming_chistota = safe_float(chistota, 0.0)

    merged = dict(existing)
    merged.update(
        {
            "order_id": target_id,
            "chat_id": normalize_chat_id(chat_id),
            "panel_order_id": panel_order_id,
            "id_zakaz": panel_order_id,
            "status": status,
            "customer_url": customer_url,
            "quantity": quantity,
            "service_number": service_number,
            "funpay_status": _resolve_upsert_funpay_status(existing, is_refunded, funpay_status),
            "summa": existing_summa if existing_summa > 0.0 else incoming_chistota,
            "spent": existing_spent,
            "chistota": existing_chistota if (existing_chistota != 0.0 or existing_spent > 0.0) else incoming_chistota,
            "currency": str(existing.get("currency") or "RUB"),
            "created_at": safe_int(existing.get("created_at")) or int(time.time()),
            "completed_notification_sent": bool(existing.get("completed_notification_sent", False)),
        }
    )
    merged.pop("is_refunded", None)
    _apply_fallback_fields(merged, fallback_used, fallback_reason)

    for key, value in extra_fields.items():
        if value is not None:
            merged[key] = value

    saved = _save_order_on_conn(conn, merged, reload_row=True)
    if saved is None:
        raise ValueError(f"Invalid order_id for upsert_order: {order_id!r}")
    return saved


def upsert_order(
    chat_id: int,
    order_id: str,
    panel_order_id: Optional[int],
    status: str,
    chistota: float,
    customer_url: str,
    quantity: int,
    service_number: int,
    is_refunded: bool = False,
    fallback_used: Optional[bool] = False,
    fallback_reason: Optional[str] = None,
    funpay_status: Optional[str] = None,
    db_path: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    **extra_fields: Any,
) -> Dict[str, Any]:
    """Create or update an order while preserving existing accounting/runtime attributes."""
    target_id = str(order_id or "").strip()
    if conn is not None:
        result = _upsert_order_on_conn(
            conn,
            chat_id,
            order_id,
            panel_order_id,
            status,
            chistota,
            customer_url,
            quantity,
            service_number,
            is_refunded=is_refunded,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            funpay_status=funpay_status,
            **extra_fields,
        )
    else:
        with _connect(db_path, paths=paths) as owned_conn:
            result = _upsert_order_on_conn(
                owned_conn,
                chat_id,
                order_id,
                panel_order_id,
                status,
                chistota,
                customer_url,
                quantity,
                service_number,
                is_refunded=is_refunded,
                fallback_used=fallback_used,
                fallback_reason=fallback_reason,
                funpay_status=funpay_status,
                **extra_fields,
            )
    logger.info(
        f"Данные заказа #{target_id} (panel order ID: {panel_order_id}) сохранены/обновлены. "
        f"fallback_used={(bool(fallback_used) if fallback_used or fallback_reason not in (None, '') else 'not_set')}, "
        f"fallback_reason={fallback_reason}"
    )
    return result


def _update_order_fields_on_conn(
    conn: sqlite3.Connection,
    target_id: str,
    fields: Mapping[str, Any],
) -> bool:
    order = _fetch_order_on_conn(conn, target_id)
    if order is None:
        logger.warning(f"Заказ #{target_id} не найден в базе данных.")
        return False
    apply_partial_order_fields(order, fields)
    return _save_order_on_conn(conn, order, reload_row=False) is not None


def update_order_fields(
    order_id: str,
    db_path: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    **fields: Any,
) -> bool:
    """Partially update selected fields on an existing order row."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False
    if conn is not None:
        return _update_order_fields_on_conn(conn, target_id, fields)
    with _connect(db_path, paths=paths) as owned_conn:
        return _update_order_fields_on_conn(owned_conn, target_id, fields)


def get_max_status_applied_seq(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Return the highest persisted status_applied_seq across all orders."""
    max_seq = 0
    with _connect(db_path, paths=paths) as conn:
        rows = conn.execute(
            "SELECT extra_json FROM orders WHERE extra_json LIKE '%status_applied_seq%'"
        ).fetchall()
    for row in rows:
        extra = _json_loads_optional(row["extra_json"], {})
        if isinstance(extra, dict):
            seq = safe_int(extra.get("status_applied_seq"))
            if seq is not None and seq > max_seq:
                max_seq = seq
    return max_seq


def mark_order_refunded_atomic(
    order_id: str,
    *,
    detected_at: Optional[str] = None,
    source: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], bool]:
    """Atomically mark an order refunded and return `(updated, snapshot, found)`."""
    ts_now = detected_at or rt.now_str()
    src = source or "refund_mark"

    def _apply(current: Dict[str, Any]) -> bool:
        if is_refunded_funpay_status(get_effective_funpay_status(current)):
            return False
        current["funpay_status"] = "refunded"
        current["buyer_flow_state"] = BuyerFlowState.REFUNDED.value
        current.pop("saved_link", None)
        current["refund_detected_at"] = ts_now
        current["refund_source"] = src
        current["updated_at"] = ts_now
        return True

    return _run_atomic_order_transition(order_id, _apply, db_path=db_path, paths=paths, reload_row=True)


def _can_claim_completion_notification(current: Mapping[str, Any], epoch_now: float) -> bool:
    if str(current.get("status") or "").strip().lower() != "completed":
        return False
    if bool(current.get("completed_notification_sent", False)):
        return False
    notify_state = str(current.get("completion_notify_state") or "").strip().lower()
    if notify_state == "sent":
        return False
    if get_effective_funpay_status(current) != "open":
        return False
    if notify_state == "sending":
        lease_until = optional_float(current.get("completion_notify_lease_until")) or 0.0
        if epoch_now < lease_until:
            return False
    return True


def claim_completion_notification(
    order_id: str,
    db_path: Optional[str] = None,
    *,
    lease_seconds: float = COMPLETION_NOTIFY_LEASE_SECONDS,
    now_ts: Optional[float] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Atomically acquire a bounded 'sending' lease before delivering buyer completion notice."""
    ts_now = rt.now_str()
    epoch_now = float(time.time() if now_ts is None else now_ts)
    lease_ttl = max(1.0, float(lease_seconds))

    def _claim(current: Dict[str, Any]) -> bool:
        if not _can_claim_completion_notification(current, epoch_now):
            return False
        current["completed_notification_sent"] = False
        current["completion_notify_state"] = "sending"
        current["completion_notify_lease_until"] = epoch_now + lease_ttl
        current["completion_notify_token"] = uuid.uuid4().hex
        current["buyer_flow_state"] = BuyerFlowState.COMPLETED.value
        current["panel_status"] = "completed"
        current["updated_at"] = ts_now
        return True

    updated, snapshot, _found = _run_atomic_order_transition(
        order_id, _claim, db_path=db_path, paths=paths, reload_row=True
    )
    return updated, snapshot


def claim_welcome_prompt(order_id: str) -> Optional[Dict[str, Any]]:
    """Atomically acquire a bounded lease before sending the initial welcome prompt."""
    now = time.time()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = _fetch_order_on_conn(conn, order_id)
        if order is None:
            return None
        if (
            not order.get("welcome_prompt_pending")
            or order.get("welcome_prompt_sent")
            or get_effective_funpay_status(order) != "open"
            or order.get("buyer_flow_state") != BuyerFlowState.WAITING_LINK.value
            or (optional_float(order.get("welcome_prompt_lease_until")) or 0) > now
        ):
            return None
        order["welcome_prompt_token"] = uuid.uuid4().hex
        order["welcome_prompt_lease_until"] = now + WELCOME_PROMPT_LEASE_SECONDS
        if not _update_order_fields_on_conn(
            conn,
            order_id,
            {
                "welcome_prompt_token": order["welcome_prompt_token"],
                "welcome_prompt_lease_until": order["welcome_prompt_lease_until"],
            },
        ):
            return None
        return order


def update_claimed_order_fields(order_id: str, token_field: str, token: Any, **fields: Any) -> bool:
    """Update order fields only if `token_field` still matches the caller's lease token."""
    if not token:
        return False
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = _fetch_order_on_conn(conn, order_id)
        if order is None or order.get(token_field) != token:
            return False
        return _update_order_fields_on_conn(conn, order_id, fields)


def mark_completion_notification_sent(
    order_id: str,
    *,
    claim_token: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Commit completion notification as delivered after network send succeeds."""
    ts_now = rt.now_str()

    def _mark(current: Dict[str, Any]) -> bool:
        if claim_token is not None and current.get("completion_notify_token") != claim_token:
            return False
        current["completed_notification_sent"] = True
        current["completion_notify_state"] = "sent"
        for transient_key in (
            "completion_notify_lease_until",
            "completion_notify_token",
            "completion_notify_text",
            "completion_notify_chunks_sent",
        ):
            current.pop(transient_key, None)
        current["updated_at"] = ts_now
        return True

    updated, _snapshot, _found = _run_atomic_order_transition(
        order_id, _mark, db_path=db_path, paths=paths, reload_row=False
    )
    return updated


def release_completion_notification_claim(
    order_id: str,
    *,
    claim_token: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Release an active 'sending' lease on delivery failure so retries can re-claim it."""
    ts_now = rt.now_str()

    def _release(current: Dict[str, Any]) -> bool:
        if bool(current.get("completed_notification_sent", False)):
            return False
        if str(current.get("completion_notify_state") or "").strip().lower() == "sent":
            return False
        if claim_token is not None and current.get("completion_notify_token") != claim_token:
            return False
        current["completed_notification_sent"] = False
        current["completion_notify_state"] = "pending"
        current.pop("completion_notify_lease_until", None)
        current.pop("completion_notify_token", None)
        current["updated_at"] = ts_now
        return True

    updated, _snapshot, _found = _run_atomic_order_transition(
        order_id, _release, db_path=db_path, paths=paths, reload_row=False
    )
    return updated


def claim_manual_check_alert(
    order_id: str,
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Atomically claim one-shot admin manual-check alert for an order."""
    ts_now = rt.now_str()

    def _claim(current: Dict[str, Any]) -> bool:
        if bool(current.get("manual_check_alert_sent", False)):
            return False
        current["manual_check_alert_sent"] = True
        current["updated_at"] = ts_now
        return True

    updated, snapshot, _found = _run_atomic_order_transition(
        order_id, _claim, db_path=db_path, paths=paths, reload_row=True
    )
    return updated, snapshot


_TERMINAL_OR_BLOCKED_PANEL_STATES = frozenset({
    BuyerFlowState.PANEL_CREATED.value,
    BuyerFlowState.COMPLETED.value,
    BuyerFlowState.FAILED.value,
    BuyerFlowState.REFUNDED.value,
})


def _panel_submission_block_reason(current: Mapping[str, Any]) -> Optional[str]:
    if is_refunded_funpay_status(get_effective_funpay_status(current)):
        return "refunded"
    if resolve_panel_order_id(current) is not None:
        return "panel_created"
    flow_state = str(current.get("buyer_flow_state") or "").strip().lower()
    stop_reason = str(current.get("status_stop_reason") or "").strip().lower()
    panel_status_val = str(current.get("panel_status") or "").strip().lower()
    if (
        bool(current.get("panel_add_submitted"))
        or flow_state in _TERMINAL_OR_BLOCKED_PANEL_STATES
        or panel_status_val == "manual_check"
        or stop_reason in ("panel_add_in_flight", "transport_error_after_add", "persist_failed_after_add")
    ):
        return "already_submitted"
    return None


def claim_order_for_panel_submission(
    order_id: str,
    *,
    saved_link: str,
    service_number: Any,
    seed_fields: Optional[Mapping[str, Any]] = None,
    attempted_at: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Atomically claim a pre-panel order and persist in-flight submission state before API add."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False, "invalid_order_id", None

    ts_now = attempted_at or rt.now_str()
    parsed_svc = safe_int(service_number)
    svc_num = parsed_svc if parsed_svc is not None else 1
    with _connect(db_path, paths=paths) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = _fetch_order_on_conn(conn, target_id)
        if current is not None:
            block_reason = _panel_submission_block_reason(current)
            if block_reason is not None:
                return False, block_reason, current
            merged = dict(current)
        else:
            merged = build_panel_submission_seed(target_id, svc_num, seed_fields, ts_now)

        merged.update(
            {
                "order_id": target_id,
                "panel_add_submitted": True,
                "panel_add_attempted_at": ts_now,
                "panel_add_service_number": svc_num,
                "buyer_flow_state": BuyerFlowState.FAILED.value,
                "status": "unknown",
                "panel_status": "manual_check",
                "status_stop_reason": "panel_add_in_flight",
                "saved_link": saved_link,
                "customer_url": saved_link,
                "updated_at": ts_now,
            }
        )
        snapshot = _save_order_on_conn(conn, merged, reload_row=True)
        if snapshot is None:
            return False, "invalid_order_id", None
    return True, "claimed", snapshot


def _remap_order_service_numbers(order: Dict[str, Any], old_num: int, new_num: int, target_uid: str) -> bool:
    order_uid = str(order.get("panel_uid") or "").strip()
    if order_uid and target_uid and order_uid != target_uid:
        return False
    changed = False
    if safe_int(order.get("service_number")) == old_num:
        order["service_number"] = new_num
        if target_uid and not order_uid:
            order["panel_uid"] = target_uid
        changed = True
    if safe_int(order.get("panel_add_service_number")) == old_num:
        order["panel_add_service_number"] = new_num
        changed = True
    return changed


def rename_orders_service_number(
    old_service_number: int,
    new_service_number: int,
    db_path: Optional[str] = None,
    *,
    panel_uid: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Update order service_number references atomically when a panel number is renamed."""
    old_num = safe_int(old_service_number)
    new_num = safe_int(new_service_number)
    if old_num is None or new_num is None or old_num == new_num:
        return 0
    target_uid = str(panel_uid or "").strip()
    ts_now = rt.now_str()
    updated = 0
    with _connect(db_path, paths=paths) as conn:
        for row in conn.execute("SELECT * FROM orders").fetchall():
            order = _row_to_order_dict(row)
            if not _remap_order_service_numbers(order, old_num, new_num, target_uid):
                continue
            order["updated_at"] = ts_now
            if _save_order_on_conn(conn, order, reload_row=False) is not None:
                updated += 1
    return updated


def claim_panel_refund_cancel(
    order_id: str,
    attempted_at: Optional[str] = None,
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Atomically claim the one-shot panel cancel attempt slot after a FunPay refund."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False
    ts_value = str(attempted_at or rt.now_str())
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            UPDATE orders
            SET panel_refund_cancel_attempted_at = ?, updated_at = ?
            WHERE order_id = ?
              AND (panel_refund_cancel_attempted_at IS NULL OR TRIM(panel_refund_cancel_attempted_at) = '')
            """,
            (ts_value, ts_value, target_id),
        )
        return int(cursor.rowcount or 0) > 0


def delete_all_orders(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Delete all rows from orders while preserving kv_state entries."""
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute("DELETE FROM orders")
        return int(cursor.rowcount or 0)
