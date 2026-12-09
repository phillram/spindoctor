"""Game names AutoHotkey reads as the number 0 can't be started by RocketLauncher.

RocketLauncher (AutoHotkey 1.1) stops with "No romName/dbName was supplied to
RocketLauncher.exe" when ``If !dbName`` is true, and AutoHotkey takes a name
that is a number equal to 0 as false: ``0x0`` (a Doom II level pack), ``00``,
``0.0``, ``.0``, ``-0``, with spaces or tabs around it.  ``update-db``,
``add-system`` and ``add-pc-system`` now warn when they add such a name, with a
name to give it, and ``doctor``'s **Game names read as 0** check finds them on
the wheels.

The cases follow AutoHotkey 1.1.13's ``IsPureNumeric`` (``util.cpp``), the
version RocketLauncher is built on, and were checked against its engine.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
import spindoctor.matcher as matcher_mod
import spindoctor.pc_titles as pc_titles_mod
from spindoctor import _ahk, health
from spindoctor.cli import cli
from spindoctor.config import Config
from spindoctor.database import GameEntry, HyperspinDatabase
from tests.helpers import build_nes_library

OK = health.Status.OK
FAIL = health.Status.FAIL
INFO = health.Status.INFO


# ── which names AutoHotkey reads as 0 ───────────────────────────────────────

READ_AS_ZERO = [
    # integers, with a sign
    "0", "00", "000000", "-0", "+0", "-00", "+000",
    # hex after 0x / 0X
    "0x0", "0X0", "0x00", "0x0000000000", "-0x0", "+0x0",
    # decimals
    "0.0", ".0", "0.", "00.00", "-.0", "+0.", "-0.0", "+.000",
    # an exponent after a "." (atof stops at a second one; too small a value is 0)
    "0.0e5", "0.e1", ".0e-3", "0.0E+10", "0.0e1e1", "1.0e-400",
    # spaces and tabs around it
    " 0", "0 ", "  0  ", "\t0", "0\t", " \t0x0\t ", " .0 ",
]

NOT_ZERO = [
    "", "1", "01", "10", "-1", "0.1", ".5", "1.", "1.0e5", "1.0e999",
    "0x1", "0x10", "0xE", "0x0E", "0xe0",
    # not numbers at all: AutoHotkey takes them as text, which is true
    "0x", "0X", "0xg", "0x0g", "00x0", "0xx0", "x0", "0x 0", "0x0.0", "0x.0", "-0x", "0x-0",
    ".", "-", "+", "-.", "0.0.0", "..0", "0..",
    "0e0", "0e5", "1e-400", "0.0e", "0.0e+", "0.0e+-5", "0.0e1.0", ".e5", "0.0ee5", "0.0e1e",
    "0 0", "- 0", "+ 0", "+-0", "--0", " ", "  ", "\t",
    "0x0 (Doom II)", "0 (Doom)", "zero", "O", "o0", "0,0", "0_0", "0h", "0b0", "0o0", "0.0f",
    "Doom",
]


@pytest.mark.parametrize("name", READ_AS_ZERO)
def test_names_autohotkey_reads_as_zero(name):
    assert _ahk.ahk_reads_as_zero(name) is True


@pytest.mark.parametrize("name", NOT_ZERO)
def test_names_autohotkey_takes_as_a_name(name):
    assert _ahk.ahk_reads_as_zero(name) is False


def test_the_suggested_name_is_one_rocketlauncher_takes():
    assert _ahk.zero_name_suggestion("0x0", "Doom") == "0x0 (Doom)"
    assert _ahk.zero_name_suggestion(" 0 ", "NES") == "0 (NES)"
    for name in READ_AS_ZERO:
        assert not _ahk.ahk_reads_as_zero(_ahk.zero_name_suggestion(name, "Doom"))


# ── doctor: Game names read as 0 ────────────────────────────────────────────

def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cabinet(tmp_path, wheels, hidden=()):
    """A HyperSpin folder; *wheels* maps wheel name -> DB game names, written as given."""
    hs = tmp_path / "HyperSpin"
    menu = "".join(f'<game name="{w}" enabled="False"/>' if w in hidden else f'<game name="{w}"/>'
                   for w in wheels)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    for wheel, games in wheels.items():
        xml = "".join(f'<game name="{g}"><description>{g.strip()}</description></game>'
                      for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
    return Config(roms_dir=str(tmp_path / "Games"), hyperspin_dir=str(hs)), hs


def _node(chk, system):
    return next(c for c in chk.children if c.name.startswith(system))


def test_doctor_fails_a_wheel_with_a_game_named_0x0(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Doom": ["0x0", "Doom II", "0x1"], "MAME": ["pacman"]})
    chk = health.check_zero_game_names(cfg)
    node = _node(chk, "Doom")
    assert chk.status == FAIL and node.status == FAIL
    assert [c.name for c in chk.children] == ["Doom"]
    assert node.detail == ('1 game name AutoHotkey reads as the number 0: "0x0"; RocketLauncher '
                           'stops with "No romName/dbName was supplied" and the game doesn\'t start')
    assert node.fix.startswith(f"In {hs / 'Databases' / 'Doom' / 'Doom.xml'}, give it another name")
    assert '(e.g. name="0x0" to name="0x0 (Doom)") and keep its <description>' in node.fix
    assert ("its ROM file (a PC game's PCLauncher INI and [section]), wheel art, video and theme"
            in node.fix)
    assert chk.detail == "1 game name on 1 wheel can't be started: AutoHotkey reads it as 0"


def test_doctor_checks_the_name_as_written(tmp_path):
    # HyperSpin passes name="0 " as written; " 0x1" is 1, a name.
    cfg, _hs = _cabinet(tmp_path, {"NES": ["0 ", " 0x1", "Mario"]})
    node = _node(health.check_zero_game_names(cfg), "NES")
    assert node.detail.startswith('1 game name AutoHotkey reads as the number 0: "0 ";')
    assert 'name="0 " to name="0 (NES)"' in node.fix


def test_doctor_lists_five_names_then_and_n_more(tmp_path):
    names = ["0", "00", "0.0", ".0", "0x0", "-0", "+0"]
    cfg, _hs = _cabinet(tmp_path, {"NES": names + ["Mario"]})
    chk = health.check_zero_game_names(cfg)
    node = _node(chk, "NES")
    assert node.detail.startswith("7 game names AutoHotkey reads as the number 0: ")
    assert ", and 2 more; RocketLauncher stops" in node.detail and "they don't start" in node.detail
    assert node.fix.startswith(f"In {Path(cfg.hyperspin_dir) / 'Databases' / 'NES' / 'NES.xml'}, give each")
    assert chk.detail == "7 game names on 1 wheel can't be started: AutoHotkey reads them as 0"


def test_doctor_reports_a_hidden_wheel_as_info(tmp_path):
    cfg, _hs = _cabinet(tmp_path, {"Doom": ["0x0"], "MAME": ["pacman"]}, hidden={"Doom"})
    chk = health.check_zero_game_names(cfg)
    node = _node(chk, "Doom")
    assert node.name == "Doom (hidden on the Main Menu)"
    assert node.status == INFO and chk.status != FAIL


def test_doctor_is_ok_without_such_names(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Doom": ["0x0 (Doom II)", "Doom II"], "MAME": ["pacman", "1942"]})
    _write(hs / "Databases" / "Elsewhere" / "Elsewhere.xml", '<menu><game name="0"/></menu>')
    chk = health.check_zero_game_names(cfg)
    assert chk.status == OK and chk.children == []
    assert chk.detail == "no game name on the Main Menu's 2 wheels is read as 0"


def test_doctor_skips_without_hyperspin_dir(tmp_path):
    cfg = Config(roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "missing"))
    chk = health.check_zero_game_names(cfg)
    assert chk.status == INFO and "skipping" in chk.detail


def test_doctor_runs_the_check_before_rom_paths(tmp_path):
    cfg, _hs = _cabinet(tmp_path, {"Doom": ["0x0"]})
    checks = health.run_health_checks(cfg, fix=False).checks
    names = [c.name for c in checks]
    i = names.index("Game names read as 0")
    assert names[i - 1:i + 2] == ["Emulator programs", "Game names read as 0", "ROM paths"]
    assert checks[i].status == FAIL


# ── update-db and add-system warn when they add one ─────────────────────────

WARNING = "RocketLauncher can't start a game by this name."


def _nes_library(tmp_path, *stems):
    cfg = build_nes_library(tmp_path)
    for stem in stems:
        (Path(cfg.roms_dir) / "nes" / f"{stem}.nes").write_text("rom", encoding="utf-8")
    return cfg, Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml"


def _invoke(*args):
    result = CliRunner().invoke(cli, list(args), catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return " ".join(unstyle(result.output).split())  # rich wraps long lines


def test_update_db_dry_run_warns_and_suggests_a_name(tmp_path, config_home):
    _cfg, xml = _nes_library(tmp_path, "0x0", "Metroid")
    before = xml.read_bytes()
    out = _invoke("update-db", "--system", "nes")
    assert f'! "0x0": {WARNING}' in out
    assert 'AutoHotkey reads it as the number 0, so RocketLauncher stops with "No romName/dbName ' \
           'was supplied".' in out
    assert 'e.g. to "0x0 (nes)", and keep "0x0" as its description' in out
    assert out.count(WARNING) == 1
    assert xml.read_bytes() == before


def test_update_db_apply_warns_and_still_adds_the_game(tmp_path, config_home):
    _cfg, xml = _nes_library(tmp_path, "00", "Metroid")
    out = _invoke("update-db", "--system", "nes", "--apply")
    assert f'! "00": {WARNING}' in out and 'e.g. to "00 (nes)"' in out
    assert {"00", "Metroid"} <= set(HyperspinDatabase("nes", xml).games())


def test_update_db_says_nothing_for_other_names(tmp_path, config_home):
    _nes_library(tmp_path, "0x0 (Doom II)", "1942", "Metroid")
    assert WARNING not in _invoke("update-db", "--system", "nes")


def test_update_db_game_filter_warns_only_for_the_games_it_adds(tmp_path, config_home):
    _nes_library(tmp_path, "0.0", "0")
    out = _invoke("update-db", "--system", "nes", "--game", "0")
    assert f'! "0": {WARNING}' in out and '"0.0"' not in out


def test_add_system_warns_for_a_new_rom_named_0(tmp_path, config_home):
    _nes_library(tmp_path, "0", "Metroid")
    out = _invoke("add-system", "nes", "--no-menu", "--no-system-media", "--no-game-media")
    assert "would add stub: 0" in out
    assert f'! "0": {WARNING}' in out and 'e.g. to "0 (nes)"' in out
    assert out.count(WARNING) == 1


def test_add_system_says_nothing_for_games_already_listed(tmp_path, config_home):
    _cfg, xml = _nes_library(tmp_path, "0")
    db = HyperspinDatabase("nes", xml)
    db.upsert_game(GameEntry(name="0", description="0"))
    db.save()
    out = _invoke("add-system", "nes", "--no-menu", "--no-system-media", "--no-game-media")
    assert WARNING not in out


# ── add-pc-system warns for a title read as 0 ──────────────────────────────

@pytest.fixture
def pc_cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    monkeypatch.setattr(pc_titles_mod, "CACHE_DIR", home / ".spindoctor" / "pc_titles_cache")
    monkeypatch.setattr(matcher_mod, "CACHE_DIR", home / ".spindoctor" / "match_cache")
    monkeypatch.setattr(matcher_mod, "MEDIA_CACHE_DIR", home / ".spindoctor" / "media_pick_cache")
    config_mod.reset_override_cache()
    roms, hs, rl = tmp_path / "roms", tmp_path / "hyperspin", tmp_path / "rocketlauncher"
    for d in (roms / "Doom", hs / "Databases", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    for title in ("0x0", "Doom II"):
        (roms / "Doom" / f"{title}.lnk").touch()
    config_mod.save_config(config_mod.Config(
        roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield hs
    config_mod.reset_override_cache()


def test_add_pc_system_dry_run_warns_for_0x0(pc_cabinet):
    out = _invoke("add-pc-system", "Doom", "--no-system-media", "--no-game-media")
    assert "2 title(s) accepted" in out
    assert f'! "0x0": {WARNING}' in out
    assert 'e.g. to "0x0 (Doom)", and keep "0x0" as its description, which the wheel shows' in out
    assert out.count(WARNING) == 1


def test_add_pc_system_apply_warns_and_writes_the_game(pc_cabinet):
    out = _invoke("add-pc-system", "Doom", "--no-system-media", "--no-game-media",
                  "--no-interactive", "--apply")
    assert f'! "0x0": {WARNING}' in out
    xml = pc_cabinet / "Databases" / "Doom" / "Doom.xml"
    assert {"0x0", "Doom II"} <= set(HyperspinDatabase("Doom", xml).games())
