"""Domain tests extracted for AutoSMM storage locking, recovery, and backup safety."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.storage import (
    backup_validation,
    backups,
    db_state,
    storage,
)


def test_backup_validation_uniqueness_and_config_bak_rollback():
    import json
    import os
    import tempfile
    from pathlib import Path
    from unittest import mock

    from src import runtime as rt
    from src.storage import backups, db

    orig_db = rt.PATHS.db_path
    orig_cfg = rt.PATHS.config_path
    orig_bak = rt.PATHS.config_bak_path
    orig_links = rt.PATHS.valid_links_path
    orig_baks_dir = rt.PATHS.backups_dir
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rt.PATHS.db_path = str(tmp_path / "autosmm.db")
            rt.PATHS.config_path = str(tmp_path / "config.json")
            rt.PATHS.config_bak_path = str(tmp_path / "config.json.bak")
            rt.PATHS.valid_links_path = str(tmp_path / "valid_link.json")
            rt.PATHS.backups_dir = str(tmp_path / "backups")
            db.init_db(rt.PATHS.db_path)

            Path(rt.PATHS.config_path).write_text(
                json.dumps({"services": {"1": {"api_key": "old"}}, "lot_mapping": {}}),
                encoding="utf-8",
            )
            Path(rt.PATHS.config_bak_path).write_text(
                json.dumps({"services": {"1": {"api_key": "orig_bak"}}, "lot_mapping": {}}),
                encoding="utf-8",
            )
            Path(rt.PATHS.valid_links_path).write_text(json.dumps(["t.me"]), encoding="utf-8")

            bad_wrapper = {
                "autosmm_backup_version": 2,
                "files": {"auto_lots.json": {"services": ["not_a_dict"], "lot_mapping": {}}},
                "orders": [],
                "state": {},
            }
            ok_bad, _msg_bad = backup_validation.validate_backup_wrapper(bad_wrapper)
            assert not ok_bad

            names = {backups._backup_filename() for _ in range(5)}
            assert len(names) == 5

            real_replace = os.replace

            def _fail_bak_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(rt.PATHS.config_bak_path):
                    raise OSError("disk full on bak")
                return real_replace(src, dst)

            valid_wrapper = {
                "autosmm_backup_version": 2,
                "files": {
                    "auto_lots.json": {"services": {"1": {"api_key": "restored"}}, "lot_mapping": {}},
                    "valid_link.json": ["t.me"],
                },
                "orders": [],
                "state": {},
            }
            with mock.patch.object(os, "replace", side_effect=_fail_bak_replace):
                ok_restore, _msg_restore = backups.restore_backup_wrapper(valid_wrapper)
            assert not ok_restore
            assert "orig_bak" in Path(rt.PATHS.config_bak_path).read_text(encoding="utf-8")
            assert "old" in Path(rt.PATHS.config_path).read_text(encoding="utf-8")
    finally:
        rt.PATHS.db_path = orig_db
        rt.PATHS.config_path = orig_cfg
        rt.PATHS.config_bak_path = orig_bak
        rt.PATHS.valid_links_path = orig_links
        rt.PATHS.backups_dir = orig_baks_dir


def test_validate_backup_wrapper_rejects_invalid_api_url_scheme():
    ok_backup, backup_msg = backup_validation.validate_backup_wrapper(
        {
            "autosmm_backup_version": 2,
            "files": {
                "auto_lots.json": {
                    "services": {"1": {"api_url": "ftp://panel.example/api/v2", "api_key": "K123"}}
                }
            },
            "orders": [],
            "state": {},
        }
    )
    assert not ok_backup
    assert "api_url" in backup_msg


def test_corrupt_v2_backup_rejected_by_validation_and_does_not_wipe_db():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "autosmm.db"
        with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
            storage.save_orders_data(
                [
                    {
                        "order_id": "EXISTING1",
                        "chat_id": 111,
                        "status": "pending",
                        "funpay_status": "open",
                    }
                ]
            )
            corrupt_payload = {
                "autosmm_backup_version": 2,
                "orders": [None, {"status": "pending"}],
                "state": {},
                "files": {},
            }

            ok, err = backup_validation.validate_backup_wrapper(corrupt_payload)
            assert not ok
            assert "некорректная запись заказа" in err

            with pytest.raises(ValueError):
                db_state.restore_snapshot(
                    orders=[None, {"status": "pending"}],
                    state={},
                    db_path=str(db_path),
                )

            remaining = storage.load_orders_data()
            assert len(remaining) == 1
            assert remaining[0]["order_id"] == "EXISTING1"


def test_emergency_backup_uses_bak_and_aborts_when_both_corrupt():
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        db_path = base / "autosmm.db"
        cfg_path = base / "auto_lots.json"
        bak_path = base / "auto_lots.json.bak"
        links_path = base / "valid_link.json"
        backups_dir = base / "backups"
        with (
            mock.patch.object(rt.PATHS, "db_path", str(db_path)),
            mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
            mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
            mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
            mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
        ):
            cfg_path.write_text("{corrupt", encoding="utf-8")
            bak_path.write_text(
                json.dumps({"services": {"1": {"name": "BakSvc"}}, "lot_mapping": {"l1": {"service_id": 5}}}),
                encoding="utf-8",
            )
            links_path.write_text(json.dumps(["t.me"]), encoding="utf-8")

            # Primary corrupt + valid .bak -> emergency backup captures settings from .bak
            bpath = backups.create_full_backup(reason="before_delete")
            assert bpath is not None
            exported = json.loads(Path(bpath).read_text(encoding="utf-8"))
            assert exported["files"]["auto_lots.json"]["services"]["1"]["name"] == "BakSvc"

            # Primary corrupt + .bak corrupt -> emergency backup fails (returns None) instead of exporting {}
            bak_path.write_text("{also_corrupt", encoding="utf-8")
            assert backups.create_full_backup(reason="before_delete") is None


def test_backup_validation_requires_complete_sections_and_restores_event_inbox():
    from src.storage import db_inbox

    # Incomplete v2 and v1 payloads are rejected
    ok_v2_empty, msg_v2 = backup_validation.validate_backup_wrapper(
        {"autosmm_backup_version": 2, "files": {}, "orders": [], "state": {}}
    )
    assert not ok_v2_empty
    assert "неполный" in msg_v2

    ok_v1_partial, msg_v1 = backup_validation.validate_backup_wrapper(
        {"autosmm_backup_version": 1, "files": {"auto_lots.json": {}}}
    )
    assert not ok_v1_partial
    assert "неполный" in msg_v1

    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        db_path = base / "autosmm.db"
        cfg_path = base / "auto_lots.json"
        bak_path = base / "auto_lots.json.bak"
        links_path = base / "valid_link.json"
        backups_dir = base / "backups"
        orig_config = dict(rt.STATE.config)
        orig_lot_mapping = dict(rt.STATE.lot_mapping)
        try:
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
                mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
            ):
                cfg_path.write_text(json.dumps({"services": {}, "lot_mapping": {}}), encoding="utf-8")
                links_path.write_text(json.dumps(["t.me"]), encoding="utf-8")
                db_inbox.enqueue_inbox_event("new_order:FP-INBOX-1", "new_order", {"id": "FP-INBOX-1"})

                payload = backups._build_full_backup_payload(reason="manual")
                assert len(payload["event_inbox"]) == 1
                assert payload["event_inbox"][0]["event_key"] == "new_order:FP-INBOX-1"

                # Clear inbox and replace with unrelated event, then restore snapshot -> only snapshot event remains
                db_inbox.mark_inbox_event_done("new_order:FP-INBOX-1")
                db_inbox.enqueue_inbox_event("new_order:FP-STALE", "new_order", {"id": "FP-STALE"})

                ok_res, _ = backups.restore_backup_wrapper(payload)
                assert ok_res
                restored_keys = [row["event_key"] for row in db_inbox.list_pending_inbox_events()]
                assert restored_keys == ["new_order:FP-INBOX-1"]

                # Restoring v2 payload without event_inbox clears pre-existing pending queue
                payload_no_inbox = dict(payload)
                payload_no_inbox.pop("event_inbox", None)
                ok_res2, _ = backups.restore_backup_wrapper(payload_no_inbox)
                assert ok_res2
                assert db_inbox.list_pending_inbox_events() == []
        finally:
            rt.STATE.config.clear()
            rt.STATE.config.update(orig_config)
            rt.STATE.lot_mapping.clear()
            rt.STATE.lot_mapping.update(orig_lot_mapping)


def test_backup_validation_rejects_bool_version_and_normalizes_empty_config():
    ok_bool, _ = backup_validation.validate_backup_wrapper(
        {
            "autosmm_backup_version": True,
            "files": {"auto_lots.json": {"services": {}}, "valid_link.json": [], "orders_data.json": [], "auto_smm_state.json": {}},
        }
    )
    assert not ok_bool

    prepared = backups._prepare_restored_file_value("auto_lots.json", {})
    assert isinstance(prepared, dict) and prepared
    assert isinstance(prepared.get("services"), dict)
    assert isinstance(prepared.get("lot_mapping"), dict)


def test_restore_snapshot_clear_inbox_false_preserves_existing_events(tmp_path):
    from src.storage import db, db_inbox, db_state

    db_path = str(tmp_path / "autosmm.db")
    db.init_db(db_path)
    db_inbox.enqueue_inbox_event("ev-keep-1", "new_order", {"id": "FP-1"}, db_path=db_path)

    db_state.restore_snapshot(orders=[], state={}, event_inbox=None, clear_inbox=False, db_path=db_path)
    assert [row["event_key"] for row in db_inbox.list_pending_inbox_events(db_path=db_path)] == ["ev-keep-1"]

    db_state.restore_snapshot(orders=[], state={}, event_inbox=None, clear_inbox=True, db_path=db_path)
    assert db_inbox.list_pending_inbox_events(db_path=db_path) == []
