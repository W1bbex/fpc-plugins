import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.models import BuyerFlowState, FunPayStatus, OrderRecord
from src.storage import backups, db, db_orders, db_state, migrations, storage


class RuntimeStorageTests(unittest.TestCase):
    def test_config_round_trip_and_backup_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cfg_path = base / "auto_lots.json"
            bak_path = base / "auto_lots.json.bak"
            orig_config = dict(rt.STATE.config)
            orig_lot_mapping = dict(rt.STATE.lot_mapping)
            try:
                with (
                    mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                    mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                ):
                    config = storage.load_config()
                    config["lot_mapping"]["lot_1"] = {"service_id": 7}
                    storage.save_config(config)

                    cfg_path.write_text("{broken", encoding="utf-8")
                    recovered = storage.load_config()
                    self.assertIn("services", recovered)
                    self.assertEqual(recovered["lot_mapping"]["lot_1"]["service_id"], 7)
                    self.assertTrue(bak_path.exists())
            finally:
                rt.STATE.config.clear()
                rt.STATE.config.update(orig_config)
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(orig_lot_mapping)


    def test_legacy_json_to_sqlite_migration_merges_orders_runtime_log_and_state(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            db_path = base / "autosmm.db"
            data_path = base / "orders_data.json"
            runtime_path = base / "orders_runtime.json"
            log_path = base / "auto_smm_orders.json"
            state_path = base / "auto_smm_state.json"

            data_path.write_text(
                json.dumps(
                    [
                        {
                            "order_id": "FP-42",
                            "chat_id": 100,
                            "id_zakaz": 777,
                            "status": "pending",
                            "is_refunded": True,
                            "summa": 150.0,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            runtime_path.write_text(
                json.dumps(
                    {
                        "FP-42": {
                            "panel_status": "completed",
                            "refund_source": "legacy",
                            "completed_notification_sent": True,
                        }
                    }
                ),
                encoding="utf-8",
            )
            log_path.write_text(
                json.dumps(
                    [
                        {
                            "order_id": "FP-42",
                            "date": "2025-05-01 12:00:00",
                            "service_name": "Followers",
                            "summa": 150.0,
                            "chistota": 120.0,
                        },
                        {
                            "order_id": "FP-LOG-ONLY",
                            "date": "2025-05-01 13:00:00",
                            "service_name": "Likes",
                            "summa": 50.0,
                            "chistota": 35.0,
                        },
                    ]
                ),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps({"telemetry_consent": True, "valid_links_defaults_migrated": True}),
                encoding="utf-8",
            )

            migrated = migrations.migrate_legacy_json_to_sqlite(
                db_path=str(db_path),
                orders_data_path=str(data_path),
                orders_runtime_path=str(runtime_path),
                orders_log_path=str(log_path),
                state_path=str(state_path),
            )
            self.assertTrue(migrated)

            fp42 = db_orders.get_order("FP-42", db_path=str(db_path))
            self.assertIsNotNone(fp42)
            self.assertEqual(fp42["funpay_status"], FunPayStatus.REFUNDED.value)
            self.assertNotIn("is_refunded", fp42)
            self.assertEqual(fp42["refund_source"], "legacy")
            self.assertEqual(fp42["panel_status"], "completed")
            self.assertEqual(fp42["panel_order_id"], 777)
            self.assertEqual(fp42["service_name"], "Followers")
            self.assertTrue(fp42["completed_notification_sent"])

            log_only = db_orders.get_order("FP-LOG-ONLY", db_path=str(db_path))
            self.assertIsNotNone(log_only)
            self.assertEqual(log_only["status"], "unknown")
            self.assertEqual(log_only["summa"], 50.0)

            state = db_state.load_state(db_path=str(db_path))
            self.assertTrue(state["telemetry_consent"])
            self.assertIn("legacy_json_migrated_at", state)

            self.assertFalse(data_path.exists())
            self.assertTrue((base / "orders_data.json.migrated.bak").exists())
            self.assertFalse(
                migrations.migrate_legacy_json_to_sqlite(
                    db_path=str(db_path),
                    orders_data_path=str(data_path),
                    orders_runtime_path=str(runtime_path),
                    orders_log_path=str(log_path),
                    state_path=str(state_path),
                )
            )

    def test_order_upsert_partial_update_and_model_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.upsert_order_data(
                    10,
                    "order-1",
                    42,
                    "pending",
                    25.0,
                    "https://example.com",
                    100,
                    1,
                )
                storage.upsert_order_data(
                    10,
                    "order-1",
                    42,
                    "pending",
                    25.0,
                    "https://example.com",
                    100,
                    1,
                )
                orders = storage.load_orders_data()
                self.assertEqual(len(orders), 1)
                self.assertEqual(orders[0]["id_zakaz"], 42)
                self.assertEqual(orders[0]["panel_order_id"], 42)

                self.assertFalse(storage.update_order_fields("missing-id", status="completed"))
                updated = storage.update_order_fields(
                    "order-1",
                    funpay_status="closed",
                    panel_status="completed",
                    buyer_flow_state=BuyerFlowState.COMPLETED.value,
                    status_last_error="transient",
                )
                self.assertTrue(updated)

                fetched = storage.get_order_data("order-1")
                self.assertEqual(fetched["funpay_status"], "closed")
                self.assertEqual(fetched["panel_status"], "completed")
                self.assertEqual(fetched["status_last_error"], "transient")

                storage.update_order_fields("order-1", status_last_error="")
                cleared = storage.get_order_data("order-1")
                self.assertNotIn("status_last_error", cleared)

                record = OrderRecord.from_dict(cleared)
                self.assertEqual(record.order_id, "order-1")
                self.assertEqual(record.panel_order_id, 42)

    def test_concurrent_order_upserts_and_updates_preserve_all_records(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                errors = []
                barrier = threading.Barrier(8)

                def worker(worker_idx: int) -> None:
                    try:
                        barrier.wait(timeout=5)
                        for step in range(3):
                            oid = f"order-{worker_idx}-{step}"
                            storage.upsert_order_data(
                                worker_idx + 1,
                                oid,
                                1000 + worker_idx * 10 + step,
                                "pending",
                                15.0,
                                f"https://example.com/{oid}",
                                100,
                                1,
                            )
                            ok = storage.update_order_fields(
                                oid,
                                funpay_status="closed",
                                panel_status="completed",
                            )
                            self.assertTrue(ok)
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=15)

                self.assertEqual(errors, [])
                saved_orders = storage.load_orders_data()
                self.assertEqual(len(saved_orders), 24)
                by_id = {item["order_id"]: item for item in saved_orders}
                self.assertEqual(len(by_id), 24)
                for item in by_id.values():
                    self.assertEqual(item["funpay_status"], "closed")
                    self.assertEqual(item["panel_status"], "completed")

    def test_delete_orders_preserves_kv_state(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.update_state_fields(telemetry_consent=True, custom_flag="keep")
                storage.upsert_order_data(1, "FP-1", 101, "pending", 10.0, "https://t.me/a", 10, 1)
                deleted = storage.delete_orders_data()
                self.assertEqual(deleted, 1)
                self.assertEqual(storage.load_orders_data(), [])
                self.assertTrue(storage._load_autosmm_state()["telemetry_consent"])
                self.assertEqual(storage._load_autosmm_state()["custom_flag"], "keep")

    def test_backup_v2_export_restore_and_v1_compatibility(self):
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
                    cfg_path.write_text(json.dumps({"lot_mapping": {"lot_1": {"name": "VIP"}}, "services": {}}), encoding="utf-8")
                    links_path.write_text(json.dumps(["t.me"]), encoding="utf-8")
                    storage.upsert_order_data(1, "FP-V2", 301, "pending", 40.0, "https://t.me/x", 50, 1)
                    storage.update_state_fields(telemetry_consent=True, custom_flag="v2_val")

                    v2_payload = backups._build_full_backup_payload(reason="test")
                    self.assertEqual(v2_payload["autosmm_backup_version"], 2)
                    self.assertTrue(backups._validate_backup_wrapper(v2_payload)[0])
                    self.assertEqual(v2_payload["state"].get("custom_flag"), "v2_val")
                    self.assertNotIn("telemetry_consent", v2_payload["state"])

                    storage.delete_orders_data()
                    storage._save_autosmm_state({})
                    ok_v2, _msg_v2 = backups._restore_backup_wrapper(v2_payload)
                    self.assertTrue(ok_v2)
                    self.assertEqual(storage.get_order_data("FP-V2")["id_zakaz"], 301)
                    state_after_v2 = storage._load_autosmm_state()
                    self.assertEqual(state_after_v2.get("custom_flag"), "v2_val")
                    self.assertNotIn("telemetry_consent", state_after_v2)

                    v1_payload = {
                        "autosmm_backup_version": 1,
                        "files": {
                            "auto_lots.json": {"lot_mapping": {"lot_1": {"name": "Legacy"}}, "services": {}},
                            "valid_link.json": ["vk.com"],
                            "orders_data.json": [{"order_id": "FP-V1", "id_zakaz": 202, "status": "completed", "is_refunded": True}],
                            "orders_runtime.json": {"FP-V1": {"refund_source": "v1_backup"}},
                            "auto_smm_orders.json": [{"order_id": "FP-V1", "date": "2025-01-01 00:00:00", "service_name": "Old"}],
                            "auto_smm_state.json": {"custom_flag": "v1_val", "telemetry_consent": False},
                        },
                    }
                    ok_v1, _msg_v1 = backups._restore_backup_wrapper(v1_payload)
                    self.assertTrue(ok_v1)
                    restored_v1 = storage.get_order_data("FP-V1")
                    self.assertIsNotNone(restored_v1)
                    self.assertEqual(restored_v1["funpay_status"], "refunded")
                    self.assertEqual(restored_v1["refund_source"], "v1_backup")
                    state_after_v1 = storage._load_autosmm_state()
                    self.assertEqual(state_after_v1.get("custom_flag"), "v1_val")
                    self.assertNotIn("telemetry_consent", state_after_v1)
            finally:
                rt.STATE.config.clear()
                rt.STATE.config.update(orig_config)
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(orig_lot_mapping)

    def test_safe_write_json_concurrent_writes_and_error_status(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            target = base / "state.json"
            self.assertTrue(storage._safe_write_json(str(target), {"ok": True}))

            errors = []
            barrier = threading.Barrier(6)

            def writer(idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    for step in range(5):
                        ok = storage._safe_write_json(str(target), {"writer": idx, "step": step})
                        self.assertTrue(ok)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)

            self.assertEqual(errors, [])
            parsed = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("writer", parsed)
            self.assertEqual(list(base.glob("*.tmp")), [])

            self.assertFalse(storage._safe_write_json(str(target), {"bad": object()}))
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), parsed)

    def test_v1_sqlite_schema_migrates_fx_columns_and_log_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "autosmm.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE kv_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT);
                CREATE TABLE orders (
                    order_id TEXT PRIMARY KEY,
                    chat_id INTEGER,
                    buyer_id TEXT,
                    buyer_id_json TEXT,
                    buyer_username TEXT DEFAULT '',
                    lot_title TEXT DEFAULT '',
                    service_name TEXT DEFAULT '',
                    service_id INTEGER,
                    service_number INTEGER DEFAULT 1,
                    panel_order_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'pending',
                    panel_status TEXT,
                    funpay_status TEXT,
                    buyer_flow_state TEXT,
                    customer_url TEXT DEFAULT '',
                    saved_link TEXT,
                    quantity INTEGER NOT NULL DEFAULT 0,
                    total_quantity INTEGER NOT NULL DEFAULT 0,
                    done_quantity INTEGER NOT NULL DEFAULT 0,
                    left_quantity INTEGER NOT NULL DEFAULT 0,
                    progress_percent INTEGER NOT NULL DEFAULT 0,
                    order_amount_json TEXT,
                    order_price_json TEXT,
                    summa REAL NOT NULL DEFAULT 0.0,
                    spent REAL NOT NULL DEFAULT 0.0,
                    chistota REAL NOT NULL DEFAULT 0.0,
                    currency TEXT NOT NULL DEFAULT 'RUB',
                    fallback_used INTEGER,
                    fallback_reason TEXT,
                    completed_notification_sent INTEGER NOT NULL DEFAULT 0,
                    status_last_checked_at TEXT,
                    status_last_error TEXT,
                    incorrect_order_id_attempts INTEGER NOT NULL DEFAULT 0,
                    status_stop_reason TEXT,
                    manual_check_alert_sent INTEGER NOT NULL DEFAULT 0,
                    funpay_status_checked_at TEXT,
                    refund_detected_at TEXT,
                    refund_source TEXT,
                    panel_refund_cancel_attempted_at TEXT,
                    panel_refund_cancel_result TEXT,
                    last_prompt_ts TEXT,
                    created_at INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT,
                    date TEXT,
                    extra_json TEXT NOT NULL DEFAULT '{}'
                );
                INSERT INTO orders (order_id, service_name, date, summa, spent, currency, chistota)
                VALUES ('FP-MIG', 'TestSvc', '2026-01-01 00:00:00', 200.0, 1.0, 'USD', 110.0);
                """
            )
            conn.commit()
            conn.close()

            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                db.init_db(str(db_path))
                check_conn = sqlite3.connect(str(db_path))
                cols = {row[1] for row in check_conn.execute("PRAGMA table_info(orders)").fetchall()}
                schema_ver_row = check_conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
                check_conn.close()
                self.assertIn("spent_rub", cols)
                self.assertIn("fx_rate_to_rub", cols)
                self.assertEqual(schema_ver_row[0], db.SCHEMA_VERSION)

                storage.save_orders_log(
                    [
                        {
                            "order_id": "FP-MIG",
                            "date": "2026-01-01 00:00:00",
                            "summa": 200.0,
                            "spent": 1.0,
                            "currency": "USD",
                            "spent_rub": 90.0,
                            "fx_rate_to_rub": 90.0,
                            "service_name": "TestSvc",
                            "chistota": 110.0,
                        }
                    ]
                )
                entries = storage.load_orders_log()
                self.assertEqual(len(entries), 1)
                self.assertAlmostEqual(entries[0]["spent_rub"], 90.0)
                self.assertAlmostEqual(entries[0]["fx_rate_to_rub"], 90.0)

    def test_restore_backup_failure_rolls_back_config_files_without_mixed_state(self):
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
                    cfg_path.write_text(json.dumps({"marker": "old_cfg", "services": {}, "lot_mapping": {}}), encoding="utf-8")
                    links_path.write_text(json.dumps(["t.me"]), encoding="utf-8")
                    storage.upsert_order_data(1, "FP-OLD", 111, "pending", 25.0, "https://t.me/old", 10, 1)

                    bad_payload = {
                        "autosmm_backup_version": 2,
                        "files": {
                            "auto_lots.json": {"marker": "new_cfg", "services": {}, "lot_mapping": {}},
                            "valid_link.json": ["vk.com"],
                        },
                        "orders": [{"order_id": "FP-NEW", "chat_id": 2, "panel_order_id": 222, "status": "pending"}],
                        "state": {"telemetry_consent": False},
                    }

                    with mock.patch.object(db_state, "restore_snapshot", side_effect=sqlite3.OperationalError("db write failed")):
                        ok, msg = backups._restore_backup_wrapper(bad_payload)

                    self.assertFalse(ok)
                    self.assertIn("Не удалось восстановить бэкап", msg)
                    self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["marker"], "old_cfg")
                    self.assertEqual(json.loads(links_path.read_text(encoding="utf-8")), ["t.me"])
                    self.assertIsNotNone(storage.get_order_data("FP-OLD"))
                    self.assertIsNone(storage.get_order_data("FP-NEW"))
            finally:
                rt.STATE.config.clear()
                rt.STATE.config.update(orig_config)
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(orig_lot_mapping)



class StorageResilienceTests(unittest.TestCase):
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
                self.assertIsNot(db.get_db_lock(db1), db.get_db_lock(db2))

                rt.PATHS.db_path = db1
                with storage.ORDERS_LOCK:
                    self.assertTrue(storage.ORDERS_LOCK._is_owned())
                    rt.PATHS.db_path = db2
                self.assertFalse(storage.ORDERS_LOCK._is_owned())
        finally:
            rt.PATHS.db_path = orig_db

    def test_legacy_migration_flag_prevents_resurrection_of_deleted_orders(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt
        from src.storage import db, db_orders, db_state, storage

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
                    storage.migrate_autosmm_files_from_legacy_if_needed()

                self.assertIsNone(db_orders.get_order("FP-GHOST"))
                self.assertFalse(legacy_orders.exists())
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
                ok_bad, _msg_bad = backups._validate_backup_wrapper(bad_wrapper)
                self.assertFalse(ok_bad)

                names = {backups._backup_filename() for _ in range(5)}
                self.assertEqual(len(names), 5)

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
                    ok_restore, _msg_restore = backups._restore_backup_wrapper(valid_wrapper)
                self.assertFalse(ok_restore)
                self.assertIn("orig_bak", Path(rt.PATHS.config_bak_path).read_text(encoding="utf-8"))
                self.assertIn("old", Path(rt.PATHS.config_path).read_text(encoding="utf-8"))
        finally:
            rt.PATHS.db_path = orig_db
            rt.PATHS.config_path = orig_cfg
            rt.PATHS.config_bak_path = orig_bak
            rt.PATHS.valid_links_path = orig_links
            rt.PATHS.backups_dir = orig_baks_dir

    def test_db_uses_normal_synchronous_and_readonly_schema_check(self):
        import sqlite3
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

                with db._connect(db_path) as conn:
                    sync_val = conn.execute("PRAGMA synchronous").fetchone()[0]
                    self.assertEqual(sync_val, 1)

                ro_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    self.assertTrue(db._has_current_schema_version(ro_conn))
                finally:
                    ro_conn.close()
        finally:
            rt.PATHS.db_path = orig_db

    def test_save_orders_log_preserves_fields_and_returns_bool_on_error(self):
        import sqlite3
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
                self.assertTrue(ok)
                row = db_orders.get_order("FP-KEEP-1")
                self.assertAlmostEqual(row["chistota"], 145.0)
                self.assertEqual(row["panel_order_id"], 777)

                with (
                    mock.patch.object(
                        db_orders, "update_order_fields", side_effect=sqlite3.OperationalError("locked")
                    ),
                    mock.patch.object(
                        db_orders, "upsert_order_dict", side_effect=sqlite3.OperationalError("locked")
                    ),
                ):
                    self.assertIs(storage.save_orders_log([{"order_id": "FP-KEEP-1", "status": "x"}]), False)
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
                with mock.patch.object(storage, "save_valid_links", return_value=False):
                    links = storage.reset_valid_links_to_defaults()
                self.assertIsInstance(links, list)
                self.assertFalse(storage._valid_links_defaults_migrated())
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
        self.assertEqual(ordered_ids, ["FP-FLOAT-1"])
        self.assertEqual(merged["FP-FLOAT-1"]["summa"], 0.0)
        self.assertEqual(merged["FP-FLOAT-1"]["spent"], 0.0)

    def test_sync_runtime_config_refs_clears_stale_keys_and_snapshot_skips_non_mapping(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.storage import db, db_orders, db_state, storage

        orig_db = rt.PATHS.db_path
        orig_cfg = dict(rt.STATE.config)
        orig_lots = dict(rt.STATE.lot_mapping)
        try:
            rt.STATE.config["stale_unused_key"] = "old_val"
            storage._sync_runtime_config_refs({"services": {}, "lot_mapping": {}})
            self.assertNotIn("stale_unused_key", rt.STATE.config)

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
                self.assertEqual(inserted, 1)
                self.assertIsNotNone(db_orders.get_order("FP-VALID-SNAP"))
        finally:
            rt.PATHS.db_path = orig_db
            rt.STATE.config.clear()
            rt.STATE.config.update(orig_cfg)
            rt.STATE.lot_mapping.clear()
            rt.STATE.lot_mapping.update(orig_lots)

    def test_wal_read_only_queries_do_not_acquire_db_lock_or_run_ddl(self):
        import sqlite3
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
                    self.assertFalse(t.is_alive())

                self.assertEqual(read_errors, [])
                self.assertEqual(read_results["order"]["panel_order_id"], 555)
                self.assertEqual(len(read_results["orders"]), 1)
                self.assertEqual(read_results["state"]["custom_flag"], "ok")

                with db._connect(rt.PATHS.db_path, read_only=True) as ro_conn:
                    with self.assertRaises(sqlite3.OperationalError):
                        ro_conn.execute("DELETE FROM orders WHERE order_id = ?", ("FP-RO-1",))

                db.invalidate_schema_cache(rt.PATHS.db_path)
                self.assertFalse(db._is_db_schema_cached(rt.PATHS.db_path))
        finally:
            rt.PATHS.db_path = orig_db

    def test_read_log_export_bytes_missing_file_raises_filenotfound(self):
        import tempfile
        from pathlib import Path

        from src import runtime as rt
        from src.storage import storage

        orig_log = rt.PATHS.log_path
        try:
            with tempfile.TemporaryDirectory() as tmp:
                rt.PATHS.log_path = str(Path(tmp) / "missing.log")
                with self.assertRaises(FileNotFoundError):
                    storage.read_log_export_bytes()
        finally:
            rt.PATHS.log_path = orig_log

    def test_load_config_preserves_live_file_on_transient_oserror(self):
        import builtins
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from src import runtime as rt
        from src.storage import config_storage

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

                self.assertIn("services", fallback_cfg)
                self.assertEqual(list(Path(tmp).glob("auto_lots.json.corrupt_*")), [])
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8")), live_payload)

                reloaded = config_storage.load_config()
                self.assertEqual(reloaded["lot_mapping"]["lot_1"]["service_id"], 77)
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
                ok_claim, reason, _row = db_orders.claim_order_for_panel_submission(
                    "FP-ZERO-CHAT",
                    saved_link="https://t.me/ch",
                    service_number=1,
                    seed_fields={"buyer_id": 9, "chat_id": 0, "quantity": 100, "service_id": 5, "price": 0.0},
                )
                self.assertTrue(ok_claim, reason)
                claimed = db_orders.get_order("FP-ZERO-CHAT")
                self.assertEqual(claimed["chat_id"], 0)
                self.assertEqual(claimed["summa"], 0.0)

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
                self.assertEqual(zero_summa["summa"], 0.0)

    def test_validate_backup_wrapper_rejects_invalid_api_url_scheme(self):
        ok_backup, backup_msg = backups._validate_backup_wrapper(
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
        self.assertFalse(ok_backup)
        self.assertIn("api_url", backup_msg)

    def test_repo_root_has_no_runtime_storage_directory(self):
        repo_storage_dir = Path(__file__).resolve().parent.parent / "storage"
        self.assertFalse(repo_storage_dir.exists())

    def test_db_stat_signature_supports_zero_inode_filesystems(self):
        import os

        with tempfile.NamedTemporaryFile() as tmp:
            sig = db._stat_signature(tmp.name)
            self.assertIsNotNone(sig)
            self.assertIsInstance(sig, tuple)
            self.assertEqual(len(sig), 3)

            fake_stat = os.stat_result((33188, 0, 2, 1, 1000, 1000, 42, 100, 200, 300))
            with mock.patch("os.stat", return_value=fake_stat):
                sig_no_ino = db._stat_signature("dummy_path")
                self.assertIsNotNone(sig_no_ino)
                self.assertEqual(len(sig_no_ino), 3)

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
            self.assertFalse(os.path.exists(cfg_path))

            with (
                mock.patch.object(rt.PATHS, "config_path", cfg_path),
                mock.patch.object(rt.PATHS, "config_bak_path", bak_path),
            ):
                cfg = storage.load_config()
                self.assertIn("1", cfg.get("services", {}))
                self.assertEqual(cfg["services"]["1"]["name"], "RecoveredService")
                self.assertTrue(os.path.exists(cfg_path))
                with open(bak_path, "r", encoding="utf-8") as fh:
                    cur_bak = json.load(fh)
                self.assertEqual(cur_bak["services"]["1"]["name"], "RecoveredService")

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
                    _removed, failed = storage.wipe_all_autosmm_data()
                    self.assertEqual(len(rt.STATE.config), 0)
                    self.assertEqual(len(rt.STATE.lot_mapping), 0)
                    with rt.STATE.context_lock:
                        self.assertEqual(len(rt.STATE.waiting_for_link), 0)
                    self.assertEqual(len(failed), 0)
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

                ok, err = backups._validate_backup_wrapper(corrupt_payload)
                self.assertFalse(ok)
                self.assertIn("некорректная запись заказа", err)

                with self.assertRaises(ValueError):
                    db_state.restore_snapshot(
                        orders=[None, {"status": "pending"}],
                        state={},
                        db_path=str(db_path),
                    )

                remaining = storage.load_orders_data()
                self.assertEqual(len(remaining), 1)
                self.assertEqual(remaining[0]["order_id"], "EXISTING1")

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
                self.assertIsNotNone(rec)
                self.assertIsInstance(rec, models.OrderRecord)
                self.assertEqual(rec.order_id, "REC1")
                self.assertEqual(rec.service_number, 2)
                self.assertEqual(rec.quantity, 250)
                self.assertEqual(rec.panel_order_id, 7777)

                dto = rec.to_dto()
                self.assertIsInstance(dto, models.SmmOrderDTO)
                self.assertEqual(dto.order_id, "REC1")
                self.assertEqual(dto.quantity, 250)
                self.assertEqual(dto.panel_order_id, 7777)

                records = storage.list_order_records()
                self.assertEqual(len(records), 1)
                self.assertIsInstance(records[0], models.OrderRecord)

    def test_path_locks_registry_evicts_released_entries_on_unique_writes(self):
        from src.storage import config_storage

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            before_keys = set(config_storage._PATH_LOCKS.keys())
            written_paths = []
            for idx in range(25):
                target = base / f"autosmm_backup_unique_{idx}.json"
                written_paths.append(target)
                self.assertTrue(config_storage._safe_write_json(str(target), {"idx": idx}))

            after_keys = set(config_storage._PATH_LOCKS.keys())
            for target in written_paths:
                norm_key = config_storage.os.path.normcase(config_storage.os.path.abspath(str(target)))
                self.assertNotIn(norm_key, after_keys)
            self.assertEqual(after_keys, before_keys)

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
            self.assertEqual(errors, [])
            shared_key = config_storage.os.path.normcase(config_storage.os.path.abspath(str(shared)))
            self.assertNotIn(shared_key, config_storage._PATH_LOCKS)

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
                bpath = backups._create_full_backup(reason="before_delete")
                self.assertIsNotNone(bpath)
                exported = json.loads(Path(bpath).read_text(encoding="utf-8"))
                self.assertEqual(exported["files"]["auto_lots.json"]["services"]["1"]["name"], "BakSvc")

                # Primary corrupt + .bak corrupt -> emergency backup fails (returns None) instead of exporting {}
                bak_path.write_text("{also_corrupt", encoding="utf-8")
                self.assertIsNone(backups._create_full_backup(reason="before_delete"))

    def test_backup_validation_requires_complete_sections_and_restores_event_inbox(self):
        from src.storage import db_inbox

        # Incomplete v2 and v1 payloads are rejected
        ok_v2_empty, msg_v2 = backups._validate_backup_wrapper(
            {"autosmm_backup_version": 2, "files": {}, "orders": [], "state": {}}
        )
        self.assertFalse(ok_v2_empty)
        self.assertIn("неполный", msg_v2)

        ok_v1_partial, msg_v1 = backups._validate_backup_wrapper(
            {"autosmm_backup_version": 1, "files": {"auto_lots.json": {}}}
        )
        self.assertFalse(ok_v1_partial)
        self.assertIn("неполный", msg_v1)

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
                    self.assertEqual(len(payload["event_inbox"]), 1)
                    self.assertEqual(payload["event_inbox"][0]["event_key"], "new_order:FP-INBOX-1")

                    # Clear inbox and replace with unrelated event, then restore snapshot -> only snapshot event remains
                    db_inbox.mark_inbox_event_done("new_order:FP-INBOX-1")
                    db_inbox.enqueue_inbox_event("new_order:FP-STALE", "new_order", {"id": "FP-STALE"})

                    ok_res, _ = backups._restore_backup_wrapper(payload)
                    self.assertTrue(ok_res)
                    restored_keys = [row["event_key"] for row in db_inbox.list_pending_inbox_events()]
                    self.assertEqual(restored_keys, ["new_order:FP-INBOX-1"])

                    # Restoring v2 payload without event_inbox clears pre-existing pending queue
                    payload_no_inbox = dict(payload)
                    payload_no_inbox.pop("event_inbox", None)
                    ok_res2, _ = backups._restore_backup_wrapper(payload_no_inbox)
                    self.assertTrue(ok_res2)
                    self.assertEqual(db_inbox.list_pending_inbox_events(), [])
            finally:
                rt.STATE.config.clear()
                rt.STATE.config.update(orig_config)
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(orig_lot_mapping)

def test_restore_preserves_default_domains_on_a_new_instance():
    snapshot = backups._build_full_backup_payload("manual_export")
    assert not Path(rt.PATHS.valid_links_path).exists()
    before = storage.load_valid_links()
    assert "t.me" in before

    ok, detail = backups._restore_backup_wrapper(snapshot)

    assert ok, detail
    assert storage.load_valid_links() == before


def test_restore_preserves_original_bytes_of_corrupt_json():
    import base64

    links = Path(rt.PATHS.valid_links_path)
    links.parent.mkdir(parents=True, exist_ok=True)
    links.write_text('["t.me"]', encoding="utf-8")
    snapshot = backups._build_full_backup_payload("manual_export")
    links.write_bytes(b"{broken")

    ok, detail = backups._restore_backup_wrapper(snapshot)

    assert ok, detail
    assert json.loads(links.read_text(encoding="utf-8")) == ["t.me"]
    [copy_path] = Path(rt.PATHS.backups_dir).glob("autosmm_emergency_backup_*.json")
    saved = json.loads(copy_path.read_text(encoding="utf-8"))
    assert base64.b64decode(saved["invalid_files_base64"]["valid_link.json"]) == b"{broken"


def test_export_reads_nonempty_backup_when_primary_config_is_empty():
    primary = Path(rt.PATHS.config_path)
    primary.parent.mkdir(parents=True, exist_ok=True)
    primary.write_text("{}", encoding="utf-8")
    cfg = {"lot_mapping": {"lot_1": {"name": "Lot"}}}
    Path(rt.PATHS.config_bak_path).write_text(json.dumps(cfg), encoding="utf-8")

    assert backups._build_full_backup_payload("manual_export")["files"]["auto_lots.json"] == cfg


def test_panel_renumbering_migrates_lot_with_implicit_panel_one():
    storage.save_config({
        "lot_mapping": {"lot_1": {"name": "Lot"}},
        "services": {"1": {"name": "Panel", "api_url": "https://panel.example/api"}},
    })

    ok, detail = storage.rename_panel_service(1, 2, "Panel")

    assert ok, detail
    cfg = storage.load_config()
    assert "1" not in cfg["services"]
    assert cfg["lot_mapping"]["lot_1"]["service_number"] == 2


def test_saving_panel_order_id_preserves_a_partial_refund():
    db_orders.upsert_order_dict({"order_id": "FP-REFUND", "funpay_status": "partially_refunded"})
    stored = db_orders.upsert_order(101, "FP-REFUND", 8, "pending", 0.0, "", 10, 1)
    assert stored["id_zakaz"] == 8
    assert stored["funpay_status"] == "partially_refunded"


def test_v1_backup_and_prepare_params_preserve_order_id_funpay_without_data_loss():
    backup_payload = {
        "autosmm_backup_version": 1,
        "created_at": "2026-12-13 12:00:00",
        "files": {
            "auto_lots.json": {"lot_mapping": {}, "services": {"1": {"api_url": "https://panel.example/api"}}},
            "valid_link.json": ["t.me"],
            "orders_data.json": [
                {
                    "order_id_funpay": "FP-LEGACY-ID-1",
                    "chat_id": 111,
                    "panel_order_id": 444,
                    "status": "completed",
                    "summa": 20.0,
                    "quantity": 100,
                    "service_number": 1,
                }
            ],
            "orders_runtime.json": {},
            "auto_smm_orders.json": [{"order_id_funpay": "FP-LEGACY-LOG-2", "summa": 30.0}],
            "auto_smm_state.json": {},
        },
    }
    ok, msg = backups._restore_backup_wrapper(backup_payload)
    assert ok, msg
    row1 = db_orders.get_order("FP-LEGACY-ID-1")
    row2 = db_orders.get_order("FP-LEGACY-LOG-2")
    assert row1 is not None and row1["id_zakaz"] == 444
    assert row2 is not None and row2["summa"] == 30.0


def test_wipe_all_autosmm_data_blocks_legacy_config_resurrection_on_restart(tmp_path, monkeypatch):
    base = tmp_path / "storage_base"
    nested_cfg = base / "config" / "auto_lots.json"
    nested_links = base / "config" / "valid_link.json"
    nested_cfg.parent.mkdir(parents=True, exist_ok=True)
    nested_cfg.write_text('{"lot_mapping": {"lot_1": {"name": "Old Lot"}}, "services": {}}', encoding="utf-8")
    nested_links.write_text('["old-site.example"]', encoding="utf-8")

    legacy_dir = tmp_path / "legacy_cache"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_cfg = legacy_dir / "auto_lots.json"
    legacy_links = legacy_dir / "valid_link.json"
    legacy_cfg.write_text('{"lot_mapping": {"lot_1": {"name": "Legacy Cache Lot"}}, "services": {}}', encoding="utf-8")
    legacy_links.write_text('["legacy-cache.example"]', encoding="utf-8")

    monkeypatch.setattr(rt.PATHS, "base_storage_dir", base)
    monkeypatch.setattr(rt.PATHS, "config_path", str(base / "auto_lots.json"))
    monkeypatch.setattr(rt.PATHS, "config_bak_path", str(base / "auto_lots.json.bak"))
    monkeypatch.setattr(rt.PATHS, "valid_links_path", str(base / "valid_link.json"))
    monkeypatch.setattr(rt.PATHS, "db_path", str(base / "autosmm.db"))
    monkeypatch.setattr(rt.PATHS, "legacy_config_path", str(legacy_cfg))
    monkeypatch.setattr(rt.PATHS, "legacy_valid_links_path", str(legacy_links))

    # 1. Migrate before wipe: imports old config and archives source configs.
    storage.migrate_autosmm_files_from_legacy_if_needed()
    assert "lot_1" in storage.load_config()["lot_mapping"]

    # 2. Simulate an unarchived legacy cache file left around too, then wipe everything.
    legacy_cfg.write_text('{"lot_mapping": {"lot_1": {"name": "Leftover"}}, "services": {}}', encoding="utf-8")
    _removed, failed = storage.wipe_all_autosmm_data()
    assert failed == []

    # 3. Restart migration MUST NOT bring back old lots or valid links.
    storage.migrate_autosmm_files_from_legacy_if_needed()
    assert not Path(rt.PATHS.config_path).exists()
    assert storage.load_config()["lot_mapping"] == {}
    assert "old-site.example" not in storage.load_valid_links()
    assert "legacy-cache.example" not in storage.load_valid_links()


def test_backup_rejects_duplicate_normalized_order_ids_without_overwriting(tmp_path):
    import pytest

    db_path = tmp_path / "autosmm.db"
    cfg_path = tmp_path / "auto_lots.json"
    bak_path = tmp_path / "auto_lots.json.bak"
    links_path = tmp_path / "valid_link.json"
    backups_dir = tmp_path / "backups"

    with (
        mock.patch.object(rt.PATHS, "db_path", str(db_path)),
        mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
        mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
        mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
        mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
    ):
        db_state.restore_snapshot(orders=[{"order_id": "KEEP-1", "status": "completed", "summa": 99.0}], state={})
        dup_orders = [
            {"order_id": "FP-DUP", "status": "pending", "summa": 10.0},
            {"order_id_funpay": " FP-DUP ", "status": "completed", "summa": 20.0},
        ]

        # Direct storage layer refuses duplicate normalized IDs before DELETE FROM orders.
        with pytest.raises(ValueError):
            db_state.restore_snapshot(orders=dup_orders, state={})
        assert db_orders.get_order("KEEP-1") is not None

        # Backup wrapper validation rejects duplicates with row indices.
        dup_payload = {
            "autosmm_backup_version": backups.AUTOSMM_BACKUP_VERSION,
            "files": {"auto_lots.json": {}, "valid_link.json": []},
            "orders": dup_orders,
            "state": {},
            "event_inbox": [],
        }
        ok, msg = backups._validate_backup_wrapper(dup_payload)
        assert not ok
        assert "FP-DUP" in msg
        restored, _ = backups._restore_backup_wrapper(dup_payload)
        assert not restored
        keep_row = db_orders.get_order("KEEP-1")
        assert keep_row is not None and keep_row["summa"] == 99.0


def test_strict_before_delete_backup_fails_on_corrupt_sqlite_json(tmp_path):
    db_path = tmp_path / "autosmm.db"
    cfg_path = tmp_path / "auto_lots.json"
    bak_path = tmp_path / "auto_lots.json.bak"
    links_path = tmp_path / "valid_link.json"
    backups_dir = tmp_path / "backups"

    with (
        mock.patch.object(rt.PATHS, "db_path", str(db_path)),
        mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
        mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
        mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
        mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
    ):
        cfg_path.write_text('{"services": {}, "lot_mapping": {}}', encoding="utf-8")
        links_path.write_text("[]", encoding="utf-8")
        db_state.update_state_fields(good_key="ok")

        # Inject corrupt JSON in kv_state -> strict backup before wipe must fail (return None).
        with db._connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("broken_key", "{not_json", "2026-12-14 00:00:00"),
            )
        assert backups._create_full_backup(reason="before_delete") is None

        # Repair kv_state and corrupt event_inbox -> strict backup must also fail.
        with db._connect(str(db_path)) as conn:
            conn.execute("DELETE FROM kv_state WHERE key = ?", ("broken_key",))
            conn.execute(
                "INSERT INTO event_inbox (event_key, event_type, payload_json, status, attempts, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("ev-corrupt", "new_order", "{bad_payload", "pending", 0, 1),
            )
        assert backups._create_full_backup(reason="before_delete") is None


def test_strict_before_delete_backup_rejects_non_dict_extra_and_payload_json(tmp_path):
    import pytest

    db_path = tmp_path / "autosmm.db"
    cfg_path = tmp_path / "auto_lots.json"
    bak_path = tmp_path / "auto_lots.json.bak"
    links_path = tmp_path / "valid_link.json"
    backups_dir = tmp_path / "backups"

    with (
        mock.patch.object(rt.PATHS, "db_path", str(db_path)),
        mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
        mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
        mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
        mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
    ):
        cfg_path.write_text('{"services": {}, "lot_mapping": {}}', encoding="utf-8")
        links_path.write_text("[]", encoding="utf-8")
        db_state.restore_snapshot(orders=[{"order_id": "ORD-SHAPE", "status": "pending", "summa": 10.0}], state={})

        with db._connect(str(db_path)) as conn:
            conn.execute("UPDATE orders SET extra_json = ? WHERE order_id = ?", ("[]", "ORD-SHAPE"))

        with pytest.raises(ValueError):
            db_state.export_snapshot(str(db_path), strict=True)
        assert backups._create_full_backup(reason="before_delete") is None

        with db._connect(str(db_path)) as conn:
            conn.execute("UPDATE orders SET extra_json = ? WHERE order_id = ?", ("{}", "ORD-SHAPE"))
            conn.execute(
                "INSERT INTO event_inbox (event_key, event_type, payload_json, status, attempts, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("ev-list", "new_order", "[]", "pending", 0, 1),
            )

        with pytest.raises(ValueError):
            db_state.export_snapshot(str(db_path), strict=True)
        assert backups._create_full_backup(reason="before_delete") is None


def test_export_snapshot_reads_consistent_wal_snapshot(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    db_path = tmp_path / "autosmm.db"
    with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
        db_state.restore_snapshot(
            orders=[{"order_id": "SNAP-1", "status": "pending", "summa": 10.0}],
            state={"sync_marker": "before"},
        )

        orig_connect = db_state._connect
        writer_fired = False

        @contextmanager
        def hooked_connect(path=None, *, read_only=False, paths=None):
            with orig_connect(path, read_only=read_only, paths=paths) as conn:
                if read_only:
                    def authorizer(action, arg1, _arg2, _db_name, _trigger):
                        nonlocal writer_fired
                        if not writer_fired and action == sqlite3.SQLITE_READ and arg1 == "kv_state":
                            writer_fired = True
                            wconn = sqlite3.connect(str(db_path), timeout=5.0)
                            try:
                                wconn.execute("BEGIN IMMEDIATE;")
                                wconn.execute(
                                    "UPDATE orders SET status = ? WHERE order_id = ?",
                                    ("completed", "SNAP-1"),
                                )
                                wconn.execute(
                                    "INSERT OR REPLACE INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                                    ("sync_marker", '"after"', "2026-12-15 00:00:00"),
                                )
                                wconn.commit()
                            finally:
                                wconn.close()
                        return sqlite3.SQLITE_OK

                    conn.set_authorizer(authorizer)
                yield conn

        monkeypatch.setattr(db_state, "_connect", hooked_connect)
        snap = db_state.export_snapshot(str(db_path))

        assert writer_fired is True
        assert snap["orders"][0]["status"] == "pending"
        assert snap["state"]["sync_marker"] == "before"


def test_restore_backup_wrapper_rolls_back_files_on_base_exception(tmp_path, monkeypatch):
    import json

    import pytest

    db_path = tmp_path / "autosmm.db"
    cfg_path = tmp_path / "auto_lots.json"
    bak_path = tmp_path / "auto_lots.json.bak"
    links_path = tmp_path / "valid_link.json"
    backups_dir = tmp_path / "backups"

    with (
        mock.patch.object(rt.PATHS, "db_path", str(db_path)),
        mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
        mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
        mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
        mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
    ):
        cfg_path.write_text('{"services": {}, "lot_mapping": {"keep": {"id": 1}}}', encoding="utf-8")
        links_path.write_text('["keep.example"]', encoding="utf-8")
        db_state.restore_snapshot(orders=[{"order_id": "KEEP-INT", "status": "completed", "summa": 5.0}], state={})

        def abort_restore(*_args, **_kwargs):
            raise KeyboardInterrupt("simulated interrupt during DB restore")

        monkeypatch.setattr(db_state, "restore_snapshot", abort_restore)

        new_payload = {
            "autosmm_backup_version": backups.AUTOSMM_BACKUP_VERSION,
            "files": {
                "auto_lots.json": {"services": {}, "lot_mapping": {"new": {"id": 2}}},
                "valid_link.json": ["new.example"],
            },
            "orders": [],
            "state": {},
            "event_inbox": [],
        }

        with pytest.raises(KeyboardInterrupt):
            backups._restore_backup_wrapper(new_payload)

        assert json.loads(cfg_path.read_text(encoding="utf-8"))["lot_mapping"] == {"keep": {"id": 1}}
        assert json.loads(links_path.read_text(encoding="utf-8")) == ["keep.example"]


def test_restore_backup_preserves_local_telemetry_refusal_and_identity_v2_and_v1(tmp_path):
    db_path = tmp_path / "autosmm.db"
    cfg_path = tmp_path / "auto_lots.json"
    bak_path = tmp_path / "auto_lots.json.bak"
    links_path = tmp_path / "valid_link.json"
    backups_dir = tmp_path / "backups"

    with (
        mock.patch.object(rt.PATHS, "db_path", str(db_path)),
        mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
        mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
        mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
        mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
    ):
        storage.update_state_fields(
            telemetry_consent=False,
            telemetry_identity_hash="local0123456789a",
            telemetry_identity_source="account",
            telemetry_guest_used=True,
            custom_flag="before",
        )

        v2_payload = {
            "autosmm_backup_version": backups.AUTOSMM_BACKUP_VERSION,
            "files": {
                "auto_lots.json": {"services": {}, "lot_mapping": {}},
                "valid_link.json": ["t.me"],
            },
            "orders": [],
            "state": {
                "telemetry_consent": True,
                "telemetry_identity_hash": "archive000000001",
                "telemetry_guest_used": False,
                "custom_flag": "from_v2",
            },
            "event_inbox": [],
        }
        ok_v2, _msg_v2 = backups._restore_backup_wrapper(v2_payload)
        assert ok_v2 is True

        state_v2 = storage._load_autosmm_state()
        assert state_v2["telemetry_consent"] is False
        assert state_v2["telemetry_identity_hash"] == "local0123456789a"
        assert state_v2["telemetry_identity_source"] == "account"
        assert state_v2["telemetry_guest_used"] is True
        assert state_v2["custom_flag"] == "from_v2"

        v1_payload = {
            "autosmm_backup_version": 1,
            "files": {
                "auto_lots.json": {"services": {}, "lot_mapping": {}},
                "valid_link.json": ["t.me"],
                "orders_data.json": [],
                "orders_runtime.json": {},
                "auto_smm_orders.json": [],
                "auto_smm_state.json": {
                    "telemetry_consent": True,
                    "telemetry_identity_hash": "archivev10000001",
                    "custom_flag": "from_v1",
                },
            },
        }
        ok_v1, _msg_v1 = backups._restore_backup_wrapper(v1_payload)
        assert ok_v1 is True

        state_v1 = storage._load_autosmm_state()
        assert state_v1["telemetry_consent"] is False
        assert state_v1["telemetry_identity_hash"] == "local0123456789a"
        assert state_v1["telemetry_identity_source"] == "account"
        assert state_v1["telemetry_guest_used"] is True
        assert state_v1["custom_flag"] == "from_v1"


def test_restore_backup_on_clean_install_does_not_import_telemetry_and_export_omits_it(tmp_path):
    db_path = tmp_path / "autosmm.db"
    cfg_path = tmp_path / "auto_lots.json"
    bak_path = tmp_path / "auto_lots.json.bak"
    links_path = tmp_path / "valid_link.json"
    backups_dir = tmp_path / "backups"

    with (
        mock.patch.object(rt.PATHS, "db_path", str(db_path)),
        mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
        mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
        mock.patch.object(rt.PATHS, "valid_links_path", str(links_path)),
        mock.patch.object(rt.PATHS, "backups_dir", str(backups_dir)),
    ):
        storage.update_state_fields(
            telemetry_consent=True,
            telemetry_identity_hash="abcd0123456789ef",
            custom_flag="keep",
        )
        exported = backups._build_full_backup_payload(reason="manual_export")
        assert exported["state"].get("custom_flag") == "keep"
        assert not any(key.startswith("telemetry_") for key in exported["state"])

        storage._save_autosmm_state({})
        clean_payload = {
            "autosmm_backup_version": backups.AUTOSMM_BACKUP_VERSION,
            "files": {
                "auto_lots.json": {"services": {}, "lot_mapping": {}},
                "valid_link.json": ["t.me"],
            },
            "orders": [],
            "state": {
                "telemetry_consent": True,
                "telemetry_identity_hash": "other0123456789a",
                "custom_flag": "imported",
            },
            "event_inbox": [],
        }
        ok, _msg = backups._restore_backup_wrapper(clean_payload)
        assert ok is True

        restored_state = storage._load_autosmm_state()
        assert restored_state["custom_flag"] == "imported"
        assert not any(key.startswith("telemetry_") for key in restored_state)


def test_db_orders_aliases_and_null_clearing_preserve_zero_values(tmp_path):
    from src.storage import db, db_orders

    db_path = str(tmp_path / "autosmm.db")
    db.init_db(db_path)

    inserted = db_orders.upsert_order_dict(
        {
            "order_id_funpay": "ORD-ALIAS-1",
            "twiboost_id": 5511,
            "date_str": "2026-01-02 10:20:30",
            "is_refunded": True,
            "service_number": 0,
            "spent_rub": 0.0,
            "fx_rate_to_rub": 0.0,
            "status_last_error": "temp_err",
            "custom_extra": "keep",
        },
        db_path=db_path,
    )
    assert inserted is not None
    assert inserted["order_id"] == "ORD-ALIAS-1"
    assert inserted["panel_order_id"] == 5511
    assert inserted["id_zakaz"] == 5511
    assert inserted["date"] == "2026-01-02 10:20:30"
    assert inserted["date_str"] == "2026-01-02 10:20:30"
    assert inserted["funpay_status"] == "refunded"
    assert inserted["service_number"] == 0
    assert inserted["spent_rub"] == 0.0
    assert inserted["fx_rate_to_rub"] == 0.0
    assert inserted["custom_extra"] == "keep"

    assert db_orders.update_order_fields(
        "ORD-ALIAS-1",
        db_path=db_path,
        id_zakaz=None,
        date_str="",
        spent_rub=None,
        fx_rate_to_rub=None,
        status_last_error="",
    )
    updated = db_orders.get_order("ORD-ALIAS-1", db_path=db_path)
    assert updated is not None
    assert "panel_order_id" not in updated
    assert updated["id_zakaz"] is None
    assert "date" not in updated
    assert "date_str" not in updated
    assert "spent_rub" not in updated
    assert "fx_rate_to_rub" not in updated
    assert "status_last_error" not in updated
    assert updated["service_number"] == 0
    assert updated["custom_extra"] == "keep"


def test_db_orders_fallback_pair_transitions_and_column_sql_parity(tmp_path):
    from src.storage import db, db_order_mapper, db_orders

    db_path = str(tmp_path / "autosmm.db")
    db.init_db(db_path)

    with db._connect(db_path, read_only=True) as conn:
        schema_cols = tuple(str(row["name"]) for row in conn.execute("PRAGMA table_info(orders)").fetchall())
    assert schema_cols == db_order_mapper._ORDER_COLUMNS

    db_orders.upsert_order_dict(
        {"order_id": "ORD-FB-1", "fallback_used": True, "fallback_reason": "timeout"},
        db_path=db_path,
    )
    row1 = db_orders.get_order("ORD-FB-1", db_path=db_path)
    assert row1 is not None
    assert row1["fallback_used"] is True
    assert row1["fallback_reason"] == "timeout"

    db_orders.update_order_fields(
        "ORD-FB-1",
        db_path=db_path,
        fallback_used=False,
        fallback_reason="manual",
    )
    row2 = db_orders.get_order("ORD-FB-1", db_path=db_path)
    assert row2 is not None
    assert row2["fallback_used"] is False
    assert row2["fallback_reason"] == "manual"

    db_orders.update_order_fields(
        "ORD-FB-1",
        db_path=db_path,
        fallback_used=None,
        fallback_reason="",
    )
    row3 = db_orders.get_order("ORD-FB-1", db_path=db_path)
    assert row3 is not None
    assert "fallback_used" not in row3
    assert "fallback_reason" not in row3
