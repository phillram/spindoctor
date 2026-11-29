"""LaunchBox rows that share a match key: the real game wins the tie.

``name_key`` drops ``(...)`` tags, so a mod filed under the game's own name
plus a tag ("Super Smash Bros. Melee (Slippi)", 2018, Not Rated) shares a key
with the game itself ("Super Smash Bros. Melee", 2001). The rows used to come
back in SQLite's order, and LaunchBox IDs are text ("198087" sorts before
"5654"), so on a real cabinet ``fetch-meta`` tagged Melee as the mod.
These tests build a tiny Metadata.zip in a temp folder: no network.
"""
from __future__ import annotations

import zipfile

import pytest

from spindoctor import launchbox as lb
from spindoctor.scraper import LaunchBoxClient

_GAMES = [
    # (id, platform, name, year) — mods listed first, as LaunchBox's file can have them
    ("198087", "Nintendo GameCube", "Super Smash Bros. Melee (Slippi)", "2018"),
    ("5654", "Nintendo GameCube", "Super Smash Bros. Melee", "2001"),
    ("99999", "Nintendo GameCube", "Baten Kaitos: Eternal Wings and the Lost Ocean [Hack]", "2015"),
    ("1234", "Nintendo GameCube", "Baten Kaitos: Eternal Wings and the Lost Ocean", "2004"),
    ("300", "Nintendo GameCube", "Ribbit King", "2005"),          # main name
    ("200", "Nintendo GameCube", "Frog Golf Deluxe", "2000"),     # "Ribbit King" only as an alternate name
    ("400", "Nintendo GameCube", "Wave Race", "2010"),
    ("401", "Nintendo GameCube", "Wave Race", "2003"),
    ("120", "Nintendo GameCube", "Tube Slider", "2003"),
    ("98", "Nintendo GameCube", "Tube Slider", "2003"),
    ("700", "Nintendo Wii", "Sonic Riders (Wii Edition)", "2008"),
    ("701", "Sega Dreamcast", "Sonic Riders", "2006"),
]


def _xml() -> str:
    games = "".join(
        f"<Game><Name>{name}</Name><ReleaseYear>{year}</ReleaseYear>"
        f"<DatabaseID>{gid}</DatabaseID><Platform>{platform}</Platform></Game>\n"
        for gid, platform, name, year in _GAMES
    )
    alt = ("<GameAlternateName><AlternateName>Ribbit King</AlternateName>"
           "<DatabaseID>200</DatabaseID></GameAlternateName>\n")
    platforms = "".join(f"<Platform><Name>{p}</Name></Platform>"
                        for p in sorted({g[1] for g in _GAMES}))
    return f'<?xml version="1.0" standalone="yes"?>\n<LaunchBox>{platforms}\n{games}{alt}</LaunchBox>\n'


@pytest.fixture
def index(tmp_path):
    zpath = tmp_path / "Metadata.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata.xml", _xml())
    path = tmp_path / "launchbox.sqlite"
    assert lb.build_index(zpath, path) == len(_GAMES)
    return path


def test_mod_with_a_tag_loses_to_the_real_game(index):
    client = LaunchBoxClient(index)
    found = client.fetch_with_search("Super Smash Bros. Melee (USA) (En,Ja) (Rev 2)", "Nintendo GameCube")
    assert [m.source_id for m in found] == ["5654", "198087"]
    assert found[0].name == "Super Smash Bros. Melee" and found[0].year == "2001"


def test_exact_rows_put_the_untagged_title_first(index):
    idx = lb.LaunchBoxIndex(index)
    rows = idx.exact(["Nintendo GameCube"], lb.name_key("Baten Kaitos - Eternal Wings and the Lost Ocean (USA)"))
    assert [r["id"] for r in rows] == ["1234", "99999"]


def test_main_name_beats_an_alternate_name(index):
    idx = lb.LaunchBoxIndex(index)
    rows = idx.exact(["Nintendo GameCube"], lb.name_key("Ribbit King (USA)"))
    assert [r["id"] for r in rows] == ["300", "200"]   # 200 is older, but only an alternate name


def test_older_release_first_when_names_are_equal(index):
    idx = lb.LaunchBoxIndex(index)
    rows = idx.exact(["Nintendo GameCube"], lb.name_key("Wave Race (USA)"))
    assert [r["id"] for r in rows] == ["401", "400"]


def test_ids_compare_as_numbers(index):
    idx = lb.LaunchBoxIndex(index)
    rows = idx.exact(["Nintendo GameCube"], lb.name_key("Tube Slider (USA)"))
    assert [r["id"] for r in rows] == ["98", "120"]    # as text, "120" sorted first


def test_earlier_platform_still_comes_first(index):
    idx = lb.LaunchBoxIndex(index)
    rows = idx.exact(["Nintendo Wii", "Sega Dreamcast"], lb.name_key("Sonic Riders"))
    assert [r["id"] for r in rows] == ["700", "701"]   # tagged, but on the platform asked first


def test_fuzzy_rows_that_share_the_best_key_break_the_tie_the_same_way(index):
    idx = lb.LaunchBoxIndex(index)
    hits = idx.fuzzy(["Nintendo GameCube"], lb.name_key("Baten Kaitos - Eternal Wing and the Lost Ocean"), 0.8)
    assert [r["id"] for r, _score in hits] == ["1234", "99999"]
