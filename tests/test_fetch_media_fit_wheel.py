"""`fetch-media` fits downloaded wheel logos to the wheel's usual size.

HyperSpin shows wheel pictures at their natural size. On a real cabinet a
LaunchBox fetch for 140 handheld games saved logos from 192 to 8,345 pixels
wide (49 MB), beside the wheel's own 400x175 pictures. Downloads are now
trimmed of transparent margins and fitted to the size of the wheel pictures
already in HyperSpin's folder (even when they go to --output-dir).
"""
from __future__ import annotations

import io
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from click.testing import CliRunner  # noqa: E402

from spindoctor.config import Config  # noqa: E402
from spindoctor.media import MediaDownloader, _fit_wheel_inplace  # noqa: E402


def _png(size, margin=0, color=(200, 30, 30, 255)) -> bytes:
    w, h = size
    img = Image.new("RGBA", (w + 2 * margin, h + 2 * margin), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (w, h), color), (margin, margin))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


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


def _wheel_folder(hs: Path, system: str, size=(342, 175), count=6) -> Path:
    folder = hs / "Media" / system / "Images" / "Wheel"
    folder.mkdir(parents=True)
    for n in range(count):
        (folder / f"existing {n}.png").write_bytes(_png(size))
    return folder


def _downloader(hs: Path, payload: bytes, out: Path = None) -> MediaDownloader:
    cfg = Config()
    cfg.hyperspin_dir = str(hs)
    dl = MediaDownloader(cfg, output_dir_override=out)
    dl._session = _Session(payload)
    return dl


def test_a_huge_logo_is_trimmed_and_fitted(tmp_path):
    path = tmp_path / "logo.png"
    path.write_bytes(_png((4000, 1000), margin=300))
    assert _fit_wheel_inplace(path, (400, 175)) is True
    with Image.open(path) as img:
        assert img.size == (400, 100)               # margins gone, proportions kept
        assert img.getpixel((0, 0))[3] == 255      # no transparent border left


def test_a_small_logo_grows_at_most_twice(tmp_path):
    path = tmp_path / "small.png"
    path.write_bytes(_png((140, 40)))
    _fit_wheel_inplace(path, (400, 175))
    with Image.open(path) as img:
        assert img.size == (280, 80)


def test_a_logo_that_already_fits_is_left_alone(tmp_path):
    path = tmp_path / "ok.png"
    data = _png((400, 120))
    path.write_bytes(data)
    assert _fit_wheel_inplace(path, (400, 175)) is False
    assert path.read_bytes() == data


def test_downloads_fit_the_live_wheels_size_even_into_an_output_dir(tmp_path):
    hs = tmp_path / "hs"
    _wheel_folder(hs, "Nintendo DS", size=(342, 175))
    stage = tmp_path / "stage"
    dl = _downloader(hs, _png((7050, 3822)), out=stage)

    r = dl.download("Game (USA)", "Nintendo DS", "wheel", "https://example.invalid/w.png")

    assert r.success and r.path == stage / "Media" / "Nintendo DS" / "Images" / "Wheel" / "Game (USA).png"
    with Image.open(r.path) as img:
        assert img.width <= 342 and img.height <= 175 and max(img.width / 342, img.height / 175) > 0.99


def test_no_fit_keeps_the_download_as_it_came(tmp_path):
    hs = tmp_path / "hs"
    _wheel_folder(hs, "Nintendo DS")
    dl = _downloader(hs, _png((1200, 390)))
    dl.fit_wheels = False
    r = dl.download("Game (USA)", "Nintendo DS", "wheel", "https://example.invalid/w.png")
    with Image.open(r.path) as img:
        assert img.size == (1200, 390)


def test_other_slots_are_not_resized(tmp_path):
    hs = tmp_path / "hs"
    _wheel_folder(hs, "Nintendo DS")
    dl = _downloader(hs, _png((1600, 1200)))
    r = dl.download("Game (USA)", "Nintendo DS", "snap", "https://example.invalid/s.png")
    with Image.open(r.path) as img:
        assert img.size == (1600, 1200)


def test_a_wheel_with_few_pictures_uses_400x175(tmp_path):
    hs = tmp_path / "hs"
    _wheel_folder(hs, "New Wheel", size=(900, 900), count=2)   # too few to judge by
    dl = _downloader(hs, _png((2000, 500)))
    r = dl.download("Game", "New Wheel", "wheel", "https://example.invalid/w.png")
    with Image.open(r.path) as img:
        assert img.size == (400, 100)


def test_cli_has_no_fit(config_home, tmp_path, monkeypatch):
    from spindoctor import media as media_mod
    from spindoctor.cli import cli
    from tests.helpers import build_nes_library
    import spindoctor.scraper as scraper_mod
    from spindoctor.scraper import GameMetadata

    build_nes_library(tmp_path)
    (tmp_path / "hs" / "Media" / "nes" / "Images" / "Wheel" / "zelda.png").unlink()
    seen = []

    class _Client:
        source_name, _cache = "thegamesdb", None

        def fetch_with_search(self, game_name, system_name, threshold=0.80):
            return [GameMetadata(name=game_name, match_score=1.0, wheel_url="https://example.invalid/z.png")]

    def download_many(self, jobs, system_name, overwrite=False, max_workers=4, on_complete=None):
        seen.append(self.fit_wheels)
        return []

    monkeypatch.setattr(scraper_mod, "build_client", lambda *_a, **_k: _Client())
    monkeypatch.setattr(media_mod.MediaDownloader, "download_many", download_many)
    for extra, want in (([], True), (["--no-fit"], False)):
        result = CliRunner().invoke(cli, ["fetch-media", "--system", "nes", "--types", "wheel",
                                          "--apply", *extra])
        assert result.exit_code == 0, result.output
    assert seen == [True, False]
