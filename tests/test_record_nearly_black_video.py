"""``generate-media record`` doesn't save a nearly black video.

A take that was black but for a small loading icon in one corner was saved as
a game's video ("Recorded 35 s"): ffmpeg's blackdetect calls a picture black
only when 99.99% of it is dark, and the icon lit more than that, and the icon
spun, so the take didn't stand still either.  A video is now judged on its
take's brightest picture too (each pixel's brightest colour at any moment, cut
as the clip is): when all that ever lit up is a spot (less than
:data:`clips.SPOT` of it, in a box too small to be a game), it isn't saved.

Driven by the launch tester's fake Windows and a fake ffmpeg, except the last
tests, which use a real one when it is installed.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import clips, genmedia, media_scan
from spindoctor.cli import cli

from tests.test_gamecapture import MOVING, Desktop, FakeSound, FakeTools, _plan, _record

W, H = clips.LOOK_SIZE
KEPT = (960, 720, 160, 0)                   # what --crop auto keeps of MOVING


def picture(*boxes, colour=b"\xc8\xc8\xc8", step=1) -> bytes:
    """A W x H RGB picture, black but for *boxes* (``x0, y0, x1, y1``) lit in
    *colour*: every pixel, or every *step*-th of each row and column."""
    px = bytearray(W * H * 3)
    for x0, y0, x1, y1 in boxes:
        for y in range(y0, y1, step):
            for x in range(x0, x1, step):
                px[(y * W + x) * 3:(y * W + x) * 3 + 3] = colour
    return bytes(px)


# The loading icon of the cabinet's take: 11% x 19% of the picture, in the bottom-right corner.
ICON = (141, 92, 158, 115)


class Spots(FakeTools):
    """The fake ffmpeg, which says the take's brightest picture is a spot of
    *spot* (None: more lit up, or it can't say)."""

    def __init__(self, fake, *analyzes, spot=None, **kwargs):
        super().__init__(fake, *analyzes, **kwargs)
        self.spot = spot
        self.looked: list = []

    def video_spot(self, take, crop=None):
        assert take.read_bytes() == b"take"
        self.looked.append(crop)
        return self.spot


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


def _setup(tmp_path, analyzes=(MOVING,), spot=None):
    from tests.gametest_helpers import build_cabinet
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    fake = Desktop(Path(cfg.rocketlauncher_dir), [])
    FakeSound.clock = fake
    return cfg, fake, Spots(fake, *(clips.Analysis(**a) for a in analyzes), spot=spot)


# ─── what counts as a spot ───────────────────────────────────────────────────

def test_a_loading_icon_in_a_corner_is_a_spot():
    share = clips.lit_spot(picture(ICON))
    assert share == pytest.approx(17 * 23 / (W * H)) and share < clips.SPOT
    # Wherever it is, and whatever its colour: the brightest colour counts.
    assert clips.lit_spot(picture((70, 50, 87, 73))) == pytest.approx(share)
    assert clips.lit_spot(picture(ICON, colour=b"\x00\x00\xc0")) == pytest.approx(share)
    assert clips.lit_spot(picture(ICON, colour=b"\x20\x20\x20")) == 0.0      # LIT itself is dark
    # Nothing lit, or a few pixels too far apart to make a row or column: a spot too.
    assert clips.lit_spot(picture()) == 0.0
    assert clips.lit_spot(picture((5, 5, 6, 6), (100, 60, 101, 61))) == pytest.approx(2 / (W * H))


def test_what_a_game_lights_up_isnt_a_spot():
    # A line of words across the picture, a handheld's LEDs spread over its
    # screen, a tall game's narrow picture: little lit, but game-sized.
    assert clips.lit_spot(picture((20, 58, 140, 65))) is None                 # 75% x 6%, 4.4% lit
    assert clips.lit_spot(picture((40, 30, 120, 90), step=4)) is None         # LEDs over 48% x 48%, 1.6% lit
    assert clips.lit_spot(picture((72, 0, 84, 120), step=4)) is None          # 6% x 98%, 0.5% lit
    # Two lit things far apart make a game-sized box: not a spot (not covered).
    assert clips.lit_spot(picture((2, 100, 12, 110), ICON)) is None
    # A small picture fully lit is a spot below SPOT, and more from there up.
    assert clips.lit_spot(picture((0, 0, 18, 18))) == pytest.approx(18 * 18 / (W * H))
    assert clips.lit_spot(picture((0, 0, 40, 30))) is None                    # 25% x 25%: 6.25% lit


def test_spot_is_more_than_a_loading_icon():
    # The cabinet's loading icon lit 1.4% of its take's brightest picture, in a
    # box 11% x 19% of it.  Of 672 real recordings and wheel videos (handheld
    # LED and LCD games, Vectrex and vector arcade games among them) the least
    # lit were 2.8% and 3.2%, but every one in a box a game fills.
    assert 0.014 * 2 < clips.SPOT <= 0.05
    assert clips.SPOT > clips.NEARLY_BLACK
    leds = picture((0, 0, W, H), step=6)            # 2.8% lit, all over: a handheld's LEDs
    assert clips.lit_share(leds) < clips.SPOT and clips.lit_spot(leds) is None


def test_a_video_is_looked_at_as_make_clip_cuts_it():
    cmd = clips.video_look_command("ffmpeg", Path("take.mkv"), Path("take.brightest.rgb"), crop=KEPT)
    assert cmd[cmd.index("-vf") + 1] == ("fps=4,crop=960:720:160:0,scale=160:120:flags=area,"
                                         "format=gbrp,lagfun=decay=1,format=rgb24")
    assert cmd[-4:] == ["image2", "-c:v", "rawvideo", "take.brightest.rgb"] and "-update" in cmd
    clip = clips.clip_command("ffmpeg", Path("take.mkv"), Path("clip.mp4"), crop=KEPT)
    assert clip[clip.index("-vf") + 1].startswith("crop=960:720:160:0,scale=")
    plain = clips.video_look_command("ffmpeg", Path("take.mkv"), Path("take.brightest.rgb"))
    assert plain[plain.index("-vf") + 1] == "fps=4,scale=160:120:flags=area,format=gbrp,lagfun=decay=1,format=rgb24"


def test_video_spot_reads_ffmpegs_picture_and_tidies_up(tmp_path, monkeypatch):
    take = tmp_path / "take.mkv"
    take.write_bytes(b"take")
    tools = clips.Tools("ffmpeg", "ffprobe", _filters=" ... lagfun  V->V  Slowly update darker pixels.\n")
    answer = {"data": picture(ICON), "code": 0}
    ran: list = []

    def run(cmd, timeout):
        ran.append(cmd)
        if answer["data"] is not None:
            Path(cmd[-1]).write_bytes(answer["data"])
        return subprocess.CompletedProcess(cmd, answer["code"], "", "")

    monkeypatch.setattr(tools, "_run", run)
    assert tools.video_spot(take, crop=KEPT) == pytest.approx(17 * 23 / (W * H))
    assert "crop=960:720:160:0" in ran[-1][ran[-1].index("-vf") + 1]
    assert not (tmp_path / "take.brightest.rgb").exists()
    answer["data"] = picture((20, 58, 140, 64))         # more than a spot
    assert tools.video_spot(take) is None
    # A short picture, none, or ffmpeg failing: no answer, and the video is judged as before.
    for data, code in ((b"\xff" * 30, 0), (None, 0), (picture(ICON), 1)):
        answer.update(data=data, code=code)
        assert tools.video_spot(take) is None, (data, code)
    assert not (tmp_path / "take.brightest.rgb").exists()

    def fails(cmd, timeout):
        raise clips.ClipError("ffmpeg took longer than 180 seconds")

    monkeypatch.setattr(tools, "_run", fails)
    assert tools.video_spot(take) is None
    # An ffmpeg without lagfun isn't asked.
    monkeypatch.setattr(tools, "_run", run)
    ran.clear()
    old = clips.Tools("ffmpeg", "ffprobe", _filters=" ... scale  V->V  Scale the input video size.\n")
    monkeypatch.setattr(old, "_run", run)
    assert old.video_spot(take) is None and ran == []


# ─── what is saved ───────────────────────────────────────────────────────────

def test_a_take_black_but_for_a_loading_icon_isnt_saved(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, spot=0.0138)
    _done, stage, results = _record(cfg, fake, tools, _plan(cfg, count=1))
    assert results == [("Alpha", "FAIL",
                        "Nothing saved: the picture was nearly black (only 1.4% of it ever lit, in one small spot)")]
    assert stage.items == [] and tools.clips == []
    assert tools.looked == [KEPT]                   # judged on the part that would be kept


def test_a_take_lit_only_outside_the_part_kept_is_black(tmp_path, home):
    cfg, fake, tools = _setup(tmp_path, spot=0.0)
    _done, stage, results = _record(cfg, fake, tools, _plan(cfg, count=1))
    assert results == [("Alpha", "FAIL", "Nothing saved: the picture was black")] and stage.items == []


def test_a_dark_game_and_an_ordinary_one_are_saved(tmp_path, home):
    # More than a spot lit up at some moment (or ffmpeg can't say): saved as before.
    cfg, fake, tools = _setup(tmp_path, analyzes=(MOVING, MOVING), spot=None)
    _done, stage, results = _record(cfg, fake, tools, _plan(cfg, count=2))
    assert [r[1:] for r in results] == [("PASS", "Recorded 35 s, with sound")] * 2
    assert [i.file for i in stage.items] == ["Media/NES/Video/Alpha.mp4", "Media/NES/Video/Bravo.mp4"]
    assert tools.looked == [KEPT, KEPT]


@pytest.mark.parametrize("crop, kept", [("full", None), ("4:3", KEPT)])
def test_the_crop_asked_for_is_the_part_judged(tmp_path, home, crop, kept):
    cfg, fake, tools = _setup(tmp_path, spot=0.0138)
    _done, _stage, results = _record(cfg, fake, tools, _plan(cfg, count=1), crop=crop)
    assert results[0][1] == "FAIL" and tools.looked == [kept]


def test_takes_judged_otherwise_arent_looked_at(tmp_path, home):
    # Black or frozen takes are judged as before, and stills by their own check.
    for n, (analysis, video, verdict) in enumerate((
            (dict(MOVING, black=34.0), True, ("FAIL", "Nothing saved: the picture was black")),
            (dict(MOVING, frozen=34.0), True, ("WARN", "Still only: the picture didn't move")),
            (dict(MOVING, seconds=4.0, frozen=4.0), False, ("PASS", "Screenshot taken")))):
        cfg, fake, tools = _setup(tmp_path / str(n), analyzes=(analysis,), spot=0.0138)
        _done, _stage, results = _record(cfg, fake, tools, _plan(cfg, count=1, video=video), video=video)
        assert results[0][1:] == verdict and tools.looked == [], analysis


def test_the_help_says_a_nearly_black_picture_isnt_saved():
    help_text = " ".join(CliRunner().invoke(cli, ["generate-media", "record", "--help"]).output.split())
    assert "A black, nearly black or frozen picture, or another window in front, is never saved" in help_text


# ─── the real ffmpeg, where there is one ─────────────────────────────────────

_FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(not (_FFMPEG and shutil.which("ffprobe")), reason="ffmpeg isn't installed")

def _turns(x: int, y: int, size: int, every: float) -> str:
    """Four boxes round (*x*, *y*), one shown at a time for *every* seconds:
    a ring that turns."""
    spots = ((x, y), (x + size, y), (x + size, y + size), (x, y + size))
    return ",".join(f"drawbox=x={sx}:y={sy}:w={size}:h={size}:color=white:t=fill"
                    f":enable='eq(mod(floor(t/{every:g}),4),{n})'" for n, (sx, sy) in enumerate(spots))


# Black, with a green icon in the bottom-right corner whose ring turns, so the
# take doesn't stand still.
_ICON = "drawbox=x=1150:y=610:w=80:h=80:color=0x30c030:t=fill," + _turns(1160, 620, 30, 0.25)
# A few words at a time, a line at a time, down the screen: thin, but game-sized.
_WORDS = ",".join(f"drawbox=x=200:y={120 + n * 130}:w=880:h=8:color=white:t=fill:enable='eq(mod(floor(t),4),{n})'"
                  for n in range(4))


@real
@pytest.mark.parametrize("draw, crop, spot", [
    (_ICON, None, True),                                                         # the loading icon
    (_ICON, KEPT, True),                                                         # cut 4:3: black where kept
    (_WORDS, None, False),                                                       # words on black
    ("drawbox=x=160:y=0:w=960:h=720:color=0x303830:t=fill," + _turns(500, 300, 60, 0.5), None, False),  # dim
    ("testsrc2=s=1280x720", None, False),                                        # an ordinary picture
])
def test_a_real_take(tmp_path, draw, crop, spot):
    take = tmp_path / "take.mkv"
    source = f"{draw}:r=30" if draw.startswith("testsrc2") else f"color=black:s=1280x720:r=30,{draw}"
    subprocess.run([_FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", source, "-t", "6",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(take)], check=True)
    tools = clips.Tools(_FFMPEG, shutil.which("ffprobe"))
    tools.methods()
    if " lagfun " not in (tools._filters or ""):
        pytest.skip("this ffmpeg has no lagfun")
    found = tools.video_spot(take, crop=crop)
    assert (found is not None) == spot, found
    assert not (tmp_path / "take.brightest.rgb").exists()
    if spot and crop is None:
        # What was saved before: the take is neither black nor standing still.
        a = tools.analyze(take)
        assert not a.is_black and not a.is_frozen and a.verdict == "", a
