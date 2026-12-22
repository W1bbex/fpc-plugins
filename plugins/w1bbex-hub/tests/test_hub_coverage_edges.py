"""Focused behavioral tests for Hub entry point, self-update, trial API, storage recovery, and UI outcomes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from conftest import make_fake_cardinal
from hub import (
    handlers,
    hub_api,
    installer,
    installer_self_update,
    navigation,
    plugin,
    runtime,
    storage,
    ui,
)


def _cb(data: str = "hub:main", chat_id: int = 777, user_id: int = 42, msg_id: int = 10) -> SimpleNamespace:
    return SimpleNamespace(
        id="cb-cov",
        data=data,
        from_user=SimpleNamespace(id=user_id, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="private"), id=msg_id, reply_markup=None),
    )


def test_plugin_entrypoint_exports_cardinal_hooks_and_metadata() -> None:
    assert plugin.NAME == runtime.NAME
    assert plugin.VERSION == runtime.VERSION
    assert plugin.UUID == runtime.UUID
    assert plugin.PLUGIN_ID == runtime.PLUGIN_ID
    assert plugin.BIND_TO_PRE_INIT == [handlers.custom_init]
    assert plugin.BIND_TO_POST_INIT
    assert plugin.BIND_TO_NEW_MESSAGE == []
    assert callable(plugin.BIND_TO_DELETE)


def test_extract_json_error_handles_valid_non_dict_and_invalid_json() -> None:
    assert hub_api.extract_json_error('{"error": "boom"}') == "boom"
    assert hub_api.extract_json_error("{}") == "Ошибка сервера."
    assert hub_api.extract_json_error('["not-a-dict"]') is None
    assert hub_api.extract_json_error("plain text") is None


def test_request_trial_key_covers_network_http_api_empty_and_success(monkeypatch: pytest.MonkeyPatch) -> None:
    cardinal = make_fake_cardinal()
    user = SimpleNamespace(id=42, username="tester")

    def raise_net(*_a, **_kw):
        raise requests.RequestException("offline")

    monkeypatch.setattr(hub_api.requests, "post", raise_net)
    ok, msg = hub_api.request_trial_key(cardinal, "demo", user)
    assert ok is False and "Ошибка сети" in msg

    monkeypatch.setattr(
        hub_api.requests, "post", lambda *_a, **_kw: SimpleNamespace(status_code=502, json=lambda: {"error": "down"})
    )
    ok, msg = hub_api.request_trial_key(cardinal, "demo", user)
    assert ok is False and msg == "down"

    monkeypatch.setattr(
        hub_api.requests,
        "post",
        lambda *_a, **_kw: SimpleNamespace(status_code=200, json=lambda: {"success": False, "error": "used"}),
    )
    ok, msg = hub_api.request_trial_key(cardinal, "demo", user)
    assert ok is False and msg == "used"

    monkeypatch.setattr(
        hub_api.requests,
        "post",
        lambda *_a, **_kw: SimpleNamespace(status_code=200, json=lambda: {"success": True, "key": "  "}),
    )
    ok, msg = hub_api.request_trial_key(cardinal, "demo", user)
    assert ok is False and "пустой ключ" in msg.lower()

    monkeypatch.setattr(
        hub_api.requests,
        "post",
        lambda *_a, **_kw: SimpleNamespace(status_code=200, json=lambda: {"success": True, "key": "TRIAL-123"}),
    )
    ok, key = hub_api.request_trial_key(cardinal, "demo", user)
    assert (ok, key) == (True, "TRIAL-123")


def test_validate_hub_source_rejects_bad_utf8_json_syntax_missing_meta_and_wrong_uuid() -> None:
    ok, msg = installer_self_update.validate_hub_source(b"\xff\xfe")
    assert ok is False and "UTF-8" in msg

    ok, msg = installer_self_update.validate_hub_source(b'{"error": "bad"}', "application/json")
    assert ok is False and msg == "bad"

    ok, msg = installer_self_update.validate_hub_source(b"def broken(:")
    assert ok is False and "поврежденный" in msg

    ok, msg = installer_self_update.validate_hub_source(b"VERSION = '1.0'\n")
    assert ok is False and "метаданных" in msg

    wrong = b'VERSION = "1.0"\nUUID = "other-uuid"\nBIND_TO_PRE_INIT = []\n'
    ok, msg = installer_self_update.validate_hub_source(wrong)
    assert ok is False and "UUID" in msg


def test_download_and_update_hub_covers_network_http_and_write_errors(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        installer_self_update.requests,
        "get",
        MagicMock(side_effect=requests.RequestException("timeout")),
    )
    ok, msg = installer_self_update.download_and_update_hub()
    assert ok is False and "сети" in msg

    monkeypatch.setattr(
        installer_self_update.requests,
        "get",
        lambda *_a, **_kw: SimpleNamespace(status_code=500, json=lambda: {"error": "server err"}, content=b"", headers={}),
    )
    ok, msg = installer_self_update.download_and_update_hub()
    assert ok is False and "server err" in msg

    payload = (
        f'VERSION = "9.9.9"\nUUID = "{runtime.UUID}"\nBIND_TO_PRE_INIT = []\n'.encode()
    )
    import hashlib

    sha = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(
        installer_self_update.requests,
        "get",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            content=payload,
            headers={"X-File-SHA256": sha, "Content-Type": "text/plain"},
        ),
    )
    ok, msg = installer_self_update.download_and_update_hub(confirmed_version="8.8.8")
    assert ok is False and "изменилась" in msg

    def fail_write(_dest: str, _data: bytes) -> None:
        raise OSError("disk full")

    ok, msg = installer_self_update.download_and_update_hub(write_bytes_fn=fail_write)
    assert ok is False and "диск" in msg


def test_trigger_cardinal_restart_runs_and_handles_failure() -> None:
    called = []
    timer = installer_self_update.trigger_cardinal_restart(delay_seconds=0.01, restart_fn=lambda: called.append(True))
    timer.join(timeout=2.0)
    assert called == [True]

    def boom() -> None:
        raise RuntimeError("restart failed")

    timer_err = installer_self_update.trigger_cardinal_restart(delay_seconds=0.01, restart_fn=boom)
    timer_err.join(timeout=2.0)
    assert not timer_err.is_alive()


def test_storage_load_data_quarantines_corrupt_and_non_dict_and_propagates_oserror(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_file = Path(runtime.PATHS.data_file)
    data_file.parent.mkdir(parents=True, exist_ok=True)

    data_file.write_text("{corrupt", encoding="utf-8")
    assert storage.load_data() == {"keys": {}}
    assert list(data_file.parent.glob("config.json.corrupt.*"))

    data_file.write_text('["not", "dict"]', encoding="utf-8")
    assert storage.load_data() == {"keys": {}}

    def fail_open(*_a, **_kw):
        raise PermissionError("locked")

    monkeypatch.setattr("builtins.open", fail_open)
    with pytest.raises(PermissionError):
        storage.load_data()


def test_storage_pending_deletions_skips_active_and_unmanaged_and_handles_corrupt(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = isolated_hub / "outside_dir"
    outside.mkdir(parents=True, exist_ok=True)
    assert storage.queue_pending_deletion(str(outside)) is False
    assert outside.exists()

    managed_active = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "active_p"
    managed_active.mkdir(parents=True, exist_ok=True)
    storage.save_data({"installed": {"p": {"bin_dir": str(managed_active)}}})

    pending_file = Path(runtime.PATHS.pending_delete_file)
    pending_file.write_text("{bad", encoding="utf-8")
    storage.process_pending_deletions()
    assert pending_file.exists()

    pending_file.write_text(json.dumps([str(managed_active), str(outside)]), encoding="utf-8")
    storage.process_pending_deletions()
    assert managed_active.exists() and outside.exists()
    assert not pending_file.exists()

    # Clear pending deletion handles absent, corrupt, and matching entries
    assert storage.clear_pending_deletion(None) is False
    assert storage.clear_pending_deletion(str(managed_active)) is False
    pending_file.write_text("{broken", encoding="utf-8")
    assert storage.clear_pending_deletion(str(managed_active)) is False
    pending_file.write_text(json.dumps([str(managed_active)]), encoding="utf-8")
    assert storage.clear_pending_deletion(str(managed_active)) is True
    assert not pending_file.exists()

    # Locked deletion queues entry and recovers cleanly from corrupt pending file
    managed_locked = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "locked_p"
    managed_locked.mkdir(parents=True, exist_ok=True)
    pending_file.write_text("{corrupt", encoding="utf-8")
    monkeypatch.setattr(storage.shutil, "rmtree", MagicMock(side_effect=PermissionError("busy")))
    assert storage.queue_pending_deletion(str(managed_locked)) is True
    assert str(managed_locked) in json.loads(pending_file.read_text(encoding="utf-8"))
    storage.process_pending_deletions()
    assert pending_file.exists()

    # Corrupt/expired restart marker is pruned by peek_pending_restart
    storage.update_data(lambda d: d.__setitem__("pending_restart", {"created_at": "bad"}))
    assert storage.peek_pending_restart(300) is None
    storage.update_data(lambda d: d.__setitem__("pending_restart", {"created_at": 1.0}))
    assert storage.peek_pending_restart(10.0) is None


def test_post_restart_and_trial_prompt_outcomes_cover_all_branches() -> None:
    text_mismatch, _ = ui.render_post_restart_report(
        {"action": "hub", "target_version": "1.0.0", "hub_mismatch": True}, None, "0.6.1", False
    )
    assert "Hub не обновился" in text_mismatch

    text_hub_ok, _ = ui.render_post_restart_report({"action": "hub", "target_version": "0.6.1"}, None, "0.6.1", False)
    assert "обновлён до v0.6.1" in text_hub_ok

    text_del_partial, _ = ui.render_post_restart_report(
        {"action": "delete", "plugin_id": "demo", "plugin_name": "Demo"},
        {"loaded_version": "1.0"},
        "0.6.1",
        True,
    )
    assert "частично" in text_del_partial and "заблокирована ОС" in text_del_partial

    text_del_ok, _ = ui.render_post_restart_report(
        {"action": "delete", "plugin_id": "demo", "plugin_name": "Demo"}, None, "0.6.1", False
    )
    assert "полностью удалён" in text_del_ok

    text_not_loaded, _ = ui.render_post_restart_report(
        {"action": "install", "plugin_id": "demo", "plugin_name": "Demo"},
        {"loaded_version": None, "needs_restart": True},
        "0.6.1",
        False,
    )
    assert "не загружен" in text_not_loaded

    text_general, _ = ui.render_post_restart_report({"action": "general"}, None, "0.6.1", False)
    assert "успешно перезапущен" in text_general

    text_prompt, _ = ui.render_trial_prompt({"name": "Paid"}, "paid")
    assert "Пробный доступ" in text_prompt


def test_navigation_process_interval_input_cancel_invalid_and_save_error(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _cb("hub:custom_interval")

    bad_msg = SimpleNamespace(text="2", chat=cb.message.chat, from_user=cb.from_user, id=50)
    controller.navigation.process_interval_input(bad_msg, cb, prompt_msg_id=10)
    assert cardinal.telegram.bot.reply_to.called

    cancel_msg = SimpleNamespace(text="отмена", chat=cb.message.chat, from_user=cb.from_user, id=51)
    controller.navigation.process_interval_input(cancel_msg, cb, prompt_msg_id=10)
    assert any("отменён" in str(c.args[1]) for c in cardinal.telegram.bot.send_message.call_args_list)

    def fail_update(*_a, **_kw):
        raise OSError("read only")

    monkeypatch.setattr(navigation, "update_data", fail_update)
    ok_msg = SimpleNamespace(text="45", chat=cb.message.chat, from_user=cb.from_user, id=52)
    controller.navigation.process_interval_input(ok_msg, cb, prompt_msg_id=10)
    assert "Не удалось сохранить" in str(cardinal.telegram.bot.reply_to.call_args.args[1])


def test_hub_actions_stale_delete_confirm_refreshes_prompt(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    storage.save_data({"installed": {"demo": {"name": "Demo", "version": "1.0", "install_id": "abc"}}})
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [{"id": "demo", "name": "Demo"}])
    cb = _cb("hub:delete:demo:wrong")
    controller.actions.delete_plugin_handler(cb, "demo:wrong")
    assert cardinal.telegram.bot.answer_callback_query.called
    assert "подтвердите удаление" in str(cardinal.telegram.bot.answer_callback_query.call_args.args[1]).lower()

    # Empty/missing delete target
    restarted = []
    monkeypatch.setattr(installer, "trigger_cardinal_restart", lambda: restarted.append(True))
    controller.actions.delete_confirm_handler(_cb(), None)
    controller.actions.delete_plugin_handler(_cb(), "")
    controller.actions.restart_cardinal_handler(_cb("hub:restart:general"), "general")
    assert restarted == [True]
    assert cardinal.telegram.bot.edit_message_text.called


def test_inspector_uuid_and_uppercase_extensions_and_session_cap(isolated_hub: Path) -> None:
    from hub import plugin_inspector, post_restart, session_state

    assert plugin_inspector._resolve_manual_version({"uuid": ""}, [], "1.0", "", "") is None
    bin_dir = isolated_hub / "plugins" / "w1bbex" / "upper_mod"
    bin_dir.mkdir(parents=True)
    (bin_dir / "MOD.PYD").write_bytes(b"MZ")
    stub = isolated_hub / "plugins" / "w1bbex_upper.py"
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    _, _, _, _, _, build_exists = plugin_inspector._extract_installed_entry_fields(
        {"upper": {"version": "1.0", "stub_path": str(stub), "bin_dir": str(bin_dir)}}, "upper"
    )
    assert build_exists is True

    state = session_state.HubSessionState()
    tg = SimpleNamespace()
    for i in range(session_state._HUB_STATES_MAX + 10):
        state.set_step_state(tg, 1, i, i, session_state.STATE_AWAIT_KEY)
    assert len(state._hub_states) == session_state._HUB_STATES_MAX

    runtime.STOP_EVENT.set()
    try:
        attempts = 0

        def fail_send(*_a, **_kw):
            nonlocal attempts
            attempts += 1
            raise RuntimeError("tg down")

        bot = SimpleNamespace(send_message=fail_send, delete_message=MagicMock())
        assert post_restart._deliver_post_restart_message(
            bot, 1, {"action": "general"}, "Hi", None, retry_delay=30.0
        ) is False
        assert attempts == 1
    finally:
        runtime.STOP_EVENT.clear()
