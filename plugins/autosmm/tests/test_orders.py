import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import engine, order_status_apply, orders, refunds
from src.services import currency
from src.storage import db_order_claims, storage


class OrdersTests:
    def test_completion_remains_pending_when_cardinal_returns_no_messages(self):
        from src.services import notifications
        from src.storage import db_orders

        record = db_orders.upsert_order(101, "FP-NO-ACK", 8, "completed", 0.0, "", 10, 1, funpay_status="open")
        cardinal = SimpleNamespace(send_message=mock.Mock(return_value=[]))

        assert not notifications.send_completion_notification_if_needed(cardinal, record)

        stored = db_orders.get_order("FP-NO-ACK")
        assert not stored["completed_notification_sent"]
        assert stored["completion_notify_state"] == "pending"
        cardinal.send_message.assert_called_once()

    def test_record_plugin_start_state_preserves_unrelated_keys_under_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_autosmm_state({"telemetry_consent": True})
                errors = []

                def writer(idx: int) -> None:
                    try:
                        with storage.STATE_LOCK:
                            state = storage.load_autosmm_state()
                            state[f"flag_{idx}"] = idx
                            storage.save_autosmm_state(state)
                        orders._record_plugin_start_state()
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

                assert errors == []
                state = storage.load_autosmm_state()
                assert state.get("telemetry_consent")
                assert bool(state.get("last_plugin_start_at"))
                for idx in range(10):
                    assert state.get(f"flag_{idx}") == idx

    def test_mark_order_refunded_updates_state_clears_waiting_and_releases_lock_before_panel_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            waiting = {"FP100": {"order_id_funpay": "FP100"}}
            lock_held_during_cancel = []

            def fake_cancel(order_snapshot, source="refund_mark"):
                lock_held_during_cancel.append((storage.ORDERS_LOCK._is_owned(), order_snapshot.get("order_id"), source))
                return True

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "waiting_for_link", waiting),
                mock.patch.object(refunds, "attempt_panel_cancel_after_funpay_refund", side_effect=fake_cancel) as mock_cancel,
            ):
                storage.save_orders_data([{"order_id": "FP100", "funpay_status": "open", "id_zakaz": 555}])
                changed = refunds.mark_order_refunded("FP100", detected_at="2026-01-01 00:00:00", source="funpay_sync")

                assert changed
                assert "FP100" not in waiting
                stored = storage.get_order_data("FP100")
                assert stored["funpay_status"] == "refunded"
                assert stored["buyer_flow_state"] == engine.BUYER_STATE_REFUNDED
                assert stored["refund_source"] == "funpay_sync"
                assert lock_held_during_cancel == [(False, "FP100", "funpay_sync")]

                changed_again = refunds.mark_order_refunded("FP100", source="duplicate_sync")
                assert not changed_again
                assert mock_cancel.call_count == 1

    def test_incorrect_order_id_never_polls_foreign_panels(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            polled = []

            def fake_single_status(service_number, panel_order_id):
                polled.append((service_number, panel_order_id))
                return {"ok": False, "error": "incorrect_order_id", "detail": "Incorrect order ID"}

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "fetch_single_order_status", side_effect=fake_single_status),
                mock.patch.object(order_status_apply, "send_manual_check_alert_once") as mock_alert,
            ):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-REBIND",
                            "buyer_chat_id": 123,
                            "id_zakaz": 999,
                            "panel_order_id": 999,
                            "service_number": 1,
                            "status": "pending",
                            "link": "https://t.me/test",
                            "funpay_status": "open",
                        }
                    ]
                )
                for _ in range(orders.INCORRECT_ORDER_ID_MAX_ATTEMPTS):
                    record = storage.get_order_data("FP-REBIND")
                    orders._sync_single_order_status(mock.MagicMock(), record)

                assert all(srv == 1 for srv, _ in polled)
                assert len(polled) == orders.INCORRECT_ORDER_ID_MAX_ATTEMPTS
                mock_alert.assert_called_once()
                final_record = storage.get_order_data("FP-REBIND")
                assert final_record["status"] == "unknown"
                assert final_record["status_stop_reason"] == "incorrect_order_id"

    def test_apply_status_result_persists_fx_conversion_to_rub(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "send_completion_notification_if_needed"),
                mock.patch.object(currency, "get_rate_to_rub", return_value=90.0),
            ):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-USD",
                            "buyer_chat_id": 123,
                            "id_zakaz": 777,
                            "panel_order_id": 777,
                            "service_number": 1,
                            "status": "pending",
                            "summa": 500.0,
                            "real_amount": 100,
                            "funpay_status": "open",
                        }
                    ]
                )
                orders.apply_status_result(
                    mock.MagicMock(),
                    storage.get_order_data("FP-USD"),
                    {"ok": True, "status": "completed", "charge": 2.0, "currency": "USD", "remains": 0},
                )
                rec = storage.get_order_data("FP-USD")
                assert rec["spent"] == pytest.approx(2.0, abs=1e-7)
                assert rec["currency"] == "USD"
                assert rec["spent_rub"] == pytest.approx(180.0, abs=1e-7)
                assert rec["fx_rate_to_rub"] == pytest.approx(90.0, abs=1e-7)
                assert rec["chistota"] == pytest.approx(320.0, abs=1e-7)

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "send_completion_notification_if_needed"),
                mock.patch.object(currency, "get_rate_to_rub", return_value=None),
            ):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-NOFX",
                            "buyer_chat_id": 123,
                            "id_zakaz": 778,
                            "panel_order_id": 778,
                            "service_number": 1,
                            "status": "pending",
                            "summa": 500.0,
                            "real_amount": 100,
                            "funpay_status": "open",
                        }
                    ]
                )
                orders.apply_status_result(
                    mock.MagicMock(),
                    storage.get_order_data("FP-NOFX"),
                    {"ok": True, "status": "completed", "charge": 2.0, "currency": "XYZ", "remains": 0},
                )
                rec_missing = storage.get_order_data("FP-NOFX")
                assert rec_missing.get("spent_rub") is None
                assert rec_missing.get("fx_rate_to_rub") is None
                assert rec_missing["chistota"] == 0.0

    def test_pending_status_checks_skip_orders_without_panel_order_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "fetch_single_order_status") as mock_single,
                mock.patch.object(
                    orders,
                    "fetch_batch_order_status",
                    return_value={"ok": True, "entries": {"777": {"status": "In progress", "remains": 40, "charge": 5.0}}},
                ) as mock_batch,
                mock.patch.object(orders, "apply_status_result") as mock_apply,
            ):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-NONE",
                            "chat_id": 100,
                            "service_number": 1,
                            "status": "pending",
                            "funpay_status": "open",
                        },
                        {
                            "order_id": "FP-REAL",
                            "chat_id": 100,
                            "id_zakaz": 777,
                            "panel_order_id": 777,
                            "service_number": 1,
                            "status": "pending",
                            "funpay_status": "open",
                        },
                    ]
                )
                dummy_cardinal = mock.MagicMock()

                orders._sync_single_order_status(dummy_cardinal, storage.get_order_data("FP-NONE"))
                mock_single.assert_not_called()

                orders._check_pending_orders_batch(dummy_cardinal)
                mock_batch.assert_called_once_with(1, [777])
                mock_apply.assert_called_once()
                assert mock_apply.call_args.args[1]["order_id"] == "FP-REAL"
                untouched = storage.get_order_data("FP-NONE")
                assert untouched["status"] == "pending"
                assert untouched.get("id_zakaz") is None

    def test_refund_order_persists_refunded_state_before_notification_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_waiting = dict(rt.STATE.waiting_for_link)
            try:
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(refunds, "load_config", return_value={"auto_refunds": True}),
                ):
                    storage.save_orders_data(
                        [
                            {
                                "order_id": "FP-REF-MSG",
                                "chat_id": 321,
                                "funpay_status": "open",
                                "buyer_flow_state": engine.BUYER_STATE_WAITING_CONFIRM,
                                "saved_link": "https://t.me/test",
                                "status_stop_reason": "panel_add_in_flight",
                            },
                            {
                                "order_id": "FP-REF-ALERT",
                                "chat_id": 322,
                                "funpay_status": "open",
                                "buyer_flow_state": engine.BUYER_STATE_WAITING_CONFIRM,
                                "saved_link": "https://t.me/test2",
                            },
                        ]
                    )
                    rt.STATE.waiting_for_link["FP-REF-MSG"] = {"order_id_funpay": "FP-REF-MSG"}
                    rt.STATE.waiting_for_link["FP-REF-ALERT"] = {"order_id_funpay": "FP-REF-ALERT"}

                    cardinal_msg_fail = SimpleNamespace(
                        account=SimpleNamespace(refund=mock.MagicMock()),
                        send_message=mock.MagicMock(side_effect=RuntimeError("chat send failed")),
                    )
                    with mock.patch.object(refunds, "send_admin_order_alert") as mock_admin_ok:
                        refunds.refund_order(cardinal_msg_fail, "FP-REF-MSG", 321, "insufficient_funds")

                    stored1 = storage.get_order_data("FP-REF-MSG")
                    assert stored1["funpay_status"] == "refunded"
                    assert stored1["buyer_flow_state"] == engine.BUYER_STATE_REFUNDED
                    assert stored1.get("saved_link") is None
                    assert stored1.get("status_stop_reason") is None
                    assert "FP-REF-MSG" not in rt.STATE.waiting_for_link
                    mock_admin_ok.assert_called_once()

                    cardinal_alert_fail = SimpleNamespace(
                        account=SimpleNamespace(refund=mock.MagicMock()),
                        send_message=mock.MagicMock(),
                    )
                    with mock.patch.object(refunds, "send_admin_order_alert", side_effect=RuntimeError("tg down")):
                        refunds.refund_order(cardinal_alert_fail, "FP-REF-ALERT", 322, "service_inactive")

                    stored2 = storage.get_order_data("FP-REF-ALERT")
                    assert stored2["funpay_status"] == "refunded"
                    assert stored2["buyer_flow_state"] == engine.BUYER_STATE_REFUNDED
                    assert "FP-REF-ALERT" not in rt.STATE.waiting_for_link
            finally:
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link.update(orig_waiting)



class OrdersConcurrencyAndAlertsTests:
    def test_apply_status_result_aborts_if_order_became_refunded_in_db(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.core import orders
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    100,
                    "FP-REF-RACE",
                    555,
                    "pending",
                    100.0,
                    "https://t.me/ch",
                    100,
                    1,
                    funpay_status="paid",
                )
                stale_snapshot = dict(db_orders.get_order("FP-REF-RACE"))
                db_orders.update_order_fields("FP-REF-RACE", funpay_status="refunded")

                cardinal = SimpleNamespace(account=SimpleNamespace(), telegram=SimpleNamespace())
                with mock.patch.object(orders, "send_completion_notification_if_needed") as notify_mock:
                    orders.apply_status_result(
                        cardinal,
                        stale_snapshot,
                        {"status": "completed", "remains": "0", "charge": "1.0", "currency": "USD"},
                    )
                notify_mock.assert_not_called()
                latest = db_orders.get_order("FP-REF-RACE")
                assert latest["funpay_status"] == "refunded"
                assert latest["status"] == "pending"
        finally:
            rt.PATHS.db_path = orig_db

    def test_claim_completion_notification_allows_single_winner_under_concurrency(self):
        import tempfile
        import threading
        from pathlib import Path

        from src import runtime as rt
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    100,
                    "FP-CLAIM-COMP",
                    556,
                    "completed",
                    100.0,
                    "https://t.me/ch",
                    100,
                    1,
                    funpay_status="paid",
                )
                results = []
                lock = threading.Lock()
                barrier = threading.Barrier(6)

                def _worker():
                    barrier.wait(timeout=3)
                    won, _snap = db_order_claims.claim_completion_notification("FP-CLAIM-COMP")
                    with lock:
                        results.append(bool(won))

                threads = [threading.Thread(target=_worker) for _ in range(6)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=5)
                assert results.count(True) == 1
                assert results.count(False) == 5
        finally:
            rt.PATHS.db_path = orig_db

    def test_manual_check_alert_is_not_claimed_without_bot_or_chat_and_dedups_once_sent(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.services import notifications
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        orig_bot = rt.STATE.bot
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    100,
                    "FP-MAN-ALERT",
                    557,
                    "manual_check",
                    100.0,
                    "https://t.me/ch",
                    100,
                    1,
                    funpay_status="paid",
                )

                rt.STATE.bot = None
                rec = db_orders.get_order("FP-MAN-ALERT")
                with mock.patch.object(notifications, "load_config", return_value={"notification_chat_id": ""}):
                    notifications.send_manual_check_alert_once(rec, "timeout")
                row = db_orders.get_order("FP-MAN-ALERT")
                assert not row.get("manual_check_alert_sent")

                sent = []
                rt.STATE.bot = SimpleNamespace(
                    send_message=lambda cid, text, **kw: sent.append((cid, text))
                )
                with mock.patch.object(
                    notifications, "load_config", return_value={"notification_chat_id": "12345"}
                ):
                    notifications.send_manual_check_alert_once(dict(row), "timeout")
                    notifications.send_manual_check_alert_once(dict(row), "timeout")
                assert len(sent) == 1
                assert db_orders.get_order("FP-MAN-ALERT").get("manual_check_alert_sent")
        finally:
            rt.PATHS.db_path = orig_db
            rt.STATE.bot = orig_bot

    def test_refunds_handles_db_error_during_failure_recovery(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from unittest import mock

        import requests
        from src import runtime as rt
        from src.core import refunds
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    100,
                    "FP-REF-DBERR",
                    99,
                    "pending",
                    100.0,
                    "https://t.me/ch",
                    100,
                    1,
                    funpay_status="refunded",
                )
                rec = db_orders.get_order("FP-REF-DBERR")
                with (
                    mock.patch.object(
                        refunds,
                        "panel_api_json",
                        side_effect=requests.RequestException("panel timeout"),
                    ),
                    mock.patch.object(
                        refunds,
                        "update_order_fields",
                        side_effect=sqlite3.OperationalError("db readonly"),
                    ),
                    mock.patch.object(
                        refunds,
                        "load_config",
                        return_value={
                            "try_panel_cancel_after_funpay_refund": True,
                            "services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "KEY123"}},
                        },
                    ),
                ):
                    ok = refunds.attempt_panel_cancel_after_funpay_refund(rec, source="funpay_refund")
                assert not ok
        finally:
            rt.PATHS.db_path = orig_db

    def test_timeout_and_rate_limited_are_soft_status_and_batch_transport_errors(self):
        from src.core import order_polling
        from src.storage import db

        assert "timeout" in order_status_apply._SOFT_STATUS_ERRORS
        assert "rate_limited" in order_status_apply._SOFT_STATUS_ERRORS
        assert orders._is_batch_transport_error("timeout")
        assert not orders._is_batch_transport_error("rate_limited")
        assert "rate_limited" in order_polling.NON_FALLBACK_BATCH_ERRORS

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                storage.upsert_order_data(
                    77,
                    "FP-SOFT-ERR",
                    5501,
                    "pending",
                    100.0,
                    "https://t.me/test",
                    100,
                    1,
                )
                row = storage.get_order_data("FP-SOFT-ERR")
                for err_code in ("timeout", "rate_limited"):
                    with mock.patch.object(
                        orders,
                        "fetch_single_order_status",
                        return_value={"ok": False, "error": err_code, "detail": f"transient {err_code}"},
                    ):
                        orders._sync_single_order_status(mock.MagicMock(), row)
                    after = storage.get_order_data("FP-SOFT-ERR")
                    assert after["status"] == "pending"
                    assert after["status_last_error"] == err_code
                    row = after
        finally:
            rt.PATHS.db_path = orig_db

    def test_caller_can_access_order_fails_closed_and_ignores_none_string_match(self):
        rec = {"order_id": "FP-1", "buyer_id": None, "chat_id": None}
        assert orders._caller_can_access_order(rec, None, None, None) is False
        assert orders._caller_can_access_order(rec, "", "", None) is False
        assert orders._caller_can_access_order(rec, "None", "None", None) is False
        owned = {"order_id": "FP-2", "buyer_id": 42, "chat_id": 777}
        assert orders._caller_can_access_order(owned, 42, None, None) is True
        assert orders._caller_can_access_order(owned, None, 777, None) is True
        assert orders._caller_can_access_order(owned, 99, 888, None) is False

