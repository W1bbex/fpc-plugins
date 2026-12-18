"""SHA-256 verification, Hub self-update validation/download, and Cardinal restart helpers."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import sys
import threading
from typing import Any, Callable, Optional

import requests

from .core import is_newer_version
from .hub_api import _extract_json_error, safe_json
from .runtime import API_BASE, NO_PROXY, PATHS, VERSION, logger
from .runtime import UUID as HUB_UUID
from .storage import atomic_write_bytes


def validate_sha256(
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


def _extract_hub_top_level_assignments(tree: ast.Module) -> dict[str, Optional[str]]:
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
    return assigned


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

    assigned = _extract_hub_top_level_assignments(tree)
    if not {"VERSION", "UUID", "BIND_TO_PRE_INIT"}.issubset(assigned):
        return False, "Скачанный файл не содержит обязательных метаданных W1bbex Hub."
    if (assigned.get("UUID") or "").strip().lower() != HUB_UUID.strip().lower():
        return False, "UUID скачанного файла не совпадает с W1bbex Hub."
    return True, ""


def _extract_hub_version(raw_bytes: bytes) -> Optional[str]:
    try:
        source_tree = ast.parse(raw_bytes.decode("utf-8", errors="replace"))
        assigned = _extract_hub_top_level_assignments(source_tree)
        return assigned.get("VERSION")
    except Exception:
        return None


def download_and_update_hub(
    target_path: Optional[str] = None,
    *,
    force: bool = False,
    confirmed_version: Optional[str] = None,
    write_bytes_fn: Callable[[str, bytes], None] = atomic_write_bytes,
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
    sha_error = validate_sha256(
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

    new_version = _extract_hub_version(resp.content)
    if confirmed_version is not None and (new_version or "").lstrip("vV") != confirmed_version.lstrip("vV"):
        return False, "Версия Hub изменилась. Снова откройте описание релиза и подтвердите обновление."
    if not force and new_version and is_newer_version(VERSION, new_version):
        return False, f"Скачанная версия Hub ({new_version}) старее текущей ({VERSION})."

    dest = os.path.abspath(target_path or PATHS.hub_file)
    try:
        write_bytes_fn(dest, resp.content)
    except OSError as exc:
        logger.exception("Failed writing Hub update: %s", exc)
        return False, "Ошибка записи файла обновления на диск."
    return True, "W1bbex HUB успешно обновлен!"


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
