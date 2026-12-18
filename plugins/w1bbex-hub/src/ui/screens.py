"""Compact navigation, catalog, plugin cards, and on-demand diagnostics."""

from __future__ import annotations

import html
import os
import re
from typing import Any, Literal, Optional

from telebot.types import InlineKeyboardMarkup

from ..runtime import VERSION
from .formatters import (
    catalog_caption,
    description_preview,
    format_command_lines,
    format_primary_command,
)
from .icons import tg_icon
from .kit import Btn, CardBuilder, KeyboardBuilder, code, esc, sanitize_telegram_html

CATALOG_PAGE_SIZE = 5


def _catalog_notice(card: CardBuilder, status: Optional[dict[str, Any]]) -> None:
    if status and status.get("loading"):
        card.paragraph("<i>Обновляем каталог в фоне</i>")
    if status and not status.get("available", True):
        detail = "Показан сохранённый список" if status.get("stale") else "Установленные плагины доступны в разделе «Мои плагины»"
        card.paragraph(f"{tg_icon('alert')} <b>Нет связи с каталогом</b>\n{detail}")


def render_main_menu(
    plugin_states: list[dict[str, Any]], sys_info: dict[str, str], notify_updates: bool,
    hub_latest_version: str, has_hub_update: bool, hub_pending_version: Optional[str],
    keys_count: int, notice_banner: Optional[str] = None,
    catalog_status: Optional[dict[str, Any]] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Show plugin health, a compact environment summary, and colored controls."""
    mine = [state for state in plugin_states if state["status_code"] != "not_installed"]
    restart = sum(bool(state["needs_restart"]) for state in mine)
    updates = sum(bool(state["has_update"] and not state["needs_restart"]) for state in mine)
    broken = sum(state["status_code"] == "broken_files" for state in mine)
    card = CardBuilder(tg_icon("hub"), "W1bbex Hub", f"v{VERSION}")
    if notice_banner:
        card.paragraph(notice_banner)
    os_name = sys_info.get("os", "неизвестно")
    os_icon = "windows" if "windows" in os_name.lower() else "linux" if "linux" in os_name.lower() else None
    card.quote(f"ОС: {esc(os_name)}{' ' + tg_icon(os_icon) if os_icon else ''}\nPython: {esc(sys_info.get('python_version', 'неизвестно'))} {tg_icon('python')}")
    if mine:
        card.paragraph(f"Установлено плагинов: <b>{len(mine)}</b>")
    else:
        card.paragraph("Установите первый плагин из каталога")
    attention = []
    if restart:
        attention.append(f"Ожидают перезапуск: <b>{restart}</b>")
    if updates:
        attention.append(f"Доступны обновления: <b>{updates}</b>")
    if broken:
        attention.append(f"Нужна проверка файлов: <b>{broken}</b>")
    if attention:
        card.paragraph("\n".join(attention))
    _catalog_notice(card, catalog_status)

    kb = KeyboardBuilder()
    needs_attention = bool(restart or updates or broken)
    my_plugins_btn = Btn(f"Мои плагины · {len(mine)}", "hub:catalog:mine:0", style="primary", icon="plugin")
    catalog_btn = Btn("Каталог", "hub:plugins_menu", style="primary", icon="apps")
    full_catalog_btn = Btn("Каталог плагинов", "hub:plugins_menu", style="primary", icon="apps")

    if hub_pending_version:
        card.paragraph(f"Hub {code(hub_pending_version)} загружен · нужен перезапуск")
        kb.row(Btn("Перезапустить Cardinal", "hub:restart:hub", style="success", icon="refresh"))
        if mine:
            kb.row(my_plugins_btn, catalog_btn)
        else:
            kb.row(full_catalog_btn)
    elif needs_attention:
        if has_hub_update:
            card.paragraph(f"Доступен Hub {code(hub_latest_version)}")
        kb.row(Btn("Требуют внимания", "hub:catalog:attention:0", style="primary", icon="alert"))
        if mine:
            kb.row(my_plugins_btn, catalog_btn)
        else:
            kb.row(full_catalog_btn)
    else:
        if has_hub_update:
            card.paragraph(f"Доступен Hub {code(hub_latest_version)}")
        if mine:
            kb.row(Btn("Мои плагины", "hub:catalog:mine:0", style="success", icon="apps"))
            kb.row(full_catalog_btn)
        else:
            kb.row(Btn("Каталог плагинов", "hub:plugins_menu", style="success", icon="apps"))

    kb.row(Btn(f"Ключи · {keys_count}", "hub:licenses", style="primary", icon="key"),
           Btn("Настройки", "hub:settings", style="primary", icon="settings"))
    kb.row(Btn(
        "Уведомления включены" if notify_updates else "Уведомления выключены",
        "hub:toggle_notify_main",
        style="success" if notify_updates else "danger",
        icon="bell" if notify_updates else "bell_off",
    ))
    if has_hub_update and not hub_pending_version:
        kb.row(Btn(f"Обновить W1bbex Hub до {hub_latest_version}", "hub:update_hub", style="danger", icon="download"))
    return card.build(), kb.build()


def render_plugins_menu(
    plugin_states: list[dict[str, Any]], page: int = 0, view: str = "all",
    catalog_status: Optional[dict[str, Any]] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Show bounded catalog pages with descriptions and numbered selection controls."""
    if view not in {"all", "mine", "attention"}:
        view = "all"
    states = list(plugin_states)
    if view == "mine":
        states = [s for s in states if s["status_code"] != "not_installed"]
    elif view == "all":
        states = [s for s in states if s["status_code"] == "not_installed"]
    elif view == "attention":
        states = [s for s in states if s["needs_restart"] or s["has_update"] or s["status_code"] == "broken_files"]
    states.sort(key=lambda s: (s["status_code"] == "not_installed", str(s["name"]).casefold()))
    pages = max(1, (len(states) + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    visible = states[page * CATALOG_PAGE_SIZE:(page + 1) * CATALOG_PAGE_SIZE]
    title = {"all": "Каталог плагинов", "mine": "Мои плагины", "attention": "Требуют внимания"}[view]
    card = CardBuilder(tg_icon("apps"), title)
    _catalog_notice(card, catalog_status)
    kb = KeyboardBuilder()
    if not visible:
        message = {"mine": "У вас пока нет установленных плагинов", "attention": "Нет плагинов, требующих внимания"}.get(view, "Нет новых плагинов для установки")
        if view == "all" and catalog_status and catalog_status.get("loading"):
            message = "Загружаем список плагинов"
        if view == "all" and catalog_status and not catalog_status.get("available", True):
            message = "Список не загружен · повторите попытку позже"
        card.paragraph(message)
    else:
        card.paragraph(f"Плагинов: <b>{len(states)}</b> · выберите плагин")
        for state in visible:
            icon = "rocket" if str(state["id"]).lower() == "autosmm" else "plugin"
            style: Optional[Literal["primary", "success", "danger"]]
            if view == "mine":
                style = ("success" if state.get("loaded_enabled") else "danger") if state.get("loaded_uuid") else None
                label = str(state["name"])
            else:
                style = "primary"
                label = f"{state['name']} · {catalog_caption(state)}"
            kb.row(Btn(label, f"hub:info:{state['id']}", style=style, icon=icon))
    if pages > 1:
        card.paragraph(f"Страница {page + 1} из {pages} · Всего {len(states)}")
        buttons = []
        if page:
            buttons.append(Btn("⬅️ Пред. страница", f"hub:catalog:{view}:{page - 1}", icon="back"))
        if page + 1 < pages:
            buttons.append(Btn("Далее", f"hub:catalog:{view}:{page + 1}"))
        kb.row(*buttons)
    kb.row(Btn("Назад", "hub:main", style="danger", icon="back"))
    return card.build(), kb.build()


def _clean_plugin_description(raw_desc: str, name: str) -> str:
    """Strip redundant header duplicate of plugin name from description."""
    clean = raw_desc.strip()
    if not clean:
        return ""
    first, separator, rest = clean.partition("\n")
    plain = re.sub(r"\W+", "", html.unescape(re.sub(r"<[^>]*>", "", first))).lower()
    normalized_name = re.sub(r"\W+", "", name).lower()
    if separator and re.fullmatch(re.escape(normalized_name) + r"(?:v?\d{1,16})?", plain):
        return rest.lstrip("\n")
    return clean


def _html_to_plain_paragraphs(raw_html: str) -> str:
    """Convert Telegram HTML description into clean multi-line plain text for safe pagination."""
    text = re.sub(r"(?i)<br\s*/?>", "\n", str(raw_html or ""))
    text = re.sub(r"(?i)</(p|div|blockquote|pre|li)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    collapsed: list[str] = []
    for line in lines:
        if line:
            collapsed.append(line)
        elif collapsed and collapsed[-1] != "":
            collapsed.append("")
    return "\n".join(collapsed).strip()


def _paginate_plain_text(plain_text: str, budget: int) -> list[str]:
    """Split plain description into bounded chunks on newline/word boundaries."""
    text = str(plain_text or "").strip()
    if not text:
        return []
    limit = max(200, int(budget))
    pages: list[str] = []
    pos = 0
    total = len(text)
    while pos < total:
        end = min(total, pos + limit)
        if end < total:
            split_nl = text.rfind("\n", pos, end)
            split_sp = text.rfind(" ", pos, end)
            if split_nl > pos + limit // 2:
                end = split_nl
            elif split_sp > pos + limit // 2:
                end = split_sp
        chunk = text[pos:end].strip()
        if chunk:
            pages.append(chunk)
        pos = end
        while pos < total and text[pos] in (" ", "\n"):
            pos += 1
    return pages or [text[:limit]]


def _append_description_body(card: CardBuilder, clean_desc: str, desc_mode: str, preview_limit: int) -> None:
    """Format and append HTML, paginated plain text, or preview description to the card."""
    if not clean_desc:
        return
    if desc_mode == "html":
        safe = sanitize_telegram_html(clean_desc)
        card.paragraph(safe) if safe != esc(clean_desc) else card.quote(safe)
    elif desc_mode == "page":
        card.paragraph(esc(clean_desc))
    elif desc_mode == "preview" and preview_limit > 0:
        card.paragraph(esc(description_preview(clean_desc, preview_limit)))


def _append_plugin_replacement_notice(card: CardBuilder, state: dict[str, Any], status: str) -> None:
    """Append replacement warning if manual copy will be overwritten."""
    if state["needs_restart"] or status != "manual":
        return
    if state["has_update"]:
        card.paragraph("Ручная копия будет заменена установкой через Hub")
    elif not state["installed_entry"] and (state["is_free"] or state["has_key"]):
        card.paragraph("Ручная копия будет заменена установкой через Hub")


def _compose_plugin_info_card(
    state: dict[str, Any],
    name: str,
    icon: str,
    desc_mode: str,
    clean_desc: str,
    preview_limit: int = 250,
) -> str:
    """Render card title, lifecycle banners, description, and replacement notices."""
    card = CardBuilder(tg_icon(icon), name)
    if state.get("loaded_uuid") and not state.get("loaded_enabled"):
        card.paragraph("Отключён в Cardinal")
    if state["needs_restart"]:
        card.paragraph("Перезапустите Cardinal, чтобы применить изменения")
    elif state["status_code"] == "broken_files":
        if state.get("broken_reason") == "missing_build":
            card.paragraph("Сборка плагина не найдена · переустановите плагин")
        else:
            card.paragraph("Файл загрузчика не найден · переустановите плагин")
    elif state["has_update"]:
        card.paragraph(f"Доступно обновление до {code(state['latest_version'])}")
    if not state.get("catalog_known", True):
        card.paragraph("<i>Плагина нет в текущем каталоге · показано локальное состояние</i>")

    _append_description_body(card, clean_desc, desc_mode, preview_limit)
    _append_plugin_replacement_notice(card, state, state["status_code"])
    return card.build()


def _build_bounded_plugin_card_text(
    state: dict[str, Any],
    expanded: bool,
    name: str,
    icon: str,
    desc_page: int = 0,
) -> tuple[str, str, bool, int, int]:
    """Render bounded info card text ensuring Telegram 4096 character limits are respected."""
    raw_desc = str(state.get("description") or "").strip()
    clean_desc = _clean_plugin_description(raw_desc, name)
    if not clean_desc:
        return _compose_plugin_info_card(state, name, icon, "none", "", 0), "", False, 1, 0

    full_html_rendered = _compose_plugin_info_card(state, name, icon, "html", clean_desc, 0)
    needs_truncation = len(clean_desc) > 3500 or len(full_html_rendered) > 4096

    if not expanded:
        if not needs_truncation:
            return full_html_rendered, clean_desc, False, 1, 0
        preview_limit = 250
        rendered = _compose_plugin_info_card(state, name, icon, "preview", clean_desc, preview_limit)
        while len(rendered) > 4096 and preview_limit > 0:
            preview_limit //= 2
            rendered = _compose_plugin_info_card(state, name, icon, "preview", clean_desc, preview_limit)
        if len(rendered) > 4096:
            rendered = _compose_plugin_info_card(state, name, icon, "none", clean_desc, 0)
        return rendered, clean_desc, True, 1, 0

    if not needs_truncation:
        return full_html_rendered, clean_desc, False, 1, 0

    plain_desc = _html_to_plain_paragraphs(clean_desc) or clean_desc
    overhead = len(_compose_plugin_info_card(state, name, icon, "none", "", 0)) + 96
    page_budget = max(400, 3200 - overhead)
    pages = _paginate_plain_text(plain_desc, page_budget)
    total_pages = len(pages)
    current_page = max(0, min(desc_page, total_pages - 1))
    page_body = pages[current_page]
    page_suffix = f"\n\nСтраница {current_page + 1} из {total_pages}" if total_pages > 1 else ""
    rendered = _compose_plugin_info_card(state, name, icon, "page", page_body + page_suffix, 0)
    while len(rendered) > 4096 and page_budget > 200:
        page_budget = max(200, page_budget // 2)
        pages = _paginate_plain_text(plain_desc, page_budget)
        total_pages = len(pages)
        current_page = max(0, min(desc_page, total_pages - 1))
        page_suffix = f"\n\nСтраница {current_page + 1} из {total_pages}" if total_pages > 1 else ""
        rendered = _compose_plugin_info_card(state, name, icon, "page", pages[current_page] + page_suffix, 0)
    return rendered, clean_desc, True, total_pages, current_page


def _append_primary_action_buttons(kb: KeyboardBuilder, state: dict[str, Any], pid: str, latest: str, status: str, commands: list) -> None:
    """Append restart, update, recover, or open buttons."""
    if state["needs_restart"]:
        kb.row(Btn("Перезапустить Cardinal", f"hub:restart:{state['restart_action']}:{pid}", style="success", icon="refresh"))
        return
    if state["has_update"] and (state["installed_entry"] or status == "manual"):
        kb.row(Btn(f"Обновить до {latest}", f"hub:upd:{pid}:{latest}", style="success", icon="download"))
    elif status == "broken_files":
        kb.row(Btn("Восстановить плагин", f"hub:install:{pid}", style="primary", icon="refresh"))
    elif status in {"active", "manual"} and state.get("loaded_enabled") and format_primary_command(commands):
        kb.row(Btn("Открыть плагин", f"hub:open:{pid}", style="success", icon="plugin"))
    if state["has_update"] and status == "active" and format_primary_command(commands):
        kb.row(Btn("Открыть плагин", f"hub:open:{pid}", icon="plugin"))


def _append_installed_entry_buttons(kb: KeyboardBuilder, state: dict[str, Any], pid: str, status: str) -> None:
    """Append reinstall and delete buttons for installed plugins."""
    buttons = []
    if not state["needs_restart"] and status != "broken_files" and not state["has_update"]:
        buttons.append(Btn("Переустановить", f"hub:install:{pid}", icon="refresh"))
    buttons.append(Btn("Удалить", f"hub:delete_confirm:{pid}", style="danger", icon="trash"))
    kb.row(*buttons)


def _append_uninstalled_entry_buttons(kb: KeyboardBuilder, state: dict[str, Any], pid: str, status: str) -> None:
    """Append install, replace manual, or trial buttons for catalog plugins."""
    if status == "restart_delete" or (status == "manual" and state["has_update"]):
        return
    if state["is_free"] or state["has_key"]:
        label = "Заменить ручную установку" if status == "manual" else "Установить плагин"
        kb.row(Btn(label, f"hub:install:{pid}", style="success", icon="download"))
    elif state.get("catalog_known", True):
        kb.row(Btn("Пробный доступ", f"hub:trial:{pid}", icon="clock"),
               Btn("Добавить ключ", "hub:activate_key", icon="key"))


def _append_lifecycle_and_install_buttons(kb: KeyboardBuilder, state: dict[str, Any], pid: str, status: str) -> None:
    """Append enable/disable, reinstall, delete, install, or trial buttons."""
    uid = state.get("loaded_uuid")
    if uid and not state["needs_restart"]:
        enabled = bool(state.get("loaded_enabled"))
        kb.row(Btn("Отключить" if enabled else "Включить", f"hub:plugin_{'disable' if enabled else 'enable'}:{pid}",
                   style="danger" if enabled else "success"))
    if state["installed_entry"]:
        _append_installed_entry_buttons(kb, state, pid, status)
    else:
        _append_uninstalled_entry_buttons(kb, state, pid, status)


def _build_plugin_info_keyboard(
    state: dict[str, Any],
    pid: str,
    latest: str,
    status: str,
    is_truncated: bool,
    expanded: bool,
    catalog_view: str,
    total_desc_pages: int = 1,
    desc_page: int = 0,
) -> InlineKeyboardMarkup:
    """Construct complete interactive keyboard for plugin card."""
    kb = KeyboardBuilder()
    commands = state.get("commands") or []
    _append_primary_action_buttons(kb, state, pid, latest, status, commands)
    _append_lifecycle_and_install_buttons(kb, state, pid, status)
    if expanded:
        if total_desc_pages > 1:
            nav_buttons = []
            if desc_page > 0:
                nav_buttons.append(Btn("⬅️ Пред.", f"hub:description:{pid}:{desc_page - 1}", icon="back"))
            if desc_page + 1 < total_desc_pages:
                nav_buttons.append(Btn("Далее ➡️", f"hub:description:{pid}:{desc_page + 1}"))
            if nav_buttons:
                kb.row(*nav_buttons)
        kb.row(Btn("Свернуть описание", f"hub:info:{pid}"))
    elif is_truncated:
        kb.row(Btn("Полное описание", f"hub:description:{pid}:0"))
    kb.row(Btn("Диагностика", f"hub:diagnostics:{pid}", icon="info"))
    destination = f"hub:catalog:{catalog_view}:0" if catalog_view in {"mine", "attention"} else "hub:plugins_menu"
    kb.row(Btn("Назад", destination, style="danger", icon="back"))
    return kb.build()


def render_plugin_info(
    state: dict[str, Any],
    expanded: bool = False,
    catalog_view: str = "all",
    desc_page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    """Put status and next action above description; keep technical data opt-in."""
    pid, name = str(state["id"]), str(state["name"])
    latest, status = str(state["latest_version"]), str(state["status_code"])
    icon = "rocket" if pid.lower() == "autosmm" else "plugin"

    rendered_text, _desc, is_truncated, total_pages, current_page = _build_bounded_plugin_card_text(
        state,
        expanded,
        name,
        icon,
        desc_page=desc_page,
    )
    markup = _build_plugin_info_keyboard(
        state,
        pid,
        latest,
        status,
        is_truncated,
        expanded,
        catalog_view,
        total_desc_pages=total_pages,
        desc_page=current_page,
    )
    return rendered_text, markup


def render_plugin_diagnostics(state: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Show file, runtime, and command details without crowding the normal card."""
    card = CardBuilder(tg_icon("info"), f"Диагностика · {state['name']}")
    details = [f"Загружена: {code(state.get('loaded_version') or 'нет')}",
               f"На диске: {code(state.get('installed_version') or 'нет')}",
               f"В каталоге: {code(state.get('latest_version') or 'неизвестно')}"]
    files = state.get("manual_files") or []
    if files:
        details.append("Ручные копии: " + ", ".join(code(os.path.basename(str(item.get("path", "")))) for item in files[:3]))
    if state.get("storage_dir_exists"):
        details.append("Настройки и база сохраняются при удалении")
    card.tree("<b>Версии и файлы</b>", details)
    card.tree("<b>Команды</b>", format_command_lines(state.get("commands") or []))
    return card.build(), KeyboardBuilder().row(Btn("К плагину", f"hub:info:{state['id']}", icon="back")).build()


def render_settings(notify_updates: bool, sys_info: dict[str, str], auto_check: bool = True, interval_minutes: int = 30) -> tuple[str, InlineKeyboardMarkup]:
    card = CardBuilder(tg_icon("settings"), "Настройки Hub")
    card.paragraph(f"Автопроверка: каждые {interval_minutes} мин" if auto_check else "Автоматическая проверка отключена · проверяйте обновления вручную")
    label = "Уведомления включены" if notify_updates else "Уведомления выключены"
    kb = KeyboardBuilder().row(Btn(label, "hub:toggle_notify", style="success" if notify_updates else "danger",
                                    icon="bell" if notify_updates else "bell_off"))
    kb.row(Btn(f"Автопроверка · {interval_minutes} мин" if auto_check else "Автопроверка выключена", "hub:check_interval",
               style="primary" if auto_check else "danger", icon="refresh"))
    kb.row(Btn("Проверить обновления", "hub:check_updates", style="primary", icon="refresh"))
    kb.row(Btn("Окружение", "hub:environment", icon="info"), Btn("Ссылки и поддержка", "hub:resources", icon="link"))
    kb.row(Btn("Главная", "hub:main", icon="back"))
    return card.build(), kb.build()


def render_environment(sys_info: dict[str, str]) -> tuple[str, InlineKeyboardMarkup]:
    card = CardBuilder(tg_icon("info"), "Окружение")
    card.tree(None, [f"Hub: {code(VERSION)}", f"ОС: {esc(sys_info.get('os', 'неизвестно'))}",
                     f"Python: {esc(sys_info.get('python_version', 'неизвестно'))}"])
    return card.build(), KeyboardBuilder().row(Btn("Настройки", "hub:settings", icon="back")).build()


def render_check_interval(enabled: bool, interval: int) -> tuple[str, InlineKeyboardMarkup]:
    card = CardBuilder(tg_icon("refresh"), "Частота проверки обновлений")
    card.paragraph(f"Сейчас: каждые {esc(interval)} мин" if enabled else "Сейчас: не проверять автоматически")
    card.paragraph("Выберите интервал или укажите свой: от 5 до 10 080 минут")
    kb = KeyboardBuilder()
    for options in ((30, 60), (360, 1440)):
        labels = {30: "30 минут", 60: "1 час", 360: "6 часов", 1440: "24 часа"}
        kb.row(*(Btn(labels[value], f"hub:set_interval:{value}", style="success" if enabled and interval == value else "primary") for value in options))
    kb.row(Btn("Свой интервал", "hub:custom_interval", icon="settings"))
    kb.row(Btn("Не проверять", "hub:set_interval:0", style="danger"))
    kb.row(Btn("Назад", "hub:settings", icon="back"))
    return card.build(), kb.build()


def render_custom_interval_prompt() -> tuple[str, InlineKeyboardMarkup]:
    text = "Введите интервал проверки в минутах: от <b>5</b> до <b>10 080</b>. Для отмены нажмите кнопку ниже или отправьте «отмена»."
    kb = KeyboardBuilder().row(Btn("Отмена", "hub:check_interval")).build()
    return text, kb


def render_check_updates_in_progress() -> tuple[str, InlineKeyboardMarkup]:
    card = CardBuilder(tg_icon("refresh"), "Проверка обновлений")
    card.paragraph("Проверяем Hub и установленные плагины…")
    kb = KeyboardBuilder().row(Btn("Назад", "hub:settings", icon="back")).build()
    return card.build(), kb


def render_check_updates_result(
    latest: Optional[str],
    newer: bool,
    available: bool,
    updates: list[dict[str, Any]],
) -> tuple[str, InlineKeyboardMarkup]:
    result = CardBuilder(tg_icon("refresh"), "Проверка обновлений")
    result.paragraph("Hub: " + (f"доступна версия <b>{esc(latest)}</b>" if newer else "последняя версия установлена" if latest else "не удалось проверить"))
    if not available:
        result.paragraph("Плагины: не удалось проверить каталог")
    elif updates:
        result.paragraph("Доступны обновления плагинов:\n" + "\n".join(f"• {esc(s['name'])}: {esc(s['latest_version'])}" for s in updates[:20]))
    else:
        result.paragraph("Плагины: обновлений не найдено")
    kb = KeyboardBuilder()
    if newer:
        kb.row(Btn("Что нового в Hub", "hub:update_hub", style="primary", icon="info"))
    if updates:
        kb.row(Btn("Обновления плагинов", "hub:catalog:attention:0", style="primary", icon="apps"))
    kb.row(Btn("Назад", "hub:settings", style="danger", icon="back"))
    return result.build(), kb.build()


def render_check_updates_error() -> tuple[str, InlineKeyboardMarkup]:
    result = CardBuilder(tg_icon("alert"), "Не удалось проверить обновления")
    result.paragraph("Повторите попытку позже")
    kb = KeyboardBuilder().row(Btn("Назад", "hub:settings", icon="back")).build()
    return result.build(), kb
