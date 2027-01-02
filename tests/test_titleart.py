"""Drawing titles and "not found" cards."""
from __future__ import annotations

import io

import pytest

from spindoctor import titleart

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


@pytest.mark.parametrize("description, name, title", [
    ("Orbit Runner (USA) (Rev 1)", "orbit", "Orbit Runner"),
    ("Sample Quest, The (Europe)", "", "The Sample Quest"),
    ("Sample Quest, The - Part Two (USA)", "", "The Sample Quest - Part Two"),
    ("Pixel Rally (Disk 2 of 3) (PD)", "", "Pixel Rally - Disk 2"),
    ("Pixel Rally (Side B)", "", "Pixel Rally - Side B"),
    ("Pixel Rally [b1]", "", "Pixel Rally"),
    ("", "pixelrally", "pixelrally"),
    ("[BIOS] Sample", "", "Sample"),
    ("(Untitled)", "", "(Untitled)"),
    ("Comma, Not an Article", "", "Comma, Not an Article"),
])
def test_display_title(description, name, title):
    assert titleart.display_title(description, name) == title


def _open(data: bytes):
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


@pytest.mark.parametrize("style", sorted(titleart.STYLES))
def test_a_drawn_title_is_a_transparent_png_of_the_asked_size(style):
    img = _open(titleart.draw_title("Orbit Runner", style, (400, 175)))
    assert img.format == "PNG" and img.mode == "RGBA" and img.size == (400, 175)
    assert img.info["Software"] == "SpinDoctor"
    alpha = img.getchannel("A")
    box = alpha.getbbox()
    assert box and alpha.getpixel((0, 0)) == 0 and alpha.getpixel((399, 174)) == 0
    # The letters fill the picture and don't touch its edge.
    assert box[0] > 0 and box[1] > 0 and box[2] < 400 and box[3] < 175
    assert box[2] - box[0] > 200 or box[3] - box[1] > 100


@pytest.mark.parametrize("style", sorted(titleart.GLOWS))
def test_lit_display_styles_glow_in_their_color(style):
    img = _open(titleart.draw_title("Orbit Runner", style, (400, 175)))
    glow = titleart.GLOWS[style]
    halo = [px for px in img.getdata() if 20 < px[3] < 200]         # round the letters, half see-through
    assert len(halo) > 2000
    # Mostly the glow's own color, not the dark shadow other styles cast.
    tinted = sum(1 for px in halo if sum(abs(a - b) for a, b in zip(px[:3], glow)) < 120)
    assert tinted > len(halo) * 0.5
    plain = _open(titleart.draw_title("Orbit Runner", "chrome", (400, 175)))
    assert not any(sum(abs(a - b) for a, b in zip(px[:3], glow)) < 120 for px in plain.getdata() if 20 < px[3] < 200)


def test_own_colors_and_glow_override_the_style():
    plain = _open(titleart.draw_title("Orbit Runner", "chrome", (400, 175)))
    red = _open(titleart.draw_title("Orbit Runner", "chrome", (400, 175),
                                    colors=[(255, 0, 0), (200, 0, 0), (120, 0, 0)]))
    assert plain.tobytes() != red.tobytes()
    reds = [px for px in red.getdata() if px[3] == 255 and px[0] > 100 and px[1] < 40 and px[2] < 40]
    assert len(reds) > 1000
    glowing = _open(titleart.draw_title("Orbit Runner", "chrome", (400, 175), effect="glow", glow_color=(0, 255, 0)))
    assert sum(1 for px in glowing.getdata() if 20 < px[3] < 200 and px[1] > 150 and px[0] < 100) > 1000
    # The three effects differ; "style" is the style's own (vfd glows, chrome casts a shadow).
    drawn = {e: titleart.draw_title("Orbit Runner", "vfd", (400, 175), effect=e) for e in titleart.EFFECTS}
    assert len(set(drawn.values())) == 3
    assert titleart.draw_title("Orbit Runner", "vfd", (400, 175)) == drawn["glow"]
    assert titleart.draw_title("Orbit Runner", "chrome", (400, 175)) == titleart.draw_title(
        "Orbit Runner", "chrome", (400, 175), effect="shadow")
    flat = _open(drawn["flat"])                 # the edge only: nothing half see-through round it
    assert sum(1 for px in flat.getdata() if 20 < px[3] < 200) < sum(1 for px in _open(drawn["shadow"]).getdata()
                                                                    if 20 < px[3] < 200)
    with pytest.raises(titleart.TitleArtError, match="three colors"):
        titleart.draw_title("Orbit Runner", colors=[(0, 0, 0)])
    with pytest.raises(titleart.TitleArtError, match="Unknown effect"):
        titleart.draw_title("Orbit Runner", effect="sparkle")


def test_colors_are_read_and_written():
    assert titleart.parse_color("#33ccff") == (51, 204, 255) == titleart.parse_color("33CCFF")
    assert titleart.parse_color("#3cf") == (51, 204, 255)
    assert titleart.color_text((51, 204, 255)) == "#33ccff"
    with pytest.raises(titleart.TitleArtError, match="isn't a color"):
        titleart.parse_color("blue-ish")


def test_installed_fonts_go_by_their_names(tmp_path, monkeypatch):
    real = titleart.font_for("A")
    if real is None or real.suffix.lower() != ".ttf":
        pytest.skip("no TrueType font here to copy")
    (tmp_path / "copy.ttf").write_bytes(real.read_bytes())
    (tmp_path / "broken.ttf").write_bytes(b"not a font")
    monkeypatch.setattr(titleart, "_font_dirs", lambda: [tmp_path])
    titleart.installed_fonts.cache_clear()
    try:
        fonts = titleart.installed_fonts()
        assert fonts["broken"] == tmp_path / "broken.ttf"           # unreadable: its file name
        named = [n for n, p in fonts.items() if p == tmp_path / "copy.ttf"]
        assert named and named[0] != "copy"                         # readable: the name it shows
        assert titleart.find_font(named[0]) == tmp_path / "copy.ttf"
    finally:
        titleart.installed_fonts.cache_clear()


def test_a_font_without_the_titles_letters_gives_way(tmp_path, monkeypatch):
    """A Japanese title in Impact was a row of empty boxes."""
    class Mask(bytes):
        size = (1, 1)

    class Face:
        def __init__(self, letters):
            self.letters = letters

        def getmask(self, c):
            return Mask((c if c in self.letters else "box").encode())

    mine, gothic, other = tmp_path / "mine.ttf", tmp_path / "gothic.ttc", tmp_path / "other.ttf"
    faces = {mine: Face("ABC1"), gothic: Face("ABC\u30a2"), other: Face("ABC1\u00c9")}
    monkeypatch.setattr(titleart, "_load", lambda path, _size: faces[path])
    monkeypatch.setattr(titleart, "_first_font", lambda names: gothic if names is titleart._CJK_FONTS else other)
    titleart._has_letter.cache_clear()
    try:
        assert titleart.font_for("ABC 1", mine) == mine
        assert titleart.font_for("A \u30a2", mine) == gothic
        assert titleart.font_for("A\u00c9", mine) == other
        assert titleart.font_for("A\u0416", mine) == mine         # nobody has it: the font that was asked for
    finally:
        titleart._has_letter.cache_clear()


def test_fonts_can_be_named(tmp_path, monkeypatch):
    for name in ("Fancy.TTF", "other.otf", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.setattr(titleart, "_font_dirs", lambda: [tmp_path])
    assert titleart.find_font("fancy") == tmp_path / "Fancy.TTF"
    assert titleart.find_font("FANCY.ttf") == tmp_path / "Fancy.TTF"
    assert titleart.find_font("other") == tmp_path / "other.otf"
    assert titleart.find_font(str(tmp_path / "notes.txt")) == tmp_path / "notes.txt"   # a path is used as it is
    with pytest.raises(titleart.TitleArtError, match="No font 'notes'"):
        titleart.find_font("notes")


def test_styles_differ_and_drawing_is_repeatable():
    one, two = (titleart.draw_title("Orbit Runner", s) for s in ("gold", "chrome"))
    assert one != two
    assert titleart.draw_title("Orbit Runner", "gold") == one


@pytest.mark.parametrize("title", ["X", "A" * 40, "word " * 60, "Pixel Rally - Disk 2", "ドラゴン"])
def test_any_title_fits(title):
    if titleart.font_for(title) is None and not title.isascii():
        pytest.skip("no font with these letters here")
    img = _open(titleart.draw_title(title, size=(300, 120)))
    box = img.getchannel("A").getbbox()
    assert box and box[0] >= 0 and box[2] <= 300 and box[3] <= 120


def test_long_titles_are_split_into_balanced_lines():
    lines, size = titleart.layout("The Sample Quest of the Clockwork Kings",
                                  titleart.font_for("The"), 384, 159, 100)
    assert 2 <= len(lines) <= 4 and size >= 8
    assert " ".join(lines) == "The Sample Quest of the Clockwork Kings"
    dashed, _size = titleart.layout("Pixel Rally - Part Two", titleart.font_for("P"), 200, 159, 100)
    assert all(not line.startswith("-") and not line.endswith("-") for line in dashed)


def test_bad_requests_say_why(tmp_path):
    with pytest.raises(titleart.TitleArtError, match="Unknown style"):
        titleart.draw_title("Orbit Runner", "plaid")
    with pytest.raises(titleart.TitleArtError, match="no title"):
        titleart.draw_title("   ")
    bad = tmp_path / "bad.ttf"
    bad.write_bytes(b"not a font")
    with pytest.raises(titleart.TitleArtError, match="Can't use the font"):
        titleart.draw_title("Orbit Runner", font=bad)
    with pytest.raises(titleart.TitleArtError, match="Unknown background"):
        titleart.draw_card("No video found", background="plaid")


def test_without_pillow_it_says_how_to_get_it(monkeypatch):
    monkeypatch.setattr(titleart, "pillow_available", lambda: False)
    with pytest.raises(titleart.TitleArtError, match="Pillow"):
        titleart.draw_title("Orbit Runner")


@pytest.mark.parametrize("background", titleart.BACKGROUNDS)
def test_cards_are_opaque_and_carry_the_title(background):
    plain = _open(titleart.draw_card("No video found", background=background))
    titled = _open(titleart.draw_card("No video found", "Orbit Runner", background))
    assert plain.size == titled.size == titleart.CARD_SIZE and plain.mode == "RGB"
    rgb = titled.tobytes()
    yellow = sum(1 for r, g, b in zip(rgb[0::3], rgb[1::3], rgb[2::3]) if r > 230 and 180 < g < 225 and b < 120)
    assert yellow > 200  # the title's color


def test_games_sharing_a_title_are_told_apart_by_what_differs():
    assert titleart.tell_apart(["Electronic Football (handheld, Conic)", "Electronic Football (handheld, Epoch)"],
                               "Electronic Football") == ["Electronic Football - Conic", "Electronic Football - Epoch"]
    # A game's regional copies and revisions keep one picture.
    assert titleart.tell_apart(["Tetris (USA)", "Tetris (Europe) (Rev 1)"], "Tetris") == ["Tetris", "Tetris"]
    assert titleart.tell_apart(["Pac-Man (Coleco)", "Pac-Man"], "Pac-Man") == ["Pac-Man - Coleco", "Pac-Man"]
