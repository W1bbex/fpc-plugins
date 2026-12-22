"""Migrate legacy file layouts and import JSON data into SQLite."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .. import runtime as rt
from ..models import get_effective_funpay_status, safe_float
from . import db, db_state

logger = logging.getLogger("FPC.autosmm")


def _load_json_with_status(path: str | None, default: Any) -> tuple[Any, bool]:
    if not path or not os.path.exists(path):
        return default, True
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), True
    except (OSError, ValueError) as exc:
        logger.warning(f"MIGRATION: failed to read {path}: {exc}")
        return default, False


def _load_json_safe(path: str | None, default: Any) -> Any:
    value, _ok = _load_json_with_status(path, default)
    return value


def _merge_single_log_entry(
    by_id: dict[str, dict[str, Any]],
    ordered_ids: list[str],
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


def _merge_raw_orders(raw_orders: list[Mapping[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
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
    return by_id, ordered_ids


def _overlay_runtime_map(by_id: dict[str, dict[str, Any]], runtime_map: dict[str, Any]) -> None:
    for oid_raw, rt_fields in (runtime_map or {}).items():
        if not isinstance(rt_fields, Mapping):
            continue
        oid = str(oid_raw or "").strip()
        target = by_id.get(oid) if oid else None
        if target is None:
            continue
        for key, value in rt_fields.items():
            if value not in (None, "") or key not in target:
                target[key] = value


def merge_legacy_sources(
    *,
    raw_orders: list[Mapping[str, Any]],
    runtime_map: dict[str, Any],
    log_entries: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Combine legacy orders_data, orders_runtime, and auto_smm_orders into normalized dicts."""
    by_id, ordered_ids = _merge_raw_orders(raw_orders)
    _overlay_runtime_map(by_id, runtime_map)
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
        target = f"{path}.migrated.{int(time.time())}.{uuid.uuid4().hex[:6]}.bak"
    try:
        os.replace(path, target)
    except OSError as exc:
        logger.warning(f"MIGRATION: failed to move {path} to {target}: {exc}")


def migrate_legacy_json_to_sqlite(
    *,
    db_path: str | None = None,
    orders_data_path: str | None = None,
    orders_runtime_path: str | None = None,
    orders_log_path: str | None = None,
    state_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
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

    raw_orders_val, ok_orders = _load_json_with_status(data_file, [])
    runtime_val, ok_runtime = _load_json_with_status(runtime_file, {})
    log_val, ok_log = _load_json_with_status(log_file, [])
    state_val, ok_state = _load_json_with_status(state_file, {})
    if not (ok_orders and ok_runtime and ok_log and ok_state):
        logger.error("AUTO SMM SQLITE MIGRATION ABORTED: one or more legacy JSON files could not be read.")
        return False

    raw_orders = raw_orders_val if isinstance(raw_orders_val, list) else []
    runtime_map = runtime_val if isinstance(runtime_val, dict) else {}
    log_entries = log_val if isinstance(log_val, list) else []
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
        f"AUTO SMM SQLITE MIGRATION: imported orders={inserted}, state_keys={len(legacy_state)}."
    )
    return True


def _path_has_content(path_value: str) -> bool:
    try:
        return os.path.exists(path_value) and os.path.getsize(path_value) > 0
    except OSError:
        return os.path.exists(path_value)


def _copy_storage_file_if_needed(new_path: str, old_path: str, copied: list[str], source_label: str) -> None:
    try:
        if _path_has_content(new_path) or not os.path.exists(old_path):
            return
        parent = os.path.dirname(new_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        shutil.copy2(old_path, new_path)
        copied.append(f"{os.path.basename(old_path)} -> {os.path.basename(new_path)} ({source_label})")
    except OSError as exc:
        logger.warning(f"AUTO SMM STORAGE MIGRATION: failed to copy {old_path} -> {new_path}: {exc}")


def _nested_storage_file_map(paths: rt.AutoSMMPaths | None = None) -> dict[str, str]:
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


def _legacy_storage_file_map(paths: rt.AutoSMMPaths | None = None) -> dict[str, str]:
    target_paths = paths if paths is not None else rt.PATHS
    return {
        target_paths.config_path: target_paths.legacy_config_path,
        target_paths.valid_links_path: target_paths.legacy_valid_links_path,
        target_paths.orders_path: target_paths.legacy_orders_path,
        target_paths.orders_data_path: target_paths.legacy_orders_data_path,
        target_paths.orders_runtime_path: target_paths.legacy_orders_runtime_path,
        target_paths.autosmm_state_path: target_paths.legacy_autosmm_state_path,
    }


def _sqlite_order_file_targets(paths: rt.AutoSMMPaths | None = None) -> set[str]:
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


def _legacy_config_file_targets(paths: rt.AutoSMMPaths | None = None) -> set[str]:
    target_paths = paths if paths is not None else rt.PATHS
    return {
        os.path.normcase(os.path.abspath(str(path)))
        for path in (
            target_paths.config_path,
            target_paths.valid_links_path,
        )
        if path
    }


def _migrate_file_map(
    file_map: Mapping[str, str],
    label: str,
    *,
    sqlite_targets: set[str],
    config_targets: set[str],
    already_migrated: bool,
    already_files_migrated: bool,
) -> tuple[list[str], list[str], list[str]]:
    copied: list[str] = []
    sqlite_sources: list[str] = []
    config_sources: list[str] = []
    for new_path, src_path in file_map.items():
        norm_new = os.path.normcase(os.path.abspath(str(new_path)))
        is_sqlite_src = norm_new in sqlite_targets
        is_config_src = norm_new in config_targets
        if (is_sqlite_src and already_migrated) or (is_config_src and already_files_migrated):
            if os.path.exists(src_path):
                _archive_migrated_file(src_path)
            continue
        _copy_storage_file_if_needed(new_path, src_path, copied, label)
        if not os.path.exists(src_path):
            continue
        if is_sqlite_src:
            sqlite_sources.append(src_path)
        elif is_config_src and _path_has_content(new_path):
            config_sources.append(src_path)
    return copied, sqlite_sources, config_sources


def migrate_autosmm_files_from_legacy_if_needed(*, paths: rt.AutoSMMPaths | None = None) -> None:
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

        copied, nested_sqlite_sources, nested_config_sources = _migrate_file_map(
            _nested_storage_file_map(target_paths),
            "nested",
            sqlite_targets=sqlite_targets,
            config_targets=config_targets,
            already_migrated=already_migrated,
            already_files_migrated=already_files_migrated,
        )
        if copied:
            logger.debug(f"AUTO SMM STORAGE MIGRATION: nested -> flat: {', '.join(copied)}")

        legacy_copied, legacy_sqlite_sources, legacy_config_sources = _migrate_file_map(
            _legacy_storage_file_map(target_paths),
            "storage/cache",
            sqlite_targets=sqlite_targets,
            config_targets=config_targets,
            already_migrated=already_migrated,
            already_files_migrated=already_files_migrated,
        )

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
                logger.debug(f"AUTO SMM LEGACY MIGRATION: copied files: {', '.join(legacy_copied)}")
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        logger.exception(f"AUTO SMM LEGACY MIGRATION FAILED: {exc}")
