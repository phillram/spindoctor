"""``spindoctor test`` / ``generate-media record``: RocketLauncher closes by
itself while the game it started is still running.

A PCLauncher entry whose ``Application`` is a launcher (an AutoHotkey script
that runs the game and quits, a ``.bat``, a program that starts another and
ends) makes RocketLauncher wait for the launcher, not the game: it closes
after a few seconds and leaves the game running.  The game's parent has
exited by then, so a walk down from RocketLauncher through running processes
can't reach it.  The launch takes one last look a moment later, from every
process it saw RocketLauncher start, names what is still running, and closes
it.  Everything runs on the fake Windows: nothing is started.
"""
from __future__ import annotations

import os
from pathlib import Path

from spindoctor import gamecapture, gametest
from spindoctor._win32 import ProcInfo

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet

SANAE = gametest.PlannedGame("PC Games", "Doom", "Doom", emulator="PCLauncher")
ALPHA = gametest.PlannedGame("NES", "Alpha", "Alpha (USA)", emulator="Nestopia")
QUITS = dict(window_after=None, emulator="", quits_after=5)
REASON = ("RocketLauncher closed after 5 seconds, but Sanae.exe, which it started, is still "
          "running: RocketLauncher isn't waiting for the game (for PCLauncher, set "
          "AppWaitExe=Sanae.exe or FadeTitle)")


def _runner(tmp_path, behaviour, script, runner_class=gametest.Runner, **kw):
    cfg = build_cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), [behaviour])
    fake.on_sleep = lambda f: script(f, f.current, f.t - f.current["t0"]) if f.current else None
    settings = gametest.RunSettings(game_seconds=5, launch_timeout=20, close_timeout=5)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    journal = gametest.Journal(run_dir / "journal.json", {"current": {}})
    runner = runner_class(cfg, settings, fake, run_dir, journal, **kw)
    return runner, fake


def _names(fake):
    return {p.name for p in fake.list_processes()}


def _ahk_runs_sanae(f, cur, e):
    """``Run_Sanae.ahk``: AutoHotkey runs Sanae.exe and quits; RocketLauncher,
    waiting for AutoHotkey, closes the same second."""
    if e >= 2 and "t_ahk" not in cur:
        cur["t_ahk"] = f.add_proc("AutoHotkey.exe", cur["rl"].pid)
    if e >= 5 and "t_sanae" not in cur:
        cur["t_sanae"] = f.add_proc("Sanae.exe", cur["t_ahk"])
        f.remove(cur["t_ahk"])


# ─── the game a script started is found, named and closed ─────────────────────

def test_a_game_left_by_a_launcher_script_is_named_and_closed(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), _ahk_runs_sanae)
    result = runner.launch(SANAE)
    assert (result.status, result.reason) == ("FAIL", REASON)
    assert "SpinDoctor closed Sanae.exe" in result.details
    assert "Sanae.exe" in fake.terminated and "Sanae.exe" not in _names(fake)
    assert "AutoHotkey.exe" not in fake.terminated  # a helper, and long gone
    # The journal names it, so a recovery after a kill would close it too.
    assert "Sanae.exe" in [p["name"] for p in runner.journal.data["current"]["processes"]]


def test_recording_saves_nothing_and_says_why(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), _ahk_runs_sanae,
                           runner_class=gamecapture.CaptureRunner, capture=gamecapture.CaptureSettings(),
                           stage=None, states={}, tools=None)
    result = runner.launch(SANAE)
    assert (result.status, result.reason) == ("FAIL", f"Nothing saved: {REASON}")
    assert "Sanae.exe" not in _names(fake)


def test_a_game_that_restarts_itself_is_found_from_its_first_process(tmp_path):
    # Not PCLauncher: no AppWaitExe hint.
    def relaunch(f, cur, e):
        if e >= 2 and "t_first" not in cur:
            cur["t_first"] = f.add_proc("game.exe", cur["rl"].pid)
        if e >= 5 and "t_second" not in cur:
            cur["t_second"] = f.add_proc("game.exe", cur["t_first"])
            f.remove(cur["t_first"])

    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), relaunch)
    result = runner.launch(ALPHA)
    assert result.reason == ("RocketLauncher closed after 5 seconds, but game.exe, which it started, "
                             "is still running: RocketLauncher isn't waiting for the game")
    assert "game.exe" not in _names(fake)


def test_a_game_that_opened_before_rocketlauncher_closed(tmp_path):
    # The game's window was up, so this used to read "Game closed by itself".
    def launcher(f, cur, e):
        if e >= 2 and "t_launcher" not in cur:
            cur["t_launcher"] = f.add_proc("launcher.exe", cur["rl"].pid)
        if e >= 3 and "t_game" not in cur:
            cur["t_game"] = f.add_proc("game.exe", cur["t_launcher"])
            f.add_window(cur["t_game"], "The Game", "GameWnd", (0, 0, 1920, 1080))
        if e >= 6 and cur["t_launcher"] in f.procs:
            f.remove(cur["t_launcher"])

    runner, fake = _runner(tmp_path, GameBehaviour(window_after=None, emulator="", quits_after=6), launcher)
    result = runner.launch(ALPHA)
    assert result.reason.startswith("RocketLauncher closed after 6 seconds, but game.exe, which it started, "
                                    "is still running")
    assert "game.exe" not in _names(fake)


def test_the_module_in_the_log_says_it_is_pclauncher(tmp_path):
    log = "12:00:00:000 | RL | INFO | +0 | Main - Doom will use module: C:\\RL\\Modules\\PCLauncher\\PCLauncher.ahk\n"
    runner, _fake = _runner(tmp_path, GameBehaviour(log=log, **QUITS), _ahk_runs_sanae)
    item = gametest.PlannedGame("PC Games", "Doom", "Doom")  # an older plan: no emulator
    assert runner.launch(item).reason == REASON


def test_several_programs_are_named_and_helpers_left_alone(tmp_path):
    def several(f, cur, e):
        _ahk_runs_sanae(f, cur, e)
        if "t_sanae" in cur and "t_more" not in cur:
            cur["t_more"] = [f.add_proc(n, cur["t_ahk"]) for n in ("Updater.exe", "xpadder.exe")]

    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), several)
    result = runner.launch(SANAE)
    assert result.reason.startswith("RocketLauncher closed after 5 seconds, but Sanae.exe and Updater.exe, "
                                    "which it started, are still running")
    assert result.reason.endswith("(for PCLauncher, set AppWaitExe=Sanae.exe or FadeTitle)")
    assert "xpadder.exe" in _names(fake) and "xpadder.exe" not in fake.terminated


def test_one_it_cannot_close_is_said(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), _ahk_runs_sanae)
    terminate = fake.terminate
    fake.terminate = lambda pid: False if fake.procs.get(pid, ProcInfo(0, 0, "")).name == "Sanae.exe" else terminate(pid)
    result = runner.launch(SANAE)
    assert result.reason == REASON
    assert "SpinDoctor couldn't close Sanae.exe; close it by hand" in result.details


# ─── a launcher no poll saw: the PID RocketLauncher's log names ──────────────

def _quick_launcher(logged: bool):
    def script(f, cur, e):
        if e >= 5 and "t_sanae" not in cur:
            ahk = f.add_proc("AutoHotkey.exe", cur["rl"].pid)
            cur["t_sanae"] = f.add_proc("Sanae.exe", ahk)
            f.remove(ahk)  # gone before any poll saw it
            if logged:
                log = f.rl_dir / "RocketLauncher.log"
                log.write_text(
                    "12:00:00:780 | MD | INFO | +31 | PCLauncher - FadeTitle and AppWaitExe not set by user, "
                    f"but a PID for the primary application was found. Waiting for PID: {ahk}\n", encoding="utf-8")
                os.utime(log, (f.t, f.t))
    return script


def test_a_launcher_only_the_log_names_is_followed(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), _quick_launcher(logged=True))
    assert runner.launch(SANAE).reason == REASON
    assert "Sanae.exe" not in _names(fake)


def test_without_the_log_line_such_a_launcher_cant_be_followed(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), _quick_launcher(logged=False))
    assert runner.launch(SANAE).reason == "Game didn't start: RocketLauncher closed after 5 seconds"
    assert "Sanae.exe" in _names(fake)


def test_waited_pids_reads_pclaunchers_lines():
    text = ("14:54:00:780 | MD | INFO | +31 | PCLauncher - FadeTitle and AppWaitExe not set by user, but a PID "
            "for the primary application was found. Waiting for PID: 13868\n"
            "14:54:02:349 | MD | INFO | +0 | Window.Wait - Waiting for window \"ahk_pid 13868\"\n"
            "14:54:02:446 | MD | INFO | +110 | PCLauncher - Waiting for the Primary Application PID \"13868\" "
            "to close.\n")
    assert gametest.waited_pids(text) == [13868, 13868]
    assert gametest.waited_pids("Window.Wait - Waiting for window \"ahk_pid 13868\"") == []
    assert gametest.log_pids(text) == []


# ─── what is never taken ──────────────────────────────────────────────────────

def test_a_reused_pid_is_not_followed(tmp_path):
    # Windows gave the dead launcher's PID to another program, which started one of its own.
    def reused(f, cur, e):
        if e >= 2 and "t_ahk" not in cur:
            cur["t_ahk"] = f.add_proc("AutoHotkey.exe", cur["rl"].pid)
        if e >= 5 and "t_other" not in cur:
            f.remove(cur["t_ahk"])
            f.procs[cur["t_ahk"]] = ProcInfo(cur["t_ahk"], 100, "Notepad.exe")
            cur["t_other"] = f.add_proc("Other.exe", cur["t_ahk"])

    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), reused)
    assert runner.launch(SANAE).reason == "Game didn't start: RocketLauncher closed after 5 seconds"
    assert {"Notepad.exe", "Other.exe"} <= _names(fake) and fake.terminated == []


def test_a_running_program_the_log_names_is_not_followed(tmp_path):
    # Only a PID that has ended is followed from the log: a running one may be another program now.
    def named(f, cur, e):
        if e >= 5 and "t_other" not in cur:
            pid = f.add_proc("Notepad.exe", 100)
            cur["t_other"] = f.add_proc("Other.exe", pid)
            log = f.rl_dir / "RocketLauncher.log"
            log.write_text(f"12:00:00:000 | MD | INFO | +0 | PCLauncher - Waiting for PID: {pid}\n", encoding="utf-8")
            os.utime(log, (f.t, f.t))

    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), named)
    assert runner.launch(SANAE).reason == "Game didn't start: RocketLauncher closed after 5 seconds"
    assert {"Notepad.exe", "Other.exe"} <= _names(fake) and fake.terminated == []


def test_a_program_running_before_the_launch_is_never_taken(tmp_path):
    # Its own parent ended long ago, and Windows gave that PID to the launcher.
    cfg = build_cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), [GameBehaviour(**QUITS)])
    ahk_pid = fake.next_pid + 14  # the fake hands out PIDs 7 apart: the keeper, RocketLauncher, AutoHotkey
    keeper = fake.add_proc("Keeper.exe", ahk_pid)
    fake.on_sleep = lambda f: _ahk_runs_sanae(f, f.current, f.t - f.current["t0"]) if f.current else None
    settings = gametest.RunSettings(game_seconds=5, launch_timeout=20, close_timeout=5)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    runner = gametest.Runner(cfg, settings, fake, run_dir, gametest.Journal(run_dir / "journal.json", {"current": {}}))
    assert runner.launch(SANAE).reason == REASON
    assert fake.current["t_ahk"] == ahk_pid and keeper in fake.procs
    assert fake.terminated == ["Sanae.exe"]


def test_a_normal_launch_owns_no_more_than_before(tmp_path):
    # A program whose parent quit before any poll saw it is not the game's: only a
    # RocketLauncher that closed by itself makes the launch look for those.
    def tool(f, cur, e):
        if e >= 1 and "t_ahk" not in cur:
            cur["t_ahk"] = f.add_proc("AutoHotkey.exe", cur["rl"].pid)
        if e >= 2 and "tool" not in cur:
            cur["tool"] = f.add_proc("tool.exe", cur["t_ahk"])
            f.remove(cur["t_ahk"])

    runner, fake = _runner(tmp_path, GameBehaviour(), tool)
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("PASS", "Opened and ran normally")
    assert "tool.exe" in _names(fake) and fake.terminated == []


def test_nothing_left_keeps_the_old_reasons(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(**QUITS), lambda f, cur, e: None)
    result = runner.launch(SANAE)
    assert result.reason == "Game didn't start: RocketLauncher closed after 5 seconds"
    assert not any(d.startswith("SpinDoctor closed") for d in result.details)
    runner, fake = _runner(tmp_path / "b", GameBehaviour(window_after=2, quits_after=6), lambda f, cur, e: None)
    assert runner.launch(ALPHA).reason == "Game closed by itself 4 seconds after it opened"
