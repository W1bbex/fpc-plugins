from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from cardinal import Cardinal

from .. import runtime as rt
from ..storage.storage import (
    STATE_LOCK,
    load_autosmm_state,
    load_config,
    save_autosmm_state,
    update_state_fields,
)
from .tg_delivery import send_tg_notification

# Disable telemetry with one flag: set TELEMETRY_ENABLED = False
# (in this file before running build.py, or directly inside AutoSMM.py).
# This does not affect plugin functionality.
TELEMETRY_ENABLED = True
TELEMETRY_URL = "https://api.w1bbex.ru/v1/autosmm/telemetry"
TELEMETRY_PING_INTERVAL_SECONDS = 86400
TELEMETRY_TIMEOUT_SECONDS = 5
TELEMETRY_GUEST_DAYS = 7
TELEMETRY_SECURITY_URL = "https://teletype.in/@w1bbex/AutoSMM-Security"
AUTOSMM_V008_NO_TELEMETRY_URL = "https://t.me/w1bbexplugins/25"

_GUEST_WARN_LOCK = threading.Lock()

def _normalize_funpay_username(value: Any) -> str:
    return str(value or "").strip().lower()

def _normalize_funpay_id(value: Any) -> str:
    return str(value or "").strip()

def _looks_like_funpay_user_id(value: Any) -> bool:
    raw = _normalize_funpay_id(value)
    return raw.isdigit() and 3 <= len(raw) <= 20

def _looks_like_funpay_username(value: Any) -> bool:
    raw = str(value or "").strip()
    if not raw:
        return False
    if len(raw) > 64:
        return False
    if raw.startswith(("<", "{")):
        return False
    return True

def _safe_get_identity_field(obj: Any, field_name: str) -> Any:
    if obj is None:
        return None
    try:
        if isinstance(obj, dict):
            return obj.get(field_name)
        value = getattr(obj, field_name, None)
        if callable(value):
            return None
        return value
    except Exception as exc:
        rt.logger.debug(f"Failed to read identity field '{field_name}': {exc}")
        return None

def _extract_identity_pair_from_obj(obj: Any, source_name: str) -> dict[str, str] | None:
    """Extract a seller FunPay identity only when username and user_id come from the same object."""
    if obj is None:
        return None

    username_value = None
    for field_name in ("username", "user_name", "login", "name"):
        candidate = _safe_get_identity_field(obj, field_name)
        if _looks_like_funpay_username(candidate):
            username_value = candidate
            break

    user_id_value = None
    for field_name in ("user_id", "account_id", "id"):
        candidate = _safe_get_identity_field(obj, field_name)
        if _looks_like_funpay_user_id(candidate):
            user_id_value = candidate
            break

    if not _looks_like_funpay_username(username_value) or not _looks_like_funpay_user_id(user_id_value):
        return None

    return {
        "source": str(source_name or "unknown"),
        "username": _normalize_funpay_username(username_value),
        "user_id": _normalize_funpay_id(user_id_value),
    }

def build_anonymous_install_id(funpay_username: str, funpay_id: str) -> str:
    username = _normalize_funpay_username(funpay_username)
    user_id = _normalize_funpay_id(funpay_id)

    if not username or not user_id:
        raise ValueError("FunPay username and FunPay ID are required for AutoSMM telemetry id")

    raw = f"autosmm:v1:{username}:{user_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

def _looks_like_anonymous_install_id(value: Any) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{16}", str(value or "").strip().lower()))

def _parse_autosmm_dt(value: Any) -> datetime | None:
    raw_value = str(value or "").strip()
    if not raw_value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(raw_value, fmt)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(raw_value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


def _telemetry_get_funpay_identity(c: Cardinal | None = None, *, fallback: Any) -> tuple[str, str, str]:
    """Return stable seller FunPay identity as (username, user_id, source)."""
    account = getattr(c or fallback, "account", None)
    if account is None:
        return ("", "", "unavailable")
    pair = _extract_identity_pair_from_obj(account, "account")
    if pair:
        return (pair["username"], pair["user_id"], pair["source"])
    return ("", "", "unavailable")


def _set_telemetry_state_fields(**updates: Any) -> None:
    """Atomically apply state field updates in kv_state."""
    update_state_fields(**updates)


def get_telemetry_consent_state() -> bool | None:
    state = load_autosmm_state()
    if "telemetry_consent" not in state:
        return None
    return bool(state.get("telemetry_consent"))


def set_telemetry_consent(value: bool) -> None:
    _set_telemetry_state_fields(telemetry_consent=bool(value))


def telemetry_consent_accepted() -> bool:
    return get_telemetry_consent_state() is True


def telemetry_guest_used() -> bool:
    state = load_autosmm_state()
    return state.get("telemetry_guest_used") is True


def get_telemetry_guest_remaining_seconds(
    state: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> float | None:
    if state is None:
        state = load_autosmm_state()
    guest_until = _parse_autosmm_dt(state.get("telemetry_guest_until"))
    if not guest_until:
        return None
    ref_dt = now_dt.astimezone().replace(tzinfo=None) if now_dt is not None and now_dt.tzinfo is not None else (now_dt or datetime.now())
    return (guest_until - ref_dt).total_seconds()


def format_telemetry_guest_remaining(remaining_seconds: float) -> str:
    total_minutes = max(1, int(remaining_seconds // 60))
    days, rem_minutes = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem_minutes, 60)
    if days > 0:
        return f"{days}д {hours}ч" if hours else f"{days}д"
    if hours > 0:
        return f"{hours}ч {minutes}мин" if minutes else f"{hours}ч"
    return f"{minutes}мин"


def remember_telemetry_chat_id(chat_id: int | None) -> None:
    if chat_id is None:
        return
    try:
        normalized_chat_id = int(chat_id)
    except (TypeError, ValueError):
        return
    with STATE_LOCK:
        state = load_autosmm_state()
        if state.get("telemetry_guest_chat_id") == normalized_chat_id:
            return
        state["telemetry_guest_chat_id"] = normalized_chat_id
        save_autosmm_state(state)


def telemetry_guest_active() -> bool:
    remaining = get_telemetry_guest_remaining_seconds()
    return bool(remaining is not None and remaining > 0)


def telemetry_gate_allows_menu() -> bool:
    if not TELEMETRY_ENABLED:
        return True
    return telemetry_consent_accepted() or telemetry_guest_active()


def activate_telemetry_guest_7d(
    chat_id: int | None = None,
    now_dt: datetime | None = None,
) -> bool:
    with STATE_LOCK:
        state = load_autosmm_state()
        if state.get("telemetry_consent") is True:
            return True
        if state.get("telemetry_guest_used") is True:
            return False
        started_dt = now_dt or datetime.now()
        state["telemetry_guest_used"] = True
        state["telemetry_guest_started_at"] = started_dt.isoformat(timespec="seconds")
        state["telemetry_guest_until"] = (
            started_dt + timedelta(days=TELEMETRY_GUEST_DAYS)
        ).isoformat(timespec="seconds")
        state["telemetry_guest_warn_48h_sent_at"] = None
        state["telemetry_guest_warn_12h_sent_at"] = None
        if chat_id is not None:
            try:
                state["telemetry_guest_chat_id"] = int(chat_id)
            except (TypeError, ValueError):
                rt.logger.debug("Skipping invalid telemetry guest chat_id=%r", chat_id)
        save_autosmm_state(state)
        return True


def _resolve_telemetry_warning_chat_id(
    c: Cardinal | None,
    state: dict[str, Any],
    *,
    app_state: rt.AppState | None = None,
) -> int | None:
    target_app_state = app_state if app_state is not None else rt.STATE
    candidates: list[Any] = [state.get("telemetry_guest_chat_id")]
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    if isinstance(cfg, dict):
        candidates.append(cfg.get("notification_chat_id"))
    telegram_obj = getattr(c or target_app_state.cardinal_instance, "telegram", None)
    auth_users = getattr(telegram_obj, "authorized_users", None)
    if isinstance(auth_users, dict):
        candidates.extend(auth_users.keys())
    for raw_id in candidates:
        if raw_id in (None, ""):
            continue
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            continue
    return None


def _build_telemetry_guest_warning_text(tier: str, remaining_seconds: float) -> str:
    remaining_label = format_telemetry_guest_remaining(remaining_seconds)
    header = (
        "🚨 <b>Гостевой режим AutoSMM заканчивается менее чем через 12 часов</b>"
        if tier == "12h"
        else "⏳ <b>Напоминание о гостевом режиме AutoSMM</b>"
    )
    return (
        f"{header}\n\n"
        f"До окончания {TELEMETRY_GUEST_DAYS}-дневного гостевого режима осталось: <b>{remaining_label}</b>.\n\n"
        f"После завершения меню настроек <code>/autosmm</code> попросит принять минимальную "
        f"техническую статистику (или перейти на AutoSMM v0.0.8)."
    )


def _select_guest_warning_tier(state: Mapping[str, Any], remaining: float) -> str | None:
    if remaining <= 12 * 3600 and not state.get("telemetry_guest_warn_12h_sent_at"):
        return "12h"
    if 12 * 3600 < remaining <= 48 * 3600 and not state.get("telemetry_guest_warn_48h_sent_at"):
        return "48h"
    return None


def _record_guest_warning_sent(tier: str, ref_dt: datetime) -> None:
    sent_at = ref_dt.isoformat(timespec="seconds")
    with STATE_LOCK:
        latest_state = load_autosmm_state()
        if not latest_state.get("telemetry_guest_warn_48h_sent_at"):
            latest_state["telemetry_guest_warn_48h_sent_at"] = sent_at
        if tier == "12h":
            latest_state["telemetry_guest_warn_12h_sent_at"] = sent_at
        save_autosmm_state(latest_state)


def maybe_notify_telemetry_guest_expiring(
    c: Cardinal | None = None,
    now_dt: datetime | None = None,
    *,
    warning_markup_fn: Callable[[], Any] | None = None,
) -> str | None:
    """Notify admin once at <=48h and <=12h before the 7-day telemetry guest window expires."""
    if not TELEMETRY_ENABLED or not _GUEST_WARN_LOCK.acquire(blocking=False):
        return None
    try:
        ref_dt = now_dt or datetime.now()
        with STATE_LOCK:
            state = load_autosmm_state()
            if state.get("telemetry_consent") is True or state.get("telemetry_guest_used") is not True:
                return None
            remaining = get_telemetry_guest_remaining_seconds(state, now_dt=ref_dt)
            if remaining is None or remaining <= 0:
                return None
            tier = _select_guest_warning_tier(state, remaining)
            if not tier:
                return None
            state_snapshot = dict(state)

        target_chat_id = _resolve_telemetry_warning_chat_id(c, state_snapshot)
        if target_chat_id is None:
            return None
        markup = warning_markup_fn() if warning_markup_fn is not None else None
        if not send_tg_notification(
            target_chat_id,
            _build_telemetry_guest_warning_text(tier, remaining),
            reply_markup=markup,
            parse_mode="HTML",
            disable_web_page_preview=True,
            cardinal=c,
        ):
            rt.logger.warning(f"TELEMETRY GUEST WARNING ({tier}) FAILED")
            return None
        _record_guest_warning_sent(tier, ref_dt)
        return tier
    finally:
        _GUEST_WARN_LOCK.release()


def _get_funpay_identity(
    c: Cardinal | None = None,
    *,
    state: rt.AppState | None = None,
) -> tuple[str, str, str]:
    target_state = state if state is not None else rt.STATE
    return _telemetry_get_funpay_identity(c, fallback=target_state.cardinal_instance)


def get_anonymous_install_id(c: Cardinal | None = None) -> str:
    with STATE_LOCK:
        state = load_autosmm_state()
        cached_hash = str(state.get("telemetry_identity_hash") or "").strip().lower()
    if cached_hash and not _looks_like_anonymous_install_id(cached_hash):
        cached_hash = ""
    if cached_hash:
        return cached_hash

    # Resolve identity outside STATE_LOCK in case account inspection touches network/API state.
    username, user_id, source = _get_funpay_identity(c)
    new_hash = build_anonymous_install_id(username, user_id)

    _set_telemetry_state_fields(
        telemetry_identity_hash=new_hash,
        telemetry_identity_source=source,
    )
    return new_hash


def _build_telemetry_payload(c: Cardinal | None = None) -> dict[str, str]:
    return {
        "plugin_name": rt.NAME,
        "version": rt.VERSION,
        "anonymous_install_id": get_anonymous_install_id(c),
    }


def _send_telemetry_ping_background(
    c: Cardinal | None = None,
    *,
    state: rt.AppState | None = None,
) -> None:
    if not TELEMETRY_ENABLED:
        return
    target_state = state if state is not None else rt.STATE
    try:
        payload = _build_telemetry_payload(c or target_state.cardinal_instance)
    except ValueError:
        _set_telemetry_state_fields(telemetry_last_ping_error="cannot resolve FunPay username/id")
        rt.logger.warning("TELEMETRY ID FAILED: cannot resolve FunPay username/id")
        return

    if not telemetry_consent_accepted():
        return
    try:
        resp = requests.post(TELEMETRY_URL, json=payload, timeout=TELEMETRY_TIMEOUT_SECONDS)
        raise_for_status = getattr(resp, "raise_for_status", None)
        if callable(raise_for_status):
            raise_for_status()
        status_code = getattr(resp, "status_code", 200)
        if isinstance(status_code, int) and status_code >= 400:
            raise requests.HTTPError(f"HTTP {status_code}", response=resp)
        resp_json = None
        json_fn = getattr(resp, "json", None)
        if callable(json_fn):
            try:
                resp_json = json_fn()
            except ValueError:
                resp_json = None
        if isinstance(resp_json, dict) and resp_json.get("ok") is False:
            raise RuntimeError(str(resp_json.get("error") or "telemetry server rejected ping"))
        _set_telemetry_state_fields(
            telemetry_last_ping_ok_at=rt.now_str(),
            telemetry_last_ping_error=None,
        )
    except Exception as ex:
        _set_telemetry_state_fields(telemetry_last_ping_error=str(ex)[:300])
        rt.logger.warning(f"TELEMETRY PING FAILED: {ex}")


def maybe_send_telemetry_ping(
    c: Cardinal | None = None,
    force: bool = False,
    *,
    app_state: rt.AppState | None = None,
) -> None:
    if not TELEMETRY_ENABLED:
        return
    target_app_state = app_state if app_state is not None else rt.STATE
    with STATE_LOCK:
        state = load_autosmm_state()
        if state.get("telemetry_consent") is not True:
            return
        if not force:
            last_attempt = _parse_autosmm_dt(state.get("telemetry_last_ping_attempt_at"))
            if last_attempt and (datetime.now() - last_attempt).total_seconds() < TELEMETRY_PING_INTERVAL_SECONDS:
                return
        state["telemetry_last_ping_attempt_at"] = rt.now_str()
        save_autosmm_state(state)

    try:
        t = threading.Thread(
            target=_send_telemetry_ping_background,
            args=(c or target_app_state.cardinal_instance,),
            daemon=True,
        )
        rt.register_background_thread(t, state=target_app_state)
        t.start()
    except Exception as ex:
        _set_telemetry_state_fields(telemetry_last_ping_error=str(ex)[:300])
        rt.logger.warning(f"TELEMETRY THREAD FAILED: {ex}")
