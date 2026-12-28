"""The GUI and the CLI are one product: every button must do what the baseline says.

``tests/harness`` presses every button of the real GUI (Apply off, then on)
against a synthetic cabinet and runs every command a button sends, and every
Console preset, through the real CLI in a sandbox. ``tests/gui_baseline.json``
pins the result: what each button does, the exact command lines it sends and
each one's exit code. Any difference fails here with the button named.

After an intended change, regenerate and review the diff::

    python -m tests.harness.baseline --write
    git diff tests/gui_baseline.json

The exact comparison runs on Windows, the cabinet's platform; elsewhere only
the platform-independent rules (no crash, no exception, nothing cut off) do.
"""
from __future__ import annotations

import json
import sys

import pytest

tk = pytest.importorskip("tkinter")

from tests.harness import baseline  # noqa: E402
from tests.harness.known_bugs import KNOWN_CRASHES  # noqa: E402

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")


@pytest.fixture(scope="module")
def observed():
    try:
        probe = tk.Tk()
        probe.destroy()
    except tk.TclError as exc:  # pragma: no cover - no display
        pytest.skip("no display for Tk: {}".format(exc))
    return baseline.collect()


def test_no_command_crashes(observed):
    crashed = observed["crashes"]
    new = {line: tail for line, tail in crashed.items() if line not in KNOWN_CRASHES}
    fixed = sorted(line for line in KNOWN_CRASHES if line not in crashed)
    problems = ["CRASH  {}\n{}".format(line, "\n".join("       " + t for t in tail.splitlines()))
                for line, tail in sorted(new.items())]
    problems += ["FIXED  {} (remove it from tests/harness/known_bugs.py)".format(line) for line in fixed]
    assert not problems, "\n".join(problems)


def test_no_button_raises_or_is_cut_off(observed):
    problems = []
    for key, states in sorted(observed["buttons"].items()):
        for state, entry in states.items():
            if "exception" in entry:
                problems.append("[{}] {}: raised {}".format(state, key, entry["exception"]))
            if "clipped" in entry:
                problems.append("[{}] {}: opened a window whose buttons are cut off: {}".format(
                    state, key, ", ".join(entry["clipped"])))
    assert not problems, "\n".join(problems)


def _diff(old: dict, new: dict, label: str):
    lines = []
    for key in sorted(set(old) | set(new)):
        if key not in old:
            lines.append("NEW {} {}: {}".format(label, key, json.dumps(new[key], ensure_ascii=False)))
        elif key not in new:
            lines.append("GONE {} {} (it was: {})".format(label, key, json.dumps(old[key], ensure_ascii=False)))
        elif old[key] != new[key]:
            lines.append("CHANGED {} {}\n   was: {}\n   now: {}".format(
                label, key, json.dumps(old[key], ensure_ascii=False), json.dumps(new[key], ensure_ascii=False)))
    return lines


@pytest.mark.skipif(sys.platform != "win32", reason="the baseline is recorded on Windows, the cabinet's platform")
def test_gui_matches_baseline(observed):
    pinned = json.loads(baseline.BASELINE.read_text(encoding="utf-8"))
    lines = _diff(pinned["buttons"], observed["buttons"], "button")
    lines += _diff(pinned["presets"], observed["presets"], "preset")
    shown = set()
    for line in list(lines):
        for run, tail in observed["outputs"].items():
            if run in line and run not in shown:
                shown.add(run)
                lines.append("OUTPUT of {}:\n{}".format(run, "\n".join("   " + t for t in tail.splitlines())))
    assert not lines, (
        "The GUI no longer matches tests/gui_baseline.json. If the change is intended, run\n"
        "  python -m tests.harness.baseline --write\nand review the diff.\n\n" + "\n".join(lines)
    )


# Presets with nothing to fill in run exactly as listed, so a usage error
# (exit 2) means the preset itself can't work. `doctor` exits 2 for a failed
# health check, which the synthetic cabinet is built to have.
_EXIT_2_MEANS_A_RESULT = {"doctor", "doctor --apply"}


def test_presets_without_placeholders_are_valid_commands(observed):
    broken = sorted(text for text, result in observed["presets"].items()
                    if "<" not in text and result.get("exit") == 2 and text not in _EXIT_2_MEANS_A_RESULT)
    assert not broken, "Console presets that are usage errors:\n" + "\n".join(broken)
