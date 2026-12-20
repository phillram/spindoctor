"""Games hidden by a commented-out ``<game>`` entry stay hidden.

A common way to hide a game in HyperSpin is to wrap its ``<game>`` entry in
``<!-- -->`` and leave the file where it is: older builds, HyperList users and
hand edits do it. SpinDoctor reads past comments, so the file looked like a
ROM with no entry, and ``update-db`` (adding is on by default) proposed a new
entry for each: ``--apply`` brought every hidden game back. ``add-system`` and
``add-pc-system`` did the same. A name in a commented-out ``<game>`` start tag
now counts as hidden on purpose: left out and counted on its own line.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor.audit import audit_system
from spindoctor.cli import cli
from spindoctor.database import HyperspinDatabase
from tests.helpers import build_nes_library

try:
    import lxml  # noqa: F401
    HAS_LXML = True
except ImportError:  # pragma: no cover - lxml is a test dependency
    HAS_LXML = False

HIDDEN_ONE = """\
  <!--<game name="Kirby's Adventure (USA)">
    <description>Kirby's Adventure (USA)</description>
    <enabled>Yes</enabled>
  </game>-->
"""
# Several entries in one comment, over several lines, one self-closing and
# single-quoted with an entity in its name.
HIDDEN_SEVERAL = """\
  <!--
  <game name="Metroid (USA) (Disc 2)"><description>Metroid</description></game>
  <game name='Tom &amp; Jerry (USA)'/>
  -->
"""
# Comments that aren't games.
NOT_GAMES = """\
  <!-- Updated by HyperList -->
  <!-- removed <gameplay> notes; see the <games> list -->
  <!-- game name="Contra Force (USA)" was here -->
"""

NES_XML = f"""\
<?xml version="1.0"?>
<menu>
{NOT_GAMES}  <header>
    <listname>nes</listname>
    <lastlistupdate>2020-01-01</lastlistupdate>
  </header>
  <game name="contra">
    <description>Contra</description>
  </game>
{HIDDEN_ONE}  <game name="mario">
    <description>Super Mario</description>
  </game>
{HIDDEN_SEVERAL}  <game name="zelda">
    <description>Zelda</description>
  </game>
</menu>
"""

HIDDEN_NAMES = ["Kirby's Adventure (USA)", "Metroid (USA) (Disc 2)", "Tom & Jerry (USA)"]
MISSING = "Metroid (USA)"


@pytest.fixture(params=["lxml", "stdlib"])
def backend(request, monkeypatch):
    from spindoctor import database

    if request.param == "stdlib":
        monkeypatch.setattr(database, "_LET", None)
    elif not HAS_LXML:
        pytest.skip("lxml not installed")
    return request.param


def _db(tmp_path, text):
    path = tmp_path / "nes.xml"
    path.write_text(text, encoding="utf-8")
    return HyperspinDatabase("nes", path)


# ── reading the comments ─────────────────────────────────────────────────────

def test_one_commented_out_entry_over_several_lines(tmp_path, backend):
    db = _db(tmp_path, f'<menu><game name="a"/>\n{HIDDEN_ONE}</menu>')
    assert db.commented_out_names() == ["Kirby's Adventure (USA)"]
    assert set(db.games()) == {"a"}


def test_several_entries_in_one_comment_each_count(tmp_path, backend):
    db = _db(tmp_path, f"<menu>\n{HIDDEN_SEVERAL}</menu>")
    assert db.commented_out_names() == ["Metroid (USA) (Disc 2)", "Tom & Jerry (USA)"]


def test_a_comment_that_is_not_a_game_counts_for_nothing(tmp_path, backend):
    db = _db(tmp_path, f'<menu>\n{NOT_GAMES}<game name="a"/><!-- <game> --></menu>')
    assert db.commented_out_names() == []


def test_the_whole_list_in_file_order(tmp_path, backend):
    assert _db(tmp_path, NES_XML).commented_out_names() == HIDDEN_NAMES


def test_a_name_that_is_also_listed_is_not_hidden(tmp_path, backend):
    db = _db(tmp_path, '<menu><!-- <game name="Zelda"/> <game name="old"/> -->'
                       '<game name="zelda"/><!-- <game name="old"/> --></menu>')
    assert db.commented_out_names() == ["old"]


def test_a_comment_inside_an_entry_counts_too(tmp_path, backend):
    db = _db(tmp_path, '<menu><game name="a"><!-- <game name="b"/> --></game></menu>')
    assert db.commented_out_names() == ["b"]


def test_a_comment_before_the_menu_counts_with_lxml(tmp_path):
    if not HAS_LXML:
        pytest.skip("lxml not installed")
    db = _db(tmp_path, '<!-- <game name="before"/> --><menu><game name="a"/></menu>'
                       '<!-- <game name="after"/> -->')
    assert db.commented_out_names() == ["before", "after"]


def test_no_file_no_names(tmp_path):
    assert HyperspinDatabase("nes", tmp_path / "missing.xml").commented_out_names() == []


# ── audit ────────────────────────────────────────────────────────────────────

def _library(tmp_path):
    cfg = build_nes_library(tmp_path)
    roms = Path(cfg.roms_dir) / "nes"
    for stem in HIDDEN_NAMES + [MISSING]:
        (roms / f"{stem}.nes").write_text("rom", encoding="utf-8")
    xml = Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml"
    xml.write_text(NES_XML, encoding="utf-8")
    return cfg, xml


def test_audit_counts_hidden_files_apart_from_missing_entries(tmp_path, config_home):
    cfg, _xml = _library(tmp_path)

    result = audit_system("nes", cfg, check_media_flag=False)

    assert [e.rom_name for e in result.roms_only] == [MISSING]
    assert result.roms_not_in_db == 1
    assert sorted(e.rom_name for e in result.commented_out_roms) == sorted(HIDDEN_NAMES)
    assert not any(e.needs_attention for e in result.commented_out_roms)
    assert not any(f.rom_name in HIDDEN_NAMES for f in result.fuzzy_matches)


def test_hidden_matches_whatever_the_case(tmp_path, config_home):
    cfg, xml = _library(tmp_path)
    xml.write_text(NES_XML.replace("Kirby's Adventure (USA)", "KIRBY'S ADVENTURE (usa)"),
                   encoding="utf-8")

    result = audit_system("nes", cfg, check_media_flag=False)

    assert "Kirby's Adventure (USA)" in {e.rom_name for e in result.commented_out_roms}
    assert [e.rom_name for e in result.roms_only] == [MISSING]


def test_audit_command_has_its_own_line_and_detailed_lists_them(tmp_path, config_home):
    _library(tmp_path)

    plain = CliRunner().invoke(cli, ["audit", "--system", "nes", "--no-media"])
    detailed = CliRunner().invoke(cli, ["audit", "--system", "nes", "--no-media", "--detailed"])

    assert plain.exit_code == 0, plain.output
    out = unstyle(plain.output)
    assert "Hidden by a commented-out entry:" in out
    assert "Tom & Jerry (USA)" not in out
    assert detailed.exit_code == 0, detailed.output
    for name in HIDDEN_NAMES:
        assert name in unstyle(detailed.output)


# ── update-db ────────────────────────────────────────────────────────────────

def _update_db(*args):
    return CliRunner().invoke(cli, ["update-db", "--system", "nes", *args])


def test_dry_run_proposes_only_the_missing_entry(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)
    before = xml.read_bytes()

    result = _update_db()

    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert f"+ {MISSING} " in out
    for name in HIDDEN_NAMES:
        assert f"+ {name} " not in out
    assert "3 game(s) hidden by a commented-out entry were left out." in out
    assert xml.read_bytes() == before


def test_apply_adds_the_missing_entry_and_keeps_the_comments(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)

    result = _update_db("--apply")

    assert result.exit_code == 0, result.output
    db = HyperspinDatabase("nes", xml)
    assert set(db.games()) == {"contra", "mario", "zelda", MISSING}
    text = xml.read_text(encoding="utf-8")
    for block in (HIDDEN_ONE, HIDDEN_SEVERAL, NOT_GAMES):
        assert block in text
    assert db.commented_out_names() == HIDDEN_NAMES


def test_nothing_else_missing_is_in_sync(tmp_path, config_home):
    cfg, xml = _library(tmp_path)
    (Path(cfg.roms_dir) / "nes" / f"{MISSING}.nes").unlink()
    before = xml.read_bytes()

    result = _update_db("--apply")

    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert "Database already in sync." in out
    assert "3 game(s) hidden by a commented-out entry were left out." in out
    assert xml.read_bytes() == before


def test_a_plain_missing_entry_is_still_added(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    (Path(cfg.roms_dir) / "nes" / f"{MISSING}.nes").write_text("rom", encoding="utf-8")
    xml = Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml"

    result = _update_db("--apply")

    assert result.exit_code == 0, result.output
    assert MISSING in HyperspinDatabase("nes", xml).games()
    assert "commented-out" not in unstyle(result.output)


def test_a_named_hidden_game_is_reported_not_added(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)
    before = xml.read_bytes()

    result = _update_db("--game", "tom & jerry (usa)", "--apply")

    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert "Tom & Jerry (USA): hidden by a commented-out entry, left out" in out
    assert "were left out" not in out
    assert xml.read_bytes() == before


# ── add-system and add-pc-system ─────────────────────────────────────────────

def test_add_system_leaves_hidden_games_out(tmp_path, config_home):
    _cfg, xml = _library(tmp_path)

    result = CliRunner().invoke(cli, [
        "add-system", "nes", "--no-menu", "--no-system-media", "--no-game-media", "--apply"])

    assert result.exit_code == 0, result.output
    assert set(HyperspinDatabase("nes", xml).games()) == {"contra", "mario", "zelda", MISSING}
    assert "3 game(s) hidden by a commented-out entry were left out." in unstyle(result.output)


def test_add_pc_system_leaves_hidden_titles_out(tmp_path, config_home, monkeypatch):
    import spindoctor.pc_titles as pc_titles_mod

    monkeypatch.setattr(pc_titles_mod, "CACHE_DIR", config_home / "pc_titles_cache")
    roms = tmp_path / "roms"
    hs = tmp_path / "hs"
    rl = tmp_path / "rl"
    for d in (roms / "PC Games", hs / "Databases" / "PC Games", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    for title in ("Doom II - Hell on Earth", "aVoid", "Quake"):
        (roms / "PC Games" / f"{title}.lnk").touch()
    xml = hs / "Databases" / "PC Games" / "PC Games.xml"
    xml.write_text('<?xml version="1.0"?>\n<menu>\n'
                   '  <game name="Doom II - Hell on Earth"><description>Doom II</description></game>\n'
                   '  <!-- <game name="aVoid"><description>aVoid</description></game> -->\n'
                   '</menu>\n', encoding="utf-8")
    cfg = config_mod.Config(roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    config_mod.save_config(cfg)
    config_mod.reset_override_cache()
    base = ["add-pc-system", "PC Games", "--no-system-media", "--no-game-media",
            "--no-menu", "--no-interactive", "--no-pclauncher"]

    dry = CliRunner().invoke(cli, base, catch_exceptions=False)
    verbose = CliRunner().invoke(cli, base + ["--verbose"], catch_exceptions=False)
    applied = CliRunner().invoke(cli, base + ["--apply"], catch_exceptions=False)

    assert dry.exit_code == 0, dry.output
    assert "would add: Quake" in unstyle(dry.output)
    assert "would add: aVoid" not in unstyle(dry.output)
    assert "1 game(s) hidden by a commented-out entry were left out." in unstyle(dry.output)
    assert "hidden    aVoid" in unstyle(verbose.output)
    assert applied.exit_code == 0, applied.output
    db = HyperspinDatabase("PC Games", xml)
    assert set(db.games()) == {"Doom II - Hell on Earth", "Quake"}
    assert db.commented_out_names() == ["aVoid"]
