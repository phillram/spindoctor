"""Videos HyperSpin shows black: the H.264 ``constraint_set5`` flag; videos
whose picture it can't play: MP4s that aren't H.264; and videos it plays
silent: MP4s whose sound isn't AAC.

Found on a cabinet: two PlayStation Vita videos from ScreenScraper played
black with their sound in HyperSpin 1.5; the same files with only that flag
cleared (``h264_metadata=zero_new_constraint_set_flags=1``, streams copied)
played.  And 272 wheel videos with MP3 sound in their MP4 played silent in
HyperSpin 1.5.1 on Windows 10, and played with sound once it was converted
to AAC, the picture copied.  And ``check-videos`` called a wheel fine that
had four MPEG-4 Part 2 clips, which its player can't play.  These tests build tiny MP4 / FLV files with
the flag set or clear and with each kind of sound, and run the real ffmpeg
where it is installed.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Optional

import pytest
from click.testing import CliRunner

from spindoctor import health, media_scan, videoflags
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.health import Status, check_black_videos, check_silent_videos, check_video_formats
from spindoctor.media import MediaDownloader, _maybe_fix_video_flags
from spindoctor.media_scan import LocalMediaFile, MediaScanReport, ScanMatch, import_media
from spindoctor.videoflags import SET4, SET5, compat_byte, other_picture, plays_silent, shows_black, sound_codec

MAIN = 0x40   # constraint_set1, as a Main-profile encoder sets it


# ─── tiny files ───────────────────────────────────────────────────────────────

def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _record(compat: int, profile: int = 77, level: int = 41) -> bytes:
    """An AVCDecoderConfigurationRecord with one SPS and one PPS; the SPS's
    constraint byte matches the record's, as an encoder writes it."""
    sps = bytes([0x67, profile, compat, level, 0xAC, 0x2B, 0x40])
    pps = bytes([0x68, 0xEE, 0x3C, 0x80])
    return (bytes([1, profile, compat, level, 0xFF, 0xE1]) + struct.pack(">H", len(sps)) + sps
            + bytes([1]) + struct.pack(">H", len(pps)) + pps)


def _video_entry(compat: int, kind: bytes = b"avc1") -> bytes:
    fields = (bytes(6) + struct.pack(">H", 1) + bytes(16) + struct.pack(">HH", 854, 480)
              + struct.pack(">II", 0x480000, 0x480000) + bytes(4) + struct.pack(">H", 1) + bytes(32)
              + struct.pack(">Hh", 24, -1))
    assert len(fields) == 78
    config = _box(b"hvcC", bytes(23)) if kind == b"hvc1" else _box(b"avcC", _record(compat))
    return _box(kind, fields + config + _box(b"pasp", struct.pack(">II", 1, 1)))


def _trak(entry: bytes, handler: bytes) -> bytes:
    stsd = _box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    stbl = _box(b"stbl", stsd + _box(b"stts", bytes(8)))
    minf = _box(b"minf", _box(b"vmhd", bytes(12)) + stbl)
    mdia = _box(b"mdia", _box(b"mdhd", bytes(24)) + _box(b"hdlr", bytes(8) + handler + bytes(13)) + minf)
    return _box(b"trak", _box(b"tkhd", bytes(84)) + mdia)


def _desc(tag: int, payload: bytes, *, long: bool = False) -> bytes:
    """An MPEG-4 descriptor; *long* writes its size in four bytes, as
    ffmpeg does."""
    size = bytes([0x80, 0x80, 0x80, len(payload)]) if long else bytes([len(payload)])
    return bytes([tag]) + size + payload


def esds(oti: int = 0x40, config: bytes = b"\x12\x10", *, long: bool = False, es_flags: int = 0) -> bytes:
    """An ``esds``: ES descriptor > decoder config (objectTypeIndication
    *oti*) > decoder specific info (*config*: AAC LC, 44.1 kHz, stereo)."""
    dsi = _desc(0x05, config, long=long)
    dcd = _desc(0x04, bytes([oti, 0x15]) + bytes(3) + struct.pack(">II", 128000, 128000) + dsi, long=long)
    extra = (bytes(2) if es_flags & 0x80 else b"") + (b"\x03abc" if es_flags & 0x40 else b"") \
        + (bytes(2) if es_flags & 0x20 else b"")
    es = _desc(0x03, struct.pack(">H", 1) + bytes([es_flags]) + extra + dcd + _desc(0x06, b"\x02", long=long),
               long=long)
    return _box(b"esds", bytes(4) + es)


def sound(kind: bytes = b"mp4a", config: bytes = b"", *, version: int = 0, wave: bool = False) -> bytes:
    """A sound sample entry: *config* is its ``esds`` (for ``mp4a``),
    inside a QuickTime ``wave`` box when *wave*; QuickTime's version 1 and
    2 entries carry 16 and 36 more bytes of fields."""
    fields = (bytes(8) + struct.pack(">H", version) + bytes(6) + struct.pack(">HHHH", 2, 16, 0, 0)
              + struct.pack(">I", 44100 << 16) + bytes({1: 16, 2: 36}.get(version, 0)))
    if wave:
        config = _box(b"wave", _box(b"frma", b"mp4a") + config + bytes(8))
    return _box(kind, fields + config)


AAC = sound(config=esds())
MP3 = sound(config=esds(0x6B))


def mp4(compat: int = SET5, *, kind: bytes = b"avc1", audio_first: bool = True, moov_last: bool = False,
        audio: Optional[bytes] = AAC, more_audio: Optional[bytes] = None) -> bytes:
    """An MP4 whose video track's ``avcC`` has *compat*; a sound track
    (*audio*, an entry; None for none) first (as some muxers write it) or
    after the video, a second one (*more_audio*) last, and the ``moov`` box
    first or last."""
    sound_trak = _trak(audio, b"soun") if audio is not None else b""
    moov = _box(b"moov", _box(b"mvhd", bytes(100)) + (sound_trak if audio_first else b"")
                + _trak(_video_entry(compat, kind), b"vide") + (b"" if audio_first else sound_trak)
                + (_trak(more_audio, b"soun") if more_audio is not None else b""))
    mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + 64) + bytes(64)     # a 64-bit size
    ftyp = _box(b"ftyp", b"isom" + bytes(4) + b"isomavc1")
    return ftyp + (mdat + moov if moov_last else moov + mdat)


def _flv_tag(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + len(body).to_bytes(3, "big") + bytes(7) + body + struct.pack(">I", 11 + len(body))


def flv(compat: int = SET5, *, codec: int = 7) -> bytes:
    """An FLV: onMetaData, an AAC header, then the first video tag, an AVC
    sequence header (*codec* 7) or another codec's frame."""
    head = b"FLV" + bytes([1, 0x05]) + struct.pack(">I", 9) + struct.pack(">I", 0)
    script = _flv_tag(18, b"\x02\x00\x0aonMetaData" + bytes(12))
    audio = _flv_tag(8, bytes([0xAF, 0, 0x12, 0x10]))
    if codec == 7:
        video = _flv_tag(9, bytes([0x17, 0, 0, 0, 0]) + _record(compat))
    else:
        video = _flv_tag(9, bytes([0x10 | codec]) + bytes(12))
    return head + script + audio + video


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ─── reading ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("compat, black", [
    (SET5, True),               # the cabinet's black ScreenScraper videos: 0x04
    (MAIN | SET5, True),
    (MAIN | SET4 | SET5, True),
    (MAIN, False),              # x264's Main profile
    (SET4, False),              # set4 alone plays in HyperSpin
    (0, False),
])
def test_reads_the_flag_from_an_mp4(tmp_path, compat, black):
    path = _write(tmp_path / "Game.mp4", mp4(compat))
    assert compat_byte(path) == compat
    assert shows_black(path) is black


@pytest.mark.parametrize("kwargs", [
    {"moov_last": True},              # after a 64-bit mdat: found with seeks
    {"audio_first": False},
    {"kind": b"avc3"},
])
def test_reads_any_mp4_layout(tmp_path, kwargs):
    assert shows_black(_write(tmp_path / "Game.mp4", mp4(SET5, **kwargs)))


@pytest.mark.parametrize("name", ["Game.m4v", "Game.mov", "GAME.MP4"])
def test_reads_the_other_mp4_names(tmp_path, name):
    assert shows_black(_write(tmp_path / name, mp4(SET5)))


@pytest.mark.parametrize("compat, black", [(SET5, True), (MAIN, False), (MAIN | SET4, False)])
def test_reads_the_flag_from_an_flv(tmp_path, compat, black):
    path = _write(tmp_path / "Game.flv", flv(compat))
    assert compat_byte(path) == compat
    assert shows_black(path) is black


@pytest.mark.parametrize("name, data", [
    ("hevc.mp4", mp4(SET5, kind=b"hvc1")),
    ("vp6.flv", flv(SET5, codec=4)),
    ("text.mp4", b"NOMEDIA"),                 # a scraper's placeholder
    ("empty.mp4", b""),
    ("cut.mp4", mp4(SET5)[:60]),
    ("cut.flv", flv(SET5)[:40]),
    ("not-flv.flv", mp4(SET5)),
    ("other.avi", mp4(SET5)),                 # HyperSpin's videos are MP4 and FLV
])
def test_no_answer_for_other_files(tmp_path, name, data):
    path = _write(tmp_path / name, data)
    assert compat_byte(path) is None
    assert not shows_black(path)


def test_no_answer_for_a_missing_file(tmp_path):
    assert compat_byte(tmp_path / "gone.mp4") is None


# ─── reading the sound ────────────────────────────────────────────────────────

@pytest.mark.parametrize("entry, codec", [
    (AAC, "AAC"),                                           # mp4a.40.2, AAC LC
    (sound(config=esds(0x40, b"\x2b\x92\x08\x00")), "AAC"),  # HE-AAC (object type 5)
    (sound(config=esds(0x67)), "AAC"),                       # MPEG-2 AAC LC
    (MP3, "MP3"),                                           # mp4a.6B: the cabinet's 272 silent videos
    (sound(config=esds(0x69)), "MP3"),                       # MPEG-2 audio
    (sound(config=esds(0x40, b"\xf8\x40")), "MP3"),           # mp4a.40.34: MP3 as MPEG-4 audio
    (sound(config=esds(0x40, b"\xf8\x20")), "MP2"),           # mp4a.40.33
    (sound(config=esds(0xA5)), "AC-3"),
    (sound(config=esds(0xE1)), "MPEG-4 audio 0xE1"),
    (sound(b".mp3"), "MP3"),                                 # MP3 in a MOV
    (sound(b"ac-3"), "AC-3"),
    (sound(b"ec-3"), "E-AC-3"),
    (sound(b"Opus"), "Opus"),
    (sound(b"fLaC"), "FLAC"),
    (sound(b"alac"), "ALAC"),
    (sound(b"sowt"), "PCM"),
    (sound(b"twos"), "PCM"),
    (sound(b"QDM2"), "QDM2"),                                # any other codec, by its name
], ids=["aac", "he-aac", "mpeg2-aac", "mp3", "mpeg2-audio", "mp4a.40.34", "mp4a.40.33", "ac-3-esds",
        "other-esds", ".mp3", "ac-3", "ec-3", "opus", "flac", "alac", "sowt", "twos", "qdm2"])
def test_reads_the_sound_codec(tmp_path, entry, codec):
    path = _write(tmp_path / "Game.mp4", mp4(MAIN, audio=entry))
    assert sound_codec(path) == codec
    assert plays_silent(path) == (None if codec == "AAC" else codec)


@pytest.mark.parametrize("entry", [
    sound(config=esds(0x6B, long=True)),                     # four-byte descriptor sizes, as ffmpeg writes
    sound(config=esds(0x6B, es_flags=0xE0)),                 # an ES descriptor with every optional field
    sound(config=esds(0x6B), version=1),                     # QuickTime's longer entries
    sound(config=esds(0x6B), version=2),
    sound(config=esds(0x6B, long=True), version=1, wave=True),   # the esds in a wave box
], ids=["long-sizes", "es-flags", "quicktime-v1", "quicktime-v2", "wave-box"])
def test_reads_any_sound_entry_layout(tmp_path, entry):
    assert plays_silent(_write(tmp_path / "Game.mov", mp4(MAIN, audio=entry))) == "MP3"


@pytest.mark.parametrize("kwargs", [{"moov_last": True}, {"audio_first": False}])
def test_reads_the_sound_in_any_mp4_layout(tmp_path, kwargs):
    assert plays_silent(_write(tmp_path / "Game.m4v", mp4(MAIN, audio=MP3, **kwargs))) == "MP3"


def test_the_first_sound_track_counts(tmp_path):
    # Like the cabinet's pinball videos: AAC first, AC-3 second.
    aac_first = _write(tmp_path / "a.mp4", mp4(MAIN, audio=AAC, more_audio=sound(b"ac-3")))
    ac3_first = _write(tmp_path / "b.mp4", mp4(MAIN, audio=sound(b"ac-3"), more_audio=AAC))
    assert sound_codec(aac_first) == "AAC" and plays_silent(aac_first) is None
    assert plays_silent(ac3_first) == "AC-3"


@pytest.mark.parametrize("name, data", [
    ("no-sound.mp4", mp4(MAIN, audio=None)),                 # no sound track: nothing to convert
    ("unreadable.mp4", mp4(MAIN, audio=sound(config=_box(b"esds", bytes(20))))),
    ("no-esds.mp4", mp4(MAIN, audio=sound())),
    ("Game.flv", flv(MAIN)),                                 # FLVs aren't checked
    ("other.avi", mp4(MAIN, audio=MP3)),
    ("text.mp4", b"NOMEDIA"),
    ("cut.mp4", mp4(MAIN, audio=MP3)[:60]),
], ids=lambda value: value if isinstance(value, str) else "file")
def test_no_sound_answer_for_other_files(tmp_path, name, data):
    path = _write(tmp_path / name, data)
    assert sound_codec(path) is None
    assert plays_silent(path) is None


# ─── reading the picture ──────────────────────────────────────────────────────

@pytest.mark.parametrize("kind, codec", [
    (b"avc1", None),
    (b"avc3", None),
    (b"mp4v", "MPEG-4 Part 2"),              # the cabinet's four Apple IIGS clips
    (b"hvc1", "HEVC (H.265)"),
    (b"av01", "AV1"),
    (b"vp09", "VP9"),
    (b"XVID", "XVID"),                       # any other codec, by its name
    (bytes([1, 2, 3, 4]), None),             # one that can't be told isn't judged
])
def test_reads_the_picture_codec(tmp_path, kind, codec):
    assert other_picture(_write(tmp_path / "Game.mp4", mp4(MAIN, kind=kind))) == codec


@pytest.mark.parametrize("name, data", [
    ("GAME.M4V", mp4(MAIN, kind=b"mp4v", moov_last=True)),
    ("Game.mov", mp4(MAIN, kind=b"mp4v", audio_first=False)),
])
def test_reads_the_picture_codec_in_any_mp4_layout(tmp_path, name, data):
    assert other_picture(_write(tmp_path / name, data)) == "MPEG-4 Part 2"


@pytest.mark.parametrize("name, data", [
    ("vp6.flv", flv(MAIN, codec=4)),         # an FLV plays, whatever its picture
    ("other.avi", mp4(MAIN, kind=b"mp4v")),
    ("text.mp4", b"NOMEDIA"),
    ("empty.mp4", b""),
    ("cut.mp4", mp4(MAIN, kind=b"mp4v")[:60]),
])
def test_no_picture_answer_for_other_files(tmp_path, name, data):
    assert other_picture(_write(tmp_path / name, data)) is None


def test_no_picture_answer_for_a_missing_file(tmp_path):
    assert other_picture(tmp_path / "gone.mp4") is None


# ─── clearing (ffmpeg faked) ──────────────────────────────────────────────────

class _Done:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _probe_json(seconds: float = 30.0, frames: str = "750", audio: tuple = ("aac",), data: bool = False) -> bytes:
    """ffprobe's answer: an H.264 stream, a sound stream of each codec in
    *audio*, and a timecode (data) track when *data*."""
    streams = [{"codec_type": "video", "codec_name": "h264", "width": 854, "height": 480, "nb_frames": frames}]
    streams += [{"codec_type": "audio", "codec_name": codec, "nb_frames": "1292"} for codec in audio]
    if data:
        streams.append({"codec_type": "data", "nb_frames": "1"})
    return json.dumps({"streams": streams, "format": {"duration": str(seconds)}}).encode()


def _fake_tools(monkeypatch, *, rc: int = 0, out_compat: int = MAIN, stderr: bytes = b"",
                copy_probe: bytes = b"", out_audio: bytes = AAC, probe: bytes = b"") -> list:
    """ffmpeg writes a copy with *out_compat* and *out_audio* (unless *rc*);
    ffprobe says *probe* (or AAC sound) of both files, or *copy_probe* of
    the copy."""
    calls: list = []

    def run(cmd, capture_output=True, timeout=None, creationflags=0):  # noqa: ARG001
        calls.append(cmd)
        if cmd[0] == "ffmpeg":
            if rc == 0:
                src = Path(cmd[cmd.index("-i") + 1])
                data = flv(out_compat) if src.suffix.lower() == ".flv" else mp4(out_compat, audio=out_audio)
                Path(cmd[-1]).write_bytes(data)
            return _Done(rc, stderr=stderr)
        copy = len([c for c in calls if c[0] == "ffprobe"]) % 2 == 0    # the original first, then the copy
        return _Done(0, stdout=copy_probe if copy and copy_probe else probe or _probe_json())

    monkeypatch.setattr(videoflags.subprocess, "run", run)
    return calls


def test_clear_flags_replaces_the_video(tmp_path, monkeypatch):
    path = _write(tmp_path / "Adventures of Mana (USA).mp4", mp4(SET5))
    calls = _fake_tools(monkeypatch)
    assert videoflags.clear_flags(path, "ffmpeg", "ffprobe") is None
    assert compat_byte(path) == MAIN
    assert list(tmp_path.iterdir()) == [path]          # no temp file left
    ffmpeg = calls[0]
    assert ffmpeg[ffmpeg.index("-bsf:v") + 1] == "h264_metadata=zero_new_constraint_set_flags=1"
    assert ffmpeg[ffmpeg.index("-c") + 1] == "copy"     # nothing re-encoded
    assert ffmpeg[ffmpeg.index("-map") + 1] == "0"      # every stream kept


def test_clear_flags_writes_elsewhere_and_leaves_the_video(tmp_path, monkeypatch):
    path = _write(tmp_path / "Game.flv", flv(SET5))
    out = tmp_path / "fixed" / "1.flv"
    out.parent.mkdir()
    _fake_tools(monkeypatch)
    assert videoflags.clear_flags(path, "ffmpeg", "ffprobe", out=out) is None
    assert path.read_bytes() == flv(SET5)
    assert compat_byte(out) == MAIN


@pytest.mark.parametrize("fake, reason", [
    ({"rc": 1, "stderr": b"[AVBSFContext] Option not found\nError initializing bitstream filter"},
     "ffmpeg failed: Error initializing bitstream filter"),
    ({"out_compat": SET5}, "the flag was still set after ffmpeg"),
    ({"out_compat": SET4}, "the flag was still set after ffmpeg"),
    ({"copy_probe": _probe_json(frames="700")}, "the copy didn't have the same streams and length"),
    ({"copy_probe": _probe_json(seconds=12.0)}, "the copy didn't have the same streams and length"),
    ({"copy_probe": b"not json"}, "ffprobe couldn't read the video"),
])
def test_clear_flags_never_replaces_on_failure(tmp_path, monkeypatch, fake, reason):
    original = mp4(SET5)
    path = _write(tmp_path / "Game.mp4", original)
    _fake_tools(monkeypatch, **fake)
    assert videoflags.clear_flags(path, "ffmpeg", "ffprobe") == reason
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_clear_flags_says_when_ffmpeg_cant_start(tmp_path, monkeypatch):
    path = _write(tmp_path / "Game.mp4", mp4(SET5))

    def run(*_a, **_k):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(videoflags.subprocess, "run", run)
    assert videoflags.clear_flags(path, "ffmpeg", "ffprobe").startswith("couldn't run ffmpeg")


def test_clear_flags_leaves_out_data_tracks(tmp_path, monkeypatch):
    # ffmpeg can't copy a timecode track into an MP4 ("Could not find tag for
    # codec none"); left out, it writes it again from the video's tag.
    path = _write(tmp_path / "Game.mp4", mp4(SET5))
    calls = _fake_tools(monkeypatch, probe=_probe_json(data=True), copy_probe=_probe_json())
    assert videoflags.clear_flags(path, "ffmpeg", "ffprobe") is None
    ffmpeg = calls[0]
    assert ffmpeg[ffmpeg.index("-map") + 3] == "-0:d"


# ─── converting the sound (ffmpeg faked) ──────────────────────────────────────

MP3_PROBE = _probe_json(audio=("mp3",))


def test_convert_sound_replaces_the_video(tmp_path, monkeypatch):
    path = _write(tmp_path / "Castlevania (USA).mp4", mp4(MAIN, audio=MP3))
    calls = _fake_tools(monkeypatch, probe=MP3_PROBE, copy_probe=_probe_json(seconds=30.02))
    assert videoflags.convert_sound(path, "ffmpeg", "ffprobe") is None
    assert sound_codec(path) == "AAC" and compat_byte(path) == MAIN
    assert list(tmp_path.iterdir()) == [path]
    ffmpeg = calls[0]
    assert ffmpeg[ffmpeg.index("-c") + 1] == "copy"           # the picture copied
    assert ffmpeg[ffmpeg.index("-c:a") + 1] == "aac" and ffmpeg[ffmpeg.index("-b:a") + 1] == "128k"
    assert ffmpeg[ffmpeg.index("-map") + 1] == "0" and "-0:d" in ffmpeg
    assert "-bsf:v" not in ffmpeg and "+faststart" in ffmpeg


def test_convert_sound_can_clear_the_flag_too(tmp_path, monkeypatch):
    path = _write(tmp_path / "Game.mp4", mp4(SET5, audio=MP3))
    out = tmp_path / "fixed.mp4"
    calls = _fake_tools(monkeypatch, probe=MP3_PROBE, copy_probe=_probe_json())
    assert videoflags.convert_sound(path, "ffmpeg", "ffprobe", out=out, clear=True) is None
    assert path.read_bytes() == mp4(SET5, audio=MP3)
    assert compat_byte(out) == MAIN and sound_codec(out) == "AAC"
    assert calls[0][calls[0].index("-bsf:v") + 1] == videoflags.CLEAR_FLAGS


@pytest.mark.parametrize("fake, reason", [
    ({"rc": 1, "stderr": b"Unknown encoder 'aac'"}, "ffmpeg failed: Unknown encoder 'aac'"),
    ({"out_audio": MP3}, "the sound wasn't AAC after ffmpeg"),
    ({"copy_probe": _probe_json(audio=("mp3",))}, "the copy didn't have the same streams and length"),
    ({"copy_probe": _probe_json(frames="700")}, "the copy didn't have the same streams and length"),
    ({"copy_probe": _probe_json(audio=())}, "the copy didn't have the same streams and length"),
    ({"copy_probe": _probe_json(audio=("aac", "aac"))}, "the copy didn't have the same streams and length"),
    ({"copy_probe": _probe_json(seconds=29.5)}, "the copy didn't have the same streams and length"),
    ({"copy_probe": b"not json"}, "ffprobe couldn't read the video"),
])
def test_convert_sound_never_replaces_on_failure(tmp_path, monkeypatch, fake, reason):
    original = mp4(MAIN, audio=MP3)
    path = _write(tmp_path / "Game.mp4", original)
    _fake_tools(monkeypatch, probe=MP3_PROBE, **fake)
    assert videoflags.convert_sound(path, "ffmpeg", "ffprobe") == reason
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


# ─── videos coming in ─────────────────────────────────────────────────────────

def _no_ffmpeg_lookup(*_a):
    raise AssertionError("a video without the flag must not need ffmpeg")


def test_a_video_without_the_flag_needs_no_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", _no_ffmpeg_lookup)
    path = _write(tmp_path / "Game.mp4", mp4(MAIN | SET4))
    assert _maybe_fix_video_flags(path) == (False, "")
    assert _maybe_fix_video_flags(_write(tmp_path / "Game.png", b"\x89PNG")) == (False, "")


def test_a_black_video_is_cleared_on_the_way_in(tmp_path, monkeypatch):
    path = _write(tmp_path / "Game.mp4", mp4(SET5))
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    _fake_tools(monkeypatch)
    assert _maybe_fix_video_flags(path) == (True, "")
    assert not shows_black(path)


def test_a_black_video_without_ffmpeg_is_kept_with_a_warning(tmp_path, monkeypatch):
    original = mp4(SET5)
    path = _write(tmp_path / "Angry Birds Trilogy (USA).mp4", original)
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: (None, None))
    cleared, warning = _maybe_fix_video_flags(path)
    assert not cleared and path.read_bytes() == original
    assert "Angry Birds Trilogy (USA).mp4 will play black in HyperSpin" in warning
    assert "ffmpeg not found" in warning and "check-videos --all --apply" in warning


def test_a_failed_clear_is_kept_with_a_warning(tmp_path, monkeypatch):
    original = mp4(SET5)
    path = _write(tmp_path / "Game.mp4", original)
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    _fake_tools(monkeypatch, rc=1, stderr=b"Unknown bitstream filter h264_metadata")
    cleared, warning = _maybe_fix_video_flags(path)
    assert not cleared and path.read_bytes() == original
    assert "ffmpeg failed: Unknown bitstream filter h264_metadata" in warning


class _Resp:
    status_code = 200
    headers: dict = {}

    def __init__(self, payload: bytes):
        self._payload = payload

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=8192):  # noqa: ARG002
        yield self._payload

    def close(self):
        return None


def _downloader(tmp_path: Path, monkeypatch, payload: bytes) -> MediaDownloader:
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path)
    dl = MediaDownloader(cfg)
    monkeypatch.setattr(dl._session, "get", lambda *_a, **_k: _Resp(payload))
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)
    return dl


def test_fetch_media_clears_a_downloaded_video(tmp_path, monkeypatch):
    dl = _downloader(tmp_path, monkeypatch, mp4(SET5))
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    _fake_tools(monkeypatch)
    r = dl.download("Adventures of Mana (USA)", "Sony PlayStation Vita", "video", "https://ss/v.mp4")
    assert r.success and not r.warning
    assert compat_byte(r.path) == MAIN


def test_fetch_media_warns_when_it_cant_clear(tmp_path, monkeypatch):
    dl = _downloader(tmp_path, monkeypatch, mp4(SET5))
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: (None, None))
    r = dl.download("Adventures of Mana (USA)", "Sony PlayStation Vita", "video", "https://ss/v.mp4")
    assert r.success and shows_black(r.path)
    assert "will play black in HyperSpin" in r.warning


def test_fetch_media_hls_clears_the_video(tmp_path, monkeypatch):
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path)
    dl = MediaDownloader(cfg)
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr("spindoctor.media._pick_hls_variant", lambda url, *a, **k: (url, None))
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 80.0)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)
    cleared: list = []

    def fake_clear(path, ffmpeg, ffprobe, out=None):  # noqa: ARG001
        cleared.append(path)
        return None

    def fake_hls(cmd, capture_output, timeout):  # noqa: ARG001
        with open(cmd[-1], "wb") as fh:
            fh.write(mp4(SET5))
            fh.truncate(50_000_000)
        return _Done(0)

    monkeypatch.setattr(videoflags, "clear_flags", fake_clear)
    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_hls)
    dest = dl.media_path("PC Games", "Hades", "video")
    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")
    assert r.success and cleared == [dest]


def test_media_add_clears_the_copy_and_leaves_the_source(tmp_path, monkeypatch):
    src = _write(tmp_path / "in" / "clip.mp4", mp4(SET5))
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path / "HyperSpin")
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    _fake_tools(monkeypatch)
    r = MediaDownloader(cfg).add_local_file(src, "Game", "Commodore 64", "video")
    assert r.success and not r.warning
    assert compat_byte(r.path) == MAIN and shows_black(src)


def _report(src: Path, target: Path) -> MediaScanReport:
    report = MediaScanReport(source_dir=src.parent)
    report.matched.append(ScanMatch(local=LocalMediaFile(src, "video"), system="Commodore 64",
                                    game_name=target.stem, score=1.0, target_path=target, bucket="matched"))
    return report


@pytest.fixture
def manifests(monkeypatch, tmp_path):
    folder = tmp_path / "media_imports"
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", folder)
    return folder


@pytest.mark.parametrize("action", ["copy", "move"])
def test_media_scan_import_clears_videos(tmp_path, monkeypatch, manifests, action):
    src = _write(tmp_path / "Skraper" / "Speed Ball (USA).mp4", mp4(SET5))
    target = tmp_path / "HyperSpin" / "Media" / "Commodore 64" / "Video" / "Speed Ball (USA).mp4"
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    _fake_tools(monkeypatch)
    cfg = Config(hyperspin_dir=str(tmp_path / "HyperSpin"))
    result = import_media(_report(src, target), cfg, action=action)
    assert result.imported == [(src, target)]
    assert result.videos_cleared == [target] and not result.video_warnings
    assert compat_byte(target) == MAIN
    if action == "copy":
        assert shows_black(src)         # the user's own file isn't changed


def test_media_scan_import_warns_without_ffmpeg(tmp_path, monkeypatch, manifests):
    src = _write(tmp_path / "Skraper" / "Speed Ball (USA).mp4", mp4(SET5))
    target = tmp_path / "HyperSpin" / "Media" / "Commodore 64" / "Video" / "Speed Ball (USA).mp4"
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: (None, None))
    result = import_media(_report(src, target), Config(), action="copy")
    assert result.imported and not result.videos_cleared
    assert len(result.video_warnings) == 1 and "ffmpeg not found" in result.video_warnings[0]


def test_media_scan_link_is_never_changed(tmp_path, monkeypatch, manifests):
    src = _write(tmp_path / "Skraper" / "Speed Ball (USA).mp4", mp4(SET5))
    target = tmp_path / "HyperSpin" / "Media" / "Commodore 64" / "Video" / "Speed Ball (USA).mp4"
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    _fake_tools(monkeypatch)
    result = import_media(_report(src, target), Config(), action="link")
    assert result.imported
    assert shows_black(src)
    if target.is_symlink():
        assert not result.videos_cleared
        assert "link to your own file" in result.video_warnings[0]
    else:   # no symlinks here: the import copied it
        assert result.videos_cleared == [target]


def test_media_scan_import_of_clean_videos_needs_no_ffmpeg(tmp_path, monkeypatch, manifests):
    src = _write(tmp_path / "Skraper" / "Game.mp4", mp4(MAIN))
    target = tmp_path / "HyperSpin" / "Media" / "Commodore 64" / "Video" / "Game.mp4"
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", _no_ffmpeg_lookup)
    result = import_media(_report(src, target), Config(), action="copy")
    assert result.imported and not result.videos_cleared and not result.video_warnings


# ─── HyperSpin's media: finding, fixing, undoing ──────────────────────────────

def _cabinet(tmp_path: Path) -> Path:
    media = tmp_path / "HyperSpin" / "Media"
    _write(media / "Sony PlayStation Vita" / "Video" / "Adventures of Mana (USA).mp4", mp4(SET5))
    _write(media / "Sony PlayStation Vita" / "Video" / "Angry Birds Trilogy (USA).mp4", mp4(SET5, moov_last=True))
    _write(media / "Sony PlayStation Vita" / "Video" / "Gravity Rush (USA).mp4", mp4(MAIN))
    _write(media / "Run N Gun" / "Video" / "Broforce.mp4", mp4(MAIN | SET4))
    _write(media / "Commodore 64" / "Video" / "Speed Ball (USA).flv", flv(SET5))
    _write(media / "Commodore 64" / "Video" / "CORE (Europe).mp4", b"NOMEDIA")
    _write(media / "Commodore 64" / "Video" / "old" / "Tamer (Poland) (Unl).mp4", mp4(SET5))  # HyperSpin doesn't look there
    _write(media / "Main Menu" / "Video" / "Sony PlayStation Vita.mp4", mp4(SET5))
    (media / "Commodore 64" / "Images").mkdir(parents=True)
    return media


def test_find_black_videos_in_every_wheel(tmp_path):
    media = _cabinet(tmp_path)
    scan = videoflags.find_videos(videoflags.video_folders(media))
    assert scan.wheels == 4 and scan.read == 7
    assert [(v.system, v.path.name) for v in scan.black] == [
        ("Commodore 64", "Speed Ball (USA).flv"),
        ("Main Menu", "Sony PlayStation Vita.mp4"),
        ("Sony PlayStation Vita", "Adventures of Mana (USA).mp4"),
        ("Sony PlayStation Vita", "Angry Birds Trilogy (USA).mp4"),
    ]


def test_find_black_videos_in_one_wheel(tmp_path):
    media = _cabinet(tmp_path)
    assert videoflags.video_folders(media, ["Nope"]) == []
    scan = videoflags.find_videos(videoflags.video_folders(media, ["Commodore 64"]))
    assert scan.wheels == 1 and [v.path.name for v in scan.black] == ["Speed Ball (USA).flv"]


def _clean_copy(path, ffmpeg, ffprobe, out=None):  # noqa: ARG001
    """clear_flags as ffmpeg would do it: the same file, flag cleared."""
    (out or path).write_bytes(flv(MAIN) if path.suffix.lower() == ".flv" else mp4(MAIN))
    return None


@pytest.fixture
def cabinet(tmp_path, monkeypatch, config_home, manifests):
    media = _cabinet(tmp_path)
    save_config(Config(hyperspin_dir=str(media.parent)))
    return media


def _run(*args):
    return CliRunner().invoke(cli, ["check-videos", *args])


def test_check_videos_lists_without_changing(cabinet):
    before = {p: p.read_bytes() for p in cabinet.rglob("*.*")}
    result = _run("--all")
    assert result.exit_code == 0, result.output
    assert "7 video(s) read in 4 wheel(s): 4 HyperSpin shows black" in result.output
    assert "Sony PlayStation Vita > Adventures of Mana (USA).mp4" in result.output
    assert "[DRY RUN]" in result.output
    assert {p: p.read_bytes() for p in cabinet.rglob("*.*")} == before


def test_check_videos_needs_a_wheel(cabinet):
    result = _run()
    assert result.exit_code == 1 and "--system NAME or --all" in result.output


def test_check_videos_says_when_none_are_black(cabinet):
    result = _run("-s", "Run N Gun")
    assert result.exit_code == 0, result.output
    assert "1 video(s) read in 1 wheel(s): none that HyperSpin shows black." in result.output


def test_check_videos_apply_needs_ffmpeg(cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: (None, None))
    result = _run("-s", "Sony PlayStation Vita", "--apply")
    assert result.exit_code == 1 and "ffmpeg not found" in result.output
    assert shows_black(cabinet / "Sony PlayStation Vita" / "Video" / "Adventures of Mana (USA).mp4")


def test_check_videos_fixes_and_undo_puts_the_originals_back(cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(videoflags, "clear_flags", _clean_copy)
    vita = cabinet / "Sony PlayStation Vita" / "Video"
    originals = {p: p.read_bytes() for p in vita.iterdir()}
    others = {p: p.read_bytes() for p in cabinet.rglob("*.*") if p.parent != vita}

    result = _run("-s", "Sony PlayStation Vita", "--apply")
    assert result.exit_code == 0, result.output
    assert "Fixed 2 video(s)" in result.output and "check-videos --undo --apply" in result.output
    assert not any(shows_black(p) for p in vita.iterdir())
    assert (vita / "Gravity Rush (USA).mp4").read_bytes() == originals[vita / "Gravity Rush (USA).mp4"]
    assert {p: p.read_bytes() for p in cabinet.rglob("*.*") if p.parent != vita} == others

    preview = _run("--undo")
    assert preview.exit_code == 0, preview.output
    assert "of 2 videos" in preview.output and "Sony PlayStation Vita > Angry Birds Trilogy (USA).mp4" in preview.output
    assert not any(shows_black(p) for p in vita.iterdir())

    undone = _run("--undo", "--apply")
    assert undone.exit_code == 0, undone.output
    assert "Put back 2 original video(s)" in undone.output
    assert {p: p.read_bytes() for p in vita.iterdir()} == originals
    assert _run("--undo").output.strip() == "No check-videos --apply to undo."


def test_check_videos_reports_a_video_it_couldnt_fix(cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))

    def half(path, ffmpeg, ffprobe, out=None):
        if path.suffix == ".flv":
            return "ffmpeg failed: something"
        return _clean_copy(path, ffmpeg, ffprobe, out)

    monkeypatch.setattr(videoflags, "clear_flags", half)
    result = _run("--all", "--apply")
    assert result.exit_code == 1
    assert "Fixed 3 video(s)" in result.output
    assert "not fixed: Speed Ball (USA).flv: ffmpeg failed: something" in result.output
    assert shows_black(cabinet / "Commodore 64" / "Video" / "Speed Ball (USA).flv")
    assert not shows_black(cabinet / "Main Menu" / "Video" / "Sony PlayStation Vita.mp4")


def _sound_cabinet(tmp_path: Path) -> Path:
    media = tmp_path / "HyperSpin" / "Media"
    nes = media / "Nintendo Entertainment System" / "Video"
    _write(nes / "Castlevania (USA).mp4", mp4(MAIN, audio=MP3))
    _write(nes / "Cabal (USA).mp4", mp4(MAIN, audio=MP3, moov_last=True))
    _write(nes / "Contra (USA).mp4", mp4(MAIN))                                    # AAC: plays
    _write(nes / "Racermate Challenge II (USA) (Unl).mp4", mp4(MAIN, audio=None))  # no sound track
    _write(media / "Pinball" / "Video" / "Table A.mp4", mp4(MAIN, audio=sound(b"ac-3")))
    _write(media / "Pinball" / "Video" / "Table B.mp4", mp4(MAIN, more_audio=sound(b"ac-3")))  # AAC first
    _write(media / "Atari 8-Bit" / "Video" / "Ace of Aces.flv", flv(MAIN))         # FLVs aren't checked
    _write(media / "Main Menu" / "Video" / "Nintendo Entertainment System.mp4", mp4(SET5, audio=MP3))
    return media


def test_find_videos_lists_the_silent_ones(tmp_path):
    media = _sound_cabinet(tmp_path)
    scan = videoflags.find_videos(videoflags.video_folders(media))
    assert scan.wheels == 4 and scan.read == 8
    assert [(v.system, v.path.name, v.codec) for v in scan.silent] == [
        ("Main Menu", "Nintendo Entertainment System.mp4", "MP3"),
        ("Nintendo Entertainment System", "Cabal (USA).mp4", "MP3"),
        ("Nintendo Entertainment System", "Castlevania (USA).mp4", "MP3"),
        ("Pinball", "Table A.mp4", "AC-3"),
    ]
    assert [v.path.name for v in scan.black] == ["Nintendo Entertainment System.mp4"]
    assert list(scan.silent_by_wheel()) == ["Main Menu", "Nintendo Entertainment System", "Pinball"]
    assert not scan.other


@pytest.fixture
def sound_cabinet(tmp_path, monkeypatch, config_home, manifests):
    media = _sound_cabinet(tmp_path)
    save_config(Config(hyperspin_dir=str(media.parent)))
    return media


def test_check_videos_lists_silent_videos_by_wheel(sound_cabinet):
    before = {p: p.read_bytes() for p in sound_cabinet.rglob("*.*")}
    result = _run("--all")
    assert result.exit_code == 0, result.output
    assert "8 video(s) read in 4 wheel(s): 1 HyperSpin shows black" in result.output
    assert ("4 with sound HyperSpin can't play (it plays them silent: their sound isn't AAC), "
            "on 3 wheel(s):\n") in result.output
    assert ("  Nintendo Entertainment System: 2\n    Cabal (USA).mp4 (MP3)\n"
            "    Castlevania (USA).mp4 (MP3)\n  Pinball: 1\n    Table A.mp4 (AC-3)\n") in result.output
    assert "Contra" not in result.output and "Table B" not in result.output
    assert "[DRY RUN]" in result.output
    assert {p: p.read_bytes() for p in sound_cabinet.rglob("*.*")} == before


def test_check_videos_says_when_none_are_silent(sound_cabinet):
    result = _run("-s", "Atari 8-Bit")
    assert result.exit_code == 0, result.output
    assert "1 video(s) read in 1 wheel(s): none that HyperSpin shows black." in result.output
    assert "None with sound HyperSpin can't play." in result.output and "[DRY RUN]" not in result.output


def test_check_videos_sound_fix_needs_ffmpeg(sound_cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: (None, None))
    result = _run("-s", "Pinball", "--apply")
    assert result.exit_code == 1 and "ffmpeg not found" in result.output
    assert plays_silent(sound_cabinet / "Pinball" / "Video" / "Table A.mp4") == "AC-3"


def _aac_copy(path, ffmpeg, ffprobe, out=None, clear=False):  # noqa: ARG001
    """convert_sound as ffmpeg would do it: the same file, AAC sound (and
    the flag cleared when *clear*)."""
    compat = compat_byte(path) & ~((SET4 | SET5) if clear else 0)
    (out or path).write_bytes(mp4(compat, audio=AAC))
    return None


def test_check_videos_converts_the_sound_and_undo_puts_it_back(sound_cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    converted: list = []

    def convert(path, ffmpeg, ffprobe, out=None, clear=False):
        converted.append((path.name, clear))
        return _aac_copy(path, ffmpeg, ffprobe, out, clear)

    def no_second_pass(*_a, **_k):
        raise AssertionError("a black and silent video is fixed in one pass")

    monkeypatch.setattr(videoflags, "convert_sound", convert)
    monkeypatch.setattr(videoflags, "clear_flags", no_second_pass)
    originals = {p: p.read_bytes() for p in sound_cabinet.rglob("*.*")}

    result = _run("--all", "--apply")
    assert result.exit_code == 0, result.output
    assert ("Fixed 4 video(s) (the picture copied, not re-encoded; the sound converted to AAC)."
            in result.output)
    assert sorted(converted) == [("Cabal (USA).mp4", False), ("Castlevania (USA).mp4", False),
                                 ("Nintendo Entertainment System.mp4", True), ("Table A.mp4", False)]
    assert not any(plays_silent(p) or shows_black(p) for p in sound_cabinet.rglob("*.mp4"))
    untouched = [p for p in originals if p.name not in {name for name, _clear in converted}]
    assert len(untouched) == 4 and all(p.read_bytes() == originals[p] for p in untouched)

    undone = _run("--undo", "--apply")
    assert undone.exit_code == 0, undone.output
    assert "Put back 4 original video(s)" in undone.output
    assert {p: p.read_bytes() for p in sound_cabinet.rglob("*.*")} == originals


def test_check_videos_says_how_many_had_their_sound_converted(cabinet, monkeypatch):
    _write(cabinet / "Commodore 64" / "Video" / "Paradroid (Europe).mp4", mp4(MAIN, audio=MP3))
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(videoflags, "clear_flags", _clean_copy)
    monkeypatch.setattr(videoflags, "convert_sound", _aac_copy)
    result = _run("-s", "Commodore 64", "--apply")
    assert result.exit_code == 0, result.output
    assert "1 with sound HyperSpin can't play" in result.output
    assert ("Fixed 2 video(s) (the picture copied, not re-encoded; the sound of 1 converted to AAC)."
            in result.output)
    assert plays_silent(cabinet / "Commodore 64" / "Video" / "Paradroid (Europe).mp4") is None
    assert not shows_black(cabinet / "Commodore 64" / "Video" / "Speed Ball (USA).flv")


def _picture_cabinet(tmp_path: Path) -> Path:
    media = tmp_path / "HyperSpin" / "Media"
    iigs = media / "Apple IIGS" / "Video"
    _write(iigs / "Tetris (USA).mp4", mp4(MAIN, kind=b"mp4v"))
    _write(iigs / "Out of This World (USA) (Disk 1).mp4", mp4(MAIN, kind=b"mp4v", audio=MP3))   # silent too
    _write(iigs / "Zany Golf (USA).mp4", mp4(MAIN))
    _write(iigs / "Arkanoid (USA).flv", flv(MAIN))
    _write(iigs / "Arkanoid (USA).mp4", mp4(MAIN, kind=b"mp4v"))      # the .flv plays
    _write(iigs / "Rastan (USA).mp4", b"NOMEDIA")
    _write(media / "Sony PlayStation Vita" / "Video" / "Gravity Rush (USA).mp4", mp4(SET5))
    _write(media / "Main Menu" / "Video" / "Apple IIGS.mp4", mp4(MAIN, kind=b"hvc1"))
    return media


@pytest.fixture
def picture_cabinet(tmp_path, monkeypatch, config_home, manifests):
    media = _picture_cabinet(tmp_path)
    save_config(Config(hyperspin_dir=str(media.parent)))
    return media


def test_find_videos_lists_the_pictures_hyperspin_cant_play(tmp_path):
    scan = videoflags.find_videos(videoflags.video_folders(_picture_cabinet(tmp_path)))
    assert scan.wheels == 3 and scan.read == 7
    assert [(v.system, v.path.name, v.codec) for v in scan.other] == [
        ("Apple IIGS", "Out of This World (USA) (Disk 1).mp4", "MPEG-4 Part 2"),
        ("Apple IIGS", "Tetris (USA).mp4", "MPEG-4 Part 2"),
        ("Main Menu", "Apple IIGS.mp4", "HEVC (H.265)"),
    ]
    assert list(scan.other_by_wheel()) == ["Apple IIGS", "Main Menu"]
    assert [v.path.name for v in scan.black] == ["Gravity Rush (USA).mp4"]
    assert [v.path.name for v in scan.silent] == ["Out of This World (USA) (Disk 1).mp4"]
    assert [v.path.name for v in scan.unplayed] == ["Arkanoid (USA).mp4"]


def test_an_h264_video_isnt_read_again_for_its_picture(tmp_path, monkeypatch):
    # Nearly all of a big cabinet's videos are H.264: the check costs them nothing.
    folder = tmp_path / "Video"
    _write(folder / "Zany Golf (USA).mp4", mp4(MAIN))
    looked: list = []
    monkeypatch.setattr(videoflags, "mp4_codecs", lambda fh, end: looked.append(fh.name))
    assert videoflags.find_videos([("Apple IIGS", folder)]).read == 1
    assert not looked


def test_check_videos_lists_the_pictures_hyperspin_cant_play(picture_cabinet):
    before = {p: p.read_bytes() for p in picture_cabinet.rglob("*.*")}
    result = _run("--all")
    assert result.exit_code == 0, result.output
    assert ("3 with a picture HyperSpin can't play (it isn't H.264), on 2 wheel(s):\n"
            "  Apple IIGS: 2\n    Out of This World (USA) (Disk 1).mp4 (MPEG-4 Part 2)\n"
            "    Tetris (USA).mp4 (MPEG-4 Part 2)\n"
            "  Main Menu: 1\n    Apple IIGS.mp4 (HEVC (H.265))\n") in result.output
    assert "Zany Golf" not in result.output and "[DRY RUN]" in result.output
    assert {p: p.read_bytes() for p in picture_cabinet.rglob("*.*")} == before


def test_check_videos_says_when_every_picture_plays(cabinet):
    result = _run("-s", "Run N Gun")
    assert result.exit_code == 0, result.output
    assert "None with a picture HyperSpin can't play." in result.output and "[DRY RUN]" not in result.output


def test_check_videos_picture_fix_needs_ffmpeg(picture_cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: (None, None))
    result = _run("-s", "Main Menu", "--apply")
    assert result.exit_code == 1 and "ffmpeg not found" in result.output
    assert other_picture(picture_cabinet / "Main Menu" / "Video" / "Apple IIGS.mp4") == "HEVC (H.265)"


def _h264_copy(path, ffmpeg, ffprobe, out, *, sound=False):  # noqa: ARG001
    """convert_picture as ffmpeg would do it: H.264, its sound converted
    when *sound*."""
    out.write_bytes(mp4(MAIN, audio=AAC if sound or not plays_silent(path) else MP3))
    return None


def test_check_videos_reencodes_the_picture_and_undo_puts_it_back(picture_cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(videoflags, "convert_picture", _h264_copy)
    monkeypatch.setattr(videoflags, "clear_flags", _clean_copy)
    originals = {p: p.read_bytes() for p in picture_cabinet.rglob("*.*")}

    result = _run("--all", "--apply")
    assert result.exit_code == 0, result.output
    assert "(1/3) Re-encoding Apple IIGS > Out of This World (USA) (Disk 1).mp4" in result.output
    assert "(3/3) Re-encoding Main Menu > Apple IIGS.mp4" in result.output
    assert ("Fixed 4 video(s) (the picture of 3 re-encoded to H.264, the others' copied; "
            "the sound of 1 converted to AAC).") in result.output
    scan = videoflags.find_videos(videoflags.video_folders(picture_cabinet))
    assert not (scan.black or scan.other or scan.silent)
    for name in ("Zany Golf (USA).mp4", "Arkanoid (USA).mp4", "Rastan (USA).mp4"):
        path = picture_cabinet / "Apple IIGS" / "Video" / name
        assert path.read_bytes() == originals[path]

    undone = _run("--undo", "--apply")
    assert undone.exit_code == 0, undone.output
    assert "Put back 4 original video(s)" in undone.output
    assert {p: p.read_bytes() for p in picture_cabinet.rglob("*.*")} == originals


def test_check_videos_leaves_a_picture_it_couldnt_convert(picture_cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(videoflags, "convert_picture", lambda *_a, **_k: "ffmpeg failed: something")
    path = picture_cabinet / "Main Menu" / "Video" / "Apple IIGS.mp4"
    before = path.read_bytes()
    result = _run("-s", "Main Menu", "--apply")
    assert result.exit_code == 1
    assert "not fixed: Apple IIGS.mp4: ffmpeg failed: something" in result.output
    assert path.read_bytes() == before


def _fake_encode(monkeypatch, *, before: bytes, after: bytes, written: bytes = b"") -> list:
    """ffmpeg writes *written* (an H.264 MP4 by default); ffprobe says
    *before* of the original and *after* of the new video."""
    calls: list = []

    def run(cmd, capture_output=True, timeout=None, creationflags=0):  # noqa: ARG001
        calls.append((cmd, timeout))
        if cmd[0] == "ffprobe":
            return _Done(stdout=after if cmd[-1].endswith("out.mp4") else before)
        Path(cmd[-1]).write_bytes(written or mp4(MAIN))
        return _Done()

    monkeypatch.setattr(videoflags.subprocess, "run", run)
    return calls


def test_convert_picture_keeps_the_sound_and_allows_a_long_encode(tmp_path, monkeypatch):
    path, out = _write(tmp_path / "Game.mp4", mp4(MAIN, kind=b"mp4v")), tmp_path / "out.mp4"
    calls = _fake_encode(monkeypatch, before=_probe_json(60.0, "1800"), after=_probe_json(60.03, "1799"))
    assert videoflags.convert_picture(path, "ffmpeg", "ffprobe", out) is None
    cmd, timeout = next(c for c in calls if c[0][0] == "ffmpeg")
    assert timeout == 60 * 30
    assert cmd[cmd.index("-c:v") + 1] == "libx264" and "-bsf:v" not in cmd and "-c:a" not in cmd
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"] == ["0:V:0", "0:a?"]


@pytest.mark.parametrize("after, written, sound, reason", [
    (_probe_json(20.0), b"", False, "the new video didn't have the same sound tracks, frames and length"),
    (_probe_json(30.0, "400"), b"", False, "the new video didn't have the same sound tracks, frames and length"),
    (_probe_json(audio=()), b"", False, "the new video didn't have the same sound tracks, frames and length"),
    (_probe_json(), mp4(MAIN, kind=b"mp4v"), False, "the picture wasn't one HyperSpin plays after ffmpeg"),
    (_probe_json(), mp4(SET5), False, "the picture wasn't one HyperSpin plays after ffmpeg"),
    (_probe_json(), mp4(MAIN, audio=MP3), True, "the sound wasn't AAC after ffmpeg"),
], ids=["cut-short", "frames-lost", "sound-lost", "not-h264", "black", "sound-kept"])
def test_convert_picture_refuses_a_bad_result(tmp_path, monkeypatch, after, written, sound, reason):
    path = _write(tmp_path / "Game.mp4", mp4(MAIN, kind=b"mp4v"))
    _fake_encode(monkeypatch, before=_probe_json(), after=after, written=written)
    assert videoflags.convert_picture(path, "ffmpeg", "ffprobe", tmp_path / "out.mp4", sound=sound) == reason


def test_the_undo_leaves_other_imports_alone(cabinet, monkeypatch, tmp_path):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(videoflags, "clear_flags", _clean_copy)
    assert _run("-s", "Commodore 64", "--apply").exit_code == 0
    # A media-scan import after the fix is the newest manifest; the fix is still found.
    src = _write(tmp_path / "Skraper" / "Tamer (Poland) (Unl).mp4", mp4(MAIN))
    target = cabinet / "Commodore 64" / "Video" / "Tamer (Poland) (Unl).mp4"
    import_media(_report(src, target), Config(hyperspin_dir=str(cabinet.parent)), action="copy")
    result = _run("--undo", "--apply")
    assert result.exit_code == 0, result.output
    assert shows_black(cabinet / "Commodore 64" / "Video" / "Speed Ball (USA).flv")
    assert target.is_file()


def test_a_video_changed_since_the_fix_doesnt_hold_up_the_undo_of_an_older_one(cabinet, monkeypatch):
    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _hint: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(videoflags, "clear_flags", _clean_copy)
    assert _run("-s", "Commodore 64", "--apply").exit_code == 0
    older = videoflags.last_fix()
    ball = cabinet / "Commodore 64" / "Video" / "Speed Ball (USA).flv"
    _write(ball, flv(SET5) + b"another")
    assert _run("-s", "Commodore 64", "--apply").exit_code == 0
    newer = videoflags.last_fix()
    assert newer != older
    _write(ball, flv(MAIN) + b"my own")
    assert "left alone" in _run("--undo", "--apply").output
    assert newer.exists() and videoflags.last_fix() == older


# ─── doctor ───────────────────────────────────────────────────────────────────

def test_doctor_names_the_black_videos(tmp_path):
    media = _cabinet(tmp_path)
    check = check_black_videos(Config(hyperspin_dir=str(media.parent)))
    assert check.status == Status.WARN
    assert check.detail.startswith("4 of 7 videos play black in HyperSpin")
    assert check.fix == "spindoctor check-videos --all --apply"
    vita = next(c for c in check.children if c.name == "Sony PlayStation Vita")
    assert vita.detail == "2 black: Adventures of Mana (USA).mp4, Angry Birds Trilogy (USA).mp4"
    assert vita.fix == 'spindoctor check-videos -s "Sony PlayStation Vita" --apply'


def test_doctor_names_three_and_counts_the_rest(tmp_path):
    folder = tmp_path / "HyperSpin" / "Media" / "Commodore 64" / "Video"
    for n in range(5):
        _write(folder / f"Game {n}.mp4", mp4(SET5))
    check = check_black_videos(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))
    assert check.children[0].detail == "5 black: Game 0.mp4, Game 1.mp4, Game 2.mp4 and 2 more"


def test_doctor_ok_and_skipped(tmp_path):
    folder = tmp_path / "HyperSpin" / "Media" / "Run N Gun" / "Video"
    _write(folder / "Broforce.mp4", mp4(MAIN | SET4))
    check = check_black_videos(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))
    assert check.status == Status.OK
    assert check.detail == "1 video read, none with the H.264 flag HyperSpin shows black"
    assert check_black_videos(Config()).status == Status.INFO


def test_doctor_names_the_silent_videos(tmp_path):
    media = _sound_cabinet(tmp_path)
    check = check_silent_videos(Config(hyperspin_dir=str(media.parent)))
    assert check.status == Status.WARN
    assert check.detail == "4 of 8 videos play silent in HyperSpin (their sound isn't AAC), on 3 wheels"
    assert check.fix == "spindoctor check-videos --all --apply"
    nes = next(c for c in check.children if c.name == "Nintendo Entertainment System")
    assert nes.status == Status.WARN
    assert nes.detail == "2 silent (2 MP3): Cabal (USA).mp4, Castlevania (USA).mp4"
    assert nes.fix == 'spindoctor check-videos -s "Nintendo Entertainment System" --apply'


def test_doctor_names_three_silent_videos_and_their_codecs(tmp_path):
    folder = tmp_path / "HyperSpin" / "Media" / "Pinball" / "Video"
    for n in range(4):
        _write(folder / f"Table {n}.mp4", mp4(MAIN, audio=MP3 if n % 2 else sound(b"ac-3")))
    check = check_silent_videos(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))
    assert check.children[0].detail == "4 silent (2 AC-3, 2 MP3): Table 0.mp4, Table 1.mp4, Table 2.mp4 and 1 more"


def test_doctor_silent_ok_and_skipped(tmp_path):
    folder = tmp_path / "HyperSpin" / "Media" / "Run N Gun" / "Video"
    _write(folder / "Broforce.mp4", mp4(MAIN))
    _write(folder / "Quiet.mp4", mp4(MAIN, audio=None))
    check = check_silent_videos(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))
    assert check.status == Status.OK
    assert check.detail == "2 videos read, none with sound HyperSpin can't play"
    assert check_silent_videos(Config()).status == Status.INFO


def test_doctor_names_the_pictures_hyperspin_cant_play(tmp_path):
    media = _picture_cabinet(tmp_path)
    check = check_video_formats(Config(hyperspin_dir=str(media.parent)))
    assert check.status == Status.WARN
    assert check.detail == ("3 of 7 videos have a picture HyperSpin can't play (it isn't H.264), on 2 wheels; "
                            "1 left out, as HyperSpin plays the .flv of the same name")
    assert check.fix == "spindoctor check-videos --all --apply"
    iigs = next(c for c in check.children if c.name == "Apple IIGS")
    assert iigs.detail == ("2 HyperSpin can't play (2 MPEG-4 Part 2): Out of This World (USA) (Disk 1).mp4, "
                           "Tetris (USA).mp4")
    assert iigs.fix == 'spindoctor check-videos -s "Apple IIGS" --apply'


def test_doctor_formats_ok_and_skipped(tmp_path):
    _write(tmp_path / "HyperSpin" / "Media" / "Run N Gun" / "Video" / "Broforce.mp4", mp4(MAIN))
    check = check_video_formats(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))
    assert check.status == Status.OK
    assert check.detail == "1 video read, none with a picture HyperSpin can't play"
    assert check_video_formats(Config()).status == Status.INFO


def test_doctor_reads_the_videos_once_for_its_three_checks(tmp_path, monkeypatch):
    media = _sound_cabinet(tmp_path)
    scans: list = []
    find = videoflags.find_videos
    monkeypatch.setattr(videoflags, "find_videos", lambda folders: scans.append(1) or find(folders))
    report = health.run_health_checks(Config(hyperspin_dir=str(media.parent)))
    names = [c.name for c in report.checks]
    first = names.index("Black videos")
    assert names[first:first + 3] == ["Black videos", "Video formats", "Silent videos"]
    assert next(c for c in report.checks if c.name == "Silent videos").status == Status.WARN
    assert len(scans) == 1


def test_doctor_opens_each_video_and_picture_once(tmp_path, monkeypatch):
    media = _sound_cabinet(tmp_path)
    _write(media / "Commodore 64" / "Video" / "Flash.flv", flv(MAIN))
    _write(media / "Commodore 64" / "Video" / "Empty.mp4", b"")
    _write(media / "Commodore 64" / "Images" / "Wheel" / "Core.png", b"\x89PNG\r\n\x1a\n" + bytes(60))
    opened: list = []
    real = io.open

    def counted(file, *args, **kwargs):
        if str(file).lower().endswith((".mp4", ".flv", ".png")):
            opened.append(str(file))
        return real(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", counted)
    monkeypatch.setattr(io, "open", counted)
    health.run_health_checks(Config(hyperspin_dir=str(media.parent)))
    assert len([p for p in opened if p.endswith((".mp4", ".flv"))]) >= 3
    assert sorted(opened) == sorted(set(opened))


def test_doctor_reads_a_video_again_that_changed_after_the_first_check(tmp_path):
    media = tmp_path / "HyperSpin" / "Media"
    video = _write(media / "NES" / "Video" / "Alpha.mp4", mp4(MAIN))
    config = Config(hyperspin_dir=str(media.parent))
    videos = health._VideoScan(config)
    assert check_black_videos(config, videos).status == Status.OK
    assert health.check_media_file_contents(config, videos).status == Status.OK
    before = video.stat()
    video.write_bytes(b"NOMEDIA ".ljust(before.st_size, b"-"))      # the same size, a newer date
    os.utime(video, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
    assert health.check_media_file_contents(config, videos).status == Status.WARN


# ─── the real ffmpeg ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tools():
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not (ffmpeg and ffprobe):
        pytest.skip("ffmpeg isn't installed")
    bsf = subprocess.run([ffmpeg, "-hide_banner", "-h", "bsf=h264_metadata"], capture_output=True, text=True)
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True)
    if "zero_new_constraint_set_flags" not in bsf.stdout or "libx264" not in encoders.stdout:
        pytest.skip("this ffmpeg has no libx264 or no h264_metadata zero_new_constraint_set_flags")
    return ffmpeg, ffprobe


@pytest.fixture(scope="module")
def mp3_tools(tools):
    encoders = subprocess.run([tools[0], "-hide_banner", "-encoders"], capture_output=True, text=True)
    if "libmp3lame" not in encoders.stdout:
        pytest.skip("this ffmpeg has no MP3 encoder")
    return tools


def _encode(ffmpeg: str, out: Path, audio: str = "aac", timecode: bool = False) -> None:
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                    "-t", "1", "-c:v", "libx264", "-profile:v", "main", "-pix_fmt", "yuv420p",
                    "-c:a", audio, *(["-timecode", "01:00:00:00"] if timecode else []),
                    "-shortest", str(out)], check=True, capture_output=True)


def _set_flag(path: Path, start: bytes) -> None:
    """Set constraint_set5 in a real file, as the scraped videos have it: in
    the decoder record and in its SPS (the only SPS: x264's MP4/FLV output
    carries it in the record)."""
    data = bytearray(path.read_bytes())
    at = data.find(start) + len(start)
    assert at >= len(start) and data[at] == 1 and data[at + 8] == 0x67
    data[at + 2] |= SET5
    data[at + 10] |= SET5
    path.write_bytes(bytes(data))


def _decodes(ffmpeg: str, path: Path) -> bool:
    done = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-f", "null", "-"], capture_output=True)
    return done.returncode == 0 and not done.stderr.strip()


@pytest.mark.parametrize("suffix, start", [(".mp4", b"avcC"), (".flv", bytes([0x17, 0, 0, 0, 0]))])
def test_real_ffmpeg_clears_only_the_flag(tmp_path, tools, suffix, start):
    ffmpeg, ffprobe = tools
    path = tmp_path / f"Game{suffix}"
    _encode(ffmpeg, path)
    clean = compat_byte(path)
    assert clean == MAIN
    _set_flag(path, start)
    assert compat_byte(path) == MAIN | SET5 and shows_black(path)
    before = videoflags._streams(ffprobe, path)

    assert videoflags.clear_flags(path, ffmpeg, ffprobe) is None
    assert compat_byte(path) == MAIN
    assert videoflags._streams(ffprobe, path)[0] == before[0]
    assert [s[0] for s in before[0]] == ["video", "audio"]
    assert _decodes(ffmpeg, path)
    assert list(tmp_path.iterdir()) == [path]


def test_real_check_videos_fix_and_undo(tmp_path, tools, config_home, manifests, monkeypatch):
    ffmpeg, _ffprobe = tools
    folder = tmp_path / "HyperSpin" / "Media" / "Sony PlayStation Vita" / "Video"
    folder.mkdir(parents=True)
    path = folder / "Adventures of Mana (USA).mp4"
    _encode(ffmpeg, path)
    _set_flag(path, b"avcC")
    original = path.read_bytes()
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))

    result = _run("-s", "Sony PlayStation Vita", "--apply")
    assert result.exit_code == 0, result.output
    assert "Fixed 1 video(s)" in result.output
    assert compat_byte(path) == MAIN and _decodes(ffmpeg, path)

    assert _run("--undo", "--apply").exit_code == 0
    assert path.read_bytes() == original


def test_real_ffmpeg_clears_the_flag_beside_a_timecode_track(tmp_path, tools):
    # ffmpeg refuses "-map 0 -c copy" of an MP4 with a timecode track.
    ffmpeg, ffprobe = tools
    path = tmp_path / "Game.mp4"
    _encode(ffmpeg, path, timecode=True)
    _set_flag(path, b"avcC")
    assert "data" in [s[0] for s in videoflags._streams(ffprobe, path)[0]]
    assert videoflags.clear_flags(path, ffmpeg, ffprobe) is None
    assert compat_byte(path) == MAIN and _decodes(ffmpeg, path)


@pytest.mark.parametrize("name, timecode", [
    ("Castlevania (USA).mp4", False),
    ("Gumshoe (USA, Europe).mp4", True),
    ("Chiller (USA) (Unl).mov", True),
])
def test_real_ffmpeg_converts_only_the_sound(tmp_path, mp3_tools, name, timecode):
    ffmpeg, ffprobe = mp3_tools
    path = tmp_path / name
    _encode(ffmpeg, path, audio="libmp3lame", timecode=timecode)
    assert plays_silent(path) == "MP3"
    before = videoflags._streams(ffprobe, path)

    assert videoflags.convert_sound(path, ffmpeg, ffprobe) is None
    after = videoflags._streams(ffprobe, path)
    assert sound_codec(path) == "AAC" and plays_silent(path) is None
    assert [s for s in after[0] if s[0] == "video"] == [s for s in before[0] if s[0] == "video"]
    assert [s[1] for s in after[0] if s[0] == "audio"] == ["aac"]
    assert _decodes(ffmpeg, path)
    assert list(tmp_path.iterdir()) == [path]


def test_real_check_videos_converts_the_sound_and_undoes_it(tmp_path, mp3_tools, config_home, manifests):
    ffmpeg, _ffprobe = mp3_tools
    folder = tmp_path / "HyperSpin" / "Media" / "Nintendo Entertainment System" / "Video"
    folder.mkdir(parents=True)
    path = folder / "Castlevania (USA).mp4"
    _encode(ffmpeg, path, audio="libmp3lame")
    _set_flag(path, b"avcC")
    original = path.read_bytes()
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))

    result = _run("-s", "Nintendo Entertainment System", "--apply")
    assert result.exit_code == 0, result.output
    assert "Fixed 1 video(s) (the picture copied, not re-encoded; the sound converted to AAC)." in result.output
    assert sound_codec(path) == "AAC" and compat_byte(path) == MAIN and _decodes(ffmpeg, path)

    assert _run("--undo", "--apply").exit_code == 0
    assert path.read_bytes() == original


def _encode_old(ffmpeg: str, out: Path, *, size: str, audio: str = "aac") -> None:
    """An MPEG-4 Part 2 clip, as the 2017 Apple IIGS ones are."""
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"testsrc=size={size}:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                    "-t", "1", "-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-c:a", audio, "-shortest", str(out)],
                   check=True, capture_output=True)


@pytest.mark.parametrize("size, fitted", [
    ("332x228", (332, 228)),                 # kept: never enlarged
    ("321x241", (320, 240)),                 # 4:2:0 H.264 needs an even size
    ("2560x1440", (1920, 1080)),
])
def test_real_ffmpeg_reencodes_the_picture(tmp_path, tools, size, fitted):
    ffmpeg, ffprobe = tools
    path, out = tmp_path / "Game.mp4", tmp_path / "out.mp4"
    _encode_old(ffmpeg, path, size=size)
    assert other_picture(path) == "MPEG-4 Part 2"
    assert videoflags.convert_picture(path, ffmpeg, ffprobe, out) is None
    streams, _seconds = videoflags._streams(ffprobe, out)
    assert [s[:4] for s in streams] == [("video", "h264", *fitted), ("audio", "aac", None, None)]
    assert other_picture(out) is None and not shows_black(out) and _decodes(ffmpeg, out)


def test_real_check_videos_reencodes_and_undoes_it(tmp_path, mp3_tools, config_home, manifests):
    ffmpeg, _ffprobe = mp3_tools
    folder = tmp_path / "HyperSpin" / "Media" / "Apple IIGS" / "Video"
    folder.mkdir(parents=True)
    path = folder / "Magic Johnson's Basketball (USA) (Proto).mp4"
    _encode_old(ffmpeg, path, size="320x240", audio="libmp3lame")
    original = path.read_bytes()
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin")))

    result = _run("-s", "Apple IIGS", "--apply")
    assert result.exit_code == 0, result.output
    assert ("Fixed 1 video(s) (the picture re-encoded to H.264; the sound converted to AAC)."
            in result.output)
    assert compat_byte(path) is not None and sound_codec(path) == "AAC" and _decodes(ffmpeg, path)

    assert _run("--undo", "--apply").exit_code == 0
    assert path.read_bytes() == original
