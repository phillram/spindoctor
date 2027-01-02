"""Staging database edits must not mutate live launcher/settings files."""
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import save_config
from spindoctor.database import HyperspinDatabase
from tests.helpers import build_nes_library, write_bytes


@pytest.mark.parametrize("apply_changes", [False, True])
def test_staged_game_removal_preserves_live_launcher(tmp_path, config_home, apply_changes):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    save_config(cfg)
    ini = write_bytes(Path(cfg.rocketlauncher_dir) / "Modules" / "PCLauncher" / "nes" / "mario.ini")
    live_db = cfg.databases_dir / "nes" / "nes.xml"
    original = live_db.read_bytes()
    stage = tmp_path / "stage"
    args = ["game", "remove", "--system", "nes", "mario", "--remove-pclauncher",
            "--output-dir", str(stage)]
    if apply_changes:
        args.append("--apply")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    assert ini.read_bytes() == b"original"
    assert live_db.read_bytes() == original
    staged_db = stage / "Databases" / "nes" / "nes.xml"
    assert staged_db.exists() == apply_changes
    if apply_changes:
        assert "mario" not in HyperspinDatabase("nes", staged_db).games()


def test_live_game_removal_still_removes_requested_launcher(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    save_config(cfg)
    ini = write_bytes(Path(cfg.rocketlauncher_dir) / "Modules" / "PCLauncher" / "nes" / "mario.ini")

    result = CliRunner().invoke(
        cli, ["game", "remove", "--system", "nes", "mario", "--remove-pclauncher", "--apply"],
    )

    assert result.exit_code == 0, result.output
    assert not ini.exists()
    assert [p.read_bytes() for p in ini.parent.glob("mario*.bak")] == [b"original"]
    assert "mario" not in HyperspinDatabase("nes", cfg.databases_dir / "nes" / "nes.xml").games()


def test_staged_mainmenu_add_preserves_live_settings_and_media(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    save_config(cfg)
    live_menu = write_bytes(
        cfg.databases_dir / "Main Menu" / "Main Menu.xml",
        b'<menu><game name="nes" /></menu>',
    )
    existing = write_bytes(Path(cfg.rocketlauncher_dir) / "Settings" / "Favorites.ini")
    stage = tmp_path / "stage"
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    result = CliRunner().invoke(
        cli, ["mainmenu", "add", "Favorites", "--output-dir", str(stage), "--apply"],
    )

    assert result.exit_code == 0, result.output
    assert existing.read_bytes() == b"original"
    after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*")
             if p.is_file() and stage not in p.parents}
    assert after == before
    staged_menu = stage / "Databases" / "Main Menu" / "Main Menu.xml"
    assert "Favorites" in HyperspinDatabase("Main Menu", staged_menu).games()
    assert live_menu.read_bytes() == b'<menu><game name="nes" /></menu>'


def test_verbose_pc_setup_does_not_forward_unknown_option(tmp_path, config_home):
    build_nes_library(tmp_path)

    result = CliRunner().invoke(
        cli, ["add-pc-system", "PC Games", "--verbose", "--no-menu",
              "--no-system-media", "--no-game-media", "--no-db"],
    )

    assert result.exit_code == 0, result.output
    assert "No such option" not in result.output


@pytest.mark.parametrize("command", ["add-system", "add-pc-system"])
def test_setup_propagates_media_step_failure(tmp_path, config_home, monkeypatch, command):
    cfg = build_nes_library(tmp_path)
    system = "nes"
    if command == "add-pc-system":
        system = "PC Games"
        write_bytes(Path(cfg.roms_dir) / system / "mario.exe")

    def fail(**_kwargs):
        raise SystemExit(7)

    monkeypatch.setattr(cli.commands["fetch-media"], "callback", fail)
    args = [command, system, "--no-menu", "--no-system-media"]
    if command == "add-pc-system":
        args += ["--no-pclauncher", "--no-rename"]

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 7, result.output


def test_pc_setup_stops_when_initial_setup_fails(tmp_path, config_home, monkeypatch):
    build_nes_library(tmp_path)

    def fail(**_kwargs):
        raise SystemExit(7)

    monkeypatch.setattr(cli.commands["add-system"], "callback", fail)
    result = CliRunner().invoke(cli, ["add-pc-system", "PC Games", "--no-db"])

    assert result.exit_code == 7, result.output


def test_mainmenu_add_fills_in_only_the_missing_artwork(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    save_config(cfg)
    write_bytes(cfg.databases_dir / "Main Menu" / "Main Menu.xml", b'<menu><game name="nes" /></menu>')
    media = Path(cfg.hyperspin_dir) / "Media" / "Main Menu"
    own = [write_bytes(media / name) for name in (
        "Images/Wheel/Favorites.png", "Sound/Favorites.mp3", "Video/Favorites.flv", "Themes/Favorites.zip")]
    background = media / "Images" / "Backgrounds" / "Favorites.png"

    preview = CliRunner().invoke(cli, ["mainmenu", "add", "Favorites"], env={"COLUMNS": "400"})
    assert f"would install → {background}" in preview.output
    for path in own:
        assert f"skipped (already exists) → {path}" in preview.output
    assert not background.exists()

    result = CliRunner().invoke(cli, ["mainmenu", "add", "Favorites", "--apply"])
    assert result.exit_code == 0, result.output
    assert background.is_file()
    assert {path.read_bytes() for path in own} == {b"original"}
    assert not (media / "Video" / "Favorites.mp4").exists()
