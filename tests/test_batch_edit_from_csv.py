"""`batch-edit --from-csv`: each game's own year, maker, genre … from a CSV.

A temp cabinet (CliRunner, temp HOME) with a "Doom" wheel whose list is
written as bytes in a HyperList-made layout (CRLF, tabs, ``<genre></genre>``,
``<year/>``, a comment, custom attributes), so each test can check that only
the changed fields' text changes. The last tests drive the database save
directly: a save that only changes fields (or also adds games) writes into
the file's own text, and anything it can't follow still goes through the tree.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.edit as edit_mod
from spindoctor import database
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.database import GameEntry, HyperspinDatabase
from tests.helpers import freeze_time

LIST = (
    '<?xml version="1.0"?>\r\n'
    "<menu>\r\n"
    "  <header>\r\n"
    "    <listname>Doom</listname>\r\n"
    "    <lastlistupdate>05/13/2015</lastlistupdate>\r\n"
    "  </header>\r\n"
    '  <game name="Aliens TC" index="" image="">\r\n'
    "    <description>Aliens TC</description>\r\n"
    "    <cloneof></cloneof>\r\n"
    "    <crc></crc>\r\n"
    "    <manufacturer></manufacturer>\r\n"
    "    <year/>\r\n"
    "    <genre></genre>\r\n"
    "    <rating>Other - NR (Not Rated)</rating>\r\n"
    "    <enabled>Yes</enabled>\r\n"
    "  </game>\r\n"
    '  <!-- <game name="Hidden"><year>1990</year></game> -->\r\n'
    '  <game name="Crossing Acheron">\r\n'
    "\t\t<description>Crossing Acheron</description>\r\n"
    "\t\t<manufacturer>id Software</manufacturer>\r\n"
    "\t\t<enabled>Yes</enabled>\r\n"
    "\t</game>\r\n"
    '  <game name="Doom II">\r\n'
    "    <description>Doom II - Hell on Earth</description>\r\n"
    "    <manufacturer>id Software</manufacturer>\r\n"
    "    <year>1994</year>\r\n"
    "    <genre>Shooter</genre>\r\n"
    "    <enabled>Yes</enabled>\r\n"
    "  </game>\r\n"
    "</menu>\r\n"
)

CSV = (
    "game,year,manufacturer,genre\r\n"
    "Aliens TC,1994,Justin Fisher,Shooter\r\n"
    "Crossing Acheron,1994,John Anderson (Dr. Sleep),\r\n"
    "Doom II,1994,id Software,Shooter\r\n"
)

# LIST after CSV: the five changed fields and the list date, nothing else.
EDITED = (LIST
          .replace("05/13/2015", "2026-11-04")
          .replace("<manufacturer></manufacturer>", "<manufacturer>Justin Fisher</manufacturer>")
          .replace("<year/>", "<year>1994</year>")
          .replace("<genre></genre>", "<genre>Shooter</genre>")
          .replace("\t\t<manufacturer>id Software</manufacturer>\r\n",
                   "\t\t<manufacturer>John Anderson (Dr. Sleep)</manufacturer>\r\n"
                   "\t\t<year>1994</year>\r\n"))


@pytest.fixture
def cab(tmp_path, config_home, monkeypatch):
    monkeypatch.setattr(edit_mod, "EDIT_DIR", config_home / "edits")
    freeze_time(monkeypatch, database)
    hs = tmp_path / "hyperspin"
    (hs / "Databases" / "Doom").mkdir(parents=True)
    (tmp_path / "roms").mkdir()
    xml = hs / "Databases" / "Doom" / "Doom.xml"
    xml.write_bytes(LIST.encode("utf-8"))
    save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(hs)))
    return {"tmp": tmp_path, "xml": xml, "edits": config_home / "edits"}


def _csv(cab, text, name="details.csv", encoding="utf-8", bom=b""):
    path = cab["tmp"] / name
    path.write_bytes(bom + text.encode(encoding))
    return str(path)


def _run(*args):
    return CliRunner().invoke(cli, ["batch-edit", "--system", "Doom", *args],
                              catch_exceptions=False)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _baks(cab):
    return sorted(cab["xml"].parent.glob("*.bak"))


def _games(path):
    return HyperspinDatabase("Doom", Path(path)).games()


# ── dry run and apply ────────────────────────────────────────────────────────

def test_dry_run_lists_each_change_and_writes_nothing(cab):
    result = _run("--from-csv", _csv(cab, CSV))

    assert result.exit_code == 0, result.output
    out = _flat(result.output)
    assert "from details.csv: 2 game(s), 5 field change(s)" in out
    for text in ("Justin Fisher", "John Anderson (Dr. Sleep)", "Shooter"):
        assert text in out
    assert "1 game(s) already as the CSV has them." in out
    assert "2 game(s) would be edited. Re-run with --apply to write." in out
    assert cab["xml"].read_bytes() == LIST.encode("utf-8")
    assert not _baks(cab)
    assert not cab["edits"].exists()


def test_apply_changes_only_the_fields_text(cab):
    result = _run("--from-csv", _csv(cab, CSV), "--apply")

    assert result.exit_code == 0, result.output
    assert "edited 2 game(s)" in _flat(result.output)
    assert cab["xml"].read_bytes() == EDITED.encode("utf-8")
    baks = _baks(cab)
    assert len(baks) == 1 and baks[0].read_bytes() == LIST.encode("utf-8")
    games = _games(cab["xml"])
    assert (games["Crossing Acheron"].year, games["Crossing Acheron"].genre) == ("1994", "")


def test_one_game_can_be_edited_alone(cab):
    """The app's picked game: a bulk edit changed every game of the system."""
    for name in ("DOOM II", "Nope"):
        result = _run("--game", name, "--set", "rating=5", "--apply")
        assert result.exit_code == (1 if name == "Nope" else 0), result.output
    assert [n for n, g in _games(cab["xml"]).items() if g.rating == "5"] == ["Doom II"]
    result = _run("--game", "Doom II", "--filter", "genre=Puzzle", "--set", "rating=4", "--apply")
    assert "No games match" in result.output and _games(cab["xml"])["Doom II"].rating == "5"


def test_a_second_run_finds_nothing_to_change(cab):
    csv = _csv(cab, CSV)
    _run("--from-csv", csv, "--apply")

    result = _run("--from-csv", csv, "--apply")

    assert result.exit_code == 0, result.output
    out = _flat(result.output)
    assert "3 game(s) already as the CSV has them." in out
    assert "No fields would change." in out
    assert len(_baks(cab)) == 1


def test_empty_cells_and_unlisted_games_are_left_alone(cab):
    csv = _csv(cab, "game,genre,rating\r\nDoom II,,\r\nAliens TC,,5\r\n")

    result = _run("--from-csv", csv, "--apply")

    assert result.exit_code == 0, result.output
    expected = (LIST.replace("05/13/2015", "2026-11-04")
                .replace("<rating>Other - NR (Not Rated)</rating>", "<rating>5</rating>"))
    assert cab["xml"].read_bytes() == expected.encode("utf-8")


def test_undo_puts_the_values_back(cab):
    _run("--from-csv", _csv(cab, CSV), "--apply")
    manifest = next(cab["edits"].glob("edit-*.json"))
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["changes"] == [
        {"field": f, "value": "details.csv", "mode": "csv"}
        for f in ("genre", "year", "manufacturer")
    ]
    listed = CliRunner().invoke(cli, ["batch-edit", "--list-manifests"])
    assert manifest.name in listed.output

    result = CliRunner().invoke(cli, ["batch-edit", "--undo", str(manifest)])

    assert result.exit_code == 0, result.output
    games = _games(cab["xml"])
    assert (games["Aliens TC"].manufacturer, games["Aliens TC"].year) == ("", "")
    assert games["Crossing Acheron"].manufacturer == "id Software"
    assert games["Crossing Acheron"].year == ""


def test_report_writes_each_change(cab):
    report = cab["tmp"] / "out" / "report.csv"

    result = _run("--from-csv", _csv(cab, CSV), "--report", str(report))

    assert result.exit_code == 0, result.output
    lines = report.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "game,field,before,after"
    assert "Crossing Acheron,manufacturer,id Software,John Anderson (Dr. Sleep)" in lines
    assert len(lines) == 6


def test_output_dir_writes_the_list_there_and_leaves_the_live_one(cab):
    out = cab["tmp"] / "staged"

    result = _run("--from-csv", _csv(cab, CSV), "--apply", "--output-dir", str(out))

    assert result.exit_code == 0, result.output
    staged = out / "Databases" / "Doom" / "Doom.xml"
    assert staged.read_bytes() == EDITED.encode("utf-8")
    assert cab["xml"].read_bytes() == LIST.encode("utf-8")
    assert not _baks(cab)


def test_game_names_with_square_brackets_print_as_they_are(cab):
    # "[b]" (GoodTools' bad-dump tag) is also Rich's markup for bold.
    text = LIST.replace("Doom II", "Doom II [b]")
    cab["xml"].write_bytes(text.encode("utf-8"))

    result = _run("--from-csv", _csv(cab, "game,year\r\nDoom II [b],1993\r\n"))

    assert result.exit_code == 0, result.output
    assert "Doom II [b]" in result.output


# ── matching games ───────────────────────────────────────────────────────────

def test_unknown_games_are_listed_and_the_rest_is_written(cab):
    csv = _csv(cab, (
        "game,year\r\n"
        "Aliens TCC,1994\r\n"
        "Doom II - Hell on Earth,1994\r\n"
        "Plutonia 2,2009\r\n"
        "Aliens TC,1994\r\n"
    ))

    result = _run("--from-csv", csv, "--apply")

    assert result.exit_code == 1, result.output
    out = _flat(result.output)
    assert "3 game(s) in details.csv aren't in Doom's database, so they're left out:" in out
    assert "line 2: Aliens TCC (did you mean Aliens TC?)" in out
    assert ("line 3: Doom II - Hell on Earth (it's the description of Doom II; "
            "'game' takes the name)") in out
    assert "line 4: Plutonia 2" in out
    assert _games(cab["xml"])["Aliens TC"].year == "1994"


def test_a_name_in_another_case_matches_only_when_one_game_has_it(cab):
    text = LIST.replace(
        '  <game name="Crossing Acheron">', '  <game name="CROSSING ACHERON">'
        "<enabled>Yes</enabled></game>\r\n"
        '  <game name="Crossing Acheron">')
    cab["xml"].write_bytes(text.encode("utf-8"))
    csv = _csv(cab, "game,year\r\naliens tc,1994\r\ncrossing acheron,1994\r\n")

    result = _run("--from-csv", csv, "--apply")

    assert result.exit_code == 1, result.output
    assert "line 3: crossing acheron" in _flat(result.output)
    games = _games(cab["xml"])
    assert games["Aliens TC"].year == "1994"
    assert games["Crossing Acheron"].year == games["CROSSING ACHERON"].year == ""


def test_two_rows_for_one_game_stop_before_anything_is_written(cab):
    csv = _csv(cab, "game,year\r\nAliens TC,1994\r\nDoom II,1994\r\naliens tc,1995\r\n")

    result = _run("--from-csv", csv, "--apply")

    assert result.exit_code == 1
    out = _flat(result.output)
    assert "line 4: Aliens TC has a row already (line 2); give each game one row" in out
    assert "Nothing was changed." in out
    assert cab["xml"].read_bytes() == LIST.encode("utf-8")
    assert not _baks(cab) and not cab["edits"].exists()


# ── reading the CSV ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,problem", [
    ("game,author\r\nAliens TC,Justin Fisher\r\n",
     "column 'author' isn't a field batch-edit knows "
     "(description, genre, year, manufacturer, rating, players)"),
    ("name,year\r\nAliens TC,1994\r\n", "the first line has no 'game' column"),
    ("game\r\nAliens TC\r\n", "the first line names no field beside 'game'"),
    ("game,year,Year\r\nAliens TC,1994,1994\r\n", "column year is there twice"),
    ("game,year,\r\nAliens TC,1994,x\r\n", "line 2: a value under a column with no name"),
    ("game,year\r\n,1994\r\n", "line 2: no game name"),
    ('game,description\r\nAliens TC,"Aliens\r\nTC"\r\n',
     "the description of Aliens TC has a line break"),
])
def test_csv_problems_stop_before_anything_is_written(cab, text, problem):
    result = _run("--from-csv", _csv(cab, text), "--apply")

    assert result.exit_code == 1
    assert problem in _flat(result.output)
    assert "Nothing was changed." in _flat(result.output)
    assert cab["xml"].read_bytes() == LIST.encode("utf-8")


@pytest.mark.parametrize("encoding,bom,sep", [
    ("utf-8", b"", ","),
    ("utf-8", b"\xef\xbb\xbf", ","),
    ("cp1252", b"", ","),
    ("utf-8", b"", "\t"),
    ("cp1252", b"", ";"),
])
def test_csv_encodings_and_separators(cab, encoding, bom, sep):
    text = f"Game{sep}Manufacturer{sep}Year\r\nAliens TC{sep}Rémi Fischer{sep}1994\r\n"

    result = _run("--from-csv", _csv(cab, text, encoding=encoding, bom=bom), "--apply")

    assert result.exit_code == 0, result.output
    data = cab["xml"].read_bytes()
    assert "<manufacturer>Rémi Fischer</manufacturer>".encode("utf-8") in data
    assert data.count(b"\r\n") == LIST.count("\r\n")


def test_values_are_escaped_and_columns_any_case(cab):
    csv = _csv(cab, 'GAME,Description\r\nAliens TC,"Aliens TC <Fisher & ""Co"">"\r\n')

    result = _run("--from-csv", csv, "--apply")

    assert result.exit_code == 0, result.output
    assert (b'<description>Aliens TC &lt;Fisher &amp; "Co"&gt;</description>'
            in cab["xml"].read_bytes())
    assert _games(cab["xml"])["Aliens TC"].description == 'Aliens TC <Fisher & "Co">'


def test_from_csv_with_filter_or_set_is_a_usage_error(cab):
    result = CliRunner().invoke(cli, ["batch-edit", "--system", "Doom", "--from-csv",
                                      _csv(cab, CSV), "--set", "genre=Shooter"])

    assert result.exit_code == 2
    assert "--from-csv gives each game its own values" in result.output


# ── the database save ────────────────────────────────────────────────────────

def _edit(path, **fields_by_game):
    db = HyperspinDatabase("Doom", path)
    db.load()
    for name, fields in fields_by_game.items():
        game = db.get(name)
        for field_name, value in fields.items():
            setattr(game, field_name, value)
        db.update_game(game)
    return db


@pytest.mark.parametrize("stdlib", [False, True])
def test_a_field_edit_saves_into_the_files_own_text(tmp_path, monkeypatch, stdlib):
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    freeze_time(monkeypatch, database)
    path = tmp_path / "Doom.xml"
    path.write_bytes(LIST.encode("utf-8"))

    _edit(path, **{"Aliens TC": {"manufacturer": "Justin Fisher", "year": "1994",
                                 "genre": "Shooter"},
                   "Crossing Acheron": {"manufacturer": "John Anderson (Dr. Sleep)",
                                        "year": "1994"}}).save(backup=False)

    assert path.read_bytes() == EDITED.encode("utf-8")


def test_missing_fields_go_beside_the_fields_around_them(tmp_path, monkeypatch):
    freeze_time(monkeypatch, database)
    text = ('<menu>\n  <game name="A">\n    <crc>1</crc>\n    <genre>X</genre>\n'
            '  </game>\n  <game name="B"><description>B</description></game>\n</menu>\n')
    path = tmp_path / "Doom.xml"
    path.write_bytes(text.encode("utf-8"))

    _edit(path, A={"description": "Alpha", "cloneof": "Z", "year": "1990", "players": "2"},
          B={"rating": "5"}).save(backup=False)

    assert path.read_text(encoding="utf-8") == (
        '<menu>\n  <game name="A">\n    <description>Alpha</description>\n'
        "    <cloneof>Z</cloneof>\n    <crc>1</crc>\n    <year>1990</year>\n"
        "    <genre>X</genre>\n    <players>2</players>\n  </game>\n"
        '  <game name="B"><description>B</description><rating>5</rating></game>\n</menu>\n')


def test_an_edit_and_a_new_game_in_one_save(tmp_path, monkeypatch):
    freeze_time(monkeypatch, database)
    path = tmp_path / "Doom.xml"
    path.write_bytes(LIST.encode("utf-8"))
    db = _edit(path, **{"Doom II": {"year": "1995"}})
    db.upsert_game(GameEntry(name="Eviternity", description="Eviternity"))

    db.save(backup=False)

    data = path.read_bytes().decode("utf-8")
    assert data.startswith(LIST.replace("05/13/2015", "2026-11-04").split('  <game name="Doom II"')[0])
    assert "    <year>1995</year>\r\n" in data
    assert '  <game name="Eviternity">\r\n    <description>Eviternity</description>' in data
    assert data.endswith("  </game>\r\n</menu>\r\n")
    assert list(_games(path)) == ["Aliens TC", "Crossing Acheron", "Doom II", "Eviternity"]


def test_an_emptied_description_is_written_as_the_name(tmp_path):
    path = tmp_path / "Doom.xml"
    path.write_bytes(LIST.encode("utf-8"))

    _edit(path, **{"Doom II": {"description": ""}}).save(backup=False)

    assert b"    <description>Doom II</description>\r\n" in path.read_bytes()


@pytest.mark.parametrize("stdlib", [False, True])
def test_a_declared_single_byte_list_keeps_its_encoding(tmp_path, monkeypatch, stdlib):
    if stdlib:
        monkeypatch.setattr(database, "_LET", None)
    text = LIST.replace('<?xml version="1.0"?>', '<?xml version="1.0" encoding="ISO-8859-1"?>')
    path = tmp_path / "Doom.xml"
    path.write_bytes(text.encode("latin-1"))

    _edit(path, **{"Aliens TC": {"manufacturer": "Rémi"}}).save(backup=False)

    data = path.read_bytes()
    assert "<manufacturer>Rémi</manufacturer>\r\n".encode("latin-1") in data
    assert data.count(b"\r\n") == text.count("\r\n")


def test_a_utf16_list_keeps_its_encoding(tmp_path):
    path = tmp_path / "Doom.xml"
    path.write_bytes(b"\xff\xfe" + LIST.replace('<?xml version="1.0"?>',
                                                 '<?xml version="1.0" encoding="UTF-16"?>')
                     .encode("utf-16-le"))

    _edit(path, **{"Aliens TC": {"year": "1994"}}).save(backup=False)

    data = path.read_bytes()
    assert data.startswith(b"\xff\xfe")
    assert "    <year>1994</year>\r\n".encode("utf-16-le") in data
    assert _games(path)["Aliens TC"].year == "1994"


@pytest.mark.parametrize("change,text", [
    ({"year": "1994"}, LIST.replace("<year/>", "<year><!-- ? -->1990</year>")),
    ({"year": "1994"}, LIST.replace("<year/>", "<year/><year/>")),
    ({"year": "1994"}, LIST.replace("<year/>", "<extra><year>1990</year></extra>")),
    ({"manufacturer": "Москва"},
     LIST.replace('<?xml version="1.0"?>', '<?xml version="1.0" encoding="ISO-8859-1"?>')),
    ({"enabled": "No"}, LIST),
])
def test_what_the_text_edit_cant_follow_still_saves_through_the_tree(tmp_path, change, text):
    path = tmp_path / "Doom.xml"
    path.write_bytes(text.encode("latin-1" if "8859" in text else "utf-8"))

    _edit(path, **{"Aliens TC": change}).save(backup=False)

    data = path.read_bytes()
    # The tree rewrites the layout, but keeps the file's CRLF line endings.
    assert data.count(b"\n") == data.count(b"\r\n")
    game = _games(path)["Aliens TC"]
    for field_name, value in change.items():
        assert getattr(game, field_name) == value
