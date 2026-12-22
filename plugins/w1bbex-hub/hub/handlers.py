"""Hub Telegram controller wiring, routing table, and Cardinal command registration."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from telebot.types import CallbackQuery

from . import lifecycle
from .hub_actions import HubActions
from .menu_background import MenuBackground
from .navigation import HubNavigation
from .runtime import CB_ANSWERED, UUID, VERSION, configure_file_logging, logger
from .session_state import HubSessionState
from .storage import update_data
from .transport import TelegramTransport, call_tg_html, is_authorized
from .ui import (
    rebuild_notification_toggle_markup,
    render_resources,
    resolve_callback_data,
)

if TYPE_CHECKING:
    from cardinal import Cardinal


def _parse_cb_arg(data: str | None, prefix: str) -> str | None:
    if not data or not data.startswith(prefix):
        return None
    return data[len(prefix):] or None


class HubController:
    """Composes Hub services and handles callback routing, wrapping, and global actions."""

    def __init__(self, cardinal: Any) -> None:
        self.cardinal = cardinal
        self.tg = cardinal.telegram
        self.bot = self.tg.bot
        self.transport = TelegramTransport(self.bot)
        self.session = HubSessionState()
        self.menu_background = MenuBackground()
        self._exact_routes: dict[str, Callable[[CallbackQuery], Any]] = {}
        self._prefix_routes: tuple[tuple[str, Callable[[CallbackQuery, str | None], Any]], ...] = ()
        self.navigation = HubNavigation(
            cardinal,
            self.transport,
            self.session,
            self.menu_background,
        )
        self.actions = HubActions(
            cardinal,
            self.transport,
            self.session,
            on_main_menu=self.navigation.main_menu,
            on_main_content=self.navigation.main_content,
            on_hub_command=self.navigation.hub_command,
            on_safe_refresh=self.navigation.safe_refresh_callback_screen,
            on_interval_input=self.navigation.process_interval_input,
        )

    def set_routes(
        self,
        exact_routes: dict[str, Callable[[CallbackQuery], Any]],
        prefix_routes: tuple[tuple[str, Callable[[CallbackQuery, str | None], Any]], ...],
    ) -> None:
        """Store route tables so compact callback tokens can dispatch through the same handlers."""
        self._exact_routes = exact_routes
        self._prefix_routes = prefix_routes

    def dispatch_compact_callback(self, c: CallbackQuery, _arg: str | None = None) -> Any:
        """Resolve a tokenized callback_data and execute the matching Hub route."""
        resolved = resolve_callback_data(getattr(c, "data", None))
        if not resolved or resolved == getattr(c, "data", None):
            return self.transport.alert(c, "Кнопка устарела · откройте /hub заново.")
        fn = self._exact_routes.get(resolved)
        if fn is not None:
            return fn(c)
        for prefix, handler in self._prefix_routes:
            if resolved.startswith(prefix):
                return handler(c, _parse_cb_arg(resolved, prefix))
        return self.transport.alert(c, "Действие не найдено · откройте /hub заново.")

    def wrap_cb(self, func: Callable[[CallbackQuery], Any]) -> Callable[[CallbackQuery], None]:
        def wrapper(c: CallbackQuery) -> None:
            cb_id = getattr(c, "id", None)
            try:
                if not is_authorized(self.tg, getattr(c, "from_user", None)):
                    self.transport.ack(c)
                    return
                msg = c.message
                if msg is None:
                    self.transport.alert(c, "Сообщение устарело · откройте /hub")
                    return
                self.menu_background.invalidate(msg.chat.id, msg.id)
                self.session.clear_step_state(self.tg, msg.chat.id, self.session.step_user_id(c))
                func(c)
            except Exception:
                logger.exception("Hub callback failed")
                if getattr(c, "message", None):
                    self.transport.alert(c, "Не удалось выполнить действие · откройте /hub и повторите попытку")
            finally:
                if cb_id is not None:
                    if not self.transport.is_acked(c):
                        try:
                            self.transport.ack(c)
                        except Exception:
                            logger.debug("Could not acknowledge callback", exc_info=True)
                    self.transport.release_callback(c)
        return wrapper

    def resources_menu(self, c: CallbackQuery) -> None:
        msg = c.message
        if msg is None:
            return
        text, kb = render_resources()
        self.transport.edit_html(text, msg.chat.id, msg.id, reply_markup=kb, disable_web_page_preview=True)

    def cancel_step(self, c: CallbackQuery) -> None:
        msg = c.message
        if msg is None:
            return
        self.session.clear_step_state(self.tg, msg.chat.id, self.session.step_user_id(c))
        self.navigation.main_menu(c)

    def toggle_notify(self, c: CallbackQuery, return_to_main: bool = False) -> Any:
        try:
            update_data(lambda d: d.__setitem__("notify_updates", not d.get("notify_updates", True)))
        except OSError:
            logger.exception("Failed toggling notify_updates")
            return self.transport.alert(c, "Не удалось сохранить настройку")
        if return_to_main:
            self.navigation.main_menu(c)
        else:
            self.navigation.settings_menu(c)
        return None

    @staticmethod
    def _shown_plugin_update_version(message: Any, callback_data: str | None) -> str | None:
        if not callback_data:
            return None
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "keyboard", ()) or ():
            for button in row:
                if button.callback_data == callback_data and button.text.startswith("Обновить до "):
                    return button.text.removeprefix("Обновить до ").strip() or None
        return None

    def install_plugin(self, c: CallbackQuery, plugin_name: str | None, *, background: bool = False) -> Any:
        version = self._shown_plugin_update_version(getattr(c, "message", None), getattr(c, "data", None))
        if version:
            return self.actions.install_plugin(c, plugin_name, background=background, confirmed_version=version)
        return self.actions.install_plugin(c, plugin_name, background=background)

    def update_plugin(self, c: CallbackQuery, arg: str | None) -> Any:
        plugin_name, _, version = (arg or "").rpartition(":")
        if not plugin_name or not version:
            return self.navigation.plugin_info_menu(c, arg)
        return self.actions.install_plugin(c, plugin_name, background=True, confirmed_version=version)

    def remind_handler(self, c: CallbackQuery, pid_ver: str | None) -> Any:
        if not pid_ver:
            return self.transport.alert(c, "Некорректные данные")
        msg = c.message
        shown_version = self._shown_plugin_update_version(msg, f"hub:upd:{pid_ver}")
        if shown_version:
            pid_ver = f"{pid_ver}_{shown_version}"
        try:
            def _mark_remind(d: dict[str, Any], key: str = pid_ver) -> None:
                notified = d.get("notified_updates")
                if not isinstance(notified, dict):
                    notified = {}
                    d["notified_updates"] = notified
                notified[key] = time.time() + 86400

            update_data(_mark_remind)
        except OSError:
            logger.exception("Failed saving update reminder for %s", pid_ver)
            return self.transport.alert(c, "Ошибка сохранения настроек.")

        self.transport.alert(c, "Напоминание отложено на 24 часа")
        if msg is not None:
            try:
                self.bot.delete_message(msg.chat.id, msg.id)
            except Exception:
                logger.debug("Could not delete reminder message", exc_info=True)
        return CB_ANSWERED

    def toggle_notify_msg_handler(self, c: CallbackQuery) -> Any:
        try:
            updated, _ = update_data(lambda d: d.__setitem__("notify_updates", not d.get("notify_updates", True)))
        except OSError:
            logger.exception("Failed saving notify_updates toggle")
            return self.transport.alert(c, "Ошибка сохранения настроек.")

        enabled = updated.get("notify_updates", True)
        self.transport.alert(c, "Уведомления включены" if enabled else "Уведомления выключены", show_alert=False)
        msg = c.message
        rebuilt = rebuild_notification_toggle_markup(getattr(msg, "reply_markup", None), enabled)
        if msg is not None and rebuilt is not None:
            try:
                call_tg_html(
                    lambda _text, markup: self.bot.edit_message_reply_markup(
                        msg.chat.id, msg.id, reply_markup=markup),
                    "", reply_markup=rebuilt, ignore_not_modified=True,
                )
            except Exception:
                logger.exception("Could not update notification button markup")
                return self.transport.alert(c, "Настройка сохранена · откройте /hub, чтобы увидеть текущее состояние")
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
    handler: Callable[[CallbackQuery, str | None], Any],
) -> Callable[[CallbackQuery], Any]:
    def _invoke(c: CallbackQuery) -> Any:
        return handler(c, _parse_cb_arg(getattr(c, "data", None), prefix))
    return _invoke


def _build_routes(
    controller: HubController,
) -> tuple[dict[str, Callable[[CallbackQuery], Any]], tuple[tuple[str, Callable[[CallbackQuery, str | None], Any]], ...]]:
    """Build exact and prefix callback routing tables for W1bbex Hub."""
    nav = controller.navigation
    actions = controller.actions
    exact_routes: dict[str, Callable[[CallbackQuery], Any]] = {
        "hub:main": nav.main_menu,
        "hub:plugins_menu": lambda c: nav.plugins_menu(c, force_refresh=False),
        "hub:cancel_step": controller.cancel_step,
        "hub:activate_key": actions.activate_key_handler,
        "hub:licenses": nav.show_licenses,
        "hub:resources": controller.resources_menu,
        "hub:settings": nav.settings_menu,
        "hub:toggle_auto_check": nav.toggle_auto_check,
        "hub:check_updates": nav.check_updates_menu,
        "hub:check_interval": nav.check_interval_menu,
        "hub:custom_interval": nav.custom_interval_prompt,
        "hub:environment": nav.environment_menu,
        "hub:update_hub": nav.hub_release_menu,
        "hub:download_hub": nav.hub_release_menu,
        "hub:toggle_notify": controller.toggle_notify,
        "hub:toggle_notify_main": lambda c: controller.toggle_notify(c, return_to_main=True),
        "hub:toggle_notify_from_msg": controller.toggle_notify_msg_handler,
    }
    prefix_routes: tuple[tuple[str, Callable[[CallbackQuery, str | None], Any]], ...] = (
        ("hub:cb:", controller.dispatch_compact_callback),
        ("hub:set_interval:", nav.set_interval_callback),
        ("hub:plugin_enable:", lambda c, arg: nav.set_plugin_enabled(c, arg, True)),
        ("hub:plugin_disable:", lambda c, arg: nav.set_plugin_enabled(c, arg, False)),
        ("hub:info:", nav.plugin_info_menu),
        ("hub:description:", lambda c, arg: nav.plugin_info_menu(c, arg, view="description")),
        ("hub:diagnostics:", lambda c, arg: nav.plugin_info_menu(c, arg, view="diagnostics")),
        ("hub:catalog:", nav.catalog_page),
        ("hub:install:", lambda c, arg: controller.install_plugin(c, arg, background=True)),
        ("hub:upd:", controller.update_plugin),
        (
            "hub:download_hub:",
            lambda c, arg: actions.hub_update_handler(c, background=True, confirmed_version=arg)
            if arg else nav.hub_release_menu(c),
        ),
        ("hub:trial:", actions.trial_request),
        ("hub:trial_confirm:", lambda c, arg: actions.trial_confirm(c, arg, background=True)),
        ("hub:delete_confirm:", actions.delete_confirm_handler),
        ("hub:delete:", actions.delete_plugin_handler),
        ("hub:remind:", controller.remind_handler),
        ("hub:restart:", actions.restart_cardinal_handler),
        ("hub:open:", actions.open_plugin_handler),
    )
    return exact_routes, prefix_routes


def _register_message_handlers(tg: Any, bot: Any, nav: HubNavigation, actions: HubActions) -> None:
    def _is_hub_key(m: Any) -> bool:
        return bool(getattr(m, "text", None) and m.text.startswith("!hub_key"))

    register_msg = getattr(tg, "msg_handler", None)
    if callable(register_msg):
        register_msg(nav.hub_command, commands=["hub"])
        register_msg(actions.set_key_command, func=_is_hub_key)
        register_msg(actions.handle_step_message, func=actions.is_hub_step_message)
    else:
        bot.message_handler(commands=["hub"])(nav.hub_command)
        bot.message_handler(func=_is_hub_key)(actions.set_key_command)
        bot.message_handler(func=actions.is_hub_step_message)(actions.handle_step_message)


def init_cardinal(cardinal: Cardinal | None) -> HubController | None:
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
        logger.exception("Failed to register W1bbex Hub commands")

    exact_routes, prefix_routes = _build_routes(controller)
    controller.set_routes(exact_routes, prefix_routes)
    try:
        for cb_name, exact_fn in exact_routes.items():
            tg.cbq_handler(controller.wrap_cb(exact_fn), func=_make_exact_filter(cb_name))
        for prefix, prefix_fn in prefix_routes:
            tg.cbq_handler(controller.wrap_cb(_make_prefix_callback(prefix, prefix_fn)), func=_make_prefix_filter(prefix))
    except Exception:
        logger.exception("Hub callback registration error")

    _register_message_handlers(tg, bot, controller.navigation, controller.actions)
    logger.info("Initialized W1bbex Hub v%s (pre_init)", VERSION)
    return controller


def custom_init(cardinal: Cardinal) -> None:
    """Cardinal BIND_TO_PRE_INIT entry point."""
    lifecycle.prepare_lifecycle_for_init()
    controller = init_cardinal(cardinal)
    lifecycle.start_lifecycle_workers(cardinal, arm_fallback=controller is not None)
