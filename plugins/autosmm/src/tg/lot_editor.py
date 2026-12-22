"""Telegram UI card rendering and step-edit flows for individual AutoSMM lots."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..storage.storage import CONFIG_LOCK, load_config, reindex_lots
from .common import (
    clear_lot_input_state,
    clear_step_handler,
    clear_ui_input_state,
    dispatch_navigation_callback,
    extract_call_ids,
    get_lot_input_state,
    h,
    inline_kb,
    register_guarded_step_handler,
    repeat_ui_input_flow,
    safe_answer_callback,
    safe_edit_message_text,
    set_lot_input_state,
    set_lot_page_context,
    start_ui_input_flow,
)
from .lot_card import (
    clear_fallback_callback as clear_fallback_callback,
)
from .lot_card import (
    cycle_link_fmt_callback as cycle_link_fmt_callback,
)
from .lot_card import (
    decode_lot_key_and_revision as _decode_lot_key_and_revision,
)
from .lot_card import (
    decode_prefixed_lot_key as decode_prefixed_lot_key,
)
from .lot_card import (
    lot_mapping_revision as lot_mapping_revision,
)
from .lot_card import (
    show_lot_card as show_lot_card,
)


def _build_lot_input_keyboard() -> InlineKeyboardMarkup:
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:lot_input_back"))
    return kb_


def _start_lot_edit_flow(
    call: types.CallbackQuery,
    lot_key: str,
    mode: str,
    prompt_text: str,
    next_handler: Any,
    *,
    expected_revision: str | None = None,
) -> None:
    chat_id, message_id, initiator_user_id = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_ui_input_state(chat_id)
    set_lot_input_state(
        chat_id,
        lot_key,
        mode,
        prompt_text,
        next_handler,
        initiator_user_id=initiator_user_id,
        lot_revision=expected_revision,
    )
    if message_id is not None:
        msg_ = safe_edit_message_text(
            prompt_text,
            chat_id,
            message_id,
            parse_mode="HTML",
            reply_markup=_build_lot_input_keyboard(),
        ) or call.message
    else:
        msg_ = rt.STATE.bot.send_message(
            chat_id,
            prompt_text,
            parse_mode="HTML",
            reply_markup=_build_lot_input_keyboard(),
        )
    rt.logger.debug(
        f"[TG STEP START] chat_id={chat_id}, lot={lot_key}, mode={mode}, "
        f"prompt='{prompt_text}', handler={getattr(next_handler, '__name__', str(next_handler))}"
    )
    register_guarded_step_handler(msg_, next_handler, lot_key, expected_user_id=initiator_user_id)


def lot_input_back_callback(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    state = get_lot_input_state(chat_id)
    clear_step_handler(chat_id)
    clear_lot_input_state(chat_id)
    if state and state.get("lot_key"):
        show_lot_card(
            chat_id,
            state["lot_key"],
            message_id,
            back_callback=state.get("back_target"),
            back_label=state.get("back_label"),
        )
    else:
        dispatch_navigation_callback(call, "asmm:lot_settings")


def _finish_lot_edit(message: types.Message, lot_key: str, success_text: str) -> None:
    rt.logger.debug(
        f"[TG STEP FINISH] chat_id={message.chat.id}, lot={lot_key}, "
        f"input='{getattr(message, 'text', '')}', result='{success_text}'"
    )
    state = get_lot_input_state(message.chat.id) or {}
    clear_lot_input_state(message.chat.id)
    rt.STATE.bot.send_message(message.chat.id, success_text, parse_mode="HTML")
    show_lot_card(
        message.chat.id,
        lot_key,
        back_callback=state.get("back_target"),
        back_label=state.get("back_label"),
    )


def _repeat_lot_edit_flow(chat_id: int, error_text: str = "") -> None:
    rt.logger.debug(f"[TG STEP REPEAT] chat_id={chat_id}, error='{error_text}'")
    state = get_lot_input_state(chat_id)
    if not state:
        return
    text_ = f"{error_text}\n\n{state['prompt_text']}" if error_text else state["prompt_text"]
    msg_ = rt.STATE.bot.send_message(chat_id, text_, parse_mode="HTML", reply_markup=_build_lot_input_keyboard())
    register_guarded_step_handler(
        msg_,
        state["next_handler"],
        state["lot_key"],
        expected_user_id=state.get("initiator_user_id"),
    )


def _apply_lot_field_update(
    message: types.Message,
    lot_key: str,
    field_name: str,
    value: Any,
    success_text: str,
    require_service_exists: bool = False,
) -> None:
    error_action: tuple[str, str] | None = None
    updated_key = lot_key
    input_state = get_lot_input_state(message.chat.id) or {}
    expected_revision = input_state.get("lot_revision")
    with CONFIG_LOCK:
        cfg = load_config()
        if require_service_exists and str(value) not in cfg.get("services", {}):
            error_action = ("repeat", f"❌ Ошибка: панель #{h(value)} не существует.")
        else:
            lot_map = cfg.get("lot_mapping", {})
            if lot_key not in lot_map:
                error_action = ("missing", f"❌ Лот {h(lot_key)} не найден.")
            elif expected_revision is not None and lot_mapping_revision(lot_map) != expected_revision:
                error_action = ("stale", "⚠️ Данные лотов изменились (карточка устарела). Откройте лот заново.")
            else:
                target_lot = lot_map[lot_key]
                target_lot[field_name] = value
                cfg["lot_mapping"] = lot_map
                reindex_lots(cfg, state=rt.STATE)
                updated_key = next((k for k, v in (cfg.get("lot_mapping") or {}).items() if v is target_lot), lot_key)

    if error_action is not None:
        kind, msg_text = error_action
        if kind == "repeat":
            _repeat_lot_edit_flow(message.chat.id, msg_text)
        else:
            clear_lot_input_state(message.chat.id)
            rt.STATE.bot.send_message(
                message.chat.id,
                msg_text,
                parse_mode="HTML",
                reply_markup=inline_kb(("◀️ Назад", "asmm:lot_settings")),
            )
        return
    _finish_lot_edit(message, updated_key, success_text)


_DISABLE_FALLBACK_TOKENS = frozenset({"0", "-", "отключить", "сброс", "нет", "none", "off", "откл"})


def _parse_int_or_repeat(message: types.Message, error_text: str, *, min_value: int | None = 1) -> int | None:
    raw_text = str(getattr(message, "text", None) or "").strip()
    is_valid_ascii = (
        (raw_text.isascii() and raw_text.isdigit())
        if (min_value is not None and min_value >= 0)
        else (raw_text.lstrip("-").isascii() and raw_text.lstrip("-").isdigit() and raw_text.count("-") <= 1)
    )
    if is_valid_ascii:
        parsed = int(raw_text)
        if min_value is None or parsed >= min_value:
            return parsed
    _repeat_lot_edit_flow(message.chat.id, error_text)
    return None


def process_name_change(message: types.Message, lot_key: str) -> None:
    new_name = str(getattr(message, "text", None) or "").strip()
    if not new_name:
        _repeat_lot_edit_flow(message.chat.id, "❌ Ошибка: Название не может быть пустым.")
        return
    _apply_lot_field_update(
        message,
        lot_key,
        "name",
        new_name,
        f"✅ Название лота {h(lot_key)} изменено на {h(new_name)}.",
    )


def process_id_change(message: types.Message, lot_key: str) -> None:
    new_id = _parse_int_or_repeat(message, "❌ Ошибка: ID услуги должно быть положительным числом.", min_value=1)
    if new_id is not None:
        _apply_lot_field_update(message, lot_key, "service_id", new_id, f"✅ ID услуги для {h(lot_key)} изменён на {h(new_id)}.")


def process_quantity_change(message: types.Message, lot_key: str) -> None:
    new_q = _parse_int_or_repeat(message, "❌ Ошибка: Количество должно быть положительным числом.", min_value=1)
    if new_q is not None:
        _apply_lot_field_update(message, lot_key, "quantity", new_q, f"✅ Количество для {h(lot_key)} изменено на {h(new_q)}.")


def process_service_num_change(message: types.Message, lot_key: str) -> None:
    new_snum = _parse_int_or_repeat(message, "❌ Ошибка: Введите номер сервиса (положительное число).", min_value=1)
    if new_snum is not None:
        _apply_lot_field_update(
            message, lot_key, "service_number", new_snum,
            f"✅ Номер сервиса для {h(lot_key)} изменён на {h(new_snum)}.", require_service_exists=True,
        )


def _clear_lot_fallback_fields(message: types.Message, lot_key: str) -> None:
    updated_key = lot_key
    outcome = "missing"
    expected_revision = (get_lot_input_state(message.chat.id) or {}).get("lot_revision")
    with CONFIG_LOCK:
        cfg = load_config()
        lot_map = cfg.get("lot_mapping", {})
        if lot_key not in lot_map:
            outcome = "missing"
        elif expected_revision is not None and lot_mapping_revision(lot_map) != expected_revision:
            outcome = "stale"
        else:
            outcome = "ok"
            target_lot = lot_map[lot_key]
            target_lot["fallback_service_number"] = None
            target_lot["fallback_service_id"] = None
            cfg["lot_mapping"] = lot_map
            reindex_lots(cfg, state=rt.STATE)
            updated_key = next((k for k, v in (cfg.get("lot_mapping") or {}).items() if v is target_lot), lot_key)
    if outcome != "ok":
        clear_lot_input_state(message.chat.id)
        err_msg = (
            "⚠️ Данные лотов изменились (карточка устарела). Откройте лот заново."
            if outcome == "stale"
            else f"❌ Лот {h(lot_key)} не найден."
        )
        rt.STATE.bot.send_message(
            message.chat.id,
            err_msg,
            parse_mode="HTML",
            reply_markup=inline_kb(("◀️ Назад", "asmm:lot_settings")),
        )
        return
    _finish_lot_edit(message, updated_key, f"✅ Резервная панель для {h(updated_key)} отключена.")


def process_fallback_snum_change(message: types.Message, lot_key: str) -> None:
    raw_text = str(getattr(message, "text", None) or "").strip().lower()
    if raw_text in _DISABLE_FALLBACK_TOKENS:
        _clear_lot_fallback_fields(message, lot_key)
        return

    new_snum = _parse_int_or_repeat(
        message,
        "❌ Ошибка: введите номер резервной панели (положительное число) или 0 / «отключить» для сброса.",
        min_value=1,
    )
    if new_snum is not None:
        _apply_lot_field_update(
            message, lot_key, "fallback_service_number", new_snum,
            f"✅ Номер резервной панели для {h(lot_key)} изменён на {h(new_snum)}.", require_service_exists=True,
        )


def process_fallback_id_change(message: types.Message, lot_key: str) -> None:
    raw_text = str(getattr(message, "text", None) or "").strip().lower()
    if raw_text in _DISABLE_FALLBACK_TOKENS:
        _clear_lot_fallback_fields(message, lot_key)
        return

    new_id = _parse_int_or_repeat(
        message,
        "❌ Ошибка: введите ID резервной услуги (положительное число) или 0 / «отключить» для сброса.",
        min_value=1,
    )
    if new_id is not None:
        _apply_lot_field_update(message, lot_key, "fallback_service_id", new_id, f"✅ ID резервной услуги для {h(lot_key)} изменён на {h(new_id)}.")


def _resolve_initial_lot_service_number(cfg: dict[str, Any]) -> int | None:
    services = cfg.get("services")
    if not isinstance(services, dict) or not services:
        return None
    if "1" in services:
        return 1
    numeric = sorted(int(k) for k in services if isinstance(k, str) and k.isascii() and k.isdigit() and int(k) > 0)
    return numeric[0] if numeric else None


def process_new_lot_id_step(message: types.Message) -> None:
    raw_text = str(getattr(message, "text", None) or "").strip()
    if not (raw_text.isascii() and raw_text.isdigit()):
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: ID лота должно быть положительным числом.")
        return
    lot_id = int(raw_text)
    if lot_id <= 0:
        repeat_ui_input_flow(message.chat.id, "❌ Ошибка: ID лота должно быть положительным числом.")
        return

    try:
        lot_fields = rt.STATE.cardinal_instance.account.get_lot_fields(lot_id)
        fields_map = getattr(lot_fields, "fields", None)
        raw_name = fields_map.get("fields[summary][ru]") if isinstance(fields_map, dict) else None
        name = str(raw_name).strip() if raw_name is not None and str(raw_name).strip() else "Без названия"
    except Exception as e:
        rt.logger.warning(f"Failed fetching FunPay lot fields for lot_id={lot_id}: {e}")
        repeat_ui_input_flow(message.chat.id, "❌ Не удалось получить данные лота. Проверьте ID и попробуйте снова.")
        return

    with CONFIG_LOCK:
        cfg = load_config()
        lot_map = cfg.get("lot_mapping", {})
        initial_service_number = _resolve_initial_lot_service_number(cfg)
        if initial_service_number is None:
            clear_ui_input_state(message.chat.id)
            rt.STATE.bot.send_message(
                message.chat.id,
                "❌ Сначала добавьте хотя бы одну SMM-панель.",
                parse_mode="HTML",
                reply_markup=inline_kb(("◀️ Назад", "asmm:return_to_settings")),
            )
            return

        lot_indices = []
        for lot_key in lot_map.keys():
            if str(lot_key).startswith("lot_"):
                suffix = str(lot_key).split("_", 1)[1]
                if suffix.isascii() and suffix.isdigit():
                    lot_indices.append(int(suffix))
        new_lot_key = f"lot_{max(lot_indices, default=0) + 1}"

        new_lot_entry = {
            "name": name,
            "service_id": 1,
            "quantity": 1,
            "service_number": initial_service_number,
            "fallback_service_number": None,
            "fallback_service_id": None,
        }
        lot_map[new_lot_key] = new_lot_entry
        cfg["lot_mapping"] = lot_map
        reindex_lots(cfg, state=rt.STATE)
        final_lot_key = next((k for k, v in (cfg.get("lot_mapping") or {}).items() if v is new_lot_entry), new_lot_key)
        page_ = max(0, ((len(cfg.get("lot_mapping") or lot_map) - 1) // 10))
    clear_ui_input_state(message.chat.id)
    set_lot_page_context(message.chat.id, page_)
    rt.STATE.bot.send_message(message.chat.id, f"✅ Добавлен новый лот {h(final_lot_key)} с названием: {h(name)}", parse_mode="HTML")
    show_lot_card(
        message.chat.id,
        final_lot_key,
        back_callback=f"asmm:return_to_lots_{page_}",
        back_label="◀️ К списку",
    )


def _open_lot_edit_prompt(
    call: types.CallbackQuery,
    prefix: str,
    mode: str,
    prompt_prefix: str,
    next_handler: Callable[[types.Message, str], None],
) -> None:
    lot_key, expected_revision = _decode_lot_key_and_revision(call, prefix)
    if not lot_key or not expected_revision:
        safe_answer_callback(call, "Карточка устарела. Откройте лот снова.")
        dispatch_navigation_callback(call, "asmm:lot_settings")
        return
    is_valid = False
    with CONFIG_LOCK:
        lot_map = load_config().get("lot_mapping", {}) or {}
        is_valid = lot_key in lot_map and lot_mapping_revision(lot_map) == expected_revision
    if not is_valid:
        safe_answer_callback(call, "Карточка устарела. Откройте лот снова.")
        dispatch_navigation_callback(call, "asmm:lot_settings")
        return
    safe_answer_callback(call)
    _start_lot_edit_flow(
        call,
        lot_key,
        mode,
        f"{prompt_prefix} {h(lot_key)}:",
        next_handler,
        expected_revision=expected_revision,
    )


def change_name(call: types.CallbackQuery) -> None:
    _open_lot_edit_prompt(call, "asmm:change_name_", "change_name", "Введите новое название для", process_name_change)


def change_id(call: types.CallbackQuery) -> None:
    _open_lot_edit_prompt(call, "asmm:change_id_", "change_id", "Введите новый ID услуги для", process_id_change)


def change_quantity(call: types.CallbackQuery) -> None:
    _open_lot_edit_prompt(call, "asmm:change_quantity_", "change_quantity", "Введите новое количество для", process_quantity_change)


def change_snum(call: types.CallbackQuery) -> None:
    _open_lot_edit_prompt(call, "asmm:change_snum_", "change_snum", "Введите номер панели для", process_service_num_change)


def change_fallback_snum_prompt(call: types.CallbackQuery) -> None:
    _open_lot_edit_prompt(
        call,
        "asmm:change_fallback_snum_",
        "change_fallback_snum",
        "Введите номер резервной панели для",
        process_fallback_snum_change,
    )


def change_fallback_id_prompt(call: types.CallbackQuery) -> None:
    _open_lot_edit_prompt(
        call,
        "asmm:change_fallback_id_",
        "change_fallback_id",
        "Введите ID резервной услуги для",
        process_fallback_id_change,
    )


def add_new_lot(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    start_ui_input_flow(call, "Введите ID лота для добавления:", process_new_lot_id_step, back_target="asmm:return_to_settings")
