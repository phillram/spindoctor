"""``generate-media record``: a click in the game's window as a press.

``Click@X%,Y%`` / ``RightClick@X%,Y%`` in ``--press``, ``--play`` and keys
files, the point it lands on, the ``SendInput`` events it becomes, and the
input watcher still not taking a click the recorder sends for a person.
Every Windows call is faked: nothing is clicked and no key is pressed.
"""
from __future__ import annotations

import re
import struct
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import _win32, gamecapture, gametest, genmedia, media_scan
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import GameBehaviour, build_cabinet
from tests.test_gamecapture import Desktop, FakeSound, FakeTools, _plan, _record

AT = 0x0001 | 0x4000 | 0x8000   # MOUSEEVENTF_MOVE | VIRTUALDESK | ABSOLUTE


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", folder)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", folder / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", folder)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", folder / "media_imports")
    monkeypatch.setattr(FakeSound, "made", [])
    return folder


class TouchDesktop(Desktop):
    """The recorder's fake Windows, which also takes clicks.  A window's
    inside is its rectangle less an 8-pixel frame and a 31-pixel title bar."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.clicks: list[tuple] = []
        self.no_client = False

    def click(self, x, y, hold_ms, right=False):
        self.clicks.append((x, y, hold_ms, right))

    def client_rect(self, hwnd):
        for w in self.windows:
            if w.hwnd == hwnd and not self.no_client:
                return w.left + 8, w.top + 31, w.width - 16, w.height - 39
        return None


def _setup(tmp_path, *behaviours):
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    fake = TouchDesktop(Path(cfg.rocketlauncher_dir), list(behaviours))
    FakeSound.clock = fake
    return cfg, fake, FakeTools(fake)


# ─── reading a click ─────────────────────────────────────────────────────────

def test_a_click_is_read_from_its_text():
    Click = gamecapture.Click
    assert gamecapture.click_of("Click@50%,75%") == Click(50.0, 75.0, False)
    assert gamecapture.click_of(" rightclick@10,90 ") == Click(10.0, 90.0, True)
    assert gamecapture.click_of("CLICK@12.5%,99.9") == Click(12.5, 99.9, False)
    assert gamecapture.click_of("Click@0%,0%") == Click(0.0, 0.0)          # both ends of the window
    assert gamecapture.click_of("Click@100%,100%") == Click(100.0, 100.0)
    for other in ("Enter", "Left+R", "Click", "Click@", "Click@50%", "Click@100.5%,5%", "Click@5%,101%",
                  "Click@-5%,10%", "Click@a,b", "Click@50%;75%", "Click@50%,75%+A", "DoubleClick@5,5"):
        assert gamecapture.click_of(other) is None, other


def test_presses_take_clicks_beside_keys():
    presses = gamecapture.parse_presses(["30:Click@50%,75%", "2:Enter", "31:RightClick@10,90", "5: Click@0,100 "])
    assert presses == [(2.0, "Enter"), (5.0, "Click@0,100"), (30.0, "Click@50%,75%"), (31.0, "RightClick@10,90")]


@pytest.mark.parametrize("bad", ["30:Click@150%,75%", "30:Click@50%", "30:Click@-5%,10%", "30:Click@a,b",
                                 "30:Click", "30:RightClick@", "30:Click@50%,75%+A", "30:click@50%;75%",
                                 "30:Click@100.1,0"])
def test_a_malformed_click_press_says_how_to_write_one(bad):
    with pytest.raises(gamecapture.CaptureError) as caught:
        gamecapture.parse_presses([bad])
    text = str(caught.value)
    assert text.startswith(f"{bad!r} is not a click: use SECONDS:Click@X%,Y% or SECONDS:RightClick@X%,Y%")
    assert "from 0 to 100 percent of the game's window" in text and "like 30:Click@50%,75%" in text


def test_a_press_without_its_seconds_is_still_not_a_key_press():
    for bad in ("Click@50%,75%", "x:Click@50%,75%", "-1:Click@50%,75%"):
        with pytest.raises(gamecapture.CaptureError, match=re.escape(f"{bad!r} is not a key press")) as caught:
            gamecapture.parse_presses([bad])
        assert "30:Click@50%,75% for a click in the game's window" in str(caught.value)


def test_play_lists_mix_keys_and_clicks():
    play = gamecapture.parse_play(["Up,Down Click@50%,75%", "RightClick@10%,20%,A", "Click@50%,75% Left+A"])
    assert play == ["Up", "Down", "Click@50%,75%", "RightClick@10%,20%", "A", "Left+A"]
    assert gamecapture.parse_play(["Click@5,95"]) == ["Click@5,95"]
    assert gamecapture.split_keys(" 2:5, 30:Click@50%,75%  31:RightClick@1,2,3:A ") == [
        "2:5", "30:Click@50%,75%", "31:RightClick@1,2", "3:A"]


@pytest.mark.parametrize("text, bad", [("A Click@50%", "Click@50%"),
                                       ("A Click@50%, 75%", "Click@50%,"),       # no spaces inside a click
                                       ("Click@150%,75%", "Click@150%,75%"),
                                       ("RightClick", "RightClick")])
def test_a_malformed_click_in_play_is_named(text, bad):
    with pytest.raises(gamecapture.CaptureError, match=re.escape(f"{bad!r} is not a click: use Click@X%,Y%")):
        gamecapture.parse_play([text])
    with pytest.raises(gamecapture.CaptureError, match=re.escape("'NoSuchKey' is not a key")) as caught:
        gamecapture.parse_play(["Click@50%,75% NoSuchKey"])
    assert "Click@50%,75% for a click" in str(caught.value)


def test_a_keys_file_line_can_click(tmp_path):
    keys = tmp_path / "keys.txt"
    keys.write_text('"Touch Game*"  --press 20:Click@50%,75% --press 22:A --play "A Click@50%,70%"  # tap to start\n'
                    "vitagame --press 5:RightClick@10,10\n", encoding="utf-8")
    assert gamecapture.parse_keys_file(keys) == [
        ["Touch Game*", [(20.0, "Click@50%,75%"), (22.0, "A")], ["A", "Click@50%,70%"]],
        ["vitagame", [(5.0, "RightClick@10,10")], []]]
    keys.write_text("ok --press 2:A\nds2 --press 20:Click@50%\n", encoding="utf-8")
    with pytest.raises(gamecapture.CaptureError, match=re.escape("keys.txt, line 2: '20:Click@50%' is not a click")):
        gamecapture.parse_keys_file(keys)


def test_a_resumed_run_keeps_its_clicks():
    s = gamecapture.CaptureSettings(presses=gamecapture.parse_presses(["30:Click@50%,75%"]),
                                    play=gamecapture.parse_play(["A RightClick@5,5"]),
                                    own_keys=[["ds*", [(2.0, "Click@1,2")], ["Click@3,4"]]])
    again = gamecapture.resumed_settings({"capture": asdict(s)})
    assert again.presses == [(30.0, "Click@50%,75%")] and again.play == ["A", "RightClick@5,5"]
    assert again.own_keys == [["ds*", [(2.0, "Click@1,2")], ["Click@3,4"]]]


# ─── where it lands ──────────────────────────────────────────────────────────

def test_percentages_become_a_pixel_of_the_window():
    Click = gamecapture.Click
    assert Click(50, 75).point((0, 0, 1920, 1080)) == (960, 810)
    assert Click(0, 0).point((100, 50, 640, 480)) == (100, 50)
    assert Click(100, 100).point((100, 50, 640, 480)) == (739, 529)      # the last pixel, not past it
    assert Click(50, 50).point((-1920, 31, 1904, 1041)) == (-1920 + 952, 31 + 520)  # a monitor left of the main one
    assert Click(50, 50).point((5, 5, 0, 0)) == (5, 5)                   # an empty window stays on its corner


@pytest.mark.parametrize("width", [640, 1366, 1920, 3840])
def test_sendinputs_absolute_coordinates_land_on_the_pixel(width):
    # Windows turns 0..65535 back into a pixel as value * size / 65536, rounded down.
    height = width * 9 // 16
    for x in range(width):
        dx, _dy = _win32.absolute_xy(x, 0, (0, 0, width, height))
        assert 0 <= dx <= 65535 and dx * width // 65536 == x
    for y in range(height):
        _dx, dy = _win32.absolute_xy(0, y, (0, 0, width, height))
        assert 0 <= dy <= 65535 and dy * height // 65536 == y


def test_absolute_coordinates_span_every_monitor_and_stay_in_range():
    desktop = (-1920, 0, 3840, 1080)                       # a second monitor left of the primary one
    assert _win32.absolute_xy(-1920, 0, desktop) == (8, 30)
    dx, dy = _win32.absolute_xy(960, 810, desktop)
    assert (dx * 3840 // 65536 - 1920, dy * 1080 // 65536) == (960, 810)
    assert _win32.absolute_xy(5000, -10, (0, 0, 1920, 1080)) == (65535, 0)
    assert _win32.absolute_xy(5, 5, (0, 0, 0, 0)) == (0, 0)
    assert _win32.absolute_xy(1919, 1079, (0, 0, 1920, 1080)) == (65518, 65505)


# ─── the click itself (Windows faked) ────────────────────────────────────────

@pytest.fixture
def mouse(monkeypatch):
    """_win32's own calls replaced: what would have been sent, in order."""
    log: list = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_win32, "cursor_pos", lambda: (5, 6))
    monkeypatch.setattr(_win32, "desktop_rect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(_win32, "_send_mouse", lambda dx, dy, flags: log.append(("send", dx, dy, flags)) or 1)
    monkeypatch.setattr(_win32, "set_cursor_pos", lambda x, y: log.append(("pointer", x, y)))
    monkeypatch.setattr(_win32.time, "sleep", lambda s: log.append(("wait", s)))
    return log


def test_a_click_moves_presses_holds_lets_go_and_puts_the_pointer_back(mouse):
    _win32.click(960, 810, 80)
    dx, dy = _win32.absolute_xy(960, 810, (0, 0, 1920, 1080))
    assert mouse == [("send", dx, dy, AT), ("wait", 0.05),
                     ("send", dx, dy, AT | 0x0002), ("wait", 0.08),       # LEFTDOWN, held as a key
                     ("send", dx, dy, AT | 0x0004), ("wait", 0.05),       # LEFTUP
                     ("pointer", 5, 6)]


def test_a_right_click_uses_the_right_button_and_a_short_hold_is_kept_to_60ms(mouse, monkeypatch):
    monkeypatch.setattr(_win32, "cursor_pos", lambda: None)    # Windows won't say where it is: left alone
    _win32.click(0, 0, 10, right=True)
    assert [step[3] for step in mouse if step[0] == "send"] == [AT, AT | 0x0008, AT | 0x0010]
    assert ("wait", 0.06) in mouse and not [step for step in mouse if step[0] == "pointer"]
    assert _win32.click_steps(450) == [(AT, 0.05), (AT | 0x0002, 0.45), (AT | 0x0004, 0.05)]


def test_a_click_off_windows_raises(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    for call, args in ((_win32.click, (1, 1, 80)), (_win32.client_rect, (1,)), (_win32.cursor_pos, ()),
                       (_win32.set_cursor_pos, (1, 1)), (_win32.desktop_rect, ())):
        with pytest.raises(_win32.UnsupportedPlatform):
            call(*args)


@pytest.mark.skipif(sys.platform != "win32", reason="ctypes' Windows types")
def test_a_mouse_event_is_built_as_sendinput_wants_it(monkeypatch):
    import ctypes

    sent = []
    monkeypatch.setattr(_win32, "_send_input", lambda events: sent.append(events) or 1)  # never sent
    _win32._send_mouse(32768, 49151, AT | 0x0002)
    (events,) = sent
    assert len(events) == 1 and events[0].type == 0                    # INPUT_MOUSE
    mi = events[0].u.mi
    assert (mi.dx, mi.dy, mi.dwFlags, mi.mouseData) == (32768, 49151, AT | 0x0002, 0)
    assert ctypes.sizeof(_win32._input_type()) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)


def test_the_platform_hands_clicks_to_win32():
    calls = []

    class FakeWin32:
        def click(self, *args):
            calls.append(("click", args))

        def client_rect(self, hwnd):
            calls.append(("client_rect", hwnd))
            return 8, 31, 1904, 1041

    platform = gametest.WindowsPlatform.__new__(gametest.WindowsPlatform)    # no real Windows set-up
    platform._w = FakeWin32()
    platform.click(960, 810, 80, True)
    assert platform.client_rect(77) == (8, 31, 1904, 1041)
    assert calls == [("click", (960, 810, 80, True)), ("client_rect", 77)]


# ─── nobody counts as being at the PC ────────────────────────────────────────

def _raw_mouse(device, buttons, pointer, flags=0x0001, x=32768, y=49151):
    """A ``RAWINPUT`` for the mouse: header, then usFlags (1 = absolute),
    padding, usButtonFlags, usButtonData, ulRawButtons, lLastX, lLastY, extra."""
    head = struct.pack("<II", 0, 0) + struct.pack("<QQ" if pointer == 8 else "<II", device, 0)
    return head + struct.pack("<HHHHIiiI", flags, 0, buttons, 0, 0, x, y, 0)


@pytest.mark.parametrize("pointer", [4, 8])
def test_the_input_watcher_ignores_clicks_without_a_device(pointer):
    source = _win32.raw_input_source
    for buttons in (0x0001, 0x0004):        # left down, right down: what a sent click brings
        assert source(_raw_mouse(0, buttons, pointer), pointer) == ""          # SendInput: no device handle
        assert source(_raw_mouse(0x1234, buttons, pointer), pointer) == "mouse"  # a person's mouse
    assert source(_raw_mouse(0, 0, pointer), pointer) == ""                  # the move to the point
    assert source(_raw_mouse(0x1234, 0x0002 | 0x0008, pointer), pointer) == ""  # buttons let go


# ─── during a run ────────────────────────────────────────────────────────────

def test_a_click_press_lands_in_the_games_window(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, GameBehaviour(exit_key_works=False, window=(100, 50, 1280, 720)))
    _record(cfg, fake, tools, _plan(cfg, count=1), presses=gamecapture.parse_presses(["1:Click@50%,75%"]))
    # The window's inside: (108, 81, 1264, 681); 50% and 75% of it.
    assert fake.clicks == [(108 + 632, 81 + 510, 80, False)]
    assert fake.pressed == [] or all(fake.pressed)      # a click never becomes an empty key press


def test_without_the_games_window_a_click_is_on_the_screen(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, GameBehaviour(exit_key_works=False))
    fake.no_client = True
    _record(cfg, fake, tools, _plan(cfg, count=1), presses=gamecapture.parse_presses(["1:RightClick@50%,75%"]))
    assert fake.clicks == [(960, 810, 80, True)]


def test_play_clicks_and_presses_keys_at_random(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, GameBehaviour(exit_key_works=False))
    play = gamecapture.parse_play(["A Click@50%,70%"])
    _record(cfg, fake, tools, _plan(cfg, count=1), presses=gamecapture.parse_presses(["1:Enter"]), play=play)
    assert fake.pressed[0] == [0x0D]
    assert len(fake.clicks) >= 3 and [ord("A")] in fake.pressed[1:]
    lo, hi = gamecapture.PLAY_HOLD_MS
    assert {(x, y, right) for x, y, _hold, right in fake.clicks} == {(8 + 952, 31 + 728, False)}
    assert all(lo <= hold <= hi for _x, _y, hold, _right in fake.clicks)
    assert all(fake.pressed)


# ─── the command and the GUI ─────────────────────────────────────────────────

def _cli(*args):
    return CliRunner().invoke(cli, ["generate-media", "record", *args])


def test_the_command_takes_clicks_and_refuses_a_bad_one_before_anything_starts(tmp_path, home):
    cfg, _fake, _tools = _setup(tmp_path)
    save_config(cfg)
    ok = _cli("-s", "NES", "--press", "25:Click@50%,75%", "--play", "A B Click@50%,70%")
    assert ok.exit_code == 0 and "3 game(s) to record" in ok.output and "DRY RUN" in ok.output
    bad = _cli("-s", "NES", "--press", "25:Click@150%,75%")
    assert bad.exit_code == 1 and "is not a click" in bad.output
    assert not genmedia.stage_root(cfg).exists()
    assert "SECONDS:Click@X%,Y%" in CliRunner().invoke(cli, ["generate-media", "record", "--help"]).output


def test_the_gui_keeps_a_clicks_comma(monkeypatch):
    from tests.test_gui import _genmedia_args, _genmedia_logic_app

    app = _genmedia_logic_app(monkeypatch)
    app._gm_press_var.set(" 2:5, 30:Click@50%,75% ")
    app._gm_play_var.set("A Click@50%,70%")
    app._gm_record()
    args = _genmedia_args(app)
    assert args[-8:] == ["--press", "2:5", "--press", "30:Click@50%,75%", "--play", "A Click@50%,70%",
                         "--crop", "auto"]
