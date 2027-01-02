"""Batch metadata editor + atomic game rename / clone."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

from spindoctor import config
from spindoctor import database
from spindoctor import edit

import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from tests.helpers import build_nes_library

import spindoctor.edit as edit_mod
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.database import GameEntry, HyperspinDatabase
from spindoctor.edit import (
    EditChange, apply_batch_edit, apply_rename, build_filter,
    find_matching_games, list_edit_manifests, list_rename_manifests,
    parse_filter_clause, parse_year_range, plan_batch_edit, plan_rename,
    undo_batch_edit, undo_rename,
    _rewrite_pclauncher_section,
)


@pytest.fixture
def isolated_config(config_home, monkeypatch):
    monkeypatch.setattr(edit_mod, "EDIT_DIR", config_home / "edits")
    monkeypatch.setattr(edit_mod, "RENAME_DIR", config_home / "renames")


# ─── filter parsing ───────────────────────────────────────────────────────────


def test_parse_filter_clause_basic():
    assert parse_filter_clause("genre=Action") == ("genre", "Action")
    assert parse_filter_clause(" name = *Mario* ") == ("name", "*Mario*")


def test_parse_filter_clause_rejects_no_equals():
    with pytest.raises(ValueError):
        parse_filter_clause("garbage")


def test_parse_year_range_variants():
    assert parse_year_range("1980-1989") == (1980, 1989)
    assert parse_year_range("1986") == (1986, 1986)
    assert parse_year_range("1980-") == (1980, 9999)
    assert parse_year_range("-1989") == (0, 1989)
    with pytest.raises(ValueError):
        parse_year_range("1990-1980")


@pytest.mark.parametrize("clauses", [
    ["bogus=value"],
    ["missing=cloneof"],
], ids=["unknown-key", "unknown-missing-field"])
def test_build_filter_unknown_clause_raises(clauses):
    with pytest.raises(ValueError):
        build_filter("nes", clauses)


# ─── filtered selection ───────────────────────────────────────────────────────


@pytest.mark.parametrize("clauses,expected", [
    (["genre=Action"], ["contra", "zelda"]),
    (["missing=rating"], ["contra", "mario"]),
    (["year=1985-1986"], ["mario", "zelda"]),
    (["name=mar*"], ["mario"]),
    (["genre=Action", "manufacturer=Nintendo"], ["zelda"]),
], ids=["genre", "missing-field", "year-range", "name-glob", "combined"])
def test_find_matching_games_filter(isolated_config, tmp_path, clauses, expected):
    cfg = build_nes_library(tmp_path)
    f = build_filter("nes", clauses)
    matches = sorted(g.name for g in find_matching_games(cfg, f))
    assert matches == expected


# ─── batch edit apply / undo ──────────────────────────────────────────────────


def test_plan_batch_edit_set_and_clear():
    games = [GameEntry(name="a", rating="3", genre="Old")]
    plan = plan_batch_edit(
        games,
        [EditChange("rating", "5", "set"),
         EditChange("genre", "", "clear")],
    )
    assert plan["a"]["rating"] == ("3", "5")
    assert plan["a"]["genre"] == ("Old", "")


def test_plan_batch_edit_append_prepend():
    games = [GameEntry(name="a", description="Game")]
    plan = plan_batch_edit(
        games,
        [EditChange("description", " (USA)", "append")],
    )
    assert plan["a"]["description"][1].endswith("(USA)")

    plan2 = plan_batch_edit(
        games,
        [EditChange("description", "Old", "prepend")],
    )
    assert plan2["a"]["description"][1].startswith("Old ")


def test_plan_batch_edit_no_op_skipped():
    games = [GameEntry(name="a", rating="5")]
    plan = plan_batch_edit(games, [EditChange("rating", "5", "set")])
    assert plan == {}


def test_apply_batch_edit_round_trip(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    f = build_filter("nes", ["genre=Action"])
    games = find_matching_games(cfg, f)
    assert {g.name for g in games} == {"zelda", "contra"}

    results, manifest = apply_batch_edit(
        cfg, "nes", games, [EditChange("rating", "5", "set")],
    )
    assert manifest is not None and manifest.exists()
    edited = {r.game_name for r in results if not r.skipped}
    # Zelda was already 5 → no-op; contra moves from "" to "5"
    assert "contra" in edited

    # Verify on disk
    games_after = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert games_after["contra"].rating == "5"
    assert games_after["zelda"].rating == "5"

    # Backup file landed alongside the DB
    backups = list((Path(cfg.hyperspin_dir) / "Databases" / "nes").glob("*.bak"))
    assert backups, "expected save() to write a .bak"

    # Undo restores the previous state
    undo_results = undo_batch_edit(manifest, cfg)
    assert any(r.game_name == "contra" and not r.skipped for r in undo_results)
    games_post_undo = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert games_post_undo["contra"].rating == ""
    assert not manifest.exists()


def test_apply_batch_edit_sets_players_field(isolated_config, tmp_path):
    """``--set players=2`` writes the value and ``--undo`` clears it back."""
    cfg = build_nes_library(tmp_path)
    games = find_matching_games(cfg, build_filter("nes", ["name=mario"]))
    assert games and games[0].players == ""

    results, manifest = apply_batch_edit(
        cfg, "nes", games, [EditChange("players", "2", "set")],
    )
    assert manifest is not None and manifest.exists()
    edited = {r.game_name for r in results if not r.skipped}
    assert "mario" in edited

    # In-memory game object got the new value.
    after = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert after["mario"].players == "2"

    # On-disk XML carries <players>2</players>.
    db_xml = (Path(cfg.hyperspin_dir) / "Databases" / "nes" / "nes.xml").read_text(
        encoding="utf-8",
    )
    assert "<players>2</players>" in db_xml

    # Undo restores the empty value and drops the manifest.
    undo_batch_edit(manifest, cfg)
    after_undo = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert after_undo["mario"].players == ""
    assert not manifest.exists()


def _nes_game(cfg, name):
    return next(g for g in find_matching_games(cfg, build_filter("nes", [])) if g.name == name)


def _batch_edit(cfg, name, *changes):
    games = [_nes_game(cfg, name)]
    return apply_batch_edit(cfg, "nes", games, [EditChange(*c) for c in changes])[1]


def test_batch_edit_undo_keeps_fields_edited_later(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    first = _batch_edit(cfg, "mario", ("genre", "Jump", "set"))
    _batch_edit(cfg, "mario", ("rating", "5", "set"), ("year", "1987", "set"))

    undo_batch_edit(first, cfg)

    mario = _nes_game(cfg, "mario")
    assert (mario.genre, mario.rating, mario.year) == ("Platformer", "5", "1987")
    assert not first.exists()


def test_batch_edit_undo_reports_a_field_changed_again_since(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    first = _batch_edit(cfg, "mario", ("genre", "Jump", "set"), ("description", "", "clear"))
    second = _batch_edit(cfg, "mario", ("genre", "Run", "set"))

    result = CliRunner().invoke(cli, ["batch-edit", "--undo", str(first)])

    assert result.exit_code == 1, result.output
    assert "genre was changed after this edit" in " ".join(result.output.split())
    mario = _nes_game(cfg, "mario")
    assert (mario.genre, mario.description) == ("Run", "Super Mario")
    # Once the later edit is undone, the rest of the first one can be too.
    undo_batch_edit(second, cfg)
    undo_batch_edit(first, cfg)
    assert _nes_game(cfg, "mario").genre == "Platformer"
    assert not first.exists()


def test_list_edit_manifests_after_apply(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    games = find_matching_games(cfg, build_filter("nes", ["name=mario"]))
    apply_batch_edit(cfg, "nes", games, [EditChange("rating", "4", "set")])
    manifests = list_edit_manifests()
    assert len(manifests) == 1


# ─── rename ───────────────────────────────────────────────────────────────────


def test_plan_rename_lists_rom_db_and_media(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "mario_v2")
    kinds = {ch.kind for ch in plan.file_changes}
    assert {"rom", "db", "media"}.issubset(kinds)
    media_types = {ch.media_type for ch in plan.file_changes if ch.kind == "media"}
    assert "wheel" in media_types
    assert "snap" in media_types


def test_plan_rename_rejects_existing_target(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    with pytest.raises(ValueError):
        plan_rename(cfg, "nes", "mario", "zelda")


def test_apply_rename_moves_rom_db_and_media(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "super_mario_bros")
    applied, manifest = apply_rename(plan, cfg)
    assert manifest is not None and manifest.exists()

    # ROM moved
    assert not (Path(cfg.roms_dir) / "nes" / "mario.nes").exists()
    assert (Path(cfg.roms_dir) / "nes" / "super_mario_bros.nes").exists()

    # Media moved
    media_root = Path(cfg.hyperspin_dir) / "Media" / "nes" / "Images"
    assert not (media_root / "Wheel" / "mario.png").exists()
    assert (media_root / "Wheel" / "super_mario_bros.png").exists()
    assert (media_root / "Artwork3" / "super_mario_bros.png").exists()

    # DB updated
    games = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert "mario" not in games
    assert "super_mario_bros" in games


def test_apply_rename_undo_round_trip(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "super_mario_bros")
    _, manifest = apply_rename(plan, cfg)

    undo_rename(manifest, cfg)

    assert (Path(cfg.roms_dir) / "nes" / "mario.nes").exists()
    media_root = Path(cfg.hyperspin_dir) / "Media" / "nes" / "Images"
    assert (media_root / "Wheel" / "mario.png").exists()

    games = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert "mario" in games
    assert "super_mario_bros" not in games
    assert not manifest.exists()


# ─── clone ────────────────────────────────────────────────────────────────────


def test_apply_clone_preserves_original(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "mario (Hack)", clone=True)
    applied, manifest = apply_rename(plan, cfg)
    assert manifest is not None and manifest.exists()

    # Original ROM stayed put
    assert (Path(cfg.roms_dir) / "nes" / "mario.nes").exists()
    assert (Path(cfg.roms_dir) / "nes" / "mario (Hack).nes").exists()

    # Media files duplicated
    wheel_dir = Path(cfg.hyperspin_dir) / "Media" / "nes" / "Images" / "Wheel"
    assert (wheel_dir / "mario.png").exists()
    assert (wheel_dir / "mario (Hack).png").exists()

    # DB has both entries
    games = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert "mario" in games
    assert "mario (Hack)" in games

    # Manifest records clone=True
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["clone"] is True


def test_apply_clone_undo_removes_only_copies(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "mario (Hack)", clone=True)
    _, manifest = apply_rename(plan, cfg)

    undo_rename(manifest, cfg)

    # Original survived
    assert (Path(cfg.roms_dir) / "nes" / "mario.nes").exists()
    # Copy is gone
    assert not (Path(cfg.roms_dir) / "nes" / "mario (Hack).nes").exists()
    wheel_dir = Path(cfg.hyperspin_dir) / "Media" / "nes" / "Images" / "Wheel"
    assert not (wheel_dir / "mario (Hack).png").exists()

    # DB only has the original
    games = {g.name: g for g in find_matching_games(cfg, build_filter("nes", []))}
    assert "mario" in games
    assert "mario (Hack)" not in games


def _edit_entry(cfg, name, **fields):
    db = database.load_database("nes", cfg.databases_dir)
    for field, value in fields.items():
        setattr(db.get(name), field, value)
    db.save()


def _undo(command, manifest, done=True):
    result = CliRunner().invoke(cli, [command, "--undo", str(manifest)])
    assert result.exit_code == 0 and manifest.exists() != done, result.output
    return " ".join(result.output.split())


@pytest.mark.parametrize("title", ["", "Mario 1"])
@pytest.mark.parametrize("edited", [{}, {"description": "My title"}])
def test_rename_undo_keeps_what_was_edited_since(isolated_config, tmp_path, title, edited):
    cfg = build_nes_library(tmp_path)
    before = database.load_database("nes", cfg.databases_dir).get("mario")
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "renamed", new_display_name=title), cfg)
    edited = {**edited, "genre": "Puzzle", "rating": "5"}
    _edit_entry(cfg, "renamed", **edited)

    out = _undo("rename", manifest)

    after = database.load_database("nes", cfg.databases_dir)
    assert after.get("renamed") is None
    assert after.get("mario") == edit.replace(before, **edited)
    assert all(f"{field} {value!r}" in out for field, value in edited.items())
    assert ("description" in out) == ("description" in edited)


def test_rename_undo_brings_the_letter_jump_marker_back(isolated_config, tmp_path):
    """The rename took it off, as the new title starts with another letter."""
    cfg = build_nes_library(tmp_path)
    xml = cfg.databases_dir / "nes" / "nes.xml"
    xml.write_text(xml.read_text(encoding="utf-8").replace(
        '<game name="mario"', '<game name="mario" index="true" image="s"'), encoding="utf-8")
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "bros", new_display_name="Bros"), cfg)
    assert 'index="true"' not in xml.read_text(encoding="utf-8")
    _undo("rename", manifest)
    assert '<game name="mario" index="true" image="s">' in xml.read_text(encoding="utf-8")


def test_rename_undo_leaves_a_new_entry_with_the_old_name(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "renamed"), cfg)
    db = database.load_database("nes", cfg.databases_dir)
    db.upsert_game(GameEntry(name="mario", description="A new one"))
    db.save()

    result = CliRunner().invoke(cli, ["rename", "--undo", str(manifest)])

    assert result.exit_code == 1 and "new entry named 'mario'" in result.output
    after = database.load_database("nes", cfg.databases_dir)
    assert after.get("mario").description == "A new one" and after.get("renamed") is not None


def _clone_with_sheet_and_launcher(tmp_path):
    """A clone of mario with a ROM, a disc sheet, a wheel, and a launcher file."""
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    save_config(cfg)
    (Path(cfg.roms_dir) / "nes" / "mario.cue").write_text('FILE "mario.nes" BINARY\n', encoding="utf-8")
    ini = tmp_path / "rl" / "Modules" / "PCLauncher" / "nes" / "mario.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text("[mario]\nApplication=x.exe\n", encoding="utf-8")
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "hack", clone=True), cfg)
    copies = {"rom": Path(cfg.roms_dir) / "nes" / "hack.nes", "sheet": Path(cfg.roms_dir) / "nes" / "hack.cue",
              "launcher": ini.with_name("hack.ini"), "wheel": cfg.media_dir / "nes" / "Images" / "Wheel" / "hack.png"}
    assert all(p.exists() for p in copies.values())
    return cfg, manifest, copies


def _in_wheel(cfg, name):
    return database.load_database("nes", cfg.databases_dir).get(name) is not None


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("changed", ["rom", "sheet", "launcher"])
def test_clone_undo_keeps_the_whole_game_when_a_game_file_was_changed(isolated_config, tmp_path, changed, gone):
    cfg, manifest, copies = _clone_with_sheet_and_launcher(tmp_path)
    was = copies[changed].read_bytes()
    copies[changed].write_bytes(b"patched")

    out = _undo("clone", manifest, done=False)

    assert copies[changed].name in out and "reverted 0 change(s)" in out
    assert all(p.exists() for p in copies.values()) and _in_wheel(cfg, "hack")
    if gone:
        copies[changed].unlink()
    else:
        copies[changed].write_bytes(was)
    _undo("clone", manifest)
    assert not any(p.exists() for p in copies.values()) and not _in_wheel(cfg, "hack")


def test_clone_undo_keeps_only_the_media_that_was_changed(isolated_config, tmp_path):
    cfg, manifest, copies = _clone_with_sheet_and_launcher(tmp_path)
    was = copies["wheel"].read_bytes()
    copies["wheel"].write_bytes(b"my own")
    _edit_entry(cfg, "hack", genre="Puzzle")

    out = _undo("clone", manifest, done=False)

    assert "hack.png" in out and "genre 'Puzzle'" in out
    assert [k for k, p in copies.items() if p.exists()] == ["wheel"] and not _in_wheel(cfg, "hack")
    # A new game of that name since isn't the clone.
    db = database.load_database("nes", cfg.databases_dir)
    db.upsert_game(GameEntry(name="hack", description="Another game"))
    db.save()
    copies["wheel"].write_bytes(was)
    _undo("clone", manifest)
    assert not copies["wheel"].exists() and _in_wheel(cfg, "hack")


@pytest.mark.parametrize("changed", ["nes/mario.nes", "nes/Images/Wheel/mario.png"])
@pytest.mark.parametrize("gone", [False, True])
def test_clone_undo_goes_ahead_when_only_the_original_was_changed(isolated_config, tmp_path, changed, gone):
    """A better dump of the original made the untouched clone count as changed."""
    cfg, manifest, copies = _clone_with_sheet_and_launcher(tmp_path)
    original = next(p for p in (Path(cfg.roms_dir) / changed, cfg.media_dir / changed) if p.exists())
    original.unlink()
    if not gone:
        original.write_bytes(b"another one")
    _undo("clone", manifest)
    assert not any(p.exists() for p in copies.values()) and not _in_wheel(cfg, "hack")
    assert original.exists() is not gone and _in_wheel(cfg, "mario")


def test_clone_undo_keeps_its_record_while_the_games_folder_is_away(isolated_config, tmp_path):
    """Its copies aren't deleted then: the drive the folder leads to is unplugged."""
    cfg, manifest, copies = _clone_with_sheet_and_launcher(tmp_path)
    roms = Path(cfg.roms_dir) / "nes"
    roms.rename(roms.with_name("unplugged"))
    result = CliRunner().invoke(cli, ["clone", "--undo", str(manifest)])
    assert result.exit_code == 1 and manifest.exists() and _in_wheel(cfg, "hack")
    roms.with_name("unplugged").rename(roms)
    _undo("clone", manifest)
    assert not any(p.exists() for p in copies.values())


def test_undo_of_an_older_clone_waits_for_the_undo_of_a_rename_of_the_original(isolated_config, tmp_path):
    """Its record doesn't say what the copies were like."""
    cfg, manifest, copies = _clone_with_sheet_and_launcher(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    for entry in data["moves"]:
        del entry["made"]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    _, rename = apply_rename(plan_rename(cfg, "nes", "mario", "renamed"), cfg)
    assert "undo that first" in _undo("clone", manifest, done=False)
    assert all(p.exists() for p in copies.values()) and _in_wheel(cfg, "hack")
    _undo("rename", rename)
    _undo("clone", manifest)
    assert not any(p.exists() for p in copies.values()) and not _in_wheel(cfg, "hack")


def test_clone_undo_deletes_a_copy_the_clone_was_stopped_in(isolated_config, tmp_path):
    """Half a file isn't the same as the original either, but nobody changed it."""
    cfg, manifest, copies = _clone_with_sheet_and_launcher(tmp_path)
    copies["rom"].write_bytes(b"")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["pending"] = [str(copies["rom"])]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    _undo("clone", manifest)
    assert not any(p.exists() for p in copies.values())


_CUE = ('FILE "{0}" BINARY\r\n  TRACK 01 MODE2/2352\r\n    INDEX 01 00:00:00\r\n'
        'FILE "mario (Track 2).bin" BINARY\r\n')


@pytest.mark.parametrize("clone", [False, True])
@pytest.mark.parametrize("suffix,template,old,new", [
    (".cue", _CUE, "mario.bin", "Pok\xe9 Mario.bin"),
    (".cue", "REM old tool\nFILE {0} BINARY\n", "mario.bin", '"Pok\xe9 Mario.bin"'),
    (".gdi", '2\r\n1 0 4 2352 "{0}" 0\r\n2 450 0 2352 track02.raw 0\r\n', "MARIO.BIN", "Pok\xe9 Mario.bin"),
    (".gdi", "1\n1 0 4 2352 {0} 0\n", "mario.bin", '"Pok\xe9 Mario.bin"'),
    (".m3u", "#EXTM3U\r\n.\\{0}\r\nluigi.bin|Disc 2", "mario.bin", "Pok\xe9 Mario.bin"),
])
@pytest.mark.parametrize("encoding,bom", [("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"), ("utf-16-le", b"\xff\xfe")])
def test_rename_points_disc_sheets_at_the_new_files(
    isolated_config, tmp_path, clone, suffix, template, old, new, encoding, bom,
):
    cfg = build_nes_library(tmp_path)
    folder = Path(cfg.roms_dir) / "nes"
    (folder / "mario.bin").write_bytes(b"disc")
    before = bom + template.format(old).encode(encoding)
    (folder / f"mario{suffix}").write_bytes(before)

    plan = plan_rename(cfg, "nes", "mario", "Pok\xe9 Mario", clone=clone)
    _, manifest = apply_rename(plan, cfg)

    renamed = folder / f"Pok\xe9 Mario{suffix}"
    assert renamed.read_bytes() == bom + template.format(new).encode(encoding)
    assert (folder / f"mario{suffix}").exists() == clone
    if clone:
        assert (folder / f"mario{suffix}").read_bytes() == before

    assert all("fail" not in c.note for c in undo_rename(manifest, cfg))
    assert (folder / f"mario{suffix}").read_bytes() == before
    assert not renamed.exists() and not manifest.exists()


def test_rename_updates_a_playlist_in_the_windows_code_page_and_undo_keeps_later_edits(
    isolated_config, tmp_path,
):
    cfg = build_nes_library(tmp_path)
    folder = Path(cfg.roms_dir) / "nes"
    (folder / "mario").mkdir()
    (folder / "mario" / "mario (Disc 2).chd").write_bytes(b"disc 2")
    playlist = folder / "Collection.m3u"
    before = b"mario.nes\r\nmario/mario (Disc 2).chd\r\n\x81 Pok\xe9mon.chd\r\n"
    playlist.write_bytes(before)
    edited = b"renamed.nes\r\nrenamed/mario (Disc 2).chd\r\n\x81 Pok\xe9mon.chd\r\n"

    plan = plan_rename(cfg, "nes", "mario", "renamed")
    assert [ch.src for ch in plan.file_changes if ch.kind == "sheet"] == [playlist]
    _, manifest = apply_rename(plan, cfg)
    assert playlist.read_bytes() == edited

    playlist.write_bytes(edited + b"added later.chd\r\n")
    undo_rename(manifest, cfg)
    assert playlist.read_bytes() == before + b"added later.chd\r\n"
    assert not manifest.exists()

    # A name its encoding can't hold stops the rename before anything moves.
    with pytest.raises(ValueError, match="Collection.m3u"):
        plan_rename(cfg, "nes", "mario", "\u30de\u30ea\u30aa")
    assert (folder / "mario.nes").exists()


def test_list_rename_manifests_after_apply(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "renamed")
    apply_rename(plan, cfg)
    manifests = list_rename_manifests()
    assert len(manifests) == 1


# ─── _rewrite_pclauncher_section ──────────────────────────────────────────────


def test_rewrite_pclauncher_section_replaces_header(tmp_path):
    """Section header is replaced; Application= line is left verbatim."""
    ini = tmp_path / "Submachine Legacy.ini"
    ini.write_text(
        "[Submachine Legacy]\nApplication=J:\\Games\\sub.exe\nWorkingFolder=J:\\Games\n",
        encoding="utf-8",
    )
    _rewrite_pclauncher_section(ini, "Submachine Legacy", "Submachine: Legacy")
    content = ini.read_text(encoding="utf-8")
    assert "[Submachine: Legacy]" in content
    assert "[Submachine Legacy]" not in content
    assert r"Application=J:\Games\sub.exe" in content


def test_rewrite_pclauncher_section_noop_when_header_not_found(tmp_path):
    """File is left unchanged when the expected old header is absent."""
    ini = tmp_path / "Game.ini"
    original = "[DifferentGame]\nApplication=C:\\foo.exe\n"
    ini.write_text(original, encoding="utf-8")
    _rewrite_pclauncher_section(ini, "Game", "New Game")
    assert ini.read_text(encoding="utf-8") == original


def test_rewrite_pclauncher_section_noop_on_missing_file(tmp_path):
    """No error when the INI does not exist."""
    _rewrite_pclauncher_section(tmp_path / "NoExist.ini", "Old", "New")


# ─── plan_rename / apply_rename with PCLauncher INI section rewrite ───────────


def _build_pc_cfg(tmp_path: Path):
    """Minimal PC-system config: one game in the DB + a per-game PCLauncher INI."""
    roms_dir = tmp_path / "roms"
    hs_dir = tmp_path / "hs"
    rl_dir = tmp_path / "rl"
    db_dir = hs_dir / "Databases" / "PC Games"
    db_dir.mkdir(parents=True)
    (roms_dir / "PC Games").mkdir(parents=True)

    db = HyperspinDatabase("PC Games", db_dir / "PC Games.xml")
    db.upsert_game(GameEntry(name="Submachine Legacy"))
    db.save()

    ini_dir = rl_dir / "Modules" / "PCLauncher" / "PC Games"
    ini_dir.mkdir(parents=True)
    (ini_dir / "Submachine Legacy.ini").write_text(
        "[Submachine Legacy]\nApplication=J:\\Games\\sub.exe\n",
        encoding="utf-8",
    )

    cfg = Config()
    cfg.roms_dir = str(roms_dir)
    cfg.hyperspin_dir = str(hs_dir)
    cfg.rocketlauncher_dir = str(rl_dir)
    import spindoctor.config as _cm
    _cm.save_config(cfg)
    return cfg, rl_dir


def test_plan_rename_pclauncher_ini_uses_safe_target_filename(isolated_config, tmp_path):
    """Target INI filename strips Windows-invalid chars; section fields record the full names."""
    cfg, rl_dir = _build_pc_cfg(tmp_path)
    plan = plan_rename(cfg, "PC Games", "Submachine Legacy", "Submachine: Legacy")
    rl_changes = [ch for ch in plan.file_changes if ch.kind == "rl-pclauncher"]
    assert len(rl_changes) == 1
    ch = rl_changes[0]
    # Filename must stay Windows-safe (no colon)
    assert ch.dest.name == "Submachine Legacy.ini"
    # Section fields carry the full names (colon preserved)
    assert ch.ini_old_section == "Submachine Legacy"
    assert ch.ini_new_section == "Submachine: Legacy"


def test_apply_rename_rewrites_pclauncher_section_header(isolated_config, tmp_path):
    """apply_rename rewrites [old section] → [new section] inside the per-game INI."""
    cfg, rl_dir = _build_pc_cfg(tmp_path)
    plan = plan_rename(cfg, "PC Games", "Submachine Legacy", "Submachine: Legacy")
    apply_rename(plan, cfg)

    ini = rl_dir / "Modules" / "PCLauncher" / "PC Games" / "Submachine Legacy.ini"
    assert ini.exists()
    content = ini.read_text(encoding="utf-8")
    assert "[Submachine: Legacy]" in content
    assert "[Submachine Legacy]" not in content


@pytest.mark.parametrize("clone", [False, True])
def test_undo_preserves_shared_media_stems(isolated_config, tmp_path, clone):
    cfg = build_nes_library(tmp_path)
    cfg.roms_dir = str(tmp_path / "no_roms")
    theme = cfg.media_dir / "nes" / "Themes" / "mario"
    theme.mkdir(parents=True)
    (theme / "theme.xml").write_bytes(b"original theme")
    wheel = cfg.media_dir / "nes" / "Images" / "Wheel" / "mario.png"
    if clone:
        # New clone plans refuse sanitized-name collisions outright —
        # and the colliding media file must be untouched by the refusal.
        with pytest.raises(ValueError, match="same file"):
            plan_rename(cfg, "nes", "mario", "mario:", clone=True)
        assert wheel.read_bytes() == b"wheel"
        return
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "mario:", clone=clone), cfg)
    undo_rename(manifest, cfg)
    assert wheel.read_bytes() == b"wheel"
    assert (theme / "theme.xml").read_bytes() == b"original theme"
    assert not manifest.exists()


def test_clone_rejects_shared_launcher_filename(isolated_config, tmp_path):
    cfg, rl = _build_pc_cfg(tmp_path)
    ini = rl / "Modules" / "PCLauncher" / "PC Games" / "Submachine Legacy.ini"
    before = ini.read_bytes()
    with pytest.raises(ValueError, match="same file"):
        plan_rename(cfg, "PC Games", "Submachine Legacy", "Submachine: Legacy", clone=True)
    assert ini.read_bytes() == before


@pytest.mark.parametrize("new_name", ["Submachine: Legacy", "Submachine Remastered"])
def test_undo_rename_restores_launcher_section(isolated_config, tmp_path, new_name):
    cfg, rl = _build_pc_cfg(tmp_path)
    ini = rl / "Modules" / "PCLauncher" / "PC Games" / "Submachine Legacy.ini"
    before = ini.read_bytes()
    _, manifest = apply_rename(plan_rename(cfg, "PC Games", "Submachine Legacy", new_name), cfg)
    undo_rename(manifest, cfg)
    assert ini.read_bytes() == before
    assert not manifest.exists()


def test_rename_undo_refuses_occupied_original_and_retries(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "renamed"), cfg)
    original = Path(cfg.roms_dir) / "nes" / "mario.nes"
    original.write_bytes(b"new user data")
    results = undo_rename(manifest, cfg)
    assert any("failed" in change.note for change in results)
    assert original.read_bytes() == b"new user data"
    assert (original.parent / "renamed.nes").read_bytes() == b"rom"
    pending = json.loads(manifest.read_text(encoding="utf-8"))
    assert len(pending["moves"]) == 1
    db = edit_mod.load_database("nes", cfg.databases_dir)
    assert db.get("renamed") is not None
    # Completed media must not be touched when undo is retried.
    wheel = cfg.media_dir / "nes" / "Images" / "Wheel" / "renamed.png"
    wheel.write_bytes(b"later artwork")
    original.unlink()
    undo_rename(manifest, cfg)
    assert original.read_bytes() == b"rom"
    assert wheel.read_bytes() == b"later artwork"
    assert not manifest.exists()
    assert edit_mod.load_database("nes", cfg.databases_dir).get("mario") is not None


@pytest.mark.parametrize("failure", ["load", "save"])
def test_rename_undo_retries_database_failure_without_replaying_files(
    isolated_config, tmp_path, monkeypatch, failure,
):
    cfg = build_nes_library(tmp_path)
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "renamed"), cfg)
    real_save = HyperspinDatabase.save
    with monkeypatch.context() as patcher:
        def fail_save(*args, **kwargs):
            raise OSError("database locked")
        def fail_load(*args, **kwargs):
            raise ValueError("invalid database XML")
        if failure == "save":
            patcher.setattr(HyperspinDatabase, "save", fail_save)
        else:
            patcher.setattr(edit_mod, "load_database", fail_load)
        results = undo_rename(manifest, cfg)
    assert any("failed" in change.note for change in results)
    assert json.loads(manifest.read_text(encoding="utf-8"))["moves"] == []
    assert HyperspinDatabase.save is real_save
    wheel = cfg.media_dir / "nes" / "Images" / "Wheel" / "renamed.png"
    wheel.write_bytes(b"new artwork")
    undo_rename(manifest, cfg)
    assert wheel.read_bytes() == b"new artwork"
    assert not manifest.exists()


def test_apply_rename_rechecks_database_target_before_moving_files(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    plan = plan_rename(cfg, "nes", "mario", "renamed")
    db = edit_mod.load_database("nes", cfg.databases_dir)
    db.upsert_game(GameEntry(name="renamed", description="New user entry"))
    db.save()
    with pytest.raises(RuntimeError, match="now exists"):
        apply_rename(plan, cfg)
    assert (Path(cfg.roms_dir) / "nes" / "mario.nes").read_bytes() == b"rom"
    assert not (Path(cfg.roms_dir) / "nes" / "renamed.nes").exists()


def test_undo_legacy_clone_manifest_preserves_shared_media(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    _, manifest = apply_rename(plan_rename(cfg, "nes", "mario", "mario_hack", clone=True), cfg)
    original = cfg.media_dir / "nes" / "Images" / "Wheel" / "mario.png"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["moves"].append({"kind": "media", "src": str(original), "dest": str(original), "clone": True})
    manifest.write_text(json.dumps(data), encoding="utf-8")
    undo_rename(manifest, cfg)
    assert original.read_bytes() == b"wheel"
    assert not manifest.exists()


def _collision_cabinet(tmp_path):
    hs = tmp_path / "hs"
    db = hs / "Databases" / "PC" / "PC.xml"
    db.parent.mkdir(parents=True)
    db.write_text('<menu><game name="Foo: Bar"/><game name="Foo Bar"/></menu>')
    return config.Config(hyperspin_dir=str(hs), roms_dir=str(tmp_path / "roms"))


def test_rename_matches_literal_rom_stem(isolated_config, tmp_path):
    name = "Tetris [T+Fre]"
    hs = tmp_path / "hs"
    _write_bytes(hs / "Databases" / "SNES" / "SNES.xml",
          f'<menu><game name="{name}"/></menu>'.encode())
    roms = tmp_path / "roms"
    _write_bytes(roms / "SNES" / f"{name}.zip")
    _write_bytes(roms / "SNES" / f"{name}.Extra.zip")
    cfg = config.Config(hyperspin_dir=str(hs), roms_dir=str(roms))
    plan = edit.plan_rename(cfg, "SNES", name, "New name")
    rom_changes = [c for c in plan.file_changes if c.kind == "rom"]
    assert len(rom_changes) == 1
    assert rom_changes[0].src.name == f"{name}.zip"


@pytest.mark.parametrize("clone", [False, True])
def test_rename_and_clone_preserve_custom_xml_attributes(isolated_config, tmp_path, clone):
    hs = tmp_path / "hs"
    _write_bytes(hs / "Databases" / "PC" / "PC.xml",
          b'<menu><game name="Old" exe="true" custom="value"><description>Game</description></game></menu>')
    cfg = config.Config(hyperspin_dir=str(hs), roms_dir=str(tmp_path / "roms"))
    plan = edit.plan_rename(cfg, "PC", "Old", "New", clone=clone)
    edit.apply_rename(plan, cfg, manifest_dir=tmp_path / "manifests")
    db = database.load_database("PC", cfg.databases_dir)
    assert db.get("New").extra_attrs == {"exe": "true", "custom": "value"}
    assert (db.get("Old") is not None) == clone


@pytest.mark.parametrize("clone", [False, True])
def test_rename_and_clone_use_safe_media_destinations(isolated_config, tmp_path, clone):
    hs = tmp_path / "hs"
    _write_bytes(hs / "Databases" / "PC" / "PC.xml", b'<menu><game name="Old"/></menu>')
    wheel = _write_bytes(hs / "Media" / "PC" / "Images" / "Wheel" / "Old.png")
    theme = _write_bytes(hs / "Media" / "PC" / "Themes" / "Old" / "Theme.xml")
    cfg = config.Config(hyperspin_dir=str(hs), roms_dir=str(tmp_path / "roms"))
    plan = edit.plan_rename(cfg, "PC", "Old", "New: Name", clone=clone)
    edit.apply_rename(plan, cfg, manifest_dir=tmp_path / "manifests")
    assert (wheel.parent / "New Name.png").exists()
    assert (theme.parent.parent / "New Name" / "Theme.xml").exists()
    assert database.load_database("PC", cfg.databases_dir).get("New: Name")


def test_rom_rename_preserves_windows_case_insensitivity(isolated_config, tmp_path, monkeypatch):
    hs = tmp_path / "hs"
    _write_bytes(hs / "Databases" / "Arcade" / "Arcade.xml", b'<menu><game name="Pacman"/></menu>')
    rom = _write_bytes(tmp_path / "roms" / "Arcade" / "pacman.zip")
    cfg = config.Config(hyperspin_dir=str(hs), roms_dir=str(tmp_path / "roms"))
    monkeypatch.setattr(edit.os.path, "normcase", lambda name: name.casefold())
    plan = edit.plan_rename(cfg, "Arcade", "Pacman", "New")
    assert [change.src for change in plan.file_changes if change.kind == "rom"] == [rom]


@pytest.mark.parametrize("directory", [False, True])
def test_legacy_clone_undo_never_deletes_original(tmp_path, directory):
    cfg = _collision_cabinet(tmp_path)
    path = tmp_path / "original"
    if directory:
        path.mkdir()
        (path / "data").write_bytes(b"original")
    else:
        path.write_bytes(b"original")
    manifest = tmp_path / "rename.json"
    manifest.write_text(json.dumps({
        "system": "PC", "old_name": "Foo: Bar", "new_name": "Foo Bar", "clone": True,
        "moves": [{"src": str(path), "dest": str(path), "kind": "media"}],
    }))
    edit.undo_rename(manifest, cfg)
    assert (path / "data" if directory else path).read_bytes() == b"original"


@pytest.mark.parametrize("clone", [False, True])
@pytest.mark.parametrize("name", ["Mario/2", "Mario: 2", "Mario?", "a\\b"])
def test_rename_refuses_a_name_windows_cannot_use_for_the_rom(isolated_config, tmp_path, name, clone):
    """"Ace/of:Aces?" was reported as done, but left an empty file in a new folder."""
    cfg = build_nes_library(tmp_path)
    with pytest.raises(ValueError, match="file name on Windows"):
        plan_rename(cfg, "nes", "mario", name, clone=clone)


def test_rename_allows_those_characters_when_there_is_no_rom_file(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    (Path(cfg.roms_dir) / "nes" / "mario.nes").unlink()
    plan = plan_rename(cfg, "nes", "mario", "Mario: 2")
    assert plan.op.new_rom_name == "Mario: 2"
    assert {ch.dest.stem for ch in plan.file_changes if ch.kind == "media"} == {"Mario 2"}


# ─── a renamed game keeps its place, its ROM, and everything that names it ────


def _rename_cli(*args):
    return CliRunner().invoke(cli, ["rename", *args], env={"COLUMNS": "400"}, catch_exceptions=False)


def _undo_last_rename():
    return _rename_cli("--undo", str(list_rename_manifests()[0]))


def _files(*folders: Path) -> dict:
    return {p: p.read_bytes() for folder in folders for p in folder.rglob("*")
            if p.is_file() and p.suffix != ".bak"}


@pytest.mark.parametrize("ini", ["PC Games/Space Garden.ini", "PC Games.ini", "PCLauncher.ini"])
@pytest.mark.parametrize("program", ["{roms}/Space Garden/bin/garden.exe", "..\\roms\\PC Games\\Space Garden\\bin\\garden.exe"])
def test_a_renamed_pc_game_still_starts(isolated_config, tmp_path, ini, program):
    from spindoctor.pc_setup import STARTS, PcSetup

    cfg, rl = _build_pc_cfg(tmp_path)
    roms = Path(cfg.roms_dir) / "PC Games"
    exe = _write_bytes(roms / "Space Garden" / "bin" / "garden.exe")
    _write_bytes(cfg.databases_dir / "PC Games" / "PC Games.xml", b'<menu><game name="Space Garden"/></menu>')
    path = _write_bytes(rl / "Modules" / "PCLauncher" / ini, (
        "[Space Garden]\r\nApplication=" + program.format(roms=roms) + "\r\nParameters=-full\r\n").encode())
    before = path.read_bytes()

    result = _rename_cli("-s", "PC Games", "--game", "Space Garden", "--to", "Moon Garden", "--apply")

    assert result.exit_code == 0, result.output
    assert "keeps its name: the game's PCLauncher settings start it from there" in result.output
    assert exe.exists() and not (roms / "Moon Garden").exists()
    setup = PcSetup("PC Games", cfg)
    assert setup.state("Moon Garden") == STARTS
    assert setup._setting("Moon Garden", "Parameters") == "-full"
    # The next scan takes the folder for the renamed game, not for a new one.
    assert setup.in_use({"Space Garden": exe}, ["Moon Garden"]) == {"Space Garden": "Moon Garden"}

    assert _undo_last_rename().exit_code == 0
    assert path.read_bytes() == before


def _order(cfg, system="nes"):
    return [g.name for g in database.load_database(system, cfg.databases_dir).iter_xml_order()]


def test_a_renamed_game_keeps_its_place_in_the_wheel(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    wheel = _order(cfg)
    assert _rename_cli("-s", "nes", "--game", wheel[1], "--to", "aaa", "--apply").exit_code == 0
    assert _order(cfg) == [wheel[0], "aaa", wheel[2]]
    assert _undo_last_rename().exit_code == 0
    assert _order(cfg) == wheel


def _name_everywhere(cfg, rl: Path) -> None:
    """Every file besides the ROM, media and database that names *mario* on nes."""
    wheel = cfg.databases_dir / "nes"
    _write_bytes(wheel / "favorites.txt", b"zelda\r\nmario\r\n")
    _write_bytes(wheel / "nes_Favorites.ini", b"[favorites]\r\nmario\r\n")
    _write_bytes(wheel / "Platformer.xml", b'<menu>\r\n\t<game name="mario" index="true">'
                                          b"<description>mario</description></game>\r\n</menu>\r\n")
    _write_bytes(wheel / "GENRE.xml", b'<menu><game name="mario"/></menu>')   # a genre, not the game
    _write_bytes(rl / "Settings" / "nes" / "Games.ini", b"[zelda]\r\nEmulator=A\r\n[Mario] ; mine\r\nEmulator=B\r\n")
    _write_bytes(rl / "Modules" / "RetroArch" / "nes.ini", b"[mario]\r\nCore=nestopia\r\n")
    _write_bytes(rl / "Modules" / "RetroArch" / "nes" / "mario.ini", b"[mario]\r\nShader=crt\r\n")
    _write_bytes(rl / "Modules" / "RetroArch" / "RetroArch.ini", b"[Settings]\r\nA=1\r\n[mario]\r\nRotate=1\r\n")
    _write_bytes(rl / "Media" / "Fade" / "nes" / "mario" / "Layer 1.png")
    _write_bytes(rl / "Media" / "Bezels" / "nes" / "mario" / "Bezel.png")
    _write_bytes(rl / "Data" / "Statistics" / "nes.ini", (
        "[General]\r\nSystem_Total_Played_Time=60\r\n[TopTen_Time_Played]\r\n1_Name=mario\r\n"
        "1_Description=mario\r\n1_Time_Played=60\r\n[mario]\r\nNumber_of_Times_Played=5\r\n"
        "Total_Time_Played=60\r\n").encode())
    shutil.copy(rl / "Data" / "Statistics" / "nes.ini", rl / "Data" / "Statistics" / "snes.ini")
    _write_bytes(rl / "Data" / "Statistics" / "Global Statistics.ini", (
        "[TopTen_Time_Played]\r\n1_System=nes\r\n1_Name=mario\r\n1_Description=mario\r\n1_Time_Played=60\r\n"
        "2_System=snes\r\n2_Name=mario\r\n2_Description=mario\r\n2_Time_Played=50\r\n").encode())


@pytest.fixture
def named_everywhere(isolated_config, tmp_path, monkeypatch):
    from spindoctor import favorites

    cfg = build_nes_library(tmp_path)
    rl = tmp_path / "rl"
    _name_everywhere(cfg, rl)
    cfg.rocketlauncher_dir = str(rl)
    config.save_config(cfg)
    monkeypatch.setattr(favorites, "FAVORITES_FILE", tmp_path / "home" / "favorites.json")
    store = favorites.FavoriteStore()
    favorites.add(store, "nes", "mario")
    favorites.add(store, "snes", "mario")
    favorites.save_store(store, favorites.FAVORITES_FILE)
    return cfg, rl


def test_a_rename_reaches_everything_that_names_the_game(named_everywhere, tmp_path):
    from spindoctor import favorites
    from spindoctor.playtime import load_all_playtime

    cfg, rl = named_everywhere
    folders = (tmp_path / "hs", rl, tmp_path / "home")
    before = _files(*folders)

    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario (USA) [!]", "--apply")

    assert result.exit_code == 0, result.output
    assert "Rebuild the Favorites" in result.output
    wheel = cfg.databases_dir / "nes"
    new = b"mario (USA) [!]"
    store = favorites.load_store(favorites.FAVORITES_FILE)
    assert [(e.system, e.rom_name) for e in store.entries] == [("nes", new.decode()), ("snes", "mario")]
    assert (wheel / "favorites.txt").read_bytes() == b"zelda\r\n" + new + b"\r\n"
    assert (wheel / "nes_Favorites.ini").read_bytes() == b"[favorites]\r\n" + new + b"\r\n"
    assert b'<game name="mario (USA) [!]" index="true"><description>mario</description>' in (
        wheel / "Platformer.xml").read_bytes()
    assert [(s.game, s.times_played, s.total_seconds) for s in load_all_playtime(cfg)
            if s.system == "nes"] == [(new.decode(), 7, 60)]
    # RocketLauncher leaves the last bracket of such a name out of the header.
    assert b"\r\n[mario (USA) [!]\r\nNumber_of" in (rl / "Data" / "Statistics" / "nes.ini").read_bytes()
    for other in (wheel / "GENRE.xml", rl / "Data" / "Statistics" / "snes.ini"):
        assert other.read_bytes() == before[other]
    assert (rl / "Settings" / "nes" / "Games.ini").read_bytes() == (
        b"[zelda]\r\nEmulator=A\r\n[" + new + b"] ; mine\r\nEmulator=B\r\n")
    modules = rl / "Modules" / "RetroArch"
    assert (modules / "nes.ini").read_bytes() == b"[" + new + b"]\r\nCore=nestopia\r\n"
    assert (modules / "nes" / "mario (USA) [!].ini").read_bytes() == b"[" + new + b"]\r\nShader=crt\r\n"
    # Every wheel reads the module's own INI, so another wheel's mario keeps its section.
    assert (modules / "RetroArch.ini").read_bytes() == before[modules / "RetroArch.ini"] + (
        b"[" + new + b"]\r\nRotate=1\r\n")
    for kind in ("Fade", "Bezels"):
        assert [p.name for p in (rl / "Media" / kind / "nes").iterdir()] == [new.decode()]
    top = (rl / "Data" / "Statistics" / "Global Statistics.ini").read_bytes()
    assert b"1_Name=mario\r\n1_Description=mario (USA) [!]\r\n" in top
    assert b"2_Name=mario\r\n2_Description=mario\r\n" in top

    assert _undo_last_rename().exit_code == 0
    after = _files(*folders)
    assert set(after) == set(before)
    assert [p for p in before if p.name != "nes.xml" and after[p] != before[p]] == []


def test_undoing_a_rename_keeps_what_was_added_since(named_everywhere):
    _cfg, rl = named_everywhere
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply").exit_code == 0
    games = rl / "Settings" / "nes" / "Games.ini"
    module = rl / "Modules" / "RetroArch" / "RetroArch.ini"
    for path in (games, module):
        path.write_bytes(path.read_bytes() + b"[contra]\r\nEmulator=C\r\n")
    assert _undo_last_rename().exit_code == 0
    assert games.read_bytes().endswith(b"[mario] ; mine\r\nEmulator=B\r\n[contra]\r\nEmulator=C\r\n")
    assert module.read_bytes() == b"[Settings]\r\nA=1\r\n[mario]\r\nRotate=1\r\n[contra]\r\nEmulator=C\r\n"


@pytest.mark.parametrize("sections, why", [
    (b"[mario]\r\nRotate=1\r\n[mario2]\r\n; tuned\r\nRotate=2\r\n",
     "its settings for 'mario2' were changed after the rename"),
    (b"[mario2]\r\nRotate=1\r\n",
     "its settings for 'mario' are gone, so the ones for 'mario2' are all that is left"),
])
def test_undoing_a_rename_keeps_settings_tuned_since(named_everywhere, sections, why):
    cfg, rl = named_everywhere
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply").exit_code == 0
    module = _write_bytes(rl / "Modules" / "RetroArch" / "RetroArch.ini", b"[Settings]\r\nA=1\r\n" + sections)
    result = _undo_last_rename()
    assert result.exit_code == 1
    assert f"{module}: left as is: {why}" in result.output
    assert module.read_bytes() == b"[Settings]\r\nA=1\r\n" + sections
    assert "mario" in _order(cfg)


@pytest.mark.parametrize("name, text", [
    ("rl/Settings/nes/Games.ini", b"[mario]\r\nEmulator=A\r\n[Mario2]\r\nEmulator=B\r\n"),
    ("rl/Modules/RetroArch/RetroArch.ini", b"[mario]\r\nRotate=1\r\n[Mario2]\r\nRotate=2\r\n"),
    ("hs/Databases/nes/Platformer.xml", b'<menu><game name="mario"/><game name="Mario2"/></menu>'),
    ("hs/Databases/nes/favorites.txt", b"mario\r\nMario2\r\n"),
])
def test_a_file_that_has_the_new_name_already_is_left(named_everywhere, tmp_path, name, text):
    path = _write_bytes(tmp_path / name, text)
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")
    assert result.exit_code == 0, result.output
    assert f"{path} already names 'mario2'; what it has for 'mario' stays" in result.output
    assert path.read_bytes() == text


def test_a_list_is_read_in_the_encoding_it_declares():
    from spindoctor.rename_refs import edited

    text = '<?xml version="1.0" encoding="windows-1251"?>\r\n<menu><game name="{}"/></menu>'
    old, new = "\u0422\u0430\u043d\u043a", "\u041b\u0443\u043d\u0430"
    assert edited(text.format(old).encode("cp1251"), "list", old, new, "nes") == text.format(new).encode("cp1251")


@pytest.mark.parametrize("name", ["Media/Fade/nes/mario2/Layer 1.png", "Media/Bezels/nes/mario2/Bezel.png",
                                  "Modules/RetroArch/nes/mario2.ini"])
def test_artwork_or_settings_the_new_name_has_already_do_not_stop_a_rename(named_everywhere, name):
    cfg, rl = named_everywhere
    there = _write_bytes(rl / name, b"theirs")
    mine = rl / name.replace("mario2", "mario")
    before = mine.read_bytes()
    args = ("-s", "nes", "--game", "mario", "--to", "mario2")
    for extra in ((), ("--apply",)):
        result = _rename_cli(*args, *extra)
        assert result.exit_code == 0, result.output
        assert "keeps its name: there is a 'mario2" in result.output
    assert (there.read_bytes(), mine.read_bytes()) == (b"theirs", before)
    assert "mario2" in _order(cfg)
    assert _undo_last_rename().exit_code == 0
    assert (there.read_bytes(), mine.read_bytes()) == (b"theirs", before)


def test_an_aborted_rename_says_how_to_put_everything_back(named_everywhere, tmp_path, monkeypatch):
    cfg, rl = named_everywhere
    (cfg.databases_dir / "nes" / "favorites.txt").write_bytes("Pok\xe9\r\nmario\r\n".encode("cp1252"))
    folders = (Path(cfg.roms_dir), tmp_path / "hs", rl, tmp_path / "home")
    before = _files(*folders)

    def locked(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(HyperspinDatabase, "save", locked)
        result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mari\u014d", "--apply")
    assert result.exit_code == 1 and "Aborted:" in result.output
    assert "which can't hold the new name" in result.output
    manifest = list_rename_manifests()[0]
    assert f'spindoctor rename --undo "{manifest}"' in result.output
    assert not (Path(cfg.roms_dir) / "nes" / "mario.nes").exists()

    assert _rename_cli("--undo", str(manifest)).exit_code == 0
    after = _files(*folders)
    assert [p for p in before if p.name != "nes.xml" and after.get(p) != before[p]] == []


def test_a_file_that_was_locked_does_not_stop_the_undo(named_everywhere, monkeypatch):
    cfg, _rl = named_everywhere
    favorites_txt = cfg.databases_dir / "nes" / "favorites.txt"
    write = edit.atomic_write_bytes

    def locked(path, data):
        if path == favorites_txt:
            raise PermissionError(13, "Permission denied")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(edit, "atomic_write_bytes", locked)
        result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")
    assert result.exit_code == 1 and f"{favorites_txt} still has the old name" in result.output
    favorites_txt.unlink()
    result = _undo_last_rename()
    assert result.exit_code == 0, result.output
    assert "mario" in _order(cfg)


def test_an_undo_record_is_small_and_an_older_one_still_works(named_everywhere):
    import base64

    from spindoctor._undo import unpack_bytes

    cfg, _rl = named_everywhere
    wheel = cfg.databases_dir / "nes"
    big = _write_bytes(wheel / "All.xml", b"<menu>" + b"".join(
        b'<game name="game %d"/>\r\n' % i for i in range(20000)) + b'<game name="mario"/></menu>')
    before = {path: path.read_bytes() for path in (big, wheel / "favorites.txt")}
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply").exit_code == 0
    record = list_rename_manifests()[0]
    assert record.stat().st_size < len(before[big]) / 3

    data = json.loads(record.read_text(encoding="utf-8"))
    for entry in data["moves"]:
        if "name_before" in entry:
            entry["name_before"] = base64.b64encode(unpack_bytes(entry["name_before"])).decode("ascii")
    record.write_text(json.dumps(data), encoding="utf-8")
    assert _undo_last_rename().exit_code == 0
    assert {path: path.read_bytes() for path in before} == before


def test_a_list_that_cannot_hold_the_new_name_is_reported_and_the_rest_is_renamed(named_everywhere):
    cfg, _rl = named_everywhere
    old_list = cfg.databases_dir / "nes" / "favorites.txt"
    old_list.write_bytes("Pok\xe9\r\nmario\r\n".encode("cp1252"))
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "\u30de\u30ea\u30aa", "--apply")
    assert result.exit_code == 1
    assert f"{old_list} is saved as" in result.output
    assert old_list.read_bytes() == "Pok\xe9\r\nmario\r\n".encode("cp1252")
    assert "\u30de\u30ea\u30aa" in _order(cfg)


@pytest.mark.parametrize("what", ["RocketLauncher is running", "test --recover"])
def test_statistics_are_not_edited_while_something_else_needs_them(named_everywhere, monkeypatch, what):
    """The game that is open writes them back, and the recovery of a test that
    was cut off would take the renamed game for a lost one."""
    from spindoctor import _testrun, statsclear

    cfg, _rl = named_everywhere
    if what == "test --recover":
        _testrun.set_active(cfg.databases_dir, {})
    else:
        monkeypatch.setattr(statsclear, "rocketlauncher_running", lambda: True)
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")
    assert result.exit_code == 1
    assert what in " ".join(result.output.split())
    assert "mario" in _order(cfg)


def test_statistics_are_not_put_back_while_rocketlauncher_has_them_open(named_everywhere, monkeypatch):
    from spindoctor import statsclear

    _cfg, rl = named_everywhere
    statistics = rl / "Data" / "Statistics" / "nes.ini"
    before = statistics.read_bytes()
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply").exit_code == 0
    renamed = statistics.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(statsclear, "rocketlauncher_running", lambda: True)
        result = _undo_last_rename()
    assert result.exit_code == 1 and "RocketLauncher is running" in result.output
    assert statistics.read_bytes() == renamed
    assert _undo_last_rename().exit_code == 0
    assert statistics.read_bytes() == before


@pytest.mark.parametrize("files, renamed", [
    (["mario/mario.cue", "mario/mario.bin", "mario/track2.bin"], ["mario2/mario2.cue", "mario2/mario2.bin", "mario2/track2.bin"]),
    (["Europe/mario.nes", "Europe/zelda.nes"], ["Europe/mario2.nes", "Europe/zelda.nes"]),
    # What goes by the image's name follows it. A checksum list doesn't hold it back.
    (["mario/mario.ccd", "mario/mario.img", "mario/mario.sub", "mario/mario.md5"],
     ["mario2/mario2.ccd", "mario2/mario2.img", "mario2/mario2.sub", "mario2/mario.md5"]),
    # A game's data files, and what one of them names, keep the names it looks for.
    (["mario/mario.dsk", "mario/mario.dnr"], ["mario2/mario.dsk", "mario2/mario.dnr"]),
    (["mario/mario.conf", "mario/mario.iso", "mario/mario.sav"],
     ["mario2/mario.conf", "mario2/mario.iso", "mario2/mario.sav"]),
])
def test_a_rename_finds_the_rom_below_the_wheels_folder(isolated_config, tmp_path, files, renamed):
    cfg = build_nes_library(tmp_path)
    roms = Path(cfg.roms_dir) / "nes"
    for path in roms.iterdir():
        path.unlink()
    for name in files:
        _write_bytes(roms / name, {
            ".cue": b'FILE "mario.bin" BINARY\r\nFILE "track2.bin" BINARY\r\n', ".md5": b"0f *mario.img\r\n",
            ".conf": b"imgmount d MARIO.ISO -t iso\r\n"}.get(Path(name).suffix, b"rom"))
    before = _files(roms)

    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")

    assert result.exit_code == 0, result.output
    assert sorted(p.relative_to(roms).as_posix() for p in _files(roms)) == sorted(renamed)
    assert ("mario.conf beside it names it" in result.output) is ("mario/mario.conf" in files)
    for cue in roms.rglob("*.cue"):
        assert cue.read_bytes() == b'FILE "mario2.bin" BINARY\r\nFILE "track2.bin" BINARY\r\n'

    assert _undo_last_rename().exit_code == 0
    assert _files(roms) == before


def _rom_settings(rl: Path, system: str, folder: Path, emulator="Emu", types="nes") -> None:
    _write_bytes(rl / "Settings" / system / "Emulators.ini", (
        f"[ROMS]\nDefault_Emulator={emulator}\nRom_Path={folder}\n[{emulator}]\nRom_Extension={types}\n").encode())


def test_only_the_file_rocketlauncher_looks_for_is_renamed_among_data_files(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    config.save_config(cfg)
    roms = Path(cfg.roms_dir) / "nes"
    (roms / "mario.nes").unlink()
    _rom_settings(tmp_path / "rl", "nes", roms, types="txt")
    _write_bytes(roms / "mario" / "mario.txt", b".\r\n0 mario.m2v\r\n")
    for name in ("mario.m2v", "mario.ogg"):
        _write_bytes(roms / "mario" / name)
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply").exit_code == 0
    assert sorted(p.name for p in (roms / "mario2").iterdir()) == ["mario.m2v", "mario.ogg", "mario2.txt"]


def test_saves_in_a_games_own_folder_follow_its_rom(isolated_config, tmp_path):
    """An emulator looks for them under the ROM's name, and would start without them."""
    cfg = build_nes_library(tmp_path)
    roms = Path(cfg.roms_dir) / "nes"
    (roms / "mario.nes").unlink()
    for name in ("mario.nes", "mario.srm", "mario.state1", "mario.txt", "zelda.srm"):
        _write_bytes(roms / "mario" / name, name.encode())
    before = _files(roms)
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in (roms / "mario2").iterdir()) == [
        "mario.txt", "mario2.nes", "mario2.srm", "mario2.state1", "zelda.srm"]
    assert f"These keep their names in {roms / 'mario2'}: mario.txt." in " ".join(result.output.split())
    assert _undo_last_rename().exit_code == 0
    assert _files(roms) == before


@pytest.mark.parametrize("clone", [False, True])
def test_an_older_rename_is_undone_only_after_the_newer_one(named_everywhere, tmp_path, clone):
    """Undone first, its record was used up while favorites and statistics kept the newer name."""
    cfg, rl = named_everywhere
    folders = (cfg.hyperspin_dir, cfg.roms_dir, rl, tmp_path / "home" / "favorites.json")
    files = lambda: {p: p.read_bytes() for f in map(Path, folders) for p in ([f] if f.is_file() else f.rglob("*"))
                     if p.is_file() and ".bak" not in p.name}
    before = files()
    records = []
    for command, old, new in (("clone" if clone else "rename", "mario", "mario2"), ("rename", "mario2", "mario3")):
        assert CliRunner().invoke(cli, [command, "-s", "nes", "--game", old, "--to", new, "--apply"]).exit_code == 0
        records += sorted(set(edit.RENAME_DIR.glob("*.json")) - set(records))
    between = files()

    result = CliRunner().invoke(cli, ["rename", "--undo", str(records[0])], env={"COLUMNS": "400"})
    assert result.exit_code == 1 and "'mario2' was renamed to 'mario3' since" in result.output
    assert files() == between
    for record in reversed(records):
        result = CliRunner().invoke(cli, ["rename", "--undo", str(record)])
        assert result.exit_code == 0, result.output
    after = files()
    assert {p for p in set(before) | set(after) if before.get(p) != after.get(p)} <= {
        cfg.databases_dir / "nes" / "nes.xml"}


def test_an_undo_that_cannot_move_the_files_leaves_the_names_too(named_everywhere):
    cfg, rl = named_everywhere
    games = rl / "Settings" / "nes" / "Games.ini"
    before = games.read_bytes()
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply").exit_code == 0
    rom = Path(cfg.roms_dir) / "nes" / "mario2.nes"
    rom.rename(rom.with_suffix(".away"))
    renamed = games.read_bytes()
    assert _undo_last_rename().exit_code == 1 and games.read_bytes() == renamed
    rom.with_suffix(".away").rename(rom)
    assert _undo_last_rename().exit_code == 0 and games.read_bytes() == before


@pytest.mark.parametrize("data", [b'{"entries": null}', b"\xef\xbb\xbf" + (
    b'{"entries": [{"system": "nes", "rom_name": "mario"}]}')])
def test_a_rename_reads_the_favorites_the_app_reads(named_everywhere, data):
    from spindoctor import favorites

    favorites.FAVORITES_FILE.write_bytes(data)
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")
    assert result.exit_code == 0, result.output
    assert favorites.FAVORITES_FILE.read_bytes().startswith(data[:3])
    assert (b"mario2" in favorites.FAVORITES_FILE.read_bytes()) is (b"mario" in data)


def test_a_rename_names_the_other_wheels_with_the_same_rom(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    config.save_config(cfg)
    roms = Path(cfg.roms_dir) / "nes"
    for system, game in (("nes", "mario"), ("Classics", "Mario"), ("Racing", "karts")):
        _rom_settings(tmp_path / "rl", system, roms)
        if system != "nes":
            _write_bytes(cfg.databases_dir / system / f"{system}.xml", f'<menu><game name="{game}"/></menu>'.encode())
    warning = "'mario' is also on Classics, with the same ROM. It won't start from there until you rename it there too."
    for extra in ((), ("--apply",)):
        result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", *extra)
        assert result.exit_code == 0, result.output
        assert warning in result.output
    # Doing that finds the ROM renamed already.
    result = _rename_cli("-s", "Classics", "--game", "Mario", "--to", "mario2", "--apply")
    assert result.exit_code == 0, result.output
    assert (roms / "mario2.nes").exists() and _order(cfg, "Classics") == ["mario2"]


def test_a_rom_in_another_wheels_folder_is_not_renamed(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    config.save_config(cfg)
    shared = tmp_path / "shared"
    (Path(cfg.roms_dir) / "nes" / "mario.nes").unlink()
    rom = _write_bytes(shared / "mario.nes")
    for system in ("nes", "Classics"):
        _rom_settings(tmp_path / "rl", system, shared)
    _write_bytes(cfg.databases_dir / "Classics" / "Classics.xml", b"<menu/>")
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2", "--apply")
    assert result.exit_code == 1
    assert f"The ROM was not renamed: {rom} is in a folder that Classics also uses" in result.output
    assert rom.exists()


def test_a_rename_says_when_it_did_not_rename_the_rom(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    (Path(cfg.roms_dir) / "nes" / "mario.nes").unlink()
    args = ("-s", "nes", "--game", "mario", "--to", "mario2")
    for extra, code in [((), 0), (("--apply",), 1)]:
        result = _rename_cli(*args, *extra)
        assert result.exit_code == code
        assert "The ROM was not renamed: no file named 'mario' was found for nes" in result.output
        assert "rename complete" not in result.output
    assert "mario2" in _order(cfg)


def test_renaming_a_mame_game_warns_that_it_goes_by_its_zip_name(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    shutil.copytree(cfg.databases_dir / "nes", cfg.databases_dir / "MAME")
    (cfg.databases_dir / "MAME" / "nes.xml").rename(cfg.databases_dir / "MAME" / "MAME.xml")
    result = _rename_cli("-s", "MAME", "--game", "mario", "--to", "mario2")
    assert "MAME knows a game by the name of its zip file" in result.output
    assert "MAME knows" not in _rename_cli("-s", "nes", "--game", "mario", "--to", "mario2").output


def test_capitals_do_not_make_another_name(isolated_config, tmp_path):
    cfg = build_nes_library(tmp_path)
    result = _rename_cli("-s", "nes", "--game", "mario", "--to", "ZELDA", "--apply")
    assert result.exit_code == 1
    assert "nes already has a game called 'zelda' (capitals don't count)" in result.output

    # Only the capitals of a game's own name can change, with its files.
    assert _rename_cli("-s", "nes", "--game", "mario", "--to", "Mario", "--apply").exit_code == 0
    assert "Mario.nes" in [p.name for p in (Path(cfg.roms_dir) / "nes").iterdir()]
    assert "Mario" in _order(cfg)
    assert _undo_last_rename().exit_code == 0
    assert "mario.nes" in [p.name for p in (Path(cfg.roms_dir) / "nes").iterdir()]


@pytest.mark.parametrize("command", [
    ["game", "save-order", "--order-file", "{order}"], ["game", "sort"], ["game", "move", "zelda", "1"],
    ["game", "remove", "mario"], ["rename", "--game", "mario", "--to", "mario2"]])
def test_a_wheel_that_lists_a_name_twice_gets_a_clear_message(isolated_config, tmp_path, command):
    cfg = build_nes_library(tmp_path)
    wheel = cfg.databases_dir / "nes" / "nes.xml"
    wheel.write_text('<menu><game name="zelda"/><game name="mario"/><game name="mario"/></menu>', encoding="utf-8")
    before = wheel.read_bytes()
    order = tmp_path / "order.txt"
    order.write_text("mario\nzelda\n", encoding="utf-8")
    args = [arg.format(order=order) for arg in command]
    result = CliRunner().invoke(cli, [*args, "--system", "nes", "--apply"], env={"COLUMNS": "400"})
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "Duplicate game name 'mario'" in result.output and "Delete the extra <game> entry" in result.output
    assert wheel.read_bytes() == before
    assert (Path(cfg.roms_dir) / "nes" / "mario.nes").exists()


@pytest.mark.parametrize("skip, code", [("", 1), ("Skipchecks=Rom Only", 0)])
def test_a_pc_game_rocketlauncher_finds_by_name_is_not_renamed_away(isolated_config, tmp_path, skip, code):
    cfg, rl = _build_pc_cfg(tmp_path)
    shortcut = _write_bytes(Path(cfg.roms_dir) / "PC Games" / "Hades.lnk")
    _write_bytes(cfg.databases_dir / "PC Games" / "PC Games.xml", b'<menu><game name="Hades"/></menu>')
    ini = _write_bytes(rl / "Modules" / "PCLauncher" / "PC Games" / "Hades.ini", f"[Hades]\nApplication={shortcut}\n".encode())
    settings = rl / "Settings" / "PC Games"
    _write_bytes(settings / "Emulators.ini", f"[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path={shortcut.parent}\n"
                                            "[PCLauncher]\nRom_Extension=lnk\n".encode())
    _write_bytes(settings / "RocketLauncher.ini", f"[Settings]\n{skip}\n".encode())
    result = _rename_cli("-s", "PC Games", "--game", "Hades", "--to", "Hades II", "--apply")
    assert result.exit_code == code, result.output
    assert ("Set Skipchecks to Rom Only" in result.output) is bool(code)
    assert shortcut.exists() and ini.exists() is bool(code)
    assert _order(cfg, "PC Games") == ["Hades" if code else "Hades II"]


def test_a_launcher_ini_without_a_program_is_renamed_once(isolated_config, tmp_path):
    cfg, rl = _build_pc_cfg(tmp_path)
    _write_bytes(cfg.databases_dir / "PC Games" / "PC Games.xml", b'<menu><game name="Hades"/></menu>')
    inis = rl / "Modules" / "PCLauncher" / "PC Games"
    _write_bytes(inis / "Hades.ini", b"[Hades]\nFadeTitle=Hades\n")
    _write_bytes(rl / "Settings" / "PC Games" / "Emulators.ini", (
        f"[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path={inis}\n[PCLauncher]\nRom_Extension=ini\n").encode())
    result = _rename_cli("-s", "PC Games", "--game", "Hades", "--to", "Hades II", "--apply")
    assert result.exit_code == 0, result.output
    assert (inis / "Hades II.ini").read_bytes() == b"[Hades II]\nFadeTitle=Hades\n"
    assert not (inis / "Hades.ini").exists()


# ─── batch-edit over every system, and without a change ──────────────────────

def _two_systems(tmp_path):
    """nes with three games, snes with one, and a merged wheel."""
    cfg = build_nes_library(tmp_path)
    for name in ("snes", "My Mix"):
        folder = cfg.databases_dir / name
        folder.mkdir()
        db = HyperspinDatabase(name, folder / f"{name}.xml")
        db.upsert_game(GameEntry(name="contra3", description="Contra III", genre="Action", rating=""))
        db.save()
    (cfg.databases_dir / "My Mix" / ".spindoctor-synthetic").touch()
    return cfg


def _rating(cfg, system, game):
    return {g.name: g for g in find_matching_games(cfg, build_filter(system, []))}[game].rating


def test_batch_edit_all_edits_every_system_but_the_merged_wheels(isolated_config, tmp_path):
    cfg = _two_systems(tmp_path)
    report = tmp_path / "report.csv"
    command = ["batch-edit", "--all", "--filter", "genre=Action", "--set", "rating=4", "--report", str(report)]

    preview = CliRunner().invoke(cli, command)
    assert preview.exit_code == 0, preview.output
    assert "3 game(s) in 2 system(s) would be edited" in preview.output
    assert _rating(cfg, "nes", "contra") == ""
    assert report.read_text(encoding="utf-8").splitlines() == [
        "system,game,field,before,after", "nes,contra,rating,,4", "nes,zelda,rating,5,4", "snes,contra3,rating,,4"]

    applied = CliRunner().invoke(cli, [*command, "--apply"])
    assert applied.exit_code == 0, applied.output
    assert [_rating(cfg, *game) for game in (("nes", "contra"), ("snes", "contra3"), ("My Mix", "contra3"))
            ] == ["4", "4", ""]
    for manifest in list_edit_manifests():      # one for each system
        undo_batch_edit(manifest, cfg)
    assert [_rating(cfg, *game) for game in (("nes", "contra"), ("nes", "zelda"), ("snes", "contra3"))
            ] == ["", "5", ""]


def test_batch_edit_all_goes_on_after_a_system_it_cant_write(isolated_config, tmp_path):
    cfg = _two_systems(tmp_path)
    xml = cfg.databases_dir / "nes" / "nes.xml"
    xml.write_text(xml.read_text(encoding="utf-8").replace("</menu>", '<game name="contra"/></menu>'),
                   encoding="utf-8")

    result = CliRunner().invoke(cli, ["batch-edit", "--all", "--filter", "missing=rating", "--set", "rating=4",
                                      "--apply"])

    assert result.exit_code == 1
    assert "nes was not changed" in result.output and _rating(cfg, "snes", "contra3") == "4"


@pytest.mark.parametrize("extra", [["--game", "mario"], ["--system", "nes"]])
def test_batch_edit_all_is_not_for_one_game_or_system(isolated_config, tmp_path, extra):
    _two_systems(tmp_path)
    result = CliRunner().invoke(cli, ["batch-edit", "--all", *extra, "--set", "rating=4"])
    assert result.exit_code == 2 and "--all covers every system" in result.output


def test_batch_edit_without_a_change_lists_the_games(isolated_config, tmp_path):
    """The app's Report alone was refused."""
    cfg = build_nes_library(tmp_path)
    report = tmp_path / "games.csv"
    before = (cfg.databases_dir / "nes" / "nes.xml").read_bytes()

    result = CliRunner().invoke(cli, ["batch-edit", "--system", "nes", "--filter", "genre=Action",
                                      "--report", str(report), "--apply"])

    assert result.exit_code == 0, result.output
    assert "zelda" in result.output and "contra" in result.output and "mario" not in result.output
    assert (cfg.databases_dir / "nes" / "nes.xml").read_bytes() == before
    rows, problems = edit_mod.read_edit_csv(report)     # what --from-csv takes
    assert not problems and {game: values.get("rating") for _line, game, values in rows} == {
        "zelda": "5", "contra": None}
    assert CliRunner().invoke(cli, ["batch-edit", "--system", "nes"]).exit_code == 1
