"""Running the tests must not open windows on the computer they run on."""
from __future__ import annotations

import os
import subprocess
import webbrowser

import pytest

from tests.harness import openers


@pytest.mark.parametrize("ask", [
    pytest.param(lambda p: subprocess.run(["open", str(p)], check=True), id="macos"),
    pytest.param(lambda p: subprocess.Popen(["/usr/bin/xdg-open", str(p)]).wait(), id="linux"),
    pytest.param(lambda p: webbrowser.open(str(p)), id="browser"),
    pytest.param(lambda p: os.startfile(str(p)), id="windows",
                 marks=pytest.mark.skipif(not hasattr(os, "startfile"), reason="Windows only")),
])
def test_opening_something_is_reported_and_nothing_opens(tmp_path, ask):
    opened = []
    with openers.redirect(opened.append):
        ask(tmp_path)
    assert opened == [str(tmp_path)]

    ask(tmp_path)  # with no test expecting it, it is kept for the check in conftest.py
    assert openers.unexpected == [str(tmp_path)]
    openers.unexpected.clear()
