"""Behavioral tests for AutoSMM admin alerts, start charge fetching, and completion notices."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest import mock

import pytest
from src import runtime as rt
from src.services import notifications
from src.storage import db, db_order_claims, db_orders, storage


def test_send_admin_order_alert_and_format_money(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert notifications._format_alert_money(10.0) == "10"
    assert notifications._format_alert_money(10.50) == "10.5"
    assert notifications._format_alert_money(10.25) == "10.25"
    assert notifications._format_alert_money("raw") == "raw"

    monkeypatch.setattr(notifications, "load_config", dict)
    assert notifications.send_admin_order_alert("ORD1", "reason", "check") is False

    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(notifications, "load_config", lambda: {"notification_chat_id": 123})
    monkeypatch.setattr(
        notifications,
        "send_tg_notification",
        lambda cid, txt, **kw: sent.append((cid, txt)) or True,
    )
    assert notifications.send_admin_order_alert("ORD1", "fail", "manual") is True
    assert len(sent) == 1
    assert "#ORD1" in sent[0][1]
    assert "автоматическая обработка завершена" in sent[0][1]


def test_send_manual_check_alert_once_claims_and_releases_on_send_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "alerts.db")
    db.init_db(db_path)
    monkeypatch.setattr(rt.PATHS, "db_path", db_path)
    monkeypatch.setattr(rt.STATE, "bot", SimpleNamespace())

    notifications.send_manual_check_alert_once({})
    notifications.send_manual_check_alert_once({"order_id": "A1", "manual_check_alert_sent": True})

    monkeypatch.setattr(notifications, "load_config", dict)
    notifications.send_manual_check_alert_once({"order_id": "A1"})

    monkeypatch.setattr(notifications, "load_config", lambda: {"notification_chat_id": 555})
    notifications.send_manual_check_alert_once({"order_id": "   "})

    db_orders.upsert_order(
        chat_id=1,
        order_id="ALERT1",
        panel_order_id=9,
        status="unknown",
        chistota=0.0,
        customer_url="https://example.com",
        quantity=10,
        service_number=1,
    )
    order_rec = {"order_id": "ALERT1"}
    with mock.patch.object(notifications, "send_admin_order_alert", return_value=False):
        notifications.send_manual_check_alert_once(order_rec)
    assert not order_rec.get("manual_check_alert_sent")
    assert not db_orders.get_order("ALERT1")["manual_check_alert_sent"]

    with mock.patch.object(notifications, "send_admin_order_alert", return_value=True):
        notifications.send_manual_check_alert_once(order_rec)
    assert order_rec["manual_check_alert_sent"] is True

    # Already claimed in DB: subsequent call updates caller dict without resending
    second_copy = {"order_id": "ALERT1"}
    with mock.patch.object(notifications, "send_admin_order_alert") as spy:
        notifications.send_manual_check_alert_once(second_copy)
        spy.assert_not_called()
    assert second_copy["manual_check_alert_sent"] is True


def test_fetch_start_notification_charge_handles_edge_and_error_paths(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = (None, None, None, None, None)
    assert notifications._fetch_start_notification_charge("O1", 1, "https://p.example", "k", 10.0, None) == empty

    # Invalid API key short-circuits HTTP call
    monkeypatch.setattr(
        notifications,
        "validate_api_key_for_action",
        lambda *_a: {"detail": "bad key"},
    )
    assert notifications._fetch_start_notification_charge("O1", 1, "https://p.example", "k", 10.0, 1) == empty

    monkeypatch.setattr(notifications, "validate_api_key_for_action", lambda *_a: None)

    # Invalid JSON / API error / non-numeric charge
    for payload, invalid in [({}, True), ({"error": "bad"}, False), ({"charge": "abc"}, False)]:
        monkeypatch.setattr(notifications, "panel_api_json", lambda *_a, _p=payload, _i=invalid, **_kw: (None, _p, "", _i))
        assert notifications._fetch_start_notification_charge("O1", 1, "https://p.example", "secret_key", 10.0, 1) == empty

    # Explicit currency + DB write error still returns computed FX values
    monkeypatch.setattr(
        notifications,
        "panel_api_json",
        lambda *_a, **_kw: (None, {"charge": "2.0", "currency": "USD"}, "", False),
    )
    monkeypatch.setattr(notifications, "get_order_data", lambda _oid: {"sale_currency": "RUB"})
    monkeypatch.setattr(
        notifications,
        "compute_order_profit_rub",
        lambda *_a, **_kw: {
            "spent": 2.0,
            "currency": "USD",
            "spent_rub": 200.0,
            "fx_rate_to_rub": 100.0,
            "net_profit": 50.0,
        },
    )
    monkeypatch.setattr(
        notifications,
        "update_order_charge_and_net",
        lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("locked")),
    )
    assert notifications._fetch_start_notification_charge("O1", 1, "https://p.example", "k", 250.0, 1) == (
        2.0,
        "USD",
        200.0,
        100.0,
        50.0,
    )

    # Fallback currency from stored order when panel omits currency and balance cache is empty
    monkeypatch.setattr(
        notifications,
        "panel_api_json",
        lambda *_a, **_kw: (None, {"charge": "5.0"}, "", False),
    )
    monkeypatch.setattr(notifications, "get_cached_service_balance", lambda _n: {})
    monkeypatch.setattr(notifications, "get_order_data", lambda _oid: {"currency": "EUR", "sale_currency": "RUB"})
    assert notifications._fetch_start_notification_charge("O1", 1, "https://p.example", "k", 500.0, 1)[1] == "USD"


def test_format_money_lines_and_lot_match_and_transport_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    lines_pending = notifications._format_money_lines(
        lot_price=100.0,
        sale_code="RUB",
        charge=None,
        norm_cur="RUB",
        resolved_spent_rub=None,
        computed_profit=None,
        revenue_rub=100.0,
    )
    assert any("уточняется" in line for line in lines_pending)

    lines_fx = notifications._format_money_lines(
        lot_price=100.0,
        sale_code="RUB",
        charge=1.0,
        norm_cur="USD",
        resolved_spent_rub=90.0,
        computed_profit=10.0,
        revenue_rub=100.0,
    )
    assert any("90" in line for line in lines_fx)

    monkeypatch.setattr(notifications, "load_config", dict)
    assert notifications.send_lot_match_manual_alert("O1", "desc", {"error": "no_match"}) is False
    assert notifications.send_transport_error_after_add_alert("O1", 1, 2, 100, "https://x", "timeout", "d") is False

    sent: list[str] = []
    monkeypatch.setattr(rt.STATE, "bot", SimpleNamespace())
    monkeypatch.setattr(notifications, "load_config", lambda: {"notification_chat_id": 77})
    monkeypatch.setattr(notifications, "send_tg_notification", lambda _c, text, **_kw: sent.append(text) or True)

    assert (
        notifications.send_lot_match_manual_alert(
            "O1",
            "Lot desc",
            {"error": "ambiguous_match", "matches": [{"lot_key": "L1", "name": "N1", "service_id": 5, "quantity": 100, "service_number": 1}]},
        )
        is True
    )
    assert "несколько подходящих" in sent[-1]
    assert notifications.send_lot_match_manual_alert("O2", "Missing", {"error": "not_found"}) is True
    assert "не удалось определить лот" in sent[-1]

    monkeypatch.setattr(
        notifications,
        "build_transport_error_balance_note",
        lambda *_a: ("Баланс не изменился", "unchanged"),
    )
    assert (
        notifications.send_transport_error_after_add_alert("O3", 1, 2, 50, "https://t.me/x", "timeout", "read timed out")
        is True
    )
    assert "Баланс не изменился" in sent[-1]


def test_send_completion_notification_if_needed_covers_skip_missing_chat_and_send_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "comp.db")
    db.init_db(db_path)
    monkeypatch.setattr(rt.PATHS, "db_path", db_path)
    monkeypatch.setattr(notifications, "load_config", lambda: {"messages": {}})

    assert notifications.send_completion_notification_if_needed(SimpleNamespace(), {}) is False
    assert notifications.send_completion_notification_if_needed(SimpleNamespace(), {"status": "pending", "order_id": "C0"}) is False
    assert (
        notifications.send_completion_notification_if_needed(
            SimpleNamespace(), {"status": "completed", "completed_notification_sent": True, "order_id": "C0"}
        )
        is False
    )

    # Missing chat_id releases lease and returns False
    db_orders.upsert_order(
        chat_id=0,
        order_id="C_NOCHAT",
        panel_order_id=10,
        status="completed",
        chistota=0.0,
        customer_url="https://x",
        quantity=1,
        service_number=1,
    )
    storage.update_order_fields("C_NOCHAT", chat_id=None)
    assert (
        notifications.send_completion_notification_if_needed(
            SimpleNamespace(), {"order_id": "C_NOCHAT", "status": "completed"}
        )
        is False
    )

    # Send failure releases lease and marks pending
    db_orders.upsert_order(
        chat_id=50,
        order_id="C_FAIL",
        panel_order_id=11,
        status="completed",
        chistota=0.0,
        customer_url="https://x",
        quantity=1,
        service_number=1,
    )
    monkeypatch.setattr(
        notifications,
        "send_confirmed_chunks",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("tg down")),
    )
    rec = {"order_id": "C_FAIL", "status": "completed"}
    assert notifications.send_completion_notification_if_needed(SimpleNamespace(), rec) is False
    assert rec["completed_notification_sent"] is False
    assert rec["completion_notify_state"] == "pending"

    # Second call when already claimed skips cleanly
    claimed, _snap = db_order_claims.claim_completion_notification("C_FAIL")
    assert claimed is True
    assert notifications.send_completion_notification_if_needed(SimpleNamespace(), {"order_id": "C_FAIL", "status": "completed"}) is False
