import sys
import tempfile
import threading
import time
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import models
from src import runtime as rt
from src.services import currency, fx_providers, fx_rates
from src.storage import db_state


def _make_response(status_code: int = 200, json_data=None, content: bytes = b""):
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.content = content
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("no json")
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    return resp


class CurrencyTests:
    def setup_method(self):
        currency.reset_memory_cache()

    def teardown_method(self):
        currency.reset_memory_cache()

    def test_cbr_json_parsing_and_profit_computation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with (
                mock.patch.object(rt.PATHS, "db_path", db_path),
                mock.patch.object(
                    currency.requests,
                    "get",
                    return_value=_make_response(
                        200,
                        json_data={
                            "Valute": {
                                "USD": {"Nominal": 1, "Value": 91.5},
                                "EUR": {"Nominal": 1, "Value": 99.2},
                                "KZT": {"Nominal": 100, "Value": 19.0},
                            }
                        },
                    ),
                ) as mock_get,
            ):
                assert currency.get_rate_to_rub("RUB", config_loader=dict) == 1.0
                mock_get.assert_not_called()

                rate_usd = currency.get_rate_to_rub("usd", config_loader=dict)
                assert rate_usd == pytest.approx(91.5, abs=1e-7)

                rate_kzt = currency.get_rate_to_rub("KZT", config_loader=dict)
                assert rate_kzt == pytest.approx(0.19, abs=1e-7)

                calc = currency.compute_order_profit_rub(500.0, 2.0, "USD", config_loader=dict)
                assert calc["spent_rub"] == pytest.approx(183.0, abs=1e-7)
                assert calc["fx_rate_to_rub"] == pytest.approx(91.5, abs=1e-7)
                assert calc["net_profit"] == pytest.approx(317.0, abs=1e-7)
                assert mock_get.call_count == 1

    def test_cbr_xml_fallback_parses_windows1251_bytes_and_nominal(self):
        xml_payload = (
            '<?xml version="1.0" encoding="windows-1251"?>'
            '<ValCurs name="Foreign Currency Market">'
            '<Valute ID="R01235"><CharCode>USD</CharCode><Nominal>1</Nominal><Value>92,50</Value></Valute>'
            '<Valute ID="R01375"><CharCode>CNY</CharCode><Nominal>10</Nominal><Value>125,00</Value></Valute>'
            "</ValCurs>"
        ).encode("windows-1251")

        def _side_effect(url, timeout=8):
            if "cbr-xml-daily.ru" in url:
                raise requests.Timeout("primary down")
            if "XML_daily.asp" in url:
                return _make_response(200, content=xml_payload)
            raise AssertionError(f"Unexpected URL {url}")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with (
                mock.patch.object(rt.PATHS, "db_path", db_path),
                mock.patch.object(
                    currency.requests,
                    "get",
                    side_effect=_side_effect,
                ),
            ):
                assert currency.get_rate_to_rub("USD", config_loader=dict) == pytest.approx(92.5, abs=1e-7)
                assert currency.get_rate_to_rub("CNY", config_loader=dict) == pytest.approx(12.5, abs=1e-7)

    def test_open_er_api_fallback_inverts_rub_base_rates(self):
        def _side_effect(url, timeout=8):
            if "open.er-api.com" in url:
                return _make_response(200, json_data={"result": "success", "rates": {"RUB": 1.0, "USD": 0.01}})
            raise requests.ConnectionError("cbr unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with (
                mock.patch.object(rt.PATHS, "db_path", db_path),
                mock.patch.object(
                    currency.requests,
                    "get",
                    side_effect=_side_effect,
                ),
            ):
                assert currency.get_rate_to_rub("USD", config_loader=dict) == pytest.approx(100.0, abs=1e-7)

    def test_sqlite_ttl_cache_and_stale_offline_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path):
                with mock.patch.object(
                    currency.requests,
                    "get",
                    return_value=_make_response(200, json_data={"Valute": {"USD": {"Nominal": 1, "Value": 90.0}}}),
                ) as mock_get:
                    assert currency.get_rate_to_rub("USD", config_loader=dict) == pytest.approx(90.0, abs=1e-7)
                    assert mock_get.call_count == 1

                currency.reset_memory_cache()
                with mock.patch.object(currency.requests, "get", side_effect=AssertionError("should use SQLite cache")):
                    assert currency.get_rate_to_rub("USD", config_loader=dict) == pytest.approx(90.0, abs=1e-7)

                db_state.update_state_fields(
                    **{
                        currency.FX_STATE_KEY: {
                            "fetched_at": time.time() - currency.DEFAULT_FX_CACHE_TTL_SECONDS - 60,
                            "source": "cbr_json",
                            "rates": {"USD": 88.5, "RUB": 1.0},
                        }
                    }
                )
                currency.reset_memory_cache()
                with mock.patch.object(currency.requests, "get", side_effect=requests.ConnectionError("offline")):
                    assert currency.get_rate_to_rub("USD", config_loader=dict) == pytest.approx(88.5, abs=1e-7)

    def test_manual_override_and_unconverted_foreign_profit_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with (
                mock.patch.object(rt.PATHS, "db_path", db_path),
                mock.patch.object(
                    currency.requests,
                    "get",
                    side_effect=requests.ConnectionError("offline"),
                ),
            ):
                manual = currency.compute_order_profit_rub(
                    500.0,
                    2.0,
                    "USD",
                    config_loader=lambda: {"fx_rates": {"usd": 95.0}},
                )
                assert manual["spent_rub"] == pytest.approx(190.0, abs=1e-7)
                assert manual["fx_rate_to_rub"] == pytest.approx(95.0, abs=1e-7)
                assert manual["net_profit"] == pytest.approx(310.0, abs=1e-7)

                unknown = currency.compute_order_profit_rub(
                    500.0,
                    2.0,
                    "USD",
                    config_loader=dict,
                )
                assert unknown["spent_rub"] is None
                assert unknown["fx_rate_to_rub"] is None
                assert unknown["net_profit"] is None

    def test_xml_zero_nominal_is_skipped_without_division_error(self):
        xml_payload = (
            '<?xml version="1.0" encoding="windows-1251"?>'
            '<ValCurs name="Foreign Currency Market">'
            '<Valute ID="R01235"><CharCode>USD</CharCode><Nominal>0</Nominal><Value>95,0000</Value></Valute>'
            '<Valute ID="R01239"><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>102,5000</Value></Valute>'
            "</ValCurs>"
        ).encode("windows-1251")
        with mock.patch.object(
            currency.requests,
            "get",
            return_value=_make_response(200, content=xml_payload),
        ):
            rates = fx_providers.fetch_rates_cbr_xml(currency.requests.get)
        assert rates is not None
        assert "USD" not in rates
        assert rates["EUR"] == Decimal("102.500000")

    def test_concurrent_rate_fetch_singleflight_and_disk_read_outside_memory_lock(self):
        xml_payload = (
            '<?xml version="1.0" encoding="windows-1251"?>'
            '<ValCurs name="Foreign Currency Market">'
            '<Valute ID="R01235"><CharCode>USD</CharCode><Nominal>1</Nominal><Value>94,5000</Value></Valute>'
            '<Valute ID="R01239"><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>101,0000</Value></Valute>'
            "</ValCurs>"
        ).encode("windows-1251")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            service = fx_rates.FxRateService(persisted_loader=dict)

            fetch_calls = []
            fetch_lock = threading.Lock()
            joined_count = 0
            joined_lock = threading.Lock()
            leader_entered = threading.Event()
            all_followers_joined = threading.Event()
            release_leader = threading.Event()
            barrier = threading.Barrier(4)
            results = []
            errors = []

            orig_claim = service._claim_or_join_refresh

            def _claim_wrap(mono_ts: float, requested_codes=()):
                nonlocal joined_count
                flight, is_leader, seq = orig_claim(mono_ts, requested_codes)
                if not is_leader and flight is not None:
                    with joined_lock:
                        joined_count += 1
                        if joined_count == 3:
                            all_followers_joined.set()
                return flight, is_leader, seq

            def fake_get(url, *args, **kwargs):
                if "XML_daily" in str(url):
                    with fetch_lock:
                        fetch_calls.append(url)
                    leader_entered.set()
                    all_followers_joined.wait(timeout=3.0)
                    release_leader.wait(timeout=3.0)
                    return _make_response(200, content=xml_payload)
                raise requests.ConnectionError("primary down")

            def worker():
                try:
                    barrier.wait(timeout=2.0)
                    quote = service.get_quote("USD", http_get=fake_get, now_ts=5000.0, config_loader=dict)
                    results.append(quote)
                except Exception as exc:
                    errors.append(exc)

            with (
                mock.patch.object(rt.PATHS, "db_path", db_path),
                mock.patch.object(service, "_claim_or_join_refresh", side_effect=_claim_wrap),
            ):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                try:
                    for t in threads:
                        t.start()
                    assert leader_entered.wait(timeout=3.0)
                    assert all_followers_joined.wait(timeout=3.0)
                finally:
                    release_leader.set()
                    for t in threads:
                        t.join(timeout=3.0)
                    rt.join_background_threads(timeout=3.0)

                assert not any(t.is_alive() for t in threads)
                assert errors == []
                assert joined_count == 3
                assert len(fetch_calls) == 1
                assert len(results) == 4
                for quote in results:
                    assert quote is not None
                    assert quote.rate == Decimal("94.500000")
                    assert not quote.is_stale

            # Verify persisted disk read runs outside _memory_lock
            lock_observed_free = []

            def probe_persisted_cache():
                probe_result = []

                def check_lock():
                    acquired = service._memory_lock.acquire(blocking=False)
                    if acquired:
                        service._memory_lock.release()
                    probe_result.append(acquired)

                probe_thread = threading.Thread(target=check_lock)
                probe_thread.start()
                probe_thread.join(timeout=1.0)
                lock_observed_free.extend(probe_result)
                return {"fetched_at": 4990.0, "source": "kv_state", "rates": {"RUB": "1", "USD": "94.5"}}

            service.reset_memory_cache()
            service._persisted_loader = probe_persisted_cache
            quote = service.get_quote("USD", allow_network=False, now_ts=5000.0, ttl_seconds=600, config_loader=dict)
            assert quote is not None and not quote.is_stale and quote.rate == Decimal("94.5")
            assert lock_observed_free == [True]

    def test_singleflight_leader_failure_unblocks_followers_and_arms_negative_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            service = fx_rates.FxRateService(persisted_loader=dict)

            fetch_calls = []
            fetch_lock = threading.Lock()
            joined_count = 0
            joined_lock = threading.Lock()
            leader_entered = threading.Event()
            all_followers_joined = threading.Event()
            release_leader = threading.Event()
            barrier = threading.Barrier(4)
            results = []
            errors = []

            orig_claim = service._claim_or_join_refresh

            def _claim_wrap(mono_ts: float, requested_codes=()):
                nonlocal joined_count
                flight, is_leader, seq = orig_claim(mono_ts, requested_codes)
                if not is_leader and flight is not None:
                    with joined_lock:
                        joined_count += 1
                        if joined_count == 3:
                            all_followers_joined.set()
                return flight, is_leader, seq

            def failing_get(url, *args, **kwargs):
                with fetch_lock:
                    fetch_calls.append(url)
                leader_entered.set()
                all_followers_joined.wait(timeout=3.0)
                release_leader.wait(timeout=3.0)
                raise requests.ConnectionError("all providers down")

            def worker():
                try:
                    barrier.wait(timeout=2.0)
                    results.append(
                        service.get_quote("USD", http_get=failing_get, now_ts=5000.0, config_loader=dict)
                    )
                except Exception as exc:
                    errors.append(exc)

            with (
                mock.patch.object(rt.PATHS, "db_path", db_path),
                mock.patch.object(service, "_claim_or_join_refresh", side_effect=_claim_wrap),
            ):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                try:
                    for t in threads:
                        t.start()
                    assert leader_entered.wait(timeout=3.0)
                    assert all_followers_joined.wait(timeout=3.0)
                finally:
                    release_leader.set()
                    for t in threads:
                        t.join(timeout=3.0)
                    rt.join_background_threads(timeout=3.0)

            assert not any(t.is_alive() for t in threads)
            assert errors == []
            assert joined_count == 3
            assert results == [None, None, None, None]
            assert service._in_flight_refresh is None
            initial_calls = len(fetch_calls)
            assert initial_calls >= 1

            # Negative cache prevents an immediate retry
            retry_quote = service.get_quote(
                "USD",
                http_get=failing_get,
                now_ts=5010.0,
                config_loader=dict,
            )
            assert retry_quote is None
            assert len(fetch_calls) == initial_calls

    def test_currency_cache_rates_parses_comma_floats_without_value_error(self):
        service = fx_rates.FxRateService(
            persisted_loader=lambda: {"fetched_at": 1000.0, "rates": {"USD": "92,45", "EUR": 100.5}},
        )
        quotes = service.resolve_quotes(
            ("USD", "EUR", "RUB"),
            allow_network=False,
            now_ts=1050.0,
            ttl_seconds=3600,
            config_loader=dict,
        )
        assert not quotes["USD"].is_stale
        assert quotes["USD"].rate == Decimal("92.45")
        assert quotes["EUR"].rate == Decimal("100.5")
        assert quotes["RUB"].rate == Decimal("1")

    def test_currency_negative_cache_skips_failed_providers_for_60s(self):
        call_count = [0]

        def failing_getter(*args, **kwargs):
            call_count[0] += 1
            raise requests.RequestException("provider unreachable")

        currency.reset_memory_cache()
        t0 = 1000.0
        res1 = currency.refresh_fx_rates(now_ts=t0, http_get=failing_getter)
        assert res1 is None
        first_calls = call_count[0]
        assert first_calls > 0

        res2 = currency.refresh_fx_rates(now_ts=t0 + 30.0, http_get=failing_getter)
        assert res2 is None
        assert call_count[0] == first_calls

        currency.reset_memory_cache()
        res3 = currency.refresh_fx_rates(now_ts=t0 + 35.0, http_get=failing_getter)
        assert res3 is None
        assert call_count[0] > first_calls

    def test_stale_cache_returns_immediately_marked_stale_and_triggers_single_background_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path):
                db_state.update_state_fields(
                    **{
                        currency.FX_STATE_KEY: {
                            "fetched_at": 1000.0,
                            "source": "cbr_json",
                            "rates": {"USD": 88.5, "RUB": 1.0},
                        }
                    }
                )
                currency.reset_memory_cache()

                fetch_started = threading.Event()
                allow_finish = threading.Event()
                fetch_calls = []
                fetch_lock = threading.Lock()

                def fake_get(url, *args, **kwargs):
                    with fetch_lock:
                        fetch_calls.append(url)
                    fetch_started.set()
                    allow_finish.wait(timeout=5.0)
                    return _make_response(
                        200,
                        json_data={"Valute": {"USD": {"Nominal": 1, "Value": 93.0}}},
                    )

                try:
                    t_start = time.monotonic()
                    for _ in range(3):
                        rate, is_stale = currency.get_rate_to_rub_with_status(
                            "USD",
                            now_ts=2000.0,
                            ttl_seconds=600,
                            http_get=fake_get,
                            config_loader=dict,
                        )
                        assert rate == pytest.approx(88.5, abs=1e-7)
                        assert is_stale
                    elapsed = time.monotonic() - t_start
                    assert elapsed < 0.5

                    assert fetch_started.wait(timeout=2.0)
                    acquired = currency._DEFAULT_FX_SERVICE._refresh_lock.acquire(blocking=False)
                    assert acquired
                    if acquired:
                        currency._DEFAULT_FX_SERVICE._refresh_lock.release()
                finally:
                    allow_finish.set()
                    rt.join_background_threads(timeout=3.0)

                assert len(fetch_calls) == 1
                rate, is_stale = currency.get_rate_to_rub_with_status(
                    "USD",
                    now_ts=2005.0,
                    ttl_seconds=600,
                    http_get=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should use fresh cache")),
                    config_loader=dict,
                )
                assert rate == pytest.approx(93.0, abs=1e-7)
                assert not is_stale

    def test_cold_cache_respects_wait_timeout_without_holding_refresh_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path):
                currency.reset_memory_cache()
                fetch_started = threading.Event()
                allow_finish = threading.Event()

                def fake_get(url, *args, **kwargs):
                    fetch_started.set()
                    allow_finish.wait(timeout=5.0)
                    return _make_response(
                        200,
                        json_data={"Valute": {"USD": {"Nominal": 1, "Value": 95.0}}},
                    )

                try:
                    t_start = time.monotonic()
                    rate = currency.get_rate_to_rub(
                        "USD",
                        now_ts=3000.0,
                        http_get=fake_get,
                        config_loader=dict,
                        wait_timeout=0.05,
                    )
                    elapsed = time.monotonic() - t_start
                    assert rate is None
                    assert elapsed < 0.5

                    assert fetch_started.wait(timeout=2.0)
                    acquired = currency._DEFAULT_FX_SERVICE._refresh_lock.acquire(blocking=False)
                    assert acquired
                    if acquired:
                        currency._DEFAULT_FX_SERVICE._refresh_lock.release()
                finally:
                    allow_finish.set()
                    rt.join_background_threads(timeout=3.0)

                cached_rate = currency.get_rate_to_rub(
                    "USD",
                    now_ts=3005.0,
                    allow_network=False,
                    config_loader=dict,
                )
                assert cached_rate == pytest.approx(95.0, abs=1e-7)

    def test_cold_cache_first_call_profit_resolves_both_sale_and_cost_legs(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path):
                currency.reset_memory_cache()
                mock_get = mock.Mock(
                    return_value=_make_response(
                        200,
                        json_data={"Valute": {"USD": {"Nominal": 1, "Value": 90.0}}},
                    )
                )
                first = currency.compute_order_profit_rub(
                    10,
                    2,
                    "USD",
                    now_ts=4000.0,
                    ttl_seconds=3600,
                    http_get=mock_get,
                    config_loader=dict,
                    sale_currency="USD",
                )
                assert mock_get.call_count == 1
                assert first["spent_rub"] == 180.0
                assert first["revenue_rub"] == 900.0
                assert first["net_profit"] == 720.0
                assert not first["fx_is_stale"]
                assert not first["is_estimated"]

                second = currency.compute_order_profit_rub(
                    10,
                    2,
                    "USD",
                    now_ts=4010.0,
                    ttl_seconds=3600,
                    http_get=mock_get,
                    config_loader=dict,
                    sale_currency="USD",
                )
                assert mock_get.call_count == 1
                assert second["net_profit"] == 720.0

    def test_unknown_and_corrupt_sale_price_rejected_without_fake_loss_while_zero_preserved(self):
        for bad_price in (None, "", "abc", "NaN", float("nan"), "Infinity", float("inf"), True):
            calc = currency.compute_order_profit_rub(
                bad_price,
                100,
                "RUB",
                allow_network=False,
                config_loader=dict,
            )
            assert calc["net_profit"] is None
            assert calc["revenue_rub"] is None
            assert not calc["sale_price_known"]
            assert currency.convert_to_rub(bad_price, "RUB") == (None, None)

        assert models.safe_float("NaN", 0.0) == 0.0
        assert models.safe_float("inf", 5.0) == 5.0
        assert models.safe_float(float("-inf"), 7.0) == 7.0

        for zero_price in (0, 0.0, Decimal("0")):
            calc_zero = currency.compute_order_profit_rub(zero_price, 100, "RUB", allow_network=False, config_loader=dict)
            assert calc_zero["sale_price_known"] and calc_zero["revenue_rub"] == 0.0 and calc_zero["net_profit"] == -100.0

    def test_staleness_metadata_and_max_stale_age_bound(self):
        stale_service = fx_rates.FxRateService(
            ttl_seconds=600, max_stale_seconds=3600,
            persisted_loader=lambda: {"fetched_at": 1000.0, "source": "cbr_json", "rates": {"USD": "90.0", "RUB": "1"}},
        )
        stale_calc = currency.compute_order_profit_rub(
            1000, 2, "USD", allow_network=False, now_ts=2000.0, config_loader=dict, fx_service=stale_service,
        )
        assert stale_calc["fx_is_stale"] and stale_calc["is_estimated"] and stale_calc["fx_fetched_at"] == 1000.0 and stale_calc["net_profit"] == 820.0
        fresh_calc = currency.compute_order_profit_rub(
            1000, 2, "USD", allow_network=False, now_ts=1200.0, config_loader=dict, fx_service=stale_service,
        )
        assert not fresh_calc["fx_is_stale"] and not fresh_calc["is_estimated"] and fresh_calc["fx_fetched_at"] == 1000.0
        assert stale_service.get_quote("USD", allow_network=False, now_ts=5000.0, config_loader=dict) is None

    def test_decimal_precision_rounding_and_aggregation(self):
        service = fx_rates.FxRateService(
            persisted_loader=lambda: {
                "fetched_at": 1000.0,
                "source": "cbr_json",
                "rates": {"USD": "90.125", "RUB": "1"},
            },
        )
        boundary = currency.compute_order_profit_decimal(
            Decimal("0.3"),
            Decimal("0.1"),
            "RUB",
            allow_network=False,
            now_ts=1100.0,
            config_loader=dict,
            fx_service=service,
        )
        assert boundary.net_profit == Decimal("0.20")

        half_up = currency.compute_order_profit_decimal(
            Decimal("10.015"),
            Decimal("0"),
            "RUB",
            allow_network=False,
            now_ts=1100.0,
            config_loader=dict,
            fx_service=service,
        )
        assert half_up.net_profit == Decimal("10.02")

        total_profit = Decimal("0")
        for _ in range(100):
            row = currency.compute_order_profit_decimal(
                Decimal("0.11"),
                Decimal("0.01"),
                "RUB",
                allow_network=False,
                now_ts=1100.0,
                config_loader=dict,
                fx_service=service,
            )
            assert row.net_profit is not None
            total_profit += row.net_profit
        assert total_profit == Decimal("10.00")

    def test_fx_rate_service_instances_are_isolated(self):
        svc_a = fx_rates.FxRateService(persisted_loader=dict)
        svc_b = fx_rates.FxRateService(persisted_loader=dict)

        with mock.patch.object(rt.PATHS, "db_path", ":memory:"):
            svc_a._persisted_saver = lambda *a, **kw: None
            svc_b._persisted_saver = lambda *a, **kw: None
            svc_a.refresh_rates(
                now_ts=1000.0,
                http_get=lambda *a, **kw: _make_response(
                    200, json_data={"Valute": {"USD": {"Nominal": 1, "Value": 91.0}}}
                ),
            )
            svc_b.refresh_rates(
                now_ts=1000.0,
                http_get=lambda *a, **kw: _make_response(
                    200, json_data={"Valute": {"USD": {"Nominal": 1, "Value": 99.0}}}
                ),
            )

        q_a = svc_a.get_quote("USD", allow_network=False, now_ts=1010.0, config_loader=dict)
        q_b = svc_b.get_quote("USD", allow_network=False, now_ts=1010.0, config_loader=dict)
        assert q_a is not None and q_b is not None
        assert q_a.rate == Decimal("91.000000")
        assert q_b.rate == Decimal("99.000000")

    def test_monotonic_clock_guards_ttls_and_negative_cache_age_is_rejected(self):
        wall_val = [1000.0]
        mono_val = [100.0]
        net_calls = [0]

        def good_get(url, *args, **kwargs):
            net_calls[0] += 1
            return _make_response(200, json_data={"Valute": {"USD": {"Nominal": 1, "Value": 92.0}}})

        service = fx_rates.FxRateService(
            ttl_seconds=300,
            negative_cache_ttl=60.0,
            wall_clock=lambda: wall_val[0],
            mono_clock=lambda: mono_val[0],
            persisted_loader=dict,
            persisted_saver=lambda *a, **kw: None,
        )
        first = service.get_quote("USD", http_get=good_get, config_loader=dict)
        assert first is not None
        assert first.rate == Decimal("92.000000")
        assert net_calls[0] == 1

        # Shift wall clock backward and far forward; monotonic clock advances only 10s (< 300s TTL)
        wall_val[0] = 100.0
        mono_val[0] = 110.0
        cached_back = service.get_quote("USD", http_get=good_get, config_loader=dict)
        assert cached_back is not None and not cached_back.is_stale
        assert net_calls[0] == 1

        wall_val[0] = 9_999_999.0
        mono_val[0] = 120.0
        cached_ahead = service.get_quote("USD", http_get=good_get, config_loader=dict)
        assert cached_ahead is not None and not cached_ahead.is_stale
        assert net_calls[0] == 1

        # Verify monotonic clock governs negative cache cooldown too
        fail_calls = [0]

        def failing_get(*args, **kwargs):
            fail_calls[0] += 1
            raise requests.ConnectionError("down")

        service.reset_memory_cache()
        assert service.refresh_rates(http_get=failing_get) is None
        initial_fail_calls = fail_calls[0]
        wall_val[0] += 5000.0
        mono_val[0] += 20.0
        assert service.refresh_rates(http_get=failing_get) is None
        assert fail_calls[0] == initial_fail_calls

        # Negative cache age from persisted cache (fetched_at > now_ts) must be rejected
        skewed_service = fx_rates.FxRateService(
            ttl_seconds=600,
            max_stale_seconds=3600,
            persisted_loader=lambda: {
                "fetched_at": 5000.0,
                "source": "cbr_json",
                "rates": {"USD": "95.0", "RUB": "1"},
            },
        )
        assert skewed_service.get_quote("USD", allow_network=False, now_ts=1000.0, config_loader=dict) is None

    def test_missing_code_negative_cache_and_monotonic_persist_guard(self):
        calls, mono = [0], [100.0]
        saved: list[float] = []
        def ok_get(*_a, **_kw):
            calls[0] += 1
            return _make_response(200, json_data={"Valute": {"USD": {"Nominal": 1, "Value": 90.0}}})
        svc = fx_rates.FxRateService(
            ttl_seconds=600, negative_cache_ttl=60.0, mono_clock=lambda: mono[0],
            wall_clock=lambda: 1000.0 + mono[0], persisted_loader=dict,
            persisted_saver=lambda ts, *_a, **_kw: saved.append(ts),
        )
        assert svc.get_quote("XYZ", http_get=ok_get, config_loader=dict) is None
        assert svc.get_quote("XYZ", http_get=ok_get, config_loader=dict) is None
        assert calls[0] == 1
        mono[0] += 61.0
        assert svc.get_quote("XYZ", http_get=ok_get, config_loader=dict) is None
        assert calls[0] == 2
        saved.clear()
        f1 = fx_rates._InFlightRefresh(svc._cache_generation)
        f2 = fx_rates._InFlightRefresh(svc._cache_generation)
        svc._persist_if_current(f2, 10, 2000.0, "s", {"RUB": Decimal("1")}, None)
        svc._persist_if_current(f1, 9, 1500.0, "s", {"RUB": Decimal("1")}, None)
        assert saved == [2000.0]


