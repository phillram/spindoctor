"""Safety checks shared by synthetic-wheel builders and clear commands, and the
LEDBlinky refresh every rebuild runs."""
import sys
from pathlib import Path
from typing import Optional, Tuple

from ._utils import win_safe_folder


DEFAULT_SYNTHETIC_NAMES = frozenset({"Favorites", "Recently Played", "Most Played"})


def validate_target(config, name, sources=()):
    """Never interpret a wheel name as a path or overwrite a source system."""
    if not name or name != name.strip() or win_safe_folder(name) != name or name in (".", ".."):
        raise ValueError("Target system must be a non-empty, Windows-safe folder name.")
    if name.casefold() in {s.casefold() for s in sources}:
        raise ValueError(f"Target system is also a source system: {name}")
    if name.casefold() in {"main menu", "frontend"}:
        raise ValueError(f"Cannot replace HyperSpin's {name} system.")
    if config.roms_dir and (Path(config.roms_dir) / name).exists():
        raise ValueError(f"Target system has a source ROM folder: {name}")
    if config.hyperspin_dir and name not in DEFAULT_SYNTHETIC_NAMES:
        folder = config.databases_dir / name
        if (folder / f"{name}.xml").exists() and not (folder / ".spindoctor-synthetic").exists():
            # Real PC wheels also have PCLauncher directories. Their presence
            # is not evidence that SpinDoctor owns the database or its media.
            raise ValueError(f"Refusing to replace an existing non-synthetic database: {name}")


def mark_synthetic(config, name):
    (config.databases_dir / name / ".spindoctor-synthetic").touch()


def was_built(config, name):
    """Whether SpinDoctor has built the wheel *name* before. Clearing it leaves
    the marker; a wheel from before there was one still has its database."""
    folder = config.databases_dir / name
    return (folder / ".spindoctor-synthetic").exists() or (folder / f"{name}.xml").exists()


def synthetic_names(config):
    names = set(DEFAULT_SYNTHETIC_NAMES)
    if config.hyperspin_dir:
        names.update(p.parent.name for p in config.databases_dir.glob("*/.spindoctor-synthetic"))
    return names


def systems_with_games(config, systems):
    """*systems* without the Main Menu and the wheels SpinDoctor makes: what
    those list are wheels, tools, or games of the other systems."""
    made = {name.casefold() for name in (*synthetic_names(config), "Toolkit", "Main Menu")}
    return [s for s in systems if s.casefold() not in made]


def refresh_ledblinky_profiles(config, name, dry_run=False) -> Optional[Tuple[bool, str]]:
    """Copy each game's LEDBlinky profile to the rebuilt wheel *name*.

    LEDBlinky looks a game up under the wheel it was started from, so a game
    started from Favorites, Recently Played or Most Played lights nothing
    unless that wheel has its own profiles. Every applied rebuild runs it: the
    main CLI commands and the standalone ``spindoctor-fav`` / ``-recent`` /
    ``-stats`` tools, which the Refresh helpers and the GUI's auto-run task run.

    Returns ``None`` when LEDBlinky or RocketLauncher isn't configured, else
    ``(ok, message)``. A refresh that fails is a warning, never a failed rebuild.
    """
    if not (config.ledblinky_dir and config.rocketlauncher_dir):
        return None
    from xml.etree.ElementTree import ParseError

    from .ledblinky_profiles import sync_collection
    try:
        result = sync_collection(config, name, dry_run=dry_run)
    except (OSError, ValueError, ParseError) as exc:
        return False, f"LEDBlinky profiles not refreshed: {exc}"
    verb = "would refresh" if result.dry_run else "refreshed"
    return True, f"LEDBlinky: {verb} {result.groups_written} profile(s) for {name}."


def print_ledblinky_refresh(config, name) -> None:
    """:func:`refresh_ledblinky_profiles` for the standalone tools' plain output."""
    outcome = refresh_ledblinky_profiles(config, name)
    if outcome is None:
        return
    ok, message = outcome
    if ok:
        print(f"  {message}")
    else:
        print(f"WARNING: {message}", file=sys.stderr)
