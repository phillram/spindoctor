"""The `add-pc-system` dry run says what --apply would do.

It said "would write N INI(s)" with N = every title, also when each INI was
already there and would be kept, and "would review N title(s) interactively"
under --no-interactive, which reviews nothing.
"""
from __future__ import annotations

import re

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
import spindoctor.matcher as matcher_mod
import spindoctor.pc_titles as pc_titles_mod
from spindoctor.cli import cli


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    monkeypatch.setattr(pc_titles_mod, "CACHE_DIR", home / ".spindoctor" / "pc_titles_cache")
    monkeypatch.setattr(matcher_mod, "CACHE_DIR", home / ".spindoctor" / "match_cache")
    monkeypatch.setattr(matcher_mod, "MEDIA_CACHE_DIR", home / ".spindoctor" / "media_pick_cache")
    config_mod.reset_override_cache()

    roms = tmp_path / "roms"
    hs = tmp_path / "hyperspin"
    rl = tmp_path / "rocketlauncher"
    for d in (roms, hs / "Databases", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    pc_dir = roms / "PC Games"
    (pc_dir / "Cyberpunk 2077" / "bin").mkdir(parents=True)
    (pc_dir / "Cyberpunk 2077" / "bin" / "launcher.exe").touch()
    (pc_dir / "Hades.lnk").touch()

    config_mod.save_config(config_mod.Config(
        roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield {"roms": roms, "hs": hs, "rl": rl, "pcl": rl / "Modules" / "PCLauncher" / "PC Games"}
    config_mod.reset_override_cache()


def _run(*extra):
    result = CliRunner().invoke(
        cli, ["add-pc-system", "PC Games", "--no-system-media", "--no-game-media", *extra],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    return result.output


def _hand_made_inis(cabinet, *titles):
    cabinet["pcl"].mkdir(parents=True, exist_ok=True)
    for title in titles:
        (cabinet["pcl"] / f"{title}.ini").write_text(
            f"[{title}]\nApplication=C:\\Engines\\engine.exe\nParameters=-file game.wad\n",
            encoding="utf-8")


def _count(output, pattern):
    m = re.search(pattern, output)
    return int(m.group(1)) if m else None


def test_dry_run_keeps_count_when_every_ini_exists(cabinet):
    _hand_made_inis(cabinet, "Cyberpunk 2077", "Hades")
    out = _run("--no-interactive")
    assert _count(out, r"would write (\d+) INI\(s\)") is None
    assert _count(out, r"would keep (\d+) existing INI\(s\)") == 2
    assert "--overwrite-pclauncher to set their program again" in out


def test_dry_run_counts_new_and_kept_inis(cabinet):
    _hand_made_inis(cabinet, "Hades")
    out = _run("--no-interactive")
    assert _count(out, r"would write (\d+) INI\(s\)") == 1
    assert _count(out, r"would keep (\d+) existing INI\(s\)") == 1


def test_overwrite_counts_every_ini_as_written(cabinet):
    _hand_made_inis(cabinet, "Cyberpunk 2077", "Hades")
    out = _run("--no-interactive", "--overwrite-pclauncher")
    assert _count(out, r"would write (\d+) INI\(s\)") == 2
    assert "would keep" not in out


def test_dry_run_counts_match_apply(cabinet):
    _hand_made_inis(cabinet, "Hades")
    dry = _run("--no-interactive")
    applied = _run("--no-interactive", "--apply")
    assert _count(dry, r"would write (\d+) INI\(s\)") == _count(applied, r"wrote (\d+) INI\(s\)") == 1
    assert (_count(dry, r"would keep (\d+) existing INI\(s\)")
            == _count(applied, r"kept (\d+) existing INI\(s\)") == 1)
    # The hand-made INI was kept as it was.
    assert "Parameters=-file game.wad" in (cabinet["pcl"] / "Hades.ini").read_text(encoding="utf-8")


def test_no_interactive_dry_run_does_not_promise_a_review(cabinet):
    out = _run("--no-interactive")
    assert "interactively" not in out
    assert _count(out, r"would accept (\d+) title\(s\) without asking") == 2


def test_interactive_dry_run_still_says_review(cabinet):
    out = _run()
    assert _count(out, r"would review (\d+) title\(s\) interactively") == 2


def test_no_interactive_dry_run_uses_earlier_review(cabinet):
    """--apply --no-interactive takes names and skips saved by an earlier
    review; the dry run now shows the same titles."""
    pc_dir = cabinet["roms"] / "PC Games"
    pc_titles_mod.save_cache("PC Games", {
        pc_titles_mod._key(pc_dir / "Hades.lnk"): "Hades (2020)",
        pc_titles_mod._key(pc_dir / "Cyberpunk 2077" / "bin" / "launcher.exe"):
            pc_titles_mod.SKIP_SENTINEL,
    })
    out = _run("--no-interactive")
    assert _count(out, r"would accept (\d+) title\(s\) without asking") == 1
    assert "1 skipped in an earlier review" in out
    assert "would add: Hades (2020)" in out
    assert "would add: Cyberpunk 2077" not in out
    # Reading the saved review changed nothing on disk.
    assert not (cabinet["hs"] / "Databases" / "PC Games").exists()
    assert not cabinet["pcl"].exists()
