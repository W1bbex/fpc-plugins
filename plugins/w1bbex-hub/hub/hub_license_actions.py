"""License key input, manual !hub_key command, and trial activation handlers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from telebot.types import CallbackQuery, Message

from . import hub_api
from .catalog import merge_local_plugins
from .runtime import CB_ANSWERED, STOP_EVENT, logger, start_tracked_thread
from .session_state import STATE_AWAIT_INTERVAL, STATE_AWAIT_KEY, HubSessionState
from .storage import load_data, update_data
from .transport import TelegramTransport, is_authorized
from .ui import (
    esc,
    render_activate_key_prompt,
    render_key_activated,
    render_trial_activated,
    render_trial_prompt,
)
from .ui.kit import Btn, KeyboardBuilder


def _resolve_message_id(msg: Any, fallback: Any = None) -> Any:
    mid = getattr(msg, "message_id", None)
    if mid is None:
        mid = getattr(msg, "id", None)
    return mid if mid is not None else fallback


class HubLicenseActions:
    """Handle license key prompts, step messages, !hub_key commands, and trial requests."""

    def __init__(
        self,
        cardinal: Any,
        transport: TelegramTransport,
        session: HubSessionState,
        *,
        on_main_menu: Callable[[CallbackQuery], Any],
        on_main_content: Callable[[Any], tuple[str, Any]],
        on_hub_command: Callable[[Message], None],
        on_safe_refresh: Callable[[Any, Callable[[Any], Any], Callable[[], Any]], None],
        on_interval_input: Callable[..., None],
    ) -> None:
        self.cardinal = cardinal
        self.tg = cardinal.telegram
        self.bot = self.tg.bot
        self.transport = transport
        self.session = session
        self._on_main_menu = on_main_menu
        self._on_main_content = on_main_content
        self._on_hub_command = on_hub_command
        self._on_safe_refresh = on_safe_refresh
        self._on_interval_input = on_interval_input

    def activate_key_handler(self, c: CallbackQuery) -> None:
        src_msg = c.message
        if src_msg is None:
            return
        text, kb = render_activate_key_prompt()
        msg = self.transport.send_html(src_msg.chat.id, text, reply_markup=kb)
        prompt_id = _resolve_message_id(msg)
        self.session.set_step_state(
            self.tg,
            src_msg.chat.id,
            prompt_id if prompt_id is not None else _resolve_message_id(src_msg, 0),
            self.session.step_user_id(c),
            STATE_AWAIT_KEY,
            {"callback": c, "prompt_msg_id": prompt_id},
        )

    def is_hub_step_message(self, message: Message) -> bool:
        if not is_authorized(self.tg, getattr(message, "from_user", None)):
            return False
        chat = getattr(message, "chat", None)
        if chat is None:
            return False
        return self.session.get_step_state(self.tg, chat.id, self.session.step_user_id(message)) is not None

    def handle_step_message(self, message: Message) -> None:
        if not is_authorized(self.tg, getattr(message, "from_user", None)):
            return
        chat_id = message.chat.id
        user_id = self.session.step_user_id(message)
        entry = self.session.get_step_state(self.tg, chat_id, user_id)
        if not entry:
            return
        state = entry.get("state")
        raw_data = entry.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        orig_callback = data.get("callback")
        if orig_callback is None:
            self.session.clear_step_state(self.tg, chat_id, user_id)
            return
        prompt_msg_id = data.get("prompt_msg_id")
        if state == STATE_AWAIT_KEY:
            self.process_key_input(message, orig_callback, prompt_msg_id=prompt_msg_id)
        elif state == STATE_AWAIT_INTERVAL:
            self._on_interval_input(message, orig_callback, prompt_msg_id=prompt_msg_id)

    def _delete_prompt_message(self, chat_id: int, prompt_msg_id: Any) -> None:
        if not prompt_msg_id:
            return
        try:
            self.bot.delete_message(chat_id, prompt_msg_id)
        except Exception:
            logger.debug("Could not delete prompt message %s", prompt_msg_id, exc_info=True)

    def _reprompt_key_input(
        self,
        chat_id: int,
        user_id: int,
        orig_callback: CallbackQuery,
        retry_msg: Any,
        fallback_msg: Message,
    ) -> None:
        retry_id = _resolve_message_id(retry_msg)
        self.session.set_step_state(
            self.tg,
            chat_id,
            retry_id if retry_id is not None else _resolve_message_id(fallback_msg, 0),
            user_id,
            STATE_AWAIT_KEY,
            {"callback": orig_callback, "prompt_msg_id": retry_id},
        )

    def _match_plugin_by_key_prefix(self, key: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        local_raw = load_data().get("installed")
        local = local_raw if isinstance(local_raw, dict) else {}
        plugins = merge_local_plugins(hub_api.get_plugins(), local)
        candidates = sorted(
            (p for p in plugins if p.get("prefix")),
            key=lambda p: len(str(p.get("prefix", ""))),
            reverse=True,
        )
        matched = next((p for p in candidates if key.upper().startswith(str(p["prefix"]).upper())), None)
        return matched, plugins

    def process_key_input(
        self,
        message: Message,
        orig_callback: CallbackQuery,
        *,
        prompt_msg_id: Any = None,
    ) -> None:
        if not is_authorized(self.tg, getattr(message, "from_user", None)):
            return
        chat_id = message.chat.id
        user_id = self.session.step_user_id(message)
        key = message.text.strip() if message.text else ""
        if key.startswith("/"):
            self.session.clear_step_state(self.tg, chat_id, user_id)
            self._delete_prompt_message(chat_id, prompt_msg_id)
            if key.split()[0].split("@")[0].lower() == "/hub":
                self._on_hub_command(message)
            else:
                self.transport.reply_html(message, "Ввод ключа отменён · отправьте команду ещё раз")
            return
        if key.lower() == "отмена":
            self.session.clear_step_state(self.tg, chat_id, user_id)
            self._delete_prompt_message(chat_id, prompt_msg_id)
            self.bot.send_message(chat_id, "Действие отменено.")

            def _send_fresh() -> None:
                text, kb = self._on_main_content(message.from_user)
                self.transport.send_html(chat_id, text, reply_markup=kb)

            self._on_safe_refresh(orig_callback, self._on_main_menu, _send_fresh)
            return
        if not key:
            self._delete_prompt_message(chat_id, prompt_msg_id)
            retry_msg = self.bot.reply_to(message, "Пустой ключ. Попробуйте еще раз или отправьте 'отмена'.")
            self._reprompt_key_input(chat_id, user_id, orig_callback, retry_msg, message)
            return

        matched, plugins = self._match_plugin_by_key_prefix(key)
        if not matched:
            self._delete_prompt_message(chat_id, prompt_msg_id)
            prefixes = "".join(
                f"• <code>{esc(p['prefix'])}...</code> — {esc(p.get('name', ''))}\n"
                for p in plugins
                if p.get("prefix")
            )
            prompt_text = (
                f"<b>Не удалось определить плагин</b>\nПроверьте префикс ключа:\n{prefixes}"
                if prefixes
                else "Каталог недоступен · повторите ввод позже или отправьте «отмена»"
            )
            retry_msg = self.transport.reply_html(message, prompt_text)
            self._reprompt_key_input(chat_id, user_id, orig_callback, retry_msg, message)
            return

        self.session.clear_step_state(self.tg, chat_id, user_id)
        self._delete_prompt_message(chat_id, prompt_msg_id)
        plugin_name = matched["id"]
        plugin_label = str(matched.get("name", plugin_name))
        try:
            update_data(lambda d: d.setdefault("keys", {}).__setitem__(plugin_name, key))
        except OSError as exc:
            logger.exception("Failed saving key for %s: %s", plugin_name, exc)
            self.transport.reply_html(message, "<b>Ошибка сохранения ключа:</b> не удалось записать данные на диск.")
            return

        text, kb = render_key_activated(plugin_name, plugin_label, key)
        self.transport.reply_html(message, text, reply_markup=kb)

    def trial_request(self, c: CallbackQuery, plugin_name: str | None) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")
        p = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None)
        if not p or not plugin_name:
            return self.transport.alert(c, "Плагин не найден")
        if p.get("is_free"):
            return self.transport.alert(c, "Этот плагин бесплатный · пробный ключ не требуется")
        text, kb = render_trial_prompt(p, plugin_name)
        self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb, disable_web_page_preview=True)
        return None

    def _render_trial_error_card(
        self,
        c: CallbackQuery,
        msg_obj: Any,
        plugin_name: str,
        alert_text: str,
        err_text: str,
        *,
        show_retry: bool = False,
    ) -> None:
        if STOP_EVENT.is_set():
            return
        can_edit_card = bool(msg_obj and getattr(msg_obj, "chat", None) and getattr(msg_obj, "id", None))
        is_acked_fn = getattr(self.transport, "is_acked", None)
        already_acked = bool(is_acked_fn(c)) if callable(is_acked_fn) else bool(getattr(c, "_hub_acked", False))
        if not (can_edit_card and already_acked):
            self.transport.alert(c, alert_text)
        if not can_edit_card:
            return
        try:
            builder = KeyboardBuilder(max_columns=1)
            if show_retry:
                builder.row(Btn("🔄 Повторить", f"hub:trial_confirm:{plugin_name}"))
            kb = builder.row(Btn("◀️ К плагину", f"hub:info:{plugin_name}")).build()
            self.transport.edit_html(err_text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            logger.debug("Could not edit prompt card on trial error", exc_info=True)
            if already_acked:
                self.transport.alert(c, alert_text)

    def run_trial_confirm(self, c: CallbackQuery, plugin_name: str, msg_obj: Any, action_key: str) -> None:
        try:
            p = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None)
            plugin_label = str(p.get("name", plugin_name)) if p else plugin_name

            ok, result = hub_api.request_trial_key(self.cardinal, plugin_name, c.from_user)
            if not ok:
                err_text = (
                    f"<b>Не удалось активировать пробный период</b>\n"
                    f"Плагин: <b>{esc(plugin_label)}</b>\n\n"
                    f"Причина: {esc(str(result or 'Неизвестная ошибка сервера.'))}"
                )
                self._render_trial_error_card(c, msg_obj, plugin_name, f"{result}", err_text, show_retry=True)
                return

            try:
                _, saved_key = update_data(lambda d: d.setdefault("keys", {}).setdefault(plugin_name, result))
            except OSError as exc:
                logger.exception("Failed saving trial key for %s: %s", plugin_name, exc)
                err_text = (
                    f"<b>Ошибка сохранения пробного ключа</b>\n"
                    f"Плагин: <b>{esc(plugin_label)}</b>\n\n"
                    f"Ключ получен, но произошла ошибка записи на диск."
                )
                self._render_trial_error_card(
                    c, msg_obj, plugin_name, "Ошибка сохранения пробного ключа на диск.", err_text
                )
                return

            text, kb = render_trial_activated(plugin_name, plugin_label, result)
            if saved_key != result:
                text, kb = render_key_activated(plugin_name, plugin_label, saved_key)
                text += "\n\nСохранён ранее введённый ключ."
            if not STOP_EVENT.is_set():
                self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            logger.exception("Trial request failed for %s", plugin_name)
            if not STOP_EVENT.is_set():
                try:
                    err_text = (
                        "<b>Ошибка запроса пробного доступа</b>\n"
                        "Повторите попытку позже или откройте /hub."
                    )
                    kb = KeyboardBuilder(max_columns=1).row(Btn("◀️ В меню", "hub:main")).build()
                    self.transport.edit_html(err_text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                except Exception:
                    logger.debug("Could not display trial error screen", exc_info=True)
        finally:
            self.session.end_action(action_key)

    def trial_confirm(self, c: CallbackQuery, plugin_name: str | None, *, background: bool = False) -> Any:
        if not plugin_name:
            return self.transport.alert(c, "Некорректный идентификатор плагина")
        msg_obj = getattr(c, "message", None)
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")

        action_key = f"trial:{plugin_name}"
        if not self.session.try_begin_action(action_key):
            return self.transport.alert(c, "Запрос пробного ключа уже выполняется · подождите")

        if background:
            try:
                self.transport.ack(c, "Запрашиваю пробный ключ…")
            except Exception:
                logger.debug("Early callback ack failed for trial:%s", plugin_name, exc_info=True)
            try:
                start_tracked_thread(
                    self.run_trial_confirm,
                    args=(c, plugin_name, msg_obj, action_key),
                    name=f"hub-trial-{plugin_name}",
                )
            except Exception:
                self.session.end_action(action_key)
                raise
            return CB_ANSWERED

        self.run_trial_confirm(c, plugin_name, msg_obj, action_key)
        return None

    def set_key_command(self, message: Message) -> None:
        if not is_authorized(self.tg, getattr(message, "from_user", None)):
            return
        self.session.clear_step_state(self.tg, message.chat.id, self.session.step_user_id(message))
        parts = (message.text or "").strip().split(maxsplit=2)
        if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
            self.transport.reply_html(
                message,
                "Использование: <code>!hub_key [plugin] [key]</code>\nПример: <code>!hub_key autooffline TRIAL-123</code>",
            )
            return

        raw_plugin, key = parts[1].strip(), parts[2].strip()
        catalog = hub_api.get_plugins()
        p = next((x for x in catalog if str(x.get("id") or "").lower() == raw_plugin.lower()), None)
        if p is not None:
            plugin = str(p["id"])
        else:
            installed_map = load_data().get("installed")
            matched_local = (
                next((k for k in installed_map if str(k).lower() == raw_plugin.lower()), None)
                if isinstance(installed_map, dict)
                else None
            )
            plugin = str(matched_local or raw_plugin)
        try:
            update_data(lambda d: d.setdefault("keys", {}).__setitem__(plugin, key))
        except OSError as exc:
            logger.exception("Failed saving manual key for %s: %s", plugin, exc)
            self.transport.reply_html(message, "<b>Ошибка сохранения ключа:</b> не удалось записать данные на диск.")
            return

        plugin_label = str(p.get("name", plugin)) if p else plugin
        text, kb = render_key_activated(plugin, plugin_label, key)
        self.transport.reply_html(message, text, reply_markup=kb)
