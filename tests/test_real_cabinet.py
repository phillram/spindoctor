"""Every button and Console preset, run against the owner's real cabinet.

The cabinet is a private, stripped copy (see ``tests/harness/real_cabinet.py``);
the weekly workflow (``.github/workflows/real-cabinet.yml``) checks it out and
sets ``SPINDOCTOR_CABINET``; pushes, pull requests and releases skip it. Without it these tests skip, and the synthetic-cabinet contract tests run.

Beyond the synthetic contract (no crash, no exception, nothing cut off), this
pins what each command *changes* in the cabinet, so a release that changes a
button's effect fails until the change is reviewed, and it fails when a
preview (Apply changes off) changes the cabinet.

Closer to the cabinet, as CI runs it:

* ``SPINDOCTOR_CABINET_E_ROOT``: a folder on another drive for the ROM stand-ins
  (the cabinet has Arcade on D: and ROMs on E:), so cross-drive paths are real.
* ``SPINDOCTOR_EXE_DIR``: a folder of EXEs built with
  ``SPINDOCTOR_BUILD_RUNTIME_HOOK=tests/harness/frozen_guard_hook.py python build/build_windows.py``;
  commands then run through ``spindoctor-cli.exe`` with only Windows on PATH, as on the cabinet.

Every file a command writes is also checked for damage the cabinet's programs
can't read past (``tests/harness/file_checks.py``).

After an intended change, regenerate the private baseline and review it::

    set SPINDOCTOR_CABINET=<checkout of the private cabinet repo>
    python -m tests.harness.baseline --real --write
    git -C %SPINDOCTOR_CABINET% diff baseline.json

``SPINDOCTOR_CABINET_SHARD=i/n`` runs and checks only part *i* of *n*, so CI
runs the parts on separate machines at once. The parts are split by how long
each button and preset took (``seconds.json`` in the private cabinet repo), so
they take about as long; ``SPINDOCTOR_HARNESS_TIMINGS=<file>`` writes this
part's times (names and seconds only) for refreshing it::

    python -m tests.harness.baseline --seconds-from timings-*.json

GitHub's logs for this public repository are public, so there a failure names
only the commands that differ, never the cabinet's files or output: run these
tests locally against the private cabinet to see the details.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tests.harness import baseline, real_cabinet

tk = pytest.importorskip("tkinter")

pytestmark = [
    pytest.mark.skipif(real_cabinet.checkout() is None,
                       reason="no private cabinet checkout ({} not set)".format(real_cabinet.CABINET_ENV)),
    pytest.mark.skipif(sys.platform != "win32", reason="the cabinet runs Windows"),
    pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning"),
]


_TIMINGS_ENV = "SPINDOCTOR_HARNESS_TIMINGS"
_DETAILS_ENV = "SPINDOCTOR_HARNESS_DETAILS"


@pytest.fixture(scope="module")
def observed(pinned):
    """What the cabinet does now. A result that differs from *pinned* is run
    again in a new copy of the cabinet first (``baseline.collect``), so a
    leftover in a reused copy isn't reported as SpinDoctor's."""
    from tests.harness import baseline

    try:
        probe = tk.Tk()
        probe.destroy()
    except tk.TclError as exc:  # pragma: no cover - no display
        pytest.skip("no display for Tk: {}".format(exc))
    part = baseline.shard_from_env()
    data = baseline.collect(real=True, part=part, plan=baseline.plan_for(part), pinned=pinned)
    timings = os.environ.get(_TIMINGS_ENV)
    if timings:  # names and seconds only: CI prints the slowest and keeps the file
        Path(timings).write_text(json.dumps({"seconds": data["seconds"], "phases": data["phases"],
                                             "rechecked": data["rechecked"]},
                                            indent=1, ensure_ascii=False), encoding="utf-8")
    details = os.environ.get(_DETAILS_ENV)
    if details and data["first_try"]:  # private: CI pushes it to the results repository
        with open(details, "a", encoding="utf-8") as f:
            f.write("Differed at first, matched when run again in a new copy of the cabinet:\n")
            for key, lines in sorted(data["first_try"].items()):
                f.write("{}\n{}\n".format(key, "\n".join("   " + line for line in lines)))
            f.write("\n")
    return data


@pytest.fixture(scope="module")
def pinned():
    path = real_cabinet.baseline_path()
    if path is None or not path.is_file():
        pytest.fail("the cabinet checkout has no baseline.json; run python -m tests.harness.baseline --real --write")
    from tests.harness import baseline

    part = baseline.shard_from_env()
    return baseline.restrict(json.loads(path.read_text(encoding="utf-8")), part, baseline.plan_for(part))


_PUBLIC_LOG = bool(os.environ.get("GITHUB_ACTIONS"))


def _fail(header: str, problems: list, keys: list) -> None:
    """Fail with *problems* in full, or on GitHub with only *keys* (command and
    button names, all public in this repository's own source).

    With ``SPINDOCTOR_HARNESS_DETAILS=<file>``, *problems* in full are also
    added to that file; CI pushes it to the private results repository."""
    if not problems:
        return
    details = os.environ.get(_DETAILS_ENV)
    if details:
        with open(details, "a", encoding="utf-8") as f:
            f.write("{}\n{}\n\n".format(header, "\n".join(problems)))
    if _PUBLIC_LOG:
        pytest.fail("{}\n{}\n\nThe cabinet's files and output are kept out of this public log: CI pushes "
                    "the details to the private results repository, or run tests/test_real_cabinet.py "
                    "locally against the private cabinet to see them."
                    .format(header, "\n".join("  " + k for k in sorted(set(keys)))), pytrace=False)
    pytest.fail("{}\n{}".format(header, "\n".join(problems)), pytrace=False)


def _tail(observed, line):
    tail = observed["outputs"].get(line, "")
    return "\n".join("       " + t for t in tail.splitlines())


def test_no_command_crashes_on_the_cabinet(observed):
    problems = ["CRASH  {}\n{}".format(line, _tail(observed, line)) for line in sorted(observed["crashes"])]
    _fail("Commands crashed on the cabinet:", problems, list(observed["crashes"]))


def test_no_button_raises_or_is_cut_off_on_the_cabinet(observed):
    problems, keys = [], []
    for key, states in sorted(observed["buttons"].items()):
        for state, entry in states.items():
            if "exception" in entry:
                problems.append("[{}] {}: raised {}".format(state, key, entry["exception"]))
                keys.append("[{}] {}: raised".format(state, key))
            if "clipped" in entry:
                problems.append("[{}] {}: buttons cut off: {}".format(state, key, ", ".join(entry["clipped"])))
                keys.append("[{}] {}: buttons cut off".format(state, key))
    _fail("Buttons raised or were cut off on the cabinet:", problems, keys)


def test_previews_leave_the_cabinet_alone(observed, pinned):
    """With Apply changes off, a button may write reports, never the cabinet.
    Ones already in the baseline are known bugs; the list can only shrink."""
    known = pinned.get("preview_writes", {})
    now = observed["preview_writes"]
    problems = ["PREVIEW WROTE  {}\n{}".format(key, "\n".join("       " + c for c in changes))
                for key, changes in sorted(now.items()) if key not in known]
    problems += ["FIXED  {} no longer writes in a preview (regenerate the baseline)".format(key)
                 for key in sorted(known) if key not in now]
    keys = (["PREVIEW WROTE  " + k for k in now if k not in known]
            + ["FIXED  " + k for k in known if k not in now])
    _fail("Previews and the cabinet:", problems, keys)


def test_writes_keep_files_readable_by_the_cabinet(observed, pinned):
    """A command may change what a file says, not whether HyperSpin, RocketLauncher
    and LEDBlinky can still read it: XML that parses, the same encoding, BOM and
    line endings (``tests/harness/file_checks.py``). Known cases can only shrink."""
    known = pinned.get("damaged_files", {})
    now = observed["damaged_files"]
    problems = ["DAMAGED  {}\n{}".format(run, "\n".join("       " + d for d in found))
                for run, found in sorted(now.items()) if set(found) - set(known.get(run, []))]
    problems += ["FIXED  {} no longer damages files (regenerate the baseline)".format(run)
                 for run in sorted(known) if run not in now]
    keys = (["DAMAGED  " + r for r, found in now.items() if set(found) - set(known.get(r, []))]
            + ["FIXED  " + r for r in known if r not in now])
    _fail("Files the cabinet must still read:", problems, keys)


def test_undo_puts_the_cabinet_back(observed):
    """Each undo preset runs after the command it undoes, in the same copy: once
    it succeeds, no cabinet file may stay changed or missing (backups and
    manifests it leaves are fine)."""
    problems, keys = [], []
    for text, entry in sorted(observed["presets"].items()):
        if entry["exit"] != 0 or not ("--undo" in text or text.startswith("scrub-restore")):
            continue
        left = [c for c in entry.get("changes", [])
                if c.startswith(("modified ", "deleted ")) and c.split(" ", 1)[1].startswith(("Arcade/", "E/"))]
        if left:
            problems.append("{}\n{}".format(text, "\n".join("       " + c for c in left)))
            keys.append(text)
    _fail("Undo left the cabinet changed:", problems, keys)


def _diff(old: dict, new: dict, label: str, keys: list):
    lines = []
    for key in sorted(set(old) | set(new)):
        if key not in old:
            lines.append("NEW {} {}: {}".format(label, key, json.dumps(new[key], ensure_ascii=False)))
            keys.append("NEW {} {}".format(label, key))
        elif key not in new:
            lines.append("GONE {} {}".format(label, key))
            keys.append(lines[-1])
        elif old[key] != new[key]:
            lines.append("CHANGED {} {}\n{}".format(
                label, key, "\n".join("   " + line for line in baseline.lines_of_change(old[key], new[key]))))
            keys.append("CHANGED {} {}\n{}".format(label, key, "\n".join(
                "      " + line for line in baseline.shape_of_change(old[key], new[key]))))
    return lines


def test_cabinet_matches_its_baseline(observed, pinned):
    keys: list = []
    lines = _diff(pinned["buttons"], observed["buttons"], "button", keys)
    lines += _diff(pinned["presets"], observed["presets"], "preset", keys)
    shown = set()
    for line in list(lines):
        for run in observed["outputs"]:
            if run in line and run not in shown:
                shown.add(run)
                lines.append("OUTPUT of {}:\n{}".format(run, _tail(observed, run)))
    _fail("Buttons or presets now do something different on the real cabinet. If intended, run\n"
          "  python -m tests.harness.baseline --real --write\n"
          "and commit the reviewed baseline.json to the private cabinet repository.\n", lines, keys)
