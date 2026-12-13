import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import engine, orders, refunds
from src.services import currency
from src.storage import storage


class OrdersTests(unittest.TestCase):
    def test_completion_remains_pending_when_cardinal_returns_no_messages(self):
        from src.services import notifications
        from src.storage import db_orders

        record = db_orders.upsert_order(101, "FP-NO-ACK", 8, "completed", 0.0, "", 10, 1, funpay_status="open")
        cardinal = SimpleNamespace(send_message=mock.Mock(return_value=[]))

        self.assertFalse(notifications._send_completion_notification_if_needed(cardinal, record))

        stored = db_orders.get_order("FP-NO-ACK")
        self.assertFalse(stored["completed_notification_sent"])
        self.assertEqual(stored["completion_notify_state"], "pending")
        cardinal.send_message.assert_called_once()

    def test_record_plugin_start_state_preserves_unrelated_keys_under_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage._save_autosmm_state({"telemetry_consent": True})
                errors = []

                def writer(idx: int) -> None:
                    try:
                        with storage.STATE_LOCK:
                            state = storage._load_autosmm_state()
                            state[f"flag_{idx}"] = idx
                            storage._save_autosmm_state(state)
                        orders._record_plugin_start_state()
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

                self.assertEqual(errors, [])
                state = storage._load_autosmm_state()
                self.assertTrue(state.get("telemetry_consent"))
                self.assertTrue(bool(state.get("last_plugin_start_at")))
                for idx in range(10):
                    self.assertEqual(state.get(f"flag_{idx}"), idx)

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
                mock.patch.object(refunds, "_attempt_panel_cancel_after_funpay_refund", side_effect=fake_cancel) as mock_cancel,
            ):
                storage.save_orders_data([{"order_id": "FP100", "funpay_status": "open", "id_zakaz": 555}])
                changed = refunds.mark_order_refunded("FP100", detected_at="2026-01-01 00:00:00", source="funpay_sync")

                self.assertTrue(changed)
                self.assertNotIn("FP100", waiting)
                stored = storage.get_order_data("FP100")
                self.assertEqual(stored["funpay_status"], "refunded")
                self.assertEqual(stored["buyer_flow_state"], engine.BUYER_STATE_REFUNDED)
                self.assertEqual(stored["refund_source"], "funpay_sync")
                self.assertEqual(lock_held_during_cancel, [(False, "FP100", "funpay_sync")])

                changed_again = refunds.mark_order_refunded("FP100", source="duplicate_sync")
                self.assertFalse(changed_again)
                self.assertEqual(mock_cancel.call_count, 1)

    def test_incorrect_order_id_never_polls_foreign_panels(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            polled = []

            def fake_single_status(service_number, panel_order_id):
                polled.append((service_number, panel_order_id))
                return {"ok": False, "error": "incorrect_order_id", "detail": "Incorrect order ID"}

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "_fetch_single_order_status", side_effect=fake_single_status),
                mock.patch.object(orders, "_send_manual_check_alert_once") as mock_alert,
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

                self.assertTrue(all(srv == 1 for srv, _ in polled))
                self.assertEqual(len(polled), orders.INCORRECT_ORDER_ID_MAX_ATTEMPTS)
                mock_alert.assert_called_once()
                final_record = storage.get_order_data("FP-REBIND")
                self.assertEqual(final_record["status"], "unknown")
                self.assertEqual(final_record["status_stop_reason"], "incorrect_order_id")

    def test_apply_status_result_persists_fx_conversion_to_rub(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "_send_completion_notification_if_needed"),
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
                orders._apply_status_result(
                    mock.MagicMock(),
                    storage.get_order_data("FP-USD"),
                    {"ok": True, "status": "completed", "charge": 2.0, "currency": "USD", "remains": 0},
                )
                rec = storage.get_order_data("FP-USD")
                self.assertAlmostEqual(rec["spent"], 2.0)
                self.assertEqual(rec["currency"], "USD")
                self.assertAlmostEqual(rec["spent_rub"], 180.0)
                self.assertAlmostEqual(rec["fx_rate_to_rub"], 90.0)
                self.assertAlmostEqual(rec["chistota"], 320.0)

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "_send_completion_notification_if_needed"),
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
                orders._apply_status_result(
                    mock.MagicMock(),
                    storage.get_order_data("FP-NOFX"),
                    {"ok": True, "status": "completed", "charge": 2.0, "currency": "XYZ", "remains": 0},
                )
                rec_missing = storage.get_order_data("FP-NOFX")
                self.assertIsNone(rec_missing.get("spent_rub"))
                self.assertIsNone(rec_missing.get("fx_rate_to_rub"))
                self.assertEqual(rec_missing["chistota"], 0.0)

    def test_pending_status_checks_skip_orders_without_panel_order_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "_fetch_single_order_status") as mock_single,
                mock.patch.object(
                    orders,
                    "_fetch_batch_order_status",
                    return_value={"ok": True, "entries": {"777": {"status": "In progress", "remains": 40, "charge": 5.0}}},
                ) as mock_batch,
                mock.patch.object(orders, "_apply_status_result") as mock_apply,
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
                self.assertEqual(mock_apply.call_args.args[1]["order_id"], "FP-REAL")
                untouched = storage.get_order_data("FP-NONE")
                self.assertEqual(untouched["status"], "pending")
                self.assertIsNone(untouched.get("id_zakaz"))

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
                    with mock.patch.object(refunds, "_send_admin_order_alert") as mock_admin_ok:
                        refunds.refund_order(cardinal_msg_fail, "FP-REF-MSG", 321, "insufficient_funds")

                    stored1 = storage.get_order_data("FP-REF-MSG")
                    self.assertEqual(stored1["funpay_status"], "refunded")
                    self.assertEqual(stored1["buyer_flow_state"], engine.BUYER_STATE_REFUNDED)
                    self.assertIsNone(stored1.get("saved_link"))
                    self.assertIsNone(stored1.get("status_stop_reason"))
                    self.assertNotIn("FP-REF-MSG", rt.STATE.waiting_for_link)
                    mock_admin_ok.assert_called_once()

                    cardinal_alert_fail = SimpleNamespace(
                        account=SimpleNamespace(refund=mock.MagicMock()),
                        send_message=mock.MagicMock(),
                    )
                    with mock.patch.object(refunds, "_send_admin_order_alert", side_effect=RuntimeError("tg down")):
                        refunds.refund_order(cardinal_alert_fail, "FP-REF-ALERT", 322, "service_inactive")

                    stored2 = storage.get_order_data("FP-REF-ALERT")
                    self.assertEqual(stored2["funpay_status"], "refunded")
                    self.assertEqual(stored2["buyer_flow_state"], engine.BUYER_STATE_REFUNDED)
                    self.assertNotIn("FP-REF-ALERT", rt.STATE.waiting_for_link)
            finally:
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link.update(orig_waiting)



class OrdersConcurrencyAndAlertsTests(unittest.TestCase):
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
                with mock.patch.object(orders, "_send_completion_notification_if_needed") as notify_mock:
                    orders._apply_status_result(
                        cardinal,
                        stale_snapshot,
                        {"status": "completed", "remains": "0", "charge": "1.0", "currency": "USD"},
                    )
                notify_mock.assert_not_called()
                latest = db_orders.get_order("FP-REF-RACE")
                self.assertEqual(latest["funpay_status"], "refunded")
                self.assertEqual(latest["status"], "pending")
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
                    won, _snap = db_orders.claim_completion_notification("FP-CLAIM-COMP")
                    with lock:
                        results.append(bool(won))

                threads = [threading.Thread(target=_worker) for _ in range(6)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=5)
                self.assertEqual(results.count(True), 1)
                self.assertEqual(results.count(False), 5)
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
                    notifications._send_manual_check_alert_once(rec, "timeout")
                row = db_orders.get_order("FP-MAN-ALERT")
                self.assertFalse(row.get("manual_check_alert_sent"))

                sent = []
                rt.STATE.bot = SimpleNamespace(
                    send_message=lambda cid, text, **kw: sent.append((cid, text))
                )
                with mock.patch.object(
                    notifications, "load_config", return_value={"notification_chat_id": "12345"}
                ):
                    notifications._send_manual_check_alert_once(dict(row), "timeout")
                    notifications._send_manual_check_alert_once(dict(row), "timeout")
                self.assertEqual(len(sent), 1)
                self.assertTrue(db_orders.get_order("FP-MAN-ALERT").get("manual_check_alert_sent"))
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
                        "_panel_api_json",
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
                    ok = refunds._attempt_panel_cancel_after_funpay_refund(rec, source="funpay_refund")
                self.assertFalse(ok)
        finally:
            rt.PATHS.db_path = orig_db

    def test_timeout_and_rate_limited_are_soft_status_and_batch_transport_errors(self):
        from src.storage import db

        self.assertIn("timeout", orders._SOFT_STATUS_ERRORS)
        self.assertIn("rate_limited", orders._SOFT_STATUS_ERRORS)
        self.assertTrue(orders._is_batch_transport_error("timeout"))
        self.assertTrue(orders._is_batch_transport_error("rate_limited"))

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
                        "_fetch_single_order_status",
                        return_value={"ok": False, "error": err_code, "detail": f"transient {err_code}"},
                    ):
                        orders._sync_single_order_status(mock.MagicMock(), row)
                    after = storage.get_order_data("FP-SOFT-ERR")
                    self.assertEqual(after["status"], "pending")
                    self.assertEqual(after["status_last_error"], err_code)
                    row = after
        finally:
            rt.PATHS.db_path = orig_db

    def test_check_pending_orders_batch_stops_mid_chunk_when_running_cleared(self):
        from src.storage import db

        orig_db = rt.PATHS.db_path
        orig_running = rt.STATE.running
        rt.STATE.stop_event.clear()
        rt.STATE.running = True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-STOP-1",
                            "chat_id": 100,
                            "id_zakaz": 801,
                            "panel_order_id": 801,
                            "service_number": 1,
                            "status": "pending",
                            "funpay_status": "open",
                        },
                        {
                            "order_id": "FP-STOP-2",
                            "chat_id": 100,
                            "id_zakaz": 802,
                            "panel_order_id": 802,
                            "service_number": 1,
                            "status": "pending",
                            "funpay_status": "open",
                        },
                    ]
                )
                applied_ids = []

                def apply_and_stop(cardinal_arg, order_row, result, **_kwargs):
                    applied_ids.append(order_row["order_id"])
                    rt.STATE.running = False
                    rt.STATE.stop_event.set()

                with (
                    mock.patch.object(
                        orders,
                        "_fetch_batch_order_status",
                        return_value={
                            "ok": True,
                            "entries": {
                                "801": {"status": "Completed", "remains": 0, "charge": 1.0},
                                "802": {"status": "Completed", "remains": 0, "charge": 1.0},
                            },
                        },
                    ),
                    mock.patch.object(orders, "_apply_status_result", side_effect=apply_and_stop),
                ):
                    orders._check_pending_orders_batch(mock.MagicMock())

                self.assertEqual(len(applied_ids), 1)
        finally:
            rt.STATE.stop_event.clear()
            rt.STATE.running = orig_running
            rt.PATHS.db_path = orig_db

    def test_apply_status_result_ignores_stale_sequence_and_completed_rollback(self):
        from src.storage import db

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                storage.upsert_order_data(
                    77,
                    "FP-MONO-1",
                    9001,
                    "pending",
                    100.0,
                    "https://t.me/test",
                    100,
                    1,
                )
                row = storage.get_order_data("FP-MONO-1")
                with mock.patch.object(orders, "_send_completion_notification_if_needed"):
                    orders._apply_status_result(
                        mock.MagicMock(),
                        row,
                        {"ok": True, "status": "completed", "charge": 1.0, "remains": 0},
                    )
                    after_done = storage.get_order_data("FP-MONO-1")
                    self.assertEqual(after_done["status"], "completed")
                    self.assertEqual(after_done["progress_percent"], 100)

                    # Delayed pending result (direct call & stale sequence) must not revert completed
                    orders._apply_status_result(
                        mock.MagicMock(),
                        dict(after_done),
                        {"ok": True, "status": "pending", "charge": 1.0, "remains": 80},
                    )
                    stale_seq = max(0, int(after_done.get("status_applied_seq") or 1) - 1)
                    orders._apply_status_result(
                        mock.MagicMock(),
                        dict(after_done),
                        {"ok": True, "status": "pending", "charge": 1.0, "remains": 80},
                        request_seq=stale_seq,
                    )
                    stored = storage.get_order_data("FP-MONO-1")
                    self.assertEqual(stored["status"], "completed")
                    self.assertEqual(stored["progress_percent"], 100)
                    self.assertEqual(stored["done_quantity"], 100)

                    # Explicit refill transition remains allowed
                    orders._apply_status_result(
                        mock.MagicMock(),
                        dict(stored),
                        {"ok": True, "status": "pending", "charge": 1.0, "remains": 25},
                        allow_completed_regression=True,
                    )
                    refilled = storage.get_order_data("FP-MONO-1")
                    self.assertEqual(refilled["status"], "pending")
                    self.assertEqual(refilled["progress_percent"], 75)
        finally:
            rt.PATHS.db_path = orig_db

    def test_concurrent_status_polling_does_not_overwrite_newer_completed_result(self):
        from src.storage import db

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                storage.upsert_order_data(
                    77,
                    "FP-RACE-1",
                    9002,
                    "pending",
                    100.0,
                    "https://t.me/test",
                    100,
                    1,
                )
                row = storage.get_order_data("FP-RACE-1")
                entered_slow = threading.Event()
                release_slow = threading.Event()

                def slow_fetch(service_number, panel_order_id):
                    entered_slow.set()
                    release_slow.wait(timeout=5)
                    return {"ok": True, "status": "pending", "charge": 1.0, "remains": 80}

                def fast_batch(service_number, order_ids):
                    return {
                        "ok": True,
                        "entries": {"9002": {"status": "Completed", "charge": 1.0, "remains": 0}},
                    }

                cardinal = mock.MagicMock()
                with (
                    mock.patch.object(orders, "_fetch_single_order_status", side_effect=slow_fetch),
                    mock.patch.object(orders, "_fetch_batch_order_status", side_effect=fast_batch),
                    mock.patch.object(orders, "_send_completion_notification_if_needed"),
                ):
                    t_slow = threading.Thread(
                        target=orders._sync_single_order_status,
                        args=(cardinal, dict(row)),
                        kwargs={"background_sync": True},
                    )
                    t_slow.start()
                    self.assertTrue(entered_slow.wait(timeout=5))

                    orders._check_pending_orders_batch(cardinal)
                    after_fast = storage.get_order_data("FP-RACE-1")
                    self.assertEqual(after_fast["status"], "completed")
                    self.assertEqual(after_fast["progress_percent"], 100)

                    release_slow.set()
                    t_slow.join(timeout=5)

                final = storage.get_order_data("FP-RACE-1")
                self.assertEqual(final["status"], "completed")
                self.assertEqual(final["progress_percent"], 100)
                self.assertEqual(final["done_quantity"], 100)
        finally:
            rt.PATHS.db_path = orig_db

    def test_persist_created_order_records_rolls_back_atomically_on_second_step_failure(self):
        from src.core import engine, panel_submission_store
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                claimed, reason, _ = db_orders.claim_order_for_panel_submission(
                    "FP-ROLLBACK-1",
                    saved_link="https://t.me/rollback",
                    service_number=1,
                    seed_fields={"chat_id": 77, "quantity": 100, "summa": 50.0},
                )
                self.assertTrue(claimed)
                self.assertEqual(reason, "claimed")

                with (
                    mock.patch.object(
                        db_orders,
                        "_update_order_fields_on_conn",
                        side_effect=RuntimeError("simulated second step failure"),
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    panel_submission_store.persist_created_order_records(
                        77,
                        "FP-ROLLBACK-1",
                        9901,
                        "https://t.me/rollback",
                        100,
                        1,
                        50.0,
                        False,
                        None,
                    )

                row = db_orders.get_order("FP-ROLLBACK-1")
                self.assertIsNotNone(row)
                self.assertIsNone(row.get("panel_order_id"))
                self.assertIsNone(row.get("id_zakaz"))
                self.assertEqual(row["status_stop_reason"], "panel_add_in_flight")
                self.assertEqual(row["panel_status"], "manual_check")
                self.assertEqual(row["buyer_flow_state"], engine.BUYER_STATE_FAILED)
        finally:
            rt.PATHS.db_path = orig_db

    def test_batch_status_error_falls_back_to_single_sync_on_unsupported_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_running = rt.STATE.running
            try:
                rt.STATE.running = True
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(
                        orders,
                        "_fetch_batch_order_status",
                        return_value={"ok": False, "error": "unsupported_action", "detail": "disabled"},
                    ),
                    mock.patch.object(
                        orders,
                        "_fetch_single_order_status",
                        return_value={"ok": True, "status": "completed", "charge": 5.0, "currency": "RUB", "remains": 0},
                    ) as single_mock,
                    mock.patch.object(orders, "_send_completion_notification_if_needed"),
                ):
                    storage.save_orders_data(
                        [
                            {
                                "order_id": "FP-BATCH-FB",
                                "chat_id": 100,
                                "id_zakaz": 888,
                                "panel_order_id": 888,
                                "service_number": 1,
                                "status": "pending",
                                "summa": 50.0,
                                "quantity": 100,
                                "funpay_status": "open",
                            }
                        ]
                    )
                    orders._check_pending_orders_batch(SimpleNamespace())
                    single_mock.assert_called_once_with(1, 888)
                    row = storage.get_order_data("FP-BATCH-FB")
                    self.assertEqual(row["status"], "completed")
            finally:
                rt.STATE.running = orig_running

    def test_batch_status_auth_error_skips_single_sync_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_running = rt.STATE.running
            try:
                rt.STATE.running = True
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(
                        orders,
                        "_fetch_batch_order_status",
                        return_value={"ok": False, "error": "invalid_api_key", "detail": "bad key"},
                    ),
                    mock.patch.object(orders, "_fetch_single_order_status") as single_auth_mock,
                ):
                    storage.save_orders_data(
                        [
                            {
                                "order_id": "FP-BATCH-AUTH",
                                "chat_id": 100,
                                "id_zakaz": 889,
                                "panel_order_id": 889,
                                "service_number": 1,
                                "status": "pending",
                                "funpay_status": "open",
                            }
                        ]
                    )
                    orders._check_pending_orders_batch(SimpleNamespace())
                    single_auth_mock.assert_not_called()
            finally:
                rt.STATE.running = orig_running

    def test_order_ref_lookup_scopes_to_caller_on_panel_id_collision(self):
        from src.core import buyer_state

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {"order_id": "FP-BUYER-1", "buyer_id": 101, "chat_id": 1001, "panel_order_id": 777, "id_zakaz": 777},
                        {"order_id": "FP-BUYER-2", "buyer_id": 202, "chat_id": 2002, "panel_order_id": 777, "id_zakaz": 777},
                    ]
                )
                self.assertIsNone(orders._find_order_by_any_order_ref("777"))
                scoped = orders._find_order_by_any_order_ref(
                    "777",
                    buyer_id=101,
                    buyer_chat_id=1001,
                    access_checker=buyer_state._buyer_can_access_order,
                )
                self.assertIsNotNone(scoped)
                self.assertEqual(scoped["order_id"], "FP-BUYER-1")

    def test_manual_check_alert_skips_when_unclaimed_even_without_snapshot(self):
        from src.services import notifications
        from src.storage import db_orders

        sent = []
        fake_bot = SimpleNamespace(send_message=lambda cid, text, **kw: sent.append((cid, text)))
        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch.object(notifications, "load_config", return_value={"notification_chat_id": 123}),
            mock.patch.object(db_orders, "claim_manual_check_alert", return_value=(False, None)),
        ):
            notifications._send_manual_check_alert_once({"order_id": "FP-MISS", "manual_check_alert_sent": False}, "err")
        self.assertEqual(sent, [])

    def test_start_notification_charge_skips_panel_errors(self):
        from src.services import notifications

        with (
            mock.patch.object(notifications, "_validate_api_key_for_action", return_value=None),
            mock.patch.object(
                notifications,
                "_panel_api_json",
                return_value=(SimpleNamespace(status_code=200), {"error": "Pending charge unavailable"}, "", False),
            ),
            mock.patch.object(notifications, "update_order_charge_and_net") as update_charge_mock,
        ):
            res = notifications._fetch_start_notification_charge(
                "FP-NOCHARGE", 111, "https://p.example/api/v2", "k", 100.0, 1
            )
        self.assertEqual(res, (None, None, None, None, None))
        update_charge_mock.assert_not_called()

    def test_partial_panel_status_marks_failed_and_alerts_once(self):
        from src.core import buyer_messages

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "_send_manual_check_alert_once") as alert_mock,
                mock.patch("src.services.currency.get_rate_to_rub", return_value=1.0),
            ):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-PARTIAL-1",
                            "chat_id": 100,
                            "id_zakaz": 606,
                            "panel_order_id": 606,
                            "service_number": 1,
                            "status": "pending",
                            "summa": 100.0,
                            "quantity": 100,
                            "funpay_status": "open",
                        }
                    ]
                )
                rec = storage.get_order_data("FP-PARTIAL-1")
                orders._apply_status_result(
                    SimpleNamespace(),
                    rec,
                    {"ok": True, "status": "partial", "charge": 10.0, "currency": "RUB", "remains": 40},
                )
                stored = storage.get_order_data("FP-PARTIAL-1")
                self.assertEqual(stored["buyer_flow_state"], engine.BUYER_STATE_FAILED)
                alert_mock.assert_called_once()
                self.assertEqual(buyer_messages._buyer_status_label(stored), "выполнен частично (требует проверки)")

    def test_notifications_unknown_charge_formats_pending_cost_note(self):
        from src.services import notifications

        sent_bot = []
        fake_bot = SimpleNamespace(send_message=lambda cid, text, **kw: sent_bot.append((cid, text)))
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            with (
                mock.patch.object(notifications, "load_config", return_value={"notification_chat_id": "999"}),
                mock.patch.object(
                    notifications,
                    "_fetch_start_notification_charge",
                    return_value=(None, None, None, None, None),
                ),
                mock.patch.object(
                    notifications,
                    "get_order_data",
                    return_value={"order_id": "FP-NO-CH", "buyer_username": "alice", "spent": 0.0},
                ),
            ):
                notifications.send_order_started_notification(
                    SimpleNamespace(
                        account=SimpleNamespace(get_order=lambda oid: SimpleNamespace(buyer_username="alice")),
                        telegram=SimpleNamespace(bot=fake_bot),
                    ),
                    "FP-NO-CH",
                    321,
                    "https://panel.example/api/v2",
                    "KEY12345",
                    150.0,
                    1000,
                    service_number=1,
                )
        finally:
            rt.STATE.bot = orig_bot

        self.assertEqual(len(sent_bot), 1)
        self.assertIn("стоимость уточняется", sent_bot[0][1])
        self.assertIn("Профит: уточняется", sent_bot[0][1])
        self.assertNotIn("0.00 RUB", sent_bot[0][1])

    def test_panel_status_without_currency_defaults_to_order_currency(self):
        from src.core import panel_status_parser
        from src.storage import db, db_orders

        entry = {"status": "Completed", "charge": "25.00"}
        parsed = panel_status_parser._build_status_result_from_entry(entry)
        self.assertTrue(parsed["ok"])
        self.assertIsNone(parsed["currency"])
        self.assertEqual(parsed["charge"], "25.00")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                db_orders.upsert_order_dict(
                    {
                        "order_id": "ORD-RUB-1",
                        "summa": 50.0,
                        "currency": "RUB",
                        "service_number": 1,
                        "status": "pending",
                    }
                )
                rec = db_orders.get_order("ORD-RUB-1")
                fake_cardinal = SimpleNamespace(account=None, send_message=mock.MagicMock())
                orders._apply_status_result(fake_cardinal, rec, parsed)
                updated = db_orders.get_order("ORD-RUB-1")
                self.assertEqual(updated["currency"], "RUB")
                self.assertEqual(updated["spent"], 25.0)
                self.assertEqual(updated["chistota"], 25.0)

    def test_notifications_charge_handles_missing_currency_without_name_error(self):
        import os

        from src.core import panel_balances
        from src.services import notifications
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "test.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                db_orders.upsert_order(
                    chat_id=10,
                    order_id="TEST_NO_CURR",
                    panel_order_id=555,
                    status="pending",
                    chistota=0.0,
                    customer_url="https://example.com",
                    quantity=10,
                    service_number=1,
                    currency="USD",
                )
                with (
                    mock.patch.object(
                        notifications,
                        "_panel_api_json",
                        return_value=(None, {"status": "Completed", "charge": "5.0"}, "", False),
                    ),
                    mock.patch.object(
                        panel_balances,
                        "get_cached_service_balance",
                        return_value={"currency": "USD"},
                    ),
                ):
                    spent, cur, _spent_rub, _fx_rate, _net = notifications._fetch_start_notification_charge(
                        order_id_funpay="TEST_NO_CURR",
                        panel_order_id=555,
                        api_url="https://panel.example/api/v2",
                        api_key="valid_api_key_12345",
                        lot_price=500.0,
                        service_number=1,
                    )
                    self.assertEqual(spent, 5.0)
                    self.assertEqual(cur, "USD")

    def test_orders_status_apply_prefers_panel_currency_over_default_rub(self):
        import os

        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "test.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                db_orders.upsert_order(
                    chat_id=10,
                    order_id="TEST_CUR_ORDER",
                    panel_order_id=123,
                    status="pending",
                    chistota=0.0,
                    customer_url="https://example.com",
                    quantity=10,
                    service_number=2,
                    currency="RUB",
                )
                fake_c = SimpleNamespace(account=SimpleNamespace(), telegram=SimpleNamespace())
                order_rec = db_orders.get_order("TEST_CUR_ORDER")
                result = {"status": "Completed", "charge": "2.5"}
                with (
                    mock.patch.object(orders, "get_cached_service_balance", return_value={"currency": "USD"}),
                    mock.patch.object(orders, "compute_order_profit_rub", wraps=currency.compute_order_profit_rub) as profit_spy,
                ):
                    orders._apply_status_result(fake_c, order_rec, result)
                    self.assertTrue(profit_spy.called)
                    call_currency = profit_spy.call_args[0][2]
                    self.assertEqual(call_currency, "USD")

    def test_retry_pending_completion_notifications_delivers_after_transient_send_failure(self):
        import os

        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "test.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                db_orders.upsert_order(
                    chat_id=777,
                    order_id="FP-COMP-RETRY",
                    panel_order_id=901,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/ch",
                    quantity=100,
                    service_number=1,
                    funpay_status="open",
                )
                db_orders.upsert_order(
                    chat_id=778,
                    order_id="FP-COMP-CLOSED",
                    panel_order_id=902,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/ch",
                    quantity=100,
                    service_number=1,
                    funpay_status="closed",
                )
                db_orders.upsert_order(
                    chat_id=779,
                    order_id="FP-COMP-REF",
                    panel_order_id=903,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/ch",
                    quantity=100,
                    service_number=1,
                    funpay_status="refunded",
                )

                state = rt.AppState(running=True)
                sent = []
                should_fail = True

                def fake_send(cid, text):
                    if should_fail:
                        raise RuntimeError("temporary FunPay error")
                    sent.append((cid, text))
                    return [SimpleNamespace(id=1)]

                fake_c = SimpleNamespace(send_message=fake_send)

                delivered_1 = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=100.0
                )
                self.assertEqual(delivered_1, 0)
                self.assertFalse(db_orders.get_order("FP-COMP-RETRY")["completed_notification_sent"])
                self.assertEqual(state.completion_notify_retries["FP-COMP-RETRY"]["attempts"], 1)

                # Before backoff expires, no retry should happen even if sending would succeed.
                should_fail = False
                delivered_early = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=110.0
                )
                self.assertEqual(delivered_early, 0)
                self.assertEqual(sent, [])

                # After backoff expires, notification is delivered once and state is cleared.
                delivered_2 = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=170.0
                )
                self.assertEqual(delivered_2, 1)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][0], 777)
                self.assertTrue(db_orders.get_order("FP-COMP-RETRY")["completed_notification_sent"])
                self.assertNotIn("FP-COMP-RETRY", state.completion_notify_retries)

                # Subsequent pass must not duplicate.
                delivered_3 = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=500.0
                )
                self.assertEqual(delivered_3, 0)
                self.assertEqual(len(sent), 1)

    def test_retry_pending_completion_notifications_respects_max_retry_attempts(self):
        import os

        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "test.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                db_orders.upsert_order(
                    chat_id=888,
                    order_id="FP-COMP-MAX",
                    panel_order_id=904,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/ch",
                    quantity=100,
                    service_number=1,
                    funpay_status="open",
                )
                state = rt.AppState(running=True)
                attempts_seen = 0

                def always_fail(cid, text):
                    nonlocal attempts_seen
                    attempts_seen += 1
                    raise RuntimeError("persistent error")

                fake_c = SimpleNamespace(send_message=always_fail)
                now_ts = 0.0
                for _ in range(orders.COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS + 3):
                    orders._retry_pending_completion_notifications(
                        fake_c, app_state=state, now_monotonic=now_ts
                    )
                    now_ts += orders.COMPLETION_NOTIFY_RETRY_MAX_SECONDS + 10.0

                self.assertEqual(attempts_seen, orders.COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS)
                self.assertFalse(db_orders.get_order("FP-COMP-MAX")["completed_notification_sent"])

    def test_apply_status_result_distinguishes_unknown_charge_from_explicit_zero_and_preserves_prior(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "_send_completion_notification_if_needed"),
                mock.patch("src.services.currency.get_rate_to_rub", return_value=1.0),
            ):
                # 1) Missing charge marks charge_known=False and does NOT inflate chistota
                db_orders.upsert_order(
                    100, "FP-UNK-CH", 701, "pending", 200.0, "https://t.me/a", 100, 1, funpay_status="open"
                )
                orders._apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-UNK-CH"),
                    {"ok": True, "status": "completed", "charge": None, "currency": "RUB", "remains": 0},
                )
                unk = storage.get_order_data("FP-UNK-CH")
                self.assertFalse(unk.get("charge_known"))
                self.assertIsNone(unk.get("spent_rub"))
                self.assertEqual(unk.get("chistota"), 0.0)

                # 2) Subsequent poll missing charge preserves prior recorded charge
                db_orders.upsert_order(
                    100, "FP-KEEP-CH", 702, "pending", 200.0, "https://t.me/b", 100, 1, funpay_status="open"
                )
                orders._apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-KEEP-CH"),
                    {"ok": True, "status": "pending", "charge": "15.0", "currency": "RUB", "remains": 50},
                )
                orders._apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-KEEP-CH"),
                    {"ok": True, "status": "completed", "charge": None, "currency": "RUB", "remains": 0},
                )
                kept = storage.get_order_data("FP-KEEP-CH")
                self.assertTrue(kept.get("charge_known"))
                self.assertAlmostEqual(kept["spent"], 15.0)
                self.assertAlmostEqual(kept["spent_rub"], 15.0)
                self.assertAlmostEqual(kept["chistota"], 185.0)

                # 3) Explicit zero charge records charge_known=True and full net profit
                db_orders.upsert_order(
                    100, "FP-ZERO-CH", 703, "pending", 200.0, "https://t.me/c", 100, 1, funpay_status="open"
                )
                orders._apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-ZERO-CH"),
                    {"ok": True, "status": "completed", "charge": "0", "currency": "RUB", "remains": 0},
                )
                zero = storage.get_order_data("FP-ZERO-CH")
                self.assertTrue(zero.get("charge_known"))
                self.assertAlmostEqual(zero["spent"], 0.0)
                self.assertAlmostEqual(zero["spent_rub"], 0.0)
                self.assertAlmostEqual(zero["chistota"], 200.0)

    def test_completion_notification_stays_unmarked_during_sending_and_recovers_after_lease_expiry(self):
        import os

        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "test.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                db_orders.upsert_order(
                    chat_id=555,
                    order_id="FP-LEASE-CRASH",
                    panel_order_id=990,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/ch",
                    quantity=100,
                    service_number=1,
                    funpay_status="open",
                )

                # Simulate crash immediately after claim (before send_message completes)
                won, _snap = db_orders.claim_completion_notification(
                    "FP-LEASE-CRASH", lease_seconds=60.0, now_ts=1000.0
                )
                self.assertTrue(won)
                after_claim = db_orders.get_order("FP-LEASE-CRASH")
                self.assertFalse(after_claim["completed_notification_sent"])
                self.assertEqual(after_claim["completion_notify_state"], "sending")

                # Active lease blocks concurrent re-claim
                second_win, _ = db_orders.claim_completion_notification(
                    "FP-LEASE-CRASH", lease_seconds=60.0, now_ts=1020.0
                )
                self.assertFalse(second_win)

                # Simulate expired lease and run recovery retry loop
                db_orders.update_order_fields("FP-LEASE-CRASH", completion_notify_lease_until=1.0)
                sent = []
                def send(cid, text):
                    sent.append((cid, text))
                    return [SimpleNamespace(id=1)]

                fake_c = SimpleNamespace(send_message=send)
                state = rt.AppState(running=True)

                delivered = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=10.0
                )
                self.assertEqual(delivered, 1)
                self.assertEqual(len(sent), 1)
                final = db_orders.get_order("FP-LEASE-CRASH")
                self.assertTrue(final["completed_notification_sent"])
                self.assertEqual(final["completion_notify_state"], "sent")

    def test_welcome_prompt_retry_delivers_pending_and_clears_if_buyer_already_progressed(self):
        import os

        from src.core import engine
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "test.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                state = rt.AppState(running=True)
                should_fail = True
                sent = []

                def fake_send(cid, text):
                    if should_fail:
                        raise RuntimeError("FunPay chat send temporary failure")
                    sent.append((cid, text))
                    return [SimpleNamespace(id=1)]

                fake_c = SimpleNamespace(send_message=fake_send)
                db_orders.upsert_order(
                    505,
                    "FP-WELCOME-1",
                    None,
                    "pending",
                    0.0,
                    "",
                    100,
                    1,
                    funpay_status="open",
                    buyer_flow_state=engine.BUYER_STATE_WAITING_LINK,
                    welcome_prompt_pending=True,
                    welcome_prompt_sent=False,
                )

                with mock.patch.object(
                    orders,
                    "load_config",
                    return_value={"messages": {"after_payment": "Send link for #{order_id_funpay}"}},
                ):
                    self.assertEqual(orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=10.0), 0)
                    self.assertTrue(db_orders.get_order("FP-WELCOME-1").get("welcome_prompt_pending"))

                    # Retry succeeds once FunPay recovers after backoff, and subsequent pass does not duplicate
                    should_fail = False
                    delivered = orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=100.0)
                    self.assertEqual(delivered, 1)
                    self.assertEqual(len(sent), 1)
                    self.assertIn("FP-WELCOME-1", sent[0][1])
                    rec_after = db_orders.get_order("FP-WELCOME-1")
                    self.assertFalse(rec_after.get("welcome_prompt_pending"))
                    self.assertTrue(rec_after.get("welcome_prompt_sent"))

                    self.assertEqual(orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=500.0), 0)
                    self.assertEqual(len(sent), 1)

                    # If buyer already moved past waiting_link, pending flag clears without sending
                    db_orders.upsert_order(
                        506,
                        "FP-WELCOME-MOVED",
                        None,
                        "pending",
                        0.0,
                        "",
                        100,
                        1,
                        funpay_status="open",
                        buyer_flow_state=engine.BUYER_STATE_WAITING_CONFIRM,
                        welcome_prompt_pending=True,
                        welcome_prompt_sent=False,
                    )
                    self.assertEqual(orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=600.0), 0)
                    self.assertEqual(len(sent), 1)
                    self.assertFalse(db_orders.get_order("FP-WELCOME-MOVED").get("welcome_prompt_pending"))

    def test_status_polling_blocks_orders_when_panel_uid_mismatches_slot(self):
        from src.storage import db_orders

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "autosmm.db"
            cfg_path = tmp_dir / "auto_lots.json"
            bak_path = tmp_dir / "auto_lots.json.bak"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
            ):
                storage.save_config(
                    {
                        "services": {
                            "2": {
                                "name": "Replacement #2",
                                "api_url": "https://newpanel.example/api/v2",
                                "api_key": "NEWKEY12345",
                                "panel_uid": "pnl_new_panel_2",
                            }
                        },
                        "lot_mapping": {},
                    }
                )
                db_orders.upsert_order(
                    701,
                    "FP-MISMATCH-BATCH",
                    5501,
                    "pending",
                    10.0,
                    "https://t.me/test1",
                    100,
                    2,
                    funpay_status="open",
                    panel_uid="pnl_old_panel_2",
                )
                db_orders.upsert_order(
                    702,
                    "FP-MISMATCH-SINGLE",
                    5502,
                    "pending",
                    10.0,
                    "https://t.me/test2",
                    100,
                    2,
                    funpay_status="open",
                    panel_uid="pnl_old_panel_2",
                )
                fake_c = SimpleNamespace()
                with (
                    mock.patch.object(orders, "_fetch_batch_order_status") as batch_mock,
                    mock.patch.object(orders, "_fetch_single_order_status") as single_mock,
                    mock.patch.object(orders, "_send_manual_check_alert_once") as alert_mock,
                ):
                    orders._check_pending_orders_batch(fake_c)
                    batch_mock.assert_not_called()
                    orders._sync_single_order_status(fake_c, db_orders.get_order("FP-MISMATCH-SINGLE"))
                    single_mock.assert_not_called()

                self.assertEqual(alert_mock.call_count, 2)
                for oid in ("FP-MISMATCH-BATCH", "FP-MISMATCH-SINGLE"):
                    stored = db_orders.get_order(oid)
                    self.assertEqual(stored["status"], "unknown")
                    self.assertEqual(stored["panel_status"], "manual_check")
                    self.assertEqual(stored["status_stop_reason"], "panel_mismatch")

    def test_terminal_panel_errors_fail_and_canceled_alert_seller_without_refund(self):
        from src.storage import db_orders

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "autosmm.db"
            cfg_path = tmp_dir / "auto_lots.json"
            bak_path = tmp_dir / "auto_lots.json.bak"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
            ):
                storage.save_config({"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "K1"}}})
                rec_fail = db_orders.upsert_order(
                    801,
                    "FP-TERM-FAIL",
                    9101,
                    "pending",
                    10.0,
                    "https://t.me/f1",
                    100,
                    1,
                    funpay_status="open",
                )
                rec_canceled = db_orders.upsert_order(
                    802,
                    "FP-TERM-CANCELED",
                    9102,
                    "pending",
                    10.0,
                    "https://t.me/f2",
                    100,
                    1,
                    funpay_status="open",
                )
                fake_c = SimpleNamespace(account=SimpleNamespace(refund=mock.Mock()))
                with mock.patch.object(orders, "_send_manual_check_alert_once") as alert_mock:
                    orders._apply_status_result(
                        fake_c,
                        dict(rec_fail),
                        {"ok": True, "status": "fail", "charge": None, "currency": None},
                        request_seq=10,
                    )
                    orders._apply_status_result(
                        fake_c,
                        dict(rec_canceled),
                        {"ok": True, "status": "canceled", "charge": None, "currency": None},
                        request_seq=11,
                    )
                fake_c.account.refund.assert_not_called()
                self.assertEqual(alert_mock.call_count, 2)
                self.assertIn("fail", alert_mock.call_args_list[0].args[1])
                self.assertIn("canceled", alert_mock.call_args_list[1].args[1])
                self.assertEqual(db_orders.get_order("FP-TERM-FAIL")["status"], "fail")
                self.assertEqual(db_orders.get_order("FP-TERM-CANCELED")["status"], "canceled")

    def test_backup_restore_syncs_status_seq_and_invalidates_in_flight_poll(self):
        from src.storage import backups, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "autosmm.db"
            cfg_path = tmp_dir / "auto_lots.json"
            bak_path = tmp_dir / "auto_lots.json.bak"
            links_path = tmp_dir / "valid_link.json"
            bdir = tmp_dir / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
                mock.patch.object(rt.PATHS, "backups_dir", str(bdir)),
            ):
                storage.save_config(
                    {"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "KEY123456"}}, "lot_mapping": {}}
                )
                storage.save_valid_links(["t.me"])
                rec = db_orders.upsert_order(
                    901,
                    "FP-RESTORE-SEQ",
                    100,
                    "pending",
                    10.0,
                    "https://t.me/test",
                    100,
                    1,
                    funpay_status="open",
                )

                entered_fetch = threading.Event()
                release_fetch = threading.Event()

                def _slow_fetch(_srv_num, _panel_oid):
                    entered_fetch.set()
                    release_fetch.wait(timeout=3.0)
                    return {"ok": True, "status": "completed", "charge": 5.0, "currency": "RUB"}

                fake_c = SimpleNamespace()
                worker_err = []

                def _run_poll():
                    try:
                        orders._sync_single_order_status(fake_c, dict(rec))
                    except Exception as exc:
                        worker_err.append(exc)

                th = threading.Thread(target=_run_poll)
                with mock.patch.object(orders, "_fetch_single_order_status", side_effect=_slow_fetch):
                    th.start()
                    self.assertTrue(entered_fetch.wait(timeout=2.0))

                    restore_payload = {
                        "autosmm_backup_version": 2,
                        "created_at": "2026-12-13 10:00:00",
                        "files": {
                            "auto_lots.json": storage.load_config(),
                            "valid_link.json": ["t.me"],
                        },
                        "orders": [
                            {
                                "order_id": "FP-RESTORE-SEQ",
                                "chat_id": 901,
                                "panel_order_id": 999,
                                "status": "pending",
                                "panel_status": "pending",
                                "funpay_status": "open",
                                "customer_url": "https://t.me/test",
                                "quantity": 100,
                                "service_number": 1,
                                "summa": 10.0,
                                "status_applied_seq": 500,
                            }
                        ],
                        "state": {},
                    }
                    ok, msg = backups._restore_backup_wrapper(restore_payload)
                    self.assertTrue(ok, msg)

                    release_fetch.set()
                    th.join(timeout=3.0)
                self.assertEqual(worker_err, [])

                # In-flight pre-restore response must NOT overwrite restored pending order
                after_inflight = db_orders.get_order("FP-RESTORE-SEQ")
                self.assertEqual(after_inflight["status"], "pending")
                self.assertEqual(after_inflight["id_zakaz"], 999)
                self.assertEqual(after_inflight["status_applied_seq"], 500)

                # Subsequent post-restore poll must get seq > 500 and apply cleanly
                with (
                    mock.patch.object(
                        orders,
                        "_fetch_single_order_status",
                        return_value={"ok": True, "status": "completed", "charge": 6.0, "currency": "RUB"},
                    ),
                    mock.patch.object(orders, "_send_completion_notification_if_needed"),
                ):
                    orders._sync_single_order_status(fake_c, db_orders.get_order("FP-RESTORE-SEQ"))

                after_fresh = db_orders.get_order("FP-RESTORE-SEQ")
                self.assertEqual(after_fresh["status"], "completed")
                self.assertGreater(after_fresh["status_applied_seq"], 500)

