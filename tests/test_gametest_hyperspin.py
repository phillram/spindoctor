"""``spindoctor test --with-hyperspin``: HyperSpin's startup, intro skip and exit.

A fake HyperSpin (:class:`tests.gametest_helpers.HyperSpinBehaviour`) writes
``log.txt`` as the real one does and reacts to the keys SpinDoctor sends, so
each test checks the PowerShell tester's verdict for one startup.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from spindoctor import _testrun, gametest, gametest_hyperspin

from tests.gametest_helpers import (
    WORKER_PID, FakeWindows, GameBehaviour, HyperSpinBehaviour, build_cabinet,
)


def _start(tmp_path, hs=None, **overrides):
    cfg = build_cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), hyperspin=hs or HyperSpinBehaviour())
    kw = dict(hyperspin_timeout=60)
    kw.update(overrides)
    settings = gametest.RunSettings(**kw)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    journal = gametest.Journal(run_dir / "journal.json", {})
    return cfg, fake, settings, run_dir, journal


def test_the_intro_is_skipped_and_the_main_menu_loads(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "PASS"
    assert res["reason"].startswith("HyperSpin opened and loaded the Main Menu in ")
    assert res["reason"].endswith(" seconds (intro video skipped)")
    assert fake.typed == [[0x20]]
    assert (run_dir / res["screenshot"]).is_file()
    assert "wheel loaded successfully" in (run_dir / "HyperSpin log.txt").read_text(encoding="utf-8")
    entry = journal.data["hyperspin"]
    assert entry["started_by_us"] and entry["pid"] == fake.hs["proc"].pid and entry["started"]


def test_play_intro_sends_no_key(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path, HyperSpinBehaviour(intro_seconds=8))
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal, play_intro=True)
    assert res["status"] == "PASS" and "intro" not in res["reason"]
    assert fake.typed == []


def test_hyperspin_ignoring_the_key_is_noted(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(
        tmp_path, HyperSpinBehaviour(intro_seconds=30, reacts_to_keys=False))
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "PASS"
    assert res["reason"].endswith("(HyperSpin ignored the key press meant to skip its intro video)")
    assert len(fake.typed) == 5


def test_an_error_dialog_fails_and_hyperspin_is_closed(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path, HyperSpinBehaviour(popup=(2, "Error")))
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert (res["status"], res["reason"]) == ("FAIL", "HyperSpin showed a pop-up: 'Error'")
    assert "HyperSpin.exe" in fake.terminated
    assert journal.data["hyperspin"] == {}


def test_not_loading_in_time_fails(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(
        tmp_path, HyperSpinBehaviour(intro_seconds=999, reacts_to_keys=False), hyperspin_timeout=20)
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["reason"].startswith("HyperSpin didn't finish loading the Main Menu within 20 seconds")
    assert res["status"] == "FAIL" and "HyperSpin.exe" in fake.terminated


def test_hyperspin_closing_by_itself_fails(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path, HyperSpinBehaviour(quits_after=2))
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert (res["status"], res["reason"]) == ("FAIL", "HyperSpin closed by itself 2 seconds after opening")


def test_log_errors_warn_unless_ignored(tmp_path):
    hs = HyperSpinBehaviour(intro=False, log_lines=("Error intializing joysticks",))
    cfg, fake, settings, run_dir, journal = _start(tmp_path, hs)
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "WARN" and res["reason"].endswith("but its log has 1 error line(s)")
    assert res["details"] == ["12:00:00 PM |  Error intializing joysticks"]
    cfg, fake, settings, run_dir, journal = _start(tmp_path / "b", hs, ignore_hyperspin_log=("joystick",))
    assert gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)["status"] == "PASS"


# HyperSpin 1.5 logs this at every start, whatever is plugged in (its own spelling).
_JOY_LINE = "Error intializing joysticks"
_HINT = ("'Error intializing joysticks' means HyperSpin's own joystick reader didn't start, "
         "so the {} controls in its Settings.ini won't work")


def _hyperspin_joysticks(cfg, text):
    (Path(cfg.hyperspin_dir) / "Settings" / "Settings.ini").write_text(text, encoding="utf-8")


def test_the_joystick_line_is_harmless_while_hyperspins_joysticks_are_off(tmp_path):
    hs = HyperSpinBehaviour(log_lines=(_JOY_LINE,))
    cfg, fake, settings, run_dir, journal = _start(tmp_path, hs)
    _hyperspin_joysticks(cfg, "[P1 Joystick]\nEnabled=false\nJoy=0\n\n[p2 joystick]\nEnabled = False\nJoy=1\n")
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert (res["status"], res["details"]) == ("PASS", [])
    assert res["reason"].endswith(" seconds (intro video skipped)")
    assert _JOY_LINE in (run_dir / "HyperSpin log.txt").read_text(encoding="utf-8")  # the saved log keeps it


def test_other_error_lines_still_warn_while_the_joysticks_are_off(tmp_path):
    hs = HyperSpinBehaviour(intro=False, log_lines=(_JOY_LINE, "Error loading theme"))
    cfg, fake, settings, run_dir, journal = _start(tmp_path, hs)
    _hyperspin_joysticks(cfg, "[P1 Joystick]\nEnabled=false\n[P2 Joystick]\nEnabled=false\n")
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "WARN" and res["reason"].endswith("but its log has 1 error line(s)")
    assert res["details"] == ["12:00:00 PM |  Error loading theme"]


def test_the_joystick_line_warns_with_a_hint_when_hyperspin_reads_a_joystick(tmp_path):
    hs = HyperSpinBehaviour(log_lines=(_JOY_LINE,))
    cfg, fake, settings, run_dir, journal = _start(tmp_path, hs)
    _hyperspin_joysticks(cfg, "[P1 Joystick]\nEnabled=true\n[P2 Joystick]\nEnabled=false\n")
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "WARN"
    assert res["details"] == [f"12:00:00 PM |  {_JOY_LINE}"]
    assert res["reason"].endswith("but its log has 1 error line(s) (intro video skipped). "
                                  + _HINT.format("[P1 Joystick]"))
    cfg, fake, settings, run_dir, journal = _start(tmp_path / "b", hs)
    _hyperspin_joysticks(cfg, "[P1 Joystick]\nEnabled=TRUE\n[P2 Joystick]\nEnabled=true\n")
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "WARN"
    assert res["reason"].endswith(_HINT.format("[P1 Joystick] and [P2 Joystick]"))


def test_the_joystick_line_warns_when_its_settings_are_unknown(tmp_path):
    # Only P1 is known to be off: the line stays, without a hint (nothing says a joystick is on).
    hs = HyperSpinBehaviour(intro=False, log_lines=(_JOY_LINE,))
    cfg, fake, settings, run_dir, journal = _start(tmp_path, hs)
    _hyperspin_joysticks(cfg, "[P1 Joystick]\nEnabled=false\n")
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res["status"] == "WARN" and res["reason"].endswith("but its log has 1 error line(s)")
    assert res["details"] == [f"12:00:00 PM |  {_JOY_LINE}"]


def test_joystick_settings_reads_hyperspins_settings_ini(tmp_path):
    assert gametest_hyperspin.joystick_settings(tmp_path) == {"P1 Joystick": "", "P2 Joystick": ""}
    (tmp_path / "Settings").mkdir()
    (tmp_path / "Settings" / "Settings.ini").write_text(
        "﻿[Main]\nEnabled=true\n[P1 JOYSTICK]\nENABLED=True\nEnabled=false\n[P2 Joystick]\nJoy=1\n",
        encoding="utf-8")
    assert gametest_hyperspin.joystick_settings(tmp_path) == {"P1 Joystick": "true", "P2 Joystick": ""}


def test_an_open_hyperspin_is_left_alone(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    fake.add_proc("HyperSpin.exe", 100)
    res = gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert res == {"status": "PASS", "reason": "HyperSpin was already open, so its startup was not tested",
                   "details": [], "screenshot": "", "seconds": 0}
    assert "hyperspin" not in journal.data and fake.launches == []


# ─── closing it ───────────────────────────────────────────────────────────────

# HyperSpin's [Main] as on a real cabinet, with its three exit settings to fill in.
_MAIN = ("[Main]\nMenu_Mode=multi\nEnable_Exit_Menu=true\nEnable_Exit={enable}\n"
         "Exit_Default={default}\nExit_Action={action}\nVersion=1.0.0.0\n")
_LEDBLINKY = "[LEDBlinky]\nActive=true\nPath=LEDBlinky\n"
_ESC, _ENTER, _SPACE = [0x1B], [0x0D], [0x20]


def _exit_settings(cfg, action="exit", enable="true", default="yes", more=""):
    hs_dir = Path(cfg.hyperspin_dir)
    (hs_dir / "Settings" / "Settings.ini").write_text(
        _MAIN.format(enable=enable, default=default, action=action) + more, encoding="utf-8")
    (hs_dir / "LEDBlinky").mkdir(exist_ok=True)
    (hs_dir / "LEDBlinky" / "LEDBlinky.exe").write_text("exe", encoding="utf-8")
    return [str(hs_dir / "LEDBlinky" / "LEDBlinky.exe"), "2"]


def test_closing_goes_through_the_exit_menu(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    _exit_settings(cfg, more=_LEDBLINKY)
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert gametest_hyperspin.close(cfg, fake, journal.data["hyperspin"]) == "exit menu"
    assert fake.typed == [_SPACE, _ESC, _ENTER]
    assert fake.hs["proc"].returncode is not None
    assert fake.closed_windows == []
    assert not any("LEDBlinky" in a[0] for a in fake.launches)  # HyperSpin's own exit tells it


def test_a_stuck_exit_menu_closes_the_window_and_tells_ledblinky(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path, HyperSpinBehaviour(intro=False))
    quit_ledblinky = _exit_settings(cfg, more=_LEDBLINKY)
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    fake.hyperspin.reacts_to_keys = False
    assert gametest_hyperspin.close(cfg, fake, journal.data["hyperspin"]) == "window"
    assert fake.typed == [_ESC, _ENTER]
    assert fake.closed_windows == [fake.hs["hwnd"]]
    assert fake.launches[-1] == quit_ledblinky


@pytest.mark.parametrize("action", ["shutdown", "Shutdown", "restart", "reboot", "logoff", "standby", "", "quit"],
                         ids=lambda action: action or "blank")
def test_an_exit_menu_that_does_more_than_quit_is_never_opened(tmp_path, action):
    # With Exit_Action=shutdown the menu's Yes turns the PC off: not one key is
    # sent to HyperSpin; its window is closed and LEDBlinky told the frontend quit.
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    quit_ledblinky = _exit_settings(cfg, action=action, more=_LEDBLINKY)
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert gametest_hyperspin.close(cfg, fake, journal.data["hyperspin"]) == "window"
    assert fake.typed == [_SPACE]  # the intro skip only: no Esc, no Enter
    assert fake.closed_windows == [fake.hs["hwnd"]]
    assert fake.hs["proc"].returncode is not None
    assert fake.launches[-1] == quit_ledblinky


@pytest.mark.parametrize("enable, default", [("false", "yes"), ("true", "no"), ("", "yes"), ("true", "")],
                         ids=["exit-not-allowed", "default-no", "no-enable-exit", "no-exit-default"])
def test_an_exit_menu_that_wouldnt_quit_is_not_opened(tmp_path, enable, default):
    # Enable_Exit=false: Esc does nothing and the Enter would open a wheel.
    # Exit_Default=no: the Enter would answer No.
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    _exit_settings(cfg, enable=enable, default=default)
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert gametest_hyperspin.close(cfg, fake, journal.data["hyperspin"]) == "window"
    assert fake.typed == [_SPACE]
    assert fake.hs["proc"].returncode is not None


def test_without_hyperspins_settings_its_window_is_closed(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    assert not (Path(cfg.hyperspin_dir) / "Settings" / "Settings.ini").exists()
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    assert gametest_hyperspin.close(cfg, fake, journal.data["hyperspin"]) == "window"
    assert fake.typed == [_SPACE]
    assert fake.closed_windows == [fake.hs["hwnd"]]


def test_a_hyperspin_ignoring_the_close_is_ended_without_a_key(tmp_path):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    quit_ledblinky = _exit_settings(cfg, action="shutdown", more=_LEDBLINKY)
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    fake.close_window = fake.closed_windows.append  # HyperSpin waiting on something ignores WM_CLOSE
    assert gametest_hyperspin.close(cfg, fake, journal.data["hyperspin"]) == "killed"
    assert fake.typed == [_SPACE]
    assert fake.terminated == ["HyperSpin.exe"]
    assert fake.hs["proc"].returncode is not None
    assert fake.launches[-1] == quit_ledblinky


@pytest.mark.parametrize("text, quits", [
    (_MAIN.format(enable="true", default="yes", action="exit"), True),
    ("\ufeff[MAIN]\r\nENABLE_EXIT = True\r\nexit_default=YES\r\nExit_Action= Exit \r\n", True),
    (_MAIN.format(enable="true", default="yes", action="shutdown"), False),
    (_MAIN.format(enable="false", default="yes", action="exit"), False),
    (_MAIN.format(enable="true", default="no", action="exit"), False),
    ("[Main]\nEnable_Exit=true\nExit_Default=yes\n", False),
    ("[Main]\nEnable_Exit=true\nExit_Default=yes\n[Sound]\nExit_Action=exit\n", False),
    ("", False),
], ids=["exit", "any-case", "shutdown", "exit-not-allowed", "default-no", "no-exit-action",
        "not-in-main", "empty"])
def test_exit_menu_quits_reads_hyperspins_main_settings(tmp_path, text, quits):
    assert gametest_hyperspin.exit_menu_quits(tmp_path) is False  # no Settings.ini
    (tmp_path / "Settings").mkdir()
    (tmp_path / "Settings" / "Settings.ini").write_bytes(text.encode("utf-8"))
    assert gametest_hyperspin.exit_menu_quits(tmp_path) is quits


def test_closing_hyperspin_that_is_gone(tmp_path):
    cfg, fake, _settings, _run_dir, _journal = _start(tmp_path)
    assert gametest_hyperspin.close(cfg, fake, {"pid": 99999}) == "gone"


# ─── in a whole run ───────────────────────────────────────────────────────────

def test_a_run_with_hyperspin_opens_judges_and_closes_it(tmp_path, home):
    cfg, fake, settings, _run_dir, _journal = _start(tmp_path)
    fake.behaviours = [GameBehaviour()]
    seen = []
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")])
    summary = gametest.run_plan(cfg, plan, settings, fake, with_hyperspin=True, on_hyperspin=seen.append)
    assert seen and seen[0]["status"] == "PASS"
    assert fake.hs["proc"].returncode is not None  # closed at the end
    info = gametest.read_run(summary.run_dir)
    assert info["hyperspin"]["status"] == "PASS"
    assert summary.counts["PASS"] == 1
    assert gametest.Journal.load(summary.run_dir / "journal.json").data["hyperspin"] == {}


def test_a_run_never_opens_an_exit_menu_that_shuts_the_pc_down(tmp_path, home):
    cfg, fake, settings, _run_dir, _journal = _start(tmp_path)
    _exit_settings(cfg, action="shutdown")
    fake.behaviours = [GameBehaviour()]
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")])
    summary = gametest.run_plan(cfg, plan, settings, fake, with_hyperspin=True)
    assert summary.counts["PASS"] == 1
    assert fake.typed == [_SPACE]
    assert fake.closed_windows == [fake.hs["hwnd"]]
    assert fake.hs["proc"].returncode is not None


def test_leave_hyperspin_open(tmp_path, home):
    cfg, fake, settings, _run_dir, _journal = _start(tmp_path)
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")])
    gametest.run_plan(cfg, plan, settings, fake, with_hyperspin=True, leave_hyperspin_open=True)
    assert fake.hs["proc"].returncode is None


def test_recover_closes_the_hyperspin_a_killed_run_opened(tmp_path, home):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    gametest._save_run(run_dir, {"started": "x", "finished": False})
    _testrun.set_active(run_dir, {"pid": WORKER_PID + 1})
    report = gametest.recover(cfg, fake)
    assert report.closed == ["HyperSpin.exe"]
    assert fake.hs["proc"].returncode is not None
    assert json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))["hyperspin"] == {}


def test_recover_never_opens_an_exit_menu_that_shuts_the_pc_down(tmp_path, home):
    cfg, fake, settings, run_dir, journal = _start(tmp_path)
    _exit_settings(cfg, action="shutdown")
    gametest_hyperspin.start_and_check(cfg, settings, fake, run_dir, journal)
    gametest._save_run(run_dir, {"started": "x", "finished": False})
    _testrun.set_active(run_dir, {"pid": WORKER_PID + 1})
    assert gametest.recover(cfg, fake).closed == ["HyperSpin.exe"]
    assert fake.typed == [_SPACE]
    assert fake.closed_windows == [fake.hs["hwnd"]]
    assert fake.hs["proc"].returncode is not None
