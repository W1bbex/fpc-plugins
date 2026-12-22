"""Telegram UI screens and callbacks for main AutoSMM settings and allowed domains."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..core import panel_balances as core_panel_balances
from ..services import analytics
from ..services import telemetry as telemetry_service
from ..services.telemetry import (
    format_telemetry_guest_remaining,
    get_telemetry_guest_remaining_seconds,
    maybe_send_telemetry_ping,
    remember_telemetry_chat_id,
    telemetry_consent_accepted,
    telemetry_gate_allows_menu,
)
from ..storage.storage import (
    CONFIG_LOCK,
    load_config,
    save_config,
)
from .common import (
    build_ui_input_keyboard,
    clean_tg_text,
    clear_navigation_states,
    clear_screen_state,
    clear_step_handler,
    clear_tg_state,
    clear_ui_input_state,
    edit_html_screen,
    edit_screen_if_revision_matches,
    extract_call_ids,
    get_ui_input_state,
    h,
    inline_kb,
    register_guarded_step_handler,
    register_navigation_target,
    repeat_ui_input_flow,
    safe_answer_callback,
    safe_edit_message_text,
    send_or_edit_text,
    start_ui_input_flow,
)
from .telemetry import show_telemetry_gate
from .websites import (
    add_website as add_website,
)
from .websites import (
    add_website_prompt as add_website_prompt,
)
from .websites import (
    allowed_websites_page_callback as allowed_websites_page_callback,
)
from .websites import (
    confirm_delete_website_callback as confirm_delete_website_callback,
)
from .websites import (
    manage_websites as manage_websites,
)
from .websites import (
    process_add_website as process_add_website,
)
from .websites import (
    remove_website_prompt as remove_website_prompt,
)
from .websites import (
    reset_valid_links_confirm as reset_valid_links_confirm,
)
from .websites import (
    reset_valid_links_prompt as reset_valid_links_prompt,
)
from .websites import (
    show_allowed_websites_list as show_allowed_websites_list,
)

# =========================================================
# SETTINGS UI
# =========================================================


def _open_main_settings_menu(chat_id: int, message_id: int | None = None) -> None:
    if telemetry_service.TELEMETRY_ENABLED and not telemetry_consent_accepted():
        remember_telemetry_chat_id(chat_id)
    cfg = load_config()
    txt_, kb = build_main_menu_text_and_kb(cfg)
    target_msg_id = send_or_edit_text(chat_id, txt_, kb, message_id=message_id)
    if target_msg_id is None or not (cfg.get("services") or {}):
        return
    expected_rev = (
        rt.bump_screen_revision(chat_id, target_msg_id)
        if message_id is None
        else rt.get_screen_revision(chat_id, target_msg_id)
    )
    core_panel_balances.schedule_panel_balances_refresh(
        cfg,
        force=False,
        max_age_seconds=core_panel_balances.PANEL_BALANCE_CACHE_TTL_SECONDS,
        on_complete=lambda updated, _txt: (
            edit_screen_if_revision_matches(
                chat_id,
                target_msg_id,
                expected_rev,
                lambda: build_main_menu_text_and_kb(load_config()),
                parse_mode="HTML",
            )
            if updated
            else None
        ),
    )


def build_main_menu_text_and_kb(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Build the AutoSMM main menu text and inline keyboard."""
    lmap = cfg.get("lot_mapping", {}) or {}
    auto_refunds_icon = "✅" if cfg.get("auto_refunds", False) else "❌"
    confirm_link_icon = "✅" if cfg.get("confirm_link", True) else "❌"
    fallback_icon = "✅" if cfg.get("fallback_enabled", False) else "❌"

    stats = analytics.get_statistics()
    day_profit = stats.get("day_chistota", 0) if stats else 0
    try:
        day_profit_fmt = f"{float(day_profit):.2f}"
    except Exception:
        day_profit_fmt = str(day_profit)

    total_balance_text = core_panel_balances.get_cached_total_balance_text(cfg)

    lines = [
        f"🚀 <b>AutoSMM v{h(rt.VERSION)}</b>",
        "",
        "━━━━━━━━━━━━━━━━━━━━━",
        "",
        f"📦 <b>Лоты:</b> <code>{h(len(lmap))}</code>",
        "",
        f"<b>Автовозвраты:</b> {auto_refunds_icon}",
        f"<b>Подтверждение ссылки:</b> {confirm_link_icon}",
        f"<b>Резервная панель:</b> {fallback_icon}",
        "",
        f"💰 <b>Профит за 24ч:</b> <code>{h(day_profit_fmt)} ₽</code>",
        f"💳 <b>Баланс панелей:</b> <code>{h(total_balance_text)}</code>",
    ]
    if telemetry_service.TELEMETRY_ENABLED and not telemetry_consent_accepted():
        remaining_secs = get_telemetry_guest_remaining_seconds()
        if remaining_secs is not None and remaining_secs > 0:
            lines.append(
                f"🧪 <b>Гостевой режим:</b> <code>осталось {h(format_telemetry_guest_remaining(remaining_secs))}</code>"
            )
    lines.extend(["", "━━━━━━━━━━━━━━━━━━━━━"])
    txt_ = clean_tg_text("\n".join(lines))

    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(
        InlineKeyboardButton("🛍️ Каталог лотов", callback_data="asmm:lot_settings"),
        InlineKeyboardButton("➕ Создать новый лот", callback_data="asmm:add_new_lot"),
    )
    kb.add(InlineKeyboardButton("🔌 Интеграция API", callback_data="asmm:api_settings"))
    kb.add(InlineKeyboardButton("📊 Аналитика", callback_data="asmm:show_orders"))
    kb.row(
        InlineKeyboardButton("📁 Бэкап / файлы", callback_data="asmm:files_menu"),
        InlineKeyboardButton("⚙️ Настройки", callback_data="asmm:misc_settings"),
    )
    kb.add(InlineKeyboardButton("📚 Полезные ресурсы", callback_data="asmm:links_menu"))
    return txt_, kb


def auto_smm_settings(message: types.Message) -> None:
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    if chat_id is not None:
        clear_step_handler(chat_id)
        clear_navigation_states(chat_id)
        clear_tg_state(chat_id, user_id)
    if not telemetry_gate_allows_menu():
        if chat_id is not None:
            show_telemetry_gate(chat_id)
        return
    if chat_id is not None:
        _open_main_settings_menu(chat_id)
    maybe_send_telemetry_ping(rt.STATE.cardinal_instance, force=False)


def misc_settings(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    clear_screen_state(call)

    cfg = load_config()
    fallback_enabled = bool(cfg.get("fallback_enabled", False))
    txt_ = "⚙️ <b>Настройки AutoSMM</b>\n\nВыберите раздел настроек:"
    kb_ = inline_kb(
        ("👤 Покупательский сценарий", "asmm:buyer_flow_settings"),
        ("💬 Тексты сообщений", "asmm:edit_messages"),
        ("🔔 Уведомления продавцу", "asmm:seller_notifications_settings"),
        ("🌐 Разрешённые сайты", "asmm:manage_websites"),
        (f"🔁 Резервная панель: {'✅' if fallback_enabled else '❌'}", "asmm:toggle_fallback"),
        ("◀️ Назад", "asmm:return_to_settings"),
    )
    edit_html_screen(call, txt_, kb_)


def buyer_flow_settings(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    clear_screen_state(call)
    cfg = load_config()
    confirm_link = bool(cfg.get("confirm_link", True))
    auto_refunds = bool(cfg.get("auto_refunds", False))
    allow_cancel = bool(cfg.get("allow_buyer_cancel_before_panel_order", False))
    txt_ = f"""👤 <b>Покупательский сценарий</b>

Подтверждение ссылки: {'✅' if confirm_link else '❌'}
Автовозвраты: {'✅' if auto_refunds else '❌'}
Отмена до запуска: {'✅' if allow_cancel else '❌'}

Здесь настраивается поведение покупателя после оплаты."""
    kb_ = inline_kb(
        (f"🔗 Подтверждение ссылки: {'✅' if confirm_link else '❌'}", "asmm:toggle_confirm_link"),
        (f"↩️ Автовозвраты: {'✅' if auto_refunds else '❌'}", "asmm:toggle_auto_refunds"),
        (f"⚠️ Отмена до запуска: {'✅' if allow_cancel else '❌'}", "asmm:toggle_buyer_cancel_before_panel"),
        ("◀️ Назад", "asmm:misc_settings"),
    )
    edit_html_screen(call, txt_, kb_)


def seller_notifications_settings(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    clear_screen_state(call)
    cfg = load_config()
    notif_chat_id = cfg.get("notification_chat_id")
    txt_ = f"""<b>🔔 Уведомления продавцу</b>

Чат уведомлений: {'задан' if notif_chat_id else 'не задан'}

AutoSMM может отправлять продавцу уведомления о новых заказах, ошибках панели и ручной проверке."""
    kb_ = inline_kb(
        ("📌 Использовать этот чат", "asmm:use_current_chat_for_notifications"),
        ("📩 Указать другой чат", "asmm:set_notification_chat_id"),
        ("🧪 Отправить тестовое уведомление", "asmm:send_test_notification"),
        ("🔕 Отключить уведомления", "asmm:disable_notifications"),
        ("◀️ Назад", "asmm:misc_settings"),
    )
    edit_html_screen(call, txt_, kb_)


def _update_config_value(key: str, value: Any) -> dict[str, Any]:
    with CONFIG_LOCK:
        cfg = load_config()
        cfg[key] = value
        save_config(cfg, state=rt.STATE)
        return cfg


def use_current_chat_for_notifications(call: types.CallbackQuery) -> None:
    chat_id, _, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    _update_config_value("notification_chat_id", chat_id)
    safe_answer_callback(call, "Чат уведомлений установлен")
    seller_notifications_settings(call)


def send_test_notification(call: types.CallbackQuery) -> None:
    cfg = load_config()
    notification_chat_id = cfg.get("notification_chat_id")
    if not notification_chat_id:
        safe_answer_callback(call, "Чат уведомлений не задан")
        seller_notifications_settings(call)
        return
    try:
        rt.STATE.bot.send_message(notification_chat_id, "🧪 Тестовое уведомление AutoSMM")
        safe_answer_callback(call, "Отправлено")
    except Exception as ex:
        safe_answer_callback(call, "Не удалось отправить")
        rt.logger.warning(f"Failed to send test AutoSMM notification: {ex}")
    seller_notifications_settings(call)


def disable_notifications(call: types.CallbackQuery) -> None:
    _update_config_value("notification_chat_id", None)
    safe_answer_callback(call, "Отключено")
    seller_notifications_settings(call)


def _toggle_bool_setting(
    call: types.CallbackQuery,
    key: str,
    default: bool,
    refresh_screen: Callable[[types.CallbackQuery], Any],
) -> None:
    with CONFIG_LOCK:
        cfg = load_config()
        new_value = not bool(cfg.get(key, default))
        cfg[key] = new_value
        save_config(cfg, state=rt.STATE)
    safe_answer_callback(call)
    refresh_screen(call)


def toggle_fallback(call: types.CallbackQuery) -> None:
    _toggle_bool_setting(call, "fallback_enabled", False, misc_settings)


def _toggle_danger_setting(
    call: types.CallbackQuery,
    key: str,
    disable_answer: str,
    confirm_label: str,
    confirm_cb: str,
    prompt_text: str,
) -> None:
    cfg = load_config()
    if bool(cfg.get(key, False)):
        _update_config_value(key, False)
        safe_answer_callback(call, disable_answer)
        buyer_flow_settings(call)
        return
    safe_answer_callback(call)
    edit_html_screen(call, prompt_text, inline_kb((confirm_label, confirm_cb), ("◀️ Назад", "asmm:buyer_flow_settings")))


def toggle_buyer_cancel_before_panel(call: types.CallbackQuery) -> None:
    _toggle_danger_setting(
        call,
        "allow_buyer_cancel_before_panel_order",
        "Отключено",
        "✅ Включить",
        "asmm:enable_buyer_cancel_before_panel",
        """⚠️ <b>Опасная настройка</b>

Если включить эту опцию, покупатель сможет отменить заказ командой !отмена, пока выполнение ещё не запущено.

После запуска выполнения автоматическая отмена будет недоступна.

Включайте только если готовы к автоматическим отменам.""",
    )


def enable_buyer_cancel_before_panel(call: types.CallbackQuery) -> None:
    _update_config_value("allow_buyer_cancel_before_panel_order", True)
    safe_answer_callback(call, "Включено")
    buyer_flow_settings(call)


def toggle_auto_refunds(call: types.CallbackQuery) -> None:
    _toggle_danger_setting(
        call,
        "auto_refunds",
        "Автовозвраты выключены",
        "✅ Включить автовозвраты",
        "asmm:enable_auto_refunds",
        """⚠️ <b>Автовозвраты</b>

Если включить эту настройку, AutoSMM сможет автоматически вернуть деньги покупателю, если заказ не удалось безопасно запустить.

Не включайте автовозвраты, пока не проверили свои панели и лоты.""",
    )


def enable_auto_refunds(call: types.CallbackQuery) -> None:
    _update_config_value("auto_refunds", True)
    safe_answer_callback(call, "Автовозвраты включены")
    buyer_flow_settings(call)


def toggle_confirm_link(call: types.CallbackQuery) -> None:
    _toggle_bool_setting(call, "confirm_link", True, buyer_flow_settings)


def links_menu(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)

    txt_ = "📚 <b>Полезные ресурсы</b>\n\nПолезные ссылки по AutoSMM и SMM-панелям."
    kb_ = InlineKeyboardMarkup(row_width=2)
    kb_.row(
        InlineKeyboardButton("🛠 Поддержка", url="https://t.me/w1bbex"),
        InlineKeyboardButton("📢 Канал плагинов", url="https://t.me/w1bbexplugins"),
    )
    kb_.row(
        InlineKeyboardButton("🌐 SmmWay", url="https://smmway.ru/ref3967025"),
        InlineKeyboardButton("🌐 KuzyaBoost", url="https://kuzya-boost.ru/ref4251277"),
    )
    kb_.row(
        InlineKeyboardButton("💻 GitHub", url="https://github.com/W1bbex"),
        InlineKeyboardButton("❓ FAQ", url="https://teletype.in/@w1bbex/FAQ-AutoSMM"),
    )
    kb_.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:return_to_settings"))
    if message_id is not None:
        safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


# =========================================================
# NOTIFICATIONS INPUT FLOWS & NAVIGATION
# =========================================================


def return_to_settings(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    with rt.UI.context_lock:
        rt.UI.search_result_context.pop(int(chat_id), None)
    clear_screen_state(call)
    _open_main_settings_menu(chat_id, message_id=message_id)


def set_notification_chat_id(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    start_ui_input_flow(
        call,
        "Отправьте ID Telegram-чата для уведомлений.\n\nМожно нажать «Использовать этот чат» в предыдущем меню.",
        process_notification_chat_id,
        back_target="asmm:seller_notifications_settings",
    )


def process_notification_chat_id(message: types.Message) -> None:
    raw_text = str(getattr(message, "text", None) or "").strip()
    cmd_token = raw_text.split(None, 1)[0].split("@", 1)[0].lower() if raw_text else ""
    if cmd_token == "/chatid":
        rt.STATE.bot.send_message(
            message.chat.id,
            f"ID этого чата: {message.chat.id}\n\nОтправьте ID чата числом или нажмите «Использовать этот чат» в меню уведомлений.",
            reply_markup=build_ui_input_keyboard(message.chat.id),
        )
        state = get_ui_input_state(message.chat.id)
        if state:
            try:
                register_guarded_step_handler(
                    message,
                    state["next_handler"],
                    *state.get("handler_args", ()),
                    expected_user_id=state.get("initiator_user_id"),
                )
            except Exception as exc:
                rt.logger.debug(f"Failed to re-register step handler for chat_id={message.chat.id}: {exc}")
        return
    if not re.fullmatch(r"-?[0-9]+", raw_text):
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: отправьте корректный ID чата числом (не 0).")
        return
    new_chat_id = int(raw_text)
    if new_chat_id == 0:
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: отправьте корректный ID чата числом (не 0).")
        return
    _update_config_value("notification_chat_id", new_chat_id)
    clear_ui_input_state(message.chat.id)
    rt.STATE.bot.send_message(
        message.chat.id,
        f"✅ Чат уведомлений установлен: {new_chat_id}",
        reply_markup=inline_kb(("◀️ Назад", "asmm:seller_notifications_settings")),
    )


setattr(process_notification_chat_id, "allowed_step_commands", ("/chatid",))  # noqa: B010


def misc_settings_callback(call: types.CallbackQuery) -> None:
    misc_settings(call)


def links_menu_callback(call: types.CallbackQuery) -> None:
    links_menu(call)


for _nav_key, _nav_handler in (
    ("asmm:return_to_settings", return_to_settings),
    ("asmm:manage_websites", manage_websites),
    ("asmm:show_allowed_websites_list", show_allowed_websites_list),
    ("asmm:misc_settings", misc_settings),
    ("asmm:links_menu", links_menu),
    ("asmm:seller_notifications_settings", seller_notifications_settings),
    ("asmm:buyer_flow_settings", buyer_flow_settings),
):
    register_navigation_target(_nav_key, _nav_handler)
