"""FX cache persistence and manual override helpers for AutoSMM."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..models import optional_decimal
from ..storage.storage import STATE_LOCK, load_autosmm_state, update_state_fields
from .fx_providers import normalize_currency_code

logger = logging.getLogger("FPC.autosmm")

FX_STATE_KEY = "fx_rates_cache_v1"


@dataclass(frozen=True, slots=True)
class FxRateQuote:
    """Resolved FX quote to RUB along with freshness metadata."""

    rate: Decimal
    is_stale: bool = False
    fetched_at: float | None = None
    source: str = ""


class InFlightRefresh:
    """Singleflight coordination token for a concurrent FX rate refresh."""

    def __init__(self, generation: int) -> None:
        self.generation = generation
        self.done = threading.Event()
        self.rates: dict[str, Decimal] | None = None
        self.fetched_at: float | None = None
        self.source: str = ""


def load_persisted_fx_cache() -> dict[str, Any]:
    """Read persisted FX rate cache snapshot from kv_state."""
    try:
        state = load_autosmm_state()
        entry = state.get(FX_STATE_KEY)
        if isinstance(entry, dict) and isinstance(entry.get("rates"), dict):
            return entry
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.debug(f"Failed reading FX rate cache from kv_state: {exc}")
    return {}


def save_persisted_fx_cache(
    fetched_at: float,
    source: str,
    rates: Mapping[str, Decimal],
    *,
    db_path: str | None = None,
) -> None:
    """Persist validated FX rates snapshot into kv_state."""
    serialized_rates: dict[str, str] = {}
    for code, rate_val in rates.items():
        parsed = optional_decimal(rate_val)
        if parsed is not None and parsed > 0:
            serialized_rates[str(code)] = str(parsed)
    payload: dict[str, Any] = {
        "fetched_at": float(fetched_at),
        "source": str(source),
        "rates": serialized_rates,
    }
    updates: dict[str, Any] = {FX_STATE_KEY: payload}
    try:
        with STATE_LOCK:
            update_state_fields(db_path=db_path, **updates)
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.debug(f"Failed saving FX rate cache to kv_state: {exc}")


def parse_persisted_rates(raw_rates_obj: Any) -> dict[str, Decimal]:
    """Parse persisted rate strings into positive Decimal values with RUB=1."""
    raw_disk_rates: dict[str, Any] = raw_rates_obj if isinstance(raw_rates_obj, dict) else {}
    parsed_rates: dict[str, Decimal] = {}
    for code, raw_val in raw_disk_rates.items():
        parsed = optional_decimal(raw_val)
        if parsed is not None and parsed > 0:
            parsed_rates[normalize_currency_code(code)] = parsed
    parsed_rates["RUB"] = Decimal("1")
    return parsed_rates


def load_manual_overrides(config_loader: Callable[[], Mapping[str, Any]]) -> dict[str, Decimal]:
    """Load positive manual fx_rates overrides from plugin configuration."""
    try:
        cfg = config_loader() or {}
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"Failed reading fx_rates from config: {exc}")
        return {}
    fx_map = cfg.get("fx_rates") if isinstance(cfg, Mapping) else None
    if not isinstance(fx_map, Mapping):
        return {}
    overrides: dict[str, Decimal] = {}
    for raw_key, raw_val in fx_map.items():
        parsed = optional_decimal(raw_val)
        if parsed is not None and parsed > 0:
            overrides[normalize_currency_code(raw_key)] = parsed
    return overrides
