"""``generate-config`` and the Main Menu: one system never costs the other wheels their place."""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.rocketlauncher import _read_main_menu_entries

MENU = [("SNES", {}), ("Atari 7800", {"enabled": "False"}), ("Favorites", {}), ("NES", {})]


@pytest.fixture
def cabinet(isolated_config, tmp_path):
    databases = tmp_path / "hs" / "Databases"
    for name, _attrs in MENU:
        (databases / name).mkdir(parents=True)
    menu = databases / "Main Menu" / "Main Menu.xml"
    menu.parent.mkdir()
    rows = "".join('<game name="{}"{}/>'.format(n, "".join(f' {k}="{v}"' for k, v in a.items())) for n, a in MENU)
    menu.write_text(f"<menu>{rows}</menu>", encoding="utf-8")
    (tmp_path / "roms").mkdir()
    save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs"),
                       backup_dir=str(tmp_path / "backups")))
    return databases


def _run(*args):
    result = CliRunner().invoke(cli, ["generate-config", "--no-rl", "--no-global-emulators", *args],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def _menu(databases):
    return _read_main_menu_entries(databases / "Main Menu" / "Main Menu.xml")


def test_one_listed_system_leaves_the_menu_alone(cabinet):
    before = (cabinet / "Main Menu" / "Main Menu.xml").read_bytes()
    assert "No change" in _run("--system", "NES")
    assert "No change" in _run("--system", "NES", "--apply")
    assert (cabinet / "Main Menu" / "Main Menu.xml").read_bytes() == before


def test_one_new_system_is_added_to_the_others(cabinet):
    (cabinet / "Sega Genesis").mkdir()
    assert "New on the menu: Sega Genesis" in _run("--system", "Sega Genesis")
    assert _menu(cabinet) == MENU
    assert "New on the menu: Sega Genesis" in _run("--system", "Sega Genesis", "--apply")
    assert _menu(cabinet) == [*MENU, ("Sega Genesis", {})]


def test_all_systems_name_what_is_added_and_what_goes(cabinet):
    (cabinet / "NES").rmdir()
    (cabinet / "Sega Genesis").mkdir()
    for args in (["--all"], ["--all", "--apply"]):
        out = _run(*args)
        assert "Lists 4 wheel(s): SNES, Atari 7800, Favorites, Sega Genesis" in out
        assert "New on the menu: Sega Genesis" in out
        assert "No longer on the menu (no database or game folder): NES" in out
    assert _menu(cabinet) == [*MENU[:3], ("Sega Genesis", {})]


def test_all_systems_say_which_wheels_are_commented_out(cabinet):
    menu = cabinet / "Main Menu" / "Main Menu.xml"
    menu.write_text(menu.read_text(encoding="utf-8").replace('<game name="NES"/>', '<!-- <game name="NES"/> -->'),
                    encoding="utf-8")
    for args in (["--all"], ["--all", "--apply"]):
        out = _run(*args)
        assert "Left off, because they are commented out in the file: NES" in out and "New on" not in out
    assert _menu(cabinet) == MENU[:3] and '<!-- <game name="NES"/> -->' in menu.read_text(encoding="utf-8")


def test_a_staged_menu_starts_from_the_live_one(cabinet, tmp_path):
    _run("--all", "--output-dir", str(tmp_path / "stage"), "--apply")
    assert _menu(tmp_path / "stage" / "Databases") == MENU


@pytest.mark.parametrize("command", [
    ["add-system", "Sega Genesis", "--no-system-media", "--no-game-media"],
    ["generate-config", "--no-rl", "--no-global-emulators"],
    ["generate-config", "--no-rl", "--no-global-emulators", "--system", "Sega Genesis"],
    ["mainmenu", "add", "Sega Genesis"],
])
@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("apply", [False, True])
def test_a_menu_that_cannot_be_read_is_never_replaced(cabinet, tmp_path, command, staged, apply):
    """A "&" typed in by hand is enough. Taken for an empty menu, it was
    replaced with one that listed only the new wheel."""
    (cabinet / "Sega Genesis").mkdir()
    menu = cabinet / "Main Menu" / "Main Menu.xml"
    broken = b'<menu>\r\n<game name="SNES"/>\r\n<game name="Pinball & More"/>\r\n</menu>'
    menu.write_bytes(broken)
    stage = tmp_path / "stage"
    args = [*command, *(["--output-dir", str(stage)] if staged else []), *(["--apply"] if apply else [])]

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 1, result.output
    assert "can't be read" in " ".join(result.output.split())
    assert menu.read_bytes() == broken
    assert not list(stage.rglob("Main Menu.xml"))
