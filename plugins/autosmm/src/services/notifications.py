"""Admin alerts, seller start summaries, and buyer completion notifications."""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..core.buyer_messages import render_template, send_confirmed_chunks
from ..core.panel_balances import get_cached_service_balance
from ..core.panel_errors import (
    build_transport_error_balance_note,
    sanitize_secret_text,
    validate_api_key_for_action,
)
from ..core.panel_http import panel_api_json
from ..models import get_effective_funpay_status, is_order_refundedish, optional_float, safe_int
from ..storage import db_order_claims, db_orders
from ..storage.defaults import DEFAULT_AFTER_COMPLETED_TEMPLATE
from ..storage.storage import get_order_data, load_config, update_order_fields
from .analytics import update_order_charge_and_net
from .currency import compute_order_profit_rub, convert_to_rub, normalize_currency_code
from .tg_delivery import build_order_url_markup, send_tg_notification, send_tg_notification_result

_build_order_url_markup = build_order_url_markup

logger = logging.getLogger("FPC.autosmm")


def _has_tg_bot(state: rt.AppState, cardinal: Any = None) -> bool:
    return bool(state.bot or getattr(getattr(cardinal or state.cardinal_instance, "telegram", None), "bot", None))


def send_admin_order_alert_result(
    order_id_funpay: str,
    reason: str,
    action: str,
    title: str = "⚠️ Заказ требует ручной проверки",
    bot_action: str | None = None,
    *,
    cardinal: Any = None,
) -> tuple[bool, bool]:
    """Send a manual-intervention alert and return `(sent, is_permanent_failure)`."""
    notification_chat_id = load_config().get("notification_chat_id")
    if not notification_chat_id:
        return False, False
    action_note = bot_action if bot_action is not None else "автоматическая обработка завершена без дополнительных действий"
    alert_text = (
        f"{title}\nЗаказ: #{order_id_funpay}\nПричина: {reason}\n"
        f"Что сделал бот: {action_note}\nДействие: {action}\n"
        f"Ссылка: https://funpay.com/orders/{order_id_funpay}/"
    )
    return send_tg_notification_result(notification_chat_id, alert_text, cardinal=cardinal)


def send_admin_order_alert(
    order_id_funpay: str,
    reason: str,
    action: str,
    title: str = "⚠️ Заказ требует ручной проверки",
    bot_action: str | None = None,
) -> bool:
    """Send a manual-intervention alert for an order to the configured admin chat."""
    return send_admin_order_alert_result(order_id_funpay, reason, action, title, bot_action)[0]


def send_manual_check_alert_once(
    order_record: dict[str, Any],
    reason: str = "не удалось подтвердить состояние заказа",
    *,
    cardinal: Any = None,
    state: rt.AppState | None = None,
) -> None:
    """Emit at most one manual-check alert per order record."""
    if not order_record or order_record.get("manual_check_alert_sent", False):
        return
    target_state = state if state is not None else rt.STATE
    cfg = load_config()
    if not cfg.get("notification_chat_id") or not _has_tg_bot(target_state, cardinal):
        return
    order_id_funpay = str(order_record.get("order_id") or "").strip()
    if not order_id_funpay:
        return
    claimed, snapshot = db_order_claims.claim_manual_check_alert(order_id_funpay)
    if not claimed:
        if snapshot is not None:
            order_record["manual_check_alert_sent"] = bool(snapshot.get("manual_check_alert_sent", True))
        return
    sent, permanent = send_admin_order_alert_result(
        order_id_funpay=order_id_funpay, reason=reason, bot_action="автоматическая обработка остановлена",
        action="проверьте заказ вручную", title="⚠️ Заказ требует ручной проверки", cardinal=cardinal,
    )
    if sent or permanent:
        order_record["manual_check_alert_sent"] = True
    elif claimed:
        update_order_fields(order_id_funpay, manual_check_alert_sent=False)


def _format_alert_money(value: Any) -> str:
    """Format monetary values cleanly without trailing '.00' noise."""
    try:
        num = float(value)
    except (ValueError, TypeError):
        return str(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def _resolve_charge_currency(status_data: dict[str, Any], service_number: int, stored_order: dict[str, Any]) -> str:
    raw_currency = status_data.get("currency")
    if raw_currency not in (None, ""):
        return normalize_currency_code(raw_currency)
    panel_currency = get_cached_service_balance(service_number).get("currency")
    return normalize_currency_code(panel_currency if panel_currency not in (None, "") else (stored_order.get("currency") or "RUB"))


def _fetch_start_notification_charge(
    order_id_funpay: str, panel_order_id: int, api_url: str, api_key: str,
    lot_price: float, service_number: int | None,
) -> tuple[float | None, str | None, float | None, float | None, float | None]:
    """Query the panel status once after order start to persist charge and RUB profit."""
    empty: tuple[float | None, str | None, float | None, float | None, float | None] = (None, None, None, None, None)
    if service_number is None:
        return empty
    stored_order = get_order_data(order_id_funpay) or {}
    if is_order_refundedish(stored_order):
        return empty
    try:
        invalid_key_payload = validate_api_key_for_action(service_number, "status", api_key)
        if invalid_key_payload:
            rt.logger.warning(
                f"{rt.LOGGER_PREFIX} Skipping action=status for order start notification #{order_id_funpay}: {invalid_key_payload['detail']}"
            )
            return empty
        from ..core.order_status_apply import next_order_status_seq

        req_seq = next_order_status_seq()
        status_resp, status_data, _raw_text, invalid_json = panel_api_json(
            api_url, {"key": api_key, "action": "status", "order": panel_order_id}, timeout=10,
        )
        http_status = getattr(status_resp, "status_code", None)
        if isinstance(http_status, int) and not 200 <= http_status < 300:
            rt.logger.warning(f"START NOTIFICATION CHARGE HTTP {http_status}: order=#{order_id_funpay}, panel_order_id={panel_order_id}")
            return empty
        if invalid_json or not isinstance(status_data, dict):
            raise ValueError("панель не вернула JSON статуса")
        if status_data.get("error") or status_data.get("charge") in (None, ""):
            rt.logger.warning(
                f"START NOTIFICATION CHARGE UNAVAILABLE: order=#{order_id_funpay}, panel_order_id={panel_order_id}, error={status_data.get('error')}"
            )
            return empty
        charge = optional_float(status_data.get("charge"))
        if charge is None:
            rt.logger.warning(
                f"START NOTIFICATION CHARGE UNAVAILABLE: order=#{order_id_funpay}, panel_order_id={panel_order_id}, raw_charge={status_data.get('charge')!r}"
            )
            return empty
        currency = _resolve_charge_currency(status_data, int(service_number), stored_order)
        fx_info = compute_order_profit_rub(lot_price, charge, currency, sale_currency=stored_order.get("sale_currency"))
        try:
            update_order_charge_and_net(
                order_id_funpay, fx_info["spent"], currency=fx_info["currency"], net_profit=fx_info["net_profit"],
                spent_rub=fx_info["spent_rub"], fx_rate_to_rub=fx_info["fx_rate_to_rub"], request_seq=req_seq,
            )
        except (sqlite3.Error, OSError, ValueError, TypeError):
            rt.logger.exception(f"Failed to save charge/chistota for order #{order_id_funpay}")
        return fx_info["spent"], fx_info["currency"], fx_info["spent_rub"], fx_info["fx_rate_to_rub"], fx_info["net_profit"]
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        rt.logger.error(
            f"Error fetching action=status data for order start notification #{order_id_funpay}: {sanitize_secret_text(exc, api_key)}"
        )
        return empty


def _format_money_lines(
    *,
    lot_price: float,
    sale_code: str,
    charge: float | None,
    norm_cur: str,
    resolved_spent_rub: float | None,
    computed_profit: float | None,
    revenue_rub: float | None,
) -> list[str]:
    sale_label = "₽" if sale_code == "RUB" else sale_code
    lines = [f"💰 FunPay: {_format_alert_money(lot_price)} {sale_label}"]
    if charge is None:
        lines.append("💸 Сайт: стоимость уточняется")
    elif norm_cur == "RUB" or resolved_spent_rub is None:
        lines.append(f"💸 Сайт: {_format_alert_money(charge)} {norm_cur}")
    else:
        lines.append(f"💸 Сайт: {_format_alert_money(charge)} {norm_cur} (~{_format_alert_money(resolved_spent_rub)} ₽)")

    if computed_profit is not None:
        lines.append(f"📈 Профит: {_format_alert_money(computed_profit)} ₽")
    elif charge is None:
        lines.append("📈 Профит: уточняется")
    elif revenue_rub is None:
        lines.append(f"Профит: недоступен (нет курса выручки {sale_code})")
    else:
        lines.append(f"📈 Профит: недоступен (валюта панели: {norm_cur})")
    return lines


def _format_order_started_text(
    *,
    title: str,
    info_title: str | None,
    order_id_funpay: str,
    buyer_username: str,
    reason: str | None,
    action_text: str | None,
    lot_price: float,
    charge: float | None,
    currency: str,
    real_amount: int,
    order_url: str,
    spent_rub: float | None = None,
    net_profit: float | None = None,
    sale_currency: Any = "RUB",
) -> str:
    norm_cur = normalize_currency_code(currency)
    resolved_spent_rub = spent_rub if charge is not None else None
    if charge is not None and resolved_spent_rub is None:
        resolved_spent_rub = round(float(charge or 0.0), 4) if norm_cur == "RUB" else convert_to_rub(charge, norm_cur, allow_network=False)[0]
    sale_code = normalize_currency_code(sale_currency)
    revenue_rub, _ = convert_to_rub(lot_price, sale_code, allow_network=False)
    computed_profit = (
        net_profit if net_profit is not None
        else (round(revenue_rub - resolved_spent_rub, 2) if revenue_rub is not None and resolved_spent_rub is not None else None)
    )
    parts = [title, ""]
    if info_title:
        parts.extend([info_title, ""])
    parts.extend([f"Заказ: #{order_id_funpay}", f"Покупатель: {buyer_username}", ""])
    if reason:
        parts.append(f"Причина: {reason}")
    if action_text:
        parts.append(f"Действие: {action_text}")
    if reason or action_text:
        parts.append("")
    parts.extend(
        _format_money_lines(
            lot_price=lot_price, sale_code=sale_code, charge=charge, norm_cur=norm_cur,
            resolved_spent_rub=resolved_spent_rub, computed_profit=computed_profit, revenue_rub=revenue_rub,
        )
    )
    parts.extend(["", f"📦 Итоговое количество: {real_amount}", f"🔗 {order_url}"])
    return "\n".join(parts)


def _resolve_buyer_username(c: Cardinal, stored_order: dict[str, Any], order_id_funpay: str) -> str:
    buyer_username = str(stored_order.get("buyer_username") or "").strip()
    if buyer_username:
        return buyer_username
    try:
        return getattr(c.account.get_order(order_id_funpay), "buyer_username", None) or "—"
    except Exception as exc:
        rt.logger.warning(f"Failed fetching buyer_username for order #{order_id_funpay}: {exc}")
        return "—"


def send_order_started_notification(
    c: Cardinal,
    order_id_funpay: str,
    panel_order_id: int,
    api_url: str,
    api_key: str,
    lot_price: float,
    real_amount: int,
    service_number: int | None = None,
    title: str = "🚀 AUTOSMM | Старт заказа",
    info_title: str | None = None,
    reason: str | None = None,
    action_text: str | None = None,
) -> None:
    """Send an order-start notification with charge and profit breakdown to admin chat."""
    notification_chat_id = load_config().get("notification_chat_id")
    if not notification_chat_id:
        rt.logger.warning("notification_chat_id is not configured.")
        return
    try:
        charge, currency, spent_rub, _fx_rate, net_profit = _fetch_start_notification_charge(
            order_id_funpay, panel_order_id, api_url, api_key, lot_price, service_number,
        )
    except Exception as fetch_ex:
        rt.logger.warning(f"Failed fetching start charge for order #{order_id_funpay}: {fetch_ex}")
        charge, currency, spent_rub, net_profit = None, None, None, None

    try:
        stored_order = get_order_data(order_id_funpay) or {}
        stored_spent_val = optional_float(stored_order.get("spent"))
        has_stored_charge = stored_spent_val is not None and (
            stored_spent_val > 0
            or stored_order.get("charge_known") is True
            or optional_float(stored_order.get("spent_rub")) is not None
        )
        resolved_charge = charge if charge is not None else (stored_spent_val if has_stored_charge else None)
        order_url = f"https://funpay.com/orders/{order_id_funpay}/"
        notification_text = _format_order_started_text(
            title=title, info_title=info_title, order_id_funpay=order_id_funpay,
            sale_currency=stored_order.get("sale_currency"),
            buyer_username=_resolve_buyer_username(c, stored_order, order_id_funpay),
            reason=reason, action_text=action_text, lot_price=lot_price, charge=resolved_charge,
            currency=normalize_currency_code(currency or stored_order.get("currency", "RUB")),
            real_amount=real_amount, order_url=order_url,
            spent_rub=spent_rub if spent_rub is not None else (stored_order.get("spent_rub") if resolved_charge is not None else None),
            net_profit=net_profit,
        )
        send_tg_notification(
            notification_chat_id, notification_text, reply_markup=_build_order_url_markup(order_url), cardinal=c,
        )
    except Exception as exc:
        rt.logger.error(f"Failed sending order-started notification: {exc}")


def _completion_notify_eligible(order_record: dict[str, Any]) -> str | None:
    if not order_record or str(order_record.get("status", "") or "").lower() != "completed":
        return None
    if bool(order_record.get("completed_notification_sent", False)):
        return None
    return str(order_record.get("order_id") or "").strip() or None


def send_completion_notification_if_needed(c: Cardinal, order_record: dict[str, Any]) -> bool:
    """Notify buyer in FunPay chat once a completed order awaits confirmation."""
    order_id_funpay = _completion_notify_eligible(order_record)
    if not order_id_funpay:
        return False

    claimed, latest_snapshot = db_order_claims.claim_completion_notification(order_id_funpay)
    if not claimed:
        if latest_snapshot is not None:
            order_record["completed_notification_sent"] = bool(latest_snapshot.get("completed_notification_sent", False))
            rt.logger.info(
                f"Completion notice skipped for #{order_id_funpay}: "
                f"funpay_status={get_effective_funpay_status(latest_snapshot)}, "
                f"sent={order_record['completed_notification_sent']}, "
                f"notify_state={latest_snapshot.get('completion_notify_state')}"
            )
        return False

    active_record = latest_snapshot or order_record
    claim_token = active_record.get("completion_notify_token")
    buyer_chat_id = active_record.get("chat_id")
    if buyer_chat_id in (None, ""):
        db_order_claims.release_completion_notification_claim(order_id_funpay, claim_token=claim_token)
        return False
    panel_order_id = active_record.get("id_zakaz")
    try:
        template_text = (load_config().get("messages") or {}).get("after_completed") or DEFAULT_AFTER_COMPLETED_TEMPLATE
        message = active_record.get("completion_notify_text") or render_template(
            template_text, active_record,
            {
                "order_id_funpay": order_id_funpay,
                "panel_order_id": panel_order_id,
                "twiboost_id": panel_order_id,
                "lot_title": active_record.get("lot_title") or active_record.get("service_name") or "—",
            },
        )
        token_field = "completion_notify_token"
        if not db_order_claims.update_claimed_order_fields(order_id_funpay, token_field, claim_token, completion_notify_text=message):
            return False
        send_confirmed_chunks(
            c, buyer_chat_id, message, safe_int(active_record.get("completion_notify_chunks_sent")) or 0,
            lambda count: db_order_claims.update_claimed_order_fields(
                order_id_funpay, token_field, claim_token, completion_notify_chunks_sent=count,
                completion_notify_lease_until=time.time() + db_orders.COMPLETION_NOTIFY_LEASE_SECONDS,
            ),
        )
        if not db_order_claims.mark_completion_notification_sent(order_id_funpay, claim_token=claim_token):
            return False
        order_record["completed_notification_sent"] = True
        order_record["completion_notify_state"] = "sent"
        rt.logger.info(f"Completion notice sent to buyer {buyer_chat_id} (order #{panel_order_id}).")
        return True
    except Exception as exc:
        try:
            db_order_claims.release_completion_notification_claim(order_id_funpay, claim_token=claim_token)
        except Exception as rel_exc:
            rt.logger.warning(f"Failed releasing completion notice lease #{order_id_funpay}: {rel_exc}")
        order_record["completed_notification_sent"] = False
        order_record["completion_notify_state"] = "pending"
        rt.logger.error(f"Failed sending completion notice for order #{order_id_funpay}: {exc}")
        return False


def send_lot_match_manual_alert(
    order_id_funpay: Any,
    description: Any,
    resolve_result: dict[str, Any],
    *,
    cardinal: Any = None,
    state: rt.AppState | None = None,
) -> bool:
    """Alert admin chat when incoming order description matches zero or multiple lots."""
    target_state = state if state is not None else rt.STATE
    cfg = load_config()
    notification_chat_id = cfg.get("notification_chat_id")
    if not notification_chat_id or not _has_tg_bot(target_state, cardinal):
        return False

    error_code = str(resolve_result.get("error") or "unknown")
    if error_code == "ambiguous_match":
        lines = [
            "⚠️ AutoSMM: найдено несколько подходящих лотов",
            "",
            f"Заказ FunPay: #{order_id_funpay}",
            "Описание заказа:",
            str(description or "—"),
            "",
            "AutoSMM не может безопасно выбрать услугу панели.",
            "",
            "Совпадения:",
        ]
        for idx, item in enumerate(resolve_result.get("matches") or [], start=1):
            lines.append(
                f"{idx}. {item.get('lot_key')} — {item.get('name') or '—'} | "
                f"ID услуги: {item.get('service_id') or '—'} | "
                f"Кол-во: {item.get('quantity') or '—'} | "
                f"Панель: {item.get('service_number') or '—'}"
            )
        lines.extend(["", "Действие:", "проверьте привязку лота вручную."])
    else:
        lines = [
            "⚠️ AutoSMM: не удалось определить лот",
            "",
            f"Заказ FunPay: #{order_id_funpay}",
            "Описание заказа:",
            str(description or "—"),
            "",
            "AutoSMM не нашёл подходящий лот в настройках.",
            "",
            "Действие:",
            "проверьте привязки лотов вручную.",
        ]

    return bool(send_tg_notification(notification_chat_id, "\n".join(lines), cardinal=cardinal))


def send_transport_error_after_add_alert(
    order_id_funpay: Any,
    service_number: Any,
    service_id: Any,
    real_amount: Any,
    link_: str,
    primary_error: Any,
    primary_detail: Any,
    balance_before: dict[str, Any] | None = None,
    balance_after: dict[str, Any] | None = None,
) -> bool:
    """Alert admin chat after a transport error during panel order submission."""
    cfg = load_config()
    notification_chat_id = cfg.get("notification_chat_id")
    if not notification_chat_id:
        return False

    balance_note, _risk_code = build_transport_error_balance_note(balance_before, balance_after)
    text_ = (
        "⚠️ Заказ требует ручной проверки\n\n"
        f"Заказ FunPay: #{order_id_funpay}\n"
        f"Панель: #{service_number}\n"
        f"Услуга: {service_id}\n"
        f"Итоговое количество: {real_amount}\n"
        f"Ссылка: {link_}\n\n"
        "Причина:\n"
        "панель не вернула ID заказа после add-запроса.\n"
        f"Ошибка: {primary_error}\n"
        f"Детали: {str(primary_detail or '')[:300]}\n\n"
        f"{balance_note}\n\n"
        "Refund и резервная панель заблокированы.\n"
        "Проверьте панель вручную."
    )
    return bool(send_tg_notification(notification_chat_id, text_))
