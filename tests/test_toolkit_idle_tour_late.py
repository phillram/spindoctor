"""`toolkit idle-tour`: keys HyperSpin takes late, and the moment after a pause.

HyperSpin sometimes answers a key after the tour has stopped waiting for it,
most of all just after it got the front window back.  It doesn't always spin
by itself after such a key, so the tour goes on from the item the answer
brought up; a move that answers none of its own keys (a pad Windows doesn't
see) it leaves alone.  After a pause it presses nothing for 5 seconds.  The
fake HyperSpin is test_toolkit_idle_tour.py's.
"""
from __future__ import annotations

import pytest

from spindoctor import idle_tour as it
from tests.test_toolkit_idle_tour import (
    DOWN, EXIT, MAIN, _assert_safe, _drive, _in_console, _no_video_tour, _settings, _tour,
)
from tests.test_toolkit_idle_tour_return import _away, _keys, _leave, _menu_tour
from tests.test_toolkit_idle_tour_safety_net import (
    NET, WHEEL, _console_tour, _downs, _late_downs, _stand_still,
)

LATE = "HyperSpin answered a key late"


def _late(lines):
    return [line.split(f"{LATE}: ")[1] for line in lines if LATE in line]


def _due_down(tour, fake):
    """The tour is about to press Down on Game 1, as after a Down of its own,
    and HyperSpin's idle mode doesn't spin by itself from here on."""
    _stand_still(fake)
    tour.step_at = fake.now + 1000


# ── a late answer in a console ────────────────────────────────────────────────

@pytest.mark.parametrize("stall_minutes", [6, 0])
def test_a_late_second_down_no_longer_stops_the_tour(tmp_path, stall_minutes):
    # 2026-12-20 on a real cabinet: a Down showed nothing for 1.5 s and was
    # pressed again; HyperSpin took both, the second line came a moment after
    # the first, and the tour dropped its plan as if HyperSpin had moved on.
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=stall_minutes)
    _due_down(tour, fake)
    _late_downs(fake)
    _drive(tour, fake, 10)
    assert len(_downs(fake)) == 2 and fake.selection == "Game 3"
    # Game 2 was on screen for a fifth of a second: Game 3 is game 2.
    assert _late(lines) == ["Game 3 takes Game 2's place"] and tour.phase_count == 2
    _drive(tour, fake, 5 * 60)
    assert not any(NET in line for line in lines)     # it goes on by itself, net or no net
    gaps = [b.at - a.at for a, b in zip(_downs(fake)[1:], _downs(fake)[2:])]
    assert len(gaps) > 15 and max(gaps) < 25_000
    _assert_safe(fake, tour)


def test_answers_after_the_tour_gave_up_on_both_downs(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=0)
    _due_down(tour, fake)
    _late_downs(fake, 6000, 8500)                     # pressed 1.5 s apart: they show 4 s apart
    _drive(tour, fake, 6.5)
    assert "showed nothing new (2 pressed)" in lines[-1]
    _drive(tour, fake, 6)
    assert _late(lines) == ["Game 2 is on screen now", "Game 3 is on screen now"]
    assert tour.phase_count == 3 and len(_downs(fake)) == 2      # each was up for a while: both count
    _drive(tour, fake, 60)
    assert _downs(fake)[2].selection == "Game 3"


def test_the_replaced_games_video_hasnt_played(tmp_path):
    # Game 2 was never really shown: when it comes up again it plays.
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=0)
    fake.lists[WHEEL] = ["Game 1", "Game 2", "Game 3", "Game 2", "Game 3", "Game 4"]
    _due_down(tour, fake)
    _late_downs(fake)
    _drive(tour, fake, 60)
    games = [line.split(": game ")[1] for line in lines if ": game " in line]
    assert games[:5] == ["1 is Game 1", "2 is Game 2", "2 is Game 3", "3 is Game 2",
                         "4 is Game 3 (its video already played here: stepping on in 8 s)"]


def test_the_wheel_change_moves_to_the_item_that_came_late(tmp_path):
    # Game 2 is this wheel's last, so Exit was planned for the end of its video.
    tour, fake, lines = _console_tour(tmp_path, games_per_console=2, stall_minutes=0)
    _due_down(tour, fake)
    _late_downs(fake)
    _drive(tour, fake, 30)
    exits = [p for p in fake.presses if p.vk == EXIT]
    assert [p.selection for p in exits] == ["Game 3"] and fake.wheel == MAIN
    shown = _downs(fake)[1].at + 1700 + 80            # Game 3's line, and its 10.2 s video
    assert 10_200 - 1500 <= exits[0].at - shown <= 10_200
    _assert_safe(fake, tour)


# ── … and on the main menu ────────────────────────────────────────────────────

def test_a_step_back_answered_late_is_console_1(tmp_path):
    # Back on the main menu no Down takes in time, so the tour waits for the
    # console it left to play again; then the last Down shows after all.
    tour, fake, lines = _menu_tour(tmp_path, picks=[2])
    fake.drop = 3
    _leave(fake, "Atari 2600")
    while not any("no Down took" in line for line in lines):
        _drive(tour, fake, 0.25)
    fake.at(1000, lambda: (fake.select("Atari 5200"), _stand_still(fake)))
    _drive(tour, fake, 3)
    assert _keys(fake, 1) == [(DOWN, "Atari 2600")] * 3
    assert _late(lines) == ["Atari 5200 is on screen now"]
    assert "main menu: console 1 is Atari 5200" in lines[-1] and tour.phase_count == 1
    _assert_safe(fake, tour)


# ── a move that is no answer ──────────────────────────────────────────────────

def _pad(fake, name):
    """Someone moves the wheel with a pad Windows doesn't see."""
    fake.select(name)
    _stand_still(fake)


def test_a_pad_after_an_answered_down_is_left_alone(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=0)
    _due_down(tour, fake)
    _drive(tour, fake, 3)
    assert fake.selection == "Game 2" and tour.phase_count == 2      # answered at once
    _pad(fake, "Game 7")
    _drive(tour, fake, 10 * 60)
    assert len(fake.presses) == 1 and not _late(lines)


def test_a_pad_long_after_a_dropped_down_is_left_alone(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=0)
    _due_down(tour, fake)
    fake.ignore_keys = True
    _drive(tour, fake, 3)
    fake.ignore_keys = False
    assert len(_downs(fake)) == 2
    _drive(tour, fake, it.LATE_MS / 1000)
    _pad(fake, "Game 7")
    _drive(tour, fake, 10 * 60)
    assert len(fake.presses) == 2 and not _late(lines)


def test_a_late_line_after_someone_used_a_control_is_left_alone(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=0)
    _due_down(tour, fake)
    _late_downs(fake, 6000, 5000)
    fake.at(6000, fake.player)
    _drive(tour, fake, 10 * 60)
    assert fake.selection == "Game 3" and len(fake.presses) == 2 and not _late(lines)


def test_an_idle_spin_after_a_dropped_down_is_a_landing_not_an_answer(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, stall_minutes=0)
    _due_down(tour, fake)
    fake.ignore_keys = True
    _drive(tour, fake, 3)
    fake.next_spin = fake.now + 2500
    _drive(tour, fake, 9)
    assert tour.hs.landing_seq == 2 and tour.phase_count == 2 and not _late(lines)


# ── the moment after a pause ──────────────────────────────────────────────────

def test_a_change_due_during_a_pause_comes_5_seconds_after_it(tmp_path):
    tour, fake, lines = _console_tour(tmp_path, games_per_console=1)
    _stand_still(fake)                                # Game 1 (10 s) is the last: Exit as it ends
    assert tour.act_at is not None
    back = fake.now + 20_000
    _away(fake, 1, 20)
    _drive(tour, fake, 24.5)
    assert not fake.presses
    _drive(tour, fake, 3)
    assert _keys(fake)[0] == (EXIT, "Game 1") and 5000 <= fake.presses[0].at - back <= 6000


def test_a_change_waiting_for_a_landing_during_a_pause_comes_5_seconds_after_it(tmp_path):
    tour, fake, lines = _tour(tmp_path, _settings(games_per_console=1))
    _in_console(tour, fake, ["Combat", "Adventure"])  # Combat's length is unknown: Exit after the next landing
    fake.interval = 20_000
    _away(fake, 30, 42)                               # Adventure lands at 40 s
    _drive(tour, fake, 46.5)
    assert tour.hs.selection == "Adventure" and not fake.presses
    _drive(tour, fake, 4)
    assert _keys(fake)[0] == (EXIT, "Adventure")
    assert 47_000 <= fake.presses[0].at - 1_000_000 <= 49_500       # 5 s, then QuietMs
    _assert_safe(fake, tour)


def test_the_item_a_pause_ends_on_still_gets_its_down(tmp_path):
    tour, fake, lines = _no_video_tour(tmp_path, games_per_console=0)
    _in_console(tour, fake, ["Combat", "Adventure"])  # no videos: a Down after 8 s
    _away(fake, 17, 19)                               # Combat landed at 15 s
    _drive(tour, fake, 26)
    assert _keys(fake) == [(DOWN, "Combat")]
    assert 24_000 <= fake.presses[0].at - 1_000_000 <= 25_000       # due at 23 s, settled at 24 s
