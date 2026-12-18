"""Stateful FX rate caching, staleness tracking, singleflight refresh, and SQLite persistence."""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

import requests

from .. import runtime as rt
from ..models import optional_decimal, safe_float
from ..storage.storage import STATE_LOCK, _load_autosmm_state, load_config, update_state_fields
from .fx_providers import (
    DEFAULT_FX_PROVIDERS,
    FxProvider,
    fetch_rates_from_providers,
    normalize_currency_code,
)

logger = logging.getLogger("FPC.autosmm")

FX_STATE_KEY = "fx_rates_cache_v1"
DEFAULT_FX_CACHE_TTL_SECONDS = 12 * 3600
DEFAULT_FX_MAX_STALE_SECONDS = 7 * 24 * 3600
FX_REFRESH_WAIT_TIMEOUT_SECONDS = 5.0
FX_NEGATIVE_CACHE_TTL_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class FxRateQuote:
    """Resolved FX quote to RUB along with freshness metadata."""

    rate: Decimal
    is_stale: bool = False
    fetched_at: Optional[float] = None
    source: str = ""


class _InFlightRefresh:
    """Singleflight coordination token for a concurrent FX rate refresh."""

    def __init__(self, generation: int) -> None:
        self.generation = generation
        self.done = threading.Event()
        self.rates: Optional[Dict[str, Decimal]] = None
        self.fetched_at: Optional[float] = None
        self.source: str = ""


def _load_persisted_fx_cache() -> Dict[str, Any]:
    try:
        state = _load_autosmm_state()
        entry = state.get(FX_STATE_KEY)
        if isinstance(entry, dict) and isinstance(entry.get("rates"), dict):
            return entry
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.debug(f"Не удалось прочитать кэш курсов из kv_state: {exc}")
    return {}


def _save_persisted_fx_cache(
    fetched_at: float,
    source: str,
    rates: Mapping[str, Decimal],
    *,
    db_path: Optional[str] = None,
) -> None:
    serialized_rates: Dict[str, str] = {}
    for code, rate_val in rates.items():
        parsed = optional_decimal(rate_val)
        if parsed is not None and parsed > 0:
            serialized_rates[str(code)] = str(parsed)
    payload = {
        "fetched_at": float(fetched_at),
        "source": str(source),
        "rates": serialized_rates,
    }
    try:
        updates: Dict[str, Any] = {FX_STATE_KEY: payload}
        with STATE_LOCK:
            update_state_fields(db_path=db_path, **updates)
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.debug(f"Не удалось сохранить кэш курсов в kv_state: {exc}")


def _parse_persisted_rates(raw_rates_obj: Any) -> Dict[str, Decimal]:
    raw_disk_rates: Dict[str, Any] = raw_rates_obj if isinstance(raw_rates_obj, dict) else {}
    parsed_rates: Dict[str, Decimal] = {}
    for code, raw_val in raw_disk_rates.items():
        parsed = optional_decimal(raw_val)
        if parsed is not None and parsed > 0:
            parsed_rates[normalize_currency_code(code)] = parsed
    parsed_rates["RUB"] = Decimal("1")
    return parsed_rates


def _load_manual_overrides(config_loader: Callable[[], Mapping[str, Any]]) -> Dict[str, Decimal]:
    try:
        cfg = config_loader() or {}
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"Не удалось прочитать fx_rates из конфига: {exc}")
        return {}
    fx_map = cfg.get("fx_rates") if isinstance(cfg, Mapping) else None
    if not isinstance(fx_map, Mapping):
        return {}
    overrides: Dict[str, Decimal] = {}
    for raw_key, raw_val in fx_map.items():
        parsed = optional_decimal(raw_val)
        if parsed is not None and parsed > 0:
            overrides[normalize_currency_code(raw_key)] = parsed
    return overrides


class FxRateService:
    """Thread-safe FX rate cache with singleflight refresh, negative caching, and monotonic TTLs."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS,
        max_stale_seconds: Optional[int] = DEFAULT_FX_MAX_STALE_SECONDS,
        negative_cache_ttl: float = FX_NEGATIVE_CACHE_TTL_SECONDS,
        wait_timeout: float = FX_REFRESH_WAIT_TIMEOUT_SECONDS,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        persisted_loader: Callable[[], Dict[str, Any]] = _load_persisted_fx_cache,
        persisted_saver: Callable[..., None] = _save_persisted_fx_cache,
        providers: Tuple[FxProvider, ...] = DEFAULT_FX_PROVIDERS,
    ) -> None:
        self._ttl_seconds = int(ttl_seconds)
        self._max_stale_seconds = int(max_stale_seconds) if max_stale_seconds is not None else None
        self._negative_cache_ttl = float(negative_cache_ttl)
        self._wait_timeout = float(wait_timeout)
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._persisted_loader = persisted_loader
        self._persisted_saver = persisted_saver
        self._providers = providers

        self._memory_lock = threading.RLock()
        self._refresh_lock = threading.RLock()
        self._last_refresh_failed_mono: Optional[float] = None
        self._in_flight_refresh: Optional[_InFlightRefresh] = None
        self._cache_generation: int = 0
        self._memory_cache: Dict[str, Any] = {
            "fetched_at": 0.0,
            "cached_mono": None,
            "source": "",
            "rates": {"RUB": Decimal("1")},
        }

    def _resolve_clocks(
        self,
        *,
        now_ts: Optional[float],
        mono_now: Optional[float],
    ) -> Tuple[float, float, bool]:
        """Return `(wall_ts, mono_ts, use_explicit_wall_for_memory)`."""
        if now_ts is not None:
            wall_ts = float(now_ts)
            mono_ts = float(mono_now) if mono_now is not None else wall_ts
            return wall_ts, mono_ts, True
        wall_ts = float(self._wall_clock())
        mono_ts = float(mono_now) if mono_now is not None else float(self._mono_clock())
        return wall_ts, mono_ts, False

    @staticmethod
    def _evaluate_snapshot(
        rates: Dict[str, Decimal],
        fetched_at: float,
        cached_mono: Optional[float],
        source: str,
        *,
        wall_ts: float,
        mono_ts: float,
        use_explicit_wall: bool,
        ttl: int,
        max_stale: Optional[int],
    ) -> Tuple[Dict[str, Decimal], bool, Optional[float], str]:
        if fetched_at <= 0.0 or not math.isfinite(fetched_at) or len(rates) <= 1:
            return {"RUB": Decimal("1")}, False, None, ""
        if not use_explicit_wall and cached_mono is not None:
            age = mono_ts - float(cached_mono)
        else:
            age = wall_ts - fetched_at
        if not math.isfinite(age) or age < 0.0:
            return {"RUB": Decimal("1")}, False, None, ""
        if age < float(ttl):
            return dict(rates), True, fetched_at, source
        if max_stale is None or age <= float(max_stale):
            return dict(rates), False, fetched_at, source
        return {"RUB": Decimal("1")}, False, None, ""

    def _get_cached_snapshot(
        self,
        *,
        wall_ts: float,
        mono_ts: float,
        use_explicit_wall: bool,
        ttl_seconds: Optional[int] = None,
        max_stale_seconds: Optional[int] = None,
    ) -> Tuple[Dict[str, Decimal], bool, Optional[float], str]:
        ttl = self._ttl_seconds if ttl_seconds is None else int(ttl_seconds)
        max_stale = self._max_stale_seconds if max_stale_seconds is None else int(max_stale_seconds)

        with self._memory_lock:
            mem_ts = safe_float(self._memory_cache.get("fetched_at"), 0.0)
            mem_mono = self._memory_cache.get("cached_mono")
            mem_source = str(self._memory_cache.get("source") or "")
            mem_rates = dict(self._memory_cache.get("rates") or {"RUB": Decimal("1")})
            fast_rates, is_fresh, fast_ts, fast_src = self._evaluate_snapshot(
                mem_rates,
                mem_ts,
                mem_mono,
                mem_source,
                wall_ts=wall_ts,
                mono_ts=mono_ts,
                use_explicit_wall=use_explicit_wall,
                ttl=ttl,
                max_stale=max_stale,
            )
            if is_fresh:
                return fast_rates, True, fast_ts, fast_src

        disk_entry = self._persisted_loader()
        disk_ts = safe_float(disk_entry.get("fetched_at"), 0.0)
        disk_rates = _parse_persisted_rates(disk_entry.get("rates"))
        disk_source = str(disk_entry.get("source") or "kv_state")
        disk_age = wall_ts - disk_ts

        with self._memory_lock:
            cur_mem_ts = safe_float(self._memory_cache.get("fetched_at"), 0.0)
            cur_mem_mono = self._memory_cache.get("cached_mono")
            cur_mem_source = str(self._memory_cache.get("source") or "")
            cur_mem_rates = dict(self._memory_cache.get("rates") or {"RUB": Decimal("1")})

            if disk_ts > cur_mem_ts and len(disk_rates) > 1 and math.isfinite(disk_age) and disk_age >= 0.0:
                adopted_mono = mono_ts - disk_age
                self._memory_cache["fetched_at"] = disk_ts
                self._memory_cache["cached_mono"] = adopted_mono
                self._memory_cache["source"] = disk_source
                self._memory_cache["rates"] = dict(disk_rates)
                cur_mem_ts = disk_ts
                cur_mem_mono = adopted_mono
                cur_mem_source = disk_source
                cur_mem_rates = dict(disk_rates)

            return self._evaluate_snapshot(
                cur_mem_rates,
                cur_mem_ts,
                cur_mem_mono,
                cur_mem_source,
                wall_ts=wall_ts,
                mono_ts=mono_ts,
                use_explicit_wall=use_explicit_wall,
                ttl=ttl,
                max_stale=max_stale,
            )

    def _claim_or_join_refresh(self, mono_ts: float) -> Tuple[Optional[_InFlightRefresh], bool]:
        with self._refresh_lock:
            if self._in_flight_refresh is not None:
                return self._in_flight_refresh, False
            if self._last_refresh_failed_mono is not None:
                elapsed = mono_ts - self._last_refresh_failed_mono
                if 0.0 <= elapsed < self._negative_cache_ttl:
                    return None, False
            flight = _InFlightRefresh(self._cache_generation)
            self._in_flight_refresh = flight
            return flight, True

    def _finalize_refresh(
        self,
        flight: _InFlightRefresh,
        wall_ts: float,
        mono_ts: float,
        source_name: Optional[str],
        rates: Optional[Dict[str, Decimal]],
    ) -> None:
        with self._refresh_lock:
            if flight.generation == self._cache_generation:
                if rates is not None and source_name is not None:
                    normalized_rates = dict(rates)
                    normalized_rates["RUB"] = Decimal("1")
                    with self._memory_lock:
                        self._memory_cache["fetched_at"] = wall_ts
                        self._memory_cache["cached_mono"] = mono_ts
                        self._memory_cache["source"] = source_name
                        self._memory_cache["rates"] = normalized_rates
                    self._last_refresh_failed_mono = None
                    flight.rates = dict(normalized_rates)
                    flight.fetched_at = wall_ts
                    flight.source = source_name
                else:
                    self._last_refresh_failed_mono = mono_ts
                    flight.rates = None
            if self._in_flight_refresh is flight:
                self._in_flight_refresh = None
            flight.done.set()

    def _run_refresh_flight(
        self,
        flight: _InFlightRefresh,
        wall_ts: float,
        mono_ts: float,
        getter: Callable[..., Any],
        db_path: Optional[str],
    ) -> Optional[Dict[str, Decimal]]:
        source_name: Optional[str] = None
        rates: Optional[Dict[str, Decimal]] = None
        try:
            source_name, rates = fetch_rates_from_providers(getter, providers=self._providers)
            if rates is not None and source_name is not None:
                with self._refresh_lock:
                    is_current = flight.generation == self._cache_generation
                if is_current:
                    self._persisted_saver(wall_ts, source_name, rates, db_path=db_path)
                logger.debug(f"FX курсы обновлены из {source_name}: валют={len(rates)}")
        finally:
            self._finalize_refresh(flight, wall_ts, mono_ts, source_name, rates)
        return dict(flight.rates) if flight.rates else None

    def _trigger_background_refresh(
        self,
        wall_ts: float,
        mono_ts: float,
        getter: Callable[..., Any],
        db_path: Optional[str],
    ) -> Optional[_InFlightRefresh]:
        flight, is_leader = self._claim_or_join_refresh(mono_ts)
        if flight is None or not is_leader:
            return flight
        thread = threading.Thread(
            target=self._run_refresh_flight,
            args=(flight, wall_ts, mono_ts, getter, db_path),
            daemon=True,
            name="autosmm-fx-refresh",
        )
        rt.register_background_thread(thread)
        try:
            thread.start()
        except (RuntimeError, OSError) as exc:
            self._finalize_refresh(flight, wall_ts, mono_ts, None, None)
            logger.warning(f"Не удалось запустить поток обновления FX курсов: {exc}")
            return None
        except BaseException:
            self._finalize_refresh(flight, wall_ts, mono_ts, None, None)
            raise
        return flight

    def refresh_rates(
        self,
        *,
        now_ts: Optional[float] = None,
        mono_now: Optional[float] = None,
        http_get: Optional[Callable[..., Any]] = None,
        wait_timeout: Optional[float] = None,
    ) -> Optional[Dict[str, Decimal]]:
        """Synchronously fetch fresh RUB exchange rates (joining any active singleflight)."""
        getter = http_get or requests.get
        wall_ts, mono_ts, _ = self._resolve_clocks(now_ts=now_ts, mono_now=mono_now)
        db_path = rt.PATHS.db_path
        flight, is_leader = self._claim_or_join_refresh(mono_ts)
        if flight is None:
            return None
        if is_leader:
            return self._run_refresh_flight(flight, wall_ts, mono_ts, getter, db_path)
        timeout = self._wait_timeout if wait_timeout is None else max(0.0, float(wait_timeout))
        if flight.done.wait(timeout=timeout) and flight.rates:
            return dict(flight.rates)
        return None

    def reset_memory_cache(self) -> None:
        """Clear in-memory cache and invalidate active singleflight generation."""
        with self._refresh_lock:
            self._cache_generation += 1
            self._last_refresh_failed_mono = None
            in_flight = self._in_flight_refresh
            self._in_flight_refresh = None
            if in_flight is not None:
                in_flight.done.set()
            with self._memory_lock:
                self._memory_cache["fetched_at"] = 0.0
                self._memory_cache["cached_mono"] = None
                self._memory_cache["source"] = ""
                self._memory_cache["rates"] = {"RUB": Decimal("1")}

    def resolve_quotes(
        self,
        currencies: Iterable[Any],
        *,
        allow_network: bool = True,
        now_ts: Optional[float] = None,
        mono_now: Optional[float] = None,
        ttl_seconds: Optional[int] = None,
        max_stale_seconds: Optional[int] = None,
        http_get: Optional[Callable[..., Any]] = None,
        config_loader: Callable[[], Mapping[str, Any]] = load_config,
        wait_timeout: Optional[float] = None,
    ) -> Dict[str, Optional[FxRateQuote]]:
        """Resolve quotes for all requested currencies from a single consistent FX snapshot."""
        codes = {normalize_currency_code(item) for item in currencies}
        quotes: Dict[str, Optional[FxRateQuote]] = {}
        if "RUB" in codes:
            quotes["RUB"] = FxRateQuote(rate=Decimal("1"), is_stale=False, fetched_at=None, source="identity")

        pending = [code for code in codes if code not in quotes]
        if not pending:
            return quotes

        overrides = _load_manual_overrides(config_loader)
        unresolved: list[str] = []
        for code in pending:
            if code in overrides:
                quotes[code] = FxRateQuote(rate=overrides[code], is_stale=False, fetched_at=None, source="config")
            else:
                unresolved.append(code)
        if not unresolved:
            return quotes

        wall_ts, mono_ts, use_explicit_wall = self._resolve_clocks(now_ts=now_ts, mono_now=mono_now)
        cached_rates, is_fresh, fetched_at, source = self._get_cached_snapshot(
            wall_ts=wall_ts,
            mono_ts=mono_ts,
            use_explicit_wall=use_explicit_wall,
            ttl_seconds=ttl_seconds,
            max_stale_seconds=max_stale_seconds,
        )

        all_in_cache = all(code in cached_rates for code in unresolved)
        if is_fresh and all_in_cache:
            for code in unresolved:
                quotes[code] = FxRateQuote(
                    rate=cached_rates[code],
                    is_stale=False,
                    fetched_at=fetched_at,
                    source=source,
                )
            return quotes

        if all_in_cache:
            if allow_network:
                self._trigger_background_refresh(wall_ts, mono_ts, http_get or requests.get, rt.PATHS.db_path)
            for code in unresolved:
                quotes[code] = FxRateQuote(
                    rate=cached_rates[code],
                    is_stale=True,
                    fetched_at=fetched_at,
                    source=source,
                )
            return quotes

        if allow_network:
            flight = self._trigger_background_refresh(wall_ts, mono_ts, http_get or requests.get, rt.PATHS.db_path)
            if flight is not None:
                timeout = self._wait_timeout if wait_timeout is None else max(0.0, float(wait_timeout))
                if flight.done.wait(timeout=timeout):
                    if flight.rates:
                        for code in unresolved:
                            if code in flight.rates:
                                quotes[code] = FxRateQuote(
                                    rate=flight.rates[code],
                                    is_stale=False,
                                    fetched_at=flight.fetched_at,
                                    source=flight.source,
                                )
                            else:
                                quotes[code] = None
                        return quotes

                    latest_rates, latest_fresh, latest_ts, latest_src = self._get_cached_snapshot(
                        wall_ts=wall_ts,
                        mono_ts=mono_ts,
                        use_explicit_wall=use_explicit_wall,
                        ttl_seconds=ttl_seconds,
                        max_stale_seconds=max_stale_seconds,
                    )
                    for code in unresolved:
                        if code in latest_rates:
                            quotes[code] = FxRateQuote(
                                rate=latest_rates[code],
                                is_stale=not latest_fresh,
                                fetched_at=latest_ts,
                                source=latest_src,
                            )
                        else:
                            quotes[code] = None
                    return quotes

        for code in unresolved:
            if code in cached_rates:
                quotes[code] = FxRateQuote(
                    rate=cached_rates[code],
                    is_stale=not is_fresh,
                    fetched_at=fetched_at,
                    source=source,
                )
            else:
                quotes[code] = None
        return quotes

    def get_quote(
        self,
        currency: Any,
        *,
        allow_network: bool = True,
        now_ts: Optional[float] = None,
        mono_now: Optional[float] = None,
        ttl_seconds: Optional[int] = None,
        max_stale_seconds: Optional[int] = None,
        http_get: Optional[Callable[..., Any]] = None,
        config_loader: Callable[[], Mapping[str, Any]] = load_config,
        wait_timeout: Optional[float] = None,
    ) -> Optional[FxRateQuote]:
        """Resolve a single currency quote to RUB."""
        code = normalize_currency_code(currency)
        quotes = self.resolve_quotes(
            (code,),
            allow_network=allow_network,
            now_ts=now_ts,
            mono_now=mono_now,
            ttl_seconds=ttl_seconds,
            max_stale_seconds=max_stale_seconds,
            http_get=http_get,
            config_loader=config_loader,
            wait_timeout=wait_timeout,
        )
        return quotes.get(code)
