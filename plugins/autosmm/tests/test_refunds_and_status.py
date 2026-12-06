"""Domain tests for FunPay refund protection, terminal status guards, and panel cancellation."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import engine, funpay_sync, panel_submission_store, refunds
from src.storage import db, db_orders, storage


class RefundsAndStatusTests(unittest.TestCase):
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
                self.assertEqual(rec["chat_id"], "users-123-456")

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
                self.assertEqual(rec_after["funpay_status"], "refunded")
                self.assertAlmostEqual(rec_after["chistota"], -15.0)

                res = funpay_sync._apply_funpay_status_update(
                    "FPSTRCHAT",
                    rec_after,
                    "open",
                    checked_at="check-1",
                    source="test",
                    refund_source="test",
                )
                self.assertEqual(res["funpay_status"], "refunded")
                self.assertEqual(db_orders.get_order("FPSTRCHAT")["funpay_status"], "refunded")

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
                self.assertFalse(funpay_sync._sync_funpay_status_from_event(None, wrong_chat_msg))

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
                self.assertEqual(row["buyer_flow_state"], engine.BUYER_STATE_REFUNDED)
                self.assertEqual(row["panel_status"], "canceled")
                self.assertEqual(row["status"], "canceled")

    def test_funpay_sync_blocks_closed_regression_after_partial_refund(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.upsert_order_data(
                    10, "FP-PR-LOCK", 901, "pending", 100.0, "https://t.me/test", 100, 1, funpay_status="open"
                )
                row = storage.get_order_data("FP-PR-LOCK")
                funpay_sync._apply_funpay_status_update(
                    "FP-PR-LOCK",
                    row,
                    "partially_refunded",
                    checked_at="2026-01-01 00:01:00",
                    source="poll",
                    refund_source="funpay_order",
                )
                row_after_partial = storage.get_order_data("FP-PR-LOCK")
                self.assertEqual(row_after_partial["funpay_status"], "partially_refunded")

                funpay_sync._apply_funpay_status_update(
                    "FP-PR-LOCK",
                    row_after_partial,
                    "closed",
                    checked_at="2026-01-01 00:02:00",
                    source="poll",
                    refund_source="funpay_order",
                )
                self.assertEqual(storage.get_order_data("FP-PR-LOCK")["funpay_status"], "partially_refunded")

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
                    "_attempt_panel_cancel_after_funpay_refund",
                    side_effect=lambda order, source="": cancel_calls.append((order["order_id"], source)) or True,
                ):
                    def worker():
                        barrier.wait(timeout=5)
                        funpay_sync._apply_funpay_status_update(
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
                self.assertEqual(len(cancel_calls), 1)
                self.assertEqual(storage.get_order_data("FP-PR-RACE")["funpay_status"], "refunded")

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
                mock.patch("src.core.refunds._send_buyer_message") as mock_send_buyer,
                mock.patch("src.core.refunds._send_admin_order_alert") as mock_alert,
            ):
                refunds.refund_order(
                    c,
                    order_id_funpay=order_id,
                    buyer_chat_id=111,
                    reason="Test cancel",
                )
                c.account.refund.assert_called_once_with(order_id)
                with rt.STATE.context_lock:
                    self.assertNotIn(order_id, rt.STATE.waiting_for_link)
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
            res = refunds._attempt_panel_cancel_after_funpay_refund(order_record)
            self.assertFalse(res)
            mock_claim.assert_not_called()


if __name__ == "__main__":
    unittest.main()
