"""Hub self-update and Cardinal restart action handlers."""

from __future__ import annotations

import os
import time
from typing import Any

from telebot.types import CallbackQuery

from . import hub_api, installer
from .core import extract_py_plugin_metadata
from .plugin_inspector import get_disk_hub_pending_version
from .post_restart import save_restart_marker
from .runtime import CB_ANSWERED, PATHS, STOP_EVENT, logger, start_tracked_thread
from .session_state import HubSessionState
from .storage import load_data, save_pending_restart
from .transport import TelegramTransport
from .ui import render_hub_update_error, render_hub_update_result, render_restart_in_progress


class HubUpdateActions:
    """Handle Cardinal restarts and W1bbex Hub self-updates."""

    def __init__(
        self,
        transport: TelegramTransport,
        session: HubSessionState,
    ) -> None:
        self.transport = transport
        self.session = session

    def _refresh_or_create_restart_marker(self, chat_id: Any, msg_id: Any, action: str, pid: str) -> None:
        existing = load_data().get("pending_restart")
        if (
            isinstance(existing, dict)
            and existing.get("action") == action
            and str(existing.get("plugin_id") or "") == pid
        ):
            payload = dict(existing)
            payload["chat_id"] = chat_id
            payload["message_id"] = msg_id
            payload["created_at"] = time.time()
            try:
                save_pending_restart(payload)
            except OSError:
                logger.exception("Failed updating pending_restart before reboot")
            return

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
        save_restart_marker(
            action=action,
            chat_id=chat_id,
            message_id=msg_id,
            plugin_id=pid,
            plugin_name=plugin_label,
            target_version=target_version,
            expected_uuid=expected_uuid,
        )

    def restart_cardinal_handler(self, c: CallbackQuery, arg: str | None) -> Any:
        msg_obj = c.message
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")
        blocker = self.session.try_begin_restart()
        if blocker is not None:
            return self.transport.alert(c, blocker)
        try:
            parts = (arg or "general").split(":", 1)
            action = parts[0] or "general"
            pid = parts[1] if len(parts) > 1 else ""
            raw_msg_id = getattr(msg_obj, "message_id", None)
            msg_id = raw_msg_id if raw_msg_id is not None else getattr(msg_obj, "id", None)

            self._refresh_or_create_restart_marker(msg_obj.chat.id, msg_id, action, pid)
            logger.info(
                "Restarting Cardinal via Hub (action=%s pid=%s chat_id=%s msg_id=%s)",
                action,
                pid or "-",
                msg_obj.chat.id,
                msg_id,
            )
            try:
                self.transport.edit_html(render_restart_in_progress(), msg_obj.chat.id, msg_obj.id)
            except Exception:
                logger.debug("Could not edit restart-in-progress message", exc_info=True)
            try:
                self.transport.ack(c, "Перезапуск запущен")
            except Exception:
                logger.debug("Could not acknowledge restart callback", exc_info=True)
            installer.trigger_cardinal_restart()
            return CB_ANSWERED
        finally:
            self.session.end_action("restart")

    def run_hub_update(self, msg_obj: Any, action_key: str, *, confirmed_version: str | None = None) -> None:
        try:
            self.transport.edit_html("<i>Скачивание обновления Hub...</i>", msg_obj.chat.id, msg_obj.id)
            if confirmed_version is None:
                ok, message = installer.download_and_update_hub()
            else:
                ok, message = installer.download_and_update_hub(confirmed_version=confirmed_version)
            if ok:
                disk_ver = None
                if PATHS.hub_file and os.path.isfile(PATHS.hub_file):
                    disk_ver = extract_py_plugin_metadata(PATHS.hub_file).get("version")
                save_restart_marker(
                    action="hub",
                    chat_id=msg_obj.chat.id,
                    message_id=msg_obj.id,
                    target_version=str(disk_ver or ""),
                )
                logger.info("Downloaded Hub update v%s; saved pending_restart marker", disk_ver or "?")
                text, kb = render_hub_update_result(str(disk_ver) if disk_ver else None)
                if not STOP_EVENT.is_set():
                    self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                return
            text, kb = render_hub_update_error(message)
            if not STOP_EVENT.is_set():
                self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
        except Exception:
            logger.exception("Async Hub update failed")
            if not STOP_EVENT.is_set():
                try:
                    text, kb = render_hub_update_error("Неожиданная ошибка при загрузке обновления Hub.")
                    self.transport.edit_html(text, msg_obj.chat.id, msg_obj.id, reply_markup=kb)
                except Exception:
                    logger.debug("Could not display Hub update error", exc_info=True)
        finally:
            self.session.end_action(action_key)

    def hub_update_handler(
        self, c: CallbackQuery, *, background: bool = False, confirmed_version: str | None = None
    ) -> Any:
        msg_obj = getattr(c, "message", None)
        if msg_obj is None:
            return self.transport.alert(c, "Сообщение устарело. Откройте /hub заново.")
        action_key = "update_hub"
        if not self.session.try_begin_action(action_key):
            return self.transport.alert(c, "Обновление Hub уже выполняется · подождите")
        try:
            self.transport.ack(c, "Загружаю обновление Hub")
        except Exception:
            logger.debug("Early callback ack failed for hub_update_handler", exc_info=True)

        version_kwargs = {"confirmed_version": confirmed_version} if confirmed_version is not None else {}
        if background:
            try:
                start_tracked_thread(
                    self.run_hub_update,
                    args=(msg_obj, action_key),
                    kwargs=version_kwargs,
                    name="hub-self-update",
                )
            except Exception:
                self.session.end_action(action_key)
                raise
            return CB_ANSWERED

        self.run_hub_update(msg_obj, action_key, **version_kwargs)
        return CB_ANSWERED
