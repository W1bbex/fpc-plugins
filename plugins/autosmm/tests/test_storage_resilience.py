import json
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.storage import (
    backup_validation,
    backups,
    config_storage,
    db,
    db_order_claims,
    db_orders,
    db_state,
    maintenance,
    migrations,
    storage,
    valid_links,
)


class StorageResilienceTests:
    def test_dynamic_db_lock_handles_db_path_switch_while_held(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.storage import db, storage

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db1 = str(Path(tmp) / "one.db")
                db2 = str(Path(tmp) / "two.db")
                assert db.get_db_lock(db1) is not db.get_db_lock(db2)

                rt.PATHS.db_path = db1
                with storage.ORDERS_LOCK:
                    assert storage.ORDERS_LOCK._is_owned()
                    rt.PATHS.db_path = db2
                assert not storage.ORDERS_LOCK._is_owned()
        finally:
            rt.PATHS.db_path = orig_db

    def test_legacy_migration_flag_prevents_resurrection_of_deleted_orders(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt
        from src.storage import db, db_orders, db_state

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                db_path = str(tmp_path / "autosmm.db")
                rt.PATHS.db_path = db_path
                db.init_db(db_path)
                db_state.update_state_fields(legacy_json_migrated_at="1000.0")

                legacy_orders = tmp_path / "legacy_orders_info.json"
                legacy_orders.write_text(
                    json.dumps([{"order_id": "FP-GHOST", "summa": 99.0, "status": "completed"}]),
                    encoding="utf-8",
                )
                unused = str(tmp_path / "unused.json")
                with (
                    mock.patch.object(rt.PATHS, "base_storage_dir", tmp_path),
                    mock.patch.object(rt.PATHS, "config_path", str(tmp_path / "auto_lots.json")),
                    mock.patch.object(rt.PATHS, "valid_links_path", str(tmp_path / "valid_link.json")),
                    mock.patch.object(rt.PATHS, "orders_path", str(tmp_path / "auto_smm_orders.json")),
                    mock.patch.object(rt.PATHS, "orders_data_path", str(tmp_path / "orders_data.json")),
                    mock.patch.object(rt.PATHS, "orders_runtime_path", str(tmp_path / "orders_runtime.json")),
                    mock.patch.object(rt.PATHS, "autosmm_state_path", str(tmp_path / "auto_smm_state.json")),
                    mock.patch.object(rt.PATHS, "legacy_config_path", unused),
                    mock.patch.object(rt.PATHS, "legacy_valid_links_path", unused),
                    mock.patch.object(rt.PATHS, "legacy_orders_path", str(legacy_orders)),
                    mock.patch.object(rt.PATHS, "legacy_orders_data_path", unused),
                    mock.patch.object(rt.PATHS, "legacy_orders_runtime_path", unused),
                    mock.patch.object(rt.PATHS, "legacy_autosmm_state_path", unused),
                    mock.patch.object(rt.PATHS, "logs_dir", str(tmp_path / "logs")),
                    mock.patch.object(rt.PATHS, "backups_dir", str(tmp_path / "backups")),
                ):
                    migrations.migrate_autosmm_files_from_legacy_if_needed()

                assert db_orders.get_order("FP-GHOST") is None
                assert not legacy_orders.exists()
        finally:
            rt.PATHS.db_path = orig_db

    def test_backup_validation_uniqueness_and_config_bak_rollback(self):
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

    def test_db_uses_normal_synchronous_and_readonly_schema_check(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.storage import db

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = str(Path(tmp) / "autosmm.db")
                rt.PATHS.db_path = db_path
                db.init_db(db_path)

                with db.connect(db_path) as conn:
                    sync_val = conn.execute("PRAGMA synchronous").fetchone()[0]
                    assert sync_val == 1

                ro_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    assert db._has_current_schema_version(ro_conn)
                finally:
                    ro_conn.close()
        finally:
            rt.PATHS.db_path = orig_db

    def test_save_orders_log_preserves_fields_and_returns_bool_on_error(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt
        from src.storage import db, db_orders, storage

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(
                    100,
                    "FP-KEEP-1",
                    777,
                    "pending",
                    140.0,
                    "https://t.me/ch",
                    100,
                    1,
                    funpay_status="paid",
                )
                ok = storage.save_orders_log(
                    [{"order_id": "FP-KEEP-1", "summa": 150.0, "service_name": "Updated Lot", "chistota": 145.0}]
                )
                assert ok
                row = db_orders.get_order("FP-KEEP-1")
                assert row["chistota"] == pytest.approx(145.0, abs=1e-7)
                assert row["panel_order_id"] == 777

                with (
                    mock.patch.object(
                        db_orders, "update_order_fields", side_effect=sqlite3.OperationalError("locked")
                    ),
                    mock.patch.object(
                        db_orders, "upsert_order_dict", side_effect=sqlite3.OperationalError("locked")
                    ),
                ):
                    assert storage.save_orders_log([{"order_id": "FP-KEEP-1", "status": "x"}]) is False
        finally:
            rt.PATHS.db_path = orig_db

    def test_reset_valid_links_skips_migrated_flag_when_persistence_fails(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt
        from src.storage import db, storage

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                with mock.patch.object(valid_links, "safe_write_json", return_value=False):
                    links = storage.reset_valid_links_to_defaults()
                assert isinstance(links, list)
                assert not valid_links._valid_links_defaults_migrated()
        finally:
            rt.PATHS.db_path = orig_db

    def test_migrations_merge_handles_broken_float_values(self):
        from src.storage import migrations

        merged = {}
        ordered_ids = []
        migrations._merge_single_log_entry(
            merged,
            ordered_ids,
            {"order_id": "FP-FLOAT-1", "summa": "not-a-float", "spent": "1,5x", "chistota": "NaN"},
        )
        assert ordered_ids == ["FP-FLOAT-1"]
        assert merged["FP-FLOAT-1"]["summa"] == 0.0
        assert merged["FP-FLOAT-1"]["spent"] == 0.0

    def test_sync_runtime_config_refs_clears_stale_keys_and_snapshot_skips_non_mapping(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.storage import db, db_orders, db_state

        orig_db = rt.PATHS.db_path
        orig_cfg = dict(rt.STATE.config)
        orig_lots = dict(rt.STATE.lot_mapping)
        try:
            rt.STATE.config["stale_unused_key"] = "old_val"
            config_storage.sync_runtime_config_refs({"services": {}, "lot_mapping": {}})
            assert "stale_unused_key" not in rt.STATE.config

            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                inserted = db_state.import_legacy_snapshot(
                    [
                        "corrupted_string",
                        None,
                        {"order_id": "FP-VALID-SNAP", "summa": 42.0},
                    ],
                    {"waiting_for_link": "bad_type"},
                    migrated_at="1000.0",
                )
                assert inserted == 1
                assert db_orders.get_order("FP-VALID-SNAP") is not None
        finally:
            rt.PATHS.db_path = orig_db
            rt.STATE.config.clear()
            rt.STATE.config.update(orig_cfg)
            rt.STATE.lot_mapping.clear()
            rt.STATE.lot_mapping.update(orig_lots)

    def test_wal_read_only_queries_do_not_acquire_db_lock_or_run_ddl(self):
        import tempfile
        import threading
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt
        from src.storage import db, db_orders, db_state

        orig_db = rt.PATHS.db_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.db_path = str(Path(tmp) / "autosmm.db")
                db.init_db(rt.PATHS.db_path)
                db_orders.upsert_order(101, "FP-RO-1", 555, "pending", 90.0, "https://t.me/a", 100, 1)
                db_state.save_state({"custom_flag": "ok"})

                lock = db.get_db_lock(rt.PATHS.db_path)
                read_results = {}
                read_errors = []

                def reader():
                    try:
                        with mock.patch.object(db, "init_db", side_effect=AssertionError("unexpected DDL on cached read")):
                            read_results["order"] = db_orders.get_order("FP-RO-1")
                            read_results["orders"] = db_orders.list_orders()
                            read_results["state"] = db_state.load_state()
                    except Exception as exc:
                        read_errors.append(exc)

                with lock:
                    t = threading.Thread(target=reader)
                    t.start()
                    t.join(timeout=2.0)
                    assert not t.is_alive()

                assert read_errors == []
                assert read_results["order"]["panel_order_id"] == 555
                assert len(read_results["orders"]) == 1
                assert read_results["state"]["custom_flag"] == "ok"

                with db.connect(rt.PATHS.db_path, read_only=True) as ro_conn:
                    with pytest.raises(sqlite3.OperationalError):
                        ro_conn.execute("DELETE FROM orders WHERE order_id = ?", ("FP-RO-1",))

                db.invalidate_schema_cache(rt.PATHS.db_path)
                assert not db._is_db_schema_cached(rt.PATHS.db_path)
        finally:
            rt.PATHS.db_path = orig_db

    def test_read_log_export_bytes_missing_file_raises_filenotfound(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt

        orig_log = rt.PATHS.log_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.log_path = str(Path(tmp) / "missing.log")
                with pytest.raises(FileNotFoundError):
                    maintenance.read_log_export_bytes()
        finally:
            rt.PATHS.log_path = orig_log

    def test_load_config_preserves_live_file_on_transient_oserror(self):
        import builtins
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt

        orig_cfg_path = rt.PATHS.config_path
        orig_bak_path = rt.PATHS.config_bak_path
        orig_config = dict(rt.STATE.config)
        orig_lots = dict(rt.STATE.lot_mapping)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg_path = Path(tmp) / "auto_lots.json"
                bak_path = Path(tmp) / "auto_lots.json.bak"
                live_payload = {
                    "services": {"1": {"api_url": "https://panel.example/api/v2", "api_key": "LIVE_KEY"}},
                    "lot_mapping": {"lot_1": {"name": "VIP", "service_id": 77}},
                }
                cfg_path.write_text(json.dumps(live_payload), encoding="utf-8")

                rt.PATHS.config_path = str(cfg_path)
                rt.PATHS.config_bak_path = str(bak_path)
                rt.STATE.config.clear()
                rt.STATE.lot_mapping.clear()

                real_open = builtins.open

                def failing_open(file, *args, **kwargs):
                    if Path(file) == cfg_path:
                        raise PermissionError("locked by antivirus")
                    return real_open(file, *args, **kwargs)

                with mock.patch("builtins.open", side_effect=failing_open):
                    fallback_cfg = config_storage.load_config()

                assert "services" in fallback_cfg
                assert list(Path(tmp).glob("auto_lots.json.corrupt_*")) == []
                assert json.loads(cfg_path.read_text(encoding="utf-8")) == live_payload

                reloaded = config_storage.load_config()
                assert reloaded["lot_mapping"]["lot_1"]["service_id"] == 77
        finally:
            rt.PATHS.config_path = orig_cfg_path
            rt.PATHS.config_bak_path = orig_bak_path
            rt.STATE.config.clear()
            rt.STATE.config.update(orig_config)
            rt.STATE.lot_mapping.clear()
            rt.STATE.lot_mapping.update(orig_lots)

    def test_claim_preserves_zero_chat_id_and_zero_summa(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                ok_claim, reason, _row = db_order_claims.claim_order_for_panel_submission(
                    "FP-ZERO-CHAT",
                    saved_link="https://t.me/ch",
                    service_number=1,
                    seed_fields={"buyer_id": 9, "chat_id": 0, "quantity": 100, "service_id": 5, "price": 0.0},
                )
                assert ok_claim, reason
                claimed = db_orders.get_order("FP-ZERO-CHAT")
                assert claimed["chat_id"] == 0
                assert claimed["summa"] == 0.0

                db_orders.upsert_order_dict(
                    {
                        "order_id": "FP-ZERO-SUMMA",
                        "summa": 0.0,
                        "order_price": 120.0,
                        "quantity": 100,
                        "service_id": 5,
                        "service_number": 1,
                    }
                )
                zero_summa = db_orders.get_order("FP-ZERO-SUMMA")
                assert zero_summa["summa"] == 0.0

    def test_validate_backup_wrapper_rejects_invalid_api_url_scheme(self):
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

    def test_repo_root_has_no_runtime_storage_directory(self):
        repo_storage_dir = Path(__file__).resolve().parent.parent / "storage"
        assert not repo_storage_dir.exists()

    def test_db_stat_signature_supports_zero_inode_filesystems(self):
        import os

        with tempfile.NamedTemporaryFile() as tmp:
            sig = db._stat_signature(tmp.name)
            assert sig is not None
            assert isinstance(sig, tuple)
            assert len(sig) == 3

            fake_stat = os.stat_result((33188, 0, 2, 1, 1000, 1000, 42, 100, 200, 300))
            with mock.patch("os.stat", return_value=fake_stat):
                sig_no_ino = db._stat_signature("dummy_path")
                assert sig_no_ino is not None
                assert len(sig_no_ino) == 3

    def test_load_config_recovers_from_bak_when_primary_missing(self):
        import os

        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "auto_lots.json")
            bak_path = os.path.join(tmp_dir, "auto_lots.json.bak")
            bak_data = {
                "services": {"1": {"name": "RecoveredService"}},
                "lot_mapping": {"lot_1": {"name": "RecoveredLot"}},
            }
            with open(bak_path, "w", encoding="utf-8") as fh:
                json.dump(bak_data, fh)
            assert not os.path.exists(cfg_path)

            with (
                mock.patch.object(rt.PATHS, "config_path", cfg_path),
                mock.patch.object(rt.PATHS, "config_bak_path", bak_path),
            ):
                cfg = storage.load_config()
                assert "1" in cfg.get("services", {})
                assert cfg["services"]["1"]["name"] == "RecoveredService"
                assert os.path.exists(cfg_path)
                with open(bak_path, "r", encoding="utf-8") as fh:
                    cur_bak = json.load(fh)
                assert cur_bak["services"]["1"]["name"] == "RecoveredService"

    def test_wipe_all_autosmm_data_clears_memory_contexts_and_config(self):
        import os

        orig_config = dict(rt.STATE.config)
        orig_lot_mapping = dict(rt.STATE.lot_mapping)
        orig_waiting = dict(rt.STATE.waiting_for_link)
        rt.STATE.config["test_key"] = "test_val"
        rt.STATE.lot_mapping["lot_a"] = {"name": "A"}
        with rt.STATE.context_lock:
            rt.STATE.waiting_for_link["123"] = {"order": 1}

        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                test_db = os.path.join(tmp_dir, "autosmm.db")
                with open(test_db, "w", encoding="utf-8") as fh:
                    fh.write("db")
                with (
                    mock.patch.object(rt.PATHS, "db_path", test_db),
                    mock.patch.object(rt.PATHS, "config_path", os.path.join(tmp_dir, "nonexistent.json")),
                ):
                    _removed, failed = maintenance.wipe_all_autosmm_data()
                    assert len(rt.STATE.config) == 0
                    assert len(rt.STATE.lot_mapping) == 0
                    with rt.STATE.context_lock:
                        assert len(rt.STATE.waiting_for_link) == 0
                    assert len(failed) == 0
        finally:
            rt.STATE.config.clear()
            rt.STATE.config.update(orig_config)
            rt.STATE.lot_mapping.clear()
            rt.STATE.lot_mapping.update(orig_lot_mapping)
            rt.STATE.waiting_for_link.clear()
            rt.STATE.waiting_for_link.update(orig_waiting)

    def test_corrupt_v2_backup_rejected_by_validation_and_does_not_wipe_db(self):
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

    def test_storage_typed_order_records_and_dto_mapping(self):
        from src import models

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_orders_data(
                    [
                        {
                            "order_id": "REC1",
                            "buyer_username": "buyer_rec",
                            "service_number": 2,
                            "quantity": 250,
                            "status": "in_progress",
                            "panel_order_id": 7777,
                        }
                    ]
                )

                rec = storage.get_order_record("REC1")
                assert rec is not None
                assert isinstance(rec, models.OrderRecord)
                assert rec.order_id == "REC1"
                assert rec.service_number == 2
                assert rec.quantity == 250
                assert rec.panel_order_id == 7777

                dto = rec.to_dto()
                assert isinstance(dto, models.SmmOrderDTO)
                assert dto.order_id == "REC1"
                assert dto.quantity == 250
                assert dto.panel_order_id == 7777

                records = storage.list_order_records()
                assert len(records) == 1
                assert isinstance(records[0], models.OrderRecord)

    def test_path_locks_registry_evicts_released_entries_on_unique_writes(self):

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            before_keys = set(config_storage._PATH_LOCKS.keys())
            written_paths = []
            for idx in range(25):
                target = base / f"autosmm_backup_unique_{idx}.json"
                written_paths.append(target)
                assert config_storage.safe_write_json(str(target), {"idx": idx})

            after_keys = set(config_storage._PATH_LOCKS.keys())
            for target in written_paths:
                norm_key = config_storage.os.path.normcase(config_storage.os.path.abspath(str(target)))
                assert norm_key not in after_keys
            assert after_keys == before_keys

            # Concurrent writers targeting the same path still synchronize safely
            shared = base / "shared.json"
            errors = []

            def _writer(val: int) -> None:
                try:
                    config_storage._write_json_atomic(str(shared), {"val": val})
                except Exception as exc:  # pragma: no cover - assertion verifies empty
                    errors.append(exc)

            threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            assert errors == []
            shared_key = config_storage.os.path.normcase(config_storage.os.path.abspath(str(shared)))
            assert shared_key not in config_storage._PATH_LOCKS

    def test_emergency_backup_uses_bak_and_aborts_when_both_corrupt(self):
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

    def test_backup_validation_requires_complete_sections_and_restores_event_inbox(self):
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

