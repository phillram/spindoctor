"""The "needs attention" list each check ends with."""
from __future__ import annotations

import csv

import pytest
from click.testing import CliRunner

from spindoctor import _findings, health
from spindoctor._findings import Finding, attention_lines, fix_for, read_attention
from spindoctor.cli import cli
from spindoctor.health import Check, Status
from tests.helpers import build_nes_library


def _run(*args, code=0, columns="60"):
    result = CliRunner().invoke(cli, list(args), env={"COLUMNS": columns})
    assert result.exit_code == code, result.output
    return result.output


def test_what_is_printed_is_read_back():
    found = [Finding("2 files → odd [name]", by_hand="Move them → there"), Finding("No ROMs", "Setup", "ROMs folder"),
             Finding("NES: 3 games have no ROM", "Games", "Remove from wheel…", minor=True), Finding("Only said", minor=True)]
    output = "\n".join(["Needs attention:", "  ✗ an older list", "", *attention_lines(found), "", "Problems: 2 checks failed."])
    assert read_attention(output) == found
    assert attention_lines([]) == [] and read_attention("Needs attention: not a list\n") == []


@pytest.mark.parametrize("fix, where", [
    ("spindoctor config set roms_dir <path>", ("Setup", "ROMs folder")),
    ("spindoctor config set mame_executable /path/to/mame", ("Setup", "More folders")),
    ('spindoctor mainmenu add "NES" --apply  (or doctor --apply)', ("Diagnostics", "Make safe repairs")),
    ('spindoctor mainmenu add "NES" --apply', ("Systems", "Put on menu")),
    ("Close HyperSpin, then run: spindoctor rl-settings --restore --apply",
     ("Diagnostics", "Restore RocketLauncher settings")),
    ("Run: spindoctor play-times --apply", ("Diagnostics", "Fix lost play times")),
    ('spindoctor check-videos -s "NES" --apply', ("Diagnostics", "Fix videos")),
    ("spindoctor find-orphan-media --all   (preview; add --apply to remove)", ("Maintenance", "Find leftover art and videos…")),
    ("spindoctor ledblinky prune --apply", ("LEDBlinky", "Repairs")),
    ('spindoctor pc-rename "PC Games" --overwrite-pclauncher --apply   (writes each file)',
     ("Run a command", 'pc-rename "PC Games" --overwrite-pclauncher --apply')),
])
def test_a_command_becomes_the_page_and_button_that_do_it(fix, where):
    assert tuple(fix_for(fix).values()) == where


def test_every_command_a_check_suggests_has_a_page_or_is_one():
    """A page or a button that gets another name leaves the text here behind."""

    pages = {page for _start, page, _button in _findings._BUTTONS}
    assert pages <= {"Setup", "Systems", "Diagnostics", "Metadata & Media", "Maintenance", "Cabinet Tools",
                     "Intro Video", "LEDBlinky", "Lightgun"}
    assert fix_for("pip install spindoctor[xml]") == {"by_hand": "pip install spindoctor[xml]"}


def test_doctor_lists_each_problem_once_with_where_to_fix_it(config_home, monkeypatch):
    wheels = [Check(name, Status.WARN, children=[Check("Default theme", Status.OK),
                                                 Check("HyperSpin settings INI", Status.WARN, "missing", "doctor --apply")])
              for name in ("NES", "SNES", "MAME", "Vectrex", "Wii")]
    report = health.HealthReport(checks=[
        Check("Paths", Status.FAIL, children=[Check("roms_dir", Status.FAIL, "E:\\Gone isn't there"),
                                              Check("ledblinky_dir", Status.OK)]),
        Check("Wheel wiring", Status.WARN, children=wheels),
        Check("ROM paths", Status.WARN, children=[
            Check("NES", Status.WARN, children=[Check("Games", Status.WARN, "3/40 games not found", "Set Rom_Path")])]),
        Check("Orphan media", Status.INFO, "12 files", "spindoctor find-orphan-media --all"),
        Check("lxml", Status.WARN, "not " + "very " * 40 + "installed"),
    ])
    monkeypatch.setattr(health, "run_health_checks", lambda *a, **k: report)
    assert read_attention(_run("doctor", code=2)) == [
        Finding("ROMs folder: E:\\Gone isn't there", "Setup", "ROMs folder"),
        Finding("HyperSpin settings INI: NES, SNES, MAME, and 2 more", "Diagnostics", "Make safe repairs", minor=True),
        Finding("NES, Games: 3/40 games not found", by_hand="Set Rom_Path", minor=True),
        Finding("lxml: not " + "very " * 40 + "installed", minor=True),
    ]


def test_repairs_only_shows_then_makes_the_safe_repairs(tmp_path, config_home):
    build_nes_library(tmp_path)
    missing = tmp_path / "hs" / "Media" / "nes" / "Video"
    preview = _run("doctor", "--repairs")
    assert "Would repair:" in preview and "DRY RUN" in preview and not missing.exists()
    assert "Archive support" not in preview         # only the checks with a repair
    assert "Repaired:" in _run("doctor", "--repairs", "--apply") and missing.is_dir()
    assert "Nothing to repair" in _run("doctor", "--repairs")


def test_the_scans_say_where_to_fix_what_they_found(tmp_path, config_home):
    """And --report saves it: only audit could."""
    build_nes_library(tmp_path)
    roms, hs = tmp_path / "roms" / "nes", tmp_path / "hs"
    for name in ("Orbit (USA).nes", "Orbit (Japan).nes", "Pixel (Disc 2).iso", "Wrong.sfc"):
        (roms / name).write_bytes(name.encode())
    (roms / "zelda.nes").unlink()
    (tmp_path / "roms" / "snes").mkdir()
    (hs / "Media" / "nes" / "Images" / "Wheel" / "Nobody.png").write_bytes(b"x")
    expected = {
        "audit": ("1 game has no ROM: nes", "Metadata & Media"),
        "find-dupes": ("1 game has extra copies: nes", "Maintenance"),
        "find-misplaced": ("1 file is in the wrong system's folder: nes", "Diagnostics"),
        "find-orphan-media": ("1 picture, video, or sound has no game: nes", "Maintenance"),
        "check-discs": ("disc file", ""),
    }
    for command, (problem, page) in expected.items():
        report = tmp_path / f"{command}.csv"
        output = _run(command, "--system", "nes", "--report", str(report))
        first = next(iter(read_attention(output)), Finding(""))
        assert problem in first.problem and first.page == page, output
        with report.open(encoding="utf-8") as stream:
            assert {row["system"] for row in csv.DictReader(stream)} == {"nes"}, command


def test_a_clean_scan_lists_nothing(tmp_path, config_home):
    build_nes_library(tmp_path)
    for command in ("find-dupes", "find-misplaced", "find-orphan-media", "check-discs", "check-archive-ext"):
        assert read_attention(_run(command, "--system", "nes")) == [], command
