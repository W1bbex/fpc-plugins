"""Behavioral tests for FunPay refund gating and periodic status sync."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest
from src import runtime as rt
from src.core import funpay_refund_gate as gate
from src.core import funpay_sync
from src.storage import db, db_orders, storage


def test_refund_gate_result_and_parse_dt_or_none() -> None:
    ok_res = gate.RefundGateResult(blocked=False, status="ok")
    assert not ok_res and not ok_res.is_error and not ok_res.is_refunded
    assert "status='ok'" in repr(ok_res)

    err_res = gate.RefundGateResult(blocked=True, status="error", error="timeout")
    assert err_res and err_res.is_error and not err_res.is_refunded
    assert "timeout" in repr(err_res)

    ref_res = gate.RefundGateResult(blocked=True, status="refunded")
    assert ref_res and ref_res.is_refunded

    assert gate.parse_dt_or_none("") is None
    assert gate.parse_dt_or_none("not-a-date") is None
    assert gate.parse_dt_or_none("2026-01-02 03:04:05") == datetime(2026, 1, 2, 3, 4, 5)
    assert gate.parse_dt_or_none("2026-01-02T03:04:05.123456") == datetime(2026, 1, 2, 3, 4, 5, 123456)
    assert gate.parse_dt_or_none("2026-01-02T03:04:05+00:00") is not None


def test_refresh_and_apply_refund_gate_cover_error_and_missing_paths(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "gate.db")
    db.init_db(db_path)
    monkeypatch.setattr(rt.PATHS, "db_path", db_path)

    assert gate._refresh_funpay_status_for_order(None, None) == {}
    assert gate._refresh_funpay_status_for_order(None, {"order_id": ""}) == {"order_id": ""}
    assert not gate.apply_refund_gate(None, None)

    db_orders.upsert_order(
        chat_id=10,
        order_id="GATE1",
        panel_order_id=1,
        status="pending",
        chistota=0.0,
        customer_url="https://x",
        quantity=1,
        service_number=1,
    )
    storage.update_order_fields("GATE1", funpay_status="open", funpay_status_checked_at=rt.now_str())
    fresh = gate._refresh_funpay_status_for_order(None, {"order_id": "GATE1"}, force_check=False)
    assert fresh["_funpay_check_ok"] is True

    # Missing cardinal account.get_order returns _funpay_check_ok=None
    missing_acct = gate._refresh_funpay_status_for_order(SimpleNamespace(account=None), {"order_id": "GATE1"}, force_check=True)
    assert missing_acct["_funpay_check_ok"] is None

    # Fetch error with block_on_error=True blocks and notifies buyer
    notified: list[str] = []
    monkeypatch.setattr(gate, "send_buyer_message", lambda _c, _cid, txt: notified.append(txt))
    monkeypatch.setattr(
        funpay_sync,
        "fetch_funpay_status_via_cardinal",
        lambda *_a: {"ok": False, "error": "http_502", "detail": "bad gateway"},
    )
    cardinal = SimpleNamespace(account=SimpleNamespace(get_order=lambda _oid: None))
    res_err = gate.apply_refund_gate(cardinal, {"order_id": "GATE1"}, notify_chat_id=10, force_check=True, block_on_error=True)
    assert res_err.is_error and res_err.error == "http_502"
    assert len(notified) == 1

    # Notify failure and DB save error in _mark_refund_blocked are safely logged
    monkeypatch.setattr(gate, "send_buyer_message", lambda *_a: (_ for _ in ()).throw(RuntimeError("send fail")))
    gate._notify_buyer_safe(None, None, "GATE1", "hi")
    gate._notify_buyer_safe(cardinal, 10, "GATE1", "hi")

    monkeypatch.setattr(gate, "update_order_fields", lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    rt.STATE.waiting_for_link["GATE1"] = {"x": 1}
    gate._mark_refund_blocked("")
    gate._mark_refund_blocked("GATE1")
    assert "GATE1" not in rt.STATE.waiting_for_link


def test_run_funpay_status_sync_handles_errors_empty_recovery_and_refund_guard(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "sync.db")
    db.init_db(db_path)
    monkeypatch.setattr(rt.PATHS, "db_path", db_path)
    rt.STATE.running = True

    monkeypatch.setattr(gate, "load_orders_data", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    gate.run_funpay_status_sync(SimpleNamespace(), app_state=rt.STATE)

    monkeypatch.setattr(gate, "load_orders_data", list)
    gate.run_funpay_status_sync(SimpleNamespace(), app_state=rt.STATE)

    db_orders.upsert_order(
        chat_id=1,
        order_id="SY_OPEN",
        panel_order_id=1,
        status="pending",
        chistota=0.0,
        customer_url="https://x",
        quantity=1,
        service_number=1,
        funpay_status="open",
    )
    db_orders.upsert_order(
        chat_id=1,
        order_id="SY_CLOSED",
        panel_order_id=2,
        status="completed",
        chistota=0.0,
        customer_url="https://x",
        quantity=1,
        service_number=1,
        funpay_status="closed",
    )
    db_orders.upsert_order(
        chat_id=1,
        order_id="SY_REF",
        panel_order_id=3,
        status="pending",
        chistota=0.0,
        customer_url="https://x",
        quantity=1,
        service_number=1,
        funpay_status="refunded",
    )
    all_rows = db_orders.list_orders(db_path=db_path)
    cands = gate._collect_funpay_status_candidates(all_rows, recovery=True)
    cand_ids = {row["order_id"] for row in cands}
    assert {"SY_OPEN", "SY_CLOSED"}.issubset(cand_ids)
    assert "SY_REF" not in cand_ids

    applied: list[tuple[str, str]] = []
    monkeypatch.setattr(
        funpay_sync,
        "fetch_funpay_statuses_batch",
        lambda _c, ids: {
            "SY_OPEN": {"ok": True, "funpay_status": "closed"},
            "SY_REF": {"ok": True, "funpay_status": "open"},
        },
    )
    monkeypatch.setattr(
        funpay_sync,
        "apply_funpay_status_update",
        lambda oid, _rec, st, **_kw: applied.append((oid, st)) or {},
    )
    # SY_CLOSED missing from batch result is logged and skipped; SY_REF regression to open is blocked
    gate._sync_funpay_chunk(
        [
            {"order_id": "SY_OPEN", "funpay_status": "open"},
            {"order_id": "SY_CLOSED", "funpay_status": "closed"},
            {"order_id": "SY_REF", "funpay_status": "refunded"},
            {"order_id": ""},
        ],
        ["SY_OPEN", "SY_CLOSED", "SY_REF", ""],
        {"SY_OPEN": {"ok": True, "funpay_status": "closed"}, "SY_REF": {"ok": True, "funpay_status": "open"}},
        checked_at=rt.now_str(),
        sync_type="recovery-check",
        target_state=rt.STATE,
    )
    assert applied == [("SY_OPEN", "closed")]
