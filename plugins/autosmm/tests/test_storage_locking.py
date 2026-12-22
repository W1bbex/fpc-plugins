"""Domain tests extracted for AutoSMM storage locking, recovery, and backup safety."""

from __future__ import annotations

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
    config_storage,
    db,
    db_order_claims,
    db_orders,
    maintenance,
    migrations,
    storage,
    valid_links,
)


def test_dynamic_db_lock_handles_db_path_switch_while_held():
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


def test_legacy_migration_flag_prevents_resurrection_of_deleted_orders():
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


def test_db_uses_normal_synchronous_and_readonly_schema_check():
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


def test_save_orders_log_preserves_fields_and_returns_bool_on_error():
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
                    db_orders, "update_order_fields_on_conn", side_effect=sqlite3.OperationalError("locked")
                ),
                mock.patch.object(
                    db_orders, "save_order_on_conn", side_effect=sqlite3.OperationalError("locked")
                ),
            ):
                assert storage.save_orders_log([{"order_id": "FP-KEEP-1", "status": "x"}]) is False

            # Monotonic completion flag and atomic rollback on mid-batch failure.
            db_orders.update_order_fields("FP-KEEP-1", completed_notification_sent=True)
            assert storage.save_orders_log([{"order_id": "FP-KEEP-1", "completed_notification_sent": False}]) is True
            assert db_orders.get_order("FP-KEEP-1")["completed_notification_sent"] is True

            real_save = db_orders.save_order_on_conn

            def _fail_second(conn, order, **kwargs):
                if order.get("order_id") == "FP-FAIL-2":
                    raise sqlite3.OperationalError("mid-batch boom")
                return real_save(conn, order, **kwargs)

            with mock.patch.object(db_orders, "save_order_on_conn", side_effect=_fail_second):
                assert (
                    storage.save_orders_log(
                        [
                            {"order_id": "FP-NEW-1", "summa": 10.0},
                            {"order_id": "FP-FAIL-2", "summa": 20.0},
                        ]
                    )
                    is False
                )
            assert db_orders.get_order("FP-NEW-1") is None
    finally:
        rt.PATHS.db_path = orig_db


def test_reset_valid_links_skips_migrated_flag_when_persistence_fails():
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


def test_migrations_merge_handles_broken_float_values():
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


def test_sync_runtime_config_refs_clears_stale_keys_and_snapshot_skips_non_mapping():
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

            # Existing order matched via order_id_funpay must not be overwritten; int/str keys deduplicate.
            inserted_dup = db_state.import_legacy_snapshot(
                [{"order_id_funpay": "FP-VALID-SNAP", "summa": 999.0}],
                {1: "int_val", "1": "str_val"},
                migrated_at="1001.0",
            )
            assert inserted_dup == 0
            assert db_orders.get_order("FP-VALID-SNAP")["summa"] == pytest.approx(42.0)
            assert db_state.load_state().get("1") == "int_val"
    finally:
        rt.PATHS.db_path = orig_db
        rt.STATE.config.clear()
        rt.STATE.config.update(orig_cfg)
        rt.STATE.lot_mapping.clear()
        rt.STATE.lot_mapping.update(orig_lots)


def test_wal_read_only_queries_do_not_acquire_db_lock_or_run_ddl():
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


def test_read_log_export_bytes_missing_file_raises_filenotfound():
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


def test_load_config_preserves_live_file_on_transient_oserror():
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


def test_claim_preserves_zero_chat_id_and_zero_summa():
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


def test_repo_root_has_no_runtime_storage_directory():
    repo_storage_dir = Path(__file__).resolve().parent.parent / "storage"
    assert not repo_storage_dir.exists()


def test_db_stat_signature_supports_zero_inode_filesystems():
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


def test_load_config_recovers_from_bak_when_primary_missing():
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
            with open(bak_path, encoding="utf-8") as fh:
                cur_bak = json.load(fh)
            assert cur_bak["services"]["1"]["name"] == "RecoveredService"


def test_wipe_all_autosmm_data_clears_memory_contexts_and_config():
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


def test_storage_typed_order_records_and_dto_mapping():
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


def test_path_locks_registry_evicts_released_entries_on_unique_writes():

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
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert errors == []
        shared_key = config_storage.os.path.normcase(config_storage.os.path.abspath(str(shared)))
        assert shared_key not in config_storage._PATH_LOCKS


def test_update_config_aborts_on_read_oserror_and_reindex_handles_null_lot_mapping():
    import tempfile
    from pathlib import Path
    from unittest import mock

    from src.storage import config_storage

    with tempfile.TemporaryDirectory() as tmp:
        cfg_file = Path(tmp) / "auto_lots.json"
        bak_file = Path(tmp) / "auto_lots.json.bak"
        original = {"services": {"1": {"name": "KeepMe"}}, "lot_mapping": {}}
        cfg_file.write_text(json.dumps(original), encoding="utf-8")
        bak_file.write_text(json.dumps(original), encoding="utf-8")

        with mock.patch.object(
            config_storage, "_read_config_file", return_value=(None, PermissionError("locked"))
        ):
            with pytest.raises(PermissionError, match="locked"):
                config_storage.update_config(
                    lambda cfg: cfg.__setitem__("services", {}),
                    config_path=str(cfg_file),
                    config_bak_path=str(bak_file),
                )

        assert json.loads(cfg_file.read_text(encoding="utf-8")) == original
        assert json.loads(bak_file.read_text(encoding="utf-8")) == original

        null_cfg = {"services": {}, "lot_mapping": None}
        config_storage.reindex_lots(null_cfg, config_path=str(cfg_file), config_bak_path=str(bak_file))
        assert null_cfg["lot_mapping"] == {}


def test_get_db_lock_for_targets_explicit_paths_and_writes_begin_immediate(tmp_path):
    p1 = tmp_path / "one.db"
    p2 = tmp_path / "two.db"
    assert storage.get_db_lock_for(db_path=str(p1)) is db.get_db_lock(str(p1))
    assert storage.get_db_lock_for(db_path=str(p1)) is not storage.get_db_lock_for(db_path=str(p2))

    seen_sql: list[str] = []
    real_connect = db.connect

    from contextlib import contextmanager

    @contextmanager
    def _traced_connect(*args, **kwargs):
        with real_connect(*args, **kwargs) as conn:
            conn.set_trace_callback(seen_sql.append)
            yield conn

    db.init_db(str(p1))
    with mock.patch.object(db_orders, "connect", _traced_connect):
        db_orders.upsert_order(1, "FP-BI-1", 10, "pending", 5.0, "", 1, 1, db_path=str(p1))
        assert any("BEGIN IMMEDIATE" in stmt for stmt in seen_sql)
        seen_sql.clear()
        db_orders.update_order_fields("FP-BI-1", db_path=str(p1), status="completed")
        assert any("BEGIN IMMEDIATE" in stmt for stmt in seen_sql)
    seen_sql.clear()
    with mock.patch.object(db_order_claims, "connect", _traced_connect):
        db_order_claims.rename_orders_service_number(1, 2, db_path=str(p1))
        assert any("BEGIN IMMEDIATE" in stmt for stmt in seen_sql)
