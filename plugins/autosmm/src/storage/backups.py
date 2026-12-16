"""Full backup creation, validation, and atomic restoration helpers for AutoSMM."""

from __future__ import annotations

import base64
import copy
import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from .. import runtime as rt
from ..models import normalize_api_url
from . import db_state, migrations
from .defaults import DEFAULT_VALID_LINKS
from .storage import (
    CONFIG_LOCK,
    ORDERS_LOCK,
    STATE_LOCK,
    _safe_write_json,
    _write_bytes_atomic,
    load_config,
)

logger = logging.getLogger("FPC.autosmm")

AUTOSMM_BACKUP_VERSION = 2
SUPPORTED_BACKUP_VERSIONS = (1, 2)
LOCAL_ONLY_STATE_PREFIXES: Tuple[str, ...] = ("telemetry_",)


def _strip_local_only_state(state_map: Mapping[str, Any]) -> Dict[str, Any]:
    """Exclude installation-local keys (such as telemetry consent/ID) from portable backup state."""
    return {
        str(key): value
        for key, value in state_map.items()
        if not str(key).startswith(LOCAL_ONLY_STATE_PREFIXES)
    }

AUTOSMM_BACKUP_DEFAULTS: Dict[str, Any] = {
    "auto_lots.json": {},
    "valid_link.json": DEFAULT_VALID_LINKS,
}

LEGACY_BACKUP_DEFAULTS: Dict[str, Any] = {
    "auto_lots.json": {},
    "auto_smm_orders.json": [],
    "orders_data.json": [],
    "orders_runtime.json": {},
    "valid_link.json": [],
    "auto_smm_state.json": {},
}


def get_backup_file_map(*, paths: Optional[rt.AutoSMMPaths] = None) -> Dict[str, str]:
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


_REQUIRED_V2_FILES = ("auto_lots.json", "valid_link.json")
_REQUIRED_V1_FILES = ("auto_lots.json", "valid_link.json", "orders_data.json", "auto_smm_state.json")


def _strict_load_json_file(file_path: str, expected_type: type) -> Any:
    with open(file_path, "r", encoding="utf-8") as fh:
        raw_text = fh.read()
    if not raw_text.strip():
        raise ValueError(f"Файл {os.path.basename(file_path)} пуст.")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, expected_type):
        raise ValueError(f"Файл {os.path.basename(file_path)} имеет неверный тип ({type(parsed).__name__}).")
    return parsed


def _read_backup_file_payload(
    file_name: str,
    path: str,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Any:
    target_paths = paths if paths is not None else rt.PATHS
    expected_type = _BACKUP_FILE_EXPECTED_TYPES.get(file_name, dict)
    if file_name == "auto_lots.json":
        bak_path = target_paths.config_bak_path
        if os.path.exists(path):
            try:
                primary = _strict_load_json_file(path, dict)
            except (OSError, ValueError) as primary_exc:
                if bak_path and os.path.exists(bak_path):
                    bak_payload = _strict_load_json_file(bak_path, dict)
                    logger.warning(
                        f"Основной {os.path.basename(path)} недоступен/повреждён ({primary_exc}); "
                        f"в бэкап взята резервная копия {os.path.basename(bak_path)}."
                    )
                    return bak_payload
                raise
            if primary or not bak_path or not os.path.exists(bak_path):
                return primary
            try:
                return _strict_load_json_file(bak_path, dict)
            except ValueError as exc:
                logger.warning("Пустой основной конфиг и повреждённая резервная копия: %s", exc)
                return primary
        if bak_path and os.path.exists(bak_path):
            bak_payload = _strict_load_json_file(bak_path, dict)
            logger.warning(
                f"Основной {os.path.basename(path)} отсутствует; "
                f"в бэкап взята резервная копия {os.path.basename(bak_path)}."
            )
            return bak_payload
        return _backup_default_for_file(file_name)

    if not os.path.exists(path):
        return _backup_default_for_file(file_name)
    return _strict_load_json_file(path, expected_type)


def _build_full_backup_payload(
    reason: str = "manual_export",
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Dict[str, Any]:
    target_paths = paths if paths is not None else rt.PATHS
    with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
        snapshot = db_state.export_snapshot(paths=target_paths, strict=(reason != "before_restore"))
        files: Dict[str, Any] = {}
        invalid_files: Dict[str, str] = {}
        for file_name, file_path in get_backup_file_map(paths=target_paths).items():
            try:
                files[file_name] = _read_backup_file_payload(file_name, file_path, paths=target_paths)
            except ValueError:
                if reason != "before_restore":
                    raise
                paths_to_preserve = {file_name: file_path}
                if file_name == "auto_lots.json" and target_paths.config_bak_path:
                    paths_to_preserve["auto_lots.json.bak"] = target_paths.config_bak_path
                for name, path in paths_to_preserve.items():
                    try:
                        with open(path, "rb") as fh:
                            invalid_files[name] = base64.b64encode(fh.read()).decode("ascii")
                    except FileNotFoundError:
                        continue
                logger.warning("Перед восстановлением исходные байты %s сохранены в аварийном бэкапе", file_name)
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


_BACKUP_FILE_EXPECTED_TYPES: Dict[str, Any] = {
    "auto_lots.json": dict,
    "valid_link.json": list,
    "orders_data.json": list,
    "orders_runtime.json": dict,
    "auto_smm_orders.json": list,
    "auto_smm_state.json": dict,
}


MAX_BACKUP_FILES_TO_KEEP = 20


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
                pass
    except OSError:
        pass


def _create_full_backup(
    reason: str = "manual_export",
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Optional[str]:
    target_paths = paths if paths is not None else rt.PATHS
    try:
        os.makedirs(target_paths.backups_dir, exist_ok=True)
        prefix = "autosmm_emergency_backup" if str(reason or "").startswith("before_") else "autosmm_backup"
        backup_path = os.path.join(target_paths.backups_dir, _backup_filename(prefix))
        payload = _build_full_backup_payload(reason=reason, paths=target_paths)
        if not _safe_write_json(backup_path, payload):
            return None
        _prune_old_backups(target_paths.backups_dir)
        return backup_path
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        logger.error(f"Не удалось создать полный бэкап AutoSMM: {exc}")
        return None


def _validate_backup_wrapper(payload: Any) -> Tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "Файл не похож на полный бэкап AutoSMM."
    version = payload.get("autosmm_backup_version")
    if version not in SUPPORTED_BACKUP_VERSIONS:
        return False, "Неподдерживаемая версия бэкапа AutoSMM."
    files = payload.get("files")
    if not isinstance(files, dict):
        return False, "В бэкапе нет раздела files."

    allowed_files = (
        set(LEGACY_BACKUP_DEFAULTS.keys())
        if version == 1
        else set(get_backup_file_map().keys())
    )
    unknown_files = sorted(set(files.keys()) - allowed_files)
    if unknown_files:
        return False, "Бэкап содержит неизвестные файлы. Восстановление отменено."

    for file_name, expected_type in _BACKUP_FILE_EXPECTED_TYPES.items():
        if file_name in files and not isinstance(files[file_name], expected_type):
            return False, f"В бэкапе некорректный формат файла {file_name}."

    cfg_payload = files.get("auto_lots.json")
    if isinstance(cfg_payload, dict):
        services_payload = cfg_payload.get("services")
        if "services" in cfg_payload and not isinstance(services_payload, dict):
            return False, "В бэкапе некорректный раздел services в auto_lots.json."
        if isinstance(services_payload, dict):
            for srv_key, srv_cfg in services_payload.items():
                if not isinstance(srv_cfg, dict):
                    return False, f"В бэкапе некорректная запись сервиса #{srv_key} в auto_lots.json."
                raw_api_url = str(srv_cfg.get("api_url") or "").strip()
                if raw_api_url:
                    try:
                        normalize_api_url(raw_api_url)
                    except ValueError as exc:
                        return False, f"В бэкапе запрещённый или некорректный api_url для сервиса #{srv_key}: {exc}."
        if "lot_mapping" in cfg_payload and not isinstance(cfg_payload["lot_mapping"], dict):
            return False, "В бэкапе некорректный раздел lot_mapping в auto_lots.json."

    if version == 1:
        raw_orders = files.get("orders_data.json")
        if raw_orders is not None:
            if not isinstance(raw_orders, list):
                return False, "В бэкапе некорректный формат файла orders_data.json."
            seen_v1_ids: Dict[str, int] = {}
            for idx, ord_entry in enumerate(raw_orders):
                if not isinstance(ord_entry, Mapping):
                    return False, f"В legacy orders_data.json некорректная запись заказа #{idx}."
                oid = str(ord_entry.get("order_id") or ord_entry.get("order_id_funpay") or "").strip()
                if not oid:
                    return False, f"В legacy orders_data.json запись заказа #{idx} не содержит order_id."
                if oid in seen_v1_ids:
                    return (
                        False,
                        f"В legacy orders_data.json дублирующийся order_id '{oid}' в записях #{seen_v1_ids[oid]} и #{idx}.",
                    )
                seen_v1_ids[oid] = idx

    if version == 2:
        orders = payload.get("orders")
        if not isinstance(orders, list):
            return False, "В бэкапе некорректный раздел orders."
        seen_v2_ids: Dict[str, int] = {}
        for idx, ord_entry in enumerate(orders):
            if not isinstance(ord_entry, Mapping):
                return (
                    False,
                    f"В бэкапе некорректная запись заказа #{idx}: ожидался объект, получено {type(ord_entry).__name__}.",
                )
            oid = str(ord_entry.get("order_id") or ord_entry.get("order_id_funpay") or "").strip()
            if not oid:
                return False, f"В бэкапе запись заказа #{idx} не содержит обязательного поля order_id."
            if oid in seen_v2_ids:
                return (
                    False,
                    f"В бэкапе дублирующийся order_id '{oid}' в записях #{seen_v2_ids[oid]} и #{idx}.",
                )
            seen_v2_ids[oid] = idx
        state = payload.get("state")
        if not isinstance(state, dict):
            return False, "В бэкапе некорректный раздел state."
        for state_key in state.keys():
            if not isinstance(state_key, str) or not state_key.strip():
                return False, f"В бэкапе некорректный ключ состояния: {state_key!r}."
        if "event_inbox" in payload:
            raw_inbox = payload.get("event_inbox")
            if not isinstance(raw_inbox, list):
                return False, "В бэкапе некорректный раздел event_inbox."
            seen_event_keys: Dict[str, int] = {}
            for idx, ev_entry in enumerate(raw_inbox):
                if not isinstance(ev_entry, Mapping):
                    return False, f"В бэкапе некорректная запись event_inbox #{idx}."
                ekey = str(ev_entry.get("event_key") or "").strip()
                etype = str(ev_entry.get("event_type") or "").strip()
                if not ekey or not etype:
                    return False, f"В бэкапе запись event_inbox #{idx} не содержит event_key или event_type."
                if ekey in seen_event_keys:
                    return (
                        False,
                        f"В бэкапе дублирующийся event_key '{ekey}' в записях #{seen_event_keys[ekey]} и #{idx}.",
                    )
                seen_event_keys[ekey] = idx

    required_files = _REQUIRED_V1_FILES if version == 1 else _REQUIRED_V2_FILES
    missing_files = [name for name in required_files if name not in files]
    if missing_files:
        return (
            False,
            f"Бэкап неполный: отсутствуют обязательные разделы ({', '.join(missing_files)}).",
        )
    return True, "OK"


def _snapshot_files(paths: Any) -> Dict[str, Optional[bytes]]:
    snapshots: Dict[str, Optional[bytes]] = {}
    for file_path in paths:
        if os.path.exists(file_path):
            with open(file_path, "rb") as fh:
                snapshots[file_path] = fh.read()
        else:
            snapshots[file_path] = None
    return snapshots


def _rollback_files(snapshots: Dict[str, Optional[bytes]]) -> None:
    for file_path, raw_bytes in snapshots.items():
        try:
            if raw_bytes is None:
                if os.path.exists(file_path):
                    os.remove(file_path)
            else:
                _write_bytes_atomic(file_path, raw_bytes)
        except OSError as exc:
            logger.error(f"Не удалось откатить файл {file_path} после сбоя восстановления: {exc}")


def _restore_backup_wrapper(
    payload: Dict[str, Any],
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    state: Optional[rt.AppState] = None,
    ui: Optional[rt.UiCache] = None,
) -> Tuple[bool, str]:
    target_paths = paths if paths is not None else rt.PATHS
    target_state = state if state is not None else rt.STATE
    target_ui = ui if ui is not None else rt.UI
    ok, error = _validate_backup_wrapper(payload)
    if not ok:
        return False, error
    version = payload.get("autosmm_backup_version")
    files = payload.get("files") or {}
    if version == 1:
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
            )
        state_snapshot = state_val if isinstance(state_val, dict) else {}
    else:
        orders_snapshot = payload.get("orders", [])
        state_snapshot = payload.get("state", {})

    try:
        file_map = get_backup_file_map(paths=target_paths)
        with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
            emergency_backup = _create_full_backup(reason="before_restore", paths=target_paths)
            if not emergency_backup:
                return False, "Не удалось создать аварийный бэкап. Восстановление отменено."
            snapshot_paths = list(file_map.values())
            if target_paths.config_bak_path:
                snapshot_paths.append(target_paths.config_bak_path)
            snapshots = _snapshot_files(snapshot_paths)
            try:
                for file_name, file_path in file_map.items():
                    value = files.get(file_name, _backup_default_for_file(file_name))
                    if file_name == "auto_lots.json" and isinstance(value, dict):
                        value = copy.deepcopy(value)
                        services_map = value.get("services")
                        if isinstance(services_map, dict):
                            for srv_cfg in services_map.values():
                                if isinstance(srv_cfg, dict):
                                    raw_url = str(srv_cfg.get("api_url") or "").strip()
                                    if raw_url:
                                        srv_cfg["api_url"] = normalize_api_url(raw_url)
                    parent = os.path.dirname(file_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    if not _safe_write_json(file_path, value):
                        raise OSError(f"Не удалось записать {file_name}")
                    if file_name == "auto_lots.json" and target_paths.config_bak_path:
                        if not _safe_write_json(target_paths.config_bak_path, value):
                            raise OSError("Не удалось обновить auto_lots.json.bak")

                db_state.restore_snapshot(
                    orders=orders_snapshot,
                    state=_strip_local_only_state(state_snapshot),
                    event_inbox=payload.get("event_inbox") if version == 2 else None,
                    preserve_state_prefixes=LOCAL_ONLY_STATE_PREFIXES,
                    paths=target_paths,
                )
            except BaseException:
                _rollback_files(snapshots)
                raise

            rt.clear_memory_contexts(state=target_state, ui=target_ui)
            rt.invalidate_panel_balance_cache(ui=target_ui)
            try:
                from ..core.orders import notify_orders_restored

                notify_orders_restored(paths=target_paths, state=target_state)
            except Exception as seq_exc:
                logger.warning(f"Предупреждение при синхронизации status_applied_seq после restore: {seq_exc}")
            try:
                load_config(paths=target_paths, state=target_state)
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                logger.warning(f"Предупреждение при перечитывании конфига после восстановления бэкапа: {exc}")
        return True, (
            "✅ Бэкап AutoSMM восстановлен.\n\n"
            "Рекомендуется перезапустить Cardinal, чтобы все состояния точно перечитались."
        )
    except (OSError, sqlite3.Error, RuntimeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.error(f"Ошибка восстановления бэкапа AutoSMM: {exc}")
        return False, f"❌ Не удалось восстановить бэкап: {exc}"
