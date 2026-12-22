"""Hub user action coordinator: install, delete, open, license/trial, and self-update/restart."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from telebot.types import CallbackQuery, Message

from . import hub_api, installer
from .catalog import get_cached_catalog
from .hub_license_actions import HubLicenseActions
from .hub_update_actions import HubUpdateActions
from .plugin_inspector import find_loaded_plugin, inspect_plugin_state, invoke_plugin_command
from .post_restart import save_restart_marker
from .runtime import CB_ANSWERED, STOP_EVENT, logger, start_tracked_thread
from .session_state import HubSessionState
from .storage import load_data
from .transport import TelegramTransport
from .ui import (
    esc,
    render_catalog_unavailable,
    render_delete_confirm,
    render_delete_result,
    render_install_result,
    render_missing_key_notice,
)


class HubActions:
    """Action handler service coordinating plugin mutations, licenses, restarts, and Hub updates."""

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
        self.licenses = HubLicenseActions(
            cardinal,
            transport,
            session,
            on_main_menu=on_main_menu,
            on_main_content=on_main_content,
            on_hub_command=on_hub_command,
            on_safe_refresh=on_safe_refresh,
            on_interval_input=on_interval_input,
        )
        self.updates = HubUpdateActions(transport, session)

    def activate_key_handler(self, c: CallbackQuery) -> None:
        self.licenses.activate_key_handler(c)

    def is_hub_step_message(self, message: Message) -> bool:
        return self.licenses.is_hub_step_message(message)

    def handle_step_message(self, message: Message) -> None:
        self.licenses.handle_step_message(message)

    def trial_request(self, c: CallbackQuery, plugin_name: str | None) -> Any:
        return self.licenses.trial_request(c, plugin_name)

    def trial_confirm(self, c: CallbackQuery, plugin_name: str | None, *, background: bool = False) -> Any:
        return self.licenses.trial_confirm(c, plugin_name, background=background)

    def set_key_command(self, message: Message) -> None:
        self.licenses.set_key_command(message)

    def restart_cardinal_handler(self, c: CallbackQuery, arg: str | None) -> Any:
        return self.updates.restart_cardinal_handler(c, arg)

    def hub_update_handler(
        self, c: CallbackQuery, *, background: bool = False, confirmed_version: str | None = None
    ) -> Any:
        return self.updates.hub_update_handler(c, background=background, confirmed_version=confirmed_version)

    @staticmethod
    def _record_install_restart_marker(
        chat_id: Any,
        plugin_name: str,
        plugin_label: str,
        plugin_info: dict[str, Any] | None,
        was_installed: bool,
    ) -> None:
        after_installed = load_data().get("installed")
        after_entry = after_installed.get(plugin_name) if isinstance(after_installed, dict) else None
        if not isinstance(after_entry, dict):
            after_entry = {}
        save_restart_marker(
            action="update" if was_installed else "install",
            chat_id=chat_id,
            plugin_id=plugin_name,
            plugin_name=plugin_label,
            target_version=str(after_entry.get("version") or (plugin_info or {}).get("latest_version") or ""),
            expected_uuid=str((plugin_info or {}).get("uuid") or ""),
        )

    def _edit_if_allowed(self, msg_obj: Any, text: str, kb: Any, *, background: bool) -> None:
        if not background or not STOP_EVENT.is_set():
            self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)

    def _check_install_preconditions(
        self,
        plugin_name: str,
        plugin_info: dict[str, Any] | None,
        catalog: list[dict[str, Any]],
        confirmed_version: str | None,
    ) -> tuple[bool, str | None, bool, tuple[str, Any] | None]:
        plugin_label = str(plugin_info.get("name", plugin_name)) if plugin_info else plugin_name
        is_free = bool(plugin_info.get("is_free")) if plugin_info else False
        data = load_data()
        raw_installed = data.get("installed")
        installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
        was_installed = plugin_name in installed
        raw_keys = data.get("keys")
        key = (raw_keys if isinstance(raw_keys, dict) else {}).get(plugin_name)
        if not plugin_info and not catalog and not key:
            return was_installed, key, False, render_catalog_unavailable(plugin_name, confirmed_version=confirmed_version)
        if not key and not is_free:
            return was_installed, key, False, render_missing_key_notice(plugin_name, plugin_label)
        return was_installed, key, True, None

    def _run_install_plugin(
        self,
        c: CallbackQuery,
        plugin_name: str,
        msg_obj: Any,
        action_key: str,
        *,
        background: bool = False,
        catalog: list[dict[str, Any]] | None = None,
        confirmed_version: str | None = None,
    ) -> None:
        try:
            resolved_catalog = catalog if catalog is not None else hub_api.get_plugins()
            plugin_info = next((x for x in resolved_catalog if x.get("id") == plugin_name), None)
            plugin_label = str(plugin_info.get("name", plugin_name)) if plugin_info else plugin_name
            was_installed, key, can_proceed, blocker = self._check_install_preconditions(
                plugin_name, plugin_info, resolved_catalog, confirmed_version
            )
            if not can_proceed and blocker is not None:
                self._edit_if_allowed(msg_obj, blocker[0], blocker[1], background=background)
                return

            if not background or not STOP_EVENT.is_set():
                self.transport.edit_html(
                    f"<i>Скачиваю и устанавливаю {esc(plugin_label)}...</i>",
                    msg_obj.chat.id,
                    msg_obj.id,
                )
            version_kwargs = {"confirmed_version": confirmed_version} if confirmed_version is not None else {}
            success, msg = installer.download_plugin(self.cardinal, plugin_name, key, c.from_user, **version_kwargs)
            if success:
                self._record_install_restart_marker(
                    msg_obj.chat.id, plugin_name, plugin_label, plugin_info, was_installed
                )

            text, kb = render_install_result(
                plugin_name, plugin_label, success, msg, is_update=was_installed, confirmed_version=confirmed_version
            )
            self._edit_if_allowed(msg_obj, text, kb, background=background)
        except Exception:
            if not background:
                raise
            logger.exception("Async install failed for %s", plugin_name)
            if not STOP_EVENT.is_set():
                try:
                    self.transport.edit_html(
                        "<b>Ошибка установки плагина</b>\nПовторите попытку позже или откройте /hub.",
                        msg_obj.chat.id,
                        msg_obj.id,
                    )
                except Exception:
                    logger.debug("Could not display install error", exc_info=True)
        finally:
            self.session.end_action(action_key)

    def _ack_background_install(self, c: CallbackQuery, plugin_name: str) -> None:
        cached_list = get_cached_catalog()
        cached_info = next((x for x in cached_list if x.get("id") == plugin_name), None)
        plugin_label = str(cached_info.get("name", plugin_name)) if cached_info else plugin_name
        try:
            self.transport.ack(c, f"Устанавливаю {plugin_label}")
        except Exception:
            logger.debug("Early callback ack failed for install:%s", plugin_name, exc_info=True)

    def install_plugin(
        self, c: CallbackQuery, plugin_name: str | None, *, background: bool = False, confirmed_version: str | None = None
    ) -> Any:
        if not plugin_name:
            return self.transport.alert(c, "Некорректный идентификатор плагина")
        msg_obj = getattr(c, "message", None)
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")

        action_key = f"mutation:{plugin_name}"
        if not self.session.try_begin_action(action_key):
            return self.transport.alert(c, "Операция над плагином уже выполняется · подождите")

        version_kwargs = {"confirmed_version": confirmed_version} if confirmed_version is not None else {}
        if background:
            self._ack_background_install(c, plugin_name)
            try:
                start_tracked_thread(
                    self._run_install_plugin,
                    args=(c, plugin_name, msg_obj, action_key),
                    kwargs={"background": True, **version_kwargs},
                    name=f"hub-install-{plugin_name}",
                )
            except RuntimeError:
                self.session.end_action(action_key)
                raise
            return CB_ANSWERED

        catalog: list[dict[str, Any]] = []
        try:
            catalog = hub_api.get_plugins()
            plugin_info = next((x for x in catalog if x.get("id") == plugin_name), None)
            plugin_label = str(plugin_info.get("name", plugin_name)) if plugin_info else plugin_name
            data = load_data()
            raw_keys = data.get("keys")
            key = (raw_keys if isinstance(raw_keys, dict) else {}).get(plugin_name)
            is_free = bool(plugin_info.get("is_free")) if plugin_info else False
            if (plugin_info or catalog or key) and (key or is_free):
                try:
                    self.transport.ack(c, f"Устанавливаю {plugin_label}")
                except Exception:
                    logger.debug("Early callback ack failed for install:%s", plugin_name, exc_info=True)
        except Exception:
            self.session.end_action(action_key)
            raise

        self._run_install_plugin(c, plugin_name, msg_obj, action_key, background=False, catalog=catalog, **version_kwargs)
        return CB_ANSWERED

    def delete_confirm_handler(self, c: CallbackQuery, plugin_name: str | None) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")
        if not plugin_name:
            return self.transport.alert(c, "Плагин не установлен или уже удален")

        data = load_data()
        raw_installed = data.get("installed")
        installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
        if plugin_name not in installed:
            return self.transport.alert(c, "Плагин не установлен или уже удален")

        entry = installed[plugin_name]
        entry_name = entry.get("name") if isinstance(entry, dict) else None
        p_info = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None) or {
            "id": plugin_name,
            "name": entry_name or plugin_name,
        }
        keys = data.get("keys") if isinstance(data.get("keys"), dict) else None
        state = inspect_plugin_state(self.cardinal, p_info, installed, keys)
        state["install_token"] = installer.get_install_token(entry if isinstance(entry, dict) else {})
        text, kb = render_delete_confirm(state)
        self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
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
            return self.transport.alert(c, "Плагин не установлен или уже удален")
        fresh_keys = fresh_data.get("keys") if isinstance(fresh_data.get("keys"), dict) else None
        fresh_state = inspect_plugin_state(self.cardinal, p_info, fresh_installed, fresh_keys)
        fresh_state["install_token"] = installer.get_install_token(fresh_installed[target_plugin])
        text, kb = render_delete_confirm(fresh_state)
        self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        return self.transport.alert(c, "Установка плагина изменилась · подтвердите удаление заново")

    def delete_plugin_handler(self, c: CallbackQuery, plugin_name: str | None) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")
        target_plugin, _, confirm_token = str(plugin_name or "").partition(":")
        if not target_plugin:
            return self.transport.alert(c, "Плагин не установлен или уже удален")

        delete_key = f"mutation:{target_plugin}"
        if not self.session.try_begin_action(delete_key):
            return self.transport.alert(c, "Операция над плагином уже выполняется · подождите")

        try:
            data = load_data()
            raw_installed = data.get("installed")
            installed: dict[str, Any] = raw_installed if isinstance(raw_installed, dict) else {}
            if target_plugin not in installed:
                return self.transport.alert(c, "Плагин не установлен или уже удален")

            entry = installed[target_plugin]
            entry_dict = entry if isinstance(entry, dict) else {}
            p_info = next((x for x in hub_api.get_plugins() if x.get("id") == target_plugin), None) or {
                "id": target_plugin,
                "name": entry_dict.get("name") or target_plugin,
            }
            keys = data.get("keys") if isinstance(data.get("keys"), dict) else None
            pre_state = inspect_plugin_state(self.cardinal, p_info, installed, keys)
            current_token = installer.get_install_token(entry_dict)

            if not confirm_token or confirm_token != current_token:
                pre_state["install_token"] = current_token
                text, kb = render_delete_confirm(pre_state)
                self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                return self.transport.alert(c, "Установка плагина изменилась · подтвердите удаление заново")

            try:
                result = installer.delete_plugin_files(target_plugin, expected_token=confirm_token)
            except OSError as exc:
                logger.exception("Failed deleting plugin %s: %s", target_plugin, exc)
                return self.transport.alert(c, "Ошибка удаления: не удалось удалить файлы плагина.")

            if not result.get("ok"):
                if result.get("stale"):
                    return self._refresh_stale_delete_confirm(c, msg_obj, target_plugin, p_info)
                return self.transport.alert(c, f"Отказ: {result.get('error')}")

            save_restart_marker(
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
            self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
            return None
        finally:
            self.session.end_action(delete_key)

    def open_plugin_handler(self, c: CallbackQuery, plugin_name: str | None) -> Any:
        if not plugin_name:
            return self.transport.alert(c, "Плагин не указан")

        p_info = next((x for x in hub_api.get_plugins() if x.get("id") == plugin_name), None) or {
            "id": plugin_name,
            "name": plugin_name,
        }
        installed_raw = load_data().get("installed")
        installed = installed_raw if isinstance(installed_raw, dict) else {}
        _uid, loaded_plugin = find_loaded_plugin(self.cardinal, p_info, installed.get(plugin_name))
        if loaded_plugin is None:
            return self.transport.alert(c, "Плагин ещё не загружен в память Cardinal. Сначала перезапустите бота.")

        ok, detail = invoke_plugin_command(self.cardinal, loaded_plugin, c.message, c.from_user)
        if not ok:
            return self.transport.alert(c, detail)

        self.transport.ack(c, f"Открываю /{detail}")
        return CB_ANSWERED
