"""Windows Task Scheduler helpers for the wheel-refresh tools.

Wraps ``schtasks.exe`` so cabinet owners can register a "refresh on log
on" task without dropping into ``cmd.exe`` or fighting with the
``Task Scheduler`` MMC snap-in. The CLI surface is deliberately thin:
:func:`create_logon_task`, :func:`delete_logon_task`, :func:`task_exists`.

We deliberately *don't* depend on ``pywin32`` — ``schtasks.exe`` ships
with every supported Windows version (7 SP1+) and produces parseable
text output, so a subprocess wrapper keeps the build small (PyInstaller
bundle stays under the size budget) and works on the frozen exe without
extra DLLs.

On non-Windows the functions raise :class:`NotSupportedError` so the GUI
can surface a clear "Windows-only" message instead of failing mid-call.
"""
from __future__ import annotations

import codecs
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from . import _runtime


# Default task name used by SpinDoctor's GUI. Kept as a module constant so
# both the CLI helper (future) and the GUI agree on what to delete.
DEFAULT_LOGON_TASK = "SpinDoctor Refresh Wheels"


class NotSupportedError(RuntimeError):
    """Raised when called on a platform without Task Scheduler (i.e. not Windows)."""


def _interpret_schtasks_error(operation: str, output: str) -> str:
    """Turn an `schtasks.exe` failure into a friendly, actionable hint.

    schtasks's raw output is technically correct but rarely actionable
    for a cabinet owner — common failures (access denied, task already
    exists, syntax errors) each map to a one-line "do this next"
    explanation. Falls back to including the raw output verbatim when
    no rule matches so power users can still diagnose obscure issues.
    """
    lower = (output or "").lower()
    if "access is denied" in lower or "access denied" in lower:
        return (
            f"Could not {operation} — access denied by Windows.\n\n"
            "Run SpinDoctor as Administrator (right-click the binary, "
            '"Run as administrator") and try again. Task Scheduler '
            "writes to a system-wide store that requires admin rights."
        )
    if "already exists" in lower:
        return (
            f"Could not {operation} — a task with this name is already "
            "registered. Remove it first with the Disable auto-run button, then "
            "try again."
        )
    if "does not exist" in lower or "specified task does not exist" in lower:
        return (
            f"Could not {operation} — no task is currently registered. "
            "Use the Enable auto-run button to create one."
        )
    if "the system cannot find" in lower:
        return (
            f"Could not {operation} — Windows reported a missing "
            "component, usually a path that no longer exists.\n\n"
            f"Raw schtasks output:\n{output.strip() or '(no output)'}"
        )
    return (
        f"Could not {operation} (schtasks failed).\n\n"
        f"Raw output:\n{output.strip() or '(no output)'}"
    )


@dataclass
class TaskCreateResult:
    name: str
    command: str
    output: str


def _ensure_windows() -> None:
    if sys.platform != "win32":
        raise NotSupportedError(
            "Windows Task Scheduler integration is only available on Windows. "
            "On macOS/Linux, the equivalent is `crontab -e` with an "
            "`@reboot` line, or a launchd / systemd-user unit."
        )


def _run_schtasks(args: Sequence[str]) -> subprocess.CompletedProcess:
    """Run schtasks.exe with the given args and return the completed process.

    Capture stdout/stderr together so the GUI can show a single blob if
    something goes wrong — schtasks tends to write its actual error
    messages to stderr while emitting "SUCCESS" to stdout, so merging
    them keeps the user-facing message coherent.
    """
    try:
        return _start_schtasks(args)
    except OSError as exc:
        # schtasks.exe missing (stripped Windows image) or blocked by policy.
        raise RuntimeError(f"Could not run schtasks.exe: {exc}") from exc


def _start_schtasks(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 — args are constants, not user-supplied
        ["schtasks.exe", *args],
        capture_output=True,
        text=True,
        # schtasks writes in the console's OEM code page (cp437/cp850), not
        # the ANSI one text=True defaults to; some OEM bytes (e.g. in German
        # "Ungültig…") have no cp1252 mapping and would raise
        # UnicodeDecodeError instead of surfacing the friendly message.
        encoding="oem",
        errors="replace",
        check=False,
        # Hide the cmd window — these calls only ever happen on Windows
        # and a flashing console is jarring when the GUI is open.
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )


def write_task_bat(bat_path: Path, text: str) -> None:
    """Write a logon task's ``.bat`` in the code page ``cmd.exe`` reads it in.

    It takes UTF-8 for that code page too, and then looks for SpinDoctor in
    ``C:\\Users\\Jos├®``. A letter the code page lacks, such as the ã of
    ``João`` on a US Windows, is left to ``%USERPROFILE%``, which Windows fills
    in itself; one in a folder outside the user's own raises ValueError.
    """
    try:
        data = text.encode(_runtime._CMD_ENCODING)
    except UnicodeEncodeError:
        try:
            data = text.replace(str(Path.home()), "%USERPROFILE%").encode(_runtime._CMD_ENCODING)
        except UnicodeEncodeError as exc:
            raise ValueError(
                f"a Windows .bat file can't hold the letter {exc.object[exc.start]!r} in the path of "
                f"{sys.executable}. Move SpinDoctor to a folder without it, then try again."
            ) from exc
    bat_path.write_bytes(data)


def read_task_bat(bat_path: Path) -> str:
    """A logon task's ``.bat`` as ``cmd.exe`` reads it, so one an earlier
    SpinDoctor wrote in UTF-8 shows the wrong path it runs."""
    text = Path(bat_path).read_bytes().decode(_runtime._CMD_ENCODING, errors="replace")
    return text.replace("%USERPROFILE%", str(Path.home()))


def write_task_vbs(bat_path: Path, text: str) -> Path:
    """Write the ``.vbs`` that starts *bat_path* hidden, in UTF-16: the one
    Unicode encoding Windows Script Host reads (it takes UTF-8 for ANSI)."""
    vbs_path = bat_path.with_suffix(".vbs")
    vbs_path.write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    return vbs_path


def vbs_misses_bat(bat_path: Path) -> bool:
    """True when the ``.vbs`` can't find *bat_path*: an earlier SpinDoctor
    wrote it in UTF-8, and the path has a letter that isn't plain ASCII."""
    if str(bat_path).isascii():
        return False
    try:
        return not bat_path.with_suffix(".vbs").read_bytes().startswith(codecs.BOM_UTF16_LE)
    except OSError:
        return False


def runs_missing_exe(bat_path: Path) -> bool:
    """True when *bat_path* runs an ``.exe`` by full path that no longer exists.

    The logon tasks' ``.bat`` files run the SpinDoctor EXE that wrote them by
    full path. A portable upgrade that renames or moves it (3.4.0 renamed the
    GUI from ``spindoctor-gui.exe`` to ``spindoctor.exe``) leaves each
    ``start`` line pointing at nothing. A missing ``.bat``, or one that runs
    only commands from PATH (a source install), is False.
    """
    from .health import _bat_programs

    for exe in _bat_programs(Path(bat_path), read_task_bat):
        if "%" in exe or not os.path.isabs(exe):
            continue  # an environment variable or a relative path: not ours
        if not os.path.exists(exe):
            return True
    return False


def task_exists(name: str = DEFAULT_LOGON_TASK) -> bool:
    """Return True iff a scheduled task named *name* exists."""
    _ensure_windows()
    proc = _run_schtasks(["/Query", "/TN", name])
    # `/Query /TN` exits 0 when the task exists, 1 (or higher) when it
    # doesn't — schtasks doesn't have a dedicated "not found" exit code.
    return proc.returncode == 0


def create_logon_task(
    command: str,
    *,
    name: str = DEFAULT_LOGON_TASK,
    delay_minutes: Optional[int] = None,
) -> TaskCreateResult:
    """Register *command* to run at log-on under the current user.

    *command* is the literal command line schtasks will invoke (already
    quoted as needed). ``/RL LIMITED`` keeps the task running with the
    user's normal privileges — we don't need elevation to run the CLI
    helpers, and asking for it would force a UAC prompt every log-on.

    *delay_minutes* maps to schtasks' ``/DELAY`` flag — useful when
    other startup tasks (HyperSpin, RocketLauncher) take a moment to
    settle and you don't want the rebuild fighting them for the disk.
    """
    _ensure_windows()
    if not command.strip():
        raise ValueError("command must not be empty")

    args = [
        "/Create",
        "/TN", name,
        "/TR", command,
        "/SC", "ONLOGON",
        "/RL", "LIMITED",
        # /F = overwrite an existing task with the same name; without it
        # schtasks errors on a second create. Idempotent-by-default
        # matches the rest of SpinDoctor's apply commands.
        "/F",
    ]
    if delay_minutes is not None:
        if delay_minutes < 0 or delay_minutes > 9999:
            raise ValueError("delay_minutes must be between 0 and 9999")
        args += ["/DELAY", f"{delay_minutes:04d}:00"]

    proc = _run_schtasks(args)
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(
            _interpret_schtasks_error(f"create the task '{name}'", output)
        )
    return TaskCreateResult(name=name, command=command, output=output.strip())


def delete_logon_task(name: str = DEFAULT_LOGON_TASK) -> str:
    """Delete the scheduled task named *name*. Returns schtasks output.

    Raises :class:`RuntimeError` if the task doesn't exist OR the delete
    fails — callers that want "delete-if-exists" semantics should check
    :func:`task_exists` first.
    """
    _ensure_windows()
    proc = _run_schtasks(["/Delete", "/TN", name, "/F"])
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(
            _interpret_schtasks_error(f"remove the task '{name}'", output)
        )
    return output.strip()
