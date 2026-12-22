import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import (
    buyer_flow,
    buyer_messages,
    buyer_state,
    engine,
    panel_submission,
    panel_submission_outcomes,
    panel_submission_store,
)
from src.storage import storage


class BuyerFlowTests:
    def test_concurrentupsert_buyer_flow_order_record_preserves_all_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data([])
                errors = []

                def writer(idx: int) -> None:
                    try:
                        buyer_state.upsert_buyer_flow_order_record(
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

                assert (errors) == ([])
                orders = storage.load_orders_data()
                assert (len(orders)) == (12)
                for idx in range(12):
                    record = storage.get_order_data(f"FP{idx}")
                    assert (record) is not None
                    assert (record["buyer_flow_state"]) == (engine.BUYER_STATE_WAITING_LINK)
                    assert (record["total_quantity"]) == (100 + idx)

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
                assert not (stored["fallback_used"])
                assert (stored["fallback_reason"]) == ("fallback_disabled")
                mock_refund.assert_called_once()
                assert (mock_refund.call_args.args[:3]) == ((dummy_cardinal, "FP77", 555))

    def testtransition_waiting_state_updates_runtime_and_selection(self):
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
                buyer_state.transition_waiting_state(
                    ctx, "FP88", 42, 777, engine.BUYER_STATE_WAITING_CONFIRM, saved_link_marker="https://t.me/test"
                )
                assert ("FP88") in (waiting)
                assert (selection) == ({"buyer:42": "FP88"})
                assert (storage.get_order_data("FP88")["saved_link"]) == ("https://t.me/test")

                buyer_state.transition_waiting_state(
                    ctx, "FP88", 42, 777, engine.BUYER_STATE_LINK_PAUSED, saved_link_marker=None, select_order=False
                )
                assert (selection) == ({})
                assert (storage.get_order_data("FP88").get("saved_link")) is None
                assert (storage.get_order_data("FP88")["buyer_flow_state"]) == (engine.BUYER_STATE_LINK_PAUSED)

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
                    "get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 50.0, "currency": "RUB"},
                ),
                mock.patch.object(
                    panel_submission_outcomes,
                    "get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 50.0, "currency": "RUB"},
                ),
                mock.patch.object(panel_submission_outcomes, "refund_order") as mock_refund,
                mock.patch.object(panel_submission_outcomes, "send_buyer_message") as mock_buyer_msg,
                mock.patch.object(panel_submission_outcomes, "send_transport_error_after_add_alert") as mock_alert,
                mock.patch.object(panel_submission_outcomes, "_TRANSPORT_RISK_DELAY_SECONDS", 0.0),
            ):
                buyer_state.upsert_buyer_flow_order_record(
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
                ctx = buyer_state.build_waiting_context_from_order(storage.get_order_data("FP_FB_TO"))
                ctx["link"] = "https://t.me/channel"
                dummy_cardinal = SimpleNamespace(account=SimpleNamespace(refund=mock.MagicMock()))

                panel_submission.process_link_without_confirmation(dummy_cardinal, ctx)

                assert ([c["service_number"] for c in send_calls]) == ([1, 2])
                mock_refund.assert_not_called()
                dummy_cardinal.account.refund.assert_not_called()
                stored = storage.get_order_data("FP_FB_TO")
                assert (stored["buyer_flow_state"]) == (engine.BUYER_STATE_FAILED)
                assert (stored["panel_status"]) == ("manual_check")
                assert (stored["status"]) == ("unknown")
                assert (stored["status_stop_reason"]) == ("transport_error_after_add")
                assert (stored["service_number"]) == (2)
                assert (stored["fallback_reason"]) == ("insufficient_funds")
                deadline = time.monotonic() + 2.0
                while not mock_alert.called and time.monotonic() < deadline:
                    time.sleep(0.01)
                mock_alert.assert_called_once()
                assert (mock_alert.call_args.kwargs["service_number"]) == (2)
                assert (mock_buyer_msg.call_args.args[2]) == (
                    buyer_messages.BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT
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
                    "get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 10.0, "currency": "RUB"},
                ),
                mock.patch.object(
                    panel_submission_store,
                    "upsert_order_data",
                    side_effect=sqlite3.OperationalError("simulated write failure"),
                ),
                mock.patch.object(panel_submission_outcomes, "send_admin_order_alert") as mock_admin_alert,
                mock.patch.object(panel_submission_outcomes, "send_buyer_message"),
                mock.patch.object(panel_submission, "send_buyer_message"),
                mock.patch.object(buyer_flow, "send_buyer_message"),
                mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                mock.patch.object(panel_submission, "apply_refund_gate", return_value=False),
            ):
                buyer_state.upsert_buyer_flow_order_record(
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
                ctx = buyer_state.build_waiting_context_from_order(storage.get_order_data("FP_DUP1"))
                ctx["link"] = "https://t.me/test_chan"
                waiting["FP_DUP1"] = dict(ctx)
                dummy_cardinal = SimpleNamespace()

                panel_submission.process_link_without_confirmation(dummy_cardinal, dict(ctx))

                assert (len(add_calls)) == (1)
                assert ("FP_DUP1") not in (waiting)
                stored = storage.get_order_data("FP_DUP1")
                assert stored["panel_add_submitted"]
                assert (stored["buyer_flow_state"]) == (engine.BUYER_STATE_FAILED)
                assert (stored["panel_status"]) == ("manual_check")
                assert (stored["status_stop_reason"]) == ("persist_failed_after_add")
                assert (stored["candidate_panel_order_id"]) == (991001)
                mock_admin_alert.assert_called_once()

                handled = buyer_flow.handle_buyer_flow_message(dummy_cardinal, "да", 42, 777)
                assert not (handled)
                panel_submission.process_link_without_confirmation(dummy_cardinal, dict(ctx))
                assert (len(add_calls)) == (1)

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
                    "get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 10.0, "currency": "RUB"},
                ),
                mock.patch.object(panel_submission_outcomes, "send_buyer_message"),
                mock.patch.object(panel_submission, "send_buyer_message"),
                mock.patch.object(panel_submission_outcomes, "send_order_started_notification"),
                mock.patch.object(panel_submission_outcomes, "check_order_status"),
                mock.patch.object(panel_submission, "apply_refund_gate", return_value=False),
            ):
                buyer_state.upsert_buyer_flow_order_record(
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
                race_ctx = buyer_state.build_waiting_context_from_order(storage.get_order_data("FP_RACE"))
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

                assert (errors) == ([])
                assert (len(add_calls)) == (1)
                assert (storage.get_order_data("FP_RACE")["panel_order_id"]) == (991001)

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
                    "get_panel_balance_for_risk_check",
                    return_value={"ok": True, "balance": 10.0, "currency": "RUB"},
                ),
                mock.patch.object(panel_submission_outcomes, "send_order_started_notification"),
                mock.patch.object(panel_submission_outcomes, "check_order_status"),
                mock.patch.object(panel_submission_outcomes, "send_buyer_message"),
                mock.patch.object(panel_submission, "send_buyer_message"),
                mock.patch.object(panel_submission, "apply_refund_gate", return_value=False),
            ):
                buyer_state.upsert_buyer_flow_order_record(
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
                ctx = buyer_state.build_waiting_context_from_order(storage.get_order_data("FP_LOT2"))
                ctx["link"] = "https://t.me/second_lot"

                panel_submission.process_link_without_confirmation(SimpleNamespace(), ctx)

                assert (calls) == ([(1, 55), (3, 202)])
                stored = storage.get_order_data("FP_LOT2")
                assert (stored["panel_order_id"]) == (5050)
                assert (stored["service_number"]) == (3)
                assert stored["fallback_used"]




    def test_completed_order_ignores_trailing_mention_or_link_messages(self):
        from src.core import buyer_flow

        completed_order = {
            "order_id": "FP-DONE-1",
            "chat_id": 500,
            "buyer_id": 77,
            "status": "completed",
            "buyer_flow_state": buyer_flow.BUYER_STATE_COMPLETED,
            "panel_order_id": 9001,
        }
        cardinal = mock.MagicMock()
        with (
            mock.patch.object(buyer_flow, "get_waiting_candidates_for_message", return_value=[]),
            mock.patch.object(buyer_flow, "get_buyer_orders", return_value=[completed_order]),
            mock.patch.object(buyer_flow, "send_buyer_message") as send_mock,
            mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False) as refund_mock,
        ):
            handled = buyer_flow.handle_buyer_flow_message(cardinal, "@new_channel", 77, 500)
        assert not (handled)
        send_mock.assert_not_called()
        refund_mock.assert_not_called()

    def testupsert_buyer_flow_order_record_preserves_zero_order_price(self):
        from src.core import buyer_state, engine
        from src.storage import db_orders

        db_orders.upsert_order_dict({"order_id": "FP-FREE-1", "summa": 99.0})
        ok = buyer_state.upsert_buyer_flow_order_record(
            chat_id=10,
            buyer_id=20,
            buyer_username="buyer",
            order_id_funpay="FP-FREE-1",
            lot_title="Promo",
            order_price=0.0,
            order_amount=1,
            service_id=5,
            real_amount=100,
            service_number=1,
            state=engine.BUYER_STATE_WAITING_LINK,
        )
        assert ok
        stored = db_orders.get_order("FP-FREE-1")
        assert (stored["summa"]) == (0.0)
        assert (stored["order_price"]) == (0.0)

    def test_buyer_flow_reminder_invalid_scheme_and_no_confirm_submission(self):
        from src.core import buyer_flow

        assert buyer_flow._normalize_buyer_confirm_action("  ДА!  ") == "да"
        sent: list[str] = []
        with (
            mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda _c, _cid, txt: sent.append(txt)),
            mock.patch.object(buyer_flow, "update_order_fields") as upd_spy,
        ):
            assert buyer_flow._maybe_send_confirm_reminder(SimpleNamespace(), 10, {"order_id": "REM1", "last_prompt_ts": None}) is True
            upd_spy.assert_called_once()
            assert buyer_flow._maybe_send_confirm_reminder(SimpleNamespace(), 10, {"order_id": "REM1", "last_prompt_ts": rt.now_str()}) is False

        sent.clear()
        with (
            mock.patch.object(buyer_flow, "extract_buyer_target", return_value=None),
            mock.patch.object(buyer_flow, "looks_like_link_without_https", return_value=True),
            mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda _c, _cid, txt: sent.append(txt)),
        ):
            assert buyer_flow._handle_waiting_link_message(SimpleNamespace(), {"order_id": "L1"}, "example.com/post", 1, 10) is True
            assert len(sent) == 1
        with (
            mock.patch.object(buyer_flow, "extract_buyer_target", return_value=None),
            mock.patch.object(buyer_flow, "looks_like_link_without_https", return_value=False),
            mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda _c, _cid, txt: sent.append(txt)),
        ):
            assert buyer_flow._handle_waiting_link_message(SimpleNamespace(), {"order_id": "L1"}, "just hello", 1, 10) is False

        # Order already sent to panel blocks new link input
        sent.clear()
        with (
            mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
            mock.patch.object(buyer_flow, "get_order_data", return_value={"order_id": "L2", "panel_add_submitted": True}),
            mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda _c, _cid, txt: sent.append(txt)),
        ):
            rec, ctx, st = buyer_flow._prepare_waiting_order_context(SimpleNamespace(), {"order_id": "L2"}, "L2", 1, 10, rt.STATE)
            assert rec is None and ctx is None and st == ""
            assert len(sent) == 1

        # confirm_link=False submits immediately without confirmation prompt
        with (
            mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
            mock.patch.object(buyer_flow, "get_order_data", return_value={"order_id": "L3", "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK}),
            mock.patch.object(buyer_flow, "load_config", return_value={"confirm_link": False}),
            mock.patch.object(buyer_flow, "is_valid_buyer_target", return_value=(True, "")),
            mock.patch.object(buyer_flow, "save_waiting_context", return_value=True),
            mock.patch.object(buyer_flow, "process_link_without_confirmation") as proc_spy,
            mock.patch.object(buyer_flow, "build_waiting_context_from_order", return_value={"order_id_funpay": "L3"}),
        ):
            assert buyer_flow._handle_waiting_link_message(SimpleNamespace(), {"order_id": "L3"}, "https://t.me/ok", 1, 10) is True
            proc_spy.assert_called_once()

