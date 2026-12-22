"""Plugin deletion, deferred queue, and interrupt rollback tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_fake_cardinal
from hub import installer, installer_fs, runtime, storage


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
        installer_fs,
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
        installer_fs,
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

    monkeypatch.setattr(installer_fs, "remove_hub_stub", _interrupt_after_stub_remove)

    with pytest.raises(KeyboardInterrupt):
        installer.delete_plugin_files("demo")

    assert stub_path.is_file()
    assert stub_path.read_bytes() == expected_stub_bytes
    assert bin_dir.is_dir()
    assert any(bin_dir.iterdir())
    assert list((Path(runtime.PATHS.plugins_dir) / "w1bbex").glob(".del_*")) == []
    assert "demo" in storage.load_data().get("installed", {})


def test_delete_plugin_files_aborts_when_stub_snapshot_unreadable(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = Path(runtime.PATHS.plugins_dir) / "Demo.py"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    bin_dir = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo"
    bin_dir.mkdir(parents=True, exist_ok=True)
    storage.save_data({"installed": {"demo": {"stub_path": str(stub), "bin_dir": str(bin_dir)}}})

    monkeypatch.setattr(installer_fs, "_read_stub_snapshot", lambda _p: (None, PermissionError("stub locked")))
    remove_called = False

    def _forbid_remove(_p):
        nonlocal remove_called
        remove_called = True
        return True, None

    monkeypatch.setattr(installer_fs, "remove_hub_stub", _forbid_remove)
    result = installer.delete_plugin_files("demo")
    assert result["ok"] is False
    assert remove_called is False
    assert stub.is_file()
    assert "demo" in storage.load_data()["installed"]


def test_pop_installed_entry_handles_corrupt_non_dict_installed() -> None:
    data: dict[str, object] = {"installed": ["bad", "type"]}
    installer_fs._pop_installed_entry(data, "demo")
    assert data["installed"] == ["bad", "type"]
