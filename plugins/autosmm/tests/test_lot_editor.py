"""Domain tests for Telegram lot editor fallback configuration and card rendering."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.tg import lot_card as tg_lot_card
from src.tg import lot_editor as tg_lot_editor


def _make_fake_bot(sent_messages=None, sent_markups=None):
    return SimpleNamespace(
        send_message=lambda cid, txt, **kw: (
            sent_messages.append((cid, txt, kw.get("reply_markup")))
            if sent_messages is not None
            else (sent_markups.append(kw.get("reply_markup")) if sent_markups is not None else None)
        ),
        edit_message_text=lambda txt, cid, mid, **kw: (
            sent_messages.append((cid, txt, kw.get("reply_markup")))
            if sent_messages is not None
            else (sent_markups.append(kw.get("reply_markup")) if sent_markups is not None else None)
        ),
        answer_callback_query=lambda *a, **kw: True,
        clear_step_handler_by_chat_id=lambda cid: None,
    )


class LotEditorTests:
    def test_lot_editor_clears_fallback_panel_via_snum_zero_prompt(self):
        cfg = {
            "lot_mapping": {
                "lot_1": {
                    "name": "Test Lot",
                    "service_number": 1,
                    "service_id": 10,
                    "fallback_service_number": 2,
                    "fallback_service_id": 20,
                }
            },
            "services": {"1": {}, "2": {}},
        }
        sent_messages = []
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = _make_fake_bot(sent_messages=sent_messages)
            with (
                mock.patch.object(tg_lot_editor, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_card, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_editor, "reindex_lots"),
            ):
                msg0 = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="0")
                tg_lot_editor.process_fallback_snum_change(msg0, "lot_1")
                assert cfg["lot_mapping"]["lot_1"]["fallback_service_number"] is None
                assert cfg["lot_mapping"]["lot_1"]["fallback_service_id"] is None
        finally:
            rt.STATE.bot = orig_bot

    def test_lot_editor_clears_fallback_service_id_via_text_prompt(self):
        cfg = {
            "lot_mapping": {
                "lot_1": {
                    "name": "Test Lot",
                    "service_number": 1,
                    "service_id": 10,
                    "fallback_service_number": 2,
                    "fallback_service_id": 20,
                }
            },
            "services": {"1": {}, "2": {}},
        }
        sent_messages = []
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = _make_fake_bot(sent_messages=sent_messages)
            with (
                mock.patch.object(tg_lot_editor, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_card, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_editor, "reindex_lots"),
            ):
                msg_off = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="отключить")
                tg_lot_editor.process_fallback_id_change(msg_off, "lot_1")
                assert cfg["lot_mapping"]["lot_1"]["fallback_service_id"] is None
        finally:
            rt.STATE.bot = orig_bot

    def test_lot_editor_clears_fallback_panel_via_callback_button(self):
        cfg = {
            "lot_mapping": {
                "lot_1": {
                    "name": "Test Lot",
                    "service_number": 1,
                    "service_id": 10,
                    "fallback_service_number": 2,
                    "fallback_service_id": 20,
                }
            },
            "services": {"1": {}, "2": {}},
        }
        sent_messages = []
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = _make_fake_bot(sent_messages=sent_messages)
            with (
                mock.patch.object(tg_lot_card, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_card, "reindex_lots"),
            ):
                rev = tg_lot_editor.lot_mapping_revision(cfg["lot_mapping"])
                call = SimpleNamespace(
                    data=f"asmm:clear_fallback_lot_1:{rev}",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=123),
                    from_user=SimpleNamespace(id=42),
                    id="cb_123",
                )
                tg_lot_editor.clear_fallback_callback(call)
                assert cfg["lot_mapping"]["lot_1"]["fallback_service_number"] is None
                assert cfg["lot_mapping"]["lot_1"]["fallback_service_id"] is None
        finally:
            rt.STATE.bot = orig_bot

    def test_lot_card_displays_clear_fallback_button_only_when_configured(self):
        cfg = {
            "lot_mapping": {
                "lot_1": {
                    "name": "Test Lot",
                    "service_number": 1,
                    "service_id": 10,
                    "fallback_service_number": 2,
                    "fallback_service_id": 20,
                },
                "lot_2": {
                    "name": "No Fallback Lot",
                    "service_number": 1,
                    "service_id": 10,
                    "fallback_service_number": None,
                    "fallback_service_id": None,
                },
            },
            "services": {"1": {}, "2": {}},
        }
        sent = []
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = _make_fake_bot(sent_markups=sent)
            with mock.patch.object(tg_lot_card, "load_config", return_value=cfg):
                tg_lot_editor.show_lot_card(10, "lot_1", message_id=100)
                kb1 = sent[-1]
                has_clear_btn1 = any(
                    "asmm:clear_fallback_" in getattr(btn, "callback_data", "")
                    for row in kb1.keyboard
                    for btn in row
                )
                assert has_clear_btn1

                tg_lot_editor.show_lot_card(10, "lot_2", message_id=101)
                kb2 = sent[-1]
                has_clear_btn2 = any(
                    "asmm:clear_fallback_" in getattr(btn, "callback_data", "")
                    for row in kb2.keyboard
                    for btn in row
                )
                assert not has_clear_btn2
        finally:
            rt.STATE.bot = orig_bot

    def test_clear_fallback_callback_preserves_card_context_and_rejects_missing_lot(self):
        call = mock.MagicMock()
        call.data = "asmm:clear_fallback_missing_lot_key:deadbeef"
        call.message.chat.id = 555
        call.message.message_id = 777

        with (
            mock.patch("src.tg.lot_card.load_config", return_value={"lot_mapping": {}}),
            mock.patch("src.tg.lot_card.dispatch_navigation_callback") as mock_dispatch,
        ):
            tg_lot_editor.clear_fallback_callback(call)
            mock_dispatch.assert_called_once_with(call, "asmm:lot_settings")

    def test_lot_edit_actions_reject_stale_revision_after_reindexing(self):
        cfg = {
            "lot_mapping": {
                "lot_1": {"name": "Lot One", "service_number": 1, "service_id": 10, "fallback_service_number": 2, "fallback_service_id": 20},
                "lot_2": {"name": "Lot Two", "service_number": 1, "service_id": 11, "fallback_service_number": 2, "fallback_service_id": 21},
            },
            "services": {"1": {}, "2": {}},
        }
        stale_rev = tg_lot_editor.lot_mapping_revision(cfg["lot_mapping"])
        # Simulate lot_1 deletion -> lot_2 shifted into lot_1 slot!
        shifted_cfg = {
            "lot_mapping": {
                "lot_1": {"name": "Lot Two", "service_number": 1, "service_id": 11, "fallback_service_number": 2, "fallback_service_id": 21},
            },
            "services": {"1": {}, "2": {}},
        }
        orig_bot = rt.STATE.bot
        sent = []
        try:
            rt.STATE.bot = _make_fake_bot(sent_messages=sent)
            with (
                mock.patch.object(tg_lot_card, "load_config", return_value=shifted_cfg),
                mock.patch.object(tg_lot_card, "save_config") as save_mock,
                mock.patch.object(tg_lot_card, "dispatch_navigation_callback") as nav_mock,
                mock.patch.object(tg_lot_editor, "load_config", return_value=shifted_cfg),
            ):
                # 1. cycle_link_fmt with stale revision does not mutate shifted lot
                fmt_call = SimpleNamespace(
                    id="cb_stale_fmt",
                    data=f"asmm:cycle_link_fmt_lot_1:{stale_rev}",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                    from_user=SimpleNamespace(id=42),
                )
                tg_lot_editor.cycle_link_fmt_callback(fmt_call)
                save_mock.assert_not_called()
                nav_mock.assert_called_with(fmt_call, "asmm:lot_settings")

                # 2. clear_fallback with stale revision does not mutate shifted lot
                clear_call = SimpleNamespace(
                    id="cb_stale_clr",
                    data=f"asmm:clear_fallback_lot_1:{stale_rev}",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=50),
                    from_user=SimpleNamespace(id=42),
                )
                tg_lot_editor.clear_fallback_callback(clear_call)
                assert shifted_cfg["lot_mapping"]["lot_1"]["fallback_service_number"] == 2
                save_mock.assert_not_called()

                # 3. change_name initiated before concurrent change is rejected on submit
                from src.tg import common as tg_common

                tg_common.set_lot_input_state(
                    10,
                    "lot_1",
                    "change_name",
                    "prompt",
                    tg_lot_editor.process_name_change,
                    lot_revision=stale_rev,
                )
                tg_lot_editor.process_name_change(
                    SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="Hijacked Name"),
                    "lot_1",
                )
                assert shifted_cfg["lot_mapping"]["lot_1"]["name"] == "Lot Two"
                save_mock.assert_not_called()
                assert "устарела" in sent[-1][1]
        finally:
            rt.STATE.bot = orig_bot


