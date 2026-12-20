"""Coalesced background refresh for open Hub screens."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable

from .runtime import CACHE_TTL_SECONDS, STOP_EVENT, VERSION, logger


class MenuBackground:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.version = (VERSION, False)
        self.checked = 0.0
        self.running = False
        self.serial = 0
        self.views: dict[tuple[int, int], int] = {}
        self.watchers: dict[tuple[int, int], tuple[int, Callable[[], None]]] = {}

    def invalidate(self, chat: int, message: int) -> None:
        with self.lock:
            self.views.pop((chat, message), None)
            self.watchers.pop((chat, message), None)

    def _evict_if_full(self, key: tuple[int, int]) -> None:
        if len(self.views) <= 128:
            return
        oldest = next(iter(self.views))
        if oldest != key:
            self.views.pop(oldest, None)
            self.watchers.pop(oldest, None)

    def _run_refresh_worker(
        self,
        refresh: Callable[[], tuple[str, bool]],
        is_fresh: Callable[[], bool] | None,
    ) -> None:
        try:
            result = refresh()
            fresh = True if is_fresh is None else bool(is_fresh())
            with self.lock:
                self.version = result
                if fresh:
                    self.checked = time.monotonic()
                self.running = False
                watchers, self.watchers = self.watchers, {}
            self._notify_watchers(watchers)
        except Exception:
            logger.exception("Background menu refresh failed")
            with self.lock:
                self.running = False
                self.watchers.clear()

    def _notify_watchers(self, watchers: dict[tuple[int, int], tuple[int, Callable[[], None]]]) -> None:
        for watched_key, (serial, draw) in watchers.items():
            with self.lock:
                should_draw = not STOP_EVENT.is_set() and self.views.get(watched_key) == serial
            if not should_draw:
                continue
            try:
                draw()
            except Exception:
                logger.exception("Failed refreshing open Hub menu")

    def schedule(self, chat: int, message: int, refresh: Callable[[], tuple[str, bool]],
                 redraw: Callable[[], None], ttl: float = CACHE_TTL_SECONDS,
                 is_fresh: Callable[[], bool] | None = None) -> None:
        with self.lock:
            self.serial += 1
            key = (chat, message)
            self.views[key] = self.serial
            self._evict_if_full(key)
            if self.running:
                self.watchers[key] = (self.serial, redraw)
                return
            if time.monotonic() - self.checked < ttl and self.checked:
                return
            self.watchers[key] = (self.serial, redraw)
            self.running = True

        try:
            threading.Thread(
                target=self._run_refresh_worker,
                args=(refresh, is_fresh),
                name="hub-menu-refresh",
                daemon=True,
            ).start()
        except Exception:
            logger.exception("Failed to start background menu refresh thread")
            with self.lock:
                self.running = False
                self.watchers.clear()
