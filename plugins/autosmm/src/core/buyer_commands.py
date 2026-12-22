"""Buyer chat commands (!smm, !команды, !ссылка, !отмена) and pre-panel refund checks."""

from __future__ import annotations

import re
import sqlite3
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_funpay_status as _normalize_funpay_status
from ..services.notifications import send_admin_order_alert
from ..storage.defaults import DEFAULT_BUYER_COMMANDS_TEMPLATE
from ..storage.storage import (
    ORDERS_LOCK,
    get_order_data,
    load_config,
    order_transaction,
    update_order_fields,
    update_order_fields_on_conn,
)
from .buyer_messages import (
    BUYER_ACTIVE_PRE_PANEL_STATES,
    BUYER_AUTO_CANCEL_FAILED_TEXT,
    BUYER_AUTO_CANCEL_UNAVAILABLE_TEXT,
    BUYER_PANEL_CREATED_BLOCK_TEXT,
    ORDER_NOT_FOUND_TEXT,
    format_buyer_smm_orders,
    format_order_not_found_for_buyer,
    format_short_order_list,
    matches_order_ref,
    render_template,
    send_buyer_message,
)
from .buyer_state import (
    build_waiting_context_from_order,
    buyer_owns_order,
    clear_selected_order_for_buyer,
    get_buyer_orders,
    is_post_panel_or_refunded,
    transition_waiting_state,
)
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_LINK_PAUSED,
    BUYER_STATE_PANEL_CREATED,
    BUYER_STATE_REFUNDED,
    BUYER_STATE_WAITING_CONFIRM,
    BUYER_STATE_WAITING_LINK,
    get_buyer_flow_state,
    has_panel_order,
)
from .funpay_sync import apply_refund_gate, fetch_funpay_status_via_cardinal


def _resolve_buyer_order_for_action(
    c: Cardinal,
    buyer_id: Any,
    chat_id: Any,
    raw_ref: str | None,
    command_name: str,
) -> dict[str, Any] | None:
    """Resolve target buyer order from an explicit reference or single active candidate."""
    records = get_buyer_orders(buyer_id, chat_id)
    if raw_ref:
        for order_record in records:
            if matches_order_ref(order_record.get("order_id"), raw_ref):
                return order_record
        send_buyer_message(c, chat_id, format_order_not_found_for_buyer(raw_ref, records, command_name=command_name))
        return None

    active = [
        r
        for r in records
        if get_buyer_flow_state(r) in BUYER_ACTIVE_PRE_PANEL_STATES
        and not has_panel_order(r)
        and not _is_order_refundedish(r)
    ]
    if command_name in ("!ссылка", "!отмена"):
        if len(active) == 1:
            return active[0]
        if len(active) > 1:
            send_buyer_message(c, chat_id, format_short_order_list(active, command_name=command_name))
            return None
        send_buyer_message(c, chat_id, ORDER_NOT_FOUND_TEXT)
        return None

    if len(records) == 1:
        return records[0]
    if records:
        send_buyer_message(c, chat_id, format_short_order_list(records, command_name=command_name))
        return None
    send_buyer_message(c, chat_id, "У вас пока нет SMM-заказов.")
    return None


def handle_buyer_smm_command(c: Cardinal, msg_text: str, buyer_id: Any, chat_id: int) -> bool:
    if not re.match(r"^!(?:смм|smm)\s*$", msg_text.strip(), re.IGNORECASE):
        return False
    send_buyer_message(c, chat_id, format_buyer_smm_orders(get_buyer_orders(buyer_id, chat_id)[:5]))
    return True


def handle_buyer_commands_command(c: Cardinal, msg_text: str, buyer_id: Any, chat_id: int) -> bool:
    if not re.match(r"^!(?:команды|help|помощь)\s*$", msg_text.strip(), re.IGNORECASE):
        return False
    cfg = load_config()
    template_text = (cfg.get("messages") or {}).get("buyer_commands") or DEFAULT_BUYER_COMMANDS_TEMPLATE
    send_buyer_message(c, chat_id, render_template(template_text, {}, {}))
    return True


def _load_waiting_ctx(order_record: dict[str, Any], order_id: str, target_state: rt.AppState) -> dict[str, Any]:
    with target_state.context_lock:
        cached = target_state.waiting_for_link.get(order_id)
        ctx = dict(cached) if isinstance(cached, dict) else None
    if ctx is None:
        ctx = build_waiting_context_from_order(order_record) or {}
    return ctx


def _is_link_command_blocked(fresh_record: dict[str, Any], state: str) -> bool:
    return (
        has_panel_order(fresh_record)
        or bool(fresh_record.get("panel_add_submitted"))
        or state in (BUYER_STATE_PANEL_CREATED, BUYER_STATE_COMPLETED, BUYER_STATE_FAILED, BUYER_STATE_REFUNDED)
    )


def _apply_link_command_transition(
    c: Cardinal,
    ctx: dict[str, Any],
    order_id: str,
    buyer_id: Any,
    chat_id: int,
    state: str,
    raw_ref: str | None,
    target_state: rt.AppState,
) -> None:
    if state == BUYER_STATE_LINK_PAUSED:
        if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, saved_link_marker=None, app_state=target_state):
            send_buyer_message(c, chat_id, f"▶️ Ожидание ссылки возобновлено.\n\n🧾 Заказ: #{order_id}\n\nОтправьте ссылку для запуска заказа.\nСсылка должна начинаться с:\nhttps://")
        return
    if state == BUYER_STATE_WAITING_CONFIRM:
        if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, saved_link_marker=None, app_state=target_state):
            send_buyer_message(c, chat_id, f"Текущая ссылка сброшена.\n\n🧾 Заказ: #{order_id}\n\nОтправьте новую ссылку.\nСсылка должна начинаться с:\nhttps://")
        return
    if state == BUYER_STATE_WAITING_LINK:
        if raw_ref:
            if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, select_order=True, app_state=target_state):
                send_buyer_message(c, chat_id, "Отправьте ссылку для запуска заказа.")
        elif transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_LINK_PAUSED, saved_link_marker=None, select_order=False, app_state=target_state):
            send_buyer_message(c, chat_id, f"⏸ Ожидание ссылки приостановлено.\n\n🧾 Заказ: #{order_id}\n\nКогда будете готовы отправить ссылку:\n!ссылка {order_id}")
        return
    send_buyer_message(c, chat_id, "Отправьте ссылку для запуска заказа.")


def handle_buyer_link_command(
    c: Cardinal,
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Handle !ссылка [order] to resume, reset, or pause link input."""
    target_state = app_state if app_state is not None else rt.STATE
    match = re.match(r"^!ссылка(?:\s+(.+))?$", msg_text.strip(), re.IGNORECASE)
    if not match:
        return False
    raw_ref = (match.group(1) or "").strip() or None
    order_record = _resolve_buyer_order_for_action(c, buyer_id, chat_id, raw_ref, command_name="!ссылка")
    if not order_record:
        return True
    order_id = str(order_record.get("order_id"))
    fresh_record = get_order_data(order_id) or order_record
    if apply_refund_gate(c, fresh_record, notify_chat_id=chat_id, force_check=True):
        return True
    state = get_buyer_flow_state(fresh_record)
    if _is_link_command_blocked(fresh_record, state):
        send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return True
    ctx = _load_waiting_ctx(fresh_record, order_id, target_state)
    _apply_link_command_transition(c, ctx, order_id, buyer_id, chat_id, state, raw_ref, target_state)
    return True


def _can_buyer_refund_pre_panel(
    c: Cardinal,
    order_record: dict[str, Any],
    buyer_id: Any,
    chat_id: Any,
    *,
    app_state: rt.AppState | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify via live FunPay status check that an order is still eligible for buyer cancel refund."""
    target_state = app_state if app_state is not None else rt.STATE
    if not isinstance(order_record, dict):
        return False, {}

    order_id = str(order_record.get("order_id") or order_record.get("order_id_funpay") or "")
    if not order_id:
        return False, order_record

    latest = get_order_data(order_id) or order_record
    if not buyer_owns_order(latest, buyer_id, chat_id) or is_post_panel_or_refunded(latest):
        return False, latest

    # Force-check FunPay before any refund attempt. If the check is unavailable, do not refund.
    result = fetch_funpay_status_via_cardinal(c, order_id) if c else {"ok": False, "error": "no_cardinal"}
    if not result.get("ok"):
        rt.logger.warning(
            f"BUYER CANCEL SAFETY BLOCKED: order=#{order_id}, reason=funpay_force_check_failed, detail={result.get('detail') or result.get('error')}"
        )
        return False, latest

    funpay_status = _normalize_funpay_status(result.get("funpay_status"))
    if funpay_status:
        checked_at = rt.now_str()
        fields: dict[str, Any] = {"funpay_status": funpay_status, "funpay_status_checked_at": checked_at}
        if funpay_status in ("refunded", "partially_refunded"):
            fields.update(
                {
                    "buyer_flow_state": BUYER_STATE_REFUNDED,
                    "saved_link": None,
                    "refund_detected_at": checked_at,
                    "refund_source": "buyer_cancel_check",
                    "updated_at": checked_at,
                }
            )
            with target_state.context_lock:
                target_state.waiting_for_link.pop(order_id, None)
        with ORDERS_LOCK:
            latest = get_order_data(order_id) or latest
            if _is_order_refundedish(latest):
                return False, latest
            if not update_order_fields(order_id, **fields):
                return False, latest
            latest = get_order_data(order_id) or latest

    if funpay_status != "open":
        rt.logger.warning(f"BUYER CANCEL SAFETY BLOCKED: order=#{order_id}, reason=funpay_status_{funpay_status}")
        return False, latest

    return (not is_post_panel_or_refunded(latest)), latest


def _claim_buyer_refund(order_id: str, buyer_id: Any, chat_id: int) -> bool:
    """Compete with panel submission in the same SQLite write transaction."""
    with ORDERS_LOCK, order_transaction() as conn:
        current = get_order_data(order_id, conn=conn)
        if not current or not buyer_owns_order(current, buyer_id, chat_id):
            return False
        if is_post_panel_or_refunded(current) or current.get("funpay_status") != "open":
            return False
        return update_order_fields_on_conn(
            conn, order_id, buyer_flow_state=BUYER_STATE_FAILED,
            status_stop_reason="buyer_refund_in_flight", updated_at=rt.now_str(),
        )


def _execute_buyer_refund(
    c: Cardinal,
    order_id: str,
    buyer_id: Any,
    chat_id: int,
    target_state: rt.AppState,
) -> None:
    if not _claim_buyer_refund(order_id, buyer_id, chat_id):
        send_buyer_message(c, chat_id, BUYER_AUTO_CANCEL_UNAVAILABLE_TEXT)
        return
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id, None)
    clear_selected_order_for_buyer(buyer_id, chat_id, app_state=target_state)
    try:
        c.account.refund(order_id)
    except Exception as ex:
        rt.logger.error(f"BUYER CANCEL REFUND FAILED: order=#{order_id}, error={ex}")
        send_admin_order_alert(
            order_id_funpay=order_id,
            reason=f"покупатель запросил !отмена, но автоматический refund не сработал: {ex}",
            bot_action="результат возврата неизвестен, повторная отправка заблокирована",
            action="проверьте заказ и при необходимости отмените вручную",
            title="⚠️ AutoSMM: не удалось выполнить buyer cancel",
        )
        send_buyer_message(c, chat_id, BUYER_AUTO_CANCEL_FAILED_TEXT)
        return

    try:
        if not update_order_fields(
            order_id,
            status_stop_reason=None,
            funpay_status="refunded",
            buyer_flow_state=BUYER_STATE_REFUNDED,
            saved_link=None,
            refund_detected_at=rt.now_str(),
            refund_source="buyer_cancel_command",
            updated_at=rt.now_str(),
        ):
            raise sqlite3.DatabaseError("Missing order after refund")
    except (sqlite3.Error, OSError, ValueError, TypeError) as db_ex:
        rt.logger.exception(f"BUYER CANCEL DB UPDATE FAILED AFTER REFUND: order=#{order_id}, error={db_ex}")
        send_admin_order_alert(
            order_id_funpay=order_id,
            reason=f"FunPay refund выполнен по команде !отмена, но не удалось обновить SQLite: {db_ex}",
            bot_action="ожидание в памяти очищено, запись в БД требует проверки",
            action="перезапустите синхронизацию или проверьте БД",
            title="⚠️ AutoSMM: ошибка записи БД после возврата",
        )
    send_buyer_message(c, chat_id, "Ввод ссылки отменён.\n\nЗаказ FunPay отменён.")


def _notify_cannot_buyer_refund(c: Cardinal, fresh_order: dict[str, Any], chat_id: int) -> None:
    if _is_order_refundedish(fresh_order):
        apply_refund_gate(c, fresh_order, notify_chat_id=chat_id, force_check=False)
    elif is_post_panel_or_refunded(fresh_order):
        send_buyer_message(c, chat_id, "Заказ уже передан в работу.\nАвтоматическая отмена недоступна.")
    else:
        send_buyer_message(c, chat_id, BUYER_AUTO_CANCEL_UNAVAILABLE_TEXT)


def handle_buyer_cancel_command(
    c: Cardinal,
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Handle !отмена [order], pausing link input or issuing a pre-panel FunPay refund."""
    target_state = app_state if app_state is not None else rt.STATE
    match = re.match(r"^!отмена(?:\s+(.+))?$", msg_text.strip(), re.IGNORECASE)
    if not match:
        return False
    raw_ref = (match.group(1) or "").strip() or None
    order_record = _resolve_buyer_order_for_action(c, buyer_id, chat_id, raw_ref, command_name="!отмена")
    if not order_record:
        return True
    order_id = str(order_record.get("order_id"))
    fresh_record = get_order_data(order_id) or order_record
    allow_buyer_cancel = bool(load_config().get("allow_buyer_cancel_before_panel_order", False))
    force_refund_check = not allow_buyer_cancel
    if (force_refund_check or _is_order_refundedish(fresh_record)) and apply_refund_gate(
        c, fresh_record, notify_chat_id=chat_id, force_check=force_refund_check
    ):
        return True

    fresh_record = get_order_data(order_id) or fresh_record
    if _is_order_refundedish(fresh_record):
        apply_refund_gate(c, fresh_record, notify_chat_id=chat_id, force_check=False)
        return True

    state = get_buyer_flow_state(fresh_record)
    if (
        has_panel_order(fresh_record)
        or bool(fresh_record.get("panel_add_submitted"))
        or state in (BUYER_STATE_PANEL_CREATED, BUYER_STATE_COMPLETED, BUYER_STATE_FAILED)
    ):
        send_buyer_message(c, chat_id, "Заказ уже передан в работу.\nАвтоматическая отмена недоступна.")
        return True
    if not allow_buyer_cancel:
        ctx = _load_waiting_ctx(fresh_record, order_id, target_state)
        ctx.update({"order_id_funpay": order_id, "buyer_id": buyer_id, "chat_id": chat_id})
        if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_LINK_PAUSED, saved_link_marker=None, select_order=False, app_state=target_state):
            send_buyer_message(
                c, chat_id,
                "Ввод ссылки отменён.\n\nЗаказ FunPay не отменён.\nЕсли хотите отменить заказ, напишите продавцу.\nЧтобы снова отправить ссылку, напишите: !ссылка",
            )
        return True

    can_refund, fresh_order = _can_buyer_refund_pre_panel(c, fresh_record, buyer_id, chat_id, app_state=target_state)
    if not can_refund:
        _notify_cannot_buyer_refund(c, fresh_order, chat_id)
        return True
    _execute_buyer_refund(c, order_id, buyer_id, chat_id, target_state)
    return True
