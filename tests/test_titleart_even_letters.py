"""A wheel's drawn titles share one letter size, and lines end where phrases do.

On a real cabinet, the 166 titles drawn for a Nintendo DSi wheel came out at
any size: "Goony" filled its picture, while "House M.D. - Episode 1 -
Globetrotting" had letters a third as tall, broken as "House / M.D. -
Episode 1 / Globetrotting".
"""
from __future__ import annotations

import io

import pytest

from spindoctor import titleart

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


def _letter_height(data: bytes) -> int:
    img = Image.open(io.BytesIO(data))
    box = img.getchannel("A").getbbox()
    return box[3] - box[1]


def test_lines_end_where_phrases_do():
    text = "ZIMO - MAHJONG FANATIC"
    font = titleart.font_for(text)
    face = titleart._load(font, 100)
    # Room for "MAHJONG FANATIC" but not the whole title on one line, so both
    # two-line splits reach the largest letters: the one at the dash wins.
    width = int(face.getlength("MAHJONG FANATIC") * 1.2)
    assert face.getlength(text) > width * 1.05
    lines, size = titleart.layout(text, font, width, 1000, 100)
    assert lines == ["ZIMO", "MAHJONG FANATIC"] and size >= 98

    text = "TALES TO ENJOY! THE UGLY DUCKLING"
    width = int(max(face.getlength("TALES TO ENJOY!"), face.getlength("THE UGLY DUCKLING")) * 1.1)
    lines, _size = titleart.layout(text, font, width, 1000, 100)
    assert lines == ["TALES TO ENJOY!", "THE UGLY DUCKLING"]


def test_a_title_on_several_lines_keeps_no_dash_inside_one():
    text = "G.G SERIES - THE SPIKY BLOWFISH"
    font = titleart.font_for(text)
    face = titleart._load(font, 100)
    width = int(max(face.getlength("G.G SERIES - THE"), face.getlength("SPIKY BLOWFISH")) * 1.02)
    if face.getlength("THE SPIKY BLOWFISH") <= width * 1.03 or face.getlength("G.G SERIES") > width:
        pytest.skip("this font's widths don't make the case")
    # Two lines with the dash inside the first would have the largest
    # letters; the dash ends the first line instead.
    lines, _size = titleart.layout(text, font, width, 1000, 100)
    assert lines[0] == "G.G SERIES" and " ".join(lines[1:]) == "THE SPIKY BLOWFISH"
    # On one line the dash stays.
    one, _size = titleart.layout("G.G SERIES - Z-ONE", font, 100000, 1000, 100)
    assert one == ["G.G SERIES - Z-ONE"]


def test_even_letter_is_the_size_most_titles_reach():
    titles = ["Goony", "Astro", "Shapo", "Zimo - Mahjong Fanatic", "Absolute BrickBuster",
              "House M.D. - Episode 1 - Globetrotting", "Alt-Play - Jason Rohrer Anthology"]
    shares = sorted(titleart.letter_share(t) for t in titles)
    even = titleart.even_letter(titles)
    assert even == shares[round(0.2 * (len(titles) - 1))]
    assert shares[0] <= even < shares[-1] <= titleart.LARGEST_LETTER
    assert titleart.even_letter(["Goony"]) == titleart.letter_share("Goony")
    assert titleart.even_letter([]) == titleart.LARGEST_LETTER


def test_a_short_title_is_drawn_no_bigger_than_the_wheels_size():
    titles = ["Goony", "House M.D. - Episode 1 - Globetrotting", "Absolute BrickBuster"]
    even = titleart.even_letter(titles)
    own = _letter_height(titleart.draw_title("Goony"))
    capped = _letter_height(titleart.draw_title("Goony", letter=even))
    assert capped < own * 0.8
    # Titles that reach the size get the same letters.
    assert abs(_letter_height(titleart.draw_title("Shapo", letter=even)) - capped) <= 2


def test_a_glowing_style_measures_with_its_glow_margin():
    assert titleart.letter_share("Goony", style="vfd") <= titleart.letter_share("Goony", style="chrome")
    assert titleart.even_letter(["Goony", "Astro"], style="neon") == min(
        titleart.letter_share(t, style="neon") for t in ("Goony", "Astro"))


def test_a_picture_smaller_than_its_margins_reports_a_drawing_error():
    # --size accepts this size, but its margins leave a negative layout height.
    with pytest.raises(titleart.TitleArtError, match="no room"):
        titleart.draw_title("Goony", size=(400, 10))
