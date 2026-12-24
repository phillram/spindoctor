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
