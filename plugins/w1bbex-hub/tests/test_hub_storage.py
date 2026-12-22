"""Tests for portable Hub paths, atomic storage persistence, and deferred deletions."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from hub import runtime, storage


def test_resolve_paths_independent_of_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cardinal_root = tmp_path / "Cardinal"
    plugin_file = cardinal_root / "plugins" / "W1bbexHub.py"
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(other_cwd)

    resolved = runtime.resolve_paths(anchor_file=plugin_file)
    assert Path(resolved.cardinal_root) == cardinal_root.resolve()
    assert Path(resolved.plugins_dir) == (cardinal_root / "plugins").resolve()
    assert Path(resolved.data_file) == (cardinal_root / "storage" / "w1bbex" / "Hub" / "config.json").resolve()
    assert Path(resolved.log_file) == (cardinal_root / "storage" / "w1bbex" / "Hub" / "logs" / "w1bbex_hub.log").resolve()


def test_load_data_initializes_and_backs_up_corrupt_json(isolated_hub: Path) -> None:
    data = storage.load_data()
    assert data == {"keys": {}}
    assert Path(runtime.PATHS.data_file).is_file()

    Path(runtime.PATHS.data_file).write_text("{corrupt json", encoding="utf-8")
    recovered = storage.load_data()
    assert recovered == {"keys": {}}
    backups = list(Path(runtime.PATHS.hub_folder).glob("config.json.corrupt.*"))
    assert len(backups) == 1


def test_save_data_atomic_failure_preserves_existing_file(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = {"keys": {"autooffline": "AO-1111"}}
    storage.save_data(original)

    def fail_replace(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        storage.save_data({"keys": {"autooffline": "OVERWRITTEN"}})

    assert json.loads(Path(runtime.PATHS.data_file).read_text(encoding="utf-8")) == original
    leftovers = list(Path(runtime.PATHS.hub_folder).glob(".tmp_*"))
    assert leftovers == []


def test_pending_deletion_queues_locked_folder_and_cleans_later(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked_dir = isolated_hub / "plugins" / "w1bbex" / "autooffline_v1.0"
    locked_dir.mkdir(parents=True, exist_ok=True)
    (locked_dir / "AutoOffline.pyd").write_bytes(b"binary")

    real_rmtree = storage.shutil.rmtree

    def fail_first_rmtree(path: str) -> None:
        raise PermissionError("file in use")

    monkeypatch.setattr(storage.shutil, "rmtree", fail_first_rmtree)
    assert storage.queue_pending_deletion(str(locked_dir)) is True
    assert Path(runtime.PATHS.pending_delete_file).is_file()
    assert str(locked_dir) in json.loads(Path(runtime.PATHS.pending_delete_file).read_text(encoding="utf-8"))

    monkeypatch.setattr(storage.shutil, "rmtree", real_rmtree)
    storage.process_pending_deletions()
    assert not locked_dir.exists()
    assert not Path(runtime.PATHS.pending_delete_file).exists()


def test_pending_restart_persistence_and_ttl_expiry(isolated_hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(storage.time, "time", lambda: now[0])

    storage.save_pending_restart({"action": "install", "plugin_id": "autosmm", "chat_id": 555})
    pending = storage.peek_pending_restart(300.0)
    assert pending is not None and pending["plugin_id"] == "autosmm"
    storage.clear_pending_restart(pending)
    assert storage.peek_pending_restart(300.0) is None

    storage.save_pending_restart({"action": "hub", "chat_id": 555})
    now[0] = 1500.0
    assert storage.peek_pending_restart(300.0) is None
    assert "pending_restart" not in storage.load_data()


def test_old_restart_report_cannot_clear_a_newer_operation(isolated_hub: Path) -> None:
    storage.save_pending_restart({"action": "install", "plugin_id": "first", "chat_id": 555})
    first = storage.peek_pending_restart(300)
    assert first is not None
    storage.save_pending_restart({"action": "install", "plugin_id": "second", "chat_id": 555})

    storage.clear_pending_restart(first)

    current = storage.peek_pending_restart(300)
    assert current is not None and current["plugin_id"] == "second"


def test_corrupt_json_creates_single_backup_and_rejects_outside_deletions(isolated_hub: Path) -> None:
    data_path = Path(runtime.PATHS.data_file)
    data_path.parent.mkdir(parents=True, exist_ok=True)
    data_path.write_text("{corrupt json", encoding="utf-8")
    assert storage.load_data() == {"keys": {}}
    assert storage.load_data() == {"keys": {}}
    backups = list(Path(runtime.PATHS.hub_folder).glob("config.json.corrupt.*"))
    assert len(backups) == 1

    outside_dir = isolated_hub / "storage" / "w1bbex" / "ImportantData"
    outside_dir.mkdir(parents=True, exist_ok=True)
    secret_file = outside_dir / "keep.txt"
    secret_file.write_text("precious", encoding="utf-8")

    assert storage.queue_pending_deletion(str(outside_dir)) is False
    assert secret_file.is_file()

    Path(runtime.PATHS.pending_delete_file).write_text(json.dumps([str(outside_dir)]), encoding="utf-8")
    storage.process_pending_deletions()
    assert secret_file.is_file()


def test_load_data_propagates_oserror_without_wiping_or_renaming_config(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    original = {"keys": {"autosmm": "SMM-123"}, "installed": {"autosmm": "1.0"}}
    storage.save_data(original)
    data_path = Path(runtime.PATHS.data_file)
    real_open = builtins.open

    def locked_open(file, *args, **kwargs):
        if Path(file) == data_path:
            raise PermissionError("temporarily locked")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", locked_open)
    with pytest.raises(PermissionError, match="temporarily locked"):
        storage.load_data()

    monkeypatch.undo()
    assert list(Path(runtime.PATHS.hub_folder).glob("config.json.corrupt.*")) == []
    assert storage.load_data() == original


def test_queue_pending_deletion_preserves_queue_on_oserror_and_normalizes_paths(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    plugin_dir_a = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo_a"
    plugin_dir_b = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo_b"
    plugin_dir_a.mkdir(parents=True, exist_ok=True)
    plugin_dir_b.mkdir(parents=True, exist_ok=True)
    pending_file = Path(runtime.PATHS.pending_delete_file)
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text(json.dumps([str(plugin_dir_a)]), encoding="utf-8")

    monkeypatch.setattr(storage.shutil, "rmtree", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")))
    real_open = builtins.open

    def fail_pending_read(file, *args, **kwargs):
        if Path(file) == pending_file:
            raise PermissionError("queue locked")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_pending_read)
    with pytest.raises(PermissionError, match="queue locked"):
        storage.queue_pending_deletion(str(plugin_dir_b))

    monkeypatch.undo()
    assert json.loads(pending_file.read_text(encoding="utf-8")) == [str(plugin_dir_a)]

    # Duplicate relative path normalizes to the existing absolute entry.
    rel_a = str(plugin_dir_a / ".." / "demo_a")
    monkeypatch.setattr(storage.shutil, "rmtree", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")))
    assert storage.queue_pending_deletion(rel_a) is True
    assert json.loads(pending_file.read_text(encoding="utf-8")) == [str(plugin_dir_a)]


def test_reinstall_clears_pending_deletion_and_protects_active_folder(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_dir = Path(runtime.PATHS.plugins_dir) / "w1bbex" / "demo"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    plugin_file = plugin_dir / "Demo.py"
    plugin_file.write_text("# demo plugin", encoding="utf-8")

    monkeypatch.setattr(
        storage.shutil,
        "rmtree",
        lambda _path: (_ for _ in ()).throw(PermissionError("locked")),
    )
    assert storage.queue_pending_deletion(str(plugin_dir)) is True
    assert Path(runtime.PATHS.pending_delete_file).exists()

    assert storage.clear_pending_deletion(str(plugin_dir)) is True
    assert not Path(runtime.PATHS.pending_delete_file).exists()

    # Defense-in-depth: even if pending_delete.json still lists an active bin_dir, process_pending_deletions skips it.
    monkeypatch.undo()
    storage.atomic_write_json(runtime.PATHS.pending_delete_file, [str(plugin_dir)])
    storage.update_data(
        lambda d: d.setdefault("installed", {}).__setitem__(
            "demo",
            {"name": "Demo", "version": "1.0.0", "bin_dir": str(plugin_dir)},
        )
    )
    storage.process_pending_deletions()
    assert plugin_file.exists()
    assert not Path(runtime.PATHS.pending_delete_file).exists()


@pytest.mark.parametrize("bad_ts", [float("nan"), float("inf"), float("-inf"), True])
def test_validate_pending_restart_rejects_non_finite_and_bool(bad_ts: object) -> None:
    assert storage._validate_pending_restart({"created_at": bad_ts}, 300.0) is None


def test_corrupt_backups_in_same_second_do_not_overwrite(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage.time, "time", lambda: 1700000000.0)
    data_path = Path(runtime.PATHS.data_file)
    data_path.parent.mkdir(parents=True, exist_ok=True)
    data_path.write_text("{first", encoding="utf-8")
    storage.load_data()
    data_path.write_text("{second", encoding="utf-8")
    storage.load_data()
    backups = sorted(Path(runtime.PATHS.hub_folder).glob("config.json.corrupt.1700000000.*"))
    assert len(backups) == 2
    assert {b.read_text(encoding="utf-8") for b in backups} == {"{first", "{second"}
