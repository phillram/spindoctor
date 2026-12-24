"""The real cabinet as a test fixture, and a sandbox that records what each command changes.

The owner's cabinet files live in a private repository (stripped of secrets,
media and programs replaced by empty stand-ins; see its README). CI checks it
out and points ``SPINDOCTOR_CABINET`` at the checkout; without it, everything
here is skipped. Nothing from that checkout may be copied into this repository.

Layout of a checkout: ``Arcade/`` is the cabinet's ``D:\\Arcade``, ``E/`` its
``E:\\`` (ROM and PC-game stand-ins), ``cabinet-config.json`` the SpinDoctor
config with ``<ARCADE>`` / ``<E>`` placeholders, ``baseline.json`` the pinned
observation of every button and preset on this cabinet.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .cabinet import _png
from .cli_runner import Run, Sandbox

CABINET_ENV = "SPINDOCTOR_CABINET"
TEXT_EXT = {".ini", ".cfg", ".opt", ".json", ".xml", ".conf", ".rmp", ".ahk", ".isd", ".bat", ".vbs",
            ".psd1", ".m3u", ".cue", ".lpl", ".txt"}
_ARCADE = re.compile(r"[Dd]:(\\\\|\\|/)+Arcade(?![A-Za-z0-9])")
_EDRIVE = re.compile(r"(?<![A-Za-z0-9])[Ee]:(\\\\|\\|/)")


def checkout() -> Optional[Path]:
    """The private cabinet checkout, or None when this machine doesn't have it."""
    value = os.environ.get(CABINET_ENV, "").strip()
    path = Path(value) if value else None
    return path if path is not None and (path / "Arcade").is_dir() else None


def baseline_path() -> Optional[Path]:
    root = checkout()
    return root / "baseline.json" if root else None


@dataclass
class RealCabinet:
    """Same interface as ``cabinet.Cabinet``, over a working copy of the real cabinet."""

    root: Path
    sample_system: str = "Nintendo Entertainment System"
    sample_game: str = ""
    integrated: bool = True

    @property
    def hyperspin(self) -> Path:
        return self.root / "Arcade"

    @property
    def rocketlauncher(self) -> Path:
        return self.hyperspin / "RocketLauncher"

    @property
    def ledblinky(self) -> Path:
        return self.hyperspin / "LEDBlinky"

    @property
    def emulators(self) -> Path:
        return self.hyperspin / "Emulators"

    @property
    def roms(self) -> Path:
        return self.root / "E" / "Games"

    @property
    def extras(self) -> Path:
        return self.root / "Extras"

    def sample_file(self, kind: str) -> Path:
        """A real file of *kind* for file dialogs to return."""
        if kind == "zip":
            return next(iter(sorted((self.roms / "MAME").glob("*.zip"))), self.extras / "none.zip")
        if kind == "exe":
            return next(iter(sorted((self.root / "E").rglob("*.exe"))), self.extras / "none.exe")
        if kind == "xml":
            return self.hyperspin / "Databases" / "MAME" / "MAME.xml"
        return {
            "png": self.extras / "picture.png",
            "video": self.extras / "Intros" / "Intro One.mp4",
            "video2": self.extras / "Intros" / "Intro Two.mp4",
            "dat": self.extras / "MAME.dat",
            "csv": self.extras / "games.csv",
            "keys": self.extras / "record keys.txt",
        }[kind]


def _relocate_text(text: str, root: Path) -> str:
    arcade, edrive = str(root / "Arcade"), str(root / "E")

    def spell(path: str, sep: str) -> str:
        if sep.startswith("/"):
            return path.replace("\\", "/")
        if sep == "\\\\":
            return path.replace("\\", "\\\\")
        return path

    text = _ARCADE.sub(lambda m: spell(arcade, m.group(1)), text)
    return _EDRIVE.sub(lambda m: spell(edrive, m.group(1)) + m.group(1), text)


def relocate_file(path: Path, root: Path) -> None:
    """Point a copied file's D:\\Arcade and E:\\ paths at *root*, keeping its encoding."""
    if path.suffix.lower() not in TEXT_EXT:
        return
    raw = path.read_bytes()
    if b":" not in raw:
        return
    try:
        text, enc = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, enc = raw.decode("cp1252", "replace"), "cp1252"
    new = _relocate_text(text, root)
    if new != text:
        path.write_bytes(new.encode(enc, "replace"))


def materialize(dest: Path) -> RealCabinet:
    """Copy the checkout to *dest* and point every absolute path at the copy."""
    src = checkout()
    if src is None:
        raise RuntimeError("{} is not set to a cabinet checkout".format(CABINET_ENV))
    dest.mkdir(parents=True, exist_ok=True)
    for part in ("Arcade", "E"):
        shutil.copytree(src / part, dest / part)
    listing = src / "RELOCATE.txt"
    if listing.is_file():  # the files that hold cabinet paths, listed by the fixture builder
        rels = [r for r in listing.read_text(encoding="utf-8").splitlines() if r.strip()]
    else:
        rels = [p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()]
    for rel in rels:
        if (dest / rel).is_file():
            relocate_file(dest / rel, dest)
    _relocated_list(dest).write_text("\n".join(rels) + "\n", encoding="utf-8")
    cab = RealCabinet(root=dest)
    db = cab.hyperspin / "Databases" / cab.sample_system / (cab.sample_system + ".xml")
    match = re.search(r'<game name="([^"]+)"', db.read_text(encoding="utf-8", errors="replace")) if db.is_file() else None
    cab.sample_game = match.group(1) if match else "Example"
    x = cab.extras
    (x / "Intros" / "Disabled").mkdir(parents=True, exist_ok=True)
    (x / "picture.png").write_bytes(_png())
    (x / "Intros" / "Intro One.mp4").write_bytes(b"")
    (x / "Intros" / "Intro Two.mp4").write_bytes(b"")
    (x / "MAME.dat").write_text('<?xml version="1.0"?>\n<datafile><header><name>MAME</name></header></datafile>\n',
                                encoding="utf-8")
    (x / "games.csv").write_text("game,genre\n{},Action\n".format(cab.sample_game), encoding="utf-8")
    (x / "record keys.txt").write_text("5\n1\n", encoding="utf-8")
    for sub in ("Output", "Backups", "Staging", "Temp"):
        (dest / sub).mkdir(exist_ok=True)
    return cab


def _relocated_list(root: Path) -> Path:
    """Beside the cabinet copy (never inside it): which files hold its absolute paths."""
    return root.parent / (root.name + ".relocated.txt")


def write_config(cab: RealCabinet) -> None:
    """The cabinet's SpinDoctor config, pointed at *cab* (HOME must be re-homed)."""
    from spindoctor.config import save_config

    save_config(config_for(cab))


def config_for(cab: RealCabinet):
    """The cabinet's SpinDoctor config pointed at *cab*, without saving it."""
    from spindoctor.config import Config

    src = checkout()
    raw = json.loads((src / "cabinet-config.json").read_text(encoding="utf-8"))
    values = {}
    for key, value in raw.items():
        if key.startswith("_"):
            continue
        if isinstance(value, str):
            value = value.replace("<ARCADE>", str(cab.hyperspin)).replace("<E>", str(cab.root / "E"))
        values[key] = value
    values.update(
        output_dir=str(cab.root / "Output"), backup_dir=str(cab.root / "Backups"),
        auto_audit_export_dir=str(cab.root / "Output" / "Audits"), atomic_tmp_dir=str(cab.root / "Temp"),
        intro_randomizer_dir=str(cab.extras / "Intros"),
        screenscraper_devid="", screenscraper_devpassword="",
    )
    return Config(**values)


# ── what a command changed ───────────────────────────────────────────────────

Snapshot = Dict[str, Optional[Tuple[int, int]]]


def snapshot(root: Path) -> Snapshot:
    """``{relative path: (size, mtime_ns) or None for folders}`` for everything under *root*."""
    out: Snapshot = {}
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            rel = os.path.relpath(entry.path, root).replace("\\", "/")
            if entry.is_dir(follow_symlinks=False):
                out[rel] = None
                stack.append(Path(entry.path))
            else:
                st = entry.stat(follow_symlinks=False)
                out[rel] = (st.st_size, st.st_mtime_ns)
    return out


def changes_between(before: Snapshot, after: Snapshot) -> List[Tuple[str, str]]:
    """``[(kind, path)]`` with kind added / modified / deleted, folders included."""
    out = []
    for rel, stat in after.items():
        if rel not in before:
            out.append(("added", rel))
        elif stat is not None and stat != before[rel]:
            out.append(("modified", rel))
    out.extend(("deleted", rel) for rel in before if rel not in after)
    return sorted(out, key=lambda c: (c[1], c[0]))


_STAMP = re.compile(r"\d{6,}|\d{4}-\d{2}-\d{2}[T_ -]?\d{2}[-:.]?\d{2}([-:.]?\d{2})?|\d{4}-\d{2}-\d{2}")
# Files written in the same second get a counter (``curate-<TS>_3.json``); how many
# share a second depends on the machine, so the counter goes too.
_SAME_SECOND = re.compile(r"(<TS>)_\d{1,3}(?=\.)")


_TEMP_FILE = re.compile(r"^(~/AppData/Local/Temp/)[^/]+")


def normalise_change(kind: str, rel: str) -> str:
    """One stable line per change: timestamps in names become <TS>, and
    temporary files (random names) become <TMP>."""
    rel = _TEMP_FILE.sub(r"\1<TMP>", rel)
    return "{} {}".format(kind, _SAME_SECOND.sub(r"\1", _STAMP.sub("<TS>", rel)))


class RevertingSandbox(Sandbox):
    """Like ``Sandbox``, but each worker keeps one copy of the cabinet.

    After every command it records what the command added, modified or deleted
    (``Run.changes``) and puts the copy back, so a 100k-file cabinet is copied
    once per worker instead of once per command. HOME is tracked the same way.
    """

    def __init__(self, template_root: Path, template_home: Path, workers: int = 4):
        super().__init__(template_root, template_home, base_dir=work_root())
        self.workers = workers
        self._slots: "queue.Queue[dict]" = queue.Queue()
        self._made = 0
        self._lock = threading.Lock()
        self._local = threading.local()

    def _make_slot(self) -> dict:
        with self._lock:
            self._made += 1
            n = self._made
        work = self.base / "slot{:02d}".format(n)
        root = work / self.template_root.name
        home = work / "home"
        shutil.copytree(self.template_root, root)
        shutil.copytree(self.template_home, home, ignore=shutil.ignore_patterns(self.template_root.name))
        listing = _relocated_list(self.template_root)
        if listing.is_file():
            paths = [root / r for r in listing.read_text(encoding="utf-8").splitlines() if r.strip()]
        else:
            paths = list(root.rglob("*"))
        for path in paths + list(home.rglob("*.json")):
            if path.is_file():
                self._relocate_one(path, root)
        return {"work": work, "root": root, "home": home,
                "snap": {"root": snapshot(root), "home": snapshot(home)}}

    def _relocate_one(self, path: Path, root: Path) -> None:
        if path.suffix.lower() not in TEXT_EXT:
            return
        raw = path.read_bytes()
        old = str(self.template_root)
        variants = {old, old.replace("\\", "/"), old.replace("\\", "\\\\")}
        try:
            text, enc = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, enc = raw.decode("cp1252", "replace"), "cp1252"
        new = text
        for v in sorted(variants, key=len, reverse=True):
            repl = str(root)
            if "/" in v and "\\" not in v:
                repl = repl.replace("\\", "/")
            elif "\\\\" in v:
                repl = repl.replace("\\", "\\\\")
            new = new.replace(v, repl)
        if new != text:
            path.write_bytes(new.encode(enc, "replace"))

    def _fresh(self):
        slot = self._local.slot
        return slot["work"], slot["home"]

    def _restore(self, slot: dict, area: str, kind: str, rel: str) -> None:
        live = (slot["root"] if area == "root" else slot["home"]) / rel
        pristine = (self.template_root if area == "root" else self.template_home) / rel
        if kind == "added":
            if live.is_dir() and not live.is_symlink():
                shutil.rmtree(live, ignore_errors=True)
            elif live.exists() or live.is_symlink():
                live.unlink()
            return
        if pristine.is_dir():
            live.mkdir(parents=True, exist_ok=True)
            return
        live.parent.mkdir(parents=True, exist_ok=True)
        if live.is_dir():
            shutil.rmtree(live)
        shutil.copy2(pristine, live)
        self._relocate_one(live, slot["root"])

    def run(self, binary, args, timeout: int = 1800) -> Run:
        try:
            slot = self._slots.get_nowait()
        except queue.Empty:
            slot = self._make_slot()
        self._local.slot = slot
        try:
            run = super().run(binary, args, timeout)
            changes = []
            for area, prefix in (("root", ""), ("home", "~/")):
                live = slot["root"] if area == "root" else slot["home"]
                found = changes_between(slot["snap"][area], snapshot(live))
                changes += [(kind, prefix + rel) for kind, rel in found]
                # Deepest first, so added folders go after their files.
                for kind, rel in sorted(found, key=lambda c: -c[1].count("/")):
                    self._restore(slot, area, kind, rel)
                slot["snap"][area] = snapshot(live)
            run.changes = changes
            return run
        finally:
            self._slots.put(slot)

    def run_many(self, commands, workers: Optional[int] = None) -> List[Run]:
        return super().run_many(commands, workers=workers or self.workers)


WORK_ENV = "SPINDOCTOR_CABINET_WORK"


def work_root() -> Path:
    """Where cabinet copies go: outside the user profile, as D:\\Arcade is.

    SpinDoctor looks for tools under %LOCALAPPDATA% and Program Files only a
    few folders deep and skips folders inside them, so a copy under %TEMP%
    (inside %LOCALAPPDATA%) hid DemulShooter, which sits in the cabinet.
    ``SPINDOCTOR_CABINET_WORK`` overrides; the default is beside the checkout.
    """
    env = os.environ.get(WORK_ENV)
    src = checkout()
    root = Path(env) if env else (src.parent / "cabinet-work" if src else Path(tempfile.gettempdir()))
    root.mkdir(parents=True, exist_ok=True)
    return root


def new_workdir(prefix: str = "sd-real-cabinet-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix, dir=work_root()))
