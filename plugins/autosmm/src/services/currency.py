"""Financial currency conversion and order profit calculation with Decimal precision."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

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

    rub_amount: Optional[Decimal]
    fx_rate: Optional[Decimal]
    is_stale: bool = False
    fetched_at: Optional[float] = None


@dataclass(frozen=True, slots=True)
class ProfitCalculation:
    """Decimal profit calculation breakdown for a single order."""

    spent: Optional[Decimal]
    currency: str
    sale_currency: str
    spent_rub: Optional[Decimal]
    revenue_rub: Optional[Decimal]
    fx_rate_to_rub: Optional[Decimal]
    net_profit: Optional[Decimal]
    charge_known: bool
    sale_price_known: bool
    fx_is_stale: bool = False
    fx_fetched_at: Optional[float] = None
    is_estimated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Serialize Decimal calculation into the standard float/JSON dict contract."""
        return {
            "spent": float(self.spent) if self.spent is not None else None,
            "currency": self.currency,
            "sale_currency": self.sale_currency,
            "spent_rub": float(self.spent_rub) if self.spent_rub is not None else None,
            "revenue_rub": float(self.revenue_rub) if self.revenue_rub is not None else None,
            "fx_rate_to_rub": float(self.fx_rate_to_rub) if self.fx_rate_to_rub is not None else None,
            "net_profit": float(self.net_profit) if self.net_profit is not None else None,
            "charge_known": self.charge_known,
            "sale_price_known": self.sale_price_known,
            "fx_is_stale": self.fx_is_stale,
            "fx_fetched_at": self.fx_fetched_at,
            "is_estimated": self.is_estimated,
        }


def _resolve_service(fx_service: Optional[FxRateService]) -> FxRateService:
    return fx_service if fx_service is not None else _DEFAULT_FX_SERVICE


def refresh_fx_rates(
    *,
    now_ts: Optional[float] = None,
    mono_now: Optional[float] = None,
    http_get: Optional[Callable[..., Any]] = None,
    wait_timeout: Optional[float] = None,
    fx_service: Optional[FxRateService] = None,
) -> Optional[Dict[str, float]]:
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


def reset_memory_cache(*, fx_service: Optional[FxRateService] = None) -> None:
    """Clear only the in-memory FX cache (useful for isolated tests)."""
    _resolve_service(fx_service).reset_memory_cache()


def get_rate_quote_to_rub(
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
    fx_service: Optional[FxRateService] = None,
) -> Optional[FxRateQuote]:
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
    now_ts: Optional[float] = None,
    mono_now: Optional[float] = None,
    ttl_seconds: Optional[int] = None,
    max_stale_seconds: Optional[int] = None,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    wait_timeout: Optional[float] = None,
    fx_service: Optional[FxRateService] = None,
) -> Tuple[Optional[float], bool]:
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
    now_ts: Optional[float] = None,
    mono_now: Optional[float] = None,
    ttl_seconds: Optional[int] = None,
    max_stale_seconds: Optional[int] = None,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    wait_timeout: Optional[float] = None,
    fx_service: Optional[FxRateService] = None,
) -> Optional[float]:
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
    now_ts: Optional[float] = None,
    mono_now: Optional[float] = None,
    ttl_seconds: Optional[int] = None,
    max_stale_seconds: Optional[int] = None,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    wait_timeout: Optional[float] = None,
    fx_service: Optional[FxRateService] = None,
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
    now_ts: Optional[float] = None,
    ttl_seconds: Optional[int] = None,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
) -> Tuple[Optional[float], Optional[float]]:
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
    now_ts: Optional[float],
    mono_now: Optional[float],
    ttl_seconds: Optional[int],
    max_stale_seconds: Optional[int],
    http_get: Optional[Callable[..., Any]],
    config_loader: Callable[[], Mapping[str, Any]],
    wait_timeout: Optional[float],
    fx_service: Optional[FxRateService],
) -> Dict[str, Optional[FxRateQuote]]:
    if fx_service is None and (
        get_rate_to_rub is not _ORIG_GET_RATE_TO_RUB
        or get_rate_to_rub_with_status is not _ORIG_GET_RATE_TO_RUB_WITH_STATUS
    ):
        quotes: Dict[str, Optional[FxRateQuote]] = {}
        for code in requested:
            if code == "RUB":
                quotes[code] = FxRateQuote(rate=Decimal("1"), is_stale=False, fetched_at=None, source="identity")
                continue
            if get_rate_to_rub is not _ORIG_GET_RATE_TO_RUB:
                raw_rate = get_rate_to_rub(
                    code,
                    allow_network=needs_network,
                    now_ts=now_ts,
                    ttl_seconds=ttl_seconds,
                    http_get=http_get,
                    config_loader=config_loader,
                )
                is_stale = False
            else:
                raw_rate, is_stale = get_rate_to_rub_with_status(
                    code,
                    allow_network=needs_network,
                    now_ts=now_ts,
                    ttl_seconds=ttl_seconds,
                    http_get=http_get,
                    config_loader=config_loader,
                )
            rate_dec = optional_decimal(raw_rate)
            quotes[code] = (
                FxRateQuote(rate=rate_dec, is_stale=bool(is_stale), fetched_at=None, source="patched")
                if rate_dec is not None and rate_dec > 0
                else None
            )
        return quotes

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
    now_ts: Optional[float] = None,
    mono_now: Optional[float] = None,
    ttl_seconds: Optional[int] = None,
    max_stale_seconds: Optional[int] = None,
    http_get: Optional[Callable[..., Any]] = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
    wait_timeout: Optional[float] = None,
    sale_currency: Any = "RUB",
    fx_service: Optional[FxRateService] = None,
) -> ProfitCalculation:
    """Resolve one FX snapshot for both order legs and compute Decimal RUB profit."""
    charge_code = normalize_currency_code(currency)
    sale_code = normalize_currency_code(sale_currency)
    price_dec = optional_decimal(lot_price_rub)
    charge_dec = optional_decimal(charge)

    if charge_dec is None:
        return ProfitCalculation(
            spent=None,
            currency=charge_code,
            sale_currency=sale_code,
            spent_rub=None,
            revenue_rub=None,
            fx_rate_to_rub=None,
            net_profit=None,
            charge_known=False,
            sale_price_known=price_dec is not None,
        )

    requested = {charge_code}
    if price_dec is not None:
        requested.add(sale_code)

    needs_network = allow_network and (
        (charge_code != "RUB" and charge_dec != 0)
        or (price_dec is not None and sale_code != "RUB" and price_dec != 0)
    )
    quotes = _resolve_profit_quotes(
        requested,
        needs_network=needs_network,
        now_ts=now_ts,
        mono_now=mono_now,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        http_get=http_get,
        config_loader=config_loader,
        wait_timeout=wait_timeout,
        fx_service=fx_service,
    )

    charge_quote = quotes.get(charge_code)
    sale_quote = quotes.get(sale_code) if price_dec is not None else None
    used_quotes = []

    if charge_dec == 0:
        spent_rub_exact: Optional[Decimal] = Decimal("0")
        fx_rate_to_rub: Optional[Decimal] = charge_quote.rate if charge_quote is not None else None
    elif charge_code == "RUB":
        spent_rub_exact = charge_dec
        fx_rate_to_rub = Decimal("1")
    elif charge_quote is not None and charge_quote.rate > 0:
        spent_rub_exact = charge_dec * charge_quote.rate
        fx_rate_to_rub = charge_quote.rate
        used_quotes.append(charge_quote)
    else:
        spent_rub_exact = None
        fx_rate_to_rub = None

    if price_dec is None:
        revenue_rub_exact: Optional[Decimal] = None
    elif price_dec == 0:
        revenue_rub_exact = Decimal("0")
    elif sale_code == "RUB":
        revenue_rub_exact = price_dec
    elif sale_quote is not None and sale_quote.rate > 0:
        revenue_rub_exact = price_dec * sale_quote.rate
        used_quotes.append(sale_quote)
    else:
        revenue_rub_exact = None

    spent_rub = (
        spent_rub_exact.quantize(RUB_AMOUNT_QUANTUM, rounding=ROUNDING_MODE)
        if spent_rub_exact is not None
        else None
    )
    revenue_rub = (
        revenue_rub_exact.quantize(RUB_AMOUNT_QUANTUM, rounding=ROUNDING_MODE)
        if revenue_rub_exact is not None
        else None
    )
    net_profit = (
        (revenue_rub_exact - spent_rub_exact).quantize(PROFIT_QUANTUM, rounding=ROUNDING_MODE)
        if revenue_rub_exact is not None and spent_rub_exact is not None
        else None
    )

    fx_is_stale = any(q.is_stale for q in used_quotes)
    fetched_timestamps = [q.fetched_at for q in used_quotes if q.fetched_at is not None]
    fx_fetched_at = min(fetched_timestamps) if fetched_timestamps else None
    is_estimated = net_profit is not None and fx_is_stale

    return ProfitCalculation(
        spent=charge_dec,
        currency=charge_code,
        sale_currency=sale_code,
        spent_rub=spent_rub,
        revenue_rub=revenue_rub,
        fx_rate_to_rub=fx_rate_to_rub,
        net_profit=net_profit,
        charge_known=True,
        sale_price_known=price_dec is not None,
        fx_is_stale=fx_is_stale,
        fx_fetched_at=fx_fetched_at,
        is_estimated=is_estimated,
    )


def compute_order_profit_rub(
    lot_price_rub: Any,
    charge: Any,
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
    sale_currency: Any = "RUB",
    fx_service: Optional[FxRateService] = None,
) -> Dict[str, Any]:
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
