"""Videos HyperSpin shows black: the H.264 ``constraint_set5`` flag.

Found on a cabinet: two PlayStation Vita videos from ScreenScraper played
black with their sound in HyperSpin 1.5; the same files with only that flag
cleared (``h264_metadata=zero_new_constraint_set_flags=1``, streams copied)
played.  These tests build tiny MP4 / FLV files with the flag set or clear,
and run the real ffmpeg where it is installed.
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import media_scan, videoflags
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.health import Status, check_black_videos
from spindoctor.media import MediaDownloader, _maybe_fix_video_flags
from spindoctor.media_scan import LocalMediaFile, MediaScanReport, ScanMatch, import_media
from spindoctor.videoflags import SET4, SET5, compat_byte, shows_black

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


def mp4(compat: int = SET5, *, kind: bytes = b"avc1", audio_first: bool = True, moov_last: bool = False) -> bytes:
    """An MP4 whose video track's ``avcC`` has *compat*; an AAC track first
    (as some muxers write it), and the ``moov`` box first or last."""
    audio = _trak(_box(b"mp4a", bytes(28) + _box(b"esds", bytes(20))), b"soun")
    moov = _box(b"moov", _box(b"mvhd", bytes(100)) + (audio if audio_first else b"")
                + _trak(_video_entry(compat, kind), b"vide"))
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


# ─── clearing (ffmpeg faked) ──────────────────────────────────────────────────

class _Done:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _probe_json(seconds: float = 30.0, frames: str = "750") -> bytes:
    return json.dumps({"streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 854, "height": 480, "nb_frames": frames},
        {"codec_type": "audio", "codec_name": "aac", "nb_frames": "1292"}],
        "format": {"duration": str(seconds)}}).encode()


def _fake_tools(monkeypatch, *, rc: int = 0, out_compat: int = MAIN, stderr: bytes = b"",
                copy_probe: bytes = b"") -> list:
    """ffmpeg writes a copy with *out_compat* (unless *rc*); ffprobe says the
    same of both files, or *copy_probe* of the copy."""
    calls: list = []

    def run(cmd, capture_output=True, timeout=None, creationflags=0):  # noqa: ARG001
        calls.append(cmd)
        if cmd[0] == "ffmpeg":
            if rc == 0:
                src = Path(cmd[cmd.index("-i") + 1])
                data = flv(out_compat) if src.suffix.lower() == ".flv" else mp4(out_compat)
                Path(cmd[-1]).write_bytes(data)
            return _Done(rc, stderr=stderr)
        copy = len([c for c in calls if c[0] == "ffprobe"]) % 2 == 0    # the original first, then the copy
        return _Done(0, stdout=copy_probe if copy and copy_probe else _probe_json())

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
    scan = videoflags.find_black_videos(videoflags.video_folders(media))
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
    scan = videoflags.find_black_videos(videoflags.video_folders(media, ["Commodore 64"]))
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


def _encode(ffmpeg: str, out: Path) -> None:
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                    "-t", "1", "-c:v", "libx264", "-profile:v", "main", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(out)], check=True, capture_output=True)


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
