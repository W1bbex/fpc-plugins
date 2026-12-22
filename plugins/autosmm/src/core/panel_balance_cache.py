"""Thread-safe in-memory cache accessors for SMM panel balance payloads."""

from __future__ import annotations

import time
from typing import Any

from .. import runtime as rt
from ..storage.storage import load_config

PANEL_BALANCE_CACHE_TTL_SECONDS = 43200  # 12 hours


def format_currency_symbol(currency: str) -> str:
    """Return display currency suffix for Telegram menus."""
    currency_upper = str(currency or "").upper()
    if currency_upper == "RUB":
        return "₽"
    return currency_upper or ""


def cache_services_dict_locked(ui: rt.UiCache | None = None) -> dict[str, dict[str, Any]]:
    """Return the mutable cached services map (caller must hold `panel_balance_cache_lock`)."""
    target_ui = ui if ui is not None else rt.UI
    services = target_ui.panel_balance_cache.get("services")
    if not isinstance(services, dict):
        services = {}
        target_ui.panel_balance_cache["services"] = services
    return services


def cache_inflight_dict_locked(ui: rt.UiCache | None = None) -> dict[str, dict[str, Any]]:
    """Return the mutable inflight refresh map (caller must hold `panel_balance_cache_lock`)."""
    target_ui = ui if ui is not None else rt.UI
    inflight = target_ui.panel_balance_cache.get("inflight")
    if not isinstance(inflight, dict):
        inflight = {}
        target_ui.panel_balance_cache["inflight"] = inflight
    return inflight


def compute_total_balance_text(
    services_cfg: dict[str, Any] | None,
    cached_services: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Compute human-readable combined balance summary across services from cached payloads."""
    source_services = cached_services if cached_services is not None else {}
    target_keys = list((services_cfg or {}).keys()) if services_cfg is not None else list(source_services.keys())
    if not target_keys:
        return "недоступно"

    totals_by_currency: dict[str, float] = {}
    failed_or_missing = 0

    for srv_key in target_keys:
        payload = source_services.get(str(srv_key))
        if not isinstance(payload, dict) or not payload.get("ok"):
            failed_or_missing += 1
            continue
        currency_value = str(payload.get("currency") or "RUB").upper().strip() or "RUB"
        totals_by_currency[currency_value] = (
            totals_by_currency.get(currency_value, 0.0) + float(payload.get("balance_value") or 0.0)
        )

    if not totals_by_currency:
        return "недоступно"
    if len(totals_by_currency) > 1:
        return "mixed currencies"
    if failed_or_missing > 0:
        return "частично недоступно"
    currency_value, total_value = next(iter(totals_by_currency.items()))
    return f"{float(total_value):.2f} {format_currency_symbol(currency_value)}".strip()


def invalidate_panel_balance_cache(
    service_number: int | None = None,
    *,
    services_cfg: dict[str, Any] | None = None,
    ui: rt.UiCache | None = None,
) -> None:
    """Invalidate cached panel balances and advance cache generation to drop stale async writes."""
    target_ui = ui if ui is not None else rt.UI
    if service_number is None:
        rt.invalidate_panel_balance_cache(ui=target_ui)
        return
    effective_services: dict[str, Any] | None = services_cfg
    if effective_services is None:
        raw_cfg = load_config()
        raw_services = raw_cfg.get("services") if isinstance(raw_cfg, dict) else None
        if isinstance(raw_services, dict) and raw_services:
            effective_services = raw_services
    with target_ui.panel_balance_cache_lock:
        cache = target_ui.panel_balance_cache
        cache["generation"] = int(cache.get("generation") or 0) + 1
        cache["timestamp"] = 0.0
        cache_inflight_dict_locked(target_ui).clear()
        services_map = cache_services_dict_locked(target_ui)
        services_map.pop(str(service_number), None)
        cache["text"] = "недоступно" if not services_map else compute_total_balance_text(
            effective_services, services_map
        )


def get_cached_total_balance_text(
    cfg: dict[str, Any] | None = None,
    *,
    ui: rt.UiCache | None = None,
) -> str:
    """Return the cached aggregate panel balance string in 0 ms without network I/O."""
    target_ui = ui if ui is not None else rt.UI
    services_cfg = (cfg or {}).get("services") if isinstance(cfg, dict) else None
    with target_ui.panel_balance_cache_lock:
        if services_cfg is not None and not services_cfg:
            return "недоступно"
        services_map = cache_services_dict_locked(target_ui)
        if services_cfg is not None and services_map:
            return compute_total_balance_text(services_cfg, services_map)
        return str(target_ui.panel_balance_cache.get("text") or "недоступно")


def is_panel_balance_cache_stale(
    *,
    service_number: int | None = None,
    max_age_seconds: int = PANEL_BALANCE_CACHE_TTL_SECONDS,
    now_ts: float | None = None,
    ui: rt.UiCache | None = None,
) -> bool:
    """Return True when target panel balance cache entry is missing or older than TTL."""
    target_ui = ui if ui is not None else rt.UI
    now_val = float(now_ts if now_ts is not None else time.time())
    ttl = max(0, int(max_age_seconds))
    with target_ui.panel_balance_cache_lock:
        if service_number is None:
            ts = float(target_ui.panel_balance_cache.get("timestamp") or 0.0)
            return ts <= 0.0 or (now_val - ts) >= ttl
        entry = cache_services_dict_locked(target_ui).get(str(service_number))
        if not isinstance(entry, dict):
            return True
        ts = float(entry.get("updated_at") or 0.0)
        return ts <= 0.0 or (now_val - ts) >= ttl
