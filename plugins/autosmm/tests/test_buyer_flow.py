import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import (
    buyer_commands,
    buyer_flow,
    buyer_messages,
    buyer_recovery,
    buyer_state,
    engine,
    panel_submission,
    panel_submission_outcomes,
    panel_submission_store,
)
from src.storage import storage


class BuyerFlowTests(unittest.TestCase):
    def test_concurrent_upsert_buyer_flow_order_record_preserves_all_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data([])
                errors = []

                def writer(idx: int) -> None:
                    try:
                        buyer_state._upsert_buyer_flow_order_record(
                            chat_id=1000 + idx,
                            buyer_id=2000 + idx,
                            buyer_username=f"user_{idx}",
                            order_id_funpay=f"FP{idx}",
                            lot_title=f"Lot {idx}",
                            order_price=50 + idx,
                            order_amount=1,
                            service_id=10 + idx,
                            real_amount=100 + idx,
                            service_number=1,
                        )
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

                self.assertEqual(errors, [])
                orders = storage.load_orders_data()
                self.assertEqual(len(orders), 12)
                for idx in range(12):
                    record = storage.get_order_data(f"FP{idx}")
                    self.assertIsNotNone(record)
                    self.assertEqual(record["buyer_flow_state"], engine.BUYER_STATE_WAITING_LINK)
                    self.assertEqual(record["total_quantity"], 100 + idx)

    def test_block_fallback_and_refund_persists_decision_and_triggers_refund(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(panel_submission_outcomes, "refund_order") as mock_refund,
            ):
                storage.save_orders_data([{"order_id": "FP77", "funpay_status": "open"}])
                dummy_cardinal = SimpleNamespace()
                panel_submission_outcomes.block_fallback_and_refund(
                    dummy_cardinal,
                    "FP77",
                    555,
                    1,
                    "service_inactive",
                    "fallback_disabled",
                    detailed_reason="Fallback disabled",
                    bot_action="stopped",
                    log_manual_check=True,
                )

                stored = storage.get_order_data("FP77")
                self.assertFalse(stored["fallback_used"])
                self.assertEqual(stored["fallback_reason"], "fallback_disabled")
                mock_refund.assert_called_once()
                self.assertEqual(mock_refund.call_args.args[:3], (dummy_cardinal, "FP77", 555))

    def test_transition_waiting_state_updates_runtime_and_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            waiting = {}
            selection = {}
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(Path(tmp) / "valid_link.json")),
                mock.patch.object(rt.STATE, "waiting_for_link", waiting),
                mock.patch.object(rt.STATE, "buyer_order_selection", selection),
            ):
                storage.save_orders_data([{"order_id": "FP88", "funpay_status": "open"}])
                ctx = {"order_id_funpay": "FP88", "buyer_id": 42, "chat_id": 777}
                buyer_state._transition_waiting_state(
                    ctx, "FP88", 42, 777, engine.BUYER_STATE_WAITING_CONFIRM, saved_link_marker="https://t.me/test"
                )
                self.assertIn("FP88", waiting)
                self.assertEqual(selection, {"buyer:42": "FP88"})
                self.assertEqual(storage.get_order_data("FP88")["saved_link"], "https://t.me/test")

                buyer_state._transition_waiting_state(
                    ctx, "FP88", 42, 777, engine.BUYER_STATE_LINK_PAUSED, saved_link_marker=None, select_order=False
                )
                self.assertEqual(selection, {})
                self.assertIsNone(storage.get_order_data("FP88").get("saved_link"))
                self.assertEqual(storage.get_order_data("FP88")["buyer_flow_state"], engine.BUYER_STATE_LINK_PAUSED)

    def test_fallback_timeout_routes_to_manual_check_without_refund(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            waiting = {}
            selection = {}
            cfg = {
                "fallback_enabled": True,
                "notification_chat_id": 999,
                "services": {
                    "1": {"api_url": "https://p1.example/api/v2", "api_key": "k1", "name": "P1"},
                    "2": {"api_url": "https://p2.example/api/v2", "api_key": "k2", "name": "P2"},
                },
                "lot_mapping": {
                    "lot_1": {
                        "name": "Lot 1",
                        "service_id": 55,
                        "service_number": 1,
                        "fallback_service_id": 202,
                        "fallback_service_number": 2,
                    }
                },
            }
            send_calls = []

            def fake_send(**kwargs):
                send_calls.append(kwargs)
                if kwargs["service_number"] == 1:
                    return False, None, {"error": "insufficient_funds", "detail": "not enough balance"}
                return False, None, {"error": "timeout", "detail": "read timed out"}

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(Path(tmp) / "valid_link.json")),
                mock.patch.object(rt.STATE, "waiting_for_link", waiting),
                mock.patch.object(rt.STATE, "buyer_order_selection", selection),
                mock.patch.object(panel_submission, "load_config", return_value=cfg),
                mock.patch.object(panel_submission_outcomes, "load_config", return_value=cfg),
                mock.patch.object(panel_submission, "send_order_to_service", side_effect=fake_send),
                mock.patch.object(
                    panel_submission,
                    "_get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 50.0, "currency": "RUB"},
                ),
                mock.patch.object(
                    panel_submission_outcomes,
                    "_get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 50.0, "currency": "RUB"},
                ),
                mock.patch.object(panel_submission_outcomes, "refund_order") as mock_refund,
                mock.patch.object(panel_submission_outcomes, "_send_buyer_message") as mock_buyer_msg,
                mock.patch.object(panel_submission_outcomes, "_send_transport_error_after_add_alert") as mock_alert,
                mock.patch.object(panel_submission_outcomes, "_TRANSPORT_RISK_DELAY_SECONDS", 0.0),
            ):
                buyer_state._upsert_buyer_flow_order_record(
                    chat_id=777,
                    buyer_id=42,
                    buyer_username="buyer",
                    order_id_funpay="FP_FB_TO",
                    lot_title="Lot 1",
                    order_price=100.0,
                    order_amount=1,
                    service_id=55,
                    real_amount=100,
                    service_number=1,
                    lot_key="lot_1",
                    state=engine.BUYER_STATE_WAITING_CONFIRM,
                    saved_link="https://t.me/channel",
                )
                ctx = buyer_state._build_waiting_context_from_order(storage.get_order_data("FP_FB_TO"))
                ctx["link"] = "https://t.me/channel"
                dummy_cardinal = SimpleNamespace(account=SimpleNamespace(refund=mock.MagicMock()))

                panel_submission.process_link_without_confirmation(dummy_cardinal, ctx)

                self.assertEqual([c["service_number"] for c in send_calls], [1, 2])
                mock_refund.assert_not_called()
                dummy_cardinal.account.refund.assert_not_called()
                stored = storage.get_order_data("FP_FB_TO")
                self.assertEqual(stored["buyer_flow_state"], engine.BUYER_STATE_FAILED)
                self.assertEqual(stored["panel_status"], "manual_check")
                self.assertEqual(stored["status"], "unknown")
                self.assertEqual(stored["status_stop_reason"], "transport_error_after_add")
                self.assertEqual(stored["service_number"], 2)
                self.assertEqual(stored["fallback_reason"], "insufficient_funds")
                deadline = time.monotonic() + 2.0
                while not mock_alert.called and time.monotonic() < deadline:
                    time.sleep(0.01)
                mock_alert.assert_called_once()
                self.assertEqual(mock_alert.call_args.kwargs["service_number"], 2)
                self.assertEqual(
                    mock_buyer_msg.call_args.args[2],
                    buyer_messages.BUYER_ADD_TRANSPORT_MANUAL_TEXT,
                )

    def test_persist_failure_after_add_blocks_duplicate_reconfirm_and_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            waiting = {}
            selection = {}
            cfg = {
                "fallback_enabled": False,
                "services": {"1": {"api_url": "https://p1.example/api/v2", "api_key": "k1", "name": "P1"}},
                "lot_mapping": {"lot_1": {"name": "Lot 1", "service_id": 55, "service_number": 1}},
            }
            add_calls = []

            def fake_add(**kwargs):
                add_calls.append(kwargs)
                return True, 991001, {"order": 991001}

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(Path(tmp) / "valid_link.json")),
                mock.patch.object(rt.STATE, "waiting_for_link", waiting),
                mock.patch.object(rt.STATE, "buyer_order_selection", selection),
                mock.patch.object(panel_submission, "load_config", return_value=cfg),
                mock.patch.object(panel_submission_outcomes, "load_config", return_value=cfg),
                mock.patch.object(panel_submission, "send_order_to_service", side_effect=fake_add),
                mock.patch.object(
                    panel_submission,
                    "_get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 10.0, "currency": "RUB"},
                ),
                mock.patch.object(
                    panel_submission_store,
                    "upsert_order_data",
                    side_effect=sqlite3.OperationalError("simulated write failure"),
                ),
                mock.patch.object(panel_submission_outcomes, "_send_admin_order_alert") as mock_admin_alert,
                mock.patch.object(panel_submission_outcomes, "_send_buyer_message"),
                mock.patch.object(panel_submission, "_send_buyer_message"),
                mock.patch.object(buyer_flow, "_send_buyer_message"),
                mock.patch.object(buyer_flow, "_apply_refund_gate", return_value=False),
                mock.patch.object(panel_submission, "_apply_refund_gate", return_value=False),
            ):
                buyer_state._upsert_buyer_flow_order_record(
                    chat_id=777,
                    buyer_id=42,
                    buyer_username="buyer",
                    order_id_funpay="FP_DUP1",
                    lot_title="Lot 1",
                    order_price=50.0,
                    order_amount=1,
                    service_id=55,
                    real_amount=100,
                    service_number=1,
                    lot_key="lot_1",
                    state=engine.BUYER_STATE_WAITING_CONFIRM,
                    saved_link="https://t.me/test_chan",
                )
                ctx = buyer_state._build_waiting_context_from_order(storage.get_order_data("FP_DUP1"))
                ctx["link"] = "https://t.me/test_chan"
                waiting["FP_DUP1"] = dict(ctx)
                dummy_cardinal = SimpleNamespace()

                panel_submission.process_link_without_confirmation(dummy_cardinal, dict(ctx))

                self.assertEqual(len(add_calls), 1)
                self.assertNotIn("FP_DUP1", waiting)
                stored = storage.get_order_data("FP_DUP1")
                self.assertTrue(stored["panel_add_submitted"])
                self.assertEqual(stored["buyer_flow_state"], engine.BUYER_STATE_FAILED)
                self.assertEqual(stored["panel_status"], "manual_check")
                self.assertEqual(stored["status_stop_reason"], "persist_failed_after_add")
                self.assertEqual(stored["candidate_panel_order_id"], 991001)
                mock_admin_alert.assert_called_once()

                handled = buyer_flow._handle_buyer_flow_message(dummy_cardinal, "да", 42, 777)
                self.assertFalse(handled)
                panel_submission.process_link_without_confirmation(dummy_cardinal, dict(ctx))
                self.assertEqual(len(add_calls), 1)

            add_calls.clear()
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(Path(tmp) / "valid_link.json")),
                mock.patch.object(rt.STATE, "waiting_for_link", {}),
                mock.patch.object(rt.STATE, "buyer_order_selection", {}),
                mock.patch.object(panel_submission, "load_config", return_value=cfg),
                mock.patch.object(panel_submission_outcomes, "load_config", return_value=cfg),
                mock.patch.object(panel_submission, "send_order_to_service", side_effect=fake_add),
                mock.patch.object(
                    panel_submission,
                    "_get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 10.0, "currency": "RUB"},
                ),
                mock.patch.object(panel_submission_outcomes, "_send_buyer_message"),
                mock.patch.object(panel_submission, "_send_buyer_message"),
                mock.patch.object(panel_submission_outcomes, "send_order_started_notification"),
                mock.patch.object(panel_submission_outcomes, "check_order_status"),
                mock.patch.object(panel_submission, "_apply_refund_gate", return_value=False),
            ):
                buyer_state._upsert_buyer_flow_order_record(
                    chat_id=778,
                    buyer_id=43,
                    buyer_username="buyer2",
                    order_id_funpay="FP_RACE",
                    lot_title="Lot 1",
                    order_price=50.0,
                    order_amount=1,
                    service_id=55,
                    real_amount=100,
                    service_number=1,
                    lot_key="lot_1",
                    state=engine.BUYER_STATE_WAITING_CONFIRM,
                    saved_link="https://t.me/race_chan",
                )
                race_ctx = buyer_state._build_waiting_context_from_order(storage.get_order_data("FP_RACE"))
                race_ctx["link"] = "https://t.me/race_chan"
                dummy_cardinal = SimpleNamespace()
                barrier = threading.Barrier(4)
                errors = []

                def worker():
                    try:
                        barrier.wait(timeout=5)
                        panel_submission.process_link_without_confirmation(dummy_cardinal, dict(race_ctx))
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)

                self.assertEqual(errors, [])
                self.assertEqual(len(add_calls), 1)
                self.assertEqual(storage.get_order_data("FP_RACE")["panel_order_id"], 991001)

    def test_submission_picks_fallback_from_matched_lot_among_identical_primaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg = {
                "fallback_enabled": True,
                "notification_chat_id": 999,
                "services": {
                    "1": {"api_url": "https://p1.example/api/v2", "api_key": "k1", "name": "P1"},
                    "2": {"api_url": "https://p2.example/api/v2", "api_key": "k2", "name": "P2"},
                    "3": {"api_url": "https://p3.example/api/v2", "api_key": "k3", "name": "P3"},
                },
                "lot_mapping": {
                    "lot_1": {
                        "name": "First Lot",
                        "service_id": 55,
                        "service_number": 1,
                        "fallback_service_id": 101,
                        "fallback_service_number": 2,
                    },
                    "lot_2": {
                        "name": "Second Lot",
                        "service_id": 55,
                        "service_number": 1,
                        "fallback_service_id": 202,
                        "fallback_service_number": 3,
                    },
                },
            }
            calls = []

            def fake_add(**kwargs):
                calls.append((kwargs["service_number"], kwargs["service_id"]))
                if kwargs["service_number"] == 1:
                    return False, None, {"error": "service_inactive", "detail": "inactive"}
                return True, 5050, {"order": 5050}

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(Path(tmp) / "valid_link.json")),
                mock.patch.object(rt.STATE, "waiting_for_link", {}),
                mock.patch.object(rt.STATE, "buyer_order_selection", {}),
                mock.patch.object(panel_submission, "load_config", return_value=cfg),
                mock.patch.object(panel_submission_outcomes, "load_config", return_value=cfg),
                mock.patch.object(panel_submission, "send_order_to_service", side_effect=fake_add),
                mock.patch.object(
                    panel_submission,
                    "_get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 10.0, "currency": "RUB"},
                ),
                mock.patch.object(panel_submission_outcomes, "send_order_started_notification"),
                mock.patch.object(panel_submission_outcomes, "check_order_status"),
                mock.patch.object(panel_submission_outcomes, "_send_buyer_message"),
                mock.patch.object(panel_submission, "_send_buyer_message"),
                mock.patch.object(panel_submission, "_apply_refund_gate", return_value=False),
            ):
                buyer_state._upsert_buyer_flow_order_record(
                    chat_id=900,
                    buyer_id=77,
                    buyer_username="buyer3",
                    order_id_funpay="FP_LOT2",
                    lot_title="Second Lot",
                    order_price=80.0,
                    order_amount=1,
                    service_id=55,
                    real_amount=200,
                    service_number=1,
                    lot_key="lot_2",
                    state=engine.BUYER_STATE_WAITING_CONFIRM,
                    saved_link="https://t.me/second_lot",
                )
                ctx = buyer_state._build_waiting_context_from_order(storage.get_order_data("FP_LOT2"))
                ctx["link"] = "https://t.me/second_lot"

                panel_submission.process_link_without_confirmation(SimpleNamespace(), ctx)

                self.assertEqual(calls, [(1, 55), (3, 202)])
                stored = storage.get_order_data("FP_LOT2")
                self.assertEqual(stored["panel_order_id"], 5050)
                self.assertEqual(stored["service_number"], 3)
                self.assertTrue(stored["fallback_used"])



class BuyerFlowEdgeTests(unittest.TestCase):
    def test_duplicate_new_order_event_does_not_overwrite_refunded_or_active_states(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.core import buyer_state, engine
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        orig_wait = dict(rt.STATE.waiting_for_link)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)

                db_orders.upsert_order(
                    101,
                    "FP-DUP-REF",
                    None,
                    "cancelled",
                    0.0,
                    "",
                    100,
                    1,
                    is_refunded=True,
                    funpay_status="refunded",
                    buyer_id=77,
                    buyer_username="buyer1",
                    buyer_flow_state=engine.BUYER_STATE_REFUNDED,
                )
                buyer_state._upsert_buyer_flow_order_record(
                    101,
                    77,
                    "buyer1",
                    "FP-DUP-REF",
                    "Lot",
                    50.0,
                    1,
                    10,
                    100,
                    1,
                    funpay_status="open",
                    state=engine.BUYER_STATE_WAITING_LINK,
                )
                ref_row = db_orders.get_order("FP-DUP-REF")
                self.assertEqual(ref_row["funpay_status"], "refunded")
                self.assertNotEqual(engine._get_buyer_flow_state(ref_row), engine.BUYER_STATE_WAITING_LINK)

                db_orders.upsert_order(
                    101,
                    "FP-DUP-CONF",
                    None,
                    "pending",
                    50.0,
                    "",
                    100,
                    1,
                    funpay_status="open",
                    buyer_id=77,
                    buyer_username="buyer1",
                    buyer_flow_state=engine.BUYER_STATE_WAITING_CONFIRM,
                )
                buyer_state._upsert_buyer_flow_order_record(
                    101,
                    77,
                    "buyer1",
                    "FP-DUP-CONF",
                    "Lot",
                    50.0,
                    1,
                    10,
                    100,
                    1,
                    funpay_status="open",
                    state=engine.BUYER_STATE_WAITING_LINK,
                )
                conf_row = db_orders.get_order("FP-DUP-CONF")
                self.assertEqual(engine._get_buyer_flow_state(conf_row), engine.BUYER_STATE_WAITING_CONFIRM)

                db_orders.upsert_order(
                    101,
                    "FP-DUP-ACT",
                    501,
                    "pending",
                    50.0,
                    "https://t.me/ch",
                    100,
                    1,
                    funpay_status="open",
                    buyer_id=77,
                    buyer_username="buyer1",
                    buyer_flow_state=engine.BUYER_STATE_PANEL_CREATED,
                )
                buyer_state._upsert_buyer_flow_order_record(
                    101,
                    77,
                    "buyer1",
                    "FP-DUP-ACT",
                    "Lot",
                    50.0,
                    1,
                    10,
                    100,
                    1,
                    funpay_status="open",
                    state=engine.BUYER_STATE_WAITING_LINK,
                )
                act_row = db_orders.get_order("FP-DUP-ACT")
                self.assertEqual(engine._get_buyer_flow_state(act_row), engine.BUYER_STATE_PANEL_CREATED)
                self.assertEqual(act_row["panel_order_id"], 501)
        finally:
            rt.PATHS.db_path = orig_db
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_wait)

    def test_duplicate_order_event_keeps_manual_check_after_panel_add(self):
        order_id = "FP-MANUAL"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt.PATHS, "db_path", str(Path(tmp) / "autosmm.db")):
            storage.save_orders_data([{
                "order_id": order_id,
                "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK,
                "panel_status": "manual_check",
                "status_stop_reason": "transport_error_after_add",
                "order_price": 50,
            }])
            before = storage.get_order_data(order_id)
            self.assertEqual(before["panel_status"], "manual_check")
            self.assertEqual(before["status_stop_reason"], "transport_error_after_add")

            updated = buyer_state._upsert_buyer_flow_order_record(
                chat_id=101,
                buyer_id=77,
                buyer_username="buyer1",
                order_id_funpay=order_id,
                lot_title="Lot",
                order_price=100,
                order_amount=1,
                service_id=10,
                real_amount=100,
                service_number=1,
            )

            self.assertFalse(updated)
            self.assertEqual(storage.get_order_data(order_id), before)

    def test_persist_created_order_records_updates_chistota_and_preserves_refunded(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.core import panel_submission_store
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    77,
                    "FP-CHIST-1",
                    None,
                    "waiting_link",
                    0.0,
                    "",
                    100,
                    1,
                    funpay_status="open",
                    summa=0.0,
                )
                panel_submission_store.persist_created_order_records(
                    77,
                    "FP-CHIST-1",
                    901,
                    "https://t.me/ch",
                    100,
                    1,
                    120.0,
                    False,
                    None,
                )
                row1 = db_orders.get_order("FP-CHIST-1")
                self.assertAlmostEqual(row1["chistota"], 120.0)
                self.assertEqual(row1["panel_order_id"], 901)

                db_orders.upsert_order(
                    77,
                    "FP-CHIST-REF",
                    None,
                    "waiting_link",
                    0.0,
                    "",
                    100,
                    1,
                    is_refunded=True,
                    funpay_status="refunded",
                    summa=0.0,
                )
                panel_submission_store.persist_created_order_records(
                    77,
                    "FP-CHIST-REF",
                    902,
                    "https://t.me/ch",
                    100,
                    1,
                    120.0,
                    False,
                    None,
                )
                row2 = db_orders.get_order("FP-CHIST-REF")
                self.assertEqual(row2["funpay_status"], "refunded")
        finally:
            rt.PATHS.db_path = orig_db

    def test_chitchat_messages_without_links_are_ignored_when_no_waiting_orders(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.core import buyer_flow

        orig_wait = dict(rt.STATE.waiting_for_link)
        try:
            rt.STATE.waiting_for_link.clear()
            get_order_mock = mock.MagicMock()
            send_msg_mock = mock.MagicMock()
            cardinal = SimpleNamespace(
                account=SimpleNamespace(get_order=get_order_mock, send_message=send_msg_mock)
            )
            with mock.patch.object(buyer_flow, "_get_waiting_candidates_for_message", return_value=[]):
                for text in ("thanks", "hello", "ok."):
                    handled = buyer_flow._handle_buyer_flow_message(cardinal, text, 555, 8888)
                    self.assertFalse(handled)
            get_order_mock.assert_not_called()
            send_msg_mock.assert_not_called()
        finally:
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_wait)

    def test_cancel_command_does_not_revert_or_report_failure_if_db_write_fails_after_refund(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.core import engine
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        orig_wait = dict(rt.STATE.waiting_for_link)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    9001,
                    "FP-CANCEL-DBFAIL",
                    None,
                    "waiting_link",
                    50.0,
                    "",
                    100,
                    1,
                    funpay_status="open",
                    buyer_id=77,
                    buyer_username="buyer1",
                    buyer_flow_state=engine.BUYER_STATE_LINK_PAUSED,
                )
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link["FP-CANCEL-DBFAIL"] = {
                    "chat_id": 9001,
                    "buyer_id": 77,
                    "order_id_funpay": "FP-CANCEL-DBFAIL",
                    "state": engine.BUYER_STATE_LINK_PAUSED,
                }
                refund_calls = []
                sent_messages = []
                cardinal = SimpleNamespace(
                    send_message=lambda cid, txt, **kw: sent_messages.append((cid, txt)),
                    account=SimpleNamespace(
                        refund=lambda oid: refund_calls.append(oid),
                        send_message=lambda cid, txt, **kw: sent_messages.append((cid, txt)),
                    ),
                )
                order_rec = db_orders.get_order("FP-CANCEL-DBFAIL")
                with (
                    mock.patch.object(buyer_commands, "_resolve_buyer_order_for_action", return_value=order_rec),
                    mock.patch.object(buyer_commands, "_apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_commands, "load_config", return_value={"allow_buyer_cancel_before_panel_order": True}),
                    mock.patch.object(buyer_commands, "_can_buyer_refund_pre_panel", return_value=(True, {})),
                    mock.patch.object(buyer_commands, "_send_admin_order_alert"),
                    mock.patch.object(buyer_commands, "update_order_fields", side_effect=sqlite3.OperationalError("db busy")),
                ):
                    handled = buyer_commands._handle_buyer_cancel_command(cardinal, "!отмена", 77, 9001)
                self.assertTrue(handled)
                self.assertEqual(refund_calls, ["FP-CANCEL-DBFAIL"])
                self.assertNotIn("FP-CANCEL-DBFAIL", rt.STATE.waiting_for_link)
                combined = "\n".join(txt for _, txt in sent_messages).lower()
                self.assertNotIn("не удалось оформить возврат", combined)
                self.assertIn("отменён", combined)
        finally:
            rt.PATHS.db_path = orig_db
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_wait)

    def test_startup_recovery_does_not_block_and_verifies_refunds_async(self):
        import tempfile
        import threading
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.core import engine
        from src.storage import db, db_orders

        orig_db = rt.PATHS.db_path
        orig_wait = dict(rt.STATE.waiting_for_link)
        orig_running = rt.STATE.running
        rt.STATE.stop_event.clear()
        rt.STATE.running = True
        gate = threading.Event()
        batch_called = threading.Event()
        batch_finished = threading.Event()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    7001,
                    "FP-RECOV-ASYNC",
                    None,
                    "waiting_link",
                    100.0,
                    "",
                    200,
                    1,
                    funpay_status="open",
                    buyer_id=55,
                    buyer_username="buyer_async",
                    buyer_flow_state=engine.BUYER_STATE_WAITING_LINK,
                )

                def slow_batch(cardinal_arg, order_ids):
                    batch_called.set()
                    gate.wait(timeout=2.0)
                    batch_finished.set()
                    return {"FP-RECOV-ASYNC": {"ok": True, "funpay_status": "refunded"}}

                cardinal = SimpleNamespace(account=SimpleNamespace(id=1), send_message=mock.MagicMock())
                with mock.patch.object(buyer_recovery, "_fetch_funpay_statuses_batch", side_effect=slow_batch):
                    buyer_recovery._recover_buyer_flow_runtime(cardinal)
                    self.assertFalse(batch_finished.is_set())
                    self.assertIn("FP-RECOV-ASYNC", rt.STATE.waiting_for_link)
                    self.assertTrue(batch_called.wait(timeout=1.5))
                    gate.set()
                    rt.join_background_threads(timeout=2.0)

                stored = db_orders.get_order("FP-RECOV-ASYNC")
                self.assertEqual(stored["funpay_status"], "refunded")
                self.assertEqual(stored["buyer_flow_state"], "refunded")
                self.assertNotIn("FP-RECOV-ASYNC", rt.STATE.waiting_for_link)
        finally:
            gate.set()
            rt.join_background_threads(timeout=2.0)
            rt.STATE.running = orig_running
            rt.STATE.stop_event.clear()
            rt.PATHS.db_path = orig_db
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_wait)

    def test_finalize_created_order_aborts_notifications_when_persist_fails(self):
        with (
            mock.patch.object(
                panel_submission_outcomes,
                "persist_created_order_records",
                side_effect=sqlite3.OperationalError("disk full"),
            ),
            mock.patch.object(panel_submission_outcomes, "mark_persist_failure_after_add") as mock_fail,
            mock.patch.object(panel_submission_outcomes, "schedule_single_panel_balance_refresh") as mock_bal,
            mock.patch.object(panel_submission_outcomes, "send_order_started_notification") as mock_seller,
            mock.patch.object(panel_submission_outcomes, "send_buyer_order_confirmation") as mock_buyer,
            mock.patch.object(panel_submission_outcomes, "check_order_status") as mock_check,
        ):
            panel_submission_outcomes.finalize_created_order(
                c=SimpleNamespace(),
                cfg={"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "K1"}}},
                buyer_chat_id=101,
                order_id_funpay="FP-PERSIST-ABORT",
                panel_order_id=777,
                link_="https://t.me/test",
                real_amount=100,
                service_number=1,
                lot_price=50.0,
            )
        mock_fail.assert_called_once()
        mock_bal.assert_not_called()
        mock_seller.assert_not_called()
        mock_buyer.assert_not_called()
        mock_check.assert_not_called()

    def test_mark_transport_error_state_creates_manual_check_and_clears_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            waiting = {"FP-TR-STATE": {"link": "https://t.me/test"}}
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "waiting_for_link", waiting),
            ):
                storage.save_orders_data([])
                panel_submission_store.mark_transport_error_state(
                    order_id_str="FP-TR-STATE",
                    buyer_chat_id=505,
                    service_number=2,
                    service_id=44,
                    real_amount=250,
                    link_="https://t.me/test",
                    primary_error="timeout",
                    lot_price=99.0,
                    lot_title="Test Lot",
                    fallback_reason="insufficient_funds",
                )
                stored = storage.get_order_data("FP-TR-STATE")
                self.assertIsNotNone(stored)
                self.assertEqual(stored["panel_status"], "manual_check")
                self.assertEqual(stored["status_stop_reason"], "transport_error_after_add")
                self.assertEqual(stored["buyer_flow_state"], engine.BUYER_STATE_FAILED)
                self.assertEqual(stored["fallback_reason"], "insufficient_funds")
                self.assertNotIn("FP-TR-STATE", waiting)

    def test_buyer_commands_smm_and_help_dispatch_independently(self):
        sent = []
        cardinal = SimpleNamespace(send_message=lambda cid, text, **kw: sent.append((cid, text)))
        with (
            mock.patch.object(buyer_commands, "_get_buyer_orders", return_value=[]),
            mock.patch.object(buyer_commands, "load_config", return_value={"messages": {"buyer_commands": "Help!"}}),
        ):
            self.assertTrue(buyer_commands._handle_buyer_smm_command(cardinal, "!smm", 10, 200))
            self.assertTrue(buyer_commands._handle_buyer_commands_command(cardinal, "!помощь", 10, 200))
            self.assertFalse(buyer_commands._handle_buyer_smm_command(cardinal, "обычное сообщение", 10, 200))
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1], (200, "Help!"))

    def _build_fake_funpay_modules(self):
        import re
        import types

        funpay = types.ModuleType("FunPayAPI")
        common = types.ModuleType("FunPayAPI.common")
        utils = types.ModuleType("FunPayAPI.common.utils")
        updater = types.ModuleType("FunPayAPI.updater")
        events = types.ModuleType("FunPayAPI.updater.events")
        enums = types.ModuleType("FunPayAPI.enums")

        class _FakeRegularExpressions:
            ORDER_ID = re.compile(r"#[A-Z0-9]{8}")

        utils.RegularExpressions = _FakeRegularExpressions
        events.NewMessageEvent = type("NewMessageEvent", (), {})
        events.NewOrderEvent = type("NewOrderEvent", (), {})
        events.OrderStatusChangedEvent = type("OrderStatusChangedEvent", (), {})
        enums.OrderStatuses = SimpleNamespace(
            PAID="PAID",
            CLOSED="CLOSED",
            REFUNDED="REFUNDED",
            PARTIALLY_REFUNDED="PARTIALLY_REFUNDED",
        )
        enums.MessageTypes = SimpleNamespace(
            ORDER_CONFIRMED="ORDER_CONFIRMED",
            ORDER_CONFIRMED_BY_ADMIN="ORDER_CONFIRMED_BY_ADMIN",
            REFUND="REFUND",
            REFUND_BY_ADMIN="REFUND_BY_ADMIN",
            PARTIAL_REFUND="PARTIAL_REFUND",
            ORDER_REOPENED="ORDER_REOPENED",
        )
        common.utils = utils
        updater.events = events
        funpay.common = common
        funpay.updater = updater
        funpay.enums = enums
        return {
            "FunPayAPI": funpay,
            "FunPayAPI.common": common,
            "FunPayAPI.common.utils": utils,
            "FunPayAPI.updater": updater,
            "FunPayAPI.updater.events": events,
            "FunPayAPI.enums": enums,
        }

    def test_refill_command_rejects_empty_api_url(self):
        import importlib

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-REFILL-EMPTY",
                            "buyer_id": 555,
                            "chat_id": 5550,
                            "panel_order_id": 321,
                            "id_zakaz": 321,
                            "service_number": 1,
                            "funpay_status": "open",
                        }
                    ]
                )
                sent_buyer = []
                cardinal = SimpleNamespace(
                    account=SimpleNamespace(get_order=lambda oid: SimpleNamespace(status="PAID")),
                    send_message=lambda cid, text: sent_buyer.append((cid, text)),
                )
                stubs = self._build_fake_funpay_modules() if "FunPayAPI" not in sys.modules else {}
                orig_events_mod = sys.modules.pop("src.core.funpay_events", None)
                try:
                    with mock.patch.dict(sys.modules, stubs):
                        funpay_events = importlib.import_module("src.core.funpay_events")
                        with (
                            mock.patch.object(
                                funpay_events,
                                "load_config",
                                return_value={"services": {"1": {"api_url": "", "api_key": "k"}}},
                            ),
                            mock.patch.object(funpay_events, "_panel_api_json") as panel_json_mock,
                        ):
                            handled = funpay_events._handle_buyer_refill_command(
                                cardinal, "рефилл 321", 555, 5550
                            )
                        self.assertTrue(handled)
                        panel_json_mock.assert_not_called()
                        self.assertEqual(sent_buyer, [(5550, funpay_events._REFILL_UNAVAILABLE_TEXT)])
                finally:
                    sys.modules.pop("src.core.funpay_events", None)
                    if orig_events_mod is not None:
                        sys.modules["src.core.funpay_events"] = orig_events_mod

    def test_refill_command_rejects_invalid_api_url_scheme(self):
        import importlib

        sent_buyer = []
        cardinal = SimpleNamespace(
            account=SimpleNamespace(get_order=lambda oid: SimpleNamespace(status="PAID")),
            send_message=lambda cid, text: sent_buyer.append((cid, text)),
        )
        stubs = self._build_fake_funpay_modules() if "FunPayAPI" not in sys.modules else {}
        orig_events_mod = sys.modules.pop("src.core.funpay_events", None)
        try:
            with mock.patch.dict(sys.modules, stubs):
                funpay_events = importlib.import_module("src.core.funpay_events")
                with (
                    mock.patch.object(
                        funpay_events,
                        "_resolve_buyer_command_order",
                        return_value={"order_id": "FP-REF-SSRF", "buyer_id": 55, "chat_id": 550, "id_zakaz": 321, "service_number": 1, "funpay_status": "open"},
                    ),
                    mock.patch.object(
                        funpay_events,
                        "load_config",
                        return_value={"services": {"1": {"api_url": "ftp://panel.example/api/v2", "api_key": "KEY123456"}}},
                    ),
                    mock.patch.object(funpay_events, "_panel_api_json") as panel_json_mock,
                ):
                    handled = funpay_events._handle_buyer_refill_command(cardinal, "рефилл 321", 55, 550)
                self.assertTrue(handled)
                panel_json_mock.assert_not_called()
                self.assertEqual(sent_buyer, [(550, funpay_events._REFILL_UNAVAILABLE_TEXT)])
        finally:
            sys.modules.pop("src.core.funpay_events", None)
            if orig_events_mod is not None:
                sys.modules["src.core.funpay_events"] = orig_events_mod

    def test_refill_command_blocks_fail_closed_when_funpay_check_fails(self):
        import importlib

        sent_buyer = []
        cardinal = SimpleNamespace(
            account=SimpleNamespace(get_order=mock.MagicMock(side_effect=RuntimeError("FunPay timeout"))),
            send_message=lambda cid, text: sent_buyer.append((cid, text)),
        )
        stubs = self._build_fake_funpay_modules() if "FunPayAPI" not in sys.modules else {}
        orig_events_mod = sys.modules.pop("src.core.funpay_events", None)
        try:
            with mock.patch.dict(sys.modules, stubs):
                funpay_events = importlib.import_module("src.core.funpay_events")
                with (
                    mock.patch.object(
                        funpay_events,
                        "_resolve_buyer_command_order",
                        return_value={
                            "order_id": "FP-REF-ERR",
                            "buyer_id": 55,
                            "chat_id": 550,
                            "id_zakaz": 321,
                            "service_number": 1,
                            "status": "completed",
                            "funpay_status": "open",
                        },
                    ),
                    mock.patch.object(
                        funpay_events,
                        "load_config",
                        return_value={"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "KEY123456"}}},
                    ),
                    mock.patch.object(funpay_events, "_panel_api_json") as panel_json_mock,
                ):
                    handled = funpay_events._handle_buyer_refill_command(cardinal, "рефилл 321", 55, 550)
                self.assertTrue(handled)
                panel_json_mock.assert_not_called()
                self.assertTrue(any(cid == 550 and "временно недоступен" in txt for cid, txt in sent_buyer))
        finally:
            sys.modules.pop("src.core.funpay_events", None)
            if orig_events_mod is not None:
                sys.modules["src.core.funpay_events"] = orig_events_mod

    def test_buyer_flow_link_command_recovers_paused_and_waiting_confirm_orders(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_wait = dict(rt.STATE.waiting_for_link)
            try:
                with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                    db.init_db(str(db_path))
                    db_orders.upsert_order_dict(
                        {
                            "order_id": "FP-PAUSE-NO-CACHE",
                            "buyer_id": 70,
                            "chat_id": 700,
                            "buyer_username": "buyer70",
                            "service_id": 11,
                            "service_number": 1,
                            "quantity": 100,
                            "summa": 50.0,
                            "status": "pending",
                            "funpay_status": "open",
                            "buyer_flow_state": engine.BUYER_STATE_LINK_PAUSED,
                        }
                    )
                    db_orders.upsert_order_dict(
                        {
                            "order_id": "FP-CONF-NO-CACHE",
                            "buyer_id": 71,
                            "chat_id": 701,
                            "buyer_username": "buyer71",
                            "service_id": 11,
                            "service_number": 1,
                            "quantity": 100,
                            "summa": 50.0,
                            "status": "pending",
                            "funpay_status": "open",
                            "buyer_flow_state": engine.BUYER_STATE_WAITING_CONFIRM,
                            "saved_link": "https://t.me/old_link",
                        }
                    )
                    db_orders.upsert_order_dict(
                        {
                            "order_id": "FP-WAIT-TOGGLE",
                            "buyer_id": 72,
                            "chat_id": 702,
                            "buyer_username": "buyer72",
                            "service_id": 11,
                            "service_number": 1,
                            "quantity": 100,
                            "summa": 50.0,
                            "status": "pending",
                            "funpay_status": "open",
                            "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK,
                        }
                    )
                    rt.STATE.waiting_for_link.clear()
                    sent = []
                    cardinal = SimpleNamespace(
                        account=SimpleNamespace(get_order=lambda oid: SimpleNamespace(status="PAID")),
                        send_message=lambda cid, text, **kw: sent.append((cid, text)),
                    )
                    with mock.patch.object(buyer_commands, "load_config", return_value={}):
                        buyer_commands._handle_buyer_link_command(cardinal, "!ссылка", 70, 700)
                        self.assertEqual(
                            storage.get_order_data("FP-PAUSE-NO-CACHE")["buyer_flow_state"],
                            engine.BUYER_STATE_WAITING_LINK,
                        )
                        self.assertIn("возобновлено", sent[-1][1])
                        cached_resumed = rt.STATE.waiting_for_link["FP-PAUSE-NO-CACHE"]
                        self.assertIn("created_ts", cached_resumed)
                        self.assertIn("updated_ts", cached_resumed)

                        buyer_commands._handle_buyer_link_command(cardinal, "!ссылка", 71, 701)
                        conf_row = storage.get_order_data("FP-CONF-NO-CACHE")
                        self.assertEqual(conf_row["buyer_flow_state"], engine.BUYER_STATE_WAITING_LINK)
                        self.assertIsNone(conf_row.get("saved_link"))
                        self.assertIn("сброшена", sent[-1][1])

                        buyer_commands._handle_buyer_link_command(cardinal, "!ссылка", 72, 702)
                        self.assertEqual(
                            storage.get_order_data("FP-WAIT-TOGGLE")["buyer_flow_state"],
                            engine.BUYER_STATE_LINK_PAUSED,
                        )
                        self.assertIn("приостановлено", sent[-1][1])
            finally:
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link.update(orig_wait)

    def test_transition_waiting_state_copies_caller_context(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_wait = dict(rt.STATE.waiting_for_link)
            try:
                with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                    db.init_db(str(db_path))
                    db_orders.upsert_order_dict(
                        {
                            "order_id": "FP-WAIT-COPY",
                            "buyer_id": 72,
                            "chat_id": 702,
                            "buyer_username": "buyer72",
                            "service_id": 11,
                            "service_number": 1,
                            "quantity": 100,
                            "summa": 50.0,
                            "status": "pending",
                            "funpay_status": "open",
                            "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK,
                        }
                    )
                    rt.STATE.waiting_for_link.clear()
                    caller_ctx = {"buyer_id": 72, "chat_id": 702, "order_id_funpay": "FP-WAIT-COPY"}
                    buyer_state._transition_waiting_state(
                        caller_ctx,
                        "FP-WAIT-COPY",
                        72,
                        702,
                        engine.BUYER_STATE_WAITING_LINK,
                    )
                    self.assertIsNot(rt.STATE.waiting_for_link["FP-WAIT-COPY"], caller_ctx)
            finally:
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link.update(orig_wait)

    def test_buyer_orders_sorts_float_created_at_and_order_price_without_value_error(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                ok = buyer_state._upsert_buyer_flow_order_record(
                    chat_id=123,
                    buyer_id=456,
                    buyer_username="buyer1",
                    order_id_funpay="FP-TEST-1",
                    lot_title="Followers",
                    order_price="150,50",
                    order_amount=1,
                    service_id=10,
                    real_amount=100,
                    service_number=1,
                )
                self.assertTrue(ok)
                record = db_orders.get_order("FP-TEST-1")
                self.assertEqual(record["summa"], 150.50)

                record2 = dict(record)
                record2["order_id"] = "FP-TEST-2"
                record2["created_at"] = "2000000000.5"
                db_orders.upsert_order_dict(record2)

                orders_list = buyer_state._get_buyer_orders(456, 123)
                self.assertEqual(len(orders_list), 2)
                self.assertEqual(orders_list[0]["order_id"], "FP-TEST-2")

    def test_buyer_flow_unpauses_paused_order_when_link_is_received(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                db_orders.upsert_order_dict(
                    {
                        "order_id": "ORD-PAUSED-1",
                        "buyer_id": 999,
                        "chat_id": 888,
                        "buyer_flow_state": buyer_flow.BUYER_STATE_LINK_PAUSED,
                        "service_number": 1,
                        "service_id": 10,
                        "quantity": 100,
                        "summa": 50.0,
                        "lot_title": "Telegram Followers",
                        "status": "pending",
                    }
                )
                fake_cardinal = SimpleNamespace(account=None, send_message=mock.MagicMock())
                with mock.patch.object(buyer_flow, "is_valid_buyer_target", return_value=(True, "valid")):
                    handled = buyer_flow._handle_buyer_flow_message(
                        fake_cardinal,
                        "https://t.me/test_channel",
                        999,
                        888,
                    )
                    self.assertTrue(handled)
                updated = db_orders.get_order("ORD-PAUSED-1")
                self.assertEqual(updated["buyer_flow_state"], buyer_flow.BUYER_STATE_WAITING_CONFIRM)
                self.assertEqual(updated["saved_link"], "https://t.me/test_channel")

    def test_buyer_link_command_blocks_when_panel_add_submitted_or_final(self):
        c = mock.MagicMock()
        order_record = {
            "order_id": "ABC12345",
            "order_id_funpay": "ABC12345",
            "buyer_id": "buyer_1",
            "chat_id": 999,
            "panel_add_submitted": 1,
            "funpay_status": "closed",
        }
        with (
            mock.patch("src.core.buyer_commands._resolve_buyer_order_for_action", return_value=order_record),
            mock.patch("src.core.buyer_commands.get_order_data", return_value=order_record),
            mock.patch("src.core.buyer_commands._send_buyer_message") as mock_send,
        ):
            res = buyer_commands._handle_buyer_link_command(c, "!ссылка", "buyer_1", 999)
            self.assertTrue(res)
            mock_send.assert_called_once()
            self.assertIn("передан в работу", mock_send.call_args[0][2])

    def test_funpay_check_timeout_halts_panel_order_creation_and_notifies_buyer(self):
        import requests

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FPFAIL1",
                            "chat_id": 999,
                            "buyer_username": "buyer99",
                            "status": "pending",
                            "funpay_status": "open",
                            "service_number": 1,
                            "lot_title": "Test Lot",
                        }
                    ]
                )
                sent_buyer_messages = []
                fake_cardinal = SimpleNamespace(
                    account=SimpleNamespace(
                        get_order=mock.MagicMock(side_effect=requests.exceptions.Timeout("FunPay timeout"))
                    ),
                    send_message=lambda chat_id, text: sent_buyer_messages.append((chat_id, text)),
                )

                with (
                    mock.patch("src.core.panel_submission.send_order_to_service") as mock_panel_api,
                    mock.patch("src.core.panel_submission.load_config", return_value={"fallback_enabled": False}),
                ):
                    panel_submission.process_link_without_confirmation(
                        fake_cardinal,
                        {
                            "order_id_funpay": "FPFAIL1",
                            "chat_id": 999,
                            "buyer_id": "buyer99",
                            "buyer_username": "buyer99",
                            "link": "https://t.me/testchannel",
                            "service_id": 10,
                            "service_number": 1,
                            "real_amount": 100,
                            "price": 50.0,
                        },
                    )

                mock_panel_api.assert_not_called()
                self.assertTrue(any(999 == cid and "временно недоступен" in txt for cid, txt in sent_buyer_messages))
                fresh = storage.get_order_data("FPFAIL1")
                self.assertNotEqual(fresh.get("buyer_flow_state"), engine.BUYER_STATE_REFUNDED)
                self.assertEqual(fresh.get("status"), "pending")

    def test_waiting_link_without_confirm_submits_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-NOCONF",
                            "chat_id": 101,
                            "buyer_id": 201,
                            "buyer_username": "buyer201",
                            "lot_title": "Test Lot",
                            "service_id": 10,
                            "service_number": 1,
                            "quantity": 100,
                            "summa": 50.0,
                            "funpay_status": "open",
                            "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK,
                        }
                    ]
                )
                order_rec = storage.get_order_data("FP-NOCONF")
                fake_c = SimpleNamespace(send_message=mock.MagicMock())
                with (
                    mock.patch.object(buyer_flow, "_apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "load_config", return_value={"confirm_link": False}),
                    mock.patch.object(buyer_flow, "process_link_without_confirmation") as submit_mock,
                    mock.patch.object(buyer_flow, "_clear_selected_order_for_buyer") as clear_mock,
                ):
                    handled = buyer_flow._handle_waiting_link_message(
                        fake_c, order_rec, "https://t.me/test_channel", 201, 101
                    )
                self.assertTrue(handled)
                submit_mock.assert_called_once()
                self.assertEqual(submit_mock.call_args.args[1]["link"], "https://t.me/test_channel")
                clear_mock.assert_called_once_with(201, 101, app_state=rt.STATE)

    def test_waiting_confirm_yes_no_replace_invalid_and_reminder(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-CONF1",
                            "chat_id": 102,
                            "buyer_id": 202,
                            "buyer_username": "buyer202",
                            "lot_title": "Test Lot",
                            "service_id": 10,
                            "service_number": 1,
                            "quantity": 100,
                            "summa": 50.0,
                            "funpay_status": "open",
                            "buyer_flow_state": engine.BUYER_STATE_WAITING_CONFIRM,
                            "saved_link": "https://t.me/initial",
                        }
                    ]
                )
                sent = []
                fake_c = SimpleNamespace(send_message=lambda cid, txt: sent.append((cid, txt)))
                order_rec = storage.get_order_data("FP-CONF1")

                # Link without https:// triggers invalid scheme notice
                with mock.patch.object(buyer_flow, "_send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))):
                    self.assertTrue(
                        buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "example.com/no_scheme", 202, 102)
                    )
                self.assertIn(buyer_flow.INVALID_LINK_SCHEME_TEXT, [txt for _, txt in sent])
                sent.clear()

                # Arbitrary non-confirm text delegates to reminder helper
                with mock.patch.object(buyer_flow, "_maybe_send_confirm_reminder", return_value=True) as rem_mock:
                    self.assertTrue(buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "привет", 202, 102))
                rem_mock.assert_called_once()

                # Replacement link updates saved_link and re-prompts confirmation
                with (
                    mock.patch.object(buyer_flow, "_apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "_send_link_confirmation_prompt") as prompt_mock,
                ):
                    self.assertTrue(
                        buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "https://t.me/replaced", 202, 102)
                    )
                prompt_mock.assert_called_once_with(fake_c, 102, "FP-CONF1", "https://t.me/replaced")

                # "-" resets waiting state back to waiting_link
                with (
                    mock.patch.object(buyer_flow, "_apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "_send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))),
                ):
                    self.assertTrue(buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "-", 202, 102))
                self.assertEqual(storage.get_order_data("FP-CONF1")["buyer_flow_state"], engine.BUYER_STATE_WAITING_LINK)
                self.assertTrue(any("сброшены" in txt for _, txt in sent))
                sent.clear()

                # "+" without saved link asks for link again
                storage.update_order_fields("FP-CONF1", buyer_flow_state=engine.BUYER_STATE_WAITING_CONFIRM, saved_link=None)
                with (
                    mock.patch.object(buyer_flow, "_apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "_send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))),
                ):
                    self.assertTrue(
                        buyer_flow._handle_waiting_confirm_message(fake_c, storage.get_order_data("FP-CONF1"), "+", 202, 102)
                    )
                self.assertTrue(any("не найдены" in txt for _, txt in sent))

                # "+" with saved link submits order
                storage.update_order_fields("FP-CONF1", buyer_flow_state=engine.BUYER_STATE_WAITING_CONFIRM, saved_link="https://t.me/final")
                with (
                    mock.patch.object(buyer_flow, "_apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "process_link_without_confirmation") as submit_mock,
                    mock.patch.object(buyer_flow, "_clear_selected_order_for_buyer") as clear_mock,
                ):
                    self.assertTrue(
                        buyer_flow._handle_waiting_confirm_message(fake_c, storage.get_order_data("FP-CONF1"), "+", 202, 102)
                    )
                submit_mock.assert_called_once()
                self.assertEqual(submit_mock.call_args.args[1]["link"], "https://t.me/final")
                clear_mock.assert_called_once_with(202, 102)

    def test_buyer_flow_message_lists_multiple_waiting_candidates(self):
        cands = [{"order_id": "FP-1"}, {"order_id": "FP-2"}]
        sent = []
        fake_c = SimpleNamespace()
        with (
            mock.patch.object(buyer_flow, "_get_waiting_candidates_for_message", return_value=cands),
            mock.patch.object(buyer_flow, "_choose_waiting_candidate", return_value=None),
            mock.patch.object(buyer_flow, "_send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))),
        ):
            self.assertFalse(buyer_flow._handle_buyer_flow_message(fake_c, "просто вопрос", 301, 401))
            self.assertEqual(sent, [])
            self.assertTrue(buyer_flow._handle_buyer_flow_message(fake_c, "https://t.me/multi", 301, 401))
        self.assertEqual(len(sent), 1)
        self.assertIn("!ссылка", sent[0][1])

    def test_panel_renumber_during_in_flight_add_resolves_target_via_panel_uid(self):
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
                            "1": {
                                "name": "Original #1",
                                "api_url": "https://orig.example/api/v2",
                                "api_key": "ORIGKEY12345",
                                "panel_uid": "pnl_stable_orig",
                            }
                        },
                        "lot_mapping": {
                            "lot_1": {"name": "Test Lot", "service_number": 1, "service_id": 77, "quantity": 100}
                        },
                    }
                )
                fake_c = SimpleNamespace(
                    account=SimpleNamespace(get_order=lambda oid: SimpleNamespace(status="PAID")),
                )

                def _renumber_during_add(**_kwargs):
                    ok, _msg = storage.rename_panel_service(1, 3, "Renamed #3")
                    self.assertTrue(ok)
                    return True, 998877, {"order": 998877}

                order_payload = {
                    "order_id_funpay": "FP-RENUM-1",
                    "chat_id": 101,
                    "buyer_id": 202,
                    "buyer_username": "buyer",
                    "link": "https://t.me/test",
                    "service_id": 77,
                    "real_amount": 100,
                    "service_number": 1,
                    "price": 25.0,
                    "lot_key": "lot_1",
                    "lot_title": "Test Lot",
                }
                with (
                    mock.patch.object(panel_submission, "_apply_refund_gate", return_value=False),
                    mock.patch.object(panel_submission, "_get_panel_balance_for_risk_check", return_value=None),
                    mock.patch.object(panel_submission, "send_order_to_service", side_effect=_renumber_during_add),
                    mock.patch("src.core.panel_submission_outcomes._notify_created_order_side_effects") as notify_mock,
                    mock.patch("src.core.panel_submission_outcomes.schedule_single_panel_balance_refresh") as bal_mock,
                ):
                    panel_submission.process_link_without_confirmation(fake_c, order_payload)

                stored = storage.get_order_data("FP-RENUM-1")
                self.assertEqual(stored["service_number"], 3)
                self.assertEqual(stored["panel_uid"], "pnl_stable_orig")
                self.assertEqual(stored["id_zakaz"], 998877)
                self.assertEqual(notify_mock.call_args.kwargs["service_number"], 3)
                self.assertEqual(bal_mock.call_args.args[0], 3)

    def test_manual_check_buyer_text_reflects_actual_seller_notification_delivery(self):
        from src.core import funpay_events
        from src.services import notifications

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "autosmm.db"
            cfg_path = tmp_dir / "auto_lots.json"
            bak_path = tmp_dir / "auto_lots.json.bak"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.STATE, "bot", SimpleNamespace(send_message=mock.Mock())),
            ):
                # 1. Missing notification_chat_id -> alerts return False & buyer receives honest unnotified prompt
                storage.save_config({"notification_chat_id": None, "services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "K1"}}})
                self.assertFalse(
                    notifications._send_lot_match_manual_alert("FP-NOCHAT-1", "Desc", {"error": "not_found"})
                )
                self.assertFalse(
                    notifications._send_transport_error_after_add_alert(
                        "FP-NOCHAT-2", 1, 10, 100, "https://t.me/x", "timeout", "detail"
                    )
                )

                buyer_sent = []
                fake_c = SimpleNamespace()
                ambiguous_res = {
                    "error": "ambiguous_match",
                    "matches": [{"lot_key": "lot_1", "name": "L1"}, {"lot_key": "lot_2", "name": "L2"}],
                }
                with mock.patch.object(funpay_events, "_send_buyer_message", side_effect=lambda *a: buyer_sent.append(a[2])):
                    funpay_events._handle_unmatched_order(
                        fake_c,
                        "FP-UNMATCH-1",
                        "Ambiguous lot",
                        10.0,
                        1,
                        501,
                        601,
                        "buyer",
                        ambiguous_res,
                    )
                self.assertEqual(buyer_sent[-1], buyer_messages.BUYER_LOT_MATCH_MANUAL_UNNOTIFIED_TEXT)

                with mock.patch.object(panel_submission_outcomes, "_send_buyer_message", side_effect=lambda *a: buyer_sent.append(a[2])):
                    panel_submission_outcomes.handle_transport_error_after_add(
                        fake_c,
                        "FP-TR-NOCHAT",
                        502,
                        1,
                        10,
                        100,
                        "https://t.me/x",
                        "timeout",
                        "timed out",
                        wait_before_balance_check=False,
                    )
                self.assertEqual(buyer_sent[-1], buyer_messages.BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT)

                # 2. Configured chat & successful send -> buyer receives Seller Notified message
                storage.save_config({"notification_chat_id": 12345, "services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "K1"}}})
                with (
                    mock.patch.object(notifications, "send_tg_notification", return_value=True),
                    mock.patch.object(panel_submission_outcomes, "_send_buyer_message", side_effect=lambda *a: buyer_sent.append(a[2])),
                ):
                    panel_submission_outcomes.handle_transport_error_after_add(
                        fake_c,
                        "FP-TR-OKCHAT",
                        503,
                        1,
                        10,
                        100,
                        "https://t.me/x",
                        "timeout",
                        "timed out",
                        wait_before_balance_check=False,
                    )
                self.assertEqual(buyer_sent[-1], buyer_messages.BUYER_ADD_TRANSPORT_MANUAL_TEXT)
