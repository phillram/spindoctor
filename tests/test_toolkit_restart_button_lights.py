"""`spindoctor toolkit restart-button-lights`: end LEDBlinky and start it again.

`cabinet_power.restart_ledblinky` is driven with the fake Windows calls of
`test_toolkit_power`, so no LEDBlinky is ended or started here; the flash reset
and the on-screen notes are replaced by recorders.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import button_lights as bl
from spindoctor import cabinet_power as cp
from spindoctor import toolkit_helpers as th
from spindoctor import toolkit_screen
from spindoctor.cli import cli
from spindoctor.config import Config
from tests.test_install_tools_pick import _games, _run, cabinet  # noqa: F401 (cabinet is a fixture)
from tests.test_toolkit_power import LEDBLINKY_EXE, FakeOps

QUIT = ("start", LEDBLINKY_EXE, ("2",))
START = ("start", LEDBLINKY_EXE, ("1",))
FLASH_OK = "BOARD 1 True 0\nBOARD 2 True 0\nDONE 3 2\n"


class BlinkyOps(FakeOps):
    """LEDBlinky alone (pid 100).  ``LEDBlinky.exe 1`` starts one with the next pid;
    *copy* is a helper copy (pid 150) passing an event on beside it; *front* is
    the process in front once the new one starts."""

    def __init__(self, running=("LEDBlinky.exe",), copy=False, dies=False, front=0, **kw):
        super().__init__(running=running, **kw)
        if copy:
            self.running["copy"] = [150]
        self.dies, self.front = dies, front
        self.next_pid = 200

    def start(self, exe, args=()):
        super().start(exe, args)
        if list(args) == ["1"] and not self.dies:
            self.running["LEDBlinky.exe"] = [self.next_pid]
            self.next_pid += 1

    def pids(self, name):
        if name == "LEDBlinky.exe":
            return list(self.running.get("LEDBlinky.exe", [])) + list(self.running.get("copy", []))
        return super().pids(name)

    def image_path(self, pid):
        return LEDBLINKY_EXE if pid in self.pids("LEDBlinky.exe") else super().image_path(pid)

    def wait_exit(self, pids, timeout):
        self.calls.append(("wait_exit", tuple(pids), timeout))
        alive = {p for name, ps in self.running.items() for p in ps}
        return not alive.intersection(pids)

    def terminate(self, pid):
        self.calls.append(("terminate", pid))
        for name in list(self.running):
            self.running[name] = [p for p in self.running[name] if p != pid]
            if not self.running[name]:
                del self.running[name]

    def foreground_pid(self):
        return self.front


@pytest.fixture
def quick(monkeypatch):
    """No real waiting, and a flash reset that records instead of touching boards."""
    monkeypatch.setattr(cp, "START_CHECK", 0)
    flashed = []
    monkeypatch.setattr(bl, "reset", lambda dll: flashed.append(dll) or bl.parse(FLASH_OK))
    return flashed


def _restart(ops, config=None):
    lines = []
    ok = cp.restart_ledblinky(config or Config(), ops=ops, log=lines.append)
    return ok, lines


def test_ends_ledblinky_at_once_then_starts_it_again(quick):
    ops = BlinkyOps()
    ok, lines = _restart(ops)
    assert ok
    order = [ops.calls.index(c) for c in (("terminate", 100), ("wait_exit", (100,), cp.FORCE_WAIT), START)]
    assert order == sorted(order)
    assert ops.pids("LEDBlinky.exe") == [200]
    assert lines[0] == f"restart-button-lights: {LEDBLINKY_EXE}"
    assert lines[1].startswith("  ended LEDBlinky (1 LEDBlinky.exe, ")
    assert lines[-1] == "  LEDBlinky is running again"


def test_no_quit_and_no_wait_for_the_quit_animation(quick):
    ops = BlinkyOps()
    assert _restart(ops)[0]
    assert QUIT not in ops.calls
    assert all(c[2] != cp.LEDBLINKY_WAIT for c in ops.calls if c[0] == "wait_exit")
    assert [c for c in ops.calls if c[0] == "start"] == [START]


def test_one_that_cannot_be_ended_is_not_started_again(quick):
    class Immortal(BlinkyOps):
        def terminate(self, pid):
            self.calls.append(("terminate", pid))

    ops = Immortal()
    ok, lines = _restart(ops)
    assert not ok
    assert START not in ops.calls and quick == []
    assert lines[-1] == "  LEDBlinky could not be ended (1 LEDBlinky.exe): not started again"


def test_a_helper_copy_is_ended_with_it(quick):
    ops = BlinkyOps(copy=True)
    ok, lines = _restart(ops)
    assert ok
    assert ops.calls.index(("terminate", 150)) < ops.calls.index(START)
    assert lines[1].startswith("  ended LEDBlinky (2 LEDBlinky.exe, ")


def test_one_hyperspin_starts_during_the_flash_reset_is_ended_before_the_new_start(quick, monkeypatch):
    ops = BlinkyOps()
    monkeypatch.setattr(cp, "_reset_flash", lambda config, log: ops.running.update(copy=[160]))
    ok, lines = _restart(ops)
    assert ok
    assert ops.calls.index(("terminate", 160)) < ops.calls.index(START)
    assert any(line.startswith("  ended LEDBlinky that HyperSpin started meanwhile (1 LEDBlinky.exe, ")
               for line in lines)


def test_one_that_keeps_starting_again_is_not_started_beside(quick):
    class Respawning(BlinkyOps):
        def terminate(self, pid):
            super().terminate(pid)
            self.running["LEDBlinky.exe"] = [pid + 1]  # something starts it again at once

    ops = Respawning()
    ok, lines = _restart(ops)
    assert not ok and START not in ops.calls
    assert [c[0] for c in ops.calls].count("terminate") == cp.END_ROUNDS
    assert lines[-1] == "  LEDBlinky.exe kept starting again after 3 rounds of ending it: not started again"


def test_not_running_starts_the_one_in_ledblinky_dir(quick, tmp_path):
    exe = tmp_path / "LEDBlinky.exe"
    exe.write_bytes(b"MZ")
    ops = BlinkyOps(running=())
    ok, lines = _restart(ops, Config(ledblinky_dir=str(tmp_path)))
    assert ok
    assert [c for c in ops.calls if c[0] == "start"] == [("start", str(exe), ("1",))]
    assert "  LEDBlinky was not running" in lines


def test_nothing_to_start_without_a_running_ledblinky_or_ledblinky_dir(quick, tmp_path):
    ops = BlinkyOps(running=())
    ok, lines = _restart(ops, Config(ledblinky_dir=str(tmp_path)))  # no LEDBlinky.exe there
    assert not ok and ops.calls == []
    assert "LEDBlinky.exe not found" in lines[0]


def test_flash_speeds_are_reset_while_nothing_drives_the_boards(quick, tmp_path):
    (tmp_path / "PacDrive32.dll").write_bytes(b"MZ")

    class Watched(BlinkyOps):
        def start(self, exe, args=()):
            if list(args) == ["1"]:
                assert quick and not self.pids("LEDBlinky.exe"), "reset first, with no LEDBlinky"
            super().start(exe, args)

    ok, lines = _restart(Watched(), Config(ledblinky_dir=str(tmp_path)))
    assert ok and quick == [tmp_path / "PacDrive32.dll"]
    assert "  button lights: 3 Ultimarc device(s), 2 LED board(s) reset" in lines


def test_no_dll_skips_the_flash_reset(quick, tmp_path):
    ok, lines = _restart(BlinkyOps(), Config(ledblinky_dir=str(tmp_path)))
    assert ok and quick == []
    assert "  no PacDrive32.dll in ledblinky_dir: flash speeds not reset" in lines


def test_hyperspin_is_brought_back_if_ledblinky_takes_the_front(quick):
    ops = BlinkyOps(front=200)
    ok, lines = _restart(ops)
    assert ok and ("activate", "HyperSpin.exe") in ops.calls
    assert "  LEDBlinky took the front, HyperSpin brought back: done" in lines
    behind = BlinkyOps(front=0)
    assert _restart(behind)[0] and ("activate", "HyperSpin.exe") not in behind.calls


def test_a_ledblinky_that_is_gone_after_its_start_fails(quick):
    ops = BlinkyOps(dies=True)
    ok, lines = _restart(ops)
    assert not ok and START in ops.calls
    assert lines[-1] == "  LEDBlinky was gone 0 s after it started"


def test_a_start_windows_refuses_fails(quick):
    class Refused(BlinkyOps):
        def start(self, exe, args=()):
            if list(args) == ["1"]:
                raise OSError("access denied")
            super().start(exe, args)

    ok, lines = _restart(Refused())
    assert not ok
    assert lines[-1] == f"  could not run {LEDBLINKY_EXE} 1: access denied"


# ── the command and its helper ───────────────────────────────────────────────

@pytest.fixture
def toolkit_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / ".spindoctor")
    notes = []
    monkeypatch.setattr(toolkit_screen, "note", lambda text, seconds=3.0, stop=None: notes.append(text))
    monkeypatch.setattr(cp, "hide_own_console", lambda: False)
    return SimpleNamespace(notes=notes, monkeypatch=monkeypatch, tmp=tmp_path)


def _fake_restart(toolkit_cli, ok):
    def restart(config, *, ops=None, log=None):
        log("restart-button-lights: Z:\\NoSuchCabinet\\LEDBlinky\\LEDBlinky.exe")
        log("  LEDBlinky is running again" if ok else "  LEDBlinky was gone 2 s after it started")
        return ok

    toolkit_cli.monkeypatch.setattr(cp, "restart_ledblinky", restart)


def test_command_shows_both_notes_and_logs(toolkit_cli):
    _fake_restart(toolkit_cli, True)
    result = CliRunner().invoke(cli, ["toolkit", "restart-button-lights"])
    assert result.exit_code == 0, result.output
    assert "LEDBlinky is running again" in result.output
    assert toolkit_cli.notes == ["Restarting button lights", "Button lights restarted"]
    log = (toolkit_cli.tmp / ".spindoctor" / "toolkit.log").read_text(encoding="utf-8")
    assert "restart-button-lights: " in log and "LEDBlinky is running again" in log


def test_the_first_note_stays_up_until_the_restart_is_done(toolkit_cli):
    seen, restarted = [], []

    def note(text, seconds=3.0, stop=None):
        if stop is not None:
            assert seconds > 60  # not gone after 3 s, and past the flash reset's own 60 s limit
            stop.wait(5)
        seen.append((text, bool(restarted), stop is not None and stop.is_set()))

    def restart(config, *, ops=None, log=None):
        restarted.append(True)
        return True

    toolkit_cli.monkeypatch.setattr(toolkit_screen, "note", note)
    toolkit_cli.monkeypatch.setattr(cp, "restart_ledblinky", restart)
    result = CliRunner().invoke(cli, ["toolkit", "restart-button-lights"])
    assert result.exit_code == 0, result.output
    # The first note ends only once the restart has returned, then the result shows.
    assert seen == [("Restarting button lights", True, True), ("Button lights restarted", True, False)]


def test_a_console_opened_for_the_command_is_hidden_and_hyperspin_brought_back(toolkit_cli):
    activated = []

    class Ops:
        def activate(self, name):
            activated.append(name)
            return True

    _fake_restart(toolkit_cli, True)
    toolkit_cli.monkeypatch.setattr(cp, "hide_own_console", lambda: True)
    toolkit_cli.monkeypatch.setattr(cp, "WindowsOps", Ops)
    result = CliRunner().invoke(cli, ["toolkit", "restart-button-lights", "--no-note"])
    assert result.exit_code == 0, result.output
    assert activated == ["HyperSpin.exe"]
    assert "hid this command's console, HyperSpin brought back: done" in result.output


@pytest.mark.parametrize("attached, ours", [
    (["spindoctor-cli.exe"], True),
    (["SpinDoctor-CLI.exe", "spindoctor-cli.exe"], True),   # a onefile EXE is two processes
    (["cmd.exe", "spindoctor-cli.exe"], False),             # typed in a shell: leave it
    (["powershell.exe", "spindoctor-cli.exe", "spindoctor-cli.exe"], False),
    ([], False),
])
def test_a_console_is_ours_only_when_nothing_else_shares_it(attached, ours):
    assert cp.console_is_ours(attached, "spindoctor-cli.exe") is ours


def test_hide_own_console_does_nothing_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert cp.hide_own_console() is False


def test_command_that_fails_says_so_and_exits_1(toolkit_cli):
    _fake_restart(toolkit_cli, False)
    result = CliRunner().invoke(cli, ["toolkit", "restart-button-lights"])
    assert result.exit_code == 1
    assert toolkit_cli.notes[-1] == "Button lights did not restart"


def test_no_note_shows_nothing(toolkit_cli):
    _fake_restart(toolkit_cli, True)
    result = CliRunner().invoke(cli, ["toolkit", "restart-button-lights", "--no-note"])
    assert result.exit_code == 0 and toolkit_cli.notes == []


def test_command_is_windows_only(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    result = CliRunner().invoke(cli, ["toolkit", "restart-button-lights"])
    assert result.exit_code == 1 and "Windows only" in result.output


def test_helper_starts_the_command_without_waiting(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\spindoctor.exe")
    helper = th.find("restart-button-lights")
    assert helper.name == "Restart Button Lights" and helper in th.WHEEL_HELPERS
    assert ('start "" %SPINDOCTOR_EXE% --run-tool spindoctor toolkit restart-button-lights\r\n'
            in helper.body())


# ── install, status, uninstall: like every other helper ─────────────────────

def test_install_status_and_uninstall_on_a_toolkit_wheel(cabinet, monkeypatch, tmp_path):  # noqa: F811 (the fixture)
    from pathlib import Path

    from spindoctor import health

    exe = tmp_path / "SpinDoctor" / "spindoctor.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))

    # Install: the .bat, the wheel entry, the PCLauncher section and the wheel art.
    result = _run("install-tools", "--tool", "restart-button-lights", "--add-to-system", "Toolkit", "--apply")
    assert result.exit_code == 0, result.output
    bat = cabinet["pcl"] / "Restart Button Lights.bat"
    body = bat.read_bytes().decode("utf-8")
    assert f'set SPINDOCTOR_EXE="{exe}"\r\n' in body
    assert 'start "" %SPINDOCTOR_EXE% --run-tool spindoctor toolkit restart-button-lights\r\n' in body
    assert _games(cabinet) == {"Restart Button Lights"}
    assert cabinet["module"].read_text(encoding="utf-8").count("[Restart Button Lights]") == 1
    art = cabinet["hs"] / "Media" / "Toolkit" / "Images" / "Wheel" / "Restart Button Lights.png"
    bundled = Path(th.__file__).parent / "assets" / "toolkit_restart-button-lights.png"
    assert art.read_bytes() == bundled.read_bytes()

    # Status: doctor's "SpinDoctor helpers" row, then the fix once the EXE it runs is gone.
    def toolkit_row():
        chk = health.check_refresh_helpers(config_mod.load_config())
        return next(c for c in chk.children if c.name == "Toolkit")

    assert toolkit_row().status == health.Status.OK and "1 helper(s)" in toolkit_row().detail
    exe.unlink()
    row = toolkit_row()
    assert row.status == health.Status.WARN
    assert row.fix == 'spindoctor install-tools --tool restart-button-lights --add-to-system "Toolkit" --apply'

    # Uninstall: all four go (the module INI with them, since nothing else was in it).
    result = _run("uninstall-tools", "--tool", "restart-button-lights", "--add-to-system", "Toolkit", "--apply")
    assert result.exit_code == 0, result.output
    assert not bat.exists() and not bat.with_suffix(".ini").exists()
    assert _games(cabinet) == set()
    module = cabinet["module"]
    assert not module.exists() or "[Restart Button Lights]" not in module.read_text(encoding="utf-8")
    assert not art.exists()


def _add_old_reset_helper(cabinet_paths):
    """Reset Button Lights as SpinDoctor 4.0 installed it, beside a wheel's own entry."""
    import shutil
    from pathlib import Path

    from spindoctor.database import GameEntry, HyperspinDatabase

    db = HyperspinDatabase("Toolkit", cabinet_paths["db"])
    db.load()
    for name in ("Reset Button Lights", "reset_button_lights"):
        db.upsert_game(GameEntry(name=name, description="Reset Button Lights", enabled="Yes"))
    db.save()
    cabinet_paths["pcl"].mkdir(parents=True, exist_ok=True)
    bat = cabinet_paths["pcl"] / "Reset Button Lights.bat"
    bat.write_bytes(b'@echo off\r\nstart "" spindoctor toolkit reset-button-lights\r\nexit\r\n')
    bat.with_suffix(".ini").write_bytes(b"[Settings]\r\nApplicationPath=" + str(bat).encode() + b"\r\n")
    cabinet_paths["module"].parent.mkdir(parents=True, exist_ok=True)
    cabinet_paths["module"].write_bytes(b"[reset_button_lights]\r\nApplication=own.exe\r\n"
                                  b"[Reset Button Lights]\r\nApplication=" + str(bat).encode() + b"\r\n")
    art = cabinet_paths["hs"] / "Media" / "Toolkit" / "Images" / "Wheel" / "Reset Button Lights.png"
    art.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(th.__file__).parent / "assets" / "toolkit_reset-button-lights.png", art)
    return bat, art


def _install(tool, command="install-tools"):
    result = _run(command, "--tool", tool, "--add-to-system", "Toolkit", "--apply")
    assert result.exit_code == 0, result.output


def test_installing_it_replaces_reset_button_lights_only(cabinet):  # noqa: F811 (the fixture)
    bat, art = _add_old_reset_helper(cabinet)
    # Another helper leaves the old one working.
    _install("refresh-all")
    assert "Reset Button Lights" in _games(cabinet) and bat.exists() and art.exists()
    assert b"[Reset Button Lights]" in cabinet["module"].read_bytes()
    # The old name installs the new helper; the wheel's own entry stays.
    _install("reset-button-lights")
    assert _games(cabinet) == {"Refresh All", "Restart Button Lights", "reset_button_lights"}
    assert not bat.exists() and not bat.with_suffix(".ini").exists() and not art.exists()
    module = cabinet["module"].read_bytes()
    assert b"[Reset Button Lights]" not in module and b"[reset_button_lights]\r\nApplication=own.exe" in module


def test_uninstalling_it_takes_an_old_reset_button_lights_too(cabinet):  # noqa: F811 (the fixture)
    bat, art = _add_old_reset_helper(cabinet)
    _install("restart-button-lights", "uninstall-tools")
    assert _games(cabinet) == {"reset_button_lights"}
    assert not bat.exists() and not art.exists()


def test_somebody_elses_reset_button_lights_stays(cabinet):  # noqa: F811 (the fixture)
    bat, art = _add_old_reset_helper(cabinet)
    bat.write_bytes(b"LEDBlinky.exe 14\r\n")
    for command in ("install-tools", "uninstall-tools"):
        _install("restart-button-lights", command)
        assert "Reset Button Lights" in _games(cabinet)
        assert bat.read_bytes() == b"LEDBlinky.exe 14\r\n" and art.exists()
        assert b"[Reset Button Lights]" in cabinet["module"].read_bytes()


def test_the_gui_checklist_and_install_list_offer_it():
    # The GUI's checklist is HELPERS (tests/test_install_tools_pick.py checks that);
    # a wheel helper, not one the Startup Script starts.
    assert "restart-button-lights" in [h.key for h in th.HELPERS]
    assert "restart-button-lights" in [h.key for h in th.WHEEL_HELPERS]
    result = CliRunner().invoke(cli, ["install-tools", "--help"])
    assert "restart-button-lights   → spindoctor toolkit restart-button-lights" in result.output


# ── Windows only: the real calls, reading only ──────────────────────────────

@pytest.mark.skipif(sys.platform != "win32", reason="Windows API")
def test_foreground_pid_reads_a_process_id():
    assert isinstance(cp.WindowsOps().foreground_pid(), int)
