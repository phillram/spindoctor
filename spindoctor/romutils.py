"""ROM filename normalization, variant parsing, and fuzzy matching."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable, Optional


# Filenames whose stem is the title — Windows/Steam shortcuts.  Bare .exe
# files in a sub-folder are usually launchers (launcher.exe, start.exe) and
# the parent folder name is the better title; see derive_pc_title.
SHORTCUT_EXTS = {".lnk", ".url"}


# Ordered strip passes — most specific first so "(USA, Rev A)" is handled cleanly
_REGION = re.compile(
    r'\s*\(\s*(?:USA|Japan|Europe|World|Germany|France|Spain|Italy|Australia|Brazil|'
    r'China|Korea|Taiwan|Asia|Scandinavia|Netherlands|Sweden|Norway|Denmark|Finland|'
    r'Poland|Russia|En|Ja|De|Fr|Es|It|Nl|Pt|Sv|No|Da|Fi|Pl|Ru|Zh|Ko|'
    r'JU|UE|JE|JUE|U|J|E)(?:[,\s][^)]*?)?\s*\)',
    re.IGNORECASE,
)
_VERSION = re.compile(r'\s*\(\s*v\s*[\d.]+[^)]*\)', re.IGNORECASE)
_REVISION = re.compile(r'\s*\(\s*Rev\s*[^)]*\)', re.IGNORECASE)
_DISC = re.compile(r'\s*\(\s*Disc\s*\d+[^)]*\)', re.IGNORECASE)
_ANY_PARENS = re.compile(r'\s*\([^)]*\)')
_ANY_BRACKETS = re.compile(r'\s*\[[^\]]*\]')
_PUNCT = re.compile(r"[''`\-\.\,\:\;\!\?]+")
_SPACE = re.compile(r'[\s_]+')

# Tags that signal a patched/modified ROM — used for labelling, not stripping
_PATCH_TAGS = re.compile(
    r'\b(patch(?:ed)?|hack|translation|translated|fixed|trainer|bootleg|pirate|'
    r'unlicensed|proto(?:type)?|demo|sample|promo|beta|alpha)\b',
    re.IGNORECASE,
)


def normalize(name: str) -> str:
    """Return a stripped, lower-cased name suitable for fuzzy comparison.

    Strips region codes, version numbers, revision labels, bracket tags, and
    punctuation so that '1942 (Japan, Rev B)' and '1942' compare as equal.
    """
    s = _REGION.sub('', name)
    s = _VERSION.sub('', s)
    s = _REVISION.sub('', s)
    s = _DISC.sub('', s)
    s = _ANY_PARENS.sub('', s)
    s = _ANY_BRACKETS.sub('', s)
    s = _PUNCT.sub(' ', s)
    s = _SPACE.sub(' ', s)
    return s.strip().lower()


# "(Disc 2)", "(Disk 1 Side B)", "(Side A)", "(Track 01)", "(Tape 2)": one piece of a
# game. A number or a single letter must follow: "(Disk Writer)" is no piece.
_PIECE = re.compile(
    r'\(\s*(?:Dis[ck]|Side|Track|Tape|Cassette|Cartridge|Part)\s*(?:\d+|[A-Z]\b)', re.IGNORECASE)
_PIECE_OF = re.compile(r'\s+of\s+\d+', re.IGNORECASE)


def piece_of_game(name: str) -> str:
    """Which piece of a multi-disk, multi-side or multi-track game *name* is, or "".

    :func:`normalize` drops every tag, so "Game (USA) (Disk 1)" and "Game (USA)
    (Disk 2)" look like versions of one game. They are one only when this is equal
    too. With such a tag, the others count as well, apart from region, version and
    revision: "(Disk 2) (Case Disk 1)" is not "(Disk 2) (Case Disk 2)".
    """
    if not _PIECE.search(name):
        return ""
    for tag in (_REGION, _VERSION, _REVISION):
        name = tag.sub('', name)
    tags = _ANY_PARENS.findall(name)
    return " ".join(" ".join(_PIECE_OF.sub('', t).strip(" ()").lower().split()) for t in tags)


def parse_variant(name: str) -> dict:
    """Extract structured metadata from a ROM filename stem.

    Returns a dict with keys:
      base       — original name
      clean      — normalized name
      regions    — list of region strings found
      version    — version string or None
      revision   — revision label or None
      disc       — disc number or None
      tags       — list of bracket tags (e.g. ['!', 'b2'])
      is_patched — True if patch/hack/translation tag detected
    """
    info: dict = {
        "base": name,
        "clean": normalize(name),
        "regions": [],
        "version": None,
        "revision": None,
        "disc": None,
        "tags": [],
        "is_patched": bool(_PATCH_TAGS.search(name)),
    }

    for m in _REGION.finditer(name):
        raw = m.group(0).strip(" ()")
        info["regions"].extend(r.strip() for r in raw.split(",") if r.strip())

    v = _VERSION.search(name)
    if v:
        vm = re.search(r'v\s*([\d.]+)', v.group(0), re.IGNORECASE)
        info["version"] = vm.group(1) if vm else v.group(0).strip(" ()")

    r = _REVISION.search(name)
    if r:
        rm = re.search(r'Rev\s*([^)]+)', r.group(0), re.IGNORECASE)
        info["revision"] = rm.group(1).strip() if rm else None

    d = _DISC.search(name)
    if d:
        dm = re.search(r'Disc\s*(\d+)', d.group(0), re.IGNORECASE)
        info["disc"] = int(dm.group(1)) if dm else None

    info["tags"] = re.findall(r'\[([^\]]+)\]', name)
    return info


def similarity(a: str, b: str) -> float:
    """Fuzzy similarity ratio (0.0–1.0) between two ROM or game names."""
    na, nb = normalize(a), normalize(b)
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def find_best_match(
    rom_name: str,
    candidates: list[str],
    threshold: float = 0.80,
) -> Optional[tuple[str, float]]:
    """Return (best_candidate, score) or None if nothing clears the threshold."""
    return _find_best_normalized_match(
        normalize(rom_name), ((name, normalize(name)) for name in candidates), threshold,
    )


def _find_best_normalized_match(
    norm_rom: str,
    candidates: Iterable[tuple[str, str]],
    threshold: float = 0.80,
) -> Optional[tuple[str, float]]:
    """Score pre-normalized names, preserving candidate order and first ties."""
    best: Optional[tuple[str, float]] = None
    for candidate, norm_candidate in candidates:
        if norm_rom == norm_candidate:
            return (candidate, 1.0) if threshold <= 1.0 else None
        matcher = SequenceMatcher(None, norm_rom, norm_candidate)
        # Both quick ratios are upper bounds. Equal scores cannot replace the
        # first candidate, and argument order must stay unchanged.
        if best is not None and (
            matcher.real_quick_ratio() <= best[1] or matcher.quick_ratio() <= best[1]
        ):
            continue
        score = matcher.ratio()
        if best is None or score > best[1]:
            best = (candidate, score)
    if best and best[1] >= threshold:
        return best
    return None


_VARIANT_GROUP = re.compile(r'\([^()\[\]]*\)|\[[^()\[\]]*\]')
_ROMAN = ("II", "III", "IV", "VI", "VII", "VIII", "IX", "XI")


def _variant_spans(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` of each ``(...)`` / ``[...]`` tag in *text*.

    A bracket group is a tag only when it starts the name, follows a space or
    comes right after another tag (TOSEC's "(1990)(Publisher)"), and holds no
    other bracket and sits in none.  A bracket glued to a word is part of the
    title: "Deadliest Dem(o(li)ti)on" has no tag.
    """
    spans: list[tuple[int, int]] = []
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in "([":
            m = _VARIANT_GROUP.match(text, i)
            if m and depth == 0 and (i == 0 or text[i - 1].isspace()
                                     or (spans and spans[-1][1] == i)):
                spans.append((i, m.end()))
                i = m.end()
                continue
            depth += 1
        elif ch in ")]" and depth:
            depth -= 1
        i += 1
    return spans


def _split_variants(text: str) -> list[str]:
    """*text* as ``[title part, tag, title part, …, title part]``."""
    parts: list[str] = []
    pos = 0
    for start, end in _variant_spans(text):
        parts += [text[pos:start], text[start:end]]
        pos = end
    parts.append(text[pos:])
    return parts


def _title_case_base(text: str, keep_case: bool = False) -> str:
    # Raise each word's first letter and keep the rest as the file name has it:
    # str.capitalize() lowered the rest too ("XD" -> "Xd", "WarioWare" ->
    # "Warioware", "Punch-Out!!" -> "Punch-out!!", "G.U." -> "G.u.").
    # *keep_case* leaves every letter as written ("Hell on Earth", "aVoid").
    words = re.split(r'[\s_]+', text.strip())
    titled = []
    for w in words:
        if not w:
            continue
        if keep_case:
            titled.append(w)
        elif len(w) <= 3 and w.upper() in _ROMAN:
            titled.append(w.upper())
        else:
            titled.append(w[:1].upper() + w[1:])
    return " ".join(titled)


def derive_pc_title(
    path: Path,
    system_root: Path,
    strategy: str = "smart",
) -> str:
    """Return a human-readable title for a PC game file.

    ``strategy`` is one of:

    * ``"stem"`` — always use ``path.stem``.
    * ``"parent_folder"`` — use the immediate parent's name when *path* is
      nested below *system_root*; otherwise fall back to the stem.
    * ``"smart"`` (default) — for shortcut extensions (.lnk/.url) use the
      stem; for executables nested below *system_root* use the parent
      folder name (e.g. ``Games/Cyberpunk 2077/bin/launcher.exe`` →
      ``Cyberpunk 2077``); for files directly inside *system_root* use the
      stem.
    """
    try:
        nested = path.parent.resolve() != system_root.resolve()
    except OSError:
        nested = path.parent != system_root

    if strategy == "stem":
        return path.stem
    if strategy == "parent_folder":
        return path.parent.name if nested else path.stem
    # smart
    if path.suffix.lower() in SHORTCUT_EXTS:
        return path.stem
    if nested:
        # Walk up to the first directory directly under system_root so a
        # nested launcher path picks the install-folder name, not the bin/
        # subfolder it actually lives in.
        try:
            rel = path.resolve().relative_to(system_root.resolve())
            top = rel.parts[0] if rel.parts else path.parent.name
            return top
        except (ValueError, OSError):
            return path.parent.name
    return path.stem


def clean_display_name(rom_name: str, strip_variants: bool = False,
                       keep_case: bool = False) -> str:
    """Return a human-readable display name from a ROM filename.

    When ``strip_variants`` is False (default), region/revision/version tags
    inside ``(...)`` or ``[...]`` are preserved verbatim so e.g.
    ``1942 (Japan)`` and ``1942 (USA)`` stay distinguishable.

    When ``strip_variants`` is True, all variant tags are removed and the
    name is collapsed to its base form (``1942 (Japan)`` → ``1942``).

    Each word's first letter is raised (``street fighter ii`` → ``Street
    Fighter II``) unless ``keep_case`` is True: a PC game's title comes from
    its install folder or shortcut, which is written as the title already
    (``Doom II - Hell on Earth``, ``aVoid``).  A bracket glued to a word is
    part of the title, never a tag (see :func:`_variant_spans`).
    """
    parts = _split_variants(rom_name)
    if strip_variants:
        # Drop the tags from the name as written, not from its lower-case,
        # punctuation-free match key, so "Punch-Out!!" and "G.U." survive.
        return _title_case_base(" ".join(parts[::2]), keep_case)

    rebuilt = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            # Parenthetical/bracket segment — keep verbatim
            rebuilt.append(part)
        else:
            titled = _title_case_base(part, keep_case)
            if titled:
                rebuilt.append(titled)
    out = " ".join(s for s in rebuilt if s)
    return _SPACE.sub(' ', out).strip()
