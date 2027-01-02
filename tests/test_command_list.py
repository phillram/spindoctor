"""``spindoctor commands``: the list behind the GUI's Console page."""
from __future__ import annotations

import json

import click
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.command_list import describe


def _small_cli():
    @click.group()
    def root():
        pass

    @root.command("secret", hidden=True)
    def _secret():
        """Not for anyone."""

    @root.group("wheel", invoke_without_command=True)
    def wheel():
        """Look after the Main Menu."""

    @wheel.command("up")
    @click.argument("system")
    @click.argument("places", required=False)
    @click.option("--by", "-b", type=click.Choice(["name", "year"]), required=True, help="What to\n  sort by.")
    @click.option("--backup/--no-backup", default=True)
    @click.option("--old", hidden=True)
    def _up(**_options):
        """Move ``Main Menu.xml``'s entry up, e.g. MAME. Previews first.

        A second
        paragraph.

        \b
          wheel up MAME
          wheel up NES
        """

    return root


def test_describe_tells_what_each_command_does_and_takes():
    wheel, up = describe(_small_cli())      # without the hidden command
    assert (wheel["command"], wheel["does"]) == ("wheel", "Look after the Main Menu.")
    assert (up["command"], up["about"]) == ("wheel up", "Look after the Main Menu.")
    assert up["does"] == "Move Main Menu.xml's entry up, e.g. MAME."
    assert up["help"] == ["Move Main Menu.xml's entry up, e.g. MAME. Previews first.", "A second paragraph.",
                          "  wheel up MAME\n  wheel up NES"]
    assert up["arguments"] == [{"name": "SYSTEM", "required": True}, {"name": "PLACES", "required": False}]
    by, backup = up["options"]
    assert by == {"names": ["--by", "-b"], "off": [], "takes": "name|year", "required": True, "help": "What to sort by."}
    assert (backup["names"], backup["off"], backup["takes"]) == (["--backup"], ["--no-backup"], "")


def test_commands_lists_every_command_with_what_it_does():
    def walk(group, path=()):
        for name, command in group.commands.items():
            if isinstance(command, click.Group):
                yield from walk(command, (*path, name))
            elif not command.hidden:
                yield " ".join((*path, name))

    shown = CliRunner().invoke(cli, ["commands", "--json"])
    assert shown.exit_code == 0, shown.output
    entries = {entry["command"]: entry for entry in json.loads(shown.output)}
    assert set(walk(cli)) <= set(entries)
    assert [name for name, entry in entries.items() if not entry["does"]] == []

    shown = CliRunner().invoke(cli, ["commands"])
    assert shown.exit_code == 0 and "fav add" in shown.output and entries["fav list"]["does"] in shown.output
