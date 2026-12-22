"""Background update scheduler and Hub Cardinal lifecycle hooks."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import hub_api
from .core import collect_pending_updates
from .hub_updates import notify_hub_update
from .manual_updates import include_manual_installs, notification_chat
from .post_restart import (
    arm_post_restart_fallback,
    get_post_restart_state,
    reset_post_restart_state,
    schedule_post_restart_attempt,
    stop_post_restart_workers,
)
from .runtime import (
    RESTART_NOTICE_TTL_SECONDS,
    STOP_EVENT,
    UPDATE_CHECK_INITIAL_DELAY_SECONDS,
    UPDATE_WAKE_EVENT,
    close_file_logging,
    configure_file_logging,
    join_tracked_threads,
    logger,
)
from .storage import load_data, peek_pending_restart, process_pending_deletions, update_data
from .transport import call_tg_html
from .ui import render_update_notification

POST_RESTART_INITIAL_DELAY_SECONDS = 1.0


@dataclass
class _LifecycleState:
    """Thread-safe holder replacing module-level globals for the update checker worker."""

    update_thread_lock: threading.Lock = field(default_factory=threading.Lock)
    update_thread: threading.Thread | None = None
    update_stop_event: threading.Event | None = None
    update_wake_event: threading.Event | None = None


_STATE = _LifecycleState()


def wake_update_checker() -> None:
    """Wake both legacy global wake event and the active reloadable update loop."""
    UPDATE_WAKE_EVENT.set()
    with _STATE.update_thread_lock:
        if _STATE.update_wake_event is not None:
            _STATE.update_wake_event.set()


def _send_pending_plugin_updates(bot: Any, tg_id: Any, pending: list[Any], notify_enabled: bool) -> int:
    sent_count = 0
    for update in pending:
        text, kb = render_update_notification(update, notify_enabled=notify_enabled)
        try:
            call_tg_html(
                lambda t, rm: bot.send_message(tg_id, t, parse_mode="HTML", reply_markup=rm),
                text,
                reply_markup=kb,
            )
        except Exception as exc:
            logger.error("Failed sending update notification for %s: %s", update["id"], exc)
            continue

        update_key = update["update_key"]
        try:
            def _mark_notified(cur: dict[str, Any], key: str = update_key) -> None:
                notified = cur.get("notified_updates")
                if not isinstance(notified, dict):
                    notified = {}
                    cur["notified_updates"] = notified
                notified[key] = -1

            update_data(_mark_notified)
            sent_count += 1
        except OSError:
            logger.exception("Failed recording notified update state for %s", update_key)
    return sent_count


def run_update_check_cycle(cardinal: Any) -> int:
    """Check Hub and installed plugins without requiring the owner to open /hub."""
    data = load_data()
    if not data.get("auto_check_updates", True):
        return 0
    tg_id = notification_chat(cardinal, data)
    if not tg_id:
        return 0

    if not data.get("notify_updates", True):
        user = type("UserObj", (), {"id": tg_id, "username": ""})()
        hub_api.fetch_hub_latest_version(cardinal, user)
        hub_api.get_plugins()
        return 0

    tg = getattr(cardinal, "telegram", None)
    bot = getattr(tg, "bot", None)
    if tg is None or bot is None:
        return 0

    notification_data = {**data, "owner_tg_id": tg_id}
    sent_count = notify_hub_update(cardinal, notification_data)
    plugins = hub_api.get_plugins()
    if not plugins:
        return sent_count

    snapshot = include_manual_installs(cardinal, plugins, notification_data)
    pending = collect_pending_updates(snapshot, plugins, time.time())
    if not pending:
        return sent_count
    return sent_count + _send_pending_plugin_updates(bot, tg_id, pending, bool(data.get("notify_updates", True)))


def _update_checker_loop(
    cardinal: Any,
    stop_event: threading.Event,
    wake_event: threading.Event | None = None,
) -> None:
    """Daemon loop that sleeps cleanly even when no plugins are installed."""
    wake = wake_event or UPDATE_WAKE_EVENT
    if stop_event.wait(UPDATE_CHECK_INITIAL_DELAY_SECONDS):
        return
    while not stop_event.is_set():
        wake.clear()
        try:
            run_update_check_cycle(cardinal)
        except Exception:
            logger.exception("Update checker error")
        if stop_event.is_set():
            break
        try:
            data = load_data()
        except OSError:
            logger.exception("Update checker failed reading Hub config")
            data = {}
        raw_interval = data.get("update_check_interval_minutes", 30)
        interval = (
            raw_interval
            if isinstance(raw_interval, int) and not isinstance(raw_interval, bool) and 5 <= raw_interval <= 10080
            else 30
        )
        if stop_event.is_set():
            break
        wake.wait(interval * 60)


def prepare_lifecycle_for_init() -> None:
    """Reset runtime stop/wake flags and clean deferred plugin deletions at pre_init."""
    configure_file_logging()
    process_pending_deletions()
    reset_post_restart_state()
    UPDATE_WAKE_EVENT.clear()
    STOP_EVENT.clear()


def start_lifecycle_workers(cardinal: Any, *, arm_fallback: bool) -> None:
    """Spawn update checker thread and optional post-restart fallback watcher."""
    run_stop = threading.Event()
    with _STATE.update_thread_lock:
        if _STATE.update_stop_event is not None:
            _STATE.update_stop_event.set()
        if _STATE.update_wake_event is not None:
            _STATE.update_wake_event.set()
        run_wake = threading.Event()
        _STATE.update_stop_event = run_stop
        _STATE.update_wake_event = run_wake
        thread = threading.Thread(
            target=_update_checker_loop,
            args=(cardinal, run_stop, run_wake),
            name="W1bbexHubUpdateChecker",
            daemon=True,
        )
        _STATE.update_thread = thread
        thread.start()
    if arm_fallback:
        arm_post_restart_fallback(cardinal, stop_event=run_stop)


def stop_hub(*_args: Any, timeout: float = 5.0, **_kwargs: Any) -> None:
    """Cardinal BIND_TO_DELETE entry point signaling background loops to stop and joining them."""
    STOP_EVENT.set()
    with _STATE.update_thread_lock:
        if _STATE.update_stop_event is not None:
            _STATE.update_stop_event.set()
        if _STATE.update_wake_event is not None:
            _STATE.update_wake_event.set()
        update_thread = _STATE.update_thread
    UPDATE_WAKE_EVENT.set()
    if (
        update_thread is not None
        and update_thread is not threading.current_thread()
        and update_thread.is_alive()
    ):
        update_thread.join(timeout=max(0.0, float(timeout)))
        if update_thread.is_alive():
            logger.warning("W1bbex Hub update thread did not stop within %.1fs", timeout)
    with _STATE.update_thread_lock:
        if _STATE.update_thread is update_thread and (update_thread is None or not update_thread.is_alive()):
            _STATE.update_thread = None
            _STATE.update_stop_event = None
            _STATE.update_wake_event = None
    stop_post_restart_workers(timeout=timeout)
    join_tracked_threads(timeout=min(max(0.0, float(timeout)), 2.0))
    close_file_logging()


def post_init_cardinal(cardinal: Any) -> None:
    """Cardinal BIND_TO_POST_INIT entry point sending verified post-restart UI report."""
    configure_file_logging()
    pr_state = get_post_restart_state()
    pr_state.post_init_event.set()
    pr_state.post_restart_wake_event.set()
    try:
        pending = peek_pending_restart(RESTART_NOTICE_TTL_SECONDS)
    except OSError:
        logger.exception("Failed checking pending_restart on post_init")
        return
    if not pending:
        return
    logger.info(
        "Detected pending_restart on post_init (action=%s pid=%s); scheduling report",
        pending.get("action"),
        pending.get("plugin_id") or "-",
    )
    schedule_post_restart_attempt(cardinal, POST_RESTART_INITIAL_DELAY_SECONDS, retry_index=0, expected=pending)
