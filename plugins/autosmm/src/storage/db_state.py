"""SQLite key-value runtime state and atomic snapshot import/export operations."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from .. import runtime as rt
from .db import _connect
from .db_order_mapper import (
    _UPSERT_ORDER_SQL,
)
from .db_order_mapper import (
    prepare_order_params as _prepare_order_params,
)
from .db_order_mapper import (
    row_to_order_dict as _row_to_order_dict,
)

logger = logging.getLogger("FPC.autosmm")


def _decode_state_rows(rows: Iterable[sqlite3.Row], *, strict: bool = False) -> Dict[str, Any]:
    state: Dict[str, Any] = {}
    for row in rows:
        try:
            state[str(row["key"])] = json.loads(row["value_json"])
        except (ValueError, TypeError) as exc:
            if strict:
                raise ValueError(f"Повреждённый JSON в kv_state для ключа '{row['key']}'") from exc
            logger.warning(f"Некорректный JSON в kv_state для ключа '{row['key']}', пропуск.")
    return state


def load_state(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Dict[str, Any]:
    """Load all persisted key-value runtime state entries."""
    with _connect(db_path, read_only=True, paths=paths) as conn:
        return _decode_state_rows(conn.execute("SELECT key, value_json FROM kv_state").fetchall())


def save_state(
    state: Mapping[str, Any],
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Replace the entire kv_state store atomically."""
    ts_now = rt.now_str()
    rows_to_write = [
        (str(key), json.dumps(value, ensure_ascii=False), ts_now)
        for key, value in (state or {}).items()
    ]
    with _connect(db_path, paths=paths) as conn:
        conn.execute("DELETE FROM kv_state")
        if rows_to_write:
            conn.executemany(
                "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                rows_to_write,
            )
    return True


def update_state_fields(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    **fields: Any,
) -> Dict[str, Any]:
    """Atomically upsert one or more kv_state keys and return the updated full state."""
    ts_now = rt.now_str()
    with _connect(db_path, paths=paths) as conn:
        for key, value in fields.items():
            conn.execute(
                """
                INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (str(key), json.dumps(value, ensure_ascii=False), ts_now),
            )
        return _decode_state_rows(conn.execute("SELECT key, value_json FROM kv_state").fetchall())


def export_snapshot(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    strict: bool = False,
) -> Dict[str, Any]:
    """Export orders, kv_state, and event_inbox in a single read transaction for backups."""
    with _connect(db_path, read_only=True, paths=paths) as conn:
        order_rows = conn.execute("SELECT * FROM orders ORDER BY created_at ASC, rowid ASC").fetchall()
        state_rows = conn.execute("SELECT key, value_json FROM kv_state").fetchall()
        inbox_rows = conn.execute(
            """
            SELECT event_key, event_type, payload_json, status, attempts, last_error, created_at, updated_at
            FROM event_inbox
            ORDER BY created_at ASC, rowid ASC
            """
        ).fetchall()
        if strict:
            for row in order_rows:
                for col in ("buyer_id_json", "order_amount_json", "order_price_json", "extra_json"):
                    raw_json = row[col]
                    if raw_json in (None, ""):
                        continue
                    try:
                        parsed_val = json.loads(raw_json)
                    except (ValueError, TypeError) as exc:
                        raise ValueError(
                            f"Повреждённый JSON в orders.{col} для заказа '{row['order_id']}'"
                        ) from exc
                    if col == "extra_json" and not isinstance(parsed_val, dict):
                        raise ValueError(
                            f"Некорректный тип JSON в orders.{col} для заказа '{row['order_id']}'"
                        )
        inbox_items = []
        for row in inbox_rows:
            try:
                decoded_payload = json.loads(row["payload_json"])
            except (ValueError, TypeError) as exc:
                if strict:
                    raise ValueError(
                        f"Повреждённый JSON в event_inbox для события '{row['event_key']}'"
                    ) from exc
                decoded_payload = {}
            if strict and not isinstance(decoded_payload, dict):
                raise ValueError(
                    f"Некорректный тип JSON в event_inbox для события '{row['event_key']}'"
                )
            inbox_items.append(
                {
                    "event_key": str(row["event_key"]),
                    "event_type": str(row["event_type"]),
                    "payload": decoded_payload if isinstance(decoded_payload, dict) else {},
                    "status": str(row["status"] or "pending"),
                    "attempts": int(row["attempts"] or 0),
                    "last_error": row["last_error"],
                    "created_at": int(row["created_at"] or 0),
                    "updated_at": row["updated_at"],
                }
            )
        return {
            "orders": [_row_to_order_dict(row) for row in order_rows],
            "state": _decode_state_rows(state_rows, strict=strict),
            "event_inbox": inbox_items,
        }


def restore_snapshot(
    orders: Iterable[Mapping[str, Any]],
    state: Optional[Mapping[str, Any]] = None,
    *,
    event_inbox: Optional[Iterable[Mapping[str, Any]]] = None,
    preserve_state_prefixes: Tuple[str, ...] = (),
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Replace orders, optional kv_state, and event_inbox atomically from a snapshot."""
    ts_now = rt.now_str()
    prefixes = tuple(str(p) for p in preserve_state_prefixes if p)
    orders_list = list(orders or [])
    params_list = []
    seen_order_ids: Dict[str, int] = {}
    for idx, item in enumerate(orders_list):
        if not isinstance(item, Mapping):
            raise ValueError(
                f"Invalid order entry in snapshot at index {idx}: expected mapping, got {type(item).__name__}"
            )
        prepared = _prepare_order_params(item)
        if prepared is None:
            raise ValueError(f"Order entry at index {idx} missing required fields (order_id): {item!r}")
        normalized_oid = str(prepared[0])
        if normalized_oid in seen_order_ids:
            raise ValueError(
                f"Duplicate order_id {normalized_oid!r} in snapshot at indices {seen_order_ids[normalized_oid]} and {idx}"
            )
        seen_order_ids[normalized_oid] = idx
        params_list.append(prepared)

    rows_to_write = None
    if state is not None:
        if not isinstance(state, Mapping):
            raise ValueError(f"Invalid state entry in snapshot: expected mapping, got {type(state).__name__}")
        rows_to_write = [
            (str(key), json.dumps(value, ensure_ascii=False), ts_now)
            for key, value in state.items()
            if not (prefixes and str(key).startswith(prefixes))
        ]

    inbox_rows_to_write = None
    if event_inbox is not None:
        if isinstance(event_inbox, (str, bytes, Mapping)):
            raise ValueError("Invalid event_inbox entry in snapshot: expected sequence of mappings")
        inbox_rows_to_write = []
        seen_event_keys: Dict[str, int] = {}
        for idx, entry in enumerate(event_inbox):
            if not isinstance(entry, Mapping):
                raise ValueError(
                    f"Invalid event_inbox entry in snapshot at index {idx}: expected mapping, got {type(entry).__name__}"
                )
            ekey = str(entry.get("event_key") or "").strip()
            etype = str(entry.get("event_type") or "").strip()
            if not ekey or not etype:
                raise ValueError(
                    f"event_inbox entry at index {idx} missing required event_key or event_type"
                )
            if ekey in seen_event_keys:
                raise ValueError(
                    f"Duplicate event_key {ekey!r} in event_inbox at indices {seen_event_keys[ekey]} and {idx}"
                )
            seen_event_keys[ekey] = idx
            raw_payload = entry.get("payload")
            if isinstance(raw_payload, Mapping):
                p_json = json.dumps(dict(raw_payload), ensure_ascii=False)
            elif isinstance(entry.get("payload_json"), str):
                p_json = str(entry["payload_json"])
            else:
                p_json = "{}"
            status_val = str(entry.get("status") or "pending").strip() or "pending"
            attempts_val = max(0, int(entry.get("attempts") or 0))
            last_err = entry.get("last_error")
            created_val = int(entry.get("created_at") or 0)
            updated_val = entry.get("updated_at")
            inbox_rows_to_write.append(
                (
                    ekey,
                    etype,
                    p_json,
                    status_val,
                    attempts_val,
                    None if last_err in (None, "") else str(last_err)[:500],
                    created_val,
                    None if updated_val in (None, "") else str(updated_val),
                )
            )

    with _connect(db_path, paths=paths) as conn:
        conn.execute("DELETE FROM orders")
        if params_list:
            conn.executemany(_UPSERT_ORDER_SQL, params_list)

        if rows_to_write is not None:
            preserved_rows = []
            if prefixes:
                preserved_rows = [
                    (str(row[0]), str(row[1]), row[2])
                    for row in conn.execute("SELECT key, value_json, updated_at FROM kv_state").fetchall()
                    if str(row[0]).startswith(prefixes)
                ]
            conn.execute("DELETE FROM kv_state")
            combined_rows = rows_to_write + preserved_rows
            if combined_rows:
                conn.executemany(
                    "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                    combined_rows,
                )

        conn.execute("DELETE FROM event_inbox")
        if inbox_rows_to_write:
            conn.executemany(
                """
                INSERT INTO event_inbox (
                    event_key, event_type, payload_json, status, attempts, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                inbox_rows_to_write,
            )
    return True


def import_legacy_snapshot(
    orders: Iterable[Mapping[str, Any]],
    legacy_state: Mapping[str, Any],
    *,
    migrated_at: str,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Insert missing legacy orders and state keys atomically without overwriting newer SQLite rows."""
    with _connect(db_path, paths=paths) as conn:
        existing_ids = {str(r[0]) for r in conn.execute("SELECT order_id FROM orders").fetchall()}
        to_insert = [
            prepared
            for order in orders
            if isinstance(order, Mapping)
            and str(order.get("order_id") or "").strip() not in existing_ids
            and (prepared := _prepare_order_params(order)) is not None
        ]
        if to_insert:
            conn.executemany(_UPSERT_ORDER_SQL, to_insert)

        existing_keys = {str(r[0]) for r in conn.execute("SELECT key FROM kv_state").fetchall()}
        for key, value in (legacy_state or {}).items():
            key_str = str(key)
            if key_str not in existing_keys:
                conn.execute(
                    "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                    (key_str, json.dumps(value, ensure_ascii=False), migrated_at),
                )
        conn.execute(
            """
            INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            ("legacy_json_migrated_at", json.dumps(migrated_at), migrated_at),
        )
        return len(to_insert)
