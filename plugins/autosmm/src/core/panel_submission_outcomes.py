"""Post-submission error handling, order finalization, and notifications."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_chat_id as _normalize_chat_id
from ..services.notifications import (
    send_admin_order_alert,
    send_manual_check_alert_once,
    send_order_started_notification,
    send_transport_error_after_add_alert,
)
from ..storage.storage import (
    CONFIG_LOCK,
    get_order_data,
    get_order_record,
    load_config,
    resolve_service_number_by_panel_uid,
)
from .buyer_messages import (
    BUYER_ADD_TRANSPORT_MANUAL_TEXT,
    BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT,
    render_template,
    send_buyer_message,
)
from .orders import check_order_status
from .panel_api import extract_service_credentials, get_panel_balance_for_risk_check
from .panel_balances import schedule_single_panel_balance_refresh
from .panel_submission_store import (
    mark_fallback_blocked_state,
    mark_persist_failure_state,
    mark_transport_error_state,
    persist_created_order_records,
)
from .refunds import attempt_panel_cancel_after_funpay_refund, refund_order

AMBIGUOUS_ADD_ERRORS = ("timeout", "network_error", "invalid_json", "http_error", "unknown")
_TRANSPORT_RISK_DELAY_SECONDS = 3.0


def block_fallback_and_refund(
    c: Cardinal,
    order_id_funpay: str,
    buyer_chat_id: int,
    service_number: int,
    primary_error: Any,
    fallback_reason: str | None,
    detailed_reason: str,
    bot_action: str,
    log_manual_check: bool = False,
) -> None:
    """Persist fallback block reason (if provided) and initiate safe refund/manual alert."""
    if log_manual_check:
        rt.logger.error("MANUAL CHECK REQUIRED")
    rt.logger.error("FALLBACK BLOCKED")
    mark_fallback_blocked_state(order_id_funpay, primary_error, fallback_reason)
    refund_order(
        c,
        order_id_funpay,
        buyer_chat_id,
        reason=f"{primary_error} на панели #{service_number}",
        detailed_reason=detailed_reason,
        bot_action=bot_action,
        admin_action="проверьте заказ и при необходимости выполните возврат вручную",
        failure_title="⚠️ Заказ требует ручной проверки",
    )


def mark_persist_failure_after_add(
    c: Cardinal,
    order_id_funpay: str,
    buyer_chat_id: int,
    panel_order_id: int,
    service_number: int,
    link_: str,
    exc: Exception,
    panel_uid: str | None = None,
) -> None:
    """Lock order after post-add DB failure and alert both buyer and admin."""
    order_id_str = str(order_id_funpay)
    with CONFIG_LOCK:
        resolved_service_number, _panel_exists = resolve_service_number_by_panel_uid(
            load_config(),
            panel_uid,
            fallback_service_number=service_number,
        )
    rt.logger.exception(
        f"PERSIST FAILED AFTER PANEL ADD: order=#{order_id_str}, panel_order_id={panel_order_id}, "
        f"service=#{resolved_service_number}, link={link_}, error={exc}"
    )
    mark_persist_failure_state(
        order_id_str,
        panel_order_id,
        resolved_service_number,
        link_,
        exc,
        panel_uid=panel_uid,
    )

    seller_notified = False
    try:
        seller_notified = bool(
            send_admin_order_alert(
                order_id_funpay=order_id_str,
                reason=f"ошибка сохранения заказа после успешного создания на панели #{resolved_service_number} (panel_order_id={panel_order_id}): {exc}",
                bot_action="повторное создание заказа заблокировано, заказ переведён на ручную проверку",
                action=f"проверьте заказ #{panel_order_id} на панели #{resolved_service_number} и занесите данные вручную",
                title="⚠️ Сбой сохранения после создания заказа на панели",
            )
        )
    except Exception as alert_ex:
        rt.logger.warning(f"Failed to send admin alert for persist-failure #{order_id_str}: {alert_ex}")

    try:
        resolved_chat_id = _normalize_chat_id(buyer_chat_id)
        if resolved_chat_id is not None:
            buyer_text = (
                BUYER_ADD_TRANSPORT_MANUAL_TEXT
                if seller_notified
                else BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT
            )
            send_buyer_message(c, resolved_chat_id, buyer_text)
    except Exception as buyer_ex:
        rt.logger.warning(f"Failed to send buyer manual text for persist-failure #{order_id_str}: {buyer_ex}")


def send_buyer_order_confirmation(
    c: Cardinal,
    cfg: dict[str, Any],
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
) -> None:
    """Render and send the post-creation confirmation message to the buyer."""
    order_record = get_order_data(order_id_funpay) or {}
    msg_confirmation = render_template(
        cfg.get("messages", {}).get(
            "after_confirmation",
            "🎉 Заказ успешно оформлен!\n\n🔢 ID заказа в сервисе: {panel_order_id}\n🔗 {link}",
        ),
        order_record,
        {
            "panel_order_id": panel_order_id,
            "twiboost_id": panel_order_id,
            "link": link_,
            "order_id_funpay": order_id_funpay,
            "total_quantity": real_amount,
            "done_quantity": 0,
            "left_quantity": real_amount,
            "progress_percent": 0,
            "panel_status": "pending",
            "funpay_status": "open",
        },
    )
    send_buyer_message(c, buyer_chat_id, msg_confirmation)


def _notify_created_order_side_effects(
    c: Cardinal,
    cfg: dict[str, Any],
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    service_number: int,
    lot_price: float,
    notification_info_title: str | None = None,
    notification_reason: str | None = None,
    notification_action: str | None = None,
) -> None:
    """Dispatch seller alert, buyer confirmation, and status polling after order persistence."""
    api_url, api_key, config_err = extract_service_credentials(cfg, service_number)
    if config_err or not api_url:
        rt.logger.warning(f"POST-CREATE NOTIFICATION SKIPPED: {config_err or f'config.services[{service_number}] not found'}")
    else:
        try:
            send_order_started_notification(
                c,
                order_id_funpay,
                panel_order_id,
                api_url,
                api_key,
                lot_price,
                real_amount,
                service_number=service_number,
                info_title=notification_info_title,
                reason=notification_reason,
                action_text=notification_action,
            )
        except Exception as notify_ex:
            rt.logger.warning(f"Failed to send order start notification for #{order_id_funpay}: {notify_ex}")

    try:
        send_buyer_order_confirmation(c, cfg, buyer_chat_id, order_id_funpay, panel_order_id, link_, real_amount)
    except Exception as buyer_ex:
        rt.logger.warning(f"Failed to send buyer confirmation for #{order_id_funpay}: {buyer_ex}")

    try:
        check_order_status(c, panel_order_id, buyer_chat_id, link_, order_id_funpay)
    except Exception as check_ex:
        rt.logger.warning(f"Failed to start status check for #{order_id_funpay}: {check_ex}")


def _handle_panel_deleted_during_add(
    c: Cardinal,
    latest_cfg: dict[str, Any],
    latest_after_save: dict[str, Any] | None,
    *,
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    resolved_service_number: Any,
    panel_uid: str | None,
    link_: str,
    real_amount: int,
) -> None:
    rt.logger.warning(
        f"PANEL DELETED DURING ADD: order=#{order_id_funpay}, panel_order_id={panel_order_id}, panel_uid={panel_uid}"
    )
    try:
        send_buyer_order_confirmation(c, latest_cfg, buyer_chat_id, order_id_funpay, panel_order_id, link_, real_amount)
    except Exception as buyer_ex:
        rt.logger.warning(f"Failed sending buyer confirmation for #{order_id_funpay}: {buyer_ex}")
    send_manual_check_alert_once(
        latest_after_save
        or {"order_id": str(order_id_funpay), "id_zakaz": panel_order_id, "service_number": resolved_service_number, "customer_url": link_},
        f"панель #{resolved_service_number} была удалена во время создания заказа #{panel_order_id}",
    )


def finalize_created_order(
    c: Cardinal,
    cfg: dict[str, Any],
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    service_number: int,
    lot_price: float,
    fallback_used: bool = False,
    fallback_reason: str | None = None,
    notification_info_title: str | None = None,
    notification_reason: str | None = None,
    notification_action: str | None = None,
    panel_uid: str | None = None,
) -> None:
    """Persist created panel order first, then check concurrent refund and emit notifications."""
    persist_kwargs: dict[str, Any] = {"panel_uid": panel_uid} if panel_uid else {}
    try:
        persist_created_order_records(
            buyer_chat_id=buyer_chat_id, order_id_funpay=order_id_funpay, panel_order_id=panel_order_id,
            link_=link_, real_amount=real_amount, service_number=service_number, lot_price=lot_price,
            fallback_used=fallback_used, fallback_reason=fallback_reason, **persist_kwargs,
        )
    except Exception as exc:
        mark_persist_failure_after_add(
            c=c, order_id_funpay=order_id_funpay, buyer_chat_id=buyer_chat_id,
            panel_order_id=panel_order_id, service_number=service_number, link_=link_, exc=exc, panel_uid=panel_uid,
        )
        return

    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link.pop(str(order_id_funpay), None)
    latest_cfg = load_config() if panel_uid else cfg
    resolved_service_number, panel_still_exists = resolve_service_number_by_panel_uid(
        latest_cfg, panel_uid, fallback_service_number=service_number,
    )
    if panel_still_exists:
        try:
            schedule_single_panel_balance_refresh(int(resolved_service_number or 1), cfg=latest_cfg)
        except Exception as balance_ex:
            rt.logger.debug(f"Failed scheduling balance refresh for panel #{resolved_service_number}: {balance_ex}")

    latest_record = get_order_record(order_id_funpay)
    latest_after_save = latest_record.to_dict() if latest_record else get_order_data(order_id_funpay)
    if latest_after_save and _is_order_refundedish(latest_after_save):
        rt.logger.warning(f"CONCURRENT REFUND DETECTED AFTER PANEL ADD: order=#{order_id_funpay}, panel_order_id={panel_order_id}")
        if panel_still_exists:
            attempt_panel_cancel_after_funpay_refund(latest_after_save, source="concurrent_refund_after_add")
        return
    if not panel_still_exists:
        _handle_panel_deleted_during_add(
            c, latest_cfg, latest_after_save, buyer_chat_id=buyer_chat_id, order_id_funpay=order_id_funpay,
            panel_order_id=panel_order_id, resolved_service_number=resolved_service_number, panel_uid=panel_uid,
            link_=link_, real_amount=real_amount,
        )
        return
    _notify_created_order_side_effects(
        c=c, cfg=latest_cfg, buyer_chat_id=buyer_chat_id, order_id_funpay=order_id_funpay,
        panel_order_id=panel_order_id, link_=link_, real_amount=real_amount, service_number=resolved_service_number,
        lot_price=lot_price, notification_info_title=notification_info_title,
        notification_reason=notification_reason, notification_action=notification_action,
    )


def _notify_buyer_transport_manual(c: Cardinal, buyer_chat_id: Any, order_id_str: str, seller_notified: bool) -> None:
    try:
        resolved_chat_id = _normalize_chat_id(buyer_chat_id)
        if resolved_chat_id is None:
            return
        buyer_text = BUYER_ADD_TRANSPORT_MANUAL_TEXT if seller_notified else BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT
        send_buyer_message(c, resolved_chat_id, buyer_text)
    except Exception as ex:
        rt.logger.warning(f"Failed sending buyer manual text after transport error #{order_id_str}: {ex}")


def _resolve_transport_panel_target(panel_uid: str | None, fallback_service_number: Any) -> tuple[Any, bool]:
    if not panel_uid:
        return fallback_service_number, True
    with CONFIG_LOCK:
        return resolve_service_number_by_panel_uid(
            load_config(), panel_uid, fallback_service_number=fallback_service_number,
        )


def _spawn_delayed_transport_alert(
    order_id_str: str,
    target_state: rt.AppState,
    *,
    panel_uid: str | None,
    resolved_service_number: Any,
    panel_still_exists: bool,
    emit_alert: Any,
) -> threading.Thread:
    def _delayed_risk_alert() -> None:
        resolved_after, alert_num, still_exists = None, resolved_service_number, panel_still_exists
        try:
            delay = float(_TRANSPORT_RISK_DELAY_SECONDS or 0.0)
            if delay > 0 and not target_state.stop_event.is_set():
                target_state.stop_event.wait(timeout=delay)
            if not target_state.stop_event.is_set():
                if panel_uid:
                    alert_num, still_exists = _resolve_transport_panel_target(panel_uid, resolved_service_number)
                if still_exists:
                    resolved_after = get_panel_balance_for_risk_check(int(alert_num or 1))
        except Exception as ex:
            rt.logger.warning(f"Delayed balance check after transport error #{order_id_str} failed: {ex}")
        try:
            emit_alert(resolved_after, alert_num)
        except Exception as ex:
            rt.logger.exception(f"Failed sending delayed transport alert #{order_id_str}: {ex}")

    worker = threading.Thread(target=_delayed_risk_alert, name=f"autosmm-transport-alert-{order_id_str}", daemon=True)
    rt.register_background_thread(worker, state=target_state)
    worker.start()
    return worker


def handle_transport_error_after_add(
    c: Cardinal,
    order_id_funpay: Any,
    buyer_chat_id: Any,
    service_number: Any,
    service_id: Any,
    real_amount: Any,
    link_: str,
    primary_error: Any,
    primary_detail: Any,
    balance_before: dict[str, Any] | None = None,
    balance_after: dict[str, Any] | None = None,
    lot_price: Any = 0,
    lot_title: str = "",
    fallback_reason: str | None = None,
    wait_before_balance_check: bool = False,
    *,
    panel_uid: str | None = None,
    app_state: rt.AppState | None = None,
) -> threading.Thread | None:
    """Block refunds/retries and move the order to manual verification after an ambiguous add error."""
    target_state = app_state if app_state is not None else rt.STATE
    rt.logger.error("MANUAL CHECK REQUIRED")
    rt.logger.error("REFUND BLOCKED")
    rt.logger.error("FALLBACK BLOCKED")

    order_id_str = str(order_id_funpay)
    transport_kwargs: dict[str, Any] = {"panel_uid": panel_uid} if panel_uid else {}
    mark_transport_error_state(
        order_id_str=order_id_str, buyer_chat_id=buyer_chat_id, service_number=service_number,
        service_id=service_id, real_amount=real_amount, link_=link_, primary_error=primary_error,
        lot_price=lot_price, lot_title=lot_title, fallback_reason=fallback_reason, **transport_kwargs,
    )
    resolved_service_number, panel_still_exists = _resolve_transport_panel_target(panel_uid, service_number)

    def _emit_alert(resolved_after: dict[str, Any] | None, alert_service_number: Any) -> bool:
        return bool(
            send_transport_error_after_add_alert(
                order_id_funpay=order_id_str, service_number=alert_service_number, service_id=service_id,
                real_amount=real_amount, link_=link_, primary_error=primary_error,
                primary_detail=primary_detail, balance_before=balance_before, balance_after=resolved_after,
            )
        )

    if wait_before_balance_check and balance_after is None:
        _notify_buyer_transport_manual(c, buyer_chat_id, order_id_str, bool(load_config().get("notification_chat_id")))
        return _spawn_delayed_transport_alert(
            order_id_str, target_state, panel_uid=panel_uid,
            resolved_service_number=resolved_service_number, panel_still_exists=panel_still_exists,
            emit_alert=_emit_alert,
        )
    seller_notified = _emit_alert(balance_after, resolved_service_number)
    _notify_buyer_transport_manual(c, buyer_chat_id, order_id_str, seller_notified)
    return None
