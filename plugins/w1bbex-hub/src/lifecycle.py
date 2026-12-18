"""Background update scheduler, post-restart reporter, and Hub lifecycle hooks."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from . import hub_api
from .catalog import catalog_status
from .core import get_disk_hub_pending_version, inspect_plugin_state, is_newer_version
from .hub_updates import notify_hub_update
from .manual_updates import include_manual_installs, notification_chat
from .runtime import (
    RESTART_NOTICE_TTL_SECONDS,
    STOP_EVENT,
    UPDATE_CHECK_INITIAL_DELAY_SECONDS,
    UPDATE_WAKE_EVENT,
    VERSION,
    close_file_logging,
    configure_file_logging,
    logger,
)
from .storage import (
    clear_pending_restart,
    load_data,
    peek_pending_restart,
    process_pending_deletions,
    restart_marker_identity,
    save_pending_restart,
    update_data,
)
from .transport import _call_tg_html
from .ui import esc, render_main_menu, render_post_restart_report, render_update_notification

POST_RESTART_FALLBACK_DELAY_SECONDS = 8.0
POST_RESTART_INITIAL_DELAY_SECONDS = 1.0
POST_RESTART_INTERNAL_RETRY_DELAY_SECONDS = 2.0
POST_RESTART_RETRY_DELAYS_SECONDS: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)


@dataclass
class _LifecycleState:
    """Thread-safe holder replacing module-level globals for Hub background workers."""

    update_thread_lock: threading.Lock = field(default_factory=threading.Lock)
    update_thread: Optional[threading.Thread] = None
    update_stop_event: Optional[threading.Event] = None
    update_wake_event: Optional[threading.Event] = None
    post_restart_lock: threading.Lock = field(default_factory=threading.Lock)
    post_restart_active: bool = False
    post_restart_timer: Optional[threading.Timer] = None
    post_init_event: threading.Event = field(default_factory=threading.Event)
    post_restart_wake_event: threading.Event = field(default_factory=threading.Event)
    fallback_thread_lock: threading.Lock = field(default_factory=threading.Lock)
    fallback_thread: Optional[threading.Thread] = None
    fallback_stop_event: Optional[threading.Event] = None


_STATE = _LifecycleState()

_COMPAT_STATE_ATTRS = {
    "_UPDATE_THREAD": "update_thread",
    "_POST_RESTART_TIMER": "post_restart_timer",
    "_POST_RESTART_ACTIVE": "post_restart_active",
    "_POST_INIT_EVENT": "post_init_event",
    "_POST_RESTART_WAKE_EVENT": "post_restart_wake_event",
    "_FALLBACK_THREAD": "fallback_thread",
}


def __getattr__(name: str) -> Any:
    attr_name = _COMPAT_STATE_ATTRS.get(name)
    if attr_name is not None:
        return getattr(_STATE, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def wake_update_checker() -> None:
    """Wake both legacy global wake event and the active reloadable update loop."""
    UPDATE_WAKE_EVENT.set()
    with _STATE.update_thread_lock:
        if _STATE.update_wake_event is not None:
            _STATE.update_wake_event.set()


def _save_restart_marker(
    action: str,
    chat_id: Any,
    plugin_id: str = "",
    plugin_name: str = "",
    target_version: str = "",
    expected_uuid: str = "",
    stub_path: str = "",
    bin_dir: str = "",
    message_id: Any = None,
) -> None:
    if not chat_id:
        return
    try:
        save_pending_restart(
            {
                "action": action,
                "chat_id": chat_id,
                "message_id": message_id,
                "plugin_id": plugin_id,
                "plugin_name": plugin_name,
                "target_version": target_version,
                "expected_uuid": expected_uuid,
                "stub_path": stub_path,
                "bin_dir": bin_dir,
            }
        )
    except OSError:
        logger.exception("Failed persisting pending_restart state")


def run_update_check_cycle(cardinal: Any) -> int:
    """Check Hub and installed plugins without requiring the owner to open /hub."""
    from .core import collect_pending_updates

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

    pending = collect_pending_updates(include_manual_installs(cardinal, plugins, notification_data), plugins, time.time())
    if not pending:
        return sent_count
    notify_enabled = bool(data.get("notify_updates", True))
    for update in pending:
        text, kb = render_update_notification(update, notify_enabled=notify_enabled)
        try:
            _call_tg_html(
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
                cur.setdefault("notified_updates", {})[key] = -1

            update_data(_mark_notified)
            sent_count += 1
        except OSError:
            logger.exception("Failed recording notified update state for %s", update_key)
    return sent_count


def _update_checker_loop(
    cardinal: Any,
    stop_event: threading.Event,
    wake_event: Optional[threading.Event] = None,
) -> None:
    """Daemon loop that sleeps cleanly even when no plugins are installed."""
    wake = wake_event or UPDATE_WAKE_EVENT
    if stop_event.wait(UPDATE_CHECK_INITIAL_DELAY_SECONDS):
        return
    while not stop_event.is_set():
        try:
            run_update_check_cycle(cardinal)
        except Exception:
            logger.exception("Update checker error")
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
        wake.wait(interval * 60)
        wake.clear()
        if stop_event.is_set():
            break


def _claim_post_restart_notice(expected: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    with _STATE.post_restart_lock:
        if _STATE.post_restart_active:
            return None
        try:
            pending = peek_pending_restart(RESTART_NOTICE_TTL_SECONDS)
        except OSError:
            logger.exception("Failed reading pending_restart during post_init")
            return None
        if not pending or (
            expected is not None and restart_marker_identity(pending) != restart_marker_identity(expected)
        ):
            return None
        _STATE.post_restart_active = True
        return pending


def _build_post_restart_message(
    cardinal: Any,
    pending: dict[str, Any],
    data: dict[str, Any],
) -> tuple[str, Any]:
    action = str(pending.get("action") or "general")
    pid = str(pending.get("plugin_id") or "")
    installed = data.get("installed") if isinstance(data.get("installed"), dict) else {}
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}

    state: Optional[dict[str, Any]] = None
    disk_still_exists = False

    if action == "hub":
        target_ver = str(pending.get("target_version") or "")
        pending["hub_mismatch"] = bool(target_ver and is_newer_version(target_ver, VERSION))
    elif pid:
        catalog = hub_api.get_plugins()
        p_info = next((x for x in catalog if x.get("id") == pid), None) or {
            "id": pid,
            "name": pending.get("plugin_name") or pid,
            "uuid": pending.get("expected_uuid") or "",
            "latest_version": pending.get("target_version") or "",
        }
        state = inspect_plugin_state(cardinal, p_info, installed, keys)
        if action == "delete":
            disk_still_exists = any(
                bool(path and os.path.exists(str(path)))
                for path in (pending.get("stub_path"), pending.get("bin_dir"))
            )

    if (action == "hub" and not pending.get("hub_mismatch")) or (action == "general" and not pid):
        banner = (
            f"<b>W1bbex Hub обновлён до v{esc(VERSION)}</b>"
            if action == "hub"
            else "<b>FunPay Cardinal перезапущен</b>"
        )
        plugin_states, cur_data = hub_api._build_plugin_states(cardinal)
        raw_keys = cur_data.get("keys")
        cur_keys: dict[str, Any] = raw_keys if isinstance(raw_keys, dict) else {}
        return render_main_menu(
            plugin_states=plugin_states,
            sys_info=hub_api.get_sys_info(),
            notify_updates=bool(cur_data.get("notify_updates", True)),
            hub_latest_version=VERSION,
            has_hub_update=False,
            hub_pending_version=get_disk_hub_pending_version(),
            keys_count=len(cur_keys),
            notice_banner=banner,
            catalog_status=catalog_status(),
        )
    return render_post_restart_report(
        pending=pending,
        state=state,
        running_hub_version=VERSION,
        disk_still_exists=disk_still_exists,
    )


def _deliver_post_restart_message(
    bot: Any,
    chat_id: Any,
    pending: dict[str, Any],
    text: str,
    kb: Any,
    retry_delay: float,
) -> bool:
    old_msg_id = pending.get("message_id")
    if old_msg_id:
        try:
            bot.delete_message(chat_id, old_msg_id)
        except Exception:
            logger.debug("Could not delete transient restart message %s", old_msg_id, exc_info=True)

    action = str(pending.get("action") or "general")
    pid = str(pending.get("plugin_id") or "")
    for attempt in range(2):
        try:
            _call_tg_html(
                lambda t, rm: bot.send_message(
                    chat_id,
                    t,
                    parse_mode="HTML",
                    reply_markup=rm,
                    disable_web_page_preview=True,
                ),
                text,
                reply_markup=kb,
            )
            try:
                clear_pending_restart(pending)
            except OSError:
                logger.exception("Failed clearing pending_restart after successful delivery")
            logger.info("Sent post-restart Hub notice action=%s pid=%s chat_id=%s", action, pid or "-", chat_id)
            return True
        except Exception:
            if attempt == 0 and retry_delay > 0:
                logger.warning("Retrying post-restart Hub notice delivery to chat %s", chat_id, exc_info=True)
                time.sleep(retry_delay)
            else:
                logger.exception("Failed sending post-restart Hub report to chat %s", chat_id)
    return False


def process_post_restart_notice(
    cardinal: Any,
    retry_delay: Optional[float] = None,
    *,
    expected: Optional[dict[str, Any]] = None,
) -> bool:
    """Inspect pending_restart, verify Cardinal/disk state, notify the owner, then clear marker."""
    effective_retry_delay = (
        POST_RESTART_INTERNAL_RETRY_DELAY_SECONDS if retry_delay is None else float(retry_delay)
    )
    configure_file_logging()

    pending = _claim_post_restart_notice(expected)
    if pending is None:
        return False

    try:
        try:
            data = load_data()
            chat_id = pending.get("chat_id") or data.get("owner_tg_id")
            if not chat_id:
                clear_pending_restart(pending)
                return False

            bot = getattr(getattr(cardinal, "telegram", None), "bot", None)
            if bot is None:
                logger.warning("Post-restart Hub report deferred: Telegram bot unavailable")
                return False

            text, kb = _build_post_restart_message(cardinal, pending, data)
        except Exception:
            logger.exception("Failed preparing post-restart Hub report")
            return False

        return _deliver_post_restart_message(bot, chat_id, pending, text, kb, effective_retry_delay)
    finally:
        with _STATE.post_restart_lock:
            _STATE.post_restart_active = False


def _post_restart_fallback_watcher(
    cardinal: Any,
    delay_seconds: float = POST_RESTART_FALLBACK_DELAY_SECONDS,
    post_init_event: Optional[threading.Event] = None,
    wake_event: Optional[threading.Event] = None,
    stop_event: Optional[threading.Event] = None,
    *,
    expected: Optional[dict[str, Any]] = None,
) -> bool:
    """Wait briefly for Cardinal BIND_TO_POST_INIT; send notice early if another plugin stalls startup."""
    post_ev = post_init_event or _STATE.post_init_event
    wake_ev = wake_event or _STATE.post_restart_wake_event
    stop_ev = stop_event or STOP_EVENT

    try:
        pending = expected if expected is not None else peek_pending_restart(RESTART_NOTICE_TTL_SECONDS)
    except OSError:
        logger.exception("Failed checking pending_restart in fallback watcher")
        return False
    if not pending:
        return False
    if delay_seconds > 0 and not post_ev.is_set() and not stop_ev.is_set():
        wake_ev.wait(timeout=delay_seconds)
    if stop_ev.is_set() or post_ev.is_set():
        return False

    logger.info(
        "BIND_TO_POST_INIT did not reach W1bbex Hub within %.1fs; dispatching post-restart notice from pre_init fallback",
        delay_seconds,
    )
    delivered = process_post_restart_notice(cardinal, expected=pending)
    if not delivered and not stop_ev.is_set() and not post_ev.is_set() and POST_RESTART_RETRY_DELAYS_SECONDS:
        _schedule_post_restart_attempt(cardinal, POST_RESTART_RETRY_DELAYS_SECONDS[0], retry_index=1, expected=pending)
    return delivered


def _arm_post_restart_fallback(cardinal: Any, stop_event: Optional[threading.Event] = None) -> bool:
    """Spawn a daemon fallback watcher when pending_restart exists at pre_init."""
    try:
        pending = peek_pending_restart(RESTART_NOTICE_TTL_SECONDS)
    except OSError:
        logger.exception("Failed checking pending_restart on pre_init")
        return False
    if not pending:
        return False

    run_stop = stop_event or threading.Event()
    with _STATE.fallback_thread_lock:
        if _STATE.fallback_stop_event is not None:
            _STATE.fallback_stop_event.set()
            _STATE.post_restart_wake_event.set()
        _STATE.fallback_stop_event = run_stop
        if _STATE.fallback_thread is not None and _STATE.fallback_thread.is_alive() and not stop_event:
            return False
        thread = threading.Thread(
            target=_post_restart_fallback_watcher,
            args=(
                cardinal,
                POST_RESTART_FALLBACK_DELAY_SECONDS,
                _STATE.post_init_event,
                _STATE.post_restart_wake_event,
                run_stop,
            ),
            kwargs={"expected": pending},
            name="W1bbexHubPostRestartFallback",
            daemon=True,
        )
        _STATE.fallback_thread = thread
        thread.start()
        logger.info(
            "Armed pre_init post-restart fallback watcher (action=%s pid=%s delay=%.1fs)",
            pending.get("action"),
            pending.get("plugin_id") or "-",
            POST_RESTART_FALLBACK_DELAY_SECONDS,
        )
        return True


def prepare_lifecycle_for_init() -> None:
    """Reset runtime stop/wake flags and clean deferred plugin deletions at pre_init."""
    configure_file_logging()
    process_pending_deletions()
    with _STATE.post_restart_lock:
        if _STATE.post_restart_timer is not None:
            _STATE.post_restart_timer.cancel()
            _STATE.post_restart_timer = None
    _STATE.post_init_event.clear()
    _STATE.post_restart_wake_event.clear()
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
        can_reuse = (
            _STATE.update_thread is not None
            and _STATE.update_thread.is_alive()
            and _STATE.update_stop_event is None
        )
        if not can_reuse:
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
        _arm_post_restart_fallback(cardinal, stop_event=run_stop)


def stop_hub(*_args: Any, **_kwargs: Any) -> None:
    """Cardinal BIND_TO_DELETE entry point signaling background loops to stop."""
    STOP_EVENT.set()
    with _STATE.update_thread_lock:
        if _STATE.update_stop_event is not None:
            _STATE.update_stop_event.set()
        if _STATE.update_wake_event is not None:
            _STATE.update_wake_event.set()
    with _STATE.fallback_thread_lock:
        if _STATE.fallback_stop_event is not None:
            _STATE.fallback_stop_event.set()
    with _STATE.post_restart_lock:
        if _STATE.post_restart_timer is not None:
            _STATE.post_restart_timer.cancel()
            _STATE.post_restart_timer = None
    UPDATE_WAKE_EVENT.set()
    _STATE.post_restart_wake_event.set()
    close_file_logging()


def _schedule_post_restart_attempt(
    cardinal: Any, delay_seconds: float, retry_index: int = 0, *, expected: Optional[dict[str, Any]] = None
) -> bool:
    """Schedule one bounded post-restart delivery attempt and chain retries on transient failure."""
    try:
        marker = expected if expected is not None else peek_pending_restart(RESTART_NOTICE_TTL_SECONDS)
    except OSError:
        logger.exception("Failed checking pending_restart before scheduling")
        return False
    if marker is None:
        return False

    def _run_notice() -> None:
        delivered = False
        try:
            if STOP_EVENT.is_set():
                return
            delivered = process_post_restart_notice(cardinal, expected=marker)
        finally:
            with _STATE.post_restart_lock:
                if _STATE.post_restart_timer is timer:
                    _STATE.post_restart_timer = None

        if delivered or STOP_EVENT.is_set():
            return
        if retry_index >= len(POST_RESTART_RETRY_DELAYS_SECONDS):
            logger.warning("Exhausted scheduled retries for post-restart Hub report")
            return
        try:
            pending = peek_pending_restart(RESTART_NOTICE_TTL_SECONDS)
        except OSError:
            logger.exception("Failed checking pending_restart before retry")
            pending = marker
        if not pending or restart_marker_identity(pending) != restart_marker_identity(marker):
            return
        next_delay = POST_RESTART_RETRY_DELAYS_SECONDS[retry_index]
        logger.info("Scheduling post-restart Hub report retry #%s in %.1fs", retry_index + 1, next_delay)
        _schedule_post_restart_attempt(cardinal, next_delay, retry_index=retry_index + 1, expected=marker)

    with _STATE.post_restart_lock:
        if STOP_EVENT.is_set():
            return False
        if _STATE.post_restart_timer is not None:
            _STATE.post_restart_timer.cancel()
        timer = threading.Timer(max(0.0, float(delay_seconds)), _run_notice)
        timer.daemon = True
        _STATE.post_restart_timer = timer
        timer.start()
        return True


def post_init_cardinal(cardinal: Any) -> None:
    """Cardinal BIND_TO_POST_INIT entry point sending verified post-restart UI report."""
    configure_file_logging()
    _STATE.post_init_event.set()
    _STATE.post_restart_wake_event.set()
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
    _schedule_post_restart_attempt(cardinal, POST_RESTART_INITIAL_DELAY_SECONDS, retry_index=0, expected=pending)
