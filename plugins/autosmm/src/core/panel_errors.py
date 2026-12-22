"""Response classification, error mapping, balance parsing, and secret redaction for SMM panel APIs."""

from __future__ import annotations

import json
import logging
import math
import re
from html import escape
from typing import Any
from urllib.parse import quote, quote_plus

import requests

from .links import ZERO_WIDTH_INVISIBLE_CHARS

LOGGER_PREFIX = "[AUTO autosmm]"
logger = logging.getLogger("FPC.autosmm")

_SECRET_QUERY_PARAM_RE = re.compile(r"([?&](?:key|api_key|token)=)([^&\s'\"\\)]+)", re.IGNORECASE)
_BALANCE_RESPONSE_SECRET_RE = re.compile(
    r"""(?P<field>\b(?:api[_-]?key|key|(?:(?:access|refresh|bot)[_-]?)?token|password|"""
    r"""(?:client[_-]?)?secret|authorization|cookie|session[_-]?id)["']?\s*[:=]\s*)"""
    r"""(?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:bearer\s+)?[^\s"'&<>,;{}\[\]]+)""",
    re.IGNORECASE,
)

EXPECTED_API_KEY_LENGTH = 60
MIN_API_KEY_LENGTH = 8
MAX_API_KEY_LENGTH = 256
PLACEHOLDER_API_KEYS = {
    "your_api_key",
    "your-api-key",
    "api_key",
    "apikey",
    "xxx",
    "changeme",
    "insert_api_key_here",
}


def normalize_api_key(api_key: Any) -> str:
    value = str(api_key or "")
    value = value.translate(ZERO_WIDTH_INVISIBLE_CHARS)
    value = value.strip().strip("\"'").strip()
    value = re.sub(r"^(?:api[\s_]*key|ключ)\s*[:=]\s*", "", value, flags=re.IGNORECASE).strip()
    return value


def sanitize_secret_text(text: Any, secret_value: str | None = None) -> str:
    cleaned = _SECRET_QUERY_PARAM_RE.sub(r"\1***", str(text or ""))
    secret = normalize_api_key(secret_value)
    if secret and secret in cleaned:
        masked = f"{secret[:4]}***" if len(secret) > 8 else "***"
        cleaned = cleaned.replace(secret, masked)
    return cleaned


def format_balance_body_for_log(body: str, api_key: str | None) -> str:
    """Keep the response in one log record and mask common credential representations."""
    if api_key:
        key_forms = {
            api_key,
            quote(api_key, safe=""),
            quote_plus(api_key),
            escape(api_key),
            json.dumps(api_key, ensure_ascii=False)[1:-1],
            json.dumps(api_key)[1:-1],
        }
        for value in sorted(key_forms, key=len, reverse=True):
            body = body.replace(value, "***")

    def mask_field(match: re.Match[str]) -> str:
        value = match["value"]
        wrapper = value[0] if value[0] in ('"', "'") else ""
        return f"{match['field']}{wrapper}***{wrapper}"

    return repr(_BALANCE_RESPONSE_SECRET_RE.sub(mask_field, body))


def stringify_for_matching(value: Any) -> str:
    try:
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        logger.debug(f"Failed to serialize panel response for matching: {exc}")
    return str(value or "")


_PANEL_STATUS_TOKEN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "unsupported_action",
        (
            "unsupported_action", "unsupported action", "action not supported",
            "method not found", "invalid action", "unknown action", "endpoint not supported",
        ),
    ),
    (
        "service_inactive",
        (
            "service_inactive", "service inactive", "inactive service", "service is inactive",
            "service disabled", "disabled service", "service not active", "service not found",
            "incorrect service id", "wrong service id",
        ),
    ),
    (
        "insufficient_funds",
        (
            "insufficient_funds", "insufficient funds", "not enough funds", "not_enough_funds",
            "not enough balance", "not enough money", "insufficient balance",
        ),
    ),
    (
        "user_inactive",
        (
            "user_inactive", "user inactive", "inactive user", "invalid api key",
            "api key invalid", "incorrect api key", "wrong api key", "api key not found",
            "bad api key", "account inactive", "inactive account",
        ),
    ),
    ("rate_limited", ("rate_limited", "rate limit", "too many requests", "too_many_requests")),
    (
        "validation_error",
        (
            "validation_error", "validation error", "invalid link", "invalid url",
            "invalid quantity", "incorrect quantity", "invalid format", "required parameter",
            "parameter is required", "missing parameter", "less than minimum", "more than maximum",
            "min quantity", "max quantity",
        ),
    ),
)


def map_panel_status_from_text(text: str) -> str | None:
    """Map free-form SMM panel error text onto a canonical error code."""
    haystack_raw = str(text or "").lower()
    if not haystack_raw:
        return None
    haystack = haystack_raw.replace("-", "_")
    haystack_spaces = haystack.replace("_", " ")
    for status_code, tokens in _PANEL_STATUS_TOKEN_RULES:
        for token in tokens:
            token_norm = token.lower().replace("-", "_")
            if token_norm in haystack or token_norm.replace("_", " ") in haystack_spaces:
                return status_code
    return None


def _classify_local_or_exception_result(
    payload: Any,
    http_status: int | None,
    exception: Exception | None,
    local_status: str | None,
    local_detail: str | None,
    secret_value: str | None = None,
) -> dict[str, Any] | None:
    if local_status:
        return {
            "error": local_status,
            "error_class": "PANEL_ERROR" if local_status in (
                "service_inactive",
                "insufficient_funds",
                "user_inactive",
                "unsupported_action",
                "validation_error",
            ) else "TRANSPORT_ERROR",
            "detail": sanitize_secret_text(local_detail or "Локальная ошибка конфигурации.", secret_value),
            "response": payload,
            "http_status": http_status,
        }

    if exception is not None:
        error_code = "timeout" if isinstance(exception, requests.exceptions.Timeout) else "network_error"
        return {
            "error": error_code,
            "error_class": "TRANSPORT_ERROR",
            "detail": sanitize_secret_text(exception, secret_value),
            "response": payload,
            "http_status": http_status,
        }
    return None


def _classify_panel_payload_result(
    action: str,
    payload: Any,
    raw_text: str,
    text_for_match: str,
    http_status: int | None,
    invalid_json: bool,
    secret_value: str | None = None,
) -> dict[str, Any]:
    def _result(error: str, error_class: str | None, detail: str, response: Any) -> dict[str, Any]:
        return {
            "error": error,
            "error_class": error_class,
            "detail": detail,
            "response": response,
            "http_status": http_status,
        }

    raw_or_payload = payload if payload is not None else raw_text
    has_payload_error = isinstance(payload, dict) and bool(payload.get("error"))

    raw_order = payload.get("order") if isinstance(payload, dict) else None
    if (
        action == "add"
        and isinstance(payload, dict)
        and not isinstance(raw_order, bool)
        and raw_order not in (None, "")
        and not payload.get("error")
        and (http_status is None or http_status < 400)
    ):
        return _result("success", None, "OK", payload)

    if http_status == 429:
        detail_src = raw_text if invalid_json else text_for_match
        return _result(
            "rate_limited",
            "TRANSPORT_ERROR",
            sanitize_secret_text(detail_src or "HTTP 429", secret_value),
            raw_text if invalid_json else raw_or_payload,
        )

    if invalid_json:
        return _result(
            "invalid_json",
            "TRANSPORT_ERROR",
            sanitize_secret_text(raw_text or "Не удалось разобрать JSON-ответ панели.", secret_value),
            raw_text,
        )

    is_http_error = http_status is not None and http_status >= 400
    is_4xx_error = http_status is not None and 400 <= http_status < 500
    if is_http_error and not (is_4xx_error and has_payload_error):
        return _result("http_error", "TRANSPORT_ERROR", f"HTTP {http_status}", raw_or_payload)

    match_source = stringify_for_matching(payload) if is_http_error else text_for_match
    mapped_status = map_panel_status_from_text(match_source)
    if mapped_status:
        error_class = "TRANSPORT_ERROR" if mapped_status == "rate_limited" else "PANEL_ERROR"
        return _result(
            mapped_status,
            error_class,
            sanitize_secret_text(text_for_match or mapped_status, secret_value),
            payload if is_http_error else raw_or_payload,
        )

    if is_http_error:
        return _result("http_error", "TRANSPORT_ERROR", f"HTTP {http_status}", raw_or_payload)

    if action in ("status", "refill") and payload is not None and not has_payload_error:
        return _result("success", None, "OK", payload)

    return _result(
        "unknown",
        "UNKNOWN_ERROR",
        sanitize_secret_text(text_for_match or "Неизвестный ответ панели.", secret_value),
        raw_or_payload,
    )


def classify_panel_api_result(
    action: str,
    response: requests.Response | None = None,
    payload: Any = None,
    raw_text: str = "",
    exception: Exception | None = None,
    invalid_json: bool = False,
    local_status: str | None = None,
    local_detail: str | None = None,
    secret_value: str | None = None,
) -> dict[str, Any]:
    http_status = response.status_code if response is not None else None
    pre_classified = _classify_local_or_exception_result(
        payload=payload,
        http_status=http_status,
        exception=exception,
        local_status=local_status,
        local_detail=local_detail,
        secret_value=secret_value,
    )
    if pre_classified is not None:
        return pre_classified

    text_for_match = " ".join(part for part in [
        stringify_for_matching(payload),
        stringify_for_matching(raw_text),
    ] if part).strip()

    return _classify_panel_payload_result(
        action=action,
        payload=payload,
        raw_text=raw_text,
        text_for_match=text_for_match,
        http_status=http_status,
        invalid_json=invalid_json,
        secret_value=secret_value,
    )


def is_placeholder_api_key(api_key: Any) -> bool:
    key = normalize_api_key(api_key)
    return (not key) or (key.lower() in PLACEHOLDER_API_KEYS)


def _build_invalid_api_key_payload(service_number: int, action: str, api_key: Any) -> dict[str, str | int]:
    key = normalize_api_key(api_key)
    key_len = len(key)
    if is_placeholder_api_key(key):
        detail = (
            f"API-ключ не задан для service_number={service_number} перед action={action}."
        )
    elif key_len < MIN_API_KEY_LENGTH:
        detail = (
            f"API-ключ слишком короткий для service_number={service_number} перед action={action}: "
            f"{key_len} символов."
        )
    elif key_len > MAX_API_KEY_LENGTH:
        detail = (
            f"API-ключ слишком длинный для service_number={service_number} перед action={action}: "
            f"{key_len} символов."
        )
    else:
        detail = (
            f"Некорректный API-ключ для service_number={service_number} перед action={action}."
        )
    logger.warning(f"{LOGGER_PREFIX} {detail}")
    return {
        "error": "invalid_api_key",
        "detail": detail,
        "expected_length": EXPECTED_API_KEY_LENGTH,
        "actual_length": key_len,
    }


def validate_api_key_for_action(service_number: int, action: str, api_key: Any) -> dict[str, str | int] | None:
    key = normalize_api_key(api_key)
    if is_placeholder_api_key(key):
        return _build_invalid_api_key_payload(service_number, action, api_key)
    if len(key) < MIN_API_KEY_LENGTH or len(key) > MAX_API_KEY_LENGTH:
        return _build_invalid_api_key_payload(service_number, action, api_key)
    return None


def parse_panel_balance_value(raw_value: Any) -> float:
    """Parse panel balance strictly, rejecting None, blanks, booleans, and non-finite numbers."""
    if raw_value is None or isinstance(raw_value, bool):
        raise ValueError("панель не вернула balance")
    cleaned = str(raw_value).strip().replace(",", ".")
    if not cleaned:
        raise ValueError("панель вернула пустой balance")
    value = float(cleaned)
    if not math.isfinite(value):
        raise ValueError("панель вернула некорректный balance")
    return value


def _format_balance_risk_value(balance_payload: dict[str, Any] | None) -> str:
    if not isinstance(balance_payload, dict) or not balance_payload.get("ok"):
        return "недоступно"
    return str(balance_payload.get("text") or "недоступно")


def build_transport_error_balance_note(
    balance_before: dict[str, Any] | None,
    balance_after: dict[str, Any] | None,
) -> tuple[str, str]:
    before_text = _format_balance_risk_value(balance_before)
    after_text = _format_balance_risk_value(balance_after)

    if (
        isinstance(balance_before, dict)
        and isinstance(balance_after, dict)
        and balance_before.get("ok")
        and balance_after.get("ok")
        and str(balance_before.get("currency")) == str(balance_after.get("currency"))
    ):
        raw_before = balance_before.get("balance")
        raw_after = balance_after.get("balance")
        try:
            before_val = float(raw_before) if raw_before is not None else None
            after_val = float(raw_after) if raw_after is not None else None
        except (TypeError, ValueError):
            before_val = None
            after_val = None
        if before_val is not None and after_val is not None and math.isfinite(before_val) and math.isfinite(after_val):
            currency_code = str(balance_after.get("currency") or "").upper()
            delta = after_val - before_val
            if after_val < before_val:
                delta_text = f"{delta:.2f} {currency_code}".strip()
                note = (
                    f"Баланс до запроса: {before_text}\n"
                    f"Баланс после ошибки: {after_text}\n"
                    f"Разница: {delta_text}\n\n"
                    "Возможно, заказ был создан на панели, но AutoSMM не получил ответ.\n"
                    "Баланс — не доказательство создания заказа, а только признак риска."
                )
                return note, "high_risk_balance_decreased"
            if after_val > before_val:
                delta_text = f"+{delta:.2f} {currency_code}".strip()
                note = (
                    f"Баланс до запроса: {before_text}\n"
                    f"Баланс после ошибки: {after_text}\n"
                    f"Разница: {delta_text}\n\n"
                    "Баланс увеличился, но transport-error не позволяет безопасно продолжить автоматически.\n"
                    "Баланс — не доказательство отсутствия заказа, а только признак риска."
                )
                return note, "manual_check_balance_increased"
            note = (
                f"Баланс до запроса: {before_text}\n"
                f"Баланс после ошибки: {after_text}\n"
                "Разница: 0\n\n"
                "Баланс не изменился, но transport-error не позволяет безопасно продолжить автоматически.\n"
                "Баланс — не доказательство отсутствия заказа, а только признак риска."
            )
            return note, "manual_check_balance_unchanged"

    note = (
        "Баланс до/после проверить не удалось.\n"
        "Transport-error после add-запроса требует ручной проверки.\n"
        "Баланс — не источник правды, а только возможный признак риска."
    )
    return note, "manual_check_balance_unavailable"
