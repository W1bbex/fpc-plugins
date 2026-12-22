"""Panel order submission, atomic pre-add claim, and fallback orchestration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import normalize_chat_id as _normalize_chat_id
from ..storage.storage import (
    CONFIG_LOCK,
    claim_order_for_panel_submission,
    get_order_data,
    get_service_panel_uid,
    load_config,
    resolve_service_number_by_panel_uid,
)
from .buyer_messages import (
    BUYER_ADD_TRANSPORT_MANUAL_TEXT,
    BUYER_PANEL_CREATED_BLOCK_TEXT,
    send_buyer_message,
)
from .engine import (
    detect_fallback_reason,
    find_lot_data_for_order,
    get_fallback_block_spec,
    get_lot_fallback_targets,
    has_panel_order,
)
from .funpay_sync import apply_refund_gate
from .links import format_target_for_panel
from .panel_api import get_panel_balance_for_risk_check, send_order_to_service
from .panel_submission_outcomes import (
    AMBIGUOUS_ADD_ERRORS,
    block_fallback_and_refund,
    finalize_created_order,
    handle_transport_error_after_add,
)
from .panel_submission_store import (
    mark_fallback_rejected_state,
    record_fallback_attempt,
    submission_is_active,
)


def _capture_submission_panel_target(
    service_number: int,
    initial_panel_uid: str | None = None,
) -> tuple[int, str | None, bool, dict[str, Any]]:
    """Resolve current slot number, immutable panel_uid, validity, and live config snapshot."""
    with CONFIG_LOCK:
        live_cfg = load_config()
    if initial_panel_uid:
        resolved_num, exists = resolve_service_number_by_panel_uid(
            live_cfg,
            initial_panel_uid,
            fallback_service_number=service_number,
        )
        if not exists:
            return int(service_number), initial_panel_uid, False, live_cfg
        return resolved_num, initial_panel_uid, True, live_cfg
    captured_uid = get_service_panel_uid(live_cfg, service_number)
    return int(service_number), captured_uid, True, live_cfg


def _route_fallback_success(
    c: Cardinal,
    cfg: dict[str, Any],
    *,
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    primary_service_number: int,
    fb_submit_number: int,
    fb_panel_uid: str | None,
    primary_error: Any,
    lot_price: float,
    fallback_reason: str | None,
) -> None:
    finalize_kwargs: dict[str, Any] = {"panel_uid": fb_panel_uid} if fb_panel_uid else {}
    finalize_created_order(
        c=c,
        cfg=cfg,
        buyer_chat_id=buyer_chat_id,
        order_id_funpay=order_id_funpay,
        panel_order_id=panel_order_id,
        link_=link_,
        real_amount=real_amount,
        service_number=fb_submit_number,
        lot_price=lot_price,
        fallback_used=True,
        fallback_reason=fallback_reason,
        notification_info_title="ℹ️ Заказ переведён на резервную панель",
        notification_reason=f"{primary_error} на панели #{primary_service_number}",
        notification_action=f"заказ отправлен через резервную панель #{fb_submit_number}",
        **finalize_kwargs,
    )


def _execute_fallback_order_submission(
    c: Cardinal,
    cfg: dict[str, Any],
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_link: str,
    link_: str,
    real_amount: int,
    service_number: int,
    fallback_service_id: Any,
    fallback_service_number: int,
    primary_error: Any,
    primary_detail: Any,
    lot_price: float,
    lot_title: str = "",
) -> None:
    """Attempt order creation on the configured fallback panel and route the outcome."""
    fallback_reason = detect_fallback_reason(primary_error)
    rt.logger.warning("FALLBACK STARTED")
    fb_initial_uid = get_service_panel_uid(cfg, fallback_service_number)
    fb_submit_number, fb_panel_uid, fb_panel_exists, _fb_live_cfg = _capture_submission_panel_target(
        fallback_service_number, fb_initial_uid,
    )
    if not fb_panel_exists:
        rt.logger.error(
            f"FALLBACK PANEL MISMATCH: order=#{order_id_funpay}, service=#{fallback_service_number}, "
            f"expected_uid={fb_initial_uid}"
        )
        mark_fallback_rejected_state(order_id_funpay, fallback_reason)
        block_fallback_and_refund(
            c, order_id_funpay, buyer_chat_id, service_number, primary_error, fallback_reason=None,
            detailed_reason=(
                f"Primary error: {primary_error} | {primary_detail}. "
                f"Fallback panel #{fallback_service_number} was deleted or replaced."
            ),
            bot_action="резервная панель изменилась до отправки заказа", log_manual_check=True,
        )
        return
    record_fallback_attempt(str(order_id_funpay), fb_submit_number, fallback_reason)
    fallback_balance_before = get_panel_balance_for_risk_check(fb_submit_number)
    if not submission_is_active(order_id_funpay):
        return
    ok2, panel_order_id2, payload2 = send_order_to_service(
        c=c, service_number=fb_submit_number, service_id=fallback_service_id, link=panel_link, quantity=real_amount,
    )
    if ok2 and panel_order_id2 is not None:
        _route_fallback_success(
            c, cfg, buyer_chat_id=buyer_chat_id, order_id_funpay=order_id_funpay,
            panel_order_id=panel_order_id2, link_=link_, real_amount=real_amount,
            primary_service_number=service_number, fb_submit_number=fb_submit_number,
            fb_panel_uid=fb_panel_uid, primary_error=primary_error, lot_price=lot_price,
            fallback_reason=fallback_reason,
        )
        return
    if not submission_is_active(order_id_funpay):
        return
    err2, detail2 = payload2.get("error", "unknown"), payload2.get("detail", str(payload2))
    rt.logger.error(f"Fallback panel attempt failed ({err2}) | {detail2}")
    if err2 in AMBIGUOUS_ADD_ERRORS:
        transport_kwargs: dict[str, Any] = {"panel_uid": fb_panel_uid} if fb_panel_uid else {}
        handle_transport_error_after_add(
            c=c, order_id_funpay=order_id_funpay, buyer_chat_id=buyer_chat_id,
            service_number=fb_submit_number, service_id=fallback_service_id, real_amount=real_amount,
            link_=link_, primary_error=err2, primary_detail=detail2,
            balance_before=fallback_balance_before, lot_price=lot_price, lot_title=lot_title,
            fallback_reason=fallback_reason, wait_before_balance_check=True, **transport_kwargs,
        )
        return
    mark_fallback_rejected_state(order_id_funpay, fallback_reason)
    block_fallback_and_refund(
        c, order_id_funpay, buyer_chat_id, service_number, primary_error, fallback_reason=None,
        detailed_reason=f"Primary error: {primary_error} | {primary_detail}. Fallback error: {err2} | {detail2}.",
        bot_action="автоматическое создание через резервную панель не удалось", log_manual_check=False,
    )


def _handle_unclaimed_submission(
    c: Cardinal,
    order_id_funpay: str,
    buyer_chat_id: int | None,
    claim_reason: str,
    current_order: dict[str, Any] | None,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    """Inform the buyer when an order could not be claimed for panel submission."""
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_funpay, None)
    if buyer_chat_id is None:
        return
    if claim_reason == "refunded":
        apply_refund_gate(
            c,
            current_order or {"order_id": order_id_funpay, "funpay_status": "refunded"},
            notify_chat_id=buyer_chat_id,
            force_check=False,
        )
        return
    if claim_reason == "panel_created":
        send_buyer_message(c, buyer_chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return
    stop_reason = str((current_order or {}).get("status_stop_reason") or "").strip().lower()
    panel_status_val = str((current_order or {}).get("panel_status") or "").strip().lower()
    rt.logger.warning(f"DUPLICATE PANEL ADD BLOCKED: order=#{order_id_funpay}, reason={claim_reason}, stop_reason={stop_reason}")
    if panel_status_val == "manual_check" or stop_reason in (
        "panel_add_in_flight",
        "transport_error_after_add",
        "persist_failed_after_add",
    ):
        send_buyer_message(c, buyer_chat_id, BUYER_ADD_TRANSPORT_MANUAL_TEXT)
    else:
        send_buyer_message(c, buyer_chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)


def _claim_order_before_panel_call(
    c: Cardinal,
    data: dict[str, Any],
    order_id_str: str,
    existing_order: dict[str, Any] | None,
    order_lot_key: Any,
    order_lot_title: str,
    *,
    app_state: rt.AppState | None = None,
) -> dict[str, Any] | None:
    """Atomically claim the order before any external panel call, returning current_order or None."""
    target_state = app_state if app_state is not None else rt.STATE
    buyer_chat_id = data["chat_id"]
    link_ = data["link"]
    service_number = data["service_number"]
    try:
        claimed, claim_reason, current_order = claim_order_for_panel_submission(
            order_id_str,
            saved_link=link_,
            expected_saved_link=data.get("expected_saved_link"),
            service_number=service_number,
            seed_fields={
                "chat_id": buyer_chat_id,
                "buyer_id": data.get("buyer_id"),
                "buyer_username": data.get("buyer_username") or "",
                "lot_key": order_lot_key,
                "lot_title": order_lot_title,
                "service_id": data["service_id"],
                "quantity": data["real_amount"],
                "summa": data["price"],
            },
        )
    except Exception as exc:
        with target_state.context_lock:
            target_state.waiting_for_link.pop(order_id_str, None)
        rt.logger.exception(f"PRE-ADD CLAIM FAILED (ORDER ABORTED WITHOUT PANEL CALL): order=#{order_id_str}, error={exc}")
        try:
            resolved_chat_id = _normalize_chat_id(buyer_chat_id)
            if resolved_chat_id is not None:
                send_buyer_message(c, resolved_chat_id, BUYER_ADD_TRANSPORT_MANUAL_TEXT)
        except Exception as notify_exc:
            rt.logger.debug(
                "Pre-add claim buyer notification failed for order #%s: %s",
                order_id_str,
                notify_exc,
            )
        return None

    if claim_reason == "link_changed":
        return None
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_str, None)
    if not claimed:
        resolved_chat_id = _normalize_chat_id(buyer_chat_id)
        _handle_unclaimed_submission(
            c,
            order_id_str,
            resolved_chat_id,
            claim_reason,
            current_order,
            app_state=target_state,
        )
        return None
    return current_order if current_order is not None else (existing_order or {})


def _submission_blocked(
    c: Cardinal, order_id_str: str, buyer_chat_id: Any,
    existing_order: dict[str, Any] | None, target_state: rt.AppState,
) -> bool:
    target_order = existing_order or {"order_id": order_id_str}

    gate_res = apply_refund_gate(
        c,
        target_order,
        notify_chat_id=buyer_chat_id,
        force_check=True,
        block_on_error=True,
    )
    if gate_res:
        if getattr(gate_res, "is_refunded", False):
            with target_state.context_lock:
                target_state.waiting_for_link.pop(order_id_str, None)
        return True
    if existing_order and has_panel_order(existing_order):
        with target_state.context_lock:
            target_state.waiting_for_link.pop(order_id_str, None)
        send_buyer_message(c, buyer_chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return True
    return False


def _route_primary_add_failure(
    c: Cardinal,
    cfg: dict[str, Any],
    *,
    order_id_str: str,
    buyer_chat_id: int,
    service_number: int,
    submit_service_number: int,
    primary_panel_uid: str | None,
    service_id: Any,
    real_amount: int,
    link_: str,
    panel_link: str,
    payload: dict[str, Any],
    balance_before: dict[str, Any] | None,
    lot_price: float,
    order_lot_title: str,
    fallback_enabled: bool,
    order_snapshot: dict[str, Any] | None,
    fallback_service_id: Any,
    fallback_service_number: Any,
) -> None:
    primary_error = payload.get("error", "unknown")
    primary_detail = payload.get("detail", str(payload))
    rt.logger.warning(f"PRIMARY ERROR: {primary_error}")
    if primary_error in AMBIGUOUS_ADD_ERRORS:
        transport_kwargs: dict[str, Any] = {"panel_uid": primary_panel_uid} if primary_panel_uid else {}
        handle_transport_error_after_add(
            c=c, order_id_funpay=order_id_str, buyer_chat_id=buyer_chat_id,
            service_number=submit_service_number, service_id=service_id, real_amount=real_amount,
            link_=link_, primary_error=primary_error, primary_detail=primary_detail,
            balance_before=balance_before, lot_price=lot_price, lot_title=order_lot_title,
            wait_before_balance_check=True, **transport_kwargs,
        )
        return
    block_spec = get_fallback_block_spec(
        primary_error, primary_detail, service_number, fallback_enabled,
        order_snapshot, fallback_service_id, fallback_service_number,
    )
    if block_spec is not None:
        reason_code, detailed_reason, bot_action, log_manual_check = block_spec
        block_fallback_and_refund(
            c, order_id_str, buyer_chat_id, service_number, primary_error, reason_code,
            detailed_reason=detailed_reason, bot_action=bot_action, log_manual_check=log_manual_check,
        )
        return
    if fallback_service_id is None or fallback_service_number is None:
        return
    _execute_fallback_order_submission(
        c=c, cfg=cfg, buyer_chat_id=buyer_chat_id, order_id_funpay=order_id_str,
        panel_link=panel_link, link_=link_, real_amount=real_amount, service_number=service_number,
        fallback_service_id=fallback_service_id, fallback_service_number=int(fallback_service_number),
        primary_error=primary_error, primary_detail=primary_detail, lot_price=lot_price, lot_title=order_lot_title,
    )


def process_link_without_confirmation(
    c: Cardinal,
    data: dict[str, Any],
    *,
    app_state: rt.AppState | None = None,
) -> None:
    """Submit a buyer's link to the primary SMM panel with atomic claim and safe fallback."""
    target_state = app_state if app_state is not None else rt.STATE
    link_, service_id, real_amount = data["link"], data["service_id"], data["real_amount"]
    order_id_str, buyer_chat_id = str(data["order_id_funpay"]), data["chat_id"]
    service_number, lot_price = data["service_number"], data["price"]

    cfg = load_config()
    existing_order = get_order_data(order_id_str)
    if _submission_blocked(c, order_id_str, buyer_chat_id, existing_order, target_state):
        return
    order_lot_key = data.get("lot_key") or (existing_order or {}).get("lot_key")
    order_lot_title = data.get("lot_title") or (existing_order or {}).get("lot_title") or ""
    fb_service_id, fb_service_number = get_lot_fallback_targets(
        cfg, service_id, service_number, lot_key=order_lot_key, lot_title=order_lot_title,
    )
    claimed_order = _claim_order_before_panel_call(
        c, data, order_id_str, existing_order, order_lot_key, order_lot_title, app_state=target_state,
    )
    if claimed_order is None:
        return
    submit_num, primary_uid, primary_panel_exists, live_cfg = _capture_submission_panel_target(
        service_number, get_service_panel_uid(cfg, service_number),
    )
    if not primary_panel_exists:
        rt.logger.error(
            f"PRIMARY PANEL MISMATCH: order=#{order_id_str}, service=#{service_number}, expected_uid={primary_uid}"
        )
        block_fallback_and_refund(
            c, order_id_str, buyer_chat_id, service_number, "panel_mismatch", "panel_mismatch",
            detailed_reason=f"панель #{service_number} удалена или заменена до отправки заказа",
            bot_action="автоматическая отправка заказа остановлена", log_manual_check=True,
        )
        return
    balance_before = get_panel_balance_for_risk_check(submit_num)
    lot_data = find_lot_data_for_order(live_cfg, service_id, submit_num, lot_title=order_lot_title, lot_key=order_lot_key)
    panel_link = format_target_for_panel(link_, lot_data)
    if not submission_is_active(order_id_str):
        return
    ok, panel_order_id, payload = send_order_to_service(
        c=c, service_number=submit_num, service_id=service_id, link=panel_link, quantity=real_amount,
    )
    if ok and panel_order_id is not None:
        rt.logger.info("PRIMARY ADD: SUCCESS")
        finalize_kwargs: dict[str, Any] = {"panel_uid": primary_uid} if primary_uid else {}
        finalize_created_order(
            c=c, cfg=cfg, buyer_chat_id=buyer_chat_id, order_id_funpay=order_id_str,
            panel_order_id=panel_order_id, link_=link_, real_amount=real_amount,
            service_number=submit_num, lot_price=lot_price, **finalize_kwargs,
        )
        return
    if not submission_is_active(order_id_str):
        return
    _route_primary_add_failure(
        c, cfg, order_id_str=order_id_str, buyer_chat_id=buyer_chat_id,
        service_number=service_number, submit_service_number=submit_num, primary_panel_uid=primary_uid,
        service_id=service_id, real_amount=real_amount, link_=link_, panel_link=panel_link,
        payload=payload, balance_before=balance_before, lot_price=lot_price,
        order_lot_title=order_lot_title, fallback_enabled=bool(cfg.get("fallback_enabled", False)),
        order_snapshot=claimed_order or existing_order, fallback_service_id=fb_service_id,
        fallback_service_number=fb_service_number,
    )
