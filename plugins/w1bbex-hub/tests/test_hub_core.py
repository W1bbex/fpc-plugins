"""Unit tests for Hub version checks, identity, cache locking, and plugin inspection."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import make_fake_cardinal
from hub import core, hub_api, plugin_inspector, runtime


def test_is_newer_version_handles_downgrades_and_prefixes() -> None:
    assert core.is_newer_version("0.2.0", "0.1.0") is True
    assert core.is_newer_version("v1.0.1", "v1.0.0") is True
    assert core.is_newer_version("0.1.0", "0.2.0") is False
    assert core.is_newer_version("v1.0", "1.0") is False
    assert core.is_newer_version("1.0-beta2", "1.0-beta1") is True


def test_loaded_plugin_with_different_uuid_is_not_matched_by_name() -> None:
    cardinal = SimpleNamespace(plugins={"uuid-other": SimpleNamespace(name="Demo", uuid="uuid-other")})
    assert plugin_inspector.find_loaded_plugin(cardinal, {"name": "Demo", "uuid": "uuid-catalog"}, None) == (None, None)


def test_loader_without_build_offers_repair(isolated_hub: Path) -> None:
    stub = isolated_hub / "plugins" / "Demo.py"
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    bin_dir = isolated_hub / "plugins" / "w1bbex" / "demo"
    bin_dir.mkdir(parents=True)
    entry = {"stub_path": str(stub), "bin_dir": str(bin_dir), "version": "1.0"}

    state = plugin_inspector.inspect_plugin_state(SimpleNamespace(plugins={}), {"id": "demo", "latest_version": "1.0"}, {"demo": entry})

    assert state["status_code"] == "broken_files"
    assert not state["needs_restart"]
    assert stub.exists()


def test_identity_extractors_never_emit_none_string() -> None:
    cardinal = make_fake_cardinal(fp_id=None, fp_username=None)
    fp = hub_api.get_funpay_identity(cardinal)
    assert fp["id"] == ""
    assert fp["username"] == "-"

    cardinal_partial = SimpleNamespace(account=SimpleNamespace(id=None, user_id=None, username=None))
    fp2 = hub_api.get_funpay_identity(cardinal_partial)
    assert fp2["id"] == ""
    assert fp2["username"] == "-"

    tg = hub_api.get_telegram_identity(SimpleNamespace(id=None, username=None))
    assert tg["id"] == ""
    assert tg["username"] == ""

    tg2 = hub_api.get_telegram_identity(SimpleNamespace(id=777, username="@w1bbex"))
    assert tg2["id"] == "777"
    assert tg2["username"] == "w1bbex"


def test_get_plugins_releases_cache_lock_before_http_and_returns_copies(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_held_during_http = []

    def fake_get(url: str, timeout: int, proxies: dict):
        acquired = runtime.CACHE_LOCK.acquire(blocking=False)
        lock_held_during_http.append(not acquired)
        if acquired:
            runtime.CACHE_LOCK.release()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "success": True,
            "plugins": [{"id": "autooffline", "name": "AutoOffline", "prefix": "AO"}],
        }
        return resp

    monkeypatch.setattr(hub_api.requests, "get", fake_get)
    items = hub_api.get_plugins()
    assert lock_held_during_http == [False]
    assert len(items) == 1
    items[0]["name"] = "MUTATED"
    assert hub_api.get_plugins()[0]["name"] == "AutoOffline"


def test_inspect_plugin_state_tracks_ram_disk_and_manual_lifecycle(isolated_hub: Path) -> None:
    target_uuid = "a6ccb3f1-3e7b-4984-9e4c-01d3ea7e0ad8"
    plugin_info = {
        "id": "autosmm",
        "name": "AutoSMM",
        "latest_version": "1.0.1",
        "is_free": True,
        "uuid": target_uuid,
        "credits": "@w1bbex",
    }
    cardinal = make_fake_cardinal()
    cardinal.plugins = {}

    st_none = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, {}, {})
    assert st_none["status_code"] == "not_installed"
    assert st_none["needs_restart"] is False

    # Manual file in plugins/ detected via AST even before loading
    manual_file = isolated_hub / "plugins" / "AutoSMM_old.py"
    manual_file.write_text(f'UUID = "{target_uuid}"\nCREDITS = "@w1bbex"\nVERSION = "0.9"\n', encoding="utf-8")
    st_manual = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, {}, {})
    assert st_manual["status_code"] == "manual"
    assert st_manual["manual_files"][0]["filename"] == "AutoSMM_old.py"
    manual_file.unlink()

    # Installed on disk, not yet loaded in RAM -> restart_install
    stub = isolated_hub / "plugins" / "AutoSMM.py"
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    installed = {"autosmm": {"name": "AutoSMM", "version": "1.0.1", "stub_path": str(stub)}}
    st_pending_load = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, installed, {})
    assert st_pending_load["status_code"] == "restart_install"
    assert st_pending_load["needs_restart"] is True

    # Loaded older version 1.0 while disk holds 1.0.1 -> restart_update
    cardinal.plugins[target_uuid] = SimpleNamespace(
        name="AutoSMM",
        version="1.0",
        uuid=target_uuid,
        path="plugins/AutoSMM.py",
        enabled=True,
        commands={"autosmm": "Панель AutoSMM"},
        settings_page=False,
    )
    st_pending_upd = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, installed, {})
    assert st_pending_upd["status_code"] == "restart_update"
    assert st_pending_upd["needs_restart"] is True

    # Matching version & enabled -> active with commands
    cardinal.plugins[target_uuid].version = "1.0.1"
    st_active = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, installed, {})
    assert st_active["status_code"] == "active"
    assert st_active["needs_restart"] is False
    assert st_active["commands"] == [("autosmm", "Панель AutoSMM")]

    # Disabled in Cardinal
    cardinal.plugins[target_uuid].enabled = False
    st_disabled = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, installed, {})
    assert st_disabled["status_code"] == "disabled"

    # Uninstalled from Hub & stub removed while still in Cardinal RAM -> restart_delete
    stub.unlink()
    st_pending_del = plugin_inspector.inspect_plugin_state(cardinal, plugin_info, {}, {})
    assert st_pending_del["status_code"] == "restart_delete"
    assert st_pending_del["needs_restart"] is True


def test_invoke_plugin_command_dispatches_and_blocks_disabled(isolated_hub: Path) -> None:
    cardinal = make_fake_cardinal()
    received: list[Any] = []
    cardinal.telegram.bot.message_handlers = [
        {"function": lambda msg: received.append((msg.text, msg.from_user.id)), "filters": {"commands": ["autosmm"]}}
    ]
    loaded_plugin = SimpleNamespace(enabled=False, commands={"autosmm": "Open AutoSMM"})
    base_msg = SimpleNamespace(chat=SimpleNamespace(id=777), text="menu", content_type="text")
    caller = SimpleNamespace(id=42, username="owner")

    ok_disabled, err_disabled = plugin_inspector.invoke_plugin_command(cardinal, loaded_plugin, base_msg, caller)
    assert ok_disabled is False
    assert "отключён" in err_disabled
    assert received == []

    loaded_plugin.enabled = True
    ok, cmd = plugin_inspector.invoke_plugin_command(cardinal, loaded_plugin, base_msg, caller)
    assert ok is True
    assert cmd == "autosmm"
    assert received == [("/autosmm", 42)]
    assert base_msg.text == "menu"


def test_is_newer_version_prerelease_fallback_without_packaging(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_packaging(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "packaging.version":
            raise ImportError("missing packaging")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", no_packaging)
    assert core.is_newer_version("1.0.0", "1.0.0a1") is True
    assert core.is_newer_version("1.0.0a1", "1.0.0") is False
    assert core.is_newer_version("1.0.1", "1.0.0") is True
    assert core.is_newer_version("0.3.0", "0.3.0") is False


def test_broken_reason_differentiates_stub_and_build(isolated_hub: Path) -> None:
    from hub import ui

    plugin_dir = isolated_hub / "plugins" / "w1bbex" / "BrokenDemo"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "BrokenDemo.py").write_text("NAME = 'BrokenDemo'\n", encoding="utf-8")
    stub_file = isolated_hub / "plugins" / "w1bbex_broken_demo.py"
    stub_file.write_text("# stub\n", encoding="utf-8")

    state_missing_build = plugin_inspector.inspect_plugin_state(
        SimpleNamespace(plugins={}),
        {"id": "demo", "latest_version": "1.0"},
        {"demo": {"stub_path": str(stub_file), "bin_dir": str(isolated_hub / "plugins" / "w1bbex" / "missing_dir"), "version": "1.0"}},
    )
    assert state_missing_build["status_code"] == "broken_files"
    assert state_missing_build["broken_reason"] == "missing_build"
    text_build, _ = ui.render_plugin_info(state_missing_build)
    assert "Сборка плагина не найдена" in text_build

    state_missing_stub = plugin_inspector.inspect_plugin_state(
        SimpleNamespace(plugins={}),
        {"id": "demo", "latest_version": "1.0"},
        {"demo": {"stub_path": str(isolated_hub / "plugins" / "missing_stub.py"), "bin_dir": str(plugin_dir), "version": "1.0"}},
    )
    assert state_missing_stub["status_code"] == "broken_files"
    assert state_missing_stub["broken_reason"] == "missing_stub"
    text_stub, _ = ui.render_plugin_info(state_missing_stub)
    assert "Файл загрузчика не найден" in text_stub


def test_mask_key_and_inspector_never_expose_short_keys() -> None:
    for short in ("A1", "ABCD", "TRIAL-123", "1234567890", "123456789012"):
        has_key, masked = plugin_inspector._extract_key_status({"demo": short}, "demo")
        assert has_key is True
        assert masked != short
        assert core.mask_key(short) == masked
        assert "…" in masked if len(short) > 10 else set(masked) == {"•"}

    has_long, masked_long = plugin_inspector._extract_key_status({"demo": "ABCDEFGH12345678WXYZ"}, "demo")
    assert has_long is True
    assert masked_long == "ABCD…WXYZ"


def test_hub_api_rejects_json_null_version_and_trial_key(monkeypatch: pytest.MonkeyPatch) -> None:
    tg_user = SimpleNamespace(id=1, username="u")
    init_resp = MagicMock(status_code=200)
    init_resp.json.return_value = {"latest_version": None}
    monkeypatch.setattr(hub_api.requests, "post", lambda *a, **kw: init_resp)
    latest, has_newer = hub_api.fetch_hub_latest_version(make_fake_cardinal(), tg_user)
    assert latest == runtime.VERSION
    assert has_newer is False

    trial_resp = MagicMock(status_code=200)
    trial_resp.json.return_value = {"success": True, "key": None}
    monkeypatch.setattr(hub_api.requests, "post", lambda *a, **kw: trial_resp)
    ok, result = hub_api.request_trial_key(make_fake_cardinal(), "demo", tg_user)
    assert ok is False
    assert result != "None"


def test_catalog_rejects_invalid_or_multiline_plugin_ids(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hub import catalog

    for bad_id in ("demo\nimport os", "demo\r# x", 123, "", "bad id", "../evil"):
        runtime.PLUGINS_CACHE.update(items=[], fetched_at=0.0, checked_at=0.0, last_attempt_at=0.0, error=False)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"success": True, "plugins": [{"id": bad_id, "name": "Demo"}]}
        monkeypatch.setattr(catalog.requests, "get", lambda *a, _r=resp, **kw: _r)
        assert catalog.fetch_catalog(force_refresh=True) == []
        assert catalog.catalog_status()["available"] is False


@pytest.mark.parametrize(
    ("raw", "fallback", "expected"),
    [
        ("CON", "item", "_CON"),
        ("con.txt", "item", "_con.txt"),
        ("nul", "item", "_nul"),
        ("COM1", "item", "_COM1"),
        ("LPT9.py", "item", "_LPT9.py"),
        ("///", "AUX", "_AUX"),
        ("normal_name", "CON", "normal_name"),
    ],
)
def test_sanitize_segment_escapes_windows_reserved_device_names(
    raw: str, fallback: str, expected: str
) -> None:
    assert core.sanitize_segment(raw, fallback) == expected
