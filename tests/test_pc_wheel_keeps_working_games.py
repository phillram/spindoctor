"""``add-pc-system`` and ``pc-rename`` leave the games alone that already start.

Both find games by their folders, and took every other game for an uninstalled one.
On a real cabinet, a scan for new games would have removed the 725 mods of a Doom
wheel (all started by one source port) with their INIs, and written INIs over the
hand-made settings of a Taito Type X wheel.
"""
from __future__ import annotations

import re
import shlex

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor.cli import cli
from spindoctor.pc_setup import PcSetup, scan_wheel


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

    def run(command, *extra, code=0):
        args = [command, system, "--no-interactive", *extra]
        if command == "add-pc-system":
            args += ["--no-menu", "--no-system-media", "--no-game-media"]
        return invoke(args, code)

    def invoke(args, code):
        config_mod.reset_override_cache()
        result = CliRunner().invoke(cli, args, catch_exceptions=False)
        assert result.exit_code == code, result.output
        return " ".join(result.output.split())

    build.fix = lambda game, *extra, code=0: invoke(["pc-fix-exe", system, game, *extra], code)
    build.run, build.invoke, build.dirs, build.system = run, invoke, dirs, system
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

    preview = wheel.run("add-pc-system", "--remove-missing")
    assert "would add: New Game" in preview and "would add: Mods" not in preview
    assert "would remove (stale): Uninstalled" in preview and preview.count("would remove") == 1
    assert "would delete 1 stale INI(s)" in preview

    wheel.run("add-pc-system", "--remove-missing", "--apply")
    assert wheel.games() == ["Eviternity", "New Game", "Sigil", "Steam Game"]
    assert sorted(wheel.own()) == ["Eviternity", "New Game", "Sigil", "Steam Game"]
    assert "Parameters=-file" in wheel.own()["Sigil"]
    saved, = wheel.dirs["backups"].rglob("Uninstalled.ini*")   # the deleted INI is kept as a backup
    assert "Application=" in saved.read_text(encoding="utf-8")


def test_a_scan_removes_no_game_unless_asked(wheel):
    """A scan for new games also took every game off the wheel whose program was gone."""
    gone = f"Application={wheel.dirs['roms'] / wheel.system / 'Gone' / 'game.exe'}\nParameters=-full"
    wheel(["New/New.exe"], ["Gone"], {"Gone": gone, "Leftover": gone})
    before = wheel.own()
    for extra in ((), ("--apply",)):
        said = wheel.run("add-pc-system", *extra)
        assert "1 game(s) on the wheel have no program any more. They stay" in said and "· Gone" in said
        assert "remove (stale)" not in said and "delete" not in said
    assert wheel.games() == ["Gone", "New"]
    assert {name: wheel.own()[name] for name in before} == before


@pytest.mark.parametrize("command", ["add-pc-system", "pc-rename"])
def test_overwrite_changes_only_the_program_after_a_backup(wheel, command):
    game = wheel.dirs["roms"] / wheel.system
    settings = ("; mine\nParameters=-full\nApplication={0}\nWorkingFolder={1}\n"
                "ExitMethod=Send Alt+F4\nFadeTitle=Moved ahk_class X\n")
    old = settings.format(game / "Old" / "moved.exe", game / "Old")
    others = {"Steam Game": "SteamID=1234", "Store Game": "Application=steam://rungameid/220\nFadeTitle=x"}
    wheel(["Moved/moved.exe", "Steam Game/uninstall helper.exe", "Store Game/helper.exe"], ["Moved", *others],
          {"Moved": old, **others})
    before = wheel.own()

    preview = wheel.run(command, "--overwrite-pclauncher")
    assert "only Application and WorkingFolder change, after a backup" in preview
    assert "".join(f"Moved: {game / 'Old' / 'moved.exe'} → {game / 'Moved' / 'moved.exe'}".split()) in (
        "".join(preview.split()))
    assert wheel.own() == before

    wheel.run(command, "--overwrite-pclauncher", "--apply")
    assert wheel.own() == {
        "Moved": "[Moved]\n" + settings.format(game / "Moved" / "moved.exe", game / "Moved") + "\n",
        **{name: before[name] for name in others}}   # a program set there could start instead of Steam
    saved, = wheel.dirs["backups"].rglob("Moved.ini*")
    assert saved.read_text(encoding="utf-8") == before["Moved"]


@pytest.mark.parametrize("command", ["add-pc-system", "pc-rename"])
def test_an_ini_that_cannot_be_written_does_not_stop_the_others(wheel, command, monkeypatch):
    from spindoctor import rocketlauncher

    game = wheel.dirs["roms"] / wheel.system
    wheel(["A/a.exe", "B/b.exe"], ["A", "B"],
          {name: f"Application={game / 'Old' / 'x.exe'}" for name in "AB"})
    write = rocketlauncher.atomic_write_bytes

    def locked(path, data, *args, **kwargs):
        if path.name == "A.ini":
            raise PermissionError(13, "Permission denied")
        return write(path, data, *args, **kwargs)

    monkeypatch.setattr(rocketlauncher, "atomic_write_bytes", locked)
    said = wheel.run(command, "--overwrite-pclauncher", "--apply", code=1)
    assert "could not write" in said and "A.ini: Permission denied" in said
    assert "b.exe" in wheel.own()["B"]


@pytest.mark.parametrize("own, added", [
    ("Parameters=-full", "Application={exe}\nWorkingFolder={folder}\n"), ("SteamID=", "Application={exe}\nWorkingFolder={folder}\n")])
def test_apply_fix_adds_a_missing_program_after_a_backup(wheel, own, added):
    exe = wheel.dirs["roms"] / wheel.system / "Hades" / "Hades.exe"
    wheel(["Hades/Hades.exe"], ["Hades"], {"Hades": own})
    before = wheel.own()["Hades"]

    assert "has no program in" in wheel.fix("Hades")
    assert wheel.own()["Hades"] == before
    wheel.fix("Hades", "--apply")
    assert wheel.own()["Hades"] == f"[Hades]\n{own}\n" + added.format(exe=exe, folder=exe.parent)
    saved, = wheel.dirs["backups"].rglob("Hades.ini*")
    assert saved.read_text(encoding="utf-8") == before


def test_apply_fix_refuses_a_program_that_is_not_there(wheel):
    wheel(["Hades/Hades.exe"], ["Hades"], {"Hades": "Application=old.exe"})
    before = wheel.own()
    missing = str(wheel.dirs["roms"] / wheel.system / "Hades" / "Hade.exe")
    for extra in ((), ("--apply",)):
        assert "There is no such program" in wheel.fix("Hades", "--exe", missing, *extra, code=1)
    assert wheel.own() == before


def test_apply_fix_is_only_for_games_pclauncher_starts(wheel):
    """It wrote a PCLauncher INI for a MAME game, which never reads one."""
    port = str(wheel.dirs["port"] / "doom.exe")
    wheel(["pacman.zip"], ["pacman", "Doom"])
    settings = wheel.dirs["rl"] / "Settings" / wheel.system
    (settings / "Emulators.ini").write_text("[ROMS]\nDefault_Emulator=MAME\nRom_Path=X\n", encoding="utf-8")
    assert "RocketLauncher starts pacman with MAME" in wheel.fix("pacman", "--exe", port, "--apply", code=1)
    assert wheel.own() == {}
    (settings / "Games.ini").write_text("[Doom]\nEmulator=PCLauncher\n", encoding="utf-8")
    wheel.fix("Doom", "--exe", port, "--apply")     # the one game PCLauncher does start
    assert port in wheel.own()["Doom"]


def test_apply_fix_finds_the_programs_of_a_game_installed_elsewhere(wheel):
    port = wheel.dirs["port"]
    (port / "config.exe").touch()
    wheel([], ["Doom"], {"Doom": f"Application={port / 'config.exe'}\nWorkingFolder={port}"})
    wheel.fix("Doom", "--apply")
    assert f"Application={port / 'doom.exe'}" in wheel.own()["Doom"]


def test_an_ignored_game_is_not_put_back_by_a_scan(wheel):
    wheel(["Removed/Removed.exe", "New/New.exe"], ["Removed"])
    assert "puts it back on the wheel" in wheel.invoke(
        ["game", "remove", "--system", wheel.system, "Removed", "--apply"], 0)
    wheel.invoke(["ignore", "add", "--system", wheel.system, "Removed"], 0)
    assert "Removed: on the ignore list" in wheel.run("add-pc-system", "--apply")
    assert wheel.games() == ["New"] and list(wheel.own()) == ["New"]


def test_removing_several_games_is_one_save_or_none(wheel):
    gone = f"Application={wheel.dirs['roms'] / 'x.exe'}"
    wheel(["One/One.exe"], ["One", "Two", "Three", "Four"], {name: gone for name in ("One", "Two", "Four")})
    remove = ["game", "remove", "--system", wheel.system, "--remove-pclauncher"]
    said = wheel.invoke([*remove, "One", "Tow", "--apply"], 1)
    assert "Game not found: Tow" in said and "Nothing was removed" in said
    said = wheel.invoke([*remove, "One", "Two", "Three"], 0)
    assert all(name in said for name in ("#1 One", "#2 Two", "#3 Three"))
    assert said.count("would delete, after a backup") == 2
    assert wheel.games() == ["Four", "One", "Three", "Two"] and sorted(wheel.own()) == ["Four", "One", "Two"]

    said = wheel.invoke([*remove, "One", "Two", "Three", "--apply"], 0)
    assert wheel.games() == ["Four"] and sorted(wheel.own()) == ["Four"]
    assert said.count("Saved:") == 1 and len(list(wheel.dirs["backups"].rglob("*.ini*"))) == 2
    # What it tells you to run works, for all of them at once.
    command = re.search(r'spindoctor (ignore add --system "Wheel" .*?)  ?\(GUI', said).group(1)
    wheel.invoke(shlex.split(command), 0)
    assert [n for n in ("One", "Two", "Three", "Four") if config_mod.load_config().is_ignored(n, wheel.system)] == [
        "One", "Two", "Three"]


def test_the_scan_the_window_shows_is_the_one_the_command_makes(wheel):
    """Games names what is new and what is gone, and asks before the gone ones go."""
    wheel(["New/New.exe", "Left Out/Left Out.exe", "Here/Here.exe"], ["Here", "Gone", "Steam Game"],
          {"Gone": "Application=" + str(wheel.dirs["roms"] / "nope.exe"), "Steam Game": "SteamID=1234"})
    wheel.invoke(["ignore", "add", "--system", wheel.system, "Left Out"], 0)
    scan = scan_wheel(wheel.system, config_mod.load_config())
    assert (scan.new, scan.gone, scan.kept, scan.ignored) == (["New"], ["Gone"], {"Steam Game"}, ["Left Out"])
    said = wheel.run("add-pc-system", "--remove-missing")
    assert re.findall(r"would (add|remove \(stale\)): (\w+)", said) == [("add", "New"), ("remove (stale)", "Gone")]
    wheel.run("add-pc-system", "--remove-missing", "--apply")
    scan = scan_wheel(wheel.system, config_mod.load_config())
    assert (scan.new, scan.gone) == ([], [])

    # Its drive isn't connected: that says nothing about the games.
    (wheel.dirs["roms"] / wheel.system).rename(wheel.dirs["roms"] / "elsewhere")
    assert scan_wheel(wheel.system, config_mod.load_config()).gone == []


def test_a_pc_wheel_set_up_without_spindoctor_is_scanned_like_the_command_does(wheel):
    """Its file types aren't saved before the first scan."""
    wheel(["New/New.exe"], ["Steam Game"], {"Steam Game": "SteamID=1234"})
    cfg = config_mod.load_config()
    cfg.system_overrides = {}
    config_mod.save_config(cfg)
    config_mod.reset_override_cache()
    assert scan_wheel(wheel.system, config_mod.load_config()).new == ["New"]


@pytest.mark.parametrize("default, games_ini, starts", [
    ("PCLauncher", "", True), ("RetroArch", "", False),
    ("RetroArch", "[Port]\nEmulator=PCLauncher\n", True), ("RetroArch", "[Port]\nEmulator=Nestopia\n", False)])
def test_a_wheel_starts_pc_games_when_any_game_on_it_does(wheel, default, games_ini, starts):
    wheel([], ["Port"])
    settings = wheel.dirs["rl"] / "Settings" / wheel.system
    (settings / "Emulators.ini").write_text(f"[ROMS]\nDefault_Emulator={default}\n", encoding="utf-8")
    (settings / "Games.ini").write_text(games_ini, encoding="utf-8")
    assert PcSetup(wheel.system, config_mod.load_config()).starts_programs() is starts


def test_apply_fix_on_the_folder_of_a_renamed_game_fixes_that_game(wheel):
    folder = wheel.dirs["roms"] / wheel.system / "Space Garden"
    wheel(["Space Garden/garden.exe", "Space Garden/config.exe"], ["Moon Garden"],
          {"Moon Garden": f"Application={folder / 'config.exe'}"})
    wheel.fix("Space Garden", "--exe", str(folder / "garden.exe"), "--apply")
    assert list(wheel.own()) == ["Moon Garden"] and "garden.exe" in wheel.own()["Moon Garden"]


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
    wheel.run("add-pc-system", "--remove-missing", "--apply")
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
