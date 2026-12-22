"""Runtime plugin discovery, lifecycle status evaluation, and command invocation."""

from __future__ import annotations

import copy
import os
from collections.abc import Callable
from typing import Any, cast

from .core import (
    extract_py_plugin_metadata,
    find_manual_plugin_files,
    is_newer_version,
    mask_key,
    plugin_label_from_info,
    sanitize_segment,
)
from .runtime import PATHS, VERSION, logger
from .runtime import UUID as HUB_UUID


def _versions_differ(ver_a: str | None, ver_b: str | None) -> bool:
    if not ver_a or not ver_b:
        return False
    return is_newer_version(ver_a, ver_b) or is_newer_version(ver_b, ver_a)


def _normalize_plugin_path(raw_path: str | None) -> str:
    if not raw_path:
        return ""
    resolved = raw_path if os.path.isabs(raw_path) else os.path.join(PATHS.cardinal_root, raw_path)
    return os.path.normcase(os.path.abspath(resolved))


def get_disk_hub_pending_version() -> str | None:
    """Return newer Hub version written on disk awaiting Cardinal restart, if any."""
    if not PATHS.hub_file or not os.path.isfile(PATHS.hub_file):
        return None
    meta = extract_py_plugin_metadata(PATHS.hub_file)
    disk_ver = meta.get("version")
    if disk_ver and is_newer_version(str(disk_ver), VERSION):
        return str(disk_ver)
    return None


def _match_loaded_by_uuid(plugins_map: dict[Any, Any], target_uuid: str) -> tuple[str | None, Any | None]:
    for uid, pdata in plugins_map.items():
        uid_str = str(uid).strip().lower()
        pdata_uuid = str(getattr(pdata, "uuid", "") or "").strip().lower()
        if uid_str == target_uuid or pdata_uuid == target_uuid:
            return str(uid), pdata
    return None, None


def _match_loaded_by_predicate(
    plugins_map: dict[Any, Any],
    hub_uuid: str,
    predicate: Callable[[Any], bool],
) -> tuple[str | None, Any | None]:
    for uid, pdata in plugins_map.items():
        if str(uid).strip().lower() == hub_uuid:
            continue
        if predicate(pdata):
            return str(uid), pdata
    return None, None


def find_loaded_plugin(
    cardinal: Any,
    plugin_info: dict[str, Any] | None,
    installed_entry: dict[str, Any] | None,
) -> tuple[str | None, Any | None]:
    """Locate a loaded PluginData instance in cardinal.plugins by UUID, stub path, or exact name."""
    plugins_map = getattr(cardinal, "plugins", None)
    if not isinstance(plugins_map, dict):
        return None, None

    hub_uuid = HUB_UUID.strip().lower()
    target_uuid = str((plugin_info or {}).get("uuid") or "").strip().lower()
    if target_uuid:
        if target_uuid == hub_uuid:
            return None, None
        return _match_loaded_by_uuid(plugins_map, target_uuid)

    stub_norm = _normalize_plugin_path((installed_entry or {}).get("stub_path"))
    if stub_norm:
        found = _match_loaded_by_predicate(
            plugins_map,
            hub_uuid,
            lambda pdata: _normalize_plugin_path(getattr(pdata, "path", None)) == stub_norm,
        )
        if found[1] is not None:
            return found

    target_name = str((plugin_info or {}).get("name") or "").strip().lower()
    if target_name:
        return _match_loaded_by_predicate(
            plugins_map,
            hub_uuid,
            lambda pdata: str(getattr(pdata, "name", "") or "").strip().lower() == target_name,
        )

    return None, None


def _inspect_loaded_plugin_attributes(
    cardinal: Any,
    plugin_info: dict[str, Any],
    installed_entry: dict[str, Any] | None,
) -> dict[str, Any]:
    """Extract runtime registration, commands, and file paths for a loaded Cardinal plugin."""
    loaded_uuid, loaded_plugin = find_loaded_plugin(cardinal, plugin_info, installed_entry)
    loaded_version = (str(getattr(loaded_plugin, "version", "") or "") or None) if loaded_plugin else None
    loaded_enabled = bool(getattr(loaded_plugin, "enabled", True)) if loaded_plugin else False
    loaded_path = _normalize_plugin_path(getattr(loaded_plugin, "path", None)) if loaded_plugin else ""
    loaded_file_exists = bool(loaded_path and os.path.isfile(loaded_path))
    raw_cmds = getattr(loaded_plugin, "commands", None) if loaded_plugin else None
    commands = [(str(cmd), str(desc)) for cmd, desc in raw_cmds.items()] if isinstance(raw_cmds, dict) else []
    settings_page = bool(getattr(loaded_plugin, "settings_page", False)) if loaded_plugin else False
    return {
        "loaded_uuid": loaded_uuid,
        "loaded_plugin": loaded_plugin,
        "loaded_version": loaded_version,
        "loaded_enabled": loaded_enabled,
        "loaded_path": loaded_path,
        "loaded_file_exists": loaded_file_exists,
        "commands": commands,
        "settings_page": settings_page,
    }


def _resolve_installed_entry_status(
    stub_exists: bool,
    plugins_registry_present: bool,
    loaded_plugin: Any,
    installed_version: str | None,
    loaded_version: str | None,
    loaded_path: str,
    stub_path: str,
    loaded_enabled: bool,
) -> tuple[str, bool, str]:
    """Determine lifecycle status code and restart requirements for an installed plugin entry."""
    if not stub_exists:
        return "broken_files", False, "general"
    if not plugins_registry_present:
        return "installed", False, "general"
    if loaded_plugin is None:
        return "restart_install", True, "install"
    if _versions_differ(installed_version, loaded_version):
        return "restart_update", True, "update"
    if loaded_path != _normalize_plugin_path(stub_path):
        return "restart_install", True, "install"
    if not loaded_enabled:
        return "disabled", False, "general"
    return "active", False, "general"


def _resolve_uninstalled_entry_status(
    loaded_plugin: Any,
    loaded_file_exists: bool,
    manual_files: list[dict[str, str]],
) -> tuple[str, bool, str]:
    """Determine lifecycle status code and restart requirements when no installed entry is tracked."""
    if loaded_plugin is not None:
        if loaded_file_exists:
            return "manual", False, "general"
        return "restart_delete", True, "delete"
    if manual_files:
        return "manual", False, "general"
    return "not_installed", False, "general"


def _resolve_manual_version(
    plugin_info: dict[str, Any],
    manual_files: list[dict[str, str]],
    loaded_version: str | None,
    loaded_uuid: str | None,
    loaded_path: str,
) -> str | None:
    """Resolve single or loaded manual installation version for a plugin."""
    manual_versions = {item["version"] for item in manual_files if item.get("version")}
    matching_paths = {_normalize_plugin_path(item["path"]) for item in manual_files}
    norm_loaded_uuid = str(loaded_uuid or "").strip().lower()
    norm_info_uuid = str(plugin_info.get("uuid") or "").strip().lower()
    matched_loaded = bool(
        loaded_version
        and (
            (norm_loaded_uuid and norm_info_uuid and norm_loaded_uuid == norm_info_uuid)
            or (loaded_path and loaded_path in matching_paths)
        )
    )
    if matched_loaded:
        return loaded_version
    return next(iter(manual_versions)) if len(manual_versions) == 1 else None


def _extract_installed_entry_fields(
    installed: dict[str, Any] | None,
    pid: str,
) -> tuple[dict[str, Any] | None, str | None, str, bool, str, bool]:
    """Unpack installed map entry, version, stub path, existence, and bin_dir."""
    installed_map = installed if isinstance(installed, dict) else {}
    raw_entry = installed_map.get(pid)
    installed_entry = raw_entry if isinstance(raw_entry, dict) else None
    if not installed_entry:
        return None, None, "", False, "", False
    installed_version = str(installed_entry.get("version", "")) or None
    stub_path = str(installed_entry.get("stub_path") or "")
    bin_dir = str(installed_entry.get("bin_dir") or "")
    stub_exists = bool(stub_path and os.path.isfile(stub_path))
    build_exists = True
    if stub_exists and bin_dir:
        try:
            with os.scandir(bin_dir) as entries:
                build_exists = any(item.name.lower().endswith((".pyd", ".so", ".py")) and item.is_file() for item in entries)
        except (FileNotFoundError, NotADirectoryError):
            build_exists = False
        except OSError:
            logger.warning("Cannot inspect installed build in %s", bin_dir, exc_info=True)
    return installed_entry, installed_version, stub_path, stub_exists, bin_dir, build_exists


def _extract_key_status(keys: dict[str, Any] | None, pid: str) -> tuple[bool, str]:
    """Extract key presence and masked display string for a plugin."""
    keys_map = keys if isinstance(keys, dict) else {}
    key_val = str(keys_map.get(pid) or "")
    if not key_val:
        return False, ""
    return True, mask_key(key_val)


def _evaluate_lifecycle_status(
    installed_entry: dict[str, Any] | None,
    stub_exists: bool,
    build_exists: bool,
    plugins_registry_present: bool,
    loaded_attrs: dict[str, Any],
    installed_version: str | None,
    stub_path: str,
    manual_files: list[dict[str, str]],
) -> tuple[str, bool, str, str | None]:
    """Compute (status_code, needs_restart, restart_action, broken_reason)."""
    if installed_entry is None:
        status_code, needs_restart, restart_action = _resolve_uninstalled_entry_status(
            loaded_attrs["loaded_plugin"],
            loaded_attrs["loaded_file_exists"],
            manual_files,
        )
        return status_code, needs_restart, restart_action, None

    broken_reason = "missing_stub" if not stub_exists else ("missing_build" if not build_exists else None)
    status_code, needs_restart, restart_action = _resolve_installed_entry_status(
        stub_exists and build_exists,
        plugins_registry_present,
        loaded_attrs["loaded_plugin"],
        installed_version,
        loaded_attrs["loaded_version"],
        loaded_attrs["loaded_path"],
        stub_path,
        loaded_attrs["loaded_enabled"],
    )
    return status_code, needs_restart, restart_action, broken_reason


def inspect_plugin_state(
    cardinal: Any,
    plugin_info: dict[str, Any],
    installed: dict[str, Any] | None = None,
    keys: dict[str, Any] | None = None,
    legacy_entries: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build a complete read-only status snapshot for one catalog plugin."""
    pid = str(plugin_info.get("id", ""))
    latest_version = str(plugin_info.get("latest_version", "v1.0"))
    installed_entry, installed_version, stub_path, stub_exists, bin_dir, build_exists = (
        _extract_installed_entry_fields(installed, pid)
    )
    loaded_attrs = _inspect_loaded_plugin_attributes(cardinal, plugin_info, installed_entry)
    manual_files = find_manual_plugin_files(
        plugin_info.get("uuid"),
        plugin_info.get("credits") or "@w1bbex",
        exclude_paths=[stub_path] if stub_path else [],
        legacy_entries=legacy_entries,
    )
    status_code, needs_restart, restart_action, broken_reason = _evaluate_lifecycle_status(
        installed_entry,
        stub_exists,
        build_exists,
        isinstance(getattr(cardinal, "plugins", None), dict),
        loaded_attrs,
        installed_version,
        stub_path,
        manual_files,
    )
    manual_version = _resolve_manual_version(
        plugin_info,
        manual_files,
        loaded_attrs["loaded_version"],
        loaded_attrs["loaded_uuid"],
        loaded_attrs["loaded_path"],
    )
    current_version = installed_version if installed_entry is not None else (manual_version if status_code == "manual" else None)
    catalog_known = bool(plugin_info.get("catalog_known", True))
    has_key, masked_key = _extract_key_status(keys, pid)
    plugin_label = plugin_label_from_info(pid, plugin_info)
    storage_dir = os.path.join(PATHS.cardinal_root, "storage", "w1bbex", sanitize_segment(plugin_label, pid))
    return {
        "id": pid,
        "name": str(plugin_info.get("name", pid)),
        "plugin_info": plugin_info,
        "latest_version": latest_version,
        "is_free": bool(plugin_info.get("is_free", False)),
        "description": str(plugin_info.get("description") or ""),
        "status_code": status_code,
        "needs_restart": needs_restart,
        "restart_action": restart_action,
        "installed_entry": installed_entry,
        "installed_version": installed_version,
        "stub_path": stub_path,
        "stub_exists": stub_exists,
        "bin_dir": bin_dir,
        "build_exists": build_exists,
        "broken_reason": broken_reason,
        "loaded_uuid": loaded_attrs["loaded_uuid"],
        "loaded_version": loaded_attrs["loaded_version"],
        "loaded_enabled": loaded_attrs["loaded_enabled"],
        "loaded_file_exists": loaded_attrs["loaded_file_exists"],
        "commands": loaded_attrs["commands"],
        "settings_page": loaded_attrs["settings_page"],
        "manual_files": manual_files,
        "manual_version": manual_version,
        "storage_dir_exists": os.path.isdir(storage_dir),
        "has_key": has_key,
        "masked_key": masked_key,
        "has_update": bool(current_version and catalog_known and is_newer_version(latest_version, current_version)),
        "catalog_known": catalog_known,
    }


def _find_command_handler(handlers: list[Any], cmd: str) -> Callable[[Any], Any] | None:
    target = cmd.lower()
    for entry in handlers:
        if not isinstance(entry, dict):
            continue
        cmds = (entry.get("filters") or {}).get("commands") or ()
        norm_cmds = {str(c).lstrip("/").lower() for c in cmds}
        fn = entry.get("function")
        if target in norm_cmds and callable(fn):
            return cast(Callable[[Any], Any], fn)
    return None


def invoke_plugin_command(
    cardinal: Any,
    loaded_plugin: Any,
    base_message: Any,
    from_user: Any,
) -> tuple[bool, str]:
    """Dispatch the plugin's primary slash command via Cardinal's registered bot message handlers."""
    if not getattr(loaded_plugin, "enabled", True):
        return False, "Плагин отключён в настройках Cardinal — сначала включите его."

    raw_commands = getattr(loaded_plugin, "commands", None)
    if not isinstance(raw_commands, dict) or not raw_commands:
        return False, "У этого плагина нет зарегистрированной Telegram-команды."

    cmd = str(next(iter(raw_commands.keys()))).lstrip("/").strip()
    bot = getattr(getattr(cardinal, "telegram", None), "bot", None)
    handlers = getattr(bot, "message_handlers", None) if bot else None
    if not isinstance(handlers, list):
        return False, f"Отправьте команду /{cmd} вручную в чат."

    target_fn = _find_command_handler(handlers, cmd)
    if target_fn is None:
        return False, f"Обработчик команды /{cmd} не найден. Отправьте /{cmd} в чат."

    synth_msg = copy.copy(base_message)
    synth_msg.text = f"/{cmd}"
    synth_msg.content_type = "text"
    if from_user is not None:
        synth_msg.from_user = from_user

    target_fn(synth_msg)
    return True, cmd
