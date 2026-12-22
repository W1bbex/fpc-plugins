"""Core plugin inspection, version comparison, legacy discovery, and update evaluation."""

from __future__ import annotations

import ast
import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .runtime import LOADER_HEADER, PATHS, logger

LOADER_PLUGIN_ID_PREFIX = "# W1BBEX_HUB_PLUGIN_ID:"
PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_valid_plugin_id(value: Any) -> bool:
    """Return True only for single-line allowlisted string plugin identifiers."""
    return isinstance(value, str) and bool(PLUGIN_ID_RE.fullmatch(value))


def mask_key(key: Any) -> str:
    """Mask license keys consistently without exposing short keys in plaintext."""
    value = str(key or "")
    return f"{value[:4]}…{value[-4:]}" if len(value) > 10 else "•" * max(4, len(value))


_WIN_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{idx}" for idx in range(1, 10)),
        *(f"LPT{idx}" for idx in range(1, 10)),
    }
)


def _clean_segment(raw: Any) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw or "").strip()).strip("._")


def _escape_reserved_name(segment: str) -> str:
    stem = segment.split(".", 1)[0].upper()
    return f"_{segment}" if stem in _WIN_RESERVED_NAMES else segment


def sanitize_segment(raw: Any, fallback: str) -> str:
    """Sanitize a filename or directory component against path traversal and Windows device names."""
    cleaned = _clean_segment(raw)
    if cleaned and cleaned not in (".", ".."):
        return _escape_reserved_name(cleaned)
    safe_fallback = _clean_segment(fallback)
    if safe_fallback and safe_fallback not in (".", ".."):
        return _escape_reserved_name(safe_fallback)
    return "item"


def plugin_storage_key(plugin_id: str) -> str:
    """Derive a collision-resistant filesystem identifier strictly from plugin ID."""
    raw = str(plugin_id or "").strip()
    safe = sanitize_segment(raw, "plugin")
    if not raw or safe != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"{safe}_{digest}"
    return safe


def extract_loader_owner_id(file_path: str) -> tuple[bool, str | None]:
    """Inspect a loader file header for W1bbex Hub ownership and optional plugin ID tag."""
    try:
        with open(file_path, encoding="utf-8", errors="ignore") as f:
            lines = [f.readline() for _ in range(5)]
    except OSError:
        return False, None
    first_line = lines[0] if lines else ""
    is_hub = LOADER_HEADER in first_line
    owner_id: str | None = None
    for line in lines[1:]:
        if line.startswith(LOADER_PLUGIN_ID_PREFIX):
            owner_id = line[len(LOADER_PLUGIN_ID_PREFIX) :].strip() or None
            break
    return is_hub, owner_id


def plugin_label_from_info(plugin_id: str, plugin_info: dict[str, Any] | None) -> str:
    """Derive a human display stub label from catalog metadata or plugin ID."""
    raw_name = str((plugin_info.get("name") if plugin_info else None) or "").split(" ")[0]
    return sanitize_segment(raw_name, sanitize_segment(plugin_id, "plugin").capitalize())


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if latest is strictly greater than current."""
    norm_latest = str(latest or "0").strip().lstrip("vV")
    norm_current = str(current or "0").strip().lstrip("vV")
    if norm_latest == norm_current:
        return False

    try:
        from packaging.version import InvalidVersion
        from packaging.version import parse as parse_version
    except ImportError:
        InvalidVersion = None  # type: ignore[assignment,misc]
        parse_version = None  # type: ignore[assignment]

    if parse_version is not None:
        try:
            return parse_version(norm_latest) > parse_version(norm_current)
        except InvalidVersion:
            logger.debug("Falling back to semver key for %r vs %r", norm_latest, norm_current)

    pre_ranks = {"dev": -4, "a": -3, "alpha": -3, "b": -2, "beta": -2, "rc": -1, "c": -1}
    semver_re = re.compile(
        r"^([0-9]+(?:\.[0-9]+)*)(?:[._-]?(dev|alpha|beta|rc|a|b|c)[._-]?([0-9]*))?$",
        re.IGNORECASE,
    )

    def _key(ver: str) -> tuple[Any, ...]:
        m = semver_re.match(ver)
        if m:
            raw_nums = [int(part) for part in m.group(1).split(".")]
            while len(raw_nums) > 1 and raw_nums[-1] == 0:
                raw_nums.pop()
            nums = tuple(raw_nums)
            tag = (m.group(2) or "").lower()
            if not tag:
                return (1, nums, 0, 0)
            return (1, nums, pre_ranks[tag], int(m.group(3) or 0))
        tokens = [
            (0, int(tok)) if tok.isdigit() else (-1, tok.lower())
            for tok in re.split(r"[._-]+", ver)
            if tok
        ]
        return (0, tuple(tokens))

    return _key(norm_latest) > _key(norm_current)


def extract_py_source_metadata(source: str, filename: str = "<memory>") -> dict[str, Any]:
    """Safely inspect top-level plugin constants (UUID, CREDITS, VERSION, NAME) from source text."""
    info: dict[str, Any] = {
        "uuid": None,
        "credits": None,
        "version": None,
        "name": None,
        "is_hub_loader": False,
    }
    first_line = source.splitlines()[0] if source else ""
    info["is_hub_loader"] = LOADER_HEADER in first_line

    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return info

    for node in tree.body:
        target_name: str | None = None
        val_node: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            val_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            val_node = node.value

        if target_name in ("UUID", "CREDITS", "VERSION", "NAME") and val_node is not None:
            if isinstance(val_node, ast.Constant) and isinstance(val_node.value, str):
                info[target_name.lower()] = val_node.value.strip()
    return info


def extract_py_plugin_metadata(file_path: str) -> dict[str, Any]:
    """Safely inspect top-level plugin constants (UUID, CREDITS, VERSION, NAME) via AST."""
    try:
        with open(file_path, encoding="utf-8", errors="ignore") as f:
            source = f.read()
    except OSError as exc:
        logger.debug("Skipping unreadable plugin file %s: %s", file_path, exc)
        return {
            "uuid": None,
            "credits": None,
            "version": None,
            "name": None,
            "is_hub_loader": False,
        }
    return extract_py_source_metadata(source, filename=file_path)


def _matches_creator(file_credits: str | None, expected_credits: str | None) -> bool:
    if not file_credits or not expected_credits:
        return False
    exp = expected_credits.strip().lower().lstrip("@")
    fc = file_credits.strip().lower().lstrip("@")
    return bool(exp and (exp in fc or fc in exp))


def scan_legacy_plugin_files() -> list[tuple[str, str, dict[str, Any]]]:
    """Scan non-loader .py plugin files and extract metadata once per batch."""
    plugins_dir = PATHS.plugins_dir
    if not os.path.isdir(plugins_dir):
        return []
    with os.scandir(plugins_dir) as it:
        entries = sorted(
            (e for e in it if e.is_file() and e.name.lower().endswith(".py")),
            key=lambda e: e.name,
        )
    scanned: list[tuple[str, str, dict[str, Any]]] = []
    for entry in entries:
        meta = extract_py_plugin_metadata(entry.path)
        if meta.get("is_hub_loader"):
            continue
        scanned.append((entry.name, entry.path, meta))
    return scanned


def iter_matching_legacy_files(
    target_uuid: str | None,
    expected_credits: str | None = "@w1bbex",
    exclude_paths: list[str] | None = None,
    legacy_entries: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return non-loader .py entries in plugins_dir matching target_uuid and expected_credits."""
    norm_uuid = str(target_uuid or "").strip().lower()
    if not norm_uuid:
        return []

    excluded = {os.path.normcase(os.path.abspath(PATHS.hub_file))}
    for path in exclude_paths or ():
        if path:
            excluded.add(os.path.normcase(os.path.abspath(path)))

    candidates = legacy_entries if legacy_entries is not None else scan_legacy_plugin_files()
    matches: list[tuple[str, str, dict[str, Any]]] = []
    for filename, file_path, meta in candidates:
        if os.path.normcase(os.path.abspath(file_path)) in excluded:
            continue
        if str(meta.get("uuid") or "").strip().lower() != norm_uuid:
            continue
        if expected_credits and not _matches_creator(meta.get("credits"), expected_credits):
            continue
        matches.append((filename, file_path, meta))
    return matches


def find_manual_plugin_files(
    target_uuid: str | None,
    expected_credits: str | None = "@w1bbex",
    exclude_paths: list[str] | None = None,
    legacy_entries: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> list[dict[str, str]]:
    """List manual or legacy plugin files in plugins/ matching UUID and creator."""
    return [
        {
            "filename": filename,
            "path": file_path,
            "version": str(meta.get("version") or ""),
            "name": str(meta.get("name") or ""),
        }
        for filename, file_path, meta in iter_matching_legacy_files(
            target_uuid, expected_credits, exclude_paths, legacy_entries=legacy_entries
        )
    ]


@dataclass(slots=True, frozen=True)
class PluginUpdateDTO:
    """Strongly-typed data transfer object for plugin and Hub release notifications."""

    id: str
    name: str
    latest: str
    curr_ver: str | None = None
    urgency: str = "medium"
    changelog: str = "Без описания"
    update_key: str | None = None
    target: str = "plugin"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PluginUpdateDTO:
        return cls(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or ""),
            latest=str(raw.get("latest") or ""),
            curr_ver=str(raw.get("curr_ver")) if raw.get("curr_ver") is not None else None,
            urgency=str(raw.get("urgency") or "medium"),
            changelog=str(raw.get("changelog") or "Без описания"),
            update_key=str(raw.get("update_key")) if raw.get("update_key") is not None else None,
            target=str(raw.get("target") or "plugin"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "latest": self.latest,
            "curr_ver": self.curr_ver,
            "urgency": self.urgency,
            "changelog": self.changelog,
            "update_key": self.update_key,
            "target": self.target,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as ex:
            raise KeyError(key) from ex

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


def collect_pending_updates(data: dict[str, Any], plugins: list[dict[str, Any]], now: float) -> list[PluginUpdateDTO]:
    """Compute installed plugin updates that are eligible for notification."""
    raw_installed = data.get("installed")
    installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
    raw_notified = data.get("notified_updates")
    notified: dict[str, Any] = raw_notified if isinstance(raw_notified, dict) else {}
    pending: list[PluginUpdateDTO] = []

    for p in plugins:
        pid = p.get("id", "")
        entry = installed.get(pid)
        if not isinstance(entry, dict) or not p.get("notify_users", True):
            continue
        curr_ver = str(entry.get("version", "v1.0"))
        latest = str(p.get("latest_version", "v1.0"))
        if not is_newer_version(latest, curr_ver):
            continue

        update_key = f"{pid}_{latest}"
        remind_at = notified.get(update_key) if notified.get(update_key) is not None else notified.get(pid)
        if remind_at == -1 or (isinstance(remind_at, (int, float)) and now < remind_at):
            continue

        pending.append(
            PluginUpdateDTO(
                id=pid,
                name=str(p.get("name", pid)),
                latest=latest,
                curr_ver=curr_ver,
                urgency=str(p.get("urgency", "medium")),
                changelog=str(p.get("changelog") or "Без описания"),
                update_key=update_key,
                target="plugin",
            )
        )
    return pending
