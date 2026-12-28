"""Cabinet helpers keep working after the SpinDoctor EXE is moved or renamed.

A helper runs the EXE that wrote it. Once that is gone it runs the one opened
last, which the GUI and CLI save in ``~/.spindoctor/spindoctor-path.txt``.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from spindoctor import _runtime, health
from spindoctor import toolkit_helpers as th
from spindoctor.config import Config

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setenv("HOME", str(folder))
    return folder


def _exe(folder, name="spindoctor.exe"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"MZ")
    return folder / name


def _open(monkeypatch, exe):
    """SpinDoctor starts from *exe*."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    _runtime.remember_exe()


def _saved(home):
    return home / ".spindoctor" / _runtime.EXE_PATH_FILE


# ── saving where SpinDoctor is ───────────────────────────────────────────────

def test_saves_the_exe_opened_last(home, tmp_path, monkeypatch):
    first, second = _exe(tmp_path / "one"), _exe(tmp_path / "two")
    _open(monkeypatch, first)
    assert _runtime.remembered_exe() == str(first)
    _open(monkeypatch, second)
    assert _runtime.remembered_exe() == str(second)
    second.unlink()
    assert _runtime.remembered_exe() is None


def test_saves_the_windowless_exe_beside_the_cli(home, tmp_path, monkeypatch):
    gui = _exe(tmp_path / "app")
    _open(monkeypatch, _exe(tmp_path / "app", "spindoctor-cli.exe"))
    assert _runtime.remembered_exe() == str(gui)


def test_an_unchanged_path_is_not_written_again(home, tmp_path, monkeypatch):
    exe = _exe(tmp_path / "app")
    _open(monkeypatch, exe)
    os.utime(_saved(home), (1, 1))
    _open(monkeypatch, exe)
    assert _saved(home).stat().st_mtime == 1


def test_a_source_install_saves_nothing(home, monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    _runtime.remember_exe()
    assert not _saved(home).exists()


def test_a_folder_that_cant_be_written_is_no_error(home, tmp_path, monkeypatch):
    (home / ".spindoctor").write_text("a file, not a folder", encoding="utf-8")
    _open(monkeypatch, _exe(tmp_path / "app"))
    assert _runtime.remembered_exe() is None


def test_the_cli_saves_it_and_an_embedded_worker_does_not(home, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(_exe(tmp_path / "app")))
    monkeypatch.setattr(_runtime, "run_tool", lambda name, args: 0)
    _runtime.cli_main(["--run-tool", "spindoctor-fav"])
    assert not _saved(home).exists()
    _runtime.cli_main(["--version"])
    assert _saved(home).exists()


# ── the helpers, run by cmd.exe ──────────────────────────────────────────────

def _run_helper(helper, folder):
    """The EXE *helper* picks and its exit code; its command is only echoed."""
    head, rest = helper.body().split(":run\r\n")
    assert "%SPINDOCTOR_EXE% --run-tool" in rest
    bat = folder / "helper.bat"
    bat.write_bytes((head + ":run\r\necho RUNS %SPINDOCTOR_EXE%\r\nexit /b 0\r\n").encode("utf-8"))
    # In a console of its own, as HyperSpin starts it: a shared one may have been
    # switched to UTF-8 by a SpinDoctor command, and cmd reads the path by code page.
    done = subprocess.run(["cmd", "/c", str(bat)], stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    return done.returncode, done.stdout.decode("oem")


@windows_only
@pytest.mark.parametrize("helper", th.HELPERS, ids=lambda h: h.key)
def test_helper_runs_its_own_exe_then_the_one_opened_last(helper, home, tmp_path, monkeypatch):
    old, new = _exe(tmp_path / "SpinDoctor (old) & co"), _exe(tmp_path / "Caf\u00e9 & (new)", "renamed.exe")
    _open(monkeypatch, new)
    monkeypatch.setattr(sys, "executable", str(old))
    # Its own EXE is there: another install opened since doesn't take over.
    assert _run_helper(helper, tmp_path) == (0, f'RUNS "{old}"\r\n')
    old.unlink()
    assert _run_helper(helper, tmp_path) == (0, f'RUNS "{new}"\r\n')
    # Neither is there: say so, except where nobody could see it.
    new.unlink()
    for _ in range(2):
        code, out = _run_helper(helper, tmp_path)
        assert code == 2 and "RUNS" not in out
        assert ("Open it once" in out) is (not helper.startup)
        if _saved(home).exists():
            _saved(home).unlink()


def test_source_install_helpers_run_commands_from_path(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    for helper in th.HELPERS:
        assert "SPINDOCTOR_EXE" not in helper.body(), helper.name


# ── doctor ───────────────────────────────────────────────────────────────────

def test_doctor_accepts_a_helper_that_follows_the_moved_exe(home, tmp_path, monkeypatch):
    old, new = _exe(tmp_path / "old"), _exe(tmp_path / "new")
    menu = tmp_path / "RocketLauncher" / "Modules" / "HyperLaunch" / "Tools" / "spindoctor"
    menu.mkdir(parents=True)
    _open(monkeypatch, old)
    (menu / "Refresh All.bat").write_bytes(th.find("refresh-all").body().encode())
    cfg = Config(rocketlauncher_dir=str(tmp_path / "RocketLauncher"))
    old.unlink()
    row = health.check_refresh_helpers(cfg).children[0]
    assert row.status == health.Status.WARN and str(old) in row.detail
    assert row.fix == "spindoctor install-tools --tool refresh-all --apply"
    _open(monkeypatch, new)
    row = health.check_refresh_helpers(cfg).children[0]
    assert row.status == health.Status.OK and str(new) in row.detail
    # A helper from before 4.0 names one EXE only, so it still needs rewriting.
    (menu / "Refresh All.bat").write_text(f'start "" /B /WAIT "{old}" --run-tool spindoctor-fav\r\n', encoding="utf-8")
    assert health.check_refresh_helpers(cfg).children[0].status == health.Status.WARN
