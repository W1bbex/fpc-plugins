"""Installer download verification, ownership, and rollback tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import make_fake_cardinal
from hub import hub_api, installer, runtime, storage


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

    ctx = installer.InstallRollbackContext(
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
    new_ctx = installer.InstallRollbackContext(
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
