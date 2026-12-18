"""Shared paths, typed runtime containers, and lifecycle helpers for AutoSMM."""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from dataclasses import dataclass, field, fields
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

NAME = "AutoSMM"
VERSION = "1.1.1"
DESCRIPTION = "AutoSMM v1.1.1: PerfectPanel/Peakerr/SocPanel/Vingboost API support, durable event inbox with dead-letter recovery, atomic FX quotes with Decimal profit math, SQLite backups, panel isolation, usernames support (@channel)."
CREDITS = "@w1bbex"
UUID = "a6ccb3f1-3e7b-4984-9e4c-01d3ea7e0ad8"
SETTINGS_PAGE = False

LOGGER_PREFIX = "[AUTO autosmm]"
logger = logging.getLogger("FPC.autosmm")


class _OrderLock:
    """Reentrant per-order synchronization primitive compatible with WeakValueDictionary."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> "_OrderLock":
        self._lock.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


def _default_panel_balance_cache() -> Dict[str, Any]:
    return {
        "timestamp": 0.0,
        "text": "недоступно",
        "services": {},
        "generation": 0,
        "inflight": {},
    }


@dataclass
class AutoSMMPaths:
    """Mutable container holding dynamically anchored AutoSMM storage and legacy paths."""

    plugin_file_path: Path
    plugin_dir: Path
    cardinal_root: Path
    base_storage_dir: Path
    autosmm_data_dir: str
    db_path: str
    config_path: str
    config_bak_path: str
    valid_links_path: str
    orders_path: str
    orders_data_path: str
    orders_runtime_path: str
    autosmm_state_path: str
    logs_dir: str
    backups_dir: str
    log_path: str
    legacy_cache_dir: Path
    legacy_logs_dir: Path
    legacy_config_path: str
    legacy_orders_path: str
    legacy_orders_data_path: str
    legacy_orders_runtime_path: str
    legacy_valid_links_path: str
    legacy_autosmm_state_path: str
    legacy_autosmm_backups_dir: str
    legacy_log_path: str


@dataclass
class OrderSeqState:
    """Monotonic in-process status sequence counter and backup-restore epoch."""

    lock: threading.RLock = field(default_factory=threading.RLock)
    counter: int = 0
    seeded_db: Optional[str] = None
    restore_epoch: int = 0


@dataclass
class AppState:
    """Mutable runtime lifecycle flags, Cardinal handles, config mirror, and buyer-flow state."""

    running: bool = False
    stop_event: threading.Event = field(default_factory=threading.Event)
    order_check_thread: Optional[threading.Thread] = None
    background_threads_lock: threading.Lock = field(default_factory=threading.Lock)
    background_threads: List[threading.Thread] = field(default_factory=list)
    order_locks_guard: threading.Lock = field(default_factory=threading.Lock)
    order_locks: "weakref.WeakValueDictionary[str, _OrderLock]" = field(
        default_factory=weakref.WeakValueDictionary
    )
    context_lock: threading.RLock = field(default_factory=threading.RLock)
    bot: Any = None
    cardinal_instance: Any = None
    config: Dict[str, Any] = field(default_factory=dict)
    lot_mapping: Dict[str, Any] = field(default_factory=dict)
    waiting_for_link: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    buyer_order_selection: Dict[str, str] = field(default_factory=dict)
    completion_notify_retries: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    welcome_prompt_retries: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    checked_non_autosmm_order_ids: Dict[str, float] = field(default_factory=dict)
    lot_mapping_generation: int = 0
    status_restore_epoch: int = 0
    order_seq: OrderSeqState = field(default_factory=OrderSeqState)
    sales_reconcile_cursor: Optional[str] = None


@dataclass
class UiCache:
    """Ephemeral Telegram UI contexts, screen revisions, callback tokens, and panel balance cache."""

    context_lock: threading.RLock = field(default_factory=threading.RLock)
    lot_page_context: Dict[int, int] = field(default_factory=dict)
    website_page_context: Dict[int, int] = field(default_factory=dict)
    api_menu_page_context: Dict[int, int] = field(default_factory=dict)
    lot_input_states: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    lot_card_context: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    ui_input_states: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    search_result_context: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    analytics_view_modes: Dict[Tuple[int, int], Any] = field(default_factory=dict)
    delete_confirm_grace_until: Dict[int, float] = field(default_factory=dict)
    callback_tokens: Dict[str, str] = field(default_factory=dict)
    panel_balance_cache_lock: threading.RLock = field(default_factory=threading.RLock)
    panel_balance_cache: Dict[str, Any] = field(default_factory=_default_panel_balance_cache)
    screen_revision_lock: threading.RLock = field(default_factory=threading.RLock)
    screen_revision: Dict[Tuple[int, int], int] = field(default_factory=dict)


@dataclass
class RuntimeContext:
    """Aggregate runtime dependency container bundling paths, app state, and UI caches."""

    paths: AutoSMMPaths
    state: AppState
    ui: UiCache


def _resolve_cardinal_root(entry: Path) -> Path:
    """Resolve the Cardinal root directory from top-level or plugins/w1bbex locations."""
    plugin_dir = entry.parent
    if plugin_dir.name.lower() == "plugins":
        return plugin_dir.parent
    lowered_parts = [part.lower() for part in entry.parts]
    for idx in range(len(lowered_parts) - 2):
        if lowered_parts[idx] == "plugins" and lowered_parts[idx + 1] == "w1bbex":
            return Path(*entry.parts[:idx])
    return Path.cwd()


def resolve_paths(
    anchor_file: Optional[str | Path] = None,
    cardinal_root: Optional[str | Path] = None,
) -> AutoSMMPaths:
    """Compute portable AutoSMM storage, log, backup, and legacy paths from plugin entry file."""
    entry = Path(anchor_file or __file__).resolve()
    plugin_dir = entry.parent
    root_path = Path(cardinal_root).resolve() if cardinal_root is not None else _resolve_cardinal_root(entry)
    base_storage_dir = root_path / "storage" / "w1bbex" / "AutoSMM"
    logs_dir = str(base_storage_dir / "logs")
    backups_dir = str(base_storage_dir / "backups")
    legacy_cache_dir = root_path / "storage" / "cache"
    legacy_logs_dir = root_path / "storage" / "logs"
    return AutoSMMPaths(
        plugin_file_path=entry,
        plugin_dir=plugin_dir,
        cardinal_root=root_path,
        base_storage_dir=base_storage_dir,
        autosmm_data_dir=str(base_storage_dir),
        db_path=str(base_storage_dir / "autosmm.db"),
        config_path=str(base_storage_dir / "auto_lots.json"),
        config_bak_path=str(base_storage_dir / "auto_lots.json.bak"),
        valid_links_path=str(base_storage_dir / "valid_link.json"),
        orders_path=str(base_storage_dir / "auto_smm_orders.json"),
        orders_data_path=str(base_storage_dir / "orders_data.json"),
        orders_runtime_path=str(base_storage_dir / "orders_runtime.json"),
        autosmm_state_path=str(base_storage_dir / "auto_smm_state.json"),
        logs_dir=logs_dir,
        backups_dir=backups_dir,
        log_path=str(Path(logs_dir) / "auto_smm.log"),
        legacy_cache_dir=legacy_cache_dir,
        legacy_logs_dir=legacy_logs_dir,
        legacy_config_path=str(legacy_cache_dir / "auto_lots.json"),
        legacy_orders_path=str(legacy_cache_dir / "auto_smm_orders.json"),
        legacy_orders_data_path=str(legacy_cache_dir / "orders_data.json"),
        legacy_orders_runtime_path=str(legacy_cache_dir / "orders_runtime.json"),
        legacy_valid_links_path=str(legacy_cache_dir / "valid_link.json"),
        legacy_autosmm_state_path=str(legacy_cache_dir / "auto_smm_state.json"),
        legacy_autosmm_backups_dir=str(legacy_cache_dir / "autosmm_backups"),
        legacy_log_path=str(legacy_logs_dir / "auto_smm.log"),
    )


PATHS = resolve_paths()
STATE = AppState()
UI = UiCache()
RUNTIME = RuntimeContext(paths=PATHS, state=STATE, ui=UI)


def configure_paths(
    anchor_file: Optional[str | Path] = None,
    cardinal_root: Optional[str | Path] = None,
    paths: Optional[AutoSMMPaths] = None,
) -> AutoSMMPaths:
    """Reconfigure target AutoSMMPaths (defaults to shared PATHS) in place."""
    target = paths if paths is not None else PATHS
    resolved = resolve_paths(anchor_file=anchor_file, cardinal_root=cardinal_root)
    for dc_field in fields(AutoSMMPaths):
        setattr(target, dc_field.name, getattr(resolved, dc_field.name))
    return target


def get_order_lock(order_id: Any, *, state: Optional[AppState] = None) -> _OrderLock:
    """Return a reentrant lock scoped to a single normalized FunPay order ID."""
    target = state if state is not None else STATE
    key = str(order_id or "").strip().lstrip("#").upper() or "__default__"
    with target.order_locks_guard:
        lock = target.order_locks.get(key)
        if lock is None:
            lock = _OrderLock()
            target.order_locks[key] = lock
        return lock


def register_background_thread(
    thread: Optional[threading.Thread],
    *,
    state: Optional[AppState] = None,
) -> None:
    """Track a daemon worker thread so stop_runtime() can join it before closing logs."""
    if thread is None:
        return
    target = state if state is not None else STATE
    with target.background_threads_lock:
        target.background_threads[:] = [t for t in target.background_threads if t.is_alive()]
        if thread not in target.background_threads:
            target.background_threads.append(thread)


def join_background_threads(
    timeout: float = 5.0,
    *,
    state: Optional[AppState] = None,
) -> None:
    """Wait up to `timeout` seconds total for registered background worker threads to finish."""
    target = state if state is not None else STATE
    deadline = time.monotonic() + max(0.0, float(timeout))
    with target.background_threads_lock:
        candidates = list(target.background_threads)
        target.background_threads.clear()
    current = threading.current_thread()
    for thread in candidates:
        is_alive_fn = getattr(thread, "is_alive", None)
        if thread is current or (callable(is_alive_fn) and not is_alive_fn()) or is_alive_fn is None:
            continue
        remaining = max(0.05, deadline - time.monotonic())
        if deadline - time.monotonic() <= 0:
            break
        join_fn = getattr(thread, "join", None)
        if callable(join_fn):
            join_fn(timeout=remaining)


def wait_with_stop(
    seconds: float,
    step: float = 0.25,
    *,
    state: Optional[AppState] = None,
) -> bool:
    """Sleep up to `seconds`, returning False immediately when shutdown is signaled."""
    target = state if state is not None else STATE
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if not target.running or target.stop_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return target.running and not target.stop_event.is_set()
        target.stop_event.wait(timeout=min(max(0.01, float(step)), remaining))


def ensure_storage_dirs(paths: Optional[AutoSMMPaths] = None) -> None:
    """Create plugin data, backup, and log directories if absent."""
    target = paths if paths is not None else PATHS
    for directory in (target.autosmm_data_dir, target.backups_dir, target.logs_dir):
        os.makedirs(directory, exist_ok=True)


def init_logging(paths: Optional[AutoSMMPaths] = None) -> None:
    """Attach a rotating file handler for target log_path when not already present."""
    target = paths if paths is not None else PATHS
    logger.setLevel(logging.DEBUG)
    target_log = os.path.abspath(target.log_path)
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler) and getattr(handler, "baseFilename", None) == target_log:
            handler.setLevel(logging.DEBUG)
            return

    try:
        os.makedirs(os.path.dirname(target.log_path), exist_ok=True)
        file_handler = RotatingFileHandler(
            target.log_path,
            maxBytes=15 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter("%(asctime)s - [%(levelname)s] - %(message)s"))
        logger.addHandler(file_handler)
    except (OSError, ValueError) as ex:
        logger.warning(f"Не удалось инициализировать RotatingFileHandler для {target.log_path}: {ex}")


def bump_screen_revision(
    chat_id: Optional[int],
    message_id: Optional[int],
    *,
    ui: Optional[UiCache] = None,
) -> int:
    """Increment and return the UI revision counter for a Telegram message."""
    if chat_id is None or message_id is None:
        return 0
    target_ui = ui if ui is not None else UI
    key = (int(chat_id), int(message_id))
    with target_ui.screen_revision_lock:
        rev = int(target_ui.screen_revision.get(key) or 0) + 1
        target_ui.screen_revision[key] = rev
        if len(target_ui.screen_revision) > 2000:
            for stale_key in list(target_ui.screen_revision.keys())[:-1000]:
                target_ui.screen_revision.pop(stale_key, None)
        return rev


def get_screen_revision(
    chat_id: Optional[int],
    message_id: Optional[int],
    *,
    ui: Optional[UiCache] = None,
) -> int:
    """Return the current UI revision counter for a Telegram message."""
    if chat_id is None or message_id is None:
        return 0
    target_ui = ui if ui is not None else UI
    key = (int(chat_id), int(message_id))
    with target_ui.screen_revision_lock:
        return int(target_ui.screen_revision.get(key) or 0)


def prune_stale_contexts(
    now_ts: Optional[float] = None,
    max_ui_age_seconds: int = 3600,
    *,
    state: Optional[AppState] = None,
    ui: Optional[UiCache] = None,
) -> int:
    """Evict expired ephemeral Telegram UI states and stale runtime buyer contexts from memory."""
    target_state = state if state is not None else STATE
    target_ui = ui if ui is not None else UI
    now_value = float(now_ts if now_ts is not None else time.time())
    cutoff = now_value - max(60, int(max_ui_age_seconds))
    buyer_cutoff = now_value - 7 * 86400
    removed = 0

    with target_ui.context_lock:
        mappings: Tuple[Dict[Any, Any], ...] = (
            target_ui.lot_input_states,
            target_ui.ui_input_states,
            target_ui.lot_card_context,
            target_ui.search_result_context,
            target_ui.analytics_view_modes,
        )
        for mapping in mappings:
            for key in list(mapping.keys()):
                ctx = mapping.get(key)
                if not isinstance(ctx, dict):
                    continue
                created_ts = ctx.get("created_ts")
                if created_ts is None:
                    continue
                try:
                    if float(created_ts) < cutoff:
                        mapping.pop(key, None)
                        removed += 1
                except (TypeError, ValueError):
                    mapping.pop(key, None)
                    removed += 1

        for key in list(target_ui.delete_confirm_grace_until.keys()):
            try:
                if float(target_ui.delete_confirm_grace_until.get(key) or 0.0) < now_value:
                    target_ui.delete_confirm_grace_until.pop(key, None)
                    removed += 1
            except (TypeError, ValueError):
                target_ui.delete_confirm_grace_until.pop(key, None)
                removed += 1

    with target_state.context_lock:
        for key in list(target_state.waiting_for_link.keys()):
            ctx = target_state.waiting_for_link.get(key)
            if not isinstance(ctx, dict):
                continue
            created_ts = ctx.get("created_ts") or ctx.get("updated_ts")
            if created_ts is None:
                continue
            try:
                if float(created_ts) < buyer_cutoff:
                    target_state.waiting_for_link.pop(key, None)
                    removed += 1
            except (TypeError, ValueError):
                target_state.waiting_for_link.pop(key, None)
                removed += 1

        while len(target_state.buyer_order_selection) > 5000:
            oldest_key = next(iter(target_state.buyer_order_selection))
            target_state.buyer_order_selection.pop(oldest_key, None)
            removed += 1

    return removed


def clear_memory_contexts(
    *,
    state: Optional[AppState] = None,
    ui: Optional[UiCache] = None,
) -> None:
    """Reset in-memory buyer and Telegram UI wizard states."""
    target_state = state if state is not None else STATE
    target_ui = ui if ui is not None else UI
    target_state.config.clear()
    target_state.lot_mapping.clear()
    with target_state.context_lock:
        target_state.waiting_for_link.clear()
        target_state.buyer_order_selection.clear()
        target_state.completion_notify_retries.clear()
        target_state.checked_non_autosmm_order_ids.clear()
        target_state.lot_mapping_generation += 1
        target_state.sales_reconcile_cursor = None
    with target_ui.context_lock:
        for container in (
            target_ui.lot_page_context,
            target_ui.website_page_context,
            target_ui.api_menu_page_context,
            target_ui.lot_input_states,
            target_ui.lot_card_context,
            target_ui.ui_input_states,
            target_ui.search_result_context,
            target_ui.analytics_view_modes,
            target_ui.delete_confirm_grace_until,
            target_ui.callback_tokens,
        ):
            container.clear()
    with target_ui.screen_revision_lock:
        target_ui.screen_revision.clear()


def invalidate_panel_balance_cache(*, ui: Optional[UiCache] = None) -> None:
    """Clear all cached panel balances and advance generation so stale async writes are discarded."""
    target_ui = ui if ui is not None else UI
    with target_ui.panel_balance_cache_lock:
        cache = target_ui.panel_balance_cache
        cache["generation"] = int(cache.get("generation") or 0) + 1
        cache["timestamp"] = 0.0
        inflight = cache.get("inflight")
        if isinstance(inflight, dict):
            inflight.clear()
        else:
            cache["inflight"] = {}
        services_map = cache.get("services")
        if isinstance(services_map, dict):
            services_map.clear()
        else:
            cache["services"] = {}
        cache["text"] = "недоступно"


def now_str() -> str:
    """Return local timestamp formatted consistently for order and log records."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
