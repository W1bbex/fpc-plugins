import importlib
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
from src.services import notifications  # noqa: E402
from src.storage import storage  # noqa: E402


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



class FunPayLiveStatusSecurityTests:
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
                with mock.patch.object(funpay_sync, "attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(cardinal, forged)
                    funpay_events.flush_event_queue(timeout=5.0)

                stored = storage.get_order_data("FP123456")
                assert stored["funpay_status"] == "open"
                assert stored["buyer_flow_state"] == "waiting_link"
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
                assert storage.get_order_data("FP100001")["funpay_status"] == "open"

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
                assert storage.get_order_data("FP100001")["funpay_status"] == "open"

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
                with mock.patch.object(funpay_sync, "attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(cardinal, real_refund)
                    funpay_events.flush_event_queue(timeout=5.0)
                stored1 = storage.get_order_data("FP100001")
                assert stored1["funpay_status"] == "refunded"
                assert stored1["buyer_flow_state"] == "refunded"
                assert stored1.get("saved_link") is None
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
                assert storage.get_order_data("FP100002")["funpay_status"] == "closed"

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
                with mock.patch.object(funpay_sync, "attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(cardinal, partial_refund)
                    funpay_events.flush_event_queue(timeout=5.0)
                assert storage.get_order_data("FP100003")["funpay_status"] == "partially_refunded"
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
                assert storage.get_order_data("FP200001")["funpay_status"] == "closed"
                get_order_mock.assert_not_called()

                # REFUNDED shortcut confirms full vs partial via get_order before canceling panel.
                with mock.patch.object(funpay_sync, "attempt_panel_cancel_after_funpay_refund") as cancel_mock:
                    funpay_events.auto_smm_handler(
                        cardinal,
                        _OrderStatusChangedEvent(SimpleNamespace(id="FP200002", status=_OrderStatuses.REFUNDED)),
                    )
                    funpay_events.flush_event_queue(timeout=5.0)
                get_order_mock.assert_called_once_with("FP200002")
                assert storage.get_order_data("FP200002")["funpay_status"] == "partially_refunded"
                cancel_mock.assert_not_called()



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
                    assert len(order_ids) <= 10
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

                funpay_sync.run_funpay_status_sync(cardinal, recovery=False)

                assert [len(c) for c in batch_calls] == [10, 2]
                assert storage.get_order_data("FPB00000")["funpay_status"] == "closed"
                assert storage.get_order_data("FPB00000")["funpay_status_checked_at"] != old_ts
                # Fallback succeeded for FPB00010 and failed for FPB00011.
                assert storage.get_order_data("FPB00010")["funpay_status"] == "closed"
                failed_rec = storage.get_order_data("FPB00011")
                assert failed_rec["funpay_status"] == "open"
                assert failed_rec["funpay_status_checked_at"] == old_ts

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
                from src.core import funpay_refund_gate

                with mock.patch.object(rt.logger, "warning") as warn_mock:
                    result = funpay_refund_gate._refresh_funpay_status_for_order(
                        cardinal,
                        {"order_id": "FPERR1", "funpay_status": "open", "funpay_status_checked_at": old_ts},
                        force_check=True,
                    )

                assert result["funpay_status_checked_at"] == old_ts
                assert storage.get_order_data("FPERR1")["funpay_status_checked_at"] == old_ts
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
                assert storage.get_order_data("FOREIGN99") is None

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
                assert stored["chat_id"] == 555
                assert stored["buyer_username"] == "buyer_cached"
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
                assert storage.get_order_data("SMM1002")["chat_id"] == 666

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
                    assert started.wait(timeout=1.5)
                    assert not lookup_finished.is_set()

                    funpay_events.auto_smm_handler(cardinal, no_chat_evt)
                    gate.set()
                    funpay_events.flush_event_queue(timeout=5.0)
                finally:
                    gate.set()

                from src.core import buyer_messages
                buyer_messages.send_buyer_message(cardinal, None, "ignored")
                cardinal.send_message.assert_called_once()

                assert len(waiting_at_send) == 1
                assert waiting_at_send[0][0] == 777
                assert "SMMSLOW1" in waiting_at_send[0][1]
                no_chat_stored = storage.get_order_data("SMMNOCHAT")
                assert no_chat_stored is not None
                assert no_chat_stored.get("chat_id") is None
                assert no_chat_stored.get("buyer_flow_state") == "waiting_link"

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
                orig_apply = funpay_sync.apply_funpay_status_update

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
                with mock.patch.object(funpay_sync, "apply_funpay_status_update", side_effect=observed_apply):
                    def run_sync(fn, arg):
                        try:
                            fn(cardinal, arg)
                        except Exception as exc:
                            errors.append(exc)

                    t1 = threading.Thread(
                        target=run_sync,
                        args=(
                            funpay_sync.sync_funpay_status_from_order_event,
                            _OrderStatusChangedEvent(SimpleNamespace(id="FPLOCK01", status=_OrderStatuses.CLOSED)),
                        ),
                    )
                    t2 = threading.Thread(
                        target=run_sync,
                        args=(
                            funpay_sync.sync_funpay_status_from_event,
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

                assert errors == []
                assert max_active == 1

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
                assert len(sent_texts) == 1
                assert "stored_buyer" in sent_texts[0]

    def test_resolve_event_shard_key_unifies_order_and_message_events_for_same_buyer(self):
        order_evt = _NewOrderEvent(SimpleNamespace(id="12345", buyer_username="alex_smith", chat_id=None))
        msg_evt = _NewMessageEvent(SimpleNamespace(author="alex_smith", author_id=77, chat_id=999))

        key_order = funpay_events._resolve_event_shard_key(order_evt)
        key_msg = funpay_events._resolve_event_shard_key(msg_evt)
        assert key_order == "user:alex_smith"
        assert key_msg == "user:alex_smith"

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

        from src.core import funpay_order_intake

        with (
            mock.patch.object(
                funpay_order_intake,
                "resolve_lot_by_description",
                return_value={"ok": True, "lot_number": 1, "service_number": 1, "service_id": 10, "multiplier": 1, "min_count": 10},
            ),
            mock.patch.object(funpay_order_intake, "load_config", return_value={}),
            mock.patch.object(funpay_order_intake, "resolve_buyer_chat_target", side_effect=mock_resolve_target),
            mock.patch.object(rt, "get_order_lock", return_value=MockOrderLock()),
            mock.patch.object(funpay_order_intake, "_persist_and_notify_matched_order"),
        ):
            funpay_events._handle_new_order_event(fake_cardinal, fake_event)

        assert call_order == ["resolve_target"]
        assert lock_held_during_resolve == [False]

    def test_system_message_without_chat_id_shards_by_order_id(self):
        sys_msg = _NewMessageEvent(
            SimpleNamespace(author="FunPay", author_id=0, chat_id=None, text="Покупатель вернул деньги по заказу #AB12CD34.")
        )
        assert funpay_events._resolve_event_shard_key(sys_msg) == "order:AB12CD34"

    def test_new_order_intake_strips_hash_and_skips_refunded_full_order(self):
        from src.core import funpay_order_intake

        refunded_full = SimpleNamespace(status="REFUNDED", chat_id=919, buyer_id=42, buyer_username="buyer")
        cardinal = SimpleNamespace(
            account=SimpleNamespace(get_order=mock.MagicMock(return_value=refunded_full)),
            send_message=mock.MagicMock(),
        )
        order_obj = SimpleNamespace(
            id="#FP-REF-FULL",
            description="AutoSMM Lot",
            price=100.0,
            amount=1,
            buyer_id=None,
            buyer_username="",
            chat_id=None,
            status="PAID",
        )
        with (
            mock.patch.object(
                funpay_order_intake,
                "resolve_lot_by_description",
                return_value={"ok": True, "service_id": 10, "real_amount": 100, "service_number": 1, "lot_key": "l1"},
            ),
            mock.patch.object(funpay_order_intake, "load_config", return_value={}),
            mock.patch.object(funpay_order_intake, "_persist_and_notify_matched_order") as persist_mock,
        ):
            funpay_events._handle_new_order_event(cardinal, _NewOrderEvent(order_obj))
        cardinal.account.get_order.assert_called_once_with("#FP-REF-FULL")
        persist_mock.assert_not_called()
        cardinal.send_message.assert_not_called()

        # Leading '#' is stripped when persisting matched order
        with (
            mock.patch.object(funpay_order_intake, "get_order_data", return_value=None) as get_mock,
            mock.patch.object(funpay_order_intake, "upsert_buyer_flow_order_record", return_value=False) as upsert_mock,
        ):
            funpay_order_intake._persist_and_notify_matched_order(
                cardinal, {}, order_obj, 919, 42, "buyer", {"service_id": 10, "real_amount": 100, "service_number": 1}
            )
        get_mock.assert_called_once_with("FP-REF-FULL")
        assert upsert_mock.call_args.kwargs["order_id_funpay"] == "FP-REF-FULL"

