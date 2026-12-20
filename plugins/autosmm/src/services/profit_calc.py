"""Decimal-precision order profit computation from resolved FX rate quotes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .fx_rates import FxRateQuote


@dataclass(frozen=True, slots=True)
class ProfitCalculation:
    """Decimal profit calculation breakdown for a single order."""

    spent: Decimal | None
    currency: str
    sale_currency: str
    spent_rub: Decimal | None
    revenue_rub: Decimal | None
    fx_rate_to_rub: Decimal | None
    net_profit: Decimal | None
    charge_known: bool
    sale_price_known: bool
    fx_is_stale: bool = False
    fx_fetched_at: float | None = None
    is_estimated: bool = False

    def to_dict(self) -> dict[str, Any]:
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


def _convert_leg_to_rub(
    amount: Decimal | None,
    code: str,
    quote: FxRateQuote | None,
) -> tuple[Decimal | None, Decimal | None, FxRateQuote | None]:
    if amount is None:
        return None, None, None
    if amount == 0:
        return Decimal("0"), (quote.rate if quote is not None else None), None
    if code == "RUB":
        return amount, Decimal("1"), None
    if quote is not None and quote.rate > 0:
        return amount * quote.rate, quote.rate, quote
    return None, None, None


def compute_profit_from_quotes(
    *,
    price_dec: Decimal | None,
    charge_dec: Decimal,
    charge_code: str,
    sale_code: str,
    quotes: Mapping[str, FxRateQuote | None],
    rub_quantum: Decimal,
    profit_quantum: Decimal,
    rounding_mode: str,
) -> ProfitCalculation:
    """Compute quantized RUB spend, revenue, and net profit from a pre-fetched FX quote snapshot."""
    spent_rub_exact, fx_rate_to_rub, charge_used = _convert_leg_to_rub(
        charge_dec, charge_code, quotes.get(charge_code),
    )
    revenue_rub_exact, _sale_rate, sale_used = _convert_leg_to_rub(
        price_dec, sale_code, quotes.get(sale_code) if price_dec is not None else None,
    )
    used_quotes = [q for q in (charge_used, sale_used) if q is not None]
    spent_rub = spent_rub_exact.quantize(rub_quantum, rounding=rounding_mode) if spent_rub_exact is not None else None
    revenue_rub = revenue_rub_exact.quantize(rub_quantum, rounding=rounding_mode) if revenue_rub_exact is not None else None
    net_profit = (
        (revenue_rub_exact - spent_rub_exact).quantize(profit_quantum, rounding=rounding_mode)
        if revenue_rub_exact is not None and spent_rub_exact is not None
        else None
    )
    fx_is_stale = any(q.is_stale for q in used_quotes)
    fetched_timestamps = [q.fetched_at for q in used_quotes if q.fetched_at is not None]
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
        fx_fetched_at=min(fetched_timestamps) if fetched_timestamps else None,
        is_estimated=net_profit is not None and fx_is_stale,
    )


def build_patched_rate_quotes(
    requested: set[str],
    *,
    use_plain_get: bool,
    get_plain: Callable[..., Any],
    get_with_status: Callable[..., Any],
    optional_decimal_fn: Callable[[Any], Decimal | None],
    kwargs: dict[str, Any],
) -> dict[str, FxRateQuote | None]:
    """Build FxRateQuote mapping when a caller monkeypatched legacy rate lookup helpers."""
    quotes: dict[str, FxRateQuote | None] = {}
    for code in requested:
        if code == "RUB":
            quotes[code] = FxRateQuote(rate=Decimal("1"), is_stale=False, fetched_at=None, source="identity")
            continue
        if use_plain_get:
            raw_rate, is_stale = get_plain(code, **kwargs), False
        else:
            raw_rate, is_stale = get_with_status(code, **kwargs)
        rate_dec = optional_decimal_fn(raw_rate)
        quotes[code] = (
            FxRateQuote(rate=rate_dec, is_stale=bool(is_stale), fetched_at=None, source="patched")
            if rate_dec is not None and rate_dec > 0
            else None
        )
    return quotes
