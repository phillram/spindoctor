"""Steam's transparent library logo is the first wheel candidate.

Regression coverage for a real-cabinet run: for Hexen: Deathkings (app
2370) `fetch-steam-media --types wheel` offered only Steam's `header.jpg`,
a 460x215 store banner with a background (`--wheel-index 2 out of range
(1–1)`), although Steam serves the game's clear logo as `logo.png`. Now
`SteamClient.fetch_by_app_id` asks for the logo with a HEAD request (the
store asset folder of the game's header first, then the older CDN address)
and puts the first that answers with a picture ahead of the banner.
"""
from __future__ import annotations

import pytest
import requests
from click import unstyle
from click.testing import CliRunner

APP = "2370"
HEADER = ("https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/2370/"
          "header.jpg?t=1754581942")
STORE_LOGO = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/2370/logo.png"
CDN_LOGO = "https://cdn.cloudflare.steamstatic.com/steam/apps/2370/logo.png"
PNG = (200, "image/png")
MISSING = (404, "text/html")


class _Resp:
    def __init__(self, status=200, kind="", data=None):
        self.status_code = status
        self.headers = {"Content-Type": kind} if kind else {}
        self.text = ""
        self._data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def json(self):
        return self._data


class _Session:
    """appdetails for one app; each HEAD answered from *logos* (404 otherwise)."""

    def __init__(self, logos=None, header=HEADER):
        self.logos = logos or {}
        self.header = header
        self.heads: list[tuple[str, dict]] = []

    def get(self, url, **_kw):
        data = {"name": "Hexen: Deathkings of the Dark Citadel", "short_description": "",
                "header_image": self.header}
        return _Resp(200, data={APP: {"success": True, "data": data}})

    def head(self, url, **kw):
        self.heads.append((url, kw))
        answer = self.logos.get(url, MISSING)
        if isinstance(answer, Exception):
            raise answer
        return _Resp(*answer)


def _fetch(monkeypatch, session):
    from spindoctor.scraper import SteamClient

    client = SteamClient()
    monkeypatch.setattr(client, "_session", session)
    meta = client.fetch_by_app_id(APP)
    assert meta is not None
    return meta


# ── where the logo may be ────────────────────────────────────────────────────


def test_logo_urls_take_the_headers_folder_then_the_older_cdn():
    from spindoctor.scraper import _steam_logo_urls

    assert _steam_logo_urls(APP, HEADER) == [STORE_LOGO, CDN_LOGO]


def test_logo_urls_leave_a_hashed_folder_out():
    from spindoctor.scraper import _steam_logo_urls

    header = ("https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/3527290/"
              "31bac6b2eccf09b368f5e95ce510bae2baf3cfcd/header.jpg?t=1792684718")
    assert _steam_logo_urls("3527290", header) == [
        "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/3527290/logo.png",
        "https://cdn.cloudflare.steamstatic.com/steam/apps/3527290/logo.png",
    ]


@pytest.mark.parametrize("header,first", [
    ("https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/2370/header.jpg",
     "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/2370/logo.png"),
    ("https://cdn.akamai.steamstatic.com/steam/apps/2370/header.jpg?t=1",
     "https://cdn.akamai.steamstatic.com/steam/apps/2370/logo.png"),
])
def test_logo_urls_follow_the_headers_own_host_first(header, first):
    from spindoctor.scraper import _steam_logo_urls

    assert _steam_logo_urls(APP, header) == [first, STORE_LOGO, CDN_LOGO]


@pytest.mark.parametrize("header", [
    "",
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/23700/header.jpg",
    "https://example.invalid/header.jpg",
])
def test_logo_urls_without_a_matching_header_are_the_known_addresses(header):
    from spindoctor.scraper import _steam_logo_urls

    assert _steam_logo_urls(APP, header) == [STORE_LOGO, CDN_LOGO]


# ── SteamClient.fetch_by_app_id ──────────────────────────────────────────────


def test_clear_logo_is_wheel_candidate_1_and_the_banner_2(monkeypatch):
    session = _Session({STORE_LOGO: PNG, CDN_LOGO: PNG})
    meta = _fetch(monkeypatch, session)

    wheel = meta.media_candidates["wheel"]
    assert [c.url for c in wheel] == [STORE_LOGO, HEADER]
    assert (wheel[0].source_type, wheel[0].format) == ("clear logo", "png")
    assert (wheel[1].source_type, wheel[1].format) == ("header", "jpg")
    # The header stays the only artwork candidate.
    assert [c.url for c in meta.media_candidates["artwork"]] == [HEADER]
    # Asked once, at the first address that has it, following redirects.
    assert [u for u, _ in session.heads] == [STORE_LOGO]
    kw = session.heads[0][1]
    assert kw.get("allow_redirects") is True and kw.get("timeout")


def test_older_cdn_address_when_the_store_folder_has_none(monkeypatch):
    session = _Session({CDN_LOGO: PNG})
    meta = _fetch(monkeypatch, session)

    assert [c.url for c in meta.media_candidates["wheel"]] == [CDN_LOGO, HEADER]
    assert [u for u, _ in session.heads] == [STORE_LOGO, CDN_LOGO]


def test_no_logo_keeps_the_banner_as_the_only_wheel_candidate(monkeypatch):
    meta = _fetch(monkeypatch, _Session())

    assert [c.url for c in meta.media_candidates["wheel"]] == [HEADER]


def test_a_failed_request_moves_on_to_the_next_address(monkeypatch):
    session = _Session({STORE_LOGO: requests.ConnectionError("no answer"), CDN_LOGO: PNG})
    meta = _fetch(monkeypatch, session)

    assert [c.url for c in meta.media_candidates["wheel"]] == [CDN_LOGO, HEADER]


def test_no_answer_at_all_keeps_the_banner(monkeypatch):
    session = _Session({STORE_LOGO: requests.Timeout("slow"),
                        CDN_LOGO: requests.ConnectionError("no answer")})
    meta = _fetch(monkeypatch, session)

    assert [c.url for c in meta.media_candidates["wheel"]] == [HEADER]


@pytest.mark.parametrize("answer", [(200, "text/html"), (200, ""), (403, "image/png")])
def test_an_answer_that_is_no_picture_is_not_offered(monkeypatch, answer):
    meta = _fetch(monkeypatch, _Session({STORE_LOGO: answer}))

    assert [c.url for c in meta.media_candidates["wheel"]] == [HEADER]


def test_a_logo_without_a_header_is_the_only_wheel_candidate(monkeypatch):
    meta = _fetch(monkeypatch, _Session({STORE_LOGO: PNG}, header=""))

    assert [c.url for c in meta.media_candidates["wheel"]] == [STORE_LOGO]
    assert "artwork" not in meta.media_candidates


# ── fetch-steam-media ────────────────────────────────────────────────────────


def _run(tmp_path, monkeypatch, session, *args, code=0):
    from spindoctor.cli import cli
    from spindoctor.config import Config, save_config

    monkeypatch.setattr("spindoctor.scraper.make_session", lambda *a, **k: session)
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path / "hs")
    cfg.ffmpeg_path = ""
    save_config(cfg)
    result = CliRunner().invoke(cli, [
        "fetch-steam-media", "-s", "PC Games", "-g", "Hexen Deathkings", "--steam-id", APP,
        "--types", "wheel", *args,
    ])
    out = unstyle(result.output)
    assert result.exit_code == code, out
    return out


def test_fetch_steam_media_lists_the_clear_logo_first(tmp_path, config_home, monkeypatch):
    out = _run(tmp_path, monkeypatch, _Session({STORE_LOGO: PNG}))

    logo = out.index(f"1. clear logo  {STORE_LOGO}")
    banner = out.index(f"2. header  {HEADER}")
    assert logo < banner
    assert "2 candidate(s)" in out


@pytest.mark.parametrize("index,url", [("1", STORE_LOGO), ("2", HEADER)])
def test_fetch_steam_media_wheel_index_picks_logo_or_banner(
        tmp_path, config_home, monkeypatch, index, url):
    from spindoctor.media import DownloadResult, MediaDownloader

    got = []

    def download_to_path(self, dest, src, label="", media_type="", **_kw):
        got.append((src, media_type, dest.name))
        return DownloadResult(game_name=label, media_type=media_type, success=True, path=dest)

    monkeypatch.setattr(MediaDownloader, "download_to_path", download_to_path)
    out = _run(tmp_path, monkeypatch, _Session({STORE_LOGO: PNG}),
               "--wheel-index", index, "--apply")

    assert got == [(url, "wheel", "Hexen Deathkings.png")]
    assert f"Using candidate {index}: {url}" in out


@pytest.mark.parametrize("index", ["1", "9"], ids=["download fails", "no such candidate"])
def test_fetch_steam_media_fails_when_it_got_nothing(tmp_path, config_home, monkeypatch, index):
    from spindoctor.media import DownloadResult, MediaDownloader

    monkeypatch.setattr(MediaDownloader, "download_to_path", lambda *_a, **_kw: DownloadResult(
        "Hexen Deathkings", "wheel", success=False, error="404 Not Found"))
    _run(tmp_path, monkeypatch, _Session({STORE_LOGO: PNG}), "--wheel-index", index, "--apply", code=1)
