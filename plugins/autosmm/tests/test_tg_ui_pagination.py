import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import models
from src import runtime as rt
from src.core import (
    buyer_commands,
    links,
    panel_api,
    panel_balances,
    panel_submission_outcomes,
    refunds,
)
from src.models import OrderRecord
from src.services import analytics as analytics_svc
from src.services import currency
from src.storage import db, db_orders, maintenance, storage
from src.tg import (
    analytics as tg_analytics,
)
from src.tg import (
    common as tg_common,
)
from src.tg import (
    lots as tg_lots,
)
from src.tg import (
    settings as tg_settings,
)
from src.tg import (
    templates as tg_templates,
)
from src.tg import (
    websites as tg_websites,
)


def _make_fake_bot():
    calls = {"messages": [], "edits": [], "answers": []}
    next_id = [100]

    def send_message(chat_id, text, **kwargs):
        next_id[0] += 1
        calls["messages"].append((chat_id, text, kwargs))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=next_id[0], text=text)

    def edit_message_text(text, chat_id, message_id, **kwargs):
        calls["edits"].append((chat_id, message_id, text, kwargs))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=message_id, text=text)

    def answer_callback_query(call_id, text=None, **kwargs):
        calls["answers"].append((call_id, text))

    fake_bot = SimpleNamespace(
        send_message=send_message,
        edit_message_text=edit_message_text,
        answer_callback_query=answer_callback_query,
        clear_step_handler_by_chat_id=lambda cid: None,
        register_next_step_handler=lambda *a, **kw: None,
    )
    return fake_bot, calls



class PaginationAndUiFixesTests:
    def setup_method(self):
        rt.clear_memory_contexts()

    def teardown_method(self):
        rt.clear_memory_contexts()

    def test_allowed_websites_pagination_limits_buttons_and_preserves_page_on_back(self):
        fake_bot, calls = _make_fake_bot()
        domains = [f"site{idx}.example" for idx in range(45)]
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            with mock.patch.object(tg_websites, "load_valid_links", return_value=list(domains)):
                call_list = SimpleNamespace(
                    id="cb1",
                    data="asmm:show_allowed_websites_list",
                    message=SimpleNamespace(chat=SimpleNamespace(id=300), message_id=50),
                )
                tg_settings.show_allowed_websites_list(call_list)
                assert rt.UI.website_page_context[300] == 0
                _, _, text0, kwargs0 = calls["edits"][-1]
                kb0 = kwargs0["reply_markup"]
                callbacks0 = [btn.callback_data for row in kb0.keyboard for btn in row]
                assert "стр. 1/6" in text0
                assert "asmm:sites_page_1" in callbacks0
                assert "asmm:sites_page_-1" not in callbacks0
                assert len(callbacks0) <= 30

                call_page1 = SimpleNamespace(
                    id="cb2",
                    data="asmm:sites_page_1",
                    message=SimpleNamespace(chat=SimpleNamespace(id=300), message_id=50),
                )
                tg_settings.allowed_websites_page_callback(call_page1)
                assert rt.UI.website_page_context[300] == 1
                _, _, text1, kwargs1 = calls["edits"][-1]
                kb1 = kwargs1["reply_markup"]
                callbacks1 = [btn.callback_data for row in kb1.keyboard for btn in row]
                assert "стр. 2/6" in text1
                assert "asmm:sites_page_0" in callbacks1
                assert "asmm:sites_page_2" in callbacks1

                call_del = SimpleNamespace(
                    id="cb3",
                    data="asmm:delete_website_site25.example",
                    message=SimpleNamespace(chat=SimpleNamespace(id=300), message_id=50),
                )
                with mock.patch.object(tg_websites, "is_delete_confirm_grace_active", return_value=False):
                    tg_settings.remove_website_prompt(call_del)
                kb_del = calls["edits"][-1][3]["reply_markup"]
                del_callbacks = [btn.callback_data for row in kb_del.keyboard for btn in row]
                assert "asmm:sites_page_1" in del_callbacks
        finally:
            rt.STATE.bot = orig_bot

    def test_search_results_pagination_and_stale_context_pruning(self):
        fake_bot, calls = _make_fake_bot()
        lot_map = {
            f"lot_{idx}": {"name": f"Promo Lot {idx}", "service_id": 100 + idx, "quantity": 50, "service_number": 1}
            for idx in range(25)
        }
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            with mock.patch.object(tg_lots, "load_config", return_value={"lot_mapping": lot_map}):
                tg_lots._render_search_results(400, "promo", message_id=77, page=0)
                ctx = rt.UI.search_result_context[400]
                assert ctx["page"] == 0
                assert isinstance(ctx["created_ts"], float)
                kb0 = calls["edits"][-1][3]["reply_markup"]
                cbs0 = [btn.callback_data for row in kb0.keyboard for btn in row]
                assert "asmm:search_page_1" in cbs0
                assert len(cbs0) <= 15

                call_page1 = SimpleNamespace(
                    id="cbs1",
                    data="asmm:search_page_1",
                    message=SimpleNamespace(chat=SimpleNamespace(id=400), message_id=77),
                )
                tg_lots.search_page_navigation(call_page1)
                assert rt.UI.search_result_context[400]["page"] == 1
                tg_lots.search_results_back(call_page1)
                assert rt.UI.search_result_context[400]["page"] == 1
                assert "стр. 2/3" in calls["edits"][-1][2]

            analytics_svc._set_analytics_view_mode(400, 77, "more")
            assert analytics_svc._get_analytics_view_mode(400, 77) == "more"
            rt.UI.search_result_context[400]["created_ts"] = time.time() - 7200
            rt.UI.analytics_view_modes[(400, 77)]["created_ts"] = time.time() - 7200
            removed = rt.prune_stale_contexts(max_ui_age_seconds=3600)
            assert removed >= 2
            assert 400 not in rt.UI.search_result_context
            assert (400, 77) not in rt.UI.analytics_view_modes
        finally:
            rt.STATE.bot = orig_bot

    def test_analytics_2x2_grid_and_template_edit_back_returns_to_template(self):
        kb = tg_analytics.build_analytics_keyboard("24h", "main")
        assert len(kb.keyboard[0]) == 2
        assert len(kb.keyboard[1]) == 2

        fake_bot, calls = _make_fake_bot()
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            call = SimpleNamespace(
                id="cbt",
                data="asmm:template_edit_after_payment",
                from_user=SimpleNamespace(id=42),
                message=SimpleNamespace(chat=SimpleNamespace(id=555), message_id=66),
            )
            with mock.patch.object(tg_templates, "load_config", return_value={"messages": {"after_payment": "hi"}}):
                tg_templates.template_edit_callback(call)
            state = tg_common.get_ui_input_state(555)
            assert state["back_target"] == "asmm:template_view_after_payment"

            back_call = SimpleNamespace(
                id="cbb",
                data="asmm:ui_input_back",
                from_user=SimpleNamespace(id=42),
                message=SimpleNamespace(chat=SimpleNamespace(id=555), message_id=66),
            )
            with mock.patch.object(tg_templates, "load_config", return_value={"messages": {"after_payment": "hi"}}):
                tg_common.ui_input_back_callback(back_call)
            assert "после оплаты" in calls["edits"][-1][2]
        finally:
            rt.STATE.bot = orig_bot


class RegressionContractsTests:
    def test_claim_panel_refund_cancel_is_atomic_and_auto_refunds_defaults_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_db = rt.PATHS.db_path
            try:
                rt.PATHS.db_path = str(db_path)
                db.init_db(str(db_path))
                storage.upsert_order_data(
                    111,
                    "FP-RACE-CANCEL",
                    9001,
                    "pending",
                    50.0,
                    "https://t.me/test",
                    100,
                    1,
                    funpay_status="refunded",
                )
                cancel_requests = []
                barrier = threading.Barrier(2)

                def fake_api_json(api_url, params, timeout=10):
                    cancel_requests.append(params.get("orders"))
                    return None, {"cancel": [{"order": 9001, "cancel": 1}]}, "", False

                cfg = {
                    "try_panel_cancel_after_funpay_refund": True,
                    "services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "REALKEY123"}},
                }

                def worker():
                    rec = db_orders.get_order("FP-RACE-CANCEL")
                    barrier.wait()
                    refunds.attempt_panel_cancel_after_funpay_refund(rec, source="test_race")

                with (
                    mock.patch.object(refunds, "load_config", return_value=cfg),
                    mock.patch.object(refunds, "panel_api_json", side_effect=fake_api_json),
                ):
                    t1 = threading.Thread(target=worker)
                    t2 = threading.Thread(target=worker)
                    t1.start()
                    t2.start()
                    t1.join(timeout=3.0)
                    t2.join(timeout=3.0)

                assert cancel_requests == ["9001"]

                cardinal = SimpleNamespace(account=SimpleNamespace(refund=mock.MagicMock()))
                with (
                    mock.patch.object(refunds, "load_config", return_value={}),
                    mock.patch.object(refunds, "get_order_data", return_value={"order_id": "FP-DEF"}),
                    mock.patch.object(refunds, "send_admin_order_alert"),
                ):
                    refunds.refund_order(cardinal, "FP-DEF", 111, "reason")
                cardinal.account.refund.assert_not_called()
            finally:
                rt.PATHS.db_path = orig_db

    def test_balance_risk_check_rejects_none_and_transport_alert_is_nonblocking(self):
        cfg = {"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "REALKEY123"}}}
        with (
            mock.patch.object(panel_api, "load_config", return_value=cfg),
            mock.patch.object(
                panel_api,
                "panel_api_json",
                side_effect=[
                    (None, {"balance": None, "currency": "RUB"}, "", False),
                    (None, {"balance": "   ", "currency": "RUB"}, "", False),
                ],
            ),
        ):
            res_none = panel_api.get_panel_balance_for_risk_check(1)
            res_empty = panel_api.get_panel_balance_for_risk_check(1)
        assert not res_none["ok"]
        assert not res_empty["ok"]

        gate = threading.Event()
        buyer_sent = []
        alerts_sent = []
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_db = rt.PATHS.db_path
            try:
                rt.PATHS.db_path = str(db_path)
                db.init_db(str(db_path))

                def delayed_risk(_svc_num):
                    gate.wait(timeout=2.0)
                    return {"ok": True, "balance": 10.0, "currency": "RUB"}

                with (
                    mock.patch.object(panel_submission_outcomes, "_TRANSPORT_RISK_DELAY_SECONDS", 0.0),
                    mock.patch.object(panel_submission_outcomes, "get_panel_balance_for_risk_check", side_effect=delayed_risk),
                    mock.patch.object(panel_submission_outcomes, "send_buyer_message", side_effect=lambda *a: buyer_sent.append(a)),
                    mock.patch.object(panel_submission_outcomes, "send_transport_error_after_add_alert", side_effect=lambda **kw: alerts_sent.append(kw)),
                ):
                    worker = panel_submission_outcomes.handle_transport_error_after_add(
                        SimpleNamespace(),
                        "FP-NONBLOCK",
                        888,
                        1,
                        55,
                        100,
                        "https://t.me/test",
                        "timeout",
                        "timed out",
                        wait_before_balance_check=True,
                    )
                    # DB state and buyer message must already be persisted while background check is waiting.
                    stored = db_orders.get_order("FP-NONBLOCK")
                    assert stored is not None
                    assert stored["panel_status"] == "manual_check"
                    assert len(buyer_sent) == 1
                    assert len(alerts_sent) == 0
                    gate.set()
                    assert worker is not None
                    worker.join(timeout=2.0)
                    assert len(alerts_sent) == 1
            finally:
                gate.set()
                rt.PATHS.db_path = orig_db

    def test_order_record_defaults_progress_columns_links_64_fx_zero_and_single_get_order(self):
        rec = OrderRecord.from_dict(
            {
                "order_id": "FP-MOD",
                "summa": None,
                "order_price": 75.5,
                "chistota": None,
                "service_number": "",
            }
        )
        assert rec.summa == 75.5
        assert rec.chistota == 75.5
        assert rec.service_number == 1

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_db = rt.PATHS.db_path
            try:
                rt.PATHS.db_path = str(db_path)
                storage.upsert_order_data(1, "FP-ZERO-PROG", None, "pending", 10.0, "https://t.me/a", 50, 1)
                row = db_orders.get_order("FP-ZERO-PROG")
                expected_progress = {
                    "total_quantity": 50,
                    "done_quantity": 0,
                    "left_quantity": 50,
                    "progress_percent": 0,
                }
                for key, expected_val in expected_progress.items():
                    assert key in row
                    assert row[key] == expected_val
            finally:
                rt.PATHS.db_path = orig_db

        long_user = "a" * 55
        assert links.extract_buyer_target(long_user) == long_user

        with mock.patch.object(currency, "get_rate_to_rub", return_value=None) as rate_mock:
            rub, fx = currency.convert_to_rub(0.0, "USD", allow_network=True, config_loader=lambda: {})
        assert rub == 0.0
        assert fx is None
        assert not rate_mock.call_args.kwargs["allow_network"]

        get_order_calls = []
        order_obj = SimpleNamespace(status="PAID")

        def fake_get_order(oid):
            get_order_calls.append(oid)
            return order_obj

        refund_calls = []
        cardinal = SimpleNamespace(
            account=SimpleNamespace(
                get_order=fake_get_order,
                refund=lambda oid: refund_calls.append(oid),
                send_message=lambda *a, **kw: None,
            )
        )
        record = {"order_id": "FP-ONE-GET", "buyer_id": 7, "chat_id": 9, "funpay_status": "open"}
        storage.save_orders_data([record])
        with (
            mock.patch.object(buyer_commands, "_resolve_buyer_order_for_action", return_value=record),
            mock.patch.object(buyer_commands, "load_config", return_value={"allow_buyer_cancel_before_panel_order": True}),
            mock.patch.object(buyer_commands, "send_buyer_message"),
            mock.patch.object(buyer_commands, "transition_waiting_state"),
        ):
            buyer_commands.handle_buyer_cancel_command(cardinal, "!отмена", 7, 9)
        assert len(get_order_calls) == 1
        assert refund_calls == ["FP-ONE-GET"]
        assert storage.get_order_data("FP-ONE-GET")["funpay_status"] == "refunded"

    def test_panel_url_validation_credentials_force_refresh_and_wipe_cache(self):
        record_dict = OrderRecord(order_id="FP-TODICT", summa=12.5).to_dict()
        assert record_dict["order_id"] == "FP-TODICT"
        assert record_dict["summa"] == 12.5

        for bad_url in (
            "https://user:pass@panel.example/api/v2",
            "ftp://panel.example/api/v2",
            "https://panel.example:99999/api/v2",
        ):
            with pytest.raises(ValueError):
                models.normalize_api_url(bad_url)

        assert models.normalize_api_url("https://panel.example/api/v2") == "https://panel.example/api/v2"
        assert panel_balances.has_valid_service_credentials(
                1,
                {"api_url": "http://127.0.0.1/api/v2", "api_key": "REALKEY123456"},
            )

        with rt.UI.panel_balance_cache_lock:
            rt.UI.panel_balance_cache["services"]["1"] = {"status": "ok", "balance": 10.0}
            gen_before = int(rt.UI.panel_balance_cache.get("generation") or 0)
        maintenance.wipe_all_autosmm_data()
        with rt.UI.panel_balance_cache_lock:
            assert rt.UI.panel_balance_cache["services"] == {}
            assert rt.UI.panel_balance_cache["timestamp"] == 0.0
            assert int(rt.UI.panel_balance_cache["generation"]) > gen_before

        fake_cfg = {"services": {"2": {"api_url": "https://p2.example/api/v2", "api_key": "REALKEY123456"}}}
        captured_targets = []
        with rt.UI.panel_balance_cache_lock:
            inflight = panel_balances._cache_inflight_dict_locked()
            inflight["all"] = {"started_at": time.time(), "callbacks": []}
        try:
            with (
                mock.patch.object(
                    panel_balances,
                    "refresh_panel_balances_sync",
                    side_effect=lambda *a, **kw: captured_targets.append(kw.get("service_number")) or (True, "ok"),
                ),
                mock.patch.object(
                    panel_balances.threading,
                    "Thread",
                    side_effect=lambda target, name=None, daemon=True: SimpleNamespace(start=target),
                ),
            ):
                scheduled = panel_balances.schedule_panel_balances_refresh(
                    cfg=fake_cfg,
                    force=True,
                    service_number=2,
                )
        finally:
            with rt.UI.panel_balance_cache_lock:
                panel_balances._cache_inflight_dict_locked().pop("all", None)
        assert scheduled
        assert captured_targets == [2]

    def test_delayed_risk_alert_wakes_immediately_on_stop_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            orig_db = rt.PATHS.db_path
            rt.STATE.stop_event.clear()
            try:
                rt.PATHS.db_path = str(db_path)
                alerts_sent = []
                started_at = time.monotonic()
                with (
                    mock.patch.object(panel_submission_outcomes, "_TRANSPORT_RISK_DELAY_SECONDS", 5.0),
                    mock.patch.object(panel_submission_outcomes, "get_panel_balance_for_risk_check") as bal_mock,
                    mock.patch.object(
                        panel_submission_outcomes,
                        "send_transport_error_after_add_alert",
                        side_effect=lambda **kw: alerts_sent.append(kw),
                    ),
                ):
                    worker = panel_submission_outcomes.handle_transport_error_after_add(
                        SimpleNamespace(),
                        "FP-STOP-RISK",
                        101,
                        1,
                        1,
                        100,
                        "https://t.me/test",
                        "timeout",
                        "timed out",
                        wait_before_balance_check=True,
                    )
                    assert worker is not None
                    rt.STATE.stop_event.set()
                    worker.join(timeout=1.5)
                    elapsed = time.monotonic() - started_at
                    assert not worker.is_alive()
                    assert elapsed < 1.5
                    bal_mock.assert_not_called()
                    assert len(alerts_sent) == 1
                    assert alerts_sent[0]["balance_after"] is None
            finally:
                rt.STATE.stop_event.clear()
                rt.PATHS.db_path = orig_db

    def test_inflight_balance_worker_does_not_pop_newer_worker_entry(self):
        cfg = {"services": {"1": {"name": "P1", "api_url": "https://p1.example/api/v2", "api_key": "valid-key-123"}}}
        entered_first = threading.Event()
        release_first = threading.Event()
        hold_new = threading.Event()
        release_new = threading.Event()
        call_count = 0

        def controlled_api(api_url, payload, timeout=6):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                entered_first.set()
                release_first.wait(timeout=3)
            else:
                hold_new.set()
                release_new.wait(timeout=3)
            return SimpleNamespace(status_code=200), {"balance": "30.0", "currency": "RUB"}, "", False

        orig_cache = {k: (dict(v) if isinstance(v, dict) else v) for k, v in rt.UI.panel_balance_cache.items()}
        try:
            panel_balances.invalidate_panel_balance_cache()
            done1 = threading.Event()
            started1 = panel_balances.schedule_panel_balances_refresh(
                cfg, force=True, api_json_fn=controlled_api, on_complete=lambda *_: done1.set()
            )
            assert started1
            assert entered_first.wait(timeout=2)

            panel_balances.invalidate_panel_balance_cache()
            done2 = threading.Event()
            started2 = panel_balances.schedule_panel_balances_refresh(
                cfg, force=True, api_json_fn=controlled_api, on_complete=lambda *_: done2.set()
            )
            assert started2
            assert hold_new.wait(timeout=2)

            release_first.set()
            assert done1.wait(timeout=2)
            with rt.UI.panel_balance_cache_lock:
                assert "all" in (rt.UI.panel_balance_cache.get("inflight") or {})

            release_new.set()
            assert done2.wait(timeout=2)
        finally:
            rt.UI.panel_balance_cache.clear()
            rt.UI.panel_balance_cache.update(orig_cache)

    def test_panel_balance_fetch_masks_api_key_on_get_fallback_error(self):
        import requests

        raw_key = "SECRET_SUPER_KEY_99999"
        cfg = {
            "api_url": "https://api.panel.example/v2",
            "api_key": raw_key,
        }
        leaked_msg = f"Connection error to https://api.panel.example/v2?key={raw_key}"
        logged_warnings = []
        fake_logger = SimpleNamespace(
            warning=lambda msg: logged_warnings.append(str(msg)),
            debug=lambda msg: None,
            error=lambda msg: None,
            info=lambda msg: None,
        )
        orig_logger = rt.logger
        try:
            rt.logger = fake_logger
            with mock.patch(
                "src.core.panel_balances.panel_api_json",
                side_effect=requests.RequestException(leaked_msg),
            ):
                res = panel_balances.fetch_service_balance_payload(1, cfg, timeout=2)
                assert not res["ok"]
                assert logged_warnings
                for log in logged_warnings:
                    assert raw_key not in log
                    assert "***" in log
        finally:
            rt.logger = orig_logger

    def test_tg_templates_length_cap_truncates_escaped_pre_body(self):
        raw_html = "<tag&attr>" * 1000
        body_esc, suffix = tg_templates._truncate_escaped_pre_body(
            raw_html,
            lambda b, w="": f"<b>Title</b>\n<pre>{b}</pre>{w}\n<b>Footer</b>",
        )
        full_msg = f"<b>Title</b>\n<pre>{body_esc}</pre>{suffix}\n<b>Footer</b>"
        assert len(full_msg) <= 4096
        assert "&lt;tag&amp;attr&gt;" in body_esc
        with mock.patch.object(tg_templates, "load_config", return_value={"messages": {"after_payment": raw_html}}):
            rendered_view = tg_templates._render_template_view_text("after_payment")
        assert len(rendered_view) <= 4096
        assert "&lt;tag&amp;attr&gt;" in rendered_view


