"""Safe SMM panel service deletion prompts, token verification, and order handoff."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

from telebot import types

from .. import runtime as rt
from ..core import panel_balances as core_panel_balances
from ..models import BuyerFlowState, is_order_refundedish, resolve_panel_order_id, safe_int
from ..services.notifications import send_manual_check_alert_once
from ..storage.storage import (
    CONFIG_LOCK,
    ORDERS_LOCK,
    STORAGE_READ_ERRORS,
    load_config,
    load_orders_data,
    save_config,
    sort_service_items,
    update_order_fields,
)
from .common import (
    clear_navigation_states,
    clear_step_handler,
    clear_ui_input_state,
    extract_call_ids,
    h,
    inline_kb,
    repeat_ui_input_flow,
    safe_answer_callback,
)
from .panel_views import build_service_display_name, open_api_menu


def find_lots_bound_to_service(cfg: dict[str, Any], srv_num: int) -> list[tuple[str, str, str]]:
    """Return lots referencing `srv_num` via primary `service_number` or `fallback_service_number`."""
    lot_map = cfg.get("lot_mapping", {}) or {}
    bound: list[tuple[str, str, str]] = []
    for lot_key, lot_data in lot_map.items():
        if not isinstance(lot_data, dict):
            continue
        raw_primary = lot_data.get("service_number", 1)
        primary_num = 1 if raw_primary is None else safe_int(raw_primary)
        fallback_num = safe_int(lot_data.get("fallback_service_number"))
        uses_primary = primary_num == srv_num
        uses_fallback = fallback_num is not None and fallback_num > 0 and fallback_num == srv_num
        if not (uses_primary or uses_fallback):
            continue
        role_label = (
            "основная и резервная"
            if (uses_primary and uses_fallback)
            else ("основная" if uses_primary else "резервная")
        )
        lot_name = str(lot_data.get("name") or lot_key).strip() or str(lot_key)
        bound.append((str(lot_key), lot_name, role_label))
    return bound


def build_service_delete_token(service_cfg: Mapping[str, Any]) -> str:
    """Compute a short integrity token tied to the current service config."""
    payload = "|".join([
        str(service_cfg.get("panel_uid") or "").strip(),
        str(service_cfg.get("api_url") or "").strip(),
        str(service_cfg.get("api_key") or "").strip(),
        str(service_cfg.get("name") or "").strip(),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _order_belongs_to_service(order: Mapping[str, Any], srv_num: int, target_uid: str) -> bool:
    order_uid = str(order.get("panel_uid") or "").strip()
    if order_uid and target_uid:
        return order_uid == target_uid
    return safe_int(order.get("service_number")) == srv_num


def collect_active_orders_for_service(
    srv_num: int,
    service_cfg: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    """Return `(pending_orders, waiting_count)` currently bound to `srv_num`."""
    target_uid = str(service_cfg.get("panel_uid") or "").strip()
    pending_orders: list[dict[str, Any]] = []
    waiting_ids: set[str] = set()
    waiting_states = {
        BuyerFlowState.WAITING_LINK.value,
        BuyerFlowState.LINK_PAUSED.value,
        BuyerFlowState.WAITING_CONFIRM.value,
    }
    for order in load_orders_data():
        if not isinstance(order, dict) or is_order_refundedish(order):
            continue
        if not _order_belongs_to_service(order, srv_num, target_uid):
            continue
        order_id = str(order.get("order_id") or "").strip()
        if str(order.get("status") or "").strip().lower() == "pending":
            pending_orders.append(dict(order))
        flow_state = str(order.get("buyer_flow_state") or "").strip().lower()
        if order_id and flow_state in waiting_states and resolve_panel_order_id(order) is None:
            waiting_ids.add(order_id)

    with rt.STATE.context_lock:
        for order_id, ctx in rt.STATE.waiting_for_link.items():
            if isinstance(ctx, dict) and _order_belongs_to_service(ctx, srv_num, target_uid):
                waiting_ids.add(str(order_id))
    return pending_orders, len(waiting_ids)


def build_delete_service_confirmation_text(
    srv_num: int,
    service_cfg: dict[str, Any],
    bound_lots: list[tuple[str, str, str]],
    *,
    pending_count: int = 0,
    waiting_count: int = 0,
) -> str:
    """Format the HTML confirmation prompt before deleting an SMM panel service."""
    display_name = build_service_display_name(srv_num, service_cfg.get("api_url"), service_cfg.get("name"))
    safe_name = display_name if len(display_name) <= 120 else display_name[:119].rstrip() + "…"
    warning_lines: list[str] = []
    if pending_count > 0 or waiting_count > 0:
        parts = []
        if pending_count > 0:
            parts.append(f"в работе (pending): <b>{pending_count} шт.</b>")
        if waiting_count > 0:
            parts.append(f"ожидают ссылку: <b>{waiting_count} шт.</b>")
        warning_lines = [
            "🚨 <b>На этой панели есть незавершённые заказы</b> (" + ", ".join(parts) + ").",
            "При удалении активные заказы будут остановлены и переведены на ручную проверку.",
            "",
        ]
    lines = [f"⚠️ <b>Удалить панель #{srv_num}?</b>", "", f"Панель: <b>{h(safe_name)}</b>", "", *warning_lines]
    if bound_lots:
        lines.append(f"К этому номеру привязаны такие лоты (<b>{len(bound_lots)} шт.</b>):")
        quote_lines: list[str] = []
        used_chars = len("\n".join(lines)) + 160
        for idx, (lot_key, lot_name, role_label) in enumerate(bound_lots):
            short_name = lot_name if len(lot_name) <= 90 else lot_name[:87] + "..."
            entry = f"• <code>{h(lot_key)}</code> — {h(short_name)} (<i>{h(role_label)}</i>)"
            remaining = len(bound_lots) - idx - 1
            tail_reserve = len(f"\n… и ещё {remaining} шт.") if remaining > 0 else 0
            if quote_lines and used_chars + len(entry) + 1 + tail_reserve > 3600:
                quote_lines.append(f"… и ещё {len(bound_lots) - idx} шт.")
                break
            quote_lines.append(entry)
            used_chars += len(entry) + 1
        lines.append("<blockquote expandable>" + "\n".join(quote_lines) + "</blockquote>")
        lines.extend(["", "После удаления эти лоты останутся без рабочей привязки."])
    else:
        lines.append("К этому номеру не привязано ни одного лота.")
    lines.extend(["", "Вы уверены, что хотите удалить панель?"])
    rendered = "\n".join(lines)
    if len(rendered) <= 4096:
        return rendered
    return "\n".join([
        lines[0],
        lines[2],
        "",
        *warning_lines,
        f"К этому номеру привязано лотов: <b>{len(bound_lots)} шт.</b>",
        "",
        "После удаления эти лоты останутся без рабочей привязки.",
        "",
        "Вы уверены, что хотите удалить панель?",
    ])


def _parse_positive_int(raw_text: str) -> int | None:
    cleaned = raw_text.strip()
    if not (cleaned.isascii() and cleaned.isdigit()):
        return None
    value = int(cleaned)
    return value if value > 0 else None


def process_delete_service(message: types.Message) -> None:
    """Validate requested panel number and show a tokenized deletion confirmation prompt."""
    srv_num = _parse_positive_int(str(getattr(message, "text", None) or ""))
    if srv_num is None:
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: Номер сервиса должен быть положительным числом.")
        return

    missing_service = False
    db_error = False
    with CONFIG_LOCK, ORDERS_LOCK:
        cfg = load_config()
        services = cfg.get("services", {}) or {}
        service_key = str(srv_num)
        if service_key not in services:
            missing_service = True
        else:
            service_cfg = dict(services.get(service_key) or {})
            bound_lots = find_lots_bound_to_service(cfg, srv_num)
            try:
                pending_orders, waiting_count = collect_active_orders_for_service(srv_num, service_cfg)
            except STORAGE_READ_ERRORS:
                rt.logger.exception("Failed checking active orders before deleting panel #%s", srv_num)
                db_error = True
                pending_orders, waiting_count = [], 0
            delete_token = build_service_delete_token(service_cfg)

    if db_error:
        clear_step_handler(message.chat.id)
        clear_ui_input_state(message.chat.id)
        rt.STATE.bot.send_message(
            message.chat.id,
            "❌ Не удалось проверить активные заказы панели. Удаление отменено.",
            reply_markup=inline_kb(("◀️ Назад", "asmm:api_settings")),
        )
        return

    if missing_service:
        repeat_ui_input_flow(message.chat.id, f"❌ Сервис #{srv_num} не существует.")
        return

    clear_step_handler(message.chat.id)
    clear_ui_input_state(message.chat.id)
    confirm_text = build_delete_service_confirmation_text(
        srv_num, service_cfg, bound_lots, pending_count=len(pending_orders), waiting_count=waiting_count,
    )
    confirm_kb = inline_kb(
        ("✅ Да, удалить", f"asmm:confirm_delete_service_{srv_num}:{delete_token}"),
        ("◀️ Отмена", "asmm:api_settings"),
    )
    rt.STATE.bot.send_message(message.chat.id, confirm_text, parse_mode="HTML", reply_markup=confirm_kb)


def _stop_pending_orders_for_deleted_panel(pending_orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    affected: list[dict[str, Any]] = []
    now_ts = rt.now_str()
    for pending_order in pending_orders:
        order_id = str(pending_order.get("order_id") or "").strip()
        if not order_id:
            continue
        fields: dict[str, Any] = {
            "status": "unknown",
            "panel_status": "manual_check",
            "buyer_flow_state": BuyerFlowState.FAILED.value,
            "status_stop_reason": "panel_deleted",
            "status_last_error": "panel_deleted",
            "updated_at": now_ts,
        }
        if update_order_fields(order_id, **fields):
            affected.append({**pending_order, **fields})
    return affected


def _delete_service_locked(srv_num: int, provided_token: str) -> tuple[str, list[dict[str, Any]]]:
    with CONFIG_LOCK, ORDERS_LOCK:
        cfg = load_config()
        services = cfg.get("services", {}) or {}
        service_key = str(srv_num)
        if service_key not in services:
            return "missing", []
        service_cfg = dict(services.get(service_key) or {})
        if not hmac.compare_digest(provided_token, build_service_delete_token(service_cfg)):
            return "stale", []
        try:
            pending_orders, _waiting = collect_active_orders_for_service(srv_num, service_cfg)
        except STORAGE_READ_ERRORS:
            rt.logger.exception("Failed checking active orders during confirmed deletion of panel #%s", srv_num)
            return "db_error", []
        del services[service_key]
        cfg["services"] = {k: v for k, v in sort_service_items(services)}
        save_config(cfg, state=rt.STATE)
        return "removed", _stop_pending_orders_for_deleted_panel(pending_orders)


def _parse_delete_service_payload(data: str) -> tuple[int, str] | None:
    raw_payload = data.split("asmm:confirm_delete_service_", 1)[1] if "asmm:confirm_delete_service_" in data else ""
    if ":" not in raw_payload:
        return None
    raw_srv, provided_token = raw_payload.split(":", 1)
    token = provided_token.strip()
    srv_num = _parse_positive_int(raw_srv)
    if srv_num is None or not token:
        return None
    return srv_num, token


def confirm_delete_service_callback(call: types.CallbackQuery) -> None:
    """Confirm and execute tokenized panel deletion, stopping active orders for manual check."""
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    parsed = _parse_delete_service_payload(str(getattr(call, "data", "") or ""))
    if parsed is None:
        safe_answer_callback(call, "⚠️ Подтверждение устарело. Откройте удаление панели заново.")
        clear_step_handler(chat_id)
        clear_navigation_states(chat_id)
        open_api_menu(chat_id, message_id=message_id)
        return
    srv_num, provided_token = parsed
    outcome, affected_pending = _delete_service_locked(srv_num, provided_token)
    for order_snapshot in affected_pending:
        send_manual_check_alert_once(
            order_snapshot,
            f"панель #{srv_num} была удалена; заказ остановлен для ручной проверки",
        )
    if outcome == "removed":
        core_panel_balances.invalidate_panel_balance_cache()
        safe_answer_callback(call, f"Панель #{srv_num} удалена")
    elif outcome == "db_error":
        safe_answer_callback(
            call,
            "❌ Не удалось проверить активные заказы. Удаление отменено.",
            show_alert=True,
        )
    elif outcome == "stale":
        safe_answer_callback(call, "⚠️ Подтверждение устарело (панель изменилась). Откройте удаление заново.")
    else:
        safe_answer_callback(call, f"Панель #{srv_num} не найдена")
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    open_api_menu(chat_id, message_id=message_id)
