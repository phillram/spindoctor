"""HyperSpin Main Menu editor.

The Main Menu lives at ``<hyperspin_dir>/Databases/Main Menu/Main Menu.xml``
and lists the systems shown at the top level of the cabinet UI as
``<game name="..."/>`` entries.  This module loads it, lets callers
re-order / hide / add / remove systems, and writes it back via the same
lxml round-trip used by :mod:`spindoctor.database` (lossless except for
XML comments once wheels move — see :func:`drops_comments`).

A ``MainMenu`` is structurally a HyperSpin database — it has a ``<menu>``
root with a ``<header>`` and a list of ``<game>`` children.  We keep the
order explicit (HyperSpin honors XML order for the menu wheel) and
piggy-back on :class:`spindoctor.database.HyperspinDatabase` for backup,
output-dir handling, and comment-preserving I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import Config
from .database import HyperspinDatabase, GameEntry, _lxml_etree


MAIN_MENU_FOLDER = "Main Menu"
MAIN_MENU_FILENAME = "Main Menu.xml"


@dataclass
class MainMenuEntry:
    """One system entry in the Main Menu wheel."""
    system: str
    enabled: str = "Yes"
    description: str = ""
    manufacturer: str = ""
    year: str = ""
    genre: str = ""
    # Carries unknown <game> attributes from the source XML so things like
    # HyperSpin's ``exe="true"`` on the Search entry survive load → save.
    extra_attrs: dict = field(default_factory=dict)

    @property
    def visible(self) -> bool:
        return (self.enabled or "Yes").strip().lower() != "no"


@dataclass
class MainMenu:
    """Ordered list of system entries plus the underlying database tree."""
    xml_path: Path
    entries: list[MainMenuEntry] = field(default_factory=list)
    # Keep the loaded HyperspinDatabase so save() can reuse the lxml tree
    # (which preserves the <header> and unknown attributes).
    _db: Optional[HyperspinDatabase] = None

    def index_of(self, system: str) -> int:
        """Return the 0-based index of *system*; raise KeyError otherwise."""
        key = system.strip().lower()
        for i, entry in enumerate(self.entries):
            if entry.system.strip().lower() == key:
                return i
        raise KeyError(system.strip())

    def get(self, system: str) -> MainMenuEntry:
        return self.entries[self.index_of(system)]

    def has(self, system: str) -> bool:
        try:
            self.index_of(system)
        except KeyError:
            return False
        return True

    def systems(self) -> list[str]:
        return [e.system for e in self.entries]


# ─── load / save ──────────────────────────────────────────────────────────────

def _main_menu_path(config: Config, output_dir: Optional[Path] = None) -> Path:
    db_base = (output_dir / "Databases") if output_dir else config.databases_dir
    return db_base / MAIN_MENU_FOLDER / MAIN_MENU_FILENAME


def load_main_menu(config: Config, output_dir: Optional[Path] = None) -> MainMenu:
    """Read the current Main Menu.xml and return an ordered :class:`MainMenu`.

    With *output_dir*, the one staged there, or the live one while there is none.
    """
    path = _main_menu_path(config, output_dir)
    if output_dir is not None and not path.exists():
        path = _main_menu_path(config)
    db = HyperspinDatabase(MAIN_MENU_FOLDER, path, enabled_as_attribute=True)
    db.load()

    entries: list[MainMenuEntry] = []
    for game in db.iter_xml_order():
        entries.append(_entry_from_game(game))

    return MainMenu(xml_path=path, entries=entries, _db=db)


def _entry_from_game(game: GameEntry) -> MainMenuEntry:
    return MainMenuEntry(
        system=game.name,
        enabled=(game.enabled or "Yes"),
        description=game.description or "",
        manufacturer=game.manufacturer or "",
        year=game.year or "",
        genre=game.genre or "",
        extra_attrs=dict(game.extra_attrs or {}),
    )


def _entry_to_game(entry: MainMenuEntry) -> GameEntry:
    return GameEntry(
        name=entry.system,
        description=entry.description or entry.system,
        manufacturer=entry.manufacturer,
        year=entry.year,
        genre=entry.genre,
        enabled=entry.enabled or "Yes",
        extra_attrs=dict(entry.extra_attrs or {}),
    )


def _wheels_move(menu: MainMenu) -> bool:
    """Whether *menu* has the wheels of its file in another order. One added at the end moves none."""
    names = list(dict.fromkeys(entry.system for entry in menu.entries))
    in_file = [name for name in dict.fromkeys(game.name for game in menu._db.iter_xml_order()) if name in names]
    return names[:len(in_file)] != in_file


def drops_comments(menu: MainMenu) -> bool:
    """Whether saving *menu* removes the comments between its wheels: once those
    move, a comment would stand beside another wheel than the one it is about."""
    root = menu._db._root if menu._db is not None else None
    return root is not None and any(callable(child.tag) for child in root) and _wheels_move(menu)


def save_main_menu(
    menu: MainMenu,
    config: Config,
    output_dir: Optional[Path] = None,
    *,
    backup: bool = True,
) -> Path:
    """Write *menu* back to disk in its current order.

    Saves a ``.YYYYMMDD_HHMMSS.bak`` first when ``config.backup_before_modify``
    is true and we're writing to the live file (i.e. no ``output_dir``), unless
    *backup* is off because the caller made one.  Comments stay where they are
    unless :func:`drops_comments`.
    """
    target = _main_menu_path(config, output_dir)
    db = menu._db

    # If we have a tree (file existed), put its <game> children in the exact
    # order requested.  This preserves the <header> and any unknown
    # attributes/elements lxml saw during load.
    if db is not None and db._tree is not None and db._root is not None:
        in_place = not _wheels_move(menu)
        # Keep each loaded <game> element and only move it, so its child
        # elements (<year>, <manufacturer>, anything unknown) survive; save()
        # updates the kept ones in place.
        # A name listed twice keeps one element, as load() does, at its first place.
        for el in db._shadowed_elements:
            if el in db._root:
                kept = db._game_elements.get((el.get("name") or "").strip())
                if kept is not None and list(db._root).index(kept) > list(db._root).index(el):
                    db._root.remove(kept)
                    db._root.insert(list(db._root).index(el), kept)
                db._root.remove(el)
        db._shadowed_elements.clear()
        db._duplicate_names.clear()
        db._games = {}
        for entry in menu.entries:
            db._games.setdefault(entry.system, _entry_to_game(entry))
        # Materialize additions before reordering, including a new system
        # moved between existing entries rather than left at the end.
        db._merge_into_tree()
        if not in_place:
            db.reorder_games(list(db._games))
        LET = _lxml_etree()
        if LET is not None and not in_place:
            for child in list(db._root):
                if callable(child.tag):  # lxml comment / PI nodes have callable tags
                    db._root.remove(child)
    else:
        # Fresh file path: build from scratch.
        db = HyperspinDatabase(MAIN_MENU_FOLDER, target, enabled_as_attribute=True)
        db.load()  # noop, file likely missing
        for entry in menu.entries:
            game = _entry_to_game(entry)
            db._games[game.name] = game
        menu._db = db

    use_backup = backup and config.backup_before_modify and output_dir is None
    bak_dir = Path(config.backup_dir) if getattr(config, "backup_dir", "") else None
    if output_dir is None:
        # Writing in-place — let HyperspinDatabase.save() backup the live file.
        return db.save(backup=use_backup, backup_dir=bak_dir)
    # Routed elsewhere — write to the explicit target (no backup).
    return db.save(output_path=target, backup=False)


# ─── operations ───────────────────────────────────────────────────────────────

def reorder(menu: MainMenu, system: str, position: int) -> None:
    """Move *system* to *position* (1-indexed)."""
    if position < 1:
        raise ValueError(f"position must be >= 1 (got {position})")
    src = menu.index_of(system)
    entry = menu.entries.pop(src)
    target = max(0, min(position - 1, len(menu.entries)))
    menu.entries.insert(target, entry)


def move_up(menu: MainMenu, system: str) -> None:
    idx = menu.index_of(system)
    if idx == 0:
        return
    menu.entries[idx - 1], menu.entries[idx] = menu.entries[idx], menu.entries[idx - 1]


def move_down(menu: MainMenu, system: str) -> None:
    idx = menu.index_of(system)
    if idx >= len(menu.entries) - 1:
        return
    menu.entries[idx + 1], menu.entries[idx] = menu.entries[idx], menu.entries[idx + 1]


def hide(menu: MainMenu, system: str) -> None:
    """Set ``enabled="No"`` so HyperSpin skips the system on the wheel."""
    menu.get(system).enabled = "No"


def show(menu: MainMenu, system: str) -> None:
    menu.get(system).enabled = "Yes"


def add_system(menu: MainMenu, system: str) -> bool:
    """Append *system* to the menu (idempotent).  Returns True if added."""
    system = system.strip()
    if not system:
        raise ValueError("system name is empty")
    if menu.has(system):
        return False
    menu.entries.append(MainMenuEntry(
        system=system,
        enabled="Yes",
        description=system,
    ))
    return True


def remove_system(menu: MainMenu, system: str) -> bool:
    """Delete *system* from the menu.  Returns True if removed."""
    try:
        idx = menu.index_of(system)
    except KeyError:
        return False
    menu.entries.pop(idx)
    return True


def sort_alphabetical(menu: MainMenu) -> None:
    """Sort systems alphabetically by display name (case-insensitive)."""
    menu.entries.sort(key=lambda e: (e.description or e.system).lower())


def sort_by_field(menu: MainMenu, field_name: str) -> None:
    """Sort by ``manufacturer`` or ``year``; ties broken by system name."""
    if field_name not in {"manufacturer", "year", "genre"}:
        raise ValueError(
            f"sort_by_field only supports manufacturer/year/genre (got {field_name!r})"
        )
    menu.entries.sort(
        key=lambda e: (
            (getattr(e, field_name) or "").lower(),
            (e.description or e.system).lower(),
        )
    )


def read_order_file(path: Path) -> list[str]:
    """Read a Main Menu order file: one system name per line.

    Blank lines and lines starting with ``#`` are skipped, and surrounding
    spaces and a BOM are stripped.  UTF-8, UTF-16 (what Windows PowerShell
    5.1's ``Out-File`` writes) and cp1252 files all read.
    """
    from ._text import read_windows_text

    names: list[str] = []
    for line in read_windows_text(path).splitlines():
        name = line.strip()
        if name and not name.startswith("#"):
            names.append(name)
    return names


def set_order(menu: MainMenu, order: list[str], rest_at_end: bool = False) -> list[str]:
    """Put *menu* in the order of *order*, a list of its system names.

    Names match case-insensitively; each entry keeps its own spelling,
    visibility and attributes.  Raises ``ValueError`` for a name that isn't
    on the menu or is listed twice, and for systems on the menu that *order*
    leaves out, unless *rest_at_end*: then those keep their current order
    after the listed ones.  Returns the systems that went to the end.
    """
    by_key: dict[str, MainMenuEntry] = {}
    for entry in menu.entries:
        by_key.setdefault(entry.system.strip().lower(), entry)

    placed: list[MainMenuEntry] = []
    seen: set[str] = set()
    unknown: list[str] = []
    twice: list[str] = []
    for name in order:
        key = name.strip().lower()
        if key in seen:
            twice.append(name)
            continue
        entry = by_key.get(key)
        if entry is None:
            unknown.append(name)
            continue
        seen.add(key)
        placed.append(entry)

    placed_ids = {id(e) for e in placed}
    left_out = [e for e in menu.entries if id(e) not in placed_ids]

    problems: list[str] = []
    if unknown:
        problems.append("not on the Main Menu: " + ", ".join(unknown))
    if twice:
        problems.append("listed twice: " + ", ".join(twice))
    if left_out and not rest_at_end:
        problems.append(
            "on the Main Menu but not in the list (add them, or keep them "
            "at the end with --rest end): " + ", ".join(e.system for e in left_out)
        )
    if problems:
        raise ValueError("; ".join(problems))

    menu.entries[:] = placed + left_out
    return [e.system for e in left_out]


@dataclass
class TableSave:
    """What :func:`apply_table` found besides the table's own changes."""
    at_end: list[str]       # on the menu, not in the table, and now last
    kept: list[str]         # shown or hidden elsewhere since, and left that way
    other_order: bool       # the order changed elsewhere too, and the table's replaces it


def apply_table(
    menu: MainMenu, loaded: list[tuple[str, str]], table: list[tuple[str, str]],
) -> TableSave:
    """Make the changes between *loaded* and *table* to *menu*.

    Both are ``(system, enabled)`` rows: as first read, and as edited since.
    What the rows don't change stays as *menu* has it now, so a wheel hidden,
    added or removed elsewhere in the meantime isn't put back.
    """
    def key(name: str) -> str:
        return name.strip().lower()

    def hidden(enabled: str) -> bool:
        return (enabled or "Yes").strip().lower() == "no"

    was = {key(name): hidden(enabled) for name, enabled in loaded}
    now = {key(name): enabled for name, enabled in table}
    kept: list[str] = []
    for entry in menu.entries:
        k = key(entry.system)
        if k not in now:
            continue
        if was.get(k) != hidden(now[k]):
            entry.enabled = now[k].strip() or "Yes"
        elif entry.visible == hidden(now[k]):
            kept.append(entry.system)

    if list(was) == list(now):
        return TableSave([], kept, False)
    on_menu = [key(e.system) for e in menu.entries]
    other_order = [k for k in on_menu if k in was] != [k for k in was if k in on_menu]
    at_end = set_order(menu, [k for k in now if k in on_menu], rest_at_end=True)
    return TableSave(at_end, kept, other_order)


# ─── discovery ────────────────────────────────────────────────────────────────

def discover_systems(config: Config) -> list[str]:
    """Return systems present in ``<hyperspin_dir>/Databases/`` but absent
    from the Main Menu.

    A "system" is any sub-folder of ``Databases/`` other than ``Main Menu``
    itself that holds a ``<Folder>.xml`` database file.
    """
    db_dir = config.databases_dir
    if not db_dir.exists():
        return []

    menu = load_main_menu(config)
    listed = {s.strip().lower() for s in menu.systems()}

    found: list[str] = []
    for child in sorted(db_dir.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir():
            continue
        if child.name == MAIN_MENU_FOLDER:
            continue
        # Only count it as a system if it actually has an XML database.
        if not any(child.glob("*.xml")):
            continue
        if child.name.strip().lower() in listed:
            continue
        found.append(child.name)
    return found


def system_exists_in_databases(config: Config, system: str) -> bool:
    """Return True if ``Databases/<system>/`` exists with at least one XML."""
    sys_dir = config.databases_dir / system
    if not sys_dir.is_dir():
        return False
    return any(sys_dir.glob("*.xml"))
