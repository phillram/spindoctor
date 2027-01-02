"""Jobs that start with the cabinet wait for HyperSpin's intro to end first.

The Idle Tour and the HyperSpin Watchdog (HyperSpin's Startup Script), the
intro swap and the wheel refresh (logon tasks) each load a one-file EXE. While
the intro video played, that made it stutter. Their ``.bat`` files now hold
them until some minutes after the intro (:mod:`spindoctor.startup_wait`).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import gui, hyperspin_watchdog, idle_tour, introvideo
from spindoctor import startup_wait as sw
from spindoctor import toolkit_helpers as th
from spindoctor.cli import cli
from spindoctor.config import Config


def _command(lines):
    """The PowerShell command line among a ``.bat``'s *lines*."""
    found = [line for line in lines.split("\r\n") if "powershell" in line]
    assert len(found) == 1
    return found[0]


# ── the .bat lines ───────────────────────────────────────────────────────────

def test_the_wait_survives_being_quoted_in_a_bat():
    command = _command(sw.task_lines(2))
    # start's title, then the command: cmd would end it at any other quote and
    # expand any percent sign, and it takes at most 8191 characters.
    assert command.count('"') == 4 and command.startswith('start "" ') and command.endswith('"')
    assert "%" not in command and len(command) < 8000
    assert command.count("{") == command.count("}") and command.count("(") == command.count(")")


@pytest.mark.parametrize("minutes, text", [(None, "2"), (0, "0"), (2.0, "2"), (0.5, "0.5"), (10, "10"), (1440, "1440")])
def test_a_tasks_minutes_are_in_its_bat_and_can_be_read_back(tmp_path, minutes, text):
    lines = sw.task_lines(minutes)
    assert f"\r\nset SPINDOCTOR_WAIT={text}\r\n" in lines
    bat = tmp_path / "x.bat"
    bat.write_bytes(lines.encode("utf-8"))
    assert sw.bat_minutes(bat) == float(text)


def test_a_bat_without_a_wait_counts_as_the_default(tmp_path):
    assert sw.bat_minutes(tmp_path / "missing.bat") == sw.DEFAULT_MINUTES
    old = tmp_path / "old.bat"
    old.write_bytes(b"@echo off\r\nset FAILED=0\r\n")
    assert sw.bat_minutes(old) == sw.DEFAULT_MINUTES


@pytest.mark.parametrize("minutes", [-1, 1441, float("nan"), float("inf")])
def test_minutes_out_of_range_are_refused(minutes):
    with pytest.raises(ValueError):
        sw.task_lines(minutes)


@pytest.mark.parametrize("key, module", [("idle-tour", idle_tour), ("hyperspin-watchdog", hyperspin_watchdog)])
def test_startup_helpers_wait_before_spindoctor_loads(monkeypatch, key, module):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    body = th.find(key).body()
    assert f"set SPINDOCTOR_WAIT_INI=%~dp0{module.SETTINGS_FILE}\r\n" in body
    assert body.index("powershell") < body.index(f"if %errorlevel%=={sw.CLOSED} exit") < body.index("--run-tool")
    # Its settings file has the minutes, and the module still reads the rest.
    assert f"\r\n{sw.SETTING_KEY}=2\r\n" in module.DEFAULT_SETTINGS_TEXT


def test_settings_files_keep_everything_but_the_minutes():
    text = hyperspin_watchdog.DEFAULT_SETTINGS_TEXT
    assert sw.set_minutes_text(text, "HyperSpinWatchdog", 5) == text.replace(
        f"{sw.SETTING_KEY}=2", f"{sw.SETTING_KEY}=5")
    # A file from before the setting gets it in its own section.
    old = "[HyperSpinWatchdog]\r\nEnabled=1\r\n\r\n[Other]\r\nA=1\r\n"
    assert sw.set_minutes_text(old, "HyperSpinWatchdog", 0.5) == (
        "[HyperSpinWatchdog]\r\nEnabled=1\r\nStartAfterIntroMinutes=0.5\r\n\r\n[Other]\r\nA=1\r\n")


# ── installing with another wait ─────────────────────────────────────────────

def _install(monkeypatch, tmp_path, *args):
    config = Config(rocketlauncher_dir=str(tmp_path / "RL"), hyperspin_dir=str(tmp_path / "HS"))
    monkeypatch.setattr(config_mod, "load_config", lambda *_a, **_k: config)
    monkeypatch.setattr("spindoctor.cli._cfg", lambda: config)
    return CliRunner().invoke(cli, ["install-tools", *args, "--output-dir", str(tmp_path / "out")])


@pytest.mark.usefixtures("isolated_config")
def test_install_tools_sets_the_wait_of_each_startup_helper(monkeypatch, tmp_path):
    out = tmp_path / "out"
    names = [m.SETTINGS_FILE for m in (idle_tour, hyperspin_watchdog)]
    preview = _install(monkeypatch, tmp_path, "--tool", "idle-tour,hyperspin-watchdog",
                       "--after-intro-minutes", "5")
    assert "StartAfterIntroMinutes=5" in preview.output and not out.exists()
    # No Startup Script here, so --apply ends with 1 after writing the files.
    _install(monkeypatch, tmp_path, "--tool", "idle-tour,hyperspin-watchdog",
             "--after-intro-minutes", "5", "--apply")
    for name in names:
        assert b"\r\nStartAfterIntroMinutes=5\r\n" in (out / name).read_bytes()
    # Installing again without the option keeps it.
    _install(monkeypatch, tmp_path, "--tool", "idle-tour,hyperspin-watchdog", "--apply")
    for name in names:
        assert b"\r\nStartAfterIntroMinutes=5\r\n" in (out / name).read_bytes()


def test_the_wait_is_refused_for_wheel_helpers_and_bad_numbers(monkeypatch, tmp_path):
    result = _install(monkeypatch, tmp_path, "--tool", "refresh-all", "--after-intro-minutes", "5")
    assert result.exit_code == 2 and "idle-tour" in result.output
    assert _install(monkeypatch, tmp_path, "--tool", "idle-tour", "--after-intro-minutes", "-1").exit_code == 2


def test_the_logon_bats_wait_before_spindoctor_loads(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    app = object.__new__(gui._SpinDoctorGUI)
    for bat, first in ((introvideo._write_swap_bat(3), "introvideo swap"),
                       (app._write_refresh_bat(3), "spindoctor-fav")):
        text = bat.read_bytes().decode("utf-8")
        assert "\r\r\n" not in text and "\r\nset SPINDOCTOR_WAIT=3\r\n" in text
        assert text.index("powershell") < text.index(first)


# ── a real wait, on Windows ──────────────────────────────────────────────────

def _stamp():
    return datetime.now().strftime("%I:%M:%S %p")


@pytest.mark.skipif(sys.platform != "win32", reason="runs .bat files")
def test_the_bats_wait_for_a_running_hyperspin(tmp_path):
    """One test, not several: every wait looks for the newest HyperSpin.exe."""
    if "HyperSpin.exe" in subprocess.run(["tasklist"], capture_output=True, text=True, errors="replace").stdout:
        pytest.skip("HyperSpin is running on this PC")
    exe = tmp_path / "HyperSpin.exe"
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", exe)
    log = tmp_path / "log.txt"
    # The last session's log, which says its intro ended.
    log.write_text("09:09:16 AM |  Menu Mode is multi\n")
    os.utime(log, (time.time() - 3600,) * 2)
    (tmp_path / "s.ini").write_text(f"[X]\n; {sw.SETTING_KEY}=9\n{sw.SETTING_KEY} = 0.05\n")

    def start(name, lines):
        bat = tmp_path / f"{name}.bat"
        bat.write_bytes(f'@echo off\r\n{lines}echo ran>"%~dp0{name}.ran"\r\nexit\r\n'.encode("ascii"))
        return subprocess.Popen(["cmd", "/c", str(bat)], stdin=subprocess.DEVNULL)

    def ran(name):
        return (tmp_path / f"{name}.ran").exists()

    def hyperspin():
        return subprocess.Popen([str(exe), "-n", "300", "127.0.0.1"], stdout=subprocess.DEVNULL)

    game = hyperspin()
    try:
        jobs = [start("task", sw.task_lines(0)), start("helper", sw.helper_lines("s.ini"))]
        time.sleep(4)
        log.write_text(f"{_stamp()} |  Playing intro video\n")
        time.sleep(8)
        assert not ran("task") and not ran("helper")        # the intro is still playing
        with log.open("a") as fh:
            fh.write(f"{_stamp()} |  Menu Mode is multi\n")
        for job in jobs:
            job.wait(timeout=60)
        assert ran("task") and ran("helper")
    finally:
        game.kill()
        game.wait()

    # HyperSpin closes during its intro: the helper ends, the logon task runs.
    for name in ("task", "helper"):
        (tmp_path / f"{name}.ran").unlink()
    game = hyperspin()
    try:
        log.write_text(f"{_stamp()} |  Playing intro video\n")
        jobs = [start("task", sw.task_lines(0)), start("helper", sw.helper_lines("s.ini"))]
        time.sleep(8)
    finally:
        game.kill()
        game.wait()
    for job in jobs:
        job.wait(timeout=60)
    assert ran("task") and not ran("helper")
