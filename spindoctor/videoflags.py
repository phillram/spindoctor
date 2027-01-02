"""Videos HyperSpin shows black while their sound plays, videos whose
picture it can't play, and videos it plays silent.

HyperSpin 1.5's video player shows an H.264 video black, with its sound
playing, when the stream's sequence header (SPS) sets
``constraint_set5_flag``.  That bit and ``constraint_set4_flag`` beside it
were reserved (always 0) in the first versions of H.264, and decoders made
then may refuse streams that set them; ffmpeg's ``h264_metadata`` filter
has an option to zero both for that reason.  Some scraped videos set
set5 (ScreenScraper clips of PlayStation Vita and Commodore 64 games, for
example).  ``constraint_set4`` alone plays, so only set5 is looked for.

Its Flash player plays no other picture than H.264 in an MP4: MPEG-4
Part 2 (four 2017 clips on a real cabinet's Apple IIGS wheel), HEVC, AV1
and the rest are found by the video track's sample entry.

The same player plays an MP4 whose sound isn't AAC silent: MP3 sound in an
MP4 (``mp4a`` with MPEG-1/2 audio in its ``esds``) does, on Windows 10 too,
and every sound but AAC is treated the same way, as ``fetch-media``'s own
conversion does (``media._audio_needs_reencode``).  FLVs are not checked:
FLV is Flash's own format, and MP3 is its usual sound.

When a wheel's Video folder holds both ``<game>.flv`` and ``<game>.mp4``,
HyperSpin plays the ``.flv`` (seen on a cabinet running HyperSpin 1.5.1:
a Pinball table played its 19-second ``.flv`` with sound, not the 1-minute
``.mp4`` with AC-3 sound beside it; a HyperSpin forum user found the same).
A video beside an ``.flv`` of its name never plays, so it isn't judged:
:attr:`Scan.unplayed` lists it instead.

Reading the flag and the sound's codec needs no ffmpeg: the flag is in the
``profile_compatibility`` byte of the stream's decoder configuration
(``avcC`` in an MP4 / M4V / MOV, the first AVC sequence header in an FLV),
whose bits are the SPS's; the codec is the first sound track's sample entry
(and, for ``mp4a``, its ``esds``).  Fixing needs ffmpeg, and leaves an
H.264 picture as it is: the flag is cleared with the streams copied
(:func:`clear_flags`), and the sound is converted to AAC with the picture
copied (:func:`convert_sound`).  Only a picture that isn't H.264 is
re-encoded (:func:`convert_picture`).

Videos come in through ``fetch-media`` downloads, ``media-add``,
``media-scan --apply`` and ``generate-media put-in``, which clear the flag
on the way in (``media._maybe_fix_video_flags``); ``fetch-media`` also
converts the sound of what it downloads (``media._maybe_fix_video_audio``).
``check-videos`` finds and fixes the ones already in HyperSpin's media
(:func:`find_videos`, :func:`fix_videos`, :func:`undo_last_fix`).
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
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from ._utils import _replace_when_free
from .mediafiles import HEAD_BYTES, Heads

if TYPE_CHECKING:
    from .media_scan import ImportResult

#: Bits of the ``profile_compatibility`` byte (``constraint_set0`` is 0x80).
SET4 = 0x08
SET5 = 0x04

#: Containers whose H.264 header :func:`compat_byte` reads.
EXTENSIONS = frozenset({".mp4", ".m4v", ".mov", ".flv"})

#: Containers whose sound :func:`sound_codec` reads.
SOUND_EXTENSIONS = frozenset({".mp4", ".m4v", ".mov"})

#: The one sound HyperSpin plays in an MP4.
AAC = "AAC"

#: The one picture HyperSpin plays in an MP4.
H264 = "H.264"

#: The bitstream filter that zeroes ``constraint_set4`` and ``constraint_set5``.
CLEAR_FLAGS = "h264_metadata=zero_new_constraint_set_flags=1"

#: ffmpeg's options that convert the sound to AAC, as ``fetch-media`` does.
TO_AAC = ("-c:a", "aac", "-b:a", "128k")

#: ffmpeg's options that re-encode a picture HyperSpin can't play: High
#: profile, 8-bit 4:2:0, at a quality that looks the same as the source.
TO_H264 = ("-c:v", "libx264", "-preset", "slow", "-crf", "16", "-profile:v", "high", "-pix_fmt", "yuv420p")

#: Fits a re-encoded picture into 1920x1080, keeping its shape and never
#: enlarging it, at the even size 4:2:0 needs.
_FIT = ("scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease"
        ":force_divisible_by=2:flags=lanczos")

#: The ``media-scan`` import manifest label of a ``check-videos --apply``.
LABEL = "check-videos"

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_AVC_ENTRIES = (b"avc1", b"avc2", b"avc3", b"avc4")
_VISUAL_FIELDS = 78      # a VisualSampleEntry's fields, between its header and its boxes
_SOUND_FIELDS = 28       # an AudioSampleEntry's; QuickTime's version 1 adds 16, version 2 36
_SOUND_EXTRA = {0: 0, 1: 16, 2: 36}
_FLV_TAGS = 64           # FLV tags looked at for the first video tag

#: Sound sample entries other than ``mp4a``, by the codec they hold.
_SOUND_ENTRIES = {
    b".mp3": "MP3", b"ms\x00\x55": "MP3", b"ac-3": "AC-3", b"ec-3": "E-AC-3", b"ac-4": "AC-4",
    b"Opus": "Opus", b"fLaC": "FLAC", b"alac": "ALAC", b"samr": "AMR", b"sawb": "AMR",
    b"dtsc": "DTS", b"dtsh": "DTS", b"dtsl": "DTS", b"dtse": "DTS", b"ima4": "ADPCM",
    b"sowt": "PCM", b"twos": "PCM", b"lpcm": "PCM", b"in24": "PCM", b"in32": "PCM",
    b"fl32": "PCM", b"fl64": "PCM", b"raw ": "PCM", b"NONE": "PCM", b"ulaw": "PCM", b"alaw": "PCM",
}
#: Video sample entries other than H.264's, by the codec they hold.
_VIDEO_ENTRIES = {
    b"hvc1": "HEVC (H.265)", b"hev1": "HEVC (H.265)", b"av01": "AV1", b"vp08": "VP8", b"vp09": "VP9",
    b"mp4v": "MPEG-4 Part 2", b"s263": "H.263", b"h263": "H.263", b"mp2v": "MPEG-2", b"m2v1": "MPEG-2",
    b"jpeg": "Motion JPEG", b"mjpa": "Motion JPEG", b"mjpb": "Motion JPEG", b"apcn": "ProRes",
    b"apch": "ProRes", b"apcs": "ProRes", b"apco": "ProRes", b"ap4h": "ProRes", b"SVQ1": "Sorenson",
    b"SVQ3": "Sorenson", b"cvid": "Cinepak", b"dvc ": "DV", b"dvcp": "DV",
}
#: ``mp4a`` sound by its ``esds`` objectTypeIndication.
_OBJECT_TYPES = {0x40: AAC, 0x66: AAC, 0x67: AAC, 0x68: AAC, 0x69: "MP3", 0x6B: "MP3",
                 0xA5: "AC-3", 0xA6: "E-AC-3", 0xA9: "DTS", 0xAD: "Opus", 0xDD: "Vorbis"}
#: MPEG-4 audio (0x40) object types that aren't AAC: MPEG-1/2 layers 1-3 and ALS.
_NOT_AAC = {32: "MP1", 33: "MP2", 34: "MP3", 36: "ALS"}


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


def _tracks(fh, end: int):
    """``(handler type, stsd payload start, stsd end)`` of each track of an
    MP4's ``moov``, in the file's order."""
    moov = _child(fh, 0, end, b"moov")
    if moov is None:
        return
    for kind, trak, trak_end in _boxes(fh, *moov):
        if kind != b"trak":
            continue
        mdia = _child(fh, trak, trak_end, b"mdia")
        box = mdia
        for step in (b"minf", b"stbl", b"stsd"):
            if box is None:
                break
            box = _child(fh, box[0], box[1], step)
        if mdia is None or box is None:
            continue
        handler = b""
        hdlr = _child(fh, mdia[0], mdia[1], b"hdlr")
        if hdlr is not None:
            fh.seek(hdlr[0] + 8)                     # past version, flags and pre_defined
            handler = fh.read(4)
        yield handler, box[0], box[1]


def _mp4_compat(fh, end: int) -> Optional[int]:
    for _handler, stsd, stsd_end in _tracks(fh, end):
        # stsd: version and flags, an entry count, then the sample entries.
        for entry, payload, entry_end in _boxes(fh, stsd + 8, stsd_end):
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


def _descriptor(data: bytes, pos: int) -> Optional[tuple[int, int, int]]:
    """``(tag, payload start, payload end)`` of the MPEG-4 descriptor at
    *pos* in an ``esds``, or None."""
    if pos >= len(data):
        return None
    tag, pos = data[pos], pos + 1
    size = 0
    for _ in range(4):                              # 7 bits a byte, the top bit "more"
        if pos >= len(data):
            return None
        byte, pos = data[pos], pos + 1
        size = (size << 7) | (byte & 0x7F)
        if not byte & 0x80:
            break
    return tag, pos, min(pos + size, len(data))


def _esds_codec(data: bytes) -> str:
    """The codec an ``esds`` box's payload names, or "" when it can't be
    told: its ES descriptor's decoder config, by objectTypeIndication, and
    for MPEG-4 audio by the AudioSpecificConfig's object type (an MP3 can
    be one: ``mp4a.40.34``)."""
    es = _descriptor(data, 4)                       # past the box's version and flags
    if es is None or es[0] != 0x03 or es[1] + 3 > es[2]:
        return ""
    flags, pos = data[es[1] + 2], es[1] + 3         # after ES_ID and the flags
    if flags & 0x80:                                # streamDependenceFlag
        pos += 2
    if flags & 0x40:                                # URL_Flag
        pos += 1 + (data[pos] if pos < len(data) else 0)
    if flags & 0x20:                                # OCRstreamFlag
        pos += 2
    config = _descriptor(data, pos)
    if config is None or config[0] != 0x04 or config[1] >= config[2]:
        return ""
    oti = data[config[1]]
    if oti == 0x40:
        info = _descriptor(data, config[1] + 13)    # after the decoder config's 13 bytes
        if info is not None and info[0] == 0x05 and info[1] < info[2]:
            aot = data[info[1]] >> 3
            if aot == 31 and info[1] + 1 < info[2]:  # an escape: 32 + the next 6 bits
                aot = 32 + (((data[info[1]] & 0x07) << 3) | (data[info[1] + 1] >> 5))
            return _NOT_AAC.get(aot, AAC)
    return _OBJECT_TYPES.get(oti, f"MPEG-4 audio 0x{oti:02X}")


def _sound_entry(fh, stsd: int, stsd_end: int) -> str:
    """The codec of a sound track's first sample entry, or "" when it can't
    be told."""
    for entry, payload, entry_end in _boxes(fh, stsd + 8, stsd_end):
        if entry != b"mp4a":
            name = entry.decode("latin-1").strip()
            return _SOUND_ENTRIES.get(entry) or (name if name.isprintable() else "")
        fh.seek(payload + 8)                         # past reserved and data_reference_index
        head = fh.read(2)
        version = struct.unpack(">H", head)[0] if len(head) == 2 else 0
        # The esds follows the entry's fields, or sits in a QuickTime wave box.
        extras = sorted(_SOUND_EXTRA.values(), key=lambda n: n != _SOUND_EXTRA.get(version, 0))
        for extra in extras:
            first = payload + _SOUND_FIELDS + extra
            esds = _child(fh, first, entry_end, b"esds")
            if esds is None:
                wave = _child(fh, first, entry_end, b"wave")
                esds = _child(fh, wave[0], wave[1], b"esds") if wave else None
            if esds is not None:
                fh.seek(esds[0])
                return _esds_codec(fh.read(min(esds[1] - esds[0], 512)))
        return ""
    return ""


def _mp4_sound(fh, end: int) -> Optional[str]:
    for handler, stsd, stsd_end in _tracks(fh, end):
        if handler == b"soun":
            return _sound_entry(fh, stsd, stsd_end) or None
    return None


def _video_entry(fh, stsd: int, stsd_end: int) -> str:
    """The codec of a video track's first sample entry, or "" when it can't
    be told."""
    for entry, _payload, _entry_end in _boxes(fh, stsd + 8, stsd_end):
        if entry in _AVC_ENTRIES:
            return H264
        name = entry.decode("latin-1").strip()
        return _VIDEO_ENTRIES.get(entry) or (name if name.isprintable() else "")
    return ""


def mp4_codecs(fh, end: int) -> Optional[tuple[Optional[str], Optional[str]]]:
    """``(picture, sound)``: the codecs of the first video track and the
    first sound track of the MP4 / M4V / MOV open in *fh*, whatever its
    file's name (``"H.264"``, ``"HEVC (H.265)"`` …; ``"AAC"``, ``"MP3"``
    …).  None for a track that isn't there, "" for one whose codec can't be
    told; None when the file has no ``moov`` box.  Reads box headers; no
    ffmpeg.  Raises OSError when the file can't be read."""
    try:
        if _child(fh, 0, end, b"moov") is None:
            return None
        picture: Optional[str] = None
        sound: Optional[str] = None
        for handler, stsd, stsd_end in _tracks(fh, end):
            if handler == b"vide" and picture is None:
                picture = _video_entry(fh, stsd, stsd_end)
            elif handler == b"soun" and sound is None:
                sound = _sound_entry(fh, stsd, stsd_end)
    except struct.error:
        return None
    return picture, sound


def compat_in(fh, end: int, *, flv: bool) -> Optional[int]:
    """:func:`compat_byte` of the MP4 (an FLV when *flv*) open in *fh*,
    whatever its file's name.  Raises OSError when the file can't be read."""
    fh.seek(0)
    try:
        return _flv_compat(fh, end) if flv else _mp4_compat(fh, end)
    except struct.error:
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


def _other_picture_in(fh, end: int) -> Optional[str]:
    """:func:`other_picture` of the MP4 open in *fh*."""
    codecs = mp4_codecs(fh, end)
    picture = codecs[0] if codecs else None
    return picture if picture and picture != H264 else None


def _sound_in(fh, end: int) -> Optional[str]:
    """:func:`sound_codec` of the MP4 open in *fh*."""
    try:
        return _mp4_sound(fh, end)
    except struct.error:
        return None


def other_picture(path: Path) -> Optional[str]:
    """The codec of *path*'s picture when HyperSpin can't play it: an MP4 /
    M4V / MOV whose first video track isn't H.264 (``"MPEG-4 Part 2"``,
    ``"HEVC (H.265)"`` …).  None for H.264, no video track, another
    container, a codec that can't be told, or a file that can't be read."""
    if Path(path).suffix.lower() not in SOUND_EXTENSIONS:
        return None
    try:
        with open(path, "rb") as fh:
            return _other_picture_in(fh, os.fstat(fh.fileno()).st_size)
    except OSError:
        return None


def sound_codec(path: Path) -> Optional[str]:
    """The codec of *path*'s first sound track (``"AAC"``, ``"MP3"``,
    ``"AC-3"`` …), or None: no sound track, another container, a codec that
    can't be told, or a file that can't be read.  Reads the MP4's ``moov``
    box headers; no ffmpeg."""
    if Path(path).suffix.lower() not in SOUND_EXTENSIONS:
        return None
    try:
        with open(path, "rb") as fh:
            return _sound_in(fh, os.fstat(fh.fileno()).st_size)
    except OSError:
        return None


def plays_silent(path: Path) -> Optional[str]:
    """The codec of *path*'s sound when HyperSpin plays it silent (an MP4 /
    M4V / MOV whose sound isn't AAC), else None."""
    codec = sound_codec(path)
    return codec if codec and codec != AAC else None


# ─── clearing and converting ──────────────────────────────────────────────────

def fix_command(ffmpeg: str, src: Path, out: Path, *, flags: bool = True, sound: bool = False,
                picture: bool = False) -> list[str]:
    """Every stream copied, the video's ``constraint_set4`` / ``set5``
    zeroed (*flags*), the sound converted to AAC (*sound*).  Data tracks
    are left out: ffmpeg can't copy a timecode track into an MP4, and
    writes it again from the video's own tag.  With *picture*, the first
    picture that isn't cover art is re-encoded to H.264 instead, and only
    it and the sound tracks are kept."""
    kept = ["-map", "0:V:0", "-map", "0:a?"] if picture else ["-map", "0", "-map", "-0:d"]
    cmd = [ffmpeg, "-y", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(src), *kept, "-c", "copy"]
    if picture:
        cmd += [*TO_H264, "-vf", _FIT]
    elif flags:
        cmd += ["-bsf:v", CLEAR_FLAGS]
    if sound:
        cmd += [*TO_AAC]
    if sound or picture:
        cmd += ["-movflags", "+faststart"]
    return cmd + [str(out)]


def _run_ffmpeg(cmd: list[str], target: Path, timeout: float) -> Optional[str]:
    """None when ffmpeg wrote *target*, else why not."""
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return f"ffmpeg took longer than {timeout:.0f} seconds"
    except OSError as exc:
        return f"couldn't run ffmpeg: {exc}"
    if done.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
        return f"ffmpeg failed: {_last_line(done.stderr)}"
    return None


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


def _kept(streams: list, sound: bool) -> list:
    """The streams a fix keeps as they were: all but data tracks, and the
    sound tracks only by their number when the sound was converted."""
    return [("audio",) if sound and s[0] == "audio" else s for s in streams if s[0] != "data"]


def clear_flags(path: Path, ffmpeg: str, ffprobe: str, out: Optional[Path] = None) -> Optional[str]:
    """Clear *path*'s ``constraint_set4`` / ``set5`` without re-encoding:
    into *out*, or in place (through a temp file beside it, then an atomic
    replace).  The result must read clear and have the same streams (data
    tracks aside), frame counts and length (within 0.1 s) by ffprobe, or
    nothing is replaced.  None when done, else why not."""
    return _rewrite(path, ffmpeg, ffprobe, out, flags=True, sound=False)


def convert_sound(path: Path, ffmpeg: str, ffprobe: str, out: Optional[Path] = None, *,
                  clear: bool = False) -> Optional[str]:
    """Convert *path*'s sound to AAC with the picture copied, not
    re-encoded, and clear ``constraint_set4`` / ``set5`` too when *clear*:
    into *out*, or in place.  The result's sound must read AAC, its other
    streams and frame counts be the same, with as many sound tracks, and
    its length the same within 0.1 s by ffprobe, or nothing is replaced.
    None when done, else why not."""
    return _rewrite(path, ffmpeg, ffprobe, out, flags=clear, sound=True)


def convert_picture(path: Path, ffmpeg: str, ffprobe: str, out: Path, *, sound: bool = False) -> Optional[str]:
    """Re-encode *path*'s picture to H.264 (:data:`TO_H264`, fitted into
    1920x1080, never enlarged) into *out*, its sound copied, or converted
    to AAC too when *sound*.  The result must be one HyperSpin plays, with
    as many sound tracks and the same length (within half a second or 1%)
    and frames (within 5 or 2%) by ffprobe.  None when done, else why not."""
    before = _streams(ffprobe, path)
    if before is None:
        return "ffprobe couldn't read the video"
    try:
        why = _run_ffmpeg(fix_command(ffmpeg, path, out, sound=sound, picture=True), out,
                          max(600.0, before[1] * 30))
        if why:
            return why
        compat = compat_byte(out)
        if compat is None or compat & SET5:
            return "the picture wasn't one HyperSpin plays after ffmpeg"
        if sound and sound_codec(out) != AAC:
            return "the sound wasn't AAC after ffmpeg"
    except OSError as exc:
        return str(exc)
    after = _streams(ffprobe, out)
    if after is None:
        return "ffprobe couldn't read the video"
    if (_sounds(before[0]) != _sounds(after[0]) or abs(before[1] - after[1]) > max(0.5, before[1] * 0.01)
            or not _same_frames(_frames(before[0]), _frames(after[0]))):
        return "the new video didn't have the same sound tracks, frames and length"
    return None


def _sounds(streams: list) -> int:
    return sum(1 for s in streams if s[0] == "audio")


def _frames(streams: list) -> int:
    """The first video track's frame count, or 0 when ffprobe gave none."""
    count = next((s[4] for s in streams if s[0] == "video"), None)
    return int(count) if str(count or "").isdigit() else 0


def _same_frames(before: int, after: int) -> bool:
    return not before or not after or abs(before - after) <= max(5, before * 0.02)


def _rewrite(path: Path, ffmpeg: str, ffprobe: str, out: Optional[Path], *, flags: bool,
             sound: bool) -> Optional[str]:
    target = out or path.with_name(path.stem + "._flagtmp" + path.suffix)
    try:
        why = _run_ffmpeg(fix_command(ffmpeg, path, target, flags=flags, sound=sound), target, 300)
        if why:
            return why
        if flags:
            compat = compat_byte(target)
            if compat is None or compat & (SET4 | SET5):
                return "the flag was still set after ffmpeg"
        if sound and sound_codec(target) != AAC:
            return "the sound wasn't AAC after ffmpeg"
        before, after = _streams(ffprobe, path), _streams(ffprobe, target)
        if before is None or after is None:
            return "ffprobe couldn't read the video"
        if (_kept(before[0], sound) != _kept(after[0], sound) or abs(before[1] - after[1]) > 0.1
                or (sound and any(s[1] != "aac" for s in after[0] if s[0] == "audio"))):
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
class OtherVideo:
    system: str
    path: Path
    codec: str                       # its picture's: "MPEG-4 Part 2", "HEVC (H.265)" …


@dataclass
class SilentVideo:
    system: str
    path: Path
    codec: str                       # its sound's: "MP3", "AC-3" …


@dataclass
class UnplayedVideo:
    system: str
    path: Path                       # an .mp4 (.m4v, .mov) beside an .flv of its name


@dataclass
class Scan:
    read: int = 0                    # videos looked at
    wheels: int = 0                  # Video folders looked in
    black: list[BlackVideo] = field(default_factory=list)
    other: list[OtherVideo] = field(default_factory=list)          # the picture isn't H.264
    silent: list[SilentVideo] = field(default_factory=list)
    unplayed: list[UnplayedVideo] = field(default_factory=list)    # not looked at: the .flv plays
    heads: Heads = field(default_factory=Heads, repr=False, compare=False)    # how each one read starts

    def other_by_wheel(self) -> dict[str, list[OtherVideo]]:
        """:attr:`other`, wheel by wheel, in the order they were found."""
        return _by_wheel(self.other)

    def silent_by_wheel(self) -> dict[str, list[SilentVideo]]:
        """:attr:`silent`, wheel by wheel, in the order they were found."""
        return _by_wheel(self.silent)


def _by_wheel(videos: list) -> dict[str, list]:
    wheels: dict[str, list] = {}
    for video in videos:
        wheels.setdefault(video.system, []).append(video)
    return wheels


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


def find_videos(folders: Iterable[tuple[str, Path]]) -> Scan:
    """The videos HyperSpin shows black, the ones whose picture it can't
    play and the ones it plays silent in each ``(wheel, folder)``: the
    files directly in it, as HyperSpin reads them.  A video beside an
    ``.flv`` of its name (in any case) never plays: it goes in
    :attr:`Scan.unplayed`, unread."""
    scan = Scan()
    for system, folder in folders:
        scan.wheels += 1
        try:
            files = sorted((p for p in folder.iterdir() if p.suffix.lower() in EXTENSIONS),
                           key=lambda p: p.name.lower())
        except OSError:
            continue
        flvs = {p.stem.lower() for p in files if p.suffix.lower() == ".flv" and p.is_file()}
        for path in files:
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() != ".flv" and path.stem.lower() in flvs:
                scan.unplayed.append(UnplayedVideo(system, path))
                continue
            scan.read += 1
            _look_at(system, path, scan)
    return scan


def _look_at(system: str, path: Path, scan: Scan) -> None:
    """Add what is wrong with the video *path* to *scan*: :func:`compat_byte`,
    :func:`other_picture`, and :func:`plays_silent` with the file opened once."""
    suffix = path.suffix.lower()
    try:
        with open(path, "rb") as fh:
            info = os.fstat(fh.fileno())
            scan.heads.keep(path, info, fh.read(HEAD_BYTES))
            end = info.st_size
            compat = compat_in(fh, end, flv=suffix == ".flv")
            if compat is not None and compat & SET5:
                scan.black.append(BlackVideo(system, path))
            if suffix not in SOUND_EXTENSIONS:
                return
            if compat is None:                       # not H.264, or not a video at all
                picture = _other_picture_in(fh, end)
                if picture:
                    scan.other.append(OtherVideo(system, path, picture))
            codec = _sound_in(fh, end)
            if codec and codec != AAC:
                scan.silent.append(SilentVideo(system, path, codec))
    except OSError:
        return                                       # can't be read: nothing to say about it


@dataclass
class FixResult:
    fixed: list[Path] = field(default_factory=list)
    converted: list[Path] = field(default_factory=list)    # the fixed ones whose sound is now AAC
    encoded: list[Path] = field(default_factory=list)      # the fixed ones whose picture was re-encoded
    failed: list[tuple[Path, str]] = field(default_factory=list)    # (video, why not)
    import_result: Optional[ImportResult] = None   # putting the fixed copies in, if any


def fix_videos(config, scan: Scan, ffmpeg: str, ffprobe: str, manifest_dir: Optional[Path] = None,
               on_encode: Optional[Callable[[int, int, Path], None]] = None) -> FixResult:
    """Fix the videos *scan* found, each once: a black one's flag cleared
    (:func:`clear_flags`), a silent one's sound converted to AAC, its flag
    cleared too if set (:func:`convert_sound`), a picture that isn't H.264
    re-encoded, with its sound converted if it needs it
    (:func:`convert_picture`; *on_encode* is told ``(which, of how many,
    the video)`` before each, as they take a while).  Each is fixed into a
    temp folder, then put over the original with ``media-scan``'s import
    (the original backed up first, the manifest labeled :data:`LABEL`, so
    :func:`undo_last_fix` or ``media-scan --undo`` puts them back)."""
    from .media_scan import LocalMediaFile, MediaScanReport, ScanMatch, import_media

    black = {video.path for video in scan.black}
    silent = {video.path for video in scan.silent}
    other = {video.path for video in scan.other}
    encoding = 0
    videos: dict[Path, str] = {}                    # each video once, in the order found
    for video in [*scan.black, *scan.silent, *scan.other]:
        videos.setdefault(video.path, video.system)
    result = FixResult()
    with tempfile.TemporaryDirectory(prefix="spindoctor-videos-") as tmp:
        report = MediaScanReport(source_dir=Path(tmp))
        originals: dict[Path, Path] = {}
        for n, (path, system) in enumerate(videos.items()):
            fixed = Path(tmp) / f"{n}{path.suffix.lower()}"
            if path in other:
                encoding += 1
                if on_encode:
                    on_encode(encoding, len(other), path)
                why = convert_picture(path, ffmpeg, ffprobe, fixed, sound=path in silent)
            elif path in silent:
                why = convert_sound(path, ffmpeg, ffprobe, out=fixed, clear=path in black)
            else:
                why = clear_flags(path, ffmpeg, ffprobe, out=fixed)
            if why:
                result.failed.append((path, why))
                continue
            originals[fixed] = path
            report.matched.append(ScanMatch(
                local=LocalMediaFile(fixed, "video"), system=system, game_name=path.stem,
                score=1.0, target_path=path, target_exists=True, bucket="matched"))
        if report.matched:
            done = import_media(report, config, action="copy", overwrite=True,
                                manifest_dir=manifest_dir, label=LABEL)
            result.import_result = done
            result.fixed = [target for _src, target in done.imported]
            result.converted = [target for src, target in done.imported if originals.get(src) in silent]
            result.encoded = [target for src, target in done.imported if originals.get(src) in other]
            result.failed += [(originals.get(src, src), why) for src, why in done.skipped]
    return result


def last_fix(manifest_dir: Optional[Path] = None) -> Optional[Path]:
    """The newest import manifest a :func:`fix_videos` wrote that undo can do something for."""
    from .media_scan import can_undo, list_manifests

    for path in reversed(list_manifests(manifest_dir)):
        try:
            label = json.loads(path.read_text(encoding="utf-8")).get("label", "")
        except (OSError, ValueError, AttributeError):
            continue
        if label == LABEL and can_undo(path):
            return path
    return None


def fixed_in(manifest: Path) -> list[Path]:
    """The videos a :func:`fix_videos` manifest replaced."""
    try:
        entries = json.loads(manifest.read_text(encoding="utf-8")).get("imports", [])
        return [Path(e["dest"]) for e in entries]
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return []


def undo_last_fix(manifest_dir: Optional[Path] = None) -> Optional[tuple[Path, dict]]:
    """Put back the originals of the newest :func:`fix_videos`:
    ``(manifest, summary)``, or None when there is none."""
    from .media_scan import undo_import

    manifest = last_fix(manifest_dir)
    if manifest is None:
        return None
    return manifest, undo_import(manifest)
