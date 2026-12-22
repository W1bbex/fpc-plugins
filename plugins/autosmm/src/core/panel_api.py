"""Order, status, and balance operations for PerfectPanel/Peakerr SMM APIs."""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from ..models import PanelServiceConfig, normalize_api_url
from ..storage.storage import load_config
from .panel_balances import parse_balance_ok_payload
from .panel_errors import (
    classify_panel_api_result,
    normalize_api_key,
    sanitize_secret_text,
    stringify_for_matching,
    validate_api_key_for_action,
)
from .panel_http import panel_api_json
from .panel_status_parser import (
    build_status_result_from_entry,
    extract_batch_status_entries,
    extract_order_id_from_obj,
    is_incorrect_order_id_text,
)

logger = logging.getLogger("FPC.autosmm")


def extract_service_credentials(config: Any, service_number: Any) -> tuple[str | None, str, str | None]:
    cfg = config
    services = cfg.get("services") if isinstance(cfg, dict) else None
    service_raw = services.get(str(service_number)) if isinstance(services, dict) else None
    if not isinstance(service_raw, (dict, PanelServiceConfig)):
        return None, "", f"Нет настроек для service_number={service_number}"
    service_cfg = PanelServiceConfig.from_dict(service_raw) if isinstance(service_raw, dict) else service_raw
    if not service_cfg.api_url:
        return None, "", f"Не указан api_url для service_number={service_number}"
    try:
        api_url = normalize_api_url(service_cfg.api_url)
    except ValueError as ex:
        return None, "", f"Некорректный api_url для service_number={service_number}: {ex}"
    api_key = normalize_api_key(service_cfg.api_key)
    return api_url, api_key, None


def _parse_created_order_response(
    resp_: Any,
    j_: Any,
    classified: dict[str, Any],
    api_key: str,
) -> tuple[bool, int | None, dict[str, Any]]:
    if classified["error"] != "success":
        return (False, None, classified)
    order_id = extract_order_id_from_obj(j_)
    http_status = getattr(resp_, "status_code", None)
    if order_id is not None and order_id > 0:
        return (True, order_id, {"error": "success", "error_class": None, "detail": "OK", "response": j_, "http_status": http_status})
    return (
        False,
        None,
        {
            "error": "unknown",
            "error_class": "UNKNOWN_ERROR",
            "detail": sanitize_secret_text(f"Failed to parse order from panel response: {j_}", api_key),
            "response": j_,
            "http_status": http_status,
        },
    )


def _panel_send_order(
    _c: Any,
    service_number: int,
    service_id: int,
    link: str,
    quantity: int,
    api_timeout: int = 20,
    *,
    config: Any,
) -> tuple[bool, int | None, dict[str, Any]]:
    """Send an order to a configured SMM panel service."""
    api_url, api_key, config_err = extract_service_credentials(config, service_number)
    if config_err or not api_url:
        return (
            False, None,
            {
                "error": "service_inactive",
                "error_class": "PANEL_ERROR",
                "detail": config_err or f"Missing config for service_number={service_number}",
                "response": None,
                "http_status": None,
            },
        )
    invalid_key_payload = validate_api_key_for_action(service_number, "add", api_key)
    if invalid_key_payload:
        raw_detail = invalid_key_payload.get("detail")
        return (
            False, None,
            classify_panel_api_result(
                action="add",
                payload=invalid_key_payload,
                local_status="user_inactive",
                local_detail=str(raw_detail) if raw_detail is not None else None,
                secret_value=api_key,
            ),
        )
    try:
        resp_, j_, raw_text, invalid_json = panel_api_json(
            api_url,
            {"key": api_key, "action": "add", "service": service_id, "link": link, "quantity": quantity},
            timeout=api_timeout,
        )
        classified = classify_panel_api_result(
            action="add", response=resp_, payload=j_, raw_text=raw_text, invalid_json=invalid_json, secret_value=api_key,
        )
        return _parse_created_order_response(resp_, j_, classified, api_key)
    except requests.exceptions.RequestException as ex:
        return (False, None, classify_panel_api_result(action="add", exception=ex, secret_value=api_key))
    except (json.JSONDecodeError, ValueError, TypeError, KeyError, AttributeError) as ex:
        return (
            False, None,
            {"error": "unknown", "error_class": "UNKNOWN_ERROR", "detail": sanitize_secret_text(ex, api_key), "response": None, "http_status": None},
        )


def _panel_single_status(service_number: int, panel_order_id: int, timeout: int = 15, *, config: Any) -> dict[str, Any]:
    api_url, api_key, config_err = extract_service_credentials(config, service_number)
    if config_err or not api_url:
        return {"ok": False, "error": "service_inactive", "detail": config_err or f"Нет настроек для service_number={service_number}"}
    invalid_key_payload = validate_api_key_for_action(service_number, "status", api_key)
    if invalid_key_payload:
        return {"ok": False, "error": "user_inactive", "detail": invalid_key_payload.get("detail", "Некорректный API-ключ.")}
    try:
        response, payload, raw_text, invalid_json = panel_api_json(
            api_url,
            {"key": api_key, "action": "status", "order": panel_order_id},
            timeout=timeout,
        )
        http_status = getattr(response, "status_code", None)
        classified = classify_panel_api_result(
            action="status",
            response=response,
            payload=payload,
            raw_text=raw_text,
            invalid_json=invalid_json,
            secret_value=api_key,
        )
        if http_status in (401, 403, 429):
            return {
                "ok": False,
                "error": classified.get("error", "http_error"),
                "detail": sanitize_secret_text(classified.get("detail", f"HTTP {http_status}"), api_key),
                "raw": classified.get("response"),
            }
        text_for_check = " ".join(part for part in [stringify_for_matching(payload), stringify_for_matching(raw_text)] if part).strip()
        if not invalid_json and (http_status is None or http_status < 500) and is_incorrect_order_id_text(text_for_check):
            return {
                "ok": False,
                "error": "incorrect_order_id",
                "detail": sanitize_secret_text(text_for_check or "Incorrect order ID", api_key),
                "raw": payload if payload is not None else raw_text,
            }
        if classified.get("error") != "success":
            logger.error(
                f"STATUS CHECK ERROR: service=#{service_number}, order={panel_order_id}, "
                f"error={classified.get('error')}, detail={sanitize_secret_text(classified.get('detail'), api_key)}"
            )
            return {
                "ok": False,
                "error": classified.get("error", "unknown"),
                "detail": sanitize_secret_text(classified.get("detail", "Не удалось подтвердить состояние заказа."), api_key),
                "raw": classified.get("response"),
            }
        return build_status_result_from_entry(payload)
    except requests.exceptions.Timeout as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.error(f"STATUS CHECK TIMEOUT: service=#{service_number}, order={panel_order_id}, error={safe_ex}")
        return {"ok": False, "error": "timeout", "detail": safe_ex}
    except requests.exceptions.RequestException as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.error(f"STATUS CHECK NETWORK ERROR: service=#{service_number}, order={panel_order_id}, error={safe_ex}")
        return {"ok": False, "error": "network_error", "detail": safe_ex}
    except (json.JSONDecodeError, ValueError, TypeError, KeyError, AttributeError) as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.error(f"STATUS CHECK UNKNOWN ERROR: service=#{service_number}, order={panel_order_id}, error={safe_ex}")
        return {"ok": False, "error": "unknown", "detail": safe_ex}


def _panel_batch_status(service_number: int, order_ids: list[int], timeout: int = 20, *, config: Any) -> dict[str, Any]:
    api_url, api_key, config_err = extract_service_credentials(config, service_number)
    if config_err or not api_url:
        return {"ok": False, "error": "service_inactive", "detail": config_err or f"Нет настроек для service_number={service_number}"}
    invalid_key_payload = validate_api_key_for_action(service_number, "status", api_key)
    if invalid_key_payload:
        return {"ok": False, "error": "user_inactive", "detail": invalid_key_payload.get("detail", "Некорректный API-ключ.")}
    orders_param = ",".join(str(order_id) for order_id in order_ids)
    try:
        response, payload, raw_text, invalid_json = panel_api_json(
            api_url,
            {"key": api_key, "action": "status", "orders": orders_param},
            timeout=timeout,
        )
        http_status = getattr(response, "status_code", None)
        entries = extract_batch_status_entries(payload, order_ids)
        if entries:
            return {"ok": True, "entries": entries}
        classified = classify_panel_api_result(
            action="status",
            response=response,
            payload=payload,
            raw_text=raw_text,
            invalid_json=invalid_json,
            secret_value=api_key,
        )
        if http_status in (401, 403, 429):
            return {
                "ok": False,
                "error": classified.get("error", "http_error"),
                "detail": sanitize_secret_text(classified.get("detail", f"HTTP {http_status}"), api_key),
                "raw": classified.get("response"),
            }
        text_for_check = " ".join(part for part in [stringify_for_matching(payload), stringify_for_matching(raw_text)] if part).strip()
        if not invalid_json and (http_status is None or http_status < 500) and is_incorrect_order_id_text(text_for_check):
            return {
                "ok": False,
                "error": "incorrect_order_id",
                "detail": sanitize_secret_text(text_for_check or "Incorrect order ID", api_key),
                "raw": payload if payload is not None else raw_text,
            }
        if classified.get("error") != "success":
            logger.error(
                f"BATCH STATUS ERROR: service=#{service_number}, orders={orders_param}, "
                f"error={classified.get('error')}, detail={sanitize_secret_text(classified.get('detail'), api_key)}"
            )
            return {
                "ok": False,
                "error": classified.get("error", "unknown"),
                "detail": sanitize_secret_text(classified.get("detail", "Не удалось обработать batch status ответ."), api_key),
                "raw": classified.get("response"),
            }
        fallback_result = build_status_result_from_entry(payload)
        return {
            "ok": False,
            "error": fallback_result.get("error", "unknown"),
            "detail": sanitize_secret_text(fallback_result.get("detail", "Не удалось обработать batch status ответ."), api_key),
            "raw": payload,
        }
    except requests.exceptions.Timeout as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.error(f"BATCH STATUS TIMEOUT: service=#{service_number}, orders={orders_param}, error={safe_ex}")
        return {"ok": False, "error": "timeout", "detail": safe_ex}
    except requests.exceptions.RequestException as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.error(f"BATCH STATUS NETWORK ERROR: service=#{service_number}, orders={orders_param}, error={safe_ex}")
        return {"ok": False, "error": "network_error", "detail": safe_ex}
    except (json.JSONDecodeError, ValueError, TypeError, KeyError, AttributeError) as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.error(f"BATCH STATUS UNKNOWN ERROR: service=#{service_number}, orders={orders_param}, error={safe_ex}")
        return {"ok": False, "error": "unknown", "detail": safe_ex}


def send_order_to_service(
    c: Any,
    service_number: int,
    service_id: int,
    link: str,
    quantity: int,
    api_timeout: int = 20,
) -> tuple[bool, int | None, dict[str, Any]]:
    return _panel_send_order(c, service_number, service_id, link, quantity, api_timeout, config=load_config())


def fetch_single_order_status(service_number: int, panel_order_id: int, timeout: int = 15) -> dict[str, Any]:
    return _panel_single_status(service_number, panel_order_id, timeout, config=load_config())


def fetch_batch_order_status(service_number: int, order_ids: list[int], timeout: int = 20) -> dict[str, Any]:
    return _panel_batch_status(service_number, order_ids, timeout, config=load_config())


def get_panel_balance_for_risk_check(service_number: Any) -> dict[str, Any]:
    cfg = load_config()
    service_cfg = (cfg.get("services") or {}).get(str(service_number))
    if not isinstance(service_cfg, dict):
        return {"ok": False, "error": "service_not_found", "text": "недоступно"}

    raw_url = str(service_cfg.get("api_url") or "").strip()
    api_key = normalize_api_key(service_cfg.get("api_key"))
    if not raw_url or not api_key:
        return {"ok": False, "error": "credentials_missing", "text": "недоступно"}
    try:
        api_url = normalize_api_url(raw_url)
    except ValueError as ex:
        logger.warning(f"BALANCE RISK CHECK INVALID URL: service=#{service_number}, error={ex}")
        return {"ok": False, "error": "invalid_api_url", "text": "недоступно"}

    try:
        response, payload, _raw_text, invalid_json = panel_api_json(
            api_url,
            {"key": api_key, "action": "balance"},
            timeout=6,
        )
        parsed, reason, detail = parse_balance_ok_payload(response, payload, invalid_json)
        if parsed is None:
            raise ValueError(detail or reason or "панель не вернула balance")
        balance_value = float(parsed["balance_value"])
        currency = str(parsed["currency"])
        return {
            "ok": True,
            "balance": balance_value,
            "currency": currency,
            "text": f"{balance_value:.2f} {currency}",
        }
    except (requests.exceptions.RequestException, json.JSONDecodeError, ValueError, TypeError, KeyError, AttributeError) as ex:
        safe_ex = sanitize_secret_text(ex, api_key)
        logger.warning(f"BALANCE RISK CHECK FAILED: service=#{service_number}, error={safe_ex}")
        return {"ok": False, "error": safe_ex[:120], "text": "недоступно"}
