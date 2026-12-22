"""Lot resolution and buyer flow state machine engine for AutoSMM."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from .. import runtime as rt
from ..models import (
    BuyerFlowState,
    LotMatchResult,
)
from ..models import (
    is_order_refundedish as _is_order_refundedish,
)
from ..models import (
    resolve_panel_order_id as _get_panel_order_id,
)
from ..models import (
    safe_int as _safe_int,
)
from ..storage.storage import CONFIG_LOCK

logger = logging.getLogger("FPC.autosmm")

BUYER_STATE_WAITING_LINK = BuyerFlowState.WAITING_LINK.value
BUYER_STATE_LINK_PAUSED = BuyerFlowState.LINK_PAUSED.value
BUYER_STATE_WAITING_CONFIRM = BuyerFlowState.WAITING_CONFIRM.value
BUYER_STATE_PANEL_CREATED = BuyerFlowState.PANEL_CREATED.value
BUYER_STATE_COMPLETED = BuyerFlowState.COMPLETED.value
BUYER_STATE_FAILED = BuyerFlowState.FAILED.value
BUYER_STATE_REFUNDED = BuyerFlowState.REFUNDED.value

_BUYER_EXPLICIT_STATES = {item.value for item in BuyerFlowState}


def _snapshot_lot_mapping(mapping: Any) -> dict[str, Any]:
    if not isinstance(mapping, Mapping):
        return {}
    with CONFIG_LOCK:
        return {
            str(key): dict(val) if isinstance(val, Mapping) else val
            for key, val in list(mapping.items())
        }


def _engine_find_lot_matches_by_description(description: Any, *, mapping: Any) -> list[tuple[str, dict[str, Any]]]:
    description_text = str(description or "")
    matches: list[tuple[str, dict[str, Any]]] = []
    for lot_key, lot_data in _snapshot_lot_mapping(mapping).items():
        if not isinstance(lot_data, dict):
            continue
        lot_name = str(lot_data.get("name") or "").strip()
        if not lot_name:
            continue
        try:
            if re.search(re.escape(lot_name), description_text, re.IGNORECASE):
                matches.append((str(lot_key), lot_data))
        except re.error as exc:
            logger.debug(f"Regex error matching lot {lot_key}: {exc}")
    return matches


def _engine_resolve_lot_by_description(description: str, order_amount: int, *, mapping: Any) -> dict[str, Any]:
    matches = _engine_find_lot_matches_by_description(description, mapping=mapping)
    if not matches:
        logger.warning("LOT MATCH FAILED: no matches for description=%r", str(description or "")[:300])
        return LotMatchResult(ok=False, error="no_match", matches=[]).to_dict()
    if len(matches) > 1:
        safe_matches = [
            {
                "lot_key": lot_key,
                "name": lot_data.get("name"),
                "service_id": lot_data.get("service_id"),
                "quantity": lot_data.get("quantity"),
                "service_number": lot_data.get("service_number", 1),
            }
            for lot_key, lot_data in matches
        ]
        logger.warning("LOT MATCH AMBIGUOUS: found %s matches for description=%r", len(matches), str(description or "")[:300])
        return LotMatchResult(ok=False, error="ambiguous_match", matches=safe_matches).to_dict()

    lot_key, lot_data = matches[0]
    base_q = _safe_int(lot_data.get("quantity")) or 0
    amount = _safe_int(order_amount)
    if amount is None:
        amount = 1
    real_q = base_q * amount
    return LotMatchResult(
        ok=True,
        service_id=lot_data.get("service_id"),
        real_amount=real_q,
        service_number=lot_data.get("service_number", 1),
        lot_key=lot_key,
        lot_title=lot_data.get("name") or str(description or ""),
    ).to_dict()


def is_lot_match_no_match(result: dict[str, Any]) -> bool:
    return not bool(result.get("ok")) and str(result.get("error") or "") == "no_match"


def is_lot_match_ambiguous(result: dict[str, Any]) -> bool:
    return not bool(result.get("ok")) and str(result.get("error") or "") == "ambiguous_match"


def _lot_matches_primary(lot_info: Mapping[str, Any], service_id: Any, service_number: Any) -> bool:
    return (
        str(lot_info.get("service_id")) == str(service_id)
        and str(lot_info.get("service_number", 1)) == str(service_number)
    )


def _lot_matches_name(lot_info: Mapping[str, Any], lot_title: str | None) -> bool:
    return bool(lot_title) and str(lot_info.get("name") or "") == str(lot_title)


def _match_lot_by_key(
    lot_map: Mapping[str, Any],
    lot_key: str,
    lot_title: str | None,
    service_id: Any,
    service_number: Any,
) -> dict[str, Any] | None:
    candidate = lot_map.get(str(lot_key))
    if not isinstance(candidate, dict):
        return None
    title_ok = not lot_title or _lot_matches_name(candidate, lot_title)
    service_ok = service_id in (None, "") or _lot_matches_primary(candidate, service_id, service_number)
    return candidate if (title_ok and service_ok) else None


def find_lot_data_for_order(
    cfg: dict[str, Any],
    service_id: Any,
    service_number: Any,
    lot_title: str | None = None,
    lot_key: str | None = None,
) -> dict[str, Any] | None:
    """Resolve the lot configuration matching an order by key, title, or unique service pair."""
    lot_map = cfg.get("lot_mapping", {})
    if not isinstance(lot_map, dict):
        return None

    if lot_key not in (None, ""):
        by_key = _match_lot_by_key(lot_map, str(lot_key), lot_title, service_id, service_number)
        if by_key is not None:
            return by_key

    valid_entries = [lot_info for lot_info in lot_map.values() if isinstance(lot_info, dict)]
    if lot_title not in (None, ""):
        name_primary = [
            info for info in valid_entries
            if _lot_matches_name(info, lot_title) and _lot_matches_primary(info, service_id, service_number)
        ]
        if name_primary:
            return name_primary[0]
        name_only = [info for info in valid_entries if _lot_matches_name(info, lot_title)]
        return name_only[0] if len(name_only) == 1 else None

    if lot_key not in (None, ""):
        return None
    primary_matches = [info for info in valid_entries if _lot_matches_primary(info, service_id, service_number)]
    return primary_matches[0] if len(primary_matches) == 1 else None


def get_lot_fallback_targets(
    cfg: dict[str, Any],
    service_id: Any,
    service_number: Any,
    *,
    lot_key: str | None = None,
    lot_title: str | None = None,
) -> tuple[int | None, int | None]:
    lot_data = find_lot_data_for_order(
        cfg,
        service_id,
        service_number,
        lot_title=lot_title,
        lot_key=lot_key,
    )
    if not lot_data:
        return None, None
    return lot_data.get("fallback_service_id"), lot_data.get("fallback_service_number")


def detect_fallback_reason(primary_error: str, probe_state: str | None = None) -> str | None:
    primary_error = str(primary_error or "unknown")
    if primary_error in ("service_inactive", "insufficient_funds", "user_inactive"):
        return primary_error
    if primary_error == "validation_error":
        return "validation_error"
    if primary_error == "unsupported_action":
        return "unsupported_action"
    return probe_state or primary_error


def has_panel_order(order_record: dict[str, Any] | None) -> bool:
    return _get_panel_order_id(order_record) is not None


def state_from_step(step_value: Any) -> str:
    step = str(step_value or "").strip().lower()
    if step == "await_confirm":
        return BUYER_STATE_WAITING_CONFIRM
    if step in ("paused", "link_paused"):
        return BUYER_STATE_LINK_PAUSED
    return BUYER_STATE_WAITING_LINK


def step_from_state(state_value: Any) -> str:
    state = str(state_value or "").strip().lower()
    if state == BUYER_STATE_WAITING_CONFIRM:
        return "await_confirm"
    if state == BUYER_STATE_LINK_PAUSED:
        return "paused"
    return "await_link"


def get_buyer_flow_state(order_record: dict[str, Any] | None) -> str:
    if not isinstance(order_record, dict):
        return BUYER_STATE_WAITING_LINK
    if _is_order_refundedish(order_record):
        return BUYER_STATE_REFUNDED

    explicit_state = str(order_record.get("buyer_flow_state") or "").strip().lower()
    panel_status = str(order_record.get("status") or order_record.get("panel_status") or "").strip().lower()

    if has_panel_order(order_record):
        if panel_status == "completed":
            return BUYER_STATE_COMPLETED
        if panel_status in ("fail", "failed", "canceled", "cancelled", "partial", "unknown"):
            return BUYER_STATE_FAILED
        return BUYER_STATE_PANEL_CREATED

    if explicit_state in _BUYER_EXPLICIT_STATES:
        return explicit_state
    return state_from_step(order_record.get("step"))


def _find_lot_matches_by_description(
    description: Any,
    *,
    mapping: dict[str, Any] | None = None,
    state: rt.AppState | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    if mapping is not None:
        mapping_copy = dict(mapping)
    else:
        target_state = state if state is not None else rt.STATE
        with CONFIG_LOCK:
            mapping_copy = dict(target_state.lot_mapping)
    return _engine_find_lot_matches_by_description(description, mapping=mapping_copy)


def resolve_lot_by_description(
    description: str,
    order_amount: int,
    *,
    mapping: dict[str, Any] | None = None,
    state: rt.AppState | None = None,
) -> dict[str, Any]:
    if mapping is not None:
        mapping_copy = dict(mapping)
    else:
        target_state = state if state is not None else rt.STATE
        with CONFIG_LOCK:
            mapping_copy = dict(target_state.lot_mapping)
    return _engine_resolve_lot_by_description(description, order_amount, mapping=mapping_copy)

def get_fallback_block_spec(
    primary_error: Any,
    primary_detail: Any,
    service_number: Any,
    fallback_enabled: bool,
    existing_order: dict[str, Any] | None,
    fallback_service_id: Any,
    fallback_service_number: Any,
) -> tuple[str | None, str, str, bool] | None:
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
    primary_service_number = _safe_int(service_number)
    if primary_service_number is not None and fb_service_number == primary_service_number:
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
