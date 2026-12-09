"""``generate-media wheel-pictures``: games added later get the wheel's letter size.

``--letters even`` works out one letter size for the titles a batch draws for
a wheel, so they look alike.  It didn't keep it: on a real cabinet a wheel of
666 drawn Doom titles got 59 more games, and a batch of only those would have
had a size of its own, so all 725 were drawn again with ``--redraw``.  Each
drawn picture now keeps its wheel's size in the PNG, and later batches read it
back from the titles they must match.
"""
from __future__ import annotations

import io
import socket
import struct
import zlib
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import genmedia, media_scan, placeholders, titleart
from spindoctor.cli import cli
from spindoctor.config import Config, save_config

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

WHEEL = "Doom"
#: Long titles: the size most of them fit is well below the largest letters.
FIRST = ["Doom II - Hell on Earth", "The Ultimate Doom - Thy Flesh Consumed",
         "Final Doom - The Plutonia Experiment", "Heretic - Shadow of the Serpent Riders", "Hexen"]
#: Short titles: a batch of only these would get the largest letters.
LATER = ["Go", "Zap"]
SIZE = titleart.DEFAULT_SIZE
#: The PNG text the size is kept under: part of the file, so pictures drawn now are read later.
KEY = "SpinDoctor letter"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("generate-media used the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def cabinet(tmp_path, monkeypatch) -> Config:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    _write(cfg.databases_dir / "Main Menu" / "Main Menu.xml", f'<menu><game name="{WHEEL}"/></menu>'.encode())
    _games(cfg, FIRST)
    save_config(cfg)
    return cfg


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _games(cfg: Config, names) -> None:
    rows = "".join(f'<game name="{n}"><description>{n}</description></game>' for n in names)
    _write(cfg.databases_dir / WHEEL / f"{WHEEL}.xml", f"<menu>{rows}</menu>".encode())


def _run(*args):
    result = CliRunner().invoke(cli, ["generate-media", "wheel-pictures", "-s", WHEEL, *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result


def _folder(cfg: Config) -> Path:
    return cfg.media_dir / WHEEL / "Images" / "Wheel"


def _pixels(data_or_path) -> bytes:
    src = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path
    with Image.open(src) as img:
        return img.convert("RGBA").tobytes()


def _even(titles) -> float:
    return titleart.even_letter(titles, SIZE)


def _drawn(cfg: Config, name: str, letter) -> Path:
    """A drawn title already on the wheel, listed as a stand-in like put-in lists it."""
    path = _write(_folder(cfg) / f"{name}.png", titleart.draw_title(name, letter=letter))
    placeholders.record(path.parent, [placeholders.describe(path, "drawn", name)])
    return path


# ─── the size is kept in the picture ─────────────────────────────────────────

def test_a_drawn_title_keeps_the_letter_size_it_was_drawn_with(tmp_path):
    letter = _even(FIRST)
    path = _write(tmp_path / "a.png", titleart.draw_title("Hexen", letter=letter))
    assert titleart.drawn_letter(path) == letter          # the very same float, not rounded
    with Image.open(path) as img:
        assert titleart.LETTER_KEY == KEY and img.info[KEY] == repr(letter) and img.info["Software"] == "SpinDoctor"
    # Larger than the largest letters: what it was drawn with, the largest.
    big = _write(tmp_path / "big.png", titleart.draw_title("Hexen", letter=0.9))
    assert titleart.drawn_letter(big) == titleart.LARGEST_LETTER
    # Each title as large as it fits (--letters each): no wheel size to keep.
    each = _write(tmp_path / "each.png", titleart.draw_title("Hexen"))
    assert titleart.drawn_letter(each) is None


def _png_with(text: dict, after_idat: bool = False) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    texts = b"".join(chunk(b"tEXt", k.encode("latin-1") + b"\0" + v.encode("latin-1")) for k, v in text.items())
    head = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
    idat = chunk(b"IDAT", zlib.compress(b"\0\0\0\0\0"))
    return head + (idat + texts if after_idat else texts + idat) + chunk(b"IEND", b"")


@pytest.mark.parametrize("data", [
    _png_with({}),
    _png_with({"Comment": "Drawn by SpinDoctor generate-media"}),
    _png_with({KEY: "big"}),
    _png_with({KEY: "0"}),
    _png_with({KEY: "-0.3"}),
    _png_with({KEY: "0.9"}),
    _png_with({KEY: "nan"}),
    _png_with({KEY: "inf"}),
    _png_with({KEY: "0.3"}, after_idat=True),     # only the chunks before the picture count
    b"\x89PNG\r\n\x1a\n\x00\x00",
    b"GIF89a not a png",
    b"",
], ids=["no-text", "other-text", "not-a-number", "zero", "negative", "too-large", "nan", "inf",
        "after-the-picture", "cut-short", "not-a-png", "empty"])
def test_a_picture_that_doesnt_say_a_letter_size_has_none(tmp_path, data):
    assert titleart.drawn_letter(_write(tmp_path / "x.png", data)) is None


def test_a_letter_size_is_read_from_the_pngs_own_text(tmp_path):
    path = _write(tmp_path / "x.png", _png_with({"Software": "SpinDoctor", KEY: "0.3125"}))
    assert titleart.drawn_letter(path) == 0.3125
    assert titleart.drawn_letter(tmp_path / "missing.png") is None
    assert titleart.drawn_letter(tmp_path) is None        # a folder


# ─── which size a wheel's titles have ────────────────────────────────────────

def test_the_wheels_size_is_the_one_most_of_its_drawn_titles_have(cabinet):
    _games(cabinet, ["A", "B", "C", "D", "E", "Logo", "New"])
    for name in ("A", "B", "C"):
        _drawn(cabinet, name, 0.3)
    _drawn(cabinet, "D", 0.4)
    _drawn(cabinet, "E", None)                            # drawn before sizes were kept
    _write(_folder(cabinet) / "Logo.png", _png_with({KEY: "0.5"}))  # not a stand-in: a real logo
    state = genmedia.wheel_state(cabinet, WHEEL)
    assert [g.wheel for g in state.games] == ["drawn"] * 5 + ["yes", "no"]

    assert genmedia.kept_letter(state) == (0.3, 5)
    jobs, _hidden = genmedia.plan_wheel_pictures(state, games=["A"], redraw=True)
    assert genmedia.kept_letter(state, jobs) == (0.3, 4)  # A is drawn again
    jobs, _hidden = genmedia.plan_wheel_pictures(state, games=["A", "B", "C"], redraw=True)
    assert genmedia.kept_letter(state, jobs) == (0.4, 2)  # only D says a size now
    jobs, _hidden = genmedia.plan_wheel_pictures(state, redraw=True)
    assert genmedia.kept_letter(state, jobs) == (None, 0)  # all drawn again: a size of their own
    jobs, _hidden = genmedia.plan_wheel_pictures(state, games=["A", "B", "C", "D"], redraw=True)
    assert genmedia.kept_letter(state, jobs) == (None, 1)  # only E stays, which doesn't say


def test_make_wheel_pictures_draws_a_wheels_titles_at_the_kept_size(cabinet, monkeypatch):
    _games(cabinet, LATER)
    drawn = []
    real = titleart.draw_title
    monkeypatch.setattr(titleart, "draw_title",
                        lambda title, *a, **kw: drawn.append((title, kw.get("letter"))) or real(title, *a, **kw))
    jobs, _hidden = genmedia.plan_wheel_pictures(genmedia.wheel_state(cabinet, WHEEL))
    stage = genmedia.Stage.create(genmedia.stage_root(cabinet), "wheel pictures")
    assert genmedia.make_wheel_pictures(stage, jobs, config=cabinet, kept={WHEEL: 0.25}) == []
    assert drawn == [("Go", 0.25), ("Zap", 0.25)]
    assert {titleart.drawn_letter(stage.target(i)) for i in stage.items} == {0.25}

    drawn.clear()
    assert genmedia.make_wheel_pictures(stage, jobs, config=cabinet, kept={"Other": 0.25}) == []
    assert drawn == [("Go", _even(LATER)), ("Zap", _even(LATER))]   # another wheel's size isn't this one's
    drawn.clear()
    assert genmedia.make_wheel_pictures(stage, jobs, config=cabinet, kept={WHEEL: 0.25}, letters="each") == []
    assert drawn == [("Go", None), ("Zap", None)]


def test_a_title_too_long_for_the_kept_size_is_drawn_as_large_as_it_fits(tmp_path):
    long_title = "The Ultimate Doom - Thy Flesh Consumed"
    own = titleart.letter_share(long_title)
    kept = (own + titleart.letter_share("Go")) / 2
    assert own < kept < titleart.LARGEST_LETTER
    # Shrunk on its own, as far as it must (no warning: the longest titles of
    # every batch are): the same picture as drawn alone, which still says the
    # wheel's size, so it doesn't lower the size of the next batch.
    data = titleart.draw_title(long_title, letter=kept)
    assert _pixels(data) == _pixels(titleart.draw_title(long_title))
    assert titleart.drawn_letter(_write(tmp_path / "long.png", data)) == kept
    # A short title is held to the wheel's size.
    assert _pixels(titleart.draw_title("Go", letter=own)) != _pixels(titleart.draw_title("Go"))


# ─── the whole run ───────────────────────────────────────────────────────────

def test_games_added_later_get_the_letter_size_of_the_titles_drawn_before(cabinet):
    first = _run("--put-in", "--apply")
    assert "5 file(s) put in" in first.output and "drawn before" not in first.output
    size = _even(FIRST)
    assert size < _even(LATER)        # a batch of only the new games would get larger letters
    folder = _folder(cabinet)

    _games(cabinet, FIRST + LATER)    # two games added to the wheel
    later = _run("--put-in", "--apply")
    assert "2 wheel picture(s) to make" in later.output and "2 file(s) put in" in later.output
    for name in LATER:
        # Drawn at the first batch's size, not at a size of their own.
        assert _pixels(folder / f"{name}.png") != _pixels(titleart.draw_title(name, letter=_even(LATER)))
        assert _pixels(folder / f"{name}.png") == _pixels(titleart.draw_title(name, letter=size))
    assert f"{WHEEL}: letters as tall as its 5 title(s) drawn before ({size * 100:.1f} %" in later.output
    assert {titleart.drawn_letter(folder / f"{n}.png") for n in FIRST + LATER} == {size}
    # The dry run says it too.
    _games(cabinet, FIRST + LATER + ["Quake"])
    assert f"{WHEEL}: letters as tall as its 7 title(s) drawn before ({size * 100:.1f} %" in _run().output


def test_a_redraw_of_every_title_works_out_a_new_size_and_keeps_it(cabinet):
    _run("--put-in", "--apply")
    _games(cabinet, FIRST + LATER)
    _run("--put-in", "--apply")
    folder = _folder(cabinet)

    # One title drawn again: it keeps the wheel's size.
    one = _run("-g", "Go", "--redraw", "--put-in", "--apply")
    assert "letters as tall as its 6 title(s) drawn before" in one.output
    assert titleart.drawn_letter(folder / "Go.png") == _even(FIRST)

    # Every title drawn again, here in another look: a new size from all of
    # them, which they keep.
    out = _run("--redraw", "--effect", "glow", "--put-in", "--apply")
    assert "7 file(s) put in" in out.output and "drawn before" not in out.output
    new = titleart.even_letter(FIRST + LATER, SIZE, effect="glow")
    assert new != _even(FIRST)
    assert {titleart.drawn_letter(folder / f"{n}.png") for n in FIRST + LATER} == {new}
    _games(cabinet, FIRST + LATER + ["Quake"])
    assert f"letters as tall as its 7 title(s) drawn before ({new * 100:.1f} %" in _run().output


def test_titles_drawn_before_sizes_were_kept_are_named_and_the_batch_gets_its_own(cabinet):
    _run("--letters", "each", "--put-in", "--apply")      # like titles from an older SpinDoctor: no size in them
    folder = _folder(cabinet)
    assert {titleart.drawn_letter(folder / f"{n}.png") for n in FIRST} == {None}
    _games(cabinet, FIRST + LATER)
    out = _run("--put-in", "--apply").output
    assert "its 5 title(s) drawn before don't say their letter size" in out and "--redraw" in out
    assert {titleart.drawn_letter(folder / f"{n}.png") for n in LATER} == {_even(LATER)}
    # --letters each neither uses the wheel's size nor says anything about it.
    _games(cabinet, FIRST + LATER + ["Quake"])
    each = _run("--letters", "each", "--put-in", "--apply").output
    assert "drawn before" not in each and titleart.drawn_letter(folder / "Quake.png") is None


def test_a_wheel_with_nothing_drawn_before_says_nothing_about_it(cabinet):
    out = _run().output
    assert "5 wheel picture(s) to make" in out and "drawn before" not in out
