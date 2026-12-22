"""Typed domain models, enums, and pure normalization helpers for AutoSMM."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any

from .model_validators import (
    coerce_safe_int as _coerce_safe_int,
)
from .model_validators import (
    extract_progress_values as extract_progress_values,
)
from .model_validators import (
    is_plausible_allowed_domain as is_plausible_allowed_domain,
)
from .model_validators import (
    normalize_allowed_domain as normalize_allowed_domain,
)
from .model_validators import (
    normalize_api_url as normalize_api_url,
)


class BuyerFlowState(str, Enum):
    """Lifecycle stages for a FunPay order moving through the buyer dialog."""

    WAITING_LINK = "waiting_link"
    LINK_PAUSED = "link_paused"
    WAITING_CONFIRM = "waiting_confirm"
    PANEL_CREATED = "panel_created"
    COMPLETED = "completed"
    FAILED = "failed"
    REFUNDED = "refunded"


class FunPayStatus(str, Enum):
    """Normalized FunPay-side order status values."""

    OPEN = "open"
    CLOSED = "closed"
    REFUNDED = "refunded"
    PARTIALLY_REFUNDED = "partially_refunded"


FUNPAY_STATUS_ALLOWED = {item.value for item in FunPayStatus}

_FUNPAY_STATUS_ALIASES = {
    "": None,
    "paid": FunPayStatus.OPEN.value,
    "open": FunPayStatus.OPEN.value,
    "opened": FunPayStatus.OPEN.value,
    "closed": FunPayStatus.CLOSED.value,
    "close": FunPayStatus.CLOSED.value,
    "refunded": FunPayStatus.REFUNDED.value,
    "refund": FunPayStatus.REFUNDED.value,
    "partially_refunded": FunPayStatus.PARTIALLY_REFUNDED.value,
    "partial_refund": FunPayStatus.PARTIALLY_REFUNDED.value,
    "partial": FunPayStatus.PARTIALLY_REFUNDED.value,
    "partiallyrefund": FunPayStatus.PARTIALLY_REFUNDED.value,
}


def safe_int(value: Any) -> int | None:
    """Parse an integer while rejecting booleans and malformed values."""
    return _coerce_safe_int(value)


def normalize_chat_id(value: Any) -> Any:
    """Normalize numeric chat_id to int while preserving opaque FunPay string IDs (e.g. users-...)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return text


def safe_float(value: Any, default: float = 0.0) -> float:
    """Parse a finite float safely with fallback default, supporting comma decimals."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        try:
            parsed = float(str(value).replace(",", ".").strip())
        except (ValueError, TypeError):
            return default
    return parsed if math.isfinite(parsed) else default


def optional_float(value: Any) -> float | None:
    """Parse an optional non-NaN finite float returning None for empty or invalid values."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = float(str(value).replace(",", ".").strip())
    except (ValueError, TypeError):
        return None
    return parsed if math.isfinite(parsed) else None


def optional_decimal(value: Any) -> Decimal | None:
    """Parse a finite Decimal strictly without converting Decimal inputs via float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value)) if math.isfinite(value) else None
    text = str(value).replace("\xa0", "").replace(",", ".").strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() else None


def normalize_funpay_status(value: Any) -> str | None:
    """Normalize raw FunPay order statuses into canonical enum values."""
    raw_value = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    normalized = _FUNPAY_STATUS_ALIASES.get(
        raw_value,
        raw_value if raw_value in FUNPAY_STATUS_ALLOWED else None,
    )
    return normalized if normalized in FUNPAY_STATUS_ALLOWED else None


def is_refunded_funpay_status(funpay_status: Any) -> bool:
    """Return True if the FunPay status represents a full or partial refund."""
    return normalize_funpay_status(funpay_status) in (
        FunPayStatus.REFUNDED.value,
        FunPayStatus.PARTIALLY_REFUNDED.value,
    )


def get_effective_funpay_status(order_record: Mapping[str, Any] | None) -> str | None:
    """Resolve canonical FunPay status from an order mapping or legacy is_refunded flag."""
    if not isinstance(order_record, Mapping):
        return None
    normalized = normalize_funpay_status(order_record.get("funpay_status"))
    if normalized:
        return normalized
    if bool(order_record.get("is_refunded", False)):
        return FunPayStatus.REFUNDED.value
    return None


def is_order_refundedish(order_record: Mapping[str, Any] | None) -> bool:
    """Return True when an order record indicates any FunPay refund state."""
    return is_refunded_funpay_status(get_effective_funpay_status(order_record))


def resolve_panel_order_id(order_record: Mapping[str, Any] | None) -> int | None:
    """Extract canonical numeric panel order ID across current and legacy key aliases."""
    if not isinstance(order_record, Mapping):
        return None
    for field_name in ("panel_order_id", "twiboost_id", "id_zakaz"):
        value = safe_int(order_record.get(field_name))
        if value is not None:
            return value
    return None


@dataclass
class OrderRecord:
    """Unified persisted domain representation of an AutoSMM order."""

    order_id: str
    chat_id: Any = None
    buyer_id: Any = None
    buyer_username: str = ""
    lot_title: str = ""
    service_name: str = ""
    service_id: int | None = None
    service_number: int = 1
    panel_order_id: int | None = None
    status: str = "pending"
    panel_status: str | None = None
    funpay_status: str | None = FunPayStatus.OPEN.value
    buyer_flow_state: str | None = BuyerFlowState.WAITING_LINK.value
    customer_url: str = ""
    saved_link: str | None = None
    quantity: int = 0
    total_quantity: int = 0
    done_quantity: int = 0
    left_quantity: int = 0
    progress_percent: int = 0
    order_amount: Any = None
    order_price: Any = None
    summa: float = 0.0
    spent: float = 0.0
    spent_rub: float | None = None
    fx_rate_to_rub: float | None = None
    chistota: float = 0.0
    currency: str = "RUB"
    fallback_used: bool | None = None
    fallback_reason: str | None = None
    completed_notification_sent: bool = False
    status_last_checked_at: str | None = None
    status_last_error: str | None = None
    incorrect_order_id_attempts: int = 0
    status_stop_reason: str | None = None
    manual_check_alert_sent: bool = False
    funpay_status_checked_at: str | None = None
    refund_detected_at: str | None = None
    refund_source: str | None = None
    panel_refund_cancel_attempted_at: str | None = None
    panel_refund_cancel_result: str | None = None
    last_prompt_ts: str | None = None
    panel_uid: str | None = None
    panel_add_submitted: bool | None = None
    panel_add_attempted_at: str | None = None
    panel_add_service_number: int | None = None
    candidate_panel_order_id: int | None = None
    lot_key: str | None = None
    sale_currency: str | None = None
    status_applied_seq: int | None = None
    created_at: int = 0
    updated_at: str | None = None
    date: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> OrderRecord:
        """Build a normalized OrderRecord from a raw dict or legacy JSON record."""
        panel_oid = resolve_panel_order_id(raw)
        funpay_status = get_effective_funpay_status(raw)
        raw_summa = raw.get("summa")
        if raw_summa in (None, ""):
            raw_summa = raw.get("order_price")
        summa = safe_float(raw_summa, 0.0)
        raw_chistota = raw.get("chistota")
        chistota = safe_float(summa if raw_chistota in (None, "") else raw_chistota, 0.0)
        fallback_raw = raw.get("fallback_used")
        fallback_used = None if fallback_raw is None else bool(fallback_raw)
        parsed_service_num = safe_int(raw.get("service_number"))
        return cls(
            order_id=str(raw.get("order_id") or ""),
            chat_id=normalize_chat_id(raw.get("chat_id")),
            buyer_id=raw.get("buyer_id"),
            buyer_username=str(raw.get("buyer_username") or ""),
            lot_title=str(raw.get("lot_title") or ""),
            service_name=str(raw.get("service_name") or ""),
            service_id=safe_int(raw.get("service_id")),
            service_number=parsed_service_num if parsed_service_num is not None else 1,
            panel_order_id=panel_oid,
            status=str(raw.get("status") or "pending"),
            panel_status=raw.get("panel_status"),
            funpay_status=funpay_status,
            buyer_flow_state=raw.get("buyer_flow_state"),
            customer_url=str(raw.get("customer_url") or ""),
            saved_link=raw.get("saved_link"),
            quantity=safe_int(raw.get("quantity")) or 0,
            total_quantity=safe_int(raw.get("total_quantity")) or 0,
            done_quantity=safe_int(raw.get("done_quantity")) or 0,
            left_quantity=safe_int(raw.get("left_quantity")) or 0,
            progress_percent=safe_int(raw.get("progress_percent")) or 0,
            order_amount=raw.get("order_amount"),
            order_price=raw.get("order_price"),
            summa=summa,
            spent=safe_float(raw.get("spent"), 0.0),
            spent_rub=optional_float(raw.get("spent_rub")),
            fx_rate_to_rub=optional_float(raw.get("fx_rate_to_rub")),
            chistota=chistota,
            currency=str(raw.get("currency") or "RUB"),
            fallback_used=fallback_used,
            fallback_reason=raw.get("fallback_reason"),
            completed_notification_sent=bool(raw.get("completed_notification_sent", False)),
            status_last_checked_at=raw.get("status_last_checked_at"),
            status_last_error=raw.get("status_last_error"),
            incorrect_order_id_attempts=safe_int(raw.get("incorrect_order_id_attempts")) or 0,
            status_stop_reason=raw.get("status_stop_reason"),
            manual_check_alert_sent=bool(raw.get("manual_check_alert_sent", False)),
            funpay_status_checked_at=raw.get("funpay_status_checked_at"),
            refund_detected_at=raw.get("refund_detected_at"),
            refund_source=raw.get("refund_source"),
            panel_refund_cancel_attempted_at=raw.get("panel_refund_cancel_attempted_at"),
            panel_refund_cancel_result=raw.get("panel_refund_cancel_result"),
            last_prompt_ts=raw.get("last_prompt_ts"),
            panel_uid=raw.get("panel_uid"),
            panel_add_submitted=(
                None if raw.get("panel_add_submitted") is None else bool(raw.get("panel_add_submitted"))
            ),
            panel_add_attempted_at=raw.get("panel_add_attempted_at"),
            panel_add_service_number=safe_int(raw.get("panel_add_service_number")),
            candidate_panel_order_id=safe_int(raw.get("candidate_panel_order_id")),
            lot_key=raw.get("lot_key"),
            sale_currency=raw.get("sale_currency"),
            status_applied_seq=safe_int(raw.get("status_applied_seq")),
            created_at=safe_int(raw.get("created_at")) or 0,
            updated_at=raw.get("updated_at"),
            date=raw.get("date") or raw.get("date_str"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a clean dictionary compatible with legacy callers and templates."""
        data = asdict(self)
        data["id_zakaz"] = self.panel_order_id
        if self.date:
            data["date_str"] = self.date
        if self.fallback_used is None and self.fallback_reason in (None, ""):
            data.pop("fallback_used", None)
            data.pop("fallback_reason", None)
        return {k: v for k, v in data.items() if v is not None or k in ("id_zakaz", "panel_order_id")}

    def to_dto(self) -> SmmOrderDTO:
        """Convert this domain record into an immutable transfer DTO."""
        return SmmOrderDTO.from_order_record(self)


@dataclass(slots=True, frozen=True)
class PanelServiceConfig:
    """Strongly-typed contract for configured SMM API panels."""

    api_url: str
    api_key: str
    name: str = ""
    currency: str = "RUB"
    panel_uid: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PanelServiceConfig:
        return cls(
            api_url=str(raw.get("api_url") or "").strip(),
            api_key=str(raw.get("api_key") or "").strip(),
            name=str(raw.get("name") or "").strip(),
            currency=str(raw.get("currency") or "RUB").strip().upper(),
            panel_uid=str(raw.get("panel_uid") or "").strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "api_url": self.api_url,
            "api_key": self.api_key,
            "name": self.name,
            "currency": self.currency,
        }
        if self.panel_uid:
            payload["panel_uid"] = self.panel_uid
        return payload

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as ex:
            raise KeyError(key) from ex

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(slots=True, frozen=True)
class SmmOrderDTO:
    """Immutable lightweight Data Transfer Object for order state transfers."""

    order_id: str
    service_number: int = 1
    panel_order_id: int | None = None
    buyer_username: str = ""
    funpay_status: str | None = "open"
    buyer_flow_state: str | None = "waiting_link"
    customer_url: str = ""
    status: str = "pending"
    quantity: int = 0
    total_quantity: int = 0
    done_quantity: int = 0
    left_quantity: int = 0
    progress_percent: int = 0

    @classmethod
    def from_order_record(cls, rec: OrderRecord) -> SmmOrderDTO:
        return cls(
            order_id=rec.order_id,
            service_number=rec.service_number,
            panel_order_id=rec.panel_order_id,
            buyer_username=rec.buyer_username,
            funpay_status=rec.funpay_status,
            buyer_flow_state=rec.buyer_flow_state,
            customer_url=rec.customer_url,
            status=rec.status,
            quantity=rec.quantity,
            total_quantity=rec.total_quantity,
            done_quantity=rec.done_quantity,
            left_quantity=rec.left_quantity,
            progress_percent=rec.progress_percent,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SmmOrderDTO:
        return cls(
            order_id=str(raw.get("order_id") or ""),
            service_number=safe_int(raw.get("service_number")) or 1,
            panel_order_id=resolve_panel_order_id(raw),
            buyer_username=str(raw.get("buyer_username") or ""),
            funpay_status=get_effective_funpay_status(raw),
            buyer_flow_state=str(raw.get("buyer_flow_state") or "waiting_link"),
            customer_url=str(raw.get("customer_url") or ""),
            status=str(raw.get("status") or "pending"),
            quantity=safe_int(raw.get("quantity")) or 0,
            total_quantity=safe_int(raw.get("total_quantity")) or 0,
            done_quantity=safe_int(raw.get("done_quantity")) or 0,
            left_quantity=safe_int(raw.get("left_quantity")) or 0,
            progress_percent=safe_int(raw.get("progress_percent")) or 0,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "service_number": self.service_number,
            "panel_order_id": self.panel_order_id,
            "buyer_username": self.buyer_username,
            "funpay_status": self.funpay_status,
            "buyer_flow_state": self.buyer_flow_state,
            "customer_url": self.customer_url,
            "status": self.status,
            "quantity": self.quantity,
            "total_quantity": self.total_quantity,
            "done_quantity": self.done_quantity,
            "left_quantity": self.left_quantity,
            "progress_percent": self.progress_percent,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as ex:
            raise KeyError(key) from ex

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True, slots=True)
class LotMatchResult:
    """Structured result of resolving a FunPay lot description against config."""

    ok: bool
    error: str | None = None
    lot_key: str | None = None
    lot_title: str | None = None
    service_id: int | None = None
    real_amount: int | None = None
    service_number: int = 1
    matches: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary expected by existing order-matching call sites."""
        if self.ok:
            return {
                "ok": True,
                "service_id": self.service_id,
                "real_amount": self.real_amount,
                "service_number": self.service_number,
                "lot_key": self.lot_key,
                "lot_title": self.lot_title,
            }
        return {
            "ok": False,
            "error": self.error or "no_match",
            "matches": list(self.matches or []),
        }
