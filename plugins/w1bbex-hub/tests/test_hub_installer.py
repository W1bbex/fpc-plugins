"""Tests for plugin download verification, loader generation, and legacy archiving."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import REPO_ROOT, make_fake_cardinal
from hub import installer, installer_verify, runtime, storage


def test_plugin_download_stops_if_catalog_changed_after_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(installer, "get_plugins", lambda: [{"id": "demo", "latest_version": "2.0"}])
    download = MagicMock()
    monkeypatch.setattr(installer, "_fetch_download_response", download)

    ok, detail = installer.download_plugin(make_fake_cardinal(), "demo", None, None, confirmed_version="1.0")

    assert not ok
    assert "изменилась" in detail
    download.assert_not_called()


def test_python_build_version_is_compared_to_download_metadata() -> None:
    content = b'VERSION = "1.0"\n'
    response = SimpleNamespace(
        content=content,
        headers={"X-File-SHA256": hashlib.sha256(content).hexdigest(), "X-Plugin-Version": "2.0"},
    )
    error, verified = installer_verify.verify_downloaded_content(response, "demo.py", {"latest_version": "2.0"})
    assert error
    assert not verified


def test_download_version_is_used_when_python_source_has_no_version() -> None:
    content = b'NAME = "Demo"\n'
    response = SimpleNamespace(
        content=content,
        headers={"X-File-SHA256": hashlib.sha256(content).hexdigest(), "X-Plugin-Version": "2.0"},
    )
    error, verified = installer_verify.verify_downloaded_content(response, "demo.py", {})
    assert error is None
    assert verified["version"] == "2.0"


def test_delete_records_actual_deferred_directory(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_dir = isolated_hub / "plugins"
    stub = plugin_dir / "Demo.py"
    stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    bin_dir = plugin_dir / "w1bbex" / "demo"
    bin_dir.mkdir(parents=True)
    storage.save_data({"installed": {"demo": {"stub_path": str(stub), "bin_dir": str(bin_dir)}}})
    defer = MagicMock(side_effect=PermissionError("binary in use"))
    monkeypatch.setattr(storage.shutil, "rmtree", defer)

    result = installer.delete_plugin_files("demo")

    assert result["ok"] and result["bin_deferred"]
    remaining = Path(result["remaining_bin_dir"])
    assert remaining.name.startswith(".del_")
    assert remaining.exists() and not bin_dir.exists()
    assert str(remaining) in json.loads(Path(runtime.PATHS.pending_delete_file).read_text(encoding="utf-8"))


def test_update_keeps_previous_build_when_previous_loader_cannot_be_removed(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins = isolated_hub / "plugins"
    old_stub = plugins / "Demo_old.py"
    old_stub.write_text(f"{runtime.LOADER_HEADER}\n", encoding="utf-8")
    old_bin = plugins / "w1bbex" / "demo-old"
    old_bin.mkdir(parents=True)
    old_build = old_bin / "Demo_old.py"
    old_build.write_text('VERSION = "1.0"\n', encoding="utf-8")
    storage.save_data({"installed": {"demo": {"stub_path": str(old_stub), "bin_dir": str(old_bin), "version": "1.0"}}})
    content = b'NAME = "Demo"\nVERSION = "2.0"\n'
    response = SimpleNamespace(
        content=content, headers={"X-File-SHA256": hashlib.sha256(content).hexdigest(), "X-Filename": "Demo_2.py"},
    )
    monkeypatch.setattr(installer, "get_plugins", lambda: [{"id": "demo", "name": "Demo", "latest_version": "2.0"}])
    monkeypatch.setattr(installer, "_fetch_download_response", lambda *args, **kwargs: (response, None))
    monkeypatch.setattr(installer, "remove_hub_stub", lambda path: (False, "loader locked"))

    success, message = installer.download_plugin(make_fake_cardinal(), "demo", None, None)

    assert success
    assert "остались на диске" in message
    assert old_stub.exists() and old_build.exists()
    assert storage.load_data()["installed"]["demo"]["version"] == "2.0"


def test_download_plugin_preserves_so_extension_and_generates_working_loader(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "autooffline",
            "name": 'AutoOffline "Pro"',
            "prefix": "AO",
            "latest_version": "v1.2.0",
            "description": "Plugin 'desc'\nline2",
        }
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12

    def fake_post(url: str, json: dict, timeout: int, proxies: dict):
        content = b"\x7fELF_FAKE_SO_BINARY"
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {
            "Content-Type": "application/octet-stream",
            "X-Filename": "../../../../autooffline.cpython-312-x86_64-linux-gnu.so",
            "X-File-SHA256": hashlib.sha256(content).hexdigest(),
        }
        resp.content = content
        return resp

    monkeypatch.setattr(installer.requests, "post", fake_post)
    cardinal = make_fake_cardinal()
    ok, msg = installer.download_plugin(cardinal, "autooffline", "AO-1111", SimpleNamespace(id=42, username="buyer"))

    assert ok is True
    assert "v1.2.0" in msg

    saved = isolated_hub / "plugins" / "w1bbex" / "autooffline_v1.2.0" / "autooffline.cpython-312-x86_64-linux-gnu.so"
    assert saved.is_file()
    assert not (isolated_hub / "plugins" / "w1bbex" / "autooffline_v1.2.0" / "autooffline.py").exists()

    loader_file = isolated_hub / "plugins" / "w1bbex_autooffline.py"
    assert loader_file.is_file()
    loader_src = loader_file.read_text(encoding="utf-8")
    assert loader_src.startswith(runtime.LOADER_HEADER)
    compile(loader_src, str(loader_file), "exec")

    data = storage.load_data()
    assert data["installed"]["autooffline"]["version"] == "v1.2.0"


def test_generated_loader_executes_installed_py_plugin(isolated_hub: Path) -> None:
    plugin_dir = isolated_hub / "plugins" / "w1bbex" / "SamplePlugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "sample.py").write_text(
        'UUID = "1111-2222"\nCREDITS = "@w1bbex"\nSETTINGS_PAGE = True\nPING = "pong"\n',
        encoding="utf-8",
    )

    loader_path = installer.generate_loader(
        plugin_name="sample",
        plugin_label="SamplePlugin",
        folder_name="SamplePlugin",
        api_name='Sample "Quoted"',
        api_version="v1.0",
        api_desc="Line 1\nLine 2",
    )
    spec = importlib.util.spec_from_file_location("test_loaded_sample", loader_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.PING == "pong"
    assert mod.UUID == "1111-2222"
    assert mod.CREDITS == "@w1bbex"
    assert mod.NAME == 'Sample "Quoted"'
    assert mod.SETTINGS_PAGE is True


def test_download_plugin_handles_locked_binary_reinstall_cleanly(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_post(url: str, json: dict, timeout: int, proxies: dict):
        content = b"MZ"
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {
            "Content-Type": "application/octet-stream",
            "X-Filename": "mod.pyd",
            "X-File-SHA256": hashlib.sha256(content).hexdigest(),
        }
        resp.content = content
        return resp

    monkeypatch.setattr(installer.requests, "post", fake_post)
    monkeypatch.setattr(installer, "atomic_write_bytes", MagicMock(side_effect=PermissionError("locked")))
    ok, msg = installer.download_plugin(make_fake_cardinal(), "autooffline", "AO-KEY", SimpleNamespace(id=1, username="u"))
    assert ok is False
    assert "/restart" in msg


def test_validate_hub_source_accepts_built_bundle_containing_word_success(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_bundle_bytes = (REPO_ROOT / "W1bbexHub.py").read_bytes()
    assert b"success" in real_bundle_bytes

    ok, err = installer.validate_hub_source(real_bundle_bytes, "text/plain; charset=utf-8")
    assert ok is True, err

    target_hub = isolated_hub / "plugins" / "W1bbexHub.py"

    def fake_get(url: str, timeout: int, proxies: dict, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "X-File-SHA256": hashlib.sha256(real_bundle_bytes).hexdigest(),
        }
        resp.content = real_bundle_bytes
        return resp

    monkeypatch.setattr(installer.requests, "get", fake_get)
    upd_ok, upd_msg = installer.download_and_update_hub(str(target_hub))
    assert upd_ok is True
    assert target_hub.read_bytes() == real_bundle_bytes


def test_download_and_update_hub_rejects_json_and_broken_python(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_hub = isolated_hub / "plugins" / "W1bbexHub.py"
    target_hub.write_text("# original intact hub", encoding="utf-8")

    for headers, body in [
        ({"Content-Type": "application/json"}, b'{"success": false, "error": "missing"}'),
        ({"Content-Type": "text/html"}, b"<html>502 Bad Gateway</html>"),
        ({"Content-Type": "text/plain"}, b"def broken(:\n"),
        ({"Content-Type": "text/plain"}, b"X = 1\n"),
    ]:
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = headers
        resp.content = body
        monkeypatch.setattr(installer.requests, "get", lambda *a, r=resp, **kw: r)
        ok, _ = installer.download_and_update_hub(str(target_hub))
        assert ok is False
        assert target_hub.read_text(encoding="utf-8") == "# original intact hub"


def test_download_free_py_plugin_archives_legacy_w1bbex_duplicates_only(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_uuid = "a6ccb3f1-3e7b-4984-9e4c-01d3ea7e0ad8"
    plugins_dir = isolated_hub / "plugins"

    # Legacy duplicate with matching UUID and @w1bbex creator
    legacy_old = plugins_dir / "AutoSMM_0.1.py"
    legacy_old.write_text(
        f'UUID = "{target_uuid}"\nCREDITS = "@w1bbex"\nVERSION = "0.0.9"\n',
        encoding="utf-8",
    )
    # Mixed-case creator duplicate also matching UUID
    legacy_case = plugins_dir / "AutoSMM_legacy.py"
    legacy_case.write_text(
        f'UUID = "{target_uuid.upper()}"\nCREDITS = "@W1BBEX"\n',
        encoding="utf-8",
    )
    # Must NOT archive: different creator or different UUID or invalid syntax
    other_author = plugins_dir / "ForkSameUUID.py"
    other_author.write_text(
        f'UUID = "{target_uuid}"\nCREDITS = "@other_dev"\n',
        encoding="utf-8",
    )
    other_plugin = plugins_dir / "AutoOffline.py"
    other_plugin.write_text(
        'UUID = "99999999-1111-2222-3333-444444444444"\nCREDITS = "@w1bbex"\n',
        encoding="utf-8",
    )
    broken_file = plugins_dir / "BrokenSyntax.py"
    broken_file.write_text("def oops(:\n", encoding="utf-8")

    # Plugin user data storage must remain untouched
    lots_file = isolated_hub / "storage" / "w1bbex" / "AutoSMM" / "auto_lots.json"
    lots_file.parent.mkdir(parents=True, exist_ok=True)
    lots_file.write_text('{"lots": {"demo": 1}}', encoding="utf-8")

    runtime.PLUGINS_CACHE["items"] = [
        {
            "id": "autosmm",
            "name": "AutoSMM",
            "prefix": "AS:",
            "latest_version": "1.0",
            "description": "AutoSMM description",
            "is_free": True,
            "uuid": target_uuid,
            "credits": "@w1bbex",
        }
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12

    new_source = (
        f'UUID = "{target_uuid}"\n'
        'CREDITS = "@w1bbex"\n'
        'SETTINGS_PAGE = False\n'
        'BIND_TO_DELETE = []\n'
        'MARKER = "v1.0"\n'
    ).encode()

    def fake_post(url: str, json: dict, timeout: int, proxies: dict):
        assert json["license_key"] == ""
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {
            "Content-Type": "application/octet-stream",
            "X-Filename": "AutoSMM_1.0.py",
            "X-File-SHA256": hashlib.sha256(new_source).hexdigest(),
        }
        resp.content = new_source
        return resp

    monkeypatch.setattr(installer.requests, "post", fake_post)
    ok, msg = installer.download_plugin(make_fake_cardinal(), "autosmm", None, SimpleNamespace(id=10, username="u"))
    assert ok is True
    assert "AutoSMM_0.1.py" in msg

    canonical_py = plugins_dir / "w1bbex" / "autosmm" / "AutoSMM_1.0.py"
    assert canonical_py.is_file()
    assert canonical_py.read_bytes() == new_source

    stub = plugins_dir / "w1bbex_autosmm.py"
    assert stub.is_file()
    assert stub.read_text(encoding="utf-8").startswith(runtime.LOADER_HEADER)

    # Verify stub executes cleanly
    spec = importlib.util.spec_from_file_location("test_autosmm_stub", stub)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    assert loaded.MARKER == "v1.0"
    assert loaded.UUID == target_uuid
    assert loaded.CREDITS == "@w1bbex"

    # Legacy files archived, unrelated files untouched, storage untouched
    assert not legacy_old.exists()
    assert not legacy_case.exists()
    archived_dir = plugins_dir / "w1bbex" / "archive"
    archived_names = [p.name for p in archived_dir.glob("*.py")]
    assert any(name.startswith("AutoSMM_0.1_") for name in archived_names)
    assert any(name.startswith("AutoSMM_legacy_") for name in archived_names)

    assert other_author.is_file()
    assert other_plugin.is_file()
    assert broken_file.is_file()
    assert lots_file.read_text(encoding="utf-8") == '{"lots": {"demo": 1}}'

    # Reinstall newer .py filename removes stale .py inside plugins/w1bbex/AutoSMM and does not archive Hub stub
    runtime.PLUGINS_CACHE["items"][0]["latest_version"] = "1.1"
    newer_source = new_source.replace(b'v1.0', b'v1.1')

    def fake_post_v2(url: str, json: dict, timeout: int, proxies: dict):
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {
            "Content-Type": "application/octet-stream",
            "X-Filename": "AutoSMM_1.1.py",
            "X-File-SHA256": hashlib.sha256(newer_source).hexdigest(),
        }
        resp.content = newer_source
        return resp

    monkeypatch.setattr(installer.requests, "post", fake_post_v2)
    ok2, msg2 = installer.download_plugin(make_fake_cardinal(), "autosmm", None, SimpleNamespace(id=10, username="u"))
    assert ok2 is True
    assert "archive" not in msg2
    assert not canonical_py.exists()
    assert (plugins_dir / "w1bbex" / "autosmm" / "AutoSMM_1.1.py").is_file()


def test_generated_loader_supports_future_annotations_dataclass_and_defaults(isolated_hub: Path) -> None:
    import sys

    plugin_dir = isolated_hub / "plugins" / "w1bbex" / "DataclassPlugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "dc_plugin.py").write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    title: str\n"
        "    qty: int = 1\n",
        encoding="utf-8",
    )

    loader_a = installer.generate_loader("dc_plugin", "DataclassPlugin", "DataclassPlugin", "DC", "1.0", "Desc")
    loader_b = installer.generate_loader("dc_plugin", "DataclassPlugin", "DataclassPlugin", "DC", "1.0", "Desc")

    mods = []
    for idx, lpath in enumerate((loader_a, loader_b)):
        mod_name = f"test_dc_stub_{idx}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, lpath)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mods.append(mod)
        finally:
            sys.modules.pop(mod_name, None)
            sys.modules.pop("w1bbex_plugin_dc_plugin", None)

    assert mods[0].Item(title="ok").qty == 1
    assert mods[0].UUID == mods[1].UUID
    assert hasattr(mods[0], "BIND_TO_DELETE")


def test_download_plugin_rejects_broken_py_and_sha256_mismatch(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {"id": "demo", "name": "Demo", "latest_version": "1.0", "is_free": True, "sha256": hashlib.sha256(b"NAME = 'Demo'\n").hexdigest()}
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12

    bad_html_content = b"<html>bad</html>"
    bad_html = MagicMock(
        status_code=200,
        headers={
            "Content-Type": "text/plain",
            "X-Filename": "demo.py",
            "X-File-SHA256": hashlib.sha256(bad_html_content).hexdigest(),
        },
        content=bad_html_content,
    )
    bad_sha_resp = MagicMock(
        status_code=200,
        headers={"Content-Type": "text/plain", "X-Filename": "demo.py"},
        content=b"NAME = 'Tampered'\n",
    )
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: bad_sha_resp)
    ok_sha, msg_sha = installer.download_plugin(make_fake_cardinal(), "demo", None, SimpleNamespace(id=1, username="u"))
    assert ok_sha is False
    assert "SHA-256" in msg_sha

    runtime.PLUGINS_CACHE["items"][0].pop("sha256")
    monkeypatch.setattr(installer.requests, "post", lambda *a, **kw: bad_html)
    ok_py, _ = installer.download_plugin(make_fake_cardinal(), "demo", None, SimpleNamespace(id=1, username="u"))
    assert ok_py is False
    assert not (isolated_hub / "plugins" / "w1bbex_demo.py").exists()
    assert not (isolated_hub / "plugins" / "Demo.py").exists()


def test_download_plugin_and_hub_update_fail_closed_when_sha256_missing_or_invalid(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.PLUGINS_CACHE["items"] = [
        {"id": "binmod", "name": "BinMod", "latest_version": "1.0", "is_free": False}
    ]
    runtime.PLUGINS_CACHE["fetched_at"] = 9e12

    for bad_header in (None, "", "not-a-hex-digest", "ab" * 16):
        headers = {"Content-Type": "application/octet-stream", "X-Filename": "binmod.pyd"}
        if bad_header is not None:
            headers["X-File-SHA256"] = bad_header
        resp = MagicMock(status_code=200, headers=headers, content=b"MZ\x90\x00")
        monkeypatch.setattr(installer.requests, "post", lambda *a, r=resp, **kw: r)
        ok, msg = installer.download_plugin(
            make_fake_cardinal(), "binmod", "KEY-1", SimpleNamespace(id=1, username="u")
        )
        assert ok is False
        assert "SHA-256" in msg
        assert not (isolated_hub / "plugins" / "w1bbex" / "binmod_1.0").exists()

    target_hub = isolated_hub / "plugins" / "W1bbexHub.py"
    target_hub.write_text("# intact hub", encoding="utf-8")
    valid_src = (
        f"VERSION = '9.9.9'\nUUID = {installer.HUB_UUID!r}\nBIND_TO_PRE_INIT = []\n"
    ).encode()
    for bad_header in (None, "", "xyz" * 21 + "x"):
        headers = {"Content-Type": "text/plain"}
        if bad_header is not None:
            headers["X-File-SHA256"] = bad_header
        resp = MagicMock(status_code=200, headers=headers, content=valid_src)
        monkeypatch.setattr(installer.requests, "get", lambda *a, r=resp, **kw: r)
        ok_upd, msg_upd = installer.download_and_update_hub(str(target_hub))
        assert ok_upd is False
        assert "SHA-256" in msg_upd
        assert target_hub.read_text(encoding="utf-8") == "# intact hub"


def test_generated_loader_fallback_uuid_is_valid_rfc4122_v4(isolated_hub: Path) -> None:
    import sys
    import uuid

    plugin_dir = isolated_hub / "plugins" / "w1bbex" / "NoUuidPlugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "no_uuid.py").write_text(
        "NAME = 'NoUuid'\nVERSION = '1.0'\nDESCRIPTION = 'desc'\nCREDITS = '@w1bbex'\nDELETE_TO_PLUGIN = False\n",
        encoding="utf-8",
    )

    loader_a = Path(installer.generate_loader("no_uuid", "NoUuidPlugin", "NoUuidPlugin", "NoUuid", "1.0", "desc"))
    loader_b = Path(installer.generate_loader("no_uuid", "NoUuidPlugin", "NoUuidPlugin", "NoUuid", "1.0", "desc"))
    content = loader_a.read_text(encoding="utf-8")
    assert "import uuid" not in content

    mods = []
    for idx, lpath in enumerate((loader_a, loader_b)):
        mod_name = f"test_loader_uuid4_{idx}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, lpath)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mods.append(mod)
        finally:
            sys.modules.pop(mod_name, None)
            sys.modules.pop("w1bbex_plugin_no_uuid", None)

    parsed = uuid.UUID(mods[0].UUID, version=4)
    assert str(parsed) == mods[0].UUID
    assert parsed.version == 4
    assert parsed.variant == uuid.RFC_4122
    assert mods[0].UUID == mods[1].UUID


def test_loader_uses_natural_module_name_for_native_extensions_with_fallback(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import sys

    plugin_dir = isolated_hub / "plugins" / "w1bbex" / "AutoSMM"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    pyd_path = plugin_dir / "AutoSMM.cp312-win_amd64.pyd"
    pyd_path.write_bytes(b"MZ")

    loader_path = installer.generate_loader(
        "autosmm",
        "AutoSMM",
        "AutoSMM",
        "AutoSMM",
        "1.0",
        "Desc",
        target_filename="AutoSMM.cp312-win_amd64.pyd",
        expected_uuid="11111111-2222-4333-8444-555555555555",
    )

    attempted_names: list[str] = []

    class _FakeLoader:
        def __init__(self, sym: str):
            self.sym = sym

        def create_module(self, _spec):
            return None

        def exec_module(self, mod):
            attempted_names.append(self.sym)
            if self.sym == "AutoSMM":
                raise ImportError("dynamic module does not define module export function (PyInit_AutoSMM)")
            mod.PING = "fallback_ok"

    orig_spec_from_file = importlib.util.spec_from_file_location

    def _fake_spec_from_file_location(name: str, location: str, *args, **kwargs):
        if str(location).endswith(".pyd"):
            import importlib.machinery

            return importlib.machinery.ModuleSpec(name, _FakeLoader(name), origin=str(location))
        return orig_spec_from_file(name, location, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "spec_from_file_location", _fake_spec_from_file_location)
    try:
        spec = orig_spec_from_file("test_native_loader_stub", loader_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert attempted_names == ["AutoSMM", "w1bbex_plugin_autosmm"]
        assert mod.PING == "fallback_ok"
        assert mod.UUID == "11111111-2222-4333-8444-555555555555"
    finally:
        sys.modules.pop("test_native_loader_stub", None)
        sys.modules.pop("AutoSMM", None)
        sys.modules.pop("w1bbex_plugin_autosmm", None)


def test_archive_and_generate_loader_propagates_catalog_uuid(
    isolated_hub: Path,
) -> None:
    import importlib.util
    import sys

    plugin_dir = isolated_hub / "plugins" / "w1bbex" / "CatalogUuid"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    py_path = plugin_dir / "CatalogUuid.py"
    py_path.write_text("NAME = 'CatalogUuid'\nVERSION = '1.0'\n", encoding="utf-8")

    catalog_uuid = "99999999-aaaa-4bbb-8ccc-dddddddddddd"
    ctx = installer.InstallRollbackContext(
        save_path=str(py_path),
        expected_loader_path=str(isolated_hub / "plugins" / "w1bbex_catalog_uuid.py"),
    )
    loader_path = installer._archive_and_generate_loader(
        str(py_path),
        "CatalogUuid.py",
        {"id": "catalog_uuid", "uuid": catalog_uuid, "credits": "@w1bbex"},
        "catalog_uuid",
        "CatalogUuid",
        "CatalogUuid",
        "CatalogUuid",
        "1.0",
        "Desc",
        ctx,
    )
    try:
        spec = importlib.util.spec_from_file_location("test_cat_uuid_stub", loader_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.UUID == catalog_uuid
    finally:
        sys.modules.pop("test_cat_uuid_stub", None)
        sys.modules.pop("w1bbex_plugin_catalog_uuid", None)


def test_download_and_update_hub_creates_bak_outside_plugins(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_hub = isolated_hub / "plugins" / "W1bbexHub.py"
    old_bytes = f'VERSION = "0.1.0"\nUUID = "{runtime.UUID}"\nBIND_TO_PRE_INIT = []\n'.encode()
    target_hub.write_bytes(old_bytes)

    new_bytes = f'VERSION = "9.9.9"\nUUID = "{runtime.UUID}"\nBIND_TO_PRE_INIT = []\n'.encode()
    resp = SimpleNamespace(
        status_code=200,
        content=new_bytes,
        headers={
            "Content-Type": "text/x-python",
            "X-File-SHA256": hashlib.sha256(new_bytes).hexdigest(),
        },
    )
    monkeypatch.setattr(installer.requests, "get", lambda *args, **kwargs: resp)

    ok, _msg = installer.download_and_update_hub(str(target_hub))
    assert ok is True
    assert target_hub.read_bytes() == new_bytes
    bak_path = Path(runtime.PATHS.hub_folder) / "backups" / "W1bbexHub.py.bak"
    assert bak_path.is_file()
    assert bak_path.read_bytes() == old_bytes
    assert not (isolated_hub / "plugins" / "W1bbexHub.py.bak").exists()


def test_verify_downloaded_content_fail_closed_for_py_and_checks_native_uuid_header() -> None:
    py_no_uuid = b'NAME = "Demo"\nVERSION = "2.0"\n'
    py_resp = SimpleNamespace(
        content=py_no_uuid,
        headers={"X-File-SHA256": hashlib.sha256(py_no_uuid).hexdigest()},
    )
    err, verified = installer_verify.verify_downloaded_content(
        py_resp, "demo.py", {"uuid": "11111111-2222-4333-8444-555555555555", "latest_version": "2.0"}
    )
    assert err is not None and "UUID" in err and not verified

    py_hdr_mismatch = b'UUID = "11111111-2222-4333-8444-555555555555"\nVERSION = "2.0"\n'
    py_hdr_resp = SimpleNamespace(
        content=py_hdr_mismatch,
        headers={
            "X-File-SHA256": hashlib.sha256(py_hdr_mismatch).hexdigest(),
            "X-Plugin-UUID": "other-uuid",
        },
    )
    err_hdr, _ = installer_verify.verify_downloaded_content(py_hdr_resp, "demo.py", {})
    assert err_hdr is not None and "UUID" in err_hdr

    native_bytes = b"\x00binary-extension"
    bad_native_resp = SimpleNamespace(
        content=native_bytes,
        headers={
            "X-File-SHA256": hashlib.sha256(native_bytes).hexdigest(),
            "X-Plugin-UUID": "wrong-uuid",
        },
    )
    err_native, _ = installer_verify.verify_downloaded_content(
        bad_native_resp, "demo.pyd", {"uuid": "11111111-2222-4333-8444-555555555555"}
    )
    assert err_native is not None and "UUID" in err_native

    ok_native_resp = SimpleNamespace(
        content=native_bytes,
        headers={
            "X-File-SHA256": hashlib.sha256(native_bytes).hexdigest(),
            "X-Plugin-UUID": "11111111-2222-4333-8444-555555555555",
        },
    )
    err_ok, _ = installer_verify.verify_downloaded_content(
        ok_native_resp, "demo.pyd", {"uuid": "11111111-2222-4333-8444-555555555555"}
    )
    assert err_ok is None


@pytest.mark.parametrize("bad_id", ["demo\nimport os", "demo\r\n__import__('os')", 123, "", "a b", "../x"])
def test_generate_loader_rejects_unsafe_plugin_id(isolated_hub: Path, bad_id: object) -> None:
    with pytest.raises(ValueError):
        installer.generate_loader(bad_id, "Demo", "demo", "Demo", "1.0", "Desc")  # type: ignore[arg-type]


def test_validate_hub_source_requires_non_empty_string_version() -> None:
    for bad_ver in ("VERSION = None", "VERSION = 123", 'VERSION = "   "'):
        src = f"{bad_ver}\nUUID = {installer.HUB_UUID!r}\nBIND_TO_PRE_INIT = []\n".encode()
        ok, msg = installer.validate_hub_source(src)
        assert ok is False
        assert "верси" in msg.lower()


def test_hub_self_update_streams_cap_validates_redirects_and_strips_version(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hub import installer_self_update

    payload = f'VERSION = " 9.9.9 "\nUUID = {installer.HUB_UUID!r}\nBIND_TO_PRE_INIT = []\n'.encode()
    sha = hashlib.sha256(payload).hexdigest()
    target = isolated_hub / "plugins" / "W1bbexHub.py"

    # Rejects cross-host and http redirects
    for bad_loc in ("https://evil.example/W1bbexHub.py", "http://api.w1bbex.ru/hub/v1/download_client"):
        redir = SimpleNamespace(status_code=302, headers={"Location": bad_loc}, content=b"")
        monkeypatch.setattr(installer_self_update.requests, "get", lambda *a, r=redir, **kw: r)
        ok, msg = installer_self_update.download_and_update_hub(str(target))
        assert ok is False and "перенаправление" in msg.lower()

    # Allows same-host https redirect + strips confirmed_version whitespace
    seen_urls: list[str] = []

    def fake_redirect_get(url: str, **_kw):
        seen_urls.append(url)
        if len(seen_urls) == 1:
            return SimpleNamespace(status_code=302, headers={"Location": "/hub/v1/real_hub"}, content=b"")
        return SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "text/plain", "X-File-SHA256": sha},
            iter_content=lambda chunk_size=65536: iter([payload[:20], payload[20:]]),
        )

    monkeypatch.setattr(installer_self_update.requests, "get", fake_redirect_get)
    ok_redir, _ = installer_self_update.download_and_update_hub(str(target), confirmed_version=" v9.9.9 ")
    assert ok_redir is True
    assert seen_urls[1] == "https://api.w1bbex.ru/hub/v1/real_hub"

    # Enforces byte cap on streamed body
    monkeypatch.setattr(installer_self_update, "_MAX_HUB_DOWNLOAD_BYTES", 10)
    oversized = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "text/plain"},
        iter_content=lambda chunk_size=65536: iter([b"123456", b"789012"]),
    )
    monkeypatch.setattr(installer_self_update.requests, "get", lambda *a, **kw: oversized)
    ok_cap, msg_cap = installer_self_update.download_and_update_hub(str(target))
    assert ok_cap is False and "размер" in msg_cap.lower()
