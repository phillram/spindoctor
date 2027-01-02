"""What ``scrub`` and the commands that clear one wheel copy before they delete,
and how ``scrub-restore`` puts it back.

A backup is a ``scrub-<date>_<time>`` folder with a ``manifest.json``:
``{"created": ..., "files": [{"original": <path>, "backup": <path in the folder>}]}``.

Most files go back whole. What ``scrub`` only edits goes back the same way: a
database gets its favorite marks back, a wheel's favorites list its names, and
``Games.ini`` SpinDoctor's sections, so changes made since stay.
"""
from __future__ import annotations

import filecmp
import json
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Iterable, NamedTuple, Optional

from . import config as _config
from ._utils import copy_replace, format_bytes, numbered_path_key, unique_path

MANIFEST = "manifest.json"
_HS_FAVORITES = "hs_favorites"
_WHEELS = "wheels"


class BackupFile(NamedTuple):
    path: Path
    kept_as: Path       # its place in the backup folder


def files_to_back_up(
    config, *, favorites: bool = False, stats: bool = False, hs_favorites: bool = False,
    stat_paths: Optional[Iterable[Path]] = None,
) -> list[BackupFile]:
    """Every file these ``scrub`` options delete or edit. *stat_paths* limits
    the statistics to those files, for a scrub of picked games: it leaves the
    Recently Played and Most Played wheels alone."""
    from .favorites import FAVORITES_FILE, collect_native_fav_files, load_store
    from .playtime import DEFAULT_PLAYED_SYSTEM, stat_files
    from .recent import DEFAULT_RECENT_SYSTEM

    found: list[BackupFile] = []
    wheels: list[str] = []
    if favorites:
        wheels.append(load_store(FAVORITES_FILE).target_system)
        if FAVORITES_FILE.exists():
            found.append(BackupFile(FAVORITES_FILE, Path("favorites.json")))
    if stats and config.rocketlauncher_dir:
        rl = Path(config.rocketlauncher_dir)
        if stat_paths is None:
            stat_paths = stat_files(rl)
            wheels += [DEFAULT_RECENT_SYSTEM, DEFAULT_PLAYED_SYSTEM]
        found += [BackupFile(p, Path("stats") / _inside(p, rl)) for p in stat_paths]
    for wheel in wheels:
        found += _wheel_files(config, wheel)
    if hs_favorites:
        for paths in collect_native_fav_files(config):
            found += [BackupFile(p, Path(_HS_FAVORITES) / _inside(p, config.databases_dir))
                      for p in paths]
    return found


def _inside(path: Path, folder: Path) -> Path:
    try:
        return path.relative_to(folder)
    except ValueError:
        return Path(path.name)


def _wheel_files(config, wheel: str) -> list[BackupFile]:
    """The files :func:`spindoctor.recent.clear_wheel_artifacts` removes or edits."""
    from .one_launch import games_ini, has_one_launch_sections

    places: list[tuple[str, Path, list[Path]]] = []
    if config.hyperspin_dir:
        db = config.databases_dir / wheel
        media = config.media_dir / wheel
        places += [("Databases", db, [db / f"{wheel}.xml"]),
                   ("Media", media, sorted(media.rglob("*")))]
    if config.rocketlauncher_dir:
        rl = Path(config.rocketlauncher_dir)
        launchers = rl / "Modules" / "PCLauncher" / wheel
        places.append(("PCLauncher", launchers, sorted(launchers.glob("*.ini"))))
        if has_one_launch_sections(wheel, rl):
            settings = games_ini(rl, wheel)
            places.append(("Settings", settings.parent, [settings]))
    return [BackupFile(p, Path(_WHEELS) / name / wheel / p.relative_to(folder))
            for name, folder, paths in places for p in paths if p.is_file()]


def back_up(files: Iterable[BackupFile], folder: Path) -> tuple[Path, list[dict]]:
    """Copy *files* into the new *folder* (numbered when it is taken) and
    return it with its manifest entries. Raises ``OSError``, leaving no folder
    behind, when one can't be copied."""
    folder = unique_path(folder)
    folder.mkdir(parents=True)
    manifest: list[dict] = []
    try:
        for path, kept_as in files:
            dest = folder / kept_as
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            manifest.append({"original": str(path), "backup": str(kept_as)})
        (folder / MANIFEST).write_text(
            json.dumps({"created": _stamp_of(folder), "files": manifest}, indent=2),
            encoding="utf-8",
        )
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder, manifest


def back_up_before_clearing(config, wheel: str, *, apply: bool, favorites: bool = False) -> list[str]:
    """Back *wheel* up before it is cleared, with the saved *favorites*, and
    return what to tell the user; without *apply*, only say it. Raises
    ``OSError`` when the backup can't be made: then nothing may be deleted."""
    from ._wheels import validate_target

    validate_target(config, wheel)
    files = files_to_back_up(config, favorites=True) if favorites else _wheel_files(config, wheel)
    if not files:
        return []
    if not config.backup_before_modify:
        return ["No backup is made (backup_before_modify is off), so this can't be undone."]
    folder = Path(config.backup_dir or _config.CONFIG_DIR / "backups")
    what = f"{len(files)} file(s), {format_bytes(sum(f.path.stat().st_size for f in files))},"
    if not apply:
        return [f"Would back up {what} to a new scrub-<timestamp> folder in {folder} first."]
    folder, _records = back_up(files, folder / f"scrub-{stamp()}")
    return [f"Backed up {what} to {folder}",
            f'Restore with: spindoctor scrub-restore "{folder}" --apply']


def backed_up_before_clearing(config, wheel: str, *, apply: bool, favorites: bool = False) -> bool:
    """:func:`back_up_before_clearing` for the standalone programs, printed.
    ``False`` when it failed: delete nothing then."""
    from ._errors import humanize_oserror

    try:
        for line in back_up_before_clearing(config, wheel, apply=apply, favorites=favorites):
            print(line)
    except OSError as exc:
        print(f"Not changed: {humanize_oserror(exc, action='make the backup')}", file=sys.stderr)
        return False
    return True


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _stamp_of(folder: Path) -> str:
    return folder.name.rsplit("-", 1)[-1]


def find_backup(folder: Path) -> Optional[Path]:
    """*folder* when it is a scrub backup, else the newest ``scrub-…`` one
    inside it; ``None`` when there is none."""
    if (folder / MANIFEST).is_file():
        return folder
    try:
        inside = [p for p in folder.glob("scrub-*") if (p / MANIFEST).is_file()]
    except OSError:
        return None
    return max(inside, key=numbered_path_key, default=None)


@dataclass
class RestoreStep:
    src: Path
    dest: Path
    kept_as: str
    newer: bool = False     # *dest* is there and differs: it is copied before it is replaced

    @property
    def group(self) -> str:
        """The wheel folder it belongs to, such as ``Media/Favorites``; "" for other files."""
        parts = PureWindowsPath(self.kept_as).parts
        return "/".join(parts[1:3]) if parts[0] == _WHEELS else ""

    @property
    def edits(self) -> str:
        """What goes back into the file there is now; "" when the file goes back whole."""
        parts = PureWindowsPath(self.kept_as).parts
        if parts[0] == _HS_FAVORITES:
            return "marks" if self.dest.suffix.lower() == ".xml" else "list"
        return "one-launch" if parts[:2] == (_WHEELS, "Settings") else ""


def plan_restore(folder: Path, files: Iterable[dict]) -> list[RestoreStep]:
    """Raises ``ValueError`` when the manifest lists something that isn't a file."""
    steps = []
    for entry in files:
        try:
            step = RestoreStep(folder / entry["backup"], Path(entry["original"]), entry["backup"])
        except (TypeError, KeyError) as exc:
            raise ValueError(f"its file list is damaged near {entry!r}") from exc
        if not step.edits and step.src.is_file() and step.dest.is_file():
            try:
                step.newer = not filecmp.cmp(step.src, step.dest)
            except OSError:
                step.newer = True
        steps.append(step)
    return steps


def keep_newer(folder: Path, steps: Iterable[RestoreStep]) -> Optional[Path]:
    """Copy what a restore replaces to a ``before-restore-…`` folder beside
    *folder*, which ``scrub-restore`` takes too; ``None`` when nothing is."""
    files = [BackupFile(s.dest, Path(s.kept_as)) for s in steps if s.newer]
    if not files:
        return None
    return back_up(files, folder.parent / f"before-restore-{stamp()}")[0]


def restore(step: RestoreStep, config) -> str:
    """Put one file back; returns a note for the user, or "". Raises
    ``OSError`` or ``ValueError`` when it can't be."""
    from .favorites import restore_favorites_list, restore_native_marks
    from .one_launch import restore_one_launch_sections

    if step.edits == "marks":
        if not step.dest.is_file():
            raise ValueError("the database isn't there any more, so its favorites can't be marked")
        marked, gone = restore_native_marks(step.src, step.dest, config)
        note = f"{marked} favorite(s) marked again"
        return note + (f"; {gone} no longer in the database" if gone else "")
    step.dest.parent.mkdir(parents=True, exist_ok=True)
    if step.edits and step.dest.is_file():
        if step.edits == "one-launch":
            restore_one_launch_sections(step.src, step.dest)
            return ""
        added = restore_favorites_list(step.src, step.dest, config.effective_atomic_tmp_dir)
        return f"{added} favorite(s) added to the list there is now"
    copy_replace(step.src, step.dest)
    return ""
