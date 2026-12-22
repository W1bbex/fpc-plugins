"""Behavioral edge tests for batch order status polling and missed-sale reconciliation."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from src import runtime as rt  # noqa: E402
from src.core import event_reconciliation as er  # noqa: E402
from src.core import order_polling as op  # noqa: E402


class TestOrderPollingEdges:
    def test_batch_retry_on_transport_error_and_single_fallback(self):
        state = rt.AppState(running=True)
        chunk = [{"order_id": "FP-1", "id_zakaz": 101}, {"order_id": "FP-2", "id_zakaz": 102}]
        calls: list[list[int]] = []
        singles: list[str] = []

        # Retry succeeds on second attempt
        def _fetch_flaky(_srv: int, oids: list[int]):
            calls.append(list(oids))
            if len(calls) == 1:
                return {"ok": False, "error": "timeout", "detail": "first fail"}
            return {"ok": True, "entries": {"101": {"status": "Completed"}}}

        res = op._fetch_batch_chunk_with_retry(
            SimpleNamespace(),
            1,
            chunk,
            [101, 102],
            state,
            next_seq_epoch_fn=lambda: (len(calls) + 1, 1),
            fetch_batch_fn=_fetch_flaky,
            sync_single_fn=lambda _c, rec, **_kw: singles.append(rec["order_id"]),
        )
        assert res is not None and res[0]["ok"] is True
        assert singles == []

        # Retry also fails -> falls back to single status
        res2 = op._fetch_batch_chunk_with_retry(
            SimpleNamespace(),
            1,
            chunk,
            [101, 102],
            state,
            next_seq_epoch_fn=lambda: (10, 1),
            fetch_batch_fn=lambda _s, _o: {"ok": False, "error": "timeout", "detail": "still down"},
            sync_single_fn=lambda _c, rec, **_kw: singles.append(rec["order_id"]),
        )
        assert res2 is None
        assert singles == ["FP-1", "FP-2"]

        # Non-transport error skips retry and falls back immediately
        singles.clear()
        fetch_calls = []
        res3 = op._fetch_batch_chunk_with_retry(
            SimpleNamespace(),
            1,
            chunk,
            [101, 102],
            state,
            next_seq_epoch_fn=lambda: (11, 1),
            fetch_batch_fn=lambda _s, oids: fetch_calls.append(oids) or {"ok": False, "error": "unsupported_action", "detail": "no"},
            sync_single_fn=lambda _c, rec, **_kw: singles.append(rec["order_id"]),
        )
        assert res3 is None
        assert len(fetch_calls) == 1
        assert singles == ["FP-1", "FP-2"]

        # Batch chunk with unknown panel_uid skipped cleanly
        marked: list[str] = []
        filtered = op._filter_group_for_panel_uid(
            chunk,
            {},
            1,
            is_mismatched_fn=lambda rec, _cfg, _s: (rec["order_id"] == "FP-1", "old", "new"),
            mark_unknown_fn=lambda rec, *_a, **_kw: marked.append(rec["order_id"]),
        )
        assert [r["order_id"] for r in filtered] == ["FP-2"]
        assert marked == ["FP-1"]

    def test_apply_batch_chunk_entries_handles_missing_and_entry_error(self):
        state = rt.AppState(running=True)
        chunk = [
            {"order_id": "FP-MISS", "id_zakaz": 101},
            {"order_id": "FP-ERR", "id_zakaz": 102},
            {"order_id": "FP-NOID", "id_zakaz": None},
        ]
        singles, errors, applied = [], [], []
        op._apply_batch_chunk_entries(
            SimpleNamespace(),
            1,
            chunk,
            {"102": {"error": "Incorrect order ID"}},
            5,
            1,
            state,
            sync_single_fn=lambda _c, rec, **_kw: singles.append(rec["order_id"]),
            apply_status_fn=lambda _c, rec, *_a, **_kw: applied.append(rec["order_id"]),
            handle_error_fn=lambda _c, rec, *_a, **_kw: errors.append(rec["order_id"]),
        )
        assert singles == ["FP-MISS"]
        assert errors == ["FP-ERR"]
        assert applied == []

    def test_check_pending_orders_batch_handles_load_error_and_empty(self):
        op.check_pending_orders_batch(
            SimpleNamespace(),
            load_orders_fn=lambda: (_ for _ in ()).throw(sqlite3.OperationalError("locked")),
            is_mismatched_fn=lambda *_a, **_kw: (False, "", ""),
            mark_unknown_fn=lambda *_a, **_kw: None,
            next_seq_epoch_fn=lambda: (1, 1),
            fetch_batch_fn=lambda *_a: {"ok": True},
            sync_single_fn=lambda *_a, **_kw: None,
            apply_status_fn=lambda *_a, **_kw: None,
            handle_error_fn=lambda *_a, **_kw: None,
        )
        op.check_pending_orders_batch(
            SimpleNamespace(),
            load_orders_fn=list,
            is_mismatched_fn=lambda *_a, **_kw: (False, "", ""),
            mark_unknown_fn=lambda *_a, **_kw: None,
            next_seq_epoch_fn=lambda: (1, 1),
            fetch_batch_fn=lambda *_a: {"ok": True},
            sync_single_fn=lambda *_a, **_kw: None,
            apply_status_fn=lambda *_a, **_kw: None,
            handle_error_fn=lambda *_a, **_kw: None,
        )

        # End-to-end single-chunk batch poll applies completed status entry
        applied: list[str] = []
        op.check_pending_orders_batch(
            SimpleNamespace(),
            app_state=rt.AppState(running=True),
            load_orders_fn=lambda: [{"order_id": "FP-OK", "id_zakaz": 55, "status": "pending", "service_number": 1}],
            config_loader=lambda: {"services": {"1": {"panel_uid": "u1"}}},
            is_mismatched_fn=lambda *_a, **_kw: (False, "", ""),
            mark_unknown_fn=lambda *_a, **_kw: None,
            next_seq_epoch_fn=lambda: (1, 1),
            fetch_batch_fn=lambda _s, oids: {"ok": True, "entries": {str(oids[0]): {"status": "Completed"}}},
            sync_single_fn=lambda *_a, **_kw: None,
            apply_status_fn=lambda _c, rec, *_a, **_kw: applied.append(rec["order_id"]),
            handle_error_fn=lambda *_a, **_kw: None,
        )
        assert applied == ["FP-OK"]

        # stop_event set mid-poll exits cleanly without fetching
        stopped = rt.AppState(running=True)
        stopped.stop_event.set()
        called_fetch: list = []
        op.check_pending_orders_batch(
            SimpleNamespace(),
            app_state=stopped,
            load_orders_fn=lambda: [{"order_id": "FP-STOP", "id_zakaz": 56, "status": "pending", "service_number": 1}],
            config_loader=dict,
            is_mismatched_fn=lambda *_a, **_kw: (False, "", ""),
            mark_unknown_fn=lambda *_a, **_kw: None,
            next_seq_epoch_fn=lambda: (1, 1),
            fetch_batch_fn=lambda *_a: called_fetch.append(1) or {"ok": True},
            sync_single_fn=lambda *_a, **_kw: None,
            apply_status_fn=lambda *_a, **_kw: None,
            handle_error_fn=lambda *_a, **_kw: None,
        )
        assert called_fetch == []


class TestEventReconciliationEdges:
    def test_fetch_sales_page_handles_type_error_list_invalid_and_exception(self):
        assert er._fetch_sales_page(lambda: [1, 2], None) == (True, None, [1, 2])
        assert er._fetch_sales_page(lambda: "invalid", None) == (False, None, ())
        assert er._fetch_sales_page(lambda **_kw: (_ for _ in ()).throw(RuntimeError("net")), None) == (False, None, ())

    def test_non_autosmm_cache_eviction_and_generation_guard(self):
        state = rt.AppState(running=True)
        state.lot_mapping_generation = 2
        # Stale generation ignored
        er._remember_non_autosmm(state, "OLD", expected_generation=1)
        assert "OLD" not in state.checked_non_autosmm_order_ids

        # Evicts oldest entry when full
        with mock.patch.object(er, "_NON_AUTOSMM_CACHE_MAX", 2):
            er._remember_non_autosmm(state, "A", expected_generation=2)
            er._remember_non_autosmm(state, "B", expected_generation=2)
            er._remember_non_autosmm(state, "C", expected_generation=2)
        assert list(state.checked_non_autosmm_order_ids.keys()) == ["B", "C"]

    def test_enqueue_and_handle_sale_records_failure_and_ignores_missing_account(self):
        assert er.reconcile_missed_funpay_orders(
            SimpleNamespace(account=None),
            map_status_fn=lambda _s: "open",
            resolve_lot=lambda _d, _a: {"ok": True},
            handle_new_order=lambda _c, _e: None,
        ) == 0

        recorded = []
        with mock.patch.object(er.db_inbox, "enqueue_inbox_event", side_effect=sqlite3.OperationalError("locked")):
            with mock.patch.object(er.db_inbox, "mark_inbox_event_done"):
                ok = er._enqueue_and_handle_sale(
                    SimpleNamespace(),
                    SimpleNamespace(id="FP-FAIL"),
                    "FP-FAIL",
                    handle_new_order=lambda _c, _e: (_ for _ in ()).throw(RuntimeError("handler fail")),
                    failure_fn=lambda k, err: recorded.append((k, err)) or "retry",
                )
        assert ok is False
        assert recorded == []  # inbox_key cleared when enqueue failed

        with (
            mock.patch.object(er.db_inbox, "enqueue_inbox_event", return_value=True),
            mock.patch.object(er.db_inbox, "claim_inbox_event", return_value="tok-1"),
            mock.patch.object(er.db_inbox, "release_inbox_event_claim") as release_mock,
            mock.patch.object(er.db_inbox, "mark_inbox_event_done", side_effect=sqlite3.OperationalError("locked")),
        ):
            ok2 = er._enqueue_and_handle_sale(
                SimpleNamespace(),
                SimpleNamespace(id="FP-ERR"),
                "FP-ERR",
                handle_new_order=lambda _c, _e: (_ for _ in ()).throw(RuntimeError("boom")),
                failure_fn=lambda k, err: recorded.append((k, err)) or "retry",
            )
        assert ok2 is False
        release_mock.assert_called_once_with("new_order:FP-ERR", claim_token="tok-1")
        assert recorded == [("new_order:FP-ERR", "boom")]

        # Already-enqueued event (pending/processing/dead_letter) must not re-run handle_new_order.
        called_handler = []
        with mock.patch.object(er.db_inbox, "enqueue_inbox_event", return_value=False):
            ok3 = er._enqueue_and_handle_sale(
                SimpleNamespace(),
                SimpleNamespace(id="FP-DUP"),
                "FP-DUP",
                handle_new_order=lambda _c, _e: called_handler.append(1),
                failure_fn=lambda *_a: "dead_letter",
            )
        assert ok3 is False
        assert called_handler == []

    def test_batch_rate_limited_skips_immediate_retry_and_single_fallback(self):
        state = rt.AppState(running=True)
        chunk = [{"order_id": "FP-1", "id_zakaz": 101}, {"order_id": "FP-2", "id_zakaz": 102}]
        fetch_calls: list[list[int]] = []
        singles: list[str] = []

        with mock.patch.object(op, "save_batch_failure_for_chunk") as save_fail:
            res = op._fetch_batch_chunk_with_retry(
                SimpleNamespace(),
                1,
                chunk,
                [101, 102],
                state,
                next_seq_epoch_fn=lambda: (1, 1),
                fetch_batch_fn=lambda _s, oids: fetch_calls.append(oids) or {"ok": False, "error": "rate_limited", "detail": "HTTP 429"},
                sync_single_fn=lambda _c, rec, **_kw: singles.append(rec["order_id"]),
            )
        assert res is None
        assert len(fetch_calls) == 1
        assert singles == []
        save_fail.assert_called_once()

    def test_save_batch_failure_holds_lock_and_skips_completed_and_mismatch_passes_seq(self):
        chunk = [
            {"order_id": "FP-DONE", "id_zakaz": 101},
            {"order_id": "FP-PEND", "id_zakaz": 102},
        ]
        lock_held = []
        updated = []

        def fake_get(oid):
            lock_held.append(op.ORDERS_LOCK._is_owned())
            if oid == "FP-DONE":
                return {"order_id": oid, "status": "completed"}
            return {"order_id": oid, "status": "pending"}

        def fake_update(oid, **kw):
            lock_held.append(op.ORDERS_LOCK._is_owned())
            updated.append((oid, kw))
            return True

        with (
            mock.patch.object(op, "get_order_data", side_effect=fake_get),
            mock.patch.object(op, "update_order_fields", side_effect=fake_update),
        ):
            op.save_batch_failure_for_chunk(chunk, "timeout", "net")
        assert all(lock_held)
        assert [oid for oid, _ in updated] == ["FP-PEND"]

        marked_kwargs = {}
        op._filter_group_for_panel_uid(
            [{"order_id": "FP-MISMATCH"}],
            {},
            1,
            is_mismatched_fn=lambda *_a: (True, "old", "new"),
            mark_unknown_fn=lambda _rec, *_a, **kw: marked_kwargs.update(kw),
            next_seq_epoch_fn=lambda: (77, 3),
        )
        assert marked_kwargs["request_seq"] == 77
        assert marked_kwargs["request_epoch"] == 3
