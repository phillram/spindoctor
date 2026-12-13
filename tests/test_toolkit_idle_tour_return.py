"""`toolkit idle-tour`: the step back on the main menu, pauses, RepeatSeconds.

Back on the main menu after a console, HyperSpin shows that console again
and would play its video a second time: the tour steps 2 to 4 places on at
once, to a random console it may open, by ``Main Menu.xml``'s order.  A
pause with nobody touching a control keeps the console's count and its
played videos.  A repeated video gets its Down after ``RepeatSeconds``.

These run against the fake HyperSpin of ``test_toolkit_idle_tour.py`` (a real
``log.txt``, real movie headers, a fake clock); :class:`MenuHyperSpin` gives
its main menu places, which Down and Up move between as HyperSpin's wheel
does.
"""
from __future__ import annotations

import random
import re

import pytest

from spindoctor import idle_tour as it
from spindoctor.config import Config
from tests.test_toolkit_idle_tour import (
    DOWN, EXIT, MAIN, START, UP, FakeHyperSpin, Press, _assert_safe, _at, _drive, _in_console, _line,
    _no_video_tour, _settings, _tour,
)
from tests.test_toolkit_idle_tour_repeats import _console, _repeat_tour

#: Main Menu.xml: "Hidden" is switched off (HyperSpin doesn't show it),
#: "Toolkit" is skipped and "No Database" has no database.
ORDER = ["MAME", "Atari 2600", "Atari 5200", "Hidden", "Atari 7800", "Toolkit", "Sega Genesis",
         "Sega CD", "No Database", "Sega Saturn", "Sega Dreamcast"]
SHOWN = [n for n in ORDER if n != "Hidden"]
#: The consoles of SHOWN the tour may open.
OPENS = {"MAME", "Atari 2600", "Atari 5200", "Atari 7800", "Sega Genesis", "Sega CD", "Sega Saturn",
         "Sega Dreamcast"}


def _main_menu_xml(folder, order, hidden=()):
    path = folder / "Databases" / MAIN / "Main Menu.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    off = ' enabled="False"'
    games = "".join('  <game name="%s"%s/>\r\n' % (n, off if n in hidden else "") for n in order)
    path.write_text('<?xml version="1.0"?>\r\n<menu>\r\n' + games + "</menu>\r\n", encoding="utf-8")
    return path


class MenuHyperSpin(FakeHyperSpin):
    """:class:`FakeHyperSpin` whose main menu shows *menu* in places, round a
    wheel that wraps.

    Down (Up) moves the selection one place on (back) *step_ms* after the
    press, as HyperSpin's wheel turns; a press while it turns, within
    *settle_ms* of the main menu loading, or one of the next *drop*, is
    dropped.  The main menu logs its selection once it has settled, and an
    idle spin there lands *spin_by* places on.  ``Main Menu.xml`` lists *xml*
    (``None``: there is none), *hidden* switched off.
    """

    def __init__(self, folder, *, menu=SHOWN, xml=ORDER, hidden=("Hidden",), **kw):
        self.menu = list(menu)
        self.step_ms, self.settle_ms = 800, 1000
        self.drop = 0
        self.spin_by = 1
        self.pos = 0
        self.settled_at = self.moving_until = 0
        names = set(menu) | set(xml or ())
        kw.setdefault("databases", sorted(n for n in names if n != "No Database"))
        super().__init__(folder, consoles=self.menu, **kw)
        if xml is not None:
            _main_menu_xml(folder, xml, hidden)

    def load(self, wheel, selection):
        if wheel != MAIN:
            super().load(wheel, selection)
            return
        self.wheel, self.pos = wheel, self.menu.index(selection)
        self.write(_line(f"{wheel} wheel loaded successfully"))
        self.settled_at = self.now + self.settle_ms
        self.next_spin = self.now + 10 ** 12           # no idle spin before it has settled

        def settled():
            if self.wheel == MAIN:
                self.select(selection)
                self.next_spin = self.now + self._plays(selection)
        self.at(self.settle_ms, settled)

    def _next_name(self):
        if self.wheel != MAIN:
            return super()._next_name()
        self.pos = (self.pos + self.spin_by) % len(self.menu)
        return self.menu[self.pos]

    def press(self, vk, hold_ms):
        if self.wheel != MAIN or vk not in (DOWN, UP):
            super().press(vk, hold_ms)
            return
        self.presses.append(Press(self.now, vk, hold_ms, self.wheel, self.selection, self.exit_menu,
                                  self.spinning))
        self.now += hold_ms
        self.last_input = self.now
        if self.ignore_keys or self.exit_menu or self.spinning:
            return
        if self.drop:
            self.drop -= 1
            return
        if self.now < max(self.settled_at, self.moving_until):
            return
        way = 1 if vk == DOWN else -1
        self.moving_until = self.now + self.step_ms
        self.next_spin = self.now + 10 ** 12

        def moved():
            self.pos = (self.pos + way) % len(self.menu)
            name = self.menu[self.pos]
            self.select(name)
            self.next_spin = self.now + self._plays(name)   # it spins again as that video ends
        self.at(self.step_ms, moved)


class Picks:
    """Stands in for ``random.Random``: :meth:`choice` and :meth:`randint`
    take *want* in turn (else the first on offer, the fewest); *offered* is
    what each call had to pick from."""

    def __init__(self, *want):
        self.want, self.offered = list(want), []

    def choice(self, seq):
        self.offered.append(list(seq))
        pick = self.want.pop(0) if self.want else seq[0]
        assert pick in seq, (pick, seq)
        return pick

    def randint(self, a, b):
        self.offered.append((a, b))
        pick = self.want.pop(0) if self.want else a
        assert a <= pick <= b, (pick, a, b)
        return pick


def _menu_tour(tmp_path, *, picks=(), rng=None, fake_kw=None, **kw):
    """The tour on :class:`MenuHyperSpin`: 1 console on the main menu, 1 game
    in a console, Toolkit skipped, no Down past items with no video, and the
    step back on the main menu at its defaults (2-4 places within 5 s)."""
    settings = dict(games_per_console=1, consoles_on_main_menu=1, return_spin_min=2, return_spin_max=4)
    settings.update(kw)
    fake = MenuHyperSpin(tmp_path / "HyperSpin", **(fake_kw or {}))
    lines = []
    tour = it.Tour(_settings(**settings), fake, lines.append, "", rng=rng or Picks(*picks))
    tour.attach(fake.hyperspin_pid())
    return tour, fake, lines


def _leave(fake, console):
    """HyperSpin's idle mode already running in *console*, on its intro (a
    5-second video); the next spin lands on game 1 (10 s) at 10 s, the tour's
    one game there, so it presses Exit as that video ends, at ~18.8 s.  The
    main menu is back ~0.9 s later and settled on *console* ~1 s after that."""
    fake.video(console, "Intro", 5)
    fake.video(console, f"{console} game 1", 10)
    fake.load(console, "Intro")


def _keys(fake, start=0):
    return [(p.vk, p.selection) for p in fake.presses[start:]]


def _stepped(lines, text):
    """The line saying how the step went: *text* with ``{s}`` for its seconds."""
    pattern = re.escape("idle-tour:   " + text).replace(re.escape("{s}"), r"\d+\.\d")
    return any(re.fullmatch(pattern, line) for line in lines)


def _away(fake, start_s, end_s):
    """HyperSpin isn't the front window from *start_s* to *end_s*, with nobody
    touching a control: its idle mode carries on."""
    front = fake.front
    fake.at(start_s * 1000, lambda: setattr(fake, "front", (1, "Notepad")))
    fake.at(end_s * 1000, lambda: setattr(fake, "front", front))


# ── the step back on the main menu ───────────────────────────────────────────

def test_back_on_the_main_menu_it_steps_off_the_console_it_left(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, picks=[2])
    fake.video(MAIN, "Atari 2600", 20)
    fake.video(MAIN, "Atari 7800", 20)
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 50)
    # The main menu comes back on Atari 2600: 2 places on, past Atari 5200, is
    # Atari 7800 (Toolkit, 3 places on, is skipped), console 1 on the main
    # menu, opened as its video ends.
    assert _keys(fake) == [(EXIT, "Atari 2600 game 1"), (DOWN, "Atari 2600"), (DOWN, "Atari 5200"),
                           (START, "Atari 7800")]
    assert tour.rng.offered == [[2, 4]]
    assert 18_500 <= _at(fake, 0) <= 19_100
    assert _at(fake, 2) - _at(fake, 0) < 4_000          # well within ReturnSpinMs of the Exit
    assert _stepped(lines, "stepped off Atari 2600: 2 x Down in {s} s")
    assert "idle-tour: main menu: console 1 is Atari 7800 (20 s): opening it as its video ends" in lines
    assert 40_500 <= _at(fake, 3) <= 42_500            # Atari 7800 shown at ~22.8 s, 20 s video
    assert fake.wheel == "Atari 7800"
    assert not any("plays again" in line for line in lines)
    _assert_safe(fake, tour)


def test_hidden_consoles_are_left_out_of_the_places(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    order = it.menu_order(fake.folder)
    assert order == SHOWN
    # Atari 5200: 2 places on is Toolkit (skipped; Hidden isn't shown, so it
    # isn't Atari 7800), 3 is Sega Genesis, 4 Sega CD.
    assert tour.plan_return("Atari 5200", order) == (3, "Sega Genesis")
    assert tour.rng.offered == [[3, 4]]
    fake.video(MAIN, "Sega Genesis", 20)
    _leave(fake, "Atari 5200")
    _drive(tour, fake, 30)
    assert _keys(fake) == [(EXIT, "Atari 5200 game 1"), (DOWN, "Atari 5200"), (DOWN, "Atari 7800"),
                           (DOWN, "Toolkit")]
    assert fake.selection == "Sega Genesis"
    assert _stepped(lines, "stepped off Atari 5200: 3 x Down in {s} s")
    assert "idle-tour: main menu: console 1 is Sega Genesis (20 s): opening it as its video ends" in lines
    _assert_safe(fake, tour)


def test_the_step_wraps_round_the_end_of_the_menu(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    _leave(fake, "Sega Saturn")
    _drive(tour, fake, 30)
    # Sega Saturn: 2 places on is MAME, at the top again.
    assert _keys(fake) == [(EXIT, "Sega Saturn game 1"), (DOWN, "Sega Saturn"), (DOWN, "Sega Dreamcast")]
    assert fake.selection == "MAME" and tour.rng.offered == [[2, 3, 4]]
    order = it.menu_order(fake.folder)
    assert tour.plan_return("Sega Dreamcast", order) == (2, "Atari 2600")
    assert tour.rng.offered[-1] == [2, 3, 4]
    assert tour.walk_dir == 1
    _assert_safe(fake, tour)


def test_with_none_in_reach_it_goes_to_the_next_one_it_may_open(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, return_spin_min=2, return_spin_max=2)
    order = it.menu_order(fake.folder)
    assert tour.plan_return("Atari 5200", order) == (1, "Atari 7800")    # 2 places on is Toolkit
    assert tour.plan_return("Sega CD", order) == (2, "Sega Saturn")       # past No Database
    # ReturnSpinMin=0 is 1; a minimum above the maximum is the maximum too.
    tour.s = tour.s._replace(return_spin_min=0, return_spin_max=1)
    assert tour.plan_return("MAME", order) == (1, "Atari 2600")
    assert tour.plan_return("Not On The Menu", order) == (0, "")
    assert tour.plan_return("MAME", ["MAME", "Atari 2600"]) == (0, "")   # too short to step on


def test_it_turns_round_when_skipped_consoles_fill_its_reach(tmp_path):
    tail = ["MAME", "Atari 2600", "Atari 5200", "Sega Genesis", "T1", "T2", "T3", "T4", "T5"]
    tour, fake, lines = _menu_tour(tmp_path, skip=("T1", "T2", "T3", "T4", "T5"),
                                   fake_kw=dict(menu=tail, xml=tail))
    fake.video(MAIN, "Atari 2600", 20)
    _leave(fake, "Sega Genesis")
    _drive(tour, fake, 30)
    # 1 to 4 places down are all skipped: it turns round, 2 places up, to Atari 2600.
    assert _keys(fake) == [(EXIT, "Sega Genesis game 1"), (UP, "Sega Genesis"), (UP, "Atari 5200")]
    assert fake.selection == "Atari 2600" and tour.rng.offered == [[-2, -3]]
    assert "idle-tour:   Sega Genesis is at an end of the main menu: the tour works its way up from here" in lines
    assert _stepped(lines, "stepped off Sega Genesis: 2 x Up in {s} s")
    assert "idle-tour: main menu: console 1 is Atari 2600 (20 s): opening it as its video ends" in lines
    _assert_safe(fake, tour)
    # From then on it walks up, round past the top, until that way is blocked too.
    order = it.menu_order(fake.folder)
    assert tour.walk_dir == -1
    assert tour.plan_return("Atari 2600", order) == (-1, "MAME")     # 2-4 up are T5, T4, T3
    assert tour.walk_dir == -1
    assert tour.plan_return("MAME", order) == (2, "Atari 5200")      # 1-4 up are all skipped
    assert tour.walk_dir == 1
    assert "idle-tour:   MAME is at an end of the main menu: the tour works its way down from here" in lines
    # Nothing it may open either way: no step.
    tour.s = tour.s._replace(skip=tuple(tail))
    assert tour.plan_return("MAME", order) == (0, "")


def test_return_spin_max_0_leaves_the_console_on_screen(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, return_spin_max=0)
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 30)
    assert _keys(fake) == [(EXIT, "Atari 2600 game 1")]
    assert fake.wheel == MAIN and fake.selection == "Atari 2600"
    assert not any("stepped off" in line or "plays again" in line for line in lines)
    assert tour.s.summary().endswith("; no step back on the main menu")


def test_a_dropped_press_is_pressed_again_three_times_at_most(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path / "a", picks=[2])
    fake.drop = 1
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 30)
    # No line within 1.2 s: HyperSpin dropped it, so once more.
    assert _keys(fake, 1) == [(DOWN, "Atari 2600"), (DOWN, "Atari 2600"), (DOWN, "Atari 5200")]
    assert 1_200 <= _at(fake, 2) - _at(fake, 1) <= 1_450
    assert fake.selection == "Atari 7800"
    assert _stepped(lines, "stepped off Atari 2600: 2 x Down in {s} s")
    # Three in a row with no line: the console's video plays again.
    tour, fake, lines = _menu_tour(tmp_path / "b", picks=[2])
    fake.drop = 3
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 30)
    assert _keys(fake, 1) == [(DOWN, "Atari 2600")] * 3
    assert "idle-tour:   no Down took on Atari 2600: its video plays again" in lines
    assert fake.selection == "Atari 2600"
    _assert_safe(fake, tour)


def test_every_press_of_the_step_comes_in_time(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, picks=[4], return_spin_ms=3500)
    _leave(fake, "Atari 5200")
    _drive(tour, fake, 30)
    # It aims 4 places on, for Sega CD, but only 2 steps fit in 3.5 s with no
    # new press in the last 0.8 s: it stops on Toolkit, which waits for the
    # next spin as a skipped console does.
    assert _keys(fake, 1) == [(DOWN, "Atari 5200"), (DOWN, "Atari 7800")]
    back = _at(fake, 0) + 80 + fake.delay        # the main menu's wheel line
    assert all(_at(fake, i) + 800 <= back + 100 + 3500 for i in (1, 2))
    assert fake.selection == "Toolkit"
    assert _stepped(lines, "stepped off Atari 5200: 2 x Down in {s} s (aimed for Sega CD, 4 down)")
    assert "idle-tour: main menu: console 1 is Toolkit (skipped, not opened)" in lines
    _assert_safe(fake, tour)


def test_when_hyperspins_order_differs_it_stops_at_the_first_console_it_may_open(tmp_path):
    shown = ["MAME", "Atari 2600", "Toolkit", "No Database", "Atari 5200", "Atari 7800", "Sega Genesis"]
    tour, fake, lines = _menu_tour(tmp_path, picks=[2], fake_kw=dict(menu=shown))
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 30)
    # By Main Menu.xml, 2 places on is Atari 7800; HyperSpin, its list not yet
    # reloaded, shows No Database there, so one more, to Atari 5200.
    assert _keys(fake, 1) == [(DOWN, "Atari 2600"), (DOWN, "Toolkit"), (DOWN, "No Database")]
    assert fake.selection == "Atari 5200"
    assert _stepped(lines, "stepped off Atari 2600: 3 x Down in {s} s (aimed for Atari 7800, 2 down)")
    _assert_safe(fake, tour)


def test_without_main_menu_xml_it_steps_a_random_count(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, picks=[2], fake_kw=dict(xml=None))
    assert it.menu_order(fake.folder) == []
    _leave(fake, "Atari 5200")
    _drive(tour, fake, 30)
    # 2 places on is Toolkit, which it may not open: one more, to Sega Genesis.
    assert _keys(fake, 1) == [(DOWN, "Atari 5200"), (DOWN, "Atari 7800"), (DOWN, "Toolkit")]
    assert fake.selection == "Sega Genesis" and tour.rng.offered == [(2, 4)]
    assert _stepped(lines, "stepped off Atari 5200: 3 x Down in {s} s "
                           "(2 at random: no console to aim for in Main Menu.xml)")
    _assert_safe(fake, tour)


def test_no_step_with_a_joystick_hyperspin_reads_itself(tmp_path):
    settings = "[AttractMode]\nActive=true\n[LEDBlinky]\nActive=true\n[P1 Joystick]\nEnabled=true\n"
    tour, fake, lines = _menu_tour(tmp_path, fake_kw=dict(settings=settings))
    assert tour.joystick == "P1 Joystick"
    assert any("presses no Down past items with no video and no step back on the main menu" in line
               for line in lines)
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 50)
    assert _keys(fake) == [(EXIT, "Atari 2600 game 2")]     # right after the next spin landed
    assert fake.wheel == MAIN and fake.selection == "Atari 2600"
    assert tour.rng.offered == []
    _assert_safe(fake, tour)


def test_an_idle_spin_during_the_step_takes_over(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, picks=[2])
    fake.plays[(MAIN, "Atari 5200")] = 1         # HyperSpin spins the moment the first Down lands
    fake.video(MAIN, "Atari 7800", 20)
    _leave(fake, "Atari 2600")
    _drive(tour, fake, 50)
    # The spin lands on Atari 7800, console 1, opened as its video ends.
    assert _keys(fake) == [(EXIT, "Atari 2600 game 1"), (DOWN, "Atari 2600"), (START, "Atari 7800")]
    assert not any("stepped off" in line for line in lines)
    assert "idle-tour: main menu: console 1 is Atari 7800 (20 s): opening it as its video ends" in lines
    _assert_safe(fake, tour)


def test_a_control_used_during_the_step_stops_it(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, picks=[4])
    _leave(fake, "Atari 5200")
    original = fake.press

    def press(vk, hold_ms):
        original(vk, hold_ms)
        if vk == DOWN:
            fake.at(300, fake.player)
    fake.press = press
    _drive(tour, fake, 60)
    # Nothing more until HyperSpin's idle mode starts again, counted from scratch.
    assert _keys(fake, 1) == [(DOWN, "Atari 5200")]
    assert not any("stepped off" in line or "plays again" in line for line in lines)
    assert tour.phase_start is None and tour.session_start is None


def test_a_long_tour_with_the_step_back_only_ever_presses_safely(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path, rng=random.Random(7), games_per_console=2,
                                   consoles_on_main_menu=2)
    fake.spin_by = 3
    for name in SHOWN[::2]:
        fake.video(MAIN, name, 12)
    _drive(tour, fake, 60 * 60)
    starts = [p.selection for p in fake.presses if p.vk == START]
    assert len(starts) >= 10 and set(starts) <= OPENS
    assert sum("stepped off" in line for line in lines) >= 10
    assert {p.vk for p in fake.presses} <= {START, EXIT, DOWN}
    assert not any("!!!" in line or "pausing" in line for line in lines)
    _assert_safe(fake, tour)


def test_menu_order_reads_main_menu_xml_without_the_hidden_entries(tmp_path):
    assert it.menu_order("") == [] and it.menu_order(tmp_path) == []
    path = _main_menu_xml(tmp_path, ["MAME", "Off", "Zero", "No", "Atari 2600"], hidden=("Off",))
    path.write_text(path.read_text(encoding="utf-8").replace('"Zero"', '"Zero" enabled="0"')
                    .replace('"No"', '"No" enabled="no"'), encoding="utf-8")
    assert it.menu_order(tmp_path) == ["MAME", "Atari 2600"]
    path.write_text("<menu><game name='MAME'", encoding="utf-8")          # cut short
    assert it.menu_order(tmp_path) == []


# ── pauses ───────────────────────────────────────────────────────────────────

def test_a_pause_with_nobody_touching_keeps_the_count(tmp_path):
    tour, fake, lines = _tour(tmp_path, _settings(games_per_console=4))
    fake.lists["Atari 2600"] = ["Combat", "Adventure", "Breakout", "Pac-Man"]
    for game in fake.lists["Atari 2600"]:
        fake.video("Atari 2600", game, 20)
    fake.video("Atari 2600", "Pitfall!", 9)
    fake.load("Atari 2600", "Pitfall!")
    _away(fake, 45, 95)
    _drive(tour, fake, 115)
    # Combat lands at 14 s, Adventure at 39 s; Breakout (64 s) and Pac-Man
    # (89 s) land during the pause and count: Pac-Man is game 4, the last, so
    # Exit as its video ends.
    assert _keys(fake) == [(EXIT, "Pac-Man")]
    assert 107_500 <= _at(fake) <= 108_300
    assert "idle-tour: paused: HyperSpin isn't the front window" in lines
    assert "idle-tour: going on in Atari 2600: 4 games so far (2 idle spins landed during the pause)" in lines
    assert "idle-tour:   Atari 2600: game 4 is Pac-Man (20 s): leaving as its video ends" in lines
    _assert_safe(fake, tour)


def test_a_pause_keeps_the_videos_already_played(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path)
    _console(fake, ["Combat", "Adventure", "Breakout"], {"Combat": 20, "Adventure": 20, "Breakout": 25})
    _away(fake, 20, 30)
    _drive(tour, fake, 60)
    # Combat plays from 14 s; Adventure, the same file, lands at 39 s, after
    # the pause, which kept Combat in the list: Down 8 s later.
    assert _keys(fake)[:1] == [(DOWN, "Adventure")]
    assert 47_200 <= _at(fake) <= 48_200
    assert "idle-tour: going on in Atari 2600: 1 game so far (0 idle spins landed during the pause)" in lines
    assert "idle-tour:   Atari 2600: game 2 is Adventure (same video as Combat: stepping on in 8 s)" in lines
    _assert_safe(fake, tour)


def test_an_item_that_landed_during_a_pause_keeps_its_time(tmp_path):
    tour, fake, lines = _no_video_tour(tmp_path, games_per_console=0)
    _in_console(tour, fake, ["Adventure", "Combat"])
    fake.video("Atari 2600", "Adventure", 10)
    _away(fake, 27, 35)
    _drive(tour, fake, 45)
    # Combat, with no video, lands at 30 s, during the pause: its Down comes
    # 8 s after that, not 8 s after the pause.
    assert _keys(fake) == [(DOWN, "Combat")]
    assert 38_000 <= _at(fake) <= 38_800
    assert "idle-tour: going on in Atari 2600: 2 games so far (1 idle spin landed during the pause)" in lines
    assert "idle-tour:   Atari 2600: game 2 is Combat (no video: stepping on in 8 s)" in lines
    _assert_safe(fake, tour)


def test_a_control_used_still_starts_the_count_again(tmp_path):
    tour, fake, lines = _tour(tmp_path, _settings(games_per_console=2))
    fake.lists["Atari 2600"] = ["Combat", "Adventure", "Breakout"]
    fake.video("Atari 2600", "Pitfall!", 9)
    fake.load("Atari 2600", "Pitfall!")
    _away(fake, 20, 30)
    fake.at(25_000, lambda: setattr(fake, "last_input", fake.now))     # a key during the pause
    _drive(tour, fake, 90)
    # Combat (14 s) was game 1; the key starts the count again at the next
    # spin: Adventure (49 s) is game 1 and Breakout (84 s) game 2, the last,
    # so Exit waits for the spin after it.  Kept, Breakout would have been game 3.
    assert fake.presses == []
    assert "idle-tour: a control was used: waiting for HyperSpin's idle mode to start again" in lines
    assert "idle-tour:   Atari 2600: game 1 is Adventure" in lines
    assert ("idle-tour:   Atari 2600: game 2 is Breakout (video length unknown): "
            "leaving right after the next spin lands") in lines
    assert not any("going on in" in line for line in lines)


# ── RepeatSeconds ────────────────────────────────────────────────────────────

def test_repeat_seconds_times_the_down_on_a_repeat(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path, repeat_seconds=2)
    _console(fake, ["Combat", "Adventure", "Pong"], {"Combat": 20, "Adventure": 20})
    _drive(tour, fake, 60)
    # Adventure (Combat's clip) lands at 39 s: Down 2 s later, onto Pong (no
    # video), which still gets NoVideoSeconds (8 s), onto Combat, whose
    # video already played: 2 s.
    assert _keys(fake)[:3] == [(DOWN, "Adventure"), (DOWN, "Pong"), (DOWN, "Combat")]
    assert 41_200 <= _at(fake, 0) <= 41_800
    assert 7_900 <= _at(fake, 1) - _at(fake, 0) <= 8_800
    assert 1_900 <= _at(fake, 2) - _at(fake, 1) <= 2_800
    assert "idle-tour:   Atari 2600: game 2 is Adventure (same video as Combat: stepping on in 2 s)" in lines
    assert "idle-tour:   Atari 2600: game 3 is Pong (no video: stepping on in 8 s)" in lines
    assert "idle-tour:   Atari 2600: game 4 is Combat (its video already played here: stepping on in 2 s)" in lines
    _assert_safe(fake, tour)


def test_with_repeat_seconds_only_a_repeat_no_longer_than_it_plays(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path / "a", repeat_seconds=3)
    _console(fake, ["Combat", "Adventure"], {"Combat": 6, "Adventure": 6})
    _drive(tour, fake, 40)
    # Adventure, Combat's 6 s clip, lands at 25 s: longer than 3 s, so on after 3 s.
    assert _keys(fake)[:1] == [(DOWN, "Adventure")]
    assert 28_200 <= _at(fake) <= 28_800
    tour, fake, lines = _repeat_tour(tmp_path / "b", repeat_seconds=3)
    _console(fake, ["Combat", "Adventure"], {"Combat": 3, "Adventure": 3})
    _drive(tour, fake, 40)
    assert fake.presses == []


def test_repeat_seconds_0_plays_repeats_and_under_2_waits_2(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path / "zero", repeat_seconds=0)
    _console(fake, ["Combat", "Adventure"], {"Combat": 20, "Adventure": 20})
    _drive(tour, fake, 60)
    assert fake.presses == []
    assert not any("same video" in line for line in lines)
    tour, fake, lines = _repeat_tour(tmp_path / "half", repeat_seconds=0.5)
    _console(fake, ["Combat", "Adventure"], {"Combat": 20, "Adventure": 20})
    _drive(tour, fake, 45)
    assert _keys(fake)[:1] == [(DOWN, "Adventure")]
    assert 41_200 <= _at(fake) <= 41_800
    assert "idle-tour:   Atari 2600: game 2 is Adventure (same video as Combat: stepping on in 2 s)" in lines


def test_repeats_get_their_down_with_no_video_seconds_0(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path, no_video_seconds=0, repeat_seconds=3)
    _console(fake, ["Combat", "Adventure", "Pong"], {"Combat": 20, "Adventure": 20})
    _drive(tour, fake, 80)
    # Adventure, a repeat, gets its Down 3 s after it lands; Pong, with no video, none.
    assert _keys(fake) == [(DOWN, "Adventure")]
    assert 42_200 <= _at(fake) <= 42_800
    assert "idle-tour:   Atari 2600: game 3 is Pong" in lines
    assert ", no Down past items with no video, Down past repeated videos after 3 s;" in tour.s.summary()


def test_repeat_seconds_unset_is_no_video_seconds(tmp_path):
    path = tmp_path / "s.ini"
    for text, want in (("", None), ("RepeatSeconds=\n", None), ("RepeatSeconds=  \n", None),
                       ("repeatseconds=x\n", None), ("RepeatSeconds=-3\n", None),
                       ("RepeatSeconds=3.5\n", 3.5), ("REPEATSECONDS=0\n", 0.0)):
        path.write_text("[IdleTour]\nNoVideoSeconds=12\n" + text, encoding="utf-8")
        s = it.read_settings(path)
        assert s.repeat_seconds == want, text
        assert s.repeat_wait() == (12 if want is None else want), text
    assert it.Settings().repeat_wait() == 8
    assert "past repeated videos" not in it.Settings(repeat_seconds=0).summary()
    assert ", and past repeated videos after 3.5 s;" in it.Settings(repeat_seconds=3.5).summary()


# ── settings, keys, self-test ────────────────────────────────────────────────

def test_the_new_settings_are_read_and_changed_like_the_others(tmp_path):
    s = it.Settings()
    assert (s.repeat_seconds, s.return_spin_min, s.return_spin_max, s.return_spin_ms) == (None, 2, 4, 5000)
    assert s.return_steps() == (2, 4)
    assert s._replace(return_spin_min=0).return_steps() == (1, 4)
    assert s._replace(return_spin_min=6).return_steps() == (6, 6)
    assert s._replace(return_spin_max=0).return_steps() == (0, 0)
    path = tmp_path / "s.ini"
    path.write_text("[IdleTour]\nReturnSpinMin=1\nRETURNSPINMAX=3\nreturnspinms=4000.7\nRepeatSeconds=2\n",
                    encoding="utf-8")
    s = it.read_settings(path)
    assert (s.return_spin_min, s.return_spin_max, s.return_spin_ms, s.repeat_seconds) == (1, 3, 4000, 2.0)
    assert s.summary().endswith("and past repeated videos after 2 s; back on the main menu, 1-3 steps within 4 s")

    path.write_bytes(it.DEFAULT_SETTINGS_TEXT.encode("utf-8"))
    before = path.read_bytes()
    for key in (b"RepeatSeconds=", b"ReturnSpinMin=2", b"ReturnSpinMax=4", b"ReturnSpinMs=5000"):
        assert before.count(b"\r\n" + key + b"\r\n") == 1, key
    made = it.change_settings(path, repeat_seconds=2.5, return_spin_max=0, return_spin_ms=4000)
    assert made == [it.SettingChange("RepeatSeconds", "", "2.5"), it.SettingChange("ReturnSpinMax", "4", "0"),
                    it.SettingChange("ReturnSpinMs", "5000", "4000")]
    assert path.read_bytes() == (before.replace(b"RepeatSeconds=\r", b"RepeatSeconds=2.5\r")
                                 .replace(b"ReturnSpinMax=4\r", b"ReturnSpinMax=0\r")
                                 .replace(b"ReturnSpinMs=5000\r", b"ReturnSpinMs=4000\r"))
    assert it.change_settings(path, repeat_seconds=" ") == [it.SettingChange("RepeatSeconds", "2.5", "")]
    assert it.change_settings(path, repeat_seconds=None) == []
    assert b"\r\nRepeatSeconds=\r\n" in path.read_bytes() and it.read_settings(path).repeat_seconds is None
    with pytest.raises(ValueError):
        it.change_settings(path, repeat_seconds=-1)
    kinds = {e.field: e.kind for e in it.EDITABLE}
    assert kinds["repeat_seconds"] == "optional seconds" and kinds["return_spin_ms"] == "count"
    assert it.setting_text("optional seconds", None) == "" and it.setting_text("optional seconds", 3) == "3"


def test_up_comes_from_hyperspins_player_1_controls(tmp_path):
    (tmp_path / "Settings").mkdir()
    (tmp_path / "Settings" / "Settings.ini").write_text("[P1 Controls]\nUp=104\nDown=98\n", encoding="utf-8")
    keys = it.hyperspin_keys(tmp_path)
    assert (keys.up, keys.down, keys.start, keys.exit) == (104, 98, 13, 27)
    assert it.hyperspin_keys("").up == 38 == it.Keys().up


def test_self_test_says_how_it_steps_back_on_the_main_menu(tmp_path):
    fake = MenuHyperSpin(tmp_path / "HyperSpin")
    echoed = []
    assert it.run(Config(), None, self_test=True, ops=fake, log=[].append, echo=echoed.append) == 0
    assert fake.presses == []
    assert "keys: Start = virtual key 13, Exit = virtual key 27, Down = virtual key 40, Up = virtual key 38" in echoed
    assert ("back on the main menu: 2-4 steps within 5000 ms, by Main Menu.xml "
            "(10 consoles shown, 8 the tour opens)") in echoed
    (fake.folder / "Databases" / MAIN / "Main Menu.xml").unlink()
    echoed.clear()
    assert it.run(Config(), None, self_test=True, ops=fake, log=[].append, echo=echoed.append) == 0
    assert "back on the main menu: 2-4 steps within 5000 ms, a random count (Main Menu.xml not read)" in echoed
    off = tmp_path / "off.ini"
    off.write_text("[IdleTour]\nReturnSpinMax=0\n", encoding="utf-8")
    echoed.clear()
    assert it.run(Config(), off, self_test=True, ops=fake, log=[].append, echo=echoed.append) == 0
    assert "back on the main menu: no step (the console's video plays again)" in echoed
    (fake.folder / "Settings" / "Settings.ini").write_text(
        "[AttractMode]\nActive=true\n[LEDBlinky]\nActive=true\n[P1 Joystick]\nEnabled=true\n", encoding="utf-8")
    echoed.clear()
    assert it.run(Config(), None, self_test=True, ops=fake, log=[].append, echo=echoed.append) == 0
    assert ("back on the main menu: no step (the console's video plays again), "
            "as HyperSpin reads the P1 Joystick itself") in echoed
    assert fake.presses == []
