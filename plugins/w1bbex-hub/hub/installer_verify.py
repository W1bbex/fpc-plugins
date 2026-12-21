"""Download filename sanitization and SHA-256/metadata/version verification."""

from __future__ import annotations

import ast
from typing import Any

import requests

from .core import extract_py_source_metadata, sanitize_segment
from .installer_self_update import validate_sha256
from .runtime import SUPPORTED_PLUGIN_EXTENSIONS


def resolve_download_filename(plugin_name: str, raw_filename: str | None) -> str:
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


def verify_download_sha256(
    resp: requests.Response,
    plugin_info: dict[str, Any] | None,
) -> str | None:
    """Validate response SHA-256 against catalog metadata and payload bytes."""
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
    return validate_sha256(
        resp.content,
        header_sha or catalog_sha,
        missing_msg="Сервер не передал корректную контрольную сумму (SHA-256) файла сборки.",
        mismatch_msg="Контрольная сумма (SHA-256) загруженного файла не совпадает.",
    )


def parse_python_payload_meta(content: bytes, filename: str) -> tuple[str | None, dict[str, Any]]:
    """Parse Python plugin payload syntax and extract top-level metadata constants."""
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


def _verify_download_uuid(
    resp: requests.Response,
    catalog_uuid: str,
    actual_uuid: str,
    *,
    is_python: bool,
) -> str | None:
    header_uuid = str(resp.headers.get("X-Plugin-UUID") or resp.headers.get("X-UUID") or "").strip()
    if catalog_uuid:
        if header_uuid and header_uuid.lower() != catalog_uuid.lower():
            return "UUID в заголовках загрузки не совпадает с записью каталога."
        if actual_uuid and actual_uuid.lower() != catalog_uuid.lower():
            return "UUID загруженного плагина не совпадает с записью каталога."
        if is_python and not actual_uuid:
            return "Загруженный .py файл не содержит обязательную константу UUID."
    elif header_uuid and actual_uuid and header_uuid.lower() != actual_uuid.lower():
        return "UUID в Python-бандле расходится с заголовками загрузки."
    return None


def verify_download_uuid_and_version(
    resp: requests.Response,
    plugin_info: dict[str, Any] | None,
    extracted_meta: dict[str, Any],
    *,
    filename: str = "",
) -> str | None:
    """Ensure downloaded UUID and version match catalog and response headers."""
    is_python = filename.lower().endswith(".py")
    catalog_uuid = str((plugin_info or {}).get("uuid") or "").strip()
    actual_uuid = str(extracted_meta.get("uuid") or "").strip()
    uuid_err = _verify_download_uuid(resp, catalog_uuid, actual_uuid, is_python=is_python)
    if uuid_err:
        return uuid_err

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


def verify_downloaded_content(
    resp: requests.Response,
    filename: str,
    plugin_info: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any]]:
    """Validate SHA-256, catalog consistency, and Python metadata for a downloaded payload."""
    sha_err = verify_download_sha256(resp, plugin_info)
    if sha_err:
        return sha_err, {}

    parse_err, extracted_meta = parse_python_payload_meta(resp.content, filename)
    if parse_err:
        return parse_err, {}

    meta_err = verify_download_uuid_and_version(resp, plugin_info, extracted_meta, filename=filename)
    if meta_err:
        return meta_err, {}
    return None, extracted_meta
