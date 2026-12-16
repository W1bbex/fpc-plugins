import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.services import currency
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


class CurrencyTests(unittest.TestCase):
    def setUp(self):
        currency.reset_memory_cache()

    def tearDown(self):
        currency.reset_memory_cache()

    def test_cbr_json_parsing_and_profit_computation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path), mock.patch.object(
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
            ) as mock_get:
                self.assertEqual(currency.get_rate_to_rub("RUB", config_loader=lambda: {}), 1.0)
                mock_get.assert_not_called()

                rate_usd = currency.get_rate_to_rub("usd", config_loader=lambda: {})
                self.assertAlmostEqual(rate_usd, 91.5)

                rate_kzt = currency.get_rate_to_rub("KZT", config_loader=lambda: {})
                self.assertAlmostEqual(rate_kzt, 0.19)

                calc = currency.compute_order_profit_rub(500.0, 2.0, "USD", config_loader=lambda: {})
                self.assertAlmostEqual(calc["spent_rub"], 183.0)
                self.assertAlmostEqual(calc["fx_rate_to_rub"], 91.5)
                self.assertAlmostEqual(calc["net_profit"], 317.0)
                self.assertEqual(mock_get.call_count, 1)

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
            with mock.patch.object(rt.PATHS, "db_path", db_path), mock.patch.object(
                currency.requests,
                "get",
                side_effect=_side_effect,
            ):
                self.assertAlmostEqual(currency.get_rate_to_rub("USD", config_loader=lambda: {}), 92.5)
                self.assertAlmostEqual(currency.get_rate_to_rub("CNY", config_loader=lambda: {}), 12.5)

    def test_open_er_api_fallback_inverts_rub_base_rates(self):
        def _side_effect(url, timeout=8):
            if "open.er-api.com" in url:
                return _make_response(200, json_data={"result": "success", "rates": {"RUB": 1.0, "USD": 0.01}})
            raise requests.ConnectionError("cbr unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path), mock.patch.object(
                currency.requests,
                "get",
                side_effect=_side_effect,
            ):
                self.assertAlmostEqual(currency.get_rate_to_rub("USD", config_loader=lambda: {}), 100.0)

    def test_sqlite_ttl_cache_and_stale_offline_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path):
                with mock.patch.object(
                    currency.requests,
                    "get",
                    return_value=_make_response(200, json_data={"Valute": {"USD": {"Nominal": 1, "Value": 90.0}}}),
                ) as mock_get:
                    self.assertAlmostEqual(currency.get_rate_to_rub("USD", config_loader=lambda: {}), 90.0)
                    self.assertEqual(mock_get.call_count, 1)

                currency.reset_memory_cache()
                with mock.patch.object(currency.requests, "get", side_effect=AssertionError("should use SQLite cache")):
                    self.assertAlmostEqual(currency.get_rate_to_rub("USD", config_loader=lambda: {}), 90.0)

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
                    self.assertAlmostEqual(currency.get_rate_to_rub("USD", config_loader=lambda: {}), 88.5)

    def test_manual_override_and_unconverted_foreign_profit_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "autosmm.db")
            with mock.patch.object(rt.PATHS, "db_path", db_path), mock.patch.object(
                currency.requests,
                "get",
                side_effect=requests.ConnectionError("offline"),
            ):
                manual = currency.compute_order_profit_rub(
                    500.0,
                    2.0,
                    "USD",
                    config_loader=lambda: {"fx_rates": {"usd": 95.0}},
                )
                self.assertAlmostEqual(manual["spent_rub"], 190.0)
                self.assertAlmostEqual(manual["fx_rate_to_rub"], 95.0)
                self.assertAlmostEqual(manual["net_profit"], 310.0)

                unknown = currency.compute_order_profit_rub(
                    500.0,
                    2.0,
                    "USD",
                    config_loader=lambda: {},
                )
                self.assertIsNone(unknown["spent_rub"])
                self.assertIsNone(unknown["fx_rate_to_rub"])
                self.assertIsNone(unknown["net_profit"])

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
            rates = currency._fetch_rates_cbr_xml(currency.requests.get)
        self.assertNotIn("USD", rates)
        self.assertAlmostEqual(rates["EUR"], 102.5)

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
            fetch_calls = []
            fetch_lock = threading.Lock()
            barrier = threading.Barrier(4)
            results = []
            errors = []

            def fake_get(url, *args, **kwargs):
                if "daily_utf8" in str(url) or "XML_daily" in str(url):
                    with fetch_lock:
                        fetch_calls.append(url)
                    time.sleep(0.05)
                    return _make_response(200, content=xml_payload)
                raise requests.ConnectionError("primary down")

            def worker():
                try:
                    barrier.wait(timeout=2.0)
                    results.append(currency.get_rate_to_rub("USD", http_get=fake_get, now_ts=5000.0))
                except Exception as exc:
                    errors.append(exc)

            with mock.patch.object(rt.PATHS, "db_path", db_path):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=3.0)

                self.assertEqual(errors, [])
                self.assertEqual(len(results), 4)
                for val in results:
                    self.assertAlmostEqual(val, 94.5)
                self.assertEqual(len(fetch_calls), 1)

                currency.reset_memory_cache()
                lock_observed_free = []

                def probe_persisted_cache():
                    probe_result = []

                    def check_lock():
                        acquired = currency._MEMORY_LOCK.acquire(blocking=False)
                        if acquired:
                            currency._MEMORY_LOCK.release()
                        probe_result.append(acquired)

                    probe_thread = threading.Thread(target=check_lock)
                    probe_thread.start()
                    probe_thread.join(timeout=1.0)
                    lock_observed_free.extend(probe_result)
                    return {"fetched_at": 4990.0, "source": "kv_state", "rates": {"RUB": 1.0, "USD": 94.5}}

                with mock.patch.object(currency, "_load_persisted_fx_cache", side_effect=probe_persisted_cache):
                    rates, is_fresh = currency._get_cached_rates(now_ts=5000.0, ttl_seconds=600)
                self.assertTrue(is_fresh)
                self.assertAlmostEqual(rates["USD"], 94.5)
                self.assertEqual(lock_observed_free, [True])

    def test_currency_cache_rates_parses_comma_floats_without_value_error(self):
        with mock.patch.object(
            currency,
            "_load_persisted_fx_cache",
            return_value={"fetched_at": 1000.0, "rates": {"USD": "92,45", "EUR": 100.5}},
        ):
            rates, is_fresh = currency._get_cached_rates(now_ts=1050.0, ttl_seconds=3600)
        self.assertTrue(is_fresh)
        self.assertEqual(rates["USD"], 92.45)
        self.assertEqual(rates["EUR"], 100.5)
        self.assertEqual(rates["RUB"], 1.0)

    def test_currency_negative_cache_skips_failed_providers_for_60s(self):
        call_count = [0]

        def failing_getter(*args, **kwargs):
            call_count[0] += 1
            raise requests.RequestException("provider unreachable")

        currency.reset_memory_cache()
        t0 = 1000.0
        res1 = currency.refresh_fx_rates(now_ts=t0, http_get=failing_getter)
        self.assertIsNone(res1)
        first_calls = call_count[0]
        self.assertGreater(first_calls, 0)

        res2 = currency.refresh_fx_rates(now_ts=t0 + 30.0, http_get=failing_getter)
        self.assertIsNone(res2)
        self.assertEqual(call_count[0], first_calls)

        currency.reset_memory_cache()
        res3 = currency.refresh_fx_rates(now_ts=t0 + 35.0, http_get=failing_getter)
        self.assertIsNone(res3)
        self.assertGreater(call_count[0], first_calls)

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
                            config_loader=lambda: {},
                        )
                        self.assertAlmostEqual(rate, 88.5)
                        self.assertTrue(is_stale)
                    elapsed = time.monotonic() - t_start
                    self.assertLess(elapsed, 0.5)

                    self.assertTrue(fetch_started.wait(timeout=2.0))
                    acquired = currency._REFRESH_LOCK.acquire(blocking=False)
                    self.assertTrue(acquired)
                    if acquired:
                        currency._REFRESH_LOCK.release()
                finally:
                    allow_finish.set()
                    rt.join_background_threads(timeout=3.0)

                self.assertEqual(len(fetch_calls), 1)
                rate, is_stale = currency.get_rate_to_rub_with_status(
                    "USD",
                    now_ts=2005.0,
                    ttl_seconds=600,
                    http_get=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should use fresh cache")),
                    config_loader=lambda: {},
                )
                self.assertAlmostEqual(rate, 93.0)
                self.assertFalse(is_stale)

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
                        config_loader=lambda: {},
                        wait_timeout=0.05,
                    )
                    elapsed = time.monotonic() - t_start
                    self.assertIsNone(rate)
                    self.assertLess(elapsed, 0.5)

                    self.assertTrue(fetch_started.wait(timeout=2.0))
                    acquired = currency._REFRESH_LOCK.acquire(blocking=False)
                    self.assertTrue(acquired)
                    if acquired:
                        currency._REFRESH_LOCK.release()
                finally:
                    allow_finish.set()
                    rt.join_background_threads(timeout=3.0)

                cached_rate = currency.get_rate_to_rub(
                    "USD",
                    now_ts=3005.0,
                    allow_network=False,
                    config_loader=lambda: {},
                )
                self.assertAlmostEqual(cached_rate, 95.0)


if __name__ == "__main__":
    unittest.main()
