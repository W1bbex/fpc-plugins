"""SHA-256 verification, Hub self-update validation/download, and Cardinal restart helpers."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import sys
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from .core import is_newer_version
from .hub_api import extract_json_error, safe_json
from .runtime import API_BASE, NO_PROXY, PATHS, VERSION, logger
from .runtime import UUID as HUB_UUID
from .storage import atomic_write_bytes

_MAX_HUB_DOWNLOAD_BYTES = 25 * 1024 * 1024
_MAX_HUB_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def validate_sha256(
    content: bytes,
    expected_sha: str | None,
    *,
    missing_msg: str,
    mismatch_msg: str,
) -> str | None:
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


def _extract_hub_top_level_assignments(tree: ast.Module) -> dict[str, str | None]:
    assigned: dict[str, str | None] = {}
    for node in tree.body:
        val: str | None = None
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
    return assigned


def validate_hub_source(raw_bytes: bytes, content_type: str = "") -> tuple[bool, str]:
    """Verify downloaded W1bbexHub.py payload is valid Python with Cardinal metadata."""
    try:
        source_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, "Полученный файл поврежден (некорректная кодировка UTF-8)."

    stripped = source_text.lstrip()
    if "application/json" in content_type.lower() or stripped.startswith("{"):
        err_msg = extract_json_error(stripped)
        if err_msg or "application/json" in content_type.lower():
            return False, err_msg or "Сервер вернул JSON вместо файла плагина."

    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        return False, f"Получен поврежденный Python-файл: {exc.msg}"

    assigned = _extract_hub_top_level_assignments(tree)
    if not {"VERSION", "UUID", "BIND_TO_PRE_INIT"}.issubset(assigned):
        return False, "Скачанный файл не содержит обязательных метаданных W1bbex Hub."
    version_val = assigned.get("VERSION")
    if not isinstance(version_val, str) or not version_val.strip():
        return False, "Скачанный файл не содержит корректную версию W1bbex Hub."
    if (assigned.get("UUID") or "").strip().lower() != HUB_UUID.strip().lower():
        return False, "UUID скачанного файла не совпадает с W1bbex Hub."
    return True, ""


def _extract_hub_version(raw_bytes: bytes) -> str | None:
    try:
        source_tree = ast.parse(raw_bytes.decode("utf-8", errors="replace"))
        assigned = _extract_hub_top_level_assignments(source_tree)
        return assigned.get("VERSION")
    except Exception:
        return None


def _backup_current_hub_file(dest: str) -> str | None:
    """Copy the current Hub file into storage/w1bbex/Hub/backups before replacing it."""
    if not os.path.isfile(dest):
        return None
    backup_dir = os.path.join(PATHS.hub_folder, "backups")
    backup_path = os.path.join(backup_dir, f"{os.path.basename(dest)}.bak")
    try:
        with open(dest, "rb") as fh:
            old_bytes = fh.read()
        atomic_write_bytes(backup_path, old_bytes)
        return backup_path
    except OSError as exc:
        logger.warning("Failed creating Hub backup copy at %s: %s", backup_path, exc)
        return None


def _read_stream_bounded(resp: Any, max_bytes: int) -> tuple[bytes | None, str | None]:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            return None, "Файл обновления Hub превышает допустимый размер."
        chunks.append(chunk)
    return b"".join(chunks), None


def _read_bounded_response_bytes(resp: Any, max_bytes: int) -> tuple[bytes | None, str | None]:
    headers = getattr(resp, "headers", None) or {}
    raw_len = headers.get("Content-Length") or headers.get("content-length")
    if isinstance(raw_len, str) and raw_len.strip().isascii() and raw_len.strip().isdigit():
        if int(raw_len.strip()) > max_bytes:
            return None, "Файл обновления Hub превышает допустимый размер."

    if isinstance(resp, requests.Response):
        return _read_stream_bounded(resp, max_bytes)
    raw_dict = getattr(resp, "__dict__", {})
    if callable(getattr(resp, "iter_content", None)) and ("iter_content" in raw_dict or not hasattr(resp, "content")):
        return _read_stream_bounded(resp, max_bytes)

    content = bytes(getattr(resp, "content", b""))
    if len(content) > max_bytes:
        return None, "Файл обновления Hub превышает допустимый размер."
    return content, None


def _close_response_quietly(resp: Any) -> None:
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            logger.debug("Failed closing HTTP response", exc_info=True)


def _fetch_hub_response_same_host(url: str) -> tuple[Any | None, str | None]:
    base = urlparse(url)
    base_host = (base.hostname or "").lower()
    current_url = url
    for _ in range(_MAX_HUB_REDIRECTS + 1):
        resp = requests.get(current_url, timeout=15, proxies=NO_PROXY, stream=True, allow_redirects=False)
        status = getattr(resp, "status_code", 200)
        if status not in _REDIRECT_STATUSES:
            return resp, None
        headers = getattr(resp, "headers", None) or {}
        location = headers.get("Location") or headers.get("location")
        _close_response_quietly(resp)
        if not isinstance(location, str) or not location.strip():
            return None, "Сервер вернул некорректное перенаправление."
        next_url = urljoin(current_url, location.strip())
        parsed = urlparse(next_url)
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != base_host:
            return None, "Загрузка отклонена: перенаправление на недоверенный адрес."
        current_url = next_url
    return None, "Слишком много перенаправлений при скачивании обновления Hub."


def download_and_update_hub(
    target_path: str | None = None,
    *,
    force: bool = False,
    confirmed_version: str | None = None,
    write_bytes_fn: Callable[[str, bytes], None] = atomic_write_bytes,
) -> tuple[bool, str]:
    """Download latest W1bbexHub.py, validate syntax/metadata, back up current file, and write atomically."""
    try:
        resp, redirect_err = _fetch_hub_response_same_host(f"{API_BASE}/download_client")
    except requests.RequestException as exc:
        logger.error("Hub self-update network error: %s", exc)
        return False, "Ошибка сети при скачивании обновления Hub."
    if redirect_err or resp is None:
        return False, redirect_err or "Ошибка скачивания обновления Hub."

    try:
        if resp.status_code != 200:
            err_json = safe_json(resp)
            err_msg = err_json.get("error") if err_json else f"HTTP {resp.status_code}"
            return False, f"Ошибка скачивания: {err_msg}"

        content, size_err = _read_bounded_response_bytes(resp, _MAX_HUB_DOWNLOAD_BYTES)
        if size_err or content is None:
            return False, size_err or "Ошибка чтения файла обновления Hub."
        headers = getattr(resp, "headers", None) or {}
    finally:
        _close_response_quietly(resp)

    expected_sha = headers.get("X-File-SHA256") or headers.get("X-SHA256")
    sha_error = validate_sha256(
        content,
        expected_sha,
        missing_msg="Сервер не передал корректную контрольную сумму (SHA-256) файла обновления Hub.",
        mismatch_msg="Контрольная сумма (SHA-256) файла обновления Hub не совпадает.",
    )
    if sha_error:
        return False, sha_error

    ok, reason = validate_hub_source(content, headers.get("Content-Type", ""))
    if not ok:
        return False, reason

    new_version = _extract_hub_version(content)
    if confirmed_version is not None and (new_version or "").strip().lstrip("vV") != confirmed_version.strip().lstrip("vV"):
        return False, "Версия Hub изменилась. Снова откройте описание релиза и подтвердите обновление."
    if not force and new_version and is_newer_version(VERSION, new_version):
        return False, f"Скачанная версия Hub ({new_version}) старее текущей ({VERSION})."

    dest = os.path.abspath(target_path or PATHS.hub_file)
    _backup_current_hub_file(dest)
    try:
        write_bytes_fn(dest, content)
    except OSError as exc:
        logger.exception("Failed writing Hub update: %s", exc)
        return False, "Ошибка записи файла обновления на диск."
    return True, "W1bbex HUB успешно обновлен!"


def trigger_cardinal_restart(
    delay_seconds: float = 0.35,
    restart_fn: Callable[[], Any] | None = None,
) -> threading.Timer:
    """Schedule Cardinal process restart slightly after HTTP/Telegram acknowledgement completes."""
    target_fn: Callable[[], Any]
    if restart_fn is None:
        try:
            from Utils.cardinal_tools import restart_program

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
