"""Order revenue, spend, and net-profit analytics helpers for AutoSMM."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .. import runtime as rt
from ..core.panel_status_parser import normalize_runtime_status
from ..models import (
    get_effective_funpay_status,
    is_order_refundedish,
    is_refunded_funpay_status,
    optional_float,
    safe_float,
    safe_int,
)
from ..storage.storage import (
    load_config,
    load_orders_data,
)
from .analytics_charges import (
    build_order_charge_fields as build_order_charge_fields,
)
from .analytics_charges import (
    resolve_sale_revenue_rub as _resolve_sale_revenue_rub,
)
from .analytics_charges import (
    update_order_charge_and_net_impl as _analytics_update_order_charge_and_net,
)
from .analytics_format import (
    format_analytics_summary as _analytics_format_analytics,
)
from .currency import convert_to_rub, normalize_currency_code

logger = logging.getLogger("FPC.autosmm")

_DATE_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_dt(s: str) -> datetime | None:
    try:
        return datetime.strptime(s, _DATE_FMT)
    except (ValueError, TypeError):
        return None


def _coerce_int(v: Any) -> int | None:
    return safe_int(v)


def _period_info(period: str) -> tuple[str, int | None, str]:
    """Return `(normalized_period, seconds_window_or_None, title_label)`."""
    p = (period or "24h").strip().lower()
    if p in ("day", "24", "24ч", "24h"):
        return "24h", 86400, "24ч"
    if p in ("week", "7", "7д", "7d"):
        return "7d", 604800, "7д"
    if p in ("month", "30", "30д", "30d"):
        return "30d", 2592000, "30д"
    if p in ("all", "all_time", "всё", "все", "∞", "infinity"):
        return "all", None, "∞ всё"
    return "24h", 86400, "24ч"


def _filter_by_period(items: list[dict[str, Any]], period: str) -> tuple[str, list[dict[str, Any]]]:
    """Filter items by Unix `created_at`; orders without `created_at` appear only in `all`."""
    _norm, window, label = _period_info(period)
    if window is None:
        return label, items

    now_ts = int(time.time())
    cutoff = now_ts - int(window)
    out: list[dict[str, Any]] = []
    for it in items:
        ca = _coerce_int(it.get("created_at"))
        if ca is not None and ca >= cutoff:
            out.append(it)
    return label, out


def _normalize_analytics_status(status_value: Any) -> str:
    normalized = normalize_runtime_status(status_value)
    if normalized in ("completed", "partial", "pending", "canceled", "fail", "unknown"):
        return normalized
    return "unknown"


def _is_completed_for_profit(
    _order_record: dict[str, Any],
    panel_status: str,
    funpay_status: str | None,
) -> bool:
    return panel_status == "completed" and funpay_status == "closed"


def _resolve_order_spent_rub(
    order_record: Mapping[str, Any],
    *,
    fx_cache: dict[str, float | None] | None = None,
    config_loader: Callable[[], Mapping[str, Any]] = load_config,
) -> tuple[float | None, bool]:
    """Return `(spent_in_rub, is_converted)` without masking unknown charge or mixing currencies."""
    if order_record.get("charge_known") is False:
        return None, False

    explicit_rub = optional_float(order_record.get("spent_rub"))
    if explicit_rub is not None:
        return round(explicit_rub, 4), True

    cur = normalize_currency_code(order_record.get("currency", "RUB"))
    spent = safe_float(order_record.get("spent"), 0.0)
    if cur == "RUB":
        return round(spent, 4), True
    if abs(spent) < 1e-12:
        return 0.0, True

    if fx_cache is not None and cur in fx_cache:
        cached_rate = fx_cache[cur]
        if cached_rate is not None and cached_rate > 0:
            return round(spent * cached_rate, 4), True
        return None, False

    converted, rate = convert_to_rub(spent, cur, allow_network=False, config_loader=config_loader)
    if fx_cache is not None:
        fx_cache[cur] = rate
    if converted is not None:
        return converted, True
    return None, False


def _calc_order_net_profit(order_record: Mapping[str, Any]) -> float | None:
    revenue = _resolve_sale_revenue_rub(order_record)
    spent_rub, resolved = _resolve_order_spent_rub(order_record)
    if revenue is None or not resolved or spent_rub is None:
        return None
    return round(revenue - spent_rub, 2)


def _build_analytics_entry(rec: dict[str, Any], log_rec: dict[str, Any] | None = None) -> dict[str, Any]:
    log_data = log_rec or {}
    date_str = log_data.get("date") or rec.get("date") or rec.get("date_str")
    fp_status = get_effective_funpay_status(rec)
    entry: dict[str, Any] = {
        "order_id": str(rec.get("order_id")),
        "created_at": _coerce_int(rec.get("created_at")),
        "date": _parse_dt(str(date_str or "")),
        "date_str": date_str,
        "service_name": log_data.get("service_name") or rec.get("service_name") or "—",
        "status": str(rec.get("status", "unknown")),
        "is_refunded": is_refunded_funpay_status(fp_status),
        "funpay_status": fp_status,
        "summa": safe_float(rec.get("summa", log_data.get("summa", 0)), 0.0),
        "sale_currency": rec.get("sale_currency") or log_data.get("sale_currency") or "RUB",
        "spent": safe_float(rec.get("spent", log_data.get("spent", 0)), 0.0),
        "spent_rub": optional_float(rec.get("spent_rub", log_data.get("spent_rub"))),
        "fx_rate_to_rub": optional_float(rec.get("fx_rate_to_rub", log_data.get("fx_rate_to_rub"))),
        "currency": normalize_currency_code(rec.get("currency", log_data.get("currency", "RUB"))),
        "chistota": safe_float(rec.get("chistota", log_data.get("chistota", 0)), 0.0),
    }
    if rec.get("charge_known") is not None:
        entry["charge_known"] = bool(rec.get("charge_known"))
    return entry


def _analytics_merged_orders(
    *,
    load_orders: Callable[[], list[dict[str, Any]]] = load_orders_data,
    load_log: Callable[[], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Normalize persisted orders (and optional legacy log entries) for analytics aggregation."""
    od = load_orders()
    od = od if isinstance(od, list) else []
    log_list = load_log() if load_log is not None else []
    log_map: dict[str, dict[str, Any]] = {}
    for rec in log_list:
        if not isinstance(rec, dict) or rec.get("order_id") in (None, ""):
            continue
        oid = str(rec.get("order_id"))
        if oid:
            log_map[oid] = rec

    merged: list[dict[str, Any]] = []
    seen = set()
    for rec in od:
        if not isinstance(rec, dict) or rec.get("order_id") in (None, ""):
            continue
        oid = str(rec.get("order_id"))
        if not oid:
            continue
        merged.append(_build_analytics_entry(rec, log_map.get(oid)))
        seen.add(oid)

    for rec in log_list:
        if not isinstance(rec, dict):
            continue
        oid = str(rec.get("order_id") or "")
        if not oid or oid in seen:
            continue
        date_val = rec.get("date")
        merged.append(
            {
                "order_id": oid,
                "created_at": None,
                "date": _parse_dt(str(date_val or "")),
                "date_str": date_val,
                "service_name": rec.get("service_name") or "—",
                "status": "unknown",
                "is_refunded": False,
                "funpay_status": None,
                "summa": safe_float(rec.get("summa"), 0.0),
                "sale_currency": rec.get("sale_currency") or "RUB",
                "spent": safe_float(rec.get("spent"), 0.0),
                "currency": str(rec.get("currency", "RUB") or "RUB"),
                "chistota": safe_float(rec.get("chistota"), 0.0),
            }
        )
    return merged


def _analytics_get_statistics(*, load_merged: Callable[[], list[dict[str, Any]]]) -> dict[str, int | float]:
    """Aggregate legacy summary buckets for 24h / 7d / 30d / all time."""
    items = load_merged()

    def calc(p: str) -> dict[str, int | float]:
        _, lst = _filter_by_period(items, p)
        sales = [o for o in lst if not is_order_refundedish(o)]
        total = sum(_resolve_sale_revenue_rub(o) or 0.0 for o in sales)
        ch = sum(
            safe_float(o.get("chistota"), 0.0)
            if normalize_currency_code(o.get("sale_currency")) == "RUB"
            else (_calc_order_net_profit(o) or 0.0)
            for o in sales
        )
        return {"orders": len(lst), "total": round(total, 2), "chistota": round(ch, 2)}

    day = calc("24h")
    week = calc("7d")
    month = calc("30d")
    all_ = calc("all")
    return {
        "day_orders": day["orders"],
        "day_total": day["total"],
        "day_chistota": day["chistota"],
        "week_orders": week["orders"],
        "week_total": week["total"],
        "week_chistota": week["chistota"],
        "month_orders": month["orders"],
        "month_total": month["total"],
        "month_chistota": month["chistota"],
        "all_time_orders": all_["orders"],
        "all_time_total": all_["total"],
        "all_time_chistota": all_["chistota"],
    }


def _classify_period_order(
    o: dict[str, Any],
    stats: dict[str, Any],
    panel_status: str,
    funpay_status: str | None,
    order_net_profit: float | None,
) -> None:
    if panel_status == "partial":
        stats["partial"] += 1
    elif _is_completed_for_profit(o, panel_status, funpay_status):
        stats["completed"] += 1
        if order_net_profit is not None:
            stats["profit"] += order_net_profit
    elif panel_status == "completed" and funpay_status in (None, "open"):
        stats["active"] += 1
        stats["awaiting_confirmation"] += 1
        if order_net_profit is not None:
            stats["profit_pending"] += order_net_profit
    elif panel_status in ("fail", "canceled", "unknown"):
        stats["errors"] += 1
    else:
        stats["active"] += 1


def _accumulate_period_order(
    o: dict[str, Any],
    stats: dict[str, Any],
    *,
    fx_cache: dict[str, float | None],
    cfg_loader: Callable[[], Mapping[str, Any]],
) -> None:
    panel_status = _normalize_analytics_status(o.get("status", "unknown"))
    funpay_status = get_effective_funpay_status(o)
    order_spent_rub, fx_ok = _resolve_order_spent_rub(o, fx_cache=fx_cache, config_loader=cfg_loader)

    if funpay_status in ("refunded", "partially_refunded"):
        stats["refunded"] += 1
        if o.get("charge_known") is False or not fx_ok or order_spent_rub is None:
            stats["incomplete_losses"] += 1
        elif panel_status in ("completed", "partial") or safe_float(o.get("spent"), 0.0) > 0:
            stats["losses"] += order_spent_rub
        return

    order_summa = _resolve_sale_revenue_rub(o, cfg_loader)
    stats["unconverted_revenue" if order_summa is None else "revenue"] += 1 if order_summa is None else order_summa

    if fx_ok and order_spent_rub is not None:
        stats["spent"] += order_spent_rub
        order_net_profit = round(order_summa - order_spent_rub, 2) if order_summa is not None else None
    else:
        stats["unknown_charge" if o.get("charge_known") is False else "unconverted_fx"] += 1
        order_net_profit = None
    _classify_period_order(o, stats, panel_status, funpay_status, order_net_profit)


def _analytics_get_period_analytics(period: str = "24h", *, load_merged: Callable[[], list[dict[str, Any]]]) -> dict[str, Any]:
    """Compute financial and order-status metrics for `24h | 7d | 30d | all`."""
    label, lst = _filter_by_period(load_merged(), period)
    stats: dict[str, Any] = {
        "revenue": 0.0, "spent": 0.0, "profit": 0.0, "profit_pending": 0.0, "losses": 0.0,
        "total": len(lst), "active": 0, "completed": 0, "refunded": 0, "partial": 0,
        "errors": 0, "unconverted_fx": 0, "unknown_charge": 0,
        "unconverted_revenue": 0, "incomplete_losses": 0, "awaiting_confirmation": 0,
    }
    cfg_snapshot = load_config()
    fx_cache: dict[str, float | None] = {}
    for o in lst:
        _accumulate_period_order(o, stats, fx_cache=fx_cache, cfg_loader=lambda: cfg_snapshot)

    return {
        "period_norm": _period_info(period)[0],
        "period_label": label,
        **{k: round(stats[k], 2) for k in ("revenue", "spent", "profit", "profit_pending", "losses")},
        **{
            k: int(stats[k])
            for k in (
                "total", "active", "completed", "refunded", "partial", "errors",
                "unconverted_fx", "unknown_charge", "unconverted_revenue",
                "incomplete_losses", "awaiting_confirmation",
            )
        },
    }


def _analytics_count_awaiting_confirmation(period: str = "24h", *, load_merged: Callable[[], list[dict[str, Any]]]) -> int:
    _label, lst = _filter_by_period(load_merged(), period)
    count = 0
    for o in lst:
        panel_status = _normalize_analytics_status(o.get("status", "unknown"))
        funpay_status = get_effective_funpay_status(o)
        if panel_status == "completed" and funpay_status in (None, "open"):
            count += 1
    return int(count)


def _analytics_view_key(chat_id: Any, message_id: Any) -> tuple[int, int]:
    c_id = safe_int(chat_id)
    m_id = safe_int(message_id)
    if c_id is None or m_id is None:
        return 0, 0
    return c_id, m_id


def _set_analytics_view_mode(
    chat_id: Any,
    message_id: Any,
    mode: str,
    *,
    ui: rt.UiCache | None = None,
) -> None:
    normalized = "more" if str(mode or "").strip().lower() == "more" else "main"
    key = _analytics_view_key(chat_id, message_id)
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        target_ui.analytics_view_modes[key] = {
            "mode": normalized,
            "created_ts": time.time(),
        }


def _get_analytics_view_mode(
    chat_id: Any,
    message_id: Any,
    *,
    ui: rt.UiCache | None = None,
) -> str:
    key = _analytics_view_key(chat_id, message_id)
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        entry = target_ui.analytics_view_modes.get(key)
        if isinstance(entry, dict):
            entry = dict(entry)
    if isinstance(entry, dict):
        return "more" if str(entry.get("mode") or "").strip().lower() == "more" else "main"
    if isinstance(entry, str) and entry.strip():
        return "more" if entry.strip().lower() == "more" else "main"
    return "main"


def _merged_orders() -> list[dict[str, Any]]:
    return _analytics_merged_orders(load_orders=load_orders_data, load_log=None)


def get_statistics() -> dict[str, int | float]:
    return _analytics_get_statistics(load_merged=_merged_orders)


def update_order_charge_and_net(
    order_id_funpay: Any,
    spent: Any,
    currency: str = "USD",
    net_profit: Any = None,
    *,
    spent_rub: float | None = None,
    fx_rate_to_rub: float | None = None,
    request_seq: int | None = None,
) -> None:
    _analytics_update_order_charge_and_net(
        str(order_id_funpay),
        spent,
        currency,
        net_profit,
        spent_rub=spent_rub,
        fx_rate_to_rub=fx_rate_to_rub,
        request_seq=request_seq,
    )


def get_period_analytics(period: str = "24h") -> dict[str, Any]:
    return _analytics_get_period_analytics(period, load_merged=_merged_orders)


def _count_orders_awaiting_confirmation(period: str = "24h") -> int:
    return _analytics_count_awaiting_confirmation(period, load_merged=_merged_orders)


def format_analytics(period: str = "24h", mode: str = "main") -> str:
    return _analytics_format_analytics(
        period,
        mode,
        get_period=get_period_analytics,
        count_awaiting=_count_orders_awaiting_confirmation,
    )
