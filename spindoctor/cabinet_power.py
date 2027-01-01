"""Leave the cabinet from HyperSpin: the Toolkit power helpers.

`install-tools --tool shut-down-cabinet` adds a helper that runs
``spindoctor toolkit shutdown``.  Every helper that leaves HyperSpin shares
the one sequence in :func:`run`:

1. A full-screen countdown, "Shutting down in 5" over "Press Esc to cancel"
   (:mod:`spindoctor.toolkit_screen`).  Esc stops here and puts HyperSpin back
   in front.
2. HyperSpin is closed the polite way, with ``WM_CLOSE``, so it saves its
   settings and runs its exit programs.  A RocketLauncher still running is
   ended first: HyperSpin waiting for its "game" ignores the close.  HyperSpin
   is forced after 3 s.
3. LEDBlinky is told to quit (``LEDBlinky.exe 2``), because HyperSpin sends
   that only on its own exit, not when it is closed from outside, and the
   panel would stay on the last layout.  Not twice: if HyperSpin's
   ``log.txt`` shows it sent the quit, none is sent.  Nothing waits for its
   quit animation, which can run for half a minute.
4. The action, at once.  Shut Down runs ``shutdown.exe /s /f /t 0`` and
   Restart ``shutdown.exe /r /f /t 0`` (``/f`` so an "app is preventing
   shutdown" screen can't stall it; Windows ends LEDBlinky and HyperSpin's
   exit programs with everything else).  If Windows refuses, HyperSpin is
   started again so the cabinet isn't left on the desktop.  Exit To Windows:
   the screen goes, Explorer is restarted so the taskbar HyperSpin hid comes
   back, and only then, with no window, are HyperSpin's startup script and
   LEDBlinky's quit waited for (:func:`settle`), and every PAC-LED64 light is
   set to 0 (:func:`lights_off`), since LEDBlinky's quit can leave a board lit.

Every step is logged to ``~/.spindoctor/toolkit.log``.  The Windows calls sit
behind :class:`WindowsOps`, so tests drive the sequence with fakes.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from . import config as config_mod

HYPERSPIN = "HyperSpin.exe"
ROCKETLAUNCHER = "RocketLauncher.exe"
LEDBLINKY = "LEDBlinky.exe"
#: HyperSpin's own helper, which runs the exit programs set in HyperHQ.
STARTUP_SCRIPT = "HyperSpin Startup Script.exe"
CLOSE_WAIT = 3.0     # HyperSpin closes in under a second; one that hasn't by then won't
FORCE_WAIT = 5.0     # … and to go after it is terminated
HOLD_AFTER = 30.0    # the black screen stays up while Windows closes everything
EXPLORER_WAIT = 1.5  # Windows usually starts a new Explorer by itself within this
HELPER_WAIT = 5.0    # HyperSpin's startup script, once on the desktop
LEDBLINKY_WAIT = 30.0  # LEDBlinky's random quit animation (8-25 s seen on a real cabinet)
START_CHECK = 2.0        # a restarted LEDBlinky must still be running this long after
END_ROUNDS = 3           # rounds of ending LEDBlinky.exe, for copies HyperSpin starts meanwhile
LOG_NAME = "toolkit.log"
LOG_LIMIT = 256 * 1024


class Action(NamedTuple):
    verb: str                     # "Shutting down": the countdown's first word(s)
    finish: Callable[..., int]    # (ctx) -> exit code, once HyperSpin is closed


class _Context(NamedTuple):
    mode: str
    config: object
    ops: "WindowsOps"
    log: Callable[[str], None]
    screen: object
    hyperspin: Optional[str]      # the HyperSpin.exe that was running, if any


def log_to_file(line: str) -> None:
    """Append *line* to ``~/.spindoctor/toolkit.log``, keeping one older file."""
    path = Path(config_mod.CONFIG_DIR) / LOG_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > LOG_LIMIT:
            os.replace(str(path), str(path.with_name(LOG_NAME + ".1")))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {line}\n")
    except OSError:
        pass  # a log that can't be written must not stop the helper


def _system32(name: str) -> str:
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", name)


def _windows_power(flag: str) -> Callable[[_Context], int]:
    """Finish with ``shutdown.exe <flag> /f /t 0``; start HyperSpin again if refused."""
    def finish(ctx: _Context) -> int:
        args = [_system32("shutdown.exe"), flag, "/f", "/t", "0"]
        ctx.log(f"{ctx.mode}: running shutdown.exe {flag} /f /t 0")
        code = ctx.screen.run(lambda: ctx.ops.run(args))
        if code == 0:
            ctx.log(f"{ctx.mode}: Windows accepted it")
            ctx.screen.hold(HOLD_AFTER)
            return 0
        ctx.log(f"{ctx.mode}: shutdown.exe failed (exit code {code}), starting HyperSpin again")
        ctx.screen.close()
        restart_hyperspin(ctx)
        return 1
    return finish


def _to_desktop(ctx: _Context) -> int:
    """Finish on the Windows desktop, with the taskbar back.

    HyperSpin hides the taskbar and shows it again only on its own exit, not
    after an outside ``WM_CLOSE``; a fresh Explorer draws it again.  Only the
    countdown should take time, so the screen goes first, and LEDBlinky's quit
    animation is waited for afterward, with no window.
    """
    ctx.screen.close()
    ctx.log(f"{ctx.mode}: restarting Explorer")
    old = set(ctx.ops.pids("explorer.exe"))
    ctx.ops.run([_system32("taskkill.exe"), "/F", "/IM", "explorer.exe"])
    end = time.monotonic() + EXPLORER_WAIT
    while not [pid for pid in ctx.ops.pids("explorer.exe") if pid not in old]:
        if time.monotonic() >= end:
            explorer = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "explorer.exe")
            try:
                ctx.ops.start(explorer)
                ctx.log(f"  started {explorer}")
            except OSError as exc:
                ctx.log(f"  could not start {explorer}: {exc}")
                return 1
            break
        time.sleep(0.1)
    else:
        ctx.log("  Windows started Explorer again by itself")
    ctx.log(f"{ctx.mode}: on the desktop")
    settle(ctx)
    return 0


#: The helpers that leave HyperSpin, by ``spindoctor toolkit`` command.
ACTIONS: dict = {
    "shutdown": Action("Shutting down", _windows_power("/s")),
    "restart": Action("Restarting", _windows_power("/r")),
    "exit-to-windows": Action("Exiting to Windows", _to_desktop),
}


def run(mode: str, config, *, seconds: int = 5, screen=None, ops=None,
        log: Optional[Callable[[str], None]] = None) -> int:
    """Count down, close HyperSpin, then do *mode*'s action.

    Returns 0 when it went ahead or was canceled, 1 when Windows refused.
    *screen*, *ops* and *log* default to the real window, Windows and the log
    file.
    """
    action = ACTIONS[mode]
    log = log or log_to_file
    ops = ops or WindowsOps()
    if screen is None:
        from .toolkit_screen import Screen

        screen = Screen("SpinDoctor")
    log(f"{mode}: countdown started ({seconds} s)")
    try:
        if not screen.count(action.verb, seconds):
            log(f"{mode}: canceled with Esc")
            screen.close()
            ops.activate(HYPERSPIN)
            return 0
        screen.show(f"{action.verb}…")
        log(f"{mode}: closing HyperSpin")
        hyperspin = screen.run(lambda: close_hyperspin(ops, log))
        quit_ledblinky(ops, config, hyperspin, log)
        return action.finish(_Context(mode, config, ops, log, screen, hyperspin))
    finally:
        screen.close()


def close_hyperspin(ops, log: Callable[[str], None]) -> Optional[str]:
    """Close HyperSpin the way its own exit does; the EXE it ran from, or None."""
    pids = ops.pids(HYPERSPIN)
    if not pids:
        log("  HyperSpin was not running")
        return None
    exe = ops.image_path(pids[0])
    # HyperSpin still waiting for RocketLauncher's "game" ignores WM_CLOSE.
    launcher = ops.pids(ROCKETLAUNCHER)
    if launcher:
        for pid in launcher:
            ops.terminate(pid)
        ops.wait_exit(launcher, FORCE_WAIT)
        log("  RocketLauncher was still running, closed it")
    ops.post_close(pids)
    if ops.wait_exit(pids, CLOSE_WAIT):
        log("  HyperSpin closed")
    else:
        log(f"  HyperSpin did not close within {CLOSE_WAIT:g} s, forcing it")
        for pid in pids:
            ops.terminate(pid)
        ops.wait_exit(pids, FORCE_WAIT)
    return exe


def _hyperspin_sent_quit(hyperspin: Optional[str], config) -> bool:
    """True when the last LEDBlinky command in HyperSpin's ``log.txt`` is its
    quit (``2``): HyperSpin closed by itself and already told LEDBlinky."""
    folder = os.path.dirname(hyperspin) if hyperspin else getattr(config, "hyperspin_dir", "")
    if not folder:
        return False
    from ._text import read_windows_text

    try:
        text = read_windows_text(Path(folder) / "log.txt")
    except OSError:
        return False
    # Lines read  Command Line is: "D:\...\LEDBlinky.exe" 2  (a quoted EXE, then the command).
    sent = re.findall(r'LEDBlinky\.exe"[ \t]+(\S+)', text, flags=re.IGNORECASE)
    return bool(sent) and sent[-1].strip('"') == "2"


def quit_ledblinky(ops, config, hyperspin: Optional[str], log: Callable[[str], None]) -> None:
    """Tell a running LEDBlinky to quit (``LEDBlinky.exe 2``), without waiting.

    HyperSpin sends this only on its own exit, so after an outside close the
    panel would stay on the last game's layout.  A second quit can restart the
    quit animation, so none is sent when HyperSpin's log shows it sent one.
    """
    pids = ops.pids(LEDBLINKY)
    if not pids:
        log("  LEDBlinky was not running")
        return
    if _hyperspin_sent_quit(hyperspin, config):
        log("  HyperSpin already sent LEDBlinky its quit")
        return
    exe = ops.image_path(pids[0])
    if not exe and getattr(config, "ledblinky_dir", ""):
        exe = str(Path(config.ledblinky_dir) / LEDBLINKY)
    if not exe:
        log("  LEDBlinky is running, but its EXE wasn't found: not told to quit")
        return
    try:
        ops.start(exe, ["2"])
        log("  sent LEDBlinky its quit (LEDBlinky.exe 2)")
    except OSError as exc:
        log(f"  could not run {exe} 2: {exc}")


def settle(ctx: _Context) -> None:
    """Wait for HyperSpin's startup script and LEDBlinky to finish quitting.

    Exit To Windows runs this once the desktop is back, with no window.
    LEDBlinky still running after :data:`LEDBLINKY_WAIT` (its quit animation)
    is ended.  Then every PAC-LED64 light is turned off.
    """
    script = ctx.ops.pids(STARTUP_SCRIPT)
    if script and not ctx.ops.wait_exit(script, HELPER_WAIT):
        ctx.log(f"  {STARTUP_SCRIPT} still running after {HELPER_WAIT:g} s")
    ledblinky = ctx.ops.pids(LEDBLINKY)
    if ledblinky:
        started = time.monotonic()
        if ctx.ops.wait_exit(ledblinky, LEDBLINKY_WAIT):
            ctx.log(f"  LEDBlinky quit (waited {time.monotonic() - started:.1f} s)")
        else:
            for pid in ledblinky:
                ctx.ops.terminate(pid)
            ctx.ops.wait_exit(ledblinky, FORCE_WAIT)
            ctx.log(f"  LEDBlinky still running after {LEDBLINKY_WAIT:g} s, ended it")
    lights_off(ctx)


def lights_off(ctx: _Context) -> None:
    """Every PAC-LED64 light to 0, through the ``PacDrive32.dll`` in ``ledblinky_dir``.

    LEDBlinky's quit can leave a board lit (on a real cabinet, the second board
    stayed purple).  Skipped while LEDBlinky runs, so the two never fight, and
    when there's no DLL to use.
    """
    if ctx.ops.pids(LEDBLINKY):
        ctx.log("  LEDBlinky is running: lights left to it")
        return
    from . import button_lights

    dll = button_lights.find_dll(ctx.config)
    if dll is None:
        if getattr(ctx.config, "ledblinky_dir", ""):
            ctx.log(f"  no {button_lights.DLL_NAME} in ledblinky_dir: lights left as they are")
        return
    result = button_lights.lights_off(dll)
    if result.error:
        ctx.log(f"  lights off failed: {result.error}")
    elif result.boards:
        ctx.log("  lights off: " + ", ".join(f"board {b.number} off: {b.all_ok}" for b in result.boards)
                + f" ({result.devices} Ultimarc device(s))")


def restart_ledblinky(config, *, ops=None, log: Optional[Callable[[str], None]] = None) -> bool:
    """End LEDBlinky, reset the PAC-LED64 flash speeds, and start it again.

    LEDBlinky looks for its PAC-LED64 boards once, when it starts.  After a USB
    drop-out it goes on with what it found then, and a board that came back
    can stay on its last colors while the rest of the panel animates, until
    LEDBlinky is started again.  This is ``toolkit restart-button-lights``:

    1. Every LEDBlinky.exe is ended at once, a copy HyperSpin started to pass
       an event on included.  Its quit (``LEDBlinky.exe 2``) isn't sent:
       LEDBlinky would first play its quit animation, a random one of 20-30 s
       or more on a real cabinet, and the new LEDBlinky sets the boards up from
       the start anyway.
    2. The flash speeds are reset (:func:`button_lights.reset`) while nothing
       drives the boards, when ``PacDrive32.dll`` is in ``ledblinky_dir``.
    3. A LEDBlinky.exe HyperSpin started meanwhile is ended too, so a new
       LEDBlinky never starts beside one.  Then ``LEDBlinky.exe 1``, the way
       HyperSpin starts it; it lights the panel again from HyperSpin's next
       event.  If it takes the front, HyperSpin is brought back, and it must
       still be running :data:`START_CHECK` later.

    Returns True when a new LEDBlinky is running.  *ops* and *log* default to
    Windows and the log file.
    """
    log = log or log_to_file
    ops = ops or WindowsOps()
    old = ops.pids(LEDBLINKY)
    exe = ops.image_path(old[0]) if old else None
    if not exe and getattr(config, "ledblinky_dir", ""):
        candidate = Path(config.ledblinky_dir) / LEDBLINKY
        exe = str(candidate) if candidate.is_file() else None
    if not exe:
        log("restart-button-lights: LEDBlinky.exe not found (not running, and none in ledblinky_dir)")
        return False
    log(f"restart-button-lights: {exe}")
    if not old:
        log("  LEDBlinky was not running")
    elif not _end_ledblinky(ops, log, "LEDBlinky"):
        return False
    _reset_flash(config, log)
    if not _end_ledblinky(ops, log, "LEDBlinky that HyperSpin started meanwhile"):
        return False
    try:
        ops.start(exe, ["1"])
    except OSError as exc:
        log(f"  could not run {exe} 1: {exc}")
        return False
    log("  started LEDBlinky (LEDBlinky.exe 1)")
    end, gave_back = time.monotonic() + START_CHECK, False
    while True:
        # LEDBlinky in front would take the panel's keys from HyperSpin.
        if not gave_back and ops.foreground_pid() in ops.pids(LEDBLINKY):
            gave_back = True
            log("  LEDBlinky took the front, HyperSpin brought back: "
                + ("done" if ops.activate(HYPERSPIN) else "HyperSpin not found"))
        if time.monotonic() >= end:
            break
        time.sleep(0.25)
    if not ops.pids(LEDBLINKY):
        log(f"  LEDBlinky was gone {START_CHECK:g} s after it started")
        return False
    log("  LEDBlinky is running again")
    return True


def console_is_ours(attached, exe_name: str) -> bool:
    """True when every process on the console runs *exe_name*: Windows opened
    it for this command (a onefile EXE is two such processes), not for a shell."""
    want = exe_name.lower()
    return bool(attached) and all(name.lower() == want for name in attached)


def hide_own_console() -> bool:
    """Hide the console window Windows opened for this command alone; True if it did.

    A helper ``.bat`` written by the console EXE (``spindoctor-cli.exe``) with
    no ``spindoctor.exe`` beside it starts the command with ``start``, which
    opens a console in front of HyperSpin, and it would hold the panel's keys
    while LEDBlinky restarts.
    The log has everything printed there.  A console shared with anything
    else, such as the shell the command was typed in, is left alone.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes as w

    from . import _win32

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetConsoleWindow.argtypes = []
    k.GetConsoleWindow.restype = w.HWND
    k.GetConsoleProcessList.argtypes = [ctypes.POINTER(w.DWORD), w.DWORD]
    k.GetConsoleProcessList.restype = w.DWORD
    hwnd = k.GetConsoleWindow()
    if not hwnd:
        return False  # the GUI EXE, or no console at all
    ids = (w.DWORD * 16)()
    count = k.GetConsoleProcessList(ids, 16)
    if not 0 < count <= 16:
        return False
    names = {p.pid: p.name for p in _win32.list_processes()}
    if not console_is_ours([names.get(ids[i], "") for i in range(count)], os.path.basename(sys.executable)):
        return False
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
    u.ShowWindow(hwnd, 0)  # SW_HIDE
    return True


def _end(ops, pids) -> bool:
    """End *pids*; True once they are gone."""
    for pid in pids:
        ops.terminate(pid)
    return ops.wait_exit(pids, FORCE_WAIT)


def _end_ledblinky(ops, log: Callable[[str], None], what: str) -> bool:
    """End every LEDBlinky.exe, and any HyperSpin starts while they go (up to
    :data:`END_ROUNDS` rounds); True once none is running."""
    started = time.monotonic()
    ended = 0
    for _round in range(END_ROUNDS):
        pids = ops.pids(LEDBLINKY)
        if not pids:
            break
        if not _end(ops, pids):
            log(f"  {what} could not be ended ({len(pids)} LEDBlinky.exe): not started again")
            return False
        ended += len(pids)
    else:
        if ops.pids(LEDBLINKY):
            log(f"  LEDBlinky.exe kept starting again after {END_ROUNDS} rounds of ending it: not started again")
            return False
    if ended:
        log(f"  ended {what} ({ended} LEDBlinky.exe, {time.monotonic() - started:.1f} s)")
    return True


def _reset_flash(config, log: Callable[[str], None]) -> None:
    """Zero the PAC-LED64 flash speeds, as ``toolkit reset-button-lights`` does."""
    from . import button_lights

    dll = button_lights.find_dll(config)
    if dll is None:
        log(f"  no {button_lights.DLL_NAME} in ledblinky_dir: flash speeds not reset")
        return
    for line in button_lights.reset(dll).lines():
        log("  " + line.strip())


def restart_hyperspin(ctx: _Context) -> None:
    """Start the HyperSpin that was closed (or the configured one) again."""
    exe = ctx.hyperspin
    if not exe and getattr(ctx.config, "hyperspin_dir", ""):
        candidate = Path(ctx.config.hyperspin_dir) / HYPERSPIN
        exe = str(candidate) if candidate.is_file() else None
    if not exe:
        ctx.log("  no HyperSpin.exe to start")
        return
    try:
        ctx.ops.start(exe)
        ctx.log(f"  started {exe}")
    except OSError as exc:
        ctx.log(f"  could not start {exe}: {exc}")


# ─── Windows ──────────────────────────────────────────────────────────────────

class WindowsOps:
    """The process and window calls :func:`run` needs, through ``ctypes``."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes as w

        self._c, self._w = ctypes, w
        k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        u = self._u = ctypes.WinDLL("user32", use_last_error=True)
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.CloseHandle.argtypes = [w.HANDLE]
        k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        k.WaitForSingleObject.restype = w.DWORD
        self._enum_proc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        u.EnumWindows.argtypes = [self._enum_proc, w.LPARAM]
        u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u.GetWindowThreadProcessId.restype = w.DWORD
        u.IsWindowVisible.argtypes = [w.HWND]
        u.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
        u.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = w.HWND

    def pids(self, name: str, running: Optional[list] = None) -> "list[int]":
        """Process IDs whose EXE file name is *name*, ignoring case. *running*
        is a list from ``_win32.list_processes``, from a caller that has one."""
        from . import _win32

        me, want = os.getpid(), name.lower()
        return [p.pid for p in (_win32.list_processes() if running is None else running)
                if p.name.lower() == want and p.pid != me]

    def image_path(self, pid: int) -> Optional[str]:
        from . import _win32

        return _win32.process_image_path(pid) or None

    def _top_windows(self, pids) -> list:
        """Visible top-level windows of *pids*, in z-order, owned ones too."""
        wanted, found = set(pids), []

        def each(hwnd, _lparam):
            owner = self._w.DWORD()
            self._u.GetWindowThreadProcessId(hwnd, self._c.byref(owner))
            if owner.value in wanted and self._u.IsWindowVisible(hwnd):
                found.append(hwnd)
            return True

        self._u.EnumWindows(self._enum_proc(each), 0)
        return found

    def _area(self, hwnd) -> int:
        r = self._w.RECT()
        self._u.GetWindowRect(hwnd, self._c.byref(r))
        return (r.right - r.left) * (r.bottom - r.top)

    def _main_window(self, pids):
        """The biggest visible window of *pids*, or None.

        Not the one without an owner: HyperSpin is a VB6 program, and VB6 gives
        it a visible 0x0 window (``ThunderRT6Main``) that owns the one on
        screen (``ThunderRT6FormDC``).  With the 0x0 one in front, HyperSpin
        counts as the front window but its Flash player gets no keys.
        """
        return max(self._top_windows(pids), key=self._area, default=None)

    def post_close(self, pids) -> int:
        """Ask every visible window of *pids* to close (``WM_CLOSE``); how many."""
        windows = self._top_windows(pids)
        for hwnd in windows:
            self._u.PostMessageW(hwnd, 0x0010, 0, 0)
        return len(windows)

    def wait_exit(self, pids, timeout: float) -> bool:
        """Wait up to *timeout* seconds for all *pids* to end; True if they did."""
        end = time.monotonic() + timeout
        for pid in pids:
            handle = self._k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                continue  # already gone
            try:
                left = max(0, int((end - time.monotonic()) * 1000))
                if self._k.WaitForSingleObject(handle, left) != 0:  # WAIT_OBJECT_0
                    return False
            finally:
                self._k.CloseHandle(handle)
        return True

    def terminate(self, pid: int) -> None:
        from ._runtime import _terminate_pid

        _terminate_pid(pid)

    def run(self, args) -> int:
        """Run *args* without a window; its exit code (-1 if it can't start)."""
        try:
            return subprocess.run(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=0x08000000,  # CREATE_NO_WINDOW
            ).returncode
        except OSError:
            return -1

    def start(self, exe: str, args=()) -> None:
        """Start *exe* with *args* from its own folder, detached from this process."""
        from ._runtime import outside_env

        subprocess.Popen(
            [exe, *args], cwd=os.path.dirname(exe) or None, close_fds=True, env=outside_env(),
            creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        )

    def foreground_pid(self) -> int:
        """The process whose window is in front; 0 when there is none."""
        hwnd = self._u.GetForegroundWindow()
        if not hwnd:
            return 0
        owner = self._w.DWORD()
        self._u.GetWindowThreadProcessId(hwnd, self._c.byref(owner))
        return owner.value

    def activate(self, name: str) -> bool:
        """Bring *name*'s main window to the front, if it is running."""
        hwnd = self._main_window(self.pids(name))
        if not hwnd:
            return False
        from .toolkit_screen import bring_to_front

        return bring_to_front(hwnd)
