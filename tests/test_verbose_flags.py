"""CLI --verbose flag tests for the six commands added in PR #178.

Each test:
  1. Builds a minimal on-disk fixture.
  2. Invokes the command with --apply --verbose via CliRunner.
  3. Asserts that a known *full path* appears in the output — proving
     that verbose mode expands the short-name summary into full paths.

Rich wraps long paths at the terminal width, inserting bare newlines
into the output. All path assertions therefore check against a
newline-stripped version of the output (``output.replace("\\n", "")``);
the path itself never contains newlines so this is safe.

Without --verbose (not tested here) the existing unit tests already
cover the write path; those tests assert on counts and on-disk state
rather than on output strings.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.cleanup as cleanup_mod
import spindoctor.config as config_mod
import spindoctor.curate as curate_mod
import spindoctor.media_scan as media_scan_mod
import spindoctor.themes as themes_mod
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.database import GameEntry, HyperspinDatabase


# ─── shared helpers ──────────────────────────────────────────────────────────


def _reset(monkeypatch, tmp_path):
    """Re-home every CONFIG_DIR / manifest dir into tmp_path.

    Returns the synthetic home directory so callers can place fixture
    files under it.
    """
    home = tmp_path / "spindoctor_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(cleanup_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(curate_mod, "CURATION_DIR", home / "curation")
    monkeypatch.setattr(media_scan_mod, "MANIFEST_DIR", home / "media_imports")
    monkeypatch.setattr(themes_mod, "THEMES_DIR", home / "themes")
    config_mod.reset_override_cache()
    return home


@pytest.fixture(autouse=True)
def _teardown_config():
    """Always reset config cache, even if the test errors."""
    yield
    config_mod.reset_override_cache()


def _flat(output: str) -> str:
    """Strip Rich's terminal-width line wrapping from captured output.

    Rich inserts bare newlines when a path exceeds the terminal width.
    Removing them lets us assert ``str(path) in _flat(result.output)``
    without caring about how wide the runner's virtual terminal is.
    The path itself never contains newlines, so this is safe.
    """
    return unstyle(output).replace("\n", "")


def _make_hs(tmp_path: Path) -> Path:
    """Create the minimal HyperSpin directory layout and return its path."""
    hs = tmp_path / "hs"
    (hs / "Databases").mkdir(parents=True)
    (hs / "Media").mkdir(parents=True)
    return hs


# ─── find-misplaced --verbose ─────────────────────────────────────────────────


def test_find_misplaced_verbose_prints_full_paths(tmp_path, monkeypatch):
    """--verbose shows the full source and destination paths for each
    moved file, not just the short filename + parent folder."""
    _reset(monkeypatch, tmp_path)

    roms = tmp_path / "roms"
    hs = _make_hs(tmp_path)
    (roms / "nes").mkdir(parents=True)
    (roms / "snes").mkdir()
    # An SNES ROM sitting inside the NES folder — clearly misplaced.
    wrong = roms / "nes" / "Kart.sfc"
    wrong.write_text("rom", encoding="utf-8")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["find-misplaced", "--system", "nes", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    # Full source path must appear in the verbose output.
    assert str(wrong) in flat
    # The destination folder path must also appear (file moved to snes/).
    assert str(roms / "snes") in flat


# ─── curate --verbose ─────────────────────────────────────────────────────────


def test_curate_verbose_archive_prints_full_paths(tmp_path, monkeypatch):
    """curate --apply --verbose shows the full source → dest path for
    every archived ROM, not just the filename."""
    _reset(monkeypatch, tmp_path)

    roms = tmp_path / "roms"
    hs = _make_hs(tmp_path)
    nes = roms / "nes"
    nes.mkdir(parents=True)
    usa_rom = nes / "Mario (USA).nes"
    jpn_rom = nes / "Mario (Japan).nes"
    usa_rom.write_text("rom-usa", encoding="utf-8")
    jpn_rom.write_text("rom-jpn", encoding="utf-8")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["curate", "--system", "nes", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    # The retired ROM (Japan, lower region priority) must appear as a
    # full path; USA wins, Japan is archived.
    assert str(jpn_rom) in flat


# ─── find-orphan-media --verbose ──────────────────────────────────────────────


def test_find_orphan_media_verbose_prints_full_paths(tmp_path, monkeypatch):
    """find-orphan-media --apply --verbose prints the full path of each
    orphan file before deleting it."""
    _reset(monkeypatch, tmp_path)

    hs = tmp_path / "hs"
    roms = tmp_path / "roms"
    (roms / "nes").mkdir(parents=True)

    # Empty DB — no games → every media file is an orphan.
    db_dir = hs / "Databases" / "nes"
    db_dir.mkdir(parents=True)
    (db_dir / "nes.xml").write_text("<menu></menu>", encoding="utf-8")

    wheel_dir = hs / "Media" / "nes" / "Images" / "Wheel"
    wheel_dir.mkdir(parents=True)
    orphan = wheel_dir / "GhostGame.png"
    orphan.write_bytes(b"art")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["find-orphan-media", "--system", "nes", "--apply", "--verbose"],
        input="y\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    # The full path of the orphan must appear in the verbose output,
    # printed before the actual deletion.
    assert str(orphan) in flat
    # The file itself must be gone (we actually ran --apply).
    assert not orphan.exists()


# ─── theme-apply --verbose ────────────────────────────────────────────────────


def test_theme_apply_verbose_prints_full_paths(tmp_path, monkeypatch):
    """theme-apply --apply --verbose logs source → target for each swap."""
    _reset(monkeypatch, tmp_path)

    hs = tmp_path / "hs"
    roms = tmp_path / "roms"
    roms.mkdir(parents=True)

    # Minimal frontend art in the cabinet.
    fe_imgs = hs / "Media" / "Frontend" / "Images"
    fe_imgs.mkdir(parents=True)
    target_file = fe_imgs / "specialA1_xbox.png"
    target_file.write_bytes(b"original-art")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    # Pack contains a replacement with the same filename.
    pack = tmp_path / "pack"
    pack.mkdir()
    source_file = pack / "specialA1_xbox.png"
    source_file.write_bytes(b"new-art")

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["theme-apply", str(pack), "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    # Both the source path and the target path must appear in verbose output.
    assert str(source_file) in flat
    assert str(target_file) in flat


# ─── media-scan --verbose ─────────────────────────────────────────────────────


def test_media_scan_verbose_prints_full_paths(tmp_path, monkeypatch):
    """media-scan --apply --verbose prints source → destination path for
    each imported file."""
    _reset(monkeypatch, tmp_path)

    hs = tmp_path / "hs"
    roms = tmp_path / "roms"
    (roms / "nes").mkdir(parents=True)

    # DB with one game so the scanner has something to match against.
    db_dir = hs / "Databases" / "nes"
    db_dir.mkdir(parents=True)
    db = HyperspinDatabase("nes", db_dir / "nes.xml")
    db.upsert_game(GameEntry(
        name="mario", description="Super Mario Bros.",
        manufacturer="Nintendo", year="1985", genre="Platform", rating="",
    ))
    db.save()

    # Media destination slot — must exist for the import to land.
    wheel_dir = hs / "Media" / "nes" / "Images" / "Wheel"
    wheel_dir.mkdir(parents=True)

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    # Source pack: a Wheels folder with a file whose stem matches "mario".
    source = tmp_path / "incoming"
    (source / "Wheels").mkdir(parents=True)
    source_file = source / "Wheels" / "mario.png"
    source_file.write_bytes(b"wheel-art")

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["media-scan", str(source), "--system", "nes", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    # The source file path must appear in the verbose output.
    assert str(source_file) in flat
    # The destination path (under the wheel dir) must also appear.
    assert str(wheel_dir) in flat


# ─── cleanup run --verbose ────────────────────────────────────────────────────


def test_cleanup_run_verbose_prints_full_paths(tmp_path, monkeypatch):
    """cleanup run --apply --verbose prints the full path of each deleted
    file, grouped by category."""
    home = _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir(parents=True)

    # Plant a fake match-cache file so the scanner has something to delete.
    cache_file = home / "match_cache" / "MAME.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("{}", encoding="utf-8")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["cleanup", "run",
         "--include", "match-cache",
         "--apply", "--yes", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    # The full path of the deleted cache file must appear in the output.
    assert str(cache_file) in flat
    # The file itself must be gone.
    assert not cache_file.exists()


def test_cleanup_run_fails_when_a_file_stays(tmp_path, monkeypatch):
    home = _reset(monkeypatch, tmp_path)
    (tmp_path / "roms").mkdir()
    for name in ("MAME", "NES"):
        (home / "match_cache").mkdir(exist_ok=True)
        (home / "match_cache" / f"{name}.json").write_text("{}", encoding="utf-8")
    save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(_make_hs(tmp_path))))
    unlink = Path.unlink

    def locked(path, *args, **kw):
        if path.name == "MAME.json":
            raise PermissionError(13, "in use by another program")
        return unlink(path, *args, **kw)
    monkeypatch.setattr(Path, "unlink", locked)
    result = CliRunner().invoke(cli, ["cleanup", "run", "--include", "match-cache", "--apply", "--yes"])
    assert result.exit_code == 1 and "1 file(s) could not be removed" in _flat(result.output)
    assert [p.name for p in (home / "match_cache").iterdir()] == ["MAME.json"]


# ─── ledblinky fill-defaults --verbose ────────────────────────────────────────

def test_ledblinky_fill_defaults_verbose_prints_path(tmp_path, monkeypatch):
    """fill-defaults --verbose prints the Colors.ini path in output."""
    _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir()

    # Minimal HyperSpin database so fill-defaults finds one ROM
    db_dir = hs / "Databases" / "MAME"
    db_dir.mkdir(parents=True)
    (db_dir / "MAME.xml").write_text(
        '<?xml version="1.0"?><menu>'
        '<game name="pacman"><description>Pac-Man</description></game>'
        '</menu>',
        encoding="utf-8",
    )

    led_dir = tmp_path / "ledblinky"
    led_dir.mkdir()
    colors_ini = led_dir / "Colors.ini"
    colors_ini.write_text("", encoding="utf-8")
    color_rgb = led_dir / "Color-RGB.ini"
    color_rgb.write_text("[Colors]\nWhite=48,48,48\nRed=48,0,0\n", encoding="utf-8")

    cfg = Config(
        roms_dir=str(roms),
        hyperspin_dir=str(hs),
        ledblinky_dir=str(led_dir),
    )
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["ledblinky", "fill-defaults", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    assert str(colors_ini) in flat
    assert "added" in flat and "pacman" in flat


# ─── ledblinky colors brightness --verbose ───────────────────────────────────

def test_ledblinky_colors_brightness_verbose_prints_path(tmp_path, monkeypatch):
    """colors brightness --verbose prints the Color-RGB.ini path."""
    _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir()

    led_dir = tmp_path / "ledblinky"
    led_dir.mkdir()
    color_rgb = led_dir / "Color-RGB.ini"
    color_rgb.write_text("[Colors]\nWhite=48,48,48\nRed=48,0,0\n", encoding="utf-8")

    cfg = Config(
        roms_dir=str(roms),
        hyperspin_dir=str(hs),
        ledblinky_dir=str(led_dir),
    )
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["ledblinky", "colors", "brightness", "--scale", "50", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    assert str(color_rgb) in flat
    # The verbose line shows the path and count
    assert "50%" in flat


# ─── ledblinky admin-buttons set --verbose ───────────────────────────────────

def test_ledblinky_admin_buttons_set_verbose_prints_path(tmp_path, monkeypatch):
    """admin-buttons set --verbose prints the Colors.ini path."""
    _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir()

    led_dir = tmp_path / "ledblinky"
    led_dir.mkdir()
    colors_ini = led_dir / "Colors.ini"
    colors_ini.write_text(
        "[pacman]\nP1_BUTTON1=White\nP1_BUTTON2=White\n",
        encoding="utf-8",
    )
    color_rgb = led_dir / "Color-RGB.ini"
    color_rgb.write_text("[Colors]\nWhite=48,48,48\nRed=48,0,0\n", encoding="utf-8")

    cfg = Config(
        roms_dir=str(roms),
        hyperspin_dir=str(hs),
        ledblinky_dir=str(led_dir),
    )
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "ledblinky", "admin-buttons", "set",
            "--player", "3", "--colors", "Red,White",
            "--apply", "--verbose",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    assert str(colors_ini) in flat


# ─── theme-fill --verbose ─────────────────────────────────────────────────────

def test_theme_fill_verbose_prints_full_path(tmp_path, monkeypatch):
    """theme-fill --apply --verbose adds a Path column with the full
    destination zip path, not just the game name and status."""
    _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir()

    video_dir = hs / "Media" / "MAME" / "Video"
    video_dir.mkdir(parents=True)
    (video_dir / "Galaga.mp4").write_bytes(b"fake")

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["theme-fill", "--system", "MAME", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    dest = hs / "Media" / "MAME" / "Themes" / "Galaga.zip"
    assert str(dest) in flat


def test_theme_fill_default_all_verbose_prints_full_path(tmp_path, monkeypatch):
    """theme-fill --default --all --apply --verbose prints the full
    default.zip path under each system, not just the summary line."""
    _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir()

    mm_dir = hs / "Databases" / "Main Menu"
    mm_dir.mkdir(parents=True)
    (mm_dir / "Main Menu.xml").write_text(
        '<?xml version="1.0"?><menu>'
        '<game name="MAME"></game>'
        '</menu>',
        encoding="utf-8",
    )

    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs))
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["theme-fill", "--default", "--all", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    dest = hs / "Media" / "MAME" / "Themes" / "default.zip"
    assert str(dest) in flat


# ─── ledblinky colors randomize --verbose ────────────────────────────────────

def test_ledblinky_colors_randomize_verbose_prints_path(tmp_path, monkeypatch):
    """colors randomize --verbose prints the Colors.ini path and stats."""
    _reset(monkeypatch, tmp_path)

    hs = _make_hs(tmp_path)
    roms = tmp_path / "roms"
    roms.mkdir()

    led_dir = tmp_path / "ledblinky"
    led_dir.mkdir()
    colors_ini = led_dir / "Colors.ini"
    colors_ini.write_text(
        "[pacman]\nP1_BUTTON1=White\nP1_COIN=White\n",
        encoding="utf-8",
    )
    color_rgb = led_dir / "Color-RGB.ini"
    color_rgb.write_text("[Colors]\nWhite=48,48,48\nRed=48,0,0\nBlue=0,0,48\n",
                         encoding="utf-8")

    cfg = Config(
        roms_dir=str(roms),
        hyperspin_dir=str(hs),
        ledblinky_dir=str(led_dir),
    )
    save_config(cfg)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["ledblinky", "colors", "randomize", "--seed", "1", "--apply", "--verbose"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    assert str(colors_ini) in flat
    assert "updated=1" in flat
