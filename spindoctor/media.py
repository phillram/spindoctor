"""Media asset downloading and local file management for SpinDoctor."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urljoin, urlparse

_log = logging.getLogger(__name__)

import requests

from . import mediafiles
from ._net import make_session
from ._redact import add_screenscraper_login, redact, screenscraper_login
from ._utils import win_safe_stem as _win_safe_stem
from .config import Config
from .placeholders import forget as _forget, taken as _taken


# Maps media type → tuple of path segments under <Media>/<System>/
MEDIA_DIR_MAP: dict[str, tuple[str, ...]] = {
    "wheel":      ("Images", "Wheel"),
    "background": ("Images", "Backgrounds"),
    "artwork":    ("Images", "Artwork1"),
    "title":      ("Images", "Artwork2"),
    "snap":       ("Images", "Artwork3"),
    "fade":       ("Images", "Artwork4"),
    "video":      ("Video",),
    "trailer":    ("Video", "Trailers"),
    "sound":      ("Sound",),
    "theme":      ("Themes",),
}

# Preview hands the file to the OS default app, so only media types may be
# opened; an extension taken from a remote URL could otherwise be .bat/.exe.
_PREVIEW_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
    ".mp4", ".avi", ".flv", ".mkv", ".mov", ".webm",
    ".mp3", ".wav", ".ogg", ".flac",
})

MEDIA_EXTENSIONS: dict[str, str] = {
    "wheel":      ".png",
    "background": ".jpg",
    "artwork":    ".png",
    "title":      ".png",
    "snap":       ".png",
    "fade":       ".png",
    "video":      ".mp4",
    "trailer":    ".mp4",
    "sound":      ".mp3",
    "theme":      ".zip",
}

# Ordered discovery formats, shared by imports, audit and detailed inspection.
# The first extension remains the preferred lookup when several files exist:
# for videos the .flv, which HyperSpin plays when a game has an .mp4 too.
MEDIA_SEARCH_EXTENSIONS: dict[str, tuple[str, ...]] = {
    **{kind: (".png", ".jpg", ".jpeg", ".gif", ".bmp")
       for kind in ("wheel", "background", "artwork", "title", "snap", "fade")},
    **{kind: (".flv", ".mp4", ".avi", ".mkv", ".mov", ".webm")
       for kind in ("video", "trailer")},
    "sound": (".mp3", ".wav", ".ogg", ".flac"),
    "theme": (".zip", ".swf"),
}


# HyperSpin Main Menu (top-level system tile) media layout.
# Files live under <Media>/Main Menu/<...>/<SYSTEM>.<ext>.
SYSTEM_MEDIA_DIR_MAP: dict[str, tuple[str, ...]] = {
    "wheel":      ("Images", "Wheel"),
    "background": ("Images", "Backgrounds"),
    "video":      ("Video",),
    "theme":      ("Themes",),
}

MAIN_MENU_DIR = "Main Menu"


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _drop_damaged_png_chunks(data: bytes) -> Optional[bytes]:
    """*data* without the optional PNG chunks whose checksum is wrong.

    A source's PNG can be whole apart from a bad CRC on an optional
    ("ancillary") chunk such as the color profile (``iCCP``); LaunchBox's
    logo for Final Fantasy Crystal Chronicles - Echoes of Time is one.
    Pillow refuses the whole file for it. Those chunks only describe the
    picture, so they can go. Returns None when nothing needs dropping or
    the file isn't a PNG. Raises ValueError for a cut-short PNG or a damaged
    required chunk (``IHDR``, ``IDAT``, …: upper-case first letter).

    Pillow's ``ImageFile.LOAD_TRUNCATED_IMAGES`` would skip those checksums
    too, but it is one process-wide switch that also lets cut-short files
    through, and ``fetch-media`` downloads on several threads at once.
    """
    if not data.startswith(_PNG_SIGNATURE):
        return None
    import struct
    import zlib

    out = [_PNG_SIGNATURE]
    dropped = False
    pos = len(_PNG_SIGNATURE)
    while pos < len(data):
        if pos + 12 > len(data):
            raise ValueError("truncated PNG chunk")
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("truncated PNG chunk")
        crc = struct.unpack(">I", data[end - 4:end])[0]
        if zlib.crc32(data[pos + 4:end - 4]) & 0xFFFFFFFF != crc:
            if not ctype[0] & 0x20:   # required chunk: nothing to do
                raise ValueError(f"damaged required PNG chunk: {ctype!r}")
            dropped = True
        else:
            out.append(data[pos:end])
        pos = end
        if ctype == b"IEND":
            if length:
                raise ValueError("invalid PNG end chunk")
            return b"".join(out) if dropped else None
    raise ValueError("PNG has no complete end chunk")


def _open_image(path: Path):
    """Open *path* with Pillow, loaded, as ``(image, repaired_png_bytes)``.

    *repaired_png_bytes* is the PNG without its damaged optional chunks
    (:func:`_drop_damaged_png_chunks`), else None. Check every PNG chunk
    before decoding: Pillow's load() ignores IDAT CRCs and a missing IEND.
    Raises when the PNG is incomplete or the picture can't be decoded.
    """
    import io

    from PIL import Image  # type: ignore[import]

    data = path.read_bytes()
    repaired = _drop_damaged_png_chunks(data)
    img = Image.open(io.BytesIO(repaired if repaired is not None else data))
    try:
        img.load()
        return img, repaired
    except Exception:
        img.close()
        raise


def _image_readable(path: Path) -> Optional[bool]:
    """Whether Pillow can read *path* as a picture (None without Pillow)."""
    try:
        import PIL  # type: ignore[import]  # noqa: F401
    except ImportError:
        return None
    try:
        img, _repaired = _open_image(path)
        img.close()
        return True
    except Exception:
        return False


_SOUND_EXTS = frozenset(MEDIA_SEARCH_EXTENSIONS["sound"])


def _wrong_reply(part: Path, dest: Path) -> str:
    """Why the finished download *part* isn't what belongs at *dest* ("" when it can be).

    A source without the file can answer "OK" with a word such as
    ``NOMEDIA``, an error page or another kind of file. The content decides,
    not the extension: a JPEG for a ``.png`` or an FLV for an ``.mp4`` is fine.
    """
    ext = dest.suffix.lower()
    if ext == ".png":
        readable = _image_readable(part)
        if readable is not None:
            return "" if readable else "the downloaded file isn't a picture SpinDoctor can read"
    if ext == ".zip":
        return "" if zipfile.is_zipfile(part) else "the downloaded file isn't a whole ZIP file"
    if ext in _SOUND_EXTS:
        with open(part, "rb") as f:
            head = f.read(512)
        # An MP3 can start with padding, so only what is clearly something
        # else is turned down. Media always has control bytes early on.
        kind = mediafiles.kind_of(head[:mediafiles.HEAD_BYTES], part.stat().st_size)
        if (kind and kind != "mp4") or head.startswith((b"PK\x03\x04", b"%PDF")) \
                or not any(b < 0x20 and b not in b"\t\n\r" for b in head):
            return "the downloaded file isn't a sound"
        return ""
    found = mediafiles.check_file(part, ext=ext)
    picture = mediafiles.sort_of(mediafiles.NAMED.get(ext, "")) == "picture"
    if found.counts or (picture and not found.kind and _image_readable(part)):
        return ""
    return f"the downloaded file can't be used: {found.problem}"


def _convert_to_png_inplace(path: Path) -> None:
    """Convert *path* to real PNG bytes in-place when Pillow is available.

    HyperSpin's Wheel / Artwork / Snap folders only load .png files.  Steam
    serves these as JPEG, so after downloading we need either actual PNG bytes
    or at minimum the .png extension (Windows GDI+ reads format from magic
    bytes, so JPEG content under a .png name works on the cabinet too, but
    real PNG is cleaner and avoids any renderer edge-cases). A PNG that
    Pillow reads only once its damaged optional chunks are dropped is
    rewritten without them, so every later step (and the cabinet) reads it.

    No-op when: Pillow is not installed, the file is already a sound PNG, or
    any error occurs during conversion (the JPEG-named-.png fallback still
    loads).
    """
    try:
        from PIL import Image  # type: ignore[import]  # noqa: F401
    except ImportError:
        return
    try:
        img, repaired = _open_image(path)
        with img:
            if img.format == "PNG":
                if repaired is not None:
                    tmp = path.with_name(path.name + ".fix")
                    tmp.write_bytes(repaired)
                    os.replace(tmp, path)
                    _log.info("Dropped damaged optional PNG chunks from %s", path)
                return
            out = img.convert("RGBA") if img.mode in ("RGBA", "LA", "P") else img.convert("RGB")
            out.save(path, format="PNG")
    except Exception as exc:
        _log.warning("PNG conversion failed for %s: %s", path, exc)


def _clear_solid_background(rgba, box: tuple[int, int]):
    """A logo drawn on one solid color, with that color made transparent.

    Some sources' "clear logos" aren't clear: TheGamesDB's logo for the DSi
    game 1001 BlockBusters is the logo on opaque white, which a wheel shows
    as a white box. When a picture has no transparent pixel and its four
    corners are one color, the area of that color reached from the corners
    is cleared, and the pixels along its edge fade by how close they are to
    it, so no fringe of it stays. Color inside the logo that the background
    doesn't reach (a white highlight) stays. A picture bigger than twice
    *box* is first shrunk to that, as the flood fill goes pixel by pixel.
    Returns the new RGBA image, or None for a picture that isn't one of
    these: one with transparency, corners of different colors, or where
    clearing would take under 5 % of it (no real background) or over 90 %
    (it's all that color).
    """
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # type: ignore[import]

    if rgba.getchannel("A").getextrema()[0] < 255:
        return None
    w, h = rgba.size
    corners = ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))
    bg = rgba.getpixel(corners[0])[:3]
    if any(max(abs(a - b) for a, b in zip(rgba.getpixel(c)[:3], bg)) > 12 for c in corners[1:]):
        return None
    limit = (2 * box[0], 2 * box[1])
    if w > limit[0] or h > limit[1]:
        scale = min(limit[0] / w, limit[1] / h)
        resample = getattr(Image, "Resampling", Image).LANCZOS
        rgba = rgba.resize((max(1, round(w * scale)), max(1, round(h * scale))), resample)
        w, h = rgba.size
        corners = ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))
    filled = rgba.copy()
    for xy in corners:
        if filled.getpixel(xy)[3]:
            ImageDraw.floodfill(filled, xy, (0, 0, 0, 0), thresh=60)
    cleared = filled.getchannel("A").point(lambda v: 255 if v == 0 else 0)
    share = cleared.histogram()[255] / (w * h)
    if share < 0.05 or share > 0.90:
        return None
    # Opaque pixels touching the cleared area: alpha by their distance from
    # the background color (twice the largest channel difference).
    edge = ImageChops.subtract(cleared.filter(ImageFilter.MaxFilter(3)), cleared)
    r, g, b = ImageChops.difference(filled.convert("RGB"), Image.new("RGB", (w, h), bg)).split()
    fade = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: min(255, 2 * v))
    filled.putalpha(Image.composite(fade, filled.getchannel("A"), edge))
    return filled


def _fit_wheel_inplace(path: Path, box: tuple[int, int], max_enlarge: float = 2.0) -> bool:
    """Trim a wheel logo's transparent margins and fit it into *box*.

    HyperSpin shows wheel pictures at their natural size, and scraped logos
    come at any size (LaunchBox's clear logos run from 140 to over 8,000
    pixels wide), so one wheel mixed thumbnails with logos far wider than the
    screen. The logo keeps its proportions and transparency; a small one is
    enlarged at most *max_enlarge* times. A logo on a solid background first
    loses it (:func:`_clear_solid_background`). A PNG Pillow reads only
    without its damaged optional chunks (:func:`_open_image`) is fitted and
    saved without them. Returns whether the file changed. No-op without
    Pillow, or on any error (the file stays as downloaded).
    """
    try:
        from PIL import Image  # type: ignore[import]
    except ImportError:
        return False
    try:
        img, repaired = _open_image(path)
        with img:
            rgba = img.convert("RGBA")
        changed = repaired is not None   # rewrite it without the damaged chunks
        clear = _clear_solid_background(rgba, box)
        if clear is not None:
            rgba = clear
            changed = True
        bbox = rgba.getchannel("A").getbbox()
        if bbox and bbox != (0, 0, rgba.width, rgba.height):
            rgba = rgba.crop(bbox)
            changed = True
        scale = min(box[0] / rgba.width, box[1] / rgba.height, max_enlarge)
        size = (max(1, round(rgba.width * scale)), max(1, round(rgba.height * scale)))
        if size != rgba.size:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            rgba = rgba.resize(size, resample)
            changed = True
        if changed:
            tmp = path.with_name(path.name + ".fit")
            rgba.save(tmp, format="PNG", optimize=True)
            os.replace(tmp, path)
        return changed
    except Exception as exc:
        _log.warning("Fitting wheel logo %s failed: %s", path, exc)
        return False


def _forget_standin(path: Path) -> None:
    """Real media is at *path* now: the stand-in list beside it, if any, stops
    naming it (:mod:`spindoctor.placeholders`)."""
    try:
        _forget(path)
    except OSError as exc:
        # The list goes on naming it; only its size then tells the two apart.
        _log.warning("Couldn't take %s out of its stand-in list: %s", path, exc)


def _open_in_default_app(path: Path) -> None:
    """Open *path* with the OS default app (best-effort; never raises)."""
    try:
        system = platform.system()
        if system == "Darwin":
            subprocess.run(["open", str(path)], check=False)
        elif system == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("Couldn't open %s in default app: %s", path, exc)


_VIDEO_CONTAINER_EXTS: frozenset[str] = frozenset({".mp4", ".mkv", ".avi", ".webm", ".mov"})

# HLS downloads below this size or duration are likely truncated (ffmpeg exited
# 0 with only the first 1-2 segments).  A Steam trailer at any reasonable quality
# runs well over 5 MB / 30 s; flag anything smaller so the user gets an
# actionable warning.
_HLS_MIN_BYTES: int = 5_000_000
_HLS_MIN_DURATION_SECS: float = 30.0
# That floor is for when the trailer's own length is unknown.  When the source
# lists it (Steam's HLS playlist does: the picker shows it as M:SS), a download
# is judged against that instead, so a whole 27-second trailer isn't flagged;
# only one short of it by more than 2 s or 5 % (whichever is more) is.
_HLS_LENGTH_SLACK_SECS: float = 2.0
_HLS_LENGTH_SLACK_SHARE: float = 0.05


def _probe_hls_duration(path: Path, ffprobe: Optional[str]) -> Optional[float]:
    """Return the shortest audio/video stream's duration, or None if unreadable.

    HLS renditions are downloaded separately: a complete audio track must
    not hide truncated video (or vice versa) behind the container duration.
    """
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "quiet",
             "-show_entries", "stream=codec_type,duration",
             "-of", "json",
             str(path)],
            capture_output=True, timeout=30,
        )
        if r.returncode == 0:
            durations = []
            for stream in json.loads(r.stdout or b"{}").get("streams", []):
                if stream.get("codec_type") not in ("video", "audio"):
                    continue
                try:
                    duration = float(stream.get("duration", ""))
                except (TypeError, ValueError):
                    continue
                if math.isfinite(duration) and duration >= 0:
                    durations.append(duration)
            return min(durations, default=None)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return None


def _hls_truncation_warning(
    label: str, size: int, duration: Optional[float], stderr_text: str,
    listed_secs: Optional[float] = None,
) -> str:
    """Return a non-empty warning string when the HLS output looks truncated.

    *listed_secs* is the trailer's length as the source lists it (a Steam
    candidate's ``duration_secs``).  When it is known, the download is judged
    against it: short of it by more than the slack is truncated, and its size
    is not judged (a short trailer is a small file).  Only when ffprobe can't
    read the length is the size checked, against the 5 MB floor scaled to the
    listed length.  With no listed length, the fixed 30 s / 5 MB floor applies.
    """
    def _fmt(secs: float) -> str:
        m, s = divmod(int(secs), 60)
        return f"{m}:{s:02d}" if m else f"{s}s"

    listed = listed_secs if listed_secs and listed_secs > 0 else None
    if listed is None:
        size_ok = size >= _HLS_MIN_BYTES
        dur_ok = duration is None or duration >= _HLS_MIN_DURATION_SECS
    elif duration is not None:
        slack = max(_HLS_LENGTH_SLACK_SECS, listed * _HLS_LENGTH_SLACK_SHARE)
        size_ok, dur_ok = True, duration >= listed - slack
    else:
        size_ok = size >= _HLS_MIN_BYTES * min(1.0, listed / _HLS_MIN_DURATION_SECS)
        dur_ok = True
    if size_ok and dur_ok:
        return ""
    reasons: list[str] = []
    if not size_ok:
        reasons.append(f"{size / 1_000_000:.1f} MB")
    if not dur_ok:
        assert duration is not None
        reasons.append(_fmt(duration))
    expected = (f"the trailer is listed as {_fmt(round(listed))}" if listed is not None
                else "expected ≥30 s / 5 MB for a full trailer")
    warn = (
        f"HLS output looks truncated ({', '.join(reasons)} — {expected}). "
        f"Re-run with --overwrite --apply or try a different "
        f"candidate index. See docs/troubleshooting.md."
    )
    _log.warning("Possible HLS truncation for %s (%d bytes, duration=%s, listed=%s):\n%s",
                 label, size, f"{duration:.1f}s" if duration is not None else "unknown",
                 f"{listed:.1f}s" if listed is not None else "unknown",
                 stderr_text[-2000:])
    return warn


def _pick_hls_variant(
    master_url: str, max_height: int, session
) -> tuple[str, Optional[str]]:
    """Return (video_variant_url, audio_rendition_url_or_None).

    Steam HLS master playlists separate audio into an EXT-X-MEDIA TYPE=AUDIO
    rendition rather than muxing it into the video variant segments.  When
    ffmpeg is given a video-only variant URL it silently drops all audio.
    This function also parses the EXT-X-MEDIA audio URI so the caller can
    pass it as a second -i input, restoring the audio track.

    Falls back to (master_url, None) on any parse/network error so ffmpeg can
    still attempt the download against the master (which it handles natively).
    """
    try:
        resp = session.get(master_url, timeout=15)
        resp.raise_for_status()
        base = getattr(resp, "url", None) or master_url
        variants: list[tuple[int, int, str]] = []  # (bandwidth, height, url)
        audio_url: Optional[str] = None
        lines = resp.text.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line and audio_url is None:
                for part in line[13:].split(","):
                    k, _, v = part.partition("=")
                    if k.strip() == "URI":
                        raw = v.strip().strip('"')
                        if raw:
                            audio_url = urljoin(base, raw)
                        break
            elif line.startswith("#EXT-X-STREAM-INF:"):
                bandwidth = height = 0
                for part in line[18:].split(","):
                    k, _, v = part.partition("=")
                    if k == "BANDWIDTH":
                        try:
                            bandwidth = int(v)
                        except ValueError:
                            pass
                    elif k == "RESOLUTION" and "x" in v:
                        try:
                            height = int(v.split("x")[-1])
                        except ValueError:
                            pass
                i += 1
                while i < len(lines) and (not lines[i].strip() or lines[i].startswith("#")):
                    i += 1
                if i < len(lines):
                    uri = urljoin(base, lines[i].strip())
                    if bandwidth and height:
                        variants.append((bandwidth, height, uri))
            i += 1
        if not variants:
            return master_url, None
        eligible = [(bw, h, url) for bw, h, url in variants if h <= max_height]
        if eligible:
            return max(eligible, key=lambda x: x[0])[2], audio_url
        # All variants exceed max_height — use the smallest available and warn.
        best = min(variants, key=lambda x: x[1])
        _log.warning(
            "HLS: no variant ≤%dp for %s — falling back to %dp",
            max_height, master_url.split("?")[0].rsplit("/", 1)[-1], best[1],
        )
        return best[2], audio_url
    except Exception:
        _log.debug("HLS variant parse failed for %s — using master", master_url)
        return master_url, None


def _download_hls_audio_to_file(
    audio_url: str, session, tmp_path: Path
) -> Optional[str]:
    """Download all segments of an HLS audio rendition into a concatenated fMP4 file.

    Steam audio renditions use CMAF/fMP4 segments (EXT-X-MAP + .m4s chunks).
    When the audio URL is passed directly to ffmpeg as a second -i, older
    Windows ffmpeg versions truncate the output after only a few seconds while
    still exiting 0 — the same class of bug that affected video until explicit
    variant selection was added.  For audio there is no lower-quality variant
    to fall back to, so we pre-download each segment via requests (which handles
    HTTPS correctly on all platforms), concatenate init + chunks into a plain
    fMP4 file, and hand that local file to ffmpeg instead.

    Returns str(tmp_path) on success, or None on any error; callers then fall
    back to passing the HLS URL directly to ffmpeg.
    """
    try:
        resp = session.get(audio_url, timeout=15)
        resp.raise_for_status()
        base = getattr(resp, "url", None) or audio_url
        lines = resp.text.splitlines()

        init_url: Optional[str] = None
        seg_urls: list[str] = []

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#EXT-X-MAP:"):
                for part in stripped[11:].split(","):
                    k, _, v = part.partition("=")
                    if k.strip() == "URI":
                        raw = v.strip().strip('"')
                        if raw:
                            init_url = urljoin(base, raw)
                        break
            elif stripped and not stripped.startswith("#"):
                uri = urljoin(base, stripped)
                seg_urls.append(uri)

        if not seg_urls:
            _log.debug("Audio rendition at %s has no segments", audio_url)
            return None

        with tmp_path.open("wb") as fh:
            if init_url:
                r = session.get(init_url, timeout=30)
                r.raise_for_status()
                fh.write(r.content)
            for seg_url in seg_urls:
                r = session.get(seg_url, timeout=30)
                r.raise_for_status()
                fh.write(r.content)

        _log.debug("Pre-downloaded %d audio segments to %s (%d bytes)",
                   len(seg_urls), tmp_path.name, tmp_path.stat().st_size)
        return str(tmp_path)
    except Exception as exc:
        _log.debug("Audio pre-download failed for %s: %s — passing URL to ffmpeg", audio_url, exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _find_ffmpeg(hint: str = "") -> tuple[Optional[str], Optional[str]]:
    """Return (ffmpeg, ffprobe) paths, or (None, None) if unavailable.

    Search order: user-configured hint → PATH → alongside the SpinDoctor
    binary (Windows cabinet installs where ffmpeg.exe lives next to the exe).
    """
    def _probe_for(ffmpeg_bin: str) -> Optional[str]:
        probe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
        sibling = Path(ffmpeg_bin).parent / probe_name
        return str(sibling) if sibling.exists() else shutil.which("ffprobe")

    if hint:
        p = Path(hint)
        if p.exists():
            probe = _probe_for(str(p))
            if probe:
                return str(p), probe

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        probe = _probe_for(ffmpeg)
        if probe:
            return ffmpeg, probe

    if sys.platform == "win32":
        here = Path(sys.executable).parent
        fb, fp = here / "ffmpeg.exe", here / "ffprobe.exe"
        if fb.exists() and fp.exists():
            return str(fb), str(fp)

    return None, None


def _audio_needs_reencode(ffprobe: str, path: Path) -> bool:
    """Return True when the first audio stream is not AAC.

    Some ScreenScraper videos have MP3 audio inside an MP4 container, behind
    an mp4a tag. HyperSpin's player plays such a video silent, on Windows 10
    too (as do AVFoundation on macOS and Media Foundation on Windows 7), so
    everything except "aac" is flagged. ``check-videos`` finds the ones
    already in HyperSpin's media (:mod:`spindoctor.videoflags`).
    """
    try:
        result = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-select_streams", "a:0", str(path)],
            capture_output=True, timeout=15,
        )
        if result.returncode != 0:
            return False
        streams = json.loads(result.stdout).get("streams", [])
        if not streams:
            return False
        return streams[0].get("codec_name", "").lower() != "aac"
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
        return False


def _reencode_audio_aac(ffmpeg: str, path: Path) -> bool:
    """Re-encode the audio track of *path* to AAC in-place, video stream copied.

    Uses a temp file + atomic replace so the original is never clobbered on
    failure. Returns True on success, False on any error.
    """
    tmp = path.with_name(path.stem + "._aactmp" + path.suffix)
    try:
        result = subprocess.run(
            [ffmpeg, "-y", "-i", str(path),
             "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
             str(tmp)],
            capture_output=True, timeout=120,
        )
        if result.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, path)
            return True
        _log.debug("ffmpeg audio re-encode failed (rc=%d): %s",
                   result.returncode, result.stderr[-300:] if result.stderr else "")
        return False
    except (OSError, subprocess.TimeoutExpired) as exc:
        _log.debug("ffmpeg audio re-encode error: %s", exc)
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


_FFMPEG_MISSING_WARNING = (
    "ffmpeg not found — the video's sound wasn't checked, and HyperSpin plays "
    "a video whose sound isn't AAC (MP3, for example) silent. "
    "Install ffmpeg and place ffmpeg.exe + ffprobe.exe next to spindoctor.exe "
    "(or set ffmpeg_path in config), then run: spindoctor check-videos --all --apply"
)


def _maybe_fix_video_audio(path: Path, media_type: str, ffmpeg_hint: str = "") -> Optional[str]:
    """Post-process a downloaded video to ensure audio plays on all platforms.

    Called after every successful video/trailer download. Returns a warning
    string when ffmpeg is unavailable (so callers can surface it to the user),
    or None when the fix succeeded or was not needed.
    """
    if media_type not in ("video", "trailer"):
        return None
    if path.suffix.lower() not in _VIDEO_CONTAINER_EXTS:
        return None
    ffmpeg, ffprobe = _find_ffmpeg(ffmpeg_hint)
    if not (ffmpeg and ffprobe):
        return _FFMPEG_MISSING_WARNING
    if not _audio_needs_reencode(ffprobe, path):
        return None
    if _reencode_audio_aac(ffmpeg, path):
        _log.info("Re-encoded audio to AAC: %s", path.name)
        return None
    warn = f"ffmpeg audio re-encode failed for {path.name} — video may be silent"
    _log.warning(warn)
    return warn


def _maybe_fix_video_flags(path: Path, ffmpeg_hint: str = "") -> tuple[bool, str]:
    """Clear the H.264 flag HyperSpin shows black (``constraint_set5``) in a
    video that just came in, without re-encoding (:mod:`spindoctor.videoflags`).

    ``(cleared, warning)``: the warning when the flag is set but ffmpeg is
    missing or couldn't clear it, so the video was left as it is.  Videos
    without the flag (nearly all) are only read, so no ffmpeg is needed.
    """
    from . import videoflags

    if path.is_symlink() or not videoflags.shows_black(path):
        return False, ""
    ffmpeg, ffprobe = _find_ffmpeg(ffmpeg_hint)
    why = (videoflags.clear_flags(path, ffmpeg, ffprobe) if ffmpeg and ffprobe
           else "ffmpeg not found (put ffmpeg.exe and ffprobe.exe next to spindoctor.exe, or set ffmpeg_path)")
    if why is None:
        _log.info("Cleared the H.264 flag HyperSpin shows black: %s", path.name)
        return True, ""
    warn = videoflags.left_black(path, why)
    _log.warning(warn)
    return False, warn


@dataclass
class DownloadResult:
    game_name: str
    media_type: str
    success: bool
    path: Optional[Path] = None
    skipped: bool = False
    error: str = ""
    warning: str = ""
    file_size_bytes: Optional[int] = None
    duration_secs: Optional[float] = None
    not_saved: bool = False   # it couldn't be written on this PC: a full drive, a file in use


class MediaDownloader:
    def __init__(self, config: Config, output_dir_override: Optional[Path] = None):
        self.config = config
        self._output_override = output_dir_override
        self._session = make_session()
        # Downloaded wheel logos are fitted to the size of the wheel pictures
        # already there (fetch-media --no-fit turns this off).
        self.fit_wheels = True
        self._wheel_boxes: dict[Path, tuple[int, int]] = {}

    def _wheel_box(self, dest: Path) -> tuple[int, int]:
        """The usual size of the wheel pictures in *dest*'s folder of
        HyperSpin's own media (not an --output-dir staging copy)."""
        folder = dest.parent
        try:
            folder = self.config.media_dir / folder.relative_to(self._media_base())
        except ValueError:
            pass
        box = self._wheel_boxes.get(folder)
        if box is None:
            from .genmedia import typical_size
            box = self._wheel_boxes[folder] = typical_size(folder)
        return box

    def _media_base(self) -> Path:
        if self._output_override:
            return self._output_override / "Media"
        return self.config.media_dir

    def media_path(self, system_name: str, game_name: str, media_type: str) -> Path:
        parts = MEDIA_DIR_MAP.get(media_type, (media_type.capitalize(),))
        ext = MEDIA_EXTENSIONS.get(media_type, "")
        # Strip Windows-invalid characters (especially ':') from the filename
        # stem — HyperSpin applies the same rule when resolving media lookups,
        # and Windows NTFS treats colons as Alternate Data Stream separators
        # (e.g. "Submachine: Legacy.png" → 0-byte "Submachine" + ADS).
        safe = _win_safe_stem(game_name)
        return self._media_base() / system_name / Path(*parts) / f"{safe}{ext}"

    def system_media_path(self, system_name: str, media_type: str) -> Path:
        """Return the HyperSpin Main Menu media path for *system_name*.

        Layout: ``<Media>/Main Menu/<Type>/<System>.<ext>``
        """
        parts = SYSTEM_MEDIA_DIR_MAP.get(
            media_type, MEDIA_DIR_MAP.get(media_type, (media_type.capitalize(),))
        )
        ext = MEDIA_EXTENSIONS.get(media_type, "")
        return (
            self._media_base() / MAIN_MENU_DIR
            / Path(*parts) / f"{_win_safe_stem(system_name)}{ext}"
        )

    # ── download from URL ──────────────────────────────────────────────────────

    def download(
        self,
        game_name: str,
        system_name: str,
        media_type: str,
        url: str,
        overwrite: bool = False,
        max_retries: int = 3,
    ) -> DownloadResult:
        if not url:
            return DownloadResult(game_name=game_name, media_type=media_type,
                                  success=False, error="No URL provided")

        dest = self.media_path(system_name, game_name, media_type)
        return self._download_to(
            dest, url, label=game_name, media_type=media_type,
            overwrite=overwrite, max_retries=max_retries,
        )

    def download_to_path(
        self,
        dest: Path,
        url: str,
        *,
        label: str = "",
        media_type: str = "",
        overwrite: bool = False,
        max_retries: int = 3,
        hls_max_height: Optional[int] = None,
        listed_secs: Optional[float] = None,
    ) -> DownloadResult:
        """Download a URL to a specific destination path (any HyperSpin location).

        *listed_secs* is the video's length as its source lists it (a
        candidate's ``duration_secs``); an HLS download is checked against it.
        """
        if not url:
            return DownloadResult(game_name=label, media_type=media_type,
                                  success=False, error="No URL provided")
        return self._download_to(dest, url, label=label, media_type=media_type,
                                 overwrite=overwrite, max_retries=max_retries,
                                 hls_max_height=hls_max_height, listed_secs=listed_secs)

    def _download_hls(
        self,
        dest: Path,
        url: str,
        *,
        label: str,
        media_type: str,
        overwrite: bool,
        hls_max_height: Optional[int] = None,
        listed_secs: Optional[float] = None,
    ) -> DownloadResult:
        """Download an HLS (.m3u8) stream to an MP4 file via ffmpeg."""
        ffmpeg_hint = getattr(self.config, "ffmpeg_path", "")
        ffmpeg, ffprobe = _find_ffmpeg(ffmpeg_hint)
        if not ffmpeg:
            return DownloadResult(
                game_name=label, media_type=media_type, success=False,
                error=(
                    "This Steam video uses HLS streaming (no direct MP4 available). "
                    "Install ffmpeg and place ffmpeg.exe + ffprobe.exe next to "
                    "spindoctor.exe to download it. See docs/troubleshooting.md."
                ),
            )

        dest = dest.with_suffix(".mp4")
        if _taken(dest) and not overwrite:
            return DownloadResult(game_name=label, media_type=media_type,
                                  success=True, path=dest, skipped=True)

        # Always parse the master playlist explicitly rather than letting ffmpeg
        # pick a variant internally.  ffmpeg's built-in selection chooses the
        # highest-bandwidth variant, which on Steam is a CMAF/fMP4-based stream
        # that older Windows ffmpeg versions truncate to ~9 s while still exiting 0.
        # Explicit variant selection (via requests + playlist parsing) reliably
        # picks a stream whose segments ffmpeg can fully download on Windows 7.
        # Use 9999 as "no cap" so best-quality downloads go through the same path.
        url, audio_url = _pick_hls_variant(
            url,
            hls_max_height if hls_max_height is not None else 9999,
            self._session,
        )

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.stem + "._hlstmp.mp4")
        tmp_audio = dest.with_name(dest.stem + "._audiotmp.mp4") if audio_url else None
        try:
            # Pre-download audio segments to a local fMP4 file when a separate
            # audio rendition is present.  Steam audio renditions use CMAF/fMP4
            # (.m4s) segments with EXT-X-MAP; older Windows ffmpeg versions
            # truncate the audio after a few seconds when reading such a playlist
            # as a second -i (the same family of bug that affected video before
            # explicit variant selection was added).  Downloading via requests
            # and writing a concatenated local file avoids the broken HLS demuxer
            # path entirely.  Falls back to the URL if the pre-download fails.
            audio_input: Optional[str] = audio_url
            if audio_url and tmp_audio:
                audio_input = _download_hls_audio_to_file(
                    audio_url, self._session, tmp_audio
                ) or audio_url

            # -protocol_whitelist: apply to each -i separately; it is a
            #   per-input format option in ffmpeg, not a global flag, so
            #   omitting it from a second -i leaves that input without https
            #   support on platforms where the default whitelist excludes it.
            # -c copy: stream-copy without re-encoding (see earlier note).
            # -movflags +faststart: moov atom at the start for WMP compat.
            if audio_url:
                cmd = [
                    ffmpeg, "-y",
                    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                    "-i", url,
                    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                    "-i", audio_input,
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c", "copy",
                    "-movflags", "+faststart",
                    str(tmp),
                ]
            else:
                cmd = [
                    ffmpeg, "-y",
                    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                    "-i", url,
                    "-c", "copy",
                    "-movflags", "+faststart",
                    str(tmp),
                ]
            result = subprocess.run(cmd, capture_output=True, timeout=300)
            stderr_text = (result.stderr or b"").decode("utf-8", errors="replace")
            if result.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                size = tmp.stat().st_size
                _log.debug("ffmpeg HLS OK for %s (%d bytes):\n%s",
                           label, size, stderr_text[-2000:])
                os.replace(tmp, dest)
                _forget_standin(dest)
                duration = _probe_hls_duration(dest, ffprobe)
                trunc_warn = _hls_truncation_warning(label, size, duration, stderr_text,
                                                     listed_secs)
                audio_warn = _maybe_fix_video_audio(dest, media_type, ffmpeg_hint)
                _cleared, flag_warn = _maybe_fix_video_flags(dest, ffmpeg_hint)
                warn = "\n".join(w for w in [trunc_warn, audio_warn, flag_warn] if w)
                return DownloadResult(game_name=label, media_type=media_type,
                                      success=True, path=dest, warning=warn,
                                      file_size_bytes=size, duration_secs=duration)
            _log.error("ffmpeg HLS failed (rc=%d) for %s:\n%s",
                       result.returncode, label, stderr_text)
            return DownloadResult(
                game_name=label, media_type=media_type, success=False,
                error=f"ffmpeg HLS download failed (rc={result.returncode}): "
                      f"{stderr_text[-400:]}",
            )
        except subprocess.TimeoutExpired:
            return DownloadResult(game_name=label, media_type=media_type,
                                  success=False, error="ffmpeg HLS download timed out")
        except OSError as exc:
            return DownloadResult(game_name=label, media_type=media_type,
                                  success=False, error=f"OSError: {exc}", not_saved=True)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if tmp_audio:
                try:
                    tmp_audio.unlink(missing_ok=True)
                except OSError:
                    pass

    def _download_to(
        self,
        dest: Path,
        url: str,
        *,
        label: str,
        media_type: str,
        overwrite: bool,
        max_retries: int,
        hls_max_height: Optional[int] = None,
        listed_secs: Optional[float] = None,
    ) -> DownloadResult:
        parsed = urlparse(url)
        url_ext = Path(parsed.path).suffix.lower()

        if url_ext == ".m3u8":
            return self._download_hls(dest, url, label=label,
                                      media_type=media_type, overwrite=overwrite,
                                      hls_max_height=hls_max_height,
                                      listed_secs=listed_secs)

        # Normalize destination extension to lowercase — HyperSpin filename
        # lookups are case-sensitive and expect lower-case extensions.
        if dest.suffix and dest.suffix != dest.suffix.lower():
            dest = dest.with_suffix(dest.suffix.lower())


        if _taken(dest) and not overwrite:
            return DownloadResult(game_name=label, media_type=media_type,
                                  success=True, path=dest, skipped=True)

        dest.parent.mkdir(parents=True, exist_ok=True)

        # Sidecar partial file. Bytes accumulate here; on success we atomically
        # rename to *dest*.  An interrupted run leaves only the .part behind, so
        # the next run can resume via HTTP Range without serving a half-written
        # file as if it were complete.
        part = dest.with_name(dest.name + ".part")
        part_info = part.with_name(part.name + ".json")
        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
        try:
            saved_info = json.loads(part_info.read_text(encoding="utf-8"))
            if not isinstance(saved_info, dict):
                saved_info = {}
        except (OSError, ValueError):
            saved_info = {}
        if overwrite and part.exists():
            try:
                part.unlink()
            except OSError:
                pass

        # Saved and shown URLs never carry the ScreenScraper account.
        login = screenscraper_login(self.config)
        request_url = add_screenscraper_login(url, login)

        # Retry with exponential backoff on 429 (Too Many Requests) and 503.
        # Other 4xx/5xx fail fast.
        attempt = 0
        backoff = 1.0
        last_error = ""
        while attempt < max_retries:
            attempt += 1
            resp = None
            try:
                existing = part.stat().st_size if part.exists() else 0
                if saved_info.get("url_hash") != url_hash or not saved_info.get("resumable", True):
                    existing = 0
                kwargs: dict = {"timeout": 30, "stream": True}
                if existing > 0:
                    kwargs["headers"] = {"Range": f"bytes={existing}-"}
                    if saved_info.get("validator"):
                        kwargs["headers"]["If-Range"] = saved_info["validator"]
                resp = self._session.get(request_url, **kwargs)

                if resp.status_code in (429, 503):
                    _ra = resp.headers.get("Retry-After", "")
                    try:
                        retry_after = float(_ra) if _ra else backoff
                    except ValueError:
                        retry_after = backoff
                    last_error = f"HTTP {resp.status_code}; retry after {retry_after:.1f}s"
                    resp.close()
                    time.sleep(min(retry_after, 30.0))
                    backoff *= 2
                    continue

                if resp.status_code == 416 and existing > 0:
                    # Range unsatisfiable — partial is stale or larger than the
                    # current resource. Drop it and retry from scratch.
                    resp.close()
                    try:
                        part.unlink()
                    except OSError:
                        pass
                    last_error = "HTTP 416; resetting partial download"
                    continue

                resp.raise_for_status()

                validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified", "")
                range_end = range_total = None
                if resp.status_code == 206:
                    content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",
                                                 resp.headers.get("Content-Range", ""))
                    valid_range = content_range and int(content_range[1]) == existing
                    if (not valid_range or int(content_range[2]) < existing
                            or (existing and saved_info.get("validator") and validator
                                and saved_info["validator"] != validator)):
                        part.unlink(missing_ok=True)
                        saved_info = {}
                        last_error = "Invalid or changed partial response; restarting download"
                        continue
                    range_end = int(content_range[2])
                    range_total = int(content_range[3])
                saved_info = {
                    "url_hash": url_hash,
                    "validator": validator,
                    # iter_content decodes compressed bodies; their offsets are
                    # not safe HTTP Range offsets on a subsequent request.
                    "resumable": resp.headers.get("Content-Encoding", "identity") == "identity",
                }
                if not (resp.status_code == 206 and existing > 0):
                    part.unlink(missing_ok=True)
                part_info.write_text(json.dumps(saved_info), encoding="utf-8")
                # 206 → server honored Range; append. Otherwise (incl. 200)
                # the server is sending the full body, so truncate.
                mode = "ab" if (resp.status_code == 206 and existing > 0) else "wb"
                with open(part, mode) as f:
                    for chunk in resp.iter_content(chunk_size=8192):
                        f.write(chunk)

                downloaded = part.stat().st_size
                if range_end is not None:
                    if downloaded != range_end + 1:
                        last_error = "Partial response length does not match Content-Range"
                        continue
                    if downloaded < range_total:
                        last_error = "Partial response has more bytes remaining"
                        continue
                    if downloaded != range_total:
                        part.unlink(missing_ok=True)
                        last_error = "Partial response exceeds resource length"
                        continue
                # Check for empty body BEFORE replacing dest so a server that
                # returns HTTP 200 with 0 bytes can't overwrite a valid file.
                try:
                    if part.stat().st_size == 0:
                        part.unlink(missing_ok=True)
                        last_error = "server returned an empty response (0 bytes)"
                        if attempt < max_retries:
                            time.sleep(backoff)
                            backoff *= 2
                            continue
                        return DownloadResult(
                            game_name=label, media_type=media_type,
                            success=False, error=last_error,
                        )
                except OSError:
                    pass

                # A reply that isn't the media would sit in the slot and count
                # as downloaded; fail it before it replaces anything there.
                wrong = _wrong_reply(part, dest)
                if wrong:
                    part.unlink(missing_ok=True)
                    try:
                        part_info.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return DownloadResult(game_name=label, media_type=media_type,
                                          success=False, error=wrong)

                os.replace(part, dest)
                _forget_standin(dest)
                try:
                    part_info.unlink(missing_ok=True)
                except OSError:
                    pass

                if dest.suffix == ".png":
                    _convert_to_png_inplace(dest)
                    if media_type == "wheel" and self.fit_wheels:
                        _fit_wheel_inplace(dest, self._wheel_box(dest))

                audio_warn = _maybe_fix_video_audio(
                    dest, media_type,
                    getattr(self.config, "ffmpeg_path", ""),
                )
                _cleared, flag_warn = _maybe_fix_video_flags(dest, getattr(self.config, "ffmpeg_path", ""))
                return DownloadResult(
                    game_name=label, media_type=media_type,
                    success=True, path=dest,
                    warning="\n".join(w for w in (audio_warn, flag_warn) if w),
                )
            except requests.HTTPError as e:
                # Non-retriable HTTP error (4xx/5xx other than 429/503/416,
                # which are handled above). A 404 or 500 won't go away on
                # retry — fail immediately so the caller gets a fast result
                # instead of waiting through max_retries × backoff.
                return DownloadResult(
                    game_name=label, media_type=media_type,
                    success=False, error=redact(str(e), login),
                )
            except requests.RequestException as e:
                last_error = redact(str(e), login)
                if attempt < max_retries:
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                return DownloadResult(
                    game_name=label, media_type=media_type,
                    success=False, error=last_error,
                )
            except OSError as e:
                # Disk full, antivirus lock, permission denied, etc. The
                # atomic-write contract guarantees the destination file
                # (if any pre-existed) is intact — os.replace is atomic
                # on POSIX and on Windows since Python 3.3. Surface the
                # OS error as a clean DownloadResult so callers don't
                # see a stack trace; leave the .part file in place so
                # the next run can resume.
                return DownloadResult(
                    game_name=label, media_type=media_type,
                    success=False, error=f"OSError: {e}", not_saved=True,
                )
            finally:
                if resp is not None:
                    close = getattr(resp, "close", None)
                    if close is not None:
                        try:
                            close()
                        except (OSError, requests.RequestException):
                            pass

        return DownloadResult(
            game_name=label, media_type=media_type,
            success=False, error=f"Gave up after {max_retries} attempts: {last_error}",
        )

    def jobs_for_metadata(
        self,
        game_name: str,
        metadata,
        media_types: Optional[list[str]] = None,
    ) -> list[tuple[str, str, str]]:
        """Return ``[(game_name, media_type, url), ...]`` for downloadable assets."""
        from .config import MEDIA_TYPES
        types = media_types or MEDIA_TYPES

        url_map = {
            "wheel":      getattr(metadata, "wheel_url", ""),
            "background": getattr(metadata, "background_url", ""),
            "artwork":    getattr(metadata, "artwork_url", ""),
            "title":      getattr(metadata, "title_url", ""),
            "snap":       getattr(metadata, "snap_url", ""),
            "fade":       getattr(metadata, "fade_url", ""),
            "video":      getattr(metadata, "video_url", ""),
            "trailer":    getattr(metadata, "trailer_url", ""),
            "sound":      getattr(metadata, "sound_url", ""),
            "theme":      getattr(metadata, "theme_url", ""),
        }
        return [(game_name, mt, url_map.get(mt, "")) for mt in types]

    def download_many(
        self,
        jobs: Iterable[tuple[str, str, str]],
        system_name: str,
        overwrite: bool = False,
        max_workers: int = 4,
        on_complete: Optional[Callable[[DownloadResult], None]] = None,
    ) -> list[DownloadResult]:
        """Download many assets concurrently.

        ``jobs`` is an iterable of ``(game_name, media_type, url)``.  Empty URLs
        produce a failed ``DownloadResult`` without hitting the network.
        ``on_complete`` (if provided) is called from the main thread for each
        finished job — useful for advancing a progress bar.
        """
        jobs_list = list(jobs)
        if not jobs_list:
            return []

        results: list[DownloadResult] = []
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as ex:
            future_to_job = {}
            for game_name, media_type, url in jobs_list:
                if not url:
                    r = DownloadResult(
                        game_name=game_name, media_type=media_type,
                        success=False, error="No URL from metadata source",
                    )
                    results.append(r)
                    if on_complete:
                        on_complete(r)
                    continue
                fut = ex.submit(
                    self.download, game_name, system_name, media_type, url, overwrite,
                )
                future_to_job[fut] = (game_name, media_type)

            for fut in as_completed(future_to_job):
                r = fut.result()
                results.append(r)
                if on_complete:
                    on_complete(r)

        return results

    # ── multi-candidate picker ────────────────────────────────────────────────

    def preview_candidate(self, candidate, idx: int = 0) -> Optional[Path]:
        """Download a media candidate to a temp file and open it with the OS app.

        Returns the temp file path on success, or None if download failed.
        Caller owns the temp file lifecycle (kept for the duration of the
        picker session so the user can compare candidates).
        """
        url = candidate.url
        if not url:
            return None
        # _download_hls saves HLS streams as .mp4, not .m3u8 — use the same
        # extension so tmp_path matches the file the downloader actually creates.
        url_ext = Path(urlparse(url).path).suffix.lower()
        if url_ext == ".m3u8":
            url_ext = ".mp4"
        # ScreenScraper serves media from mediaJeu.php, so the URL suffix is
        # often not the media type; its ``format`` field is.
        ext = url_ext if url_ext in _PREVIEW_EXTS else f".{(candidate.format or '').lower()}"
        if ext not in _PREVIEW_EXTS:
            _log.warning("Not previewing %s: %r is not a media file type", redact(url), ext)
            return None
        tmp_dir = Path(tempfile.gettempdir()) / "spindoctor_preview"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"candidate_{idx}_{abs(hash(url))}{ext}"
        if not tmp_path.exists():
            r = self.download_to_path(
                tmp_path, url, label="preview",
                media_type=candidate.source_type, overwrite=False,
            )
            if not r.success:
                return None
        _open_in_default_app(tmp_path)
        return tmp_path

    def download_with_picker(
        self,
        item_name: str,
        system_name: str,
        media_type: str,
        candidates: list,
        dest: Path,
        *,
        interactive: bool = True,
        skip_ambiguous: bool = False,
        overwrite: bool = False,
    ) -> DownloadResult:
        """Pick a candidate (interactive if needed) and download it to *dest*.

        Designed for both per-game and system-level media: caller computes the
        destination path (via ``media_path`` or ``system_media_path``) and
        passes the candidate list from ScreenScraper.

        ``skip_ambiguous`` returns a "skipped by user" result when there are
        multiple candidates, instead of either prompting or auto-picking.
        Used by non-TTY callers (GUI subprocesses, cron, CI).

        Returns a DownloadResult.  When the user skips, returns a skipped
        result with ``error`` set to "skipped by user".
        """
        from .matcher import pick_media

        if not candidates:
            return DownloadResult(game_name=item_name, media_type=media_type,
                                  success=False, error="No candidates available")

        chosen = pick_media(
            item_name, media_type, candidates, system_name,
            interactive=interactive,
            skip_ambiguous=skip_ambiguous,
            previewer=(self.preview_candidate if interactive else None),
        )
        if chosen is None:
            return DownloadResult(
                game_name=item_name, media_type=media_type,
                success=False, skipped=True, error="skipped by user",
            )
        return self.download_to_path(
            dest, chosen.url, label=item_name, media_type=media_type,
            overwrite=overwrite, listed_secs=getattr(chosen, "duration_secs", None),
        )

    # ── add local file ─────────────────────────────────────────────────────────

    def add_local_file(
        self,
        source_path: Path,
        game_name: str,
        system_name: str,
        media_type: str,
        move: bool = False,
        overwrite: bool = False,
    ) -> DownloadResult:
        """Copy (or move) a local file into the correct HyperSpin media directory."""
        dest = self.media_path(system_name, game_name, media_type)

        # Use the source file's actual extension
        if source_path.suffix.lower() != dest.suffix.lower():
            dest = dest.with_suffix(source_path.suffix.lower())

        if _taken(dest) and not overwrite:
            return DownloadResult(game_name=game_name, media_type=media_type,
                                  success=True, path=dest, skipped=True,
                                  error="File already exists (use --overwrite to replace)")

        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if move:
                shutil.move(str(source_path), dest)
            else:
                shutil.copy2(source_path, dest)
            _forget_standin(dest)
            return DownloadResult(game_name=game_name, media_type=media_type,
                                  success=True, path=dest,
                                  warning=_maybe_fix_video_flags(dest, getattr(self.config, "ffmpeg_path", ""))[1])
        except (OSError, shutil.Error) as e:
            return DownloadResult(game_name=game_name, media_type=media_type,
                                  success=False, error=str(e))
