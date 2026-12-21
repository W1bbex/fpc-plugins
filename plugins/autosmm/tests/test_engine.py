import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.core import engine


class LotMatchingTests:
    def test_refund_state_overrides_active_panel_order(self):
        order = {"funpay_status": "refunded", "panel_order_id": 42, "buyer_flow_state": "waiting_link"}
        assert engine.get_buyer_flow_state(order) == "refunded"

    def test_panel_order_prevents_waiting_for_link(self):
        order = {"funpay_status": "open", "panel_order_id": 42}
        assert engine.get_buyer_flow_state(order) == "panel_created"

    def test_one_match_uses_order_quantity(self):
        mapping = {"lot_1": {"name": "Подписчики", "quantity": 100, "service_id": 7, "service_number": 1}}
        result = engine._engine_resolve_lot_by_description("Заказ: Подписчики", 2, mapping=mapping)
        assert result["ok"]
        assert result["real_amount"] == 200

    def test_ambiguous_matches_do_not_choose_a_lot(self):
        mapping = {"a": {"name": "Telegram"}, "b": {"name": "Telegram подписчики"}}
        result = engine._engine_resolve_lot_by_description("Telegram подписчики", 1, mapping=mapping)
        assert result["error"] == "ambiguous_match"

    def test_fallback_targets_follow_matched_lot_key_and_title(self):
        cfg = {
            "lot_mapping": {
                "lot_1": {
                    "name": "Telegram Boost",
                    "service_id": 55,
                    "service_number": 1,
                    "fallback_service_id": 101,
                    "fallback_service_number": 2,
                },
                "lot_2": {
                    "name": "Instagram Boost",
                    "service_id": 55,
                    "service_number": 1,
                    "fallback_service_id": 202,
                    "fallback_service_number": 3,
                },
            }
        }
        fb_id, fb_srv = engine.get_lot_fallback_targets(
            cfg, 55, 1, lot_key="lot_2", lot_title="Instagram Boost"
        )
        assert (fb_id, fb_srv) == (202, 3)

        reindexed_cfg = {
            "lot_mapping": {
                "lot_1": cfg["lot_mapping"]["lot_2"],
            }
        }
        fb_shifted = engine.get_lot_fallback_targets(
            reindexed_cfg, 55, 1, lot_key="lot_2", lot_title="Instagram Boost"
        )
        assert fb_shifted == (202, 3)

        missing_lot_fb = engine.get_lot_fallback_targets(
            cfg, 55, 1, lot_key="lot_deleted", lot_title="Deleted Lot"
        )
        assert missing_lot_fb == (None, None)

    def test_lot_match_result_to_dict_keeps_error_and_matches(self):
        from src import models

        res = models.LotMatchResult(ok=False)
        payload = res.to_dict()
        assert not payload["ok"]
        assert payload["error"] == "no_match"
        assert payload["matches"] == []


class EngineConcurrencyTests:
    def test_lot_matching_remains_safe_during_concurrent_mapping_reload(self):
        import threading

        from src import runtime as rt
        from src.core import engine
        from src.storage import storage

        original_mapping = dict(rt.STATE.lot_mapping)
        errors = []
        stop_event = threading.Event()
        valid_lot = {
            "funpay_name": "Telegram Channel Subscribers",
            "id_yslygi": 101,
            "api_name": "panel1",
        }

        def _mutator():
            try:
                for idx in range(250):
                    with storage.CONFIG_LOCK:
                        rt.STATE.lot_mapping.clear()
                        rt.STATE.lot_mapping[f"lot_{idx % 5 + 1}"] = dict(valid_lot)
            except Exception as exc:
                errors.append(exc)
            finally:
                stop_event.set()

        def _reader():
            try:
                while not stop_event.is_set():
                    matches = engine._find_lot_matches_by_description(
                        "Telegram Channel Subscribers"
                    )
                    assert isinstance(matches, list)
                    for lot_key, lot_data in matches:
                        assert isinstance(lot_key, str)
                        assert isinstance(lot_data, dict)
            except Exception as exc:
                errors.append(exc)

        try:
            with storage.CONFIG_LOCK:
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping["lot_1"] = dict(valid_lot)

            writers = [threading.Thread(target=_mutator)]
            readers = [threading.Thread(target=_reader) for _ in range(3)]
            for th in writers + readers:
                th.start()
            for th in writers + readers:
                th.join(timeout=5)
            assert errors == []
        finally:
            with storage.CONFIG_LOCK:
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(original_mapping)

    def test_fallback_block_spec_rejects_zero_or_invalid_target_ids(self):
        for bad_id, bad_srv in [(0, 2), (10, 0), (10, False), ("", 2)]:
            spec = engine.get_fallback_block_spec(
                primary_error="insufficient_funds",
                primary_detail="low balance",
                service_number=1,
                fallback_enabled=True,
                existing_order={},
                fallback_service_id=bad_id,
                fallback_service_number=bad_srv,
            )
            assert spec is not None
            status, _detail, _short, stop_retry = spec
            assert status == "fallback_not_configured"
            assert not stop_retry

    def test_engine_state_step_and_fallback_reason_mappings(self):
        assert engine.detect_fallback_reason("service_inactive") == "service_inactive"
        assert engine.detect_fallback_reason("validation_error") == "validation_error"
        assert engine.detect_fallback_reason("unsupported_action") == "unsupported_action"
        assert engine.detect_fallback_reason("timeout", probe_state="down") == "down"

        assert engine.state_from_step("await_confirm") == engine.BUYER_STATE_WAITING_CONFIRM
        assert engine.state_from_step("paused") == engine.BUYER_STATE_LINK_PAUSED
        assert engine.state_from_step("other") == engine.BUYER_STATE_WAITING_LINK
        assert engine.step_from_state(engine.BUYER_STATE_WAITING_CONFIRM) == "await_confirm"
        assert engine.step_from_state(engine.BUYER_STATE_LINK_PAUSED) == "paused"
        assert engine.step_from_state(engine.BUYER_STATE_WAITING_LINK) == "await_link"

        assert engine.get_buyer_flow_state(None) == engine.BUYER_STATE_WAITING_LINK
        assert engine.get_buyer_flow_state({"funpay_status": "refunded"}) == engine.BUYER_STATE_REFUNDED
        assert engine.get_buyer_flow_state({"id_zakaz": 5, "status": "completed"}) == engine.BUYER_STATE_COMPLETED
        assert engine.get_buyer_flow_state({"id_zakaz": 5, "status": "canceled"}) == engine.BUYER_STATE_FAILED
        assert engine.get_buyer_flow_state({"id_zakaz": 5, "status": "pending"}) == engine.BUYER_STATE_PANEL_CREATED
        assert engine.get_buyer_flow_state({"buyer_flow_state": engine.BUYER_STATE_LINK_PAUSED}) == engine.BUYER_STATE_LINK_PAUSED
        assert engine.get_buyer_flow_state({"step": "await_confirm"}) == engine.BUYER_STATE_WAITING_CONFIRM

