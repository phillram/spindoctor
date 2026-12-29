"""Run CLI commands the way the GUI does, each in its own sandboxed cabinet copy.

Every command runs as a real subprocess (``python -m spindoctor.cli ...``, as
``resolve_cli_command`` starts it in a source checkout) against a fresh copy
of the template cabinet and its own HOME. A ``sitecustomize`` loaded into the
child blocks the network, ``os.startfile`` and every program except Python,
ffmpeg and ffprobe, so a command can't reach the internet, create scheduled
tasks, launch games or shut the machine down.
"""
from __future__ import annotations

import json
import re
import os
import shutil
import itertools
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]

_GUARD = r'''
import os, socket, subprocess, sys
_LOOP = {"localhost", "127.0.0.1", "::1", None}
_real_gai = socket.getaddrinfo
def _gai(host, *a, **k):
    if host in _LOOP:
        return _real_gai(host, *a, **k)
    raise socket.gaierror("[harness] network blocked: %r" % (host,))
socket.getaddrinfo = _gai
_ALLOWED = ("python", "pythonw", "py", "ffmpeg", "ffprobe", "spindoctor")
_real_init = subprocess.Popen.__init__
def _init(self, args, *a, **k):
    first = args if isinstance(args, (str, bytes)) else (args[0] if args else "")
    if isinstance(first, bytes):
        first = first.decode(errors="replace")
    name = os.path.splitext(os.path.basename(str(first).strip('"').split(" ")[0] if k.get("shell") else str(first)))[0].lower()
    if not name.startswith(_ALLOWED):
        raise PermissionError("[harness] program blocked: %s" % (args if isinstance(args, str) else " ".join(map(str, args)),))
    return _real_init(self, args, *a, **k)
subprocess.Popen.__init__ = _init
def _startfile(path, *a, **k):
    raise PermissionError("[harness] os.startfile blocked: %s" % (path,))
os.startfile = _startfile
'''

# A folder of built EXEs (spindoctor-cli.exe ...). When set, commands run through
# them, as on the cabinet, instead of ``python -m``; build them with
# SPINDOCTOR_BUILD_RUNTIME_HOOK=tests/harness/frozen_guard_hook.py so the guard loads.
EXE_ENV = "SPINDOCTOR_EXE_DIR"
_EXE_NAMES = {"spindoctor": "spindoctor-cli.exe", "spindoctor-fav": "spindoctor-fav.exe",
              "spindoctor-recent": "spindoctor-recent.exe", "spindoctor-stats": "spindoctor-stats.exe"}


def frozen_exe(binary: str) -> Optional[Path]:
    """The built EXE for *binary* when ``SPINDOCTOR_EXE_DIR`` holds one."""
    folder = os.environ.get(EXE_ENV, "").strip()
    exe = Path(folder) / _EXE_NAMES.get(binary, binary + ".exe") if folder else None
    return exe if exe is not None and exe.is_file() else None


TOOL_MODULES = None


def _tool_modules():
    global TOOL_MODULES
    if TOOL_MODULES is None:
        from spindoctor._runtime import TOOL_MODULES as mods
        TOOL_MODULES = dict(mods)
    return TOOL_MODULES


def discard(path) -> None:
    """Delete a work folder. Not on GitHub: the runner is thrown away after
    the job, and deleting a few hundred thousand files took minutes."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return
    shutil.rmtree(path, ignore_errors=True)


@dataclass
class Run:
    binary: str
    args: List[str]
    exit_code: Optional[int]
    output: str
    workdir: Path
    seconds: float = 0.0  # how long it took, putting the cabinet back included (not making a copy)

    @property
    def line(self) -> str:
        return " ".join(_quote(a) for a in [self.binary] + self.args)

    @property
    def crashed(self) -> bool:
        return "Traceback (most recent call last)" in self.output or self.exit_code is None


def _quote(arg: str) -> str:
    return '"{}"'.format(arg) if (not arg or any(c.isspace() for c in arg)) else arg


def _relocate(arg: str, old: Path, new: Path) -> str:
    """Point *arg* at the private copy, however its slashes are written:
    a path left on the template would let one command change the cabinet
    every later command copies."""
    for a, b in ((str(old), str(new)), (old.as_posix(), new.as_posix())):
        arg = arg.replace(a, b)
    return arg


CHAIN = "<chain>"
# Per-user and per-machine folders SpinDoctor reads (tool scans, emulator
# settings), each pointed into the copy's HOME so results don't depend on what
# the machine running the tests has installed.
_USER_FOLDERS = {"APPDATA": "AppData/Roaming", "LOCALAPPDATA": "AppData/Local",
                 "TEMP": "AppData/Local/Temp", "TMP": "AppData/Local/Temp",
                 "PROGRAMFILES": "Program Files", "PROGRAMFILES(X86)": "Program Files (x86)",
                 "PROGRAMW6432": "Program Files", "PROGRAMDATA": "ProgramData"}
_NEWEST = re.compile(r"<NEWEST:(root|home):([^>]+)>")


def chain(*steps: Sequence[str]) -> Tuple[str, List[str]]:
    """A command list item that runs *steps* (each ``[binary, *args]``) in one copy."""
    return CHAIN, [json.dumps(list(step)) for step in steps]


def _resolve_newest(arg: str, root: Path, home: Path) -> str:
    def newest(m):
        base = root if m.group(1) == "root" else home
        found = sorted(base.glob(m.group(2)), key=lambda p: p.stat().st_mtime)
        return str(found[-1]) if found else m.group(0)
    return _NEWEST.sub(newest, arg)


class Sandbox:
    """A template cabinet + HOME that each command gets a private copy of."""

    def __init__(self, template_root: Path, template_home: Path, base_dir: Optional[Path] = None):
        self.template_root = template_root
        self.template_home = template_home
        self.base = Path(tempfile.mkdtemp(prefix="sd-sandbox-", dir=base_dir))
        for rel in _USER_FOLDERS.values():  # in the template, so no copy "adds" them
            (template_home / rel).mkdir(parents=True, exist_ok=True)
        self.guard_dir = self.base / "_guard"
        self.guard_dir.mkdir()
        (self.guard_dir / "sitecustomize.py").write_text(_GUARD, encoding="utf-8")
        # Commands start from several threads: each needs its own number.
        self._numbers = itertools.count(1)

    def _relocate_args(self, args: Sequence[str], root: Path) -> List[str]:
        """Point arguments at this command's copy of the cabinet."""
        return [_relocate(str(a), self.template_root, root) for a in args]

    def cleanup(self):
        discard(self.base)

    def _fresh(self) -> Tuple[Path, Path]:
        work = self.base / "run{:04d}".format(next(self._numbers))
        root = work / self.template_root.name
        home = work / "home"
        shutil.copytree(self.template_root, root)
        shutil.copytree(self.template_home, home, ignore=shutil.ignore_patterns(self.template_root.name))
        old, new = str(self.template_root), str(root)
        for cfg in home.rglob("*.json"):
            text = cfg.read_text(encoding="utf-8")
            cfg.write_text(text.replace(json.dumps(old)[1:-1], json.dumps(new)[1:-1]), encoding="utf-8")
        # The synthetic RocketLauncher/PCLauncher INIs also contain absolute
        # paths. Leaving those on the template lets one run escape its copy.
        for pattern in ("*.ini", "*.xml", "*.json"):
            for path in root.rglob(pattern):
                text = path.read_text(encoding="utf-8")
                relocated = _relocate(text, self.template_root, root)
                relocated = relocated.replace(json.dumps(old)[1:-1], json.dumps(new)[1:-1])
                if relocated != text:
                    path.write_text(relocated, encoding="utf-8")
        return work, home

    def run(self, binary: str, args: Sequence[str], timeout: int = 180) -> Run:
        work, home = self._fresh()
        if binary == CHAIN:
            return self._run_chain(args, work, home, timeout)
        return self._exec(binary, args, work, home, timeout)

    def _run_chain(self, steps: Sequence[str], work: Path, home: Path, timeout: int) -> Run:
        """Setup steps, then the command, all in one cabinet copy.

        Each step is ``json.dumps([binary, *args])``; ``<NEWEST:root:GLOB>`` or
        ``<NEWEST:home:GLOB>`` in a step becomes the newest match there, made by
        an earlier step (a backup folder, an undo manifest).  A failed setup
        step ends the chain and is what gets reported.
        """
        root = work / self.template_root.name
        log = []
        run = None
        for n, raw in enumerate(steps):
            binary, *template = json.loads(raw)
            args = [_resolve_newest(a, root, home) for a in template]
            run = self._exec(binary, args, work, home, timeout)
            last = n == len(steps) - 1
            if last:  # report the <NEWEST:...> form: a resolved name holds a timestamp
                run.args = template
            if not last:
                log.append("[harness] setup: {} (exit {})\n".format(run.line, run.exit_code))
                if run.exit_code != 0 or run.crashed:
                    run.output = "".join(log) + run.output + "\n[harness] setup step failed"
                    return run
        run.output = "".join(log) + run.output
        return run

    def _exec(self, binary: str, args: Sequence[str], work: Path, home: Path, timeout: int) -> Run:
        root = work / self.template_root.name
        args = self._relocate_args(args, root)
        env = dict(os.environ)
        # Every per-user folder points into the copy's HOME, so a command can
        # neither read nor write the developer's own AppData (an emulator's
        # settings there changed what boot-intros reported).
        for name, rel in _USER_FOLDERS.items():
            (home / rel).mkdir(parents=True, exist_ok=True)
            env[name] = str(home / rel)
        env.update({
            "HOME": str(home), "USERPROFILE": str(home),
            "HOMEDRIVE": home.drive, "HOMEPATH": str(home)[len(home.drive):] or os.sep,
            "PYTHONPATH": os.pathsep.join([str(self.guard_dir), str(REPO)]),
            "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", "COLUMNS": "200",
            "SPINDOCTOR_HARNESS": "1",
            # Only Python and the OS on PATH, so a developer's ffmpeg or a
            # release folder can't change what a command does.
            "PATH": os.pathsep.join([str(Path(sys.executable).parent)] + (
                [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")] if os.name == "nt" else ["/usr/bin", "/bin"])),
        })
        env.pop("FORCE_COLOR", None)
        exe = frozen_exe(binary)
        if exe is not None:
            # The cabinet has no Python: nothing but Windows on PATH, and the
            # guard comes in through the test build's runtime hook.
            env["PATH"] = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
            env["SPINDOCTOR_HARNESS_GUARD"] = str(self.guard_dir / "sitecustomize.py")
            env.pop("PYTHONPATH", None)
            argv = [str(exe)] + args
        else:
            argv = [sys.executable, "-m", _tool_modules()[binary]] + args
        try:
            proc = subprocess.run(argv, cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
            return Run(binary, args, proc.returncode, proc.stdout.decode("utf-8", "replace"), work)
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"").decode("utf-8", "replace")
            return Run(binary, args, None, out + "\n[harness] timed out after {}s".format(timeout), work)

    def run_many(self, commands: Iterable[Tuple[str, Sequence[str]]], workers: int = 8) -> List[Run]:
        """Run *commands*; with ``SPINDOCTOR_HARNESS_PROGRESS=1``, say on stderr
        how many are done and when the rest should be (command names only)."""
        import os
        import threading
        import time

        commands = list(commands)
        progress = os.environ.get("SPINDOCTOR_HARNESS_PROGRESS") == "1"
        part = os.environ.get("SPINDOCTOR_CABINET_SHARD", "")
        state = {"done": 0, "t0": time.monotonic(), "said": 0.0}
        lock = threading.Lock()

        def one(c):
            started = time.monotonic()
            run = self.run(c[0], c[1])
            if not run.seconds:
                run.seconds = time.monotonic() - started
            if progress:
                with lock:
                    state["done"] += 1
                    now = time.monotonic()
                    if now - state["said"] >= 60 or state["done"] == len(commands):
                        state["said"] = now
                        spent = now - state["t0"]
                        left = spent / state["done"] * (len(commands) - state["done"])
                        sys.stderr.write("[harness{}] {}/{} commands, {:.0f} min in, about {:.0f} min left\n".format(
                            " part " + part if part else "", state["done"], len(commands), spent / 60, left / 60))
                        sys.stderr.flush()
            return run

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, commands))
