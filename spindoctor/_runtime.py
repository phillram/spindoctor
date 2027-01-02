"""Embedded command workers for self-contained frozen GUI/CLI executables."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence


WORKER_FLAG = "--run-tool"
GUI_EXE = "spindoctor.exe"      # windowed: no console window of its own
CLI_EXE = "spindoctor-cli.exe"  # console program: ``start`` opens a console for it
EXE_PATH_FILE = "spindoctor-path.txt"  # in ~/.spindoctor: the EXE opened last
_CMD_ENCODING = "oem" if sys.platform == "win32" else "utf-8"
TOOL_MODULES = {
    "spindoctor": "spindoctor.cli",
    "spindoctor-fav": "spindoctor.favorites",
    "spindoctor-recent": "spindoctor.recent",
    "spindoctor-stats": "spindoctor.playtime",
}


#: How the names of the one-file EXE loader's private variables start. It sets
#: them for its own child: the EXE, the temporary folder it unpacked itself to,
#: and how deep the child is.
_LOADER_PREFIXES = ("_PYI_", "_MEIPASS")


def outside_env() -> "dict[str, str]":
    """The environment for a program that isn't SpinDoctor and may outlive it.

    Without the one-file loader's own variables. A SpinDoctor EXE that finds
    them takes itself for a child of the one that set them, and loads Python
    from that one's temporary folder. HyperSpin or Explorer started with them
    hands them to every helper it starts later, when that folder is gone:
    "Failed to load Python DLL".
    """
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(_LOADER_PREFIXES)}


def frozen_tool_command(name: str) -> list[str]:
    """Invoke a bundled worker, never a possibly stale sibling/PATH binary."""
    if name not in TOOL_MODULES:
        raise ValueError(f"Unknown SpinDoctor tool: {name!r}")
    return [sys.executable, WORKER_FLAG, name]


def tool_command_text(name: str) -> str:
    """Command prefix for generated Windows batch files and scheduled tasks."""
    if name not in TOOL_MODULES:
        raise ValueError(f"Unknown SpinDoctor tool: {name!r}")
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" {WORKER_FLAG} {name}'
    return name


def windowless_exe() -> str:
    """The running EXE, or the windowless one beside it when that is the console EXE.

    For a ``.bat`` that ``start``s a command in a process of its own: from
    the console EXE, ``start`` opens a console window for it, in front of
    HyperSpin.  ``spindoctor.exe`` beside ``spindoctor-cli.exe`` has the same
    commands and no window.
    """
    exe = sys.executable
    if os.path.basename(exe).lower() == CLI_EXE:
        gui = os.path.join(os.path.dirname(exe), GUI_EXE)
        if os.path.isfile(gui):
            return gui
    return exe


def _exe_path_file() -> Path:
    return Path.home() / ".spindoctor" / EXE_PATH_FILE


def remember_exe() -> None:
    """Save where this EXE is, for cabinet helpers whose own EXE is gone.

    Called when the GUI or CLI starts (not for embedded workers). Written only
    when it changes, in the code page ``cmd.exe`` reads it with. Best effort:
    a helper that finds nothing here says what to do.
    """
    if not getattr(sys, "frozen", False):
        return
    from ._utils import atomic_write_bytes

    try:
        data = (windowless_exe() + "\r\n").encode(_CMD_ENCODING)
        path = _exe_path_file()
        if path.is_file() and path.read_bytes() == data:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, data)
    except (OSError, ValueError):
        pass


def remembered_exe() -> Optional[str]:
    """The EXE :func:`remember_exe` saved, if it is still there."""
    try:
        exe = _exe_path_file().read_bytes().decode(_CMD_ENCODING).strip()
    except (OSError, ValueError):
        return None
    return exe if exe and os.path.isfile(exe) else None


def helper_exe_lines(exe: str, *, hidden: bool = False) -> str:
    """``.bat`` lines that set ``%SPINDOCTOR_EXE%`` (quoted) for a cabinet helper.

    The EXE that wrote the helper while it exists, so two installs side by
    side don't take helpers from each other; once it is moved or renamed, the
    one :func:`remember_exe` saved last. With neither, the helper says so and
    ends with exit code 2 (file not found); a *hidden* one only ends, as
    nobody could press a key in its console. The one-file loader's variables
    are cleared, in case HyperSpin or Explorer was started with them (see
    :func:`outside_env`).
    """
    saved = f'"%USERPROFILE%\\.spindoctor\\{EXE_PATH_FILE}"'
    problem = "" if hidden else (
        "echo SpinDoctor was moved or renamed. Open it once, then try this again.\r\n"
        "pause\r\n"
    )
    return (
        f'set SPINDOCTOR_EXE="{exe}"\r\n'
        "if exist %SPINDOCTOR_EXE% goto run\r\n"
        "REM Moved or renamed: use the place SpinDoctor was last opened from.\r\n"
        "set SPINDOCTOR_LAST=\r\n"
        f"if exist {saved} set /p SPINDOCTOR_LAST=<{saved}\r\n"
        'set SPINDOCTOR_EXE="%SPINDOCTOR_LAST%"\r\n'
        "if exist %SPINDOCTOR_EXE% goto run\r\n"
        f"{problem}"
        "exit /b 2\r\n"
        ":run\r\n"
        "REM Start fresh, not as part of a SpinDoctor that has closed since.\r\n"
        "set _PYI_ARCHIVE_FILE=\r\n"
        "set _PYI_APPLICATION_HOME_DIR=\r\n"
        "set _PYI_PARENT_PROCESS_LEVEL=\r\n"
    )


def missing_exe_guard() -> str:
    """First command of a generated logon-task ``.bat``: quit when this EXE is gone.

    ``start`` of a program that no longer exists makes Windows show
    "Windows cannot find ..." once per ``start`` line, on the cabinet screen
    at every log on, after an upgrade renames or moves the EXE. This line
    ends the ``.bat`` first with exit code 2 (file not found), which Task
    Scheduler shows as its Last Run Result. Empty on a source install, whose
    ``.bat`` runs commands from PATH.
    """
    if getattr(sys, "frozen", False):
        return f'if not exist "{sys.executable}" exit /b 2\r\n'
    return ""


def _windows_stream(handle_id: int, mode: str):
    """Open a private fd for an inherited Windows pipe/redirected handle.

    Windowed PyInstaller executables set sys.std* to None even when Popen
    explicitly supplied pipes. The native standard handles still carry those
    pipes. Duplicate before wrapping so closing the Python stream cannot
    invalidate the process's original standard handle.
    """
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.DuplicateHandle.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    kernel.DuplicateHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.GetStdHandle(handle_id)
    if handle in (None, 0, ctypes.c_void_p(-1).value):
        raise OSError("No inherited standard handle")
    process = kernel.GetCurrentProcess()
    duplicate = wintypes.HANDLE()
    if not kernel.DuplicateHandle(process, handle, process, ctypes.byref(duplicate), 0, False, 2):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        flags = (os.O_RDONLY if mode == "r" else os.O_WRONLY) | os.O_BINARY
        fd = msvcrt.open_osfhandle(duplicate.value, flags)
    except (OSError, ValueError):
        kernel.CloseHandle(duplicate)
        raise
    try:
        return os.fdopen(fd, mode, buffering=1, encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        os.close(fd)
        raise


def _child_pids(pid: int, exe_name: str) -> list[int]:
    """Direct children of *pid* whose executable file name is *exe_name*."""
    from . import _win32

    return [
        p.pid for p in _win32.list_processes()
        if p.parent == pid and p.pid != pid and p.name.lower() == exe_name.lower()
    ]


def _terminate_pid(pid: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(1, False, pid)  # PROCESS_TERMINATE
    if handle:
        try:
            kernel.TerminateProcess(handle, 1)
        finally:
            kernel.CloseHandle(handle)


def _stop_file(pid: int) -> Path:
    return Path(tempfile.gettempdir()) / f"spindoctor-stop-{pid}"


@contextmanager
def asked_to_stop() -> "Iterator[Callable[[], bool]]":
    """Let :func:`stop_worker` ask this process to end instead of ending it:
    for work that has to end another program or remove a partial file first.

    Gives a function to call every moment or so; once it returns True, tidy up
    and exit. A file does the asking, as Windows has no signal that reaches a
    process without a console.
    """
    path = _stop_file(os.getpid())
    try:
        path.touch()
        there = True
    except OSError:
        there = False       # Stop ends this process at once, as any other
    try:
        yield lambda: there and not path.exists()
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def process_running(pid: int) -> bool:
    """Whether *pid* runs; True as well when that can't be told."""
    try:
        if sys.platform == "win32":
            from . import _win32

            return any(p.pid == pid for p in _win32.list_processes())
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        pass
    return True


def stop_worker(proc, timeout: float = 5.0) -> None:
    """Stop *proc*, including the real process behind a one-file launcher.

    One that is :func:`asked_to_stop` gets *timeout* seconds to end by itself.

    A PyInstaller one-file EXE is a launcher that runs the program in a child
    process with the same file name. Terminating only the launcher leaves that
    child running, still changing files. Ending the child first lets the
    launcher exit by itself and delete its temporary extraction folder.
    """
    if proc.poll() is not None:
        return
    exe_name = os.path.basename(str(getattr(proc, "args", [""])[0]))

    def find_children() -> list[int]:
        try:
            return _child_pids(proc.pid, exe_name) if exe_name and sys.platform == "win32" else []
        except OSError:
            return []

    children = find_children()
    asked = False
    for pid in [proc.pid, *children]:
        try:
            _stop_file(pid).unlink()
            asked = True
        except OSError:
            pass
    if asked:
        try:
            proc.wait(timeout)
            return
        except subprocess.TimeoutExpired:
            pass
    if children:
        # Found again: Windows gives the number of one that ended to another program.
        for pid in find_children():
            try:
                _terminate_pid(pid)
            except OSError:
                pass
        try:
            proc.wait(timeout)
            return
        except subprocess.TimeoutExpired:
            pass
    try:
        proc.terminate()
    except OSError:
        pass


def ensure_worker_stdio() -> None:
    """Restore redirected streams, or use EOF/devnull when truly detached."""
    for name, handle_id, mode in (("stdin", -10, "r"), ("stdout", -11, "w"), ("stderr", -12, "w")):
        if getattr(sys, name) is not None:
            continue
        stream = None
        if sys.platform == "win32":
            try:
                stream = _windows_stream(handle_id, mode)
            except (OSError, ValueError):
                pass
        if stream is None:
            stream = open(os.devnull, mode, encoding="utf-8", errors="replace")
        setattr(sys, name, stream)


def run_tool(name: str, args: Sequence[str]) -> int:
    """Run an allowlisted tool without opening Tk or entering the GUI lock."""
    ensure_worker_stdio()
    if name not in TOOL_MODULES:
        print(f"Unknown SpinDoctor tool: {name!r}", file=sys.stderr)
        return 2
    try:
        if name == "spindoctor":
            from .cli import cli

            cli.main(args=list(args), prog_name=name)
            return 0
        if name == "spindoctor-fav":
            from .favorites import main
        elif name == "spindoctor-recent":
            from .recent import main
        else:
            from .playtime import main
        return main(list(args)) or 0
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception:
        # A failed worker must report its traceback through the output pipe,
        # not trigger PyInstaller's windowed "failed to execute script" dialog.
        traceback.print_exc()
        return 1


def dispatch_worker(args: Sequence[str]) -> int:
    if not args:
        ensure_worker_stdio()
        print(f"{WORKER_FLAG} requires a tool name.", file=sys.stderr)
        return 2
    return run_tool(args[0], args[1:])


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    """Frozen/pip CLI entry point; normal CLI arguments stay unchanged."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == [WORKER_FLAG]:
        return dispatch_worker(args[1:])
    remember_exe()
    return run_tool("spindoctor", args)
