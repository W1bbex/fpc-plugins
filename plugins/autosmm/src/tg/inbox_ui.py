"""Dead-letter event inbox notifications and Telegram inspection/replay callbacks."""

from __future__ import annotations

import threading
from typing import Any

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..services.tg_delivery import send_tg_notification, truncate_telegram_message
from ..storage.storage import (
    clear_dead_letter_events,
    get_inbox_counts,
    list_dead_letter_inbox_events,
    requeue_all_dead_letter_events,
)
from .common import (
    clear_navigation_states,
    clear_step_handler,
    clear_tg_state,
    extract_call_ids,
    h,
    register_navigation_target,
    safe_answer_callback,
    safe_edit_message_text,
)

_REPLAY_IN_FLIGHT_LOCK = threading.Lock()


def _clip_raw(value: Any, limit: int) -> str:
    raw = str(value or "")
    return raw if len(raw) <= limit else raw[: max(1, limit - 1)].rstrip() + "…"


def send_dead_letter_notification(chat_id: Any, event_key: str, error_text: str) -> None:
    """Send a Telegram alert with a button to open the dead-letter inbox screen."""
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("📥 Очередь сбоев", callback_data="asmm:inbox_dead_letters"))
    clipped_key = _clip_raw(event_key, 120)
    clipped = _clip_raw(error_text or "неизвестная ошибка", 250)
    text = truncate_telegram_message(
        "⚠️ <b>Событие перемещено в dead_letter</b>\n\n"
        f"Ключ: <code>{h(clipped_key)}</code>\n"
        f"Причина: <code>{h(clipped)}</code>\n\n"
        "Откройте «📁 Бэкап / файлы → 📥 Очередь сбоев», чтобы повторить или очистить событие.",
        parse_mode="HTML",
    )
    send_tg_notification(chat_id, text, reply_markup=kb, parse_mode="HTML")


def _render_inbox_dead_letters(call: types.CallbackQuery) -> None:
    chat_id, message_id, user_id = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    clear_tg_state(chat_id, user_id)

    try:
        counts = get_inbox_counts()
        items = list_dead_letter_inbox_events(limit=10)
    except Exception as exc:
        rt.logger.warning(f"Failed reading event_inbox: {exc}")
        counts = {"pending": 0, "dead_letter": 0}
        items = []

    pending_cnt = int(counts.get("pending", 0))
    dead_cnt = int(counts.get("dead_letter", 0))
    lines = [
        "<b>📥 Очередь сбоев AutoSMM (event_inbox)</b>",
        "",
        f"В ожидании (pending): <code>{h(pending_cnt)}</code>",
        f"Сбои (dead_letter): <code>{h(dead_cnt)}</code>",
    ]
    if not items:
        lines.extend(["", "✅ Событий в <code>dead_letter</code> сейчас нет."])
    else:
        lines.append("")
        for idx, item in enumerate(items, start=1):
            err_preview = _clip_raw(item.get("last_error") or "без описания", 100)
            ev_type = _clip_raw(item.get("event_type"), 40)
            ev_key = _clip_raw(item.get("event_key"), 120)
            lines.append(
                f"{idx}. <code>{h(ev_type)}</code> · "
                f"<code>{h(ev_key)}</code> (попыток: {h(item.get('attempts'))})\n"
                f"   <i>{h(err_preview)}</i>"
            )
    txt_ = truncate_telegram_message("\n".join(lines), parse_mode="HTML")

    kb_ = InlineKeyboardMarkup(row_width=1)
    if items:
        kb_.add(
            InlineKeyboardButton("🔁 Повторить все", callback_data="asmm:inbox_requeue_all"),
            InlineKeyboardButton("🗑️ Очистить dead_letter", callback_data="asmm:inbox_clear_dead"),
        )
    kb_.add(
        InlineKeyboardButton("🔄 Обновить", callback_data="asmm:inbox_dead_letters"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"),
    )
    if message_id is not None:
        safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def inbox_dead_letters_menu(call: types.CallbackQuery) -> None:
    """Open the dead-letter inbox screen."""
    safe_answer_callback(call)
    _render_inbox_dead_letters(call)


def inbox_requeue_all_callback(call: types.CallbackQuery) -> None:
    """Requeue dead-letter inbox events and trigger a deduplicated background replay if running."""
    requeued = requeue_all_dead_letter_events()
    if requeued > 0 and rt.STATE.cardinal_instance is not None and rt.STATE.running:
        if _REPLAY_IN_FLIGHT_LOCK.acquire(blocking=False):
            def _run_replay(cardinal_ref: Any) -> None:
                try:
                    from ..core.funpay_events import replay_pending_inbox_events

                    replay_pending_inbox_events(cardinal_ref)
                except Exception as exc:
                    rt.logger.warning(f"Dead-letter replay failed: {exc}")
                finally:
                    _REPLAY_IN_FLIGHT_LOCK.release()

            worker = threading.Thread(
                target=_run_replay,
                args=(rt.STATE.cardinal_instance,),
                daemon=True,
                name="autosmm-inbox-requeue",
            )
            rt.register_background_thread(worker)
            try:
                worker.start()
            except Exception:
                _REPLAY_IN_FLIGHT_LOCK.release()
                raise

    safe_answer_callback(
        call,
        f"Возвращено в очередь: {requeued}" if requeued > 0 else "Нет событий для повтора",
    )
    _render_inbox_dead_letters(call)


def inbox_clear_dead_callback(call: types.CallbackQuery) -> None:
    """Ask for explicit confirmation showing the current dead_letter count before clearing."""
    chat_id, message_id, _user_id = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    try:
        dead_cnt = int(get_inbox_counts().get("dead_letter", 0))
    except Exception as exc:
        rt.logger.warning(f"Failed reading event_inbox counts: {exc}")
        safe_answer_callback(call, "Не удалось прочитать очередь сбоев", show_alert=True)
        return
    if dead_cnt <= 0:
        safe_answer_callback(call, "Очередь сбоев уже пуста")
        _render_inbox_dead_letters(call)
        return
    safe_answer_callback(call)
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(
        InlineKeyboardButton(
            f"✅ Да, удалить ({dead_cnt})",
            callback_data=f"asmm:inbox_clear_dead_confirm:{dead_cnt}",
        ),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:inbox_dead_letters"),
    )
    txt_ = (
        "⚠️ <b>Очистить dead_letter?</b>\n\n"
        f"Будет безвозвратно удалено событий: <b>{dead_cnt} шт.</b>\n\n"
        "Если за это время появятся новые сбои, подтверждение потребует повторного открытия экрана."
    )
    if message_id is not None:
        safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def inbox_clear_dead_confirm_callback(call: types.CallbackQuery) -> None:
    """Clear dead_letter events only if the current count still matches the confirmed snapshot."""
    data = str(getattr(call, "data", "") or "")
    _, _, raw_count = data.partition("asmm:inbox_clear_dead_confirm:")
    expected_count: int | None = None
    if raw_count.isascii() and raw_count.isdigit():
        expected_count = int(raw_count)
    try:
        current_count = int(get_inbox_counts().get("dead_letter", 0))
    except Exception as exc:
        rt.logger.warning(f"Failed reading event_inbox counts: {exc}")
        safe_answer_callback(call, "Не удалось прочитать очередь сбоев", show_alert=True)
        return
    if expected_count is None or current_count != expected_count:
        safe_answer_callback(call, "Список сбоев изменился. Подтвердите очистку заново.", show_alert=True)
        _render_inbox_dead_letters(call)
        return
    removed = clear_dead_letter_events()
    safe_answer_callback(
        call,
        f"Удалено из dead_letter: {removed}" if removed > 0 else "Очередь сбоев уже пуста",
    )
    _render_inbox_dead_letters(call)


register_navigation_target("asmm:inbox_dead_letters", inbox_dead_letters_menu)
