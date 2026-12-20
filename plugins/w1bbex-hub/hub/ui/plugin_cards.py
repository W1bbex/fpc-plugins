"""Plugin card description formatting, pagination, and interactive keyboard builders."""

from __future__ import annotations

import html
import re
from typing import Any

from telebot.types import InlineKeyboardMarkup

from .formatters import description_preview, format_primary_command
from .icons import tg_icon
from .kit import Btn, CardBuilder, KeyboardBuilder, code, esc, sanitize_telegram_html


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
    if state["has_update"] or (not state["installed_entry"] and (state["is_free"] or state["has_key"])):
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


def _build_preview_card_text(
    state: dict[str, Any],
    name: str,
    icon: str,
    clean_desc: str,
) -> str:
    preview_limit = 250
    rendered = _compose_plugin_info_card(state, name, icon, "preview", clean_desc, preview_limit)
    while len(rendered) > 4096 and preview_limit > 0:
        preview_limit //= 2
        rendered = _compose_plugin_info_card(state, name, icon, "preview", clean_desc, preview_limit)
    if len(rendered) > 4096:
        return _compose_plugin_info_card(state, name, icon, "none", clean_desc, 0)
    return rendered


def _build_bounded_plugin_card_text(
    state: dict[str, Any],
    expanded: bool,
    name: str,
    icon: str,
    desc_page: int = 0,
) -> tuple[str, str, bool, int, int]:
    """Render bounded info card text ensuring Telegram 4096 character limits are respected."""
    clean_desc = _clean_plugin_description(str(state.get("description") or "").strip(), name)
    if not clean_desc:
        return _compose_plugin_info_card(state, name, icon, "none", "", 0), "", False, 1, 0

    full_html_rendered = _compose_plugin_info_card(state, name, icon, "html", clean_desc, 0)
    if len(clean_desc) <= 3500 and len(full_html_rendered) <= 4096:
        return full_html_rendered, clean_desc, False, 1, 0

    if not expanded:
        return _build_preview_card_text(state, name, icon, clean_desc), clean_desc, True, 1, 0

    plain_desc = _html_to_plain_paragraphs(clean_desc) or clean_desc
    overhead = len(_compose_plugin_info_card(state, name, icon, "none", "", 0)) + 96
    page_budget = max(400, 3200 - overhead)
    pages = _paginate_plain_text(plain_desc, page_budget)
    total_pages = len(pages)
    current_page = max(0, min(desc_page, total_pages - 1))
    page_suffix = f"\n\nСтраница {current_page + 1} из {total_pages}" if total_pages > 1 else ""
    rendered = _compose_plugin_info_card(state, name, icon, "page", pages[current_page] + page_suffix, 0)
    while len(rendered) > 4096 and page_budget > 200:
        page_budget = max(200, page_budget // 2)
        pages = _paginate_plain_text(plain_desc, page_budget)
        total_pages = len(pages)
        current_page = max(0, min(desc_page, total_pages - 1))
        page_suffix = f"\n\nСтраница {current_page + 1} из {total_pages}" if total_pages > 1 else ""
        rendered = _compose_plugin_info_card(state, name, icon, "page", pages[current_page] + page_suffix, 0)
    return rendered, clean_desc, True, total_pages, current_page


def _append_primary_action_buttons(
    kb: KeyboardBuilder,
    state: dict[str, Any],
    pid: str,
    latest: str,
    status: str,
    commands: list[Any],
) -> None:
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
    _append_primary_action_buttons(kb, state, pid, latest, status, state.get("commands") or [])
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
