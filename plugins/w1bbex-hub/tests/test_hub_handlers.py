"""Tests for Hub Telegram handlers, auth guards, key flows, and callback wrapping."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import build as hub_build
import pytest
from conftest import make_fake_cardinal
from hub import (
    handlers,
    hub_api,
    installer,
    lifecycle,
    navigation,
    plugin_inspector,
    runtime,
    storage,
)


def test_legacy_update_button_uses_the_version_shown_to_operator(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controller = handlers.HubController(make_fake_cardinal(authorized_users={42}))
    action = MagicMock()
    monkeypatch.setattr(controller.actions, "install_plugin", action)
    button = SimpleNamespace(text="Обновить до 1.0", callback_data="hub:install:demo")
    call = SimpleNamespace(data=button.callback_data, message=SimpleNamespace(reply_markup=SimpleNamespace(keyboard=[[button]])))

    controller.install_plugin(call, "demo", background=True)

    action.assert_called_once_with(call, "demo", background=True, confirmed_version="1.0")


def test_trial_response_preserves_manually_saved_key(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    user = SimpleNamespace(id=42, username="owner")
    chat = SimpleNamespace(id=777)
    callback = SimpleNamespace(id="trial", from_user=user, message=SimpleNamespace(chat=chat, id=1))
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "demo", "name": "Demo"}])

    def request_trial(*args):
        controller.actions.set_key_command(SimpleNamespace(chat=chat, from_user=user, text="!hub_key demo MANUAL"))
        assert storage.load_data()["keys"]["demo"] == "MANUAL"
        return True, "TRIAL"

    monkeypatch.setattr(hub_api, "request_trial_key", request_trial)
    controller.actions.trial_confirm(callback, "demo")

    assert storage.load_data()["keys"]["demo"] == "MANUAL"


def test_main_menu_uses_semver_comparison_not_inequality(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"success": True, "latest_version": "0.0.9"}
    monkeypatch.setattr(hub_api.requests, "post", lambda *a, **kw: resp)
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [])

    text, kb = navigation.get_main_menu_content(make_fake_cardinal(), 100, "owner")
    assert "W1bbex HUB" not in text
    callbacks = [btn.callback_data for row in kb.keyboard for btn in row]
    assert "hub:update_hub" not in callbacks


def test_process_key_input_escapes_html_and_retries_invalid_keys(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        hub_api,
        "get_plugins",
        lambda: [{"id": "autooffline", "name": "Auto<Offline>", "prefix": "AO-"}],
    )
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    orig_cb = SimpleNamespace(
        id="cb1",
        from_user=SimpleNamespace(id=42, username="u"),
        message=SimpleNamespace(chat=SimpleNamespace(id=99), message_id=55),
    )

    bad_msg = SimpleNamespace(chat=SimpleNamespace(id=99), from_user=SimpleNamespace(id=42), text="WRONG-<key>")
    controller.actions.licenses.process_key_input(bad_msg, orig_cb)
    assert cardinal.telegram.check_state(99, 42, controller.navigation.STATE_AWAIT_KEY)
    assert not cardinal.telegram.bot.register_next_step_handler.called

    slash_msg = SimpleNamespace(chat=SimpleNamespace(id=99), from_user=SimpleNamespace(id=42, username="owner"), text="/hub")
    monkeypatch.setattr(hub_api, "fetch_hub_latest_version", lambda *a: (runtime.VERSION, False))
    controller.actions.licenses.process_key_input(slash_msg, orig_cb)
    assert cardinal.telegram.get_state(99, 42) is None
    assert not cardinal.telegram.bot.clear_step_handler_by_chat_id.called

    controller.actions.activate_key_handler(orig_cb)
    assert cardinal.telegram.check_state(99, 42, controller.navigation.STATE_AWAIT_KEY)
    valid_msg = SimpleNamespace(chat=SimpleNamespace(id=99), from_user=SimpleNamespace(id=42), text="AO-123<&>test")
    controller.actions.licenses.process_key_input(valid_msg, orig_cb)
    assert cardinal.telegram.get_state(99, 42) is None
    assert storage.load_data()["keys"]["autooffline"] == "AO-123<&>test"
    _, sent_text = cardinal.telegram.bot.reply_to.call_args.args
    assert valid_msg.text not in sent_text
    assert "Ключ сохранён" in sent_text
    assert "Auto&lt;Offline&gt;" in sent_text


def test_unauthorized_users_are_blocked_in_commands_and_callbacks(isolated_hub: Path) -> None:
    cardinal = make_fake_cardinal(authorized_users={100})
    controller = handlers.init_cardinal(cardinal)

    unauth_msg = SimpleNamespace(chat=SimpleNamespace(id=999), from_user=SimpleNamespace(id=999, username="intruder"), text="!hub_key a k")
    controller.navigation.hub_command(unauth_msg)
    controller.actions.set_key_command(unauth_msg)
    assert storage.load_data() == {"keys": {}}

    called = []
    wrapped = controller.wrap_cb(lambda c: called.append(c))
    wrapped(SimpleNamespace(id="cb", data="hub:main", from_user=SimpleNamespace(id=999)))
    assert called == []


def test_wrap_cb_does_not_double_answer_when_handler_shows_alert(isolated_hub: Path) -> None:
    cardinal = make_fake_cardinal(authorized_users={1})
    controller = handlers.HubController(cardinal)

    wrapped = controller.wrap_cb(lambda c: controller.install_plugin(c, None))
    wrapped(SimpleNamespace(id="q1", data="hub:install:", from_user=SimpleNamespace(id=1)))
    assert cardinal.telegram.bot.answer_callback_query.call_count == 1


def test_free_plugin_hides_trial_and_installs_without_license_key(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_entry = {
        "id": "autosmm",
        "name": "AutoSMM",
        "latest_version": "1.0.1",
        "description": "<b>AutoSMM</b> free plugin",
        "is_free": True,
        "uuid": "a6ccb3f1-3e7b-4984-9e4c-01d3ea7e0ad8",
        "credits": "@w1bbex",
    }
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [plugin_entry])

    from hub import ui

    state = plugin_inspector.inspect_plugin_state(make_fake_cardinal(), plugin_entry, {}, {})
    _, markup = ui.render_plugin_info(state)
    callbacks = [btn.callback_data for row in markup.keyboard for btn in row]
    assert "hub:install:autosmm" in callbacks
    assert "hub:trial:autosmm" not in callbacks

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    captured = {}

    def fake_download(c_arg, pid, key, tg_user):
        captured["pid"] = pid
        captured["key"] = key
        storage.update_data(lambda d: d.setdefault("installed", {}).__setitem__(pid, {"name": "AutoSMM", "version": "1.0.1"}))
        return True, "Плагин AutoSMM (версия 1.0.1) успешно скачан и установлен."

    monkeypatch.setattr(installer, "download_plugin", fake_download)
    cb = SimpleNamespace(
        id="cb-free",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=99), id=10),
    )
    controller.install_plugin(cb, "autosmm")
    assert captured == {"pid": "autosmm", "key": None}
    edit_texts = [call.args[0] for call in cardinal.telegram.bot.edit_message_text.call_args_list]
    assert any("AutoSMM установлен на диск" in t for t in edit_texts)
    final_markup = cardinal.telegram.bot.edit_message_text.call_args_list[-1].kwargs["reply_markup"]
    final_cbs = [btn.callback_data for row in final_markup.keyboard for btn in row]
    assert "hub:restart:install:autosmm" in final_cbs

    controller.actions.trial_request(cb, "autosmm")
    assert cardinal.telegram.bot.answer_callback_query.called


def test_resources_menu_and_hub_update_restart_flow(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = SimpleNamespace(
        id="cb-res",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=30),
    )

    controller.resources_menu(cb)
    res_markup = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    urls = [btn.url for row in res_markup.keyboard for btn in row if getattr(btn, "url", None)]
    assert "https://github.com/W1bbex" in urls
    assert runtime.DEFAULT_CHANNEL_URL in urls
    assert runtime.SUPPORT_URL in urls

    # Hub self-update saves pending_restart and renders restart CTA
    hub_file = isolated_hub / "plugins" / "W1bbexHub.py"
    hub_file.write_text('VERSION = "9.9.9"\n', encoding="utf-8")
    monkeypatch.setattr(installer, "download_and_update_hub", lambda: (True, "OK"))
    controller.actions.hub_update_handler(cb)
    upd_markup = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    upd_cbs = [btn.callback_data for row in upd_markup.keyboard for btn in row]
    assert "hub:restart:hub" in upd_cbs
    assert storage.load_data()["pending_restart"]["action"] == "hub"


def test_hub_init_guards_missing_telegram_stop_hook_and_offline_catalog(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert handlers.init_cardinal(None) is None
    assert handlers.init_cardinal(SimpleNamespace(telegram=None)) is None

    runtime.STOP_EVENT.clear()
    lifecycle.stop_hub()
    assert runtime.STOP_EVENT.is_set()

    plugin_slot = tmp_path / "plugins" / "W1bbexHub_check.py"
    plugin_slot.parent.mkdir(parents=True, exist_ok=True)
    built_path = hub_build.build(plugin_slot)
    spec = importlib.util.spec_from_file_location("W1bbexHub_stop_check", built_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.BIND_TO_DELETE)
    stop_ev = mod.BIND_TO_DELETE.__globals__["STOP_EVENT"]
    stop_ev.clear()
    mod.BIND_TO_DELETE(SimpleNamespace())
    assert stop_ev.is_set()

    # When catalog is unavailable and plugin is not free/known locally, report catalog outage instead of key error
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [])
    cb = SimpleNamespace(
        id="cb-offline",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=99), id=10),
    )
    controller.install_plugin(cb, "autosmm")
    shown_text = cardinal.telegram.bot.edit_message_text.call_args.args[0]
    assert "временно недоступен" in shown_text


def test_step_states_use_cardinal_user_states_and_preserve_foreign_states(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.init_cardinal(cardinal)
    monkeypatch.setattr(navigation, "get_main_menu_content", lambda *a, **kw: ("Hub", None))
    monkeypatch.setattr(controller.navigation, "schedule_menu", lambda *args: None)

    cb = SimpleNamespace(
        id="cb-step",
        data="hub:activate_key",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=-500), id=10, message_id=10),
    )
    controller.actions.activate_key_handler(cb)
    assert cardinal.telegram.check_state(-500, 42, controller.navigation.STATE_AWAIT_KEY)

    stranger_msg = SimpleNamespace(
        chat=SimpleNamespace(id=-500),
        from_user=SimpleNamespace(id=999, username="intruder"),
        text="отмена",
    )
    assert controller.actions.is_hub_step_message(stranger_msg) is False
    controller.actions.handle_step_message(stranger_msg)
    assert cardinal.telegram.check_state(-500, 42, controller.navigation.STATE_AWAIT_KEY)

    cardinal.telegram.set_state(-500, 11, 42, "cardinal:ban_reason", {"target": "user"})
    controller.wrap_cb(controller.navigation.main_menu)(cb)
    assert cardinal.telegram.check_state(-500, 42, "cardinal:ban_reason")
    assert controller.actions.is_hub_step_message(
        SimpleNamespace(chat=SimpleNamespace(id=-500), from_user=SimpleNamespace(id=42), text="anything")
    ) is False

    owner_msg = SimpleNamespace(chat=SimpleNamespace(id=-500), from_user=SimpleNamespace(id=42), text="/hub")
    controller.navigation.hub_command(owner_msg)
    assert cardinal.telegram.check_state(-500, 42, "cardinal:ban_reason")
    controller.actions.set_key_command(SimpleNamespace(chat=SimpleNamespace(id=-500), from_user=SimpleNamespace(id=42), text="!hub_key"))
    assert cardinal.telegram.check_state(-500, 42, "cardinal:ban_reason")


def test_wrap_cb_preserves_alerts_toasts_and_early_long_op_ack(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_entry = {"id": "demo", "name": "Demo", "latest_version": "1.0", "is_free": False}
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [plugin_entry])
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    monkeypatch.setattr(controller.navigation, "schedule_menu", lambda *args: None)

    toast_cb = SimpleNamespace(
        id="cb-toast",
        data="hub:toast",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=10, message_id=10),
    )
    controller.wrap_cb(lambda c: controller.transport.alert(c, "Готово", show_alert=False))(toast_cb)
    cardinal.telegram.bot.answer_callback_query.assert_called_once_with(
        "cb-toast", "Готово", show_alert=False
    )
    cardinal.telegram.bot.send_message.assert_not_called()

    cardinal.telegram.bot.answer_callback_query.reset_mock()
    remind_cb = SimpleNamespace(
        id="cb-remind",
        data="hub:remind:demo:1.0",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=10, message_id=10),
    )
    controller.wrap_cb(lambda c: controller.remind_handler(c, "demo:1.0"))(remind_cb)
    cardinal.telegram.bot.answer_callback_query.assert_called_once_with(
        "cb-remind", "Напоминание отложено на 24 часа", show_alert=True
    )
    cardinal.telegram.bot.send_message.assert_not_called()

    cardinal.telegram.bot.answer_callback_query.reset_mock()
    invalid_cb = SimpleNamespace(
        id="cb-alert",
        data="hub:install:",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=10, message_id=10),
    )
    controller.wrap_cb(lambda c: controller.install_plugin(c, None))(invalid_cb)
    cardinal.telegram.bot.answer_callback_query.assert_called_once_with(
        "cb-alert", "Некорректный идентификатор плагина", show_alert=True
    )
    cardinal.telegram.bot.send_message.assert_not_called()

    cardinal.telegram.bot.answer_callback_query.reset_mock()
    storage.save_data({"keys": {"demo": "DM-123"}})
    monkeypatch.setattr(installer, "download_plugin", MagicMock(side_effect=RuntimeError("download crash")))
    early_cb = SimpleNamespace(
        id="cb-early",
        data="hub:install:demo",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=10, message_id=10),
    )
    controller.wrap_cb(lambda c: controller.install_plugin(c, "demo"))(early_cb)
    cardinal.telegram.bot.answer_callback_query.assert_called_once_with(
        "cb-early", "Устанавливаю Demo", show_alert=False
    )
    assert cardinal.telegram.bot.send_message.call_count == 1
    assert not controller.transport._acked_callbacks
