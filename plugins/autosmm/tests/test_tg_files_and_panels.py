import importlib.util
import logging
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


class _FakeMarkup:
    def __init__(self, row_width=3):
        self.row_width = row_width
        self.keyboard = []

    def add(self, *buttons):
        for btn in buttons:
            self.keyboard.append([btn])

    def row(self, *buttons):
        self.keyboard.append(list(buttons))


class _FakeButton:
    def __init__(self, text, callback_data=None, url=None):
        self.text = text
        self.callback_data = callback_data
        self.url = url


_INSTALLED_STUB_KEYS = []


def _ensure_telebot_stubs() -> None:
    if "telebot" in sys.modules:
        return
    try:
        import telebot  # noqa: F401
        return
    except ImportError:
        pass
    telebot_mod = types.ModuleType("telebot")
    telebot_types_mod = types.ModuleType("telebot.types")
    telebot_types_mod.InlineKeyboardMarkup = _FakeMarkup
    telebot_types_mod.InlineKeyboardButton = _FakeButton
    telebot_types_mod.CallbackQuery = object
    telebot_types_mod.Message = object
    telebot_mod.types = telebot_types_mod
    sys.modules["telebot"] = telebot_mod
    sys.modules["telebot.types"] = telebot_types_mod
    _INSTALLED_STUB_KEYS.extend(["telebot", "telebot.types"])


_ensure_telebot_stubs()
sys.path.insert(0, str(ROOT))

from src import runtime as rt  # noqa: E402
from src.storage import db, db_orders, storage  # noqa: E402
from src.tg import analytics as tg_analytics  # noqa: E402
from src.tg import common, files, panels, settings, templates  # noqa: E402
from src.tg import telemetry as tg_telemetry  # noqa: E402


def tearDownModule() -> None:
    for key in _INSTALLED_STUB_KEYS:
        sys.modules.pop(key, None)


def _make_fake_bot():
    calls = {"answers": [], "messages": [], "edits": [], "documents": []}

    class _FakeBot:
        def answer_callback_query(self, call_id, text=None):
            calls["answers"].append((call_id, text))

        def send_message(self, chat_id, text, **kwargs):
            calls["messages"].append((chat_id, text, kwargs))
            return types.SimpleNamespace(message_id=901)

        def edit_message_text(self, text, chat_id, message_id, **kwargs):
            calls["edits"].append((chat_id, message_id, text, kwargs))
            return types.SimpleNamespace(message_id=message_id)

        def send_document(self, chat_id, document, **kwargs):
            data = document.read() if hasattr(document, "read") else document
            calls["documents"].append((chat_id, data, kwargs))

        def clear_step_handler_by_chat_id(self, chat_id):
            pass

    return _FakeBot(), calls


def _make_call(chat_id=1001, message_id=55, user_id=77, data=""):
    return types.SimpleNamespace(
        id="cb-1",
        data=data,
        from_user=types.SimpleNamespace(id=user_id, username="seller"),
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=chat_id), message_id=message_id),
    )


class TgFilesAndPanelsTests(unittest.TestCase):
    def test_delete_orders_data_wipes_orders_and_preserves_kv_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.upsert_order_data(1, "FP1", 99, "pending", 10.0, "https://t.me/test", 50, 1)
                storage.update_state_fields(telemetry_consent=True)
                deleted = storage.delete_orders_data()

                self.assertEqual(deleted, 1)
                self.assertEqual(storage.load_orders_data(), [])
                self.assertTrue(storage._load_autosmm_state().get("telemetry_consent"))

    def test_auto_smm_delete_creates_backup_before_removing_storage_files(self):
        fake_bot, calls = _make_fake_bot()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            backup_path = tmp_dir / "emergency_backup.json"
            backup_path.write_text('{"version": 2}', encoding="utf-8")

            db_path = tmp_dir / "autosmm.db"
            db.init_db(str(db_path))

            targets = {
                "db_path": db_path,
                "config_path": tmp_dir / "auto_lots.json",
                "config_bak_path": tmp_dir / "auto_lots.json.bak",
                "orders_path": tmp_dir / "auto_smm_orders.json",
                "orders_data_path": tmp_dir / "orders_data.json",
                "orders_runtime_path": tmp_dir / "orders_runtime.json",
                "valid_links_path": tmp_dir / "valid_link.json",
                "autosmm_state_path": tmp_dir / "auto_smm_state.json",
            }
            for attr, path in targets.items():
                if attr != "db_path":
                    path.write_text("{}", encoding="utf-8")

            orig_running = rt.STATE.running
            orig_waiting = dict(rt.STATE.waiting_for_link)
            try:
                rt.STATE.running = True
                rt.STATE.waiting_for_link["FP9"] = {"chat_id": 9}
                with mock.patch.object(rt.STATE, "bot", fake_bot), \
                     mock.patch.object(files, "_create_full_backup", return_value=str(backup_path)):
                    patchers = [mock.patch.object(rt.PATHS, attr, str(path)) for attr, path in targets.items()]
                    for patcher in patchers:
                        patcher.start()
                    try:
                        files.auto_smm_delete(types.SimpleNamespace(chat=types.SimpleNamespace(id=321)))
                    finally:
                        for patcher in patchers:
                            patcher.stop()

                self.assertFalse(rt.STATE.running)
                self.assertEqual(rt.STATE.waiting_for_link, {})
                for path in targets.values():
                    self.assertFalse(path.exists(), f"{path.name} should have been removed")
                self.assertEqual(len(calls["documents"]), 1)
                self.assertIn("emergency_backup.json", calls["messages"][-1][1])
            finally:
                rt.STATE.running = orig_running
                rt.STATE.waiting_for_link.clear()
                rt.STATE.waiting_for_link.update(orig_waiting)

    def test_auto_smm_delete_aborts_if_backup_creation_fails(self):
        fake_bot, calls = _make_fake_bot()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "auto_lots.json"
            cfg_path.write_text('{"lot_mapping": {}}', encoding="utf-8")
            with mock.patch.object(rt.STATE, "bot", fake_bot), \
                 mock.patch.object(rt.PATHS, "config_path", str(cfg_path)), \
                 mock.patch.object(files, "_create_full_backup", return_value=None):
                files.auto_smm_delete(types.SimpleNamespace(chat=types.SimpleNamespace(id=321)))

            self.assertTrue(cfg_path.exists())
            self.assertIn("Очистка отменена", calls["messages"][-1][1])

    def test_panels_url_normalization_and_balance_cache_invalidation(self):
        self.assertEqual(panels.normalize_api_url("smmway.ru"), "https://smmway.ru/api/v2")
        self.assertEqual(
            panels.normalize_api_url("[panel](http://www.example.com/custom/api/v2/extra)"),
            "https://example.com/api/v2",
        )
        with self.assertRaises(ValueError):
            panels.normalize_api_url("")
        self.assertEqual(panels.normalize_api_url("localhost"), "https://localhost/api/v2")

        orig_cache = dict(rt.UI.panel_balance_cache)
        try:
            rt.UI.panel_balance_cache["timestamp"] = 123456.0
            rt.UI.panel_balance_cache["text"] = "500 ₽"
            panels._invalidate_balance_cache()
            self.assertEqual(rt.UI.panel_balance_cache["timestamp"], 0.0)
            self.assertEqual(rt.UI.panel_balance_cache["text"], "недоступно")
        finally:
            rt.UI.panel_balance_cache.clear()
            rt.UI.panel_balance_cache.update(orig_cache)

    def test_settings_registers_navigation_targets(self):
        self.assertIn("asmm:return_to_settings", common._NAVIGATION_TARGETS)
        self.assertIn("asmm:misc_settings", common._NAVIGATION_TARGETS)
        self.assertIn("asmm:edit_messages", common._NAVIGATION_TARGETS)
        self.assertIn("asmm:manage_websites", common._NAVIGATION_TARGETS)
        self.assertIn("asmm:links_menu", common._NAVIGATION_TARGETS)
        self.assertIn("asmm:seller_notifications_settings", common._NAVIGATION_TARGETS)
        self.assertIn("asmm:files_menu", common._NAVIGATION_TARGETS)

    def test_settings_builds_analytics_keyboard_and_parses_period_callbacks(self):
        from types import SimpleNamespace

        self.assertEqual(tg_analytics._parse_analytics_period(SimpleNamespace(data="asmm:analytics_period_week"), "asmm:analytics_period_"), "week")
        self.assertEqual(tg_analytics._parse_analytics_period(SimpleNamespace(data="asmm:analytics_period_month"), "asmm:analytics_period_"), "month")
        self.assertEqual(tg_analytics._parse_analytics_period(SimpleNamespace(data="asmm:analytics_period_all"), "asmm:analytics_period_"), "all")
        self.assertEqual(tg_analytics._parse_analytics_period(SimpleNamespace(data="unknown"), "asmm:analytics_period_"), "day")
        kb = tg_analytics.build_analytics_keyboard("7d", "more")
        self.assertIsNotNone(kb)
        callbacks = [btn.callback_data for row in kb.keyboard for btn in row]
        self.assertIn("asmm:analytics_less_week", callbacks)
        self.assertIn("asmm:return_to_settings", callbacks)

    def test_start_runtime_starts_only_order_checker_thread(self):
        orig_modules = dict(sys.modules)
        if "FunPayAPI" not in sys.modules:
            import re as _re

            funpay = types.ModuleType("FunPayAPI")
            common = types.ModuleType("FunPayAPI.common")
            utils = types.ModuleType("FunPayAPI.common.utils")
            utils.RegularExpressions = type(
                "_RegularExpressions",
                (),
                {"ORDER_ID": _re.compile(r"#[A-Z0-9]{8}")},
            )
            common.utils = utils
            updater = types.ModuleType("FunPayAPI.updater")
            events = types.ModuleType("FunPayAPI.updater.events")
            events.NewMessageEvent = type("NewMessageEvent", (), {})
            events.NewOrderEvent = type("NewOrderEvent", (), {})
            events.OrderStatusChangedEvent = type("OrderStatusChangedEvent", (), {})
            updater.events = events
            enums = types.ModuleType("FunPayAPI.enums")
            enums.OrderStatuses = types.SimpleNamespace(
                PAID="PAID",
                CLOSED="CLOSED",
                REFUNDED="REFUNDED",
                PARTIALLY_REFUNDED="PARTIALLY_REFUNDED",
            )
            enums.MessageTypes = types.SimpleNamespace(
                ORDER_CONFIRMED="ORDER_CONFIRMED",
                ORDER_CONFIRMED_BY_ADMIN="ORDER_CONFIRMED_BY_ADMIN",
                REFUND="REFUND",
                REFUND_BY_ADMIN="REFUND_BY_ADMIN",
                PARTIAL_REFUND="PARTIAL_REFUND",
                ORDER_REOPENED="ORDER_REOPENED",
            )
            funpay.common = common
            funpay.updater = updater
            funpay.enums = enums
            sys.modules.update(
                {
                    "FunPayAPI": funpay,
                    "FunPayAPI.common": common,
                    "FunPayAPI.common.utils": utils,
                    "FunPayAPI.updater": updater,
                    "FunPayAPI.updater.events": events,
                    "FunPayAPI.enums": enums,
                }
            )

        try:
            from src import plugin
            from src.core import funpay_events

            fake_cardinal = types.SimpleNamespace(
                telegram=types.SimpleNamespace(bot=types.SimpleNamespace())
            )
            spawned_targets = []

            def _fake_thread(*args, **kwargs):
                spawned_targets.append(kwargs.get("target"))
                return types.SimpleNamespace(start=lambda: None, is_alive=lambda: True, join=lambda timeout=None: None)

            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "autosmm.db"
                db.init_db(str(db_path))
                orig_db = rt.PATHS.db_path
                orig_log = rt.PATHS.log_path
                orig_running = rt.STATE.running
                orig_thread = rt.STATE.order_check_thread
                try:
                    rt.PATHS.db_path = str(db_path)
                    rt.STATE.order_check_thread = None
                    with (
                        mock.patch.object(plugin.threading, "Thread", side_effect=_fake_thread),
                        mock.patch.object(plugin, "_recover_buyer_flow_runtime"),
                        mock.patch.object(rt.STATE, "bot", fake_cardinal.telegram.bot),
                    ):
                        plugin.start_runtime(fake_cardinal)
                    self.assertIs(spawned_targets[0], plugin.start_order_checking)
                    self.assertEqual(
                        [getattr(target, "__name__", None) for target in spawned_targets],
                        ["start_order_checking"] + ["_shard_worker_loop"] * funpay_events._EVENT_WORKER_COUNT,
                    )
                    self.assertFalse(hasattr(plugin, "start_auto_lots_sender"))
                    self.assertFalse(hasattr(rt, "AUTO_LOTS_SEND_THREAD"))

                    # Track shutdown ordering: background thread joins before rt.PATHS.log_path FileHandler closes.
                    join_events = []
                    bg_started = __import__("threading").Event()
                    rt.PATHS.log_path = str(Path(tmp) / "autosmm_stop_test.log")
                    fh = logging.FileHandler(rt.PATHS.log_path, encoding="utf-8")
                    rt.logger.addHandler(fh)

                    def bg_worker():
                        bg_started.set()
                        rt.STATE.stop_event.wait(timeout=3.0)
                        join_events.append(("bg_done", not fh.stream.closed))

                    bg_thread = __import__("threading").Thread(target=bg_worker)
                    bg_thread.start()
                    rt.register_background_thread(bg_thread)
                    self.assertTrue(bg_started.wait(timeout=1.0))

                    plugin.stop_runtime()
                    self.assertTrue(rt.STATE.stop_event.is_set())
                    self.assertFalse(bg_thread.is_alive())
                    self.assertEqual(join_events, [("bg_done", True)])
                    self.assertIsNone(fh.stream)
                finally:
                    try:
                        plugin.stop_runtime()
                    except Exception:
                        pass
                    rt.STATE.stop_event.clear()
                    rt.PATHS.db_path = orig_db
                    rt.PATHS.log_path = orig_log
                    rt.STATE.running = orig_running
                    rt.STATE.order_check_thread = orig_thread
        finally:
            added = set(sys.modules) - set(orig_modules)
            for name in added:
                sys.modules.pop(name, None)
            sys.modules.update(orig_modules)

    def test_bundle_import_has_no_disk_side_effects_and_prunes_stale_contexts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            plugins_dir = tmp_root / "plugins"
            plugins_dir.mkdir(parents=True, exist_ok=True)
            entry_path = plugins_dir / "AutoSMM.py"

            builder_spec = importlib.util.spec_from_file_location("build_autosmm_import_test", ROOT / "build.py")
            builder = importlib.util.module_from_spec(builder_spec)
            builder_spec.loader.exec_module(builder)
            builder.build(out_file=entry_path)

            spec = importlib.util.spec_from_file_location("_autosmm_bundle_no_side_effect_test", entry_path)
            orig_modules = dict(sys.modules)
            orig_meta = list(sys.meta_path)
            try:
                funpay_mod = types.ModuleType("FunPayAPI")
                funpay_upd = types.ModuleType("FunPayAPI.updater")
                funpay_evt = types.ModuleType("FunPayAPI.updater.events")
                funpay_enums = types.ModuleType("FunPayAPI.enums")
                funpay_evt.NewMessageEvent = type("NewMessageEvent", (), {})
                funpay_evt.NewOrderEvent = type("NewOrderEvent", (), {})
                sys.modules["FunPayAPI"] = funpay_mod
                sys.modules["FunPayAPI.updater"] = funpay_upd
                sys.modules["FunPayAPI.updater.events"] = funpay_evt
                sys.modules["FunPayAPI.enums"] = funpay_enums

                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                self.assertFalse((tmp_root / "storage").exists())
                self.assertEqual(mod.CARDINAL_ROOT, tmp_root.resolve())
            finally:
                sys.meta_path[:] = orig_meta
                for name in set(sys.modules) - set(orig_modules):
                    sys.modules.pop(name, None)
                for name, m in orig_modules.items():
                    sys.modules[name] = m

        rt.UI.ui_input_states[999001] = {"prompt_text": "stale", "created_ts": time.time() - 7200}
        rt.UI.ui_input_states[999002] = {"prompt_text": "fresh", "created_ts": time.time()}
        try:
            removed = rt.prune_stale_contexts(max_ui_age_seconds=3600)
            self.assertGreaterEqual(removed, 1)
            self.assertNotIn(999001, rt.UI.ui_input_states)
            self.assertIn(999002, rt.UI.ui_input_states)
        finally:
            rt.UI.ui_input_states.pop(999001, None)
            rt.UI.ui_input_states.pop(999002, None)

    def test_remove_website_prompt_renders_domain_without_nameerror(self):
        fake_bot, calls = _make_fake_bot()
        call = types.SimpleNamespace(
            id="cb_rm_site",
            data="asmm:delete_website_sub.example.com",
            message=types.SimpleNamespace(
                chat=types.SimpleNamespace(id=555),
                message_id=88,
            ),
        )
        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch.object(settings, "_is_delete_confirm_grace_active", return_value=False),
        ):
            settings.remove_website_prompt(call)

        self.assertEqual(len(calls["edits"]), 1)
        chat_id, msg_id, text_html, kwargs = calls["edits"][0]
        self.assertEqual((chat_id, msg_id), (555, 88))
        self.assertIn("sub.example.com", text_html)
        self.assertEqual(kwargs.get("parse_mode"), "HTML")

    def test_rename_panel_service_migrates_lots_orders_runtime_and_rolls_back_on_db_error(self):
        fake_bot, _calls = _make_fake_bot()
        orig_cfg = dict(rt.STATE.config)
        orig_lots = dict(rt.STATE.lot_mapping)
        orig_waiting = dict(rt.STATE.waiting_for_link)
        orig_cache = dict(rt.UI.panel_balance_cache)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                cfg_path = base / "auto_lots.json"
                bak_path = base / "auto_lots.json.bak"
                db_path = base / "autosmm.db"
                initial_cfg = {
                    "services": {
                        "1": {"name": "1 · p1.example", "api_url": "https://p1.example/api/v2", "api_key": "k1"},
                        "3": {"name": "3 · p3.example", "api_url": "https://p3.example/api/v2", "api_key": "k3"},
                    },
                    "lot_mapping": {
                        "lot_1": {"name": "Primary P1", "service_id": 10, "service_number": 1, "quantity": 100},
                        "lot_2": {
                            "name": "Fallback P1",
                            "service_id": 20,
                            "service_number": 3,
                            "fallback_service_id": 11,
                            "fallback_service_number": 1,
                            "quantity": 50,
                        },
                    },
                }
                with (
                    mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                    mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                    mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                    mock.patch.object(rt.STATE, "bot", fake_bot),
                    mock.patch.object(panels, "_open_api_service_card") as mock_open_card,
                ):
                    storage.save_config(initial_cfg)
                    storage.upsert_order_data(101, "FP-ACT", 501, "pending", 40.0, "https://t.me/a", 100, 1)
                    storage.upsert_order_data(102, "FP-OTHER", 502, "pending", 40.0, "https://t.me/b", 100, 3)
                    rt.STATE.waiting_for_link["FP-WAIT"] = {"order_id_funpay": "FP-WAIT", "service_number": 1}
                    rt.UI.panel_balance_cache["timestamp"] = 12345.0

                    msg = types.SimpleNamespace(text="2", chat=types.SimpleNamespace(id=555))
                    panels.process_apinum_change(msg, 1)

                    updated_cfg = storage.load_config()
                    self.assertNotIn("1", updated_cfg["services"])
                    self.assertIn("2", updated_cfg["services"])
                    self.assertEqual(updated_cfg["lot_mapping"]["lot_1"]["service_number"], 2)
                    self.assertEqual(updated_cfg["lot_mapping"]["lot_2"]["fallback_service_number"], 2)
                    self.assertEqual(rt.STATE.lot_mapping["lot_1"]["service_number"], 2)
                    self.assertEqual(storage.get_order_data("FP-ACT")["service_number"], 2)
                    self.assertEqual(storage.get_order_data("FP-OTHER")["service_number"], 3)
                    self.assertEqual(rt.STATE.waiting_for_link["FP-WAIT"]["service_number"], 2)
                    self.assertEqual(rt.UI.panel_balance_cache["timestamp"], 0.0)
                    mock_open_card.assert_called_once_with(555, 2)

                    with (
                        mock.patch.object(
                            db_orders,
                            "rename_orders_service_number",
                            side_effect=sqlite3.OperationalError("simulated lock"),
                        ),
                        mock.patch.object(panels, "_repeat_ui_input_flow") as mock_repeat,
                    ):
                        msg_back = types.SimpleNamespace(text="4", chat=types.SimpleNamespace(id=555))
                        panels.process_apinum_change(msg_back, 2)

                        mock_repeat.assert_called_once()
                        rolled_back = storage.load_config()
                        self.assertIn("2", rolled_back["services"])
                        self.assertNotIn("4", rolled_back["services"])
                        self.assertEqual(rolled_back["lot_mapping"]["lot_1"]["service_number"], 2)
                        self.assertEqual(rt.STATE.lot_mapping["lot_1"]["service_number"], 2)
        finally:
            rt.STATE.config.clear()
            rt.STATE.config.update(orig_cfg)
            rt.STATE.lot_mapping.clear()
            rt.STATE.lot_mapping.update(orig_lots)
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_waiting)
            rt.UI.panel_balance_cache.clear()
            rt.UI.panel_balance_cache.update(orig_cache)

    def test_telemetry_guest_7d_ui_uses_current_version_and_shows_remaining_time(self):
        fake_bot, calls = _make_fake_bot()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "autosmm.db"
            cfg_path = base / "auto_lots.json"
            bak_path = base / "auto_lots.json.bak"
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.STATE, "bot", fake_bot),
            ):
                refuse_text = tg_telemetry._build_telemetry_refuse_text()
                self.assertIn("7 дней без телеметрии", refuse_text)
                self.assertIn("48ч", refuse_text)
                self.assertIn("12ч", refuse_text)
                self.assertIn(f"AutoSMM v{rt.VERSION}", refuse_text)
                self.assertNotIn("0.0.9", refuse_text)

                tg_telemetry.telemetry_guest_7d_callback(_make_call(chat_id=7123, data="asmm:telemetry_guest_7d"))
                self.assertEqual(len(calls["edits"]), 1)
                edit_text = calls["edits"][0][2]
                self.assertIn("7 дней без телеметрии", edit_text)
                self.assertIn(f"AutoSMM v{rt.VERSION}", edit_text)
                self.assertNotIn("0.0.9", edit_text)

                menu_text, _kb = settings.build_main_menu_text_and_kb({"lot_mapping": {}, "services": {}})
                self.assertIn("Гостевой режим:", menu_text)
                self.assertIn("осталось", menu_text)


class TgUiHardeningTests(unittest.TestCase):
    def test_html_helper_renders_zero_and_skips_none(self):
        from src.tg import common as tg_common

        self.assertEqual(tg_common.h(0), "0")
        self.assertEqual(tg_common.h(None), "")

    def test_message_not_modified_error_is_suppressed_without_duplicate_send(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import analytics as tg_analytics
        from src.tg import common as tg_common

        class _NotModifiedExc(Exception):
            pass

        sent = []
        fake_bot = SimpleNamespace(
            edit_message_text=mock.MagicMock(
                side_effect=_NotModifiedExc("Bad Request: message is not modified")
            ),
            send_message=lambda *a, **kw: sent.append((a, kw)),
        )
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            res = tg_common._safe_edit_message_text("hello", 10, 20)
            self.assertIsNone(res)
            self.assertEqual(sent, [])

            call = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data="asmm:stats_7d",
            )
            with (
                mock.patch.object(tg_analytics, "_safe_answer_callback"),
                mock.patch.object(tg_analytics.analytics, "format_analytics", return_value="<b>0</b>"),
            ):
                tg_analytics.analytics_period(call)
            self.assertEqual(sent, [])
        finally:
            rt.STATE.bot = orig_bot

    def test_guarded_step_handler_blocks_different_user_in_group_chat(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import common as tg_common

        registered = []
        invoked = []

        fake_bot = SimpleNamespace(
            register_next_step_handler=lambda msg, fn: registered.append(fn)
        )
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            prompt_msg = SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=5)
            with mock.patch.object(tg_common, "_is_authorized_tg_user", return_value=True):
                tg_common._register_guarded_step_handler(
                    prompt_msg,
                    lambda msg: invoked.append(msg.from_user.id),
                    expected_user_id=1001,
                )
                self.assertEqual(len(registered), 1)
                wrong_user_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=-100),
                    from_user=SimpleNamespace(id=2002),
                    text="hijack",
                )
                right_user_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=-100),
                    from_user=SimpleNamespace(id=1001),
                    text="ok",
                )
                registered[0](wrong_user_msg)
                self.assertEqual(invoked, [])
                registered[-1](right_user_msg)
                self.assertEqual(invoked, [1001])
        finally:
            rt.STATE.bot = orig_bot

    def test_non_text_media_and_invalid_numeric_inputs_do_not_crash(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import lot_editor as tg_lot_editor
        from src.tg import panels as tg_panels
        from src.tg import settings as tg_settings
        from src.tg import templates as tg_templates

        sent = []
        fake_bot = SimpleNamespace(
            send_message=lambda cid, txt, **kw: sent.append(txt),
            clear_step_handler_by_chat_id=lambda cid: None,
            register_next_step_handler=lambda *a, **kw: None,
        )
        orig_bot = rt.STATE.bot
        orig_lot_states = dict(rt.UI.lot_input_states)
        orig_ui_states = dict(rt.UI.ui_input_states)
        try:
            rt.STATE.bot = fake_bot
            rt.UI.lot_input_states.clear()
            rt.UI.ui_input_states.clear()
            media_msg = SimpleNamespace(
                chat=SimpleNamespace(id=555),
                from_user=SimpleNamespace(id=42),
                text=None,
                message_id=9,
            )
            with mock.patch.object(tg_lot_editor, "load_config", return_value={"lot_mapping": {}, "services": {}}):
                tg_lot_editor.process_new_lot_id_step(media_msg)
                self.assertIsNone(tg_lot_editor._parse_int_or_repeat(media_msg, "err", min_value=1))
                zero_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=555),
                    from_user=SimpleNamespace(id=42),
                    text="0",
                    message_id=10,
                )
                neg_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=555),
                    from_user=SimpleNamespace(id=42),
                    text="-5",
                    message_id=11,
                )
                self.assertIsNone(tg_lot_editor._parse_int_or_repeat(zero_msg, "err", min_value=1))
                self.assertIsNone(tg_lot_editor._parse_int_or_repeat(neg_msg, "err", min_value=1))

            with mock.patch.object(tg_panels, "load_config", return_value={"services": {"1": {}}}):
                tg_panels.process_apiurl_change(media_msg, 1)
            tg_settings.process_add_website(media_msg)
            tg_templates.process_template_text_change(media_msg, "after_payment")
            self.assertGreaterEqual(len(sent), 1)
        finally:
            rt.STATE.bot = orig_bot
            rt.UI.lot_input_states.clear()
            rt.UI.lot_input_states.update(orig_lot_states)
            rt.UI.ui_input_states.clear()
            rt.UI.ui_input_states.update(orig_ui_states)

    def test_apply_lot_field_update_preserves_target_after_reindex(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import lot_editor as tg_lot_editor

        cfg = {
            "lot_mapping": {
                "lot_3": {"funpay_name": "Target", "id_yslygi": 10},
                "lot_1": {"funpay_name": "First", "id_yslygi": 5},
            },
            "services": {},
        }
        opened = []

        def _reindex(target_cfg, **_kwargs):
            lot_mapping = target_cfg["lot_mapping"]
            target = lot_mapping["lot_3"]
            first = lot_mapping["lot_1"]
            lot_mapping.clear()
            lot_mapping["lot_1"] = first
            lot_mapping["lot_2"] = target

        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = SimpleNamespace(send_message=lambda *a, **kw: None)
            msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="99")
            with (
                mock.patch.object(tg_lot_editor, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_editor, "save_config"),
                mock.patch.object(tg_lot_editor, "reindex_lots", side_effect=_reindex),
                mock.patch.object(tg_lot_editor, "_show_lot_card", side_effect=lambda cid, lk, **kw: opened.append(lk)),
            ):
                tg_lot_editor._apply_lot_field_update(msg, "lot_3", "id_yslygi", 99, "ok")
            self.assertEqual(opened, ["lot_2"])
        finally:
            rt.STATE.bot = orig_bot

    def test_cycle_link_fmt_preserves_search_back_callback_and_long_website_callbacks_fit_64_bytes(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import lot_editor as tg_lot_editor
        from src.tg import settings as tg_settings

        long_domain = ("very-long-subdomain-part-" * 3) + "example.com"
        cfg = {
            "lot_mapping": {"lot_1": {"funpay_name": "L", "id_yslygi": 1, "link_format": "full"}},
            "services": {},
            "allowed_websites": [long_domain],
        }
        edited_markups = []
        fake_bot = SimpleNamespace(
            edit_message_text=lambda txt, cid, mid, **kw: edited_markups.append(kw.get("reply_markup")),
            send_message=lambda cid, txt, **kw: edited_markups.append(kw.get("reply_markup")),
            clear_step_handler_by_chat_id=lambda cid: None,
        )
        orig_bot = rt.STATE.bot
        orig_tokens = dict(rt.UI.callback_tokens)
        orig_card_ctx = dict(rt.UI.lot_card_context)
        try:
            rt.STATE.bot = fake_bot
            rt.UI.lot_card_context[10] = {
                "lot_key": "lot_1",
                "back_callback": "asmm:search_results_back",
                "back_label": "◀️ Назад",
            }
            fmt_rev = tg_lot_editor.lot_mapping_revision(cfg["lot_mapping"])
            call_fmt = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data=f"asmm:cycle_link_fmt_lot_1:{fmt_rev}",
            )
            rendered_back = []
            with (
                mock.patch.object(tg_lot_editor, "_safe_answer_callback"),
                mock.patch.object(tg_lot_editor, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_editor, "save_config"),
                mock.patch.object(
                    tg_lot_editor,
                    "_show_lot_card",
                    side_effect=lambda c, lk, mid=None, **kw: rendered_back.append(kw.get("back_callback")),
                ),
            ):
                tg_lot_editor.cycle_link_fmt_callback(call_fmt)
            self.assertEqual(rendered_back, ["asmm:search_results_back"])

            call_sites = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data="asmm:show_allowed_websites_list",
            )
            with (
                mock.patch.object(tg_settings, "_safe_answer_callback"),
                mock.patch.object(tg_settings, "load_valid_links", return_value=list(cfg["allowed_websites"])),
            ):
                tg_settings.show_allowed_websites_list(call_sites)

            markup = edited_markups[-1]
            delete_cb = None
            for row in getattr(markup, "keyboard", []):
                for btn in row:
                    cb = getattr(btn, "callback_data", "") or ""
                    self.assertLessEqual(len(cb.encode("utf-8")), 64)
                    if cb.startswith("asmm:delete_website_"):
                        delete_cb = cb
            self.assertIsNotNone(delete_cb)

            call_prompt = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data=delete_cb,
            )
            with (
                mock.patch.object(tg_settings, "_safe_answer_callback"),
                mock.patch.object(tg_settings, "load_valid_links", return_value=list(cfg["allowed_websites"])),
            ):
                tg_settings.remove_website_prompt(call_prompt)
            confirm_cb = None
            for row in getattr(edited_markups[-1], "keyboard", []):
                for btn in row:
                    cb = getattr(btn, "callback_data", "") or ""
                    self.assertLessEqual(len(cb.encode("utf-8")), 64)
                    if cb.startswith("asmm:confirm_delete_website_"):
                        confirm_cb = cb
            self.assertIsNotNone(confirm_cb)

            call_confirm = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data=confirm_cb,
            )
            saved_links = []
            with (
                mock.patch.object(tg_settings, "_safe_answer_callback"),
                mock.patch.object(tg_settings, "load_valid_links", return_value=list(cfg["allowed_websites"])),
                mock.patch.object(
                    tg_settings,
                    "save_valid_links",
                    side_effect=lambda links: saved_links.append(list(links)) or True,
                ),
            ):
                tg_settings.confirm_delete_website_callback(call_confirm)
            self.assertEqual(saved_links, [[]])
        finally:
            rt.STATE.bot = orig_bot
            rt.UI.callback_tokens.clear()
            rt.UI.callback_tokens.update(orig_tokens)
            rt.UI.lot_card_context.clear()
            rt.UI.lot_card_context.update(orig_card_ctx)

    def test_panels_accept_local_urls_skip_placeholder_and_parse_comma_balance(self):
        from unittest import mock

        from src.core import panel_http
        from src.tg import panels as tg_panels

        for local_url in (
            "https://127.0.0.1/api/v2",
            "https://192.168.1.10/api/v2",
            "https://[::1]:8443/api/v2",
            "https://panel.local/api/v2",
        ):
            self.assertEqual(tg_panels.normalize_api_url(local_url), local_url)

        cfg = {
            "services": {
                "1": {"api_url": "https://example.com/api/v2", "api_key": "YOUR_API_KEY"},
                "2": {"api_url": "https://panel.local/api/v2", "api_key": "LIVEKEY123"},
            }
        }
        tg_panels._invalidate_balance_cache()
        with (
            mock.patch.object(
                panel_http.requests,
                "post",
                return_value=mock.MagicMock(
                    status_code=200,
                    json=lambda: {"balance": "123,45", "currency": ""},
                ),
            ) as post_mock,
        ):
            _updated, combined_text = tg_panels.core_panel_balances.refresh_panel_balances_sync(
                cfg,
                timeout=6,
                force=False,
                max_age_seconds=tg_panels.PANEL_BALANCE_CACHE_TTL_SECONDS,
                api_json_fn=tg_panels._panel_api_json,
            )
            self.assertEqual(post_mock.call_count, 1)
            self.assertIn("частично недоступно", combined_text)

            payload_real = tg_panels._get_service_balance_payload(2, cfg["services"]["2"])
            self.assertTrue(payload_real["ok"])
            self.assertEqual(payload_real["currency"], "RUB")
            self.assertAlmostEqual(payload_real["balance_value"], 123.45)

            tg_panels._invalidate_balance_cache()
            _updated, single_text = tg_panels.core_panel_balances.refresh_panel_balances_sync(
                {"services": {"2": cfg["services"]["2"]}},
                timeout=6,
                force=False,
                max_age_seconds=tg_panels.PANEL_BALANCE_CACHE_TTL_SECONDS,
                api_json_fn=tg_panels._panel_api_json,
            )
            self.assertEqual(post_mock.call_count, 3)
            self.assertIn("123.45", single_text)

    def test_invalid_website_repeats_prompt_without_clearing_state(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import settings as tg_settings

        repeated = []
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = SimpleNamespace(
                send_message=lambda *a, **kw: None,
                edit_message_text=lambda *a, **kw: None,
                clear_step_handler_by_chat_id=lambda cid: None,
                register_next_step_handler=lambda *a, **kw: None,
            )
            bad_site_msg = SimpleNamespace(
                chat=SimpleNamespace(id=10),
                from_user=SimpleNamespace(id=42),
                text="not valid!",
            )
            with (
                mock.patch.object(tg_settings, "load_valid_links", return_value=[]),
                mock.patch.object(
                    tg_settings,
                    "_repeat_ui_input_flow",
                    side_effect=lambda *a, **kw: repeated.append(a[1]),
                ),
            ):
                tg_settings.process_add_website(bad_site_msg)
            self.assertEqual(len(repeated), 1)
        finally:
            rt.STATE.bot = orig_bot

    def test_tg_handlers_masking_escaping_truncation_locks_and_null_message_guards(self):
        import threading
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.storage import storage
        from src.tg import (
            analytics as tg_analytics,
        )
        from src.tg import (
            common as tg_common,
        )
        from src.tg import (
            files as tg_files,
        )
        from src.tg import (
            lot_editor as tg_lot_editor,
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

        def _is_lock_free(lock_obj) -> bool:
            probed = threading.Event()
            acquired = False

            def _probe() -> None:
                nonlocal acquired
                try:
                    acquired = lock_obj.acquire(blocking=False)
                    if acquired:
                        lock_obj.release()
                finally:
                    probed.set()

            threading.Thread(target=_probe, daemon=True).start()
            if not probed.wait(timeout=5.0):
                raise AssertionError("Timed out waiting for cross-thread lock probe")
            return acquired

        orig_bot = rt.STATE.bot
        orig_cardinal = rt.STATE.cardinal_instance
        sent_messages = []
        edited_messages = []
        answered = []
        sent_docs = []
        cleared_steps = []
        registered_steps = []
        try:
            rt.STATE.bot = SimpleNamespace(
                send_message=lambda cid, text, **kw: sent_messages.append((cid, text, kw))
                or SimpleNamespace(chat=SimpleNamespace(id=cid), message_id=999),
                edit_message_text=lambda text, cid, mid, **kw: edited_messages.append((cid, mid, text, kw)),
                answer_callback_query=lambda call_id, text=None, **kw: answered.append((call_id, text)),
                send_document=lambda cid, f, **kw: sent_docs.append((cid, f, kw)),
                clear_step_handler_by_chat_id=lambda cid: cleared_steps.append(cid),
                register_next_step_handler=lambda msg, fn, *a, **kw: registered_steps.append((msg, fn)),
            )

            # 1. mask_api_key across short, medium, and normal lengths.
            self.assertEqual(tg_panels.mask_api_key(""), "не задан")
            self.assertEqual(tg_panels.mask_api_key("abcd"), "......")
            self.assertEqual(tg_panels.mask_api_key("123456"), "1......6")
            self.assertEqual(tg_panels.mask_api_key("LIVEKEY12345"), "LIV......345")

            # 2. Search results HTML truncation respects Telegram 4096-char limit without cutting entities.
            long_term = "<tag> & " + ("x" * 5000)
            rendered_search = tg_lots._format_search_results_text(
                long_term, has_results=True, current_page=1, total_pages=1
            )
            self.assertLessEqual(len(rendered_search), 4096)
            self.assertIn("&lt;tag&gt; &amp;", rendered_search)
            self.assertFalse(rendered_search.rstrip(".").endswith("&am"))

            # 3. process_new_lot_id_step & delete_one_lot (HTML escaping + reindex + error recovery).
            with tempfile.TemporaryDirectory() as tmp:
                orig_cfg_path = rt.PATHS.config_path
                try:
                    rt.PATHS.config_path = str(Path(tmp) / "config.json")
                    storage.save_config({"services": {"1": {"name": "S1"}}, "lot_mapping": {}})
                    fake_lot = SimpleNamespace(fields={"fields[summary][ru]": "<Promo> & Boost"})
                    rt.STATE.cardinal_instance = SimpleNamespace(
                        account=SimpleNamespace(get_lot_fields=lambda lid: fake_lot),
                        telegram=SimpleNamespace(authorized_users={42: {}}, set_state=lambda *a, **k: None, clear_state=lambda *a, **k: None),
                    )
                    bad_id_msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="0")
                    with mock.patch.object(tg_lot_editor, "_repeat_ui_input_flow") as repeat_mock:
                        tg_lot_editor.process_new_lot_id_step(bad_id_msg)
                        repeat_mock.assert_called_once()

                    ok_id_msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="12345")
                    tg_lot_editor.process_new_lot_id_step(ok_id_msg)
                    saved_lots = storage.load_config()["lot_mapping"]
                    self.assertIn("lot_1", saved_lots)
                    self.assertIn("&lt;Promo&gt; &amp; Boost", sent_messages[-1][1])
                    self.assertEqual(sent_messages[-1][2].get("parse_mode"), "HTML")

                    # delete_one_lot removes existing lot cleanly and reports missing lot safely.
                    del_call = SimpleNamespace(id="cb1", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42))
                    tg_lots.delete_one_lot(del_call, "lot_1")
                    self.assertEqual(storage.load_config()["lot_mapping"], {})
                    self.assertIn("удалён", edited_messages[-1][2])
                    tg_lots.delete_one_lot(del_call, "<missing>")
                    self.assertIn("&lt;missing&gt;", edited_messages[-1][2])

                    # 4. cycle_link_fmt_callback & process_add_service / process_delete_service lock release before TG I/O.
                    storage.save_config(
                        {
                            "services": {"1": {"name": "P1", "api_url": "https://p.example/api/v2", "api_key": "SECRET123456"}},
                            "lot_mapping": {"lot_1": {"name": "L1", "service_id": 1, "quantity": 10, "service_number": 1}},
                        }
                    )
                    fmt_lock_free = []
                    fmt_rev = tg_lot_editor.lot_mapping_revision(storage.load_config()["lot_mapping"])
                    with mock.patch.object(
                        tg_lot_editor, "_show_lot_card", side_effect=lambda *a, **kw: fmt_lock_free.append(_is_lock_free(tg_lot_editor.CONFIG_LOCK))
                    ):
                        tg_lot_editor.cycle_link_fmt_callback(
                            SimpleNamespace(
                                id="cbfmt",
                                data=f"asmm:cycle_link_fmt_lot_1:{fmt_rev}",
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                    self.assertEqual(fmt_lock_free, [True])
                    self.assertEqual(storage.load_config()["lot_mapping"]["lot_1"]["link_format"], "clean_username")

                    dup_lock_free = []
                    with mock.patch.object(
                        tg_panels, "_repeat_ui_input_flow", side_effect=lambda *a, **kw: dup_lock_free.append(_is_lock_free(tg_panels.CONFIG_LOCK))
                    ):
                        tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="1"))
                        tg_panels.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="99"))
                    self.assertEqual(dup_lock_free, [True, True])

                    with mock.patch.object(tg_panels.core_panel_balances, "schedule_panel_balances_refresh"):
                        tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        self.assertIn("2", storage.load_config()["services"])
                        tg_panels.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        self.assertIn("2", storage.load_config()["services"])
                        delete_prompt_kb = sent_messages[-1][2]["reply_markup"]
                        confirm_cb = next(
                            btn.callback_data
                            for row in delete_prompt_kb.keyboard
                            for btn in row
                            if btn.callback_data.startswith("asmm:confirm_delete_service_2:")
                        )
                        # Unsigned legacy callback must be rejected.
                        tg_panels.confirm_delete_service_callback(
                            SimpleNamespace(
                                id="cbdel_legacy",
                                data="asmm:confirm_delete_service_2",
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                        self.assertIn("2", storage.load_config()["services"])

                        tg_panels.confirm_delete_service_callback(
                            SimpleNamespace(
                                id="cbdel2",
                                data=confirm_cb,
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                        self.assertNotIn("2", storage.load_config()["services"])

                        # Re-adding panel #2 creates a brand-new panel_uid; stale confirm_cb must NOT delete it.
                        tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        self.assertIn("2", storage.load_config()["services"])
                        tg_panels.confirm_delete_service_callback(
                            SimpleNamespace(
                                id="cbdel_stale",
                                data=confirm_cb,
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                        self.assertIn("2", storage.load_config()["services"])

                        # Deleting panel with active pending + waiting_link orders warns and transitions pending orders.
                        cfg_now = storage.load_config()
                        uid_2 = cfg_now["services"]["2"]["panel_uid"]
                        db_orders.upsert_order(
                            10,
                            "FP-DEL-PEND",
                            7001,
                            "pending",
                            50.0,
                            "https://t.me/test",
                            100,
                            2,
                            funpay_status="open",
                            panel_uid=uid_2,
                        )
                        with rt.STATE.context_lock:
                            rt.STATE.waiting_for_link["FP-DEL-WAIT"] = {"service_number": 2, "panel_uid": uid_2}
                        tg_panels.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        warn_text = sent_messages[-1][1]
                        self.assertIn("в работе (pending)", warn_text)
                        self.assertIn("ожидают ссылку", warn_text)
                        confirm_cb_2 = next(
                            btn.callback_data
                            for row in sent_messages[-1][2]["reply_markup"].keyboard
                            for btn in row
                            if btn.callback_data.startswith("asmm:confirm_delete_service_2:")
                        )
                        with mock.patch.object(tg_panels, "_send_manual_check_alert_once") as alert_mock:
                            tg_panels.confirm_delete_service_callback(
                                SimpleNamespace(
                                    id="cbdel_active",
                                    data=confirm_cb_2,
                                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                    from_user=SimpleNamespace(id=42),
                                )
                            )
                        self.assertNotIn("2", storage.load_config()["services"])
                        stopped_order = db_orders.get_order("FP-DEL-PEND")
                        self.assertEqual(stopped_order["status"], "unknown")
                        self.assertEqual(stopped_order["status_stop_reason"], "panel_deleted")
                        alert_mock.assert_called_once()
                        with rt.STATE.context_lock:
                            rt.STATE.waiting_for_link.pop("FP-DEL-WAIT", None)

                    # 5. add_website & _delete_allowed_website_and_refresh serialize config write under lock and do TG I/O outside lock.
                    site_io_lock_free = []
                    with (
                        mock.patch.object(tg_settings, "load_valid_links", return_value=["t.me"]),
                        mock.patch.object(tg_settings, "save_valid_links", return_value=True),
                        mock.patch.object(
                            rt.STATE.bot,
                            "send_message",
                            side_effect=lambda *a, **kw: site_io_lock_free.append(_is_lock_free(tg_settings.CONFIG_LOCK)),
                        ),
                    ):
                        tg_settings.add_website(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42)), "vk.com")
                    with (
                        mock.patch.object(tg_settings, "load_valid_links", return_value=["t.me", "vk.com"]),
                        mock.patch.object(tg_settings, "save_valid_links", return_value=True),
                        mock.patch.object(
                            tg_settings,
                            "show_allowed_websites_list",
                            side_effect=lambda *a, **kw: site_io_lock_free.append(_is_lock_free(tg_settings.CONFIG_LOCK)),
                        ),
                    ):
                        tg_settings._delete_allowed_website_and_refresh(
                            SimpleNamespace(id="cbs", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42)),
                            "vk.com",
                        )
                    self.assertEqual(site_io_lock_free, [True, True])
                finally:
                    rt.PATHS.config_path = orig_cfg_path

            # 6. /chatid@bot step command, zero rejection, and valid chat ID persistence in process_notification_chat_id.
            self.assertEqual(getattr(tg_settings.process_notification_chat_id, "allowed_step_commands", None), ("/chatid",))
            tg_common._set_ui_input_state(
                10,
                "notif_chat_id",
                tg_settings.process_notification_chat_id,
                back_target="back_target",
                initiator_user_id=42,
            )
            fake_msg_user = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="/chatid@my_test_bot")
            with mock.patch.object(tg_settings, "_register_guarded_step_handler", wraps=tg_common._register_guarded_step_handler) as reg_wrap:
                tg_settings.process_notification_chat_id(fake_msg_user)
            self.assertIn("ID этого чата: 10", sent_messages[-1][1])
            reg_wrap.assert_called_once()
            # Underlying step helper exposes allowed_step_commands for /chatid@bot pass-through.
            passed_msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="/chatid@my_test_bot")
            tg_common._register_guarded_step_handler(passed_msg, tg_settings.process_notification_chat_id, expected_user_id=42)
            sent_count_before = len(sent_messages)
            registered_steps[-1][1](passed_msg)
            self.assertEqual(len(sent_messages), sent_count_before + 1)
            self.assertIn("ID этого чата: 10", sent_messages[-1][1])

            with mock.patch.object(tg_settings, "_repeat_ui_input_flow") as rep_chat:
                tg_settings.process_notification_chat_id(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="0"))
                rep_chat.assert_called_once()
            with mock.patch.object(tg_settings, "_update_config_value") as upd_chat:
                tg_settings.process_notification_chat_id(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="-100123456"))
                upd_chat.assert_called_once_with("notification_chat_id", -100123456)

            # 7. full_backup_confirm error escaping + export_errors + call.message is None guards + cancel routing + /autosmm clear_state.
            with tempfile.TemporaryDirectory() as tmp_b:
                dummy_backup = Path(tmp_b) / "backup.json"
                dummy_backup.write_text("{}", encoding="utf-8")
                call_file = SimpleNamespace(id="cbf", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42))
                with (
                    mock.patch.object(tg_files, "_create_full_backup", return_value=str(dummy_backup)),
                    mock.patch.object(tg_files, "files_menu"),
                ):
                    tg_files.full_backup_confirm(call_file)
                self.assertEqual(len(sent_docs), 1)

                with (
                    mock.patch.object(tg_files, "_create_full_backup", return_value=str(dummy_backup)),
                    mock.patch.object(rt.STATE.bot, "send_document", side_effect=RuntimeError("<bad & xml>")),
                    mock.patch.object(tg_files, "files_menu"),
                ):
                    tg_files.full_backup_confirm(call_file)
                self.assertIn("&lt;bad &amp; xml&gt;", sent_messages[-1][1])
                self.assertEqual(sent_messages[-1][2].get("parse_mode"), "HTML")

                with (
                    mock.patch.object(tg_files, "_create_full_backup", side_effect=OSError("disk error")),
                    mock.patch.object(tg_files, "files_menu"),
                ):
                    tg_files.full_backup_confirm(call_file)
                self.assertIn("Не удалось создать бэкап", sent_messages[-1][1])

                with (
                    mock.patch.object(tg_files, "_send_log_file_async") as log_send_mock,
                    mock.patch.object(tg_files, "_render_files_menu") as files_render_mock,
                ):
                    tg_files.export_errors(call_file)
                    log_send_mock.assert_called_once()
                    files_render_mock.assert_called_once()

            null_call = SimpleNamespace(id="cb_null", message=None, from_user=None, data="asmm:ui_input_cancel")
            for fn in (
                tg_common.ui_input_cancel_callback,
                tg_common.ui_input_back_callback,
                tg_analytics._render_analytics,
                tg_files._render_files_menu,
                tg_files.export_errors,
            ):
                fn(null_call)

            nav_api_calls = []
            nav_tpl_calls = []
            with mock.patch.object(tg_common, "_NAVIGATION_PREFIXES", [("api_service_", lambda c, t: nav_api_calls.append(t)), ("template_view_", lambda c, t: nav_tpl_calls.append(t))]):
                tg_common._set_ui_input_state(10, "p1", lambda m: None, back_target="api_service_1", initiator_user_id=42)
                tg_common.ui_input_cancel_callback(SimpleNamespace(id="c1", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42)))
                tg_common._set_ui_input_state(10, "p2", lambda m: None, back_target="asmm:settings", cancel_target="template_view_payment", initiator_user_id=42)
                tg_common.ui_input_cancel_callback(SimpleNamespace(id="c2", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42)))
            self.assertEqual(nav_api_calls, ["api_service_1"])
            self.assertEqual(nav_tpl_calls, ["template_view_payment"])

            cleared_tg_states = []
            rt.STATE.cardinal_instance = SimpleNamespace(
                telegram=SimpleNamespace(clear_state=lambda cid, uid, del_msg=False: cleared_tg_states.append((cid, uid)))
            )
            with mock.patch.object(tg_settings, "_open_main_settings_menu"):
                tg_settings.auto_smm_settings(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42)))
            self.assertIn((10, 42), cleared_tg_states)
        finally:
            tg_common._clear_autosmm_memory_contexts()
            rt.STATE.bot = orig_bot
            rt.STATE.cardinal_instance = orig_cardinal

    def test_safe_answer_callback_passes_show_alert_without_type_error(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import common as tg_common
        from src.tg import settings as tg_settings

        orig_bot = rt.STATE.bot
        calls = []
        try:
            rt.STATE.bot = SimpleNamespace(
                answer_callback_query=lambda call_id, text=None, **kw: calls.append((call_id, text, kw)),
                edit_message_text=lambda *a, **kw: None,
            )
            cb = SimpleNamespace(id="cb-alert", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42))

            tg_common._safe_answer_callback(cb, "plain")
            tg_common._safe_answer_callback(cb, "danger", show_alert=True)
            with (
                mock.patch.object(tg_settings, "reset_valid_links_to_defaults", return_value=False),
                mock.patch.object(tg_settings, "manage_websites"),
            ):
                tg_settings.reset_valid_links_confirm(cb)

            self.assertEqual(calls[0], ("cb-alert", "plain", {}))
            self.assertEqual(calls[1], ("cb-alert", "danger", {"show_alert": True}))
            self.assertEqual(calls[2][0], "cb-alert")
            self.assertEqual(calls[2][2], {"show_alert": True})
        finally:
            rt.STATE.bot = orig_bot

    def test_callback_handlers_tolerate_missing_message_or_data(self):
        from src.tg import lots as tg_lots

        fake_bot, calls = _make_fake_bot()
        null_call = types.SimpleNamespace(id="cb-none", message=None, from_user=None, data=None)
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            templates.edit_messages_menu(null_call)
            templates.template_view_callback(null_call)
            tg_lots.page_navigation(null_call)
            files.full_autosmm_delete_confirm(null_call)
            panels.api_settings_menu(null_call)
            with mock.patch.object(settings, "_update_config_value") as update_mock:
                settings.use_current_chat_for_notifications(null_call)
                update_mock.assert_not_called()

            self.assertEqual(calls["messages"], [])
            self.assertEqual(calls["edits"], [])
            self.assertGreaterEqual(len(calls["answers"]), 5)
        finally:
            rt.STATE.bot = orig_bot

    def test_panels_menu_and_card_html_escape_service_name(self):
        panel_cfg = {"services": {"1": {"name": "SMM & <Top>", "api_url": "https://p.example/api/v2", "api_key": "secret123"}}}
        with mock.patch.object(
            panels.core_panel_balances,
            "get_cached_service_balance",
            return_value={"status_emoji": "✅", "balance_text": "100 ₽"},
        ):
            menu_text, _kb = panels.render_api_menu(panel_cfg, use_cache_only=True)
            card_text, _kb2 = panels.render_api_service_card(panel_cfg, 1, use_cache_only=True)
        self.assertIn("SMM &amp; &lt;Top&gt;", menu_text)
        self.assertNotIn("<Top>", menu_text)
        self.assertIn("SMM &amp; &lt;Top&gt;", card_text)
        self.assertNotIn("<Top>", card_text)

    def test_auto_smm_delete_restores_running_flag_on_backup_failure(self):
        orig_running = rt.STATE.running
        sent_files = []
        fake_bot = types.SimpleNamespace(send_message=lambda cid, text, **kw: sent_files.append((cid, text)))
        msg = types.SimpleNamespace(chat=types.SimpleNamespace(id=50), from_user=types.SimpleNamespace(id=10))
        try:
            rt.STATE.running = True
            with (
                mock.patch.object(rt.STATE, "bot", fake_bot),
                mock.patch.object(files, "_is_authorized_tg_user", return_value=True),
                mock.patch.object(files, "_create_full_backup", return_value=None),
            ):
                files.auto_smm_delete(msg)
            self.assertTrue(rt.STATE.running)
            self.assertEqual(len(sent_files), 1)
            with (
                mock.patch.object(rt.STATE, "bot", fake_bot),
                mock.patch.object(files, "_is_authorized_tg_user", return_value=True),
                mock.patch.object(files, "_create_full_backup", side_effect=OSError("disk full")),
            ):
                files.auto_smm_delete(msg)
            self.assertTrue(rt.STATE.running)
            self.assertEqual(len(sent_files), 2)
        finally:
            rt.STATE.running = orig_running

    def test_callback_routes_and_navigation_use_clean_asmm_namespace(self):
        import importlib
        import re

        from src.tg import common as tg_common

        stubs = {}
        if "FunPayAPI" not in sys.modules:
            funpay = types.ModuleType("FunPayAPI")
            common = types.ModuleType("FunPayAPI.common")
            utils = types.ModuleType("FunPayAPI.common.utils")
            updater = types.ModuleType("FunPayAPI.updater")
            events = types.ModuleType("FunPayAPI.updater.events")
            enums = types.ModuleType("FunPayAPI.enums")

            class _FakeRegularExpressions:
                ORDER_ID = re.compile(r"#[A-Z0-9]{8}")

            utils.RegularExpressions = _FakeRegularExpressions
            events.NewMessageEvent = type("NewMessageEvent", (), {})
            events.NewOrderEvent = type("NewOrderEvent", (), {})
            events.OrderStatusChangedEvent = type("OrderStatusChangedEvent", (), {})
            enums.OrderStatuses = types.SimpleNamespace(
                PAID="PAID", CLOSED="CLOSED", REFUNDED="REFUNDED", PARTIALLY_REFUNDED="PARTIALLY_REFUNDED"
            )
            enums.MessageTypes = types.SimpleNamespace(
                ORDER_CONFIRMED="ORDER_CONFIRMED",
                ORDER_CONFIRMED_BY_ADMIN="ORDER_CONFIRMED_BY_ADMIN",
                REFUND="REFUND",
                REFUND_BY_ADMIN="REFUND_BY_ADMIN",
                PARTIAL_REFUND="PARTIAL_REFUND",
                ORDER_REOPENED="ORDER_REOPENED",
            )
            common.utils = utils
            updater.events = events
            funpay.common = common
            funpay.updater = updater
            funpay.enums = enums
            stubs = {
                "FunPayAPI": funpay,
                "FunPayAPI.common": common,
                "FunPayAPI.common.utils": utils,
                "FunPayAPI.updater": updater,
                "FunPayAPI.updater.events": events,
                "FunPayAPI.enums": enums,
            }

        orig_plugin = sys.modules.pop("src.plugin", None)
        orig_events = sys.modules.pop("src.core.funpay_events", None)
        try:
            with mock.patch.dict(sys.modules, stubs):
                plugin_mod = importlib.import_module("src.plugin")
                all_routes = [r for r, _ in plugin_mod._EXACT_CALLBACK_ROUTES] + [
                    r for r, _ in plugin_mod._PREFIX_CALLBACK_ROUTES
                ]
                for route in all_routes:
                    self.assertTrue(route.startswith("asmm:"), route)
                    self.assertNotIn("autosmm", route)
                    self.assertLessEqual(len(route.encode("utf-8")), 64, route)
                for route in plugin_mod._TELEMETRY_ALLOWED_CALLBACKS:
                    self.assertTrue(route.startswith("asmm:"), route)
                    self.assertNotIn("autosmm", route)
                for target in tg_common._NAVIGATION_TARGETS:
                    self.assertTrue(target.startswith("asmm:"), target)
                    self.assertNotIn("autosmm", target)
                for prefix, _handler in tg_common._NAVIGATION_PREFIXES:
                    self.assertTrue(prefix.startswith("asmm:"), prefix)
                    self.assertNotIn("autosmm", prefix)
        finally:
            sys.modules.pop("src.plugin", None)
            sys.modules.pop("src.core.funpay_events", None)
            if orig_plugin is not None:
                sys.modules["src.plugin"] = orig_plugin
            if orig_events is not None:
                sys.modules["src.core.funpay_events"] = orig_events

    def test_callback_tokens_lock_uses_ui_context_lock(self):
        from src.tg import common as tg_common

        self.assertIs(tg_common._CALLBACK_TOKENS_LOCK, rt.UI.context_lock)

    def test_render_api_menu_paginates_services(self):
        services = {
            str(i): {"name": f"Panel_{i}", "api_url": f"https://panel{i}.com/api"}
            for i in range(1, 35)
        }
        cfg = {"services": services}
        menu_text, kb = panels.render_api_menu(cfg, use_cache_only=True)
        self.assertIn("стр. 1/5", menu_text)
        self.assertLess(len(menu_text), 4096)
        service_buttons = [b for row in kb.keyboard for b in row if b.callback_data.startswith("asmm:api_service_")]
        self.assertEqual(len(service_buttons), 8)
        nav_callbacks = [b.callback_data for row in kb.keyboard for b in row if "asmm:api_page_" in b.callback_data]
        self.assertIn("asmm:api_page_1", nav_callbacks)

        menu_text1, kb1 = panels.render_api_menu(cfg, use_cache_only=True, page=1)
        self.assertIn("стр. 2/5", menu_text1)
        service_buttons1 = [b for row in kb1.keyboard for b in row if b.callback_data.startswith("asmm:api_service_")]
        self.assertEqual(len(service_buttons1), 8)

    def test_save_valid_links_failure_propagates_to_settings_handlers(self):
        msg = mock.MagicMock()
        msg.chat.id = 123
        fake_bot = mock.MagicMock()
        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch("src.tg.settings.load_valid_links", return_value=[]),
            mock.patch("src.tg.settings.save_valid_links", return_value=False),
        ):
            settings.add_website(msg, "newsite.com")
            fake_bot.send_message.assert_called_once()
            self.assertIn("Ошибка сохранения", fake_bot.send_message.call_args[0][1])

    def test_send_tg_notification_and_order_url_markup(self):
        from src.tg import common as tg_common

        fake_bot = mock.MagicMock()
        with mock.patch.object(rt.STATE, "bot", fake_bot):
            markup = tg_common.build_order_url_markup("https://funpay.com/orders/TEST1/")
            self.assertIsNotNone(markup)
            ok = tg_common.send_tg_notification(123456, "Test alert", reply_markup=markup)
            self.assertTrue(ok)
            fake_bot.send_message.assert_called_once_with(123456, "Test alert", reply_markup=markup)

    def test_api_menu_nav_page_transitions(self):
        call = mock.MagicMock()
        call.data = "asmm:api_page_1"
        call.message.chat.id = 456
        call.message.message_id = 789

        with mock.patch("src.tg.panels._open_api_menu") as mock_open:
            panels._nav_api_page(call, "asmm:api_page_1")
            mock_open.assert_called_once_with(456, message_id=789, force_refresh=False, page=1)

        with mock.patch("src.tg.panels._open_api_menu") as mock_open:
            panels._nav_api_page(call, "asmm:api_page_curr")
            mock_open.assert_not_called()

    def test_step_sender_allowed_fails_closed_when_sender_or_allowlist_missing(self):
        orig_cardinal = rt.STATE.cardinal_instance
        try:
            rt.STATE.cardinal_instance = types.SimpleNamespace(
                telegram=types.SimpleNamespace(authorized_users={})
            )
            no_sender_msg = types.SimpleNamespace(from_user=None, text="hello")
            self.assertFalse(common._is_step_sender_allowed(no_sender_msg, None))
            self.assertFalse(common._is_step_sender_allowed(no_sender_msg, 42))

            unauth_msg = types.SimpleNamespace(from_user=types.SimpleNamespace(id=999), text="hello")
            self.assertFalse(common._is_step_sender_allowed(unauth_msg, None))

            rt.STATE.cardinal_instance = types.SimpleNamespace(
                telegram=types.SimpleNamespace(authorized_users={42: {}})
            )
            auth_msg = types.SimpleNamespace(from_user=types.SimpleNamespace(id=42), text="hello")
            self.assertTrue(common._is_step_sender_allowed(auth_msg, None))
            self.assertTrue(common._is_step_sender_allowed(auth_msg, 42))
            self.assertFalse(common._is_step_sender_allowed(no_sender_msg, None))
        finally:
            rt.STATE.cardinal_instance = orig_cardinal

    def test_ui_context_helpers_tolerate_concurrent_prune_under_lock(self):
        import threading

        orig_bot = rt.STATE.bot
        errors = []
        try:
            rt.STATE.bot = types.SimpleNamespace(
                clear_step_handler_by_chat_id=lambda cid: None,
                send_message=lambda *a, **kw: None,
                edit_message_text=lambda *a, **kw: None,
                register_next_step_handler=lambda *a, **kw: None,
            )

            def writer(worker_id: int) -> None:
                try:
                    for step in range(40):
                        cid = (worker_id * 100) + step
                        common._set_lot_card_context(cid, f"lot_{step}", "back", "Назад")
                        common._set_lot_input_state(cid, f"lot_{step}", "name", "prompt", lambda m: None)
                        common._set_ui_input_state(cid, "prompt", lambda m: None)
                        common._get_lot_card_context(cid)
                        common._get_lot_input_state(cid)
                        common._get_ui_input_state(cid)
                        common._set_delete_confirm_grace(cid, 30)
                        common._is_delete_confirm_grace_active(cid)
                        common._clear_navigation_states(cid)
                except Exception as exc:
                    errors.append(exc)

            def pruner() -> None:
                try:
                    for _ in range(40):
                        rt.prune_stale_contexts(now_ts=1e12, max_ui_age_seconds=60)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(idx,)) for idx in range(4)]
            threads.append(threading.Thread(target=pruner))
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(errors, [])
        finally:
            common._clear_autosmm_memory_contexts()
            rt.STATE.bot = orig_bot


def test_large_backup_stays_local_instead_of_sending_an_unrestorable_document(tmp_path, monkeypatch):
    from src.tg import files as tg_files

    backup = tmp_path / "large.json"
    backup.write_text('{"some": "data"}', encoding="utf-8")
    bot, calls = _make_fake_bot()
    monkeypatch.setattr(rt.STATE, "bot", bot)
    monkeypatch.setattr(tg_files, "MAX_BACKUP_UPLOAD_BYTES", 8)
    monkeypatch.setattr(tg_files, "_create_full_backup", lambda **kwargs: str(backup))

    tg_files.full_backup_confirm(_make_call())

    assert not calls["documents"]
    assert "large.json" in calls["messages"][-1][1]
    assert backup.exists()


def test_delete_confirmation_rejects_reindexed_lot(monkeypatch):
    from src.tg import lot_editor, lots

    bot, calls = _make_fake_bot()
    monkeypatch.setattr(rt.STATE, "bot", bot)
    storage.save_config({"lot_mapping": {f"lot_{i}": {"name": name} for i, name in enumerate("ABC", start=1)}})
    lot_editor._show_lot_card(1001, "lot_2", message_id=55)
    original_markup = calls["edits"][-1][3]["reply_markup"]
    delete = next(b.callback_data for row in original_markup.keyboard for b in row if b.callback_data.startswith("asmm:delete_one_lot_"))
    lots.delete_one_lot_callback(_make_call(data=delete))
    confirm_markup = calls["edits"][-1][3]["reply_markup"]
    confirm = next(b.callback_data for row in confirm_markup.keyboard for b in row if b.callback_data.startswith("asmm:confirm_delete_one_lot_"))
    assert lots.delete_one_lot(_make_call(), "lot_1")

    lots.confirm_delete_one_lot_callback(_make_call(data=confirm))

    assert [lot["name"] for lot in storage.load_config()["lot_mapping"].values()] == ["B", "C"]


def test_dead_letter_menu_requeue_and_clear_callbacks(tmp_path, monkeypatch):
    from src import plugin
    from src.storage import db_inbox
    from src.tg import files as tg_files

    db_path = tmp_path / "autosmm.db"
    db.init_db(str(db_path))
    bot, calls = _make_fake_bot()
    monkeypatch.setattr(rt.PATHS, "db_path", str(db_path))
    monkeypatch.setattr(rt.STATE, "bot", bot)
    monkeypatch.setattr(rt.STATE, "running", False)
    monkeypatch.setattr(rt.STATE, "cardinal_instance", None)

    db_inbox.enqueue_inbox_event("new_order:DL-1", "new_order", {"id": "DL-1"})
    for _ in range(db_inbox.MAX_INBOX_ATTEMPTS):
        db_inbox.record_inbox_event_failure("new_order:DL-1", "network timeout")

    tg_files.inbox_dead_letters_menu(_make_call(data="asmm:inbox_dead_letters"))
    edit_text = calls["edits"][-1][2]
    edit_kb = calls["edits"][-1][3]["reply_markup"]
    cb_datas = [btn.callback_data for row in edit_kb.keyboard for btn in row]
    assert "new_order:DL-1" in edit_text
    assert "network timeout" in edit_text
    assert "asmm:inbox_requeue_all" in cb_datas
    assert "asmm:inbox_clear_dead" in cb_datas

    tg_files.inbox_requeue_all_callback(_make_call(data="asmm:inbox_requeue_all"))
    assert "Возвращено в очередь: 1" in str(calls["answers"][-1][1])
    assert db_inbox.list_dead_letter_inbox_events() == []
    assert len(db_inbox.list_pending_inbox_events()) == 1

    db_inbox.enqueue_inbox_event("buyer_msg:DL-2", "buyer_msg", {"id": "DL-2", "text": "hi"})
    for _ in range(db_inbox.MAX_INBOX_ATTEMPTS):
        db_inbox.record_inbox_event_failure("buyer_msg:DL-2", "bad payload")

    tg_files.inbox_clear_dead_callback(_make_call(data="asmm:inbox_clear_dead"))
    assert "Удалено из dead_letter: 1" in str(calls["answers"][-1][1])
    assert db_inbox.list_dead_letter_inbox_events() == []

    registered_routes = {route for route, _handler in plugin._EXACT_CALLBACK_ROUTES}
    assert {
        "asmm:inbox_dead_letters",
        "asmm:inbox_requeue_all",
        "asmm:inbox_clear_dead",
    } <= registered_routes


if __name__ == "__main__":
    unittest.main()
