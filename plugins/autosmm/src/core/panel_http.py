"""HTTP transport and response decoding for SMM panels."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlsplit

import requests

from ..models import normalize_api_url
from .panel_errors import format_balance_body_for_log, sanitize_secret_text

LOGGER_PREFIX = "[AUTO autosmm]"
logger = logging.getLogger("FPC.autosmm")
PANEL_API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}


def _stringify_panel_params(params: dict[str, Any] | None) -> dict[str, str]:
    encoded: dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        encoded[str(key)] = str(value)
    return encoded


def _decode_panel_response_payload(response: requests.Response | None) -> tuple[Any, str, bool]:
    raw_text = response.text if response is not None else ""
    if response is None:
        return None, raw_text, True
    try:
        return response.json(), raw_text, False
    except ValueError:
        text = (raw_text or "").strip()
        if not text:
            return None, raw_text, True
        try:
            return json.loads(text), raw_text, False
        except ValueError:
            return None, raw_text, True


def _panel_response_looks_like_html(raw_text: str) -> bool:
    snippet = str(raw_text or "").lstrip()[:240].lower()
    return snippet.startswith(("<!doctype", "<html", "<head", "<body"))


def format_panel_http_trace(response: requests.Response | None) -> str:
    if response is None:
        return ""
    responses = [*(getattr(response, "history", None) or ()), response]
    codes = [getattr(item, "status_code", None) for item in responses]
    trace = " → ".join(str(code) for code in codes if isinstance(code, int) and 100 <= code <= 599)
    return f"HTTP {trace}" if trace else ""


_NON_IDEMPOTENT_ACTIONS = frozenset({"add", "refill", "cancel"})


def _should_retry_panel_via_get(
    action: str,
    response: requests.Response | None,
    payload: Any,
    invalid_json: bool,
    post_exception: Exception | None,
) -> bool:
    # Never retry non-idempotent actions except when the panel clearly rejected POST as a method.
    # Timeout / ConnectionError / HTML after POST can mean the action was already accepted.
    normalized_action = str(action or "").strip().lower()
    if normalized_action in _NON_IDEMPOTENT_ACTIONS:
        if post_exception is not None or response is None:
            return False
        return response.status_code in (405, 501)
    if post_exception is not None:
        return True
    if response is None:
        return True
    if response.status_code in (404, 405, 501):
        return True
    if _panel_response_looks_like_html(response.text or ""):
        return True
    if invalid_json and payload is None:
        return True
    return False


def _execute_panel_api_request(
    api_url: str,
    params: dict[str, Any],
    timeout: int = 15,
) -> tuple[requests.Response, tuple[Any, str, bool] | None]:
    """Execute POST (with compatibility GET fallback) and reuse decoded POST payload."""
    raw_url = str(api_url or "").strip()
    if not raw_url:
        raise ValueError("не указан API URL панели")
    url = normalize_api_url(raw_url)
    data = _stringify_panel_params(params)
    action = str(data.get("action") or "")
    if action == "balance" and urlsplit(url).netloc in ("vingboost.com", "vingboost.com:443"):
        resp = requests.get(
            url, params=data, headers=PANEL_API_HEADERS, timeout=timeout, allow_redirects=False
        )
        return resp, None

    post_error: Exception | None = None
    response: requests.Response | None = None
    payload: Any = None
    invalid_json = True

    try:
        response = requests.post(url, data=data, headers=PANEL_API_HEADERS, timeout=timeout)
        payload, raw_text, invalid_json = _decode_panel_response_payload(response)
        if not _should_retry_panel_via_get(action, response, payload, invalid_json, None):
            return response, (payload, raw_text, invalid_json)
        fallback_detail = (
            f"{LOGGER_PREFIX} PANEL API POST fallback to GET: action={action}, "
            f"{format_panel_http_trace(response)}"
        )
        if action == "balance":
            fallback_detail += f", body={format_balance_body_for_log(raw_text, data.get('key'))}"
        logger.info(fallback_detail)
    except requests.exceptions.RequestException as ex:
        post_error = ex
        if not _should_retry_panel_via_get(action, None, None, True, ex):
            raise
        logger.info(
            f"{LOGGER_PREFIX} PANEL API POST failed, trying GET: action={action}, "
            f"error={sanitize_secret_text(ex, data.get('key'))}"
        )

    try:
        resp = requests.get(
            url, params=data, headers=PANEL_API_HEADERS, timeout=timeout, allow_redirects=False
        )
        return resp, None
    except requests.exceptions.RequestException:
        if post_error is not None:
            raise post_error from None
        raise


def _panel_api_request(
    api_url: str,
    params: dict[str, Any],
    timeout: int = 15,
) -> requests.Response:
    """Call a PerfectPanel / SocPanel v2 endpoint.

    Official method is POST application/x-www-form-urlencoded (Peakerr, PerfectPanel,
    SocPanel PHP examples). Vingboost documents GET for balance; other calls
    use GET only as a compatibility fallback.
    """
    response, _decoded = _execute_panel_api_request(api_url, params, timeout=timeout)
    return response


def panel_api_json(
    api_url: str,
    params: dict[str, Any],
    timeout: int = 15,
) -> tuple[requests.Response, Any, str, bool]:
    action = (params or {}).get("action")
    raw_key = str((params or {}).get("key") or "")
    masked_params = dict(params or {})
    if "key" in masked_params:
        masked_params["key"] = f"{raw_key[:4]}***" if len(raw_key) > 8 else "***"
    safe_url = sanitize_secret_text(api_url, raw_key)
    logger.debug(f"[PANEL REQ] url={safe_url}, action={action}, params={masked_params}")
    response, decoded = _execute_panel_api_request(api_url, params, timeout=timeout)
    payload, raw_text, invalid_json = (
        decoded if decoded is not None else _decode_panel_response_payload(response)
    )
    trace = format_panel_http_trace(response)
    summary = f"[PANEL RESP] {trace}, action={action}, invalid_json={invalid_json}"
    if action != "balance":
        safe_body = format_balance_body_for_log(str(raw_text or ""), raw_key)[:300]
        summary += f", body={safe_body}"
    logger.debug(summary)
    return response, payload, raw_text, invalid_json
