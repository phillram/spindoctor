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


# Options whose value is a folder although the name doesn't say so.
_FOLDER_OPTIONS = {("ledblinky lwax batch", "--output")}
_FILE_WORDS = ("export", "report", "csv", "json", "output", "out", "log", "save", "html", "dest")


def _file_output_options():
    import click

    from spindoctor.cli import cli

    def walk(cmd, path):
        if isinstance(cmd, click.Group):
            for name, sub in cmd.commands.items():
                yield from walk(sub, path + [name])
        for param in cmd.params:
            if isinstance(param, click.Option) and isinstance(param.type, click.Path):
                long = max(param.opts, key=len)
                if (param.type.file_okay and not param.type.exists and "dir" not in long
                        and "folder" not in long and any(w in long for w in _FILE_WORDS)
                        and (" ".join(path), long) not in _FOLDER_OPTIONS):
                    yield " ".join(path), long, param.type.dir_okay

    return list(walk(cli, []))


def test_every_file_output_option_refuses_a_folder():
    """A folder given for a report file got as far as open() and crashed with
    a traceback; `stats-report --export` did so on a real cabinet."""
    options = _file_output_options()
    assert len(options) >= 15
    accepting = ["{} {}".format(cmd, opt) for cmd, opt, dir_okay in options if dir_okay]
    assert not accepting, "file options that accept a folder: " + ", ".join(accepting)


def test_stats_report_export_to_a_folder_is_a_usage_error(tmp_path):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    result = CliRunner().invoke(cli, ["stats-report", "--export", str(tmp_path)])

    assert result.exit_code == 2
    assert "Traceback" not in result.output
