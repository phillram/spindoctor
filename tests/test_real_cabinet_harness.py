"""The real-cabinet baseline must come out the same on every machine and run."""
from tests.harness.baseline import _summarise_changes
from tests.harness.real_cabinet import normalise_change


def test_timestamps_and_same_second_counters_normalise_away():
    names = [
        "curate-2026-12-24_093001.json",
        "curate-2026-12-24_093001_2.json",
        "curate-2026-12-24_093002_7.json",
    ]
    assert {normalise_change("added", "~/.spindoctor/curation/" + n) for n in names} == {
        "added ~/.spindoctor/curation/curate-<TS>.json"}


def test_a_numbered_name_without_a_timestamp_keeps_its_number():
    assert normalise_change("modified", "Arcade/Databases/MAME/MAME_2.xml") == \
        "modified Arcade/Databases/MAME/MAME_2.xml"


def test_names_that_normalise_alike_count_once():
    changes = ["added Backups/b-<TS>/x.ini"] * 3 + ["added Backups/b-<TS>/y.ini"]
    assert _summarise_changes(changes) == ["added Backups/b-<TS>/x.ini", "added Backups/b-<TS>/y.ini"]
    many = ["added Backups/b-<TS>/Emulators/MAME/f{}.ini".format(i % 50) for i in range(120)]
    assert _summarise_changes(many) == ["added Backups/b-<TS>/Emulators/MAME/ (50 files)"]


# ── file_checks: damage a write must not do ─────────────────────────────────

from tests.harness.file_checks import damage  # noqa: E402


def test_a_content_change_that_keeps_the_format_is_not_damage():
    before = "[Main]\r\nKey=Ölja\r\n".encode("cp1252")
    after = "[Main]\r\nKey=Ölja 2\r\nNew=1\r\n".encode("cp1252")
    assert damage("Settings.ini", before, after) == []


def test_ansi_rewritten_as_utf8_is_damage():
    before = "[Main]\r\nName=Pokémon\r\n".encode("cp1252")
    assert damage("Games.ini", before, before.decode("cp1252").encode("utf-8")) == [
        "encoding changed: ansi -> utf-8"]


def test_line_endings_and_bom_changes_are_damage():
    before = b"[Main]\r\nA=1\r\n"
    assert damage("a.ini", before, b"[Main]\nA=1\n") == ["line endings changed: crlf -> lf"]
    assert damage("a.ini", before, b"\xef\xbb\xbf[Main]\r\nA=1\r\n") == ["BOM changed: none -> UTF-8 BOM"]
    assert damage("a.ini", before, b"[Main]\r\nA=1\r\nB=2\n") == ["line endings changed: crlf -> mixed"]


def test_xml_that_stops_parsing_or_a_file_emptied_is_damage():
    good = b'<?xml version="1.0"?>\r\n<menu><game name="a"/></menu>\r\n'
    assert damage("MAME.xml", good, good.replace(b"/>", b">")) == ["XML no longer parses"]
    assert damage("MAME.xml", good, b"") == ["emptied"]
    assert damage("New.xml", None, b"<menu>") == ["new XML does not parse"]
    assert damage("New.xml", None, good) == []


def test_xml_that_never_parsed_and_binary_files_are_not_judged():
    broken = b"<menu><game name='a & b'/></menu>"
    assert damage("Odd.xml", broken, broken + b"\n") == []
    assert damage("picture.png", b"\x89PNG", b"") == []


def test_utf16_files_keep_their_bom_and_line_endings():
    before = "\ufeff[A]\r\nx=1\r\n".encode("utf-16-le")
    assert damage("Controls.ini", before, "\ufeff[A]\r\nx=2\r\n".encode("utf-16-le")) == []
    assert damage("Controls.ini", before, "[A]\r\nx=2\r\n".encode("utf-8")) == [
        "BOM changed: UTF-16 LE BOM -> none", "encoding changed: utf-16 -> ascii"]


# ── running like the cabinet: built EXEs, E:\ on another drive ──────────────

def test_commands_use_a_built_exe_only_when_the_folder_has_one(tmp_path, monkeypatch):
    from tests.harness.cli_runner import EXE_ENV, frozen_exe

    monkeypatch.delenv(EXE_ENV, raising=False)
    assert frozen_exe("spindoctor") is None
    monkeypatch.setenv(EXE_ENV, str(tmp_path))
    assert frozen_exe("spindoctor") is None
    (tmp_path / "spindoctor-cli.exe").write_bytes(b"MZ")
    assert frozen_exe("spindoctor") == tmp_path / "spindoctor-cli.exe"


def test_the_guard_hook_does_nothing_without_the_harness(monkeypatch):
    import runpy
    from pathlib import Path

    monkeypatch.delenv("SPINDOCTOR_HARNESS_GUARD", raising=False)
    import socket
    before = socket.getaddrinfo
    runpy.run_path(str(Path(__file__).parent / "harness" / "frozen_guard_hook.py"))
    assert socket.getaddrinfo is before


def test_a_cabinet_with_e_elsewhere_finds_its_roms_there(tmp_path):
    from tests.harness.real_cabinet import RealCabinet

    inside = RealCabinet(root=tmp_path / "Cabinet")
    assert inside.roms == tmp_path / "Cabinet" / "E" / "Games"
    apart = RealCabinet(root=tmp_path / "Cabinet", e_dir=tmp_path / "other" / "E")
    assert apart.roms == tmp_path / "other" / "E" / "Games"


def test_cabinet_paths_point_at_an_e_drive_elsewhere(tmp_path):
    from tests.harness.real_cabinet import _relocate_text

    text = "Rom_Path=E:\\Games\\NES\nPath=D:\\Arcade\\Emulators\\x.exe\n"
    out = _relocate_text(text, tmp_path / "Cabinet", tmp_path / "other" / "E")
    assert "Rom_Path={}\\Games\\NES".format(tmp_path / "other" / "E") in out
    assert "Path={}\\Emulators\\x.exe".format(tmp_path / "Cabinet" / "Arcade") in out
