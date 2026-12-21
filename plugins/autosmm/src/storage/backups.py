"""Full backup creation, validation, and atomic restoration helpers for AutoSMM."""

from __future__ import annotations

import base64
import copy
import json
import logging
import os
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .. import runtime as rt
from ..models import normalize_api_url
from . import db_state, migrations
from .backup_validation import (
    AUTOSMM_BACKUP_DEFAULTS,
    BACKUP_FILE_EXPECTED_TYPES,
    REQUIRED_V1_FILES,
    REQUIRED_V2_FILES,
    validate_backup_wrapper,
)
from .config_storage import safe_write_json, write_bytes_atomic
from .storage import (
    CONFIG_LOCK,
    ORDERS_LOCK,
    STATE_LOCK,
    load_config,
)

logger = logging.getLogger("FPC.autosmm")

AUTOSMM_BACKUP_VERSION = 2
LOCAL_ONLY_STATE_PREFIXES: tuple[str, ...] = ("telemetry_",)
MAX_BACKUP_FILES_TO_KEEP = 20

_REQUIRED_V2_FILES = REQUIRED_V2_FILES
_REQUIRED_V1_FILES = REQUIRED_V1_FILES
_BACKUP_FILE_EXPECTED_TYPES = BACKUP_FILE_EXPECTED_TYPES


def _strip_local_only_state(state_map: Mapping[str, Any]) -> dict[str, Any]:
    """Exclude installation-local keys (such as telemetry consent/ID) from portable backup state."""
    return {
        str(key): value
        for key, value in state_map.items()
        if not str(key).startswith(LOCAL_ONLY_STATE_PREFIXES)
    }


def get_backup_file_map(*, paths: rt.AutoSMMPaths | None = None) -> dict[str, str]:
    """Return mapping of JSON config backup filenames to active storage paths."""
    target_paths = paths if paths is not None else rt.PATHS
    return {
        "auto_lots.json": target_paths.config_path,
        "valid_link.json": target_paths.valid_links_path,
    }


def _backup_default_for_file(file_name: str) -> Any:
    default_value = AUTOSMM_BACKUP_DEFAULTS.get(file_name, {})
    if isinstance(default_value, (dict, list)):
        return json.loads(json.dumps(default_value, ensure_ascii=False))
    return default_value


def _strict_load_json_file(file_path: str, expected_type: type) -> Any:
    with open(file_path, encoding="utf-8") as fh:
        raw_text = fh.read()
    if not raw_text.strip():
        raise ValueError(f"Файл {os.path.basename(file_path)} пуст.")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, expected_type):
        raise ValueError(f"Файл {os.path.basename(file_path)} имеет неверный тип ({type(parsed).__name__}).")
    return parsed


def _read_auto_lots_payload(path: str, bak_path: str) -> Any:
    has_bak = bool(bak_path and os.path.exists(bak_path))
    if os.path.exists(path):
        try:
            primary = _strict_load_json_file(path, dict)
        except (OSError, ValueError) as primary_exc:
            if has_bak:
                bak_payload = _strict_load_json_file(bak_path, dict)
                logger.warning(
                    f"Primary {os.path.basename(path)} is unavailable/corrupted ({primary_exc}); "
                    f"using backup copy {os.path.basename(bak_path)}."
                )
                return bak_payload
            raise
        if primary or not has_bak:
            return primary
        try:
            return _strict_load_json_file(bak_path, dict)
        except ValueError as exc:
            logger.warning("Empty primary config and corrupted backup copy: %s", exc)
            return primary
    if has_bak:
        bak_payload = _strict_load_json_file(bak_path, dict)
        logger.warning(
            f"Primary {os.path.basename(path)} is missing; "
            f"using backup copy {os.path.basename(bak_path)}."
        )
        return bak_payload
    return _backup_default_for_file("auto_lots.json")


def _read_backup_file_payload(
    file_name: str,
    path: str,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> Any:
    target_paths = paths if paths is not None else rt.PATHS
    if file_name == "auto_lots.json":
        return _read_auto_lots_payload(path, target_paths.config_bak_path)
    if not os.path.exists(path):
        return _backup_default_for_file(file_name)
    expected_type = _BACKUP_FILE_EXPECTED_TYPES.get(file_name, dict)
    return _strict_load_json_file(path, expected_type)


def _preserve_invalid_file_bytes(
    file_name: str,
    file_path: str,
    target_paths: rt.AutoSMMPaths,
    invalid_files: dict[str, str],
) -> None:
    paths_to_preserve = {file_name: file_path}
    if file_name == "auto_lots.json" and target_paths.config_bak_path:
        paths_to_preserve["auto_lots.json.bak"] = target_paths.config_bak_path
    for name, path in paths_to_preserve.items():
        try:
            with open(path, "rb") as fh:
                invalid_files[name] = base64.b64encode(fh.read()).decode("ascii")
        except FileNotFoundError:
            continue
    logger.warning("Original bytes of %s saved to emergency backup before restore", file_name)


def _build_full_backup_payload(
    reason: str = "manual_export",
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, Any]:
    target_paths = paths if paths is not None else rt.PATHS
    with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
        snapshot = db_state.export_snapshot(paths=target_paths, strict=(reason != "before_restore"))
        files: dict[str, Any] = {}
        invalid_files: dict[str, str] = {}
        for file_name, file_path in get_backup_file_map(paths=target_paths).items():
            try:
                files[file_name] = _read_backup_file_payload(file_name, file_path, paths=target_paths)
            except ValueError:
                if reason != "before_restore":
                    raise
                _preserve_invalid_file_bytes(file_name, file_path, target_paths, invalid_files)
                files[file_name] = _backup_default_for_file(file_name)
        return {
            "autosmm_backup_version": AUTOSMM_BACKUP_VERSION,
            "plugin": {
                "name": rt.NAME,
                "version": rt.VERSION,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "reason": reason,
            },
            "files": files,
            **({"invalid_files_base64": invalid_files} if invalid_files else {}),
            "orders": snapshot["orders"],
            "state": _strip_local_only_state(snapshot["state"]),
            "event_inbox": snapshot["event_inbox"],
        }


def _backup_filename(prefix: str = "autosmm_backup") -> str:
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    return f"{prefix}_{rt.VERSION}_{stamp}_{uuid.uuid4().hex[:6]}.json"


def _prune_old_backups(backups_dir: str, max_keep: int = MAX_BACKUP_FILES_TO_KEEP) -> None:
    if max_keep < 1 or not os.path.isdir(backups_dir):
        return
    try:
        entries = [
            os.path.join(backups_dir, name)
            for name in os.listdir(backups_dir)
            if name.startswith(("autosmm_backup_", "autosmm_emergency_backup_")) and name.endswith(".json")
        ]
        entries = [path for path in entries if os.path.isfile(path)]
        entries.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for stale_path in entries[max_keep:]:
            try:
                os.remove(stale_path)
            except OSError:
                logger.warning("Failed removing stale backup %s", stale_path, exc_info=True)
    except OSError:
        logger.warning("Failed scanning backups directory %s for pruning", backups_dir, exc_info=True)


def create_full_backup(
    reason: str = "manual_export",
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> str | None:
    target_paths = paths if paths is not None else rt.PATHS
    try:
        os.makedirs(target_paths.backups_dir, exist_ok=True)
        prefix = "autosmm_emergency_backup" if str(reason or "").startswith("before_") else "autosmm_backup"
        backup_path = os.path.join(target_paths.backups_dir, _backup_filename(prefix))
        payload = _build_full_backup_payload(reason=reason, paths=target_paths)
        if not safe_write_json(backup_path, payload):
            return None
        _prune_old_backups(target_paths.backups_dir)
        return backup_path
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        logger.error(f"Failed to create full AutoSMM backup: {exc}")
        return None


def _snapshot_files(paths: Any) -> dict[str, bytes | None]:
    snapshots: dict[str, bytes | None] = {}
    for file_path in paths:
        if os.path.exists(file_path):
            with open(file_path, "rb") as fh:
                snapshots[file_path] = fh.read()
        else:
            snapshots[file_path] = None
    return snapshots


def _rollback_files(snapshots: dict[str, bytes | None]) -> None:
    for file_path, raw_bytes in snapshots.items():
        try:
            if raw_bytes is None:
                if os.path.exists(file_path):
                    os.remove(file_path)
            else:
                write_bytes_atomic(file_path, raw_bytes)
        except OSError as exc:
            logger.error(f"Failed to roll back file {file_path} after restore failure: {exc}")


def _extract_restore_snapshots(
    payload: Mapping[str, Any],
    version: Any,
    files: Mapping[str, Any],
) -> tuple[bool, str, list[Any], dict[str, Any]]:
    if version != 1:
        orders_snapshot = list(payload.get("orders") or [])
        state_val = payload.get("state")
        return True, "", orders_snapshot, (dict(state_val) if isinstance(state_val, dict) else {})

    raw_orders = files.get("orders_data.json", [])
    runtime_map = files.get("orders_runtime.json", {})
    orders_log = files.get("auto_smm_orders.json", [])
    state_val = files.get("auto_smm_state.json", {})
    orders_snapshot = migrations.merge_legacy_sources(
        raw_orders=raw_orders if isinstance(raw_orders, list) else [],
        runtime_map=runtime_map if isinstance(runtime_map, dict) else {},
        log_entries=orders_log if isinstance(orders_log, list) else [],
    )
    expected_v1_ids = {
        str(entry.get("order_id") or entry.get("order_id_funpay") or "").strip()
        for entry in (raw_orders if isinstance(raw_orders, list) else [])
        if isinstance(entry, Mapping)
    } - {""}
    actual_v1_ids = {
        str(entry.get("order_id") or "").strip()
        for entry in orders_snapshot
        if isinstance(entry, Mapping)
    } - {""}
    missing_v1_ids = expected_v1_ids - actual_v1_ids
    if missing_v1_ids:
        return (
            False,
            f"❌ Восстановление отменено: при нормализации бэкапа потеряны заказы ({len(missing_v1_ids)} шт.).",
            [],
            {},
        )
    return True, "", orders_snapshot, (dict(state_val) if isinstance(state_val, dict) else {})


def _prepare_restored_file_value(file_name: str, raw_value: Any) -> Any:
    if file_name != "auto_lots.json" or not isinstance(raw_value, dict):
        return raw_value
    copied = copy.deepcopy(raw_value)
    services_map = copied.get("services")
    if isinstance(services_map, dict):
        for srv_cfg in services_map.values():
            if isinstance(srv_cfg, dict):
                raw_url = str(srv_cfg.get("api_url") or "").strip()
                if raw_url:
                    srv_cfg["api_url"] = normalize_api_url(raw_url)
    return copied


def _write_restored_files(
    file_map: Mapping[str, str],
    prepared_values: Mapping[str, Any],
    target_paths: rt.AutoSMMPaths,
) -> None:
    for file_name, file_path in file_map.items():
        value = prepared_values[file_name]
        parent = os.path.dirname(file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if not safe_write_json(file_path, value):
            raise OSError(f"Не удалось записать {file_name}")
        if file_name == "auto_lots.json" and target_paths.config_bak_path:
            if not safe_write_json(target_paths.config_bak_path, value):
                raise OSError("Не удалось обновить auto_lots.json.bak")


def _reset_runtime_epoch_after_restore(
    target_state: rt.AppState,
    target_ui: rt.UiCache,
) -> None:
    rt.clear_memory_contexts(state=target_state, ui=target_ui)
    rt.invalidate_panel_balance_cache(ui=target_ui)
    seq_state = target_state.order_seq
    with seq_state.lock:
        seq_state.restore_epoch += 1
        seq_state.seeded_db = None
        epoch = seq_state.restore_epoch
    with target_state.context_lock:
        target_state.status_restore_epoch = epoch


def _refresh_runtime_after_restore(
    target_paths: rt.AutoSMMPaths,
    target_state: rt.AppState,
    target_ui: rt.UiCache,
    *,
    on_orders_restored: Callable[[], Any] | None = None,
) -> None:
    _reset_runtime_epoch_after_restore(target_state, target_ui)
    if on_orders_restored is not None:
        try:
            on_orders_restored()
        except Exception as seq_exc:
            logger.warning(f"Warning syncing status_applied_seq after restore: {seq_exc}")
    try:
        load_config(paths=target_paths, state=target_state)
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.warning(f"Warning reloading config after backup restore: {exc}")


def restore_backup_wrapper(
    payload: dict[str, Any],
    *,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
    ui: rt.UiCache | None = None,
    on_orders_restored: Callable[[], Any] | None = None,
) -> tuple[bool, str]:
    target_paths = paths if paths is not None else rt.PATHS
    target_state = state if state is not None else rt.STATE
    target_ui = ui if ui is not None else rt.UI
    ok, error = validate_backup_wrapper(payload, allowed_v2_files=set(get_backup_file_map().keys()))
    if not ok:
        return False, error
    version = payload.get("autosmm_backup_version")
    files = payload.get("files") or {}
    snap_ok, snap_err, orders_snapshot, state_snapshot = _extract_restore_snapshots(payload, version, files)
    if not snap_ok:
        return False, snap_err

    try:
        file_map = get_backup_file_map(paths=target_paths)
        prepared_values = {
            file_name: _prepare_restored_file_value(file_name, files.get(file_name, _backup_default_for_file(file_name)))
            for file_name in file_map
        }
        stripped_state = _strip_local_only_state(state_snapshot)
        # Create emergency backup outside the outer lock scope so disk fsync and
        # stale-backup pruning do not hold CONFIG_LOCK/ORDERS_LOCK/STATE_LOCK.
        if not create_full_backup(reason="before_restore", paths=target_paths):
            return False, "Не удалось создать аварийный бэкап. Восстановление отменено."

        snapshot_paths = list(file_map.values())
        if target_paths.config_bak_path:
            snapshot_paths.append(target_paths.config_bak_path)

        with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
            snapshots = _snapshot_files(snapshot_paths)
            try:
                _write_restored_files(file_map, prepared_values, target_paths)
                db_state.restore_snapshot(
                    orders=orders_snapshot,
                    state=stripped_state,
                    event_inbox=payload.get("event_inbox") if version == 2 else None,
                    preserve_state_prefixes=LOCAL_ONLY_STATE_PREFIXES,
                    paths=target_paths,
                )
            except BaseException:
                _rollback_files(snapshots)
                raise

            _reset_runtime_epoch_after_restore(target_state, target_ui)

        if on_orders_restored is not None:
            try:
                on_orders_restored()
            except Exception as seq_exc:
                logger.warning(f"Warning syncing status_applied_seq after restore: {seq_exc}")
        try:
            load_config(paths=target_paths, state=target_state)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning(f"Warning reloading config after backup restore: {exc}")

        return True, (
            "✅ Бэкап AutoSMM восстановлен.\n\n"
            "Рекомендуется перезапустить Cardinal, чтобы все состояния точно перечитались."
        )
    except (OSError, sqlite3.Error, RuntimeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.error(f"AutoSMM backup restore failed: {exc}")
        return False, f"❌ Не удалось восстановить бэкап: {exc}"
