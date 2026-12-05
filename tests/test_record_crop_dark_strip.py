"""``generate-media record --crop auto`` and a dark scene's lit strip.

``auto`` crops a take to what lit up in its brightest picture.  A dark scene
can light only part of the game's screen for the whole take: a score bar at
the top, a portrait off to one side.  On a real cabinet 14 of 580 recorded
Casino stills came out as such strips (640x86 for one, only its "POINTS 0000"
bar).  Bars that scaling leaves are the same on both sides, so only those go
now.  ffmpeg is faked (its brightest picture and log), except in the last
test, which uses a real one when it is installed.
"""
from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

import spindoctor.config as config_mod
from spindoctor import clips, genmedia, media_scan

from tests.gametest_helpers import build_cabinet
from tests.test_gamecapture import MOVING, Desktop, FakeSound, FakeTools, _plan, _record

TAKE = (1280, 720)              # a full-screen take on a 16:9 screen
GAME = (960, 720, 160, 0)       # a 4:3 game in it, with even bars left and right


def _auto(crop, take=TAKE):
    return clips.choose_crop("auto", clips.Analysis(width=take[0], height=take[1], crop=crop))


def _brightest(*boxes, width=320, height=180):
    """The brightest picture (PGM) of a take, lit (200) inside *boxes*
    ``(left, top, right, bottom)``; 320x180 stands for a 1280x720 take, four
    take pixels to one."""
    px = bytearray(width * height)
    for left, top, right, bottom in boxes:
        for y in range(top, bottom):
            px[y * width + left:y * width + right] = bytes([200]) * (right - left)
    return b"P5\n%d %d\n255\n" % (width, height) + bytes(px)


# The run's strips: still size, and the game.  A still is its crop fitted into
# 640x480, so a 640-wide strip of the 960-wide game is 1.5 times as tall in the take.
STRIPS = [(86, "pokeresp"), (146, "mjyarou"), (162, "super21"), (176, "jokercrd"), (206, "jpcoin"),
          (214, "smoto20"), (222, "psailor2"), (268, "musicsrt"), (290, "cdrawpkr"), (306, "anithunt"),
          (324, "mjvegasa"), (328, "megacard"), (348, "maiko")]


@pytest.mark.parametrize("still_height, game", STRIPS)
def test_a_dark_scenes_strip_at_the_top_keeps_the_whole_screen(still_height, game):
    rows = -(-still_height * 3 // 2 // 4)               # its take rows, in the 180-row brightest picture
    found = clips.crop_from_max_frame(_brightest((40, 0, 280, rows)), *TAKE)
    w, h, x, y = found
    assert (w, x, y) == (960, 160, 0) and h < 540          # what lit up: the strip (the old crop)
    assert _auto(found) == GAME                            # kept: the game's whole screen


@pytest.mark.parametrize("top", [60, 160, 300, 476])
def test_a_strip_off_centre_keeps_the_whole_screen(top):
    # Bars of 160 left and right are the screen's; the rows above and below the
    # strip aren't the same, so they are the game's own, dark at the time.
    assert _auto((960, 244, 160, top)) == GAME


@pytest.mark.parametrize("left", [200, 450, 600, 700])
def test_a_portrait_off_to_one_side_keeps_the_whole_frame(left):
    # A 228x480 still: a portrait 342 wide and the full height, in a 4:3 game.
    # Dropping its narrower bar from both sides leaves no screen's shape, so
    # the whole frame is kept.
    assert _auto((342, 720, left, 0)) is None


def test_a_portrait_at_the_games_edge_finds_the_screens_bars():
    # It reaches the 4:3 game's left edge: the narrower bar is the screen's.
    assert _auto((342, 720, 160, 0)) == GAME
    assert _auto((342, 720, 778, 0)) == GAME           # its right edge


def test_lit_parts_floating_both_ways_keep_the_whole_frame():
    assert _auto((600, 400, 300, 100)) is None
    assert _auto((400, 300, 100, 60)) is None


@pytest.mark.parametrize("crop", [
    GAME,                                   # a 4:3 game
    (1280, 480, 0, 120),                    # two 4:3 screens side by side (8:3), letterboxed
    (480, 720, 400, 0),                     # two stacked: a 320x480 still
    (540, 720, 370, 0),                     # a vertical (3:4) game
    (960, 700, 160, 10),                    # thin even bars above and below: a 640x466 still
    (960, 630, 160, 46),                    # 640x420
    (510, 720, 386, 0),                     # a vertical game whose edges stay dark: 340x480
    (116, 720, 582, 0),                     # a handheld's narrow screen
    (320, 576, 480, 72),                    # a handheld whose own edges stay dark
    (1280, 100, 0, 310),                    # a row of cards across the screen
    (1280, 320, 0, 200),                    # three 4:3 screens side by side, letterboxed
])
def test_pictures_in_the_middle_keep_their_crop(crop):
    assert _auto(crop) == crop


def test_a_few_pixels_off_the_middle_is_still_the_middle():
    assert _auto((960, 720, 166, 0)) == (960, 720, 166, 0)         # rounding
    assert _auto((946, 720, 174, 0)) == (946, 720, 174, 0)         # 2% of the width apart


@pytest.mark.parametrize("crop, want", [
    ((860, 720, 260, 0), GAME),                         # a 4:3 game dark down its left side
    ((900, 720, 160, 0), GAME),                         # ... or its right
    ((900, 660, 220, 30), (960, 660, 160, 30)),         # ... with thin even bars above and below too
    ((800, 660, 290, 30), (900, 660, 190, 30)),         # ... a 4:3 game with its own border all round
    ((480, 720, 430, 0), (540, 720, 370, 0)),           # a vertical game whose score column stayed dark
    ((1280, 430, 0, 120), (1280, 480, 0, 120)),         # two screens side by side, dark along the bottom
])
def test_uneven_bars_that_leave_a_whole_screen_are_the_screens(crop, want):
    assert _auto(crop) == want


def test_a_whole_frame_is_kept_as_it_was():
    assert _auto((1278, 718, 0, 0)) is None
    assert _auto((1280, 129, 0, 0)) is None            # a strip at the top of a game that fills the take
    assert _auto((960, 129, 0, 0), take=(960, 720)) is None   # the game's own window
    assert _auto((-2, 720, 0, 0)) is None and _auto((960, 720, 400, 0)) is None   # outside the take


def test_the_other_ways_are_as_before():
    strip = clips.Analysis(width=1280, height=720, crop=(960, 130, 160, 0))
    assert clips.choose_crop("full", strip) is None
    assert clips.choose_crop("4:3", strip) == GAME
    assert clips.choose_crop("auto", clips.Analysis(width=1280, height=720)) is None


def test_cropdetects_crop_gets_the_same_guard():
    # Without ffmpeg's lagfun the crop comes from cropdetect's log.
    log = ("  Duration: 00:00:35.00, start: 0.000000, bitrate: 900 kb/s\n"
           "  Stream #0:0: Video: h264 (High), yuv420p(progressive), 1280x720, 30 fps\n"
           "[Parsed_cropdetect_1 @ 0] x1:160 x2:1119 y1:0 y2:129 crop=960:130:160:0\n")
    a = clips.parse_analysis(log)
    assert a.crop == (960, 130, 160, 0) and clips.choose_crop("auto", a) == GAME


# ─── the recorder: videos and stills alike ────────────────────────────────────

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


class StillTools(FakeTools):
    """FakeTools that also keep what each still was asked for."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stills: list = []

    def make_still(self, take, out, **kwargs):
        self.stills.append(kwargs)
        return super().make_still(take, out, **kwargs)


def _recorded(tmp_path, analysis, **capture):
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    fake = Desktop(Path(cfg.rocketlauncher_dir), [])
    FakeSound.clock = fake
    tools = StillTools(fake, clips.Analysis(**analysis))
    _done, stage, results = _record(cfg, fake, tools, _plan(cfg, count=1), **capture)
    return tools, stage, results


def test_a_recorded_video_keeps_the_whole_screen(tmp_path, home):
    tools, stage, results = _recorded(tmp_path, dict(MOVING, crop=(960, 130, 160, 0)))
    assert results[0][1] == "PASS" and [i.file for i in stage.items] == ["Media/NES/Video/Alpha.mp4"]
    assert tools.clips[0]["crop"] == GAME and tools.clips[0]["size"] == (640, 480)


def test_a_screenshot_keeps_the_whole_screen(tmp_path, home):
    tools, stage, results = _recorded(tmp_path, dict(MOVING, crop=(960, 130, 160, 0)), video=False)
    assert results[0][1:] == ("PASS", "Screenshot taken") and [i.file for i in stage.items] == [
        "Media/NES/Video/Alpha.png"]
    assert tools.stills[0]["crop"] == GAME and tools.stills[0]["size"] == (640, 480)


def test_a_portrait_off_to_one_side_is_recorded_whole(tmp_path, home):
    tools, _stage, _results = _recorded(tmp_path, dict(MOVING, crop=(342, 720, 450, 0)), video=False)
    assert tools.stills[0]["crop"] is None and tools.stills[0]["size"] == (640, 360)


# ─── the real ffmpeg, where there is one ─────────────────────────────────────

_FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(not (_FFMPEG and shutil.which("ffprobe")), reason="ffmpeg isn't installed")


@real
def test_a_real_take_of_a_dark_scene(tmp_path):
    # A 4:3 game on a 16:9 screen whose only lit part, all through the take,
    # is a blue score bar along its top, with something moving in it.
    take = tmp_path / "take.mkv"
    graph = ("color=black:s=960x720:r=30[b];color=c=0x2040ff:s=960x130:r=30[s];testsrc2=s=200x100:r=30[t];"
             "[s][t]overlay=380:15[st];[b][st]overlay=0:0,pad=1280:720:160:0:black")
    subprocess.run([_FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", graph, "-t", "4",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(take)], check=True)
    tools = clips.Tools(_FFMPEG, shutil.which("ffprobe"))
    a = tools.analyze(take)
    assert a.verdict == "" and (a.width, a.height) == TAKE
    crop = clips.choose_crop("auto", a)
    assert crop == GAME
    still = tools.make_still(take, tmp_path / "still.png", crop=crop, size=clips.fit_size(*crop[:2]))
    assert struct.unpack(">II", still.read_bytes()[16:24]) == (640, 480)
