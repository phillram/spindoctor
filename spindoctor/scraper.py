"""Metadata scraping from ScreenScraper and TheGamesDB."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urljoin

import requests

from . import cache as _json_cache
from ._net import make_session, request_get
from ._redact import LOGIN_KEYS, redact as _redact_text, screenscraper_login, strip_login
from ._utils import atomic_write_bytes
from .config import (
    CONFIG_DIR, SCREENSCRAPER_API, THEGAMESDB_API, Config, get_game_override,
    get_system_overrides, load_config,
)
from .romutils import normalize, similarity


METADATA_CACHE_DIR = CONFIG_DIR / "metadata_cache"
SCRAPER_LOG_PATH = CONFIG_DIR / "scraper.log"


# ─── debug logging ────────────────────────────────────────────────────────────
#
# A dedicated logger writes every ScreenScraper / TheGamesDB request and the
# first slice of its response to ``~/.spindoctor/scraper.log``. The point is to
# unstick "verify returns 403 and the dialog says nothing useful" debugging
# without having to teach a cabinet owner to run Wireshark — the upstream JSON
# error body usually names the failing field ("Erreur de login", "Invalid API
# Key", rate-limit notice) and that gets surfaced in both the file and the UI
# dialog. Sign-in details are masked (``_redact``) before any log line is
# written.

scraper_logger = logging.getLogger("spindoctor.scraper")
scraper_logger.setLevel(logging.DEBUG)
_LOG_HANDLER_INSTALLED = False

# Historical placeholder devid values shipped by SpinDoctor that were
# never registered with ScreenScraper. ``verify_screenscraper`` uses
# this set to recognize a 403 caused by missing dev credentials so the
# error message can say where developer credentials come from rather than
# leave them suspecting their own user/password. ScreenScraper refuses
# them even on calls that need no user login (``systemesListe.php``
# answers "Erreur de login : Verifier vos identifiants developpeur !").
_SCREENSCRAPER_PLACEHOLDER_DEVIDS = frozenset({"SpinDoctor", ""})

# Where ScreenScraper's API page sends developers for their devid /
# devpassword ("contactez-nous via le forum pour présenter votre logiciel
# et obtenir vos identifiants"). A member account from the sign-up page
# (membreinscription.php) is only the user login, never a developer pair.
SCREENSCRAPER_DEVELOPER_REQUEST_URL = "https://www.screenscraper.fr/forumsujets.php?frub=12&numpage=0"


def _install_scraper_log_handler() -> None:
    """Attach the rotating file handler once per process.

    Idempotent — every verify click otherwise stacks another handler and the
    file balloons. Failures (config dir on a read-only mount, permission
    denied) are swallowed: logging is diagnostic, never load-bearing.
    """
    global _LOG_HANDLER_INSTALLED
    if _LOG_HANDLER_INSTALLED:
        return
    try:
        SCRAPER_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            SCRAPER_LOG_PATH, maxBytes=512_000, backupCount=2, encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s",
        ))
        handler.setLevel(logging.DEBUG)
        scraper_logger.addHandler(handler)
        scraper_logger.propagate = False
    except OSError:
        pass
    _LOG_HANDLER_INSTALLED = True


def _redact_params(params: Optional[dict]) -> dict:
    """Return a copy of *params* with sign-in details replaced by ``***``."""
    if not params:
        return {}
    return {
        k: ("***" if k in LOGIN_KEYS and v not in ("", None)
            and not (k == "devid" and v in _SCREENSCRAPER_PLACEHOLDER_DEVIDS) else v)
        for k, v in params.items()
    }


def _as_dict(value: object) -> dict:
    """Return *value* when it is a dict, else an empty dict.

    TheGamesDB runs on PHP, and ``json_encode`` writes an empty
    associative array as ``[]`` rather than ``{}``. So an id-keyed map
    such as ``include.boxart.data`` arrives as a **list** whenever the
    matched games have no boxart at all — and ``.get()`` on a list
    raises ``AttributeError``. Every keyed lookup into a TheGamesDB
    payload goes through here so an empty map reads as "nothing here"
    instead of crashing the run.
    """
    return value if isinstance(value, dict) else {}


def _raise_if_ss_error(data: dict) -> None:
    """Raise MetadataError if the ScreenScraper JSON body signals an API-level
    error (quota exceeded, auth failure, server issue).  SS returns HTTP 200
    even for these conditions; the error is signaled via an ``"erreur"`` key
    at the top level or inside ``response``."""
    data = _as_dict(data)
    err = data.get("erreur") or _as_dict(data.get("response")).get("erreur")
    if err:
        raise MetadataError(f"ScreenScraper API error: {err}")


def _raise_if_tgdb_error(data: dict) -> None:
    """Raise MetadataError if the TheGamesDB JSON body signals an auth or
    API-level error.  TGDB returns HTTP 200 for auth failures and signals the
    problem via a top-level ``"code"`` field (401 / 403) rather than an HTTP
    status code.  Quota exhaustion uses proper HTTP 429 and is already caught
    by ``raise_for_status()``, so we only need to handle the in-band cases."""
    data = _as_dict(data)
    code = data.get("code")
    if code and code not in (200, None):
        status = data.get("status") or ""
        raise MetadataError(f"TheGamesDB API error (code {code}): {status}")


def _redact_error_str(error: BaseException, params: Optional[dict]) -> str:
    """Scrub sensitive param values out of an exception string.

    When DNS fails, urllib3 embeds the full URL (including query params) in
    the MaxRetryError / NameResolutionError message text. ``str(error)``
    would expose sspassword / devpassword / apikey verbatim even though
    ``_redact_params`` already cleaned the params dict. This replaces every
    known-secret literal value with ``***`` before the string hits the log.
    """
    return _redact_text(str(error), params)


def _body_snippet(body: str, limit: int = 500) -> str:
    """Compact, single-line slice of a response body for log + dialog use."""
    if not body:
        return ""
    cleaned = " ".join(body.split())
    return cleaned[:limit] + ("\u2026" if len(cleaned) > limit else "")


def _log_http(
    label: str,
    method: str,
    url: str,
    params: Optional[dict],
    status: Optional[int],
    body: str,
    *,
    error: Optional[BaseException] = None,
) -> None:
    """Write a one-line request summary + body snippet on error.

    ``label`` is the human-readable call site (e.g. ``"screenscraper.verify"``).
    Errors (network failures with no response) log the exception text; HTTP
    status >= 400 dumps the first slice of the body so the upstream message
    survives. Healthy 2xx calls just log the URL + status to keep the file
    skim-friendly.
    """
    _install_scraper_log_handler()
    redacted = _redact_params(params)
    if error is not None:
        scraper_logger.error("%s %s %s params=%s — %s",
                             label, method, url, redacted,
                             _redact_error_str(error, params))
        return
    size = len(body or "")
    scraper_logger.info("%s %s %s params=%s → HTTP %s (%d bytes)",
                        label, method, url, redacted, status, size)
    if status is not None and (status >= 400 or status == 0):
        scraper_logger.debug("%s body: %s", label,
                             _body_snippet(_redact_text(body or "", params)))


def _failure_with_body(message: str, body: str) -> str:
    """Compose ``message`` with a parenthetical raw-body hint when present."""
    snippet = _body_snippet(body, limit=300)
    return f"{message} (raw: {snippet})" if snippet else message


def _api_failure(
    label: str,
    error: BaseException,
    resp: requests.Response,
    params: Optional[dict],
) -> str:
    """Compose a fetch/search failure message that keeps the response body.

    Both APIs answer HTTP 200 with a plain-text body for auth, quota and
    maintenance conditions. ``resp.json()`` then fails with "Expecting
    value: line 1 column 1 (char 0)", which names nothing the user can
    act on — the body is the part that says whether the credentials, the
    quota or the service is the problem, so it travels with the message.
    The snippet is redacted: this message reaches the console, and users
    paste console output into bug reports.
    """
    detail = _redact_error_str(error, params)
    snippet = _body_snippet(_redact_text(resp.text or "", params), limit=300)
    body_hint = f"raw: {snippet}" if snippet else "empty response body"
    return f"{label}: {detail} (HTTP {resp.status_code}, {body_hint})"


# ScreenScraper system IDs — lowercase HyperSpin name / common alias → SS id.
# ScreenScraper splits DOS/legacy PC (id=135) from PC Windows/exe (id=138).
# "pc" defaults to DOS/legacy; "pc games"/"windows"/"steam" default to Win.
# Full list sourced from ScreenScraper /api2/systemesListe.php (249 systems).
SCREENSCRAPER_SYSTEMS: dict[str, int] = {
    "32x": 19,
    "3do": 29,
    "3ds": 17,
    "acorn archimedes": 84,
    "acorn electron": 85,
    "adam": 89,
    "amiga": 64,
    "amiga cd32": 130,
    "amiga cdtv": 129,
    "amstrad cpc": 65,
    "apple ii": 86,
    "apple iigs": 86,
    "apple mac os": 146,
    "arcade": 75,
    "arcadia 2001": 94,
    "archimedes": 84,
    "astrocade": 44,
    "atari 2600": 26,
    "atari 5200": 40,
    "atari 7800": 41,
    "atari 8-bit": 43,
    "atari 8bit": 43,
    "atari jaguar": 27,
    "atari lynx": 28,
    "atari st": 42,
    "atomiswave": 53,
    "bally astrocade": 44,
    "bandai wonderswan": 45,
    "bandai wonderswan color": 46,
    "c64": 66,
    "capcom play system": 6,
    "capcom play system 2": 7,
    "capcom play system 3": 8,
    "capcom play system ii": 7,
    "capcom play system iii": 8,
    "cd-i": 133,
    "channel f": 80,
    "coleco adam": 89,
    "colecovision": 48,
    "commodore 128": 66,
    "commodore 16 & plus4": 99,
    "commodore 64": 66,
    "commodore amiga": 64,
    "commodore amiga cd32": 130,
    "commodore cdtv": 129,
    "commodore vic-20": 73,
    "cougar boy": 90,
    "cpc": 65,
    "cps1": 6,
    "cps2": 7,
    "creatronic mega duck": 90,
    "daphne": 49,
    "dreamcast": 23,
    "ds": 15,
    "electron": 85,
    "emerson arcadia 2001": 94,
    "fairchild channel f": 80,
    "family computer disk system": 106,
    "final burn alpha": 75,
    "fm towns": 253,
    "fujitsu fm towns": 253,
    "future pinball": 199,
    "game boy": 9,
    "game boy advance": 12,
    "game boy color": 10,
    "game gear": 21,
    "game.com": 121,
    "gameboy": 9,
    "gamecube": 13,
    "gamepark 32": 101,
    "gba": 12,
    "gbc": 10,
    "gce vectrex": 102,
    "genesis": 1,
    "gp32": 101,
    "hbmame": 75,
    "hikaru": 258,
    "intellivision": 115,
    "jaguar": 27,
    "lynx": 28,
    "mac os": 146,
    "magnavox odyssey 2": 104,
    "magnavox odyssey2": 104,
    "mame": 75,
    "master system": 2,
    "mattel intellivision": 115,
    "mega cd": 20,
    "mega drive": 1,
    "mega duck": 90,
    "mega-cd": 20,
    "megadrive": 1,
    "megadrive 32x": 19,
    "microsoft ms-dos": 135,
    "microsoft msx": 113,
    "microsoft msx2": 116,
    "microsoft windows 3.x": 136,
    "microsoft xbox": 32,
    "microsoft xbox 360": 33,
    "microsoft xbox one": 34,
    "misfit mame": 75,
    "model 2": 54,
    "model 3": 55,
    "msx": 113,
    "msx2": 116,
    "n-gage": 30,
    "n64": 14,
    "naomi": 56,
    "naomi 2": 230,
    "naomi gd-rom": 227,
    "nds": 15,
    "nec pc engine": 31,
    "nec pc engine-cd": 114,
    "nec pc-fx": 72,
    "nec supergrafx": 105,
    "nec turbografx-16": 31,
    "nec turbografx-cd": 114,
    "neo geo": 142,
    "neo-geo": 142,
    "neo-geo cd": 70,
    "neo-geo mvs": 68,
    "neo-geo pocket": 25,
    "neo-geo pocket color": 82,
    "neogeo": 142,
    "nes": 3,
    "nintendo 3ds": 17,
    "nintendo 64": 14,
    "nintendo 64dd": 122,
    "nintendo ds": 15,
    "nintendo entertainment system": 3,
    "nintendo famicom": 3,
    "nintendo famicom disk system": 106,
    "nintendo game boy": 9,
    "nintendo game boy advance": 12,
    "nintendo game boy color": 10,
    "nintendo gamecube": 13,
    "nintendo satellaview": 107,
    "nintendo super famicom": 4,
    "nintendo super game boy": 127,
    "nintendo switch": 225,
    "nintendo switch 2": 296,
    "nintendo virtual boy": 11,
    "nintendo wii": 16,
    "nintendo wii u": 18,
    "nokia n-gage": 30,
    "nokia n-gage 2.0": 30,
    "openbor": 214,
    "panasonic 3do": 29,
    # ScreenScraper 135=PC DOS/legacy, 138=PC Win/exe. "pc" → DOS, rest → Win.
    "pc": 135,
    "pc dos": 135,
    "pc engine": 31,
    "pc engine cd-rom": 114,
    "pc engine supergrafx": 105,
    "pc games": 138,
    "pc win3.xx": 136,
    "pc windows": 138,
    "pc-fx": 72,
    "philips cd-i": 133,
    "philips videopac plus g7400": 104,
    "pico-8": 234,
    "pinball fx2": 143,
    "pinball fx3": 201,
    "playstation": 57,
    "playstation 2": 58,
    "playstation 3": 59,
    "playstation 5": 284,
    "playstation minis": 172,
    "playstation vita": 62,
    "plus/4": 99,
    "ps vita": 62,
    "ps1": 57,
    "ps2": 58,
    "ps3": 59,
    "psp": 61,
    "psp minis": 172,
    "psx": 57,
    "sammy atomiswave": 53,
    "satellaview": 107,
    "saturn": 22,
    "scummvm": 123,
    "sega 32x": 19,
    "sega cd": 20,
    "sega dreamcast": 23,
    "sega game gear": 21,
    "sega genesis": 1,
    "sega hikaru": 258,
    "sega master system": 2,
    "sega model 2": 54,
    "sega model 3": 55,
    "sega naomi": 56,
    "sega naomi 2": 230,
    "sega naomi gd-rom": 227,
    "sega pico": 250,
    "sega saturn": 22,
    "sega sg-1000": 109,
    "segacd": 20,
    "sg-1000": 109,
    "sharp x68000": 79,
    "sinclair zx spectrum": 76,
    "snes": 4,
    "snk neo geo": 142,
    "snk neo geo cd": 70,
    "snk neo geo mvs": 68,
    "snk neo geo pocket": 25,
    "snk neo geo pocket color": 82,
    "sony playstation": 57,
    "sony playstation 2": 58,
    "sony playstation 3": 59,
    "sony playstation 5": 284,
    "sony playstation minis": 172,
    "sony playstation vita": 62,
    "sony ps vita": 62,
    "sony psp": 61,
    "sony psp minis": 172,
    "steam": 138,
    "steam games": 138,
    "super game boy": 127,
    "super nintendo": 4,
    "super nintendo entertainment system": 4,
    "super nintendo msu-1": 210,
    "switch": 225,
    "switch 2": 296,
    "taito g-net": 299,
    "tandy trs-80 color computer": 144,
    "teknoparrot": 269,
    "thomson mo/to": 141,
    "tiger game.com": 121,
    "trs-80 color computer": 144,
    "turbografx": 31,
    "turbografx-16": 31,
    "vectrex": 102,
    "vic-20": 73,
    "videopac g7000": 104,
    "virtual boy": 11,
    "visual pinball": 198,
    "watara supervision": 207,
    "wii": 16,
    "wii u": 18,
    "windows": 138,
    "windows games": 138,
    "wonderswan": 45,
    "wonderswan color": 46,
    "x68000": 79,
    "xbox": 32,
    "xbox 360": 33,
    "xbox one": 34,
    "zx spectrum": 76,
}

# TheGamesDB platform IDs — verified against /v1/Platforms endpoint 2026-06-14.
# Full list (153 platforms); lowercase name / common alias → TGDB platform id.
THEGAMESDB_PLATFORMS: dict[str, int] = {
    "32x": 33,
    "3do": 25,
    "3ds": 4912,
    "acorn archimedes": 4944,
    "acorn atom": 5014,
    "acorn electron": 4954,
    "action max": 4976,
    "amiga": 4911,
    "amiga cd32": 4947,
    "amiga cdtv": 4911,
    "amstrad cpc": 4914,
    "amstrad gx4000": 4999,
    "android": 4916,
    "apf mp-1000": 4969,
    "apple ii": 4942,
    "apple iigs": 4942,
    "apple pippin": 5001,
    "arcade": 23,
    "atari 2600": 22,
    "atari 5200": 26,
    "atari 7800": 27,
    "atari 8-bit": 4943,
    "atari 800": 4943,
    "atari 8bit": 4943,
    "atari jaguar": 28,
    "atari jaguar cd": 29,
    "atari lynx": 4924,
    "atari st": 4937,
    "atari xe": 30,
    "bally astrocade": 4968,
    "bandai tv jack 5000": 4995,
    "bandai wonderswan": 4925,
    "bandai wonderswan color": 4926,
    "bbc bridge companion": 4997,
    "bbc micro": 5013,
    "c64": 40,
    "capcom play system": 23,
    "capcom play system ii": 23,
    "capcom play system iii": 23,
    "casio loopy": 4991,
    "casio pv-1000": 4964,
    "cave": 23,
    "cd-i": 4917,
    "channel f": 4928,
    "coleco telstar arcade": 4970,
    "colecovision": 31,
    "commodore 128": 4946,
    "commodore 16": 5006,
    "commodore 64": 40,
    "commodore amiga cd32": 4947,
    "commodore cdtv": 4911,
    "commodore pet": 5008,
    "commodore plus/4": 5007,
    "commodore vic-20": 4945,
    "cpc": 4914,
    "creatronic mega duck": 4948,
    "daphne": 23,
    "didj": 5012,
    "dragon 32/64": 4952,
    "dreamcast": 16,
    "ds": 8,
    "emerson arcadia 2001": 4963,
    "entex adventure vision": 4974,
    "entex select-a-game": 4973,
    "epoch cassette vision": 4965,
    "epoch super cassette vision": 4966,
    "evercade": 4985,
    "fairchild channel f": 4928,
    "famicom": 7,
    "famicom disk system": 4936,
    "fds": 4936,
    "fm towns": 4932,
    "fm towns marty": 4932,
    "fujitsu fm towns": 4932,
    "fujitsu fm-7": 4978,
    "gakken compact vision": 4962,
    "gamate": 5004,
    "game & watch": 4950,
    "game boy": 4,
    "game boy advance": 5,
    "game boy color": 41,
    "game gear": 20,
    "game wave": 5002,
    "game.com": 4940,
    "gameboy": 4,
    "gamecube": 2,
    "gamepark 32": 5015,
    "gb": 4,
    "gba": 5,
    "gbc": 41,
    "gce vectrex": 4939,
    "genesis": 18,
    "gizmondo": 4992,
    "gp32": 5015,
    "handheld electronic games (lcd)": 4951,
    "hyperscan": 4987,
    "intellivision": 32,
    "interton vc 4000": 4994,
    "ios": 4915,
    "j2me (java platform, micro edition)": 5018,
    "jupiter ace": 5019,
    "konami handheld": 4951,
    "lynx": 4924,
    "mac os": 37,
    "macos": 37,
    "magnavox odyssey 1": 4961,
    "magnavox odyssey 2": 4927,
    "mame": 23,
    "master system": 35,
    "mattel aquarius": 4989,
    "mattel intellivision": 32,
    "mega cd": 21,
    "mega drive": 18,
    "mega duck": 4948,
    "megadrive": 18,
    "mgt sam coupe": 4979,
    "microsoft ms-dos": 1,
    "microsoft xbox": 14,
    "microsoft xbox 360": 15,
    "microsoft xbox one": 4920,
    "microsoft xbox series x": 4981,
    "milton bradley microvision": 4972,
    "ms-dos": 1,
    "msx": 4929,
    "n-gage": 4938,
    "n64": 3,
    "nds": 8,
    "nec pc engine": 34,
    "nec pc engine-cd": 4955,
    "nec pc-fx": 4930,
    "nec supergrafx": 34,
    "nec turbografx-16": 34,
    "nec turbografx-cd": 4955,
    "neo geo": 24,
    "neo geo cd": 4956,
    "neo geo pocket": 4922,
    "neo geo pocket color": 4923,
    "neo-geo": 24,
    "neo-geo cd": 4956,
    "neo-geo pocket": 4922,
    "neo-geo pocket color": 4923,
    "neogeo": 24,
    "nes": 7,
    "nintendo 3ds": 4912,
    "nintendo 64": 3,
    "nintendo 64dd": 3,
    "nintendo arcade systems": 23,
    "nintendo ds": 8,
    "nintendo dsi": 8,
    "nintendo entertainment system": 7,
    "nintendo entertainment system (nes)": 7,
    "nintendo famicom": 7,
    "nintendo famicom disk system": 4936,
    "nintendo game & watch": 4950,
    "nintendo game boy": 4,
    "nintendo game boy advance": 5,
    "nintendo game boy color": 41,
    "nintendo gamecube": 2,
    "nintendo pokemon mini": 4957,
    "nintendo pokémon mini": 4957,
    "nintendo satellaview": 6,
    "nintendo sufami turbo": 6,
    "nintendo super famicom": 6,
    "nintendo switch": 4971,
    "nintendo switch 2": 5021,
    "nintendo virtual boy": 4918,
    "nintendo wii": 9,
    "nintendo wii u": 38,
    "nokia n-gage": 4938,
    "nokia n-gage 2.0": 4938,
    "nuon": 4935,
    "oculus quest": 4990,
    "odyssey 2": 4927,
    "oric-1": 4986,
    "ouya": 4921,
    "palmtex super micro": 5003,
    "panasonic 3do": 25,
    "pc": 1,
    "pc engine": 34,
    "pc engine cd": 4955,
    "pc games": 1,
    "pc-88": 4933,
    "pc-98": 4934,
    "pc-fx": 4930,
    "philips cd-i": 4917,
    "philips tele-spiel es-2201": 4993,
    "pioneer laseractive": 4975,
    "playdate": 5016,
    "playdia": 5000,
    "playstation": 10,
    "playstation 2": 11,
    "playstation 3": 12,
    "playstation 4": 4919,
    "playstation 5": 4980,
    "pokemon mini": 4957,
    "pokémon mini": 4957,
    "ps vita": 39,
    "ps1": 10,
    "ps2": 11,
    "ps3": 12,
    "ps4": 4919,
    "ps5": 4980,
    "psp": 13,
    "psx": 10,
    "r-zone": 4983,
    "rca studio ii": 4967,
    "sam coupe": 4979,
    "sam coupé": 4979,
    "sammy atomiswave": 23,
    "saturn": 17,
    "sega 32x": 33,
    "sega cd": 21,
    "sega dreamcast": 16,
    "sega game gear": 20,
    "sega genesis": 18,
    "sega hikaru": 23,
    "sega master system": 35,
    "sega mega drive": 36,
    "sega model 2": 23,
    "sega model 3": 23,
    "sega naomi": 23,
    "sega naomi 2": 23,
    "sega pico": 4958,
    "sega saturn": 17,
    "sega sg-1000": 4949,
    "sega st-v": 23,
    "segacd": 21,
    "sg-1000": 4949,
    "sharp x68000": 4931,
    "sharp x1": 4977,
    "shg black point": 4996,
    "sinclair ql": 5020,
    "sinclair zx spectrum": 4913,
    "sinclair zx80": 5009,
    "sinclair zx81": 5010,
    "snes": 6,
    "snk neo geo": 24,
    "snk neo geo aes": 24,
    "snk neo geo cd": 4956,
    "snk neo geo mvs": 24,
    "snk neo geo pocket": 4922,
    "snk neo geo pocket color": 4923,
    "sony playstation": 10,
    "sony playstation 2": 11,
    "sony playstation 3": 12,
    "sony playstation 4": 4919,
    "sony playstation 5": 4980,
    "sony playstation minis": 13,
    "sony playstation portable": 13,
    "sony playstation vita": 39,
    "sony psp": 13,
    "sony psp minis": 13,
    "stadia": 5011,
    "steam": 1,
    "steam games": 1,
    "super nintendo": 6,
    "super nintendo (snes)": 6,
    "super nintendo entertainment system": 6,
    "supergrafx": 34,
    "switch": 4971,
    "switch 2": 5021,
    "taito type x": 23,
    "tandy visual interactive system": 4982,
    "tapwave zodiac": 5017,
    "texas instruments ti-99/4a": 4953,
    "tg-16": 34,
    "thomson mo5": 5023,
    "thomson to7": 5022,
    "tiger game.com": 4940,
    "tiger handheld electronics": 4951,
    "tomy tutor": 4960,
    "trs-80 color computer": 4941,
    "turbografx": 34,
    "turbografx 16": 34,
    "turbografx cd": 4955,
    "turbografx-16": 34,
    "turbografx-cd": 4955,
    "v.smile": 4988,
    "vectrex": 4939,
    "vic-20": 4945,
    "virtual boy": 4918,
    "vita": 39,
    "vtech creativision": 5005,
    "vtech socrates": 4998,
    "watara supervision": 4959,
    "wii": 9,
    "wii u": 38,
    "windows": 1,
    "windows games": 1,
    "wonderswan": 4925,
    "wonderswan color": 4926,
    "wow action max": 4976,
    "x68000": 4931,
    "xavix port": 4984,
    "xbox": 14,
    "xbox 360": 15,
    "xbox one": 4920,
    "xbox series x": 4981,
    "zinc": 23,
    "zx spectrum": 4913,
}


@dataclass
class MediaCandidate:
    """One concrete URL for a media slot, with metadata for picker display."""
    url: str
    region: str = ""          # e.g. "us", "eu", "wor", "jp"
    version: str = ""         # ScreenScraper "version" or extension hint
    format: str = ""          # file extension/format ("png", "mp4", ...)
    source_type: str = ""     # raw API type tag ("box-2D", "screenmarquee", ...)
    width: str = ""           # ScreenScraper "size" / dims (when present)
    height: str = ""
    duration_secs: Optional[float] = None      # video duration in seconds (HLS only)
    estimated_bytes: Optional[int] = None      # best-quality estimate (HLS) or Content-Length (MP4)
    size_by_height: dict[int, int] = field(default_factory=dict)  # HLS only: {height: estimated_bytes}
    # LaunchBox only: the other platform whose version of the game lent this
    # logo, when the game's own entry has none (see launchbox.logo_donor).
    borrowed_from: str = ""

    def label(self) -> str:
        bits = [b for b in (self.region.upper() or "—",
                            self.source_type or "",
                            self.format or "",
                            f"from {self.borrowed_from}" if self.borrowed_from else "") if b]
        return " · ".join(bits)


def borrowed_from(meta: "GameMetadata", slot: str) -> str:
    """The platform whose version of the game lent *meta*'s *slot* picture
    ("" when it is the matched entry's own)."""
    url = getattr(meta, f"{slot}_url", "")
    for cand in (meta.media_candidates or {}).get(slot, ()):
        if url and cand.url == url:
            return cand.borrowed_from
    return ""


def _fmt_duration(secs: float) -> str:
    """Format *secs* as M:SS or H:MM:SS."""
    s = int(round(secs))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _hls_duration(m3u8_url: str, session) -> tuple[Optional[float], dict[int, int]]:
    """Return (duration_secs, size_by_height) by parsing an HLS master playlist.

    Fetches the master M3U8 and collects every ``EXT-X-STREAM-INF`` entry's
    ``BANDWIDTH`` and ``RESOLUTION`` height.  Follows the first variant-stream
    URL and sums ``#EXTINF`` durations.  ``size_by_height`` maps each resolution
    height to an estimated byte count (``BANDWIDTH`` bits/s × duration / 8).
    Returns ``(None, {})`` on any error so the caller degrades gracefully.
    """
    try:
        resp = session.get(m3u8_url, timeout=10)
        resp.raise_for_status()
        master = resp.text

        base = getattr(resp, "url", None) or m3u8_url
        first_variant_url: Optional[str] = None
        variant_info: list[tuple[int, int]] = []  # (height, bandwidth) for each EXT-X-STREAM-INF

        lines = master.splitlines()
        i = 0
        while i < len(lines):
            stripped = lines[i].strip()
            if stripped.startswith("#EXT-X-STREAM-INF:"):
                bw_m = re.search(r"BANDWIDTH=(\d+)", stripped)
                res_m = re.search(r"RESOLUTION=\d+x(\d+)", stripped)
                i += 1
                # Skip any blank/comment lines to find the variant URL.
                while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
                    i += 1
                if i < len(lines):
                    url = lines[i].strip()
                    resolved = urljoin(base, url)
                    if first_variant_url is None:
                        first_variant_url = resolved
                    if bw_m and res_m:
                        variant_info.append((int(res_m.group(1)), int(bw_m.group(1))))
            elif stripped and not stripped.startswith("#") and first_variant_url is None:
                # Fallback: plain variant URL with no preceding EXT-X-STREAM-INF.
                first_variant_url = urljoin(base, stripped)
            i += 1

        if not first_variant_url:
            return None, {}

        resp = session.get(first_variant_url, timeout=10)
        resp.raise_for_status()

        total = 0.0
        for line in resp.text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#EXTINF:"):
                try:
                    total += float(stripped[8:].split(",")[0])
                except (ValueError, IndexError):
                    pass

        duration = total if total > 0 else None
        size_by_height: dict[int, int] = {}
        if duration:
            for height, bw in variant_info:
                size_by_height[height] = int(bw * duration / 8)
        return duration, size_by_height
    except Exception:
        return None, {}


# Maps logical media slot → ordered list of ScreenScraper "type" values to try.
# First entry is the canonical type; later entries are fallbacks.
SCREENSCRAPER_MEDIA_TYPES: dict[str, tuple[str, ...]] = {
    "wheel":      ("wheel", "wheel-hd", "wheel-carbon", "wheel-steel"),
    "background": ("ss", "fanart"),
    "artwork":    ("box-2D", "box-3D"),
    "title":      ("screenmarquee", "sstitle"),
    "snap":       ("ss",),
    # Fade-in image shown between wheel and game launch.
    # Prefer the dedicated fanart variant; fall back to mixrbv2 / screenmarquee.
    "fade":       ("fanart", "mixrbv2", "screenmarquee"),
    "video":      ("video-normalized", "video"),
    "trailer":    ("video-normalized", "video"),
    # ScreenScraper uses ``bgmusic`` for the short audio clip on game select.
    "sound":      ("bgmusic", "themetheme"),
    # HyperSpin per-game theme zip (rare; only ScreenScraper exposes it).
    "theme":      ("theme-hs",),
}


@dataclass
class GameMetadata:
    name: str
    description: str = ""
    manufacturer: str = ""
    year: str = ""
    genre: str = ""
    rating: str = ""
    players: str = ""
    source: str = ""

    # Identity — used for match caching
    source_id: str = ""
    source_url: str = ""
    match_score: float = 0.0
    # The source knows the ROM's file name, so this is the game however
    # different its title looks (MAME's "sf2").
    by_file_name: bool = False

    # Media download URLs (best/first candidate; auto-pick path)
    wheel_url: str = ""
    background_url: str = ""
    artwork_url: str = ""
    title_url: str = ""
    snap_url: str = ""
    fade_url: str = ""
    video_url: str = ""
    trailer_url: str = ""
    sound_url: str = ""
    theme_url: str = ""

    # Full candidate list per slot — populated when --pick-media is used.
    # Maps media slot name (wheel, background, ...) → list of MediaCandidate.
    # Empty by default to keep cache files small for the common case.
    media_candidates: dict[str, list[MediaCandidate]] = field(default_factory=dict)


class MetadataError(Exception):
    # "Source: what went wrong" for each source that failed, where several were
    # asked, and whether another of them did answer (without having the game).
    source_errors: tuple = ()
    answered = False

    def __init__(self, *args):
        # Callers interpolate request exceptions, whose text includes the
        # full request URL with its credential query parameters.
        super().__init__(*(_redact_text(a) if isinstance(a, str) else a for a in args))


# A wrong or blocked login (401, 403), a closed API or a refused program (423,
# 426), and too many lookups (429, 430, 431): the same for every game.
_REFUSED = re.compile(r"\b(?:HTTP |code )(?:401|403|423|426|429|430|431)\b"
                      r"|\b(?:401|403|423|426|429|430|431) client error\b"
                      r"|erreur de login|\bquota\b", re.IGNORECASE)


def is_refusal(message: str) -> bool:
    """Whether a source's error *message* says it won't answer for any game."""
    return bool(_REFUSED.search(message))


def _is_too_fast(message: str) -> bool:
    """Whether a refusal may be over by the next game: 429 also means too many
    questions at once."""
    return bool(re.search(r"\b429\b", message)) and "quota" not in message.lower()


@contextmanager
def _parse_guard(source: str, game_name: str):
    """Turn an unexpected payload failure into a per-game MetadataError.

    A scraper response that doesn't match the documented shape must cost
    the run one game, not all of them. Callers already handle
    ``MetadataError`` per game — they record the game and move to the
    next one — while any other exception unwinds the whole command and
    throws away every game resolved so far. The traceback still reaches
    ``scraper.log`` so the real cause stays diagnosable.
    """
    try:
        yield
    except MetadataError:
        raise
    except Exception as e:  # noqa: BLE001 — one bad payload must not end the run
        scraper_logger.exception(
            "%s: unexpected payload for %s", source, game_name,
        )
        raise MetadataError(
            f"{source} returned an unexpected payload for '{game_name}' "
            f"({type(e).__name__}: {e}) — see {SCRAPER_LOG_PATH}"
        ) from e


# ─── disk cache ───────────────────────────────────────────────────────────────

_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_name(value: str) -> str:
    return _FILENAME_SAFE.sub("_", value)[:160] or "_"


class MetadataCache:
    """Disk-backed cache for fetch_with_search results.

    Avoids re-querying ScreenScraper / TheGamesDB on iterative re-runs and
    saves your monthly TheGamesDB quota.
    """

    def __init__(
        self,
        root: Path = METADATA_CACHE_DIR,
        ttl_days: int = 30,
        enabled: bool = True,
        refresh: bool = False,
    ):
        self.root = root
        self.ttl = timedelta(days=ttl_days) if ttl_days > 0 else None
        self.enabled = enabled
        self.refresh = refresh           # --no-cache: ask again, then save

    def _path(self, source: str, system: str, rom_stem: str) -> Path:
        return (
            self.root
            / _safe_name(source)
            / _safe_name(system)
            / f"{_safe_name(rom_stem)[:80]}-{hashlib.sha256(json.dumps([source, system, rom_stem]).encode()).hexdigest()}.json"
        )

    def get(self, source: str, system: str, rom_stem: str) -> Optional[list["GameMetadata"]]:
        if not self.enabled or self.refresh:
            return None
        p = self._path(source, system, rom_stem)
        if not p.exists():
            # Released versions used lossy filename sanitization. Their
            # entries remain usable only when the recorded identity agrees.
            p = self.root / _safe_name(source) / _safe_name(system) / f"{_safe_name(rom_stem)}.json"
        try:
            data = _json_cache.read_json(p)
            if not isinstance(data, dict) or any(data.get(k) != v for k, v in (
                ("source", source), ("system", system), ("rom_stem", rom_stem),
            )):
                return None
            ts = data.get("cached_at")
            if self.ttl:
                cached_at = datetime.fromisoformat(ts)
                if datetime.now() - cached_at > self.ttl:
                    return None
            results = data.get("results")
            if not isinstance(results, list) or not all(isinstance(entry, dict) for entry in results):
                return None
            return [_metadata_from_dict(entry) for entry in results]
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def put(
        self,
        source: str,
        system: str,
        rom_stem: str,
        results: list["GameMetadata"],
    ) -> None:
        if not self.enabled:
            return
        p = self._path(source, system, rom_stem)
        payload = {
            "cached_at": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            "system": system,
            "rom_stem": rom_stem,
            "results": [asdict(r) for r in results],
        }
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(p, json.dumps(payload, indent=2).encode("utf-8"))
        except OSError:
            pass

    def clear(
        self,
        source: Optional[str] = None,
        system: Optional[str] = None,
    ) -> int:
        """Delete cache files; returns number of files removed."""
        if not self.root.exists():
            return 0
        if source is None:
            target = self.root
        elif system is None:
            target = self.root / _safe_name(source)
        else:
            target = self.root / _safe_name(source) / _safe_name(system)
        if not target.exists():
            return 0
        n = 0
        for p in target.rglob("*.json"):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        return n


def build_metadata_cache(config: Config, *, refresh: bool = False) -> MetadataCache:
    return MetadataCache(
        root=METADATA_CACHE_DIR,
        ttl_days=config.metadata_cache_ttl_days,
        enabled=config.metadata_cache_enabled,
        refresh=refresh,
    )


# ─── fetch + search mixin ─────────────────────────────────────────────────────


class _FetchWithSearchMixin:
    """Shared fetch_with_search logic for all metadata clients."""

    # Subclasses set these.
    source_name: str = ""
    _cache: Optional[MetadataCache] = None
    # "Source: what went wrong" for each source that failed on the last game
    # while another one answered (clients that ask several).
    source_errors: tuple = ()

    def load_media(self, meta: "GameMetadata") -> None:
        """Fill in the media a search result came without. Sources whose
        search lists less than a game's own page override this."""

    def _same_game(self, game_name: str, meta: "GameMetadata") -> bool:  # noqa: ARG002
        """Whether *meta* can be *game_name*; a source with stricter matching
        rules than its score overrides this, so its cached answers from before
        those rules are checked again (see ``TheGamesDBClient``)."""
        return True

    def _forced(self, overrides: dict) -> bool:
        """Whether *overrides* (``config game-override``) name the game by an
        ID of this source."""
        return bool(overrides.get(f"{self.source_name}_id"))

    def fetch_with_search(
        self,
        game_name: str,
        system_name: str,
        threshold: float = 0.80,
    ) -> "list[GameMetadata]":
        """Try direct fetch first; fall back to search if no result.

        Returns a scored, sorted list (best first). May return multiple
        candidates when the name is ambiguous.  Results are cached on disk
        when a ``MetadataCache`` is configured, except an answer that lacks a
        source which failed (``source_errors``): that one is asked again.
        """
        self.source_errors = ()
        # Per-game overrides change how this game is resolved (forced scraper
        # ID).  If the user set one after a previous run had already cached a
        # result, the cache would return the old answer and the override would
        # never be reached.  Skip both the cache read and write so the forced
        # ID is always tried fresh.
        overrides = get_game_override(system_name, game_name)
        has_override = bool(overrides)

        if self._cache is not None and not has_override:
            cached = self._cache.get(self.source_name, system_name, game_name)
            if cached:
                # An answer cached before a source's matching rules got
                # stricter can hold a game they now turn down; a top match
                # that fails them is asked for again.
                kept = [m for m in cached if self._same_game(game_name, m)]
                cached = kept if kept and kept[0] is cached[0] else None
            if cached is not None and (not cached or cached[0].match_score >= threshold):
                return cached

        # A forced ID is authoritative even when it fails. Name search must
        # not silently substitute another game for the user's explicit pick.
        forced = self._forced(overrides)
        try:
            direct = self.fetch(game_name, system_name)
        except MetadataError as e:
            if forced or (not e.answered and all(
                    is_refusal(cause) for cause in e.source_errors or (str(e),))):
                raise
            direct = None
        if forced:
            return [direct] if direct else []

        if direct and direct.match_score >= threshold:
            results = [direct]
            if self._cache is not None and not has_override and not self.source_errors:
                self._cache.put(self.source_name, system_name, game_name, results)
            return results

        # Let MetadataError propagate — callers (fetch-meta, fetch-media) catch
        # it and surface the real error message rather than silently treating
        # an API failure as "no match".
        candidates = self.search(game_name, system_name)

        # Merge direct result in if it wasn't already found in search results.
        if direct and direct.source_id:
            found = next((i for i, c in enumerate(candidates)
                          if (c.source, c.source_id) == (direct.source, direct.source_id)), None)
            if found is None:
                candidates.append(direct)
                candidates.sort(key=lambda m: m.match_score, reverse=True)
            elif direct.by_file_name:
                candidates[found] = direct

        if self._cache is not None and not has_override and candidates and not self.source_errors:
            self._cache.put(self.source_name, system_name, game_name, candidates)
        return candidates


class RateLimiter:
    def __init__(self, calls_per_second: float = 1.0):
        self._interval = 1.0 / calls_per_second
        self._last_call = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_call
        if elapsed < self._interval:
            time.sleep(self._interval - elapsed)
        self._last_call = time.monotonic()


# ─── ScreenScraper ────────────────────────────────────────────────────────────

class ScreenScraperClient(_FetchWithSearchMixin):
    source_name = "screenscraper"

    def __init__(
        self,
        username: str,
        password: str,
        rate_limit: float = 1.0,
        cache: Optional["MetadataCache"] = None,
        devid: str = "SpinDoctor",
        devpassword: str = "SpinDoctor",
    ):
        self.username = username
        self.password = password
        self.devid = devid or "SpinDoctor"
        self.devpassword = devpassword or "SpinDoctor"
        self._limiter = RateLimiter(rate_limit)
        self._session = make_session()
        self._cache = cache

    def _base_params(self) -> dict:
        return {
            "devid": self.devid,
            "devpassword": self.devpassword,
            "softname": "SpinDoctor",
            "ssid": self.username,
            "sspassword": self.password,
            "output": "json",
        }

    @staticmethod
    def _answer(resp: requests.Response, params: dict) -> dict:
        """The JSON of *resp*. ScreenScraper puts the account that asked into
        every media URL; the URLs are cached, shown and logged, so it goes
        (``MediaDownloader`` adds it back to the request)."""
        return strip_login(resp.json(), params)

    @staticmethod
    def _unknown_game(resp: requests.Response) -> bool:
        """Whether *resp* says ScreenScraper doesn't have the game ("Erreur :
        Rom/Iso/Dossier non trouvée !", HTTP 404), which is not a failure."""
        return resp.status_code == 404 and "non trouv" in (resp.text or "").lower()

    def _system_id(self, system_name: str) -> Optional[int]:
        ovr = get_system_overrides().get(system_name, {})
        if isinstance(ovr.get("screenscraper_id"), int):
            return ovr["screenscraper_id"]
        return SCREENSCRAPER_SYSTEMS.get(system_name.lower())

    def fetch(self, game_name: str, system_name: str) -> Optional[GameMetadata]:
        """Direct ROM-name lookup — returns best single match or None.

        Checks ``config game-override`` first: if this exact (system,
        game) has a forced ``screenscraper_id``, fetch that ID directly
        and skip name matching entirely (the override exists precisely
        because name matching didn't work for this title). Returns
        whatever ``fetch_by_id`` returns — including ``None`` if the
        forced ID itself doesn't resolve — rather than falling back to
        name-based search, since silently fuzzy-matching after an
        explicit override would defeat the point of setting one.
        """
        forced_id = get_game_override(system_name, game_name).get("screenscraper_id")
        if forced_id:
            forced = self.fetch_by_id(str(forced_id))
            if forced:
                forced.match_score = 1.0
            else:
                scraper_logger.warning(
                    "ScreenScraper override ID %s returned no result for "
                    "%s / %s — verify the ID on screenscraper.fr",
                    forced_id, system_name, game_name,
                )
            return forced

        system_id = self._system_id(system_name)
        self._limiter.wait()
        params = {**self._base_params(), "romnom": f"{game_name}.zip"}
        if system_id:
            params["systemeid"] = system_id

        url = f"{SCREENSCRAPER_API}/jeuInfos.php"
        try:
            resp = self._session.get(url, params=params, timeout=15)
        except requests.RequestException as e:
            _log_http("screenscraper.fetch", "GET", url, params, None, "", error=e)
            raise MetadataError(f"ScreenScraper fetch failed: {e}") from e
        _log_http("screenscraper.fetch", "GET", url, params,
                  resp.status_code, resp.text or "")
        if self._unknown_game(resp):
            return None
        try:
            resp.raise_for_status()
            data = self._answer(resp, params)
        except (requests.RequestException, ValueError) as e:
            raise MetadataError(
                _api_failure("ScreenScraper fetch failed", e, resp, params)
            ) from e

        # SS signals quota/auth errors via an "erreur" key at HTTP 200.
        _raise_if_ss_error(data)
        if "response" not in data or "jeu" not in data.get("response", {}):
            return None

        with _parse_guard("ScreenScraper", game_name):
            meta = _parse_screenscraper(game_name, data["response"]["jeu"])
            meta.match_score = similarity(game_name, meta.name)
        # Without the system, another one's game can have the same file name.
        meta.by_file_name = bool(system_id)
        return meta

    def fetch_by_id(self, game_id: str) -> Optional[GameMetadata]:
        """Look up a specific game by ScreenScraper ID — full detail record.

        Used to backfill media for a ``search()`` hit: ``jeuRecherche.php``
        (the text-search endpoint) returns a much lighter ``jeu`` payload
        than ``jeuInfos.php`` and often carries no ``medias`` array at all,
        so a game can "resolve" via search with every media slot empty even
        though the game's own ScreenScraper page has plenty of art. Re-fetching
        by ID hits the same detail endpoint ``fetch()`` uses, which does
        return the full media gallery. ``None`` means ScreenScraper has no
        such game; ``MetadataError`` that it couldn't be asked.
        """
        if not game_id:
            return None
        self._limiter.wait()
        params = {**self._base_params(), "gameid": game_id}
        url = f"{SCREENSCRAPER_API}/jeuInfos.php"
        try:
            resp = self._session.get(url, params=params, timeout=15)
        except requests.RequestException as e:
            _log_http("screenscraper.fetch_by_id", "GET", url, params, None, "", error=e)
            raise MetadataError(f"ScreenScraper lookup by ID failed: {e}") from e
        _log_http("screenscraper.fetch_by_id", "GET", url, params,
                  resp.status_code, resp.text or "")
        if self._unknown_game(resp):
            return None
        try:
            resp.raise_for_status()
            data = self._answer(resp, params)
        except (requests.RequestException, ValueError) as e:
            raise MetadataError(
                _api_failure("ScreenScraper lookup by ID failed", e, resp, params)
            ) from e
        _raise_if_ss_error(data)
        if "response" not in data or "jeu" not in data.get("response", {}):
            return None
        with _parse_guard("ScreenScraper", str(game_id)):
            return _parse_screenscraper(str(game_id), data["response"]["jeu"])

    def search(self, game_name: str, system_name: str, max_results: int = 8) -> list[GameMetadata]:
        """Broad text search — returns up to max_results candidates, scored."""
        system_id = self._system_id(system_name)
        self._limiter.wait()
        params = {**self._base_params(), "recherche": normalize(game_name)}
        if system_id:
            params["systemeid"] = system_id

        url = f"{SCREENSCRAPER_API}/jeuRecherche.php"
        try:
            resp = self._session.get(url, params=params, timeout=15)
        except requests.RequestException as e:
            _log_http("screenscraper.search", "GET", url, params, None, "", error=e)
            raise MetadataError(f"ScreenScraper search failed: {e}") from e
        _log_http("screenscraper.search", "GET", url, params,
                  resp.status_code, resp.text or "")
        if self._unknown_game(resp):
            return []
        try:
            resp.raise_for_status()
            data = self._answer(resp, params)
        except (requests.RequestException, ValueError) as e:
            raise MetadataError(
                _api_failure("ScreenScraper search failed", e, resp, params)
            ) from e

        _raise_if_ss_error(data)
        jeux = _as_dict(data.get("response")).get("jeux") or []
        results = []
        with _parse_guard("ScreenScraper", game_name):
            for jeu in jeux[:max_results]:
                meta = _parse_screenscraper(game_name, jeu)
                meta.match_score = similarity(game_name, meta.name)
                results.append(meta)
            results.sort(key=lambda m: m.match_score, reverse=True)

        # The list endpoint's lighter payload means the top (auto-picked)
        # candidate frequently has zero media even when the game's own
        # ScreenScraper page has plenty — one extra by-ID lookup backfills
        # it instead of silently downloading nothing. Only the top result
        # is enriched (not all `max_results`) to avoid burning quota.
        if results:
            self.load_media(results[0])

        return results

    def load_media(self, meta: GameMetadata) -> None:
        if meta.media_candidates or not meta.source_id:
            return
        try:
            enriched = self.fetch_by_id(meta.source_id)
        except MetadataError:            # the match is still good without its media
            return
        if enriched and enriched.media_candidates:
            meta.media_candidates = enriched.media_candidates
            for slot in SCREENSCRAPER_MEDIA_TYPES:
                cands = enriched.media_candidates.get(slot)
                if cands:
                    setattr(meta, f"{slot}_url", cands[0].url)

    def fetch_system_media(self, system_name: str) -> dict[str, list[MediaCandidate]]:
        """Fetch system-level Main Menu media candidates from ScreenScraper.

        Returns a dict keyed by HyperSpin Main Menu slot
        (``wheel`` / ``background`` / ``video``) of candidate URLs.

        ScreenScraper's ``/systemesListe.php`` endpoint exposes a ``medias``
        array per system with type tags such as ``logo-monochrome``,
        ``wheel``, ``photo``, ``video``.  We map those to HyperSpin's
        Main Menu slots; missing types yield an empty list.
        """
        system_id = self._system_id(system_name)
        if not system_id:
            return {}

        self._limiter.wait()
        params = self._base_params()
        url = f"{SCREENSCRAPER_API}/systemesListe.php"
        try:
            resp = self._session.get(url, params=params, timeout=15)
        except requests.RequestException as e:
            _log_http("screenscraper.systems", "GET", url, params, None, "", error=e)
            raise MetadataError(f"ScreenScraper system list failed: {e}") from e
        _log_http("screenscraper.systems", "GET", url, params,
                  resp.status_code, resp.text or "")
        try:
            resp.raise_for_status()
            data = self._answer(resp, params)
        except (requests.RequestException, ValueError) as e:
            raise MetadataError(f"ScreenScraper system list failed: {e}") from e

        systems = data.get("response", {}).get("systemes", []) or []
        target = next(
            (s for s in systems if str(s.get("id")) == str(system_id)),
            None,
        )
        if not target:
            return {}

        medias = target.get("medias", []) or []
        slot_map: dict[str, tuple[str, ...]] = {
            "wheel":      ("wheel", "logo-monochrome", "logo", "illustration"),
            "background": ("photo", "fanart", "ss"),
            "video":      ("video-normalized", "video"),
        }
        return {
            slot: cands
            for slot, types in slot_map.items()
            if (cands := _collect_media_candidates(medias, types))
        }


# ─── TheGamesDB ───────────────────────────────────────────────────────────────

_TGDB_TAGS = re.compile(r"\s*(\([^)]*\)|\[[^\]]*\])")
_TGDB_PART_SEPARATOR = re.compile(r"\s+-\s+")
_TGDB_TRAILING_ARTICLE = re.compile(r"^(?P<rest>.+?),\s*(?P<article>The|A|An)$", re.IGNORECASE)
# Names tried per game before giving up; each one is a request against the
# key's monthly allowance, so the ladder stays short.
_TGDB_MAX_NAME_QUERIES = 3


def _tgdb_front_article(part: str) -> str:
    """``Legend of Zelda, The`` → ``The Legend of Zelda`` (ROM sets file
    titles by name; TheGamesDB keeps the article in front)."""
    m = _TGDB_TRAILING_ARTICLE.match(part)
    return f"{m.group('article')} {m.group('rest')}" if m else part


def _tgdb_name_queries(game_name: str) -> list[str]:
    """Names to send TheGamesDB's ``Games/ByGameName``, best first.

    Its name search matches the stored title's text, punctuation included:
    ``007: Blood Stone`` finds the DS game, ``007 blood stone`` doesn't, and
    ``Holy Invasion of Privacy, Badman!`` needs its comma. So the first name
    keeps the punctuation and drops only region/version tags, with the ROM
    set's `` - `` subtitle separator written as TheGamesDB's ``: ``. When
    that finds nothing, the title's own parts are tried, longest first
    (``123 Sesame Street - Ready, Set, Grover! - …`` → ``Ready, Set,
    Grover!``), then the plain normalized name. At most
    ``_TGDB_MAX_NAME_QUERIES`` names, no repeats.
    """
    title = _TGDB_TAGS.sub("", game_name).strip()
    title = re.sub(r"\s+", " ", title) or game_name.strip()
    parts = [_tgdb_front_article(p.strip()) for p in _TGDB_PART_SEPARATOR.split(title)]
    parts = [p for p in parts if p]
    names = [": ".join(parts) if parts else title]
    if len(parts) > 1:
        names.extend(sorted(parts, key=len, reverse=True))
    names.append(normalize(game_name))
    queries: list[str] = []
    seen: set[str] = set()
    for name in names:
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            queries.append(name)
    return queries[:_TGDB_MAX_NAME_QUERIES]


def _tgdb_same_game(game_name: str, title: str, score: float) -> bool:
    """Whether TheGamesDB's *title* can be the game *game_name* names.

    Its name search returns a game's sequels and first games and other
    games that share words, and the name score alone takes them: "X-Men
    Legends" scores 0.90 for "X-Men Legends II", "Shepherd's Crossing"
    0.95 for "Shepherd's Crossing 2". So a title that isn't the same name
    is another game of the series when its numbers (digits, Roman numerals
    and number words, :func:`launchbox.title_numbers`) differ while its
    other words are the same, or when both titles carry numbers and they
    differ ("Anonymous Notes 2" / "… Chapter 1", "Season One" / "Season
    Two"). A number that comes with other words is kept: TheGamesDB's
    "Sesame Street: Ready, Set, Grover!" is "123 Sesame Street - Ready,
    Set, Grover! - With Elmo …", found by a part of its name. Below 0.9,
    every word of the shorter title must be in the longer
    (:func:`launchbox.close_enough`: "Cake Mania" isn't "Cake Ninja").
    """
    from .launchbox import close_enough, name_key, title_numbers

    if score >= 1.0:
        return True
    key, other = name_key(game_name), name_key(title)
    if key == other:
        return True
    nums, other_nums = title_numbers(key), title_numbers(other)
    if nums != other_nums:
        def words(k: str) -> set:
            return {w for w in k.split() if not title_numbers(w)}
        if (nums and other_nums) or words(key) == words(other):
            return False
    return close_enough(key, other, score)


class TheGamesDBClient(_FetchWithSearchMixin):
    source_name = "thegamesdb"

    def _same_game(self, game_name: str, meta: GameMetadata) -> bool:
        return _tgdb_same_game(game_name, meta.name, meta.match_score)

    def __init__(
        self,
        api_key: str,
        rate_limit: float = 1.0,
        cache: Optional["MetadataCache"] = None,
    ):
        self.api_key = api_key
        self._limiter = RateLimiter(rate_limit)
        self._session = make_session()
        self._cache = cache
        # fetch_with_search() calls fetch() and then, on a miss or a low
        # score, search() for the same game. Both start from the same
        # Games/ByGameName answer and the same Games/Images galleries, so
        # they're kept for the last game instead of asked for twice.
        self._last_by_name: Optional[tuple] = None
        self._images_memo: dict[str, list[dict]] = {}

    def _by_name(self, game_name: str, system_name: str, label: str) -> tuple[list, dict]:
        """``Games/ByGameName`` games and payload for *game_name*.

        Tries :func:`_tgdb_name_queries` in turn until one returns games.
        The answer for the last game is reused, so ``search()`` right after
        ``fetch()`` sends nothing.
        """
        key = (game_name, system_name)
        last = getattr(self, "_last_by_name", None)
        if last is not None and last[0] == key:
            return last[1]
        pid = self._platform_id(system_name)
        url = f"{THEGAMESDB_API}/Games/ByGameName"
        games: list = []
        data: dict = {}
        for query in _tgdb_name_queries(game_name):
            self._limiter.wait()
            params = {
                "apikey": self.api_key,
                "name": query,
                "fields": "overview,genres,developers,publishers,rating,players",
                "include": "boxart",
            }
            if pid:
                params["filter[platform]"] = pid
            try:
                resp = self._session.get(url, params=params, timeout=15)
            except requests.RequestException as e:
                _log_http(f"thegamesdb.{label}", "GET", url, params, None, "", error=e)
                raise MetadataError(f"TheGamesDB {label} failed: {e}") from e
            _log_http(f"thegamesdb.{label}", "GET", url, params,
                      resp.status_code, resp.text or "")
            try:
                resp.raise_for_status()
                data = resp.json()
            except (requests.RequestException, ValueError) as e:
                raise MetadataError(
                    _api_failure(f"TheGamesDB {label} failed", e, resp, params)
                ) from e
            _raise_if_tgdb_error(data)
            games = _as_dict(data.get("data")).get("games") or []
            if games:
                break
        self._last_by_name = (key, (games, data))
        return games, data

    def _platform_id(self, system_name: str) -> Optional[int]:
        ovr = get_system_overrides().get(system_name, {})
        if isinstance(ovr.get("thegamesdb_id"), int):
            return ovr["thegamesdb_id"]
        return THEGAMESDB_PLATFORMS.get(system_name.lower())

    def _fetch_images(self, game_id: str) -> list[dict]:
        """Fetch all image types for *game_id* via the Games/Images endpoint.

        Returns the raw image list (clearlogos, screenshots, banners, boxart).
        Never raises — returns [] on any network or parse failure so callers
        don't need to wrap this in try/except.
        """
        memo = getattr(self, "_images_memo", None)
        if memo is not None and str(game_id) in memo:
            return memo[str(game_id)]
        url = f"{THEGAMESDB_API}/Games/Images"
        params = {"apikey": self.api_key, "games_id": game_id}
        try:
            resp = self._session.get(url, params=params, timeout=15)
            _log_http("thegamesdb.images", "GET", url, params,
                      resp.status_code, resp.text or "")
            resp.raise_for_status()
            data = resp.json()
            images = _as_dict(_as_dict(data.get("data")).get("images"))
            found = images.get(str(game_id)) or []
        except Exception as e:
            _log_http("thegamesdb.images", "GET", url, params, None, "", error=e)
            return []
        if memo is not None:
            if len(memo) >= 32:   # galleries of the last few games only
                memo.clear()
            memo[str(game_id)] = found
        return found

    def fetch(self, game_name: str, system_name: str) -> Optional[GameMetadata]:
        # Checks config game-override first — see ScreenScraperClient.fetch
        # for the full rationale (forced ID skips name matching entirely
        # and never falls back to it, even on a miss).
        forced_id = get_game_override(system_name, game_name).get("thegamesdb_id")
        if forced_id:
            forced = self.fetch_by_id(str(forced_id))
            if forced:
                forced.match_score = 1.0
            else:
                scraper_logger.warning(
                    "TheGamesDB override ID %s returned no result for "
                    "%s / %s — verify the ID on thegamesdb.net",
                    forced_id, system_name, game_name,
                )
            return forced

        # The same names `search()` sends (see _tgdb_name_queries): region
        # tags dropped, the title's punctuation kept, shorter parts on a miss.
        games, data = self._by_name(game_name, system_name, "fetch")
        if not games:
            return None
        with _parse_guard("TheGamesDB", game_name):
            meta = _parse_thegamesdb(game_name, games[0], data)
            meta.match_score = similarity(game_name, meta.name)
            if not _tgdb_same_game(game_name, meta.name, meta.match_score):
                # A sequel or another game sharing words: search() then
                # offers the games that can be this one. Checked before
                # Games/Images, so a wrong game costs no request.
                return None
            self._merge_images(meta, games[0])
        return meta

    def load_media(self, meta: GameMetadata) -> None:
        self._merge_images(meta, {"id": meta.source_id})

    def _merge_images(self, meta: GameMetadata, game: dict) -> None:
        """Fetch + merge ``Games/Images`` results into *meta* in-place.

        Shared by ``fetch()`` and ``fetch_by_id()`` — both resolve a
        single TheGamesDB game record and need the same image-gallery
        backfill (``Games/ByGameName``/``ByGameID`` only embed boxart).
        """
        game_id = str(game.get("id", ""))
        if not game_id:
            return
        images = self._fetch_images(game_id)
        extra = _parse_tgdb_images(images)
        for slot, cands in extra.items():
            if not meta.media_candidates.get(slot):
                meta.media_candidates[slot] = cands
        if extra.get("wheel") and not meta.wheel_url:
            meta.wheel_url = extra["wheel"][0].url
        if extra.get("snap") and not meta.snap_url:
            meta.snap_url = extra["snap"][0].url
        if extra.get("background") and not meta.background_url:
            meta.background_url = extra["background"][0].url

    def fetch_by_id(self, game_id: str) -> Optional[GameMetadata]:
        """Look up a specific game by TheGamesDB ID — bypasses name matching.

        Mirrors ``ScreenScraperClient.fetch_by_id``; used by the
        per-game ``thegamesdb_id`` override (see ``config game-override``).
        """
        if not game_id:
            return None
        self._limiter.wait()
        params = {
            "apikey": self.api_key,
            "id": game_id,
            "fields": "overview,genres,developers,publishers,rating,players",
            "include": "boxart",
        }
        url = f"{THEGAMESDB_API}/Games/ByGameID"
        try:
            resp = self._session.get(url, params=params, timeout=15)
        except requests.RequestException as e:
            _log_http("thegamesdb.fetch_by_id", "GET", url, params, None, "", error=e)
            raise MetadataError(f"TheGamesDB lookup by ID failed: {e}") from e
        _log_http("thegamesdb.fetch_by_id", "GET", url, params,
                  resp.status_code, resp.text or "")
        try:
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            raise MetadataError(
                _api_failure("TheGamesDB lookup by ID failed", e, resp, params)
            ) from e
        _raise_if_tgdb_error(data)
        games = _as_dict(data.get("data")).get("games") or []
        if not games:
            return None
        with _parse_guard("TheGamesDB", str(game_id)):
            meta = _parse_thegamesdb(str(game_id), games[0], data)
            self._merge_images(meta, games[0])
        return meta

    def search(self, game_name: str, system_name: str, max_results: int = 8) -> list[GameMetadata]:
        # After fetch() for the same game this reuses its answer: same
        # endpoint, same names, so a second request would only cost quota.
        games, data = self._by_name(game_name, system_name, "search")
        games = games[:max_results]
        results = []
        with _parse_guard("TheGamesDB", game_name):
            for g in games:
                meta = _parse_thegamesdb(game_name, g, data)
                meta.match_score = similarity(game_name, meta.name)
                if _tgdb_same_game(game_name, meta.name, meta.match_score):
                    results.append(meta)
            results.sort(key=lambda m: m.match_score, reverse=True)
            # Enrich the top candidate with wheel/snap/background from Games/Images.
            # fetch() and fetch_by_id() both call _merge_images; search() was missing
            # this, leaving wheel_url/snap_url/background_url empty on search results.
            if results:
                top_id = results[0].source_id
                top_game = next((g for g in games if str(g.get("id", "")) == top_id), None)
                if top_game:
                    self._merge_images(results[0], top_game)
        return results


# ─── credential verification ──────────────────────────────────────────────────
#
# Lightweight "do these credentials work?" probes used by the GUI Setup tab's
# "Test credentials" button. Each returns (ok, message); never raises so the
# UI can render the result without wrapping in try/except.

def verify_screenscraper(
    username: str, password: str, timeout: float = 8.0,
    devid: Optional[str] = None, devpassword: Optional[str] = None,
) -> tuple[bool, str]:
    """Probe ScreenScraper's ssuserInfos.php to validate credentials.

    Hits the same authenticated endpoint the live clients use, so a pass
    here means the credentials are good for real fetches too. Read-only,
    one HTTP GET, ~1s on a healthy network.

    ``devid`` / ``devpassword`` default to the per-process ``Config`` values
    (so a user-overridden developer credential is used here too); pass
    explicit values from tests if you want to bypass disk I/O.
    """
    if not username or not password:
        return False, "username and password are required"

    if devid is None or devpassword is None:
        try:
            cfg = load_config()
        except Exception as exc:
            scraper_logger.warning("Failed to load config for dev credentials: %s", exc)
            cfg = None
        if devid is None:
            devid = (getattr(cfg, "screenscraper_devid", None) or "SpinDoctor")
        if devpassword is None:
            devpassword = (getattr(cfg, "screenscraper_devpassword", None)
                           or "SpinDoctor")

    params = {
        "devid": devid,
        "devpassword": devpassword,
        "softname": "SpinDoctor",
        "ssid": username,
        "sspassword": password,
        "output": "json",
    }
    # ``devid`` is the developer-credential ScreenScraper issues per
    # application; surfacing it in every message lets the user
    # distinguish "my user/password is wrong" from "the SpinDoctor
    # default devid has been blocked/changed upstream". Never echo
    # ``devpassword`` — it doesn't belong in any UI surface.
    devid_str = devid or ""
    # presence-only summary of what was actually sent on the wire, so a
    # 403 is debuggable from the failure message alone.
    sent_summary = (
        f"sent ssid='{username}' (password set: yes), devid={devid_str}"
    )
    url = f"{SCREENSCRAPER_API}/ssuserInfos.php"
    try:
        resp = request_get(url, params=params, timeout=timeout)
    except requests.RequestException as e:
        _log_http("screenscraper.verify", "GET", url, params, None, "", error=e)
        return False, f"Network error: {_redact_error_str(e, params)} ({sent_summary})"

    body = _redact_text(resp.text or "", params)
    _log_http("screenscraper.verify", "GET", url, params, resp.status_code, body)

    if resp.status_code in (401, 403):
        msg = f"Authentication rejected (HTTP {resp.status_code}, {sent_summary})"
        # ScreenScraper rejects the *whole request* with 403 when devid /
        # devpassword aren't a registered developer pair — regardless of
        # whether ssid / sspassword would otherwise be valid. The bundled
        # "SpinDoctor" placeholder is the most common cause of this in
        # the wild; surface it explicitly so users stop chasing their
        # user credentials instead of their dev credentials.
        if devid in _SCREENSCRAPER_PLACEHOLDER_DEVIDS:
            msg += (
                ". The bundled developer credentials (devid='SpinDoctor') "
                "are not registered with ScreenScraper and will never "
                "authenticate. ScreenScraper gives a program's developer a "
                "devid and devpassword on request, through its forum: "
                f"{SCREENSCRAPER_DEVELOPER_REQUEST_URL} (a member account "
                "from the sign-up page is only the user login). Set them via "
                "Setup → ScreenScraper devid / devpassword "
                "(or `spindoctor config set screenscraper_devid <value>` "
                "and `screenscraper_devpassword`)."
            )
        return False, _failure_with_body(msg, body)
    if resp.status_code >= 500:
        return False, _failure_with_body(
            f"ScreenScraper server error (HTTP {resp.status_code}, devid={devid_str})",
            body,
        )
    if resp.status_code != 200:
        return False, _failure_with_body(
            f"Unexpected HTTP {resp.status_code} ({sent_summary})", body,
        )

    # ScreenScraper signals auth errors via a JSON `erreur` key with a 200
    # status, or sometimes via a plain-text body that doesn't parse as JSON.
    try:
        data = resp.json()
    except ValueError:
        text = body.strip()
        # The auth-failure body is short ("Erreur de login : ..."). Anything
        # else is more useful as a truncated snippet than as "ok".
        snippet = text[:200] if text else "no response body"
        return False, f"Unexpected response: {snippet} ({sent_summary})"

    response = data.get("response") or {}
    if "erreur" in data:
        err = str(data["erreur"]).strip() or "ScreenScraper rejected the credentials"
        return False, f"{err} ({sent_summary})"
    ssuser = response.get("ssuser")
    if not isinstance(ssuser, dict):
        return False, f"ScreenScraper response did not include ssuser ({sent_summary})"

    user_id = ssuser.get("id") or username
    level = ssuser.get("niveau") or ssuser.get("level") or "?"
    max_threads = ssuser.get("maxthreads") or ssuser.get("requestsmax") or ""
    extra = f", threads {max_threads}" if max_threads else ""
    return True, (
        f"OK \u2014 user '{user_id}', level {level}{extra}, devid={devid_str}"
    )


def verify_thegamesdb(api_key: str, timeout: float = 8.0) -> tuple[bool, str]:
    """Probe TheGamesDB to validate an API key.

    Hits ``/Games/ByGameName`` with a trivial query — the same endpoint
    used by the live client — and inspects the response code + remaining
    monthly-allowance counter. Conservatively rejects an HTTP 200 that
    carries no per-key allowance fields at all; TheGamesDB has been
    observed to return 200 with public/anonymous data for some
    invalid keys, which would otherwise present as a fake "OK" in the
    Setup tab Test credentials button.
    """
    if not api_key:
        return False, "API key is required"

    # Obviously-malformed keys never reach TheGamesDB — saves a
    # round-trip and gives the user a clearer message than the API's
    # generic error.
    if any(ch.isspace() for ch in api_key) or len(api_key) < 8:
        return False, "API key looks malformed — refusing to send."

    params = {"apikey": api_key, "name": "test"}
    url = f"{THEGAMESDB_API}/Games/ByGameName"
    try:
        resp = request_get(url, params=params, timeout=timeout)
    except requests.RequestException as e:
        _log_http("thegamesdb.verify", "GET", url, params, None, "", error=e)
        return False, f"Network error: {_redact_error_str(e, params)}"

    body = _redact_text(resp.text or "", params)
    _log_http("thegamesdb.verify", "GET", url, params, resp.status_code, body)

    if resp.status_code in (401, 403):
        return False, _failure_with_body(f"Invalid API key (HTTP {resp.status_code})", body)
    if resp.status_code == 429:
        return False, _failure_with_body(
            "Rate limited (HTTP 429) \u2014 key may be exhausted", body,
        )
    if resp.status_code >= 500:
        return False, _failure_with_body(
            f"TheGamesDB server error (HTTP {resp.status_code})", body,
        )
    if resp.status_code != 200:
        return False, _failure_with_body(
            f"Unexpected HTTP {resp.status_code}", body,
        )

    try:
        data = resp.json()
    except ValueError:
        return False, _failure_with_body("Response was not valid JSON", body)

    code = data.get("code")
    if code in (401, 403):
        return False, str(data.get("status") or "Invalid API key")
    if code and code != 200:
        return False, f"{data.get('status') or 'Error'} (code {code})"

    # A valid authenticated response always carries at least one
    # ``*allowance*`` field (``remaining_monthly_allowance``,
    # ``extended_allowance``, ``allowance_refresh_timer``, etc.). If
    # ``code == 200`` and *none* of those are present, treat as
    # anonymous / un-authenticated and refuse to report success — this
    # is the failure mode where TheGamesDB returns OK + public data
    # for an empty / invalid key.
    has_allowance = any(
        k for k in data if isinstance(k, str) and "allowance" in k.lower()
    )
    if not has_allowance:
        return False, (
            "Suspicious 200 \u2014 response carries no per-key allowance "
            "counter. Treating as invalid."
        )

    remaining = data.get("remaining_monthly_allowance")
    if remaining is None:
        return True, "OK"
    return True, f"OK \u2014 {remaining} monthly requests remaining"


# ─── factory ──────────────────────────────────────────────────────────────────

# ─── ID / URL extraction helpers ─────────────────────────────────────────────
#
# Each helper accepts either a bare numeric ID or a full browser URL copied
# from the scraper / store site.  Stripping happens here (shared by both the
# CLI `config game-override set` command and the GUI save handler) so the
# user never has to manually extract an ID from a URL.

_SS_GAMEID_RE = re.compile(r"gameid=(\d+)", re.IGNORECASE)
_TGDB_ID_RE   = re.compile(r"(?:[?&]id=|/game/)(\d+)", re.IGNORECASE)
_STEAM_APP_RE = re.compile(r"/app/(\d+)|steam://store/(\d+)", re.IGNORECASE)


def extract_screenscraper_id(value: str) -> Optional[int]:
    """Return a ScreenScraper game ID from a bare integer string or a URL.

    Accepts "5775" or "https://www.screenscraper.fr/gameinfos.php?gameid=5775".
    Returns None when *value* doesn't look like either form.
    """
    v = value.strip()
    m = _SS_GAMEID_RE.search(v)
    if m:
        return int(m.group(1))
    if v.isdigit():
        return int(v)
    return None


def extract_thegamesdb_id(value: str) -> Optional[int]:
    """Return a TheGamesDB game ID from a bare integer string or a URL.

    Accepts "11251", "https://thegamesdb.net/game.php?id=11251", or
    "https://www.thegamesdb.net/game/11251/".
    Returns None when *value* doesn't look like either form.
    """
    v = value.strip()
    m = _TGDB_ID_RE.search(v)
    if m:
        return int(m.group(1))
    if v.isdigit():
        return int(v)
    return None


def extract_steam_app_id(value: str) -> Optional[str]:
    """Return a Steam App ID string from a bare numeric string or a store URL.

    Accepts "1145360", "https://store.steampowered.com/app/1145360/Hades/",
    "https://store.steampowered.com/app/1145360", or "steam://store/1145360".
    Returns None when *value* doesn't parse as either form.
    """
    v = value.strip()
    if v.isdigit():
        return v
    m = _STEAM_APP_RE.search(v)
    if m:
        return m.group(1) or m.group(2)
    return None


# ─── Steam Store client ───────────────────────────────────────────────────────

_STEAM_API = "https://store.steampowered.com/api"

# Where Steam keeps an app's library logo (the transparent title logo the
# Steam client shows over the library art). ``appdetails`` doesn't name it;
# most apps keep it as logo.png in their store asset folder, under both the
# current address and the older CDN one. Newer apps keep their art in hashed
# folders (``…/apps/<id>/<hash>/header.jpg``) whose logo no store API names,
# so those get no logo candidate and keep the header banner only.
_STEAM_LOGO_URLS = (
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app_id}/logo.png",
    "https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/logo.png",
)


def _steam_logo_urls(app_id: str, header: str = "") -> list[str]:
    """The addresses Steam's library logo for *app_id* may be at, best first.

    The asset folder of the app's own *header* image comes first (its host
    and path form, any hashed folder after the app ID left out), so a moved
    CDN is followed; then the known current and older addresses.
    """
    app_id = str(app_id)
    urls: list[str] = []
    m = re.match(r"(https?://[^/?#]+/(?:store_item_assets/)?steam/apps/" + re.escape(app_id) + r"/)",
                 header or "", re.IGNORECASE)
    if m:
        urls.append(m.group(1) + "logo.png")
    for form in _STEAM_LOGO_URLS:
        url = form.format(app_id=app_id)
        if url not in urls:
            urls.append(url)
    return urls


# A logo.png can be there and still show nothing: Phonopolis's (app 1206070)
# is a 639x360 picture whose every pixel is transparent. Pixels at least 1/8
# opaque count as visible, and a logo with fewer of them than this share of
# its picture is empty. Steam logos fill far more than that, and so does every
# wheel logo of a real cabinet (5,864 of them, none under 1 %).
_LOGO_ALPHA_VISIBLE = 32
_LOGO_MIN_VISIBLE = 0.002
# A logo whose solid pixels (half opaque or more) are nearly all darker than
# this luminance is black lettering, which a dark wheel all but hides
# (Armikrog's, app 334120).
_LOGO_DARK = 32
_LOGO_DARK_SHARE = 0.95


def _logo_trouble(data: bytes) -> str:
    """What is wrong with the clear logo picture *data*, judged by its pixels.

    ``"empty"`` when it shows nothing or almost nothing, ``"dark"`` when it
    is almost all near black, ``""`` when it looks fine or can't be judged
    (no Pillow, or bytes Pillow can't read).
    """
    try:
        import io

        from PIL import Image  # type: ignore[import]
    except ImportError:
        return ""
    try:
        with Image.open(io.BytesIO(data)) as img:
            rgba = img.convert("RGBA")
    except Exception:
        return ""
    alpha = rgba.getchannel("A")
    if sum(alpha.histogram()[_LOGO_ALPHA_VISIBLE:]) / (rgba.width * rgba.height) < _LOGO_MIN_VISIBLE:
        return "empty"
    solid = alpha.point(lambda v: 255 if v >= 128 else 0)
    lum = rgba.convert("L").histogram(mask=solid)
    if sum(lum) and sum(lum[:_LOGO_DARK]) >= _LOGO_DARK_SHARE * sum(lum):
        return "dark"
    return ""


class SteamClient:
    """Steam Store API client for per-game media lookup by App ID.

    Requires no authentication — uses the public ``appdetails`` endpoint.
    Only useful for PC/Steam games; gracefully returns None for any app ID
    that doesn't exist or returns a non-success response.

    Media slots populated:
      * ``video``       — MP4 trailer(s) from the ``movies`` array
      * ``snap``        — full-resolution screenshots from the ``screenshots`` array
      * ``background``  — same screenshot list as ``snap``; first screenshot used as
                          the per-game background (``Images\\Backgrounds\\``)
      * ``artwork``     — the game's header capsule image (``header_image``)
      * ``wheel``       — Steam's transparent library logo (``logo.png``) when the
                          app has one at a known address that shows something,
                          then the same header image: a rectangular banner, not
                          a transparent logo, but usable as a wheel image when
                          no better source exists.
    """

    def __init__(self, rate_limit: float = 1.0):
        self._limiter = RateLimiter(rate_limit)
        self._session = make_session()
        # One line each about the last fetch_by_app_id's wheel candidates
        # (a logo left out as empty, or one that is near black), for the
        # caller to show.
        self.notes: list[str] = []

    def fetch_by_app_id(self, app_id: str) -> Optional[GameMetadata]:
        """Fetch full game details + media candidates from Steam by App ID.

        Returns a :class:`GameMetadata` with ``video``, ``snap``,
        ``artwork`` and ``wheel`` candidates populated (the wheel's first is
        the app's clear logo when Steam has one, see :meth:`_clear_logo`),
        or ``None`` if the App ID is not found or the request fails.
        """
        self.notes = []
        self._limiter.wait()
        params = {
            "appids": app_id,
            "cc": "us",
            "l": "en",
            "filters": "basic,screenshots,movies",
        }
        url = f"{_STEAM_API}/appdetails"
        try:
            resp = self._session.get(url, params=params, timeout=15)
            _log_http("steam.fetch_by_app_id", "GET", url, params,
                      resp.status_code, resp.text or "")
            resp.raise_for_status()
            outer = resp.json()
        except Exception as exc:
            _log_http("steam.fetch_by_app_id", "GET", url, params,
                      None, "", error=exc)
            raise MetadataError(f"Steam fetch failed: {exc}") from exc

        entry = outer.get(str(app_id), {})
        if not entry.get("success"):
            return None
        data = entry.get("data") or {}
        if not data:
            return None

        meta = _parse_steam(app_id, data)
        if meta is not None:
            # The clear logo is what a wheel shows; the header banner stays
            # as the fallback candidate behind it.
            logo = self._clear_logo(app_id, data.get("header_image") or "")
            if logo is not None:
                meta.media_candidates["wheel"] = [logo] + meta.media_candidates.get("wheel", [])
            # Fetch size/duration metadata for video candidates.
            for cand in meta.media_candidates.get("video", []):
                if cand.format == "m3u8":
                    cand.duration_secs, cand.size_by_height = _hls_duration(cand.url, self._session)
                    if cand.size_by_height:
                        cand.estimated_bytes = cand.size_by_height[max(cand.size_by_height)]
                else:
                    # MP4 highlight: HEAD request for Content-Length (no body download needed).
                    try:
                        r = self._session.head(cand.url, timeout=5, allow_redirects=True)
                        cl = r.headers.get("Content-Length")
                        if cl:
                            cand.estimated_bytes = int(cl)
                    except Exception:
                        pass
        return meta

    def _clear_logo(self, app_id: str, header: str) -> Optional[MediaCandidate]:
        """Steam's transparent library logo for *app_id*, or None.

        Each address :func:`_steam_logo_urls` gives gets a HEAD request, and
        the first that answers 200 with a picture is the candidate. A 404 (no
        logo, or one kept only in a hashed folder) or a failed request moves
        on to the next address.

        That picture is then downloaded and its pixels looked at
        (:func:`_logo_trouble`). One that shows nothing isn't offered (the
        other addresses serve the same file), so the banner stays the first
        candidate; one that is near black is offered as "clear logo
        (near-black)". Either way a line goes to :attr:`notes`. When the
        picture can't be fetched or read, the logo is offered as before.
        """
        for url in _steam_logo_urls(app_id, header):
            try:
                r = self._session.head(url, timeout=5, allow_redirects=True)
            except Exception as exc:
                _log_http("steam.logo", "HEAD", url, None, None, "", error=exc)
                continue
            _log_http("steam.logo", "HEAD", url, None, r.status_code, "")
            kind = ((getattr(r, "headers", None) or {}).get("Content-Type") or "").lower()
            if r.status_code == 200 and kind.startswith("image/"):
                trouble = self._logo_trouble_at(url)
                if trouble == "empty":
                    self.notes.append(f"Steam's clear logo shows nothing, so it isn't offered: {url}")
                    return None
                if trouble == "dark":
                    self.notes.append(f"Steam's clear logo is near black and may not show on a "
                                      f"dark wheel: {url}")
                    return MediaCandidate(url=url, source_type="clear logo (near-black)", format="png")
                return MediaCandidate(url=url, source_type="clear logo", format="png")
        return None

    def _logo_trouble_at(self, url: str) -> str:
        """:func:`_logo_trouble` for the picture at *url* ("" when it can't be
        fetched)."""
        try:
            r = self._session.get(url, timeout=15)
        except Exception as exc:
            _log_http("steam.logo", "GET", url, None, None, "", error=exc)
            return ""
        _log_http("steam.logo", "GET", url, None, r.status_code, "")
        if r.status_code != 200:
            return ""
        return _logo_trouble(getattr(r, "content", None) or b"")

    def search(self, game_name: str, max_results: int = 8) -> list[dict]:
        """Search the Steam store for matching titles.

        Returns a list of ``{"appid": str, "name": str}`` dicts, best match
        first (Steam's own relevance ordering).  Useful for discovering an App
        ID when only the game name is known; the caller should call
        :meth:`fetch_by_app_id` with the chosen ID to get full media.
        """
        self._limiter.wait()
        params = {"term": game_name, "cc": "us", "l": "en", "count": max_results}
        url = "https://store.steampowered.com/api/storesearch/"
        try:
            resp = self._session.get(url, params=params, timeout=15)
            _log_http("steam.search", "GET", url, params,
                      resp.status_code, resp.text or "")
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            _log_http("steam.search", "GET", url, params, None, "", error=exc)
            raise MetadataError(f"Steam search failed: {exc}") from exc

        items = data.get("items") or []
        items = [item for item in items if item.get("type") == "game"] or items
        return [
            {"appid": str(item["id"]), "name": item.get("name", "")}
            for item in items
            if item.get("id")
        ]


def _parse_steam(app_id: str, data: dict) -> GameMetadata:
    """Convert a Steam ``appdetails`` ``data`` block into a :class:`GameMetadata`."""
    candidates: dict[str, list[MediaCandidate]] = {}

    # Videos — collect both direct MP4 and HLS candidates for every movie entry.
    # Steam frequently provides both: mp4.max is often a short highlight/autoplay
    # clip (~10-15 s) used on store browse pages, while hls_h264 is the full-length
    # trailer.  Offering both lets the user pick whichever they need — the MP4 for
    # a quick direct download, the HLS for the complete video (requires ffmpeg).
    movies = data.get("movies") or []
    video_cands: list[MediaCandidate] = []
    for movie in movies:
        name = movie.get("name") or ""
        mp4_url = (movie.get("mp4") or {}).get("max") or (movie.get("mp4") or {}).get("480") or ""
        hls_url = movie.get("hls_h264") or ""
        if mp4_url:
            video_cands.append(MediaCandidate(
                url=mp4_url,
                source_type="trailer",
                format="mp4",
                version=name,
            ))
        if hls_url:
            video_cands.append(MediaCandidate(
                url=hls_url,
                source_type="trailer",
                format="m3u8",
                version=name,
            ))
    if video_cands:
        candidates["video"] = video_cands
        candidates["trailer"] = video_cands  # same candidates, both slots

    # Screenshots — full-resolution path.
    screenshots = data.get("screenshots") or []
    snap_cands: list[MediaCandidate] = []
    for i, ss in enumerate(screenshots):
        full_url = ss.get("path_full") or ""
        if not full_url:
            continue
        ext = Path(full_url.split("?")[0]).suffix.lstrip(".") or "jpg"
        snap_cands.append(MediaCandidate(
            url=full_url,
            source_type="screenshot",
            format=ext,
            version=f"screenshot {i + 1}",
        ))
    if snap_cands:
        candidates["snap"] = snap_cands
        candidates["background"] = snap_cands

    # Artwork / Wheel — single header / capsule image.
    # The header is a rectangular banner (not a transparent logo), but it can
    # serve as a wheel image when no better alternative exists.
    header = data.get("header_image") or ""
    if header:
        ext = Path(header.split("?")[0]).suffix.lstrip(".") or "jpg"
        header_cand = MediaCandidate(url=header, source_type="header", format=ext)
        candidates["artwork"] = [header_cand]
        candidates["wheel"] = [header_cand]

    def _first(slot: str) -> str:
        cs = candidates.get(slot)
        return cs[0].url if cs else ""

    source_url = f"https://store.steampowered.com/app/{app_id}/"
    meta = GameMetadata(
        name=data.get("name") or app_id,
        description=data.get("short_description") or "",
        source="steam",
        source_id=str(app_id),
        source_url=source_url,
        snap_url=_first("snap"),
        background_url=_first("background"),
        video_url=_first("video"),
        trailer_url=_first("trailer"),
        artwork_url=_first("artwork"),
    )
    meta.media_candidates = candidates
    return meta


# ─── LaunchBox ────────────────────────────────────────────────────────────────

class LaunchBoxClient:
    """LaunchBox Games Database, read from the local copy that
    ``spindoctor launchbox-db update --apply`` keeps (see :mod:`spindoctor.launchbox`).

    Lookups are local: no key, no request allowance, nothing cached by
    :class:`MetadataCache`. Only the images ``fetch-media --apply``
    downloads go over the network.
    """

    source_name = "launchbox"
    _cache = None

    def __init__(self, index_path: Optional[Path] = None):
        from . import launchbox as lb

        self._lb = lb
        path = Path(index_path) if index_path else lb.LAUNCHBOX_DIR / lb.INDEX_NAME
        try:
            self._index = lb.LaunchBoxIndex(path)
        except lb.LaunchBoxError as e:
            raise MetadataError(str(e)) from e

    def _platforms(self, system_name: str) -> list[str]:
        return self._lb.platforms_for(system_name, self._index.platforms())

    def _candidate(self, img, donor_platform: str = "") -> MediaCandidate:
        fname = img["file"]
        return MediaCandidate(url=self._lb.IMAGE_BASE + quote(fname), region=img["region"] or "",
                              format=Path(fname).suffix.lstrip(".").lower(),
                              source_type=img["type"], borrowed_from=donor_platform)

    def _meta(self, game_name: str, row, score: float,
              platforms: Optional[list[str]] = None) -> GameMetadata:
        lb = self._lb
        prefs = lb.region_order(game_name)
        region_rank = {r: i for i, r in enumerate(prefs)}
        type_rank = {t: i for i, t in enumerate(lb.IMAGE_SLOTS)}
        found: dict[str, list[tuple]] = {}
        for n, img in enumerate(self._index.images(row["id"])):
            slot = lb.IMAGE_SLOTS.get(img["type"])
            if not slot:
                continue
            found.setdefault(slot, []).append((
                type_rank[img["type"]], region_rank.get(img["region"] or "", len(prefs)), n,
                self._candidate(img),
            ))
        candidates = {slot: [c[-1] for c in sorted(items, key=lambda c: c[:3])]
                      for slot, items in found.items()}
        if "wheel" not in candidates:
            # No logo on the matched entry: the same game's logo from another
            # version by the same maker (a Vita game's PS4 or PC release).
            lent = lb.logo_donor(self._index, row, (lb.name_key(game_name), lb.name_key(row["name"])),
                                 platforms or [row["platform"]], prefs)
            if lent:
                donor, logos = lent
                candidates["wheel"] = [self._candidate(img, donor["platform"]) for img in logos]
        genres = [g.strip() for g in (row["genres"] or "").split(";") if g.strip()]
        meta = GameMetadata(
            name=row["name"],
            manufacturer=row["developer"] or row["publisher"] or "",
            year=(row["year"] or "")[:4],
            genre=genres[0] if genres else "",
            rating=row["esrb"] or "",
            players=row["players"] or "",
            source="launchbox",
            source_id=str(row["id"]),
            source_url=lb.GAME_PAGE + str(row["id"]),
            match_score=score,
        )
        meta.media_candidates = candidates
        for slot, cands in candidates.items():
            setattr(meta, f"{slot}_url", cands[0].url)
        return meta

    def fetch_with_search(self, game_name: str, system_name: str,
                          threshold: float = 0.80) -> list[GameMetadata]:
        platforms = self._platforms(system_name)
        key = self._lb.name_key(game_name)
        if not platforms or not key:
            return []
        rows = self._index.exact(platforms, key)
        if rows:
            return [self._meta(game_name, r, 1.0, platforms) for r in rows[:5]]
        return [self._meta(game_name, r, s, platforms)
                for r, s in self._index.fuzzy(platforms, key, threshold)]

    def fetch(self, game_name: str, system_name: str) -> Optional[GameMetadata]:
        results = self.fetch_with_search(game_name, system_name)
        return results[0] if results else None

    def search(self, game_name: str, system_name: str, max_results: int = 8) -> list[GameMetadata]:
        return self.fetch_with_search(game_name, system_name, threshold=0.6)[:max_results]


# ─── libretro thumbnails ──────────────────────────────────────────────────────

class LibretroClient:
    """libretro-thumbnails (see :mod:`spindoctor.libretro`): box art,
    screenshots, title screens and, for some systems, logos, matched by the
    No-Intro / Redump file name. No key, no request allowance, no metadata.
    """

    source_name = "libretro"
    _cache = None

    def __init__(self, session=None, cache_dir: Optional[Path] = None, ttl_days: int = 30,
                 refresh: bool = False):
        from . import libretro as lr

        self._lr = lr
        self._session = session or make_session()
        self._listings = lr.ListingCache(self._session, cache_dir, ttl_days, refresh=refresh)

    def _from_listing(self, listing, game_name: str, threshold: float) -> Optional[GameMetadata]:
        lr = self._lr
        found: dict[str, tuple] = {}
        for folder, slot in lr.FOLDER_SLOTS.items():
            hit = lr.best_stem(listing, folder, game_name, threshold)
            if not hit:
                continue
            stem, score = hit
            path, is_link = listing.files[folder][stem]
            if is_link:
                path = lr.resolve_link(self._session, listing.repo, listing.branch, path)
                if not path:
                    continue
            found[slot] = (stem, score, folder, lr.raw_url(listing.repo, listing.branch, path))
        return self._meta(listing.repo, found)

    def _from_names(self, repo: str, game_name: str) -> Optional[GameMetadata]:
        """No listing: check the exact file names, one HEAD request each."""
        lr = self._lr
        stem = lr.file_stem(game_name)
        found: dict[str, tuple] = {}
        for folder, slot in lr.FOLDER_SLOTS.items():
            path = f"{folder}/{stem}.png"
            if lr.exists(self._session, repo, lr.BRANCHES[0], path):
                found[slot] = (stem, 1.0, folder, lr.raw_url(repo, lr.BRANCHES[0], path))
        return self._meta(repo, found)

    def _meta(self, repo: str, found: dict[str, tuple]) -> Optional[GameMetadata]:
        if not found:
            return None
        stem, score = max(((f[0], f[1]) for f in found.values()), key=lambda f: f[1])
        meta = GameMetadata(
            name=stem, source="libretro", source_id=f"{repo}/{stem}",
            source_url=self._lr.REPO_PAGE.format(repo=repo), match_score=score,
        )
        for slot, (_s, _score, folder, url) in found.items():
            setattr(meta, f"{slot}_url", url)
            meta.media_candidates[slot] = [MediaCandidate(url=url, source_type=folder, format="png")]
        return meta

    def fetch_with_search(self, game_name: str, system_name: str,
                          threshold: float = 0.80) -> list[GameMetadata]:
        for repo in self._lr.repos_for(system_name):
            listing = self._listings.get(repo)
            meta = (self._from_listing(listing, game_name, threshold) if listing is not None
                    else self._from_names(repo, game_name))
            if meta is not None:
                return [meta]
        return []

    def fetch(self, game_name: str, system_name: str) -> Optional[GameMetadata]:
        results = self.fetch_with_search(game_name, system_name)
        return results[0] if results else None

    def search(self, game_name: str, system_name: str, max_results: int = 8) -> list[GameMetadata]:
        return self.fetch_with_search(game_name, system_name, threshold=0.6)[:max_results]


# ─── ArcadeDB ─────────────────────────────────────────────────────────────────

ARCADEDB_API = "https://adb.arcadeitalia.net/service_scraper.php"
# MAME set names: what an arcade wheel's database names its games. Anything
# else (a console's "Title (USA)") isn't sent, so console wheels cost nothing.
_MAME_SET = re.compile(r"[a-z0-9_]{1,24}")

# ArcadeDB field → HyperSpin media slot, best first.
_ARCADEDB_SLOTS: tuple[tuple[str, str, str], ...] = (
    ("video", "url_video_shortplay", "mp4"),
    ("video", "url_video_shortplay_hd", "mp4"),
    ("snap", "url_image_ingame", "png"),
    ("title", "url_image_title", "png"),
    ("artwork", "url_image_flyer", "png"),
    ("artwork", "url_image_cabinet", "png"),
)


def _parse_arcadedb(row: dict) -> GameMetadata:
    set_name = str(row.get("game_name") or "")
    meta = GameMetadata(
        name=str(row.get("title") or set_name),
        manufacturer=str(row.get("manufacturer") or ""),
        year=str(row.get("year") or "")[:4],
        genre=str(row.get("genre") or ""),
        players=str(row.get("players") or ""),
        source="arcadedb",
        source_id=set_name,
        source_url=str(row.get("url") or ""),
        match_score=1.0,                 # asked by exact set name
    )
    for slot, field_name, fmt in _ARCADEDB_SLOTS:
        url = str(row.get(field_name) or "")
        if not url:
            continue
        meta.media_candidates.setdefault(slot, []).append(
            MediaCandidate(url=url, format=fmt, source_type=field_name[4:]))
        if not getattr(meta, f"{slot}_url", ""):
            setattr(meta, f"{slot}_url", url)
    return meta


class ArcadeDBClient(_FetchWithSearchMixin):
    """ArcadeDB (adb.arcadeitalia.net): MAME games by set name.

    No key. Gives a short gameplay video (SD, and HD as a second choice),
    in-game, title, flyer and cabinet pictures, and title, maker, year,
    genre and players. Only names shaped like MAME sets are asked.
    """

    source_name = "arcadedb"

    def __init__(self, rate_limit: float = 1.0, cache: Optional["MetadataCache"] = None):
        self._limiter = RateLimiter(rate_limit)
        self._session = make_session()
        self._cache = cache
        # fetch_with_search() asks search() after a miss; both would send the
        # same request, so the last answer is kept.
        self._last: Optional[tuple[str, Optional[GameMetadata]]] = None

    def fetch(self, game_name: str, system_name: str) -> Optional[GameMetadata]:
        if not _MAME_SET.fullmatch(game_name or ""):
            return None
        if self._last is not None and self._last[0] == game_name:
            return self._last[1]
        self._limiter.wait()
        params = {"ajax": "query_mame", "use_parent": "1", "game_name": game_name}
        try:
            resp = self._session.get(ARCADEDB_API, params=params, timeout=20)
        except requests.RequestException as e:
            _log_http("arcadedb.fetch", "GET", ARCADEDB_API, params, None, "", error=e)
            raise MetadataError(f"ArcadeDB fetch failed: {e}") from e
        _log_http("arcadedb.fetch", "GET", ARCADEDB_API, params,
                  resp.status_code, resp.text or "")
        if resp.status_code == 400:
            # ArcadeDB answers "400 Bad Request" (an HTML page) for a set
            # name it doesn't know, e.g. a wheel-only name like a Xbox port's.
            self._last = (game_name, None)
            return None
        try:
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            raise MetadataError(_api_failure("ArcadeDB fetch failed", e, resp, params)) from e
        rows = _as_dict(data).get("result") or []
        row = next((r for r in rows if isinstance(r, dict)
                    and str(r.get("game_name") or "") == game_name), None)
        meta = None
        if row:
            with _parse_guard("ArcadeDB", game_name):
                meta = _parse_arcadedb(row)
        self._last = (game_name, meta)
        return meta

    def search(self, game_name: str, system_name: str) -> list[GameMetadata]:
        meta = self.fetch(game_name, system_name)
        return [meta] if meta else []


# ─── several sources in turn ──────────────────────────────────────────────────

# Every name `--source` and `default_metadata_source` accept; a comma list of
# the single sources asks them in that order.
SINGLE_SOURCES = ("screenscraper", "thegamesdb", "launchbox", "libretro", "arcadedb")
SOURCE_ALIASES = ("auto", "both", "combined")
_SOURCE_LABELS = {"screenscraper": "ScreenScraper", "thegamesdb": "TheGamesDB",
                  "launchbox": "LaunchBox", "libretro": "libretro", "arcadedb": "ArcadeDB"}


def parse_source_list(value: Optional[str]) -> list[str]:
    """``"launchbox, thegamesdb"`` → ``["launchbox", "thegamesdb"]``.

    Raises ``ValueError`` naming an unknown source, or an alias such as
    ``both`` used inside a list.
    """
    parts = [p.strip().lower() for p in (value or "").split(",") if p.strip()]
    if len(parts) <= 1:
        # One name is passed on as it is: build_client treats an unknown
        # single value as "auto", as it always has.
        return parts
    bad = [p for p in parts if p not in SINGLE_SOURCES]
    if bad:
        raise ValueError(
            f"unknown source {bad[0]!r} in a list (use {', '.join(SINGLE_SOURCES)})"
        )
    return list(dict.fromkeys(parts))


_MEDIA_SLOTS = ("wheel", "background", "artwork", "title", "snap", "fade",
                "video", "trailer", "sound", "theme")
_META_FIELDS = ("description", "manufacturer", "year", "genre", "rating", "players")


def sources_used(client) -> list[str]:
    """The names of the sources *client* asks, in order, for people to read."""
    names = getattr(client, "names", None) or [getattr(client, "source_name", "")]
    return [_SOURCE_LABELS.get(name, name) for name in names if name]


class _SeveralSources:
    """What clients that ask several sources share: one that refuses the login
    isn't asked again, and the others go on."""

    def _ask(self, name: str, question, *args, **options):
        refusals = self.__dict__.setdefault("_refusals", {})
        if name in refusals:
            raise MetadataError(refusals[name])
        try:
            return question(*args, **options)
        except MetadataError as e:
            if is_refusal(str(e)) and not _is_too_fast(str(e)):
                refusals[name] = str(e)
            raise

    @staticmethod
    def _failure(errors: list[str], answered: bool) -> MetadataError:
        """The error for a game no source gave; *answered* when one of them
        could be asked."""
        error = MetadataError("; ".join(errors))
        error.source_errors, error.answered = tuple(errors), answered
        return error


class ChainedMetadataClient(_SeveralSources):
    """Asks several sources in turn; later ones fill what earlier ones lack.

    The first source whose best match clears the match threshold supplies
    the game (else the first that found anything). Each later source with a
    match above the threshold fills the media slots and metadata fields
    still empty. When ``wanted_types`` is set (``fetch-media`` sets it to the
    types a game is missing), sources after the first that has them all
    aren't asked, so a quota-limited source last in the list is only used
    for what the others don't have.

    A source whose ID is set for the game (``config game-override``) goes
    first and decides which game it is.
    """

    source_name = "chain"
    _cache = None

    def __init__(self, clients: list, names: Optional[list[str]] = None):
        self.clients = list(clients)
        self.names = list(names or [getattr(c, "source_name", "?") for c in self.clients])
        self.wanted_types: Optional[set] = None
        self.source_errors: tuple = ()   # see _FetchWithSearchMixin

    def load_media(self, meta: GameMetadata) -> None:
        for name, client in zip(self.names, self.clients):
            if name == meta.source and hasattr(client, "load_media"):
                client.load_media(meta)

    def _covered(self, meta: GameMetadata) -> bool:
        wanted = self.wanted_types
        return bool(wanted) and all(getattr(meta, f"{t}_url", "") for t in wanted)

    @staticmethod
    def _fill(base: GameMetadata, other: GameMetadata) -> None:
        for slot in _MEDIA_SLOTS:
            if not getattr(base, f"{slot}_url", "") and getattr(other, f"{slot}_url", ""):
                setattr(base, f"{slot}_url", getattr(other, f"{slot}_url"))
                cands = (other.media_candidates or {}).get(slot)
                if cands:
                    base.media_candidates[slot] = cands
        for name in _META_FIELDS:
            if not getattr(base, name, "") and getattr(other, name, ""):
                setattr(base, name, getattr(other, name))

    def _merge(self, found: list[list[GameMetadata]], threshold: float) -> GameMetadata:
        import copy

        tops = [rs[0] for rs in found]
        good = [t for t in tops if t.match_score >= threshold]
        chosen = good[0] if good else tops[0]
        base = copy.deepcopy(chosen)
        base.media_candidates = dict(base.media_candidates or {})
        for top in tops:
            if top is not chosen and top.match_score >= threshold:
                self._fill(base, top)
        return base

    def fetch_with_search(self, game_name: str, system_name: str,
                          threshold: float = 0.80) -> list[GameMetadata]:
        found: list[list[GameMetadata]] = []
        errors: list[str] = []
        self.source_errors = ()
        overrides = get_game_override(system_name, game_name)
        sources = sorted(zip(self.names, self.clients), key=lambda s: not overrides.get(f"{s[0]}_id"))
        forced = sum(1 for name, _client in sources if overrides.get(f"{name}_id"))
        asked = 0
        for name, client in sources:
            if found:
                merged = self._merge(found, threshold)
                if merged.match_score >= threshold and self._covered(merged):
                    break
            elif forced and asked == forced:
                break       # the others could only give another game, by its name
            asked += 1
            try:
                results = self._ask(name, client.fetch_with_search, game_name, system_name, threshold=threshold)
            except MetadataError as e:
                errors.append(f"{_SOURCE_LABELS.get(name, name)}: {e}")
                continue
            if results:
                found.append(results)
        if not found:
            if errors:
                raise self._failure(errors, answered=len(errors) < asked)
            return []
        self.source_errors = tuple(errors)
        base = self._merge(found, threshold)
        others = [r for rs in found for r in rs
                  if not (r.source_id == base.source_id and r.source == base.source)]
        return [base] + others

    def fetch(self, game_name: str, system_name: str) -> Optional[GameMetadata]:
        results = self.fetch_with_search(game_name, system_name)
        return results[0] if results else None

    def search(self, game_name: str, system_name: str) -> list[GameMetadata]:
        out: list[GameMetadata] = []
        errors: list[str] = []
        for name, client in zip(self.names, self.clients):
            try:
                out.extend(self._ask(name, client.search, game_name, system_name))
            except MetadataError as e:
                errors.append(f"{_SOURCE_LABELS.get(name, name)}: {e}")
        if not out and errors:
            raise MetadataError("; ".join(errors))
        return out


class CombinedMetadataClient(_SeveralSources, _FetchWithSearchMixin):
    """ScreenScraper primary, TheGamesDB fills any slots SS missed.

    For each game:
    1. Both providers are queried in parallel.
    2. SS metadata and media take full priority.
    3. Any media slot missing from SS is filled from TGDB (e.g. TGDB
       clearlogos fill the wheel slot when SS has no wheel image).
    4. If SS finds nothing, the full TGDB result is used as fallback.

    With an ID set for the game (``config game-override``), the provider it is
    for decides which game it is. The other one goes by the name, which found
    the wrong game before, so it fills media only when its title is that game's.

    When one of them fails, the other's answer is still returned;
    ``source_errors`` then says what is missing from it.
    """

    source_name = "combined"
    names = ("screenscraper", "thegamesdb")

    def __init__(
        self,
        ss_client: "ScreenScraperClient",
        tgdb_client: "TheGamesDBClient",
        cache: "Optional[MetadataCache]" = None,
    ):
        self._ss = ss_client
        self._tgdb = tgdb_client
        self._cache = cache  # enables _FetchWithSearchMixin's cache check

    def load_media(self, meta: GameMetadata) -> None:
        client = {"screenscraper": self._ss, "thegamesdb": self._tgdb}.get(meta.source)
        if client is not None:
            client.load_media(meta)

    def _forced(self, overrides: dict) -> bool:
        return any(overrides.get(f"{name}_id") for name in self.names)

    def _note_errors(self, failed: "dict[str, str]", asked, found: bool) -> None:
        """Keep the failures of a source (name → what went wrong) for the
        caller when another one *found* something; with nothing found they are
        all there is to say."""
        errors = [f"{_SOURCE_LABELS[name]}: {failed[name]}" for name in asked if name in failed]
        if errors and not found:
            raise self._failure(errors, answered=len(errors) < len(asked))
        self.source_errors = tuple(errors)

    def fetch(self, game_name: str, system_name: str) -> "Optional[GameMetadata]":
        found: dict[str, GameMetadata] = {}
        failed: dict[str, str] = {}
        for name, client in (("screenscraper", self._ss), ("thegamesdb", self._tgdb)):
            try:
                meta = self._ask(name, client.fetch, game_name, system_name)
            except MetadataError as e:
                failed[name] = str(e)
                continue
            if meta is not None:
                found[name] = meta

        overrides = get_game_override(system_name, game_name)
        forced = [name for name in self.names if overrides.get(f"{name}_id")]
        deciding = forced or self.names
        first = next((name for name in deciding if name in found), None)
        self._note_errors(failed, self.names if first else deciding, found=first is not None)
        if first is None:
            return None

        base = found.pop(first)
        for name, other in found.items():
            if forced and name not in forced and similarity(other.name, base.name) < 0.80:
                continue
            for slot, cands in (other.media_candidates or {}).items():
                if not base.media_candidates.get(slot):
                    base.media_candidates[slot] = cands
                    # Also sync the scalar shortcut so jobs_for_metadata()
                    # (which reads *_url, not media_candidates) sees the fill.
                    url_attr = f"{slot}_url"
                    if cands and not getattr(base, url_attr, ""):
                        setattr(base, url_attr, cands[0].url)

        return base

    def search(self, game_name: str, system_name: str) -> "list[GameMetadata]":
        overrides = get_game_override(system_name, game_name)
        results_of: dict[str, list[GameMetadata]] = {}
        failed: dict[str, str] = {}
        for name, client in (("screenscraper", self._ss), ("thegamesdb", self._tgdb)):
            results_of[name] = []
            try:
                if overrides.get(f"{name}_id"):
                    forced = self._ask(name, client.fetch, game_name, system_name)
                    results_of[name] = [forced] if forced else []
                else:
                    results_of[name] = self._ask(name, client.search, game_name, system_name)
            except MetadataError as e:
                failed[name] = str(e)
        ss_results, tgdb_results = results_of["screenscraper"], results_of["thegamesdb"]
        self._note_errors(failed, self.names, found=bool(ss_results or tgdb_results))

        seen_ids = {(r.source, r.source_id) for r in ss_results}
        results = ss_results + [r for r in tgdb_results if (r.source, r.source_id) not in seen_ids]
        # Best first, as callers expect; ScreenScraper stays first on a tie.
        results.sort(key=lambda m: m.match_score, reverse=True)
        return results


def _forget_saved_logins(config: Config) -> None:
    """Take the ScreenScraper account out of what released versions cached."""
    from .matcher import MEDIA_CACHE_DIR

    for folder in (METADATA_CACHE_DIR, MEDIA_CACHE_DIR):
        _json_cache.remove_saved_logins(folder, screenscraper_login(config))


def build_client(
    config: Config,
    source: Optional[str] = None,
    use_cache: Optional[bool] = None,
):
    """Return a metadata client for *source*.

    When *source* is None the config ``default_metadata_source`` field is used.
    ``"both"`` and ``"auto"`` (the default) return a
    :class:`CombinedMetadataClient` that queries ScreenScraper first and fills
    any gaps from TheGamesDB, or with only one of their logins configured that
    source's client. ``"launchbox"`` reads the local
    LaunchBox database. A comma list (``"launchbox,thegamesdb"``) returns a
    :class:`ChainedMetadataClient` asking those sources in that order.

    *use_cache* False asks for every game again, and saves the new answers.
    """
    source = source or config.default_metadata_source
    _forget_saved_logins(config)
    try:
        chain = parse_source_list(source)
    except ValueError as e:
        raise MetadataError(f"--source: {e}") from e
    if len(chain) > 1:
        clients = [build_client(config, name, use_cache=use_cache) for name in chain]
        return ChainedMetadataClient(clients, chain)
    if chain:
        source = chain[0]
    refresh = not (config.metadata_cache_enabled if use_cache is None else use_cache)
    cache = build_metadata_cache(config, refresh=refresh) if config.metadata_cache_enabled else None

    has_ss   = bool(config.screenscraper_user and config.screenscraper_pass)
    has_tgdb = bool(config.thegamesdb_key)

    def _make_ss() -> "ScreenScraperClient":
        if not has_ss:
            raise MetadataError(
                "ScreenScraper credentials not configured. "
                "Run: spindoctor config set screenscraper_user <user> screenscraper_pass <pass>"
            )
        return ScreenScraperClient(
            config.screenscraper_user, config.screenscraper_pass, cache=cache,
            devid=config.screenscraper_devid or "SpinDoctor",
            devpassword=config.screenscraper_devpassword or "SpinDoctor",
        )

    def _make_tgdb() -> "TheGamesDBClient":
        if not has_tgdb:
            raise MetadataError(
                "TheGamesDB API key not configured. "
                "Run: spindoctor config set thegamesdb_key <key>"
            )
        return TheGamesDBClient(config.thegamesdb_key, cache=cache)

    if source == "screenscraper":
        return _make_ss()

    if source == "thegamesdb":
        return _make_tgdb()

    if source == "launchbox":
        return LaunchBoxClient()

    if source == "libretro":
        return LibretroClient(ttl_days=config.metadata_cache_ttl_days, refresh=refresh)

    if source == "arcadedb":
        return ArcadeDBClient(cache=cache)

    # "both", "auto" (and any unknown value): whatever credentials are present.
    if has_ss and has_tgdb:
        return CombinedMetadataClient(_make_ss(), _make_tgdb(), cache=cache)
    if has_ss:
        return _make_ss()
    if has_tgdb:
        return _make_tgdb()

    raise MetadataError(
        "No scraper credentials configured. "
        "Run: spindoctor config set screenscraper_user <u> screenscraper_pass <p> "
        "and/or thegamesdb_key <key>"
    )


# ─── parsers ──────────────────────────────────────────────────────────────────

def _metadata_from_dict(entry: dict) -> GameMetadata:
    """Reconstruct GameMetadata from a JSON-serialized dict, including candidates."""
    candidates_raw = entry.get("media_candidates") or {}
    candidates: dict[str, list[MediaCandidate]] = {}
    for slot, items in candidates_raw.items():
        candidates[slot] = [
            MediaCandidate(**{k: v for k, v in item.items()
                              if k in MediaCandidate.__dataclass_fields__})
            for item in items
            if isinstance(item, dict)
        ]
    known = {k: v for k, v in entry.items()
             if k in GameMetadata.__dataclass_fields__ and k != "media_candidates"}
    meta = GameMetadata(**known)
    meta.media_candidates = candidates
    return meta


def _collect_media_candidates(
    medias: list,
    type_keys: tuple[str, ...],
) -> list[MediaCandidate]:
    """Return all matching candidates from a ScreenScraper medias[] array.

    Iterates *all* entries that match any of ``type_keys`` (so different regions
    / versions / formats become separate candidates).  Order: API order, with
    type_keys priority preserved.
    """
    out: list[MediaCandidate] = []
    for type_key in type_keys:
        for m in medias:
            if not isinstance(m, dict):
                continue
            if m.get("type") != type_key:
                continue
            url = m.get("url") or ""
            if not url:
                continue
            out.append(MediaCandidate(
                url=url,
                region=str(m.get("region") or ""),
                version=str(m.get("version") or ""),
                format=str(m.get("format") or ""),
                source_type=type_key,
                width=str(m.get("width") or ""),
                height=str(m.get("height") or ""),
            ))
    return out


# Region preference: us → wor (worldwide) → eu → common Western languages →
# other regions → jp/kr → unknown.  Applied to ScreenScraper candidates so the
# first (auto-picked) candidate is the US/English version where available.
_REGION_PREFERENCE: list[str] = [
    "us", "wor", "eu", "fr", "de", "es", "it", "au", "br", "ru", "kr", "jp", "ss",
]


def _sort_candidates_by_region(cands: list[MediaCandidate]) -> list[MediaCandidate]:
    def _rank(c: MediaCandidate) -> int:
        r = (c.region or "").lower()
        try:
            return _REGION_PREFERENCE.index(r)
        except ValueError:
            return len(_REGION_PREFERENCE)
    return sorted(cands, key=_rank)


# ── TheGamesDB image helpers ──────────────────────────────────────────────────

_TGDB_CDN = "https://cdn.thegamesdb.net/images/original/"

# Maps TheGamesDB image type → HyperSpin media slot.
_TGDB_IMAGE_SLOT: dict[str, str] = {
    "clearlogo":  "wheel",       # transparent logo — ideal wheel art
    "screenshot": "snap",        # in-game screenshot
    "banner":     "background",  # horizontal banner art
    "boxart":     "artwork",     # box art (front/back)
}


def _parse_tgdb_images(images: list[dict], base_url: str = _TGDB_CDN) -> dict[str, list[MediaCandidate]]:
    """Convert a Games/Images response into a media_candidates dict."""
    candidates: dict[str, list[MediaCandidate]] = {}
    for img in images:
        if not isinstance(img, dict):
            continue
        itype = img.get("type", "")
        slot = _TGDB_IMAGE_SLOT.get(itype)
        if not slot:
            continue
        filename = img.get("filename") or ""
        if not filename:
            continue
        url = base_url + filename
        side = img.get("side") or ""
        cand = MediaCandidate(
            url=url,
            source_type=itype + (f"-{side}" if side else ""),
            format=Path(filename).suffix.lstrip("."),
        )
        candidates.setdefault(slot, []).append(cand)
    return candidates


def _parse_screenscraper(rom_name: str, jeu: dict) -> GameMetadata:
    def _lang(items, lang: str = "en") -> str:
        if not items:
            return ""
        if isinstance(items, str):
            return items
        for item in items:
            if isinstance(item, dict) and item.get("langue") == lang:
                return item.get("text", "")
        return (items[0].get("text", "") if isinstance(items[0], dict) else "")

    jeu_id = str(jeu.get("id", ""))
    name = _lang(jeu.get("noms", [])) or rom_name
    description = _lang(jeu.get("synopsis", []))

    editeur = jeu.get("editeur", {})
    manufacturer = editeur.get("text", "") if isinstance(editeur, dict) else ""

    year = ""
    dates = jeu.get("dates", {})
    if dates:
        if isinstance(dates, dict):
            year = (dates.get("date_us") or dates.get("date_wor") or "")[:4]
        elif isinstance(dates, list):
            # ScreenScraper returns dates as [{region, text}] for some systems
            date_map = {
                d.get("region", ""): d.get("text", "")
                for d in dates
                if isinstance(d, dict)
            }
            year = (date_map.get("us") or date_map.get("wor")
                    or next(iter(date_map.values()), ""))[:4]

    genres = jeu.get("genres", [])
    # The search endpoint (jeuRecherche) can return genre entries as plain
    # strings rather than the {"id": ..., "noms": [...]} dicts from jeuInfos.
    _g0 = genres[0] if genres else None
    genre = _lang(_g0.get("noms", [])) if isinstance(_g0, dict) else ""

    rating = ""
    for c in (jeu.get("classifications") or []):
        if c.get("type") == "ESRB":
            rating = c.get("text", "")
            break

    # ScreenScraper exposes the player count via ``joueurs``.  The value can
    # be a plain string ("2"), a range ("1-4"), or a dict with a ``text``
    # key in some payloads — handle all three.
    joueurs = jeu.get("joueurs", "")
    if isinstance(joueurs, dict):
        players = str(joueurs.get("text", "") or "").strip()
    else:
        players = str(joueurs or "").strip()

    medias = jeu.get("medias", [])
    source_url = f"https://www.screenscraper.fr/gameinfos.php?gameid={jeu_id}" if jeu_id else ""

    candidates: dict[str, list[MediaCandidate]] = {}
    for slot, type_keys in SCREENSCRAPER_MEDIA_TYPES.items():
        cands = _sort_candidates_by_region(_collect_media_candidates(medias, type_keys))
        if cands:
            candidates[slot] = cands

    def _first(slot: str) -> str:
        cs = candidates.get(slot)
        return cs[0].url if cs else ""

    meta = GameMetadata(
        name=name,
        description=description,
        manufacturer=manufacturer,
        year=year,
        genre=genre,
        rating=rating,
        players=players,
        source="screenscraper",
        source_id=jeu_id,
        source_url=source_url,
        wheel_url=_first("wheel"),
        background_url=_first("background"),
        artwork_url=_first("artwork"),
        title_url=_first("title"),
        snap_url=_first("snap"),
        fade_url=_first("fade"),
        video_url=_first("video"),
        trailer_url=_first("trailer"),
        sound_url=_first("sound"),
        theme_url=_first("theme"),
    )
    meta.media_candidates = candidates
    return meta


def _parse_thegamesdb(rom_name: str, game: dict, full_response: dict) -> GameMetadata:
    include = _as_dict(full_response.get("include"))
    genres_map = _as_dict(_as_dict(include.get("genres")).get("data"))
    devs_map = _as_dict(_as_dict(include.get("developers")).get("data"))
    boxart = _as_dict(include.get("boxart"))

    genre_ids = game.get("genres") or []
    genre = _as_dict(genres_map.get(str(genre_ids[0]))).get("name", "") if genre_ids else ""

    dev_ids = game.get("developers") or []
    manufacturer = _as_dict(devs_map.get(str(dev_ids[0]))).get("name", "") if dev_ids else ""

    release_date = game.get("release_date") or ""
    year = release_date[:4]

    base_url = _as_dict(boxart.get("base_url")).get("medium", "")
    images = _as_dict(boxart.get("data")).get(str(game.get("id"))) or []

    artwork_candidates: list[MediaCandidate] = []
    if base_url:
        for img in images:
            filename = img.get("filename") if isinstance(img, dict) else None
            if not filename:
                continue
            artwork_candidates.append(MediaCandidate(
                url=base_url + filename,
                source_type=str(img.get("side") or img.get("type") or "boxart"),
                format=Path(filename).suffix.lstrip("."),
            ))
    artwork_url = artwork_candidates[0].url if artwork_candidates else ""

    game_id = str(game.get("id", ""))
    source_url = f"https://thegamesdb.net/game/{game_id}/" if game_id else ""

    meta = GameMetadata(
        name=game.get("game_title", rom_name),
        description=game.get("overview", ""),
        manufacturer=manufacturer,
        year=year,
        genre=genre,
        rating=game.get("rating", ""),
        players=str(game.get("players") or ""),
        source="thegamesdb",
        source_id=game_id,
        source_url=source_url,
        artwork_url=artwork_url,
    )
    if artwork_candidates:
        meta.media_candidates = {"artwork": artwork_candidates}
    return meta
