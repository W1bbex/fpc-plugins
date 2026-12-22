"""Interactive buyer chat dialog for collecting and confirming order links."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..storage.defaults import DEFAULT_LINK_CONFIRM_TEMPLATE
from ..storage.storage import get_order_data, load_config, update_order_fields
from .buyer_messages import (
    BUYER_CONFIRM_REMINDER_SECONDS,
    BUYER_PANEL_CREATED_BLOCK_TEXT,
    CONFIRM_REMINDER_TEXT,
    format_short_order_list,
    render_template,
    send_buyer_message,
)
from .buyer_state import (
    build_waiting_context_from_order,
    choose_waiting_candidate,
    clear_selected_order_for_buyer,
    get_buyer_orders,
    get_waiting_candidates_for_message,
    is_post_panel_or_refunded,
    save_waiting_context,
    transition_waiting_state,
)
from .engine import (
    BUYER_STATE_COMPLETED,
    BUYER_STATE_FAILED,
    BUYER_STATE_LINK_PAUSED,
    BUYER_STATE_PANEL_CREATED,
    BUYER_STATE_WAITING_CONFIRM,
    BUYER_STATE_WAITING_LINK,
    get_buyer_flow_state,
    has_panel_order,
)
from .funpay_sync import apply_refund_gate, seconds_since_checked_at
from .links import (
    BUYER_CONFIRM_NO_WORDS,
    BUYER_CONFIRM_YES_WORDS,
    INVALID_LINK_SCHEME_TEXT,
    extract_buyer_target,
    extract_http_link,
    is_valid_buyer_target,
    looks_like_link_without_https,
)
from .panel_submission import process_link_without_confirmation


def _send_link_confirmation_prompt(c: Cardinal, chat_id: int, order_id: str, link_value: str) -> None:
    update_order_fields(order_id, last_prompt_ts=rt.now_str(), updated_at=rt.now_str())
    order_record = get_order_data(order_id) or {}
    cfg = load_config()
    template_text = (cfg.get("messages") or {}).get("buyer_link_received_confirm") or DEFAULT_LINK_CONFIRM_TEMPLATE
    message_text = render_template(
        template_text,
        order_record,
        {
            "order_id_funpay": order_id,
            "link": link_value,
            "lot_title": order_record.get("lot_title") or order_record.get("service_name") or "—",
        },
    )
    send_buyer_message(c, chat_id, message_text)


def _maybe_send_confirm_reminder(c: Cardinal, chat_id: int, order_record: dict[str, Any]) -> bool:
    order_id = str(order_record.get("order_id") or "")
    age = seconds_since_checked_at(order_record.get("last_prompt_ts"))
    if age is not None and age < BUYER_CONFIRM_REMINDER_SECONDS:
        return False
    if order_id:
        update_order_fields(order_id, last_prompt_ts=rt.now_str(), updated_at=rt.now_str())
    send_buyer_message(c, chat_id, CONFIRM_REMINDER_TEXT)
    return True


def _is_explicit_link_or_handle(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text and ("://" in text or text.startswith("@")))


def _clear_selection_if_left_waiting(
    buyer_id: Any,
    chat_id: int,
    order_id: str,
    target_state: rt.AppState,
) -> None:
    post_record = get_order_data(order_id)
    if post_record is not None and not is_post_panel_or_refunded(post_record):
        return
    clear_selected_order_for_buyer(buyer_id, chat_id, app_state=target_state)


def _normalize_buyer_confirm_action(text_value: Any) -> str:
    return re.sub(r"\s+", " ", str(text_value or "").strip().lower()).strip(".!?,;: ")


def _prepare_waiting_order_context(
    c: Cardinal,
    order_record: dict[str, Any],
    order_id: str,
    buyer_id: Any,
    chat_id: int,
    target_state: rt.AppState,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    fresh_record = get_order_data(order_id) or order_record
    if apply_refund_gate(c, fresh_record, notify_chat_id=chat_id, force_check=True):
        return None, None, ""
    fresh_record = get_order_data(order_id) or fresh_record
    if has_panel_order(fresh_record) or bool(fresh_record.get("panel_add_submitted")):
        send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return None, None, ""
    state = get_buyer_flow_state(fresh_record)
    if state not in (BUYER_STATE_WAITING_LINK, BUYER_STATE_WAITING_CONFIRM):
        if state in (BUYER_STATE_PANEL_CREATED, BUYER_STATE_COMPLETED, BUYER_STATE_FAILED):
            send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return None, None, state
    with target_state.context_lock:
        cached = target_state.waiting_for_link.get(order_id)
        ctx = dict(cached) if isinstance(cached, dict) else None
    if not ctx:
        ctx = build_waiting_context_from_order(fresh_record) or {}
    return fresh_record, ctx, state


def _handle_waiting_link_message(
    c: Cardinal,
    order_record: dict[str, Any],
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Process an incoming link or username while an order is waiting for target input."""
    target_state = app_state if app_state is not None else rt.STATE
    order_id = str(order_record.get("order_id"))
    link_ = extract_buyer_target(msg_text)
    rt.logger.debug(f"[FP LINK TARGET] order=#{order_id}, raw='{msg_text}' -> extracted='{link_}'")
    if not link_:
        if looks_like_link_without_https(msg_text):
            send_buyer_message(c, chat_id, INVALID_LINK_SCHEME_TEXT)
            return True
        return False
    fresh_record, ctx, _state = _prepare_waiting_order_context(c, order_record, order_id, buyer_id, chat_id, target_state)
    if fresh_record is None or ctx is None:
        return True
    ok, reason = is_valid_buyer_target(link_)
    if not ok:
        send_buyer_message(c, chat_id, reason)
        return True
    ctx.update({"buyer_id": buyer_id, "chat_id": chat_id, "order_id_funpay": order_id, "link": link_})
    if load_config().get("confirm_link", True):
        if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_CONFIRM, saved_link_marker=link_, app_state=target_state):
            _send_link_confirmation_prompt(c, chat_id, order_id, link_)
        return True
    now_ts = time.time()
    ctx.setdefault("created_ts", now_ts)
    ctx["updated_ts"] = now_ts
    local_ctx = dict(ctx)
    if not save_waiting_context(local_ctx, state=BUYER_STATE_WAITING_LINK, saved_link_marker=link_):
        return True
    with target_state.context_lock:
        target_state.waiting_for_link[order_id] = dict(local_ctx)
    process_link_without_confirmation(c, dict(local_ctx, expected_saved_link=link_), app_state=target_state)
    _clear_selection_if_left_waiting(buyer_id, chat_id, order_id, target_state)
    return True


def _confirm_waiting_link(
    c: Cardinal,
    order_record: dict[str, Any],
    fresh_record: dict[str, Any],
    ctx: dict[str, Any],
    *,
    order_id: str,
    buyer_id: Any,
    chat_id: int,
    state: str,
    target_state: rt.AppState,
) -> bool:
    if state != BUYER_STATE_WAITING_CONFIRM or order_record.get("saved_link") != fresh_record.get("saved_link"):
        return True
    if not fresh_record.get("saved_link"):
        if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, saved_link_marker=None, app_state=target_state):
            send_buyer_message(
                c,
                chat_id,
                f"Ссылка/юзернейм не найдены.\n\n🧾 Заказ: #{order_id}\n\nОтправьте ссылку (https://...) или юзернейм (@channel) для запуска заказа.",
            )
        return True
    process_link_without_confirmation(c, dict(ctx, expected_saved_link=ctx["link"]), app_state=target_state)
    _clear_selection_if_left_waiting(buyer_id, chat_id, order_id, target_state)
    return True


def _replace_waiting_link(
    c: Cardinal,
    ctx: dict[str, Any],
    link_: str,
    *,
    order_id: str,
    buyer_id: Any,
    chat_id: int,
    target_state: rt.AppState,
) -> bool:
    ok, reason = is_valid_buyer_target(link_)
    if not ok:
        send_buyer_message(c, chat_id, reason)
        return True
    ctx["link"] = link_
    if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_CONFIRM, saved_link_marker=link_, app_state=target_state):
        _send_link_confirmation_prompt(c, chat_id, order_id, link_)
    return True


def _handle_waiting_confirm_message(
    c: Cardinal,
    order_record: dict[str, Any],
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Process confirmation (+/-) or replacement link while waiting for buyer confirmation."""
    target_state = app_state if app_state is not None else rt.STATE
    order_id = str(order_record.get("order_id"))
    lowered = _normalize_buyer_confirm_action(msg_text)
    link_ = extract_buyer_target(msg_text)
    saved_existing = order_record.get("saved_link") or order_record.get("customer_url")
    if link_ and not _is_explicit_link_or_handle(link_) and _is_explicit_link_or_handle(saved_existing):
        link_ = None

    if not link_ and lowered not in BUYER_CONFIRM_YES_WORDS and lowered not in BUYER_CONFIRM_NO_WORDS:
        if looks_like_link_without_https(msg_text):
            send_buyer_message(c, chat_id, INVALID_LINK_SCHEME_TEXT)
            return True
        return _maybe_send_confirm_reminder(c, chat_id, order_record)

    fresh_record, ctx, state = _prepare_waiting_order_context(c, order_record, order_id, buyer_id, chat_id, target_state)
    if fresh_record is None or ctx is None:
        return True
    ctx.update(
        {
            "buyer_id": buyer_id,
            "chat_id": chat_id,
            "order_id_funpay": order_id,
            "link": fresh_record.get("saved_link") or ctx.get("link") or fresh_record.get("customer_url") or "",
        }
    )

    if lowered in BUYER_CONFIRM_YES_WORDS:
        return _confirm_waiting_link(
            c, order_record, fresh_record, ctx,
            order_id=order_id, buyer_id=buyer_id, chat_id=chat_id, state=state, target_state=target_state,
        )
    if lowered in BUYER_CONFIRM_NO_WORDS:
        if transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, saved_link_marker=None, app_state=target_state):
            send_buyer_message(
                c, chat_id,
                f"Текущие данные сброшены.\n\n🧾 Заказ: #{order_id}\n\nОтправьте новую ссылку (https://...) или юзернейм (@channel).",
            )
        return True
    if link_:
        return _replace_waiting_link(
            c, ctx, link_, order_id=order_id, buyer_id=buyer_id, chat_id=chat_id, target_state=target_state,
        )
    return _maybe_send_confirm_reminder(c, chat_id, fresh_record)


def _try_resume_paused_order_for_link(
    c: Cardinal,
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    target_state: rt.AppState,
) -> tuple[bool, list[dict[str, Any]]]:
    extracted_target = extract_http_link(msg_text)
    if not (extracted_target and ("://" in extracted_target or extracted_target.startswith("@"))):
        return False, []
    recent_orders = get_buyer_orders(buyer_id, chat_id)
    if not recent_orders:
        return False, []
    latest_order = recent_orders[0]
    latest_state = get_buyer_flow_state(latest_order)
    if latest_state != BUYER_STATE_LINK_PAUSED:
        return False, []
    if apply_refund_gate(c, latest_order, notify_chat_id=chat_id, force_check=True):
        return True, []
    if has_panel_order(latest_order) or bool(latest_order.get("panel_add_submitted")):
        send_buyer_message(c, chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return True, []
    order_id = str(latest_order.get("order_id"))
    with target_state.context_lock:
        cached = target_state.waiting_for_link.get(order_id)
        ctx = dict(cached) if isinstance(cached, dict) else None
    if ctx is None:
        ctx = build_waiting_context_from_order(latest_order) or {}
    if not transition_waiting_state(ctx, order_id, buyer_id, chat_id, BUYER_STATE_WAITING_LINK, select_order=True, app_state=target_state):
        return True, []
    latest_order["buyer_flow_state"] = BUYER_STATE_WAITING_LINK
    return False, [latest_order]


def handle_buyer_flow_message(
    c: Cardinal,
    msg_text: str,
    buyer_id: Any,
    chat_id: int,
    *,
    app_state: rt.AppState | None = None,
) -> bool:
    """Route a non-command buyer message through active or paused link-collection states."""
    target_state = app_state if app_state is not None else rt.STATE
    candidates = get_waiting_candidates_for_message(buyer_id, chat_id)
    if not candidates:
        handled, candidates = _try_resume_paused_order_for_link(c, msg_text, buyer_id, chat_id, target_state)
        if handled:
            return True
        if not candidates:
            return False

    order_record = choose_waiting_candidate(buyer_id, chat_id, candidates, app_state=target_state)
    if not order_record:
        lowered = _normalize_buyer_confirm_action(msg_text)
        if not extract_http_link(msg_text) and lowered not in BUYER_CONFIRM_YES_WORDS and lowered not in BUYER_CONFIRM_NO_WORDS:
            return False
        send_buyer_message(c, chat_id, format_short_order_list(candidates, command_name="!ссылка"))
        return True

    state = get_buyer_flow_state(order_record)
    if state == BUYER_STATE_WAITING_LINK:
        return _handle_waiting_link_message(c, order_record, msg_text, buyer_id, chat_id, app_state=target_state)
    if state == BUYER_STATE_WAITING_CONFIRM:
        return _handle_waiting_confirm_message(c, order_record, msg_text, buyer_id, chat_id, app_state=target_state)
    return False
