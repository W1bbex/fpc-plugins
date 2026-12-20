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
from src.storage import db_order_claims, storage


class OrdersRetriesAndErrorsTests:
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
                assert delivered_1 == 0
                assert not db_orders.get_order("FP-COMP-RETRY")["completed_notification_sent"]
                assert state.completion_notify_retries["FP-COMP-RETRY"]["attempts"] == 1

                # Before backoff expires, no retry should happen even if sending would succeed.
                should_fail = False
                delivered_early = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=110.0
                )
                assert delivered_early == 0
                assert sent == []

                # After backoff expires, notification is delivered once and state is cleared.
                delivered_2 = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=170.0
                )
                assert delivered_2 == 1
                assert len(sent) == 1
                assert sent[0][0] == 777
                assert db_orders.get_order("FP-COMP-RETRY")["completed_notification_sent"]
                assert "FP-COMP-RETRY" not in state.completion_notify_retries

                # Subsequent pass must not duplicate.
                delivered_3 = orders._retry_pending_completion_notifications(
                    fake_c, app_state=state, now_monotonic=500.0
                )
                assert delivered_3 == 0
                assert len(sent) == 1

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

                assert attempts_seen == orders.COMPLETION_NOTIFY_MAX_RETRY_ATTEMPTS
                assert not db_orders.get_order("FP-COMP-MAX")["completed_notification_sent"]

    def test_apply_status_result_distinguishes_unknown_charge_from_explicit_zero_and_preserves_prior(self):
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(orders, "send_completion_notification_if_needed"),
                mock.patch("src.services.currency.get_rate_to_rub", return_value=1.0),
            ):
                # 1) Missing charge marks charge_known=False and does NOT inflate chistota
                db_orders.upsert_order(
                    100, "FP-UNK-CH", 701, "pending", 200.0, "https://t.me/a", 100, 1, funpay_status="open"
                )
                orders.apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-UNK-CH"),
                    {"ok": True, "status": "completed", "charge": None, "currency": "RUB", "remains": 0},
                )
                unk = storage.get_order_data("FP-UNK-CH")
                assert not unk.get("charge_known")
                assert unk.get("spent_rub") is None
                assert unk.get("chistota") == 0.0

                # 2) Subsequent poll missing charge preserves prior recorded charge
                db_orders.upsert_order(
                    100, "FP-KEEP-CH", 702, "pending", 200.0, "https://t.me/b", 100, 1, funpay_status="open"
                )
                orders.apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-KEEP-CH"),
                    {"ok": True, "status": "pending", "charge": "15.0", "currency": "RUB", "remains": 50},
                )
                orders.apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-KEEP-CH"),
                    {"ok": True, "status": "completed", "charge": None, "currency": "RUB", "remains": 0},
                )
                kept = storage.get_order_data("FP-KEEP-CH")
                assert kept.get("charge_known")
                assert kept["spent"] == pytest.approx(15.0, abs=1e-7)
                assert kept["spent_rub"] == pytest.approx(15.0, abs=1e-7)
                assert kept["chistota"] == pytest.approx(185.0, abs=1e-7)

                # 3) Explicit zero charge records charge_known=True and full net profit
                db_orders.upsert_order(
                    100, "FP-ZERO-CH", 703, "pending", 200.0, "https://t.me/c", 100, 1, funpay_status="open"
                )
                orders.apply_status_result(
                    SimpleNamespace(),
                    storage.get_order_data("FP-ZERO-CH"),
                    {"ok": True, "status": "completed", "charge": "0", "currency": "RUB", "remains": 0},
                )
                zero = storage.get_order_data("FP-ZERO-CH")
                assert zero.get("charge_known")
                assert zero["spent"] == pytest.approx(0.0, abs=1e-7)
                assert zero["spent_rub"] == pytest.approx(0.0, abs=1e-7)
                assert zero["chistota"] == pytest.approx(200.0, abs=1e-7)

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
                won, _snap = db_order_claims.claim_completion_notification(
                    "FP-LEASE-CRASH", lease_seconds=60.0, now_ts=1000.0
                )
                assert won
                after_claim = db_orders.get_order("FP-LEASE-CRASH")
                assert not after_claim["completed_notification_sent"]
                assert after_claim["completion_notify_state"] == "sending"

                # Active lease blocks concurrent re-claim
                second_win, _ = db_order_claims.claim_completion_notification(
                    "FP-LEASE-CRASH", lease_seconds=60.0, now_ts=1020.0
                )
                assert not second_win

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
                assert delivered == 1
                assert len(sent) == 1
                final = db_orders.get_order("FP-LEASE-CRASH")
                assert final["completed_notification_sent"]
                assert final["completion_notify_state"] == "sent"

    def test_welcome_prompt_retry_delivers_pending_and_clears_if_buyer_already_progressed(self):
        import os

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
                    assert orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=10.0) == 0
                    assert db_orders.get_order("FP-WELCOME-1").get("welcome_prompt_pending")

                    # Retry succeeds once FunPay recovers after backoff, and subsequent pass does not duplicate
                    should_fail = False
                    delivered = orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=100.0)
                    assert delivered == 1
                    assert len(sent) == 1
                    assert "FP-WELCOME-1" in sent[0][1]
                    rec_after = db_orders.get_order("FP-WELCOME-1")
                    assert not rec_after.get("welcome_prompt_pending")
                    assert rec_after.get("welcome_prompt_sent")

                    assert orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=500.0) == 0
                    assert len(sent) == 1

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
                    assert orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=600.0) == 0
                    assert len(sent) == 1
                    assert not db_orders.get_order("FP-WELCOME-MOVED").get("welcome_prompt_pending")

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
                    mock.patch.object(orders, "fetch_batch_order_status") as batch_mock,
                    mock.patch.object(orders, "fetch_single_order_status") as single_mock,
                    mock.patch.object(order_status_apply, "send_manual_check_alert_once") as alert_mock,
                ):
                    orders._check_pending_orders_batch(fake_c)
                    batch_mock.assert_not_called()
                    orders._sync_single_order_status(fake_c, db_orders.get_order("FP-MISMATCH-SINGLE"))
                    single_mock.assert_not_called()

                assert alert_mock.call_count == 2
                for oid in ("FP-MISMATCH-BATCH", "FP-MISMATCH-SINGLE"):
                    stored = db_orders.get_order(oid)
                    assert stored["status"] == "unknown"
                    assert stored["panel_status"] == "manual_check"
                    assert stored["status_stop_reason"] == "panel_mismatch"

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
                with mock.patch.object(order_status_apply, "send_manual_check_alert_once") as alert_mock:
                    orders.apply_status_result(
                        fake_c,
                        dict(rec_fail),
                        {"ok": True, "status": "fail", "charge": None, "currency": None},
                        request_seq=10,
                    )
                    orders.apply_status_result(
                        fake_c,
                        dict(rec_canceled),
                        {"ok": True, "status": "canceled", "charge": None, "currency": None},
                        request_seq=11,
                    )
                fake_c.account.refund.assert_not_called()
                assert alert_mock.call_count == 2
                assert "fail" in alert_mock.call_args_list[0].args[1]
                assert "canceled" in alert_mock.call_args_list[1].args[1]
                assert db_orders.get_order("FP-TERM-FAIL")["status"] == "fail"
                assert db_orders.get_order("FP-TERM-CANCELED")["status"] == "canceled"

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
                with mock.patch.object(orders, "fetch_single_order_status", side_effect=_slow_fetch):
                    th.start()
                    assert entered_fetch.wait(timeout=2.0)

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
                    ok, msg = backups.restore_backup_wrapper(restore_payload)
                    assert ok, msg

                    release_fetch.set()
                    th.join(timeout=3.0)
                assert worker_err == []

                # In-flight pre-restore response must NOT overwrite restored pending order
                after_inflight = db_orders.get_order("FP-RESTORE-SEQ")
                assert after_inflight["status"] == "pending"
                assert after_inflight["id_zakaz"] == 999
                assert after_inflight["status_applied_seq"] == 500

                # Subsequent post-restore poll must get seq > 500 and apply cleanly
                with (
                    mock.patch.object(
                        orders,
                        "fetch_single_order_status",
                        return_value={"ok": True, "status": "completed", "charge": 6.0, "currency": "RUB"},
                    ),
                    mock.patch.object(orders, "send_completion_notification_if_needed"),
                ):
                    orders._sync_single_order_status(fake_c, db_orders.get_order("FP-RESTORE-SEQ"))

                after_fresh = db_orders.get_order("FP-RESTORE-SEQ")
                assert after_fresh["status"] == "completed"
                assert after_fresh["status_applied_seq"] > 500

