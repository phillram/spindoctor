"""Every command with what it does and what it takes, read from Click itself.

``spindoctor commands`` prints it, and the GUI's Console page is filled from its
``--json``, so a new command shows up in both by itself.
"""
from __future__ import annotations

import inspect
import re
from typing import Dict, List, Sequence

import click


def _paragraphs(text: str) -> List[str]:
    """A help text's paragraphs. Each is one line, except those marked ``\\b``,
    which keep the lines they have."""
    found = []
    for block in re.split(r"\n\s*\n", inspect.cleandoc((text or "").split("\f")[0]).replace("``", "")):
        lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        as_written = any(line.strip() == "\b" for line in lines)
        lines = [line for line in lines if line.strip() != "\b"]
        if lines:
            found.append("\n".join(lines) if as_written else " ".join(" ".join(lines).split()))
    return found


def _first_sentence(text: str) -> str:
    first = " ".join(text.split())
    return re.split(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)\s+(?=[A-Z])", first)[0]


def _option(option: click.Option) -> dict:
    takes = ""
    if not option.is_flag and not option.count:
        takes = option.metavar or (
            "|".join(str(choice) for choice in option.type.choices) if isinstance(option.type, click.Choice)
            else option.type.name.upper())
    return {
        "names": list(option.opts),
        "off": list(option.secondary_opts),     # such as --no-main-menu
        "takes": takes,
        "required": bool(option.required),
        "help": " ".join((option.help or "").split()),
    }


def _entry(path: Sequence[str], command: click.Command, about: str) -> dict:
    paragraphs = _paragraphs(command.help or "")
    return {
        "command": " ".join(path),
        "does": _first_sentence(paragraphs[0]) if paragraphs else "",
        "about": about,
        "help": paragraphs,
        "arguments": [{"name": argument.human_readable_name.upper(), "required": bool(argument.required)}
                      for argument in command.params if isinstance(argument, click.Argument)],
        "options": [_option(option) for option in command.params
                    if isinstance(option, click.Option) and not option.hidden],
    }


def describe(root: click.Group) -> List[Dict]:
    """Every command below *root* that isn't hidden, by name.

    ``about`` is what the groups a command belongs to are for, so a search finds
    ``mainmenu up`` by "main menu" too. A group that also runs by itself, such as
    ``stats-report``, is in the list as well.
    """
    found: List[Dict] = []

    def walk(group: click.Group, path: List[str], about: str) -> None:
        for name in sorted(group.commands):
            command = group.commands[name]
            if command.hidden:
                continue
            here = path + [name]
            if not isinstance(command, click.Group):
                found.append(_entry(here, command, about))
                continue
            if command.invoke_without_command:
                found.append(_entry(here, command, about))
            paragraphs = _paragraphs(command.help or "")
            walk(command, here, " ".join(filter(None, [about, paragraphs[0] if paragraphs else ""])))

    walk(root, [], "")
    return found
