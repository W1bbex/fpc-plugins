"""Telegram-ready text formatting for AutoSMM analytics summaries."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from ..models import safe_float


def fmt_rub(value: float) -> str:
    """Format a numeric RUB amount cleanly, stripping trailing .00 on integers."""
    val = safe_float(value, 0.0)
    rounded = round(val, 2) if math.isfinite(val) else 0.0
    if abs(rounded - int(rounded)) < 1e-9:
        return str(int(rounded))
    return f"{rounded:.2f}"


def _append_fx_warning_lines(parts: list[str], data: dict[str, Any], *, include_losses: bool) -> None:
    if int(data.get("unconverted_fx", 0) or 0) > 0:
        parts.append(f"⚠️ Без курса в ₽: {int(data['unconverted_fx'])} зак.")
    if int(data.get("unknown_charge", 0) or 0) > 0:
        parts.append(f"⚠️ Без цены панели: {int(data['unknown_charge'])} зак.")
    if data.get("unconverted_revenue"):
        parts.append(f"Выручка без курса: {data['unconverted_revenue']} зак.")
    if include_losses and data.get("incomplete_losses"):
        parts.append(f"Потери учтены частично: нет стоимости или курса для {data['incomplete_losses']} зак.")


def format_analytics_summary(
    period: str = "24h",
    mode: str = "main",
    *,
    get_period: Callable[..., dict[str, Any]],
    count_awaiting: Callable[..., int],
) -> str:
    """Render the Telegram-ready analytics text summary."""
    d = get_period(period=period)
    period_title = d.get("period_label", "—")
    expanded = str(mode or "").strip().lower() == "more"
    if expanded:
        awaiting_val = d.get("awaiting_confirmation")
        awaiting_confirmation = int(awaiting_val) if awaiting_val is not None else count_awaiting(period=period)
        parts = [
            f"📊 AutoSMM — {period_title} (расширенная)",
            "",
            "💰 Финансы",
            f"Выручка: {fmt_rub(d.get('revenue', 0))} ₽",
            f"Затраты: {fmt_rub(d.get('spent', 0))} ₽",
            f"📈 Профит: {fmt_rub(d.get('profit', 0))} ₽",
            f"📉 Потери: {fmt_rub(d.get('losses', 0))} ₽",
        ]
        _append_fx_warning_lines(parts, d, include_losses=True)
        parts.extend(
            [
                "",
                "📦 Заказы",
                f"Всего: {int(d.get('total', 0) or 0)}",
                f"⚙ В работе: {int(d.get('active', 0) or 0)}",
                f"✅ Завершено: {int(d.get('completed', 0) or 0)}",
                f"↩ Refunded: {int(d.get('refunded', 0) or 0)}",
                f"🧩 Partial: {int(d.get('partial', 0) or 0)}",
                f"❌ Ошибки: {int(d.get('errors', 0) or 0)}",
                "",
                "⏳ Ожидание",
                f"Профит в ожидании: {fmt_rub(d.get('profit_pending', 0))} ₽",
                f"Ожидают подтверждения: {awaiting_confirmation}",
            ]
        )
        return "\n".join(parts)

    parts = [
        f"📊 AutoSMM — {period_title}",
        "",
        "💰 Финансы",
        f"Выручка: {fmt_rub(d.get('revenue', 0))} ₽",
        f"Затраты: {fmt_rub(d.get('spent', 0))} ₽",
        f"📈 Профит: {fmt_rub(d.get('profit', 0))} ₽",
    ]
    _append_fx_warning_lines(parts, d, include_losses=False)
    parts.extend(
        [
            "",
            "📦 Заказы",
            f"Всего: {int(d.get('total', 0) or 0)}",
            f"⚙ В работе: {int(d.get('active', 0) or 0)}",
            f"✅ Завершено: {int(d.get('completed', 0) or 0)}",
            f"↩️ Refunded: {int(d.get('refunded', 0) or 0)}",
        ]
    )
    return "\n".join(parts)
