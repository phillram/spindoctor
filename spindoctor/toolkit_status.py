"""Where each SpinDoctor cabinet tool is installed, as the GUI's checklist shows it.

Read-only.  A wheel tool is on a wheel when that wheel's database has its
entry and its ``.bat`` is in the folder ``install-tools --add-to-system``
writes to; a startup tool starts with HyperSpin when the ``[Startup]`` list
of HyperSpin's Startup Script runs its ``.bat``.  ``doctor`` checks whether
the ``.bat`` files still find SpinDoctor; this only says where they are.
"""
from __future__ import annotations

import re
from pathlib import Path, PureWindowsPath
from typing import Iterable, Optional

from . import toolkit_helpers as th

NOT_INSTALLED = "not installed"
ANOTHER = "the .bat file of that name is another program's"

#: What every helper install-tools has written runs, however it finds
#: SpinDoctor: a name from PATH (1.x, and any source install), the tool's own
#: EXE (2.x), or "<exe>" or %SPINDOCTOR_EXE% with --run-tool <name> (3.x, 4.x).
_OWN_COMMAND = re.compile(
    r'\bspindoctor(?:-(?:fav|recent|stats))?(?:\.exe)?"?\s+(?:rebuild|build-wheel|toolkit)\b', re.IGNORECASE)


def is_own_file(path: Path) -> bool:
    """True when *path*, named like a helper's ``.bat`` or the ``.ini`` beside
    it, is one install-tools wrote, in any version: the ``.bat`` runs a
    SpinDoctor command, and the ``.ini`` starts such a ``.bat`` (or one that is
    gone).  A file that can't be read isn't."""
    from ._text import read_windows_text

    try:
        text = read_windows_text(path)
    except OSError:
        return False
    if path.suffix.lower() == ".ini":
        bat = path.with_suffix(".bat")
        return bat.name.lower() in text.lower() and (not bat.is_file() or is_own_file(bat))
    lines = (line.strip().lstrip("@").lstrip() for line in text.splitlines())
    return any(_OWN_COMMAND.search(line) for line in lines if not re.match(r"(?i)rem\b|::", line))


def not_own(names: Iterable[str], folders: Iterable[Path],
            module_ini: Optional[Path] = None) -> "dict[str, Path]":
    """``{helper name: file}`` for the *names* somebody else uses: one of
    *folders* has a ``.bat`` or ``.ini`` of that name SpinDoctor didn't write,
    or the name's section in the wheel's *module_ini* starts another program."""
    from .rocketlauncher import _read_rl_ini

    sections = _read_rl_ini(module_ini) if module_ini is not None else {}
    folders = list(folders)
    out: "dict[str, Path]" = {}
    for name in names:
        files = (folder / f"{name}{suffix}" for folder in folders for suffix in (".bat", ".ini"))
        other = next((p for p in files if p.is_file() and not is_own_file(p)), None)
        program = sections.get(name.lower(), {}).get("application", "").strip().strip('"')
        if other is None and program and PureWindowsPath(program).name.lower() != f"{name}.bat".lower():
            other = module_ini
        if other is not None:
            out[name] = other
    return out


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


def _bat_trouble(bat: Path) -> Optional[str]:
    """Why the helper *bat* doesn't work, in a few words; "" when it does, and
    None when there is no such file."""
    from .health import _helper_programs, _pc_app_exists

    try:
        if not bat.is_file():
            return None
    except OSError:
        return None
    if not is_own_file(bat):
        return ANOTHER
    for exe in _helper_programs(bat):
        if "%" in exe:
            continue        # an environment variable: can't be checked here
        if not PureWindowsPath(exe).drive:
            exe = str(bat.parent / exe)
        if _pc_app_exists(exe) is False:
            return "the SpinDoctor program it runs is gone: install it again"
    return ""


def statuses(config, wheel: str, menu_folder: Optional[Path] = None) -> "dict[str, str]":
    """``{helper.key: where it is}`` for every helper, in a few plain words.

    *wheel* is the wheel the checklist installs into (blank: none picked);
    *menu_folder* the Tools-menu folder, by default the one ``install-tools``
    writes to.  Never raises: a file that can't be read gives "couldn't check".
    """
    from . import startup_script as ss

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
    out: "dict[str, str]" = {}
    for h in th.HELPERS:
        bat = f"{h.name}.bat"
        in_menu = _bat_trouble(menu / bat) if menu is not None else None
        if h.startup:
            try:
                started = ss.helper_bat(config, bat)
            except Exception as exc:  # noqa: BLE001 - as above
                out[h.key] = f"couldn't read HyperSpin's Startup Script: {exc}"
                continue
            if started is not None:
                trouble = _bat_trouble(started)
                out[h.key] = _place("starts with HyperSpin", "its .bat file is missing" if trouble is None
                                    else trouble)
            elif in_menu is None or in_menu == ANOTHER:
                out[h.key] = _not_installed(in_menu)
            else:
                out[h.key] = "files only: not started with HyperSpin"
            continue
        places = []
        on_wheel = _bat_trouble(folder / bat) if folder is not None else None
        if problem:
            places.append(problem)
        elif entries is not None and h.name in entries:
            places.append(_place(f"on the {wheel} wheel",
                                 "its .bat file is missing" if on_wheel is None else on_wheel))
        elif on_wheel is not None and on_wheel != ANOTHER:
            places.append(f"files only: not on the {wheel} wheel")
        if in_menu is not None and in_menu != ANOTHER and folder != menu:
            places.append(_place("in the Tools menu folder", in_menu))
        out[h.key] = "; ".join(places) or _not_installed(on_wheel or in_menu)
    return out


def _place(where: str, trouble: str) -> str:
    return f"{where}, but {trouble}" if trouble else where


def _not_installed(trouble: Optional[str]) -> str:
    return f"{NOT_INSTALLED}: {trouble}" if trouble else NOT_INSTALLED
