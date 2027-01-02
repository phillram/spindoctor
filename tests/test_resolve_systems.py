"""Tests for _resolve_systems — synthetic wheel filtering."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli


# ─── helpers ─────────────────────────────────────────────────────────────────

def _build_layout(tmp_path: Path, systems: list[str]) -> tuple[Path, Path, Path]:
    """Create a minimal cabinet layout with the given source systems plus
    synthetic wheels already present on disk (as SpinDoctor would leave them).
    """
    hs = tmp_path / "hs"
    rl = tmp_path / "rl"
    roms = tmp_path / "roms"
    for d in (hs, rl, roms):
        d.mkdir()

    # Config
    cfg_file = tmp_path / ".spindoctor" / "config.json"
    cfg_file.parent.mkdir()
    cfg_file.write_text(
        json.dumps({
            "hyperspin_dir": str(hs),
            "rocketlauncher_dir": str(rl),
            "roms_dir": str(roms),
        }),
        encoding="utf-8",
    )

    # Main Menu.xml so get_systems can enumerate systems
    mm = hs / "Databases" / "Main Menu"
    mm.mkdir(parents=True)
    game_tags = "".join(f'<game name="{s}"/>' for s in systems)
    (mm / "Main Menu.xml").write_text(
        f"<menu>{game_tags}</menu>", encoding="utf-8"
    )

    # Databases and ROM dirs for each system + the three synthetic wheels
    all_dirs = systems + ["Favorites", "Recently Played", "Most Played"]
    for sys_name in all_dirs:
        db_dir = hs / "Databases" / sys_name
        db_dir.mkdir(parents=True, exist_ok=True)
        (db_dir / f"{sys_name}.xml").write_text(
            '<menu><game name="game1"><description>Game 1</description></game></menu>',
            encoding="utf-8",
        )
        (roms / sys_name).mkdir(exist_ok=True)

    return hs, rl, cfg_file


# ─── _resolve_systems (unit) ──────────────────────────────────────────────────

def test_resolve_systems_all_filters_synthetic(tmp_path, monkeypatch):
    """When --all is used, synthetic wheels are silently excluded from the list."""
    from spindoctor.cli import _resolve_systems
    from spindoctor.config import load_config

    hs, rl, cfg_file = _build_layout(tmp_path, ["Super Nintendo", "MAME"])
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    config = load_config()

    result = _resolve_systems(config, system=None, all_systems=True)

    assert "Favorites" not in result
    assert "Recently Played" not in result
    assert "Most Played" not in result
    assert "Super Nintendo" in result
    assert "MAME" in result
    # Its entries are wheels, not games with ROMs.
    assert "Main Menu" not in result


@pytest.mark.parametrize("command", [["fetch-meta", "--all-games"], ["fetch-media"], ["update-db", "--remove-orphans"]])
def test_games_are_looked_up_and_removed_only_on_systems_with_their_own(
    isolated_config, tmp_path, monkeypatch, command,
):
    """A merged wheel has no ROM folder: update-db took every game off it, and
    its games and the Toolkit's tools were looked up online."""
    from types import SimpleNamespace

    from spindoctor import scraper
    from spindoctor.config import save_config
    from spindoctor.database import load_database
    from tests.helpers import build_nes_library

    cfg = build_nes_library(tmp_path)
    save_config(cfg)
    for name in ("My Mix", "Toolkit"):
        folder = cfg.databases_dir / name
        folder.mkdir()
        (folder / f"{name}.xml").write_text(
            '<menu><game name="tool"><description>Tool</description></game></menu>', encoding="utf-8")
    (cfg.databases_dir / "My Mix" / ".spindoctor-synthetic").touch()
    asked = set()
    monkeypatch.setattr(scraper, "build_client", lambda *_a, **_k: SimpleNamespace(
        fetch_with_search=lambda _game, system, **_k: asked.add(system) or []))

    result = CliRunner().invoke(cli, [*command, "--all", "--apply"])

    assert "Skipping synthetic wheel(s): My Mix, Toolkit." in " ".join(result.output.split())
    assert asked <= {"nes"} and bool(asked) is (command[0] != "update-db")
    assert list(load_database("My Mix", cfg.databases_dir).games()) == ["tool"]


def test_media_scan_all_still_matches_wheel_logos(tmp_path, monkeypatch):
    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    logos = tmp_path / "logos" / "Wheel"
    logos.mkdir(parents=True)
    (logos / "MAME.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    result = CliRunner().invoke(cli, ["media-scan", str(logos.parent), "--all", "--detail"])
    assert result.exit_code == 0, result.output
    assert "Main Menu" in result.output


def test_find_orphan_media_all_still_finds_logos_of_removed_wheels(tmp_path, monkeypatch):
    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    logos = hs / "Media" / "Main Menu" / "Images" / "Wheel"
    logos.mkdir(parents=True)
    for name in ("MAME", "Gone Wheel"):
        (logos / f"{name}.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    result = CliRunner().invoke(cli, ["find-orphan-media", "--all"])
    assert result.exit_code == 0, result.output
    assert "Main Menu — 1 orphan" in result.output


def test_resolve_systems_explicit_synthetic_all_three(tmp_path, monkeypatch):
    """All three synthetic wheel names are rejected when passed as --system."""
    from spindoctor.cli import _resolve_systems
    from spindoctor.config import load_config

    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    config = load_config()

    for name in ("Favorites", "Recently Played", "Most Played"):
        with pytest.raises(SystemExit) as exc_info:
            _resolve_systems(config, system=name, all_systems=False)
        assert exc_info.value.code == 1, f"{name} should exit 1"


# ─── CLI integration: fetch-meta skips synthetics ────────────────────────────

def test_fetch_meta_all_skips_synthetic_wheels(tmp_path, monkeypatch):
    """spindoctor fetch-meta --all prints the skip message and never processes
    synthetic wheels as individual systems.  Credentials are absent so the
    command will error — we only care the skip message appeared first."""
    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)

    runner = CliRunner()
    result = runner.invoke(cli, ["fetch-meta", "--all"])
    # The skip banner must appear
    assert "Skipping synthetic" in result.output
    # Synthetic names must not appear as bold system headers (they can appear
    # inside the "Skipping …" line itself, but that's fine)
    lines_without_skip = [
        l for l in result.output.splitlines() if "Skipping" not in l
    ]
    combined = "\n".join(lines_without_skip)
    assert "Favorites" not in combined
    assert "Most Played" not in combined
    assert "Recently Played" not in combined


def test_fetch_meta_explicit_synthetic_fails(tmp_path, monkeypatch):
    """spindoctor fetch-meta --system Favorites should exit non-zero with a hint."""
    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)

    runner = CliRunner()
    result = runner.invoke(cli, ["fetch-meta", "--system", "Favorites"])
    assert result.exit_code != 0
    assert "synthetic" in result.output.lower()


def test_fetch_media_all_skips_synthetic_wheels(tmp_path, monkeypatch):
    """spindoctor fetch-media --all prints the skip message."""
    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)

    runner = CliRunner()
    result = runner.invoke(cli, ["fetch-media", "--all"])
    assert "Skipping synthetic" in result.output
    lines_without_skip = [l for l in result.output.splitlines() if "Skipping" not in l]
    combined = "\n".join(lines_without_skip)
    assert "Favorites" not in combined
    assert "Most Played" not in combined


def test_update_db_all_skips_synthetic_wheels(tmp_path, monkeypatch):
    """spindoctor update-db --all prints the skip message."""
    hs, rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)

    runner = CliRunner()
    result = runner.invoke(cli, ["update-db", "--all"])
    assert "Skipping synthetic" in result.output
    lines_without_skip = [l for l in result.output.splitlines() if "Skipping" not in l]
    combined = "\n".join(lines_without_skip)
    assert "Favorites" not in combined
    assert "Most Played" not in combined


# ─── update-db and the Main Menu ──────────────────────────────────────────────

def test_update_db_never_touches_the_main_menu(tmp_path, monkeypatch):
    """Its entries are wheels, which have no ROM files: as a game list, every
    one of them is an orphan."""
    hs, _rl, cfg_file = _build_layout(tmp_path, ["MAME"])
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg_file)
    menu = hs / "Databases" / "Main Menu" / "Main Menu.xml"
    before = menu.read_bytes()
    runner = CliRunner()

    result = runner.invoke(cli, ["update-db", "--all", "--remove-orphans", "--apply"])
    assert result.exit_code == 0, result.output
    assert menu.read_bytes() == before
    # The same run does remove a game with no ROM from a real wheel.
    assert "game1" not in (hs / "Databases" / "MAME" / "MAME.xml").read_text(encoding="utf-8")

    result = runner.invoke(cli, ["update-db", "--system", "main menu", "--remove-orphans", "--apply"])
    assert result.exit_code == 1
    assert menu.read_bytes() == before
