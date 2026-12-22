"""Sharded event mailbox queues, worker pool lifecycle, and emergency memory spill."""

from __future__ import annotations

import collections
import logging
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..storage import db_inbox

logger = logging.getLogger("FPC.autosmm")

DEFAULT_EVENT_WORKER_COUNT = 4
DEFAULT_EVENT_SHARD_QUEUE_MAXSIZE = 512
DEFAULT_EVENT_CRITICAL_OVERFLOW_MAXSIZE = 512
DEFAULT_EVENT_ENQUEUE_TIMEOUT_SECONDS = 0.25
MEMORY_INBOX_SPILL_MAX = 256


class ShardMailbox:
    """Thread-safe bounded shard mailbox with backpressure, drain, and post-timeout abort."""

    def __init__(self, maxsize: int, critical_overflow: int) -> None:
        self._maxsize = max(1, int(maxsize))
        self._hard_limit = self._maxsize + max(0, int(critical_overflow))
        self._cond = threading.Condition()
        self._items: collections.deque[tuple[Any, Any, str | None]] = collections.deque()
        self._unfinished = 0
        self._closed = False
        self._draining = False
        self._aborted = False

    def qsize(self) -> int:
        with self._cond:
            return len(self._items)

    def enqueue(
        self,
        item: tuple[Any, Any, str | None],
        *,
        timeout: float = 0.0,
        allow_critical_overflow: bool = False,
    ) -> str:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while len(self._items) >= self._maxsize and not self._closed and not self._aborted:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

            if self._closed or self._aborted:
                return "closed"

            if len(self._items) < self._maxsize:
                self._items.append(item)
                self._unfinished += 1
                self._cond.notify_all()
                return "ok"

            if allow_critical_overflow and len(self._items) < self._hard_limit:
                self._items.append(item)
                self._unfinished += 1
                self._cond.notify_all()
                return "overflow"

            return "full"

    def pop_next(self) -> tuple[Any, Any, str | None] | None:
        with self._cond:
            while True:
                if self._aborted:
                    return None
                if self._items:
                    item = self._items.popleft()
                    self._cond.notify_all()
                    return item
                if self._draining or self._closed:
                    return None
                self._cond.wait()

    def task_done(self) -> None:
        with self._cond:
            if self._unfinished > 0:
                self._unfinished -= 1
            self._cond.notify_all()

    def wait_all_done(self, deadline: float) -> bool:
        with self._cond:
            while self._unfinished > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def begin_drain(self) -> None:
        with self._cond:
            self._closed = True
            self._draining = True
            self._cond.notify_all()

    def abort_and_drain_items(self) -> list[tuple[Any, Any, str | None]]:
        with self._cond:
            self._closed = True
            self._draining = True
            self._aborted = True
            items = list(self._items)
            if items:
                self._items.clear()
                self._unfinished = max(0, self._unfinished - len(items))
            self._cond.notify_all()
            return items

    def abort(self) -> int:
        return len(self.abort_and_drain_items())


@dataclass
class EventQueueRuntime:
    """Cohesive owner for shard mailboxes, worker threads, and emergency spill state."""

    workers_lock: threading.RLock = field(default_factory=threading.RLock)
    spill_lock: threading.Lock = field(default_factory=threading.Lock)
    memory_spill: collections.OrderedDict[str, tuple[str, dict[str, Any]]] = field(
        default_factory=collections.OrderedDict
    )
    shard_queues: list[ShardMailbox] = field(default_factory=list)
    event_workers: list[threading.Thread] = field(default_factory=list)
    lingering_workers: list[threading.Thread] = field(default_factory=list)


_QUEUE_RUNTIME = EventQueueRuntime()


def clear_memory_inbox_spill() -> None:
    """Clear emergency in-memory inbox spill buffer (used in isolated tests)."""
    with _QUEUE_RUNTIME.spill_lock:
        _QUEUE_RUNTIME.memory_spill.clear()


def spool_inbox_event_in_memory(event_key: str, event_type: str, payload: dict[str, Any]) -> bool:
    """Store an event payload in bounded memory spill when SQLite persistence is unavailable."""
    with _QUEUE_RUNTIME.spill_lock:
        if event_key in _QUEUE_RUNTIME.memory_spill:
            return True
        if len(_QUEUE_RUNTIME.memory_spill) >= MEMORY_INBOX_SPILL_MAX:
            return False
        _QUEUE_RUNTIME.memory_spill[event_key] = (event_type, dict(payload))
        return True


def flush_memory_inbox_spill() -> int:
    """Flush buffered emergency events back into durable SQLite `event_inbox`."""
    with _QUEUE_RUNTIME.spill_lock:
        snapshot = list(_QUEUE_RUNTIME.memory_spill.items())
    if not snapshot:
        return 0
    flushed = 0
    for key, (ev_type, ev_payload) in snapshot:
        try:
            db_inbox.enqueue_inbox_event(key, ev_type, ev_payload)
        except (sqlite3.Error, OSError) as exc:
            logger.debug("Deferred flushing memory spill %s to event_inbox: %s", key, exc)
            break
        except (ValueError, TypeError) as exc:
            logger.warning("Dropping malformed memory spill entry %s: %s", key, exc)
            with _QUEUE_RUNTIME.spill_lock:
                _QUEUE_RUNTIME.memory_spill.pop(key, None)
            continue
        with _QUEUE_RUNTIME.spill_lock:
            _QUEUE_RUNTIME.memory_spill.pop(key, None)
        flushed += 1
    return flushed


def persist_inbox_event(
    event_key: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    allow_memory_spill: bool = False,
) -> tuple[str | None, bool]:
    """Persist an event into SQLite `event_inbox` with optional emergency memory spill."""
    try:
        db_inbox.enqueue_inbox_event(event_key, event_type, payload)
        return event_key, False
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("Failed persisting %s to event_inbox (%s): %s", event_type, event_key, exc)
        if allow_memory_spill:
            return None, spool_inbox_event_in_memory(event_key, event_type, payload)
        return None, False


def _claim_worker_inbox_event(inbox_key: str) -> tuple[bool, str | None]:
    """Claim an inbox event for this worker; return (should_dispatch, claim_token)."""
    try:
        token = db_inbox.claim_inbox_event(inbox_key)
    except (sqlite3.Error, OSError) as db_exc:
        logger.warning("Failed claiming inbox event %s: %s", inbox_key, db_exc)
        return True, None
    if token is None:
        return False, None
    return True, token


def _finish_worker_inbox_event(inbox_key: str | None, claim_token: str | None) -> None:
    if not inbox_key:
        return
    try:
        db_inbox.mark_inbox_event_done(inbox_key, claim_token=claim_token)
    except (sqlite3.Error, OSError) as db_exc:
        logger.warning("Failed removing processed inbox event %s: %s", inbox_key, db_exc)


def _fail_worker_inbox_event(
    inbox_key: str | None,
    claim_token: str | None,
    exc: Exception,
    record_failure_fn: Callable[[str, str], str],
) -> None:
    if not inbox_key:
        return
    try:
        if claim_token is not None:
            db_inbox.release_inbox_event_claim(inbox_key, claim_token=claim_token)
        record_failure_fn(inbox_key, str(exc))
    except (sqlite3.Error, OSError) as db_exc:
        logger.warning("Failed recording inbox failure %s: %s", inbox_key, db_exc)


def _shard_worker_loop(
    mailbox: ShardMailbox,
    dispatch_fn: Callable[[Any, Any], None],
    record_failure_fn: Callable[[str, str], str],
) -> None:
    while True:
        item = mailbox.pop_next()
        if item is None:
            return
        inbox_key: str | None = None
        claim_token: str | None = None
        try:
            c, e, inbox_key = item
            if inbox_key:
                should_dispatch, claim_token = _claim_worker_inbox_event(inbox_key)
                if not should_dispatch:
                    continue
            dispatch_fn(c, e)
            _finish_worker_inbox_event(inbox_key, claim_token)
        except Exception as exc:
            logger.exception(f"Unhandled exception in AutoSMM event worker: {exc}")
            _fail_worker_inbox_event(inbox_key, claim_token, exc, record_failure_fn)
        finally:
            mailbox.task_done()


def ensure_event_workers_locked(
    *,
    worker_count: int,
    queue_maxsize: int,
    critical_overflow: int,
    dispatch_fn: Callable[[Any, Any], None],
    record_failure_fn: Callable[[str, str], str],
    queue_runtime: EventQueueRuntime | None = None,
) -> None:
    """Create or replace dead shard worker threads under `queue_runtime.workers_lock`."""
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    count = max(1, int(worker_count))
    if len(qr.shard_queues) == count and len(qr.event_workers) == count:
        if all(worker.is_alive() for worker in qr.event_workers):
            return
    if len(qr.shard_queues) != count:
        qr.shard_queues[:] = [ShardMailbox(queue_maxsize, critical_overflow) for _ in range(count)]
    rebuilt_workers: list[threading.Thread] = []
    for idx in range(count):
        existing = qr.event_workers[idx] if idx < len(qr.event_workers) else None
        if existing is not None and existing.is_alive():
            rebuilt_workers.append(existing)
            continue
        worker = threading.Thread(
            target=_shard_worker_loop,
            args=(qr.shard_queues[idx], dispatch_fn, record_failure_fn),
            name=f"autosmm-event-worker-{idx}",
            daemon=True,
        )
        worker.start()
        rebuilt_workers.append(worker)
    qr.event_workers[:] = rebuilt_workers


def start_event_workers(
    *,
    worker_count: int,
    queue_maxsize: int,
    critical_overflow: int,
    dispatch_fn: Callable[[Any, Any], None],
    record_failure_fn: Callable[[str, str], str],
    queue_runtime: EventQueueRuntime | None = None,
) -> None:
    """Start or verify sharded background worker threads for FunPay event dispatch."""
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    with qr.workers_lock:
        ensure_event_workers_locked(
            worker_count=worker_count,
            queue_maxsize=queue_maxsize,
            critical_overflow=critical_overflow,
            dispatch_fn=dispatch_fn,
            record_failure_fn=record_failure_fn,
            queue_runtime=qr,
        )


def enqueue_to_shard(
    shard_key: str,
    item: tuple[Any, Any, str | None],
    *,
    worker_count: int,
    queue_maxsize: int,
    critical_overflow: int,
    timeout: float,
    allow_critical_overflow: bool,
    dispatch_fn: Callable[[Any, Any], None],
    record_failure_fn: Callable[[str, str], str],
    is_running_fn: Callable[[], bool],
    queue_runtime: EventQueueRuntime | None = None,
) -> tuple[int | None, str, int]:
    """Select target shard mailbox under lock, enqueue outside lock, and return status."""
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    with qr.workers_lock:
        if not is_running_fn():
            return None, "stopped", 0
        ensure_event_workers_locked(
            worker_count=worker_count,
            queue_maxsize=queue_maxsize,
            critical_overflow=critical_overflow,
            dispatch_fn=dispatch_fn,
            record_failure_fn=record_failure_fn,
            queue_runtime=qr,
        )
        shard_idx = zlib.crc32(shard_key.encode("utf-8")) % len(qr.shard_queues)
        target_mailbox = qr.shard_queues[shard_idx]

    outcome = target_mailbox.enqueue(
        item,
        timeout=timeout,
        allow_critical_overflow=allow_critical_overflow,
    )
    return shard_idx, outcome, target_mailbox.qsize()


def flush_event_queue(timeout: float = 5.0, *, queue_runtime: EventQueueRuntime | None = None) -> bool:
    """Wait up to `timeout` seconds for all currently queued events to complete."""
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    with qr.workers_lock:
        mailboxes = list(qr.shard_queues)
    deadline = time.monotonic() + max(0.0, float(timeout))
    for mailbox in mailboxes:
        if not mailbox.wait_all_done(deadline):
            return False
    return True


def _detach_workers_locked(
    queue_runtime: EventQueueRuntime | None = None,
) -> tuple[list[ShardMailbox], list[threading.Thread]]:
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    with qr.workers_lock:
        mailboxes = list(qr.shard_queues)
        workers = list(qr.event_workers)
        qr.shard_queues.clear()
        qr.event_workers.clear()
        live_lingering = [
            worker
            for worker in qr.lingering_workers
            if callable(getattr(worker, "is_alive", None)) and worker.is_alive()
        ]
        qr.lingering_workers[:] = live_lingering
        wait_workers = workers + [w for w in live_lingering if w not in workers]
        return mailboxes, wait_workers


def _join_workers_until(wait_workers: list[threading.Thread], deadline: float) -> None:
    current = threading.current_thread()
    for worker in wait_workers:
        is_alive_fn = getattr(worker, "is_alive", None)
        if worker is current or (callable(is_alive_fn) and not is_alive_fn()):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        join_fn = getattr(worker, "join", None)
        if callable(join_fn):
            join_fn(timeout=max(0.05, remaining))


def _record_lingering_workers(
    wait_workers: list[threading.Thread],
    queue_runtime: EventQueueRuntime | None = None,
) -> bool:
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    current = threading.current_thread()
    still_alive = [
        worker
        for worker in wait_workers
        if worker is not current
        and callable(getattr(worker, "is_alive", None))
        and worker.is_alive()
    ]
    if still_alive:
        with qr.workers_lock:
            for worker in still_alive:
                if worker not in qr.lingering_workers:
                    qr.lingering_workers.append(worker)
    return not still_alive


def stop_event_workers(
    *,
    drain: bool = True,
    timeout: float = 5.0,
    on_aborted_items: Callable[[list[tuple[Any, Any, str | None]]], None] | None = None,
    queue_runtime: EventQueueRuntime | None = None,
) -> bool:
    """Stop all sharded event workers cleanly and persist aborted items when draining."""
    qr = queue_runtime if queue_runtime is not None else _QUEUE_RUNTIME
    mailboxes, wait_workers = _detach_workers_locked(qr)
    for mailbox in mailboxes:
        if drain:
            mailbox.begin_drain()
        else:
            mailbox.abort()

    _join_workers_until(wait_workers, time.monotonic() + max(0.0, float(timeout)))

    aborted_items: list[tuple[Any, Any, str | None]] = []
    for mailbox in mailboxes:
        aborted_items.extend(mailbox.abort_and_drain_items())
    if drain and aborted_items and on_aborted_items is not None:
        on_aborted_items(aborted_items)
    if drain:
        flush_memory_inbox_spill()
    if aborted_items:
        logger.warning(
            "Aborted %s queued FunPay event(s) during worker shutdown (drain=%s)",
            len(aborted_items),
            drain,
        )
    return _record_lingering_workers(wait_workers, qr)
