"""Programs SpinDoctor starts don't get the one-file EXE loader's variables.

Exit To Windows restarted Explorer with them. Its temporary folder was gone a
moment later, and every helper HyperSpin started from then on stopped with
"Failed to load Python DLL ..._MEI...\\python312.dll".
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from spindoctor import _runtime, _win32
from spindoctor import cabinet_power as cp

LOADER = {
    "_PYI_ARCHIVE_FILE": r"E:\spindoctor\spindoctor.exe",
    "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI00001c682",
    "_PYI_PARENT_PROCESS_LEVEL": "1",
    "_MEIPASS2": r"C:\Temp\_MEI00001c682",
}


@pytest.fixture
def started(monkeypatch):
    """The keyword arguments of each ``subprocess.Popen``, which starts nothing."""
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: calls.append(kw))
    for name, value in LOADER.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SPINDOCTOR_TEST_KEEP", "kept")
    return calls


def _check(env):
    assert not [name for name in env if name.upper() in LOADER]
    assert env["SPINDOCTOR_TEST_KEEP"] == "kept"


def test_explorer_hyperspin_and_ledblinky_start_without_the_loaders_variables(started):
    cp.WindowsOps.start(None, "explorer.exe")
    _check(started[0]["env"])


def test_game_tests_start_programs_without_the_loaders_variables(started, monkeypatch):
    monkeypatch.setattr(_win32, "_require", lambda: None)
    _win32.start_process(["HyperSpin.exe"], ".")
    _check(started[0]["env"])


@pytest.mark.skipif(sys.platform != "win32", reason="runs a .bat")
def test_a_helper_clears_the_loaders_variables_it_was_started_with(tmp_path, monkeypatch):
    exe = tmp_path / "spindoctor.exe"
    exe.write_bytes(b"")
    bat = tmp_path / "helper.bat"
    bat.write_bytes(("@echo off\r\n" + _runtime.helper_exe_lines(str(exe)) + "set _PYI\r\nexit /b 0\r\n").encode())
    for name, value in LOADER.items():
        monkeypatch.setenv(name, value)
    done = subprocess.run(["cmd", "/d", "/c", str(bat)], capture_output=True, text=True, timeout=30)
    assert "_MEI" not in done.stdout and "_PYI_ARCHIVE_FILE" not in done.stdout
