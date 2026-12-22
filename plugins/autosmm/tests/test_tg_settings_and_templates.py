"""Behavioral tests for Telegram settings toggles, notifications, and message template editor."""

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
from src.tg import settings as tg_settings  # noqa: E402
from src.tg import templates as tg_templates  # noqa: E402


def _make_bot(sent: list, edited: list, answered: list):
    return SimpleNamespace(
        clear_step_handler_by_chat_id=lambda _cid: None,
        register_next_step_handler=lambda *_a, **_kw: None,
        send_message=lambda cid, text, **kw: sent.append((cid, text, kw)) or SimpleNamespace(message_id=200 + len(sent)),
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


class TestTgSettings:
    def test_settings_menus_and_toggles_persist_flags(self, tmp_path, monkeypatch):
        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))
        storage.save_config({"fallback_enabled": False, "confirm_link": True, "auto_refunds": False, "allow_buyer_cancel_before_panel_order": False})

        tg_settings.misc_settings_callback(_call("asmm:misc_settings"))
        assert "Настройки AutoSMM" in edited[-1][2]
        tg_settings.toggle_fallback(_call("asmm:toggle_fallback"))
        assert storage.load_config()["fallback_enabled"] is True

        tg_settings.toggle_confirm_link(_call("asmm:toggle_confirm_link"))
        assert storage.load_config()["confirm_link"] is False

        # Danger settings: off -> confirmation screen -> enable -> off immediately
        tg_settings.toggle_buyer_cancel_before_panel(_call("asmm:toggle_buyer_cancel_before_panel"))
        assert "Опасная настройка" in edited[-1][2]
        tg_settings.enable_buyer_cancel_before_panel(_call("asmm:enable_buyer_cancel_before_panel"))
        assert storage.load_config()["allow_buyer_cancel_before_panel_order"] is True
        tg_settings.toggle_buyer_cancel_before_panel(_call("asmm:toggle_buyer_cancel_before_panel"))
        assert storage.load_config()["allow_buyer_cancel_before_panel_order"] is False

        tg_settings.toggle_auto_refunds(_call("asmm:toggle_auto_refunds"))
        assert "Автовозвраты" in edited[-1][2]
        tg_settings.enable_auto_refunds(_call("asmm:enable_auto_refunds"))
        assert storage.load_config()["auto_refunds"] is True
        tg_settings.toggle_auto_refunds(_call("asmm:toggle_auto_refunds"))
        assert storage.load_config()["auto_refunds"] is False

        tg_settings.links_menu_callback(_call("asmm:links_menu"))
        assert "Полезные ресурсы" in edited[-1][2]

    def test_seller_notifications_actions_and_chat_id_input(self, tmp_path, monkeypatch):
        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))
        storage.save_config({"notification_chat_id": None})

        # Send test without configured chat -> answers warning
        tg_settings.send_test_notification(_call("asmm:send_test_notification"))
        assert any(txt == "Чат уведомлений не задан" for _, txt, _ in answered)

        # Use current chat & send test success
        tg_settings.use_current_chat_for_notifications(_call("asmm:use_current_chat_for_notifications", chat_id=555))
        assert storage.load_config()["notification_chat_id"] == 555
        answered.clear()
        tg_settings.send_test_notification(_call("asmm:send_test_notification", chat_id=555))
        assert any(cid == 555 and "Тестовое уведомление" in txt for cid, txt, _ in sent)
        assert any(txt == "Отправлено" for _, txt, _ in answered)

        # Send test failure is logged and reported
        answered.clear()
        with mock.patch.object(rt.STATE.bot, "send_message", side_effect=RuntimeError("blocked")):
            tg_settings.send_test_notification(_call("asmm:send_test_notification", chat_id=555))
        assert any(txt == "Не удалось отправить" for _, txt, _ in answered)

        tg_settings.disable_notifications(_call("asmm:disable_notifications", chat_id=555))
        assert storage.load_config()["notification_chat_id"] is None

        # set_notification_chat_id & process_notification_chat_id
        with mock.patch.object(tg_settings, "start_ui_input_flow") as start_mock:
            tg_settings.set_notification_chat_id(_call("asmm:set_notification_chat_id"))
        start_mock.assert_called_once()

        repeated = []
        with mock.patch.object(tg_settings, "repeat_ui_input_flow", side_effect=lambda cid, txt: repeated.append((cid, txt))):
            tg_settings.process_notification_chat_id(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="0"))
        assert len(repeated) == 1
        tg_settings.process_notification_chat_id(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="-100123"))
        assert storage.load_config()["notification_chat_id"] == -100123

        repeated.clear()
        with mock.patch.object(tg_settings, "repeat_ui_input_flow", side_effect=lambda cid, txt: repeated.append((cid, txt))):
            tg_settings.process_notification_chat_id(SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="١٢٣"))
        assert len(repeated) == 1

        tg_settings.buyer_flow_settings(_call("asmm:buyer_flow_settings"))
        confirm_btn = edited[-1][3]["reply_markup"].keyboard[0][0].text
        assert confirm_btn.count("✅") <= 1

        with mock.patch.object(tg_settings, "_open_main_settings_menu") as open_mock:
            tg_settings.return_to_settings(_call("asmm:return_to_settings", chat_id=10, message_id=20))
        open_mock.assert_called_once_with(10, message_id=20)


class TestTgTemplates:
    def test_template_view_edit_reset_and_shortcuts(self, tmp_path, monkeypatch):
        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "config_path", str(tmp_path / "cfg.json"))
        monkeypatch.setattr(rt.PATHS, "config_bak_path", str(tmp_path / "cfg.json.bak"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))
        storage.save_config({"messages": {}})

        tg_templates.template_view_callback(_call("asmm:template_view_after_payment"))
        assert edited

        # Invalid template key falls back to edit_messages_menu
        with mock.patch.object(tg_templates, "edit_messages_menu") as menu_mock:
            tg_templates.template_view_callback(_call("asmm:template_view_unknown_key"))
            tg_templates._nav_template_view(_call("asmm:template_view_unknown_key"), "asmm:template_view_unknown_key")
        assert menu_mock.call_count == 2

        with mock.patch.object(tg_templates, "start_ui_input_flow") as start_mock:
            tg_templates.template_edit_callback(_call("asmm:template_edit_after_payment"))
        start_mock.assert_called_once()

        # Process change: empty, unknown, valid
        repeated = []
        with mock.patch.object(tg_templates, "repeat_ui_input_flow", side_effect=lambda _cid, txt: repeated.append(txt)):
            tg_templates.process_template_text_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="   "), "after_payment")
        assert len(repeated) == 1
        tg_templates.process_template_text_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="Hello"), "nonexistent_key")
        assert any("Неизвестный текст" in txt for _, txt, _ in sent)
        tg_templates.process_template_text_change(SimpleNamespace(chat=SimpleNamespace(id=10), text="Новый привет"), "after_payment")
        assert storage.load_config()["messages"]["after_payment"] == "Новый привет"

        # Single template reset prompt & confirm
        tg_templates.template_reset_prompt_callback(_call("asmm:template_reset_prompt_after_payment"))
        assert "Сбросить стандартный текст" in edited[-1][2]
        tg_templates.template_reset_confirm_callback(_call("asmm:template_reset_confirm_after_payment"))
        assert storage.load_config()["messages"]["after_payment"] != "Новый привет"

        # Shortcuts & global reset
        tg_templates.edit_msg_payment(_call("asmm:edit_msg_payment"))
        tg_templates.edit_msg_confirmation(_call("asmm:edit_msg_confirmation"))
        tg_templates.edit_msg_link_confirm(_call("asmm:edit_msg_link_confirm"))
        tg_templates.edit_msg_completion(_call("asmm:edit_msg_completion"))
        tg_templates._nav_template_view(_call("asmm:template_view_after_payment"), "asmm:template_view_after_payment")


class TestTgWebsites:
    def test_websites_crud_pagination_and_grace_delete(self, tmp_path, monkeypatch):
        from src.tg import websites as tg_websites

        sent, edited, answered = [], [], []
        monkeypatch.setattr(rt.PATHS, "valid_links_path", str(tmp_path / "valid_link.json"))
        monkeypatch.setattr(rt.PATHS, "db_path", str(tmp_path / "sites.db"))
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, answered))

        tg_websites.manage_websites(_call("asmm:manage_websites"))
        tg_websites.add_website(SimpleNamespace(chat=SimpleNamespace(id=10)), "not a domain")
        tg_websites.add_website(SimpleNamespace(chat=SimpleNamespace(id=10)), "example.org")
        tg_websites.add_website(SimpleNamespace(chat=SimpleNamespace(id=10)), "example.org")
        assert any("уже есть" in txt for _, txt, _ in sent)

        tg_websites.reset_valid_links_prompt(_call("asmm:reset_valid_links_prompt"))
        tg_websites.reset_valid_links_confirm(_call("asmm:reset_valid_links_confirm"))
        tg_websites.show_allowed_websites_list(_call("asmm:show_allowed_websites_list"))
        tg_websites.allowed_websites_page_callback(_call("asmm:sites_page_curr"))
        tg_websites.allowed_websites_page_callback(_call("asmm:sites_page_bad"))
        tg_websites._nav_sites_page(_call("asmm:sites_page_curr"), "asmm:sites_page_curr")
        tg_websites._nav_sites_page(_call("asmm:sites_page_bad"), "asmm:sites_page_bad")

        tg_websites.process_add_website(SimpleNamespace(chat=SimpleNamespace(id=10), text="   "))
        tg_websites.process_add_website(SimpleNamespace(chat=SimpleNamespace(id=10), text="bad"))
        tg_websites.process_add_website(SimpleNamespace(chat=SimpleNamespace(id=10), text="example.net"))

        tg_websites.remove_website_prompt(_call("asmm:delete_website_"))
        tg_websites.remove_website_prompt(_call("asmm:delete_website_example.net"))
        tg_websites.confirm_delete_website_callback(_call("asmm:confirm_delete_website_example.net"))
        # Within grace window, delete executes directly without prompt
        tg_websites.remove_website_prompt(_call("asmm:delete_website_example.net"))
        tg_templates.reset_message_texts_prompt(_call("asmm:reset_message_texts_prompt"))
        assert "Сбросить стандартные тексты" in edited[-1][2]
        with mock.patch.object(tg_templates, "edit_messages_menu") as menu_mock:
            tg_templates.reset_message_texts_confirm(_call("asmm:reset_message_texts_confirm"))
        menu_mock.assert_called_once()
