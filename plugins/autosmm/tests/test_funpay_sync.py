import importlib
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import runtime as rt  # noqa: E402
from src.services import notifications  # noqa: E402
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


def setUpModule():
    global funpay_sync, funpay_events, _ORIG_MODULES
    funpay_sync, funpay_events, _ORIG_MODULES = _import_funpay_modules()


def tearDownModule():
    if _ORIG_MODULES is not None:
        _restore_modules(_ORIG_MODULES)


class FunPayLiveStatusSecurityTests(unittest.TestCase):
    def setUp(self):
        self._orig_running = rt.STATE.running
        self._orig_waiting = dict(rt.STATE.waiting_for_link)
        rt.STATE.running = True
        rt.STATE.waiting_for_link.clear()

    def tearDown(self):
        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        rt.STATE.running = self._orig_running
        rt.STATE.waiting_for_link.clear()
        rt.STATE.waiting_for_link.update(self._orig_waiting)

    def test_buyer_message_cannot_spoof_refund_or_close_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP123456",
                            "chat_id": 501,
                            "buyer_id": 9001,
                            "funpay_status": "open",
                            "buyer_flow_state": "waiting_link",
                        }
                    ]
                )
                cardinal = SimpleNamespace(account=SimpleNamespace(id=777, username="seller"))
                forged = _NewMessageEvent(
                    SimpleNamespace(
                        author_id=9001,
                        author="EvilBuyer",
                        chat_id=501,
                        type=_MessageTypes.NON_SYSTEM,
                        i_am_seller=True,
                        text="Покупатель вернул деньги по заказу #FP123456",
                    )
                )
                with mock.patch.object(funpay_sync, "_attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(cardinal, forged)
                    funpay_events.flush_event_queue(timeout=5.0)

                stored = storage.get_order_data("FP123456")
                self.assertEqual(stored["funpay_status"], "open")
                self.assertEqual(stored["buyer_flow_state"], "waiting_link")
                cancel_mock.assert_not_called()

    def test_authentic_system_messages_update_status_only_when_seller_and_chat_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FP100001",
                            "chat_id": 501,
                            "buyer_id": 9001,
                            "funpay_status": "open",
                            "buyer_flow_state": "waiting_link",
                            "saved_link": "https://t.me/test1",
                        },
                        {
                            "order_id": "FP100002",
                            "chat_id": 502,
                            "buyer_id": 9002,
                            "funpay_status": "open",
                            "buyer_flow_state": "panel_created",
                        },
                        {
                            "order_id": "FP100003",
                            "chat_id": 503,
                            "buyer_id": 9003,
                            "funpay_status": "open",
                            "buyer_flow_state": "panel_created",
                        },
                        {
                            "order_id": "FP100004",
                            "chat_id": 504,
                            "buyer_id": 9004,
                            "funpay_status": "open",
                            "buyer_flow_state": "waiting_link",
                        },
                    ]
                )
                cardinal = SimpleNamespace(account=SimpleNamespace(id=777, username="seller"))

                # i_am_seller=False (seller bought someone else's lot) must be ignored.
                as_buyer_refund = _NewMessageEvent(
                    SimpleNamespace(
                        author_id=0,
                        author="FunPay",
                        chat_id=501,
                        type=_MessageTypes.REFUND,
                        i_am_seller=False,
                        text="Продавец вернул деньги покупателю по заказу #FP100001.",
                    )
                )
                funpay_events.auto_smm_handler(cardinal, as_buyer_refund)
                funpay_events.flush_event_queue(timeout=5.0)
                self.assertEqual(storage.get_order_data("FP100001")["funpay_status"], "open")

                # Mismatched chat_id must be rejected even with author_id=0.
                wrong_chat_refund = _NewMessageEvent(
                    SimpleNamespace(
                        author_id=0,
                        author="FunPay",
                        chat_id=999,
                        type=_MessageTypes.REFUND,
                        i_am_seller=True,
                        text="Продавец вернул деньги по заказу #FP100001.",
                    )
                )
                funpay_events.auto_smm_handler(cardinal, wrong_chat_refund)
                funpay_events.flush_event_queue(timeout=5.0)
                self.assertEqual(storage.get_order_data("FP100001")["funpay_status"], "open")

                # Authentic full refund in matching chat.
                real_refund = _NewMessageEvent(
                    SimpleNamespace(
                        author_id=0,
                        author="FunPay",
                        chat_id=501,
                        type=_MessageTypes.REFUND,
                        i_am_seller=True,
                        text="Продавец вернул деньги по заказу #FP100001.",
                    )
                )
                with mock.patch.object(funpay_sync, "_attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(cardinal, real_refund)
                    funpay_events.flush_event_queue(timeout=5.0)
                stored1 = storage.get_order_data("FP100001")
                self.assertEqual(stored1["funpay_status"], "refunded")
                self.assertEqual(stored1["buyer_flow_state"], "refunded")
                self.assertIsNone(stored1.get("saved_link"))
                cancel_mock.assert_called_once()

                # Authentic confirmation.
                real_confirm = _NewMessageEvent(
                    SimpleNamespace(
                        author_id=0,
                        author="FunPay",
                        chat_id=502,
                        type=_MessageTypes.ORDER_CONFIRMED,
                        i_am_seller=True,
                        text="Покупатель подтвердил выполнение заказа #FP100002.",
                    )
                )
                funpay_events.auto_smm_handler(cardinal, real_confirm)
                funpay_events.flush_event_queue(timeout=5.0)
                self.assertEqual(storage.get_order_data("FP100002")["funpay_status"], "closed")

                # Partial refund (FunPayAPI sets i_am_seller=None) must be accepted without full cancel.
                partial_refund = _NewMessageEvent(
                    SimpleNamespace(
                        author_id=0,
                        author="FunPay",
                        chat_id=503,
                        type=_MessageTypes.PARTIAL_REFUND,
                        i_am_seller=None,
                        text="Часть средств по заказу #FP100003 возвращена покупателю.",
                    )
                )
                with mock.patch.object(funpay_sync, "_attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(cardinal, partial_refund)
                    funpay_events.flush_event_queue(timeout=5.0)
                self.assertEqual(storage.get_order_data("FP100003")["funpay_status"], "partially_refunded")
                cancel_mock.assert_not_called()

    def test_order_status_changed_event_closes_and_confirms_refund_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {"order_id": "FP200001", "chat_id": 601, "funpay_status": "open"},
                        {"order_id": "FP200002", "chat_id": 602, "funpay_status": "open"},
                    ]
                )
                get_order_mock = mock.MagicMock(
                    return_value=SimpleNamespace(status=_OrderStatuses.PARTIALLY_REFUNDED)
                )
                cardinal = SimpleNamespace(account=SimpleNamespace(id=777, get_order=get_order_mock))

                # Unrelated order should be ignored without HTTP calls.
                funpay_events.auto_smm_handler(
                    cardinal,
                    _OrderStatusChangedEvent(SimpleNamespace(id="FOREIGN1", status=_OrderStatuses.CLOSED)),
                )
                funpay_events.flush_event_queue(timeout=5.0)
                get_order_mock.assert_not_called()

                # CLOSED updates directly with 0 extra HTTP requests.
                funpay_events.auto_smm_handler(
                    cardinal,
                    _OrderStatusChangedEvent(SimpleNamespace(id="FP200001", status=_OrderStatuses.CLOSED)),
                )
                funpay_events.flush_event_queue(timeout=5.0)
                self.assertEqual(storage.get_order_data("FP200001")["funpay_status"], "closed")
                get_order_mock.assert_not_called()

                # REFUNDED shortcut confirms full vs partial via get_order before canceling panel.
                with mock.patch.object(funpay_sync, "_attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(
                        cardinal,
                        _OrderStatusChangedEvent(SimpleNamespace(id="FP200002", status=_OrderStatuses.REFUNDED)),
                    )
                    funpay_events.flush_event_queue(timeout=5.0)
                get_order_mock.assert_called_once_with("FP200002")
                self.assertEqual(storage.get_order_data("FP200002")["funpay_status"], "partially_refunded")
                cancel_mock.assert_not_called()


class FunPayBatchAndNewOrderTests(unittest.TestCase):
    def setUp(self):
        self._orig_running = rt.STATE.running
        self._orig_waiting = dict(rt.STATE.waiting_for_link)
        rt.STATE.running = True
        rt.STATE.waiting_for_link.clear()

    def tearDown(self):
        funpay_events.stop_event_workers(drain=False, timeout=2.0)
        rt.STATE.running = self._orig_running
        rt.STATE.waiting_for_link.clear()
        rt.STATE.waiting_for_link.update(self._orig_waiting)

    def test_run_funpay_status_sync_uses_batches_of_ten_and_preserves_timestamp_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                old_ts = "2020-01-01 00:00:00"
                records = [
                    {
                        "order_id": f"FPB{idx:05d}",
                        "chat_id": 700 + idx,
                        "funpay_status": "open",
                        "funpay_status_checked_at": old_ts,
                        "created_at": 1000 + idx,
                    }
                    for idx in range(12)
                ]
                storage.save_orders_data(records)

                batch_calls = []

                def fake_batch(*order_ids):
                    batch_calls.append(order_ids)
                    self.assertLessEqual(len(order_ids), 10)
                    if "FPB00010" in order_ids:
                        raise RuntimeError("transient batch timeout")
                    return {oid: SimpleNamespace(status=_OrderStatuses.CLOSED) for oid in order_ids}

                def fake_get_order(oid):
                    if oid == "FPB00011":
                        raise RuntimeError("per-order network error")
                    return SimpleNamespace(status=_OrderStatuses.CLOSED)

                cardinal = SimpleNamespace(
                    account=SimpleNamespace(
                        get_orders_by_ids=fake_batch,
                        get_order=fake_get_order,
                    )
                )

                funpay_sync._run_funpay_status_sync(cardinal, recovery=False)

                self.assertEqual([len(c) for c in batch_calls], [10, 2])
                self.assertEqual(storage.get_order_data("FPB00000")["funpay_status"], "closed")
                self.assertNotEqual(storage.get_order_data("FPB00000")["funpay_status_checked_at"], old_ts)
                # Fallback succeeded for FPB00010 and failed for FPB00011.
                self.assertEqual(storage.get_order_data("FPB00010")["funpay_status"], "closed")
                failed_rec = storage.get_order_data("FPB00011")
                self.assertEqual(failed_rec["funpay_status"], "open")
                self.assertEqual(failed_rec["funpay_status_checked_at"], old_ts)

    def test_refresh_funpay_status_for_order_logs_and_preserves_checked_at_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                old_ts = "2020-01-01 00:00:00"
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FPERR1",
                            "chat_id": 801,
                            "funpay_status": "open",
                            "funpay_status_checked_at": old_ts,
                        }
                    ]
                )
                cardinal = SimpleNamespace(
                    account=SimpleNamespace(get_order=mock.MagicMock(side_effect=RuntimeError("boom")))
                )
                with mock.patch.object(rt.logger, "warning") as warn_mock:
                    result = funpay_sync._refresh_funpay_status_for_order(
                        cardinal,
                        {"order_id": "FPERR1", "funpay_status": "open", "funpay_status_checked_at": old_ts},
                        force_check=True,
                    )

                self.assertEqual(result["funpay_status_checked_at"], old_ts)
                self.assertEqual(storage.get_order_data("FPERR1")["funpay_status_checked_at"], old_ts)
                warn_mock.assert_called()

    def test_new_order_skips_foreign_lot_without_http_and_uses_chat_cache_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg = {
                "lot_mapping": {
                    "lot_1": {"name": "Telegram подписчики", "id_yslygi": 10, "real_amount": 100, "service_number": 1}
                },
                "messages": {"after_payment": "Отправьте ссылку"},
            }
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "lot_mapping", cfg["lot_mapping"]),
                mock.patch.object(funpay_events, "load_config", return_value=cfg),
            ):
                get_order_mock = mock.MagicMock()
                get_chat_mock = mock.MagicMock(return_value=SimpleNamespace(id=555))
                send_msg_mock = mock.MagicMock()
                cardinal = SimpleNamespace(
                    account=SimpleNamespace(get_order=get_order_mock, get_chat_by_name=get_chat_mock),
                    send_message=send_msg_mock,
                )

                foreign_event = _NewOrderEvent(
                    SimpleNamespace(
                        id="FOREIGN99",
                        description="Steam Key Random",
                        amount=1,
                        price=50.0,
                        buyer_id=101,
                        buyer_username="buyer0",
                        chat_id="users-1-101",
                    )
                )
                funpay_events.auto_smm_handler(cardinal, foreign_event)
                funpay_events.flush_event_queue(timeout=5.0)
                get_order_mock.assert_not_called()
                get_chat_mock.assert_not_called()
                self.assertIsNone(storage.get_order_data("FOREIGN99"))

                # Cached chat lookup avoids get_order even for matched SMM orders.
                matched_event = _NewOrderEvent(
                    SimpleNamespace(
                        id="SMM1001",
                        description="Telegram подписчики",
                        amount=1,
                        price=100.0,
                        buyer_id=202,
                        buyer_username="buyer_cached",
                        chat_id="users-1-202",
                    )
                )
                funpay_events.auto_smm_handler(cardinal, matched_event)
                funpay_events.flush_event_queue(timeout=5.0)
                get_chat_mock.assert_called_once_with("buyer_cached")
                get_order_mock.assert_not_called()
                stored = storage.get_order_data("SMM1001")
                self.assertEqual(stored["chat_id"], 555)
                self.assertEqual(stored["buyer_username"], "buyer_cached")
                send_msg_mock.assert_called_once()

                # Cache miss falls back to get_order cleanly.
                get_chat_mock.return_value = None
                get_order_mock.return_value = SimpleNamespace(chat_id=666, buyer_id=303, buyer_username="buyer_miss")
                miss_event = _NewOrderEvent(
                    SimpleNamespace(
                        id="SMM1002",
                        description="Telegram подписчики",
                        amount=1,
                        price=100.0,
                        buyer_id=303,
                        buyer_username="buyer_miss",
                        chat_id="users-1-303",
                    )
                )
                funpay_events.auto_smm_handler(cardinal, miss_event)
                funpay_events.flush_event_queue(timeout=5.0)
                get_order_mock.assert_called_once_with("SMM1002")
                self.assertEqual(storage.get_order_data("SMM1002")["chat_id"], 666)

    def test_auto_smm_handler_dispatches_async_preserves_waiting_before_send_and_skips_none_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg = {
                "lot_mapping": {
                    "lot_1": {"name": "Telegram подписчики", "id_yslygi": 10, "real_amount": 100, "service_number": 1}
                },
                "messages": {"after_payment": "Отправьте ссылку"},
            }
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "lot_mapping", cfg["lot_mapping"]),
                mock.patch.object(funpay_events, "load_config", return_value=cfg),
            ):
                gate = threading.Event()
                started = threading.Event()
                lookup_finished = threading.Event()
                waiting_at_send = []

                def slow_get_chat(username):
                    if username == "buyer_slow":
                        started.set()
                        gate.wait(timeout=2.0)
                        lookup_finished.set()
                        return SimpleNamespace(id=777)
                    return None

                def fake_send_buyer(chat_id, text):
                    waiting_at_send.append((chat_id, dict(rt.STATE.waiting_for_link)))
                    return [SimpleNamespace(id=1)]

                cardinal = SimpleNamespace(
                    account=SimpleNamespace(get_order=mock.MagicMock(return_value=None), get_chat_by_name=slow_get_chat),
                    send_message=mock.MagicMock(side_effect=fake_send_buyer),
                )
                slow_evt = _NewOrderEvent(
                    SimpleNamespace(
                        id="SMMSLOW1",
                        description="Telegram подписчики",
                        amount=1,
                        price=100.0,
                        buyer_id=404,
                        buyer_username="buyer_slow",
                        chat_id="users-1-404",
                    )
                )
                no_chat_evt = _NewOrderEvent(
                    SimpleNamespace(
                        id="SMMNOCHAT",
                        description="Telegram подписчики",
                        amount=1,
                        price=100.0,
                        buyer_id=405,
                        buyer_username="buyer_nochat",
                        chat_id=None,
                    )
                )
                try:
                    funpay_events.auto_smm_handler(cardinal, slow_evt)
                    self.assertTrue(started.wait(timeout=1.5))
                    self.assertFalse(lookup_finished.is_set())

                    funpay_events.auto_smm_handler(cardinal, no_chat_evt)
                    gate.set()
                    funpay_events.flush_event_queue(timeout=5.0)
                finally:
                    gate.set()

                funpay_events._send_buyer_message(cardinal, None, "ignored")
                cardinal.send_message.assert_called_once()

                self.assertEqual(len(waiting_at_send), 1)
                self.assertEqual(waiting_at_send[0][0], 777)
                self.assertIn("SMMSLOW1", waiting_at_send[0][1])
                no_chat_stored = storage.get_order_data("SMMNOCHAT")
                self.assertIsNotNone(no_chat_stored)
                self.assertIsNone(no_chat_stored.get("chat_id"))
                self.assertEqual(no_chat_stored.get("buyer_flow_state"), "waiting_link")

    def test_same_order_lock_serializes_concurrent_event_and_sync_mutations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [{"order_id": "FPLOCK01", "chat_id": 888, "funpay_status": "open", "buyer_flow_state": "waiting_link"}]
                )
                active = 0
                max_active = 0
                count_lock = threading.Lock()
                orig_apply = funpay_sync._apply_funpay_status_update

                def observed_apply(*args, **kwargs):
                    nonlocal active, max_active
                    with count_lock:
                        active += 1
                        max_active = max(max_active, active)
                    time.sleep(0.05)
                    try:
                        return orig_apply(*args, **kwargs)
                    finally:
                        with count_lock:
                            active -= 1

                cardinal = SimpleNamespace(account=SimpleNamespace(id=777, get_order=mock.MagicMock()))
                errors = []
                with mock.patch.object(funpay_sync, "_apply_funpay_status_update", side_effect=observed_apply):
                    def run_sync(fn, arg):
                        try:
                            fn(cardinal, arg)
                        except Exception as exc:
                            errors.append(exc)

                    t1 = threading.Thread(
                        target=run_sync,
                        args=(
                            funpay_sync._sync_funpay_status_from_order_event,
                            _OrderStatusChangedEvent(SimpleNamespace(id="FPLOCK01", status=_OrderStatuses.CLOSED)),
                        ),
                    )
                    t2 = threading.Thread(
                        target=run_sync,
                        args=(
                            funpay_sync._sync_funpay_status_from_event,
                            SimpleNamespace(
                                author_id=0,
                                author="FunPay",
                                chat_id=888,
                                type=_MessageTypes.ORDER_CONFIRMED,
                                i_am_seller=True,
                                text="Покупатель подтвердил выполнение заказа #FPLOCK01.",
                            ),
                        ),
                    )
                    t1.start()
                    t2.start()
                    t1.join(timeout=2.0)
                    t2.join(timeout=2.0)

                self.assertEqual(errors, [])
                self.assertEqual(max_active, 1)

    def test_send_order_started_notification_reuses_stored_buyer_username(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg = {"notification_chat_id": 9999}
            sent_texts = []
            fake_bot = SimpleNamespace(send_message=lambda cid, txt, **kw: sent_texts.append(txt))
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "bot", fake_bot),
                mock.patch.object(notifications, "load_config", return_value=cfg),
                mock.patch.object(
                    notifications,
                    "_fetch_start_notification_charge",
                    return_value=(12.5, "RUB", 12.5, 1.0, 37.5),
                ),
            ):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "FPNOTIF1",
                            "chat_id": 501,
                            "buyer_username": "stored_buyer",
                            "spent": 12.5,
                            "currency": "RUB",
                        }
                    ]
                )
                get_order_mock = mock.MagicMock()
                cardinal = SimpleNamespace(
                    account=SimpleNamespace(get_order=get_order_mock),
                    telegram=SimpleNamespace(bot=fake_bot),
                )
                notifications.send_order_started_notification(
                    cardinal,
                    "FPNOTIF1",
                    777888,
                    "https://panel.example/api/v2",
                    "key",
                    50.0,
                    100,
                )
                get_order_mock.assert_not_called()
                self.assertEqual(len(sent_texts), 1)
                self.assertIn("stored_buyer", sent_texts[0])

    def test_resolve_event_shard_key_unifies_order_and_message_events_for_same_buyer(self):
        order_evt = _NewOrderEvent(SimpleNamespace(id="12345", buyer_username="alex_smith", chat_id=None))
        msg_evt = _NewMessageEvent(SimpleNamespace(author="alex_smith", author_id=77, chat_id=999))

        key_order = funpay_events._resolve_event_shard_key(order_evt)
        key_msg = funpay_events._resolve_event_shard_key(msg_evt)
        self.assertEqual(key_order, "user:alex_smith")
        self.assertEqual(key_msg, "user:alex_smith")

    def test_funpay_events_resolves_buyer_chat_before_order_lock(self):
        call_order = []
        lock_held_during_resolve = []

        class MockOrderLock:
            def __enter__(self):
                call_order.append("lock_enter")
                return self

            def __exit__(self, *args):
                call_order.append("lock_exit")

        def mock_resolve_target(c, order):
            call_order.append("resolve_target")
            lock_held_during_resolve.append("lock_enter" in call_order and "lock_exit" not in call_order)
            return (123, 456, "buyer42")

        fake_cardinal = SimpleNamespace(account=None, send_message=mock.MagicMock())
        fake_order = SimpleNamespace(id="FP-ORD-1", description="AutoSMM Lot", price=100.0, amount=1, raw_chat_id=None)
        fake_event = SimpleNamespace(order=fake_order)

        with (
            mock.patch.object(
                funpay_events,
                "resolve_lot_by_description",
                return_value={"ok": True, "lot_number": 1, "service_number": 1, "service_id": 10, "multiplier": 1, "min_count": 10},
            ),
            mock.patch.object(funpay_events, "load_config", return_value={}),
            mock.patch.object(funpay_events, "_resolve_buyer_chat_target", side_effect=mock_resolve_target),
            mock.patch.object(rt, "get_order_lock", return_value=MockOrderLock()),
            mock.patch.object(funpay_events, "_persist_and_notify_matched_order"),
        ):
            funpay_events._handle_new_order_event(fake_cardinal, fake_event)

        self.assertEqual(call_order, ["resolve_target"])
        self.assertEqual(lock_held_during_resolve, [False])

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
                self.assertTrue(first_started.wait(timeout=1.5))
                funpay_events.auto_smm_handler(cardinal, ev2)

                stopped = funpay_events.stop_event_workers(drain=True, timeout=0.1)
                self.assertFalse(stopped)
                release_first.set()
                time.sleep(0.15)
        finally:
            release_first.set()
            funpay_events.stop_event_workers(drain=False, timeout=2.0)

        self.assertEqual(dispatched, ["EV-SLOW-1"])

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
                self.assertTrue(first_started.wait(timeout=1.5))
                funpay_events.auto_smm_handler(cardinal, ev2)
                funpay_events.auto_smm_handler(cardinal, ev3)

                releaser = threading.Timer(0.05, release_first.set)
                releaser.start()
                try:
                    stopped = funpay_events.stop_event_workers(drain=True, timeout=3.0)
                finally:
                    releaser.cancel()
                self.assertTrue(stopped)
        finally:
            release_first.set()
            funpay_events.stop_event_workers(drain=False, timeout=2.0)

        self.assertEqual(dispatched, ["EV-DRAIN-1", "EV-DRAIN-2", "EV-DRAIN-3"])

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
                self.assertTrue(first_started.wait(timeout=1.5))
                funpay_events.auto_smm_handler(cardinal, msg_fill)
                funpay_events.auto_smm_handler(cardinal, msg_drop)
                funpay_events.auto_smm_handler(cardinal, ord_crit)
                funpay_events.auto_smm_handler(cardinal, status_crit)

                release_first.set()
                self.assertTrue(funpay_events.flush_event_queue(timeout=3.0))
        finally:
            release_first.set()
            funpay_events.stop_event_workers(drain=False, timeout=2.0)

        self.assertIn("EV-BP-1", dispatched)
        self.assertIn("MSG-FILL", dispatched)
        self.assertNotIn("MSG-DROP", dispatched)
        self.assertIn("ORD-CRIT", dispatched)
        self.assertIn("STATUS-CRIT", dispatched)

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
                    self.assertTrue(first_started.wait(timeout=1.5))
                    # Fill capacity=1
                    funpay_events.auto_smm_handler(
                        cardinal,
                        _NewOrderEvent(SimpleNamespace(id="EV-FILLER", buyer_username="u1", chat_id=1)),
                        app_state=state,
                    )
                    # Queue is now completely full -> goes to durable event_inbox
                    funpay_events.auto_smm_handler(cardinal, ev_full, app_state=state)
                    release_first.set()
                    self.assertTrue(funpay_events.flush_event_queue(timeout=3.0))

                    pending = db_inbox.list_pending_inbox_events()
                    self.assertTrue(any(item["event_key"] == "new_order:ORD-DURABLE-1" for item in pending))
                    self.assertNotIn("ORD-DURABLE-1", dispatched)

                    with (
                        mock.patch.object(
                            funpay_events,
                            "resolve_lot_by_description",
                            return_value={
                                "ok": True,
                                "lot_key": "Лот тест",
                                "service_number": 1,
                                "service_id": 10,
                                "real_amount": 100,
                            },
                        ),
                        mock.patch.object(funpay_events, "load_config", return_value={"messages": {}}),
                    ):
                        replayed = funpay_events.replay_pending_inbox_events(cardinal, app_state=state)

                    self.assertGreaterEqual(replayed, 1)
                    self.assertIsNotNone(storage.get_order_data("ORD-DURABLE-1"))
                    self.assertEqual(
                        [item for item in db_inbox.list_pending_inbox_events() if item["event_key"] == "new_order:ORD-DURABLE-1"],
                        [],
                    )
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

            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(funpay_events, "resolve_lot_by_description", side_effect=_fake_resolve),
                mock.patch.object(funpay_events, "load_config", return_value={"messages": {}}),
            ):
                recovered = funpay_events.reconcile_missed_funpay_orders(cardinal, app_state=state)
                self.assertEqual(recovered, 1)
                self.assertIsNotNone(storage.get_order_data("FP-MISSED-1"))
                self.assertIsNone(storage.get_order_data("FP-OTHER-1"))
                self.assertIsNone(storage.get_order_data("FP-CLOSED-1"))
                self.assertIn("FP-OTHER-1", state.checked_non_autosmm_order_ids)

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
                cands = funpay_sync._collect_funpay_status_candidates(storage.load_orders_data(), recovery=False)
                cand_ids = {rec["order_id"] for rec in cands}
                self.assertIn("FP-PART-REF-1", cand_ids)
                self.assertNotIn("FP-FULL-REF-1", cand_ids)

                # Live OrderStatusChangedEvent(REFUNDED) while get_order fails transiently
                failing_c = SimpleNamespace(
                    account=SimpleNamespace(get_order=mock.MagicMock(side_effect=RuntimeError("FunPay timeout")))
                )
                ev = _OrderStatusChangedEvent(
                    SimpleNamespace(id="FP-PART-REF-1", status=_OrderStatuses.REFUNDED, buyer_username="buyer")
                )
                funpay_events.auto_smm_handler(failing_c, ev, app_state=state)
                self.assertTrue(funpay_events.flush_event_queue(timeout=3.0))

                # Order must remain partially_refunded AND event must stay pending in event_inbox
                self.assertEqual(storage.get_order_data("FP-PART-REF-1")["funpay_status"], "partially_refunded")
                pending = db_inbox.list_pending_inbox_events()
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["event_type"], "order_status")
                self.assertEqual(pending[0]["attempts"], 1)

                # Once FunPay recovers, replay_pending_inbox_events promotes order to refunded and clears inbox
                ok_c = SimpleNamespace(
                    account=SimpleNamespace(
                        get_order=mock.MagicMock(return_value=SimpleNamespace(status=_OrderStatuses.REFUNDED))
                    )
                )
                with mock.patch.object(funpay_sync, "_attempt_panel_cancel_after_funpay_refund"):
                    replayed = funpay_events.replay_pending_inbox_events(ok_c, app_state=state)
                self.assertEqual(replayed, 1)
                self.assertEqual(storage.get_order_data("FP-PART-REF-1")["funpay_status"], "refunded")
                self.assertEqual(db_inbox.list_pending_inbox_events(), [])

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
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                funpay_events._persist_and_notify_matched_order(
                    fake_c,
                    {"messages": {"after_payment": "Welcome #{order_id_funpay}"}},
                    order_obj,
                    510,
                    77,
                    "buyer_e2e",
                    lot_result,
                )
                rec = db_orders.get_order("FP-WLC-E2E")
                self.assertTrue(rec.get("welcome_prompt_pending"))
                self.assertFalse(rec.get("welcome_prompt_sent"))

                should_fail = False
                with mock.patch.object(
                    orders,
                    "load_config",
                    return_value={"messages": {"after_payment": "Welcome #{order_id_funpay}"}},
                ):
                    delivered = orders._retry_pending_welcome_prompts(fake_c, app_state=state, now_monotonic=20.0)
                self.assertEqual(delivered, 1)
                self.assertEqual(len(sent), 1)
                self.assertFalse(db_orders.get_order("FP-WLC-E2E").get("welcome_prompt_pending"))
                self.assertTrue(db_orders.get_order("FP-WLC-E2E").get("welcome_prompt_sent"))


class TelegramFileUploadStateTests(unittest.TestCase):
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
            mock.patch.object(tg_files, "_restore_backup_wrapper", side_effect=_restore_side_effect) as restore_mock,
        ):
            tg_files.restore_backup_prompt(call)
            self.assertEqual(states.get((100, 42)), tg_common.STATE_RESTORE_BACKUP)

            # JSON list instead of backup dict must be rejected by restore wrapper with error message.
            tg_files.handle_backup_restore_upload(msg_list_payload)
            self.assertNotIn((100, 42), states)
            restore_mock.assert_called_once_with(["lot_mapping"])
            self.assertIn("не похож на полный бэкап", sent_messages[-1][1])
            restore_mock.reset_mock()

            # Unauthorized user must be blocked even if called directly.
            payload_bytes = json.dumps({"version": 2, "config": {"lot_mapping": {"l1": {"id_yslygi": 1}}}}).encode("utf-8")
            tg_files.handle_backup_restore_upload(msg_unauthorized)
            restore_mock.assert_not_called()

            # Authorized user with valid dict backup succeeds.
            tg_files.handle_backup_restore_upload(msg_list_payload)
            restore_mock.assert_called_once()
            self.assertIn("Бэкап восстановлен", sent_messages[-1][1])

            # Entering files_menu or /autosmm clears any active upload state.
            tg_files.restore_backup_prompt(call)
            self.assertEqual(states.get((100, 42)), tg_common.STATE_RESTORE_BACKUP)
            tg_files.files_menu(call)
            self.assertNotIn((100, 42), states)

            tg_files.restore_backup_prompt(call)
            self.assertEqual(states.get((100, 42)), tg_common.STATE_RESTORE_BACKUP)
            with mock.patch.object(tg_settings, "_open_main_settings_menu"):
                tg_settings.return_to_settings(call)
            self.assertNotIn((100, 42), states)


class MissedSalesTests(unittest.TestCase):
    def setUp(self):
        self.sync, self.events, self.modules = _import_funpay_modules()
        self.addCleanup(_restore_modules, self.modules)
        self.state = rt.AppState(running=True)
        self.lot = {"ok": True, "service_id": 10, "real_amount": 100, "service_number": 1, "lot_key": "lot_1"}
        self.sale = SimpleNamespace(
            id="FP-SALE", description="Matched Lot", amount=1, price=10, chat_id=550, buyer_id=5, status="PAID",
        )
        self.cardinal = SimpleNamespace(
            account=SimpleNamespace(get_sales=mock.Mock(return_value=(None, [self.sale]))),
            send_message=mock.Mock(return_value=[SimpleNamespace(id=1)]),
        )

    def test_reconciles_paid_order_after_empty_first_page(self):
        self.cardinal.account.get_sales.side_effect = [("older", []), (None, [self.sale])]
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.assertEqual(self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state), 1)
        self.assertEqual(self.cardinal.account.get_sales.call_args.kwargs["start_from"], "older")
        self.assertIsNotNone(storage.get_order_data(self.sale.id))

    def test_reconciliation_stops_on_repeating_cursor(self):
        self.cardinal.account.get_sales.return_value = ("older", [self.sale])
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.assertEqual(self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state), 1)
        self.assertEqual(self.cardinal.account.get_sales.call_count, 2)

    def test_reconciliation_checks_sale_again_after_lot_mapping_changes(self):
        unmatched = {"ok": False, "error": "no_match"}
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=unmatched):
            self.assertEqual(self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state), 0)
        self.assertIn(self.sale.id, self.state.checked_non_autosmm_order_ids)
        storage.save_config({"lot_mapping": {"lot_1": {"name": self.sale.description}}}, state=self.state)
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.assertEqual(self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state), 1)

    def test_reconciliation_preserves_sale_date_and_currency(self):
        from datetime import datetime, timedelta

        self.sale.date = datetime.now().astimezone() - timedelta(days=10)
        self.sale.currency = SimpleNamespace(code="USD")
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.assertEqual(self.events.reconcile_missed_funpay_orders(self.cardinal, app_state=self.state), 1)
        record = storage.get_order_data(self.sale.id)
        self.assertEqual(record["created_at"], int(self.sale.date.timestamp()))
        self.assertEqual(record["sale_currency"], "USD")

    def test_refunded_new_order_does_not_open_buyer_flow(self):
        self.sale.status = "REFUNDED"
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.events._handle_new_order_event(self.cardinal, SimpleNamespace(order=self.sale))
        self.assertIsNone(storage.get_order_data(self.sale.id))
        self.cardinal.send_message.assert_not_called()

    def test_api_pagination_callback_is_registered(self):
        from src import plugin

        telegram = SimpleNamespace(cbq_handler=mock.Mock(), msg_handler=mock.Mock(), file_handler=mock.Mock())
        plugin._register_telegram_callbacks(SimpleNamespace(telegram=telegram))
        page = SimpleNamespace(data="asmm:api_page_1")
        matches = [registration for registration in telegram.cbq_handler.call_args_list if registration.kwargs["func"](page)]
        self.assertEqual(len(matches), 1)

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
            self.assertTrue(polled.wait(3))
            return None

        with (
            mock.patch.object(rt, "STATE", self.state),
            mock.patch.object(self.state, "bot", mock.Mock()),
            mock.patch.object(orders, "_run_funpay_status_sync", side_effect=wait_during_recovery),
            mock.patch.object(orders, "_record_plugin_start_state"),
            mock.patch.object(orders, "_retry_pending_completion_notifications", side_effect=lambda *a, **k: polled.set()),
            mock.patch.object(self.events, "replay_pending_inbox_events"),
            mock.patch.object(self.events, "reconcile_missed_funpay_orders"),
            mock.patch.object(tg_files, "_create_full_backup", side_effect=fail_backup),
        ):
            monitor = threading.Thread(target=orders.start_order_checking, args=(self.cardinal,), daemon=True)
            monitor.start()
            try:
                self.assertTrue(ready.wait(3))
                tg_files._delete_autosmm_data_for_chat(1)
                self.assertTrue(self.state.running)
                self.assertTrue(polled.is_set())
                self.assertTrue(monitor.is_alive())
            finally:
                self.state.stop_event.set()
                release_recovery.set()
                monitor.join(4)

    def test_missing_chat_welcome_is_sent_after_order_lookup_recovers(self):
        from src.core import orders

        self.sale.chat_id = None
        self.cardinal.account.get_order = mock.Mock(side_effect=[TimeoutError(), SimpleNamespace(chat_id=550)])
        with mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot):
            self.events._handle_new_order_event(self.cardinal, SimpleNamespace(order=self.sale))
        self.assertTrue(storage.get_order_data(self.sale.id)["welcome_prompt_pending"])
        self.cardinal.send_message.assert_not_called()
        self.assertEqual(orders._retry_pending_welcome_prompts(self.cardinal, app_state=self.state), 1)
        self.assertEqual(storage.get_order_data(self.sale.id)["chat_id"], 550)
        self.assertTrue(storage.get_order_data(self.sale.id)["welcome_prompt_sent"])
        self.cardinal.send_message.assert_called_once()

    def test_welcome_resumes_after_last_confirmed_chunk(self):
        from src.core import orders

        cfg = {"messages": {"after_payment": "\n".join(f"Строка {n}" for n in range(20))}}
        self.cardinal.send_message.side_effect = [[SimpleNamespace(id=1)], [], [SimpleNamespace(id=2)]]
        self.events._persist_and_notify_matched_order(self.cardinal, cfg, self.sale, 550, 5, "buyer", self.lot)
        pending = storage.get_order_data(self.sale.id)
        self.assertTrue(pending["welcome_prompt_pending"])
        self.assertEqual(pending["welcome_prompt_chunks_sent"], 1)
        self.assertEqual(orders._retry_pending_welcome_prompts(self.cardinal, app_state=self.state), 1)
        sent = self.cardinal.send_message.call_args_list
        self.assertNotEqual(sent[0], sent[1])
        self.assertEqual(sent[1], sent[2])
        self.assertTrue(storage.get_order_data(self.sale.id)["welcome_prompt_sent"])

    def test_unchanged_partial_refund_keeps_first_detection(self):
        from src.storage import db_orders

        db_orders.upsert_order_dict({
            "order_id": self.sale.id,
            "funpay_status": "partially_refunded",
            "refund_source": "message",
            "refund_detected_at": "first",
        })
        record = storage.get_order_data(self.sale.id)
        self.sync._apply_funpay_status_update(
            self.sale.id, record, "partially_refunded", checked_at="second", source="sync", refund_source="sync"
        )
        updated = storage.get_order_data(self.sale.id)
        self.assertEqual(updated["refund_detected_at"], "first")
        self.assertEqual(updated["refund_source"], "message")
        self.assertEqual(updated["funpay_status_checked_at"], "second")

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
                    self.assertTrue(first_started.wait(timeout=1.5))
                    self.events.auto_smm_handler(self.cardinal, ev_filler, app_state=self.state)
                    self.events.auto_smm_handler(self.cardinal, buyer_msg, app_state=self.state)
                    release_first.set()
                    self.assertTrue(self.events.flush_event_queue(timeout=3.0))

                    pending = db_inbox.list_pending_inbox_events()
                    self.assertTrue(any(item["event_key"] == "buyer_msg:77701" for item in pending))

                    with mock.patch.object(
                        self.events,
                        "_handle_new_message_event",
                        side_effect=lambda c, ev, mid: seen_messages.append((ev.message.text, ev.message.chat_id)),
                    ):
                        replayed = self.events.replay_pending_inbox_events(self.cardinal, app_state=self.state)

                    self.assertEqual(replayed, 1)
                    self.assertEqual(seen_messages, [("https://t.me/test_channel", 901)])
                    self.assertEqual(db_inbox.list_pending_inbox_events(), [])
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
                    self.assertTrue(first_started.wait(timeout=1.5))
                    self.events.auto_smm_handler(self.cardinal, buyer_msg, app_state=self.state)
                    stopped = self.events.stop_event_workers(drain=True, timeout=0.05)
                    self.assertFalse(stopped)

                    pending = db_inbox.list_pending_inbox_events()
                    self.assertTrue(any(item["event_key"] == "buyer_msg:88802" for item in pending))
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
                    self.assertTrue(first_started.wait(timeout=1.5))
                    self.events.auto_smm_handler(self.cardinal, ev_filler, app_state=self.state)

                    with mock.patch.object(
                        db_inbox,
                        "enqueue_inbox_event",
                        side_effect=sqlite3.OperationalError("database is locked"),
                    ):
                        self.events.auto_smm_handler(self.cardinal, ev_spill, app_state=self.state)

                    release_first.set()
                    self.assertTrue(self.events.flush_event_queue(timeout=3.0))
                    self.assertEqual(db_inbox.list_pending_inbox_events(), [])

                    with (
                        mock.patch.object(self.events, "resolve_lot_by_description", return_value=self.lot),
                        mock.patch.object(self.events, "load_config", return_value={"messages": {}}),
                    ):
                        replayed = self.events.replay_pending_inbox_events(self.cardinal, app_state=self.state)

                    self.assertEqual(replayed, 1)
                    self.assertIsNotNone(storage.get_order_data("ORD-MEM-SPILL-1"))
                    self.assertEqual(db_inbox.list_pending_inbox_events(), [])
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
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.STATE, "bot", mock.MagicMock()),
                mock.patch.object(self.events, "load_config", return_value={"notification_chat_id": 55500, "messages": {}}),
                mock.patch.object(
                    tg_files,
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
                self.assertEqual(status, "dead_letter")
                self.assertEqual(len(sent_alerts), 1)
                self.assertEqual(sent_alerts[0][0], 55500)
                self.assertIn("buyer_msg:dl-1", sent_alerts[0][1])

                dead_items = db_inbox.list_dead_letter_inbox_events()
                self.assertEqual(len(dead_items), 1)
                self.assertEqual(dead_items[0]["last_error"], f"boom-{db_inbox.MAX_INBOX_ATTEMPTS - 1}")
                self.assertEqual(db_inbox.list_pending_inbox_events(), [])

                self.assertTrue(db_inbox.requeue_inbox_event("buyer_msg:dl-1"))
                self.assertEqual(db_inbox.list_dead_letter_inbox_events(), [])
                pending = db_inbox.list_pending_inbox_events()
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["attempts"], 0)

                seen = []
                with mock.patch.object(
                    self.events,
                    "_handle_new_message_event",
                    side_effect=lambda c, ev, mid: seen.append(ev.message.text),
                ):
                    replayed = self.events.replay_pending_inbox_events(self.cardinal, app_state=self.state)
                self.assertEqual(replayed, 1)
                self.assertEqual(seen, ["https://t.me/ok"])
                self.assertEqual(db_inbox.list_pending_inbox_events(), [])



if __name__ == "__main__":
    unittest.main()
