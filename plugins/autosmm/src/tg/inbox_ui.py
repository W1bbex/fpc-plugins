"""Dead-letter event inbox notifications and Telegram inspection/replay callbacks."""

from __future__ import annotations

import threading
from typing import Any

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..services.tg_delivery import send_tg_notification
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


def send_dead_letter_notification(chat_id: Any, event_key: str, error_text: str) -> None:
    """Send a Telegram alert with a button to open the dead-letter inbox screen."""
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("📥 Очередь сбоев", callback_data="asmm:inbox_dead_letters"))
    clipped = str(error_text or "неизвестная ошибка")[:250]
    text = (
        "⚠️ <b>Событие перемещено в dead_letter</b>\n\n"
        f"Ключ: <code>{h(event_key)}</code>\n"
        f"Причина: <code>{h(clipped)}</code>\n\n"
        "Откройте «📁 Бэкап / файлы → 📥 Очередь сбоев», чтобы повторить или очистить событие."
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
            err_preview = str(item.get("last_error") or "без описания")[:100]
            lines.append(
                f"{idx}. <code>{h(item.get('event_type'))}</code> · "
                f"<code>{h(item.get('event_key'))}</code> (попыток: {h(item.get('attempts'))})\n"
                f"   <i>{h(err_preview)}</i>"
            )
    txt_ = "\n".join(lines)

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
    """Requeue all dead-letter inbox events and trigger background replay if running."""
    requeued = requeue_all_dead_letter_events()
    if requeued > 0 and rt.STATE.cardinal_instance is not None and rt.STATE.running:
        def _run_replay(cardinal_ref: Any) -> None:
            try:
                from ..core.funpay_events import replay_pending_inbox_events

                replay_pending_inbox_events(cardinal_ref)
            except Exception as exc:
                rt.logger.warning(f"Dead-letter replay failed: {exc}")

        worker = threading.Thread(
            target=_run_replay,
            args=(rt.STATE.cardinal_instance,),
            daemon=True,
            name="autosmm-inbox-requeue",
        )
        rt.register_background_thread(worker)
        worker.start()

    safe_answer_callback(
        call,
        f"Возвращено в очередь: {requeued}" if requeued > 0 else "Нет событий для повтора",
    )
    _render_inbox_dead_letters(call)


def inbox_clear_dead_callback(call: types.CallbackQuery) -> None:
    """Clear all dead-letter inbox events and refresh the view."""
    removed = clear_dead_letter_events()
    safe_answer_callback(
        call,
        f"Удалено из dead_letter: {removed}" if removed > 0 else "Очередь сбоев уже пуста",
    )
    _render_inbox_dead_letters(call)


register_navigation_target("asmm:inbox_dead_letters", inbox_dead_letters_menu)
