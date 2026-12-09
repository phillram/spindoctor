"""Shared AutoHotkey helpers: line filtering that keeps source line numbers,
and the game names AutoHotkey 1.1 reads as the number 0."""
from __future__ import annotations

import re
from typing import Iterator


_COMMENT_RE = re.compile(r"(?:^|[ \t]);")

# A numeric string as AutoHotkey 1.1 reads one (IsPureNumeric in its
# util.cpp): spaces and tabs around it, one + or - sign, then hex digits after
# 0x / 0X, or decimal digits with at most one ".", where an exponent (e5, E-3)
# counts only after a "." ("0.0e5" is a number, "0e5" is text).  Only ASCII
# digits count.
_AHK_NUMBER_RE = re.compile(
    r"[ \t]*[+-]?(?:0[xX](?P<hex>[0-9A-Fa-f]+)"
    r"|(?P<int>[0-9]+)"
    r"|(?P<float>(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)*))[ \t]*\Z"
)
# The part of a decimal number C's atof() reads: it stops at a second exponent.
_ATOF_RE = re.compile(r"(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def iter_ahk_code_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield numbered code lines, skipping comments and block comments."""
    in_block = False
    for number, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if in_block:
            in_block = not (s.startswith("*/") or s.endswith("*/"))
            continue
        if s.startswith("/*"):
            in_block = not (len(s) >= 4 and s.endswith("*/"))
            continue
        code = _COMMENT_RE.split(line, maxsplit=1)[0]
        if code.strip():
            yield number, code


def ahk_reads_as_zero(name: str) -> bool:
    """True when AutoHotkey 1.1 reads *name* as the number 0: "0", "00",
    "0x0", "0.0", ".0", "0.", "-0", " 0 ", "0.0e5".

    RocketLauncher can't take such a game name: AutoHotkey treats a variable
    holding a number equal to 0 as false, the same as an empty one, so
    RocketLauncher's ``If !dbName`` stops with "No romName/dbName was supplied
    to RocketLauncher.exe" before anything starts.  An empty name is False
    here: it isn't a number, just missing.
    """
    m = _AHK_NUMBER_RE.match(name)
    if m is None:
        return False
    if m.group("float") is not None:
        # atof(), so a value too small for a double ("1.0e-400") is 0 as well.
        return float(_ATOF_RE.match(m.group("float")).group()) == 0.0
    return not (m.group("hex") or m.group("int")).strip("0")


def zero_name_suggestion(name: str, system: str) -> str:
    """A name RocketLauncher can take for a game called *name*, which it reads
    as 0 (:func:`ahk_reads_as_zero`): "0x0" on the Doom wheel -> "0x0 (Doom)"."""
    return f"{name.strip()} ({system})"
