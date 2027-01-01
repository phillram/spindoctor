"""Launch screens for RocketLauncher: ``spindoctor generate-media launch-screens``.

While a game starts, RocketLauncher shows its *fade* screen (``Fade_In``).  It
builds it from layers, and looks for each layer's picture on its own
(``GetFadePicFile`` in ``Lib\\Fade.ahk``):

* in ``Fade\\<System>\\<game>\\``, then the parent's folder for a clone, then
  ``Fade\\<System>\\_Default\\Horizontal`` (``Vertical`` on a tall screen) and
  ``Fade\\<System>\\_Default``, then ``Fade\\_Default``;
* in each folder, any ``<prefix>*.png|gif|tif|bmp|jpg``, one of them at random
  when there are several.

Layer 1 is the background over the whole screen.  Layer 2 is a picture over it
whose file name starts with ``Fade_Layer_2_Prefix`` (``Layer 2`` unless that is
set; fade profiles often use ``Extra Layer 1 - Console``).  Layer 3 is the "Now
loading" bar, in the middle by default, and Layer 4 a small animation.  Both
settings are read the way RocketLauncher reads them: the wheel's own
``Settings\\<System>\\RocketLauncher.ini``, unless missing or ``use_global``,
then ``Global RocketLauncher.ini``.

A game's screen made here is its Layer 1 and Layer 2, from its own media with
nothing invented:

* Layer 1: a picture of the game, blurred and darkened: its background
  picture, the still where its video plays, or the liveliest of a few frames of
  its video, unless you give one;
* Layer 2: its wheel picture at the top and its box and cartridge (theme slots
  Artwork3 and Artwork4 by default) bottom left, on a see-through picture that
  leaves the middle to Layer 3 and the bottom right to Layer 4.  A game always
  gets one, empty if it has nothing to show, so the wheel's own Layer 2 isn't
  drawn over its background.

Both are made at RocketLauncher's fade base resolution
(``Fade_Base_Resolution_Width`` / ``_Height``, 1920x1080), which it scales to
the screen, so they land whole whatever the layers' alignment settings are.
The wheel's own screen (``_Default``), for games without theirs, is a plain
background with the wheel's Main Menu logo.

Plain Pillow, no network.  :mod:`spindoctor.genmedia` stages, puts in and
undoes the files like any other media it makes.
"""
from __future__ import annotations

import io
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .rl_rom_paths import _resolve_rom_path, _RomLookup
from .rocketlauncher import _read_rl_ini

LAYER_1 = "Layer 1"
DEFAULT_LAYER_2 = "Layer 2"
#: What RocketLauncher's fade looks for, and .jpeg, which Windows' ``*.jpg`` can match too.
FADE_PICTURE_EXTS = (".png", ".gif", ".tif", ".bmp", ".jpg", ".jpeg")
#: Pictures read as a game's picture or as art.
PICTURE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")
WHEEL_SCREEN = "_Default"
DEFAULT_SIZE = (1920, 1080)
ART_SLOTS = ("Artwork1", "Artwork2", "Artwork3", "Artwork4")
#: HyperSpin's usual box and cartridge (or disc) slots.
DEFAULT_ART = ("Artwork3", "Artwork4")
#: Where in a video its frames are looked at, as shares of its length.
FRAME_SHARES = (0.2, 0.4, 0.6, 0.8)

# The layout, on a 1920x1080 screen (scaled to any other size).  RocketLauncher
# puts Layer 3 in the middle and Layer 4 bottom right by default.
_LOGO_BOX = (160, 70, 1760, 400)
_WHEEL_LOGO_BOX = (360, 90, 1560, 400)
_ART_LEFT, _ART_TOP, _ART_BOTTOM = 90, 640, 1050
_ART_WIDTH, _NEXT_WIDTH, _OVERLAP, _NEXT_DROP = 360, 320, 60, 120


class LaunchScreenError(ValueError):
    """A launch screen can't be made: no RocketLauncher folder, a bad picture."""


# ─── RocketLauncher's settings ────────────────────────────────────────────────

@dataclass
class FadeSettings:
    """Where a wheel's launch screens go and what RocketLauncher looks for."""
    fade_dir: Path                          # <RocketLauncher media>\Fade
    layer2: str = DEFAULT_LAYER_2           # Layer 2's file name prefix
    size: tuple[int, int] = DEFAULT_SIZE    # the fade base resolution

    def folder(self, system: str, name: str) -> Path:
        return self.fade_dir / system / name


def media_dir(rl_dir: Path) -> Path:
    """RocketLauncher's media folder: ``RocketLauncher_Media_Path`` in its
    ``Settings\\RocketLauncher.ini``, else ``<RocketLauncher>\\Media``."""
    raw = _read_rl_ini(rl_dir / "Settings" / "RocketLauncher.ini").get("settings", {}).get(
        "rocketlauncher_media_path", "").strip().strip('"')
    return (_resolve_rom_path(raw, rl_dir) if raw else None) or rl_dir / "Media"


def _number(text: str, default: int) -> int:
    try:
        value = int(float(text.strip()))
    except (TypeError, ValueError):
        return default
    return value if 160 <= value <= 7680 else default


def fade_settings(rl_dir: Path, system: str, lookup: Optional[_RomLookup] = None) -> FadeSettings:
    """*system*'s :class:`FadeSettings`, as RocketLauncher reads them."""
    look = lookup or _RomLookup(Path(rl_dir))
    prefix = look.rl_setting(system, "fade", "fade_layer_2_prefix", DEFAULT_LAYER_2).strip().strip('"')
    width = _number(look.rl_setting(system, "fade", "fade_base_resolution_width", ""), DEFAULT_SIZE[0])
    height = _number(look.rl_setting(system, "fade", "fade_base_resolution_height", ""), DEFAULT_SIZE[1])
    return FadeSettings(media_dir(look.rl_dir) / "Fade", prefix or DEFAULT_LAYER_2, (width, height))


def layer_files(folder: Path, prefix: str) -> list[Path]:
    """The pictures in *folder* RocketLauncher takes for the layer named
    *prefix*: their names start with it, in any case."""
    low = prefix.lower()
    out = []
    try:
        with os.scandir(folder) as entries:
            for e in entries:
                stem, ext = os.path.splitext(e.name)
                if ext.lower() in FADE_PICTURE_EXTS and e.name.lower().startswith(low):
                    try:
                        if e.is_file():
                            out.append(Path(e.path))
                    except OSError:
                        continue
    except OSError:
        pass
    return sorted(out)


class FadeFolders:
    """The game folders under ``Fade\\<System>``, listed once, and the layer
    pictures in each one asked about."""

    def __init__(self, fade: FadeSettings, system: str):
        self.fade = fade
        self.root = fade.fade_dir / system
        self._names: Optional[dict[str, str]] = None
        self._layers: dict[tuple[str, str], list[Path]] = {}

    def _folders(self) -> dict[str, str]:
        if self._names is None:
            self._names = {}
            try:
                with os.scandir(self.root) as entries:
                    for e in entries:
                        try:
                            if e.is_dir():
                                self._names[e.name.lower()] = e.name
                        except OSError:
                            continue
            except OSError:
                pass
        return self._names

    def layers(self, name: str, prefix: str = LAYER_1) -> list[Path]:
        """The *prefix* pictures in the folder *name* (``_Default/Horizontal`` works)."""
        key = (name.lower(), prefix.lower())
        if key not in self._layers:
            first, _sep, rest = name.replace("\\", "/").partition("/")
            real = self._folders().get(first.lower())
            self._layers[key] = layer_files(self.root / real / rest if rest else self.root / real,
                                            prefix) if real else []
        return self._layers[key]

    def wheel_screen(self, prefix: str = LAYER_1) -> list[Path]:
        """The wheel's own *prefix* pictures, ``_Default\\Horizontal`` first, as
        RocketLauncher looks on a wide screen."""
        return self.layers(WHEEL_SCREEN + "/Horizontal", prefix) or self.layers(WHEEL_SCREEN, prefix)


# ─── the game's picture ───────────────────────────────────────────────────────

@dataclass
class Source:
    """Where a screen's background comes from."""
    kind: str = ""              # "yours", "background", "still", "video", or "" for a plain one
    path: Optional[Path] = None
    note: str = "plain background (no picture of the game found)"


def picture_index(folder: Path) -> dict[str, Path]:
    """The pictures in *folder* by lower-case name without extension."""
    out: dict[str, Path] = {}
    try:
        with os.scandir(folder) as entries:
            for e in sorted(entries, key=lambda x: x.name.lower()):
                stem, ext = os.path.splitext(e.name)
                try:
                    if ext.lower() in PICTURE_EXTS and e.is_file() and e.stat().st_size > 0:
                        out.setdefault(stem.lower(), Path(e.path))
                except OSError:
                    continue
    except OSError:
        pass
    return out


@dataclass
class Pictures:
    """``--picture``: one file for every screen, or a folder of pictures
    named like the games (or the wheel, for its own screen)."""
    file: Optional[Path] = None
    folder: dict[str, Path] = field(default_factory=dict)

    @classmethod
    def from_option(cls, path: Optional[str]) -> "Pictures":
        if not path:
            return cls()
        p = Path(path)
        if p.is_dir():
            return cls(folder=picture_index(p))
        if not p.is_file():
            raise LaunchScreenError(f"{path} is neither a picture nor a folder of pictures.")
        return cls(file=p)

    def find(self, *names: str) -> Optional[Path]:
        if self.file is not None:
            return self.file
        for name in names:
            hit = self.folder.get(name.strip().lower()) if name else None
            if hit is not None:
                return hit
        return None


# ─── drawing ──────────────────────────────────────────────────────────────────

def _need_pillow() -> None:
    from .titleart import _need_pillow as need

    need()


def open_picture(path: Path):
    """*path* as an RGBA picture, read whole (the file isn't held open).
    Raises ValueError for one that can't be read."""
    _need_pillow()
    from PIL import Image

    try:
        with Image.open(path) as img:
            img.load()
            return img.convert("RGBA")
    except Exception as exc:  # noqa: BLE001 - a damaged picture can raise SyntaxError, among others
        raise ValueError(f"{path.name} can't be read: {exc}") from exc


def trimmed(img, threshold: int = 24):
    """*img* without the see-through edge round it; the nearly see-through
    pixels some logos have in their corners don't count."""
    alpha = img.getchannel("A").point(lambda v: 255 if v > threshold else 0)
    box = alpha.getbbox()
    return img.crop(box) if box else img


def without_bars(img, threshold: int = 32):
    """*img* without the black bars round it (a 4:3 game in a 16:9 video):
    rows and columns with no pixel brighter than *threshold*.  Kept whole
    when that would leave less than a third of it either way (a dark scene)."""
    lit = img.convert("L").point(lambda v: 255 if v > threshold else 0).getbbox()
    if not lit:
        return img
    left, top, right, bottom = lit
    if (right - left) * 3 < img.width or (bottom - top) * 3 < img.height:
        return img
    return img.crop(lit)


def _cover(img, size: tuple[int, int]):
    from PIL import Image

    w, h = size
    s = max(w / img.width, h / img.height)
    img = img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def _vignette(size: tuple[int, int], strength: int = 200):
    from PIL import Image, ImageDraw, ImageFilter

    w, h = size
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).ellipse([-w * 0.25, -h * 0.35, w * 1.25, h * 1.35], fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(220 * w / 1920))
    return Image.composite(Image.new("L", size, 255), Image.new("L", size, 255 - strength), mask)


def background(img, size: tuple[int, int] = DEFAULT_SIZE):
    """Layer 1 from a picture of the game: without its black bars, it fills
    the screen (cut to its shape, not stretched), blurred, darker and a little
    more colorful, with darker corners, so whatever RocketLauncher draws over
    it stands out."""
    _need_pillow()
    from PIL import Image, ImageEnhance, ImageFilter

    out = _cover(without_bars(img.convert("RGB")), size).filter(ImageFilter.GaussianBlur(22 * size[0] / 1920))
    out = ImageEnhance.Brightness(out).enhance(0.55)
    out = ImageEnhance.Color(out).enhance(1.15)
    return Image.composite(out, Image.new("RGB", size), _vignette(size))


def plain_background(size: tuple[int, int] = DEFAULT_SIZE):
    """Layer 1 without a picture: deep blue, lighter toward the top right."""
    _need_pillow()
    from PIL import Image, ImageDraw, ImageFilter

    w, h = size
    out = Image.new("RGB", size)
    paint = ImageDraw.Draw(out)
    for y in range(h):
        t = 1 - y / h
        paint.line([(0, y), (w, y)], fill=(int(18 + 10 * t), int(20 + 8 * t), int(40 + 30 * t)))
    glow = Image.new("L", size, 0)
    ImageDraw.Draw(glow).ellipse([w * 0.35, -h * 0.4, w * 1.2, h * 0.6], fill=120)
    glow = glow.filter(ImageFilter.GaussianBlur(260 * w / 1920))
    return Image.composite(Image.new("RGB", size, (70, 110, 200)), out, glow)


def _scaled(box: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int, int, int]:
    sx, sy = size[0] / 1920, size[1] / 1080
    return round(box[0] * sx), round(box[1] * sy), round(box[2] * sx), round(box[3] * sy)


def _place(canvas, img, box: tuple[int, int, int, int], *, most: float, bottom: bool = False):
    """Draw *img* as large as it fits in *box* (at most *most* times its own
    size), centered, or on the box's bottom edge, with a soft shadow.
    Returns ``(x, y, width, height)`` where it went."""
    from PIL import Image, ImageFilter

    bw, bh = box[2] - box[0], box[3] - box[1]
    s = min(bw / img.width, bh / img.height, most)
    img = img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)
    x = box[0] + (bw - img.width) // 2 if not bottom else box[0]
    y = box[3] - img.height if bottom else box[1] + (bh - img.height) // 2
    unit = canvas.width / 1920
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    shadow.putalpha(img.getchannel("A").filter(ImageFilter.GaussianBlur(12 * unit)).point(lambda v: v * 85 // 100))
    canvas.alpha_composite(shadow, (min(canvas.width - 1, x + round(8 * unit)), min(canvas.height - 1, y + round(10 * unit))))
    canvas.alpha_composite(img, (x, y))
    return x, y, img.width, img.height


def foreground(size: tuple[int, int] = DEFAULT_SIZE, logo=None, art: Iterable = (), *, wheel: bool = False):
    """Layer 2: see-through, with *logo* across the top and the *art*
    pictures (box, then cartridge) bottom left, each overlapping the one
    before; or, for the wheel's own screen (*wheel*), its logo alone, smaller."""
    _need_pillow()
    from PIL import Image

    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    if logo is not None:
        _place(canvas, trimmed(logo), _scaled(_WHEEL_LOGO_BOX if wheel else _LOGO_BOX, size),
               most=1.6 if wheel else 2.4)
    sx, sy = size[0] / 1920, size[1] / 1080
    left, top, bottom = round(_ART_LEFT * sx), round(_ART_TOP * sy), round(_ART_BOTTOM * sy)
    right = 0
    for n, img in enumerate(art):
        if n == 0:
            box = (left, top, left + round(_ART_WIDTH * sx), bottom)
        else:
            x0 = right - round(_OVERLAP * sx)
            box = (x0, top + round(_NEXT_DROP * sy), x0 + round(_NEXT_WIDTH * sx), bottom)
        x, _y, w, _h = _place(canvas, trimmed(img), box, most=1.25, bottom=True)
        right = x + w
    return canvas


def liveliness(img) -> float:
    """How lively a frame looks: its colorfulness (Hasler and Suesstrunk),
    worth less the darker it is.  A level beats a black or gray title card."""
    from PIL import ImageStat

    small = img.convert("RGB").resize((160, 90))
    data = small.tobytes()
    reds, greens, blues = data[0::3], data[1::3], data[2::3]
    rg = [r - g for r, g in zip(reds, greens)]
    yb = [0.5 * (r + g) - b for r, g, b in zip(reds, greens, blues)]

    def mean_sd(values):
        m = sum(values) / len(values)
        return m, math.sqrt(sum((v - m) ** 2 for v in values) / len(values))

    (m_rg, s_rg), (m_yb, s_yb) = mean_sd(rg), mean_sd(yb)
    color = math.hypot(s_rg, s_yb) + 0.3 * math.hypot(m_rg, m_yb)
    bright = ImageStat.Stat(small.convert("L")).mean[0]
    return color * min(1.0, bright / 70)


def video_frame(tools, video: Path, work: Path, at: Optional[float] = None):
    """``(picture, seconds)``: the frame *at* seconds into *video*, else the
    liveliest of :data:`FRAME_SHARES` of its length.  Raises
    :class:`~spindoctor.clips.ClipError` when no frame can be read."""
    from .clips import ClipError

    _need_pillow()
    if at is not None:
        times = [at]
    else:
        length, _sound = tools.clip_info(video)
        times = [round(length * share, 2) for share in FRAME_SHARES] if length > 1 else [0.0]
    best = None
    problem = ""
    for n, t in enumerate(times):
        out = work / f"frame-{os.getpid()}-{n}.png"
        try:
            tools.make_frame(video, out, t)
            img = without_bars(open_picture(out).convert("RGB"))
        except (ClipError, OSError, ValueError) as exc:
            problem = str(exc)
            continue
        finally:
            try:
                out.unlink()
            except OSError:
                pass
        score = liveliness(img)
        if best is None or score > best[0]:
            best = (score, img, t)
    if best is None:
        raise ClipError(f"no frame of {video.name} could be read" + (f": {problem}" if problem else ""))
    return best[1], best[2]


def jpeg(img, quality: int = 90) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
