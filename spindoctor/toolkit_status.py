"""Where each SpinDoctor cabinet tool is installed, as the GUI's checklist shows it.

Read-only.  A wheel tool is on a wheel when that wheel's database has its
entry and its ``.bat`` is in the folder ``install-tools --add-to-system``
writes to; a startup tool starts with HyperSpin when the ``[Startup]`` list
of HyperSpin's Startup Script runs its ``.bat``.  ``doctor`` checks whether
the ``.bat`` files still find SpinDoctor; this only says where they are.
"""
from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Optional

from . import toolkit_helpers as th

NOT_INSTALLED = "not installed"


def wheel_folder(wheel: str, rl_dir: Path) -> Path:
    """The folder ``install-tools --add-to-system <wheel>`` writes to.

    The first ``Rom_Path`` entry of ``Settings/<wheel>/Emulators.ini`` (a
    relative one from *rl_dir*), the folder PCLauncher already looks in;
    ``Modules/PCLauncher/<wheel>`` for a wheel with no such file.
    """
    emulators_ini = rl_dir / "Settings" / wheel / "Emulators.ini"
    if emulators_ini.exists():
        try:
            with emulators_ini.open(encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    stripped = raw.strip()
                    if stripped.lower().startswith("rom_path="):
                        val = stripped[len("rom_path="):]
                        # Rom_Path may be pipe-separated; use the first entry.
                        first = val.split("|")[0].strip()
                        if first:
                            p = Path(first)
                            if not p.is_absolute():
                                p = (rl_dir / p).resolve()
                            return p
        except OSError:
            pass
    return rl_dir / "Modules" / "PCLauncher" / wheel


def tools_menu_folder(config) -> Optional[Path]:
    """The folder ``install-tools`` writes to without ``--add-to-system`` or
    ``--output-dir``; None while ``rocketlauncher_dir`` is unset."""
    rl = (getattr(config, "rocketlauncher_dir", "") or "").strip()
    return Path(rl) / "Modules" / "HyperLaunch" / "Tools" / "spindoctor" if rl else None


def _wheel_entries(config, wheel: str) -> "Optional[set[str]]":
    """The entry names on *wheel*, or None when its database can't be read."""
    from .database import HyperspinDatabase

    if not (getattr(config, "hyperspin_dir", "") or "").strip():
        return None
    db_path = config.databases_dir / wheel / f"{wheel}.xml"
    if not db_path.is_file():
        return None
    db = HyperspinDatabase(wheel, db_path)
    db.load()
    return set(db.games())


def _startup_targets(config) -> "Optional[set[str]]":
    """The ``.bat`` names the Startup Script starts (folded), or None when
    HyperSpin has no Startup Script SpinDoctor can read."""
    from . import startup_script as ss
    from ._text import read_editable_text

    script = ss.find(getattr(config, "hyperspin_dir", "") or "")
    if script.path is None:
        return None
    return {PureWindowsPath(e.target.strip().strip('"')).name.casefold()
            for e in ss.entries(read_editable_text(script.path)) if e.target}


def _is_file(folder: Optional[Path], name: str) -> bool:
    try:
        return folder is not None and (folder / name).is_file()
    except OSError:
        return False


def statuses(config, wheel: str, menu_folder: Optional[Path] = None) -> "dict[str, str]":
    """``{helper.key: where it is}`` for every helper, in a few plain words.

    *wheel* is the wheel the checklist installs into (blank: none picked);
    *menu_folder* the Tools-menu folder, by default the one ``install-tools``
    writes to.  Never raises: a file that can't be read gives "couldn't check".
    """
    wheel = (wheel or "").strip()
    rl = (getattr(config, "rocketlauncher_dir", "") or "").strip()
    menu = menu_folder if menu_folder is not None else tools_menu_folder(config)
    folder = wheel_folder(wheel, Path(rl)) if wheel and rl else None
    problem = ""
    entries: "Optional[set[str]]" = None
    if wheel:
        try:
            entries = _wheel_entries(config, wheel)
        except Exception as exc:  # noqa: BLE001 - a broken database is a status, not a crash
            problem = f"couldn't read the {wheel} wheel: {exc}"
    startup: "Optional[set[str]]" = None
    startup_problem = ""
    try:
        startup = _startup_targets(config)
    except Exception as exc:  # noqa: BLE001 - as above
        startup_problem = f"couldn't read HyperSpin's Startup Script: {exc}"

    out: "dict[str, str]" = {}
    for h in th.HELPERS:
        bat = f"{h.name}.bat"
        in_menu = _is_file(menu, bat)
        if h.startup:
            if startup is not None and bat.casefold() in startup:
                out[h.key] = "starts with HyperSpin"
            elif startup_problem:
                out[h.key] = startup_problem
            elif in_menu:
                out[h.key] = "files only: not started with HyperSpin"
            else:
                out[h.key] = NOT_INSTALLED
            continue
        places = []
        if problem:
            places.append(problem)
        elif entries is not None and h.name in entries:
            places.append(f"on the {wheel} wheel" if _is_file(folder, bat)
                          else f"on the {wheel} wheel, but its .bat file is missing")
        elif _is_file(folder, bat):
            places.append(f"files only: not on the {wheel} wheel")
        if in_menu and folder != menu:
            places.append("in the Tools menu folder")
        out[h.key] = "; ".join(places) or NOT_INSTALLED
    return out
