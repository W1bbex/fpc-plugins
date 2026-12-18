"""AutoSMM plugin entrypoint: Cardinal hooks, FunPay event routing, and TG command registration."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, List, Tuple

if TYPE_CHECKING:
    from cardinal import Cardinal

from telebot import types

from . import runtime as rt
from .core.buyer_recovery import _recover_buyer_flow_runtime
from .core.funpay_events import (
    auto_smm_handler,
    reconcile_missed_funpay_orders,
    replay_pending_inbox_events,
    start_event_workers,
    stop_event_workers,
)
from .core.orders import start_order_checking, sync_status_seq_floor
from .services.telemetry import (
    TELEMETRY_SECURITY_URL,
    _maybe_notify_telemetry_guest_expiring,
    _telemetry_gate_allows_menu,
)
from .storage.storage import (
    CONFIG_LOCK,
    load_config,
    migrate_autosmm_files_from_legacy_if_needed,
)
from .tg.analytics import (
    analytics_less,
    analytics_more,
    analytics_period,
    show_orders,
)
from .tg.common import (
    STATE_RESTORE_BACKUP,
    _is_authorized_tg_user,
    h,
    ui_input_back_callback,
    ui_input_cancel_callback,
)
from .tg.files import (
    _send_log_file_async,
    autosmm_cleanup_menu,
    export_errors,
    files_menu_callback,
    full_autosmm_delete_confirm,
    full_autosmm_delete_prompt,
    full_backup_confirm,
    full_backup_prompt,
    handle_backup_restore_upload,
    inbox_clear_dead_callback,
    inbox_dead_letters_menu,
    inbox_requeue_all_callback,
    restore_backup_prompt,
    send_dead_letter_notification,
)
from .tg.lot_editor import (
    add_new_lot,
    change_fallback_id_prompt,
    change_fallback_snum_prompt,
    change_id,
    change_name,
    change_quantity,
    change_snum,
    clear_fallback_callback,
    cycle_link_fmt_callback,
    lot_input_back_callback,
)
from .tg.lots import (
    confirm_delete_one_lot_callback,
    delete_one_lot_callback,
    edit_lot_callback,
    edit_lot_from_search,
    lot_settings,
    page_navigation,
    return_to_lots,
    search_lot_prompt,
    search_page_navigation,
    search_results_back,
    show_lots_list,
)
from .tg.panels import (
    add_service,
    api_page_callback,
    api_service_callback,
    api_settings_callback,
    check_balance,
    confirm_delete_service_callback,
    delete_service,
    edit_apikey,
    edit_apiname,
    edit_apinum,
    edit_apiurl,
    refresh_api_balances_callback,
)
from .tg.settings import (
    add_website_prompt,
    allowed_websites_page_callback,
    auto_smm_settings,
    buyer_flow_settings,
    confirm_delete_website_callback,
    disable_notifications,
    enable_auto_refunds,
    enable_buyer_cancel_before_panel,
    links_menu_callback,
    manage_websites,
    misc_settings_callback,
    remove_website_prompt,
    reset_valid_links_confirm,
    reset_valid_links_prompt,
    return_to_settings,
    seller_notifications_settings,
    send_test_notification,
    set_notification_chat_id,
    show_allowed_websites_list,
    toggle_auto_refunds,
    toggle_buyer_cancel_before_panel,
    toggle_confirm_link,
    toggle_fallback,
    use_current_chat_for_notifications,
)
from .tg.telemetry import (
    _show_telemetry_gate,
    build_telemetry_guest_warning_markup,
    telemetry_accept_callback,
    telemetry_guest_7d_callback,
    telemetry_refuse_callback,
)
from .tg.templates import (
    edit_messages_menu,
    edit_msg_completion,
    edit_msg_confirmation,
    edit_msg_link_confirm,
    edit_msg_payment,
    reset_message_texts_confirm,
    reset_message_texts_prompt,
    template_edit_callback,
    template_reset_confirm_callback,
    template_reset_prompt_callback,
    template_view_callback,
)

# =========================================================
# META / BOOTSTRAP
# =========================================================

NAME = rt.NAME
VERSION = rt.VERSION
DESCRIPTION = rt.DESCRIPTION
CREDITS = rt.CREDITS
UUID = rt.UUID
SETTINGS_PAGE = rt.SETTINGS_PAGE

LOGGER_PREFIX = rt.LOGGER_PREFIX
logger = logging.getLogger("FPC.autosmm")

rt.configure_paths(Path(__file__).resolve())
CARDINAL_ROOT = rt.PATHS.cardinal_root


def _bootstrap_runtime() -> None:
    """Create runtime storage dirs, run one-time legacy migrations, and attach file logger."""
    rt.ensure_storage_dirs()
    migrate_autosmm_files_from_legacy_if_needed()
    rt.init_logging()
    rt.prune_stale_contexts()


# =========================================================
# TELEGRAM INIT / BACKGROUND WORKERS
# =========================================================


def send_chat_id(message: types.Message) -> None:
    try:
        rt.STATE.bot.send_message(
            message.chat.id,
            f"🆔 <b>Chat ID</b>\n\n"
            f"Текущий chat_id:\n"
            f"<code>{h(message.chat.id)}</code>\n\n"
            f"<i>Используйте его в настройках уведомлений AutoSMM.</i>",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning(f"CHATID COMMAND FAILED: {exc}")


def _start_background_threads(c_: Cardinal) -> None:
    def _replay_inbox(c: Any, *, app_state: Any = None) -> int:
        return replay_pending_inbox_events(
            c,
            app_state=app_state,
            dead_letter_notify_fn=send_dead_letter_notification,
        )

    def _reconcile_orders(c: Any, *, app_state: Any = None) -> int:
        return reconcile_missed_funpay_orders(
            c,
            app_state=app_state,
            dead_letter_notify_fn=send_dead_letter_notification,
        )

    def _check_telemetry(c: Any) -> Any:
        return _maybe_notify_telemetry_guest_expiring(
            c,
            warning_markup_fn=lambda: build_telemetry_guest_warning_markup(TELEMETRY_SECURITY_URL),
        )

    if not rt.STATE.order_check_thread or not rt.STATE.order_check_thread.is_alive():
        rt.STATE.order_check_thread = threading.Thread(
            target=start_order_checking,
            args=(c_,),
            kwargs={
                "replay_inbox_fn": _replay_inbox,
                "reconcile_orders_fn": _reconcile_orders,
                "check_telemetry_fn": _check_telemetry,
            },
            daemon=True,
        )
        rt.STATE.order_check_thread.start()
    start_event_workers(dead_letter_notify_fn=send_dead_letter_notification)


_EXACT_CALLBACK_ROUTES: List[Tuple[str, Callable[[types.CallbackQuery], Any]]] = [
    ("asmm:manage_websites", manage_websites),
    ("asmm:show_allowed_websites_list", show_allowed_websites_list),
    ("asmm:add_website", add_website_prompt),
    ("asmm:reset_valid_links_prompt", reset_valid_links_prompt),
    ("asmm:reset_valid_links_confirm", reset_valid_links_confirm),
    ("asmm:lot_settings", lot_settings),
    ("asmm:show_lots_list", show_lots_list),
    ("asmm:search_lot", search_lot_prompt),
    ("asmm:search_results_back", search_results_back),
    ("asmm:lot_input_back", lot_input_back_callback),
    ("asmm:ui_input_back", ui_input_back_callback),
    ("asmm:ui_input_cancel", ui_input_cancel_callback),
    ("asmm:show_orders", show_orders),
    ("asmm:export_errors", export_errors),
    ("asmm:toggle_auto_refunds", toggle_auto_refunds),
    ("asmm:enable_auto_refunds", enable_auto_refunds),
    ("asmm:toggle_confirm_link", toggle_confirm_link),
    ("asmm:toggle_buyer_cancel_before_panel", toggle_buyer_cancel_before_panel),
    ("asmm:enable_buyer_cancel_before_panel", enable_buyer_cancel_before_panel),
    ("asmm:return_to_settings", return_to_settings),
    ("asmm:api_settings", api_settings_callback),
    ("asmm:refresh_api_balances", refresh_api_balances_callback),
    ("asmm:add_new_lot", add_new_lot),
    ("asmm:edit_messages", edit_messages_menu),
    ("asmm:edit_msg_payment", edit_msg_payment),
    ("asmm:edit_msg_confirmation", edit_msg_confirmation),
    ("asmm:add_service", add_service),
    ("asmm:delete_service", delete_service),
    ("asmm:set_notification_chat_id", set_notification_chat_id),
    ("asmm:files_menu", files_menu_callback),
    ("asmm:inbox_dead_letters", inbox_dead_letters_menu),
    ("asmm:inbox_requeue_all", inbox_requeue_all_callback),
    ("asmm:inbox_clear_dead", inbox_clear_dead_callback),
    ("asmm:misc_settings", misc_settings_callback),
    ("asmm:toggle_fallback", toggle_fallback),
    ("asmm:links_menu", links_menu_callback),
    ("asmm:telemetry_accept", telemetry_accept_callback),
    ("asmm:telemetry_refuse", telemetry_refuse_callback),
    ("asmm:telemetry_guest_7d", telemetry_guest_7d_callback),
    ("asmm:buyer_flow_settings", buyer_flow_settings),
    ("asmm:seller_notifications_settings", seller_notifications_settings),
    ("asmm:use_current_chat_for_notifications", use_current_chat_for_notifications),
    ("asmm:send_test_notification", send_test_notification),
    ("asmm:disable_notifications", disable_notifications),
    ("asmm:full_backup_prompt", full_backup_prompt),
    ("asmm:full_backup_confirm", full_backup_confirm),
    ("asmm:restore_backup_prompt", restore_backup_prompt),
    ("asmm:cleanup_menu", autosmm_cleanup_menu),
    ("asmm:full_delete_prompt", full_autosmm_delete_prompt),
    ("asmm:full_delete_confirm", full_autosmm_delete_confirm),
    ("asmm:edit_msg_link_confirm", edit_msg_link_confirm),
    ("asmm:edit_msg_completion", edit_msg_completion),
    ("asmm:reset_message_texts_prompt", reset_message_texts_prompt),
    ("asmm:reset_message_texts_confirm", reset_message_texts_confirm),
]

_PREFIX_CALLBACK_ROUTES: List[Tuple[str, Callable[[types.CallbackQuery], Any]]] = [
    ("asmm:clear_fallback_", clear_fallback_callback),
    ("asmm:change_fallback_snum_", change_fallback_snum_prompt),
    ("asmm:change_fallback_id_", change_fallback_id_prompt),
    ("asmm:delete_website_", remove_website_prompt),
    ("asmm:confirm_delete_website_", confirm_delete_website_callback),
    ("asmm:sites_page_", allowed_websites_page_callback),
    ("asmm:edit_lot_search_", edit_lot_from_search),
    ("asmm:search_page_", search_page_navigation),
    ("asmm:analytics_period_", analytics_period),
    ("asmm:analytics_more_", analytics_more),
    ("asmm:analytics_less_", analytics_less),
    ("asmm:return_to_lots", return_to_lots),
    ("asmm:change_name_", change_name),
    ("asmm:change_id_", change_id),
    ("asmm:change_quantity_", change_quantity),
    ("asmm:change_snum_", change_snum),
    ("asmm:cycle_link_fmt_", cycle_link_fmt_callback),
    ("asmm:delete_one_lot_", delete_one_lot_callback),
    ("asmm:confirm_delete_one_lot_", confirm_delete_one_lot_callback),
    ("asmm:api_service_", api_service_callback),
    ("asmm:api_page_", api_page_callback),
    ("asmm:confirm_delete_service_", confirm_delete_service_callback),
    ("asmm:edit_apiurl_", edit_apiurl),
    ("asmm:edit_apikey_", edit_apikey),
    ("asmm:edit_apiname_", edit_apiname),
    ("asmm:edit_apinum_", edit_apinum),
    ("asmm:check_balance_", check_balance),
    ("asmm:template_view_", template_view_callback),
    ("asmm:template_edit_", template_edit_callback),
    ("asmm:template_reset_prompt_", template_reset_prompt_callback),
    ("asmm:template_reset_confirm_", template_reset_confirm_callback),
]

_TELEMETRY_ALLOWED_CALLBACKS = {
    "asmm:telemetry_accept",
    "asmm:telemetry_refuse",
    "asmm:telemetry_guest_7d",
}


def _make_exact_cb_filter(target: str) -> Callable[[types.CallbackQuery], bool]:
    def _matches(call: types.CallbackQuery) -> bool:
        data = getattr(call, "data", None)
        return isinstance(data, str) and data == target

    return _matches


def _make_prefix_cb_filter(prefix: str) -> Callable[[types.CallbackQuery], bool]:
    def _matches(call: types.CallbackQuery) -> bool:
        data = getattr(call, "data", None)
        return isinstance(data, str) and data.startswith(prefix)

    return _matches


def _make_authorized_msg_handler(fn: Callable[[types.Message], Any]) -> Callable[[types.Message], None]:
    def _guarded_msg(message: types.Message) -> None:
        user_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _is_authorized_tg_user(user_id):
            logger.warning(f"[TG CMD BLOCKED] unauthorized user={user_id} handler={fn.__name__}")
            return
        fn(message)

    return _guarded_msg


def _register_telegram_callbacks(c_: Cardinal) -> None:
    def _add_cb(_fn: Callable[..., Any], *, func: Callable[[types.CallbackQuery], bool], **kwargs: Any) -> None:
        def _guarded_callback(call: types.CallbackQuery) -> Any:
            user = getattr(call, "from_user", None)
            user_id = getattr(user, "id", None)
            username = getattr(user, "username", "") or ""
            data = str(getattr(call, "data", "") or "")
            fn_name = getattr(_fn, "__name__", str(_fn))
            if not _is_authorized_tg_user(user_id):
                logger.warning(f"[TG CALLBACK BLOCKED] unauthorized user={user_id} (@{username}) data='{data}' func={fn_name}")
                try:
                    rt.STATE.bot.answer_callback_query(call.id)
                except Exception as ans_exc:
                    logger.debug(f"answer_callback_query failed: {ans_exc}")
                return None
            logger.debug(f"[TG CALLBACK] user={user_id} (@{username}) data='{data}' func={fn_name}")
            msg_obj = getattr(call, "message", None)
            msg_chat_id = getattr(getattr(msg_obj, "chat", None), "id", None)
            msg_id = getattr(msg_obj, "message_id", None)
            rt.bump_screen_revision(msg_chat_id, msg_id)
            if data not in _TELEMETRY_ALLOWED_CALLBACKS and not _telemetry_gate_allows_menu():
                try:
                    rt.STATE.bot.answer_callback_query(call.id)
                except Exception as ans_exc:
                    logger.debug(f"answer_callback_query failed: {ans_exc}")
                if msg_chat_id is not None and msg_id is not None:
                    _show_telemetry_gate(msg_chat_id, message_id=msg_id)
                return None
            return _fn(call)

        c_.telegram.cbq_handler(_guarded_callback, func=func, **kwargs)

    def autosmm_debug_handler(message: types.Message) -> None:
        user = getattr(message, "from_user", None)
        user_id = getattr(user, "id", None)
        username = getattr(user, "username", "") or ""
        if not _is_authorized_tg_user(user_id):
            logger.warning(f"[TG CMD BLOCKED] unauthorized user={user_id} (@{username}) cmd=/autosmm_debug")
            return
        logger.debug(f"[TG CMD] /autosmm_debug from user={user_id} (@{username})")
        _send_log_file_async(
            message.chat.id,
            f"📄 <b>AutoSMM Debug Log</b>\n📦 Версия: {VERSION}",
            on_empty_text="⚠️ Файл логов AutoSMM пуст или ещё не создан.",
        )

    c_.telegram.file_handler(STATE_RESTORE_BACKUP, handle_backup_restore_upload)

    for route_name, handler in _EXACT_CALLBACK_ROUTES:
        _add_cb(handler, func=_make_exact_cb_filter(route_name))

    for prefix, handler in _PREFIX_CALLBACK_ROUTES:
        _add_cb(handler, func=_make_prefix_cb_filter(prefix))

    def _is_edit_lot_cb(call: types.CallbackQuery) -> bool:
        data = call.data
        return (
            isinstance(data, str)
            and data.startswith("asmm:edit_lot_")
            and not data.startswith("asmm:edit_lot_search_")
        )

    def _is_page_nav_cb(call: types.CallbackQuery) -> bool:
        data = call.data
        return isinstance(data, str) and (
            data.startswith("asmm:prev_page_") or data.startswith("asmm:next_page_")
        )

    _add_cb(edit_lot_callback, func=_is_edit_lot_cb)
    _add_cb(page_navigation, func=_is_page_nav_cb)

    c_.telegram.msg_handler(_make_authorized_msg_handler(auto_smm_settings), commands=["autosmm"])
    c_.telegram.msg_handler(_make_authorized_msg_handler(send_chat_id), commands=["chatid"])
    c_.telegram.msg_handler(autosmm_debug_handler, commands=["autosmm_debug"])


def init_commands(c_: Cardinal) -> None:
    """Initialize AutoSMM storage, configuration, Telegram commands, and handlers during PRE_INIT."""
    _bootstrap_runtime()
    sync_status_seq_floor(force=True)
    logger.debug("AutoSMM init_commands() started")
    rt.STATE.cardinal_instance = c_
    tg = getattr(c_, "telegram", None)
    bot = getattr(tg, "bot", None)
    if c_ is None or tg is None or bot is None:
        logger.warning("Skipping AutoSMM Telegram registration: Telegram bot is disabled or unavailable")
        return
    rt.STATE.bot = bot

    with CONFIG_LOCK:
        load_config(state=rt.STATE)
    rt.STATE.stop_event.clear()
    rt.STATE.running = True
    c_.add_telegram_commands(
        UUID,
        [
            ("autosmm", "Открыть AutoSMM", True),
            ("chatid", "Показать chat_id", True),
            ("autosmm_debug", "Лог работы AutoSMM", True),
        ],
    )
    _register_telegram_callbacks(c_)


def start_runtime(c_: Cardinal) -> None:
    """Recover buyer-flow runtime state and start background workers once Cardinal account init completes."""
    logger.debug("AutoSMM start_runtime() started")
    sync_status_seq_floor(force=True)
    rt.STATE.cardinal_instance = c_
    tg = getattr(c_, "telegram", None)
    bot = getattr(tg, "bot", None)
    if c_ is None or tg is None or bot is None:
        logger.warning("Skipping AutoSMM start_runtime: Telegram bot is disabled or unavailable")
        return
    rt.STATE.bot = bot
    rt.STATE.stop_event.clear()
    rt.STATE.running = True
    _recover_buyer_flow_runtime(c_)
    _start_background_threads(c_)


def stop_runtime(*_args: Any, **_kwargs: Any) -> None:
    """Signal AutoSMM background workers to stop, join active threads, and close file log handlers."""
    rt.STATE.running = False
    rt.STATE.stop_event.set()
    logger.debug("AutoSMM stop_runtime() signaled background workers to stop")
    try:
        stop_event_workers(timeout=5.0)
    except Exception as exc:
        logger.warning(f"Error stopping AutoSMM event workers: {exc}")
    order_thread = rt.STATE.order_check_thread
    is_alive_fn = getattr(order_thread, "is_alive", None)
    join_fn = getattr(order_thread, "join", None)
    if (
        order_thread is not None
        and order_thread is not threading.current_thread()
        and (not callable(is_alive_fn) or is_alive_fn())
        and callable(join_fn)
    ):
        join_fn(timeout=5.0)
    rt.STATE.order_check_thread = None
    rt.join_background_threads(timeout=5.0)
    target_log = os.path.abspath(rt.PATHS.log_path) if getattr(rt.PATHS, "log_path", None) else ""
    for handler in list(rt.logger.handlers):
        if isinstance(handler, logging.FileHandler):
            if not target_log or os.path.abspath(getattr(handler, "baseFilename", "")) == target_log:
                try:
                    handler.flush()
                    handler.close()
                except (OSError, ValueError):
                    pass
                try:
                    rt.logger.removeHandler(handler)
                except ValueError:
                    pass


BIND_TO_PRE_INIT = [init_commands]
BIND_TO_POST_INIT = [start_runtime]
BIND_TO_NEW_MESSAGE = [auto_smm_handler]
BIND_TO_NEW_ORDER = [auto_smm_handler]
BIND_TO_ORDER_STATUS_CHANGED = [auto_smm_handler]
BIND_TO_DELETE = stop_runtime
