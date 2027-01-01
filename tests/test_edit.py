"""Batch metadata editor + atomic game rename / clone."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

from spindoctor import config
from spindoctor import database
from spindoctor import edit

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from tests.helpers import build_nes_library

import spindoctor.edit as edit_mod
from spindoctor.cli import cli
from spindoctor.config import Config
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
