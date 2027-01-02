"""The wheel refresh at Windows login: its commands, and what its status says."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import autorefresh, autostart
from spindoctor.cli import cli
from spindoctor.config import Config, save_config


@pytest.fixture
def scheduler(config_home, tmp_path, monkeypatch):
    """Task Scheduler with what it was asked; ``tasks`` holds the registered names."""
    from types import SimpleNamespace

    calls, tasks = [], set()

    def run(argv, **_kwargs):
        calls.append(argv)
        verb, name = argv[1], argv[argv.index("/TN") + 1]
        code = 0
        if verb == "/Create":
            tasks.add(name)
        elif name not in tasks:
            code = 1
        elif verb == "/Delete":
            tasks.discard(name)
        return subprocess.CompletedProcess(argv, code, "SUCCESS", "")

    monkeypatch.setattr(autostart, "_ensure_windows", lambda: None)
    monkeypatch.setattr(autostart.subprocess, "run", run)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    hs = tmp_path / "hs"
    (hs / "Databases").mkdir(parents=True)
    save_config(Config(hyperspin_dir=str(hs)))
    return SimpleNamespace(calls=calls, tasks=tasks, folder=tmp_path / ".spindoctor", databases=hs / "Databases")


def _run(*args, code=0):
    result = CliRunner().invoke(cli, ["autorefresh", *args])
    assert result.exit_code == code, result.output
    return result.output


def _status():
    return json.loads(_run("status", "--json"))


def test_nothing_is_written_or_registered_without_apply(scheduler):
    assert "3 minute(s) after" in " ".join(_run("schedule", "--delay-minutes", "3").split())
    assert not scheduler.folder.exists() and not scheduler.tasks
    _run("schedule", "--apply")
    before = {p: p.read_bytes() for p in scheduler.folder.iterdir()}
    assert "Would remove" in _run("remove")
    assert scheduler.tasks and {p: p.read_bytes() for p in scheduler.folder.iterdir()} == before


def test_turning_it_on_again_keeps_the_wait_and_off_removes_the_task(scheduler):
    """The names are the ones the GUI gave them, so an older cabinet's task is the one that changes."""
    _run("schedule", "--delay-minutes", "7", "--apply")
    _run("schedule", "--apply")
    assert scheduler.tasks == {"SpinDoctor Refresh Wheels"}
    bat = scheduler.folder / "spindoctor-refresh-wheels.bat"
    assert b"set SPINDOCTOR_WAIT=7\r\n" in bat.read_bytes()
    assert scheduler.calls[-1][5] == f'wscript.exe //B "{bat.with_suffix(".vbs")}"'
    assert _status()["login_refresh"] == {"registered": True, "stale": False, "minutes": 7.0}
    _run("remove", "--apply")
    assert not scheduler.tasks
    assert "off already" in _run("remove", "--apply")


@pytest.mark.parametrize("break_it", [
    lambda bat: bat.unlink(),
    lambda bat: bat.with_suffix(".vbs").unlink(),
    lambda bat: bat.write_text("@echo off\r\nspindoctor-fav rebuild --apply\r\n", encoding="utf-8"),
], ids=["no bat", "no vbs", "from before the wait"])
def test_a_task_that_runs_something_else_is_out_of_date(scheduler, break_it):
    _run("schedule", "--apply")
    break_it(scheduler.folder / autorefresh.BAT_FILENAME)
    assert _status()["login_refresh"]["stale"] is True
    assert "out of date" in _run("status")
    _run("schedule", "--apply")
    assert _status()["login_refresh"]["stale"] is False


def test_an_upgrade_into_another_folder_is_out_of_date(scheduler, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "old" / "spindoctor.exe"))
    autorefresh.schedule(apply=True)
    assert autorefresh.status().stale is False
    monkeypatch.setattr(sys, "executable", str(tmp_path / "new" / "spindoctor.exe"))
    assert autorefresh.status().stale is True


def test_a_refused_task_fails_the_command(scheduler, monkeypatch):
    monkeypatch.setattr(autostart.subprocess, "run", lambda argv, **_k: subprocess.CompletedProcess(
        argv, 1, "", "ERROR: Access is denied."))
    assert "Could not turn on the login refresh" in _run("schedule", "--apply", code=1)


def test_status_shows_the_three_wheels(scheduler, monkeypatch):
    def write(name, text):
        (scheduler.databases / name).mkdir()
        (scheduler.databases / name / f"{name}.xml").write_text(text, encoding="utf-8")

    write("Main Menu", '<menu><game name="Favorites"/><game name="Recently Played" enabled="0"/></menu>')
    write("Favorites", '<menu><game name="Tetris"/><game name="Mario"/></menu>')
    write("Most Played", "<menu><game")
    wheels = {w["name"]: (w["games"], bool(w["refreshed"]), w["main_menu"]) for w in _status()["wheels"]}
    assert wheels == {"Favorites": (2, True, "yes"), "Recently Played": (None, False, "hidden"),
                      "Most Played": (None, True, "no")}
    (scheduler.databases / "Main Menu" / "Main Menu.xml").unlink()
    assert {w["main_menu"] for w in _status()["wheels"]} == {"unknown"}

    def not_here():
        raise autostart.NotSupportedError("no Windows")
    monkeypatch.setattr(autostart, "_ensure_windows", not_here)
    assert (_status()["login_refresh"], _status()["problem"]) == (None, "Windows only")
