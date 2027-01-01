"""Tests for the three zero-byte / data-consistency fixes:

1. _download_to fails cleanly when the server returns an empty body (0 bytes),
   or something that isn't the media it was asked for.
3. media_scan.match_to_database / import_media treat a zero-byte target as
   absent (consistent with audit.check_media after PR #312).
4. preview._first_existing skips zero-byte files.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from spindoctor.config import Config
from spindoctor.media import MediaDownloader
from spindoctor.media_scan import MediaScanReport, ScanMatch, _nonempty, import_media
from spindoctor.preview import _first_existing


# ─── helpers shared across download tests ─────────────────────────────────────

class _FakeResp:
    def __init__(self, payload: bytes, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"raise_for_status hit {self.status_code}")

    def iter_content(self, chunk_size=8192):
        yield self._payload

    def close(self):
        pass


def _make_downloader(tmp_path: Path) -> MediaDownloader:
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path)
    return MediaDownloader(cfg)


# ─── fix 1: _download_to zero-byte response ───────────────────────────────────

def test_download_fails_on_empty_response(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)

    monkeypatch.setattr(dl._session, "get",
                        lambda *a, **kw: _FakeResp(b"", status_code=200))

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png",
                    max_retries=1)

    assert not r.success
    assert "empty" in r.error.lower() or "0 byte" in r.error.lower()
    dest = dl.media_path("MAME", "1942", "wheel")
    assert not dest.exists(), "zero-byte dest must not be left on disk after failure"


def test_download_empty_response_retries_then_fails(tmp_path, monkeypatch):
    dl = _make_downloader(tmp_path)
    calls = []

    def fake_get(*a, **kw):
        calls.append(1)
        return _FakeResp(b"", status_code=200)

    monkeypatch.setattr(dl._session, "get", fake_get)
    monkeypatch.setattr("spindoctor.media.time.sleep", lambda _: None)

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png",
                    max_retries=3)

    assert not r.success
    assert len(calls) == 3, "should retry up to max_retries before giving up"


# ─── a reply that isn't the media asked for ───────────────────────────────────

_PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        + b"\x00" * 32)
_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
_FLV = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00" * 64
_MP3_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 400
_HTML = b"<!DOCTYPE html><html><body>Service temporarily unavailable</body></html>"


def _zip_bytes():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Theme.xml", "<Theme/>" * 50)
    return out.getvalue()


@pytest.mark.parametrize("media_type, reply", [
    pytest.param(media_type, reply, id=f"{media_type}-{name}")
    for media_type, name, reply in [
        ("video", "word", b"NOMEDIA"),
        ("video", "page", _HTML),
        ("video", "picture", _PNG),
        ("wheel", "word", b"NOMEDIA"),
        ("wheel", "video", _MP4),
        ("sound", "word", b"NOMEDIA"),
        ("sound", "page", _HTML),
        ("sound", "picture", _PNG),
        ("sound", "zip", _zip_bytes()),
        ("theme", "word", b"NOMEDIA"),
        ("theme", "picture", _PNG),
        ("theme", "half-zip", _zip_bytes()[:60]),
    ]
])
def test_a_reply_that_isnt_the_media_replaces_nothing(tmp_path, monkeypatch, media_type, reply):
    dl = _make_downloader(tmp_path)
    monkeypatch.setattr(dl._session, "get", lambda *a, **kw: _FakeResp(reply))
    ext = {"video": ".mp4", "wheel": ".png", "sound": ".mp3", "theme": ".zip"}[media_type]
    dest = dl.media_path("MAME", "1942", media_type).with_suffix(ext)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"the real one")

    r = dl.download("1942", "MAME", media_type, f"https://x/1942{ext}", overwrite=True, max_retries=1)

    assert not r.success and r.error
    assert [p.name for p in dest.parent.iterdir()] == [dest.name]
    assert dest.read_bytes() == b"the real one"


@pytest.mark.parametrize("media_type, ext, reply", [
    pytest.param(media_type, ext, reply, id=f"{name}{ext}")
    for media_type, name, ext, reply in [
        ("video", "mp4", ".mp4", _MP4),
        ("video", "flv", ".mp4", _FLV),
        ("video", "flv", ".flv", _FLV),
        ("sound", "mp3", ".mp3", _MP3_FRAME),
        ("sound", "tagged-mp3", ".mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00" + _MP3_FRAME),
        ("sound", "padded-mp3", ".mp3", b"\x00" * 64 + _MP3_FRAME),
        ("sound", "ogg", ".mp3", b"OggS\x00\x02" + b"\x00" * 64),
        ("sound", "wav", ".mp3", b"RIFF\x40\x00\x00\x00WAVEfmt " + b"\x00" * 64),
        ("theme", "zip", ".zip", _zip_bytes()),
    ]
])
def test_real_media_is_kept_whatever_it_is_named(tmp_path, monkeypatch, media_type, ext, reply):
    dl = _make_downloader(tmp_path)
    monkeypatch.setattr(dl._session, "get", lambda *a, **kw: _FakeResp(reply))

    r = dl.download("1942", "MAME", media_type, f"https://x/1942{ext}", max_retries=1)

    assert r.success, r.error
    assert r.path.read_bytes() == reply


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "BMP", "WEBP", "TIFF"])
def test_a_picture_of_any_kind_is_kept_as_a_wheel(tmp_path, monkeypatch, fmt):
    Image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    try:
        Image.new("RGB", (8, 8), (200, 30, 30)).save(out, fmt)
    except (KeyError, OSError):
        pytest.skip(f"this Pillow can't write {fmt}")
    dl = _make_downloader(tmp_path)
    monkeypatch.setattr(dl._session, "get", lambda *a, **kw: _FakeResp(out.getvalue()))

    r = dl.download("1942", "MAME", "wheel", "https://x/1942.png", max_retries=1)

    assert r.success, r.error


# ─── fix 3: media_scan zero-byte target consistency ───────────────────────────

def test_nonempty_returns_false_for_missing_file(tmp_path):
    assert _nonempty(tmp_path / "ghost.png") is False


def test_nonempty_returns_false_for_zero_byte_file(tmp_path):
    p = tmp_path / "empty.png"
    p.write_bytes(b"")
    assert _nonempty(p) is False


def test_nonempty_returns_true_for_real_file(tmp_path):
    p = tmp_path / "real.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert _nonempty(p) is True


def _make_scan_match(src: Path, target: Path) -> ScanMatch:
    from spindoctor.media_scan import LocalMediaFile
    lf = LocalMediaFile(path=src, media_type="wheel")
    sm = ScanMatch(local=lf, system="SNES", game_name="Zelda",
                   score=1.0, target_path=target)
    return sm


def test_import_media_overwrites_zero_byte_target_without_overwrite_flag(tmp_path):
    src = tmp_path / "Zelda.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\n")

    target_dir = tmp_path / "dest"
    target_dir.mkdir()
    target = target_dir / "Zelda.png"
    target.write_bytes(b"")  # zero-byte stub

    sm = _make_scan_match(src, target)
    sm.bucket = "matched"

    report = MediaScanReport(source_dir=tmp_path)
    report.matched.append(sm)

    result = import_media(
        report,
        config=Config(),
        action="copy",
        overwrite=False,          # without --overwrite
        include_replacements=False,
    )

    # zero-byte target is not a real file — import should proceed
    assert len(result.imported) == 1, (
        "zero-byte target must not block import when overwrite=False"
    )
    assert target.stat().st_size > 0


def test_import_media_skips_real_existing_target_without_overwrite(tmp_path):
    src = tmp_path / "Zelda.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\n")

    target_dir = tmp_path / "dest"
    target_dir.mkdir()
    target = target_dir / "Zelda.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n existing content")  # real file

    sm = _make_scan_match(src, target)
    sm.bucket = "matched"

    report = MediaScanReport(source_dir=tmp_path)
    report.matched.append(sm)

    result = import_media(
        report,
        config=Config(),
        action="copy",
        overwrite=False,
        include_replacements=False,
    )

    assert len(result.skipped) == 1, "real existing target must be skipped"
    assert len(result.imported) == 0


# ─── fix 4: preview._first_existing skips zero-byte files ─────────────────────

def test_first_existing_returns_none_for_zero_byte_file(tmp_path):
    (tmp_path / "game.png").write_bytes(b"")
    assert _first_existing(tmp_path, "game", (".png", ".jpg")) is None


def test_first_existing_returns_path_for_nonempty_file(tmp_path):
    (tmp_path / "game.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    result = _first_existing(tmp_path, "game", (".png", ".jpg"))
    assert result is not None and result.name == "game.png"


def test_first_existing_skips_zero_byte_and_finds_nonempty_fallback(tmp_path):
    (tmp_path / "game.png").write_bytes(b"")           # zero-byte first ext
    (tmp_path / "game.jpg").write_bytes(b"\xff\xd8")   # real second ext
    result = _first_existing(tmp_path, "game", (".png", ".jpg"))
    assert result is not None and result.suffix == ".jpg"


def test_first_existing_returns_none_for_missing_directory(tmp_path):
    assert _first_existing(tmp_path / "no_dir", "game", (".png",)) is None
