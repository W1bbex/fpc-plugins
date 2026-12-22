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
from src.models import BuyerFlowState, FunPayStatus, OrderRecord
from src.storage import (
    backup_validation,
    backups,
    config_storage,
    db,
    db_orders,
    db_state,
    migrations,
    storage,
)


class RuntimeStorageTests:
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
                    assert "services" in recovered
                    assert recovered["lot_mapping"]["lot_1"]["service_id"] == 7
                    assert bak_path.exists()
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
            assert migrated

            fp42 = db_orders.get_order("FP-42", db_path=str(db_path))
            assert fp42 is not None
            assert fp42["funpay_status"] == FunPayStatus.REFUNDED.value
            assert "is_refunded" not in fp42
            assert fp42["refund_source"] == "legacy"
            assert fp42["panel_status"] == "completed"
            assert fp42["panel_order_id"] == 777
            assert fp42["service_name"] == "Followers"
            assert fp42["completed_notification_sent"]

            log_only = db_orders.get_order("FP-LOG-ONLY", db_path=str(db_path))
            assert log_only is not None
            assert log_only["status"] == "unknown"
            assert log_only["summa"] == 50.0

            state = db_state.load_state(db_path=str(db_path))
            assert state["telemetry_consent"]
            assert "legacy_json_migrated_at" in state

            assert not data_path.exists()
            assert (base / "orders_data.json.migrated.bak").exists()
            assert not migrations.migrate_legacy_json_to_sqlite(
                    db_path=str(db_path),
                    orders_data_path=str(data_path),
                    orders_runtime_path=str(runtime_path),
                    orders_log_path=str(log_path),
                    state_path=str(state_path),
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
                assert len(orders) == 1
                assert orders[0]["id_zakaz"] == 42
                assert orders[0]["panel_order_id"] == 42

                assert not storage.update_order_fields("missing-id", status="completed")
                updated = storage.update_order_fields(
                    "order-1",
                    funpay_status="closed",
                    panel_status="completed",
                    buyer_flow_state=BuyerFlowState.COMPLETED.value,
                    status_last_error="transient",
                )
                assert updated

                fetched = storage.get_order_data("order-1")
                assert fetched["funpay_status"] == "closed"
                assert fetched["panel_status"] == "completed"
                assert fetched["status_last_error"] == "transient"

                storage.update_order_fields("order-1", status_last_error="")
                cleared = storage.get_order_data("order-1")
                assert "status_last_error" not in cleared

                record = OrderRecord.from_dict(cleared)
                assert record.order_id == "order-1"
                assert record.panel_order_id == 42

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
                            assert ok
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=15)

                assert errors == []
                saved_orders = storage.load_orders_data()
                assert len(saved_orders) == 24
                by_id = {item["order_id"]: item for item in saved_orders}
                assert len(by_id) == 24
                for item in by_id.values():
                    assert item["funpay_status"] == "closed"
                    assert item["panel_status"] == "completed"

    def test_delete_orders_preserves_kv_state(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.update_state_fields(telemetry_consent=True, custom_flag="keep")
                storage.upsert_order_data(1, "FP-1", 101, "pending", 10.0, "https://t.me/a", 10, 1)
                deleted = storage.delete_orders_data()
                assert deleted == 1
                assert storage.load_orders_data() == []
                assert storage.load_autosmm_state()["telemetry_consent"]
                assert storage.load_autosmm_state()["custom_flag"] == "keep"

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
                    assert v2_payload["autosmm_backup_version"] == 2
                    assert backup_validation.validate_backup_wrapper(v2_payload)[0]
                    assert v2_payload["state"].get("custom_flag") == "v2_val"
                    assert "telemetry_consent" not in v2_payload["state"]

                    storage.delete_orders_data()
                    storage.save_autosmm_state({})
                    ok_v2, _msg_v2 = backups.restore_backup_wrapper(v2_payload)
                    assert ok_v2
                    assert storage.get_order_data("FP-V2")["id_zakaz"] == 301
                    state_after_v2 = storage.load_autosmm_state()
                    assert state_after_v2.get("custom_flag") == "v2_val"
                    assert "telemetry_consent" not in state_after_v2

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
                    ok_v1, _msg_v1 = backups.restore_backup_wrapper(v1_payload)
                    assert ok_v1
                    restored_v1 = storage.get_order_data("FP-V1")
                    assert restored_v1 is not None
                    assert restored_v1["funpay_status"] == "refunded"
                    assert restored_v1["refund_source"] == "v1_backup"
                    state_after_v1 = storage.load_autosmm_state()
                    assert state_after_v1.get("custom_flag") == "v1_val"
                    assert "telemetry_consent" not in state_after_v1
            finally:
                rt.STATE.config.clear()
                rt.STATE.config.update(orig_config)
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(orig_lot_mapping)

    def test_safe_write_json_concurrent_writes_and_error_status(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            target = base / "state.json"
            assert config_storage.safe_write_json(str(target), {"ok": True})

            errors = []
            barrier = threading.Barrier(6)

            def writer(idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    for step in range(5):
                        ok = config_storage.safe_write_json(str(target), {"writer": idx, "step": step})
                        assert ok
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)

            assert errors == []
            parsed = json.loads(target.read_text(encoding="utf-8"))
            assert "writer" in parsed
            assert list(base.glob("*.tmp")) == []

            assert not config_storage.safe_write_json(str(target), {"bad": object()})
            assert json.loads(target.read_text(encoding="utf-8")) == parsed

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
                assert "spent_rub" in cols
                assert "fx_rate_to_rub" in cols
                assert schema_ver_row[0] == db.SCHEMA_VERSION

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
                assert len(entries) == 1
                assert entries[0]["spent_rub"] == pytest.approx(90.0, abs=1e-7)
                assert entries[0]["fx_rate_to_rub"] == pytest.approx(90.0, abs=1e-7)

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
                        ok, msg = backups.restore_backup_wrapper(bad_payload)

                    assert not ok
                    assert "Не удалось восстановить бэкап" in msg
                    assert json.loads(cfg_path.read_text(encoding="utf-8"))["marker"] == "old_cfg"
                    assert json.loads(links_path.read_text(encoding="utf-8")) == ["t.me"]
                    assert storage.get_order_data("FP-OLD") is not None
                    assert storage.get_order_data("FP-NEW") is None
            finally:
                rt.STATE.config.clear()
                rt.STATE.config.update(orig_config)
                rt.STATE.lot_mapping.clear()
                rt.STATE.lot_mapping.update(orig_lot_mapping)


    def test_sort_service_items_orders_numeric_and_non_numeric_keys(self):
        from src.storage import storage

        ordered = storage.sort_service_items({"10": {"name": "Ten"}, "2": {"name": "Two"}, "alpha": {"name": "Alpha"}})
        assert [k for k, _ in ordered] == ["2", "10", "alpha"]

    def test_partial_order_field_monotonicity_twiboost_clear_and_fallback_merge(self):
        from src.storage import db_order_mapper

        refunded_order = {"funpay_status": "refunded", "panel_order_id": 10, "id_zakaz": 10, "twiboost_id": 10}
        db_order_mapper.apply_partial_order_field(refunded_order, "funpay_status", "open")
        assert refunded_order["funpay_status"] == "refunded"
        db_order_mapper.apply_partial_order_field(refunded_order, "funpay_status", None)
        assert refunded_order["funpay_status"] == "refunded"
        db_order_mapper.apply_partial_order_field(refunded_order, "panel_order_id", None)
        assert "panel_order_id" not in refunded_order
        assert "id_zakaz" not in refunded_order
        assert "twiboost_id" not in refunded_order

        partial_order = {"funpay_status": "partially_refunded"}
        db_order_mapper.apply_partial_order_field(partial_order, "funpay_status", "closed")
        assert partial_order["funpay_status"] == "partially_refunded"
        db_order_mapper.apply_partial_order_field(partial_order, "funpay_status", "refunded")
        assert partial_order["funpay_status"] == "refunded"

        fb_order = {"fallback_used": True, "fallback_reason": "insufficient_funds"}
        db_order_mapper.apply_partial_order_fields(fb_order, {"fallback_used": True})
        assert fb_order["fallback_used"] is True
        assert fb_order["fallback_reason"] == "insufficient_funds"
        db_order_mapper.apply_partial_order_fields(fb_order, {"fallback_reason": "panel_timeout"})
        assert fb_order["fallback_used"] is True
        assert fb_order["fallback_reason"] == "panel_timeout"

    def test_list_orders_for_buyer_filters_and_orders_newest_first(self, tmp_path):
        db_path = str(tmp_path / "buyer_orders.db")
        db.init_db(db_path)
        db_orders.upsert_order(100, "FP-B1", 1, "pending", 10.0, "", 1, 1, buyer_id="buyer_1", created_at=10, db_path=db_path)
        db_orders.upsert_order(200, "FP-B2", 2, "pending", 10.0, "", 1, 1, buyer_id="buyer_2", created_at=20, db_path=db_path)
        db_orders.upsert_order(300, "FP-B3", 3, "pending", 10.0, "", 1, 1, buyer_id="buyer_1", created_at=30, db_path=db_path)

        matched = storage.list_orders_for_buyer("buyer_1", 200, db_path=db_path)
        assert [row["order_id"] for row in matched] == ["FP-B3", "FP-B2", "FP-B1"]
        assert storage.list_orders_for_buyer(None, None, db_path=db_path) == []

    def test_db_connect_rollback_error_does_not_mask_original_exception(self, tmp_path):
        db_path = str(tmp_path / "rollback_mask.db")
        db.init_db(db_path)
        orig_connect = sqlite3.connect

        class _FailingRollbackConn:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def rollback(self):
                raise sqlite3.OperationalError("rollback boom")

        with (
            mock.patch.object(db.sqlite3, "connect", side_effect=lambda *a, **kw: _FailingRollbackConn(orig_connect(*a, **kw))),
            pytest.raises(RuntimeError, match="original boom"),
        ):
            with db.connect(db_path):
                raise RuntimeError("original boom")
