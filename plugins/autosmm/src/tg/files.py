"""Telegram UI workflows for backups, imports/uploads, log exports, and data cleanup."""

from __future__ import annotations

import io
import json
import os
import threading
from datetime import datetime
from typing import Any

from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import runtime as rt
from ..services.tg_delivery import truncate_telegram_message
from ..storage.backups import create_full_backup, restore_backup_wrapper
from ..storage.maintenance import read_log_export_bytes, wipe_all_autosmm_data
from ..storage.storage import (
    CONFIG_LOCK,
    ORDERS_LOCK,
    STATE_LOCK,
    get_inbox_counts,
)
from .common import (
    STATE_RESTORE_BACKUP,
    clear_navigation_states,
    clear_step_handler,
    clear_tg_state,
    extract_call_ids,
    h,
    is_authorized_tg_user,
    register_navigation_target,
    safe_answer_callback,
    safe_edit_message_text,
    set_tg_state,
)
from .inbox_ui import (
    inbox_clear_dead_callback as inbox_clear_dead_callback,
)
from .inbox_ui import (
    inbox_clear_dead_confirm_callback as inbox_clear_dead_confirm_callback,
)
from .inbox_ui import (
    inbox_dead_letters_menu as inbox_dead_letters_menu,
)
from .inbox_ui import (
    inbox_requeue_all_callback as inbox_requeue_all_callback,
)
from .inbox_ui import (
    send_dead_letter_notification as send_dead_letter_notification,
)

MAX_BACKUP_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_LOG_EXPORT_BYTES = 50 * 1024 * 1024


def _render_files_menu(call: types.CallbackQuery) -> None:
    chat_id, message_id, user_id = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    clear_tg_state(chat_id, user_id)

    try:
        dead_count = int(get_inbox_counts().get("dead_letter", 0))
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
        safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)


def files_menu(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    _render_files_menu(call)


def files_menu_callback(call: types.CallbackQuery) -> None:
    files_menu(call)


def _delete_autosmm_data_for_chat(chat_id: int) -> None:
    """Wipe all AutoSMM data for the specified chat after creating an emergency backup."""
    # Create emergency backup outside storage locks so fsync/pruning do not stall writers.
    try:
        backup_path = create_full_backup(reason="before_delete")
    except Exception as ex:
        rt.logger.exception(f"Failed to create emergency backup before wipe: {ex}")
        backup_path = None
    if backup_path:
        rt.STATE.running = False
        rt.STATE.stop_event.set()
        rt.join_background_threads(timeout=2.0)
        with CONFIG_LOCK, ORDERS_LOCK, STATE_LOCK:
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
        rt.logger.warning(f"Failed to send emergency backup to user: {ex}")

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
    """Wipe all AutoSMM data after creating an emergency backup."""
    _delete_autosmm_data_for_chat(message.chat.id)


def full_backup_prompt(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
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
    safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


def full_backup_confirm(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, _, _ = extract_call_ids(call)
    if chat_id is None:
        return
    try:
        backup_path = create_full_backup(reason="manual_export")
    except Exception as ex:
        rt.logger.exception(f"Failed to create manual AutoSMM backup: {ex}")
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
                    f"Бэкап превышает лимит загрузки 20 МБ. Копия сохранена локально: <code>{h(os.path.basename(backup_path))}</code>.",
                    reply_markup=_files_back_kb(),
                    parse_mode="HTML",
                )
    except Exception as ex:
        rt.logger.error(f"Failed to send manual AutoSMM backup: {ex}")
        rt.STATE.bot.send_message(
            chat_id,
            "❌ Не удалось отправить бэкап. Подробности записаны в лог.",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
    files_menu(call)


def restore_backup_prompt(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, user_id = extract_call_ids(call)
    if chat_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
    if user_id is None:
        err_txt = "❌ Не удалось определить пользователя для загрузки бэкапа."
        if message_id is not None:
            safe_edit_message_text(err_txt, chat_id, message_id, parse_mode="HTML", reply_markup=_files_back_kb())
        else:
            rt.STATE.bot.send_message(chat_id, err_txt, parse_mode="HTML", reply_markup=_files_back_kb())
        return
    kb_ = InlineKeyboardMarkup(row_width=1)
    kb_.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"))
    txt_ = (
        "📥 <b>Загрузка бэкапа AutoSMM</b>\n\n"
        "Отправьте JSON-файл бэкапа AutoSMM.\n\n"
        "Перед загрузкой AutoSMM создаст аварийный бэкап текущих данных."
    )
    if message_id is not None:
        set_tg_state(chat_id, message_id, user_id, STATE_RESTORE_BACKUP)
        safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)
    else:
        sent = rt.STATE.bot.send_message(chat_id, txt_, parse_mode="HTML", reply_markup=kb_)
        sent_id = getattr(sent, "message_id", None)
        if isinstance(sent_id, int):
            set_tg_state(chat_id, sent_id, user_id, STATE_RESTORE_BACKUP)


def autosmm_cleanup_menu(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None or message_id is None:
        return
    clear_step_handler(chat_id)
    clear_navigation_states(chat_id)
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
    safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


def full_autosmm_delete_prompt(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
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
    safe_edit_message_text(txt_, chat_id, message_id, parse_mode="HTML", reply_markup=kb_)


def full_autosmm_delete_confirm(call: types.CallbackQuery) -> None:
    safe_answer_callback(call)
    chat_id, message_id, _ = extract_call_ids(call)
    if chat_id is None:
        return
    if message_id is not None:
        try:
            safe_edit_message_text(
                "⏳ <b>Выполняю очистку данных AutoSMM...</b>",
                chat_id,
                message_id,
                parse_mode="HTML",
            )
        except Exception as exc:
            rt.logger.debug(f"Could not clear cleanup confirmation keyboard: {exc}")

    _delete_autosmm_data_for_chat(chat_id)


def send_log_file_async(chat_id: int, caption_prefix: str, on_empty_text: str = "Логи пока не найдены.") -> None:
    def _worker() -> None:
        for handler in list(rt.logger.handlers):
            try:
                handler.flush()
            except Exception as flush_exc:
                rt.logger.debug(f"Failed to flush log handler buffer: {flush_exc}")

        log_path = rt.PATHS.log_path
        if not os.path.exists(log_path) or os.path.getsize(log_path) == 0:
            try:
                rt.STATE.bot.send_message(chat_id, h(on_empty_text), reply_markup=_files_back_kb(), parse_mode="HTML")
            except Exception as exc:
                rt.logger.debug(f"Failed notifying empty logs to chat {chat_id}: {exc}")
            return

        try:
            if os.path.getsize(log_path) > MAX_LOG_EXPORT_BYTES:
                rt.STATE.bot.send_message(
                    chat_id,
                    "❌ Файл логов превышает лимит Telegram (50 МБ).",
                    reply_markup=_files_back_kb(),
                    parse_mode="HTML",
                )
                return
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
                    "❌ Ошибка отправки лог-файла. Подробности записаны в лог.",
                    reply_markup=_files_back_kb(),
                    parse_mode="HTML",
                )
            except Exception as notify_exc:
                rt.logger.debug(f"Failed sending log export error to chat {chat_id}: {notify_exc}")

    worker = threading.Thread(target=_worker, daemon=True, name="autosmm-log-export")
    rt.register_background_thread(worker)
    worker.start()


def export_errors(call: types.CallbackQuery) -> None:
    chat_id, _, _ = extract_call_ids(call)
    if chat_id is None:
        safe_answer_callback(call)
        return
    send_log_file_async(chat_id, "📝 <b>Логи AutoSMM</b>", on_empty_text="Логи ошибок пока не найдены.")
    safe_answer_callback(call, "Логи отправляются...")
    _render_files_menu(call)


def _files_back_kb() -> InlineKeyboardMarkup:
    kb_ = InlineKeyboardMarkup()
    kb_.add(InlineKeyboardButton("◀️ Назад", callback_data="asmm:files_menu"))
    return kb_


def _receive_tg_json_document(message: types.Message, *, context_label: str) -> tuple[bool, Any]:
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    user_id = getattr(getattr(message, "from_user", None), "id", None)

    if not is_authorized_tg_user(user_id):
        rt.logger.warning(f"Rejected unauthorized upload ({context_label}): user_id={user_id}")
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

    try:
        file_info = rt.STATE.bot.get_file(document.file_id)
        downloaded_file = rt.STATE.bot.download_file(file_info.file_path)
        if len(downloaded_file) > MAX_BACKUP_UPLOAD_BYTES:
            rt.STATE.bot.send_message(chat_id, "Файл бэкапа превышает лимит 20 МБ.", reply_markup=_files_back_kb())
            return False, None
        data = json.loads(downloaded_file.decode("utf-8"))
        clear_tg_state(chat_id, user_id)
        return True, data
    except json.JSONDecodeError as e:
        rt.STATE.bot.send_message(
            chat_id,
            f"❌ Ошибка: не удалось считать {h(context_label)}. Проверьте JSON.",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        rt.logger.error(f"JSON decode error ({context_label}): {e}")
        return False, None
    except Exception as e:
        rt.STATE.bot.send_message(
            chat_id,
            f"❌ Произошла ошибка при загрузке {h(context_label)}. Подробности записаны в лог.",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        rt.logger.error(f"Document upload error ({context_label}): {e}")
        return False, None


def handle_backup_restore_upload(message: types.Message) -> None:
    """Process uploaded AutoSMM backup JSON document for authorized TG state sessions."""
    ok, data = _receive_tg_json_document(message, context_label="файла бэкапа")
    if not ok:
        return

    try:
        _ok, result_text = restore_backup_wrapper(data)
        safe_result = truncate_telegram_message(h(result_text), parse_mode="HTML")
        rt.STATE.bot.send_message(message.chat.id, safe_result, reply_markup=_files_back_kb(), parse_mode="HTML")
    except Exception as e:
        rt.STATE.bot.send_message(
            message.chat.id,
            "❌ Произошла ошибка при восстановлении бэкапа. Подробности записаны в лог.",
            reply_markup=_files_back_kb(),
            parse_mode="HTML",
        )
        rt.logger.error(f"Unexpected error restoring backup: {e}")


register_navigation_target("asmm:files_menu", files_menu)
