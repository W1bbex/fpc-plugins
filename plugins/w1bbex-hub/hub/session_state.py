"""Session state holder for Hub UI views, multi-step input flows, and in-flight actions."""

from __future__ import annotations

import collections
import threading
from typing import Any

STATE_AWAIT_KEY = "hub:await_key"
STATE_AWAIT_INTERVAL = "hub:await_interval"
HUB_STEP_STATES = frozenset({STATE_AWAIT_KEY, STATE_AWAIT_INTERVAL})

_CATALOG_VIEWS_MAX = 128
_HUB_STATES_MAX = 256


class HubSessionState:
    """Owns ephemeral per-chat catalog views, fallback step states, and action guards."""

    def __init__(self) -> None:
        self._views_lock = threading.Lock()
        self._catalog_views: dict[tuple[int, int], str] = {}
        self._hub_states: collections.OrderedDict[tuple[int, int], dict[str, Any]] = collections.OrderedDict()
        self._actions_lock = threading.Lock()
        self._in_flight_actions: set[str] = set()

    def set_catalog_view(self, chat_id: int, message_id: int, view: str) -> None:
        with self._views_lock:
            self._catalog_views[(chat_id, message_id)] = view
            if len(self._catalog_views) > _CATALOG_VIEWS_MAX:
                self._catalog_views.pop(next(iter(self._catalog_views)))

    def get_catalog_view(self, chat_id: int, message_id: int) -> str:
        with self._views_lock:
            return self._catalog_views.get((chat_id, message_id), "all")

    def try_begin_action(self, key: str) -> bool:
        with self._actions_lock:
            if key in self._in_flight_actions:
                return False
            self._in_flight_actions.add(key)
            return True

    def try_begin_restart(self) -> str | None:
        """Atomically acquire restart guard when no mutation or Hub update is running."""
        with self._actions_lock:
            if "restart" in self._in_flight_actions:
                return "Перезапуск уже выполняется · подождите"
            if "update_hub" in self._in_flight_actions:
                return "Дождитесь завершения обновления Hub перед перезапуском"
            if any(key.startswith("mutation:") for key in self._in_flight_actions):
                return "Дождитесь завершения операции над плагином перед перезапуском"
            self._in_flight_actions.add("restart")
            return None

    def is_action_in_flight(self, key: str) -> bool:
        with self._actions_lock:
            return key in self._in_flight_actions

    def end_action(self, key: str) -> None:
        with self._actions_lock:
            self._in_flight_actions.discard(key)

    @staticmethod
    def step_user_id(event: Any) -> int:
        user = getattr(event, "from_user", None)
        uid = getattr(user, "id", None)
        if uid is not None:
            return int(uid)
        msg = getattr(event, "message", event)
        chat = getattr(msg, "chat", None)
        return int(getattr(chat, "id", 0))

    def set_step_state(
        self,
        tg: Any,
        chat_id: int,
        message_id: int,
        user_id: int,
        state: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        set_state = getattr(tg, "set_state", None)
        if callable(set_state):
            set_state(chat_id, message_id, user_id, state, data or {})
            return
        with self._views_lock:
            key = (chat_id, user_id)
            self._hub_states[key] = {
                "state": state,
                "mid": message_id,
                "data": data or {},
            }
            self._hub_states.move_to_end(key)
            while len(self._hub_states) > _HUB_STATES_MAX:
                self._hub_states.popitem(last=False)

    def get_step_state(self, tg: Any, chat_id: int, user_id: int) -> dict[str, Any] | None:
        get_state = getattr(tg, "get_state", None)
        if callable(get_state):
            entry = get_state(chat_id, user_id)
        else:
            with self._views_lock:
                entry = self._hub_states.get((chat_id, user_id))
        if isinstance(entry, dict) and entry.get("state") in HUB_STEP_STATES:
            return entry
        return None

    def clear_step_state(self, tg: Any, chat_id: int, user_id: int) -> None:
        if self.get_step_state(tg, chat_id, user_id) is None:
            return
        clear_state = getattr(tg, "clear_state", None)
        if callable(clear_state):
            clear_state(chat_id, user_id, False)
            return
        with self._views_lock:
            self._hub_states.pop((chat_id, user_id), None)
