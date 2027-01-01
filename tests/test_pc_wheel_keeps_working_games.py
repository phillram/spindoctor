"""``add-pc-system`` and ``pc-rename`` leave the games alone that already start.

Both find games by their folders, and took every other game for an uninstalled one.
On a real cabinet, "Scan and add new games" would have removed the 725 mods of a Doom
wheel (all started by one source port) with their INIs, and written INIs over the
hand-made settings of a Taito Type X wheel.
"""
from __future__ import annotations

import re

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor.cli import cli


@pytest.fixture
def wheel(isolated_config, tmp_path):
    """``wheel(folders, {game: ini text}, shared ini text, database games)``."""
    dirs = {name: tmp_path / name for name in ("roms", "hs", "rl", "backups", "port")}
    for folder in dirs.values():
        folder.mkdir()
    (dirs["port"] / "doom.exe").touch()
    system = "Wheel"
    config_mod.save_config(config_mod.Config(
        roms_dir=str(dirs["roms"]), hyperspin_dir=str(dirs["hs"]), rocketlauncher_dir=str(dirs["rl"]),
        backup_dir=str(dirs["backups"]),
        system_overrides={system: {"recursive_scan": True, "rom_extensions": [".exe"], "emulator": "PCLauncher"}}))
    inis = dirs["rl"] / "Modules" / "PCLauncher"
    database = dirs["hs"] / "Databases" / system / f"{system}.xml"

    def build(files, games, own=None, shared=""):
        for name in files:
            (dirs["roms"] / system / name).parent.mkdir(parents=True, exist_ok=True)
            (dirs["roms"] / system / name).touch()
        (inis / system).mkdir(parents=True)
        for game, text in (own or {}).items():
            (inis / system / f"{game}.ini").write_text(f"[{game}]\n{text}\n", encoding="utf-8")
        if shared:
            (inis / f"{system}.ini").write_text(shared, encoding="utf-8")
        settings = dirs["rl"] / "Settings" / system
        settings.mkdir(parents=True)
        (settings / "Emulators.ini").write_text(
            "[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path=X\n\n[PCLauncher]\nRom_Extension=exe\n", encoding="utf-8")
        database.parent.mkdir(parents=True)
        database.write_text("<menu>" + "".join(
            f'<game name="{g}"><description>{g}</description></game>' for g in games) + "</menu>", encoding="utf-8")

    def run(command, *extra):
        args = [command, system, "--no-interactive", *extra]
        if command == "add-pc-system":
            args += ["--no-menu", "--no-system-media", "--no-game-media"]
        config_mod.reset_override_cache()
        result = CliRunner().invoke(cli, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return " ".join(result.output.split())

    build.run, build.dirs, build.system = run, dirs, system
    build.own = lambda: {p.stem: p.read_text(encoding="utf-8") for p in (inis / system).glob("*.ini")}
    build.games = lambda: sorted(re.findall(r'<game name="([^"]+)"', database.read_text(encoding="utf-8")))
    build.settings = lambda: (dirs["rl"] / "Settings" / system / "Emulators.ini").read_text(encoding="utf-8")
    yield build
    config_mod.reset_override_cache()


def test_mods_started_by_one_program_stay_on_the_wheel(wheel):
    port, mods = wheel.dirs["port"] / "doom.exe", wheel.dirs["roms"] / wheel.system / "Mods"
    own = {name: f'Application={port}\nParameters=-file "{mods / name / "m.wad"}"' for name in ("Sigil", "Eviternity")}
    own["Uninstalled"] = f"Application={wheel.dirs['roms'] / wheel.system / 'Uninstalled' / 'game.exe'}"
    wheel(["Mods/Sigil/AV.EXE", "New Game/New Game.exe"], [*own, "Steam Game"], {**own, "Steam Game": "SteamID=1234"})

    preview = wheel.run("add-pc-system")
    assert "would add: New Game" in preview and "would add: Mods" not in preview
    assert "would remove (stale): Uninstalled" in preview and preview.count("would remove") == 1
    assert "would delete 1 stale INI(s)" in preview

    wheel.run("add-pc-system", "--apply")
    assert wheel.games() == ["Eviternity", "New Game", "Sigil", "Steam Game"]
    assert sorted(wheel.own()) == ["Eviternity", "New Game", "Sigil", "Steam Game"]
    assert "Parameters=-file" in wheel.own()["Sigil"]
    saved, = wheel.dirs["backups"].rglob("Uninstalled.ini*")   # the deleted INI is kept as a backup
    assert "Application=" in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["add-pc-system", "pc-rename"])
def test_a_game_in_the_shared_ini_gets_no_ini_of_its_own(wheel, command):
    game = wheel.dirs["roms"] / wheel.system
    wheel(["Raiden III/cmdow.exe", "Raiden III/Raiden III.bat", "KOF 98 - UM/game.exe", "New/New.exe"],
          ["Raiden III", "KOF 98, UM"], shared=(
              f"[Raiden III]\nApplication={game / 'Raiden III' / 'Raiden III.bat'}\nAppWaitExe=game.exe\n"
              f"[KOF 98, UM]\nApplication={game / 'KOF 98 - UM' / 'game.exe'}\n"))
    before = wheel.settings()
    wheel.run(command, "--apply")
    assert "Raiden III" not in wheel.own()
    assert "New" in wheel.own()
    if command == "add-pc-system":
        assert wheel.games() == ["KOF 98, UM", "New", "Raiden III"]   # "KOF 98 - UM" is no new game
        assert wheel.settings() == before   # Rom_Extension=ini would hide the games with no INI


@pytest.mark.parametrize("overwrite", [False, True])
def test_another_program_than_the_pick_is_not_stale(wheel, overwrite):
    game = wheel.dirs["roms"] / wheel.system
    own = {"OutRun": f"Application={game / 'OutRun' / 'OR2006C2C.EXE'}\nFadeTitle=OutRun",
           "Moved": f"Application={game / 'Old Folder' / 'moved.exe'}"}
    wheel(["OutRun/Config.exe", "OutRun/OR2006C2C.EXE", "Moved/moved.exe"], list(own), own)
    extra = ["--overwrite-pclauncher"] if overwrite else []
    assert "1 stale, 1 current" in wheel.run("pc-rename", *extra)
    wheel.run("pc-rename", "--apply", *extra)
    assert "OR2006C2C.EXE" in wheel.own()["OutRun"] and "FadeTitle=OutRun" in wheel.own()["OutRun"]
    assert ("Old Folder" in wheel.own()["Moved"]) is not overwrite


def test_an_origin_game_stays_on_the_wheel(wheel):
    gone = f"Application={wheel.dirs['roms'] / wheel.system / 'Gone' / 'game.exe'}\n"
    wheel(["New/New.exe"], ["Dead Space", "Gone"],
          {"Dead Space": "OriginGame=true\nFadeTitle=Dead Space", "Gone": gone + "OriginGame=false"})
    wheel.run("add-pc-system", "--apply")
    assert wheel.games() == ["Dead Space", "New"]
    assert sorted(wheel.own()) == ["Dead Space", "New"]


def test_the_wheels_settings_are_backed_up_before_they_change(wheel):
    wheel(["New/New.exe"], [])
    before = wheel.settings()
    wheel.run("add-pc-system", "--apply")
    assert wheel.settings() != before and "Rom_Extension=ini" in wheel.settings()
    saved, = wheel.dirs["backups"].rglob("Emulators.ini*")
    assert saved.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("settings", [
    "Application=shell:AppsFolder\\Example.Hades_0000!Game",
    "Application=Hades.exe\nWorkingFolder=..\\roms\\Wheel\\Hades",
])
def test_a_hand_made_program_that_works_is_not_rewritten(wheel, settings):
    wheel(["Hades/Hades.exe"], ["Hades"], {"Hades": settings})
    before = wheel.own()
    assert "1 current" in wheel.run("pc-rename", "--overwrite-pclauncher", "--apply")
    assert wheel.own() == before
