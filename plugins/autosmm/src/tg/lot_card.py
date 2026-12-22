"""Lot card rendering, link-format cycling, and revision helpers for Telegram UI."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..services.tg_delivery import truncate_telegram_message
from ..storage.storage import CONFIG_LOCK, load_config, reindex_lots, save_config
from .common import (
    decode_callback_value,
    dispatch_navigation_callback,
    encode_callback_value,
    extract_call_ids,
    get_lot_card_context,
    get_lot_page_context,
    h,
    inline_kb,
    not_configured,
    safe_answer_callback,
    safe_edit_message_text,
    set_lot_card_context,
)

LINK_FORMAT_LABELS: dict[str, str] = {
    "as_is": "Как введено (ссылка / юзер)",
    "clean_username": "Только username (без @)",
    "username_at": "Только username (@handle)",
    "full_url": "Полная ссылка (https://...)",
}


def build_return_to_lots_callback(chat_id: int) -> str:
    """Build callback data returning to the chat's last viewed lots page."""
    return f"asmm:return_to_lots_{get_lot_page_context(chat_id)}"


def lot_mapping_revision(lot_map: Any) -> str:
    """Compute a short stable hash over lot_mapping for optimistic concurrency checks."""
    encoded = json.dumps(lot_map, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.blake2s(encoded, digest_size=8).hexdigest()


def _clip_raw(value: Any, limit: int) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _build_lot_card_text(lot_key: str, ld_: dict[str, Any], cur_fmt_label: str) -> str:
    fallback_number = not_configured(ld_.get("fallback_service_number"))
    fallback_id = not_configured(ld_.get("fallback_service_id"))
    safe_key = _clip_raw(lot_key, 120)
    safe_name = _clip_raw(ld_.get("name") or "Без названия", 500)
    rendered = "\n".join([
        f"<b>{h(safe_key)}</b>",
        "",
        "<b>Название:</b>",
        h(safe_name),
        "",
        f"Номер панели: <code>{h(ld_.get('service_number', 1))}</code>",
        f"ID услуги: <code>{h(ld_.get('service_id', '—'))}</code>",
        f"Кол-во: <code>{h(ld_.get('quantity', '—'))}</code>",
        f"Формат для панели: <code>{h(_clip_raw(cur_fmt_label, 120))}</code>",
        "",
        "━━━━━━━━━━━━━━",
        "<b>Резервная панель</b>",
        "",
        f"Номер панели: <code>{h(fallback_number)}</code>",
        f"ID услуги: <code>{h(fallback_id)}</code>",
    ]).strip()
    return truncate_telegram_message(rendered, parse_mode="HTML")


def _build_lot_card_keyboard(
    lot_action_payload: str,
    ld_: dict[str, Any],
    cur_fmt_label: str,
    back_callback: str,
    back_label: str,
) -> InlineKeyboardMarkup:
    has_fallback = (ld_.get("fallback_service_number") is not None) or (ld_.get("fallback_service_id") is not None)
    buttons = [
        InlineKeyboardButton("Изменить название", callback_data=encode_callback_value("asmm:change_name_", lot_action_payload)),
        InlineKeyboardButton("Изменить ID услуги", callback_data=encode_callback_value("asmm:change_id_", lot_action_payload)),
        InlineKeyboardButton("Изменить количество", callback_data=encode_callback_value("asmm:change_quantity_", lot_action_payload)),
        InlineKeyboardButton("Изменить номер панели", callback_data=encode_callback_value("asmm:change_snum_", lot_action_payload)),
        InlineKeyboardButton(f"🔗 Формат ссылки: {cur_fmt_label}", callback_data=encode_callback_value("asmm:cycle_link_fmt_", lot_action_payload)),
        InlineKeyboardButton("Изменить номер резервной панели", callback_data=encode_callback_value("asmm:change_fallback_snum_", lot_action_payload)),
        InlineKeyboardButton("Изменить ID резервной услуги", callback_data=encode_callback_value("asmm:change_fallback_id_", lot_action_payload)),
    ]
    if has_fallback:
        buttons.append(InlineKeyboardButton("❌ Сбросить резервную панель", callback_data=encode_callback_value("asmm:clear_fallback_", lot_action_payload)))
    buttons.extend([
        InlineKeyboardButton("Удалить лот", callback_data=encode_callback_value("asmm:delete_one_lot_", lot_action_payload)),
        InlineKeyboardButton(back_label, callback_data=back_callback),
    ])
    kb_ = InlineKeyboardMarkup(row_width=1)
    for btn in buttons:
        kb_.add(btn)
    return kb_


def show_lot_card(
    chat_id: int,
    lot_key: str,
    message_id: int | None = None,
    back_callback: str | None = None,
    back_label: str | None = None,
) -> None:
    """Render and display an individual lot configuration card in Telegram."""
    lot_map = load_config().get("lot_mapping", {})
    if lot_key not in lot_map:
        text_ = f"❌ Лот {h(lot_key)} не найден."
        kb_missing = inline_kb((back_label or "◀️ Назад", back_callback or build_return_to_lots_callback(chat_id)))
        if message_id is not None:
            safe_edit_message_text(text_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_missing)
        else:
            rt.STATE.bot.send_message(chat_id, text_, parse_mode="HTML", reply_markup=kb_missing)
        return

    resolved_back = back_callback or build_return_to_lots_callback(chat_id)
    resolved_label = back_label or ("◀️ К списку" if str(resolved_back).startswith("asmm:return_to_lots") else "◀️ Назад")
    set_lot_card_context(chat_id, lot_key, resolved_back, resolved_label)

    ld_ = lot_map[lot_key]
    cur_fmt_label = LINK_FORMAT_LABELS.get(ld_.get("link_format", "as_is"), "Как введено")
    txt_ = _build_lot_card_text(lot_key, ld_, cur_fmt_label)
    kb_ = _build_lot_card_keyboard(
        f"{lot_key}:{lot_mapping_revision(lot_map)}", ld_, cur_fmt_label, resolved_back, resolved_label,
    )
    if message_id is not None:
        safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def decode_prefixed_lot_key(call: types.CallbackQuery, prefix: str) -> str:
    """Decode a URL-safe lot key trailing the given callback prefix."""
    data = str(getattr(call, "data", "") or "")
    raw_arg = data.split(prefix, 1)[1] if prefix in data else ""
    return decode_callback_value(raw_arg)


def decode_lot_key_and_revision(call: types.CallbackQuery, prefix: str) -> tuple[str, str]:
    """Decode `(lot_key, revision)` from a lot card action callback payload."""
    target = decode_prefixed_lot_key(call, prefix)
    lot_key, sep, revision = target.rpartition(":")
    if not sep:
        return target, ""
    return lot_key, revision.strip()


def cycle_link_fmt_callback(call: types.CallbackQuery) -> None:
    """Cycle the configured panel link format for a lot with optimistic concurrency check."""
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    lot_key, expected_revision = decode_lot_key_and_revision(call, "asmm:cycle_link_fmt_")
    order_formats = ["as_is", "clean_username", "username_at", "full_url"]
    format_short_names = {
        "as_is": "Как введено",
        "clean_username": "Только username",
        "username_at": "Username (@...)",
        "full_url": "Полная ссылка",
    }
    new_fmt: str | None = None
    stale_or_missing = "missing"
    with CONFIG_LOCK:
        cfg = load_config()
        lot_map = cfg.get("lot_mapping", {})
        if not lot_key or lot_key not in lot_map:
            stale_or_missing = "missing"
        elif not expected_revision or lot_mapping_revision(lot_map) != expected_revision:
            stale_or_missing = "stale"
        else:
            current_fmt = lot_map[lot_key].get("link_format", "as_is")
            next_idx = (order_formats.index(current_fmt) + 1) % len(order_formats) if current_fmt in order_formats else 0
            new_fmt = order_formats[next_idx]
            lot_map[lot_key]["link_format"] = new_fmt
            cfg["lot_mapping"] = lot_map
            save_config(cfg, state=rt.STATE)
            stale_or_missing = "ok"

    if stale_or_missing == "stale":
        safe_answer_callback(call, "Карточка устарела. Откройте лот снова.")
        dispatch_navigation_callback(call, "asmm:lot_settings")
        return
    if new_fmt is None:
        safe_answer_callback(call, "❌ Лот не найден")
        return

    safe_answer_callback(call, f"Формат: {format_short_names.get(new_fmt, new_fmt)}")
    card_ctx = get_lot_card_context(chat_id) or {}
    show_lot_card(
        chat_id,
        lot_key,
        message_id,
        back_callback=card_ctx.get("back_callback"),
        back_label=card_ctx.get("back_label"),
    )


def clear_fallback_callback(call: types.CallbackQuery) -> None:
    """Clear the fallback panel and service ID for a lot with optimistic concurrency check."""
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    lot_key, expected_revision = decode_lot_key_and_revision(call, "asmm:clear_fallback_")
    if not lot_key:
        dispatch_navigation_callback(call, "asmm:lot_settings")
        return

    updated_key = lot_key
    outcome = "missing"
    with CONFIG_LOCK:
        cfg = load_config()
        lot_map = cfg.get("lot_mapping", {})
        if lot_key not in lot_map:
            outcome = "missing"
        elif not expected_revision or lot_mapping_revision(lot_map) != expected_revision:
            outcome = "stale"
        else:
            outcome = "ok"
            target_lot = lot_map[lot_key]
            target_lot["fallback_service_number"] = None
            target_lot["fallback_service_id"] = None
            cfg["lot_mapping"] = lot_map
            reindex_lots(cfg, state=rt.STATE)
            updated_key = next((k for k, v in (cfg.get("lot_mapping") or {}).items() if v is target_lot), lot_key)

    if outcome == "missing":
        safe_answer_callback(call, "Лот не найден")
        dispatch_navigation_callback(call, "asmm:lot_settings")
        return
    if outcome == "stale":
        safe_answer_callback(call, "Карточка устарела. Откройте лот снова.")
        dispatch_navigation_callback(call, "asmm:lot_settings")
        return

    card_ctx = get_lot_card_context(chat_id) or {}
    safe_answer_callback(call, "Резервная панель сброшена")
    show_lot_card(
        chat_id,
        updated_key,
        message_id,
        back_callback=card_ctx.get("back_callback"),
        back_label=card_ctx.get("back_label"),
    )
