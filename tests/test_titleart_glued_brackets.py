"""Drawn wheel titles: which brackets are tags.

`titleart.display_title` drops "(USA)"-style tags from the title it draws. It
took any bracket for one, also a bracket glued to a word, and stopped at the
first ")", so on a real wheel of Doom mods "Deadliest Dem(o(li)ti)on" was drawn
"DEADLIEST DEMTI)ON". And "(Episode 1)" was dropped like a region tag while
"(Disk 2)" and "(Part 2)" were kept, so a game's episodes looked the same.
"""
from __future__ import annotations

import pytest

from spindoctor import titleart


@pytest.mark.parametrize("description, title", [
    ("Deadliest Dem(o(li)ti)on", "Deadliest Dem(o(li)ti)on"),
    ("Deadliest Dem(o(li)ti)on (USA)", "Deadliest Dem(o(li)ti)on"),
    ("Foo(bar)(baz)", "Foo(bar)(baz)"),
    ("Super Mario Bros.(USA)", "Super Mario Bros.(USA)"),
    ("Game (Hack (v2))", "Game (Hack (v2))"),
])
def test_a_bracket_glued_to_a_word_is_drawn(description, title):
    drawn = titleart.display_title(description)
    assert drawn == title
    assert drawn.count("(") == drawn.count(")")


@pytest.mark.parametrize("description, title", [
    ("Orbit Runner (USA) (Rev 1)", "Orbit Runner"),
    ("Pixel Rally (Disk 2 of 3) (PD)", "Pixel Rally - Disk 2"),
    ("Title (1990)(Publisher)(Disk 1 of 2)", "Title - Disk 1"),
    ("Pixel Rally [b1]", "Pixel Rally"),
    ("[BIOS] Sample", "Sample"),
    ("(Untitled)", "(Untitled)"),
    ("Sample Quest, The (Europe)", "The Sample Quest"),
])
def test_tags_after_a_space_or_a_tag_are_dropped_as_before(description, title):
    assert titleart.display_title(description) == title


@pytest.mark.parametrize("description, title", [
    ("Bellatrix - Tales of Orionis (Episode 1)", "Bellatrix - Tales of Orionis - Episode 1"),
    ("Saga (Chapter 2) (USA)", "Saga - Chapter 2"),
    ("Saga (Ep. 3)", "Saga - Ep. 3"),
    ("Saga (Ep 4)", "Saga - Ep 4"),
])
def test_episodes_and_chapters_are_kept_like_disks(description, title):
    assert titleart.display_title(description) == title


@pytest.mark.parametrize("description, title", [
    ("Pixel Rally (Disk1)", "Pixel Rally - Disk1"),
    ("Pixel Rally (Disc 2)", "Pixel Rally - Disc 2"),
    ("Pixel Rally (Side A)", "Pixel Rally - Side A"),
    ("Pixel Rally (Tape 2 of 2)", "Pixel Rally - Tape 2"),
    ("Pixel Rally (Part 2)", "Pixel Rally - Part 2"),
    ("Pixel Rally (Vol. 2)", "Pixel Rally - Vol. 2"),
    ("Pixel Rally (Volume 3)", "Pixel Rally - Volume 3"),
    ("Pixel Rally (Cart 2)", "Pixel Rally - Cart 2"),
    ("Pixel Rally (Cassette 1)", "Pixel Rally - Cassette 1"),
    ("Pixel Rally (Program 2)", "Pixel Rally - Program 2"),
])
def test_the_part_words_are_still_kept(description, title):
    assert titleart.display_title(description) == title


@pytest.mark.parametrize("description", [
    "Electronic Football (Epoch)",
    "Pixel Rally (Party Edition)",
    "Pixel Rally (Cartoon Network)",
    "Pixel Rally (Sidekick)",
    "Pixel Rally (Tapestry)",
    "Pixel Rally (Programmer's Cut)",
])
def test_a_word_that_only_starts_like_a_part_word_is_dropped(description):
    assert titleart.display_title(description) == description.split(" (")[0]


def test_tell_apart_ignores_glued_brackets():
    # The glued "(a)" is part of the title, not something that tells them apart;
    # the regions don't either.
    assert titleart.tell_apart(["Foo(a) (USA)", "Foo(a) (Europe)"], "Foo(a)") == ["Foo(a)", "Foo(a)"]


def test_tell_apart_still_uses_real_tags():
    assert titleart.tell_apart(["Dem(o) (Conic)", "Dem(o) (Epoch)"], "Dem(o)") == [
        "Dem(o) - Conic", "Dem(o) - Epoch"]
    assert titleart.tell_apart(["Game (1990)(Alpha Soft)", "Game (1990)(Beta Soft)"], "Game") == [
        "Game - Alpha Soft", "Game - Beta Soft"]
