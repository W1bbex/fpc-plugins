"""Rendering and balance-refresh view helpers for AutoSMM SMM panel menus."""

from __future__ import annotations

import re
from typing import Any

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..core import panel_balances as core_panel_balances
from ..core.panel_errors import (
    MAX_API_KEY_LENGTH,
    MIN_API_KEY_LENGTH,
    is_placeholder_api_key,
    normalize_api_key,
)
from ..services.tg_delivery import truncate_telegram_message
from ..storage.storage import load_config, sort_service_items
from .common import (
    edit_screen_if_revision_matches,
    h,
    safe_edit_message_text,
)

PANEL_CARD_BALANCE_TIMEOUT_SECONDS = 10
API_SERVICES_PER_PAGE = 8


def _domain_to_service_name(domain: str) -> str:
    host = str(domain or "").strip().lower()
    if not host:
        return "Сервис"
    first_label = host.split(":", 1)[0].split(".", 1)[0].strip()
    if not first_label:
        return "Сервис"
    if first_label.startswith("smm") and len(first_label) > 3:
        return "SMM" + first_label[3:].capitalize()
    if first_label.endswith("smm") and len(first_label) > 3:
        return first_label[:-3].capitalize() + "SMM"
    return first_label[:1].upper() + first_label[1:]


def build_service_display_name(service_id: Any, api_url: Any, existing_name: Any = None) -> str:
    """Build a human-readable panel service display name ending with `#<id>`."""
    service_num = str(service_id or "").strip()
    existing = re.sub(r"\s+", " ", str(existing_name or "").strip())
    if existing:
        if re.search(r"\s+#\d+\s*$", existing):
            return re.sub(r"\s+#\d+\s*$", f" #{service_num}", existing)
        return f"{existing} #{service_num}"
    generated_base = _domain_to_service_name(core_panel_balances.extract_service_domain(api_url))
    return f"{generated_base} #{service_num}"


def service_name_is_default(existing_name: Any, service_id: int, api_url: Any) -> bool:
    """Return True if a service name is blank or matches the auto-generated default."""
    name_value = re.sub(r"\s+", " ", str(existing_name or "").strip())
    if not name_value:
        return True
    if name_value.lower() == build_service_display_name(service_id, api_url, None).lower():
        return True
    return bool(re.fullmatch(r"(?i)(service|сервис)\s*#?\d+", name_value))


def mask_api_key(api_key: Any) -> str:
    """Mask an API key for display in Telegram messages."""
    key_value = normalize_api_key(api_key)
    if not key_value:
        return "не задан"
    if len(key_value) <= 4:
        return "......"
    if len(key_value) <= 8:
        return f"{key_value[0]}......{key_value[-1]}"
    return f"{key_value[:3]}......{key_value[-3:]}"


def is_api_key_length_suspicious(api_key: Any) -> bool:
    """Return True if the API key is a placeholder or outside expected length bounds."""
    key = normalize_api_key(api_key)
    if is_placeholder_api_key(key):
        return True
    return len(key) < MIN_API_KEY_LENGTH or len(key) > MAX_API_KEY_LENGTH


def get_service_balance_payload(service_number: int, service_cfg: dict[str, Any] | None, timeout: int = 6) -> dict[str, Any]:
    """Fetch a live balance payload for one service via core.panel_balances."""
    return core_panel_balances.fetch_service_balance_payload(
        service_number,
        service_cfg,
        timeout=timeout,
    )


def _clip_raw(value: Any, limit: int) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _get_api_menu_page(chat_id: int) -> int:
    with rt.UI.context_lock:
        return rt.UI.api_menu_page_context.get(chat_id, 0)


def render_api_menu(
    cfg: dict[str, Any],
    *,
    use_cache_only: bool = True,
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render the paginated API services overview menu text and keyboard."""
    services = cfg.get("services", {}) or {}
    service_rows: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []
    cached_by_key: dict[str, dict[str, Any]] = {}

    for srv_num, srv_data in sort_service_items(services):
        try:
            srv_int = int(srv_num)
        except (TypeError, ValueError):
            continue
        display_name = build_service_display_name(srv_int, (srv_data or {}).get("api_url"), (srv_data or {}).get("name"))
        payload = (
            core_panel_balances.get_cached_service_balance(srv_int, srv_data)
            if use_cache_only
            else get_service_balance_payload(srv_int, srv_data)
        )
        cached_by_key[str(srv_num)] = payload
        service_rows.append((srv_num, srv_data or {}, payload, display_name))

    total_balance_text = core_panel_balances.compute_total_balance_text(services, cached_by_key)
    per_page = API_SERVICES_PER_PAGE
    total_pages = max(1, ((len(service_rows) - 1) // per_page) + 1) if service_rows else 1
    current_page = max(0, min(int(page or 0), total_pages - 1))
    start = current_page * per_page
    end = start + per_page
    visible_rows = service_rows[start:end]

    page_suffix = f" (стр. {current_page + 1}/{total_pages})" if total_pages > 1 else ""
    lines = ["🔌 Интеграция API", "", f"Общий баланс: {h(total_balance_text)}", "", f"Подключённые сервисы{page_suffix}:", ""]
    if visible_rows:
        for idx, (_, _, payload, display_name) in enumerate(visible_rows):
            lines.append(f"📡 {h(_clip_raw(display_name, 120))}")
            lines.append(f"Состояние подключения: {payload.get('status_emoji', '❌')}")
            if idx != len(visible_rows) - 1:
                lines.append("")
    else:
        lines.append("Сервисов пока нет.")

    kb = InlineKeyboardMarkup(row_width=1)
    for srv_num, _, _, display_name in visible_rows:
        kb.add(InlineKeyboardButton(f"📡 {_clip_raw(display_name, 60)}", callback_data=f"asmm:api_service_{srv_num}"))
    if total_pages > 1:
        kb.row(
            InlineKeyboardButton("⬅️" if current_page > 0 else "·", callback_data=f"asmm:api_page_{current_page - 1}" if current_page > 0 else "asmm:api_page_curr"),
            InlineKeyboardButton(f"{current_page + 1}/{total_pages}", callback_data="asmm:api_page_curr"),
            InlineKeyboardButton("➡️" if end < len(service_rows) else "·", callback_data=f"asmm:api_page_{current_page + 1}" if end < len(service_rows) else "asmm:api_page_curr"),
        )
    kb.row(
        InlineKeyboardButton("➕ Добавить сервис", callback_data="asmm:add_service"),
        InlineKeyboardButton("➖ Удалить сервис", callback_data="asmm:delete_service"),
    )
    if service_rows:
        kb.add(InlineKeyboardButton("🔄 Обновить балансы", callback_data="asmm:refresh_api_balances"))
    kb.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:return_to_settings"))
    return truncate_telegram_message("\n".join(lines).strip(), parse_mode="HTML"), kb


def _build_api_service_card_not_found() -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:api_settings"))
    return "❌ Сервис не найден.", kb


def render_api_service_card(
    cfg: dict[str, Any],
    service_idx: int,
    *,
    use_cache_only: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render details and action keyboard for a single SMM panel service."""
    service_cfg = (cfg.get("services", {}) or {}).get(str(service_idx))
    if not service_cfg:
        return _build_api_service_card_not_found()

    display_name = build_service_display_name(service_idx, service_cfg.get("api_url"), service_cfg.get("name"))
    balance_payload = (
        core_panel_balances.get_cached_service_balance(service_idx, service_cfg)
        if use_cache_only
        else get_service_balance_payload(service_idx, service_cfg)
    )

    lines = [
        f"📡 {h(_clip_raw(display_name, 120))}",
        "",
        f"Ключ: {h(mask_api_key(service_cfg.get('api_key')))}",
        f"Состояние подключения: {balance_payload.get('status_emoji', '❌')}",
        f"Баланс: {h(_clip_raw(balance_payload.get('balance_text', 'недоступно'), 120))}",
    ]
    if error_detail := balance_payload.get("error_detail"):
        lines.append(f"Причина: {h(_clip_raw(error_detail, 500))}")
    elif is_api_key_length_suspicious(service_cfg.get("api_key")):
        lines.extend([
            "",
            "⚠️ Ключ выглядит некорректно",
            "Вставьте API key из раздела API вашей SMM-панели (Peakerr, PerfectPanel, SocPanel и аналоги).",
        ])

    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("Изменить ссылку", callback_data=f"asmm:edit_apiurl_{service_idx}"),
        InlineKeyboardButton("Изменить ключ", callback_data=f"asmm:edit_apikey_{service_idx}"),
        InlineKeyboardButton("Изменить название сервиса", callback_data=f"asmm:edit_apiname_{service_idx}"),
        InlineKeyboardButton("Изменить номер сервиса", callback_data=f"asmm:edit_apinum_{service_idx}"),
        InlineKeyboardButton("🔄 Обновить баланс", callback_data=f"asmm:check_balance_{service_idx}"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:api_settings"),
    )
    return truncate_telegram_message("\n".join(lines).strip(), parse_mode="HTML"), kb


def send_or_edit_plain(chat_id: int, text_: str, kb: InlineKeyboardMarkup, message_id: int | None = None) -> int | None:
    """Send a new HTML message or edit an existing one, returning the message ID."""
    if message_id is None:
        sent = rt.STATE.bot.send_message(chat_id, text_, parse_mode="HTML", reply_markup=kb)
        return getattr(sent, "message_id", None)
    safe_edit_message_text(text_, chat_id, message_id, parse_mode="HTML", reply_markup=kb)
    return int(message_id)


def open_api_menu(
    chat_id: int,
    message_id: int | None = None,
    *,
    force_refresh: bool = True,
    page: int | None = None,
) -> None:
    """Open the API services menu immediately from cache and schedule background refresh."""
    if page is not None:
        with rt.UI.context_lock:
            rt.UI.api_menu_page_context[chat_id] = max(0, int(page))
    with rt.UI.context_lock:
        current_page = rt.UI.api_menu_page_context.get(chat_id, 0)
    cfg = load_config()
    text_, kb = render_api_menu(cfg, use_cache_only=True, page=current_page)
    target_msg_id = send_or_edit_plain(chat_id, text_, kb, message_id=message_id)
    if target_msg_id is None or not (cfg.get("services") or {}):
        return
    expected_rev = rt.bump_screen_revision(chat_id, target_msg_id) if message_id is None else rt.get_screen_revision(chat_id, target_msg_id)
    core_panel_balances.schedule_panel_balances_refresh(
        cfg,
        force=force_refresh,
        timeout=core_panel_balances.UI_BALANCE_TIMEOUT_SECONDS,
        on_complete=lambda updated, _txt: (
            edit_screen_if_revision_matches(
                chat_id, target_msg_id, expected_rev,
                lambda: render_api_menu(load_config(), use_cache_only=True, page=_get_api_menu_page(chat_id)),
                parse_mode="HTML",
            )
            if updated else None
        ),
    )


def open_api_service_card(
    chat_id: int,
    service_idx: int,
    message_id: int | None = None,
    *,
    force_refresh: bool = True,
) -> None:
    """Open a single service card from cache and schedule background balance refresh."""
    cfg = load_config()
    text_, kb = render_api_service_card(cfg, service_idx, use_cache_only=True)
    target_msg_id = send_or_edit_plain(chat_id, text_, kb, message_id=message_id)
    if target_msg_id is None or str(service_idx) not in (cfg.get("services") or {}):
        return
    expected_rev = rt.bump_screen_revision(chat_id, target_msg_id) if message_id is None else rt.get_screen_revision(chat_id, target_msg_id)
    core_panel_balances.schedule_panel_balances_refresh(
        cfg,
        force=force_refresh,
        timeout=PANEL_CARD_BALANCE_TIMEOUT_SECONDS,
        service_number=service_idx,
        on_complete=lambda updated, _txt: (
            edit_screen_if_revision_matches(
                chat_id, target_msg_id, expected_rev,
                lambda: render_api_service_card(load_config(), service_idx, use_cache_only=True),
                parse_mode="HTML",
            )
            if updated else None
        ),
    )
