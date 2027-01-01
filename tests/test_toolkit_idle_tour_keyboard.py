"""`spindoctor toolkit idle-tour`: keys HyperSpin can't get.

HyperSpin is a VB6 program with a visible 0x0 window (``ThunderRT6Main``) that
owns the one on screen.  With the keyboard on the empty one HyperSpin still
counts as the front window and its idle mode goes on spinning, but every key
goes nowhere.  The tour gives the keyboard back before it presses.
"""
from __future__ import annotations

import sys

import pytest

from spindoctor import idle_tour as it
from tests.test_toolkit_idle_tour import MAIN, START, _assert_safe, _drive, _settings, _tour

EMPTY, FLASH = "ThunderRT6Main", "MacromediaFlashPlayerActiveX"


def _menu_tour(tmp_path):
    """On the main menu, whose consoles have 30 s videos, one console a visit."""
    tour, fake, lines = _tour(tmp_path, _settings(consoles_on_main_menu=1))
    fake.lists[MAIN] = ["Atari 2600", "Sega Genesis"]
    for name in fake.lists[MAIN]:
        fake.video(MAIN, name, 30)
    return tour, fake, lines


def test_the_keyboard_is_given_back_before_the_key(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    fake.keyboard_on = EMPTY
    _drive(tour, fake, 75)
    assert fake.gives == 1
    assert [p.vk for p in fake.presses] == [START]
    assert fake.wheel == "Atari 2600"
    assert f"idle-tour:   HyperSpin's keyboard was on {EMPTY}: gave it back to its main window" in lines
    _assert_safe(fake, tour)


def test_nothing_is_given_back_when_hyperspin_has_the_keyboard(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    _drive(tour, fake, 75)
    assert fake.gives == 0 and fake.wheel == "Atari 2600"
    assert not any("keyboard" in line for line in lines)


def test_no_key_and_one_line_while_it_cant_be_given_back(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    fake.keyboard_on, fake.give_works = EMPTY, False
    _drive(tour, fake, 300)             # HyperSpin goes on spinning, console after console
    assert fake.presses == [] and fake.gives > 1
    assert sum("can't be given back" in line for line in lines) == 1
    fake.give_works = True
    _drive(tour, fake, 75)              # it works again: the tour carries on
    assert fake.presses and fake.wheel != MAIN
    _assert_safe(fake, tour)


def test_no_key_when_the_wheel_moves_while_the_keyboard_is_given_back(tmp_path):
    tour, fake, _lines = _menu_tour(tmp_path)
    fake.keyboard_on = EMPTY
    give = fake.give_keyboard

    def give_and_move():
        give()
        fake.at(100, lambda: fake.select("Sega Genesis"))
    fake.give_keyboard = give_and_move
    _drive(tour, fake, 66)              # the video ends at 65 s
    assert fake.gives == 1 and fake.presses == []


def test_no_key_when_another_program_comes_in_front_meanwhile(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    fake.keyboard_on = EMPTY
    give = fake.give_keyboard

    def give_and_lose():
        give()
        fake.front = (999, "Notepad")
    fake.give_keyboard = give_and_lose
    _drive(tour, fake, 66)
    assert fake.gives == 1 and fake.presses == []
    assert not any("gave it back" in line for line in lines)


def test_a_wheel_that_doesnt_open_names_the_window_with_the_keyboard(tmp_path):
    tour, fake, lines = _menu_tour(tmp_path)
    fake.ignore_keys = True
    _drive(tour, fake, 100)
    assert any(f"didn't open it within 30 s (keyboard on {FLASH})" in line for line in lines)


# ── Windows: which window counts ─────────────────────────────────────────────

HS, OTHER = 100, 999
OWNER, FORM, FLASH_CHILD, DIALOG, NOTEPAD = 11, 22, 23, 33, 44
NAMES = {OWNER: EMPTY, FORM: "ThunderRT6FormDC", FLASH_CHILD: FLASH, DIALOG: "ThunderRT6Form",
         NOTEPAD: "Notepad"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows API")
@pytest.mark.parametrize("front, focus, want", [
    (FORM, FLASH_CHILD, (True, FLASH)),
    (FORM, FORM, (True, "ThunderRT6FormDC")),
    (FORM, OWNER, (False, EMPTY)),
    (FORM, None, (False, "no window (ThunderRT6FormDC in front)")),
    (FORM, "unknown", (True, "ThunderRT6FormDC (not certain)")),
    (OWNER, OWNER, (False, EMPTY)),
    (OWNER, "unknown", (False, f"{EMPTY} (not certain)")),
    (DIALOG, DIALOG, (True, "ThunderRT6Form")),     # a real window of its own: left alone
    (NOTEPAD, NOTEPAD, (True, "Notepad")),          # not_eligible() is what stops this one
    (None, None, (False, "no window")),
])
def test_windows_ops_tell_who_has_the_keyboard(monkeypatch, front, focus, want):
    ops = it.WindowsTourOps()

    class User32:
        def GetForegroundWindow(self):
            return front

        def GetWindowThreadProcessId(self, hwnd, pid):
            pid._obj.value = OTHER if hwnd == NOTEPAD else HS

        def IsChild(self, parent, hwnd):
            return (parent, hwnd) == (FORM, FLASH_CHILD)
    ops._u = User32()
    monkeypatch.setattr(ops, "_class", NAMES.__getitem__)
    monkeypatch.setattr(ops, "_focus", lambda hwnd: (focus != "unknown", None if focus == "unknown" else focus))
    monkeypatch.setattr(ops._procs, "pids", lambda name, running=None: [HS])
    monkeypatch.setattr(ops._procs, "_main_window", lambda pids: FORM)
    monkeypatch.setattr(ops._procs, "_area", lambda hwnd: 0 if hwnd == OWNER else 1920 * 1080)
    assert ops.keyboard() == want


@pytest.mark.skipif(sys.platform != "win32", reason="Windows API")
def test_windows_ops_read_the_real_keyboard_without_hyperspin(monkeypatch):
    # The real calls; with no HyperSpin there is nothing to give anything to.
    ops = it.WindowsTourOps()
    monkeypatch.setattr(ops._procs, "pids", lambda name, running=None: [])
    ok, where = ops.keyboard()
    assert isinstance(ok, bool) and where
    ops.give_keyboard()
