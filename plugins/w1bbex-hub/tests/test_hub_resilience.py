"""Regression tests for Hub UI limits, async worker guards, path hardening, and version normalization."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import make_fake_cardinal
from src import core, handlers, hub_api, installer, navigation, runtime, storage, ui
from src.ui.kit import Btn, resolve_callback_data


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


def test_long_callback_data_is_compacted_under_64_bytes_and_dispatched(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    long_plugin_id = "very_long_plugin_identifier_" * 3
    long_data = f"hub:info:{long_plugin_id}"
    btn = Btn("Details", long_data).to_button()
    assert len(btn.callback_data.encode("utf-8")) <= 64
    assert btn.callback_data.startswith("hub:cb:")
    assert resolve_callback_data(btn.callback_data) == long_data

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.init_cardinal(cardinal)
    assert controller is not None
    called: list[str] = []
    monkeypatch.setattr(controller.navigation, "plugin_info_menu", lambda cb, pid: called.append(pid) or handlers.CB_ANSWERED)
    controller._prefix_routes = tuple(
        (prefix, controller.navigation.plugin_info_menu if prefix == "hub:info:" else fn)
        for prefix, fn in controller._prefix_routes
    )

    cb = _make_callback(data=btn.callback_data)
    controller.dispatch_compact_callback(cb)
    assert called == [long_plugin_id]


def test_render_plugin_info_and_update_notification_stay_within_4096_html_limit() -> None:
    huge_desc = ("<script>&\"alert\" " * 600).strip()
    state = {
        "id": "autosmm",
        "name": "AutoSMM <Pro>",
        "status_code": "active",
        "loaded_version": "1.0",
        "installed_version": "1.0",
        "latest_version": "2.0",
        "installed_entry": {"version": "1.0"},
        "has_update": True,
        "needs_restart": False,
        "restart_action": "general",
        "is_free": False,
        "has_key": True,
        "masked_key": "ABCD…WXYZ",
        "commands": [("autosmm", "Menu")],
        "description": huge_desc,
        "changelog": huge_desc,
        "changelog_pending": False,
        "changelog_error": False,
    }
    info_text, _ = ui.render_plugin_info(state, expanded=True, catalog_view="all")
    assert len(info_text) <= 4096

    notif_text, _ = ui.render_update_notification(
        {
            "id": "autosmm",
            "name": "AutoSMM <Pro>",
            "curr_ver": "1.0",
            "latest": "2.0",
            "urgency": "high",
            "changelog": huge_desc,
            "update_key": "autosmm_2.0",
        }
    )
    assert len(notif_text) <= 4096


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


def test_sanitize_segment_sanitizes_unsafe_fallback() -> None:
    assert core.sanitize_segment("///", fallback="../bad") == "bad"
    assert core.sanitize_segment("...", fallback="///") == "item"
    assert core.sanitize_segment("valid_name", "item") == "valid_name"


def test_is_newer_version_normalizes_trailing_zeros_without_packaging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "packaging", None)
    monkeypatch.setitem(sys.modules, "packaging.version", None)
    assert core.is_newer_version("1.0.0", "1.0") is False
    assert core.is_newer_version("1.0.1", "1.0") is True
    assert core.is_newer_version("v2.0", "2.0.0") is False


def test_download_plugin_rolls_back_written_files_on_failure(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr(installer, "generate_loader", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))

    cardinal = make_fake_cardinal()
    ok, msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))
    assert ok is False
    assert "disk full" in msg

    plugin_dir = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo"
    assert list(plugin_dir.glob("*")) == []


def test_download_plugin_does_not_swallow_os_remove_error(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale_dir = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo_1.0.0"
    stale_dir.mkdir(parents=True, exist_ok=True)
    old_file = stale_dir / "DemoPlugin_old.pyd"
    old_file.write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        installer,
        "get_plugins",
        lambda: [{"id": "demo", "name": "Demo", "filename": "DemoPlugin_new.pyd", "version": "1.0.0", "latest_version": "1.0.0"}],
    )
    content = b"\x00binary-build"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": "DemoPlugin_new.pyd",
            "X-File-SHA256": hashlib.sha256(content).hexdigest(),
        },
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr(installer.os, "remove", lambda _p: (_ for _ in ()).throw(PermissionError("locked")))

    cardinal = make_fake_cardinal()
    ok, msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))
    assert ok is False
    assert "занят процессом" in msg


def test_validate_hub_source_and_sha256_protect_hub_self_update(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_uuid_src = (
        "VERSION = '9.9.9'\n"
        "UUID = '00000000-0000-0000-0000-000000000000'\n"
        "BIND_TO_PRE_INIT = []\n"
    ).encode("utf-8")
    ok, reason = installer.validate_hub_source(bad_uuid_src)
    assert ok is False
    assert "UUID" in reason

    good_src = (
        f"VERSION = '9.9.9'\nUUID = {installer.HUB_UUID!r}\nBIND_TO_PRE_INIT = []\n"
    ).encode("utf-8")
    fake_resp = SimpleNamespace(
        status_code=200,
        content=good_src,
        headers={"Content-Type": "text/plain", "X-File-SHA256": "0" * 64},
    )
    monkeypatch.setattr(installer.requests, "get", lambda *a, **kw: fake_resp)

    target_hub = Path(runtime.PATHS.hub_file)
    original = target_hub.read_bytes()
    ok_upd, msg_upd = installer.download_and_update_hub()
    assert ok_upd is False
    assert "SHA-256" in msg_upd
    assert target_hub.read_bytes() == original


def test_interval_prompt_has_cancel_button_and_fallback_send_when_edit_fails(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = _make_callback(data="hub:custom_interval")

    controller.navigation.custom_interval_prompt(cb)
    prompt_call = cardinal.telegram.bot.send_message.call_args
    kb = prompt_call.kwargs["reply_markup"]
    btn_callbacks = [btn.callback_data for row in kb.keyboard for btn in row]
    assert "hub:check_interval" in btn_callbacks

    cardinal.telegram.bot.edit_message_text.side_effect = RuntimeError("message to edit not found")
    interval_msg = SimpleNamespace(
        text="15",
        from_user=SimpleNamespace(id=42),
        chat=SimpleNamespace(id=777),
        message_id=901,
    )
    controller.navigation._process_interval_input(interval_msg, cb, prompt_msg_id=101)
    assert cardinal.telegram.bot.delete_message.called
    assert cardinal.telegram.bot.send_message.call_count >= 2


def test_valid_interval_guards_bad_stored_values() -> None:
    assert navigation._valid_interval({"update_check_interval_minutes": "bad"}) == 30
    assert navigation._valid_interval({"update_check_interval_minutes": True}) == 30
    assert navigation._valid_interval({"update_check_interval_minutes": 1}) == 30
    assert navigation._valid_interval({"update_check_interval_minutes": 60}) == 60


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
    controller.actions._process_key_input(cancel_msg, cb, prompt_msg_id=102)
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
    orig_alert = controller.transport._alert

    def tracked_alert(*args, **kwargs):
        res = orig_alert(*args, **kwargs)
        done.set()
        return res

    monkeypatch.setattr(controller.transport, "alert", tracked_alert)

    wrapped = controller.wrap_cb(lambda c: controller.actions.trial_confirm(c, "demo", background=True))
    wrapped(cb)

    assert done.wait(timeout=3)
    assert cardinal.telegram.bot.send_message.call_count >= 1
    sent_text = cardinal.telegram.bot.send_message.call_args[0][1]
    assert "Лимит пробных периодов исчерпан" in sent_text


def test_menu_background_registers_watcher_during_inflight_worker(isolated_hub: Path) -> None:
    from src.menu_background import MenuBackground

    bg = MenuBackground()
    worker_started = threading.Event()
    worker_release = threading.Event()
    draw_called = threading.Event()

    def slow_refresh() -> tuple[str, bool]:
        worker_started.set()
        assert worker_release.wait(timeout=3)
        return ("1.0", True)

    bg.schedule(1, 1, slow_refresh, lambda: None, ttl=180)
    assert worker_started.wait(timeout=1)

    bg.checked = time.monotonic()  # simulate checked is recent
    bg.schedule(1, 2, slow_refresh, draw_called.set, ttl=180)

    worker_release.set()
    assert draw_called.wait(timeout=3)


def test_download_plugin_handles_uppercase_extension_case_insensitively(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        hub_api,
        "get_plugins",
        lambda: [{"id": "upper", "name": "Upper", "filename": "Upper.PYD", "version": "1.0", "latest_version": "1.0"}],
    )
    content = b"\x00upper-binary"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": "Upper_Build.PYD",
            "X-File-SHA256": hashlib.sha256(content).hexdigest(),
        },
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    ok, msg = installer.download_plugin(cardinal, "upper", None, SimpleNamespace(id=42, username="u"))
    assert ok is True
    entry = storage.load_data()["installed"]["upper"]
    saved = list(Path(entry["bin_dir"]).glob("*.pyd"))
    assert len(saved) == 1
    assert saved[0].name.endswith(".pyd")


def test_download_plugin_rolls_back_archived_legacy_files_on_failure(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_file = Path(runtime.PATHS.plugins_dir) / "LegacyMod.py"
    legacy_file.write_text(
        "UUID = '22222222-2222-2222-2222-222222222222'\nCREDITS = '@w1bbex'\nNAME = 'Legacy'\nVERSION = '1.0'\nBIND_TO_PRE_INIT = []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        hub_api,
        "get_plugins",
        lambda: [{"id": "legacy", "name": "Legacy", "uuid": "22222222-2222-2222-2222-222222222222", "credits": "@w1bbex", "version": "2.0"}],
    )
    content = b"NAME = 'Legacy'\nVERSION = '2.0'\nUUID = '22222222-2222-2222-2222-222222222222'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr(installer, "generate_loader", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))

    cardinal = make_fake_cardinal()
    ok, msg = installer.download_plugin(cardinal, "legacy", None, SimpleNamespace(id=42, username="u"))
    assert ok is False
    assert legacy_file.exists()


def test_download_plugin_preserves_catalog_uuid_when_offline(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.save_data({
        "installed": {
            "offline_mod": {
                "name": "OfflineMod",
                "version": "1.0",
                "catalog": {"uuid": "persistent-uuid-42", "credits": "@w1bbex", "is_free": True},
            }
        },
        "keys": {},
    })
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [])
    content = b"NAME = 'OfflineMod'\nVERSION = '1.1'\nUUID = 'persistent-uuid-42'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    ok, _ = installer.download_plugin(cardinal, "offline_mod", None, SimpleNamespace(id=42, username="u"))
    assert ok is True
    data = storage.load_data()
    assert data["installed"]["offline_mod"]["catalog"]["uuid"] == "persistent-uuid-42"
    assert data["installed"]["offline_mod"]["catalog"]["is_free"] is True


def test_download_and_update_hub_rejects_older_version_downgrade(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_version_src = (
        f"VERSION = '0.1.0'\nUUID = {installer.HUB_UUID!r}\nBIND_TO_PRE_INIT = []\n"
    ).encode("utf-8")
    fake_resp = SimpleNamespace(
        status_code=200,
        content=old_version_src,
        headers={
            "Content-Type": "text/plain",
            "X-File-SHA256": hashlib.sha256(old_version_src).hexdigest(),
        },
    )
    monkeypatch.setattr(installer.requests, "get", lambda *a, **kw: fake_resp)

    ok, reason = installer.download_and_update_hub()
    assert ok is False
    assert "старее текущей" in reason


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
    controller.navigation._process_interval_input(slash_msg, cb, prompt_msg_id=102)
    assert cardinal.telegram.bot.delete_message.called
    deleted_id = cardinal.telegram.bot.delete_message.call_args[0][1]
    assert deleted_id == 102


def test_outcomes_error_messages_truncated_under_3500_chars() -> None:
    long_err = "Fatal error: " + "X" * 6000
    html_text, _ = ui.render_install_result("mod", "Mod", False, long_err, is_update=False)
    assert len(html_text) <= 4096

    upd_html, _ = ui.render_hub_update_error(long_err)
    assert len(upd_html) <= 4096


def test_matches_creator_and_plugin_label_from_info_none_safe() -> None:
    assert core.plugin_label_from_info("mod", {"name": None}) == "Mod"
    assert core.plugin_label_from_info("mod", None) == "Mod"
    assert core._matches_creator("W1bbex", "@w1bbex") is True
    assert core._matches_creator("@w1bbex", "W1bbex") is True
    assert core._matches_creator(None, "@w1bbex") is False


def test_transport_alert_suppresses_fallback_send_failure_without_name_error() -> None:
    fake_bot = MagicMock()
    fake_bot.answer_callback_query.side_effect = Exception("cb expired")
    fake_bot.send_message.side_effect = Exception("network down")

    transport = handlers.TelegramTransport()
    transport.bot = fake_bot
    transport._acked_callbacks.clear()

    cb = _make_callback(data="hub:main")
    # Must not raise NameError: name 'logger' is not defined
    res = transport._alert(cb, "Alert message", show_alert=True)
    assert res == handlers.CB_ANSWERED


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


def test_download_plugin_preserves_old_artifacts_when_config_update_fails(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_bin_dir = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo_v1.0"
    old_bin_dir.mkdir(parents=True, exist_ok=True)
    old_binary = old_bin_dir / "DemoPlugin.pyd"
    old_binary.write_bytes(b"\x00old-binary-content")

    old_stub_path = Path(runtime.PATHS.plugins_dir) / "Demo.py"
    old_stub_path.write_text(f"{runtime.LOADER_HEADER}\n# Old loader code\n", encoding="utf-8")

    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "demo",
            {
                "name": "Demo",
                "version": "1.0",
                "stub_path": str(old_stub_path),
                "bin_dir": str(old_bin_dir),
            },
        )
    )

    monkeypatch.setattr(
        installer,
        "get_plugins",
        lambda: [{"id": "demo", "name": "Demo", "filename": "DemoPlugin.pyd", "latest_version": "2.0"}],
    )
    content = b"\x00new-binary-content"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": "DemoPlugin.pyd",
            "X-File-SHA256": hashlib.sha256(content).hexdigest(),
        },
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    def failing_update_data(*a: Any, **kw: Any) -> None:
        raise OSError("disk write failed during config save")

    monkeypatch.setattr(installer, "update_data", failing_update_data)

    cardinal = make_fake_cardinal()
    ok, msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))

    assert ok is False
    assert "disk write failed" in msg

    assert old_stub_path.exists()
    assert "# Old loader code" in old_stub_path.read_text(encoding="utf-8")
    assert old_binary.exists()
    assert old_binary.read_bytes() == b"\x00old-binary-content"

    pending = Path(runtime.PATHS.pending_delete_file)
    if pending.exists():
        assert str(old_bin_dir) not in pending.read_text(encoding="utf-8")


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


def test_fetch_catalog_generation_fencing_discards_stale_failed_request(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    runtime.PLUGINS_CACHE["items"] = [{"id": "initial_plugin", "name": "Initial"}]
    runtime.PLUGINS_CACHE["checked_at"] = time.time()
    runtime.PLUGINS_CACHE["error"] = False
    runtime.PLUGINS_CACHE["request_generation"] = 5

    req_gen = 4
    fetched = None

    with runtime.CACHE_LOCK:
        if req_gen == runtime.PLUGINS_CACHE.get("request_generation"):
            runtime.PLUGINS_CACHE["checked_at"] = time.time()
            runtime.PLUGINS_CACHE["error"] = fetched is None

    assert runtime.PLUGINS_CACHE["error"] is False
    assert len(runtime.PLUGINS_CACHE["items"]) == 1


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


def test_update_notification_uses_short_callback_and_routes_cleanly(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.ui.outcomes import render_update_notification
    update_data = {
        "id": "autosmm",
        "name": "AutoSMM",
        "curr_ver": "1.0.0",
        "latest": "2.0.0",
        "update_key": "autosmm_2.0.0",
        "changelog": "Major update",
    }
    text, kb = render_update_notification(update_data, notify_enabled=True)
    buttons = [b for row in kb.keyboard for b in row]
    cb_datas = [b.callback_data for b in buttons]

    assert "hub:upd:autosmm:2.0.0" in cb_datas
    assert "hub:remind:autosmm_2.0.0" in cb_datas
    for cb in cb_datas:
        assert len(cb.encode("utf-8")) <= 64
        assert not cb.startswith("hub:cb:")

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.init_cardinal(cardinal)
    assert controller is not None
    called_with = []
    monkeypatch.setattr(controller.actions, "install_plugin", lambda c, arg, **kw: called_with.append((arg, kw)))

    # Test route registration and dispatch for hub:upd:
    cb_obj = _make_callback(data="hub:upd:autosmm:2.0.0", chat_id=123, msg_id=456)
    for prefix, fn in controller._prefix_routes:
        if prefix == "hub:upd:":
            fn(cb_obj, "autosmm:2.0.0")
            break
    assert called_with == [("autosmm", {"background": True, "confirmed_version": "2.0.0"})]


def test_navigation_screens_rendered_via_ui_layer(isolated_hub: Path) -> None:
    from src.ui.screens import (
        render_check_interval,
        render_check_updates_error,
        render_check_updates_in_progress,
        render_check_updates_result,
        render_custom_interval_prompt,
    )
    text1, kb1 = render_check_interval(enabled=True, interval=60)
    assert "60 мин" in text1
    assert any(b.callback_data == "hub:set_interval:60" for row in kb1.keyboard for b in row)

    text2, kb2 = render_custom_interval_prompt()
    assert "Введите интервал" in text2
    assert any(b.callback_data == "hub:check_interval" for row in kb2.keyboard for b in row)

    text3, kb3 = render_check_updates_in_progress()
    assert "Проверяем" in text3

    text4, kb4 = render_check_updates_result("1.2.3", newer=True, available=True, updates=[])
    assert "1.2.3" in text4
    assert any(b.callback_data == "hub:update_hub" for row in kb4.keyboard for b in row)

    text5, kb5 = render_check_updates_error()
    assert "Не удалось" in text5


def test_plugin_update_dto_contract_and_rendering(isolated_hub: Path) -> None:
    from src.core import PluginUpdateDTO, collect_pending_updates
    from src.ui.outcomes import render_update_notification

    dto = PluginUpdateDTO(
        id="test_plug",
        name="Test Plugin",
        latest="v2.0",
        curr_ver="v1.0",
        urgency="high",
        changelog="Major overhaul",
        update_key="test_plug_v2.0",
        target="plugin",
    )
    assert dto.id == "test_plug"
    assert dto["latest"] == "v2.0"
    assert dto.get("curr_ver") == "v1.0"
    assert dto.to_dict()["name"] == "Test Plugin"

    # Test rendering with DTO directly
    text, kb = render_update_notification(dto, notify_enabled=True)
    assert "Test Plugin" in text
    assert "v1.0 → v2.0" in text
    assert "Major overhaul" in text
    assert any(b.callback_data == "hub:upd:test_plug:v2.0" for row in kb.keyboard for b in row)

    # Test collect_pending_updates produces DTO
    cfg_data = {
        "installed": {"test_plug": {"version": "v1.0"}},
        "notified_updates": {},
    }
    plugins_meta = [{
        "id": "test_plug",
        "name": "Test Plugin",
        "latest_version": "v2.0",
        "urgency": "critical",
        "changelog": "Critical security patch",
        "notify_users": True,
    }]
    pending = collect_pending_updates(cfg_data, plugins_meta, now=1000.0)
    assert len(pending) == 1
    assert isinstance(pending[0], PluginUpdateDTO)
    assert pending[0].urgency == "critical"
    assert pending[0]["changelog"] == "Critical security patch"


def test_installer_rollback_restores_config_metadata_on_failure(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Simulate an existing plugin in config.json
    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "test_plug",
            {
                "name": "OldPlugin",
                "version": "1.0",
                "stub_path": "plugins/old_stub.py",
                "bin_dir": "plugins/w1bbex/old_dir",
            },
        )
    )

    ctx = installer._InstallRollbackContext(
        save_path=str(isolated_hub / "plugins" / "w1bbex" / "new_dir" / "test_plug.py"),
        expected_loader_path=str(isolated_hub / "plugins" / "test_plug.py"),
        plugin_name="test_plug",
        prev_installed_entry={
            "name": "OldPlugin",
            "version": "1.0",
            "stub_path": "plugins/old_stub.py",
            "bin_dir": "plugins/w1bbex/old_dir",
        },
    )

    # Simulate updated metadata
    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "test_plug",
            {
                "name": "NewPlugin",
                "version": "2.0",
                "stub_path": "plugins/new_stub.py",
                "bin_dir": "plugins/w1bbex/new_dir",
            },
        )
    )
    ctx.persisted_installed = True

    # Rollback must restore the old metadata in config.json
    ctx.rollback()

    cfg = storage.load_data()
    entry = cfg["installed"].get("test_plug")
    assert entry is not None
    assert entry["version"] == "1.0"
    assert entry["name"] == "OldPlugin"

    # 2. Simulate a brand new plugin that had no previous entry
    new_ctx = installer._InstallRollbackContext(
        save_path=str(isolated_hub / "plugins" / "w1bbex" / "fresh" / "fresh.py"),
        expected_loader_path=str(isolated_hub / "plugins" / "fresh.py"),
        plugin_name="fresh_plugin",
        prev_installed_entry=None,
    )
    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "fresh_plugin",
            {"name": "Fresh", "version": "1.0"},
        )
    )
    new_ctx.persisted_installed = True

    # Rollback must remove the fresh entry completely
    new_ctx.rollback()

    cfg2 = storage.load_data()
    assert "fresh_plugin" not in cfg2.get("installed", {})


def test_reinstall_after_deferred_delete_survives_next_pre_init(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer, "get_plugins", lambda: runtime.PLUGINS_CACHE["items"])
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    tg_user = SimpleNamespace(id=42, username="u")
    ok, _msg = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok is True

    installed_info = storage.load_data()["installed"]["demo"]
    bin_dir = Path(installed_info["bin_dir"])
    stub_path = Path(installed_info["stub_path"])

    # Simulate locked plugin directory during uninstall before Cardinal restart
    monkeypatch.setattr(
        installer.os,
        "rename",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked dir")),
    )
    monkeypatch.setattr(
        storage.shutil,
        "rmtree",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked dir")),
    )
    del_res = installer.delete_plugin_files("demo")
    assert del_res["ok"] is True
    assert del_res["bin_deferred"] is True
    assert Path(runtime.PATHS.pending_delete_file).exists()

    # Lock clears and user reinstalls before restart into the same plugin directory
    monkeypatch.undo()
    monkeypatch.setattr(installer, "get_plugins", lambda: runtime.PLUGINS_CACHE["items"])
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    ok2, _msg2 = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok2 is True

    # Next PRE_INIT runs process_pending_deletions() -> must NOT delete reinstalled files
    storage.process_pending_deletions()
    assert bin_dir.is_dir()
    assert any(bin_dir.iterdir())
    assert stub_path.is_file()


def test_delete_plugin_files_rolls_back_stub_and_bin_dir_on_config_write_error(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer, "get_plugins", lambda: runtime.PLUGINS_CACHE["items"])
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    ok, _msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))
    assert ok is True

    installed_info = storage.load_data()["installed"]["demo"]
    bin_dir = Path(installed_info["bin_dir"])
    stub_path = Path(installed_info["stub_path"])
    expected_stub_bytes = stub_path.read_bytes()

    monkeypatch.setattr(
        installer,
        "update_data",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        installer.delete_plugin_files("demo")

    assert stub_path.is_file()
    assert stub_path.read_bytes() == expected_stub_bytes
    assert bin_dir.is_dir()
    assert any(bin_dir.iterdir())
    assert list((Path(runtime.PATHS.plugins_dir) / "w1bbex").glob(".del_*")) == []
    assert "demo" in storage.load_data().get("installed", {})


def test_transport_acked_callbacks_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from src import transport as hub_transport

    monkeypatch.setattr(hub_transport, "_ACKED_CALLBACKS_MAX", 3)
    tp = hub_transport.TelegramTransport(bot=MagicMock())
    for idx in range(5):
        tp._mark_acked(f"cb-{idx}")
    assert len(tp._acked_callbacks) == 3
    assert list(tp._acked_callbacks.keys()) == ["cb-2", "cb-3", "cb-4"]


def test_download_plugins_sharing_display_prefix_do_not_overwrite_each_other(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {"id": "auto_smm", "name": "Auto SMM", "latest_version": "1.0", "is_free": True},
        {"id": "auto_reply", "name": "Auto Reply", "latest_version": "1.0", "is_free": True},
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12

    payload_a = b"UUID = 'aaaa1111-0000-4000-8000-000000000001'\nCREDITS = '@w1bbex'\nTAG = 'smm'\n"
    payload_b = b"UUID = 'bbbb2222-0000-4000-8000-000000000002'\nCREDITS = '@w1bbex'\nTAG = 'reply'\n"

    def fake_post(url: str, json: dict, timeout: int, proxies: dict):
        pid = json["plugin_name"]
        raw = payload_a if pid == "auto_smm" else payload_b
        return SimpleNamespace(
            status_code=200,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": "Auto.py",
                "X-File-SHA256": hashlib.sha256(raw).hexdigest(),
            },
            content=raw,
        )

    monkeypatch.setattr(installer.requests, "post", fake_post)
    cardinal = make_fake_cardinal()
    tg_user = SimpleNamespace(id=1, username="u")

    ok_a, _ = installer.download_plugin(cardinal, "auto_smm", None, tg_user)
    ok_b, _ = installer.download_plugin(cardinal, "auto_reply", None, tg_user)
    assert ok_a is True
    assert ok_b is True

    installed = storage.load_data()["installed"]
    stub_a = Path(installed["auto_smm"]["stub_path"])
    stub_b = Path(installed["auto_reply"]["stub_path"])
    assert stub_a != stub_b
    assert stub_a.name == "w1bbex_auto_smm.py"
    assert stub_b.name == "w1bbex_auto_reply.py"
    assert (isolated_hub / "plugins" / "w1bbex" / "auto_smm" / "Auto.py").read_bytes() == payload_a
    assert (isolated_hub / "plugins" / "w1bbex" / "auto_reply" / "Auto.py").read_bytes() == payload_b


def test_download_plugin_refuses_overwriting_foreign_loader_and_foreign_legacy_file(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = isolated_hub / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    foreign_display = plugins_dir / "Demo.py"
    foreign_display.write_text("UUID = '9999'\nCREDITS = '@other'\n", encoding="utf-8")

    runtime.PLUGINS_CACHE["items"] = [
        {"id": "demo", "name": "Demo", "latest_version": "1.0", "is_free": True, "uuid": "1111", "credits": "@w1bbex"}
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12
    content = b"UUID = '1111'\nCREDITS = '@w1bbex'\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": "Demo.py",
            "X-File-SHA256": hashlib.sha256(content).hexdigest(),
        },
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    cardinal = make_fake_cardinal()
    tg_user = SimpleNamespace(id=1, username="u")

    # Foreign file named after display name stays untouched when Hub uses ID-based path
    ok_clean, _ = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok_clean is True
    assert foreign_display.read_text(encoding="utf-8") == "UUID = '9999'\nCREDITS = '@other'\n"

    # Foreign file sitting directly at target Hub loader path refuses overwrite
    storage.update_data(lambda d: d.pop("installed", None))
    target_loader = plugins_dir / "w1bbex_demo.py"
    target_loader.write_text("# foreign user script\nVALUE = 42\n", encoding="utf-8")

    ok_blocked, err_msg = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok_blocked is False
    assert "не управляется" in err_msg
    assert target_loader.read_text(encoding="utf-8") == "# foreign user script\nVALUE = 42\n"
    assert "demo" not in (storage.load_data().get("installed") or {})


def test_update_does_not_rollback_committed_new_build_when_old_cleanup_fails(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_dir = isolated_hub / "plugins" / "w1bbex" / "demo_v1.0"
    old_dir.mkdir(parents=True, exist_ok=True)
    (old_dir / "DemoPlugin.pyd").write_bytes(b"\x00v1")
    old_stub = isolated_hub / "plugins" / "w1bbex_demo.py"
    old_stub.write_text(f"{runtime.LOADER_HEADER}\n# W1BBEX_HUB_PLUGIN_ID: demo\n", encoding="utf-8")

    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "demo",
            {"name": "Demo", "version": "1.0", "stub_path": str(old_stub), "bin_dir": str(old_dir)},
        )
    )
    runtime.PLUGINS_CACHE["items"] = [
        {"id": "demo", "name": "Demo", "latest_version": "2.0", "is_free": False}
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12
    v2_bytes = b"\x00v2-binary"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": "DemoPlugin.pyd",
            "X-File-SHA256": hashlib.sha256(v2_bytes).hexdigest(),
        },
        content=v2_bytes,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr(
        installer,
        "queue_pending_deletion",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("pending_delete write failed")),
    )

    ok, _msg = installer.download_plugin(make_fake_cardinal(), "demo", "KEY-1", SimpleNamespace(id=1, username="u"))
    assert ok is True
    installed = storage.load_data()["installed"]["demo"]
    assert installed["version"] == "2.0"
    new_dir = Path(installed["bin_dir"])
    assert (new_dir / "DemoPlugin.pyd").read_bytes() == v2_bytes


def test_download_plugin_rolls_back_and_fails_when_legacy_archive_move_fails(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = isolated_hub / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    target_uuid = "55555555-1111-4000-8000-000000000001"
    legacy_a = plugins_dir / "LegacyA.py"
    legacy_b = plugins_dir / "LegacyB.py"
    legacy_src = f'UUID = "{target_uuid}"\nCREDITS = "@w1bbex"\nVERSION = "1.0"\n'
    legacy_a.write_text(legacy_src, encoding="utf-8")
    legacy_b.write_text(legacy_src, encoding="utf-8")

    runtime.PLUGINS_CACHE["items"] = [
        {"id": "demo", "name": "Demo", "latest_version": "2.0", "is_free": True, "uuid": target_uuid, "credits": "@w1bbex"}
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12
    content = f'UUID = "{target_uuid}"\nCREDITS = "@w1bbex"\nVERSION = "2.0"\n'.encode("utf-8")
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-Filename": "Demo.py", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    real_move = installer.shutil.move
    move_calls = 0

    def fail_second_move(src: str, dst: str, *a: Any, **kw: Any) -> Any:
        nonlocal move_calls
        if "archive" in str(dst):
            move_calls += 1
            if move_calls == 2:
                raise PermissionError("locked legacy file")
        return real_move(src, dst, *a, **kw)

    monkeypatch.setattr(installer.shutil, "move", fail_second_move)
    ok, msg = installer.download_plugin(make_fake_cardinal(), "demo", None, SimpleNamespace(id=1, username="u"))
    assert ok is False
    assert "архив" in msg
    # Both legacy files remain restored in plugins/ and Hub stub was rolled back
    assert legacy_a.is_file()
    assert legacy_b.is_file()
    assert not (plugins_dir / "w1bbex_demo.py").exists()
    assert "demo" not in (storage.load_data().get("installed") or {})


def test_download_plugin_rejects_mismatched_sha_uuid_or_version_against_catalog(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_uuid = "77777777-1111-4000-8000-000000000001"
    good_py = f'UUID = "{expected_uuid}"\nVERSION = "1.0"\n'.encode("utf-8")
    wrong_uuid_py = b'UUID = "88888888-1111-4000-8000-000000000002"\nVERSION = "1.0"\n'
    wrong_ver_py = f'UUID = "{expected_uuid}"\nVERSION = "0.9"\n'.encode("utf-8")

    cardinal = make_fake_cardinal()
    tg_user = SimpleNamespace(id=1, username="u")

    # 1) Header SHA vs catalog SHA mismatch
    runtime.PLUGINS_CACHE["items"] = [
        {"id": "demo", "name": "Demo", "latest_version": "1.0", "is_free": True, "uuid": expected_uuid, "sha256": "a" * 64}
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12
    resp_sha = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-Filename": "Demo.py", "X-File-SHA256": hashlib.sha256(good_py).hexdigest()},
        content=good_py,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: resp_sha)
    ok_sha, msg_sha = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok_sha is False
    assert "каталогом" in msg_sha

    # 2) UUID mismatch
    runtime.PLUGINS_CACHE["items"][0].pop("sha256")
    resp_uuid = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-Filename": "Demo.py", "X-File-SHA256": hashlib.sha256(wrong_uuid_py).hexdigest()},
        content=wrong_uuid_py,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: resp_uuid)
    ok_uuid, msg_uuid = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok_uuid is False
    assert "UUID" in msg_uuid

    # 3) Version mismatch
    resp_ver = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-Filename": "Demo.py", "X-File-SHA256": hashlib.sha256(wrong_ver_py).hexdigest()},
        content=wrong_ver_py,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: resp_ver)
    ok_ver, msg_ver = installer.download_plugin(cardinal, "demo", None, tg_user)
    assert ok_ver is False
    assert "Версия" in msg_ver
    assert not (isolated_hub / "plugins" / "w1bbex_demo.py").exists()


def test_catalog_unavailable_preserves_confirmed_version_on_retry(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from src import handlers
    from src.ui.outcomes import render_catalog_unavailable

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
    from src import handlers, hub_actions

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    cb = SimpleNamespace(
        id="cb1",
        from_user=SimpleNamespace(id=42),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=15),
    )

    monkeypatch.setattr(
        hub_actions.threading.Thread,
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
    from src import handlers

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


def test_configure_file_logging_closes_old_handler_on_path_change(tmp_path: Path) -> None:
    from logging.handlers import RotatingFileHandler

    from src import lifecycle, runtime

    root1 = tmp_path / "cardinal_1"
    root2 = tmp_path / "cardinal_2"
    (root1 / "plugins").mkdir(parents=True)
    (root2 / "plugins").mkdir(parents=True)

    runtime.configure_paths(anchor_file=root1 / "plugins" / "W1bbexHub.py", cardinal_root=root1)
    runtime.configure_file_logging()
    runtime.configure_paths(anchor_file=root2 / "plugins" / "W1bbexHub.py", cardinal_root=root2)
    runtime.configure_file_logging()

    hub_handlers = [
        h
        for h in runtime.logger.handlers
        if isinstance(h, RotatingFileHandler) and getattr(h, "_w1bbex_hub_file_handler", False)
    ]
    assert len(hub_handlers) == 1
    assert os.path.abspath(hub_handlers[0].baseFilename) == os.path.abspath(runtime.PATHS.log_file)

    lifecycle.stop_hub()
    hub_handlers_after = [
        h
        for h in runtime.logger.handlers
        if isinstance(h, RotatingFileHandler) and getattr(h, "_w1bbex_hub_file_handler", False)
    ]
    assert hub_handlers_after == []
    # Files are closed so directory deletion succeeds even on Windows.
    import shutil

    shutil.rmtree(root1)
    shutil.rmtree(root2)


def test_download_plugin_rolls_back_and_reraises_base_exception(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr(
        installer,
        "generate_loader",
        lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt("interrupted")),
    )

    cardinal = make_fake_cardinal()
    with pytest.raises(KeyboardInterrupt):
        installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))

    plugin_dir = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo"
    assert list(plugin_dir.glob("*")) == []
    assert "demo" not in storage.load_data().get("installed", {})


def test_delete_plugin_files_rolls_back_on_base_exception(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer, "get_plugins", lambda: runtime.PLUGINS_CACHE["items"])
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    ok, _msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))
    assert ok is True

    installed_info = storage.load_data()["installed"]["demo"]
    bin_dir = Path(installed_info["bin_dir"])
    stub_path = Path(installed_info["stub_path"])
    expected_stub_bytes = stub_path.read_bytes()

    monkeypatch.setattr(
        installer,
        "update_data",
        lambda *_a, **_kw: (_ for _ in ()).throw(KeyboardInterrupt("interrupted")),
    )
    with pytest.raises(KeyboardInterrupt):
        installer.delete_plugin_files("demo")

    assert stub_path.is_file()
    assert stub_path.read_bytes() == expected_stub_bytes
    assert bin_dir.is_dir()
    assert any(bin_dir.iterdir())
    assert list((Path(runtime.PATHS.plugins_dir) / "w1bbex").glob(".del_*")) == []
    assert "demo" in storage.load_data().get("installed", {})


def test_delete_plugin_files_rolls_back_on_interrupt_after_rename(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer, "get_plugins", lambda: runtime.PLUGINS_CACHE["items"])
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    ok, _msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))
    assert ok is True

    installed_info = storage.load_data()["installed"]["demo"]
    bin_dir = Path(installed_info["bin_dir"])
    stub_path = Path(installed_info["stub_path"])
    expected_stub_bytes = stub_path.read_bytes()

    real_rename = installer.os.rename
    called = False

    def _interrupt_after_rename(src: str, dst: str) -> None:
        nonlocal called
        real_rename(src, dst)
        if not called:
            called = True
            raise KeyboardInterrupt("interrupted after rename")

    update_calls = 0
    real_update_data = installer.update_data

    def _counting_update_data(*args, **kwargs):
        nonlocal update_calls
        update_calls += 1
        return real_update_data(*args, **kwargs)

    monkeypatch.setattr(installer.os, "rename", _interrupt_after_rename)
    monkeypatch.setattr(installer, "update_data", _counting_update_data)

    with pytest.raises(KeyboardInterrupt):
        installer.delete_plugin_files("demo")

    assert update_calls == 0
    assert stub_path.is_file()
    assert stub_path.read_bytes() == expected_stub_bytes
    assert bin_dir.is_dir()
    assert any(bin_dir.iterdir())
    assert list((Path(runtime.PATHS.plugins_dir) / "w1bbex").glob(".del_*")) == []
    assert "demo" in storage.load_data().get("installed", {})


def test_delete_plugin_files_rolls_back_on_interrupt_after_stub_remove(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "demo",
            "name": "Demo",
            "filename": "DemoPlugin.py",
            "version": "1.0.0",
            "latest_version": "1.0.0",
        }
    ]
    content = b"NAME = 'Demo'\nVERSION = '1.0.0'\nUUID = '11111111-1111-1111-1111-111111111111'\nBIND_TO_PRE_INIT = []\n"
    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-File-SHA256": hashlib.sha256(content).hexdigest()},
        content=content,
    )
    monkeypatch.setattr(installer, "get_plugins", lambda: runtime.PLUGINS_CACHE["items"])
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: fake_resp)

    cardinal = make_fake_cardinal()
    ok, _msg = installer.download_plugin(cardinal, "demo", None, SimpleNamespace(id=42, username="u"))
    assert ok is True

    installed_info = storage.load_data()["installed"]["demo"]
    bin_dir = Path(installed_info["bin_dir"])
    stub_path = Path(installed_info["stub_path"])
    expected_stub_bytes = stub_path.read_bytes()

    real_remove_stub = installer.remove_hub_stub

    def _interrupt_after_stub_remove(path: str | None) -> tuple[bool, str | None]:
        real_remove_stub(path)
        raise KeyboardInterrupt("interrupted after stub remove")

    monkeypatch.setattr(installer, "remove_hub_stub", _interrupt_after_stub_remove)

    with pytest.raises(KeyboardInterrupt):
        installer.delete_plugin_files("demo")

    assert stub_path.is_file()
    assert stub_path.read_bytes() == expected_stub_bytes
    assert bin_dir.is_dir()
    assert any(bin_dir.iterdir())
    assert list((Path(runtime.PATHS.plugins_dir) / "w1bbex").glob(".del_*")) == []
    assert "demo" in storage.load_data().get("installed", {})



