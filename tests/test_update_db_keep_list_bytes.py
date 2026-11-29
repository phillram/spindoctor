"""Adding games leaves the rest of a HyperSpin list byte for byte.

When a save only adds games (``update-db``), each new ``<game>`` block is
written into the file's own text, in its newline and indent style, at its
A-Z place when the list is in A-Z order. Re-serialising the tree used to
turn a CRLF HyperList-made list into LF with a new XML declaration, collapse
``<genre></genre>`` to ``<genre/>``, re-indent tab-indented entries, and put
new games at the bottom of an A-Z wheel.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import database
from spindoctor.cli import cli
from spindoctor.database import GameEntry, HyperspinDatabase
from tests.helpers import build_nes_library, freeze_time

HYPERLIST = (
    '<?xml version="1.0"?>\r\n'
    "<menu>\r\n"
    "  <header>\r\n"
    "    <listname>Sony PlayStation 2</listname>\r\n"
    "    <lastlistupdate>05/13/2015</lastlistupdate>\r\n"
    "    <listversion>1.0</listversion>\r\n"
    "  </header>\r\n"
    '  <game name="Bully (USA)" index="" image="">\r\n'
    "    <description>Bully (USA)</description>\r\n"
    "    <cloneof>\r\n"
    "    </cloneof>\r\n"
    "    <crc>\r\n"
    "    </crc>\r\n"
    "    <manufacturer>Rockstar Vancouver</manufacturer>\r\n"
    "    <year>2006</year>\r\n"
    "    <genre></genre>\r\n"
    "    <rating>Other - NR (Not Rated)</rating>\r\n"
    "    <enabled>Yes</enabled>\r\n"
    "  </game>\r\n"
    "  <!-- <game name=\"Hidden (USA)\"></game> -->\r\n"
    '  <game name="Okami (USA)" index="" image="">\r\n'
    "\t\t<description>Okami (USA)</description>\r\n"
    "\t\t<year></year>\r\n"
    "\t\t<enabled>Yes</enabled>\r\n"
    "\t</game>\r\n"
    '  <game name="The Warriors (USA)" index="" image="">\r\n'
    "    <description>The Warriors (USA)</description>\r\n"
    "    <enabled>Yes</enabled>\r\n"
    "  </game>\r\n"
    "</menu>\r\n"
)


def _block(name, description=None, nl="\r\n", indent="  ", child="    "):
    fields = [("description", description or name), ("cloneof", ""), ("crc", ""),
              ("manufacturer", ""), ("year", ""), ("genre", ""), ("rating", ""),
              ("enabled", "Yes")]
    esc = name.replace("&", "&amp;").replace('"', "&quot;")
    lines = [f'{indent}<game name="{esc}">']
    for tag, value in fields:
        value = value.replace("&", "&amp;")
        lines.append(f"{child}<{tag}>{value}</{tag}>")
    lines.append(f"{indent}</game>")
    return nl.join(lines) + nl


def _write(tmp_path, text, encoding="utf-8", bom=b""):
    path = tmp_path / "list.xml"
    path.write_bytes(bom + text.encode(encoding))
    return path


def _add(path, *names, out=None):
    db = HyperspinDatabase("Sony Playstation 2", path)
    db.load()
    for name in names:
        db.upsert_game(GameEntry(name=name, description=name))
    return db.save(output_path=out, backup=False)


def test_new_games_go_in_at_their_az_place_and_nothing_else_moves(tmp_path, monkeypatch):
    freeze_time(monkeypatch, database)
    path = _write(tmp_path, HYPERLIST)

    _add(path, "God Hand (USA)", "Shin Megami Tensei - Persona 4 (USA)", "Sly 2 (USA)",
         "Zone of the Enders (USA)", "Ape Escape 2 (USA)")

    expected = (HYPERLIST
                .replace("05/13/2015", "2026-11-04")
                .replace('  <game name="Bully', _block("Ape Escape 2 (USA)") + '  <game name="Bully')
                .replace('  <game name="Okami', _block("God Hand (USA)") + '  <game name="Okami')
                .replace('  <game name="The Warriors',
                         _block("Shin Megami Tensei - Persona 4 (USA)") + _block("Sly 2 (USA)")
                         + '  <game name="The Warriors')
                .replace("  </game>\r\n</menu>",
                         "  </game>\r\n" + _block("Zone of the Enders (USA)") + "</menu>"))
    assert path.read_bytes() == expected.encode("utf-8")


def test_the_loaded_list_reads_back_and_a_second_save_still_works(tmp_path):
    path = _write(tmp_path, HYPERLIST)
    _add(path, "Sin & Punishment (USA)", 'Say "Hi" (USA)')

    db = HyperspinDatabase("Sony Playstation 2", path)
    db.load()
    assert list(db.games()) == ["Bully (USA)", "Okami (USA)", 'Say "Hi" (USA)',
                                "Sin & Punishment (USA)", "The Warriors (USA)"]
    assert db.get("Sin & Punishment (USA)").description == "Sin & Punishment (USA)"

    db.upsert_game(GameEntry(name="Zack (USA)", description="Zack (USA)"))
    db.save(backup=False)
    assert "Zack (USA)" in HyperspinDatabase("Sony Playstation 2", path).games()


def test_lf_list_with_two_space_indent_gets_lf_blocks(tmp_path, monkeypatch):
    freeze_time(monkeypatch, database)
    text = HYPERLIST.replace("\r\n", "\n")
    path = _write(tmp_path, text)

    _add(path, "Katamari Damacy (USA)")

    expected = text.replace("05/13/2015", "2026-11-04").replace(
        '  <game name="Okami', _block("Katamari Damacy (USA)", nl="\n") + '  <game name="Okami')
    assert path.read_bytes() == expected.encode("utf-8")


def test_a_list_not_in_az_order_gets_new_games_at_the_end(tmp_path, monkeypatch):
    freeze_time(monkeypatch, database)
    text = (HYPERLIST.replace("Bully (USA)", "Wild Arms (USA)")
            .replace("The Warriors (USA)", "Alpine Racer (USA)"))
    path = _write(tmp_path, text)

    _add(path, "Katamari Damacy (USA)")

    expected = text.replace("05/13/2015", "2026-11-04").replace(
        "  </game>\r\n</menu>", "  </game>\r\n" + _block("Katamari Damacy (USA)") + "</menu>")
    assert path.read_bytes() == expected.encode("utf-8")


def test_one_stray_entry_in_a_long_list_still_counts_as_az(tmp_path):
    games = [f"Game {chr(65 + i)}{chr(65 + j)} (USA)" for i in range(5) for j in range(5)]
    games.insert(3, "Zz Stray (USA)")
    body = "".join(_block(g, nl="\n") for g in games)
    text = f"<?xml version='1.0' encoding='UTF-8'?>\n<menu>\n{body}</menu>\n"
    path = _write(tmp_path, text)

    _add(path, "Game CC2 (USA)")

    names = re.findall(r'<game name="([^"]+)"', path.read_text(encoding="utf-8"))
    assert names.index("Game CC2 (USA)") == names.index("Game CC (USA)") + 1


def test_byte_order_mark_and_output_dir_keep_the_source_bytes(tmp_path):
    source = _write(tmp_path, HYPERLIST, bom=b"\xef\xbb\xbf")
    before = source.read_bytes()
    out = tmp_path / "staged" / "list.xml"

    _add(source, "Katamari Damacy (USA)", out=out)

    staged = out.read_bytes()
    assert staged.startswith(b'\xef\xbb\xbf<?xml version="1.0"?>\r\n')
    assert source.read_bytes() == before
    assert b"<genre></genre>" in staged and b"<genre/>" not in staged
    assert b"\t\t<description>Okami (USA)</description>\r\n" in staged


def test_a_latin1_list_takes_new_names_in_latin1(tmp_path):
    text = HYPERLIST.replace('<?xml version="1.0"?>',
                             '<?xml version="1.0" encoding="ISO-8859-1"?>').replace(
        "Rockstar Vancouver", "Rockstar Montréal")
    path = _write(tmp_path, text, encoding="latin-1")

    _add(path, "Pokémon (USA)")

    data = path.read_bytes()
    assert "Pokémon (USA)".encode("latin-1") in data
    assert "Montréal".encode("latin-1") in data
    assert HyperspinDatabase("x", path).games()["Pokémon (USA)"].description == "Pokémon (USA)"


def test_an_edited_entry_still_saves_through_the_tree(tmp_path):
    path = _write(tmp_path, HYPERLIST)
    db = HyperspinDatabase("Sony Playstation 2", path)
    db.load()
    okami = db.get("Okami (USA)")
    okami.year = "2006"
    db.update_game(okami)
    db.upsert_game(GameEntry(name="Katamari Damacy (USA)", description="Katamari Damacy (USA)"))
    db.save(backup=False)

    reread = HyperspinDatabase("Sony Playstation 2", path).games()
    assert reread["Okami (USA)"].year == "2006"
    assert "Katamari Damacy (USA)" in reread


def test_a_removed_entry_still_saves_through_the_tree(tmp_path):
    path = _write(tmp_path, HYPERLIST)
    db = HyperspinDatabase("Sony Playstation 2", path)
    db.load()
    db.remove_game("Okami (USA)")
    db.save(backup=False)

    assert "Okami (USA)" not in HyperspinDatabase("Sony Playstation 2", path).games()


def test_update_db_keeps_a_crlf_list_and_adds_in_place(tmp_path, config_home, monkeypatch):
    freeze_time(monkeypatch, database)
    cfg = build_nes_library(tmp_path)
    xml = Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml"
    xml.write_bytes(HYPERLIST.encode("utf-8"))
    roms = Path(cfg.roms_dir) / "nes"
    for rom in roms.iterdir():
        rom.unlink()
    for stem in ("Bully (USA)", "Okami (USA)", "The Warriors (USA)", "God Hand (USA)"):
        (roms / f"{stem}.nes").write_text("rom", encoding="utf-8")

    result = CliRunner().invoke(cli, ["update-db", "--system", "nes", "--apply"])

    assert result.exit_code == 0, result.output
    expected = HYPERLIST.replace("05/13/2015", "2026-11-04").replace(
        '  <game name="Okami', _block("God Hand (USA)") + '  <game name="Okami')
    assert xml.read_bytes() == expected.encode("utf-8")


@pytest.mark.parametrize("stdlib", [False, True])
@pytest.mark.parametrize("encoding,maker", [("ISO-8859-1", "Montréal"), ("windows-1251", "Москва")])
def test_declared_encoding_applies_to_every_new_field(tmp_path, monkeypatch, stdlib, encoding, maker):
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    text = HYPERLIST.replace('<?xml version="1.0"?>',
                             f'<?xml version="1.0" encoding="{encoding}"?>')
    path = _write(tmp_path, text, encoding=encoding)
    db = HyperspinDatabase("x", path)
    db.load()
    db.upsert_game(GameEntry(name="Zack", description="Zack", manufacturer=maker))

    db.save(backup=False)

    assert HyperspinDatabase("x", path).get("Zack").manufacturer == maker
    assert maker.encode(encoding) in path.read_bytes()
    assert b"<genre></genre>" in path.read_bytes()


@pytest.mark.parametrize("stdlib", [False, True])
def test_nested_custom_game_cannot_take_the_new_root_entry(tmp_path, monkeypatch, stdlib):
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    text = ('<menu>\n  <game name="Alpha"><description>Alpha</description>'
            '<custom><game name="Nested"></game></custom></game>\n</menu>')
    path = _write(tmp_path, text)

    _add(path, "Zulu")

    assert set(HyperspinDatabase("x", path).games()) == {"Alpha", "Zulu"}
    assert b'<game name="Nested"' in path.read_bytes()
