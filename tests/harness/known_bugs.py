"""Crashes the GUI contract test has found and that are not fixed yet.

Each entry is a command line as the baseline writes it, with why it
crashes. The contract test fails on any crash not listed here, and on any
entry here that no longer crashes, so this list can only shrink.
"""

_FOLDER_AS_FILE = "a folder given where a file is expected ends in PermissionError instead of a message"

KNOWN_CRASHES = {
    'spindoctor audit --all --report "<CAB>/Staging"': _FOLDER_AS_FILE,
    'spindoctor ledblinky audit --report "<CAB>/Staging"': _FOLDER_AS_FILE,
    'spindoctor report --all --format csv --output "<CAB>/Staging"': _FOLDER_AS_FILE,
    'spindoctor theme-scan --output "<CAB>/Staging"': _FOLDER_AS_FILE,
}
