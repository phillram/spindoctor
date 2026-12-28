"""Generate spindoctor/_rom_extensions_esde.py from ES-DE's es_systems.xml (MIT license).

Usage: python -I scripts/gen_rom_extensions.py <es_systems.xml> spindoctor/_rom_extensions_esde.py <ES-DE LICENSE>
Download both files from https://gitlab.com/es-de/emulationstation-de (resources/systems/windows/es_systems.xml, LICENSE).
Keys are SpinDoctor-style (lower-case, letters and digits only): ES-DE's full
name, its words in brackets, and its short name when 4+ characters (shorter
ones would match inside unrelated wheel names).
"""
import re, sys, xml.etree.ElementTree as ET

# Not one console: front-end collections, launchers and multi-system bundles.
SKIP = {"arcade", "mame", "fbneo", "fba", "neogeo", "naomi", "naomi2", "naomigd", "atomiswave", "model2", "model3",
        "cps", "cps1", "cps2", "cps3", "daphne", "kodi", "steam", "windows", "epic", "desktop", "ports", "pc",
        "pcwindows", "consolearcade", "lutris", "mugen", "advancemame", "openbor", "singe", "solarus", "zmachine", "flash",
        "android", "ios", "linux", "macintosh", "uzebox", "chailove", "lowresnx", "pico8", "tic80", "wasm4",
        "emulators", "mess", "mamecb", "sgb", "satellaview", "sufami",
        "custom-collections", "auto-allgames", "auto-favorites", "auto-lastplayed", "videos", "moto", "palm"}
KEEP_EXT = re.compile(r"^\.[a-z0-9][a-z0-9_.+-]{0,9}$")

def key(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())

root = ET.parse(sys.argv[1]).getroot()
table = {}
for s in root.iter("system"):
    name = (s.findtext("name") or "").strip()
    full = (s.findtext("fullname") or "").strip()
    if not name or name in SKIP:
        continue
    exts = []
    for x in (s.findtext("extension") or "").split():
        x = x.lower()
        if KEEP_EXT.match(x) and x not in exts:
            exts.append(x)
    if not exts:
        continue
    keys = {key(re.sub(r"\(.*?\)", "", full)), key(full)}
    keys |= {key(m) for m in re.findall(r"\((.*?)\)", full)}
    if len(name) >= 4:
        keys.add(key(name))
    for k in keys:
        if len(k) >= 4 and k not in table and "mame" not in k:
            table[k] = exts
lines = ['"""Per-system ROM extensions from ES-DE\'s es_systems.xml. Generated; do not edit.',
         "",
         "SpinDoctor's own table (spindoctor.config.ROM_EXTENSIONS) wins; this only",
         "names systems it doesn't know. Regenerate with scripts/gen_rom_extensions.py.",
         "",
         "Source: https://gitlab.com/es-de/emulationstation-de (resources/systems/windows/es_systems.xml)",
         "Copyright (c) 2024-2027 Northwestern Software AB",
         "Copyright (c) 2020-2024 Leon Styhre",
         "Copyright (c) 2014 Alec Lofquist",
         "",
         *[ln.rstrip() for ln in open(sys.argv[3], encoding="utf-8").read().split("\n", 3)[3].strip().splitlines()],
         '"""',
         "from __future__ import annotations", "",
         "ESDE_ROM_EXTENSIONS: dict[str, list[str]] = {"]
for k in sorted(table):
    lines.append(f"    {k!r}: {table[k]!r},")
lines.append("}")
out = "\n".join(lines) + "\n"
out = "\n".join(l if len(l) <= 120 else l for l in out.splitlines()) + "\n"
open(sys.argv[2], "w", encoding="utf-8", newline="\n").write(out)
print(len(table), "keys")
