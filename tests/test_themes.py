"""Tests for spindoctor.themes — the HyperSpin frontend art scanner.

Builds a fake `<HyperSpin>/Media/...` tree under tmp_path and verifies
the scanner finds every overlay file in the right scope/bucket without
walking off into per-game theme zips or random images.
"""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

from spindoctor import config

import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import themes
from spindoctor.cli import cli
from spindoctor.config import Config


def _make_cabinet(tmp_path: Path) -> Config:
    """Spin up a minimal HyperSpin layout and return a matching Config."""
    hs = tmp_path / "hyperspin"
    media = hs / "Media"
    # Frontend universal art.
    fe_imgs = media / "Frontend" / "Images"
    fe_imgs.mkdir(parents=True)
    (fe_imgs / "specialA1_xbox.png").write_bytes(b"x")
    (fe_imgs / "ignoreme.txt").write_text("not an image")

    # Per-system Special A.
    nes_special_a = media / "Nintendo Entertainment System" / "Images" / "Special A"
    nes_special_a.mkdir(parents=True)
    (nes_special_a / "select_button.png").write_bytes(b"sel")
    # Nested sub-folder — should be picked up by rglob.
    (nes_special_a / "alt").mkdir()
    (nes_special_a / "alt" / "alt_select.jpg").write_bytes(b"alt")

    # Per-system Special B.
    snes_special_b = media / "Super Nintendo Entertainment System" / "Images" / "Special B"
    snes_special_b.mkdir(parents=True)
    (snes_special_b / "start_button.png").write_bytes(b"st")

    # Per-game theme — we should NOT walk into Themes/ here; that's
    # per-game art, not frontend overlays.
    game_themes = media / "Nintendo Entertainment System" / "Themes"
    game_themes.mkdir(parents=True)
    (game_themes / "Mario.zip").write_bytes(b"PK\x03\x04")  # zip magic

    return Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(hs),
        emulators_dir=str(tmp_path / "emulators"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )


# ─── scan_frontend_art ────────────────────────────────────────────────────────

def test_scan_finds_frontend_and_special_buckets(tmp_path):
    cfg = _make_cabinet(tmp_path)
    assets = themes.scan_frontend_art(cfg)
    names = {a.path.name for a in assets}
    # Frontend universal + per-system Special A + nested + Special B.
    assert "specialA1_xbox.png" in names
    assert "select_button.png" in names
    assert "alt_select.jpg" in names
    assert "start_button.png" in names
    # Per-game theme zip must not leak in — that's not a frontend
    # overlay even though it lives under Media/.
    assert "Mario.zip" not in names
    # The .txt sentinel must not leak in either.
    assert "ignoreme.txt" not in names


def test_all_art_isnt_read_to_check_no_names(tmp_path, monkeypatch):
    cfg = _make_cabinet(tmp_path)
    assert themes.scopes_without_art(cfg, ["frontend", "Nintndo"]) == ["Nintndo"]
    monkeypatch.setattr(themes, "scan_frontend_art", lambda *_a: pytest.fail("read every picture's folder"))
    assert themes.scopes_without_art(cfg, []) == []


def test_scan_returns_empty_when_hyperspin_dir_unset(tmp_path):
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir="",
        emulators_dir=str(tmp_path / "emulators"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    # Empty hyperspin_dir is the "freshly installed, not configured
    # yet" state; we degrade silently rather than raising.
    assert themes.scan_frontend_art(cfg) == []


def test_scan_returns_empty_when_media_missing(tmp_path):
    hs = tmp_path / "hyperspin"
    hs.mkdir()
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(hs),
        emulators_dir=str(tmp_path / "emulators"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    # hyperspin_dir set but no Media/ folder yet — same story, no
    # crash, just nothing to report.
    assert themes.scan_frontend_art(cfg) == []


def test_scan_records_scope_and_bucket(tmp_path):
    cfg = _make_cabinet(tmp_path)
    assets = themes.scan_frontend_art(cfg)
    by_name = {a.path.name: a for a in assets}
    # Universal Frontend art lives in scope "Frontend".
    assert by_name["specialA1_xbox.png"].scope == "Frontend"
    assert by_name["specialA1_xbox.png"].bucket == "Frontend / Images"
    # Per-system art carries the system folder name as scope and the
    # Special A/B subfolder as bucket — that's how the GUI groups.
    assert by_name["select_button.png"].scope == "Nintendo Entertainment System"
    assert by_name["select_button.png"].bucket == "Special A"
    assert by_name["start_button.png"].bucket == "Special B"


# ─── filter_assets ────────────────────────────────────────────────────────────

def test_filter_by_system(tmp_path):
    cfg = _make_cabinet(tmp_path)
    assets = themes.scan_frontend_art(cfg)
    nes_only = themes.filter_assets(
        assets, system="Nintendo Entertainment System",
    )
    scopes = {a.scope for a in nes_only}
    assert scopes == {"Nintendo Entertainment System"}


def test_filter_by_keyword_is_case_insensitive(tmp_path):
    cfg = _make_cabinet(tmp_path)
    assets = themes.scan_frontend_art(cfg)
    # Filename has uppercase A in "specialA1" — make sure lowercase
    # search still hits it. This is the "Type 'xbox' to find Xbox
    # glyphs" UX from the GUI.
    hits = themes.filter_assets(assets, keyword="XBOX")
    names = {a.path.name for a in hits}
    assert "specialA1_xbox.png" in names


def test_filter_with_empty_keyword_returns_all(tmp_path):
    cfg = _make_cabinet(tmp_path)
    assets = themes.scan_frontend_art(cfg)
    # Empty / None keyword should not filter anything out — covers the
    # case where the GUI filter box is empty.
    assert len(themes.filter_assets(assets, keyword=None)) == len(assets)


# ─── known glyph keywords ─────────────────────────────────────────────────────

def test_known_glyph_keywords_cover_common_console_families():
    """Light sanity check on the keyword list — if someone deletes the
    common controller families by accident the GUI filter dropdown
    (future) would lose its predictability."""
    kw = {k.lower() for k in themes.KNOWN_GLYPH_KEYWORDS}
    for required in ("xbox", "playstation", "arcade", "controller"):
        assert required in kw, f"{required} missing from KNOWN_GLYPH_KEYWORDS"


# ─── has_swf_themes ───────────────────────────────────────────────────────────

def test_has_swf_themes_detects_default_zip(tmp_path):
    hs = tmp_path / "hyperspin"
    main_themes = hs / "Media" / "Main Menu" / "Themes"
    main_themes.mkdir(parents=True)
    (main_themes / "default.zip").write_bytes(b"PK")
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(hs),
        emulators_dir=str(tmp_path / "emulators"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    # Cabinet owners with stock HyperSpin themes have default.zip —
    # we want the warning to fire so they know SpinDoctor can't edit
    # those.
    assert themes.has_swf_themes(cfg) is True


def test_has_swf_themes_false_when_no_main_menu_folder(tmp_path):
    cfg = _make_cabinet(tmp_path)
    # The fake cabinet has no Main Menu/Themes directory at all, so
    # the heuristic must say "no SWF concern".
    assert themes.has_swf_themes(cfg) is False


# ─── plan_apply ───────────────────────────────────────────────────────────────

def _make_replacement_pack(tmp_path: Path) -> Path:
    """Build a flat replacement pack with the same filenames as the
    cabinet's overlay art so plan_apply has matches to find."""
    pack = tmp_path / "ps_pack"
    pack.mkdir()
    (pack / "select_button.png").write_bytes(b"new-sel")
    (pack / "specialA1_xbox.png").write_bytes(b"new-fe")
    # Decoy file with no matching target — should be silently dropped.
    (pack / "no_such_glyph.png").write_bytes(b"no-match")
    return pack


def test_plan_apply_matches_filenames_across_all_scopes(tmp_path):
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    plans = themes.plan_apply(cfg, pack)
    targets = {p.target.name for p in plans}
    # Both the Frontend and per-system Special A names from the
    # cabinet should be matched by the pack.
    assert "select_button.png" in targets
    assert "specialA1_xbox.png" in targets
    # The decoy must not appear — there was no matching cabinet file.
    assert "no_such_glyph.png" not in targets


def test_plan_apply_target_filter_frontend_only(tmp_path):
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    plans = themes.plan_apply(cfg, pack, target="frontend")
    scopes = {p.target_scope for p in plans}
    # With target="frontend" only the universal Frontend bucket is
    # eligible, so per-system matches must be excluded.
    assert scopes == {"Frontend"}


def test_plan_apply_target_filter_specific_system(tmp_path):
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    plans = themes.plan_apply(
        cfg, pack, target="Nintendo Entertainment System",
    )
    scopes = {p.target_scope for p in plans}
    assert scopes == {"Nintendo Entertainment System"}


def test_plan_apply_empty_source_returns_no_plans(tmp_path):
    cfg = _make_cabinet(tmp_path)
    empty = tmp_path / "empty_pack"
    empty.mkdir()
    # Nothing in the source means nothing to swap — and no traceback.
    assert themes.plan_apply(cfg, empty) == []


# ─── apply_plan + undo_plan + list_manifests ─────────────────────────────────

def test_apply_plan_writes_backups_and_manifest(tmp_path, monkeypatch):
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    # Redirect ~/.spindoctor/themes/ so each test gets a clean dir.
    manifest_dir = tmp_path / "spindoctor_state" / "themes"
    plans = themes.plan_apply(cfg, pack)

    result = themes.apply_plan(plans, manifest_dir=manifest_dir)
    assert result.swapped == len(plans)
    assert result.manifest_path is not None
    assert result.manifest_path.exists()
    # Each target now has the source's contents.
    for p in plans:
        assert p.target.read_bytes() in (b"new-sel", b"new-fe")


def test_undo_plan_restores_originals(tmp_path):
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    manifest_dir = tmp_path / "spindoctor_state" / "themes"

    # Snapshot pre-apply contents so we can verify the restore.
    plans = themes.plan_apply(cfg, pack)
    pre = {p.target: p.target.read_bytes() for p in plans}

    result = themes.apply_plan(plans, manifest_dir=manifest_dir)
    # Apply happened — files are now the new bytes.
    for p in plans:
        assert p.target.read_bytes() != pre[p.target]

    undo_result = themes.undo_plan(result.manifest_path)
    assert undo_result["restored"] == result.swapped
    assert undo_result["errors"] == []
    # Each target is back to its original bytes.
    for p in plans:
        assert p.target.read_bytes() == pre[p.target]


def test_apply_plan_no_swaps_leaves_no_manifest(tmp_path):
    # When nothing was actually applied (empty plan), we must not
    # litter ~/.spindoctor/themes/ with a stale empty run folder.
    manifest_dir = tmp_path / "spindoctor_state" / "themes"
    result = themes.apply_plan([], manifest_dir=manifest_dir)
    assert result.swapped == 0
    assert result.manifest_path is None
    if manifest_dir.exists():
        # No run-folders left behind.
        assert not any(manifest_dir.iterdir())


def test_list_manifests_sorts_newest_first(tmp_path, monkeypatch):
    import os
    from datetime import datetime, timedelta
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    manifest_dir = tmp_path / "spindoctor_state" / "themes"

    plans = themes.plan_apply(cfg, pack)

    # Inject two distinct timestamps two seconds apart so the manifest
    # folders sort deterministically. Replaces the previous time.sleep(1.1)
    # which added ~1.1 s of unconditional wall-time to every test run.
    fake_now = [datetime(2025, 1, 1, 12, 0, 0)]

    class _FakeDateTime:
        @classmethod
        def now(cls):
            value = fake_now[0]
            fake_now[0] = value + timedelta(seconds=2)
            return value

    monkeypatch.setattr(themes, "datetime", _FakeDateTime)

    first = themes.apply_plan(plans, manifest_dir=manifest_dir)
    second = themes.apply_plan(plans, manifest_dir=manifest_dir)

    # Undoing a part of the first run writes to its manifest.
    os.utime(second.manifest_path, (1_700_000_000, 1_700_000_000))

    listed = themes.list_manifests(manifest_dir)
    assert listed[0] == second.manifest_path
    assert listed[1] == first.manifest_path

    latest = themes.find_latest_manifest(manifest_dir)
    assert latest == second.manifest_path


# ─── theme-apply CLI smoke ────────────────────────────────────────────────────

def test_theme_apply_cli_dry_run_lists_plan(tmp_path, monkeypatch):
    """End-to-end smoke: the Click command's dry-run should print the
    swap table without touching disk and without writing a manifest."""
    from click.testing import CliRunner
    import spindoctor.config as config_mod
    from spindoctor.cli import cli

    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)

    # `_check_config` requires roms_dir to exist on disk; the helper
    # synthesizes a path but doesn't create the folder.
    Path(cfg.roms_dir).mkdir(parents=True, exist_ok=True)

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(
        config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json",
    )
    config_mod.reset_override_cache()
    config_mod.save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli, ["theme-apply", str(pack)], catch_exceptions=False,
    )
    config_mod.reset_override_cache()

    # Dry-run exits 0 and prints the planned table.
    assert result.exit_code == 0, result.output
    assert "Dry-run" in result.output or "swap(s)" in result.output
    # No manifest written on dry-run.
    themes_dir = home / ".spindoctor" / "themes"
    if themes_dir.exists():
        assert not any(themes_dir.iterdir())


def test_theme_pack_roundtrip_respects_scope(config_home, tmp_path):
    hs = tmp_path / "hs"
    paths = {}
    for system in ("MAME", "NES"):
        paths[system] = _write_bytes(hs / "Media" / system / "Images" / "Special A" / "same.png",
                              system.encode())
    cfg = config.Config(hyperspin_dir=str(hs))
    pack = tmp_path / "pack"
    themes.create_pack(cfg, pack)
    for path in paths.values():
        path.write_bytes(b"changed")
    plans = themes.plan_apply(cfg, pack)
    themes.apply_plan(plans, manifest_dir=tmp_path / "undo")
    for system, path in paths.items():
        assert path.read_bytes() == system.encode()


def test_community_images_special_a_pack_matches_by_filename(tmp_path):
    cfg = config.Config(hyperspin_dir=str(tmp_path / "hs"))
    target = _write_bytes(cfg.media_dir / "MAME" / "Images" / "Special A" / "buttons.png")
    source = _write_bytes(tmp_path / "pack" / "Images" / "Special A" / "buttons.png", b"new art")
    plans = themes.plan_apply(cfg, tmp_path / "pack")
    assert len(plans) == 1
    assert plans[0].source == source and plans[0].target == target


def test_a_run_killed_halfway_can_be_undone(tmp_path, monkeypatch):
    """The undo record was only written at the end: a run that was killed had
    swapped files that nothing could put back."""
    cfg = _make_cabinet(tmp_path)
    plans = themes.plan_apply(cfg, _make_replacement_pack(tmp_path))
    pre = {p.target: p.target.read_bytes() for p in plans}
    assert len(plans) == 2
    real, copies = themes.shutil.copy2, []

    def killed(src, dst, **kwargs):
        copies.append(src)
        if len(copies) == 4:    # the second swap, once its backup is made
            raise SystemExit("killed")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(themes.shutil, "copy2", killed)
    with pytest.raises(SystemExit):
        themes.apply_plan(plans, manifest_dir=tmp_path / "state")
    monkeypatch.setattr(themes.shutil, "copy2", real)
    assert plans[0].target.read_bytes() != pre[plans[0].target]
    (manifest,) = themes.list_manifests(tmp_path / "state")
    assert themes.undo_plan(manifest)["errors"] == []
    assert {p.target: p.target.read_bytes() for p in plans} == pre


def test_a_swap_that_fails_partway_keeps_the_file_it_was_replacing(tmp_path, monkeypatch):
    """A swap that failed while writing left a cut-off picture in place, and
    when no other swap worked its backup was deleted too."""
    cfg = _make_cabinet(tmp_path)
    pack = _make_replacement_pack(tmp_path)
    plans = themes.plan_apply(cfg, pack)
    pre = {p.target: p.target.read_bytes() for p in plans}
    real = themes.shutil.copy2

    def full(src, dst, **kwargs):
        if Path(src).parent == pack:
            Path(dst).write_bytes(Path(src).read_bytes()[:1])
            raise OSError(28, "No space left on device")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(themes.shutil, "copy2", full)
    result = themes.apply_plan(plans, manifest_dir=tmp_path / "state")
    assert result.swapped == 0 and len(result.skipped) == 2 and result.manifest_path is None
    assert {p.target: p.target.read_bytes() for p in plans} == pre
    assert not [p for plan in plans for p in plan.target.parent.glob("*.tmp")]


def _swapped(tmp_path, *, old_record=False):
    """A cabinet with one run of a pack: ``(plans, originals, manifest)``.
    An *old_record* doesn't say what the run put in."""
    cfg = _make_cabinet(tmp_path)
    plans = themes.plan_apply(cfg, _make_replacement_pack(tmp_path))
    originals = {p.target: p.target.read_bytes() for p in plans}
    manifest = themes.apply_plan(plans).manifest_path
    if old_record:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for swap in data["swaps"]:
            del swap["installed"]
        manifest.write_text(json.dumps(data), encoding="utf-8")
    return plans, originals, manifest


@pytest.mark.parametrize("old_record", [False, True])
def test_undo_keeps_a_picture_changed_since_and_runs_once(config_home, tmp_path, monkeypatch, old_record):
    monkeypatch.setattr(themes, "THEMES_DIR", tmp_path / "themes")
    plans, originals, manifest = _swapped(tmp_path, old_record=old_record)
    mine, other = (p.target for p in plans)
    mine.write_bytes(b"my own")

    result = CliRunner().invoke(cli, ["theme-apply", "--undo", "latest"])

    assert result.exit_code == 0, result.output
    assert other.read_bytes() == originals[other]
    [kept] = [p for p in (manifest.parent / "manifest.kept").rglob("*") if p.is_file()]
    if old_record:      # it can't tell whose picture that was: undone, and nothing is lost
        assert (mine.read_bytes(), kept.read_bytes()) == (originals[mine], b"my own")
        assert "older SpinDoctor" in result.output
    else:
        assert (mine.read_bytes(), kept.read_bytes()) == (b"my own", originals[mine])
        assert mine.name in result.output

    other.write_bytes(b"also mine")
    again = CliRunner().invoke(cli, ["theme-apply", "--undo", str(manifest)])
    assert again.exit_code == 0 and ("already undone" if old_record else "left alone") in again.output
    assert other.read_bytes() == b"also mine"
    assert [p for p in (manifest.parent / "manifest.kept").rglob("*") if p.is_file()] == [kept]
    assert themes.find_latest_manifest() is None
    if not old_record:      # the run's own picture back in place: undo can finish
        mine.write_bytes(plans[0].source.read_bytes())
        assert themes.find_latest_manifest() == manifest
        themes.undo_plan(manifest)
        assert mine.read_bytes() == originals[mine] and themes.is_undone(manifest)


@pytest.mark.parametrize("old_record", [False, True])
@pytest.mark.parametrize("older_first", [False, True])
def test_latest_is_the_newest_run_that_isnt_undone(config_home, tmp_path, monkeypatch, older_first, old_record):
    monkeypatch.setattr(themes, "THEMES_DIR", tmp_path / "themes")
    plans, originals, first = _swapped(tmp_path, old_record=old_record)
    for p in plans:
        p.source.write_bytes(b"second pack")
    second = themes.apply_plan(plans).manifest_path
    if older_first:     # its pictures aren't there to take out yet, and nothing may use up its record
        result = CliRunner().invoke(cli, ["theme-apply", "--undo", str(first)])
        assert f"Undo {second.parent.name} first" in " ".join(result.output.split())
        assert all(p.target.read_bytes() == b"second pack" for p in plans)
    for manifest in (second, first):
        assert themes.find_latest_manifest() == manifest
        result = CliRunner().invoke(cli, ["theme-apply", "--undo", "latest"])
        assert result.exit_code == 0, result.output
    assert {p.target: p.target.read_bytes() for p in plans} == originals


@pytest.mark.parametrize("linked", ["folder", "picture"])
def test_undo_through_a_link_brings_the_original_back(config_home, tmp_path, monkeypatch, linked):
    """Two system folders that are one: the second swap's backup is the first one's picture."""
    monkeypatch.setattr(themes, "THEMES_DIR", tmp_path / "themes")
    cfg = _make_cabinet(tmp_path)
    nes = cfg.media_dir / "Nintendo Entertainment System"
    picture = nes / "Images" / "Special A" / "select_button.png"
    try:
        if linked == "folder":
            (cfg.media_dir / "Famicom").symlink_to(nes, target_is_directory=True)
        else:
            shutil.move(str(picture), str(tmp_path / "shared.png"))
            picture.symlink_to(tmp_path / "shared.png")
    except OSError:
        pytest.skip("links need more rights here")
    pack = tmp_path / "pack"
    _write_bytes(pack / "select_button.png", b"new")
    manifest = themes.apply_plan(themes.plan_apply(cfg, pack)).manifest_path
    assert picture.read_bytes() == b"new"

    result = themes.undo_plan(manifest)

    assert picture.read_bytes() == b"sel" and result == {"restored": 2 if linked == "folder" else 1, "errors": []}


def test_one_system_taken_back_stays_out_of_a_later_undo(config_home, tmp_path, monkeypatch):
    monkeypatch.setattr(themes, "THEMES_DIR", tmp_path / "themes")
    plans, originals, manifest = _swapped(tmp_path)
    nes = next(p.target for p in plans if p.target_scope != "Frontend")
    args = ["theme-apply", "--undo", str(manifest)]

    wrong = CliRunner().invoke(cli, [*args, "--revert-system", "Nintndo"])
    assert wrong.exit_code == 1 and "Nintendo Entertainment System" in " ".join(wrong.output.split())
    assert CliRunner().invoke(cli, [*args, "--revert-system", "Nintendo Entertainment System"]).exit_code == 0
    nes.write_bytes(b"mine")

    assert CliRunner().invoke(cli, args).exit_code == 0
    assert nes.read_bytes() == b"mine"
    assert all(p.target.read_bytes() == originals[p.target] for p in plans if p.target != nes)


def test_theme_apply_names_wrong_systems_and_files_it_couldnt_replace(config_home, tmp_path, monkeypatch):
    monkeypatch.setattr(themes, "THEMES_DIR", tmp_path / "themes")
    cfg = _make_cabinet(tmp_path)
    (tmp_path / "roms").mkdir()
    config.save_config(cfg)
    pack = _make_replacement_pack(tmp_path)
    real = themes.copy_replace

    def locked(src, dst, **kwargs):
        if Path(dst).name == "specialA1_xbox.png":
            raise PermissionError(13, "in use")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(themes, "copy_replace", locked)
    result = CliRunner().invoke(cli, ["theme-apply", str(pack), "--systems",
                                      "frontend,nintendo entertainment system,Nintndo", "--apply"])

    out = " ".join(result.output.split())
    assert result.exit_code == 1, out
    assert "Nintndo" in out.split("Systems filter")[0]
    assert "1 swapped, 1 skipped" in out
    assert "specialA1_xbox.png" in out.split("1 skipped")[1] and "in use" in out
