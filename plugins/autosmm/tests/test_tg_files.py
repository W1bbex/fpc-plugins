import importlib.util
import logging
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest import mock

import pytest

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
from src.storage import db, storage  # noqa: E402
from src.tg import analytics as tg_analytics  # noqa: E402
from src.tg import common, files, panels, settings  # noqa: E402
from src.tg import telemetry as tg_telemetry  # noqa: E402


def teardown_module() -> None:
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



class TgFilesAndPanelsTests:
    def test_delete_orders_data_wipes_orders_and_preserves_kv_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.upsert_order_data(1, "FP1", 99, "pending", 10.0, "https://t.me/test", 50, 1)
                storage.update_state_fields(telemetry_consent=True)
                deleted = storage.delete_orders_data()

                assert deleted == 1
                assert storage.load_orders_data() == []
                assert storage.load_autosmm_state().get("telemetry_consent")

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
                     mock.patch.object(files, "create_full_backup", return_value=str(backup_path)):
                    patchers = [mock.patch.object(rt.PATHS, attr, str(path)) for attr, path in targets.items()]
                    for patcher in patchers:
                        patcher.start()
                    try:
                        files.auto_smm_delete(types.SimpleNamespace(chat=types.SimpleNamespace(id=321)))
                    finally:
                        for patcher in patchers:
                            patcher.stop()

                assert not rt.STATE.running
                assert rt.STATE.waiting_for_link == {}
                for path in targets.values():
                    assert not path.exists(), f"{path.name} should have been removed"
                assert len(calls["documents"]) == 1
                assert "emergency_backup.json" in calls["messages"][-1][1]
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
                 mock.patch.object(files, "create_full_backup", return_value=None):
                files.auto_smm_delete(types.SimpleNamespace(chat=types.SimpleNamespace(id=321)))

            assert cfg_path.exists()
            assert "Очистка отменена" in calls["messages"][-1][1]

    def test_panels_url_normalization_and_balance_cache_invalidation(self):
        assert panels.normalize_api_url("smmway.ru") == "https://smmway.ru/api/v2"
        assert panels.normalize_api_url("[panel](http://www.example.com/custom/api/v2/extra)") == "https://example.com/api/v2"
        with pytest.raises(ValueError):
            panels.normalize_api_url("")
        assert panels.normalize_api_url("localhost") == "https://localhost/api/v2"

        orig_cache = dict(rt.UI.panel_balance_cache)
        try:
            rt.UI.panel_balance_cache["timestamp"] = 123456.0
            rt.UI.panel_balance_cache["text"] = "500 ₽"
            panels._invalidate_balance_cache()
            assert rt.UI.panel_balance_cache["timestamp"] == 0.0
            assert rt.UI.panel_balance_cache["text"] == "недоступно"
        finally:
            rt.UI.panel_balance_cache.clear()
            rt.UI.panel_balance_cache.update(orig_cache)

    def test_settings_registers_navigation_targets(self):
        assert "asmm:return_to_settings" in common._NAVIGATION_TARGETS
        assert "asmm:misc_settings" in common._NAVIGATION_TARGETS
        assert "asmm:edit_messages" in common._NAVIGATION_TARGETS
        assert "asmm:manage_websites" in common._NAVIGATION_TARGETS
        assert "asmm:links_menu" in common._NAVIGATION_TARGETS
        assert "asmm:seller_notifications_settings" in common._NAVIGATION_TARGETS
        assert "asmm:files_menu" in common._NAVIGATION_TARGETS

    def test_settings_builds_analytics_keyboard_and_parses_period_callbacks(self):
        from types import SimpleNamespace

        assert tg_analytics._parse_analytics_period(SimpleNamespace(data="asmm:analytics_period_week"), "asmm:analytics_period_") == "week"
        assert tg_analytics._parse_analytics_period(SimpleNamespace(data="asmm:analytics_period_month"), "asmm:analytics_period_") == "month"
        assert tg_analytics._parse_analytics_period(SimpleNamespace(data="asmm:analytics_period_all"), "asmm:analytics_period_") == "all"
        assert tg_analytics._parse_analytics_period(SimpleNamespace(data="unknown"), "asmm:analytics_period_") == "day"
        kb = tg_analytics.build_analytics_keyboard("7d", "more")
        assert kb is not None
        callbacks = [btn.callback_data for row in kb.keyboard for btn in row]
        assert "asmm:analytics_less_week" in callbacks
        assert "asmm:return_to_settings" in callbacks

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
                        mock.patch.object(plugin, "recover_buyer_flow_runtime"),
                        mock.patch.object(rt.STATE, "bot", fake_cardinal.telegram.bot),
                    ):
                        plugin.start_runtime(fake_cardinal)
                    assert spawned_targets[0] is plugin.start_order_checking
                    assert [getattr(target, "__name__", None) for target in spawned_targets] == ["start_order_checking"] + ["_shard_worker_loop"] * funpay_events._EVENT_WORKER_COUNT
                    assert not hasattr(plugin, "start_auto_lots_sender")
                    assert not hasattr(rt, "AUTO_LOTS_SEND_THREAD")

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
                    assert bg_started.wait(timeout=1.0)

                    plugin.stop_runtime()
                    assert rt.STATE.stop_event.is_set()
                    assert not bg_thread.is_alive()
                    assert join_events == [("bg_done", True)]
                    assert fh.stream is None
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
                assert not (tmp_root / "storage").exists()
                assert mod.CARDINAL_ROOT == tmp_root.resolve()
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
            assert removed >= 1
            assert 999001 not in rt.UI.ui_input_states
            assert 999002 in rt.UI.ui_input_states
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
        from src.tg import websites

        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch.object(websites, "is_delete_confirm_grace_active", return_value=False),
        ):
            settings.remove_website_prompt(call)

        assert len(calls["edits"]) == 1
        chat_id, msg_id, text_html, kwargs = calls["edits"][0]
        assert (chat_id, msg_id) == (555, 88)
        assert "sub.example.com" in text_html
        assert kwargs.get("parse_mode") == "HTML"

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
                    assert "1" not in updated_cfg["services"]
                    assert "2" in updated_cfg["services"]
                    assert updated_cfg["lot_mapping"]["lot_1"]["service_number"] == 2
                    assert updated_cfg["lot_mapping"]["lot_2"]["fallback_service_number"] == 2
                    assert rt.STATE.lot_mapping["lot_1"]["service_number"] == 2
                    assert storage.get_order_data("FP-ACT")["service_number"] == 2
                    assert storage.get_order_data("FP-OTHER")["service_number"] == 3
                    assert rt.STATE.waiting_for_link["FP-WAIT"]["service_number"] == 2
                    assert rt.UI.panel_balance_cache["timestamp"] == 0.0
                    mock_open_card.assert_called_once_with(555, 2)

                    from src.storage import db_order_claims

                    with (
                        mock.patch.object(
                            db_order_claims,
                            "rename_orders_service_number",
                            side_effect=sqlite3.OperationalError("simulated lock"),
                        ),
                        mock.patch.object(panels, "repeat_ui_input_flow") as mock_repeat,
                    ):
                        msg_back = types.SimpleNamespace(text="4", chat=types.SimpleNamespace(id=555))
                        panels.process_apinum_change(msg_back, 2)

                        mock_repeat.assert_called_once()
                        rolled_back = storage.load_config()
                        assert "2" in rolled_back["services"]
                        assert "4" not in rolled_back["services"]
                        assert rolled_back["lot_mapping"]["lot_1"]["service_number"] == 2
                        assert rt.STATE.lot_mapping["lot_1"]["service_number"] == 2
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
                assert "7 дней без телеметрии" in refuse_text
                assert "48ч" in refuse_text
                assert "12ч" in refuse_text
                assert f"AutoSMM v{rt.VERSION}" in refuse_text
                assert "0.0.9" not in refuse_text

                tg_telemetry.telemetry_guest_7d_callback(_make_call(chat_id=7123, data="asmm:telemetry_guest_7d"))
                assert len(calls["edits"]) == 1
                edit_text = calls["edits"][0][2]
                assert "7 дней без телеметрии" in edit_text
                assert f"AutoSMM v{rt.VERSION}" in edit_text
                assert "0.0.9" not in edit_text

                menu_text, _kb = settings.build_main_menu_text_and_kb({"lot_mapping": {}, "services": {}})
                assert "Гостевой режим:" in menu_text
                assert "осталось" in menu_text



def test_large_backup_stays_local_instead_of_sending_an_unrestorable_document(tmp_path, monkeypatch):
    from src.tg import files as tg_files

    backup = tmp_path / "large.json"
    backup.write_text('{"some": "data"}', encoding="utf-8")
    bot, calls = _make_fake_bot()
    monkeypatch.setattr(rt.STATE, "bot", bot)
    monkeypatch.setattr(tg_files, "MAX_BACKUP_UPLOAD_BYTES", 8)
    monkeypatch.setattr(tg_files, "create_full_backup", lambda **kwargs: str(backup))

    tg_files.full_backup_confirm(_make_call())

    assert not calls["documents"]
    assert "large.json" in calls["messages"][-1][1]
    assert backup.exists()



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
    confirm_edit = calls["edits"][-1][2]
    confirm_kb = calls["edits"][-1][3]["reply_markup"]
    confirm_cbs = [btn.callback_data for row in confirm_kb.keyboard for btn in row]
    assert "Очистить dead_letter?" in confirm_edit
    assert "asmm:inbox_clear_dead_confirm:1" in confirm_cbs
    assert len(db_inbox.list_dead_letter_inbox_events()) == 1

    # Stale count snapshot refuses deletion.
    tg_files.inbox_clear_dead_confirm_callback(_make_call(data="asmm:inbox_clear_dead_confirm:99"))
    assert len(db_inbox.list_dead_letter_inbox_events()) == 1

    # Matching count snapshot deletes cleanly.
    tg_files.inbox_clear_dead_confirm_callback(_make_call(data="asmm:inbox_clear_dead_confirm:1"))
    assert "Удалено из dead_letter: 1" in str(calls["answers"][-1][1])
    assert db_inbox.list_dead_letter_inbox_events() == []

    exact_routes = {route for route, _handler in plugin._EXACT_CALLBACK_ROUTES}
    prefix_routes = {route for route, _handler in plugin._PREFIX_CALLBACK_ROUTES}
    assert {
        "asmm:inbox_dead_letters",
        "asmm:inbox_requeue_all",
        "asmm:inbox_clear_dead",
    } <= exact_routes
    assert "asmm:inbox_clear_dead_confirm:" in prefix_routes


def test_delete_backup_runs_outside_storage_locks_and_log_export_enforces_50mb_cap(tmp_path, monkeypatch):
    import threading

    from src.storage import storage as st
    from src.tg import files as tg_files

    lock_states = []

    def _fake_backup(reason="before_delete"):
        lock_states.append((st.CONFIG_LOCK._is_owned(), st.ORDERS_LOCK._is_owned(), st.STATE_LOCK._is_owned()))
        return None

    fake_bot, calls = _make_fake_bot()
    monkeypatch.setattr(rt.STATE, "bot", fake_bot)
    monkeypatch.setattr(tg_files, "create_full_backup", _fake_backup)
    tg_files._delete_autosmm_data_for_chat(321)
    assert lock_states == [(False, False, False)]

    huge_log = tmp_path / "huge.log"
    huge_log.write_bytes(b"x")
    monkeypatch.setattr(rt.PATHS, "log_path", str(huge_log))
    done = threading.Event()
    orig_send = fake_bot.send_message
    monkeypatch.setattr(fake_bot, "send_message", lambda cid, txt, **kw: (orig_send(cid, txt, **kw), done.set()))
    with (
        mock.patch.object(tg_files.os.path, "getsize", return_value=tg_files.MAX_LOG_EXPORT_BYTES + 1),
        mock.patch.object(tg_files, "read_log_export_bytes", side_effect=AssertionError("must not read oversized log")),
        mock.patch.object(rt, "register_background_thread") as reg_mock,
    ):
        tg_files.send_log_file_async(321, "Logs")
        assert done.wait(timeout=2.0)
    reg_mock.assert_called_once()
    assert "50 МБ" in calls["messages"][-1][1]


