"""An empty Steam logo is not offered as a wheel candidate.

Regression coverage for a real-cabinet run on 3.8.0: for Phonopolis (app
1206070) `fetch-steam-media --types wheel` offered Steam's `logo.png` as
candidate 1, but that file is a 639x360 one-bit PNG whose every pixel is
transparent, so `--wheel-index 1` would have put nothing on the wheel. Now
the logo the HEAD request finds is downloaded and its pixels looked at: an
empty or nearly empty one is left out with a note (the banner is candidate 1
again), and one that is nearly all black (Armikrog's, app 334120) is offered
as "clear logo (near-black)" with a note.
"""
from __future__ import annotations

import io

import pytest
import requests
from click import unstyle
from click.testing import CliRunner

Image = pytest.importorskip("PIL.Image")

APP = "1206070"
HEADER = ("https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/1206070/"
          "header.jpg?t=1765000000")
STORE_LOGO = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/1206070/logo.png"
CDN_LOGO = "https://cdn.cloudflare.steamstatic.com/steam/apps/1206070/logo.png"
EMPTY_NOTE = f"Steam's clear logo shows nothing, so it isn't offered: {STORE_LOGO}"
DARK_NOTE = f"Steam's clear logo is near black and may not show on a dark wheel: {STORE_LOGO}"


# ── pictures ─────────────────────────────────────────────────────────────────


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _onebit_all_transparent() -> bytes:
    """Like Phonopolis's logo.png: one-bit, every pixel the tRNS value."""
    buf = io.BytesIO()
    Image.new("1", (639, 360), 0).save(buf, format="PNG", transparency=0)
    return buf.getvalue()


def _logo(colour=(255, 255, 255, 255), box=(40, 120, 600, 240), size=(640, 360)) -> bytes:
    """A transparent picture with one solid block standing in for lettering."""
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (box[2] - box[0], box[3] - box[1]), colour), box[:2])
    return _png(img)


def _dots(count: int, size=(1000, 100), alpha=255) -> bytes:
    """*count* single visible pixels on a transparent picture."""
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    for i in range(count):
        img.putpixel((i % size[0], i // size[0]), (255, 255, 255, alpha))
    return _png(img)


GOOD = _logo()
EMPTY = _onebit_all_transparent()
BLACK = _logo(colour=(0, 0, 0, 255))


# ── _logo_trouble ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("data", [
    _onebit_all_transparent(),
    _png(Image.new("RGBA", (639, 360), (255, 255, 255, 0))),
    # A faint layer nobody can see: every pixel 20/255 opaque.
    _png(Image.new("RGBA", (639, 360), (255, 255, 255, 20))),
    # A speck: 10x10 visible pixels on 640x360.
    _logo(box=(300, 170, 310, 180)),
], ids=["one-bit-transparent", "all-clear", "faint-layer", "speck"])
def test_an_empty_or_nearly_empty_logo_is_empty(data):
    from spindoctor.scraper import _logo_trouble

    assert _logo_trouble(data) == "empty"


def test_the_empty_limit_is_two_per_thousand_visible_pixels():
    from spindoctor.scraper import _logo_trouble

    # 1000x100: 200 visible pixels are the limit.
    assert _logo_trouble(_dots(199)) == "empty"
    assert _logo_trouble(_dots(200)) == ""
    # Pixels under 1/8 opaque don't count as visible.
    assert _logo_trouble(_dots(400, alpha=31)) == "empty"
    assert _logo_trouble(_dots(400, alpha=32)) == ""


@pytest.mark.parametrize("data", [
    GOOD,
    _logo(colour=(200, 40, 40, 255)),
    # A small logo on a big picture still shows.
    _logo(box=(500, 300, 780, 360), size=(1280, 720)),
    # An opaque picture (a banner) is no clear logo, but nothing is wrong with it.
    _png(Image.new("RGB", (460, 215), (90, 120, 200))),
], ids=["white", "red", "small-on-big", "opaque"])
def test_a_visible_logo_is_fine(data):
    from spindoctor.scraper import _logo_trouble

    assert _logo_trouble(data) == ""


@pytest.mark.parametrize("colour", [(0, 0, 0, 255), (20, 20, 20, 255), (0, 0, 0, 200)])
def test_black_lettering_is_dark(colour):
    from spindoctor.scraper import _logo_trouble

    assert _logo_trouble(_logo(colour=colour)) == "dark"


def test_black_lettering_with_a_light_outline_is_fine():
    from spindoctor.scraper import _logo_trouble

    img = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (560, 120), (255, 255, 255, 255)), (40, 120))
    img.paste(Image.new("RGBA", (540, 100), (0, 0, 0, 255)), (50, 130))
    assert _logo_trouble(_png(img)) == ""


def test_a_dark_logo_whose_faint_edge_is_light_is_still_dark():
    """Only solid pixels (half opaque or more) count for the colour."""
    from spindoctor.scraper import _logo_trouble

    img = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (580, 140), (255, 255, 255, 100)), (30, 110))
    img.paste(Image.new("RGBA", (560, 120), (0, 0, 0, 255)), (40, 120))
    assert _logo_trouble(_png(img)) == "dark"


@pytest.mark.parametrize("data", [b"", b"<html>Not Found</html>", GOOD[:60]],
                         ids=["nothing", "html", "cut-short"])
def test_bytes_that_are_no_picture_cannot_be_judged(data):
    from spindoctor.scraper import _logo_trouble

    assert _logo_trouble(data) == ""


def test_without_pillow_nothing_is_judged(monkeypatch):
    import builtins

    from spindoctor.scraper import _logo_trouble

    real_import = builtins.__import__

    def _block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("Pillow not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_pil)
    assert _logo_trouble(EMPTY) == ""


# ── SteamClient.fetch_by_app_id ──────────────────────────────────────────────


class _Resp:
    def __init__(self, status=200, kind="", data=None, content=b""):
        self.status_code = status
        self.headers = {"Content-Type": kind} if kind else {}
        self.text = ""
        self.content = content
        self._data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def json(self):
        return self._data


class _Session:
    """appdetails for one app; logo HEADs and GETs answered from *logos*
    (url -> PNG bytes, a (status, ...) tuple, or an exception for the GET)."""

    def __init__(self, logos=None, header=HEADER, gets=None):
        self.logos = logos or {}
        self.gets_answer = gets or {}
        self.header = header
        self.heads: list[str] = []
        self.gets: list[tuple[str, dict]] = []

    def get(self, url, **kw):
        if "appdetails" in url:
            data = {"name": "Phonopolis", "short_description": "", "header_image": self.header}
            return _Resp(200, data={APP: {"success": True, "data": data}})
        self.gets.append((url, kw))
        answer = self.gets_answer.get(url)
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return _Resp(answer)
        return _Resp(200, "image/png", content=self.logos[url])

    def head(self, url, **_kw):
        self.heads.append(url)
        if url in self.logos:
            return _Resp(200, "image/png")
        return _Resp(404, "text/html")


def _client(monkeypatch, session):
    from spindoctor.scraper import SteamClient

    client = SteamClient()
    monkeypatch.setattr(client, "_session", session)
    return client


def _wheel(meta):
    return [(c.url, c.source_type) for c in meta.media_candidates.get("wheel", [])]


def test_an_empty_logo_is_not_offered_and_the_banner_is_candidate_1(monkeypatch):
    session = _Session({STORE_LOGO: EMPTY, CDN_LOGO: EMPTY})
    client = _client(monkeypatch, session)
    meta = client.fetch_by_app_id(APP)

    assert _wheel(meta) == [(HEADER, "header")]
    assert client.notes == [EMPTY_NOTE]
    # The other address serves the same file: not asked again.
    assert session.heads == [STORE_LOGO]
    assert [u for u, _ in session.gets] == [STORE_LOGO]
    assert session.gets[0][1].get("timeout")
    # The banner stays the artwork candidate.
    assert [c.url for c in meta.media_candidates["artwork"]] == [HEADER]


def test_a_visible_logo_is_candidate_1_without_a_note(monkeypatch):
    client = _client(monkeypatch, _Session({STORE_LOGO: GOOD}))
    meta = client.fetch_by_app_id(APP)

    assert _wheel(meta) == [(STORE_LOGO, "clear logo"), (HEADER, "header")]
    assert client.notes == []


def test_a_near_black_logo_is_offered_marked_with_a_note(monkeypatch):
    client = _client(monkeypatch, _Session({STORE_LOGO: BLACK}))
    meta = client.fetch_by_app_id(APP)

    assert _wheel(meta) == [(STORE_LOGO, "clear logo (near-black)"), (HEADER, "header")]
    assert meta.media_candidates["wheel"][0].format == "png"
    assert client.notes == [DARK_NOTE]


@pytest.mark.parametrize("answer", [requests.ConnectionError("no answer"), 404, 500])
def test_a_logo_that_cannot_be_fetched_is_offered_as_before(monkeypatch, answer):
    session = _Session({STORE_LOGO: EMPTY}, gets={STORE_LOGO: answer})
    client = _client(monkeypatch, session)
    meta = client.fetch_by_app_id(APP)

    assert _wheel(meta) == [(STORE_LOGO, "clear logo"), (HEADER, "header")]
    assert client.notes == []


def test_an_empty_logo_without_a_header_leaves_no_wheel_candidate(monkeypatch):
    client = _client(monkeypatch, _Session({STORE_LOGO: EMPTY}, header=""))
    meta = client.fetch_by_app_id(APP)

    assert _wheel(meta) == []
    assert client.notes == [EMPTY_NOTE]


def test_notes_are_the_last_fetchs_own(monkeypatch):
    session = _Session({STORE_LOGO: EMPTY})
    client = _client(monkeypatch, session)
    client.fetch_by_app_id(APP)
    session.logos[STORE_LOGO] = GOOD
    client.fetch_by_app_id(APP)

    assert client.notes == []


def test_no_logo_makes_no_download(monkeypatch):
    session = _Session()
    client = _client(monkeypatch, session)
    meta = client.fetch_by_app_id(APP)

    assert _wheel(meta) == [(HEADER, "header")]
    assert session.gets == [] and client.notes == []


# ── fetch-steam-media ────────────────────────────────────────────────────────


def _run(tmp_path, monkeypatch, session, *args):
    from spindoctor.cli import cli
    from spindoctor.config import Config, save_config

    monkeypatch.setattr("spindoctor.scraper.make_session", lambda *a, **k: session)
    cfg = Config()
    cfg.hyperspin_dir = str(tmp_path / "hs")
    cfg.ffmpeg_path = ""
    save_config(cfg)
    result = CliRunner().invoke(cli, [
        "fetch-steam-media", "-s", "PC Games", "-g", "Phonopolis", "--steam-id", APP,
        "--types", "wheel", *args,
    ])
    out = unstyle(result.output)
    assert result.exit_code == 0, out
    return out


def _flat(out: str) -> str:
    """The output with Rich's line wrapping undone."""
    return " ".join(out.split())


def test_fetch_steam_media_dry_run_leaves_an_empty_logo_out(tmp_path, config_home, monkeypatch):
    out = _run(tmp_path, monkeypatch, _Session({STORE_LOGO: EMPTY}))

    assert EMPTY_NOTE in _flat(out)
    assert f"1. header  {HEADER}" in out
    assert "1 candidate(s)" in out
    assert "clear logo  " not in out


def test_fetch_steam_media_wheel_index_1_takes_the_banner_when_the_logo_is_empty(
        tmp_path, config_home, monkeypatch):
    from spindoctor.media import DownloadResult, MediaDownloader

    got = []

    def download_to_path(self, dest, src, label="", media_type="", **_kw):
        got.append((src, media_type, dest.name))
        return DownloadResult(game_name=label, media_type=media_type, success=True, path=dest)

    monkeypatch.setattr(MediaDownloader, "download_to_path", download_to_path)
    out = _run(tmp_path, monkeypatch, _Session({STORE_LOGO: EMPTY}),
               "--wheel-index", "1", "--apply")

    assert got == [(HEADER, "wheel", "Phonopolis.png")]
    assert f"Using candidate 1: {HEADER}" in out
    assert EMPTY_NOTE in _flat(out)


def test_fetch_steam_media_marks_a_near_black_logo(tmp_path, config_home, monkeypatch):
    out = _run(tmp_path, monkeypatch, _Session({STORE_LOGO: BLACK}))

    assert DARK_NOTE in _flat(out)
    assert out.index(f"1. clear logo (near-black)  {STORE_LOGO}") < out.index(f"2. header  {HEADER}")


def test_fetch_steam_media_without_wheel_shows_no_logo_note(tmp_path, config_home, monkeypatch):
    out = _run(tmp_path, monkeypatch, _Session({STORE_LOGO: EMPTY}), "--types", "artwork")

    assert f"1. header  {HEADER}" in out
    assert "shows nothing" not in out
