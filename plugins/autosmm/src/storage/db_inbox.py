"""SQLite durable inbox for critical FunPay events that await worker dispatch."""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Mapping, Optional

from .. import runtime as rt
from .db import _connect, _json_loads_optional

MAX_INBOX_ATTEMPTS = 5


def enqueue_inbox_event(
    event_key: str,
    event_type: str,
    payload: Mapping[str, Any],
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Persist a critical incoming event idempotently before in-memory queue dispatch."""
    key = str(event_key or "").strip()
    etype = str(event_type or "").strip()
    if not key or not etype:
        return False
    encoded = json.dumps(dict(payload), ensure_ascii=False)
    now_epoch = int(time.time())
    now_text = rt.now_str()
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO event_inbox (
                event_key, event_type, payload_json, status, attempts, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, 'pending', 0, NULL, ?, ?)
            """,
            (key, etype, encoded, now_epoch, now_text),
        )
        return int(cursor.rowcount or 0) > 0


def mark_inbox_event_done(
    event_key: str,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Remove a processed event from the durable inbox."""
    key = str(event_key or "").strip()
    if not key:
        return False
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute("DELETE FROM event_inbox WHERE event_key = ?", (key,))
        return int(cursor.rowcount or 0) > 0


def record_inbox_event_failure(
    event_key: str,
    error_text: str,
    *,
    max_attempts: int = MAX_INBOX_ATTEMPTS,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> str:
    """Increment failure attempts for an inbox event and quarantine poison pills as dead_letter."""
    key = str(event_key or "").strip()
    if not key:
        return "missing"
    limit = max(1, int(max_attempts))
    clipped_err = str(error_text or "")[:500]
    now_text = rt.now_str()
    with _connect(db_path, paths=paths) as conn:
        row = conn.execute("SELECT attempts FROM event_inbox WHERE event_key = ?", (key,)).fetchone()
        if row is None:
            return "missing"
        next_attempts = int(row["attempts"] or 0) + 1
        next_status = "dead_letter" if next_attempts >= limit else "pending"
        conn.execute(
            """
            UPDATE event_inbox
            SET status = ?, attempts = ?, last_error = ?, updated_at = ?
            WHERE event_key = ?
            """,
            (next_status, next_attempts, clipped_err, now_text, key),
        )
        return next_status


def list_pending_inbox_events(
    *,
    limit: int = 50,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[Dict[str, Any]]:
    """Return pending durable inbox events ordered FIFO."""
    cap = max(1, int(limit))
    with _connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute(
            """
            SELECT event_key, event_type, payload_json, attempts, created_at
            FROM event_inbox
            WHERE status = 'pending'
            ORDER BY created_at ASC, rowid ASC
            LIMIT ?
            """,
            (cap,),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        parsed_payload = _json_loads_optional(row["payload_json"], {})
        out.append(
            {
                "event_key": str(row["event_key"]),
                "event_type": str(row["event_type"]),
                "payload": parsed_payload if isinstance(parsed_payload, dict) else {},
                "attempts": int(row["attempts"] or 0),
                "created_at": int(row["created_at"] or 0),
            }
        )
    return out


def get_inbox_counts(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Dict[str, int]:
    """Return count of pending and dead_letter events in event_inbox."""
    counts: Dict[str, int] = {"pending": 0, "dead_letter": 0}
    with _connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM event_inbox GROUP BY status").fetchall()
    for row in rows:
        status = str(row["status"] or "")
        counts[status] = int(row["cnt"] or 0)
    return counts


def list_dead_letter_inbox_events(
    *,
    limit: int = 20,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[Dict[str, Any]]:
    """Return dead_letter inbox events ordered FIFO with last error details."""
    cap = max(1, int(limit))
    with _connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute(
            """
            SELECT event_key, event_type, payload_json, attempts, last_error, created_at, updated_at
            FROM event_inbox
            WHERE status = 'dead_letter'
            ORDER BY created_at ASC, rowid ASC
            LIMIT ?
            """,
            (cap,),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        parsed_payload = _json_loads_optional(row["payload_json"], {})
        out.append(
            {
                "event_key": str(row["event_key"]),
                "event_type": str(row["event_type"]),
                "payload": parsed_payload if isinstance(parsed_payload, dict) else {},
                "attempts": int(row["attempts"] or 0),
                "last_error": str(row["last_error"] or ""),
                "created_at": int(row["created_at"] or 0),
                "updated_at": str(row["updated_at"] or ""),
            }
        )
    return out


def requeue_inbox_event(
    event_key: str,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Reset a dead_letter inbox event back to pending with zero attempts."""
    key = str(event_key or "").strip()
    if not key:
        return False
    now_text = rt.now_str()
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            UPDATE event_inbox
            SET status = 'pending', attempts = 0, last_error = NULL, updated_at = ?
            WHERE event_key = ? AND status = 'dead_letter'
            """,
            (now_text, key),
        )
        return int(cursor.rowcount or 0) > 0


def requeue_all_dead_letter_events(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Reset all dead_letter inbox events back to pending for replay."""
    now_text = rt.now_str()
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            UPDATE event_inbox
            SET status = 'pending', attempts = 0, last_error = NULL, updated_at = ?
            WHERE status = 'dead_letter'
            """,
            (now_text,),
        )
        return int(cursor.rowcount or 0)


def delete_dead_letter_event(
    event_key: str,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Delete a single dead_letter event from event_inbox."""
    key = str(event_key or "").strip()
    if not key:
        return False
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            "DELETE FROM event_inbox WHERE event_key = ? AND status = 'dead_letter'",
            (key,),
        )
        return int(cursor.rowcount or 0) > 0


def clear_dead_letter_events(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Delete all dead_letter events from event_inbox."""
    with _connect(db_path, paths=paths) as conn:
        cursor = conn.execute("DELETE FROM event_inbox WHERE status = 'dead_letter'")
        return int(cursor.rowcount or 0)

