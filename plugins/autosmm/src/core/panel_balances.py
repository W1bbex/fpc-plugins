"""Thread-safe panel URL validation and hybrid async balance cache."""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from .. import runtime as rt
from ..models import normalize_api_url
from ..storage.storage import load_config
from .panel_errors import (
    _format_balance_body_for_log,
    _map_panel_status_from_text,
    _normalize_api_key,
    _sanitize_secret_text,
    _validate_api_key_for_action,
    parse_panel_balance_value,
)
from .panel_http import _format_panel_http_trace, _panel_api_json

PANEL_BALANCE_CACHE_TTL_SECONDS = 43200  # 12 hours
UI_BALANCE_TIMEOUT_SECONDS = 3


def format_currency_symbol(currency: str) -> str:
    """Return display currency suffix for Telegram menus."""
    currency_upper = str(currency or "").upper()
    if currency_upper == "RUB":
        return "₽"
    return currency_upper or ""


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


def has_valid_service_credentials(service_number: int, service_cfg: Optional[Dict[str, Any]]) -> bool:
    """Return True if a service entry has non-placeholder URL and API key ready to query."""
    return _balance_credentials_error(service_number, service_cfg) is None


def _balance_credentials_error(service_number: int, service_cfg: Optional[Dict[str, Any]]) -> Optional[str]:
    cfg = service_cfg or {}
    api_url_raw = str(cfg.get("api_url") or "").strip()
    api_key = _normalize_api_key(cfg.get("api_key"))
    if not api_url_raw or is_placeholder_api_url(api_url_raw):
        return "укажите URL панели"
    if not api_key:
        return "укажите ключ API"
    if _validate_api_key_for_action(service_number, "balance", api_key):
        return "ключ API не прошёл проверку"
    try:
        normalize_api_url(api_url_raw)
    except ValueError:
        return "URL панели не прошёл проверку"
    return None


def _unavailable_balance(reason: str) -> Dict[str, Any]:
    return {
        "ok": False,
        "status_emoji": "❌",
        "balance_text": "недоступно",
        "balance_value": None,
        "currency": None,
        "error_detail": reason,
    }


def _balance_response_error(response: Any, payload: Any, invalid_json: bool) -> Tuple[str, str]:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = _map_panel_status_from_text(error) if isinstance(error, str) else None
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


def fetch_service_balance_payload(
    service_number: int,
    service_cfg: Optional[Dict[str, Any]],
    timeout: int = 6,
    api_json_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Fetch live balance payload for a single configured SMM panel service."""
    cfg = service_cfg or {}
    config_error = _balance_credentials_error(service_number, cfg)
    if config_error:
        return {**_unavailable_balance(config_error), "updated_at": time.time()}

    api_url_raw = str(cfg.get("api_url") or "").strip()
    api_key = _normalize_api_key(cfg.get("api_key"))
    request_json = api_json_fn or _panel_api_json

    try:
        api_url = normalize_api_url(api_url_raw)
        response, payload, response_body, invalid_json = request_json(
            api_url,
            {"key": api_key, "action": "balance"},
            timeout=timeout,
        )
    except requests.exceptions.RequestException as ex:
        reason = "не удалось связаться с панелью"
        if isinstance(ex, requests.exceptions.Timeout):
            reason = "панель не ответила вовремя"
        elif isinstance(ex, requests.exceptions.SSLError):
            reason = "ошибка TLS при подключении к панели"
        elif isinstance(ex, requests.exceptions.TooManyRedirects):
            reason = "слишком много перенаправлений"
        trace = _format_panel_http_trace(ex.response)
        detail = f"{type(ex).__name__}: {_sanitize_secret_text(ex, api_key)}"
        response_body = ex.response.text if ex.response is not None else None
    except ValueError as ex:
        reason = "URL панели не прошёл проверку"
        trace = ""
        detail = _sanitize_secret_text(ex, api_key)
        response_body = None
    else:
        trace = _format_panel_http_trace(response)
        reason, detail = _balance_response_error(response, payload, invalid_json)
        if not reason:
            try:
                balance_value = parse_panel_balance_value(payload.get("balance"))
            except ValueError:
                reason, detail = "панель вернула некорректную сумму баланса", "invalid_balance"
            else:
                currency = str(payload.get("currency") or "RUB").upper().strip() or "RUB"
                return {
                    "ok": True,
                    "status_emoji": "✅",
                    "balance_text": f"{balance_value:.2f} {format_currency_symbol(currency)}".strip(),
                    "balance_value": balance_value,
                    "currency": currency,
                    "updated_at": time.time(),
                }

    if trace:
        reason = f"{reason} ({trace})"
    warning = f"{rt.LOGGER_PREFIX} Не удалось получить баланс для сервиса #{service_number}: {reason} [{detail}]"
    if response_body is not None:
        warning += f", body={_format_balance_body_for_log(response_body, api_key)}"
    rt.logger.warning(warning)
    return {**_unavailable_balance(reason), "updated_at": time.time()}


def _cache_services_dict_locked(ui: Optional[rt.UiCache] = None) -> Dict[str, Dict[str, Any]]:
    target_ui = ui if ui is not None else rt.UI
    services = target_ui.panel_balance_cache.get("services")
    if not isinstance(services, dict):
        services = {}
        target_ui.panel_balance_cache["services"] = services
    return services


def _cache_inflight_dict_locked(ui: Optional[rt.UiCache] = None) -> Dict[str, Dict[str, Any]]:
    target_ui = ui if ui is not None else rt.UI
    inflight = target_ui.panel_balance_cache.get("inflight")
    if not isinstance(inflight, dict):
        inflight = {}
        target_ui.panel_balance_cache["inflight"] = inflight
    return inflight


def invalidate_panel_balance_cache(
    service_number: Optional[int] = None,
    *,
    ui: Optional[rt.UiCache] = None,
) -> None:
    """Invalidate cached panel balances and advance cache generation to drop stale async writes."""
    target_ui = ui if ui is not None else rt.UI
    if service_number is None:
        rt.invalidate_panel_balance_cache(ui=target_ui)
        return
    with target_ui.panel_balance_cache_lock:
        cache = target_ui.panel_balance_cache
        cache["generation"] = int(cache.get("generation") or 0) + 1
        cache["timestamp"] = 0.0
        _cache_inflight_dict_locked(target_ui).clear()
        services_map = _cache_services_dict_locked(target_ui)
        services_map.pop(str(service_number), None)
        cache["text"] = "недоступно" if not services_map else compute_total_balance_text(
            None, services_map
        )


def compute_total_balance_text(
    services_cfg: Optional[Dict[str, Any]],
    cached_services: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """Compute human-readable combined balance summary across services from cached payloads."""
    source_services = cached_services if cached_services is not None else {}
    target_keys = list((services_cfg or {}).keys()) if services_cfg is not None else list(source_services.keys())
    if not target_keys:
        return "недоступно"

    totals_by_currency: Dict[str, float] = {}
    failed_or_missing = 0

    for srv_key in target_keys:
        payload = source_services.get(str(srv_key))
        if not isinstance(payload, dict) or not payload.get("ok"):
            failed_or_missing += 1
            continue
        currency_value = str(payload.get("currency") or "RUB").upper().strip() or "RUB"
        totals_by_currency[currency_value] = (
            totals_by_currency.get(currency_value, 0.0) + float(payload.get("balance_value") or 0.0)
        )

    if not totals_by_currency:
        return "недоступно"
    if len(totals_by_currency) > 1:
        return "mixed currencies"
    if failed_or_missing > 0:
        return "частично недоступно"
    currency_value, total_value = next(iter(totals_by_currency.items()))
    return f"{float(total_value):.2f} {format_currency_symbol(currency_value)}".strip()


def get_cached_service_balance(
    service_number: int,
    service_cfg: Optional[Dict[str, Any]] = None,
    *,
    ui: Optional[rt.UiCache] = None,
) -> Dict[str, Any]:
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


def get_cached_total_balance_text(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    ui: Optional[rt.UiCache] = None,
) -> str:
    """Return the cached aggregate panel balance string in 0 ms without network I/O."""
    target_ui = ui if ui is not None else rt.UI
    services_cfg = (cfg or {}).get("services") if isinstance(cfg, dict) else None
    with target_ui.panel_balance_cache_lock:
        if services_cfg is not None and not services_cfg:
            return "недоступно"
        services_map = _cache_services_dict_locked(target_ui)
        if services_cfg is not None and services_map:
            return compute_total_balance_text(services_cfg, services_map)
        return str(target_ui.panel_balance_cache.get("text") or "недоступно")


def is_panel_balance_cache_stale(
    *,
    service_number: Optional[int] = None,
    max_age_seconds: int = PANEL_BALANCE_CACHE_TTL_SECONDS,
    now_ts: Optional[float] = None,
    ui: Optional[rt.UiCache] = None,
) -> bool:
    """Return True when target panel balance cache entry is missing or older than TTL."""
    target_ui = ui if ui is not None else rt.UI
    now_val = float(now_ts if now_ts is not None else time.time())
    ttl = max(0, int(max_age_seconds))
    with target_ui.panel_balance_cache_lock:
        if service_number is None:
            ts = float(target_ui.panel_balance_cache.get("timestamp") or 0.0)
            return ts <= 0.0 or (now_val - ts) >= ttl
        entry = _cache_services_dict_locked(target_ui).get(str(service_number))
        if not isinstance(entry, dict):
            return True
        ts = float(entry.get("updated_at") or 0.0)
        return ts <= 0.0 or (now_val - ts) >= ttl


def _collect_service_targets(
    services_cfg: Dict[str, Any],
    service_number: Optional[int] = None,
) -> List[Tuple[str, int, Dict[str, Any]]]:
    targets: List[Tuple[str, int, Dict[str, Any]]] = []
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


def refresh_panel_balances_sync(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    timeout: int = 6,
    service_number: Optional[int] = None,
    force: bool = True,
    max_age_seconds: int = PANEL_BALANCE_CACHE_TTL_SECONDS,
    api_json_fn: Optional[Callable[..., Any]] = None,
    ui: Optional[rt.UiCache] = None,
) -> Tuple[bool, str]:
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

    results: Dict[str, Dict[str, Any]] = {}
    if len(targets) == 1:
        srv_key, srv_int, srv_cfg = targets[0]
        results[srv_key] = fetch_service_balance_payload(
            srv_int, srv_cfg, timeout=timeout, api_json_fn=api_json_fn
        )
    else:
        max_workers = min(8, len(targets))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                srv_key: pool.submit(
                    fetch_service_balance_payload,
                    srv_int,
                    srv_cfg,
                    timeout,
                    api_json_fn,
                )
                for srv_key, srv_int, srv_cfg in targets
            }
            for srv_key, future in futures.items():
                try:
                    results[srv_key] = future.result()
                except Exception as ex:
                    rt.logger.warning(f"{rt.LOGGER_PREFIX} Ошибка опроса баланса сервиса #{srv_key}: {ex}")
                    results[srv_key] = {
                        "ok": False,
                        "status_emoji": "❌",
                        "balance_text": "недоступно",
                        "balance_value": None,
                        "currency": None,
                        "updated_at": time.time(),
                    }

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


def schedule_panel_balances_refresh(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    force: bool = False,
    max_age_seconds: int = PANEL_BALANCE_CACHE_TTL_SECONDS,
    timeout: int = UI_BALANCE_TIMEOUT_SECONDS,
    service_number: Optional[int] = None,
    on_complete: Optional[Callable[[bool, str], Any]] = None,
    api_json_fn: Optional[Callable[..., Any]] = None,
    ui: Optional[rt.UiCache] = None,
    state: Optional[rt.AppState] = None,
) -> bool:
    """Start a deduplicated background balance poll when stale/forced and invoke callbacks on completion."""
    target_ui = ui if ui is not None else rt.UI
    target_state = state if state is not None else rt.STATE
    effective_cfg = cfg if isinstance(cfg, dict) else load_config()
    services_cfg = (effective_cfg.get("services") or {}) if isinstance(effective_cfg, dict) else {}
    if not services_cfg:
        return False

    inflight_key = "all" if service_number is None else f"srv:{int(service_number)}"
    with target_ui.panel_balance_cache_lock:
        if not force and not is_panel_balance_cache_stale(
            service_number=service_number,
            max_age_seconds=max_age_seconds,
            ui=target_ui,
        ):
            return False

        inflight = _cache_inflight_dict_locked(target_ui)
        existing = inflight.get(inflight_key)
        if existing is None and service_number is not None and not force:
            existing = inflight.get("all")
        if existing is not None:
            if on_complete is not None:
                existing.setdefault("callbacks", []).append(on_complete)
            return False

        callbacks: List[Callable[[bool, str], Any]] = []
        if on_complete is not None:
            callbacks.append(on_complete)
        inflight_entry = {"started_at": time.time(), "callbacks": callbacks}
        inflight[inflight_key] = inflight_entry

    def _worker() -> None:
        updated = False
        total_text = "недоступно"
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
            rt.logger.warning(f"{rt.LOGGER_PREFIX} Фоновое обновление балансов завершилось ошибкой: {ex}")
        finally:
            with target_ui.panel_balance_cache_lock:
                inflight_map = _cache_inflight_dict_locked(target_ui)
                if inflight_map.get(inflight_key) is inflight_entry:
                    entry = inflight_map.pop(inflight_key, None)
                else:
                    entry = inflight_entry
                pending_callbacks = list((entry or {}).get("callbacks") or [])

        for callback in pending_callbacks:
            try:
                callback(updated, total_text)
            except Exception as ex:
                rt.logger.debug(f"{rt.LOGGER_PREFIX} Ошибка callback после обновления баланса: {ex}")

    thread = threading.Thread(target=_worker, name=f"autosmm-balance-{inflight_key}", daemon=True)
    rt.register_background_thread(thread, state=target_state)
    thread.start()
    return True


def schedule_single_panel_balance_refresh(
    service_number: int,
    cfg: Optional[Dict[str, Any]] = None,
) -> bool:
    """Trigger a non-blocking balance refresh for one service after order placement."""
    return schedule_panel_balances_refresh(
        cfg=cfg,
        force=True,
        timeout=6,
        service_number=int(service_number),
    )
