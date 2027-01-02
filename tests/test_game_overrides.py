"""Per-(system, game) scraper-ID overrides: config storage, CLI, and the
fetch()-bypass behavior in ScreenScraperClient / TheGamesDBClient.

Lets a cabinet owner force a specific ScreenScraper/TheGamesDB game ID
for one title that doesn't match well by name (language barrier,
alternate punctuation, a remaster's subtitle, etc.) instead of relying
on fuzzy name matching.
"""
from __future__ import annotations

import types

import pytest
import requests
from click.testing import CliRunner

from spindoctor import matcher
from spindoctor.cli import cli
from spindoctor.config import (
    Config, get_game_override, get_game_overrides, reset_override_cache, save_config,
)
from spindoctor.database import load_database
from spindoctor.scraper import (
    ChainedMetadataClient, CombinedMetadataClient, GameMetadata, MediaCandidate, MetadataCache,
    MetadataError, ScreenScraperClient, TheGamesDBClient,
)
from tests.helpers import build_nes_library


@pytest.fixture
def isolated_config(config_home_factory, tmp_path):
    config_home_factory(tmp_path)


# ─── config storage / cache ────────────────────────────────────────────────

def test_get_game_override_returns_empty_dict_when_unset(isolated_config):
    assert get_game_override("Nintendo DS", "Some Game") == {}


def test_get_game_override_returns_saved_entry(isolated_config):
    cfg = Config()
    cfg.game_overrides = {
        "Nintendo DS": {
            "Golden Sun - Dark Dawn (USA)": {
                "screenscraper_id": 5775, "thegamesdb_id": 11251,
            },
        },
    }
    save_config(cfg)
    assert get_game_override("Nintendo DS", "Golden Sun - Dark Dawn (USA)") == {
        "screenscraper_id": 5775, "thegamesdb_id": 11251,
    }


def test_save_config_invalidates_game_override_cache(isolated_config):
    cfg = Config()
    cfg.game_overrides = {"NES": {"Mario": {"screenscraper_id": 1}}}
    save_config(cfg)
    assert get_game_overrides() == {"NES": {"Mario": {"screenscraper_id": 1}}}

    cfg2 = Config()
    cfg2.game_overrides = {"NES": {"Mario": {"screenscraper_id": 2}}}
    save_config(cfg2)
    # Cache must reflect the new save, not the stale first read.
    assert get_game_overrides() == {"NES": {"Mario": {"screenscraper_id": 2}}}


# ─── `config game-override` CLI ────────────────────────────────────────────

def test_game_override_set_requires_at_least_one_id(isolated_config):
    runner = CliRunner()
    result = runner.invoke(
        cli, ["config", "game-override", "set", "Nintendo DS", "Some Game"],
    )
    assert result.exit_code != 0
    assert "Nothing to set" in result.output


def test_game_override_set_then_list_round_trips(isolated_config):
    runner = CliRunner()
    result = runner.invoke(cli, [
        "config", "game-override", "set", "Nintendo DS",
        "Golden Sun - Dark Dawn (USA)",
        "--screenscraper-id", "5775", "--thegamesdb-id", "11251",
    ])
    assert result.exit_code == 0, result.output

    result = runner.invoke(cli, ["config", "game-override", "list"])
    assert result.exit_code == 0, result.output
    assert "Golden Sun - Dark Dawn (USA)" in result.output
    assert "5775" in result.output
    assert "11251" in result.output


def test_game_override_set_partial_only_screenscraper(isolated_config):
    """Setting only --screenscraper-id must not invent a thegamesdb_id."""
    runner = CliRunner()
    result = runner.invoke(cli, [
        "config", "game-override", "set", "Nintendo DS", "Some Game",
        "--screenscraper-id", "42",
    ])
    assert result.exit_code == 0, result.output
    assert get_game_override("Nintendo DS", "Some Game") == {"screenscraper_id": 42}


def test_game_override_clear_removes_entry(isolated_config):
    runner = CliRunner()
    runner.invoke(cli, [
        "config", "game-override", "set", "Nintendo DS", "Some Game",
        "--screenscraper-id", "42",
    ])
    result = runner.invoke(
        cli, ["config", "game-override", "clear", "Nintendo DS", "Some Game"],
    )
    assert result.exit_code == 0, result.output
    assert get_game_override("Nintendo DS", "Some Game") == {}


def test_game_override_clear_nonexistent_is_a_no_op_not_an_error(isolated_config):
    runner = CliRunner()
    result = runner.invoke(
        cli, ["config", "game-override", "clear", "Nintendo DS", "Ghost Game"],
    )
    assert result.exit_code == 0
    assert "No override set" in result.output


def test_game_override_list_empty_says_so(isolated_config):
    runner = CliRunner()
    result = runner.invoke(cli, ["config", "game-override", "list"])
    assert result.exit_code == 0
    assert "No game overrides configured" in result.output


# ─── ScreenScraperClient.fetch() override bypass ───────────────────────────

def test_screenscraper_fetch_uses_override_id_instead_of_name_search(isolated_config):
    cfg = Config()
    cfg.game_overrides = {
        "Nintendo DS": {"Golden Sun - Dark Dawn (USA)": {"screenscraper_id": 5775}},
    }
    save_config(cfg)

    client = ScreenScraperClient("user", "pass")
    calls: list[str] = []

    def fake_fetch_by_id(game_id):
        calls.append(game_id)
        from spindoctor.scraper import GameMetadata
        return GameMetadata(name="Golden Sun: Dark Dawn", source_id=game_id)

    client.fetch_by_id = fake_fetch_by_id

    def fail_if_called(*_a, **_k):
        raise AssertionError("name-based lookup must not run when an override exists")

    client._session = types.SimpleNamespace(get=fail_if_called)

    meta = client.fetch("Golden Sun - Dark Dawn (USA)", "Nintendo DS")
    assert calls == ["5775"]
    assert meta.match_score == 1.0


def test_screenscraper_fetch_without_override_does_not_call_fetch_by_id(isolated_config):
    client = ScreenScraperClient("user", "pass")
    client.fetch_by_id = lambda *_a, **_k: pytest.fail("must not be called")

    def fake_get(url, params=None, timeout=None):  # noqa: ARG001
        class _Resp:
            status_code = 200
            text = ""
            def raise_for_status(self): return None
            def json(self): return {"response": {}}
        return _Resp()

    client._session = types.SimpleNamespace(get=fake_get)
    assert client.fetch("Some Game", "Nintendo DS") is None


# ─── TheGamesDBClient.fetch_by_id() / override bypass ──────────────────────

class _FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_thegamesdb_fetch_by_id_returns_metadata():
    client = TheGamesDBClient("fake-key")

    def fake_get(url, params=None, timeout=None):
        if "Images" in url:
            return _FakeResp({"data": {"images": {}}})
        assert params["id"] == "11251"
        return _FakeResp({
            "data": {"games": [{"id": 11251, "game_title": "Golden Sun: Dark Dawn"}]},
            "include": {},
        })

    client._session = types.SimpleNamespace(get=fake_get)
    meta = client.fetch_by_id("11251")
    assert meta is not None
    assert meta.name == "Golden Sun: Dark Dawn"
    assert meta.source_id == "11251"


def test_thegamesdb_fetch_by_id_returns_none_when_no_games():
    client = TheGamesDBClient("fake-key")
    client._session = types.SimpleNamespace(
        get=lambda url, params=None, timeout=None: _FakeResp({"data": {"games": []}}),
    )
    assert client.fetch_by_id("999") is None


def test_thegamesdb_fetch_by_id_offline_is_an_error():
    client = TheGamesDBClient("fake-key")

    def offline(url, params=None, timeout=None):
        raise requests.ConnectionError("Connection refused")

    client._session = types.SimpleNamespace(get=offline)
    with pytest.raises(MetadataError, match="Connection refused"):
        client.fetch_by_id("999")


def test_thegamesdb_fetch_by_id_returns_none_for_empty_id():
    client = TheGamesDBClient("fake-key")
    assert client.fetch_by_id("") is None
    assert client.fetch_by_id(None) is None


def test_thegamesdb_fetch_uses_override_id_instead_of_name_search(isolated_config):
    cfg = Config()
    cfg.game_overrides = {
        "Nintendo DS": {"Golden Sun - Dark Dawn (USA)": {"thegamesdb_id": 11251}},
    }
    save_config(cfg)

    client = TheGamesDBClient("fake-key")
    calls: list[str] = []

    def fake_fetch_by_id(game_id):
        calls.append(game_id)
        from spindoctor.scraper import GameMetadata
        return GameMetadata(name="Golden Sun: Dark Dawn", source_id=game_id)

    client.fetch_by_id = fake_fetch_by_id

    def fail_if_called(*_a, **_k):
        raise AssertionError("name-based lookup must not run when an override exists")

    client._session = types.SimpleNamespace(get=fail_if_called)

    meta = client.fetch("Golden Sun - Dark Dawn (USA)", "Nintendo DS")
    assert calls == ["11251"]
    assert meta.match_score == 1.0


# ─── fetch_with_search cache bypass when override is active ────────────────

def _stale_cache_result() -> list[GameMetadata]:
    """A cached 'no media' result that would be returned from before an override
    was set — source=screenscraper, zero media slots filled."""
    return [GameMetadata(
        name="Golden Sun: Dark Dawn",
        source="screenscraper",
        source_id="old-cache-id",
        match_score=0.95,
    )]


def test_fetch_with_search_bypasses_cache_when_override_is_set(
    isolated_config, tmp_path,
):
    """If a per-game override is set after the cache was populated, the cache
    must be skipped so the forced ID is actually tried on the next run."""
    cfg = Config()
    cfg.game_overrides = {
        "Nintendo DS": {
            "Golden Sun - Dark Dawn (USA)": {"screenscraper_id": 5775},
        },
    }
    save_config(cfg)

    # Pre-populate the cache with a stale 'no media' result.
    cache = MetadataCache(root=tmp_path / "cache")
    cache.put("screenscraper", "Nintendo DS", "Golden Sun - Dark Dawn (USA)",
              _stale_cache_result())

    client = ScreenScraperClient("user", "pass")
    client._cache = cache

    override_calls: list[str] = []

    def fake_fetch_by_id(game_id):
        override_calls.append(game_id)
        return GameMetadata(name="Golden Sun: Dark Dawn", source_id=game_id,
                            match_score=1.0)

    client.fetch_by_id = fake_fetch_by_id

    # fetch() / search() must NOT be reached via the cache path — we patch
    # _session to prove the cache is bypassed, not the API.
    client._session = types.SimpleNamespace(
        get=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("cache must be bypassed; session must not be hit")
        ),
    )

    results = client.fetch_with_search("Golden Sun - Dark Dawn (USA)", "Nintendo DS")

    assert override_calls == ["5775"], "forced ID must be tried when override is set"
    assert results[0].match_score == 1.0


def test_fetch_with_search_uses_cache_normally_when_no_override(
    isolated_config, tmp_path,
):
    """Without an override the cache should be used as normal."""
    cache = MetadataCache(root=tmp_path / "cache")
    cached = [GameMetadata(name="Some Game", source="screenscraper",
                           source_id="123", match_score=0.95)]
    cache.put("screenscraper", "Nintendo DS", "Some Game", cached)

    client = ScreenScraperClient("user", "pass")
    client._cache = cache
    client._session = types.SimpleNamespace(
        get=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("session must not be hit when cache returns a result")
        ),
    )

    results = client.fetch_with_search("Some Game", "Nintendo DS")
    assert results == cached


def test_fetch_with_search_does_not_write_cache_when_override_is_set(
    isolated_config, tmp_path,
):
    """A result obtained via the forced ID path must not be written to cache —
    the override may change later, and a cached forced-ID result would mask it."""
    cfg = Config()
    cfg.game_overrides = {
        "Nintendo DS": {
            "Golden Sun - Dark Dawn (USA)": {"screenscraper_id": 5775},
        },
    }
    save_config(cfg)

    cache = MetadataCache(root=tmp_path / "cache")
    client = ScreenScraperClient("user", "pass")
    client._cache = cache
    client.fetch_by_id = lambda _id: GameMetadata(
        name="Golden Sun: Dark Dawn", source_id=_id, match_score=1.0,
    )
    client._session = types.SimpleNamespace(
        get=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("session must not be hit")
        ),
    )

    client.fetch_with_search("Golden Sun - Dark Dawn (USA)", "Nintendo DS")

    # Cache must still be empty — the forced-ID result must not have been stored.
    assert cache.get("screenscraper", "Nintendo DS", "Golden Sun - Dark Dawn (USA)") is None


@pytest.mark.parametrize("source,client_class", [
    ("screenscraper", ScreenScraperClient),
    ("thegamesdb", TheGamesDBClient),
])
def test_failed_forced_id_never_falls_back_to_fuzzy_search(
    isolated_config, monkeypatch, source, client_class,
):
    client = client_class.__new__(client_class)
    monkeypatch.setattr("spindoctor.scraper.get_game_override",
                        lambda *args: {f"{source}_id": 42})
    client.fetch_by_id = lambda _id: None
    searches = []
    client.search = lambda *args: searches.append(args) or [
        GameMetadata(name="Wrong game", match_score=1.0),
    ]

    assert client.fetch_with_search("Game", "NES") == []
    assert searches == []


def test_combined_search_also_respects_failed_forced_ids(isolated_config, monkeypatch):
    from spindoctor.scraper import CombinedMetadataClient
    monkeypatch.setattr("spindoctor.scraper.get_game_override",
                        lambda *args: {"screenscraper_id": 42, "thegamesdb_id": 99})
    clients = [ScreenScraperClient.__new__(ScreenScraperClient),
               TheGamesDBClient.__new__(TheGamesDBClient)]
    for client in clients:
        client.fetch_by_id = lambda _id: None
        client.search = lambda *args: pytest.fail("forced ID must not use name search")
    combined = CombinedMetadataClient(*clients)
    assert combined.fetch_with_search("Game", "NES") == []


def _named(source, source_id, name, **urls):
    meta = GameMetadata(name=name, source=source, source_id=source_id, match_score=1.0)
    for slot, url in urls.items():
        setattr(meta, f"{slot}_url", url)
        meta.media_candidates[slot] = [MediaCandidate(url=url)]
    return meta


@pytest.mark.parametrize("other_title, wheel", [("Golden Sun", "ss.png"), ("Golden Axe", "")])
def test_an_id_for_thegamesdb_decides_over_screenscrapers_name_match(
    isolated_config, monkeypatch, other_title, wheel,
):
    """ScreenScraper went first and found another game by the name."""
    monkeypatch.setattr("spindoctor.scraper.get_game_override", lambda *args: {"thegamesdb_id": 42})
    ss = types.SimpleNamespace(
        fetch=lambda *_a: _named("screenscraper", "7", other_title, wheel="ss.png"))
    tgdb = types.SimpleNamespace(fetch=lambda *_a: _named("thegamesdb", "42", "Golden Sun", snap="tgdb.png"))

    [found] = CombinedMetadataClient(ss, tgdb).fetch_with_search("goldsun", "GBA")

    assert (found.source, found.source_id, found.snap_url) == ("thegamesdb", "42", "tgdb.png")
    assert found.wheel_url == wheel     # filled in from the same game only


@pytest.mark.parametrize("answer", [_named("thegamesdb", "42", "Golden Sun"), None])
def test_a_source_list_asks_the_source_with_the_saved_id_first(isolated_config, monkeypatch, answer):
    monkeypatch.setattr("spindoctor.scraper.get_game_override", lambda *args: {"thegamesdb_id": 42})
    asked = []

    def source(name, *results):
        return types.SimpleNamespace(
            source_name=name, fetch_with_search=lambda *_a, **_k: asked.append(name) or list(results))

    chain = ChainedMetadataClient([source("launchbox", _named("launchbox", "1", "Golden Axe")),
                                   source("thegamesdb", *([answer] if answer else []))])
    results = chain.fetch_with_search("goldsun", "GBA")

    assert asked[0] == "thegamesdb"
    if answer:
        assert results[0].source == "thegamesdb"
    else:       # never another game in its place
        assert results == [] and asked == ["thegamesdb"]


@pytest.mark.parametrize("source, client_class", [
    ("screenscraper", ScreenScraperClient), ("thegamesdb", TheGamesDBClient)])
def test_a_saved_id_that_couldnt_be_looked_up_is_an_error(isolated_config, monkeypatch, source, client_class):
    """Offline looked the same as "no game with this ID"."""
    monkeypatch.setattr("spindoctor.scraper.get_game_override", lambda *args: {f"{source}_id": 42})

    def offline(*_args, **_kw):
        raise requests.ConnectionError("Connection refused")

    client = client_class("user", "pass") if source == "screenscraper" else client_class("key")
    monkeypatch.setattr(client._limiter, "wait", lambda: None)
    client._session = types.SimpleNamespace(get=offline)
    with pytest.raises(MetadataError, match="Connection refused"):
        client.fetch_with_search("Game", "NES")


def test_a_saved_id_beats_an_earlier_skip(isolated_config, tmp_path, monkeypatch):
    cfg = build_nes_library(tmp_path)
    cfg.game_overrides = {"nes": {"mario": {"screenscraper_id": 42}}}
    save_config(cfg)
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    matcher.save_cache("nes", {"mario": matcher.SKIP_SENTINEL})
    monkeypatch.setattr("spindoctor.scraper.build_client", lambda *_a, **_kw: types.SimpleNamespace(
        fetch_with_search=lambda *_a, **_k: [
            GameMetadata(name="Super Mario", source="screenscraper", source_id="42", year="1999", match_score=1.0)]))

    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--game", "mario", "--all-games", "--apply"])

    assert result.exit_code == 0, result.output
    assert load_database("nes", cfg.databases_dir).games()["mario"].year == "1999"


@pytest.mark.parametrize("saved, says", [
    ({"screenscraper_id": 42}, "contra is looked up by its name: its ScreenScraper ID 42 needs that source"),
    ({"thegamesdb_id": 42}, "contra: nothing found for its TheGamesDB ID 42"),
])
def test_a_saved_id_that_has_no_effect_is_named(isolated_config, tmp_path, monkeypatch, saved, says):
    cfg = build_nes_library(tmp_path)
    cfg.game_overrides = {"nes": {"contra": saved}}
    save_config(cfg)
    monkeypatch.setattr("spindoctor.scraper.build_client", lambda *_a, **_kw: types.SimpleNamespace(
        source_name="thegamesdb", fetch_with_search=lambda *_a, **_k: []))

    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--all-games"])

    assert says in " ".join(result.output.split())


def test_an_empty_value_removes_one_saved_id(isolated_config):
    def saved(*options):
        result = CliRunner().invoke(cli, ["config", "game-override", "set", "NES", "Zelda", *options])
        assert result.exit_code == 0, result.output
        reset_override_cache()
        return get_game_override("NES", "Zelda")

    saved("--screenscraper-id", "42", "--thegamesdb-id", "99")
    assert saved("--screenscraper-id", "") == {"thegamesdb_id": 99}
    assert saved("--thegamesdb-id", "") == {}
    assert get_game_overrides() == {}
