"""`toolkit idle-tour`: the safety net (``StallMinutes``).

HyperSpin doesn't always spin by itself after a key sent by a program, so a
tour that has let go of its plan (a key HyperSpin dropped or took far too
late, a log line it never wrote) would leave the wheel on one item until
someone used a control.  After ``StallMinutes`` with nothing moving the tour
presses Down once.  The fake HyperSpin is test_toolkit_idle_tour.py's.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor import idle_tour as it
from spindoctor.cli import cli
from tests.test_toolkit_idle_tour import (
    DOWN, MAIN, FakeHyperSpin, _assert_safe, _call, _drive, _flv, _line, _settings, _tour,
)

WHEEL = "GCE Vectrex"
GAMES = [f"Game {i}" for i in range(1, 9)]
MINUTE = 60_000
NET = "nothing has moved"


def _hs_settings(time=300, extra=""):
    return f"[AttractMode]\r\nActive=true\r\nTime={time}\r\n[LEDBlinky]\r\nActive=true\r\n{extra}"


def _tour_with(tmp_path, tour_settings, **fake_kw):
    """As ``_tour``, but *fake_kw* may set HyperSpin's own settings."""
    fake = FakeHyperSpin(tmp_path / "HyperSpin", **fake_kw)
    lines = []
    tour = it.Tour(tour_settings, fake, lines.append, "")
    tour.attach(fake.hyperspin_pid())
    return tour, fake, lines


def _console_tour(tmp_path, *, time=300, extra="", videos=10, **settings):
    """A tour in a console whose games have *videos*-second videos, just after
    an idle spin has landed on Game 1.  HyperSpin doesn't spin after the
    tour's own Down, as on a real cabinet."""
    base = dict(games_per_console=50, consoles_on_main_menu=50, no_video_seconds=8, stall_minutes=6)
    base.update(settings)
    tour, fake, lines = _tour_with(tmp_path, _settings(**base), consoles=("Atari 2600", WHEEL),
                                   databases=("Atari 2600", WHEEL), settings=_hs_settings(time, extra))
    for i, game in enumerate(GAMES):
        # Lengths differ a little, so no two videos are the same file.
        fake.video(WHEEL, game, videos + i / 10)
    fake.lists[WHEEL] = list(GAMES)
    fake.down_spins = False
    fake.load(WHEEL, "Game 0")
    fake.next_spin = fake.now + 1000
    _drive(tour, fake, 7)
    assert fake.selection == "Game 1" and tour.phase_count == 1
    return tour, fake, lines


def _stand_still(fake):
    """HyperSpin's idle mode doesn't spin by itself from here on."""
    fake.next_spin = fake.now + 10 ** 12


def _downs(fake):
    return [p for p in fake.presses if p.vk == DOWN]


def _late_downs(fake, first_ms=3000, second_ms=1700):
    """HyperSpin is busy: it takes the tour's next two Downs, and each shows
    in its log only after *first_ms* / *second_ms*."""
    press, delays = fake.press, [first_ms, second_ms]

    def late(vk, hold_ms):
        if vk != DOWN or not delays:
            return press(vk, hold_ms)
        wait = delays.pop(0)
        fake.ignore_keys = True
        press(vk, hold_ms)
        fake.ignore_keys = False

        def show():
            fake.select(fake._next_name())
            _stand_still(fake)
        fake.at(wait, show)
    fake.press = late


# ── the freeze it is for ──────────────────────────────────────────────────────

@pytest.mark.parametrize("stall_minutes", [6, 0])
def test_a_down_answered_far_too_late_doesnt_leave_the_wheel_standing_still(tmp_path, stall_minutes):
    # A Down showed nothing for 1.5 s and was pressed again; HyperSpin took
    # both, but the second line comes too long after the key to be taken for
    # its answer (test_toolkit_idle_tour_late.py), and the tour drops its plan.
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=stall_minutes)
    _stand_still(fake)
    fake.video(WHEEL, "Game 1", 10)
    tour.step_at = fake.now + 1000                    # as after a Down of its own
    _late_downs(fake, second_ms=it.LATE_MS + 1500)
    _drive(tour, fake, 20)
    assert len(_downs(fake)) == 2 and fake.selection == "Game 3"
    assert tour.step_at is None and tour.act_at is None      # no plan left
    _drive(tour, fake, 5 * 60)
    assert len(_downs(fake)) == 2                     # not before StallMinutes
    _drive(tour, fake, 60 * 60)
    if not stall_minutes:
        assert len(_downs(fake)) == 2 and fake.selection == "Game 3"    # stood still for good
        assert not any(NET in line for line in lines)
        return
    assert sum(NET in line for line in lines) == 1    # once was enough: the tour goes on by itself
    assert f"nothing has moved in {WHEEL} for 6 min (on Game 3): Down" in "\n".join(lines)
    assert len(_downs(fake)) > 100
    _assert_safe(fake, tour)


def test_the_net_down_comes_stall_minutes_after_the_last_move(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _stand_still(fake)
    landed = fake.now
    _drive(tour, fake, 6 * 60 - 10)
    assert not fake.presses
    _drive(tour, fake, 20)
    assert len(_downs(fake)) == 1
    assert 6 * MINUTE - 6000 <= fake.presses[0].at - landed <= 6 * MINUTE + 1000
    assert fake.selection == "Game 2" and tour.phase_count == 2      # it counts like any other
    assert "Game 2" in lines[-1]


def test_a_down_hyperspin_drops_is_tried_again_after_another_stall_minutes(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _stand_still(fake)
    fake.ignore_keys = True
    _drive(tour, fake, 6 * 60 + 20)
    assert len(_downs(fake)) == 2                     # pressed twice, as any Down
    assert "showed nothing new" in lines[-1]
    _drive(tour, fake, 5 * 60)
    assert len(_downs(fake)) == 2
    fake.ignore_keys = False
    _drive(tour, fake, 80)
    assert sum(NET in line for line in lines) == 2
    assert [p.selection for p in _downs(fake)[2:4]] == ["Game 1", "Game 2"]    # and on from there


def test_a_spin_whose_end_was_never_logged_is_stepped_past(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _stand_still(fake)
    fake.write(_call("5"))                            # a spin starts, and nothing more is logged
    _drive(tour, fake, 5)
    assert tour.hs.spinning
    _drive(tour, fake, 6 * 60 + 5)
    assert not tour.hs.spinning and fake.selection == "Game 2"


def test_on_the_main_menu_it_steps_on_and_opens_a_console_again(tmp_path):
    tour, fake, lines = _tour(tmp_path, _settings(games_per_console=2, consoles_on_main_menu=2,
                                                  no_video_seconds=8, stall_minutes=6),
                              consoles=("Atari 2600", "Sega Genesis"))
    for name in ("Atari 2600", "Sega Genesis"):
        fake.video(MAIN, name, 12 + len(name))
    fake.next_spin = fake.now + 1000
    _drive(tour, fake, 8)
    assert fake.wheel == MAIN and tour.phase_count == 1
    _stand_still(fake)
    _drive(tour, fake, 6 * 60 + 5)
    assert f"{NET} in the main menu for 6 min (on Atari 2600): Down" in "\n".join(lines)
    _drive(tour, fake, 40)
    assert any(line.startswith("idle-tour: opened Sega Genesis") for line in lines)
    _assert_safe(fake, tour)


def test_a_wheel_that_changed_by_itself_and_then_stands_still(tmp_path):
    # Its count starts at the next idle spin; with none, at the net's Down.
    tour, fake, lines = _console_tour(tmp_path)
    fake.load("Atari 2600", "Combat")
    _stand_still(fake)
    _drive(tour, fake, 5)
    assert tour.phase_start is None
    _drive(tour, fake, 6 * 60)
    assert [p.selection for p in _downs(fake)] == ["Combat"]
    assert tour.phase_start is not None and tour.phase_count == 1


# ── when it stays out of the way ──────────────────────────────────────────────

def test_a_long_video_plays_to_its_end(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, videos=9 * 60)
    fake.next_spin = fake.now + 9 * MINUTE            # HyperSpin spins as the video ends
    _drive(tour, fake, 40 * 60)
    assert not fake.presses and not any(NET in line for line in lines)
    _stand_still(fake)                                # and when it doesn't: just after the end
    shown = tour.hs.selection_tick
    seconds = tour.video_seconds(WHEEL, fake.selection)
    _drive(tour, fake, 20 * 60)
    assert 5000 <= _downs(fake)[0].at - shown - seconds * 1000 <= 6500


def test_an_ordinary_tour_never_needs_it(tmp_path):
    tour, fake, lines = _tour(tmp_path, _settings(stall_minutes=6))
    _drive(tour, fake, 3 * 60 * 60)
    assert len(fake.presses) > 50
    assert not any(NET in line for line in lines)


def test_a_pause_is_not_time_standing_still(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _stand_still(fake)
    _drive(tour, fake, 3 * 60)
    front, fake.front = fake.front, (999, "Notepad")
    _drive(tour, fake, 30 * 60)                       # another window in front
    fake.front = front
    _drive(tour, fake, 2.5 * 60)
    assert not fake.presses
    _drive(tour, fake, 60)
    assert _downs(fake)[0].selection == "Game 1"


def test_a_spin_during_a_pause_starts_the_time_again(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _drive(tour, fake, 1)
    front, fake.front = fake.front, (999, "Notepad")
    fake.next_spin = fake.now + MINUTE
    _drive(tour, fake, 66)
    _stand_still(fake)
    _drive(tour, fake, 10 * 60)
    fake.front = front
    _drive(tour, fake, 5.5 * 60)
    assert not fake.presses
    _drive(tour, fake, 60)
    assert _downs(fake)[0].selection == "Game 2"


def test_nothing_is_pressed_once_someone_used_a_control(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _stand_still(fake)
    _drive(tour, fake, 5 * 60)
    fake.player()
    _drive(tour, fake, 60 * 60)
    assert not fake.presses


def test_not_before_hyperspins_idle_mode_has_started(tmp_path):
    tour, fake, lines = _tour(tmp_path, _settings(stall_minutes=6))
    _stand_still(fake)
    _drive(tour, fake, 60 * 60)
    assert not fake.presses


def test_not_after_the_tour_limit_or_a_suspended_tour(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _stand_still(fake)
    tour.limit_reached = True
    _drive(tour, fake, 20 * 60)
    tour.limit_reached, tour.suspended = False, True
    _drive(tour, fake, 20 * 60)
    assert not fake.presses


def test_not_with_a_joystick_hyperspin_reads_itself(tmp_path):
    # Windows doesn't see it, so an exit menu a player opened can't be ruled out.
    tour, fake, lines = _console_tour(tmp_path, extra="[P1 Joystick]\r\nEnabled=true\r\n")
    assert tour.joystick and tour.stall_wait() == 0
    _stand_still(fake)
    _drive(tour, fake, 60 * 60)
    assert not fake.presses
    assert any(line.startswith("safety net: off, as HyperSpin reads") for line in tour.self_test())


def test_no_down_when_the_log_doesnt_show_where_hyperspin_is(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    fake.write(_line(f"{MAIN} wheel loaded successfully"))      # and no selection line
    _stand_still(fake)
    _drive(tour, fake, 13 * 60)
    assert not fake.presses
    assert sum("doesn't show where HyperSpin is: no Down" in line for line in lines) == 2


@pytest.mark.parametrize("time, stall_minutes, want", [
    (300, 6, 360), (600, 6, 660), (300, 10, 600), (0, 6, 360), ("", 0.5, 60), (300, 0, 0)])
def test_never_sooner_than_a_minute_after_hyperspins_own_idle_time(tmp_path, time, stall_minutes, want):
    tour, _fake, _lines = _tour_with(tmp_path, _settings(stall_minutes=stall_minutes),
                                     settings=_hs_settings(time))
    assert tour.stall_wait() == want


def test_a_long_idle_time_is_waited_out(tmp_path):
    # NoVideoSeconds=0 leaves items with no video to HyperSpin, which spins
    # after its whole idle Time: 10 minutes here, more than StallMinutes.
    tour, fake, lines = _console_tour(tmp_path, time=600, no_video_seconds=0)
    fake.lists[WHEEL] = ["No video 1", "No video 2"]
    fake.interval = 10 * MINUTE
    fake.next_spin = fake.now + 1000
    _drive(tour, fake, 45 * 60)
    assert not fake.presses and tour.phase_count >= 5


# ── the setting ───────────────────────────────────────────────────────────────

def test_stall_minutes_in_the_settings_file(tmp_path):
    path = tmp_path / it.SETTINGS_FILE
    path.write_bytes(it.DEFAULT_SETTINGS_TEXT.encode("utf-8"))
    assert it.read_settings(path).stall_minutes == it.Settings().stall_minutes == 6
    assert ", Down once nothing has moved for 6 min, 4 wheel(s) skipped," in it.Settings().summary()
    assert NET not in it.Settings(stall_minutes=0).summary()
    for text, want in (("", 6), ("StallMinutes=0\n", 0), ("stallminutes=7.5\n", 7.5),
                       ("StallMinutes=-1\n", 6), ("StallMinutes=x\n", 6)):
        path.write_text(f"[IdleTour]\n{text}", encoding="utf-8")
        assert it.read_settings(path).stall_minutes == want, text


def test_the_settings_command_adds_it_to_an_older_file(tmp_path):
    # A settings file from before StallMinutes is kept on a reinstall.
    path = tmp_path / it.SETTINGS_FILE
    path.write_bytes(b"[IdleTour]\r\nGamesPerConsole=10\r\n; mine\r\n")

    def run(*args):
        return CliRunner().invoke(cli, ["toolkit", "idle-tour-settings", "--settings", str(path), *args])
    assert "StallMinutes" in run().output
    assert run("--stall-minutes", "0").exit_code == 0
    assert path.read_bytes() == b"[IdleTour]\r\nGamesPerConsole=10\r\n; mine\r\nStallMinutes=0\r\n"
    for bad in ("-1", "2000", "x"):
        assert run("--stall-minutes", bad).exit_code != 0
    assert it.read_settings(path).stall_minutes == 0


def test_the_self_test_says_how_long_it_waits(tmp_path):
    tour, _fake, _lines = _tour_with(tmp_path, _settings(stall_minutes=6), settings=_hs_settings(600))
    assert "safety net: Down once nothing has moved for 11 min" in tour.self_test()
    tour.s = tour.s._replace(stall_minutes=0)
    assert "safety net: off (StallMinutes=0)" in tour.self_test()


def test_an_flv_length_counts_too(tmp_path):
    tour, fake, lines = _console_tour(tmp_path)
    _flv(fake.folder / "Media" / WHEEL / "Video" / "Game 1.flv", 8 * 60)
    _stand_still(fake)
    _drive(tour, fake, 7.5 * 60)
    assert not fake.presses
    _drive(tour, fake, 60)
    assert _downs(fake)[0].selection == "Game 1"
