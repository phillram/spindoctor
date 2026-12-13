"""ffmpeg jobs for ``generate-media``: grab the screen, judge a take, make clips.

ffmpeg and ffprobe are found the way downloads find them
(``media._find_ffmpeg``): the ``ffmpeg_path`` setting, PATH, or beside the EXE.
Everything runs on the PC; nothing here opens a network connection.

Every ffmpeg is started without a window: a console window that opens while a
full-screen game runs takes the keyboard away from it.

The clips HyperSpin gets are H.264 Main, yuv420p, about 30 fps, faststart, with
AAC sound.  HyperSpin plays MP3 sound inside an MP4 silent.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import Config
from .media import _find_ffmpeg

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

CLIP_SIZE = (640, 480)          # the size most HyperSpin videos have; a clip fits inside it
FPS = 30
TAKE_WIDTH = 1280               # a take is recorded no wider than this
LARGEST_CLIP = (TAKE_WIDTH, TAKE_WIDTH * 3 // 4)    # record --size: a larger box would only stretch the take
MEAN_DB = -20.0                 # the loudness a clip's sound is brought to
PEAK_DB = -1.0
SILENT_DB = -60.0               # quieter than this is no sound at all
PLACEHOLDER_SECONDS = 8

GRAB_METHODS = ("ddagrab", "gdigrab")


class ClipError(RuntimeError):
    """ffmpeg is missing, or a job failed."""


def valid_video_size(size: tuple[int, int], maximum: tuple[int, int] = (3840, 2160)) -> bool:
    """Whether a video box has even sides within the supported bounds."""
    width, height = size
    return (160 <= width <= maximum[0] and 120 <= height <= maximum[1]
            and width % 2 == 0 and height % 2 == 0)


def _even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


def tv_shape(width: float, height: float) -> Optional[float]:
    """4:3 or 16:9 when *width* x *height* is within 3% of it, else None."""
    if width <= 0 or height <= 0:
        return None
    return next((shape for shape in (4 / 3, 16 / 9) if abs(width / height / shape - 1) <= 0.03), None)


def fit_size(width: int, height: int, box: tuple[int, int] = CLIP_SIZE) -> tuple[int, int]:
    """*width* x *height* scaled to fit inside *box*, with even sides.  A
    picture within 3% of 4:3 or 16:9 (a crop a few lines off) gets exactly
    that shape, as the wheel's other videos have."""
    if width <= 0 or height <= 0:
        return box
    shape = tv_shape(width, height)
    if shape:
        width, height = shape, 1.0
    scale = min(box[0] / width, box[1] / height)
    return (min(box[0], max(2, round(width * scale / 2) * 2)),
            min(box[1], max(2, round(height * scale / 2) * 2)))


# ─── what a take looks like ───────────────────────────────────────────────────

@dataclass
class Analysis:
    """What ffmpeg's filters found in a recording."""
    seconds: float = 0.0
    black: float = 0.0              # seconds of black picture
    frozen: float = 0.0             # seconds in which the picture didn't change
    crop: Optional[tuple[int, int, int, int]] = None    # width, height, x, y of the picture
    width: int = 0
    height: int = 0
    mean_db: Optional[float] = None     # None: no sound track
    peak_db: Optional[float] = None
    problem: str = ""               # why it can't be read

    @property
    def is_black(self) -> bool:
        return self.seconds > 0 and self.black >= self.seconds * 0.75

    @property
    def is_frozen(self) -> bool:
        return self.seconds > 0 and self.frozen >= self.seconds * 0.85

    @property
    def has_sound(self) -> bool:
        return self.mean_db is not None and self.mean_db > SILENT_DB

    @property
    def verdict(self) -> str:
        """Why this isn't a usable video, or ""."""
        if self.problem:
            return self.problem
        if self.seconds < 1:
            return "nothing was recorded"
        if self.is_black:
            return "the picture was black"
        if self.is_frozen:
            return "the picture didn't move"
        return ""


_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_DURATION_RE = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")
_SIZE_RE = re.compile(r"Stream #\d+:\d+.*?Video:.*?, (\d{2,5})x(\d{2,5})")
_BLACK_RE = re.compile(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)")
_CHANGE_RE = re.compile(r"\[Parsed_showinfo_\d+ @ [^\]]*\]\s*n:\s*\d+\s+pts:\s*\S+\s+pts_time:([\d.]+)")
FROZEN_AFTER = 2.0          # a picture unchanged this long is standing still
_FREEZE_START_RE = re.compile(r"freeze_start:\s*([\d.]+)")
_FREEZE_END_RE = re.compile(r"freeze_end:\s*([\d.]+)")
_CROP_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")
_MEAN_RE = re.compile(r"mean_volume:\s*(-?[\d.]+|-inf) dB")
_PEAK_RE = re.compile(r"max_volume:\s*(-?[\d.]+|-inf) dB")


_WHY_RE = re.compile(r"\b(error|fail\w*|denied|unknown|invalid|cannot|can't|couldn't|no such|not found)\b", re.I)


def why_failed(log: str) -> str:
    """The line of an ffmpeg log that says what went wrong: the first
    complaint, since the ones after it only follow from it."""
    lines = [re.sub(r"^\[[^\]]*\]\s*", "", line.strip()) for line in log.splitlines() if line.strip()]
    return next((line for line in lines if _WHY_RE.search(line)), lines[-1] if lines else "")


def _clock(match) -> float:
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def _db(text: str) -> float:
    return -120.0 if text == "-inf" else float(text)


def parse_analysis(text: str) -> Analysis:
    """:class:`Analysis` from the log of :func:`analyze_command`."""
    out = Analysis()
    times = [_clock(m) for m in _TIME_RE.finditer(text)]
    m = _DURATION_RE.search(text)
    out.seconds = max(times + ([_clock(m)] if m else []), default=0.0)
    m = _SIZE_RE.search(text)
    if m:
        out.width, out.height = int(m.group(1)), int(m.group(2))
    out.black = sum(float(b) - float(a) for a, b in _BLACK_RE.findall(text))
    changes = [float(v) for v in _CHANGE_RE.findall(text)]
    if changes:
        out.frozen = frozen_seconds(changes, out.seconds)
        return _rest(out, text)
    events = [(m.start(), "start", float(m.group(1))) for m in _FREEZE_START_RE.finditer(text)]
    events += [(m.start(), "end", float(m.group(1))) for m in _FREEZE_END_RE.finditer(text)]
    began: Optional[float] = None
    for _pos, what, at in sorted(events):
        if what == "start":
            began = at
        elif began is not None:
            out.frozen += max(0.0, at - began)
            began = None
    if began is not None:  # still frozen at the end
        out.frozen += max(0.0, out.seconds - began)
    return _rest(out, text)


def frozen_seconds(changes: list[float], seconds: float, still: float = FROZEN_AFTER) -> float:
    """How long a take of *seconds* stood still: the gaps of at least *still*
    seconds between the moments it changed (*changes*, from the start)."""
    out = 0.0
    last = 0.0
    for at in sorted(changes) + [seconds]:
        if at - last >= still:
            out += at - last
        last = max(last, at)
    return min(out, seconds)


def _rest(out: Analysis, text: str) -> Analysis:
    crops = _CROP_RE.findall(text)
    if crops:
        w, h, x, y = (int(v) for v in crops[-1])
        if plausible_crop(w, h, out.width, out.height):
            out.crop = (w, h, x, y)
    m = _MEAN_RE.search(text)
    if m:
        out.mean_db = _db(m.group(1))
    m = _PEAK_RE.search(text)
    if m:
        out.peak_db = _db(m.group(1))
    return out


def plausible_crop(w: int, h: int, width: int, height: int) -> bool:
    """Whether a *w* x *h* picture inside a *width* x *height* take is the game
    rather than a dark scene that made it look small.  A tall game (a vertical
    arcade game, a handheld's portrait screen) is narrow, and its own edges
    often stay dark (an unlit score), so at least 60% of the height and 5% of
    the width is a real picture; likewise a wide, short one.  Anything else
    under 40% of a side is taken for a dark scene, and the whole frame is kept.
    Where the picture sits is judged after this (:func:`centred_crop`)."""
    if not width or not height or w <= 0 or h <= 0:
        return False
    if w >= width * 0.4 and h >= height * 0.4:
        return True
    return (h >= height * 0.6 and w >= width * 0.05) or (w >= width * 0.6 and h >= height * 0.05)


# Where the picture sits.  A picture scaled to fit the screen is in the middle
# of it, so the black bars round it are the same on both sides, and only one
# way (left and right, or above and below).  A dark band wider on one side is
# the game's own picture, dark all through the take: a dark scene whose only
# lit part was a score bar at the top, a score that never lit up.
EVEN_BARS = 0.02        # bars no further apart than this share of the side (or 8 pixels, rounding) are the same
THIN_BAR = 0.05         # a bar no wider than this share of the side: the picture fills the take that way
# Whole screens: 4:3, a vertical 3:4, 16:9, and two 4:3 screens side by side.
SCREEN_SHAPES = (4 / 3, 3 / 4, 16 / 9, 8 / 3)


def _whole_screen(w: int, h: int) -> bool:
    return w > 0 and h > 0 and any(abs(w / h / shape - 1) <= 0.03 for shape in SCREEN_SHAPES)


def centred_crop(crop: tuple[int, int, int, int], width: int,
                 height: int) -> Optional[tuple[int, int, int, int]]:
    """The part of a *width* x *height* take to keep, from *crop* (``width,
    height, x, y`` of what lit up: :func:`crop_from_max_frame`, or
    cropdetect's), dropping only bars that scaling the picture left.

    Each way (left and right, above and below), bars the same on both sides
    (:data:`EVEN_BARS`) go, as found.  Where they aren't, the wider one is the
    game's own picture, dark all through the take, so that way keeps
    everything: a dark scene whose lit part was a strip at the top, or off to
    one side, keeps the whole frame rather than becoming that strip.  The
    narrower bar alone goes, from both sides, only when the picture fills the
    take the other way (bars of :data:`THIN_BAR` at most there: a picture
    scaled to fit has bars one way only) and what is left is a whole screen
    (:data:`SCREEN_SHAPES`, within 3%), with or without those thin bars: then
    it is the screen's bar, and a game whose own edge stays dark on one side
    loses only that.

    None when that keeps everything, or when the part kept is too small to be
    the game (:func:`plausible_crop`)."""
    w, h, x, y = crop
    ways = [(x, width - x - w, width), (y, height - y - h, height)]
    if not width or not height or w <= 0 or h <= 0 or min(min(a, b) for a, b, _side in ways) < 0:
        return None
    uneven = [abs(a - b) > max(8, EVEN_BARS * side) for a, b, side in ways]
    kept = [(0, side) if odd else (a, side - b) for odd, (a, b, side) in zip(uneven, ways)]
    for i, (a, b, side) in enumerate(ways):
        bar = min(a, b) // 2 * 2
        other_a, other_b, other_side = ways[1 - i]
        if not uneven[i] or not bar or min(other_a, other_b) > THIN_BAR * other_side:
            continue
        trial = list(kept)
        trial[i] = (bar, side - bar)
        sizes = [end - start for start, end in trial]
        filled = list(sizes)
        filled[1 - i] = other_side
        if _whole_screen(*sizes) or _whole_screen(*filled):
            kept = trial
    (left, right), (top, bottom) = kept
    w, h = _even(right - left), _even(bottom - top)
    if (w >= width - 8 and h >= height - 8) or not plausible_crop(w, h, width, height):
        return None
    return w, h, left, top


# The brightest picture of a take, a few frames a second (``lagfun`` with no
# decay keeps each pixel's brightest value): what lit up at any moment.
MAX_FRAME_WIDTH = 480
LIT = 32                    # brighter than this (of 255) is part of the picture
LIT_PIXELS = 2              # a row or column needs this many to count: one stray pixel doesn't


def read_pgm(data: bytes) -> Optional[tuple[int, int, bytes]]:
    """``(width, height, pixels)`` of a binary 8-bit PGM (``P5``), else None."""
    m = re.match(rb"P5\s+(?:#[^\n]*\n\s*)*(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m or int(m.group(3)) > 255:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    pixels = data[m.end():m.end() + w * h]
    return (w, h, pixels) if w and h and len(pixels) == w * h else None


def content_box(width: int, height: int, pixels: bytes, lit: int = LIT,
                count: int = LIT_PIXELS) -> Optional[tuple[int, int, int, int]]:
    """``(left, top, right, bottom)`` (right and bottom exclusive) of the rows
    and columns of a gray picture with at least *count* pixels brighter than
    *lit*; None when there are none.  Unlike ffmpeg's ``cropdetect``, which
    judges a row by its average, a score line or a row of LEDs on black counts."""
    rows = [0] * height
    cols = [0] * width
    for y in range(height):
        line = pixels[y * width:(y + 1) * width]
        n = 0
        for x, v in enumerate(line):
            if v > lit:
                cols[x] += 1
                n += 1
        rows[y] = n
    ys = [y for y, n in enumerate(rows) if n >= count]
    xs = [x for x, n in enumerate(cols) if n >= count]
    if not ys or not xs:
        return None
    return xs[0], ys[0], xs[-1] + 1, ys[-1] + 1


# A still border: lit, but the same all through the take, like the console
# bezel RetroArch can draw down both sides of a 4:3 game on a wide screen.  The
# take's darkest picture (``negate,lagfun,negate``: each pixel's darkest value)
# beside its brightest tells which pixels ever changed.
STILL = 16                  # brightest and darkest no further apart than this (of 255): the pixel never changed
BORDER = 0.02               # a still border is at least this share of the picture's width (height) on each side
# What a bezel frames is a game: at least this share of it changed (a game
# playing), or no more than that share is lit and still (a black or dark game).
# A handheld's artwork round its LCD, kept by mistake, is mostly lit and still.
GAME_CHANGED = 0.25
GAME_LIT_STILL = 0.05


def _tally(width: int, brightest: bytes, darkest: bytes,
           box: tuple[int, int, int, int]) -> tuple[list[int], list[int], list[int], list[int]]:
    """For each column and each row of *box*: how many of its pixels are lit
    (brighter than :data:`LIT` at their brightest), and how many changed (their
    brightest and darkest more than :data:`STILL` apart)."""
    left, top, right, bottom = box
    cols_lit, cols_moved = [0] * (right - left), [0] * (right - left)
    rows_lit, rows_moved = [0] * (bottom - top), [0] * (bottom - top)
    for j, y in enumerate(range(top, bottom)):
        start = y * width
        lit = moved = 0
        for i, (hi, lo) in enumerate(zip(brightest[start + left:start + right], darkest[start + left:start + right])):
            if hi > LIT:
                cols_lit[i] += 1
                lit += 1
            if hi - lo > STILL:
                cols_moved[i] += 1
                moved += 1
        rows_lit[j], rows_moved[j] = lit, moved
    return cols_lit, cols_moved, rows_lit, rows_moved


def _border(lit: list[int], moved: list[int], backwards: bool = False) -> int:
    """How many lines from one end (the last, *backwards*) a still border takes:
    up to its last lit line that never changed, before the first line that
    changed or the middle.  Dark lines in it (an unlit stripe of the bezel, a
    black game) don't end it."""
    n = len(lit)
    lines = range(n - 1, (n - 1) // 2, -1) if backwards else range(n // 2)
    reach = 0
    for k, i in enumerate(lines, 1):
        if moved[i] >= LIT_PIXELS:
            break
        if lit[i] >= LIT_PIXELS:
            reach = k
    return reach


def _like_a_game(width: int, brightest: bytes, darkest: bytes, box: tuple[int, int, int, int]) -> bool:
    """Whether *box* changed or stayed dark as a game does (:data:`GAME_CHANGED`,
    :data:`GAME_LIT_STILL`), rather than being mostly lit and still."""
    left, top, right, bottom = box
    changed = lit_still = 0
    for y in range(top, bottom):
        start = y * width
        for hi, lo in zip(brightest[start + left:start + right], darkest[start + left:start + right]):
            if hi - lo > STILL:
                changed += 1
            elif hi > LIT:
                lit_still += 1
    pixels = (right - left) * (bottom - top)
    return pixels > 0 and (changed >= GAME_CHANGED * pixels or lit_still <= GAME_LIT_STILL * pixels)


def still_border(width: int, height: int, brightest: bytes, darkest: bytes,
                 box: tuple[int, int, int, int]) -> Optional[tuple[tuple[int, int, int, int], float]]:
    """The part of *box* (``left, top, right, bottom`` of the lit picture, from
    :func:`content_box`) inside a still border, and the shape it has (4:3 or
    16:9); None when there is no such border.

    The border must run down both sides, at least :data:`BORDER` of the width
    each; a band above and below as well is dropped with it when what's left is
    then that shape.  The game is taken to sit in the middle, so the narrower
    side's band comes off both sides: a game's own score panel that never
    changed on one side stays in.  And what's left must be within 3% of 4:3 or
    16:9 (:func:`tv_shape`), the picture a bezel frames; otherwise nothing is
    dropped, so a game whose own still edges happen to frame a moving middle
    keeps them.  If that shape is only reached with the dark rows above and
    below *box* (a black game under a bezel whose top is dark), they are kept.
    Last, what's left must look like a game (:func:`_like_a_game`): a
    handheld's artwork can frame a 4:3 part of itself as well."""
    left, top, right, bottom = box
    if right - left < 4 or bottom - top < 4 or len(brightest) < width * height or len(darkest) < width * height:
        return None
    cols_lit, cols_moved, _rows_lit, _rows_moved = _tally(width, brightest, darkest, box)
    side = min(_border(cols_lit, cols_moved), _border(cols_lit, cols_moved, backwards=True))
    if side < max(1, BORDER * (right - left)):
        return None
    sides = (left + side, top, right - side, bottom)
    _cols_lit, _cols_moved, rows_lit, rows_moved = _tally(width, brightest, darkest, sides)
    end = min(_border(rows_lit, rows_moved), _border(rows_lit, rows_moved, backwards=True))
    kept = [sides, (left + side, 0, right - side, height)]
    if end >= max(1, BORDER * (bottom - top)):
        kept.insert(0, (left + side, top + end, right - side, bottom - end))
    for part in kept:
        shape = tv_shape(part[2] - part[0], part[3] - part[1])
        if shape and _like_a_game(width, brightest, darkest, part):
            return part, shape
    return None


def crop_from_max_frame(data: bytes, width: int, height: int,
                        darkest: bytes = b"") -> Optional[tuple[int, int, int, int]]:
    """The crop (``width, height, x, y`` of the take) that drops the black bars
    around a take whose brightest picture is the PGM *data*; None when it keeps
    everything, when the picture is all black, or when what's lit is too small
    to be the game (see :func:`plausible_crop`).  With the take's darkest
    picture (the PGM *darkest*), a still border (:func:`still_border`) goes
    too, and the rest is cut to exactly its 4:3 or 16:9."""
    pgm = read_pgm(data)
    if pgm is None or not width or not height:
        return None
    pw, ph, pixels = pgm
    box = content_box(pw, ph, pixels)
    if box is None:
        return None
    shape = None
    low = read_pgm(darkest) if darkest else None
    if low is not None and low[:2] == (pw, ph):
        inner = still_border(pw, ph, pixels, low[2], box)
        if inner is not None:
            box, shape = inner
    # Outward to whole, even take pixels: a small picture's edge pixel stands for a few of the take's.
    # Whole-number sums, so an edge that falls on a take pixel isn't pushed out by a floating-point hair.
    left = max(0, box[0] * width // pw // 2 * 2)
    top = max(0, box[1] * height // ph // 2 * 2)
    right = min(width, -(-box[2] * width // pw // 2) * 2)
    bottom = min(height, -(-box[3] * height // ph // 2) * 2)
    w, h = _even(right - left), _even(bottom - top)
    if left + w > width:
        left = max(0, width - w)
    if top + h > height:
        top = max(0, height - h)
    if shape:
        # Inside a bezel: its exact shape, as tall as found and round the same middle.
        middle = left + w / 2
        w = min(_even(width), max(2, round(h * shape / 2) * 2))
        left = max(0, min(width - w, int(middle - w / 2) // 2 * 2))
    if (w >= width - 8 and h >= height - 8) or not plausible_crop(w, h, width, height):
        return None
    return w, h, left, top


def gain_db(mean: Optional[float], peak: Optional[float]) -> float:
    """How much louder (or quieter) to make the sound: the mean to
    :data:`MEAN_DB`, unless that would push the peak over :data:`PEAK_DB`."""
    if mean is None:
        return 0.0
    gain = MEAN_DB - mean
    if peak is not None:
        gain = min(gain, PEAK_DB - peak)
    return round(max(-30.0, min(30.0, gain)), 1)


def choose_crop(mode: str, a: Analysis) -> Optional[tuple[int, int, int, int]]:
    """The part of a take to keep: ``auto`` drops black bars, only those the
    same on both sides (:func:`centred_crop`), ``4:3`` keeps the 4:3 middle,
    ``full`` keeps everything."""
    if not a.width or not a.height or mode == "full":
        return None
    if mode == "4:3":
        w = min(a.width, _even(a.height * 4 / 3))
        return None if w == a.width else (w, a.height, _even((a.width - w) / 2), 0)
    return centred_crop(a.crop, a.width, a.height) if a.crop else None


# ─── command lines (pure, so tests can read them) ─────────────────────────────

def grab_input(method: str, fps: int = FPS) -> list[str]:
    """ffmpeg's input options for the whole primary screen."""
    if method == "ddagrab":
        return ["-f", "lavfi", "-i", f"ddagrab=output_idx=0:framerate={fps}:draw_mouse=0"]
    return ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "0", "-i", "desktop"]


def _grab_filters(method: str, region: Optional[tuple[int, int, int, int]]) -> list[str]:
    filters = ["hwdownload", "format=bgra"] if method == "ddagrab" else []
    if region:
        left, top, width, height = region
        filters.append(f"crop={_even(width)}:{_even(height)}:{left}:{top}")
    return filters


def take_command(ffmpeg: str, method: str, out: Path, seconds: float,
                 region: Optional[tuple[int, int, int, int]] = None, fps: int = FPS) -> list[str]:
    """Record the screen (or the *region* ``left, top, width, height`` of it)."""
    filters = _grab_filters(method, region)
    filters += [f"scale='min({TAKE_WIDTH},iw)':-2", "format=yuv420p"]
    return ([ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-progress", "pipe:1"]
            + grab_input(method, fps)
            + ["-t", f"{seconds:g}", "-vf", ",".join(filters), "-an",
               "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "16", str(out)])


# A picture is black when at least this share of it is dark: under about 92
# lit pixels of 1280x720.  ffmpeg's own 0.98 calls a handheld's LCD, LEDs or
# VFD on a black screen black: in a full-screen take they light 0.3-2.5% of
# it, and a pinball's few LEDs 0.03-0.4%.
BLACK_PICTURE = 0.9999


def _blackdetect(seconds: float) -> str:
    return f"blackdetect=d={seconds:g}:pix_th=0.10:pic_th={BLACK_PICTURE:g}"


def probe_command(ffmpeg: str, method: str, seconds: float = 1.5,
                  region: Optional[tuple[int, int, int, int]] = None) -> list[str]:
    """Watch the screen for a moment, keeping nothing: is it black or frozen?"""
    filters = _grab_filters(method, region)
    filters += ["scale=320:-2", "format=yuv420p", _blackdetect(0.2),
                "freezedetect=n=-50dB:d=0.4"]
    return ([ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
            + grab_input(method)
            + ["-t", f"{seconds:g}", "-vf", ",".join(filters), "-an", "-f", "null", "-"])


# When the picture changes: ``mpdecimate`` passes only frames with an 8x8
# block that differs from the last one passed, ``showinfo`` logs their times.
# Unlike ``freezedetect``, which averages the change over the whole frame, a
# small ball or a few LEDs changing on black counts as movement.
CHANGES = "fps=10,mpdecimate=hi=256:lo=128:frac=0.33,showinfo"


# The part ``--crop 4:3`` keeps, as ffmpeg works it out: the 4:3 middle, as
# :func:`choose_crop` cuts it, or all of a take no wider than that.
MIDDLE_4_3 = "crop=w='min(iw,trunc(ih*2/3)*2)':h=ih:x='trunc((iw-ow)/4)*2':y=0"


def part_filter(crop: tuple[int, int, int, int]) -> str:
    """The ffmpeg filter that keeps *crop* (``width, height, x, y``)."""
    return "crop={}:{}:{}:{}".format(*crop)


def analyze_command(ffmpeg: str, take: Path, max_frame: Optional[Path] = None,
                    min_frame: Optional[Path] = None, part: str = "") -> list[str]:
    """Black, changing and crop findings in the log; with *max_frame*, also
    the take's brightest picture as a gray PGM there (needs ffmpeg's
    ``lagfun``), which :func:`crop_from_max_frame` reads the black bars from,
    and with *min_frame* too its darkest picture, for a still border.  *part*,
    a crop filter (:data:`MIDDLE_4_3`, :func:`part_filter`), judges only that
    part of the picture, and then the crop isn't looked for."""
    detect = _blackdetect(0.5) + ("" if part else ",cropdetect=limit=24:round=2:reset=0")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-i", str(take)]
    graph = (f"[0:v]{part + ',' if part else ''}split={3 if max_frame else 2}[d][c]{'[m]' if max_frame else ''};"
             f"[d]{detect}[dout];[c]{CHANGES}[cout]")
    if max_frame is not None:
        graph += f";[m]fps=4,scale={MAX_FRAME_WIDTH}:-2:flags=area,format=gray"
        graph += (",split[m1][m2];[m1]lagfun=decay=1[mout];[m2]negate,lagfun=decay=1,negate[nout]"
                  if min_frame is not None else ",lagfun=decay=1[mout]")
    cmd += ["-filter_complex", graph]
    cmd += ["-map", "[dout]", "-an", "-f", "null", "-", "-map", "[cout]", "-an", "-f", "null", "-"]
    if max_frame is not None:
        cmd += ["-map", "[mout]", "-an", "-update", "1", "-f", "image2", "-y", str(max_frame)]
        if min_frame is not None:
            cmd += ["-map", "[nout]", "-an", "-update", "1", "-f", "image2", "-y", str(min_frame)]
    return cmd


def volume_command(ffmpeg: str, sound: "SoundFile", skip: float, seconds: float) -> list[str]:
    return ([ffmpeg, "-hide_banner", "-nostdin"] + sound.input_args(skip)
            + ["-t", f"{seconds:g}", "-af", "volumedetect", "-f", "null", "-"])


@dataclass
class SoundFile:
    """Raw sound from :mod:`spindoctor._loopback`."""
    path: Path
    sample_format: str      # ffmpeg's name: f32le, s16le, s24le, s32le
    rate: int
    channels: int

    def input_args(self, skip: float = 0.0) -> list[str]:
        args = ["-ss", f"{skip:.3f}"] if skip > 0 else []
        return args + ["-f", self.sample_format, "-ar", str(self.rate), "-ac", str(self.channels),
                       "-i", str(self.path)]


_VIDEO_OUT = ["-c:v", "libx264", "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p"]
_SOUND_OUT = ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]


def clip_command(ffmpeg: str, take: Path, out: Path, *, crop=None, size: tuple[int, int] = CLIP_SIZE,
                 sound: Optional[SoundFile] = None, sound_skip: float = 0.0, gain: float = 0.0,
                 seconds: Optional[float] = None) -> list[str]:
    """The finished clip from a take and, with *sound*, its sound."""
    filters = []
    if crop:
        filters.append("crop={}:{}:{}:{}".format(*crop))
    filters += [f"scale={size[0]}:{size[1]}:flags=lanczos", "setsar=1", f"fps={FPS}"]
    cmd = [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(take)]
    if sound:
        cmd += sound.input_args(sound_skip)
    cmd += ["-map", "0:v:0"]
    if sound:
        cmd += ["-map", "1:a:0"]
    cmd += ["-vf", ",".join(filters)] + _VIDEO_OUT + [
        "-preset", "medium", "-crf", "21", "-maxrate", "2500k", "-bufsize", "5000k"]
    if sound:
        cmd += ["-af", f"volume={gain:g}dB,aresample=async=1"] + _SOUND_OUT + ["-shortest"]
    if seconds:
        cmd += ["-t", f"{seconds:g}"]
    return cmd + ["-movflags", "+faststart", str(out)]


def still_command(ffmpeg: str, take: Path, out: Path, *, crop=None,
                  size: tuple[int, int] = CLIP_SIZE) -> list[str]:
    """One typical frame of a take as a PNG."""
    filters = ["thumbnail=300"]
    if crop:
        filters.append("crop={}:{}:{}:{}".format(*crop))
    filters.append(f"scale={size[0]}:{size[1]}:flags=lanczos")
    return [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(take),
            "-vf", ",".join(filters), "-frames:v", "1", "-update", "1", str(out)]


def frame_command(ffmpeg: str, video: Path, out: Path, at: float) -> list[str]:
    """The frame *at* seconds into *video*, at its own size, as a PNG (a
    launch screen's background)."""
    return [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-ss", f"{max(0.0, at):.3f}",
            "-i", str(video), "-frames:v", "1", "-update", "1", str(out)]


# A still is nearly black when less than this share of it is lit: at 160x120,
# fewer than 96 pixels with a colour brighter than LIT, so a few letters on
# black.  Only that: a game's own screen can be a few words on black (1% lit),
# and a handheld's LCD or LEDs on black more, so neither is refused.
NEARLY_BLACK = 0.005
LOOK_SIZE = (160, 120)


def lit_share(pixels: bytes, channels: int = 3, lit: int = LIT) -> float:
    """The share of the pixels of *pixels* (*channels* bytes each: RGB, or
    BGRA with 4, whose last byte is ignored) with a colour brighter than *lit*.
    The brightest colour, not the brightness: a blue screen is lit."""
    n = len(pixels) // channels
    if not n:
        return 0.0
    count = 0
    for i in range(0, n * channels, channels):
        if pixels[i] > lit or pixels[i + 1] > lit or pixels[i + 2] > lit:
            count += 1
    return count / n


def still_look_command(ffmpeg: str, take: Path, out: Path, *, crop=None,
                       size: tuple[int, int] = LOOK_SIZE) -> list[str]:
    """The frame :func:`still_command` picks, cut the same way, small, as raw
    RGB: what :func:`lit_share` judges a still on."""
    filters = ["thumbnail=300"]
    if crop:
        filters.append("crop={}:{}:{}:{}".format(*crop))
    filters += [f"scale={size[0]}:{size[1]}:flags=area", "format=rgb24"]
    return [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(take),
            "-vf", ",".join(filters), "-frames:v", "1", "-f", "rawvideo", str(out)]


# A video is nearly black when all that lit up at any moment of its take is a
# spot: less than this share of the part kept, with nothing lit outside a box
# too small to be a game (see plausible_crop).  A loading icon in a corner is
# (1.4%, in a box 11% x 19% of the picture).  The take's brightest picture is
# judged, not its moments: one moment of a game is often a few words on black,
# but over a take a game lights up a box a game fills, however little of it (a
# handheld's LEDs 2.8%, Spacewar's lines 3.2%).
SPOT = 0.05


def lit_spot(pixels: bytes, size: tuple[int, int] = LOOK_SIZE) -> Optional[float]:
    """How much of the RGB picture *pixels* (*size*) is lit (:func:`lit_share`)
    when that is only a spot: less than :data:`SPOT`, with nothing lit outside
    a box too small to be a game.  None when more of it is lit."""
    share = lit_share(pixels)
    if share >= SPOT:
        return None
    w, h = size
    box = content_box(w, h, bytes(map(max, pixels[0::3], pixels[1::3], pixels[2::3])))
    if box is not None and plausible_crop(box[2] - box[0], box[3] - box[1], w, h):
        return None
    return share


def video_look_command(ffmpeg: str, take: Path, out: Path, *, crop=None,
                       size: tuple[int, int] = LOOK_SIZE) -> list[str]:
    """The take's brightest picture, cut as :func:`clip_command` cuts it,
    small, as raw RGB: each pixel's brightest colour at any moment, 4 frames a
    second (``lagfun`` with no decay, on the red, green and blue planes).  What
    :func:`lit_spot` judges a video on."""
    filters = ["fps=4"]
    if crop:
        filters.append("crop={}:{}:{}:{}".format(*crop))
    filters += [f"scale={size[0]}:{size[1]}:flags=area", "format=gbrp", "lagfun=decay=1", "format=rgb24"]
    return [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(take),
            "-vf", ",".join(filters), "-an", "-update", "1", "-f", "image2", "-c:v", "rawvideo", str(out)]


def card_clip_command(ffmpeg: str, card: Path, out: Path,
                      seconds: int = PLACEHOLDER_SECONDS) -> list[str]:
    """A still card as an MP4.  No B-frames: with a picture that never changes
    they delay the first frame on old decoders.  A silent sound track, so
    HyperSpin treats it like its other videos."""
    return ([ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
             "-loop", "1", "-framerate", str(FPS), "-i", str(card),
             "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", str(seconds)]
            + _VIDEO_OUT + ["-preset", "medium", "-crf", "24", "-bf", "0", "-g", str(FPS)]
            + ["-c:a", "aac", "-b:a", "64k", "-shortest", "-movflags", "+faststart", str(out)])


# A wheel's Main Menu video: this long from each of its clips, from this far in
# (past a game's opening), with fades this long between them.
MONTAGE_PIECE = 7.5
MONTAGE_FROM = 8.0
MONTAGE_FADE = 0.4


@dataclass
class Piece:
    """One clip of a montage, and where its part starts."""
    path: Path
    start: float = MONTAGE_FROM
    sound: bool = True


def piece_start(duration: float, seconds: float = MONTAGE_PIECE, start: float = MONTAGE_FROM) -> float:
    """Where a part of *seconds* starts in a clip of *duration*: *start* in,
    earlier when the clip is too short for that."""
    return round(max(0.0, min(start, duration - seconds)), 2) if duration > 0 else 0.0


def montage_command(ffmpeg: str, pieces: list[Piece], out: Path, *, seconds: float = MONTAGE_PIECE,
                    size: tuple[int, int] = CLIP_SIZE) -> list[str]:
    """*seconds* of each piece, kept in shape inside *size* (black bars), with
    short fades, one after another, with their sound; a piece without sound
    gets silence, so every part has a sound track to join."""
    w, h = size
    fade_out = max(0.0, seconds - MONTAGE_FADE)
    cmd = [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error"]
    for p in pieces:
        cmd += ["-ss", f"{p.start:g}", "-t", f"{seconds:g}", "-i", str(p.path)]
    graph = []
    for i, p in enumerate(pieces):
        graph.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                     f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},format=yuv420p,setpts=PTS-STARTPTS,"
                     f"fade=t=in:st=0:d={MONTAGE_FADE:g},fade=t=out:st={fade_out:g}:d={MONTAGE_FADE:g}[v{i}]")
        sound = f"[{i}:a]aresample=44100,aformat=channel_layouts=stereo," if p.sound else \
            "anullsrc=r=44100:cl=stereo,"
        graph.append(f"{sound}atrim=duration={seconds:g},asetpts=PTS-STARTPTS,apad=whole_dur={seconds:g},"
                     f"afade=t=in:st=0:d={MONTAGE_FADE:g},afade=t=out:st={fade_out:g}:d={MONTAGE_FADE:g}[a{i}]")
    graph.append("".join(f"[v{i}][a{i}]" for i in range(len(pieces))) + f"concat=n={len(pieces)}:v=1:a=1[v][a]")
    return (cmd + ["-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]"] + _VIDEO_OUT
            + ["-preset", "medium", "-crf", "21", "-maxrate", "2500k", "-bufsize", "5000k"] + _SOUND_OUT
            + ["-movflags", "+faststart", str(out)])


def card_flv_command(ffmpeg: str, card: Path, out: Path, seconds: int = 5) -> list[str]:
    """A still card as the Flash video HyperSpin's own ``No Video.flv`` is."""
    return [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
            "-loop", "1", "-framerate", "25", "-i", str(card), "-t", str(seconds),
            "-c:v", "flv", "-q:v", "3", "-g", "25", "-an", str(out)]


# ─── running ffmpeg ───────────────────────────────────────────────────────────

class Take:
    """A recording in progress."""

    def __init__(self, proc: subprocess.Popen, started: float):
        self.proc = proc
        self.started = started
        self.first_frame: Optional[float] = None    # time.time() of the first recorded frame
        self._errors: list[str] = []
        self._threads = [threading.Thread(target=self._read_progress, daemon=True),
                         threading.Thread(target=self._read_errors, daemon=True)]
        for t in self._threads:
            t.start()

    def _read_progress(self) -> None:
        frames = 0
        for line in self.proc.stdout or ():
            key, _eq, value = line.strip().partition("=")
            if key == "frame" and value.isdigit():
                frames = int(value)
            elif key == "progress" and frames and self.first_frame is None:
                self.first_frame = time.time() - frames / FPS

    def _read_errors(self) -> None:
        for line in self.proc.stderr or ():
            if line.strip():
                self._errors.append(line.strip())
                del self._errors[20:]

    def running(self) -> bool:
        return self.proc.poll() is None

    @property
    def error(self) -> str:
        return why_failed("\n".join(self._errors))

    def finish(self, timeout: float = 20) -> bool:
        """Wait for the recording to be written; False if it had to be ended."""
        try:
            self.proc.wait(timeout=timeout)
            ok = True
        except subprocess.TimeoutExpired:
            self.kill()
            ok = False
        for t in self._threads:
            t.join(timeout=2)
        return ok

    def kill(self) -> None:
        try:
            self.proc.kill()
            self.proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _remove(*paths: Optional[Path]) -> None:
    for path in paths:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass


@dataclass
class Tools:
    """ffmpeg on this PC."""
    ffmpeg: str
    ffprobe: str
    _filters: Optional[str] = field(default=None, repr=False)

    def _run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout,
                                  creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired as exc:
            raise ClipError(f"ffmpeg took longer than {timeout:g} seconds") from exc
        except OSError as exc:
            raise ClipError(f"Couldn't run ffmpeg ({self.ffmpeg}): {exc}") from exc

    def _make(self, cmd: list[str], out: Path, timeout: float) -> Path:
        out.parent.mkdir(parents=True, exist_ok=True)
        done = self._run(cmd, timeout)
        if done.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            try:
                out.unlink()
            except OSError:
                pass
            raise ClipError(f"ffmpeg couldn't make {out.name}: {why_failed(done.stderr or '') or 'no reason given'}")
        return out

    def methods(self) -> list[str]:
        """The ways this ffmpeg can record the screen, best first."""
        if self._filters is None:
            try:
                self._filters = self._run([self.ffmpeg, "-hide_banner", "-filters"], 20).stdout or ""
            except ClipError:
                self._filters = ""
        return [m for m in GRAB_METHODS if m != "ddagrab" or " ddagrab " in self._filters]

    def probe(self, method: str, region=None) -> Analysis:
        """A moment of the screen through *method*."""
        try:
            done = self._run(probe_command(self.ffmpeg, method, region=region), 20)
        except ClipError as exc:
            return Analysis(problem=str(exc))
        if done.returncode != 0:
            return Analysis(problem=why_failed(done.stderr) or "ffmpeg couldn't record the screen")
        a = parse_analysis(done.stderr)
        a.seconds = a.seconds or 1.5
        return a

    def start_take(self, method: str, out: Path, seconds: float, region=None) -> Take:
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(
                take_command(self.ffmpeg, method, out, seconds, region), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            raise ClipError(f"Couldn't run ffmpeg ({self.ffmpeg}): {exc}") from exc
        return Take(proc, time.time())

    def analyze(self, take: Path, crop: str = "auto") -> Analysis:
        """What *take* shows, black and frozen judged on the part ``--crop``
        *crop* keeps: with ``4:3`` the middle, in the same run; with ``auto``
        the part :func:`choose_crop` keeps, judged again on its own when that
        is less than the whole take, since a lit bezel round a black game
        makes the whole picture not black."""
        if not take.is_file() or take.stat().st_size == 0:
            return Analysis(problem="nothing was recorded")
        self.methods()      # reads the filter list once
        pictures = crop == "auto" and " lagfun " in (self._filters or "")
        max_frame = take.with_name(take.stem + ".max.pgm") if pictures else None
        min_frame = take.with_name(take.stem + ".min.pgm") if pictures else None
        try:
            done = self._run(analyze_command(self.ffmpeg, take, max_frame, min_frame,
                                             part=MIDDLE_4_3 if crop == "4:3" else ""), 180)
        except ClipError as exc:
            _remove(max_frame, min_frame)
            return Analysis(problem=str(exc))
        a = parse_analysis(done.stderr)
        if max_frame is not None and min_frame is not None:
            brightest, darkest = _read(max_frame), _read(min_frame)
            _remove(max_frame, min_frame)
            if done.returncode == 0 and brightest and a.width and a.height:
                # The brightest picture knows the bars better than cropdetect's averages.
                a.crop = crop_from_max_frame(brightest, a.width, a.height, darkest)
        kept = choose_crop(crop, a) if crop == "auto" else None
        if kept and done.returncode == 0 and not a.problem and a.seconds >= 1:
            self._judge(take, kept, a)
        return a

    def _judge(self, take: Path, part: tuple[int, int, int, int], a: Analysis) -> None:
        """*a*'s black and frozen, from *part* of the take alone.  If that
        can't be read, *a* keeps the whole picture's."""
        try:
            done = self._run(analyze_command(self.ffmpeg, take, part=part_filter(part)), 180)
        except ClipError:
            return
        b = parse_analysis(done.stderr)
        if done.returncode == 0 and b.seconds >= 1:
            a.black, a.frozen = b.black, b.frozen

    def volume(self, sound: SoundFile, skip: float, seconds: float) -> tuple[Optional[float], Optional[float]]:
        """``(mean, peak)`` in dB, ``(None, None)`` when it can't be read."""
        try:
            done = self._run(volume_command(self.ffmpeg, sound, skip, seconds), 60)
        except ClipError:
            return None, None
        a = parse_analysis(done.stderr)
        return a.mean_db, a.peak_db

    def make_clip(self, take: Path, out: Path, **kwargs) -> Path:
        return self._make(clip_command(self.ffmpeg, take, out, **kwargs), out, 300)

    def make_still(self, take: Path, out: Path, **kwargs) -> Path:
        return self._make(still_command(self.ffmpeg, take, out, **kwargs), out, 120)

    def make_frame(self, video: Path, out: Path, at: float) -> Path:
        return self._make(frame_command(self.ffmpeg, video, out, at), out, 60)

    def still_lit(self, take: Path, crop=None) -> Optional[float]:
        """How much of the still :meth:`make_still` makes of *take* with *crop*
        is lit (:func:`lit_share`); None when ffmpeg can't say."""
        look = take.with_name(take.stem + ".look.rgb")
        try:
            done = self._run(still_look_command(self.ffmpeg, take, look, crop=crop), 120)
            data = look.read_bytes() if done.returncode == 0 else b""
        except (ClipError, OSError):
            data = b""
        try:
            look.unlink()
        except OSError:
            pass
        w, h = LOOK_SIZE
        return lit_share(data) if len(data) == w * h * 3 else None

    def video_spot(self, take: Path, crop=None) -> Optional[float]:
        """How much of the clip :meth:`make_clip` makes of *take* with *crop*
        ever lit up, when that is only a spot (:func:`lit_spot` of its
        brightest picture); None when more lit up, or ffmpeg can't say."""
        self.methods()      # reads the filter list once
        if " lagfun " not in (self._filters or ""):
            return None
        look = take.with_name(take.stem + ".brightest.rgb")
        try:
            done = self._run(video_look_command(self.ffmpeg, take, look, crop=crop), 180)
            data = look.read_bytes() if done.returncode == 0 else b""
        except (ClipError, OSError):
            data = b""
        try:
            look.unlink()
        except OSError:
            pass
        w, h = LOOK_SIZE
        return lit_spot(data) if len(data) == w * h * 3 else None

    def make_card_clip(self, card: Path, out: Path) -> Path:
        return self._make(card_clip_command(self.ffmpeg, card, out), out, 60)

    def make_card_flv(self, card: Path, out: Path) -> Path:
        return self._make(card_flv_command(self.ffmpeg, card, out), out, 60)

    def clip_info(self, path: Path) -> tuple[float, bool]:
        """``(seconds, has sound)`` of a video; ``(0.0, False)`` when ffprobe
        can't read it."""
        try:
            done = self._run([self.ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                              "-of", "json", str(path)], 30)
            data = json.loads(done.stdout or "{}")
        except (ClipError, ValueError):
            return 0.0, False
        try:
            seconds = float((data.get("format") or {}).get("duration") or 0)
        except (TypeError, ValueError):
            seconds = 0.0
        return seconds, any(s.get("codec_type") == "audio" for s in data.get("streams") or ())

    def make_montage(self, clips: list[Path], out: Path, *, seconds: float = MONTAGE_PIECE,
                     start: float = MONTAGE_FROM, size: tuple[int, int] = CLIP_SIZE) -> Path:
        """A Main Menu video from *clips*: :func:`montage_command`, each part
        from *start* seconds in, or as :func:`piece_start` moves it for a
        short clip, kept in shape inside *size*. One clip shorter than
        *seconds* gives all it has, so picture and sound end together."""
        pieces = []
        for clip in clips:
            length, sound = self.clip_info(clip)
            if len(clips) == 1 and length > 0:
                seconds = min(seconds, length)
            pieces.append(Piece(clip, piece_start(length, seconds, start), sound))
        return self._make(montage_command(self.ffmpeg, pieces, out, seconds=seconds, size=size), out, 600)


def find_tools(config: Config) -> Tools:
    """ffmpeg and ffprobe, or :class:`ClipError` saying where to put them."""
    ffmpeg, ffprobe = _find_ffmpeg(getattr(config, "ffmpeg_path", "") or "")
    if not ffmpeg or not ffprobe:
        raise ClipError("ffmpeg not found. Put ffmpeg.exe and ffprobe.exe next to SpinDoctor's EXE, "
                        "or set ffmpeg_path (spindoctor config set ffmpeg_path <path to ffmpeg.exe>).")
    return Tools(ffmpeg, ffprobe)
