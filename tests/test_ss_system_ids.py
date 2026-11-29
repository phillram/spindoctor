"""ScreenScraper system ids for HyperSpin wheel names.

The table knew "ps vita" but not the wheel name "Sony PlayStation Vita", and
had no id for "Nokia N-Gage 2.0" or "Sony Playstation Minis", so `add-system`
asked ScreenScraper for none of their Main Menu media, and game lookups sent
no system. Ids as screenscraper.fr lists them: 62 "PS Vita", 30 "N-Gage",
172 "Playstation minis".
"""
from __future__ import annotations

import pytest

from spindoctor import scraper
from spindoctor.scraper import SCREENSCRAPER_SYSTEMS, ScreenScraperClient


@pytest.fixture(autouse=True)
def _no_system_overrides(monkeypatch):
    monkeypatch.setattr(scraper, "get_system_overrides", lambda: {})


@pytest.mark.parametrize("wheel,expected", [
    ("Sony PlayStation Vita", 62),
    ("PlayStation Vita", 62),
    ("PS Vita", 62),
    ("Nokia N-Gage 2.0", 30),
    ("Nokia N-Gage", 30),
    ("Sony Playstation Minis", 172),
    ("Sony PSP Minis", 172),
])
def test_hyperspin_wheel_names_resolve(wheel, expected):
    assert ScreenScraperClient("u", "p")._system_id(wheel) == expected


def test_names_are_lowercase():
    assert [n for n in SCREENSCRAPER_SYSTEMS if n != n.lower()] == []


def test_system_override_still_wins(monkeypatch):
    monkeypatch.setattr(scraper, "get_system_overrides",
                        lambda: {"Sony PlayStation Vita": {"screenscraper_id": 999}})
    assert ScreenScraperClient("u", "p")._system_id("Sony PlayStation Vita") == 999
