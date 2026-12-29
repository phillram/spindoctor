"""The helpers `install-tools` can write, each one picked on its own.

A helper is a ``.bat`` file that runs one SpinDoctor command through the
install that wrote it.  `install-tools --tool <name>` writes the ones picked,
for HyperSpin's Tools menu or, with ``--add-to-system``, as entries on a
maintenance wheel such as Toolkit (the Idle Tour and the HyperSpin Watchdog
instead start with HyperSpin, from its Startup Script); `uninstall-tools --tool <name>` removes
them; the GUI shows the same list as a checklist and `doctor` checks the
files.  Nothing here touches the disk.
"""
from __future__ import annotations

import re
import sys
from typing import Callable, Iterable, NamedTuple, Optional, Sequence

from ._runtime import WORKER_FLAG, helper_exe_lines, windowless_exe


class Helper(NamedTuple):
    """One helper: its name is the ``.bat`` stem, the wheel entry and the
    PCLauncher section, so it must stay the same from release to release.

    A *startup* helper runs beside HyperSpin for as long as it is open, so
    it is never a wheel entry: install-tools adds it to HyperSpin's Startup
    Script instead (:mod:`spindoctor.startup_script`)."""

    name: str
    summary: str
    body: Callable[[], str]
    startup: bool = False

    @property
    def key(self) -> str:
        """What ``--tool`` takes: the name in lower case, hyphens for spaces."""
        return _normalize(self.name)


def _normalize(value: str) -> str:
    return re.sub(r"[\s_-]+", "-", value.strip().lower())


# The .bat bodies are built when they are written, not at import, so that
# ``sys.executable`` names the frozen GUI or CLI the user actually ran.

def _find_exe(exe: Callable[[], str] = lambda: sys.executable, *, hidden: bool = False) -> str:
    """Lines that find SpinDoctor; none on a source install (commands on PATH)."""
    return helper_exe_lines(exe(), hidden=hidden) if getattr(sys, "frozen", False) else ""


def _command(tool: str) -> str:
    """How a helper runs *tool*, after :func:`_find_exe`."""
    return f"%SPINDOCTOR_EXE% {WORKER_FLAG} {tool}" if getattr(sys, "frozen", False) else tool


def _refresh_one(tool: str, args: str, comment: str) -> Callable[[], str]:
    def body() -> str:
        return (
            "@echo off\r\n"
            f"REM {comment}\r\n"
            f"{_find_exe()}"
            f'start "" /B /WAIT {_command(tool)} {args}\r\n'
            "if errorlevel 1 pause\r\n"
            "exit\r\n"
        )
    return body


def _refresh_all() -> str:
    fav = _command("spindoctor-fav")
    recent = _command("spindoctor-recent")
    stats = _command("spindoctor-stats")
    return (
        "@echo off\r\n"
        "REM Refresh all three wheels. Pause on ANY step's failure so a\r\n"
        "REM silent fail-and-close doesn't hide which wheel didn't rebuild.\r\n"
        f"{_find_exe()}"
        f'start "" /B /WAIT {fav} rebuild --apply\r\n'
        "if errorlevel 1 (echo. & echo Favorites step failed. & pause & exit /b 1)\r\n"
        f'start "" /B /WAIT {recent} rebuild --apply\r\n'
        "if errorlevel 1 (echo. & echo Recently Played step failed. & pause & exit /b 1)\r\n"
        f'start "" /B /WAIT {stats} build-wheel --apply\r\n'
        "if errorlevel 1 (echo. & echo Most Played step failed. & pause & exit /b 1)\r\n"
    )


def _toolkit(command: str, comment: str) -> Callable[[], str]:
    """A helper that starts ``spindoctor toolkit <command>`` and returns at once.

    Not waited for: RocketLauncher ends and HyperSpin comes back while the
    command's own window takes the front.  Run by ``spindoctor.exe`` when it
    is there, even from ``spindoctor-cli.exe``: ``start`` would open a console
    window for the console EXE, in front of HyperSpin.
    """
    def body() -> str:
        return (
            "@echo off\r\n"
            f"REM {comment}\r\n"
            f"{_find_exe(windowless_exe)}"
            f'start "" {_command("spindoctor")} toolkit {command}\r\n'
            "exit\r\n"
        )
    return body


def _idle_tour() -> str:
    """Runs ``spindoctor toolkit idle-tour`` until HyperSpin closes.

    Not through ``start``: the Startup Script starts this ``.bat`` hidden, and
    a console EXE run straight from it shares that hidden console instead of
    opening a window over HyperSpin.
    """
    return (
        "@echo off\r\n"
        "REM Idle Tour: started with HyperSpin by its Startup Script; while HyperSpin's\r\n"
        "REM own idle mode runs, it opens random consoles and goes back to the main menu.\r\n"
        "REM Settings: Idle Tour settings.ini in this folder.\r\n"
        f"{_find_exe(hidden=True)}"
        f'{_command("spindoctor")} toolkit idle-tour --settings "%~dp0Idle Tour settings.ini"\r\n'
        "exit\r\n"
    )


def _hyperspin_watchdog() -> str:
    """Runs ``spindoctor toolkit hyperspin-watchdog`` until HyperSpin closes;
    straight from the hidden console, like :func:`_idle_tour`."""
    return (
        "@echo off\r\n"
        "REM HyperSpin Watchdog: started with HyperSpin by its Startup Script; restarts\r\n"
        "REM HyperSpin at a quiet moment before its memory runs out (white screen, gray \"!\").\r\n"
        "REM Settings: HyperSpin Watchdog settings.ini in this folder.\r\n"
        f"{_find_exe(hidden=True)}"
        f'{_command("spindoctor")} toolkit hyperspin-watchdog '
        '--settings "%~dp0HyperSpin Watchdog settings.ini"\r\n'
        "exit\r\n"
    )


#: Every helper, in the order lists show them.
HELPERS: tuple = (
    Helper("Refresh Favorites", "rebuild the Favorites wheel",
           _refresh_one("spindoctor-fav", "rebuild --apply",
                        "Regenerates the cross-system HyperSpin Favorites wheel.")),
    Helper("Refresh Recently Played", "rebuild the Recently Played wheel from RocketLauncher's statistics",
           _refresh_one("spindoctor-recent", "rebuild --apply",
                        "Regenerates the Recently Played wheel from RocketLauncher stats.")),
    Helper("Refresh Most Played", "rebuild the Most Played wheel from RocketLauncher's play time",
           _refresh_one("spindoctor-stats", "build-wheel --apply",
                        "Regenerates the Most Played wheel from RocketLauncher playtime.")),
    Helper("Refresh All", "rebuild all three wheels, stopping at the first that fails", _refresh_all),
    Helper("Shut Down Cabinet", "count down 5 seconds (Esc cancels), close HyperSpin, then shut Windows down",
           _toolkit("shutdown", "Shut Down Cabinet: a 5-second countdown (Esc cancels), "
                                "then HyperSpin closes and Windows shuts down.")),
    Helper("Restart Cabinet", "count down 5 seconds (Esc cancels), close HyperSpin, then restart Windows",
           _toolkit("restart", "Restart Cabinet: a 5-second countdown (Esc cancels), "
                               "then HyperSpin closes and Windows restarts.")),
    Helper("Exit To Windows", "count down 5 seconds (Esc cancels), close HyperSpin, then bring the taskbar back",
           _toolkit("exit-to-windows", "Exit To Windows: a 5-second countdown (Esc cancels), "
                                       "then HyperSpin closes and Explorer restarts so the taskbar returns.")),
    Helper("Restart Button Lights", "fix buttons that keep blinking or are frozen on one color "
                                    "(resets the LED boards and restarts LEDBlinky)",
           _toolkit("restart-button-lights", "Restart Button Lights: LEDBlinky is ended, the flash speeds "
                                             "are reset, and LEDBlinky starts again.")),
    Helper("Set Windows Resolution", "put Windows back to HyperSpin's resolution (Settings.ini [Resolution])",
           _toolkit("set-resolution", "Set Windows Resolution: back to HyperSpin's "
                                      "Settings.ini [Resolution] Width x Height.")),
    Helper("Idle Tour", "while HyperSpin's idle mode runs, open random consoles and go back to the "
                        "main menu (starts with HyperSpin)",
           _idle_tour, startup=True),
    Helper("HyperSpin Watchdog", "restart HyperSpin at a quiet moment before its memory runs out "
                                 "(starts with HyperSpin)",
           _hyperspin_watchdog, startup=True),
)

#: The helpers that can be wheel entries (and have wheel art), and the ones
#: HyperSpin's Startup Script starts.
WHEEL_HELPERS: tuple = tuple(h for h in HELPERS if not h.startup)
STARTUP_HELPERS: tuple = tuple(h for h in HELPERS if h.startup)

#: Names older versions wrote and this one never does, with the helper that
#: replaced each ("Refresh Both" became "Refresh All" in v2.4.27).  Removed
#: on sight by install-tools and uninstall-tools.
RENAMED: dict = {"Refresh Both": "Refresh All"}

#: Helpers another one took over: Restart Button Lights resets the flash
#: speeds too, so Reset Button Lights was dropped as a helper.  Its ``.bat``
#: files still work, so unlike a renamed one it goes only when the helper that
#: replaced it is installed or uninstalled.
MERGED: dict = {"Reset Button Lights": "Restart Button Lights"}
RENAMED.update(MERGED)
LEGACY_NAMES: tuple = tuple(RENAMED)

#: Every name install-tools has ever written: its .bat/.ini stems, wheel
#: entries and PCLauncher module INI sections.
ALL_NAMES: frozenset = frozenset(h.name for h in HELPERS) | frozenset(LEGACY_NAMES)


def replaced_by(names: Iterable[str]) -> "list[str]":
    """The old names to remove when the helpers *names* are installed: every
    renamed one, and a merged one only if its replacement is among them."""
    names = set(names)
    return [old for old, new in RENAMED.items() if old not in MERGED or new in names]


def merged_into(names: Iterable[str]) -> "list[Helper]":
    """The dropped helpers that one of *names* took over (for their wheel art)."""
    names = set(names)
    return [Helper(old, "", str) for old, new in MERGED.items() if new in names]


def find(value: str) -> Optional[Helper]:
    """The helper *value* names, by key or name, ignoring case; or None.

    A merged helper's old name finds the one that replaced it."""
    want = _normalize(value)
    want = next((_normalize(new) for old, new in MERGED.items() if _normalize(old) == want), want)
    return next((h for h in HELPERS if h.key == want), None)


def pick(values: Iterable[str]) -> "list[Helper]":
    """``--tool`` values (repeated and/or comma-separated) as helpers.

    Each helper once, in list order.  Raises ``ValueError`` naming every
    value that is not a helper.
    """
    wanted: set = set()
    unknown: list = []
    for value in values:
        for part in str(value).split(","):
            if not part.strip():
                continue
            helper = find(part)
            if helper is None:
                unknown.append(part.strip())
            else:
                wanted.add(helper.name)
    if unknown:
        raise ValueError(", ".join(unknown))
    return [h for h in HELPERS if h.name in wanted]


def tool_option(helpers: Sequence[Helper]) -> str:
    """The ``--tool`` option that picks *helpers*, for messages and fixes."""
    return "--tool " + ",".join(h.key for h in helpers)
