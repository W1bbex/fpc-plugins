import importlib
import re
import sys
import tempfile
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import runtime as rt  # noqa: E402
from src.storage import storage  # noqa: E402
from src.tg import files as tg_files  # noqa: E402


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



class MissedSalesTests:
    def setup_method(self):
        self.sync, self.events, self.modules = _import_funpay_modules()
        self.state = rt.AppState(running=True)
        self.lot = {"ok": True, "service_id": 10, "real_amount": 100, "service_number": 1, "lot_key": "lot_1"}
        self.sale = SimpleNamespace(
            id="FP-SALE", description="Matched Lot", amount=1, price=10, chat_id=550, buyer_id=5, status="PAID",
        )
        self.cardinal = SimpleNamespace(
            account=SimpleNamespace(get_sales=mock.Mock(return_value=(None, [self.sale]))),
            send_message=mock.Mock(return_value=[SimpleNamespace(id=1)]),
        )

    def teardown_method(self):
        _restore_modules(self.modules)

    def test_reconciles_paid_order_after_empty_first_page(self):
        from src.core import funpay_order_intake

        self.cardinal.account.get_sales.side_effect = [("older", []), (None, [self.sale])]
        with (
            mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot),
            mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=self.lot),
        ):
            assert self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state) == 1
        assert self.cardinal.account.get_sales.call_args.kwargs["start_from"] == "older"
        assert storage.get_order_data(self.sale.id) is not None

    def test_reconciliation_stops_on_repeating_cursor(self):
        from src.core import funpay_order_intake

        self.cardinal.account.get_sales.return_value = ("older", [self.sale])
        with (
            mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot),
            mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=self.lot),
        ):
            assert self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state) == 1
        assert self.cardinal.account.get_sales.call_count == 2

    def test_reconciliation_checks_sale_again_after_lot_mapping_changes(self):
        from src.core import funpay_order_intake

        unmatched = {"ok": False, "error": "no_match"}
        with (
            mock.patch.object(self.events, "resolve_lot_by_description", return_value=unmatched),
            mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=unmatched),
        ):
            assert self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state) == 0
        assert self.sale.id in self.state.checked_non_autosmm_order_ids
        storage.save_config({"lot_mapping": {"lot_1": {"name": self.sale.description}}}, state=self.state)
        with (
            mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot),
            mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=self.lot),
        ):
            assert self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state) == 1

    def test_reconciliation_preserves_sale_date_and_currency(self):
        from datetime import datetime, timedelta

        from src.core import funpay_order_intake

        self.sale.date = datetime.now().astimezone() - timedelta(days=10)
        self.sale.currency = SimpleNamespace(code="USD")
        with (
            mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot),
            mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=self.lot),
        ):
            assert self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state) == 1
        record = storage.get_order_data(self.sale.id)
        assert record["created_at"] == int(self.sale.date.timestamp())
        assert record["sale_currency"] == "USD"

    def test_refunded_new_order_does_not_open_buyer_flow(self):
        self.sale.status = "REFUNDED"
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.events._handle_new_order_event(self.cardinal, SimpleNamespace(order=self.sale))
        assert storage.get_order_data(self.sale.id) is None
        self.cardinal.send_message.assert_not_called()

    def test_api_pagination_callback_is_registered(self):
        from src import plugin

        telegram = SimpleNamespace(cbq_handler=mock.Mock(), msg_handler=mock.Mock(), file_handler=mock.Mock())
        plugin._register_telegram_callbacks(SimpleNamespace(telegram=telegram))
        page = SimpleNamespace(data="asmm:api_page_1")
        matches = [registration for registration in telegram.cbq_handler.call_args_list if registration.kwargs["func"](page)]
        assert len(matches) == 1

    def test_backup_failure_leaves_monitor_in_polling_loop(self):
        from src.core import orders

        ready = threading.Event()
        release_recovery = threading.Event()
        polled = threading.Event()

        def wait_during_recovery(*args, **kwargs):
            ready.set()
            release_recovery.wait(4)

        def fail_backup(**kwargs):
            release_recovery.set()
            assert polled.wait(3)
            return None

        with (
            mock.patch.object(rt, "STATE", self.state),
            mock.patch.object(self.state, "bot", mock.Mock()),
            mock.patch.object(orders, "run_funpay_status_sync", side_effect=wait_during_recovery),
            mock.patch.object(orders, "_record_plugin_start_state"),
            mock.patch.object(orders, "_retry_pending_completion_notifications", side_effect=lambda *a, **k: polled.set()),
            mock.patch.object(self.events, "replay_pending_inbox_events"),
            mock.patch.object(self.events, "reconcile_missed_funpay_orders"),
            mock.patch.object(tg_files, "create_full_backup", side_effect=fail_backup),
        ):
            monitor = threading.Thread(target=orders.start_order_checking, args=(self.cardinal,), daemon=True)
            monitor.start()
            try:
                assert ready.wait(3)
                tg_files._delete_autosmm_data_for_chat(1)
                assert self.state.running
                assert polled.is_set()
                assert monitor.is_alive()
            finally:
                self.state.stop_event.set()
                release_recovery.set()
                monitor.join(4)

    def test_missing_chat_welcome_is_sent_after_order_lookup_recovers(self):
        from src.core import funpay_order_intake, orders

        self.sale.chat_id = None
        self.cardinal.account.get_order = mock.Mock(side_effect=[TimeoutError(), SimpleNamespace(chat_id=550)])
        with mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=self.lot):
            self.events._handle_new_order_event(self.cardinal, SimpleNamespace(order=self.sale))
        assert storage.get_order_data(self.sale.id)["welcome_prompt_pending"]
        self.cardinal.send_message.assert_not_called()
        assert orders._retry_pending_welcome_prompts(self.cardinal, app_state=self.state) == 1
        assert storage.get_order_data(self.sale.id)["chat_id"] == 550
        assert storage.get_order_data(self.sale.id)["welcome_prompt_sent"]
        self.cardinal.send_message.assert_called_once()

    def test_welcome_resumes_after_last_confirmed_chunk(self):
        from src.core import funpay_order_intake, orders

        cfg = {"messages": {"after_payment": "\n".join(f"Строка {n}" for n in range(20))}}
        self.cardinal.send_message.side_effect = [[SimpleNamespace(id=1)], [], [SimpleNamespace(id=2)]]
        funpay_order_intake._persist_and_notify_matched_order(self.cardinal, cfg, self.sale, 550, 5, "buyer", self.lot)
        pending = storage.get_order_data(self.sale.id)
        assert pending["welcome_prompt_pending"]
        assert pending["welcome_prompt_chunks_sent"] == 1
        assert orders._retry_pending_welcome_prompts(self.cardinal, app_state=self.state) == 1
        sent = self.cardinal.send_message.call_args_list
        assert sent[0] != sent[1]
        assert sent[1] == sent[2]
        assert storage.get_order_data(self.sale.id)["welcome_prompt_sent"]

    def test_unchanged_partial_refund_keeps_first_detection(self):
        from src.storage import db_orders

        db_orders.upsert_order_dict({
            "order_id": self.sale.id,
            "funpay_status": "partially_refunded",
            "refund_source": "message",
            "refund_detected_at": "first",
        })
        record = storage.get_order_data(self.sale.id)
        self.sync.apply_funpay_status_update(
            self.sale.id, record, "partially_refunded", checked_at="second", source="sync", refund_source="sync"
        )
        updated = storage.get_order_data(self.sale.id)
        assert updated["refund_detected_at"] == "first"
        assert updated["refund_source"] == "message"
        assert updated["funpay_status_checked_at"] == "second"

    def test_buyer_message_overflow_persists_to_inbox_and_replays(self):
        from src.storage import db, db_inbox

        self.events.stop_event_workers(drain=False, timeout=2.0)
        first_started = threading.Event()
        release_first = threading.Event()
        seen_messages = []

        def fake_dispatch(c, event):
            if isinstance(event, _NewOrderEvent) and event.order.id == "EV-BLOCK-BUYER":
                first_started.set()
                release_first.wait(timeout=3.0)

        ev_block = _NewOrderEvent(SimpleNamespace(id="EV-BLOCK-BUYER", buyer_username="u1", chat_id=1))
        ev_filler = _NewOrderEvent(SimpleNamespace(id="EV-FILL-BUYER", buyer_username="u1", chat_id=1))
        buyer_msg = _NewMessageEvent(
            SimpleNamespace(id=77701, author="u1", author_id=55, chat_id=901, text="https://t.me/test_channel")
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            try:
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(self.events, "_EVENT_SHARD_QUEUE_MAXSIZE", 1),
                    mock.patch.object(self.events, "_EVENT_CRITICAL_OVERFLOW_MAXSIZE", 0),
                    mock.patch.object(self.events, "_EVENT_ENQUEUE_TIMEOUT_SECONDS", 0.01),
                    mock.patch.object(self.events, "_resolve_event_shard_key", return_value="user:buyer_full"),
                    mock.patch.object(self.events, "_dispatch_event_sync", side_effect=fake_dispatch),
                ):
                    self.events.auto_smm_handler(self.cardinal, ev_block, app_state=self.state)
                    assert first_started.wait(timeout=1.5)
                    self.events.auto_smm_handler(self.cardinal, ev_filler, app_state=self.state)
                    self.events.auto_smm_handler(self.cardinal, buyer_msg, app_state=self.state)
                    release_first.set()
                    assert self.events.flush_event_queue(timeout=3.0)

                    pending = db_inbox.list_pending_inbox_events()
                    assert any(item["event_key"] == "buyer_msg:77701" for item in pending)

                    with mock.patch.object(
                        self.events,
                        "_handle_new_message_event",
                        side_effect=lambda c, ev, mid: seen_messages.append((ev.message.text, ev.message.chat_id)),
                    ):
                        replayed = self.events.replay_pending_inbox_events(self.cardinal, app_state=self.state)

                    assert replayed == 1
                    assert seen_messages == [("https://t.me/test_channel", 901)]
                    assert db_inbox.list_pending_inbox_events() == []
            finally:
                release_first.set()
                self.events.stop_event_workers(drain=False, timeout=2.0)

    def test_shutdown_drain_timeout_persists_aborted_buyer_message_to_inbox(self):
        from src.storage import db, db_inbox

        self.events.stop_event_workers(drain=False, timeout=2.0)
        first_started = threading.Event()
        release_first = threading.Event()

        def fake_dispatch(c, event):
            if isinstance(event, _NewOrderEvent) and event.order.id == "EV-SLOW-DRAIN":
                first_started.set()
                release_first.wait(timeout=3.0)

        ev_block = _NewOrderEvent(SimpleNamespace(id="EV-SLOW-DRAIN", buyer_username="u1", chat_id=1))
        buyer_msg = _NewMessageEvent(
            SimpleNamespace(id=88802, author="u1", author_id=66, chat_id=902, text="!отмена #FP-123")
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            try:
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(self.events, "_resolve_event_shard_key", return_value="user:drain_buyer"),
                    mock.patch.object(self.events, "_dispatch_event_sync", side_effect=fake_dispatch),
                ):
                    self.events.auto_smm_handler(self.cardinal, ev_block, app_state=self.state)
                    assert first_started.wait(timeout=1.5)
                    self.events.auto_smm_handler(self.cardinal, buyer_msg, app_state=self.state)
                    stopped = self.events.stop_event_workers(drain=True, timeout=0.05)
                    assert not stopped

                    pending = db_inbox.list_pending_inbox_events()
                    assert any(item["event_key"] == "buyer_msg:88802" for item in pending)
            finally:
                release_first.set()
                self.events.stop_event_workers(drain=False, timeout=2.0)

    def test_critical_event_sqlite_failure_and_full_queue_spills_to_memory_then_replays(self):
        import sqlite3

        from src.storage import db, db_inbox

        self.events.stop_event_workers(drain=False, timeout=2.0)
        self.events.clear_memory_inbox_spill()
        first_started = threading.Event()
        release_first = threading.Event()

        def fake_dispatch(c, event):
            if event.order.id == "EV-SPILL-BLK":
                first_started.set()
                release_first.wait(timeout=3.0)

        ev_block = _NewOrderEvent(SimpleNamespace(id="EV-SPILL-BLK", buyer_username="u1", chat_id=1))
        ev_filler = _NewOrderEvent(SimpleNamespace(id="EV-SPILL-FIL", buyer_username="u1", chat_id=1))
        ev_spill = _NewOrderEvent(
            SimpleNamespace(
                id="ORD-MEM-SPILL-1",
                description="Лот тест",
                amount=1,
                price=150.0,
                chat_id=701,
                buyer_id=91,
                buyer_username="buyer_spill",
                status="PAID",
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            try:
                with (
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(self.events, "_EVENT_SHARD_QUEUE_MAXSIZE", 1),
                    mock.patch.object(self.events, "_EVENT_CRITICAL_OVERFLOW_MAXSIZE", 0),
                    mock.patch.object(self.events, "_EVENT_ENQUEUE_TIMEOUT_SECONDS", 0.01),
                    mock.patch.object(self.events, "_resolve_event_shard_key", return_value="user:spill_shard"),
                    mock.patch.object(self.events, "_dispatch_event_sync", side_effect=fake_dispatch),
                ):
                    self.events.auto_smm_handler(self.cardinal, ev_block, app_state=self.state)
                    assert first_started.wait(timeout=1.5)
                    self.events.auto_smm_handler(self.cardinal, ev_filler, app_state=self.state)

                    with mock.patch.object(
                        db_inbox,
                        "enqueue_inbox_event",
                        side_effect=sqlite3.OperationalError("database is locked"),
                    ):
                        self.events.auto_smm_handler(self.cardinal, ev_spill, app_state=self.state)

                    release_first.set()
                    assert self.events.flush_event_queue(timeout=3.0)
                    assert db_inbox.list_pending_inbox_events() == []

                    from src.core import funpay_order_intake

                    with (
                        mock.patch.object(funpay_order_intake, "resolve_lot_by_description", return_value=self.lot),
                        mock.patch.object(funpay_order_intake, "load_config", return_value={"messages": {}}),
                    ):
                        replayed = self.events.replay_pending_inbox_events(self.cardinal, app_state=self.state)

                    assert replayed == 1
                    assert storage.get_order_data("ORD-MEM-SPILL-1") is not None
                    assert db_inbox.list_pending_inbox_events() == []
            finally:
                release_first.set()
                self.events.stop_event_workers(drain=False, timeout=2.0)
                self.events.clear_memory_inbox_spill()

    def test_dead_letter_notifies_admin_and_requeue_recovers_event(self):
        from src.storage import db, db_inbox
        from src.tg import files as tg_files

        sent_alerts = []

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            db.init_db(str(db_path))
            from src.tg import inbox_ui

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "bot", mock.MagicMock()),
                mock.patch.object(self.events, "load_config", return_value={"notification_chat_id": 55500, "messages": {}}),
                mock.patch.object(
                    inbox_ui,
                    "send_tg_notification",
                    side_effect=lambda chat_id, text, **kw: sent_alerts.append((chat_id, text, kw)) or True,
                ),
            ):
                db_inbox.enqueue_inbox_event(
                    "buyer_msg:dl-1",
                    "buyer_msg",
                    {"id": "dl-1", "text": "https://t.me/ok", "author_id": 44, "author": "buyer", "chat_id": 808},
                )
                for attempt in range(db_inbox.MAX_INBOX_ATTEMPTS):
                    status = self.events._record_inbox_failure(
                        "buyer_msg:dl-1",
                        f"boom-{attempt}",
                        notify_fn=tg_files.send_dead_letter_notification,
                    )
                assert status == "dead_letter"
                assert len(sent_alerts) == 1
                assert sent_alerts[0][0] == 55500
                assert "buyer_msg:dl-1" in sent_alerts[0][1]

                dead_items = db_inbox.list_dead_letter_inbox_events()
                assert len(dead_items) == 1
                assert dead_items[0]["last_error"] == f"boom-{db_inbox.MAX_INBOX_ATTEMPTS - 1}"
                assert db_inbox.list_pending_inbox_events() == []

                assert db_inbox.requeue_inbox_event("buyer_msg:dl-1")
                assert db_inbox.list_dead_letter_inbox_events() == []
                pending = db_inbox.list_pending_inbox_events()
                assert len(pending) == 1
                assert pending[0]["attempts"] == 0

                seen = []
                with mock.patch.object(
                    self.events,
                    "_handle_new_message_event",
                    side_effect=lambda c, ev, mid: seen.append(ev.message.text),
                ):
                    replayed = self.events.replay_pending_inbox_events(self.cardinal, app_state=self.state)
                assert replayed == 1
                assert seen == ["https://t.me/ok"]
                assert db_inbox.list_pending_inbox_events() == []

    def test_event_inbox_sync_serializers_and_dead_letter_notify_guards(self):
        from datetime import datetime

        from src.core import event_inbox_sync

        assert event_inbox_sync.sale_timestamp("bad-date") is None
        assert event_inbox_sync.sale_timestamp(datetime(2025, 1, 1, 0, 0, 0)) is not None
        assert event_inbox_sync.sale_timestamp(10**12) is None
        assert event_inbox_sync.sale_currency(SimpleNamespace(currency=None)) is None
        assert event_inbox_sync.sale_currency(SimpleNamespace(currency=SimpleNamespace(code="USD"))) == "USD"
        assert event_inbox_sync.json_scalar(SimpleNamespace(name="PAID")) == "PAID"
        assert event_inbox_sync.json_scalar(object()).startswith("<object")

        assert event_inbox_sync.serialize_critical_event(
            _NewOrderEvent(SimpleNamespace(id="")),
            new_order_cls=_NewOrderEvent,
            order_status_cls=_OrderStatusChangedEvent,
            new_message_cls=_NewMessageEvent,
        ) is None
        assert event_inbox_sync.serialize_critical_event(
            _OrderStatusChangedEvent(SimpleNamespace(id="")),
            new_order_cls=_NewOrderEvent,
            order_status_cls=_OrderStatusChangedEvent,
            new_message_cls=_NewMessageEvent,
        ) is None
        assert event_inbox_sync.serialize_critical_event(
            _NewMessageEvent(SimpleNamespace(author_id=0, i_am_seller=True, type=None, text="x")),
            new_order_cls=_NewOrderEvent,
            order_status_cls=_OrderStatusChangedEvent,
            new_message_cls=_NewMessageEvent,
        ) is None
        sys_evt = event_inbox_sync.serialize_critical_event(
            _NewMessageEvent(SimpleNamespace(id=None, author_id=0, i_am_seller=True, type="ORDER_CONFIRMED", text="ok", chat_id=5)),
            new_order_cls=_NewOrderEvent,
            order_status_cls=_OrderStatusChangedEvent,
            new_message_cls=_NewMessageEvent,
        )
        assert sys_evt is not None and sys_evt[0].startswith("sys_msg:")

        assert event_inbox_sync.serialize_buyer_message_event("not-msg", new_message_cls=_NewMessageEvent) is None
        assert event_inbox_sync.serialize_buyer_message_event(_NewMessageEvent(None), new_message_cls=_NewMessageEvent) is None
        assert event_inbox_sync.serialize_buyer_message_event(
            _NewMessageEvent(SimpleNamespace(author_id=0, text="sys")), new_message_cls=_NewMessageEvent
        ) is None
        buyer_evt = event_inbox_sync.serialize_buyer_message_event(
            _NewMessageEvent(SimpleNamespace(id=None, author_id=77, author="u", text="hi", chat_id=9)),
            my_id=99,
            new_message_cls=_NewMessageEvent,
        )
        assert buyer_evt is not None and buyer_evt[0].startswith("buyer_msg:")

        # Dead-letter notification guards: no callback, missing chat, exception inside notify_fn
        event_inbox_sync.notify_admin_dead_letter("k", "err", notify_fn=None)
        event_inbox_sync.notify_admin_dead_letter("k", "err", config_loader=dict, notify_fn=lambda *a: None)
        with mock.patch.object(rt.STATE, "bot", SimpleNamespace()):
            event_inbox_sync.notify_admin_dead_letter(
                "k",
                "err",
                config_loader=lambda: {"notification_chat_id": 123},
                notify_fn=lambda *a: (_ for _ in ()).throw(RuntimeError("boom")),
            )





def test_event_inbox_atomic_lease_prevents_double_claim_and_dead_letter_mutation(tmp_path: Path) -> None:
    from src.storage import db, db_inbox

    db_path = str(tmp_path / "inbox_lease.db")
    db.init_db(db_path)

    assert db_inbox.enqueue_inbox_event("buyer_msg:m1", "buyer_msg", {"text": "hi"}, db_path=db_path) is True
    # Duplicate enqueue does not overwrite or return True.
    assert db_inbox.enqueue_inbox_event("buyer_msg:m1", "buyer_msg", {"text": "dup"}, db_path=db_path) is False

    tok1 = db_inbox.claim_inbox_event("buyer_msg:m1", db_path=db_path)
    assert tok1 is not None
    # Active processing lease blocks concurrent claim and replay.
    assert db_inbox.claim_inbox_event("buyer_msg:m1", db_path=db_path) is None
    assert db_inbox.claim_pending_inbox_events(db_path=db_path) == []

    # Wrong claim token cannot delete or fail the leased row.
    assert db_inbox.mark_inbox_event_done("buyer_msg:m1", claim_token="wrong", db_path=db_path) is False
    assert db_inbox.record_inbox_event_failure("buyer_msg:m1", "bad", claim_token="wrong", db_path=db_path) == "stale_claim"

    # Poison pill reaches dead_letter and further failure calls do not increment attempts.
    assert db_inbox.record_inbox_event_failure("buyer_msg:m1", "boom", max_attempts=1, claim_token=tok1, db_path=db_path) == "dead_letter"
    assert db_inbox.record_inbox_event_failure("buyer_msg:m1", "boom2", max_attempts=1, db_path=db_path) == "dead_letter"
    dead = db_inbox.list_dead_letter_inbox_events(db_path=db_path)
    assert len(dead) == 1
    assert dead[0]["attempts"] == 1
    assert dead[0]["last_error"] == "boom"
