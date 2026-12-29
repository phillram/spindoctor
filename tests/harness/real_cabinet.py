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
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Dict, List, Optional, Tuple

from .cabinet import _png
from .cli_runner import Run, Sandbox, _resolve_newest, discard
from .file_checks import damage
from spindoctor._utils import copy_tree

CABINET_ENV = "SPINDOCTOR_CABINET"
# A folder on another drive for the ROM stand-ins, as the cabinet keeps Arcade on
# D: and ROMs on E:. Without it both share one drive, and paths that cross
# drives (relpath, moves) behave as they never do on the cabinet.
E_ENV = "SPINDOCTOR_CABINET_E_ROOT"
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
    e_dir: Optional[Path] = None  # the cabinet's E:\ when it is not root/E (another drive)

    @property
    def edrive(self) -> Path:
        return self.e_dir or self.root / "E"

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
        return self.edrive / "Games"

    @property
    def extras(self) -> Path:
        return self.root / "Extras"

    def sample_file(self, kind: str) -> Path:
        """A real file of *kind* for file dialogs to return."""
        if kind == "zip":
            return next(iter(sorted((self.roms / "MAME").glob("*.zip"))), self.extras / "none.zip")
        if kind == "exe":
            return next(iter(sorted(self.edrive.rglob("*.exe"))), self.extras / "none.exe")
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


def _relocate_text(text: str, root: Path, edrive: Optional[Path] = None) -> str:
    arcade, edrive = str(root / "Arcade"), str(edrive or root / "E")

    def spell(path: str, sep: str) -> str:
        if sep.startswith("/"):
            return path.replace("\\", "/")
        if sep == "\\\\":
            return path.replace("\\", "\\\\")
        return path

    text = _ARCADE.sub(lambda m: spell(arcade, m.group(1)), text)
    return _EDRIVE.sub(lambda m: spell(edrive, m.group(1)) + m.group(1), text)


def relocate_file(path: Path, root: Path, edrive: Optional[Path] = None) -> None:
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
    new = _relocate_text(text, root, edrive)
    if new != text:
        path.write_bytes(new.encode(enc, "replace"))


def e_root() -> Optional[Path]:
    """The other drive's folder for E: copies (``SPINDOCTOR_CABINET_E_ROOT``), or None."""
    value = os.environ.get(E_ENV, "").strip()
    if not value:
        return None
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _edrive_note(root: Path) -> Path:
    """Beside the cabinet copy: where its E: is, when not inside it."""
    return root.parent / (root.name + ".edrive.txt")


def edrive_of(root: Path) -> Optional[Path]:
    """The E: copy that belongs to the cabinet copy at *root*, when it lives elsewhere."""
    note = _edrive_note(root)
    return Path(note.read_text(encoding="utf-8").strip()) if note.is_file() else None


def materialize(dest: Path) -> RealCabinet:
    """Copy the checkout to *dest* and point every absolute path at the copy."""
    src = checkout()
    if src is None:
        raise RuntimeError("{} is not set to a cabinet checkout".format(CABINET_ENV))
    dest.mkdir(parents=True, exist_ok=True)
    copy_tree(src / "Arcade", dest / "Arcade")  # ~200,000 small files: several at once
    other = e_root()
    edrive = Path(tempfile.mkdtemp(prefix="cabinet-e-", dir=other)) / "E" if other else dest / "E"
    shutil.copytree(src / "E", edrive)
    if other:
        _edrive_note(dest).write_text(str(edrive) + "\n", encoding="utf-8")
    listing = src / "RELOCATE.txt"
    if listing.is_file():  # the files that hold cabinet paths, listed by the fixture builder
        rels = [r for r in listing.read_text(encoding="utf-8").splitlines() if r.strip()]
    else:
        rels = [p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()]
    for rel in rels:
        if (dest / rel).is_file():
            relocate_file(dest / rel, dest, edrive)
    _relocated_list(dest).write_text("\n".join(rels) + "\n", encoding="utf-8")
    cab = RealCabinet(root=dest, e_dir=edrive if other else None)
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
    for folder in ("output", "audits", "backups"):  # where the cabinet's config puts them
        (cab.edrive / "spindoctor" / folder).mkdir(parents=True, exist_ok=True)
    return cab


def _relocated_list(root: Path) -> Path:
    """Beside the cabinet copy (never inside it): which files hold its absolute paths."""
    return root.parent / (root.name + ".relocated.txt")


def write_config(cab: RealCabinet) -> None:
    """The cabinet's SpinDoctor config, pointed at *cab* (HOME must be re-homed)."""
    from spindoctor.config import save_config

    config = config_for(cab)
    save_config(config)
    seed_home(config)


_LISTXML_NOTE = ".listxml-programs.json"


def _listxml_note(home: Path) -> Path:
    """Beside the home folder (never inside it, where SpinDoctor would see it):
    which program each cached -listxml belongs to, relative to the cabinet."""
    return home.parent / (home.name + _LISTXML_NOTE)


def seed_home(config) -> None:
    """The cabinet's favorites, and each wheel's MAME build's -listxml as
    SpinDoctor caches it after one run.

    SpinDoctor never gets to run MAME here (stand-in programs), so without the
    caches every MAME check would see no game data, which the cabinet never
    does. Each MAME-family program a wheel runs on (``mame_programs``) gets
    the dump the export made for it; copies of one build share one file
    (hard links), as a 200 MB dump per emulator folder would fill the disk.
    """
    from spindoctor import config as config_mod
    from spindoctor.ledblinky import listxml_cache_path, mame_programs

    src = checkout()
    home = Path(config_mod.CONFIG_DIR)
    home.mkdir(parents=True, exist_ok=True)
    fav = src / "home" / "favorites.json"
    if fav.is_file():
        shutil.copy2(fav, home / "favorites.json")
    versions = src / "mame" / "mame-versions.json"
    if not config.hyperspin_dir or not versions.is_file():
        return
    arcade = Path(config.hyperspin_dir)
    owner = {}  # the cabinet's program path (normcase) -> its dump
    for entry in json.loads(versions.read_text(encoding="utf-8")):
        for program in entry.get("used_by", []):
            rel = PureWindowsPath(program).relative_to("D:\\Arcade") if program.lower().startswith("d:\\arcade\\") else None
            if rel is not None:
                owner[os.path.normcase(str(arcade.joinpath(*rel.parts)))] = src / "mame" / (entry["file"] + ".xz")
    cache_dir = home / "mame_listxml_cache"
    written = {}  # dump -> first cache file made from it
    note = {}
    for program in mame_programs(config):
        dump = owner.get(os.path.normcase(os.path.normpath(program)))
        if dump is None or not dump.is_file():
            continue
        target = cache_dir / listxml_cache_path(program).name
        target.parent.mkdir(parents=True, exist_ok=True)
        if dump in written:
            os.link(written[dump], target)
        else:
            import lzma

            with lzma.open(dump, "rb") as fh_in, open(target, "wb") as fh_out:
                shutil.copyfileobj(fh_in, fh_out, 1 << 20)
            written[dump] = target
        note[target.name] = os.path.relpath(program, arcade.parent).replace("\\", "/")
    _listxml_note(home.parent).write_text(json.dumps(note, indent=1), encoding="utf-8")


def rename_listxml_cache(home: Path, template_home: Path, root: Path) -> None:
    """After a copy moves the cabinet to *root*, give each cached -listxml the
    name SpinDoctor looks for: the name follows the MAME program's full path."""
    from spindoctor.ledblinky import listxml_cache_path

    note = _listxml_note(template_home)
    cache = home / ".spindoctor" / "mame_listxml_cache"
    if not note.is_file() or not cache.is_dir():
        return
    for old_name, rel in json.loads(note.read_text(encoding="utf-8")).items():
        old = cache / old_name
        want = cache / listxml_cache_path(str(root / rel)).name
        if old.is_file() and old != want:
            stamp = old.stat()
            old.rename(want)
            os.utime(want, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))


def _copy_or_link(src: str, dst: str) -> str:
    """``copytree`` copy function: cached -listxml dumps (hundreds of MB, only
    ever replaced whole, never edited) are hard-linked; the rest is copied."""
    if os.path.basename(os.path.dirname(src)) == "mame_listxml_cache":
        try:
            os.link(src, dst)
            return dst
        except OSError:
            pass
    return shutil.copy2(src, dst)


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
            value = value.replace("<ARCADE>", str(cab.hyperspin)).replace("<E>", str(cab.edrive))
        values[key] = value
    # The cabinet's own config keeps output, backups and the atomic-write folder on
    # E:, so writes to D: cross drives as they do there. Older checkouts had no
    # such folders in their config: those get folders beside the copy.
    fallback = dict(output_dir=str(cab.root / "Output"), backup_dir=str(cab.root / "Backups"),
                    auto_audit_export_dir=str(cab.root / "Output" / "Audits"),
                    atomic_tmp_dir=str(cab.root / "Temp"), intro_randomizer_dir=str(cab.extras / "Intros"))
    for key, value in fallback.items():
        values.setdefault(key, value)
    values.update(screenscraper_devid="", screenscraper_devpassword="")
    known = set(Config.__dataclass_fields__)
    return Config(**{k: v for k, v in values.items() if k in known})


# ── what a command changed ───────────────────────────────────────────────────

Snapshot = Dict[str, Optional[Tuple[int, int]]]


def snapshot(root: Path) -> Snapshot:
    """``{relative path: (size, mtime_ns) or None for folders}`` for everything under *root*."""
    out: Snapshot = {}
    base = os.path.join(str(root), "")
    cut = len(base)  # entry paths start with *base*: slicing beats os.path.relpath 2:1 here
    stack = [base]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            rel = entry.path[cut:].replace("\\", "/")
            if entry.is_dir(follow_symlinks=False):
                out[rel] = None
                stack.append(entry.path)
            else:
                st = entry.stat(follow_symlinks=False)
                out[rel] = (st.st_size, st.st_mtime_ns)
    return out


def _refresh(snap: Snapshot, root: Path, rels: List[str]) -> None:
    """Update *snap* for *rels* (and anything under them) after they were restored."""
    folders = [rel for rel in rels if snap.get(rel, 0) is None or (root / rel).is_dir()]
    if len(folders) > 50:  # cheaper to read everything once than to sweep per folder
        snap.clear()
        snap.update(snapshot(root))
        return
    listings: Dict[Path, set] = {}

    def spelled(path: Path) -> bool:
        """*path* exists under that very name (Windows also answers for other cases)."""
        if path.parent not in listings:
            try:
                listings[path.parent] = set(os.listdir(path.parent))
            except OSError:
                listings[path.parent] = set()
        return path.name in listings[path.parent]

    for rel in rels:
        path = root / rel
        snap.pop(rel, None)
        if rel in folders:
            for key in [k for k in snap if k.startswith(rel + "/")]:
                del snap[key]
        if not spelled(path):
            continue
        if path.is_dir() and not path.is_symlink():
            snap[rel] = None
            for k, v in snapshot(path).items():
                snap[rel + "/" + k] = v
        elif path.exists():
            st = path.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns)


def _inside(rel: str, folders: set) -> bool:
    """Some parent folder of *rel* is in *folders*."""
    parent = rel.rpartition("/")[0]
    while parent:
        if parent in folders:
            return True
        parent = parent.rpartition("/")[0]
    return False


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
# rl-settings keeps its good copy in a folder named after a hash of the
# RocketLauncher folder's path, which differs for every copy of the cabinet.
_PATH_HASH = re.compile(r"^(~/\.spindoctor/rocketlauncher-settings/)[0-9a-f]{12}(?=/|$)")
# A cached -listxml is named <program>-<8 hex digits of the program's path>.xml,
# so it differs in every copy too; left alone, a mostly-digit hash read as a
# timestamp and two caches could count as one (a 13-file folder in 2% of copies).
_LISTXML_HASH = re.compile(r"(mame_listxml_cache/[^/]+-)[0-9a-f]{8}(?=\.xml$)")


def normalize_change(kind: str, rel: str) -> str:
    """One stable line per change: timestamps in names become <TS>, and
    temporary files (random names) become <TMP>, and folders named after a
    hash of a cabinet path become <PATH-HASH>."""
    rel = _TEMP_FILE.sub(r"\1<TMP>", rel)
    rel = _PATH_HASH.sub(r"\1<PATH-HASH>", rel)
    rel = _LISTXML_HASH.sub(r"\1<PATH-HASH>", rel)
    return "{} {}".format(kind, _SAME_SECOND.sub(r"\1", _STAMP.sub("<TS>", rel)))


def normalize_damage(line: str) -> str:
    """``normalize_change`` for a ``path: problem`` line."""
    rel, _, problem = line.partition(": ")
    return "{}: {}".format(normalize_change("", rel).strip(), problem)


def backup_setup(steps) -> Optional[List[str]]:
    """The args of a chain's first step when it is the backup the backup presets
    start with (``backup create --target <folder> --apply``, more steps after it),
    else None."""
    if len(steps) < 2:
        return None
    binary, *args = json.loads(steps[0])
    if binary == "spindoctor" and args[:3] == ["backup", "create", "--target"] and "--apply" in args:
        return args
    return None


class RevertingSandbox(Sandbox):
    """Like ``Sandbox``, but each worker keeps one copy of the cabinet.

    After every command it records what the command added, modified or deleted
    (``Run.changes``) and puts the copy back, so a 100k-file cabinet is copied
    once per worker instead of once per command. HOME is tracked the same way.
    """

    def __init__(self, template_root: Path, template_home: Path, workers: int = 4):
        super().__init__(template_root, template_home, base_dir=work_root())
        self.template_e = edrive_of(template_root)  # None: E is inside the cabinet copy
        self.e_base = Path(tempfile.mkdtemp(prefix="sd-sandbox-e-", dir=e_root())) if self.template_e else None
        self.workers = workers
        self._slots: "queue.Queue[dict]" = queue.Queue()
        self._made = 0
        self._lock = threading.Lock()
        self._local = threading.local()
        self.slot_seconds: List[float] = []  # making each worker's copy
        # A backup the backup presets' first step made, kept outside every copy
        # with what it held, for the next preset that starts with that step:
        # (folder, snapshot). Moved in and out, never copied.
        self._spare_backup: Optional[Tuple[Path, Snapshot]] = None
        self.backups_made = 0
        self.backups_reused = 0

    def _make_slot(self) -> dict:
        started = time.monotonic()
        slot = self._make_slot_at()
        self.slot_seconds.append(time.monotonic() - started)
        return slot

    def _relocated_rels(self) -> Optional[List[str]]:
        """The template's files that hold cabinet paths (relative, "/"), as
        materialize listed them; None without a list (then every file is checked)."""
        if not hasattr(self, "_relocated_cache"):
            listing = _relocated_list(self.template_root)
            self._relocated_cache = ([r.strip() for r in listing.read_text(encoding="utf-8").splitlines() if r.strip()]
                                     if listing.is_file() else None)
        return self._relocated_cache

    def _make_slot_at(self) -> dict:
        with self._lock:
            self._made += 1
            n = self._made
        work = self.base / "slot{:02d}".format(n)
        root = work / self.template_root.name
        home = work / "home"
        copy_tree(self.template_root, root)
        shutil.copytree(self.template_home, home, ignore=shutil.ignore_patterns(self.template_root.name),
                        copy_function=_copy_or_link)
        rels = self._relocated_rels()
        paths = [root / r for r in rels] if rels is not None else list(root.rglob("*"))
        edrive = None
        if self.template_e is not None:
            edrive = self.e_base / "slot{:02d}".format(n) / "E"
            shutil.copytree(self.template_e, edrive)
        slot = {"work": work, "root": root, "home": home, "e": edrive}
        for path in paths + list(home.rglob("*.json")):
            if path.is_file():
                self._relocate_one(path, slot)
        rename_listxml_cache(home, self.template_home, root)
        slot["snap"] = {area: snapshot(slot[area]) for area in self._areas(slot)}
        from . import change_watch

        slot["watch"] = {area: change_watch.start(str(slot[area])) for area in self._areas(slot)}
        for watcher in slot["watch"].values():
            if watcher is not None:
                watcher.settle()
        return slot

    def _found(self, slot: dict, area: str) -> List[Tuple[str, str]]:
        """What the last command changed in *area*: from Windows' change notices
        when there were no lost ones, else by scanning the whole copy."""
        from . import change_watch

        live, before = slot[area], slot["snap"][area]
        watcher = slot.get("watch", {}).get(area)
        if watcher is None:
            return changes_between(before, snapshot(live))
        names, lost = watcher.settle()
        if lost:
            return changes_between(before, snapshot(live))
        found = change_watch.changes_at(before, str(live), names)
        if os.environ.get("SPINDOCTOR_HARNESS_CHECK_WATCH") == "1":
            scanned = changes_between(before, snapshot(live))
            if scanned != found:
                sys.stderr.write("[harness] change notices missed {} / added {} in {}\n".format(
                    sorted(set(scanned) - set(found))[:5], sorted(set(found) - set(scanned))[:5], area))
                return scanned
        return found

    @staticmethod
    def _areas(slot: dict) -> List[str]:
        return ["root", "home"] + (["e"] if slot.get("e") is not None else [])

    def _pairs(self, slot: dict) -> List[Tuple[str, str]]:
        """(template path, this slot's path) for every area that lives apart."""
        pairs = [(str(self.template_root), str(slot["root"]))]
        if slot.get("e") is not None:
            pairs.append((str(self.template_e), str(slot["e"])))
        return pairs

    def _relocate_args(self, args, root: Path) -> List[str]:
        slot = self._local.slot
        out = []
        for a in args:
            a = str(a)
            for old, new in sorted(self._pairs(slot), key=lambda p: -len(p[0])):
                a = a.replace(old, new).replace(old.replace("\\", "/"), new.replace("\\", "/"))
            out.append(a)
        return out

    def _relocate_one(self, path: Path, slot: dict) -> None:
        if path.suffix.lower() not in TEXT_EXT:
            return
        raw = path.read_bytes()
        new = self._relocated(raw, slot)
        if new != raw:
            path.write_bytes(new)

    def _relocated(self, raw: bytes, slot: dict) -> bytes:
        """*raw* (a template file's bytes) with the template's paths pointed at *slot*."""
        if b":" not in raw:
            return raw
        try:
            text, enc = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, enc = raw.decode("cp1252", "replace"), "cp1252"
        new = text
        spellings = []
        for old, slot_path in self._pairs(slot):
            spellings += [(old, slot_path), (old.replace("\\", "/"), slot_path.replace("\\", "/")),
                          (old.replace("\\", "\\\\"), slot_path.replace("\\", "\\\\"))]
        for old, slot_path in sorted(set(spellings), key=lambda p: -len(p[0])):
            new = new.replace(old, slot_path)
        return new.encode(enc, "replace") if new != text else raw

    def _same_as_template(self, slot: dict, area: str, rel: str) -> bool:
        """A "modified" file whose bytes are what the copy started with (rewritten, or put back)."""
        live, pristine = slot[area] / rel, self._template(area) / rel
        try:
            if not (live.is_file() and pristine.is_file()):
                return False
            raw = pristine.read_bytes()
            if live.suffix.lower() in TEXT_EXT:
                raw = self._relocated(raw, slot)
            return live.read_bytes() == raw
        except OSError:
            return False

    def _fresh(self):
        slot = self._local.slot
        return slot["work"], slot["home"]

    def _template(self, area: str) -> Path:
        return {"root": self.template_root, "home": self.template_home, "e": self.template_e}[area]

    def _restore(self, slot: dict, area: str, kind: str, rel: str) -> None:
        live = slot[area] / rel
        pristine = self._template(area) / rel
        if kind == "added":
            if live.is_dir() and not live.is_symlink():
                self._set_aside(slot, area, live)
            elif live.exists() or live.is_symlink():
                live.unlink()
            return
        if pristine.is_dir():
            live.mkdir(parents=True, exist_ok=True)
            return
        live.parent.mkdir(parents=True, exist_ok=True)
        if live.is_dir() and not live.is_symlink():
            shutil.rmtree(live)
        elif live.exists() or live.is_symlink():
            # A synthetic wheel's media can be a hardlink to a system's file:
            # copying into it would rewrite that file too, unseen until a later
            # command in this copy got the blame. Put the original back as a new file.
            live.unlink()
        shutil.copy2(pristine, live)
        self._relocate_one(live, slot)

    @staticmethod
    def _set_aside(slot: dict, area: str, folder: Path) -> None:
        """Take a folder out of the copy at once: moved beside it (outside what
        is watched) and deleted with the rest at cleanup. Deleting a backup's
        ~500,000 files one by one took over two minutes a time."""
        import uuid

        trash = Path(slot[area]).parent / ".harness-trash"
        try:
            trash.mkdir(exist_ok=True)
            os.rename(str(folder), str(trash / uuid.uuid4().hex))
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)

    def _restore_folder(self, slot: dict, area: str, rel: str) -> None:
        """Copy a removed folder back from the template in one go, pointing its
        text files at this copy as when the copy was made."""
        live = slot[area] / rel
        if live.is_dir() and not live.is_symlink():
            self._set_aside(slot, area, live)
        live.parent.mkdir(parents=True, exist_ok=True)
        copy_tree(self._template(area) / rel, live, symlinks=True)  # migrate moves ~200,000 files
        rels = self._relocated_rels() if area == "root" else None
        if rels is not None:
            # Only the files the copy's own paths were written into, as when it was made
            # (the rest can't hold them): reading every text file back took about a minute.
            inside = rel.rstrip("/") + "/"
            for r in rels:
                if r.startswith(inside):
                    path = slot[area] / r
                    if path.is_file():
                        self._relocate_one(path, slot)
            return
        for folder, _dirs, files in os.walk(live):
            for name in files:
                if os.path.splitext(name)[1].lower() in TEXT_EXT:
                    self._relocate_one(Path(folder) / name, slot)

    def _damage(self, area: str, live: Path, kind: str, rel: str) -> List[str]:
        """What a command broke in a file it wrote (``file_checks``), judged against the template."""
        if kind == "deleted":
            return []
        in_cabinet = area == "e" or (area == "root" and rel.startswith(("Arcade/", "E/")))
        # SpinDoctor's own folder on E: (the cabinet config's backups, output, audits).
        own = (area == "e" and rel.startswith("spindoctor/")) or (area == "root" and rel.startswith("E/spindoctor/"))
        if kind == "added" and (own or not in_cabinet):
            return []  # a copy (backup, migration, report) of whatever the source held
        path = live / rel
        if not path.is_file():
            return []
        pristine = self._template(area) / rel
        before = pristine.read_bytes() if kind == "modified" and pristine.is_file() else None
        try:
            return damage(path.name, before, path.read_bytes())
        except OSError:
            return []

    def _run_chain(self, steps, work: Path, home: Path, timeout: int) -> Run:
        """A chain that starts with the backup presets' backup: with a kept backup
        it is moved in instead (a backup changes nothing but its own folder, so
        what the command does and what the run records are the same); otherwise
        the backup is made, and what it holds is noted so it can be kept after."""
        args = backup_setup(steps)
        if args is None:
            return super()._run_chain(steps, work, home, timeout)
        root = work / self.template_root.name
        target = Path(self._relocate_args([args[args.index("--target") + 1]], root)[0])
        with self._lock:
            spare, self._spare_backup = self._spare_backup, None
        if spare is not None:
            folder, held = spare
            try:
                target.mkdir(parents=True, exist_ok=True)
                os.rename(str(folder), str(target / folder.name))
            except OSError:
                spare = None
        if spare is not None:
            self.backups_reused += 1
            self._local.backup = (target / folder.name, held)
            run = super()._run_chain(steps[1:], work, home, timeout)
            binary, *template = json.loads(steps[0])
            run.output = "[harness] setup: {} (a backup made the same way for an earlier preset)\n".format(
                " ".join([binary] + template)) + run.output
            return run
        before = set(os.listdir(str(target))) if target.is_dir() else set()
        binary, *template = json.loads(steps[0])
        made = self._exec(binary, [_resolve_newest(a, root, home) for a in template], work, home, timeout)
        self.backups_made += 1
        log = "[harness] setup: {} (exit {})\n".format(made.line, made.exit_code)
        if made.exit_code != 0 or made.crashed:
            made.output = log + made.output + "\n[harness] setup step failed"
            return made
        new = sorted(set(os.listdir(str(target))) - before) if target.is_dir() else []
        if len(new) == 1 and (target / new[0]).is_dir():
            self._local.backup = (target / new[0], snapshot(target / new[0]))
        run = super()._run_chain(steps[1:], work, home, timeout)
        run.output = log + run.output
        return run

    def _keep_backup(self) -> None:
        """After its run is recorded: keep the run's backup for the next preset,
        unless the command changed anything in it (then it goes with the rest)."""
        noted = getattr(self._local, "backup", None)
        self._local.backup = None
        if noted is None:
            return
        folder, held = noted
        if not folder.is_dir() or snapshot(folder) != held:
            return
        import uuid

        store = self.base / "spare-backup" / uuid.uuid4().hex
        try:
            store.mkdir(parents=True)
            os.rename(str(folder), str(store / folder.name))
        except OSError:
            return
        with self._lock:
            old, self._spare_backup = self._spare_backup, (store / folder.name, held)
        if old is not None:
            discard(old[0].parent)

    def run(self, binary, args, timeout: int = 3600, fresh: bool = False) -> Run:
        """Run in a copy from the pool (put back afterwards), or with *fresh*
        in a new copy used once, so nothing an earlier command left can matter."""
        if fresh:
            slot = self._make_slot()
        else:
            try:
                slot = self._slots.get_nowait()
            except queue.Empty:
                slot = self._make_slot()
        self._local.slot = slot
        self._local.backup = None
        started = time.monotonic()
        try:
            run = super().run(binary, args, timeout)
            changes, damaged = [], []
            # E's changes read "E/..." wherever it lives, as when it sits inside the copy.
            prefixes = {"root": "", "home": "~/", "e": "E/"}
            for area in self._areas(slot):
                prefix = prefixes[area]
                live = slot[area]
                found = self._found(slot, area)
                # Same bytes, new date: an undo that put a file back, or a save that changed nothing.
                changes += [("rewritten" if kind == "modified" and self._same_as_template(slot, area, rel)
                             else kind, prefix + rel) for kind, rel in found]
                damaged += ["{}: {}".format(prefix + rel, problem)
                            for kind, rel in found for problem in self._damage(area, live, kind, rel)]
                # A new folder goes whole (a backup is ~500,000 files): nothing in it
                # is removed or re-read on its own.
                new_folders = {rel for kind, rel in found if kind == "added" and (live / rel).is_dir()
                               and not (live / rel).is_symlink()}
                if area == "root":
                    self._keep_backup()  # recorded above; out of the copy before it's put back
                # A removed folder (migrate moves whole wheels) comes back whole the same way.
                template = self._template(area)
                gone = {rel for kind, rel in found if kind == "deleted" and slot["snap"][area].get(rel, 0) is None
                        and (template / rel).is_dir()}
                gone = {rel for rel in gone if not _inside(rel, gone)}
                todo = [(kind, rel) for kind, rel in found
                        if not _inside(rel, new_folders) and not _inside(rel, gone) and rel not in gone]
                # Additions go first: a case-only rename (Controls.ini replaced as
                # controls.ini) is one file on Windows, so putting the old name
                # back and then removing the "added" one would delete it.
                # Deepest first, so added folders go after their files.
                for kind, rel in sorted(todo, key=lambda c: (c[0] != "added", -c[1].count("/"))):
                    if kind == "added":
                        self._restore(slot, area, kind, rel)
                for rel in sorted(gone):
                    self._restore_folder(slot, area, rel)
                for kind, rel in sorted(todo, key=lambda c: -c[1].count("/")):
                    if kind != "added":
                        self._restore(slot, area, kind, rel)
                # Only what was put back changed: re-read those, not the whole cabinet.
                _refresh(slot["snap"][area], live, [rel for _kind, rel in todo] + sorted(gone))
                watcher = slot.get("watch", {}).get(area)
                if watcher is not None:
                    watcher.settle()  # the notices of putting it back
            run.changes = changes
            run.damaged = damaged
            # How to read this run's paths as template paths (lines, output).
            run.unrelocate = [(new, old) for old, new in self._pairs(slot)]
            run.seconds = time.monotonic() - started
            return run
        finally:
            if fresh:
                self._drop_slot(slot)
            else:
                self._slots.put(slot)

    def _drop_slot(self, slot: dict) -> None:
        for watcher in slot.get("watch", {}).values():
            if watcher is not None:
                watcher.close()
        discard(slot["work"])
        if slot.get("e") is not None:
            discard(Path(slot["e"]).parent)

    def run_many(self, commands, workers: Optional[int] = None) -> List[Run]:
        return super().run_many(commands, workers=workers or self.workers)

    def cleanup(self):
        while not self._slots.empty():
            for watcher in self._slots.get_nowait().get("watch", {}).values():
                if watcher is not None:
                    watcher.close()
        super().cleanup()
        if self.e_base is not None:
            discard(self.e_base)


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
