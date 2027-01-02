"""Progress as plain lines, which the GUI asks for."""
from __future__ import annotations

import io
import time

import pytest
from rich.console import Console

from spindoctor import _progress, cli


@pytest.fixture
def output(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=100))
    monkeypatch.setattr(_progress, "FIRST_SECONDS", 0.01)
    return out


def _wait_for(out, text):
    end = time.monotonic() + 5
    while text not in out.getvalue() and time.monotonic() < end:
        time.sleep(0.01)
    return out.getvalue()


def test_a_long_step_shows_how_far_it_is(monkeypatch, output):
    monkeypatch.setenv("SPINDOCTOR_PROGRESS", "lines")
    with cli._make_progress(count=True) as progress:
        task = progress.add_task("Copying [bold]Game [/USA][/bold]", total=40)
        progress.advance(task, 3)
        # A name that looks like markup must not end the thread that prints.
        assert "3 of 40 done" in _wait_for(output, "done")


def test_piped_output_has_no_progress_unless_asked(monkeypatch, output):
    monkeypatch.delenv("SPINDOCTOR_PROGRESS", raising=False)
    with cli._make_progress() as progress:
        progress.add_task("Copying", total=40)
        time.sleep(0.1)
    assert "Copying" not in output.getvalue()
