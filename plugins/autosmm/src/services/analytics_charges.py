"""Order spend, FX-to-RUB normalization, and net-profit update helpers."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from .. import runtime as rt
from ..models import optional_float, safe_float, safe_int
from ..storage.storage import (
    ORDERS_LOCK,
    get_order_data,
    load_orders_data,
    load_orders_log,
    save_orders_data,
    save_orders_log,
    update_order_fields,
)
from .currency import convert_to_rub, normalize_currency_code

logger = logging.getLogger("FPC.autosmm")


def resolve_sale_revenue_rub(
    order: Mapping[str, Any],
    config_loader: Any = None,
) -> float | None:
    """Convert an order's FunPay sale price into RUB without triggering network I/O."""
    revenue = safe_float(order.get("summa"), 0.0)
    if config_loader is not None:
        rub, _ = convert_to_rub(revenue, order.get("sale_currency"), allow_network=False, config_loader=config_loader)
        return rub
    rub, _ = convert_to_rub(revenue, order.get("sale_currency"), allow_network=False)
    return rub


def resolve_charge_fx(
    spent_f: float,
    currency_str: str,
    spent_rub: float | None,
    fx_rate_to_rub: float | None,
) -> tuple[float | None, float | None]:
    """Resolve RUB charge amount and effective FX rate without performing network calls."""
    if spent_rub is not None:
        return round(safe_float(spent_rub, 0.0), 4), fx_rate_to_rub
    if currency_str == "RUB":
        return round(spent_f, 4), 1.0
    if abs(spent_f) < 1e-12:
        return 0.0, fx_rate_to_rub
    return convert_to_rub(spent_f, currency_str, allow_network=False)


def apply_charge_and_net(
    record: dict[str, Any],
    spent_f: float,
    currency: str,
    net_profit: float | None,
    *,
    spent_rub: float | None = None,
    fx_rate_to_rub: float | None = None,
) -> None:
    """Write normalized spend, RUB conversion, and profit fields onto one order dict."""
    norm_cur = normalize_currency_code(currency or "USD")
    resolved_rub, resolved_rate = resolve_charge_fx(spent_f, norm_cur, spent_rub, fx_rate_to_rub)
    record["spent"] = spent_f
    record["currency"] = norm_cur
    if resolved_rub is not None:
        record["spent_rub"] = resolved_rub
    else:
        record.pop("spent_rub", None)
    if resolved_rate is not None:
        record["fx_rate_to_rub"] = resolved_rate
    else:
        record.pop("fx_rate_to_rub", None)

    if net_profit is not None:
        parsed_profit = optional_float(net_profit)
        if parsed_profit is not None:
            record["chistota"] = parsed_profit
        else:
            logger.debug(f"Invalid net_profit '{net_profit}'")
    else:
        revenue_rub = resolve_sale_revenue_rub(record)
        record["chistota"] = (
            round(revenue_rub - resolved_rub, 2)
            if revenue_rub is not None and resolved_rub is not None
            else 0.0
        )


def build_order_charge_fields(
    summa: Any,
    spent: float | None,
    currency: str = "USD",
    net_profit: float | None = None,
    *,
    spent_rub: float | None = None,
    fx_rate_to_rub: float | None = None,
    fallback_chistota: float = 0.0,
    charge_known: bool | None = None,
    sale_currency: Any = "RUB",
) -> dict[str, Any]:
    """Compute normalized spend, RUB conversion, and net profit fields for an order."""
    currency_str = normalize_currency_code(currency or "USD")
    parsed_spent = optional_float(spent)
    if charge_known is False or parsed_spent is None:
        return {
            "spent": 0.0,
            "currency": currency_str,
            "chistota": 0.0,
            "spent_rub": None,
            "fx_rate_to_rub": None,
            "charge_known": False,
        }
    spent_f = parsed_spent
    resolved_rub, resolved_rate = resolve_charge_fx(spent_f, currency_str, spent_rub, fx_rate_to_rub)
    if net_profit is not None:
        chistota_val = safe_float(net_profit, fallback_chistota)
    else:
        revenue_rub = resolve_sale_revenue_rub({"summa": summa, "sale_currency": sale_currency})
        chistota_val = (
            round(revenue_rub - resolved_rub, 2)
            if revenue_rub is not None and resolved_rub is not None
            else 0.0
        )
    return {
        "spent": spent_f,
        "currency": currency_str,
        "chistota": chistota_val,
        "spent_rub": resolved_rub,
        "fx_rate_to_rub": resolved_rate,
        "charge_known": True if charge_known is None else bool(charge_known),
    }


def _update_sqlite_order_charge(
    order_id_funpay: str,
    spent_f: float,
    currency_str: str,
    net_profit: float | None,
    *,
    resolved_rub: float | None,
    resolved_rate: float | None,
    request_seq: int | None,
) -> None:
    with ORDERS_LOCK:
        existing = get_order_data(str(order_id_funpay))
        if existing is None:
            return
        last_seq = safe_int(existing.get("status_applied_seq")) or 0
        if request_seq is not None and request_seq < last_seq:
            return
        update_fields = build_order_charge_fields(
            existing.get("summa"),
            spent_f,
            currency=currency_str,
            net_profit=net_profit,
            spent_rub=resolved_rub,
            fx_rate_to_rub=resolved_rate,
            fallback_chistota=safe_float(existing.get("chistota"), 0.0),
            sale_currency=existing.get("sale_currency"),
        )
        update_order_fields(str(order_id_funpay), **update_fields)


def _apply_to_matching_order(
    items: Any,
    order_id_funpay: str,
    spent_f: float,
    currency_str: str,
    net_profit: float | None,
    resolved_rub: float | None,
    resolved_rate: float | None,
) -> bool:
    if not isinstance(items, list):
        return False
    for rec in items:
        if str(rec.get("order_id")) == str(order_id_funpay):
            apply_charge_and_net(
                rec, spent_f, currency_str, net_profit,
                spent_rub=resolved_rub, fx_rate_to_rub=resolved_rate,
            )
            return True
    return False


def update_order_charge_and_net_impl(
    order_id_funpay: str,
    spent: float,
    currency: str = "USD",
    net_profit: float | None = None,
    *,
    spent_rub: float | None = None,
    fx_rate_to_rub: float | None = None,
    request_seq: int | None = None,
    order_store: Any = None,
    load_log: Any = None,
    write_log: Any = None,
) -> None:
    """Update `spent`, `spent_rub`, `currency`, and `chistota` for an order atomically."""
    if isinstance(currency, (int, float)) and not isinstance(currency, bool) and net_profit is None:
        net_profit = float(currency)
        currency = "USD"
    currency_str = normalize_currency_code(currency if isinstance(currency, str) else "USD")
    spent_f = safe_float(spent, 0.0)
    resolved_rub, resolved_rate = resolve_charge_fx(spent_f, currency_str, spent_rub, fx_rate_to_rub)

    if order_store is None and load_log is None and write_log is None:
        _update_sqlite_order_charge(
            order_id_funpay, spent_f, currency_str, net_profit,
            resolved_rub=resolved_rub, resolved_rate=resolved_rate, request_seq=request_seq,
        )
        return

    lock = getattr(order_store, "ORDERS_LOCK", ORDERS_LOCK) if order_store is not None else ORDERS_LOCK
    load_od = order_store.load_orders_data if order_store is not None else load_orders_data
    save_od = order_store.save_orders_data if order_store is not None else save_orders_data
    log_loader = load_log if load_log is not None else load_orders_log
    orders_path = getattr(order_store, "ORDERS_PATH", rt.PATHS.orders_path) if order_store is not None else rt.PATHS.orders_path

    with lock:
        orders_data = load_od()
        if _apply_to_matching_order(orders_data, order_id_funpay, spent_f, currency_str, net_profit, resolved_rub, resolved_rate):
            save_od(orders_data)
        try:
            orders_list = log_loader()
            if _apply_to_matching_order(orders_list, order_id_funpay, spent_f, currency_str, net_profit, resolved_rub, resolved_rate):
                if write_log is not None:
                    write_log(orders_path, orders_list)
                else:
                    save_orders_log(orders_list)
        except Exception:
            rt.logger.exception(f"Failed updating spent/chistota in orders log #{order_id_funpay}")
