"""Keep scraper sign-in details out of messages, logs and saved files.

ScreenScraper and TheGamesDB take the account as query parameters, and
ScreenScraper's answers repeat them in every media URL. :func:`redact` masks
them in text, :func:`strip_login` takes them out of a URL that is kept, and
:func:`add_screenscraper_login` puts them back for the request itself.

Standard library only.
"""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import quote, quote_plus, urlencode, urlsplit

LOGIN_KEYS = ("devid", "devpassword", "ssid", "sspassword", "apikey")
_PASSWORD_KEYS = ("devpassword", "sspassword", "apikey")
# The devid and devpassword SpinDoctor ships. Everyone has them, and seeing the
# devid in a log tells a user that they have no developer pair of their own.
BUNDLED_LOGIN = "SpinDoctor"
_LOGIN_QUERY_RE = re.compile(
    r"(?i)(?:(?<=[?&])(devid|ssid)|\b(" + "|".join(_PASSWORD_KEYS) + r"))=([^&\s'\"#)]*)"
)


def _spellings(value: Any) -> set:
    """*value* as it is and percent-encoded, as URLs carry it."""
    value = str(value)
    return {value, quote(value, safe=""), quote_plus(value)}


def redact(text: str, params: Optional[dict] = None) -> str:
    """Mask sign-in details in *text*: query-string values, plus the passwords in *params*.

    Request URLs carry secrets percent-encoded, so a password such as
    ``a+b&c`` appears as ``a%2Bb%26c``; both forms are replaced.
    """
    def _mask(m) -> str:
        key = m.group(1) or m.group(2)
        if key.lower() == "devid" and m.group(3) == BUNDLED_LOGIN:
            return m.group(0)
        return f"{key}=***"

    for key in _PASSWORD_KEYS:
        value = (params or {}).get(key)
        if value and value != BUNDLED_LOGIN:
            for form in _spellings(value):
                text = text.replace(form, "***")
    return _LOGIN_QUERY_RE.sub(_mask, text)


def has_login(text: str) -> bool:
    """Whether a URL somewhere in *text* carries sign-in details."""
    return _LOGIN_QUERY_RE.search(text) is not None


def strip_login(value: Any, params: Optional[dict] = None) -> Any:
    """*value* with the sign-in parameters taken out of every URL in it.

    *value* is a URL, or parsed JSON (dicts and lists are walked). *params*
    are the details that were sent: a password the server repeats unencoded
    can hold a ``&`` itself, which would leave its second half behind.
    """
    if isinstance(value, dict):
        return {k: strip_login(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_login(v, params) for v in value]
    if not isinstance(value, str) or "://" not in value or not has_login(value):
        return value
    for key in LOGIN_KEYS:
        for form in _spellings((params or {}).get(key) or ""):
            if form:
                value = value.replace(f"{key}={form}", f"{key}=")
    head, _, query = value.partition("?")
    query, hash_mark, fragment = query.partition("#")
    kept = [part for part in query.split("&")
            if part.partition("=")[0].lower() not in LOGIN_KEYS]
    return head + ("?" + "&".join(kept) if kept else "") + hash_mark + fragment


def screenscraper_login(config: Any) -> dict:
    """The ScreenScraper account in *config*, as the API's query parameters."""
    return {
        "devid": getattr(config, "screenscraper_devid", "") or BUNDLED_LOGIN,
        "devpassword": getattr(config, "screenscraper_devpassword", "") or BUNDLED_LOGIN,
        "ssid": getattr(config, "screenscraper_user", ""),
        "sspassword": getattr(config, "screenscraper_pass", ""),
    }


def add_screenscraper_login(url: str, params: dict) -> str:
    """*url* with the sign-in *params* when it is a ScreenScraper API address, else unchanged."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not (host == "screenscraper.fr" or host.endswith(".screenscraper.fr")) \
            or not parts.path.startswith("/api"):
        return url
    url = strip_login(url)
    login = urlencode({k: v for k, v in params.items() if k in LOGIN_KEYS and v})
    if not login:
        return url
    return f"{url}{'&' if '?' in url else '?'}{login}"
