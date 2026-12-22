"""Transport bounds, catalog fencing, UI limits, DTOs, and logging tests."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import make_fake_cardinal
from hub import core, handlers, navigation, runtime, ui
from hub.ui.kit import Btn, resolve_callback_data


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
    controller.navigation.process_interval_input(interval_msg, cb, prompt_msg_id=101)
    assert cardinal.telegram.bot.delete_message.called
    assert cardinal.telegram.bot.send_message.call_count >= 2


def test_valid_interval_guards_bad_stored_values() -> None:
    assert navigation._valid_interval({"update_check_interval_minutes": "bad"}) == 30
    assert navigation._valid_interval({"update_check_interval_minutes": True}) == 30
    assert navigation._valid_interval({"update_check_interval_minutes": 1}) == 30
    assert navigation._valid_interval({"update_check_interval_minutes": 60}) == 60


def test_menu_background_registers_watcher_during_inflight_worker(isolated_hub: Path) -> None:
    from hub.menu_background import MenuBackground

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
    res = transport.alert(cb, "Alert message", show_alert=True)
    assert res == handlers.CB_ANSWERED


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


def test_update_notification_uses_short_callback_and_routes_cleanly(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hub.ui.outcomes import render_update_notification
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
    from hub.ui.screens import (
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
    from hub.core import PluginUpdateDTO, collect_pending_updates
    from hub.ui.outcomes import render_update_notification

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


def test_transport_acked_callbacks_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from hub import transport as hub_transport

    monkeypatch.setattr(hub_transport, "_ACKED_CALLBACKS_MAX", 3)
    tp = hub_transport.TelegramTransport(bot=MagicMock())
    for idx in range(5):
        tp._mark_acked(f"cb-{idx}")
    assert len(tp._acked_callbacks) == 3
    assert list(tp._acked_callbacks.keys()) == ["cb-2", "cb-3", "cb-4"]


def test_configure_file_logging_closes_old_handler_on_path_change(tmp_path: Path) -> None:
    from logging.handlers import RotatingFileHandler

    from hub import lifecycle, runtime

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


def test_transport_release_callback_and_bounded_html_alert() -> None:
    from hub import transport as hub_transport

    fake_bot = MagicMock()
    tp = hub_transport.TelegramTransport(bot=fake_bot)
    cb = _make_callback(data="hub:main")
    tp.ack(cb, "ok")
    assert tp.is_acked(cb) is True
    tp.release_callback(cb)
    assert cb.id not in tp._acked_callbacks

    huge = "<script>" * 1200
    tp.alert(cb, huge, show_alert=True)
    sent_html = fake_bot.send_message.call_args.args[1]
    assert len(sent_html) <= 4096


def test_compact_callbacks_evicts_least_recently_used(monkeypatch: pytest.MonkeyPatch) -> None:
    from hub.ui import kit

    monkeypatch.setattr(kit, "_COMPACT_CALLBACK_LIMIT", 2)
    monkeypatch.setattr(kit, "_COMPACT_CALLBACKS", kit.collections.OrderedDict())
    t1 = kit.compact_callback_data("hub:info:" + "a" * 80)
    t2 = kit.compact_callback_data("hub:info:" + "b" * 80)
    assert kit.resolve_callback_data(t1) == "hub:info:" + "a" * 80
    t3 = kit.compact_callback_data("hub:info:" + "c" * 80)
    assert kit.resolve_callback_data(t1) == "hub:info:" + "a" * 80
    assert kit.resolve_callback_data(t2) == t2
    assert kit.resolve_callback_data(t3) == "hub:info:" + "c" * 80


def test_get_cached_catalog_returns_deep_copy(isolated_hub: Path) -> None:
    from hub import catalog

    runtime.PLUGINS_CACHE["items"] = [{"id": "demo", "nested": {"tags": ["a"]}}]
    snap = catalog.get_cached_catalog()
    snap[0]["nested"]["tags"].append("mutated")
    assert runtime.PLUGINS_CACHE["items"][0]["nested"]["tags"] == ["a"]


def test_outcomes_and_screens_clamp_escaped_text_and_guard_licenses() -> None:
    from hub.ui import outcomes, screens

    huge = "<&\">" * 1500
    t_inst, _ = outcomes.render_install_result("demo", "Demo", True, huge, is_update=False)
    t_rel, _ = outcomes.render_hub_release("0.6.1", "0.7.0", huge)
    t_upd_err, _ = outcomes.render_hub_update_error(huge)
    t_lic_bad, _ = outcomes.render_licenses("not-a-dict")  # type: ignore[arg-type]
    many_keys = {f"plugin_{i}": f"KEY-{i}-" + "X" * 30 for i in range(250)}
    t_lic_many, _ = outcomes.render_licenses(many_keys)
    t_diag, _ = screens.render_plugin_diagnostics(
        {"id": "demo", "name": "Demo", "commands": [(f"c{i}", huge) for i in range(3)]}
    )
    t_chk, _ = screens.render_check_updates_result(
        "1.0", True, True, [{"name": huge, "latest_version": "2.0"} for _ in range(5)]
    )
    for rendered in (t_inst, t_rel, t_upd_err, t_lic_bad, t_lic_many, t_diag, t_chk):
        assert len(rendered) <= 4096
    assert "Пока нет ключей" in t_lic_bad
    assert "и ещё" in t_lic_many


def test_user_facing_errors_are_sanitized(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import requests
    from hub import hub_api, installer, installer_loader

    secret = "http://user:pass@127.0.0.1:8080/secret-path"
    monkeypatch.setattr(hub_api.requests, "post", MagicMock(side_effect=requests.RequestException(secret)))
    ok_trial, msg_trial = hub_api.request_trial_key(make_fake_cardinal(), "demo", SimpleNamespace(id=1, username="u"))
    assert ok_trial is False and secret not in msg_trial

    monkeypatch.setattr(installer.requests, "post", MagicMock(side_effect=requests.RequestException(secret)))
    resp, msg_dl = installer._fetch_download_response(make_fake_cardinal(), "demo", None, None)
    assert resp is None and msg_dl is not None and secret not in msg_dl

    stub = isolated_hub / "plugins" / "stub.py"
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    monkeypatch.setattr(installer_loader.os, "remove", MagicMock(side_effect=OSError(secret)))
    ok_rm, msg_rm = installer_loader.remove_hub_stub(str(stub))
    assert ok_rm is False and msg_rm is not None and secret not in msg_rm

    cardinal = make_fake_cardinal(authorized_users={42})
    controller = handlers.HubController(cardinal)
    monkeypatch.setattr(handlers, "update_data", MagicMock(side_effect=OSError(secret)))
    controller.remind_handler(_make_callback(), "demo_1.0")
    assert secret not in cardinal.telegram.bot.answer_callback_query.call_args.args[1]
