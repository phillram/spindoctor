"""Regression tests for two metadata-matching bugs found on a real cabinet:

A Nintendo DS game ("Golden Sun - Dark Dawn (USA)") matched on
ScreenScraper via the text-search endpoint but came back with zero
media for every requested type, and ``--source both`` never filled the
gap from TheGamesDB because TheGamesDB's direct lookup was sent the raw,
un-normalized ROM name (region tag, hyphens and all) instead of the
cleaned-up name ``search()`` already used.
"""
from __future__ import annotations

import pytest
import requests

from spindoctor.scraper import GameMetadata, MetadataError, ScreenScraperClient, TheGamesDBClient


class _FakeResp:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


# ─── TheGamesDBClient.fetch() name normalization ──────────────────────────────

def test_thegamesdb_fetch_normalizes_region_tag_and_punctuation():
    """fetch()'s direct lookup must send the name the way search() does.

    TheGamesDB's own titles never carry No-Intro region tags, and they
    write the romset's " - " subtitle separator as ": " ("Golden Sun:
    Dark Dawn"), so sending "Golden Sun - Dark Dawn (USA)" verbatim made
    the direct lookup miss. Its name search does match punctuation, so the
    first name sent keeps it (tests/test_thegamesdb_lookups.py).
    """
    client = TheGamesDBClient("fake-key")
    sent: list = []

    def fake_get(url, params=None, timeout=None):  # noqa: ARG001
        sent.append(params["name"])
        return _FakeResp({"data": {"games": []}})

    import types
    client._session = types.SimpleNamespace(get=fake_get)
    client._limiter = types.SimpleNamespace(wait=lambda: None)

    client.fetch("Golden Sun - Dark Dawn (USA)", "Nintendo DS")
    assert sent[0] == "Golden Sun: Dark Dawn"
    assert not any("(USA)" in name for name in sent)


# ─── ScreenScraperClient.search() media backfill ──────────────────────────────

def _ss_client() -> ScreenScraperClient:
    return ScreenScraperClient("user", "pass")


def test_search_backfills_media_via_fetch_by_id_when_top_result_is_empty(monkeypatch):
    """A jeuRecherche.php hit with no `medias` array must be enriched by
    one follow-up jeuInfos.php?gameid= call instead of silently
    reporting "no URL" for every type."""
    client = _ss_client()
    # The rate limiter is pinned in test_rate_limiter.py; neuter it here so
    # this test doesn't pay a real 1 s sleep per API call.
    monkeypatch.setattr(client._limiter, "wait", lambda: None)
    calls: list[str] = []
    fetched_ids: list[str] = []

    def fake_get(url, params=None, timeout=None):  # noqa: ARG001
        calls.append(url)
        if "jeuRecherche" in url:
            return _FakeResp({
                "response": {"jeux": [
                    # Deliberately unordered: the best match is mid-list, so
                    # match-score sorting is what picks the backfill target.
                    {"id": "9999", "noms": [{"langue": "en", "text": "Golden Axe"}]},
                    {"id": "5775", "noms": [{"langue": "en", "text": "Golden Sun: Dark Dawn"}]},
                    {"id": "1234", "noms": [{"langue": "en", "text": "Golden Sun"}]},
                ]},
            })
        assert "jeuInfos" in url
        fetched_ids.append(params["gameid"])
        return _FakeResp({
            "response": {"jeu": {
                "id": "5775",
                "noms": [{"langue": "en", "text": "Golden Sun: Dark Dawn"}],
                "medias": [
                    {"type": "wheel-hd", "url": "https://ss/wheel.png", "region": "us"},
                ],
            }},
        })

    import types
    client._session = types.SimpleNamespace(get=fake_get)

    results = client.search("Golden Sun - Dark Dawn (USA)", "Nintendo DS")
    assert len(results) == 3
    assert results[0].source_id == "5775"
    assert results[0].wheel_url == "https://ss/wheel.png"
    assert results[0].media_candidates.get("wheel")
    # Exactly one backfill call, for the highest-scoring candidate only —
    # not one per search result, and not for a lower-scoring match.
    assert fetched_ids == ["5775"]


@pytest.mark.parametrize("system, marked", [("MAME", True), ("My Wheel", False)])
@pytest.mark.parametrize("source", ["alone", "combined", "chained"])
def test_a_hit_for_the_rom_file_name_is_marked(tmp_path, monkeypatch, source, system, marked):
    """Its title can look nothing like a MAME set name, so the score can't
    say that it is the game. Without a system it can be another one's."""
    import types

    from spindoctor.scraper import ChainedMetadataClient, CombinedMetadataClient, MetadataCache

    cache = MetadataCache(root=tmp_path / "cache")
    ss = _ss_client()
    monkeypatch.setattr(ss._limiter, "wait", lambda: None)
    game = {"id": "77", "noms": [{"langue": "en", "text": "The King of Brawlers '97"}]}
    wheel = {"type": "wheel-hd", "url": "https://ss/wheel.png", "region": "us"}
    ss._session = types.SimpleNamespace(get=lambda url, params=None, timeout=None: _FakeResp(
        {"response": {"jeux": [game, {"id": "78", "noms": [{"langue": "en", "text": "Kobold"}]}]}}
        if "jeuRecherche" in url else {"response": {"jeu": {**game, "medias": [wheel]}}}))
    client = ss
    if source == "alone":
        ss._cache = cache
    elif source == "combined":
        other = types.SimpleNamespace(fetch=lambda *_a: None, search=lambda *_a: [])
        client = CombinedMetadataClient(ss, other, cache=cache)
    else:
        ss._cache = cache
        client = ChainedMetadataClient([ss])

    asked = client.fetch_with_search("kob97", system, threshold=.8)
    monkeypatch.setattr(ss, "_session", None)       # what follows is from the cache
    cached = client.fetch_with_search("kob97", system, threshold=.1)

    for results in (asked, cached):
        assert sorted(m.source_id for m in results) == ["77", "78"]
        assert [m.source_id for m in results if m.by_file_name] == (["77"] if marked else [])
    if marked:      # the search lists the game without its media
        assert next(m for m in asked if m.by_file_name).wheel_url == "https://ss/wheel.png"


def test_search_does_not_backfill_when_top_result_already_has_media():
    """No wasted API call when the search result already carries media."""
    client = _ss_client()
    calls: list[str] = []

    def fake_get(url, params=None, timeout=None):  # noqa: ARG001
        calls.append(url)
        return _FakeResp({
            "response": {"jeux": [
                {
                    "id": "1",
                    "noms": [{"langue": "en", "text": "Some Game"}],
                    "medias": [
                        {"type": "wheel-hd", "url": "https://ss/wheel.png", "region": "us"},
                    ],
                },
            ]},
        })

    import types
    client._session = types.SimpleNamespace(get=fake_get)

    results = client.search("Some Game", "Nintendo DS")
    assert results[0].wheel_url == "https://ss/wheel.png"
    assert all("jeuInfos" not in u for u in calls)


def test_fetch_by_id_returns_none_when_jeu_missing():
    client = _ss_client()

    import types
    client._session = types.SimpleNamespace(
        get=lambda url, params=None, timeout=None: _FakeResp({"response": {}}),
    )
    assert client.fetch_by_id("999") is None


def test_fetch_by_id_offline_is_an_error_and_spoils_no_match():
    """None would say that ScreenScraper has no such game."""
    import types

    def offline(url, params=None, timeout=None):  # noqa: ARG001
        raise requests.ConnectionError("Connection refused")

    client = _ss_client()
    client._session = types.SimpleNamespace(get=offline)
    with pytest.raises(MetadataError, match="Connection refused"):
        client.fetch_by_id("999")
    client.load_media(GameMetadata(name="Golden Axe", source_id="999"))     # a match stays one


def test_fetch_by_id_returns_none_for_empty_game_id():
    client = _ss_client()
    assert client.fetch_by_id("") is None
    assert client.fetch_by_id(None) is None
