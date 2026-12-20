import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.tg import files, settings


class CleanupMenuBehaviorTests:
    def test_settings_opens_without_scanning_plugin_files(self):
        events = []
        message = SimpleNamespace(chat=SimpleNamespace(id=42))
        with (
            mock.patch.object(settings, "telemetry_gate_allows_menu", return_value=True),
            mock.patch.object(
                settings,
                "_open_main_settings_menu",
                side_effect=lambda chat_id: events.append(("menu", chat_id)),
            ),
            mock.patch.object(
                settings,
                "maybe_send_telemetry_ping",
                side_effect=lambda *args, **kwargs: events.append(("telemetry",)),
            ),
            mock.patch.object(rt.STATE, "cardinal_instance", object()),
        ):
            settings.auto_smm_settings(message)
        assert events == [("menu", 42), ("telemetry",)]

    def test_cleanup_menu_retains_data_cleanup_only(self):
        edited = []
        fake_bot = SimpleNamespace(
            edit_message_text=lambda text, chat_id, message_id, **kwargs: edited.append(
                (text, chat_id, message_id, kwargs)
            ),
            answer_callback_query=lambda *args, **kwargs: None,
        )
        call = SimpleNamespace(
            id="cb-1",
            from_user=SimpleNamespace(id=100),
            message=SimpleNamespace(chat=SimpleNamespace(id=200), message_id=300),
        )
        with (
            mock.patch.object(rt.STATE, "bot", fake_bot),
            mock.patch.object(files, "is_authorized_tg_user", return_value=True),
            mock.patch.object(files, "safe_answer_callback"),
        ):
            files.autosmm_cleanup_menu(call)

        assert len(edited) == 1
        text, chat_id, msg_id, kwargs = edited[0]
        assert (chat_id, msg_id) == (200, 300)
        markup = kwargs.get("reply_markup")
        callback_values = [
            btn.callback_data
            for row in (getattr(markup, "keyboard", None) or [])
            for btn in row
            if getattr(btn, "callback_data", None)
        ]
        assert "asmm:full_delete_prompt" in callback_values
        assert not any("cleanup_old_files" in cb for cb in callback_values)
        assert "cleanup_old_files" not in text


