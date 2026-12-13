"""Migrate legacy file layouts and import JSON data into SQLite."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

from .. import runtime as rt
from ..models import get_effective_funpay_status, safe_float
from . import db, db_state

logger = logging.getLogger("FPC.autosmm")


def _load_json_safe(path: Optional[str], default: Any) -> Any:
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning(f"MIGRATION: не удалось прочитать {path}: {exc}")
        return default


def _merge_single_log_entry(
    by_id: Dict[str, Dict[str, Any]],
    ordered_ids: List[str],
    log_rec: Mapping[str, Any],
) -> None:
    oid = str(log_rec.get("order_id") or log_rec.get("order_id_funpay") or "").strip()
    if not oid:
        return
    if oid in by_id:
        existing = by_id[oid]
        if not existing.get("date") and log_rec.get("date"):
            existing["date"] = str(log_rec["date"])
        if not existing.get("service_name") and log_rec.get("service_name"):
            existing["service_name"] = str(log_rec["service_name"])
        if safe_float(existing.get("summa"), 0.0) == 0.0 and log_rec.get("summa") is not None:
            existing["summa"] = safe_float(log_rec.get("summa"), 0.0)
        if safe_float(existing.get("chistota"), 0.0) == 0.0 and log_rec.get("chistota") is not None:
            existing["chistota"] = safe_float(log_rec.get("chistota"), 0.0)
        if bool(log_rec.get("completed_notification_sent", False)):
            existing["completed_notification_sent"] = True
        return

    ordered_ids.append(oid)
    by_id[oid] = {
        "order_id": oid,
        "date": log_rec.get("date"),
        "service_name": log_rec.get("service_name") or "",
        "status": "unknown",
        "funpay_status": None,
        "summa": safe_float(log_rec.get("summa"), 0.0),
        "spent": safe_float(log_rec.get("spent"), 0.0),
        "chistota": safe_float(log_rec.get("chistota"), 0.0),
        "currency": str(log_rec.get("currency") or "RUB"),
        "completed_notification_sent": bool(log_rec.get("completed_notification_sent", False)),
        "created_at": 0,
    }


def merge_legacy_sources(
    *,
    raw_orders: List[Mapping[str, Any]],
    runtime_map: Dict[str, Any],
    log_entries: List[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Combine legacy orders_data, orders_runtime, and auto_smm_orders into normalized dicts."""
    by_id: Dict[str, Dict[str, Any]] = {}
    ordered_ids: List[str] = []

    for rec in raw_orders:
        if not isinstance(rec, Mapping):
            continue
        oid = str(rec.get("order_id") or rec.get("order_id_funpay") or "").strip()
        if not oid:
            continue
        item = dict(rec)
        item["order_id"] = oid
        if oid not in by_id:
            ordered_ids.append(oid)
        by_id[oid] = item

    for oid_raw, rt_fields in (runtime_map or {}).items():
        if not isinstance(rt_fields, Mapping):
            continue
        oid = str(oid_raw or "").strip()
        if oid and oid in by_id:
            for key, value in rt_fields.items():
                if value not in (None, "") or key not in by_id[oid]:
                    by_id[oid][key] = value

    for log_rec in log_entries:
        if isinstance(log_rec, Mapping):
            _merge_single_log_entry(by_id, ordered_ids, log_rec)

    for oid in ordered_ids:
        entry = by_id[oid]
        effective_fp = get_effective_funpay_status(entry)
        if effective_fp:
            entry["funpay_status"] = effective_fp
        entry.pop("is_refunded", None)

    return [by_id[oid] for oid in ordered_ids]


def _archive_migrated_file(path: str) -> None:
    if not path or not os.path.exists(path):
        return
    target = f"{path}.migrated.bak"
    if os.path.exists(target):
        target = f"{path}.migrated.{int(time.time())}.bak"
    try:
        os.replace(path, target)
    except OSError as exc:
        logger.warning(f"MIGRATION: не удалось переместить {path} в {target}: {exc}")


def migrate_legacy_json_to_sqlite(
    *,
    db_path: Optional[str] = None,
    orders_data_path: Optional[str] = None,
    orders_runtime_path: Optional[str] = None,
    orders_log_path: Optional[str] = None,
    state_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Import legacy JSON order/runtime/state files into SQLite once and archive originals."""
    target_paths = paths if paths is not None else rt.PATHS
    data_file = orders_data_path if orders_data_path is not None else target_paths.orders_data_path
    runtime_file = orders_runtime_path if orders_runtime_path is not None else target_paths.orders_runtime_path
    log_file = orders_log_path if orders_log_path is not None else target_paths.orders_path
    state_file = state_path if state_path is not None else target_paths.autosmm_state_path

    candidate_files = [p for p in (data_file, runtime_file, log_file, state_file) if p and os.path.exists(p)]
    if not candidate_files:
        db.init_db(db_path, paths=target_paths)
        return False

    raw_orders_val = _load_json_safe(data_file, [])
    raw_orders = raw_orders_val if isinstance(raw_orders_val, list) else []

    runtime_val = _load_json_safe(runtime_file, {})
    runtime_map = runtime_val if isinstance(runtime_val, dict) else {}

    log_val = _load_json_safe(log_file, [])
    log_entries = log_val if isinstance(log_val, list) else []

    state_val = _load_json_safe(state_file, {})
    legacy_state = state_val if isinstance(state_val, dict) else {}

    merged_orders = merge_legacy_sources(
        raw_orders=raw_orders,
        runtime_map=runtime_map,
        log_entries=log_entries,
    )

    ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inserted = db_state.import_legacy_snapshot(
        merged_orders,
        legacy_state,
        migrated_at=ts_now,
        db_path=db_path,
        paths=target_paths,
    )

    for src_path in candidate_files:
        _archive_migrated_file(src_path)

    logger.info(
        f"AUTO SMM SQLITE MIGRATION: импортировано заказов={inserted}, ключей состояния={len(legacy_state)}."
    )
    return True


def _path_has_content(path_value: str) -> bool:
    try:
        return os.path.exists(path_value) and os.path.getsize(path_value) > 0
    except OSError:
        return os.path.exists(path_value)


def _copy_storage_file_if_needed(new_path: str, old_path: str, copied: List[str], source_label: str) -> None:
    try:
        if _path_has_content(new_path) or not os.path.exists(old_path):
            return
        parent = os.path.dirname(new_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        shutil.copy2(old_path, new_path)
        copied.append(f"{os.path.basename(old_path)} -> {os.path.basename(new_path)} ({source_label})")
    except OSError as exc:
        logger.warning(f"AUTO SMM STORAGE MIGRATION: не удалось скопировать {old_path} -> {new_path}: {exc}")


def _nested_storage_file_map(paths: Optional[rt.AutoSMMPaths] = None) -> Dict[str, str]:
    target_paths = paths if paths is not None else rt.PATHS
    base = target_paths.base_storage_dir
    return {
        target_paths.config_path: str(base / "config" / "auto_lots.json"),
        target_paths.valid_links_path: str(base / "config" / "valid_link.json"),
        target_paths.orders_path: str(base / "orders" / "auto_smm_orders.json"),
        target_paths.orders_data_path: str(base / "orders" / "orders_data.json"),
        target_paths.orders_runtime_path: str(base / "runtime" / "orders_runtime.json"),
        target_paths.autosmm_state_path: str(base / "runtime" / "auto_smm_state.json"),
    }


def _legacy_storage_file_map(paths: Optional[rt.AutoSMMPaths] = None) -> Dict[str, str]:
    target_paths = paths if paths is not None else rt.PATHS
    return {
        target_paths.config_path: target_paths.legacy_config_path,
        target_paths.valid_links_path: target_paths.legacy_valid_links_path,
        target_paths.orders_path: target_paths.legacy_orders_path,
        target_paths.orders_data_path: target_paths.legacy_orders_data_path,
        target_paths.orders_runtime_path: target_paths.legacy_orders_runtime_path,
        target_paths.autosmm_state_path: target_paths.legacy_autosmm_state_path,
    }


def _sqlite_order_file_targets(paths: Optional[rt.AutoSMMPaths] = None) -> set[str]:
    target_paths = paths if paths is not None else rt.PATHS
    return {
        os.path.normcase(os.path.abspath(str(path)))
        for path in (
            target_paths.orders_path,
            target_paths.orders_data_path,
            target_paths.orders_runtime_path,
            target_paths.autosmm_state_path,
        )
        if path
    }


def _legacy_config_file_targets(paths: Optional[rt.AutoSMMPaths] = None) -> set[str]:
    target_paths = paths if paths is not None else rt.PATHS
    return {
        os.path.normcase(os.path.abspath(str(path)))
        for path in (
            target_paths.config_path,
            target_paths.valid_links_path,
        )
        if path
    }


def migrate_autosmm_files_from_legacy_if_needed(*, paths: Optional[rt.AutoSMMPaths] = None) -> None:
    """Migrate legacy file layouts and import JSON orders/state into SQLite once."""
    target_paths = paths if paths is not None else rt.PATHS
    try:
        rt.ensure_storage_dirs(target_paths)
        db.init_db(paths=target_paths)
        sqlite_targets = _sqlite_order_file_targets(target_paths)
        config_targets = _legacy_config_file_targets(target_paths)
        state_data = db_state.load_state(paths=target_paths)
        already_migrated = bool(state_data.get("legacy_json_migrated_at"))
        already_files_migrated = bool(state_data.get("legacy_files_migrated_at"))

        copied: List[str] = []
        nested_sqlite_sources: List[str] = []
        nested_config_sources: List[str] = []
        for new_path, old_path in _nested_storage_file_map(target_paths).items():
            norm_new = os.path.normcase(os.path.abspath(str(new_path)))
            is_sqlite_src = norm_new in sqlite_targets
            is_config_src = norm_new in config_targets
            if is_sqlite_src and already_migrated:
                if os.path.exists(old_path):
                    _archive_migrated_file(old_path)
                continue
            if is_config_src and already_files_migrated:
                if os.path.exists(old_path):
                    _archive_migrated_file(old_path)
                continue
            _copy_storage_file_if_needed(new_path, old_path, copied, "nested")
            if is_sqlite_src and os.path.exists(old_path):
                nested_sqlite_sources.append(old_path)
            elif is_config_src and os.path.exists(old_path) and _path_has_content(new_path):
                nested_config_sources.append(old_path)
        if copied:
            logger.debug(f"AUTO SMM STORAGE MIGRATION: nested -> flat: {', '.join(copied)}")

        legacy_copied: List[str] = []
        legacy_sqlite_sources: List[str] = []
        legacy_config_sources: List[str] = []
        for new_path, legacy_path in _legacy_storage_file_map(target_paths).items():
            norm_new = os.path.normcase(os.path.abspath(str(new_path)))
            is_sqlite_src = norm_new in sqlite_targets
            is_config_src = norm_new in config_targets
            if is_sqlite_src and already_migrated:
                if os.path.exists(legacy_path):
                    _archive_migrated_file(legacy_path)
                continue
            if is_config_src and already_files_migrated:
                if os.path.exists(legacy_path):
                    _archive_migrated_file(legacy_path)
                continue
            _copy_storage_file_if_needed(new_path, legacy_path, legacy_copied, "storage/cache")
            if is_sqlite_src and os.path.exists(legacy_path):
                legacy_sqlite_sources.append(legacy_path)
            elif is_config_src and os.path.exists(legacy_path) and _path_has_content(new_path):
                legacy_config_sources.append(legacy_path)

        migrated_to_sqlite = migrate_legacy_json_to_sqlite(paths=target_paths)
        if migrated_to_sqlite or already_migrated:
            for source_path in (*nested_sqlite_sources, *legacy_sqlite_sources):
                _archive_migrated_file(source_path)

        for source_path in (*nested_config_sources, *legacy_config_sources):
            _archive_migrated_file(source_path)

        if legacy_copied or nested_config_sources or legacy_config_sources:
            db_state.update_state_fields(
                paths=target_paths,
                legacy_files_migrated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                legacy_files_migrated_from="storage/cache" if (legacy_copied or legacy_config_sources) else "nested",
            )
            if legacy_copied:
                logger.debug(f"AUTO SMM LEGACY MIGRATION: скопированы файлы: {', '.join(legacy_copied)}")
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        logger.exception(f"AUTO SMM LEGACY MIGRATION FAILED: {exc}")
