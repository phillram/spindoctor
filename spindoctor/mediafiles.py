"""What a media file really holds, from its first bytes.

HyperSpin goes by a file's name: ``<game>.mp4`` in a wheel's ``Video``
folder is the game's video, whatever is in it.  Scrapers leave files there
that hold nothing it can show: an empty file, or a few bytes of text such as
``NOMEDIA`` where a site had no video.  HyperSpin then plays nothing, while
anything that only looks at names counts the game as having media.

:func:`check_file` reads the first :data:`HEAD_BYTES` bytes of a file and
says what it is, and whether that can be what its name says: a video for a
video's name, a picture (or a Flash file) for a picture's.  A file of
another kind of the same sort (an MP4 video named ``.flv``, a JPEG picture
named ``.png``) still counts, with a note: HyperSpin's Flash player reads
the content, not the name, and such files show.

Standard library only.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

#: How much of a file is read.
HEAD_BYTES = 32

#: Smaller than any whole video or picture.
FEW_BYTES = 24

#: What each kind is called in messages.
KIND_NAMES = {
    "mp4": "an MP4 video",
    "flv": "an FLV video",
    "avi": "an AVI video",
    "mkv": "a Matroska (MKV/WebM) video",
    "wmv": "a Windows Media video",
    "mpeg": "an MPEG video",
    "png": "a PNG picture",
    "jpeg": "a JPEG picture",
    "gif": "a GIF picture",
    "bmp": "a BMP picture",
    "webp": "a WebP picture",
    "tiff": "a TIFF picture",
    "swf": "a Flash file",
}

_VIDEO_KINDS = frozenset({"mp4", "flv", "avi", "mkv", "wmv", "mpeg"})
_PICTURE_KINDS = frozenset({"png", "jpeg", "gif", "bmp", "webp", "tiff", "swf"})

#: The kind each extension names.  Files with other extensions aren't judged.
NAMED = {
    ".mp4": "mp4", ".m4v": "mp4", ".mov": "mp4", ".f4v": "mp4",
    ".flv": "flv",
    ".avi": "avi",
    ".mkv": "mkv", ".webm": "mkv",
    ".wmv": "wmv",
    ".mpg": "mpeg", ".mpeg": "mpeg",
    ".png": "png",
    ".jpg": "jpeg", ".jpeg": "jpeg",
    ".gif": "gif",
    ".bmp": "bmp",
    ".webp": "webp",
    ".tif": "tiff", ".tiff": "tiff",
    ".swf": "swf",
}

# The box types an MP4 / QuickTime / 3GP / F4V file can start with.
_ISO_BOXES = frozenset({b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot", b"uuid", b"junk",
                        b"styp", b"sidx", b"pdin", b"moof"})
_TEXT_BYTES = frozenset(range(0x20, 0x7F)) | {0x09, 0x0A, 0x0D}


def sort_of(kind: str) -> str:
    """``"video"``, ``"picture"`` (Flash files too, which HyperSpin loads
    like pictures), or ``""`` for anything else."""
    if kind in _VIDEO_KINDS:
        return "video"
    if kind in _PICTURE_KINDS:
        return "picture"
    return ""


def kind_of(head: bytes, size: Optional[int] = None) -> str:
    """What a file starting with *head* is: a key of :data:`KIND_NAMES`,
    ``"text"``, or ``""`` when nothing known starts that way."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:3] == b"FLV":
        return "flv"
    if len(head) >= 8 and head[4:8] in _ISO_BOXES:
        return "mp4"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "mkv"
    if head[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11":
        return "wmv"
    if head[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "mpeg"
    if head[:3] in (b"FWS", b"CWS", b"ZWS"):
        return "swf"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    # "BM" alone could start any text; a BMP says its own size next.
    if head[:2] == b"BM" and len(head) >= 6 and size is not None \
            and int.from_bytes(head[2:6], "little") == size:
        return "bmp"
    body = head[3:] if head[:3] == b"\xef\xbb\xbf" else head
    if body and all(b in _TEXT_BYTES for b in body):
        return "text"
    return ""


def _first_words(head: bytes) -> str:
    text = head.decode("ascii", "replace").lstrip("﻿").replace("�", "")
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line[:24] + ("..." if len(line) > 24 else "")


@dataclass(frozen=True)
class FileCheck:
    """What :func:`check_file` found."""
    name: str
    size: int
    kind: str               # a key of KIND_NAMES, "text", "empty", "unreadable" or "" (unknown)
    problem: str = ""       # why it can't be what its name says; "" when it can
    note: str = ""          # another kind of the same sort: "an MP4 video named .flv"

    @property
    def counts(self) -> bool:
        """Whether it can be what its name says (an unreadable file gets the benefit of the doubt)."""
        return not self.problem


class Heads:
    """The first bytes of files a run has opened, so that :func:`check_file`
    needn't open them again. Kept with the file's size and date: one that has
    changed since is as good as unread."""

    def __init__(self) -> None:
        self._kept: dict[str, tuple[int, int, bytes]] = {}

    def keep(self, path, info: os.stat_result, head: bytes) -> None:
        self._kept[str(path)] = (info.st_size, info.st_mtime_ns, head)

    def get(self, path, info: os.stat_result) -> Optional[bytes]:
        size, date, head = self._kept.get(str(path), (-1, -1, b""))
        return head if (size, date) == (info.st_size, info.st_mtime_ns) else None


def check_file(path: Path, size: Optional[int] = None, ext: str = "", head: Optional[bytes] = None) -> FileCheck:
    """Read the start of *path* and judge it by its extension (see
    :data:`NAMED`; other extensions always count).  *size*, when the caller
    has it, saves a ``stat``.  *ext* is the extension a file will get that
    doesn't have it yet (a download's ``.part``).  *head* is the file's first
    :data:`HEAD_BYTES` bytes, when the caller has them: it isn't opened."""
    path = Path(path)
    ext = (ext or path.suffix).lower()
    named = NAMED.get(ext)
    try:
        if size is None:
            size = os.stat(path).st_size
        if named is None:
            return FileCheck(path.name, size, "")
        if size == 0:
            return FileCheck(path.name, 0, "empty", "empty (0 bytes)")
        if head is None:
            with open(path, "rb") as f:
                head = f.read(HEAD_BYTES)
    except OSError:
        return FileCheck(path.name, size or 0, "unreadable")
    kind = kind_of(head, size)
    wanted = sort_of(named)
    if kind == "text":
        words = _first_words(head)
        return FileCheck(path.name, size, kind, f'text reading "{words}"' if words else "blank text")
    if size < FEW_BYTES:
        return FileCheck(path.name, size, kind, f"only {size} bytes")
    if not kind:
        return FileCheck(path.name, size, kind, f"not {'a video' if wanted == 'video' else 'a picture'} "
                                                "(its first bytes are no video's or picture's)")
    if sort_of(kind) != wanted:
        return FileCheck(path.name, size, kind, f"{KIND_NAMES[kind]}, not {'a video' if wanted == 'video' else 'a picture'}")
    if kind != named:
        return FileCheck(path.name, size, kind, note=f"{KIND_NAMES[kind]} named {ext}")
    return FileCheck(path.name, size, kind)
