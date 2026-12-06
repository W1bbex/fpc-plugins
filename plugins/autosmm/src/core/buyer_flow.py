"""Interactive buyer chat dialog for collecting and confirming order links."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..storage.defaults import DEFAULT_LINK_CONFIRM_TEMPLATE
from ..storage.storage import get_order_data, load_config, update_order_fields
from .buyer_messages import (
    BUYER_CONFIRM_REMINDER_SECONDS,
    BUYER_PANEL_CREATED_BLOCK_TEXT,
    CONFIRM_REMINDER_TEXT,
    _format_short_order_list,
    _render_template,
    _send_buyer_message,
)
from .buyer_state import (
    _build_waiting_context_from_order,
    _choose_waiting_candidate,
    _clear_selected_order_for_buyer,
    _get_buyer_orders,
    _get_waiting_candidates_for_message,
    _save_waiting_context,
    _transition_waiting_state,
)
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_LINK_PAUSED,
    BUYER_STATE_PANEL_CREATED,
    BUYER_STATE_WAITING_CONFIRM,
    BUYER_STATE_WAITING_LINK,
    _get_buyer_flow_state,
    _has_panel_order,
)
from .funpay_sync import _apply_refund_gate, _seconds_since_checked_at
from .links import (
    BUYER_CONFIRM_NO_WORDS,
    BUYER_CONFIRM_YES_WORDS,
    INVALID_LINK_SCHEME_TEXT,
    _extract_buyer_target,
    _extract_http_link,
    _looks_like_link_without_https,
    is_valid_buyer_target,
)
from .panel_submission import process_link_without_confirmation


def _send_link_confirmation_prompt(c: "Cardinal", chat_id: int, order_id: str, link_value: str) -> None:
    update_order_fields(order_id, last_prompt_ts=rt.now_str(), updated_at=rt.now_str())
    order_record = get_order_data(order_id) or {}
    cfg = load_config()
    template_text = (cfg.get("messages") or {}).get("buyer_link_received_confirm") or DEFAULT_LINK_CONFIRM_TEMPLATE
    message_text = _render_template(
        template_text,
        order_record,
        {
            "order_id_funpay": order_id,
            "link": link_value,
            "lot_title": order_record.get("lot_title") or order_record.get("service_name") or "—",
        },
    )
    _send_buyer_message(c, chat_id, message_text)


def _maybe_send_confirm_reminder(c: "Cardinal", chat_id: int, order_record: Dict) -> bool:
    order_id = str(order_record.get("order_id") or "")
    age = _seconds_since_checked_at(order_record.get("last_prompt_ts"))
    if age is not None and age < BUYER_CONFIRM_REMINDER_SECONDS:
        return False
    if order_id:
        update_order_fields(order_id, last_prompt_ts=rt.now_str(), updated_at=rt.now_str())
    _send_buyer_message(c, chat_id, CONFIRM_REMINDER_TEXT)
    return True


def _normalize_buyer_confirm_action(text_value: Any) -> str:
    return re.sub(r"\s+", " ", str(text_value or "").strip().lower()).strip(".!?,;: ")


def _handle_waiting_link_message(
    c: "Cardinal",
    order_record: Dict,
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: Optional[rt.AppState] = None,
) -> bool:
    """Process an incoming link or username while an order is waiting for target input."""
    target_state = app_state if app_state is not None else rt.STATE
    order_id = str(order_record.get("order_id"))
    link_ = _extract_buyer_target(msg_text)
    rt.logger.debug(f"[FP LINK TARGET] order=#{order_id}, raw='{msg_text}' -> extracted='{link_}'")
    if not link_:
        if _looks_like_link_without_https(msg_text):
            _send_buyer_message(c, chat_id, INVALID_LINK_SCHEME_TEXT)
            return True
        return False
    with rt.get_order_lock(order_id, state=target_state):
        fresh_record = get_order_data(order_id) or order_record
        if _apply_refund_gate(c, fresh_record, notify_chat_id=chat_id, force_check=True):
            return True
        if _has_panel_order(fresh_record) or bool(fresh_record.get("panel_add_submitted")):
            _send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
            return True
        state = _get_buyer_flow_state(fresh_record)
        if state not in (BUYER_STATE_WAITING_LINK, BUYER_STATE_WAITING_CONFIRM):
            if state in (BUYER_STATE_PANEL_CREATED, BUYER_STATE_COMPLETED, BUYER_STATE_FAILED):
                _send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
            return True
        ok, reason = is_valid_buyer_target(link_)
        if not ok:
            _send_buyer_message(c, chat_id, reason)
            return True
        with target_state.context_lock:
            cached = target_state.waiting_for_link.get(order_id)
            ctx = dict(cached) if isinstance(cached, dict) else None
        if not ctx:
            ctx = _build_waiting_context_from_order(fresh_record) or {}
        ctx.update({"buyer_id": buyer_id, "chat_id": chat_id, "order_id_funpay": order_id, "link": link_})
        if load_config().get("confirm_link", True):
            _transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_CONFIRM, saved_link_marker=link_, app_state=target_state)
            _send_link_confirmation_prompt(c, chat_id, order_id, link_)
            return True
        now_ts = time.time()
        ctx.setdefault("created_ts", now_ts)
        ctx["updated_ts"] = now_ts
        local_ctx = dict(ctx)
        _save_waiting_context(local_ctx, state=BUYER_STATE_WAITING_LINK, saved_link_marker=link_)
        with target_state.context_lock:
            target_state.waiting_for_link[order_id] = dict(local_ctx)
        process_link_without_confirmation(c, dict(local_ctx))
        _clear_selected_order_for_buyer(buyer_id, chat_id, app_state=target_state)
        return True


def _handle_waiting_confirm_message(
    c: "Cardinal",
    order_record: Dict,
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: Optional[rt.AppState] = None,
) -> bool:
    """Process confirmation (+/-) or replacement link while waiting for buyer confirmation."""
    target_state = app_state if app_state is not None else rt.STATE
    order_id = str(order_record.get("order_id"))
    lowered = _normalize_buyer_confirm_action(msg_text)
    link_ = _extract_buyer_target(msg_text)

    if not link_ and lowered not in BUYER_CONFIRM_YES_WORDS and lowered not in BUYER_CONFIRM_NO_WORDS:
        if _looks_like_link_without_https(msg_text):
            _send_buyer_message(c, chat_id, INVALID_LINK_SCHEME_TEXT)
            return True
        return _maybe_send_confirm_reminder(c, chat_id, order_record)

    with rt.get_order_lock(order_id, state=target_state):
        fresh_record = get_order_data(order_id) or order_record
        if _apply_refund_gate(c, fresh_record, notify_chat_id=chat_id, force_check=True):
            return True
        if _has_panel_order(fresh_record) or bool(fresh_record.get("panel_add_submitted")):
            _send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
            return True
        state = _get_buyer_flow_state(fresh_record)
        if state not in (BUYER_STATE_WAITING_LINK, BUYER_STATE_WAITING_CONFIRM):
            if state in (BUYER_STATE_PANEL_CREATED, BUYER_STATE_COMPLETED, BUYER_STATE_FAILED):
                _send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
            return True
        with target_state.context_lock:
            cached = target_state.waiting_for_link.get(order_id)
            ctx = dict(cached) if isinstance(cached, dict) else None
        if not ctx:
            ctx = _build_waiting_context_from_order(fresh_record) or {}
        ctx.update(
            {
                "buyer_id": buyer_id,
                "chat_id": chat_id,
                "order_id_funpay": order_id,
                "link": fresh_record.get("saved_link") or ctx.get("link") or fresh_record.get("customer_url") or "",
            }
        )

        if lowered in BUYER_CONFIRM_YES_WORDS:
            if not ctx.get("link"):
                _transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, saved_link_marker=None)
                _send_buyer_message(
                    c,
                    chat_id,
                    f"Ссылка/юзернейм не найдены.\n\n🧾 Заказ: #{order_id}\n\nОтправьте ссылку (https://...) или юзернейм (@channel) для запуска заказа.",
                )
                return True
            process_link_without_confirmation(c, ctx)
            _clear_selected_order_for_buyer(buyer_id, chat_id)
            return True

        if lowered in BUYER_CONFIRM_NO_WORDS:
            _transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, saved_link_marker=None)
            _send_buyer_message(
                c,
                chat_id,
                f"Текущие данные сброшены.\n\n🧾 Заказ: #{order_id}\n\nОтправьте новую ссылку (https://...) или юзернейм (@channel).",
            )
            return True

        if link_:
            ok, reason = is_valid_buyer_target(link_)
            if not ok:
                _send_buyer_message(c, chat_id, reason)
                return True
            ctx["link"] = link_
            _transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_CONFIRM, saved_link_marker=link_)
            _send_link_confirmation_prompt(c, chat_id, order_id, link_)
            return True

        return _maybe_send_confirm_reminder(c, chat_id, fresh_record)


def _handle_buyer_flow_message(
    c: "Cardinal",
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: Optional[rt.AppState] = None,
) -> bool:
    """Route a non-command buyer message through active or paused link-collection states."""
    target_state = app_state if app_state is not None else rt.STATE
    candidates = _get_waiting_candidates_for_message(buyer_id, chat_id)
    if not candidates:
        extracted_target = _extract_http_link(msg_text)
        if extracted_target and ("://" in extracted_target or extracted_target.startswith("@")):
            recent_orders = _get_buyer_orders(buyer_id, chat_id)
            if recent_orders:
                latest_order = recent_orders[0]
                if _get_buyer_flow_state(latest_order) == BUYER_STATE_COMPLETED:
                    return False
                if _apply_refund_gate(c, latest_order, notify_chat_id=chat_id, force_check=True):
                    return True
                if _has_panel_order(latest_order) or _get_buyer_flow_state(latest_order) in (
                    BUYER_STATE_PANEL_CREATED,
                    BUYER_STATE_FAILED,
                ):
                    _send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
                    return True
                if _get_buyer_flow_state(latest_order) == BUYER_STATE_LINK_PAUSED:
                    order_id = str(latest_order.get("order_id"))
                    with target_state.context_lock:
                        cached = target_state.waiting_for_link.get(order_id)
                        ctx = dict(cached) if isinstance(cached, dict) else None
                    if ctx is None:
                        ctx = _build_waiting_context_from_order(latest_order) or {}
                    _transition_waiting_state(
                        ctx,
                        order_id,
                        buyer_id,
                        chat_id,
                        BUYER_STATE_WAITING_LINK,
                        select_order=True,
                        app_state=target_state,
                    )
                    latest_order["buyer_flow_state"] = BUYER_STATE_WAITING_LINK
                    candidates = [latest_order]
        if not candidates:
            return False

    order_record = _choose_waiting_candidate(buyer_id, chat_id, candidates, app_state=target_state)
    if not order_record:
        lowered = _normalize_buyer_confirm_action(msg_text)
        if not _extract_http_link(msg_text) and lowered not in BUYER_CONFIRM_YES_WORDS and lowered not in BUYER_CONFIRM_NO_WORDS:
            return False
        _send_buyer_message(c, chat_id, _format_short_order_list(candidates, command_name="!ссылка"))
        return True

    state = _get_buyer_flow_state(order_record)
    if state == BUYER_STATE_WAITING_LINK:
        return _handle_waiting_link_message(c, order_record, msg_text, buyer_id, chat_id, app_state=target_state)
    if state == BUYER_STATE_WAITING_CONFIRM:
        return _handle_waiting_confirm_message(c, order_record, msg_text, buyer_id, chat_id, app_state=target_state)
    return False
