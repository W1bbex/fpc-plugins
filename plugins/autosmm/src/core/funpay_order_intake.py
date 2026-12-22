"""Order intake, lot matching dispatch, and initial buyer welcome flow for FunPay orders."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal
    from FunPayAPI.updater.events import NewOrderEvent

from .. import runtime as rt
from ..models import normalize_chat_id as _normalize_chat_id
from ..models import safe_int as _safe_int
from ..runtime import now_str as _now_str
from ..services.notifications import send_lot_match_manual_alert
from ..storage.storage import get_order_data, load_config, update_order_fields
from .buyer_delivery import deliver_welcome_prompt, resolve_buyer_chat_target
from .buyer_messages import (
    BUYER_LOT_MATCH_MANUAL_TEXT,
    BUYER_LOT_MATCH_MANUAL_UNNOTIFIED_TEXT,
    render_welcome_prompt_message,
    send_buyer_message,
)
from .buyer_state import upsert_buyer_flow_order_record
from .engine import (
    BUYER_STATE_FAILED,
    BUYER_STATE_WAITING_LINK,
    is_lot_match_ambiguous,
    is_lot_match_no_match,
    resolve_lot_by_description,
)
from .event_inbox_sync import sale_currency as _sale_currency
from .event_inbox_sync import sale_timestamp as _sale_timestamp
from .funpay_sync import map_cardinal_order_status_to_funpay_status

logger = logging.getLogger("FPC.autosmm")


def _normalize_order_id(raw_order_id: Any) -> str:
    return str(raw_order_id or "").strip().lstrip("#")


def _resolve_chat_target_with_status(c: Cardinal, order_: Any) -> tuple[Any, Any, str, str | None]:
    """Resolve buyer chat target while capturing status from any full get_order fetch."""
    captured_statuses: list[str | None] = []
    account = getattr(c, "account", None)
    get_order_fn = getattr(account, "get_order", None)
    if account is None or not callable(get_order_fn):
        chat_id, buyer_id, buyer_username = resolve_buyer_chat_target(c, order_)
        return chat_id, buyer_id, buyer_username, None

    def _capturing_get_order(oid: Any) -> Any:
        full_order = get_order_fn(oid)
        captured_statuses.append(map_cardinal_order_status_to_funpay_status(getattr(full_order, "status", None)))
        return full_order

    class _AccountProxy:
        def __getattr__(self, name: str) -> Any:
            if name == "get_order":
                return _capturing_get_order
            return getattr(account, name)

    class _CardinalProxy:
        def __getattr__(self, name: str) -> Any:
            if name == "account":
                return _AccountProxy()
            return getattr(c, name)

    chat_id, buyer_id, buyer_username = resolve_buyer_chat_target(_CardinalProxy(), order_)
    return chat_id, buyer_id, buyer_username, (captured_statuses[-1] if captured_statuses else None)


def handle_unmatched_order(
    c: Cardinal,
    order_id: Any,
    order_desc: str,
    order_price: Any,
    order_amount: Any,
    buyer_chat_id: int,
    buyer_id: Any,
    buyer_username: Any,
    lot_result: dict[str, Any],
    *,
    sale_created_at: int | None = None,
    sale_currency: str | None = None,
) -> None:
    """Persist manual-check record and notify seller/buyer when an order matches ambiguously or fails."""
    if is_lot_match_no_match(lot_result):
        logger.info(
            "AUTO SMM SKIP NON-AUTOSMM ORDER: order=%s, description=%r",
            order_id,
            str(order_desc or "")[:300],
        )
        return

    error_code = str(lot_result.get("error") or "no_match")
    stop_reason = "lot_match_ambiguous" if is_lot_match_ambiguous(lot_result) else "lot_match_failed"
    if get_order_data(str(order_id)) is not None:
        logger.info("DUPLICATE UNMATCHED NEW_ORDER SKIPPED: order=%s", order_id)
        return
    logger.warning("LOT MATCH MANUAL CHECK: order=%s, error=%s", order_id, error_code)
    created = upsert_buyer_flow_order_record(
        chat_id=buyer_chat_id,
        buyer_id=buyer_id,
        buyer_username=buyer_username,
        order_id_funpay=str(order_id),
        lot_title=str(order_desc or "SMM-заказ"),
        order_price=order_price,
        order_amount=order_amount,
        service_id=0,
        real_amount=0,
        service_number=0,
        funpay_status="open",
        state=BUYER_STATE_FAILED,
        saved_link=None,
        sale_created_at=sale_created_at,
        sale_currency=sale_currency,
        create_only=True,
    )
    if created is False:
        logger.info("DUPLICATE UNMATCHED NEW_ORDER SKIPPED ON UPSERT: order=%s", order_id)
        return
    update_order_fields(
        str(order_id),
        status="unknown",
        buyer_flow_state=BUYER_STATE_FAILED,
        status_stop_reason=stop_reason,
        updated_at=_now_str(),
    )
    seller_notified = bool(send_lot_match_manual_alert(order_id, order_desc, lot_result))
    if _normalize_chat_id(buyer_chat_id) is not None:
        send_buyer_message(
            c,
            buyer_chat_id,
            BUYER_LOT_MATCH_MANUAL_TEXT if seller_notified else BUYER_LOT_MATCH_MANUAL_UNNOTIFIED_TEXT,
        )
    else:
        logger.warning("UNMATCHED ORDER BUYER MESSAGE SKIPPED: missing buyer_chat_id for order=#%s", order_id)


def _build_waiting_link_entry(
    *,
    order_id: Any,
    buyer_id: Any,
    buyer_chat_id: int,
    buyer_username: str,
    service_id: int,
    real_amount: int,
    order_price: Any,
    srv_number: int,
    matched_lot_key: Any,
    matched_lot_title: Any,
) -> dict[str, Any]:
    now_ts = time.time()
    return {
        "buyer_id": buyer_id,
        "chat_id": buyer_chat_id,
        "buyer_username": buyer_username,
        "service_id": service_id,
        "real_amount": real_amount,
        "order_id_funpay": str(order_id),
        "price": order_price,
        "service_number": srv_number,
        "lot_key": matched_lot_key,
        "lot_title": matched_lot_title,
        "state": BUYER_STATE_WAITING_LINK,
        "step": "await_link",
        "created_ts": now_ts,
        "updated_ts": now_ts,
    }


def _build_welcome_extra(
    order_: Any,
    *,
    buyer_username: str,
    matched_lot_title: Any,
    real_amount: int,
) -> dict[str, Any]:
    return {
        "buyer_username": buyer_username,
        "lot_title": matched_lot_title,
        "orderDesc": matched_lot_title,
        "order_id_funpay": order_.id,
        "order_price": order_.price,
        "orderPrice": order_.price,
        "order_amount": order_.amount,
        "orderAmount": order_.amount,
        "currency": _sale_currency(order_) or "RUB",
        "total_quantity": real_amount,
        "done_quantity": 0,
        "left_quantity": real_amount,
        "progress_percent": 0,
        "funpay_status": "open",
        "panel_status": "",
    }


def _extract_lot_match_params(order_: Any, lot_result: dict[str, Any]) -> tuple[int, int, int, Any, Any]:
    parsed_sid = _safe_int(lot_result.get("service_id"))
    parsed_amt = _safe_int(lot_result.get("real_amount"))
    parsed_srv = _safe_int(lot_result.get("service_number"))
    return (
        parsed_sid if parsed_sid is not None else 0,
        parsed_amt if parsed_amt is not None else 0,
        parsed_srv if parsed_srv is not None else 1,
        lot_result.get("lot_key"),
        lot_result.get("lot_title") or order_.description,
    )


def _persist_and_notify_matched_order(
    c: Cardinal,
    cfg: dict[str, Any],
    order_: Any,
    buyer_chat_id: int,
    buyer_id: Any,
    buyer_username: str,
    lot_result: dict[str, Any],
) -> None:
    order_id = _normalize_order_id(order_.id)
    existing_order = get_order_data(order_id)
    if existing_order is not None:
        logger.info(
            "DUPLICATE NEW_ORDER EVENT SKIPPED: order=#%s already exists (state=%s, funpay_status=%s)",
            order_id,
            existing_order.get("buyer_flow_state"),
            existing_order.get("funpay_status"),
        )
        return

    service_id, real_amount, srv_number, matched_lot_key, matched_lot_title = _extract_lot_match_params(
        order_, lot_result
    )
    created = upsert_buyer_flow_order_record(
        chat_id=buyer_chat_id,
        buyer_id=buyer_id,
        buyer_username=buyer_username,
        order_id_funpay=str(order_id),
        lot_title=matched_lot_title,
        order_price=order_.price,
        order_amount=order_.amount,
        service_id=service_id,
        real_amount=real_amount,
        service_number=srv_number,
        lot_key=matched_lot_key,
        funpay_status="open",
        state=BUYER_STATE_WAITING_LINK,
        sale_created_at=_sale_timestamp(getattr(order_, "date", None)),
        sale_currency=_sale_currency(order_),
        welcome_prompt_pending=True,
        create_only=True,
    )
    if created is False:
        logger.info("DUPLICATE NEW_ORDER EVENT SKIPPED ON UPSERT: order=#%s", order_id)
        return

    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link[str(order_id)] = _build_waiting_link_entry(
            order_id=order_id,
            buyer_id=buyer_id,
            buyer_chat_id=buyer_chat_id,
            buyer_username=buyer_username,
            service_id=service_id,
            real_amount=real_amount,
            order_price=order_.price,
            srv_number=srv_number,
            matched_lot_key=matched_lot_key,
            matched_lot_title=matched_lot_title,
        )

    order_record = get_order_data(str(order_id)) or {}
    msg_payment = render_welcome_prompt_message(
        cfg,
        order_record,
        extra=_build_welcome_extra(
            order_,
            buyer_username=buyer_username,
            matched_lot_title=matched_lot_title,
            real_amount=real_amount,
        ),
    )
    if _normalize_chat_id(buyer_chat_id) is None:
        logger.info("BUYER PROMPT PENDING: missing buyer_chat_id for order=#%s", order_id)
        return
    try:
        deliver_welcome_prompt(c, str(order_id), cfg, app_state=rt.STATE, rendered_text=msg_payment)
    except Exception as exc:
        logger.warning("Failed to send welcome prompt to buyer for order #%s: %s", order_id, exc)


def handle_new_order_event(c: Cardinal, e: NewOrderEvent) -> None:
    """Handle incoming FunPay NewOrderEvent by matching lot config before any API calls."""
    order_ = e.order
    raw_status = getattr(order_, "status", None)
    if map_cardinal_order_status_to_funpay_status(raw_status) not in (None, "open"):
        return
    order_id = _normalize_order_id(order_.id)
    order_desc = order_.description
    order_price = order_.price
    order_amount = order_.amount
    logger.info(f"New order #{order_id}: {order_desc}, x{order_amount}")

    # Match the lot before any FunPay API calls so non-AutoSMM orders trigger zero HTTP requests.
    lot_result = resolve_lot_by_description(order_desc, order_amount)
    if not lot_result.get("ok"):
        if is_lot_match_no_match(lot_result):
            logger.info(
                "AUTO SMM SKIP NON-AUTOSMM ORDER: order=%s, description=%r",
                order_id,
                str(order_desc or "")[:300],
            )
            return
        buyer_chat_id, buyer_id, buyer_username, full_status = _resolve_chat_target_with_status(c, order_)
        if full_status not in (None, "open"):
            logger.info(
                "AUTO SMM SKIP NON-OPEN ORDER AFTER FETCH: order=%s, status=%s",
                order_id,
                full_status,
            )
            return
        handle_unmatched_order(
            c,
            order_id,
            order_desc,
            order_price,
            order_amount,
            buyer_chat_id,
            buyer_id,
            buyer_username,
            lot_result,
            sale_created_at=_sale_timestamp(getattr(order_, "date", None)),
            sale_currency=_sale_currency(order_),
        )
        return

    cfg = load_config()
    buyer_chat_id, buyer_id, buyer_username, full_status = _resolve_chat_target_with_status(c, order_)
    if full_status not in (None, "open"):
        logger.info(
            "AUTO SMM SKIP NON-OPEN ORDER AFTER FETCH: order=%s, status=%s",
            order_id,
            full_status,
        )
        return
    _persist_and_notify_matched_order(c, cfg, order_, buyer_chat_id, buyer_id, buyer_username, lot_result)
