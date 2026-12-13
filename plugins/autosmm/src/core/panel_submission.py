"""Panel order submission, atomic pre-add claim, and fallback orchestration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import normalize_chat_id as _normalize_chat_id
from ..models import safe_int as _safe_int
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
    _send_buyer_message,
)
from .engine import (
    _detect_fallback_reason,
    _find_lot_data_for_order,
    _get_lot_fallback_targets,
    _has_panel_order,
)
from .funpay_sync import _apply_refund_gate
from .links import _format_target_for_panel
from .panel_api import _get_panel_balance_for_risk_check, send_order_to_service
from .panel_submission_outcomes import (
    AMBIGUOUS_ADD_ERRORS,
    block_fallback_and_refund,
    finalize_created_order,
    handle_transport_error_after_add,
)
from .panel_submission_store import (
    mark_fallback_rejected_state,
    record_fallback_attempt,
)


def _get_fallback_block_spec(
    primary_error: Any,
    primary_detail: Any,
    service_number: Any,
    fallback_enabled: bool,
    existing_order: Optional[Dict],
    fallback_service_id: Any,
    fallback_service_number: Any,
) -> Optional[Tuple[Optional[str], str, str, bool]]:
    """Return fallback-block metadata tuple or None when fallback submission is allowed."""
    if primary_error in ("validation_error", "unsupported_action"):
        return (
            str(primary_error),
            f"Primary ошибка: {primary_error}. Резервная панель заблокирована. Детали: {primary_detail}",
            "резервная панель заблокирована, заказ не создан автоматически",
            False,
        )
    if primary_error not in ("service_inactive", "insufficient_funds", "user_inactive"):
        return (
            None,
            f"Primary ошибка: {primary_error}. Резервная панель не запускалась. Детали: {primary_detail}",
            "автоматическая обработка остановлена, резервная панель не запускалась",
            True,
        )
    if not fallback_enabled:
        return (
            "fallback_disabled",
            f"Резервная панель отключена. Primary ошибка: {primary_error} | {primary_detail}",
            "резервная панель отключена, заказ не создан автоматически",
            False,
        )
    if existing_order and existing_order.get("fallback_used", False):
        return (
            "fallback_already_used",
            f"Повторная резервная панель запрещена. Primary ошибка: {primary_error} | {primary_detail}",
            "повторная резервная панель запрещена, заказ не создан автоматически",
            False,
        )
    fb_service_id = _safe_int(fallback_service_id)
    fb_service_number = _safe_int(fallback_service_number)
    if (fb_service_id is None or fb_service_id <= 0) or (
        fb_service_number is None or fb_service_number <= 0
    ):
        return (
            "fallback_not_configured",
            f"Резервная панель не настроена. Primary ошибка: {primary_error} | {primary_detail}",
            "резервная панель не настроена, заказ не создан автоматически",
            False,
        )
    if fb_service_number == int(service_number):
        if primary_error == "user_inactive":
            return (
                "same_panel_auth_failed",
                f"Primary ошибка: {primary_error}. Резервная панель заблокирована: основная и резервная панели указывают на один и тот же сервис #{service_number}.",
                "резервная панель заблокирована, потому что основная и резервная панели совпадают",
                False,
            )
        return (
            "same_panel_fallback",
            f"Резервная панель заблокирована: основная и резервная панели указывают на один и тот же сервис #{service_number}.",
            "резервная панель заблокирована, потому что основная и резервная панели совпадают",
            False,
        )
    return None


def _capture_submission_panel_target(
    service_number: int,
    initial_panel_uid: Optional[str] = None,
) -> Tuple[int, Optional[str]]:
    """Resolve current slot number and immutable panel_uid right before submitting to panel."""
    with CONFIG_LOCK:
        live_cfg = load_config()
    if initial_panel_uid:
        resolved_num, exists = resolve_service_number_by_panel_uid(
            live_cfg,
            initial_panel_uid,
            fallback_service_number=service_number,
        )
        if exists:
            return resolved_num, initial_panel_uid
    captured_uid = get_service_panel_uid(live_cfg, service_number)
    return int(service_number), captured_uid


def _execute_fallback_order_submission(
    c: "Cardinal",
    cfg: Dict,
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
    fallback_reason = _detect_fallback_reason(primary_error)
    rt.logger.warning("FALLBACK STARTED")
    fb_initial_uid = get_service_panel_uid(cfg, fallback_service_number)
    fb_submit_number, fb_panel_uid = _capture_submission_panel_target(fallback_service_number, fb_initial_uid)
    record_fallback_attempt(str(order_id_funpay), fb_submit_number, fallback_reason)
    fallback_balance_before = _get_panel_balance_for_risk_check(fb_submit_number)
    ok2, panel_order_id2, payload2 = send_order_to_service(
        c=c,
        service_number=fb_submit_number,
        service_id=fallback_service_id,
        link=panel_link,
        quantity=real_amount,
    )

    if ok2 and panel_order_id2 is not None:
        finalize_kwargs: Dict[str, Any] = {}
        if fb_panel_uid:
            finalize_kwargs["panel_uid"] = fb_panel_uid
        finalize_created_order(
            c=c,
            cfg=cfg,
            buyer_chat_id=buyer_chat_id,
            order_id_funpay=order_id_funpay,
            panel_order_id=panel_order_id2,
            link_=link_,
            real_amount=real_amount,
            service_number=fb_submit_number,
            lot_price=lot_price,
            fallback_used=True,
            fallback_reason=fallback_reason,
            notification_info_title="ℹ️ Заказ переведён на резервную панель",
            notification_reason=f"{primary_error} на панели #{service_number}",
            notification_action=f"заказ отправлен через резервную панель #{fb_submit_number}",
            **finalize_kwargs,
        )
        return

    err2 = payload2.get("error", "unknown")
    detail2 = payload2.get("detail", str(payload2))
    rt.logger.error(f"Резервная панель попытка тоже провалена ({err2}) | {detail2}")
    if err2 in AMBIGUOUS_ADD_ERRORS:
        transport_kwargs: Dict[str, Any] = {}
        if fb_panel_uid:
            transport_kwargs["panel_uid"] = fb_panel_uid
        handle_transport_error_after_add(
            c=c,
            order_id_funpay=order_id_funpay,
            buyer_chat_id=buyer_chat_id,
            service_number=fb_submit_number,
            service_id=fallback_service_id,
            real_amount=real_amount,
            link_=link_,
            primary_error=err2,
            primary_detail=detail2,
            balance_before=fallback_balance_before,
            lot_price=lot_price,
            lot_title=lot_title,
            fallback_reason=fallback_reason,
            wait_before_balance_check=True,
            **transport_kwargs,
        )
        return

    mark_fallback_rejected_state(order_id_funpay, fallback_reason)
    block_fallback_and_refund(
        c,
        order_id_funpay,
        buyer_chat_id,
        service_number,
        primary_error,
        fallback_reason=None,
        detailed_reason=f"Primary ошибка: {primary_error} | {primary_detail}. Ошибка резервной панели: {err2} | {detail2}.",
        bot_action="автоматическое создание через резервную панель не удалось",
        log_manual_check=False,
    )


def _handle_unclaimed_submission(
    c: "Cardinal",
    order_id_funpay: str,
    buyer_chat_id: Optional[int],
    claim_reason: str,
    current_order: Optional[Dict[str, Any]],
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Inform the buyer when an order could not be claimed for panel submission."""
    target_state = app_state if app_state is not None else rt.STATE
    with target_state.context_lock:
        target_state.waiting_for_link.pop(order_id_funpay, None)
    if buyer_chat_id is None:
        return
    if claim_reason == "refunded":
        _apply_refund_gate(
            c,
            current_order or {"order_id": order_id_funpay, "funpay_status": "refunded"},
            notify_chat_id=buyer_chat_id,
            force_check=False,
        )
        return
    if claim_reason == "panel_created":
        _send_buyer_message(c, buyer_chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
        return
    stop_reason = str((current_order or {}).get("status_stop_reason") or "").strip().lower()
    panel_status_val = str((current_order or {}).get("panel_status") or "").strip().lower()
    rt.logger.warning(f"DUPLICATE PANEL ADD BLOCKED: order=#{order_id_funpay}, reason={claim_reason}, stop_reason={stop_reason}")
    if panel_status_val == "manual_check" or stop_reason in (
        "panel_add_in_flight",
        "transport_error_after_add",
        "persist_failed_after_add",
    ):
        _send_buyer_message(c, buyer_chat_id, BUYER_ADD_TRANSPORT_MANUAL_TEXT)
    else:
        _send_buyer_message(c, buyer_chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)


def _claim_order_before_panel_call(
    c: "Cardinal",
    data: Dict[str, Any],
    order_id_str: str,
    existing_order: Optional[Dict[str, Any]],
    order_lot_key: Any,
    order_lot_title: str,
    *,
    app_state: Optional[rt.AppState] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically claim the order before any external panel call, returning current_order or None."""
    target_state = app_state if app_state is not None else rt.STATE
    buyer_chat_id = data["chat_id"]
    link_ = data["link"]
    service_number = data["service_number"]
    try:
        claimed, claim_reason, current_order = claim_order_for_panel_submission(
            order_id_str,
            saved_link=link_,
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
                _send_buyer_message(c, resolved_chat_id, BUYER_ADD_TRANSPORT_MANUAL_TEXT)
        except Exception as notify_exc:
            rt.logger.debug(
                "Pre-add claim buyer notification failed for order #%s: %s",
                order_id_str,
                notify_exc,
            )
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


def process_link_without_confirmation(
    c: "Cardinal",
    data: Dict,
    *,
    app_state: Optional[rt.AppState] = None,
) -> None:
    """Submit a buyer's link to the primary SMM panel with atomic claim and safe fallback."""
    target_state = app_state if app_state is not None else rt.STATE
    link_, service_id, real_amount = data["link"], data["service_id"], data["real_amount"]
    order_id_funpay, buyer_chat_id = data["order_id_funpay"], data["chat_id"]
    service_number, lot_price = data["service_number"], data["price"]
    order_id_str = str(order_id_funpay)

    cfg = load_config()
    fallback_enabled = bool(cfg.get("fallback_enabled", False))
    with rt.get_order_lock(order_id_str, state=target_state):
        existing_order = get_order_data(order_id_str)
        target_order = existing_order or {"order_id": order_id_str}

        gate_res = _apply_refund_gate(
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
            return
        if existing_order and _has_panel_order(existing_order):
            with target_state.context_lock:
                target_state.waiting_for_link.pop(order_id_str, None)
            _send_buyer_message(c, buyer_chat_id, BUYER_PANEL_CREATED_BLOCK_TEXT)
            return

        order_lot_key = data.get("lot_key") or (existing_order or {}).get("lot_key")
        order_lot_title = data.get("lot_title") or (existing_order or {}).get("lot_title") or ""
        fallback_service_id, fallback_service_number = _get_lot_fallback_targets(
            cfg,
            service_id,
            service_number,
            lot_key=order_lot_key,
            lot_title=order_lot_title,
        )

        claimed_order = _claim_order_before_panel_call(
            c,
            data,
            order_id_str,
            existing_order,
            order_lot_key,
            order_lot_title,
            app_state=target_state,
        )
        if claimed_order is None:
            return

        initial_primary_uid = get_service_panel_uid(cfg, service_number)
        submit_service_number, primary_panel_uid = _capture_submission_panel_target(service_number, initial_primary_uid)
        balance_before = _get_panel_balance_for_risk_check(submit_service_number)
        lot_data = _find_lot_data_for_order(
            cfg,
            service_id,
            submit_service_number,
            lot_title=order_lot_title,
            lot_key=order_lot_key,
        )
        panel_link = _format_target_for_panel(link_, lot_data)

        ok, panel_order_id, payload = send_order_to_service(
            c=c,
            service_number=submit_service_number,
            service_id=service_id,
            link=panel_link,
            quantity=real_amount,
        )
        if ok and panel_order_id is not None:
            rt.logger.info("PRIMARY ADD: SUCCESS")
            finalize_kwargs: Dict[str, Any] = {}
            if primary_panel_uid:
                finalize_kwargs["panel_uid"] = primary_panel_uid
            finalize_created_order(
                c=c,
                cfg=cfg,
                buyer_chat_id=buyer_chat_id,
                order_id_funpay=order_id_str,
                panel_order_id=panel_order_id,
                link_=link_,
                real_amount=real_amount,
                service_number=submit_service_number,
                lot_price=lot_price,
                **finalize_kwargs,
            )
            return

        primary_error = payload.get("error", "unknown")
        primary_detail = payload.get("detail", str(payload))
        rt.logger.warning(f"PRIMARY ERROR: {primary_error}")

        if primary_error in AMBIGUOUS_ADD_ERRORS:
            transport_kwargs: Dict[str, Any] = {}
            if primary_panel_uid:
                transport_kwargs["panel_uid"] = primary_panel_uid
            handle_transport_error_after_add(
                c=c,
                order_id_funpay=order_id_str,
                buyer_chat_id=buyer_chat_id,
                service_number=submit_service_number,
                service_id=service_id,
                real_amount=real_amount,
                link_=link_,
                primary_error=primary_error,
                primary_detail=primary_detail,
                balance_before=balance_before,
                lot_price=lot_price,
                lot_title=order_lot_title,
                wait_before_balance_check=True,
                **transport_kwargs,
            )
            return

        block_spec = _get_fallback_block_spec(
            primary_error,
            primary_detail,
            service_number,
            fallback_enabled,
            claimed_order or existing_order,
            fallback_service_id,
            fallback_service_number,
        )
        if block_spec is not None:
            reason_code, detailed_reason, bot_action, log_manual_check = block_spec
            block_fallback_and_refund(
                c,
                order_id_str,
                buyer_chat_id,
                service_number,
                primary_error,
                reason_code,
                detailed_reason=detailed_reason,
                bot_action=bot_action,
                log_manual_check=log_manual_check,
            )
            return

        if fallback_service_id is None or fallback_service_number is None:
            return

        _execute_fallback_order_submission(
            c=c,
            cfg=cfg,
            buyer_chat_id=buyer_chat_id,
            order_id_funpay=order_id_str,
            panel_link=panel_link,
            link_=link_,
            real_amount=real_amount,
            service_number=service_number,
            fallback_service_id=fallback_service_id,
            fallback_service_number=int(fallback_service_number),
            primary_error=primary_error,
            primary_detail=primary_detail,
            lot_price=lot_price,
            lot_title=order_lot_title,
        )
