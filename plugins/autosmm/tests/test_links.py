import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.core import links
from src.models import is_plausible_allowed_domain, normalize_allowed_domain


class LinksTests:
    def test_target_and_domain_allowlist_without_plugin_module(self):
        def domains():
            return ["t.me"]
        assert links._links_extract_buyer_target("https://t.me/channel", allowed_domains=domains) == "https://t.me/channel"
        assert links._links_is_valid_link("https://t.me/channel", allowed_domains=domains)[0]
        assert not links._links_is_valid_link("https://t.me.attacker.example/channel", allowed_domains=domains)[0]
        assert links._links_is_valid_buyer_target("@channel", allowed_domains=domains)[0]
        assert not links._links_is_valid_buyer_target("@bad!", allowed_domains=domains)[0]
        assert links._links_extract_http_link("https://t.me/channel", allowed_domains=domains) == "https://t.me/channel"

    def test_domain_normalization_and_validation(self):
        assert normalize_allowed_domain("https://www.Example.com/a") == "example.com"
        assert is_plausible_allowed_domain("example.com")
        assert not is_plausible_allowed_domain("example..com")

    def test_target_format_depends_on_lot(self):
        assert links.format_target_for_panel("@channel", {"name": "Telegram", "link_format": "full_url"}) == "https://t.me/channel"
        assert links.format_target_for_panel("https://t.me/channel", {"link_format": "username_at"}) == "@channel"

    def test_full_links_use_the_lot_platform(self):
        targets = {
            "YouTube просмотры": "https://www.youtube.com/@channel",
            "Twitch подписчики": "https://www.twitch.tv/channel",
            "ТикТок лайки": "https://www.tiktok.com/@channel",
            "Неизвестная платформа": "@channel",
        }
        for title, expected in targets.items():
            result = links.format_target_for_panel("@channel", {"name": title, "link_format": "full_url"})
            assert result == expected, title


class LinksNormalizationTests:
    def test_mixed_case_url_schemes_are_normalized_and_accepted(self):
        from src import models

        def allowed():
            return ["t.me"]
        extracted = links._links_extract_buyer_target("Https://t.me/my_channel", allowed_domains=allowed)
        assert extracted == "https://t.me/my_channel"
        ok_link, _msg_link = links._links_is_valid_link("HTTPS://T.ME/my_channel", allowed_domains=allowed)
        assert ok_link
        ok_target, _msg_target = links._links_is_valid_buyer_target("Https://t.me/my_channel", allowed_domains=allowed)
        assert ok_target
        assert models.normalize_allowed_domain("https://[::bad") == ""

    def test_backslash_urls_and_unplausible_hosts_are_rejected(self):
        def allowed():
            return ["t.me", "t.me..evil", "localhost"]
        ok_backslash, _msg = links._links_is_valid_link("https://t.me\\@evil.example/ch", allowed_domains=allowed)
        assert not ok_backslash
        ok_localhost, _msg_local = links._links_is_valid_link("https://localhost/ch", allowed_domains=allowed)
        assert not ok_localhost
        ok_dots, _msg_dots = links._links_is_valid_link("https://t.me..evil/ch", allowed_domains=allowed)
        assert not ok_dots

    def test_bare_domains_do_not_bypass_link_validation(self):
        def domains():
            return ["t.me"]
        assert links._links_extract_buyer_target("evil.com", allowed_domains=domains) is None
        assert links._links_extract_buyer_target("www.evil.com", allowed_domains=domains) is None
        assert links._links_looks_like_link_without_https("evil.com", allowed_domains=domains)

        ok_domain, _ = links._links_is_valid_buyer_target("evil.com", allowed_domains=domains)
        assert not ok_domain

        ok_handle, _ = links._links_is_valid_buyer_target("@john.doe", allowed_domains=domains)
        assert ok_handle

        extracted_allowed = links._links_extract_buyer_target("t.me/channel", allowed_domains=domains)
        assert extracted_allowed == "https://t.me/channel"
        assert links._links_is_valid_buyer_target(extracted_allowed, allowed_domains=domains)[0]

    def test_english_stop_words_http_scheme_and_userinfo_are_rejected(self):
        def domains():
            return ["t.me"]

        for word in ("wait", "thanks", "please", "hello"):
            assert links._links_extract_buyer_target(word, allowed_domains=domains) is None

        extracted_http = links._links_extract_buyer_target("http://t.me/channel", allowed_domains=domains)
        assert extracted_http == "http://t.me/channel"
        ok_http, _ = links._links_is_valid_link(extracted_http, allowed_domains=domains)
        assert not ok_http
        ok_http_target, _ = links._links_is_valid_buyer_target(extracted_http, allowed_domains=domains)
        assert not ok_http_target

        ok_userinfo, _ = links._links_is_valid_link("https://user:pass@t.me/channel", allowed_domains=domains)
        assert not ok_userinfo
        ok_at_host, _ = links._links_is_valid_link("https://t.me@evil.example/channel", allowed_domains=domains)
        assert not ok_at_host

