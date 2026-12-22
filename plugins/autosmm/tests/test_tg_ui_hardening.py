import sys
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent


class _FakeMarkup:
    def __init__(self, row_width=3):
        self.row_width = row_width
        self.keyboard = []

    def add(self, *buttons):
        for btn in buttons:
            self.keyboard.append([btn])

    def row(self, *buttons):
        self.keyboard.append(list(buttons))


class _FakeButton:
    def __init__(self, text, callback_data=None, url=None):
        self.text = text
        self.callback_data = callback_data
        self.url = url


_INSTALLED_STUB_KEYS = []


def _ensure_telebot_stubs() -> None:
    if "telebot" in sys.modules:
        return
    try:
        import telebot  # noqa: F401
        return
    except ImportError:
        pass
    telebot_mod = types.ModuleType("telebot")
    telebot_types_mod = types.ModuleType("telebot.types")
    telebot_types_mod.InlineKeyboardMarkup = _FakeMarkup
    telebot_types_mod.InlineKeyboardButton = _FakeButton
    telebot_types_mod.CallbackQuery = object
    telebot_types_mod.Message = object
    telebot_mod.types = telebot_types_mod
    sys.modules["telebot"] = telebot_mod
    sys.modules["telebot.types"] = telebot_types_mod
    _INSTALLED_STUB_KEYS.extend(["telebot", "telebot.types"])


_ensure_telebot_stubs()
sys.path.insert(0, str(ROOT))

from src import runtime as rt  # noqa: E402
from src.storage import storage  # noqa: E402
from src.tg import analytics as tg_analytics  # noqa: E402


def teardown_module() -> None:
    for key in _INSTALLED_STUB_KEYS:
        sys.modules.pop(key, None)


def _make_fake_bot():
    calls = {"answers": [], "messages": [], "edits": [], "documents": []}

    class _FakeBot:
        def answer_callback_query(self, call_id, text=None):
            calls["answers"].append((call_id, text))

        def send_message(self, chat_id, text, **kwargs):
            calls["messages"].append((chat_id, text, kwargs))
            return types.SimpleNamespace(message_id=901)

        def edit_message_text(self, text, chat_id, message_id, **kwargs):
            calls["edits"].append((chat_id, message_id, text, kwargs))
            return types.SimpleNamespace(message_id=message_id)

        def send_document(self, chat_id, document, **kwargs):
            data = document.read() if hasattr(document, "read") else document
            calls["documents"].append((chat_id, data, kwargs))

        def clear_step_handler_by_chat_id(self, chat_id):
            pass

    return _FakeBot(), calls


def _make_call(chat_id=1001, message_id=55, user_id=77, data=""):
    return types.SimpleNamespace(
        id="cb-1",
        data=data,
        from_user=types.SimpleNamespace(id=user_id, username="seller"),
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=chat_id), message_id=message_id),
    )



class TgUiHardeningTests:
    def test_html_helper_renders_zero_and_skips_none(self):
        from src.tg import common as tg_common

        assert tg_common.h(0) == "0"
        assert tg_common.h(None) == ""

    def test_message_not_modified_error_is_suppressed_without_duplicate_send(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import common as tg_common

        class _NotModifiedExc(Exception):
            pass

        sent = []
        fake_bot = SimpleNamespace(
            edit_message_text=mock.MagicMock(
                side_effect=_NotModifiedExc("Bad Request: message is not modified")
            ),
            send_message=lambda *a, **kw: sent.append((a, kw)),
        )
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            res = tg_common.safe_edit_message_text("hello", 10, 20)
            assert res is None
            assert sent == []

            call = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data="asmm:stats_7d",
            )
            with (
                mock.patch.object(tg_analytics, "safe_answer_callback"),
                mock.patch.object(tg_analytics.analytics, "format_analytics", return_value="<b>0</b>"),
            ):
                tg_analytics.analytics_period(call)
            assert sent == []
        finally:
            rt.STATE.bot = orig_bot

    def test_guarded_step_handler_blocks_different_user_in_group_chat(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import common as tg_common

        registered = []
        invoked = []

        fake_bot = SimpleNamespace(
            register_next_step_handler=lambda msg, fn: registered.append(fn)
        )
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = fake_bot
            prompt_msg = SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=5)
            with mock.patch.object(tg_common, "is_authorized_tg_user", return_value=True):
                tg_common.register_guarded_step_handler(
                    prompt_msg,
                    lambda msg: invoked.append(msg.from_user.id),
                    expected_user_id=1001,
                )
                assert len(registered) == 1
                wrong_user_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=-100),
                    from_user=SimpleNamespace(id=2002),
                    text="hijack",
                )
                right_user_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=-100),
                    from_user=SimpleNamespace(id=1001),
                    text="ok",
                )
                registered[0](wrong_user_msg)
                assert invoked == []
                registered[-1](right_user_msg)
                assert invoked == [1001]
        finally:
            rt.STATE.bot = orig_bot

    def test_non_text_media_and_invalid_numeric_inputs_do_not_crash(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import lot_editor as tg_lot_editor
        from src.tg import panels as tg_panels
        from src.tg import settings as tg_settings
        from src.tg import templates as tg_templates

        sent = []
        fake_bot = SimpleNamespace(
            send_message=lambda cid, txt, **kw: sent.append(txt),
            clear_step_handler_by_chat_id=lambda cid: None,
            register_next_step_handler=lambda *a, **kw: None,
        )
        orig_bot = rt.STATE.bot
        orig_lot_states = dict(rt.UI.lot_input_states)
        orig_ui_states = dict(rt.UI.ui_input_states)
        try:
            rt.STATE.bot = fake_bot
            rt.UI.lot_input_states.clear()
            rt.UI.ui_input_states.clear()
            media_msg = SimpleNamespace(
                chat=SimpleNamespace(id=555),
                from_user=SimpleNamespace(id=42),
                text=None,
                message_id=9,
            )
            with mock.patch.object(tg_lot_editor, "load_config", return_value={"lot_mapping": {}, "services": {}}):
                tg_lot_editor.process_new_lot_id_step(media_msg)
                assert tg_lot_editor._parse_int_or_repeat(media_msg, "err", min_value=1) is None
                zero_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=555),
                    from_user=SimpleNamespace(id=42),
                    text="0",
                    message_id=10,
                )
                neg_msg = SimpleNamespace(
                    chat=SimpleNamespace(id=555),
                    from_user=SimpleNamespace(id=42),
                    text="-5",
                    message_id=11,
                )
                assert tg_lot_editor._parse_int_or_repeat(zero_msg, "err", min_value=1) is None
                assert tg_lot_editor._parse_int_or_repeat(neg_msg, "err", min_value=1) is None

            with mock.patch.object(tg_panels, "load_config", return_value={"services": {"1": {}}}):
                tg_panels.process_apiurl_change(media_msg, 1)
            tg_settings.process_add_website(media_msg)
            tg_templates.process_template_text_change(media_msg, "after_payment")
            assert len(sent) >= 1
        finally:
            rt.STATE.bot = orig_bot
            rt.UI.lot_input_states.clear()
            rt.UI.lot_input_states.update(orig_lot_states)
            rt.UI.ui_input_states.clear()
            rt.UI.ui_input_states.update(orig_ui_states)

    def test_apply_lot_field_update_preserves_target_after_reindex(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import lot_editor as tg_lot_editor

        cfg = {
            "lot_mapping": {
                "lot_3": {"funpay_name": "Target", "id_yslygi": 10},
                "lot_1": {"funpay_name": "First", "id_yslygi": 5},
            },
            "services": {},
        }
        opened = []

        def _reindex(target_cfg, **_kwargs):
            lot_mapping = target_cfg["lot_mapping"]
            target = lot_mapping["lot_3"]
            first = lot_mapping["lot_1"]
            lot_mapping.clear()
            lot_mapping["lot_1"] = first
            lot_mapping["lot_2"] = target

        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = SimpleNamespace(send_message=lambda *a, **kw: None)
            msg = SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="99")
            with (
                mock.patch.object(tg_lot_editor, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_editor, "reindex_lots", side_effect=_reindex),
                mock.patch.object(tg_lot_editor, "show_lot_card", side_effect=lambda cid, lk, **kw: opened.append(lk)),
            ):
                tg_lot_editor._apply_lot_field_update(msg, "lot_3", "id_yslygi", 99, "ok")
            assert opened == ["lot_2"]
        finally:
            rt.STATE.bot = orig_bot

    def test_cycle_link_fmt_preserves_search_back_callback_and_long_website_callbacks_fit_64_bytes(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import lot_card as tg_lot_card
        from src.tg import lot_editor as tg_lot_editor
        from src.tg import settings as tg_settings
        from src.tg import websites as tg_websites

        long_domain = ("very-long-subdomain-part-" * 3) + "example.com"
        cfg = {
            "lot_mapping": {"lot_1": {"funpay_name": "L", "id_yslygi": 1, "link_format": "full"}},
            "services": {},
            "allowed_websites": [long_domain],
        }
        edited_markups = []
        fake_bot = SimpleNamespace(
            edit_message_text=lambda txt, cid, mid, **kw: edited_markups.append(kw.get("reply_markup")),
            send_message=lambda cid, txt, **kw: edited_markups.append(kw.get("reply_markup")),
            clear_step_handler_by_chat_id=lambda cid: None,
        )
        orig_bot = rt.STATE.bot
        orig_tokens = dict(rt.UI.callback_tokens)
        orig_card_ctx = dict(rt.UI.lot_card_context)
        try:
            rt.STATE.bot = fake_bot
            rt.UI.lot_card_context[10] = {
                "lot_key": "lot_1",
                "back_callback": "asmm:search_results_back",
                "back_label": "◀️ Назад",
            }
            fmt_rev = tg_lot_editor.lot_mapping_revision(cfg["lot_mapping"])
            call_fmt = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data=f"asmm:cycle_link_fmt_lot_1:{fmt_rev}",
            )
            rendered_back = []
            with (
                mock.patch.object(tg_lot_editor, "safe_answer_callback"),
                mock.patch.object(tg_lot_card, "load_config", return_value=cfg),
                mock.patch.object(tg_lot_card, "save_config"),
                mock.patch.object(
                    tg_lot_card,
                    "show_lot_card",
                    side_effect=lambda c, lk, mid=None, **kw: rendered_back.append(kw.get("back_callback")),
                ),
            ):
                tg_lot_editor.cycle_link_fmt_callback(call_fmt)
            assert rendered_back == ["asmm:search_results_back"]

            call_sites = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data="asmm:show_allowed_websites_list",
            )
            with (
                mock.patch.object(tg_websites, "safe_answer_callback"),
                mock.patch.object(tg_websites, "load_valid_links", return_value=list(cfg["allowed_websites"])),
            ):
                tg_settings.show_allowed_websites_list(call_sites)

            markup = edited_markups[-1]
            delete_cb = None
            for row in getattr(markup, "keyboard", []):
                for btn in row:
                    cb = getattr(btn, "callback_data", "") or ""
                    assert len(cb.encode("utf-8")) <= 64
                    if cb.startswith("asmm:delete_website_"):
                        delete_cb = cb
            assert delete_cb is not None

            call_prompt = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data=delete_cb,
            )
            with (
                mock.patch.object(tg_websites, "safe_answer_callback"),
                mock.patch.object(tg_websites, "load_valid_links", return_value=list(cfg["allowed_websites"])),
            ):
                tg_settings.remove_website_prompt(call_prompt)
            confirm_cb = None
            for row in getattr(edited_markups[-1], "keyboard", []):
                for btn in row:
                    cb = getattr(btn, "callback_data", "") or ""
                    assert len(cb.encode("utf-8")) <= 64
                    if cb.startswith("asmm:confirm_delete_website_"):
                        confirm_cb = cb
            assert confirm_cb is not None

            call_confirm = SimpleNamespace(
                message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                from_user=SimpleNamespace(id=42),
                data=confirm_cb,
            )
            saved_links = []
            with (
                mock.patch.object(tg_websites, "safe_answer_callback"),
                mock.patch.object(tg_websites, "load_valid_links", return_value=list(cfg["allowed_websites"])),
                mock.patch.object(
                    tg_websites,
                    "save_valid_links",
                    side_effect=lambda links: saved_links.append(list(links)) or True,
                ),
            ):
                tg_settings.confirm_delete_website_callback(call_confirm)
            assert saved_links == [[]]
        finally:
            rt.STATE.bot = orig_bot
            rt.UI.callback_tokens.clear()
            rt.UI.callback_tokens.update(orig_tokens)
            rt.UI.lot_card_context.clear()
            rt.UI.lot_card_context.update(orig_card_ctx)

    def test_panels_accept_local_urls_skip_placeholder_and_parse_comma_balance(self):


        from src.core import panel_http
        from src.tg import panels as tg_panels

        for local_url in (
            "https://127.0.0.1/api/v2",
            "https://192.168.1.10/api/v2",
            "https://[::1]:8443/api/v2",
            "https://panel.local/api/v2",
        ):
            assert tg_panels.normalize_api_url(local_url) == local_url

        cfg = {
            "services": {
                "1": {"api_url": "https://example.com/api/v2", "api_key": "YOUR_API_KEY"},
                "2": {"api_url": "https://panel.local/api/v2", "api_key": "LIVEKEY123"},
            }
        }
        tg_panels._invalidate_balance_cache()
        with (
            mock.patch.object(
                panel_http.requests,
                "post",
                return_value=mock.MagicMock(
                    status_code=200,
                    json=lambda: {"balance": "123,45", "currency": ""},
                ),
            ) as post_mock,
        ):
            _updated, combined_text = tg_panels.core_panel_balances.refresh_panel_balances_sync(
                cfg,
                timeout=6,
                force=False,
                max_age_seconds=tg_panels.PANEL_BALANCE_CACHE_TTL_SECONDS,
            )
            assert post_mock.call_count == 1
            assert "частично недоступно" in combined_text

            payload_real = tg_panels.core_panel_balances.fetch_service_balance_payload(2, cfg["services"]["2"])
            assert payload_real["ok"]
            assert payload_real["currency"] == "RUB"
            assert payload_real["balance_value"] == pytest.approx(123.45, abs=1e-7)

            tg_panels._invalidate_balance_cache()
            _updated, single_text = tg_panels.core_panel_balances.refresh_panel_balances_sync(
                {"services": {"2": cfg["services"]["2"]}},
                timeout=6,
                force=False,
                max_age_seconds=tg_panels.PANEL_BALANCE_CACHE_TTL_SECONDS,
            )
            assert post_mock.call_count == 3
            assert "123.45" in single_text

    def test_invalid_website_repeats_prompt_without_clearing_state(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import settings as tg_settings

        repeated = []
        orig_bot = rt.STATE.bot
        try:
            rt.STATE.bot = SimpleNamespace(
                send_message=lambda *a, **kw: None,
                edit_message_text=lambda *a, **kw: None,
                clear_step_handler_by_chat_id=lambda cid: None,
                register_next_step_handler=lambda *a, **kw: None,
            )
            bad_site_msg = SimpleNamespace(
                chat=SimpleNamespace(id=10),
                from_user=SimpleNamespace(id=42),
                text="not valid!",
            )
            from src.tg import websites as tg_websites

            with (
                mock.patch.object(tg_websites, "load_valid_links", return_value=[]),
                mock.patch.object(
                    tg_websites,
                    "repeat_ui_input_flow",
                    side_effect=lambda *a, **kw: repeated.append(a[1]),
                ),
            ):
                tg_settings.process_add_website(bad_site_msg)
            assert len(repeated) == 1
        finally:
            rt.STATE.bot = orig_bot


    def test_manage_websites_has_no_duplicate_button_and_lots_keyboard_returns_to_lot_settings(self):
        from types import SimpleNamespace

        from src import runtime as rt
        from src.tg import lots as tg_lots
        from src.tg import settings as tg_settings

        orig_bot = rt.STATE.bot
        edited = []

        class _Bot:
            def answer_callback_query(self, *_a, **_kw):
                return None

            def edit_message_text(self, text, chat_id, message_id, **kwargs):
                edited.append((chat_id, message_id, text, kwargs))

        rt.STATE.bot = _Bot()
        try:
            tg_settings.manage_websites(
                SimpleNamespace(
                    id="cb_sites",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                    from_user=SimpleNamespace(id=42),
                )
            )
            assert len(edited) == 1
            kb_sites = edited[0][3]["reply_markup"]
            callbacks = [btn.callback_data for row in kb_sites.keyboard for btn in row]
            assert callbacks.count("asmm:show_allowed_websites_list") == 1
            assert callbacks == [
                    "asmm:show_allowed_websites_list",
                    "asmm:add_website",
                    "asmm:reset_valid_links_prompt",
                    "asmm:misc_settings",
                ]
        finally:
            rt.STATE.bot = orig_bot

        kb_lots = tg_lots.generate_lots_keyboard(0)
        lot_callbacks = [btn.callback_data for row in kb_lots.keyboard for btn in row]
        assert "asmm:lot_settings" in lot_callbacks
        assert "asmm:return_to_settings" not in lot_callbacks


def test_delete_confirmation_rejects_reindexed_lot(monkeypatch):
    from src.tg import lot_editor, lots

    bot, calls = _make_fake_bot()
    monkeypatch.setattr(rt.STATE, "bot", bot)
    storage.save_config({"lot_mapping": {f"lot_{i}": {"name": name} for i, name in enumerate("ABC", start=1)}})
    lot_editor.show_lot_card(1001, "lot_2", message_id=55)
    original_markup = calls["edits"][-1][3]["reply_markup"]
    delete = next(b.callback_data for row in original_markup.keyboard for b in row if b.callback_data.startswith("asmm:delete_one_lot_"))
    lots.delete_one_lot_callback(_make_call(data=delete))
    confirm_markup = calls["edits"][-1][3]["reply_markup"]
    confirm = next(b.callback_data for row in confirm_markup.keyboard for b in row if b.callback_data.startswith("asmm:confirm_delete_one_lot_"))
    assert lots.delete_one_lot(_make_call(), "lot_1")

    lots.confirm_delete_one_lot_callback(_make_call(data=confirm))

    assert [lot["name"] for lot in storage.load_config()["lot_mapping"].values()] == ["B", "C"]



def test_delete_grace_is_scoped_and_not_armed_on_failed_website_delete(monkeypatch):
    from types import SimpleNamespace

    from src.tg import common as tg_common
    from src.tg import websites as tg_websites

    ui = rt.UiCache()
    tg_common.set_delete_confirm_grace(10, 30, scope="website", ui=ui)
    assert tg_common.is_delete_confirm_grace_active(10, scope="website", ui=ui) is True
    assert tg_common.is_delete_confirm_grace_active(10, scope="lot", ui=ui) is False

    # Stale/missing website delete must not arm grace period.
    orig_grace = dict(rt.UI.delete_confirm_grace_until)
    rt.UI.delete_confirm_grace_until.clear()
    try:
        call = SimpleNamespace(
            id="cb-stale",
            data="asmm:confirm_delete_website_missing.example",
            message=SimpleNamespace(chat=SimpleNamespace(id=77), message_id=1),
            from_user=SimpleNamespace(id=42),
        )
        with (
            mock.patch.object(tg_websites, "load_valid_links", return_value=["t.me"]),
            mock.patch.object(tg_websites, "safe_answer_callback"),
            mock.patch.object(tg_websites, "show_allowed_websites_list"),
        ):
            tg_websites.confirm_delete_website_callback(call)
        assert tg_common.is_delete_confirm_grace_active(77, scope="website") is False
    finally:
        rt.UI.delete_confirm_grace_until.clear()
        rt.UI.delete_confirm_grace_until.update(orig_grace)


def test_guarded_step_handler_notifies_when_cancelling_on_slash_command(monkeypatch):
    from types import SimpleNamespace

    from src.tg import common as tg_common

    registered = {}
    sent = []
    fake_bot = SimpleNamespace(
        register_next_step_handler=lambda _msg, fn: registered.__setitem__("fn", fn),
        clear_step_handler_by_chat_id=lambda _cid: None,
        send_message=lambda cid, txt, **kw: sent.append((cid, txt, kw)),
    )
    monkeypatch.setattr(rt.STATE, "bot", fake_bot)
    next_fn = mock.Mock(spec=[])
    with mock.patch.object(tg_common, "is_authorized_tg_user", return_value=True):
        tg_common.register_guarded_step_handler(SimpleNamespace(), next_fn, expected_user_id=42)
        registered["fn"](SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=42), text="/autosmm"))
    next_fn.assert_not_called()
    assert len(sent) == 1
    assert "/autosmm" in sent[0][1]
