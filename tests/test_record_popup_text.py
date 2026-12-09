"""``test`` and ``generate-media record``: a pop-up's reason says what the box says.

On a real cabinet a recording run reported "Pop-up window appeared: 'ERROR'"
for three Doom 64 mods, and only RocketLauncher's loading screen was in the
screenshots.  The box's own words, read from its controls, gave the cause at
once: "Required game data file not found: Doom64.kpf".  The reason now
quotes them (``'ERROR' saying "..."``), and the results and report with it.

Driven by the launch tester's fake Windows and the recorder tests' fake
ffmpeg, with a fake ``control_texts``, so no program is started and no
window is read; the ctypes reader itself is tested with a fake user32.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

import pytest

import spindoctor.config as config_mod
from spindoctor import _win32, gamecapture, gametest, genmedia, media_scan
from spindoctor._win32 import ProcInfo, WinInfo

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet
from tests.test_gamecapture import Desktop, FakeSound, FakeTools

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows API")

ALPHA = gametest.PlannedGame("NES", "Alpha", "Alpha (USA)", emulator="Nestopia")
MISSING = "Required game data file not found: Doom64.kpf"
QUESTION = "No IWAD has been specified! Important data might be missing. Are you sure you want to continue?"
TC_TITLE = "Absolution 1.1.05 : doom64 Outcast 2.3.2"     # a game's own Yes/No question, no error word
ERROR_BOX = (4, "ERROR", "#32770", 300, 150)               # the game's error box, 4 s after the launch
SAYS_MISSING = f'Pop-up window appeared: \'ERROR\' saying "{MISSING}"'


def C(cls: str, style: int, text: str):
    """A control as :func:`spindoctor._win32.control_texts` gives it."""
    return _win32.Control(cls, style, text)


def message_box(text: str, *buttons: str) -> list:
    """A Windows message box's controls: its buttons, its icon and its message."""
    return ([C("Button", 0x50030001 if i == 0 else 0x50010000, b) for i, b in enumerate(buttons or ("OK",))]
            + [C("Static", 0x50020003, "#101"), C("Static", 0x50022080, text)])


class Talks:
    """A fake Windows whose pop-ups have words in them: *texts* maps a
    window's title to its controls."""

    def __init__(self, *args, texts=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.texts = dict(texts or {})
        self.reads: list[str] = []

    def control_texts(self, hwnd):
        win = next((w for w in self.windows if w.hwnd == hwnd), None)
        if win is None:
            return []                       # it went: EnumChildWindows finds nothing
        self.reads.append(win.title)
        return list(self.texts.get(win.title, []))


class TalkingWindows(Talks, FakeWindows):
    pass


class TalkingDesktop(Talks, Desktop):
    pass


# ─── what a box says ──────────────────────────────────────────────────────────

def test_a_message_box_says_its_message_on_one_line():
    box = message_box(f"{MISSING}\r\n\r\nMake sure  the file\tis there.")
    assert gametest.popup_says(box, "ERROR") == f'saying "{MISSING} Make sure the file is there."'


def test_its_title_and_repeats_are_said_once():
    controls = [C("Static", 0x50000000, "error"), C("Static", 0x50000000, "Couldn't load the level."),
                C("Edit", 0x50810844, "E1M1.wad\r\nline 12"), C("Static", 0x50000000, "Couldn't load the level."),
                C("RichEdit20W", 0x50200804, "Stack trace:  main()")]
    assert gametest.popup_says(controls, "ERROR") == \
        'saying "Couldn\'t load the level. E1M1.wad line 12 Stack trace: main()"'


def test_a_long_message_is_cut_at_its_end():
    said = gametest.popup_says([C("Static", 0x50022080, "x " * 1000)])
    text = said[len('saying "'):-1]
    assert len(text) == gametest.POPUP_TEXT_LIMIT == 300
    assert text.startswith("x x") and text.endswith("x…")


def test_a_long_log_keeps_its_end_where_the_error_is():
    log = "\r\n".join([f"Loading lump {n}" for n in range(200)] + ["Could not find Doom64.kpf"])
    said = gametest.popup_says([C("Static", 0x50000000, "Execution could not continue."),
                                C("RichEdit20W", 0x50200804, log)], "Fatal Error")
    text = said[len('saying "'):-1]
    assert len(text) <= 300
    assert text.startswith("Execution could not continue. …")
    assert text.endswith("Loading lump 199 Could not find Doom64.kpf")
    # A message that nearly fills the room leaves the log out rather than a scrap of it.
    said = gametest.popup_says([C("Static", 0, "y" * 280), C("Edit", 0, log)])
    assert said == f'saying "{"y" * 280}"'


def test_buttons_are_named_only_when_they_say_more_than_ok_yes_or_no():
    assert gametest.popup_says(message_box(QUESTION, "&Yes", "&No", "Cancel"), TC_TITLE) == f'saying "{QUESTION}"'
    assert gametest.popup_says([C("Button", 0x50010000, "OK"), C("Button", 0x50010000, "Try Again")]) == ""
    launcher = [C("Static", 0x50000000, "Choose a mode:"), C("Button", 0x50010001, "&Play"),
                C("Button", 0x50010000, "Set&up"), C("Button", 0x5001000E, "Save && Exit"),
                C("Button", 0x50010003, "Don't ask again"),     # a check box
                C("Button", 0x50000007, "Video"),               # a group box
                C("Button", 0x50010009, "Windowed")]            # a radio button
    assert gametest.popup_says(launcher, "Launcher") == \
        'saying "Choose a mode:", with the buttons "Play", "Setup" and "Save & Exit"'
    assert gametest.popup_says([C("Button", 0x50010000, "Play")]) == 'with the button "Play"'
    many = [C("Button", 0x50010000, f"Option {n}") for n in range(9)]
    assert gametest.popup_says(many).count('"Option') == 6


def test_net_forms_controls_are_read_too():
    # As a .NET form names its controls (from a real one).
    form = [C("WindowsForms10.STATIC.app.0.83a59c_r10_ad1", 0x5600000D, "Choose how to start the game:"),
            C("WindowsForms10.EDIT.app.0.83a59c_r10_ad1", 0x560100C0, "Resolution 640x480"),
            C("WindowsForms10.BUTTON.app.0.83a59c_r10_ad1", 0x5601000B, "&Play"),
            C("WindowsForms10.Window.8.app.0.83a59c_r10_ad1", 0x56000000, "a panel")]
    assert gametest.popup_says(form, "Game Launcher") == \
        'saying "Choose how to start the game: Resolution 640x480", with the button "Play"'


def test_a_box_with_nothing_to_read_says_nothing():
    assert gametest.popup_says([]) == ""
    assert gametest.popup_says([C("Static", 0x50020003, "#101"), C("Static", 0, "  \r\n "),
                                C("SysLink", 0, "<a>details</a>"), C("ComboBox", 0, "English"),
                                C("msctls_progress32", 0, "50"), C("Static", 0, "ERROR")], "ERROR") == ""


# ─── LaunchWatch reads a box while it is up ───────────────────────────────────

PROCS = [ProcInfo(1, 0, "explorer.exe"), ProcInfo(10, 1, "RocketLauncher.exe"), ProcInfo(20, 10, "game.exe")]
GAME = WinInfo(5, 20, "Game", "Game", 0, 0, 1920, 1080)
DIALOG = WinInfo(6, 20, TC_TITLE, "#32770", 800, 450, 300, 150)
ERROR = WinInfo(7, 20, "ERROR", "#32770", 800, 450, 300, 150)


def _watch(says=None, **settings):
    return gametest.LaunchWatch(10, {1: "explorer.exe"}, gametest.RunSettings(**settings), (1920, 1080), [],
                                lambda pid: None, says)


def test_the_watch_reads_a_box_while_it_is_up_and_keeps_what_it_said():
    read: list = []

    def says(w):
        read.append(w.hwnd)
        return f'saying "{QUESTION}"'

    watch = _watch(says)
    watch.update(PROCS, [GAME, DIALOG], now=100.0)
    watch.update(PROCS, [GAME, DIALOG], now=101.0)
    assert read == [6]                                     # once, and never the game's window
    why = watch.ended_with(PROCS[:1], [], 102.0)           # RocketLauncher and the game ended, the box went
    assert why == [DIALOG]
    assert watch.named(DIALOG) == f'\'{TC_TITLE}\' saying "{QUESTION}"'
    # An error box is read at once.
    watch = _watch(says)
    assert watch.update(PROCS, [GAME, ERROR], now=100.0).error_windows == [ERROR]
    assert watch.named(ERROR) == f'\'ERROR\' saying "{QUESTION}"'


def test_a_box_with_nothing_to_read_yet_is_read_again():
    answers = ["", "", 'saying "Loading..."', 'saying "later"']
    watch = _watch(lambda w: answers.pop(0))
    for t in (100.0, 101.0, 102.0, 103.0):
        watch.update(PROCS, [GAME, DIALOG], now=t)
    assert answers == ['saying "later"']                    # read until it said something, then no more
    assert watch.named(DIALOG) == f'\'{TC_TITLE}\' saying "Loading..."'


def test_without_a_reader_a_pop_up_is_named_by_its_title():
    watch = _watch()
    watch.update(PROCS, [GAME, ERROR], now=100.0)
    assert watch.named(ERROR) == "'ERROR'"
    assert gametest.popup_message(ERROR, 10) == "Pop-up window appeared: 'ERROR'"
    assert gametest.popup_message(ERROR, 20, watch.named(ERROR)) == "RocketLauncher showed a pop-up: 'ERROR'"


# ─── spindoctor test ──────────────────────────────────────────────────────────

def _runner(tmp_path, *behaviours, texts=None, fake_class=TalkingWindows, **overrides):
    cfg = build_cabinet(tmp_path)
    fake = fake_class(Path(cfg.rocketlauncher_dir), list(behaviours), texts=texts)
    kw = dict(game_seconds=5, launch_timeout=20, close_timeout=5)
    kw.update(overrides)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    journal = gametest.Journal(run_dir / "journal.json", {"current": {}})
    return gametest.Runner(cfg, gametest.RunSettings(**kw), fake, run_dir, journal), fake


def test_the_reason_says_what_the_error_box_says(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(popup=ERROR_BOX), texts={"ERROR": message_box(MISSING)})
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", SAYS_MISSING)
    assert result.details[0] == SAYS_MISSING
    assert fake.reads == ["ERROR"]


def test_a_question_that_stays_past_its_grace_is_quoted(tmp_path):
    behaviour = GameBehaviour(popup=(4, TC_TITLE, "#32770", 300, 150))
    runner, _fake = _runner(tmp_path, behaviour, texts={TC_TITLE: message_box(QUESTION, "&Yes", "&No")})
    result = runner.launch(ALPHA)
    assert (result.status, result.reason) == ("FAIL", f'Pop-up window appeared: \'{TC_TITLE}\' saying "{QUESTION}"')


def test_a_box_that_went_and_took_the_game_with_it_keeps_what_it_said(tmp_path):
    # Read while it was up; gone, with the game, by the time it is the reason.
    behaviour = GameBehaviour(popup=(4, TC_TITLE, "#32770", 300, 150), popup_closes_after=2, quits_after=7)
    runner, _fake = _runner(tmp_path, behaviour, texts={TC_TITLE: message_box(QUESTION, "&Yes", "&No")})
    result = runner.launch(ALPHA)
    assert result.reason == f'Pop-up window appeared: \'{TC_TITLE}\' saying "{QUESTION}"'


def test_rocketlauncher_s_own_pop_up_is_quoted(tmp_path):
    runner, fake = _runner(tmp_path, GameBehaviour(window_after=None, emulator=""),
                           texts={"RocketLauncher Error": message_box("No module found for Nestopia")})

    def rl_box(f):
        cur = f.current
        if cur and cur["rl"].returncode is None and f.t - cur["t0"] >= 2 and not cur.get("rl_box"):
            cur["rl_box"] = f.add_window(cur["rl"].pid, "RocketLauncher Error", "#32770", (700, 400, 300, 150))

    fake.on_sleep = rl_box
    result = runner.launch(ALPHA)
    assert result.reason == ("RocketLauncher showed a pop-up: 'RocketLauncher Error' "
                             'saying "No module found for Nestopia"')


def test_an_answered_box_is_quoted_in_the_details(tmp_path):
    texts = {"ZG-Engine v2.3.5": message_box("ZG-Engine v2.3.5 (c) 2009")}
    runner, _fake = _runner(tmp_path, GameBehaviour(popup=(4, "ZG-Engine v2.3.5", "#32770", 300, 150),
                                                    popup_closes_after=2), texts=texts)
    result = runner.launch(ALPHA)
    assert result.status == "PASS"
    assert result.details == ["A dialog box went away after 2 s while the game kept running (not counted): "
                              "'ZG-Engine v2.3.5' saying \"ZG-Engine v2.3.5 (c) 2009\""]


class Silent(FakeWindows):
    """A fake Windows that can't read controls (another platform)."""

    def __init__(self, *args, texts=None, **kwargs):
        super().__init__(*args, **kwargs)


class Unreadable(Silent):
    def control_texts(self, hwnd):
        raise OSError("access denied")


def test_a_box_that_cant_be_read_is_named_by_its_title(tmp_path):
    for n, fake_class in enumerate((Silent, Unreadable)):
        runner, _fake = _runner(tmp_path / str(n), GameBehaviour(popup=ERROR_BOX), fake_class=fake_class)
        assert runner.launch(ALPHA).reason == "Pop-up window appeared: 'ERROR'"


# ─── generate-media record ────────────────────────────────────────────────────

@pytest.fixture
def cfg(tmp_path, monkeypatch):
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


def _record(cfg, *behaviours, texts=None, count=1, **capture):
    fake = TalkingDesktop(Path(cfg.rocketlauncher_dir), list(behaviours), texts=texts)
    FakeSound.clock = fake
    tools = FakeTools(fake)
    plan = gamecapture.plan_capture(cfg, [genmedia.wheel_state(cfg, "NES")], count=count)
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    settings = gamecapture.CaptureSettings(**{"wait": 5, "settle": 10, "seconds": 20, **capture})
    results: list = []
    done = gamecapture.record(cfg, plan, settings, stage, fake, tools, sound_factory=FakeSound, cleanup="off",
                              on_result=lambda n, total, item, result, left: results.append(
                                  (item.game, result.status, result.reason)))
    return done, stage, results


def test_record_says_what_the_box_says_in_the_reason_and_the_report(cfg):
    done, stage, results = _record(cfg, GameBehaviour(popup=ERROR_BOX), texts={"ERROR": message_box(MISSING)})
    assert results == [("Alpha", "FAIL", f"Nothing saved: {SAYS_MISSING}")]
    assert stage.items == []
    rows = gametest.read_csv(done.run.run_dir / "results.csv")
    assert rows[0]["Reason"] == f"Nothing saved: {SAYS_MISSING}"
    assert MISSING in (done.run.run_dir / "results.json").read_text(encoding="utf-8")
    assert MISSING in (done.run.run_dir / "report.html").read_text(encoding="utf-8")


def test_a_box_that_comes_up_while_it_records_is_quoted(cfg):
    # Recording runs from about 9 s to 29 s; the box is up from 15 s to 17 s.
    behaviour = GameBehaviour(popup=(15, TC_TITLE, "#32770", 300, 150), popup_closes_after=2)
    _done, stage, results = _record(cfg, behaviour, texts={TC_TITLE: message_box(QUESTION, "&Yes", "&No")})
    assert results == [("Alpha", "FAIL", "Nothing saved: a dialog box came up while it was being recorded: "
                                         f'\'{TC_TITLE}\' saying "{QUESTION}"')]
    assert stage.items == []


def test_an_error_box_while_it_records_is_quoted(cfg):
    behaviour = GameBehaviour(popup=(15, "ERROR", "#32770", 300, 150))
    _done, _stage, results = _record(cfg, behaviour, texts={"ERROR": message_box(MISSING)})
    assert results == [("Alpha", "FAIL", f"Nothing saved: {SAYS_MISSING}")]


def test_the_run_stops_with_what_the_box_said(cfg):
    # The emulator shows the box before its window: the game never opens.
    box = GameBehaviour(window_after=None, popup=(2, "ERROR", "#32770", 300, 150))
    done, _stage, results = _record(cfg, box, box, box, texts={"ERROR": message_box(MISSING)}, count=3,
                                    stop_after_failures=2)
    assert [r[1] for r in results] == ["FAIL", "FAIL"]
    assert f"The last, NES > Bravo: {SAYS_MISSING}. Start one of them by hand" in done.halted


# ─── the Windows reader ───────────────────────────────────────────────────────

def test_control_texts_off_windows_raises(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(_win32.UnsupportedPlatform):
        _win32.control_texts(1234)


class FakeUser32:
    """Just enough user32 for :func:`spindoctor._win32.control_texts`."""

    def __init__(self, children):
        self.children = children        # (hwnd, class, style, text, visible, answers)
        self.parents: list = []

    def _child(self, hwnd):
        return next(c for c in self.children if c[0] == hwnd)

    def EnumChildWindows(self, parent, callback, _lparam):
        self.parents.append(parent)
        for c in self.children:
            if not callback(c[0], 0):
                break
        return True

    def IsWindowVisible(self, hwnd):
        return self._child(hwnd)[4]

    def GetClassNameW(self, hwnd, buf, size):
        buf.value = self._child(hwnd)[1]
        return len(buf.value)

    def GetWindowLongW(self, hwnd, index):
        assert index == -16
        style = self._child(hwnd)[2]
        return style - (1 << 32) if style >= 1 << 31 else style   # a signed LONG, as Windows gives it

    def SendMessageTimeoutW(self, hwnd, msg, size, address, flags, timeout, _answer):
        _h, _cls, _style, text, _visible, answers = self._child(hwnd)
        assert (msg, flags, timeout) == (0x000D, 0x0002, 500) and size > len(text)
        if not answers:
            return 0
        data = ctypes.create_unicode_buffer(text)
        ctypes.memmove(address, data, ctypes.sizeof(data))
        return 1


def test_control_texts_reads_each_visible_control_and_stops_at_one_that_hangs(monkeypatch):
    user32 = FakeUser32([
        (11, "Button", 0x50030001, "OK", True, True),
        (12, "Static", 0x50020003, "", True, True),                  # the icon: no text
        (13, "Static", 0x50022080, MISSING, True, True),
        (14, "Edit", 0x50810844, "hidden", False, True),            # not visible
        (15, "Edit", 0x50810844, "never read", True, False),       # its program doesn't answer
        (16, "Static", 0x50000000, "after it", True, True),
    ])
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_win32, "_user32", lambda: user32)
    monkeypatch.setitem(_win32._LIBS, "enum_proc", lambda fn: fn)
    assert _win32.control_texts(99) == [C("Button", 0x50030001, "OK"), C("Static", 0x50022080, MISSING)]
    assert user32.parents == [99]
    # No window: never every top-level window, which EnumChildWindows(NULL) would give.
    assert _win32.control_texts(0) == [] and user32.parents == [99]


def test_the_windows_platform_reads_controls_through_win32():
    platform = object.__new__(gametest.WindowsPlatform)
    platform._w = type("W", (), {"control_texts": staticmethod(lambda hwnd: [C("Static", 0, f"#{hwnd}")])})
    assert platform.control_texts(42) == [C("Static", 0, "#42")]


@windows_only
def test_control_texts_of_no_window_reads_nothing():
    assert _win32.control_texts(0) == []
    assert _win32.control_texts(0x7FFFFFF0) == []           # no such window
