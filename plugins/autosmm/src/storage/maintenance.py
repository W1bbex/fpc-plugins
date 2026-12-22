"""Destructive cleanup and safe log-export snapshot helpers for AutoSMM storage."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile

from .. import runtime as rt
from . import db
from .config_storage import CONFIG_LOCK

logger = logging.getLogger("FPC.autosmm")


def wipe_all_autosmm_data(
    *,
    paths: rt.AutoSMMPaths | None = None,
    state: rt.AppState | None = None,
    ui: rt.UiCache | None = None,
) -> tuple[int, list[str]]:
    """Remove all AutoSMM database, config, and legacy JSON storage files safely under storage locks."""
    target_paths = paths if paths is not None else rt.PATHS
    target_state = state if state is not None else rt.STATE
    target_ui = ui if ui is not None else rt.UI
    removed = 0
    failed: list[str] = []
    with CONFIG_LOCK, db.get_db_lock(paths=target_paths):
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
        seen_paths: set[str] = set()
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
                logger.error(f"Failed to remove storage file {path_value}: {exc}")
        rt.clear_memory_contexts(state=target_state, ui=target_ui)
        rt.invalidate_panel_balance_cache(ui=target_ui)
        seq_state = target_state.order_seq
        with seq_state.lock:
            seq_state.restore_epoch += 1
            seq_state.seeded_db = None
            epoch = seq_state.restore_epoch
        with target_state.context_lock:
            target_state.status_restore_epoch = epoch
        db.invalidate_schema_cache(target_paths.db_path)
    return removed, failed


def read_log_export_bytes(
    *,
    log_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> tuple[str, bytes, float]:
    """Snapshot the active plugin log file safely via a temporary copy and return `(filename, content, size_kb)`."""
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
