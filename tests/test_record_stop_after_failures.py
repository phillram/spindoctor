"""``generate-media record --stop-after-failures``: a run stops when games
keep not starting.

When the emulator fails for every game (a missing BIOS, a file it downloads on
a game's first start while the PC is offline, a broken module), each game ends
in "Game didn't start: RocketLauncher closed after 46 seconds", and the run
used to try every game left: on a real cabinet one ``--resume`` spent 2.5
hours on 175 such games with nothing to show.  Now it stops after a few in a
row, says why, and ``--resume`` carries on once the emulator is fixed.

Driven by the launch tester's fake Windows and the recorder tests' fake
ffmpeg, so no program is started and no screen is recorded.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import _testrun, clips, gamecapture, gametest, genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import GameBehaviour, build_cabinet
from tests.test_gamecapture import MOVING, Desktop, FakeSound, FakeTools

LOG = "13:05:01:123 | RL |    ERROR   | +0     | ScriptError - There was an error waiting for the window\n"


def not_starting() -> GameBehaviour:
    """RocketLauncher's module gives up on the emulator's window and closes."""
    return GameBehaviour(window_after=None, emulator="", quits_after=46, log=LOG)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The tester's fake cabinet: NES has Alpha, Bravo and Charlie to record
    (and Missing, which has no ROM); MAME has galaga and pacman."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    monkeypatch.setattr(FakeSound, "made", [])
    config = build_cabinet(tmp_path)
    config.output_dir = str(tmp_path / "out")
    return config


def _desktop(cfg, *behaviours, analyzes=()):
    fake = Desktop(Path(cfg.rocketlauncher_dir), list(behaviours))
    FakeSound.clock = fake
    return fake, FakeTools(fake, *analyzes)


def _plan(cfg, *systems):
    return gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, s) for s in systems or ("NES",)])


def _record(cfg, fake, tools, plan=None, stage=None, run_dir=None, **capture):
    plan = plan or _plan(cfg)
    stage = stage or genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    settings = gamecapture.CaptureSettings(**{"wait": 5, "settle": 10, "seconds": 20, **capture})
    results: list = []
    done = gamecapture.record(
        cfg, plan, settings, stage, fake, tools, run_dir=run_dir, sound_factory=FakeSound, cleanup="off",
        on_result=lambda n, total, item, result, left: results.append((item.game, result.status, result.reason)))
    return done, stage, results


def _flat(text: str) -> str:
    """*text* on one line, as Rich's wrapping doesn't matter here."""
    return " ".join(text.split())


# ─── the run ─────────────────────────────────────────────────────────────────

def test_games_in_a_row_that_dont_start_stop_the_run_and_say_why(cfg):
    fake, tools = _desktop(cfg, not_starting(), not_starting(), not_starting())
    done, stage, results = _record(cfg, fake, tools, stop_after_failures=2)
    assert [(g, s) for g, s, _r in results] == [("Alpha", "FAIL"), ("Bravo", "FAIL")]
    assert results[1][2].startswith("Nothing saved: Game didn't start: RocketLauncher closed after ")
    assert len(fake.launches) == 2 and not done.run.finished
    assert done.halted.startswith("2 games in a row didn't start, so the emulator may not be starting any "
                                  "game. The last, NES > Bravo: RocketLauncher closed after ")
    assert done.halted.endswith(" seconds. RocketLauncher said: ScriptError - There was an error waiting for "
                                "the window. Start one of them by hand to see what goes wrong, and fix that first")
    assert "Game didn't start" not in done.halted
    # Stopped cleanly: statistics back, nothing staged, and the run can be carried on.
    assert done.run.stats_restored and _testrun.active_run() is None and stage.items == []
    assert gamecapture.unfinished_run(cfg)[0] == done.run.run_dir


def test_a_stopped_run_carries_on_once_the_emulator_is_fixed(cfg):
    fake, tools = _desktop(cfg, not_starting(), not_starting())
    done, stage, _results = _record(cfg, fake, tools, stop_after_failures=2)
    run_dir, info = gamecapture.unfinished_run(cfg)
    settings = gamecapture.resumed_settings(info)
    assert settings.stop_after_failures == 2       # the run keeps its own
    plan = gamecapture.resumed_plan(cfg, run_dir, [genmedia.wheel_state(cfg, "NES")])
    again = genmedia.Stage.load(Path(info["stage"]))
    done, _s, results = _record(cfg, fake, tools, plan, again, run_dir, stop_after_failures=2)
    assert results == [("Charlie", "PASS", "Recorded 35 s, with sound")] and done.run.finished
    assert not done.halted and gamecapture.unfinished_run(cfg) is None


def test_a_game_that_opens_starts_the_count_again(cfg):
    fake, tools = _desktop(cfg, not_starting(), GameBehaviour(), not_starting())
    done, _stage, results = _record(cfg, fake, tools, stop_after_failures=2)
    assert [s for _g, s, _r in results] == ["FAIL", "PASS", "FAIL"]
    assert done.run.finished and not done.halted


def test_only_games_that_never_opened_count(cfg):
    """A game that opened doesn't count, whatever came of it: one that closed
    by itself, a black picture, a still only."""
    fake, tools = _desktop(cfg, GameBehaviour(quits_after=15), analyzes=[
        clips.Analysis(**dict(MOVING, black=34.0)), clips.Analysis(**dict(MOVING, frozen=34.0))])
    done, _stage, results = _record(cfg, fake, tools, stop_after_failures=1)
    assert [(s, r.split(":")[0]) for _g, s, r in results] == [
        ("FAIL", "Nothing saved"), ("FAIL", "Nothing saved"), ("WARN", "Still only")]
    assert "closed by itself" in results[0][2] and "black" in results[1][2]
    assert done.run.finished and not done.halted


def test_every_way_of_not_starting_counts(cfg):
    """Nothing opened, a pop-up before the game's window, a crash before it:
    each is a game that didn't start.  The count goes on across wheels."""
    fake, tools = _desktop(cfg, GameBehaviour(window_after=None, emulator=""),
                           GameBehaviour(window_after=None, popup=(4, "Error", "#32770", 400, 200)),
                           not_starting(),
                           GameBehaviour(window_after=None, crash_after=4))
    done, _stage, results = _record(cfg, fake, tools, _plan(cfg, "NES", "MAME"), stop_after_failures=4)
    reasons = [r for _g, _s, r in results]
    assert reasons[0].startswith("Nothing saved: Game didn't start: nothing opened within ")
    assert reasons[1] == "Nothing saved: Pop-up window appeared: 'Error'"
    assert reasons[2].startswith("Nothing saved: Game didn't start: RocketLauncher closed after ")
    assert reasons[3] == "Nothing saved: The emulator crashed (Windows crash report appeared)"
    assert [g for g, _s, _r in results] == ["Alpha", "Bravo", "Charlie", "galaga"]
    assert len(fake.launches) == 4 and not done.run.finished
    assert done.halted.startswith("4 games in a row didn't start")
    assert "The last, MAME > galaga: The emulator crashed (Windows crash report appeared). Start one" in done.halted


def test_zero_never_stops(cfg):
    fake, tools = _desktop(cfg, not_starting(), not_starting(), not_starting())
    done, _stage, results = _record(cfg, fake, tools, stop_after_failures=0)
    assert [s for _g, s, _r in results] == ["FAIL", "FAIL", "FAIL"]
    assert done.run.finished and not done.halted


def test_five_is_the_default_and_older_runs_get_it_too():
    assert gamecapture.CaptureSettings().stop_after_failures == 5
    assert gamecapture.resumed_settings({"capture": {"seconds": 20}}).stop_after_failures == 5
    assert gamecapture.resumed_settings({"capture": {"stop_after_failures": 0}}).stop_after_failures == 0


# ─── the command ─────────────────────────────────────────────────────────────

def _cli(*args):
    return CliRunner().invoke(cli, ["generate-media", "record", *args])


@pytest.fixture
def desktop(tmp_path, cfg, monkeypatch):
    """The whole command on the fake Windows."""
    from spindoctor import _loopback

    fake, tools = _desktop(cfg)
    save_config(cfg)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(gametest, "WindowsPlatform", lambda: fake)
    monkeypatch.setattr(clips, "find_tools", lambda config: tools)
    monkeypatch.setattr(_loopback, "LoopbackRecorder", FakeSound)
    return fake


def test_the_command_stops_says_why_and_resumes(desktop):
    fake = desktop
    fake.behaviours = [not_starting(), not_starting()]
    result = _cli("-s", "NES", "--wait", "5", "--seconds", "20", "--stop-after-failures", "2", "--apply", "--yes")
    out = _flat(result.output)
    assert result.exit_code == 0, result.output
    assert "0 recorded, 0 still only, 2 with nothing saved." in out and len(fake.launches) == 2
    assert ("Stopped early: 2 games in a row didn't start, so the emulator may not be starting any game. "
            "The last, NES > Bravo: RocketLauncher closed after ") in out
    assert ("RocketLauncher said: ScriptError - There was an error waiting for the window. Start one of them "
            "by hand to see what goes wrong, and fix that first. spindoctor generate-media record --resume "
            "--apply carries on. Nothing was made yet.") in out
    # The batch stays though it is empty, so --resume finds the run.
    out = _flat(_cli("--resume", "--apply", "--yes").output)
    assert "1 game(s) left" in out and "1 recorded, 0 still only, 2 with nothing saved." in out
    assert len(fake.launches) == 3 and "Stopped early" not in out and "1 file(s) made" in out


def test_any_early_stop_with_nothing_made_can_be_resumed(desktop):
    """Not only this stop: a run whose time ran out before it made anything
    said --resume carries on, then deleted the empty batch, so --resume found
    no run to carry on."""
    fake = desktop
    fake.behaviours = [GameBehaviour(window_after=None, emulator="")]     # waits out the launch timeout
    out = _flat(_cli("-s", "NES", "--wait", "5", "--seconds", "20", "--minutes", "1", "--apply", "--yes").output)
    assert "0 recorded, 0 still only, 1 with nothing saved." in out and len(fake.launches) == 1
    assert "Stopped early: the 1 minutes are up." in out and "Nothing was made yet." in out
    out = _flat(_cli("--resume", "--apply", "--yes").output)
    assert "Carrying on" in out and "2 game(s) left" in out and "2 file(s) made" in out


def test_the_command_tries_every_game_by_default_until_five_in_a_row(desktop):
    fake = desktop
    fake.behaviours = [not_starting(), not_starting(), not_starting()]
    out = _flat(_cli("-s", "NES", "--wait", "5", "--seconds", "20", "--apply", "--yes").output)
    assert "0 recorded, 0 still only, 3 with nothing saved." in out and len(fake.launches) == 3
    assert "Stopped early" not in out


def test_the_option_is_in_the_help():
    out = _flat(_cli("--help").output)
    assert "--stop-after-failures INTEGER RANGE Stop the run after this many games in a row didn't start" in out
    assert "(0 = never). --resume carries on. [default: 5; x>=0]" in out
    assert "so do 5 games in a row that didn't start (--stop-after-failures)" in out
