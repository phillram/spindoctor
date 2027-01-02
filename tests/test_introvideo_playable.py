"""The intro swap only picks videos HyperSpin can play.

Found on a cabinet: ``Media\\Frontend\\Video\\Intro.mp4`` was a byte-for-byte
copy of an ``.mkv`` from the intro pool (it started with Matroska's
``1A 45 DF A3``), and HyperSpin 1.5 sat on a black screen, logging "Playing
intro video", until a key was pressed. Its Flash player plays an FLV, or an
MP4 with H.264 video and AAC sound. The swap now judges each pool video by
its bytes, skips the rest, and ``introvideo list`` and ``doctor`` say why,
and flag a target HyperSpin can't play. These tests build tiny files, and
encode real ones where ffmpeg is installed.
"""
from __future__ import annotations

import builtins
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.cli as cli_mod
import spindoctor.config as config_mod
from rich.console import Console
from spindoctor import health
from spindoctor import introvideo as iv
from spindoctor.cli import cli
from spindoctor.config import Config
from tests.test_videoflags import AAC, MAIN, MP3, SET5, _box, _trak, esds, flv, mp4, sound

MKV = bytes.fromhex("1a45dfa3") + b"\x9f\x42\x86\x81\x01\x42\x82\x88matroska" + bytes(64)
WEBM = bytes.fromhex("1a45dfa3") + b"\x9f\x42\x86\x81\x01\x42\x82\x84webm" + bytes(64)


def playable(pad: int = 0) -> bytes:
    """An MP4 with H.264 video and AAC sound; *pad* makes copies differ."""
    return mp4(MAIN) + _box(b"free", bytes(pad))


def _audio_only() -> bytes:
    moov = _box(b"moov", _box(b"mvhd", bytes(100)) + _trak(AAC, b"soun"))
    return _box(b"ftyp", b"M4A " + bytes(4) + b"M4A isom") + moov


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _lock(monkeypatch, locked: Path, errno: int, why: str) -> None:
    """Opening *locked* fails, as when another program holds it."""
    def fake_open(file, *args, **kwargs):
        if Path(file) == locked:
            raise PermissionError(errno, why)
        return builtins.open(file, *args, **kwargs)

    monkeypatch.setattr(iv, "open", fake_open, raising=False)


@pytest.fixture
def pool(tmp_path):
    pool = tmp_path / "Intro Videos"
    pool.mkdir()
    cfg = Config()
    cfg.intro_randomizer_dir = str(pool)
    cfg.intro_video_target = str(tmp_path / "Frontend" / "Video" / "Intro.mp4")
    (tmp_path / "Frontend" / "Video").mkdir(parents=True)
    return cfg, pool, Path(cfg.intro_video_target)


# ── what HyperSpin can play ───────────────────────────────────────────────────

@pytest.mark.parametrize("name, data", [
    ("Capcom.mp4", playable()),
    ("No Sound.mp4", mp4(MAIN, audio=None)),
    ("Moov Last.mp4", mp4(MAIN, moov_last=True)),
    ("Clip.m4v", playable()),
    ("Clip.MOV", playable()),
    ("HE-AAC.mp4", mp4(MAIN, audio=sound(config=esds(0x40, b"\x2b\x92\x08\x00")))),
    ("Really An MP4.mkv", playable()),         # the bytes count, not the name
    ("Flash.flv", flv(MAIN)),
    ("VP6.flv", flv(MAIN, codec=4)),           # FLV is Flash's own format
    ("Flash Named.mp4", flv(MAIN)),
], ids=lambda v: v if isinstance(v, str) else "file")
def test_plays(tmp_path, name, data):
    assert iv.intro_problem(_write(tmp_path / name, data)) is None


@pytest.mark.parametrize("name, data, problem", [
    # The cabinet's Intro.mp4: an MKV byte for byte.
    ("Intro.mp4", MKV, "an MKV (Matroska) file named .mp4"),
    ("Street Fighter.mkv", MKV, "an MKV (Matroska) file"),
    ("Clip.webm.mp4", WEBM, "a WebM file named .mp4"),
    ("Old.avi", b"RIFF\x00\x10\x00\x00AVI LIST" + bytes(64), "an AVI file"),
    ("Old.wmv", bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c") + bytes(64), "a WMV (ASF) file"),
    ("Disc.mp4", b"\x00\x00\x01\xba" + bytes(64), "an MPEG program stream (MPG) named .mp4"),
    ("Broadcast.mov", (b"G" + bytes(187)) * 3, "an MPEG transport stream (TS) named .mov"),
    ("Theora.flv", b"OggS" + bytes(64), "an Ogg file named .flv"),
    ("NOMEDIA.mp4", b"NOMEDIA", "neither an MP4 nor an FLV named .mp4"),
    ("Mystery.avi", b"NOMEDIA", "neither an MP4 nor an FLV"),
    ("Empty.mp4", b"", "an empty file"),
    ("Cut.mp4", playable()[:24], "an MP4 with no movie header (moov box): cut short?"),
    ("HEVC.mp4", mp4(MAIN, kind=b"hvc1"), "an MP4 with HEVC (H.265) video, not H.264"),
    ("Song.m4a.mp4", _audio_only(), "an MP4 with no video track"),
    ("MP3 Sound.mp4", mp4(MAIN, audio=MP3), "an MP4 with MP3 sound, not AAC"),
    ("AC-3 Sound.mov", mp4(MAIN, audio=sound(b"ac-3")), "an MP4 with AC-3 sound, not AAC"),
    ("Odd Sound.mp4", mp4(MAIN, audio=sound(config=_box(b"esds", bytes(20)))),
     "an MP4 whose sound codec can't be read"),
    ("Black.mp4", mp4(MAIN | SET5), "an MP4 whose H.264 header sets constraint_set5 (shown black)"),
    ("Black.flv", flv(SET5), "an FLV whose H.264 header sets constraint_set5 (shown black)"),
], ids=lambda v: v if isinstance(v, str) and len(v) < 25 else "x")
def test_cant_play(tmp_path, name, data, problem):
    assert iv.intro_problem(_write(tmp_path / name, data)) == problem


def test_a_file_that_cant_be_read_raises(tmp_path):
    with pytest.raises(OSError):
        iv.intro_problem(tmp_path / "gone.mp4")


# ── the swap ──────────────────────────────────────────────────────────────────

def test_swap_never_picks_a_video_hyperspin_cant_play(pool):
    cfg, pool_dir, target = pool
    _write(pool_dir / "Capcom.mp4", playable(10))
    _write(pool_dir / "Was An MKV.mp4", MKV)
    _write(pool_dir / "Street Fighter.mkv", MKV)
    _write(pool_dir / "HEVC.mp4", mp4(MAIN, kind=b"hvc1"))
    picks = {iv.swap_video(cfg, rng=random.Random(seed)).picked for seed in range(30)}
    assert picks == {"Capcom.mp4"}
    result = iv.swap_video(cfg, apply=True, rng=random.Random(1))
    assert result.picked == "Capcom.mp4" and result.pool_size == 1
    assert dict(result.skipped) == {
        "HEVC.mp4": "an MP4 with HEVC (H.265) video, not H.264",
        "Street Fighter.mkv": "an MKV (Matroska) file",
        "Was An MKV.mp4": "an MKV (Matroska) file named .mp4",
    }
    assert target.read_bytes() == playable(10)


def test_swap_replaces_an_mkv_intro_with_one_hyperspin_plays(pool):
    # The cabinet: Intro.mp4 is a copy of the pool's .mkv.
    cfg, pool_dir, target = pool
    _write(pool_dir / "Dragon.mkv", MKV)
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Neo Geo.flv", flv(MAIN))
    target.write_bytes(MKV)
    assert iv.target_problem(cfg) == "an MKV (Matroska) file named .mp4"
    picked = {iv.swap_video(cfg, apply=True, rng=random.Random(seed)).picked for seed in range(30)}
    assert picked == {"Capcom.mp4", "Neo Geo.flv"}
    assert iv.target_problem(cfg) is None


def test_swap_with_nothing_playable_leaves_the_target(pool):
    cfg, pool_dir, target = pool
    _write(pool_dir / "Dragon.mkv", MKV)
    _write(pool_dir / "Old.avi", b"RIFF\x00\x10\x00\x00AVI " + bytes(32))
    target.write_bytes(playable(3))
    result = iv.swap_video(cfg, apply=True)
    assert result.picked is None and result.pool_size == 0
    assert [name for name, _why in result.skipped] == ["Dragon.mkv", "Old.avi"]
    assert target.read_bytes() == playable(3)


def test_swap_skips_a_video_it_cant_read(pool, monkeypatch):
    cfg, pool_dir, _target = pool
    _write(pool_dir / "Capcom.mp4", playable())
    _lock(monkeypatch, _write(pool_dir / "Locked.mp4", playable()), 13, "Access is denied")
    result = iv.swap_video(cfg, rng=random.Random(1))
    assert result.picked == "Capcom.mp4"
    assert result.skipped == [("Locked.mp4", "can't be read (Access is denied)")]


def test_clip_lengths_leave_out_what_the_swap_never_picks(pool):
    cfg, pool_dir, _target = pool
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Dragon.mkv", MKV)
    _write(pool_dir / "Neo Geo.flv", flv(MAIN))
    unread = iv.pool_clip_lengths(cfg).unreadable
    assert "Neo Geo.flv" in unread and "Dragon.mkv" not in unread   # an FLV's length isn't read


# ── list, add and the target ──────────────────────────────────────────────────

def test_list_says_which_videos_hyperspin_cant_play(pool):
    cfg, pool_dir, _target = pool
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Was An MKV.mp4", MKV)
    _write(pool_dir / iv.DISABLED_SUBFOLDER / "Old.avi", b"RIFF\x00\x10\x00\x00AVI " + bytes(32))
    got = {v.filename: (v.enabled, v.problem) for v in iv.list_videos(cfg)}
    assert got == {
        "Capcom.mp4": (True, None),
        "Was An MKV.mp4": (True, "an MKV (Matroska) file named .mp4"),
        "Old.avi": (False, "an AVI file"),
    }


def test_add_says_when_hyperspin_cant_play_the_video(pool, tmp_path):
    cfg, pool_dir, _target = pool
    good = _write(tmp_path / "in" / "Good.mp4", playable())
    bad = _write(tmp_path / "in" / "Bad.mp4", MKV)
    results = iv.add_videos(cfg, [good, bad], apply=True)
    assert [r.problem for r in results] == [None, "an MKV (Matroska) file named .mp4"]
    assert (pool_dir / "Bad.mp4").read_bytes() == MKV      # still added: it may be converted later


def test_target_problem(pool, monkeypatch):
    cfg, _pool_dir, target = pool
    assert iv.target_problem(cfg) is None                     # not there yet
    target.write_bytes(playable())
    assert iv.target_problem(cfg) is None
    target.write_bytes(mp4(MAIN, audio=MP3))
    assert iv.target_problem(cfg) == "an MP4 with MP3 sound, not AAC"
    # HyperSpin holds the file open while it plays: unread, not flagged.
    _lock(monkeypatch, target, 32, "The process cannot access the file")
    assert iv.target_problem(cfg) is None


# ── the CLI ───────────────────────────────────────────────────────────────────

@pytest.fixture
def cabinet(tmp_path, monkeypatch, pool):
    home = tmp_path / "home"
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    monkeypatch.setattr(cli_mod, "console", Console(soft_wrap=True, width=1000))
    config_mod.reset_override_cache()
    config_mod.save_config(pool[0])
    yield pool
    config_mod.reset_override_cache()


def _run(*args: str):
    result = CliRunner().invoke(cli, ["introvideo", *args])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def test_cli_list_flags_videos_and_the_target(cabinet):
    _cfg, pool_dir, target = cabinet
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Was An MKV.mp4", MKV)
    target.write_bytes(MKV)
    out = _run("list")
    assert "Plays in HyperSpin" in out
    assert "no: an MKV (Matroska) file named .mp4" in out
    assert "1 enabled video(s) HyperSpin can't play: swap never picks it." in out
    assert "Convert it into MP4s it plays (an H.264 picture is kept as it is, nothing lost): " \
        "spindoctor introvideo convert --apply" in out
    assert f"The intro HyperSpin plays now, {target}, is an MKV (Matroska) file named .mp4" in out
    assert "spindoctor introvideo swap --apply" in out


def test_cli_list_quiet_when_all_play(cabinet):
    _cfg, pool_dir, target = cabinet
    _write(pool_dir / "Capcom.mp4", playable())
    target.write_bytes(playable())
    out = _run("list")
    assert "can't play" not in out and "black screen" not in out


def test_cli_swap_says_what_it_skipped(cabinet):
    _cfg, pool_dir, target = cabinet
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Was An MKV.mp4", MKV)
    out = _run("swap", "--apply")
    assert "Skipped Was An MKV.mp4: HyperSpin can't play it (an MKV (Matroska) file named .mp4)" in out
    assert "Copied Capcom.mp4" in out
    assert target.read_bytes() == playable()


def test_cli_swap_with_nothing_playable(cabinet):
    _cfg, pool_dir, target = cabinet
    _write(pool_dir / "Dragon.mkv", MKV)
    out = _run("swap", "--apply")
    assert "No video in the pool that HyperSpin can play — nothing swapped; Intro.mp4 is left as it is." in out
    assert not target.exists()


def test_cli_add_warns(cabinet, tmp_path):
    bad = _write(tmp_path / "in" / "Dragon.mkv", MKV)
    out = _run("add", str(bad))
    assert "HyperSpin can't play it (an MKV (Matroska) file): swap won't pick it." in out
    assert "Convert it into one: spindoctor introvideo convert --apply" in out


def test_cli_add_of_a_video_in_disabled_suggests_no_conversion(cabinet, tmp_path):
    """Nothing was copied, and convert doesn't look there."""
    _cfg, pool_dir, _target = cabinet
    _write(pool_dir / "Disabled" / "Dragon.mkv", MKV)
    out = _run("add", str(_write(tmp_path / "in" / "Dragon.mkv", MKV)), "--apply")
    assert "Restore it instead" in out and "introvideo convert" not in out


# ── doctor ────────────────────────────────────────────────────────────────────

def _child(check, name):
    return next((c for c in check.children if c.name == name), None)


def test_doctor_flags_videos_hyperspin_cant_play(pool):
    cfg, pool_dir, target = pool
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Was An MKV.mp4", MKV)
    target.write_bytes(playable())
    result = health.check_intro_video(cfg)
    assert _child(result, "pool").detail == "1 video(s) in rotation"
    child = _child(result, "can't play")
    assert child.status == health.Status.WARN
    assert child.detail == ("1 video(s) in rotation HyperSpin can't play, so the swap skips it: "
                            "Was An MKV.mp4 (an MKV (Matroska) file named .mp4)")
    assert child.fix == "spindoctor introvideo convert --apply"
    assert _child(result, "target") is None
    assert result.status == health.Status.WARN


def test_doctor_flags_an_intro_hyperspin_cant_play(pool):
    cfg, pool_dir, target = pool
    _write(pool_dir / "Capcom.mp4", playable())
    target.write_bytes(MKV)
    result = health.check_intro_video(cfg)
    child = _child(result, "target")
    assert child.status == health.Status.WARN
    assert child.detail == ("Intro.mp4 is an MKV (Matroska) file named .mp4: HyperSpin can't play it, "
                            "and may sit on a black screen until a key is pressed")
    assert child.fix == "spindoctor introvideo swap --apply"
    assert _child(result, "can't play") is None


def test_doctor_warns_when_nothing_in_rotation_plays(pool):
    cfg, pool_dir, _target = pool
    _write(pool_dir / "Dragon.mkv", MKV)
    result = health.check_intro_video(cfg)
    child = _child(result, "pool")
    assert child.status == health.Status.WARN
    assert child.detail.startswith("none of the 1 video(s) in rotation can play in HyperSpin")
    assert child.fix == "spindoctor introvideo convert --apply"
    assert _child(result, "clip length") is None


def test_doctor_is_ok_when_everything_plays(pool):
    cfg, pool_dir, target = pool
    _write(pool_dir / "Capcom.mp4", playable())
    _write(pool_dir / "Neo Geo.flv", flv(MAIN))
    target.write_bytes(flv(MAIN))
    result = health.check_intro_video(cfg)
    assert _child(result, "can't play") is None and _child(result, "target") is None
    assert _child(result, "pool").detail == "2 video(s) in rotation"


# ── the real ffmpeg ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def ffmpeg():
    found = shutil.which("ffmpeg")
    if not found:
        pytest.skip("ffmpeg isn't installed")
    encoders = subprocess.run([found, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libx264" not in encoders:
        pytest.skip("this ffmpeg has no libx264")
    return found, encoders


@pytest.mark.parametrize("out, args, problem", [
    ("Intro.mp4", ["-c:v", "libx264", "-c:a", "aac"], None),
    ("Intro.mov", ["-c:v", "libx264", "-c:a", "aac"], None),
    ("Silent.mp4", ["-c:v", "libx264", "-an"], None),
    ("Intro.flv", ["-c:v", "libx264", "-c:a", "aac"], None),
    ("Old.flv", ["-c:v", "flv1", "-c:a", "libmp3lame"], None),
    # The cabinet's file: H.264 and AAC, in Matroska, then named .mp4.
    ("Intro.mkv", ["-c:v", "libx264", "-c:a", "aac"], "an MKV (Matroska) file named .mp4"),
    ("Clip.webm", ["-c:v", "libvpx", "-c:a", "libvorbis"], "a WebM file"),
    ("Old.avi", ["-c:v", "mpeg4", "-c:a", "libmp3lame"], "an AVI file"),
    ("Old.wmv", ["-c:v", "wmv2", "-c:a", "wmav2"], "a WMV (ASF) file"),
    ("MP3.mp4", ["-c:v", "libx264", "-c:a", "libmp3lame"], "an MP4 with MP3 sound, not AAC"),
    ("HEVC.mp4", ["-c:v", "libx265", "-tag:v", "hvc1", "-c:a", "aac"], "an MP4 with HEVC (H.265) video, not H.264"),
    ("Part2.mp4", ["-c:v", "mpeg4", "-c:a", "aac"], "an MP4 with MPEG-4 Part 2 video, not H.264"),
])
def test_real_files(tmp_path, ffmpeg, out, args, problem):
    binary, encoders = ffmpeg
    for codec in args[1::2]:
        if codec.startswith("lib") and codec not in encoders:
            pytest.skip(f"this ffmpeg has no {codec}")
    path = tmp_path / out
    subprocess.run([binary, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                    "-t", "1", "-pix_fmt", "yuv420p", *args, "-shortest", str(path)],
                   check=True, capture_output=True)
    if out == "Intro.mkv":
        path = path.rename(tmp_path / "Intro.mp4")
    assert iv.intro_problem(path) == problem
