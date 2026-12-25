"""Rewriting a cabinet file keeps its encoding, BOM and line endings.

Found by the real-cabinet harness's file checks: update-db, rename and clone
rewrote HyperSpin databases with LF (the cabinet's are CRLF) and dropped a
UTF-8 BOM, and the LEDBlinky writers left Colors.ini with mixed line endings.
"""
from __future__ import annotations

import codecs

from spindoctor._text import write_windows_text
from spindoctor.database import HyperspinDatabase
from spindoctor.ledblinky_library import write_raw

DB = ('<?xml version="1.0"?>\r\n<menu>\r\n'
      '  <header>\r\n    <listname>Test</listname>\r\n  </header>\r\n'
      '  <game name="Alpha">\r\n    <description>Alpha</description>\r\n  </game>\r\n'
      '  <game name="Beta">\r\n    <description>Beta</description>\r\n  </game>\r\n'
      '</menu>\r\n')


def _db(tmp_path, data: bytes):
    path = tmp_path / "Databases" / "Test" / "Test.xml"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    db = HyperspinDatabase("Test", path)
    db.load()
    return db, path


def test_removing_a_game_keeps_the_databases_crlf(tmp_path):
    db, path = _db(tmp_path, DB.encode("utf-8"))
    db.remove_game("Beta")
    db.save(backup=False)
    data = path.read_bytes()
    assert b"Beta" not in data and b"Alpha" in data
    assert data.count(b"\n") == data.count(b"\r\n")


def test_removing_a_game_keeps_the_databases_bom(tmp_path):
    db, path = _db(tmp_path, codecs.BOM_UTF8 + DB.encode("utf-8"))
    db.remove_game("Beta")
    db.save(backup=False)
    data = path.read_bytes()
    assert data.startswith(codecs.BOM_UTF8) and not data.startswith(codecs.BOM_UTF8 * 2)


def test_lines_added_to_a_crlf_ini_get_crlf(tmp_path):
    path = tmp_path / "Colors.ini"
    path.write_bytes(b"[pacman]\r\nP1_START=White\r\n")
    write_windows_text(path, "[pacman]\r\nP1_START=White\r\n[galaga]\nP1_START=Red\n")
    assert path.read_bytes() == b"[pacman]\r\nP1_START=White\r\n[galaga]\r\nP1_START=Red\r\n"


def test_an_lf_ini_stays_lf_and_a_mixed_one_is_left_as_written(tmp_path):
    path = tmp_path / "a.ini"
    path.write_bytes(b"[a]\nx=1\n")
    write_windows_text(path, "[a]\r\nx=2\n")
    assert path.read_bytes() == b"[a]\nx=2\n"
    path.write_bytes(b"[a]\r\nx=1\n")
    write_windows_text(path, "[a]\r\nx=2\n")
    assert path.read_bytes() == b"[a]\r\nx=2\n"


def test_ledblinky_library_writes_keep_an_ansi_file_ansi(tmp_path):
    path = tmp_path / "Colors.ini"
    path.write_bytes("[pokémon]\r\nP1_START=White\r\n".encode("cp1252"))
    write_raw(path, "[pokémon]\r\nP1_START=Red\r\n[galaga]\nP1_START=Red\n")
    assert path.read_bytes() == "[pokémon]\r\nP1_START=Red\r\n[galaga]\r\nP1_START=Red\r\n".encode("cp1252")
