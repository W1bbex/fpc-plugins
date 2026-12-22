import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import (
    buyer_commands,
    buyer_flow,
    buyer_messages,
    buyer_state,
    engine,
    panel_submission,
    panel_submission_outcomes,
)
from src.storage import storage


class BuyerFlowEdgeTests:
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
                        buyer_commands.handle_buyer_link_command(cardinal, "!ссылка", 70, 700)
                        assert storage.get_order_data("FP-PAUSE-NO-CACHE")["buyer_flow_state"] == engine.BUYER_STATE_WAITING_LINK
                        assert "возобновлено" in sent[-1][1]
                        cached_resumed = rt.STATE.waiting_for_link["FP-PAUSE-NO-CACHE"]
                        assert "created_ts" in cached_resumed
                        assert "updated_ts" in cached_resumed

                        buyer_commands.handle_buyer_link_command(cardinal, "!ссылка", 71, 701)
                        conf_row = storage.get_order_data("FP-CONF-NO-CACHE")
                        assert conf_row["buyer_flow_state"] == engine.BUYER_STATE_WAITING_LINK
                        assert conf_row.get("saved_link") is None
                        assert "сброшена" in sent[-1][1]

                        buyer_commands.handle_buyer_link_command(cardinal, "!ссылка", 72, 702)
                        assert storage.get_order_data("FP-WAIT-TOGGLE")["buyer_flow_state"] == engine.BUYER_STATE_LINK_PAUSED
                        assert "приостановлено" in sent[-1][1]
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
                    buyer_state.transition_waiting_state(
                        caller_ctx,
                        "FP-WAIT-COPY",
                        72,
                        702,
                        engine.BUYER_STATE_WAITING_LINK,
                    )
                    assert rt.STATE.waiting_for_link["FP-WAIT-COPY"] is not caller_ctx
            finally:
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link.update(orig_wait)

    def test_buyer_orders_sorts_float_created_at_and_order_price_without_value_error(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                ok = buyer_state.upsert_buyer_flow_order_record(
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
                assert ok
                record = db_orders.get_order("FP-TEST-1")
                assert record["summa"] == 150.50

                record2 = dict(record)
                record2["order_id"] = "FP-TEST-2"
                record2["created_at"] = "2000000000.5"
                db_orders.upsert_order_dict(record2)

                orders_list = buyer_state.get_buyer_orders(456, 123)
                assert len(orders_list) == 2
                assert orders_list[0]["order_id"] == "FP-TEST-2"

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
                    handled = buyer_flow.handle_buyer_flow_message(
                        fake_cardinal,
                        "https://t.me/test_channel",
                        999,
                        888,
                    )
                    assert handled
                updated = db_orders.get_order("ORD-PAUSED-1")
                assert updated["buyer_flow_state"] == buyer_flow.BUYER_STATE_WAITING_CONFIRM
                assert updated["saved_link"] == "https://t.me/test_channel"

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
            mock.patch("src.core.buyer_commands.send_buyer_message") as mock_send,
        ):
            res = buyer_commands.handle_buyer_link_command(c, "!ссылка", "buyer_1", 999)
            assert res
            mock_send.assert_called_once()
            assert "передан в работу" in mock_send.call_args[0][2]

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
                assert any(999 == cid and "временно недоступен" in txt for cid, txt in sent_buyer_messages)
                fresh = storage.get_order_data("FPFAIL1")
                assert fresh.get("buyer_flow_state") != engine.BUYER_STATE_REFUNDED
                assert fresh.get("status") == "pending"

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
                def _fake_claim_noconf(*_args, **_kwargs):
                    storage.update_order_fields("FP-NOCONF", panel_add_submitted=1)

                with (
                    mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "load_config", return_value={"confirm_link": False}),
                    mock.patch.object(buyer_flow, "process_link_without_confirmation", side_effect=_fake_claim_noconf) as submit_mock,
                    mock.patch.object(buyer_flow, "clear_selected_order_for_buyer") as clear_mock,
                ):
                    handled = buyer_flow._handle_waiting_link_message(
                        fake_c, order_rec, "https://t.me/test_channel", 201, 101
                    )
                assert handled
                submit_mock.assert_called_once()
                assert submit_mock.call_args.args[1]["link"] == "https://t.me/test_channel"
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
                with mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))):
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "example.com/no_scheme", 202, 102)
                assert buyer_flow.INVALID_LINK_SCHEME_TEXT in [txt for _, txt in sent]
                sent.clear()

                # Arbitrary non-confirm text delegates to reminder helper
                with mock.patch.object(buyer_flow, "_maybe_send_confirm_reminder", return_value=True) as rem_mock:
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "привет", 202, 102)
                rem_mock.assert_called_once()

                # Replacement link updates saved_link and re-prompts confirmation
                with (
                    mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "_send_link_confirmation_prompt") as prompt_mock,
                ):
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "https://t.me/replaced", 202, 102)
                prompt_mock.assert_called_once_with(fake_c, 102, "FP-CONF1", "https://t.me/replaced")

                # "-" resets waiting state back to waiting_link
                with (
                    mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))),
                ):
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "-", 202, 102)
                assert storage.get_order_data("FP-CONF1")["buyer_flow_state"] == engine.BUYER_STATE_WAITING_LINK
                assert any("сброшены" in txt for _, txt in sent)
                sent.clear()

                # "+" without saved link asks for link again
                storage.update_order_fields("FP-CONF1", buyer_flow_state=engine.BUYER_STATE_WAITING_CONFIRM, saved_link=None)
                with (
                    mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))),
                ):
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, storage.get_order_data("FP-CONF1"), "+", 202, 102)
                assert any("не найдены" in txt for _, txt in sent)

                # "+" with saved link submits order
                storage.update_order_fields("FP-CONF1", buyer_flow_state=engine.BUYER_STATE_WAITING_CONFIRM, saved_link="https://t.me/final")
                def _fake_claim_conf(*_args, **_kwargs):
                    storage.update_order_fields("FP-CONF1", panel_add_submitted=1)

                with (
                    mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "process_link_without_confirmation", side_effect=_fake_claim_conf) as submit_mock,
                    mock.patch.object(buyer_flow, "clear_selected_order_for_buyer") as clear_mock,
                ):
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, storage.get_order_data("FP-CONF1"), "+", 202, 102)
                submit_mock.assert_called_once()
                assert submit_mock.call_args.args[1]["link"] == "https://t.me/final"
                clear_mock.assert_called_once_with(202, 102, app_state=rt.STATE)

    def test_waiting_confirm_bare_word_does_not_overwrite_saved_url_and_paused_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP-KEEPURL",
                            "chat_id": 103,
                            "buyer_id": 203,
                            "buyer_flow_state": engine.BUYER_STATE_WAITING_CONFIRM,
                            "saved_link": "https://t.me/original_channel",
                            "funpay_status": "open",
                        }
                    ]
                )
                order_rec = storage.get_order_data("FP-KEEPURL")
                fake_c = SimpleNamespace(send_message=mock.MagicMock())
                with (
                    mock.patch.object(buyer_flow, "_maybe_send_confirm_reminder", return_value=True) as rem_mock,
                    mock.patch.object(buyer_flow, "_replace_waiting_link") as rep_mock,
                ):
                    assert buyer_flow._handle_waiting_confirm_message(fake_c, order_rec, "customword", 203, 103)
                rep_mock.assert_not_called()
                rem_mock.assert_called_once()
                assert storage.get_order_data("FP-KEEPURL")["saved_link"] == "https://t.me/original_channel"

                # Early return from process_link_without_confirmation keeps selected order
                custom_state = rt.AppState(running=True)
                custom_state.buyer_order_selection["buyer:203"] = "FP-KEEPURL"
                with (
                    mock.patch.object(buyer_flow, "apply_refund_gate", return_value=False),
                    mock.patch.object(buyer_flow, "process_link_without_confirmation"),
                ):
                    assert buyer_flow._handle_waiting_confirm_message(
                        fake_c, order_rec, "+", 203, 103, app_state=custom_state
                    )
                assert custom_state.buyer_order_selection.get("buyer:203") == "FP-KEEPURL"

        # Non-paused orders do not trigger apply_refund_gate or block message in _try_resume_paused_order_for_link
        for non_paused_state in (engine.BUYER_STATE_PANEL_CREATED, engine.BUYER_STATE_FAILED):
            non_paused = {"order_id": "FP-NP", "buyer_flow_state": non_paused_state}
            with (
                mock.patch.object(buyer_flow, "get_buyer_orders", return_value=[non_paused]),
                mock.patch.object(buyer_flow, "apply_refund_gate") as gate_mock,
                mock.patch.object(buyer_flow, "send_buyer_message") as send_mock,
            ):
                handled, cands = buyer_flow._try_resume_paused_order_for_link(
                    SimpleNamespace(), "https://t.me/other", 1, 2, rt.AppState(running=True)
                )
            assert (handled, cands) == (False, [])
            gate_mock.assert_not_called()
            send_mock.assert_not_called()

    def test_buyer_flow_message_lists_multiple_waiting_candidates(self):
        cands = [{"order_id": "FP-1"}, {"order_id": "FP-2"}]
        sent = []
        fake_c = SimpleNamespace()
        with (
            mock.patch.object(buyer_flow, "get_waiting_candidates_for_message", return_value=cands),
            mock.patch.object(buyer_flow, "choose_waiting_candidate", return_value=None),
            mock.patch.object(buyer_flow, "send_buyer_message", side_effect=lambda c, cid, txt: sent.append((cid, txt))),
        ):
            assert not buyer_flow.handle_buyer_flow_message(fake_c, "просто вопрос", 301, 401)
            assert sent == []
            assert buyer_flow.handle_buyer_flow_message(fake_c, "https://t.me/multi", 301, 401)
        assert len(sent) == 1
        assert "!ссылка" in sent[0][1]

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
                    assert ok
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
                    mock.patch.object(panel_submission, "apply_refund_gate", return_value=False),
                    mock.patch.object(panel_submission, "get_panel_balance_for_risk_check", return_value=None),
                    mock.patch.object(panel_submission, "send_order_to_service", side_effect=_renumber_during_add),
                    mock.patch("src.core.panel_submission_outcomes._notify_created_order_side_effects") as notify_mock,
                    mock.patch("src.core.panel_submission_outcomes.schedule_single_panel_balance_refresh") as bal_mock,
                ):
                    panel_submission.process_link_without_confirmation(fake_c, order_payload)

                stored = storage.get_order_data("FP-RENUM-1")
                assert stored["service_number"] == 3
                assert stored["panel_uid"] == "pnl_stable_orig"
                assert stored["id_zakaz"] == 998877
                assert notify_mock.call_args.kwargs["service_number"] == 3
                assert bal_mock.call_args.args[0] == 3

    def test_manual_check_buyer_text_reflects_actual_seller_notification_delivery(self):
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
                assert not notifications.send_lot_match_manual_alert("FP-NOCHAT-1", "Desc", {"error": "not_found"})
                assert not notifications.send_transport_error_after_add_alert(
                        "FP-NOCHAT-2", 1, 10, 100, "https://t.me/x", "timeout", "detail"
                    )

                buyer_sent = []
                fake_c = SimpleNamespace()
                ambiguous_res = {
                    "error": "ambiguous_match",
                    "matches": [{"lot_key": "lot_1", "name": "L1"}, {"lot_key": "lot_2", "name": "L2"}],
                }
                from src.core import funpay_order_intake

                with mock.patch.object(funpay_order_intake, "send_buyer_message", side_effect=lambda *a: buyer_sent.append(a[2])):
                    funpay_order_intake.handle_unmatched_order(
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
                assert buyer_sent[-1] == buyer_messages.BUYER_LOT_MATCH_MANUAL_UNNOTIFIED_TEXT

                with mock.patch.object(panel_submission_outcomes, "send_buyer_message", side_effect=lambda *a: buyer_sent.append(a[2])):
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
                assert buyer_sent[-1] == buyer_messages.BUYER_ADD_TRANSPORT_MANUAL_UNNOTIFIED_TEXT

                # 2. Configured chat & successful send -> buyer receives Seller Notified message
                storage.save_config({"notification_chat_id": 12345, "services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "K1"}}})
                with (
                    mock.patch.object(notifications, "send_tg_notification", return_value=True),
                    mock.patch.object(panel_submission_outcomes, "send_buyer_message", side_effect=lambda *a: buyer_sent.append(a[2])),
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
                assert buyer_sent[-1] == buyer_messages.BUYER_ADD_TRANSPORT_MANUAL_TEXT
