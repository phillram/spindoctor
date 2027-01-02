"""Intro Video pool — manage the videos HyperSpin plays on boot, and the
Windows logon task that swaps between them.

The pool folder (``config.intro_randomizer_dir``) *is* the database: every
video file directly inside it is "enabled" (eligible to be picked); a
``Disabled\\`` subfolder (created on demand) holds videos taken out of
rotation by ``remove`` — nothing is ever deleted, and ``restore`` moves a
file back. There is no separate list file to keep in sync with what's
actually on disk.

``swap_video`` performs the actual boot-video swap: a live scan of the pool
root, a uniform random pick, and a copy over ``config.intro_video_target``
(the file HyperSpin itself reads, e.g. ``Intro.mp4``). It's re-randomized
on every call — no persisted order to shuffle or go stale. Given a filename,
it copies that enabled video instead of picking one.

The copy is byte for byte, so the swap picks only videos HyperSpin 1.5's
Flash player can play: an MP4 (MP4 / M4V / MOV) with H.264 video and AAC
sound or none, or an FLV, judged by the file's bytes, not its name
(:func:`intro_problem`). On a real cabinet ``Intro.mp4`` was a copy of an
``.mkv`` from the pool, and HyperSpin sat on a black screen, logging
"Playing intro video", until a key was pressed. ``list`` and ``doctor``
say why a video is skipped, and flag a target HyperSpin can't play.
``convert`` (:func:`plan_conversions`, :func:`convert_video`) turns them,
once, into MP4s it plays, with ffmpeg: an H.264 picture is copied as it
is, any other is re-encoded at a quality that looks the same, fitted to
HyperSpin's screen, and the original goes to ``Disabled\\``. The swap
itself never converts: it runs unattended at every logon, needs no
ffmpeg, and a re-encode there would take minutes while HyperSpin starts.

``install_autorun``/``uninstall_autorun`` register (or remove) a Windows
Task Scheduler logon task that runs ``spindoctor introvideo swap --apply``
automatically, via :mod:`spindoctor.autostart` — the same ``schtasks.exe``
wrapper already used by the GUI's wheel-refresh auto-run feature. This has
no dependency on HyperSpin, RocketLauncher, or HyperHQ: the swap is a plain
file copy, and Task Scheduler is a plain Windows mechanism, so it can be
wired up (and torn down) without touching any cabinet-specific config.

Earlier versions of this module read/wrote a third-party ``Random.ini``
(the file format a 2015 forum tool called "Randomizer" used, wired into
HyperHQ's Startup/Exit tab). That's gone — this module no longer reads or
writes ``Random.ini`` at all.
"""
from __future__ import annotations

import filecmp
import itertools
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import autostart, videoflags
from ._runtime import process_running
from ._utils import _replace_when_free
from .config import Config

DISABLED_SUBFOLDER = "Disabled"
VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".avi", ".wmv", ".mkv", ".mov", ".m4v", ".flv", ".webm",
})

#: Windows Task Scheduler task name for the logon-triggered swap. Distinct
#: from autostart.DEFAULT_LOGON_TASK (the wheel-refresh task) so the two
#: features can be enabled/disabled independently.
AUTORUN_TASK_NAME = "SpinDoctor Intro Swap"
SWAP_BAT_FILENAME = "spindoctor-intro-swap.bat"

#: Retry window for copying over intro_video_target while it's locked —
#: expected at boot, since HyperSpin itself may still be holding the file
#: open playing the *previous* intro video at the exact moment the
#: logon-triggered swap runs. Confirmed on a real cabinet: the lock is held
#: for the clip's *entire* playback (a PermissionError reproduces on demand
#: by running `swap` while an intro is actively playing, and succeeds
#: immediately once it finishes) — not just a brief moment. Clips there run
#: from 2 seconds to 4.5 minutes, so no fixed window fits every pool: the
#: swap waits for the clip in the target to finish (its length plus
#: SWAP_RETRY_MARGIN_SECONDS, at most SWAP_RETRY_MAX_SECONDS; see
#: swap_retry_attempts), and never less than these 90 attempts x 2 s
#: = 3 minutes, which is also the window when the length can't be read.
SWAP_RETRY_ATTEMPTS = 90
SWAP_RETRY_DELAY_SECONDS = 2.0
#: Slack on top of the clip's length: HyperSpin starts the intro a few
#: seconds after it opens, and the swap can start before HyperSpin does.
SWAP_RETRY_MARGIN_SECONDS = 60.0
#: Upper bound, so a mislabeled hour-long file can't hold the logon task
#: for an hour. ``doctor`` warns about clips longer than this.
SWAP_RETRY_MAX_SECONDS = 30 * 60.0

#: Containers whose length :func:`video_duration_seconds` can read (ISO base
#: media / QuickTime: the movie header, ``mvhd``).
DURATION_EXTENSIONS = frozenset({".mp4", ".m4v", ".mov"})


class IntroVideoError(Exception):
    """intro_randomizer_dir / intro_video_target unset, or a source file is missing."""


@dataclass
class VideoStatus:
    filename: str
    enabled: bool  # True = pool root ("in rotation"), False = Disabled\
    size_bytes: int
    #: Why HyperSpin can't play it (:func:`intro_problem`); None when it can.
    #: The swap never picks a video with a problem.
    problem: Optional[str] = None
    #: Length in seconds (:func:`video_duration_seconds`); None when unknown.
    seconds: Optional[float] = None
    #: Whether this is the intro HyperSpin plays the next time it starts.
    plays_next: bool = False


@dataclass
class AddResult:
    dest: Path
    copied: bool
    already_present: bool
    problem: Optional[str] = None  # why HyperSpin can't play the source, if it can't
    in_disabled: bool = False      # *dest*, the same video, is in Disabled: nothing was copied


@dataclass
class RemoveResult:
    filename: str
    moved: bool
    reason: Optional[str] = None  # "not_found" (set iff not moved)
    new_name: str = ""            # its name there: another one when the first was taken


@dataclass
class RestoreResult:
    filename: str
    moved: bool
    reason: Optional[str] = None  # "not_found" (set iff not moved)
    new_name: str = ""            # its name there: another one when the first was taken


@dataclass
class SwapResult:
    picked: Optional[str]  # None iff no enabled video HyperSpin can play
    target: Path
    pool_size: int         # the enabled videos HyperSpin can play, picked from
    #: Enabled videos left out because HyperSpin can't play them: (name, why).
    skipped: "list[tuple[str, str]]" = field(default_factory=list)
    #: The copy, in ``Disabled\\``, of the intro this replaces; None when the
    #: pool has that video already, or there was none.
    kept: Optional[Path] = None


@dataclass
class AutorunResult:
    bat_path: Path
    vbs_path: Path
    task_name: str
    registered: bool
    output: str = ""
    removed: bool = False              # uninstall: there was a task, and it's gone
    minutes: Optional[float] = None    # the wait after HyperSpin's intro


@dataclass
class AutorunStatus:
    registered: bool
    stale: bool = False  # registered, but what it runs is missing or out of
                          # date (see autorun_status): re-running
                          # install_autorun fixes it. Always False when
                          # not registered.


def _pool_dir(config: Config) -> Path:
    if not config.intro_randomizer_dir:
        raise IntroVideoError(
            "intro_randomizer_dir is not set — configure the folder holding "
            "your intro videos via the Setup tab or "
            "`spindoctor config set intro_randomizer_dir <path>`."
        )
    return Path(config.intro_randomizer_dir)


def _target_file(config: Config) -> Path:
    if not config.intro_video_target:
        raise IntroVideoError(
            "intro_video_target is not set — configure the full path to the "
            "video HyperSpin plays on boot via the Setup tab or "
            "`spindoctor config set intro_video_target <path>`."
        )
    return Path(config.intro_video_target)


def _disabled_dir(pool: Path) -> Path:
    return pool / DISABLED_SUBFOLDER


def _list_dir_videos(d: Path) -> "dict[str, int]":
    """{filename (on-disk casing): size_bytes} — non-recursive, video exts only."""
    out: "dict[str, int]" = {}
    try:
        if not d.exists():
            return out
        for p in d.iterdir():
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
                out[p.name] = p.stat().st_size
    except OSError as exc:
        raise IntroVideoError(f"Can't read the folder {d} ({exc.strerror or exc}).") from exc
    return out


def _find_case_insensitive(d: Path, filename: str) -> Optional[Path]:
    if not d.exists():
        return None
    target = filename.lower()
    for p in d.iterdir():
        if p.is_file() and p.name.lower() == target:
            return p
    return None


def _names(folder: Path) -> "set[str]":
    """Every name in *folder*, lower case, as Windows compares them."""
    try:
        return {p.name.lower() for p in folder.iterdir()}
    except OSError:
        return set()


def _numbered(name: str, number: int) -> str:
    return f"{Path(name).stem}_{number}{Path(name).suffix}" if number > 1 else name


def _name_in(folder: Path, name: str, other: Path) -> str:
    """The name a video called *name* gets when it moves to *folder* from
    *other*: its own, or when that is taken the first ``<name>_2``, ``_3`` …
    neither has."""
    if name.lower() not in _names(folder):
        return name
    used = _names(folder) | _names(other)
    return next(n for n in (_numbered(name, i) for i in itertools.count(2)) if n.lower() not in used)


# ── clip length ───────────────────────────────────────────────────────────────

def _find_box(fh, start: int, end: int, kind: bytes) -> "Optional[tuple[int, int]]":
    """``(payload start, box end)`` of the first *kind* box in ``[start, end)``.

    Walks one level of ISO base media boxes by their sizes, so a large
    ``mdat`` before the ``moov`` box is skipped with a seek, not read.
    """
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        head = fh.read(8)
        if len(head) < 8:
            return None
        size, box = struct.unpack(">I4s", head)
        header = 8
        if size == 1:                      # 64-bit size follows
            big = fh.read(8)
            if len(big) < 8:
                return None
            size = struct.unpack(">Q", big)[0]
            header = 16
        elif size == 0:                    # runs to the end of its parent
            size = end - pos
        if size < header:
            return None
        if box == kind:
            return pos + header, min(pos + size, end)
        pos += size
    return None


def video_duration_seconds(path: Path) -> Optional[float]:
    """Length of an MP4 / M4V / MOV file from its movie header, or ``None``.

    Pure Python, reading a few header bytes (no ffprobe). ``None`` for other
    containers, a file that can't be read (it may be locked), or one with no
    usable ``mvhd`` box.
    """
    if Path(path).suffix.lower() not in DURATION_EXTENSIONS:
        return None
    try:
        with open(path, "rb") as fh:
            end = os.fstat(fh.fileno()).st_size
            moov = _find_box(fh, 0, end, b"moov")
            mvhd = _find_box(fh, moov[0], moov[1], b"mvhd") if moov else None
            if mvhd is None:
                return None
            fh.seek(mvhd[0])
            head = fh.read(32)
            if len(head) >= 32 and head[0] == 1:
                timescale, duration = struct.unpack(">IQ", head[20:32])
                unknown = duration == 0xFFFFFFFFFFFFFFFF
            elif len(head) >= 20 and head[0] == 0:
                timescale, duration = struct.unpack(">II", head[12:20])
                unknown = duration == 0xFFFFFFFF
            else:
                return None
    except (OSError, struct.error):
        return None
    if not timescale or unknown:
        return None
    return duration / timescale


#: Containers whose picture size :func:`video_frame_size` can read: the ISO
#: base media ones (track header, ``tkhd``) and Flash video (``onMetaData``).
FRAME_SIZE_EXTENSIONS = DURATION_EXTENSIONS | {".flv"}


def video_frame_size(path: Path) -> "Optional[tuple[int, int]]":
    """``(width, height)`` a video is shown at, or ``None``.

    MP4 / M4V / MOV: the first track whose header (``tkhd``) gives a size,
    which is meant to be the display size.  Some files put the stored
    picture's size there and give a pixel shape only in the track's sample
    entry (a ``pasp`` box, else an H.264 picture's own ``aspect_ratio_idc``):
    a 1280x720 picture with 3:4 pixels is shown 960x720.  When the header
    size is the stored size, that pixel shape is applied.  FLV: the
    ``width`` and ``height`` in its ``onMetaData``.  Pure Python, reading a
    few header bytes (no ffprobe).  ``None`` for other containers, a file
    that can't be read, or one that gives no size.
    """
    suffix = Path(path).suffix.lower()
    if suffix == ".flv":
        return _flv_frame_size(path)
    if suffix not in DURATION_EXTENSIONS:
        return None
    try:
        with open(path, "rb") as fh:
            end = os.fstat(fh.fileno()).st_size
            moov = _find_box(fh, 0, end, b"moov")
            if moov is None:
                return None
            pos, stop = moov
            while True:
                trak = _find_box(fh, pos, stop, b"trak")
                if trak is None:
                    return None
                tkhd = _find_box(fh, trak[0], trak[1], b"tkhd")
                if tkhd is not None:
                    fh.seek(tkhd[0])
                    head = fh.read(96)
                    # Width and height (16.16 fixed point) end the box: after
                    # 76 bytes in version 0, 88 in version 1 (64-bit times).
                    at = 88 if head[:1] == b"\x01" else 76
                    if len(head) >= at + 8:
                        width, height = struct.unpack(">II", head[at:at + 8])
                        if width >> 16 and height >> 16:
                            return _apply_pixel_shape(fh, trak, (width >> 16, height >> 16))
                pos = trak[1]      # an audio track (no size): try the next
    except (OSError, struct.error):
        return None


def _apply_pixel_shape(fh, trak: "tuple[int, int]", size: "tuple[int, int]") -> "tuple[int, int]":
    """*size* from a track header, widened or narrowed by the pixel shape in
    the track's first sample entry when the header gives the stored
    picture's size (the entry's own ``width`` x ``height``)."""
    box: "Optional[tuple[int, int]]" = trak
    for kind in (b"mdia", b"minf", b"stbl", b"stsd"):
        box = _find_box(fh, box[0], box[1], kind)
        if box is None:
            return size
    # stsd: version, flags and entry count, then the first sample entry.  A
    # visual entry's width and height sit 32 bytes in; its boxes start at 86.
    entry = box[0] + 8
    fh.seek(entry)
    head = fh.read(36)
    if len(head) < 36:
        return size
    entry_size = struct.unpack(">I", head[:4])[0]
    if struct.unpack(">HH", head[32:36]) != size or entry_size < 86:
        return size
    end = min(entry + entry_size, box[1])
    pixel = None
    pasp = _find_box(fh, entry + 86, end, b"pasp")
    if pasp is not None:
        fh.seek(pasp[0])
        raw = fh.read(8)
        if len(raw) == 8:
            pixel = struct.unpack(">II", raw)
    else:
        avcc = _find_box(fh, entry + 86, end, b"avcC")
        if avcc is not None:
            fh.seek(avcc[0])
            pixel = _avc_pixel_shape(fh.read(min(avcc[1] - avcc[0], 4096)))
    if not pixel or not pixel[0] or not pixel[1] or pixel[0] == pixel[1]:
        return size
    return max(1, int(round(size[0] * pixel[0] / pixel[1]))), size[1]


# H.264 aspect_ratio_idc 1-16 (ITU-T H.264 table E-1); 255 gives its own.
_AVC_PIXEL_SHAPES = ((1, 1), (12, 11), (10, 11), (16, 11), (40, 33), (24, 11), (20, 11), (32, 11),
                     (80, 33), (18, 11), (15, 11), (64, 33), (160, 99), (4, 3), (3, 2), (2, 1))
# H.264 profiles whose sequence parameter set carries chroma and scaling-list fields.
_AVC_HIGH_PROFILES = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135})


class _Bits:
    """Reads an H.264 parameter set bit by bit (Exp-Golomb codes included)."""

    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def u(self, n: int) -> int:
        value = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]          # IndexError past the end
            value = (value << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return value

    def ue(self) -> int:
        zeros = 0
        while not self.u(1):
            zeros += 1
            if zeros > 31:
                raise ValueError("bad Exp-Golomb code")
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _avc_pixel_shape(avcc: bytes) -> "Optional[tuple[int, int]]":
    """The pixel shape (sample aspect ratio) in the first sequence parameter
    set of an ``avcC`` box's payload, from its VUI; None when it gives none."""
    if len(avcc) < 8 or not avcc[5] & 0x1F:
        return None
    length = struct.unpack(">H", avcc[6:8])[0]
    # Drop the NAL header byte and the emulation-prevention bytes (00 00 03).
    sps = avcc[9:8 + length].replace(b"\x00\x00\x03", b"\x00\x00")
    try:
        b = _Bits(sps)
        profile = b.u(8)
        b.u(16)                                   # constraint flags, level
        b.ue()                                    # seq_parameter_set_id
        if profile in _AVC_HIGH_PROFILES:
            chroma = b.ue()
            if chroma == 3:
                b.u(1)                            # separate_colour_plane_flag
            b.ue()
            b.ue()                                # luma / chroma bit depth
            b.u(1)                                # qpprime_y_zero_transform_bypass
            if b.u(1):                            # seq_scaling_matrix_present
                for i in range(12 if chroma == 3 else 8):
                    if b.u(1):
                        last = following = 8
                        for _ in range(16 if i < 6 else 64):
                            if following:
                                following = (last + b.se() + 256) % 256
                            last = following or last
        b.ue()                                    # log2_max_frame_num_minus4
        order = b.ue()                            # pic_order_cnt_type
        if order == 0:
            b.ue()
        elif order == 1:
            b.u(1)
            b.se()
            b.se()
            for _ in range(b.ue()):
                b.se()
        b.ue()                                    # max_num_ref_frames
        b.u(1)
        b.ue()
        b.ue()                                    # width / height in macroblocks
        if not b.u(1):                            # frame_mbs_only_flag
            b.u(1)
        b.u(1)                                    # direct_8x8_inference_flag
        if b.u(1):                                # frame_cropping_flag
            for _ in range(4):
                b.ue()
        if not b.u(1) or not b.u(1):              # VUI, aspect_ratio_info
            return None
        idc = b.u(8)
        if idc == 255:
            return b.u(16), b.u(16)
        return _AVC_PIXEL_SHAPES[idc - 1] if 1 <= idc <= len(_AVC_PIXEL_SHAPES) else None
    except (IndexError, ValueError):
        return None


def _flv_frame_size(path: Path) -> "Optional[tuple[int, int]]":
    """``width`` and ``height`` from an ``.flv``'s ``onMetaData`` in its
    first 2 KB: each an AMF0 name (2-byte length, then the name), marker 0,
    and an 8-byte big-endian double.  ``None`` when either is missing."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(2048)
    except OSError:
        return None
    if head[:3] != b"FLV":
        return None
    size = []
    for key in (b"\x00\x05width\x00", b"\x00\x06height\x00"):
        at = head.find(key)
        if at < 0 or at + len(key) + 8 > len(head):
            return None
        (value,) = struct.unpack(">d", head[at + len(key):at + len(key) + 8])
        if not 0 < value < 100_000:
            return None
        size.append(int(round(value)))
    return size[0], size[1]


# ── what HyperSpin can play ───────────────────────────────────────────────────

#: What HyperSpin 1.5's Flash player plays, for messages.
PLAYABLE = "an MP4 with H.264 video and AAC sound (or none), or an FLV"

#: The command that converts the pool's videos HyperSpin can't play.
CONVERT_COMMAND = "spindoctor introvideo convert --apply"

#: Other containers, told by their first bytes: (test, what to call one).
_OTHER_CONTAINERS = (
    (lambda h: h[:4] == b"\x1aE\xdf\xa3" and b"webm" in h[:64], "a WebM file"),
    (lambda h: h[:4] == b"\x1aE\xdf\xa3", "an MKV (Matroska) file"),
    (lambda h: h[:4] == b"RIFF" and h[8:12] == b"AVI ", "an AVI file"),
    (lambda h: h[:16] == bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"), "a WMV (ASF) file"),
    (lambda h: h[:4] == b"\x00\x00\x01\xba", "an MPEG program stream (MPG)"),
    (lambda h: h[:1] == b"G" and h[188:189] == b"G", "an MPEG transport stream (TS)"),
    (lambda h: h[:4] == b"OggS", "an Ogg file"),
)
#: First boxes of an MP4 / M4V / MOV (QuickTime may start with any of these).
_ISO_FIRST_BOXES = frozenset({b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot", b"uuid"})


def intro_problem(path: Path) -> Optional[str]:
    """Why HyperSpin can't play *path* as its intro, or None when it can.

    HyperSpin 1.5 plays its intro with its built-in Flash player, which
    plays an FLV, or an MP4 / M4V / MOV with H.264 video and AAC sound (or
    none). The swap copies the file over the target byte for byte, so what
    counts is what the file is, not its name: an MKV named ``.mp4`` is
    found by its first bytes. An H.264 header that sets ``constraint_set5``
    is a problem too: HyperSpin shows that picture black
    (:mod:`spindoctor.videoflags`). Reads a few header bytes; no ffprobe.
    Raises OSError when the file can't be read.
    """
    with open(path, "rb") as fh:
        end = os.fstat(fh.fileno()).st_size
        head = fh.read(256)
        if not head:
            return "an empty file"
        if head[:3] == b"FLV":
            if (videoflags.compat_in(fh, end, flv=True) or 0) & videoflags.SET5:
                return "an FLV whose H.264 header sets constraint_set5 (shown black)"
            return None
        if head[4:8] in _ISO_FIRST_BOXES:
            return _mp4_problem(fh, end)
    # A name that says MP4 or FLV is said to lie: "an MKV (Matroska) file named .mp4".
    suffix = Path(path).suffix
    named = f" named {suffix}" if suffix.lower() in videoflags.EXTENSIONS else ""
    for test, what in _OTHER_CONTAINERS:
        if test(head):
            return what + named
    return f"neither an MP4 nor an FLV{named}"


def _mp4_problem(fh, end: int) -> Optional[str]:
    codecs = videoflags.mp4_codecs(fh, end)
    if codecs is None:
        return "an MP4 with no movie header (moov box): cut short?"
    picture, sound = codecs
    if picture is None:
        return "an MP4 with no video track"
    if picture != videoflags.H264:
        return f"an MP4 with {picture} video, not H.264" if picture else "an MP4 whose video codec can't be read"
    if sound == "":
        return "an MP4 whose sound codec can't be read"
    if sound is not None and sound != videoflags.AAC:
        return f"an MP4 with {sound} sound, not AAC"
    if (videoflags.compat_in(fh, end, flv=False) or 0) & videoflags.SET5:
        return "an MP4 whose H.264 header sets constraint_set5 (shown black)"
    return None


def _pool_problem(path: Path) -> Optional[str]:
    """:func:`intro_problem` for a pool video; one that can't be read can't
    be copied either."""
    try:
        return intro_problem(path)
    except OSError as exc:
        return f"can't be read ({exc.strerror or exc})"


def target_problem(config: Config) -> Optional[str]:
    """Why HyperSpin can't play the intro in ``intro_video_target`` now, or
    None: it can, the target isn't there, or it can't be read (HyperSpin
    holds it open while it plays)."""
    target = _target_file(config)
    if not target.is_file():
        return None
    try:
        return intro_problem(target)
    except OSError:
        return None


# ── converting what HyperSpin can't play ──────────────────────────────────────

#: x264 settings for a picture that has to be re-encoded (AV1, VP9, HEVC …),
#: as ``check-videos`` uses for a wheel's videos: High profile, 8-bit 4:2:0
#: like every intro a real cabinet's HyperSpin played, at a quality that
#: looks the same as the source (CRF 16).
CONVERT_VIDEO = videoflags.TO_H264
#: The CRF in :data:`CONVERT_VIDEO`, for messages.
CONVERT_CRF = 16
#: Sound that isn't AAC becomes AAC at this rate (the intros a real cabinet
#: played had AAC at about 280 kb/s).
CONVERT_SOUND_KBPS = 256
#: The box a re-encoded picture is fitted into when HyperSpin's own
#: ``[Resolution]`` isn't known.
DEFAULT_MAX_SIZE = (1920, 1080)
#: Pictures an H.264 stream can carry and HyperSpin still play: copied as they are.
_COPY_PIX_FMTS = frozenset({"yuv420p", "yuvj420p"})
#: The file ffmpeg writes, beside the pool's videos: not a video extension,
#: so a swap that runs meanwhile never picks it.
_PART_SUFFIX = ".part"
#: What ``convert`` calls the MP4 ffmpeg is writing: ``<name>.mp4.<its process>.part``.
_LEFTOVER_RE = re.compile(r".+\.mp4\.(\d+)\.part", re.IGNORECASE)
_STOP_CHECK_SECONDS = 0.25
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
#: Codecs by ffprobe's name, for messages.
_CODEC_NAMES = {
    "h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "vp8": "VP8", "mpeg4": "MPEG-4 Part 2",
    "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "wmv1": "WMV", "wmv2": "WMV", "wmv3": "WMV",
    "vc1": "VC-1", "msmpeg4v3": "DivX 3", "theora": "Theora", "prores": "ProRes", "mjpeg": "Motion JPEG",
    "flv1": "Sorenson", "vp6f": "VP6", "aac": "AAC", "opus": "Opus", "vorbis": "Vorbis", "mp3": "MP3",
    "mp2": "MP2", "ac3": "AC-3", "eac3": "E-AC-3", "dts": "DTS", "flac": "FLAC", "alac": "ALAC",
    "wmav2": "WMA", "wmapro": "WMA Pro",
}


@dataclass
class ConvertPlan:
    """How :func:`convert_video` would turn one pool video into an MP4."""
    filename: str                       # the pool video HyperSpin can't play
    problem: str                        # why it can't (intro_problem)
    output: str = ""                    # the MP4 it becomes, in the pool
    original: str = ""                  # the name it gets in Disabled
    picture: str = ""                   # e.g. "AV1 3840x2160"
    copy_picture: bool = False          # H.264 already: copied as it is, nothing lost
    size: "Optional[tuple[int, int]]" = None    # re-encoded to this size; None keeps the size
    sound: str = ""                     # e.g. "Opus"; "" for no sound
    copy_sound: bool = False            # AAC already, or no sound: copied as it is
    downmix: bool = False               # more than two channels: converted to stereo
    seconds: float = 0.0
    blocked: Optional[str] = None       # why it can't be converted


def _codec(stream: Optional[dict]) -> str:
    name = (stream or {}).get("codec_name") or ""
    return _CODEC_NAMES.get(name, name.upper())


def _probe(ffprobe: str, path: Path) -> Optional[dict]:
    """``{"video", "audio", "seconds"}`` of *path* by ffprobe: its first
    picture that isn't cover art, its first sound (None for none), and its
    length; None when ffprobe can't read it."""
    try:
        done = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_entries",
             "stream=codec_type,codec_name,pix_fmt,width,height,channels:stream_disposition=attached_pic"
             ":format=duration", str(path)],
            capture_output=True, timeout=120, creationflags=_CREATE_NO_WINDOW)
        data = json.loads(done.stdout or b"{}")
        seconds = float((data.get("format") or {}).get("duration") or 0)
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return None
    if done.returncode != 0:
        return None
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {"video": video, "audio": audio, "seconds": seconds}


def _fit(width: int, height: int, box: "Optional[tuple[int, int]]") -> "Optional[tuple[int, int]]":
    """The even size *width* x *height* shrinks to inside *box*, keeping its
    shape; None when it already fits (a picture is never enlarged)."""
    if not box or not width or not height or (width <= box[0] and height <= box[1]):
        return None
    scale = min(box[0] / width, box[1] / height)
    return max(2, int(round(width * scale / 2)) * 2), max(2, int(round(height * scale / 2)) * 2)


def plan_conversions(
    config: Config, ffprobe: str, filenames: "Optional[list[str]]" = None, *,
    max_size: "Optional[tuple[int, int]]" = DEFAULT_MAX_SIZE,
) -> "list[ConvertPlan]":
    """How each enabled video HyperSpin can't play (or each of *filenames*)
    would be converted into an MP4 it plays.

    The picture is copied as it is when it's H.264 already (8-bit 4:2:0),
    so nothing is lost; any other picture is re-encoded to H.264 at a
    quality that looks the same (:data:`CONVERT_VIDEO`), fitted into
    *max_size* (HyperSpin's screen; None keeps the size). The sound is
    copied when it's AAC and converted to AAC otherwise. The MP4 is
    ``<name>.mp4`` in the pool, or ``<name>_2.mp4`` when that is taken, also
    by another one of this run (``a.avi`` and ``a.mkv``); the original goes
    to ``Disabled\\``, under a free name too. A video ffprobe can't read is
    left out (:attr:`ConvertPlan.blocked`).
    """
    pool = _pool_dir(config)
    disabled = _disabled_dir(pool)
    enabled = sorted(_list_dir_videos(pool), key=str.lower)
    if filenames is None:
        names = enabled
    else:
        by_lower = {n.lower(): n for n in enabled}
        names = [by_lower.get(n.lower(), n) for n in filenames]
    plans = []
    taken = _names(pool)                # names in the pool, and the MP4s of this run, lower case
    for name in names:
        if name not in enabled:
            plans.append(ConvertPlan(name, "", blocked="not in the pool (enabled videos only)"))
            continue
        problem = _pool_problem(pool / name)
        if problem is None:
            if filenames is not None:
                plans.append(ConvertPlan(name, "", blocked="HyperSpin plays it already"))
            continue
        plan = ConvertPlan(name, problem, original=_name_in(disabled, name, pool))
        plans.append(plan)
        if problem.startswith("can't be read"):
            plan.blocked = problem
            continue
        found = _probe(ffprobe, pool / name)
        if found is None:
            plan.blocked = "ffprobe can't read it"
            continue
        video, audio = found["video"], found["audio"]
        if video is None:
            plan.blocked = "it has no picture"
            continue
        plan.seconds = found["seconds"]
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        plan.picture = f"{_codec(video)} {width}x{height}"
        plan.copy_picture = video.get("codec_name") == "h264" and video.get("pix_fmt") in _COPY_PIX_FMTS
        if not plan.copy_picture:
            plan.size = _fit(width, height, max_size)
        plan.sound = _codec(audio) if audio else ""
        plan.copy_sound = audio is None or audio.get("codec_name") == "aac"
        plan.downmix = not plan.copy_sound and int(audio.get("channels") or 0) > 2
        mp4 = Path(name).stem + ".mp4"
        plan.output = next(n for n in (_numbered(mp4, i) for i in itertools.count(1))
                           if n.lower() == name.lower() or n.lower() not in taken)
        taken.add(plan.output.lower())
    return plans


def convert_command(ffmpeg: str, source: Path, out: Path, plan: ConvertPlan, *,
                    clear_flags: bool = False) -> "list[str]":
    """The ffmpeg command for *plan*: the first picture that isn't cover
    art and the first sound, no subtitles, chapters or data, into an MP4
    with its index at the front. *clear_flags* zeroes a copied H.264
    picture's ``constraint_set4`` / ``set5`` (:mod:`spindoctor.videoflags`)."""
    cmd = [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(source),
           "-map", "0:V:0", "-map", "0:a:0?", "-map_chapters", "-1", "-sn", "-dn"]
    if plan.copy_picture:
        cmd += ["-c:v", "copy"] + (["-bsf:v", videoflags.CLEAR_FLAGS] if clear_flags else [])
    else:
        if plan.size:
            cmd += ["-vf", f"scale={plan.size[0]}:{plan.size[1]}:flags=lanczos"]
        cmd += list(CONVERT_VIDEO)
    if plan.copy_sound:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", f"{CONVERT_SOUND_KBPS}k"] + (["-ac", "2"] if plan.downmix else [])
    return cmd + ["-movflags", "+faststart", "-f", "mp4", str(out)]


def _run_ffmpeg(cmd: "list[str]", timeout: float,
                stopped: "Callable[[], bool]" = lambda: False) -> Optional[str]:
    """None when ffmpeg finished, else why not. Runs at normal priority:
    below it, other work on the PC could leave ffmpeg a sixth of the
    processor, and one clip took 20 minutes instead of 11.

    Once *stopped* says so it ends ffmpeg and raises ``KeyboardInterrupt``,
    as Ctrl+C does; either way ffmpeg is gone when this returns."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                creationflags=_CREATE_NO_WINDOW)
    except OSError as exc:
        return f"couldn't run ffmpeg: {exc}"
    until = time.monotonic() + timeout
    try:
        while True:
            try:
                _out, err = proc.communicate(timeout=_STOP_CHECK_SECONDS)
                break
            except subprocess.TimeoutExpired:
                if stopped():
                    raise KeyboardInterrupt
                if time.monotonic() > until:
                    return f"ffmpeg took longer than {int(timeout)} seconds"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    if proc.returncode != 0:
        lines = [ln.strip() for ln in (err or b"").decode("utf-8", "replace").splitlines() if ln.strip()]
        return f"ffmpeg failed: {lines[-1][:200] if lines else 'no reason given'}"
    return None


_LEFT = "not converted, left as it is: "


def remove_leftovers(config: Config) -> "list[str]":
    """Remove the partial MP4s of conversions that were cut off, and return
    their names. Only ones named as :func:`convert_video` names them, whose
    SpinDoctor no longer runs: a browser leaves ``.part`` files here too."""
    removed = []
    pool = _pool_dir(config)
    for path in sorted(pool.iterdir()) if pool.is_dir() else ():
        match = _LEFTOVER_RE.fullmatch(path.name)
        if match is None or not path.is_file() or process_running(int(match.group(1))):
            continue
        try:
            path.unlink()
            removed.append(path.name)
        except OSError:
            pass
    return removed


def convert_video(config: Config, plan: ConvertPlan, ffmpeg: str, ffprobe: str,
                  stopped: "Callable[[], bool]" = lambda: False) -> Optional[str]:
    """Convert one pool video as *plan* says: None when done, else why not.
    Raises ``KeyboardInterrupt``, with ffmpeg ended and its file removed, once
    *stopped* says so.

    ffmpeg writes ``<output>.<pid>.part`` beside it. Only when that file is one
    HyperSpin plays (:func:`intro_problem`) and as long as the original
    (by ffprobe, within half a second or 1%) does it become ``<output>``, and
    the original moves to ``Disabled\\``: never deleted, ``restore`` puts
    it back. On any failure the original stays where it was, and the
    answer starts "not converted, left as it is"; the two rare failures
    between the moves say where each file is.
    """
    if plan.blocked:
        return plan.blocked
    pool = _pool_dir(config)
    source, final = pool / plan.filename, pool / plan.output
    part = pool / f"{plan.output}.{os.getpid()}{_PART_SUFFIX}"
    timeout = max(600.0, plan.seconds * 30)
    try:
        for clear in (False, True):
            why = _run_ffmpeg(convert_command(ffmpeg, source, part, plan, clear_flags=clear),
                              timeout, stopped)
            if why:
                return _LEFT + why
            problem = _pool_problem(part)
            if problem and "constraint_set5" in problem and plan.copy_picture and not clear:
                continue                    # copied with the flag that shows it black: clear it
            break
        if problem:
            return f"{_LEFT}the MP4 ffmpeg made is {problem}"
        after = _probe(ffprobe, part)
        off = abs(after["seconds"] - plan.seconds) if after else 0.0
        if after is None or (plan.seconds and off > max(0.5, plan.seconds * 0.01)):
            return f"{_LEFT}the MP4 ffmpeg made isn't as long as the original"
        disabled = _disabled_dir(pool)
        disabled.mkdir(parents=True, exist_ok=True)
        plan.original = _name_in(disabled, plan.filename, pool)
        if plan.output.lower() == plan.filename.lower():
            shutil.move(str(source), str(disabled / plan.original))     # frees the name first
            try:
                os.replace(part, final)
            except OSError as exc:
                return (f"the original is in Disabled\\ ('restore' puts it back), but the MP4 couldn't "
                        f"take its place: {exc}")
        else:
            taken = _find_case_insensitive(pool, plan.output)
            if taken is not None:       # put there since it was planned
                return f"{_LEFT}{taken.name} is in the pool already"
            os.replace(part, final)
            try:
                shutil.move(str(source), str(disabled / plan.original))
            except OSError as exc:
                return f"{plan.output} is in the pool, but the original couldn't move to Disabled\\: {exc}"
        return None
    except OSError as exc:
        return f"{_LEFT}{exc}"
    finally:
        try:
            part.unlink()
        except OSError:
            pass


def swap_retry_attempts(target: Path, pool: Optional[Path] = None) -> int:
    """How many times :func:`swap_video` tries the copy before giving up.

    Enough to outlast the clip in *target* (the one HyperSpin may be playing,
    holding the file open): its length plus :data:`SWAP_RETRY_MARGIN_SECONDS`,
    capped at :data:`SWAP_RETRY_MAX_SECONDS`, and never fewer than
    :data:`SWAP_RETRY_ATTEMPTS`. If the target can't be read (HyperSpin's
    lock may block reading too), the longest clip in *pool* stands in for
    it, enabled or disabled, since the target is always a copy of one of
    them. With no length at all, it's :data:`SWAP_RETRY_ATTEMPTS`.
    """
    attempts = SWAP_RETRY_ATTEMPTS
    length = video_duration_seconds(target)
    if length is None and pool is not None:
        lengths = [video_duration_seconds(d / name)
                   for d in (pool, _disabled_dir(pool)) for name in _list_dir_videos(d)]
        length = max((s for s in lengths if s is not None), default=None)
    if length is not None and SWAP_RETRY_DELAY_SECONDS > 0:
        window = min(length + SWAP_RETRY_MARGIN_SECONDS, SWAP_RETRY_MAX_SECONDS)
        attempts = max(attempts, int(math.ceil(window / SWAP_RETRY_DELAY_SECONDS)))
    return attempts


@dataclass
class ClipLengths:
    """Lengths of the enabled pool videos, for ``doctor``."""
    longest: Optional[str] = None        # file name of the longest readable clip
    longest_seconds: float = 0.0
    #: Clips the swap can't wait out (length + margin over SWAP_RETRY_MAX_SECONDS).
    too_long: "list[tuple[str, float]]" = field(default_factory=list)
    #: Enabled videos whose length can't be read (the swap waits 3 minutes).
    unreadable: "list[str]" = field(default_factory=list)


def pool_clip_lengths(config: Config) -> ClipLengths:
    """Read the length of every enabled pool video the swap can pick
    (headers only): one HyperSpin can't play is never the one playing."""
    pool = _pool_dir(config)
    out = ClipLengths()
    for name in sorted(_list_dir_videos(pool), key=str.lower):
        if _pool_problem(pool / name) is not None:
            continue
        seconds = video_duration_seconds(pool / name)
        if seconds is None:
            out.unreadable.append(name)
            continue
        if seconds > out.longest_seconds:
            out.longest, out.longest_seconds = name, seconds
        if seconds + SWAP_RETRY_MARGIN_SECONDS > SWAP_RETRY_MAX_SECONDS:
            out.too_long.append((name, seconds))
    return out


# ── pool management ──────────────────────────────────────────────────────────

def list_videos(config: Config) -> "list[VideoStatus]":
    """Every enabled (pool root) and disabled (``Disabled\\``) video, sorted
    by name, each with its length and why HyperSpin can't play it, if it can't."""
    pool = _pool_dir(config)
    place = Path(config.intro_video_target) if config.intro_video_target else None
    out = []
    for folder, enabled in ((pool, True), (_disabled_dir(pool), False)):
        for name, size in _list_dir_videos(folder).items():
            out.append(VideoStatus(filename=name, enabled=enabled, size_bytes=size,
                                   problem=_pool_problem(folder / name),
                                   seconds=video_duration_seconds(folder / name),
                                   plays_next=_is_copy_of(place, folder / name)))
    out.sort(key=lambda v: v.filename.lower())
    return out


def _is_copy_of(place: Optional[Path], video: Path) -> bool:
    """Whether *place*, where HyperSpin reads its intro, holds *video*."""
    try:
        return (place is not None and _path_key(video) != _path_key(place)
                and filecmp.cmp(place, video, shallow=False))
    except OSError:         # no intro there, or HyperSpin is playing it
        return False


def add_videos(
    config: Config, sources: "list[Path]", *, apply: bool = False,
) -> "list[AddResult]":
    """Copy each of *sources* into the pool root. Never overwrites an existing
    file: a different video with the name of one in the pool or ``Disabled\\``
    gets a free one, ``<name>_2``. A video that is in ``Disabled\\`` already
    isn't copied: it only has to be restored.

    Every source is validated up front — before any copy happens — so a
    missing file anywhere in the batch, or one that isn't a video by its name
    (the pool's list would never show it), aborts cleanly with nothing copied,
    rather than leaving earlier files in the batch copied but the rest
    silently skipped.
    """
    pool = _pool_dir(config)
    for source in sources:
        if not source.exists() or not source.is_file():
            raise IntroVideoError(f"Source video not found: {source}")
        if source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise IntroVideoError(
                f"{source.name} isn't a video SpinDoctor takes, so nothing was added. "
                f"Pick files that end in {', '.join(sorted(VIDEO_EXTENSIONS))}."
            )

    results = []
    disabled = _names(_disabled_dir(pool))
    coming: "dict[str, Path]" = {}      # names this run gives out, lower case -> the source
    for source in sources:
        for number in itertools.count(1):
            dest = pool / _numbered(source.name, number)
            key = dest.name.lower()
            existing = coming.get(key) or _find_case_insensitive(pool, dest.name)
            already_present = existing is not None and filecmp.cmp(source, existing, shallow=False)
            if already_present or not (existing or key in disabled or dest.exists()):
                break
        put_aside = None if already_present else next(
            (video for video in map(_disabled_dir(pool).joinpath, _list_dir_videos(_disabled_dir(pool)))
             if filecmp.cmp(source, video, shallow=False)), None)
        if put_aside is not None:
            dest = put_aside
        elif already_present:
            dest = _find_case_insensitive(pool, dest.name) or dest
        else:
            coming[key] = source
            if apply:
                pool.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, dest)
        results.append(AddResult(dest=dest, copied=not (already_present or put_aside),
                                 already_present=already_present, problem=_pool_problem(source),
                                 in_disabled=put_aside is not None))
    return results



def remove_videos(
    config: Config, filenames: "list[str]", *, apply: bool = False,
) -> "list[RemoveResult]":
    """Move each named, currently-enabled video into ``Disabled\\``.

    The video file is never deleted — ``restore`` moves it back later. One
    whose name ``Disabled\\`` has already gets a free one, ``<name>_2``.
    """
    pool = _pool_dir(config)
    disabled = _disabled_dir(pool)
    results = []
    for filename in filenames:
        match = _find_case_insensitive(pool, filename)
        if match is None:
            results.append(RemoveResult(filename=filename, moved=False, reason="not_found"))
            continue
        name = _name_in(disabled, match.name, pool)
        if apply:
            disabled.mkdir(parents=True, exist_ok=True)
            shutil.move(str(match), str(disabled / name))
        results.append(RemoveResult(filename=filename, moved=True, new_name=name))
    return results



def restore_videos(
    config: Config, filenames: "list[str]", *, apply: bool = False,
) -> "list[RestoreResult]":
    """Move each named, currently-disabled video back to the pool root, under
    a free name, ``<name>_2``, when the pool has one called that already."""
    pool = _pool_dir(config)
    disabled = _disabled_dir(pool)
    results = []
    for filename in filenames:
        match = _find_case_insensitive(disabled, filename)
        if match is None:
            results.append(RestoreResult(filename=filename, moved=False, reason="not_found"))
            continue
        name = _name_in(pool, match.name, disabled)
        if apply:
            pool.mkdir(parents=True, exist_ok=True)
            shutil.move(str(match), str(pool / name))
        results.append(RestoreResult(filename=filename, moved=True, new_name=name))
    return results



# ── the swap itself ──────────────────────────────────────────────────────────

def _named_video(pool: Path, enabled: "list[str]", filename: str) -> str:
    """The enabled video called *filename* (any case), as it is on disk.
    Raises :class:`IntroVideoError` when there is none, or HyperSpin can't
    play it."""
    name = next((n for n in enabled if n.lower() == filename.lower()), None)
    if name is None:
        if any(n.lower() == filename.lower() for n in _list_dir_videos(_disabled_dir(pool))):
            raise IntroVideoError(
                f"{filename} is disabled — put it back in the pool first: "
                f'spindoctor introvideo restore "{filename}" --apply'
            )
        raise IntroVideoError(
            f"{filename} is not a video in {pool} — 'spindoctor introvideo list' shows the names."
        )
    problem = _pool_problem(pool / name)
    if problem is not None:
        raise IntroVideoError(
            f"HyperSpin can't play {name} ({problem}). Convert it into an MP4 it plays: "
            f'spindoctor introvideo convert "{name}" --apply'
        )
    return name


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _intro_to_keep(pool: Path, place: Path) -> Optional[Path]:
    """Where the intro in *place* has to be copied before a swap replaces it:
    a free name in ``Disabled\\``. None when there is no intro there, or the
    pool has the same video under any name."""
    if not place.is_file():
        return None
    disabled = _disabled_dir(pool)
    for folder in (pool, disabled):
        for name in _list_dir_videos(folder):
            video = folder / name
            if _path_key(video) != _path_key(place) and filecmp.cmp(place, video, shallow=False):
                return None
    return disabled / _name_in(disabled, place.name, pool)


def _keep_intro(pool: Path, place: Path) -> Optional[Path]:
    dest = _intro_to_keep(pool, place)
    if dest is not None:
        part = dest.with_name(f"{dest.name}.{os.getpid()}{_PART_SUFFIX}")
        with open(place, "rb") as intro:        # in use: an OSError, and the swap waits
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with open(part, "wb") as copy:
                    shutil.copyfileobj(intro, copy)
                shutil.copystat(place, part)
                _replace_when_free(str(part), dest)
            except OSError as exc:
                raise IntroVideoError(
                    f"The intro HyperSpin plays now, {place}, couldn't be copied to {dest.parent} ({exc}), "
                    "so no other was put in its place. Check that SpinDoctor can write to that folder."
                ) from exc
            finally:
                try:
                    part.unlink()
                except OSError:
                    pass
    return dest


def swap_video(
    config: Config, filename: Optional[str] = None, *, apply: bool = False,
    rng: "Optional[random.Random]" = None,
    on_wait: "Optional[Callable[[OSError, float], None]]" = None,
) -> SwapResult:
    """Pick a random enabled video HyperSpin can play and copy it over
    ``intro_video_target``; with *filename*, copy that enabled video.

    The copy is made beside the target and takes its place once whole, so
    one cut short (a full drive, a log-off) leaves the intro as it was. An
    intro that isn't in the pool, such as the one HyperSpin came with, is
    first copied to ``Disabled\\`` (:attr:`SwapResult.kept`). A target inside
    the pool folder is never picked itself.

    A *filename* that isn't an enabled pool video, or that HyperSpin can't
    play, raises :class:`IntroVideoError` and leaves the target as it is:
    the caller asked for that video, so no other is put in its place.

    A live directory scan every call — no persisted order, nothing to go
    stale. Videos HyperSpin can't play (:func:`intro_problem`: an MKV,
    whatever its name, HEVC video, MP3 sound …) are never picked; they
    come back in :attr:`SwapResult.skipped`. An empty pool, or one with
    nothing HyperSpin can play, is a clean no-op (never raises), leaving
    the target as it is: this is the function the unattended logon task
    calls, and it must run reliably unattended. *rng* lets callers (tests)
    pass a seeded ``random.Random`` instead of the module-level RNG.

    The swap is retried, :data:`SWAP_RETRY_DELAY_SECONDS` apart, while the
    target file is locked — expected at boot, since HyperSpin itself may
    still be holding ``intro_video_target`` open playing the *previous*
    intro video at the exact moment the logon-triggered swap runs, for the
    clip's whole length. :func:`swap_retry_attempts` sizes the window from
    that clip's length (3 minutes at least), and *on_wait* hears once why
    it waits and for how many seconds at most. Raises
    :class:`IntroVideoError` (not the raw ``OSError``) if every attempt
    fails, so the CLI reports it clearly and — once wired through the
    logon task's bat/vbs — Task Scheduler's Last Result reflects the
    real failure instead of silently reporting success. A target whose
    folder is missing, or that is a folder, raises it at once.
    """
    pool = _pool_dir(config)
    target = _target_file(config)
    place = Path(os.path.realpath(target))      # through a link, as a copy goes
    candidates: "list[str]" = []
    skipped: "list[tuple[str, str]]" = []
    names = sorted(_list_dir_videos(pool).keys())
    if filename is not None:
        names = [_named_video(pool, names, filename)]
    else:
        names = [n for n in names if _path_key(pool / n) != _path_key(place)]
    for name in names:
        problem = _pool_problem(pool / name)
        if problem is None:
            candidates.append(name)
        else:
            skipped.append((name, problem))
    if not candidates:
        return SwapResult(picked=None, target=target, pool_size=0, skipped=skipped)
    if place.is_dir() or not place.parent.is_dir():
        raise IntroVideoError(
            (f"{target} is a folder, not a video file. " if place.is_dir()
             else f"The folder {target.parent} doesn't exist, so the intro can't be put there. ")
            + "Set the full path of the video HyperSpin plays when it starts ('Video HyperSpin "
              "plays at startup' on Setup, or `spindoctor config set intro_video_target <path>`)."
        )
    picker = rng if rng is not None else random
    picked = picker.choice(candidates)
    kept: Optional[Path] = None
    replaces = _path_key(pool / picked) != _path_key(place)
    if not apply:
        try:
            kept = _intro_to_keep(pool, place) if replaces else None
        except OSError:
            pass                # in use: the swap itself waits until it can tell
    else:
        attempts = swap_retry_attempts(target, pool)
        last_exc: Optional[OSError] = None
        # Named for this process, as a swap by hand can run while the log-on
        # one still waits. Left behind by a shutdown, `cleanup` finds it.
        part = place.with_name(f"{place.name}.{os.getpid()}{_PART_SUFFIX}")
        copied = False
        try:
            for attempt in range(attempts):
                try:
                    if not copied:
                        if replaces:
                            kept = _keep_intro(pool, place) or kept     # a retry finds it kept
                        shutil.copy2(pool / picked, part)
                        copied = True
                    os.replace(part, place)
                    last_exc = None
                    break
                except OSError as exc:
                    last_exc = exc
                    if attempt == 0 and on_wait is not None:
                        on_wait(exc, (attempts - 1) * SWAP_RETRY_DELAY_SECONDS)
                    if attempt < attempts - 1:
                        time.sleep(SWAP_RETRY_DELAY_SECONDS)
        finally:
            try:
                part.unlink()
            except OSError:
                pass
        if last_exc is not None:
            raise IntroVideoError(
                f"Could not copy {picked!r} over {target} after "
                f"{attempts} attempts, {SWAP_RETRY_DELAY_SECONDS}s "
                f"apart — still in use? ({last_exc})"
            ) from last_exc
    return SwapResult(picked=picked, target=target, pool_size=len(candidates), skipped=skipped,
                      kept=kept)


# ── Windows logon auto-run ───────────────────────────────────────────────────

def _sibling_spindoctor_exe() -> str:
    """Resolve the current executable's CLI worker, or the installed CLI."""
    from ._runtime import tool_command_text

    return tool_command_text("spindoctor")


def _swap_bat_dir() -> Path:
    """Directory the swap bat/vbs live in — always ``~/.spindoctor/``, the
    same stable location ``config.json`` already uses, regardless of
    frozen/source install. NOT next to the frozen exe: portable Windows
    installs unzip each release into its own version-numbered folder
    (e.g. ``spindoctor-win10-v2.11.0\\``), so a bat/vbs pair stored there
    gets silently orphaned the next time the cabinet owner upgrades into
    a new folder — the registered Task Scheduler entry would keep
    pointing at a script that may no longer exist. Writing here instead
    means the Task Scheduler task's target path never needs to change
    across upgrades; only its *contents* (which reference the running
    executable's embedded CLI worker on a frozen install, via
    :func:`_sibling_spindoctor_exe`) need a refresh — re-run
    ``introvideo install-autorun --apply`` once after upgrading. Does NOT
    create the directory; only :func:`_write_swap_bat` does that, so
    computing a preview path (dry-run) never touches disk.
    """
    return Path.home() / ".spindoctor"


def _swap_bat_path() -> Path:
    return _swap_bat_dir() / SWAP_BAT_FILENAME


def _write_swap_bat(after_intro_minutes: Optional[float] = None) -> Path:
    """Write the .bat the logon task runs — a wait until
    *after_intro_minutes* after HyperSpin's intro has ended
    (:mod:`spindoctor.startup_wait`), `introvideo swap --apply`, then
    an explicit ``exit /b`` so the bat's own process exit code reliably
    reflects whether the swap succeeded (cmd.exe does not propagate a
    batch's last errorlevel as its own exit code unless told to). On a
    frozen install it first quits quietly if the EXE is gone, instead of
    letting ``start`` show "Windows cannot find ..." at every log on."""
    from ._runtime import missing_exe_guard
    from .startup_wait import task_lines

    exe = _sibling_spindoctor_exe()
    lines = (
        "@echo off\r\n"
        f"{missing_exe_guard()}"
        f"{task_lines(after_intro_minutes)}"
        f'start /LOW /B /WAIT "" {exe} introvideo swap --apply\r\n'
        "exit /b %errorlevel%\r\n"
    )
    bat_dir = _swap_bat_dir()
    bat_dir.mkdir(parents=True, exist_ok=True)
    bat_path = bat_dir / SWAP_BAT_FILENAME
    autostart.write_task_bat(bat_path, lines)
    return bat_path


def _write_swap_vbs(bat_path: Path) -> Path:
    """Hidden-window shim so the logon task never flashes a console window.

    Embeds *bat_path*'s full, already-known absolute path directly, rather
    than having the VBS re-derive its own folder at runtime from
    ``WScript.ScriptFullName`` (the previous approach). That runtime
    derivation had a real, confirmed-on-a-real-cabinet bug: the Python
    string literal building the VBS's `InStrRev` search argument had one
    backslash too many, so instead of searching for a single backslash
    (a normal Windows path separator), the generated VBS searched for
    two consecutive backslashes — which a normal path never contains.
    That search always returned "not found", so `Left(path, 0)` always
    returned an empty string, and the computed bat path silently
    collapsed to a bare filename with no folder at all. A bare relative
    filename resolves against the *caller's* working directory: Explorer
    sets that to the double-clicked file's own folder (so manual
    double-click testing always "worked"), but Task Scheduler does not
    use that folder as an action's working directory — so the exact same
    command silently failed to even find the .bat, every single time, at
    any delay. No error, nothing in Task Scheduler history, no log file,
    nothing — every symptom this bug produced. Embedding the full path
    here removes the dependency on the caller's working directory
    entirely, and with it this whole class of bug (there's no runtime
    path derivation left to get subtly wrong).

    Captures ``ws.Run``'s return value and exits with it via
    ``WScript.Quit`` — without this, wscript.exe always exits 0 regardless
    of whether the bat (and thus the swap) actually succeeded, which is
    exactly what made Task Scheduler's "Last Result" untrustworthy for
    diagnosing a real swap failure. Otherwise the same shape as gui.py's
    `_write_vbs_shim` for the wheel-refresh task (which has the same gap,
    not fixed here — out of scope for the intro-video swap).
    """
    vbs_content = (
        "' SpinDoctor intro-swap hidden launcher\r\n"
        "' Generated by spindoctor introvideo install-autorun — do not edit.\r\n"
        'Set ws = CreateObject("WScript.Shell")\r\n'
        f'rc = ws.Run(Chr(34) & "{bat_path}" & Chr(34), 0, True)\r\n'
        "WScript.Quit(rc)\r\n"
    )
    return autostart.write_task_vbs(bat_path, vbs_content)


def _autorun_command(vbs_path: Path) -> str:
    return f'wscript.exe //B "{vbs_path}"'


def install_autorun(
    config: Config, *, apply: bool = False, delay_minutes: Optional[float] = None,
) -> AutorunResult:
    """Register a Windows logon task that runs `introvideo swap --apply`
    *delay_minutes* (default: the wait it has now, else 2) after HyperSpin's
    intro video has ended.

    The task itself starts at log-on with no Task Scheduler delay; its .bat
    does the waiting, without loading SpinDoctor.

    Validates intro_randomizer_dir / intro_video_target are configured
    first (same pre-flight `swap_video` does), so install can't succeed
    against a config the swap itself would immediately fail against.
    Dry-run previews the bat/vbs paths and task name without writing
    anything or touching Task Scheduler — the only step that needs
    Windows is the `--apply` registration itself.
    """
    from .startup_wait import check_minutes

    minutes = autorun_minutes() if delay_minutes is None else check_minutes(delay_minutes)
    _pool_dir(config)
    _target_file(config)
    bat_path = _swap_bat_path()
    vbs_path = bat_path.with_suffix(".vbs")
    if not apply:
        return AutorunResult(
            bat_path=bat_path, vbs_path=vbs_path,
            task_name=AUTORUN_TASK_NAME, registered=False, minutes=minutes,
        )

    bat_path = _write_swap_bat(minutes)
    vbs_path = _write_swap_vbs(bat_path)
    result = autostart.create_logon_task(
        _autorun_command(vbs_path), name=AUTORUN_TASK_NAME,
    )
    return AutorunResult(
        bat_path=bat_path, vbs_path=vbs_path, task_name=AUTORUN_TASK_NAME,
        registered=True, output=result.output, minutes=minutes,
    )


def autorun_minutes() -> float:
    """The wait the logon task's `.bat` was written with, or the default."""
    from .startup_wait import bat_minutes

    return bat_minutes(_swap_bat_path())


def uninstall_autorun(*, apply: bool = False) -> AutorunResult:
    """Remove the logon task. Leaves the bat/vbs files (harmless leftovers)."""
    bat_path = _swap_bat_path()
    vbs_path = bat_path.with_suffix(".vbs")
    exists = autostart.task_exists(name=AUTORUN_TASK_NAME)
    if not apply:
        return AutorunResult(
            bat_path=bat_path, vbs_path=vbs_path,
            task_name=AUTORUN_TASK_NAME, registered=exists,
        )
    output = autostart.delete_logon_task(name=AUTORUN_TASK_NAME) if exists else ""
    return AutorunResult(
        bat_path=bat_path, vbs_path=vbs_path, task_name=AUTORUN_TASK_NAME,
        registered=False, output=output, removed=exists,
    )


def autorun_on() -> bool:
    """Whether the next login swaps the intro, as far as can be told."""
    try:
        return autostart.task_exists(name=AUTORUN_TASK_NAME)
    except RuntimeError:        # not Windows, or Task Scheduler didn't answer
        return False


def autorun_status() -> AutorunStatus:
    """Whether the logon task is registered, and whether it's stale.

    "Stale" means the task is registered but what it runs isn't what
    `install_autorun` would write now: the `.vbs` or the `.bat` is missing,
    the `.vbs` can't find the `.bat` (:func:`autostart.vbs_misses_bat`), the
    `.bat` has no wait for HyperSpin's intro (5.0.0 and earlier), or (frozen
    installs only) it doesn't reference this executable's embedded CLI
    worker — the situation after upgrading to a new version extracted into a
    new folder without re-running `install_autorun`. Re-running it fixes a
    stale task in place (same task name, `/F` overwrite — no need to
    uninstall first). On a non-frozen install the `.bat` calls bare
    `spindoctor`, which isn't tied to any specific folder.

    Windows-only — raises `autostart.NotSupportedError` elsewhere, same
    as autostart.py.
    """
    registered = autostart.task_exists(name=AUTORUN_TASK_NAME)
    if not registered:
        return AutorunStatus(registered=False, stale=False)
    bat_path = _swap_bat_path()
    try:
        bat = autostart.read_task_bat(bat_path)
    except OSError:
        bat = ""
    stale = (not bat_path.with_suffix(".vbs").is_file()
             or autostart.vbs_misses_bat(bat_path)
             or "set SPINDOCTOR_WAIT=" not in bat
             or (getattr(sys, "frozen", False) and _sibling_spindoctor_exe() not in bat))
    return AutorunStatus(registered=True, stale=stale)


def repair_autorun() -> bool:
    """Point a registered logon task at this EXE when the one it runs is gone.

    After a portable upgrade that renames or moves the EXE, the task's
    `.bat` keeps running the old path, and Windows shows "Windows cannot
    find ..." at every log on until someone re-runs `install_autorun`. The
    GUI calls this at launch: a frozen install rewrites the `.bat` and `.vbs`
    in place (the task itself still runs the same `.vbs`, so Task Scheduler
    is left alone), keeping the wait the `.bat` had. Only when the program the `.bat` runs no
    longer exists, so two installs side by side never take the task from
    each other; a `.vbs` that can't find the `.bat` is rewritten alone.
    Returns True when it rewrote either.
    """
    if not getattr(sys, "frozen", False):
        return False
    bat_path = _swap_bat_path()
    exe_gone = autostart.runs_missing_exe(bat_path)
    if not exe_gone and not autostart.vbs_misses_bat(bat_path):
        return False
    if not autostart.task_exists(name=AUTORUN_TASK_NAME):
        return False
    if exe_gone:
        _write_swap_bat(autorun_minutes())
    _write_swap_vbs(bat_path)
    return True
