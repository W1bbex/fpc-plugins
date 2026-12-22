"""Declarative SQLite column mapping, alias handling, and serialization for orders."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from typing import Any

from ..models import (
    extract_progress_values,
    get_effective_funpay_status,
    normalize_chat_id,
    normalize_funpay_status,
    optional_float,
    resolve_panel_order_id,
    safe_float,
    safe_int,
)
from .db import json_dumps_optional, json_loads_optional

_ORDER_COLUMNS: tuple[str, ...] = (
    "order_id",
    "chat_id",
    "buyer_id",
    "buyer_id_json",
    "buyer_username",
    "lot_title",
    "service_name",
    "service_id",
    "service_number",
    "panel_order_id",
    "status",
    "panel_status",
    "funpay_status",
    "buyer_flow_state",
    "customer_url",
    "saved_link",
    "quantity",
    "total_quantity",
    "done_quantity",
    "left_quantity",
    "progress_percent",
    "order_amount_json",
    "order_price_json",
    "summa",
    "spent",
    "spent_rub",
    "fx_rate_to_rub",
    "chistota",
    "currency",
    "fallback_used",
    "fallback_reason",
    "completed_notification_sent",
    "status_last_checked_at",
    "status_last_error",
    "incorrect_order_id_attempts",
    "status_stop_reason",
    "manual_check_alert_sent",
    "funpay_status_checked_at",
    "refund_detected_at",
    "refund_source",
    "panel_refund_cancel_attempted_at",
    "panel_refund_cancel_result",
    "last_prompt_ts",
    "created_at",
    "updated_at",
    "date",
    "extra_json",
)


def _build_upsert_order_sql(columns: tuple[str, ...]) -> str:
    col_list = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    updates = ",\n    ".join(f"{col} = excluded.{col}" for col in columns if col != "order_id")
    return f"INSERT INTO orders (\n    {col_list}\n) VALUES (\n    {placeholders}\n)\nON CONFLICT(order_id) DO UPDATE SET\n    {updates}"


UPSERT_ORDER_SQL = _build_upsert_order_sql(_ORDER_COLUMNS)

KNOWN_ORDER_KEYS = {
    "order_id",
    "chat_id",
    "buyer_id",
    "buyer_username",
    "lot_title",
    "service_name",
    "service_id",
    "service_number",
    "panel_order_id",
    "id_zakaz",
    "twiboost_id",
    "status",
    "panel_status",
    "funpay_status",
    "is_refunded",
    "buyer_flow_state",
    "customer_url",
    "saved_link",
    "quantity",
    "total_quantity",
    "done_quantity",
    "left_quantity",
    "progress_percent",
    "order_amount",
    "order_price",
    "summa",
    "spent",
    "spent_rub",
    "fx_rate_to_rub",
    "chistota",
    "currency",
    "fallback_used",
    "fallback_reason",
    "completed_notification_sent",
    "status_last_checked_at",
    "status_last_error",
    "incorrect_order_id_attempts",
    "status_stop_reason",
    "manual_check_alert_sent",
    "funpay_status_checked_at",
    "refund_detected_at",
    "refund_source",
    "panel_refund_cancel_attempted_at",
    "panel_refund_cancel_result",
    "last_prompt_ts",
    "created_at",
    "updated_at",
    "date",
    "date_str",
}

NULLABLE_TEXT_FIELDS = (
    "buyer_username",
    "lot_title",
    "service_name",
    "panel_status",
    "funpay_status",
    "buyer_flow_state",
    "customer_url",
    "saved_link",
    "fallback_reason",
    "status_last_checked_at",
    "status_last_error",
    "status_stop_reason",
    "funpay_status_checked_at",
    "refund_detected_at",
    "refund_source",
    "panel_refund_cancel_attempted_at",
    "panel_refund_cancel_result",
    "last_prompt_ts",
    "updated_at",
    "date",
)

_ROW_OPTIONAL_TEXT_KEYS = tuple(
    k for k in NULLABLE_TEXT_FIELDS if k not in ("customer_url", "fallback_reason", "date")
)

_PROGRESS_KEYS = ("total_quantity", "done_quantity", "left_quantity", "progress_percent")
_PANEL_ID_ALIASES = ("id_zakaz", "twiboost_id", "panel_order_id")


def normalize_fallback_pair(fallback_used: Any, fallback_reason: Any) -> tuple[int | None, str | None]:
    """Normalize `(fallback_used, fallback_reason)` into SQLite column values."""
    if fallback_used is True:
        reason = None if fallback_reason in (None, "") else str(fallback_reason)
        return 1, reason
    if fallback_reason not in (None, ""):
        return 0, str(fallback_reason)
    return None, None


def apply_fallback_fields(target: dict[str, Any], fallback_used: Any, fallback_reason: Any) -> None:
    """Synchronize `fallback_used` and `fallback_reason` keys on a mutable order dict."""
    if fallback_used is True:
        target["fallback_used"] = True
        if fallback_reason not in (None, ""):
            target["fallback_reason"] = fallback_reason
        else:
            target.pop("fallback_reason", None)
    elif fallback_reason not in (None, ""):
        target["fallback_used"] = False
        target["fallback_reason"] = fallback_reason
    else:
        target.pop("fallback_used", None)
        target.pop("fallback_reason", None)


def _apply_funpay_status_field(order: dict[str, Any], value: Any) -> None:
    existing_fp = normalize_funpay_status(order.get("funpay_status"))
    norm_status = normalize_funpay_status(value)
    if existing_fp == "refunded":
        return
    if existing_fp == "partially_refunded" and norm_status != "refunded":
        return
    if norm_status:
        order["funpay_status"] = norm_status
    elif value is None:
        order.pop("funpay_status", None)


def apply_partial_order_field(order: dict[str, Any], key: str, value: Any) -> None:
    """Apply a single partial field update onto an order dict while respecting aliases and nulls."""
    if key == "funpay_status":
        _apply_funpay_status_field(order, value)
        return
    if key in _PANEL_ID_ALIASES:
        oid_val = safe_int(value)
        if oid_val is None:
            order.pop("panel_order_id", None)
            order.pop("id_zakaz", None)
            order.pop("twiboost_id", None)
        else:
            order["panel_order_id"] = oid_val
            order["id_zakaz"] = oid_val
        return
    if key in ("date", "date_str"):
        if value in (None, ""):
            order.pop("date", None)
            order.pop("date_str", None)
        else:
            order["date"] = str(value)
            order["date_str"] = str(value)
        return
    if value is None or (key in NULLABLE_TEXT_FIELDS and value == ""):
        order.pop(key, None)
    else:
        order[key] = value


def apply_partial_order_fields(order: dict[str, Any], fields: Mapping[str, Any]) -> None:
    """Apply partial order field updates and normalized fallback flags onto an order dict."""
    for key, value in fields.items():
        if key not in ("fallback_used", "fallback_reason", "is_refunded"):
            apply_partial_order_field(order, key, value)
    if "fallback_used" in fields or "fallback_reason" in fields:
        fb_used = fields["fallback_used"] if "fallback_used" in fields else order.get("fallback_used")
        fb_reason = fields["fallback_reason"] if "fallback_reason" in fields else order.get("fallback_reason")
        apply_fallback_fields(order, fb_used, fb_reason)


def _decode_fallback_metadata(data: dict[str, Any], row: sqlite3.Row) -> None:
    if row["fallback_used"] is not None:
        data["fallback_used"] = bool(row["fallback_used"])
        if row["fallback_reason"] not in (None, ""):
            data["fallback_reason"] = row["fallback_reason"]
    elif row["fallback_reason"] not in (None, ""):
        data["fallback_used"] = False
        data["fallback_reason"] = row["fallback_reason"]


def _decode_order_row_metadata(data: dict[str, Any], row: sqlite3.Row) -> None:
    for key in _ROW_OPTIONAL_TEXT_KEYS:
        val = row[key]
        if val not in (None, ""):
            data[key] = val

    panel_order_id = row["panel_order_id"]
    panel_oid = int(panel_order_id) if panel_order_id is not None else None
    if panel_oid is not None:
        data["panel_order_id"] = panel_oid
    data["id_zakaz"] = panel_oid

    for key in _PROGRESS_KEYS:
        data[key] = int(row[key] or 0)

    for col, target in (("order_amount_json", "order_amount"), ("order_price_json", "order_price")):
        parsed = json_loads_optional(row[col], None)
        if parsed is not None:
            data[target] = parsed

    _decode_fallback_metadata(data, row)
    if row["date"] not in (None, ""):
        data["date"] = row["date"]
        data["date_str"] = row["date"]


def row_to_order_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Decode a SQLite orders row into the canonical legacy-compatible dict."""
    data: dict[str, Any] = {
        "order_id": str(row["order_id"]),
        "status": str(row["status"] or "pending"),
        "customer_url": str(row["customer_url"] or ""),
        "quantity": int(row["quantity"] or 0),
        "service_number": int(row["service_number"] if row["service_number"] is not None else 1),
        "summa": float(row["summa"] or 0.0),
        "spent": float(row["spent"] or 0.0),
        "chistota": float(row["chistota"] or 0.0),
        "currency": str(row["currency"] or "RUB"),
        "created_at": int(row["created_at"] or 0),
        "completed_notification_sent": bool(row["completed_notification_sent"]),
        "incorrect_order_id_attempts": int(row["incorrect_order_id_attempts"] or 0),
        "manual_check_alert_sent": bool(row["manual_check_alert_sent"]),
    }
    for float_col in ("spent_rub", "fx_rate_to_rub"):
        if row[float_col] is not None:
            data[float_col] = float(row[float_col])
    if row["chat_id"] is not None:
        data["chat_id"] = normalize_chat_id(row["chat_id"])
    if row["service_id"] is not None:
        data["service_id"] = int(row["service_id"])

    buyer_id = json_loads_optional(row["buyer_id_json"], None)
    if buyer_id is None and row["buyer_id"] is not None:
        buyer_id = row["buyer_id"]
    if buyer_id is not None:
        data["buyer_id"] = buyer_id

    _decode_order_row_metadata(data, row)

    extra = json_loads_optional(row["extra_json"], {})
    if isinstance(extra, dict):
        for key, value in extra.items():
            if key not in data and value is not None:
                data[key] = value
    return data


def _resolve_order_financials(raw: Mapping[str, Any]) -> dict[str, Any]:
    raw_summa = raw.get("summa")
    if raw_summa is None:
        raw_summa = raw.get("order_price", 0.0)
    summa = safe_float(raw_summa, 0.0)
    chistota_raw = raw.get("chistota")
    chistota = summa if chistota_raw is None else safe_float(chistota_raw, 0.0)
    return {
        "summa": summa,
        "spent": safe_float(raw.get("spent"), 0.0),
        "spent_rub": optional_float(raw.get("spent_rub")),
        "fx_rate_to_rub": optional_float(raw.get("fx_rate_to_rub")),
        "chistota": chistota,
        "currency": str(raw.get("currency") or "RUB"),
    }


def _resolve_order_progress_fields(raw: Mapping[str, Any]) -> dict[str, int]:
    defaults = extract_progress_values(raw)
    resolved: dict[str, int] = {}
    for key in _PROGRESS_KEYS:
        parsed = safe_int(raw.get(key))
        resolved[key] = parsed if parsed is not None else defaults[key]
    return resolved


def _clean_optional_text(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    return None if val in (None, "") else str(val)


def prepare_order_params(raw: Mapping[str, Any]) -> tuple[Any, ...] | None:
    """Serialize an order mapping into column-aligned parameters for `_UPSERT_ORDER_SQL`."""
    order_id = str(raw.get("order_id") or raw.get("order_id_funpay") or "").strip()
    if not order_id:
        return None

    buyer_raw = raw.get("buyer_id")
    parsed_srv = safe_int(raw.get("service_number"))
    fallback_used_int, fallback_reason = normalize_fallback_pair(
        raw.get("fallback_used"),
        raw.get("fallback_reason"),
    )
    date_val = raw.get("date") or raw.get("date_str")
    extra = {k: v for k, v in raw.items() if k not in KNOWN_ORDER_KEYS and v is not None}

    col_values: dict[str, Any] = {
        "order_id": order_id,
        "chat_id": normalize_chat_id(raw.get("chat_id")),
        "buyer_id": None if buyer_raw is None else str(buyer_raw),
        "buyer_id_json": json_dumps_optional(buyer_raw),
        "buyer_username": str(raw.get("buyer_username") or ""),
        "lot_title": str(raw.get("lot_title") or ""),
        "service_name": str(raw.get("service_name") or ""),
        "service_id": safe_int(raw.get("service_id")),
        "service_number": parsed_srv if parsed_srv is not None else 1,
        "panel_order_id": resolve_panel_order_id(raw),
        "status": str(raw.get("status") or "pending"),
        "panel_status": _clean_optional_text(raw, "panel_status"),
        "funpay_status": get_effective_funpay_status(raw),
        "buyer_flow_state": _clean_optional_text(raw, "buyer_flow_state"),
        "customer_url": str(raw.get("customer_url") or ""),
        "saved_link": _clean_optional_text(raw, "saved_link"),
        "quantity": safe_int(raw.get("quantity")) or 0,
        **_resolve_order_progress_fields(raw),
        "order_amount_json": json_dumps_optional(raw.get("order_amount")),
        "order_price_json": json_dumps_optional(raw.get("order_price")),
        **_resolve_order_financials(raw),
        "fallback_used": fallback_used_int,
        "fallback_reason": fallback_reason,
        "completed_notification_sent": 1 if bool(raw.get("completed_notification_sent", False)) else 0,
        "status_last_checked_at": _clean_optional_text(raw, "status_last_checked_at"),
        "status_last_error": _clean_optional_text(raw, "status_last_error"),
        "incorrect_order_id_attempts": safe_int(raw.get("incorrect_order_id_attempts")) or 0,
        "status_stop_reason": _clean_optional_text(raw, "status_stop_reason"),
        "manual_check_alert_sent": 1 if bool(raw.get("manual_check_alert_sent", False)) else 0,
        "funpay_status_checked_at": _clean_optional_text(raw, "funpay_status_checked_at"),
        "refund_detected_at": _clean_optional_text(raw, "refund_detected_at"),
        "refund_source": _clean_optional_text(raw, "refund_source"),
        "panel_refund_cancel_attempted_at": _clean_optional_text(raw, "panel_refund_cancel_attempted_at"),
        "panel_refund_cancel_result": _clean_optional_text(raw, "panel_refund_cancel_result"),
        "last_prompt_ts": _clean_optional_text(raw, "last_prompt_ts"),
        "created_at": safe_int(raw.get("created_at")) or 0,
        "updated_at": _clean_optional_text(raw, "updated_at"),
        "date": None if date_val in (None, "") else str(date_val),
        "extra_json": json.dumps(extra, ensure_ascii=False),
    }
    return tuple(col_values[col] for col in _ORDER_COLUMNS)


def build_panel_submission_seed(
    target_id: str,
    svc_num: int,
    seed_fields: Mapping[str, Any] | None,
    ts_now: str,
) -> dict[str, Any]:
    """Create a default order mapping when claiming a previously unpersisted panel order."""
    seed = dict(seed_fields or {})
    qty = safe_int(seed.get("quantity")) or 0
    merged: dict[str, Any] = {
        "order_id": target_id,
        "chat_id": normalize_chat_id(seed.get("chat_id")),
        "buyer_id": seed.get("buyer_id"),
        "buyer_username": str(seed.get("buyer_username") or ""),
        "lot_title": str(seed.get("lot_title") or ""),
        "service_name": str(seed.get("lot_title") or seed.get("service_name") or "—"),
        "service_id": safe_int(seed.get("service_id")),
        "service_number": svc_num,
        "quantity": qty,
        "total_quantity": qty,
        "left_quantity": qty,
        "summa": safe_float(seed.get("summa"), 0.0),
        "spent": 0.0,
        "chistota": 0.0,
        "currency": "RUB",
        "funpay_status": "open",
        "created_at": safe_int(seed.get("created_at")) or int(time.time()),
        "date": str(seed.get("date") or ts_now),
    }
    for optional_key in ("lot_key", "order_amount", "order_price"):
        if seed.get(optional_key) is not None:
            merged[optional_key] = seed[optional_key]
    return merged
