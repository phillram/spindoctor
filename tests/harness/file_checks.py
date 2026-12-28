"""Did a command damage a file it wrote?  Checks that need no knowledge of the format's meaning.

HyperSpin, RocketLauncher and LEDBlinky are old Windows programs: an XML file
that no longer parses empties a wheel, a settings file saved as UTF-8 where it
was ANSI turns accented names into garbage, a BOM in front of an INI hides its
first section, and LF line endings confuse AutoHotkey modules. A command may
change a file's content; it must not change any of these.
"""
from __future__ import annotations

import codecs
import xml.etree.ElementTree as ET
from typing import List, Optional

TEXT_EXT = {".ini", ".cfg", ".xml", ".json", ".txt", ".ahk", ".bat", ".m3u", ".cue", ".lpl", ".conf", ".opt"}
_BOMS = ((codecs.BOM_UTF8, "UTF-8 BOM"), (codecs.BOM_UTF16_LE, "UTF-16 LE BOM"), (codecs.BOM_UTF16_BE, "UTF-16 BE BOM"))


def _bom(data: bytes) -> str:
    return next((name for bom, name in _BOMS if data.startswith(bom)), "")


def _encoding(data: bytes) -> str:
    """ascii, utf-8, ansi (anything else 8-bit) or utf-16 (named by its BOM)."""
    bom = _bom(data)
    if bom.startswith("UTF-16"):
        return "utf-16"
    body = data[len(codecs.BOM_UTF8):] if bom else data
    if all(b < 0x80 for b in body):
        return "ascii"
    try:
        body.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "ansi"


def _newlines(data: bytes) -> str:
    """crlf, lf, mixed or none (UTF-16 is judged on its decoded text)."""
    if _bom(data).startswith("UTF-16"):
        try:
            data = data.decode("utf-16").encode("utf-8")
        except UnicodeDecodeError:
            return "none"
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    if crlf and lf:
        return "mixed"
    return "crlf" if crlf else ("lf" if lf else "none")


def _parses(data: bytes) -> bool:
    try:
        ET.fromstring(data)
        return True
    except (ET.ParseError, ValueError, LookupError):
        return False


def damage(name: str, before: Optional[bytes], after: bytes) -> List[str]:
    """What writing *after* over *before* (None: a new file) broke in file *name*."""
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in TEXT_EXT:
        return []
    problems = []
    if before is None:
        if ext == ".xml" and after.strip() and not _parses(after):
            problems.append("new XML does not parse")
        return problems
    if before.strip() and not after.strip():
        problems.append("emptied")
        return problems
    if ext == ".xml" and _parses(before) and not _parses(after):
        problems.append("XML no longer parses")
    if _bom(before) != _bom(after):
        problems.append("BOM changed: {} -> {}".format(_bom(before) or "none", _bom(after) or "none"))
    enc_before, enc_after = _encoding(before), _encoding(after)
    # Plain ASCII reads the same as UTF-8 or ANSI; any other change is a different encoding.
    eight_bit = {"ascii", "utf-8", "ansi"}
    same_family = "ascii" in (enc_before, enc_after) and {enc_before, enc_after} <= eight_bit
    if enc_before != enc_after and not same_family:
        problems.append("encoding changed: {} -> {}".format(enc_before, enc_after))
    nl_before, nl_after = _newlines(before), _newlines(after)
    if nl_before in ("crlf", "lf") and nl_after not in (nl_before, "none"):
        problems.append("line endings changed: {} -> {}".format(nl_before, nl_after))
    return problems
