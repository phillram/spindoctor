"""Progress as plain lines, for output that isn't a terminal."""
from __future__ import annotations

import threading
import time

from rich.errors import MarkupError
from rich.markup import render
from rich.progress import Progress

FIRST_SECONDS = 2.0
EVERY_SECONDS = 10.0


class LineProgress(Progress):
    """A :class:`rich.progress.Progress` that prints how far it is every so often.

    A thread of its own does that, so one long step, such as copying a large
    folder, shows that it is still going.
    """

    def __init__(self, *columns, **options) -> None:
        super().__init__(*columns, **options)
        self._lines_ended = threading.Event()
        self._lines_started = time.monotonic()

    def start(self) -> None:
        super().start()
        self._lines_started = time.monotonic()
        threading.Thread(target=self._print_lines, daemon=True).start()

    def stop(self) -> None:
        self._lines_ended.set()
        super().stop()

    def _print_lines(self) -> None:
        wait = FIRST_SECONDS
        while not self._lines_ended.wait(wait):
            wait = EVERY_SECONDS
            line = self._line()
            if line:
                self.console.print(line, style="dim", markup=False, highlight=False)

    def _line(self) -> str:
        running = [task for task in self.tasks if not task.finished]
        if not running:
            return ""
        task = running[-1]
        try:
            text = render(task.description).plain
        except MarkupError:   # a game's own name can look like markup
            text = task.description
        seconds = int(time.monotonic() - self._lines_started)
        parts = [f"  {text}"]
        if task.total:
            parts.append(f"{int(task.completed)} of {int(task.total)} done")
        parts.append(f"{seconds // 60}m{seconds % 60:02d}s")
        return ", ".join(parts)
