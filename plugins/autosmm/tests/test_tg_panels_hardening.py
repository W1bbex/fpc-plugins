import sys
import tempfile
import types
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
from src.storage import db_orders, storage  # noqa: E402
from src.tg import analytics as tg_analytics  # noqa: E402
from src.tg import common, files, panels, settings, templates  # noqa: E402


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



class TgPanelsHardeningTests:
    def test_tg_handlers_masking_escaping_truncation_locks_and_null_message_guards(self):
        import threading
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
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
            assert tg_panels.mask_api_key("") == "не задан"
            assert tg_panels.mask_api_key("abcd") == "......"
            assert tg_panels.mask_api_key("123456") == "1......6"
            assert tg_panels.mask_api_key("LIVEKEY12345") == "LIV......345"

            # 2. Search results HTML truncation respects Telegram 4096-char limit without cutting entities.
            long_term = "<tag> & " + ("x" * 5000)
            rendered_search = tg_lots._format_search_results_text(
                long_term, has_results=True, current_page=1, total_pages=1
            )
            assert len(rendered_search) <= 4096
            assert "&lt;tag&gt; &amp;" in rendered_search
            assert not rendered_search.rstrip(".").endswith("&am")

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
                    with mock.patch.object(tg_lot_editor, "repeat_ui_input_flow") as repeat_mock:
                        tg_lot_editor.process_new_lot_id_step(bad_id_msg)
                        repeat_mock.assert_called_once()

                    ok_id_msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="12345")
                    tg_lot_editor.process_new_lot_id_step(ok_id_msg)
                    saved_lots = storage.load_config()["lot_mapping"]
                    assert "lot_1" in saved_lots
                    assert "&lt;Promo&gt; &amp; Boost" in sent_messages[-1][1]
                    assert sent_messages[-1][2].get("parse_mode") == "HTML"

                    # delete_one_lot removes existing lot cleanly and reports missing lot safely.
                    del_call = SimpleNamespace(id="cb1", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42))
                    tg_lots.delete_one_lot(del_call, "lot_1")
                    assert storage.load_config()["lot_mapping"] == {}
                    assert "удалён" in edited_messages[-1][2]
                    tg_lots.delete_one_lot(del_call, "<missing>")
                    assert "&lt;missing&gt;" in edited_messages[-1][2]

                    # 4. cycle_link_fmt_callback & process_add_service / process_delete_service lock release before TG I/O.
                    storage.save_config(
                        {
                            "services": {"1": {"name": "P1", "api_url": "https://p.example/api/v2", "api_key": "SECRET123456"}},
                            "lot_mapping": {"lot_1": {"name": "L1", "service_id": 1, "quantity": 10, "service_number": 1}},
                        }
                    )
                    fmt_lock_free = []
                    fmt_rev = tg_lot_editor.lot_mapping_revision(storage.load_config()["lot_mapping"])
                    from src.tg import lot_card as tg_lot_card

                    with mock.patch.object(
                        tg_lot_card, "show_lot_card", side_effect=lambda *a, **kw: fmt_lock_free.append(_is_lock_free(tg_lot_card.CONFIG_LOCK))
                    ):
                        tg_lot_editor.cycle_link_fmt_callback(
                            SimpleNamespace(
                                id="cbfmt",
                                data=f"asmm:cycle_link_fmt_lot_1:{fmt_rev}",
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                    assert fmt_lock_free == [True]
                    assert storage.load_config()["lot_mapping"]["lot_1"]["link_format"] == "clean_username"

                    dup_lock_free = []
                    from src.tg import panel_delete as tg_panel_delete

                    with (
                        mock.patch.object(
                            tg_panels, "repeat_ui_input_flow", side_effect=lambda *a, **kw: dup_lock_free.append(_is_lock_free(tg_panels.CONFIG_LOCK))
                        ),
                        mock.patch.object(
                            tg_panel_delete, "repeat_ui_input_flow", side_effect=lambda *a, **kw: dup_lock_free.append(_is_lock_free(tg_panel_delete.CONFIG_LOCK))
                        ),
                    ):
                        tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="1"))
                        tg_panels.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="99"))
                    assert dup_lock_free == [True, True]

                    with mock.patch.object(tg_panels.core_panel_balances, "schedule_panel_balances_refresh"):
                        tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        assert "2" in storage.load_config()["services"]
                        tg_panels.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        assert "2" in storage.load_config()["services"]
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
                        assert "2" in storage.load_config()["services"]

                        tg_panels.confirm_delete_service_callback(
                            SimpleNamespace(
                                id="cbdel2",
                                data=confirm_cb,
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                        assert "2" not in storage.load_config()["services"]

                        # Re-adding panel #2 creates a brand-new panel_uid; stale confirm_cb must NOT delete it.
                        tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                        assert "2" in storage.load_config()["services"]
                        tg_panels.confirm_delete_service_callback(
                            SimpleNamespace(
                                id="cbdel_stale",
                                data=confirm_cb,
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                        assert "2" in storage.load_config()["services"]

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
                        assert "в работе (pending)" in warn_text
                        assert "ожидают ссылку" in warn_text
                        confirm_cb_2 = next(
                            btn.callback_data
                            for row in sent_messages[-1][2]["reply_markup"].keyboard
                            for btn in row
                            if btn.callback_data.startswith("asmm:confirm_delete_service_2:")
                        )
                        with mock.patch.object(tg_panel_delete, "send_manual_check_alert_once") as alert_mock:
                            tg_panels.confirm_delete_service_callback(
                                SimpleNamespace(
                                    id="cbdel_active",
                                    data=confirm_cb_2,
                                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                                    from_user=SimpleNamespace(id=42),
                                )
                            )
                        assert "2" not in storage.load_config()["services"]
                        stopped_order = db_orders.get_order("FP-DEL-PEND")
                        assert stopped_order["status"] == "unknown"
                        assert stopped_order["status_stop_reason"] == "panel_deleted"
                        alert_mock.assert_called_once()
                        with rt.STATE.context_lock:
                            rt.STATE.waiting_for_link.pop("FP-DEL-WAIT", None)

                    # 5. add_website & _delete_allowed_website_and_refresh serialize config write under lock and do TG I/O outside lock.
                    from src.tg import websites as tg_websites

                    site_io_lock_free = []
                    with (
                        mock.patch.object(tg_websites, "load_valid_links", return_value=["t.me"]),
                        mock.patch.object(tg_websites, "save_valid_links", return_value=True),
                        mock.patch.object(
                            rt.STATE.bot,
                            "send_message",
                            side_effect=lambda *a, **kw: site_io_lock_free.append(_is_lock_free(tg_websites.CONFIG_LOCK)),
                        ),
                    ):
                        tg_settings.add_website(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42)), "vk.com")
                    with (
                        mock.patch.object(tg_websites, "load_valid_links", return_value=["t.me", "vk.com"]),
                        mock.patch.object(tg_websites, "save_valid_links", return_value=True),
                        mock.patch.object(
                            tg_websites,
                            "show_allowed_websites_list",
                            side_effect=lambda *a, **kw: site_io_lock_free.append(_is_lock_free(tg_websites.CONFIG_LOCK)),
                        ),
                    ):
                        tg_websites._delete_allowed_website_and_refresh(
                            SimpleNamespace(id="cbs", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42)),
                            "vk.com",
                        )
                    assert site_io_lock_free == [True, True]
                finally:
                    rt.PATHS.config_path = orig_cfg_path

            # 6. /chatid@bot step command, zero rejection, and valid chat ID persistence in process_notification_chat_id.
            assert getattr(tg_settings.process_notification_chat_id, "allowed_step_commands", None) == ("/chatid",)
            tg_common._set_ui_input_state(
                10,
                "notif_chat_id",
                tg_settings.process_notification_chat_id,
                back_target="back_target",
                initiator_user_id=42,
            )
            fake_msg_user = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="/chatid@my_test_bot")
            with mock.patch.object(tg_settings, "register_guarded_step_handler", wraps=tg_common.register_guarded_step_handler) as reg_wrap:
                tg_settings.process_notification_chat_id(fake_msg_user)
            assert "ID этого чата: 10" in sent_messages[-1][1]
            reg_wrap.assert_called_once()
            # Underlying step helper exposes allowed_step_commands for /chatid@bot pass-through.
            passed_msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="/chatid@my_test_bot")
            tg_common.register_guarded_step_handler(passed_msg, tg_settings.process_notification_chat_id, expected_user_id=42)
            sent_count_before = len(sent_messages)
            registered_steps[-1][1](passed_msg)
            assert len(sent_messages) == sent_count_before + 1
            assert "ID этого чата: 10" in sent_messages[-1][1]

            with mock.patch.object(tg_settings, "repeat_ui_input_flow") as rep_chat:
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
                    mock.patch.object(tg_files, "create_full_backup", return_value=str(dummy_backup)),
                    mock.patch.object(tg_files, "files_menu"),
                ):
                    tg_files.full_backup_confirm(call_file)
                assert len(sent_docs) == 1

                with (
                    mock.patch.object(tg_files, "create_full_backup", return_value=str(dummy_backup)),
                    mock.patch.object(rt.STATE.bot, "send_document", side_effect=RuntimeError("<bad & xml>")),
                    mock.patch.object(tg_files, "files_menu"),
                ):
                    tg_files.full_backup_confirm(call_file)
                assert "Не удалось отправить бэкап" in sent_messages[-1][1]
                assert "bad" not in sent_messages[-1][1]
                assert sent_messages[-1][2].get("parse_mode") == "HTML"

                with (
                    mock.patch.object(tg_files, "create_full_backup", side_effect=OSError("disk error")),
                    mock.patch.object(tg_files, "files_menu"),
                ):
                    tg_files.full_backup_confirm(call_file)
                assert "Не удалось создать бэкап" in sent_messages[-1][1]

                with (
                    mock.patch.object(tg_files, "send_log_file_async") as log_send_mock,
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
            assert nav_api_calls == ["api_service_1"]
            assert nav_tpl_calls == ["template_view_payment"]

            cleared_tg_states = []
            rt.STATE.cardinal_instance = SimpleNamespace(
                telegram=SimpleNamespace(clear_state=lambda cid, uid, del_msg=False: cleared_tg_states.append((cid, uid)))
            )
            with mock.patch.object(tg_settings, "_open_main_settings_menu"):
                tg_settings.auto_smm_settings(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42)))
            assert (10, 42) in cleared_tg_states
        finally:
            from src.tg import ui_state as tg_ui_state

            tg_ui_state.clear_autosmm_memory_contexts()
            rt.STATE.bot = orig_bot
            rt.STATE.cardinal_instance = orig_cardinal

    def test_safe_answer_callback_passes_show_alert_without_type_error(self):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.tg import common as tg_common
        from src.tg import settings as tg_settings
        from src.tg import websites as tg_websites

        orig_bot = rt.STATE.bot
        calls = []
        try:
            rt.STATE.bot = SimpleNamespace(
                answer_callback_query=lambda call_id, text=None, **kw: calls.append((call_id, text, kw)),
                edit_message_text=lambda *a, **kw: None,
            )
            cb = SimpleNamespace(id="cb-alert", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50), from_user=SimpleNamespace(id=42))

            tg_common.safe_answer_callback(cb, "plain")
            tg_common.safe_answer_callback(cb, "danger", show_alert=True)
            with (
                mock.patch.object(tg_websites, "reset_valid_links_to_defaults", return_value=False),
                mock.patch.object(tg_websites, "manage_websites"),
            ):
                tg_settings.reset_valid_links_confirm(cb)

            assert calls[0] == ("cb-alert", "plain", {})
            assert calls[1] == ("cb-alert", "danger", {"show_alert": True})
            assert calls[2][0] == "cb-alert"
            assert calls[2][2] == {"show_alert": True}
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

            assert calls["messages"] == []
            assert calls["edits"] == []
            assert len(calls["answers"]) >= 5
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
        assert "SMM &amp; &lt;Top&gt;" in menu_text
        assert "<Top>" not in menu_text
        assert "SMM &amp; &lt;Top&gt;" in card_text
        assert "<Top>" not in card_text

    def test_auto_smm_delete_restores_running_flag_on_backup_failure(self):
        orig_running = rt.STATE.running
        sent_files = []
        fake_bot = types.SimpleNamespace(send_message=lambda cid, text, **kw: sent_files.append((cid, text)))
        msg = types.SimpleNamespace(chat=types.SimpleNamespace(id=50), from_user=types.SimpleNamespace(id=10))
        try:
            rt.STATE.running = True
            with (
                mock.patch.object(rt.STATE, "bot", fake_bot),
                mock.patch.object(files, "is_authorized_tg_user", return_value=True),
                mock.patch.object(files, "create_full_backup", return_value=None),
            ):
                files.auto_smm_delete(msg)
            assert rt.STATE.running
            assert len(sent_files) == 1
            with (
                mock.patch.object(rt.STATE, "bot", fake_bot),
                mock.patch.object(files, "is_authorized_tg_user", return_value=True),
                mock.patch.object(files, "create_full_backup", side_effect=OSError("disk full")),
            ):
                files.auto_smm_delete(msg)
            assert rt.STATE.running
            assert len(sent_files) == 2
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
                    assert route.startswith("asmm:"), route
                    assert "autosmm" not in route
                    assert len(route.encode("utf-8")) <= 64, route
                for route in plugin_mod._TELEMETRY_ALLOWED_CALLBACKS:
                    assert route.startswith("asmm:"), route
                    assert "autosmm" not in route
                for target in tg_common._NAVIGATION_TARGETS:
                    assert target.startswith("asmm:"), target
                    assert "autosmm" not in target
                for prefix, _handler in tg_common._NAVIGATION_PREFIXES:
                    assert prefix.startswith("asmm:"), prefix
                    assert "autosmm" not in prefix
        finally:
            sys.modules.pop("src.plugin", None)
            sys.modules.pop("src.core.funpay_events", None)
            if orig_plugin is not None:
                sys.modules["src.plugin"] = orig_plugin
            if orig_events is not None:
                sys.modules["src.core.funpay_events"] = orig_events

    def test_callback_tokens_lock_uses_ui_context_lock(self):
        from src.tg import common as tg_common

        assert tg_common._CALLBACK_TOKENS_LOCK is rt.UI.context_lock

    def test_render_api_menu_paginates_services(self):
        services = {
            str(i): {"name": f"Panel_{i}", "api_url": f"https://panel{i}.com/api"}
            for i in range(1, 35)
        }
        cfg = {"services": services}
        menu_text, kb = panels.render_api_menu(cfg, use_cache_only=True)
        assert "стр. 1/5" in menu_text
        assert len(menu_text) < 4096
        service_buttons = [b for row in kb.keyboard for b in row if b.callback_data.startswith("asmm:api_service_")]
        assert len(service_buttons) == 8
        nav_callbacks = [b.callback_data for row in kb.keyboard for b in row if "asmm:api_page_" in b.callback_data]
        assert "asmm:api_page_1" in nav_callbacks

        menu_text1, kb1 = panels.render_api_menu(cfg, use_cache_only=True, page=1)
        assert "стр. 2/5" in menu_text1
        service_buttons1 = [b for row in kb1.keyboard for b in row if b.callback_data.startswith("asmm:api_service_")]
        assert len(service_buttons1) == 8

    def test_save_valid_links_failure_propagates_to_settings_handlers(self):
        msg = mock.MagicMock()
        msg.chat.id = 123
        fake_bot = mock.MagicMock()
        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch("src.tg.websites.load_valid_links", return_value=[]),
            mock.patch("src.tg.websites.save_valid_links", return_value=False),
        ):
            settings.add_website(msg, "newsite.com")
            fake_bot.send_message.assert_called_once()
            assert "Ошибка сохранения" in fake_bot.send_message.call_args[0][1]

    def test_send_tg_notification_and_order_url_markup(self):
        from src.services import tg_delivery

        fake_bot = mock.MagicMock()
        with mock.patch.object(rt.STATE, "bot", fake_bot):
            markup = tg_delivery.build_order_url_markup("https://funpay.com/orders/TEST1/")
            assert markup is not None
            ok = tg_delivery.send_tg_notification(123456, "Test alert", reply_markup=markup)
            assert ok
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
            assert not common._is_step_sender_allowed(no_sender_msg, None)
            assert not common._is_step_sender_allowed(no_sender_msg, 42)

            unauth_msg = types.SimpleNamespace(from_user=types.SimpleNamespace(id=999), text="hello")
            assert not common._is_step_sender_allowed(unauth_msg, None)

            rt.STATE.cardinal_instance = types.SimpleNamespace(
                telegram=types.SimpleNamespace(authorized_users={42: {}})
            )
            auth_msg = types.SimpleNamespace(from_user=types.SimpleNamespace(id=42), text="hello")
            assert common._is_step_sender_allowed(auth_msg, None)
            assert common._is_step_sender_allowed(auth_msg, 42)
            assert not common._is_step_sender_allowed(no_sender_msg, None)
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
                        common.set_lot_card_context(cid, f"lot_{step}", "back", "Назад")
                        common.set_lot_input_state(cid, f"lot_{step}", "name", "prompt", lambda m: None)
                        common._set_ui_input_state(cid, "prompt", lambda m: None)
                        common.get_lot_card_context(cid)
                        common.get_lot_input_state(cid)
                        common.get_ui_input_state(cid)
                        common.set_delete_confirm_grace(cid, 30)
                        common.is_delete_confirm_grace_active(cid)
                        common.clear_navigation_states(cid)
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
            assert errors == []
        finally:
            from src.tg import ui_state

            ui_state.clear_autosmm_memory_contexts()
            rt.STATE.bot = orig_bot



def test_delete_service_confirmation_keeps_active_orders_warning_on_long_name():
    from src.tg import panel_delete

    long_name = "P" * 4500
    text = panel_delete.build_delete_service_confirmation_text(
        1,
        {"name": long_name, "api_url": "https://panel.example/api"},
        [("lot_1", "Lot 1", "основная")],
        pending_count=3,
        waiting_count=2,
    )
    assert len(text) <= 4096
    assert "незавершённые заказы" in text
    assert "3 шт." in text
    assert "2 шт." in text
    assert "…" in text
