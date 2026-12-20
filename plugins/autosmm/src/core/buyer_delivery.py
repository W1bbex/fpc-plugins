"""Resolve buyer chats and deliver welcome prompts with a persistent claim."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import normalize_chat_id as _normalize_chat_id
from ..models import safe_int as _safe_int
from ..storage import db_order_claims, db_orders
from .buyer_messages import render_welcome_prompt_message, send_confirmed_chunks

logger = logging.getLogger("FPC.autosmm")


def _lookup_cached_chat_id(account: Any, buyer_username: str) -> int | None:
    if not buyer_username or account is None:
        return None
    get_chat_by_name = getattr(account, "get_chat_by_name", None)
    if not callable(get_chat_by_name):
        return None
    try:
        cached_chat_id = getattr(get_chat_by_name(buyer_username), "id", None)
        return cached_chat_id if isinstance(cached_chat_id, int) else None
    except Exception as exc:
        logger.debug(f"get_chat_by_name({buyer_username}) cache lookup failed: {exc}")
        return None


def resolve_buyer_chat_target(c: Cardinal, order_: Any) -> tuple[Any, Any, str]:
    """Resolve buyer numeric chat_id via Cardinal cache first, falling back to get_order only on miss."""
    order_id = getattr(order_, "id", None)
    buyer_id = getattr(order_, "buyer_id", None)
    buyer_username = str(getattr(order_, "buyer_username", None) or "")
    raw_chat_id = getattr(order_, "chat_id", None)
    buyer_chat_id = raw_chat_id if type(raw_chat_id) is int else None
    account = getattr(c, "account", None)

    if buyer_chat_id is None:
        buyer_chat_id = _lookup_cached_chat_id(account, buyer_username)
    if (buyer_chat_id is None or buyer_id is None) and account is not None and callable(getattr(account, "get_order", None)):
        try:
            od_full = account.get_order(order_id)
            full_chat_id = getattr(od_full, "chat_id", None)
            buyer_chat_id = full_chat_id if full_chat_id is not None else buyer_chat_id
            buyer_id = getattr(od_full, "buyer_id", None) if buyer_id is None else buyer_id
            buyer_username = buyer_username or str(getattr(od_full, "buyer_username", None) or "")
        except Exception as exc:
            logger.warning(f"Failed to fetch order #{order_id} details via get_order: {exc}")

    return (raw_chat_id if buyer_chat_id is None else buyer_chat_id), buyer_id, buyer_username


def deliver_welcome_prompt(
    c: Cardinal, order_id: str, cfg: dict[str, Any], *, app_state: rt.AppState, rendered_text: str | None = None
) -> bool:
    record = db_order_claims.claim_welcome_prompt(order_id)
    if record is None:
        return False
    token_field = "welcome_prompt_token"
    token = record[token_field]
    try:
        chat_id = _normalize_chat_id(record.get("chat_id"))
        if chat_id is None:
            order = SimpleNamespace(
                id=order_id, buyer_id=record.get("buyer_id"), buyer_username=record.get("buyer_username")
            )
            chat_id, buyer_id, buyer_username = resolve_buyer_chat_target(c, order)
            chat_id = _normalize_chat_id(chat_id)
            if chat_id is None:
                raise RuntimeError("Не удалось определить чат покупателя")
            if not db_order_claims.update_claimed_order_fields(
                order_id, token_field, token, chat_id=chat_id, buyer_id=buyer_id, buyer_username=buyer_username
            ):
                return False
            with app_state.context_lock:
                waiting = app_state.waiting_for_link.get(order_id)
                if waiting is not None:
                    waiting.update(chat_id=chat_id, buyer_id=buyer_id, buyer_username=buyer_username)
            record.update(chat_id=chat_id, buyer_id=buyer_id, buyer_username=buyer_username)
        text = record.get("welcome_prompt_text") or rendered_text or render_welcome_prompt_message(cfg, record)
        if not db_order_claims.update_claimed_order_fields(order_id, token_field, token, welcome_prompt_text=text):
            return False
        send_confirmed_chunks(
            c, chat_id, text, _safe_int(record.get("welcome_prompt_chunks_sent")) or 0,
            lambda count: db_order_claims.update_claimed_order_fields(
                order_id, token_field, token, welcome_prompt_chunks_sent=count,
                welcome_prompt_lease_until=time.time() + db_orders.WELCOME_PROMPT_LEASE_SECONDS,
            ),
        )
        return db_order_claims.update_claimed_order_fields(
            order_id, token_field, token, welcome_prompt_pending=False, welcome_prompt_sent=True,
            welcome_prompt_text=None, welcome_prompt_chunks_sent=None,
        )
    finally:
        db_order_claims.update_claimed_order_fields(order_id, token_field, token, welcome_prompt_token=None, welcome_prompt_lease_until=None)
