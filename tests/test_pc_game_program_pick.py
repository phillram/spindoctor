"""Which program of a PC game's folder is the game.

The names are from a real cabinet, where a new game would have started its
configuration tool, its uninstaller or a console-window hider.
"""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from spindoctor.audit import scan_roms
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.rocketlauncher import _pick_best_exe, is_helper_program


@pytest.mark.parametrize("folder, helpers, game", [
    ("OUTRUN2006", ["Config.exe"], "OR2006C2C.exe"),
    ("Rocket Knight", ["Rocket Knight-Uninstall.exe"], "RocketKnight.exe"),
    ("Shank", ["activation.exe"], "Shank.exe"),
    ("Street Fighter X Tekken", ["GDFInstall.exe"], "SFTK.exe"),
    ("Sky Star Spark", ["KeyConfig.exe"], "SkyStarSpark_fullscreen.exe"),
    ("Homura", ["cmdow.exe"], "typex_loader.exe"),
    ("Super Mario 64 Coop Deluxe", ["coopdx_updater.exe"], "sm64coopdx.exe"),
    ("GigaWing Generations", ["game.exe"], "GigaWing Generations.exe"),   # named like its folder
    ("Level Editor Quest", ["readme.exe"], "Level Editor Quest.exe"),     # the word is in the title
    ("Only Config", [], "config.exe"),                                    # nothing better there
])
def test_the_game_is_picked_not_its_helpers(isolated_config, tmp_path, folder, helpers, game):
    where = tmp_path / "PC Games" / folder
    where.mkdir(parents=True)
    for name in [*helpers, game]:
        (where / name).touch()
    save_config(Config(system_overrides={"PC Games": {"recursive_scan": True, "rom_extensions": [".exe"]}}))
    found, = scan_roms("PC Games", tmp_path).values()
    assert found.path.name == game
    if helpers and helpers != ["game.exe"] and helpers != ["readme.exe"]:
        assert _pick_best_exe(where, folder).name == game   # "Fix a game that launches the wrong program"


def test_helper_words_count_only_as_whole_words():
    assert is_helper_program("AH3 Input Config") and is_helper_program("LocEditor")
    assert not is_helper_program("Reconfigured") and not is_helper_program("Raiden3")


def test_the_program_list_is_json_whatever_the_folder_is_called(isolated_config, tmp_path):
    exe = tmp_path / "PC Games" / "Halo [bold] Edition" / "halo.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    save_config(Config(hyperspin_dir=str(tmp_path), roms_dir=str(tmp_path)))
    result = CliRunner().invoke(cli, ["pc-fix-exe", "PC Games", "Halo [bold] Edition", "--list-candidates"])
    assert json.loads(result.output) == [str(exe)]
