"""Shared Telegram outbound notification helpers usable by services and UI handlers."""

from __future__ import annotations

import re
from typing import Any

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^>]*>")
_PERMANENT_TG_ERROR_MARKERS = (
    "chat not found",
    "bot was blocked",
    "user is deactivated",
    "have no rights",
    "message is too long",
    "can't parse entities",
    "forbidden: bot is not a member",
)


def build_order_url_markup(order_url: str) -> InlineKeyboardMarkup:
    """Build a single-button inline keyboard pointing to a FunPay order page."""
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("Перейти к заказу", url=order_url))
    return kb


def _strip_incomplete_html_tail(prefix: str) -> str:
    last_lt = prefix.rfind("<")
    last_gt = prefix.rfind(">")
    if last_lt > last_gt:
        prefix = prefix[:last_lt]
    last_amp = prefix.rfind("&")
    last_semi = prefix.rfind(";")
    if last_amp > last_semi:
        prefix = prefix[:last_amp]
    return prefix


def _closing_html_tags(snippet: str) -> str:
    stack: list[str] = []
    for match in _HTML_TAG_RE.finditer(snippet):
        is_close = bool(match.group(1))
        tag = match.group(2).lower()
        if is_close:
            if tag in stack:
                while stack:
                    popped = stack.pop()
                    if popped == tag:
                        break
        elif not match.group(0).endswith("/>"):
            stack.append(tag)
    return "".join(f"</{tag}>" for tag in reversed(stack))


def truncate_telegram_message(
    text: str,
    *,
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH,
    parse_mode: str | None = None,
) -> str:
    """Clamp outbound Telegram text within API length limits without breaking HTML tags."""
    raw = str(text or "")
    if len(raw) <= max_length:
        return raw
    if max_length <= 1:
        return raw[:max(0, max_length)]
    is_html = str(parse_mode or "").upper() == "HTML"
    if not is_html:
        return raw[: max_length - 1].rstrip() + "…"

    budget = max_length - 1
    while budget > 0:
        head = _strip_incomplete_html_tail(raw[:budget]).rstrip()
        closing = _closing_html_tags(head)
        candidate = f"{head}…{closing}"
        if len(candidate) <= max_length:
            return candidate
        budget -= max(1, len(candidate) - max_length)
    return raw[: max_length - 1] + "…"


def is_permanent_tg_error(exc: BaseException) -> bool:
    """Return True for Telegram delivery errors that will not succeed on blind retry."""
    err_code = getattr(exc, "error_code", None)
    if err_code in (400, 403):
        return True
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _PERMANENT_TG_ERROR_MARKERS)


def send_tg_notification_result(
    chat_id: Any,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: str | None = None,
    disable_web_page_preview: bool = False,
    cardinal: Any = None,
    state: rt.AppState | None = None,
) -> tuple[bool, bool]:
    """Send a Telegram message and return `(sent, is_permanent_failure)`."""
    target_state = state if state is not None else rt.STATE
    bot = target_state.bot or getattr(
        getattr(cardinal or target_state.cardinal_instance, "telegram", None),
        "bot",
        None,
    )
    if not bot or not chat_id:
        return False, False
    safe_text = truncate_telegram_message(text, parse_mode=parse_mode)
    try:
        kwargs: dict[str, Any] = {}
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if disable_web_page_preview:
            kwargs["disable_web_page_preview"] = disable_web_page_preview
        bot.send_message(chat_id, safe_text, **kwargs)
        return True, False
    except Exception as exc:
        rt.logger.error("Failed to send Telegram notification to chat %s: %s", chat_id, exc)
        return False, is_permanent_tg_error(exc)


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
    sent, _permanent = send_tg_notification_result(
        chat_id,
        text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
        disable_web_page_preview=disable_web_page_preview,
        cardinal=cardinal,
        state=state,
    )
    return sent
