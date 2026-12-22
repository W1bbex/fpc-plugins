"""AutoSMM configuration and shared atomic JSON file access."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from .. import runtime as rt
from ..models import PanelServiceConfig, safe_int
from .defaults import create_default_config, ensure_config_defaults

logger = logging.getLogger("FPC.autosmm")

CONFIG_LOCK = threading.RLock()

class _RefCountedPathLock:
    """Reference-counted per-path lock entry evicted once all waiters exit."""

    __slots__ = ("lock", "refcount")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.refcount = 0


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, _RefCountedPathLock] = {}


@contextmanager
def _acquire_path_lock(path: str) -> Iterator[threading.RLock]:
    """Acquire a per-file reentrant lock and evict it when no threads hold it."""
    key = os.path.normcase(os.path.abspath(path))
    with _PATH_LOCKS_GUARD:
        entry = _PATH_LOCKS.get(key)
        if entry is None:
            entry = _RefCountedPathLock()
            _PATH_LOCKS[key] = entry
        entry.refcount += 1
    try:
        with entry.lock:
            yield entry.lock
    finally:
        with _PATH_LOCKS_GUARD:
            entry.refcount -= 1
            if entry.refcount <= 0 and _PATH_LOCKS.get(key) is entry:
                _PATH_LOCKS.pop(key, None)


def _make_temp_path(path: str) -> str:
    """Build a collision-free temporary file path in the target directory."""
    return f"{path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"


def _replace_with_retry(temp_path: str, abs_path: str, attempts: int = 5) -> None:
    """Retry os.replace briefly on transient Windows sharing/permission locks."""
    for attempt in range(attempts):
        try:
            os.replace(temp_path, abs_path)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.01 * (attempt + 1))


def write_bytes_atomic(path: str, raw_bytes: bytes) -> None:
    """Atomically write raw bytes using a unique temp file, flush/fsync, and os.replace."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temp_path = _make_temp_path(abs_path)
    with _acquire_path_lock(abs_path):
        try:
            with open(temp_path, "wb") as fh:
                fh.write(raw_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            _replace_with_retry(temp_path, abs_path)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError as exc:
                    logger.debug(f"Failed to delete temporary file {temp_path}: {exc}")


def _write_json_atomic(path: str, data: Any) -> None:
    """Atomically persist JSON using UTF-8 serialization and atomic byte replacement."""
    encoded = json.dumps(data, indent=4, ensure_ascii=False).encode("utf-8")
    write_bytes_atomic(path, encoded)


def load_json_with_status(path: str, default: Any) -> tuple[Any, bool]:
    """Load JSON returning `(value, ok)` where `ok=False` marks a read or decode failure."""
    if not os.path.exists(path):
        return default, True
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), True
    except json.JSONDecodeError as exc:
        logger.error(f"Failed to read {os.path.basename(path)}: {exc}")
        backup_path = f"{path}.bak.{int(time.time())}"
        try:
            shutil.copy2(path, backup_path)
            logger.info(f"Created backup of corrupted file: {backup_path}")
        except OSError as bak_exc:
            logger.error(f"Failed to create backup of {os.path.basename(path)}: {bak_exc}")
        return default, False
    except OSError as exc:
        logger.error(f"Failed to read {os.path.basename(path)}: {exc}")
        return default, False


def safe_load_json(path: str, default: Any) -> Any:
    """Load JSON safely, archiving corrupt files instead of crashing."""
    value, _ok = load_json_with_status(path, default)
    return value


def safe_write_json(path: str, data: Any) -> bool:
    """Write JSON atomically and return explicit success status."""
    try:
        _write_json_atomic(path, data)
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.exception(f"Failed to save {os.path.basename(path)}: {exc}")
        return False


def _resolve_config_paths(
    config_path: str | None = None,
    config_bak_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[str, str]:
    target_paths = paths if paths is not None else rt.PATHS
    cfg_file = config_path if config_path is not None else target_paths.config_path
    if config_bak_path is not None:
        bak_file = config_bak_path
    elif config_path is not None:
        bak_file = f"{cfg_file}.bak"
    else:
        bak_file = target_paths.config_bak_path
    return cfg_file, bak_file


def generate_panel_uid() -> str:
    """Generate a unique immutable panel identifier independent of mutable panel numbers."""
    return f"pnl_{uuid.uuid4().hex[:12]}"


def ensure_service_panel_uids(cfg: Any) -> bool:
    """Assign unique stable panel_uid values to every panel dict missing one."""
    if not isinstance(cfg, dict):
        return False
    services = cfg.get("services")
    if not isinstance(services, dict):
        return False
    changed = False
    seen_uids: set[str] = set()
    for service_cfg in services.values():
        if not isinstance(service_cfg, dict):
            continue
        raw_uid = str(service_cfg.get("panel_uid") or "").strip()
        if not raw_uid or raw_uid in seen_uids:
            raw_uid = generate_panel_uid()
            while raw_uid in seen_uids:
                raw_uid = generate_panel_uid()
            service_cfg["panel_uid"] = raw_uid
            changed = True
        seen_uids.add(raw_uid)
    return changed


def get_service_panel_uid(cfg: Any, service_number: Any) -> str | None:
    """Return the configured panel_uid for a panel slot number if present."""
    if not isinstance(cfg, Mapping):
        return None
    services = cfg.get("services")
    if not isinstance(services, Mapping):
        return None
    service_raw = services.get(str(service_number))
    if isinstance(service_raw, Mapping):
        uid = str(service_raw.get("panel_uid") or "").strip()
        return uid or None
    if isinstance(service_raw, PanelServiceConfig):
        uid = str(service_raw.panel_uid or "").strip()
        return uid or None
    return None


def resolve_service_number_by_panel_uid(
    cfg: Any,
    panel_uid: str | None,
    fallback_service_number: Any = None,
) -> tuple[int, bool]:
    """Resolve the current panel slot number for a captured panel_uid.

    Returns `(service_number, exists)` where `exists` is `False` only when a non-empty
    `panel_uid` was supplied and no configured panel currently owns it.
    """
    parsed_fallback = safe_int(fallback_service_number)
    fallback_num = parsed_fallback if parsed_fallback is not None and parsed_fallback > 0 else 1
    target_uid = str(panel_uid or "").strip()
    if not target_uid:
        return fallback_num, True
    services = cfg.get("services") if isinstance(cfg, Mapping) else None
    if isinstance(services, Mapping):
        for raw_key, service_raw in services.items():
            if isinstance(service_raw, Mapping):
                candidate_uid = str(service_raw.get("panel_uid") or "").strip()
            elif isinstance(service_raw, PanelServiceConfig):
                candidate_uid = str(service_raw.panel_uid or "").strip()
            else:
                continue
            if candidate_uid == target_uid:
                resolved_num = safe_int(raw_key)
                if resolved_num is not None and resolved_num > 0:
                    return resolved_num, True
    return fallback_num, False


def sync_runtime_config_refs(cfg: Any, *, state: rt.AppState | None = None) -> None:
    if not isinstance(cfg, dict):
        return
    target_state = state if state is not None else rt.STATE
    with CONFIG_LOCK:
        target_state.config.clear()
        target_state.config.update(copy.deepcopy(cfg))
        lot_map = cfg.get("lot_mapping")
        lot_map = lot_map if isinstance(lot_map, dict) else {}
        with target_state.context_lock:
            if target_state.lot_mapping != lot_map:
                target_state.lot_mapping.clear()
                target_state.lot_mapping.update(copy.deepcopy(lot_map))
                target_state.checked_non_autosmm_order_ids.clear()
                target_state.lot_mapping_generation += 1
                target_state.sales_reconcile_cursor = None


def _read_config_file(cfg_file: str) -> tuple[Any, OSError | None]:
    if not os.path.exists(cfg_file):
        logger.debug(f"Config file {cfg_file} not found. Checking backup copy.")
        return None, None
    try:
        with open(cfg_file, encoding="utf-8") as fh:
            file_content = fh.read()
        if not file_content.strip():
            logger.error(f"Config file {cfg_file} is empty.")
            return None, None
        return json.loads(file_content), None
    except json.JSONDecodeError as exc:
        logger.error(f"Error reading JSON {cfg_file}: {exc}")
        return None, None
    except OSError as exc:
        logger.error(f"Error opening {cfg_file}: {exc}")
        return None, exc


def _try_restore_from_backup(
    cfg_file: str,
    bak_file: str,
    *,
    can_write: bool,
    state: rt.AppState | None,
) -> Any:
    if not os.path.exists(bak_file):
        return None
    try:
        if os.path.getsize(bak_file) <= 0:
            return None
        logger.warning(f"Attempting to restore config from backup {bak_file}...")
        with open(bak_file, encoding="utf-8") as fh:
            bak_content = fh.read().strip()
        if not bak_content:
            return None
        bak_data = json.loads(bak_content)
        if not isinstance(bak_data, dict) or not bak_data:
            return None
        logger.info(f"Config successfully restored from {bak_file}.")
        if can_write:
            save_config(bak_data, config_path=cfg_file, config_bak_path=bak_file, state=state)
        return bak_data
    except (OSError, ValueError) as bak_exc:
        logger.error(f"Failed to restore from {bak_file}: {bak_exc}")
        return None


def _handle_unreadable_config(
    cfg_file: str,
    bak_file: str,
    read_os_error: OSError | None,
    state: rt.AppState | None,
) -> dict[str, Any]:
    if read_os_error is not None:
        logger.warning(
            "Config %s is temporarily unavailable (%s); not marking as corrupted or overwriting.",
            cfg_file,
            read_os_error,
        )
        fallback_state = state if state is not None else rt.STATE
        if isinstance(fallback_state.config, dict) and fallback_state.config:
            return copy.deepcopy(fallback_state.config)
        return create_default_config()

    corrupt_path = f"{cfg_file}.corrupt_{int(time.time())}"
    if os.path.exists(cfg_file):
        try:
            shutil.copy2(cfg_file, corrupt_path)
            logger.warning(f"Corrupted config copied to {corrupt_path}")
        except OSError as copy_exc:
            logger.warning(f"Failed to copy corrupted config to {corrupt_path}: {copy_exc}")
    logger.error("Failed to read config. Creating default configuration.")
    cfg = create_default_config()
    save_config(cfg, config_path=cfg_file, config_bak_path=bak_file, state=state)
    return cfg


def _load_config_locked(
    cfg_file: str,
    bak_file: str,
    *,
    state: rt.AppState | None,
) -> tuple[dict[str, Any], OSError | None]:
    raw_data, read_os_error = _read_config_file(cfg_file)
    if not isinstance(raw_data, dict) or not raw_data:
        raw_data = _try_restore_from_backup(
            cfg_file,
            bak_file,
            can_write=read_os_error is None,
            state=state,
        )
    if not isinstance(raw_data, dict) or not raw_data:
        return _handle_unreadable_config(cfg_file, bak_file, read_os_error, state), read_os_error

    defaults_changed = ensure_config_defaults(raw_data)
    uids_changed = ensure_service_panel_uids(raw_data)
    if (defaults_changed or uids_changed) and read_os_error is None:
        save_config(raw_data, config_path=cfg_file, config_bak_path=bak_file, state=state)
    elif state is not None:
        sync_runtime_config_refs(raw_data, state=state)
    return raw_data, read_os_error


def load_config(
    config_path: str | None = None,
    *,
    config_bak_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> dict[str, Any]:
    """Load auto_lots.json with automatic .bak recovery and default creation."""
    logger.debug("Loading configuration file...")
    cfg_file, bak_file = _resolve_config_paths(config_path, config_bak_path, paths)
    with CONFIG_LOCK:
        cfg, _read_os_error = _load_config_locked(cfg_file, bak_file, state=state)
        return cfg


def save_config(
    cfg: dict[str, Any],
    *,
    config_path: str | None = None,
    config_bak_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> None:
    """Persist auto_lots.json atomically and sync auto_lots.json.bak."""
    logger.debug("Saving configuration file...")
    cfg_file, bak_file = _resolve_config_paths(config_path, config_bak_path, paths)
    with CONFIG_LOCK:
        ensure_service_panel_uids(cfg)
        try:
            _write_json_atomic(cfg_file, cfg)
            if state is not None:
                sync_runtime_config_refs(cfg, state=state)
            logger.debug("Configuration saved atomically.")
        except Exception as exc:
            logger.exception(f"Error during atomic config save: {exc}")
            raise
        try:
            _write_json_atomic(bak_file, cfg)
        except (OSError, ValueError, TypeError) as bak_err:
            logger.warning(f"Failed to create config backup: {bak_err}")


def update_config(
    mutator: Callable[[dict[str, Any]], Any],
    *,
    config_path: str | None = None,
    config_bak_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> dict[str, Any]:
    """Read-modify-write auto_lots.json atomically under CONFIG_LOCK."""
    cfg_file, bak_file = _resolve_config_paths(config_path, config_bak_path, paths)
    with CONFIG_LOCK:
        cfg, read_os_error = _load_config_locked(cfg_file, bak_file, state=state)
        if read_os_error is not None:
            raise read_os_error
        mutator(cfg)
        save_config(
            cfg,
            config_path=cfg_file,
            config_bak_path=bak_file,
            paths=paths,
            state=state,
        )
        return cfg


def reindex_lots(
    cfg: dict[str, Any],
    *,
    config_path: str | None = None,
    config_bak_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> None:
    """Renumber lot keys sequentially as lot_1..lot_N and save configuration."""
    with CONFIG_LOCK:
        raw_lot_map = cfg.get("lot_mapping")
        lot_map = raw_lot_map if isinstance(raw_lot_map, dict) else {}

        def _lot_key_sort(item: Any) -> Any:
            key = str(item[0])
            match = re.match(r"^lot_(\d+)$", key)
            return (0, int(match.group(1))) if match else (1, key)

        sorted_lots = sorted(lot_map.items(), key=_lot_key_sort)
        cfg["lot_mapping"] = {
            f"lot_{idx}": lot_data
            for idx, (_lot_key, lot_data) in enumerate(sorted_lots, start=1)
        }
        save_config(
            cfg,
            config_path=config_path,
            config_bak_path=config_bak_path,
            paths=paths,
            state=state,
        )
        logger.info("Lots were reindexed.")
