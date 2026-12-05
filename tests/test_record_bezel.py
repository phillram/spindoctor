"""``generate-media record`` and a still border round the game.

RetroArch can draw a lit console bezel down both sides of a 4:3 game.  Black
and frozen are judged on the part of the take that is kept, and ``--crop
auto`` drops a border that is lit but never changes, as it drops black bars.
ffmpeg is faked (its command lines and logs), except in the last tests, which
use a real one when it is installed.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import spindoctor.config as config_mod
from spindoctor import clips, genmedia, media_scan

from tests.gametest_helpers import build_cabinet
from tests.test_gamecapture import MOVING, Desktop, FakeSound, FakeTools, _plan, _record

# ─── the brightest and darkest pictures ──────────────────────────────────────

W, H = 96, 54                   # a 16:9 take at a tenth of the analysis size; its 4:3 middle is x 12-84
BEZEL = (100, 97)               # lit, and never changed (a little noise)
GAME = (220, 10)                # changed
DARK = (3, 0)                   # black all through
PANEL = (150, 150)              # lit, never changed: a game's own score panel


def _pictures(paint, width=W, height=H):
    """The brightest and darkest pictures (PGM) of a take whose pixel ``(x, y)``
    was ``paint(x, y)`` = (brightest, darkest)."""
    hi, lo = bytearray(width * height), bytearray(width * height)
    for y in range(height):
        for x in range(width):
            hi[y * width + x], lo[y * width + x] = paint(x, y)
    head = b"P5\n%d %d\n255\n" % (width, height)
    return head + bytes(hi), head + bytes(lo)


def _border(paint, width=W, height=H):
    hi, lo = _pictures(paint, width, height)
    pixels = clips.read_pgm(hi)[2]
    box = clips.content_box(width, height, pixels)
    return clips.still_border(width, height, pixels, clips.read_pgm(lo)[2], box)


def _in_bezel(inside):
    """A bezel down both sides of the 4:3 middle, *inside* painting the middle."""
    return lambda x, y: BEZEL if x < 12 or x >= 84 else inside(x, y)


MIDDLE = ((12, 0, 84, 54), 4 / 3)


def test_tv_shapes():
    assert clips.tv_shape(960, 720) == 4 / 3 and clips.tv_shape(1280, 720) == 16 / 9
    assert clips.tv_shape(985, 720) == 4 / 3        # within 3%
    assert clips.tv_shape(1000, 720) is None and clips.tv_shape(1280, 1024) is None
    assert clips.tv_shape(0, 720) is None and clips.tv_shape(960, 0) is None
    assert clips.fit_size(1268, 944) == (640, 480)  # fit_size still snaps as before


def test_a_bezel_round_a_moving_game_is_a_still_border():
    assert _border(_in_bezel(lambda x, y: GAME)) == MIDDLE


def test_a_bezel_round_a_black_game_is_a_still_border():
    # Nothing changes anywhere, but the middle is dark and the sides are lit.
    assert _border(_in_bezel(lambda x, y: DARK)) == MIDDLE
    # A bezel whose top is dark too (a real Super Nintendo one): the dark rows
    # over the black game are part of its 4:3 picture.
    assert _border(lambda x, y: DARK if y < 3 else _in_bezel(lambda x, y: DARK)(x, y)) == MIDDLE
    hi, lo = _pictures(lambda x, y: DARK if y < 3 else _in_bezel(lambda x, y: DARK)(x, y))
    assert clips.crop_from_max_frame(hi, 1280, 720, lo) == (960, 720, 160, 0)
    # Dark bars inside the bezel's 4:3 (a letterboxed film) are the game's own picture.
    assert _border(_in_bezel(lambda x, y: GAME if 7 <= y < 47 else DARK)) == MIDDLE


def test_a_dark_stripe_in_the_bezel_or_the_game_doesnt_end_the_border():
    # An unlit line in the bezel art, and a game's own dark first columns (the NES's 8 pixels).
    assert _border(lambda x, y: DARK if x in (4, 5, 90) else _in_bezel(
        lambda x, y: DARK if x < 15 else GAME)(x, y)) == MIDDLE


def test_a_games_own_still_panel_on_one_side_stays_in():
    # The narrower side's band comes off both sides: the panel at x 12-24 is kept.
    assert _border(_in_bezel(lambda x, y: PANEL if x < 24 else GAME)) == MIDDLE


def test_noise_and_a_stray_pixel_dont_make_the_bezel_change():
    noisy = (100, 100 - clips.STILL)
    assert _border(lambda x, y: noisy if x < 12 or x >= 84 else GAME) == MIDDLE
    # One changed pixel in a column of the bezel isn't enough; two are.
    assert _border(lambda x, y: GAME if (x, y) == (3, 20) else _in_bezel(lambda x, y: GAME)(x, y)) == MIDDLE
    assert _border(lambda x, y: GAME if x == 3 and y in (20, 21) else _in_bezel(lambda x, y: GAME)(x, y)) is None


@pytest.mark.parametrize("paint", [
    lambda x, y: BEZEL if x < 12 else GAME,                             # one side only
    lambda x, y: PANEL if x < 24 or x >= 72 else GAME,                  # still edges framing a narrow middle
    lambda x, y: GAME,                                                  # everything moves
    lambda x, y: PANEL,                                                 # nothing moves: a title screen
    lambda x, y: PANEL if y < 6 or y >= 48 else GAME,                   # still rows above and below only
    lambda x, y: BEZEL if x < 1 or x >= 95 else GAME,                   # a frame line, under 2% wide
], ids=["one side", "narrow middle", "all moving", "all still", "above and below", "thin line"])
def test_a_game_that_isnt_in_a_bezel_keeps_its_edges(paint):
    assert _border(paint) is None


def test_a_handhelds_artwork_isnt_a_bezel():
    # Buttons that light at the edges of a 4:3 part of the artwork, a few LCD
    # segments in it, the rest lit and still: not a game, so nothing is cut.
    def handheld(x, y):
        if x in (12, 13, 82, 83) and 40 <= y < 44 or 40 <= x < 44 and 20 <= y < 24:
            return GAME
        return BEZEL if x < 12 or x >= 84 else PANEL

    assert _border(handheld) is None
    # A frame all round an LED panel: dark digits, a few lit segments, still labels.
    def scoreboard(x, y):
        if not (16 <= x < 80 and 3 <= y < 51):
            return BEZEL
        if y < 18:
            return PANEL
        return GAME if x % 8 == 0 and y % 6 == 0 else DARK

    assert _border(scoreboard) is None
    # But a dark game that changes little (stars on black) is a game.
    assert _border(_in_bezel(lambda x, y: GAME if (x + y) % 23 == 0 else DARK)) == MIDDLE


def test_a_games_still_rows_dont_cut_its_top_and_bottom():
    # A score line and a lives row that never changed, inside a bezel: only the sides go.
    assert _border(_in_bezel(lambda x, y: PANEL if y < 4 or y >= 50 else GAME)) == MIDDLE


def test_a_frame_all_round_is_dropped_when_the_rest_is_4_3():
    def framed(x, y):       # a 4:3 game 64x48 at (16, 3), framed on all four sides
        return GAME if 16 <= x < 80 and 3 <= y < 51 else BEZEL

    assert _border(framed) == ((16, 3, 80, 51), 4 / 3)
    hi, lo = _pictures(framed)
    w, h, x, y = clips.crop_from_max_frame(hi, 1280, 720, lo)
    assert clips.tv_shape(w, h) == 4 / 3 and (y, h) == (40, 640) and abs(x + w / 2 - 640) <= 2


def test_the_crop_is_the_bezels_exact_4_3_middle():
    hi, lo = _pictures(_in_bezel(lambda x, y: GAME))
    assert clips.crop_from_max_frame(hi, 1280, 720, lo) == (960, 720, 160, 0)
    assert clips.crop_from_max_frame(hi, 640, 360, lo) == (480, 360, 80, 0)
    # A blurred edge column a little into the bezel is snapped back to 4:3.
    hi, lo = _pictures(lambda x, y: (200, 50) if x == 11 else _in_bezel(lambda x, y: GAME)(x, y))
    assert clips.crop_from_max_frame(hi, 1280, 720, lo) == (960, 720, 160, 0)
    hi, lo = _pictures(_in_bezel(lambda x, y: DARK))
    assert clips.crop_from_max_frame(hi, 1280, 720, lo) == (960, 720, 160, 0)


def test_without_a_darkest_picture_only_black_bars_go():
    hi, _lo = _pictures(_in_bezel(lambda x, y: GAME))
    assert clips.crop_from_max_frame(hi, 1280, 720) is None
    assert clips.crop_from_max_frame(hi, 1280, 720, b"not a picture") is None
    other = _pictures(_in_bezel(lambda x, y: GAME), width=48, height=27)[1]
    assert clips.crop_from_max_frame(hi, 1280, 720, other) is None     # another size: not used
    # Black bars go as before, with or without it.
    bars, dark = _pictures(lambda x, y: GAME if 12 <= x < 84 else DARK)
    assert clips.crop_from_max_frame(bars, 1280, 720) == clips.crop_from_max_frame(bars, 1280, 720, dark) \
        == (960, 720, 160, 0)


# ─── what ffmpeg is asked ────────────────────────────────────────────────────

def test_the_darkest_picture_is_asked_for_beside_the_brightest():
    cmd = clips.analyze_command("ffmpeg", Path("take.mkv"), Path("take.max.pgm"), Path("take.min.pgm"))
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "split[m1][m2];[m1]lagfun=decay=1[mout];[m2]negate,lagfun=decay=1,negate[nout]" in graph
    assert cmd.count("-map") == 4 and cmd[-1] == "take.min.pgm" and "cropdetect" in graph


def test_a_part_is_cut_before_black_and_changes_are_judged():
    cmd = clips.analyze_command("ffmpeg", Path("take.mkv"), part=clips.part_filter((960, 720, 160, 0)))
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert graph.startswith("[0:v]crop=960:720:160:0,split=2[d][c];")
    assert "blackdetect" in graph and "mpdecimate" in graph and "cropdetect" not in graph
    middle = clips.analyze_command("ffmpeg", Path("take.mkv"), part=clips.MIDDLE_4_3)
    assert middle[middle.index("-filter_complex") + 1].startswith(f"[0:v]{clips.MIDDLE_4_3},split=2")
    assert "min(iw,trunc(ih*2/3)*2)" in clips.MIDDLE_4_3 and "trunc((iw-ow)/4)*2" in clips.MIDDLE_4_3


LOG = """
Input #0, matroska,webm, from 'take.mkv':
  Duration: 00:00:35.00, start: 0.000000, bitrate: 900 kb/s
  Stream #0:0: Video: h264 (High), yuv420p(progressive), 1280x720 [SAR 1:1 DAR 16:9], 30 fps
{body}
frame= 1050 fps=0.0 q=-0.0 Lsize=N/A time=00:00:35.00 bitrate=N/A speed= 90x
"""
BLACK_LOG = "[blackdetect] black_start:0 black_end:35 black_duration:35"
FROZEN_LOG = "lavfi.freezedetect.freeze_start: 0"


class FakeFfmpeg:
    """``Tools._run`` without ffmpeg: writes the asked-for pictures, answers
    *whole* for the take and *part* for a run that judges a part."""

    def __init__(self, whole="", part="", pictures=None, part_fails=False):
        self.whole, self.part, self.pictures, self.part_fails = whole, part, pictures, part_fails
        self.calls: list[list[str]] = []

    def __call__(self, cmd, timeout):
        self.calls.append(cmd)
        graph = cmd[cmd.index("-filter_complex") + 1]
        outputs = [Path(cmd[i + 1]) for i, arg in enumerate(cmd) if arg == "-y"]
        for out, data in zip(outputs, self.pictures or ()):
            out.write_bytes(data)
        if graph.startswith("[0:v]crop="):
            return subprocess.CompletedProcess(cmd, 1 if self.part_fails else 0, "",
                                               "" if self.part_fails else LOG.format(body=self.part))
        return subprocess.CompletedProcess(cmd, 0, "", LOG.format(body=self.whole))


def _tools(monkeypatch, run):
    tools = clips.Tools("ffmpeg", "ffprobe", " .. lagfun V->V ")
    monkeypatch.setattr(tools, "_run", run)
    return tools


def _take(tmp_path):
    take = tmp_path / "Alpha.mkv"
    take.write_bytes(b"take")
    return take


def test_auto_judges_the_game_inside_the_bezel(tmp_path, monkeypatch):
    # The whole picture stands still (a lit bezel round a black game); the middle is black.
    run = FakeFfmpeg(whole=FROZEN_LOG, part=BLACK_LOG + "\n" + FROZEN_LOG,
                     pictures=_pictures(_in_bezel(lambda x, y: DARK)))
    a = _tools(monkeypatch, run).analyze(_take(tmp_path), "auto")
    assert a.crop == (960, 720, 160, 0) and a.verdict == "the picture was black"
    assert len(run.calls) == 2 and "crop=960:720:160:0" in run.calls[1][run.calls[1].index("-filter_complex") + 1]
    assert not list(tmp_path.glob("*.pgm"))


def test_auto_judges_any_crop_it_keeps_but_runs_once_without_one(tmp_path, monkeypatch):
    bars = _pictures(lambda x, y: GAME if 12 <= x < 84 else DARK)
    run = FakeFfmpeg(whole=BLACK_LOG, part="", pictures=bars)
    a = _tools(monkeypatch, run).analyze(_take(tmp_path), "auto")
    assert a.crop == (960, 720, 160, 0) and a.verdict == "" and len(run.calls) == 2
    run = FakeFfmpeg(whole="", pictures=_pictures(lambda x, y: GAME))
    a = _tools(monkeypatch, run).analyze(_take(tmp_path), "auto")
    assert a.crop is None and a.verdict == "" and len(run.calls) == 1


def test_if_the_part_cant_be_read_the_whole_pictures_verdict_stands(tmp_path, monkeypatch):
    run = FakeFfmpeg(whole=FROZEN_LOG, pictures=_pictures(_in_bezel(lambda x, y: DARK)), part_fails=True)
    a = _tools(monkeypatch, run).analyze(_take(tmp_path), "auto")
    assert a.verdict == "the picture didn't move" and len(run.calls) == 2


def test_4_3_judges_the_middle_in_one_run(tmp_path, monkeypatch):
    run = FakeFfmpeg(part=BLACK_LOG)
    a = _tools(monkeypatch, run).analyze(_take(tmp_path), "4:3")
    graph = run.calls[0][run.calls[0].index("-filter_complex") + 1]
    assert len(run.calls) == 1 and graph.startswith(f"[0:v]{clips.MIDDLE_4_3},") and "lagfun" not in graph
    assert a.verdict == "the picture was black" and clips.choose_crop("4:3", a) == (960, 720, 160, 0)


def test_full_judges_everything_in_one_run(tmp_path, monkeypatch):
    run = FakeFfmpeg(whole=FROZEN_LOG)
    a = _tools(monkeypatch, run).analyze(_take(tmp_path), "full")
    graph = run.calls[0][run.calls[0].index("-filter_complex") + 1]
    assert len(run.calls) == 1 and graph.startswith("[0:v]split=2") and "lagfun" not in graph
    assert a.verdict == "the picture didn't move"


# ─── the recorder ────────────────────────────────────────────────────────────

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


class BezelTools(FakeTools):
    """A black game inside a lit bezel: the whole take only stands still, the
    part a crop keeps is black too."""

    def analyze(self, take, crop=None):
        super().analyze(take, crop)
        if crop == "full":
            return clips.Analysis(**dict(MOVING, crop=None, frozen=35.0))
        return clips.Analysis(**dict(MOVING, frozen=35.0, black=35.0))


@pytest.mark.parametrize("crop, status, reason, files", [
    ("auto", "FAIL", "Nothing saved: the picture was black", []),
    ("4:3", "FAIL", "Nothing saved: the picture was black", []),
    ("full", "WARN", "Still only: the picture didn't move", ["Media/NES/Video/Alpha.png"]),
])
def test_a_black_game_in_a_bezel_is_never_saved(tmp_path, home, crop, status, reason, files):
    cfg = build_cabinet(tmp_path)
    cfg.output_dir = str(tmp_path / "out")
    fake = Desktop(Path(cfg.rocketlauncher_dir), [])
    FakeSound.clock = fake
    tools = BezelTools(fake)
    _done, stage, results = _record(cfg, fake, tools, _plan(cfg, count=1), crop=crop)
    assert tools.crops == [crop]
    assert results == [("Alpha", status, reason)] and [i.file for i in stage.items] == files


# ─── the real ffmpeg, where there is one ─────────────────────────────────────

_FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(not (_FFMPEG and shutil.which("ffprobe")), reason="ffmpeg isn't installed")


def _made(tmp_path, source, name, seconds=4) -> Path:
    out = tmp_path / name
    subprocess.run([_FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", source, "-t", str(seconds),
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out)], check=True)
    return out


@real
def test_real_takes_with_a_bezel(tmp_path):
    tools = clips.Tools(_FFMPEG, shutil.which("ffprobe"))
    # Lit colour bars down both sides of the 4:3 middle, which is black.
    black = _made(tmp_path, "smptebars=s=1280x720:r=30[b];color=black:s=960x720:r=30[g];[b][g]overlay=160:0",
                  "black.mkv")
    assert not tools.analyze(black, "full").is_black
    assert tools.analyze(black, "4:3").is_black
    auto = tools.analyze(black, "auto")
    assert auto.crop == (960, 720, 160, 0) and auto.is_black
    # The same bezel round a moving game: kept out, and the game is usable.
    moving = _made(tmp_path, "smptebars=s=1280x720:r=30[b];testsrc2=s=960x720:r=30[g];[b][g]overlay=160:0",
                   "moving.mkv")
    a = tools.analyze(moving, "auto")
    assert a.verdict == "" and clips.choose_crop("auto", a) == (960, 720, 160, 0)
    # A wide game that moves everywhere keeps all of it.
    wide = tools.analyze(_made(tmp_path, "testsrc2=s=1280x720:r=30", "wide.mkv"), "auto")
    assert wide.verdict == "" and clips.choose_crop("auto", wide) is None
    assert not list(tmp_path.glob("*.pgm"))
