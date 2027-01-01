"""XML round-trip tests for HyperspinDatabase.

When ``lxml`` is installed, comments and unknown attributes/elements added by
HyperHQ or other tools must survive a save() round-trip.
"""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes
from tests.helpers import freeze_time as _freeze_time

from spindoctor import database

import random
import textwrap
from dataclasses import replace

import pytest

from spindoctor.database import GameEntry, HyperspinDatabase

try:
    import lxml  # noqa: F401
    HAS_LXML = True
except ImportError:
    HAS_LXML = False


SAMPLE_XML = textwrap.dedent("""\
    <?xml version="1.0"?>
    <menu>
      <header>
        <listname>MAME</listname>
        <listversion>2.0</listversion>
      </header>
      <!-- HyperHQ added: leave this comment alone -->
      <game name="1942" custom_attr="hq-edited">
        <description>1942</description>
        <manufacturer>Capcom</manufacturer>
        <year>1984</year>
        <genre>Shooter</genre>
        <enabled>Yes</enabled>
      </game>
      <game name="pacman">
        <description>Pac-Man</description>
        <manufacturer>Namco</manufacturer>
        <year>1980</year>
        <genre>Maze</genre>
        <enabled>Yes</enabled>
      </game>
    </menu>
    """)


def _write(tmp_path, content):
    p = tmp_path / "MAME.xml"
    p.write_text(content, encoding="utf-8")
    return p


@pytest.mark.parametrize("stdlib", [False, True])
def test_cloning_entry_preserves_unknown_children_and_comments(tmp_path, monkeypatch, stdlib):
    from spindoctor import database
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    elif not HAS_LXML:
        pytest.skip("lxml not installed")
    source = _write(tmp_path, """<menu><game name="original" custom="value">
      <description lang="en"> Original <b>bold</b> tail </description>
      <!-- keep game comment --><?tool instruction?>
      <extension mode="custom"><nested id="1">payload</nested></extension>
      <extension mode="second">other</extension>
    </game></menu>""")
    db = HyperspinDatabase("MAME", source)
    game = db.get("original")
    copied = replace(game, name="clone", year="1999")
    target = tmp_path / "clone.xml"
    fresh = HyperspinDatabase("Clone", target)
    fresh.upsert_game(copied)
    fresh.save(backup=False)
    text = target.read_text(encoding="utf-8")
    assert "keep game comment" in text
    assert "<?tool instruction?>" in text
    import xml.etree.ElementTree as ET
    el = ET.parse(target).getroot().find("game")
    assert el.get("name") == "clone"
    assert el.get("custom") == "value"
    assert [child.get("mode") for child in el.findall("extension")] == ["custom", "second"]
    assert el.find("extension/nested").text == "payload"
    assert el.find("description").get("lang") == "en"
    assert el.find("description/b").text == "bold"
    assert el.find("year").text == "1999"


@pytest.mark.parametrize("stdlib", [False, True])
def test_duplicate_game_names_refuse_edit_without_changing_xml(tmp_path, monkeypatch, stdlib):
    from spindoctor import database
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    path = _write(tmp_path, '<menu><game name="same"><custom>one</custom></game>'
                            '<game name=" same "><custom>two</custom></game></menu>')
    original = path.read_bytes()
    db = HyperspinDatabase("MAME", path)
    with pytest.raises(ValueError, match="Duplicate game name"):
        db.save(backup=False)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.bak"))


def test_stdlib_roundtrip_preserves_inner_comments_and_processing_instructions(tmp_path, monkeypatch):
    from spindoctor import database
    monkeypatch.setattr(database, "_LET", None)
    path = _write(tmp_path, '<menu><!--keep--><?tool value?><game name="one"><custom/></game></menu>')
    db = HyperspinDatabase("MAME", path)
    db.save(backup=False)
    text = path.read_text(encoding="utf-8")
    assert "<!--keep-->" in text
    assert "<?tool value?>" in text
    assert "<custom" in text


def test_load_parses_known_games(tmp_path):
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    assert set(db.games().keys()) == {"1942", "pacman"}
    assert db.get("1942").year == "1984"
    assert db.get("pacman").manufacturer == "Namco"


def test_roundtrip_updates_existing_game_in_place(tmp_path):
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    g = db.get("1942")
    g.genre = "Vertical Shooter"
    db.update_game(g)
    db.save(backup=False)

    re_db = HyperspinDatabase("MAME", p)
    re_db.load()
    assert re_db.get("1942").genre == "Vertical Shooter"
    # Other fields must survive.
    assert re_db.get("1942").year == "1984"
    assert re_db.get("pacman").description == "Pac-Man"


@pytest.mark.skipif(not HAS_LXML, reason="lxml needed for comment preservation")
def test_roundtrip_preserves_xml_comments(tmp_path):
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    db.save(backup=False)
    saved = p.read_text(encoding="utf-8")
    assert "HyperHQ added: leave this comment alone" in saved


@pytest.mark.skipif(not HAS_LXML, reason="lxml needed for unknown-attr preservation")
def test_roundtrip_preserves_custom_attribute(tmp_path):
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    db.save(backup=False)
    saved = p.read_text(encoding="utf-8")
    assert 'custom_attr="hq-edited"' in saved


def test_add_new_game(tmp_path):
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    db.upsert_game(GameEntry(name="galaga", description="Galaga", year="1981"))
    db.save(backup=False)

    re_db = HyperspinDatabase("MAME", p)
    re_db.load()
    assert re_db.get("galaga") is not None
    assert re_db.get("galaga").year == "1981"


def test_remove_game(tmp_path):
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    db.remove_game("pacman")
    db.save(backup=False)

    re_db = HyperspinDatabase("MAME", p)
    re_db.load()
    assert "pacman" not in re_db.games()
    assert "1942" in re_db.games()


def test_players_field_round_trip(tmp_path):
    """``<players>`` survives load / save and is exposed on GameEntry.players."""
    xml = textwrap.dedent("""\
        <?xml version="1.0"?>
        <menu>
          <header><listname>MAME</listname></header>
          <game name="sf2">
            <description>Street Fighter II</description>
            <manufacturer>Capcom</manufacturer>
            <year>1991</year>
            <genre>Fighting</genre>
            <players>2</players>
            <enabled>Yes</enabled>
          </game>
        </menu>
        """)
    p = _write(tmp_path, xml)
    db = HyperspinDatabase("MAME", p)
    db.load()
    assert db.get("sf2").players == "2"

    db.save(backup=False)
    saved = p.read_text(encoding="utf-8")
    assert "<players>2</players>" in saved

    re_db = HyperspinDatabase("MAME", p)
    re_db.load()
    assert re_db.get("sf2").players == "2"


def test_players_field_omitted_when_empty(tmp_path):
    """An entry without ``<players>`` should not gain an empty placeholder."""
    p = _write(tmp_path, SAMPLE_XML)
    db = HyperspinDatabase("MAME", p)
    db.load()
    assert db.get("1942").players == ""
    db.save(backup=False)
    saved = p.read_text(encoding="utf-8")
    # No empty <players/> introduced for entries that didn't have one.
    assert "<players>" not in saved
    assert "<players/>" not in saved


def test_save_creates_fresh_file_when_no_existing(tmp_path):
    p = tmp_path / "NEW.xml"
    db = HyperspinDatabase("NEW", p)
    db.load()  # file does not exist
    db.upsert_game(GameEntry(name="x", description="X", year="2000"))
    db.save(backup=False)
    assert p.exists()
    re_db = HyperspinDatabase("NEW", p)
    re_db.load()
    assert "x" in re_db.games()


# ─── write_sort_databases atomicity ──────────────────────────────────────────

def test_write_sort_databases_produces_parseable_xml(tmp_path):
    """write_sort_databases must create valid XML bucket files.  The atomic
    write path (temp + rename) is exercised implicitly; this confirms the
    written content is well-formed and the bucket structure is correct."""
    from spindoctor.database import write_sort_databases
    import xml.etree.ElementTree as ET

    games = [
        GameEntry(name="pacman",    description="Pac-Man",    year="1980", manufacturer="Namco",  genre="Maze"),
        GameEntry(name="galaga",    description="Galaga",     year="1981", manufacturer="Namco",  genre="Shooter"),
        GameEntry(name="donkeykong",description="Donkey Kong",year="1981", manufacturer="Nintendo",genre="Platform"),
    ]
    written = write_sort_databases("Arcade", games, tmp_path)

    # At least some axes produced files
    assert any(paths for paths in written.values()), "no files written"

    # Every written file must be parseable XML with a <menu> root
    for paths in written.values():
        for p in paths:
            tree = ET.parse(str(p))
            assert tree.getroot().tag == "menu"

    # Year axis: buckets for 1980 and 1981
    year_dir = tmp_path / "Arcade" / "Year"
    assert (year_dir / "1980.xml").exists()
    assert (year_dir / "1981.xml").exists()

    # 1981 bucket must contain both Galaga and Donkey Kong
    root_1981 = ET.parse(str(year_dir / "1981.xml")).getroot()
    game_names = {g.get("name") for g in root_1981.findall("game")}
    assert {"galaga", "donkeykong"} == game_names


def test_write_sort_databases_skips_existing_without_overwrite(tmp_path):
    """Existing bucket files must be preserved when overwrite=False (default)."""
    from spindoctor.database import write_sort_databases

    games = [GameEntry(name="pacman", description="Pac-Man", year="1980",
                       manufacturer="Namco", genre="Maze")]
    write_sort_databases("Arcade", games, tmp_path)

    year_file = tmp_path / "Arcade" / "Year" / "1980.xml"
    original_mtime = year_file.stat().st_mtime

    # Second write without overwrite — file should be untouched
    write_sort_databases("Arcade", games, tmp_path)
    assert year_file.stat().st_mtime == original_mtime


@pytest.mark.parametrize("stdlib", [False, True])
def test_duplicate_game_names_keep_last_entry_reads(tmp_path, monkeypatch, stdlib):
    from spindoctor import database
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    elif not HAS_LXML:
        pytest.skip("lxml not installed")
    path = _write(tmp_path, '<menu><game name="same"><year>1981</year></game>'
                            '<game name="other"><year>1990</year></game>'
                            '<game name=" same "><year>1982</year></game></menu>')
    db = HyperspinDatabase("MAME", path)
    assert set(db.games()) == {"same", "other"}
    assert db.get("same").year == "1982"
    assert db.duplicate_names == {"same"}
    with pytest.raises(database.DuplicateGameNameError, match="Duplicate game name 'same'"):
        db.ensure_writable()


@pytest.mark.parametrize("stdlib", [False, True])
def test_reset_games_removes_duplicates_before_full_rebuild(tmp_path, monkeypatch, stdlib):
    from spindoctor import database
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    elif not HAS_LXML:
        pytest.skip("lxml not installed")
    path = _write(tmp_path, '<menu><game name="same"><year>1981</year></game>'
                            '<game name="same"><year>1982</year></game></menu>')
    db = HyperspinDatabase("Favorites", path)
    db.reset_games()
    db.upsert_game(GameEntry(name="fresh", description="Fresh"))
    db.save(backup=False)
    reloaded = HyperspinDatabase("Favorites", path)
    assert set(reloaded.games()) == {"fresh"}
    assert reloaded.duplicate_names == frozenset()


def test_two_database_saves_keep_original_backup(config_home, tmp_path, monkeypatch):
    _freeze_time(monkeypatch, database)
    path = _write_bytes(tmp_path / "MAME.xml", b'<menu><game name="A"/></menu>')
    original = path.read_bytes()
    db = database.HyperspinDatabase("MAME", path)
    db.upsert_game(database.GameEntry("B"))
    db.save()
    db.upsert_game(database.GameEntry("C"))
    db.save()
    backups = sorted(tmp_path.glob("*.bak"))
    assert len(backups) == 2
    assert backups[0].read_bytes() == original


def test_atomic_write_handles_short_os_writes(config_home, tmp_path, monkeypatch):
    import os
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, data[:3]))
    path = tmp_path / "data.xml"
    database._atomic_write_bytes(path, b"complete document")
    assert path.read_bytes() == b"complete document"


@pytest.mark.parametrize("seed", range(20))
def test_edits_go_in_as_they_would_one_at_a_time(seed):
    rng = random.Random(seed)
    text = "".join(rng.choice("<game>\r\n é") for _ in range(300))
    spots = sorted(rng.sample(range(301), 40))
    edits = []
    for start, end in zip(spots[::2], spots[1::2]):
        edits += [(start, start, "[in front]")] * rng.randrange(2) + [(start, end, rng.choice(["", "new", "x" * 50]))]
    one_at_a_time = text
    for start, end, new in reversed(edits):
        one_at_a_time = one_at_a_time[:start] + new + one_at_a_time[end:]
    assert database._with_edits(text, edits) == one_at_a_time
    assert database._with_edits(text, []) == text
