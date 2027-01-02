"""Local media scan & audit: detection, matching, import, undo."""
from __future__ import annotations
from tests.helpers import write_bytes as _write_bytes

from spindoctor import config
from spindoctor import media_scan

import json
from pathlib import Path

import pytest

import spindoctor.media_scan as media_scan_mod
from spindoctor.config import Config, save_config
from spindoctor.media_scan import (
    detect_media_type, import_media, list_manifests,
    match_to_database, scan_local_media, undo_import,
)


#: How a PNG picture starts: a file in a slot that holds no picture at all
#: (spindoctor.mediafiles) is replaced like a stand-in, so real ones start so.
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"


@pytest.fixture
def isolated_config(config_home, monkeypatch):
    monkeypatch.setattr(media_scan_mod, "MANIFEST_DIR", config_home / "media_imports")


def _write_db(hs_dir: Path, system: str, games: list[str]) -> None:
    db_dir = hs_dir / "Databases" / system
    db_dir.mkdir(parents=True, exist_ok=True)
    body = "\n".join(
        f"<game name=\"{g}\"><description>{g}</description></game>"
        for g in games
    )
    (db_dir / f"{system}.xml").write_text(
        f"<menu>{body}</menu>", encoding="utf-8"
    )


def _build_layout(tmp_path: Path) -> tuple[Config, Path]:
    """Synthetic HyperSpin tree + a source media folder.

    Returns (config, source_dir). The source dir contains:
      Wheels/Mario.png         — matches game "Mario" (empty slot)
      Snaps/Sonic.png          — matches game "Sonic" (empty slot)
      Wheels/Luigi.png         — matches game "Luigi" but slot already filled
      Random/Foo.png           — image with no folder hint → unknown_type
      Random/NoSuchGame.mp4    — video, no DB match → unmatched
      Junk/notes.txt           — not media at all (skipped)
    """
    hs = tmp_path / "hs"
    roms_dir = tmp_path / "roms"
    (roms_dir / "nes").mkdir(parents=True)

    _write_db(hs, "nes", ["Mario", "Sonic", "Luigi"])

    # Pre-fill the Luigi wheel so it counts as a "replacement".
    luigi_slot = hs / "Media" / "nes" / "Images" / "Wheel"
    luigi_slot.mkdir(parents=True)
    (luigi_slot / "Luigi.png").write_bytes(PNG + b"existing")

    src = tmp_path / "source"
    (src / "Wheels").mkdir(parents=True)
    (src / "Snaps").mkdir(parents=True)
    (src / "Random").mkdir(parents=True)
    (src / "Junk").mkdir(parents=True)
    (src / "Wheels" / "Mario.png").write_text("mario-wheel", encoding="utf-8")
    (src / "Wheels" / "Luigi.png").write_text("luigi-wheel", encoding="utf-8")
    (src / "Snaps" / "Sonic.png").write_text("sonic-snap", encoding="utf-8")
    (src / "Random" / "Foo.png").write_text("ambig", encoding="utf-8")
    (src / "Random" / "NoSuchGame.mp4").write_text("video", encoding="utf-8")
    (src / "Junk" / "notes.txt").write_text("not media", encoding="utf-8")

    cfg = Config()
    cfg.roms_dir = str(roms_dir)
    cfg.hyperspin_dir = str(hs)
    cfg.match_threshold = 0.80
    save_config(cfg)
    return cfg, src


# ─── detection ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "path,expected",
    [
        pytest.param("Wheels/Mario.png", "wheel", id="folder-hint-wheels"),
        pytest.param("logo/foo.jpg", "wheel", id="folder-hint-logo"),
        pytest.param("Snaps/sub/x.png", "snap", id="folder-hint-snaps"),
        pytest.param("Backgrounds/bg.jpg", "background", id="folder-hint-backgrounds"),
        pytest.param("BoxArt/box.png", "artwork", id="folder-hint-boxart"),
        pytest.param("Titles/x.png", "title", id="folder-hint-titles"),
        pytest.param("Images/Artwork1/x.png", "artwork", id="canonical-artwork"),
        pytest.param("Images/Artwork2/x.png", "title", id="canonical-title"),
        pytest.param("Images/Artwork3/x.png", "snap", id="canonical-snap"),
        pytest.param("anything/x.mp4", "video", id="extension-mp4"),
        pytest.param("anything/x.mp3", "sound", id="extension-mp3"),
        pytest.param("anything/x.zip", "theme", id="extension-zip"),
        # A bare image with no folder hint is ambiguous → unknown.
        pytest.param("random/x.png", None, id="ambiguous-image-no-hint"),
        pytest.param("Wheels/x.txt", None, id="unrecognized-extension"),
    ],
)
def test_detect_media_type(path, expected):
    assert detect_media_type(Path(path)) == expected


# ─── scanning ─────────────────────────────────────────────────────────────────

def test_scan_recursive_picks_up_media_files(tmp_path):
    src = tmp_path / "src"
    (src / "Wheels").mkdir(parents=True)
    (src / "Wheels" / "a.png").write_text("a", encoding="utf-8")
    (src / "notes.txt").write_text("ignored", encoding="utf-8")
    files = scan_local_media(src)
    assert len(files) == 1
    assert files[0].path.name == "a.png"
    assert files[0].media_type == "wheel"


def test_scan_no_recursive_only_top_level(tmp_path):
    src = tmp_path / "src"
    (src / "Wheels").mkdir(parents=True)
    (src / "Wheels" / "a.png").write_text("a", encoding="utf-8")
    (src / "top.mp4").write_text("v", encoding="utf-8")
    files = scan_local_media(src, recursive=False)
    names = {f.path.name for f in files}
    assert names == {"top.mp4"}


# ─── matching / bucketing ─────────────────────────────────────────────────────

def test_match_buckets(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg)

    matched_games = {sm.game_name for sm in rep.matched}
    replacement_games = {sm.game_name for sm in rep.replacement}
    unmatched_names = {sm.local.path.name for sm in rep.unmatched}
    unknown_names = {sm.local.path.name for sm in rep.unknown_type}

    assert "Mario" in matched_games
    assert "Sonic" in matched_games
    assert replacement_games == {"Luigi"}
    assert "NoSuchGame.mp4" in unmatched_names
    assert "Foo.png" in unknown_names


def test_match_respects_type_filter(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg, types=["wheel"])
    # Only wheel files end up in matched/replacement
    for sm in rep.matched + rep.replacement:
        assert sm.local.media_type == "wheel"
    # The Sonic snap is filtered out entirely (not matched, not replacement)
    games = {sm.game_name for sm in rep.matched + rep.replacement}
    assert "Sonic" not in games


# ─── import + undo ────────────────────────────────────────────────────────────

def test_import_copy_then_undo_round_trip(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg)

    result = import_media(rep, cfg, action="copy")

    # Mario + Sonic are the two matched targets
    assert len(result.imported) == 2
    targets = [t for _, t in result.imported]
    for t in targets:
        assert t.exists()
    assert result.manifest_path is not None
    assert result.manifest_path.exists()

    # Source files are still present (copy, not move)
    assert (src / "Wheels" / "Mario.png").exists()

    # Undo removes the copies and the manifest
    summary = undo_import(result.manifest_path)
    assert summary["reverted"] == 2
    for t in targets:
        assert not t.exists()
    assert not result.manifest_path.exists()


def test_import_skips_existing_without_overwrite(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg)

    # Pre-fill Mario's wheel so it lands in 'replacement' on a re-scan.
    mario_slot = (
        Path(cfg.hyperspin_dir) / "Media" / "nes" / "Images" / "Wheel" / "Mario.png"
    )
    mario_slot.parent.mkdir(parents=True, exist_ok=True)
    mario_slot.write_bytes(PNG + b"preexisting")

    rep = match_to_database(files, "nes", cfg)
    # Without --overwrite (include_replacements=False) we don't touch them.
    result = import_media(rep, cfg, action="copy")
    # Pre-existing content should be untouched
    assert mario_slot.read_bytes() == PNG + b"preexisting"
    # Mario is now in replacement bucket, only Sonic should import
    assert len(result.imported) == 1
    assert result.imported[0][1].name == "Sonic.png"


def test_import_overwrite_replaces_existing(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg)

    # Luigi is in the replacement bucket; with overwrite + include_replacements
    # we should overwrite the slot.
    result = import_media(
        rep, cfg, action="copy", overwrite=True, include_replacements=True,
    )
    luigi_slot = (
        Path(cfg.hyperspin_dir) / "Media" / "nes" / "Images" / "Wheel" / "Luigi.png"
    )
    assert luigi_slot.read_text(encoding="utf-8") == "luigi-wheel"
    # Both matched and replacement entries imported (Mario, Sonic, Luigi)
    assert len(result.imported) == 3


def test_list_manifests_reflects_imports(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg)
    result = import_media(rep, cfg, action="copy")
    manifests = list_manifests()
    assert result.manifest_path in manifests


def test_import_move_then_undo_restores_source(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src)
    rep = match_to_database(files, "nes", cfg)

    mario_src = src / "Wheels" / "Mario.png"
    assert mario_src.exists()
    result = import_media(rep, cfg, action="move")
    assert not mario_src.exists()  # moved away

    summary = undo_import(result.manifest_path)
    assert summary["reverted"] == len(result.imported)
    assert mario_src.exists()


def test_import_matching_indexes_exact_names_and_reuses_repeated_stems(isolated_config, tmp_path, monkeypatch):
    hs = tmp_path / "hs"
    _write_bytes(hs / "Databases" / "NES" / "NES.xml", b'<menu><game name="Mario (USA)"/></menu>')
    source = tmp_path / "pack"
    _write_bytes(source / "Wheels" / "Mario.png")
    _write_bytes(source / "Snaps" / "Mario.png")
    def fail(*args, **kwargs):
        pytest.fail("normalized exact matches should use the precomputed index")
    monkeypatch.setattr(media_scan, "_find_best_normalized_match", fail)
    report = media_scan.match_to_database(media_scan.scan_local_media(source), "NES",
                                          config.Config(hyperspin_dir=str(hs)))
    assert len(report.matched) == 2
    assert all(m.game_name == "Mario (USA)" for m in report.matched)


# ─── games that differ only in a tag ──────────────────────────────────────────

_YEAR_TWINS = ["Dragon Quest Joshou (1991)(Maker)", "Dragon Quest Joshou (1995)(Maker)"]
_PRG_TWINS = ["Super Mario Bros. 3 - Peach & Daisy (SMB3 PRG0 Hack)",
              "Super Mario Bros. 3 - Peach & Daisy (SMB3 PRG1 Hack)"]


def _twins_layout(tmp_path: Path, games: list[str], files: list[str]) -> tuple[Config, Path]:
    """A wheel listing *games* and a Skraper-style pack with one video per name in *files*."""
    from xml.sax.saxutils import quoteattr
    hs = tmp_path / "hs"
    body = "".join(f"<game name={quoteattr(g)}/>" for g in games)
    _write_bytes(hs / "Databases" / "nes" / "nes.xml", f"<menu>{body}</menu>".encode("utf-8"))
    source = tmp_path / "pack"
    for name in files:
        _write_bytes(source / "Video" / f"{name}.mp4", name.encode("utf-8"))
    return Config(hyperspin_dir=str(hs), match_threshold=0.80), source


@pytest.mark.parametrize("games", [
    pytest.param(_YEAR_TWINS, id="year-tag"),
    pytest.param(list(reversed(_YEAR_TWINS)), id="year-tag-later-game-listed-first"),
    pytest.param(_PRG_TWINS, id="prg-tag"),
    pytest.param(list(reversed(_PRG_TWINS)), id="prg-tag-later-game-listed-first"),
])
def test_file_named_after_a_tag_twin_matches_that_game(isolated_config, tmp_path, games):
    # Both names normalize to one key; a file named exactly after either game
    # must still land in that game's own slot, whichever the list names first.
    cfg, source = _twins_layout(tmp_path, games, games)
    report = match_to_database(scan_local_media(source), "nes", cfg)
    assert sorted((m.local.path.stem, m.game_name, m.score) for m in report.matched) == \
        sorted((g, g, 1.0) for g in games)
    assert len({m.target_path for m in report.matched}) == 2
    assert not report.unmatched and not report.replacement


@pytest.mark.parametrize("twins", [pytest.param(_YEAR_TWINS, id="year-tag"),
                                   pytest.param(_PRG_TWINS, id="prg-tag")])
def test_tag_twins_import_into_their_own_slots(isolated_config, tmp_path, twins):
    cfg, source = _twins_layout(tmp_path, twins, twins)
    result = import_media(match_to_database(scan_local_media(source), "nes", cfg), cfg)
    assert not result.skipped   # no "duplicate target"
    video = Path(cfg.hyperspin_dir) / "Media" / "nes" / "Video"
    for game in twins:
        assert (video / f"{game}.mp4").read_bytes() == game.encode("utf-8")


def test_second_twin_alone_is_not_reported_as_the_first(isolated_config, tmp_path):
    # The dry run named the first game as the target of the second's file.
    cfg, source = _twins_layout(tmp_path, _PRG_TWINS, [_PRG_TWINS[1]])
    report = match_to_database(scan_local_media(source), "nes", cfg)
    assert [m.game_name for m in report.matched] == [_PRG_TWINS[1]]
    assert report.matched[0].target_path.name == f"{_PRG_TWINS[1]}.mp4"


def test_exact_name_ignores_case(isolated_config, tmp_path):
    games = ["Super Metroid - Exercise (Hard)", "Super Metroid - Exercise (Normal)"]
    cfg, source = _twins_layout(tmp_path, games, ["super metroid - exercise (normal)"])
    report = match_to_database(scan_local_media(source), "nes", cfg)
    assert [(m.game_name, m.score) for m in report.matched] == [(games[1], 1.0)]


def test_name_with_an_extra_tag_still_falls_back_to_the_normalized_match(isolated_config, tmp_path):
    cfg, source = _twins_layout(tmp_path, ["Mario (USA)"], ["Mario (Europe) [!]"])
    report = match_to_database(scan_local_media(source), "nes", cfg)
    assert [(m.game_name, m.score) for m in report.matched] == [("Mario (USA)", 1.0)]


def test_import_uses_windows_safe_database_name(isolated_config, tmp_path):
    hs = tmp_path / "hs"
    _write_db(hs, "nes", ["Metal Gear: VR"])
    src = tmp_path / "pack"
    _write_bytes(src / "Wheel" / "Metal Gear VR.png", PNG)
    cfg = Config(hyperspin_dir=str(hs))
    report = match_to_database(scan_local_media(src), "nes", cfg)
    assert report.matched[0].target_path.name == "Metal Gear VR.png"
    result = import_media(report, cfg)
    assert result.imported[0][1].read_bytes() == PNG


@pytest.mark.parametrize("action", ["copy", "move"])
def test_relative_import_can_be_undone_from_another_directory(
    isolated_config, tmp_path, monkeypatch, action,
):
    import json
    cfg, src = _build_layout(tmp_path)
    monkeypatch.chdir(tmp_path)
    report = match_to_database(scan_local_media(Path("source")), "nes", cfg, output_dir=Path("stage"))
    result = import_media(report, cfg, action=action, output_dir=Path("stage"),
                          manifest_dir=Path("records"))
    entries = json.loads(result.manifest_path.read_text(encoding="utf-8"))["imports"]
    assert all(Path(e[k]).is_absolute() for e in entries for k in ("src", "dest"))

    other = tmp_path / "other"
    unrelated = other / "stage" / "Media" / "nes" / "Images" / "Wheel" / "Mario.png"
    _write_bytes(unrelated, b"unrelated")
    monkeypatch.chdir(other)
    summary = undo_import(result.manifest_path)
    assert summary["reverted"] == len(result.imported) == 3 and not summary["errors"]
    assert unrelated.read_bytes() == b"unrelated"
    assert not (tmp_path / "stage" / "Media" / "nes" / "Images" / "Wheel" / "Mario.png").exists()
    assert (src / "Wheels" / "Mario.png").read_text(encoding="utf-8") == "mario-wheel"


def test_other_extension_is_a_replacement_with_recoverable_overwrite(isolated_config, tmp_path):
    cfg, src = _build_layout(tmp_path)
    incoming = src / "Wheels" / "Luigi.jpg"
    incoming.write_bytes(b"\xff\xd8\xff" + b"\x00" * 40)
    report = match_to_database(scan_local_media(src), "nes", cfg)
    replacement = next(m for m in report.replacement if m.local.path == incoming)
    target = cfg.media_dir / "nes" / "Images" / "Wheel" / "Luigi.png"
    assert replacement.target_path == target
    assert all(m.local.path != incoming for m in report.matched)
    single = media_scan.MediaScanReport(src, replacement=[replacement])
    assert not import_media(single, cfg).imported
    result = import_media(single, cfg, overwrite=True, include_replacements=True)
    assert target.read_bytes() == incoming.read_bytes()
    assert not target.with_suffix(".jpg").exists()
    assert undo_import(result.manifest_path)["reverted"] == 1
    assert target.read_bytes() == PNG + b"existing"


@pytest.mark.parametrize("kind,ext,payload", [
    ("wheel", ".gif", b"GIF89a" + b"\x00" * 40),
    ("video", ".mov", b"\x00\x00\x00\x20ftyp" + b"\x00" * 40),
    ("video", ".webm", b"\x1aE\xdf\xa3" + b"\x00" * 40),
    ("sound", ".flac", b"fLaC" + b"\x00" * 40),
])
def test_imported_formats_are_found_by_single_and_bulk_audit(isolated_config, tmp_path, kind, ext, payload):
    from spindoctor.audit import MediaIndex, check_media
    cfg, src = _build_layout(tmp_path)
    incoming = src / kind / f"Mario{ext}"
    _write_bytes(incoming, payload)
    report = match_to_database(scan_local_media(incoming.parent), "nes", cfg)
    assert len(import_media(report, cfg).imported) == 1
    assert getattr(check_media("Mario", "nes", cfg.media_dir), kind)
    assert getattr(MediaIndex("nes", cfg.media_dir).check("Mario"), kind)


def test_matching_lists_each_slot_folder_once(isolated_config, tmp_path, monkeypatch):
    cfg, src = _build_layout(tmp_path)
    files = scan_local_media(src / "Wheels")
    folder = cfg.media_dir / "nes" / "Images" / "Wheel"
    original = Path.iterdir
    visits = []

    def listing(path):
        if path == folder:
            visits.append(path)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", listing)
    report = match_to_database(files, "nes", cfg)
    assert len(report.matched) == len(report.replacement) == 1
    assert visits == [folder]


# ─── undo and files changed since the import ──────────────────────────────────

def _undo_cli(*args):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    result = CliRunner().invoke(cli, ["media-scan", "--undo", *args])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def _import_three(tmp_path, monkeypatch, action="copy"):
    """Mario and Sonic go into empty places, Luigi over the wheel it has."""
    monkeypatch.setattr(media_scan_mod, "MANIFEST_DIR", tmp_path / "media_imports")
    cfg, src = _build_layout(tmp_path)
    report = match_to_database(scan_local_media(src), "nes", cfg)
    result = import_media(report, cfg, action=action, overwrite=True, include_replacements=True)
    slots = {target.stem: target for _src, target in result.imported}
    assert set(slots) == {"Mario", "Sonic", "Luigi"}
    return src, slots, result.manifest_path


def _kept(manifest: Path) -> dict:
    folder = manifest.with_suffix(".kept")
    return {p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("action", ["copy", "move"])
def test_undo_leaves_files_changed_since_the_import(isolated_config, tmp_path, monkeypatch, action):
    """Undo deleted whatever was in the imported file's place, also a better
    picture put there since."""
    src, slots, manifest = _import_three(tmp_path, monkeypatch, action)
    slots["Mario"].write_bytes(b"MARIO-wheel")      # the same size as the imported one
    slots["Luigi"].write_bytes(b"a better Luigi")
    out = _undo_cli()
    assert "reverted 1 import(s)" in out and out.count("left alone, as it was changed or replaced") == 2
    assert slots["Mario"].read_bytes() == b"MARIO-wheel"
    assert slots["Luigi"].read_bytes() == b"a better Luigi"
    assert _kept(manifest) == {"Luigi.png": PNG + b"existing"}      # the one the import replaced
    assert not slots["Sonic"].exists() and (src / "Snaps" / "Sonic.png").exists()
    # Nothing more to undo, so the next --undo takes the import before it. But
    # what was left alone can still be undone, once the imported file is back.
    assert media_scan_mod.find_latest_manifest() is None
    assert "reverted 0 import(s)" in _undo_cli("--manifest", manifest.name)
    assert _kept(manifest) == {"Luigi.png": PNG + b"existing"}
    slots["Luigi"].write_bytes(b"luigi-wheel")
    assert "reverted 1 import(s)" in _undo_cli()
    assert slots["Luigi"].read_bytes() == PNG + b"existing"
    slots["Mario"].unlink()
    if action == "copy":
        _undo_cli()
        assert not manifest.exists() and not manifest.with_suffix(".files").exists()
    else:       # the file to move back is gone: no undo can do more
        assert media_scan_mod.find_latest_manifest() is None


def test_an_undo_that_fails_after_it_left_a_file_alone_is_offered_again(isolated_config, tmp_path, monkeypatch):
    _src, slots, manifest = _import_three(tmp_path, monkeypatch)
    slots["Luigi"].write_bytes(b"a better Luigi")
    _undo_cli()
    assert media_scan_mod.find_latest_manifest() is None
    slots["Luigi"].write_bytes(b"luigi-wheel")
    held = manifest.with_suffix(".files")
    held.rename(held.with_suffix(".away"))
    assert media_scan_mod.undo_import(manifest)["errors"]
    slots["Luigi"].write_bytes(b"a better Luigi")
    assert media_scan_mod.find_latest_manifest() == manifest


@pytest.mark.parametrize("old_record", [False, True])
@pytest.mark.parametrize("action", ["copy", "move"])
def test_undoing_the_older_import_first_uses_nothing_up(isolated_config, tmp_path, monkeypatch, action, old_record):
    import json

    src, slots, first = _import_three(tmp_path, monkeypatch, action)
    if old_record:
        data = json.loads(first.read_text(encoding="utf-8"))
        for entry in data["imports"]:
            del entry["content"]
        first.write_text(json.dumps(data), encoding="utf-8")
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), roms_dir=str(tmp_path / "roms"))
    newer = tmp_path / "newer" / "Wheels"
    _write_bytes(newer / "Luigi.png", b"the newest Luigi")
    report = match_to_database(scan_local_media(newer.parent), "nes", cfg)
    second = import_media(report, cfg, overwrite=True, include_replacements=True).manifest_path

    out = _undo_cli("--manifest", first.name)

    assert f"Undo {second.name} first" in out and slots["Luigi"].read_bytes() == b"the newest Luigi"
    assert media_scan_mod.find_latest_manifest() == second
    _undo_cli()
    assert slots["Luigi"].read_bytes() == b"luigi-wheel"
    _undo_cli()
    assert slots["Luigi"].read_bytes() == PNG + b"existing"
    assert not first.exists() and not second.exists()


@pytest.mark.parametrize("newer", ["the same file", "a file of another name", "from an older version"])
def test_undoing_the_older_import_first_leaves_no_imported_file(isolated_config, tmp_path, monkeypatch, newer):
    """The older import's undo found nothing of its own to wait for and dropped
    its record. The newer one's undo then put the older import's file back."""
    import json

    _src, slots, first = _import_three(tmp_path, monkeypatch)
    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), roms_dir=str(tmp_path / "roms"))
    place, folder = slots["Mario"], tmp_path / "newer" / "Wheels"
    _write_bytes(folder / "Mario.png", b"mario-wheel" if newer == "the same file" else PNG + b"newer")
    report = match_to_database(scan_local_media(folder.parent), "nes", cfg)
    for match in report.all() if newer == "a file of another name" else ():
        match.target_path, match.also_replaces = place.with_suffix(".jpg"), (place,)
    second = import_media(report, cfg, action="move" if newer == "from an older version" else "copy",
                          overwrite=True, include_replacements=True).manifest_path
    if newer == "from an older version":
        for manifest in (first, second):
            data = json.loads(manifest.read_text(encoding="utf-8"))
            for entry in data["imports"]:
                del entry["content"]
            manifest.write_text(json.dumps(data), encoding="utf-8")

    out = _undo_cli("--manifest", first.name)
    assert f"Undo {second.name} first" in out and first.exists()
    _undo_cli()
    assert place.read_bytes() == b"mario-wheel" and not second.exists()
    _undo_cli()
    assert not first.exists() and not list(place.parent.glob("Mario*"))


@pytest.mark.parametrize("action", ["copy", "move"])
def test_undo_of_an_older_record_deletes_nothing_it_cant_check(isolated_config, tmp_path, monkeypatch, action):
    """Records made before they said what each file holds: a copy is checked
    against the file it was made from, and kept aside when that doesn't settle it."""
    import json

    src, slots, manifest = _import_three(tmp_path, monkeypatch, action)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    for entry in data["imports"]:
        entry.pop("content", None)
    manifest.write_text(json.dumps(data), encoding="utf-8")
    slots["Mario"].write_bytes(b"another Mario")
    out = _undo_cli()
    assert "reverted 3 import(s)" in out and "an older SpinDoctor made it" in out
    assert slots["Luigi"].read_bytes() == PNG + b"existing"
    assert not slots["Mario"].exists() and not slots["Sonic"].exists()
    if action == "copy":
        assert _kept(manifest) == {"Mario.png": b"another Mario"}
    else:
        assert _kept(manifest) == {} and (src / "Wheels" / "Mario.png").read_bytes() == b"another Mario"
    assert (src / "Wheels" / "Luigi.png").read_bytes() == b"luigi-wheel"
    assert not manifest.exists()


def test_a_preview_names_the_files_and_what_they_replace(isolated_config, tmp_path):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    _cfg, src = _build_layout(tmp_path)
    command = ["media-scan", str(src), "--system", "nes", "--action", "move"]

    out = " ".join(CliRunner().invoke(cli, command).output.split())
    assert "2 file(s) would be moved:" in out and "to move them" in out
    assert "Mario.png → nes: Mario, wheel" in out and "Sonic.png → nes: Sonic, snap" in out
    assert "1 file(s) would stay out" in out and "Luigi.png → nes: Luigi, wheel" in out
    assert "match no game: NoSuchGame.mp4" in out and "Foo.png" in out

    out = " ".join(CliRunner().invoke(cli, [*command, "--overwrite"]).output.split())
    assert "Luigi.png → nes: Luigi, wheel, replaces Luigi.png" in out and "stay out" not in out
    assert json.loads(CliRunner().invoke(cli, [*command, "--json"]).output) == {"new": 2, "replaces": 1}
