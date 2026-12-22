from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlparse

from ..models import (
    is_plausible_allowed_domain as _is_plausible_allowed_domain,
)
from ..models import (
    normalize_allowed_domain as _normalize_allowed_domain,
)
from ..storage.storage import load_valid_links

logger = logging.getLogger("FPC.autosmm")


def _extract_username_from_text(text: str) -> str | None:
    t = str(text or "").strip()
    if not t:
        return None
    if "://" in t or "/" in t:
        try:
            parsed = urlparse(t if "://" in t else f"https://{t}")
            path = parsed.path.strip("/")
            parts = [p for p in path.split("/") if p]
            if parts:
                candidate = parts[-1].lstrip("@")
                if re.fullmatch(r"[A-Za-z0-9_.-]{2,64}", candidate):
                    return candidate
        except ValueError as exc:
            logger.debug(f"Invalid URL while extracting username '{t[:60]}': {exc}")
    if t.startswith("@"):
        candidate = t.lstrip("@").strip()
        if re.fullmatch(r"[A-Za-z0-9_.-]{2,64}", candidate):
            return candidate
    if re.fullmatch(r"[A-Za-z0-9_.-]{2,64}", t):
        return t
    return None

_PLATFORM_URL_RULES: tuple[tuple[str, str], ...] = (
    (r"\b(?:youtube|ютуб)\b", "https://www.youtube.com/@{uname}"),
    (r"\b(?:twitch|твич)\b", "https://www.twitch.tv/{uname}"),
    (r"\b(?:телеграм|тг|telegram)\b", "https://t.me/{uname}"),
    (r"инст|instagram", "https://instagram.com/{uname}"),
    (r"\b(?:тик[ -]?ток|tiktok)\b", "https://www.tiktok.com/@{uname}"),
    (r"\b(?:вк|vk)\b", "https://vk.com/{uname}"),
)

_NON_USERNAME_TOKENS = frozenset(
    {
        "!смм", "!ссылка", "!отмена", "!команды", "!помощь",
        "чек", "рефилл", "статус", "ок", "да", "нет",
        "wait", "thanks", "thank", "please", "pls", "thx", "hello", "hi", "hey",
        "bye", "yes", "no", "ok", "okay", "okey", "sure", "fine", "good", "great",
        "done", "help", "cancel", "stop", "start", "retry", "check", "refill",
        "status", "link", "order", "admin", "support", "seller", "sorry", "oops",
        "moment", "second", "hold", "later", "soon", "why", "what", "when",
        "where", "who", "how", "ready", "confirm", "change", "reset", "pause",
        "resume", "send", "sent", "skip", "next", "back", "test", "none", "null",
        "true", "false",
    }
)


def _format_full_url_for_lot(target: str, lot_data: dict[str, Any]) -> str:
    if not (target.startswith("@") or ("/" not in target and "://" not in target)):
        return target
    uname = _extract_username_from_text(target)
    if not uname:
        return target
    lot_name = str(lot_data.get("name") or "").lower()
    for pattern, template in _PLATFORM_URL_RULES:
        if re.search(pattern, lot_name):
            return template.format(uname=uname)
    return target


def format_target_for_panel(target: str, lot_data: dict[str, Any] | None) -> str:
    """Convert buyer target into the link format expected by the target SMM panel lot."""
    if not isinstance(lot_data, dict):
        return target
    fmt = lot_data.get("link_format", "as_is")
    if fmt == "clean_username":
        return _extract_username_from_text(target) or target
    if fmt == "username_at":
        uname = _extract_username_from_text(target)
        return f"@{uname}" if uname else target
    if fmt == "full_url":
        return _format_full_url_for_lot(target, lot_data)
    return target


ZERO_WIDTH_INVISIBLE_CHARS = {
    ord("\u200b"): None,
    ord("\u200c"): None,
    ord("\u200d"): None,
    ord("\u2060"): None,
    ord("\ufeff"): None,
    ord("\u180e"): None,
    ord("\u200e"): None,
    ord("\u200f"): None,
    ord("\u202a"): None,
    ord("\u202b"): None,
    ord("\u202c"): None,
    ord("\u202d"): None,
    ord("\u202e"): None,
}
INVALID_LINK_SCHEME_TEXT = """❌ Отправьте ссылку (начинающуюся с https://) или юзернейм (@username)."""
INVALID_LINK_DOMAIN_TEXT = """❌ Ссылка не принята.

Домен этой ссылки не разрешён продавцом.

Проверьте ссылку и отправьте её ещё раз.
Если ссылка верная — напишите продавцу."""
BUYER_LINK_RE = re.compile(r"(https?://\S+)", re.IGNORECASE)
BUYER_CONFIRM_YES_WORDS = {"+", "да", "подтвердить", "подтверждаю", "ок", "окей", "го", "давай", "запускай", "верно", "правильно", "всё верно", "все верно"}
BUYER_CONFIRM_NO_WORDS = {"-", "нет", "изменить", "сменить", "другая ссылка"}
BUYER_USERNAME_RE = re.compile(r"(?:^|\s)(@[A-Za-z0-9_.-]{2,64})\b")

def normalize_incoming_text(text: Any) -> str:
    value = str(text or "")
    value = value.translate(ZERO_WIDTH_INVISIBLE_CHARS)
    return value.strip()


def _is_domain_like_bare_token(token: Any) -> bool:
    cand = str(token or "").strip().lower().strip(".")
    if not cand or "@" in cand or "://" in cand or "/" in cand:
        return False
    if cand.startswith("www.") and "." in cand[4:]:
        return True
    if "." not in cand:
        return False
    if _is_plausible_allowed_domain(cand):
        return True
    return bool(re.fullmatch(r"[a-z0-9_.-]+\.[a-z]{2,24}", cand))


def _extract_allowed_domain_path(text: str, allowed_domains: Callable[[], Iterable[str]]) -> str | None:
    for allowed_domain in allowed_domains():
        domain = _normalize_allowed_domain(allowed_domain)
        if not domain:
            continue
        m_dom = re.search(f"(?i)(?:^|\\s)({re.escape(domain)}/\\S+)", text)
        if m_dom:
            cand = m_dom.group(1).strip().rstrip(".,!?;:)\"'>")
            return f"https://{cand}"
    return None


def _extract_bare_username_token(text: str) -> str | None:
    words = text.split()
    if len(words) != 1:
        return None
    token = words[0].strip().strip("\"'")
    lowered = token.lower()
    if lowered in BUYER_CONFIRM_YES_WORDS or lowered in BUYER_CONFIRM_NO_WORDS or lowered in _NON_USERNAME_TOKENS:
        return None
    if re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", token) and not token.isdigit() and not _is_domain_like_bare_token(token):
        return token
    return None


def _links_extract_buyer_target(text_value: Any, *, allowed_domains: Callable[[], Iterable[str]]) -> str | None:
    text = normalize_incoming_text(text_value)
    if not text:
        return None
    m_url = BUYER_LINK_RE.search(text)
    if m_url:
        cand = m_url.group(1).strip().rstrip(".,!?;:)\"'>")
        if "://" in cand:
            scheme, rest = cand.split("://", 1)
            cand = f"{scheme.lower()}://{rest}"
        return cand
    domain_path = _extract_allowed_domain_path(text, allowed_domains)
    if domain_path:
        return domain_path
    m_user = BUYER_USERNAME_RE.search(text)
    if m_user:
        return m_user.group(1).strip()
    return _extract_bare_username_token(text)


def _links_is_valid_link(link: str, *, allowed_domains: Callable[[], Iterable[str]]) -> tuple[bool, str]:
    raw_link = str(link or '').strip()
    if raw_link.lower().startswith('https://'):
        raw_link = 'https://' + raw_link[8:]
    else:
        return (False, INVALID_LINK_SCHEME_TEXT)
    if '\\' in raw_link:
        return (False, '❌ Некорректный формат ссылки.')
    try:
        parsed = urlparse(raw_link)
    except ValueError:
        return (False, '❌ Не удалось прочитать ссылку.')
    if '@' in (parsed.netloc or ''):
        return (False, '❌ Некорректный формат ссылки.')
    hostname = (parsed.hostname or '').strip().lower().strip('.')
    if hostname.startswith('www.'):
        hostname = hostname[4:]
    if not hostname or not _is_plausible_allowed_domain(hostname):
        return (False, '❌ Не удалось определить домен ссылки.')
    for allowed_domain in allowed_domains():
        domain = _normalize_allowed_domain(allowed_domain)
        if not domain:
            continue
        if hostname == domain or hostname.endswith('.' + domain):
            return (True, f'✅ Ссылка корректна ({domain}).')
    return (False, INVALID_LINK_DOMAIN_TEXT)


def _links_extract_http_link(text_value: Any, *, allowed_domains: Callable[[], Iterable[str]]) -> str | None:
    return _links_extract_buyer_target(text_value, allowed_domains=allowed_domains)


def _links_looks_like_link_without_https(text_value: Any, *, allowed_domains: Callable[[], Iterable[str]]) -> bool:
    text = str(text_value or '').strip()
    if not text or _links_extract_buyer_target(text, allowed_domains=allowed_domains):
        return False
    if re.search('(?i)\\bwww\\.[a-z0-9.-]+\\.[a-z]{2,}\\S*', text):
        return True
    if re.search('(?i)\\b[a-z0-9-]+(?:\\.[a-z0-9-]+)+/\\S*', text):
        return True
    words = text.split()
    if len(words) == 1 and _is_domain_like_bare_token(words[0].strip().strip('"\'')):
        return True
    return False


def _links_is_valid_buyer_target(target: str, *, allowed_domains: Callable[[], Iterable[str]]) -> tuple[bool, str]:
    target = str(target or '').strip()
    if not target:
        return (False, '❌ Укажите ссылку или юзернейм.')
    if target.lower().startswith('https://'):
        return _links_is_valid_link('https://' + target[8:], allowed_domains=allowed_domains)
    if target.startswith('@'):
        uname = target[1:].strip()
        if not re.fullmatch('[A-Za-z0-9_.-]{2,64}', uname):
            return (False, '❌ Некорректный формат юзернейма. Разрешены латинские буквы, цифры и символы _ . -')
        return (True, '✅ Юзернейм корректен.')
    if re.fullmatch('[A-Za-z0-9_.-]{3,64}', target):
        if _is_domain_like_bare_token(target):
            return (False, INVALID_LINK_SCHEME_TEXT)
        return (True, '✅ Юзернейм корректен.')
    return (False, '❌ Ссылка или юзернейм не приняты. Отправьте ссылку (https://...) или юзернейм (@channel).')


def _default_allowed_domains() -> list[str]:
    """Load persisted allowed domains from storage."""
    return load_valid_links()


def extract_buyer_target(text_value: Any) -> str | None:
    return _links_extract_buyer_target(text_value, allowed_domains=_default_allowed_domains)


def extract_http_link(text_value: Any) -> str | None:
    return _links_extract_http_link(text_value, allowed_domains=_default_allowed_domains)


def looks_like_link_without_https(text_value: Any) -> bool:
    return _links_looks_like_link_without_https(text_value, allowed_domains=_default_allowed_domains)


def is_valid_buyer_target(target: str) -> tuple[bool, str]:
    return _links_is_valid_buyer_target(target, allowed_domains=_default_allowed_domains)
