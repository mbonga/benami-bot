"""Нормализация доменов и проверка ссылок по белому списку."""

import ipaddress
import re
from urllib.parse import urlsplit

_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}>\"'"


def _normalize_hostname(host: str) -> str | None:
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return None
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if len(ascii_host) > 253 or "." not in ascii_host:
        return None
    labels = ascii_host.split(".")
    if any(not _LABEL_RE.fullmatch(label) for label in labels):
        return None
    try:
        ipaddress.ip_address(ascii_host)
        return None
    except ValueError:
        pass
    return ascii_host


def normalize_domain(value: str) -> str | None:
    """Привести домен или URL к виду example.com (IDN — в punycode)."""
    raw = (value or "").strip().strip("<>")
    if not raw:
        return None
    candidate = raw if "://" in raw else "//" + raw
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        return None
    return _normalize_hostname(host or "")


def url_host(url: str) -> str | None:
    """Хост http(s)-ссылки или None для неподходящей/невалидной ссылки."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    return _normalize_hostname(parsed.hostname or "")


def clean_url(url: str) -> str:
    return (url or "").strip().rstrip(_TRAILING)


def extract_urls(text: str, entities) -> list[str]:
    urls = []
    for entity in entities or []:
        if entity.type == "text_link" and getattr(entity, "url", None):
            urls.append(entity.url)
        elif entity.type == "url":
            urls.append(text[entity.offset:entity.offset + entity.length])
    urls.extend(_URL_RE.findall(text or ""))
    return urls


def host_allowed(host: str, domains) -> bool:
    """Домен разрешает себя целиком и все поддомены."""
    return any(host == domain or host.endswith("." + domain) for domain in domains)
