"""What a check found, in the lines its output ends with.

``doctor`` and ``audit`` close with the problems in numbers, and every check
lists what needs attention: each problem, and the page and button of the app
that fix it. The GUI reads that list back from the output. Exit codes can't tell:
an audit that finds 200 games without a ROM has done its work, so it ends
with 0.
"""
from __future__ import annotations

import re
from typing import Iterable, NamedTuple, Optional, Sequence

PROBLEMS = "Problems: "
MINOR = "Could be better: "
CLEAN = "No problems found."

NEEDS_ATTENTION = "Needs attention:"
_MARKS = {False: "  ✗ ", True: "  ⚠ "}
_FIX = "      Fix: "
_ARROW = " → "
_BY_HAND = "      By hand: "
COMMAND_PAGE = "Run a command"      # for what has no button


class Finding(NamedTuple):
    """One problem, and where it is fixed: the *button* (or box) on *page*, or
    the step *by_hand* when the app has none."""
    problem: str
    page: str = ""
    button: str = ""
    by_hand: str = ""
    minor: bool = False     # nothing stops working


# The page and button that do what a command does. The first that fits counts.
_BUTTONS = (
    ("config set screenscraper_", "Setup", "Download accounts"),
    ("config set roms_dir", "Setup", "ROMs folder"),
    ("config set hyperspin_dir", "Setup", "HyperSpin folder"),
    ("config set rocketlauncher_dir", "Setup", "RocketLauncher folder"),
    ("config set emulators_dir", "Setup", "Emulators folder"),
    ("config set", "Setup", "More folders"),
    ("config system set", "Systems", "Settings for the system"),
    ("doctor --apply", "Diagnostics", "Make safe repairs"),
    ("rl-settings --restore", "Diagnostics", "Restore RocketLauncher settings"),
    ("play-times", "Diagnostics", "Fix lost play times"),
    ("check-videos", "Diagnostics", "Fix videos"),
    ("find-misplaced", "Diagnostics", "Move misplaced games"),
    ("mainmenu add", "Systems", "Put on menu"),
    ("add-system", "Systems", "New system…"),
    ("add-pc-system", "Systems", "New system…"),
    ("theme-fill", "Metadata & Media", "Themes"),
    ("fetch-", "Metadata & Media", "Get what's missing"),
    ("update-db", "Metadata & Media", "Get what's missing"),
    ("find-orphan-media", "Maintenance", "Find leftover art and videos…"),
    ("install-tools", "Cabinet Tools", "Install checked"),
    ("uninstall-tools", "Cabinet Tools", "Uninstall checked"),
    ("introvideo add", "Intro Video", "Add videos"),
    ("introvideo swap", "Intro Video", "Play this next"),
    ("introvideo convert", "Intro Video", "Convert videos"),
    ("introvideo install-autorun", "Intro Video", "New intro after each login"),
    ("introvideo remove", "Intro Video", "Disable"),
    ("ledblinky generate", "LEDBlinky", "Set colors"),
    ("ledblinky colors", "LEDBlinky", "Color names and brightness"),
    ("ledblinky", "LEDBlinky", "Repairs"),
    ("lightgun configure", "Lightgun", "Configure system"),
)
_COMMAND = re.compile(r"(?<![\w\\/.-])spindoctor ([a-z][^;)\n]*)")


def fix_for(fix: Optional[str]) -> dict:
    """Where the app does what *fix* says: the ``page`` and ``button`` of a
    :class:`Finding` for a ``spindoctor`` command in it, else the text as ``by_hand``."""
    commands = [match.group(1).strip() for match in _COMMAND.finditer(fix or "")]
    if "doctor --apply" in (fix or ""):     # does it with one button, whatever else would
        commands.insert(0, "doctor --apply")
    for command in commands:
        for start, page, button in _BUTTONS:
            if command.startswith(start):
                return {"page": page, "button": button}
    if commands:
        return {"page": COMMAND_PAGE, "button": re.split(r"\s{2,}", commands[0])[0]}
    return {"by_hand": " ".join((fix or "").split())}


def named(names: Sequence[str], most: int = 3) -> str:
    """``NES, SNES, and MAME``, or the first *most* and how many more."""
    names = list(dict.fromkeys(names))
    if len(names) > most + 1:
        return f"{', '.join(names[:most])}, and {len(names) - most} more"
    if len(names) < 3:
        return " and ".join(names)
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def per_system(counts: dict, one: str, many: str, **where) -> "list[Finding]":
    """One finding for *counts* (``system: number``), with the systems named, largest
    number first. None when every number is 0."""
    found = sorted((-number, system) for system, number in counts.items() if number)
    if not found:
        return []
    total = -sum(number for number, _system in found)
    names = named([f"{system} {-number}" for number, system in found]) if len(found) > 1 else found[0][1]
    return [Finding(f"{count(total, one, many)}: {names}", **where)]


def attention_lines(findings: Iterable[Finding]) -> "list[str]":
    """The list a check ends with, problems first. Empty without *findings*."""
    lines = []
    for finding in sorted(findings, key=lambda f: f.minor):
        lines.append(_MARKS[finding.minor] + " ".join(finding.problem.split()))
        if finding.page:
            lines.append(_FIX + finding.page + _ARROW + finding.button)
        elif finding.by_hand:
            lines.append(_BY_HAND + finding.by_hand)
    return [NEEDS_ATTENTION] + lines if lines else []


def read_attention(output: str) -> "list[Finding]":
    """The findings of the last list in *output* (:func:`attention_lines`)."""
    lines = output.splitlines()
    starts = [n for n, line in enumerate(lines) if line.rstrip() == NEEDS_ATTENTION]
    found: "list[Finding]" = []
    for line in lines[starts[-1] + 1:] if starts else ():
        minor = next((m for m, mark in _MARKS.items() if line.startswith(mark)), None)
        if minor is not None:
            found.append(Finding(line[len(_MARKS[minor]):].rstrip(), minor=minor))
        elif found and line.startswith(_FIX):
            page, _arrow, button = line[len(_FIX):].rstrip().partition(_ARROW)
            found[-1] = found[-1]._replace(page=page, button=button)
        elif found and line.startswith(_BY_HAND):
            found[-1] = found[-1]._replace(by_hand=line[len(_BY_HAND):].rstrip())
        else:
            break
    return found


def count(number: int, one: str, many: str) -> str:
    """``1 game has no ROM``, ``2 games have no ROM``, or "" for 0."""
    return f"{number} {one if number == 1 else many}" if number else ""


def closing_lines(problems: Iterable[str], minor: Iterable[str] = ()) -> list[str]:
    """*problems* stop something from working; *minor* ones don't. Empty texts are left out."""
    found = [(PROBLEMS, [p for p in problems if p]), (MINOR, [m for m in minor if m])]
    return [f"{start}{', '.join(texts)}." for start, texts in found if texts] or [CLEAN]


def audit_findings(results: Sequence, unreadable: int = 0) -> tuple[list[str], list[str]]:
    """What ``audit`` found in all its *results*, with *unreadable* wheels left out."""
    def total(what: str) -> int:
        return sum(len(getattr(result, what)) for result in results)

    games = sum(result.total_roms + result.total_db_entries for result in results)
    return [
        "" if games else "there are no games",
        count(total("db_only"), "game has no ROM", "games have no ROM"),
        count(unreadable, "wheel wasn't checked", "wheels weren't checked"),
    ], [
        count(total("roms_only"), "ROM isn't on its wheel", "ROMs aren't on their wheel"),
        count(total("missing_metadata_entries"), "game has incomplete info", "games have incomplete info"),
        count(total("missing_media_entries"), "game misses pictures, videos, or sounds",
              "games miss pictures, videos, or sounds"),
    ]


def audit_attention(results: Sequence, unreadable: int = 0) -> "list[Finding]":
    """Where to fix what ``audit`` found in *results*, a line for each kind."""
    def counts(what: str) -> dict:
        return {result.system_name: len(getattr(result, what)) for result in results}

    get = {"page": "Metadata & Media", "button": "Get what's missing", "minor": True}
    found = []
    if not any(result.total_roms or result.total_db_entries for result in results):
        found.append(Finding("There are no games", "Setup", "ROMs folder"))
    found += per_system(counts("db_only"), "game has no ROM", "games have no ROM",
                        page="Metadata & Media", button="Remove games with no ROM")
    found += skipped_wheels(unreadable)
    found += per_system(counts("roms_only"), "ROM isn't on its wheel", "ROMs aren't on their wheel", **get)
    found += per_system(counts("missing_metadata_entries"), "game has incomplete info",
                        "games have incomplete info", **get)
    found += per_system(counts("missing_media_entries"), "game misses pictures, videos, or sounds",
                        "games miss pictures, videos, or sounds", **get)
    return found


def skipped_wheels(number: int) -> "list[Finding]":
    """For wheels left out because their database can't be read."""
    if not number:
        return []
    return [Finding(f"{count(number, 'wheel', 'wheels')} not checked: the database can't be read",
                    "Backup & Restore", "Put this copy back")]


# What the folders are called on Setup.
_SETTING_NAMES = {
    "roms_dir": "ROMs folder", "hyperspin_dir": "HyperSpin folder", "rocketlauncher_dir": "RocketLauncher folder",
    "emulators_dir": "Emulators folder", "ledblinky_dir": "LEDBlinky folder", "mame_executable": "MAME",
}


def health_attention(checks: Sequence) -> "list[Finding]":
    """Where to fix what ``doctor`` found in *checks* (``health.Check``). Wheels
    with the same problem and the same button share a line."""
    found: "list[tuple]" = []       # (path of names, check, fix)

    def visit(check, path, fix, status) -> bool:
        path, fix = path + [_SETTING_NAMES.get(check.name, check.name)], check.fix or fix
        inside = [visit(child, path, fix, status) for child in check.children]
        if any(inside) or check.status.value != status:
            return any(inside)
        found.append((path, check, fix))
        return True

    groups: dict = {}
    for status in ("fail", "warn"):
        for check in checks:
            visit(check, [], None, status)
        for path, check, fix in found:
            where = fix_for(fix)
            if not fix and path[0] in ("Paths", "External binaries"):
                button = path[-1] if path[-1].endswith("folder") and path[-1] != "LEDBlinky folder" else "More folders"
                where = {"page": "Setup", "button": button}
            # A step by hand names its own files, so only buttons are shared.
            same = (path[0], path[2:], tuple(where.values())) if where.get("page") else (path, check.detail)
            groups.setdefault(repr((status, same)), []).append((path, check, where, status == "warn"))
        found.clear()

    out = []
    for group in groups.values():
        path, check, where, minor = group[0]
        # "Wheel wiring" and "ROM paths" are only headings of the wheels in them.
        name = ", ".join(path[1:] or path)
        if len(group) > 1:
            what = ", ".join(path[2:] or path[:1])
            out.append(Finding(f"{what}: {named([p[1] for p, *_rest in group])}", minor=minor, **where))
        else:
            out.append(Finding(f"{name}: {check.detail}" if check.detail else name, minor=minor, **where))
    return out
