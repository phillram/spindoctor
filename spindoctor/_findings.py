"""The closing lines of a check: what it found, in words and numbers.

``doctor`` and ``audit`` print them, and the GUI's Preflight check reads them
back from their output. Their exit codes can't tell: an audit that finds 200
games without a ROM has done its work, so it ends with 0.
"""
from __future__ import annotations

from typing import Iterable, Optional, Sequence

PROBLEMS = "Problems: "
MINOR = "Could be better: "
CLEAN = "No problems found."


def count(number: int, one: str, many: str) -> str:
    """``1 game has no ROM``, ``2 games have no ROM``, or "" for 0."""
    return f"{number} {one if number == 1 else many}" if number else ""


def closing_lines(problems: Iterable[str], minor: Iterable[str] = ()) -> list[str]:
    """*problems* stop something from working; *minor* ones don't. Empty texts are left out."""
    found = [(PROBLEMS, [p for p in problems if p]), (MINOR, [m for m in minor if m])]
    return [f"{start}{', '.join(texts)}." for start, texts in found if texts] or [CLEAN]


def read_back(output: str) -> Optional[tuple[str, str]]:
    """The problems and the minor findings a check's *output* ends with, each
    "" for none. None when it doesn't say."""
    lines = output.splitlines()
    problems, minor = (next((line[len(start):].rstrip(" .") for line in reversed(lines)
                             if line.startswith(start)), "") for start in (PROBLEMS, MINOR))
    return (problems, minor) if problems or minor or CLEAN in lines else None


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
