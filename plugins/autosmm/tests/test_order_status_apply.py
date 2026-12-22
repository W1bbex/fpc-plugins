import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import engine, order_status_apply, orders
from src.services import currency
from src.storage import db_order_claims, storage


class OrdersStatusApplyTests:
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
                        "fetch_batch_order_status",
                        return_value={
                            "ok": True,
                            "entries": {
                                "801": {"status": "Completed", "remains": 0, "charge": 1.0},
                                "802": {"status": "Completed", "remains": 0, "charge": 1.0},
                            },
                        },
                    ),
                    mock.patch.object(orders, "apply_status_result", side_effect=apply_and_stop),
                ):
                    orders._check_pending_orders_batch(mock.MagicMock())

                assert len(applied_ids) == 1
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
                with mock.patch.object(orders, "send_completion_notification_if_needed"):
                    orders.apply_status_result(
                        mock.MagicMock(),
                        row,
                        {"ok": True, "status": "completed", "charge": 1.0, "remains": 0},
                    )
                    after_done = storage.get_order_data("FP-MONO-1")
                    assert after_done["status"] == "completed"
                    assert after_done["progress_percent"] == 100

                    # Delayed pending result (direct call & stale sequence) must not revert completed
                    orders.apply_status_result(
                        mock.MagicMock(),
                        dict(after_done),
                        {"ok": True, "status": "pending", "charge": 1.0, "remains": 80},
                    )
                    stale_seq = max(0, int(after_done.get("status_applied_seq") or 1) - 1)
                    orders.apply_status_result(
                        mock.MagicMock(),
                        dict(after_done),
                        {"ok": True, "status": "pending", "charge": 1.0, "remains": 80},
                        request_seq=stale_seq,
                    )
                    stored = storage.get_order_data("FP-MONO-1")
                    assert stored["status"] == "completed"
                    assert stored["progress_percent"] == 100
                    assert stored["done_quantity"] == 100

                    # Explicit refill transition remains allowed
                    orders.apply_status_result(
                        mock.MagicMock(),
                        dict(stored),
                        {"ok": True, "status": "pending", "charge": 1.0, "remains": 25},
                        allow_completed_regression=True,
                    )
                    refilled = storage.get_order_data("FP-MONO-1")
                    assert refilled["status"] == "pending"
                    assert refilled["progress_percent"] == 75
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
                    mock.patch.object(orders, "fetch_single_order_status", side_effect=slow_fetch),
                    mock.patch.object(orders, "fetch_batch_order_status", side_effect=fast_batch),
                    mock.patch.object(orders, "send_completion_notification_if_needed"),
                ):
                    t_slow = threading.Thread(
                        target=orders._sync_single_order_status,
                        args=(cardinal, dict(row)),
                        kwargs={"background_sync": True},
                    )
                    t_slow.start()
                    assert entered_slow.wait(timeout=5)

                    orders._check_pending_orders_batch(cardinal)
                    after_fast = storage.get_order_data("FP-RACE-1")
                    assert after_fast["status"] == "completed"
                    assert after_fast["progress_percent"] == 100

                    release_slow.set()
                    t_slow.join(timeout=5)

                final = storage.get_order_data("FP-RACE-1")
                assert final["status"] == "completed"
                assert final["progress_percent"] == 100
                assert final["done_quantity"] == 100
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
                claimed, reason, _ = db_order_claims.claim_order_for_panel_submission(
                    "FP-ROLLBACK-1",
                    saved_link="https://t.me/rollback",
                    service_number=1,
                    seed_fields={"chat_id": 77, "quantity": 100, "summa": 50.0},
                )
                assert claimed
                assert reason == "claimed"

                with (
                    mock.patch.object(
                        db_orders,
                        "update_order_fields_on_conn",
                        side_effect=RuntimeError("simulated second step failure"),
                    ),
                    pytest.raises(RuntimeError),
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
                assert row is not None
                assert row.get("panel_order_id") is None
                assert row.get("id_zakaz") is None
                assert row["status_stop_reason"] == "panel_add_in_flight"
                assert row["panel_status"] == "manual_check"
                assert row["buyer_flow_state"] == engine.BUYER_STATE_FAILED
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
                        "fetch_batch_order_status",
                        return_value={"ok": False, "error": "unsupported_action", "detail": "disabled"},
                    ),
                    mock.patch.object(
                        orders,
                        "fetch_single_order_status",
                        return_value={"ok": True, "status": "completed", "charge": 5.0, "currency": "RUB", "remains": 0},
                    ) as single_mock,
                    mock.patch.object(orders, "send_completion_notification_if_needed"),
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
                    assert row["status"] == "completed"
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
                        "fetch_batch_order_status",
                        return_value={"ok": False, "error": "invalid_api_key", "detail": "bad key"},
                    ),
                    mock.patch.object(orders, "fetch_single_order_status") as single_auth_mock,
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
                assert orders.find_order_by_any_order_ref("777") is None
                scoped = orders.find_order_by_any_order_ref(
                    "777",
                    buyer_id=101,
                    buyer_chat_id=1001,
                    access_checker=buyer_state.buyer_can_access_order,
                )
                assert scoped is not None
                assert scoped["order_id"] == "FP-BUYER-1"

    def test_manual_check_alert_skips_when_unclaimed_even_without_snapshot(self):
        from src.services import notifications

        sent = []
        fake_bot = SimpleNamespace(send_message=lambda cid, text, **kw: sent.append((cid, text)))
        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch.object(notifications, "load_config", return_value={"notification_chat_id": 123}),
            mock.patch.object(db_order_claims, "claim_manual_check_alert", return_value=(False, None)),
        ):
            notifications.send_manual_check_alert_once({"order_id": "FP-MISS", "manual_check_alert_sent": False}, "err")
        assert sent == []

    def test_start_notification_charge_skips_panel_errors(self):
        from src.services import notifications

        with (
            mock.patch.object(notifications, "validate_api_key_for_action", return_value=None),
            mock.patch.object(
                notifications,
                "panel_api_json",
                return_value=(SimpleNamespace(status_code=200), {"error": "Pending charge unavailable"}, "", False),
            ),
            mock.patch.object(notifications, "update_order_charge_and_net") as update_charge_mock,
        ):
            res = notifications._fetch_start_notification_charge(
                "FP-NOCHARGE", 111, "https://p.example/api/v2", "k", 100.0, 1
            )
        assert res == (None, None, None, None, None)
        update_charge_mock.assert_not_called()

    def test_partial_panel_status_marks_failed_and_alerts_once(self):
        from src.core import buyer_messages

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(order_status_apply, "send_manual_check_alert_once") as alert_mock,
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
                orders.apply_status_result(
                    SimpleNamespace(),
                    rec,
                    {"ok": True, "status": "partial", "charge": 10.0, "currency": "RUB", "remains": 40},
                )
                stored = storage.get_order_data("FP-PARTIAL-1")
                assert stored["buyer_flow_state"] == engine.BUYER_STATE_FAILED
                alert_mock.assert_called_once()
                assert buyer_messages._buyer_status_label(stored) == "выполнен частично (требует проверки)"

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

        assert len(sent_bot) == 1
        assert "стоимость уточняется" in sent_bot[0][1]
        assert "Профит: уточняется" in sent_bot[0][1]
        assert "0.00 RUB" not in sent_bot[0][1]

    def test_panel_status_without_currency_defaults_to_order_currency(self):
        from src.core import panel_status_parser
        from src.storage import db, db_orders

        entry = {"status": "Completed", "charge": "25.00"}
        parsed = panel_status_parser.build_status_result_from_entry(entry)
        assert parsed["ok"]
        assert parsed["currency"] is None
        assert parsed["charge"] == "25.00"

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
                orders.apply_status_result(fake_cardinal, rec, parsed)
                updated = db_orders.get_order("ORD-RUB-1")
                assert updated["currency"] == "RUB"
                assert updated["spent"] == 25.0
                assert updated["chistota"] == 25.0

    def test_notifications_charge_handles_missing_currency_without_name_error(self):
        import os
        from functools import partial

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
                    currency="RUB",
                )
                with (
                    mock.patch.object(
                        notifications,
                        "panel_api_json",
                        return_value=(None, {"status": "Completed", "charge": "5.0"}, "", False),
                    ),
                    mock.patch.object(
                        notifications,
                        "get_cached_service_balance",
                        return_value={"currency": "USD"},
                    ) as balance,
                    mock.patch.object(
                        notifications,
                        "compute_order_profit_rub",
                        partial(notifications.compute_order_profit_rub, allow_network=False),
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
                    balance.assert_called_once_with(1)
                    assert spent == 5.0
                    assert cur == "USD"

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
                    mock.patch.object(order_status_apply, "get_cached_service_balance", return_value={"currency": "USD"}),
                    mock.patch.object(order_status_apply, "compute_order_profit_rub", wraps=currency.compute_order_profit_rub) as profit_spy,
                    mock.patch("src.services.currency.get_rate_to_rub", return_value=90.0),
                ):
                    orders.apply_status_result(fake_c, order_rec, result)
                    assert profit_spy.called
                    call_currency = profit_spy.call_args[0][2]
                    assert call_currency == "USD"

    def test_seq_state_lock_is_leaf_lock_and_avoids_abba_deadlock(self):
        import os

        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp_dir:
            test_db = os.path.join(tmp_dir, "seq_lock.db")
            db.init_db(test_db)
            with mock.patch.object(rt.PATHS, "db_path", test_db):
                db_orders.upsert_order(
                    chat_id=10,
                    order_id="SEQ_LOCK_1",
                    panel_order_id=1,
                    status="pending",
                    chistota=0.0,
                    customer_url="https://example.com",
                    quantity=10,
                    service_number=1,
                    status_applied_seq=42,
                )
                seq_state = rt.STATE.order_seq
                seq_state.seeded_db = None
                seq_state.counter = 0

                db_entered = threading.Event()
                allow_db_finish = threading.Event()
                orig_get_max = order_status_apply.get_max_status_applied_seq
                lock_state_in_db: list[bool] = []
                errors: list[Exception] = []

                def slow_get_max(*args, **kwargs):
                    # Verify seq_state.lock is NOT held when reading the database.
                    acquired = seq_state.lock.acquire(blocking=False)
                    if acquired:
                        seq_state.lock.release()
                    lock_state_in_db.append(not acquired)
                    db_entered.set()
                    allow_db_finish.wait(timeout=2.0)
                    return orig_get_max(*args, **kwargs)

                def worker_restore():
                    try:
                        order_status_apply.notify_orders_restored()
                    except Exception as exc:
                        errors.append(exc)

                def worker_apply():
                    try:
                        assert db_entered.wait(timeout=2.0)
                        with order_status_apply.ORDERS_LOCK:
                            seq = order_status_apply.next_order_status_seq()
                            assert seq >= 1
                        allow_db_finish.set()
                    except Exception as exc:
                        allow_db_finish.set()
                        errors.append(exc)

                with mock.patch.object(order_status_apply, "get_max_status_applied_seq", side_effect=slow_get_max):
                    t_restore = threading.Thread(target=worker_restore)
                    t_apply = threading.Thread(target=worker_apply)
                    t_restore.start()
                    t_apply.start()
                    t_restore.join(timeout=3.0)
                    t_apply.join(timeout=3.0)

                assert not t_restore.is_alive()
                assert not t_apply.is_alive()
                assert errors == []
                assert all(held is False for held in lock_state_in_db)
                assert seq_state.counter >= 42

    def test_is_stale_status_update_blocks_duplicate_seq_and_terminal_regression(self):
        assert order_status_apply.is_stale_status_update(
            {"status": "pending", "status_applied_seq": 5}, mapped_status="completed", request_seq=5
        ) is not None
        for terminal in ("completed", "canceled", "fail"):
            for target in (None, "pending", "unknown"):
                reason = order_status_apply.is_stale_status_update(
                    {"status": terminal, "status_applied_seq": 1}, mapped_status=target, request_seq=2
                )
                assert reason is not None, (terminal, target)
        assert order_status_apply.is_stale_status_update(
            {"status": "pending", "status_applied_seq": 5}, mapped_status="completed", request_seq=6
        ) is None

