"""`add-pc-system --verbose` runs every step.

It used to pass --verbose on to add-system, which has no such option, so the
run stopped at "No such option '--verbose'" (exit 2) right after step 0, and
with --apply the PC overrides were already saved by then.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
import spindoctor.matcher as matcher_mod
import spindoctor.pc_titles as pc_titles_mod
from spindoctor.cli import cli


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    monkeypatch.setattr(pc_titles_mod, "CACHE_DIR", home / ".spindoctor" / "pc_titles_cache")
    monkeypatch.setattr(matcher_mod, "CACHE_DIR", home / ".spindoctor" / "match_cache")
    monkeypatch.setattr(matcher_mod, "MEDIA_CACHE_DIR", home / ".spindoctor" / "media_pick_cache")
    config_mod.reset_override_cache()

    roms = tmp_path / "roms"
    hs = tmp_path / "hyperspin"
    rl = tmp_path / "rocketlauncher"
    for d in (roms, hs / "Databases", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    pc_dir = roms / "PC Games"
    (pc_dir / "Cyberpunk 2077" / "bin").mkdir(parents=True)
    (pc_dir / "Cyberpunk 2077" / "bin" / "launcher.exe").touch()
    (pc_dir / "Hades.lnk").touch()

    config_mod.save_config(config_mod.Config(
        roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield {"roms": roms, "hs": hs, "rl": rl}
    config_mod.reset_override_cache()


def _run(*extra):
    return CliRunner().invoke(
        cli, ["add-pc-system", "PC Games", "--no-system-media", "--no-game-media", *extra],
        catch_exceptions=False,
    )


def test_dry_run_with_verbose_runs_every_step(cabinet):
    result = _run("--no-interactive", "--verbose")
    assert result.exit_code == 0, result.output
    assert "No such option" not in result.output
    # add-system ran (without --verbose) and so did the steps after it.
    assert "add-system: PC Games" in result.output
    assert "1. Scaffold folders" in result.output
    assert "4. Title review" in result.output
    assert "6. PCLauncher per-game INIs" in result.output
    assert "7. RocketLauncher system settings" in result.output
    # --verbose's own per-game lines: new / existing and the program.
    assert "Cyberpunk 2077" in result.output
    assert "launcher.exe" in result.output
    # Still a dry run: nothing written.
    assert not (cabinet["hs"] / "Databases" / "PC Games" / "PC Games.xml").exists()
    assert not (cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games").exists()


@pytest.mark.parametrize("apply", [[], ["--apply"]])
@pytest.mark.parametrize("command", ["add-system", "add-pc-system"])
@pytest.mark.parametrize("name,why", [("Bad:Name?", ": ?"), ("Trailing.", "folder name"), ("NUL", "folder name")])
def test_a_name_windows_cannot_use_is_refused_before_anything_is_written(cabinet, command, name, why, apply):
    """The dry run accepted "Bad:Name?" and --apply then ended in a traceback."""
    config = config_mod.CONFIG_FILE.read_bytes()

    result = CliRunner().invoke(cli, [command, name, *apply])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "can't be used as a system name" in result.output and why in result.output
    assert config_mod.CONFIG_FILE.read_bytes() == config
    assert [p.name for p in cabinet["roms"].iterdir()] == ["PC Games"]


def test_verbose_is_not_passed_on_to_add_system(cabinet):
    result = _run("--no-interactive", "--verbose")
    assert result.exit_code == 0, result.output
    running = [line for line in result.output.splitlines()
               if line.startswith("running: spindoctor add-system")]
    assert len(running) == 1, result.output
    assert "--verbose" not in running[0]


def test_apply_with_verbose_writes_the_wheel(cabinet):
    result = _run("--no-interactive", "--verbose", "--apply")
    assert result.exit_code == 0, result.output
    assert "No such option" not in result.output

    body = (cabinet["hs"] / "Databases" / "PC Games" / "PC Games.xml").read_text(encoding="utf-8")
    assert 'name="Cyberpunk 2077"' in body
    assert 'name="Hades"' in body
    pcl_dir = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    assert (pcl_dir / "Cyberpunk 2077.ini").exists()
    assert (pcl_dir / "Hades.ini").exists()
    assert (cabinet["rl"] / "Settings" / "PC Games" / "Emulators.ini").exists()
    # The Main Menu step of add-system ran too.
    menu = cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml"
    assert 'name="PC Games"' in menu.read_text(encoding="utf-8")
    # --verbose lists each stub added and each INI written.
    assert "→ Cyberpunk 2077" in result.output
    assert "Cyberpunk 2077.ini" in result.output


def test_add_system_still_refuses_verbose(cabinet):
    """add-system itself has no --verbose; the fix is not to send it one."""
    result = CliRunner().invoke(cli, ["add-system", "PC Games", "--verbose"])
    assert result.exit_code == 2
    assert "No such option" in result.output


def _set_default_emulator(cabinet, system, emulator):
    ini = cabinet["rl"] / "Settings" / system / "Emulators.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text(f"[ROMS]\nDefault_Emulator={emulator}\n", encoding="utf-8")


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_a_rom_system_is_not_turned_into_a_pc_system(cabinet, apply):
    """Scan and add new games on Atari 7800 saved .exe and PCLauncher as its settings."""
    _set_default_emulator(cabinet, "Atari 7800", "RetroArch")
    (cabinet["roms"] / "Atari 7800").mkdir()

    result = CliRunner().invoke(cli, ["add-pc-system", "Atari 7800", "--no-interactive", *apply])

    assert result.exit_code == 1
    assert "Atari 7800 isn't a PC system" in result.output and "RetroArch" in result.output
    assert "Atari 7800" not in config_mod.load_config().system_overrides
    assert not (cabinet["hs"] / "Databases" / "Atari 7800").exists()


def test_an_existing_pc_system_can_still_be_scanned(cabinet):
    _set_default_emulator(cabinet, "PC Games", "PCLauncher")
    result = _run("--no-interactive")
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("system, files, override", [
    ("Sega Saturn", ["Nights.cue"], {}),
    ("Sega Saturn", ["Nights/Nights.cue", "Tools/patcher.exe"], {}),
    ("Puzzle Cartridges", ["Blocks.zip"], {}),
    ("Puzzle Cartridges", ["Blocks.zip", "Hex.zip", "Hex/hex.exe"], {}),
    ("Puzzle Cartridges", [], {"emulator": "RetroArch"}),
    ("Puzzle Cartridges", [], {"rom_extensions": [".sfc"]}),
])
def test_a_rom_system_rocketlauncher_does_not_know_stays_one(cabinet, system, files, override):
    for name in files:
        path = cabinet["roms"] / system / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    database = cabinet["hs"] / "Databases" / system / f"{system}.xml"
    database.parent.mkdir()
    database.write_text('<menu><game name="Blocks"/><game name="Hex"/></menu>', encoding="utf-8")
    cfg = config_mod.load_config()
    cfg.system_overrides = {system: override} if override else {}
    config_mod.save_config(cfg)

    result = CliRunner().invoke(cli, ["add-pc-system", system, "--no-interactive", "--apply"])

    assert result.exit_code == 1
    assert f"{system} isn't a PC system" in result.output
    assert config_mod.load_config().system_overrides == cfg.system_overrides
    assert database.read_text(encoding="utf-8").count("<game") == 2


@pytest.mark.parametrize("files, launcher", [
    (["roms/Hades.zip", "roms/Hades/Hades.exe"], ""),
    (["roms/Celeste/Celeste.zip", "roms/Celeste/bin/game.exe", "roms/Doom.iso", "roms/Doom.lnk"], ""),
    # PCLauncher starts its games already.
    (["roms/Celeste.zip", "roms/Tools/tool.exe"], "Indie Games/Celeste.ini"),
    (["roms/Celeste.zip"], "Indie Games.ini"),
])
def test_archives_beside_installed_games_do_not_make_a_rom_system(cabinet, files, launcher):
    database = cabinet["hs"] / "Databases" / "Indie Games" / "Indie Games.xml"
    database.parent.mkdir()
    database.write_text('<menu><game name="Celeste"/><game name="Doom"/></menu>', encoding="utf-8")
    for name in [*files, *([launcher] if launcher else [])]:
        path = (cabinet["roms"] / "Indie Games" / name[5:] if name.startswith("roms/")
                else cabinet["rl"] / "Modules" / "PCLauncher" / name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    args = ["add-pc-system", "Indie Games", "--no-interactive", "--no-system-media", "--no-game-media"]
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
