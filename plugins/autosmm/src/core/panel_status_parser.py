"""Interpret single and batch order status responses from SMM panels."""

from __future__ import annotations

from typing import Any

from ..models import safe_int as _safe_int
from .panel_errors import map_panel_status_from_text, stringify_for_matching


def extract_order_id_from_obj(obj: Any) -> int | None:
    if isinstance(obj, dict):
        for key in ("order", "id", "order_id"):
            raw = obj.get(key)
            if isinstance(raw, bool):
                continue
            order_id = _safe_int(raw)
            if order_id is not None and order_id > 0:
                return order_id
    return None


def normalize_runtime_status(status_value: Any) -> str:
    haystack = str(status_value or "").strip().lower()
    if not haystack:
        return "unknown"
    if "partial" in haystack:
        return "partial"
    if "completed" in haystack:
        return "completed"
    if "canceled" in haystack or "cancelled" in haystack or "refunded" in haystack:
        return "canceled"
    if "failed" in haystack or haystack == "fail" or " error" in f" {haystack}" or haystack.startswith("error"):
        return "fail"
    if haystack in ("pending", "awaiting") or "in progress" in haystack or "processing" in haystack:
        return "pending"
    return "unknown"


def is_incorrect_order_id_text(value: Any) -> bool:
    haystack = str(value or "").strip().lower()
    if not haystack:
        return False
    return any(token in haystack for token in [
        "incorrect order id",
        "order id is incorrect",
        "order not found",
        "заказ не найден",
        "неверный id заказа",
        "не найден заказ",
    ])


_PANEL_KNOWN_ERROR_CODES = (
    "rate_limited",
    "unsupported_action",
    "service_inactive",
    "insufficient_funds",
    "user_inactive",
)

_TRANSIENT_ENTRY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("timeout", ("timeout", "timed out")),
    ("network_error", ("network_error", "connection", "temporarily unavailable")),
    ("http_error", ("http_error", "bad gateway", "service unavailable", "gateway timeout")),
    ("invalid_json", ("invalid_json",)),
)


def _classify_transient_entry_error(entry: dict[str, Any]) -> str | None:
    if entry.get("status") is not None or entry.get("error") is None:
        return None
    err_haystack = stringify_for_matching(entry.get("error")).strip().lower()
    for error_code, tokens in _TRANSIENT_ENTRY_RULES:
        if any(tok in err_haystack for tok in tokens):
            return error_code
    return None


def build_status_result_from_entry(entry: Any) -> dict[str, Any]:
    """Normalize a single panel status response entry into a canonical status result dict."""
    if isinstance(entry, dict):
        transient = _classify_transient_entry_error(entry)
        if transient is not None:
            text_ = stringify_for_matching(entry).strip()
            return {"ok": False, "error": transient, "detail": text_ or transient, "raw": entry}
        status_value = entry.get("status")
        if status_value is not None and not entry.get("error"):
            norm_status = normalize_runtime_status(status_value)
            if norm_status != "unknown":
                raw_charge = entry.get("charge")
                return {
                    "ok": True,
                    "status": norm_status,
                    "charge": None if raw_charge in (None, "") else raw_charge,
                    "currency": entry.get("currency"),
                    "remains": entry.get("remains"),
                    "start_count": entry.get("start_count"),
                    "raw": entry,
                }

    text_ = stringify_for_matching(entry).strip()
    if is_incorrect_order_id_text(text_):
        return {"ok": False, "error": "incorrect_order_id", "detail": text_ or "Incorrect order ID", "raw": entry}

    mapped_error = map_panel_status_from_text(text_)
    if mapped_error in _PANEL_KNOWN_ERROR_CODES:
        return {"ok": False, "error": mapped_error, "detail": text_ or mapped_error, "raw": entry}

    if isinstance(entry, str):
        norm_status = normalize_runtime_status(entry)
        if norm_status != "unknown":
            return {"ok": True, "status": norm_status, "charge": None, "currency": None, "raw": entry}

    return {"ok": False, "error": "unknown", "detail": text_ or "Не удалось подтвердить состояние заказа.", "raw": entry}


def _collect_entries_by_order_id(items: Any, expected_ids: set[str]) -> dict[str, Any]:
    mapped: dict[str, Any] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        order_id = extract_order_id_from_obj(item)
        if order_id is not None and str(order_id) in expected_ids:
            mapped[str(order_id)] = item
    return mapped


def extract_batch_status_entries(payload: Any, order_ids: list[int]) -> dict[str, Any]:
    """Index a batch status response by expected panel order IDs."""
    expected_ids = {str(order_id) for order_id in order_ids}
    if isinstance(payload, dict):
        nested = payload.get("orders")
        target = nested if isinstance(nested, dict) else payload
        direct = {str(k): v for k, v in target.items() if str(k) in expected_ids}
        return direct or _collect_entries_by_order_id(target.values(), expected_ids)
    if isinstance(payload, list):
        return _collect_entries_by_order_id(payload, expected_ids)
    return {}
