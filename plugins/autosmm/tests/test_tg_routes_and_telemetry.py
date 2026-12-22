"""Behavioral tests for Telegram route guards and telemetry consent/guest UI."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from src import runtime as rt  # noqa: E402
from src.tg import routes as tg_routes  # noqa: E402
from src.tg import telemetry as tg_telemetry  # noqa: E402


class _FakeTelegramRegistry:
    def __init__(self) -> None:
        self.cbqs: list[tuple] = []
        self.msgs: list[tuple] = []
        self.files: dict = {}

    def cbq_handler(self, handler, *args, **kwargs) -> None:
        self.cbqs.append((handler, kwargs.get("func")))

    def msg_handler(self, handler, *args, **kwargs) -> None:
        self.msgs.append((handler, kwargs.get("commands")))

    def file_handler(self, state, handler) -> None:
        self.files[state] = handler


class TestTgRoutes:
    def test_exact_and_prefix_filters_ignore_non_string_data(self):
        exact = tg_routes.make_exact_cb_filter("asmm:settings")
        prefix = tg_routes.make_prefix_cb_filter("asmm:api_")
        assert exact(SimpleNamespace(data="asmm:settings"))
        assert not exact(SimpleNamespace(data="asmm:other"))
        assert not exact(SimpleNamespace(data=None))
        assert prefix(SimpleNamespace(data="asmm:api_page_1"))
        assert not prefix(SimpleNamespace(data="asmm:lot_1"))
        assert not prefix(SimpleNamespace(data=123))

    def test_authorized_msg_handler_blocks_unlisted_user(self):
        called = []
        wrapped = tg_routes.make_authorized_msg_handler(lambda msg: called.append(msg.text))
        with mock.patch.object(tg_routes, "is_authorized_tg_user", side_effect=lambda uid: uid == 42):
            wrapped(SimpleNamespace(from_user=SimpleNamespace(id=99), text="/autosmm"))
            wrapped(SimpleNamespace(from_user=None, text="/autosmm"))
            wrapped(SimpleNamespace(from_user=SimpleNamespace(id=42), text="/autosmm"))
        assert called == ["/autosmm"]

    def test_register_routes_enforces_auth_and_telemetry_gate(self, monkeypatch):
        answered = []
        monkeypatch.setattr(rt.STATE, "bot", SimpleNamespace(answer_callback_query=lambda cid: answered.append(cid)))
        tel = _FakeTelegramRegistry()
        cardinal = SimpleNamespace(telegram=tel)
        hits = []
        gate_calls = []

        tg_routes.register_telegram_routes(
            cardinal,
            exact_routes=[("asmm:open", lambda call: hits.append(("open", call.data)))],
            prefix_routes=[("asmm:item_", lambda call: hits.append(("item", call.data)))],
            allowed_without_telemetry=frozenset({"asmm:telemetry_accept"}),
            edit_lot_cb=lambda call: hits.append(("edit_lot", call.data)),
            page_nav_cb=lambda call: hits.append(("page_nav", call.data)),
            restore_state="restore",
            restore_upload_handler=lambda m: hits.append(("restore", m)),
            settings_cmd=lambda m: hits.append(("settings", m)),
            chatid_cmd=lambda m: hits.append(("chatid", m)),
            debug_cmd=lambda m: hits.append(("debug", m)),
        )
        assert "restore" in tel.files
        open_handler, open_filter = tel.cbqs[0]
        assert open_filter(SimpleNamespace(data="asmm:open"))

        msg_obj = SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20)
        unauth_call = SimpleNamespace(id="c1", data="asmm:open", from_user=SimpleNamespace(id=777, username="x"), message=msg_obj)
        auth_call = SimpleNamespace(id="c2", data="asmm:open", from_user=SimpleNamespace(id=42, username="ok"), message=msg_obj)
        with (
            mock.patch.object(tg_routes, "is_authorized_tg_user", side_effect=lambda uid: uid == 42),
            mock.patch.object(tg_routes, "telemetry_gate_allows_menu", return_value=False),
            mock.patch.object(tg_routes, "show_telemetry_gate", side_effect=lambda cid, message_id=None: gate_calls.append((cid, message_id))),
        ):
            assert open_handler(unauth_call) is None
            assert open_handler(auth_call) is None
        assert hits == []
        assert gate_calls == [(10, 20)]
        assert answered == ["c1", "c2"]

        with (
            mock.patch.object(tg_routes, "is_authorized_tg_user", return_value=True),
            mock.patch.object(tg_routes, "telemetry_gate_allows_menu", return_value=True),
        ):
            open_handler(auth_call)
        assert hits == [("open", "asmm:open")]

        # Verify edit_lot excludes search prefix
        edit_lot_filter = tel.cbqs[2][1]
        assert edit_lot_filter(SimpleNamespace(data="asmm:edit_lot_1"))
        assert not edit_lot_filter(SimpleNamespace(data="asmm:edit_lot_search_1"))
        page_filter = tel.cbqs[3][1]
        assert page_filter(SimpleNamespace(data="asmm:prev_page_0"))
        assert page_filter(SimpleNamespace(data="asmm:next_page_1"))

        debug_handler = next(handler for handler, cmds in tel.msgs if cmds == ["autosmm_debug"])
        with mock.patch.object(tg_routes, "is_authorized_tg_user", side_effect=lambda uid: uid == 42):
            debug_handler(SimpleNamespace(from_user=SimpleNamespace(id=99), text="/autosmm_debug"))
            debug_handler(SimpleNamespace(from_user=SimpleNamespace(id=42), text="/autosmm_debug"))
        assert [tag for tag, _ in hits if tag == "debug"] == ["debug"]


class TestTgTelemetryUi:
    def _make_bot(self, sent: list, edited: list):
        return SimpleNamespace(
            send_message=lambda cid, text, **kw: sent.append((cid, text, kw)),
            edit_message_text=lambda text, cid, mid, **kw: edited.append((cid, mid, text, kw)),
            answer_callback_query=lambda *_a, **_kw: None,
        )

    def test_show_telemetry_gate_renders_consent_and_refuse_states(self, monkeypatch):
        sent, edited = [], []
        monkeypatch.setattr(rt.STATE, "bot", self._make_bot(sent, edited))

        with (
            mock.patch.object(tg_telemetry, "remember_telemetry_chat_id"),
            mock.patch.object(tg_telemetry, "get_telemetry_consent_state", return_value=None),
            mock.patch.object(tg_telemetry, "get_anonymous_install_id", side_effect=ValueError("missing")),
        ):
            tg_telemetry.show_telemetry_gate(10)
        assert len(sent) == 1
        assert "будет сформирован" in sent[0][1]

        with (
            mock.patch.object(tg_telemetry, "remember_telemetry_chat_id"),
            mock.patch.object(tg_telemetry, "get_telemetry_consent_state", return_value=False),
            mock.patch.object(tg_telemetry, "telemetry_guest_used", return_value=True),
            mock.patch.object(tg_telemetry, "telemetry_guest_active", return_value=False),
        ):
            tg_telemetry.show_telemetry_gate(10, message_id=55)
        assert len(edited) == 1
        assert "Гостевой режим AutoSMM завершён" in edited[0][2]
        kb = edited[0][3]["reply_markup"]
        callbacks = [btn.callback_data for row in kb.keyboard for btn in row if btn.callback_data]
        assert "asmm:telemetry_guest_7d" not in callbacks

    def test_accept_refuse_and_guest_callbacks(self, monkeypatch):
        sent, edited = [], []
        monkeypatch.setattr(rt.STATE, "bot", self._make_bot(sent, edited))
        call = SimpleNamespace(id="c1", message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20))

        navigated = []
        with (
            mock.patch.object(tg_telemetry, "set_telemetry_consent") as set_consent,
            mock.patch.object(tg_telemetry, "dispatch_navigation_callback", side_effect=lambda _c, t: navigated.append(t)),
            mock.patch.object(tg_telemetry, "maybe_send_telemetry_ping") as ping_mock,
        ):
            tg_telemetry.telemetry_accept_callback(call)
        set_consent.assert_called_once_with(True)
        ping_mock.assert_called_once()
        assert navigated == ["asmm:return_to_settings"]

        with (
            mock.patch.object(tg_telemetry, "set_telemetry_consent") as set_consent,
            mock.patch.object(tg_telemetry, "telemetry_guest_used", return_value=False),
            mock.patch.object(tg_telemetry, "telemetry_guest_active", return_value=False),
        ):
            tg_telemetry.telemetry_refuse_callback(call)
        set_consent.assert_called_once_with(False)
        assert "7 дней без телеметрии" in edited[-1][2]

        # Guest already accepted -> navigate straight to settings
        navigated.clear()
        with (
            mock.patch.object(tg_telemetry, "telemetry_consent_accepted", return_value=True),
            mock.patch.object(tg_telemetry, "dispatch_navigation_callback", side_effect=lambda _c, t: navigated.append(t)),
        ):
            tg_telemetry.telemetry_guest_7d_callback(call)
        assert navigated == ["asmm:return_to_settings"]

        # Guest ineligible -> re-render refuse screen
        with (
            mock.patch.object(tg_telemetry, "telemetry_consent_accepted", return_value=False),
            mock.patch.object(tg_telemetry, "activate_telemetry_guest_7d", return_value=False),
            mock.patch.object(tg_telemetry, "telemetry_guest_used", return_value=True),
            mock.patch.object(tg_telemetry, "telemetry_guest_active", return_value=False),
        ):
            tg_telemetry.telemetry_guest_7d_callback(call)
        assert "завершён" in edited[-1][2]

        # Guest activated -> confirmation screen
        with (
            mock.patch.object(tg_telemetry, "telemetry_consent_accepted", return_value=False),
            mock.patch.object(tg_telemetry, "activate_telemetry_guest_7d", return_value=True),
        ):
            tg_telemetry.telemetry_guest_7d_callback(call)
        assert "Гостевой режим включён" in edited[-1][2]

        markup = tg_telemetry.build_telemetry_guest_warning_markup()
        assert len(markup.keyboard) == 2
