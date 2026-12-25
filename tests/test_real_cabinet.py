"""Every button and Console preset, run against the owner's real cabinet.

The cabinet is a private, stripped copy (see ``tests/harness/real_cabinet.py``);
CI checks it out and sets ``SPINDOCTOR_CABINET``. Without it these tests skip,
so pull requests from forks still run the synthetic-cabinet contract tests.

Beyond the synthetic contract (no crash, no exception, nothing cut off), this
pins what each command *changes* in the cabinet, so a release that changes a
button's effect fails until the change is reviewed, and it fails when a
preview (Apply changes off) changes the cabinet.

After an intended change, regenerate the private baseline and review it::

    set SPINDOCTOR_CABINET=<checkout of the private cabinet repo>
    python -m tests.harness.baseline --real --write
    git -C %SPINDOCTOR_CABINET% diff baseline.json
"""
from __future__ import annotations

import json
import sys

import pytest

from tests.harness import real_cabinet

tk = pytest.importorskip("tkinter")

pytestmark = [
    pytest.mark.skipif(real_cabinet.checkout() is None,
                       reason="no private cabinet checkout ({} not set)".format(real_cabinet.CABINET_ENV)),
    pytest.mark.skipif(sys.platform != "win32", reason="the cabinet runs Windows"),
    pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning"),
]


@pytest.fixture(scope="module")
def observed():
    from tests.harness import baseline

    try:
        probe = tk.Tk()
        probe.destroy()
    except tk.TclError as exc:  # pragma: no cover - no display
        pytest.skip("no display for Tk: {}".format(exc))
    return baseline.collect(real=True)


@pytest.fixture(scope="module")
def pinned():
    path = real_cabinet.baseline_path()
    if path is None or not path.is_file():
        pytest.fail("the cabinet checkout has no baseline.json; run python -m tests.harness.baseline --real --write")
    return json.loads(path.read_text(encoding="utf-8"))


def _tail(observed, line):
    tail = observed["outputs"].get(line, "")
    return "\n".join("       " + t for t in tail.splitlines())


def test_no_command_crashes_on_the_cabinet(observed):
    problems = ["CRASH  {}\n{}".format(line, _tail(observed, line)) for line in sorted(observed["crashes"])]
    assert not problems, "\n".join(problems)


def test_no_button_raises_or_is_cut_off_on_the_cabinet(observed):
    problems = []
    for key, states in sorted(observed["buttons"].items()):
        for state, entry in states.items():
            if "exception" in entry:
                problems.append("[{}] {}: raised {}".format(state, key, entry["exception"]))
            if "clipped" in entry:
                problems.append("[{}] {}: buttons cut off: {}".format(state, key, ", ".join(entry["clipped"])))
    assert not problems, "\n".join(problems)


def test_previews_leave_the_cabinet_alone(observed, pinned):
    """With Apply changes off, a button may write reports, never the cabinet.
    Ones already in the baseline are known bugs; the list can only shrink."""
    known = pinned.get("preview_writes", {})
    now = observed["preview_writes"]
    problems = ["PREVIEW WROTE  {}\n{}".format(key, "\n".join("       " + c for c in changes))
                for key, changes in sorted(now.items()) if key not in known]
    problems += ["FIXED  {} no longer writes in a preview (regenerate the baseline)".format(key)
                 for key in sorted(known) if key not in now]
    assert not problems, "\n".join(problems)


def _diff(old: dict, new: dict, label: str):
    lines = []
    for key in sorted(set(old) | set(new)):
        if key not in old:
            lines.append("NEW {} {}: {}".format(label, key, json.dumps(new[key], ensure_ascii=False)))
        elif key not in new:
            lines.append("GONE {} {}".format(label, key))
        elif old[key] != new[key]:
            lines.append("CHANGED {} {}\n   was: {}\n   now: {}".format(
                label, key, json.dumps(old[key], ensure_ascii=False), json.dumps(new[key], ensure_ascii=False)))
    return lines


def test_cabinet_matches_its_baseline(observed, pinned):
    lines = _diff(pinned["buttons"], observed["buttons"], "button")
    lines += _diff(pinned["presets"], observed["presets"], "preset")
    shown = set()
    for line in list(lines):
        for run in observed["outputs"]:
            if run in line and run not in shown:
                shown.add(run)
                lines.append("OUTPUT of {}:\n{}".format(run, _tail(observed, run)))
    assert not lines, (
        "Buttons or presets now do something different on the real cabinet. If intended, run\n"
        "  python -m tests.harness.baseline --real --write\n"
        "and commit the reviewed baseline.json to the private cabinet repository.\n\n" + "\n".join(lines))
