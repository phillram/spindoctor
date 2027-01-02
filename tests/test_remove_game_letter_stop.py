"""Removing a game keeps HyperSpin's letter-jump stop for its letter.

HyperSpin's letter jump stops only at entries marked ``index="true"``, with
``image="<character>"`` naming the letter picture; HyperList marks the first
game of each first character. ``remove_game`` used to delete a marked entry,
marker and all, so ``game remove``, ``update-db --remove-orphans`` and the
rename paths left its letter with no stop. The marker now moves to the next
game filed under the same first character (the first character of the
description, lower case, as ``doctor``'s letter-art check reads it).
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import config, database, edit
from spindoctor.cli import cli
from spindoctor.database import GameEntry, HyperspinDatabase
from tests.helpers import build_nes_library

try:
    import lxml  # noqa: F401
    HAS_LXML = True
except ImportError:
    HAS_LXML = False


def _hyperlist(*games):
    """A HyperList-style list: ``(name, description, image)``, image None for no stop."""
    rows = ['<?xml version="1.0"?>', "<menu>", "  <header>",
            "    <listname>Test</listname>", "  </header>"]
    for name, description, image in games:
        index = "" if image is None else "true"
        rows.append(f'  <game name="{name}" index="{index}" image="{image or ""}">')
        rows.append(f"    <description>{description}</description>")
        rows.append("    <enabled>Yes</enabled>")
        rows.append("  </game>")
    rows.append("</menu>")
    return "\r\n".join(rows) + "\r\n"


def _write(path: Path, *games) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_hyperlist(*games).encode("utf-8"))
    return path


def _stops(path: Path) -> dict:
    """``{name: image}`` of the saved list's letter-jump stops."""
    root = ET.parse(path).getroot()
    return {g.get("name"): g.get("image") for g in root.findall("game")
            if g.get("index") == "true"}


def _remove(path: Path, *names) -> None:
    db = HyperspinDatabase("Test", path)
    db.load()
    for name in names:
        assert db.remove_game(name)
    db.save(backup=False)


A_TO_C = (
    ("Aliens", "Aliens", "a"),
    ("Arkanoid", "Arkanoid", None),
    ("Asteroids", "Asteroids", None),
    ("Bomb Jack", "Bomb Jack", "b"),
    ("Bubble Bobble", "Bubble Bobble", None),
    ("Contra", "Contra", "c"),
)


@pytest.fixture(params=["lxml", "stdlib"])
def backend(request, monkeypatch):
    if request.param == "stdlib":
        monkeypatch.setattr(database, "_LET", None)
    elif not HAS_LXML:
        pytest.skip("lxml not installed")


def test_the_marker_moves_to_the_next_game_with_the_same_letter(tmp_path, backend):
    path = _write(tmp_path / "list.xml", *A_TO_C)

    _remove(path, "Aliens")

    assert _stops(path) == {"Arkanoid": "a", "Bomb Jack": "b", "Contra": "c"}
    games = HyperspinDatabase("Test", path).games()
    assert "Aliens" not in games
    assert games["Asteroids"].extra_attrs == {"index": "", "image": ""}


def test_the_marker_goes_with_the_last_game_of_its_letter(tmp_path, backend):
    path = _write(tmp_path / "list.xml", *A_TO_C)

    _remove(path, "Contra")

    assert _stops(path) == {"Aliens": "a", "Bomb Jack": "b"}


def test_removing_an_unmarked_game_moves_no_marker(tmp_path, backend):
    path = _write(tmp_path / "list.xml", *A_TO_C)

    _remove(path, "Arkanoid", "Bubble Bobble")

    assert _stops(path) == {"Aliens": "a", "Bomb Jack": "b", "Contra": "c"}
    assert HyperspinDatabase("Test", path).get("Asteroids").extra_attrs == {
        "index": "", "image": ""}


INITIALS = (
    ("$100,000 Pyramid (USA)", "$100,000 Pyramid (USA)", "$"),
    ("'Twas the Night Before Christmas (USA)", "'Twas the Night Before Christmas (USA)", "'"),
    ("1942", "1942", "1"),
    ("1943 Kai (Japan)", "1943 Kai (Japan)", None),
    ("2020 Super Baseball", "2020 Super Baseball", "2"),
    ("Tekken", "Tekken", "t"),
    ("tetris", "tetris", None),
    ("lbh", "The Last Bounty Hunter", None),
    ("Lode Runner", "Lode Runner", "l"),
)
INITIAL_STOPS = {
    "$100,000 Pyramid (USA)": "$",
    "'Twas the Night Before Christmas (USA)": "'",
    "1942": "1",
    "2020 Super Baseball": "2",
    "Tekken": "t",
    "Lode Runner": "l",
}


@pytest.mark.parametrize("removed,moved", [
    # Each digit is a character of its own: "1943" gets the "1", not "2020".
    (("1942",), {"1943 Kai (Japan)": "1"}),
    # No other "$" game: the marker goes, and "'" keeps its own.
    (("$100,000 Pyramid (USA)",), {}),
    # Case doesn't matter: "tetris" is a "t" game like "Tekken".
    (("Tekken",), {"tetris": "t"}),
    # "The ..." is filed under "t", by its description, not its name "lbh".
    (("Tekken", "tetris"), {"lbh": "t"}),
])
def test_digits_symbols_and_the_follow_the_letter_art_rule(tmp_path, removed, moved):
    path = _write(tmp_path / "list.xml", *INITIALS)

    _remove(path, *removed)

    want = {n: i for n, i in INITIAL_STOPS.items() if n not in removed}
    want.update(moved)
    assert _stops(path) == want


def test_the_letter_art_check_and_the_marker_rule_agree():
    """``doctor``'s letter art reads the description's first character, lower case."""
    rule = database.letter_stop_char
    assert rule(GameEntry(name="lbh", description="The Last Bounty Hunter")) == "t"
    assert rule(GameEntry(name="38AmbushAlley", description=".38 Ambush Alley")) == "."
    assert rule(GameEntry(name="Zork", description="")) == "z"
    assert rule(GameEntry(name="x", description="  4-TRIS (World)")) == "4"


def test_a_letter_that_still_has_a_stop_gets_no_second_one(tmp_path):
    path = _write(tmp_path / "list.xml",
                  ("Galaga", "Galaga", "g"), ("Gauntlet", "Gauntlet", "g"),
                  ("Gyruss", "Gyruss", None))

    _remove(path, "Galaga")

    assert _stops(path) == {"Gauntlet": "g"}


def test_a_list_out_of_order_wraps_round_to_an_earlier_game(tmp_path):
    path = _write(tmp_path / "list.xml",
                  ("Rygar", "Rygar", None), ("Defender", "Defender", "d"),
                  ("Rampage", "Rampage", "r"))

    _remove(path, "Rampage")

    assert _stops(path) == {"Rygar": "r", "Defender": "d"}


def test_a_held_entry_sees_its_new_marker(tmp_path):
    db = HyperspinDatabase("Test", tmp_path / "missing.xml")
    db.upsert_game(GameEntry(name="Aliens", extra_attrs={"index": "true", "image": "a"}))
    arkanoid = GameEntry(name="Arkanoid")
    db.upsert_game(arkanoid)

    db.remove_game("Aliens")

    assert arkanoid.extra_attrs == {"index": "true", "image": "a"}


def test_a_new_order_moves_each_stop_to_the_first_game_of_its_letter(tmp_path, backend):
    """Sorting left it on the old game, so the jump landed in the middle of a letter."""
    path = _write(tmp_path / "list.xml",
                  ("Ninja", "Ninja", "n"), ("lbh", "The Ace Hunter", None), ("Asteroids", "Asteroids", "a"),
                  ("Tetris", "Tetris", "t"), ("Alien", "Alien", None), ("Tapper", "Tapper", None),
                  ("Zap", "Zap", "z"), ("Zork", "Zork", "z"), ("Yar", "Yar", "9"), ("Yak", "Yak", None))
    db = HyperspinDatabase("Test", path)
    games = db.games()
    db.reorder_games(sorted(games, key=lambda n: database.game_sort_key(n, games[n].description)))
    db.save(backup=False)

    # "The Ace Hunter" is among the A's now, so it isn't where "t" begins. Two
    # stops for one letter, and a stop with another picture, were made by hand.
    assert _stops(path) == {"Ninja": "n", "Alien": "a", "Tapper": "t", "Zap": "z", "Zork": "z", "Yar": "9"}
    assert HyperspinDatabase("Test", path).get("Asteroids").extra_attrs == {"index": "", "image": ""}


def _nes_list(tmp_path):
    cfg = build_nes_library(tmp_path)
    path = Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml"
    _write(path, *A_TO_C)
    return path


def test_game_remove_keeps_the_letter_stop(tmp_path, config_home):
    path = _nes_list(tmp_path)

    result = CliRunner().invoke(cli, ["game", "remove", "--system", "nes", "Aliens", "--apply"])

    assert result.exit_code == 0, result.output
    assert _stops(path) == {"Arkanoid": "a", "Bomb Jack": "b", "Contra": "c"}


def test_update_db_remove_orphans_keeps_the_letter_stop(tmp_path, config_home):
    path = _nes_list(tmp_path)
    roms = path.parents[3] / "roms" / "nes"
    for rom in roms.iterdir():
        rom.unlink()
    for name, _description, _image in A_TO_C:
        if name != "Aliens":
            (roms / f"{name}.nes").write_text("rom", encoding="utf-8")

    result = CliRunner().invoke(cli, ["update-db", "--system", "nes", "--remove-orphans",
                                      "--apply"])

    assert result.exit_code == 0, result.output
    assert _stops(path) == {"Arkanoid": "a", "Bomb Jack": "b", "Contra": "c"}


def _pc_cabinet(tmp_path, *games):
    hs = tmp_path / "hs"
    path = _write(hs / "Databases" / "PC" / "PC.xml", *games)
    cfg = config.Config(hyperspin_dir=str(hs), roms_dir=str(tmp_path / "roms"))
    return cfg, path


def _rename(cfg, tmp_path, old, new, **kwargs):
    plan = edit.plan_rename(cfg, "PC", old, new, **kwargs)
    return edit.apply_rename(plan, cfg, manifest_dir=tmp_path / "manifests")[1]


def test_rename_leaves_one_stop_for_the_letter(isolated_config, tmp_path):
    cfg, path = _pc_cabinet(tmp_path, *A_TO_C)

    manifest = _rename(cfg, tmp_path, "Aliens", "Aliens (USA)")

    # It is still the first game of its letter, in the place it had.
    assert _stops(path) == {"Aliens (USA)": "a", "Bomb Jack": "b", "Contra": "c"}

    edit.undo_rename(manifest, cfg)

    assert _stops(path) == {"Aliens": "a", "Bomb Jack": "b", "Contra": "c"}


def test_renaming_the_only_game_of_a_letter_keeps_its_stop(isolated_config, tmp_path):
    cfg, path = _pc_cabinet(tmp_path, *A_TO_C)

    manifest = _rename(cfg, tmp_path, "Contra", "Contra (USA)")

    assert _stops(path) == {"Aliens": "a", "Bomb Jack": "b", "Contra (USA)": "c"}

    edit.undo_rename(manifest, cfg)

    assert _stops(path) == {"Aliens": "a", "Bomb Jack": "b", "Contra": "c"}


def test_a_rename_to_another_letter_leaves_the_old_stop_in_the_list(isolated_config, tmp_path):
    cfg, path = _pc_cabinet(tmp_path, *A_TO_C)

    _rename(cfg, tmp_path, "Aliens", "Xenon", new_display_name="Xenon")

    assert _stops(path) == {"Arkanoid": "a", "Bomb Jack": "b", "Contra": "c"}


def test_a_clone_adds_no_second_stop(isolated_config, tmp_path):
    cfg, path = _pc_cabinet(tmp_path, *A_TO_C)

    _rename(cfg, tmp_path, "Aliens", "Aliens (Hack)", clone=True)

    assert _stops(path) == {"Aliens": "a", "Bomb Jack": "b", "Contra": "c"}
