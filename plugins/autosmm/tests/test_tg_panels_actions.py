"""Behavioral tests for Telegram SMM panel configuration and deletion flows."""

from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


class TestTgPanelActions:
    def test_delete_service_prompts_confirmation_with_bound_lots_quote_and_confirm_deletes(self):
        import tempfile
        from pathlib import Path
        from types import ModuleType, SimpleNamespace
        from unittest import mock

        added_modules = {}
        if "FunPayAPI" not in sys.modules:
            for name in ("FunPayAPI", "FunPayAPI.updater", "FunPayAPI.updater.events", "FunPayAPI.enums"):
                added_modules[name] = ModuleType(name)
            events_mod = added_modules["FunPayAPI.updater.events"]
            for cls_name in ("NewMessageEvent", "NewOrderEvent", "OrderStatusChangedEvent"):
                setattr(events_mod, cls_name, type(cls_name, (), {}))
        orig_plugin_mod = sys.modules.get("src.plugin") if added_modules else None

        with mock.patch.dict(sys.modules, added_modules):
            from src import plugin
            from src import runtime as rt
            from src.storage import storage
            from src.tg import panels as tg_panels

            orig_cfg_path = rt.PATHS.config_path
            orig_bot = rt.STATE.bot
            sent_messages = []
            edited_messages = []
            answered_callbacks = []

            class _Bot:
                def clear_step_handler_by_chat_id(self, _chat_id):
                    return None

                def send_message(self, chat_id, text, **kwargs):
                    sent_messages.append((chat_id, text, kwargs))
                    return SimpleNamespace(message_id=700 + len(sent_messages))

                def edit_message_text(self, text, chat_id, message_id, **kwargs):
                    edited_messages.append((chat_id, message_id, text, kwargs))
                    return SimpleNamespace(message_id=message_id)

                def answer_callback_query(self, call_id, text=None, **kwargs):
                    answered_callbacks.append((call_id, text))

            with tempfile.TemporaryDirectory() as tmpdir:
                rt.PATHS.config_path = str(Path(tmpdir) / "config.json")
                rt.STATE.bot = _Bot()
                try:
                    lot_mapping = {
                        "lot_1": {"name": "Primary <Lot>", "service_number": 2, "service_id": 10, "quantity": 100},
                        "lot_2": {"name": "Fallback Lot", "service_number": 1, "fallback_service_number": 2, "service_id": 20, "quantity": 50},
                        "lot_3": {"name": "Other Lot", "service_number": 1, "service_id": 30, "quantity": 10},
                    }
                    for idx in range(4, 90):
                        lot_mapping[f"lot_{idx}"] = {
                            "name": f"Long bound lot title number {idx} with extra description",
                            "service_number": 2,
                            "service_id": idx,
                            "quantity": 10,
                        }
                    storage.save_config(
                        {
                            "services": {
                                "1": {"name": "Main #1", "api_url": "https://one.example/api/v2", "api_key": "KEY1_123456"},
                                "2": {"name": "Panel Two #2", "api_url": "https://two.example/api/v2", "api_key": "KEY2_123456"},
                            },
                            "lot_mapping": lot_mapping,
                        }
                    )

                    tg_panels.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="2"))
                    assert "2" in storage.load_config()["services"]
                    assert len(sent_messages) == 1
                    _chat, text, kwargs = sent_messages[0]
                    assert "Вы уверены" in text
                    assert "<blockquote expandable>" in text
                    assert "Primary &lt;Lot&gt;" in text
                    assert "Fallback Lot" in text
                    assert "резервная" in text
                    assert "Other Lot" not in text
                    assert len(text) <= 4096
                    cb_values = [btn.callback_data for row in kwargs["reply_markup"].keyboard for btn in row]
                    confirm_cb = next((cb for cb in cb_values if cb.startswith("asmm:confirm_delete_service_2:")), None)
                    assert (confirm_cb) is not None
                    assert "asmm:api_settings" in cb_values

                    with mock.patch.object(tg_panels.core_panel_balances, "schedule_panel_balances_refresh", return_value=None):
                        tg_panels.confirm_delete_service_callback(
                            SimpleNamespace(
                                id="cb_confirm_srv",
                                data=confirm_cb,
                                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=701),
                                from_user=SimpleNamespace(id=42),
                            )
                        )
                    assert "2" not in storage.load_config()["services"]
                    assert any("asmm:confirm_delete_service_" == prefix for prefix, _ in plugin._PREFIX_CALLBACK_ROUTES)
                finally:
                    rt.PATHS.config_path = orig_cfg_path
                    rt.STATE.bot = orig_bot
                    if added_modules and orig_plugin_mod is None:
                        sys.modules.pop("src.plugin", None)


class TestTgPanelCrudFlows:
    def _make_bot(self, sent: list, edited: list, answered: list):
        from types import SimpleNamespace

        return SimpleNamespace(
            clear_step_handler_by_chat_id=lambda _cid: None,
            register_next_step_handler=lambda *_a, **_kw: None,
            send_message=lambda cid, text, **kw: sent.append((cid, text, kw)) or SimpleNamespace(message_id=100 + len(sent)),
            edit_message_text=lambda text, cid, mid, **kw: edited.append((cid, mid, text, kw)) or SimpleNamespace(message_id=mid),
            answer_callback_query=lambda call_id, text=None, **kw: answered.append((call_id, text, kw)),
        )

    def _base_cfg(self) -> dict:
        return {
            "services": {
                "1": {
                    "panel_uid": "uid_1",
                    "name": "Panel One",
                    "api_url": "https://one.example/api/v2",
                    "api_key": "VALID_API_KEY_123456",
                },
                "2": {
                    "panel_uid": "uid_2",
                    "name": "Сервис #2",
                    "api_url": "https://old.example/api/v2",
                    "api_key": "VALID_API_KEY_654321",
                },
            },
            "lot_mapping": {},
        }

    def test_api_url_key_name_and_num_changes_persist_and_validate(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.storage import storage
        from src.tg import panels as tg_panels

        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", self._make_bot(sent, edited, answered))
        storage.save_config(self._base_cfg())

        repeated: list[tuple[int, str]] = []
        opened_cards: list[tuple[int, int]] = []
        with (
            mock.patch.object(tg_panels, "repeat_ui_input_flow", side_effect=lambda cid, msg: repeated.append((cid, msg))),
            mock.patch.object(tg_panels, "_open_api_service_card", side_effect=lambda cid, idx, **_kw: opened_cards.append((cid, idx))),
            mock.patch.object(tg_panels, "_invalidate_balance_cache") as inv_mock,
        ):
            # URL validation failure & success (updates default name)
            tg_panels.process_apiurl_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="ftp://bad.example"), 2)
            assert any("Ошибка" in m for _, m in repeated)
            tg_panels.process_apiurl_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="https://new.example/api/v2"), 2)
            cfg_after_url = storage.load_config()
            assert cfg_after_url["services"]["2"]["api_url"] == "https://new.example/api/v2"
            assert inv_mock.call_count == 1

            # Key validation: empty, placeholder, too short, too long, valid
            for bad_key in ("", "YOUR_API_KEY", "short", "x" * 300):
                tg_panels.process_apikey_change(SimpleNamespace(chat=SimpleNamespace(id=10), text=bad_key), 1)
            assert len(repeated) == 5
            tg_panels.process_apikey_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="NEW_REAL_KEY_987654321"), 1)
            assert storage.load_config()["services"]["1"]["api_key"] == "NEW_REAL_KEY_987654321"
            assert inv_mock.call_count == 2

            # Name validation: empty & whitespace collapse
            tg_panels.process_apiname_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="   "), 1)
            tg_panels.process_apiname_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="  New   Panel  "), 1)
            assert storage.load_config()["services"]["1"]["name"] == "New Panel"

            # Number validation: non-numeric, zero, collision, missing service
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="abc"), 1)
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="0"), 1)
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="2"), 1)
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="5"), 99)
            assert any("не найден" in txt for _, txt, _ in sent)

            # Missing service aborts cleanly for url/key/name
            sent.clear()
            tg_panels.process_apiurl_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="https://ok.example/api/v2"), 99)
            tg_panels.process_apikey_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="VALID_API_KEY_123456"), 99)
            tg_panels.process_apiname_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="Valid"), 99)
            assert len(sent) == 3

        assert (10, 2) in opened_cards
        assert (10, 1) in opened_cards

    def test_add_service_and_panel_navigation_callbacks(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.storage import storage
        from src.tg import panels as tg_panels

        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", self._make_bot(sent, edited, answered))
        storage.save_config(self._base_cfg())

        repeated: list[str] = []
        opened_menus: list[dict] = []
        opened_cards: list[tuple[int, int]] = []
        started: list[str] = []
        with (
            mock.patch.object(tg_panels, "repeat_ui_input_flow", side_effect=lambda _cid, msg: repeated.append(msg)),
            mock.patch.object(tg_panels, "_open_api_menu", side_effect=lambda cid, **kw: opened_menus.append({"cid": cid, **kw})),
            mock.patch.object(tg_panels, "_open_api_service_card", side_effect=lambda cid, idx, **_kw: opened_cards.append((cid, idx))),
            mock.patch.object(tg_panels, "start_ui_input_flow", side_effect=lambda _call, prompt, *_a, **_kw: started.append(prompt)),
            mock.patch.object(tg_panels, "_invalidate_balance_cache"),
        ):
            # Add service: invalid, duplicate, success
            tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), text="0"))
            tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), text="1"))
            tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), text="3"))
            assert len(repeated) == 2
            assert "3" in storage.load_config()["services"]

            # Navigation & edit prompts
            call_ok = SimpleNamespace(id="c1", data="asmm:api_service_1", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50))
            call_bad = SimpleNamespace(id="c2", data="asmm:api_service_bad", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50))
            call_no_chat = SimpleNamespace(id="c3", data="asmm:api_service_1", message=None)
            tg_panels.api_settings_callback(call_ok)
            tg_panels.refresh_api_balances_callback(call_ok)
            tg_panels.api_service_callback(call_ok)
            tg_panels.api_service_callback(call_bad)
            tg_panels.api_service_callback(call_no_chat)
            tg_panels.check_balance(SimpleNamespace(id="c4", data="asmm:check_balance_1", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50)))
            tg_panels.check_balance(call_bad)
            tg_panels.edit_apiurl(call_ok)
            tg_panels.edit_apikey(call_ok)
            tg_panels.edit_apiname(call_ok)
            tg_panels.edit_apinum(call_ok)
            tg_panels.edit_apiurl(call_bad)
            tg_panels.edit_apikey(call_bad)
            tg_panels.edit_apiname(call_bad)
            tg_panels.edit_apinum(call_bad)
            tg_panels.add_service(call_ok)
            tg_panels.delete_service(call_ok)
            tg_panels._nav_api_service(call_ok, "asmm:api_service_2")
            tg_panels._nav_api_service(call_ok, "asmm:api_service_bad")
            tg_panels._nav_api_page(call_ok, "asmm:api_page_curr")
            tg_panels._nav_api_page(call_ok, "asmm:api_page_bad")
            tg_panels.api_page_callback(SimpleNamespace(id="c5", data="asmm:api_page_2", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50)))

        assert len(started) == 6
        assert any(m.get("force_refresh") is True for m in opened_menus)
        assert any(m.get("page") == 2 for m in opened_menus)
        assert (10, 1) in opened_cards
        assert (10, 2) in opened_cards
        assert (10, 3) in opened_cards

    def test_rename_failure_shows_error_or_repeats_prompt(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.storage import storage
        from src.tg import panels as tg_panels

        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", self._make_bot(sent, edited, answered))
        storage.save_config(self._base_cfg())

        repeated: list[str] = []
        with (
            mock.patch.object(tg_panels, "repeat_ui_input_flow", side_effect=lambda _cid, msg: repeated.append(msg)),
            mock.patch.object(tg_panels, "rename_panel_service", return_value=(False, "❌ Сервис не найден.")),
        ):
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="4"), 1)
        assert any("не найден" in txt for _, txt, _ in sent)

        with (
            mock.patch.object(tg_panels, "repeat_ui_input_flow", side_effect=lambda _cid, msg: repeated.append(msg)),
            mock.patch.object(tg_panels, "rename_panel_service", return_value=(False, "DB <locked>")),
        ):
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="4"), 1)
        assert repeated == ["DB &lt;locked&gt;"]

    def test_apikey_message_deleted_ascii_digits_enforced_and_delete_fails_closed(self, tmp_path, monkeypatch):
        import sqlite3
        from types import SimpleNamespace
        from unittest import mock

        from src import runtime as rt
        from src.storage import storage
        from src.tg import panel_delete as tg_panel_delete
        from src.tg import panels as tg_panels

        sent, edited, answered, deleted = [], [], [], []
        bot = self._make_bot(sent, edited, answered)
        bot.delete_message = lambda cid, mid: deleted.append((cid, mid))
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", bot)
        storage.save_config(self._base_cfg())

        with mock.patch.object(tg_panels, "_open_api_service_card"):
            tg_panels.process_apikey_change(
                SimpleNamespace(chat=SimpleNamespace(id=10), message_id=77, text="NEW_REAL_KEY_987654321"),
                1,
            )
        assert deleted == [(10, 77)]

        repeated = []
        with mock.patch.object(tg_panels, "repeat_ui_input_flow", side_effect=lambda _cid, msg: repeated.append(msg)):
            tg_panels.process_apinum_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="١"), 1)
            tg_panels.process_add_service(SimpleNamespace(chat=SimpleNamespace(id=10), text="٢"))
        assert len(repeated) == 2

        with mock.patch.object(tg_panel_delete, "load_orders_data", side_effect=sqlite3.OperationalError("db down")):
            tg_panel_delete.process_delete_service(SimpleNamespace(chat=SimpleNamespace(id=10), text="1"))
        assert any("Удаление отменено" in txt for _, txt, _ in sent)
        assert "1" in storage.load_config()["services"]

        token = tg_panel_delete.build_service_delete_token(storage.load_config()["services"]["1"])
        with mock.patch.object(tg_panel_delete, "load_orders_data", side_effect=sqlite3.OperationalError("db down")):
            tg_panel_delete.confirm_delete_service_callback(
                SimpleNamespace(
                    id="cb_fail",
                    data=f"asmm:confirm_delete_service_1:{token}",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                    from_user=SimpleNamespace(id=42),
                )
            )
        assert "1" in storage.load_config()["services"]
        assert any(kw.get("show_alert") is True and "Удаление отменено" in (txt or "") for _, txt, kw in answered)
