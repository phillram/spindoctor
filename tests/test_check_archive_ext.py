"""``check-archive-ext``: only archives RocketLauncher unpacks and can't use.

The cabinet below has one wheel whose module calls ``7z()`` (PCSX2) and one whose
emulator opens its archives itself (MAME). RocketLauncher's own code is the
reference: ``7z()`` stops when no file in the archive has an extension from
Rom_Extension, unless Skip Checks is on.
"""
from __future__ import annotations

import zipfile

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, save_config

UNPACKS = 'StartModule()\n7z(romPath, romName, romExtension, sevenZExtractPath)\nExitModule()\n'
PASSES_ON = 'StartModule()\n; 7z(romPath, romName, romExtension, sevenZExtractPath)\nExitModule()\n'
PS2 = "Sony PlayStation 2"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _zip(path, *names):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name in names:
            z.writestr(name, "x")


@pytest.fixture
def cabinet(isolated_config, tmp_path):
    rl, roms = tmp_path / "RocketLauncher", tmp_path / "Games"
    _write(rl / "Settings" / "Global RocketLauncher.ini", "[7z]\n7z_Enabled=true\n")
    _write(rl / "Settings" / "Global Emulators.ini",
           "[PCSX2]\nRom_Extension=iso|chd\nModule=PCSX2.ahk\n[MAME]\nRom_Extension=zip\nModule=MAME.ahk\n")
    _write(rl / "Modules" / "PCSX2" / "PCSX2.ahk", UNPACKS)
    _write(rl / "Modules" / "MAME" / "MAME.ahk", PASSES_ON)
    for system, emulator in ((PS2, "PCSX2"), ("MAME", "MAME")):
        _write(rl / "Settings" / system / "Emulators.ini",
               f"[ROMS]\nRom_Path=..\\Games\\{system}\nDefault_Emulator={emulator}\n")
    hs = tmp_path / "HyperSpin"
    (hs / "Databases").mkdir(parents=True)
    save_config(Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl), roms_dir=str(roms)))
    return rl, roms


def _check():
    result = CliRunner().invoke(cli, ["check-archive-ext", "--all"], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.output


def test_archives_the_emulator_opens_itself_are_left_alone(cabinet):
    _rl, roms = cabinet
    _zip(roms / "MAME" / "pacman.zip", "pacman.6e", "pacman.6f")
    out = _check()
    assert "pacman" not in out
    assert "MAME: 1 archive(s), RocketLauncher doesn't look inside" in out


def test_one_accepted_file_is_enough(cabinet):
    _rl, roms = cabinet
    _zip(roms / PS2 / "Ico (USA).zip", "Ico (USA).iso", "readme.txt")
    out = _check()
    assert "Ico" not in out and "Clean" in out


def test_archive_without_an_accepted_file_is_reported(cabinet):
    _rl, roms = cabinet
    _zip(roms / PS2 / "Ico (USA).zip", "Ico (USA).rvz", "readme.txt")
    _zip(roms / PS2 / "Okami (USA).zip", "Okami (USA).iso")
    out = _check()
    assert "Ico (USA).zip" in out and ".rvz" in out and ".chd, .iso" in out
    assert "Okami" not in out
    assert "1 of 2 archive(s)" in out
    assert "weren't checked" not in out


def test_an_archive_it_cannot_read_is_not_clean(cabinet):
    _rl, roms = cabinet
    _zip(roms / PS2 / "Okami (USA).zip", "Okami (USA).iso")
    (roms / PS2 / "Ico (USA).zip").write_bytes(b"cut short")
    out = _check()
    assert "Could not read archive: Ico (USA).zip" in out and "Clean" not in out
    assert "in each of the 1 archive(s) RocketLauncher unpacks, but 1 file(s) weren't checked" in out


@pytest.mark.parametrize("ini", [
    "[7z]\n7z_Enabled=false\n",
    "[Settings]\nSkipchecks=Rom Extension\n[7z]\n7z_Enabled=use_global\n",
])
def test_wheel_settings_that_stop_the_check_in_rocketlauncher(cabinet, ini):
    rl, roms = cabinet
    _write(rl / "Settings" / PS2 / "RocketLauncher.ini", ini)
    _zip(roms / PS2 / "Ico (USA).zip", "Ico (USA).rvz")
    assert "Ico" not in _check()


def test_game_with_an_emulator_of_its_own(cabinet):
    rl, roms = cabinet
    _write(rl / "Settings" / PS2 / "Games.ini", "[Ico (USA)]\nEmulator=MAME\n")
    _zip(roms / PS2 / "Ico (USA).zip", "Ico (USA).rvz")
    _zip(roms / PS2 / "Okami (USA).zip", "Okami (USA).rvz")
    out = _check()
    assert "Ico" not in out and "Okami (USA).zip" in out


def test_without_rocketlauncher_every_archive_is_listed(cabinet, tmp_path):
    _rl, roms = cabinet
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin"), roms_dir=str(roms)))
    _zip(roms / "MAME" / "pacman.zip", "pacman.6e")
    out = _check()
    assert "RocketLauncher config not found" in out and "pacman.zip" in out
    assert "1 archive(s) listed." in out
