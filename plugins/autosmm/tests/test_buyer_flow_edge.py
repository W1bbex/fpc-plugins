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
from src.core import (
    buyer_commands,
    buyer_flow,
    buyer_recovery,
    buyer_state,
    engine,
    panel_submission_outcomes,
    panel_submission_store,
)
from src.storage import storage


class BuyerFlowEdgeTests:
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
                buyer_state.upsert_buyer_flow_order_record(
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
                assert ref_row["funpay_status"] == "refunded"
                assert engine.get_buyer_flow_state(ref_row) != engine.BUYER_STATE_WAITING_LINK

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
                buyer_state.upsert_buyer_flow_order_record(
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
                assert engine.get_buyer_flow_state(conf_row) == engine.BUYER_STATE_WAITING_CONFIRM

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
                buyer_state.upsert_buyer_flow_order_record(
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
                assert engine.get_buyer_flow_state(act_row) == engine.BUYER_STATE_PANEL_CREATED
                assert act_row["panel_order_id"] == 501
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
            assert before["panel_status"] == "manual_check"
            assert before["status_stop_reason"] == "transport_error_after_add"

            updated = buyer_state.upsert_buyer_flow_order_record(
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

            assert not updated
            assert storage.get_order_data(order_id) == before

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
                assert row1["summa"] == pytest.approx(120.0, abs=1e-7)
                assert row1["chistota"] == pytest.approx(0.0, abs=1e-7)
                assert row1["panel_order_id"] == 901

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
                assert row2["funpay_status"] == "refunded"
        finally:
            rt.PATHS.db_path = orig_db

    def test_chitchat_messages_without_links_are_ignored_when_no_waiting_orders(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt

        orig_wait = dict(rt.STATE.waiting_for_link)
        try:
            rt.STATE.waiting_for_link.clear()
            get_order_mock = mock.MagicMock()
            send_msg_mock = mock.MagicMock()
            cardinal = SimpleNamespace(
                account=SimpleNamespace(get_order=get_order_mock, send_message=send_msg_mock)
            )
            with mock.patch.object(buyer_flow, "get_waiting_candidates_for_message", return_value=[]):
                for text in ("thanks", "hello", "ok."):
                    handled = buyer_flow.handle_buyer_flow_message(cardinal, text, 555, 8888)
                    assert not handled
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
                    mock.patch.object(buyer_commands, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_commands, "load_config", return_value={"allow_buyer_cancel_before_panel_order": True}),
                    mock.patch.object(buyer_commands, "_can_buyer_refund_pre_panel", return_value=(True, {})),
                    mock.patch.object(buyer_commands, "send_admin_order_alert"),
                    mock.patch.object(buyer_commands, "update_order_fields", side_effect=sqlite3.OperationalError("db busy")),
                ):
                    handled = buyer_commands.handle_buyer_cancel_command(cardinal, "!отмена", 77, 9001)
                assert handled
                assert refund_calls == ["FP-CANCEL-DBFAIL"]
                assert "FP-CANCEL-DBFAIL" not in rt.STATE.waiting_for_link
                combined = "\n".join(txt for _, txt in sent_messages).lower()
                assert "не удалось оформить возврат" not in combined
                assert "отменён" in combined
        finally:
            rt.PATHS.db_path = orig_db
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_wait)

    def test_startup_recovery_does_not_block_and_verifies_refunds_async(self):
        import tempfile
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
                with mock.patch.object(buyer_recovery, "fetch_funpay_statuses_batch", side_effect=slow_batch):
                    buyer_recovery.recover_buyer_flow_runtime(cardinal)
                    assert not batch_finished.is_set()
                    assert "FP-RECOV-ASYNC" in rt.STATE.waiting_for_link
                    assert batch_called.wait(timeout=1.5)
                    gate.set()
                    rt.join_background_threads(timeout=2.0)

                stored = db_orders.get_order("FP-RECOV-ASYNC")
                assert stored["funpay_status"] == "refunded"
                assert stored["buyer_flow_state"] == "refunded"
                assert "FP-RECOV-ASYNC" not in rt.STATE.waiting_for_link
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
                assert stored is not None
                assert stored["panel_status"] == "manual_check"
                assert stored["status_stop_reason"] == "transport_error_after_add"
                assert stored["buyer_flow_state"] == engine.BUYER_STATE_FAILED
                assert stored["fallback_reason"] == "insufficient_funds"
                assert "FP-TR-STATE" not in waiting

    def test_buyer_commands_smm_and_help_dispatch_independently(self):
        sent = []
        cardinal = SimpleNamespace(send_message=lambda cid, text, **kw: sent.append((cid, text)))
        with (
            mock.patch.object(buyer_commands, "get_buyer_orders", return_value=[]),
            mock.patch.object(buyer_commands, "load_config", return_value={"messages": {"buyer_commands": "Help!"}}),
        ):
            assert buyer_commands.handle_buyer_smm_command(cardinal, "!smm", 10, 200)
            assert buyer_commands.handle_buyer_commands_command(cardinal, "!помощь", 10, 200)
            assert not buyer_commands.handle_buyer_smm_command(cardinal, "обычное сообщение", 10, 200)
        assert len(sent) == 2
        assert sent[1] == (200, "Help!")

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
                from src.core import buyer_info_commands

                stubs = self._build_fake_funpay_modules() if "FunPayAPI" not in sys.modules else {}
                orig_events_mod = sys.modules.pop("src.core.funpay_events", None)
                try:
                    with mock.patch.dict(sys.modules, stubs):
                        funpay_events = importlib.import_module("src.core.funpay_events")
                        with (
                            mock.patch.object(
                                buyer_info_commands,
                                "load_config",
                                return_value={"services": {"1": {"api_url": "", "api_key": "k"}}},
                            ),
                            mock.patch.object(buyer_info_commands, "panel_api_json") as panel_json_mock,
                        ):
                            handled = funpay_events._handle_buyer_refill_command(
                                cardinal, "рефилл 321", 555, 5550
                            )
                        assert handled
                        panel_json_mock.assert_not_called()
                        assert sent_buyer == [(5550, buyer_info_commands.REFILL_UNAVAILABLE_TEXT)]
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
        from src.core import buyer_info_commands

        stubs = self._build_fake_funpay_modules() if "FunPayAPI" not in sys.modules else {}
        orig_events_mod = sys.modules.pop("src.core.funpay_events", None)
        try:
            with mock.patch.dict(sys.modules, stubs):
                funpay_events = importlib.import_module("src.core.funpay_events")
                with (
                    mock.patch.object(
                        buyer_info_commands,
                        "resolve_buyer_command_order",
                        return_value={"order_id": "FP-REF-SSRF", "buyer_id": 55, "chat_id": 550, "id_zakaz": 321, "service_number": 1, "funpay_status": "open"},
                    ),
                    mock.patch.object(
                        buyer_info_commands,
                        "load_config",
                        return_value={"services": {"1": {"api_url": "ftp://panel.example/api/v2", "api_key": "KEY123456"}}},
                    ),
                    mock.patch.object(buyer_info_commands, "panel_api_json") as panel_json_mock,
                ):
                    handled = funpay_events._handle_buyer_refill_command(cardinal, "рефилл 321", 55, 550)
                assert handled
                panel_json_mock.assert_not_called()
                assert sent_buyer == [(550, buyer_info_commands.REFILL_UNAVAILABLE_TEXT)]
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
        from src.core import buyer_info_commands
        buyer_info_commands.reset_buyer_command_cooldowns()

        stubs = self._build_fake_funpay_modules() if "FunPayAPI" not in sys.modules else {}
        orig_events_mod = sys.modules.pop("src.core.funpay_events", None)
        try:
            with mock.patch.dict(sys.modules, stubs):
                funpay_events = importlib.import_module("src.core.funpay_events")
                with (
                    mock.patch.object(
                        buyer_info_commands,
                        "resolve_buyer_command_order",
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
                        buyer_info_commands,
                        "load_config",
                        return_value={"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "KEY123456"}}},
                    ),
                    mock.patch.object(buyer_info_commands, "panel_api_json") as panel_json_mock,
                ):
                    handled = funpay_events._handle_buyer_refill_command(cardinal, "рефилл 321", 55, 550)
                assert handled
                panel_json_mock.assert_not_called()
                assert any(cid == 550 and "временно недоступен" in txt for cid, txt in sent_buyer)
        finally:
            sys.modules.pop("src.core.funpay_events", None)
            if orig_events_mod is not None:
                sys.modules["src.core.funpay_events"] = orig_events_mod

