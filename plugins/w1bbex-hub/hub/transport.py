"""Telegram HTML transport with graceful styling and custom emoji fallbacks."""

from __future__ import annotations

import collections
import html
import threading
from collections.abc import Callable
from typing import Any

from .runtime import CB_ANSWERED, logger
from .ui.icons import without_custom_emojis
from .ui.kit import (
    has_custom_button_icons,
    has_styled_buttons,
    strip_button_icons,
    strip_button_styles,
)

_ACKED_CALLBACKS_MAX = 2048
_MAX_TG_HTML_CHARS = 4096


def _escape_bounded_html(text: str, limit: int = _MAX_TG_HTML_CHARS) -> str:
    """Escape text for Telegram HTML without splitting entities or exceeding message cap."""
    raw = text or ""
    escaped = html.escape(raw)
    if len(escaped) <= limit:
        return escaped
    lo, hi = 0, len(raw)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = html.escape(raw[:mid].rstrip() + "…") if mid < len(raw) else escaped
        if len(candidate) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best or "…"


def is_authorized(tg: Any, user: Any) -> bool:
    """Return True when the Telegram user belongs to Cardinal's authorized admins."""
    if tg is None or user is None:
        return False
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False
    auth_users = getattr(tg, "authorized_users", None)
    if isinstance(auth_users, (dict, set, list, tuple)):
        return user_id in auth_users
    return False


def call_tg_html(invoke: Callable[[str, Any], Any], text: str, reply_markup: Any = None,
                 ignore_not_modified: bool = False) -> Any:
    """Retry only known Telegram presentation failures, preserving readable content."""
    for _ in range(4):
        try:
            return invoke(text, reply_markup)
        except Exception as exc:
            reason = str(exc).lower()
            if ignore_not_modified and "message is not modified" in reason:
                return None
            if any(word in reason for word in ("custom emoji", "custom_emoji", "premium", "emoticon", "document_invalid")):
                plain_text = without_custom_emojis(text)
                if plain_text != text or has_custom_button_icons(reply_markup):
                    text = plain_text
                    if reply_markup is not None:
                        reply_markup = strip_button_icons(reply_markup)
                    continue
            if "style" in reason and has_styled_buttons(reply_markup):
                reply_markup = strip_button_styles(reply_markup)
                continue
            if "can't parse entities" in reason and "<" in text:
                plain_text = without_custom_emojis(text)
                text = plain_text if plain_text != text else html.escape(text)
                continue
            raise
    raise RuntimeError("Telegram rejected message presentation after compatibility retries")


class TelegramTransport:
    """Reusable Telegram message transport owning callback ack state."""

    def __init__(self, bot: Any = None) -> None:
        self.bot: Any = bot
        self._acked_lock: threading.Lock = threading.Lock()
        self._acked_callbacks: collections.OrderedDict[str, None] = collections.OrderedDict()

    def _get_acked_lock(self) -> threading.Lock:
        return self._acked_lock

    def _mark_acked(self, cb_id: str | None) -> None:
        if cb_id is None:
            return
        with self._acked_lock:
            if cb_id in self._acked_callbacks:
                self._acked_callbacks.move_to_end(cb_id)
            else:
                self._acked_callbacks[cb_id] = None
                while len(self._acked_callbacks) > _ACKED_CALLBACKS_MAX:
                    self._acked_callbacks.popitem(last=False)

    def _unack(self, cb_id: str | None) -> None:
        if cb_id is None:
            return
        with self._acked_lock:
            self._acked_callbacks.pop(cb_id, None)

    def release_callback(self, callback: Any) -> None:
        """Drop a callback query ID from the in-flight acknowledgement cache."""
        cb_id = getattr(callback, "id", None)
        if cb_id is not None:
            self._unack(cb_id)

    def is_acked(self, callback: Any) -> bool:
        """Return True if the callback query has already been acknowledged."""
        cb_id = getattr(callback, "id", None)
        lock = self._get_acked_lock()
        with lock:
            return bool(
                getattr(callback, "_hub_acked", False)
                or (cb_id is not None and cb_id in self._acked_callbacks)
            )

    def ack(self, callback: Any, text: str | None = None) -> None:
        cb_id = getattr(callback, "id", None)
        if self.is_acked(callback):
            return
        trimmed = text[:200] if text else None
        self.bot.answer_callback_query(callback.id, trimmed, show_alert=False)
        callback._hub_acked = True
        self._mark_acked(cb_id)

    def alert(self, callback: Any, text: str, show_alert: bool = True) -> Any:
        cb_id = getattr(callback, "id", None)
        lock = self._get_acked_lock()
        with lock:
            is_acked = getattr(callback, "_hub_acked", False) or (cb_id is not None and cb_id in self._acked_callbacks)
        trimmed = (text or "")[:200]
        if is_acked:
            if show_alert and getattr(callback, "message", None):
                self.send_html(callback.message.chat.id, _escape_bounded_html(text))
            return CB_ANSWERED
        try:
            self.bot.answer_callback_query(callback.id, trimmed, show_alert=show_alert)
            callback._hub_acked = True
            self._mark_acked(cb_id)
        except Exception:
            if show_alert and getattr(callback, "message", None):
                try:
                    self.send_html(callback.message.chat.id, _escape_bounded_html(text))
                except Exception:
                    logger.debug("Fallback alert send_html failed", exc_info=True)
        return CB_ANSWERED

    def send_html(self, chat_id: int, text: str, **kw: Any) -> Any:
        markup = kw.pop("reply_markup", None)
        return call_tg_html(
            lambda t, rm: self.bot.send_message(chat_id, t, parse_mode="HTML", **kw, reply_markup=rm),
            text, markup,
        )

    def edit_html(self, text: str, chat_id: int, message_id: int, **kw: Any) -> Any:
        markup = kw.pop("reply_markup", None)
        return call_tg_html(
            lambda t, rm: self.bot.edit_message_text(t, chat_id, message_id, parse_mode="HTML", **kw, reply_markup=rm),
            text, markup, ignore_not_modified=True,
        )

    def reply_html(self, message: Any, text: str, **kw: Any) -> Any:
        markup = kw.pop("reply_markup", None)
        return call_tg_html(
            lambda t, rm: self.bot.reply_to(message, t, parse_mode="HTML", **kw, reply_markup=rm),
            text, markup,
        )
