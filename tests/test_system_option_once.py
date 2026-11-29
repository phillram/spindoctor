"""The shared one-wheel ``--system/-s`` option refuses a second wheel.

Click keeps only the last value of an option given twice, so
``fetch-media -s A -s B`` used to check only B, with no warning, while
``generate-media`` takes several wheels.
"""

import click
import pytest
from click.testing import CliRunner

from spindoctor.cli import _system_options, cli, fetch_media, update_db


@click.command()
@_system_options
def probe(system, all_systems):
    click.echo(f"{system!r} {all_systems!r}")


def test_one_wheel_passes_through():
    result = CliRunner().invoke(probe, ["-s", "Sega Naomi"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "'Sega Naomi' False"


def test_no_wheel_is_none():
    result = CliRunner().invoke(probe, ["--all"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "None True"


def test_long_name_works_too():
    result = CliRunner().invoke(probe, ["--system", "MAME"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "'MAME' False"


def test_second_wheel_is_refused():
    result = CliRunner().invoke(probe, ["-s", "Nintendo Wii", "-s", "Sony Playstation 2"])
    assert result.exit_code == 2
    assert "takes one wheel, but was given 2" in result.output
    assert "Nintendo Wii, Sony Playstation 2" in result.output
    assert "once per wheel, or use --all" in result.output


def test_fetch_media_refuses_a_second_wheel():
    result = CliRunner().invoke(
        fetch_media, ["-s", "Nintendo Wii", "-s", "Nintendo Gamecube", "--types", "video"])
    assert result.exit_code == 2
    assert "takes one wheel" in result.output


def test_update_db_refuses_a_second_wheel():
    result = CliRunner().invoke(update_db, ["-s", "MAME", "-s", "HBMAME"])
    assert result.exit_code == 2
    assert "takes one wheel" in result.output


def _system_commands(command=cli, path="spindoctor"):
    for option in command.params:
        if isinstance(option, click.Option) and "--system" in option.opts:
            yield pytest.param(command, option, id=path)
    if isinstance(command, click.Group):
        for name, child in command.commands.items():
            yield from _system_commands(child, f"{path} {name}")


@pytest.mark.parametrize("command, option", list(_system_commands()))
def test_every_system_option_preserves_its_cardinality(command, option):
    # Reuse the actual registered option without invoking a cabinet operation.
    probe = click.Command("probe", params=[option],
                          callback=lambda **kwargs: click.echo(repr(kwargs[option.name])))
    result = CliRunner().invoke(probe, ["--system", "A", "--system", "B"])
    if option.name == "systems":
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "('A', 'B')"
    else:
        assert result.exit_code == 2, result.output
        assert "takes one wheel, but was given 2 (A, B)" in result.output


@pytest.mark.parametrize("command, option", [
    case for case in _system_commands() if case.values[1].name != "systems"
])
def test_every_single_system_option_still_returns_a_string(command, option):
    probe = click.Command("probe", params=[option],
                          callback=lambda **kwargs: click.echo(repr(kwargs[option.name])))
    result = CliRunner().invoke(probe, ["--system", "Sega Naomi"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "'Sega Naomi'"


@pytest.mark.parametrize("command, option", [
    case for case in _system_commands() if case.values[1].name != "systems"
])
def test_single_system_defaults_and_required_flags_are_preserved(command, option):
    probe = click.Command("probe", params=[option],
                          callback=lambda **kwargs: click.echo(repr(kwargs[option.name])))
    result = CliRunner().invoke(probe, [])
    if option.required:
        assert result.exit_code == 2
        assert "Missing option" in result.output
    else:
        assert result.exit_code == 0, result.output
        expected = "'_global'" if command.name in ("add", "remove") else "None"
        assert result.output.strip() == expected
