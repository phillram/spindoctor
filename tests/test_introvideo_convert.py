"""``introvideo convert``: intro videos HyperSpin can't play become MP4s it plays.

Found on a cabinet: 53 of the 170 videos in the intro pool were MKVs that
HyperSpin 1.5 can't play: AV1, VP9 or 10-bit HEVC pictures (many 4K) with
Opus sound, and 14 H.264 pictures with Opus sound. Every intro it did play
was 8-bit 4:2:0 H.264 with AAC sound, and HyperSpin ran at 1920x1080. So
an H.264 picture is copied as it is, nothing lost; any other is
re-encoded to H.264 at a quality that looks the same, fitted to
HyperSpin's screen; the sound becomes AAC. ffmpeg is faked here, and run
for real where it is installed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from rich.console import Console

import spindoctor.cli as cli_mod
import spindoctor.config as config_mod
import spindoctor.media as media_mod
from spindoctor import _runtime, introvideo as iv
from spindoctor.cli import cli
from spindoctor.config import Config
from tests.test_videoflags import MAIN, SET5, _box, flv, mp4

MKV = bytes.fromhex("1a45dfa3") + b"\x9f\x42\x86\x81\x01\x42\x82\x88matroska" + bytes(64)


def playable(pad: int = 0) -> bytes:
    return mp4(MAIN) + _box(b"free", bytes(pad))


def _stream(kind, codec, **more):
    return {"codec_type": kind, "codec_name": codec, **more}


AV1_4K = _stream("video", "av1", pix_fmt="yuv420p", width=3840, height=2160)
H264 = _stream("video", "h264", pix_fmt="yuv420p", width=1920, height=1080)
HEVC10 = _stream("video", "hevc", pix_fmt="yuv420p10le", width=1920, height=1080)
H264_10 = _stream("video", "h264", pix_fmt="yuv420p10le", width=1280, height=720)
OPUS = _stream("audio", "opus", channels=2)
OPUS_51 = _stream("audio", "opus", channels=6)
AAC = _stream("audio", "aac", channels=2)


@pytest.fixture
def pool(tmp_path):
    pool = tmp_path / "Intro Videos"
    pool.mkdir()
    cfg = Config()
    cfg.intro_randomizer_dir = str(pool)
    cfg.intro_video_target = str(tmp_path / "Intro.mp4")
    return cfg, pool


def _fake_probe(monkeypatch, found: dict, seconds: float = 90.0):
    """ffprobe answers *found* by file name: (video, audio), or None."""
    def probe(_ffprobe, path):
        name = Path(path).name
        if name.endswith(iv._PART_SUFFIX):
            return {"video": H264, "audio": AAC, "seconds": seconds}
        if name not in found or found[name] is None:
            return None
        video, audio = found[name]
        return {"video": video, "audio": audio, "seconds": seconds}
    monkeypatch.setattr(iv, "_probe", probe)


# ── planning ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("size, box, want", [
    ((3840, 2160), (1920, 1080), (1920, 1080)),
    ((2844, 2160), (1920, 1080), (1422, 1080)),     # Trigun's opening: narrower than 16:9
    ((1920, 1440), (1920, 1080), (1440, 1080)),
    ((1280, 720), (1920, 1080), None),               # never enlarged
    ((1920, 1080), (1920, 1080), None),
    ((3840, 2160), None, None),                      # --max-size keep
    ((641, 361), (320, 180), (320, 180)),            # even sizes
])
def test_fit(size, box, want):
    assert iv._fit(*size, box) == want


def test_plan_copies_h264_and_reencodes_the_rest(pool, monkeypatch):
    cfg, pool_dir = pool
    for name in ("Bad Apple.mkv", "Song of Storms.mkv", "Overlord.mkv", "Ten Bit.mkv", "Outlaw Star.mkv",
                 "Surround.mkv", "Silent.mkv"):
        (pool_dir / name).write_bytes(MKV)
    (pool_dir / "Capcom.mp4").write_bytes(playable())
    _fake_probe(monkeypatch, {
        "Bad Apple.mkv": (AV1_4K, OPUS), "Song of Storms.mkv": (H264, OPUS), "Overlord.mkv": (HEVC10, OPUS),
        "Ten Bit.mkv": (H264_10, OPUS), "Outlaw Star.mkv": (AV1_4K, AAC), "Surround.mkv": (H264, OPUS_51),
        "Silent.mkv": (H264, None),
    })
    plans = {p.filename: p for p in iv.plan_conversions(cfg, "ffprobe", max_size=(1920, 1080))}
    assert "Capcom.mp4" not in plans                    # HyperSpin plays it
    bad_apple = plans["Bad Apple.mkv"]
    assert (bad_apple.output, bad_apple.picture, bad_apple.copy_picture, bad_apple.size) == \
        ("Bad Apple.mp4", "AV1 3840x2160", False, (1920, 1080))
    assert (bad_apple.sound, bad_apple.copy_sound, bad_apple.problem) == ("Opus", False, "an MKV (Matroska) file")
    assert plans["Song of Storms.mkv"].copy_picture and plans["Song of Storms.mkv"].size is None
    assert not plans["Overlord.mkv"].copy_picture and plans["Overlord.mkv"].size is None   # 1080p already
    assert not plans["Ten Bit.mkv"].copy_picture       # 10-bit H.264: HyperSpin can't
    assert plans["Outlaw Star.mkv"].copy_sound
    assert plans["Surround.mkv"].downmix
    assert plans["Silent.mkv"].copy_sound and plans["Silent.mkv"].sound == ""
    assert not any(p.blocked for p in plans.values())


def test_plan_leaves_out_what_it_cant_convert(pool, monkeypatch):
    cfg, pool_dir = pool
    for name in ("Broken.mkv", "Song.mkv", "Old.avi"):
        (pool_dir / name).write_bytes(MKV)
    _fake_probe(monkeypatch, {"Broken.mkv": None, "Song.mkv": (None, OPUS), "Old.avi": (H264, OPUS)})
    blocked = {p.filename: p.blocked for p in iv.plan_conversions(cfg, "ffprobe")}
    assert blocked == {
        "Broken.mkv": "ffprobe can't read it",
        "Old.avi": None,
        "Song.mkv": "it has no picture",
    }


def test_plan_keeps_the_name_of_an_mkv_named_mp4(pool, monkeypatch):
    # The cabinet's Intro.mp4 case: the MP4 takes the original's own name.
    cfg, pool_dir = pool
    (pool_dir / "Was An MKV.mp4").write_bytes(MKV)
    _fake_probe(monkeypatch, {"Was An MKV.mp4": (AV1_4K, OPUS)})
    (plan,) = iv.plan_conversions(cfg, "ffprobe")
    assert plan.output == "Was An MKV.mp4" and plan.blocked is None


def test_plan_named_videos(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    (pool_dir / "Capcom.mp4").write_bytes(playable())
    _fake_probe(monkeypatch, {"Bad Apple.mkv": (AV1_4K, OPUS)})
    plans = iv.plan_conversions(cfg, "ffprobe", ["bad apple.MKV", "Capcom.mp4", "Gone.mkv"])
    assert [(p.filename, p.blocked) for p in plans] == [
        ("Bad Apple.mkv", None),
        ("Capcom.mp4", "HyperSpin plays it already"),
        ("Gone.mkv", "not in the pool (enabled videos only)"),
    ]


# ── the ffmpeg command ────────────────────────────────────────────────────────

def test_command_copies_an_h264_picture():
    plan = iv.ConvertPlan("a.mkv", "x", output="a.mp4", copy_picture=True, sound="Opus")
    cmd = iv.convert_command("ffmpeg", Path("a.mkv"), Path("a.mp4.part"), plan)
    assert cmd[cmd.index("-map") + 1] == "0:V:0"          # not the cover art
    assert "0:a:0?" in cmd and "-sn" in cmd and cmd[cmd.index("-map_chapters") + 1] == "-1"
    assert cmd[cmd.index("-c:v") + 1] == "copy" and "-bsf:v" not in cmd and "libx264" not in cmd
    assert cmd[cmd.index("-c:a") + 1:cmd.index("-c:a") + 4] == ["aac", "-b:a", "256k"]
    assert cmd[-5:] == ["-movflags", "+faststart", "-f", "mp4", "a.mp4.part"]
    cleared = iv.convert_command("ffmpeg", Path("a.mkv"), Path("o"), plan, clear_flags=True)
    assert cleared[cleared.index("-bsf:v") + 1] == "h264_metadata=zero_new_constraint_set_flags=1"


def test_command_reencodes_and_fits_any_other_picture():
    plan = iv.ConvertPlan("a.mkv", "x", output="a.mp4", size=(1920, 1080), sound="AAC", copy_sound=True)
    cmd = iv.convert_command("ffmpeg", Path("a.mkv"), Path("o"), plan)
    assert cmd[cmd.index("-vf") + 1] == "scale=1920:1080:flags=lanczos"
    for setting in ("libx264", "slow", "16", "high", "yuv420p"):
        assert setting in cmd
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    downmix = iv.convert_command("ffmpeg", Path("a"), Path("o"),
                                 iv.ConvertPlan("a", "x", sound="Opus", downmix=True))
    assert "-vf" not in downmix and downmix[downmix.index("-ac") + 1] == "2"


# ── converting (ffmpeg faked) ─────────────────────────────────────────────────

def _fake_ffmpeg(monkeypatch, *outputs: bytes, fail: str = ""):
    """Each ffmpeg run writes the next of *outputs* to its output file."""
    calls = []

    def run(cmd, timeout, stopped=None):
        calls.append(cmd)
        if fail:
            return fail
        Path(cmd[-1]).write_bytes(outputs[min(len(calls), len(outputs)) - 1])
        return None
    monkeypatch.setattr(iv, "_run_ffmpeg", run)
    return calls


def test_ffmpeg_runs_at_normal_priority_without_a_window(monkeypatch):
    # Below normal, other work on the cabinet left ffmpeg a sixth of the processor.
    seen = {}
    real = subprocess.Popen

    def popen(cmd, **kwargs):
        seen.update(kwargs)
        return real(cmd, **kwargs)
    monkeypatch.setattr(iv.subprocess, "Popen", popen)
    assert iv._run_ffmpeg([sys.executable, "-c", ""], 600) is None
    assert seen["creationflags"] == iv._CREATE_NO_WINDOW


def _one_plan(cfg, monkeypatch, name="Bad Apple.mkv", found=(AV1_4K, OPUS)):
    _fake_probe(monkeypatch, {name: found})
    (plan,) = iv.plan_conversions(cfg, "ffprobe")
    return plan


def test_convert_puts_the_mp4_in_and_the_original_in_disabled(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    plan = _one_plan(cfg, monkeypatch)
    calls = _fake_ffmpeg(monkeypatch, playable(7))
    assert iv.convert_video(cfg, plan, "ffmpeg", "ffprobe") is None
    assert (pool_dir / "Bad Apple.mp4").read_bytes() == playable(7)
    assert (pool_dir / "Disabled" / "Bad Apple.mkv").read_bytes() == MKV
    assert sorted(p.name for p in pool_dir.iterdir()) == ["Bad Apple.mp4", "Disabled"]
    assert len(calls) == 1 and calls[0][-1].endswith(".part")
    # The swap now picks it.
    assert iv.swap_video(cfg).picked == "Bad Apple.mp4"


def test_convert_an_mkv_named_mp4_in_place(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Was An MKV.mp4").write_bytes(MKV)
    plan = _one_plan(cfg, monkeypatch, "Was An MKV.mp4")
    _fake_ffmpeg(monkeypatch, playable(3))
    assert iv.convert_video(cfg, plan, "ffmpeg", "ffprobe") is None
    assert (pool_dir / "Was An MKV.mp4").read_bytes() == playable(3)
    assert (pool_dir / "Disabled" / "Was An MKV.mp4").read_bytes() == MKV


@pytest.mark.parametrize("outputs, fail, seconds, why", [
    ((), "ffmpeg failed: Unknown encoder 'libx264'", 90.0, "ffmpeg failed: Unknown encoder 'libx264'"),
    ((MKV,), "", 90.0, "the MP4 ffmpeg made is an MKV (Matroska) file"),
    ((mp4(MAIN, kind=b"hvc1"),), "", 90.0, "the MP4 ffmpeg made is an MP4 with HEVC (H.265) video, not H.264"),
    ((playable(),), "", 60.0, "the MP4 ffmpeg made isn't as long as the original"),
], ids=["ffmpeg-fails", "not-mp4", "not-h264", "shorter"])
def test_convert_leaves_the_original_on_failure(pool, monkeypatch, outputs, fail, seconds, why):
    cfg, pool_dir = pool
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    plan = _one_plan(cfg, monkeypatch)
    _fake_ffmpeg(monkeypatch, *outputs, fail=fail)
    _fake_probe(monkeypatch, {"Bad Apple.mkv": (AV1_4K, OPUS)}, seconds=seconds)
    plan.seconds = 90.0
    assert iv.convert_video(cfg, plan, "ffmpeg", "ffprobe") == "not converted, left as it is: " + why
    assert [p.name for p in pool_dir.iterdir()] == ["Bad Apple.mkv"]      # no .part, nothing moved
    assert (pool_dir / "Bad Apple.mkv").read_bytes() == MKV


def test_convert_clears_the_flag_that_shows_a_copied_picture_black(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Song.mkv").write_bytes(MKV)
    plan = _one_plan(cfg, monkeypatch, "Song.mkv", (H264, OPUS))
    calls = _fake_ffmpeg(monkeypatch, mp4(MAIN | SET5), playable())
    assert iv.convert_video(cfg, plan, "ffmpeg", "ffprobe") is None
    assert len(calls) == 2 and "-bsf:v" not in calls[0] and "-bsf:v" in calls[1]
    assert (pool_dir / "Song.mp4").read_bytes() == playable()


def test_convert_says_where_the_files_are_when_a_move_fails(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    plan = _one_plan(cfg, monkeypatch)
    _fake_ffmpeg(monkeypatch, playable())

    def refuse(_src, _dst):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(iv.shutil, "move", refuse)
    why = iv.convert_video(cfg, plan, "ffmpeg", "ffprobe")
    assert why.startswith("Bad Apple.mp4 is in the pool, but the original couldn't move to Disabled\\: ")
    assert sorted(p.name for p in pool_dir.iterdir()) == ["Bad Apple.mkv", "Bad Apple.mp4", "Disabled"]


#: The CLI converting one video, with a made-up ffmpeg that writes its own
#: process number to the partial file and never ends.
_ENDLESS = """
import sys
from spindoctor import cli, config, introvideo as iv, media
cfg = config.Config()
cfg.intro_randomizer_dir = sys.argv[1]
cli._cfg = lambda *a, **k: cfg
media._find_ffmpeg = lambda *a: ("ffmpeg", "ffprobe")
iv.plan_conversions = lambda *a, **k: [iv.ConvertPlan("Bad Apple.mkv", "x", output="Bad Apple.mp4")]
writes = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
iv.convert_command = lambda _f, _s, part, _p, **k: [sys.executable, "-c", writes, str(part)]
cli.cli(["introvideo", "convert", "--apply", "--max-size", "keep"])
"""


def test_stop_ends_ffmpeg_and_removes_its_partial_file(pool):
    _cfg, pool_dir = pool
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    proc = subprocess.Popen([sys.executable, "-c", _ENDLESS, str(pool_dir)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    ffmpeg = 0
    try:
        until = time.monotonic() + 30
        while not ffmpeg:
            assert proc.poll() is None and time.monotonic() < until, proc.communicate()[0]
            time.sleep(0.05)
            ffmpeg = next((int(p.read_text() or 0) for p in pool_dir.glob("*.part")), 0)
        _runtime.stop_worker(proc, timeout=20)
        output = proc.communicate(timeout=20)[0].decode("utf-8", "replace")
        assert [p.name for p in pool_dir.iterdir()] == ["Bad Apple.mkv"]
        with pytest.raises(OSError):
            os.kill(ffmpeg, 9)
        assert proc.returncode == 1 and "Stopped." in output
    finally:
        for end in (proc.kill, lambda: ffmpeg and os.kill(ffmpeg, 9)):
            try:
                end()
            except OSError:
                pass


def test_only_partial_files_of_a_conversion_that_is_gone_are_removed(pool):
    cfg, pool_dir = pool
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    left = [f"Bad Apple.mp4.{os.getpid()}.part", "Downloading.mp4.part", "Bad Apple.mkv"]
    for name in [*left, f"Bad Apple.mp4.{ended.pid}.part"]:
        (pool_dir / name).write_bytes(b"x")
    assert iv.remove_leftovers(cfg) == [f"Bad Apple.mp4.{ended.pid}.part"]
    assert sorted(p.name for p in pool_dir.iterdir()) == sorted(left)


def test_a_blocked_plan_is_not_converted(pool):
    cfg, _pool_dir = pool
    plan = iv.ConvertPlan("a.mkv", "x", blocked="ffprobe can't read it")
    assert iv.convert_video(cfg, plan, "ffmpeg", "ffprobe") == "ffprobe can't read it"


def test_the_swap_never_picks_a_file_being_written(pool):
    cfg, pool_dir = pool
    (pool_dir / "Capcom.mp4").write_bytes(playable())
    (pool_dir / ("Bad Apple.mp4" + iv._PART_SUFFIX)).write_bytes(playable())
    assert [v.filename for v in iv.list_videos(cfg)] == ["Capcom.mp4"]


# ── the CLI ───────────────────────────────────────────────────────────────────

@pytest.fixture
def cabinet(tmp_path, monkeypatch, pool):
    home = tmp_path / "home"
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    monkeypatch.setattr(cli_mod, "console", Console(soft_wrap=True, width=1000))
    monkeypatch.setattr(media_mod, "_find_ffmpeg", lambda _hint="": ("ffmpeg", "ffprobe"))
    config_mod.reset_override_cache()
    config_mod.save_config(pool[0])
    yield pool
    config_mod.reset_override_cache()


def _run(*args: str, code: int = 0) -> str:
    result = CliRunner().invoke(cli, ["introvideo", "convert", *args])
    assert result.exit_code == code, result.output
    return " ".join(result.output.split())


def _cabinet_pool(pool_dir, monkeypatch):
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    (pool_dir / "Song of Storms.mkv").write_bytes(MKV)
    (pool_dir / "Capcom.mp4").write_bytes(playable())
    _fake_probe(monkeypatch, {"Bad Apple.mkv": (AV1_4K, OPUS), "Song of Storms.mkv": (H264, OPUS)}, seconds=90)


def test_cli_dry_run_says_what_it_would_do(cabinet, monkeypatch):
    _cfg, pool_dir = cabinet
    _cabinet_pool(pool_dir, monkeypatch)
    calls = _fake_ffmpeg(monkeypatch, playable())
    out = _run()
    assert ("Bad Apple.mkv → Bad Apple.mp4: picture AV1 3840x2160 re-encoded as H.264 1920x1080; "
            "sound Opus converted to AAC 256 kb/s") in out
    assert "Song of Storms.mkv → Song of Storms.mp4: picture H.264 1920x1080 copied as it is; sound Opus" in out
    assert ("2 video(s), 3 min in all: 1 keep their picture as it is (nothing lost); 1 have it re-encoded "
            "to H.264 at a quality that looks the same (CRF 16), fitted into 1920x1080 (the default).") in out
    assert "Re-run with --apply to convert." in out
    assert not calls and sorted(p.name for p in pool_dir.iterdir()) == \
        ["Bad Apple.mkv", "Capcom.mp4", "Song of Storms.mkv"]


def test_cli_fits_into_hyperspins_screen(cabinet, monkeypatch, tmp_path):
    cfg, pool_dir = cabinet
    _cabinet_pool(pool_dir, monkeypatch)
    hs = tmp_path / "HyperSpin"
    (hs / "Settings").mkdir(parents=True)
    (hs / "Settings" / "Settings.ini").write_text("[Resolution]\nWidth=1280\nHeight=720\n", encoding="utf-8")
    cfg.hyperspin_dir = str(hs)
    config_mod.save_config(cfg)
    out = _run("Bad Apple.mkv")
    assert "re-encoded as H.264 1280x720" in out and "fitted into 1280x720 (HyperSpin's screen)" in out
    assert "re-encoded as H.264, same size" in _run("Bad Apple.mkv", "--max-size", "keep")
    assert "1280x720" in _run("Bad Apple.mkv", "--max-size", "1280x720")
    assert "--max-size takes WIDTHxHEIGHT" in _run("--max-size", "big", code=2)


def test_cli_apply_converts(cabinet, monkeypatch):
    cfg, pool_dir = cabinet
    _cabinet_pool(pool_dir, monkeypatch)
    _fake_ffmpeg(monkeypatch, playable(5))
    out = _run("--apply")
    assert "(1/2) Converting Bad Apple.mkv" in out and "✓ Bad Apple.mp4" in out
    assert "Converted 2 of 2." in out
    assert sorted(p.name for p in pool_dir.iterdir()) == ["Bad Apple.mp4", "Capcom.mp4", "Disabled",
                                                          "Song of Storms.mp4"]
    assert all(v.problem is None for v in iv.list_videos(cfg) if v.enabled)
    assert "swap --apply" not in out                    # no target yet: nothing to say


def test_cli_apply_says_to_swap_an_unplayable_target(cabinet, monkeypatch):
    cfg, pool_dir = cabinet
    _cabinet_pool(pool_dir, monkeypatch)
    Path(cfg.intro_video_target).write_bytes(MKV)
    _fake_ffmpeg(monkeypatch, playable(5))
    out = _run("--apply")
    assert ("The intro HyperSpin plays now is still one it can't play: put one it plays in its place with "
            "spindoctor introvideo swap --apply") in out


def test_cli_length_unknown_still_converts(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Bad Apple.mkv").write_bytes(MKV)
    plan = _one_plan(cfg, monkeypatch)
    plan.seconds = 0.0                                  # ffprobe gave no length
    _fake_ffmpeg(monkeypatch, playable())
    assert iv.convert_video(cfg, plan, "ffmpeg", "ffprobe") is None


def test_cli_apply_reports_a_failure(cabinet, monkeypatch):
    _cfg, pool_dir = cabinet
    _cabinet_pool(pool_dir, monkeypatch)
    _fake_ffmpeg(monkeypatch, fail="ffmpeg failed: out of disk space")
    out = _run("--apply", code=1)
    assert "✗ not converted, left as it is: ffmpeg failed: out of disk space" in out
    assert "Converted 0 of 2." in out
    assert (pool_dir / "Bad Apple.mkv").exists()


def test_cli_nothing_to_convert(cabinet):
    _cfg, pool_dir = cabinet
    (pool_dir / "Capcom.mp4").write_bytes(playable())
    (pool_dir / "Neo Geo.flv").write_bytes(flv(MAIN))
    assert "Every enabled intro video plays in HyperSpin: nothing to convert." in _run("--apply")


def test_cli_needs_ffmpeg(cabinet, monkeypatch):
    monkeypatch.setattr(media_mod, "_find_ffmpeg", lambda _hint="": (None, None))
    assert "ffmpeg not found." in CliRunner().invoke(cli, ["introvideo", "convert"]).output


# ── the real ffmpeg ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tools():
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not (ffmpeg and ffprobe):
        pytest.skip("ffmpeg isn't installed")
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libx264" not in encoders:
        pytest.skip("this ffmpeg has no libx264")
    return ffmpeg, ffprobe, encoders


def _make(ffmpeg, out: Path, video: list, audio: list, size="640x360", cover: bool = True):
    """A 2-second clip like the cabinet's downloads: an MKV with cover art."""
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2", "-shortest"]
    if cover:
        jpg = out.with_suffix(".jpg")
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:size=320x180",
                        "-frames:v", "1", str(jpg)], check=True, capture_output=True)
        cmd += ["-attach", str(jpg), "-metadata:s:t", "mimetype=image/jpeg"]
    subprocess.run(cmd + ["-map", "0:v", "-map", "1:a", *video, *audio, str(out)],
                   check=True, capture_output=True)


def _frames_md5(ffmpeg, path: Path) -> list:
    """The MD5 of each decoded frame. framemd5 keeps each frame as it is,
    where md5 would make the frame rate constant and so could add or drop
    frames between an MKV's millisecond timestamps and an MP4's."""
    done = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-map", "0:V:0", "-f", "framemd5", "-"],
                          capture_output=True, text=True, check=True)
    return [line.rsplit(",", 1)[-1].strip() for line in done.stdout.splitlines()
            if line.strip() and not line.startswith("#")]


def _streams(ffprobe, path: Path) -> list:
    done = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_entries",
                           "stream=codec_type,codec_name,pix_fmt,width,height", str(path)],
                          capture_output=True, check=True)
    return [(s["codec_type"], s["codec_name"], s.get("pix_fmt"), s.get("width"), s.get("height"))
            for s in json.loads(done.stdout)["streams"]]


def test_real_h264_picture_is_copied_bit_for_bit(pool, tools):
    ffmpeg, ffprobe, encoders = tools
    if "libopus" not in encoders:
        pytest.skip("this ffmpeg has no libopus")
    cfg, pool_dir = pool
    source = pool_dir / "Song of Storms.mkv"
    _make(ffmpeg, source, ["-c:v", "libx264", "-pix_fmt", "yuv420p"], ["-c:a", "libopus"])
    before = _frames_md5(ffmpeg, source)
    (plan,) = iv.plan_conversions(cfg, ffprobe)
    assert plan.copy_picture and plan.picture == "H.264 640x360" and plan.sound == "Opus"
    assert iv.convert_video(cfg, plan, ffmpeg, ffprobe) is None
    out = pool_dir / "Song of Storms.mp4"
    assert iv.intro_problem(out) is None
    assert len(before) == 60 and _frames_md5(ffmpeg, out) == before     # nothing lost
    assert _streams(ffprobe, out) == [("video", "h264", "yuv420p", 640, 360), ("audio", "aac", None, None, None)]


@pytest.mark.parametrize("name, video, encoder", [
    ("Trigun.mkv", ["-c:v", "libvpx-vp9", "-b:v", "1M"], "libvpx-vp9"),
    ("Overlord.mkv", ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=none"],
     "libx265"),
])
def test_real_other_pictures_are_reencoded_and_fitted(pool, tools, name, video, encoder):
    ffmpeg, ffprobe, encoders = tools
    if encoder not in encoders or "libopus" not in encoders:
        pytest.skip(f"this ffmpeg has no {encoder} or libopus")
    cfg, pool_dir = pool
    _make(ffmpeg, pool_dir / name, video, ["-c:a", "libopus"])
    (plan,) = iv.plan_conversions(cfg, ffprobe, max_size=(320, 240))
    assert not plan.copy_picture and plan.size == (320, 180)
    assert iv.convert_video(cfg, plan, ffmpeg, ffprobe) is None
    out = pool_dir / plan.output
    assert iv.intro_problem(out) is None
    # The cover art is left out: one picture, 8-bit, fitted; the sound is AAC.
    assert _streams(ffprobe, out) == [("video", "h264", "yuv420p", 320, 180), ("audio", "aac", None, None, None)]
    assert (pool_dir / "Disabled" / name).exists()


def test_videos_of_one_name_each_get_their_own_mp4(pool, monkeypatch):
    """Only one was converted, and the others had to be renamed by hand first."""
    cfg, pool_dir = pool
    for name in ("Song.avi", "song.mkv", "Twice.mkv"):
        (pool_dir / name).write_bytes(MKV + name.encode())
    (pool_dir / "twice.mp4").write_bytes(playable())
    (pool_dir / "Disabled").mkdir()
    (pool_dir / "Disabled" / "Twice.mkv").write_bytes(b"another")
    _fake_probe(monkeypatch, {name: (H264, OPUS) for name in ("Song.avi", "song.mkv", "Twice.mkv")})
    _fake_ffmpeg(monkeypatch, playable(), playable(), playable())
    plans = iv.plan_conversions(cfg, "ffprobe")
    assert [(p.filename, p.output, p.original) for p in plans] == [
        ("Song.avi", "Song.mp4", "Song.avi"), ("song.mkv", "song_2.mp4", "song.mkv"),
        ("Twice.mkv", "Twice_2.mp4", "Twice_2.mkv")]
    assert [iv.convert_video(cfg, p, "ffmpeg", "ffprobe") for p in plans] == [None, None, None]
    assert (pool_dir / "Disabled" / "Twice.mkv").read_bytes() == b"another"
    assert (pool_dir / "Disabled" / "Twice_2.mkv").read_bytes() == MKV + b"Twice.mkv"
    assert sorted(p.name for p in pool_dir.iterdir() if p.is_file()) == [
        "Song.mp4", "Twice_2.mp4", "song_2.mp4", "twice.mp4"]


def test_convert_never_overwrites_an_mp4_that_came_since_the_plan(pool, monkeypatch):
    cfg, pool_dir = pool
    (pool_dir / "Song.mkv").write_bytes(MKV)
    _fake_probe(monkeypatch, {"Song.mkv": (H264, OPUS)})
    (plan,) = iv.plan_conversions(cfg, "ffprobe")

    def run(command, _timeout, _stopped=None):
        Path(command[-1]).write_bytes(playable())
        (pool_dir / "Song.mp4").write_bytes(b"copied in meanwhile")

    monkeypatch.setattr(iv, "_run_ffmpeg", run)
    assert "Song.mp4 is in the pool already" in iv.convert_video(cfg, plan, "ffmpeg", "ffprobe")
    assert (pool_dir / "Song.mp4").read_bytes() == b"copied in meanwhile"
    assert sorted(p.name for p in pool_dir.iterdir() if p.is_file()) == ["Song.mkv", "Song.mp4"]
