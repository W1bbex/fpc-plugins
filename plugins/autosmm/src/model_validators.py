"""Domain, URL, and progress validation helpers shared across AutoSMM models."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import SplitResult, urlparse, urlsplit


def coerce_safe_int(value: Any) -> int | None:
    """Parse an integer value safely, rejecting booleans and empty/invalid inputs."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            float_val = float(text.replace(",", "."))
        except ValueError:
            return None
        if float_val != float_val or float_val in (float("inf"), float("-inf")):
            return None
        return int(float_val)


def normalize_allowed_domain(domain_value: Any) -> str:
    """Normalize a user-supplied domain or URL string into a lowercase host."""
    raw_value = str(domain_value or "").strip().lower()
    if not raw_value:
        return ""
    raw_value = raw_value.replace("\\", "/")
    if "://" in raw_value:
        try:
            parsed = urlparse(raw_value)
        except ValueError:
            return ""
        raw_value = parsed.hostname or ""
    else:
        raw_value = raw_value.split("/", 1)[0]
        raw_value = raw_value.split("?", 1)[0]
        raw_value = raw_value.split("#", 1)[0]
    raw_value = raw_value.split(":", 1)[0].strip().strip(".")
    if raw_value.startswith("www."):
        raw_value = raw_value[4:]
    return raw_value


def _sanitize_raw_url_string(raw_url: Any) -> str:
    """Strip whitespace/markdown wrapper and prepend https scheme if missing."""
    raw_value = str(raw_url or "").strip()
    if not raw_value:
        raise ValueError("ссылка или домен не должны быть пустыми")

    markdown_match = re.match(r"^\[[^\]]+\]\(([^)]+)\)$", raw_value)
    if markdown_match:
        raw_value = markdown_match.group(1).strip()

    raw_value = raw_value.replace("\\", "/").strip()
    if raw_value.startswith("//"):
        raw_value = f"https:{raw_value}"

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", raw_value):
        raw_value = f"https://{raw_value.lstrip('/')}"
    return raw_value


def _extract_and_validate_port(parts: SplitResult, authority: str) -> int | None:
    """Validate port syntax and bounds in authority."""
    if authority.startswith("["):
        if "]:" in authority:
            port_str = authority.split("]:", 1)[1]
            if not port_str.isdigit():
                raise ValueError("некорректный порт")
    elif ":" in authority:
        _, port_str = authority.split(":", 1)
        if not port_str.isdigit():
            raise ValueError("некорректный порт")

    try:
        port = parts.port
    except ValueError as ex:
        raise ValueError("некорректный порт") from ex
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("некорректный порт")
    return port


def _extract_and_validate_hostname(parts: SplitResult) -> str:
    """Extract the hostname. urlsplit already validates bracketed IPv6 addresses."""
    hostname = str(getattr(parts, "hostname", None) or "").strip().strip(".").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    if not hostname:
        raise ValueError("не удалось распознать домен")
    if ":" not in hostname and (not re.fullmatch(r"[a-z0-9.-]+", hostname) or ".." in hostname):
        raise ValueError("некорректный домен")
    return hostname


def _parse_and_validate_url_parts(raw_url: Any) -> tuple[str, int | None]:
    """Parse raw URL string, strip markdown/slashes, enforce HTTP/HTTPS, and extract hostname and port."""
    raw_value = _sanitize_raw_url_string(raw_url)
    parts = urlsplit(raw_value)
    if str(parts.scheme or "").lower() not in ("http", "https"):
        raise ValueError("поддерживаются только HTTP/HTTPS ссылки")

    if not parts.netloc and parts.path:
        parts = urlsplit(f"https://{str(parts.path).lstrip('/')}")

    raw_netloc = str(parts.netloc or "").strip()
    if "@" in raw_netloc:
        raise ValueError("некорректный домен")

    port = _extract_and_validate_port(parts, raw_netloc)
    hostname = _extract_and_validate_hostname(parts)
    return hostname, port


def normalize_api_url(raw_url: Any) -> str:
    """Validate the URL syntax and normalize it to an HTTPS panel API endpoint."""
    hostname, port = _parse_and_validate_url_parts(raw_url)
    if hostname == "vingboost.ru" and port in (None, 443):
        # The legacy host redirects with 301, which drops the POST form body.
        hostname, port = "vingboost.com", None
    canonical_host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        canonical_host = f"{canonical_host}:{port}"
    return f"https://{canonical_host}/api/v2"


def is_plausible_allowed_domain(domain_value: Any) -> bool:
    """Validate that a normalized domain string is a syntactically valid hostname."""
    domain = str(domain_value or "").strip().lower()
    if not domain or " " in domain or ".." in domain:
        return False
    if len(domain) > 253 or "." not in domain:
        return False
    for label in domain.split("."):
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not re.fullmatch(r"[a-z0-9-]+", label):
            return False
    return True


def _resolve_total_quantity(rec: Mapping[str, Any]) -> int:
    fallback_total: int | None = None
    for key in ("total_quantity", "quantity", "real_amount", "order_amount"):
        parsed = coerce_safe_int(rec.get(key))
        if parsed is None:
            continue
        if parsed > 0:
            return parsed
        if fallback_total is None:
            fallback_total = parsed
    return fallback_total if fallback_total is not None else 0


def extract_progress_values(order_record: Mapping[str, Any] | None) -> dict[str, int]:
    """Compute consistent total/done/left/progress_percent counters for an order."""
    rec = order_record or {}
    total = _resolve_total_quantity(rec)
    done = coerce_safe_int(rec.get("done_quantity"))
    left = coerce_safe_int(rec.get("left_quantity"))
    if left is None:
        left = coerce_safe_int(rec.get("remains"))
    if total > 0 and left is not None and (done is None or (done == 0 and left < total)):
        done = max(0, total - max(0, left))
    if left is None and total > 0 and done is not None:
        left = max(0, total - max(0, done))
    if done is None:
        done = 0
    if left is None:
        left = max(0, total - done) if total > 0 else 0
    progress_percent = int(max(0, min(100, round((done / total) * 100)))) if total > 0 else 0
    return {
        "total_quantity": total,
        "done_quantity": done,
        "left_quantity": left,
        "progress_percent": progress_percent,
    }
