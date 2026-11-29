"""TheGamesDB platform ids for HyperSpin wheel names."""
from __future__ import annotations

import pytest

from spindoctor import scraper
from spindoctor.scraper import THEGAMESDB_PLATFORMS, TheGamesDBClient

# Every platform id on https://thegamesdb.net/list_platforms.php (2026-11-28).
TGDB_PLATFORM_IDS = {
    1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 20, 21, 22, 23,
    24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41,
    4911, 4912, 4913, 4914, 4915, 4916, 4917, 4918, 4919, 4920, 4921, 4922, 4923,
    4924, 4925, 4926, 4927, 4928, 4929, 4930, 4931, 4932, 4933, 4934, 4935, 4936,
    4937, 4938, 4939, 4940, 4941, 4942, 4943, 4944, 4945, 4946, 4947, 4948, 4949,
    4950, 4951, 4952, 4953, 4954, 4955, 4956, 4957, 4958, 4959, 4960, 4961, 4962,
    4963, 4964, 4965, 4966, 4967, 4968, 4969, 4970, 4971, 4972, 4973, 4974, 4975,
    4976, 4977, 4978, 4979, 4980, 4981, 4982, 4983, 4984, 4985, 4986, 4987, 4988,
    4989, 4990, 4991, 4992, 4993, 4994, 4995, 4996, 4997, 4998, 4999, 5000, 5001,
    5002, 5003, 5004, 5005, 5006, 5007, 5008, 5009, 5010, 5011, 5012, 5013, 5014,
    5015, 5016, 5017, 5018, 5019, 5020, 5021, 5022, 5023,
}


@pytest.fixture(autouse=True)
def _no_system_overrides(monkeypatch):
    monkeypatch.setattr(scraper, "get_system_overrides", lambda: {})


@pytest.mark.parametrize("wheel,expected", [
    # HyperSpin's own names for platforms TheGamesDB has
    ("Sony PSP", 13),
    ("NEC PC Engine", 34),
    ("NEC TurboGrafx-16", 34),
    ("NEC PC Engine-CD", 4955),
    ("NEC TurboGrafx-CD", 4955),
    ("NEC PC-FX", 4930),
    ("Nintendo Entertainment System", 7),
    ("Nintendo Famicom Disk System", 4936),
    ("Nintendo Game & Watch", 4950),
    ("Nintendo Pokemon Mini", 4957),
    ("Bandai WonderSwan", 4925),
    ("Bandai WonderSwan Color", 4926),
    ("Panasonic 3DO", 25),
    ("Commodore Amiga CD32", 4947),
    ("Mattel Intellivision", 32),
    ("SNK Neo Geo CD", 4956),
    ("SNK Neo Geo Pocket", 4922),
    ("SNK Neo Geo Pocket Color", 4923),
    ("MGT Sam Coupe", 4979),
    ("WoW Action Max", 4976),
    # Wheels whose games TheGamesDB files under another platform
    ("Nintendo DSi", 8),
    ("Nokia N-Gage 2.0", 4938),
    ("Sony Playstation Minis", 13),
    ("Nintendo 64DD", 3),
    ("Nintendo Satellaview", 6),
    ("Nintendo Sufami Turbo", 6),
    ("Microsoft MS-DOS", 1),
    ("NEC SuperGrafx", 34),
    ("Capcom Play System II", 23),
    ("Sega Model 2", 23),
    ("Sega Naomi", 23),
    ("Sammy Atomiswave", 23),
    ("Daphne", 23),
])
def test_hyperspin_wheel_names_resolve(wheel, expected):
    assert TheGamesDBClient("k")._platform_id(wheel) == expected


def test_every_id_is_a_thegamesdb_platform():
    unknown = {name: pid for name, pid in THEGAMESDB_PLATFORMS.items()
               if pid not in TGDB_PLATFORM_IDS}
    assert unknown == {}


def test_every_thegamesdb_platform_has_a_name():
    assert TGDB_PLATFORM_IDS - set(THEGAMESDB_PLATFORMS.values()) == set()


def test_names_are_lowercase():
    assert [n for n in THEGAMESDB_PLATFORMS if n != n.lower()] == []


def test_system_override_still_wins(monkeypatch):
    monkeypatch.setattr(scraper, "get_system_overrides",
                        lambda: {"Sony PSP": {"thegamesdb_id": 4915}})
    assert TheGamesDBClient("k")._platform_id("Sony PSP") == 4915
