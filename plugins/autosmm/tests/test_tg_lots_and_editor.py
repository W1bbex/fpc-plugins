"""Behavioral tests for Telegram lot list navigation, deletion, search, and field editor flows."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from src import runtime as rt  # noqa: E402
from src.storage import storage  # noqa: E402
from src.tg import lot_card as tg_lot_card  # noqa: E402
from src.tg import lot_editor as tg_lot_editor  # noqa: E402
from src.tg import lots as tg_lots  # noqa: E402


def _make_bot(sent: list, edited: list, answered: list):
    return SimpleNamespace(
        clear_step_handler_by_chat_id=lambda _cid: None,
        register_next_step_handler=lambda *_a, **_kw: None,
        send_message=lambda cid, text, **kw: sent.append((cid, text, kw)) or SimpleNamespace(message_id=300 + len(sent)),
        edit_message_text=lambda text, cid, mid, **kw: edited.append((cid, mid, text, kw)) or SimpleNamespace(message_id=mid),
        answer_callback_query=lambda call_id, text=None, **kw: answered.append((call_id, text, kw)),
    )


def _call(data: str, chat_id: int = 10, message_id: int = 20, user_id: int = 42):
    return SimpleNamespace(
        id="cb1",
        data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=message_id),
        from_user=SimpleNamespace(id=user_id),
    )


class TestTgLots:
    def test_lots_keyboard_pagination_and_navigation_callbacks(self, tmp_path, monkeypatch):
        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))

        lot_mapping = {
            f"lot_{i}": {"name": f"Lot {i}", "service_number": 1, "service_id": i, "quantity": 10}
            for i in range(1, 13)
        }
        storage.save_config({"services": {"1": {"api_url": "https://p.example/api/v2", "api_key": "K"}}, "lot_mapping": lot_mapping})

        kb0 = tg_lots.generate_lots_keyboard(0)
        cbs0 = [btn.callback_data for row in kb0.keyboard for btn in row]
        assert "asmm:next_page_1" in cbs0
        assert "asmm:prev_page_0" not in cbs0

        kb1 = tg_lots.generate_lots_keyboard(1)
        cbs1 = [btn.callback_data for row in kb1.keyboard for btn in row]
        assert "asmm:prev_page_0" in cbs1

        tg_lots.lot_settings(_call("asmm:lot_settings"))
        assert "Управление лотами" in edited[-1][2]
        tg_lots.show_lots_list(_call("asmm:show_lots_list"))
        tg_lots.page_navigation(_call("asmm:next_page_1"))
        tg_lots.page_navigation(_call("asmm:next_page_bad"))
        tg_lots.return_to_lots(_call("asmm:return_to_lots_1"))
        tg_lots.return_to_lots(_call("asmm:return_to_lots_bad"))

        with mock.patch.object(tg_lots, "start_ui_input_flow") as start_mock:
            tg_lots.search_lot_prompt(_call("asmm:search_lot"))
        start_mock.assert_called_once()

        repeated = []
        with mock.patch.object(tg_lots, "repeat_ui_input_flow", side_effect=lambda _cid, txt: repeated.append(txt)):
            tg_lots.process_lot_search(SimpleNamespace(chat=SimpleNamespace(id=10), text="   "))
        assert len(repeated) == 1
        with mock.patch.object(tg_lots, "_render_search_results") as render_mock:
            tg_lots.process_lot_search(SimpleNamespace(chat=SimpleNamespace(id=10), text="Lot 1"))
        render_mock.assert_called_once_with(10, "Lot 1")

        # edit_lot_callback empty falls back to lot_settings, valid opens card
        with mock.patch.object(tg_lots, "show_lot_card") as card_mock:
            tg_lots.edit_lot_callback(_call("asmm:edit_lot_lot_1"))
        card_mock.assert_called_once()
        with mock.patch.object(tg_lots, "lot_settings") as settings_mock:
            tg_lots.edit_lot_callback(_call("asmm:edit_lot_"))
        settings_mock.assert_called_once()

    def test_delete_one_lot_prompt_grace_and_confirm_flow(self, tmp_path, monkeypatch):
        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))

        lot_mapping = {
            "lot_1": {"name": "Keep <A>", "service_number": 1, "service_id": 1, "quantity": 10},
            "lot_2": {"name": "Delete <B>", "service_number": 1, "service_id": 2, "quantity": 20},
        }
        storage.save_config({"services": {"1": {}}, "lot_mapping": lot_mapping})
        rev = tg_lot_card.lot_mapping_revision(lot_mapping)

        # Prompt with stale revision rejected
        tg_lots.delete_one_lot_callback(_call("asmm:delete_one_lot_lot_1:badrev"))
        assert "устарела" in answered[-1][1]

        # Valid prompt without grace shows confirmation screen
        with mock.patch.object(tg_lots, "is_delete_confirm_grace_active", return_value=False):
            tg_lots.delete_one_lot_callback(_call(f"asmm:delete_one_lot_lot_2:{rev}"))
        assert "Удалить лот?" in edited[-1][2]
        assert "Delete &lt;B&gt;" in edited[-1][2]

        # Confirm with invalid payload rejected
        tg_lots.confirm_delete_one_lot_callback(_call("asmm:confirm_delete_one_lot_bad"))
        assert "устарело" in answered[-1][1]

        # Confirm deletes lot and activates grace window
        with mock.patch.object(tg_lots, "set_delete_confirm_grace") as grace_mock:
            tg_lots.confirm_delete_one_lot_callback(_call(f"asmm:confirm_delete_one_lot_lot_2:{rev}"))
        grace_mock.assert_called_once_with(10, 30)
        assert len(storage.load_config()["lot_mapping"]) == 1

        # Second delete with grace active skips confirmation screen
        rev2 = tg_lot_card.lot_mapping_revision(storage.load_config()["lot_mapping"])
        with mock.patch.object(tg_lots, "is_delete_confirm_grace_active", return_value=True):
            tg_lots.delete_one_lot_callback(_call(f"asmm:delete_one_lot_lot_1:{rev2}"))
        assert storage.load_config()["lot_mapping"] == {}


class TestTgLotEditor:
    def test_lot_editor_field_updates_new_lot_and_stale_prompts(self, tmp_path, monkeypatch):
        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))

        lot_mapping = {
            "lot_1": {"name": "Alpha", "service_number": 1, "service_id": 10, "quantity": 100, "fallback_service_number": 2, "fallback_service_id": 20},
        }
        storage.save_config({"services": {"1": {}, "2": {}}, "lot_mapping": lot_mapping})
        rev = tg_lot_card.lot_mapping_revision(lot_mapping)

        # Open prompts: valid and stale
        with mock.patch.object(tg_lot_editor, "_start_lot_edit_flow") as start_mock:
            tg_lot_editor.change_name(_call(f"asmm:change_name_lot_1:{rev}"))
            tg_lot_editor.change_id(_call(f"asmm:change_id_lot_1:{rev}"))
            tg_lot_editor.change_quantity(_call(f"asmm:change_quantity_lot_1:{rev}"))
            tg_lot_editor.change_snum(_call(f"asmm:change_snum_lot_1:{rev}"))
            tg_lot_editor.change_fallback_snum_prompt(_call(f"asmm:change_fallback_snum_lot_1:{rev}"))
            tg_lot_editor.change_fallback_id_prompt(_call(f"asmm:change_fallback_id_lot_1:{rev}"))
        assert start_mock.call_count == 6

        with mock.patch.object(tg_lot_editor, "dispatch_navigation_callback") as nav_mock:
            tg_lot_editor.change_name(_call("asmm:change_name_lot_1:wrong"))
            tg_lot_editor.change_name(_call("asmm:change_name_lot_1"))
        assert nav_mock.call_count == 2

        # Direct field updates
        def _msg(text: str):
            return SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text=text)

        tg_lot_editor.process_id_change(_msg("55"), "lot_1")
        tg_lot_editor.process_quantity_change(_msg("250"), "lot_1")
        tg_lot_editor.process_service_num_change(_msg("2"), "lot_1")
        tg_lot_editor.process_fallback_snum_change(_msg("1"), "lot_1")
        tg_lot_editor.process_fallback_id_change(_msg("99"), "lot_1")
        updated = storage.load_config()["lot_mapping"]["lot_1"]
        assert (updated["service_id"], updated["quantity"], updated["service_number"]) == (55, 250, 2)
        assert (updated["fallback_service_number"], updated["fallback_service_id"]) == (1, 99)

        # Fallback disable on missing lot handled cleanly
        tg_lot_editor.process_fallback_snum_change(_msg("0"), "missing_lot")
        tg_lot_editor.process_fallback_id_change(_msg("0"), "missing_lot")
        assert any("не найден" in txt for _, txt, _ in sent)

        # Add new lot: invalid ID, account error, valid creation
        repeated = []
        with mock.patch.object(tg_lot_editor, "repeat_ui_input_flow", side_effect=lambda _cid, txt: repeated.append(txt)):
            tg_lot_editor.process_new_lot_id_step(_msg("0"))
            monkeypatch.setattr(rt.STATE, "cardinal_instance", SimpleNamespace(account=SimpleNamespace(get_lot_fields=mock.Mock(side_effect=RuntimeError("api err")))))
            tg_lot_editor.process_new_lot_id_step(_msg("123"))
        assert len(repeated) == 2

        fake_fields = SimpleNamespace(fields={"fields[summary][ru]": "Brand New Lot"})
        monkeypatch.setattr(rt.STATE, "cardinal_instance", SimpleNamespace(account=SimpleNamespace(get_lot_fields=mock.Mock(return_value=fake_fields))))
        tg_lot_editor.process_new_lot_id_step(_msg("123"))
        assert len(storage.load_config()["lot_mapping"]) == 2

        with mock.patch.object(tg_lot_editor, "start_ui_input_flow") as start_mock:
            tg_lot_editor.add_new_lot(_call("asmm:add_new_lot"))
        start_mock.assert_called_once()
