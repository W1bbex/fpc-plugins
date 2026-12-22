import ast
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.core import (
    panel_balance_cache,
    panel_balances,
    panel_http,
    panel_submission_outcomes,
)
from src.tg import (
    common as tg_common,
)
from src.tg import (
    panel_views as tg_panel_views,
)
from src.tg import (
    panels as tg_panels,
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



class PanelBalancesCacheTests:
    def setup_method(self):
        rt.clear_memory_contexts()
        panel_balances.invalidate_panel_balance_cache()

    def teardown_method(self):
        rt.clear_memory_contexts()
        panel_balances.invalidate_panel_balance_cache()

    def test_cached_card_omits_body_and_log_keeps_full_sanitized_response(self, caplog):
        import logging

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
            caplog.at_level(logging.DEBUG, logger="FPC.autosmm"),
        ):
            panel_balances.refresh_panel_balances_sync(cfg)

        card, _keyboard = tg_panels.render_api_service_card(cfg, 1)
        assert "Баланс: недоступно" in card
        assert "Причина: панель отклонила ключ или аккаунт неактивен" in card
        assert "HTTP 301 → 400" in card
        log = caplog.text
        assert "user_inactive" in log
        assert "HTTP 301 → 400" in log
        assert api_key not in card + log
        assert "PANEL_RESPONSE_TOKEN" not in card + log
        assert "response detail" not in card
        assert "end of response" not in card
        warning = next(rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING)
        logged_body = ast.literal_eval(warning.split("body=", 1)[1])
        assert logged_body == response.text.replace(api_key, "***").replace("PANEL_RESPONSE_TOKEN", "***")

    def test_balance_logs_post_error_body_before_get_fallback(self, caplog):
        import logging

        api_key = "secret-with/&-symbols"
        cfg = {"services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": api_key}}}
        post_body = "<html>method refused: secret-with%2F%26-symbols</html>"
        post_response = SimpleNamespace(status_code=405, text=post_body, json=mock.Mock(side_effect=ValueError))
        get_response = SimpleNamespace(status_code=200, text='{"balance":"1.50"}', json=lambda: {"balance": "1.50"})

        with (
            mock.patch.object(panel_http.requests, "post", return_value=post_response),
            mock.patch.object(panel_http.requests, "get", return_value=get_response),
            caplog.at_level(logging.INFO, logger="FPC.autosmm"),
        ):
            card, _keyboard = tg_panels.render_api_service_card(cfg, 1, use_cache_only=False)

        assert "Баланс: 1.50 ₽" in card
        log = caplog.text
        assert "HTTP 405" in log
        assert "<html>method refused: ***</html>" in log
        assert "secret-with%2F%26-symbols" not in log

    def test_card_shows_invalid_credentials_without_contacting_panel(self):
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": "bad"}}}
        with mock.patch.object(panel_balances, "panel_api_json") as request:
            card, _keyboard = tg_panels.render_api_service_card(cfg, 1)
        request.assert_not_called()
        assert "Причина: ключ API не прошёл проверку" in card

    def test_card_reports_balance_timeout_without_technical_details(self):
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": "valid-test-key"}}}
        timeout = panel_http.requests.exceptions.Timeout("private transport detail")
        with mock.patch.object(panel_balances, "panel_api_json", side_effect=timeout):
            card, _keyboard = tg_panels.render_api_service_card(cfg, 1, use_cache_only=False)
        assert "Причина: панель не ответила вовремя" in card
        assert "private transport detail" not in card

    def test_manual_card_refresh_waits_ten_seconds_for_the_panel(self):
        cfg = {"services": {"1": {"api_url": "https://vingboost.com/api/v2", "api_key": "valid-test-key"}}}
        call = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=2))
        with (
            mock.patch.object(tg_panel_views, "load_config", return_value=cfg),
            mock.patch.object(tg_panels, "safe_answer_callback"),
            mock.patch.object(tg_panels, "clear_step_handler"),
            mock.patch.object(tg_panel_views, "send_or_edit_plain", return_value=2),
            mock.patch.object(panel_balances, "schedule_panel_balances_refresh") as schedule,
        ):
            tg_panels.check_balance_func(call, 1)
        assert schedule.call_args.kwargs["timeout"] == 10
        assert schedule.call_args.kwargs["force"]

    def test_cached_menu_renders_without_network_and_respects_12h_ttl(self):
        cfg = {
            "services": {
                "1": {"name": "Panel 1", "api_url": "https://p1.example/api/v2", "api_key": "REALKEY12345"},
            },
            "lot_mapping": {},
        }
        with mock.patch.object(panel_balances, "panel_api_json", side_effect=AssertionError("unexpected network I/O")):
            cached_text = panel_balances.get_cached_total_balance_text(cfg)
            api_text, _kb = tg_panels.render_api_menu(cfg, use_cache_only=True)
            card_text, _card_kb = tg_panels.render_api_service_card(cfg, 1, use_cache_only=True)

        assert cached_text == "недоступно"
        assert "Общий баланс: недоступно" in api_text
        assert "Баланс:" in card_text
        assert panel_balances.is_panel_balance_cache_stale(max_age_seconds=43200)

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
        assert updated
        assert total_text == "250.50 ₽"
        assert len(poll_calls) == 1
        assert not panel_balances.is_panel_balance_cache_stale(max_age_seconds=43200)

        # Subsequent call within 12h TTL skips network polling.
        updated_again, cached_again = panel_balances.refresh_panel_balances_sync(
            cfg,
            force=False,
            max_age_seconds=43200,
            api_json_fn=fake_api_json,
        )
        assert not updated_again
        assert cached_again == "250.50 ₽"
        assert len(poll_calls) == 1

        # Simulated cache timestamp older than 12 hours becomes stale and polls again.
        rt.UI.panel_balance_cache["timestamp"] = time.time() - 43205
        assert panel_balances.is_panel_balance_cache_stale(max_age_seconds=43200)
        updated_expired, _ = panel_balances.refresh_panel_balances_sync(
            cfg,
            force=False,
            max_age_seconds=43200,
            api_json_fn=fake_api_json,
        )
        assert updated_expired
        assert len(poll_calls) == 2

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
            assert rev1 == 1

            def on_screen_one(updated, _txt):
                tg_common.edit_screen_if_revision_matches(
                    500,
                    10,
                    rev1,
                    lambda: ("MAIN MENU SHOULD NOT OVERWRITE", tg_common.inline_kb(("Back", "x"))),
                )
                done_first.set()

            started_first = panel_balances.schedule_panel_balances_refresh(
                cfg,
                force=True,
                on_complete=on_screen_one,
                api_json_fn=slow_api_json,
            )
            assert started_first

            # User clicks into another screen before the slow balance poll resolves.
            rev2 = rt.bump_screen_revision(500, 10)
            assert rev2 == 2

            def on_screen_two(updated, _txt):
                tg_common.edit_screen_if_revision_matches(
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
            assert not started_second

            gate.set()
            assert done_first.wait(timeout=2.0)
            assert done_second.wait(timeout=2.0)
            assert len(api_calls) == 1
            assert len(calls["edits"]) == 1
            assert "777.00 ₽" in calls["edits"][0][2]
            assert "MAIN MENU SHOULD NOT OVERWRITE" not in calls["edits"][0][2]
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
        assert started_http.wait(timeout=2.0)
        panel_balances.invalidate_panel_balance_cache()
        allow_finish.set()
        assert finished.wait(timeout=2.0)
        assert not outcome[0][0]
        assert rt.UI.panel_balance_cache["text"] == "недоступно"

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
        assert mock_refresh.call_args.args[0] == 2


class TestPanelBalanceCacheHelpers:
    def test_format_currency_symbol(self):
        assert panel_balance_cache.format_currency_symbol("rub") == "₽"
        assert panel_balance_cache.format_currency_symbol("USD") == "USD"
        assert panel_balance_cache.format_currency_symbol("") == ""

    def test_locked_dict_accessors_repair_corrupt_entries(self):
        ui = rt.UiCache()
        ui.panel_balance_cache["services"] = "corrupt"
        ui.panel_balance_cache["inflight"] = ["corrupt"]
        with ui.panel_balance_cache_lock:
            services = panel_balance_cache.cache_services_dict_locked(ui)
            inflight = panel_balance_cache.cache_inflight_dict_locked(ui)
        assert services == {}
        assert inflight == {}
        assert ui.panel_balance_cache["services"] == {}
        assert ui.panel_balance_cache["inflight"] == {}

    def test_compute_total_balance_text_variants(self):
        assert panel_balance_cache.compute_total_balance_text({}, {}) == "недоступно"
        assert panel_balance_cache.compute_total_balance_text({"1": {}}, {"1": {"ok": False}}) == "недоступно"
        assert (
            panel_balance_cache.compute_total_balance_text(
                {"1": {}, "2": {}},
                {
                    "1": {"ok": True, "currency": "RUB", "balance_value": 10.0},
                    "2": {"ok": True, "currency": "USD", "balance_value": 5.0},
                },
            )
            == "mixed currencies"
        )
        assert (
            panel_balance_cache.compute_total_balance_text(
                {"1": {}, "2": {}},
                {"1": {"ok": True, "currency": "RUB", "balance_value": 10.0}},
            )
            == "частично недоступно"
        )
        assert (
            panel_balance_cache.compute_total_balance_text(
                None,
                {
                    "1": {"ok": True, "currency": "EUR", "balance_value": 12.25},
                    "2": {"ok": True, "currency": "eur", "balance_value": 7.75},
                },
            )
            == "20.00 EUR"
        )

    def test_invalidate_single_service_recomputes_aggregate_and_generation(self):
        ui = rt.UiCache()
        ui.panel_balance_cache["services"] = {
            "1": {"ok": True, "currency": "RUB", "balance_value": 100.0, "updated_at": 500.0},
            "2": {"ok": True, "currency": "RUB", "balance_value": 50.0, "updated_at": 500.0},
        }
        ui.panel_balance_cache["inflight"] = {"1": {"started": True}}
        ui.panel_balance_cache["generation"] = 3
        ui.panel_balance_cache["timestamp"] = 500.0

        panel_balance_cache.invalidate_panel_balance_cache(1, services_cfg={"1": {}, "2": {}}, ui=ui)
        assert ui.panel_balance_cache["generation"] == 4
        assert ui.panel_balance_cache["text"] == "частично недоступно"

        panel_balance_cache.invalidate_panel_balance_cache(1, services_cfg={"2": {}}, ui=ui)
        assert ui.panel_balance_cache["generation"] == 5
        assert ui.panel_balance_cache["timestamp"] == 0.0
        assert ui.panel_balance_cache["inflight"] == {}
        assert "1" not in ui.panel_balance_cache["services"]
        assert ui.panel_balance_cache["text"] == "50.00 ₽"

        panel_balance_cache.invalidate_panel_balance_cache(2, ui=ui)
        assert ui.panel_balance_cache["generation"] == 6
        assert ui.panel_balance_cache["text"] == "недоступно"

    def test_schedule_refresh_cleans_inflight_when_thread_start_fails(self):
        ui = rt.UiCache()
        cfg = {"services": {"1": {"api_url": "https://p1.example/api/v2", "api_key": "REALKEY12345"}}}
        cb_results = []

        class _BoomThread:
            def __init__(self, target=None, name=None, daemon=True):
                self.target = target

            def start(self):
                raise RuntimeError("can't start new thread")

            def is_alive(self):
                return False

        with mock.patch.object(panel_balances.threading, "Thread", _BoomThread):
            started = panel_balances.schedule_panel_balances_refresh(
                cfg,
                force=True,
                on_complete=lambda ok, txt: cb_results.append((ok, txt)),
                ui=ui,
            )
        assert started is False
        assert ui.panel_balance_cache["inflight"] == {}
        assert cb_results == [(False, "недоступно")]

    def test_get_cached_total_balance_text_handles_empty_and_scoped_cfg(self):
        ui = rt.UiCache()
        ui.panel_balance_cache["text"] = "42.00 ₽"
        assert panel_balance_cache.get_cached_total_balance_text({"services": {}}, ui=ui) == "недоступно"
        assert panel_balance_cache.get_cached_total_balance_text({"services": {"1": {}}}, ui=ui) == "42.00 ₽"
        ui.panel_balance_cache["services"] = {
            "1": {"ok": True, "currency": "USD", "balance_value": 12.5},
            "2": {"ok": True, "currency": "RUB", "balance_value": 99.0},
        }
        assert panel_balance_cache.get_cached_total_balance_text({"services": {"1": {}}}, ui=ui) == "12.50 USD"

    def test_is_panel_balance_cache_stale_per_service_and_global(self):
        ui = rt.UiCache()
        assert panel_balance_cache.is_panel_balance_cache_stale(service_number=1, now_ts=1000.0, ui=ui)
        ui.panel_balance_cache["services"] = {
            "1": "not-a-dict",
            "2": {"ok": True, "updated_at": 900.0},
        }
        assert panel_balance_cache.is_panel_balance_cache_stale(service_number=1, now_ts=1000.0, ui=ui)
        assert not panel_balance_cache.is_panel_balance_cache_stale(
            service_number=2, max_age_seconds=120, now_ts=1000.0, ui=ui
        )
        assert panel_balance_cache.is_panel_balance_cache_stale(
            service_number=2, max_age_seconds=100, now_ts=1000.0, ui=ui
        )
        ui.panel_balance_cache["timestamp"] = 950.0
        assert not panel_balance_cache.is_panel_balance_cache_stale(max_age_seconds=60, now_ts=1000.0, ui=ui)
        assert panel_balance_cache.is_panel_balance_cache_stale(max_age_seconds=0, now_ts=1000.0, ui=ui)


