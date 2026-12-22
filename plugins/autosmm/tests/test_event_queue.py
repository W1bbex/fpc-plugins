import importlib
import json
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import runtime as rt  # noqa: E402
from src.storage import storage  # noqa: E402
from src.tg import common as tg_common  # noqa: E402
from src.tg import files as tg_files  # noqa: E402
from src.tg import settings as tg_settings  # noqa: E402


class _NewMessageEvent:
    def __init__(self, message):
        self.message = message


class _NewOrderEvent:
    def __init__(self, order):
        self.order = order


class _OrderStatusChangedEvent:
    def __init__(self, order):
        self.order = order


class _OrderStatuses:
    PAID = "PAID"
    CLOSED = "CLOSED"
    REFUNDED = "REFUNDED"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"


class _MessageTypes:
    NON_SYSTEM = "NON_SYSTEM"
    ORDER_CONFIRMED = "ORDER_CONFIRMED"
    ORDER_CONFIRMED_BY_ADMIN = "ORDER_CONFIRMED_BY_ADMIN"
    REFUND = "REFUND"
    REFUND_BY_ADMIN = "REFUND_BY_ADMIN"
    PARTIAL_REFUND = "PARTIAL_REFUND"
    ORDER_REOPENED = "ORDER_REOPENED"


class _RegularExpressions:
    ORDER_ID = re.compile(r"#[A-Z0-9]{8}")


def _import_funpay_modules():
    """Import funpay_sync and funpay_events with isolated FunPayAPI stubs if missing."""
    orig_modules = {
        key: sys.modules.get(key)
        for key in (
            "FunPayAPI",
            "FunPayAPI.common",
            "FunPayAPI.common.utils",
            "FunPayAPI.updater",
            "FunPayAPI.updater.events",
            "FunPayAPI.enums",
            "src.core.funpay_sync",
            "src.core.funpay_events",
        )
    }

    funpay = ModuleType("FunPayAPI")
    common = ModuleType("FunPayAPI.common")
    utils = ModuleType("FunPayAPI.common.utils")
    updater = ModuleType("FunPayAPI.updater")
    events = ModuleType("FunPayAPI.updater.events")
    enums = ModuleType("FunPayAPI.enums")

    utils.RegularExpressions = _RegularExpressions
    events.NewMessageEvent = _NewMessageEvent
    events.NewOrderEvent = _NewOrderEvent
    events.OrderStatusChangedEvent = _OrderStatusChangedEvent
    enums.OrderStatuses = _OrderStatuses
    enums.MessageTypes = _MessageTypes
    common.utils = utils
    updater.events = events
    funpay.common = common
    funpay.updater = updater
    funpay.enums = enums

    sys.modules["FunPayAPI"] = funpay
    sys.modules["FunPayAPI.common"] = common
    sys.modules["FunPayAPI.common.utils"] = utils
    sys.modules["FunPayAPI.updater"] = updater
    sys.modules["FunPayAPI.updater.events"] = events
    sys.modules["FunPayAPI.enums"] = enums
    sys.modules.pop("src.core.funpay_sync", None)
    sys.modules.pop("src.core.funpay_events", None)

    funpay_sync = importlib.import_module("src.core.funpay_sync")
    funpay_events = importlib.import_module("src.core.funpay_events")
    return funpay_sync, funpay_events, orig_modules


def _restore_modules(orig_modules):
    for key, mod in orig_modules.items():
        if mod is None:
            sys.modules.pop(key, None)
        else:
            sys.modules[key] = mod


funpay_sync = None
funpay_events = None
_ORIG_MODULES = None


def setup_module():
    global funpay_sync, funpay_events, _ORIG_MODULES
    funpay_sync, funpay_events, _ORIG_MODULES = _import_funpay_modules()


def teardown_module():
    if _ORIG_MODULES is not None:
        _restore_modules(_ORIG_MODULES)



class FunPayBatchAndNewOrderTests:
    def setup_method(self):
        self._orig_running = rt.STATE.running
        self._orig_waiting = dict(rt.STATE.waiting_for_link)
        rt.STATE.running = True
        rt.STATE.waiting_for_link.clear()

    def teardown_method(self):
        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        rt.STATE.running = self._orig_running
        rt.STATE.waiting_for_link.clear()
        rt.STATE.waiting_for_link.update(self._orig_waiting)

    def test_stop_event_workers_prevents_lingering_worker_from_running_queued_event(self):
        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        first_started = threading.Event()
        release_first = threading.Event()
        dispatched = []
        dispatched_lock = threading.Lock()

        def fake_dispatch(c, event):
            eid = event.order.id
            if eid == "EV-SLOW-1":
                first_started.set()
                release_first.wait(timeout=3.0)
            with dispatched_lock:
                dispatched.append(eid)

        ev1 = _NewOrderEvent(SimpleNamespace(id="EV-SLOW-1", buyer_username="u1", chat_id=1))
        ev2 = _NewOrderEvent(SimpleNamespace(id="EV-QUEUED-2", buyer_username="u1", chat_id=1))
        cardinal = SimpleNamespace(account=SimpleNamespace(id=1))

        try:
            with (
                mock.patch.object(funpay_events, "_resolve_event_shard_key", return_value="user:same_shard"),
                mock.patch.object(funpay_events, "_dispatch_event_sync", side_effect=fake_dispatch),
            ):
                funpay_events.auto_smm_handler(cardinal, ev1)
                assert first_started.wait(timeout=1.5)
                funpay_events.auto_smm_handler(cardinal, ev2)

                stopped = funpay_events.stop_event_workers(drain=True, timeout=0.1)
                assert not stopped
                release_first.set()
                time.sleep(0.15)
        finally:
            release_first.set()
            funpay_events.stop_event_workers(drain=False, timeout=2.0)

        assert dispatched == ["EV-SLOW-1"]

    def test_stop_event_workers_drain_preserves_all_queued_events_when_queue_is_full(self):
        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        first_started = threading.Event()
        release_first = threading.Event()
        dispatched = []
        dispatched_lock = threading.Lock()

        def fake_dispatch(c, event):
            eid = event.order.id
            if eid == "EV-DRAIN-1":
                first_started.set()
                release_first.wait(timeout=3.0)
            with dispatched_lock:
                dispatched.append(eid)

        ev1 = _NewOrderEvent(SimpleNamespace(id="EV-DRAIN-1", buyer_username="u1", chat_id=1))
        ev2 = _NewOrderEvent(SimpleNamespace(id="EV-DRAIN-2", buyer_username="u1", chat_id=1))
        ev3 = _NewOrderEvent(SimpleNamespace(id="EV-DRAIN-3", buyer_username="u1", chat_id=1))
        cardinal = SimpleNamespace(account=SimpleNamespace(id=1))

        try:
            with (
                mock.patch.object(funpay_events, "_EVENT_SHARD_QUEUE_MAXSIZE", 2),
                mock.patch.object(funpay_events, "_EVENT_CRITICAL_OVERFLOW_MAXSIZE", 0),
                mock.patch.object(funpay_events, "_EVENT_ENQUEUE_TIMEOUT_SECONDS", 0.01),
                mock.patch.object(funpay_events, "_resolve_event_shard_key", return_value="user:drain_shard"),
                mock.patch.object(funpay_events, "_dispatch_event_sync", side_effect=fake_dispatch),
            ):
                funpay_events.auto_smm_handler(cardinal, ev1)
                assert first_started.wait(timeout=1.5)
                funpay_events.auto_smm_handler(cardinal, ev2)
                funpay_events.auto_smm_handler(cardinal, ev3)

                releaser = threading.Timer(0.05, release_first.set)
                releaser.start()
                try:
                    stopped = funpay_events.stop_event_workers(drain=True, timeout=3.0)
                finally:
                    releaser.cancel()
                assert stopped
        finally:
            release_first.set()
            funpay_events.stop_event_workers(drain=False, timeout=2.0)

        assert dispatched == ["EV-DRAIN-1", "EV-DRAIN-2", "EV-DRAIN-3"]

    def test_auto_smm_handler_backpressure_and_critical_overflow_preserve_critical_events(self):
        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        first_started = threading.Event()
        release_first = threading.Event()
        dispatched = []
        dispatched_lock = threading.Lock()

        def fake_dispatch(c, event):
            if isinstance(event, _NewMessageEvent):
                tag = event.message.text
            else:
                tag = event.order.id
            if tag == "EV-BP-1":
                first_started.set()
                release_first.wait(timeout=3.0)
            with dispatched_lock:
                dispatched.append(tag)

        ev1 = _NewOrderEvent(SimpleNamespace(id="EV-BP-1", buyer_username="u1", chat_id=1))
        msg_fill = _NewMessageEvent(SimpleNamespace(author="u1", author_id=11, chat_id=1, text="MSG-FILL"))
        msg_drop = _NewMessageEvent(SimpleNamespace(author="u1", author_id=12, chat_id=1, text="MSG-DROP"))
        ord_crit = _NewOrderEvent(SimpleNamespace(id="ORD-CRIT", buyer_username="u1", chat_id=1))
        status_crit = _OrderStatusChangedEvent(SimpleNamespace(id="STATUS-CRIT", buyer_username="u1", chat_id=1))
        cardinal = SimpleNamespace(account=SimpleNamespace(id=1))

        try:
            with (
                mock.patch.object(funpay_events, "_EVENT_SHARD_QUEUE_MAXSIZE", 1),
                mock.patch.object(funpay_events, "_EVENT_CRITICAL_OVERFLOW_MAXSIZE", 2),
                mock.patch.object(funpay_events, "_EVENT_ENQUEUE_TIMEOUT_SECONDS", 0.02),
                mock.patch.object(funpay_events, "_resolve_event_shard_key", return_value="user:bp_shard"),
                mock.patch.object(funpay_events, "_dispatch_event_sync", side_effect=fake_dispatch),
            ):
                funpay_events.auto_smm_handler(cardinal, ev1)
                assert first_started.wait(timeout=1.5)
                funpay_events.auto_smm_handler(cardinal, msg_fill)
                funpay_events.auto_smm_handler(cardinal, msg_drop)
                funpay_events.auto_smm_handler(cardinal, ord_crit)
                funpay_events.auto_smm_handler(cardinal, status_crit)

                release_first.set()
                assert funpay_events.flush_event_queue(timeout=3.0)
        finally:
            release_first.set()
            funpay_events.stop_event_workers(drain=False, timeout=2.0)

        assert "EV-BP-1" in dispatched
        assert "MSG-FILL" in dispatched
        assert "MSG-DROP" not in dispatched
        assert "ORD-CRIT" in dispatched
        assert "STATUS-CRIT" in dispatched

    def test_critical_new_order_dropped_on_full_queue_replays_from_durable_inbox(self):
        from src.storage import db, db_inbox

        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        first_started = threading.Event()
        release_first = threading.Event()
        dispatched = []

        def fake_dispatch(c, event):
            eid = event.order.id
            if eid == "EV-BLOCK":
                first_started.set()
                release_first.wait(timeout=3.0)
            dispatched.append(eid)

        ev_block = _NewOrderEvent(SimpleNamespace(id="EV-BLOCK", buyer_username="u1", chat_id=1))
        ev_full = _NewOrderEvent(
            SimpleNamespace(
                id="ORD-DURABLE-1",
                description="Лот тест",
                amount=1,
                price=120.0,
                chat_id=505,
                buyer_id=77,
                buyer_username="buyer_ok",
                status="PAID",
            )
        )
        cardinal = SimpleNamespace(account=SimpleNamespace(id=1), send_message=mock.MagicMock())
        state = rt.AppState(running=True)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            try:
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(funpay_events, "_EVENT_SHARD_QUEUE_MAXSIZE", 1),
                    mock.patch.object(funpay_events, "_EVENT_CRITICAL_OVERFLOW_MAXSIZE", 0),
                    mock.patch.object(funpay_events, "_EVENT_ENQUEUE_TIMEOUT_SECONDS", 0.01),
                    mock.patch.object(funpay_events, "_resolve_event_shard_key", return_value="user:full_shard"),
                    mock.patch.object(funpay_events, "_dispatch_event_sync", side_effect=fake_dispatch),
                ):
                    funpay_events.auto_smm_handler(cardinal, ev_block, app_state=state)
                    assert first_started.wait(timeout=1.5)
                    # Fill capacity=1
                    funpay_events.auto_smm_handler(
                        cardinal,
                        _NewOrderEvent(SimpleNamespace(id="EV-FILLER", buyer_username="u1", chat_id=1)),
                        app_state=state,
                    )
                    # Queue is now completely full -> goes to durable event_inbox
                    funpay_events.auto_smm_handler(cardinal, ev_full, app_state=state)
                    release_first.set()
                    assert funpay_events.flush_event_queue(timeout=3.0)

                    pending = db_inbox.list_pending_inbox_events()
                    assert any(item["event_key"] == "new_order:ORD-DURABLE-1" for item in pending)
                    assert "ORD-DURABLE-1" not in dispatched

                    from src.core import funpay_order_intake

                    with (
                        mock.patch.object(
                            funpay_order_intake,
                            "resolve_lot_by_description",
                            return_value={
                                "ok": True,
                                "lot_key": "Лот тест",
                                "service_number": 1,
                                "service_id": 10,
                                "real_amount": 100,
                            },
                        ),
                        mock.patch.object(funpay_order_intake, "load_config", return_value={"messages": {}}),
                    ):
                        replayed = funpay_events.replay_pending_inbox_events(cardinal, app_state=state)

                    assert replayed >= 1
                    assert storage.get_order_data("ORD-DURABLE-1") is not None
                    assert [item for item in db_inbox.list_pending_inbox_events() if item["event_key"] == "new_order:ORD-DURABLE-1"] == []
            finally:
                release_first.set()
                funpay_events.stop_event_workers(drain=False, timeout=2.0)

    def test_reconcile_missed_funpay_orders_recovers_open_autosmm_and_skips_unrelated(self):
        from src.storage import db

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            missed_autosmm = SimpleNamespace(
                id="FP-MISSED-1",
                description="Лот AutoSMM",
                amount=1,
                price=150.0,
                chat_id=707,
                buyer_id=88,
                buyer_username="alice",
                status="PAID",
            )
            unrelated_order = SimpleNamespace(
                id="FP-OTHER-1",
                description="Совсем другой товар",
                amount=1,
                price=50.0,
                chat_id=708,
                buyer_id=89,
                buyer_username="bob",
                status="PAID",
            )
            closed_order = SimpleNamespace(
                id="FP-CLOSED-1",
                description="Лот AutoSMM",
                amount=1,
                price=90.0,
                chat_id=709,
                buyer_id=90,
                buyer_username="carol",
                status="CLOSED",
            )
            cardinal = SimpleNamespace(
                account=SimpleNamespace(get_sales=lambda **_kw: (None, [missed_autosmm, unrelated_order, closed_order])),
                send_message=mock.MagicMock(),
            )
            state = rt.AppState(running=True)

            def _fake_resolve(desc, _amt):
                if "AutoSMM" in str(desc):
                    return {"ok": True, "lot_key": "Лот AutoSMM", "service_number": 1, "service_id": 5, "real_amount": 100}
                return {"ok": False, "error": "no_match"}

            from src.core import funpay_order_intake

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(funpay_events, "resolve_lot_by_description", side_effect=_fake_resolve),
                mock.patch.object(funpay_order_intake, "resolve_lot_by_description", side_effect=_fake_resolve),
                mock.patch.object(funpay_order_intake, "load_config", return_value={"messages": {}}),
            ):
                recovered = funpay_events.reconcile_missed_funpay_orders(cardinal, app_state=state)
                assert recovered == 1
                assert storage.get_order_data("FP-MISSED-1") is not None
                assert storage.get_order_data("FP-OTHER-1") is None
                assert storage.get_order_data("FP-CLOSED-1") is None
                assert "FP-OTHER-1" in state.checked_non_autosmm_order_ids

    def test_partial_to_full_refund_transient_confirm_failure_retains_inbox_and_background_sync(self):
        from src.storage import db, db_inbox, db_orders

        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            state = rt.AppState(running=True)
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db_orders.upsert_order(
                    chat_id=601,
                    order_id="FP-PART-REF-1",
                    panel_order_id=911,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/x",
                    quantity=100,
                    service_number=1,
                    funpay_status="partially_refunded",
                )

                # Background sync candidates must include partially_refunded (and skip refunded)
                db_orders.upsert_order(
                    chat_id=602,
                    order_id="FP-FULL-REF-1",
                    panel_order_id=912,
                    status="completed",
                    chistota=0.0,
                    customer_url="https://t.me/y",
                    quantity=100,
                    service_number=1,
                    funpay_status="refunded",
                )
                from src.core import funpay_refund_gate
                cands = funpay_refund_gate._collect_funpay_status_candidates(storage.load_orders_data(), recovery=False)
                cand_ids = {rec["order_id"] for rec in cands}
                assert "FP-PART-REF-1" in cand_ids
                assert "FP-FULL-REF-1" not in cand_ids

                # Live OrderStatusChangedEvent(REFUNDED) while get_order fails transiently
                failing_c = SimpleNamespace(
                    account=SimpleNamespace(get_order=mock.MagicMock(side_effect=RuntimeError("FunPay timeout")))
                )
                ev = _OrderStatusChangedEvent(
                    SimpleNamespace(id="FP-PART-REF-1", status=_OrderStatuses.REFUNDED, buyer_username="buyer")
                )
                funpay_events.auto_smm_handler(failing_c, ev, app_state=state)
                assert funpay_events.flush_event_queue(timeout=3.0)

                # Order must remain partially_refunded AND event must stay pending in event_inbox
                assert storage.get_order_data("FP-PART-REF-1")["funpay_status"] == "partially_refunded"
                pending = db_inbox.list_pending_inbox_events()
                assert len(pending) == 1
                assert pending[0]["event_type"] == "order_status"
                assert pending[0]["attempts"] == 1

                # Once FunPay recovers, replay_pending_inbox_events promotes order to refunded and clears inbox
                ok_c = SimpleNamespace(
                    account=SimpleNamespace(
                        get_order=mock.MagicMock(return_value=SimpleNamespace(status=_OrderStatuses.REFUNDED))
                    )
                )
                with mock.patch.object(funpay_sync, "attempt_panel_cancel_after_funpay_refund"):
                    replayed = funpay_events.replay_pending_inbox_events(ok_c, app_state=state)
                assert replayed == 1
                assert storage.get_order_data("FP-PART-REF-1")["funpay_status"] == "refunded"
                assert db_inbox.list_pending_inbox_events() == []

    def test_persist_and_notify_matched_order_sets_welcome_prompt_pending_on_send_failure(self):
        from src.core import orders
        from src.storage import db, db_orders

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            state = rt.AppState(running=True)
            sent = []
            should_fail = True

            def fake_send(cid, text):
                if should_fail:
                    raise RuntimeError("temporary FunPay error")
                sent.append((cid, text))
                return [SimpleNamespace(id=1)]

            fake_c = SimpleNamespace(send_message=fake_send)
            order_obj = SimpleNamespace(id="FP-WLC-E2E", description="Lot", amount=1, price=100.0)
            lot_result = {
                "service_id": 10,
                "real_amount": 100,
                "service_number": 1,
                "lot_key": "Lot",
                "lot_title": "Lot",
            }
            from src.core import funpay_order_intake

            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                funpay_order_intake._persist_and_notify_matched_order(
                    fake_c,
                    {"messages": {"after_payment": "Welcome #{order_id_funpay}"}},
                    order_obj,
                    510,
                    77,
                    "buyer_e2e",
                    lot_result,
                )
                rec = db_orders.get_order("FP-WLC-E2E")
                assert rec.get("welcome_prompt_pending")
                assert not rec.get("welcome_prompt_sent")

                should_fail = False
                with mock.patch.object(
                    orders,
                    "load_config",
                    return_value={"messages": {"after_payment": "Welcome #{order_id_funpay}"}},
                ):
                    delivered = orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=20.0)
                assert delivered == 1
                assert len(sent) == 1
                assert not db_orders.get_order("FP-WLC-E2E").get("welcome_prompt_pending")
                assert db_orders.get_order("FP-WLC-E2E").get("welcome_prompt_sent")



class TelegramFileUploadStateTests:
    def test_file_upload_uses_cardinal_state_and_rejects_non_dict_json(self):
        states = {}
        sent_messages = []
        edited_messages = []

        fake_tg = SimpleNamespace(
            authorized_users={42: {}},
            set_state=lambda cid, mid, uid, state, data=None: states.__setitem__((cid, uid), state),
            clear_state=lambda cid, uid, del_msg=False: states.pop((cid, uid), None),
        )
        fake_bot = SimpleNamespace(
            send_message=lambda cid, text, **kw: sent_messages.append((cid, text)),
            edit_message_text=lambda text, cid, mid, **kw: edited_messages.append((cid, mid, text)),
            clear_step_handler_by_chat_id=lambda cid: None,
            get_file=lambda file_id: SimpleNamespace(file_path=f"{file_id}.json"),
            download_file=lambda path: payload_bytes,
        )
        payload_bytes = b'["lot_mapping"]'

        call = SimpleNamespace(
            message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=200),
            from_user=SimpleNamespace(id=42),
            data="asmm:restore_backup_prompt",
        )
        msg_list_payload = SimpleNamespace(
            chat=SimpleNamespace(id=100),
            from_user=SimpleNamespace(id=42),
            document=SimpleNamespace(file_id="bad_list"),
        )
        msg_unauthorized = SimpleNamespace(
            chat=SimpleNamespace(id=100),
            from_user=SimpleNamespace(id=9999),
            document=SimpleNamespace(file_id="valid"),
        )

        def _restore_side_effect(payload):
            if not isinstance(payload, dict):
                return False, "Файл не похож на полный бэкап AutoSMM."
            return True, "✅ Бэкап восстановлен"

        with (
            mock.patch.object(rt.STATE, "cardinal_instance", SimpleNamespace(telegram=fake_tg)),
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch.object(tg_files, "restore_backup_wrapper", side_effect=_restore_side_effect) as restore_mock,
        ):
            tg_files.restore_backup_prompt(call)
            assert states.get((100, 42)) == tg_common.STATE_RESTORE_BACKUP

            # JSON list instead of backup dict must be rejected by restore wrapper with error message.
            tg_files.handle_backup_restore_upload(msg_list_payload)
            assert (100, 42) not in states
            restore_mock.assert_called_once_with(["lot_mapping"])
            assert "не похож на полный бэкап" in sent_messages[-1][1]
            restore_mock.reset_mock()

            # Unauthorized user must be blocked even if called directly.
            payload_bytes = json.dumps({"version": 2, "config": {"lot_mapping": {"l1": {"id_yslygi": 1}}}}).encode("utf-8")
            tg_files.handle_backup_restore_upload(msg_unauthorized)
            restore_mock.assert_not_called()

            # Authorized user with valid dict backup succeeds.
            tg_files.handle_backup_restore_upload(msg_list_payload)
            restore_mock.assert_called_once()
            assert "Бэкап восстановлен" in sent_messages[-1][1]

            # Entering files_menu or /autosmm clears any active upload state.
            tg_files.restore_backup_prompt(call)
            assert states.get((100, 42)) == tg_common.STATE_RESTORE_BACKUP
            tg_files.files_menu(call)
            assert (100, 42) not in states

            tg_files.restore_backup_prompt(call)
            assert states.get((100, 42)) == tg_common.STATE_RESTORE_BACKUP
            with mock.patch.object(tg_settings, "_open_main_settings_menu"):
                tg_settings.return_to_settings(call)
            assert (100, 42) not in states


def test_start_event_workers_caches_dead_letter_notify_fn_for_lazy_respawn() -> None:
    sync_mod, events_mod, orig = _import_funpay_modules()
    del sync_mod
    cb = mock.Mock()
    orig_cached = events_mod._WORKER_CALLBACKS["dead_letter_notify_fn"]
    try:
        with mock.patch.object(events_mod, "_start_event_workers_impl"):
            events_mod.start_event_workers(dead_letter_notify_fn=cb)
        assert events_mod._WORKER_CALLBACKS["dead_letter_notify_fn"] is cb
        with mock.patch.object(events_mod, "_record_inbox_failure", return_value="dead_letter") as rec_mock:
            events_mod._worker_record_failure("evt:1", "err")
        rec_mock.assert_called_once_with("evt:1", "err", notify_fn=cb)
    finally:
        events_mod._WORKER_CALLBACKS["dead_letter_notify_fn"] = orig_cached
        _restore_modules(orig)

