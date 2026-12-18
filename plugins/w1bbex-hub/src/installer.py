"""Plugin installation, download verification, rollback, and removal helpers."""

from __future__ import annotations

import ast
import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

from .core import (
    extract_py_plugin_metadata,
    extract_py_source_metadata,
    plugin_label_from_info,
    plugin_storage_key,
    sanitize_segment,
)
from .hub_api import (
    get_funpay_identity,
    get_plugins,
    get_sys_info,
    get_telegram_identity,
    safe_json,
)
from .installer_loader import (
    _ensure_install_paths_owned,
    _ensure_loader_file_owned,
    _LegacyMigrationError,
    _LoaderOwnershipError,
    archive_legacy_plugins,
    remove_hub_stub,
)
from .installer_loader import (
    clean_old_plugin as _clean_old_plugin_impl,
)
from .installer_loader import (
    generate_loader as _generate_loader_impl,
)
from .installer_self_update import (
    download_and_update_hub as _download_and_update_hub_impl,
)
from .installer_self_update import (
    trigger_cardinal_restart,
    validate_hub_source,
)
from .installer_self_update import (
    validate_sha256 as _validate_sha256,
)
from .runtime import (
    API_BASE,
    NO_PROXY,
    PATHS,
    PLUGIN_FS_LOCK,
    SUPPORTED_PLUGIN_EXTENSIONS,
    logger,
)
from .runtime import (
    UUID as HUB_UUID,
)
from .storage import (
    _is_within_managed_plugins_dir,
    atomic_write_bytes,
    clear_pending_deletion,
    load_data,
    queue_pending_deletion,
    update_data,
)

__all__ = [
    "HUB_UUID",
    "_InstallRollbackContext",
    "_LegacyMigrationError",
    "_LoaderOwnershipError",
    "_ensure_install_paths_owned",
    "_ensure_loader_file_owned",
    "_validate_sha256",
    "archive_legacy_plugins",
    "clean_old_plugin",
    "delete_plugin_files",
    "download_and_update_hub",
    "download_plugin",
    "generate_loader",
    "get_install_token",
    "os",
    "remove_hub_stub",
    "requests",
    "shutil",
    "trigger_cardinal_restart",
    "validate_hub_source",
]


def clean_old_plugin(
    plugin_name: str,
    new_stub_path: Optional[str] = None,
    old_stub_path: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Remove old stub file when a plugin's stub path changes during an update."""
    return _clean_old_plugin_impl(
        plugin_name,
        new_stub_path=new_stub_path,
        old_stub_path=old_stub_path,
        remove_stub_fn=remove_hub_stub,
    )


def generate_loader(
    plugin_name: str,
    plugin_label: str,
    folder_name: str,
    api_name: str,
    api_version: str,
    api_desc: str,
    target_filename: Optional[str] = None,
    loader_stem: Optional[str] = None,
    expected_uuid: Optional[str] = None,
) -> str:
    """Generate and atomically write the Cardinal loader stub for a plugin binary."""
    return _generate_loader_impl(
        plugin_name,
        plugin_label,
        folder_name,
        api_name,
        api_version,
        api_desc,
        target_filename=target_filename,
        loader_stem=loader_stem,
        expected_uuid=expected_uuid,
        write_bytes_fn=atomic_write_bytes,
    )


def download_and_update_hub(
    target_path: Optional[str] = None,
    *,
    force: bool = False,
    confirmed_version: Optional[str] = None,
) -> tuple[bool, str]:
    """Download latest W1bbexHub.py, validate syntax/metadata, and write atomically."""
    return _download_and_update_hub_impl(
        target_path,
        force=force,
        confirmed_version=confirmed_version,
        write_bytes_fn=atomic_write_bytes,
    )


@dataclass
class _InstallRollbackContext:
    save_path: str
    expected_loader_path: str
    prev_save_bytes: Optional[bytes] = None
    prev_loader_bytes: Optional[bytes] = None
    removed_candidates: list[tuple[str, bytes]] = field(default_factory=list)
    archived_legacy_pairs: list[tuple[str, str]] = field(default_factory=list)
    wrote_save: bool = False
    wrote_loader: bool = False
    plugin_name: Optional[str] = None
    prev_installed_entry: Optional[dict[str, Any]] = None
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
                logger.warning("Rollback failed to restore legacy plugin %s from %s", orig_path, archived_dest, exc_info=True)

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


def _fetch_download_response(
    cardinal: Any,
    plugin_name: str,
    license_key: Optional[str],
    tg_user: Any,
    *,
    expected_version: Optional[str] = None,
) -> tuple[Optional[requests.Response], Optional[str]]:
    """Execute network request for plugin download and validate HTTP status and JSON errors."""
    payload: dict[str, Any] = {
        "plugin_name": plugin_name,
        "license_key": (license_key or "").strip(),
        "system": get_sys_info(),
        "funpay": get_funpay_identity(cardinal),
        "telegram": get_telegram_identity(tg_user),
    }
    if expected_version:
        payload["expected_version"] = str(expected_version).strip()
    try:
        resp = requests.post(f"{API_BASE}/download", json=payload, timeout=15, proxies=NO_PROXY)
    except requests.RequestException as exc:
        logger.error("Download plugin error: %s", exc)
        return None, f"Ошибка сети: {exc}"

    if resp.status_code != 200:
        err_json = safe_json(resp)
        return None, (
            str(err_json["error"])
            if (err_json and err_json.get("error"))
            else f"Ошибка сервера: HTTP {resp.status_code}"
        )

    content_type = resp.headers.get("Content-Type", "").lower()
    if "application/json" in content_type or resp.content.lstrip().startswith(b"{"):
        json_err = safe_json(resp)
        if json_err is not None and not json_err.get("success", True):
            return None, str(json_err.get("error", "Неизвестная ошибка API."))
    if not resp.content:
        return None, "Сервер вернул пустой файл сборки."

    return resp, None


def _resolve_download_filename(plugin_name: str, raw_filename: Optional[str]) -> str:
    """Derive safe filename with valid plugin extension from header or fallback."""
    raw = raw_filename or f"{plugin_name}_Release.py"
    base_filename = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if (
        not base_filename
        or not base_filename.lower().endswith(SUPPORTED_PLUGIN_EXTENSIONS)
        or base_filename in (".", "..")
    ):
        return f"{sanitize_segment(plugin_name, 'plugin')}.py"
    ext = next(e for e in SUPPORTED_PLUGIN_EXTENSIONS if base_filename.lower().endswith(e.lower()))
    return f"{sanitize_segment(base_filename[:-len(ext)], plugin_name)}{ext.lower()}"


def _verify_download_sha256(
    resp: requests.Response,
    plugin_info: Optional[dict[str, Any]],
) -> Optional[str]:
    header_sha = resp.headers.get("X-File-SHA256") or resp.headers.get("X-SHA256")
    catalog_sha = plugin_info.get("sha256") if isinstance(plugin_info, dict) else None
    if (
        isinstance(header_sha, str)
        and header_sha.strip()
        and isinstance(catalog_sha, str)
        and catalog_sha.strip()
        and header_sha.strip().lower() != catalog_sha.strip().lower()
    ):
        return "Контрольная сумма ответа сервера не совпадает с каталогом. Обновите каталог и повторите установку."
    return _validate_sha256(
        resp.content,
        header_sha or catalog_sha,
        missing_msg="Сервер не передал корректную контрольную сумму (SHA-256) файла сборки.",
        mismatch_msg="Контрольная сумма (SHA-256) загруженного файла не совпадает.",
    )


def _parse_python_payload_meta(content: bytes, filename: str) -> tuple[Optional[str], dict[str, Any]]:
    if not filename.lower().endswith(".py"):
        return None, {}
    try:
        source_text = content.decode("utf-8")
        ast.parse(source_text, filename=filename)
        return None, extract_py_source_metadata(source_text, filename=filename)
    except UnicodeDecodeError:
        return "Загруженный .py файл поврежден (некорректная кодировка UTF-8).", {}
    except SyntaxError as exc:
        return f"Загруженный .py файл содержит синтаксическую ошибку (строка {exc.lineno}).", {}


def _verify_download_uuid_and_version(
    resp: requests.Response,
    plugin_info: Optional[dict[str, Any]],
    extracted_meta: dict[str, Any],
) -> Optional[str]:
    catalog_uuid = str((plugin_info or {}).get("uuid") or "").strip()
    actual_uuid = str(extracted_meta.get("uuid") or "").strip()
    if catalog_uuid and actual_uuid and actual_uuid.lower() != catalog_uuid.lower():
        return "UUID загруженного плагина не совпадает с записью каталога."

    header_ver = str(resp.headers.get("X-Plugin-Version") or resp.headers.get("X-Version") or "").strip()
    source_ver = str(extracted_meta.get("version") or "").strip()
    if header_ver and source_ver and header_ver.lstrip("vV") != source_ver.lstrip("vV"):
        return "Версия в Python-бандле расходится с метаданными загрузки."
    actual_ver = source_ver or header_ver
    catalog_ver = str((plugin_info or {}).get("latest_version") or "").strip()
    if catalog_ver and actual_ver and actual_ver.lstrip("vV") != catalog_ver.lstrip("vV"):
        return (
            f"Версия загруженной сборки ({actual_ver}) не совпадает с версией в каталоге ({catalog_ver}). "
            "Обновите каталог и повторите установку."
        )
    if actual_ver:
        extracted_meta["version"] = actual_ver
    return None


def _verify_downloaded_content(
    resp: requests.Response,
    filename: str,
    plugin_info: Optional[dict[str, Any]],
) -> tuple[Optional[str], dict[str, Any]]:
    """Validate SHA-256, catalog consistency, and Python metadata for a downloaded payload."""
    sha_err = _verify_download_sha256(resp, plugin_info)
    if sha_err:
        return sha_err, {}

    parse_err, extracted_meta = _parse_python_payload_meta(resp.content, filename)
    if parse_err:
        return parse_err, {}

    meta_err = _verify_download_uuid_and_version(resp, plugin_info, extracted_meta)
    if meta_err:
        return meta_err, {}
    return None, extracted_meta


def _resolve_target_paths_and_meta(
    plugin_name: str,
    filename: str,
    plugin_info: Optional[dict[str, Any]],
    old_entry: dict[str, Any],
    *,
    verified_version: Optional[str] = None,
) -> tuple[str, str, str, str, str, str, str, str]:
    """Compute labels, versions, stable ID directories, paths, and loader target location."""
    plugin_label = str(old_entry.get("name") or plugin_name) if not plugin_info else plugin_label_from_info(plugin_name, plugin_info)
    catalog_ver = str(plugin_info.get("latest_version") or "").strip() if isinstance(plugin_info, dict) else ""
    version = catalog_ver or str(verified_version or "").strip() or str(old_entry.get("version") or "v1.0")
    storage_key = plugin_storage_key(plugin_name)
    if filename.lower().endswith(".py"):
        folder_name = storage_key
    else:
        folder_name = sanitize_segment(f"{storage_key}_{version}", f"{storage_key}_build")
    plugin_dir = os.path.join(PATHS.plugins_dir, "w1bbex", folder_name)
    save_path = os.path.join(plugin_dir, filename)
    api_name = str(plugin_info.get("name", plugin_label)) if plugin_info else plugin_label
    api_desc = (
        str(plugin_info.get("description", "Загружено через W1bbex Hub"))
        if plugin_info
        else "Загружено через W1bbex Hub"
    )
    expected_loader_path = os.path.join(PATHS.plugins_dir, f"w1bbex_{storage_key}.py")
    return plugin_label, version, folder_name, plugin_dir, save_path, api_name, api_desc, expected_loader_path


def _stage_candidate_binaries(plugin_dir: str, save_path: str, ctx: _InstallRollbackContext) -> None:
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


def _capture_rollback_snapshots(save_path: str, ctx: _InstallRollbackContext) -> None:
    """Snapshot existing target binary and loader before overwriting."""
    if os.path.isfile(save_path):
        with open(save_path, "rb") as prev_f:
            ctx.prev_save_bytes = prev_f.read()
    if os.path.isfile(ctx.expected_loader_path):
        with open(ctx.expected_loader_path, "rb") as prev_l:
            ctx.prev_loader_bytes = prev_l.read()


def _archive_and_generate_loader(
    save_path: str,
    filename: str,
    plugin_info: Optional[dict[str, Any]],
    plugin_name: str,
    plugin_label: str,
    folder_name: str,
    api_name: str,
    version: str,
    api_desc: str,
    ctx: _InstallRollbackContext,
) -> str:
    """Extract metadata, archive matching legacy copies, and generate executable loader."""
    extracted_meta = extract_py_plugin_metadata(save_path) if save_path.lower().endswith(".py") else {}
    target_uuid = extracted_meta.get("uuid") or (plugin_info.get("uuid") if plugin_info else None)
    target_credits = (
        (plugin_info.get("credits") if plugin_info else None)
        or extracted_meta.get("credits")
        or "@w1bbex"
    )
    ctx.archived_legacy_pairs = archive_legacy_plugins(target_uuid=target_uuid, expected_credits=target_credits)

    loader_path = generate_loader(
        plugin_name,
        plugin_label,
        folder_name,
        api_name,
        version,
        api_desc,
        target_filename=filename,
        expected_uuid=str(plugin_info.get("uuid") or "").strip() or None if plugin_info else None,
    )
    ctx.wrote_loader = True
    return loader_path


def _persist_installed_record(
    plugin_name: str,
    plugin_label: str,
    version: str,
    loader_path: str,
    plugin_dir: str,
    plugin_info: Optional[dict[str, Any]],
    old_entry: dict[str, Any],
) -> None:
    """Write installed plugin metadata and catalog fields to storage."""
    raw_catalog = old_entry.get("catalog")
    existing_catalog: dict[str, Any] = raw_catalog if isinstance(raw_catalog, dict) else {}
    catalog_meta = {}
    for k in ("description", "uuid", "credits", "is_free", "prefix"):
        val = (plugin_info or {}).get(k)
        if val is None:
            val = existing_catalog.get(k)
        catalog_meta[k] = val

    update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            plugin_name,
            {
                "name": plugin_label,
                "version": version,
                "stub_path": loader_path,
                "bin_dir": plugin_dir,
                "install_id": uuid.uuid4().hex[:12],
                "catalog": catalog_meta,
            },
        )
    )


def get_install_token(entry: Optional[dict[str, Any]]) -> str:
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


def _cleanup_previous_installation(
    plugin_name: str,
    loader_path: str,
    plugin_dir: str,
    old_stub: Any,
    old_bin_dir: Any,
) -> str:
    # Post-commit cleanup of old installation artifacts must never trigger rollback of the new build.
    warning = ""
    old_stub_removed = False
    try:
        old_stub_removed, error = clean_old_plugin(plugin_name, new_stub_path=loader_path, old_stub_path=old_stub)
        if not old_stub_removed:
            warning = " Прежний лоадер и его сборка остались на диске."
            logger.warning("Previous loader remains after upgrade: %s", error)
    except OSError:
        warning = " Прежний лоадер и его сборка остались на диске."
        logger.warning("Failed removing previous loader stub %s after upgrade", old_stub, exc_info=True)
    if old_stub_removed and old_bin_dir and os.path.normcase(os.path.abspath(old_bin_dir)) != os.path.normcase(
        os.path.abspath(plugin_dir)
    ):
        try:
            queue_pending_deletion(old_bin_dir)
        except OSError:
            warning = " Не удалось поставить прежнюю сборку в очередь удаления."
            logger.warning("Failed queuing previous plugin dir %s for deletion", old_bin_dir, exc_info=True)
    return warning


def _commit_installed_plugin(
    resp_content: bytes,
    save_path: str,
    plugin_dir: str,
    filename: str,
    plugin_info: Optional[dict[str, Any]],
    plugin_name: str,
    plugin_label: str,
    folder_name: str,
    api_name: str,
    version: str,
    api_desc: str,
    ctx: _InstallRollbackContext,
) -> str:
    """Stage binary on disk, archive duplicates, create loader, and commit storage record."""
    with PLUGIN_FS_LOCK:
        installed_map = load_data().get("installed")
        if not isinstance(installed_map, dict):
            installed_map = {}
        old_entry = installed_map.get(plugin_name)
        if not isinstance(old_entry, dict):
            old_entry = {}
        old_bin_dir = old_entry.get("bin_dir")
        old_stub = old_entry.get("stub_path")

        _ensure_install_paths_owned(plugin_name, ctx.expected_loader_path, plugin_dir, installed_map)
        _capture_rollback_snapshots(save_path, ctx)

        atomic_write_bytes(save_path, resp_content)
        ctx.wrote_save = True

        _stage_candidate_binaries(plugin_dir, save_path, ctx)
        loader_path = _archive_and_generate_loader(
            save_path,
            filename,
            plugin_info,
            plugin_name,
            plugin_label,
            folder_name,
            api_name,
            version,
            api_desc,
            ctx,
        )

        ctx.plugin_name = plugin_name
        ctx.prev_installed_entry = dict(old_entry) if old_entry else None
        _persist_installed_record(plugin_name, plugin_label, version, loader_path, plugin_dir, plugin_info, old_entry)
        ctx.persisted_installed = True

        try:
            clear_pending_deletion(plugin_dir)
        except OSError:
            logger.warning("Failed clearing pending deletion for %s", plugin_dir, exc_info=True)

        return _cleanup_previous_installation(plugin_name, loader_path, plugin_dir, old_stub, old_bin_dir)


def _format_install_error(plugin_name: str, exc: Exception) -> str:
    if isinstance(exc, (_LoaderOwnershipError, _LegacyMigrationError)):
        logger.warning("Refused plugin install %s: %s", plugin_name, exc)
        return str(exc)
    if isinstance(exc, PermissionError):
        logger.exception("Plugin binary locked during reinstall of %s", plugin_name)
        return "Файл плагина занят процессом. Удалите плагин в Hub, выполните /restart и установите снова."
    logger.exception("Failed saving plugin %s", plugin_name)
    return f"Ошибка сохранения файлов на диск: {exc}"


def download_plugin(
    cardinal: Any,
    plugin_name: str,
    license_key: Optional[str],
    tg_user: Any,
    *,
    confirmed_version: Optional[str] = None,
) -> tuple[bool, str]:
    """Download, verify, install, and persist metadata for a plugin build (.py, .pyd, .so)."""
    plugin_info = next((x for x in get_plugins() if x.get("id") == plugin_name), None)
    expected_version = (
        str(plugin_info.get("latest_version") or "").strip() or None
        if isinstance(plugin_info, dict)
        else None
    )
    if confirmed_version is not None and confirmed_version != expected_version:
        return False, "Версия в каталоге изменилась. Откройте карточку и подтвердите обновление."

    resp, err = _fetch_download_response(
        cardinal,
        plugin_name,
        license_key,
        tg_user,
        expected_version=expected_version,
    )
    if err or resp is None:
        return False, err or "Ошибка загрузки плагина"

    filename = _resolve_download_filename(plugin_name, resp.headers.get("X-Filename", f"{plugin_name}_Release.py"))
    installed_map = load_data().get("installed")
    old_entry = installed_map.get(plugin_name) if isinstance(installed_map, dict) else {}
    if not isinstance(old_entry, dict):
        old_entry = {}

    verify_err, verified_meta = _verify_downloaded_content(resp, filename, plugin_info)
    if verify_err:
        return False, verify_err
    catalog_hash = (plugin_info or {}).get("sha256")
    if confirmed_version is not None and not verified_meta.get("version") and not catalog_hash:
        return False, "Загрузка не подтвердила выбранную версию плагина."

    (
        plugin_label,
        version,
        folder_name,
        plugin_dir,
        save_path,
        api_name,
        api_desc,
        expected_loader_path,
    ) = _resolve_target_paths_and_meta(
        plugin_name,
        filename,
        plugin_info,
        old_entry,
        verified_version=verified_meta.get("version"),
    )

    ctx = _InstallRollbackContext(save_path=save_path, expected_loader_path=expected_loader_path)
    try:
        cleanup_warning = _commit_installed_plugin(
            resp.content,
            save_path,
            plugin_dir,
            filename,
            plugin_info,
            plugin_name,
            plugin_label,
            folder_name,
            api_name,
            version,
            api_desc,
            ctx,
        )
    except BaseException as exc:
        ctx.rollback()
        if not isinstance(exc, Exception):
            raise
        return False, _format_install_error(plugin_name, exc)

    archived_names = [os.path.basename(orig) for orig, _ in ctx.archived_legacy_pairs]
    archived_note = f" В архив (plugins/w1bbex/archive): {', '.join(archived_names)}." if archived_names else ""
    return True, f"Плагин {plugin_label} (версия {version}) успешно скачан и установлен.{archived_note}{cleanup_warning}"


def _rollback_delete_files(
    stub_path: Optional[str],
    stub_bytes: Optional[bytes],
    bin_dir: Optional[str],
    staged_bin_dir: Optional[str],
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


def _read_stub_snapshot(stub_path_str: Optional[str]) -> Optional[bytes]:
    if not stub_path_str or not os.path.isfile(stub_path_str):
        return None
    try:
        with open(stub_path_str, "rb") as sf:
            return sf.read()
    except OSError:
        return None


def _build_staged_bin_paths(bin_dir_str: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if not bin_dir_str or not os.path.exists(bin_dir_str) or not _is_within_managed_plugins_dir(bin_dir_str):
        return None, None
    abs_bin = os.path.abspath(bin_dir_str)
    candidate_stage = os.path.join(
        os.path.dirname(abs_bin),
        f".del_{os.path.basename(abs_bin)}_{uuid.uuid4().hex[:8]}",
    )
    return abs_bin, candidate_stage


def _finalize_deferred_bin_deletion(delete_target: Optional[str]) -> tuple[bool, bool]:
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
    delete_target: Optional[str],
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


def delete_plugin_files(plugin_name: str, *, expected_token: Optional[str] = None) -> dict[str, Any]:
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
        stub_path_str: Optional[str] = stub_path if isinstance(stub_path, str) and stub_path else None
        bin_dir_str: Optional[str] = bin_dir if isinstance(bin_dir, str) and bin_dir else None

        stub_bytes = _read_stub_snapshot(stub_path_str)
        abs_bin, candidate_stage = _build_staged_bin_paths(bin_dir_str)

        staged_bin_dir: Optional[str] = None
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

            update_data(lambda cur: (cur.get("installed") or {}).pop(plugin_name, None))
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
