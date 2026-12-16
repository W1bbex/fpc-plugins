"""Plugin archive/loader installation, Hub self-update, removal, and restart helpers."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

import requests

from .core import (
    LOADER_PLUGIN_ID_PREFIX,
    _iter_matching_legacy_files,
    extract_loader_owner_id,
    extract_py_plugin_metadata,
    extract_py_source_metadata,
    is_newer_version,
    plugin_label_from_info,
    plugin_storage_key,
    sanitize_segment,
)
from .hub_api import (
    _extract_json_error,
    get_funpay_identity,
    get_plugins,
    get_sys_info,
    get_telegram_identity,
    safe_json,
)
from .runtime import (
    API_BASE,
    CREDITS,
    LOADER_HEADER,
    NO_PROXY,
    PATHS,
    PLUGIN_FS_LOCK,
    SUPPORTED_PLUGIN_EXTENSIONS,
    VERSION,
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


def remove_hub_stub(stub_path: Optional[str]) -> tuple[bool, Optional[str]]:
    """Safely verify and delete a Hub-generated loader stub."""
    if not stub_path or not os.path.exists(stub_path):
        return True, None
    try:
        with open(stub_path, "r", encoding="utf-8") as f:
            first_line = f.readline()
    except OSError as exc:
        logger.error("Failed reading stub %s: %s", stub_path, exc)
        return False, f"Ошибка чтения лоадера: {exc}"

    if LOADER_HEADER not in first_line:
        logger.warning("Refusing to remove %s: not a W1bbex Hub loader", stub_path)
        return False, "Файл не является лоадером хаба."
    try:
        os.remove(stub_path)
        return True, None
    except OSError as exc:
        logger.error("Failed removing stub %s: %s", stub_path, exc)
        return False, f"Не удалось удалить файл лоадера: {exc}"


def clean_old_plugin(
    plugin_name: str,
    new_stub_path: Optional[str] = None,
    old_stub_path: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Remove old stub file when a plugin's stub path changes during an update."""
    if old_stub_path is None:
        installed = load_data().get("installed")
        entry = installed.get(plugin_name) if isinstance(installed, dict) else None
        old_stub_path = entry.get("stub_path") if isinstance(entry, dict) else None
    if old_stub_path and (
        new_stub_path is None
        or os.path.normcase(os.path.abspath(old_stub_path)) != os.path.normcase(os.path.abspath(new_stub_path))
    ):
        return remove_hub_stub(old_stub_path)
    return True, None


class _LegacyMigrationError(RuntimeError):
    """Raised when moving legacy plugin files into archive fails partway through."""


def archive_legacy_plugins(
    target_uuid: Optional[str],
    expected_credits: Optional[str] = "@w1bbex",
    exclude_paths: Optional[list[str]] = None,
) -> list[tuple[str, str]]:
    """Move manual or legacy @w1bbex plugins matching target_uuid into plugins/w1bbex/archive/.

    Returns list of (original_path, archive_path) tuples for rollback safety.
    """
    matches = _iter_matching_legacy_files(target_uuid, expected_credits, exclude_paths)
    if not matches:
        return []

    archive_dir = os.path.join(PATHS.plugins_dir, "w1bbex", "archive")
    archived: list[tuple[str, str]] = []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    for filename, file_path, _meta in matches:
        try:
            os.makedirs(archive_dir, exist_ok=True)
            stem, ext = os.path.splitext(filename)
            dest = os.path.join(archive_dir, f"{stem}_{stamp}{ext}")
            counter = 1
            while os.path.exists(dest):
                dest = os.path.join(archive_dir, f"{stem}_{stamp}_{counter}{ext}")
                counter += 1
            shutil.move(file_path, dest)
            archived.append((file_path, dest))
            logger.info("Archived legacy plugin %s -> %s", file_path, dest)
        except OSError as exc:
            logger.exception("Failed archiving legacy plugin %s", file_path)
            for prev_orig, prev_dest in reversed(archived):
                try:
                    if os.path.isfile(prev_dest) and not os.path.exists(prev_orig):
                        shutil.move(prev_dest, prev_orig)
                except OSError:
                    logger.warning(
                        "Failed restoring legacy plugin %s from %s after archive abort",
                        prev_orig,
                        prev_dest,
                        exc_info=True,
                    )
            raise _LegacyMigrationError(
                f"Не удалось перенести старую копию плагина {filename} в архив: {exc}"
            ) from exc
    return archived


class _LoaderOwnershipError(RuntimeError):
    """Raised when target install paths belong to another or non-Hub plugin."""


def _ensure_loader_file_owned(plugin_name: str, loader_path: str) -> None:
    """Refuse overwriting an existing loader file unless owned by Hub for the same plugin."""
    if not os.path.exists(loader_path):
        return
    if not os.path.isfile(loader_path):
        raise _LoaderOwnershipError(
            f"Целевой путь лоадера {os.path.basename(loader_path)} не является файлом."
        )
    is_hub, owner_id = extract_loader_owner_id(loader_path)
    if not is_hub:
        raise _LoaderOwnershipError(
            f"Файл {os.path.basename(loader_path)} уже существует и не управляется W1bbex Hub."
        )
    if owner_id is not None and owner_id != plugin_name:
        raise _LoaderOwnershipError(
            f"Лоадер {os.path.basename(loader_path)} уже занят другим плагином ({owner_id})."
        )


def _ensure_install_paths_owned(
    plugin_name: str,
    expected_loader_path: str,
    plugin_dir: str,
    installed_map: dict[str, Any],
) -> None:
    """Verify loader stub and binary directory do not collide with foreign or other plugins."""
    norm_loader = os.path.normcase(os.path.abspath(expected_loader_path))
    norm_dir = os.path.normcase(os.path.abspath(plugin_dir))
    if isinstance(installed_map, dict):
        for other_id, other_entry in installed_map.items():
            if other_id == plugin_name or not isinstance(other_entry, dict):
                continue
            other_stub = other_entry.get("stub_path")
            if isinstance(other_stub, str) and other_stub:
                if os.path.normcase(os.path.abspath(other_stub)) == norm_loader:
                    raise _LoaderOwnershipError(
                        f"Путь лоадера {os.path.basename(expected_loader_path)} занят плагином '{other_id}'."
                    )
            other_dir = other_entry.get("bin_dir")
            if isinstance(other_dir, str) and other_dir:
                if os.path.normcase(os.path.abspath(other_dir)) == norm_dir:
                    raise _LoaderOwnershipError(
                        f"Каталог {os.path.basename(plugin_dir)} занят плагином '{other_id}'."
                    )
    _ensure_loader_file_owned(plugin_name, expected_loader_path)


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
    storage_key = plugin_storage_key(plugin_name)
    effective_stem = sanitize_segment(loader_stem or f"w1bbex_{storage_key}", "plugin")
    safe_folder = sanitize_segment(folder_name, "plugin_build")
    safe_target = os.path.basename(target_filename) if target_filename else ""
    loader_path = os.path.join(PATHS.plugins_dir, f"{effective_stem}.py")
    _ensure_loader_file_owned(plugin_name, loader_path)
    mod_symbol = f"w1bbex_plugin_{storage_key}"
    clean_expected_uuid = str(expected_uuid or "").strip() or None
    fallback_uuid = str(
        uuid.UUID(
            bytes=hashlib.sha256(f"w1bbex:{plugin_name}".encode("utf-8")).digest()[:16],
            version=4,
        )
    )
    loader_code = (
        f"{LOADER_HEADER}\n"
        f"{LOADER_PLUGIN_ID_PREFIX} {plugin_name}\n"
        "import os\n"
        "import sys\n"
        "import importlib.util\n\n"
        f"base_dir = os.path.join(os.path.dirname(__file__), 'w1bbex', {repr(safe_folder)})\n"
        "pyd_path = None\n"
        "if os.path.exists(base_dir):\n"
        f"    _preferred = os.path.join(base_dir, {repr(safe_target)}) if {repr(safe_target)} else ''\n"
        "    if _preferred and os.path.isfile(_preferred):\n"
        "        pyd_path = _preferred\n"
        "    else:\n"
        "        for _exts in (('.pyd', '.so'), ('.py',)):\n"
        "            for fname in sorted(os.listdir(base_dir)):\n"
        "                if fname.endswith(_exts):\n"
        "                    pyd_path = os.path.join(base_dir, fname)\n"
        "                    break\n"
        "            if pyd_path:\n"
        "                break\n\n"
        "if not pyd_path:\n"
        "    raise ImportError('Бинарный файл плагина не найден!')\n\n"
        f"_fallback_mod_symbol = {repr(mod_symbol)}\n"
        "_ext_mod_name = os.path.basename(pyd_path).split('.', 1)[0]\n"
        "_is_native = pyd_path.lower().endswith(('.pyd', '.so'))\n"
        "_primary_symbol = (\n"
        "    _ext_mod_name\n"
        "    if (_is_native and _ext_mod_name and _ext_mod_name.isidentifier())\n"
        "    else _fallback_mod_symbol\n"
        ")\n"
        "_candidate_symbols = [_primary_symbol]\n"
        "if _fallback_mod_symbol != _primary_symbol:\n"
        "    _candidate_symbols.append(_fallback_mod_symbol)\n"
        "module = None\n"
        "for _idx, _sym in enumerate(_candidate_symbols):\n"
        "    spec = importlib.util.spec_from_file_location(_sym, pyd_path)\n"
        "    if spec is None or spec.loader is None:\n"
        "        raise ImportError(f'Не удалось создать загрузчик для {pyd_path}')\n"
        "    _mod = importlib.util.module_from_spec(spec)\n"
        "    sys.modules[spec.name] = _mod\n"
        "    try:\n"
        "        spec.loader.exec_module(_mod)\n"
        "        module = _mod\n"
        "        break\n"
        "    except ImportError:\n"
        "        sys.modules.pop(spec.name, None)\n"
        "        if _idx + 1 >= len(_candidate_symbols):\n"
        "            raise\n"
        "    except Exception:\n"
        "        sys.modules.pop(spec.name, None)\n"
        "        raise\n\n"
        "for name in dir(module):\n"
        "    if not name.startswith('__'):\n"
        "        globals()[name] = getattr(module, name)\n\n"
        f"NAME = {repr(api_name)}\n"
        f"VERSION = {repr(api_version)}\n"
        f"DESCRIPTION = {repr(api_desc)}\n"
        f"CREDITS = getattr(module, 'CREDITS', {repr(CREDITS)})\n"
        f"_EXPECTED_UUID = {repr(clean_expected_uuid)}\n"
        f"_FALLBACK_UUID = {repr(fallback_uuid)}\n"
        "UUID = getattr(module, 'UUID', None) or _EXPECTED_UUID or _FALLBACK_UUID\n"
        "SETTINGS_PAGE = getattr(module, 'SETTINGS_PAGE', False)\n"
        "BIND_TO_DELETE = getattr(module, 'BIND_TO_DELETE', None)\n"
    )
    atomic_write_bytes(loader_path, loader_code.encode("utf-8"))
    return loader_path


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


def _validate_sha256(
    content: bytes,
    expected_sha: Optional[str],
    *,
    missing_msg: str,
    mismatch_msg: str,
) -> Optional[str]:
    """Require a valid 64-hex SHA-256 digest and fail closed on missing or mismatched values."""
    if not isinstance(expected_sha, str):
        return missing_msg
    normalized = expected_sha.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        return missing_msg
    actual_sha = hashlib.sha256(content).hexdigest().lower()
    if actual_sha != normalized:
        return mismatch_msg
    return None


def _verify_downloaded_content(
    resp: requests.Response,
    filename: str,
    plugin_info: Optional[dict[str, Any]],
) -> tuple[Optional[str], dict[str, Any]]:
    """Validate SHA-256, catalog consistency, and Python metadata for a downloaded payload."""
    header_sha = resp.headers.get("X-File-SHA256") or resp.headers.get("X-SHA256")
    catalog_sha = plugin_info.get("sha256") if isinstance(plugin_info, dict) else None
    if (
        isinstance(header_sha, str)
        and header_sha.strip()
        and isinstance(catalog_sha, str)
        and catalog_sha.strip()
        and header_sha.strip().lower() != catalog_sha.strip().lower()
    ):
        return (
            "Контрольная сумма ответа сервера не совпадает с каталогом. Обновите каталог и повторите установку.",
            {},
        )

    expected_sha = header_sha or catalog_sha
    sha_error = _validate_sha256(
        resp.content,
        expected_sha,
        missing_msg="Сервер не передал корректную контрольную сумму (SHA-256) файла сборки.",
        mismatch_msg="Контрольная сумма (SHA-256) загруженного файла не совпадает.",
    )
    if sha_error:
        return sha_error, {}

    extracted_meta: dict[str, Any] = {}
    if filename.lower().endswith(".py"):
        try:
            source_text = resp.content.decode("utf-8")
            ast.parse(source_text, filename=filename)
            extracted_meta = extract_py_source_metadata(source_text, filename=filename)
        except UnicodeDecodeError:
            return "Загруженный .py файл поврежден (некорректная кодировка UTF-8).", {}
        except SyntaxError as exc:
            return f"Загруженный .py файл содержит синтаксическую ошибку (строка {exc.lineno}).", {}

    catalog_uuid = str((plugin_info or {}).get("uuid") or "").strip()
    actual_uuid = str(extracted_meta.get("uuid") or "").strip()
    if catalog_uuid and actual_uuid and actual_uuid.lower() != catalog_uuid.lower():
        return "UUID загруженного плагина не совпадает с записью каталога.", {}

    header_ver = str(resp.headers.get("X-Plugin-Version") or resp.headers.get("X-Version") or "").strip()
    source_ver = str(extracted_meta.get("version") or "").strip()
    if header_ver and source_ver and header_ver.lstrip("vV") != source_ver.lstrip("vV"):
        return "Версия в Python-бандле расходится с метаданными загрузки.", {}
    actual_ver = source_ver or header_ver
    catalog_ver = str((plugin_info or {}).get("latest_version") or "").strip()
    if catalog_ver and actual_ver:
        if actual_ver.lstrip("vV") != catalog_ver.lstrip("vV"):
            return (
                f"Версия загруженной сборки ({actual_ver}) не совпадает с версией в каталоге ({catalog_ver}). "
                "Обновите каталог и повторите установку.",
                {},
            )

    if actual_ver:
        extracted_meta["version"] = actual_ver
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
    loader_stem = f"w1bbex_{storage_key}"
    expected_loader_path = os.path.join(PATHS.plugins_dir, f"{loader_stem}.py")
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
        ctx.prev_installed_entry = dict(old_entry) if isinstance(old_entry, dict) and old_entry else None

        _persist_installed_record(
            plugin_name,
            plugin_label,
            version,
            loader_path,
            plugin_dir,
            plugin_info,
            old_entry,
        )
        ctx.persisted_installed = True

        try:
            clear_pending_deletion(plugin_dir)
        except OSError:
            logger.warning("Failed clearing pending deletion for %s", plugin_dir, exc_info=True)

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

    raw_filename = resp.headers.get("X-Filename", f"{plugin_name}_Release.py")
    filename = _resolve_download_filename(plugin_name, raw_filename)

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
        if isinstance(exc, (_LoaderOwnershipError, _LegacyMigrationError)):
            logger.warning("Refused plugin install %s: %s", plugin_name, exc)
            return False, str(exc)
        if isinstance(exc, PermissionError):
            logger.exception("Plugin binary locked during reinstall of %s", plugin_name)
            return (
                False,
                "Файл плагина занят процессом. Удалите плагин в Hub, выполните /restart и установите снова.",
            )
        logger.exception("Failed saving plugin %s", plugin_name)
        return False, f"Ошибка сохранения файлов на диск: {exc}"

    archived_names = [os.path.basename(orig) for orig, _ in ctx.archived_legacy_pairs]
    archived_note = (
        f" В архив (plugins/w1bbex/archive): {', '.join(archived_names)}."
        if archived_names
        else ""
    )
    return True, f"Плагин {plugin_label} (версия {version}) успешно скачан и установлен.{archived_note}{cleanup_warning}"


def validate_hub_source(raw_bytes: bytes, content_type: str = "") -> tuple[bool, str]:
    """Verify downloaded W1bbexHub.py payload is valid Python with Cardinal metadata."""
    try:
        source_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, "Полученный файл поврежден (некорректная кодировка UTF-8)."

    stripped = source_text.lstrip()
    if "application/json" in content_type.lower() or stripped.startswith("{"):
        err_msg = _extract_json_error(stripped)
        if err_msg or "application/json" in content_type.lower():
            return False, err_msg or "Сервер вернул JSON вместо файла плагина."

    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        return False, f"Получен поврежденный Python-файл: {exc.msg}"

    assigned: dict[str, Optional[str]] = {}
    for node in tree.body:
        val: Optional[str] = None
        if isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                val = node.value.value.strip()
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id] = val
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                val = node.value.value.strip()
            assigned[node.target.id] = val

    if not {"VERSION", "UUID", "BIND_TO_PRE_INIT"}.issubset(assigned):
        return False, "Скачанный файл не содержит обязательных метаданных W1bbex Hub."
    if (assigned.get("UUID") or "").strip().lower() != HUB_UUID.strip().lower():
        return False, "UUID скачанного файла не совпадает с W1bbex Hub."
    return True, ""


def download_and_update_hub(
    target_path: Optional[str] = None, *, force: bool = False, confirmed_version: Optional[str] = None
) -> tuple[bool, str]:
    """Download latest W1bbexHub.py, validate syntax/metadata, and write atomically."""
    try:
        resp = requests.get(f"{API_BASE}/download_client", timeout=15, proxies=NO_PROXY)
    except requests.RequestException as exc:
        logger.error("Hub self-update network error: %s", exc)
        return False, "Ошибка сети при скачивании обновления Hub."

    if resp.status_code != 200:
        err_json = safe_json(resp)
        err_msg = err_json.get("error") if err_json else f"HTTP {resp.status_code}"
        return False, f"Ошибка скачивания: {err_msg}"

    expected_sha = resp.headers.get("X-File-SHA256") or resp.headers.get("X-SHA256")
    sha_error = _validate_sha256(
        resp.content,
        expected_sha,
        missing_msg="Сервер не передал корректную контрольную сумму (SHA-256) файла обновления Hub.",
        mismatch_msg="Контрольная сумма (SHA-256) файла обновления Hub не совпадает.",
    )
    if sha_error:
        return False, sha_error

    ok, reason = validate_hub_source(resp.content, resp.headers.get("Content-Type", ""))
    if not ok:
        return False, reason

    new_version: Optional[str] = None
    try:
        source_tree = ast.parse(resp.content.decode("utf-8", errors="replace"))
        for node in source_tree.body:
            target_name: Optional[str] = None
            val_node: Optional[ast.AST] = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                target_name = node.targets[0].id
                val_node = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                target_name = node.target.id
                val_node = node.value
            if target_name == "VERSION" and isinstance(val_node, ast.Constant) and isinstance(val_node.value, str):
                new_version = val_node.value.strip()
                break
    except Exception:
        new_version = None

    if confirmed_version is not None and (new_version or "").lstrip("vV") != confirmed_version.lstrip("vV"):
        return False, "Версия Hub изменилась. Снова откройте описание релиза и подтвердите обновление."
    if not force and new_version and is_newer_version(VERSION, new_version):
        return False, f"Скачанная версия Hub ({new_version}) старее текущей ({VERSION})."

    dest = os.path.abspath(target_path or PATHS.hub_file)
    try:
        atomic_write_bytes(dest, resp.content)
    except OSError as exc:
        logger.exception("Failed writing Hub update: %s", exc)
        return False, "Ошибка записи файла обновления на диск."
    return True, "W1bbex HUB успешно обновлен!"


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

        stub_bytes: Optional[bytes] = None
        if stub_path_str and os.path.isfile(stub_path_str):
            try:
                with open(stub_path_str, "rb") as sf:
                    stub_bytes = sf.read()
            except OSError:
                stub_bytes = None

        abs_bin: Optional[str] = None
        candidate_stage: Optional[str] = None
        if bin_dir_str and os.path.exists(bin_dir_str) and _is_within_managed_plugins_dir(bin_dir_str):
            abs_bin = os.path.abspath(bin_dir_str)
            candidate_stage = os.path.join(
                os.path.dirname(abs_bin),
                f".del_{os.path.basename(abs_bin)}_{uuid.uuid4().hex[:8]}",
            )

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

        locked = False
        cleanup_failed = False
        delete_target = staged_bin_dir or (bin_dir if isinstance(bin_dir, str) and bin_dir and os.path.exists(bin_dir) else None)
        if delete_target:
            try:
                locked = queue_pending_deletion(delete_target)
                cleanup_failed = not locked and os.path.exists(delete_target)
            except OSError:
                logger.warning("Failed queuing deletion for %s after config update", delete_target, exc_info=True)
                cleanup_failed = True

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


def trigger_cardinal_restart(
    delay_seconds: float = 0.35,
    restart_fn: Optional[Callable[[], Any]] = None,
) -> threading.Timer:
    """Schedule Cardinal process restart slightly after HTTP/Telegram acknowledgement completes."""
    target_fn: Callable[[], Any]
    if restart_fn is None:
        try:
            from Utils.cardinal_tools import restart_program  # type: ignore[import-not-found]
            target_fn = restart_program
        except Exception:
            def _fallback_restart() -> Any:
                return os.execl(sys.executable, sys.executable, *sys.argv)

            target_fn = _fallback_restart
    else:
        target_fn = restart_fn

    def _run_restart() -> None:
        try:
            target_fn()
        except Exception:
            logger.exception("Failed restarting Cardinal")

    timer = threading.Timer(delay_seconds, _run_restart)
    timer.daemon = True
    timer.start()
    return timer
