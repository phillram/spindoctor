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
_ALLOWED = ("python", "pythonw", "py", "ffmpeg", "ffprobe")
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

TOOL_MODULES = None


def _tool_modules():
    global TOOL_MODULES
    if TOOL_MODULES is None:
        from spindoctor._runtime import TOOL_MODULES as mods
        TOOL_MODULES = dict(mods)
    return TOOL_MODULES


@dataclass
class Run:
    binary: str
    args: List[str]
    exit_code: Optional[int]
    output: str
    workdir: Path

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


class Sandbox:
    """A template cabinet + HOME that each command gets a private copy of."""

    def __init__(self, template_root: Path, template_home: Path):
        self.template_root = template_root
        self.template_home = template_home
        self.base = Path(tempfile.mkdtemp(prefix="sd-sandbox-"))
        self.guard_dir = self.base / "_guard"
        self.guard_dir.mkdir()
        (self.guard_dir / "sitecustomize.py").write_text(_GUARD, encoding="utf-8")
        # Commands start from several threads: each needs its own number.
        self._numbers = itertools.count(1)

    def cleanup(self):
        shutil.rmtree(self.base, ignore_errors=True)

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
        root = work / self.template_root.name
        args = [_relocate(str(a), self.template_root, root) for a in args]
        env = dict(os.environ)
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
        argv = [sys.executable, "-m", _tool_modules()[binary]] + args
        try:
            proc = subprocess.run(argv, cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
            return Run(binary, args, proc.returncode, proc.stdout.decode("utf-8", "replace"), work)
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"").decode("utf-8", "replace")
            return Run(binary, args, None, out + "\n[harness] timed out after {}s".format(timeout), work)

    def run_many(self, commands: Iterable[Tuple[str, Sequence[str]]], workers: int = 8) -> List[Run]:
        commands = list(commands)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(lambda c: self.run(c[0], c[1]), commands))
