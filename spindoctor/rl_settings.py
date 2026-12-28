"""Damage in RocketLauncher's main settings file, and a good copy to restore.

``Settings\\RocketLauncher.ini`` applies to every system, so damage to it stops
every launch.  On a real cabinet a copy of RocketLauncher's play statistics
ended up at the top of it, run into the first header
(``10_Time_Played=33[Settings]``).  RocketLauncher no longer found
``[Settings]``, added a new one with its defaults at the end of the file, and
so took RocketLauncherUI for the front end: every launch from HyperSpin then
stopped on a missing ``RocketLauncherUI\\Databases\\<System>\\<System>.xml``.

Rebuilding a shortcut wheel keeps a copy of the file while it is in order
(:func:`keep_good_copy`); ``rl-settings --restore`` puts it back.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Optional

from ._text import read_windows_text
from ._utils import atomic_write_bytes, unique_path
from .config import CONFIG_DIR
from .rocketlauncher import _ini_section_name, read_pclauncher_section

COPIES_DIR = CONFIG_DIR / "rocketlauncher-settings"

# The sections RocketLauncher 1.2 keeps in this file.  Only these count as a
# header run into a value: Last_Rom may well end in a tag such as "[b1]".
_SECTIONS = (
    "Settings", "Logging", "Navigation", "7z", "Fade", "MultiGame", "Pause",
    "Virtual Drive", "CPWizard", "Keymapper", "VJoy", "BetaBrite", "LEDBlinky",
    "Rotate", "Broadcast", "DxWnd", "Ultimarc", "Keyboard Encoder", "DemulShooter",
)
_RUN_IN_HEADER = re.compile(
    r"^\s*[^;#\[\s=][^=]*=.*\[(" + "|".join(map(re.escape, _SECTIONS)) + r")\]\s*$",
    re.IGNORECASE)
_STATISTICS = re.compile(r"^(Last_Played_Games|Top_?Ten_.+)$", re.IGNORECASE)


class Problems(NamedTuple):
    damage: "list[str]"         # the file itself is broken
    front_end: str = ""         # it names a front end that isn't HyperSpin

    def __bool__(self) -> bool:
        return bool(self.damage or self.front_end)

    def lines(self) -> "list[str]":
        return self.damage + ([self.front_end] if self.front_end else [])


def settings_path(rocketlauncher_dir) -> Path:
    return Path(rocketlauncher_dir) / "Settings" / "RocketLauncher.ini"


def good_copy_path(rocketlauncher_dir) -> Path:
    """Where the good copy is kept: one folder per RocketLauncher folder, so
    one cabinet's settings are never restored over another's."""
    key = os.path.normcase(os.path.abspath(str(rocketlauncher_dir)))
    return COPIES_DIR / hashlib.sha1(key.encode("utf-8")).hexdigest()[:12] / "RocketLauncher.ini"


def _section_names(text: str) -> "list[str]":
    return [name for name in map(_ini_section_name, text.splitlines()) if name is not None]


def find_problems(text: str, *, hyperspin: bool, good_text: str = "") -> Problems:
    """What is wrong with the *text* of ``RocketLauncher.ini``.

    *hyperspin*: this cabinet uses HyperSpin, so RocketLauncherUI is the wrong
    front end.  *good_text*: the saved good copy; a section it has and *text*
    lacks means the file was cut short.
    """
    damage: "list[str]" = []
    for number, line in enumerate(text.splitlines(), 1):
        m = _RUN_IN_HEADER.match(line)
        if m:
            damage.append(f"line {number}: [{m.group(1)}] is run into the line before it, "
                          "so RocketLauncher can't find that section")
    names = _section_names(text)
    lowered = [name.lower() for name in names]
    if any(_STATISTICS.match(name) for name in names):
        damage.append("play statistics were written into it")
    if "settings" not in lowered:
        damage.append("it has no [Settings] section")
    repeated = sorted({n for n in names if n and lowered.count(n.lower()) > 1}, key=str.lower)
    if repeated:
        damage.append("section there twice: " + ", ".join(f"[{n}]" for n in repeated))
    if good_text:
        lost = [n for n in _section_names(good_text) if n.lower() not in lowered]
        if lost:
            damage.append("sections missing that the good copy has: "
                          + ", ".join(f"[{n}]" for n in lost))
    front_end = ""
    plugin = (read_pclauncher_section(text, "Settings") or {}).get("default_plugin", "")
    if hyperspin and plugin.lower() == "rocketlauncherui":
        front_end = ("Default_Plugin=RocketLauncherUI: games started from HyperSpin stop on a "
                     "missing RocketLauncherUI database")
    return Problems(damage, front_end)


def _good_text(rocketlauncher_dir) -> str:
    try:
        return read_windows_text(good_copy_path(rocketlauncher_dir))
    except OSError:
        return ""


def check(config) -> Problems:
    """:func:`find_problems` for the configured cabinet.  Raises ``OSError``
    when the file can't be read."""
    rl_dir = config.rocketlauncher_dir
    return find_problems(read_windows_text(settings_path(rl_dir)),
                         hyperspin=bool(config.hyperspin_dir), good_text=_good_text(rl_dir))


def keep_good_copy(config) -> Problems:
    """Save a copy of the file if it is in order; returns what is wrong if not.

    A damaged file never replaces the good copy.  Raises ``OSError``.
    """
    problems = check(config)
    if not problems:
        data = settings_path(config.rocketlauncher_dir).read_bytes()
        copy = good_copy_path(config.rocketlauncher_dir)
        if not copy.exists() or copy.read_bytes() != data:
            copy.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(copy, data)
    return problems


def restore(config) -> Optional[Path]:
    """Put the good copy back.  The file it replaces is kept beside the good
    copy, and its path returned (None when there was no file).  Raises
    ``OSError``, also when no good copy was saved."""
    copy = good_copy_path(config.rocketlauncher_dir)
    data = copy.read_bytes()
    target = settings_path(config.rocketlauncher_dir)
    kept = None
    if target.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        kept = unique_path(copy.with_name(f"RocketLauncher.replaced-{stamp}.ini"))
        atomic_write_bytes(kept, target.read_bytes())
    atomic_write_bytes(target, data)
    return kept
