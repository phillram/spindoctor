"""The files that name a game besides its ROM, its media and its wheel's database.

``rename`` edits them too, or the game loses what they hold under its old name:

* favorites: SpinDoctor's own list, the wheel's ``favorites.txt`` and its
  ``<System>_Favorites.ini``;
* RocketLauncher's play statistics, which Most Played and Recently Played read;
* its section in the wheel's ``Games.ini`` and in module INIs, such as the
  launch settings in ``Modules\\PCLauncher\\<System>.ini``;
* genre lists and sort wheels: the other XML files in the wheel's database folder.

Every edit changes the name and nothing else, so it can be undone on a file
that was changed again since.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from xml.sax.saxutils import escape as _xml_escape

from . import favorites, statsclear
from ._text import decode_windows_text
from .config import Config
from .database import _DECLARED_ENCODING, find_database
from .playtime import balanced_name, stat_files
from .rl_rom_paths import _RomLookup

_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_GAME_NAME_RE = re.compile(r"""(<game\b[^>]*?\sname\s*=\s*)(["'])(.*?)\2""", re.DOTALL)
_GAME_TABLES = {*statsclear._TOP_TEN, "last_played_games"}
_SLOT_RE = re.compile(r"(\s*(\d+)_(system|name|description)\s*=\s*)(.*?)(\s*)\Z", re.IGNORECASE | re.DOTALL)


class NameTaken(ValueError):
    """The file already has settings of its own for the new name."""


@dataclass
class NameEdit:
    """One file that names the game, and how it does: a key of ``_EDITS``."""
    path: Path
    how: str
    what: str  # what a person calls it


def _same(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


# ─── one editor per kind of file ─────────────────────────────────────────────


def _header(line: str) -> Optional[str]:
    text = line.strip().lstrip("\ufeff")
    return text[1:text.rindex("]")] if text.startswith("[") and "]" in text else None


def _rename_sections(text: str, old: str, new: str, _system: str) -> str:
    """Every ``[old]`` header, with what follows its ``]`` kept."""
    lines = _LINE_RE.findall(text)
    found = [i for i, line in enumerate(lines) if _header(line) is not None and _same(_header(line), old)]
    if found and not _same(old, new) and any(_same(_header(line) or "", new) for line in lines):
        raise NameTaken(new)
    for i in found:
        line = lines[i]
        lines[i] = line[:line.index("[") + 1] + new + line[line.rindex("]"):]
    return "".join(lines)


def _blocks(text: str) -> "list[tuple[str, str]]":
    """``(section, its lines)`` in order; "" for what stands before the first."""
    out = [("", "")]
    for line in _LINE_RE.findall(text):
        name = _header(line)
        if name is not None:
            out.append((name, line))
        else:
            out[-1] = (out[-1][0], out[-1][1] + line)
    return out


def _copy_section(text: str, old: str, new: str, _system: str) -> str:
    """``[new]`` with the settings of ``[old]``, which stays: a module's own INI
    serves every wheel, and another one may have a game of that name."""
    blocks = _blocks(text)
    found = [block for name, block in blocks if name and _same(name, old)]
    if not found or _same(old, new):
        return text
    if any(name and _same(name, new) for name, _block in blocks):
        raise NameTaken(new)
    newline = "\r\n" if "\r\n" in text else "\n"
    added = "".join(_rename_sections(block.lstrip("\ufeff"), old, new, "") for block in found)
    return text + ("" if text.endswith(("\n", "\r")) else newline) + added


def _drop_section(text: str, old: str, _new: str, _system: str) -> str:
    """Undoes :func:`_copy_section`, called with the names the other way round."""
    return "".join(block for name, block in _blocks(text) if not name or not _same(name, old))


def why_copy_stays(current: bytes, renamed: bytes, old: str, new: str) -> str:
    """Why undo must leave the ``[new]`` section that :func:`_copy_section` put in
    *renamed*, now that the file is *current*, or ""."""
    def settings(data: bytes, name: str) -> "list[str]":
        return [line.strip() for section, block in _blocks(_decode(data, "module-section")[0])
                if section and _same(section, name) for line in block.splitlines() if line.strip()]

    now = settings(current, new)
    if now and now != settings(renamed, new):
        return f"its settings for '{new}' were changed after the rename"
    if now and not settings(current, old):
        return f"its settings for '{old}' are gone, so the ones for '{new}' are all that is left"
    return ""


def _rename_lines(text: str, old: str, new: str, _system: str) -> str:
    """Each line that is *old* and nothing else."""
    lines = _LINE_RE.findall(text)
    found = [i for i, line in enumerate(lines) if _same(line.lstrip("\ufeff"), old)]
    if found and not _same(old, new) and any(_same(line.lstrip("\ufeff"), new) for line in lines):
        raise NameTaken(new)
    for i in found:
        bare = lines[i].lstrip("\ufeff").strip()
        lines[i] = lines[i].replace(bare, new, 1)
    return "".join(lines)


def _rename_entries(text: str, old: str, new: str, _system: str) -> str:
    """The ``name`` of each ``<game>`` in a HyperSpin list."""
    names = [html.unescape(m.group(3)) for m in _GAME_NAME_RE.finditer(text)]
    if not _same(old, new) and any(_same(n, old) for n in names) and any(_same(n, new) for n in names):
        raise NameTaken(new)
    written = _xml_escape(new, {'"': "&quot;", "'": "&apos;"})
    return _GAME_NAME_RE.sub(
        lambda m: (m.group(1) + m.group(2) + written + m.group(2)
                   if _same(html.unescape(m.group(3)), old) else m.group(0)), text)


def _rename_store(text: str, old: str, new: str, system: str) -> str:
    """SpinDoctor's favorites: the game's entry, and its title when that is its name."""
    data = json.loads(text)
    entries = [e for e in data.get("entries") or [] if _same(e.get("system", ""), system)]
    mine = [e for e in entries if e.get("rom_name") == old]
    if not mine:
        return text
    if any(e.get("rom_name") == new for e in entries):
        raise NameTaken(new)
    for entry in mine:
        entry["rom_name"] = new
        if entry.get("display_name") == old:
            entry["display_name"] = new
    origins = data.get("marked_in")
    for origin in origins if isinstance(origins, list) else ():
        if isinstance(origin, dict) and _same(str(origin.get("system")), system) and origin.get("rom_name") == old:
            origin["rom_name"] = new
    return json.dumps(data, indent=2)


def _rename_statistics(text: str, old: str, new: str, system: str) -> str:
    """The game's section, and its slots in the top-ten and last-played tables.

    In ``Global Statistics.ini`` a slot names its system; elsewhere the file does.
    """
    lines = statsclear._LINE_RE.findall(text)
    sections = [m.group(1) if (m := statsclear._SECTION_RE.match(line.rstrip("\r\n"))) else None
                for line in lines]
    same = statsclear._exact
    if not _same(old, new) and any(s is not None and same(s) == same(old) for s in sections) \
            and any(s is not None and same(s) == same(new) for s in sections):
        raise NameTaken(new)
    # RocketLauncher leaves the last bracket of "Game (U) [!]" out of a header.
    header = new if balanced_name(new[:-1]) != new else new[:-1]
    slots: "dict[tuple, dict[str, int]]" = {}
    table = None
    for i, line in enumerate(lines):
        if sections[i] is not None:
            # The wheels' own top ten has slots too, with a wheel's name in them.
            table = i if sections[i].strip().casefold() in _GAME_TABLES else None
            if same(sections[i]) == same(old):
                start = line.index("[") + 1
                lines[i] = line[:start] + header + line[start + len(sections[i]):]
            continue
        slot = _SLOT_RE.match(line) if table is not None else None
        if slot:
            slots.setdefault((table, slot.group(2)), {})[slot.group(3).lower()] = i
    for slot in slots.values():
        value = {key: _SLOT_RE.match(lines[i]).group(4) for key, i in slot.items()}
        if "system" in value and not _same(value["system"], system):
            continue
        title = value.get("description") or value.get("name", "")
        if same(title) != same(old):
            continue
        for key, i in slot.items():
            if key == "system" or not value[key]:
                continue
            # Beside a description, the name is the title up to its first "(".
            short = (key == "name" and bool(value.get("description"))
                     and same(value[key]) == same(statsclear._clear_name(old)))
            m = _SLOT_RE.match(lines[i])
            lines[i] = m.group(1) + (statsclear._clear_name(new) if short else new) + m.group(5)
    return "".join(lines)


_Edit = Callable[[str, str, str, str], str]
# How a file names the game → (the edit, the edit that undoes it).
_EDITS: "dict[str, tuple[_Edit, _Edit]]" = {
    "section": (_rename_sections, _rename_sections),
    "module-section": (_copy_section, _drop_section),
    "line": (_rename_lines, _rename_lines),
    "list": (_rename_entries, _rename_entries),
    "store": (_rename_store, _rename_store),
    "statistics": (_rename_statistics, _rename_statistics),
}


def _decode(data: bytes, how: str) -> "tuple[str, str]":
    if how == "store":
        encoding = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"     # as favorites reads it
        return data.decode(encoding), encoding
    text, encoding = decode_windows_text(data)
    declared = _DECLARED_ENCODING.match(text) if how == "list" else None
    if declared and encoding not in ("utf-8-sig", "utf-16-le", "utf-16-be"):
        encoding = declared.group(1)
        text = data.decode(encoding)
    if text.encode(encoding, errors="surrogateescape") != data:
        raise ValueError("its text doesn't read back to the same bytes")
    return text, encoding


def edited(data: bytes, how: str, old: str, new: str, system: str, *, undo: bool = False) -> bytes:
    """*data* with *old* called *new*; *undo* takes the names the other way round.

    Raises :class:`NameTaken` when the file has both, ``UnicodeEncodeError``
    when its encoding can't hold the new name, and ``ValueError`` when it
    can't be read.
    """
    text, encoding = _decode(data, how)
    after = _EDITS[how][1 if undo else 0](text, old, new, system)
    return data if after == text else after.encode(encoding, errors="surrogateescape")


# ─── where a game is named ───────────────────────────────────────────────────


def _candidates(config: Config, system: str) -> "list[NameEdit]":
    out = [NameEdit(favorites.FAVORITES_FILE, "store", "SpinDoctor's favorites")]
    if config.hyperspin_dir:
        folder = config.databases_dir / system
        own_list = favorites._find_favorites_txt(folder)
        out += [NameEdit(path, "line", "the wheel's favorites")
                for path in (own_list, folder / f"{system}_Favorites.ini") if path is not None]
        database = find_database(system, config.databases_dir)
        if folder.is_dir():
            # The entries of Genre.xml are genres, which can have a game's name.
            out += [NameEdit(path, "list", "a genre or sort list") for path in sorted(folder.rglob("*.xml"))
                    if (database is None or path != database) and path.name.casefold() != "genre.xml"]
    if config.rocketlauncher_dir and Path(config.rocketlauncher_dir).is_dir():
        rl_dir = Path(config.rocketlauncher_dir)
        for path in stat_files(rl_dir):
            if statsclear._is_global_file(path) or _same(statsclear._system_of(path), system):
                out.append(NameEdit(path, "statistics", "play statistics"))
        out.append(NameEdit(rl_dir / "Settings" / system / "Games.ini", "section", "the wheel's Games.ini"))
        for module in module_folders(rl_dir):
            if not _same(module.name, system):
                out.append(NameEdit(module / f"{system}.ini", "section", f"{module.name} settings"))
            out.append(NameEdit(module / f"{module.name}.ini", "module-section", f"{module.name} settings"))
    return out


def module_folders(rl_dir: Path) -> "list[Path]":
    """RocketLauncher's module folders, such as ``Modules\\PCLauncher``."""
    try:
        return sorted(p for p in _RomLookup(rl_dir).modules_dir().iterdir() if p.is_dir())
    except OSError:
        return []


def find_name_edits(
    config: Config, system: str, old: str, new: str,
) -> "tuple[list[NameEdit], list[str], list[str]]":
    """The files to edit when *old* becomes *new*, then a line for each that
    has settings for both names, and one for each that can't be edited."""
    found: list[NameEdit] = []
    both: list[str] = []
    left: list[str] = []
    for edit in _candidates(config, system):
        try:
            data = edit.path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            left.append(f"{edit.path} can't be read ({exc.strerror or exc}).")
            continue
        try:
            if edited(data, edit.how, old, new, system) != data:
                found.append(edit)
        except NameTaken:
            both.append(f"{edit.path} already names '{new}'; what it has for '{old}' stays.")
        except UnicodeEncodeError as exc:
            left.append(f"{edit.path} is saved as {exc.encoding}, which can't hold the new name.")
        except (ValueError, LookupError, AttributeError, TypeError) as exc:
            # Most files here never named the game: say so only when this one may.
            if old.casefold().encode("utf-8") in data.lower() or old.encode("utf-16-le") in data:
                left.append(f"{edit.path} can't be edited ({exc}).")
    return found, both, left
