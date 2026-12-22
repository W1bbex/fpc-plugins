"""Thread-safe panel URL validation and hybrid async balance cache."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

import requests

from .. import runtime as rt
from ..models import normalize_api_url as normalize_api_url
from ..storage.storage import load_config
from .panel_balance_cache import (
    PANEL_BALANCE_CACHE_TTL_SECONDS as PANEL_BALANCE_CACHE_TTL_SECONDS,
)
from .panel_balance_cache import (
    cache_inflight_dict_locked as _cache_inflight_dict_locked,
)
from .panel_balance_cache import (
    cache_services_dict_locked as _cache_services_dict_locked,
)
from .panel_balance_cache import (
    compute_total_balance_text as compute_total_balance_text,
)
from .panel_balance_cache import (
    format_currency_symbol as format_currency_symbol,
)
from .panel_balance_cache import (
    get_cached_total_balance_text as get_cached_total_balance_text,
)
from .panel_balance_cache import (
    invalidate_panel_balance_cache as invalidate_panel_balance_cache,
)
from .panel_balance_cache import (
    is_panel_balance_cache_stale as is_panel_balance_cache_stale,
)
from .panel_errors import (
    format_balance_body_for_log,
    map_panel_status_from_text,
    normalize_api_key,
    parse_panel_balance_value,
    sanitize_secret_text,
    validate_api_key_for_action,
)
from .panel_http import format_panel_http_trace, panel_api_json

UI_BALANCE_TIMEOUT_SECONDS = 3


def extract_service_domain(api_url: Any) -> str:
    """Extract normalized lowercase domain[:port] from a configured panel URL."""
    raw_url = str(api_url or "").strip()
    if not raw_url:
        return ""
    try:
        normalized = normalize_api_url(raw_url)
    except ValueError:
        normalized = raw_url if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", raw_url) else f"https://{raw_url.lstrip('/')}"

    try:
        host = str(urlsplit(normalized).netloc or "").strip().lower()
    except ValueError:
        return ""
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    if host.startswith("www."):
        host = host[4:]
    return host


def is_placeholder_api_url(api_url: Any) -> bool:
    """Return True when the panel URL points to documentation placeholder domains."""
    domain = extract_service_domain(api_url).split(":", 1)[0].lower()
    return domain in {"example.com", "example.org", "example.net", "test.com"}


def has_valid_service_credentials(service_number: int, service_cfg: dict[str, Any] | None) -> bool:
    """Return True if a service entry has non-placeholder URL and API key ready to query."""
    return _balance_credentials_error(service_number, service_cfg) is None


def _balance_credentials_error(service_number: int, service_cfg: dict[str, Any] | None) -> str | None:
    cfg = service_cfg or {}
    api_url_raw = str(cfg.get("api_url") or "").strip()
    api_key = normalize_api_key(cfg.get("api_key"))
    if not api_url_raw or is_placeholder_api_url(api_url_raw):
        return "укажите URL панели"
    if not api_key:
        return "укажите ключ API"
    if validate_api_key_for_action(service_number, "balance", api_key):
        return "ключ API не прошёл проверку"
    try:
        normalize_api_url(api_url_raw)
    except ValueError:
        return "URL панели не прошёл проверку"
    return None


def _unavailable_balance(reason: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status_emoji": "❌",
        "balance_text": "недоступно",
        "balance_value": None,
        "currency": None,
        "error_detail": reason,
    }


def _balance_response_error(response: Any, payload: Any, invalid_json: bool) -> tuple[str, str]:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = map_panel_status_from_text(error) if isinstance(error, str) else None
    status = getattr(response, "status_code", None)
    if code == "rate_limited" or status == 429:
        return "панель ограничила частоту запросов", "rate_limited"
    if code == "user_inactive":
        return "панель отклонила ключ или аккаунт неактивен", code
    if status in (401, 403):
        return "панель отклонила доступ", "access_denied"
    if code == "unsupported_action":
        return "панель не поддерживает запрос баланса", code
    if error:
        return "панель вернула ошибку API", code or "panel_error"
    if isinstance(status, int) and not 200 <= status < 300:
        return "панель вернула ошибку HTTP", "http_error"
    if invalid_json:
        return "панель вернула ответ в неожиданном формате", "invalid_json"
    if not isinstance(payload, dict) or "balance" not in payload:
        return "в ответе панели отсутствует баланс", "missing_balance"
    return "", ""


def _request_exception_reason(ex: requests.exceptions.RequestException) -> str:
    if isinstance(ex, requests.exceptions.Timeout):
        return "панель не ответила вовремя"
    if isinstance(ex, requests.exceptions.SSLError):
        return "ошибка TLS при подключении к панели"
    if isinstance(ex, requests.exceptions.TooManyRedirects):
        return "слишком много перенаправлений"
    return "не удалось связаться с панелью"


def _parse_balance_ok_payload(
    response: Any,
    payload: Any,
    invalid_json: bool,
) -> tuple[dict[str, Any] | None, str, str]:
    reason, detail = _balance_response_error(response, payload, invalid_json)
    if reason:
        return None, reason, detail
    try:
        balance_value = parse_panel_balance_value(payload.get("balance"))
    except ValueError:
        return None, "панель вернула некорректную сумму баланса", "invalid_balance"
    currency = str(payload.get("currency") or "RUB").upper().strip() or "RUB"
    return (
        {
            "ok": True,
            "status_emoji": "✅",
            "balance_text": f"{balance_value:.2f} {format_currency_symbol(currency)}".strip(),
            "balance_value": balance_value,
            "currency": currency,
            "updated_at": time.time(),
        },
        "",
        "",
    )


parse_balance_ok_payload = _parse_balance_ok_payload


def fetch_service_balance_payload(
    service_number: int,
    service_cfg: dict[str, Any] | None,
    timeout: int = 6,
    api_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch live balance payload for a single configured SMM panel service."""
    cfg = service_cfg or {}
    config_error = _balance_credentials_error(service_number, cfg)
    if config_error:
        return {**_unavailable_balance(config_error), "updated_at": time.time()}

    api_key = normalize_api_key(cfg.get("api_key"))
    request_json = api_json_fn or panel_api_json
    try:
        api_url = normalize_api_url(str(cfg.get("api_url") or "").strip())
        response, payload, response_body, invalid_json = request_json(
            api_url,
            {"key": api_key, "action": "balance"},
            timeout=timeout,
        )
    except requests.exceptions.RequestException as ex:
        reason = _request_exception_reason(ex)
        trace = format_panel_http_trace(ex.response)
        detail = f"{type(ex).__name__}: {sanitize_secret_text(ex, api_key)}"
        response_body = ex.response.text if ex.response is not None else None
    except ValueError as ex:
        reason, trace, detail, response_body = (
            "URL панели не прошёл проверку",
            "",
            sanitize_secret_text(ex, api_key),
            None,
        )
    else:
        trace = format_panel_http_trace(response)
        parsed_ok, reason, detail = _parse_balance_ok_payload(response, payload, invalid_json)
        if parsed_ok is not None:
            return parsed_ok

    if trace:
        reason = f"{reason} ({trace})"
    warning = f"{rt.LOGGER_PREFIX} Failed to fetch balance for service #{service_number}: {reason} [{detail}]"
    if response_body is not None:
        warning += f", body={format_balance_body_for_log(response_body, api_key)}"
    rt.logger.warning(warning)
    return {**_unavailable_balance(reason), "updated_at": time.time()}


def get_cached_service_balance(
    service_number: int,
    service_cfg: dict[str, Any] | None = None,
    *,
    ui: rt.UiCache | None = None,
) -> dict[str, Any]:
    """Return cached balance payload for one panel without performing network I/O."""
    target_ui = ui if ui is not None else rt.UI
    key = str(service_number)
    with target_ui.panel_balance_cache_lock:
        cached = _cache_services_dict_locked(target_ui).get(key)
        if isinstance(cached, dict):
            return dict(cached)
        inflight = _cache_inflight_dict_locked(target_ui)
        is_refreshing = "all" in inflight or f"srv:{service_number}" in inflight

    if service_cfg is not None:
        config_error = _balance_credentials_error(service_number, service_cfg)
        if config_error:
            return _unavailable_balance(config_error)

    return {
        "ok": False,
        "status_emoji": "⏳",
        "balance_text": "обновляется..." if is_refreshing else "не проверялся",
        "balance_value": None,
        "currency": None,
        "pending": True,
    }


def _collect_service_targets(
    services_cfg: dict[str, Any],
    service_number: int | None = None,
) -> list[tuple[str, int, dict[str, Any]]]:
    targets: list[tuple[str, int, dict[str, Any]]] = []
    if service_number is not None:
        key = str(int(service_number))
        srv_cfg = services_cfg.get(key)
        if isinstance(srv_cfg, dict):
            targets.append((key, int(service_number), dict(srv_cfg)))
        return targets

    for srv_key, srv_cfg in services_cfg.items():
        if not isinstance(srv_cfg, dict):
            continue
        try:
            srv_int = int(srv_key)
        except (TypeError, ValueError):
            srv_int = 0
        targets.append((str(srv_key), srv_int, dict(srv_cfg)))
    return targets


def _poll_balance_targets(
    targets: list[tuple[str, int, dict[str, Any]]],
    *,
    timeout: int,
    api_json_fn: Callable[..., Any] | None,
) -> dict[str, dict[str, Any]]:
    if len(targets) == 1:
        srv_key, srv_int, srv_cfg = targets[0]
        return {srv_key: fetch_service_balance_payload(srv_int, srv_cfg, timeout=timeout, api_json_fn=api_json_fn)}
    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
        futures = {
            srv_key: pool.submit(fetch_service_balance_payload, srv_int, srv_cfg, timeout, api_json_fn)
            for srv_key, srv_int, srv_cfg in targets
        }
        for srv_key, future in futures.items():
            try:
                results[srv_key] = future.result()
            except Exception as ex:
                rt.logger.warning(f"{rt.LOGGER_PREFIX} Failed polling balance for service #{srv_key}: {ex}")
                results[srv_key] = {**_unavailable_balance("недоступно"), "updated_at": time.time()}
    return results


def _commit_balance_results(
    target_ui: rt.UiCache,
    services_cfg: dict[str, Any],
    results: dict[str, dict[str, Any]],
    *,
    start_generation: int,
    service_number: int | None,
) -> tuple[bool, str]:
    now_ts = time.time()
    with target_ui.panel_balance_cache_lock:
        cache = target_ui.panel_balance_cache
        if int(cache.get("generation") or 0) != start_generation:
            return False, str(cache.get("text") or "недоступно")
        services_map = _cache_services_dict_locked(target_ui)
        if service_number is None:
            for stale_key in [k for k in list(services_map.keys()) if k not in services_cfg]:
                services_map.pop(stale_key, None)
            cache["timestamp"] = now_ts
        services_map.update(results)
        total_text = compute_total_balance_text(services_cfg, services_map)
        cache["text"] = total_text
        return True, total_text


def refresh_panel_balances_sync(
    cfg: dict[str, Any] | None = None,
    *,
    timeout: int = 6,
    service_number: int | None = None,
    force: bool = True,
    max_age_seconds: int = PANEL_BALANCE_CACHE_TTL_SECONDS,
    api_json_fn: Callable[..., Any] | None = None,
    ui: rt.UiCache | None = None,
) -> tuple[bool, str]:
    """Poll one or all panel balances in parallel and update cache if generation did not advance."""
    target_ui = ui if ui is not None else rt.UI
    effective_cfg = cfg if isinstance(cfg, dict) else load_config()
    services_cfg = (effective_cfg.get("services") or {}) if isinstance(effective_cfg, dict) else {}

    with target_ui.panel_balance_cache_lock:
        if not force and not is_panel_balance_cache_stale(
            service_number=service_number,
            max_age_seconds=max_age_seconds,
            ui=target_ui,
        ):
            return False, get_cached_total_balance_text(effective_cfg, ui=target_ui)
        start_generation = int(target_ui.panel_balance_cache.get("generation") or 0)

    if not services_cfg:
        with target_ui.panel_balance_cache_lock:
            cache = target_ui.panel_balance_cache
            if int(cache.get("generation") or 0) != start_generation:
                return False, str(cache.get("text") or "недоступно")
            _cache_services_dict_locked(target_ui).clear()
            cache["timestamp"] = time.time()
            cache["text"] = "недоступно"
            return True, "недоступно"

    targets = _collect_service_targets(services_cfg, service_number=service_number)
    if not targets:
        return False, get_cached_total_balance_text(effective_cfg, ui=target_ui)

    results = _poll_balance_targets(targets, timeout=timeout, api_json_fn=api_json_fn)
    return _commit_balance_results(
        target_ui,
        services_cfg,
        results,
        start_generation=start_generation,
        service_number=service_number,
    )


def _claim_balance_refresh_slot(
    target_ui: rt.UiCache,
    inflight_key: str,
    *,
    force: bool,
    service_number: int | None,
    max_age_seconds: int,
    on_complete: Callable[[bool, str], Any] | None,
) -> dict[str, Any] | None:
    with target_ui.panel_balance_cache_lock:
        if not force and not is_panel_balance_cache_stale(
            service_number=service_number,
            max_age_seconds=max_age_seconds,
            ui=target_ui,
        ):
            return None
        inflight = _cache_inflight_dict_locked(target_ui)
        existing = inflight.get(inflight_key)
        if existing is None and service_number is not None and not force:
            existing = inflight.get("all")
        if existing is not None:
            if on_complete is not None:
                existing.setdefault("callbacks", []).append(on_complete)
            return None
        callbacks = [on_complete] if on_complete is not None else []
        entry = {"started_at": time.time(), "callbacks": callbacks}
        inflight[inflight_key] = entry
        return entry


def _run_balance_refresh_callbacks(
    callbacks: list[Callable[[bool, str], Any]],
    updated: bool,
    total_text: str,
) -> None:
    for callback in callbacks:
        try:
            callback(updated, total_text)
        except Exception as ex:
            rt.logger.debug(f"{rt.LOGGER_PREFIX} Balance refresh callback failed: {ex}")


def schedule_panel_balances_refresh(
    cfg: dict[str, Any] | None = None,
    *,
    force: bool = False,
    max_age_seconds: int = PANEL_BALANCE_CACHE_TTL_SECONDS,
    timeout: int = UI_BALANCE_TIMEOUT_SECONDS,
    service_number: int | None = None,
    on_complete: Callable[[bool, str], Any] | None = None,
    api_json_fn: Callable[..., Any] | None = None,
    ui: rt.UiCache | None = None,
    state: rt.AppState | None = None,
) -> bool:
    """Start a deduplicated background balance poll when stale/forced and invoke callbacks on completion."""
    target_ui = ui if ui is not None else rt.UI
    target_state = state if state is not None else rt.STATE
    effective_cfg = cfg if isinstance(cfg, dict) else load_config()
    if not ((effective_cfg.get("services") or {}) if isinstance(effective_cfg, dict) else {}):
        return False

    inflight_key = "all" if service_number is None else f"srv:{int(service_number)}"
    inflight_entry = _claim_balance_refresh_slot(
        target_ui,
        inflight_key,
        force=force,
        service_number=service_number,
        max_age_seconds=max_age_seconds,
        on_complete=on_complete,
    )
    if inflight_entry is None:
        return False

    def _release_inflight() -> list[Callable[[bool, str], Any]]:
        with target_ui.panel_balance_cache_lock:
            inflight_map = _cache_inflight_dict_locked(target_ui)
            entry = inflight_map.pop(inflight_key, None) if inflight_map.get(inflight_key) is inflight_entry else inflight_entry
            return list((entry or {}).get("callbacks") or [])

    def _worker() -> None:
        updated, total_text = False, "недоступно"
        try:
            updated, total_text = refresh_panel_balances_sync(
                effective_cfg,
                timeout=timeout,
                service_number=service_number,
                force=True,
                max_age_seconds=max_age_seconds,
                api_json_fn=api_json_fn,
                ui=target_ui,
            )
        except Exception as ex:
            rt.logger.warning(f"{rt.LOGGER_PREFIX} Background balance refresh failed: {ex}")
        finally:
            pending_callbacks = _release_inflight()
        _run_balance_refresh_callbacks(pending_callbacks, updated, total_text)

    thread = threading.Thread(target=_worker, name=f"autosmm-balance-{inflight_key}", daemon=True)
    rt.register_background_thread(thread, state=target_state)
    try:
        thread.start()
    except (RuntimeError, OSError) as ex:
        _run_balance_refresh_callbacks(_release_inflight(), False, "недоступно")
        rt.logger.warning(f"{rt.LOGGER_PREFIX} Failed to start balance refresh thread: {ex}")
        return False
    except BaseException:
        _release_inflight()
        raise
    return True


def schedule_single_panel_balance_refresh(
    service_number: int,
    cfg: dict[str, Any] | None = None,
) -> bool:
    """Trigger a non-blocking balance refresh for one service after order placement."""
    return schedule_panel_balances_refresh(
        cfg=cfg,
        force=True,
        timeout=6,
        service_number=int(service_number),
    )
