"""Compact navigation, catalog, diagnostics, and settings screens."""

from __future__ import annotations

from typing import Any, Literal

from telebot.types import InlineKeyboardMarkup

from ..runtime import DEFAULT_CHANNEL_URL, GITHUB_URL, SUPPORT_URL, VERSION
from .formatters import basename_label, catalog_caption, format_command_lines
from .icons import tg_icon
from .kit import Btn, CardBuilder, KeyboardBuilder, code, esc

CATALOG_PAGE_SIZE = 5


def _catalog_notice(card: CardBuilder, status: dict[str, Any] | None) -> None:
    if status and status.get("loading"):
        card.paragraph("<i>Обновляем каталог в фоне</i>")
    if status and not status.get("available", True):
        detail = "Показан сохранённый список" if status.get("stale") else "Установленные плагины доступны в разделе «Мои плагины»"
        card.paragraph(f"{tg_icon('alert')} <b>Нет связи с каталогом</b>\n{detail}")


def _append_main_menu_summary(
    card: CardBuilder,
    mine: list[dict[str, Any]],
    sys_info: dict[str, str],
    restart: int,
    updates: int,
    broken: int,
    notice_banner: str | None,
) -> None:
    if notice_banner:
        card.paragraph(notice_banner)
    os_name = sys_info.get("os", "неизвестно")
    os_icon = "windows" if "windows" in os_name.lower() else "linux" if "linux" in os_name.lower() else None
    card.quote(
        f"ОС: {esc(os_name)}{' ' + tg_icon(os_icon) if os_icon else ''}\n"
        f"Python: {esc(sys_info.get('python_version', 'неизвестно'))} {tg_icon('python')}"
    )
    card.paragraph(f"Установлено плагинов: <b>{len(mine)}</b>" if mine else "Установите первый плагин из каталога")
    attention = [
        line
        for flag, line in (
            (restart, f"Ожидают перезапуск: <b>{restart}</b>"),
            (updates, f"Доступны обновления: <b>{updates}</b>"),
            (broken, f"Нужна проверка файлов: <b>{broken}</b>"),
        )
        if flag
    ]
    if attention:
        card.paragraph("\n".join(attention))


def _append_main_menu_primary_rows(
    card: CardBuilder,
    kb: KeyboardBuilder,
    has_mine: bool,
    mine_count: int,
    needs_attention: bool,
    hub_latest_version: str,
    has_hub_update: bool,
    hub_pending_version: str | None,
) -> None:
    my_plugins_btn = Btn(f"Мои плагины · {mine_count}", "hub:catalog:mine:0", style="primary", icon="plugin")
    catalog_btn = Btn("Каталог", "hub:plugins_menu", style="primary", icon="apps")
    full_catalog_btn = Btn("Каталог плагинов", "hub:plugins_menu", style="primary", icon="apps")
    if hub_pending_version:
        card.paragraph(f"Hub {code(hub_pending_version)} загружен · нужен перезапуск")
        kb.row(Btn("Перезапустить Cardinal", "hub:restart:hub", style="success", icon="refresh"))
        kb.row(my_plugins_btn, catalog_btn) if has_mine else kb.row(full_catalog_btn)
        return
    if has_hub_update:
        card.paragraph(f"Доступен Hub {code(hub_latest_version)}")
    if needs_attention:
        kb.row(Btn("Требуют внимания", "hub:catalog:attention:0", style="primary", icon="alert"))
        kb.row(my_plugins_btn, catalog_btn) if has_mine else kb.row(full_catalog_btn)
        return
    if has_mine:
        kb.row(Btn("Мои плагины", "hub:catalog:mine:0", style="success", icon="apps"))
        kb.row(full_catalog_btn)
    else:
        kb.row(Btn("Каталог плагинов", "hub:plugins_menu", style="success", icon="apps"))


def render_main_menu(
    plugin_states: list[dict[str, Any]], sys_info: dict[str, str], notify_updates: bool,
    hub_latest_version: str, has_hub_update: bool, hub_pending_version: str | None,
    keys_count: int, notice_banner: str | None = None,
    catalog_status: dict[str, Any] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Show plugin health, a compact environment summary, and colored controls."""
    mine = [state for state in plugin_states if state["status_code"] != "not_installed"]
    restart = sum(bool(state["needs_restart"]) for state in mine)
    updates = sum(bool(state["has_update"] and not state["needs_restart"]) for state in mine)
    broken = sum(state["status_code"] == "broken_files" for state in mine)
    card = CardBuilder(tg_icon("hub"), "W1bbex Hub", f"v{VERSION}")
    _append_main_menu_summary(card, mine, sys_info, restart, updates, broken, notice_banner)
    _catalog_notice(card, catalog_status)

    kb = KeyboardBuilder()
    _append_main_menu_primary_rows(
        card,
        kb,
        bool(mine),
        len(mine),
        bool(restart or updates or broken),
        hub_latest_version,
        has_hub_update,
        hub_pending_version,
    )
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


def _filter_catalog_states(plugin_states: list[dict[str, Any]], view: str) -> list[dict[str, Any]]:
    predicates = {
        "mine": lambda s: s["status_code"] != "not_installed",
        "all": lambda s: s["status_code"] == "not_installed",
        "attention": lambda s: s["needs_restart"] or s["has_update"] or s["status_code"] == "broken_files",
    }
    filtered = [s for s in plugin_states if predicates[view](s)]
    filtered.sort(key=lambda s: (s["status_code"] == "not_installed", str(s["name"]).casefold()))
    return filtered


def _empty_catalog_message(view: str, catalog_status: dict[str, Any] | None) -> str:
    if view == "all" and catalog_status:
        if catalog_status.get("loading"):
            return "Загружаем список плагинов"
        if not catalog_status.get("available", True):
            return "Список не загружен · повторите попытку позже"
    return {
        "mine": "У вас пока нет установленных плагинов",
        "attention": "Нет плагинов, требующих внимания",
    }.get(view, "Нет новых плагинов для установки")


def _plugin_row_button(state: dict[str, Any], view: str) -> Btn:
    icon = "rocket" if str(state["id"]).lower() == "autosmm" else "plugin"
    style: Literal["primary", "success", "danger"] | None
    if view == "mine":
        style = ("success" if state.get("loaded_enabled") else "danger") if state.get("loaded_uuid") else None
        label = str(state["name"])
    else:
        style = "primary"
        label = f"{state['name']} · {catalog_caption(state)}"
    return Btn(label, f"hub:info:{state['id']}", style=style, icon=icon)


def render_plugins_menu(
    plugin_states: list[dict[str, Any]], page: int = 0, view: str = "all",
    catalog_status: dict[str, Any] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Show bounded catalog pages with descriptions and numbered selection controls."""
    if view not in {"all", "mine", "attention"}:
        view = "all"
    states = _filter_catalog_states(plugin_states, view)
    pages = max(1, (len(states) + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    visible = states[page * CATALOG_PAGE_SIZE:(page + 1) * CATALOG_PAGE_SIZE]
    title = {"all": "Каталог плагинов", "mine": "Мои плагины", "attention": "Требуют внимания"}[view]
    card = CardBuilder(tg_icon("apps"), title)
    _catalog_notice(card, catalog_status)
    kb = KeyboardBuilder()
    if not visible:
        card.paragraph(_empty_catalog_message(view, catalog_status))
    else:
        card.paragraph(f"Плагинов: <b>{len(states)}</b> · выберите плагин")
        for state in visible:
            kb.row(_plugin_row_button(state, view))
    if pages > 1:
        card.paragraph(f"Страница {page + 1} из {pages} · Всего {len(states)}")
        buttons = [
            btn
            for cond, btn in (
                (page > 0, Btn("⬅️ Пред. страница", f"hub:catalog:{view}:{page - 1}", icon="back")),
                (page + 1 < pages, Btn("Далее", f"hub:catalog:{view}:{page + 1}")),
            )
            if cond
        ]
        kb.row(*buttons)
    kb.row(Btn("Назад", "hub:main", style="danger", icon="back"))
    return card.build(), kb.build()


def render_plugin_diagnostics(state: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Show file, runtime, and command details without crowding the normal card."""
    card = CardBuilder(tg_icon("info"), f"Диагностика · {state['name']}")
    details = [f"Загружена: {code(state.get('loaded_version') or 'нет')}",
               f"На диске: {code(state.get('installed_version') or 'нет')}",
               f"В каталоге: {code(state.get('latest_version') or 'неизвестно')}"]
    files = state.get("manual_files") or []
    if files:
        details.append("Ручные копии: " + ", ".join(code(basename_label(str(item.get("path", "")))) for item in files[:3]))
    if state.get("storage_dir_exists"):
        details.append("Настройки и база сохраняются при удалении")
    card.tree("<b>Версии и файлы</b>", details)
    card.tree("<b>Команды</b>", format_command_lines(state.get("commands") or []))
    text = card.build()
    if len(text) > 4096:
        text = text[:4095] + "…"
    return text, KeyboardBuilder().row(Btn("К плагину", f"hub:info:{state['id']}", icon="back")).build()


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
    latest: str | None,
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
    text = result.build()
    if len(text) > 4096:
        text = text[:4095] + "…"
    return text, kb.build()


def render_check_updates_error() -> tuple[str, InlineKeyboardMarkup]:
    result = CardBuilder(tg_icon("alert"), "Не удалось проверить обновления")
    result.paragraph("Повторите попытку позже")
    kb = KeyboardBuilder().row(Btn("Назад", "hub:settings", icon="back")).build()
    return result.build(), kb


def render_resources() -> tuple[str, InlineKeyboardMarkup]:
    """Render official community, repository, and support links."""
    card = CardBuilder(tg_icon("link"), "Ресурсы W1bbex Hub")
    card.tree(
        "<b>Официальные ссылки</b>",
        [
            "Канал с релизами и новостями плагинов",
            "Исходный код, документация и отчёты",
            "Личная поддержка и помощь с ключами",
        ],
    )
    kb = KeyboardBuilder()
    kb.row(
        Btn("Канал", url=DEFAULT_CHANNEL_URL, style="primary"),
        Btn("GitHub", url=GITHUB_URL),
    )
    kb.row(Btn("Написать в поддержку", url=SUPPORT_URL))
    kb.row(Btn("Главная", "hub:main"))
    return card.build(), kb.build()
