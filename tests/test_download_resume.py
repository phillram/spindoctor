"""Resumable downloads + atomic rename behavior in MediaDownloader."""
from __future__ import annotations

from pathlib import Path
import hashlib
import json

import pytest

from spindoctor.config import Config
from spindoctor.media import MediaDownloader


class _FakeResp:
    def __init__(
        self,
        payload: bytes,
        status_code: int = 200,
        headers: dict | None = None,
    ):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"raise_for_status hit {self.status_code}")

    def iter_content(self, chunk_size: int = 8192):
        # Yield in two chunks to exercise the streaming write path.
        mid = len(self._payload) // 2
        if mid:
            yield self._payload[:mid]
        yield self._payload[mid:]

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _placeholder_bytes_pass_the_content_check(monkeypatch):
    """These tests stream placeholder bytes (``b"\\x89PNG fake-content"``), not
    media, to test resuming and renaming; the check that fails a download
    that isn't the media (tests/test_zero_byte_download.py) is off."""
    monkeypatch.setattr("spindoctor.media._wrong_reply", lambda *_: "")


def _make_downloader(tmp_path: Path) -> MediaDownloader:
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path)
    return MediaDownloader(cfg)


def _seed_partial(part: Path, data: bytes) -> None:
    part.write_bytes(data)
    part.with_name(part.name + ".json").write_text(json.dumps({
        "url_hash": hashlib.sha256(b"https://x/1942.png").hexdigest(),
    }), encoding="utf-8")


def test_successful_download_uses_part_then_atomic_rename(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    payload = b"\x89PNGfullbody"

    seen: dict = {}

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        seen["headers"] = headers
        return _FakeResp(payload, status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png")

    assert r.success and r.path is not None
    assert r.path.read_bytes() == payload
    # No headers passed when there's nothing to resume.
    assert seen["headers"] is None
    # No leftover .part file after success.
    assert not r.path.with_name(r.path.name + ".part").exists()


def test_resume_appends_partial_with_range_header(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    full = b"abcdefghijklmnopqrstuvwxyz"
    prefix, suffix = full[:10], full[10:]

    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    _seed_partial(part, prefix)

    seen: dict = {}

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        seen["headers"] = headers
        return _FakeResp(suffix, status_code=206, headers={"Content-Range": "bytes 10-25/26"})

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png")

    assert r.success
    assert seen["headers"] == {"Range": "bytes=10-"}
    assert r.path is not None and r.path.read_bytes() == full
    assert not part.exists()


def test_server_ignores_range_returns_200_truncates_partial(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    full = b"FULL-CONTENT-FROM-START"

    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    _seed_partial(part, b"stale-junk")

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        # Server received Range but chose to send the whole file.
        assert headers == {"Range": "bytes=10-"}
        return _FakeResp(full, status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png")

    assert r.success and r.path is not None
    assert r.path.read_bytes() == full
    assert not part.exists()


def test_416_drops_partial_and_restarts(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    full = b"fresh-bytes"

    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    _seed_partial(part, b"way-too-many-bytes-for-server")

    calls = {"n": 0}

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 1:
            assert "Range" in (headers or {})
            return _FakeResp(b"", status_code=416)
        # Second attempt: no partial → no Range header.
        assert headers is None
        return _FakeResp(full, status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png", max_retries=3)

    assert r.success and r.path is not None
    assert r.path.read_bytes() == full
    assert calls["n"] == 2
    assert not part.exists()


def test_http_404_fails_immediately_without_retry(tmp_path, monkeypatch):
    """Non-retriable HTTP errors (404, 403, 500, etc.) must fail on the first
    attempt, not be retried max_retries times.  The comment in the download
    loop says 'Other 4xx/5xx fail fast' — this test pins that contract.

    Previously requests.HTTPError (from raise_for_status) was caught by the
    broader requests.RequestException handler and retried, wasting seconds per
    miss on every absent media URL."""
    import requests as req_lib

    dl = _make_downloader(tmp_path)
    calls: dict = {"n": 0}

    class _Resp404(_FakeResp):
        def raise_for_status(self):
            raise req_lib.HTTPError(response=self)  # type: ignore[arg-type]

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        calls["n"] += 1
        return _Resp404(b"", status_code=404)

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png", max_retries=3)

    assert not r.success
    assert calls["n"] == 1, (
        f"expected exactly 1 attempt for a 404, got {calls['n']} — "
        "HTTPError was being retried as a RequestException"
    )


def test_network_failure_preserves_part_for_next_run(tmp_path, monkeypatch):
    import requests

    dl = _make_downloader(tmp_path)

    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    _seed_partial(part, b"already-downloaded-prefix")

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(dl._session, "get", fake_get)
    monkeypatch.setattr("spindoctor.media.time.sleep", lambda *_: None)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png", max_retries=2)

    assert not r.success
    # Partial preserved so the next run can pick up where we left off.
    assert part.exists() and part.read_bytes() == b"already-downloaded-prefix"
    assert not dest.exists()


def test_overwrite_drops_stale_partial(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    full = b"clean-rebuild"

    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(b"stale-from-old-run")

    seen: dict = {}

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        seen["headers"] = headers
        return _FakeResp(full, status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download(
        "1942", "MAME", "wheel", "https://x/1942.png", overwrite=True,
    )

    assert r.success and r.path is not None
    assert r.path.read_bytes() == full
    # overwrite=True wipes the stale .part before the request, so no Range header.
    assert seen["headers"] is None
    assert not part.exists()


def test_existing_complete_file_is_skipped_without_network(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"already here")

    def fake_get(*_a, **_kw):
        pytest.fail("network should not be hit when destination already exists")

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png")
    assert r.success and r.skipped
    assert r.path == dest


# ─── URL extension handling ──────────────────────────────────────────────────


def test_php_url_does_not_rename_destination(tmp_path, monkeypatch):
    """ScreenScraper serves all media via mediaJeu.php — the .php suffix must
    not override the destination extension (.png, .mp4, etc.)."""
    dl = _make_downloader(tmp_path)
    payload = b"\x89PNG fake-png-body"

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload)

    monkeypatch.setattr(dl._session, "get", fake_get)

    r = dl.download("1942", "MAME", "wheel",
                    "https://www.screenscraper.fr/api2/mediaJeu.php?devid=x&media=wheel")
    assert r.success and r.path is not None
    assert r.path.suffix == ".png", f"expected .png, got {r.path.suffix}"
    assert r.path.read_bytes() == payload


def test_url_extension_does_not_override_destination(tmp_path, monkeypatch):
    """The URL's file extension must never override the destination extension.

    HyperSpin locates media by exact filename (GameName.png, GameName.mp4,
    etc.).  If the CDN serves a JPEG at a .jpg URL but the slot expects .png,
    saving as .jpg means HyperSpin silently ignores the file.  The downloader
    must always honor the path returned by media_path(), regardless of what
    the URL path ends with.  Regression guard: the old _MEDIA_EXTS override
    block was removed in PR #350 for this reason.
    """
    dl = _make_downloader(tmp_path)
    payload = b"\xff\xd8\xff fake-jpeg-body"

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload)

    monkeypatch.setattr(dl._session, "get", fake_get)

    # URL says .jpg; slot expects .png — destination must stay .png
    r = dl.download("1942", "MAME", "wheel",
                    "https://cdn.example.com/media/1942.jpg")
    assert r.success and r.path is not None
    assert r.path.suffix == ".png", (
        f"URL extension overrode destination — got {r.path.suffix}, expected .png. "
        "The _MEDIA_EXTS override block must not be re-introduced."
    )


# ─── atomic-write fault injection ────────────────────────────────────────────


def test_os_replace_failure_preserves_existing_destination(tmp_path, monkeypatch):
    """If `os.replace(part, dest)` raises (disk full, antivirus lock, etc.)
    a pre-existing destination must remain bit-identical.

    Pins the atomic-write contract: SpinDoctor must never corrupt a real
    file with a half-written replacement. The `.part` sidecar is allowed
    to remain on disk — that's how resumable downloads work — but `dest`
    must be intact.
    """
    import os as _os

    dl = _make_downloader(tmp_path)
    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    original = b"original-bytes-do-not-touch"
    dest.write_bytes(original)

    payload = b"replacement-payload"

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload, status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)

    # Surgical fault injection: only fail the rename targeting *our* dest.
    real_replace = _os.replace

    def boom(src, dst, *a, **kw):
        if str(dst) == str(dest):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(_os, "replace", boom)

    # The download must complete with `overwrite=True` (default `False`
    # short-circuits before fetching since `dest` exists).
    r = dl.download(
        "1942", "MAME", "wheel", "https://x/1942.png", overwrite=True,
    )

    # The destination is the load-bearing assertion: under no
    # circumstances does an exception during the atomic swap corrupt
    # the file the user already had.
    assert dest.read_bytes() == original
    # And the failure surfaces as a non-success DownloadResult — not a
    # silent partial swallow — that says this PC is what stopped it.
    assert r.success is False and r.not_saved


def test_retry_after_http_date_falls_back_to_backoff(tmp_path, monkeypatch):
    """A Retry-After header in HTTP-date format ('Wed, 21 Oct 2015 07:28:00 GMT')
    must not crash with ValueError.  float() on a date string raises ValueError;
    the fixed code catches it and falls back to the current backoff value."""
    dl = _make_downloader(tmp_path)
    calls: dict = {"n": 0}
    slept: list = []

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResp(
                b"",
                status_code=429,
                headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},
            )
        return _FakeResp(b"real-content", status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)
    monkeypatch.setattr("spindoctor.media.time.sleep", lambda t: slept.append(t))

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png", max_retries=3)

    assert r.success, f"expected success; got: {r}"
    assert calls["n"] == 2
    # Fell back to backoff (1.0 on first retry), not an HTTP-date string.
    assert slept and isinstance(slept[0], float) and slept[0] <= 30.0


def test_os_replace_failure_when_dest_absent_leaves_no_dest(tmp_path, monkeypatch):
    """The other half of the atomic-write contract: a failed swap must
    not leave a partially-written file *appearing* at `dest` (which would
    fool a subsequent skip-if-exists check on the next run)."""
    import os as _os

    dl = _make_downloader(tmp_path)
    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # No pre-existing dest.

    payload = b"partial-replacement"

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload, status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)

    def boom(src, dst, *a, **kw):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(_os, "replace", boom)

    r = dl.download(
        "1942", "MAME", "wheel", "https://x/1942.png", overwrite=False,
    )
    assert not dest.exists()
    assert r.success is False


# ─── extension normalization + PNG conversion ─────────────────────────────────


def test_uppercase_dest_extension_normalized_to_lowercase(tmp_path, monkeypatch):
    """A destination path with an uppercase extension (e.g. .PNG) must be
    normalized to lowercase before the file is written.  HyperSpin filename
    lookups are case-sensitive on Linux and the canonical extension is .png.
    """
    from pathlib import Path as _Path
    dl = _make_downloader(tmp_path)
    payload = b"\x89PNG fake-content"
    dest = _Path(str(tmp_path / "Media" / "MAME" / "Images" / "Wheel" / "1942.PNG"))

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload)

    monkeypatch.setattr(dl._session, "get", fake_get)
    # Monkeypatch _convert_to_png_inplace to a no-op so we're only testing
    # the extension normalization, not the conversion.
    monkeypatch.setattr("spindoctor.media._convert_to_png_inplace", lambda _p: None)

    r = dl.download_to_path(dest, "https://cdn/img.png", label="1942", media_type="wheel")
    assert r.success and r.path is not None
    assert r.path.suffix == ".png", f"expected .png, got {r.path.suffix}"
    assert r.path.name == "1942.png"


def test_convert_to_png_inplace_called_after_png_download(tmp_path, monkeypatch):
    """_convert_to_png_inplace must be called after a successful download to a
    .png destination.  This is what converts Steam's JPEG bytes to real PNG.
    """
    dl = _make_downloader(tmp_path)
    payload = b"\xff\xd8\xff fake-jpeg"

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload)

    monkeypatch.setattr(dl._session, "get", fake_get)

    called_with: list = []
    monkeypatch.setattr(
        "spindoctor.media._convert_to_png_inplace",
        lambda p: called_with.append(p),
    )

    r = dl.download("1942", "MAME", "wheel", "https://cdn/1942.jpg")
    assert r.success and r.path is not None
    assert r.path.suffix == ".png"
    assert len(called_with) == 1, "expected _convert_to_png_inplace to be called once"
    assert called_with[0] == r.path


def test_convert_to_png_inplace_not_called_for_non_png_dest(tmp_path, monkeypatch):
    """_convert_to_png_inplace must NOT be called for non-.png destinations
    (e.g. video slots that land as .mp4).
    """
    dl = _make_downloader(tmp_path)
    payload = b"fake-video-bytes"

    def fake_get(url, timeout=30, stream=True, headers=None):  # noqa: ARG001
        return _FakeResp(payload)

    monkeypatch.setattr(dl._session, "get", fake_get)

    called: list = []
    monkeypatch.setattr(
        "spindoctor.media._convert_to_png_inplace",
        lambda p: called.append(p),
    )

    r = dl.download("1942", "MAME", "video", "https://cdn/1942.mp4")
    assert r.success
    assert not called, "_convert_to_png_inplace must not be called for .mp4 dest"


# ─── _download_hls ────────────────────────────────────────────────────────────


class _FakeCompletedProcess:
    """Minimal subprocess.CompletedProcess stand-in."""
    def __init__(self, returncode: int, stderr: bytes = b"", stdout: bytes = b""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


def _fake_ffmpeg_output(path: Path, size: int) -> None:
    """Create a *size*-byte file without writing the bytes.

    The HLS path only inspects ``stat().st_size``; extending with truncate()
    keeps realistic trailer sizes while avoiding ~50 MB of disk I/O per test.
    """
    with open(path, "wb") as fh:
        fh.truncate(size)


class _OfflineSession:
    """Session whose GETs fail, so _pick_hls_variant falls back to the master URL."""

    def get(self, url, **_kwargs):
        import requests
        raise requests.ConnectionError(f"offline test session: {url}")


def _hls_downloader(tmp_path: Path) -> "MediaDownloader":
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path)
    cfg.ffmpeg_path = ""
    dl = MediaDownloader(cfg)
    dl._session = _OfflineSession()
    return dl


def test_download_hls_happy_path(tmp_path, monkeypatch):
    """ffmpeg exits 0 and writes a full-length, non-empty tmp file → renamed to
    dest: success with no warning, size/duration recorded on the result, and no
    lingering ._hlstmp.mp4 temp file."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg",
                        lambda _: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)  # 50 MB — realistic full trailer
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    # ffprobe: report full-length duration so no truncation warning fires.
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)
    # Audio fix is tested separately; suppress it here so this test stays focused on
    # download mechanics and is not coupled to ffprobe availability in the mock.
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert r.success
    assert not r.warning, f"no warning expected for full-length trailer, got: {r.warning}"
    assert r.path is not None and r.path.exists()
    assert r.path.suffix == ".mp4"
    # Size and probed duration are recorded on the result.
    assert r.file_size_bytes == 50_000_000
    assert r.duration_secs == 79.9
    # The ._hlstmp.mp4 temp file must not linger after a successful download.
    tmp_files = list(dest.parent.glob("*._hlstmp.mp4"))
    assert not tmp_files, f"tmp file lingered after success: {tmp_files}"


def test_download_hls_uses_correct_ffmpeg_args(tmp_path, monkeypatch):
    """The ffmpeg invocation must use -c copy (stream-copy, no re-encode) with
    -protocol_whitelist and -movflags +faststart.  -c:a aac must NOT be present
    (re-encoding introduced timestamp discontinuities that caused early abort).
    -bsf:a aac_adtstoasc must NOT be present (corrupts fMP4/CMAF audio).
    """
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    captured: dict = {}

    def fake_run(cmd, capture_output, timeout):
        captured["cmd"] = cmd
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)
    dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    cmd = captured["cmd"]
    assert "-protocol_whitelist" in cmd
    assert "file,http,https,tcp,tls,crypto" in cmd
    assert "-c" in cmd and cmd[cmd.index("-c") + 1] == "copy", (
        "-c copy required: stream-copy avoids audio re-encode timestamp issues"
    )
    assert "-movflags" in cmd and "+faststart" in cmd
    assert "-c:a" not in cmd, "-c:a aac must not be present: caused HLS truncation"
    assert "-bsf:a" not in cmd, (
        "-bsf:a aac_adtstoasc must not be present: it corrupts fMP4/CMAF HLS audio"
    )


# ── _pick_hls_variant audio-rendition parsing ─────────────────────────────────

_STEAM_MASTER_WITH_AUDIO = """\
#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="audio_0",DEFAULT=YES,URI="https://cdn/audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"
https://cdn/1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"
https://cdn/720p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"
https://cdn/480p.m3u8
"""

_STEAM_MASTER_NO_AUDIO = """\
#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
https://cdn/1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720
https://cdn/720p.m3u8
"""


def _make_session(text: str):
    """Return a minimal requests-session stub that returns *text* for any GET."""
    class _Resp:
        def raise_for_status(self): pass
        @property
        def text(self): return text
    class _Session:
        def get(self, url, timeout=15): return _Resp()
    return _Session()


def test_pick_hls_variant_returns_audio_url():
    """EXT-X-MEDIA TYPE=AUDIO URI must be returned alongside the video variant URL."""
    from spindoctor.media import _pick_hls_variant
    video_url, audio_url = _pick_hls_variant(
        "https://cdn/master.m3u8", 720, _make_session(_STEAM_MASTER_WITH_AUDIO)
    )
    assert video_url == "https://cdn/720p.m3u8", f"wrong video variant: {video_url}"
    assert audio_url == "https://cdn/audio.m3u8", f"audio URL not extracted: {audio_url}"


def test_pick_hls_variant_no_audio_rendition():
    """Masters without EXT-X-MEDIA TYPE=AUDIO must return None for the audio URL."""
    from spindoctor.media import _pick_hls_variant
    video_url, audio_url = _pick_hls_variant(
        "https://cdn/master.m3u8", 720, _make_session(_STEAM_MASTER_NO_AUDIO)
    )
    assert video_url == "https://cdn/720p.m3u8"
    assert audio_url is None


@pytest.mark.parametrize("uri,expected", [
    ("/streams/play.m3u8", "https://cdn/streams/play.m3u8"),
    ("//other/streams/play.m3u8", "https://other/streams/play.m3u8"),
    ("../play.m3u8", "https://cdn/play.m3u8"),
    ("?quality=720", "https://cdn/trailer/master.m3u8?quality=720"),
])
def test_hls_variant_resolves_standard_uri_references(uri, expected):
    from spindoctor.media import _pick_hls_variant
    master = (
        f'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="{uri}"\n'
        f"#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n{uri}\n"
    )
    assert _pick_hls_variant(
        "https://cdn/trailer/master.m3u8?token=old", 720, _make_session(master),
    ) == (expected, expected)


def test_pick_hls_variant_error_returns_master_and_none():
    """Any network/parse error must fall back to (master_url, None)."""
    from spindoctor.media import _pick_hls_variant
    class _FailSession:
        def get(self, *a, **kw): raise OSError("network error")
    video_url, audio_url = _pick_hls_variant(
        "https://cdn/master.m3u8", 720, _FailSession()
    )
    assert video_url == "https://cdn/master.m3u8"
    assert audio_url is None


def test_download_hls_passes_audio_url_to_ffmpeg(tmp_path, monkeypatch):
    """When quality is selected and the master has an audio rendition, ffmpeg must
    receive a second -i with the audio URL and explicit -map directives so the
    audio track is included in the output (Steam video-only variants have no audio).
    When audio pre-download fails (returns None), the HLS URL is used directly and
    protocol_whitelist is applied before BOTH -i inputs."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg",
                        lambda _: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))
    monkeypatch.setattr(
        "spindoctor.media._pick_hls_variant",
        lambda url, h, sess: ("https://cdn/720p.m3u8", "https://cdn/audio.m3u8"),
    )
    # Simulate pre-download failure so the URL is passed to ffmpeg directly.
    monkeypatch.setattr(
        "spindoctor.media._download_hls_audio_to_file",
        lambda *a, **kw: None,
    )

    captured: dict = {}

    def fake_run(cmd, capture_output, timeout):
        captured["cmd"] = cmd
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades",
                            media_type="video", hls_max_height=720)

    assert r.success
    cmd = captured["cmd"]
    assert cmd.count("-i") == 2, "expected two -i inputs (video variant + audio rendition)"
    assert "https://cdn/720p.m3u8" in cmd
    assert "https://cdn/audio.m3u8" in cmd
    assert "-map" in cmd
    assert "0:v:0" in cmd
    assert "1:a:0" in cmd
    # protocol_whitelist must appear before each -i so old ffmpeg can fetch https
    # segments for both the video variant and the audio rendition playlists.
    pw_indices = [i for i, tok in enumerate(cmd) if tok == "-protocol_whitelist"]
    i_indices = [i for i, tok in enumerate(cmd) if tok == "-i"]
    assert len(pw_indices) == 2, f"expected 2 -protocol_whitelist flags, got {pw_indices}"
    assert pw_indices[0] < i_indices[0], "-protocol_whitelist must precede first -i"
    assert pw_indices[1] < i_indices[1], "-protocol_whitelist must precede second -i"


def test_download_hls_no_audio_url_uses_single_input(tmp_path, monkeypatch):
    """When no audio rendition is found (or no quality selection), ffmpeg uses a
    single -i so it handles the master playlist's rendition groups itself."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))
    monkeypatch.setattr(
        "spindoctor.media._pick_hls_variant",
        lambda url, h, sess: ("https://cdn/720p.m3u8", None),
    )

    captured: dict = {}

    def fake_run(cmd, capture_output, timeout):
        captured["cmd"] = cmd
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades",
                            media_type="video", hls_max_height=720)

    assert r.success
    cmd = captured["cmd"]
    assert cmd.count("-i") == 1, "single -i expected when no separate audio rendition"
    assert "-map" not in cmd


def test_download_hls_small_output_sets_warning(tmp_path, monkeypatch):
    """A 2 MB output file (the known real-world truncated-trailer size) must succeed
    but set result.warning so the CLI can surface it to the user."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 2_000_000)  # 2 MB — matches real truncated-trailer size
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video",
                            overwrite=True)

    assert r.success
    assert r.warning, "warning must be set for 2 MB HLS output"
    assert "truncated" in r.warning.lower()


def test_download_hls_short_duration_sets_warning(tmp_path, monkeypatch):
    """A large file but short duration (< 30 s per ffprobe) must also set result.warning.
    This catches the case where bitrate is very high but the clip is still truncated."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg",
                        lambda _: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        # Large file (>5 MB) so only the duration check triggers the warning.
        _fake_ffmpeg_output(tmp, 10_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    # ffprobe returns 3 seconds — clearly a truncated clip.
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 3.0)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video",
                            overwrite=True)

    assert r.success
    assert r.warning, "warning must be set when ffprobe reports < 30 s duration"
    assert "truncated" in r.warning.lower()


def test_download_hls_no_ffmpeg_returns_error(tmp_path, monkeypatch):
    """When ffmpeg is not installed, return a clear error (not an exception)."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: (None, None))

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert not r.success
    assert "ffmpeg" in r.error.lower()
    assert not dest.exists()


def test_download_hls_ffmpeg_nonzero_rc_returns_error(tmp_path, monkeypatch):
    """Non-zero ffmpeg exit code → failure; temp file is cleaned up."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(b"partial")
        return _FakeCompletedProcess(1, stderr=b"error: stream not found")

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert not r.success
    assert "rc=1" in r.error
    assert not dest.exists()
    # Temp file must be cleaned up by the finally block.
    tmp_path_glob = list(dest.parent.glob("*._hlstmp.mp4"))
    assert not tmp_path_glob, f"tmp file not cleaned up: {tmp_path_glob}"


def test_download_hls_empty_tmp_file_returns_error(tmp_path, monkeypatch):
    """ffmpeg exits 0 but writes an empty file → failure (not silent success)."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(b"")
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert not r.success
    assert not dest.exists()


def test_download_hls_timeout_returns_error(tmp_path, monkeypatch):
    """subprocess.TimeoutExpired → failure with a timeout message."""
    import subprocess

    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(cmd, capture_output, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert not r.success
    assert "timed out" in r.error.lower()
    assert not dest.exists()


def test_download_hls_skips_when_dest_exists_no_overwrite(tmp_path, monkeypatch):
    """If the destination already exists and overwrite=False, skip without calling ffmpeg."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"existing-video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(*_a, **_kw):
        pytest.fail("ffmpeg must not be called when dest exists and overwrite=False")

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades",
                            media_type="video", overwrite=False)

    assert r.success and r.skipped
    assert dest.read_bytes() == b"existing-video"


def test_download_hls_audio_fix_is_applied(tmp_path, monkeypatch):
    """_maybe_fix_video_audio must be called after a successful HLS download so that
    non-AAC audio streams are re-encoded in a separate pass (the in-mux -c:a aac approach
    caused timestamp discontinuities and early abort; post-processing avoids that)."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)

    called_with: dict = {}

    def fake_fix(path, media_type, ffmpeg_hint=""):
        called_with["path"] = path
        called_with["media_type"] = media_type
        return None

    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", fake_fix)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert r.success
    assert "path" in called_with, "_maybe_fix_video_audio was not called after HLS download"
    assert called_with["media_type"] == "video"


def test_download_hls_audio_warn_surfaces_in_result(tmp_path, monkeypatch):
    """When _maybe_fix_video_audio returns a warning (e.g. ffmpeg unavailable), it must
    appear in result.warning so the user is informed the audio may be silent."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg", lambda _: ("/usr/bin/ffmpeg", None))

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)
    monkeypatch.setattr(
        "spindoctor.media._maybe_fix_video_audio",
        lambda *a, **kw: "audio re-encode failed — video may be silent",
    )

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades", media_type="video")

    assert r.success
    assert r.warning
    assert "silent" in r.warning.lower()


def test_download_hls_best_quality_uses_explicit_variant(tmp_path, monkeypatch):
    """Even when no hls_max_height cap is set ('best quality'), _pick_hls_variant
    must be called with a large sentinel so SpinDoctor selects the variant URL
    explicitly rather than letting ffmpeg pick from the master.  ffmpeg's internal
    selection chooses the highest-bandwidth CMAF variant which older Windows ffmpeg
    versions truncate to ~9 s; explicit selection reliably picks a usable stream."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Hades", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg",
                        lambda _: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))

    calls: dict = {}

    def fake_pick(url, max_height, sess):
        calls["max_height"] = max_height
        return (url, None)

    monkeypatch.setattr("spindoctor.media._pick_hls_variant", fake_pick)

    def fake_run(cmd, capture_output, timeout):
        tmp = Path(cmd[-1])
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(tmp, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 79.9)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)

    dl.download_to_path(dest, "https://cdn/master.m3u8", label="Hades",
                        media_type="video", hls_max_height=None)

    assert "max_height" in calls, "_pick_hls_variant was not called for best-quality download"
    assert calls["max_height"] == 9999, (
        f"expected sentinel 9999 for best-quality, got {calls['max_height']}"
    )


# ── _download_hls_audio_to_file ───────────────────────────────────────────────

_AUDIO_PLAYLIST = """\
#EXTM3U
#EXT-X-VERSION:7
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-TARGETDURATION:3
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-MAP:URI="dash_h264/init-stream4.m4s"
#EXTINF:3
dash_h264/chunk-stream4-00001.m4s
#EXTINF:3
dash_h264/chunk-stream4-00002.m4s
#EXTINF:0.8
dash_h264/chunk-stream4-00003.m4s
#EXT-X-ENDLIST
"""


class _MockSession:
    """Requests session stub that serves preset responses by URL."""

    def __init__(self, responses: dict[str, bytes]):
        self._resp = responses

    def get(self, url, timeout=15):
        class _R:
            def __init__(self, body: bytes):
                self.content = body
                self.text = body.decode("utf-8", errors="replace")
            def raise_for_status(self): pass
        return _R(self._resp.get(url, b""))


def test_download_hls_audio_to_file_happy_path(tmp_path):
    """init segment + all chunk segments are written to tmp_path in order."""
    from spindoctor.media import _download_hls_audio_to_file

    base = "https://cdn/trailers/1234"
    playlist_url = f"{base}/hls_audio.m3u8"
    init_data = b"INIT"
    chunk1 = b"CHUNK1"
    chunk2 = b"CHUNK2"
    chunk3 = b"CHUNK3"

    session = _MockSession({
        playlist_url: _AUDIO_PLAYLIST.encode(),
        f"{base}/dash_h264/init-stream4.m4s": init_data,
        f"{base}/dash_h264/chunk-stream4-00001.m4s": chunk1,
        f"{base}/dash_h264/chunk-stream4-00002.m4s": chunk2,
        f"{base}/dash_h264/chunk-stream4-00003.m4s": chunk3,
    })

    out = tmp_path / "audio._audiotmp.mp4"
    result = _download_hls_audio_to_file(playlist_url, session, out)

    assert result == str(out), "must return path to written file on success"
    assert out.exists()
    assert out.read_bytes() == init_data + chunk1 + chunk2 + chunk3


def test_download_hls_audio_to_file_no_init_segment(tmp_path):
    """Playlists without EXT-X-MAP still write all chunk data."""
    from spindoctor.media import _download_hls_audio_to_file

    playlist_no_map = """\
#EXTM3U
#EXTINF:3
chunk-00001.aac
#EXTINF:3
chunk-00002.aac
#EXT-X-ENDLIST
"""
    base = "https://cdn/ts"
    url = f"{base}/audio.m3u8"
    session = _MockSession({
        url: playlist_no_map.encode(),
        f"{base}/chunk-00001.aac": b"AAC1",
        f"{base}/chunk-00002.aac": b"AAC2",
    })

    out = tmp_path / "audio._audiotmp.mp4"
    result = _download_hls_audio_to_file(url, session, out)

    assert result == str(out)
    assert out.read_bytes() == b"AAC1" + b"AAC2"


def test_hls_audio_resolves_root_and_network_relative_segments(tmp_path):
    from spindoctor.media import _download_hls_audio_to_file
    playlist = "https://cdn/trailer/audio.m3u8"
    session = _MockSession({
        playlist: b'#EXTM3U\n#EXT-X-MAP:URI="/init.m4s"\n#EXTINF:3\n//other/chunk.m4s\n',
        "https://cdn/init.m4s": b"INIT",
        "https://other/chunk.m4s": b"AUDIO",
    })
    out = tmp_path / "audio.mp4"
    assert _download_hls_audio_to_file(playlist, session, out) == str(out)
    assert out.read_bytes() == b"INITAUDIO"


def test_download_hls_audio_to_file_network_error_returns_none(tmp_path):
    """Any network failure must return None (caller falls back to URL)."""
    from spindoctor.media import _download_hls_audio_to_file

    class _FailSession:
        def get(self, *a, **kw): raise OSError("timeout")

    out = tmp_path / "audio._audiotmp.mp4"
    result = _download_hls_audio_to_file("https://cdn/audio.m3u8", _FailSession(), out)

    assert result is None
    assert not out.exists(), "partial file must be cleaned up on failure"


def test_download_hls_audio_pre_download_used_as_ffmpeg_input(tmp_path, monkeypatch):
    """When audio pre-download succeeds, ffmpeg receives a local file path (not the
    HLS URL) as its second -i, bypassing the HLS demuxer for the audio track."""
    dl = _hls_downloader(tmp_path)
    dest = dl.media_path("PC Games", "Arzette", "video")

    monkeypatch.setattr("spindoctor.media._find_ffmpeg",
                        lambda _: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))
    monkeypatch.setattr(
        "spindoctor.media._pick_hls_variant",
        lambda url, h, sess: ("https://cdn/480p.m3u8", "https://cdn/audio.m3u8"),
    )

    pre_download_path = str(tmp_path / "Arzette._audiotmp.mp4")

    monkeypatch.setattr(
        "spindoctor.media._download_hls_audio_to_file",
        lambda audio_url, session, tmp: pre_download_path,
    )

    captured: dict = {}

    def fake_run(cmd, capture_output, timeout):
        captured["cmd"] = cmd
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        _fake_ffmpeg_output(out, 50_000_000)
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("spindoctor.media.subprocess.run", fake_run)
    monkeypatch.setattr("spindoctor.media._probe_hls_duration", lambda path, fp: 72.8)
    monkeypatch.setattr("spindoctor.media._maybe_fix_video_audio", lambda *a, **kw: None)

    r = dl.download_to_path(dest, "https://cdn/master.m3u8", label="Arzette",
                            media_type="video", hls_max_height=480)

    assert r.success
    cmd = captured["cmd"]
    assert cmd.count("-i") == 2
    assert "https://cdn/480p.m3u8" in cmd
    assert pre_download_path in cmd, "pre-downloaded local file must be used as audio input"
    assert "https://cdn/audio.m3u8" not in cmd, "HLS audio URL must not be passed to ffmpeg when pre-download succeeds"
    assert "0:v:0" in cmd
    assert "1:a:0" in cmd


def test_changing_candidate_restarts_partial_without_mixing_bytes(tmp_path, monkeypatch):
    import requests
    dl = _make_downloader(tmp_path)

    class Interrupted(_FakeResp):
        def iter_content(self, chunk_size=8192):
            yield b"candidate A prefix"
            raise requests.ConnectionError("interrupted")

    monkeypatch.setattr(dl._session, "get", lambda *a, **kw: Interrupted(b""))
    assert not dl.download("1942", "MAME", "wheel", "https://x/a.png", max_retries=1).success
    seen = []

    def candidate_b(url, **kwargs):
        seen.append(kwargs.get("headers"))
        return _FakeResp(b"candidate B complete")

    monkeypatch.setattr(dl._session, "get", candidate_b)
    result = dl.download("1942", "MAME", "wheel", "https://x/b.png")
    assert result.success and result.path.read_bytes() == b"candidate B complete"
    assert seen == [None]
    assert not list(result.path.parent.glob("*.part*"))


@pytest.mark.parametrize("headers", [
    {"Content-Range": "bytes 1-12/13"},
    {"Content-Range": "bytes 3-12/13", "ETag": '"changed"'},
    {},
    {"Content-Range": "bytes 3-12/*"},
])
def test_resume_rejects_wrong_range_or_changed_validator(tmp_path, monkeypatch, headers):
    dl = _make_downloader(tmp_path)
    dest = dl.media_path("MAME", "1942", "wheel")
    dest.parent.mkdir(parents=True)
    part = dest.with_name(dest.name + ".part")
    _seed_partial(part, b"old")
    info = part.with_name(part.name + ".json")
    saved = json.loads(info.read_text())
    saved["validator"] = '"original"'
    info.write_text(json.dumps(saved), encoding="utf-8")
    seen = []

    def get(url, **kwargs):
        seen.append(kwargs.get("headers"))
        if len(seen) == 1:
            return _FakeResp(b"incorrect bytes", 206, headers)
        return _FakeResp(b"fresh complete")

    monkeypatch.setattr(dl._session, "get", get)
    result = dl.download("1942", "MAME", "wheel", "https://x/1942.png")
    assert result.success and result.path.read_bytes() == b"fresh complete"
    assert seen == [{"Range": "bytes=3-", "If-Range": '"original"'}, None]


def test_streamed_response_is_closed_on_failure(tmp_path, monkeypatch):
    import requests
    dl = _make_downloader(tmp_path)
    closed = []

    class Interrupted(_FakeResp):
        def iter_content(self, chunk_size=8192):
            yield b"prefix"
            raise requests.ConnectionError("lost connection")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(dl._session, "get", lambda *a, **kw: Interrupted(b""))
    assert not dl.download("A", "MAME", "wheel", "https://x/a.png", max_retries=1).success
    assert closed == [True]


def test_response_cleanup_failure_does_not_hide_success(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    class Response(_FakeResp):
        def close(self):
            raise OSError("socket cleanup")
    monkeypatch.setattr(dl._session, "get", lambda *a, **kw: Response(b"complete"))
    result = dl.download("A", "MAME", "wheel", "https://x/a.png")
    assert result.success and result.path.read_bytes() == b"complete"
