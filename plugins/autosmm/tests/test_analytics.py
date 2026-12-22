import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.services import analytics, currency
from src.storage import storage


class AnalyticsTests:
    def test_foreign_sale_without_rate_is_excluded_from_ruble_revenue(self):
        order = {
            "summa": 10,
            "sale_currency": "USD",
            "spent": 50,
            "currency": "RUB",
            "status": "completed",
            "funpay_status": "closed",
        }
        with mock.patch.object(analytics, "convert_to_rub", return_value=(None, None)):
            result = analytics._analytics_get_period_analytics("all", load_merged=lambda: [order])
        assert result["revenue"] == 0
        assert result["spent"] == 50
        assert result["profit"] == 0
        assert result["unconverted_revenue"] == 1

    def test_refunded_order_with_unknown_cost_flags_incomplete_losses(self):
        order = {"funpay_status": "refunded", "status": "completed", "charge_known": False}
        result = analytics._analytics_get_period_analytics("all", load_merged=lambda: [order])
        text = analytics._analytics_format_analytics(
            "all", "more", get_period=lambda period: result, count_awaiting=lambda period: 0,
        )
        assert result["incomplete_losses"] == 1
        assert "Потери учтены частично" in text

    def test_formatted_summary_uses_provided_statistics(self):
        rendered = analytics._analytics_format_analytics("all", get_period=lambda period: {"period_label": "За всё время", "revenue": 100, "profit": 60}, count_awaiting=lambda period: 0)
        assert "За всё время" in rendered
        assert "60" in rendered

    def test_period_summary_distinguishes_closed_and_refunded_orders(self):
        orders = [{"order_id": "A", "status": "completed", "funpay_status": "closed", "summa": 100, "spent": 40}, {"order_id": "B", "status": "completed", "funpay_status": "refunded", "summa": 50, "spent": 20}]
        result = analytics._analytics_get_period_analytics("all", load_merged=lambda: orders)
        assert result["completed"] == 1
        assert result["refunded"] == 1
        assert result["profit"] == 60

    def test_merges_order_with_log_without_duplicates(self):
        orders = [{"order_id": "A42", "created_at": 123, "status": "pending", "funpay_status": "open"}]
        log = [{"order_id": "A42", "service_name": "Подписчики", "summa": 100}, {"order_id": "B11", "summa": 50}]
        result = analytics._analytics_merged_orders(load_orders=lambda: orders, load_log=lambda: log)
        assert len(result) == 2
        assert result[0]["service_name"] == "Подписчики"
        assert result[1]["order_id"] == "B11"

    def test_period_alias_and_profit(self):
        assert analytics._period_info("week")[0] == "7d"
        assert analytics._calc_order_net_profit({"summa": 100, "spent": 40}) == 60

    def test_profit_requires_closed_completed_order(self):
        assert analytics._is_completed_for_profit({}, "completed", "closed")
        assert not analytics._is_completed_for_profit({}, "completed", "open")

    def test_concurrent_charge_and_net_updates_preserve_all_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(rt.PATHS, "db_path", str(root / "autosmm.db")):
                initial_orders = [
                    {"order_id": f"ORD-{i}", "summa": 100.0 + i, "status": "in progress", "date": "2026-01-01 00:00:00"}
                    for i in range(12)
                ]
                storage.save_orders_data(initial_orders)

                errors = []

                def worker(idx: int) -> None:
                    try:
                        analytics.update_order_charge_and_net(
                            f"ORD-{idx}",
                            spent=10.0 + idx,
                            currency="RUB",
                            net_profit=90.0,
                        )
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

                assert errors == []
                final_orders = {item["order_id"]: item for item in storage.load_orders_data()}
                final_log = {item["order_id"]: item for item in storage.load_orders_log()}
                for i in range(12):
                    oid = f"ORD-{i}"
                    assert final_orders[oid]["spent"] == 10.0 + i
                    assert final_orders[oid]["chistota"] == 90.0
                    assert final_log[oid]["spent"] == 10.0 + i
                    assert final_log[oid]["chistota"] == 90.0

    def test_analytics_module_has_no_telebot_dependency(self):
        assert not hasattr(analytics, "build_analytics_keyboard")
        assert not hasattr(analytics, "InlineKeyboardMarkup")

    def test_period_analytics_converts_foreign_currency_and_flags_unconverted(self):
        orders = [
            {
                "order_id": "USD-OK",
                "status": "completed",
                "funpay_status": "closed",
                "summa": 300.0,
                "spent": 2.0,
                "currency": "USD",
                "spent_rub": 180.0,
            },
            {
                "order_id": "USD-MISSING",
                "status": "completed",
                "funpay_status": "closed",
                "summa": 200.0,
                "spent": 1.0,
                "currency": "XYZ",
            },
        ]
        with mock.patch.object(currency, "get_rate_to_rub", return_value=None):
            stats = analytics._analytics_get_period_analytics("all", load_merged=lambda: orders)
            assert stats["revenue"] == pytest.approx(500.0, abs=1e-7)
            assert stats["profit"] == pytest.approx(120.0, abs=1e-7)
            assert stats["unconverted_fx"] == 1

            rendered = analytics._analytics_format_analytics(
                "all",
                get_period=lambda period: stats,
                count_awaiting=lambda period: 0,
            )
            assert "Без курса в ₽: 1" in rendered

            clean_stats = dict(stats, unconverted_fx=0)
            rendered_clean = analytics._analytics_format_analytics(
                "all",
                get_period=lambda period: clean_stats,
                count_awaiting=lambda period: 0,
            )
            assert "Без курса в ₽" not in rendered_clean


class AnalyticsPeriodAndFxTests:
    def test_update_charge_clears_stale_rub_when_fx_unavailable(self):
        from unittest.mock import patch

        from src.services import analytics_charges

        order = {
            "order_id": "FP-FX-STALE",
            "summa": 500.0,
            "spent_rub": 180.0,
            "fx_rate_to_rub": 90.0,
            "chistota": 320.0,
        }
        with patch.object(analytics_charges, "convert_to_rub", return_value=(None, None)):
            analytics_charges.apply_charge_and_net(
                order,
                spent_f=2.0,
                currency="USD",
                net_profit=None,
                spent_rub=None,
                fx_rate_to_rub=None,
            )
        assert "spent_rub" not in order
        assert "fx_rate_to_rub" not in order
        assert order["chistota"] == 0.0

    def test_period_analytics_reads_config_once_and_guards_nonfinite_numbers(self):
        import time

        from src.services import analytics, analytics_format, currency

        assert analytics_format.fmt_rub(float("inf")) == "0"
        assert analytics_format.fmt_rub(float("nan")) == "0"

        now_ts = int(time.time())
        orders = [
            {
                "order_id": f"FP-FX-{idx}",
                "status": "completed",
                "funpay_status": "closed",
                "summa": 300.0,
                "chistota": 300.0,
                "spent": 1.0,
                "currency": "USD",
                "spent_rub": None,
                "created_at": now_ts - 60,
            }
            for idx in range(5)
        ]
        orders.append(
            {
                "order_id": "FP-WAIT",
                "status": "completed",
                "funpay_status": "open",
                "summa": 100.0,
                "chistota": 100.0,
                "spent": 0.5,
                "currency": "USD",
                "spent_rub": 50.0,
                "created_at": now_ts - 30,
            }
        )

        load_calls = 0

        def _count_load_config():
            nonlocal load_calls
            load_calls += 1
            return {"fx_rates": {"USD": 100.0}}

        with (
            mock.patch.object(analytics, "load_config", side_effect=_count_load_config),
            mock.patch.object(
                currency,
                "get_rate_to_rub",
                side_effect=lambda code, config_loader=None, **_kw: float(
                    (config_loader() if callable(config_loader) else {}).get("fx_rates", {}).get(code, 100.0)
                ),
            ),
        ):
            summary = analytics._analytics_get_period_analytics("7d", load_merged=lambda: orders)
            assert load_calls == 1
            assert summary["awaiting_confirmation"] == 1
            formatted = analytics._analytics_format_analytics(
                "7d",
                "more",
                get_period=lambda period=None: summary,
                count_awaiting=lambda period=None: (_ for _ in ()).throw(
                    AssertionError("count_awaiting should be reused from summary")
                ),
            )
            assert isinstance(formatted, str)
            assert "Ожидание" in formatted

    def test_analytics_excludes_refunded_revenue_and_counts_losses(self):
        orders_list = [
            {"order_id": "OK1", "status": "completed", "funpay_status": "closed", "summa": 100.0, "spent": 40.0, "currency": "RUB"},
            {"order_id": "REF1", "status": "completed", "funpay_status": "refunded", "summa": 200.0, "spent": 50.0, "currency": "RUB"},
        ]
        summary = analytics._analytics_get_period_analytics("all", load_merged=lambda: orders_list)
        assert summary["revenue"] == pytest.approx(100.0, abs=1e-7)
        assert summary["spent"] == pytest.approx(40.0, abs=1e-7)
        assert summary["profit"] == pytest.approx(60.0, abs=1e-7)
        assert summary["refunded"] == 1
        assert summary["losses"] == pytest.approx(50.0, abs=1e-7)

    def test_analytics_view_modes_round_trip(self):
        analytics._set_analytics_view_mode(555, 777, "more")
        assert analytics._get_analytics_view_mode(555, 777) == "more"

    def test_analytics_statistics_total_excludes_refunded_orders(self):
        import time

        now = time.time()
        orders_list = [
            {"order_id": "ORD-1", "created_at": now - 100, "summa": 100.0, "chistota": 40.0, "status": "completed"},
            {"order_id": "ORD-2", "created_at": now - 200, "summa": 50.0, "chistota": 20.0, "status": "canceled", "is_refunded": True},
        ]
        stats = analytics._analytics_get_statistics(load_merged=lambda: orders_list)
        assert stats["day_orders"] == 2
        assert stats["day_total"] == 100.0
        assert stats["day_chistota"] == 40.0

    def test_period_analytics_excludes_unknown_charge_from_profit_while_allowing_explicit_zero(self):
        orders_list = [
            {
                "order_id": "ORD-UNK",
                "status": "completed",
                "funpay_status": "closed",
                "summa": 200.0,
                "spent": 0.0,
                "currency": "RUB",
                "charge_known": False,
            },
            {
                "order_id": "ORD-ZERO",
                "status": "completed",
                "funpay_status": "closed",
                "summa": 50.0,
                "spent": 0.0,
                "spent_rub": 0.0,
                "currency": "RUB",
                "charge_known": True,
            },
        ]
        summary = analytics._analytics_get_period_analytics("all", load_merged=lambda: orders_list)
        assert summary["revenue"] == pytest.approx(250.0, abs=1e-7)
        assert summary["spent"] == pytest.approx(0.0, abs=1e-7)
        assert summary["profit"] == pytest.approx(50.0, abs=1e-7)
        assert summary["unknown_charge"] == 1
        assert summary["unconverted_fx"] == 0
        rendered = analytics._analytics_format_analytics(
            "all",
            get_period=lambda period=None: summary,
            count_awaiting=lambda period=None: 0,
        )
        assert "Без цены панели: 1" in rendered

    def test_analytics_charge_ignores_bool_currency_argument(self):
        from unittest import mock

        from src.services import analytics, analytics_charges

        saved_batches: list[list[dict]] = []

        class _Store:
            @staticmethod
            def load_orders_data():
                return [{"order_id": "FP-BOOL-1", "chistota": 50.0, "summa": 50.0}]

            @staticmethod
            def save_orders_data(orders_data):
                saved_batches.append([dict(item) for item in orders_data])

        with mock.patch.object(analytics_charges, "resolve_charge_fx", return_value=(10.0, 90.0)):
            analytics._analytics_update_order_charge_and_net(
                "FP-BOOL-1",
                10.0,
                True,
                order_store=_Store(),
                load_log=list,
                write_log=lambda _path, _entries: True,
            )
        assert len(saved_batches) == 1
        assert saved_batches[0][0]["currency"] == "USD"
        assert saved_batches[0][0]["chistota"] == 40.0

    def test_apply_charge_and_net_rejects_non_finite_net_profit(self):
        from src.services import analytics_charges

        order = {"order_id": "FP-NAN", "summa": 100.0, "chistota": 50.0}
        analytics_charges.apply_charge_and_net(order, 10.0, "RUB", float("nan"))
        assert order["chistota"] == 50.0
        analytics_charges.apply_charge_and_net(order, 10.0, "RUB", float("inf"))
        assert order["chistota"] == 50.0

