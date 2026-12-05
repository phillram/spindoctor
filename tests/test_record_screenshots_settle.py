"""``generate-media record --screenshots`` waits ``--settle`` for a picture.

``--settle`` was ignored for stills: the wait for a picture that isn't black
and moves ran only for videos, so a still was taken right after ``--wait``.
On a real cabinet a run of 17 arcade games at ``--wait 20 --settle 100`` shot
every one 32-35 seconds after it started, as the default ``--settle 40`` did.
A still now waits for a picture that isn't black or nearly black (it needn't
move: many title screens stand still), and one still nearly black after all of
``--settle`` isn't saved.  ``--settle 0`` takes it at once, as before.

Driven by the launch tester's fake Windows and a fake ffmpeg, except the last
test, which uses a real one when it is installed.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import clips, gamecapture, genmedia, media_scan
from spindoctor._win32 import Shot
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import GameBehaviour, build_cabinet
from tests.test_gamecapture import MOVING, Desktop, FakeSound, FakeTools, _plan, _record

TW, TH = 160, 90                            # the thumbnail the recorder looks at, of a 1920x1080 screen
STILL = dict(MOVING, seconds=4.0, frozen=4.0)
KEPT = (960, 720, 160, 0)                   # what --crop auto keeps of MOVING
OPENED = 3 + 5                              # the fake game's window opens after 3 s, then --wait 5
SETTLE = 10                                 # _record's --settle


def picture(share: float, box=(0, 0, TW, TH)) -> bytes:
    """A BGRA thumbnail with *share* of *box* (``x0, y0, x1, y1``) lit, the rest black."""
    x0, y0, x1, y1 = box
    px = bytearray(TW * TH * 4)
    for k in range(round(share * (x1 - x0) * (y1 - y0))):
        i = ((y0 + k // (x1 - x0)) * TW + x0 + k % (x1 - x0)) * 4
        px[i:i + 3] = b"\xc8\xc8\xc8"
    return bytes(px)


def _shot(thumb: bytes) -> Shot:
    return Shot(192, 108, b"\x80\x90\xa0\x00" * (192 * 108), TW, TH, thumb, "fake")


class Screen(Desktop):
    """The fake Windows' screen: black until *lit_after* seconds after the
    launch, then a picture with *lit* of the game's window lit that never
    changes (a title screen).  With *desktop*, a lit desktop shows below the
    window all the time."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lit_after = 0.0
        self.lit = 0.3
        self.desktop = False

    def capture(self, thumb_width):
        self.shots += 1
        cur = self.current
        on = bool(cur) and self.t - cur["t0"] >= self.lit_after
        left, top, width, height = cur["b"].window if cur else (0, 0, 1920, 1080)
        box = (left * TW // 1920, top * TH // 1080, (left + width) * TW // 1920, (top + height) * TH // 1080)
        thumb = bytearray(picture(self.lit if on else 0.0, box))
        if self.desktop:
            band = picture(1.0, (0, 60, TW, TH))
            thumb = bytearray(max(a, b) for a, b in zip(thumb, band))
        pixels = b"\x80\x90\xa0\x00" * (192 * 108) if on else bytes(192 * 108 * 4)
        return Shot(192, 108, pixels, TW, TH, bytes(thumb), "fake")


class Looks(FakeTools):
    """The fake ffmpeg, whose still is *lit* lit (None: it can't say)."""

    def __init__(self, fake, *analyzes, lit=0.3, **kwargs):
        super().__init__(fake, *analyzes, **kwargs)
        self.lit = lit
        self.looked: list = []

    def still_lit(self, take, crop=None):
        assert take.read_bytes() == b"take"
        self.looked.append(crop)
        return self.lit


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


def _setup(tmp_path, *behaviors, analyzes=(STILL,), lit=0.3):
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    fake = Screen(Path(cfg.rocketlauncher_dir), list(behaviors))
    FakeSound.clock = fake
    tools = Looks(fake, *(clips.Analysis(**a) for a in analyzes), lit=lit)
    return cfg, fake, tools


def _started(fake, tools) -> list:
    """Seconds after each launch at which its take started."""
    started: list = []
    real = tools.start_take

    def start(*args, **kwargs):
        started.append(fake.t - fake.current["t0"])
        return real(*args, **kwargs)

    tools.start_take = start
    return started


def _stills(cfg, fake, tools, **capture):
    return _record(cfg, fake, tools, _plan(cfg, count=1, video=False), video=False, **capture)


# ─── what counts as nearly black ─────────────────────────────────────────────

def test_lit_share_counts_the_brightest_colour():
    assert clips.lit_share(b"") == 0.0
    assert clips.lit_share(bytes([0, 0, 0, 33, 33, 33])) == 0.5
    assert clips.lit_share(bytes([32, 32, 32])) == 0.0                     # LIT itself is dark
    assert clips.lit_share(bytes([0, 0, 200, 0, 0, 0])) == 0.5             # a blue screen is lit
    assert clips.lit_share(bytes([0, 0, 0, 255]) * 2, 4) == 0.0            # BGRA: the 4th byte is ignored
    assert clips.lit_share(bytes([0, 0, 0, 255, 90, 0, 0, 0]), 4) == 0.5


def test_nearly_black_is_a_few_letters_not_a_screen_of_words():
    # At 160x120: less than 96 lit pixels.  A blackjack game's own screen of
    # four words on black was 1.07% lit, the darkest of 580 arcade stills, and
    # every handheld LCD or LED game's clip had at least 1.26% lit (median).
    w, h = clips.LOOK_SIZE
    assert clips.NEARLY_BLACK * w * h == pytest.approx(96)
    assert clips.NEARLY_BLACK < 0.0107 / 2


def test_looks_dark_judges_the_games_window():
    assert gamecapture.looks_dark(None)
    assert gamecapture.looks_dark(_shot(picture(0.0)))
    assert gamecapture.looks_dark(_shot(picture(0.004)))                   # a few letters on black
    assert not gamecapture.looks_dark(_shot(picture(0.006)))
    assert not gamecapture.looks_dark(_shot(bytes([200, 0, 0, 0]) * (TW * TH)))   # a blue screen
    # Only the game's window counts: a lit desktop below it doesn't.
    below = picture(1.0, (0, 60, TW, TH))
    window, screen = (100, 50, 800, 600), (1920, 1080)
    assert not gamecapture.looks_dark(_shot(below))
    assert gamecapture.looks_dark(_shot(below), window, screen)
    assert not gamecapture.looks_dark(_shot(picture(0.3, (8, 4, 75, 55))), window, screen)
    # A window too small to judge on its own: the whole screen.
    assert not gamecapture.looks_dark(_shot(below), (0, 0, 10, 10), screen)


def test_a_still_is_looked_at_as_make_still_makes_it():
    cmd = clips.still_look_command("ffmpeg", Path("take.mkv"), Path("take.look.rgb"), crop=KEPT)
    assert cmd[cmd.index("-vf") + 1] == "thumbnail=300,crop=960:720:160:0,scale=160:120:flags=area,format=rgb24"
    assert cmd[cmd.index("-f") + 1] == "rawvideo" and cmd[-1] == "take.look.rgb"
    still = clips.still_command("ffmpeg", Path("take.mkv"), Path("still.png"), crop=KEPT)
    assert still[still.index("-vf") + 1].startswith("thumbnail=300,crop=960:720:160:0,scale=")
    plain = clips.still_look_command("ffmpeg", Path("take.mkv"), Path("take.look.rgb"))
    assert plain[plain.index("-vf") + 1] == "thumbnail=300,scale=160:120:flags=area,format=rgb24"


def test_still_lit_reads_ffmpegs_picture_and_tidies_up(tmp_path, monkeypatch):
    take = tmp_path / "take.mkv"
    take.write_bytes(b"take")
    tools = clips.Tools("ffmpeg", "ffprobe")
    w, h = clips.LOOK_SIZE
    answer = {"data": bytes([255, 255, 255]) * 96 + bytes(3 * (w * h - 96)), "code": 0}

    def run(cmd, timeout):
        if answer["data"] is not None:
            Path(cmd[-1]).write_bytes(answer["data"])
        return subprocess.CompletedProcess(cmd, answer["code"], "", "")

    monkeypatch.setattr(tools, "_run", run)
    assert tools.still_lit(take) == pytest.approx(96 / (w * h))
    assert not (tmp_path / "take.look.rgb").exists()
    # A short picture, none, or ffmpeg failing: no answer, and the still is judged as before.
    for data, code in ((b"\xff" * 30, 0), (None, 0), (bytes(3 * w * h), 1)):
        answer.update(data=data, code=code)
        assert tools.still_lit(take) is None, (data, code)
    assert not (tmp_path / "take.look.rgb").exists()

    def fails(cmd, timeout):
        raise clips.ClipError("ffmpeg took longer than 120 seconds")

    monkeypatch.setattr(tools, "_run", fails)
    assert tools.still_lit(take) is None


# ─── the wait ────────────────────────────────────────────────────────────────

def test_a_still_waits_out_a_black_screen(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path)
    fake.lit_after = OPENED + 5.0           # black for 5 s after --wait
    started = _started(fake, tools)
    _done, stage, results = _stills(cfg, fake, tools)
    assert OPENED + 5 <= started[0] <= OPENED + 7
    assert results == [("Alpha", "PASS", "Screenshot taken")]
    assert [i.file for i in stage.items] == ["Media/NES/Video/Alpha.png"] and tools.looked == [KEPT]


def test_a_title_screen_that_stands_still_is_taken_at_once(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path)     # lit at once, and never changes
    started = _started(fake, tools)
    _done, _stage, results = _stills(cfg, fake, tools)
    assert started[0] <= OPENED + 1 and results[0][1:] == ("PASS", "Screenshot taken")
    # A video still waits for it to move, all of --settle.
    cfg, fake, tools = _setup(tmp_path / "video", analyzes=(MOVING,))
    started = _started(fake, tools)
    _record(cfg, fake, tools, _plan(cfg, count=1))
    assert OPENED + SETTLE <= started[0] <= OPENED + SETTLE + 3 and tools.looked == []


def test_a_still_isnt_waited_past_settle(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path)
    fake.lit_after = 10_000.0               # black for good
    started = _started(fake, tools)
    _stills(cfg, fake, tools, settle=4)
    assert OPENED + 4 <= started[0] <= OPENED + 4 + 2


def test_a_window_is_judged_without_the_desktop_round_it(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, GameBehaviour(window=(100, 50, 800, 600)))
    fake.desktop = True                     # lit below the game's window all the time
    fake.lit_after = OPENED + 5.0
    started = _started(fake, tools)
    _stills(cfg, fake, tools)
    assert OPENED + 5 <= started[0] <= OPENED + 7 and tools.takes[0][2] == (100, 50, 800, 600)


# ─── what is saved ───────────────────────────────────────────────────────────

def test_a_nearly_black_still_isnt_saved(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, lit=0.001)
    fake.lit = 0.002                        # a word on black, all the time
    started = _started(fake, tools)
    _done, stage, results = _stills(cfg, fake, tools)
    assert started[0] >= OPENED + SETTLE    # it waited all of --settle for more
    assert results == [("Alpha", "FAIL", "Nothing saved: the picture was nearly black (only 0.1% of it lit)")]
    assert stage.items == [] and tools.looked == [KEPT]     # judged on the part that would be kept


def test_a_still_with_a_little_more_lit_is_saved(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, lit=clips.NEARLY_BLACK)
    _done, stage, results = _stills(cfg, fake, tools)
    assert results == [("Alpha", "PASS", "Screenshot taken")] and len(stage.items) == 1


def test_settle_0_takes_the_still_at_once_as_it_is(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, lit=0.001)
    fake.lit_after = 10_000.0
    started = _started(fake, tools)
    _done, stage, results = _stills(cfg, fake, tools, settle=0)
    assert started[0] <= OPENED + 1
    assert results == [("Alpha", "PASS", "Screenshot taken")] and tools.looked == []
    assert len(stage.items) == 1


@pytest.mark.parametrize("settle", [0, SETTLE])
def test_a_black_still_is_black_as_before(tmp_path, home, settle):
    cfg, fake, tools = _setup(tmp_path, analyzes=(dict(STILL, black=4.0),))
    _done, stage, results = _stills(cfg, fake, tools, settle=settle)
    assert results == [("Alpha", "FAIL", "Nothing saved: the picture was black")]
    assert stage.items == [] and tools.looked == []


def test_a_still_ffmpeg_cant_look_at_is_saved(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, lit=None)
    _done, stage, results = _stills(cfg, fake, tools)
    assert results == [("Alpha", "PASS", "Screenshot taken")] and len(stage.items) == 1


def test_a_videos_still_only_take_is_kept_as_before(tmp_path, home):
    # A video that didn't move still makes a still, nearly black or not.
    cfg, fake, tools = _setup(tmp_path, analyzes=(dict(MOVING, frozen=34.0),), lit=0.0)
    _done, stage, results = _record(cfg, fake, tools, _plan(cfg, count=1))
    assert results == [("Alpha", "WARN", "Still only: the picture didn't move")]
    assert [i.file for i in stage.items] == ["Media/NES/Video/Alpha.png"] and tools.looked == []


# ─── time and words ──────────────────────────────────────────────────────────

def test_the_estimate_counts_no_settle_for_a_still():
    # A still waits only while the picture is dark, which hardly any game is
    # after its wait; a video waits half of --settle, as before.
    assert gamecapture.CaptureSettings(video=False, wait=5, settle=600).per_game() == 5 + 4 + 18
    assert gamecapture.CaptureSettings(wait=5, settle=40).per_game() == 5 + 20 + 35 + 18


def test_the_help_and_the_plan_say_what_settle_does_for_a_still(tmp_path, home):
    help_text = " ".join(CliRunner().invoke(cli, ["generate-media", "record", "--help"]).output.split())
    assert "With --screenshots, for a picture that isn't black or nearly black" in help_text
    assert "(0 = take it at once, as it is)" in help_text
    cfg, _fake, _tools = _setup(tmp_path)
    save_config(cfg)
    out = " ".join(CliRunner().invoke(cli, ["generate-media", "record", "-s", "NES", "--screenshots",
                                            "--settle", "30"]).output.split())
    assert "A game whose picture is still black or nearly black after --wait gets up to 30 s more" in out
    for args in ((), ("--screenshots", "--settle", "0")):
        out = CliRunner().invoke(cli, ["generate-media", "record", "-s", "NES", *args]).output
        assert "takes over the screen" in out and "nearly black" not in out, args


# ─── the real ffmpeg, where there is one ─────────────────────────────────────

_FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(not (_FFMPEG and shutil.which("ffprobe")), reason="ffmpeg isn't installed")


@real
@pytest.mark.parametrize("draw, crop, nearly_black", [
    ("drawbox=x=600:y=350:w=48:h=10:color=white:t=fill", None, True),          # a word on black
    ("drawbox=x=440:y=300:w=400:h=40:color=white:t=fill", None, False),        # a line of big letters
    ("drawbox=x=0:y=0:w=1280:h=720:color=0x0000c0:t=fill", None, False),       # a blue screen
    ("drawbox=x=0:y=0:w=150:h=720:color=white:t=fill", KEPT, True),            # lit only outside the part kept
])
def test_a_real_take(tmp_path, draw, crop, nearly_black):
    take = tmp_path / "take.mkv"
    subprocess.run([_FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color=black:s=1280x720:r=30,{draw}",
                    "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(take)],
                   check=True)
    lit = clips.Tools(_FFMPEG, shutil.which("ffprobe")).still_lit(take, crop=crop)
    assert lit is not None and (lit < clips.NEARLY_BLACK) == nearly_black, lit
    assert not (tmp_path / "take.look.rgb").exists()
