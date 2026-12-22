"""Telegram UI screens and callbacks for managing buyer allowed-link domains."""

from __future__ import annotations

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..models import is_plausible_allowed_domain, normalize_allowed_domain
from ..storage.storage import (
    CONFIG_LOCK,
    load_valid_links,
    reset_valid_links_to_defaults,
    save_valid_links,
)
from .common import (
    clear_screen_state,
    clear_ui_input_state,
    decode_callback_value,
    edit_html_screen,
    encode_callback_value,
    extract_call_ids,
    h,
    inline_kb,
    is_delete_confirm_grace_active,
    register_navigation_prefix,
    register_navigation_target,
    repeat_ui_input_flow,
    safe_answer_callback,
    safe_edit_message_text,
    set_delete_confirm_grace,
    start_ui_input_flow,
)


def add_website(message: types.Message, new_site: str) -> None:
    """Validate and append a new allowed domain to valid_link.json."""
    normalized_site = normalize_allowed_domain(new_site)
    if not normalized_site or not is_plausible_allowed_domain(normalized_site):
        rt.STATE.bot.send_message(message.chat.id, "❌ Не удалось определить корректный домен сайта.")
        return
    added = False
    saved = False
    with CONFIG_LOCK:
        valid_links = load_valid_links()
        if normalized_site not in valid_links:
            valid_links.append(normalized_site)
            saved = save_valid_links(valid_links)
            added = True
    if not added:
        rt.STATE.bot.send_message(message.chat.id, f"❌ Сайт {normalized_site} уже есть в списке.")
    elif saved:
        rt.STATE.bot.send_message(message.chat.id, f"✅ Сайт {normalized_site} успешно добавлен в список.")
    else:
        rt.STATE.bot.send_message(message.chat.id, "❌ Ошибка сохранения списка разрешённых сайтов на диск.")


def manage_websites(call: types.CallbackQuery) -> None:
    """Show the allowed-domains management menu."""
    safe_answer_callback(call)
    clear_screen_state(call)
    txt_ = (
        "🌐 <b>Разрешённые сайты</b>\n\n"
        "Здесь настраиваются сайты, ссылки с которых покупатели могут отправлять после оплаты."
    )
    kb_ = inline_kb(
        ("📋 Список и удаление", "asmm:show_allowed_websites_list"),
        ("➕ Добавить сайт", "asmm:add_website"),
        ("🔄 Сбросить список", "asmm:reset_valid_links_prompt"),
        ("◀️ Назад", "asmm:misc_settings"),
    )
    edit_html_screen(call, txt_, kb_)


def reset_valid_links_prompt(call: types.CallbackQuery) -> None:
    """Ask confirmation before resetting allowed domains to built-in defaults."""
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None or message_id is None:
        return
    kb_ = inline_kb(("✅ Сбросить", "asmm:reset_valid_links_confirm"), ("◀️ Назад", "asmm:manage_websites"))
    txt_ = (
        "Список разрешённых сайтов будет заменён на стандартный набор AutoSMM.\n"
        "Ваши добавленные вручную домены будут удалены.\n\n"
        "Продолжить?"
    )
    safe_edit_message_text(txt_, chat_id, message_id, reply_markup=kb_)


def reset_valid_links_confirm(call: types.CallbackQuery) -> None:
    """Reset allowed domains to built-in defaults and refresh the menu."""
    res = reset_valid_links_to_defaults()
    if res:
        safe_answer_callback(call, "Список сброшен")
    else:
        safe_answer_callback(call, "Ошибка сохранения списка по умолчанию", show_alert=True)
    manage_websites(call)


def show_allowed_websites_list(
    call: types.CallbackQuery,
    page: int | None = None,
    *,
    preserve_page: bool = False,
) -> None:
    """Render paginated allowed-domain buttons with one-click delete prompts."""
    safe_answer_callback(call)
    raw_chat_id, _, _ = extract_call_ids(call)
    if raw_chat_id is None:
        return
    clear_screen_state(call)

    valid_links = load_valid_links()
    per_page = 8
    total_pages = max(1, ((len(valid_links) - 1) // per_page) + 1) if valid_links else 1
    chat_id = int(raw_chat_id)
    with rt.UI.context_lock:
        if page is None:
            raw_page = int(rt.UI.website_page_context.get(chat_id, 0) or 0) if preserve_page else 0
        else:
            raw_page = int(page or 0)
        current_page = max(0, min(raw_page, total_pages - 1))
        rt.UI.website_page_context[chat_id] = current_page

    start = current_page * per_page
    end = start + per_page
    chunk = valid_links[start:end]

    kb_ = InlineKeyboardMarkup(row_width=2)
    if chunk:
        buttons = [
            InlineKeyboardButton(f"🗑 {site}", callback_data=encode_callback_value("asmm:delete_website_", site))
            for site in chunk
        ]
        for idx in range(0, len(buttons), 2):
            kb_.row(*buttons[idx : idx + 2])
        if total_pages > 1:
            kb_.row(
                InlineKeyboardButton("⬅️" if current_page > 0 else "·", callback_data=f"asmm:sites_page_{current_page - 1}" if current_page > 0 else "asmm:sites_page_curr"),
                InlineKeyboardButton(f"{current_page + 1}/{total_pages}", callback_data="asmm:sites_page_curr"),
                InlineKeyboardButton("➡️" if end < len(valid_links) else "·", callback_data=f"asmm:sites_page_{current_page + 1}" if end < len(valid_links) else "asmm:sites_page_curr"),
            )
        page_suffix = f" (стр. {current_page + 1}/{total_pages})" if total_pages > 1 else ""
        text_ = f"🌐 <b>Разрешённые сайты</b>{page_suffix}\n\nНажмите на сайт, чтобы удалить его из списка."
    else:
        text_ = "🌐 <b>Разрешённые сайты</b>\n\nСписок разрешённых сайтов пуст."

    kb_.add(
        InlineKeyboardButton("➕ Добавить сайт", callback_data="asmm:add_website"),
        InlineKeyboardButton("🔄 Сбросить список", callback_data="asmm:reset_valid_links_prompt"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:manage_websites"),
    )
    edit_html_screen(call, text_, kb_)


def allowed_websites_page_callback(call: types.CallbackQuery) -> None:
    """Handle pagination button clicks on the allowed-domains list."""
    if str(call.data or "").endswith("_curr"):
        safe_answer_callback(call)
        return
    try:
        page = int(str(call.data or "").rsplit("_", 1)[-1])
    except ValueError:
        page = 0
    show_allowed_websites_list(call, page=page)


def _nav_sites_page(call: types.CallbackQuery, target: str) -> None:
    if str(target or "").endswith("_curr"):
        safe_answer_callback(call)
        return
    chat_id, _, _ = extract_call_ids(call)
    try:
        page = int(str(target or "").rsplit("_", 1)[-1])
    except ValueError:
        if chat_id is not None:
            with rt.UI.context_lock:
                page = int(rt.UI.website_page_context.get(chat_id, 0) or 0)
        else:
            page = 0
    show_allowed_websites_list(call, page=page)


def add_website_prompt(call: types.CallbackQuery) -> None:
    """Start step-input flow for adding a new allowed domain."""
    safe_answer_callback(call)
    start_ui_input_flow(
        call,
        "Введите ссылку для добавления (например, example.com):",
        process_add_website,
        back_target="asmm:manage_websites",
    )


def process_add_website(message: types.Message) -> None:
    """Validate and save an allowed domain entered by the admin."""
    new_site = str(getattr(message, "text", None) or "").strip()
    if not new_site:
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: ссылка не может быть пустой.")
        return
    normalized_site = normalize_allowed_domain(new_site)
    if not normalized_site or not is_plausible_allowed_domain(normalized_site):
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: не удалось определить корректный домен сайта.")
        return
    add_website(message, new_site)
    clear_ui_input_state(message.chat.id)
    rt.STATE.bot.send_message(message.chat.id, "Возврат к списку сайтов.", reply_markup=inline_kb(("◀️ Назад", "asmm:manage_websites")))


def _delete_allowed_website_and_refresh(call: types.CallbackQuery, domain: str) -> bool:
    domain = normalize_allowed_domain(domain)
    removed = False
    saved = False
    with CONFIG_LOCK:
        valid_links = load_valid_links()
        if domain in valid_links:
            valid_links.remove(domain)
            saved = save_valid_links(valid_links)
            removed = True
    if not removed:
        safe_answer_callback(call, "Сайт уже отсутствует")
    elif saved:
        safe_answer_callback(call, "Удалено")
    else:
        safe_answer_callback(call, "Ошибка сохранения изменений на диск", show_alert=True)
    show_allowed_websites_list(call, preserve_page=True)
    return bool(removed and saved)


def remove_website_prompt(call: types.CallbackQuery) -> None:
    """Show delete confirmation (or delete immediately during 30s grace period)."""
    chat_id, _, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    data = str(getattr(call, "data", "") or "")
    raw_arg = data.split("asmm:delete_website_", 1)[1] if "asmm:delete_website_" in data else ""
    site_to_remove = normalize_allowed_domain(decode_callback_value(raw_arg))
    if not site_to_remove:
        safe_answer_callback(call)
        show_allowed_websites_list(call, preserve_page=True)
        return
    if is_delete_confirm_grace_active(chat_id, scope="website"):
        _delete_allowed_website_and_refresh(call, site_to_remove)
        return
    safe_answer_callback(call)
    with rt.UI.context_lock:
        back_page = max(0, int(rt.UI.website_page_context.get(chat_id, 0) or 0))
    kb_ = inline_kb(
        ("✅ Удалить", encode_callback_value("asmm:confirm_delete_website_", site_to_remove)),
        ("◀️ Назад", f"asmm:sites_page_{back_page}"),
    )
    txt_ = (
        "⚠️ <b>Удалить сайт из разрешённых?</b>\n\n"
        f"Сайт:\n{h(site_to_remove)}\n\n"
        "Покупатели больше не смогут отправлять ссылки с этого домена.\n\n"
        "После подтверждения следующие удаления в течение 30 секунд будут выполняться без повторного подтверждения."
    )
    edit_html_screen(call, txt_, kb_)


def confirm_delete_website_callback(call: types.CallbackQuery) -> None:
    """Delete confirmed allowed domain and arm a 30s rapid-delete grace period."""
    chat_id, _, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    data = str(getattr(call, "data", "") or "")
    raw_arg = data.split("asmm:confirm_delete_website_", 1)[1] if "asmm:confirm_delete_website_" in data else ""
    domain = decode_callback_value(raw_arg)
    if _delete_allowed_website_and_refresh(call, domain):
        set_delete_confirm_grace(chat_id, 30, scope="website")


register_navigation_target("asmm:manage_websites", manage_websites)
register_navigation_target("asmm:show_allowed_websites_list", show_allowed_websites_list)
register_navigation_prefix("asmm:sites_page_", _nav_sites_page)
