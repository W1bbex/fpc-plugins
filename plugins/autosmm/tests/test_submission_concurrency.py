from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from src import runtime
from src.core import buyer_commands, buyer_flow, engine, panel_submission, panel_submission_outcomes
from src.storage import storage


def _other_thread_can_lock():
    lock = runtime.get_order_lock("RACE")
    if not lock.acquire(blocking=False):
        return False
    lock.release()
    return True


@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize("result", ["success", "timeout", "insufficient_funds"])
def test_refund_during_panel_call(monkeypatch, confirm, result):
    link = "https://t.me/channel"
    cfg = {"confirm_link": confirm, "fallback_enabled": True, "services": {}}
    state = engine.BUYER_STATE_WAITING_CONFIRM if confirm else engine.BUYER_STATE_WAITING_LINK
    storage.save_orders_data(
        [
            {
                "order_id": "RACE",
                "chat_id": 777,
                "buyer_id": 42,
                "service_id": 55,
                "quantity": 100,
                "summa": 50,
                "service_number": 1,
                "buyer_flow_state": state,
                "funpay_status": "open",
                "saved_link": link if confirm else None,
            }
        ]
    )
    for mod in (buyer_flow, panel_submission, panel_submission_outcomes):
        monkeypatch.setattr(mod, "load_config", lambda: cfg)
        monkeypatch.setattr(mod, "send_buyer_message", Mock())
    for mod in (buyer_flow, panel_submission):
        monkeypatch.setattr(mod, "apply_refund_gate", lambda *a, **k: False)
    monkeypatch.setattr(panel_submission, "get_panel_balance_for_risk_check", lambda *_: {})
    monkeypatch.setattr(panel_submission, "get_lot_fallback_targets", lambda *a, **k: (66, 2))
    refund = Mock()
    monkeypatch.setattr(panel_submission_outcomes, "refund_order", refund)
    monkeypatch.setattr(panel_submission_outcomes, "schedule_single_panel_balance_refresh", Mock())
    cancel = Mock()
    monkeypatch.setattr(panel_submission_outcomes, "attempt_panel_cancel_after_funpay_refund", cancel)
    notify = Mock()
    monkeypatch.setattr(panel_submission_outcomes, "_notify_created_order_side_effects", notify)
    calls = []

    def send(**kwargs):
        calls.append(kwargs)
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(_other_thread_can_lock).result(timeout=2)
        storage.update_order_fields("RACE", buyer_flow_state=engine.BUYER_STATE_REFUNDED, funpay_status="refunded")
        return result == "success", 123 if result == "success" else None, {"error": result}

    monkeypatch.setattr(panel_submission, "send_order_to_service", send)
    handler = buyer_flow._handle_waiting_confirm_message if confirm else buyer_flow._handle_waiting_link_message
    assert handler(Mock(), storage.get_order_data("RACE"), "+" if confirm else link, 42, 777)
    row = storage.get_order_data("RACE")
    assert len(calls) == 1
    assert row["buyer_flow_state"] == engine.BUYER_STATE_REFUNDED and row["funpay_status"] == "refunded"
    if result == "success":
        assert row["panel_order_id"] == 123
        cancel.assert_called_once()
    else:
        cancel.assert_not_called()
    notify.assert_not_called()
    refund.assert_not_called()


def test_buyer_refund_claim_blocks_panel_without_holding_lock(monkeypatch):
    record = {
        "order_id": "RACE",
        "chat_id": 777,
        "buyer_id": 42,
        "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK,
        "funpay_status": "open",
    }
    storage.save_orders_data([record])
    monkeypatch.setattr(buyer_commands, "_resolve_buyer_order_for_action", lambda *a, **k: record)
    monkeypatch.setattr(buyer_commands, "load_config", lambda: {"allow_buyer_cancel_before_panel_order": True})
    monkeypatch.setattr(
        buyer_commands, "fetch_funpay_status_via_cardinal", lambda *a: {"ok": True, "funpay_status": "open"}
    )
    monkeypatch.setattr(buyer_commands, "send_buyer_message", Mock())
    observations = []

    def refund(order_id):
        with ThreadPoolExecutor(1) as pool:
            observations.append(pool.submit(_other_thread_can_lock).result(timeout=2))
        claimed, _, _ = storage.claim_order_for_panel_submission(
            order_id, saved_link="https://t.me/channel", service_number=1
        )
        observations.append(claimed)

    cardinal = Mock()
    cardinal.account.refund.side_effect = refund
    assert buyer_commands.handle_buyer_cancel_command(cardinal, "!отмена", 42, 777)
    assert observations == [True, False]
    assert storage.get_order_data("RACE")["buyer_flow_state"] == engine.BUYER_STATE_REFUNDED


@pytest.mark.parametrize("replacement", [None, "https://t.me/other"])
@pytest.mark.parametrize("phase", ["buyer", "panel"])
def test_confirmation_cannot_submit_replaced_link(monkeypatch, replacement, phase):
    link = "https://t.me/original"
    record = {
        "order_id": "RACE",
        "chat_id": 777,
        "buyer_id": 42,
        "service_id": 55,
        "quantity": 100,
        "summa": 50,
        "service_number": 1,
        "saved_link": link,
        "buyer_flow_state": engine.BUYER_STATE_WAITING_CONFIRM,
        "funpay_status": "open",
    }
    storage.save_orders_data([record])

    def replace_link(*args, **kwargs):
        storage.update_order_fields("RACE", saved_link=replacement)
        return False

    def allow(*args, **kwargs):
        return False

    monkeypatch.setattr(buyer_flow, "apply_refund_gate", replace_link if phase == "buyer" else allow)
    monkeypatch.setattr(panel_submission, "apply_refund_gate", replace_link if phase == "panel" else allow)
    monkeypatch.setattr(panel_submission, "get_panel_balance_for_risk_check", lambda *_: {})
    monkeypatch.setattr(panel_submission, "load_config", dict)
    send = Mock(side_effect=AssertionError("unexpected submission"))
    monkeypatch.setattr(panel_submission, "send_order_to_service", send)
    assert buyer_flow._handle_waiting_confirm_message(Mock(), record, "+", 42, 777)
    send.assert_not_called()
    order = storage.get_order_data("RACE")
    assert order.get("saved_link") == replacement
    assert not order.get("panel_add_submitted")


def test_submission_aborts_when_primary_panel_uid_replaced(monkeypatch):
    record = {
        "order_id": "UID-SWAP",
        "chat_id": 777,
        "buyer_id": 42,
        "service_id": 55,
        "quantity": 100,
        "summa": 50,
        "service_number": 1,
        "saved_link": "https://t.me/target",
        "buyer_flow_state": engine.BUYER_STATE_WAITING_LINK,
        "funpay_status": "open",
    }
    storage.save_orders_data([record])
    initial_cfg = {
        "services": {"1": {"panel_uid": "uid-old", "api_url": "https://old.example/api", "api_key": "KEY123456"}},
        "lot_mapping": {},
    }
    replaced_cfg = {
        "services": {"1": {"panel_uid": "uid-new", "api_url": "https://new.example/api", "api_key": "KEY654321"}},
        "lot_mapping": {},
    }
    configs = iter([initial_cfg, replaced_cfg])
    monkeypatch.setattr(panel_submission, "load_config", lambda: next(configs, replaced_cfg))
    monkeypatch.setattr(panel_submission, "apply_refund_gate", lambda *a, **kw: False)
    send = Mock(side_effect=AssertionError("must not submit to replaced panel"))
    blocked = Mock()
    monkeypatch.setattr(panel_submission, "send_order_to_service", send)
    monkeypatch.setattr(panel_submission, "block_fallback_and_refund", blocked)

    panel_submission.process_link_without_confirmation(
        Mock(),
        {
            "order_id_funpay": "UID-SWAP",
            "chat_id": 777,
            "buyer_id": 42,
            "service_id": 55,
            "service_number": 1,
            "real_amount": 100,
            "price": 50.0,
            "link": "https://t.me/target",
        },
    )
    send.assert_not_called()
    blocked.assert_called_once()


def test_fallback_submission_aborts_when_fallback_panel_uid_replaced(monkeypatch):
    cfg = {
        "services": {
            "1": {"panel_uid": "uid-primary", "api_url": "https://p1.example/api", "api_key": "KEY123456"},
            "2": {"panel_uid": "uid-fb-old", "api_url": "https://p2.example/api", "api_key": "KEY222222"},
        },
        "lot_mapping": {},
    }
    replaced_cfg = {
        "services": {
            "1": {"panel_uid": "uid-primary", "api_url": "https://p1.example/api", "api_key": "KEY123456"},
            "2": {"panel_uid": "uid-fb-new", "api_url": "https://p3.example/api", "api_key": "KEY333333"},
        },
        "lot_mapping": {},
    }
    monkeypatch.setattr(panel_submission, "load_config", lambda: replaced_cfg)
    send = Mock(side_effect=AssertionError("must not submit to replaced fallback panel"))
    rejected = Mock()
    blocked = Mock()
    monkeypatch.setattr(panel_submission, "send_order_to_service", send)
    monkeypatch.setattr(panel_submission, "mark_fallback_rejected_state", rejected)
    monkeypatch.setattr(panel_submission, "block_fallback_and_refund", blocked)

    panel_submission._execute_fallback_order_submission(
        c=Mock(),
        cfg=cfg,
        buyer_chat_id=777,
        order_id_funpay="UID-FB",
        panel_link="https://t.me/target",
        link_="https://t.me/target",
        real_amount=100,
        service_number=1,
        fallback_service_id=88,
        fallback_service_number=2,
        primary_error="service_inactive",
        primary_detail="disabled",
        lot_price=50.0,
    )
    send.assert_not_called()
    rejected.assert_called_once()
    blocked.assert_called_once()


def test_persist_created_order_does_not_write_lot_price_as_chistota():
    from src.core import panel_submission_store

    panel_submission_store.persist_created_order_records(
        buyer_chat_id=777,
        order_id_funpay="FP-GROSS-CHK",
        panel_order_id=12345,
        link_="https://t.me/test",
        real_amount=100,
        service_number=1,
        lot_price=250.0,
        fallback_used=False,
        fallback_reason=None,
    )
    saved = storage.get_order_data("FP-GROSS-CHK")
    assert saved is not None
    assert saved["summa"] == 250.0
    assert saved["chistota"] == 0.0
