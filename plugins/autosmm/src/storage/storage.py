"""Storage entry points and operations that coordinate configuration and order state."""

from __future__ import annotations

import copy
import logging
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any

from .. import runtime as rt
from ..models import (
    OrderRecord,
    safe_int,
)
from . import db, db_inbox, db_order_claims, db_orders, db_state
from .config_storage import (
    CONFIG_LOCK as CONFIG_LOCK,
)
from .config_storage import (
    generate_panel_uid as generate_panel_uid,
)
from .config_storage import (
    get_service_panel_uid as get_service_panel_uid,
)
from .config_storage import (
    load_config as load_config,
)
from .config_storage import (
    reindex_lots as reindex_lots,
)
from .config_storage import (
    resolve_service_number_by_panel_uid as resolve_service_number_by_panel_uid,
)
from .config_storage import (
    save_config as save_config,
)
from .config_storage import (
    update_config as update_config,
)
from .order_log import (
    load_orders_log as load_orders_log,
)
from .order_log import (
    save_orders_log as save_orders_log,
)
from .valid_links import (
    VALID_LINKS_MIGRATION_STATE_KEY as VALID_LINKS_MIGRATION_STATE_KEY,
)
from .valid_links import (
    load_valid_links as load_valid_links,
)
from .valid_links import (
    reset_valid_links_to_defaults as reset_valid_links_to_defaults,
)
from .valid_links import (
    save_valid_links as save_valid_links,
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

    def __enter__(self) -> _DynamicDbLock:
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


def get_db_lock_for(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> threading.RLock:
    """Return the reentrant DB lock bound to the given `db_path` or `paths`."""
    return db.get_db_lock(db_path, paths=paths)


def load_autosmm_state(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, Any]:
    return db_state.load_state(db_path=db_path, paths=paths)


def save_autosmm_state(
    state: dict[str, Any],
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    return db_state.save_state(state, db_path=db_path, paths=paths)


def update_state_fields(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Atomically upsert state keys in SQLite kv_state."""
    return db_state.update_state_fields(db_path=db_path, paths=paths, **fields)


def load_orders_data(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return all orders stored in SQLite."""
    return db_orders.list_orders(db_path=db_path, paths=paths)


STORAGE_READ_ERRORS: tuple[type[BaseException], ...] = (sqlite3.Error, OSError, ValueError)


def load_orders_or_empty(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return all orders from SQLite, logging and returning [] on read errors."""
    try:
        return load_orders_data(db_path=db_path, paths=paths)
    except STORAGE_READ_ERRORS:
        logger.warning("Failed loading orders list from SQLite; treating as empty", exc_info=True)
        return []


def save_orders_data(
    orders_list: list[dict[str, Any]],
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Replace all orders stored in SQLite within a single atomic transaction."""
    return db_orders.replace_all_orders(orders_list, db_path=db_path, paths=paths)


def order_transaction(
    db_path: str | None = None,
    *,
    paths: rt.AutoSMMPaths | None = None,
) -> AbstractContextManager[sqlite3.Connection]:
    """Open a serialized SQLite transaction context for multi-step order writes."""
    return db.order_transaction(db_path=db_path, paths=paths)


def get_order_data(
    order_id_funpay: str,
    conn: sqlite3.Connection | None = None,
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, Any] | None:
    """Return a single order dictionary by FunPay order ID, or None."""
    return db_orders.get_order(order_id_funpay, db_path=db_path, conn=conn, paths=paths)


def get_order_record(
    order_id_funpay: str,
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> OrderRecord | None:
    """Return a strongly typed OrderRecord by FunPay order ID, or None."""
    return db_orders.get_order_record(order_id_funpay, db_path=db_path, paths=paths)


def list_order_records(
    *,
    status: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[OrderRecord]:
    """Return all orders as strongly typed OrderRecords."""
    return db_orders.list_order_records(db_path=db_path, status=status, paths=paths)


def list_orders_for_buyer(
    buyer_id: Any = None,
    chat_id: Any = None,
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return orders matching `buyer_id` or `chat_id` ordered newest first."""
    return db_orders.list_orders_for_buyer(buyer_id, chat_id, db_path=db_path, paths=paths)


def upsert_order_data(
    chat_id: int,
    order_id: str,
    panel_order_id: int | None,
    status: str,
    chistota: float,
    customer_url: str,
    quantity: int,
    service_number: int,
    is_refunded: bool = False,
    fallback_used: bool | None = False,
    fallback_reason: str | None = None,
    funpay_status: str | None = None,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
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
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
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
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Return the highest persisted status_applied_seq across stored orders."""
    return db_orders.get_max_status_applied_seq(db_path=db_path, paths=paths)


def claim_order_for_panel_submission(
    order_id_funpay: str,
    *,
    saved_link: str,
    expected_saved_link: str | None = None,
    service_number: Any,
    seed_fields: Mapping[str, Any] | None = None,
    attempted_at: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Atomically mark an order as submitted to panel before firing the external add request."""
    return db_order_claims.claim_order_for_panel_submission(
        order_id_funpay,
        saved_link=saved_link,
        expected_saved_link=expected_saved_link,
        service_number=service_number,
        seed_fields=seed_fields,
        attempted_at=attempted_at,
        db_path=db_path,
        paths=paths,
    )


def _service_sort_key(item: tuple[str, Any]) -> tuple[int, str]:
    key = str(item[0] or "")
    try:
        return (0, f"{int(key):09d}")
    except (TypeError, ValueError):
        return (1, key)


def sort_service_items(services: dict[str, Any] | None) -> list[tuple[str, Any]]:
    """Return service entries ordered deterministically by numeric panel ID then string key."""
    return sorted((services or {}).items(), key=_service_sort_key)


def _remap_lot_mapping_service(lot_map: Any, old_service_idx: int, new_service_idx: int) -> None:
    if not isinstance(lot_map, dict):
        return
    for lot_data in lot_map.values():
        if not isinstance(lot_data, dict):
            continue
        raw_service_number = safe_int(lot_data.get("service_number"))
        if (1 if raw_service_number is None else raw_service_number) == old_service_idx:
            lot_data["service_number"] = new_service_idx
        if safe_int(lot_data.get("fallback_service_number")) == old_service_idx:
            lot_data["fallback_service_number"] = new_service_idx


def _remap_waiting_contexts_service(state: rt.AppState, old_service_idx: int, new_service_idx: int) -> None:
    with state.context_lock:
        for ctx in list(state.waiting_for_link.values()):
            if isinstance(ctx, dict) and safe_int(ctx.get("service_number")) == old_service_idx:
                ctx["service_number"] = new_service_idx


def rename_panel_service(
    old_service_idx: int,
    new_service_idx: int,
    new_service_name: str,
    *,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
) -> tuple[bool, str]:
    """Rename a panel service number and migrate lot mappings, SQLite orders, and runtime refs."""
    target_paths = paths if paths is not None else rt.PATHS
    target_state = state if state is not None else rt.STATE
    old_key, new_key = str(old_service_idx), str(new_service_idx)
    if new_service_idx == old_service_idx:
        with CONFIG_LOCK:
            cfg = load_config(paths=target_paths)
            services = cfg.get("services", {}) or {}
            if old_key not in services:
                return False, "❌ Сервис не найден."
            service_cfg = dict(services[old_key])
            service_cfg["panel_uid"] = str(service_cfg.get("panel_uid") or "").strip() or generate_panel_uid()
            service_cfg["name"] = new_service_name
            services[new_key] = service_cfg
            cfg["services"] = dict(sorted(services.items(), key=_service_sort_key))
            save_config(cfg, paths=target_paths, state=target_state)
        return True, "OK"

    # Keep CONFIG_LOCK and the target DB lock across the JSON+SQLite swap for cross-store atomicity,
    # and update in-memory waiting contexts after releasing both locks.
    with CONFIG_LOCK, db.get_db_lock(paths=target_paths):
        cfg = load_config(paths=target_paths)
        services = cfg.get("services", {}) or {}
        if old_key not in services:
            return False, "❌ Сервис не найден."
        if new_key in services:
            return False, f"❌ Сервис #{new_service_idx} уже существует."

        old_cfg = copy.deepcopy(cfg)
        service_cfg = dict(services.pop(old_key))
        panel_uid = str(service_cfg.get("panel_uid") or "").strip() or generate_panel_uid()
        service_cfg["panel_uid"] = panel_uid
        service_cfg["name"] = new_service_name
        services[new_key] = service_cfg
        cfg["services"] = dict(sorted(services.items(), key=_service_sort_key))
        _remap_lot_mapping_service(cfg.get("lot_mapping"), old_service_idx, new_service_idx)

        save_config(cfg, paths=target_paths, state=target_state)
        try:
            db_order_claims.rename_orders_service_number(
                old_service_idx,
                new_service_idx,
                panel_uid=panel_uid,
                paths=target_paths,
            )
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.exception(
                f"Failed to migrate orders when renaming panel #{old_service_idx} -> #{new_service_idx}: {exc}"
            )
            try:
                save_config(old_cfg, paths=target_paths, state=target_state)
            except Exception as rb_exc:
                logger.exception(f"Failed to roll back config after DB migration failure: {rb_exc}")
            return False, f"❌ Не удалось обновить заказы при смене номера панели: {exc}"

    _remap_waiting_contexts_service(target_state, old_service_idx, new_service_idx)
    return True, "OK"


def claim_panel_refund_cancel(
    order_id_funpay: str,
    attempted_at: str | None = None,
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Atomically claim the one-shot panel cancel attempt slot after a FunPay refund."""
    return db_order_claims.claim_panel_refund_cancel(
        order_id_funpay,
        attempted_at=attempted_at,
        db_path=db_path,
        paths=paths,
    )


def delete_orders_data(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Delete all stored orders from SQLite while keeping config and kv_state."""
    return db_orders.delete_all_orders(db_path=db_path, paths=paths)


def get_inbox_counts(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> dict[str, int]:
    """Return event_inbox counts grouped by status for Telegram and status views."""
    return db_inbox.get_inbox_counts(db_path=db_path, paths=paths)


def list_dead_letter_inbox_events(
    *,
    limit: int = 20,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[dict[str, Any]]:
    """Return recent dead-letter event_inbox records for admin inspection."""
    return db_inbox.list_dead_letter_inbox_events(limit=limit, db_path=db_path, paths=paths)


def requeue_all_dead_letter_events(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Reset all dead-letter inbox events back to pending for replay."""
    return db_inbox.requeue_all_dead_letter_events(db_path=db_path, paths=paths)


def clear_dead_letter_events(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> int:
    """Delete all dead-letter inbox events from persistent storage."""
    return db_inbox.clear_dead_letter_events(db_path=db_path, paths=paths)
