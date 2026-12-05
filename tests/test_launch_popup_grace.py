"""``test`` and ``generate-media record``: a game's own start box gets a grace time.

Some games show a small dialog box as they start that their own starter
answers a moment later: on a real cabinet, a doujin game's engine opened
"ZG-Engine v2.3.5" and the game's starter script sent Enter to it two seconds
later.  Every small dialog-class window (``#32770``) failed the launch on the
first look, so ``record`` saved nothing ("Pop-up window appeared: 'ZG-Engine
v2.3.5'").  Such a box now gets ``test_popup_grace`` seconds (5): one that
goes while the game keeps running isn't counted; one that stays, or that goes
and takes the game with it, fails as before.

Driven by the launch tester's fake Windows (and the recorder tests' fake
ffmpeg), so no program is started and no screen is recorded.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import gamecapture, gametest, genmedia, media_scan
from spindoctor._win32 import ProcInfo, WinInfo
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet
from tests.test_gamecapture import Desktop, FakeSound, FakeTools

ALPHA = gametest.PlannedGame("NES", "Alpha", "Alpha (USA)", emulator="Nestopia")
TITLE = "ZG-Engine v2.3.5"                     # no error word in it
BOX = (4, TITLE, "#32770", 300, 150)           # 4 s after the launch: a second after the game's window
REASON = f"Pop-up window appeared: '{TITLE}'"


def _runner(tmp_path, *behaviours, **overrides):
    cfg = build_cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), list(behaviours))
    kw = dict(game_seconds=5, launch_timeout=20, close_timeout=5)
    kw.update(overrides)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    journal = gametest.Journal(run_dir / "journal.json", {"current": {}})
    return gametest.Runner(cfg, gametest.RunSettings(**kw), fake, run_dir, journal), fake


# ─── spindoctor test ──────────────────────────────────────────────────────────

def test_a_start_box_that_closes_in_2_seconds_passes(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(popup=BOX, popup_closes_after=2))
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("PASS", "Opened and ran normally")
    assert result.details == [
        f"A dialog box went away after 2 s while the game kept running (not counted): '{TITLE}'"]
    assert fake.pressed == [[0x1B]]                 # closed with its exit key, as usual


def test_a_start_box_that_stays_fails_once_its_grace_is_over(tmp_path):
    runner, _fake = _runner(tmp_path, GameBehaviour(popup=BOX))
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", REASON)
    # It was given its 5 seconds: seen 4 s after the launch, judged at 9 s.
    assert 9 <= result.seconds <= 12


def test_a_start_box_that_closes_but_takes_the_game_with_it_fails(tmp_path):
    # The emulator ends with the box; RocketLauncher's module still waits for it.
    runner, _fake = _runner(tmp_path, GameBehaviour(popup=BOX, popup_closes_after=2, popup_ends_game=True))
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", REASON)
    # RocketLauncher closes too, before the grace is over: the box is still the reason.
    runner, _fake = _runner(tmp_path / "b", GameBehaviour(popup=BOX, popup_closes_after=2, quits_after=7))
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", REASON)
    assert "Game closed by itself 4 seconds after it opened" in result.details


def test_without_a_grace_a_dialog_box_fails_at_once(tmp_path):
    runner, _fake = _runner(tmp_path, GameBehaviour(popup=BOX, popup_closes_after=2), popup_grace=0)
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", REASON)
    assert result.seconds <= 6


def test_a_box_answered_just_before_rocketlauncher_closes_is_not_the_reason(tmp_path):
    # A starter that sends Enter to the box and quits, which PCLauncher was
    # waiting for: RocketLauncher ends the same second, the game runs on.
    runner, fake = _runner(tmp_path, GameBehaviour(popup=BOX, popup_closes_after=2))

    def rl_quits(f):
        cur = f.current
        if cur and cur["rl"].returncode is None and cur.get("box") is None and cur["popup"]:
            f.remove(cur["rl"].pid)

    fake.on_sleep = rl_quits
    result = runner.launch(ALPHA)
    assert result.status == "FAIL" and result.reason != REASON
    assert REASON not in result.details
    assert f"A dialog box went away after 2 s while the game kept running (not counted): '{TITLE}'" in result.details


def test_error_words_and_crash_reports_get_no_grace(tmp_path):
    runner, _fake = _runner(tmp_path, GameBehaviour(popup=(4, "Error", "#32770", 300, 150),
                                                    popup_closes_after=2))
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", "Pop-up window appeared: 'Error'")
    assert result.seconds <= 6
    runner, _fake = _runner(tmp_path / "b", GameBehaviour(crash_after=4))
    assert runner.launch(ALPHA).reason == "The emulator crashed (Windows crash report appeared)"


def test_the_judging_waits_for_a_box_that_comes_up_just_before_it(tmp_path):
    # The game's window opens at 3 s and would be judged at 8 s; a box comes up at 7 s and goes at 9 s.
    runner, _fake = _runner(tmp_path, GameBehaviour(popup=(7, TITLE, "#32770", 300, 150), popup_closes_after=2))
    result = runner.launch(ALPHA)
    assert result.status == "PASS" and result.seconds >= 12
    # Still up when the grace is over: it fails.
    runner, _fake = _runner(tmp_path / "b", GameBehaviour(popup=(7, TITLE, "#32770", 300, 150)))
    assert runner.launch(ALPHA).reason == REASON


def test_a_game_that_keeps_opening_boxes_is_judged_one_grace_late_at_most(tmp_path):
    # A new box every 2 s from 4 s on, each gone 2 s later: the judging, due at 8 s, waits until 13 s.
    runner, fake = _runner(tmp_path, GameBehaviour())
    made = {"next": 4, "hwnd": 9000}

    def boxes(f):
        cur = f.current
        if not cur or cur["rl"].returncode is not None or not made["next"] <= f.t - cur["t0"] < 40:
            return
        made["next"] += 2
        made["hwnd"] += 1
        f.windows = [w for w in f.windows if w.cls != "#32770"]
        f.windows.insert(0, WinInfo(made["hwnd"], cur["emu"], TITLE, "#32770", 800, 450, 300, 150))

    fake.on_sleep = boxes
    result = runner.launch(ALPHA)
    assert result.status == "PASS" and 13 <= result.seconds <= 15
    assert sum("went away after 2 s" in d for d in result.details) == 3


# ─── LaunchWatch on its own ───────────────────────────────────────────────────

PROCS = [ProcInfo(1, 0, "explorer.exe"), ProcInfo(10, 1, "RocketLauncher.exe"), ProcInfo(20, 10, "game.exe")]
GAME = WinInfo(5, 20, "Game", "Game", 0, 0, 1920, 1080)
DIALOG = WinInfo(6, 20, TITLE, "#32770", 800, 450, 300, 150)


def _watch(**settings):
    return gametest.LaunchWatch(10, {1: "explorer.exe"}, gametest.RunSettings(**settings), (1920, 1080), [],
                                lambda pid: None)


def test_launch_watch_judges_a_box_when_its_grace_is_over():
    watch = _watch()
    obs = watch.update(PROCS, [GAME, DIALOG], now=100.0)
    assert (obs.error_windows, obs.popups, watch.pending) == ([], [DIALOG], [DIALOG])
    obs = watch.update(PROCS, [GAME], now=102.0)                  # gone, the game runs on
    assert (obs.error_windows, obs.popups, watch.pending) == ([], [], [DIALOG])
    obs = watch.update(PROCS, [GAME], now=105.0)
    assert (obs.error_windows, watch.pending, watch.answered) == ([], [], [(DIALOG, 2)])
    # One that stays.
    watch = _watch()
    watch.update(PROCS, [GAME, DIALOG], now=100.0)
    assert watch.update(PROCS, [GAME, DIALOG], now=104.0).error_windows == []
    assert watch.update(PROCS, [GAME, DIALOG], now=105.0).error_windows == [DIALOG]
    # One that went, and the game with it.
    watch = _watch()
    watch.update(PROCS, [GAME, DIALOG], now=100.0)
    obs = watch.update(PROCS[:2], [], now=105.0)
    assert obs.error_windows == [DIALOG] and watch.answered == []


def test_launch_watch_without_the_time_or_a_grace_fails_a_box_at_once():
    assert _watch().update(PROCS, [GAME, DIALOG]).error_windows == [DIALOG]
    assert _watch(popup_grace=0).update(PROCS, [GAME, DIALOG], now=100.0).error_windows == [DIALOG]


def test_the_grace_comes_from_the_config(tmp_path, home):
    cfg = build_cabinet(tmp_path)
    assert gametest.settings_from_config(cfg).popup_grace == 5
    cfg.test_popup_grace = 12
    assert gametest.settings_from_config(cfg).popup_grace == 12
    save_config(cfg)
    result = CliRunner().invoke(cli, ["config", "set", "test_popup_grace", "0"])
    assert result.exit_code == 0, result.output
    assert config_mod.load_config().test_popup_grace == 0
    result = CliRunner().invoke(cli, ["config", "set", "test_popup_grace", "500"])
    assert result.exit_code == 1 and "Out of range" in result.output


# ─── generate-media record ────────────────────────────────────────────────────

@pytest.fixture
def capture_home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", folder)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", folder / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", folder)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", folder / "media_imports")
    monkeypatch.setattr(FakeSound, "made", [])
    return folder


def _record(tmp_path, *behaviours, prepare=None, **capture):
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    fake = Desktop(Path(cfg.rocketlauncher_dir), list(behaviours))
    if prepare is not None:
        prepare(fake)
    FakeSound.clock = fake
    tools = FakeTools(fake)
    plan = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "NES")], count=1)
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    settings = gamecapture.CaptureSettings(**{"wait": 5, "settle": 10, "seconds": 20, **capture})
    results: list = []
    gamecapture.record(cfg, plan, settings, stage, fake, tools, sound_factory=FakeSound, cleanup="off",
                       on_result=lambda n, total, item, result, left: results.append(
                           (item.game, result.status, result.reason)))
    return fake, tools, stage, results


def test_record_keeps_a_game_whose_start_box_closes_in_2_seconds(tmp_path, capture_home):
    _fake, tools, stage, results = _record(tmp_path, GameBehaviour(popup=BOX, popup_closes_after=2))
    assert results == [("Alpha", "PASS", "Recorded 35 s, with sound")]
    assert [i.file for i in stage.items] == ["Media/NES/Video/Alpha.mp4"]
    assert len(tools.takes) == 1


def test_record_saves_nothing_for_a_start_box_that_stays_or_takes_the_game(tmp_path, capture_home):
    _fake, tools, stage, results = _record(tmp_path, GameBehaviour(popup=BOX))
    assert results == [("Alpha", "FAIL", f"Nothing saved: {REASON}")]
    assert stage.items == [] and tools.takes == []
    _fake, tools, stage, results = _record(
        tmp_path / "b", GameBehaviour(popup=BOX, popup_closes_after=2, popup_ends_game=True))
    assert results == [("Alpha", "FAIL", f"Nothing saved: {REASON}")]
    assert stage.items == []


def test_record_keys_wait_while_the_box_is_up_so_they_reach_the_game(tmp_path, capture_home):
    # The box comes up with the game's window (3 s) and goes at 5 s; the key is due at 4 s.
    seen: list = []

    def watch_keys(fake):
        real = fake.press_keys

        def press(vks, hold_ms):
            seen.append((list(vks), fake.t - fake.current["t0"], any(w.cls == "#32770" for w in fake.windows)))
            real(vks, hold_ms)

        fake.press_keys = press

    behaviour = GameBehaviour(popup=(3, TITLE, "#32770", 300, 150), popup_closes_after=2, exit_key_works=False)
    _fake, _tools, _stage, results = _record(tmp_path, behaviour, prepare=watch_keys,
                                             presses=gamecapture.parse_presses(["1:5"]))
    first = next(s for s in seen if s[0] == [ord("5")])
    assert first[1] >= 5 and first[2] is False      # after the box went, not into it
    assert results[0][1] == "PASS"


def test_a_box_that_comes_up_while_it_records_spoils_the_take(tmp_path, capture_home):
    # Recording runs from about 9 s to 29 s; the box is up from 15 s to 17 s.
    _fake, _tools, stage, results = _record(
        tmp_path, GameBehaviour(popup=(15, TITLE, "#32770", 300, 150), popup_closes_after=2))
    assert results == [("Alpha", "FAIL", f"Nothing saved: a dialog box came up while it was being recorded: "
                                         f"'{TITLE}'")]
    assert stage.items == []
