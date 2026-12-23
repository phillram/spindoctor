"""Report destination mistakes must be CLI errors, not Python tracebacks."""
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from tests.helpers import build_nes_library


COMMANDS = [
    ["audit", "--all", "--report"],
    ["report", "--all", "--format", "csv", "--output"],
    ["report", "--all", "--format", "summary", "--output"],
    ["report", "--all", "--format", "table", "--output"],
    ["theme-scan", "--output"],
    ["ledblinky", "audit", "--system", "nes", "--report"],
]


@pytest.mark.parametrize("command", COMMANDS)
def test_report_rejects_directory_before_loading_config(tmp_path, monkeypatch, command):
    import spindoctor.cli as cli_mod

    def unexpected():
        pytest.fail("directory should be rejected before scanning the cabinet")

    monkeypatch.setattr(cli_mod, "_checked_cfg", unexpected)
    result = CliRunner().invoke(cli, command + [str(tmp_path)])
    assert result.exit_code == 2, result.output
    assert "is a directory" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("command", COMMANDS)
def test_report_creates_missing_parents(tmp_path, config_home, command):
    build_nes_library(tmp_path)
    target = tmp_path / "new reports" / "nested" / "report.csv"
    result = CliRunner().invoke(cli, command + [str(target)])
    assert result.exit_code == 0, result.output
    assert target.is_file()
    assert target.read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("when", ["open", "write"])
def test_report_humanizes_write_failure(tmp_path, config_home, monkeypatch, command, when):
    import errno

    build_nes_library(tmp_path)
    target = tmp_path / "report.csv"
    real_open = Path.open

    class FullDisk:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, text):
            raise OSError(errno.ENOSPC, "disk full", str(target))

    def fail(path, *args, **kwargs):
        if path == target:
            if when == "write":
                return FullDisk()
            raise PermissionError(errno.EACCES, "blocked", str(target))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail)
    result = CliRunner().invoke(cli, command + [str(target)])
    assert result.exit_code == 1, result.output
    assert "write report" in result.output
    assert ("space" if when == "write" else "permission denied") in result.output
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)
