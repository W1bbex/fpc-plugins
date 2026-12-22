"""Normalization, migration, and persistence for allowed buyer link domains."""

from __future__ import annotations

import os
from typing import Any

from .. import runtime as rt
from ..models import is_plausible_allowed_domain, normalize_allowed_domain
from . import db_state
from .config_storage import CONFIG_LOCK, load_json_with_status, safe_write_json
from .defaults import DEFAULT_VALID_LINKS, LEGACY_DEFAULT_VALID_LINKS

VALID_LINKS_MIGRATION_STATE_KEY = "valid_links_defaults_migrated"


def _normalize_valid_links_list(links: Any, include_defaults: bool = False) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()

    def add_domain(domain_value: Any) -> None:
        domain = normalize_allowed_domain(domain_value)
        if not domain or domain in seen or not is_plausible_allowed_domain(domain):
            return
        seen.add(domain)
        normalized.append(domain)

    if isinstance(links, list):
        for item in links:
            add_domain(item)
    elif isinstance(links, str):
        add_domain(links)

    if include_defaults:
        for item in DEFAULT_VALID_LINKS:
            add_domain(item)

    return normalized


def _valid_links_defaults_migrated(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    return bool(db_state.load_state(db_path=db_path, paths=paths).get(VALID_LINKS_MIGRATION_STATE_KEY, False))


def _set_valid_links_defaults_migrated(
    *,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> None:
    if _valid_links_defaults_migrated(db_path=db_path, paths=paths):
        return
    db_state.update_state_fields(db_path=db_path, paths=paths, **{VALID_LINKS_MIGRATION_STATE_KEY: True})


def _looks_like_legacy_default_whitelist(links: list[str]) -> bool:
    if not links:
        return False
    normalized = set(_normalize_valid_links_list(links, include_defaults=False))
    legacy = set(_normalize_valid_links_list(LEGACY_DEFAULT_VALID_LINKS, include_defaults=False))
    defaults = set(_normalize_valid_links_list(DEFAULT_VALID_LINKS, include_defaults=False))
    if normalized == legacy:
        return True
    if legacy.issubset(normalized) and not defaults.issubset(normalized) and len(normalized - legacy) <= 5:
        return True
    return False


def load_valid_links(
    *,
    valid_links_path: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[str]:
    """Load trusted domains without forcing deleted defaults back into the user's list."""
    target_paths = paths if paths is not None else rt.PATHS
    links_file = valid_links_path if valid_links_path is not None else target_paths.valid_links_path
    with CONFIG_LOCK:
        if not os.path.exists(links_file):
            links = _normalize_valid_links_list(DEFAULT_VALID_LINKS, include_defaults=False)
            if save_valid_links(links, valid_links_path=links_file):
                _set_valid_links_defaults_migrated(db_path=db_path, paths=target_paths)
            return links

        raw_links, read_ok = load_json_with_status(links_file, [])
        if not read_ok:
            return []
        links = _normalize_valid_links_list(raw_links, include_defaults=False)
        raw_needs_normalization = not isinstance(raw_links, list) or raw_links != links

        if not _valid_links_defaults_migrated(db_path=db_path, paths=target_paths):
            saved_ok = True
            if _looks_like_legacy_default_whitelist(links):
                links = _normalize_valid_links_list(links + DEFAULT_VALID_LINKS, include_defaults=False)
                saved_ok = save_valid_links(links, valid_links_path=links_file)
            elif raw_needs_normalization:
                saved_ok = save_valid_links(links, valid_links_path=links_file)
            if saved_ok:
                _set_valid_links_defaults_migrated(db_path=db_path, paths=target_paths)
            return links

        if raw_needs_normalization:
            save_valid_links(links, valid_links_path=links_file)
        return links


def save_valid_links(
    links: list[str],
    *,
    valid_links_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> bool:
    """Persist normalized allowed-link whitelist to valid_link.json."""
    target_paths = paths if paths is not None else rt.PATHS
    links_file = valid_links_path if valid_links_path is not None else target_paths.valid_links_path
    normalized_links = _normalize_valid_links_list(links, include_defaults=False)
    with CONFIG_LOCK:
        return safe_write_json(links_file, normalized_links)


def reset_valid_links_to_defaults(
    *,
    valid_links_path: str | None = None,
    db_path: str | None = None,
    paths: rt.AutoSMMPaths | None = None,
) -> list[str]:
    """Reset the domain whitelist to built-in defaults and mark migration complete."""
    target_paths = paths if paths is not None else rt.PATHS
    links_file = valid_links_path if valid_links_path is not None else target_paths.valid_links_path
    links = _normalize_valid_links_list(DEFAULT_VALID_LINKS, include_defaults=False)
    with CONFIG_LOCK:
        if save_valid_links(links, valid_links_path=links_file):
            _set_valid_links_defaults_migrated(db_path=db_path, paths=target_paths)
            return links
    return []
