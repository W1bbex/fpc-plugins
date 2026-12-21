import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.core import buyer_messages


class BuyerMessageTests:
    def test_template_supports_missing_fields(self):
        message = buyer_messages.render_template("Заказ {order_id_funpay}: {unknown}", {"order_id": "A42"})
        assert "A42" in message
        assert "{unknown}" not in message

    def test_buyer_order_list_displays_order_and_state(self):
        order = {"order_id": "ABC123", "funpay_status": "open", "buyer_flow_state": "waiting_link", "lot_title": "Подписчики"}
        rendered = buyer_messages.format_buyer_smm_orders([order])
        assert "ABC123" in rendered
        assert "Подписчики" in rendered

    def test_message_splits_without_losing_lines(self):
        assert buyer_messages.split_message_by_lines("a\nb\nc", max_lines=2) == ["a\nb", "c"]

    def test_order_reference_matches_case_insensitively(self):
        assert buyer_messages.matches_order_ref("ABC123", "#abc123")
        assert not buyer_messages.matches_order_ref("ABC123", "#abc124")

    def test_template_resolves_legacy_order_id_alias_from_record(self):
        rendered = buyer_messages.render_template(
            "ID={panel_order_id}, legacy={twiboost_id}",
            {"order_id": "FP1", "id_zakaz": 777},
        )
        assert rendered == "ID=777, legacy=777"


class BuyerMessagesFormattingTests:
    def test_zero_created_at_returns_dash_and_zero_numbers_are_preserved(self):
        from src.core import buyer_messages

        assert buyer_messages._format_created_at({"created_at": 0}) == "—"
        assert buyer_messages._format_created_at({"created_at": None}) == "—"

        ctx = buyer_messages._build_template_context(
            order_record={"order_id": "FP-ZERO-1", "summa": 0.0, "amount": 0, "created_at": 0, "service_id": 0},
        )
        assert buyer_messages._format_created_at(ctx) == "—"
        rendered = buyer_messages.render_template(
            "sum={order_price};amt={order_amount};id={order_id_funpay}",
            {"order_id": "FP-ZERO-1", "summa": 0, "amount": 0, "created_at": 0},
        )
        assert rendered == "sum=0;amt=0;id=FP-ZERO-1"

    def test_format_buyer_lot_title_progress_and_status_helpers(self):
        assert buyer_messages.format_buyer_lot_title({"lot_title": "Telegram, подписчики без списаний"}) == "Telegram — подписчики без списаний"
        assert buyer_messages.format_buyer_lot_title({"lot_title": "Instagram ⭐ лайки"}) == "Instagram — лайки"
        assert buyer_messages.format_buyer_lot_title({"lot_title": "Обычный лот"}) == "Обычный лот"
        assert len(buyer_messages.format_buyer_lot_title({"lot_title": "X" * 100}, max_len=20)) <= 20
        assert buyer_messages._human_funpay_status("open") == "оплачен"
        assert buyer_messages._human_funpay_status("refunded") == "возврат"
        assert buyer_messages._human_funpay_status("unknown") == "неизвестно"
        assert buyer_messages.format_buyer_progress({"total_quantity": 100, "done_quantity": 25}) == "25/100"
        assert buyer_messages.format_buyer_progress({"total_quantity": 0}) == "ожидается"

