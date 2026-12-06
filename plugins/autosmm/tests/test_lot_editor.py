"""Domain tests for Telegram lot editor fallback configuration and card rendering."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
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


class LotEditorTests(unittest.TestCase):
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
                mock.patch.object(tg_lot_editor, "save_config"),
            ):
                msg0 = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="0")
                tg_lot_editor.process_fallback_snum_change(msg0, "lot_1")
                self.assertIsNone(cfg["lot_mapping"]["lot_1"]["fallback_service_number"])
                self.assertIsNone(cfg["lot_mapping"]["lot_1"]["fallback_service_id"])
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
                mock.patch.object(tg_lot_editor, "save_config"),
            ):
                msg_off = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="отключить")
                tg_lot_editor.process_fallback_id_change(msg_off, "lot_1")
                self.assertIsNone(cfg["lot_mapping"]["lot_1"]["fallback_service_id"])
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
                mock.patch.object(tg_lot_editor, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_editor, "save_config"),
            ):
                call = SimpleNamespace(
                    data="asmm:clear_fallback_lot_1",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=123),
                    from_user=SimpleNamespace(id=42),
                    id="cb_123",
                )
                tg_lot_editor.clear_fallback_callback(call)
                self.assertIsNone(cfg["lot_mapping"]["lot_1"]["fallback_service_number"])
                self.assertIsNone(cfg["lot_mapping"]["lot_1"]["fallback_service_id"])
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
            with mock.patch.object(tg_lot_editor, "load_config", return_value=cfg):
                tg_lot_editor._show_lot_card(10, "lot_1", message_id=100)
                kb1 = sent[-1]
                has_clear_btn1 = any(
                    "asmm:clear_fallback_" in getattr(btn, "callback_data", "")
                    for row in kb1.keyboard
                    for btn in row
                )
                self.assertTrue(has_clear_btn1)

                tg_lot_editor._show_lot_card(10, "lot_2", message_id=101)
                kb2 = sent[-1]
                has_clear_btn2 = any(
                    "asmm:clear_fallback_" in getattr(btn, "callback_data", "")
                    for row in kb2.keyboard
                    for btn in row
                )
                self.assertFalse(has_clear_btn2)
        finally:
            rt.STATE.bot = orig_bot

    def test_clear_fallback_callback_preserves_card_context_and_rejects_missing_lot(self):
        call = mock.MagicMock()
        call.data = "asmm:clear_fallback_missing_lot_key"
        call.message.chat.id = 555
        call.message.message_id = 777

        with (
            mock.patch("src.tg.lot_editor.load_config", return_value={"lot_mapping": {}}),
            mock.patch("src.tg.lot_editor._dispatch_navigation_callback") as mock_dispatch,
        ):
            tg_lot_editor.clear_fallback_callback(call)
            mock_dispatch.assert_called_once_with(call, "asmm:lot_settings")


if __name__ == "__main__":
    unittest.main()
