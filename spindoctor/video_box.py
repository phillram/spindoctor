"""The video box of the plain themes ``theme-fill`` writes, sized to each video's shape.

HyperSpin 1.5 lays a theme out on a 1024x768 canvas and stretches the canvas
to the screen (``[Resolution] Width`` / ``Height`` in ``Settings\\Settings.ini``):
on a 1920x1080 screen one unit is 1.875 pixels across and 1.406 down.  With
``forceaspect="both"`` a video fills its ``<video>`` box, so the box's shape
on the screen, ``w`` x (screen width / 1024) by ``h`` x (screen height / 768),
is the shape the video is shown at.  The bundled plain theme's box is the
whole canvas, which is the screen's own shape: on a 16:9 screen every 4:3
video or still in it played a third too wide.

:func:`box_for` gives the largest box of a video's shape on the canvas,
centered (dark bands down the sides of a 4:3 video on a 16:9 screen), and
:func:`theme_with_box` writes it into a copy of the plain theme.  A video's
shape is the one it is shown at (an MP4's track header, an FLV's
``onMetaData``, a PNG still's header), except that a frame at a TV's or
monitor's own pixel grid (an arcade board's 320x224, a Commodore 64's
320x200, a Super Nintendo's 512x448, a DVD's 720x480) was drawn for a 4:3
screen, whatever the grid's own shape (:func:`real_shape`).
"""
from __future__ import annotations

import io
import re
import struct
import zipfile
from pathlib import Path
from typing import Iterable, NamedTuple, Optional

#: HyperSpin 1.5's theme canvas, which it stretches to the screen.
CANVAS = (1024, 768)

#: The lines of a TV's or monitor's own low-resolution picture: a frame
#: whose shorter side is one of these (its width, for an arcade monitor on
#: its side), up to :data:`GRID_WIDEST` times as long, was drawn for a 4:3
#: screen (3:4 on its side).  A handheld's lines aren't here (a Game Boy's
#: 144, a Game Boy Advance's 160), and a system with a screen of its own
#: never counts (:data:`OWN_SCREEN`), as some of its frames share these
#: sizes (a Game Boy at 2x is 320x288).
GRID_LINES = frozenset({192, 200, 224, 232, 239, 240, 256, 272, 288})
#: Doubled, interlaced and TV-standard frames drawn for a 4:3 screen, as
#: (long side, short side): a Super Nintendo's 512x448, an arcade game's
#: 224x288 doubled (448x576 on its side), DOS's 640x400 and 640x350, an
#: Amiga's 640x512, a Sharp X68000's 768x512, NTSC and PAL frames (a Game
#: Boy Advance at 3x is 720x480 too, which :data:`OWN_SCREEN` keeps apart).
#: Other frames 480 or 576 lines high are scaled pictures and keep their shape.
GRID_FRAMES = frozenset({
    (512, 446), (510, 448), (512, 448), (512, 478), (512, 480), (682, 642), (684, 642), (768, 672),
    (576, 448), (640, 448), (640, 350), (720, 350), (640, 400), (720, 400), (640, 512), (768, 512),
    (704, 480), (720, 480), (720, 486), (704, 576), (720, 576)})
#: Wider grids than this are wide pictures (426x240 is 16:9); nearly square
#: ones (:data:`GRID_SQUAREST`) keep their own shape.
GRID_WIDEST = 1.75
GRID_SQUAREST = 1.05

#: Systems with a screen of their own (handhelds, LCD games, two-screen
#: and vector consoles), matched as words in the wheel's name: their
#: videos are that screen's shape, so no pixel grid is assumed.
OWN_SCREEN = re.compile(
    r"\b(game ?boy|gba|gbc|nintendo ds|nds|dsi|[23]ds|virtual ?boy|game ?gear|lynx|wonderswan|"
    r"neo ?geo pocket|ngp|psp|vita|pok[eé]mon mini|supervision|mega ?duck|n-gage|game ?& ?watch|"
    r"game and watch|game\.com|game master|game pocket|handheld|lcd|adventure vision|microvision|vectrex)\b",
    re.IGNORECASE)

#: Shapes a video's is rounded to when within :data:`SNAP` of one, and
#: their names.
SHAPES = ((16 / 9, "16:9"), (5 / 3, "5:3"), (16 / 10, "16:10"), (3 / 2, "3:2"), (4 / 3, "4:3"), (5 / 4, "5:4"),
          (10 / 9, "10:9"), (1.0, "1:1"), (9 / 10, "9:10"), (4 / 5, "4:5"), (3 / 4, "3:4"),
          (2 / 3, "2:3"), (9 / 16, "9:16"))
SNAP = 0.015
#: Shapes within this of each other are one shape when a wheel's usual one
#: is chosen.
SAME_SHAPE = 0.02
#: Videos and stills read per wheel, spread through it A-Z, to choose the
#: shape of its default theme's box.
WHEEL_SAMPLE = 25

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_VIDEO_TAG = re.compile(rb"<video\b[^>]*>", re.IGNORECASE)


class VideoBox(NamedTuple):
    """A ``<video>`` box in canvas units (centered on the canvas), the shape
    (width / height) it shows its video at on the screen, and how many
    videos or stills were read to choose that shape."""
    w: float
    h: float
    shape: float
    read: int = 1

    @property
    def whole(self) -> bool:
        """True when the box is the whole canvas (a video of the screen's shape)."""
        return abs(self.w - CANVAS[0]) < 0.05 and abs(self.h - CANVAS[1]) < 0.05


def screen_size(hyperspin_dir) -> "Optional[tuple[int, int]]":
    """HyperSpin's screen, ``[Resolution] Width`` / ``Height`` in its
    ``Settings\\Settings.ini``; None when unset or not numbers."""
    from types import SimpleNamespace

    from .display_mode import hyperspin_resolution

    return hyperspin_resolution(SimpleNamespace(hyperspin_dir=str(hyperspin_dir)))


def snap(shape: float) -> float:
    """*shape* rounded to a common one (:data:`SHAPES`) within :data:`SNAP`."""
    for value, _text in SHAPES:
        if abs(shape / value - 1) <= SNAP:
            return value
    return shape


def shape_text(shape: float) -> str:
    """*shape* as ``4:3`` when within 1% of a common one, else as ``1.85:1``."""
    for value, text in SHAPES:
        if abs(shape / value - 1) <= 0.01:
            return text
    return f"{shape:.2f}:1"


def own_screen(system: str) -> bool:
    """True when *system* (a wheel's name) has a screen of its own (:data:`OWN_SCREEN`)."""
    return bool(OWN_SCREEN.search(system or ""))


def real_shape(width: int, height: int, system: str = "") -> float:
    """The shape (width / height) a *width* x *height* picture of *system*
    is meant to be seen at: 4:3 (3:4 on its side) for a frame at a TV's or
    monitor's own pixel grid (:data:`GRID_LINES`, :data:`GRID_FRAMES`),
    else its own."""
    shape = width / height
    if own_screen(system):
        return shape
    grid = min(width, height) in GRID_LINES or (max(width, height), min(width, height)) in GRID_FRAMES
    if grid and GRID_SQUAREST < max(shape, 1 / shape) < GRID_WIDEST:
        return 4 / 3 if shape > 1 else 3 / 4
    return shape


def _png_size(path: Path) -> "Optional[tuple[int, int]]":
    """A PNG's width and height from its header; None when it isn't one."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != _PNG_MAGIC or head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    return (width, height) if width and height else None


def media_size(path: Path) -> "Optional[tuple[int, int]]":
    """``(width, height)`` a video or ``.png`` still in a Video folder is
    shown at; None when it can't be read (AVI and MKV aren't)."""
    if Path(path).suffix.lower() == ".png":
        return _png_size(path)
    from .introvideo import video_frame_size

    return video_frame_size(path)


def media_shape(path: Path, system: str = "") -> Optional[float]:
    """The shape *path* is meant to be seen at (:func:`real_shape`), rounded
    (:func:`snap`); None when its size can't be read.  A Main Menu video is
    a wheel's: its own name says which system it shows."""
    size = media_size(path)
    if not size:
        return None
    if (system or "").strip().casefold() == "main menu":
        system = Path(path).stem
    return snap(real_shape(size[0], size[1], system))


def usual_shape(shapes: "Iterable[float]") -> Optional[float]:
    """The shape most of *shapes* share (within :data:`SAME_SHAPE`): the
    middle one of the biggest group, rounded; None when there are none."""
    groups: "list[list[float]]" = []
    for shape in sorted(shapes):
        if groups and abs(shape / groups[-1][0] - 1) <= SAME_SHAPE:
            groups[-1].append(shape)
        else:
            groups.append([shape])
    if not groups:
        return None
    biggest = max(groups, key=len)
    return snap(biggest[len(biggest) // 2])


def wheel_shape(files: "Iterable[Path]", system: str = "") -> "tuple[Optional[float], int]":
    """The usual shape of a wheel's videos and stills *files*, from up to
    :data:`WHEEL_SAMPLE` of them spread through them A-Z, and how many of
    those could be read."""
    names = sorted(files, key=lambda p: p.name.lower())
    step = max(1, len(names) // WHEEL_SAMPLE)
    shapes = [s for s in (media_shape(p, system) for p in names[::step][:WHEEL_SAMPLE]) if s]
    return usual_shape(shapes), len(shapes)


def fit(shape: float, screen: "tuple[int, int]") -> "tuple[float, float]":
    """The largest box on the canvas, in canvas units, that is *shape*
    (width / height) on a *screen* of (width, height) pixels: the canvas's
    whole height for a video narrower than the screen, else its whole width."""
    sx, sy = screen[0] / CANVAS[0], screen[1] / CANVAS[1]
    if screen[0] / screen[1] > shape:
        return CANVAS[1] * sy * shape / sx, float(CANVAS[1])
    return float(CANVAS[0]), CANVAS[0] * sx / shape / sy


def box_for(shape: Optional[float], screen: "Optional[tuple[int, int]]", read: int = 1) -> Optional[VideoBox]:
    """The :class:`VideoBox` that shows a video of *shape* at that shape on
    *screen*; None when either isn't known."""
    if not shape or not screen:
        return None
    w, h = fit(shape, screen)
    return VideoBox(round(w, 1), round(h, 1), shape, read)


def _number(value: float) -> bytes:
    """*value* as a theme writes it: ``768``, ``196.9``."""
    return f"{value:.1f}".rstrip("0").rstrip(".").encode("ascii")


def _get_attr(tag: bytes, name: bytes) -> Optional[bytes]:
    """The value of attribute *name* in *tag* (``<video ...>``), or None."""
    found = re.search(rb"\s" + re.escape(name) + rb'\s*=\s*"([^"]*)"', tag, re.IGNORECASE)
    return found.group(1) if found else None


def _set_attr(tag: bytes, name: bytes, value: bytes) -> bytes:
    """*tag* (``<video ...>``) with attribute *name* set to *value*, in
    place when it has one, else added after ``<video``."""
    pattern = re.compile(rb"(\s" + re.escape(name) + rb'\s*=\s*")[^"]*(")', re.IGNORECASE)
    new, found = pattern.subn(lambda m: m.group(1) + value + m.group(2), tag, count=1)
    if found:
        return new
    return tag[:6] + b" " + name + b'="' + value + b'"' + tag[6:]


def _with_video_box(xml: bytes, w: float, h: float) -> Optional[bytes]:
    """*xml* (a ``Theme.xml``) with its ``<video>`` box ``w`` x ``h`` and
    ``forceaspect="both"``, every other byte as it was; None without a
    ``<video>``."""
    found = _VIDEO_TAG.search(xml)
    if not found:
        return None
    tag = found.group(0)
    for name, value in ((b"w", _number(w)), (b"h", _number(h)), (b"forceaspect", b"both")):
        tag = _set_attr(tag, name, value)
    return xml[:found.start()] + tag + xml[found.end():]


def _zip_entries(data: bytes) -> "list[tuple[zipfile.ZipInfo, bytes]]":
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return [(info, zf.read(info)) for info in zf.infolist()]


def theme_with_box(template: bytes, box: VideoBox) -> Optional[bytes]:
    """A copy of the theme zip *template* whose ``Theme.xml`` (at the zip's
    root, where HyperSpin reads it) gives ``<video>`` the box *box* with
    ``forceaspect="both"``; every other entry, and every other byte of
    ``Theme.xml``, as they were.  None when it has no such ``Theme.xml``."""
    try:
        entries = _zip_entries(template)
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError):
        return None
    out, done = io.BytesIO(), False
    with zipfile.ZipFile(out, "w") as dst:
        for info, data in entries:
            if not done and info.filename.lower() == "theme.xml":
                data = _with_video_box(data, box.w, box.h)
                if data is None:
                    return None
                done = True
            copy = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            copy.compress_type = info.compress_type
            copy.external_attr = info.external_attr
            copy.create_system = info.create_system
            dst.writestr(copy, data)
    return out.getvalue() if done else None


def same_theme(a: bytes, b: bytes) -> bool:
    """True when the theme zips *a* and *b* hold the same entries with the
    same bytes, however each zip was packed."""
    if a == b:
        return True
    try:
        return ([(i.filename, d) for i, d in _zip_entries(a)]
                == [(i.filename, d) for i, d in _zip_entries(b)])
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError):
        return False


#: The ``<video>`` settings blank themes had in builds up to 4.0.0: playing at
#: once, in front of the game list.
_OLD_LOOK = ((b"time", b"0"), (b"delay", b"0"), (b"below", b"false"))


def _with_new_look(xml: bytes, plain: bytes) -> bytes:
    """*xml* (a ``Theme.xml``) with the ``time``, ``delay`` and ``below`` of
    *plain*'s ``<video>`` when it has all of :data:`_OLD_LOOK`; else *xml*."""
    found, new = _VIDEO_TAG.search(xml), _VIDEO_TAG.search(plain)
    if not found or not new:
        return xml
    tag = found.group(0)
    if any(_get_attr(tag, name) != value for name, value in _OLD_LOOK):
        return xml
    for name, _value in _OLD_LOOK:
        value = _get_attr(new.group(0), name)
        if value is not None:
            tag = _set_attr(tag, name, value)
    return xml[:found.start()] + tag + xml[found.end():]


def is_plain_theme(data: bytes, template: bytes) -> bool:
    """True when the theme zip *data* is *template* (the bundled plain
    theme) or a copy :func:`theme_with_box` made of it, whatever its box,
    from this build or one up to 4.0.0 (:data:`_OLD_LOOK`): the same
    entries, and the same bytes once the box and that look are put back."""
    if data == template:
        return True
    try:
        ours, theirs = _zip_entries(data), _zip_entries(template)
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError):
        return False
    if [i.filename for i, _d in ours] != [i.filename for i, _d in theirs]:
        return False
    for (info, mine), (_info, plain) in zip(ours, theirs):
        if info.filename.lower() == "theme.xml":
            mine = _with_video_box(_with_new_look(mine, plain), *CANVAS)
        if mine != plain:
            return False
    return True
