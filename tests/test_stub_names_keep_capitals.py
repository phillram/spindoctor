"""Stub display names keep a word's own capitals.

`update-db`, `add-pc-system` and `pc-rename` build a new game's
``<description>`` from its file name. Each word used to go through
``str.capitalize()``, which also lowered the rest of the word, so a
real GameCube/Wii/PS2 library came out as "Pokemon Xd", "Warioware" and
"Persona 3 Fes".
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor.audit import build_stub_entry
from spindoctor.cli import cli
from spindoctor.database import HyperspinDatabase
from spindoctor.romutils import clean_display_name
from tests.helpers import build_nes_library


@pytest.mark.parametrize("rom_name, expected", [
    ("Pokemon XD - Gale of Darkness (USA)", "Pokemon XD - Gale Of Darkness (USA)"),
    ("Shining Force EXA (USA)", "Shining Force EXA (USA)"),
    ("Shin Megami Tensei - Persona 3 FES (USA)", "Shin Megami Tensei - Persona 3 FES (USA)"),
    ("WarioWare - Smooth Moves (USA) (En,Fr,Es)", "WarioWare - Smooth Moves (USA) (En,Fr,Es)"),
    ("MadWorld (USA) (En,Fr,Es)", "MadWorld (USA) (En,Fr,Es)"),
    ("Punch-Out!! (USA) (En,Fr,Es) (Rev 1)", "Punch-Out!! (USA) (En,Fr,Es) (Rev 1)"),
    ("Dot Hack G.U. Vol. 1 - Rebirth (USA)", "Dot Hack G.U. Vol. 1 - Rebirth (USA)"),
])
def test_capitals_inside_a_word_are_kept(rom_name, expected):
    assert clean_display_name(rom_name) == expected


@pytest.mark.parametrize("rom_name, expected", [
    ("super_mario_bros", "Super Mario Bros"),
    ("street fighter ii (USA)", "Street Fighter II (USA)"),
    ("final fantasy vii", "Final Fantasy VII"),
    ("1942 (Japan)", "1942 (Japan)"),
])
def test_lower_case_words_are_still_raised(rom_name, expected):
    assert clean_display_name(rom_name) == expected


@pytest.mark.parametrize("rom_name, expected", [
    ("Pokemon XD - Gale of Darkness (USA)", "Pokemon XD - Gale Of Darkness"),
    ("Punch-Out!! (USA) (En,Fr,Es) (Rev 1)", "Punch-Out!!"),
    ("Dot Hack G.U. Vol. 1 - Rebirth (USA) [!]", "Dot Hack G.U. Vol. 1 - Rebirth"),
    ("1942 (Japan)", "1942"),
])
def test_stripped_names_keep_their_capitals_and_punctuation(rom_name, expected):
    assert clean_display_name(rom_name, strip_variants=True) == expected


def test_stub_entry_uses_the_kept_capitals():
    stub = build_stub_entry("Super Smash Bros. Melee (USA) (En,Ja) (Rev 2)")
    assert stub.name == "Super Smash Bros. Melee (USA) (En,Ja) (Rev 2)"
    assert stub.description == "Super Smash Bros. Melee (USA) (En,Ja) (Rev 2)"


def test_update_db_writes_the_kept_capitals(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    (Path(cfg.roms_dir) / "nes" / "Pokemon XD - Gale of Darkness (USA).nes").write_text(
        "rom", encoding="utf-8")

    result = CliRunner().invoke(cli, ["update-db", "--system", "nes", "--apply"])

    assert result.exit_code == 0, result.output
    db = HyperspinDatabase("nes", Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml")
    assert db.get("Pokemon XD - Gale of Darkness (USA)").description == (
        "Pokemon XD - Gale Of Darkness (USA)")
