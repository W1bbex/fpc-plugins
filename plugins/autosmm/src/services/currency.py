"""Financial currency conversion and order profit calculation with Decimal precision."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import requests

from ..models import optional_decimal
from ..storage.storage import load_config
from .fx_providers import (
    CBR_JSON_URL,
    CBR_XML_URL,
    FX_REQUEST_TIMEOUT_SECONDS,
    OPEN_ER_RUB_URL,
    normalize_currency_code,
)
from .fx_rates import (
    DEFAULT_FX_CACHE_TTL_SECONDS,
    DEFAULT_FX_MAX_STALE_SECONDS,
    FX_NEGATIVE_CACHE_TTL_SECONDS,
    FX_REFRESH_WAIT_TIMEOUT_SECONDS,
    FX_STATE_KEY,
    FxRateQuote,
    FxRateService,
)
from .profit_calc import (
    ProfitCalculation as ProfitCalculation,
)
from .profit_calc import (
    build_patched_rate_quotes,
    compute_profit_from_quotes,
)

ROUNDING_MODE = ROUND_HALF_UP
RUB_AMOUNT_QUANTUM = Decimal("0.0001")
PROFIT_QUANTUM = Decimal("0.01")

_DEFAULT_FX_SERVICE = FxRateService()

__all__ = [
    "CBR_JSON_URL",
    "CBR_XML_URL",
    "ConversionResult",
    "DEFAULT_FX_CACHE_TTL_SECONDS",
    "DEFAULT_FX_MAX_STALE_SECONDS",
    "FX_NEGATIVE_CACHE_TTL_SECONDS",
    "FX_REFRESH_WAIT_TIMEOUT_SECONDS",
    "FX_REQUEST_TIMEOUT_SECONDS",
    "FX_STATE_KEY",
    "FxRateQuote",
    "FxRateService",
    "OPEN_ER_RUB_URL",
    "PROFIT_QUANTUM",
    "ProfitCalculation",
    "ROUNDING_MODE",
    "RUB_AMOUNT_QUANTUM",
    "compute_order_profit_decimal",
    "compute_order_profit_rub",
    "convert_to_rub",
    "convert_to_rub_with_status",
    "get_rate_quote_to_rub",
    "get_rate_to_rub",
    "get_rate_to_rub_with_status",
    "normalize_currency_code",
    "refresh_fx_rates",
    "requests",
    "reset_memory_cache",
]


@dataclass(frozen=True, slots=True)
class ConversionResult:
    """Result of converting an amount to RUB with FX staleness metadata."""

    rub_amount: Decimal | None
    fx_rate: Decimal | None
    is_stale: bool = False
    fetched_at: float | None = None


def _resolve_service(fx_service: FxRateService | None) -> FxRateService:
    return fx_service if fx_service is not None else _DEFAULT_FX_SERVICE


def refresh_fx_rates(
    *,
    now_ts: float | None = None,
    mono_now: float | None = None,
    http_get: Callable[..., Any] | None = None,
    wait_timeout: float | None = None,
    fx_service: FxRateService | None = None,
) -> dict[str, float] | None:
    """Fetch fresh RUB exchange rates across configured providers and cache them."""
    rates = _resolve_service(fx_service).refresh_rates(
        now_ts=now_ts,
        mono_now=mono_now,
        http_get=http_get,
        wait_timeout=wait_timeout,
    )
    if not rates:
        return None
    return {code: float(val) for code, val in rates.items()}


def reset_memory_cache(*, fx_service: FxRateService | None = None) -> None:
    """Clear only the in-memory FX cache (useful for isolated tests)."""
    _resolve_service(fx_service).reset_memory_cache()


def get_rate_quote_to_rub(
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
    fx_service: FxRateService | None = None,
) -> FxRateQuote | None:
    """Resolve full RUB FX quote with Decimal precision and staleness metadata."""
    return _resolve_service(fx_service).get_quote(
        currency,
        allow_network=allow_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
    )


def get_rate_to_rub_with_status(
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
    fx_service: FxRateService | None = None,
) -> tuple[float | None, bool]:
    """Return `(rate_to_rub, is_stale)`, triggering non-blocking background refresh on stale cache."""
    quote = get_rate_quote_to_rub(
        currency,
        allow_network=allow_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
        fx_service=fx_service,
    )
    if quote is None:
        return None, False
    return float(quote.rate), quote.is_stale


_ORIG_GET_RATE_TO_RUB_WITH_STATUS = get_rate_to_rub_with_status


def get_rate_to_rub(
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
    fx_service: FxRateService | None = None,
) -> float | None:
    """Return RUB cost of 1 currency unit, using manual config, fresh cache, network, or stale cache."""
    rate, _is_stale = get_rate_to_rub_with_status(
        currency,
        allow_network=allow_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
        fx_service=fx_service,
    )
    return rate


_ORIG_GET_RATE_TO_RUB = get_rate_to_rub


def convert_to_rub_with_status(
    amount: Any,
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
    fx_service: FxRateService | None = None,
) -> ConversionResult:
    """Convert an amount to RUB using Decimal precision while preserving FX staleness."""
    amount_dec = optional_decimal(amount)
    if amount_dec is None:
        return ConversionResult(rub_amount=None, fx_rate=None, is_stale=False, fetched_at=None)

    code = normalize_currency_code(currency)
    if code == "RUB":
        return ConversionResult(
            rub_amount=amount_dec.quantize(RUB_AMOUNT_QUANTUM, rounding=ROUNDING_MODE),
            fx_rate=Decimal("1"),
            is_stale=False,
            fetched_at=None,
        )

    is_zero = amount_dec == 0
    quote = get_rate_quote_to_rub(
        code,
        allow_network=False if is_zero else allow_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
        fx_service=fx_service,
    )
    if is_zero:
        return ConversionResult(
            rub_amount=Decimal("0"),
            fx_rate=quote.rate if quote is not None else None,
            is_stale=False,
            fetched_at=quote.fetched_at if quote is not None else None,
        )
    if quote is None or quote.rate <= 0:
        return ConversionResult(rub_amount=None, fx_rate=None, is_stale=False, fetched_at=None)

    converted = (amount_dec * quote.rate).quantize(RUB_AMOUNT_QUANTUM, rounding=ROUNDING_MODE)
    return ConversionResult(
        rub_amount=converted,
        fx_rate=quote.rate,
        is_stale=quote.is_stale,
        fetched_at=quote.fetched_at,
    )


def convert_to_rub(
    amount: Any,
    currency: Any,
    *,
    allow_network: bool = True,
    now_ts: float | None = None,
    ttl_seconds: int | None = None,
    http_get: Callable[..., Any] | None = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
) -> tuple[float | None, float | None]:
    """Convert a validated amount in `currency` to RUB, returning `(rub_amount, fx_rate)`."""
    amount_dec = optional_decimal(amount)
    if amount_dec is None:
        return None, None

    code = normalize_currency_code(currency)
    if code == "RUB":
        return float(amount_dec.quantize(RUB_AMOUNT_QUANTUM, rounding=ROUNDING_MODE)), 1.0

    is_zero = amount_dec == 0
    rate = get_rate_to_rub(
        code,
        allow_network=False if is_zero else allow_network,
        now_ts=now_ts,
        ttl_seconds=ttl_seconds,
        http_get=http_get,
        config_loader=config_loader,
    )
    rate_dec = optional_decimal(rate)
    if is_zero:
        valid_rate = float(rate_dec) if rate_dec is not None and rate_dec > 0 else None
        return 0.0, valid_rate
    if rate_dec is None or rate_dec <= 0:
        return None, None
    converted = (amount_dec * rate_dec).quantize(RUB_AMOUNT_QUANTUM, rounding=ROUNDING_MODE)
    return float(converted), float(rate_dec)


def _resolve_profit_quotes(
    requested: set[str],
    *,
    needs_network: bool,
    now_ts: float | None,
    mono_now: float | None,
    ttl_seconds: int | None,
    max_stale_seconds: int | None,
    http_get: Callable[..., Any] | None,
    config_loader: Callable[[], Mapping[str, Any]],
    wait_timeout: float | None,
    fx_service: FxRateService | None,
) -> dict[str, FxRateQuote | None]:
    if fx_service is None and (
        get_rate_to_rub is not _ORIG_GET_RATE_TO_RUB
        or get_rate_to_rub_with_status is not _ORIG_GET_RATE_TO_RUB_WITH_STATUS
    ):
        return build_patched_rate_quotes(
            requested,
            use_plain_get=get_rate_to_rub is not _ORIG_GET_RATE_TO_RUB,
            get_plain=get_rate_to_rub,
            get_with_status=get_rate_to_rub_with_status,
            optional_decimal_fn=optional_decimal,
            kwargs={
                "allow_network": needs_network,
                "now_ts": now_ts,
                "ttl_seconds": ttl_seconds,
                "http_get": http_get,
                "config_loader": config_loader,
            },
        )
    return _resolve_service(fx_service).resolve_quotes(
        requested,
        allow_network=needs_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
    )


def compute_order_profit_decimal(
    lot_price_rub: Any,
    charge: Any,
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
    sale_currency: Any = "RUB",
    fx_service: FxRateService | None = None,
) -> ProfitCalculation:
    """Resolve one FX snapshot for both order legs and compute Decimal RUB profit."""
    charge_code = normalize_currency_code(currency)
    sale_code = normalize_currency_code(sale_currency)
    price_dec = optional_decimal(lot_price_rub)
    charge_dec = optional_decimal(charge)
    if charge_dec is None:
        return ProfitCalculation(
            spent=None, currency=charge_code, sale_currency=sale_code,
            spent_rub=None, revenue_rub=None, fx_rate_to_rub=None, net_profit=None,
            charge_known=False, sale_price_known=price_dec is not None,
        )
    requested = {charge_code} | ({sale_code} if price_dec is not None else set())
    needs_network = allow_network and (
        (charge_code != "RUB" and charge_dec != 0)
        or (price_dec is not None and sale_code != "RUB" and price_dec != 0)
    )
    quotes = _resolve_profit_quotes(
        requested, needs_network=needs_network, now_ts=now_ts, mono_now=mono_now,
        ttl_seconds=ttl_seconds, max_stale_seconds=max_stale_seconds, http_get=http_get,
        config_loader=config_loader, wait_timeout=wait_timeout, fx_service=fx_service,
    )
    return compute_profit_from_quotes(
        price_dec=price_dec, charge_dec=charge_dec, charge_code=charge_code, sale_code=sale_code,
        quotes=quotes, rub_quantum=RUB_AMOUNT_QUANTUM, profit_quantum=PROFIT_QUANTUM, rounding_mode=ROUNDING_MODE,
    )


def compute_order_profit_rub(
    lot_price_rub: Any,
    charge: Any,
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
    sale_currency: Any = "RUB",
    fx_service: FxRateService | None = None,
) -> dict[str, Any]:
    """Convert panel charge and order price to RUB and calculate net profit."""
    return compute_order_profit_decimal(
        lot_price_rub,
        charge,
        currency,
        allow_network=allow_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
        sale_currency=sale_currency,
        fx_service=fx_service,
    ).to_dict()
