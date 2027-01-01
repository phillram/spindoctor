"""Keep tests from opening windows on the computer that runs them.

SpinDoctor hands folders, files and web pages to the system: ``open`` on
macOS, ``xdg-open`` on Linux, ``os.startfile`` on Windows, and ``webbrowser``
everywhere. The GUI driver presses every such button, so without this a run
on a Mac leaves dozens of Finder windows behind.

:func:`install` replaces all of them for the whole process. What was asked for
goes to the innermost :func:`redirect`, else into :data:`unexpected`, which
fails the test that did it (``tests/conftest.py``). Tests that stub
``subprocess.Popen`` or ``os.startfile`` themselves work as before.
"""
from __future__ import annotations

import os
import subprocess
import sys
import webbrowser
from contextlib import contextmanager
from typing import Callable, List, Optional

PROGRAMS = {"open", "xdg-open"}
unexpected: List[str] = []
_handlers: List[Callable[[str], object]] = []
_installed = False


def _opens(args) -> Optional[str]:
    """What the command *args* asks the system to open; None for any other program."""
    argv = args.split() if isinstance(args, str) else (
        [os.fsdecode(args)] if isinstance(args, (bytes, os.PathLike)) else [os.fsdecode(a) for a in args])
    if not argv or os.path.basename(argv[0]) not in PROGRAMS:
        return None
    return " ".join(argv[1:])


def _hand_over(target, *_args, **_kwargs) -> bool:
    if _handlers:
        _handlers[-1](str(target))
    else:
        unexpected.append(str(target))
    return True


def install() -> None:
    """Block the system's openers for the rest of this process."""
    global _installed
    if _installed:
        return
    _installed = True
    real_init = subprocess.Popen.__init__

    def init(self, args, *rest, **kwargs):
        target = _opens(args)
        if target is None:
            return real_init(self, args, *rest, **kwargs)
        _hand_over(target)
        # The caller gets a program that really ran and succeeded.
        return real_init(self, [sys.executable, "-c", ""])

    subprocess.Popen.__init__ = init
    webbrowser.open = _hand_over
    if hasattr(os, "startfile"):
        os.startfile = _hand_over


@contextmanager
def redirect(handler: Callable[[str], object]):
    """Send what is opened to *handler* instead, for a test that expects it."""
    install()
    _handlers.append(handler)
    try:
        yield
    finally:
        _handlers.remove(handler)
