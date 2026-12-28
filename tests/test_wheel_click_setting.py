"""SpinDoctor's own wheels turn HyperSpin's wheel click on.

The bundled ``Wheel Click.mp3`` was installed, but the settings INI SpinDoctor
wrote had no ``[sounds] wheel_click``, which every wheel HyperHQ makes has.
"""
from __future__ import annotations

import configparser

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.favorites import FavoriteStore, add, rebuild
from spindoctor.medialink import LinkMode
from spindoctor.rocketlauncher import (
    add_missing_wheel_click,
    lacks_wheel_click,
    write_hyperspin_system_ini,
)

# What an older SpinDoctor wrote, after HyperSpin added its [navigation] keys.
OLD_INI = (
    b"[exe info]\r\nhyperlaunch=true\r\n\r\n[filters]\r\nparents_only=false\r\n"
    b"[navigation]\r\nlast_game=area51\r\nstart_on_favorites=false\r\n"
)
SOUNDS = b"\r\n[sounds]\r\ngame_sounds=false\r\nwheel_click=true\r\n"


def _ini(hs, system, data=None):
    path = hs / "Settings" / f"{system}.ini"
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is not None:
        path.write_bytes(data)
    return path


def test_new_ini_turns_the_click_on(tmp_path):
    path = write_hyperspin_system_ini("Most Played", tmp_path)
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    assert parser["sounds"]["wheel_click"] == "true"
    assert parser["sounds"]["game_sounds"] == "false"
    assert not lacks_wheel_click("Most Played", tmp_path)


@pytest.mark.parametrize("system", ["Favorites", "Recently Played", "Most Played", "Recompiled"])
def test_old_ini_gets_the_click_and_keeps_the_rest(tmp_path, system):
    path = _ini(tmp_path, system, OLD_INI)
    assert add_missing_wheel_click(system, tmp_path) == path
    assert path.read_bytes() == OLD_INI + SOUNDS
    assert add_missing_wheel_click(system, tmp_path) is None
    assert path.read_bytes() == OLD_INI + SOUNDS


@pytest.mark.parametrize("sounds", [
    b"[sounds]\r\nwheel_click=false\r\n",
    b"[Sounds]\r\ngame_sounds=true\r\nWheel_Click = false\r\n",
    b"[sounds]\r\nwheel_click=true\r\n",
])
def test_a_value_the_user_set_stays(tmp_path, sounds):
    path = _ini(tmp_path, "Favorites", OLD_INI + sounds)
    assert add_missing_wheel_click("Favorites", tmp_path) is None
    assert path.read_bytes() == OLD_INI + sounds


def test_existing_sounds_section_is_reused(tmp_path):
    path = _ini(tmp_path, "Favorites", b"[sounds]\ngame_sounds=true\n\n[wheel]\nwheel_click=x")
    add_missing_wheel_click("Favorites", tmp_path)
    assert path.read_bytes() == (
        b"[sounds]\nwheel_click=true\ngame_sounds=true\n\n[wheel]\nwheel_click=x\n")


def test_other_wheels_and_missing_files_are_left_alone(tmp_path):
    path = _ini(tmp_path, "MAME", OLD_INI)
    assert add_missing_wheel_click("MAME", tmp_path) is None
    assert path.read_bytes() == OLD_INI
    assert add_missing_wheel_click("Favorites", tmp_path) is None
    assert not _ini(tmp_path, "Favorites").exists()


@pytest.fixture
def cabinet(config_home, tmp_path):
    hs, roms, rl = tmp_path / "hs", tmp_path / "roms", tmp_path / "rl"
    for folder in (roms / "SNES", hs / "Databases" / "SNES", hs / "Databases" / "Main Menu", rl):
        folder.mkdir(parents=True)
    (hs / "Databases" / "SNES" / "SNES.xml").write_text(
        '<menu><game name="Tetris"><description>Tetris</description></game></menu>',
        encoding="utf-8")
    (hs / "Databases" / "Main Menu" / "Main Menu.xml").write_text(
        '<menu><game name="SNES"/></menu>', encoding="utf-8")
    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    save_config(cfg)
    return cfg, hs


def _rebuild(cfg, **kwargs):
    store = FavoriteStore()
    add(store, "SNES", "Tetris")
    return rebuild(store, cfg, media_mode=LinkMode.COPY, **kwargs)


def test_rebuild_repairs_an_old_ini(cabinet):
    cfg, hs = cabinet
    path = _ini(hs, "Favorites", OLD_INI)
    _rebuild(cfg)
    assert path.read_bytes() == OLD_INI + SOUNDS


def test_rebuild_keeps_a_silent_wheel_silent(cabinet):
    cfg, hs = cabinet
    path = _ini(hs, "Favorites", OLD_INI + b"[sounds]\r\nwheel_click=false\r\n")
    _rebuild(cfg)
    assert path.read_bytes() == OLD_INI + b"[sounds]\r\nwheel_click=false\r\n"


def test_rebuild_goes_on_when_the_ini_cannot_be_written(cabinet, monkeypatch):
    cfg, hs = cabinet
    _ini(hs, "Favorites", OLD_INI)

    def refuse(*_args):
        raise PermissionError("in use")

    monkeypatch.setattr("spindoctor.favorites.add_missing_wheel_click", refuse)
    summary = _rebuild(cfg)
    assert any("wheel click setting: in use" in e for e in summary.media_errors)
    assert summary.bundled_assets


def test_mainmenu_add_repairs_recompiled_only_with_apply(cabinet):
    _cfg, hs = cabinet
    path = _ini(hs, "Recompiled", OLD_INI)
    preview = CliRunner().invoke(cli, ["mainmenu", "add", "Recompiled"], catch_exceptions=False)
    assert "would turn on" in preview.output
    assert path.read_bytes() == OLD_INI
    CliRunner().invoke(cli, ["mainmenu", "add", "Recompiled", "--apply"], catch_exceptions=False)
    assert path.read_bytes() == OLD_INI + SOUNDS
