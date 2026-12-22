import json
import sqlite3
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.storage import (
    backup_validation,
    backups,
    db,
    db_orders,
    db_state,
    maintenance,
    migrations,
    storage,
)


def test_restore_preserves_default_domains_on_a_new_instance():
    snapshot = backups._build_full_backup_payload("manual_export")
    assert not Path(rt.PATHS.valid_links_path).exists()
    before = storage.load_valid_links()
    assert "t.me" in before

    ok, detail = backups.restore_backup_wrapper(snapshot)

    assert ok, detail
    assert storage.load_valid_links() == before


def test_restore_preserves_original_bytes_of_corrupt_json():
    import base64

    links = Path(rt.PATHS.valid_links_path)
    links.parent.mkdir(parents=True, exist_ok=True)
    links.write_text('["t.me"]', encoding="utf-8")
    snapshot = backups._build_full_backup_payload("manual_export")
    links.write_bytes(b"{broken")

    ok, detail = backups.restore_backup_wrapper(snapshot)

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
    ok, msg = backups.restore_backup_wrapper(backup_payload)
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
    migrations.migrate_autosmm_files_from_legacy_if_needed()
    assert "lot_1" in storage.load_config()["lot_mapping"]

    # 2. Simulate an unarchived legacy cache file left around too, then wipe everything.
    legacy_cfg.write_text('{"lot_mapping": {"lot_1": {"name": "Leftover"}}, "services": {}}', encoding="utf-8")
    _removed, failed = maintenance.wipe_all_autosmm_data()
    assert failed == []

    # 3. Restart migration MUST NOT bring back old lots or valid links.
    migrations.migrate_autosmm_files_from_legacy_if_needed()
    assert not Path(rt.PATHS.config_path).exists()
    assert storage.load_config()["lot_mapping"] == {}
    assert "old-site.example" not in storage.load_valid_links()
    assert "legacy-cache.example" not in storage.load_valid_links()


def test_backup_rejects_duplicate_normalized_order_ids_without_overwriting(tmp_path):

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
        ok, msg = backup_validation.validate_backup_wrapper(dup_payload)
        assert not ok
        assert "FP-DUP" in msg
        restored, _ = backups.restore_backup_wrapper(dup_payload)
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
        with db.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("broken_key", "{not_json", "2026-12-14 00:00:00"),
            )
        assert backups.create_full_backup(reason="before_delete") is None

        # Repair kv_state and corrupt event_inbox -> strict backup must also fail.
        with db.connect(str(db_path)) as conn:
            conn.execute("DELETE FROM kv_state WHERE key = ?", ("broken_key",))
            conn.execute(
                "INSERT INTO event_inbox (event_key, event_type, payload_json, status, attempts, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("ev-corrupt", "new_order", "{bad_payload", "pending", 0, 1),
            )
        assert backups.create_full_backup(reason="before_delete") is None


def test_strict_before_delete_backup_rejects_non_dict_extra_and_payload_json(tmp_path):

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

        with db.connect(str(db_path)) as conn:
            conn.execute("UPDATE orders SET extra_json = ? WHERE order_id = ?", ("[]", "ORD-SHAPE"))

        with pytest.raises(ValueError):
            db_state.export_snapshot(str(db_path), strict=True)
        assert backups.create_full_backup(reason="before_delete") is None

        with db.connect(str(db_path)) as conn:
            conn.execute("UPDATE orders SET extra_json = ? WHERE order_id = ?", ("{}", "ORD-SHAPE"))
            conn.execute(
                "INSERT INTO event_inbox (event_key, event_type, payload_json, status, attempts, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("ev-list", "new_order", "[]", "pending", 0, 1),
            )

        with pytest.raises(ValueError):
            db_state.export_snapshot(str(db_path), strict=True)
        assert backups.create_full_backup(reason="before_delete") is None


def test_export_snapshot_reads_consistent_wal_snapshot(tmp_path, monkeypatch):
    from contextlib import contextmanager

    db_path = tmp_path / "autosmm.db"
    with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
        db_state.restore_snapshot(
            orders=[{"order_id": "SNAP-1", "status": "pending", "summa": 10.0}],
            state={"sync_marker": "before"},
        )

        orig_connect = db_state.connect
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

        monkeypatch.setattr(db_state, "connect", hooked_connect)
        snap = db_state.export_snapshot(str(db_path))

        assert writer_fired is True
        assert snap["orders"][0]["status"] == "pending"
        assert snap["state"]["sync_marker"] == "before"


def test_restore_backup_wrapper_rolls_back_files_on_base_exception(tmp_path, monkeypatch):
    import json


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
            backups.restore_backup_wrapper(new_payload)

        assert json.loads(cfg_path.read_text(encoding="utf-8"))["lot_mapping"] == {"keep": {"id": 1}}
        assert json.loads(links_path.read_text(encoding="utf-8")) == ["keep.example"]


def test_wipe_advances_restore_epoch_and_prune_and_archive_edge_cases(tmp_path, monkeypatch):
    import dataclasses

    from src.storage import maintenance, migrations

    orig_epoch = rt.STATE.order_seq.restore_epoch
    rt.STATE.order_seq.seeded_db = str(tmp_path / "old.db")
    target_paths = dataclasses.replace(
        rt.PATHS,
        base_storage_dir=tmp_path,
        db_path=str(tmp_path / "autosmm.db"),
        config_path=str(tmp_path / "auto_lots.json"),
        config_bak_path=str(tmp_path / "auto_lots.json.bak"),
        valid_links_path=str(tmp_path / "valid_link.json"),
        orders_path=str(tmp_path / "auto_smm_orders.json"),
        orders_data_path=str(tmp_path / "orders_data.json"),
        orders_runtime_path=str(tmp_path / "orders_runtime.json"),
        autosmm_state_path=str(tmp_path / "auto_smm_state.json"),
        legacy_config_path=str(tmp_path / "legacy_cfg.json"),
        legacy_valid_links_path=str(tmp_path / "legacy_links.json"),
        legacy_orders_path=str(tmp_path / "legacy_orders.json"),
        legacy_orders_data_path=str(tmp_path / "legacy_data.json"),
        legacy_orders_runtime_path=str(tmp_path / "legacy_rt.json"),
        legacy_autosmm_state_path=str(tmp_path / "legacy_state.json"),
    )
    maintenance.wipe_all_autosmm_data(paths=target_paths)
    assert rt.STATE.order_seq.restore_epoch > orig_epoch
    assert rt.STATE.order_seq.seeded_db is None
    assert rt.STATE.status_restore_epoch == rt.STATE.order_seq.restore_epoch

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    b1 = backups_dir / "autosmm_backup_v1_1.json"
    b2 = backups_dir / "autosmm_backup_v1_2.json"
    b1.write_text("{}", encoding="utf-8")
    b2.write_text("{}", encoding="utf-8")
    orig_getmtime = backups.os.path.getmtime

    def _vanishing_getmtime(path):
        if Path(path) == b1:
            raise FileNotFoundError(path)
        return orig_getmtime(path)

    with mock.patch.object(backups.os.path, "getmtime", side_effect=_vanishing_getmtime):
        backups._prune_old_backups(str(backups_dir), max_keep=1)
    assert b2.exists()

    src_file = tmp_path / "orders_data.json"
    src_file.write_text("[]", encoding="utf-8")
    first_bak = tmp_path / "orders_data.json.migrated.bak"
    first_bak.write_text("old", encoding="utf-8")
    migrations._archive_migrated_file(str(src_file))
    archived = [p.name for p in tmp_path.glob("orders_data.json.migrated.*.bak")]
    assert len(archived) == 1
    parts = archived[0].split(".")
    assert len(parts[-2]) == 6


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
        ok_v2, _msg_v2 = backups.restore_backup_wrapper(v2_payload)
        assert ok_v2 is True

        state_v2 = storage.load_autosmm_state()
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
        ok_v1, _msg_v1 = backups.restore_backup_wrapper(v1_payload)
        assert ok_v1 is True

        state_v1 = storage.load_autosmm_state()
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

        storage.save_autosmm_state({})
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
        ok, _msg = backups.restore_backup_wrapper(clean_payload)
        assert ok is True

        restored_state = storage.load_autosmm_state()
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

    with db.connect(db_path, read_only=True) as conn:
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


def test_restore_backup_runs_emergency_backup_outside_outer_locks(tmp_path, monkeypatch):
    from src.storage import backups, config_storage, storage

    db_path = str(tmp_path / "autosmm.db")
    cfg_path = str(tmp_path / "auto_lots.json")
    bak_path = str(tmp_path / "auto_lots.json.bak")
    valid_links = str(tmp_path / "valid_link.json")
    backups_dir = str(tmp_path / "backups")

    monkeypatch.setattr(rt.PATHS, "db_path", db_path)
    monkeypatch.setattr(rt.PATHS, "config_path", cfg_path)
    monkeypatch.setattr(rt.PATHS, "config_bak_path", bak_path)
    monkeypatch.setattr(rt.PATHS, "valid_links_path", valid_links)
    monkeypatch.setattr(rt.PATHS, "backups_dir", backups_dir)

    config_storage.save_config({"services": {"1": {"name": "Old"}}, "lot_mapping": {}})
    storage.save_orders_data([])
    exported = backups._build_full_backup_payload(reason="manual_export")

    lock_held_during_emergency: list[bool] = []
    orig_create = backups.create_full_backup

    def spy_create(*args, **kwargs):
        # Verify none of the global locks are held when starting the emergency backup write.
        cfg_free = config_storage.CONFIG_LOCK.acquire(blocking=False)
        if cfg_free:
            config_storage.CONFIG_LOCK.release()
        lock_held_during_emergency.append(not cfg_free)
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(backups, "create_full_backup", spy_create)
    ok, _msg = backups.restore_backup_wrapper(exported)
    assert ok is True
    assert lock_held_during_emergency == [False]

    orders_lock_entered = False
    orig_orders_enter = storage.ORDERS_LOCK.__enter__

    def spy_orders_enter():
        nonlocal orders_lock_entered
        orders_lock_entered = True
        return orig_orders_enter()

    monkeypatch.setattr(storage.ORDERS_LOCK, "__enter__", spy_orders_enter)
    renamed_ok, _ = storage.rename_panel_service(1, 1, "Renamed Only")
    assert renamed_ok is True
    assert orders_lock_entered is False


def test_maintenance_and_valid_links_edge_paths(tmp_path, monkeypatch):
    from src.storage import db, maintenance, valid_links

    db_path = str(tmp_path / "links.db")
    db.init_db(db_path)
    links_path = tmp_path / "valid_link.json"
    monkeypatch.setattr(rt.PATHS, "db_path", db_path)
    monkeypatch.setattr(rt.PATHS, "valid_links_path", str(links_path))

    # Missing log export raises FileNotFoundError; existing log snapshots cleanly
    with pytest.raises(FileNotFoundError):
        maintenance.read_log_export_bytes(log_path=str(tmp_path / "missing.log"))
    log_file = tmp_path / "auto_smm.log"
    log_file.write_bytes(b"hello log\n")
    fname, content, size_kb = maintenance.read_log_export_bytes(log_path=str(log_file))
    assert fname == "auto_smm.log" and content == b"hello log\n" and size_kb >= 0.0

    # Wipe handles OSError gracefully and reports failed path
    monkeypatch.setattr(maintenance.os, "remove", lambda _p: (_ for _ in ()).throw(PermissionError("locked")))
    _removed, failed = maintenance.wipe_all_autosmm_data()
    assert str(db_path) in failed

    # valid_links: normalize string, empty/legacy detection, reset to defaults
    assert valid_links._normalize_valid_links_list("https://t.me/channel", include_defaults=True)
    assert valid_links._looks_like_legacy_default_whitelist([]) is False
    loaded = valid_links.load_valid_links()
    assert isinstance(loaded, list) and loaded
    links_path.write_text('"not-a-list"', encoding="utf-8")
    assert isinstance(valid_links.load_valid_links(), list)
    monkeypatch.setattr(valid_links, "save_valid_links", lambda *_a, **_kw: False)
    assert valid_links.reset_valid_links_to_defaults() == []
