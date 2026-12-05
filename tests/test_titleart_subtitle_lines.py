"""A drawn title's subtitle starts a line of its own, and its dash is left out.

On a real PlayStation Vita wheel, drawn titles that took two or three lines
kept the subtitle's dash inside a line when that gave larger letters
("Assassin's Creed" / "III - Liberation", "Atelier" / "Ayesha Plus - The" /
"Alchemist of Dusk"), and drawn alone one left "The" on a line of its own
("Atelier Ayesha Plus" / "The" / "Alchemist of Dusk").
"""
from __future__ import annotations

import pytest

from spindoctor import titleart

pytest.importorskip("PIL")


def _face(text):
    font = titleart.font_for(text)
    return font, titleart._load(font, 100)


def _height(lines: int) -> int:
    """A box that fits *lines* lines at letters 100 high, and no more."""
    return int(100 * titleart._LINE * lines) + 2


def test_the_dash_starts_a_line_even_when_a_split_with_it_inside_one_is_larger():
    text = "ASSASSIN'S CREED III - LIBERATION"
    font, face = _face(text)
    width = int(face.getlength("ASSASSIN'S CREED III") * 0.93)
    if max(face.getlength("ASSASSIN'S CREED"), face.getlength("III - LIBERATION")) > width:
        pytest.skip("this font's widths don't make the case")
    # "Assassin's Creed" / "III - Liberation" fits the largest letters; with
    # the subtitle on a line of its own they're 7 % smaller, and three lines
    # don't fit the height.
    lines, size = titleart.layout(text, font, width, _height(2), 100)
    assert lines == ["ASSASSIN'S CREED III", "LIBERATION"]
    assert 90 <= size <= 93


def test_the_main_title_and_the_subtitle_stay_whole_unless_much_too_long():
    text = "ATELIER AYESHA PLUS - THE ALCHEMIST OF DUSK"
    font, face = _face(text)
    main, sub = face.getlength("ATELIER AYESHA PLUS"), face.getlength("THE ALCHEMIST OF DUSK")
    if not 0.86 <= main / sub < 0.98:
        pytest.skip("this font's widths don't make the case")
    # Splitting the subtitle as well would make the letters a little larger
    # (main fills the width), not enough to break it.
    lines, _size = titleart.layout(text, font, int(main) + 1, 1000, 100)
    assert lines == ["ATELIER AYESHA PLUS", "THE ALCHEMIST OF DUSK"]

    # A subtitle much longer than the main title is split on its own.
    text = "ANOTHER WORLD - 20TH ANNIVERSARY EDITION"
    font, face = _face(text)
    width = int(face.getlength("20TH ANNIVERSARY")) + 1
    if face.getlength("ANOTHER WORLD") > width or face.getlength("20TH ANNIVERSARY EDITION") * 0.8 < width:
        pytest.skip("this font's widths don't make the case")
    lines, _size = titleart.layout(text, font, width, 1000, 100)
    assert lines == ["ANOTHER WORLD", "20TH ANNIVERSARY", "EDITION"]


def test_a_split_subtitle_leaves_no_the_alone_on_a_line():
    text = "E.T. - THE EXTRA-TERRESTRIAL"
    font, face = _face(text)
    # "The" / "Extra-Terrestrial" would have larger letters, but "The" alone
    # reads as the end of the line above.
    lines, _size = titleart.layout(text, font, int(face.getlength("EXTRA-TERRESTRIAL")) + 1, 1000, 100)
    assert lines == ["E.T.", "THE EXTRA-TERRESTRIAL"]


def test_among_equally_large_splits_no_the_is_left_alone_on_a_line():
    text = "STREET FIGHTER II: THE WORLD WARRIOR"
    font, face = _face(text)
    width = int(max(face.getlength("STREET FIGHTER II:"), face.getlength("WORLD WARRIOR"))) + 1
    if face.getlength("THE WORLD WARRIOR") < width * 1.03:
        pytest.skip("this font's widths don't make the case")
    # Three lines fit the largest letters, and both splits of the rest end
    # the first line at ":".
    lines, _size = titleart.layout(text, font, width, _height(3), 100)
    assert lines == ["STREET FIGHTER II:", "THE WORLD", "WARRIOR"]
    # Alone on the first line, "The" is fine.
    lines, _size = titleart.layout("THE TERMINATOR", font, int(face.getlength("TERMINATOR")) + 1, 1000, 100)
    assert lines == ["THE", "TERMINATOR"]


def test_more_subtitles_than_lines_are_still_laid_out():
    text = "ONE - TWO - THREE - FOUR - FIVE"
    font, face = _face(text)
    lines, size = titleart.layout(text, font, int(face.getlength("THREE - FOUR")) + 1, 1000, 100)
    assert 1 < len(lines) <= 4 and size > 8
    assert " ".join(lines).replace(" - ", " ").split() == ["ONE", "TWO", "THREE", "FOUR", "FIVE"]


@pytest.mark.parametrize("main_words", [18, 19, 20])
def test_grouping_a_long_title_keeps_the_subtitle_boundary(main_words):
    # More than 36 words are grouped three at a time. A dash in the middle
    # of one such group must still be a possible line break.
    main = " ".join(["MAIN"] * main_words)
    subtitle = " ".join(["SUBTITLE"] * 19)
    text = main + " - " + subtitle
    font, face = _face(text)
    lines, _size = titleart.layout(text, font, int(face.getlength(subtitle) / 2), 1000, 100)
    assert 1 < len(lines) <= 4
    assert not any("-" in line for line in lines)
    assert " ".join(lines) == main + " " + subtitle
