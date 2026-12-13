"""Storage entry points and operations that coordinate configuration and order state."""

from __future__ import annotations

import copy
import logging
import os
import shutil
import sqlite3
import threading
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import runtime as rt
from ..models import (
    OrderRecord,
    is_plausible_allowed_domain,
    normalize_allowed_domain,
    safe_int,
)
from . import db, db_orders, db_state
from .config_storage import (
    CONFIG_LOCK,
    _safe_load_json,
    _safe_write_json,
    load_config,
    save_config,
)
from .config_storage import (
    _sync_runtime_config_refs as _sync_runtime_config_refs,
)
from .config_storage import (
    _write_bytes_atomic as _write_bytes_atomic,
)
from .config_storage import (
    generate_panel_uid as generate_panel_uid,
)
from .config_storage import (
    get_service_panel_uid as get_service_panel_uid,
)
from .config_storage import (
    reindex_lots as reindex_lots,
)
from .config_storage import (
    resolve_service_number_by_panel_uid as resolve_service_number_by_panel_uid,
)
from .config_storage import (
    update_config as update_config,
)
from .defaults import (
    DEFAULT_VALID_LINKS,
    LEGACY_DEFAULT_VALID_LINKS,
)
from .migrations import migrate_autosmm_files_from_legacy_if_needed as migrate_autosmm_files_from_legacy_if_needed
from .order_log import (
    load_orders_log as load_orders_log,
)
from .order_log import (
    save_orders_log as save_orders_log,
)

logger = logging.getLogger("FPC.autosmm")


class _DynamicDbLock:
    """Reentrant lock proxy resolving db.get_db_lock() dynamically for the active rt.PATHS.db_path."""

    def __init__(self) -> None:
        self._local = threading.local()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        target_lock = db.get_db_lock()
        acquired = (
            target_lock.acquire(blocking=blocking)
            if timeout == -1
            else target_lock.acquire(blocking=blocking, timeout=timeout)
        )
        if acquired:
            stack = getattr(self._local, "stack", None)
            if stack is None:
                stack = []
                self._local.stack = stack
            stack.append(target_lock)
        return acquired

    def release(self) -> None:
        stack = getattr(self._local, "stack", None)
        if not stack:
            raise RuntimeError("cannot release un-acquired lock")
        target_lock = stack.pop()
        target_lock.release()

    def __enter__(self) -> "_DynamicDbLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()

    def _is_owned(self) -> bool:
        stack = getattr(self._local, "stack", None)
        target = stack[-1] if stack else db.get_db_lock()
        is_owned_fn = getattr(target, "_is_owned", None)
        return bool(is_owned_fn()) if callable(is_owned_fn) else False


ORDERS_LOCK = _DynamicDbLock()
STATE_LOCK = _DynamicDbLock()
VALID_LINKS_MIGRATION_STATE_KEY = "valid_links_defaults_migrated"

def _load_autosmm_state(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Dict[str, Any]:
    return db_state.load_state(db_path=db_path, paths=paths)


def _save_autosmm_state(
    state: Dict[str, Any],
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    return db_state.save_state(state, db_path=db_path, paths=paths)


def update_state_fields(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    **fields: Any,
) -> Dict[str, Any]:
    """Atomically upsert state keys in SQLite kv_state."""
    return db_state.update_state_fields(db_path=db_path, paths=paths, **fields)


def _normalize_valid_links_list(links: Any, include_defaults: bool = False) -> List[str]:
    normalized: List[str] = []
    seen = set()

    def add_domain(domain_value: Any) -> None:
        domain = normalize_allowed_domain(domain_value)
        if not domain or domain in seen or not is_plausible_allowed_domain(domain):
            return
        seen.add(domain)
        normalized.append(domain)

    if isinstance(links, list):
        for item in links:
            add_domain(item)
    elif isinstance(links, str):
        add_domain(links)

    if include_defaults:
        for item in DEFAULT_VALID_LINKS:
            add_domain(item)

    return normalized


def _valid_links_defaults_migrated(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    return bool(db_state.load_state(db_path=db_path, paths=paths).get(VALID_LINKS_MIGRATION_STATE_KEY, False))


def _set_valid_links_defaults_migrated(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> None:
    if _valid_links_defaults_migrated(db_path=db_path, paths=paths):
        return
    db_state.update_state_fields(db_path=db_path, paths=paths, **{VALID_LINKS_MIGRATION_STATE_KEY: True})


def _looks_like_legacy_default_whitelist(links: List[str]) -> bool:
    if not links:
        return False
    normalized = set(_normalize_valid_links_list(links, include_defaults=False))
    legacy = set(_normalize_valid_links_list(LEGACY_DEFAULT_VALID_LINKS, include_defaults=False))
    defaults = set(_normalize_valid_links_list(DEFAULT_VALID_LINKS, include_defaults=False))
    if normalized == legacy:
        return True
    if legacy.issubset(normalized) and not defaults.issubset(normalized) and len(normalized - legacy) <= 5:
        return True
    return False


def load_valid_links(
    *,
    valid_links_path: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[str]:
    """Load trusted domains without forcing deleted defaults back into the user's list."""
    target_paths = paths if paths is not None else rt.PATHS
    links_file = valid_links_path if valid_links_path is not None else target_paths.valid_links_path
    with CONFIG_LOCK:
        if not os.path.exists(links_file):
            links = _normalize_valid_links_list(DEFAULT_VALID_LINKS, include_defaults=False)
            if save_valid_links(links, valid_links_path=links_file):
                _set_valid_links_defaults_migrated(db_path=db_path, paths=target_paths)
            return links

        raw_links = _safe_load_json(links_file, [])
        links = _normalize_valid_links_list(raw_links, include_defaults=False)
        raw_needs_normalization = not isinstance(raw_links, list) or raw_links != links

        if not _valid_links_defaults_migrated(db_path=db_path, paths=target_paths):
            saved_ok = True
            if _looks_like_legacy_default_whitelist(links):
                links = _normalize_valid_links_list(links + DEFAULT_VALID_LINKS, include_defaults=False)
                saved_ok = save_valid_links(links, valid_links_path=links_file)
            elif raw_needs_normalization:
                saved_ok = save_valid_links(links, valid_links_path=links_file)
            if saved_ok:
                _set_valid_links_defaults_migrated(db_path=db_path, paths=target_paths)
            return links

        if raw_needs_normalization:
            save_valid_links(links, valid_links_path=links_file)
        return links


def save_valid_links(
    links: List[str],
    *,
    valid_links_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Persist normalized allowed-link whitelist to valid_link.json."""
    target_paths = paths if paths is not None else rt.PATHS
    links_file = valid_links_path if valid_links_path is not None else target_paths.valid_links_path
    normalized_links = _normalize_valid_links_list(links, include_defaults=False)
    with CONFIG_LOCK:
        return _safe_write_json(links_file, normalized_links)


def reset_valid_links_to_defaults(
    *,
    valid_links_path: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[str]:
    """Reset the domain whitelist to built-in defaults and mark migration complete."""
    target_paths = paths if paths is not None else rt.PATHS
    links_file = valid_links_path if valid_links_path is not None else target_paths.valid_links_path
    links = _normalize_valid_links_list(DEFAULT_VALID_LINKS, include_defaults=False)
    with CONFIG_LOCK:
        if save_valid_links(links, valid_links_path=links_file):
            _set_valid_links_defaults_migrated(db_path=db_path, paths=target_paths)
            return links
    return []


def load_orders_data(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[Dict[str, Any]]:
    """Return all orders stored in SQLite."""
    return db_orders.list_orders(db_path=db_path, paths=paths)


def save_orders_data(
    orders_list: List[Dict[str, Any]],
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Replace all orders stored in SQLite within a single atomic transaction."""
    return db_orders.replace_all_orders(orders_list, db_path=db_path, paths=paths)


def order_transaction(
    db_path: Optional[str] = None,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
):
    """Open a serialized SQLite transaction context for multi-step order writes."""
    return db.order_transaction(db_path=db_path, paths=paths)


def get_order_data(
    order_id_funpay: str,
    conn: Optional[sqlite3.Connection] = None,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Optional[Dict[str, Any]]:
    """Return a single order dictionary by FunPay order ID, or None."""
    return db_orders.get_order(order_id_funpay, db_path=db_path, conn=conn, paths=paths)


def get_order_record(
    order_id_funpay: str,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Optional[OrderRecord]:
    """Return a strongly typed OrderRecord by FunPay order ID, or None."""
    return db_orders.get_order_record(order_id_funpay, db_path=db_path, paths=paths)


def list_order_records(
    *,
    status: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> List[OrderRecord]:
    """Return all orders as strongly typed OrderRecords."""
    return db_orders.list_order_records(db_path=db_path, status=status, paths=paths)


def upsert_order_data(
    chat_id: int,
    order_id: str,
    panel_order_id: Optional[int],
    status: str,
    chistota: float,
    customer_url: str,
    quantity: int,
    service_number: int,
    is_refunded: bool = False,
    fallback_used: Optional[bool] = False,
    fallback_reason: Optional[str] = None,
    funpay_status: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    **extra_fields: Any,
) -> None:
    """Insert or update an order record in SQLite."""
    db_orders.upsert_order(
        chat_id=chat_id,
        order_id=order_id,
        panel_order_id=panel_order_id,
        status=status,
        chistota=chistota,
        customer_url=customer_url,
        quantity=quantity,
        service_number=service_number,
        is_refunded=is_refunded,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        funpay_status=funpay_status,
        db_path=db_path,
        conn=conn,
        paths=paths,
        **extra_fields,
    )


def update_order_fields(
    order_id_funpay: str,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
    **fields: Any,
) -> bool:
    """Update specific fields on an existing order in SQLite."""
    return db_orders.update_order_fields(order_id_funpay, db_path=db_path, paths=paths, **fields)


def update_order_fields_on_conn(
    conn: sqlite3.Connection,
    order_id_funpay: str,
    **fields: Any,
) -> bool:
    """Update specific fields on an existing order using an active SQLite transaction connection."""
    return db_orders.update_order_fields(order_id_funpay, conn=conn, **fields)


def get_max_status_applied_seq(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Return the highest persisted status_applied_seq across stored orders."""
    return db_orders.get_max_status_applied_seq(db_path=db_path, paths=paths)


def claim_order_for_panel_submission(
    order_id_funpay: str,
    *,
    saved_link: str,
    service_number: Any,
    seed_fields: Optional[Mapping[str, Any]] = None,
    attempted_at: Optional[str] = None,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Atomically mark an order as submitted to panel before firing the external add request."""
    return db_orders.claim_order_for_panel_submission(
        order_id_funpay,
        saved_link=saved_link,
        service_number=service_number,
        seed_fields=seed_fields,
        attempted_at=attempted_at,
        db_path=db_path,
        paths=paths,
    )


def _service_sort_key(item: Tuple[str, Any]) -> Tuple[int, str]:
    key = str(item[0] or "")
    try:
        return (0, f"{int(key):09d}")
    except (TypeError, ValueError):
        return (1, key)


def sort_service_items(services: Optional[Dict[str, Any]]) -> List[Tuple[str, Any]]:
    """Return service entries ordered deterministically by numeric panel ID then string key."""
    return sorted((services or {}).items(), key=_service_sort_key)


def rename_panel_service(
    old_service_idx: int,
    new_service_idx: int,
    new_service_name: str,
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    state: Optional[rt.AppState] = None,
) -> Tuple[bool, str]:
    """Rename a panel service number and migrate lot mappings, SQLite orders, and runtime refs."""
    target_paths = paths if paths is not None else rt.PATHS
    target_state = state if state is not None else rt.STATE
    old_key, new_key = str(old_service_idx), str(new_service_idx)
    with CONFIG_LOCK, ORDERS_LOCK:
        cfg = load_config(paths=target_paths)
        services = cfg.get("services", {}) or {}
        if old_key not in services:
            return False, "❌ Сервис не найден."
        if new_key != old_key and new_key in services:
            return False, f"❌ Сервис #{new_service_idx} уже существует."

        old_cfg = copy.deepcopy(cfg)
        service_cfg = dict(services.pop(old_key))
        panel_uid = str(service_cfg.get("panel_uid") or "").strip() or generate_panel_uid()
        service_cfg["panel_uid"] = panel_uid
        service_cfg["name"] = new_service_name
        services[new_key] = service_cfg
        cfg["services"] = dict(sorted(services.items(), key=_service_sort_key))

        if new_service_idx != old_service_idx:
            lot_map = cfg.get("lot_mapping")
            if isinstance(lot_map, dict):
                for lot_data in lot_map.values():
                    if not isinstance(lot_data, dict):
                        continue
                    raw_service_number = safe_int(lot_data.get("service_number"))
                    if (1 if raw_service_number is None else raw_service_number) == old_service_idx:
                        lot_data["service_number"] = new_service_idx
                    if safe_int(lot_data.get("fallback_service_number")) == old_service_idx:
                        lot_data["fallback_service_number"] = new_service_idx

            save_config(cfg, paths=target_paths, state=target_state)
            try:
                db_orders.rename_orders_service_number(
                    old_service_idx,
                    new_service_idx,
                    panel_uid=panel_uid,
                    paths=target_paths,
                )
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                logger.exception(
                    f"Ошибка миграции заказов при смене номера панели #{old_service_idx} -> #{new_service_idx}: {exc}"
                )
                try:
                    save_config(old_cfg, paths=target_paths, state=target_state)
                except Exception as rb_exc:
                    logger.exception(f"Не удалось откатить конфигурацию после сбоя миграции БД: {rb_exc}")
                return False, f"❌ Не удалось обновить заказы при смене номера панели: {exc}"

            with target_state.context_lock:
                for ctx in list(target_state.waiting_for_link.values()):
                    if isinstance(ctx, dict) and safe_int(ctx.get("service_number")) == old_service_idx:
                        ctx["service_number"] = new_service_idx
        else:
            save_config(cfg, paths=target_paths, state=target_state)

    return True, "OK"


def claim_panel_refund_cancel(
    order_id_funpay: str,
    attempted_at: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> bool:
    """Atomically claim the one-shot panel cancel attempt slot after a FunPay refund."""
    return db_orders.claim_panel_refund_cancel(
        order_id_funpay,
        attempted_at=attempted_at,
        db_path=db_path,
        paths=paths,
    )


def delete_orders_data(
    *,
    db_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> int:
    """Delete all stored orders from SQLite while keeping config and kv_state."""
    return db_orders.delete_all_orders(db_path=db_path, paths=paths)


def wipe_all_autosmm_data(
    *,
    paths: Optional[rt.AutoSMMPaths] = None,
    state: Optional[rt.AppState] = None,
    ui: Optional[rt.UiCache] = None,
) -> Tuple[int, List[str]]:
    """Remove all AutoSMM database, config, and legacy JSON storage files safely under storage locks."""
    target_paths = paths if paths is not None else rt.PATHS
    target_state = state if state is not None else rt.STATE
    target_ui = ui if ui is not None else rt.UI
    removed = 0
    failed: List[str] = []
    with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
        base_dir = target_paths.base_storage_dir
        wipe_targets = [
            target_paths.db_path,
            f"{target_paths.db_path}-wal",
            f"{target_paths.db_path}-shm",
            target_paths.config_path,
            target_paths.config_bak_path,
            target_paths.valid_links_path,
            target_paths.orders_path,
            target_paths.orders_data_path,
            target_paths.orders_runtime_path,
            target_paths.autosmm_state_path,
            str(base_dir / "config" / "auto_lots.json"),
            str(base_dir / "config" / "auto_lots.json.bak"),
            str(base_dir / "config" / "valid_link.json"),
            str(base_dir / "orders" / "auto_smm_orders.json"),
            str(base_dir / "orders" / "orders_data.json"),
            str(base_dir / "runtime" / "orders_runtime.json"),
            str(base_dir / "runtime" / "auto_smm_state.json"),
            target_paths.legacy_config_path,
            f"{target_paths.legacy_config_path}.bak",
            target_paths.legacy_valid_links_path,
            target_paths.legacy_orders_path,
            target_paths.legacy_orders_data_path,
            target_paths.legacy_orders_runtime_path,
            target_paths.legacy_autosmm_state_path,
        ]
        seen_paths = set()
        for path_value in wipe_targets:
            norm = os.path.normcase(os.path.abspath(str(path_value))) if path_value else ""
            if not path_value or norm in seen_paths:
                continue
            seen_paths.add(norm)
            try:
                if os.path.exists(path_value):
                    os.remove(path_value)
                    removed += 1
            except OSError as exc:
                failed.append(path_value)
                logger.error(f"Не удалось удалить файл {path_value}: {exc}")
        rt.clear_memory_contexts(state=target_state, ui=target_ui)
        rt.invalidate_panel_balance_cache(ui=target_ui)
        db.invalidate_schema_cache(target_paths.db_path)
    return removed, failed


def read_log_export_bytes(
    *,
    log_path: Optional[str] = None,
    paths: Optional[rt.AutoSMMPaths] = None,
) -> Tuple[str, bytes, float]:
    """Snapshot the active plugin log file safely via a temporary copy and return `(filename, content, size_kb)`."""
    import tempfile

    target_paths = paths if paths is not None else rt.PATHS
    resolved_log_path = str((log_path if log_path is not None else target_paths.log_path) or "").strip()
    if not resolved_log_path or not os.path.exists(resolved_log_path):
        raise FileNotFoundError(resolved_log_path or "auto_smm.log")
    filename = os.path.basename(resolved_log_path) or "auto_smm.log"
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_export = os.path.join(tmp_dir, filename)
        shutil.copy2(resolved_log_path, tmp_export)
        with open(tmp_export, "rb") as log_file:
            data = log_file.read()
    return filename, data, round(len(data) / 1024, 1)
