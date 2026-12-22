"""SQLite key-value runtime state and atomic snapshot import/export operations."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from .. import runtime as rt
from .db import connect
from .db_order_mapper import (
    UPSERT_ORDER_SQL,
)
from .db_order_mapper import (
    prepare_order_params as _prepare_order_params,
)
from .db_order_mapper import (
    row_to_order_dict as _row_to_order_dict,
)

logger = logging.getLogger("FPC.autosmm")


def _decode_state_rows(rows: Iterable[sqlite3.Row], *, strict: bool = False) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for row in rows:
        try:
            state[str(row["key"])] = json.loads(row["value_json"])
        except (ValueError, TypeError) as exc:
            if strict:
                raise ValueError(f"Повреждённый JSON в kv_state для ключа '{row['key']}'") from exc
            logger.warning(f"Invalid JSON in kv_state for key '{row['key']}', skipping.")
    return state


def load_state(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, Any]:
    """Load all persisted key-value runtime state entries."""
    with connect(db_path, read_only=True, paths=paths) as conn:
        return _decode_state_rows(conn.execute("SELECT key, value_json FROM kv_state").fetchall())


def save_state(
    state: Mapping[str, Any],
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Replace the entire kv_state store atomically."""
    ts_now = rt.now_str()
    rows_to_write = [
        (str(key), json.dumps(value, ensure_ascii=False), ts_now)
        for key, value in (state or {}).items()
    ]
    with connect(db_path, paths=paths) as conn:
        conn.execute("DELETE FROM kv_state")
        if rows_to_write:
            conn.executemany(
                "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                rows_to_write,
            )
    return True


def update_state_fields(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Atomically upsert one or more kv_state keys and return the updated full state."""
    ts_now = rt.now_str()
    with connect(db_path, paths=paths) as conn:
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


def _validate_order_rows_json(order_rows: list[sqlite3.Row]) -> None:
    for row in order_rows:
        for col in ("buyer_id_json", "order_amount_json", "order_price_json", "extra_json"):
            raw_json = row[col]
            if raw_json in (None, ""):
                continue
            try:
                parsed_val = json.loads(raw_json)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Corrupted JSON in orders.{col} for order '{row['order_id']}'") from exc
            if col == "extra_json" and not isinstance(parsed_val, dict):
                raise ValueError(f"Invalid JSON type in orders.{col} for order '{row['order_id']}'")


def _decode_inbox_rows(inbox_rows: list[sqlite3.Row], *, strict: bool) -> list[dict[str, Any]]:
    inbox_items: list[dict[str, Any]] = []
    for row in inbox_rows:
        try:
            decoded_payload = json.loads(row["payload_json"])
        except (ValueError, TypeError) as exc:
            if strict:
                raise ValueError(f"Corrupted JSON in event_inbox for event '{row['event_key']}'") from exc
            decoded_payload = {}
        if strict and not isinstance(decoded_payload, dict):
            raise ValueError(f"Invalid JSON type in event_inbox for event '{row['event_key']}'")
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
    return inbox_items


def export_snapshot(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Export orders, kv_state, and event_inbox in a single read transaction for backups."""
    with connect(db_path, read_only=True, paths=paths) as conn:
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
            _validate_order_rows_json(order_rows)
        return {
            "orders": [_row_to_order_dict(row) for row in order_rows],
            "state": _decode_state_rows(state_rows, strict=strict),
            "event_inbox": _decode_inbox_rows(inbox_rows, strict=strict),
        }


def _prepare_snapshot_orders(orders: Iterable[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    params_list: list[tuple[Any, ...]] = []
    seen_order_ids: dict[str, int] = {}
    for idx, item in enumerate(list(orders or [])):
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
    return params_list


def _prepare_snapshot_state_rows(
    state: Mapping[str, Any] | None,
    *,
    prefixes: tuple[str, ...],
    ts_now: str,
) -> list[tuple[str, str, str]] | None:
    if state is None:
        return None
    if not isinstance(state, Mapping):
        raise ValueError(f"Invalid state entry in snapshot: expected mapping, got {type(state).__name__}")
    return [
        (str(key), json.dumps(value, ensure_ascii=False), ts_now)
        for key, value in state.items()
        if not (prefixes and str(key).startswith(prefixes))
    ]


def _encode_inbox_entry_row(entry: Any, idx: int, seen_event_keys: dict[str, int]) -> tuple[Any, ...]:
    if not isinstance(entry, Mapping):
        raise ValueError(
            f"Invalid event_inbox entry in snapshot at index {idx}: expected mapping, got {type(entry).__name__}"
        )
    ekey = str(entry.get("event_key") or "").strip()
    etype = str(entry.get("event_type") or "").strip()
    if not ekey or not etype:
        raise ValueError(f"event_inbox entry at index {idx} missing required event_key or event_type")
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
    last_err = entry.get("last_error")
    updated_val = entry.get("updated_at")
    return (
        ekey,
        etype,
        p_json,
        str(entry.get("status") or "pending").strip() or "pending",
        max(0, int(entry.get("attempts") or 0)),
        None if last_err in (None, "") else str(last_err)[:500],
        int(entry.get("created_at") or 0),
        None if updated_val in (None, "") else str(updated_val),
    )


def _prepare_snapshot_inbox_rows(event_inbox: Iterable[Mapping[str, Any]] | None) -> list[tuple[Any, ...]] | None:
    if event_inbox is None:
        return None
    if isinstance(event_inbox, (str, bytes, Mapping)):
        raise ValueError("Invalid event_inbox entry in snapshot: expected sequence of mappings")
    seen_event_keys: dict[str, int] = {}
    return [_encode_inbox_entry_row(entry, idx, seen_event_keys) for idx, entry in enumerate(event_inbox)]


def _replace_kv_state_rows(
    conn: sqlite3.Connection,
    rows_to_write: list[tuple[str, str, str]],
    prefixes: tuple[str, ...],
) -> None:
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


def restore_snapshot(
    orders: Iterable[Mapping[str, Any]],
    state: Mapping[str, Any] | None = None,
    *,
    event_inbox: Iterable[Mapping[str, Any]] | None = None,
    clear_inbox: bool = True,
    preserve_state_prefixes: tuple[str, ...] = (),
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Replace orders, optional kv_state, and event_inbox atomically from a snapshot.

    When ``event_inbox`` is provided, the table is replaced with those rows.
    When ``event_inbox`` is ``None``, existing inbox rows are cleared if
    ``clear_inbox`` is True (default, matching v2-without-inbox restores) or
    preserved untouched if ``clear_inbox`` is False.
    """
    ts_now = rt.now_str()
    prefixes = tuple(str(p) for p in preserve_state_prefixes if p)
    params_list = _prepare_snapshot_orders(orders)
    rows_to_write = _prepare_snapshot_state_rows(state, prefixes=prefixes, ts_now=ts_now)
    inbox_rows_to_write = _prepare_snapshot_inbox_rows(event_inbox)

    with connect(db_path, paths=paths) as conn:
        conn.execute("DELETE FROM orders")
        if params_list:
            conn.executemany(UPSERT_ORDER_SQL, params_list)
        if rows_to_write is not None:
            _replace_kv_state_rows(conn, rows_to_write, prefixes)
        if inbox_rows_to_write is not None or clear_inbox:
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
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Insert missing legacy orders and state keys atomically without overwriting newer SQLite rows."""
    with connect(db_path, paths=paths) as conn:
        existing_ids = {str(r[0]) for r in conn.execute("SELECT order_id FROM orders").fetchall()}
        to_insert = []
        for order in orders:
            if not isinstance(order, Mapping):
                continue
            prepared = _prepare_order_params(order)
            if prepared is None:
                continue
            resolved_id = str(prepared[0])
            if resolved_id in existing_ids:
                continue
            existing_ids.add(resolved_id)
            to_insert.append(prepared)
        if to_insert:
            conn.executemany(UPSERT_ORDER_SQL, to_insert)

        existing_keys = {str(r[0]) for r in conn.execute("SELECT key FROM kv_state").fetchall()}
        for key, value in (legacy_state or {}).items():
            key_str = str(key)
            if key_str not in existing_keys:
                existing_keys.add(key_str)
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
