import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.storage import defaults


class DefaultsTests:
    def test_default_configuration_is_complete_and_independent(self):
        first = defaults.create_default_config()
        second = defaults.create_default_config()
        first["lot_mapping"]["lot_1"] = {"service_id": 1}
        assert second["lot_mapping"] == {}
        assert not defaults.ensure_config_defaults(second)

    def test_custom_buyer_template_survives_defaults_migration(self):
        config = defaults.create_default_config()
        config["messages"]["after_payment"] = "Моё сообщение"
        defaults.ensure_config_defaults(config)
        assert config["messages"]["after_payment"] == "Моё сообщение"
