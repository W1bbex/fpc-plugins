"""Shared Telegram outbound notification helpers usable by services and UI handlers."""

from __future__ import annotations

from typing import Any

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt


def build_order_url_markup(order_url: str) -> InlineKeyboardMarkup:
    """Build a single-button inline keyboard pointing to a FunPay order page."""
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("Перейти к заказу", url=order_url))
    return kb


def send_tg_notification(
    chat_id: Any,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: str | None = None,
    disable_web_page_preview: bool = False,
    cardinal: Any = None,
    state: rt.AppState | None = None,
) -> bool:
    """Send a Telegram message via the active Cardinal bot, returning False on failure."""
    target_state = state if state is not None else rt.STATE
    bot = target_state.bot or getattr(
        getattr(cardinal or target_state.cardinal_instance, "telegram", None),
        "bot",
        None,
    )
    if not bot or not chat_id:
        return False
    try:
        kwargs: dict[str, Any] = {}
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if disable_web_page_preview:
            kwargs["disable_web_page_preview"] = disable_web_page_preview
        bot.send_message(chat_id, text, **kwargs)
        return True
    except Exception as exc:
        rt.logger.error("Failed to send Telegram notification to chat %s: %s", chat_id, exc)
        return False
