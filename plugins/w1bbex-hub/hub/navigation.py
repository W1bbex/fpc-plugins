"""Hub navigation controllers for catalog pages, plugin cards, and settings."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from . import hub_api
from .catalog import catalog_status
from .core import is_newer_version
from .lifecycle import wake_update_checker
from .menu_background import MenuBackground
from .plugin_inspector import get_disk_hub_pending_version
from .release_notes import fetch_release_notes
from .runtime import STOP_EVENT, VERSION, logger, start_tracked_thread
from .session_state import (
    HUB_STEP_STATES,
    STATE_AWAIT_INTERVAL,
    STATE_AWAIT_KEY,
    HubSessionState,
)
from .storage import load_data, update_data
from .transport import TelegramTransport, is_authorized
from .ui import (
    render_check_interval,
    render_check_updates_error,
    render_check_updates_in_progress,
    render_check_updates_result,
    render_custom_interval_prompt,
    render_environment,
    render_licenses,
    render_main_menu,
    render_plugin_diagnostics,
    render_plugin_info,
    render_plugins_menu,
    render_settings,
)
from .ui.outcomes import render_hub_release


def get_main_menu_content(
    cardinal: Any,
    user_id: Any,
    username: Any,
    *,
    cached_only: bool = False,
    version: tuple[str, bool] | None = None,
) -> tuple[str, Any]:
    """Render main Hub screen from current plugin states and cached/live Hub version."""
    tg_user = type("UserObj", (), {"id": user_id, "username": username})()
    latest_version, has_update = (
        version if version is not None else hub_api.fetch_hub_latest_version(cardinal, tg_user)
    )
    states, data = hub_api.build_plugin_states(cardinal, cached_only=cached_only)
    raw_keys = data.get("keys")
    keys: dict[str, Any] = raw_keys if isinstance(raw_keys, dict) else {}
    hub_pending_ver = get_disk_hub_pending_version()
    return render_main_menu(
        plugin_states=states,
        sys_info=hub_api.get_sys_info(),
        notify_updates=bool(data.get("notify_updates", True)),
        hub_latest_version=latest_version,
        has_hub_update=has_update and not bool(hub_pending_ver),
        hub_pending_version=hub_pending_ver,
        keys_count=len(keys),
        catalog_status=catalog_status(),
    )


def _resolve_message_id(msg: Any, fallback: Any = None) -> Any:
    mid = getattr(msg, "message_id", None)
    if mid is None:
        mid = getattr(msg, "id", None)
    return mid if mid is not None else fallback


def _valid_interval(data: dict[str, Any]) -> int:
    minutes = data.get("update_check_interval_minutes", 30)
    return minutes if isinstance(minutes, int) and not isinstance(minutes, bool) and 5 <= minutes <= 10080 else 30


class HubNavigation:
    """Navigation service for Hub menus, catalog pages, release views, and update settings."""

    STATE_AWAIT_KEY = STATE_AWAIT_KEY
    STATE_AWAIT_INTERVAL = STATE_AWAIT_INTERVAL
    HUB_STEP_STATES = HUB_STEP_STATES

    def __init__(
        self,
        cardinal: Any,
        transport: TelegramTransport,
        session: HubSessionState,
        menu_background: MenuBackground,
    ) -> None:
        self.cardinal = cardinal
        self.tg = cardinal.telegram
        self.bot = self.tg.bot
        self.transport = transport
        self.session = session
        self.menu_background = menu_background

    def _states(self, force_refresh: bool = False, cached_only: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return hub_api.build_plugin_states(self.cardinal, force_refresh=force_refresh, cached_only=cached_only)

    def safe_refresh_callback_screen(
        self,
        callback: Any,
        edit_fn: Callable[[Any], Any],
        fallback_fn: Callable[[], Any],
    ) -> None:
        try:
            edit_fn(callback)
        except Exception:
            logger.debug("Original callback message unavailable; sending fresh menu", exc_info=True)
            fallback_fn()

    def main_menu(self, callback: Any) -> None:
        msg = callback.message
        if msg is None:
            return
        chat_id = msg.chat.id
        msg_id = msg.id
        text, kb = self.main_content(callback.from_user)
        self.transport.edit_html(text, chat_id, msg_id, reply_markup=kb)

        def redraw() -> None:
            new_text, new_kb = self.main_content(callback.from_user)
            if new_text != text or new_kb.to_json() != kb.to_json():
                self.transport.edit_html(new_text, chat_id, msg_id, reply_markup=new_kb)

        self.schedule_menu(chat_id, msg_id, callback.from_user, redraw)

    def hub_command(self, message: Any) -> None:
        if not is_authorized(self.tg, getattr(message, "from_user", None)):
            return
        self.session.clear_step_state(self.tg, message.chat.id, self.session.step_user_id(message))
        chat_type = str(getattr(message.chat, "type", "") or "").lower()
        is_private_chat = (chat_type == "private") or (not chat_type and isinstance(message.chat.id, int) and message.chat.id > 0)
        if is_private_chat:
            try:
                update_data(lambda d: d.__setitem__("owner_tg_id", message.chat.id))
            except OSError:
                logger.exception("Failed saving owner_tg_id")
        text, kb = self.main_content(message.from_user)
        sent = self.transport.send_html(message.chat.id, text, reply_markup=kb)
        msg_id = getattr(sent, "message_id", None) or getattr(sent, "id", None)
        if msg_id:
            def redraw() -> None:
                new_text, new_kb = self.main_content(message.from_user)
                if new_text != text or new_kb.to_json() != kb.to_json():
                    self.transport.edit_html(new_text, message.chat.id, msg_id, reply_markup=new_kb)

            self.schedule_menu(message.chat.id, msg_id, message.from_user, redraw)

    def hub_release_menu(self, callback: Any) -> None:
        chat, message = callback.message.chat.id, callback.message.id
        background = self.menu_background
        with background.lock:
            background.serial += 1
            serial = background.serial
            background.views[(chat, message)] = serial
            cached_ver, _ = background.version if background.version else (None, False)
        text, keyboard = render_hub_release(VERSION, cached_ver if cached_ver else None, None, loading=True)
        self.transport.edit_html(text, chat, message, reply_markup=keyboard)

        def refresh() -> None:
            latest, notes = fetch_release_notes()
            resolved_latest = latest or cached_ver
            body, markup = render_hub_release(VERSION, resolved_latest, notes)
            with background.lock:
                should_edit = not STOP_EVENT.is_set() and background.views.get((chat, message)) == serial
            if should_edit:
                try:
                    self.transport.edit_html(body, chat, message, reply_markup=markup)
                except Exception:
                    logger.exception("Failed refreshing Hub release details")

        start_tracked_thread(refresh, name="hub-release-details")

    def schedule_menu(self, chat: int, message: int, user: Any, draw: Any, catalog_requested: bool = False) -> None:
        data = load_data()
        if not data.get("auto_check_updates", True) and not catalog_requested:
            return
        minutes = _valid_interval(data)
        catalog_ok = {"fresh": True}

        def refresh() -> tuple[str, bool]:
            auto_check = bool(load_data().get("auto_check_updates", True))
            version: tuple[str, bool] = (
                hub_api.fetch_hub_latest_version(self.cardinal, user)
                if auto_check
                else (self.menu_background.version or (VERSION, False))
            )
            if auto_check or catalog_requested:
                plugins = hub_api.get_plugins()
                status = catalog_status()
                catalog_ok["fresh"] = bool(status.get("available")) or bool(plugins)
            return version

        self.menu_background.schedule(
            chat,
            message,
            refresh,
            draw,
            ttl=180 if catalog_requested else minutes * 60,
            is_fresh=lambda: catalog_ok["fresh"],
        )

    def main_content(self, user: Any) -> Any:
        return get_main_menu_content(
            self.cardinal,
            user.id,
            getattr(user, "username", None),
            cached_only=True,
            version=self.menu_background.version,
        )

    def plugins_menu(self, callback: Any, force_refresh: bool = False, page: int = 0, view: str = "all") -> Any:
        return self._render_plugins_menu(callback, force_refresh=force_refresh, page=page, view=view)

    def _render_plugins_menu(
        self,
        callback: Any,
        force_refresh: bool = False,
        page: int = 0,
        view: str = "all",
    ) -> Any:
        states, _ = self._states(force_refresh=force_refresh, cached_only=not force_refresh)
        status = catalog_status()
        text, markup = render_plugins_menu(states, page, view, status)
        self.transport.edit_html(text, callback.message.chat.id, callback.message.id, reply_markup=markup)
        self.session.set_catalog_view(callback.message.chat.id, callback.message.id, view)
        if force_refresh:
            notice = "Каталог обновлён" if status["available"] else "Не удалось обновить каталог"
            return self.transport.alert(callback, notice, show_alert=False)

        def redraw() -> None:
            current, _ = self._states(cached_only=True)
            body, keyboard = render_plugins_menu(current, page, view, catalog_status())
            if body != text or keyboard.to_json() != markup.to_json():  # type: ignore[no-untyped-call]
                self.transport.edit_html(body, callback.message.chat.id, callback.message.id, reply_markup=keyboard)

        if view == "all" or catalog_status().get("loading") or not catalog_status().get("available", True):
            self.schedule_menu(
                callback.message.chat.id, callback.message.id, callback.from_user, redraw, catalog_requested=True
            )
        else:
            self.schedule_menu(callback.message.chat.id, callback.message.id, callback.from_user, redraw)
        return None

    def catalog_page(self, callback: Any, arg: str | None, refresh: bool = False) -> Any:
        view, _, raw_page = (arg or "all:0").partition(":")
        page = int(raw_page) if raw_page.isascii() and raw_page.isdigit() and len(raw_page) < 8 else 0
        return self.plugins_menu(callback, force_refresh=refresh, page=page, view=view)

    def plugin_info_menu(self, callback: Any, plugin_name: str | None, view: str = "info") -> Any:
        desc_page = 0
        if view == "description" and plugin_name and ":" in plugin_name:
            pid_part, _, raw_page = plugin_name.rpartition(":")
            if raw_page.isascii() and raw_page.isdigit() and len(raw_page) < 8:
                plugin_name = pid_part
                desc_page = int(raw_page)
        states, _ = self._states(cached_only=True)
        state = next((item for item in states if item["id"] == plugin_name), None)
        if state is None:
            return self.transport.alert(callback, "Плагин не найден · обновите каталог")
        if view == "diagnostics":
            text, markup = render_plugin_diagnostics(state)
        else:
            previous = self.session.get_catalog_view(callback.message.chat.id, callback.message.id)
            text, markup = render_plugin_info(
                state,
                expanded=view == "description",
                catalog_view=previous,
                desc_page=desc_page,
            )
        self.transport.edit_html(
            text, callback.message.chat.id, callback.message.id, reply_markup=markup, disable_web_page_preview=True
        )
        return None

    def set_plugin_enabled(self, callback: Any, plugin_name: str | None, enabled: bool) -> Any:
        states, _ = self._states(cached_only=True)
        state = next((item for item in states if item["id"] == plugin_name), None)
        uid = state.get("loaded_uuid") if state else None
        plugins = getattr(self.cardinal, "plugins", {})
        plugin = plugins.get(uid) if isinstance(plugins, dict) else None
        if not plugin or state is None or state.get("needs_restart"):
            return self.transport.alert(callback, "Плагин недоступен · обновите карточку")
        if bool(plugin.enabled) != enabled:
            self.cardinal.toggle_plugin(uid)
        return self.plugin_info_menu(callback, plugin_name)

    def show_licenses(self, callback: Any) -> None:
        states, data = self._states(cached_only=True)
        names = {state["id"]: state["name"] for state in states}
        text, markup = render_licenses(data.get("keys") or {}, names)
        self.transport.edit_html(text, callback.message.chat.id, callback.message.id, reply_markup=markup)

    def settings_menu(self, callback: Any) -> None:
        data = load_data()
        interval = _valid_interval(data)
        text, markup = render_settings(
            bool(data.get("notify_updates", True)),
            hub_api.get_sys_info(),
            bool(data.get("auto_check_updates", True)),
            interval,
        )
        self.transport.edit_html(text, callback.message.chat.id, callback.message.id, reply_markup=markup)

    def toggle_auto_check(self, callback: Any) -> Any:
        try:
            update_data(lambda data: data.__setitem__("auto_check_updates", not data.get("auto_check_updates", True)))
        except OSError:
            logger.exception("Failed saving automatic update check setting")
            return self.transport.alert(callback, "Не удалось сохранить настройку")
        wake_update_checker()
        return self.settings_menu(callback)

    @staticmethod
    def _build_check_interval_card(data: dict[str, Any]) -> tuple[str, Any]:
        enabled = bool(data.get("auto_check_updates", True))
        interval = _valid_interval(data)
        return render_check_interval(enabled, interval)

    def check_interval_menu(self, callback: Any) -> None:
        text, markup = self._build_check_interval_card(load_data())
        self.transport.edit_html(text, callback.message.chat.id, callback.message.id, reply_markup=markup)

    def _save_interval(self, minutes: int) -> None:
        def save(data: dict[str, Any]) -> None:
            data["auto_check_updates"] = minutes != 0
            if minutes:
                data["update_check_interval_minutes"] = minutes

        update_data(save)
        wake_update_checker()

    def set_interval_callback(self, callback: Any, raw: str | None) -> Any:
        if not raw or not raw.isascii() or not raw.isdigit() or len(raw) > 5:
            return self.transport.alert(callback, "Неверный интервал")
        minutes = int(raw)
        if minutes != 0 and not 5 <= minutes <= 10080:
            return self.transport.alert(callback, "Укажите от 5 до 10 080 минут")
        try:
            self._save_interval(minutes)
        except OSError:
            logger.exception("Failed saving update interval")
            return self.transport.alert(callback, "Не удалось сохранить настройку")
        return self.check_interval_menu(callback)

    def custom_interval_prompt(self, callback: Any) -> None:
        text, prompt_kb = render_custom_interval_prompt()
        msg = self.transport.send_html(
            callback.message.chat.id,
            text,
            reply_markup=prompt_kb,
        )
        prompt_id = _resolve_message_id(msg)
        self.session.set_step_state(
            self.tg,
            callback.message.chat.id,
            prompt_id if prompt_id is not None else _resolve_message_id(callback.message, 0),
            self.session.step_user_id(callback),
            self.STATE_AWAIT_INTERVAL,
            {"callback": callback, "prompt_msg_id": prompt_id},
        )

    def _refresh_check_interval_after_step(self, chat_id: int, callback: Any) -> None:
        def _send_fresh() -> None:
            text, markup = self._build_check_interval_card(load_data())
            self.transport.send_html(chat_id, text, reply_markup=markup)

        self.safe_refresh_callback_screen(callback, self.check_interval_menu, _send_fresh)

    def _delete_prompt_safe(self, chat_id: int, prompt_msg_id: Any) -> None:
        if not prompt_msg_id:
            return
        try:
            self.bot.delete_message(chat_id, prompt_msg_id)
        except Exception:
            logger.debug("Could not delete interval prompt message %s", prompt_msg_id, exc_info=True)

    @staticmethod
    def _is_valid_interval_text(raw: str) -> bool:
        return raw.isascii() and raw.isdigit() and len(raw) <= 5 and 5 <= int(raw) <= 10080

    def process_interval_input(self, message: Any, callback: Any, *, prompt_msg_id: Any = None) -> None:
        if not is_authorized(self.tg, getattr(message, "from_user", None)):
            return
        chat_id = message.chat.id
        user_id = self.session.step_user_id(message)
        raw = str(getattr(message, "text", "") or "").strip()
        if raw.startswith("/"):
            self.session.clear_step_state(self.tg, chat_id, user_id)
            self._delete_prompt_safe(chat_id, prompt_msg_id)
            if raw.split()[0].split("@")[0].lower() == "/hub":
                self.hub_command(message)
            else:
                self.bot.send_message(chat_id, "Ввод интервала отменён · отправьте команду ещё раз")
            return
        if raw.lower() == "отмена":
            self.session.clear_step_state(self.tg, chat_id, user_id)
            self._delete_prompt_safe(chat_id, prompt_msg_id)
            self.bot.send_message(chat_id, "Ввод интервала отменён")
            self._refresh_check_interval_after_step(chat_id, callback)
            return
        if not self._is_valid_interval_text(raw):
            self._delete_prompt_safe(chat_id, prompt_msg_id)
            retry = self.bot.reply_to(message, "Введите целое число от 5 до 10 080 или отправьте «отмена».")
            retry_id = _resolve_message_id(retry)
            self.session.set_step_state(
                self.tg,
                chat_id,
                retry_id if retry_id is not None else _resolve_message_id(message, 0),
                user_id,
                self.STATE_AWAIT_INTERVAL,
                {"callback": callback, "prompt_msg_id": retry_id},
            )
            return
        self.session.clear_step_state(self.tg, chat_id, user_id)
        try:
            self._save_interval(int(raw))
        except OSError:
            logger.exception("Failed saving custom update interval")
            self.bot.reply_to(message, "Не удалось сохранить настройку. Попробуйте ещё раз.")
            return
        self._delete_prompt_safe(chat_id, prompt_msg_id)
        self.bot.reply_to(message, "Интервал проверки сохранён")
        self._refresh_check_interval_after_step(chat_id, callback)

    def check_updates_menu(self, callback: Any) -> Any:
        chat, message = callback.message.chat.id, callback.message.id
        action_key = f"check_updates:{chat}:{message}"
        if not self.session.try_begin_action(action_key):
            return self.transport.alert(callback, "Проверка обновлений уже выполняется")
        try:
            background = self.menu_background
            with background.lock:
                background.serial += 1
                serial = background.serial
                background.views[(chat, message)] = serial
            card_text, card_markup = render_check_updates_in_progress()
            self.transport.edit_html(card_text, chat, message, reply_markup=card_markup)

            def check() -> None:
                try:
                    latest, _ = fetch_release_notes(force_refresh=True)
                    states, _ = self._states(force_refresh=True)
                    available = bool(catalog_status()["available"])
                    with background.lock:
                        if latest:
                            previous, _ = background.version or (None, False)
                            if previous and is_newer_version(previous, latest):
                                latest = previous
                            newer = bool(is_newer_version(latest, VERSION))
                            background.version = (latest, newer)
                            background.checked = time.monotonic()
                        else:
                            newer = False
                    updates = (
                        [state for state in states if state.get("has_update") and not state.get("needs_restart")]
                        if available
                        else []
                    )
                    body, markup = render_check_updates_result(latest, newer, available, updates)
                except Exception:
                    logger.exception("Manual update check failed")
                    body, markup = render_check_updates_error()
                finally:
                    self.session.end_action(action_key)
                with background.lock:
                    should_edit = not STOP_EVENT.is_set() and background.views.get((chat, message)) == serial
                if should_edit:
                    try:
                        self.transport.edit_html(body, chat, message, reply_markup=markup)
                    except Exception:
                        logger.exception("Failed displaying manual update check")

            start_tracked_thread(check, name="hub-manual-update-check")
        except Exception:
            self.session.end_action(action_key)
            raise
        return None

    def environment_menu(self, callback: Any) -> None:
        text, markup = render_environment(hub_api.get_sys_info())
        self.transport.edit_html(text, callback.message.chat.id, callback.message.id, reply_markup=markup)
