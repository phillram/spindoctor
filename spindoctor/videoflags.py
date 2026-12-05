"""H.264 videos HyperSpin shows black while their sound plays.

HyperSpin 1.5's video player shows an H.264 video black, with its sound
playing, when the stream's sequence header (SPS) sets
``constraint_set5_flag``.  That bit and ``constraint_set4_flag`` beside it
were reserved (always 0) in the first versions of H.264, and decoders made
then may refuse streams that set them; ffmpeg's ``h264_metadata`` filter
has an option to zero both for that reason.  Some scraped videos set
set5 (ScreenScraper clips of PlayStation Vita and Commodore 64 games, for
example).  ``constraint_set4`` alone plays, so only set5 is looked for.

Reading the flag needs no ffmpeg: it is in the ``profile_compatibility``
byte of the stream's decoder configuration (``avcC`` in an MP4 / M4V /
MOV, the first AVC sequence header in an FLV), whose bits are the SPS's.
Clearing it needs ffmpeg, and changes nothing else: the streams are
copied, not re-encoded (:func:`clear_flags`).

Videos come in through ``fetch-media`` downloads, ``media-add``,
``media-scan --apply`` and ``generate-media put-in``, which clear the flag
on the way in (``media._maybe_fix_video_flags``); ``check-videos`` finds
and fixes the ones already in HyperSpin's media (:func:`find_black_videos`,
:func:`fix_black_videos`, :func:`undo_last_fix`).
"""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional

from ._utils import _replace_when_free

if TYPE_CHECKING:
    from .media_scan import ImportResult

#: Bits of the ``profile_compatibility`` byte (``constraint_set0`` is 0x80).
SET4 = 0x08
SET5 = 0x04

#: Containers whose H.264 header :func:`compat_byte` reads.
EXTENSIONS = frozenset({".mp4", ".m4v", ".mov", ".flv"})

#: The bitstream filter that zeroes ``constraint_set4`` and ``constraint_set5``.
CLEAR_FLAGS = "h264_metadata=zero_new_constraint_set_flags=1"

#: The ``media-scan`` import manifest label of a ``check-videos --apply``.
LABEL = "check-videos"

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_AVC_ENTRIES = (b"avc1", b"avc2", b"avc3", b"avc4")
_VISUAL_FIELDS = 78      # a VisualSampleEntry's fields, between its header and its boxes
_FLV_TAGS = 64           # FLV tags looked at for the first video tag


# ─── reading ──────────────────────────────────────────────────────────────────

def _boxes(fh, start: int, end: int):
    """``(type, payload start, box end)`` of each ISO base media box in
    ``[start, end)``, one level deep; sizes are followed with seeks, so a
    large ``mdat`` is never read."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        head = fh.read(8)
        if len(head) < 8:
            return
        size, kind = struct.unpack(">I4s", head)
        header = 8
        if size == 1:                      # 64-bit size follows
            big = fh.read(8)
            if len(big) < 8:
                return
            size = struct.unpack(">Q", big)[0]
            header = 16
        elif size == 0:                    # runs to the end of its parent
            size = end - pos
        if size < header:
            return
        yield kind, pos + header, min(pos + size, end)
        pos += size


def _child(fh, start: int, end: int, kind: bytes) -> Optional[tuple[int, int]]:
    for found, payload, stop in _boxes(fh, start, end):
        if found == kind:
            return payload, stop
    return None


def _mp4_compat(fh, end: int) -> Optional[int]:
    moov = _child(fh, 0, end, b"moov")
    if moov is None:
        return None
    for kind, trak, trak_end in _boxes(fh, *moov):
        if kind != b"trak":
            continue
        box: Optional[tuple[int, int]] = (trak, trak_end)
        for step in (b"mdia", b"minf", b"stbl", b"stsd"):
            box = _child(fh, box[0], box[1], step)
            if box is None:
                break
        if box is None:
            continue
        # stsd: version and flags, an entry count, then the sample entries.
        for entry, payload, entry_end in _boxes(fh, box[0] + 8, box[1]):
            if entry not in _AVC_ENTRIES:
                continue
            avcc = _child(fh, payload + _VISUAL_FIELDS, entry_end, b"avcC")
            if avcc is None:
                continue
            fh.seek(avcc[0])
            record = fh.read(4)
            if len(record) == 4 and record[0] == 1:
                return record[2]
    return None


def _flv_compat(fh, end: int) -> Optional[int]:
    head = fh.read(9)
    if len(head) < 9 or head[:3] != b"FLV":
        return None
    pos = struct.unpack(">I", head[5:9])[0] + 4      # past PreviousTagSize0
    for _ in range(_FLV_TAGS):
        if pos + 11 > end:
            return None
        fh.seek(pos)
        tag = fh.read(11)
        if len(tag) < 11:
            return None
        size = int.from_bytes(tag[1:4], "big")
        if (tag[0] & 0x1F) == 9:                          # video
            body = fh.read(min(size, 16))
            if not body or (body[0] & 0x0F) != 7:         # not AVC
                return None
            # AVCPacketType 0, a composition time, then the record.
            if len(body) >= 9 and body[1] == 0 and body[5] == 1:
                return body[7]
        pos += 11 + size + 4
    return None


def compat_byte(path: Path) -> Optional[int]:
    """The ``profile_compatibility`` byte of *path*'s first H.264 video
    stream, or None: another container or codec, or a file that can't be
    read.  Reads a few header bytes; no ffmpeg."""
    suffix = Path(path).suffix.lower()
    if suffix not in EXTENSIONS:
        return None
    try:
        with open(path, "rb") as fh:
            end = os.fstat(fh.fileno()).st_size
            return _flv_compat(fh, end) if suffix == ".flv" else _mp4_compat(fh, end)
    except (OSError, struct.error):
        return None


def shows_black(path: Path) -> bool:
    """Whether HyperSpin shows *path* black: its H.264 header sets
    ``constraint_set5``."""
    compat = compat_byte(path)
    return compat is not None and bool(compat & SET5)


# ─── clearing ─────────────────────────────────────────────────────────────────

def fix_command(ffmpeg: str, src: Path, out: Path) -> list[str]:
    """Every stream copied, the video's ``constraint_set4`` / ``set5`` zeroed."""
    return [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(src),
            "-map", "0", "-c", "copy", "-bsf:v", CLEAR_FLAGS, str(out)]


def _streams(ffprobe: str, path: Path) -> Optional[tuple[list, float]]:
    """``(streams, seconds)`` of *path* by ffprobe, or None."""
    try:
        done = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_entries",
             "stream=codec_type,codec_name,width,height,nb_frames:format=duration", str(path)],
            capture_output=True, timeout=60, creationflags=_CREATE_NO_WINDOW)
        data = json.loads(done.stdout or b"{}")
        seconds = float(data.get("format", {}).get("duration") or 0)
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return None
    if done.returncode != 0:
        return None
    keys = ("codec_type", "codec_name", "width", "height", "nb_frames")
    return [tuple(s.get(k) for k in keys) for s in data.get("streams", [])], seconds


def _last_line(stderr: bytes) -> str:
    lines = [ln.strip() for ln in (stderr or b"").decode("utf-8", "replace").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else "no reason given"


def clear_flags(path: Path, ffmpeg: str, ffprobe: str, out: Optional[Path] = None) -> Optional[str]:
    """Clear *path*'s ``constraint_set4`` / ``set5`` without re-encoding:
    into *out*, or in place (through a temp file beside it, then an atomic
    replace).  The result must read clear and have the same streams, frame
    counts and length (within 0.1 s) by ffprobe, or nothing is replaced.
    None when done, else why not."""
    target = out or path.with_name(path.stem + "._flagtmp" + path.suffix)
    try:
        try:
            done = subprocess.run(fix_command(ffmpeg, path, target), capture_output=True, timeout=300,
                                  creationflags=_CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return "ffmpeg took longer than 300 seconds"
        except OSError as exc:
            return f"couldn't run ffmpeg: {exc}"
        if done.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
            return f"ffmpeg failed: {_last_line(done.stderr)}"
        compat = compat_byte(target)
        if compat is None or compat & (SET4 | SET5):
            return "the flag was still set after ffmpeg"
        before, after = _streams(ffprobe, path), _streams(ffprobe, target)
        if before is None or after is None:
            return "ffprobe couldn't read the video"
        if before[0] != after[0] or abs(before[1] - after[1]) > 0.1:
            return "the copy didn't have the same streams and length"
        if out is None:
            _replace_when_free(str(target), path)
        return None
    except OSError as exc:
        return str(exc)
    finally:
        if out is None:
            try:
                target.unlink()
            except OSError:
                pass


def left_black(path: Path, why: str) -> str:
    """The warning for a video that came in black and couldn't be fixed."""
    return (f"{path.name} will play black in HyperSpin (its H.264 header sets constraint_set5) and was "
            f"left as it is: {why}. Fix it with: spindoctor check-videos --all --apply")


# ─── HyperSpin's media ────────────────────────────────────────────────────────

@dataclass
class BlackVideo:
    system: str
    path: Path


@dataclass
class Scan:
    read: int = 0                    # videos looked at
    wheels: int = 0                  # Video folders looked in
    black: list[BlackVideo] = field(default_factory=list)


def video_folders(media_dir: Path, systems: Optional[Iterable[str]] = None) -> list[tuple[str, Path]]:
    """``(wheel, Media\\<wheel>\\Video)`` for *systems*, or for every folder
    in *media_dir* with a ``Video`` folder (the Main Menu's and the
    Favorites-style wheels' too)."""
    if systems is not None:
        names = list(systems)
    else:
        try:
            names = sorted((p.name for p in media_dir.iterdir() if p.is_dir()), key=str.lower)
        except OSError:
            names = []
    return [(name, media_dir / name / "Video") for name in names if (media_dir / name / "Video").is_dir()]


def find_black_videos(folders: Iterable[tuple[str, Path]]) -> Scan:
    """The videos HyperSpin shows black in each ``(wheel, folder)``: the
    files directly in it, as HyperSpin reads them."""
    scan = Scan()
    for system, folder in folders:
        scan.wheels += 1
        try:
            files = sorted((p for p in folder.iterdir() if p.suffix.lower() in EXTENSIONS),
                           key=lambda p: p.name.lower())
        except OSError:
            continue
        for path in files:
            if path.is_symlink() or not path.is_file():
                continue
            scan.read += 1
            if shows_black(path):
                scan.black.append(BlackVideo(system, path))
    return scan


@dataclass
class FixResult:
    fixed: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)    # (video, why not)
    import_result: Optional[ImportResult] = None   # putting the fixed copies in, if any


def fix_black_videos(config, videos: list[BlackVideo], ffmpeg: str, ffprobe: str,
                     manifest_dir: Optional[Path] = None) -> FixResult:
    """Clear the flag in *videos*: each fixed into a temp folder, then put
    over the original with ``media-scan``'s import (the original backed up
    first, the manifest labelled :data:`LABEL`, so :func:`undo_last_fix`
    or ``media-scan --undo`` puts them back)."""
    from .media_scan import LocalMediaFile, MediaScanReport, ScanMatch, import_media

    result = FixResult()
    with tempfile.TemporaryDirectory(prefix="spindoctor-videos-") as tmp:
        report = MediaScanReport(source_dir=Path(tmp))
        originals: dict[Path, Path] = {}
        for n, video in enumerate(videos):
            fixed = Path(tmp) / f"{n}{video.path.suffix.lower()}"
            why = clear_flags(video.path, ffmpeg, ffprobe, out=fixed)
            if why:
                result.failed.append((video.path, why))
                continue
            originals[fixed] = video.path
            report.matched.append(ScanMatch(
                local=LocalMediaFile(fixed, "video"), system=video.system, game_name=video.path.stem,
                score=1.0, target_path=video.path, target_exists=True, bucket="matched"))
        if report.matched:
            done = import_media(report, config, action="copy", overwrite=True,
                                manifest_dir=manifest_dir, label=LABEL)
            result.import_result = done
            result.fixed = [target for _src, target in done.imported]
            result.failed += [(originals.get(src, src), why) for src, why in done.skipped]
    return result


def last_fix(manifest_dir: Optional[Path] = None) -> Optional[Path]:
    """The newest import manifest a :func:`fix_black_videos` wrote."""
    from .media_scan import list_manifests

    for path in reversed(list_manifests(manifest_dir)):
        try:
            label = json.loads(path.read_text(encoding="utf-8")).get("label", "")
        except (OSError, ValueError, AttributeError):
            continue
        if label == LABEL:
            return path
    return None


def fixed_in(manifest: Path) -> list[Path]:
    """The videos a :func:`fix_black_videos` manifest replaced."""
    try:
        entries = json.loads(manifest.read_text(encoding="utf-8")).get("imports", [])
        return [Path(e["dest"]) for e in entries]
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return []


def undo_last_fix(manifest_dir: Optional[Path] = None) -> Optional[tuple[Path, dict]]:
    """Put back the originals of the newest :func:`fix_black_videos`:
    ``(manifest, summary)``, or None when there is none."""
    from .media_scan import undo_import

    manifest = last_fix(manifest_dir)
    if manifest is None:
        return None
    return manifest, undo_import(manifest)
