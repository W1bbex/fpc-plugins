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
        grace_mock.assert_called_once_with(10, 30, scope="lot")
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


def test_process_new_lot_id_step_sanitizes_errors_null_name_and_missing_panel(monkeypatch):
    import tempfile

    from src.storage import storage
    from src.tg import lot_editor as tg_lot_editor

    sent: list[tuple[int, str, dict]] = []
    repeated: list[str] = []
    monkeypatch.setattr(
        rt.STATE,
        "bot",
        SimpleNamespace(
            send_message=lambda cid, txt, **kw: sent.append((cid, txt, kw)),
            clear_step_handler_by_chat_id=lambda _cid: None,
        ),
    )

    def _msg(text: str):
        return SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text=text)

    # Non-ASCII digits rejected and raw exception text is not leaked.
    with mock.patch.object(tg_lot_editor, "repeat_ui_input_flow", side_effect=lambda _cid, txt: repeated.append(txt)):
        tg_lot_editor.process_new_lot_id_step(_msg("١٢٣"))
        monkeypatch.setattr(
            rt.STATE,
            "cardinal_instance",
            SimpleNamespace(account=SimpleNamespace(get_lot_fields=mock.Mock(side_effect=RuntimeError("SECRET_ERR")))),
        )
        tg_lot_editor.process_new_lot_id_step(_msg("123"))
    assert len(repeated) == 2
    assert "SECRET_ERR" not in repeated[1]

    # Null summary falls back cleanly and picks existing panel #2 when panel #1 is absent.
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(rt.PATHS, "config_path", str(Path(tmp) / "config.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(Path(tmp) / "config.json.bak"))
        storage.save_config({"services": {"2": {"name": "P2"}}, "lot_mapping": {}})
        monkeypatch.setattr(
            rt.STATE,
            "cardinal_instance",
            SimpleNamespace(
                account=SimpleNamespace(
                    get_lot_fields=mock.Mock(return_value=SimpleNamespace(fields={"fields[summary][ru]": None}))
                )
            ),
        )
        with mock.patch.object(tg_lot_editor, "show_lot_card"):
            tg_lot_editor.process_new_lot_id_step(_msg("123"))
        lots = storage.load_config()["lot_mapping"]
        assert lots["lot_1"]["name"] == "Без названия"
        assert lots["lot_1"]["service_number"] == 2


def test_lot_card_clamping_fallback_symmetry_and_ascii_int_validation(tmp_path, monkeypatch):
    from src.tg import common as tg_common
    from src.tg import lot_card as tg_lot_card
    from src.tg import lot_editor as tg_lot_editor
    from src.tg import panel_views as tg_panel_views

    huge_name = "<x&y>" * 1200
    card_html = tg_lot_card._build_lot_card_text("lot_" + "k" * 300, {"name": huge_name}, "Как введено")
    assert len(card_html) <= 4096

    menu_html, _kb = tg_panel_views.render_api_menu(
        {"services": {"1": {"name": "A" * 500, "api_url": "https://p.example/api/v2", "api_key": "K" * 20}}},
        use_cache_only=True,
    )
    assert len(menu_html) <= 4096

    card_view_html, _kb2 = tg_panel_views.render_api_service_card(
        {"services": {"1": {"name": "B" * 500, "api_url": "https://p.example/api/v2", "api_key": "K" * 20}}},
        1,
        use_cache_only=True,
    )
    assert len(card_view_html) <= 4096

    # Encode callback value collision guard + max_bytes guard
    ui_cache = rt.UiCache()
    short_prefix = "p:"
    v1 = tg_common.encode_callback_value(short_prefix, "first-long-value-" + "a" * 80, ui=ui_cache)
    tok1 = v1.removeprefix(short_prefix)
    # Force a collision on tok1 with a different stored value
    ui_cache.callback_tokens[tok1] = "other-value"
    v2 = tg_common.encode_callback_value(short_prefix, "first-long-value-" + "a" * 80, ui=ui_cache)
    assert v2 != v1
    assert tg_common.decode_callback_value(v2.removeprefix(short_prefix), ui=ui_cache) == "first-long-value-" + "a" * 80
    try:
        tg_common.encode_callback_value("x" * 62, "y" * 10, max_bytes=64, ui=ui_cache)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass

    sent, edited, answered = [], [], []
    monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))
    monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
    monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
    storage.save_config({
        "services": {"1": {}, "2": {}},
        "lot_mapping": {"lot_1": {"name": "L", "service_number": 1, "service_id": 10, "quantity": 5, "fallback_service_number": 2, "fallback_service_id": 20}},
    })
    repeated = []
    with mock.patch.object(tg_lot_editor, "_repeat_lot_edit_flow", side_effect=lambda _cid, msg: repeated.append(msg)):
        assert tg_lot_editor._parse_int_or_repeat(SimpleNamespace(chat=SimpleNamespace(id=10), text="١٢"), "bad", min_value=1) is None
        tg_lot_editor.process_fallback_id_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="отмена"), "lot_1")
    assert len(repeated) == 2
    assert storage.load_config()["lot_mapping"]["lot_1"]["fallback_service_id"] == 20

    tg_lot_editor.process_fallback_id_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="0"), "lot_1")
    updated = storage.load_config()["lot_mapping"]["lot_1"]
    assert updated["fallback_service_id"] is None
    assert updated["fallback_service_number"] is None

    tg_common._set_ui_input_state(10, "P" * 3000, lambda _m: None)
    tg_common.repeat_ui_input_flow(10, "E" * 3000)
    assert len(sent[-1][1]) <= 4096
