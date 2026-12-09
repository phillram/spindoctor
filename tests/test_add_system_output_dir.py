"""`add-system` / `add-pc-system --output-dir` write nothing in the live folders.

They used to stage only the games database and media there: the Main Menu
entry, the HyperSpin Settings\\<system>.ini, the default theme, and (with
add-pc-system) the PCLauncher INIs and RocketLauncher settings still went to
the live HyperSpin and RocketLauncher folders, and the dry run named those.

Staged, the HyperSpin files go under the folder laid out like HyperSpin
(Databases, Media, Settings) and RocketLauncher's under its RocketLauncher\\
subfolder, since both trees have a Settings\\<system>.ini.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
import spindoctor.matcher as matcher_mod
import spindoctor.pc_titles as pc_titles_mod
from spindoctor.cli import cli

LIVE_MENU = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<menu>\n'
    '  <game name="MAME" />\n'
    '  <game name="Old Wheel" enabled="False" />\n'
    '</menu>\n'
)
HAND_MADE_INI = "[Hades]\nApplication=D:\\Somewhere\\Hades.exe\nExitMethod=InGame\n"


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
    for d in (roms, hs / "Databases" / "Main Menu", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    (hs / "Databases" / "Main Menu" / "Main Menu.xml").write_text(LIVE_MENU, encoding="utf-8")
    pc_dir = roms / "PC Games"
    (pc_dir / "Cyberpunk 2077" / "bin").mkdir(parents=True)
    (pc_dir / "Cyberpunk 2077" / "bin" / "launcher.exe").touch()
    (pc_dir / "Hades.lnk").touch()

    config_mod.save_config(config_mod.Config(
        roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield {"roms": roms, "hs": hs, "rl": rl, "out": tmp_path / "staged"}
    config_mod.reset_override_cache()


def _snapshot(*roots):
    """Every file and folder under *roots*, with each file's bytes."""
    found = {}
    for root in roots:
        for p in sorted(root.rglob("*")):
            found[p] = p.read_bytes() if p.is_file() else None
    return found


def _pc(cabinet, *extra):
    return CliRunner().invoke(
        cli,
        ["add-pc-system", "PC Games", "--no-system-media", "--no-game-media",
         "--no-interactive", "--output-dir", str(cabinet["out"]), *extra],
        catch_exceptions=False,
    )


def test_add_pc_system_apply_writes_nothing_in_the_live_folders(cabinet):
    before = _snapshot(cabinet["hs"], cabinet["rl"], cabinet["roms"])
    result = _pc(cabinet, "--apply")
    assert result.exit_code == 0, result.output
    assert _snapshot(cabinet["hs"], cabinet["rl"], cabinet["roms"]) == before

    out = cabinet["out"]
    assert (out / "Databases" / "PC Games" / "PC Games.xml").exists()
    assert "hyperlaunch=true" in (out / "Settings" / "PC Games.ini").read_text(encoding="utf-8")
    assert (out / "Media" / "PC Games" / "Themes" / "default.zip").exists()
    staged_pcl = out / "RocketLauncher" / "Modules" / "PCLauncher" / "PC Games"
    assert "launcher.exe" in (staged_pcl / "Cyberpunk 2077.ini").read_text(encoding="utf-8")
    assert (staged_pcl / "Hades.ini").exists()
    # RocketLauncher's settings don't land on top of HyperSpin's.
    assert "Default_Emulator=PCLauncher" in (
        out / "RocketLauncher" / "Settings" / "PC Games.ini").read_text(encoding="utf-8")
    assert (out / "RocketLauncher" / "Settings" / "PC Games" / "Emulators.ini").exists()


def test_staged_rocketlauncher_settings_point_at_the_live_pclauncher_folder(cabinet):
    result = _pc(cabinet, "--apply")
    assert result.exit_code == 0, result.output
    live_pcl = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    for ini in (cabinet["out"] / "RocketLauncher" / "Settings" / "PC Games" / "Emulators.ini",
                cabinet["out"] / "RocketLauncher" / "Settings" / "PC Games.ini"):
        text = ini.read_text(encoding="utf-8")
        assert f"Rom_Path={live_pcl}" in text, text
        assert str(cabinet["out"]) not in text


def test_staged_main_menu_keeps_every_live_wheel(cabinet):
    result = _pc(cabinet, "--apply")
    assert result.exit_code == 0, result.output
    staged = (cabinet["out"] / "Databases" / "Main Menu" / "Main Menu.xml").read_text(encoding="utf-8")
    assert 'name="MAME"' in staged
    assert 'name="Old Wheel"' in staged and 'enabled="False"' in staged
    assert 'name="PC Games"' in staged
    live = (cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml").read_text(encoding="utf-8")
    assert live == LIVE_MENU


def test_files_the_live_folders_already_have_are_not_staged(cabinet):
    hs_ini = cabinet["hs"] / "Settings" / "PC Games.ini"
    hs_ini.parent.mkdir(parents=True)
    hs_ini.write_text("[exe info]\nhyperlaunch=true\n; mine\n", encoding="utf-8")
    theme = cabinet["hs"] / "Media" / "PC Games" / "Themes" / "default.zip"
    theme.parent.mkdir(parents=True)
    theme.write_bytes(b"my theme")
    live_pcl = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    live_pcl.mkdir(parents=True)
    (live_pcl / "Hades.ini").write_text(HAND_MADE_INI, encoding="utf-8")
    before = _snapshot(cabinet["hs"], cabinet["rl"])

    result = _pc(cabinet, "--apply")
    assert result.exit_code == 0, result.output
    assert _snapshot(cabinet["hs"], cabinet["rl"]) == before
    out = cabinet["out"]
    assert not (out / "Settings" / "PC Games.ini").exists()
    assert not (out / "Media" / "PC Games" / "Themes" / "default.zip").exists()
    staged_pcl = out / "RocketLauncher" / "Modules" / "PCLauncher" / "PC Games"
    # The hand-made live INI is kept: no fresh copy is staged to overwrite it.
    assert not (staged_pcl / "Hades.ini").exists()
    assert (staged_pcl / "Cyberpunk 2077.ini").exists()
    assert "kept 1 existing INI(s)" in result.output


def test_overwrite_pclauncher_stages_the_live_ones_too(cabinet):
    live_pcl = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    live_pcl.mkdir(parents=True)
    (live_pcl / "Hades.ini").write_text(HAND_MADE_INI, encoding="utf-8")
    result = _pc(cabinet, "--apply", "--overwrite-pclauncher")
    assert result.exit_code == 0, result.output
    staged_pcl = cabinet["out"] / "RocketLauncher" / "Modules" / "PCLauncher" / "PC Games"
    assert "Hades.lnk" in (staged_pcl / "Hades.ini").read_text(encoding="utf-8")
    assert (live_pcl / "Hades.ini").read_text(encoding="utf-8") == HAND_MADE_INI


def test_live_inis_for_games_no_longer_found_are_named_not_deleted(cabinet):
    live_pcl = cabinet["rl"] / "Modules" / "PCLauncher" / "PC Games"
    live_pcl.mkdir(parents=True)
    (live_pcl / "Gone Game.ini").write_text("[Gone Game]\n", encoding="utf-8")
    for extra in ((), ("--apply",)):
        result = _pc(cabinet, *extra)
        assert result.exit_code == 0, result.output
        assert "Gone Game.ini" in result.output
        assert "staging leaves them there" in result.output
        assert (live_pcl / "Gone Game.ini").exists()


def test_dry_run_names_the_staged_paths(cabinet):
    result = _pc(cabinet)
    assert result.exit_code == 0, result.output
    out, hs, rl = cabinet["out"], cabinet["hs"], cabinet["rl"]
    text = result.output
    assert f"to {out / 'Databases' / 'Main Menu' / 'Main Menu.xml'}" in text
    assert f"would write HyperSpin settings: {out / 'Settings' / 'PC Games.ini'}" in text
    assert f"would write default theme: {out / 'Media' / 'PC Games' / 'Themes' / 'default.zip'}" in text
    assert f"under {out / 'RocketLauncher' / 'Modules' / 'PCLauncher' / 'PC Games'}" in text
    assert f"would write {out / 'RocketLauncher' / 'Settings' / 'PC Games' / 'Emulators.ini'}" in text
    assert f"would write {out / 'RocketLauncher' / 'Settings' / 'PC Games.ini'}" in text
    would_lines = [line for line in text.splitlines() if "would" in line]
    for live in (str(hs), str(rl)):
        assert not [line for line in would_lines if live in line], text
    # Still a dry run: nothing written anywhere.
    assert not out.exists()


def test_add_system_does_not_create_the_rom_folder_while_staging(cabinet):
    before = _snapshot(cabinet["hs"], cabinet["rl"], cabinet["roms"])
    result = CliRunner().invoke(
        cli,
        ["add-system", "Sega Dreamcast", "--no-system-media", "--no-game-media",
         "--output-dir", str(cabinet["out"]), "--apply"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert _snapshot(cabinet["hs"], cabinet["rl"], cabinet["roms"]) == before
    assert "not created while staging" in result.output
    assert (cabinet["out"] / "Databases" / "Sega Dreamcast").is_dir()
    assert (cabinet["out"] / "Settings" / "Sega Dreamcast.ini").exists()
    assert 'name="Sega Dreamcast"' in (
        cabinet["out"] / "Databases" / "Main Menu" / "Main Menu.xml").read_text(encoding="utf-8")


def test_without_output_dir_the_live_folders_are_still_written(cabinet):
    result = CliRunner().invoke(
        cli,
        ["add-pc-system", "PC Games", "--no-system-media", "--no-game-media",
         "--no-interactive", "--apply"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    hs, rl = cabinet["hs"], cabinet["rl"]
    assert 'name="PC Games"' in (hs / "Databases" / "Main Menu" / "Main Menu.xml").read_text(encoding="utf-8")
    assert (hs / "Settings" / "PC Games.ini").exists()
    assert (rl / "Modules" / "PCLauncher" / "PC Games" / "Hades.ini").exists()
    assert f"Rom_Path={rl / 'Modules' / 'PCLauncher' / 'PC Games'}" in (
        rl / "Settings" / "PC Games" / "Emulators.ini").read_text(encoding="utf-8")
