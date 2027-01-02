"""The runs the History page lists, kept on disk after the app closes.

One small JSON file for each run, in ``history`` in SpinDoctor's own folder:
the command, when it ran, how it ended, and its output. Passwords and keys are
masked before anything is written. Only the newest :data:`KEEP` runs stay, and
of a very long output only the start and the end, so the folder stays small
(about 7 MB when every run was a long one).

History is a convenience: :func:`load` skips a file it can't read, and callers
go on when :func:`save` raises ``OSError``.
"""
from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

from . import config as _config
from ._redact import redact
from ._utils import atomic_write_bytes, unique_path

FOLDER = "history"
KEEP = 200
OUTPUT_CHARS = 32_000
LEFT_OUT = "\n\n[… the middle of this output was not kept …]\n\n"
_TEXTS = ("title", "what", "command", "output")


def folder() -> Path:
    return _config.CONFIG_DIR / FOLDER


def _secrets() -> dict:
    """The saved passwords and keys, as :func:`redact` takes them."""
    config = _config.load_config()
    if config.load_error:       # without them nothing could be masked
        raise OSError(config.load_error)
    return {"devpassword": config.screenscraper_devpassword, "sspassword": config.screenscraper_pass,
            "apikey": config.thegamesdb_key}


def shorten(output: str) -> str:
    """*output*, or its start and its end when it is long. How a run ended
    matters most."""
    if len(output) <= OUTPUT_CHARS:
        return output
    start = OUTPUT_CHARS // 4
    return output[:start] + LEFT_OUT + output[start - OUTPUT_CHARS:]


def save(run: dict, path: Optional[Path] = None) -> Path:
    """Write *run* to *path*, the file an earlier call gave it, or to a new one,
    and drop the oldest runs. Raises ``OSError`` when it can't be written."""
    secrets = _secrets()
    run = dict(run)
    for key in _TEXTS:          # masked before it is cut: half a password would stay
        run[key] = redact(str(run.get(key) or ""), secrets)
    run["args"] = [redact(str(arg), secrets) for arg in run.get("args") or ()]
    run["output"] = shorten(run["output"])
    if path is None:
        folder().mkdir(parents=True, exist_ok=True)
        started = datetime.fromtimestamp(float(run.get("started") or 0))
        path = unique_path(folder() / f"run-{started:%Y%m%d_%H%M%S_%f}.json")
        for old in _files()[max(0, KEEP - 1):]:
            try:
                old.unlink()
            except OSError:
                pass            # open elsewhere: it goes the next time
    atomic_write_bytes(path, json.dumps(run, ensure_ascii=False).encode("utf-8", "replace"))
    return path


def _files() -> "list[Path]":
    """Newest first."""
    try:
        return sorted(folder().glob("run-*.json"), key=lambda path: path.name, reverse=True)
    except OSError:
        return []


def load() -> "list[tuple[Path, dict]]":
    """The runs on disk, newest first, each with its file."""
    runs = []
    for path in _files()[:KEEP]:
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
            float(run["started"])
            if not isinstance(run["title"], str) or not isinstance(run.get("args", []), list):
                raise ValueError(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue            # cut off, or not one of ours
        runs.append((path, run))
    return runs


def clear(keep: Iterable[Path] = ()) -> None:
    """Delete every run but the ones in *keep*. Raises the last ``OSError``,
    after trying them all."""
    keep, failed = set(keep), None
    for path in _files():
        if path not in keep:
            try:
                path.unlink()
            except OSError as exc:
                failed = exc
    if failed is not None:
        raise failed


# The commands that leave each kind of undo record.
_MAKES = {
    "migrations": ("migrate",), "curation": ("curate",), "edits": ("batch-edit",), "renames": ("rename", "clone"),
    "media_imports": ("media-scan", "media-add", "check-videos", "generate-media", "fetch-media"),
    "themes": ("theme-apply",), "play-times": ("play-times",), "misplaced": ("find-misplaced",),
    "folder-layout": ("organize",), "fixed-paths": ("fix-paths",),
}


def made_by(record, runs: Iterable) -> Optional[object]:
    """The one of *runs* that left the undo *record*, or None when none did: it
    ran the record's command while the record was made. A run has ``started``
    and ``ended`` (seconds), ``args``, and ``dry_run``."""
    for run in runs:
        if (run.dry_run is False and run.args and run.args[0] in _MAKES.get(record.kind, ())
                and int(run.started) <= record.time <= (run.ended or float("inf"))):
            return run
    return None


class Writer:
    """Saves runs on a thread of its own, in order, so that a slow or locked
    disk never holds up the window. ``problem`` says why the last one failed."""

    def __init__(self) -> None:
        self.problem = ""
        self._jobs: "deque" = deque()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None     # only while there is something to write

    def _do(self, job) -> None:
        with self._lock:
            self._jobs.append(job)
            if self._thread is not None:
                return
            self._thread = thread = threading.Thread(target=self._work, daemon=True)
        thread.start()

    def save(self, holder, run: dict) -> None:
        """Save *run*. *holder* keeps the file it is in as ``path``, for the next time."""
        def job() -> None:
            holder.path = save(run, holder.path)

        self._do(job)

    def clear(self) -> None:
        self._do(clear)

    def finish(self, timeout: float) -> None:
        """Wait up to *timeout* seconds until everything is written."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._jobs:
                    self._thread = None
                    return
                job = self._jobs.popleft()
            try:
                job()
                self.problem = ""
            except Exception as exc:  # noqa: BLE001 - history must never get in the way of a run
                self.problem = str(exc) or type(exc).__name__


# What a command did, in the words of the page that runs it. "{game}" is the game it is for.
_WORDS = {
    "audit": "Check games: missing games, info, and art", "find-dupes": "Check games: duplicates",
    "find-misplaced": "Check games: files in the wrong system",
    "find-misplaced --apply": "Move misplaced games",
    "find-orphan-media": "Check games: leftover art and videos",
    "find-orphan-media --apply": "Delete leftover art and videos",
    "check-discs": "Check games: disc sets and playlists", "check-videos": "Check games: videos HyperSpin can't play",
    "check-videos --apply": "Fix videos", "check-archive-ext": "Check games: archives with no game inside",
    "doctor": "Check my cabinet", "doctor --repairs": "Make safe repairs", "doctor --apply": "Make safe repairs",
    "play-times": "Fix lost play times", "rl-settings --restore": "Restore RocketLauncher settings",
    "rl-settings": "Check RocketLauncher settings", "verify": "Check ROMs with a DAT file",
    "preview": "Make picture sheets", "stats": "Totals for each system", "stats-report": "Play time totals",
    "report": "Library report", "tools-audit": "Find other arcade programs", "inspect": "Show the files of {game}",
    "find-global": "Search every system", "self-doctor": "Check SpinDoctor itself",
    "undo": "Undo", "undo --list": "List what can be undone",
    "add-system": "Add a system", "add-pc-system": "Add a PC system", "generate-config": "Write settings files",
    "organize": "Make sort wheels", "organize --restructure": "Change folder layout",
    "mainmenu": "Change the main menu", "mainmenu show": "List the main menu",
    "wheel-start": "Set where wheels start", "systems": "List systems",
    "rename": "Rename {game}", "clone": "Clone {game}", "batch-edit": "Edit info",
    "game remove": "Take a game off its wheel", "game": "Change the order of a wheel", "game list": "List a wheel",
    "pc-fix-exe": "Fix a PC game's program", "pc-set": "Change a PC game's start settings",
    "pc-rename": "Refresh PC games", "repath-system": "Change PC game folders",
    "fetch-meta": "Download game info", "fetch-media": "Download media", "fetch-steam-media": "Download media from Steam",
    "update-db": "Match wheels to your ROMs", "media-add": "Add a media file", "media-scan": "Add media from a folder",
    "match clear": "Clear saved match choices", "launchbox-db": "Update the LaunchBox copy",
    "config verify-credentials": "Test download accounts", "config": "Change a setting", "config show": "Show settings",
    "theme-apply": "Apply a theme pack", "theme-fill": "Add blank themes", "theme-scan": "List theme art",
    "theme-pack-create": "Make a theme pack",
    "curate": "Archive extra copies", "ignore": "Change the ignore list", "ignore list": "List ignored games",
    "cleanup": "Show what can be cleaned up", "cleanup run": "Clean up files",
    "fav": "Change favorites", "fav list": "List favorites", "fav rebuild": "Update the Favorites wheel",
    "fav sync": "Collect favorites", "fav clear": "Empty the Favorites wheel",
    "recent": "Update the Recently Played wheel", "recent clear": "Remove the Recently Played wheel",
    "recent list": "List recently played games",
    "stats-report build-wheel": "Update the Most Played wheel", "stats-report clear-wheel": "Remove the Most Played wheel",
    "introvideo": "Change intro videos", "introvideo list": "List intro videos",
    "introvideo swap": "Set the next intro video", "boot-intros": "Change start-up logos",
    "boot-intros list": "List start-up logos",
    "ledblinky": "Change button lights", "ledblinky audit": "Check button lights", "ledblinky check": "Check LEDBlinky",
    "lightgun": "Set up light guns", "lightgun audit": "Check light guns", "lightgun detect": "Find light gun software",
    "test": "Test games", "generate-media": "Generate media", "generate-media undo": "Take out generated media",
    "generate-media record": "Record videos", "generate-media put-in": "Put in generated media",
    "backup create": "Make a backup", "backup restore": "Put a backup back", "backup": "Look at backups",
    "scrub": "Clear cabinet data", "scrub-restore": "Put back cleared cabinet data", "diff": "Compare with a backup",
    "migrate": "Move the library", "fix-paths": "Fix paths", "install-tools": "Install cabinet tools", "uninstall-tools": "Uninstall cabinet tools",
    "setup save-configuration": "Save Setup", "mainmenu save-order": "Save the main menu",
}
_UNDONE_BY = ("--undo", "--revert-system")


def _values(args: "Sequence[str]", *names: str) -> "list[str]":
    found = []
    for at, arg in enumerate(args):
        name, equals, value = arg.partition("=")
        if name in names:
            found.append(value if equals else "".join(args[at + 1:at + 2]))
    return [value for value in found if value]


def describe(args: "Sequence[str]") -> str:
    """``Download media, MAME``: what the command with these arguments does, or
    the command as it is when it has no words of its own."""
    from ._findings import named

    words, undo = "", any(arg.partition("=")[0] in _UNDONE_BY for arg in args)
    for start in (" ".join(args[:2]), *args[:1]):
        options = [arg for arg in args if arg.startswith("--") and not (undo and arg == "--apply")]
        words = words or next((_WORDS[f"{start} {option}"] for option in options if f"{start} {option}" in _WORDS),
                              _WORDS.get(start, ""))
    if not words or "--help" in args:
        return " ".join(args)
    game = "".join(_values(args, "--game", "-g")[-1:])
    names = [named(_values(args, "--system", "-s"))] if _values(args, "--system", "-s") else []
    if "{game}" in words:
        words = words.replace("{game}", game or "a game")
    elif game:
        names.append(game)
    if "--all" in args and not names:
        names = ["every system"]
    # The names a command takes without an option, such as the system of add-system.
    if not names and args[:1] and args[0] in ("add-system", "add-pc-system", "organize", "pc-fix-exe", "pc-set",
                                              "pc-rename", "repath-system", "find-global"):
        names = [arg for arg in args[1:2] if not arg.startswith("-")]
    return ("Undo: " if undo and args[0] != "generate-media" else "") + ", ".join([words, *names])
