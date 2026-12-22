"""Domain tests for FunPay refund protection, terminal status guards, and panel cancellation."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import engine, funpay_sync, panel_submission_store, refunds
from src.storage import db, db_orders, storage


class RefundsAndStatusTests:
    def test_funpay_terminal_refund_regression_blocked_and_negative_chistota_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                db_orders.upsert_order(
                    "users-123-456",
                    "FPSTRCHAT",
                    10,
                    "completed",
                    -15.0,
                    "https://t.me/a",
                    100,
                    1,
                    funpay_status="refunded",
                )
                rec = db_orders.get_order("FPSTRCHAT")
                assert rec["chat_id"] == "users-123-456"

                db_orders.upsert_order(
                    "users-123-456",
                    "FPSTRCHAT",
                    10,
                    "completed",
                    100.0,
                    "https://t.me/a",
                    100,
                    1,
                    funpay_status="open",
                )
                rec_after = db_orders.get_order("FPSTRCHAT")
                assert rec_after["funpay_status"] == "refunded"
                assert rec_after["chistota"] == pytest.approx(-15.0, abs=1e-7)

                res = funpay_sync.apply_funpay_status_update(
                    "FPSTRCHAT",
                    rec_after,
                    "open",
                    checked_at="check-1",
                    source="test",
                    refund_source="test",
                )
                assert res["funpay_status"] == "refunded"
                assert db_orders.get_order("FPSTRCHAT")["funpay_status"] == "refunded"

    def test_funpay_sync_event_ignores_mismatched_chat_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                db_orders.upsert_order(
                    "users-123-456",
                    "FPSTRCHAT",
                    10,
                    "completed",
                    -15.0,
                    "https://t.me/a",
                    100,
                    1,
                    funpay_status="refunded",
                )
                wrong_chat_msg = SimpleNamespace(
                    author_id=0,
                    i_am_seller=True,
                    chat_id="users-999-888",
                    type=SimpleNamespace(name="ORDER_REOPENED"),
                    text="Заказ #FPSTRCHAT",
                )
                assert not funpay_sync.sync_funpay_status_from_event(None, wrong_chat_msg)

    def test_persist_created_order_preserves_refunded_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                db_orders.upsert_order(
                    77,
                    "FP-REF-CR",
                    None,
                    "canceled",
                    0.0,
                    "",
                    100,
                    1,
                    is_refunded=True,
                    funpay_status="refunded",
                    panel_status="canceled",
                )
                panel_submission_store.persist_created_order_records(
                    77, "FP-REF-CR", 903, "https://t.me/c", 100, 1, 50.0, False, None
                )
                row = db_orders.get_order("FP-REF-CR")
                assert row["buyer_flow_state"] == engine.BUYER_STATE_REFUNDED
                assert row["panel_status"] == "canceled"
                assert row["status"] == "canceled"

    def test_funpay_sync_blocks_closed_regression_after_partial_refund(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.upsert_order_data(
                    10, "FP-PR-LOCK", 901, "pending", 100.0, "https://t.me/test", 100, 1, funpay_status="open"
                )
                row = storage.get_order_data("FP-PR-LOCK")
                funpay_sync.apply_funpay_status_update(
                    "FP-PR-LOCK",
                    row,
                    "partially_refunded",
                    checked_at="2026-01-01 00:01:00",
                    source="poll",
                    refund_source="funpay_order",
                )
                row_after_partial = storage.get_order_data("FP-PR-LOCK")
                assert row_after_partial["funpay_status"] == "partially_refunded"

                funpay_sync.apply_funpay_status_update(
                    "FP-PR-LOCK",
                    row_after_partial,
                    "closed",
                    checked_at="2026-01-01 00:02:00",
                    source="poll",
                    refund_source="funpay_order",
                )
                assert storage.get_order_data("FP-PR-LOCK")["funpay_status"] == "partially_refunded"

    def test_funpay_sync_concurrent_refund_deduplicates_panel_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.upsert_order_data(
                    10,
                    "FP-PR-RACE",
                    901,
                    "pending",
                    100.0,
                    "https://t.me/test",
                    100,
                    1,
                    funpay_status="partially_refunded",
                )
                row_snapshot = storage.get_order_data("FP-PR-RACE")
                cancel_calls = []
                barrier = threading.Barrier(4)
                with mock.patch.object(
                    funpay_sync,
                    "attempt_panel_cancel_after_funpay_refund",
                    side_effect=lambda order, source="": cancel_calls.append((order["order_id"], source)) or True,
                ):
                    def worker():
                        barrier.wait(timeout=5)
                        funpay_sync.apply_funpay_status_update(
                            "FP-PR-RACE",
                            dict(row_snapshot),
                            "refunded",
                            checked_at="2026-01-01 00:03:00",
                            source="race_worker",
                            refund_source="funpay_order",
                        )

                    threads = [threading.Thread(target=worker) for _ in range(4)]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join(timeout=5)
                assert len(cancel_calls) == 1
                assert storage.get_order_data("FP-PR-RACE")["funpay_status"] == "refunded"

    def test_refund_status_sync_acquires_order_lock_and_releases_before_panel_cancel(self):
        from pathlib import Path
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {"order_id": "RFEVT101", "chat_id": 100, "funpay_status": "open", "buyer_flow_state": "waiting_link"},
                        {"order_id": "RFORD202", "chat_id": 101, "funpay_status": "open", "buyer_flow_state": "waiting_link"},
                    ]
                )
                events: list[str] = []
                lock_held = False

                class TrackingLock:
                    def __enter__(self):
                        nonlocal lock_held
                        lock_held = True
                        events.append("enter")
                        return self

                    def __exit__(self, *args):
                        nonlocal lock_held
                        lock_held = False
                        events.append("exit")

                cancel_lock_states: list[bool] = []

                def fake_cancel(*args, **kwargs):
                    cancel_lock_states.append(lock_held)
                    events.append("cancel")

                refund_type = "REFUND"
                refunded_status = "REFUNDED"
                with (
                    mock.patch.object(rt, "get_order_lock", return_value=TrackingLock()),
                    mock.patch.object(funpay_sync, "_cancel_panel_after_refund", side_effect=fake_cancel),
                    mock.patch.object(
                        funpay_sync,
                        "enums",
                        SimpleNamespace(
                            MessageTypes=SimpleNamespace(REFUND=refund_type),
                            OrderStatuses=SimpleNamespace(REFUNDED=refunded_status),
                        ),
                    ),
                ):
                    msg = SimpleNamespace(
                        author_id=0,
                        author="FunPay",
                        chat_id=100,
                        type=refund_type,
                        i_am_seller=True,
                        text="Покупатель оформил возврат по заказу #RFEVT101.",
                    )
                    assert funpay_sync.sync_funpay_status_from_event(None, msg) is True
                    assert events == ["enter", "exit", "cancel"]
                    assert cancel_lock_states == [False]

                    events.clear()
                    cancel_lock_states.clear()
                    full_order = SimpleNamespace(id="RFORD202", status=refunded_status)
                    cardinal = SimpleNamespace(account=SimpleNamespace(id=777, get_order=lambda oid: full_order))
                    ord_event = SimpleNamespace(order=SimpleNamespace(id="RFORD202", status=refunded_status))
                    assert funpay_sync.sync_funpay_status_from_order_event(cardinal, ord_event) is True
                    assert events == ["enter", "exit", "cancel"]
                    assert cancel_lock_states == [False]

    def test_refund_order_survives_sqlite_error_and_cleans_waiting_for_link(self):
        c = mock.MagicMock()
        order_id = "REFUND_DB_ERR"
        orig_wait = dict(rt.STATE.waiting_for_link)
        try:
            with rt.STATE.context_lock:
                rt.STATE.waiting_for_link[order_id] = {"link": "https://example.com"}

            with (
                mock.patch("src.core.refunds.load_config", return_value={"auto_refunds": True}),
                mock.patch("src.core.refunds.get_order_data", return_value=None),
                mock.patch("src.core.refunds.update_order_fields", side_effect=sqlite3.OperationalError("db locked")),
                mock.patch("src.core.refunds.send_buyer_message") as mock_send_buyer,
                mock.patch("src.core.refunds.send_admin_order_alert") as mock_alert,
            ):
                refunds.refund_order(
                    c,
                    order_id_funpay=order_id,
                    buyer_chat_id=111,
                    reason="Test cancel",
                )
                c.account.refund.assert_called_once_with(order_id)
                with rt.STATE.context_lock:
                    assert order_id not in rt.STATE.waiting_for_link
                mock_send_buyer.assert_called_once()
                mock_alert.assert_called_once()
        finally:
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_wait)

    def test_attempt_panel_cancel_validates_api_key_before_claim(self):
        order_record = {
            "order_id": "ORD-CANCEL-1",
            "id_zakaz": 12345,
            "service_number": 1,
        }
        cfg = {
            "try_panel_cancel_after_funpay_refund": True,
            "services": {
                "1": {
                    "api_url": "https://validpanel.com/api/v2",
                    "api_key": "dummy_key",
                }
            },
        }
        with (
            mock.patch("src.core.refunds.load_config", return_value=cfg),
            mock.patch("src.core.refunds.claim_panel_refund_cancel") as mock_claim,
        ):
            res = refunds.attempt_panel_cancel_after_funpay_refund(order_record)
            assert not res
            mock_claim.assert_not_called()

    def test_resolve_panel_cancel_and_mark_order_refunded_edge_paths(self):
        assert refunds._resolve_panel_cancel_target(None, "src") is None
        assert refunds._resolve_panel_cancel_target({"order_id": "O1", "funpay_status": "open"}, "src") is None

        with mock.patch("src.core.refunds.load_config", return_value={"try_panel_cancel_after_funpay_refund": False}):
            assert refunds._resolve_panel_cancel_target({"order_id": "O1", "funpay_status": "refunded"}, "src") is None

        cfg_on = {
            "try_panel_cancel_after_funpay_refund": True,
            "services": {"1": {"api_url": "https://validpanel.com/api/v2", "api_key": "valid_api_key_123456"}},
        }
        with mock.patch("src.core.refunds.load_config", return_value=cfg_on):
            assert refunds._resolve_panel_cancel_target(
                {"order_id": "O1", "funpay_status": "refunded", "panel_refund_cancel_attempted_at": "ts"}, "src"
            ) is None
            assert refunds._resolve_panel_cancel_target(
                {"order_id": "O1", "funpay_status": "refunded", "id_zakaz": None, "service_number": 1}, "src"
            ) is None
            assert refunds._resolve_panel_cancel_target(
                {"order_id": "O1", "funpay_status": "refunded", "id_zakaz": 5, "service_number": 99}, "src"
            ) is None

            rec = {"order_id": "O_CAN_ERR", "funpay_status": "refunded", "id_zakaz": 55, "service_number": 1}
            with (
                mock.patch("src.core.refunds.claim_panel_refund_cancel", return_value=True),
                mock.patch("src.core.refunds.panel_api_json", side_effect=OSError("net fail")),
                mock.patch("src.core.refunds.update_order_fields", side_effect=sqlite3.OperationalError("locked")),
            ):
                assert refunds.attempt_panel_cancel_after_funpay_refund(rec, source="test") is False

        with mock.patch("src.core.refunds.db_order_claims.mark_order_refunded_atomic", return_value=(False, None, False)):
            assert refunds.mark_order_refunded("MISSING_ORD") is False
        with mock.patch("src.core.refunds.db_order_claims.mark_order_refunded_atomic", return_value=(False, {}, True)):
            assert refunds.mark_order_refunded("ALREADY_REF") is False

    def test_resolve_panel_cancel_accepts_panel_order_id_and_preserves_concurrent_terminal_state(self):
        cfg_on = {
            "try_panel_cancel_after_funpay_refund": True,
            "services": {"1": {"api_url": "https://validpanel.com/api/v2", "api_key": "valid_api_key_123456"}},
        }
        with mock.patch("src.core.refunds.load_config", return_value=cfg_on):
            target = refunds._resolve_panel_cancel_target(
                {"order_id": "O_ALIAS", "funpay_status": "refunded", "panel_order_id": 7788, "service_number": 1},
                "src",
            )
        assert target is not None
        assert target[1] == 7788

        for concurrent in (
            {"order_id": "O_RACE", "buyer_flow_state": engine.BUYER_STATE_REFUNDED, "funpay_status": "refunded"},
            {"order_id": "O_RACE", "buyer_flow_state": engine.BUYER_STATE_PANEL_CREATED, "panel_order_id": 99},
        ):
            with (
                mock.patch("src.core.refunds.get_order_data", return_value=concurrent),
                mock.patch("src.core.refunds.update_order_fields") as upd_mock,
            ):
                refunds._mark_order_failed_if_non_terminal("O_RACE")
            upd_mock.assert_not_called()


