"""Crashes the GUI contract test has found and that are not fixed yet.

Each entry is a command line as the baseline writes it, with why it
crashes. The contract test fails on any crash not listed here, and on any
entry here that no longer crashes, so this list can only shrink.
"""

KNOWN_CRASHES = {}
