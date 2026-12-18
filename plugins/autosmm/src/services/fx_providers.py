"""Currency normalization and network FX rate providers using Decimal precision."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from ..models import optional_decimal

logger = logging.getLogger("FPC.autosmm")

FX_REQUEST_TIMEOUT_SECONDS = 4
CBR_JSON_URL = "https://www.cbr-xml-daily.ru/daily_json.js"
CBR_XML_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
OPEN_ER_RUB_URL = "https://open.er-api.com/v6/latest/RUB"

ROUNDING_MODE = ROUND_HALF_UP
FX_RATE_QUANTUM = Decimal("0.000001")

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


def normalize_currency_code(currency: Any) -> str:
    """Normalize currency symbols and aliases to canonical uppercase codes."""
    raw = str(currency or "").strip().upper()
    if not raw:
        return "RUB"
    return _CURRENCY_ALIASES.get(raw, raw)


def _parse_nominal(raw_nominal: Any) -> Optional[Decimal]:
    """Parse an FX provider nominal, defaulting empty fields to 1 while rejecting invalid values."""
    if raw_nominal is None or (isinstance(raw_nominal, str) and not raw_nominal.strip()):
        return Decimal("1")
    parsed = optional_decimal(raw_nominal)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def fetch_rates_cbr_json(http_get: Callable[..., Any]) -> Optional[Dict[str, Decimal]]:
    """Fetch RUB exchange rates from CBR daily JSON endpoint."""
    resp = http_get(CBR_JSON_URL, timeout=FX_REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json()
    valutes = payload.get("Valute") if isinstance(payload, dict) else None
    if not isinstance(valutes, dict):
        return None
    rates: Dict[str, Decimal] = {"RUB": Decimal("1")}
    for code, entry in valutes.items():
        if not isinstance(entry, dict):
            continue
        nominal = _parse_nominal(entry.get("Nominal"))
        value = optional_decimal(entry.get("Value"))
        if nominal is not None and value is not None and value > 0:
            rates[normalize_currency_code(code)] = (value / nominal).quantize(
                FX_RATE_QUANTUM,
                rounding=ROUNDING_MODE,
            )
    return rates if len(rates) > 1 else None


def fetch_rates_cbr_xml(http_get: Callable[..., Any]) -> Optional[Dict[str, Decimal]]:
    """Fetch RUB exchange rates from CBR daily XML endpoint."""
    resp = http_get(CBR_XML_URL, timeout=FX_REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    rates: Dict[str, Decimal] = {"RUB": Decimal("1")}
    for node in root.findall("Valute"):
        code_el = node.find("CharCode")
        nom_el = node.find("Nominal")
        val_el = node.find("Value")
        if code_el is None or val_el is None or not code_el.text or not val_el.text:
            continue
        nominal = _parse_nominal(nom_el.text if nom_el is not None else None)
        value = optional_decimal(val_el.text)
        if nominal is not None and value is not None and value > 0:
            rates[normalize_currency_code(code_el.text)] = (value / nominal).quantize(
                FX_RATE_QUANTUM,
                rounding=ROUNDING_MODE,
            )
    return rates if len(rates) > 1 else None


def fetch_rates_open_er(http_get: Callable[..., Any]) -> Optional[Dict[str, Decimal]]:
    """Fetch RUB exchange rates from Open Exchange Rates fallback API."""
    resp = http_get(OPEN_ER_RUB_URL, timeout=FX_REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json()
    raw_rates = payload.get("rates") if isinstance(payload, dict) else None
    if not isinstance(raw_rates, dict):
        return None
    rates: Dict[str, Decimal] = {"RUB": Decimal("1")}
    for code, per_rub in raw_rates.items():
        per_rub_dec = optional_decimal(per_rub)
        if per_rub_dec is not None and per_rub_dec > 0:
            rates[normalize_currency_code(code)] = (Decimal("1") / per_rub_dec).quantize(
                FX_RATE_QUANTUM,
                rounding=ROUNDING_MODE,
            )
    return rates if len(rates) > 1 else None


FxProvider = Tuple[str, Callable[[Callable[..., Any]], Optional[Dict[str, Decimal]]]]

DEFAULT_FX_PROVIDERS: Tuple[FxProvider, ...] = (
    ("cbr_json", fetch_rates_cbr_json),
    ("cbr_xml", fetch_rates_cbr_xml),
    ("open_er_api", fetch_rates_open_er),
)


def fetch_rates_from_providers(
    http_get: Callable[..., Any],
    providers: Tuple[FxProvider, ...] = DEFAULT_FX_PROVIDERS,
) -> Tuple[Optional[str], Optional[Dict[str, Decimal]]]:
    """Query configured FX providers in order and return the first non-empty rate table."""
    for source_name, fetcher in providers:
        try:
            rates = fetcher(http_get)
        except (requests.RequestException, ET.ParseError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            logger.debug(f"FX провайдер {source_name} недоступен: {exc}")
            continue
        if rates and len(rates) > 1:
            normalized = dict(rates)
            normalized["RUB"] = Decimal("1")
            return source_name, normalized
    return None, None
