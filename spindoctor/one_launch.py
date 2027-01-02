"""Start a shortcut wheel's games with one RocketLauncher instead of two.

A game on Favorites, Recently Played or Most Played used to start through
PCLauncher, which ran a second RocketLauncher under the game's own system.
RocketLauncher can do that itself: a ``System=`` in the wheel's ``Games.ini``
makes it carry on as if the game had been started from that system.  It
switches before it opens any other settings file, so ROM folders, emulator,
module, key profile, User Functions, disc menus and statistics are all the
source system's.

Two things don't carry over, both read from RocketLauncher 1.2.0.1's script:

* the name: the game is looked up under the name on the wheel, so a game
  renamed there because two systems share a name can't switch;
* the source system's own ``Games.ini``: it is not read after the switch, so
  a game's ``Emulator=`` / ``System=`` there is copied into the wheel's section.

Games that can't switch get no section and keep the PCLauncher way, whose
files are still written for every game.  SpinDoctor's sections sit between
two marker comments and are replaced on each rebuild.  Everything outside them
is the user's and wins: ``[Game]`` with a blank ``System=`` keeps two launches.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterable, NamedTuple, Optional

from ._text import read_editable_text, read_windows_text, write_windows_text

BEGIN = "; >>> SpinDoctor one-launch games: rewritten at each rebuild, put your own sections outside >>>"
END = "; <<< SpinDoctor one-launch games <<<"


class Override(NamedTuple):
    """A game's section in ``Games.ini``."""
    emulator: str = ""
    system: str = ""


class OneLaunchResult(NamedTuple):
    one: int = 0            # games that start with one RocketLauncher
    two: int = 0            # games that still go through PCLauncher
    warnings: tuple = ()


def parse_overrides(text: str) -> dict[str, Override]:
    """``{lower-cased game: Override}`` as RocketLauncher itself parses ``Games.ini``.

    It differs from the Windows rules other SpinDoctor readers follow: a
    header's name ends at its first ``]``, a line with ``=`` is never a header,
    a repeated section is ignored whole, and ``;`` ends a value.
    """
    found: dict[str, dict[str, str]] = {}
    current: Optional[dict[str, str]] = None
    for line in text.replace("\r", "").split("\n"):
        if line.lstrip().startswith(";"):
            continue
        if "=" in line:
            if current is not None:
                key, value = line.split("=", 1)
                current.setdefault(key.strip().lower(), value.split(";", 1)[0].strip())
        elif "[" in line and "]" in line:
            name = line[line.index("[") + 1:line.index("]")].lower()
            current = None if name in found else found.setdefault(name, {})
    return {name: Override(keys.get("emulator", ""), keys.get("system", ""))
            for name, keys in found.items()}


def _strip_block(text: str) -> str:
    """*text* without SpinDoctor's sections.  A marker that lost its partner
    is left alone, so a damaged block never takes the user's sections along."""
    out: list[str] = []
    begin: Optional[int] = None
    for line in text.splitlines(keepends=True):
        out.append(line)
        if line.strip() == BEGIN:
            begin = len(out) - 1
        elif line.strip() == END and begin is not None:
            del out[begin:]
            begin = None
            # The blank line that set the block apart.
            if out and not out[-1].strip():
                out.pop()
    return "".join(out)


def _add_block(kept: str, lines: Iterable[str], newline: str) -> str:
    """*kept*, the text outside SpinDoctor's sections, with *lines* set apart at its end."""
    if kept and not kept.endswith(("\n", "\r")):
        kept += newline
    if kept.strip():
        kept += newline
    return kept + newline.join(lines) + newline


def games_ini(rocketlauncher_dir: Path, system: str) -> Path:
    return rocketlauncher_dir / "Settings" / system / "Games.ini"


def _newline(text: str) -> str:
    return "\n" if "\n" in text and "\r\n" not in text else "\r\n"


def _writable_name(name: str) -> bool:
    """Whether RocketLauncher finds ``[name]`` again.  It is an ANSI program and
    SpinDoctor can't know the code page a non-ASCII name reaches it in."""
    return name.isascii() and name == name.strip() and not any(c in name for c in "]=\r\n")


def _usable_value(value: str) -> bool:
    return value.isascii() and not any(c in value for c in ";\r\n")


class _Sources:
    """The source systems' settings, each file read once per rebuild."""

    def __init__(self, rocketlauncher_dir: Path):
        self.rl_dir = rocketlauncher_dir
        self._overrides: dict[str, dict[str, Override]] = {}
        self._ini_cache: dict = {}

    def override(self, system: str, game: str) -> Override:
        key = system.lower()
        if key not in self._overrides:
            try:
                text = read_windows_text(games_ini(self.rl_dir, system))
            except FileNotFoundError:
                text = ""
            self._overrides[key] = parse_overrides(text)
        return self._overrides[key].get(game.lower(), Override())

    def has_settings(self, system: str) -> bool:
        """Whether RocketLauncher finds a ``Default_Emulator``; without one it
        stops, even for a game whose ``Emulator=`` names another."""
        from .rocketlauncher import _cached_rl_ini

        ini = self.rl_dir / "Settings" / system / "Emulators.ini"
        return bool(_cached_rl_ini(ini, self._ini_cache).get("roms", {}).get("default_emulator"))

    def resolve(self, system: str, game: str) -> Override:
        """The emulator and system *game* gets when started from *system*'s own
        wheel.  RocketLauncher follows ``System=`` once, never a chain."""
        own = self.override(system, game)
        return Override(own.emulator, own.system or system)


def write_one_launch_sections(
    target_system: str,
    entries: Iterable[tuple[str, str, str]],
    rocketlauncher_dir: Path,
) -> OneLaunchResult:
    """Rewrite SpinDoctor's sections in *target_system*'s ``Games.ini``.

    *entries* are the ``(target_name, source_system, source_rom)`` tuples
    :func:`~spindoctor.rocketlauncher.write_pclauncher_system_ini` takes.  The
    file is left alone when nothing changes, and never created for no games.
    Raises ``OSError`` or ``UnicodeError`` when a file can't be read or written.
    """
    path = games_ini(rocketlauncher_dir, target_system)
    old = read_editable_text(path) if path.exists() else ""
    kept = _strip_block(old)
    users = parse_overrides(kept)
    sources = _Sources(rocketlauncher_dir)

    one = two = 0
    warnings: list[str] = []
    sections: list[list[str]] = []
    for name, system, rom in entries:
        mine = users.get(name.lower())
        if mine is not None:
            if mine.system and mine.system.lower() != target_system.lower():
                one += 1
                wanted = sources.resolve(system, rom).system
                if mine.system.lower() not in (wanted.lower(), system.lower()):
                    warnings.append(f"your [{name}] section in {path} starts it from {mine.system}, "
                                    f"but this game is from {system}")
            else:
                two += 1
            continue
        found = sources.resolve(system, rom)
        if (name != rom or not _writable_name(name)
                or not _usable_value(found.emulator) or not _usable_value(found.system)
                or found.system.lower() == target_system.lower()
                or not sources.has_settings(found.system)):
            two += 1
            continue
        one += 1
        lines = [f"[{name}]"]
        if found.emulator:
            lines.append(f"Emulator={found.emulator}")
        sections.append(lines + [f"System={found.system}"])

    newline = _newline(kept)
    new = kept
    if sections:
        new = _add_block(kept, [BEGIN, *(line for s in sections for line in s), END], newline)
    if new != old:
        write_windows_text(path, new)
    return OneLaunchResult(one, two, tuple(warnings))


def remove_one_launch_sections(target_system: str, rocketlauncher_dir: Path) -> bool:
    """Take SpinDoctor's sections out of the wheel's ``Games.ini``; True when
    there were any.  The user's own sections and the file itself stay."""
    path = games_ini(rocketlauncher_dir, target_system)
    if not path.exists():
        return False
    old = read_editable_text(path)
    new = _strip_block(old)
    if new == old:
        return False
    write_windows_text(path, new)
    return True


def has_one_launch_sections(target_system: str, rocketlauncher_dir: Path) -> bool:
    """Whether the wheel's ``Games.ini`` has SpinDoctor's sections; True as well
    when it can't be read, so a backup that needs it says so."""
    path = games_ini(rocketlauncher_dir, target_system)
    if not path.exists():
        return False
    try:
        text = read_editable_text(path)
    except (OSError, UnicodeError):
        return True
    return _strip_block(text) != text


def restore_one_launch_sections(saved: Path, path: Path) -> None:
    """Put SpinDoctor's sections in *saved*, an earlier copy of ``Games.ini``,
    back into *path*. Everything outside them stays as it is now."""
    lines = read_editable_text(saved).splitlines()
    marks = [line.strip() for line in lines]
    if END not in marks or BEGIN not in marks[:marks.index(END)]:
        return
    end = marks.index(END)
    begin = end - 1 - marks[:end][::-1].index(BEGIN)
    old = read_editable_text(path)
    kept = _strip_block(old)
    new = _add_block(kept, lines[begin:end + 1], _newline(kept))
    if new != old:
        write_windows_text(path, new)


def update_wheel(target_system: str, entries: Iterable[tuple[str, str, str]],
                 rocketlauncher_dir: Path) -> list[str]:
    """:func:`write_one_launch_sections` for a wheel rebuild: says what it did
    and returns errors instead of raising, as the games still start the old way."""
    try:
        result = write_one_launch_sections(target_system, entries, rocketlauncher_dir)
    except (OSError, UnicodeError) as e:
        return [f"one-launch sections for {target_system}: {e}"]
    print(f"[{target_system}] {result.one} game(s) start with one RocketLauncher, "
          f"{result.two} with two.", flush=True)
    for warning in result.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    return []
