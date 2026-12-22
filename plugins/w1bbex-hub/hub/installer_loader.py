"""Loader stub generation, path ownership verification, stub removal, and legacy archival."""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .core import (
    LOADER_PLUGIN_ID_PREFIX,
    extract_loader_owner_id,
    is_valid_plugin_id,
    iter_matching_legacy_files,
    plugin_storage_key,
    sanitize_segment,
)
from .runtime import CREDITS, LOADER_HEADER, PATHS, logger
from .storage import atomic_write_bytes, load_data


def remove_hub_stub(stub_path: str | None) -> tuple[bool, str | None]:
    """Safely verify and delete a Hub-generated loader stub."""
    if not stub_path or not os.path.exists(stub_path):
        return True, None
    try:
        with open(stub_path, encoding="utf-8") as f:
            first_line = f.readline()
    except OSError as exc:
        logger.error("Failed reading stub %s: %s", stub_path, exc)
        return False, "Ошибка чтения файла лоадера."

    if LOADER_HEADER not in first_line:
        logger.warning("Refusing to remove %s: not a W1bbex Hub loader", stub_path)
        return False, "Файл не является лоадером хаба."
    try:
        os.remove(stub_path)
        return True, None
    except OSError as exc:
        logger.error("Failed removing stub %s: %s", stub_path, exc)
        return False, "Не удалось удалить файл лоадера."


def clean_old_plugin(
    plugin_name: str,
    new_stub_path: str | None = None,
    old_stub_path: str | None = None,
    *,
    remove_stub_fn: Callable[[str | None], tuple[bool, str | None]] = remove_hub_stub,
) -> tuple[bool, str | None]:
    """Remove old stub file when a plugin's stub path changes during an update."""
    if old_stub_path is None:
        installed = load_data().get("installed")
        entry = installed.get(plugin_name) if isinstance(installed, dict) else None
        old_stub_path = entry.get("stub_path") if isinstance(entry, dict) else None
    if old_stub_path and (
        new_stub_path is None
        or os.path.normcase(os.path.abspath(old_stub_path)) != os.path.normcase(os.path.abspath(new_stub_path))
    ):
        return remove_stub_fn(old_stub_path)
    return True, None


class LegacyMigrationError(RuntimeError):
    """Raised when moving legacy plugin files into archive fails partway through."""


def _restore_archived_files(archived: list[tuple[str, str]]) -> None:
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


def archive_legacy_plugins(
    target_uuid: str | None,
    expected_credits: str | None = "@w1bbex",
    exclude_paths: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Move manual or legacy @w1bbex plugins matching target_uuid into plugins/w1bbex/archive/."""
    matches = iter_matching_legacy_files(target_uuid, expected_credits, exclude_paths)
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
            _restore_archived_files(archived)
            raise LegacyMigrationError(
                f"Не удалось перенести старую копию плагина {filename} в архив."
            ) from exc
    return archived


class LoaderOwnershipError(RuntimeError):
    """Raised when target install paths belong to another or non-Hub plugin."""


def ensure_loader_file_owned(plugin_name: str, loader_path: str) -> None:
    """Refuse overwriting an existing loader file unless owned by Hub for the same plugin."""
    if not os.path.exists(loader_path):
        return
    if not os.path.isfile(loader_path):
        raise LoaderOwnershipError(
            f"Целевой путь лоадера {os.path.basename(loader_path)} не является файлом."
        )
    is_hub, owner_id = extract_loader_owner_id(loader_path)
    if not is_hub:
        raise LoaderOwnershipError(
            f"Файл {os.path.basename(loader_path)} уже существует и не управляется W1bbex Hub."
        )
    if owner_id is not None and owner_id != plugin_name:
        raise LoaderOwnershipError(
            f"Лоадер {os.path.basename(loader_path)} уже занят другим плагином ({owner_id})."
        )


def ensure_install_paths_owned(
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
                    raise LoaderOwnershipError(
                        f"Путь лоадера {os.path.basename(expected_loader_path)} занят плагином '{other_id}'."
                    )
            other_dir = other_entry.get("bin_dir")
            if isinstance(other_dir, str) and other_dir:
                if os.path.normcase(os.path.abspath(other_dir)) == norm_dir:
                    raise LoaderOwnershipError(
                        f"Каталог {os.path.basename(plugin_dir)} занят плагином '{other_id}'."
                    )
    ensure_loader_file_owned(plugin_name, expected_loader_path)


def _validate_loader_plugin_name(plugin_name: Any) -> str:
    """Reject non-string or multiline plugin IDs before embedding into a loader header comment."""
    if not isinstance(plugin_name, str) or not is_valid_plugin_id(plugin_name):
        raise ValueError(f"Некорректный идентификатор плагина для лоадера: {plugin_name!r}")
    return plugin_name


def _render_loader_body(
    plugin_name: str,
    safe_folder: str,
    safe_target: str,
    mod_symbol: str,
) -> str:
    """Render dynamic binary lookup and module loading section of a Hub loader stub."""
    safe_plugin_id = _validate_loader_plugin_name(plugin_name)
    return (
        f"{LOADER_HEADER}\n"
        f"{LOADER_PLUGIN_ID_PREFIX} {safe_plugin_id}\n"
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
        "                if fname.lower().endswith(_exts):\n"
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
    )


def _render_loader_exports(
    api_name: str,
    api_version: str,
    api_desc: str,
    clean_expected_uuid: str | None,
    fallback_uuid: str,
) -> str:
    """Render Cardinal plugin metadata exports for a Hub loader stub."""
    return (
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
    *,
    write_bytes_fn: Callable[[str, bytes], None] = atomic_write_bytes,
) -> str:
    """Generate and atomically write the Cardinal loader stub for a plugin binary."""
    del plugin_label
    safe_plugin_name = _validate_loader_plugin_name(plugin_name)
    storage_key = plugin_storage_key(safe_plugin_name)
    effective_stem = sanitize_segment(loader_stem or f"w1bbex_{storage_key}", "plugin")
    safe_folder = sanitize_segment(folder_name, "plugin_build")
    safe_target = os.path.basename(target_filename) if target_filename else ""
    loader_path = os.path.join(PATHS.plugins_dir, f"{effective_stem}.py")
    ensure_loader_file_owned(safe_plugin_name, loader_path)
    mod_symbol = f"w1bbex_plugin_{storage_key}"
    clean_expected_uuid = str(expected_uuid or "").strip() or None
    fallback_uuid = str(
        uuid.UUID(
            bytes=hashlib.sha256(f"w1bbex:{safe_plugin_name}".encode()).digest()[:16],
            version=4,
        )
    )
    loader_code = (
        _render_loader_body(safe_plugin_name, safe_folder, safe_target, mod_symbol)
        + _render_loader_exports(api_name, api_version, api_desc, clean_expected_uuid, fallback_uuid)
    )
    write_bytes_fn(loader_path, loader_code.encode("utf-8"))
    return loader_path
