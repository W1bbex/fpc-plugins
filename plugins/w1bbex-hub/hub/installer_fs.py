"""Filesystem staging, atomic rollback contexts, and plugin deletion helpers."""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass, field
from typing import Any

from .installer_loader import remove_hub_stub
from .runtime import PLUGIN_FS_LOCK, SUPPORTED_PLUGIN_EXTENSIONS, logger
from .storage import (
    atomic_write_bytes,
    is_within_managed_plugins_dir,
    load_data,
    queue_pending_deletion,
    update_data,
)


@dataclass
class InstallRollbackContext:
    """Track filesystem and metadata mutations during install so interruptions roll back cleanly."""

    save_path: str
    expected_loader_path: str
    prev_save_bytes: bytes | None = None
    prev_loader_bytes: bytes | None = None
    removed_candidates: list[tuple[str, bytes]] = field(default_factory=list)
    archived_legacy_pairs: list[tuple[str, str]] = field(default_factory=list)
    wrote_save: bool = False
    wrote_loader: bool = False
    plugin_name: str | None = None
    prev_installed_entry: dict[str, Any] | None = None
    persisted_installed: bool = False

    def _rollback_files(self) -> None:
        """Restore previous loader and binary files if modified."""
        if self.wrote_loader:
            try:
                if self.prev_loader_bytes is not None:
                    atomic_write_bytes(self.expected_loader_path, self.prev_loader_bytes)
                elif os.path.isfile(self.expected_loader_path):
                    os.remove(self.expected_loader_path)
            except OSError:
                logger.warning("Rollback failed for loader %s", self.expected_loader_path, exc_info=True)
        if self.wrote_save:
            try:
                if self.prev_save_bytes is not None:
                    atomic_write_bytes(self.save_path, self.prev_save_bytes)
                elif os.path.isfile(self.save_path):
                    os.remove(self.save_path)
            except OSError:
                logger.warning("Rollback failed for binary %s", self.save_path, exc_info=True)

    def _rollback_candidates_and_legacy(self) -> None:
        """Restore deleted candidate files and legacy archived plugins."""
        for cand_path, cand_bytes in self.removed_candidates:
            try:
                atomic_write_bytes(cand_path, cand_bytes)
            except OSError:
                logger.warning("Rollback failed to restore candidate %s", cand_path, exc_info=True)
        for orig_path, archived_dest in self.archived_legacy_pairs:
            try:
                if os.path.isfile(archived_dest) and not os.path.exists(orig_path):
                    shutil.move(archived_dest, orig_path)
                    logger.info("Restored archived legacy plugin %s <- %s", orig_path, archived_dest)
            except OSError:
                logger.warning(
                    "Rollback failed to restore legacy plugin %s from %s",
                    orig_path,
                    archived_dest,
                    exc_info=True,
                )

    def _rollback_metadata(self) -> None:
        """Restore previous installed record in config if modified."""
        if not self.persisted_installed or not self.plugin_name:
            return
        target_name = self.plugin_name
        prev_entry = (
            dict(self.prev_installed_entry)
            if isinstance(self.prev_installed_entry, dict) and self.prev_installed_entry
            else None
        )
        try:
            def _restore_fn(d: dict[str, Any]) -> None:
                installed = d.setdefault("installed", {})
                if not isinstance(installed, dict):
                    return
                if prev_entry:
                    installed[target_name] = prev_entry
                else:
                    installed.pop(target_name, None)

            update_data(_restore_fn)
            logger.info("Rolled back installed metadata for plugin %s", target_name)
        except OSError:
            logger.warning("Rollback failed for installed metadata %s", target_name, exc_info=True)

    def rollback(self) -> None:
        """Rollback all filesystem modifications and metadata under the installation lock."""
        with PLUGIN_FS_LOCK:
            self._rollback_metadata()
            self._rollback_files()
            self._rollback_candidates_and_legacy()


def stage_candidate_binaries(plugin_dir: str, save_path: str, ctx: InstallRollbackContext) -> None:
    """Remove previous incompatible binaries in the plugin directory and record rollback bytes."""
    save_abs = os.path.normcase(os.path.abspath(save_path))
    if not os.path.isdir(plugin_dir):
        return
    for entry_name in os.listdir(plugin_dir):
        if entry_name.lower().endswith(SUPPORTED_PLUGIN_EXTENSIONS):
            candidate = os.path.join(plugin_dir, entry_name)
            if os.path.normcase(os.path.abspath(candidate)) != save_abs and os.path.isfile(candidate):
                with open(candidate, "rb") as cf:
                    candidate_bytes = cf.read()
                os.remove(candidate)
                ctx.removed_candidates.append((candidate, candidate_bytes))


def capture_rollback_snapshots(save_path: str, ctx: InstallRollbackContext) -> None:
    """Snapshot existing target binary and loader before overwriting."""
    if os.path.isfile(save_path):
        with open(save_path, "rb") as prev_f:
            ctx.prev_save_bytes = prev_f.read()
    if os.path.isfile(ctx.expected_loader_path):
        with open(ctx.expected_loader_path, "rb") as prev_l:
            ctx.prev_loader_bytes = prev_l.read()


def get_install_token(entry: dict[str, Any] | None) -> str:
    """Return a short deterministic token identifying a specific plugin installation."""
    if not isinstance(entry, dict) or not entry:
        return ""
    payload = "|".join(
        [
            str(entry.get("install_id") or ""),
            str(entry.get("version") or ""),
            str(entry.get("bin_dir") or ""),
            str(entry.get("stub_path") or ""),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def _rollback_delete_files(
    stub_path: str | None,
    stub_bytes: bytes | None,
    bin_dir: str | None,
    staged_bin_dir: str | None,
) -> None:
    """Restore removed stub and staged plugin directory on deletion failure or interruption."""
    if staged_bin_dir and bin_dir and os.path.exists(staged_bin_dir) and not os.path.exists(bin_dir):
        try:
            os.rename(staged_bin_dir, bin_dir)
        except OSError:
            logger.warning("Rollback failed restoring plugin dir %s from %s", bin_dir, staged_bin_dir, exc_info=True)
    if stub_path and stub_bytes is not None and not os.path.exists(stub_path):
        try:
            atomic_write_bytes(stub_path, stub_bytes)
        except OSError:
            logger.warning("Rollback failed restoring loader stub %s", stub_path, exc_info=True)


def _read_stub_snapshot(stub_path_str: str | None) -> tuple[bytes | None, OSError | None]:
    if not stub_path_str or not os.path.isfile(stub_path_str):
        return None, None
    try:
        with open(stub_path_str, "rb") as sf:
            return sf.read(), None
    except OSError as exc:
        logger.warning("Failed snapshotting loader stub %s before deletion: %s", stub_path_str, exc)
        return None, exc


def _pop_installed_entry(data: dict[str, Any], plugin_name: str) -> None:
    installed_map = data.get("installed")
    if isinstance(installed_map, dict):
        installed_map.pop(plugin_name, None)


def _build_staged_bin_paths(bin_dir_str: str | None) -> tuple[str | None, str | None]:
    if not bin_dir_str or not os.path.exists(bin_dir_str) or not is_within_managed_plugins_dir(bin_dir_str):
        return None, None
    abs_bin = os.path.abspath(bin_dir_str)
    candidate_stage = os.path.join(
        os.path.dirname(abs_bin),
        f".del_{os.path.basename(abs_bin)}_{uuid.uuid4().hex[:8]}",
    )
    return abs_bin, candidate_stage


def _finalize_deferred_bin_deletion(delete_target: str | None) -> tuple[bool, bool]:
    if not delete_target:
        return False, False
    try:
        locked = queue_pending_deletion(delete_target)
        return locked, (not locked and os.path.exists(delete_target))
    except OSError:
        logger.warning("Failed queuing deletion for %s after config update", delete_target, exc_info=True)
        return False, True


def _build_delete_result(
    plugin_name: str,
    info: dict[str, Any],
    stub_path: Any,
    bin_dir: Any,
    delete_target: str | None,
    locked: bool,
    cleanup_failed: bool,
    keys: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ok": True,
        "plugin_id": plugin_name,
        "plugin_name": str(info.get("name") or plugin_name),
        "version": str(info.get("version") or ""),
        "stub_path": str(stub_path or ""),
        "stub_name": os.path.basename(str(stub_path)) if stub_path else "",
        "bin_dir": str(bin_dir or ""),
        "bin_dir_name": os.path.basename(str(bin_dir)) if bin_dir else "",
        "bin_deferred": locked,
        "bin_cleanup_failed": cleanup_failed,
        "remaining_bin_dir": delete_target if locked or cleanup_failed else "",
        "kept_key": bool(keys.get(plugin_name)),
    }


def delete_plugin_files(plugin_name: str, *, expected_token: str | None = None) -> dict[str, Any]:
    """Remove Hub loader stub, delete or defer plugin binaries, and preserve license/user storage."""
    with PLUGIN_FS_LOCK:
        data = load_data()
        raw_installed = data.get("installed")
        installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
        raw_keys = data.get("keys")
        keys: dict[str, Any] = raw_keys if isinstance(raw_keys, dict) else {}
        info = installed.get(plugin_name)
        if not isinstance(info, dict):
            return {"ok": False, "error": "Плагин не установлен или уже удален."}
        if expected_token is not None:
            actual_token = get_install_token(info)
            if not actual_token or expected_token != actual_token:
                return {
                    "ok": False,
                    "stale": True,
                    "error": "Установка плагина изменилась. Подтвердите удаление заново.",
                }

        stub_path = info.get("stub_path")
        bin_dir = info.get("bin_dir")
        stub_path_str: str | None = stub_path if isinstance(stub_path, str) and stub_path else None
        bin_dir_str: str | None = bin_dir if isinstance(bin_dir, str) and bin_dir else None

        stub_bytes, stub_read_err = _read_stub_snapshot(stub_path_str)
        if stub_read_err is not None:
            return {"ok": False, "error": "Не удалось прочитать файл загрузчика перед удалением."}
        abs_bin, candidate_stage = _build_staged_bin_paths(bin_dir_str)

        staged_bin_dir: str | None = None
        try:
            stub_ok, denial_reason = remove_hub_stub(stub_path_str)
            if not stub_ok and denial_reason:
                return {"ok": False, "error": denial_reason}

            if abs_bin and candidate_stage:
                try:
                    os.rename(abs_bin, candidate_stage)
                    staged_bin_dir = candidate_stage
                except OSError:
                    staged_bin_dir = None

            update_data(lambda cur: _pop_installed_entry(cur, plugin_name))
        except BaseException:
            _rollback_delete_files(
                stub_path_str,
                stub_bytes,
                abs_bin or bin_dir_str,
                staged_bin_dir or candidate_stage,
            )
            raise

        delete_target = staged_bin_dir or (bin_dir_str if bin_dir_str and os.path.exists(bin_dir_str) else None)
        locked, cleanup_failed = _finalize_deferred_bin_deletion(delete_target)
        return _build_delete_result(
            plugin_name, info, stub_path, bin_dir, delete_target, locked, cleanup_failed, keys
        )
