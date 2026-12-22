import sys
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import runtime as rt
from src.services import telemetry
from src.storage import storage


class _FakeResponse:
    def __init__(self, status_code=200, json_payload=None):
        self.status_code = status_code
        self._json_payload = json_payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        if isinstance(self._json_payload, Exception):
            raise self._json_payload
        return self._json_payload


class TelemetryIdentityTests:
    def test_identity_uses_supplied_fallback_without_plugin_global(self):
        fallback = SimpleNamespace(account=SimpleNamespace(username="Example", id=123))
        username, user_id, source = telemetry._telemetry_get_funpay_identity(None, fallback=fallback)
        assert (username, user_id) == ("example", "123")
        assert source == "account"

    def test_identifier_is_stable_and_has_expected_format(self):
        first = telemetry.build_anonymous_install_id("Example", "123")
        assert first == telemetry.build_anonymous_install_id("example", "123")
        assert telemetry._looks_like_anonymous_install_id(first)

    def test_identifier_requires_both_fields(self):
        with pytest.raises(ValueError):
            telemetry.build_anonymous_install_id("", "123")

    def test_concurrent_telemetry_state_updates_preserve_unrelated_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                storage.save_autosmm_state({"telemetry_consent": True})
                errors = []

                def writer(idx: int) -> None:
                    try:
                        telemetry._set_telemetry_state_fields(**{f"k_{idx}": idx})
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=writer, args=(i,)) for i in range(15)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

                assert errors == []
                state = storage.load_autosmm_state()
                assert state.get("telemetry_consent")
                for i in range(15):
                    assert state.get(f"k_{i}") == i

    def test_ping_targets_w1bbex_api_and_checks_http_and_json_ok(self):
        assert telemetry.TELEMETRY_URL == "https://api.w1bbex.ru/v1/autosmm/telemetry"
        cardinal = SimpleNamespace(account=SimpleNamespace(username="SellerOne", id=987654))
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            with mock.patch.object(rt.PATHS, "db_path", str(db_path)):
                telemetry.set_telemetry_consent(True)
                with mock.patch("src.services.telemetry.requests.post", return_value=_FakeResponse(404, {})) as post_mock:
                    telemetry._send_telemetry_ping_background(cardinal)
                    assert post_mock.call_args.args[0] == "https://api.w1bbex.ru/v1/autosmm/telemetry"
                    state = storage.load_autosmm_state()
                    assert state.get("telemetry_last_ping_ok_at") is None
                    assert "404" in str(state.get("telemetry_last_ping_error"))

                with mock.patch(
                    "src.services.telemetry.requests.post",
                    return_value=_FakeResponse(200, {"ok": False, "error": "bad_payload"}),
                ):
                    telemetry._send_telemetry_ping_background(cardinal)
                    state = storage.load_autosmm_state()
                    assert state.get("telemetry_last_ping_ok_at") is None
                    assert "bad_payload" in str(state.get("telemetry_last_ping_error"))

                with mock.patch(
                    "src.services.telemetry.requests.post",
                    return_value=_FakeResponse(200, {"ok": True}),
                ):
                    telemetry._send_telemetry_ping_background(cardinal)
                    state = storage.load_autosmm_state()
                    assert state.get("telemetry_last_ping_ok_at")
                    assert state.get("telemetry_last_ping_error") is None

    def test_guest_mode_lasts_seven_days_and_notifies_at_48h_and_12h(self):
        base_dt = datetime(2025, 1, 1, 12, 0, 0)
        sent_messages = []

        class _FakeBot:
            def send_message(self, chat_id, text, **kwargs):
                sent_messages.append((chat_id, text, kwargs))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg_path = Path(tmp) / "auto_lots.json"
            bak_path = Path(tmp) / "auto_lots.json.bak"
            cfg_path.write_text('{"lot_mapping": {}}', encoding="utf-8")
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.STATE, "bot", _FakeBot()),
            ):
                activated = telemetry.activate_telemetry_guest_7d(chat_id=5050, now_dt=base_dt)
                assert activated
                assert not telemetry.activate_telemetry_guest_7d(chat_id=5050, now_dt=base_dt)

                state = storage.load_autosmm_state()
                assert state.get("telemetry_guest_chat_id") == 5050
                assert state.get("telemetry_guest_until") == (base_dt + timedelta(days=7)).isoformat(timespec="seconds")

                # >48h remaining: silent
                assert telemetry.maybe_notify_telemetry_guest_expiring(now_dt=base_dt + timedelta(days=4, hours=23)) is None
                assert len(sent_messages) == 0

                # <=48h remaining: fires 48h warning once
                t_47h = base_dt + timedelta(days=5, hours=1)
                assert telemetry.maybe_notify_telemetry_guest_expiring(now_dt=t_47h) == "48h"
                assert telemetry.maybe_notify_telemetry_guest_expiring(now_dt=t_47h + timedelta(hours=2)) is None
                assert len(sent_messages) == 1
                assert sent_messages[0][0] == 5050
                assert "1д 23ч" in sent_messages[0][1]

                # <=12h remaining: fires urgent 12h warning once
                t_11h = base_dt + timedelta(days=6, hours=13)
                assert telemetry.maybe_notify_telemetry_guest_expiring(now_dt=t_11h) == "12h"
                assert telemetry.maybe_notify_telemetry_guest_expiring(now_dt=t_11h + timedelta(hours=1)) is None
                assert len(sent_messages) == 2
                assert "менее чем через 12 часов" in sent_messages[1][1]
                assert "11ч" in sent_messages[1][1]

    def test_guest_expiry_retries_after_send_error_and_skips_48h_when_already_under_12h(self):
        base_dt = datetime(2025, 1, 1, 12, 0, 0)
        attempts = []

        class _FlakyBot:
            def __init__(self):
                self.fail_next = True

            def send_message(self, chat_id, text, **kwargs):
                attempts.append((chat_id, text))
                if self.fail_next:
                    raise RuntimeError("telegram timeout")

        flaky_bot = _FlakyBot()
        cardinal = SimpleNamespace(telegram=SimpleNamespace(authorized_users={777888: {}}, bot=flaky_bot))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg_path = Path(tmp) / "auto_lots.json"
            bak_path = Path(tmp) / "auto_lots.json.bak"
            cfg_path.write_text('{"lot_mapping": {}}', encoding="utf-8")
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.STATE, "bot", None),
            ):
                telemetry.activate_telemetry_guest_7d(now_dt=base_dt)
                t_10h = base_dt + timedelta(days=6, hours=14)

                # First attempt fails: warning must not be marked sent
                assert telemetry.maybe_notify_telemetry_guest_expiring(cardinal, now_dt=t_10h) is None
                state = storage.load_autosmm_state()
                assert state.get("telemetry_guest_warn_12h_sent_at") is None

                # Retry succeeds: sends 12h warning and suppresses delayed 48h warning
                flaky_bot.fail_next = False
                assert telemetry.maybe_notify_telemetry_guest_expiring(cardinal, now_dt=t_10h) == "12h"
                assert telemetry.maybe_notify_telemetry_guest_expiring(cardinal, now_dt=t_10h + timedelta(minutes=30)) is None
                assert len(attempts) == 2
                assert attempts[-1][0] == 777888
                state = storage.load_autosmm_state()
                assert state.get("telemetry_guest_warn_48h_sent_at")
                assert state.get("telemetry_guest_warn_12h_sent_at")

    def test_telemetry_disabled_flag_short_circuits_gate_pings_warnings_and_menu(self):
        from src.tg import settings as tg_settings

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "autosmm.db"
            cfg_path = Path(tmp) / "auto_lots.json"
            bak_path = Path(tmp) / "auto_lots.json.bak"
            cfg_path.write_text('{"lot_mapping": {}, "services": {}}', encoding="utf-8")
            sent_messages = []

            class _FakeBot:
                def send_message(self, chat_id, text, **kwargs):
                    sent_messages.append((chat_id, text, kwargs))
                    return SimpleNamespace(message_id=1)

                def edit_message_text(self, text, chat_id, message_id, **kwargs):
                    sent_messages.append((chat_id, text, kwargs))
                    return SimpleNamespace(message_id=message_id)

            cardinal = SimpleNamespace(account=SimpleNamespace(username="SellerOne", id=987654))
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
                mock.patch.object(rt.STATE, "bot", _FakeBot()),
                mock.patch.object(telemetry, "TELEMETRY_ENABLED", False),
                mock.patch("src.services.telemetry.requests.post") as post_mock,
            ):
                base_dt = datetime(2025, 1, 1, 12, 0, 0)
                telemetry.activate_telemetry_guest_7d(chat_id=5050, now_dt=base_dt)
                assert telemetry.telemetry_gate_allows_menu()
                assert telemetry.maybe_notify_telemetry_guest_expiring(
                        cardinal,
                        now_dt=base_dt + timedelta(days=6, hours=14),
                    ) is None
                telemetry.maybe_send_telemetry_ping(cardinal, force=True)
                telemetry._send_telemetry_ping_background(cardinal)
                post_mock.assert_not_called()

                with mock.patch.object(tg_settings, "remember_telemetry_chat_id") as remember_mock:
                    tg_settings._open_main_settings_menu(999001)
                    remember_mock.assert_not_called()

                text_value, _ = tg_settings.build_main_menu_text_and_kb(storage.load_config())
                assert "Гостевой режим" not in text_value

    def test_identity_helpers_guest_formatting_and_state_edge_paths(self):
        assert telemetry._looks_like_funpay_username("") is False
        assert telemetry._looks_like_funpay_username("a" * 65) is False
        assert telemetry._looks_like_funpay_username("<invalid>") is False
        assert telemetry._looks_like_funpay_username("valid_user") is True

        assert telemetry._safe_get_identity_field(None, "id") is None
        assert telemetry._safe_get_identity_field({"id": 1234}, "id") == 1234
        assert telemetry._safe_get_identity_field(SimpleNamespace(id=lambda: 1), "id") is None

        class _BoomAttr:
            @property
            def id(self):
                raise RuntimeError("boom")

        assert telemetry._safe_get_identity_field(_BoomAttr(), "id") is None
        assert telemetry._extract_identity_pair_from_obj(None, "src") is None
        assert telemetry._extract_identity_pair_from_obj({"username": "only_name"}, "src") is None
        pair = telemetry._extract_identity_pair_from_obj({"username": "Seller", "id": 123456}, "account")
        assert pair == {"source": "account", "username": "seller", "user_id": "123456"}

        assert telemetry._parse_autosmm_dt("") is None
        assert telemetry._parse_autosmm_dt("invalid") is None
        assert telemetry._parse_autosmm_dt("2025-01-01T12:00:00.123456") is not None
        assert telemetry._parse_autosmm_dt("2025-01-01T12:00:00+00:00") is not None

        assert telemetry.format_telemetry_guest_remaining(3600) == "1ч"
        assert telemetry.format_telemetry_guest_remaining(3660) == "1ч 1мин"
        assert telemetry.format_telemetry_guest_remaining(300) == "5мин"
        assert telemetry.format_telemetry_guest_remaining(2 * 86400) == "2д"

        with pytest.raises(ValueError):
            telemetry.build_anonymous_install_id("", "12345")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "telemetry_edge.db"
            cfg_path = Path(tmp) / "auto_lots.json"
            bak_path = Path(tmp) / "auto_lots.json.bak"
            cfg_path.write_text("{}", encoding="utf-8")
            with (
                mock.patch.object(rt.PATHS, "db_path", str(db_path)),
                mock.patch.object(rt.PATHS, "config_path", str(cfg_path)),
                mock.patch.object(rt.PATHS, "config_bak_path", str(bak_path)),
            ):
                telemetry.remember_telemetry_chat_id(None)
                telemetry.remember_telemetry_chat_id("bad")
                telemetry.remember_telemetry_chat_id(4242)
                telemetry.remember_telemetry_chat_id(4242)
                assert storage.load_autosmm_state()["telemetry_guest_chat_id"] == 4242

                telemetry.set_telemetry_consent(True)
                assert telemetry.telemetry_consent_accepted() is True
                assert telemetry.activate_telemetry_guest_7d() is True
                assert telemetry.maybe_notify_telemetry_guest_expiring() is None

                telemetry.set_telemetry_consent(False)
                assert telemetry.get_telemetry_consent_state() is False
                assert telemetry.get_telemetry_guest_remaining_seconds() is None
                assert telemetry.telemetry_guest_active() is False

                storage.update_state_fields(telemetry_identity_hash="not-a-hash")
                fake_c = SimpleNamespace(account=SimpleNamespace(username="shop", id=987654))
                install_id = telemetry.get_anonymous_install_id(fake_c)
                assert len(install_id) == 16
                assert telemetry._telemetry_get_funpay_identity(None, fallback=SimpleNamespace(account=None)) == ("", "", "unavailable")

                # Aware ISO timestamp compares cleanly against naive datetime.now()
                aware_dt = telemetry._parse_autosmm_dt("2030-01-01T12:00:00+00:00")
                assert aware_dt is not None and aware_dt.tzinfo is None
                remaining = telemetry.get_telemetry_guest_remaining_seconds(
                    {"telemetry_guest_until": "2030-01-01T12:00:00+00:00"},
                    now_dt=datetime(2030, 1, 1, 11, 0, 0),
                )
                assert remaining is not None

                # Revoked consent cancels outbound telemetry ping before requests.post
                telemetry.set_telemetry_consent(False)
                with mock.patch("src.services.telemetry.requests.post") as post_mock:
                    telemetry._send_telemetry_ping_background(fake_c)
                    post_mock.assert_not_called()
