"""Telegram UI screens and callbacks for SMM panel API configuration and balances."""

from __future__ import annotations

import re

from telebot import types
from telebot.types import InlineKeyboardMarkup

from .. import runtime as rt
from ..core import panel_balances as core_panel_balances
from ..core.panel_errors import (
    MAX_API_KEY_LENGTH,
    MIN_API_KEY_LENGTH,
    is_placeholder_api_key,
    normalize_api_key,
)
from ..storage.storage import (
    CONFIG_LOCK,
    generate_panel_uid,
    load_config,
    rename_panel_service,
    save_config,
    sort_service_items,
)
from .common import (
    clear_navigation_states,
    clear_step_handler,
    clear_ui_input_state,
    extract_call_ids,
    h,
    inline_kb,
    register_navigation_prefix,
    register_navigation_target,
    repeat_ui_input_flow,
    safe_answer_callback,
    start_ui_input_flow,
)
from .panel_delete import (
    confirm_delete_service_callback as confirm_delete_service_callback,
)
from .panel_delete import (
    process_delete_service as process_delete_service,
)
from .panel_views import (
    API_SERVICES_PER_PAGE as API_SERVICES_PER_PAGE,
)
from .panel_views import (
    PANEL_CARD_BALANCE_TIMEOUT_SECONDS as PANEL_CARD_BALANCE_TIMEOUT_SECONDS,
)
from .panel_views import (
    build_service_display_name as build_service_display_name,
)
from .panel_views import (
    mask_api_key as mask_api_key,
)
from .panel_views import (
    open_api_menu as _open_api_menu,
)
from .panel_views import (
    open_api_service_card as _open_api_service_card,
)
from .panel_views import (
    render_api_menu as render_api_menu,
)
from .panel_views import (
    render_api_service_card as render_api_service_card,
)
from .panel_views import (
    service_name_is_default as _service_name_is_default,
)

MAX_PANEL_SERVICE_NUMBER = 999999

PANEL_BALANCE_CACHE_TTL_SECONDS = core_panel_balances.PANEL_BALANCE_CACHE_TTL_SECONDS
normalize_api_url = core_panel_balances.normalize_api_url
_extract_service_domain = core_panel_balances.extract_service_domain
_invalidate_balance_cache = core_panel_balances.invalidate_panel_balance_cache


def api_settings_menu(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    _open_api_menu(chat_id, message_id=message_id)


def _panels_back_kb() -> InlineKeyboardMarkup:
    return inline_kb(("◀️ Назад", "asmm:api_settings"))


def _parse_service_idx(call: types.CallbackQuery) -> int | None:
    try:
        idx = int(str(getattr(call, "data", "") or "").rsplit("_", 1)[-1])
    except (ValueError, TypeError):
        safe_answer_callback(call)
        api_settings_menu(call)
        return None
    return idx


def _abort_if_service_missing(chat_id: int, service_idx: int) -> bool:
    cfg = load_config()
    if (cfg.get("services") or {}).get(str(service_idx)):
        return False
    clear_ui_input_state(chat_id)
    rt.STATE.bot.send_message(chat_id, "❌ Сервис не найден.", reply_markup=_panels_back_kb())
    return True


def process_apiurl_change(message: types.Message, service_idx: int) -> None:
    if _abort_if_service_missing(message.chat.id, service_idx):
        return
    try:
        normalized_url = normalize_api_url(str(getattr(message, "text", None) or "").strip())
    except ValueError as ex:
        repeat_ui_input_flow(message.chat.id, f"❌ Ошибка: {h(ex)}.")
        return
    except Exception:
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: не удалось обработать ссылку.")
        return

    found = True
    with CONFIG_LOCK:
        cfg = load_config()
        service_cfg = (cfg.get("services") or {}).get(str(service_idx))
        if not service_cfg:
            found = False
        else:
            old_url = str(service_cfg.get("api_url") or "").strip()
            old_name = service_cfg.get("name")
            service_cfg["api_url"] = normalized_url
            if _service_name_is_default(old_name, service_idx, old_url):
                service_cfg["name"] = build_service_display_name(service_idx, normalized_url, None)
            save_config(cfg, state=rt.STATE)

    if not found:
        clear_ui_input_state(message.chat.id)
        rt.STATE.bot.send_message(message.chat.id, "❌ Сервис не найден.", reply_markup=_panels_back_kb())
        return

    _invalidate_balance_cache()
    clear_ui_input_state(message.chat.id)
    _open_api_service_card(message.chat.id, service_idx)


def _best_effort_delete_message(message: types.Message) -> None:
    delete_fn = getattr(rt.STATE.bot, "delete_message", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    if not callable(delete_fn) or chat_id is None or message_id is None:
        return
    try:
        delete_fn(chat_id, message_id)
    except Exception as exc:
        rt.logger.debug(f"Could not delete API key message {message_id} in chat {chat_id}: {exc}")


def _parse_positive_panel_number(raw_text: str) -> int | None:
    cleaned = raw_text.strip()
    if not (cleaned.isascii() and cleaned.isdigit()):
        return None
    value = int(cleaned)
    return value if 1 <= value <= MAX_PANEL_SERVICE_NUMBER else None


def process_apikey_change(message: types.Message, service_idx: int) -> None:
    _best_effort_delete_message(message)
    if _abort_if_service_missing(message.chat.id, service_idx):
        return
    new_key = normalize_api_key(getattr(message, "text", None))
    if not new_key or is_placeholder_api_key(new_key):
        repeat_ui_input_flow(message.chat.id, "❌ API ключ не может быть пустым.")
        return
    if len(new_key) < MIN_API_KEY_LENGTH:
        repeat_ui_input_flow(
            message.chat.id,
            f"❌ API ключ слишком короткий ({len(new_key)} символов). Вставьте ключ из настроек API панели.",
        )
        return
    if len(new_key) > MAX_API_KEY_LENGTH:
        repeat_ui_input_flow(
            message.chat.id,
            f"❌ API ключ слишком длинный ({len(new_key)} символов). Проверьте, что скопирован только ключ.",
        )
        return

    found = True
    with CONFIG_LOCK:
        cfg = load_config()
        service_cfg = (cfg.get("services") or {}).get(str(service_idx))
        if not service_cfg:
            found = False
        else:
            service_cfg["api_key"] = new_key
            save_config(cfg, state=rt.STATE)

    if not found:
        clear_ui_input_state(message.chat.id)
        rt.STATE.bot.send_message(message.chat.id, "❌ Сервис не найден.", reply_markup=_panels_back_kb())
        return

    _invalidate_balance_cache()
    clear_ui_input_state(message.chat.id)
    _open_api_service_card(message.chat.id, service_idx)


def process_apiname_change(message: types.Message, service_idx: int) -> None:
    if _abort_if_service_missing(message.chat.id, service_idx):
        return
    new_name = re.sub(r"\s+", " ", str(getattr(message, "text", None) or "").strip())
    if not new_name:
        repeat_ui_input_flow(message.chat.id, "❌ Название сервиса не может быть пустым.")
        return

    found = True
    with CONFIG_LOCK:
        cfg = load_config()
        service_cfg = (cfg.get("services") or {}).get(str(service_idx))
        if not service_cfg:
            found = False
        else:
            service_cfg["name"] = new_name
            save_config(cfg, state=rt.STATE)

    if not found:
        clear_ui_input_state(message.chat.id)
        rt.STATE.bot.send_message(message.chat.id, "❌ Сервис не найден.", reply_markup=_panels_back_kb())
        return

    clear_ui_input_state(message.chat.id)
    _open_api_service_card(message.chat.id, service_idx)


def process_apinum_change(message: types.Message, service_idx: int) -> None:
    new_service_idx = _parse_positive_panel_number(str(getattr(message, "text", None) or ""))
    if new_service_idx is None:
        repeat_ui_input_flow(
            message.chat.id,
            f"❌ Ошибка: номер сервиса должен быть числом от 1 до {MAX_PANEL_SERVICE_NUMBER}.",
        )
        return

    old_key, new_key = str(service_idx), str(new_service_idx)
    new_name = ""
    outcome = "ok"
    with CONFIG_LOCK:
        cfg = load_config()
        services = cfg.get("services", {}) or {}
        if old_key not in services:
            outcome = "missing"
        elif new_key != old_key and new_key in services:
            outcome = "exists"
        else:
            service_cfg = services.get(old_key) or {}
            new_name = build_service_display_name(
                new_service_idx, service_cfg.get("api_url"), service_cfg.get("name")
            )

    if outcome == "missing":
        clear_ui_input_state(message.chat.id)
        rt.STATE.bot.send_message(message.chat.id, "❌ Сервис не найден.", reply_markup=_panels_back_kb())
        return
    if outcome == "exists":
        repeat_ui_input_flow(message.chat.id, f"❌ Сервис #{new_service_idx} уже существует.")
        return

    ok, error_text = rename_panel_service(service_idx, new_service_idx, new_name)
    if not ok:
        if error_text == "❌ Сервис не найден.":
            clear_ui_input_state(message.chat.id)
            rt.STATE.bot.send_message(message.chat.id, error_text, reply_markup=_panels_back_kb())
        else:
            repeat_ui_input_flow(message.chat.id, h(error_text))
        return

    _invalidate_balance_cache()
    clear_ui_input_state(message.chat.id)
    _open_api_service_card(message.chat.id, new_service_idx)


def check_balance_func(call: types.CallbackQuery, service_idx: int) -> None:
    safe_answer_callback(call, "🔄 Обновляю баланс...")
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    _open_api_service_card(
        chat_id,
        service_idx,
        message_id=message_id,
        force_refresh=True,
    )


def refresh_api_balances_callback(call: types.CallbackQuery) -> None:
    safe_answer_callback(call, "🔄 Обновляю балансы...")
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    _open_api_menu(chat_id, message_id=message_id, force_refresh=True)


def api_settings_callback(call: types.CallbackQuery) -> None:
    api_settings_menu(call)


def api_service_callback(call: types.CallbackQuery) -> None:
    idx_ = _parse_service_idx(call)
    if idx_ is None:
        return
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    safe_answer_callback(call)
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    _open_api_service_card(chat_id, idx_, message_id=message_id)


def edit_apiurl(call: types.CallbackQuery) -> None:
    idx_ = _parse_service_idx(call)
    if idx_ is None:
        return
    safe_answer_callback(call)
    service_cfg = ((load_config().get("services") or {}).get(str(idx_))) or {}
    current_url = str(service_cfg.get("api_url") or "").strip() or "не задан"
    start_ui_input_flow(
        call,
        f"Введите ссылку или домен для сервиса #{idx_}:\n\nТекущий URL: {h(current_url)}",
        process_apiurl_change,
        idx_,
        back_target=f"asmm:api_service_{idx_}",
    )


def edit_apikey(call: types.CallbackQuery) -> None:
    idx_ = _parse_service_idx(call)
    if idx_ is None:
        return
    safe_answer_callback(call)
    start_ui_input_flow(call, f"Введите новый ключ для сервиса #{idx_}:", process_apikey_change, idx_, back_target=f"asmm:api_service_{idx_}")


def edit_apiname(call: types.CallbackQuery) -> None:
    idx_ = _parse_service_idx(call)
    if idx_ is None:
        return
    safe_answer_callback(call)
    service_cfg = ((load_config().get("services") or {}).get(str(idx_))) or {}
    current_name = build_service_display_name(idx_, service_cfg.get("api_url"), service_cfg.get("name"))
    start_ui_input_flow(
        call,
        f"Введите новое название сервиса #{idx_}:\n\nТекущее название: {h(current_name)}",
        process_apiname_change,
        idx_,
        back_target=f"asmm:api_service_{idx_}",
    )


def edit_apinum(call: types.CallbackQuery) -> None:
    idx_ = _parse_service_idx(call)
    if idx_ is None:
        return
    safe_answer_callback(call)
    start_ui_input_flow(call, f"Введите новый номер для сервиса #{idx_}:", process_apinum_change, idx_, back_target=f"asmm:api_service_{idx_}")


def check_balance(call: types.CallbackQuery) -> None:
    idx_ = _parse_service_idx(call)
    if idx_ is None:
        return
    check_balance_func(call, idx_)


def add_service(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    start_ui_input_flow(call, "Введите номер нового сервиса (число):", process_add_service, back_target="asmm:api_settings")


def delete_service(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    start_ui_input_flow(call, "Введите номер панели для удаления:", process_delete_service, back_target="asmm:api_settings")


def process_add_service(message: types.Message) -> None:
    srv_num = _parse_positive_panel_number(str(getattr(message, "text", None) or ""))
    if srv_num is None:
        repeat_ui_input_flow(
            message.chat.id,
            f"❌ Ошибка: Номер сервиса должен быть числом от 1 до {MAX_PANEL_SERVICE_NUMBER}.",
        )
        return

    duplicate = False
    with CONFIG_LOCK:
        cfg = load_config()
        services = cfg.get("services", {}) or {}
        service_key = str(srv_num)
        if service_key in services:
            duplicate = True
        else:
            services[service_key] = {
                "panel_uid": generate_panel_uid(),
                "name": build_service_display_name(srv_num, "https://example.com/api/v2", None),
                "api_url": "https://example.com/api/v2",
                "api_key": "YOUR_API_KEY",
            }
            cfg["services"] = {k: v for k, v in sort_service_items(services)}
            save_config(cfg, state=rt.STATE)
    if duplicate:
        repeat_ui_input_flow(message.chat.id, f"❌ Сервис #{srv_num} уже существует.")
        return
    _invalidate_balance_cache()
    clear_ui_input_state(message.chat.id)
    _open_api_service_card(message.chat.id, srv_num)


def _nav_api_service(call: types.CallbackQuery, target: str) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    try:
        service_idx = int(target.split("_")[-1])
    except Exception:
        api_settings_menu(call)
        return
    _open_api_service_card(chat_id, service_idx, message_id=message_id)


def _nav_api_page(call: types.CallbackQuery, target: str) -> None:
    safe_answer_callback(call)
    if str(target or "").endswith("_curr"):
        return
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    try:
        page = int(str(target or "").rsplit("_", 1)[-1])
    except ValueError:
        page = 0
    _open_api_menu(chat_id, message_id=message_id, force_refresh=False, page=page)


def api_page_callback(call: types.CallbackQuery) -> None:
    if call.data is not None:
        _nav_api_page(call, call.data)


register_navigation_target("asmm:api_settings", api_settings_menu)
register_navigation_prefix("asmm:api_service_", _nav_api_service)
register_navigation_prefix("asmm:api_page_", _nav_api_page)
