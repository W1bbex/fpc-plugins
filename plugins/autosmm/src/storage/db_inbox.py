"""SQLite durable inbox for critical FunPay events that await worker dispatch."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

from .. import runtime as rt
from .db import connect, json_loads_optional

MAX_INBOX_ATTEMPTS = 5
INBOX_LEASE_SECONDS = 300


def enqueue_inbox_event(
    event_key: str,
    event_type: str,
    payload: Mapping[str, Any],
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Persist a critical incoming event idempotently before in-memory queue dispatch."""
    key = str(event_key or "").strip()
    etype = str(event_type or "").strip()
    if not key or not etype:
        return False
    encoded = json.dumps(dict(payload), ensure_ascii=False)
    now_epoch = int(time.time())
    now_text = rt.now_str()
    with connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO event_inbox (
                event_key, event_type, payload_json, status, attempts, last_error,
                lease_until, claim_token, created_at, updated_at
            ) VALUES (?, ?, ?, 'pending', 0, NULL, NULL, NULL, ?, ?)
            """,
            (key, etype, encoded, now_epoch, now_text),
        )
        return int(cursor.rowcount or 0) > 0


def claim_inbox_event(
    event_key: str,
    *,
    lease_seconds: int = INBOX_LEASE_SECONDS,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> str | None:
    """Atomically acquire a processing lease for one inbox event, returning claim_token or None."""
    key = str(event_key or "").strip()
    if not key:
        return None
    now_epoch = int(time.time())
    lease_until = now_epoch + max(1, int(lease_seconds))
    token = uuid.uuid4().hex
    now_text = rt.now_str()
    with connect(db_path, paths=paths) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            UPDATE event_inbox
            SET status = 'processing', lease_until = ?, claim_token = ?, updated_at = ?
            WHERE event_key = ?
              AND (status = 'pending' OR (status = 'processing' AND (lease_until IS NULL OR lease_until <= ?)))
            """,
            (lease_until, token, now_text, key, now_epoch),
        )
        return token if int(cursor.rowcount or 0) > 0 else None


def release_inbox_event_claim(
    event_key: str,
    *,
    claim_token: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Return a leased processing event back to pending without incrementing attempts."""
    key = str(event_key or "").strip()
    if not key:
        return False
    now_text = rt.now_str()
    with connect(db_path, paths=paths) as conn:
        if claim_token is not None:
            cursor = conn.execute(
                """
                UPDATE event_inbox
                SET status = 'pending', lease_until = NULL, claim_token = NULL, updated_at = ?
                WHERE event_key = ? AND status = 'processing' AND claim_token = ?
                """,
                (now_text, key, claim_token),
            )
        else:
            cursor = conn.execute(
                """
                UPDATE event_inbox
                SET status = 'pending', lease_until = NULL, claim_token = NULL, updated_at = ?
                WHERE event_key = ? AND status = 'processing'
                """,
                (now_text, key),
            )
        return int(cursor.rowcount or 0) > 0


def claim_pending_inbox_events(
    *,
    limit: int = 50,
    lease_seconds: int = INBOX_LEASE_SECONDS,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim pending or expired-lease inbox events FIFO."""
    cap = max(1, int(limit))
    now_epoch = int(time.time())
    lease_until = now_epoch + max(1, int(lease_seconds))
    now_text = rt.now_str()
    out: list[dict[str, Any]] = []
    with connect(db_path, paths=paths) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT event_key, event_type, payload_json, attempts, created_at
            FROM event_inbox
            WHERE status = 'pending'
               OR (status = 'processing' AND (lease_until IS NULL OR lease_until <= ?))
            ORDER BY created_at ASC, rowid ASC
            LIMIT ?
            """,
            (now_epoch, cap),
        ).fetchall()
        for row in rows:
            token = uuid.uuid4().hex
            cursor = conn.execute(
                """
                UPDATE event_inbox
                SET status = 'processing', lease_until = ?, claim_token = ?, updated_at = ?
                WHERE event_key = ?
                  AND (status = 'pending' OR (status = 'processing' AND (lease_until IS NULL OR lease_until <= ?)))
                """,
                (lease_until, token, now_text, str(row["event_key"]), now_epoch),
            )
            if int(cursor.rowcount or 0) <= 0:
                continue
            parsed_payload = json_loads_optional(row["payload_json"], {})
            out.append(
                {
                    "event_key": str(row["event_key"]),
                    "event_type": str(row["event_type"]),
                    "payload": parsed_payload if isinstance(parsed_payload, dict) else {},
                    "attempts": int(row["attempts"] or 0),
                    "created_at": int(row["created_at"] or 0),
                    "claim_token": token,
                }
            )
    return out


def mark_inbox_event_done(
    event_key: str,
    *,
    claim_token: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Remove a processed event from the durable inbox, optionally enforcing claim ownership."""
    key = str(event_key or "").strip()
    if not key:
        return False
    with connect(db_path, paths=paths) as conn:
        if claim_token is not None:
            cursor = conn.execute(
                "DELETE FROM event_inbox WHERE event_key = ? AND claim_token = ?",
                (key, claim_token),
            )
        else:
            cursor = conn.execute("DELETE FROM event_inbox WHERE event_key = ?", (key,))
        return int(cursor.rowcount or 0) > 0


def record_inbox_event_failure(
    event_key: str,
    error_text: str,
    *,
    max_attempts: int = MAX_INBOX_ATTEMPTS,
    claim_token: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> str:
    """Increment failure attempts for an active inbox event and quarantine poison pills as dead_letter."""
    key = str(event_key or "").strip()
    if not key:
        return "missing"
    limit = max(1, int(max_attempts))
    clipped_err = str(error_text or "")[:500]
    now_text = rt.now_str()
    with connect(db_path, paths=paths) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, attempts, claim_token FROM event_inbox WHERE event_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return "missing"
        current_status = str(row["status"] or "")
        if current_status not in ("pending", "processing"):
            return current_status
        if claim_token is not None and row["claim_token"] != claim_token:
            return "stale_claim"
        next_attempts = int(row["attempts"] or 0) + 1
        next_status = "dead_letter" if next_attempts >= limit else "pending"
        conn.execute(
            """
            UPDATE event_inbox
            SET status = ?, attempts = ?, last_error = ?, lease_until = NULL, claim_token = NULL, updated_at = ?
            WHERE event_key = ? AND status IN ('pending', 'processing')
            """,
            (next_status, next_attempts, clipped_err, now_text, key),
        )
        return next_status


def list_pending_inbox_events(
    *,
    limit: int = 50,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return pending durable inbox events ordered FIFO."""
    cap = max(1, int(limit))
    with connect(db_path, read_only=True, paths=paths) as conn:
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
    out: list[dict[str, Any]] = []
    for row in rows:
        parsed_payload = json_loads_optional(row["payload_json"], {})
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
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, int]:
    """Return count of pending and dead_letter events in event_inbox."""
    counts: dict[str, int] = {"pending": 0, "dead_letter": 0}
    with connect(db_path, read_only=True, paths=paths) as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM event_inbox GROUP BY status").fetchall()
    for row in rows:
        status = str(row["status"] or "")
        counts[status] = int(row["cnt"] or 0)
    return counts


def list_dead_letter_inbox_events(
    *,
    limit: int = 20,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return dead_letter inbox events ordered FIFO with last error details."""
    cap = max(1, int(limit))
    with connect(db_path, read_only=True, paths=paths) as conn:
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
    out: list[dict[str, Any]] = []
    for row in rows:
        parsed_payload = json_loads_optional(row["payload_json"], {})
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
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Reset a dead_letter inbox event back to pending with zero attempts."""
    key = str(event_key or "").strip()
    if not key:
        return False
    now_text = rt.now_str()
    with connect(db_path, paths=paths) as conn:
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
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Reset all dead_letter inbox events back to pending for replay."""
    now_text = rt.now_str()
    with connect(db_path, paths=paths) as conn:
        cursor = conn.execute(
            """
            UPDATE event_inbox
            SET status = 'pending', attempts = 0, last_error = NULL, updated_at = ?
            WHERE status = 'dead_letter'
            """,
            (now_text,),
        )
        return int(cursor.rowcount or 0)


def clear_dead_letter_events(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Delete all dead_letter events from event_inbox."""
    with connect(db_path, paths=paths) as conn:
        cursor = conn.execute("DELETE FROM event_inbox WHERE status = 'dead_letter'")
        return int(cursor.rowcount or 0)

