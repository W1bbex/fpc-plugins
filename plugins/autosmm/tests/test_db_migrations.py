import multiprocessing
import sqlite3
from contextlib import ExitStack, closing
from unittest.mock import patch

import pytest
from src.storage import db

FIRST_ALTER = "ALTER TABLE orders ADD COLUMN spent_rub"


@pytest.fixture
def legacy_db(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta VALUES ('schema_version', '1');
            CREATE TABLE orders (order_id TEXT PRIMARY KEY, spent REAL NOT NULL);
            INSERT INTO orders VALUES ('legacy-order', 1.5);
            """
        )
    return path


def _initialize_db(path):
    db.init_db(str(path))


def _initialize_with_trace(path, trace):
    connect = sqlite3.connect

    def connect_with_trace(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(trace)
        return conn

    with patch.object(sqlite3, "connect", connect_with_trace):
        _initialize_db(path)


def _migrate_in_process(path, ready, release):
    def trace(sql):
        if release is not None:
            if sql.startswith(FIRST_ALTER):
                ready.set()
                release.wait(25)
        elif sql.startswith(("BEGIN IMMEDIATE", FIRST_ALTER)):
            # The contender either waits for the writer lock or reaches the same DDL.
            ready.set()

    _initialize_with_trace(path, trace)


def _enable_wal_in_process(path, gate):
    waited = False
    synchronized = False

    def trace(sql):
        nonlocal waited, synchronized
        if not waited and sql.startswith("PRAGMA journal_mode=WAL"):
            waited = True
            gate.wait(15)
            synchronized = True

    _initialize_with_trace(path, trace)
    assert synchronized, "Both processes must attempt to switch the journal mode together"


def _stop_process(process):
    if process.is_alive():
        process.kill()
    process.join(5)
    process.close()


def _start_process(stack, context, target, *args):
    process = context.Process(target=target, args=args)
    process.start()
    stack.callback(_stop_process, process)
    return process


def _assert_processes_succeeded(*processes):
    for process in processes:
        process.join(15)
    assert [process.exitcode for process in processes] == [0] * len(processes)


def _assert_migrated(path):
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT order_id, spent, spent_rub, fx_rate_to_rub FROM orders"
        ).fetchone() == ("legacy-order", 1.5, None, None)
        assert conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone() == (
            db.SCHEMA_VERSION,
        )


def test_concurrent_processes_upgrade_the_same_legacy_db(legacy_db):
    context = multiprocessing.get_context("spawn")
    first_ready, second_ready, release = (context.Event() for _ in range(3))
    with ExitStack() as stack:
        first = _start_process(stack, context, _migrate_in_process, legacy_db, first_ready, release)
        assert first_ready.wait(15), "First process did not reach the pending schema change"
        second = _start_process(stack, context, _migrate_in_process, legacy_db, second_ready, None)
        assert second_ready.wait(15), "Second process did not attempt the migration"
        release.set()
        _assert_processes_succeeded(first, second)

    _assert_migrated(legacy_db)


@pytest.mark.parametrize("existing", [False, True], ids=["new", "legacy"])
def test_concurrent_processes_enable_wal_during_initialization(tmp_path, legacy_db, existing):
    path = legacy_db if existing else tmp_path / "new.sqlite3"
    if existing:
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)

    context = multiprocessing.get_context("spawn")
    gate = context.Barrier(2)
    with ExitStack() as stack:
        first = _start_process(stack, context, _enable_wal_in_process, path, gate)
        second = _start_process(stack, context, _enable_wal_in_process, path, gate)
        _assert_processes_succeeded(first, second)

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
        assert "spent_rub" in columns
    if existing:
        _assert_migrated(path)


def test_failed_migration_rolls_back_schema_and_can_retry(legacy_db, monkeypatch):
    connect = sqlite3.connect
    alters = []

    def authorize(action, database, table, *_):
        if action == sqlite3.SQLITE_ALTER_TABLE:
            alters.append((database, table))
            if len(alters) == 2:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect_with_authorizer(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_authorizer(authorize)
        return conn

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite3, "connect", connect_with_authorizer)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _initialize_db(legacy_db)

    assert alters == [("main", "orders"), ("main", "orders")]
    with closing(connect(legacy_db)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
        assert columns.isdisjoint({"spent_rub", "fx_rate_to_rub"})
        assert conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone() == ("1",)
        assert conn.execute("SELECT order_id, spent FROM orders").fetchone() == ("legacy-order", 1.5)

    _initialize_db(legacy_db)
    _assert_migrated(legacy_db)


def test_legacy_json_migration_aborts_without_archiving_unreadable_files(tmp_path) -> None:
    from src.storage import db, db_state, migrations

    db_path = tmp_path / "autosmm.db"
    orders_file = tmp_path / "orders_data.json"
    orders_file.write_text("{broken json", encoding="utf-8")
    db.init_db(str(db_path))

    migrated = migrations.migrate_legacy_json_to_sqlite(
        db_path=str(db_path),
        orders_data_path=str(orders_file),
        orders_runtime_path=str(tmp_path / "missing_rt.json"),
        orders_log_path=str(tmp_path / "missing_log.json"),
        state_path=str(tmp_path / "missing_state.json"),
    )
    assert migrated is False
    assert orders_file.is_file()
    assert list(tmp_path.glob("orders_data.json.migrated*")) == []
    assert "legacy_json_migrated_at" not in db_state.load_state(db_path=str(db_path))


def test_load_valid_links_does_not_mark_migrated_on_read_error(tmp_path) -> None:
    from unittest import mock

    from src.storage import db, valid_links

    db_path = tmp_path / "autosmm.db"
    links_file = tmp_path / "valid_link.json"
    links_file.write_text('["t.me"]', encoding="utf-8")
    db.init_db(str(db_path))

    with mock.patch.object(valid_links, "load_json_with_status", return_value=([], False)):
        loaded = valid_links.load_valid_links(valid_links_path=str(links_file), db_path=str(db_path))
    assert loaded == []
    assert not valid_links._valid_links_defaults_migrated(db_path=str(db_path))
