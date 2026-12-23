"""Crashes the GUI contract test has found and that are not fixed yet.

Each entry is a command line as the baseline writes it, with why it
crashes. The contract test fails on any crash not listed here, and on any
entry here that no longer crashes, so this list can only shrink.
"""

_MAME_WONT_START = "a mame.exe that can't be started ends in a traceback instead of a message"
_SCHTASKS_FAILS = "a schtasks.exe that can't be run ends in a traceback instead of a message"
_FOLDER_AS_FILE = "a folder given where a file is expected ends in PermissionError instead of a message"

KNOWN_CRASHES = {
    'spindoctor audit --all --report "<CAB>/Staging"': _FOLDER_AS_FILE,
    'spindoctor report --all --format csv --output "<CAB>/Staging"': _FOLDER_AS_FILE,
    'spindoctor theme-scan --output "<CAB>/Staging"': _FOLDER_AS_FILE,
    "spindoctor introvideo install-autorun --apply": _SCHTASKS_FAILS,
    "spindoctor introvideo install-autorun --delay-minutes 1 --apply": _SCHTASKS_FAILS,
    "spindoctor introvideo uninstall-autorun": _SCHTASKS_FAILS,
    "spindoctor introvideo uninstall-autorun --apply": _SCHTASKS_FAILS,
    "spindoctor ledblinky audit": _MAME_WONT_START,
    "spindoctor ledblinky audit --all-roms": _MAME_WONT_START,
    'spindoctor ledblinky audit --report "<CAB>/Staging"': _MAME_WONT_START,
    "spindoctor ledblinky audit --system MAME": _MAME_WONT_START,
    "spindoctor ledblinky generate": _MAME_WONT_START,
    "spindoctor ledblinky generate --all-roms --apply": _MAME_WONT_START,
    "spindoctor ledblinky generate --apply": _MAME_WONT_START,
    "spindoctor ledblinky generate --overwrite --apply": _MAME_WONT_START,
    "spindoctor ledblinky generate --system MAME --apply": _MAME_WONT_START,
    'spindoctor ledblinky inspect-rom "Orbit Runner (USA)"': _MAME_WONT_START,
    "spindoctor ledblinky prune": _MAME_WONT_START,
    "spindoctor ledblinky prune --apply": _MAME_WONT_START,
    "spindoctor ledblinky prune --verbose": _MAME_WONT_START,
    "spindoctor ledblinky setup": _MAME_WONT_START,
    "spindoctor ledblinky setup --all-roms --apply": _MAME_WONT_START,
    "spindoctor ledblinky setup --apply": _MAME_WONT_START,
    "spindoctor ledblinky setup --apply --verbose": _MAME_WONT_START,
    "spindoctor ledblinky setup --overwrite --apply": _MAME_WONT_START,
}
