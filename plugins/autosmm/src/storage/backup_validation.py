"""Schema and integrity validation for AutoSMM v1/v2 backup payloads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..models import normalize_api_url
from .defaults import DEFAULT_VALID_LINKS

SUPPORTED_BACKUP_VERSIONS = (1, 2)

AUTOSMM_BACKUP_DEFAULTS: dict[str, Any] = {
    "auto_lots.json": {},
    "valid_link.json": DEFAULT_VALID_LINKS,
}

LEGACY_BACKUP_DEFAULTS: dict[str, Any] = {
    "auto_lots.json": {},
    "auto_smm_orders.json": [],
    "orders_data.json": [],
    "orders_runtime.json": {},
    "valid_link.json": [],
    "auto_smm_state.json": {},
}

REQUIRED_V2_FILES = ("auto_lots.json", "valid_link.json")
REQUIRED_V1_FILES = ("auto_lots.json", "valid_link.json", "orders_data.json", "auto_smm_state.json")

BACKUP_FILE_EXPECTED_TYPES: dict[str, Any] = {
    "auto_lots.json": dict,
    "valid_link.json": list,
    "orders_data.json": list,
    "orders_runtime.json": dict,
    "auto_smm_orders.json": list,
    "auto_smm_state.json": dict,
}


def _validate_backup_config_section(cfg_payload: Any) -> str | None:
    if not isinstance(cfg_payload, dict):
        return None
    if "services" in cfg_payload and not isinstance(cfg_payload.get("services"), dict):
        return "В бэкапе некорректный раздел services в auto_lots.json."
    services_payload = cfg_payload.get("services")
    if isinstance(services_payload, dict):
        for srv_key, srv_cfg in services_payload.items():
            if not isinstance(srv_cfg, dict):
                return f"В бэкапе некорректная запись сервиса #{srv_key} в auto_lots.json."
            raw_api_url = str(srv_cfg.get("api_url") or "").strip()
            if raw_api_url:
                try:
                    normalize_api_url(raw_api_url)
                except ValueError as exc:
                    return f"В бэкапе запрещённый или некорректный api_url для сервиса #{srv_key}: {exc}."
    if "lot_mapping" in cfg_payload and not isinstance(cfg_payload["lot_mapping"], dict):
        return "В бэкапе некорректный раздел lot_mapping в auto_lots.json."
    return None


def _validate_backup_orders_list(raw_orders: Any, *, legacy: bool) -> str | None:
    if not isinstance(raw_orders, list):
        return (
            "В бэкапе некорректный формат файла orders_data.json."
            if legacy
            else "В бэкапе некорректный раздел orders."
        )
    seen_ids: dict[str, int] = {}
    for idx, ord_entry in enumerate(raw_orders):
        if not isinstance(ord_entry, Mapping):
            if legacy:
                return f"В legacy orders_data.json некорректная запись заказа #{idx}."
            return f"В бэкапе некорректная запись заказа #{idx}: ожидался объект, получено {type(ord_entry).__name__}."
        oid = str(ord_entry.get("order_id") or ord_entry.get("order_id_funpay") or "").strip()
        if not oid:
            if legacy:
                return f"В legacy orders_data.json запись заказа #{idx} не содержит order_id."
            return f"В бэкапе запись заказа #{idx} не содержит обязательного поля order_id."
        if oid in seen_ids:
            prefix = "В legacy orders_data.json" if legacy else "В бэкапе"
            return f"{prefix} дублирующийся order_id '{oid}' в записях #{seen_ids[oid]} и #{idx}."
        seen_ids[oid] = idx
    return None


def _validate_backup_event_inbox(raw_inbox: Any) -> str | None:
    if not isinstance(raw_inbox, list):
        return "В бэкапе некорректный раздел event_inbox."
    seen_keys: dict[str, int] = {}
    for idx, ev_entry in enumerate(raw_inbox):
        if not isinstance(ev_entry, Mapping):
            return f"В бэкапе некорректная запись event_inbox #{idx}."
        ekey = str(ev_entry.get("event_key") or "").strip()
        etype = str(ev_entry.get("event_type") or "").strip()
        if not ekey or not etype:
            return f"В бэкапе запись event_inbox #{idx} не содержит event_key или event_type."
        if ekey in seen_keys:
            return f"В бэкапе дублирующийся event_key '{ekey}' в записях #{seen_keys[ekey]} и #{idx}."
        seen_keys[ekey] = idx
    return None


def _validate_backup_v2_sections(payload: Mapping[str, Any]) -> str | None:
    orders_err = _validate_backup_orders_list(payload.get("orders"), legacy=False)
    if orders_err:
        return orders_err
    state = payload.get("state")
    if not isinstance(state, dict):
        return "В бэкапе некорректный раздел state."
    for state_key in state:
        if not isinstance(state_key, str) or not state_key.strip():
            return f"В бэкапе некорректный ключ состояния: {state_key!r}."
    if "event_inbox" in payload:
        return _validate_backup_event_inbox(payload.get("event_inbox"))
    return None


def _validate_backup_files_dict(
    files: dict[str, Any],
    *,
    version: int,
    allowed_files: set[str],
) -> str | None:
    if set(files.keys()) - allowed_files:
        return "Бэкап содержит неизвестные файлы. Восстановление отменено."
    for file_name, expected_type in BACKUP_FILE_EXPECTED_TYPES.items():
        if file_name in files and not isinstance(files[file_name], expected_type):
            return f"В бэкапе некорректный формат файла {file_name}."
    cfg_err = _validate_backup_config_section(files.get("auto_lots.json"))
    if cfg_err:
        return cfg_err
    return None


def _validate_backup_version_payload(
    payload: Mapping[str, Any],
    files: Mapping[str, Any],
    *,
    version: int,
) -> str | None:
    if version == 1 and "orders_data.json" in files and files.get("orders_data.json") is not None:
        return _validate_backup_orders_list(files.get("orders_data.json"), legacy=True)
    if version == 2:
        return _validate_backup_v2_sections(payload)
    return None


def validate_backup_wrapper(payload: Any, *, allowed_v2_files: set[str] | None = None) -> tuple[bool, str]:
    """Validate AutoSMM backup envelope structure, schema version, and embedded sections."""
    if not isinstance(payload, dict):
        return False, "Файл не похож на полный бэкап AutoSMM."
    version = payload.get("autosmm_backup_version")
    if type(version) is not int or version not in SUPPORTED_BACKUP_VERSIONS:
        return False, "Неподдерживаемая версия бэкапа AutoSMM."
    files = payload.get("files")
    if not isinstance(files, dict):
        return False, "В бэкапе нет раздела files."

    v2_keys = allowed_v2_files if allowed_v2_files is not None else set(AUTOSMM_BACKUP_DEFAULTS.keys())
    allowed_files = set(LEGACY_BACKUP_DEFAULTS.keys()) if version == 1 else v2_keys
    files_err = _validate_backup_files_dict(files, version=version, allowed_files=allowed_files)
    if files_err:
        return False, files_err

    version_err = _validate_backup_version_payload(payload, files, version=version)
    if version_err:
        return False, version_err

    required_files = REQUIRED_V1_FILES if version == 1 else REQUIRED_V2_FILES
    missing_files = [name for name in required_files if name not in files]
    if missing_files:
        return False, f"Бэкап неполный: отсутствуют обязательные разделы ({', '.join(missing_files)})."
    return True, "OK"
