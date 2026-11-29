"""`fetch-media` reads a PNG whose only fault is a damaged optional chunk.

On a real cabinet LaunchBox's wheel logo for Final Fantasy Crystal Chronicles -
Echoes of Time (Wii) was a whole 1135x660 PNG with one bad checksum, on its
colour profile (``iCCP``). Pillow refused the file ("cannot identify image
file"), so the PNG check and the wheel fitting were skipped: the 560 KB
original stayed in the slot and the run still said ``Failed: 0``. Such a file
is now read without the damaged optional chunks and fitted as usual; a file
that still can't be read as a picture counts as failed and isn't left behind.
"""
from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from spindoctor.config import Config  # noqa: E402
from spindoctor.media import (  # noqa: E402
    MediaDownloader,
    _convert_to_png_inplace,
    _drop_damaged_png_chunks,
    _fit_wheel_inplace,
    _image_readable,
)

_SIG = b"\x89PNG\r\n\x1a\n"


def _png(size=(1135, 660), margin=40) -> bytes:
    w, h = size
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (w - 2 * margin, h - 2 * margin), (40, 90, 200, 255)), (margin, margin))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _chunk(ctype: bytes, data: bytes, bad_crc: bool = False) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    if bad_crc:
        crc ^= 0x1
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _with_chunk_after_ihdr(png: bytes, chunk: bytes) -> bytes:
    ihdr_end = len(_SIG) + 8 + 13 + 4
    return png[:ihdr_end] + chunk + png[ihdr_end:]


def _bad_iccp_png(**kw) -> bytes:
    profile = b"ICC Profile\x00\x00" + zlib.compress(b"\x00" * 300)
    return _with_chunk_after_ihdr(_png(**kw), _chunk(b"iCCP", profile, bad_crc=True))


def _pillow_refuses(path: Path) -> bool:
    try:
        with Image.open(path) as img:
            img.load()
        return False
    except Exception:
        return True


class _Resp:
    def __init__(self, payload: bytes):
        self._payload, self.status_code, self.headers = payload, 200, {}

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=8192):
        yield self._payload

    def close(self):
        return None


class _Session:
    def __init__(self, payload: bytes):
        self.payload = payload

    def get(self, url, **_kw):
        return _Resp(self.payload)


def _downloader(hs: Path, payload: bytes) -> MediaDownloader:
    cfg = Config()
    cfg.hyperspin_dir = str(hs)
    dl = MediaDownloader(cfg)
    dl._session = _Session(payload)
    return dl


def test_the_fixture_is_what_pillow_refuses(tmp_path):
    path = tmp_path / "logo.png"
    path.write_bytes(_bad_iccp_png())
    assert _pillow_refuses(path)


def test_only_the_damaged_optional_chunk_is_dropped():
    good = _png()
    fixed = _drop_damaged_png_chunks(_bad_iccp_png())
    assert fixed == good
    assert _drop_damaged_png_chunks(good) is None            # nothing to drop


def test_a_damaged_required_chunk_is_not_dropped():
    png = _png()
    ihdr_end = len(_SIG) + 8 + 13 + 4
    broken = png[:ihdr_end - 1] + bytes([png[ihdr_end - 1] ^ 0xFF]) + png[ihdr_end:]   # IHDR's CRC
    with pytest.raises(ValueError, match="required"):
        _drop_damaged_png_chunks(broken)
    assert _drop_damaged_png_chunks(b"\xff\xd8\xff not a png") is None
    with pytest.raises(ValueError, match="truncated"):
        _drop_damaged_png_chunks(_bad_iccp_png()[:-30])


def test_the_png_check_rewrites_it_without_the_damaged_chunk(tmp_path):
    path = tmp_path / "logo.png"
    path.write_bytes(_bad_iccp_png())
    _convert_to_png_inplace(path)
    assert path.read_bytes() == _png()
    assert not _pillow_refuses(path)


def test_the_wheel_fitting_reads_it(tmp_path):
    path = tmp_path / "logo.png"
    path.write_bytes(_bad_iccp_png())
    assert _fit_wheel_inplace(path, (400, 175)) is True
    with Image.open(path) as img:
        assert img.width <= 400 and img.height <= 175 and img.mode == "RGBA"


def test_a_download_with_a_damaged_profile_is_fitted(tmp_path):
    hs = tmp_path / "hs"
    r = _downloader(hs, _bad_iccp_png()).download(
        "Echoes (USA)", "Nintendo Wii", "wheel", "https://example.invalid/w.png")
    assert r.success
    with Image.open(r.path) as img:
        img.load()
        assert img.width <= 400 and img.height <= 175


def test_a_download_that_is_no_picture_fails_and_leaves_nothing(tmp_path):
    hs = tmp_path / "hs"
    r = _downloader(hs, _SIG + b"not really a picture").download(
        "Game (USA)", "Nintendo Wii", "wheel", "https://example.invalid/w.png")
    assert r.success is False and "picture" in r.error
    folder = hs / "Media" / "Nintendo Wii" / "Images" / "Wheel"
    assert not folder.exists() or not any(folder.iterdir())


def test_a_failed_overwrite_keeps_the_picture_already_there(tmp_path):
    hs = tmp_path / "hs"
    folder = hs / "Media" / "Nintendo Wii" / "Images" / "Wheel"
    folder.mkdir(parents=True)
    old = _png((400, 120), margin=0)
    (folder / "Game (USA).png").write_bytes(old)
    r = _downloader(hs, _SIG + b"broken").download(
        "Game (USA)", "Nintendo Wii", "wheel", "https://example.invalid/w.png", overwrite=True)
    assert r.success is False
    assert (folder / "Game (USA).png").read_bytes() == old


def test_without_pillow_nothing_is_judged(tmp_path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_pil(name, *a, **kw):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError(name)
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_pil)
    path = tmp_path / "x.png"
    path.write_bytes(b"anything")
    assert _image_readable(path) is None


@pytest.mark.parametrize("profile", [False, True])
@pytest.mark.parametrize("damage", ["missing_iend", "short_iend", "idat_crc", "iend_crc"])
def test_incomplete_or_critical_damage_never_replaces_a_picture(tmp_path, profile, damage):
    payload = _bad_iccp_png() if profile else _png()
    if damage == "missing_iend":
        payload = payload[:-12]
    elif damage == "short_iend":
        payload = payload[:-2]
    else:
        kind = b"IDAT" if damage == "idat_crc" else b"IEND"
        pos = payload.index(kind) - 4
        length = struct.unpack(">I", payload[pos:pos + 4])[0]
        crc_last = pos + 11 + length
        payload = payload[:crc_last] + bytes([payload[crc_last] ^ 1]) + payload[crc_last + 1:]
    dl = _downloader(tmp_path, payload)
    dest = dl.media_path("Nintendo Wii", "Game", "wheel")
    dest.parent.mkdir(parents=True)
    old = _png((400, 120), margin=0)
    dest.write_bytes(old)

    result = dl.download("Game", "Nintendo Wii", "wheel", "https://example.invalid/w.png", overwrite=True)

    assert result.success is False
    assert dest.read_bytes() == old
    assert not dest.with_name(dest.name + ".part").exists()


def test_a_real_png_is_checked_only_after_its_resume_finishes(tmp_path, monkeypatch):
    import requests

    payload = _bad_iccp_png()
    split = 40
    calls = []

    class Interrupted(_Resp):
        def iter_content(self, chunk_size=8192):
            yield payload[:split]
            raise requests.ConnectionError("interrupted")

    class Session:
        def get(self, url, **kw):
            calls.append(kw)
            if len(calls) == 1:
                return Interrupted(payload)
            response = _Resp(payload[split:])
            response.status_code = 206
            response.headers = {"Content-Range": f"bytes {split}-{len(payload) - 1}/{len(payload)}"}
            return response

    dl = _downloader(tmp_path, payload)
    dl._session = Session()
    monkeypatch.setattr("spindoctor.media.time.sleep", lambda _seconds: None)

    result = dl.download("Game", "Nintendo Wii", "wheel", "https://example.invalid/w.png")

    assert result.success
    assert calls[1]["headers"]["Range"] == f"bytes={split}-"
    with Image.open(result.path) as img:
        img.load()
        assert img.width <= 400 and img.height <= 175
