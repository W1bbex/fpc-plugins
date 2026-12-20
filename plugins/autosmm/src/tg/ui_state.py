"""Per-chat Telegram UI navigation, pagination, and step-handler state storage."""

from __future__ import annotations

import time
from typing import Any

from .. import runtime as rt


def set_lot_page_context(chat_id: int, page: int, *, ui: rt.UiCache | None = None) -> int:
    """Store current lot-list pagination index for a chat."""
    target_ui = ui if ui is not None else rt.UI
    page = max(0, int(page or 0))
    with target_ui.context_lock:
        target_ui.lot_page_context[int(chat_id)] = page
    return page


def get_lot_page_context(chat_id: int, *, ui: rt.UiCache | None = None) -> int:
    """Return stored lot-list pagination index for a chat."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        return max(0, int(target_ui.lot_page_context.get(int(chat_id), 0) or 0))


def clear_step_handler(chat_id: int, *, state: rt.AppState | None = None) -> None:
    """Clear any registered TeleBot step handler for a chat."""
    target_state = state if state is not None else rt.STATE
    try:
        target_state.bot.clear_step_handler_by_chat_id(chat_id)
    except Exception as exc:
        rt.logger.debug(f"clear_step_handler_by_chat_id({chat_id}) failed: {exc}")


def set_lot_card_context(
    chat_id: int,
    lot_key: str,
    back_callback: str,
    back_label: str,
    *,
    ui: rt.UiCache | None = None,
) -> None:
    """Remember which lot card and back destination a chat is currently viewing."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        target_ui.lot_card_context[int(chat_id)] = {
            "lot_key": lot_key,
            "back_callback": back_callback,
            "back_label": back_label,
            "created_ts": time.time(),
        }


def get_lot_card_context(chat_id: int, *, ui: rt.UiCache | None = None) -> dict[str, Any] | None:
    """Return a copy of the active lot-card context for a chat."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        raw = target_ui.lot_card_context.get(int(chat_id))
        return dict(raw) if isinstance(raw, dict) else None


def set_lot_input_state(
    chat_id: int,
    lot_key: str,
    mode: str,
    prompt_text: str,
    next_handler: Any,
    *,
    initiator_user_id: int | None = None,
    lot_revision: str | None = None,
    ui: rt.UiCache | None = None,
) -> None:
    """Persist active lot-field edit wizard state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    rt.prune_stale_contexts(ui=target_ui)
    card_ctx = get_lot_card_context(chat_id, ui=target_ui) or {}
    page_val = get_lot_page_context(chat_id, ui=target_ui)
    with target_ui.context_lock:
        target_ui.lot_input_states[int(chat_id)] = {
            "mode": mode,
            "lot_key": lot_key,
            "lot_revision": lot_revision,
            "from": "lot_card",
            "back_target": card_ctx.get("back_callback") or "asmm:lot_settings",
            "back_label": card_ctx.get("back_label") or "◀️ Назад",
            "page": page_val,
            "prompt_text": prompt_text,
            "next_handler": next_handler,
            "initiator_user_id": initiator_user_id,
            "created_ts": time.time(),
        }


def get_lot_input_state(chat_id: int, *, ui: rt.UiCache | None = None) -> dict[str, Any] | None:
    """Return a copy of active lot-field edit wizard state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        raw = target_ui.lot_input_states.get(int(chat_id))
        return dict(raw) if isinstance(raw, dict) else None


def clear_lot_input_state(chat_id: int, *, ui: rt.UiCache | None = None) -> None:
    """Clear active lot-field edit wizard state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        target_ui.lot_input_states.pop(int(chat_id), None)


def set_ui_input_state(
    chat_id: int,
    prompt_text: str,
    next_handler: Any,
    *handler_args: Any,
    back_target: str = "asmm:return_to_settings",
    cancel_target: str | None = None,
    initiator_user_id: int | None = None,
    ui: rt.UiCache | None = None,
) -> None:
    """Persist generic Telegram step-input wizard state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    rt.prune_stale_contexts(ui=target_ui)
    with target_ui.context_lock:
        target_ui.ui_input_states[int(chat_id)] = {
            "prompt_text": prompt_text,
            "next_handler": next_handler,
            "handler_args": tuple(handler_args),
            "back_target": back_target,
            "cancel_target": cancel_target,
            "initiator_user_id": initiator_user_id,
            "created_ts": time.time(),
        }


def get_ui_input_state(chat_id: int, *, ui: rt.UiCache | None = None) -> dict[str, Any] | None:
    """Return a copy of generic step-input wizard state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        raw = target_ui.ui_input_states.get(int(chat_id))
        return dict(raw) if isinstance(raw, dict) else None


def clear_ui_input_state(chat_id: int, *, ui: rt.UiCache | None = None) -> None:
    """Clear generic step-input wizard state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    with target_ui.context_lock:
        target_ui.ui_input_states.pop(int(chat_id), None)


def clear_navigation_states(chat_id: int, *, ui: rt.UiCache | None = None) -> None:
    """Drop all transient lot/input/card navigation state for a chat."""
    target_ui = ui if ui is not None else rt.UI
    key = int(chat_id)
    with target_ui.context_lock:
        target_ui.lot_input_states.pop(key, None)
        target_ui.ui_input_states.pop(key, None)
        target_ui.lot_card_context.pop(key, None)


def clear_autosmm_memory_contexts(
    *,
    state: rt.AppState | None = None,
    ui: rt.UiCache | None = None,
) -> None:
    """Reset in-memory buyer and Telegram UI wizard states."""
    rt.clear_memory_contexts(state=state, ui=ui)
