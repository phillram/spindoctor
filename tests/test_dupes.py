"""Duplicate detection — within-system + cross-system."""
from __future__ import annotations


from spindoctor.config import Config, save_config
from spindoctor.dupes import (
    find_cross_system_duplicates,
    find_duplicates_in_system,
)


def _make_config(roms_dir):
    cfg = Config()
    cfg.roms_dir = str(roms_dir)
    save_config(cfg)
    return cfg


def test_no_duplicates_returns_empty(isolated_config, tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    (sys_dir / "Mario.nes").touch()
    (sys_dir / "Zelda.nes").touch()
    cfg = _make_config(tmp_path / "roms")

    assert find_duplicates_in_system("nes", cfg) == []


def test_title_collisions_grouped(isolated_config, tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    # Region variants normalize to the same title
    (sys_dir / "Zelda (USA).nes").touch()
    (sys_dir / "Zelda (Japan).nes").touch()
    (sys_dir / "Mario.nes").touch()
    cfg = _make_config(tmp_path / "roms")

    groups = find_duplicates_in_system("nes", cfg)
    assert len(groups) == 1
    assert groups[0].count == 2
    assert groups[0].reason == "title"
    names = sorted(p.name for p in groups[0].files)
    assert names == ["Zelda (Japan).nes", "Zelda (USA).nes"]


def test_by_content_finds_renamed_copies(isolated_config, tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"identical bytes" * 1024
    (sys_dir / "mario.nes").write_bytes(payload)
    (sys_dir / "Super Mario.nes").write_bytes(payload)
    # A different file should NOT be grouped
    (sys_dir / "Zelda.nes").write_bytes(b"different content" * 1024)
    cfg = _make_config(tmp_path / "roms")

    groups = find_duplicates_in_system("nes", cfg, by_content=True)
    content_groups = [g for g in groups if g.reason == "content"]
    assert len(content_groups) == 1
    assert content_groups[0].count == 2


def test_files_it_cannot_read_are_counted(isolated_config, tmp_path, monkeypatch):
    """The scan ended with "Clean", though it compared none of them."""
    from click.testing import CliRunner

    from spindoctor import dupes
    from spindoctor.cli import cli

    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    for name in ("Mario.nes", "Zelda.nes"):
        (sys_dir / name).write_bytes(b"same size")
    cfg = _make_config(tmp_path / "roms")
    cfg.hyperspin_dir = str(tmp_path)
    save_config(cfg)
    monkeypatch.setattr(dupes, "_hash_file", lambda *_a, **_k: None)
    out = CliRunner().invoke(cli, ["find-dupes", "--all", "--by-content"]).output
    assert "Clean" not in out and "2 file(s) weren't checked" in " ".join(out.split())
    assert "Could not read" in out and "Mario.nes" in "".join(out.split())


def test_cross_system_detects_overlap(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    (roms / "nes").mkdir(parents=True)
    (roms / "snes").mkdir(parents=True)
    (roms / "nes" / "Tetris.nes").touch()
    (roms / "snes" / "Tetris.sfc").touch()
    (roms / "nes" / "Mario.nes").touch()
    cfg = _make_config(roms)

    matches = find_cross_system_duplicates(["nes", "snes"], cfg)
    assert len(matches) == 1
    assert matches[0].systems == ["nes", "snes"]


def test_cross_system_ignores_single_system_dupes(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    (roms / "nes").mkdir(parents=True)
    (roms / "nes" / "Zelda (USA).nes").touch()
    (roms / "nes" / "Zelda (Japan).nes").touch()
    (roms / "snes").mkdir(parents=True)
    cfg = _make_config(roms)

    # Two Zelda variants in the SAME system aren't a cross-system dupe.
    assert find_cross_system_duplicates(["nes", "snes"], cfg) == []


def test_title_group_retains_same_stem_formats(isolated_config, tmp_path):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    for name in ("Mario.nes", "Mario.zip", "Mario.7Z", "Mario.txt"):
        (folder / name).touch()
    (folder / "Mario.7z-folder").mkdir()
    cfg = _make_config(tmp_path / "roms")
    groups = find_duplicates_in_system("nes", cfg)
    assert len(groups) == 1
    assert groups[0].reason == "title"
    assert sorted(p.name for p in groups[0].files) == ["Mario.7Z", "Mario.nes", "Mario.zip"]


def test_cross_system_retains_all_same_stem_formats(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    for system, names in (("nes", ("Tetris.nes", "Tetris.zip")),
                          ("snes", ("Tetris.sfc",))):
        folder = roms / system
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).touch()
    cfg = _make_config(roms)
    matches = find_cross_system_duplicates(["nes", "snes"], cfg)
    assert len(matches) == 1
    assert sorted(path.name for _, path in matches[0].occurrences) == [
        "Tetris.nes", "Tetris.sfc", "Tetris.zip",
    ]


def test_recursive_pc_titles_still_choose_one_launcher_per_folder(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    for game in ("Alpha", "Beta"):
        folder = roms / "PC" / game
        folder.mkdir(parents=True)
        (folder / "launcher.exe").touch()
        (folder / "launcher.bat").touch()
    cfg = _make_config(roms)
    cfg.system_overrides = {
        "PC": {"recursive_scan": True, "rom_extensions": [".exe", ".bat"]},
    }
    save_config(cfg)
    assert find_duplicates_in_system("PC", cfg) == []
