"""New games on a PC wheel keep their title as written.

`add-pc-system`, `add-system` and `update-db` build a new game's
``<description>`` from its name. Each word's first letter was raised, which
suits lower-case ROM file names but not PC titles taken from install folders
and shortcuts, written as titles already: on a real wheel of Doom mods 129 of
671 came out wrong ("Doom II - Hell On Earth", "AVoid", "I Want"). And a
bracket inside a word was split off as a tag ("Deadliest Dem (o(li) Ti)on").
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor.audit import build_stub_entry
from spindoctor.cli import cli
from spindoctor.database import HyperspinDatabase
from spindoctor.romutils import clean_display_name

PC_TITLES = [
    "Doom II - Hell on Earth",
    "Doom the Way id Did",
    "aVoid",
    "i want",
    "Abort the alien",
    "Vogel im Kafig",
    "Doom souls 3",
    "105 - i'm not here anymore",
    "dead.air",
]


@pytest.mark.parametrize("title", PC_TITLES)
def test_keep_case_leaves_a_pc_title_as_written(title):
    assert clean_display_name(title, keep_case=True) == title


@pytest.mark.parametrize("title, expected", [
    ("Doom_II  -  Hell on Earth", "Doom II - Hell on Earth"),
    ("  i want ", "i want"),
])
def test_keep_case_still_tidies_spaces_and_underscores(title, expected):
    assert clean_display_name(title, keep_case=True) == expected


@pytest.mark.parametrize("title, expected", [
    ("Doom the Way id Did (v1.1)", "Doom the Way id Did"),
    ("Bellatrix - Tales of Orionis (Episode 1)", "Bellatrix - Tales of Orionis"),
])
def test_keep_case_with_stripped_tags(title, expected):
    assert clean_display_name(title, strip_variants=True, keep_case=True) == expected


def test_without_keep_case_words_are_still_raised():
    assert clean_display_name("Doom II - Hell on Earth") == "Doom II - Hell On Earth"
    assert clean_display_name("street fighter ii (USA)") == "Street Fighter II (USA)"


# ── brackets glued to a word ─────────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "Deadliest Dem(o(li)ti)on",
    "Foo(bar)(baz)",
    "Game (Hack (v2))",
    "Super Mario Bros.(USA)",
])
@pytest.mark.parametrize("keep_case", [False, True])
def test_a_bracket_glued_to_a_word_is_part_of_the_title(name, keep_case):
    assert clean_display_name(name, keep_case=keep_case) == name


def test_a_glued_bracket_survives_stripped_tags():
    assert clean_display_name("Deadliest Dem(o(li)ti)on (USA)", strip_variants=True) == (
        "Deadliest Dem(o(li)ti)on")


@pytest.mark.parametrize("name, expected", [
    ("Game (USA) (Rev 1)", "Game (USA) (Rev 1)"),
    ("Title (1990)(Publisher)(Disk 1 of 2)", "Title (1990) (Publisher) (Disk 1 of 2)"),
    ("(Prototype) Thing", "(Prototype) Thing"),
    ("Dot Hack G.U. Vol. 1 - Rebirth (USA) [!]", "Dot Hack G.U. Vol. 1 - Rebirth (USA) [!]"),
])
def test_rom_name_tags_are_found_as_before(name, expected):
    assert clean_display_name(name) == expected


@pytest.mark.parametrize("name, expected", [
    ("Game (USA) (Rev 1)", "Game"),
    ("Title (1990)(Publisher)(Disk 1 of 2)", "Title"),
    ("Dot Hack G.U. Vol. 1 - Rebirth (USA) [!]", "Dot Hack G.U. Vol. 1 - Rebirth"),
])
def test_rom_name_tags_are_stripped_as_before(name, expected):
    assert clean_display_name(name, strip_variants=True) == expected


# ── which systems keep the case ──────────────────────────────────────────────

def _overrides(config_home, overrides):
    cfg = config_mod.Config()
    cfg.system_overrides = overrides
    config_mod.save_config(cfg)
    config_mod.reset_override_cache()


@pytest.mark.parametrize("override, keeps", [
    ({"title_strategy": "smart"}, True),
    ({"recursive_scan": True}, True),
    ({"emulator": "PCLauncher"}, True),
    ({"emulator": "pclauncher "}, True),
    ({"emulator": "RetroArch"}, False),
    ({"rom_extensions": [".nes"]}, False),
])
def test_pc_systems_are_known_by_their_overrides(config_home, override, keeps):
    from spindoctor.audit import keeps_title_case

    _overrides(config_home, {"Doom": override, "Broken": "not a dict"})
    assert keeps_title_case("Doom") is keeps
    assert keeps_title_case("Broken") is False
    assert keeps_title_case("Nintendo Entertainment System") is False


def test_stub_entry_keeps_case_for_a_pc_system(config_home):
    _overrides(config_home, {"Doom": {"emulator": "PCLauncher"}})
    assert build_stub_entry("aVoid", system_name="Doom").description == "aVoid"
    assert build_stub_entry("aVoid", system_name="NES").description == "AVoid"
    assert build_stub_entry("aVoid").description == "AVoid"


def test_stub_entry_keep_case_given_outright():
    assert build_stub_entry("i want", keep_case=True).description == "i want"
    assert build_stub_entry("i want", keep_case=False).description == "I Want"


# ── the commands ─────────────────────────────────────────────────────────────

def _pc_library(tmp_path, config_home, names, overrides):
    roms = tmp_path / "roms"
    hs = tmp_path / "hs"
    (roms / "Doom").mkdir(parents=True)
    (hs / "Databases").mkdir(parents=True)
    for name in names:
        (roms / "Doom" / f"{name}.ini").write_text("[x]\n", encoding="utf-8")
    cfg = config_mod.Config()
    cfg.roms_dir = str(roms)
    cfg.hyperspin_dir = str(hs)
    cfg.system_overrides = {"Doom": overrides}
    config_mod.save_config(cfg)
    config_mod.reset_override_cache()
    return hs / "Databases" / "Doom" / "Doom.xml"


def _descriptions(xml):
    db = HyperspinDatabase("Doom", xml)
    db.load()
    return {name: game.description for name, game in db.games().items()}


def test_update_db_keeps_pc_titles_as_written(tmp_path, config_home):
    xml = _pc_library(tmp_path, config_home, ["Doom II - Hell on Earth", "aVoid", "i want"],
                      {"rom_extensions": [".ini"], "emulator": "PCLauncher"})

    result = CliRunner().invoke(cli, ["update-db", "--system", "Doom", "--apply"])

    assert result.exit_code == 0, result.output
    assert _descriptions(xml) == {
        "Doom II - Hell on Earth": "Doom II - Hell on Earth",
        "aVoid": "aVoid",
        "i want": "i want",
    }


def test_update_db_dry_run_shows_the_kept_title(tmp_path, config_home):
    _pc_library(tmp_path, config_home, ["Abort the alien"],
                {"rom_extensions": [".ini"], "emulator": "PCLauncher"})

    result = CliRunner().invoke(cli, ["update-db", "--system", "Doom"])

    assert result.exit_code == 0, result.output
    assert '"Abort the alien"' in result.output
    assert "Abort The Alien" not in result.output


def test_update_db_still_raises_words_on_other_wheels(tmp_path, config_home):
    xml = _pc_library(tmp_path, config_home, ["i want"], {"rom_extensions": [".ini"]})

    result = CliRunner().invoke(cli, ["update-db", "--system", "Doom", "--apply"])

    assert result.exit_code == 0, result.output
    assert _descriptions(xml) == {"i want": "I Want"}


def test_add_system_keeps_pc_titles_as_written(tmp_path, config_home):
    xml = _pc_library(tmp_path, config_home, ["Doom the Way id Did", "Deadliest Dem(o(li)ti)on"],
                      {"rom_extensions": [".ini"], "emulator": "PCLauncher"})

    result = CliRunner().invoke(cli, [
        "add-system", "Doom", "--no-menu", "--no-system-media", "--no-game-media", "--apply"])

    assert result.exit_code == 0, result.output
    assert _descriptions(xml) == {
        "Doom the Way id Did": "Doom the Way id Did",
        "Deadliest Dem(o(li)ti)on": "Deadliest Dem(o(li)ti)on",
    }


def test_add_pc_system_keeps_folder_and_shortcut_titles(tmp_path, config_home, monkeypatch):
    import spindoctor.pc_titles as pc_titles_mod

    monkeypatch.setattr(pc_titles_mod, "CACHE_DIR", config_home / "pc_titles_cache")
    roms = tmp_path / "roms"
    hs = tmp_path / "hs"
    rl = tmp_path / "rl"
    for d in (roms / "PC Games", hs / "Databases", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    game = roms / "PC Games" / "Doom II - Hell on Earth"
    game.mkdir()
    (game / "doom2.exe").touch()
    (roms / "PC Games" / "aVoid.lnk").touch()
    cfg = config_mod.Config(roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    config_mod.save_config(cfg)
    config_mod.reset_override_cache()

    result = CliRunner().invoke(cli, [
        "add-pc-system", "PC Games", "--no-system-media", "--no-game-media",
        "--no-menu", "--no-interactive", "--apply"], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    db = HyperspinDatabase("PC Games", Path(hs) / "Databases" / "PC Games" / "PC Games.xml")
    db.load()
    assert {n: g.description for n, g in db.games().items()} == {
        "Doom II - Hell on Earth": "Doom II - Hell on Earth",
        "aVoid": "aVoid",
    }
