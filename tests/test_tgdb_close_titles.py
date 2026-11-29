"""TheGamesDB: a close title with other numbers, or missing words, isn't the game.

Regression coverage from a real-cabinet check of TheGamesDB for handheld
wheel logos. Its name search answers "X-Men Legends II" with "X-Men
Legends" (score 0.90), "Shepherd's Crossing 2" with "Shepherd's Crossing"
(0.95) and "Dragon's Lair II" with "Dragon's Lair" (0.90), all three with a
logo, so `fetch-media` would have put the first game's logo on the sequel.
The cabinet's metadata cache still held two of those answers from two weeks
before, which would have been used for another two weeks.
"""
from __future__ import annotations

import types

import pytest

from spindoctor import scraper
from spindoctor.romutils import similarity
from spindoctor.scraper import GameMetadata, TheGamesDBClient, _tgdb_same_game


class _FakeResp:
    def __init__(self, payload: dict):
        self._payload = payload
        self.status_code = 200
        self.text = ""

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


def _client(games):
    """A client whose every ``Games/ByGameName`` answer is *games*."""
    client = TheGamesDBClient("fake-key")
    client._limiter = types.SimpleNamespace(wait=lambda: None)
    asked: list[tuple[str, str]] = []

    def fake_get(url, params=None, timeout=None):  # noqa: ARG001
        if url.endswith("/Games/Images"):
            gid = str(params["games_id"])
            asked.append(("images", gid))
            return _FakeResp({"data": {
                "base_url": {"original": "https://cdn.example.invalid/"},
                "images": {gid: [{"type": "clearlogo", "filename": f"clearlogo/{gid}.png"}]},
            }})
        asked.append(("byname", params["name"]))
        return _FakeResp({"data": {"games": games}})

    client._session = types.SimpleNamespace(get=fake_get)
    return client, asked


@pytest.mark.parametrize("game,title,same", [
    # sequels and first games
    ("X-Men Legends II", "X-Men Legends", False),
    ("Shepherd's Crossing 2 (USA)", "Shepherd's Crossing", False),
    ("Dragon's Lair II (USA)", "Dragon's Lair", False),
    ("Cake Ninja (USA)", "Cake Ninja 2", False),
    ("Final Fantasy Tactics Advance 2 (USA)", "Final Fantasy Tactics Advance", False),
    ("Mega Man X (USA)", "Mega Man X2", False),
    ("Anonymous Notes 2 - From the Abyss (USA)", "Anonymous Notes Chapter 1 - From The Abyss", False),
    # a short title that scores high by chance
    ("Cake Ninja (USA)", "Cake Mania", False),
    # the same game, spelled differently
    ("Anonymous Notes 2 - From the Abyss (USA)", "Anonymous Notes Chapter 2 - From The Abyss", True),
    ("007 - Blood Stone (USA)", "007: Blood Stone", True),
    ("AiRace - Tunnel (USA)", "AiRace: Tunnel", True),
    ("Legend of Zelda, The - A Link to the Past (USA)", "The Legend of Zelda: A Link to the Past", True),
    ("Game & Watch - Ball (USA, Europe)", "Game & Watch™ Ball", True),
    ("2006 FIFA World Cup - Germany 2006 (USA)", "2006 FIFA World Cup", True),
    ("Holy Invasion of Privacy, Badman! (USA)",
     "Holy Invasion of Privacy, Badman! What Did I Do to Deserve This?", True),
    # a number that comes with other words stays a candidate
    ("123 Sesame Street - Ready, Set, Grover! - With Elmo - The Videogame (USA)",
     "Sesame Street: Ready, Set, Grover!", True),
])
def test_same_game(game, title, same):
    assert _tgdb_same_game(game, title, similarity(game, title)) is same


def test_a_sequel_first_is_no_match_and_costs_no_gallery():
    client, asked = _client([{"id": 34608, "game_title": "X-Men Legends"}])

    assert client.fetch_with_search("X-Men Legends II", "Nokia N-Gage") == []
    assert ("images", "34608") not in asked


def test_the_game_itself_wins_over_its_first_game():
    client, asked = _client([
        {"id": 15057, "game_title": "Shepherd's Crossing"},
        {"id": 15058, "game_title": "Shepherd's Crossing 2"},
    ])

    results = client.fetch_with_search("Shepherd's Crossing 2 (USA)", "Sony PSP")

    assert [r.name for r in results] == ["Shepherd's Crossing 2"]
    assert results[0].wheel_url.endswith("clearlogo/15058.png")
    assert [a for a in asked if a[0] == "images"] == [("images", "15058")]


class _FakeCache:
    def __init__(self, results):
        self.results = results
        self.put_calls: list = []

    def get(self, source, system, rom_stem):  # noqa: ARG002
        return self.results

    def put(self, source, system, rom_stem, results):  # noqa: ARG002
        self.put_calls.append(results)


def test_a_cached_wrong_match_is_asked_for_again(monkeypatch):
    # Cached two weeks before by the old rules: "X-Men Legends" at 0.90.
    monkeypatch.setattr(scraper, "get_game_override", lambda *a: {})
    client, asked = _client([{"id": 34608, "game_title": "X-Men Legends"}])
    client._cache = _FakeCache([GameMetadata(name="X-Men Legends", source="thegamesdb",
                                             source_id="34608", match_score=0.8966)])

    assert client.fetch_with_search("X-Men Legends II", "Nokia N-Gage") == []
    assert [a[0] for a in asked][:1] == ["byname"], "the cache was trusted"


def test_a_cached_right_match_costs_no_request(monkeypatch):
    monkeypatch.setattr(scraper, "get_game_override", lambda *a: {})
    client, asked = _client([])
    good = GameMetadata(name="Shepherd's Crossing 2", source="thegamesdb",
                        source_id="15058", match_score=1.0)
    wrong = GameMetadata(name="Shepherd's Crossing", source="thegamesdb",
                         source_id="15057", match_score=0.95)
    client._cache = _FakeCache([good, wrong])

    assert [m.name for m in client.fetch_with_search("Shepherd's Crossing 2 (USA)", "Sony PSP")] == [
        "Shepherd's Crossing 2"]
    assert asked == []


def test_search_keeps_other_spellings_of_the_game():
    client, _ = _client([
        {"id": 1, "game_title": "Dragon's Lair"},
        {"id": 2, "game_title": "Dragon's Lair II: Time Warp"},
    ])

    assert [r.name for r in client.search("Dragon's Lair II (USA)", "Nintendo DSi")] == [
        "Dragon's Lair II: Time Warp"]
