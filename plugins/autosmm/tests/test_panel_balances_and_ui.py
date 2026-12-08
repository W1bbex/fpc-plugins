import ast
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import models
from src import runtime as rt
from src.core import (
    buyer_commands,
    links,
    panel_api,
    panel_balances,
    panel_http,
    panel_submission_outcomes,
    refunds,
)
from src.models import OrderRecord
from src.services import analytics as analytics_svc
from src.services import currency
from src.storage import db, db_orders, storage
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
    panels as tg_panels,
)
from src.tg import (
    settings as tg_settings,
)
from src.tg import (
    templates as tg_templates,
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


class PanelBalancesCacheTests(unittest.TestCase):
    def setUp(self):
        rt.clear_memory_contexts()
        panel_balances.invalidate_panel_balance_cache()

    def tearDown(self):
        rt.clear_memory_contexts()
        panel_balances.invalidate_panel_balance_cache()

    def test_cached_card_omits_body_and_log_keeps_full_sanitized_response(self):
        api_key = "SECRET_API_KEY_FOR_DIAGNOSTICS"
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": api_key}}}
        payload = {
            "error": "user_inactive",
            "debug": f"response detail {api_key} {'x' * 1000} end of response",
            "access_token": "PANEL_RESPONSE_TOKEN",
        }
        response = SimpleNamespace(
            status_code=400,
            history=[SimpleNamespace(status_code=301)],
            text=json.dumps(payload, indent=2),
            json=lambda: payload,
        )
        with (
            mock.patch.object(panel_http.requests, "get", return_value=response),
            self.assertLogs("FPC.autosmm", level="DEBUG") as captured,
        ):
            panel_balances.refresh_panel_balances_sync(cfg)

        card, _keyboard = tg_panels.render_api_service_card(cfg, 1)
        self.assertIn("Баланс: недоступно", card)
        self.assertIn("Причина: панель отклонила ключ или аккаунт неактивен", card)
        self.assertIn("HTTP 301 → 400", card)
        log = "\n".join(captured.output)
        self.assertIn("user_inactive", log)
        self.assertIn("HTTP 301 → 400", log)
        self.assertNotIn(api_key, card + log)
        self.assertNotIn("PANEL_RESPONSE_TOKEN", card + log)
        self.assertNotIn("response detail", card)
        self.assertNotIn("end of response", card)
        warning = next(line for line in captured.output if line.startswith("WARNING:"))
        logged_body = ast.literal_eval(warning.split("body=", 1)[1])
        self.assertEqual(logged_body, response.text.replace(api_key, "***").replace("PANEL_RESPONSE_TOKEN", "***"))

    def test_balance_logs_post_error_body_before_get_fallback(self):
        api_key = "secret-with/&-symbols"
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": api_key}}}
        post_body = "<html>method refused: secret-with%2F%26-symbols</html>"
        post_response = SimpleNamespace(status_code=405, text=post_body, json=mock.Mock(side_effect=ValueError))
        get_response = SimpleNamespace(status_code=200, text='{"balance":"1.50"}', json=lambda: {"balance": "1.50"})

        with (
            mock.patch.object(panel_http.requests, "post", return_value=post_response),
            mock.patch.object(panel_http.requests, "get", return_value=get_response),
            self.assertLogs("FPC.autosmm", level="INFO") as captured,
        ):
            card, _keyboard = tg_panels.render_api_service_card(cfg, 1, use_cache_only=False)

        self.assertIn("Баланс: 1.50 ₽", card)
        log = "\n".join(captured.output)
        self.assertIn("HTTP 405", log)
        self.assertIn("<html>method refused: ***</html>", log)
        self.assertNotIn("secret-with%2F%26-symbols", log)

    def test_card_shows_invalid_credentials_without_contacting_panel(self):
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": "bad"}}}
        with mock.patch.object(panel_balances, "_panel_api_json") as request:
            card, _keyboard = tg_panels.render_api_service_card(cfg, 1)
        request.assert_not_called()
        self.assertIn("Причина: ключ API не прошёл проверку", card)

    def test_card_reports_balance_timeout_without_technical_details(self):
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": "valid-test-key"}}}
        timeout = panel_http.requests.exceptions.Timeout("private transport detail")
        with mock.patch.object(tg_panels, "_panel_api_json", side_effect=timeout):
            card, _keyboard = tg_panels.render_api_service_card(cfg, 1, use_cache_only=False)
        self.assertIn("Причина: панель не ответила вовремя", card)
        self.assertNotIn("private transport detail", card)

    def test_manual_card_refresh_waits_ten_seconds_for_the_panel(self):
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": "valid-test-key"}}}
        call = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=2))
        with (
            mock.patch.object(tg_panels, "load_config", return_value=cfg),
            mock.patch.object(tg_panels, "_safe_answer_callback"),
            mock.patch.object(tg_panels, "_clear_step_handler"),
            mock.patch.object(tg_panels, "_send_or_edit_plain", return_value=2),
            mock.patch.object(panel_balances, "schedule_panel_balances_refresh") as schedule,
        ):
            tg_panels.check_balance_func(call, 1)
        self.assertEqual(schedule.call_args.kwargs["timeout"], 10)
        self.assertTrue(schedule.call_args.kwargs["force"])

    def test_cached_menu_renders_without_network_and_respects_12h_ttl(self):
        cfg = {
            "services": {
                "1": {"name": "Panel 1", "api_url": "https://p1.example/api/v2", "api_key": "REALKEY12345"},
            },
            "lot_mapping": {},
        }
        with mock.patch.object(panel_balances, "_panel_api_json", side_effect=AssertionError("unexpected network I/O")):
            cached_text = panel_balances.get_cached_total_balance_text(cfg)
            api_text, _kb = tg_panels.render_api_menu(cfg, use_cache_only=True)
            card_text, _card_kb = tg_panels.render_api_service_card(cfg, 1, use_cache_only=True)

        self.assertEqual(cached_text, "недоступно")
        self.assertIn("Общий баланс: недоступно", api_text)
        self.assertIn("Баланс:", card_text)
        self.assertTrue(panel_balances.is_panel_balance_cache_stale(max_age_seconds=43200))

        poll_calls = []

        def fake_api_json(api_url, params, timeout=6):
            poll_calls.append((api_url, params, timeout))
            return None, {"balance": "250.50", "currency": "RUB"}, "", False

        updated, total_text = panel_balances.refresh_panel_balances_sync(
            cfg,
            force=False,
            max_age_seconds=43200,
            api_json_fn=fake_api_json,
        )
        self.assertTrue(updated)
        self.assertEqual(total_text, "250.50 ₽")
        self.assertEqual(len(poll_calls), 1)
        self.assertFalse(panel_balances.is_panel_balance_cache_stale(max_age_seconds=43200))

        # Subsequent call within 12h TTL skips network polling.
        updated_again, cached_again = panel_balances.refresh_panel_balances_sync(
            cfg,
            force=False,
            max_age_seconds=43200,
            api_json_fn=fake_api_json,
        )
        self.assertFalse(updated_again)
        self.assertEqual(cached_again, "250.50 ₽")
        self.assertEqual(len(poll_calls), 1)

        # Simulated cache timestamp older than 12 hours becomes stale and polls again.
        rt.UI.panel_balance_cache["timestamp"] = time.time() - 43205
        self.assertTrue(panel_balances.is_panel_balance_cache_stale(max_age_seconds=43200))
        updated_expired, _ = panel_balances.refresh_panel_balances_sync(
            cfg,
            force=False,
            max_age_seconds=43200,
            api_json_fn=fake_api_json,
        )
        self.assertTrue(updated_expired)
        self.assertEqual(len(poll_calls), 2)

    def test_inflight_dedup_and_screen_revision_prevents_stale_ui_overwrite(self):
        fake_bot, calls = _make_fake_bot()
        cfg = {
            "services": {
                "1": {"name": "Panel 1", "api_url": "https://p1.example/api/v2", "api_key": "REALKEY12345"},
            },
            "lot_mapping": {},
        }
        gate = threading.Event()
        done_first = threading.Event()
        done_second = threading.Event()
        api_calls = []

        def slow_api_json(api_url, params, timeout=3):
            api_calls.append(api_url)
            gate.wait(timeout=2.0)
            return None, {"balance": "777.00", "currency": "RUB"}, "", False

        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            rev1 = rt.bump_screen_revision(500, 10)
            self.assertEqual(rev1, 1)

            def on_screen_one(updated, _txt):
                tg_common._edit_screen_if_revision_matches(
                    500,
                    10,
                    rev1,
                    lambda: ("MAIN MENU SHOULD NOT OVERWRITE", tg_common._inline_kb(("Back", "x"))),
                )
                done_first.set()

            started_first = panel_balances.schedule_panel_balances_refresh(
                cfg,
                force=True,
                on_complete=on_screen_one,
                api_json_fn=slow_api_json,
            )
            self.assertTrue(started_first)

            # User clicks into another screen before the slow balance poll resolves.
            rev2 = rt.bump_screen_revision(500, 10)
            self.assertEqual(rev2, 2)

            def on_screen_two(updated, _txt):
                tg_common._edit_screen_if_revision_matches(
                    500,
                    10,
                    rev2,
                    lambda: tg_panels.render_api_menu(cfg, use_cache_only=True),
                    parse_mode=None,
                )
                done_second.set()

            started_second = panel_balances.schedule_panel_balances_refresh(
                cfg,
                force=True,
                on_complete=on_screen_two,
                api_json_fn=slow_api_json,
            )
            # Concurrent request reuses the in-flight batch without spawning a second HTTP call.
            self.assertFalse(started_second)

            gate.set()
            self.assertTrue(done_first.wait(timeout=2.0))
            self.assertTrue(done_second.wait(timeout=2.0))
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(len(calls["edits"]), 1)
            self.assertIn("777.00 ₽", calls["edits"][0][2])
            self.assertNotIn("MAIN MENU SHOULD NOT OVERWRITE", calls["edits"][0][2])
        finally:
            gate.set()
            rt.STATE.bot = orig_bot

    def test_invalidate_cache_generation_drops_stale_inflight_write(self):
        cfg = {
            "services": {
                "1": {"name": "Panel 1", "api_url": "https://p1.example/api/v2", "api_key": "REALKEY12345"},
            },
        }
        started_http = threading.Event()
        allow_finish = threading.Event()
        finished = threading.Event()

        def slow_poll(api_url, params, timeout=6):
            started_http.set()
            allow_finish.wait(timeout=2.0)
            return None, {"balance": "999.00", "currency": "RUB"}, "", False

        outcome = []

        def run_sync():
            outcome.append(panel_balances.refresh_panel_balances_sync(cfg, force=True, api_json_fn=slow_poll))
            finished.set()

        t = threading.Thread(target=run_sync, daemon=True)
        t.start()
        self.assertTrue(started_http.wait(timeout=2.0))
        panel_balances.invalidate_panel_balance_cache()
        allow_finish.set()
        self.assertTrue(finished.wait(timeout=2.0))
        self.assertEqual(outcome[0][0], False)
        self.assertEqual(rt.UI.panel_balance_cache["text"], "недоступно")

    def test_finalize_created_order_schedules_single_panel_balance_refresh(self):
        with (
            mock.patch.object(panel_submission_outcomes, "persist_created_order_records"),
            mock.patch.object(panel_submission_outcomes, "schedule_single_panel_balance_refresh") as mock_refresh,
            mock.patch.object(panel_submission_outcomes, "get_order_data", return_value={"order_id": "FP1"}),
            mock.patch.object(panel_submission_outcomes, "_is_order_refundedish", return_value=False),
            mock.patch.object(panel_submission_outcomes, "send_order_started_notification"),
            mock.patch.object(panel_submission_outcomes, "check_order_status"),
            mock.patch.object(panel_submission_outcomes, "send_buyer_order_confirmation"),
        ):
            panel_submission_outcomes.finalize_created_order(
                c=SimpleNamespace(),
                cfg={"services": {"2": {"api_url": "https://p.example/api/v2", "api_key": "K1"}}},
                order_id_funpay="FP1",
                buyer_chat_id=100,
                panel_order_id=999,
                link_="https://t.me/test",
                lot_price=10.0,
                real_amount=100,
                service_number=2,
            )
        mock_refresh.assert_called_once()
        self.assertEqual(mock_refresh.call_args.args[0], 2)


class PaginationAndUiFixesTests(unittest.TestCase):
    def setUp(self):
        rt.clear_memory_contexts()

    def tearDown(self):
        rt.clear_memory_contexts()

    def test_allowed_websites_pagination_limits_buttons_and_preserves_page_on_back(self):
        fake_bot, calls = _make_fake_bot()
        domains = [f"site{idx}.example" for idx in range(45)]
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            with mock.patch.object(tg_settings, "load_valid_links", return_value=list(domains)):
                call_list = SimpleNamespace(
                    id="cb1",
                    data="asmm:show_allowed_websites_list",
                    message=SimpleNamespace(chat=SimpleNamespace(id=300), message_id=50),
                )
                tg_settings.show_allowed_websites_list(call_list)
                self.assertEqual(rt.UI.website_page_context[300], 0)
                _, _, text0, kwargs0 = calls["edits"][-1]
                kb0 = kwargs0["reply_markup"]
                callbacks0 = [btn.callback_data for row in kb0.keyboard for btn in row]
                self.assertIn("стр. 1/6", text0)
                self.assertIn("asmm:sites_page_1", callbacks0)
                self.assertNotIn("asmm:sites_page_-1", callbacks0)
                self.assertLessEqual(len(callbacks0), 30)

                call_page1 = SimpleNamespace(
                    id="cb2",
                    data="asmm:sites_page_1",
                    message=SimpleNamespace(chat=SimpleNamespace(id=300), message_id=50),
                )
                tg_settings.allowed_websites_page_callback(call_page1)
                self.assertEqual(rt.UI.website_page_context[300], 1)
                _, _, text1, kwargs1 = calls["edits"][-1]
                kb1 = kwargs1["reply_markup"]
                callbacks1 = [btn.callback_data for row in kb1.keyboard for btn in row]
                self.assertIn("стр. 2/6", text1)
                self.assertIn("asmm:sites_page_0", callbacks1)
                self.assertIn("asmm:sites_page_2", callbacks1)

                call_del = SimpleNamespace(
                    id="cb3",
                    data="asmm:delete_website_site25.example",
                    message=SimpleNamespace(chat=SimpleNamespace(id=300), message_id=50),
                )
                with mock.patch.object(tg_settings, "_is_delete_confirm_grace_active", return_value=False):
                    tg_settings.remove_website_prompt(call_del)
                kb_del = calls["edits"][-1][3]["reply_markup"]
                del_callbacks = [btn.callback_data for row in kb_del.keyboard for btn in row]
                self.assertIn("asmm:sites_page_1", del_callbacks)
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
                self.assertEqual(ctx["page"], 0)
                self.assertIsInstance(ctx["created_ts"], float)
                kb0 = calls["edits"][-1][3]["reply_markup"]
                cbs0 = [btn.callback_data for row in kb0.keyboard for btn in row]
                self.assertIn("asmm:search_page_1", cbs0)
                self.assertLessEqual(len(cbs0), 15)

                call_page1 = SimpleNamespace(
                    id="cbs1",
                    data="asmm:search_page_1",
                    message=SimpleNamespace(chat=SimpleNamespace(id=400), message_id=77),
                )
                tg_lots.search_page_navigation(call_page1)
                self.assertEqual(rt.UI.search_result_context[400]["page"], 1)
                tg_lots.search_results_back(call_page1)
                self.assertEqual(rt.UI.search_result_context[400]["page"], 1)
                self.assertIn("стр. 2/3", calls["edits"][-1][2])

            analytics_svc._set_analytics_view_mode(400, 77, "more")
            self.assertEqual(analytics_svc._get_analytics_view_mode(400, 77), "more")
            rt.UI.search_result_context[400]["created_ts"] = time.time() - 7200
            rt.UI.analytics_view_modes[(400, 77)]["created_ts"] = time.time() - 7200
            removed = rt.prune_stale_contexts(max_ui_age_seconds=3600)
            self.assertGreaterEqual(removed, 2)
            self.assertNotIn(400, rt.UI.search_result_context)
            self.assertNotIn((400, 77), rt.UI.analytics_view_modes)
        finally:
            rt.STATE.bot = orig_bot

    def test_analytics_2x2_grid_and_template_edit_back_returns_to_template(self):
        kb = tg_analytics.build_analytics_keyboard("24h", "main")
        self.assertEqual(len(kb.keyboard[0]), 2)
        self.assertEqual(len(kb.keyboard[1]), 2)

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
            state = tg_common._get_ui_input_state(555)
            self.assertEqual(state["back_target"], "asmm:template_view_after_payment")

            back_call = SimpleNamespace(
                id="cbb",
                data="asmm:ui_input_back",
                from_user=SimpleNamespace(id=42),
                message=SimpleNamespace(chat=SimpleNamespace(id=555), message_id=66),
            )
            with mock.patch.object(tg_templates, "load_config", return_value={"messages": {"after_payment": "hi"}}):
                tg_common.ui_input_back_callback(back_call)
            self.assertIn("после оплаты", calls["edits"][-1][2])
        finally:
            rt.STATE.bot = orig_bot


class RegressionContractsTests(unittest.TestCase):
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
                    refunds._attempt_panel_cancel_after_funpay_refund(rec, source="test_race")

                with (
                    mock.patch.object(refunds, "load_config", return_value=cfg),
                    mock.patch.object(refunds, "_panel_api_json", side_effect=fake_api_json),
                ):
                    t1 = threading.Thread(target=worker)
                    t2 = threading.Thread(target=worker)
                    t1.start()
                    t2.start()
                    t1.join(timeout=3.0)
                    t2.join(timeout=3.0)

                self.assertEqual(cancel_requests, ["9001"])

                cardinal = SimpleNamespace(account=SimpleNamespace(refund=mock.MagicMock()))
                with (
                    mock.patch.object(refunds, "load_config", return_value={}),
                    mock.patch.object(refunds, "get_order_data", return_value={"order_id": "FP-DEF"}),
                    mock.patch.object(refunds, "_send_admin_order_alert"),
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
                "_panel_api_json",
                side_effect=[
                    (None, {"balance": None, "currency": "RUB"}, "", False),
                    (None, {"balance": "   ", "currency": "RUB"}, "", False),
                ],
            ),
        ):
            res_none = panel_api._get_panel_balance_for_risk_check(1)
            res_empty = panel_api._get_panel_balance_for_risk_check(1)
        self.assertFalse(res_none["ok"])
        self.assertFalse(res_empty["ok"])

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
                    mock.patch.object(panel_submission_outcomes, "_get_panel_balance_for_risk_check", side_effect=delayed_risk),
                    mock.patch.object(panel_submission_outcomes, "_send_buyer_message", side_effect=lambda *a: buyer_sent.append(a)),
                    mock.patch.object(panel_submission_outcomes, "_send_transport_error_after_add_alert", side_effect=lambda **kw: alerts_sent.append(kw)),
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
                    self.assertIsNotNone(stored)
                    self.assertEqual(stored["panel_status"], "manual_check")
                    self.assertEqual(len(buyer_sent), 1)
                    self.assertEqual(len(alerts_sent), 0)
                    gate.set()
                    self.assertIsNotNone(worker)
                    worker.join(timeout=2.0)
                    self.assertEqual(len(alerts_sent), 1)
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
        self.assertEqual(rec.summa, 75.5)
        self.assertEqual(rec.chistota, 75.5)
        self.assertEqual(rec.service_number, 1)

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
                    self.assertIn(key, row)
                    self.assertEqual(row[key], expected_val)
            finally:
                rt.PATHS.db_path = orig_db

        long_user = "a" * 55
        self.assertEqual(links._extract_buyer_target(long_user), long_user)

        with mock.patch.object(currency, "get_rate_to_rub", return_value=None) as rate_mock:
            rub, fx = currency.convert_to_rub(0.0, "USD", allow_network=True, config_loader=lambda: {})
        self.assertEqual(rub, 0.0)
        self.assertIsNone(fx)
        self.assertFalse(rate_mock.call_args.kwargs["allow_network"])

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
        with (
            mock.patch.object(
                buyer_commands,
                "_resolve_buyer_order_for_action",
                return_value={"order_id": "FP-ONE-GET", "buyer_id": 7, "chat_id": 9, "funpay_status": "open"},
            ),
            mock.patch.object(buyer_commands, "load_config", return_value={"allow_buyer_cancel_before_panel_order": True}),
            mock.patch.object(buyer_commands, "get_order_data", return_value={"order_id": "FP-ONE-GET", "buyer_id": 7, "chat_id": 9, "funpay_status": "open"}),
            mock.patch.object(buyer_commands, "update_order_fields"),
            mock.patch.object(buyer_commands, "_send_buyer_message"),
            mock.patch.object(buyer_commands, "_transition_waiting_state"),
        ):
            buyer_commands._handle_buyer_cancel_command(cardinal, "!отмена", 7, 9)
        self.assertEqual(len(get_order_calls), 1)
        self.assertEqual(refund_calls, ["FP-ONE-GET"])

    def test_panel_url_validation_credentials_force_refresh_and_wipe_cache(self):
        record_dict = OrderRecord(order_id="FP-TODICT", summa=12.5).to_dict()
        self.assertEqual(record_dict["order_id"], "FP-TODICT")
        self.assertEqual(record_dict["summa"], 12.5)

        for bad_url in (
            "https://user:pass@panel.example/api/v2",
            "ftp://panel.example/api/v2",
            "https://panel.example:99999/api/v2",
        ):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad_url}"):
                models.normalize_api_url(bad_url)

        self.assertEqual(
            models.normalize_api_url("https://panel.example/api/v2"),
            "https://panel.example/api/v2",
        )
        self.assertTrue(
            panel_balances.has_valid_service_credentials(
                1,
                {"api_url": "http://127.0.0.1/api/v2", "api_key": "REALKEY123456"},
            )
        )

        with rt.UI.panel_balance_cache_lock:
            rt.UI.panel_balance_cache["services"]["1"] = {"status": "ok", "balance": 10.0}
            gen_before = int(rt.UI.panel_balance_cache.get("generation") or 0)
        storage.wipe_all_autosmm_data()
        with rt.UI.panel_balance_cache_lock:
            self.assertEqual(rt.UI.panel_balance_cache["services"], {})
            self.assertEqual(rt.UI.panel_balance_cache["timestamp"], 0.0)
            self.assertGreater(int(rt.UI.panel_balance_cache["generation"]), gen_before)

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
        self.assertTrue(scheduled)
        self.assertEqual(captured_targets, [2])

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
                    mock.patch.object(panel_submission_outcomes, "_get_panel_balance_for_risk_check") as bal_mock,
                    mock.patch.object(
                        panel_submission_outcomes,
                        "_send_transport_error_after_add_alert",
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
                    self.assertIsNotNone(worker)
                    rt.STATE.stop_event.set()
                    worker.join(timeout=1.5)
                    elapsed = time.monotonic() - started_at
                    self.assertFalse(worker.is_alive())
                    self.assertLess(elapsed, 1.5)
                    bal_mock.assert_not_called()
                    self.assertEqual(len(alerts_sent), 1)
                    self.assertIsNone(alerts_sent[0]["balance_after"])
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
            self.assertTrue(started1)
            self.assertTrue(entered_first.wait(timeout=2))

            panel_balances.invalidate_panel_balance_cache()
            done2 = threading.Event()
            started2 = panel_balances.schedule_panel_balances_refresh(
                cfg, force=True, api_json_fn=controlled_api, on_complete=lambda *_: done2.set()
            )
            self.assertTrue(started2)
            self.assertTrue(hold_new.wait(timeout=2))

            release_first.set()
            self.assertTrue(done1.wait(timeout=2))
            with rt.UI.panel_balance_cache_lock:
                self.assertIn("all", rt.UI.panel_balance_cache.get("inflight") or {})

            release_new.set()
            self.assertTrue(done2.wait(timeout=2))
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
                "src.core.panel_balances._panel_api_json",
                side_effect=requests.RequestException(leaked_msg),
            ):
                res = panel_balances.fetch_service_balance_payload(1, cfg, timeout=2)
                self.assertFalse(res["ok"])
                self.assertTrue(logged_warnings)
                for log in logged_warnings:
                    self.assertNotIn(raw_key, log)
                    self.assertIn("***", log)
        finally:
            rt.logger = orig_logger

    def test_tg_templates_length_cap_truncates_escaped_pre_body(self):
        raw_html = "<tag&attr>" * 1000
        body_esc, suffix = tg_templates._truncate_escaped_pre_body(
            raw_html,
            lambda b, w="": f"<b>Title</b>\n<pre>{b}</pre>{w}\n<b>Footer</b>",
        )
        full_msg = f"<b>Title</b>\n<pre>{body_esc}</pre>{suffix}\n<b>Footer</b>"
        self.assertLessEqual(len(full_msg), 4096)
        self.assertIn("&lt;tag&amp;attr&gt;", body_esc)
        with mock.patch.object(tg_templates, "load_config", return_value={"messages": {"after_payment": raw_html}}):
            rendered_view = tg_templates._render_template_view_text("after_payment")
        self.assertLessEqual(len(rendered_view), 4096)
        self.assertIn("&lt;tag&amp;attr&gt;", rendered_view)


if __name__ == "__main__":
    unittest.main()
