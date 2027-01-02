"""Hyperspin XML database read/write.

Uses ``lxml`` when available so that comments, attribute order, and any custom
elements added by HyperHQ / Don's tools survive a save round-trip.  Falls back
to ``xml.etree.ElementTree`` with a one-time warning about document-level
comments and doctypes. Both parsers preserve comments inside the root.
"""
from __future__ import annotations

import codecs
import hashlib
import html
import io
import re
import shutil
import warnings
import xml.etree.ElementTree as ET
from bisect import bisect_right
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional
from xml.sax.saxutils import escape as _xml_escape

from ._compat import et_indent
from ._text import read_windows_text_with_encoding
from ._utils import (
    atomic_write_bytes as _atomic_write_bytes, export_safe_stem, unique_path,
)

# lxml is imported lazily so PyInstaller can exclude it from the lightweight
# standalone EXEs (spindoctor-fav, spindoctor-recent, spindoctor-stats) via
# --exclude-module lxml.  The full CLI and GUI still get lxml bundled because
# they list lxml.etree as a hidden import.  Without lxml the stdlib ET fallback
# is used, preserving comments and processing instructions inside the root.
_LXML_NOT_CHECKED = object()
_LET = _LXML_NOT_CHECKED  # type: ignore


def _lxml_etree():
    """Return the lxml.etree module if available, else None."""
    global _LET
    if _LET is _LXML_NOT_CHECKED:
        try:
            from lxml import etree  # type: ignore  # noqa: PLC0415
            _LET = etree
        except ImportError:
            _LET = None
    return _LET

# Order in which fields are emitted for new <game> elements (HyperSpin convention).
# ``players`` sits next to ``rating`` — both are short, optional descriptors and
# HyperHQ-exported XMLs typically place them adjacent.
_FIELD_ORDER = (
    "description", "cloneof", "crc", "manufacturer",
    "year", "genre", "rating", "players", "enabled",
)

_LXML_WARNED = False


def _warn_no_lxml_once() -> None:
    global _LXML_WARNED
    if not _LXML_WARNED:
        _LXML_WARNED = True
        warnings.warn(
            "lxml not installed; document-level XML comments and doctypes may "
            "not be preserved on round-trip. Install with: pip install spindoctor[xml]",
            RuntimeWarning,
            stacklevel=2,
        )


_KNOWN_GAME_ATTRS = frozenset({"name", "enabled"})


@dataclass
class GameEntry:
    name: str
    description: str = ""
    cloneof: str = ""
    crc: str = ""
    manufacturer: str = ""
    year: str = ""
    genre: str = ""
    rating: str = ""
    players: str = ""
    enabled: str = "Yes"
    # Round-trip bag for attributes SpinDoctor doesn't model natively
    # (e.g. HyperSpin's ``exe="true"`` on the Search entry). Anything not in
    # _KNOWN_GAME_ATTRS is captured here on load and re-applied on save so
    # third-party / HyperHQ extensions survive a rewrite.
    extra_attrs: dict = field(default_factory=dict)
    # Serialized original element travels with clones, renames, undo snapshots,
    # and synthetic wheels. Keep unknown children and their attributes intact.
    xml_template: str = field(default="", repr=False, compare=False)

    def is_metadata_complete(self) -> bool:
        return all([self.description, self.manufacturer, self.year, self.genre])

    def missing_fields(self) -> list[str]:
        missing = []
        if not self.description:
            missing.append("description")
        if not self.manufacturer:
            missing.append("manufacturer")
        if not self.year:
            missing.append("year")
        if not self.genre:
            missing.append("genre")
        return missing


class DatabaseParseError(ValueError):
    """A wheel's database exists but can't be read (empty, cut short, not XML)."""


def unreadable_databases(systems, databases_dir: Path) -> "dict[str, str]":
    """``{system: reason}`` for each of *systems* whose database exists but can't be read.

    Commands over every wheel skip these with a warning instead of stopping at
    the first one; a wheel with no database at all is left to its command.
    """
    out = {}
    for name in systems:
        xml_path = find_database(name, databases_dir)
        if xml_path is None or not xml_path.is_file():
            continue
        try:
            HyperspinDatabase(name, xml_path).load()
        except DatabaseParseError as exc:
            out[name] = str(exc)
        except OSError as exc:
            out[name] = f"Can't read {xml_path}: {exc}"
    return out


class DuplicateGameNameError(ValueError):
    """A database with duplicate game names cannot be saved without loss."""


class HyperspinDatabase:
    def __init__(
        self,
        system_name: str,
        xml_path: Path,
        enabled_as_attribute: bool = False,
        preserve_order: bool = False,
    ):
        self.system_name = system_name
        self.xml_path = xml_path
        # Main Menu.xml uses ``<game name="..." enabled="False"/>`` (attribute),
        # while per-system game databases use ``<enabled>No</enabled>`` (child).
        # Hyperspin's two loaders honor different conventions, so callers tell
        # us which schema to read and write.
        self._enabled_as_attribute = enabled_as_attribute
        # Synthetic wheels (Recently Played, Most Played) rank their games and
        # want that ranking preserved as the on-wheel order. Setting this skips
        # the alphabetical sort in ``_write_fresh`` so insertion order wins in
        # both the fresh-file and in-place-merge save paths.
        self._preserve_order = preserve_order
        self._games: dict[str, GameEntry] = {}
        self._loaded = False
        # Tracks the parsed tree and per-game element refs for in-place updates
        # so comments / custom attributes survive round-trip.
        self._tree: Any = None
        self._root: Any = None
        self._game_elements: dict[str, Any] = {}
        # Reads keep the historical last-entry-wins view of duplicate names,
        # but saving would update one element and leave the other unchanged.
        self._duplicate_names: set[str] = set()
        self._shadowed_elements: list[Any] = []
        # What the file held when loaded: its game names in file order and
        # each entry's values, so a save that only adds games or changes
        # fields can leave the rest of the file as it is (_save_in_place).
        self._loaded_order: list[str] = []
        self._loaded_keys: dict[str, tuple] = {}

    # ── load ───────────────────────────────────────────────────────────────────

    def load(self) -> None:
        self._games.clear()
        self._game_elements.clear()
        self._duplicate_names.clear()
        self._shadowed_elements.clear()
        self._loaded_order = []
        self._loaded_keys = {}
        self._tree = self._root = None
        self._loaded = False
        if not self.xml_path.exists():
            self._loaded = True
            return
        LET = _lxml_etree()
        try:
            # Open the file ourselves and pass the handle into the
            # parser so the OS lock is released as soon as parsing
            # finishes. Passing a *path* to lxml/ET keeps the file
            # open on Windows until the tree is GC'd — which then
            # blocks any concurrent rename / save / migrate touching
            # the same XML.
            if LET is not None:
                # ``remove_blank_text=True`` strips whitespace-only text nodes
                # at parse time, which is the precondition for lxml's
                # ``pretty_print=True`` to actually re-indent on write. Without
                # it, single-line input files round-trip as single-line output.
                parser = LET.XMLParser(remove_comments=False, remove_blank_text=True)
                with open(self.xml_path, "rb") as fh:
                    self._tree = LET.parse(fh, parser)
            else:
                _warn_no_lxml_once()
                with open(self.xml_path, "rb") as fh:
                    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
                    self._tree = ET.parse(fh, parser=parser)

            self._root = self._tree.getroot()
            for game_el in self._root.findall("game"):
                name = (game_el.get("name") or "").strip()
                if not name:
                    continue
                if name in self._games:
                    self._duplicate_names.add(name)
                    self._shadowed_elements.append(self._game_elements[name])
                extras = {
                    k: v for k, v in game_el.attrib.items()
                    if k not in _KNOWN_GAME_ATTRS
                }
                self._games[name] = GameEntry(
                    name=name,
                    description=_text(game_el, "description"),
                    cloneof=_text(game_el, "cloneof"),
                    crc=_text(game_el, "crc"),
                    manufacturer=_text(game_el, "manufacturer"),
                    year=_text(game_el, "year"),
                    genre=_text(game_el, "genre"),
                    rating=_text(game_el, "rating"),
                    players=_text(game_el, "players"),
                    enabled=_read_enabled(game_el, self._enabled_as_attribute),
                    extra_attrs=extras,
                    xml_template=(LET.tostring(game_el, encoding="unicode", with_tail=False)
                                  if LET is not None else ET.tostring(game_el, encoding="unicode")),
                )
                self._game_elements[name] = game_el
                self._loaded_order.append(name)
                self._loaded_keys[name] = _entry_key(self._games[name])
        except ET.ParseError as e:
            raise DatabaseParseError(f"Failed to parse {self.xml_path}: {e}") from e
        except Exception as e:  # noqa: BLE001 - re-raise non-parse errors
            if LET is not None and isinstance(e, LET.XMLSyntaxError):
                raise DatabaseParseError(f"Failed to parse {self.xml_path}: {e}") from e
            raise
        self._loaded = True

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    # ── accessors ──────────────────────────────────────────────────────────────

    def games(self) -> dict[str, GameEntry]:
        self._ensure_loaded()
        return self._games

    def iter_xml_order(self) -> Iterator[GameEntry]:
        """Yield games in their original XML element order.

        When lxml is available, the order is derived from the parsed element
        tree rather than the insertion-order dict — this matters for the Main
        Menu XML, where HyperSpin honors wheel position by element order.
        Falls back to dict iteration (which preserves insertion order in
        Python 3.7+) when the tree is not available.
        """
        self._ensure_loaded()
        if self._root is not None:
            for game_el in self._root.findall("game"):
                name = (game_el.get("name") or "").strip()
                if name and name in self._games:
                    yield self._games[name]
        else:
            yield from self._games.values()

    @property
    def duplicate_names(self) -> frozenset[str]:
        """Game names that appear on more than one ``<game>`` element."""
        self._ensure_loaded()
        return frozenset(self._duplicate_names)

    def commented_out_names(self) -> list[str]:
        """Names of ``<game>`` entries commented out with ``<!-- -->``, in file order.

        Older builds, HyperList and hand edits hide a game that way and leave
        its file in place, so it is off the wheel on purpose, not missing.
        Every ``<game name=…>`` start tag in a comment counts, however many
        there are and whatever lines the comment spans; a comment with none
        counts for nothing. A name a listed game also has (in any case) is
        left out.
        """
        self._ensure_loaded()
        if self._root is None:
            return []
        LET = _lxml_etree()
        if LET is not None and isinstance(self._root, LET._Element):
            # lxml also keeps the comments before and after the root element.
            nodes = list(self._root.itersiblings(LET.Comment, preceding=True))[::-1]
            nodes.extend(self._root.iter(LET.Comment))
            nodes.extend(self._root.itersiblings(LET.Comment))
        else:
            nodes = list(self._root.iter(ET.Comment))
        listed = {name.lower() for name in self._games}
        names: list[str] = []
        for node in nodes:
            for name in _game_names_in(node.text or ""):
                if name.lower() not in listed:
                    listed.add(name.lower())
                    names.append(name)
        return names

    def ensure_writable(self) -> None:
        """Raise before any edit could save a database with duplicate names."""
        self._ensure_loaded()
        if self._duplicate_names:
            names = ", ".join(repr(n) for n in sorted(self._duplicate_names))
            raise DuplicateGameNameError(
                f"Duplicate game name {names} in {self.xml_path}: SpinDoctor can't tell "
                "which entry to change, so nothing was changed. Delete the extra <game> "
                "entry in a text editor, then try again."
            )

    def get(self, name: str) -> Optional[GameEntry]:
        self._ensure_loaded()
        return self._games.get(name)

    def update_game(self, game: GameEntry) -> None:
        self._ensure_loaded()
        if game.name in self._games:
            self._games[game.name] = game

    def upsert_game(self, game: GameEntry) -> None:
        self._ensure_loaded()
        self._games[game.name] = game

    def upsert_copy(self, game: GameEntry, was: Optional[GameEntry] = None) -> None:
        """:meth:`upsert_game` for a copy of an entry: a rename, a clone, an undo.

        The copy keeps the entry's attributes, but its letter-jump marker
        (``index="true"``) is blanked when its first character differs from
        that of *was*, the entry it copies (the stop belongs to the old
        letter, which :meth:`remove_game` took care of), or when another game
        in the list is already the stop for its character. So a renamed or
        cloned game never adds a second stop for a letter.
        """
        self._ensure_loaded()
        if is_letter_stop(game):
            char = letter_stop_char(game)
            moved = was is not None and letter_stop_char(was) != char
            if moved or any(g.name != game.name and is_letter_stop(g)
                            and letter_stop_char(g) == char for g in self._games.values()):
                # Blank, not delete: an attribute missing from extra_attrs
                # would come back from the entry's xml_template on save.
                attrs = dict(game.extra_attrs)
                for key in _LETTER_STOP_ATTRS:
                    if key in attrs:
                        attrs[key] = ""
                game = replace(game, extra_attrs=attrs)
        self.upsert_game(game)

    def rename_game(self, name: str, game: GameEntry) -> None:
        """Put *game*, *name*'s entry under another name, in its place in the list.

        A letter-jump marker stays with it while its first character does;
        otherwise it passes on as in :meth:`remove_game` and :meth:`upsert_copy`.
        """
        self._ensure_loaded()
        was = self._games[name]
        order = [game.name if n == name else n for n in self._games]
        if is_letter_stop(was) and letter_stop_char(was) != letter_stop_char(game):
            self._pass_letter_stop(was)
        del self._games[name]
        self.upsert_copy(game, was=was if is_letter_stop(was) else None)
        self._games = {n: self._games[n] for n in order}
        # The same XML element under the new name, so a save leaves it where it is.
        self._game_elements = {
            (game.name if n == name else n): el for n, el in self._game_elements.items()}

    def remove_game(self, name: str) -> bool:
        """Remove *name*'s entry; True when it was there.

        HyperSpin's letter jump stops only at entries marked
        ``index="true"`` (``image`` names the letter picture it shows), as a
        rule the first game of each first character. When the removed entry
        is one, its ``index`` and ``image`` move to the next game in list
        order (wrapping round to the top) that has the same first character
        (:func:`letter_stop_char`), so the letter keeps its stop. They go
        with the entry when no such game is left, or when one of them is
        already a stop.
        """
        self._ensure_loaded()
        game = self._games.get(name)
        if game is None:
            return False
        if is_letter_stop(game):
            self._pass_letter_stop(game)
        del self._games[name]
        return True

    def _pass_letter_stop(self, game: GameEntry) -> None:
        """Give *game*'s ``index`` / ``image`` to the next game with its first character."""
        order = self._list_order()
        at = order.index(game.name)
        char = letter_stop_char(game)
        same = [self._games[n] for n in order[at + 1:] + order[:at]
                if letter_stop_char(self._games[n]) == char]
        if not same or any(is_letter_stop(g) for g in same):
            return
        heir = same[0]
        attrs = dict(heir.extra_attrs or {})
        for key in _LETTER_STOP_ATTRS:
            if key in game.extra_attrs:
                attrs[key] = game.extra_attrs[key]
        # A new dict on the same entry, so a caller holding it sees the stop.
        heir.extra_attrs = attrs

    def _move_letter_stops(self) -> None:
        """Give each letter-jump stop to the first game of its character in the
        new order, as HyperList marks them.

        "The Addams Family" among the A's doesn't take the stop of "t". A
        character with several stops, or with a stop whose ``image`` is another
        one, was set up by hand and stays.
        """
        marked: dict[str, list[GameEntry]] = {}
        first: dict[str, GameEntry] = {}
        for game in self._games.values():
            char = letter_stop_char(game)
            if is_letter_stop(game):
                marked.setdefault(char, []).append(game)
            if game_sort_key(game.name, game.description)[:1] == char:
                first.setdefault(char, game)
        for char, stops in marked.items():
            old, new = stops[0], first.get(char)
            if len(stops) > 1 or new is None or new is old or (
                    old.extra_attrs.get("image") or char).strip().lower() != char:
                continue
            # New dicts on the same entries, and blanked, not deleted: see upsert_copy.
            new.extra_attrs = {**(new.extra_attrs or {}),
                               **{k: old.extra_attrs[k] for k in _LETTER_STOP_ATTRS if k in old.extra_attrs}}
            old.extra_attrs = {k: "" if k in _LETTER_STOP_ATTRS else v for k, v in old.extra_attrs.items()}

    def _list_order(self) -> list[str]:
        """Game names in the order :meth:`save` writes them: the wheel's order."""
        if self._root is None and not (self._enabled_as_attribute or self._preserve_order):
            return sorted(self._games, key=str.lower)  # as _write_fresh
        return list(self._games)

    def reorder_games(self, names: list) -> None:
        """Reorder games to match the given sequence of ROM names.

        Games not present in *names* are appended after the ordered entries
        so no entries are silently dropped.  Also physically reorders the
        XML elements so the saved file reflects the new order, and gives each
        letter's jump stop to the game that now comes first in it.
        """
        self._ensure_loaded()
        name_set = set(names)
        new_games: dict = {}
        for n in names:
            if n in self._games:
                new_games[n] = self._games[n]
        for n, g in self._games.items():
            if n not in name_set:
                new_games[n] = g
        self._games = new_games
        self._move_letter_stops()

        if self._root is not None and self._game_elements:
            ordered_els = []
            for n in names:
                if n in self._game_elements:
                    ordered_els.append(self._game_elements[n])
            for n, el in self._game_elements.items():
                if n not in name_set:
                    ordered_els.append(el)
            ordered_set = set(ordered_els)
            if len(ordered_set) != len(ordered_els):
                # Preserve the old remove error for repeated ROM names.
                for el in ordered_els:
                    self._root.remove(el)
            self._root[:] = [el for el in self._root if el not in ordered_set] + ordered_els

    def reset_games(self) -> None:
        """Drop every game from both the dict and the parsed XML tree.

        Synthetic systems (Favorites, Recently Played, Most Played) own
        their XML end-to-end and want full control over entry order on
        each rebuild. Without this, ``_merge_into_tree`` would leave
        surviving ``<game>`` elements in their original positions.
        """
        self._ensure_loaded()
        self._games.clear()
        if self._root is not None:
            removed = set(self._game_elements.values()) | set(self._shadowed_elements)
            self._root[:] = [el for el in self._root if el not in removed]
        self._game_elements.clear()
        # Every entry, including each duplicate, is now caller-supplied.
        self._shadowed_elements.clear()
        self._duplicate_names.clear()

    def iter_incomplete(self) -> Iterator[GameEntry]:
        self._ensure_loaded()
        return (g for g in self._games.values() if not g.is_metadata_complete())

    # ── save ───────────────────────────────────────────────────────────────────

    def save(
        self,
        output_path: Optional[Path] = None,
        backup: bool = True,
        backup_dir: Optional[Path] = None,
        tmp_dir: Optional[Path] = None,
    ) -> Path:
        """Persist the database to disk.

        *tmp_dir* is the scratch directory for the atomic temp file —
        pass ``config.effective_atomic_tmp_dir`` here.  When ``None``
        the temp file lands next to the target (original behavior).
        :func:`resolve_atomic_tmp_dir` handles the same-filesystem check
        so a cross-drive *tmp_dir* is silently ignored.
        """
        self.ensure_writable()
        target = output_path or self.xml_path
        target.parent.mkdir(parents=True, exist_ok=True)

        if backup and target.exists() and output_path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            if backup_dir is not None:
                subfolder = backup_dir / "HyperSpin"
                try:
                    subfolder.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise OSError(
                        f"Cannot create backup folder '{subfolder}': {exc}. "
                        f"Check that backup_dir '{backup_dir}' exists and is writable."
                    ) from exc
                bak_path = subfolder / f"{target.stem}.{stamp}.bak"
            else:
                bak_path = target.with_suffix(f".{stamp}.bak")
            try:
                shutil.copy2(target, unique_path(bak_path))
            except OSError as exc:
                raise OSError(
                    f"Cannot write backup '{bak_path}': {exc}"
                ) from exc

        # In-place merge path: an original tree exists, so update it so that
        # comments / unknown elements are preserved.
        if self._tree is not None and self._root is not None:
            if self._save_in_place(target, tmp_dir=tmp_dir):
                return target
            self._merge_into_tree()
            self._write_tree(target, tmp_dir=tmp_dir)
        else:
            self._write_fresh(target, tmp_dir=tmp_dir)

        return target

    def _save_in_place(self, target: Path,
                       tmp_dir: Optional[Path] = None) -> bool:
        """Write added games and changed fields into the file's own text.

        Re-serializing the tree re-indents every entry, turns CRLF into LF,
        rewrites the XML declaration and collapses ``<genre></genre>`` to
        ``<genre/>``. When the only edits are added games (``update-db``)
        and changed fields of existing games (``batch-edit``), each new
        ``<game>`` block goes into the original text instead, in the file's
        newline and indent style, at its A-Z place when the list is in A-Z
        order (else at the end, as before); each changed field gets its new
        text in its own element (a missing one is added next to the game's
        other fields, see :func:`_edit_game_fields`), and ``<lastlistupdate>``
        changes in place. Everything else stays byte for byte.

        Returns False, having written nothing, when an existing entry was
        removed, moved or renamed, its ``enabled`` or attributes changed, or
        the text can't be followed safely; the caller then rewrites the tree
        as before.
        """
        if self._enabled_as_attribute or self._preserve_order or not self._loaded_order:
            return False
        games = self._games
        if any(name not in games for name in self._loaded_keys):
            return False
        if [n for n in games if n in self._loaded_keys] != self._loaded_order:
            return False
        edited: dict[str, list[str]] = {}
        for name, key in self._loaded_keys.items():
            fields = _changed_fields(key, games[name])
            if fields is None:
                return False
            if fields:
                edited[name] = fields
        added = [g for n, g in games.items() if n not in self._loaded_keys]
        if any(g.extra_attrs or g.xml_template for g in added):
            return False
        try:
            text, encoding = read_windows_text_with_encoding(self.xml_path)
            declared = _DECLARED_ENCODING.match(text)
            # The Windows reader guesses UTF-8 / cp1252 for BOM-less text,
            # but XML's declaration is authoritative, for every field.
            # Keep explicit BOM codecs so UTF-16 endianness is unchanged.
            if declared and encoding not in ("utf-8-sig", "utf-16-le", "utf-16-be"):
                raw = text.encode(encoding, errors="surrogateescape")
                encoding = declared.group(1)
                text = raw.decode(encoding)
        except (OSError, UnicodeError, LookupError):
            return False
        existing = [games[n] for n in self._loaded_order]
        if edited:
            text = _edit_game_fields(text, {n: (games[n], f) for n, f in edited.items()})
            if text is None:
                return False
        new_text = _insert_game_blocks(text, existing, added)
        if new_text is None:
            return False
        try:
            payload = new_text.encode(encoding, errors="surrogateescape")
        except UnicodeEncodeError:
            return False
        # A field edit goes into text written by any tool, so read the result
        # back first: every game must hold what the tree would have written.
        if edited and not self._reads_back(payload, edited, len(added)):
            return False
        _atomic_write_bytes(target, payload, tmp_dir=tmp_dir)
        if Path(target) == Path(self.xml_path):
            self.load()
        return True

    def _reads_back(self, payload: bytes, edited: dict, added: int) -> bool:
        """Whether *payload* parses to the loaded games with *edited*'s fields changed."""
        LET = _lxml_etree()
        try:
            if LET is not None:
                root = LET.fromstring(payload, LET.XMLParser(remove_comments=False))
            else:
                root = ET.fromstring(payload)
        except Exception:  # noqa: BLE001 - any parse failure means "don't write this"
            return False
        found: dict[str, tuple] = {}
        for el in root.findall("game"):
            name = (el.get("name") or "").strip()
            if name and name not in found:
                found[name] = tuple(_text(el, f) for f in _TEXT_FIELDS)
        if len(found) != len(self._loaded_order) + added:
            return False
        for name in self._loaded_order:
            want = list(self._loaded_keys[name][1:1 + len(_TEXT_FIELDS)])
            for field_name in edited.get(name, ()):
                want[_TEXT_FIELDS.index(field_name)] = _written_value(
                    self._games[name], field_name).strip()
            if found.get(name) != tuple(want):
                return False
        return True

    # Update the existing tree in place to match self._games.
    def _merge_into_tree(self) -> None:
        attr_mode = self._enabled_as_attribute
        # 1) Update / remove existing <game> elements.
        for name, el in list(self._game_elements.items()):
            if name in self._games:
                _update_game_element(el, self._games[name], enabled_as_attribute=attr_mode)
            else:
                self._root.remove(el)
                del self._game_elements[name]

        # 2) Append new <game> elements for games not already present.
        for name, game in self._games.items():
            if name not in self._game_elements:
                el = _new_game_element(game, enabled_as_attribute=attr_mode)
                self._root.append(el)
                self._game_elements[name] = el

        # Refresh header timestamp if present.
        hdr = self._root.find("header")
        if hdr is not None:
            last = hdr.find("lastlistupdate")
            if last is not None:
                last.text = datetime.now().strftime("%Y-%m-%d")

    def _write_tree(self, target: Path,
                    tmp_dir: Optional[Path] = None) -> None:
        # HyperSpin's native Main Menu.xml has no XML declaration; emitting
        # one is tolerated by some skins but ships strictly without it.
        want_decl = not self._enabled_as_attribute
        _write_xml_tree(self._tree, target, want_decl=want_decl, tmp_dir=tmp_dir,
                        like=target if Path(target).exists() else self.xml_path)

    # Build a brand-new tree from scratch.  Used the first time a DB is created.
    def _write_fresh(self, target: Path,
                     tmp_dir: Optional[Path] = None) -> None:
        attr_mode = self._enabled_as_attribute
        LET = _lxml_etree()
        if LET is not None:
            root = LET.Element("menu")
        else:
            _warn_no_lxml_once()
            root = ET.Element("menu")

        # Main Menu native format has no <header> block — only per-system DBs do.
        if not attr_mode:
            hdr = LET.SubElement(root, "header") if LET is not None else ET.SubElement(root, "header")
            _set_text(hdr, "listname", self.system_name)
            _set_text(hdr, "lastlistupdate", datetime.now().strftime("%Y-%m-%d"))
            _set_text(hdr, "listversion", "2.0")
            _set_text(hdr, "exporterversion", "SpinDoctor")

        # Main Menu preserves the user's order (HyperSpin honors XML order
        # for the wheel); per-system DBs sort alphabetically for stability,
        # unless a caller (e.g. a ranked synthetic wheel) opts to keep order.
        if attr_mode or self._preserve_order:
            games_iter = self._games.values()
        else:
            games_iter = sorted(self._games.values(), key=lambda g: g.name.lower())
        for game in games_iter:
            _new_game_element(game, root=root, enabled_as_attribute=attr_mode)

        tree = LET.ElementTree(root) if LET is not None else ET.ElementTree(root)
        _write_xml_tree(tree, target, want_decl=not attr_mode, tmp_dir=tmp_dir)


# ─── helpers ───────────────────────────────────────────────────────────────────


def _file_style(path: Optional[Path]) -> tuple:
    """(UTF-8 BOM?, CRLF?) of an existing file, so a rewrite can keep them."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(65536)
    except (OSError, TypeError):
        return False, False
    return head.startswith(codecs.BOM_UTF8), b"\r\n" in head


def _write_xml_tree(tree, target: Path, *, want_decl: bool = True,
                    tmp_dir: Optional[Path] = None, like: Optional[Path] = None) -> None:
    """Serialize either XML backend without changing its declaration policy.

    With *like* (the file being replaced), the result keeps that file's UTF-8
    BOM and CRLF line endings: HyperSpin databases are usually CRLF, and a
    rewrite that turned them into LF or dropped the BOM changed every line
    for tools that compare or read them.
    """
    LET = _lxml_etree()
    if LET is not None and isinstance(tree, LET._ElementTree):
        xml_bytes = LET.tostring(
            tree,
            pretty_print=True,
            xml_declaration=want_decl,
            encoding="UTF-8" if want_decl else None,
        )
    else:
        et_indent(tree)
        buf = io.BytesIO()
        if want_decl:
            buf.write(b'<?xml version="1.0"?>\n')
        tree.write(buf, encoding="utf-8", xml_declaration=False)
        xml_bytes = buf.getvalue()
    bom, crlf = _file_style(like)
    if crlf:
        xml_bytes = xml_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    if bom and not xml_bytes.startswith(codecs.BOM_UTF8):
        xml_bytes = codecs.BOM_UTF8 + xml_bytes
    _atomic_write_bytes(target, xml_bytes, tmp_dir=tmp_dir)


def find_database(system_name: str, databases_dir: Path) -> Optional[Path]:
    """Locate the XML database file for a system."""
    system_db_dir = databases_dir / system_name
    if not system_db_dir.exists():
        return None
    candidates = list(system_db_dir.glob("*.xml"))
    if not candidates:
        return None
    for c in candidates:
        if c.stem.lower() == system_name.lower():
            return c
    return candidates[0]


def load_database(system_name: str, databases_dir: Path) -> HyperspinDatabase:
    xml_path = find_database(system_name, databases_dir)
    if xml_path is None:
        xml_path = databases_dir / system_name / f"{system_name}.xml"
    db = HyperspinDatabase(system_name, xml_path)
    db.load()
    return db


@dataclass(frozen=True)
class GameList:
    """What a wheel's database lists, from :func:`read_games`: to read only, as
    other callers may be handed the same one."""
    games: dict[str, GameEntry]
    commented_out: list[str]    # HyperspinDatabase.commented_out_names()


# {database file: (digest of its contents, its games)} while games_kept() is on.
_KEPT_GAMES: ContextVar[Optional[dict[str, tuple[bytes, GameList]]]] = ContextVar("kept_games", default=None)


@contextmanager
def games_kept() -> Iterator[None]:
    """Inside it, :func:`read_games` loads each database once: for a report
    whose checks each go through every wheel."""
    token = _KEPT_GAMES.set({})
    try:
        yield
    finally:
        _KEPT_GAMES.reset(token)


def read_games(system_name: str, databases_dir: Path) -> GameList:
    """The games of a wheel's database, for a caller that won't save it.
    Raises what :func:`load_database` raises.

    Kept ones go by the file's contents, not its date, which FAT and exFAT
    drives keep to 2 seconds. Only the games are kept: a whole loaded database
    takes about six times the memory."""
    kept = _KEPT_GAMES.get()
    xml_path = find_database(system_name, databases_dir) if kept is not None else None
    digest = b""
    if kept is not None and xml_path is not None:
        digest = hashlib.blake2b(xml_path.read_bytes(), digest_size=16).digest()
        found = kept.get(str(xml_path))
        if found is not None and found[0] == digest:
            return found[1]
    db = load_database(system_name, databases_dir)
    games = GameList(db.games(), db.commented_out_names())
    if kept is not None and xml_path is not None:
        for game in games.games.values():
            game.xml_template = ""      # only a save needs it
        kept[str(xml_path)] = (digest, games)
    return games


def _text(el, tag: str) -> str:
    child = el.find(tag)
    if child is not None and child.text:
        return child.text.strip()
    return ""


def _set_text(parent, tag: str, text: str):
    """Append a child <tag>text</tag> to ``parent`` and return it."""
    LET = _lxml_etree()
    if LET is not None and hasattr(parent, "nsmap"):
        el = LET.SubElement(parent, tag)
    else:
        el = ET.SubElement(parent, tag)
    el.text = text or ""
    return el


def _update_game_element(el, game: "GameEntry", enabled_as_attribute: bool = False) -> None:
    """Update text on existing field children; add any missing fields.

    When ``enabled_as_attribute`` is True (Main Menu.xml), the entry uses
    HyperSpin's native minimal format: ``<game name="..." />`` with no child
    elements. ``enabled="False"`` is written ONLY when the system is hidden;
    visible systems have no ``enabled`` attribute at all (matching the format
    HyperSpin itself ships). Any legacy ``<enabled>`` child is stripped so
    files migrate forward, and unknown attributes (e.g. ``exe="true"`` on the
    Search entry) are preserved via ``game.extra_attrs``.
    """
    if enabled_as_attribute:
        if el.get("name") != game.name:
            el.set("name", game.name)
        if _enabled_to_bool_str(game.enabled or "Yes") == "False":
            el.set("enabled", "False")
        elif "enabled" in el.attrib:
            del el.attrib["enabled"]
        stale = el.find("enabled")
        if stale is not None:
            el.remove(stale)
        for key, value in (game.extra_attrs or {}).items():
            if key in _KNOWN_GAME_ATTRS:
                continue
            el.set(key, value)
        return

    el.set("name", game.name)
    if "enabled" in el.attrib:
        # Per-system databases: HyperSpin reads the ``<enabled>`` child;
        # a stray attribute is meaningless and confuses validators.
        del el.attrib["enabled"]
    for field_name in _FIELD_ORDER:
        value = getattr(game, field_name, "") or ""
        # Preserve description fallback to game name (HyperSpin requires a value).
        if field_name == "description" and not value:
            value = game.name
        if field_name == "enabled" and not value:
            value = "Yes"
        child = el.find(field_name)
        if child is None:
            # Skip optional fields that have no value rather than emitting
            # empty placeholder elements.  ``players`` is an opt-in tag and
            # adding ``<players></players>`` would be misleading.
            if field_name == "players" and not value:
                continue
            _set_text(el, field_name, value)
        else:
            # Do not normalize unchanged text, including mixed content used by
            # third-party tools. An actual field edit changes only its text.
            if _text(el, field_name) != value:
                child.text = value
    for key, value in (game.extra_attrs or {}).items():
        if key in _KNOWN_GAME_ATTRS:
            continue
        el.set(key, value)


# ─── letter-jump stops ────────────────────────────────────────────────────────

# HyperSpin's letter jump (its skip keys) stops only at entries marked
# index="true"; image="<character>" names the Images\Letters picture shown.
# HyperList marks the first game of each first character this way.
_LETTER_STOP_ATTRS = ("index", "image")


def letter_stop_char(game: "GameEntry") -> str:
    """The first character *game* is filed under for HyperSpin's letter jump.

    The first character of its description (its name when it has none), in
    lower case: what ``doctor``'s letter-art check reads, and what the
    ``image`` of HyperList's markers holds. Each digit and symbol is a
    character of its own, and "The ..." goes under "t" (unlike the "Sort by
    Letter" buckets of :func:`_letter_bucket`).
    """
    text = (game.description or "").strip() or (game.name or "").strip()
    return text[:1].lower()


def is_letter_stop(game: "GameEntry") -> bool:
    """Whether *game*'s entry is a letter-jump stop (``index="true"``)."""
    return str((game.extra_attrs or {}).get("index", "")).strip().lower() == "true"


# ─── secondary sort databases ─────────────────────────────────────────────────

# HyperSpin reads these per-system sub-folders to build "Sort by …" wheels.
SORT_AXES: tuple[str, ...] = ("genre", "manufacturer", "year", "letter")


def _letter_bucket(name: str) -> str:
    """Return the alphabetical bucket for *name* — A–Z, "0–9" for digits, "#" else."""
    if not name:
        return "#"
    first = name.lstrip().lstrip("[(").lstrip()[:1].upper()
    if first.isalpha():
        return first
    if first.isdigit():
        return "0-9"
    return "#"


def _bucket_value(game: "GameEntry", axis: str) -> str:
    if axis == "genre":
        return (game.genre or "").strip()
    if axis == "manufacturer":
        return (game.manufacturer or "").strip()
    if axis == "year":
        return (game.year or "").strip()
    if axis == "letter":
        return _letter_bucket(game.description or game.name)
    return ""


def write_sort_databases(
    system_name: str,
    games: list["GameEntry"],
    databases_dir: Path,
    *,
    axes: tuple[str, ...] = SORT_AXES,
    overwrite: bool = False,
    tmp_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> dict[str, list[Path]]:
    """Write per-axis HyperSpin sort databases for *system_name*.

    Files go to ``<databases_dir>/<system_name>/<Axis>/<Bucket>.xml`` where
    *Axis* is one of "Genre", "Manufacturer", "Year", "Letter".  Each XML
    lists the games belonging to that bucket.

    By default existing files are skipped (so user-curated lists survive).
    Pass ``overwrite=True`` to replace them.

    *tmp_dir* is the scratch directory for atomic temp files — pass
    ``config.effective_atomic_tmp_dir`` so writes land on the same
    filesystem as the target and ``os.replace`` stays atomic.

    Returns a dict {axis: [written_paths]}. With *dry_run*, those are the files
    it would write, and nothing is created.
    """
    written: dict[str, list[Path]] = {a: [] for a in axes}
    sys_dir = databases_dir / system_name

    for axis in axes:
        if axis not in SORT_AXES:
            continue
        buckets: dict[str, list["GameEntry"]] = {}
        for g in games:
            value = _bucket_value(g, axis)
            if not value:
                continue
            buckets.setdefault(value, []).append(g)

        if not buckets:
            continue

        axis_dir = sys_dir / axis.capitalize()
        if not dry_run:
            axis_dir.mkdir(parents=True, exist_ok=True)

        for bucket_name, bucket_games in buckets.items():
            safe = _safe_bucket_filename(bucket_name)
            out_path = axis_dir / f"{safe}.xml"
            if out_path.exists() and not overwrite:
                continue
            if dry_run:
                written[axis].append(out_path)
                continue

            root = ET.Element("menu")
            hdr = ET.SubElement(root, "header")
            _set_text(hdr, "listname", f"{system_name} — {axis}: {bucket_name}")
            _set_text(hdr, "lastlistupdate", datetime.now().strftime("%Y-%m-%d"))
            _set_text(hdr, "listversion", "2.0")
            _set_text(hdr, "exporterversion", "SpinDoctor")

            for g in sorted(bucket_games, key=lambda x: (x.description or x.name).lower()):
                _new_game_element(g, root=root)

            tree = ET.ElementTree(root)
            _write_xml_tree(tree, out_path, tmp_dir=tmp_dir)
            written[axis].append(out_path)

    return written


def _safe_bucket_filename(name: str) -> str:
    """Sanitize a bucket value so it's a legal Windows/macOS/Linux filename."""
    return export_safe_stem(name)


def _new_game_element(game: "GameEntry", root=None, enabled_as_attribute: bool = False):
    """Build a fresh <game> element.

    For Main Menu (``enabled_as_attribute=True``), produces HyperSpin's
    native minimal format: ``<game name="..."/>`` with ``enabled="False"``
    only when hidden, and no child elements. Unknown attributes are carried
    over from ``game.extra_attrs`` so HyperSpin-specific attrs like
    ``exe="true"`` on the Search entry survive a rewrite.

    For per-system databases (``enabled_as_attribute=False``), produces the
    full HyperHQ schema with ``<description>``, ``<manufacturer>``, etc.
    """
    LET = _lxml_etree()
    if game.xml_template:
        raw = game.xml_template.encode("utf-8")
        if LET is not None and (root is None or hasattr(root, "nsmap")):
            el = LET.fromstring(raw, parser=LET.XMLParser(remove_comments=False))
        else:
            parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
            el = ET.fromstring(raw, parser=parser)
        el.tail = None
        _update_game_element(el, game, enabled_as_attribute=enabled_as_attribute)
        if root is not None:
            root.append(el)
        return el
    if LET is not None and (root is None or hasattr(root, "nsmap")):
        if root is not None:
            el = LET.SubElement(root, "game")
        else:
            el = LET.Element("game")
    else:
        if root is not None:
            el = ET.SubElement(root, "game")
        else:
            el = ET.Element("game")

    _update_game_element(el, game, enabled_as_attribute=enabled_as_attribute)
    return el


def _enabled_to_bool_str(value: str) -> str:
    """Map internal Yes/No (and tolerated True/False) → HyperHQ True/False."""
    v = (value or "").strip().lower()
    if v in ("no", "false", "0", "off"):
        return "False"
    return "True"


def _read_enabled(game_el, enabled_as_attribute: bool) -> str:
    """Return the entry's enabled state as the internal Yes/No string.

    Accepts both the attribute form (``enabled="False"``) and the child-element
    form (``<enabled>No</enabled>``) regardless of mode, so files written by
    older SpinDoctor builds or third-party tools still load cleanly.
    """
    if enabled_as_attribute:
        attr = (game_el.get("enabled") or "").strip()
        if attr:
            return "No" if attr.lower() in ("false", "no", "0", "off") else "Yes"
    child_text = _text(game_el, "enabled")
    if child_text:
        return "No" if child_text.strip().lower() in ("no", "false", "0", "off") else "Yes"
    attr = (game_el.get("enabled") or "").strip()
    if attr:
        return "No" if attr.lower() in ("false", "no", "0", "off") else "Yes"
    return "Yes"


# ─── adding games without rewriting the list ──────────────────────────────────

def _entry_key(game: "GameEntry") -> tuple:
    """Everything a save writes for *game*, to tell whether it was edited."""
    return (game.name, game.description, game.cloneof, game.crc, game.manufacturer,
            game.year, game.genre, game.rating, game.players, game.enabled,
            tuple(sorted((game.extra_attrs or {}).items())))


# The text fields _entry_key holds after the name, in its order: the ones a
# save can change in the file's own text (_edit_game_fields).
_TEXT_FIELDS = ("description", "cloneof", "crc", "manufacturer", "year", "genre",
                "rating", "players")


def _changed_fields(loaded: tuple, game: "GameEntry") -> Optional[list[str]]:
    """The text fields of *game* that differ from its *loaded* key.

    None when its name, ``enabled`` or attributes changed too.
    """
    now = _entry_key(game)
    if now[0] != loaded[0] or now[1 + len(_TEXT_FIELDS):] != loaded[1 + len(_TEXT_FIELDS):]:
        return None
    return [f for i, f in enumerate(_TEXT_FIELDS, 1) if now[i] != loaded[i]]


def _written_value(game: "GameEntry", field_name: str) -> str:
    """The text ``_update_game_element`` writes for *field_name*."""
    value = getattr(game, field_name, "") or ""
    if field_name == "description" and not value:
        value = game.name  # HyperSpin needs a description
    return value


def _child_elements(masked: str, lo: int, hi: int, tag: str) -> Optional[list[tuple]]:
    """``(start, end, content_start, content_end)`` of each ``<tag>`` in ``masked[lo:hi]``.

    *content_start* is None for ``<tag/>``. None when a ``<tag>`` isn't closed.
    """
    found = []
    opening = re.compile(r"<%s(?=[\s/>])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>" % tag)
    closing = re.compile(r"</%s\s*>" % tag)
    pos = lo
    while True:
        m = opening.search(masked, pos, hi)
        if m is None:
            return found
        if m.group(0).endswith("/>"):
            found.append((m.start(), m.end(), None, None))
            pos = m.end()
            continue
        close = closing.search(masked, m.end(), hi)
        if close is None:
            return None
        found.append((m.start(), close.end(), m.end(), close.start()))
        pos = close.end()


def _edit_game_fields(text: str, edits: dict) -> Optional[str]:
    """Return *text* with each game's changed fields written in, or None.

    *edits* maps a game name to ``(GameEntry, [field, ...])``. A field's
    element gets its new text between its own tags (``<year/>`` becomes
    ``<year>1994</year>``); a missing element goes right after the game's
    field before it in HyperSpin's order (else right before the one after
    it), on its own line when that field has one. None, so the tree is
    rewritten instead, when a game's element can't be found, a field is
    there twice, holds markup (a comment, CDATA, a child), or a missing one
    has no other field to go beside.
    """
    spans = _game_spans(text)
    if spans is None:
        return None
    masked = _XML_NOT_MARKUP.sub(lambda m: " " * len(m.group(0)), text)
    replacements = []  # (start, end, order, new text)
    done = set()
    for start, end, name in spans:
        if name not in edits:
            continue
        if name in done:
            return None
        done.add(name)
        game, fields = edits[name]
        head = _GAME_START_TAG.match(masked, start)
        if head is None or head.group(0).endswith("/>"):
            return None
        lo, hi = head.end(), masked.rfind("</game", start, end)
        sample = text[start:end]
        nl = "\r\n" if "\r\n" in sample or ("\n" not in sample and "\r\n" in text) else "\n"
        present = {}
        for tag in _FIELD_ORDER:
            elements = _child_elements(masked, lo, hi, tag)
            if elements is None or len(elements) > 1:
                if tag in fields:
                    return None
                continue
            if elements:
                present[tag] = elements[0]
        for field_name in fields:
            order = _FIELD_ORDER.index(field_name)
            value = _xml_escape(_written_value(game, field_name))
            if field_name in present:
                el_start, el_end, c_start, c_end = present[field_name]
                if c_start is None:
                    tag_text = re.sub(r"\s*/>\Z", ">", text[el_start:el_end])
                    replacements.append((el_start, el_end, order,
                                         f"{tag_text}{value}</{field_name}>"))
                elif "<" in text[c_start:c_end]:
                    return None
                else:
                    replacements.append((c_start, c_end, order, value))
                continue
            if field_name == "players" and not value:
                continue  # as _update_game_element: no empty <players>
            element = f"<{field_name}>{value}</{field_name}>"
            before = [present[t] for t in _FIELD_ORDER[:order] if t in present]
            after = [present[t] for t in _FIELD_ORDER[order + 1:] if t in present]
            if before:
                anchor = max(before, key=lambda e: e[1])
                line = _own_line_start(text, anchor[0])
                lead = nl + text[line:anchor[0]] if line is not None else ""
                replacements.append((anchor[1], anchor[1], order, lead + element))
            elif after:
                anchor = min(after, key=lambda e: e[0])
                line = _own_line_start(text, anchor[0])
                trail = nl + text[line:anchor[0]] if line is not None else ""
                replacements.append((anchor[0], anchor[0], order, element + trail))
            else:
                return None
    if done != set(edits):
        return None
    # At one spot, an insertion comes before a replaced element, and earlier
    # fields come before later ones.
    return _with_edits(text, [(start, end, new) for start, end, _order, new in
                              sorted(replacements, key=lambda r: r[:3])])


def _with_edits(text: str, edits: "list[tuple[int, int, str]]") -> str:
    """*text* with every (start, end, new text) of *edits* in place. They are in
    the order they come in *text*, and none overlap."""
    pieces = []
    done = 0
    for start, end, new in edits:
        pieces += (text[done:start], new)
        done = end
    pieces.append(text[done:])
    return "".join(pieces)


_DECLARED_ENCODING = re.compile(r"""\A\ufeff?<\?xml[^>]*\bencoding\s*=\s*["']([^"']+)["']""")
# Comments, CDATA and processing instructions, blanked out (same length) so a
# commented-out <game> is never taken for a real one.
_XML_NOT_MARKUP = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>", re.S)
_GAME_START_TAG = re.compile(r"""<game(?=[\s/>])(?:[^>"']|"[^"]*"|'[^']*')*>""")
_GAME_END_TAG = re.compile(r"</game\s*>")
_NAME_ATTR = re.compile(r"""\sname\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_LAST_LIST_UPDATE = re.compile(r"(<lastlistupdate(?:\s[^>]*)?>)([^<]*)(</lastlistupdate\s*>)")
_SORT_ARTICLES = ("the ", "a ", "an ")


def _wheel_sort_key(value: str) -> str:
    """The key ``game sort`` orders a wheel by: lower case, leading article dropped."""
    lower = value.lower()
    for article in _SORT_ARTICLES:
        if lower.startswith(article):
            return lower[len(article):]
    return lower


def game_sort_key(name: str, description: str = "", by: str = "description") -> str:
    """What a game is sorted by on an A to Z wheel: its title, or its ROM name when
    *by* is ``"name"`` or it has no title."""
    return _wheel_sort_key((description if by == "description" else "").strip() or name.strip())


def _longest_az_run(keys: list[str]) -> list[int]:
    """Indices of a longest A-Z (non-decreasing) run through *keys*, in order."""
    tails: list[int] = []      # tails[k]: last index of the best run of length k + 1
    tail_keys: list[str] = []
    prev = [-1] * len(keys)
    for i, key in enumerate(keys):
        j = bisect_right(tail_keys, key)
        if j:
            prev[i] = tails[j - 1]
        if j == len(tails):
            tails.append(i)
            tail_keys.append(key)
        else:
            tails[j] = i
            tail_keys[j] = key
    run = []
    i = tails[-1] if tails else -1
    while i != -1:
        run.append(i)
        i = prev[i]
    return run[::-1]


def _game_spans(text: str) -> Optional[list[tuple[int, int, str]]]:
    """(start, end, name) of each top-level ``<game>`` element in *text*."""
    masked = _XML_NOT_MARKUP.sub(lambda m: " " * len(m.group(0)), text)
    spans = []
    pos = 0
    for m in _GAME_START_TAG.finditer(masked):
        if m.start() < pos:
            continue
        if m.group(0).endswith("/>"):
            end = m.end()
        else:
            close = _GAME_END_TAG.search(masked, m.end())
            if close is None:
                return None
            # Unknown children can themselves contain <game>. The first
            # closing tag would then belong to that child, not this entry.
            if _GAME_START_TAG.search(masked, m.end(), close.start()) is not None:
                return None
            end = close.end()
        named = _NAME_ATTR.search(m.group(0))
        name = ""
        if named:
            raw = named.group(1) if named.group(1) is not None else named.group(2)
            name = html.unescape(raw).strip()
        spans.append((m.start(), end, name))
        pos = end
    return spans


def _game_names_in(text: str) -> list[str]:
    """The ``name`` of each ``<game …>`` start tag in *text* (a comment's text)."""
    names = []
    for m in _GAME_START_TAG.finditer(text):
        named = _NAME_ATTR.search(m.group(0))
        if named:
            raw = named.group(1) if named.group(1) is not None else named.group(2)
            name = html.unescape(raw).strip()
            if name:
                names.append(name)
    return names


def _own_line_start(text: str, index: int) -> Optional[int]:
    """Start of *index*'s line when only spaces or tabs come before it there."""
    start = text.rfind("\n", 0, index) + 1
    return start if text[start:index].strip(" \t") == "" else None


def _game_block(game: "GameEntry", indent: str, child: str, nl: str,
                multiline: bool) -> str:
    """A new ``<game>`` element, fields as ``_update_game_element`` writes them."""
    parts = []
    for field_name in _FIELD_ORDER:
        value = getattr(game, field_name, "") or ""
        if field_name == "description" and not value:
            value = game.name
        if field_name == "enabled" and not value:
            value = "Yes"
        if field_name == "players" and not value:
            continue
        parts.append(f"<{field_name}>{_xml_escape(value)}</{field_name}>")
    head = '<game name="{}">'.format(_xml_escape(game.name, {'"': "&quot;"}))
    if not multiline:
        return head + "".join(parts) + "</game>"
    return head + "".join(nl + child + p for p in parts) + nl + indent + "</game>"


def _insert_game_blocks(text: str, existing: list["GameEntry"],
                        added: list["GameEntry"]) -> Optional[str]:
    """Return *text* with *added* written in, or None if its layout can't be followed.

    *existing* are the file's games in file order; the text must hold exactly
    those, each starting its own line.
    """
    spans = _game_spans(text)
    if spans is None or [s[2] for s in spans if s[2]] != [g.name for g in existing]:
        return None
    if any(not name for _start, _end, name in spans):
        return None
    first_start, first_end, _name = spans[0]
    if _own_line_start(text, first_start) is None:
        return None
    indent = text[_own_line_start(text, first_start):first_start]
    sample = text[first_start:first_end]
    if "\r\n" in sample or ("\n" not in sample and "\r\n" in text):
        nl = "\r\n"
    else:
        nl = "\n"
    multiline = "\n" in sample
    child = None
    if multiline:
        inner = re.search(r"\n([ \t]*)<(?!/game)", sample)
        child = inner.group(1) if inner else None
    if child is None:
        child = indent + ("\t" if indent.startswith("\t") else "  ")

    # A-Z place when the list is in A-Z order, by title or else by ROM name.
    # Real lists often have a stray entry or two (another tool's sort, a game
    # added at the end by hand), so the order is read from the longest A-Z
    # run through the list, and the list counts as A-Z when at most 1 entry in
    # 20 is off it. New games go next to the run's entries; a list that isn't
    # A-Z gets them at the end, as before.
    after_last = len(spans) - 1
    placed: dict[tuple[str, int], list["GameEntry"]] = {}
    best = None
    for field_name in ("description", "name"):
        keys = [_wheel_sort_key(getattr(g, field_name) or g.name) for g in existing]
        run = _longest_az_run(keys)
        if len(keys) - len(run) <= len(keys) // 20 and (best is None or len(run) > len(best[2])):
            best = (field_name, keys, run)
    if best is None:
        placed[("after", after_last)] = list(added)
    else:
        field_name, keys, run = best
        run_keys = [keys[i] for i in run]

        def new_key(g):
            return _wheel_sort_key(getattr(g, field_name) or g.name)

        for game in sorted(added, key=new_key):
            j = bisect_right(run_keys, new_key(game))
            spot = ("before", run[j]) if j < len(run) else ("after", run[-1])
            placed.setdefault(spot, []).append(game)

    edits = []  # (start, end, replacement), none overlapping
    for (where, idx), games in placed.items():
        blocks = [_game_block(g, indent, child, nl, multiline) for g in games]
        if where == "before":
            at = _own_line_start(text, spans[idx][0])
            if at is None:
                return None
            edits.append((at, at, "".join(indent + b + nl for b in blocks)))
        else:
            at = spans[idx][1]
            edits.append((at, at, "".join(nl + indent + b for b in blocks)))
    # The header comes before the first game, so before every insertion.
    head = _XML_NOT_MARKUP.sub(lambda m: " " * len(m.group(0)), text[:first_start])
    stamp = _LAST_LIST_UPDATE.search(head)
    if stamp is not None:
        edits.append((stamp.start(2), stamp.end(2), datetime.now().strftime("%Y-%m-%d")))
    return _with_edits(text, sorted(edits, key=lambda e: e[0]))
