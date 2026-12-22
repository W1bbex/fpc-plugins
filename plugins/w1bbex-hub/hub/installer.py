"""Plugin installation, download verification, loader staging, and commit orchestration."""

from __future__ import annotations

import os
import shutil
import uuid
from typing import Any

import requests

from .core import (
    extract_py_plugin_metadata,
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
from .installer_fs import (
    InstallRollbackContext,
    capture_rollback_snapshots,
    delete_plugin_files,
    get_install_token,
    stage_candidate_binaries,
)
from .installer_loader import (
    LegacyMigrationError,
    LoaderOwnershipError,
    archive_legacy_plugins,
    ensure_install_paths_owned,
    ensure_loader_file_owned,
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
from .installer_verify import resolve_download_filename, verify_downloaded_content
from .runtime import (
    API_BASE,
    NO_PROXY,
    PATHS,
    PLUGIN_FS_LOCK,
    logger,
)
from .runtime import (
    UUID as HUB_UUID,
)
from .storage import (
    atomic_write_bytes,
    clear_pending_deletion,
    load_data,
    queue_pending_deletion,
    update_data,
)

__all__ = [
    "HUB_UUID",
    "InstallRollbackContext",
    "LegacyMigrationError",
    "LoaderOwnershipError",
    "archive_legacy_plugins",
    "clean_old_plugin",
    "delete_plugin_files",
    "download_and_update_hub",
    "download_plugin",
    "ensure_install_paths_owned",
    "ensure_loader_file_owned",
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
    new_stub_path: str | None = None,
    old_stub_path: str | None = None,
) -> tuple[bool, str | None]:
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
    target_filename: str | None = None,
    loader_stem: str | None = None,
    expected_uuid: str | None = None,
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
    target_path: str | None = None,
    *,
    force: bool = False,
    confirmed_version: str | None = None,
) -> tuple[bool, str]:
    """Download latest W1bbexHub.py, validate syntax/metadata, and write atomically."""
    return _download_and_update_hub_impl(
        target_path,
        force=force,
        confirmed_version=confirmed_version,
        write_bytes_fn=atomic_write_bytes,
    )


def _fetch_download_response(
    cardinal: Any,
    plugin_name: str,
    license_key: str | None,
    tg_user: Any,
    *,
    expected_version: str | None = None,
) -> tuple[requests.Response | None, str | None]:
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
        return None, "Ошибка сети при скачивании плагина."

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


def _resolve_target_paths_and_meta(
    plugin_name: str,
    filename: str,
    plugin_info: dict[str, Any] | None,
    old_entry: dict[str, Any],
    *,
    verified_version: str | None = None,
) -> tuple[str, str, str, str, str, str, str, str]:
    """Compute labels, versions, stable ID directories, paths, and loader target location."""
    plugin_label = (
        str(old_entry.get("name") or plugin_name)
        if not plugin_info
        else plugin_label_from_info(plugin_name, plugin_info)
    )
    catalog_ver = str(plugin_info.get("latest_version") or "").strip() if isinstance(plugin_info, dict) else ""
    version = catalog_ver or str(verified_version or "").strip() or str(old_entry.get("version") or "v1.0")
    storage_key = plugin_storage_key(plugin_name)
    folder_name = (
        storage_key
        if filename.lower().endswith(".py")
        else sanitize_segment(f"{storage_key}_{version}", f"{storage_key}_build")
    )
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


def _archive_and_generate_loader(
    save_path: str,
    filename: str,
    plugin_info: dict[str, Any] | None,
    plugin_name: str,
    plugin_label: str,
    folder_name: str,
    api_name: str,
    version: str,
    api_desc: str,
    ctx: InstallRollbackContext,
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
    plugin_info: dict[str, Any] | None,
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
    plugin_info: dict[str, Any] | None,
    plugin_name: str,
    plugin_label: str,
    folder_name: str,
    api_name: str,
    version: str,
    api_desc: str,
    ctx: InstallRollbackContext,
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

        ensure_install_paths_owned(plugin_name, ctx.expected_loader_path, plugin_dir, installed_map)
        capture_rollback_snapshots(save_path, ctx)

        atomic_write_bytes(save_path, resp_content)
        ctx.wrote_save = True

        stage_candidate_binaries(plugin_dir, save_path, ctx)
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
    if isinstance(exc, (LoaderOwnershipError, LegacyMigrationError)):
        logger.warning("Refused plugin install %s: %s", plugin_name, exc)
        return str(exc)
    if isinstance(exc, PermissionError):
        logger.exception("Plugin binary locked during reinstall of %s", plugin_name)
        return "Файл плагина занят процессом. Удалите плагин в Hub, выполните /restart и установите снова."
    logger.exception("Failed saving plugin %s", plugin_name)
    return "Ошибка сохранения файлов на диск."


def _prepare_download_payload(
    cardinal: Any,
    plugin_name: str,
    license_key: str | None,
    tg_user: Any,
    confirmed_version: str | None,
) -> tuple[bool, str | tuple[requests.Response, str, dict[str, Any] | None, dict[str, Any], dict[str, Any]]]:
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

    filename = resolve_download_filename(plugin_name, resp.headers.get("X-Filename", f"{plugin_name}_Release.py"))
    installed_map = load_data().get("installed")
    old_entry = installed_map.get(plugin_name) if isinstance(installed_map, dict) else {}
    if not isinstance(old_entry, dict):
        old_entry = {}

    verify_err, verified_meta = verify_downloaded_content(resp, filename, plugin_info)
    if verify_err:
        return False, verify_err
    catalog_hash = (plugin_info or {}).get("sha256")
    if confirmed_version is not None and not verified_meta.get("version") and not catalog_hash:
        return False, "Загрузка не подтвердила выбранную версию плагина."
    return True, (resp, filename, plugin_info, old_entry, verified_meta)


def download_plugin(
    cardinal: Any,
    plugin_name: str,
    license_key: str | None,
    tg_user: Any,
    *,
    confirmed_version: str | None = None,
) -> tuple[bool, str]:
    """Download, verify, install, and persist metadata for a plugin build (.py, .pyd, .so)."""
    ok, prepared = _prepare_download_payload(cardinal, plugin_name, license_key, tg_user, confirmed_version)
    if not ok or isinstance(prepared, str):
        return False, prepared if isinstance(prepared, str) else "Ошибка загрузки плагина"

    resp, filename, plugin_info, old_entry, verified_meta = prepared
    plugin_label, version, folder_name, plugin_dir, save_path, api_name, api_desc, expected_loader_path = (
        _resolve_target_paths_and_meta(
            plugin_name,
            filename,
            plugin_info,
            old_entry,
            verified_version=verified_meta.get("version"),
        )
    )
    ctx = InstallRollbackContext(save_path=save_path, expected_loader_path=expected_loader_path)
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
