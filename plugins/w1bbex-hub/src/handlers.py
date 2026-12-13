"""Hub Telegram controller wiring, routing table, and Cardinal command registration."""

from __future__ import annotations

import collections
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from telebot.types import CallbackQuery, Message

from . import hub_api, lifecycle
from .hub_actions import HubActions
from .navigation import HubNavigation
from .runtime import CB_ANSWERED, UUID, VERSION, configure_file_logging, logger
from .storage import update_data
from .transport import TelegramTransport, _call_tg_html, _is_authorized
from .ui import rebuild_notification_toggle_markup, render_resources, resolve_callback_data

if TYPE_CHECKING:
    from cardinal import Cardinal


def _parse_cb_arg(data: Optional[str], prefix: str) -> Optional[str]:
    if not data or not data.startswith(prefix):
        return None
    return data[len(prefix):] or None


class HubController:
    """Handles Telegram commands, callback queries, and step flows for W1bbex Hub."""

    STATE_AWAIT_KEY = HubNavigation.STATE_AWAIT_KEY
    STATE_AWAIT_INTERVAL = HubNavigation.STATE_AWAIT_INTERVAL
    HUB_STEP_STATES = HubNavigation.HUB_STEP_STATES

    def __init__(self, cardinal: Any) -> None:
        self.cardinal = cardinal
        self.tg = cardinal.telegram
        self.bot = self.tg.bot
        self.transport = TelegramTransport(self.bot)
        self._acked_lock: threading.Lock = self.transport._acked_lock
        self._acked_callbacks: collections.OrderedDict[str, None] = self.transport._acked_callbacks
        from .menu_background import MenuBackground
        self._menu_background = MenuBackground()
        self._views_lock = threading.Lock()
        self._catalog_views: dict[tuple[int, int], str] = {}
        self._hub_states: dict[tuple[int, int], dict[str, Any]] = {}
        self._actions_lock = threading.Lock()
        self._in_flight_actions: set[str] = set()
        self._exact_routes: dict[str, Callable[[CallbackQuery], Any]] = {}
        self._prefix_routes: tuple[tuple[str, Callable[[CallbackQuery, Optional[str]], Any]], ...] = ()
        self.navigation = HubNavigation(self)
        self.actions = HubActions(self)

    def _get_acked_lock(self) -> threading.Lock:
        return self.transport._get_acked_lock()

    def _ack(self, callback: Any, text: str | None = None) -> None:
        self.transport._ack(callback, text)

    def _alert(self, callback: Any, text: str, show_alert: bool = True) -> Any:
        return self.transport._alert(callback, text, show_alert=show_alert)

    def _send_html(self, chat_id: int, text: str, **kw: Any) -> Any:
        return self.transport._send_html(chat_id, text, **kw)

    def _edit_html(self, text: str, chat_id: int, message_id: int, **kw: Any) -> Any:
        return self.transport._edit_html(text, chat_id, message_id, **kw)

    def _reply_html(self, message: Any, text: str, **kw: Any) -> Any:
        return self.transport._reply_html(message, text, **kw)

    def _set_catalog_view(self, chat_id: int, message_id: int, view: str) -> None:
        self.navigation._set_catalog_view(chat_id, message_id, view)

    def _get_catalog_view(self, chat_id: int, message_id: int) -> str:
        return self.navigation._get_catalog_view(chat_id, message_id)

    def _try_begin_action(self, key: str) -> bool:
        return self.navigation._try_begin_action(key)

    def _is_action_in_flight(self, key: str) -> bool:
        return self.navigation._is_action_in_flight(key)

    def _end_action(self, key: str) -> None:
        self.navigation._end_action(key)

    def _safe_refresh_callback_screen(
        self,
        callback: Any,
        edit_fn: Callable[[Any], Any],
        fallback_fn: Callable[[], Any],
    ) -> None:
        self.navigation._safe_refresh_callback_screen(callback, edit_fn, fallback_fn)

    @staticmethod
    def _step_user_id(event: Any) -> int:
        return HubNavigation._step_user_id(event)

    def _set_hub_state(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        state: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.navigation._set_hub_state(chat_id, message_id, user_id, state, data)

    def _get_hub_state(self, chat_id: int, user_id: int) -> dict[str, Any] | None:
        return self.navigation._get_hub_state(chat_id, user_id)

    def _clear_hub_state(self, chat_id: int, user_id: int) -> None:
        self.navigation._clear_hub_state(chat_id, user_id)

    def hub_release_menu(self, callback: Any) -> None:
        self.navigation.hub_release_menu(callback)

    def _schedule_menu(self, chat: int, message: int, user: Any, draw: Any, catalog_requested: bool = False) -> None:
        self.navigation._schedule_menu(chat, message, user, draw, catalog_requested=catalog_requested)

    def _main_content(self, user: Any) -> Any:
        return self.navigation._main_content(user)

    def plugins_menu(self, callback: Any, force_refresh: bool = False, page: int = 0, view: str = "all") -> Any:
        return self.navigation.plugins_menu(callback, force_refresh=force_refresh, page=page, view=view)

    def _render_plugins_menu(
        self,
        callback: Any,
        force_refresh: bool = False,
        page: int = 0,
        view: str = "all",
    ) -> Any:
        return self.navigation._render_plugins_menu(callback, force_refresh=force_refresh, page=page, view=view)

    def catalog_page(self, callback: Any, arg: str | None, refresh: bool = False) -> Any:
        return self.navigation.catalog_page(callback, arg, refresh=refresh)

    def plugin_info_menu(self, callback: Any, plugin_name: str | None, view: str = "info") -> Any:
        return self.navigation.plugin_info_menu(callback, plugin_name, view=view)

    def set_plugin_enabled(self, callback: Any, plugin_name: str | None, enabled: bool) -> Any:
        return self.navigation.set_plugin_enabled(callback, plugin_name, enabled)

    def show_licenses(self, callback: Any) -> None:
        self.navigation.show_licenses(callback)

    def settings_menu(self, callback: Any) -> None:
        self.navigation.settings_menu(callback)

    def toggle_auto_check(self, callback: Any) -> Any:
        return self.navigation.toggle_auto_check(callback)

    def check_interval_menu(self, callback: Any) -> None:
        self.navigation.check_interval_menu(callback)

    def _save_interval(self, minutes: int) -> None:
        self.navigation._save_interval(minutes)

    def set_interval_callback(self, callback: Any, raw: str | None) -> Any:
        return self.navigation.set_interval_callback(callback, raw)

    def custom_interval_prompt(self, callback: Any) -> None:
        self.navigation.custom_interval_prompt(callback)

    def _process_interval_input(self, message: Any, callback: Any, *, prompt_msg_id: Any = None) -> None:
        self.navigation._process_interval_input(message, callback, prompt_msg_id=prompt_msg_id)

    def check_updates_menu(self, callback: Any) -> Any:
        return self.navigation.check_updates_menu(callback)

    def environment_menu(self, callback: Any) -> None:
        self.navigation.environment_menu(callback)

    def activate_key_handler(self, c: CallbackQuery) -> None:
        self.actions.activate_key_handler(c)

    def _is_hub_step_message(self, message: Message) -> bool:
        return self.actions._is_hub_step_message(message)

    def _handle_step_message(self, message: Message) -> None:
        self.actions._handle_step_message(message)

    def _process_key_input(
        self,
        message: Message,
        orig_callback: CallbackQuery,
        *,
        prompt_msg_id: Any = None,
    ) -> None:
        self.actions._process_key_input(message, orig_callback, prompt_msg_id=prompt_msg_id)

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
        self.actions._run_install_plugin(
            c, plugin_name, msg_obj, action_key, background=background, catalog=catalog, confirmed_version=confirmed_version
        )

    def install_plugin(self, c: CallbackQuery, plugin_name: Optional[str], *, background: bool = False) -> Any:
        version = self._shown_plugin_update_version(getattr(c, "message", None), getattr(c, "data", None))
        if version:
            return self.actions.install_plugin(c, plugin_name, background=background, confirmed_version=version)
        return self.actions.install_plugin(c, plugin_name, background=background)

    def update_plugin(self, c: CallbackQuery, arg: Optional[str]) -> Any:
        plugin_name, _, version = (arg or "").rpartition(":")
        if not plugin_name or not version:
            return self.plugin_info_menu(c, arg)
        return self.actions.install_plugin(c, plugin_name, background=True, confirmed_version=version)

    def trial_request(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        return self.actions.trial_request(c, plugin_name)

    def _run_trial_confirm(self, c: CallbackQuery, plugin_name: str, msg_obj: Any, action_key: str) -> None:
        self.actions._run_trial_confirm(c, plugin_name, msg_obj, action_key)

    def trial_confirm(self, c: CallbackQuery, plugin_name: Optional[str], *, background: bool = False) -> Any:
        return self.actions.trial_confirm(c, plugin_name, background=background)

    def delete_confirm_handler(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        return self.actions.delete_confirm_handler(c, plugin_name)

    def delete_plugin_handler(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        return self.actions.delete_plugin_handler(c, plugin_name)

    def open_plugin_handler(self, c: CallbackQuery, plugin_name: Optional[str]) -> Any:
        return self.actions.open_plugin_handler(c, plugin_name)

    def restart_cardinal_handler(self, c: CallbackQuery, arg: Optional[str]) -> Any:
        return self.actions.restart_cardinal_handler(c, arg)

    def _run_hub_update(self, msg_obj: Any, action_key: str, *, confirmed_version: Optional[str] = None) -> None:
        self.actions._run_hub_update(msg_obj, action_key, confirmed_version=confirmed_version)

    def hub_update_handler(
        self, c: CallbackQuery, *, background: bool = False, confirmed_version: Optional[str] = None
    ) -> Any:
        return self.actions.hub_update_handler(c, background=background, confirmed_version=confirmed_version)

    def hub_command(self, message: Message) -> None:
        self.actions.hub_command(message)

    def set_key_command(self, message: Message) -> None:
        self.actions.set_key_command(message)

    def set_routes(
        self,
        exact_routes: dict[str, Callable[[CallbackQuery], Any]],
        prefix_routes: tuple[tuple[str, Callable[[CallbackQuery, Optional[str]], Any]], ...],
    ) -> None:
        """Store route tables so compact callback tokens can dispatch through the same handlers."""
        self._exact_routes = exact_routes
        self._prefix_routes = prefix_routes

    def dispatch_compact_callback(self, c: CallbackQuery, _arg: Optional[str] = None) -> Any:
        """Resolve a tokenized callback_data and execute the matching Hub route."""
        resolved = resolve_callback_data(getattr(c, "data", None))
        if not resolved or resolved == getattr(c, "data", None):
            return self._alert(c, "Кнопка устарела · откройте /hub заново.")
        fn = self._exact_routes.get(resolved)
        if fn is not None:
            return fn(c)
        for prefix, handler in self._prefix_routes:
            if resolved.startswith(prefix):
                return handler(c, _parse_cb_arg(resolved, prefix))
        return self._alert(c, "Действие не найдено · откройте /hub заново.")

    def _states(self, force_refresh: bool = False, cached_only: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return hub_api._build_plugin_states(self.cardinal, force_refresh=force_refresh, cached_only=cached_only)

    def wrap_cb(self, func: Callable[[CallbackQuery], Any]) -> Callable[[CallbackQuery], None]:
        def wrapper(c: CallbackQuery) -> None:
            cb_id = getattr(c, "id", None)
            try:
                if not _is_authorized(self.tg, getattr(c, "from_user", None)):
                    self._ack(c)
                    return
                msg = c.message
                if msg is None:
                    self._alert(c, "Сообщение устарело · откройте /hub")
                    return
                self._menu_background.invalidate(msg.chat.id, msg.id)
                self._clear_hub_state(msg.chat.id, self._step_user_id(c))
                func(c)
            except Exception:
                logger.exception("Hub callback failed")
                if getattr(c, "message", None):
                    self._alert(c, "Не удалось выполнить действие · откройте /hub и повторите попытку")
            finally:
                if cb_id is not None:
                    with self._acked_lock:
                        was_acked = cb_id in self._acked_callbacks
                    if not was_acked:
                        try:
                            self._ack(c)
                        except Exception:
                            logger.debug("Could not acknowledge callback", exc_info=True)
                    self.transport._unack(cb_id)
        return wrapper

    def main_menu(self, c: CallbackQuery) -> None:
        msg = c.message
        if msg is None:
            return
        chat_id = msg.chat.id
        msg_id = msg.id
        text, kb = self._main_content(c.from_user)
        self._edit_html(text, chat_id, msg_id, reply_markup=kb)

        def redraw() -> None:
            new_text, new_kb = self._main_content(c.from_user)
            if new_text != text or new_kb.to_json() != kb.to_json():
                self._edit_html(new_text, chat_id, msg_id, reply_markup=new_kb)

        self._schedule_menu(chat_id, msg_id, c.from_user, redraw)

    def resources_menu(self, c: CallbackQuery) -> None:
        msg = c.message
        if msg is None:
            return
        text, kb = render_resources()
        self._edit_html(text, msg.chat.id, msg.id, reply_markup=kb, disable_web_page_preview=True)

    def cancel_step(self, c: CallbackQuery) -> None:
        msg = c.message
        if msg is None:
            return
        self._clear_hub_state(msg.chat.id, self._step_user_id(c))
        self.main_menu(c)

    def toggle_notify(self, c: CallbackQuery, return_to_main: bool = False) -> Any:
        try:
            update_data(lambda d: d.__setitem__("notify_updates", not d.get("notify_updates", True)))
        except OSError:
            logger.exception("Failed toggling notify_updates")
            return self._alert(c, "Не удалось сохранить настройку")
        if return_to_main:
            self.main_menu(c)
        else:
            self.settings_menu(c)
        return None

    @staticmethod
    def _shown_plugin_update_version(message: Any, callback_data: Optional[str]) -> Optional[str]:
        if not callback_data:
            return None
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "keyboard", ()) or ():
            for button in row:
                if button.callback_data == callback_data and button.text.startswith("Обновить до "):
                    return button.text.removeprefix("Обновить до ").strip() or None
        return None

    def remind_handler(self, c: CallbackQuery, pid_ver: Optional[str]) -> Any:
        if not pid_ver:
            return self._alert(c, "Некорректные данные")
        msg = c.message
        shown_version = self._shown_plugin_update_version(msg, f"hub:upd:{pid_ver}")
        if shown_version:
            pid_ver = f"{pid_ver}_{shown_version}"
        try:
            update_data(lambda d: d.setdefault("notified_updates", {}).__setitem__(pid_ver, time.time() + 86400))
        except OSError as exc:
            return self._alert(c, f"Ошибка сохранения: {exc}")

        self._alert(c, "Напоминание отложено на 24 часа")
        if msg is not None:
            try:
                self.bot.delete_message(msg.chat.id, msg.id)
            except Exception:
                logger.debug("Could not delete reminder message", exc_info=True)
        return CB_ANSWERED

    def toggle_notify_msg_handler(self, c: CallbackQuery) -> Any:
        try:
            updated, _ = update_data(lambda d: d.__setitem__("notify_updates", not d.get("notify_updates", True)))
        except OSError as exc:
            return self._alert(c, f"Ошибка сохранения: {exc}")

        enabled = updated.get("notify_updates", True)
        self._alert(c, "Уведомления включены" if enabled else "Уведомления выключены", show_alert=False)
        msg = c.message
        rebuilt = rebuild_notification_toggle_markup(getattr(msg, "reply_markup", None), enabled)
        if msg is not None and rebuilt is not None:
            try:
                _call_tg_html(
                    lambda _text, markup: self.bot.edit_message_reply_markup(
                        msg.chat.id, msg.id, reply_markup=markup),
                    "", reply_markup=rebuilt, ignore_not_modified=True,
                )
            except Exception:
                logger.exception("Could not update notification button markup")
                return self._alert(c, "Настройка сохранена · откройте /hub, чтобы увидеть текущее состояние")
        return CB_ANSWERED


def _make_exact_filter(name: str) -> Callable[[CallbackQuery], bool]:
    def _matches(c: CallbackQuery) -> bool:
        data = getattr(c, "data", None)
        return isinstance(data, str) and data == name
    return _matches


def _make_prefix_filter(prefix: str) -> Callable[[CallbackQuery], bool]:
    def _matches(c: CallbackQuery) -> bool:
        data = getattr(c, "data", None)
        return isinstance(data, str) and data.startswith(prefix)
    return _matches


def _make_prefix_callback(
    prefix: str,
    handler: Callable[[CallbackQuery, Optional[str]], Any],
) -> Callable[[CallbackQuery], Any]:
    def _invoke(c: CallbackQuery) -> Any:
        return handler(c, _parse_cb_arg(getattr(c, "data", None), prefix))
    return _invoke


def init_cardinal(cardinal: Optional[Cardinal]) -> Optional[HubController]:
    """Register Cardinal commands, callback routes, and message handlers."""
    configure_file_logging()
    tg = getattr(cardinal, "telegram", None)
    bot = getattr(tg, "bot", None)
    if cardinal is None or tg is None or bot is None:
        logger.warning("Skipping W1bbex Hub Telegram registration: Telegram bot is disabled or unavailable")
        return None
    controller = HubController(cardinal)

    try:
        cardinal.add_telegram_commands(UUID, [("hub", "Управление W1bbex Hub", True)])
    except Exception:
        logger.exception("Не удалось зарегистрировать команды W1bbex Hub")

    exact_routes: dict[str, Callable[[CallbackQuery], Any]] = {
        "hub:main": controller.main_menu,
        "hub:plugins_menu": lambda c: controller.plugins_menu(c, force_refresh=False),
        "hub:cancel_step": controller.cancel_step,
        "hub:activate_key": controller.activate_key_handler,
        "hub:licenses": controller.show_licenses,
        "hub:resources": controller.resources_menu,
        "hub:settings": controller.settings_menu,
        "hub:toggle_auto_check": controller.toggle_auto_check,
        "hub:check_updates": controller.check_updates_menu,
        "hub:check_interval": controller.check_interval_menu,
        "hub:custom_interval": controller.custom_interval_prompt,
        "hub:environment": controller.environment_menu,
        "hub:update_hub": controller.hub_release_menu,
        "hub:download_hub": controller.hub_release_menu,
        "hub:toggle_notify": controller.toggle_notify,
        "hub:toggle_notify_main": lambda c: controller.toggle_notify(c, return_to_main=True),
        "hub:toggle_notify_from_msg": controller.toggle_notify_msg_handler,
    }
    prefix_routes: tuple[tuple[str, Callable[[CallbackQuery, Optional[str]], Any]], ...] = (
        ("hub:cb:", controller.dispatch_compact_callback),
        ("hub:set_interval:", controller.set_interval_callback),
        ("hub:plugin_enable:", lambda c, arg: controller.set_plugin_enabled(c, arg, True)),
        ("hub:plugin_disable:", lambda c, arg: controller.set_plugin_enabled(c, arg, False)),
        ("hub:info:", controller.plugin_info_menu),
        ("hub:description:", lambda c, arg: controller.plugin_info_menu(c, arg, view="description")),
        ("hub:diagnostics:", lambda c, arg: controller.plugin_info_menu(c, arg, view="diagnostics")),
        ("hub:catalog:", controller.catalog_page),
        ("hub:install:", lambda c, arg: controller.install_plugin(c, arg, background=True)),
        ("hub:upd:", controller.update_plugin),
        (
            "hub:download_hub:",
            lambda c, arg: controller.hub_update_handler(c, background=True, confirmed_version=arg)
            if arg else controller.hub_release_menu(c),
        ),
        ("hub:trial:", controller.trial_request),
        ("hub:trial_confirm:", lambda c, arg: controller.trial_confirm(c, arg, background=True)),
        ("hub:delete_confirm:", controller.delete_confirm_handler),
        ("hub:delete:", controller.delete_plugin_handler),
        ("hub:remind:", controller.remind_handler),
        ("hub:restart:", controller.restart_cardinal_handler),
        ("hub:open:", controller.open_plugin_handler),
    )
    controller.set_routes(exact_routes, prefix_routes)
    try:
        for cb_name, exact_fn in exact_routes.items():
            tg.cbq_handler(
                controller.wrap_cb(exact_fn),
                func=_make_exact_filter(cb_name),
            )
        for prefix, prefix_fn in prefix_routes:
            tg.cbq_handler(
                controller.wrap_cb(_make_prefix_callback(prefix, prefix_fn)),
                func=_make_prefix_filter(prefix),
            )
    except Exception:
        logger.exception("Hub callback registration error")

    register_msg = getattr(tg, "msg_handler", None)
    if callable(register_msg):
        register_msg(controller.hub_command, commands=["hub"])
        register_msg(
            controller.set_key_command,
            func=lambda m: bool(getattr(m, "text", None) and m.text.startswith("!hub_key")),
        )
        register_msg(controller._handle_step_message, func=controller._is_hub_step_message)
    else:
        bot.message_handler(commands=["hub"])(controller.hub_command)
        bot.message_handler(func=lambda m: bool(getattr(m, "text", None) and m.text.startswith("!hub_key")))(
            controller.set_key_command
        )
        bot.message_handler(func=controller._is_hub_step_message)(controller._handle_step_message)
    logger.info("Initialized W1bbex Hub v%s (pre_init)", VERSION)
    return controller


def custom_init(cardinal: Cardinal) -> None:
    """Cardinal BIND_TO_PRE_INIT entry point."""
    lifecycle.prepare_lifecycle_for_init()
    controller = init_cardinal(cardinal)
    lifecycle.start_lifecycle_workers(cardinal, arm_fallback=controller is not None)
