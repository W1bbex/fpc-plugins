"""Telegram callback and command registration helpers with auth and telemetry gating."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal
    from telebot import types

from .. import runtime as rt
from ..services.telemetry import telemetry_gate_allows_menu
from .common import is_authorized_tg_user
from .telemetry import show_telemetry_gate

logger = logging.getLogger("FPC.autosmm")


def make_exact_cb_filter(target: str) -> Callable[[types.CallbackQuery], bool]:
    """Return a callback filter matching one exact callback_data value."""

    def _matches(call: types.CallbackQuery) -> bool:
        data = getattr(call, "data", None)
        return isinstance(data, str) and data == target

    return _matches


def make_prefix_cb_filter(prefix: str) -> Callable[[types.CallbackQuery], bool]:
    """Return a callback filter matching callback_data values by prefix."""

    def _matches(call: types.CallbackQuery) -> bool:
        data = getattr(call, "data", None)
        return isinstance(data, str) and data.startswith(prefix)

    return _matches


def make_authorized_msg_handler(fn: Callable[[types.Message], Any]) -> Callable[[types.Message], None]:
    """Wrap a Telegram message handler with authorization enforcement."""

    def _guarded_msg(message: types.Message) -> None:
        user_id = getattr(getattr(message, "from_user", None), "id", None)
        if not is_authorized_tg_user(user_id):
            logger.warning(f"[TG CMD BLOCKED] unauthorized user={user_id} handler={fn.__name__}")
            return
        fn(message)

    return _guarded_msg


def _safe_answer_cb(call: types.CallbackQuery) -> None:
    try:
        rt.STATE.bot.answer_callback_query(call.id)
    except Exception as ans_exc:
        logger.debug(f"answer_callback_query failed: {ans_exc}")


def _wrap_guarded_callback(
    fn: Callable[..., Any],
    allowed_without_telemetry: frozenset[str],
) -> Callable[[types.CallbackQuery], Any]:
    fn_name = getattr(fn, "__name__", str(fn))

    def _guarded_callback(call: types.CallbackQuery) -> Any:
        user = getattr(call, "from_user", None)
        user_id = getattr(user, "id", None)
        username = getattr(user, "username", "") or ""
        data = str(getattr(call, "data", "") or "")
        if not is_authorized_tg_user(user_id):
            logger.warning(f"[TG CALLBACK BLOCKED] unauthorized user={user_id} (@{username}) data='{data}' func={fn_name}")
            _safe_answer_cb(call)
            return None
        logger.debug(f"[TG CALLBACK] user={user_id} (@{username}) data='{data}' func={fn_name}")
        msg_obj = getattr(call, "message", None)
        msg_chat_id = getattr(getattr(msg_obj, "chat", None), "id", None)
        msg_id = getattr(msg_obj, "message_id", None)
        rt.bump_screen_revision(msg_chat_id, msg_id)
        if data not in allowed_without_telemetry and not telemetry_gate_allows_menu():
            _safe_answer_cb(call)
            if msg_chat_id is not None and msg_id is not None:
                show_telemetry_gate(msg_chat_id, message_id=msg_id)
            return None
        return fn(call)

    return _guarded_callback


def register_telegram_routes(
    c_: Cardinal,
    *,
    exact_routes: Sequence[tuple[str, Callable[..., Any]]],
    prefix_routes: Sequence[tuple[str, Callable[..., Any]]],
    allowed_without_telemetry: frozenset[str],
    edit_lot_cb: Callable[..., Any],
    page_nav_cb: Callable[..., Any],
    restore_state: str,
    restore_upload_handler: Callable[..., Any],
    settings_cmd: Callable[[types.Message], Any],
    chatid_cmd: Callable[[types.Message], Any],
    debug_cmd: Callable[[types.Message], Any],
) -> None:
    """Register AutoSMM Telegram file, callback, and command handlers with guards."""

    def _add_cb(fn: Callable[..., Any], *, func: Callable[[types.CallbackQuery], bool]) -> None:
        c_.telegram.cbq_handler(_wrap_guarded_callback(fn, allowed_without_telemetry), func=func)

    c_.telegram.file_handler(restore_state, restore_upload_handler)
    for route_name, handler in exact_routes:
        _add_cb(handler, func=make_exact_cb_filter(route_name))
    for prefix, handler in prefix_routes:
        _add_cb(handler, func=make_prefix_cb_filter(prefix))

    _add_cb(
        edit_lot_cb,
        func=lambda call: (
            isinstance(call.data, str)
            and call.data.startswith("asmm:edit_lot_")
            and not call.data.startswith("asmm:edit_lot_search_")
        ),
    )
    _add_cb(
        page_nav_cb,
        func=lambda call: isinstance(call.data, str) and call.data.startswith(("asmm:prev_page_", "asmm:next_page_")),
    )
    c_.telegram.msg_handler(make_authorized_msg_handler(settings_cmd), commands=["autosmm"])
    c_.telegram.msg_handler(make_authorized_msg_handler(chatid_cmd), commands=["chatid"])
    c_.telegram.msg_handler(make_authorized_msg_handler(debug_cmd), commands=["autosmm_debug"])
