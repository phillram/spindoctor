"""LaunchBox: a game's wheel logo from another version of the same game.

On a real cabinet, 37 of 80 new PlayStation Vita games had a LaunchBox Vita
entry with no Clear Logo, while the same game on PS4, PS3, Switch, PC or
Wii U had one. A logo is the same on every platform, so ``fetch-media``
now takes it from such a version, but only from one with a developer or
publisher in common: LaunchBox also has a 2016 Atari 2600 homebrew "Boss!",
a 1990 Commodore 64 "Bastion" and a 1996 Amiga "Access Denied", which are
other games. These tests build a tiny Metadata.zip in a temp folder: no
network.
"""
from __future__ import annotations

import csv
import zipfile

import pytest
from click import unstyle
from click.testing import CliRunner

from spindoctor import launchbox as lb
from spindoctor.scraper import (
    ChainedMetadataClient, GameMetadata, LaunchBoxClient, MediaCandidate, borrowed_from,
)

VITA = "Sony Playstation Vita"

# (id, platform, name, year, developer, publisher, [(logo file, region)], [(other type, file)])
_GAMES = [
    ("10", VITA, "Bastion", "2015", "Supergiant Games", "Limited Run Games", [], [("Box - Front", "vita-box.jpg")]),
    ("11", "Commodore 64", "Bastion", "1990", "Steve Harter", "COMPUTE! Publications", [("c64.png", "")], []),
    ("12", "Sony Playstation 4", "Bastion", "2015", "Supergiant Games", "Warner Bros. Interactive Entertainment",
     [("ps4.png", "")], [("Box - Front", "ps4-box.jpg"), ("Screenshot - Gameplay", "ps4-shot.png")]),
    ("13", "Nintendo Switch", "Bastion", "2018", "Supergiant Games", "Supergiant Games", [("switch.png", "World")], []),
    ("14", "Windows", "Bastion", "2011", "Supergiant Games", "Supergiant Games", [("pc.png", "")], []),
    ("20", VITA, "Boss!", "2014", "Fair Play Labs", "Fair Play Labs", [], []),
    ("21", "Atari 2600", "Boss!", "2016", "Jason Santuci", "The Ludicrous Ones", [("a2600.png", "World")], []),
    ("30", VITA, "Access Denied", "2016", "Stately Snail", "Stately Snail", [], []),
    ("31", "Commodore Amiga", "Access Denied", "1996", "", "Solo Software", [("amiga.png", "")], []),
    ("32", "Sony Playstation 4", "Access Denied", "2016", "Stately Snail", "eastasiasoft", [("ad-ps4.png", "")], []),
    ("40", VITA, "Bombing Busters", "2014", "Sanuk Games", "Sanuk Games", [], []),
    ("41", "Sony Playstation 4", "Bombing Busters", "2015", "", "Sanuk Games SARL", [("bb-ps4.png", "")], []),
    ("50", VITA, "Another World: 20th Anniversary Edition", "2014", "Eric Chahi", "Digital Lounge", [], []),
    ("51", "Sony Playstation 4", "Another World: 20th Anniversary Edition", "2014", "The Digital Lounge",
     "The Digital Lounge", [("aw-ps4.png", "World")], []),
    ("60", VITA, "Block-a-Pix Deluxe", "2019", "Lightwood Consultancy Limited", "Lightwood Consultancy Limited",
     [], []),
    ("61", "Nintendo Switch", "Block-a-Pix Deluxe", "2019", "", "", [("bp-switch.png", "World")], []),
    ("70", VITA, "Nameless Quest", "2017", "", "", [], []),
    ("71", "Sony Playstation 4", "Nameless Quest", "2017", "Somebody", "Somebody", [("nq-ps4.png", "")], []),
    ("80", VITA, "Amnesia: Memories", "2013", "Otomate", "Idea Factory", [], []),
    ("81", "Nintendo Switch", "Amnesia Memories", "2022", "Idea Factory", "Idea Factory",
     [("am-switch.png", "World")], []),
    ("82", "Windows", "Amnesia: Memories", "2015", "Otomate", "Idea Factory International", [("am-pc.png", "World")], []),
    ("90", VITA, "Comet Courier", "2016", "Orbit Works", "Orbit Works", [], []),
    ("91", "Sony Playstation 4", "Comet Courier", "2016", "Orbit Works", "Orbit Works", [("cc-ps4-jp.png", "Japan")], []),
    ("92", "Sony Playstation 3", "Comet Courier", "2016", "Orbit Works", "Orbit Works",
     [("cc-ps3-na.png", "North America")], []),
    ("93", "Nintendo Switch", "Comet Courier", "2016", "Orbit Works", "Orbit Works",
     [("cc-switch-na.png", "North America")], []),
    ("100", VITA, "Assassin's Creed III: Liberation", "2012", "Ubisoft Sofia", "Ubisoft", [("acl-vita.png", "")], []),
    ("101", "Sony Playstation 3", "Assassin's Creed III: Liberation", "2014", "Ubisoft Sofia", "Ubisoft",
     [("acl-ps3.png", "North America")], []),
    ("110", VITA, "Bouncy Bullets", "2019", "Petite Games", "Ratalaika Games", [], []),
    ("111", "Sony Playstation 4", "Bouncy Bullets", "2019", "Petite Games", "Ratalaika Games", [("bnc-ps4.png", "")], []),
]


def _xml(games) -> str:
    parts = []
    for gid, platform, name, year, dev, pub, logos, others in games:
        parts.append(f"<Game><Name>{name}</Name><ReleaseYear>{year}</ReleaseYear>"
                     f"<Developer>{dev}</Developer><Publisher>{pub}</Publisher>"
                     f"<DatabaseID>{gid}</DatabaseID><Platform>{platform}</Platform></Game>")
        for fname, region in logos:
            parts.append(f"<GameImage><DatabaseID>{gid}</DatabaseID><FileName>{fname}</FileName>"
                         f"<Type>Clear Logo</Type><Region>{region}</Region></GameImage>")
        for kind, fname in others:
            parts.append(f"<GameImage><DatabaseID>{gid}</DatabaseID><FileName>{fname}</FileName>"
                         f"<Type>{kind}</Type></GameImage>")
    body = "\n".join(parts).replace("&", "&amp;")
    return f'<?xml version="1.0" standalone="yes"?>\n<LaunchBox>\n{body}\n</LaunchBox>\n'


@pytest.fixture
def index(tmp_path):
    zpath = tmp_path / "Metadata.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata.xml", _xml(_GAMES))
    path = tmp_path / "launchbox.sqlite"
    assert lb.build_index(zpath, path) == len(_GAMES)
    return path


def _vita(index, rom):
    [meta, *_] = LaunchBoxClient(index).fetch_with_search(rom, "Sony PlayStation Vita")
    return meta


# ─── which version lends its logo ─────────────────────────────────────────────

def test_a_logo_from_the_same_makers_version_on_the_closest_platform(index):
    meta = _vita(index, "Bastion (USA)")
    assert meta.source_id == "10"                       # still the Vita entry's own details
    assert meta.wheel_url == lb.IMAGE_BASE + "ps4.png"  # PS4 before Switch (better region) and PC
    assert borrowed_from(meta, "wheel") == "Sony Playstation 4"
    assert [c.borrowed_from for c in meta.media_candidates["wheel"]] == ["Sony Playstation 4"]


def test_only_the_logo_is_borrowed(index):
    meta = _vita(index, "Bastion (USA)")
    assert meta.artwork_url == lb.IMAGE_BASE + "vita-box.jpg"     # the Vita's own box
    assert meta.snap_url == ""                                    # the PS4's screenshot isn't lent
    assert borrowed_from(meta, "artwork") == ""


@pytest.mark.parametrize("rom,other", [
    ("Boss (USA)", "a2600.png"),                 # 2016 Atari 2600 homebrew, other makers
    ("Access Denied (USA)", "amiga.png"),        # 1996 Amiga game, only a publisher of its own
    ("Bastion (USA)", "c64.png"),                # 1990 Commodore 64 game
])
def test_a_look_alike_by_other_makers_never_lends_its_logo(index, rom, other):
    meta = _vita(index, rom)
    urls = [c.url for c in meta.media_candidates.get("wheel", [])]
    assert lb.IMAGE_BASE + other not in urls
    if rom.startswith("Boss"):
        assert meta.wheel_url == "" and borrowed_from(meta, "wheel") == ""


def test_access_denied_takes_the_ps4_logo_not_the_amiga_one(index):
    meta = _vita(index, "Access Denied (USA)")
    assert (meta.wheel_url, borrowed_from(meta, "wheel")) == (lb.IMAGE_BASE + "ad-ps4.png", "Sony Playstation 4")


@pytest.mark.parametrize("rom,logo", [
    ("Bombing Busters (USA)", "bb-ps4.png"),                                    # "Sanuk Games SARL"
    ("Another World - 20th Anniversary Edition (USA)", "aw-ps4.png"),           # "The Digital Lounge"
])
def test_a_maker_spelled_differently_still_matches(index, rom, logo):
    meta = _vita(index, rom)
    assert meta.wheel_url == lb.IMAGE_BASE + logo
    assert borrowed_from(meta, "wheel") == "Sony Playstation 4"


def test_entries_without_makers_neither_lend_nor_borrow(index):
    assert _vita(index, "Block-a-Pix Deluxe (USA)").wheel_url == ""    # Switch entry names no maker
    assert _vita(index, "Nameless Quest (USA)").wheel_url == ""        # Vita entry names no maker


def test_region_comes_after_the_platform_maker(index):
    usa = _vita(index, "Comet Courier (USA)")
    assert (usa.wheel_url, borrowed_from(usa, "wheel")) == (lb.IMAGE_BASE + "cc-ps3-na.png", "Sony Playstation 3")
    japan = _vita(index, "Comet Courier (Japan)")
    assert japan.wheel_url == lb.IMAGE_BASE + "cc-ps4-jp.png"


def test_the_nearest_release_year_breaks_a_tie(index):
    meta = _vita(index, "Amnesia - Memories (USA)")                 # Vita 2013: PC 2015 before Switch 2022
    assert (meta.wheel_url, borrowed_from(meta, "wheel")) == (lb.IMAGE_BASE + "am-pc.png", "Windows")


def test_an_entry_with_its_own_logo_keeps_it(index):
    meta = _vita(index, "Assassin's Creed III - Liberation (USA)")
    assert meta.wheel_url == lb.IMAGE_BASE + "acl-vita.png"
    assert borrowed_from(meta, "wheel") == ""
    assert [c.url for c in meta.media_candidates["wheel"]] == [lb.IMAGE_BASE + "acl-vita.png"]


def test_a_close_spelling_borrows_by_the_matched_entrys_own_title(index):
    meta = _vita(index, "Bouncy Bullet (USA)")
    assert meta.source_id == "110" and meta.match_score < 1.0
    assert borrowed_from(meta, "wheel") == "Sony Playstation 4"


# ─── makers and platform makers ───────────────────────────────────────────────

@pytest.mark.parametrize("a,b", [
    ("Sanuk Games", "Sanuk Games SARL"),
    ("The Digital Lounge", "Digital Lounge"),
    ("Top Hat Studios Inc", "Top Hat Studios"),
    ("Mad Gear Games", "MadGearGames"),
    ("Ubisoft Entertainment", "Ubisoft"),
    ("Idea Factory International", "Idea Factory"),
    ("Sega of America", "Sega"),
    ("Dejobaan Games, Owlchemy Labs", "Owlchemy Labs"),
    ("Pokémon Company", "Pokemon"),
])
def test_maker_names_that_are_the_same_maker(a, b):
    assert lb.maker_keys(a) & lb.maker_keys(b)


@pytest.mark.parametrize("a,b", [
    ("Steve Harter", "Supergiant Games"),
    ("Binary Design, Ltd.", "Other Design, Ltd."),     # not by their shared "Ltd."
    ("N/A", "n/a"),
    ("Unknown", "Unknown"),
    ("Self-Published", "Self published"),
    ("Various", "Various"),
    ("", ""),
])
def test_maker_names_that_prove_nothing(a, b):
    assert not lb.maker_keys(a) & lb.maker_keys(b)


def test_platform_makers():
    assert lb.platform_family("Sony Playstation Vita") == lb.platform_family("Sony PSP") == "sony"
    assert lb.platform_family("MS-DOS") == lb.platform_family("Windows") == "windows"
    assert lb.platform_family("Nintendo Switch") != lb.platform_family("Sony Playstation 4")


def test_borrowing_uses_fixed_parameterized_queries(index):
    client = LaunchBoxClient(index)
    connection = client._index._con

    class FixedQueries:
        def execute(self, sql, values=()):
            assert sql in {
                "SELECT id FROM names WHERE key = ?",
                "SELECT * FROM games WHERE id = ?",
                "SELECT type, file, region FROM images WHERE id = ? ORDER BY rowid",
                "SELECT DISTINCT platform FROM games",
            }
            return connection.execute(sql, values)

    client._index._con = FixedQueries()
    try:
        [meta] = client.fetch_with_search("Bastion (USA)", "Sony PlayStation Vita")
        assert borrowed_from(meta, "wheel") == "Sony Playstation 4"
    finally:
        connection.close()


# ─── where it shows ───────────────────────────────────────────────────────────

def test_the_picker_label_says_where_a_logo_comes_from():
    cand = MediaCandidate(url="u", region="", format="png", source_type="Clear Logo",
                          borrowed_from="Sony Playstation 4")
    assert cand.label().endswith("from Sony Playstation 4")
    assert "from" not in MediaCandidate(url="u", format="png").label()


def test_a_borrowed_logo_keeps_its_note_through_a_source_list(index):
    class _SnapOnly:
        source_name = "first"

        def fetch_with_search(self, game_name, system_name, threshold=0.80):
            return [GameMetadata(name=game_name, source="first", source_id="x", match_score=1.0,
                                 snap_url="snap")]

    [meta, *_] = ChainedMetadataClient([_SnapOnly(), LaunchBoxClient(index)]).fetch_with_search(
        "Bastion (USA)", "Sony PlayStation Vita")
    assert (meta.source, meta.snap_url) == ("first", "snap")
    assert borrowed_from(meta, "wheel") == "Sony Playstation 4"


def _library(tmp_path, monkeypatch, index):
    from spindoctor import config as config_mod
    from tests.helpers import build_nes_library

    cfg = build_nes_library(tmp_path)               # mario, zelda, contra: wheel + snap each
    cfg.system_overrides = {"nes": {"launchbox_platform": [VITA]}}
    config_mod.save_config(cfg)
    # Read as the NES wheel's LaunchBox platform; put back after the test.
    monkeypatch.setattr(config_mod, "_OVERRIDE_CACHE", dict(cfg.system_overrides))
    wheels = tmp_path / "hs" / "Media" / "nes" / "Images" / "Wheel"
    (wheels / "zelda.png").unlink()
    (wheels / "contra.png").unlink()
    monkeypatch.setattr(lb, "LAUNCHBOX_DIR", index.parent)
    monkeypatch.setattr(lb, "INDEX_NAME", index.name)


# The NES test library's games as Vita entries: zelda's logo only on the 3DS, contra's nowhere.
_NES_AS_VITA = [
    ("900", VITA, "zelda", "1986", "Nintendo EAD", "Nintendo", [], []),
    ("901", "Nintendo 3DS", "zelda", "2011", "Grezzo", "Nintendo of America", [("zelda-3ds.png", "")], []),
    ("902", VITA, "contra", "1988", "Konami", "Konami", [], []),
]


def _index_with_zelda(tmp_path):
    zpath = tmp_path / "lb" / "Metadata.zip"
    zpath.parent.mkdir()
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("Metadata.xml", _xml(_GAMES + _NES_AS_VITA))
    lb.build_index(zpath, zpath.parent / "launchbox.sqlite")
    return zpath.parent / "launchbox.sqlite"


def _report_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    header = rows[0]
    col = header.index("wheel_borrowed_from")
    return {r[1]: r[col] for r in rows[1:] if len(r) > col}


def test_fetch_media_dry_run_says_where_the_logo_comes_from(tmp_path, config_home, monkeypatch):
    from spindoctor.cli import cli
    _library(tmp_path, monkeypatch, _index_with_zelda(tmp_path))
    report = tmp_path / "report.csv"

    result = CliRunner().invoke(cli, ["fetch-media", "--system", "nes", "--types", "wheel",
                                      "--source", "launchbox", "-v", "--report", str(report)])

    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert "wheel logo borrowed from the Nintendo 3DS version" in out          # -v
    assert "logo of the Nintendo 3DS version" in out                          # the game's own lines
    assert "Would download: 1" in out and "No URL: 1" in out                  # contra: no logo anywhere
    assert _report_rows(report) == {"mario": "", "zelda": "Nintendo 3DS", "contra": ""}


def test_fetch_media_apply_reports_the_borrowed_logo(tmp_path, config_home, monkeypatch):
    from spindoctor import media as media_mod
    from spindoctor.cli import cli
    from spindoctor.media import DownloadResult

    _library(tmp_path, monkeypatch, _index_with_zelda(tmp_path))
    urls = {}

    def download_many(self, jobs, system_name, overwrite=False, max_workers=4, on_complete=None):
        results = []
        for game_name, media_type, url in jobs:
            urls[game_name] = url
            ok = bool(url)
            r = DownloadResult(game_name=game_name, media_type=media_type, success=ok,
                               path=self.media_path(system_name, game_name, media_type),
                               error="" if ok else "No URL")
            results.append(r)
            if on_complete:
                on_complete(r)
        return results

    monkeypatch.setattr(media_mod.MediaDownloader, "download_many", download_many)
    report = tmp_path / "report.csv"

    result = CliRunner().invoke(cli, ["fetch-media", "--system", "nes", "--types", "wheel",
                                      "--source", "launchbox", "--apply", "--report", str(report)])

    assert result.exit_code == 0, result.output
    assert urls["zelda"] == lb.IMAGE_BASE + "zelda-3ds.png"
    assert "logo of the Nintendo 3DS version" in unstyle(result.output)
    assert _report_rows(report)["zelda"] == "Nintendo 3DS"

def test_a_logo_borrowed_on_one_wheel_isnt_noted_on_another(tmp_path, config_home, monkeypatch):
    import shutil

    from spindoctor import cli as cli_mod
    from spindoctor import config as config_mod
    from spindoctor.cli import cli

    _library(tmp_path, monkeypatch, _index_with_zelda(tmp_path))
    # A second wheel whose LaunchBox platform is the 3DS, where zelda has its own logo.
    hs, roms = tmp_path / "hs", tmp_path / "roms"
    shutil.copytree(hs / "Media" / "nes", hs / "Media" / "nes2")
    shutil.copytree(roms / "nes", roms / "nes2")
    (hs / "Databases" / "nes2").mkdir()
    shutil.copy(hs / "Databases" / "nes" / "nes.xml", hs / "Databases" / "nes2" / "nes2.xml")
    cfg = config_mod.load_config()
    cfg.system_overrides["nes2"] = {"launchbox_platform": ["Nintendo 3DS"]}
    config_mod.save_config(cfg)
    monkeypatch.setattr(config_mod, "_OVERRIDE_CACHE", dict(cfg.system_overrides))
    monkeypatch.setattr(cli_mod, "get_systems", lambda config: ["nes", "nes2"])
    report = tmp_path / "report.csv"

    result = CliRunner().invoke(cli, ["fetch-media", "--all", "--types", "wheel",
                                      "--source", "launchbox", "--report", str(report)])

    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert out.count("logo of the Nintendo 3DS version") == 1, out
    with open(report, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    col = rows[0].index("wheel_borrowed_from")
    assert {(r[0], r[1]): r[col] for r in rows[1:] if r[1] == "zelda"} == {
        ("nes", "zelda"): "Nintendo 3DS", ("nes2", "zelda"): ""}
