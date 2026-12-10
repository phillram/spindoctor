"""LaunchBox Games Database as a metadata and media source.

LaunchBox publishes its whole games database as one ``Metadata.zip``
(about 100 MB, rebuilt daily) at :data:`METADATA_URL`, with no API key and
no request allowance. ``spindoctor launchbox-db update --apply`` downloads
it once and indexes the parts SpinDoctor uses into a small SQLite file;
after that every lookup is local. Images are fetched from
:data:`IMAGE_BASE` only when ``fetch-media --apply`` downloads them.

The index keeps, per game: platform, name and alternate names (as match
keys), year, developer, publisher, genres, ESRB rating, players, and the
image types in :data:`IMAGE_SLOTS`.
"""
from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from .config import CONFIG_DIR, get_system_overrides
from .romutils import _find_best_normalized_match, normalize

METADATA_URL = "https://gamesdb.launchbox-app.com/Metadata.zip"
IMAGE_BASE = "https://images.launchbox-app.com/"
GAME_PAGE = "https://gamesdb.launchbox-app.com/games/details/"
LAUNCHBOX_DIR = CONFIG_DIR / "launchbox"
ZIP_NAME = "Metadata.zip"
INDEX_NAME = "launchbox.sqlite"

# LaunchBox image type → HyperSpin media slot (first type listed wins).
IMAGE_SLOTS: dict[str, str] = {
    "Clear Logo": "wheel",
    "Box - Front": "artwork",
    "Box - Front - Reconstructed": "artwork",
    "Screenshot - Gameplay": "snap",
    "Screenshot - Game Title": "title",
    "Fanart - Background": "background",
}

# HyperSpin wheel names whose LaunchBox platform has another name (or that
# can borrow a related platform's entries). A wheel whose name *is* a
# LaunchBox platform needs no entry; names not in the index are skipped.
# ``config system set NAME --launchbox-platform P`` overrides both.
PLATFORM_ALIASES: dict[str, tuple[str, ...]] = {
    "nintendo famicom": ("Nintendo Entertainment System", "Nintendo Famicom Disk System"),
    "nintendo famicom disk system": ("Nintendo Famicom Disk System", "Nintendo Entertainment System"),
    "nintendo super famicom": ("Super Nintendo Entertainment System",),
    "nintendo entertainment system hacks": ("Nintendo Entertainment System",),
    "super nintendo entertainment system hacks": ("Super Nintendo Entertainment System",),
    "nintendo game boy color": ("Nintendo Game Boy Color", "Nintendo Game Boy"),
    "nintendo dsi": ("Nintendo DSi", "Nintendo DS"),
    "sony playstation minis": ("Sony PSP Minis", "Sony PSP"),
    "sony psp minis": ("Sony PSP Minis", "Sony PSP"),
    "sony playstation portable": ("Sony PSP",),
    "nec pc engine": ("NEC TurboGrafx-16",),
    "nec pc engine-cd": ("NEC TurboGrafx-CD",),
    "nec turbografx-cd": ("NEC TurboGrafx-CD",),
    "sega mega drive": ("Sega Genesis",),
    "sega mega-cd": ("Sega CD",),
    "microsoft ms-dos": ("MS-DOS",),
    "pc games": ("Windows",),
    "nokia n-gage 2.0": ("Nokia N-Gage",),
    "bandai wonderswan": ("WonderSwan",),
    "bandai wonderswan color": ("WonderSwan Color", "WonderSwan"),
}

_TAGS = re.compile(r"\s*(\([^)]*\)|\[[^\]]*\])")
_NUMBER_TOKENS = re.compile(r"[a-z]+|\d+")
# Roman numerals as title numbers ("Jewel Quest IV" = "Jewel Quest 4"). A lone
# "i" is left out: in a title it's far more often the word.
_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
          "xi": 11, "xii": 12, "xiii": 13, "xiv": 14, "xv": 15, "xvi": 16}
# Spelled-out numbers ("Season Two" = "Season 2", "Resident Evil Zero" =
# "Resident Evil 0"). Ordinals ("First Season") are left out: in a title
# they're far more often words ("First Strike", "Second Sight").
_NUMBER_WORDS = {w: n for n, w in enumerate((
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty"))}
_TRAILING_ARTICLE = re.compile(r"^(?P<rest>.+?),\s*(?P<art>the|a|an)\b(?P<tail>.*)$", re.IGNORECASE)

# ROM-name region tag → LaunchBox image regions to prefer, best first.
_REGION_PREFS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("usa", ("North America", "United States", "World", "")),
    ("world", ("World", "North America", "United States", "")),
    ("japan", ("Japan", "World", "")),
    ("europe", ("Europe", "World", "United Kingdom", "")),
    ("uk", ("United Kingdom", "Europe", "World", "")),
    ("germany", ("Germany", "Europe", "World", "")),
    ("france", ("France", "Europe", "World", "")),
    ("spain", ("Spain", "Europe", "World", "")),
    ("italy", ("Italy", "Europe", "World", "")),
)
_DEFAULT_REGIONS = ("North America", "United States", "World", "", "Europe")

# Words a maker's name carries on one LaunchBox entry and not on another
# ("Sanuk Games SARL" / "Sanuk Games", "Top Hat Studios Inc" / "Top Hat
# Studios", "Ubisoft Entertainment" / "Ubisoft"), left off the end when makers
# are compared. A leading "The" is dropped too ("The Digital Lounge").
_MAKER_SUFFIXES = frozenset({
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "plc", "co", "corp", "corporation",
    "company", "gmbh", "ag", "sa", "sarl", "sas", "srl", "spa", "bv", "nv", "ab", "oy", "kk", "pty",
    "international", "intl", "america", "europe", "usa", "japan", "uk", "of",
    "games", "game", "studio", "studios", "entertainment", "interactive", "software",
    "productions", "publishing", "enterprises",
})
# Maker fields that name nobody: two games "by" them aren't by the same maker.
_NOT_MAKERS = frozenset({
    "various", "unknown", "none", "na", "selfpublished", "independent", "homebrew",
    "publicdomain", "unlicensed",
})
# LaunchBox platforms whose first word isn't their maker.
_FAMILY_ALIASES = {"ms-dos": "windows", "linux": "windows", "pc": "nec", "wonderswan": "bandai"}


class LaunchBoxError(Exception):
    """The LaunchBox database is missing, unreadable or couldn't be fetched."""


def name_key(name: str) -> str:
    """Match key for a ROM name or a LaunchBox title.

    Drops ``(...)``/``[...]`` tags, puts a trailing article back in front
    (``Legend of Zelda, The - …`` → ``The Legend of Zelda - …``), reads
    ``&`` as "and", strips accents, then :func:`normalize`s, so
    ``007 - Blood Stone (USA)`` and ``007: Blood Stone`` share a key.
    """
    s = _TAGS.sub("", name or "").strip()
    m = _TRAILING_ARTICLE.match(s)
    if m:
        s = f"{m.group('art')} {m.group('rest')}{m.group('tail')}"
    s = s.replace("&", " and ")
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return normalize(s)


def title_numbers(key: str) -> tuple:
    """The numbers in a :func:`name_key`, smallest first: digits, Roman
    numerals and the words zero to twenty.

    A close spelling may only match a title with the same numbers: "Cake
    Ninja" is not "Cake Ninja 2", "Dragon's Lair II" is not "Dragon's Lair",
    "Anonymous Notes 2" is not "…Chapter 1" and "Season One" is not "Season
    Two", although they score as close as a real match. "Season Two" and
    "Season 2" have the same numbers.

    Figures count each number once ("Capcom Generation 3: Dai 3 Shuu" is
    ``(3,)``) and words count it once more, so a title that says a number
    both ways has it twice: "Two Worlds II" ``(2, 2)`` is not "Two Worlds"
    ``(2,)``.
    """
    figures, words = set(), set()
    for tok in _NUMBER_TOKENS.findall(key or ""):
        if tok.isdigit():
            figures.add(int(tok))
        elif tok in _ROMAN:
            figures.add(_ROMAN[tok])
        elif tok in _NUMBER_WORDS:
            words.add(_NUMBER_WORDS[tok])
    return tuple(sorted(list(figures) + list(words)))


def close_enough(key: str, other: str, score: float) -> bool:
    """Whether a close spelling (below 1.0) is the same game.

    Short titles score high by chance ("cake ninja" / "cake mania" is 0.80),
    so below 0.9 every word of the shorter title must be in the longer one
    ("Diego's Build and Rescue" / "Mega Bloks: Diego's Build and Rescue").
    """
    if score >= 0.9:
        return True

    def words(k: str) -> set:
        return {w for w in k.split() if len(w) > 1 and not w.isdigit() and w not in _ROMAN}
    a, b = words(key), words(other)
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return bool(short) and short <= long_


def _tie_rank(row, key: Optional[str]) -> tuple:
    """How a LaunchBox row ranks among rows that share a match key.

    :func:`name_key` drops ``(...)`` tags, so a mod or hack filed under the
    game's own name plus a tag ("Super Smash Bros. Melee (Slippi)", 2018)
    ties with the game itself ("Super Smash Bros. Melee", 2001). The game
    comes first: a title with no tag of its own, then one matched by its main
    name rather than an alternate name, then the older release, then the
    older (smaller) database ID. IDs are text, so they're compared as numbers.
    """
    name = row["name"] or ""
    year = (row["year"] or "")[:4]
    gid = str(row["id"] or "")
    return (
        bool(_TAGS.search(name)),
        key is not None and name_key(name) != key,
        int(year) if year.isdigit() else 9999,
        (0, int(gid)) if gid.isdigit() else (1, gid),
    )


def region_order(game_name: str) -> tuple[str, ...]:
    """LaunchBox image regions to prefer for *game_name*'s region tags."""
    tags = " ".join(t.lower() for t in re.findall(r"\(([^)]*)\)", game_name or ""))
    for tag, prefs in _REGION_PREFS:
        if re.search(rf"\b{tag}\b", tags):
            return prefs
    return _DEFAULT_REGIONS


def maker_keys(*fields: Optional[str]) -> set[str]:
    """Comparable forms of the makers in LaunchBox developer/publisher *fields*.

    A field can name several makers (``Dejobaan Games, Owlchemy Labs``,
    ``Sega/Gremlin``). Each one gives its name in lower case with accents,
    punctuation and spaces dropped (``MadGearGames`` = ``Mad Gear Games``),
    and again without a leading "The" and :data:`_MAKER_SUFFIXES` at the end
    (``Sanuk Games SARL`` = ``Sanuk Games``). Blank fields, bare suffixes
    (the ``Ltd.`` of ``Binary Design, Ltd.``) and :data:`_NOT_MAKERS` give none.
    """
    keys: set[str] = set()
    for field_ in fields:
        if "".join(_maker_words(field_ or "")) in _NOT_MAKERS:     # "N/A" isn't "N" and "A"
            continue
        for part in re.split(r"[,;/]", field_ or ""):
            words = _maker_words(part)
            if words[:1] == ["the"]:
                words = words[1:]
            core = list(words)
            while core and core[-1] in _MAKER_SUFFIXES:
                core.pop()
            if len("".join(core)) < 2 or "".join(core) in _NOT_MAKERS:
                continue
            keys.update(("".join(words), "".join(core)))
    return keys


def _maker_words(text: str) -> list[str]:
    s = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    s = re.sub(r"[.'’]", "", s.casefold().replace("&", " and "))   # "Co." → "co", "K.K." → "kk"
    return re.findall(r"[a-z0-9]+", s)


def platform_family(platform: str) -> str:
    """The maker of LaunchBox *platform*'s machines: its first word, in lower
    case ("Sony Playstation Vita" → "sony"), with "MS-DOS" and "Linux" counted
    with "Windows"."""
    first = (platform or "").split(" ", 1)[0].casefold()
    return _FAMILY_ALIASES.get(first, first)


def _year_of(row) -> Optional[int]:
    year = (row["year"] or "")[:4]
    return int(year) if year.isdigit() else None


def logo_donor(index: "LaunchBoxIndex", row, keys: Iterable[str], platforms: list[str],
               regions: tuple[str, ...]) -> Optional[tuple[sqlite3.Row, list[sqlite3.Row]]]:
    """Another LaunchBox version of *row*'s game that can lend it a Clear Logo.

    Many entries have no logo while the same game on another platform has
    one (a Vita game's PS4 or PC release). A game's logo is the same on every
    platform; its box art and screenshots aren't, so only the logo is lent.
    The donor has one of *keys* (exact match keys) on any platform, at least
    one Clear Logo, and a developer or publisher in common with *row*
    (:func:`maker_keys`), so a different game that shares the title ("Boss"
    on the Atari 2600, "Bastion" on the Commodore 64) never lends its logo.
    An entry with no maker can't be checked, and neither lends nor borrows.

    The closest version wins: one on *platforms* (the wheel's own), then one
    by the same platform maker (:func:`platform_family`), then any other;
    then the best logo region in *regions*, then the nearest release year,
    then :func:`_tie_rank`. Returns ``(donor row, its logos, best first)``.
    """
    makers = maker_keys(row["developer"], row["publisher"])
    if not makers:
        return None
    family = platform_family(row["platform"])
    year = _year_of(row)
    region_rank = {r: i for i, r in enumerate(regions)}
    best = None
    seen = {row["id"]}
    for key in dict.fromkeys(k for k in keys if k):
        for other in index.exact_anywhere(key):
            if other["id"] in seen:
                continue
            seen.add(other["id"])
            if not makers & maker_keys(other["developer"], other["publisher"]):
                continue
            logos = [img for img in index.images(other["id"]) if IMAGE_SLOTS.get(img["type"]) == "wheel"]
            if not logos:
                continue
            logos.sort(key=lambda img: region_rank.get(img["region"] or "", len(regions)))
            other_year = _year_of(other)
            rank = (
                0 if other["platform"] in platforms
                else 1 if platform_family(other["platform"]) == family else 2,
                region_rank.get(logos[0]["region"] or "", len(regions)),
                abs(year - other_year) if year is not None and other_year is not None else 9999,
                *_tie_rank(other, key),
            )
            if best is None or rank < best[0]:
                best = (rank, other, logos)
    return (best[1], best[2]) if best else None


# ─── download ─────────────────────────────────────────────────────────────────

def remote_info(session, url: str = METADATA_URL) -> tuple[Optional[int], str]:
    """``(size in bytes, Last-Modified)`` of the published Metadata.zip."""
    try:
        resp = session.head(url, timeout=30, allow_redirects=True)
        resp.raise_for_status()
    except Exception as e:  # noqa: BLE001 — reported to the user as is
        raise LaunchBoxError(f"LaunchBox database unreachable: {e}") from e
    size = resp.headers.get("Content-Length")
    return (int(size) if size and size.isdigit() else None,
            resp.headers.get("Last-Modified", ""))


def download(
    session,
    dest: Path,
    url: str = METADATA_URL,
    progress: Optional[Callable[[int, Optional[int]], None]] = None,
) -> int:
    """Download Metadata.zip to *dest* (via a ``.part`` file); return bytes."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    done = 0
    try:
        with session.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            total = resp.headers.get("Content-Length")
            total_n = int(total) if total and total.isdigit() else None
            with open(part, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total_n)
        if not zipfile.is_zipfile(part):
            raise LaunchBoxError("LaunchBox download is not a zip file")
        os.replace(part, dest)
    except Exception as e:  # noqa: BLE001 — a half file never replaces the old one
        try:
            part.unlink()
        except OSError:
            pass
        if isinstance(e, LaunchBoxError):
            raise
        raise LaunchBoxError(f"LaunchBox download failed: {e}") from e
    return done


# ─── index ────────────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE games (id TEXT PRIMARY KEY, platform TEXT, name TEXT, year TEXT,
                    developer TEXT, publisher TEXT, genres TEXT, esrb TEXT, players TEXT);
CREATE TABLE names (key TEXT, id TEXT);
CREATE TABLE images (id TEXT, type TEXT, file TEXT, region TEXT);
CREATE TABLE info (k TEXT PRIMARY KEY, v TEXT);
"""
_INDEXES = """
CREATE INDEX names_by_key ON names(key);
CREATE INDEX names_by_id ON names(id);
CREATE INDEX games_by_platform ON games(platform);
CREATE INDEX images_by_id ON images(id);
"""


def _text(elem, tag: str) -> str:
    child = elem.find(tag)
    return (child.text or "").strip() if child is not None and child.text else ""


def build_index(zip_path: Path, index_path: Path) -> int:
    """Read ``Metadata.xml`` from *zip_path* into *index_path*; return games.

    Streams the XML (it is several hundred MB) and writes a fresh file
    beside the old one, which replaces it only when complete.
    """
    tmp = index_path.with_name(index_path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    index_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(tmp))
    games = 0
    try:
        con.executescript(_SCHEMA)
        with zipfile.ZipFile(zip_path) as zf:
            member = next((n for n in zf.namelist() if n.lower().endswith("metadata.xml")), None)
            if member is None:
                raise LaunchBoxError(f"{zip_path.name} has no Metadata.xml")
            with zf.open(member) as stream:
                root = None
                for event, elem in ET.iterparse(stream, events=("start", "end")):
                    if root is None:
                        root = elem
                        continue
                    if event != "end":
                        continue
                    tag = elem.tag
                    if tag == "Game":
                        gid = _text(elem, "DatabaseID")
                        name = _text(elem, "Name")
                        if gid and name:
                            year = _text(elem, "ReleaseYear") or _text(elem, "ReleaseDate")[:4]
                            con.execute(
                                "INSERT OR REPLACE INTO games VALUES (?,?,?,?,?,?,?,?,?)",
                                (gid, _text(elem, "Platform"), name, year,
                                 _text(elem, "Developer"), _text(elem, "Publisher"),
                                 _text(elem, "Genres"), _text(elem, "ESRB"),
                                 _text(elem, "MaxPlayers")),
                            )
                            con.execute("INSERT INTO names VALUES (?,?)", (name_key(name), gid))
                            games += 1
                    elif tag == "GameAlternateName":
                        gid = _text(elem, "DatabaseID")
                        alt = _text(elem, "AlternateName")
                        if gid and alt:
                            con.execute("INSERT INTO names VALUES (?,?)", (name_key(alt), gid))
                    elif tag == "GameImage":
                        kind = _text(elem, "Type")
                        if kind in IMAGE_SLOTS:
                            gid = _text(elem, "DatabaseID")
                            fname = _text(elem, "FileName")
                            if gid and fname:
                                con.execute("INSERT INTO images VALUES (?,?,?,?)",
                                            (gid, kind, fname, _text(elem, "Region")))
                    else:
                        continue
                    # Each top-level entry is done with: drop it, and the
                    # root's growing list of finished children with it.
                    root.clear()
        con.executescript(_INDEXES)
        con.execute("INSERT INTO info VALUES ('built', ?)",
                    (datetime.now().isoformat(timespec="seconds"),))
        con.execute("INSERT INTO info VALUES ('games', ?)", (str(games),))
        con.commit()
    except Exception:
        con.close()
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    con.close()
    os.replace(tmp, index_path)
    return games


class LaunchBoxIndex:
    """Read-only lookups in the index :func:`build_index` writes."""

    def __init__(self, index_path: Path):
        if not index_path.is_file():
            raise LaunchBoxError(
                "LaunchBox database not downloaded yet. Run: "
                "spindoctor launchbox-db update --apply (about 100 MB, once)"
            )
        self._con = sqlite3.connect(index_path.resolve().as_uri() + "?mode=ro", uri=True)
        self._con.row_factory = sqlite3.Row
        self._platforms: Optional[dict[str, str]] = None
        self._keys: dict[tuple, dict[str, list[str]]] = {}
        self._numbers: dict[tuple, dict[str, tuple]] = {}

    def info(self) -> dict[str, str]:
        return {r["k"]: r["v"] for r in self._con.execute("SELECT k, v FROM info")}

    def platforms(self) -> dict[str, str]:
        """Casefolded platform name → LaunchBox's own spelling."""
        if self._platforms is None:
            self._platforms = {
                r[0].casefold(): r[0]
                for r in self._con.execute("SELECT DISTINCT platform FROM games") if r[0]
            }
        return self._platforms

    def _games(self, ids: Iterable[str], platforms: list[str],
               key: Optional[str] = None) -> list[sqlite3.Row]:
        ids = list(dict.fromkeys(ids))
        if not ids or not platforms:
            return []
        # IDs use the primary-key index; keep SQL fixed and bind every value.
        rows = []
        for gid in ids:
            row = self._con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()
            if row is not None and row["platform"] in platforms:
                rows.append(row)
        order = {p: i for i, p in enumerate(platforms)}   # earlier platform first
        return sorted(rows, key=lambda r: (order.get(r["platform"], len(order)),
                                           *_tie_rank(r, key)))

    def exact(self, platforms: list[str], key: str) -> list[sqlite3.Row]:
        ids = [r[0] for r in self._con.execute("SELECT id FROM names WHERE key = ?", (key,))]
        return self._games(ids, platforms, key)

    def exact_anywhere(self, key: str) -> list[sqlite3.Row]:
        """Every game with match key *key*, on any platform."""
        rows = []
        for gid in dict.fromkeys(r[0] for r in self._con.execute(
                "SELECT id FROM names WHERE key = ?", (key,))):
            row = self._con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()
            if row is not None:
                rows.append(row)
        return rows

    def fuzzy(self, platforms: list[str], key: str, threshold: float) -> list[tuple[sqlite3.Row, float]]:
        """The closest title on *platforms* at or above *threshold* with the
        same :func:`title_numbers` (a sequel never stands in for its first game)."""
        pkey = tuple(platforms)
        keys = self._keys.get(pkey)
        if keys is None:
            keys = {}
            for platform in dict.fromkeys(platforms):
                for k, gid in self._con.execute(
                    "SELECT n.key, n.id FROM names n JOIN games g ON g.id = n.id WHERE g.platform = ?",
                    (platform,),
                ):
                    keys.setdefault(k, []).append(gid)
            self._keys[pkey] = keys
            self._numbers[pkey] = {k: title_numbers(k) for k in keys}
        numbers = self._numbers[pkey]
        want = title_numbers(key)
        best = _find_best_normalized_match(
            key, ((k, k) for k in keys if numbers[k] == want), threshold)
        if not best or not close_enough(key, best[0], best[1]):
            return []
        return [(row, best[1]) for row in self._games(keys[best[0]], platforms, best[0])]

    def images(self, gid: str) -> list[sqlite3.Row]:
        return self._con.execute(
            "SELECT type, file, region FROM images WHERE id = ? ORDER BY rowid", (gid,)
        ).fetchall()

    def close(self) -> None:
        self._con.close()


def platforms_for(system_name: str, known: dict[str, str]) -> list[str]:
    """LaunchBox platforms to search for HyperSpin wheel *system_name*."""
    ovr = get_system_overrides().get(system_name, {}).get("launchbox_platform")
    if ovr:
        wanted = [ovr] if isinstance(ovr, str) else list(ovr)
        return [known.get(p.casefold(), p) for p in wanted]
    found: list[str] = []
    own = known.get(system_name.casefold())
    if own:
        found.append(own)
    for alias in PLATFORM_ALIASES.get(system_name.casefold(), ()):
        name = known.get(alias.casefold())
        if name and name not in found:
            found.append(name)
    return found


def local_status(base: Optional[Path] = None) -> dict[str, object]:
    """What's on disk: zip size and date, index games and build time."""
    base = base or LAUNCHBOX_DIR
    zip_path, index_path = base / ZIP_NAME, base / INDEX_NAME
    out: dict[str, object] = {"zip": None, "index": None}
    if zip_path.is_file():
        st = zip_path.stat()
        out["zip"] = {"size": st.st_size,
                      "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")}
    if index_path.is_file():
        try:
            idx = LaunchBoxIndex(index_path)
            out["index"] = idx.info()
            out["platforms"] = len(idx.platforms())
            idx.close()
        except (LaunchBoxError, sqlite3.Error) as e:
            out["index_error"] = str(e)
    return out
