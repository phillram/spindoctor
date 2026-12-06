"""An HLS trailer is judged against the length its source lists.

Regression coverage for a real-cabinet run: `fetch-steam-media` downloaded a
Steam game's whole "Trailer EN", which Steam lists as 0:27 (the file was
27.0 s, with sound to the end), and SpinDoctor said "HLS output looks
truncated (27s — expected ≥30 s / 5 MB for a full trailer)" and advised a
re-run. The 30 s / 5 MB floor was applied whatever length Steam listed.
Now the listed length (the candidate's ``duration_secs``) is the yardstick
when it is known; the old floor applies only when it isn't.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

from spindoctor.config import Config
from spindoctor.media import MediaDownloader, _hls_truncation_warning, _probe_hls_duration

MB = 1_000_000


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe not installed")
@pytest.mark.parametrize("video_secs,audio_secs", [(4, 12), (12, 4)])
def test_one_complete_stream_does_not_hide_the_other_streams_truncation(tmp_path, video_secs, audio_secs):
    # HLS downloads mux separate video and audio renditions. The container
    # lasts 12 s even when one rendition stopped after its first 4 s.
    path = tmp_path / "partial.mp4"
    subprocess.run([
        shutil.which("ffmpeg"), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=s=160x120:r=5:d={video_secs}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={audio_secs}",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(path),
    ], check=True, capture_output=True, timeout=30)
    duration = _probe_hls_duration(path, shutil.which("ffprobe"))
    assert "looks truncated" in _hls_truncation_warning("game", path.stat().st_size, duration, "", 12.0)
    assert duration == pytest.approx(4.0, abs=0.1)


# ── _hls_truncation_warning ──────────────────────────────────────────────────


def test_whole_27s_trailer_listed_as_27s_is_not_truncated():
    assert _hls_truncation_warning("Doom 64", 9_193_947, 27.027, "", 27.0) == ""


def test_listed_length_means_a_small_file_is_not_judged_by_size():
    # A short trailer at a low quality is a small file; with its length read
    # back and matching the listing, the size floor must not flag it.
    assert _hls_truncation_warning("game", 2 * MB, 27.0, "", 27.0) == ""


def test_trailer_listed_1_minute_that_came_down_12s_is_truncated():
    warn = _hls_truncation_warning("game", 2 * MB, 12.0, "", 60.0)
    assert "looks truncated" in warn
    assert "12s" in warn and "listed as 1:00" in warn
    assert "expected ≥30 s" not in warn
    assert "2.0 MB" not in warn          # only the length is the reason


def test_listed_length_has_a_small_slack():
    # 60 s listed: up to 3 s short (5 %) is rounding, not truncation.
    assert _hls_truncation_warning("game", 20 * MB, 57.5, "", 60.0) == ""
    assert "looks truncated" in _hls_truncation_warning("game", 20 * MB, 56.0, "", 60.0)
    # Short trailers get at least 2 s.
    assert _hls_truncation_warning("game", 9 * MB, 25.5, "", 27.0) == ""
    assert "looks truncated" in _hls_truncation_warning("game", 9 * MB, 24.0, "", 27.0)


def test_no_listed_length_keeps_the_30s_5mb_floor():
    warn = _hls_truncation_warning("game", 9 * MB, 27.0, "")
    assert warn.startswith(
        "HLS output looks truncated (27s — expected ≥30 s / 5 MB for a full trailer).")
    assert "looks truncated (4.0 MB" in _hls_truncation_warning("game", 4 * MB, 79.9, "")
    assert _hls_truncation_warning("game", 50 * MB, 79.9, "") == ""
    # A listed length of 0 or None is "not known".
    assert "expected ≥30 s" in _hls_truncation_warning("game", 9 * MB, 27.0, "", 0.0)
    assert "expected ≥30 s" in _hls_truncation_warning("game", 9 * MB, 27.0, "", None)


def test_listed_length_without_ffprobe_scales_the_size_floor():
    # ffprobe couldn't read the length: the 5 MB floor is scaled to the
    # listed 27 s (4.5 MB), so a whole short trailer still passes ...
    assert _hls_truncation_warning("game", int(4.6 * MB), None, "", 27.0) == ""
    # ... and one far too small for it is still caught.
    warn = _hls_truncation_warning("game", 1 * MB, None, "", 27.0)
    assert "looks truncated (1.0 MB — the trailer is listed as 27s)" in warn
    # Listed 1:00 or longer: the full 5 MB floor, as before.
    assert "looks truncated" in _hls_truncation_warning("game", int(4.6 * MB), None, "", 60.0)


# ── download_to_path → _download_hls ─────────────────────────────────────────


class _FakeCompletedProcess:
    def __init__(self, returncode: int, stderr: bytes = b"", stdout: bytes = b""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


def _fake_hls(monkeypatch, size: int, probed: float) -> None:
    """ffmpeg writes a *size*-byte file that ffprobe reads back as *probed* s."""
    monkeypatch.setattr("spindoctor.media._find_ffmpeg",
                        lambda _: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))
    monkeypatch.setattr("spindoctor.media._pick_hls_variant",
                        lambda url, height, session: (url, None))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.truncate(size)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: probed)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_flags", lambda *a, **kw: (False, ""))


def _downloader(tmp_path: Path) -> MediaDownloader:
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path)
    cfg.ffmpeg_path = ""
    return MediaDownloader(cfg)


def test_download_to_path_passes_the_listed_length_to_the_check(tmp_path, monkeypatch):
    _fake_hls(monkeypatch, 9_193_947, 27.027)
    dl = _downloader(tmp_path)
    dest = dl.media_path("PC Games", "Doom 64", "video")

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Doom 64",
                            media_type="video", listed_secs=27.0)

    assert r.success and r.path is not None and r.path.exists()
    assert r.warning == ""
    assert r.duration_secs == 27.027


def test_download_to_path_short_of_listed_length_warns(tmp_path, monkeypatch):
    _fake_hls(monkeypatch, 2 * MB, 12.0)
    dl = _downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades",
                            media_type="video", listed_secs=60.0)

    assert r.success
    assert "looks truncated (12s — the trailer is listed as 1:00)" in r.warning


def test_download_to_path_without_listed_length_keeps_the_old_rule(tmp_path, monkeypatch):
    _fake_hls(monkeypatch, 9_193_947, 27.027)
    dl = _downloader(tmp_path)
    dest = dl.media_path("PC Games", "Doom 64", "video")

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Doom 64",
                            media_type="video")

    assert r.success
    assert "expected ≥30 s / 5 MB for a full trailer" in r.warning


def test_download_with_picker_passes_the_chosen_candidates_length(tmp_path, monkeypatch):
    from spindoctor.scraper import MediaCandidate

    _fake_hls(monkeypatch, 9_193_947, 27.027)
    dl = _downloader(tmp_path)
    dest = dl.media_path("PC Games", "Doom 64", "video")
    cand = MediaCandidate(url="https://cdn/master.m3u8", format="m3u8", duration_secs=27.0)

    r = dl.download_with_picker("Doom 64", "PC Games", "video", [cand], dest,
                                interactive=False)

    assert r.success and r.warning == ""


# ── fetch-steam-media ────────────────────────────────────────────────────────


def _fake_steam(monkeypatch, listed: float) -> None:
    from spindoctor.scraper import GameMetadata, MediaCandidate, SteamClient

    def fetch_by_app_id(self, app_id):
        return GameMetadata(name="DOOM 64", media_candidates={"video": [
            MediaCandidate(url="https://cdn/trailer/hls_264_master.m3u8", format="m3u8",
                           version="Trailer EN", duration_secs=listed),
        ]})

    monkeypatch.setattr(SteamClient, "fetch_by_app_id", fetch_by_app_id)


def _fetch_steam_video(tmp_path):
    from spindoctor.cli import cli
    from spindoctor.config import save_config

    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path / "hs")
    cfg.ffmpeg_path = ""
    save_config(cfg)
    return CliRunner().invoke(cli, [
        "fetch-steam-media", "-s", "Doom", "-g", "Doom 64", "--steam-id", "1148590",
        "--types", "video", "--video-index", "1", "--hls-quality", "720p", "--apply",
    ])


def test_fetch_steam_media_whole_short_trailer_gets_no_truncation_warning(
        tmp_path, config_home, monkeypatch):
    _fake_steam(monkeypatch, 27.0)
    _fake_hls(monkeypatch, 9_193_947, 27.027)

    result = _fetch_steam_video(tmp_path)

    out = unstyle(result.output)
    assert result.exit_code == 0, out
    assert "downloaded:" in out and "(9.2 MB, 0:27)" in out
    assert "looks truncated" not in out


def test_fetch_steam_media_still_warns_when_short_of_the_listed_length(
        tmp_path, config_home, monkeypatch):
    _fake_steam(monkeypatch, 60.0)
    _fake_hls(monkeypatch, 2 * MB, 12.0)

    result = _fetch_steam_video(tmp_path)

    out = unstyle(result.output)
    assert result.exit_code == 0, out
    assert "looks truncated (12s — the trailer is listed as 1:00)" in " ".join(out.split())
