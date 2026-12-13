"""Post-submission error handling, order finalization, and notifications."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..models import is_order_refundedish as _is_order_refundedish
from ..models import normalize_chat_id as _normalize_chat_id
from ..services.notifications import (
    _send_admin_order_alert,
    _send_manual_check_alert_once,
    _send_transport_error_after_add_alert,
    send_order_started_notification,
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
    _render_template,
    _send_buyer_message,
)
from .orders import check_order_status
from .panel_api import _extract_service_credentials, _get_panel_balance_for_risk_check
from .panel_balances import schedule_single_panel_balance_refresh
from .panel_submission_store import (
    mark_fallback_blocked_state,
    mark_persist_failure_state,
    mark_transport_error_state,
    persist_created_order_records,
)
from .refunds import _attempt_panel_cancel_after_funpay_refund, refund_order

AMBIGUOUS_ADD_ERRORS = ("timeout", "network_error", "invalid_json", "http_error", "unknown")
_TRANSPORT_RISK_DELAY_SECONDS = 3.0


def block_fallback_and_refund(
    c: "Cardinal",
    order_id_funpay: str,
    buyer_chat_id: int,
    service_number: int,
    primary_error: Any,
    fallback_reason: Optional[str],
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
    c: "Cardinal",
    order_id_funpay: str,
    buyer_chat_id: int,
    panel_order_id: int,
    service_number: int,
    link_: str,
    exc: Exception,
    panel_uid: Optional[str] = None,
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
            _send_admin_order_alert(
                order_id_funpay=order_id_str,
                reason=f"ошибка сохранения заказа после успешного создания на панели #{resolved_service_number} (panel_order_id={panel_order_id}): {exc}",
                bot_action="повторное создание заказа заблокировано, заказ переведён на ручную проверку",
                action=f"проверьте заказ #{panel_order_id} на панели #{resolved_service_number} и занесите данные вручную",
                title="⚠️ Сбой сохранения после создания заказа на панели",
            )
        )
    except Exception as alert_ex:
        rt.logger.warning(f"Не удалось отправить admin alert по persist-failure #{order_id_str}: {alert_ex}")

    try:
        resolved_chat_id = _normalize_chat_id(buyer_chat_id)
        if resolved_chat_id is not None:
            buyer_text = (
                BUYER_ADD_TRANSPORT_MANUAL_TEXT
                if seller_notified
                else BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT
            )
            _send_buyer_message(c, resolved_chat_id, buyer_text)
    except Exception as buyer_ex:
        rt.logger.warning(f"Не удалось отправить buyer manual text по persist-failure #{order_id_str}: {buyer_ex}")


def send_buyer_order_confirmation(
    c: "Cardinal",
    cfg: Dict,
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
) -> None:
    """Render and send the post-creation confirmation message to the buyer."""
    order_record = get_order_data(order_id_funpay) or {}
    msg_confirmation = _render_template(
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
    _send_buyer_message(c, buyer_chat_id, msg_confirmation)


def _notify_created_order_side_effects(
    c: "Cardinal",
    cfg: Dict,
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    service_number: int,
    lot_price: float,
    notification_info_title: Optional[str] = None,
    notification_reason: Optional[str] = None,
    notification_action: Optional[str] = None,
) -> None:
    """Dispatch seller alert, buyer confirmation, and status polling after order persistence."""
    api_url, api_key, config_err = _extract_service_credentials(cfg, service_number)
    if config_err or not api_url:
        rt.logger.warning(f"POST-CREATE NOTIFICATION SKIPPED: {config_err or f'не найден config.services[{service_number}]'}")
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
            rt.logger.warning(f"Не удалось отправить уведомление о запуске заказа #{order_id_funpay}: {notify_ex}")

    try:
        send_buyer_order_confirmation(c, cfg, buyer_chat_id, order_id_funpay, panel_order_id, link_, real_amount)
    except Exception as buyer_ex:
        rt.logger.warning(f"Не удалось отправить подтверждение покупателю по #{order_id_funpay}: {buyer_ex}")

    try:
        check_order_status(c, panel_order_id, buyer_chat_id, link_, order_id_funpay)
    except Exception as check_ex:
        rt.logger.warning(f"Ошибка запуска проверки статуса #{order_id_funpay}: {check_ex}")


def finalize_created_order(
    c: "Cardinal",
    cfg: Dict,
    buyer_chat_id: int,
    order_id_funpay: str,
    panel_order_id: int,
    link_: str,
    real_amount: int,
    service_number: int,
    lot_price: float,
    fallback_used: bool = False,
    fallback_reason: Optional[str] = None,
    notification_info_title: Optional[str] = None,
    notification_reason: Optional[str] = None,
    notification_action: Optional[str] = None,
    panel_uid: Optional[str] = None,
) -> None:
    """Persist created panel order first, then check concurrent refund and emit notifications."""
    persist_kwargs: Dict[str, Any] = {}
    if panel_uid:
        persist_kwargs["panel_uid"] = panel_uid
    try:
        persist_created_order_records(
            buyer_chat_id=buyer_chat_id,
            order_id_funpay=order_id_funpay,
            panel_order_id=panel_order_id,
            link_=link_,
            real_amount=real_amount,
            service_number=service_number,
            lot_price=lot_price,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            **persist_kwargs,
        )
    except Exception as exc:
        mark_persist_failure_after_add(
            c=c,
            order_id_funpay=order_id_funpay,
            buyer_chat_id=buyer_chat_id,
            panel_order_id=panel_order_id,
            service_number=service_number,
            link_=link_,
            exc=exc,
            panel_uid=panel_uid,
        )
        return

    with rt.STATE.context_lock:
        rt.STATE.waiting_for_link.pop(str(order_id_funpay), None)

    latest_cfg = cfg
    if panel_uid:
        with CONFIG_LOCK:
            latest_cfg = load_config()
    resolved_service_number, panel_still_exists = resolve_service_number_by_panel_uid(
        latest_cfg,
        panel_uid,
        fallback_service_number=service_number,
    )

    if panel_still_exists:
        try:
            schedule_single_panel_balance_refresh(int(resolved_service_number or 1), cfg=latest_cfg)
        except Exception as balance_ex:
            rt.logger.debug(f"Не удалось запустить обновление баланса панели #{resolved_service_number}: {balance_ex}")

    latest_record = get_order_record(order_id_funpay)
    latest_after_save = latest_record.to_dict() if latest_record else get_order_data(order_id_funpay)
    if latest_after_save and _is_order_refundedish(latest_after_save):
        rt.logger.warning(
            f"CONCURRENT REFUND DETECTED AFTER PANEL ADD: order=#{order_id_funpay}, panel_order_id={panel_order_id}"
        )
        if panel_still_exists:
            _attempt_panel_cancel_after_funpay_refund(latest_after_save, source="concurrent_refund_after_add")
        return

    if not panel_still_exists:
        rt.logger.warning(
            f"PANEL DELETED DURING ADD: order=#{order_id_funpay}, panel_order_id={panel_order_id}, panel_uid={panel_uid}"
        )
        try:
            send_buyer_order_confirmation(c, latest_cfg, buyer_chat_id, order_id_funpay, panel_order_id, link_, real_amount)
        except Exception as buyer_ex:
            rt.logger.warning(f"Не удалось отправить подтверждение покупателю по #{order_id_funpay}: {buyer_ex}")
        _send_manual_check_alert_once(
            latest_after_save
            or {
                "order_id": str(order_id_funpay),
                "id_zakaz": panel_order_id,
                "service_number": resolved_service_number,
                "customer_url": link_,
            },
            f"панель #{resolved_service_number} была удалена во время создания заказа #{panel_order_id}",
        )
        return

    _notify_created_order_side_effects(
        c=c,
        cfg=latest_cfg,
        buyer_chat_id=buyer_chat_id,
        order_id_funpay=order_id_funpay,
        panel_order_id=panel_order_id,
        link_=link_,
        real_amount=real_amount,
        service_number=resolved_service_number,
        lot_price=lot_price,
        notification_info_title=notification_info_title,
        notification_reason=notification_reason,
        notification_action=notification_action,
    )


def handle_transport_error_after_add(
    c: "Cardinal",
    order_id_funpay: Any,
    buyer_chat_id: Any,
    service_number: Any,
    service_id: Any,
    real_amount: Any,
    link_: str,
    primary_error: Any,
    primary_detail: Any,
    balance_before: Optional[Dict[str, Any]] = None,
    balance_after: Optional[Dict[str, Any]] = None,
    lot_price: Any = 0,
    lot_title: str = "",
    fallback_reason: Optional[str] = None,
    wait_before_balance_check: bool = False,
    *,
    panel_uid: Optional[str] = None,
    app_state: Optional[rt.AppState] = None,
) -> Optional[threading.Thread]:
    """Block refunds/retries and move the order to manual verification after an ambiguous add error."""
    target_state = app_state if app_state is not None else rt.STATE
    rt.logger.error("MANUAL CHECK REQUIRED")
    rt.logger.error("REFUND BLOCKED")
    rt.logger.error("FALLBACK BLOCKED")

    order_id_str = str(order_id_funpay)
    transport_kwargs: Dict[str, Any] = {}
    if panel_uid:
        transport_kwargs["panel_uid"] = panel_uid
    mark_transport_error_state(
        order_id_str=order_id_str,
        buyer_chat_id=buyer_chat_id,
        service_number=service_number,
        service_id=service_id,
        real_amount=real_amount,
        link_=link_,
        primary_error=primary_error,
        lot_price=lot_price,
        lot_title=lot_title,
        fallback_reason=fallback_reason,
        **transport_kwargs,
    )

    resolved_service_number = service_number
    panel_still_exists = True
    if panel_uid:
        with CONFIG_LOCK:
            resolved_service_number, panel_still_exists = resolve_service_number_by_panel_uid(
                load_config(),
                panel_uid,
                fallback_service_number=service_number,
            )

    def _emit_alert(resolved_after: Optional[Dict[str, Any]], alert_service_number: Any) -> bool:
        return bool(
            _send_transport_error_after_add_alert(
                order_id_funpay=order_id_str,
                service_number=alert_service_number,
                service_id=service_id,
                real_amount=real_amount,
                link_=link_,
                primary_error=primary_error,
                primary_detail=primary_detail,
                balance_before=balance_before,
                balance_after=resolved_after,
            )
        )

    def _notify_buyer_manual(seller_notified: bool) -> None:
        try:
            resolved_chat_id = _normalize_chat_id(buyer_chat_id)
            if resolved_chat_id is not None:
                buyer_text = (
                    BUYER_ADD_TRANSPORT_MANUAL_TEXT
                    if seller_notified
                    else BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT
                )
                _send_buyer_message(c, resolved_chat_id, buyer_text)
        except Exception as ex:
            rt.logger.warning(f"Не удалось отправить buyer manual text по transport-error #{order_id_str}: {ex}")

    if wait_before_balance_check and balance_after is None:
        has_notification_chat = bool(load_config().get("notification_chat_id"))
        _notify_buyer_manual(has_notification_chat)

        def _delayed_risk_alert() -> None:
            resolved_after = None
            alert_num = resolved_service_number
            still_exists = panel_still_exists
            try:
                delay = float(_TRANSPORT_RISK_DELAY_SECONDS or 0.0)
                if delay > 0 and not target_state.stop_event.is_set():
                    target_state.stop_event.wait(timeout=delay)
                if not target_state.stop_event.is_set():
                    if panel_uid:
                        with CONFIG_LOCK:
                            alert_num, still_exists = resolve_service_number_by_panel_uid(
                                load_config(),
                                panel_uid,
                                fallback_service_number=resolved_service_number,
                            )
                    if still_exists:
                        resolved_after = _get_panel_balance_for_risk_check(int(alert_num or 1))
            except Exception as ex:
                rt.logger.warning(f"Отложенная проверка баланса после transport-error #{order_id_str} не удалась: {ex}")
            try:
                _emit_alert(resolved_after, alert_num)
            except Exception as ex:
                rt.logger.exception(f"Ошибка отправки отложенного alert #{order_id_str}: {ex}")

        worker = threading.Thread(
            target=_delayed_risk_alert,
            name=f"autosmm-transport-alert-{order_id_str}",
            daemon=True,
        )
        rt.register_background_thread(worker, state=target_state)
        worker.start()
        return worker

    seller_notified = _emit_alert(balance_after, resolved_service_number)
    _notify_buyer_manual(seller_notified)
    return None
