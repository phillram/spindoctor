"""The EXEs are built from ``build/lock-*.txt``, so those must cover every dependency."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

tomllib = pytest.importorskip("tomllib")  # Python 3.11
requirements = pytest.importorskip("packaging.requirements")

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("lock, build", [
    ("lock-win7.txt", "requirements-build.txt"), ("lock-win10.txt", "requirements-build-modern.txt"),
])
def test_the_lock_file_covers_what_the_exe_needs(lock, build):
    text = (ROOT / "build" / lock).read_text(encoding="utf-8")
    pinned = {re.sub(r"[-_.]+", "-", name).lower(): version
              for name, version in re.findall(r"^([\w.-]+)==(\S+)", text, re.MULTILINE)}
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    needed = project["dependencies"] + project["optional-dependencies"]["all"] + [
        line for line in (ROOT / "build" / build).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")]
    for text in needed:
        need = requirements.Requirement(text)
        version = pinned.get(need.name.lower())
        assert version and need.specifier.contains(version), (
            f"{lock} has {need.name} {version}, but {text} is needed: see \"Lock files\" in build/README.md")
