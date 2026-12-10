"""Spelled-out numbers are title numbers: "Season One" isn't "Season Two".

From a real cabinet: ``fetch-media`` on a PlayStation Vita wheel gave
"Walking Dead, The - Season One (USA)" the wheel logo of LaunchBox's "The
Walking Dead: Season Two". The sequel guard (``launchbox.title_numbers``)
read digits and Roman numerals only, so neither title had a number and the
two scored 0.926, as close as a real match. The same guard is used for
libretro-thumbnails and TheGamesDB. These tests build a tiny Metadata.zip
and listing in a temp folder: nothing goes over the network.
"""
from __future__ import annotations

import zipfile

import pytest

from spindoctor import launchbox as lb
from spindoctor import libretro as lr
from spindoctor.romutils import similarity
from spindoctor.scraper import LaunchBoxClient, _tgdb_same_game

SEASON_ONE = "Walking Dead, The - Season One (USA)"

_XML = """<?xml version="1.0" standalone="yes"?>
<LaunchBox>
  <Platform><Name>Sony Playstation Vita</Name></Platform>
  <Platform><Name>Nintendo GameCube</Name></Platform>
  <Platform><Name>Windows</Name></Platform>
  <Game><Name>The Walking Dead: Season Two</Name><DatabaseID>601</DatabaseID>
    <Platform>Sony Playstation Vita</Platform></Game>
  <Game><Name>The Walking Dead: The Complete First Season</Name><DatabaseID>602</DatabaseID>
    <Platform>Sony Playstation Vita</Platform></Game>
  <Game><Name>Resident Evil Zero</Name><DatabaseID>603</DatabaseID><Platform>Nintendo GameCube</Platform></Game>
  <Game><Name>Two Worlds II</Name><DatabaseID>604</DatabaseID><Platform>Windows</Platform></Game>
  <GameImage><DatabaseID>601</DatabaseID><FileName>s2.png</FileName><Type>Clear Logo</Type>
    <Region>North America</Region></GameImage>
</LaunchBox>"""


def _numbers(title: str) -> list:
    return sorted(lb.title_numbers(lb.name_key(title)))


@pytest.fixture
def client(tmp_path):
    with zipfile.ZipFile(tmp_path / "m.zip", "w") as zf:
        zf.writestr("Metadata.xml", _XML)
    lb.build_index(tmp_path / "m.zip", tmp_path / "m.sqlite")
    return LaunchBoxClient(tmp_path / "m.sqlite")


@pytest.mark.parametrize("title, numbers", [
    (SEASON_ONE, [1]),
    ("The Walking Dead: Season Two", [2]),
    ("The Walking Dead: Season 2", [2]),
    ("Penny Arcade Adventures: Episode Three", [3]),
    ("Front Office Football Eight", [8]),
    ("The Twelve Tasks of Asterix", [12]),
    ("Twenty Questions", [20]),
    ("Resident Evil Zero", [0]),
    ("Resident Evil 0", [0]),
    ("Twenty-One (USA)", [1, 20]),                        # each word on its own
])
def test_number_words_are_title_numbers(title, numbers):
    assert _numbers(title) == numbers


@pytest.mark.parametrize("title, numbers", [
    ("Final Fantasy XII (USA)", [12]),                    # figures as before
    ("I Want My Mommy (USA)", []),
    ("Capcom Generation 3 - Dai 3 Shuu (Japan)", [3]),    # said twice in figures: once
    ("Tenchu - Stealth Assassins (USA)", []),             # whole words only
    ("Lone Survivor (USA)", []),
    ("The Walking Dead: The Complete First Season", []),  # ordinals aren't counted
])
def test_other_titles_keep_their_numbers(title, numbers):
    assert _numbers(title) == numbers


def test_a_number_said_in_words_and_in_figures_counts_twice():
    """"Two Worlds II" is the sequel of "Two Worlds", not the same numbers."""
    assert _numbers("Two Worlds") == [2]
    assert _numbers("Two Worlds II") == [2, 2]
    assert _numbers("Heroes of the Three Kingdoms 3") == [3, 3]
    assert _numbers("Romance of the Three Kingdoms III") == [3, 3]
    assert _numbers("Romance of the Three Kingdoms 3") == [3, 3]


def test_season_one_does_not_take_season_two(client):
    assert client.fetch_with_search(SEASON_ONE, "Sony PlayStation Vita") == []
    assert client.search(SEASON_ONE, "Sony PlayStation Vita") == []


def test_season_two_still_matches_season_2(client):
    meta = client.fetch("Walking Dead, The - Season 2 (USA)", "Sony PlayStation Vita")
    assert meta is not None and meta.name == "The Walking Dead: Season Two"
    assert 0.9 <= meta.match_score < 1.0
    assert meta.wheel_url.endswith("s2.png")


def test_zero_counts_too(client):
    """"Resident Evil" isn't "Resident Evil Zero"; "Resident Evil 0" is."""
    assert client.fetch_with_search("Resident Evil (USA)", "Nintendo GameCube") == []
    meta = client.fetch("Resident Evil 0 (USA)", "Nintendo GameCube")
    assert meta is not None and meta.name == "Resident Evil Zero"


def test_a_sequel_whose_number_is_in_the_name_stays_apart(client):
    """"Two Worlds" scores 0.87 against "Two Worlds II" and both say 2."""
    assert client.fetch_with_search("Two Worlds (USA)", "Windows") == []


def test_libretro_season_one_does_not_take_season_two():
    listing = lr.parse_tree("Sony_-_PlayStation_Vita", "master", {"truncated": False, "tree": [
        {"path": "Named_Logos/Walking Dead, The - Season Two (USA).png", "mode": "100644"},
    ]})
    assert lr.best_stem(listing, "Named_Logos", SEASON_ONE, 0.8) is None
    stem, score = lr.best_stem(listing, "Named_Logos", "Walking Dead, The - Season 2 (USA)", 0.8)
    assert stem == "Walking Dead, The - Season Two (USA)" and 0.8 <= score < 0.95


def test_thegamesdb_season_one_is_not_season_two():
    """TheGamesDB scores the names as given: 0.926 with the article in front."""
    two = "The Walking Dead: Season Two"
    one = "The Walking Dead - Season One (USA)"
    assert not _tgdb_same_game(one, two, similarity(one, two))
    two_figure = "The Walking Dead - Season 2 (USA)"
    assert _tgdb_same_game(two_figure, two, similarity(two_figure, two))
