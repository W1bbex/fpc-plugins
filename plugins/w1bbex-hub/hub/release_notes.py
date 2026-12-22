"""Read bounded release metadata from the same artifact offered for download."""

from __future__ import annotations

import ast
import threading
import time
from typing import Any

import requests

from .runtime import API_BASE, NO_PROXY, logger

_RELEASE_CACHE_LOCK = threading.Lock()
_CACHED_RELEASE: dict[str, Any] = {"version": None, "notes": None, "ts": 0.0}
_CACHE_TTL: float = 300.0


def clear_release_notes_cache() -> None:
    """Clear in-memory cached release metadata."""
    with _RELEASE_CACHE_LOCK:
        _CACHED_RELEASE["version"] = None
        _CACHED_RELEASE["notes"] = None
        _CACHED_RELEASE["ts"] = 0.0


def _parse_release_module(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except SyntaxError as exc:
        if exc.lineno and exc.lineno > 1:
            try:
                return ast.parse("\n".join(text.splitlines()[: exc.lineno - 1]))
            except SyntaxError:
                return None
        return None


def _parse_release_fields(prefix: bytes) -> dict[str, str]:
    """Extract VERSION and RELEASE_NOTES string constants from a bundle prefix via AST."""
    tree = _parse_release_module(prefix.decode("utf-8", errors="replace"))
    if tree is None:
        return {}
    fields: dict[str, str] = {}
    for node in tree.body:
        val_node = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        if not isinstance(val_node, ast.Constant) or not isinstance(val_node.value, str):
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in ("VERSION", "RELEASE_NOTES"):
                    fields[target.id] = val_node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in ("VERSION", "RELEASE_NOTES"):
                fields[node.target.id] = val_node.value
    return fields


def fetch_release_notes(force_refresh: bool = False) -> tuple[str | None, str | None]:
    now = time.monotonic()
    if not force_refresh:
        with _RELEASE_CACHE_LOCK:
            if _CACHED_RELEASE["version"] is not None and (now - _CACHED_RELEASE["ts"]) < _CACHE_TTL:
                return _CACHED_RELEASE["version"], _CACHED_RELEASE["notes"]

    try:
        with requests.get(f"{API_BASE}/download_client", stream=True, timeout=5, proxies=NO_PROXY) as response:
            response.raise_for_status()
            prefix = b""
            for chunk in response.iter_content(chunk_size=1024):
                prefix += chunk
                if len(prefix) >= 16384 or (b"\nRELEASE_NOTES = " in prefix and b"\nDESCRIPTION = " in prefix):
                    break
        fields = _parse_release_fields(prefix)
        ver = fields.get("VERSION")
        notes = fields.get("RELEASE_NOTES")
        if ver:
            with _RELEASE_CACHE_LOCK:
                _CACHED_RELEASE["version"] = ver
                _CACHED_RELEASE["notes"] = notes
                _CACHED_RELEASE["ts"] = now
        return ver, notes
    except (requests.RequestException, OSError) as exc:
        logger.warning("Could not fetch Hub release notes: %s", exc)
        return None, None
