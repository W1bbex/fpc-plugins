"""Stateful FX rate caching, staleness tracking, singleflight refresh, and SQLite persistence."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any

import requests

from .. import runtime as rt
from ..models import safe_float
from ..storage.storage import (
    load_config,
)
from .fx_cache import (
    FX_STATE_KEY as FX_STATE_KEY,
)
from .fx_cache import (
    FxRateQuote as FxRateQuote,
)
from .fx_cache import (
    InFlightRefresh as _InFlightRefresh,
)
from .fx_cache import (
    load_manual_overrides as _load_manual_overrides,
)
from .fx_cache import (
    load_persisted_fx_cache as _load_persisted_fx_cache,
)
from .fx_cache import (
    parse_persisted_rates as _parse_persisted_rates,
)
from .fx_cache import (
    save_persisted_fx_cache as _save_persisted_fx_cache,
)
from .fx_providers import (
    DEFAULT_FX_PROVIDERS,
    FxProvider,
    fetch_rates_from_providers,
    normalize_currency_code,
)

logger = logging.getLogger("FPC.autosmm")

DEFAULT_FX_CACHE_TTL_SECONDS = 12 * 3600
DEFAULT_FX_MAX_STALE_SECONDS = 7 * 24 * 3600
FX_REFRESH_WAIT_TIMEOUT_SECONDS = 5.0
FX_NEGATIVE_CACHE_TTL_SECONDS = 60.0


class FxRateService:
    """Thread-safe FX rate cache with singleflight refresh, negative caching, and monotonic TTLs."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS,
        max_stale_seconds: int | None = DEFAULT_FX_MAX_STALE_SECONDS,
        negative_cache_ttl: float = FX_NEGATIVE_CACHE_TTL_SECONDS,
        wait_timeout: float = FX_REFRESH_WAIT_TIMEOUT_SECONDS,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        persisted_loader: Callable[[], dict[str, Any]] = _load_persisted_fx_cache,
        persisted_saver: Callable[..., None] = _save_persisted_fx_cache,
        providers: tuple[FxProvider, ...] = DEFAULT_FX_PROVIDERS,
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
        self._persist_lock = threading.Lock()
        self._last_refresh_failed_mono: float | None = None
        self._missing_codes_mono: dict[str, float] = {}
        self._flight_requested_codes: dict[_InFlightRefresh, set[str]] = {}
        self._in_flight_refresh: _InFlightRefresh | None = None
        self._cache_generation: int = 0
        self._persist_seq: int = 0
        self._last_persisted_seq: int = 0
        self._memory_cache: dict[str, Any] = {
            "fetched_at": 0.0,
            "cached_mono": None,
            "source": "",
            "rates": {"RUB": Decimal("1")},
        }

    def _resolve_clocks(
        self,
        *,
        now_ts: float | None,
        mono_now: float | None,
    ) -> tuple[float, float, bool]:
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
        rates: dict[str, Decimal],
        fetched_at: float,
        cached_mono: float | None,
        source: str,
        *,
        wall_ts: float,
        mono_ts: float,
        use_explicit_wall: bool,
        ttl: int,
        max_stale: int | None,
    ) -> tuple[dict[str, Decimal], bool, float | None, str]:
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
        ttl_seconds: int | None = None,
        max_stale_seconds: int | None = None,
    ) -> tuple[dict[str, Decimal], bool, float | None, str]:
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

    def _claim_or_join_refresh(
        self,
        mono_ts: float,
        requested_codes: Iterable[str] = (),
    ) -> tuple[_InFlightRefresh | None, bool, int]:
        req_set = {str(code) for code in requested_codes if code}
        with self._refresh_lock:
            if self._in_flight_refresh is not None:
                if req_set:
                    self._flight_requested_codes.setdefault(self._in_flight_refresh, set()).update(req_set)
                return self._in_flight_refresh, False, 0
            if self._last_refresh_failed_mono is not None:
                elapsed = mono_ts - self._last_refresh_failed_mono
                if 0.0 <= elapsed < self._negative_cache_ttl:
                    return None, False, 0
            self._persist_seq += 1
            flight = _InFlightRefresh(self._cache_generation)
            self._in_flight_refresh = flight
            self._flight_requested_codes[flight] = req_set
            return flight, True, self._persist_seq

    def _missing_codes_cooled_down(self, codes: Iterable[str], mono_ts: float) -> bool:
        code_list = list(codes)
        if not code_list:
            return False
        with self._refresh_lock:
            return all(
                (failed := self._missing_codes_mono.get(code)) is not None
                and 0.0 <= mono_ts - failed < self._negative_cache_ttl
                for code in code_list
            )

    def _finalize_refresh(
        self,
        flight: _InFlightRefresh,
        wall_ts: float,
        mono_ts: float,
        source_name: str | None,
        rates: dict[str, Decimal] | None,
    ) -> None:
        with self._refresh_lock:
            requested = self._flight_requested_codes.pop(flight, set())
            if flight.generation == self._cache_generation:
                if rates is not None and source_name is not None:
                    normalized_rates = {**rates, "RUB": Decimal("1")}
                    with self._memory_lock:
                        self._memory_cache.update(
                            {"fetched_at": wall_ts, "cached_mono": mono_ts, "source": source_name, "rates": normalized_rates}
                        )
                    self._last_refresh_failed_mono = None
                    for code in normalized_rates:
                        self._missing_codes_mono.pop(code, None)
                    for code in requested:
                        if code not in normalized_rates:
                            self._missing_codes_mono[code] = mono_ts
                    flight.rates, flight.fetched_at, flight.source = dict(normalized_rates), wall_ts, source_name
                else:
                    self._last_refresh_failed_mono = mono_ts
                    flight.rates = None
            if self._in_flight_refresh is flight:
                self._in_flight_refresh = None
            flight.done.set()

    def _persist_if_current(
        self, flight: _InFlightRefresh, persist_seq: int, wall_ts: float,
        source_name: str, rates: dict[str, Decimal], db_path: str | None,
    ) -> None:
        with self._persist_lock:
            with self._refresh_lock:
                is_current = flight.generation == self._cache_generation
            if not is_current or persist_seq <= self._last_persisted_seq:
                return
            self._persisted_saver(wall_ts, source_name, rates, db_path=db_path)
            self._last_persisted_seq = persist_seq

    def _run_refresh_flight(
        self,
        flight: _InFlightRefresh,
        wall_ts: float,
        mono_ts: float,
        getter: Callable[..., Any],
        db_path: str | None,
        persist_seq: int = 0,
    ) -> dict[str, Decimal] | None:
        source_name: str | None = None
        rates: dict[str, Decimal] | None = None
        try:
            source_name, rates = fetch_rates_from_providers(getter, providers=self._providers)
            if rates is not None and source_name is not None:
                self._persist_if_current(flight, persist_seq, wall_ts, source_name, rates, db_path)
                logger.debug(f"FX rates updated from {source_name}: currencies={len(rates)}")
        finally:
            self._finalize_refresh(flight, wall_ts, mono_ts, source_name, rates)
        return dict(flight.rates) if flight.rates else None

    def _trigger_background_refresh(
        self, wall_ts: float, mono_ts: float, getter: Callable[..., Any],
        db_path: str | None, requested_codes: Iterable[str] = (),
    ) -> _InFlightRefresh | None:
        flight, is_leader, persist_seq = self._claim_or_join_refresh(mono_ts, requested_codes)
        if flight is None or not is_leader:
            return flight
        thread = threading.Thread(
            target=self._run_refresh_flight,
            args=(flight, wall_ts, mono_ts, getter, db_path, persist_seq),
            daemon=True,
            name="autosmm-fx-refresh",
        )
        rt.register_background_thread(thread)
        try:
            thread.start()
        except (RuntimeError, OSError) as exc:
            self._finalize_refresh(flight, wall_ts, mono_ts, None, None)
            logger.warning(f"Failed to start FX rate refresh thread: {exc}")
            return None
        except BaseException:
            self._finalize_refresh(flight, wall_ts, mono_ts, None, None)
            raise
        return flight

    def refresh_rates(
        self,
        *,
        now_ts: float | None = None,
        mono_now: float | None = None,
        http_get: Callable[..., Any] | None = None,
        wait_timeout: float | None = None,
    ) -> dict[str, Decimal] | None:
        """Synchronously fetch fresh RUB exchange rates (joining any active singleflight)."""
        getter = http_get or requests.get
        wall_ts, mono_ts, _ = self._resolve_clocks(now_ts=now_ts, mono_now=mono_now)
        db_path = rt.PATHS.db_path
        flight, is_leader, persist_seq = self._claim_or_join_refresh(mono_ts)
        if flight is None:
            return None
        if is_leader:
            return self._run_refresh_flight(flight, wall_ts, mono_ts, getter, db_path, persist_seq)
        timeout = self._wait_timeout if wait_timeout is None else max(0.0, float(wait_timeout))
        if flight.done.wait(timeout=timeout) and flight.rates:
            return dict(flight.rates)
        return None

    def reset_memory_cache(self) -> None:
        """Clear in-memory cache and invalidate active singleflight generation."""
        with self._refresh_lock:
            self._cache_generation += 1
            self._last_refresh_failed_mono = None
            self._missing_codes_mono.clear()
            self._flight_requested_codes.clear()
            in_flight = self._in_flight_refresh
            self._in_flight_refresh = None
            if in_flight is not None:
                in_flight.done.set()
            with self._memory_lock:
                self._memory_cache["fetched_at"] = 0.0
                self._memory_cache["cached_mono"] = None
                self._memory_cache["source"] = ""
                self._memory_cache["rates"] = {"RUB": Decimal("1")}

    @staticmethod
    def _fill_quotes(
        quotes: dict[str, FxRateQuote | None],
        codes: Iterable[str],
        rates: Mapping[str, Decimal],
        *,
        is_stale: bool,
        fetched_at: float | None,
        source: str,
    ) -> None:
        for code in codes:
            if code in rates:
                quotes[code] = FxRateQuote(
                    rate=rates[code],
                    is_stale=is_stale,
                    fetched_at=fetched_at,
                    source=source,
                )
            else:
                quotes[code] = None

    @staticmethod
    def _apply_overrides(
        pending: list[str], quotes: dict[str, FxRateQuote | None], config_loader: Callable[[], Mapping[str, Any]],
    ) -> list[str]:
        overrides = _load_manual_overrides(config_loader)
        unresolved: list[str] = []
        for code in pending:
            if code in overrides:
                quotes[code] = FxRateQuote(rate=overrides[code], is_stale=False, fetched_at=None, source="config")
            else:
                unresolved.append(code)
        return unresolved

    def _should_skip_missing_refresh(
        self, unresolved: list[str], cached_rates: Mapping[str, Decimal], is_fresh: bool, mono_ts: float,
    ) -> bool:
        return is_fresh and self._missing_codes_cooled_down(
            (c for c in unresolved if c not in cached_rates), mono_ts
        )

    def resolve_quotes(
        self,
        currencies: Iterable[Any],
        *,
        allow_network: bool = True,
        now_ts: float | None = None,
        mono_now: float | None = None,
        ttl_seconds: int | None = None,
        max_stale_seconds: int | None = None,
        http_get: Callable[..., Any] | None = None,
        config_loader: Callable[[], Mapping[str, Any]] = load_config,
        wait_timeout: float | None = None,
    ) -> dict[str, FxRateQuote | None]:
        """Resolve quotes for all requested currencies from a single consistent FX snapshot."""
        codes = {normalize_currency_code(item) for item in currencies}
        quotes: dict[str, FxRateQuote | None] = {}
        if "RUB" in codes:
            quotes["RUB"] = FxRateQuote(rate=Decimal("1"), is_stale=False, fetched_at=None, source="identity")
        pending = [code for code in codes if code not in quotes]
        if not pending:
            return quotes
        unresolved = self._apply_overrides(pending, quotes, config_loader)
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

        if all(code in cached_rates for code in unresolved):
            if not is_fresh and allow_network:
                self._trigger_background_refresh(wall_ts, mono_ts, http_get or requests.get, rt.PATHS.db_path, unresolved)
            self._fill_quotes(quotes, unresolved, cached_rates, is_stale=not is_fresh, fetched_at=fetched_at, source=source)
            return quotes
        if self._should_skip_missing_refresh(unresolved, cached_rates, is_fresh, mono_ts):
            self._fill_quotes(quotes, unresolved, cached_rates, is_stale=False, fetched_at=fetched_at, source=source)
            return quotes
        flight = (
            self._trigger_background_refresh(wall_ts, mono_ts, http_get or requests.get, rt.PATHS.db_path, unresolved)
            if allow_network else None
        )
        timeout = self._wait_timeout if wait_timeout is None else max(0.0, float(wait_timeout))
        if flight is not None and flight.done.wait(timeout=timeout):
            if flight.rates:
                self._fill_quotes(quotes, unresolved, flight.rates, is_stale=False, fetched_at=flight.fetched_at, source=flight.source)
                return quotes
            latest_rates, latest_fresh, latest_ts, latest_src = self._get_cached_snapshot(
                wall_ts=wall_ts,
                mono_ts=mono_ts,
                use_explicit_wall=use_explicit_wall,
                ttl_seconds=ttl_seconds,
                max_stale_seconds=max_stale_seconds,
            )
            self._fill_quotes(quotes, unresolved, latest_rates, is_stale=not latest_fresh, fetched_at=latest_ts, source=latest_src)
            return quotes

        self._fill_quotes(quotes, unresolved, cached_rates, is_stale=not is_fresh, fetched_at=fetched_at, source=source)
        return quotes

    def get_quote(
        self,
        currency: Any,
        *,
        allow_network: bool = True,
        now_ts: float | None = None,
        mono_now: float | None = None,
        ttl_seconds: int | None = None,
        max_stale_seconds: int | None = None,
        http_get: Callable[..., Any] | None = None,
        config_loader: Callable[[], Mapping[str, Any]] = load_config,
        wait_timeout: float | None = None,
    ) -> FxRateQuote | None:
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
