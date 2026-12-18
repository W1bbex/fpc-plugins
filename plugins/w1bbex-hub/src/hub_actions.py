"""Hub user action handlers: license activation, plugin install/delete/open, restart, and Hub updates."""

from __future__ import annotations

import os
import threading
import time
from typing import TYPE_CHECKING, Any, Optional

from telebot.types import CallbackQuery, Message

from . import hub_api, installer
from .catalog import merge_local_plugins
from .core import (
    extract_py_plugin_metadata,
    find_loaded_plugin,
    get_disk_hub_pending_version,
    inspect_plugin_state,
    invoke_plugin_command,
)
from .lifecycle import _save_restart_marker
from .runtime import CACHE_LOCK, CB_ANSWERED, PATHS, PLUGINS_CACHE, STOP_EVENT, logger
from .storage import load_data, save_pending_restart, update_data
from .transport import _is_authorized
from .ui import (
    esc,
    render_activate_key_prompt,
    render_catalog_unavailable,
    render_delete_confirm,
    render_delete_result,
    render_hub_update_error,
    render_hub_update_result,
    render_install_result,
    render_key_activated,
    render_missing_key_notice,
    render_restart_in_progress,
    render_trial_activated,
    render_trial_prompt,
)
from .ui.kit import Btn, KeyboardBuilder

if TYPE_CHECKING:
    from .handlers import HubController


class HubActions:
    """Action handler service composed into HubController for installs, keys, trials, and restarts."""

    def __init__(self, hub: HubController) -> None:
        self._hub = hub

    def activate_key_handler(self, c: CallbackQuery) -> None:
        src_msg = c.message
        if src_msg is None:
            return
        text, kb = render_activate_key_prompt()
        msg = self._hub._send_html(src_msg.chat.id, text, reply_markup=kb)
        self._hub._set_hub_state(
            src_msg.chat.id,
            getattr(msg, "id", getattr(src_msg, "id", 0)),
            self._hub._step_user_id(c),
            self._hub.STATE_AWAIT_KEY,
            {"callback": c, "prompt_msg_id": getattr(msg, "id", None)},
        )

    def _is_hub_step_message(self, message: Message) -> bool:
        if not _is_authorized(self._hub.tg, getattr(message, "from_user", None)):
            return False
        chat = getattr(message, "chat", None)
        if chat is None:
            return False
        return self._hub._get_hub_state(chat.id, self._hub._step_user_id(message)) is not None

    def _handle_step_message(self, message: Message) -> None:
        if not _is_authorized(self._hub.tg, getattr(message, "from_user", None)):
            return
        chat_id = message.chat.id
        user_id = self._hub._step_user_id(message)
        entry = self._hub._get_hub_state(chat_id, user_id)
        if not entry:
            return
        state = entry.get("state")
        raw_data = entry.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        orig_callback = data.get("callback")
        if orig_callback is None:
            self._hub._clear_hub_state(chat_id, user_id)
            return
        prompt_msg_id = data.get("prompt_msg_id")
        if state == self._hub.STATE_AWAIT_KEY:
            self._process_key_input(message, orig_callback, prompt_msg_id=prompt_msg_id)
        elif state == self._hub.STATE_AWAIT_INTERVAL:
            self._hub._process_interval_input(message, orig_callback, prompt_msg_id=prompt_msg_id)

    def _delete_prompt_message(self, chat_id: int, prompt_msg_id: Any) -> None:
        if prompt_msg_id:
            try:
                self._hub.bot.delete_message(chat_id, prompt_msg_id)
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
        self._hub._set_hub_state(
            chat_id,
            getattr(retry_msg, "id", getattr(fallback_msg, "id", 0)),
            user_id,
            self._hub.STATE_AWAIT_KEY,
            {"callback": orig_callback, "prompt_msg_id": getattr(retry_msg, "id", None)},
        )

    def _match_plugin_by_key_prefix(self, key: str) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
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

    def _process_key_input(
        self,
        message: Message,
        orig_callback: CallbackQuery,
        *,
        prompt_msg_id: Any = None,
    ) -> None:
        if not _is_authorized(self._hub.tg, getattr(message, "from_user", None)):
            return
        chat_id = message.chat.id
        user_id = self._hub._step_user_id(message)
        key = message.text.strip() if message.text else ""
        if key.startswith("/"):
            self._hub._clear_hub_state(chat_id, user_id)
            self._delete_prompt_message(chat_id, prompt_msg_id)
            if key.split()[0].split("@")[0].lower() == "/hub":
                self._hub.hub_command(message)
            else:
                self._hub._reply_html(message, "Ввод ключа отменён · отправьте команду ещё раз")
            return
        if key.lower() == "отмена":
            self._hub._clear_hub_state(chat_id, user_id)
            self._delete_prompt_message(chat_id, prompt_msg_id)
            self._hub.bot.send_message(chat_id, "Действие отменено.")

            def _send_fresh() -> None:
                text, kb = self._hub._main_content(message.from_user)
                self._hub._send_html(chat_id, text, reply_markup=kb)

            self._hub._safe_refresh_callback_screen(orig_callback, self._hub.main_menu, _send_fresh)
            return
        if not key:
            self._delete_prompt_message(chat_id, prompt_msg_id)
            retry_msg = self._hub.bot.reply_to(message, "Пустой ключ. Попробуйте еще раз или отправьте 'отмена'.")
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
            retry_msg = self._hub._reply_html(message, prompt_text)
            self._reprompt_key_input(chat_id, user_id, orig_callback, retry_msg, message)
            return

        self._hub._clear_hub_state(chat_id, user_id)
        self._delete_prompt_message(chat_id, prompt_msg_id)
        plugin_name = matched["id"]
        plugin_label = str(matched.get("name", plugin_name))
        try:
            update_data(lambda d: d.setdefault("keys", {}).__setitem__(plugin_name, key))
        except OSError as exc:
            logger.exception("Failed saving key for %s: %s", plugin_name, exc)
            self._hub._reply_html(message, "<b>Ошибка сохранения ключа:</b> не удалось записать данные на диск.")
            return

        text, kb = render_key_activated(plugin_name, plugin_label, key)
        self._hub._reply_html(message, text, reply_markup=kb)

    @staticmethod
    def _record_install_restart_marker(
        chat_id: Any,
        plugin_name: str,
        plugin_label: str,
        plugin_info: Optional[dict[str, Any]],
        was_installed: bool,
    ) -> None:
        after_installed = load_data().get("installed")
        after_entry = after_installed.get(plugin_name) if isinstance(after_installed, dict) else None
        if not isinstance(after_entry, dict):
            after_entry = {}
        _save_restart_marker(
            action="update" if was_installed else "install",
            chat_id=chat_id,
            plugin_id=plugin_name,
            plugin_name=plugin_label,
            target_version=str(after_entry.get("version") or (plugin_info or {}).get("latest_version") or ""),
            expected_uuid=str((plugin_info or {}).get("uuid") or ""),
        )

    def _run_install_plugin(
        self,
        c: CallbackQuery,
        plugin_name: str,
        msg_obj: Any,
        action_key: str,
        *,
        background: bool = False,
        catalog: Optional[list[dict[str, Any]]] = None,
        confirmed_version: Optional[str] = None,
    ) -> None:
        def _can_edit() -> bool:
            return not background or not STOP_EVENT.is_set()

        try:
            catalog = catalog if catalog is not None else hub_api.get_plugins()
            plugin_info = next((x for x in catalog if x.get("id") == plugin_name), None)
            plugin_label = str(plugin_info.get("name", plugin_name)) if plugin_info else plugin_name
            is_free = bool(plugin_info.get("is_free")) if plugin_info else False

            data = load_data()
            raw_installed = data.get("installed")
            installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
            was_installed = plugin_name in installed
            key = (data.get("keys") or {}).get(plugin_name)
            if not plugin_info and not catalog and not key:
                text, kb = render_catalog_unavailable(plugin_name, confirmed_version=confirmed_version)
                if _can_edit():
                    self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                return
            if not key and not is_free:
                text, kb = render_missing_key_notice(plugin_name, plugin_label)
                if _can_edit():
                    self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                return

            if _can_edit():
                self._hub._edit_html(
                    f"<i>Скачиваю и устанавливаю {esc(plugin_label)}...</i>",
                    msg_obj.chat.id,
                    msg_obj.id,
                )
            version_kwargs = {"confirmed_version": confirmed_version} if confirmed_version is not None else {}
            success, msg = installer.download_plugin(self._hub.cardinal, plugin_name, key, c.from_user, **version_kwargs)
            if success:
                self._record_install_restart_marker(
                    msg_obj.chat.id, plugin_name, plugin_label, plugin_info, was_installed
                )

            text, kb = render_install_result(
                plugin_name, plugin_label, success, msg, is_update=was_installed, confirmed_version=confirmed_version
            )
            if _can_edit():
                self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            if not background:
                raise
            logger.exception("Async install failed for %s", plugin_name)
            if _can_edit():
                try:
                    self._hub._edit_html(
                        "<b>Ошибка установки плагина</b>\nПовторите попытку позже или откройте /hub.",
                        msg_obj.chat.id,
                        msg_obj.id,
                    )
                except Exception:
                    logger.debug("Could not display install error", exc_info=True)
        finally:
            self._hub._end_action(action_key)

    def install_plugin(
        self, c: CallbackQuery, plugin_name: Optional[str], *, background: bool = False, confirmed_version: Optional[str] = None
    ) -> Any:
        if not plugin_name:
            return self._hub._alert(c, "Некорректный идентификатор плагина")
        msg_obj = getattr(c, "message", None)
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")

        action_key = f"mutation:{plugin_name}"
        if not self._hub._try_begin_action(action_key):
            return self._hub._alert(c, "Операция над плагином уже выполняется · подождите")

        version_kwargs = {"confirmed_version": confirmed_version} if confirmed_version is not None else {}
        if background:
            with CACHE_LOCK:
                cached = PLUGINS_CACHE.get("items")
                cached_list = list(cached) if isinstance(cached, list) else []
            cached_info = next((x for x in cached_list if isinstance(x, dict) and x.get("id") == plugin_name), None)
            plugin_label = str(cached_info.get("name", plugin_name)) if cached_info else plugin_name
            try:
                self._hub._ack(c, f"Устанавливаю {plugin_label}")
            except Exception:
                logger.debug("Early callback ack failed for install:%s", plugin_name, exc_info=True)
            worker = threading.Thread(
                target=self._hub._run_install_plugin,
                args=(c, plugin_name, msg_obj, action_key),
                kwargs={"background": True, **version_kwargs},
                name=f"hub-install-{plugin_name}",
                daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                self._hub._end_action(action_key)
                raise
            return CB_ANSWERED

        catalog: list[dict[str, Any]] = []
        try:
            catalog = hub_api.get_plugins()
            plugin_info = next((x for x in catalog if x.get("id") == plugin_name), None)
            plugin_label = str(plugin_info.get("name", plugin_name)) if plugin_info else plugin_name
            data = load_data()
            key = (data.get("keys") or {}).get(plugin_name)
            is_free = bool(plugin_info.get("is_free")) if plugin_info else False
            if (plugin_info or catalog or key) and (key or is_free):
                try:
                    self._hub._ack(c, f"Устанавливаю {plugin_label}")
                except Exception:
                    logger.debug("Early callback ack failed for install:%s", plugin_name, exc_info=True)
        except Exception:
            self._hub._end_action(action_key)
            raise

        self._hub._run_install_plugin(c, plugin_name, msg_obj, action_key, background=False, catalog=catalog, **version_kwargs)
        return CB_ANSWERED

    def trial_request(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")
        p = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None)
        if not p or not plugin_name:
            return self._hub._alert(c, "Плагин не найден")
        if p.get("is_free"):
            return self._hub._alert(c, "Этот плагин бесплатный · пробный ключ не требуется")
        text, kb = render_trial_prompt(p, plugin_name)
        self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb, disable_web_page_preview=True)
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
        self._hub._alert(c, alert_text)
        if not (msg_obj and getattr(msg_obj, "chat", None) and getattr(msg_obj, "id", None)):
            return
        try:
            builder = KeyboardBuilder(max_columns=1)
            if show_retry:
                builder.row(Btn("🔄 Повторить", f"hub:trial_confirm:{plugin_name}"))
            kb = builder.row(Btn("◀️ К плагину", f"hub:info:{plugin_name}")).build()
            self._hub._edit_html(err_text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            logger.debug("Could not edit prompt card on trial error", exc_info=True)

    def _run_trial_confirm(self, c: CallbackQuery, plugin_name: str, msg_obj: Any, action_key: str) -> None:
        try:
            p = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None)
            plugin_label = str(p.get("name", plugin_name)) if p else plugin_name

            ok, result = hub_api.request_trial_key(self._hub.cardinal, plugin_name, c.from_user)
            if not ok:
                err_text = (
                    f"<b>Не удалось активировать пробный период</b>\n"
                    f"Плагин: <b>{esc(plugin_label)}</b>\n\n"
                    f"Причина: {esc(str(result or 'Неизвестная ошибка сервера.'))}"
                )
                self._render_trial_error_card(
                    c, msg_obj, plugin_name, f"{result}", err_text, show_retry=True
                )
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
                self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            logger.exception("Trial request failed for %s", plugin_name)
            if not STOP_EVENT.is_set():
                try:
                    err_text = (
                        "<b>Ошибка запроса пробного доступа</b>\n"
                        "Повторите попытку позже или откройте /hub."
                    )
                    kb = KeyboardBuilder(max_columns=1).row(Btn("◀️ В меню", "hub:main")).build()
                    self._hub._edit_html(err_text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                except Exception:
                    logger.debug("Could not display trial error screen", exc_info=True)
        finally:
            self._hub._end_action(action_key)

    def trial_confirm(self, c: CallbackQuery, plugin_name: Optional[str], *, background: bool = False) -> Any:
        if not plugin_name:
            return self._hub._alert(c, "Некорректный идентификатор плагина")
        msg_obj = getattr(c, "message", None)
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")

        action_key = f"trial:{plugin_name}"
        if not self._hub._try_begin_action(action_key):
            return self._hub._alert(c, "Запрос пробного ключа уже выполняется · подождите")

        if background:
            try:
                self._hub._ack(c, "Запрашиваю пробный ключ…")
            except Exception:
                logger.debug("Early callback ack failed for trial:%s", plugin_name, exc_info=True)
            worker = threading.Thread(
                target=self._hub._run_trial_confirm,
                args=(c, plugin_name, msg_obj, action_key),
                name=f"hub-trial-{plugin_name}",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                self._hub._end_action(action_key)
                raise
            return CB_ANSWERED

        self._hub._run_trial_confirm(c, plugin_name, msg_obj, action_key)
        return None

    def delete_confirm_handler(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")
        if not plugin_name:
            return self._hub._alert(c, "Плагин не установлен или уже удален")

        data = load_data()
        raw_installed = data.get("installed")
        installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
        if plugin_name not in installed:
            return self._hub._alert(c, "Плагин не установлен или уже удален")

        p_info = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None) or {
            "id": plugin_name,
            "name": installed[plugin_name].get("name") or plugin_name,
        }
        keys = data.get("keys") if isinstance(data.get("keys"), dict) else None
        state = inspect_plugin_state(self._hub.cardinal, p_info, installed, keys)
        state["install_token"] = installer.get_install_token(installed[plugin_name])
        text, kb = render_delete_confirm(state)
        self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        return None

    def _refresh_stale_delete_confirm(
        self,
        c: CallbackQuery,
        msg_obj: Any,
        target_plugin: str,
        p_info: dict[str, Any],
    ) -> Any:
        fresh_data = load_data()
        fresh_installed_raw = fresh_data.get("installed")
        fresh_installed: dict[str, Any] = fresh_installed_raw if isinstance(fresh_installed_raw, dict) else {}
        if target_plugin not in fresh_installed:
            return self._hub._alert(c, "Плагин не установлен или уже удален")
        fresh_keys = fresh_data.get("keys") if isinstance(fresh_data.get("keys"), dict) else None
        fresh_state = inspect_plugin_state(self._hub.cardinal, p_info, fresh_installed, fresh_keys)
        fresh_state["install_token"] = installer.get_install_token(fresh_installed[target_plugin])
        text, kb = render_delete_confirm(fresh_state)
        self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        return self._hub._alert(c, "Установка плагина изменилась · подтвердите удаление заново")

    def delete_plugin_handler(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")
        raw_target = str(plugin_name or "")
        target_plugin, _, confirm_token = raw_target.partition(":")
        if not target_plugin:
            return self._hub._alert(c, "Плагин не установлен или уже удален")

        delete_key = f"mutation:{target_plugin}"
        if not self._hub._try_begin_action(delete_key):
            return self._hub._alert(c, "Операция над плагином уже выполняется · подождите")

        try:
            data = load_data()
            raw_installed = data.get("installed")
            installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
            if target_plugin not in installed:
                return self._hub._alert(c, "Плагин не установлен или уже удален")

            p_info = next((x for x in hub_api.get_plugins() if x.get("id") == target_plugin), None) or {
                "id": target_plugin,
                "name": installed[target_plugin].get("name") or target_plugin,
            }
            keys = data.get("keys") if isinstance(data.get("keys"), dict) else None
            pre_state = inspect_plugin_state(self._hub.cardinal, p_info, installed, keys)
            current_token = installer.get_install_token(installed[target_plugin])

            if not confirm_token or confirm_token != current_token:
                pre_state["install_token"] = current_token
                text, kb = render_delete_confirm(pre_state)
                self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                return self._hub._alert(c, "Установка плагина изменилась · подтвердите удаление заново")

            try:
                result = installer.delete_plugin_files(target_plugin, expected_token=confirm_token)
            except OSError as exc:
                logger.exception("Failed deleting plugin %s: %s", target_plugin, exc)
                return self._hub._alert(c, "Ошибка удаления: не удалось удалить файлы плагина.")

            if not result.get("ok"):
                if result.get("stale"):
                    return self._refresh_stale_delete_confirm(c, msg_obj, target_plugin, p_info)
                return self._hub._alert(c, f"Отказ: {result.get('error')}")

            _save_restart_marker(
                action="delete",
                chat_id=msg_obj.chat.id,
                plugin_id=target_plugin,
                plugin_name=str(result.get("plugin_name") or target_plugin),
                expected_uuid=str(p_info.get("uuid") or pre_state.get("loaded_uuid") or ""),
                stub_path=str(result.get("stub_path") or ""),
                bin_dir=str(result.get("remaining_bin_dir") or result.get("bin_dir") or ""),
            )

            text, kb = render_delete_result(
                result=result,
                was_loaded_in_ram=bool(pre_state.get("loaded_uuid")),
                had_storage_dir=bool(pre_state.get("storage_dir_exists")),
            )
            self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
            return None
        finally:
            self._hub._end_action(delete_key)

    def open_plugin_handler(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        if not plugin_name:
            return self._hub._alert(c, "Плагин не указан")

        p_info = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None) or {
            "id": plugin_name,
            "name": plugin_name,
        }
        installed_raw = load_data().get("installed")
        installed = installed_raw if isinstance(installed_raw, dict) else {}
        _uid, loaded_plugin = find_loaded_plugin(self._hub.cardinal, p_info, installed.get(plugin_name))
        if loaded_plugin is None:
            return self._hub._alert(c, "Плагин ещё не загружен в память Cardinal. Сначала перезапустите бота.")

        ok, detail = invoke_plugin_command(self._hub.cardinal, loaded_plugin, c.message, c.from_user)
        if not ok:
            return self._hub._alert(c, detail)

        self._hub._ack(c, f"Открываю /{detail}")
        return CB_ANSWERED

    def restart_cardinal_handler(self, c: CallbackQuery, arg: Optional[str]) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")
        parts = (arg or "general").split(":", 1)
        action = parts[0] or "general"
        pid = parts[1] if len(parts) > 1 else ""
        msg_id = getattr(msg_obj, "id", None)

        existing = load_data().get("pending_restart")
        if (
            isinstance(existing, dict)
            and existing.get("action") == action
            and str(existing.get("plugin_id") or "") == pid
        ):
            payload = dict(existing)
            payload["chat_id"] = msg_obj.chat.id
            payload["message_id"] = msg_id
            payload["created_at"] = time.time()
            try:
                save_pending_restart(payload)
            except OSError:
                logger.exception("Failed updating pending_restart before reboot")
        else:
            plugin_label = ""
            expected_uuid = ""
            target_version = ""
            if action == "hub":
                target_version = get_disk_hub_pending_version() or ""
            elif pid:
                p_info = next((x for x in hub_api.get_plugins() if x.get("id") == pid), None)
                installed_map = load_data().get("installed")
                installed_entry = installed_map.get(pid) if isinstance(installed_map, dict) else None
                if not isinstance(installed_entry, dict):
                    installed_entry = {}
                plugin_label = str((p_info or {}).get("name") or installed_entry.get("name") or pid)
                expected_uuid = str((p_info or {}).get("uuid") or "")
                target_version = str(installed_entry.get("version") or (p_info or {}).get("latest_version") or "")
            _save_restart_marker(
                action=action,
                chat_id=msg_obj.chat.id,
                message_id=msg_id,
                plugin_id=pid,
                plugin_name=plugin_label,
                target_version=target_version,
                expected_uuid=expected_uuid,
            )

        logger.info(
            "Restarting Cardinal via Hub (action=%s pid=%s chat_id=%s msg_id=%s)",
            action,
            pid or "-",
            msg_obj.chat.id,
            msg_id,
        )
        self._hub._edit_html(
            render_restart_in_progress(),
            msg_obj.chat.id,
            msg_obj.id,
        )
        self._hub._ack(c, "Перезапуск запущен")
        installer.trigger_cardinal_restart()
        return CB_ANSWERED

    def _run_hub_update(self, msg_obj: Any, action_key: str, *, confirmed_version: Optional[str] = None) -> None:
        try:
            self._hub._edit_html("<i>Скачивание обновления Hub...</i>", msg_obj.chat.id, msg_obj.id)
            if confirmed_version is None:
                ok, message = installer.download_and_update_hub()
            else:
                ok, message = installer.download_and_update_hub(confirmed_version=confirmed_version)
            if ok:
                disk_ver = None
                if PATHS.hub_file and os.path.isfile(PATHS.hub_file):
                    disk_ver = extract_py_plugin_metadata(PATHS.hub_file).get("version")
                _save_restart_marker(
                    action="hub",
                    chat_id=msg_obj.chat.id,
                    message_id=msg_obj.id,
                    target_version=str(disk_ver or ""),
                )
                logger.info("Downloaded Hub update v%s; saved pending_restart marker", disk_ver or "?")
                text, kb = render_hub_update_result(str(disk_ver) if disk_ver else None)
                if not STOP_EVENT.is_set():
                    self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                return
            text, kb = render_hub_update_error(message)
            if not STOP_EVENT.is_set():
                self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            logger.exception("Async Hub update failed")
            if not STOP_EVENT.is_set():
                try:
                    text, kb = render_hub_update_error("Неожиданная ошибка при загрузке обновления Hub.")
                    self._hub._edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                except Exception:
                    logger.debug("Could not display Hub update error", exc_info=True)
        finally:
            self._hub._end_action(action_key)

    def hub_update_handler(
        self, c: CallbackQuery, *, background: bool = False, confirmed_version: Optional[str] = None
    ) -> Any:
        msg_obj = getattr(c, "message", None)
        if msg_obj is None:
            return self._hub._alert(c, "Сообщение устарело. Откройте /hub заново.")
        action_key = "update_hub"
        if not self._hub._try_begin_action(action_key):
            return self._hub._alert(c, "Обновление Hub уже выполняется · подождите")
        try:
            self._hub._ack(c, "Загружаю обновление Hub")
        except Exception:
            logger.debug("Early callback ack failed for hub_update_handler", exc_info=True)

        version_kwargs = {"confirmed_version": confirmed_version} if confirmed_version is not None else {}
        if background:
            worker = threading.Thread(
                target=self._hub._run_hub_update,
                args=(msg_obj, action_key),
                kwargs=version_kwargs,
                name="hub-self-update",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                self._hub._end_action(action_key)
                raise
            return CB_ANSWERED

        self._hub._run_hub_update(msg_obj, action_key, **version_kwargs)
        return CB_ANSWERED

    def hub_command(self, message: Message) -> None:
        if not _is_authorized(self._hub.tg, getattr(message, "from_user", None)):
            return
        self._hub._clear_hub_state(message.chat.id, self._hub._step_user_id(message))
        chat_type = str(getattr(message.chat, "type", "") or "").lower()
        is_private_chat = (chat_type == "private") or (not chat_type and isinstance(message.chat.id, int) and message.chat.id > 0)
        if is_private_chat:
            try:
                update_data(lambda d: d.__setitem__("owner_tg_id", message.chat.id))
            except OSError:
                logger.exception("Failed saving owner_tg_id")
        text, kb = self._hub._main_content(message.from_user)
        sent = self._hub._send_html(message.chat.id, text, reply_markup=kb)
        msg_id = getattr(sent, "message_id", None) or getattr(sent, "id", None)
        if msg_id:
            def redraw() -> None:
                new_text, new_kb = self._hub._main_content(message.from_user)
                if new_text != text or new_kb.to_json() != kb.to_json():
                    self._hub._edit_html(new_text, message.chat.id, msg_id, reply_markup=new_kb)

            self._hub._schedule_menu(message.chat.id, msg_id, message.from_user, redraw)

    def set_key_command(self, message: Message) -> None:
        if not _is_authorized(self._hub.tg, getattr(message, "from_user", None)):
            return
        self._hub._clear_hub_state(message.chat.id, self._hub._step_user_id(message))
        parts = (message.text or "").strip().split(maxsplit=2)
        if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
            self._hub._reply_html(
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
            self._hub._reply_html(message, "<b>Ошибка сохранения ключа:</b> не удалось записать данные на диск.")
            return

        plugin_label = str(p.get("name", plugin)) if p else plugin
        text, kb = render_key_activated(plugin, plugin_label, key)
        self._hub._reply_html(message, text, reply_markup=kb)
