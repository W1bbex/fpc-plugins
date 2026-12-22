"""Tests for post-restart reporting, update checker loops, and W1bbexHub.py bundle."""

from __future__ import annotations

import importlib.util
import logging
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import build as hub_build
import pytest
from conftest import REPO_ROOT, make_fake_cardinal
from hub import (
    handlers,
    hub_api,
    installer,
    lifecycle,
    post_restart,
    runtime,
    storage,
)


def test_delayed_report_ignores_marker_created_after_it_was_scheduled(isolated_hub: Path) -> None:
    cardinal = make_fake_cardinal()
    storage.save_pending_restart({"action": "hub", "chat_id": 777, "target_version": runtime.VERSION})
    expected = storage.peek_pending_restart(300)
    assert expected is not None
    storage.save_pending_restart({"action": "hub", "chat_id": 888, "target_version": runtime.VERSION})

    assert not post_restart.process_post_restart_notice(cardinal, expected=expected)

    current = storage.peek_pending_restart(300)
    assert current is not None and current["chat_id"] == 888
    cardinal.telegram.bot.send_message.assert_not_called()


@pytest.fixture
def _cleanup_bundle_artifacts():
    orig_meta = list(sys.meta_path)
    orig_modules = set(sys.modules.keys())
    yield
    hub_logger = logging.getLogger("FPC.W1bbexHub")
    for handler in list(hub_logger.handlers):
        try:
            handler.close()
        except Exception:
            pass
        hub_logger.removeHandler(handler)

    sys.meta_path[:] = [
        f for f in sys.meta_path
        if getattr(f, "_bundle_id", None) != "_w1bbex_hub_src"
        and f in orig_meta
    ]

    for mod_name in list(sys.modules.keys()):
        if mod_name not in orig_modules and (
            mod_name == "_w1bbex_hub_src" or mod_name.startswith(("_w1bbex_hub_src.", "W1bbexHub_"))
        ):
            sys.modules.pop(mod_name, None)


def test_update_checker_loop_sleeps_when_no_plugins_installed(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop_event = threading.Event()
    wait_timeouts: list[float] = []

    def fake_wait(timeout: float) -> bool:
        wait_timeouts.append(timeout)
        if len(wait_timeouts) >= 3:
            stop_event.set()
            return True
        return False

    monkeypatch.setattr(stop_event, "wait", fake_wait)
    monkeypatch.setattr(lifecycle.UPDATE_WAKE_EVENT, "wait", fake_wait)
    lifecycle._update_checker_loop(make_fake_cardinal(), stop_event)
    assert wait_timeouts == [
        runtime.UPDATE_CHECK_INITIAL_DELAY_SECONDS,
        runtime.UPDATE_CHECK_INTERVAL_SECONDS,
        runtime.UPDATE_CHECK_INTERVAL_SECONDS,
    ]


def test_run_update_check_cycle_preserves_concurrent_key_updates(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "notify_hub_update", lambda *args: 0)
    storage.save_data(
        {
            "keys": {"autooffline": "AO-1"},
            "installed": {"autooffline": {"version": "v1.0"}},
            "owner_tg_id": 777,
            "notify_updates": True,
        }
    )
    monkeypatch.setattr(
        hub_api,
        "get_plugins",
        lambda: [
            {
                "id": "autooffline",
                "name": "AutoOffline",
                "latest_version": "v2.0",
                "urgency": "high",
                "changelog": "Fix <bug>",
                "notify_users": True,
            }
        ],
    )

    cardinal = make_fake_cardinal()

    def send_and_simulate_concurrent_key(chat_id: int, text: str, **kw):
        assert "&lt;bug&gt;" in text
        storage.update_data(lambda d: d.setdefault("keys", {}).__setitem__("autochannel", "AC-NEW"))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), text=text)

    cardinal.telegram.bot.send_message.side_effect = send_and_simulate_concurrent_key
    sent = lifecycle.run_update_check_cycle(cardinal)
    assert sent == 1

    final_data = storage.load_data()
    assert final_data["keys"]["autochannel"] == "AC-NEW"
    assert final_data["notified_updates"]["autooffline_v2.0"] == -1


def test_built_w1bbex_hub_bundle_matches_cardinal_and_server_contracts(
    tmp_path: Path, _cleanup_bundle_artifacts: None
) -> None:
    built_path = hub_build.build(tmp_path / "W1bbexHub.py")
    raw = built_path.read_bytes()
    text = raw.decode("utf-8")

    # Matches VDS /hub/v1/init line regex
    versions = [
        m.group(1)
        for line in text.splitlines()
        if (m := re.search(r'^VERSION\s*=\s*[\'"]([^\'"]+)[\'"]', line))
    ]
    assert versions == [runtime.VERSION]

    # Passes client self-update AST validation
    valid, err = installer.validate_hub_source(raw, "text/plain")
    assert valid is True, err

    # Loads cleanly into a Cardinal plugin slot directory
    cardinal_root = tmp_path / "Cardinal"
    plugin_slot = cardinal_root / "plugins" / "W1bbexHub.py"
    plugin_slot.parent.mkdir(parents=True, exist_ok=True)
    plugin_slot.write_bytes(raw)

    spec = importlib.util.spec_from_file_location("W1bbexHub_test_slot", plugin_slot)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.NAME == runtime.NAME
    assert mod.VERSION == runtime.VERSION
    assert mod.UUID == runtime.UUID
    assert len(mod.BIND_TO_PRE_INIT) == 1
    assert len(mod.BIND_TO_POST_INIT) == 1

    fake_cardinal = make_fake_cardinal(authorized_users={1})
    controller = mod.init_cardinal(fake_cardinal)
    versioned_update = SimpleNamespace(data="hub:download_hub:1.0")
    assert sum(predicate(versioned_update) for _, predicate in fake_cardinal.telegram.cbq_routes) == 1
    assert len(fake_cardinal.telegram.msg_routes) == 3
    assert callable(mod.BIND_TO_DELETE)
    assert controller is not None
    assert (cardinal_root / "storage" / "w1bbex" / "Hub" / "logs" / "w1bbex_hub.log").exists()

    # Keep committed root W1bbexHub.py identical to build output
    assert (REPO_ROOT / "W1bbexHub.py").read_bytes() == raw


def test_build_normalizes_crlf_sources_to_lf_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lf_src = tmp_path / "src_lf"
    crlf_src = tmp_path / "src_crlf"
    shutil.copytree(hub_build.SRC_DIR, lf_src, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(hub_build.SRC_DIR, crlf_src, ignore=shutil.ignore_patterns("__pycache__"))

    for py_file in crlf_src.rglob("*.py"):
        raw_lf = py_file.read_bytes().replace(b"\r\n", b"\n")
        py_file.write_bytes(raw_lf.replace(b"\n", b"\r\n"))

    lf_out = tmp_path / "lf_bundle.py"
    crlf_out = tmp_path / "crlf_bundle.py"

    monkeypatch.setattr(hub_build, "SRC_DIR", lf_src)
    hub_build.build(lf_out)
    monkeypatch.setattr(hub_build, "SRC_DIR", crlf_src)
    hub_build.build(crlf_out)

    assert crlf_out.read_bytes() == lf_out.read_bytes()
    assert b"\\r\\n" not in crlf_out.read_bytes()
    assert "\\r" not in hub_build._format_source_literal("a = 1\r\nb = 2\r\n")


def test_delete_restart_post_init_and_open_plugin_full_roundtrip(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_uuid = "a6ccb3f1-3e7b-4984-9e4c-01d3ea7e0ad8"
    plugin_entry = {
        "id": "autosmm",
        "name": "AutoSMM",
        "latest_version": "1.0.1",
        "is_free": True,
        "uuid": target_uuid,
        "credits": "@w1bbex",
    }
    monkeypatch.setattr(hub_api, "get_plugins", lambda: [plugin_entry])

    # Prepare installed plugin on disk + user storage data + license key
    bin_dir = isolated_hub / "plugins" / "w1bbex" / "AutoSMM"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "AutoSMM_1.0.1.py").write_text('NAME = "AutoSMM"\n', encoding="utf-8")
    stub = isolated_hub / "plugins" / "AutoSMM.py"
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    storage_dir = isolated_hub / "storage" / "w1bbex" / "AutoSMM"
    storage_dir.mkdir(parents=True, exist_ok=True)
    (storage_dir / "auto_lots.json").write_text('{"kept": true}', encoding="utf-8")

    storage.save_data({
        "keys": {"autosmm": "KEY-KEEP"},
        "installed": {
            "autosmm": {
                "name": "AutoSMM",
                "version": "1.0.1",
                "stub_path": str(stub),
                "bin_dir": str(bin_dir),
            }
        },
        "owner_tg_id": 777,
    })

    cardinal = make_fake_cardinal(authorized_users={42})
    dispatched: list[str] = []
    cardinal.telegram.bot.message_handlers = [
        {"function": lambda m: dispatched.append(m.text), "filters": {"commands": ["autosmm"]}}
    ]
    cardinal.plugins = {
        target_uuid: SimpleNamespace(
            name="AutoSMM",
            version="1.0.1",
            uuid=target_uuid,
            path="plugins/AutoSMM.py",
            enabled=True,
            commands={"autosmm": "Управление AutoSMM"},
            settings_page=False,
        )
    }
    controller = handlers.HubController(cardinal)
    cb = SimpleNamespace(
        id="cb-ops",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=25),
    )

    # Clicking open executes /autosmm handler directly
    controller.actions.open_plugin_handler(cb, "autosmm")
    assert dispatched == ["/autosmm"]

    # Delete confirms with install token -> removes stub + bin_dir, keeps storage + key, and offers restart callback
    controller.actions.delete_confirm_handler(cb, "autosmm")
    confirm_markup = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    delete_cb = next(
        btn.callback_data
        for row in confirm_markup.keyboard
        for btn in row
        if str(getattr(btn, "callback_data", "")).startswith("hub:delete:autosmm:")
    )
    controller.actions.delete_plugin_handler(cb, delete_cb.removeprefix("hub:delete:"))
    assert not stub.exists()
    assert not bin_dir.exists()
    assert (storage_dir / "auto_lots.json").is_file()
    assert storage.load_data()["keys"]["autosmm"] == "KEY-KEEP"
    del_text = cardinal.telegram.bot.edit_message_text.call_args.args[0]
    assert "AutoSMM.py" in del_text
    assert "storage/w1bbex/AutoSMM/" in del_text
    del_markup = cardinal.telegram.bot.edit_message_text.call_args.kwargs["reply_markup"]
    del_cbs = [btn.callback_data for row in del_markup.keyboard for btn in row]
    assert "hub:restart:delete:autosmm" in del_cbs

    # Clicking restart triggers restart hook cleanly
    restarted: list[bool] = []
    monkeypatch.setattr(installer, "trigger_cardinal_restart", lambda: restarted.append(True))
    controller.actions.restart_cardinal_handler(cb, "delete:autosmm")
    assert restarted == [True]

    # Simulated post-restart: Cardinal no longer has AutoSMM loaded
    cardinal_after_del = make_fake_cardinal(authorized_users={42})
    cardinal_after_del.plugins = {}
    assert post_restart.process_post_restart_notice(cardinal_after_del) is True
    post_del_text = cardinal_after_del.telegram.bot.send_message.call_args.args[1]
    assert "полностью удалён" in post_del_text

    # Now simulate post-restart after installing/activating AutoSMM -> returns UI with Open + Cardinal settings buttons
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    storage.update_data(lambda d: d.setdefault("installed", {}).__setitem__("autosmm", {
        "name": "AutoSMM",
        "version": "1.0.1",
        "stub_path": str(stub),
    }))
    storage.save_pending_restart({
        "action": "install",
        "chat_id": 777,
        "plugin_id": "autosmm",
        "plugin_name": "AutoSMM",
        "target_version": "1.0.1",
        "expected_uuid": target_uuid,
    })
    cardinal_after_inst = make_fake_cardinal(authorized_users={42})
    cardinal_after_inst.plugins = {
        target_uuid: SimpleNamespace(
            name="AutoSMM",
            version="1.0.1",
            uuid=target_uuid,
            path="plugins/AutoSMM.py",
            enabled=True,
            commands={"autosmm": "Управление AutoSMM"},
            settings_page=False,
        )
    }
    assert post_restart.process_post_restart_notice(cardinal_after_inst) is True
    post_inst_text = cardinal_after_inst.telegram.bot.send_message.call_args.args[1]
    post_inst_kb = cardinal_after_inst.telegram.bot.send_message.call_args.kwargs["reply_markup"]
    post_cbs = [btn.callback_data for row in post_inst_kb.keyboard for btn in row]
    assert "/autosmm" in post_inst_text
    assert "hub:open:autosmm" in post_cbs
    assert f"45:{target_uuid}:0" in post_cbs
    assert "hub:main" in post_cbs


def test_post_restart_preserves_marker_on_send_failure_and_delivers_hub_main_menu(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    monkeypatch.setattr(installer, "trigger_cardinal_restart", lambda: True)
    monkeypatch.setattr(hub_api, "get_plugins", list)

    cb = SimpleNamespace(
        id="cb-restart-hub",
        from_user=SimpleNamespace(id=42, username="owner"),
        message=SimpleNamespace(chat=SimpleNamespace(id=777), id=321),
    )
    controller.actions.restart_cardinal_handler(cb, "hub")

    saved_pending = storage.peek_pending_restart(300)
    assert saved_pending is not None
    assert saved_pending["action"] == "hub"
    assert saved_pending["message_id"] == 321
    edited_text = cardinal.telegram.bot.edit_message_text.call_args.args[0]
    assert "3–10 секунд" not in edited_text

    # First delivery fails on both internal attempts -> marker and old message must survive
    cardinal.telegram.bot.send_message.side_effect = RuntimeError("Temporary Telegram timeout")
    assert post_restart.process_post_restart_notice(cardinal, retry_delay=0.0) is False
    assert storage.peek_pending_restart(300) is not None
    cardinal.telegram.bot.delete_message.assert_not_called()

    # Subsequent delivery succeeds -> main menu with banner is sent, old message deleted, and marker cleared
    storage.save_pending_restart(
        {
            "action": "hub",
            "chat_id": 777,
            "message_id": 321,
            "target_version": runtime.VERSION,
        }
    )
    cardinal.telegram.bot.send_message.side_effect = None
    assert post_restart.process_post_restart_notice(cardinal, retry_delay=0.0) is True
    assert storage.peek_pending_restart(300) is None
    cardinal.telegram.bot.delete_message.assert_called_with(777, 321)

    delivered_text = cardinal.telegram.bot.send_message.call_args.args[1]
    delivered_kb = cardinal.telegram.bot.send_message.call_args.kwargs["reply_markup"]
    delivered_btns = {btn.callback_data: btn for row in delivered_kb.keyboard for btn in row}
    assert f"W1bbex Hub обновлён до v{runtime.VERSION}" in delivered_text
    assert getattr(delivered_btns["hub:plugins_menu"], "style", None) == "success"
    assert "hub:licenses" in delivered_btns
    assert "hub:settings" in delivered_btns


def test_pre_init_fallback_delivers_when_post_init_is_stalled_and_skips_when_normal(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    monkeypatch.setattr(hub_api, "get_plugins", list)

    # 1. If post_init_cardinal completes normally, fallback must exit without sending duplicates
    storage.save_pending_restart(
        {"action": "hub", "chat_id": 777, "target_version": runtime.VERSION}
    )
    post_ev = threading.Event()
    wake_ev = threading.Event()
    stop_ev = threading.Event()
    post_ev.set()
    wake_ev.set()
    assert (
        post_restart.post_restart_fallback_watcher(
            cardinal,
            delay_seconds=0.05,
            post_init_event=post_ev,
            wake_event=wake_ev,
            stop_event=stop_ev,
        )
        is False
    )
    assert cardinal.telegram.bot.send_message.call_count == 0
    assert storage.peek_pending_restart(300) is not None

    # 2. If another plugin stalls BIND_TO_POST_INIT, fallback delivers once and clears marker
    post_ev.clear()
    wake_ev.clear()
    assert (
        post_restart.post_restart_fallback_watcher(
            cardinal,
            delay_seconds=0.01,
            post_init_event=post_ev,
            wake_event=wake_ev,
            stop_event=stop_ev,
        )
        is True
    )
    assert cardinal.telegram.bot.send_message.call_count == 1
    assert storage.peek_pending_restart(300) is None

    # Delayed post_init arriving later must not re-send anything
    assert post_restart.process_post_restart_notice(cardinal, retry_delay=0.0) is False
    assert cardinal.telegram.bot.send_message.call_count == 1

    # 3. Concurrent entry while delivery is in flight is rejected without waiting on network lock
    storage.save_pending_restart(
        {"action": "general", "chat_id": 777, "target_version": runtime.VERSION}
    )
    concurrent_results: list[bool] = []
    orig_send = cardinal.telegram.bot.send_message.side_effect

    def slow_send(chat_id: int, text: str, **kw):
        concurrent_results.append(post_restart.process_post_restart_notice(cardinal, retry_delay=0.0))
        return orig_send(chat_id, text, **kw)

    cardinal.telegram.bot.send_message.side_effect = slow_send
    assert post_restart.process_post_restart_notice(cardinal, retry_delay=0.0) is True
    assert concurrent_results == [False]


def test_run_update_check_cycle_guards_missing_telegram_or_bot(isolated_hub: Path) -> None:
    storage.save_data({"owner_tg_id": 777, "auto_check_updates": True, "notify_updates": True})
    assert lifecycle.run_update_check_cycle(SimpleNamespace(telegram=None)) == 0
    assert lifecycle.run_update_check_cycle(SimpleNamespace(telegram=SimpleNamespace(bot=None))) == 0


def test_reload_restarts_update_loop_survives_oserror_and_cancels_timer(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    seen_cardinals: list[int] = []
    first_ran = threading.Event()
    second_cycle_after_err = threading.Event()
    reloaded_ran = threading.Event()
    oserror_raised = threading.Event()
    raise_oserror = [True]
    real_load = lifecycle.load_data

    def flaky_load():
        if raise_oserror[0]:
            raise_oserror[0] = False
            oserror_raised.set()
            raise PermissionError("temporary lock")
        return real_load()

    def fake_cycle(cardinal):
        cid = cardinal.tag
        seen_cardinals.append(cid)
        if cid == 1:
            if not first_ran.is_set():
                first_ran.set()
            else:
                second_cycle_after_err.set()
        elif cid == 2:
            reloaded_ran.set()
        return 0

    monkeypatch.setattr(lifecycle, "UPDATE_CHECK_INITIAL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(lifecycle, "run_update_check_cycle", fake_cycle)
    monkeypatch.setattr(lifecycle, "load_data", flaky_load)

    c1 = make_fake_cardinal(authorized_users={42})
    c1.tag = 1
    handlers.custom_init(c1)
    assert first_ran.wait(2)
    assert oserror_raised.wait(2)
    lifecycle.wake_update_checker()
    assert second_cycle_after_err.wait(2)
    t1 = lifecycle._STATE.update_thread

    storage.save_pending_restart({"action": "hub", "chat_id": 777, "target_version": runtime.VERSION})
    lifecycle.post_init_cardinal(c1)
    timer = post_restart.get_post_restart_state().post_restart_timer
    assert timer is not None

    lifecycle.stop_hub()
    assert getattr(timer, "finished", None) is not None and timer.finished.is_set()
    assert post_restart.get_post_restart_state().post_restart_timer is None

    c2 = make_fake_cardinal(authorized_users={42})
    c2.tag = 2
    handlers.custom_init(c2)
    assert reloaded_ran.wait(2)
    t2 = lifecycle._STATE.update_thread
    assert t2 is not None and t2 is not t1
    if t1 is not None:
        t1.join(timeout=2)
        assert not t1.is_alive()

    lifecycle.stop_hub()
    if t2 is not None:
        t2.join(timeout=2)
    time.sleep(0.01)


def test_post_init_cardinal_automatically_retries_notice_after_telegram_recovery(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cardinal = make_fake_cardinal(authorized_users={42})
    storage.save_pending_restart(
        {
            "action": "hub",
            "chat_id": 777,
            "target_version": runtime.VERSION,
        }
    )

    monkeypatch.setattr(hub_api, "get_plugins", list)
    monkeypatch.setattr(lifecycle, "POST_RESTART_INITIAL_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(post_restart, "POST_RESTART_INTERNAL_RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(post_restart, "POST_RESTART_RETRY_DELAYS_SECONDS", (0.02, 0.02))

    attempts = 0
    cleared = threading.Event()
    real_clear = post_restart.clear_pending_restart

    def tracked_clear(expected: dict) -> None:
        real_clear(expected)
        cleared.set()

    def flaky_send(chat_id, text, **kw):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise RuntimeError("Telegram temporarily unavailable")
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), text=text, message_id=505)

    monkeypatch.setattr(post_restart, "clear_pending_restart", tracked_clear)
    cardinal.telegram.bot.send_message.side_effect = flaky_send

    lifecycle.post_init_cardinal(cardinal)
    assert cleared.wait(timeout=2.0)
    assert attempts == 3
    assert storage.peek_pending_restart(300) is None


def test_stop_hub_joins_update_and_fallback_threads_before_closing_logs(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    update_started = threading.Event()
    fallback_started = threading.Event()

    def slow_update_worker() -> None:
        update_started.set()
        time.sleep(0.08)
        events.append("update_done")

    def slow_fallback_worker() -> None:
        fallback_started.set()
        time.sleep(0.08)
        events.append("fallback_done")

    update_thread = threading.Thread(target=slow_update_worker, daemon=True)
    fallback_thread = threading.Thread(target=slow_fallback_worker, daemon=True)
    update_thread.start()
    fallback_thread.start()
    assert update_started.wait(1.0)
    assert fallback_started.wait(1.0)

    lifecycle._STATE.update_thread = update_thread
    lifecycle._STATE.update_stop_event = threading.Event()
    lifecycle._STATE.update_wake_event = threading.Event()
    pr_state = post_restart.get_post_restart_state()
    pr_state.fallback_thread = fallback_thread
    pr_state.fallback_stop_event = threading.Event()

    monkeypatch.setattr(lifecycle, "close_file_logging", lambda: events.append("logs_closed"))

    lifecycle.stop_hub(timeout=2.0)

    assert not update_thread.is_alive()
    assert not fallback_thread.is_alive()
    assert events.index("update_done") < events.index("logs_closed")
    assert events.index("fallback_done") < events.index("logs_closed")


def test_post_restart_deletes_old_message_only_after_send_succeeds(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def _fail_send(*_a, **_kw):
        events.append("send_fail")
        raise RuntimeError("tg down")

    def _record_delete(*_a, **_kw):
        events.append("delete")

    bot_fail = SimpleNamespace(send_message=_fail_send, delete_message=_record_delete)
    monkeypatch.setattr(post_restart, "clear_pending_restart", lambda *_a, **_kw: None)
    assert post_restart._deliver_post_restart_message(
        bot_fail, 1, {"message_id": 99, "action": "general"}, "Done", None, 0.0
    ) is False
    assert "delete" not in events

    events.clear()
    bot_ok = SimpleNamespace(
        send_message=lambda *_a, **_kw: events.append("send_ok"),
        delete_message=_record_delete,
    )
    assert post_restart._deliver_post_restart_message(
        bot_ok, 1, {"message_id": 99, "action": "general"}, "Done", None, 0.0
    ) is True
    assert events == ["send_ok", "delete"]


def test_stop_hub_joins_tracked_threads_before_closing_logs(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    started = threading.Event()

    def worker() -> None:
        started.set()
        time.sleep(0.06)
        events.append("bg_done")

    runtime.start_tracked_thread(worker, name="test-tracked")
    assert started.wait(1.0)
    monkeypatch.setattr(lifecycle, "close_file_logging", lambda: events.append("logs_closed"))

    lifecycle.stop_hub(timeout=2.0)

    assert "bg_done" in events
    assert events.index("bg_done") < events.index("logs_closed")


def test_update_checker_loop_preserves_wakeup_fired_during_cycle(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop_event = threading.Event()
    wake_event = threading.Event()
    cycles = 0

    def fake_cycle(_cardinal) -> int:
        nonlocal cycles
        cycles += 1
        if cycles == 1:
            wake_event.set()
        elif cycles == 2:
            stop_event.set()
        return 0

    monkeypatch.setattr(lifecycle, "UPDATE_CHECK_INITIAL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(lifecycle, "run_update_check_cycle", fake_cycle)
    started = time.monotonic()
    lifecycle._update_checker_loop(make_fake_cardinal(), stop_event, wake_event)
    assert cycles == 2
    assert (time.monotonic() - started) < 2.0
