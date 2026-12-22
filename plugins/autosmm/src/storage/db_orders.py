"""SQLite order persistence and atomic order state transitions."""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from collections.abc import Iterable, Mapping
from typing import Any

from .. import runtime as rt
from ..models import (
    OrderRecord,
    normalize_chat_id,
    normalize_funpay_status,
    safe_float,
    safe_int,
)
from .db import connect, json_loads_optional
from .db_order_mapper import (
    KNOWN_ORDER_KEYS,
    NULLABLE_TEXT_FIELDS,
    UPSERT_ORDER_SQL,
    apply_fallback_fields,
    apply_partial_order_fields,
    prepare_order_params,
    row_to_order_dict,
)

logger = logging.getLogger("FPC.autosmm")

COMPLETION_NOTIFY_LEASE_SECONDS = 120.0
WELCOME_PROMPT_LEASE_SECONDS = 300.0

__all__ = [
    "COMPLETION_NOTIFY_LEASE_SECONDS",
    "WELCOME_PROMPT_LEASE_SECONDS",
    "KNOWN_ORDER_KEYS",
    "NULLABLE_TEXT_FIELDS",
    "UPSERT_ORDER_SQL",
    "fetch_order_on_conn",
    "get_max_status_applied_seq",
    "get_order",
    "get_order_record",
    "list_order_records",
    "list_orders",
    "list_orders_for_buyer",
    "replace_all_orders",
    "save_order_on_conn",
    "update_order_fields",
    "update_order_fields_on_conn",
    "upsert_order",
    "upsert_order_dict",
]


def fetch_order_on_conn(conn: sqlite3.Connection, target_id: str) -> dict[str, Any] | None:
    """Read a single order row by order_id inside an active connection."""
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (target_id,)).fetchone()
    return row_to_order_dict(row) if row is not None else None


def save_order_on_conn(
    conn: sqlite3.Connection,
    order: Mapping[str, Any],
    *,
    reload_row: bool = True,
) -> dict[str, Any] | None:
    """Upsert an order mapping inside an active connection and optionally reload the stored row."""
    prepared = prepare_order_params(order)
    if prepared is None:
        return None
    target_id = str(prepared[0])
    conn.execute(UPSERT_ORDER_SQL, prepared)
    if not reload_row:
        return dict(order)
    return fetch_order_on_conn(conn, target_id) or dict(order)


def get_order(
    order_id: str,
    db_path: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, Any] | None:
    """Fetch a single order by FunPay order ID."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return None
    if conn is not None:
        return fetch_order_on_conn(conn, target_id)
    with connect(db_path, read_only=True, paths=paths) as owned_conn:
        return fetch_order_on_conn(owned_conn, target_id)


def list_orders(
    db_path: str | None = None,
    *,
    status: str | None = None,
    exclude_statuses: Iterable[str] | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return orders ordered by creation timestamp, optionally filtered by status."""
    clauses: list[str] = []
    params: list[Any] = []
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
    with connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [row_to_order_dict(row) for row in rows]


def list_orders_for_buyer(
    buyer_id: Any = None,
    chat_id: Any = None,
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return orders matching `buyer_id` or `chat_id` ordered newest first."""
    clauses: list[str] = []
    params: list[Any] = []
    if buyer_id is not None and str(buyer_id).strip() != "":
        clauses.append("buyer_id = ?")
        params.append(str(buyer_id))
    norm_chat_id = normalize_chat_id(chat_id) if chat_id is not None else None
    if norm_chat_id is not None:
        clauses.append("chat_id = ?")
        params.append(norm_chat_id)
    if not clauses:
        return []
    sql = f"SELECT * FROM orders WHERE {' OR '.join(clauses)} ORDER BY created_at DESC, rowid DESC"
    with connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [row_to_order_dict(row) for row in rows]


def get_order_record(
    order_id: str,
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> OrderRecord | None:
    """Fetch a single order and return a strongly typed OrderRecord."""
    data = get_order(order_id, db_path=db_path, paths=paths)
    return OrderRecord.from_dict(data) if data is not None else None


def list_order_records(
    db_path: str | None = None,
    *,
    status: str | None = None,
    exclude_statuses: Iterable[str] | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[OrderRecord]:
    """Return orders as strongly typed OrderRecords."""
    return [
        OrderRecord.from_dict(d)
        for d in list_orders(db_path=db_path, status=status, exclude_statuses=exclude_statuses, paths=paths)
    ]


def replace_all_orders(
    orders: Iterable[Mapping[str, Any]],
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Replace all rows in the orders table within one atomic transaction."""
    with connect(db_path, paths=paths) as conn:
        conn.execute("DELETE FROM orders")
        params_list = [
            prepared
            for item in (orders or [])
            if isinstance(item, Mapping) and (prepared := prepare_order_params(item)) is not None
        ]
        if params_list:
            conn.executemany(UPSERT_ORDER_SQL, params_list)
    return True


def upsert_order_dict(
    order: Mapping[str, Any],
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Insert or update an order row from a full dictionary."""
    if conn is None:
        with connect(db_path, paths=paths) as owned_conn:
            return upsert_order_dict(order, conn=owned_conn)
    return save_order_on_conn(conn, order, reload_row=True)


def _resolve_upsert_funpay_status(
    existing: Mapping[str, Any],
    is_refunded: bool,
    funpay_status: str | None,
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
    panel_order_id: int | None,
    status: str,
    chistota: float,
    customer_url: str,
    quantity: int,
    service_number: int,
    is_refunded: bool = False,
    fallback_used: bool | None = False,
    fallback_reason: str | None = None,
    funpay_status: str | None = None,
    **extra_fields: Any,
) -> dict[str, Any]:
    target_id = str(order_id or "").strip()
    existing = fetch_order_on_conn(conn, target_id) or {}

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
    apply_fallback_fields(merged, fallback_used, fallback_reason)

    for key, value in extra_fields.items():
        if value is not None:
            merged[key] = value

    saved = save_order_on_conn(conn, merged, reload_row=True)
    if saved is None:
        raise ValueError(f"Invalid order_id for upsert_order: {order_id!r}")
    return saved


def upsert_order(
    chat_id: int,
    order_id: str,
    panel_order_id: int | None,
    status: str,
    chistota: float,
    customer_url: str,
    quantity: int,
    service_number: int,
    is_refunded: bool = False,
    fallback_used: bool | None = False,
    fallback_reason: str | None = None,
    funpay_status: str | None = None,
    db_path: str | None = None,
    conn: sqlite3.Connection | None = None,
    paths: rt.AutoSMMPaths | None = None,
    **extra_fields: Any,
) -> dict[str, Any]:
    """Create or update an order while preserving existing accounting/runtime attributes."""
    target_id = str(order_id or "").strip()
    conn_cm = contextlib.nullcontext(conn) if conn is not None else connect(db_path, paths=paths)
    with conn_cm as active_conn:
        if conn is None and not active_conn.in_transaction:
            active_conn.execute("BEGIN IMMEDIATE")
        result = _upsert_order_on_conn(
            active_conn,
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
        f"Order #{target_id} (panel order ID: {panel_order_id}) saved/updated. "
        f"fallback_used={(bool(fallback_used) if fallback_used or fallback_reason not in (None, '') else 'not_set')}, "
        f"fallback_reason={fallback_reason}"
    )
    return result


def update_order_fields_on_conn(
    conn: sqlite3.Connection,
    target_id: str,
    fields: Mapping[str, Any],
) -> bool:
    """Apply partial field updates to an existing order inside an active transaction."""
    order = fetch_order_on_conn(conn, target_id)
    if order is None:
        logger.warning(f"Order #{target_id} not found in database.")
        return False
    apply_partial_order_fields(order, fields)
    return save_order_on_conn(conn, order, reload_row=False) is not None


def update_order_fields(
    order_id: str,
    db_path: str | None = None,
    conn: sqlite3.Connection | None = None,
    paths: rt.AutoSMMPaths | None = None,
    **fields: Any,
) -> bool:
    """Partially update selected fields on an existing order row."""
    target_id = str(order_id or "").strip()
    if not target_id:
        return False
    if conn is not None:
        return update_order_fields_on_conn(conn, target_id, fields)
    with connect(db_path, paths=paths) as owned_conn:
        if not owned_conn.in_transaction:
            owned_conn.execute("BEGIN IMMEDIATE")
        return update_order_fields_on_conn(owned_conn, target_id, fields)


def get_max_status_applied_seq(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Return the highest persisted status_applied_seq across all orders."""
    max_seq = 0
    with connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute(
            "SELECT extra_json FROM orders WHERE extra_json LIKE '%status_applied_seq%'"
        ).fetchall()
    for row in rows:
        extra = json_loads_optional(row["extra_json"], {})
        if isinstance(extra, dict):
            seq = safe_int(extra.get("status_applied_seq"))
            if seq is not None and seq > max_seq:
                max_seq = seq
    return max_seq


def delete_all_orders(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Delete all rows from orders while preserving kv_state entries."""
    with connect(db_path, paths=paths) as conn:
        cursor = conn.execute("DELETE FROM orders")
        return int(cursor.rowcount or 0)
