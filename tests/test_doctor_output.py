"""``doctor`` prints names, details and fixes as they are, never as Rich markup."""
from __future__ import annotations

from click.testing import CliRunner

from spindoctor import health
from spindoctor.cli import cli


def test_doctor_prints_brackets_and_backslashes_as_text(isolated_config, monkeypatch):
    report = health.HealthReport(
        checks=[health.Check(
            name="Sega Triforce\\", status=health.Status.WARN,
            detail="there is no [mame] section in E:\\Games\\",
            fix="Add a [mame] section",
        )],
        fixes_applied=["wrote [mame]"],
    )
    monkeypatch.setattr(health, "run_health_checks", lambda *a, **k: report)
    for args, expected in (
        (["doctor"], ["Sega Triforce\\  ·", "no [mame] section in E:\\Games\\", "Add a [mame] section"]),
        (["doctor", "--apply"], ["+ wrote [mame]"]),
    ):
        out = CliRunner().invoke(cli, args, env={"COLUMNS": "200"}).output
        for text in expected:
            assert text in out
        assert "[/bold]" not in out


def test_doctor_does_not_cut_long_lines(isolated_config, monkeypatch):
    """In the window's Output a line ended at the panel's width, often mid-path."""
    folder = "E:\\Games\\" + "x" * 90
    report = health.HealthReport(checks=[health.Check(
        name="Rom paths", status=health.Status.FAIL, detail="word " * 30 + "last word",
        fix=f'spindoctor config set roms_dir "{folder}\\ROMs"',
        children=[health.Check("Wheel", health.Status.WARN, f"{folder}\\Wheel is missing")],
    )])
    monkeypatch.setattr(health, "run_health_checks", lambda *a, **k: report)
    lines = CliRunner().invoke(cli, ["doctor"], env={"COLUMNS": "80"}).output.splitlines()
    for end in ("word last word", f'"{folder}\\ROMs"', f"{folder}\\Wheel is missing"):
        assert any(line.endswith(end) for line in lines), end
