"""Embedded worker dispatch used by the standalone frozen executables."""
from __future__ import annotations

import subprocess
import sys

import pytest

from spindoctor import _runtime, cli as cli_mod, favorites, gui


def test_frozen_tool_command_uses_running_executable(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\spindoctor-gui.exe")
    assert _runtime.frozen_tool_command("spindoctor-fav") == [
        r"C:\Apps\spindoctor-gui.exe", "--run-tool", "spindoctor-fav",
    ]
    assert _runtime.tool_command_text("spindoctor-stats") == (
        r'"C:\Apps\spindoctor-gui.exe" --run-tool spindoctor-stats'
    )


def test_source_tool_command_text_is_bare_name(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert _runtime.tool_command_text("spindoctor-recent") == "spindoctor-recent"


def _frozen_at(monkeypatch, folder, exe, *, beside=()):
    folder.mkdir(exist_ok=True)
    for name in (exe,) + tuple(beside):
        (folder / name).write_bytes(b"MZ")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(folder / exe))


def test_windowless_exe_is_the_one_beside_the_console_exe(monkeypatch, tmp_path):
    folder = tmp_path / "SpinDoctor"
    _frozen_at(monkeypatch, folder, "spindoctor-cli.exe", beside=["spindoctor.exe"])
    assert _runtime.windowless_exe() == str(folder / "spindoctor.exe")
    # tool_command_text itself still names the EXE that is running.
    assert _runtime.tool_command_text("spindoctor") == f'"{folder / "spindoctor-cli.exe"}" --run-tool spindoctor'


def test_windowless_exe_is_the_running_one_otherwise(monkeypatch, tmp_path):
    _frozen_at(monkeypatch, tmp_path / "Only CLI", "spindoctor-cli.exe")
    assert _runtime.windowless_exe() == sys.executable
    _frozen_at(monkeypatch, tmp_path / "SpinDoctor", "spindoctor.exe", beside=["spindoctor-cli.exe"])
    assert _runtime.windowless_exe() == sys.executable


def test_wheel_helpers_from_the_console_exe_start_the_windowless_one(monkeypatch, tmp_path):
    from spindoctor import toolkit_helpers as th

    folder = tmp_path / "SpinDoctor"
    _frozen_at(monkeypatch, folder, "spindoctor-cli.exe", beside=["spindoctor.exe"])
    started = [h for h in th.WHEEL_HELPERS if 'start "" %' in h.body() and "/B" not in h.body()]
    assert {"restart-button-lights", "shut-down-cabinet"} <= {h.key for h in started}
    for helper in started:
        assert f'set SPINDOCTOR_EXE="{folder / "spindoctor.exe"}"\r\n' in helper.body(), helper.name
        assert 'start "" %SPINDOCTOR_EXE% --run-tool spindoctor toolkit ' in helper.body(), helper.name
    # The Refresh helpers run in the .bat's own console (start /B /WAIT), and the
    # startup helpers in the Startup Script's hidden one: those keep the EXE that ran.
    cli_exe = f'set SPINDOCTOR_EXE="{folder / "spindoctor-cli.exe"}"\r\n'
    for helper in th.HELPERS:
        if helper not in started:
            assert cli_exe in helper.body(), helper.name


@pytest.mark.parametrize("func", [_runtime.frozen_tool_command, _runtime.tool_command_text])
def test_unknown_tool_rejected(func):
    with pytest.raises(ValueError):
        func("calc.exe")


def test_ensure_worker_stdio_falls_back_to_devnull(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")

    def _fail(*_a):
        raise OSError("no handle")

    monkeypatch.setattr(_runtime, "_windows_stream", _fail)
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    _runtime.ensure_worker_stdio()
    try:
        assert sys.stdin.read() == ""
        sys.stdout.write("discarded")
    finally:
        sys.stdin.close()
        sys.stdout.close()


def test_run_tool_reports_cli_version(capsys):
    assert _runtime.run_tool("spindoctor", ["--version"]) == 0
    assert "version" in capsys.readouterr().out


def test_run_tool_unknown_name_exit_2(capsys):
    assert _runtime.run_tool("nope", []) == 2
    assert "Unknown SpinDoctor tool" in capsys.readouterr().err


def test_run_tool_reports_exceptions_without_raising(monkeypatch, capsys):
    def _boom(_args):
        raise RuntimeError("worker exploded")

    monkeypatch.setattr(favorites, "main", _boom)
    assert _runtime.run_tool("spindoctor-fav", []) == 1
    assert "worker exploded" in capsys.readouterr().err


def test_run_tool_maps_system_exit(monkeypatch, capsys):
    def _exit(code):
        def _main(_args):
            raise SystemExit(code)
        return _main

    monkeypatch.setattr(favorites, "main", _exit(3))
    assert _runtime.run_tool("spindoctor-fav", []) == 3
    monkeypatch.setattr(favorites, "main", _exit("bad input"))
    assert _runtime.run_tool("spindoctor-fav", []) == 1
    assert "bad input" in capsys.readouterr().err


def test_cli_main_dispatches_worker_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(_runtime, "run_tool", lambda n, a: calls.append((n, list(a))) or 0)
    assert _runtime.cli_main(["--run-tool", "spindoctor-recent", "list"]) == 0
    assert _runtime.cli_main(["doctor"]) == 0
    assert calls == [("spindoctor-recent", ["list"]), ("spindoctor", ["doctor"])]
    assert _runtime.dispatch_worker([]) == 2


def test_gui_main_runs_worker_before_tk_or_singleton(monkeypatch):
    monkeypatch.setattr(gui, "dispatch_worker", lambda args: 7 if args == ["spindoctor", "x"] else 0)
    import builtins

    real_import = builtins.__import__

    def _guard(name, *a, **kw):
        if name in ("tkinter", "spindoctor._singleton") or name.endswith("_singleton"):
            pytest.fail(f"worker mode imported {name}")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _guard)
    assert gui.main(["--run-tool", "spindoctor", "x"]) == 7


def test_install_tools_bats_wait_for_embedded_workers(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\spindoctor-gui.exe")
    bats = cli_mod._make_install_tools_bats()
    body = bats["Refresh All.bat"]
    assert 'set SPINDOCTOR_EXE="C:\\Apps\\spindoctor-gui.exe"\r\n' in body
    assert 'start "" /B /WAIT %SPINDOCTOR_EXE% --run-tool spindoctor-fav rebuild --apply' in body
    assert "--run-tool spindoctor-stats build-wheel --apply" in body
    assert "spindoctor-fav.exe" not in "".join(bats.values())


def test_worker_restores_output_when_python_streams_are_none():
    code = (
        "import sys; sys.stdin = sys.stdout = sys.stderr = None; "
        "from spindoctor._runtime import run_tool; "
        "raise SystemExit(run_tool('spindoctor', ['--version']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0
    if sys.platform == "win32":
        assert "version" in result.stdout


class _FakeProc:
    def __init__(self, args, running=True):
        self.args, self.pid, self._running = args, 4321, running
        self.terminated = self.waited = False

    def poll(self):
        return None if self._running else 0

    def wait(self, timeout=None):
        self.waited = True
        self._running = False
        return 1

    def terminate(self):
        self.terminated = True


def test_stop_worker_ends_one_file_child_before_launcher(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    seen = {}
    monkeypatch.setattr(_runtime, "_child_pids", lambda pid, name: seen.update(pid=pid, name=name) or [99])
    killed = []
    monkeypatch.setattr(_runtime, "_terminate_pid", killed.append)
    proc = _FakeProc(["C:/Apps/spindoctor-gui.exe", "--run-tool", "spindoctor"])
    _runtime.stop_worker(proc)
    assert seen == {"pid": 4321, "name": "spindoctor-gui.exe"}
    assert killed == [99] and proc.waited and not proc.terminated


def test_stop_worker_leaves_a_number_windows_gave_to_another_program(monkeypatch, tmp_path):
    """The worker ends while the stop waits for it, and its number is used again."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_runtime.tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / "spindoctor-stop-99").write_text("", encoding="utf-8")
    found = [[99, 98], [98]]
    monkeypatch.setattr(_runtime, "_child_pids", lambda pid, name: found.pop(0))
    killed = []
    monkeypatch.setattr(_runtime, "_terminate_pid", killed.append)
    proc = _FakeProc(["spindoctor-gui.exe"])
    waits = []

    def wait(timeout=None):
        waits.append(timeout)
        if len(waits) == 1:
            raise subprocess.TimeoutExpired("spindoctor", timeout)

    proc.wait = wait
    _runtime.stop_worker(proc)
    assert killed == [98] and len(waits) == 2 and not proc.terminated


def test_stop_worker_without_child_terminates_directly(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_runtime, "_child_pids", lambda pid, name: [])
    proc = _FakeProc(["spindoctor.exe", "doctor"])
    _runtime.stop_worker(proc)
    assert proc.terminated


def test_stop_worker_ignores_finished_process():
    proc = _FakeProc(["x"], running=False)
    _runtime.stop_worker(proc)
    assert not proc.terminated


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process snapshot")
def test_stop_worker_leaves_no_same_named_child(tmp_path):
    """Real process: a venv python.exe is itself a launcher with a python.exe child."""
    import os
    import time
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    ready = tmp_path / "worker-ready"
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(120)",
         str(ready)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    children = {}
    try:
        deadline = time.monotonic() + 20
        while not ready.exists():
            assert proc.poll() is None, "worker exited before readiness"
            assert time.monotonic() < deadline, "worker never became ready"
            time.sleep(0.01)
        child_pids = _runtime._child_pids(proc.pid, os.path.basename(sys.executable))
        # A non-venv interpreter need not have the Windows redirector child.
        if not child_pids:
            pytest.skip("interpreter has no same-named launcher child")
        for pid in child_pids:
            # Hold handles BEFORE stopping, so reparenting and PID reuse cannot
            # turn a surviving child into a false pass or target someone else.
            handle = kernel.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | TERMINATE
            assert handle, f"cannot open child {pid}: {ctypes.get_last_error()}"
            children[pid] = handle
        _runtime.stop_worker(proc, timeout=20)
        proc.wait(timeout=20)
        deadline = time.monotonic() + 20
        for pid, handle in children.items():
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            assert kernel.WaitForSingleObject(handle, remaining_ms) == 0, (
                f"original child {pid} survived stop_worker"
            )
    finally:
        # Clean up our exact process identities even when readiness/assertions fail.
        # On an early failure stop_worker has not run yet, so collect children
        # while our launcher is still alive, before killing it.
        if proc.poll() is None:
            for pid in _runtime._child_pids(proc.pid, os.path.basename(sys.executable)):
                if pid not in children:
                    handle = kernel.OpenProcess(0x00100001, False, pid)
                    if handle:
                        children[pid] = handle
        for handle in children.values():
            try:
                if kernel.WaitForSingleObject(handle, 0) == 258:  # WAIT_TIMEOUT
                    kernel.TerminateProcess(handle, 1)
                    kernel.WaitForSingleObject(handle, 5000)
            finally:
                kernel.CloseHandle(handle)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=20)
