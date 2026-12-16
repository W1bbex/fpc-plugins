"""Currency normalization, CBR/fallback FX fetching, caching, and RUB conversion."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import requests

from .. import runtime as rt
from ..models import optional_float, safe_float
from ..storage.storage import STATE_LOCK, _load_autosmm_state, load_config, update_state_fields

logger = logging.getLogger("FPC.autosmm")

FX_STATE_KEY = "fx_rates_cache_v1"
DEFAULT_FX_CACHE_TTL_SECONDS = 12 * 3600
FX_REQUEST_TIMEOUT_SECONDS = 4
FX_REFRESH_WAIT_TIMEOUT_SECONDS = 5.0

CBR_JSON_URL = "https://www.cbr-xml-daily.ru/daily_json.js"
CBR_XML_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
OPEN_ER_RUB_URL = "https://open.er-api.com/v6/latest/RUB"

_CURRENCY_ALIASES = {
    "RUB": "RUB",
    "RUR": "RUB",
    "₽": "RUB",
    "РУБ": "RUB",
    "РУБ.": "RUB",
    "USD": "USD",
    "$": "USD",
    "USDT": "USD",
    "EUR": "EUR",
    "€": "EUR",
    "UAH": "UAH",
    "₴": "UAH",
    "KZT": "KZT",
    "₸": "KZT",
    "BYN": "BYN",
    "TRY": "TRY",
    "CNY": "CNY",
    "GBP": "GBP",
}

class _InFlightRefresh:
    def __init__(self, generation: int) -> None:
        self.generation = generation
        self.done = threading.Event()
        self.rates: Optional[Dict[str, float]] = None


_MEMORY_LOCK = threading.RLock()
_REFRESH_LOCK = threading.RLock()
_FX_NEGATIVE_CACHE_TTL_SECONDS = 60.0
_LAST_REFRESH_FAILED_AT = 0.0
_IN_FLIGHT_REFRESH: Optional[_InFlightRefresh] = None
_CACHE_GENERATION: int = 0
_MEMORY_CACHE: Dict[str, Any] = {
    "fetched_at": 0.0,
    "source": "",
    "rates": {"RUB": 1.0},
}


def normalize_currency_code(currency: Any) -> str:
    """Normalize currency symbols/aliases to ISO-like uppercase currency codes."""
    raw = str(currency or "").strip().upper()
    if not raw:
        return "RUB"
    return _CURRENCY_ALIASES.get(raw, raw)


def _fetch_rates_cbr_json(http_get: Callable[..., Any]) -> Optional[Dict[str, float]]:
    resp = http_get(CBR_JSON_URL, timeout=FX_REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json()
    valutes = payload.get("Valute") if isinstance(payload, dict) else None
    if not isinstance(valutes, dict):
        return None
    rates: Dict[str, float] = {"RUB": 1.0}
    for code, entry in valutes.items():
        if not isinstance(entry, dict):
            continue
        nominal = safe_float(entry.get("Nominal"), 1.0)
        value = safe_float(entry.get("Value"), 0.0)
        if nominal > 0 and value > 0:
            rates[normalize_currency_code(code)] = round(value / nominal, 6)
    return rates if len(rates) > 1 else None


def _fetch_rates_cbr_xml(http_get: Callable[..., Any]) -> Optional[Dict[str, float]]:
    resp = http_get(CBR_XML_URL, timeout=FX_REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    rates: Dict[str, float] = {"RUB": 1.0}
    for node in root.findall("Valute"):
        code_el = node.find("CharCode")
        nom_el = node.find("Nominal")
        val_el = node.find("Value")
        if code_el is None or val_el is None or not code_el.text or not val_el.text:
            continue
        raw_nom = nom_el.text if nom_el is not None else None
        if raw_nom is not None and str(raw_nom).strip():
            nominal = optional_float(raw_nom)
        else:
            nominal = 1.0
        value = optional_float(val_el.text)
        if nominal is not None and nominal > 0 and value is not None and value > 0:
            rates[normalize_currency_code(code_el.text)] = round(value / nominal, 6)
    return rates if len(rates) > 1 else None


def _fetch_rates_open_er(http_get: Callable[..., Any]) -> Optional[Dict[str, float]]:
    resp = http_get(OPEN_ER_RUB_URL, timeout=FX_REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json()
    raw_rates = payload.get("rates") if isinstance(payload, dict) else None
    if not isinstance(raw_rates, dict):
        return None
    rates: Dict[str, float] = {"RUB": 1.0}
    for code, per_rub in raw_rates.items():
        per_rub_f = optional_float(per_rub)
        if per_rub_f is not None and per_rub_f > 0:
            rates[normalize_currency_code(code)] = round(1.0 / per_rub_f, 6)
    return rates if len(rates) > 1 else None


_FX_PROVIDERS: Tuple[Tuple[str, Callable[[Callable[..., Any]], Optional[Dict[str, float]]]], ...] = (
    ("cbr_json", _fetch_rates_cbr_json),
    ("cbr_xml", _fetch_rates_cbr_xml),
    ("open_er_api", _fetch_rates_open_er),
)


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
    rates: Mapping[str, float],
    *,
    db_path: Optional[str] = None,
) -> None:
    payload = {
        "fetched_at": float(fetched_at),
        "source": str(source),
        "rates": {str(k): float(v) for k, v in rates.items() if isinstance(v, (int, float)) and v > 0},
    }
    try:
        updates: Dict[str, Any] = {FX_STATE_KEY: payload}
        with STATE_LOCK:
            update_state_fields(db_path=db_path, **updates)
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.debug(f"Не удалось сохранить кэш курсов в kv_state: {exc}")


def _manual_fx_override(currency_code: str, config_loader: Callable[[], Mapping[str, Any]]) -> Optional[float]:
    try:
        cfg = config_loader() or {}
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"Не удалось прочитать fx_rates из конфига: {exc}")
        return None
    fx_map = cfg.get("fx_rates") if isinstance(cfg, Mapping) else None
    if not isinstance(fx_map, Mapping):
        return None
    for raw_key, raw_val in fx_map.items():
        if normalize_currency_code(raw_key) == currency_code:
            parsed = optional_float(raw_val)
            if parsed is not None and parsed > 0:
                return parsed
    return None


def _get_cached_rates(*, now_ts: float, ttl_seconds: int) -> Tuple[Dict[str, float], bool]:
    with _MEMORY_LOCK:
        mem_ts = safe_float(_MEMORY_CACHE.get("fetched_at"), 0.0)
        mem_rates = dict(_MEMORY_CACHE.get("rates") or {"RUB": 1.0})
        if mem_ts > 0 and (now_ts - mem_ts) < ttl_seconds and len(mem_rates) > 1:
            return mem_rates, True

    disk_entry = _load_persisted_fx_cache()
    disk_ts = safe_float(disk_entry.get("fetched_at"), 0.0)
    raw_rates_obj = disk_entry.get("rates")
    raw_disk_rates: Dict[str, Any] = raw_rates_obj if isinstance(raw_rates_obj, dict) else {}
    disk_rates = {
        normalize_currency_code(k): parsed
        for k, v in raw_disk_rates.items()
        if (parsed := optional_float(v)) is not None and parsed > 0
    }
    disk_rates["RUB"] = 1.0

    with _MEMORY_LOCK:
        cur_mem_ts = safe_float(_MEMORY_CACHE.get("fetched_at"), 0.0)
        cur_mem_rates = dict(_MEMORY_CACHE.get("rates") or {"RUB": 1.0})
        if disk_ts > cur_mem_ts and len(disk_rates) > 1:
            _MEMORY_CACHE["fetched_at"] = disk_ts
            _MEMORY_CACHE["source"] = str(disk_entry.get("source") or "kv_state")
            _MEMORY_CACHE["rates"] = dict(disk_rates)
            cur_mem_ts = disk_ts
            cur_mem_rates = dict(disk_rates)

        is_fresh = cur_mem_ts > 0 and (now_ts - cur_mem_ts) < ttl_seconds and len(cur_mem_rates) > 1
        return cur_mem_rates, is_fresh


def _fetch_from_providers(getter: Callable[..., Any]) -> Tuple[Optional[str], Optional[Dict[str, float]]]:
    for source_name, fetcher in _FX_PROVIDERS:
        try:
            rates = fetcher(getter)
        except (requests.RequestException, ET.ParseError, ValueError, TypeError, KeyError) as exc:
            logger.debug(f"FX провайдер {source_name} недоступен: {exc}")
            continue
        if rates and len(rates) > 1:
            rates["RUB"] = 1.0
            return source_name, rates
    return None, None


def _claim_or_join_refresh(ts: float) -> Tuple[Optional[_InFlightRefresh], bool]:
    global _IN_FLIGHT_REFRESH
    with _REFRESH_LOCK:
        if _IN_FLIGHT_REFRESH is not None:
            return _IN_FLIGHT_REFRESH, False
        if (ts - _LAST_REFRESH_FAILED_AT) < _FX_NEGATIVE_CACHE_TTL_SECONDS:
            return None, False
        flight = _InFlightRefresh(_CACHE_GENERATION)
        _IN_FLIGHT_REFRESH = flight
        return flight, True


def _finalize_refresh(
    flight: _InFlightRefresh,
    ts: float,
    source_name: Optional[str],
    rates: Optional[Dict[str, float]],
) -> None:
    global _LAST_REFRESH_FAILED_AT, _IN_FLIGHT_REFRESH
    with _REFRESH_LOCK:
        if flight.generation == _CACHE_GENERATION:
            if rates is not None and source_name is not None:
                with _MEMORY_LOCK:
                    _MEMORY_CACHE["fetched_at"] = ts
                    _MEMORY_CACHE["source"] = source_name
                    _MEMORY_CACHE["rates"] = dict(rates)
                _LAST_REFRESH_FAILED_AT = 0.0
                flight.rates = dict(rates)
            else:
                _LAST_REFRESH_FAILED_AT = ts
                flight.rates = None
        if _IN_FLIGHT_REFRESH is flight:
            _IN_FLIGHT_REFRESH = None
        flight.done.set()


def _run_refresh_flight(
    flight: _InFlightRefresh,
    ts: float,
    getter: Callable[..., Any],
    db_path: Optional[str],
) -> Optional[Dict[str, float]]:
    source_name: Optional[str] = None
    rates: Optional[Dict[str, float]] = None
    try:
        source_name, rates = _fetch_from_providers(getter)
        if rates is not None and source_name is not None:
            with _REFRESH_LOCK:
                is_current = flight.generation == _CACHE_GENERATION
            if is_current:
                _save_persisted_fx_cache(ts, source_name, rates, db_path=db_path)
            logger.debug(f"FX курсы обновлены из {source_name}: валют={len(rates)}")
    finally:
        _finalize_refresh(flight, ts, source_name, rates)
    return dict(flight.rates) if flight.rates else None


def _trigger_background_refresh(
    ts: float,
    getter: Callable[..., Any],
    db_path: Optional[str],
) -> Optional[_InFlightRefresh]:
    flight, is_leader = _claim_or_join_refresh(ts)
    if flight is None or not is_leader:
        return flight
    thread = threading.Thread(
        target=_run_refresh_flight,
        args=(flight, ts, getter, db_path),
        daemon=True,
        name="autosmm-fx-refresh",
    )
    rt.register_background_thread(thread)
    try:
        thread.start()
    except (RuntimeError, OSError) as exc:
        _finalize_refresh(flight, ts, None, None)
        logger.warning(f"Не удалось запустить поток обновления FX курсов: {exc}")
        return None
    except BaseException:
        _finalize_refresh(flight, ts, None, None)
        raise
    return flight


def refresh_fx_rates(
    *,
    now_ts: Optional[float] = None,
    http_get: Optional[Callable[..., Any]] = None,
    wait_timeout: Optional[float] = None,
) -> Optional[Dict[str, float]]:
    """Fetch fresh RUB exchange rates across configured providers and cache them."""
    getter = http_get or requests.get
    ts = float(now_ts if now_ts is not None else time.time())
    db_path = rt.PATHS.db_path
    flight, is_leader = _claim_or_join_refresh(ts)
    if flight is None:
        return None
    if is_leader:
        return _run_refresh_flight(flight, ts, getter, db_path)
    timeout = FX_REFRESH_WAIT_TIMEOUT_SECONDS if wait_timeout is None else max(0.0, float(wait_timeout))
    if flight.done.wait(timeout=timeout) and flight.rates:
        return dict(flight.rates)
    return None


def reset_memory_cache() -> None:
    """Clear only the in-memory FX cache (useful for isolated tests)."""
    global _LAST_REFRESH_FAILED_AT, _IN_FLIGHT_REFRESH, _CACHE_GENERATION
    with _REFRESH_LOCK:
        _CACHE_GENERATION += 1
        _LAST_REFRESH_FAILED_AT = 0.0
        _IN_FLIGHT_REFRESH = None
        with _MEMORY_LOCK:
            _MEMORY_CACHE["fetched_at"] = 0.0
            _MEMORY_CACHE["source"] = ""
            _MEMORY_CACHE["rates"] = {"RUB": 1.0}


def get_rate_to_rub_with_status(
    currency: Any,
    *,
    allow_network: bool = True,
    now_ts: Optional[float] = None,
    ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    wait_timeout: Optional[float] = None,
) -> Tuple[Optional[float], bool]:
    """Return `(rate_to_rub, is_stale)`, triggering non-blocking background refresh on stale cache."""
    code = normalize_currency_code(currency)
    if code == "RUB":
        return 1.0, False

    manual = _manual_fx_override(code, config_loader)
    if manual is not None:
        return manual, False

    ts = float(now_ts if now_ts is not None else time.time())
    cached_rates, is_fresh = _get_cached_rates(now_ts=ts, ttl_seconds=ttl_seconds)
    if is_fresh and code in cached_rates:
        return cached_rates[code], False

    if code in cached_rates:
        if allow_network:
            _trigger_background_refresh(ts, http_get or requests.get, rt.PATHS.db_path)
        return cached_rates[code], True

    if allow_network:
        flight = _trigger_background_refresh(ts, http_get or requests.get, rt.PATHS.db_path)
        if flight is not None:
            timeout = FX_REFRESH_WAIT_TIMEOUT_SECONDS if wait_timeout is None else max(0.0, float(wait_timeout))
            if flight.done.wait(timeout=timeout):
                if flight.rates and code in flight.rates:
                    return flight.rates[code], False
                latest_rates, latest_fresh = _get_cached_rates(now_ts=ts, ttl_seconds=ttl_seconds)
                if code in latest_rates:
                    return latest_rates[code], not latest_fresh
    return None, False


def get_rate_to_rub(
    currency: Any,
    *,
    allow_network: bool = True,
    now_ts: Optional[float] = None,
    ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    wait_timeout: Optional[float] = None,
) -> Optional[float]:
    """Return RUB cost of 1 currency unit, using manual config, fresh cache, network, or stale cache."""
    rate, _is_stale = get_rate_to_rub_with_status(
        currency,
        allow_network=allow_network,
        now_ts=now_ts,
        ttl_seconds=ttl_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
    )
    return rate


def convert_to_rub(
    amount: Any,
    currency: Any,
    *,
    allow_network: bool = True,
    now_ts: Optional[float] = None,
    ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
) -> Tuple[Optional[float], Optional[float]]:
    """Convert an amount in `currency` to RUB, returning `(rub_amount, fx_rate)`."""
    code = normalize_currency_code(currency)
    amount_f = safe_float(amount, 0.0)
    if code == "RUB":
        return round(amount_f, 4), 1.0
    if abs(amount_f) < 1e-12:
        rate = get_rate_to_rub(
            code,
            allow_network=False,
            now_ts=now_ts,
            ttl_seconds=ttl_seconds,
            http_get=http_get,
            config_loader=config_loader,
        )
        return 0.0, rate
    rate = get_rate_to_rub(
        code,
        allow_network=allow_network,
        now_ts=now_ts,
        ttl_seconds=ttl_seconds,
        http_get=http_get,
        config_loader=config_loader,
    )
    if rate is None or rate <= 0:
        return None, None
    return round(amount_f * rate, 4), rate


def compute_order_profit_rub(
    lot_price_rub: Any,
    charge: Any,
    currency: Any,
    *,
    allow_network: bool = True,
    now_ts: Optional[float] = None,
    ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    sale_currency: Any = "RUB",
) -> Dict[str, Any]:
    """Convert panel charge to RUB and calculate net RUB profit without masking unknown charge as 0."""
    code = normalize_currency_code(currency)
    price_f, _ = convert_to_rub(lot_price_rub, sale_currency, allow_network=False, config_loader=config_loader)
    charge_f = optional_float(charge)
    if charge_f is None:
        return {
            "spent": None,
            "currency": code,
            "spent_rub": None,
            "fx_rate_to_rub": None,
            "net_profit": None,
            "charge_known": False,
        }
    spent_rub, rate = convert_to_rub(
        charge_f,
        code,
        allow_network=allow_network,
        now_ts=now_ts,
        ttl_seconds=ttl_seconds,
        http_get=http_get,
        config_loader=config_loader,
    )
    net_profit = round(price_f - spent_rub, 2) if price_f is not None and spent_rub is not None else None
    return {
        "spent": charge_f,
        "currency": code,
        "spent_rub": spent_rub,
        "fx_rate_to_rub": rate,
        "net_profit": net_profit,
        "charge_known": True,
    }
