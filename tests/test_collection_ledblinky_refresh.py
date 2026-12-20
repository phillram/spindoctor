"""Every wheel refresh people schedule also refreshes that wheel's LEDBlinky profiles.

LEDBlinky looks a game up under the wheel it was started from, so a game
started from Favorites, Recently Played or Most Played lights nothing unless
that wheel has profiles of its own. ``spindoctor fav rebuild``, ``recent
rebuild`` and ``stats-report build-wheel`` copied each game's profile after a
rebuild, but the standalone ``spindoctor-fav`` / ``-recent`` / ``-stats`` tools
didn't, and they are what the GUI's auto-run task, the ``install-tools``
Refresh helpers and the checkout's ``scripts/Refresh *.bat`` run. Now every
applied rebuild runs the same refresh. LEDBlinky's sync is mocked here;
``tests/test_ledblinky_profiles.py`` covers what it writes.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError

import pytest
from click.testing import CliRunner

from spindoctor import _wheels, favorites, gui
from spindoctor import ledblinky_profiles as lp
from spindoctor import toolkit_helpers as th
from spindoctor._runtime import TOOL_MODULES
from spindoctor.config import Config, save_config

REPO = Path(__file__).resolve().parents[1]
ALL_THREE = ["Favorites", "Recently Played", "Most Played"]


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cabinet(tmp_path, *, ledblinky=True, rocketlauncher=True):
    """One played game on one wheel, and (by default) a LEDBlinky folder."""
    hs, rl, roms, lb = (tmp_path / n for n in ("hs", "rl", "roms", "lb"))
    _write(hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml",
           '<menu><game name="Tetris"><description>Tetris</description></game></menu>')
    _write(hs / "Media" / "Super Nintendo" / "Images" / "Wheel" / "Tetris.png", "w")
    _write(roms / "Super Nintendo" / "Tetris.sfc", "rom")
    _write(rl / "Data" / "Statistics" / "Super Nintendo.ini",
           "[Tetris]\nNumber_of_Times_Played=3\nTotal_Time_Played=600\n"
           "Last_Time_Played=2026-04-27 18:33:12\n")
    lb.mkdir()
    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs),
                 rocketlauncher_dir=str(rl) if rocketlauncher else "",
                 ledblinky_dir=str(lb) if ledblinky else "")
    save_config(cfg)
    return cfg


@pytest.fixture
def fav_store(tmp_path, monkeypatch):
    """A favorites store with one game, kept in tmp_path."""
    path = tmp_path / "favorites.json"
    real_load, real_save = favorites.load_store, favorites.save_store
    monkeypatch.setattr(favorites, "load_store", lambda *a, **k: real_load(path))
    monkeypatch.setattr(favorites, "save_store",
                        lambda store, *a, **k: real_save(store, path))
    store = favorites.FavoriteStore()
    favorites.add(store, "Super Nintendo", "Tetris", "Tetris")
    real_save(store, path)


class _FakeSync:
    """Stands in for ``ledblinky_profiles.sync_collection``: records each call."""

    def __init__(self):
        self.calls = []
        self.error = None

    def __call__(self, config, system, dry_run=True, backup=True):
        self.calls.append((system, dry_run))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(dry_run=dry_run, groups_written=3)

    def systems(self):
        return [system for system, _dry_run in self.calls]


@pytest.fixture
def led_sync(monkeypatch):
    fake = _FakeSync()
    monkeypatch.setattr(lp, "sync_collection", fake)
    return fake


# ── the shared helper ────────────────────────────────────────────────────────

@pytest.mark.parametrize("missing", ["ledblinky", "rocketlauncher"])
def test_helper_skips_quietly_when_not_set_up(config_home, tmp_path, led_sync, missing):
    cfg = _cabinet(tmp_path, **{missing: False})
    assert _wheels.refresh_ledblinky_profiles(cfg, "Recently Played") is None
    assert led_sync.calls == []


def test_helper_refreshes_the_wheel_and_says_so(config_home, tmp_path, led_sync):
    cfg = _cabinet(tmp_path)
    outcome = _wheels.refresh_ledblinky_profiles(cfg, "Recently Played")
    assert outcome == (True, "LEDBlinky: refreshed 3 profile(s) for Recently Played.")
    assert led_sync.calls == [("Recently Played", False)]


@pytest.mark.parametrize("exc", [OSError("locked"), ValueError("bad map"),
                                 ParseError("broken controls file")],
                         ids=["OSError", "ValueError", "ParseError"])
def test_helper_turns_a_failed_refresh_into_a_warning(config_home, tmp_path, led_sync, exc):
    cfg = _cabinet(tmp_path)
    led_sync.error = exc
    ok, message = _wheels.refresh_ledblinky_profiles(cfg, "Most Played")
    assert ok is False
    assert message == f"LEDBlinky profiles not refreshed: {exc}"


# ── the standalone tools ─────────────────────────────────────────────────────

STANDALONE = [
    pytest.param(favorites.__name__, ["rebuild"], "Favorites", id="spindoctor-fav"),
    pytest.param("spindoctor.recent", ["rebuild"], "Recently Played", id="spindoctor-recent"),
    pytest.param("spindoctor.playtime", ["build-wheel"], "Most Played", id="spindoctor-stats"),
]


def _main(module):
    return importlib.import_module(module).main


@pytest.mark.parametrize("module, args, system", STANDALONE)
def test_standalone_apply_refreshes_the_wheels_profiles(
        config_home, tmp_path, fav_store, led_sync, capsys, module, args, system):
    _cabinet(tmp_path)
    assert _main(module)(args + ["--apply", "--media-mode", "none"]) == 0
    assert led_sync.calls == [(system, False)]
    assert f"LEDBlinky: refreshed 3 profile(s) for {system}." in capsys.readouterr().out


def test_standalone_refreshes_a_custom_target_system(config_home, tmp_path, led_sync):
    _cabinet(tmp_path)
    assert _main("spindoctor.recent")(
        ["rebuild", "--target-system", "Last Played", "--media-mode", "none", "--apply"]) == 0
    assert led_sync.systems() == ["Last Played"]


@pytest.mark.parametrize("module, args, system", STANDALONE)
def test_standalone_dry_run_leaves_the_profiles_alone(
        config_home, tmp_path, fav_store, led_sync, capsys, module, args, system):
    _cabinet(tmp_path)
    assert _main(module)(args + ["--media-mode", "none"]) == 0
    assert led_sync.calls == []
    assert "LEDBlinky" not in capsys.readouterr().out


@pytest.mark.parametrize("module, args, system", STANDALONE)
def test_standalone_without_ledblinky_says_nothing(
        config_home, tmp_path, fav_store, led_sync, capsys, module, args, system):
    _cabinet(tmp_path, ledblinky=False)
    assert _main(module)(args + ["--apply", "--media-mode", "none"]) == 0
    assert led_sync.calls == []
    out, err = capsys.readouterr()
    assert "LEDBlinky" not in out + err


@pytest.mark.parametrize("module, args, system", STANDALONE)
def test_standalone_failed_refresh_warns_but_the_rebuild_succeeds(
        config_home, tmp_path, fav_store, led_sync, capsys, module, args, system):
    _cabinet(tmp_path)
    led_sync.error = OSError("Controls.ini is locked")
    assert _main(module)(args + ["--apply", "--media-mode", "none"]) == 0
    err = capsys.readouterr().err
    assert "WARNING: LEDBlinky profiles not refreshed: Controls.ini is locked" in err


# ── the main CLI still refreshes, through the same helper ────────────────────

@pytest.fixture
def wide_console(monkeypatch):
    from rich.console import Console

    import spindoctor.cli as cli_mod
    monkeypatch.setattr(cli_mod, "console", Console(soft_wrap=True, width=1000))


def test_main_cli_rebuild_refreshes_the_profiles(config_home, tmp_path, led_sync, wide_console):
    from spindoctor.cli import cli

    _cabinet(tmp_path)
    result = CliRunner().invoke(cli, ["recent", "rebuild", "--media-mode", "none", "--apply"])
    assert result.exit_code == 0, result.output
    assert led_sync.calls == [("Recently Played", False)]
    assert "LEDBlinky: refreshed 3 profile(s) for Recently Played." in result.output


def test_main_cli_prints_the_error_text_as_is(config_home, tmp_path, led_sync, wide_console):
    # A folder named "[old]" must not be read as Rich markup and dropped.
    from spindoctor.cli import cli

    _cabinet(tmp_path)
    led_sync.error = PermissionError(13, "Permission denied", "D:/LEDBlinky [old]/Colors.ini")
    result = CliRunner().invoke(cli, ["recent", "rebuild", "--media-mode", "none", "--apply"])
    assert result.exit_code == 0, result.output
    assert ("WARNING: LEDBlinky profiles not refreshed: [Errno 13] Permission denied: "
            "'D:/LEDBlinky [old]/Colors.ini'") in result.output


# ── the refreshes people schedule ────────────────────────────────────────────

def _commands(text):
    """``(tool, args)`` for each wheel-tool step of a generated or shipped .bat."""
    return [(m.group(1), m.group(2).split())
            for m in re.finditer(r"\b(spindoctor-(?:fav|recent|stats)) ([^\r\n]+)", text)]


def _auto_run_bat(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    app = object.__new__(gui._SpinDoctorGUI)
    return app._write_refresh_bat().read_text(encoding="utf-8")


def _helper(key):
    def text(_tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        return next(h for h in th.HELPERS if h.key == key).body()
    return text


def _script(name):
    def text(_tmp_path, _monkeypatch):
        return (REPO / "scripts" / name).read_text(encoding="utf-8")
    return text


SCHEDULED = [
    pytest.param(_auto_run_bat, ALL_THREE, id="gui-auto-run-task"),
    pytest.param(_helper("refresh-all"), ALL_THREE, id="helper-refresh-all"),
    pytest.param(_helper("refresh-favorites"), ["Favorites"], id="helper-refresh-favorites"),
    pytest.param(_helper("refresh-recently-played"), ["Recently Played"],
                 id="helper-refresh-recently-played"),
    pytest.param(_helper("refresh-most-played"), ["Most Played"], id="helper-refresh-most-played"),
    pytest.param(_script("Refresh All.bat"), ALL_THREE, id="script-refresh-all"),
    pytest.param(_script("Refresh Favorites.bat"), ["Favorites"], id="script-refresh-favorites"),
    pytest.param(_script("Refresh Recently Played.bat"), ["Recently Played"],
                 id="script-refresh-recently-played"),
    pytest.param(_script("Refresh Most Played.bat"), ["Most Played"],
                 id="script-refresh-most-played"),
]


@pytest.mark.parametrize("source, expected", SCHEDULED)
def test_every_scheduled_refresh_refreshes_the_led_profiles(
        config_home, tmp_path, monkeypatch, fav_store, led_sync, capsys, source, expected):
    _cabinet(tmp_path)
    steps = _commands(source(tmp_path, monkeypatch))
    assert steps, "no wheel-tool steps found"
    for tool, args in steps:
        assert _main(TOOL_MODULES[tool])(args) == 0, (tool, args)
    assert led_sync.calls == [(system, False) for system in expected]
