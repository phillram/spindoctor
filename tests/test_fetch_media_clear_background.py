"""`fetch-media`: a wheel logo drawn on a solid background loses it.

On a real cabinet TheGamesDB's "clear logo" for the DSi game 1001
BlockBusters came as the logo on opaque white, so the wheel would have
shown a white box. Fitting a downloaded wheel logo now clears a solid
background first (no transparent pixel, four corners one colour).
"""
from __future__ import annotations

import io

import pytest

pytest.importorskip("PIL")
from PIL import Image, ImageDraw  # noqa: E402

from spindoctor.config import Config  # noqa: E402
from spindoctor.media import MediaDownloader, _clear_solid_background, _fit_wheel_inplace  # noqa: E402

WHITE, RED, PINK, BLUE = (255, 255, 255, 255), (200, 30, 30, 255), (255, 200, 200, 255), (20, 40, 200, 255)


def _logo_on_white(path, border=None):
    """300x120 white; a 200x60 red bar in the middle with a white square inside it."""
    img = Image.new("RGBA", (300, 120), WHITE)
    d = ImageDraw.Draw(img)
    if border:
        d.rectangle((49, 29, 250, 90), fill=border)
    d.rectangle((50, 30, 249, 89), fill=RED)
    d.rectangle((140, 50, 159, 69), fill=WHITE)          # inside the logo, not reached
    img.save(path)


def test_a_white_background_becomes_transparent(tmp_path):
    path = tmp_path / "1001.png"
    _logo_on_white(path)

    assert _fit_wheel_inplace(path, (400, 175)) is True

    with Image.open(path) as img:
        img = img.convert("RGBA")
        assert img.size == (400, 120)                    # trimmed to the bar, enlarged twice
        assert img.getpixel((0, 0)) == RED               # no white border left
        assert img.getpixel((200, 60)) == WHITE          # the logo's own white stays


def test_the_edge_fades_instead_of_leaving_a_fringe():
    img = Image.new("RGBA", (300, 120), WHITE)
    _logo = ImageDraw.Draw(img)
    _logo.rectangle((49, 29, 250, 90), fill=PINK)        # anti-aliased edge, between white and red
    _logo.rectangle((50, 30, 249, 89), fill=RED)

    out = _clear_solid_background(img, (400, 175))

    assert out is not None
    assert out.getpixel((10, 10))[3] == 0
    assert 0 < out.getpixel((49, 60))[3] < 255           # pink edge: partly transparent
    assert out.getpixel((100, 60)) == RED


def test_a_logo_with_transparency_is_left_as_it_is():
    img = Image.new("RGBA", (300, 120), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((50, 30, 249, 89), fill=WHITE)
    assert _clear_solid_background(img, (400, 175)) is None


def test_corners_of_different_colours_are_left_as_they_are():
    img = Image.new("RGBA", (300, 120), WHITE)
    ImageDraw.Draw(img).rectangle((150, 0, 299, 119), fill=BLUE)   # a picture, not a background
    assert _clear_solid_background(img, (400, 175)) is None


def test_a_picture_of_one_colour_is_left_as_it_is():
    assert _clear_solid_background(Image.new("RGBA", (300, 120), RED), (400, 175)) is None


def test_a_big_picture_is_shrunk_before_the_fill():
    img = Image.new("RGBA", (3000, 1200), WHITE)
    ImageDraw.Draw(img).rectangle((500, 300, 2499, 899), fill=RED)

    out = _clear_solid_background(img, (400, 175))

    assert out is not None and out.size[0] <= 800 and out.size[1] <= 350
    assert out.getpixel((0, 0))[3] == 0


class _Resp:
    def __init__(self, payload: bytes):
        self._payload, self.status_code, self.headers = payload, 200, {}

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=8192):
        yield self._payload

    def close(self):
        return None


def test_a_download_with_a_white_background_comes_out_clear(tmp_path):
    src = tmp_path / "src.png"
    _logo_on_white(src)
    payload = src.read_bytes()
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path / "hs")
    dl = MediaDownloader(cfg, output_dir_override=tmp_path / "stage")
    dl._session = type("S", (), {"get": lambda self, url, **kw: _Resp(payload)})()

    r = dl.download("1001 BlockBusters (USA)", "Nintendo DSi", "wheel", "https://example.invalid/w.png")

    assert r.success
    with Image.open(io.BytesIO(r.path.read_bytes())) as img:
        img = img.convert("RGBA")
        assert img.getpixel((0, 0)) == RED and img.getchannel("A").getextrema()[0] == 255
        assert img.size == (400, 120)
