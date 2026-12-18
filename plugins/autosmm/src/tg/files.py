"""Telegram UI workflows for backups, imports/uploads, log exports, and data cleanup."""

from __future__ import annotations

import io
import json
import os
import threading
from datetime import datetime
from typing import Any, Tuple

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..storage import db_inbox
from ..storage.backups import _create_full_backup, _restore_backup_wrapper
from ..storage.storage import (
    CONFIG_LOCK,
    ORDERS_LOCK,
    STATE_LOCK,
    read_log_export_bytes,
    wipe_all_autosmm_data,
)
from .common import (
    STATE_RESTORE_BACKUP,
    _clear_navigation_states,
    _clear_step_handler,
    _clear_tg_state,
    _extract_call_ids,
    _is_authorized_tg_user,
    _safe_answer_callback,
    _safe_edit_message_text,
    _set_tg_state,
    h,
    register_navigation_target,
    send_tg_notification,
)

MAX_BACKUP_UPLOAD_BYTES = 20 * 1024 * 1024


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


def _render_files_menu(call: types.CallbackQuery) -> None:
    chat_id, message_id, user_id = _extract_call_ids(call)
    if chat_id is None:
        return
    _clear_step_handler(chat_id)
    _clear_navigation_states(chat_id)
    _clear_tg_state(chat_id, user_id)

    try:
        dead_count = int(db_inbox.get_inbox_counts().get("dead_letter", 0))
    except Exception:
        dead_count = 0
    dead_label = f"📥 Очередь сбоев ({dead_count})" if dead_count > 0 else "📥 Очередь сбоев"

    txt_ = (
        "<b>📁 Бэкап / файлы AutoSMM</b>\n\n"
        "Здесь можно сохранить данные, загрузить бэкап, выгрузить логи или очистить данные AutoSMM."
    )
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(
        InlineKeyboardButton("📤 Экспорт бэкапа", callback_data="asmm:full_backup_prompt"),
        InlineKeyboardButton("📥 Загрузка бэкапа", callback_data="asmm:restore_backup_prompt"),
        InlineKeyboardButton("📝 Логи", callback_data="asmm:export_errors"),
        InlineKeyboardButton(dead_label, callback_data="asmm:inbox_dead_letters"),
        InlineKeyboardButton("🧹 Очистка AutoSMM", callback_data="asmm:cleanup_menu"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:return_to_settings"),
    )
    if message_id is not None:
        _safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def files_menu(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    _render_files_menu(call)


def files_menu_callback(call: types.CallbackQuery) -> None:
    files_menu(call)


def _delete_autosmm_data_for_chat(chat_id: int) -> None:
    """Полная очистка данных AutoSMM для указанного чата после аварийного бэкапа."""
    with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
        try:
            backup_path = _create_full_backup(reason="before_delete")
        except Exception as ex:
            rt.logger.exception(f"Не удалось создать аварийный бэкап перед очисткой: {ex}")
            backup_path = None
        if backup_path:
            rt.STATE.running = False
            removed, failed = wipe_all_autosmm_data()
        else:
            removed, failed = 0, []
    if not backup_path:
        rt.STATE.bot.send_message(
            chat_id,
            "❌ Не удалось создать аварийный бэкап. Очистка отменена.",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        return

    try:
        with open(backup_path, "rb") as backup_file:
            if os.fstat(backup_file.fileno()).st_size <= MAX_BACKUP_UPLOAD_BYTES:
                rt.STATE.bot.send_document(chat_id, backup_file, caption="Аварийный бэкап AutoSMM перед очисткой")
    except Exception as ex:
        rt.logger.warning(f"Не удалось отправить аварийный бэкап пользователю: {ex}")

    filename = os.path.basename(backup_path)
    if failed:
        failed_names = ", ".join(os.path.basename(f) for f in failed)
        txt = (
            f"⚠️ Данные AutoSMM частично очищены (удалено файлов: {removed}).\n\n"
            f"Не удалось удалить занятые файлы:\n<code>{h(failed_names)}</code>\n\n"
            f"Перед очисткой создан аварийный бэкап:\n<code>{h(filename)}</code>\n\n"
            f"Остановите или перезапустите Cardinal, чтобы освободить заблокированные файлы."
        )
    else:
        txt = f"✅ Данные AutoSMM очищены.\n\nПеред очисткой создан аварийный бэкап:\n<code>{h(filename)}</code>\n\nРекомендуется перезапустить Cardinal."
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("◀️ В меню", callback_data="asmm:return_to_settings"))
    rt.STATE.bot.send_message(chat_id, txt, reply_markup=kb, parse_mode="HTML")


def auto_smm_delete(message: types.Message) -> None:
    """Полная очистка данных AutoSMM после аварийного бэкапа."""
    _delete_autosmm_data_for_chat(message.chat.id)


def full_backup_prompt(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    chat_id, message_id, _ = _extract_call_ids(call)
    if chat_id is None or message_id is None:
        return
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(
        InlineKeyboardButton("📤 Создать бэкап", callback_data="asmm:full_backup_confirm"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"),
    )
    txt_ = (
        "⚠️ <b>Экспорт бэкапа AutoSMM</b>\n\n"
        "Бэкап содержит настройки AutoSMM, лоты, заказы, разрешённые сайты и техническое состояние плагина.\n\n"
        "Также внутри могут быть API-ключи панелей.\n\n"
        "Не отправляйте этот файл посторонним."
    )
    _safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


def full_backup_confirm(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    chat_id, _, _ = _extract_call_ids(call)
    if chat_id is None:
        return
    try:
        backup_path = _create_full_backup(reason="manual_export")
    except Exception as ex:
        rt.logger.exception(f"Не удалось создать ручной бэкап AutoSMM: {ex}")
        backup_path = None
    if not backup_path:
        rt.STATE.bot.send_message(
            chat_id,
            "❌ Не удалось создать бэкап AutoSMM.",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        files_menu(call)
        return
    try:
        with open(backup_path, "rb") as backup_file:
            if os.fstat(backup_file.fileno()).st_size <= MAX_BACKUP_UPLOAD_BYTES:
                rt.STATE.bot.send_document(chat_id, backup_file, caption="Бэкап AutoSMM")
            else:
                rt.STATE.bot.send_message(
                    chat_id,
                    f"Бэкап превышает лимит загрузки 20 МиБ. Копия сохранена локально: <code>{h(os.path.basename(backup_path))}</code>.",
                    reply_markup=_files_back_kb(),
                    parse_mode="HTML",
                )
    except Exception as ex:
        rt.STATE.bot.send_message(
            chat_id,
            f"❌ Не удалось отправить бэкап: {h(ex)}",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
    files_menu(call)


def restore_backup_prompt(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    chat_id, message_id, user_id = _extract_call_ids(call)
    if chat_id is None:
        return
    _clear_step_handler(chat_id)
    _clear_navigation_states(chat_id)
    if user_id is not None and message_id is not None:
        _set_tg_state(
            chat_id,
            message_id,
            user_id,
            STATE_RESTORE_BACKUP,
        )
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"))
    txt_ = (
        "📥 <b>Загрузка бэкапа AutoSMM</b>\n\n"
        "Отправьте JSON-файл бэкапа AutoSMM.\n\n"
        "Перед загрузкой AutoSMM создаст аварийный бэкап текущих данных."
    )
    if message_id is not None:
        _safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def autosmm_cleanup_menu(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    chat_id, message_id, _ = _extract_call_ids(call)
    if chat_id is None or message_id is None:
        return
    _clear_step_handler(chat_id)
    _clear_navigation_states(chat_id)
    txt_ = (
        "🧹 <b>Очистка AutoSMM</b>\n\n"
        "Выберите, что нужно очистить.\n\n"
        "Перед очисткой данных AutoSMM будет создан аварийный бэкап."
    )
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(
        InlineKeyboardButton("🧹 Очистить данные AutoSMM", callback_data="asmm:full_delete_prompt"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"),
    )
    _safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


def full_autosmm_delete_prompt(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    chat_id, message_id, _ = _extract_call_ids(call)
    if chat_id is None or message_id is None:
        return
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(
        InlineKeyboardButton("✅ Да, очистить", callback_data="asmm:full_delete_confirm"),
        InlineKeyboardButton("◀️ Назад", callback_data="asmm:cleanup_menu"),
    )
    txt_ = (
        "⚠️ <b>Очистить данные AutoSMM?</b>\n\n"
        "Будут удалены:\n"
        "• настройки лотов;\n"
        "• история заказов;\n"
        "• состояние заказов;\n"
        "• разрешённые сайты;\n"
        "• состояние плагина.\n\n"
        "Перед удалением AutoSMM создаст аварийный бэкап."
    )
    _safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


def full_autosmm_delete_confirm(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    chat_id, message_id, _ = _extract_call_ids(call)
    if chat_id is None:
        return
    if message_id is not None:
        try:
            _safe_edit_message_text(
                "⏳ <b>Выполняю очистку данных AutoSMM...</b>",
                chat_id,
                message_id,
                parse_mode="HTML",
            )
        except Exception as exc:
            rt.logger.debug(f"Could not clear cleanup confirmation keyboard: {exc}")

    _delete_autosmm_data_for_chat(chat_id)


def _send_log_file_async(chat_id: int, caption_prefix: str, on_empty_text: str = "Логи пока не найдены.") -> None:
    def _worker() -> None:
        for handler in list(rt.logger.handlers):
            try:
                handler.flush()
            except Exception as flush_exc:
                rt.logger.debug(f"Не удалось сбросить буфер обработчика логов: {flush_exc}")

        log_path = rt.PATHS.log_path
        if not os.path.exists(log_path) or os.path.getsize(log_path) == 0:
            try:
                rt.STATE.bot.send_message(chat_id, h(on_empty_text), reply_markup=_files_back_kb(), parse_mode="HTML")
            except Exception as exc:
                rt.logger.debug(f"Failed notifying empty logs to chat {chat_id}: {exc}")
            return

        try:
            filename, data_bytes, size_kb = read_log_export_bytes()
            full_caption = (
                f"{caption_prefix}\n"
                f"📊 Размер: {size_kb} КБ\n"
                f"⏱️ Время: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            buffer = io.BytesIO(data_bytes)
            buffer.name = filename
            rt.STATE.bot.send_document(chat_id, buffer, caption=full_caption, parse_mode="HTML")
            rt.logger.debug(f"[LOG EXPORT] Log document sent to chat_id={chat_id}")
        except Exception as ex:
            rt.logger.error(f"[LOG EXPORT ERROR] chat_id={chat_id}: {ex}")
            try:
                rt.STATE.bot.send_message(
                    chat_id,
                    f"❌ Ошибка отправки лог-файла: {h(ex)}",
                    reply_markup=_files_back_kb(),
                    parse_mode="HTML",
                )
            except Exception as notify_exc:
                rt.logger.debug(f"Failed sending log export error to chat {chat_id}: {notify_exc}")

    threading.Thread(target=_worker, daemon=True).start()


def export_errors(call: types.CallbackQuery) -> None:
    chat_id, _, _ = _extract_call_ids(call)
    if chat_id is None:
        _safe_answer_callback(call)
        return
    _send_log_file_async(chat_id, "📝 <b>Логи AutoSMM</b>", on_empty_text="Логи ошибок пока не найдены.")
    _safe_answer_callback(call, "Логи отправляются...")
    _render_files_menu(call)


def _files_back_kb() -> InlineKeyboardMarkup:
    kb_ = InlineKeyboardMarkup()
    kb_.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"))
    return kb_


def _receive_tg_json_document(message: types.Message, *, context_label: str) -> Tuple[bool, Any]:
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    user_id = getattr(getattr(message, "from_user", None), "id", None)

    if not _is_authorized_tg_user(user_id):
        rt.logger.warning(f"Отклонена неавторизованная загрузка {context_label}: user_id={user_id}")
        return False, None

    document = getattr(message, "document", None)
    if document is None:
        rt.STATE.bot.send_message(chat_id, "❌ Отправьте JSON-файл документом.", reply_markup=_files_back_kb(), parse_mode="HTML")
        return False, None

    file_size = getattr(document, "file_size", None)
    if isinstance(file_size, int) and file_size > MAX_BACKUP_UPLOAD_BYTES:
        rt.STATE.bot.send_message(
            chat_id,
            "❌ Файл бэкапа слишком большой (лимит 20 МБ).",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        return False, None

    _clear_tg_state(chat_id, user_id)

    try:
        file_info = rt.STATE.bot.get_file(document.file_id)
        downloaded_file = rt.STATE.bot.download_file(file_info.file_path)
        if len(downloaded_file) > MAX_BACKUP_UPLOAD_BYTES:
            rt.STATE.bot.send_message(chat_id, "Файл бэкапа превышает лимит 20 МиБ.", reply_markup=_files_back_kb())
            return False, None
        data = json.loads(downloaded_file.decode("utf-8"))
        return True, data
    except json.JSONDecodeError as e:
        rt.STATE.bot.send_message(
            chat_id,
            f"❌ Ошибка: не удалось считать {h(context_label)}. Проверьте JSON. ({h(e)})",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        rt.logger.error(f"Ошибка декодирования JSON ({context_label}): {e}")
        return False, None
    except Exception as e:
        rt.STATE.bot.send_message(
            chat_id,
            f"❌ Произошла ошибка при загрузке {h(context_label)}: {h(e)}",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        rt.logger.error(f"Ошибка загрузки документа ({context_label}): {e}")
        return False, None


def handle_backup_restore_upload(message: types.Message) -> None:
    """Process uploaded AutoSMM backup JSON document for authorized TG state sessions."""
    ok, data = _receive_tg_json_document(message, context_label="файла бэкапа")
    if not ok:
        return

    try:
        _ok, result_text = _restore_backup_wrapper(data)
        rt.STATE.bot.send_message(message.chat.id, h(result_text), reply_markup=_files_back_kb(), parse_mode="HTML")
    except Exception as e:
        rt.STATE.bot.send_message(
            message.chat.id,
            f"❌ Произошла ошибка при восстановлении бэкапа: {h(e)}",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        rt.logger.error(f"Неизвестная ошибка при восстановлении бэкапа: {e}")


def _render_inbox_dead_letters(call: types.CallbackQuery) -> None:
    chat_id, message_id, user_id = _extract_call_ids(call)
    if chat_id is None:
        return
    _clear_step_handler(chat_id)
    _clear_navigation_states(chat_id)
    _clear_tg_state(chat_id, user_id)

    try:
        counts = db_inbox.get_inbox_counts()
        items = db_inbox.list_dead_letter_inbox_events(limit=10)
    except Exception as exc:
        rt.logger.warning(f"Не удалось прочитать event_inbox: {exc}")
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
        _safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def inbox_dead_letters_menu(call: types.CallbackQuery) -> None:
    _safe_answer_callback(call)
    _render_inbox_dead_letters(call)


def inbox_requeue_all_callback(call: types.CallbackQuery) -> None:
    requeued = db_inbox.requeue_all_dead_letter_events()
    if requeued > 0 and rt.STATE.cardinal_instance is not None and rt.STATE.running:
        def _run_replay(cardinal_ref: Any) -> None:
            try:
                from ..core.funpay_events import replay_pending_inbox_events

                replay_pending_inbox_events(cardinal_ref)
            except Exception as exc:
                rt.logger.warning(f"Повторная обработка dead_letter завершилась с ошибкой: {exc}")

        worker = threading.Thread(
            target=_run_replay,
            args=(rt.STATE.cardinal_instance,),
            daemon=True,
            name="autosmm-inbox-requeue",
        )
        rt.register_background_thread(worker)
        worker.start()

    _safe_answer_callback(
        call,
        f"Возвращено в очередь: {requeued}" if requeued > 0 else "Нет событий для повтора",
    )
    _render_inbox_dead_letters(call)


def inbox_clear_dead_callback(call: types.CallbackQuery) -> None:
    removed = db_inbox.clear_dead_letter_events()
    _safe_answer_callback(
        call,
        f"Удалено из dead_letter: {removed}" if removed > 0 else "Очередь сбоев уже пуста",
    )
    _render_inbox_dead_letters(call)


register_navigation_target("asmm:files_menu", files_menu)
register_navigation_target("asmm:inbox_dead_letters", inbox_dead_letters_menu)
