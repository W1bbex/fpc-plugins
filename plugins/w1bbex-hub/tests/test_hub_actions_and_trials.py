"""Action locking, background install, trial confirmation, and step-flow tests."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import make_fake_cardinal
from hub import handlers, hub_api, installer, navigation, runtime, storage


def _make_callback(data: str = "hub:main", chat_id: int = 777, user_id: int = 42, msg_id: int = 15) -> SimpleNamespace:
    return SimpleNamespace(
        id="cb-resilience",
        data=data,
        from_user=SimpleNamespace(id=user_id, username="owner"),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type="private"),
            id=msg_id,
            message_id=msg_id,
            reply_markup=None,
        ),
    )


def test_install_route_runs_in_background_and_deduplicates_concurrent_clicks(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.init_cardinal(cardinal)
    assert controller is not None

    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_download(_c, pid, _key, _user):
        calls.append(pid)
        started.set()
        release.wait(timeout=3.0)
        return False, "stopped"

    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "autosmm", "name": "AutoSMM", "is_free": True, "latest_version": "1.0"}])
    monkeypatch.setattr(installer, "download_plugin", slow_download)

    cb = _make_callback(data="hub:install:autosmm")
    install_route = next(fn for fn, pred in cardinal.telegram.cbq_routes if pred(cb))

    t0 = time.monotonic()
    install_route(cb)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert started.wait(timeout=2.0)

    controller.install_plugin(cb, "autosmm", background=False)
    release.set()
    deadline = time.monotonic() + 2.0
    while controller.session.try_begin_action("install:autosmm") is False and time.monotonic() < deadline:
        time.sleep(0.02)
    controller.session.end_action("install:autosmm")

    assert calls == ["autosmm"]


def test_hub_command_ignores_group_chat_for_owner_id_and_set_key_accepts_mixed_case(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.save_data({"owner_tg_id": 100, "keys": {}, "installed": {}})
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    monkeypatch.setattr(navigation, "get_main_menu_content", lambda *a, **kw: ("Hub", None))
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "AutoSMM", "name": "AutoSMM", "prefix": "AS-"}])

    group_msg = SimpleNamespace(
        text="/hub",
        from_user=SimpleNamespace(id=42, username="user42"),
        chat=SimpleNamespace(id=-100999, type="supergroup"),
    )
    controller.navigation.hub_command(group_msg)
    assert storage.load_data()["owner_tg_id"] == 100

    key_msg = SimpleNamespace(
        text="!hub_key autosmm AS-VALIDKEY123",
        from_user=SimpleNamespace(id=42, username="user42"),
        chat=SimpleNamespace(id=42, type="private"),
    )
    controller.actions.set_key_command(key_msg)
    assert storage.load_data()["keys"]["AutoSMM"] == "AS-VALIDKEY123"


def test_step_message_cancel_key_refreshes_menu_with_correct_kwargs_and_no_typeerror(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _make_callback(data="hub:activate_key")

    cardinal.telegram.bot.edit_message_text.side_effect = RuntimeError("message to edit not found")
    cancel_msg = SimpleNamespace(
        text="отмена",
        from_user=SimpleNamespace(id=42, username="owner"),
        chat=SimpleNamespace(id=777),
        id=902,
        message_id=902,
    )
    controller.actions.licenses.process_key_input(cancel_msg, cb, prompt_msg_id=102)
    assert cardinal.telegram.bot.send_message.call_count >= 2


def test_trial_confirm_error_in_thread_survives_acked_query_and_sends_html_alert(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _make_callback(data="hub:trial_confirm:demo")

    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "demo", "name": "Demo", "is_free": False}])
    monkeypatch.setattr(hub_api, "request_trial_key", lambda *a, **kw: (False, "Лимит пробных периодов исчерпан"))

    done = threading.Event()
    orig_edit_html = controller.transport.edit_html

    def tracked_edit_html(*args, **kwargs):
        res = orig_edit_html(*args, **kwargs)
        done.set()
        return res

    monkeypatch.setattr(controller.transport, "edit_html", tracked_edit_html)

    wrapped = controller.wrap_cb(lambda c: controller.actions.trial_confirm(c, "demo", background=True))
    wrapped(cb)

    assert done.wait(timeout=3)
    cardinal.telegram.bot.send_message.assert_not_called()
    assert cardinal.telegram.bot.edit_message_text.call_count >= 1
    edited_text = cardinal.telegram.bot.edit_message_text.call_args[0][0]
    assert "Лимит пробных периодов исчерпан" in edited_text


def test_interval_input_slash_command_cancels_and_deletes_prompt(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _make_callback(data="hub:custom_interval")

    slash_msg = SimpleNamespace(
        text="/help",
        from_user=SimpleNamespace(id=42),
        chat=SimpleNamespace(id=777),
        message_id=902,
    )
    controller.navigation.process_interval_input(slash_msg, cb, prompt_msg_id=102)
    assert cardinal.telegram.bot.delete_message.called
    deleted_id = cardinal.telegram.bot.delete_message.call_args[0][1]
    assert deleted_id == 102


def test_check_updates_menu_releases_action_lock_on_pre_thread_error() -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _make_callback(data="hub:check_updates", chat_id=123, msg_id=456)

    cardinal.telegram.bot.edit_message_text.side_effect = Exception("Telegram 429 rate limit")

    with pytest.raises(Exception, match="429"):
        controller.navigation.check_updates_menu(cb)

    action_key = "check_updates:123:456"
    with controller.session._actions_lock:
        assert action_key not in controller.session._in_flight_actions

    assert controller.session.try_begin_action(action_key) is True


def test_delete_plugin_handler_blocks_when_install_action_in_flight(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)

    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "demo", {"name": "Demo", "version": "1.0", "stub_path": "Demo.py"}
        )
    )

    cb = _make_callback(data="hub:delete:demo", chat_id=123, msg_id=456)
    delete_called = False

    def fake_delete(plugin_name: str) -> dict[str, Any]:
        nonlocal delete_called
        delete_called = True
        return {"ok": True}

    monkeypatch.setattr(installer, "delete_plugin_files", fake_delete)

    assert controller.session.try_begin_action("mutation:demo") is True

    controller.actions.delete_plugin_handler(cb, "demo")

    assert delete_called is False
    cardinal.telegram.bot.answer_callback_query.assert_called_once()
    assert "подождите" in cardinal.telegram.bot.answer_callback_query.call_args.args[1].lower()


def test_install_plugin_blocks_when_delete_action_in_flight(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)

    cb = _make_callback(data="hub:install:demo", chat_id=123, msg_id=456)
    download_called = False

    def fake_download(*a: Any, **kw: Any) -> tuple[bool, str]:
        nonlocal download_called
        download_called = True
        return True, "ok"

    monkeypatch.setattr(installer, "download_plugin", fake_download)

    assert controller.session.try_begin_action("mutation:demo") is True

    controller.install_plugin(cb, "demo")

    assert download_called is False
    cardinal.telegram.bot.answer_callback_query.assert_called_once()
    assert "подождите" in cardinal.telegram.bot.answer_callback_query.call_args.args[1].lower()


def test_trial_confirm_error_renders_keyboard_with_retry_and_back(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)

    monkeypatch.setattr(
        hub_api,
        "get_plugins",
        lambda: [{"id": "demo", "name": "DemoPlugin", "is_free": False}],
    )
    monkeypatch.setattr(
        hub_api,
        "request_trial_key",
        lambda *a, **kw: (False, "Пробный период уже использован."),
    )

    cb = _make_callback(data="hub:trial_confirm:demo", chat_id=123, msg_id=456)
    controller.actions.trial_confirm(cb, "demo", background=False)

    cardinal.telegram.bot.edit_message_text.assert_called_once()
    call_args = cardinal.telegram.bot.edit_message_text.call_args
    rendered_text = call_args[0][0]
    kb = call_args[1]["reply_markup"]

    assert "Не удалось активировать пробный период" in rendered_text
    assert "Пробный период уже использован" in rendered_text
    buttons = [b.callback_data for row in kb.keyboard for b in row]
    assert "hub:trial_confirm:demo" in buttons
    assert "hub:info:demo" in buttons


def test_catalog_unavailable_preserves_confirmed_version_on_retry(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hub import handlers
    from hub.ui.outcomes import render_catalog_unavailable

    _, kb_ver = render_catalog_unavailable("demo", confirmed_version="2.1.0")
    assert any(btn.callback_data == "hub:upd:demo:2.1.0" for row in kb_ver.keyboard for btn in row)

    _, kb_no_ver = render_catalog_unavailable("demo")
    assert any(btn.callback_data == "hub:info:demo" for row in kb_no_ver.keyboard for btn in row)

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    msg_obj = SimpleNamespace(chat=SimpleNamespace(id=777), id=15)
    cb = SimpleNamespace(id="cb1", from_user=SimpleNamespace(id=42), message=msg_obj)
    controller.actions._run_install_plugin(
        cb,
        "demo",
        msg_obj,
        "install:demo",
        catalog=[],
        confirmed_version="2.1.0",
    )
    markup = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    assert any(btn.callback_data == "hub:upd:demo:2.1.0" for row in markup.keyboard for btn in row)


def test_trial_confirm_and_hub_update_release_action_lock_on_thread_start_error(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hub import handlers

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = SimpleNamespace(
        id="cb1",
        from_user=SimpleNamespace(id=42),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=15),
    )

    monkeypatch.setattr(
        runtime.threading.Thread,
        "start",
        lambda _self: (_ for _ in ()).throw(RuntimeError("can't start new thread")),
    )

    with pytest.raises(RuntimeError, match="can't start new thread"):
        controller.actions.trial_confirm(cb, "demo", background=True)
    assert controller.session.try_begin_action("trial:demo") is True
    controller.session.end_action("trial:demo")

    with pytest.raises(RuntimeError, match="can't start new thread"):
        controller.actions.hub_update_handler(cb, background=True, confirmed_version="1.0.0")
    assert controller.session.try_begin_action("update_hub") is True
    controller.session.end_action("update_hub")


def test_stale_delete_confirmation_is_rejected_after_reinstall(isolated_hub: Path) -> None:
    from hub import handlers

    plugins_dir = isolated_hub / "plugins"
    bin_v1 = plugins_dir / "w1bbex" / "demo_v1"
    bin_v2 = plugins_dir / "w1bbex" / "demo_v2"
    bin_v1.mkdir(parents=True)
    bin_v2.mkdir(parents=True)
    stub_file = plugins_dir / "w1bbex_demo.py"
    stub_file.write_text(f"{runtime.LOADER_HEADER}\n# v1 stub\n", encoding="utf-8")

    storage.save_data(
        {
            "installed": {
                "demo": {
                    "name": "Demo",
                    "version": "1.0.0",
                    "stub_path": str(stub_file),
                    "bin_dir": str(bin_v1),
                    "install_id": "inst-v1",
                }
            }
        }
    )

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = SimpleNamespace(
        id="cb-del",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=30),
    )

    controller.actions.delete_confirm_handler(cb, "demo")
    markup_v1 = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    old_confirm_arg = next(
        btn.callback_data.removeprefix("hub:delete:")
        for row in markup_v1.keyboard
        for btn in row
        if str(getattr(btn, "callback_data", "")).startswith("hub:delete:demo:")
    )

    # Simulate an upgrade replacing the installed entry before the old delete button is clicked.
    stub_file.write_text(f"{runtime.LOADER_HEADER}\n# v2 stub\n", encoding="utf-8")
    storage.update_data(
        lambda d: d["installed"].__setitem__(
            "demo",
            {
                "name": "Demo",
                "version": "2.0.0",
                "stub_path": str(stub_file),
                "bin_dir": str(bin_v2),
                "install_id": "inst-v2",
            },
        )
    )

    controller.actions.delete_plugin_handler(cb, old_confirm_arg)
    assert stub_file.exists()
    assert bin_v2.exists()
    assert storage.load_data()["installed"]["demo"]["version"] == "2.0.0"
    assert "изменилась" in cardinal.telegram.bot.answer_callback_query.call_args.args[1].lower()

    # Clicking the freshly rendered confirmation button deletes v2 cleanly.
    refreshed_markup = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    fresh_confirm_arg = next(
        btn.callback_data.removeprefix("hub:delete:")
        for row in refreshed_markup.keyboard
        for btn in row
        if str(getattr(btn, "callback_data", "")).startswith("hub:delete:demo:")
    )
    assert fresh_confirm_arg != old_confirm_arg
    controller.actions.delete_plugin_handler(cb, fresh_confirm_arg)
    assert not stub_file.exists()
    assert not bin_v2.exists()


def test_license_actions_cover_auth_empty_slash_prefix_disk_errors_and_trial_guards(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    licenses = controller.actions.licenses
    cb = _make_callback(data="hub:activate_key")

    # Unauthorized user is ignored everywhere
    unauth_msg = SimpleNamespace(
        text="AS-KEY", from_user=SimpleNamespace(id=999, username="stranger"), chat=SimpleNamespace(id=777), id=1
    )
    assert licenses.is_hub_step_message(unauth_msg) is False
    licenses.handle_step_message(unauth_msg)
    licenses.process_key_input(unauth_msg, cb)
    licenses.set_key_command(unauth_msg)

    # Activate key prompt sets state; slash command cancels it
    licenses.activate_key_handler(cb)
    slash_msg = SimpleNamespace(
        text="/other_cmd", from_user=SimpleNamespace(id=42, username="owner"), chat=SimpleNamespace(id=777), id=2
    )
    assert licenses.is_hub_step_message(slash_msg) is True
    licenses.process_key_input(slash_msg, cb, prompt_msg_id=101)
    assert licenses.is_hub_step_message(slash_msg) is False

    # Empty key reprompts; unknown prefix reprompts with catalog prefixes
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "demo", "name": "Demo", "prefix": "DM-", "is_free": False}])
    empty_msg = SimpleNamespace(
        text="   ", from_user=SimpleNamespace(id=42, username="owner"), chat=SimpleNamespace(id=777), id=3
    )
    licenses.process_key_input(empty_msg, cb, prompt_msg_id=None)
    unknown_msg = SimpleNamespace(
        text="ZZ-1234", from_user=SimpleNamespace(id=42, username="owner"), chat=SimpleNamespace(id=777), id=4
    )
    licenses.process_key_input(unknown_msg, cb, prompt_msg_id=None)

    # Matching prefix with OSError on disk reports failure honestly
    valid_msg = SimpleNamespace(
        text="DM-1234", from_user=SimpleNamespace(id=42, username="owner"), chat=SimpleNamespace(id=777), id=5
    )
    real_update = storage.update_data
    monkeypatch.setattr("hub.hub_license_actions.update_data", lambda fn: (_ for _ in ()).throw(OSError("disk full")))
    licenses.process_key_input(valid_msg, cb, prompt_msg_id=None)
    assert "ошибка сохранения" in cardinal.telegram.bot.reply_to.call_args.args[1].lower()

    # Trial request guards: missing plugin, free plugin, missing message
    licenses.trial_request(SimpleNamespace(id="t1", from_user=cb.from_user, message=None), "demo")
    licenses.trial_request(_make_callback("hub:trial:missing"), "missing")
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "free_p", "name": "Free", "is_free": True}])
    licenses.trial_request(_make_callback("hub:trial:free_p"), "free_p")

    # Trial confirm guards: invalid plugin, missing msg, disk error on save, preserves existing manual key
    licenses.trial_confirm(cb, None)
    licenses.trial_confirm(SimpleNamespace(id="t2", from_user=cb.from_user, message=None), "demo")
    monkeypatch.setattr(hub_api, "request_trial_key", lambda *a: (True, "TRIAL-NEW"))
    licenses.run_trial_confirm(_make_callback("hub:trial_confirm:demo"), "demo", cb.message, "trial:demo")
    assert "ошибка сохранения" in cardinal.telegram.bot.edit_message_text.call_args.args[0].lower()

    monkeypatch.setattr("hub.hub_license_actions.update_data", real_update)
    storage.save_data({"keys": {"demo": "MANUAL-EXISTING"}})
    licenses.run_trial_confirm(_make_callback("hub:trial_confirm:demo"), "demo", cb.message, "trial:demo")
    assert storage.load_data()["keys"]["demo"] == "MANUAL-EXISTING"
    assert "ранее введённый ключ" in cardinal.telegram.bot.edit_message_text.call_args.args[0].lower()

    # !hub_key invalid syntax and disk error
    bad_cmd = SimpleNamespace(
        text="!hub_key only_one", from_user=SimpleNamespace(id=42, username="owner"), chat=SimpleNamespace(id=777), id=6
    )
    licenses.set_key_command(bad_cmd)
    assert "Использование" in cardinal.telegram.bot.reply_to.call_args.args[1]
    monkeypatch.setattr("hub.hub_license_actions.update_data", lambda fn: (_ for _ in ()).throw(OSError("ro fs")))
    ok_cmd = SimpleNamespace(
        text="!hub_key demo KEY-9", from_user=SimpleNamespace(id=42, username="owner"), chat=SimpleNamespace(id=777), id=7
    )
    licenses.set_key_command(ok_cmd)
    assert "ошибка сохранения" in cardinal.telegram.bot.reply_to.call_args.args[1].lower()


def test_hub_update_actions_cover_restart_marker_refresh_errors_and_background_dedup(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    upd = controller.actions.updates
    cb = _make_callback(data="hub:restart:plugin:demo")

    # Refreshing an existing matching restart marker updates chat_id/message_id
    storage.save_pending_restart({"action": "plugin", "plugin_id": "demo", "chat_id": 1, "message_id": 2})
    restarted: list[bool] = []
    monkeypatch.setattr(installer, "trigger_cardinal_restart", lambda: restarted.append(True))
    upd.restart_cardinal_handler(cb, "plugin:demo")
    assert restarted == [True]
    marker = storage.load_data()["pending_restart"]
    assert marker["chat_id"] == 777 and marker["message_id"] == 15

    # Creating a new restart marker for hub and plugin
    upd.restart_cardinal_handler(cb, "hub")
    assert storage.load_data()["pending_restart"]["action"] == "hub"
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "demo", "name": "Demo", "uuid": "u-1", "latest_version": "2.0"}])
    storage.save_data({"installed": {"demo": {"name": "Demo", "version": "1.5"}}})
    upd.restart_cardinal_handler(cb, "plugin:demo")
    assert storage.load_data()["pending_restart"]["expected_uuid"] == "u-1"
    assert storage.load_data()["pending_restart"]["target_version"] == "1.5"

    # Missing message guard
    upd.restart_cardinal_handler(SimpleNamespace(id="r1", from_user=cb.from_user, message=None), "hub")
    upd.hub_update_handler(SimpleNamespace(id="u1", from_user=cb.from_user, message=None))

    # Hub update error path and exception path
    monkeypatch.setattr(installer, "download_and_update_hub", lambda **kw: (False, "SHA mismatch"))
    upd.hub_update_handler(cb, confirmed_version="2.0.0")
    assert "SHA mismatch" in cardinal.telegram.bot.edit_message_text.call_args.args[0]

    monkeypatch.setattr(installer, "download_and_update_hub", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    upd.run_hub_update(cb.message, "update_hub")
    assert "неожиданная ошибка" in cardinal.telegram.bot.edit_message_text.call_args.args[0].lower()

    # Successful sync update writes pending_restart marker
    hub_file = Path(runtime.PATHS.hub_file)
    hub_file.write_text('VERSION = "9.0.0"\n', encoding="utf-8")
    monkeypatch.setattr(installer, "download_and_update_hub", lambda **kw: (True, "OK"))
    upd.run_hub_update(cb.message, "update_hub")
    assert storage.load_data()["pending_restart"]["target_version"] == "9.0.0"

    # Deduplication when update_hub is already active
    dedup_cb = _make_callback(data="hub:download_hub")
    dedup_cb.id = "cb-dedup"
    assert controller.session.try_begin_action("update_hub") is True
    try:
        upd.hub_update_handler(dedup_cb)
        assert "уже выполняется" in cardinal.telegram.bot.answer_callback_query.call_args.args[1].lower()
    finally:
        controller.session.end_action("update_hub")


def test_trial_confirm_background_error_edits_card_without_duplicate_send(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "demo", "name": "Demo", "is_free": False}])
    monkeypatch.setattr(hub_api, "request_trial_key", lambda *a, **kw: (False, "Уже использован"))

    cb = _make_callback(data="hub:trial_confirm:demo", chat_id=123, msg_id=456)
    controller.transport.ack(cb, "Запрос...")
    controller.actions.licenses.run_trial_confirm(cb, "demo", cb.message, "trial:demo")

    cardinal.telegram.bot.edit_message_text.assert_called_once()
    cardinal.telegram.bot.send_message.assert_not_called()


def test_restart_blocks_during_active_mutation_or_update_and_tolerates_edit_error(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    restarted: list[bool] = []
    monkeypatch.setattr(installer, "trigger_cardinal_restart", lambda: restarted.append(True))
    cb = _make_callback(data="hub:restart:general")

    for busy_key in ("mutation:demo", "update_hub", "restart"):
        assert controller.session.try_begin_action(busy_key) is True
        try:
            controller.actions.restart_cardinal_handler(cb, "general")
            assert restarted == []
        finally:
            controller.session.end_action(busy_key)

    cardinal.telegram.bot.edit_message_text.side_effect = RuntimeError("edit failed")
    controller.actions.restart_cardinal_handler(cb, "general")
    assert restarted == [True]
    assert storage.load_data()["pending_restart"]["action"] == "general"


def test_non_dict_keys_and_notified_updates_are_guarded(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hub import hub_updates, lifecycle

    storage.save_data({"keys": "corrupt", "installed": "corrupt", "notified_updates": ["bad"]})
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _make_callback(data="hub:remind:demo_1.0")
    controller.remind_handler(cb, "demo_1.0")
    assert isinstance(storage.load_data()["notified_updates"], dict)

    was_inst, key, ok, _ = controller.actions._check_install_preconditions(
        "demo", {"id": "demo", "name": "Demo", "is_free": True}, [{"id": "demo"}], None
    )
    assert was_inst is False and key is None and ok is True

    storage.save_data({"owner_tg_id": 42, "notify_updates": True, "notified_updates": "bad"})
    monkeypatch.setattr(hub_updates, "fetch_hub_latest_version", lambda *a: ("9.9.9", True))
    monkeypatch.setattr(hub_updates, "get_disk_hub_pending_version", lambda: None)
    assert hub_updates.notify_hub_update(cardinal, storage.load_data()) == 1
    assert isinstance(storage.load_data()["notified_updates"], dict)

    storage.save_data({"notified_updates": 123})
    sent = lifecycle._send_pending_plugin_updates(
        cardinal.telegram.bot,
        42,
        [{"id": "demo", "name": "Demo", "latest": "2.0", "update_key": "demo_2.0"}],
        True,
    )
    assert sent == 1
    assert storage.load_data()["notified_updates"]["demo_2.0"] == -1
