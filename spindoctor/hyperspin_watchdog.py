"""Restart HyperSpin before its memory runs out: ``spindoctor toolkit hyperspin-watchdog``.

HyperSpin 1.5 is a 32-bit program that draws everything with the Flash player
built into it.  Every wheel, theme and video it loads leaves a little memory
behind, so after hours of idle mode its address space fills up.  A 32-bit
program gets 2 GB of it on 64-bit Windows, or 4 GB when its EXE is marked
large-address-aware (``spindoctor toolkit hyperspin-4gb``).  When Flash can't
get more, it drops the whole screen and shows its out-of-memory icon, a gray
circle with a white "!" on white.  HyperSpin keeps running and Windows still
calls it responding, but nothing on screen reacts again.  Only starting
HyperSpin again gives the memory back; going in and out of wheels or games
doesn't.

This helper runs beside HyperSpin, started with it by HyperSpin's Startup
Script (``install-tools --tool hyperspin-watchdog --apply`` adds it):

* **Looks.**  It measures how much of HyperSpin's address space is in use,
  every ``MaxCheckMinutes`` (30) at first.  From the growth it has seen (the
  first :data:`WARMUP_MINUTES` after HyperSpin starts don't count; until it
  has 20 minutes of growth it assumes :data:`ASSUMED_GROWTH_MB_H`) it works
  out how long until ``RestartAtPercent`` of the limit, and looks again at
  half that time, never sooner than ``MinCheckMinutes``.  So the looks come
  closer together as the line nears.  Between looks it only waits on
  HyperSpin's process, which costs nothing.
* **Restarts.**  Past ``RestartAtPercent`` it restarts HyperSpin at the next
  quiet moment: right after one of HyperSpin's own idle spins lands (the
  ``LEDBlinky.exe 5`` / ``6`` lines in its ``log.txt``, which HyperSpin's
  idle mode makes only while nobody is using the controls).  Past
  ``ForceAtPercent`` it doesn't wait for one.  It never restarts HyperSpin
  while a game runs (RocketLauncher), while ``spindoctor test`` or
  ``generate-media record`` is running (between two games HyperSpin is the
  front window), while HyperSpin isn't the front window (someone is at the
  desktop), or within ``MinUptimeMinutes`` of HyperSpin starting.
* **A screen that has already died** is caught too: HyperSpin in front, no
  game, and nothing written to its ``log.txt`` for ``QuietMinutes`` (and at
  least 5 minutes longer than HyperSpin's idle ``Time``), after it had
  reached a wheel.  Idle mode logs every spin, so a quiet log means nothing
  is moving.  One that never reached a wheel (an intro video it can't play
  keeps it on a black screen until a key is pressed) is only reported:
  starting it again would play the same intro.
* **The restart.**  A black full-screen "Restarting HyperSpin" covers the
  desktop.  HyperSpin is closed the polite way, as ``toolkit
  exit-to-windows`` does (its Startup Script runs its exit programs;
  HyperSpin's own ``Exit_Action``, which can be ``shutdown``, isn't run by
  an outside close), LEDBlinky is told to quit, both are waited for, and the
  same ``HyperSpin.exe`` is started again from its folder.  Its Startup
  Script starts its helpers again, this one too: that copy finds this one
  running and quits, and this one goes on watching the new HyperSpin.
* ``Restart=0`` only watches and logs, e.g. to learn how long HyperSpin
  lasts on a cabinet.

Each look goes to ``~/.spindoctor/toolkit.log``: the memory in use, the
largest free block, the growth per hour, how long until the restart line,
and how many games ran since the last look.  So do each restart and how long
each HyperSpin lasted.  When HyperSpin closes by itself (its exit menu, or a
power helper) the watchdog quits.

The Windows calls sit behind :class:`WindowsWatchdogOps`, so the tests drive
the watchdog with a fake HyperSpin.
"""
from __future__ import annotations

import math
import os
import struct
import time
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Tuple

from .startup_wait import SETTING_TEXT

HYPERSPIN = "HyperSpin.exe"
ROCKETLAUNCHER = "RocketLauncher.exe"
#: Written next to ``HyperSpin Watchdog.bat`` by install-tools, and kept on a re-install.
SETTINGS_FILE = "HyperSpin Watchdog settings.ini"
SECTION = "HyperSpinWatchdog"
MUTEX = "Local\\SpinDoctorHyperSpinWatchdog"
MB = 1024 * 1024
LIMIT_MB = 2048          # a 32-bit program's address space on 64-bit Windows …
LIMIT_LAA_MB = 4096      # … and with its EXE marked large-address-aware
#: HyperSpin's first minutes, while Flash loads its first wheel, don't count
#: toward the growth.
WARMUP_MINUTES = 10
#: Growth needs this much time between two looks before it's believed.
GROWTH_SPAN_MINUTES = 20
#: Growth assumed until there is enough to measure: about twice what a real
#: cabinet's HyperSpin showed (1.2 GB in 9.4 hours of idle mode).
ASSUMED_GROWTH_MB_H = 300.0
#: The log quiet this long at a look brings the next look forward to when a
#: dead screen would be due.
QUIET_HINT_MINUTES = 5
#: A HyperSpin that hasn't reached a wheel this long after starting is reported.
NO_WHEEL_MINUTES = 10
SPIN_POLL = 0.5          # seconds between looks at the log while waiting for an idle spin
WAIT_LOG_MINUTES = 15    # while waiting for an idle spin, log the memory this often
GONE_SECONDS = 15        # HyperSpin gone this long (not by a restart): the watchdog quits
START_WAIT = 30.0        # seconds for the new HyperSpin to show up
STARTUP_SCRIPT_WAIT = 30.0  # … for the old Startup Script to finish its exit programs
# … for LEDBlinky before it is ended.  Its random quit animation takes from 2 s
# to over 30 s, all of it behind the cover, and the new one relights the panel.
LEDBLINKY_QUIT_WAIT = 3.0
COVER_WAIT = 15.0        # the cover stays until the new HyperSpin goes full screen, at most this

IMAGE_FILE_LARGE_ADDRESS_AWARE = 0x0020
IMAGE_FILE_MACHINE_I386 = 0x014C


# ─── settings ─────────────────────────────────────────────────────────────────

class Settings(NamedTuple):
    enabled: bool = True
    restart: bool = True                 # False: only watch and log
    restart_at_percent: float = 75.0
    force_at_percent: float = 85.0
    max_check_minutes: float = 30.0
    min_check_minutes: float = 1.0
    quiet_minutes: float = 15.0          # 0: no dead-screen check
    min_uptime_minutes: float = 30.0

    def lines_mb(self, limit_mb: float) -> Tuple[float, float]:
        """The restart and force lines for *limit_mb*, in MB."""
        return limit_mb * self.restart_at_percent / 100, limit_mb * self.force_at_percent / 100

    def summary(self) -> str:
        return (
            ("restarts HyperSpin" if self.restart else "only watches (Restart=0)")
            + f" at {self.restart_at_percent:g}% of its memory limit, at once at "
            f"{self.force_at_percent:g}%; looks every {self.max_check_minutes:g} min, more often "
            f"as the line nears (at most every {self.min_check_minutes:g} min); "
            + (f"a log quiet for {self.quiet_minutes:g} min is a dead screen"
               if self.quiet_minutes > 0 else "no dead-screen check")
            + f"; not within {self.min_uptime_minutes:g} min of HyperSpin starting")


#: The settings file install-tools writes when there is none.  Every key is
#: optional; a missing or unreadable value keeps the default.
DEFAULT_SETTINGS_TEXT = (
    "; Settings for SpinDoctor's HyperSpin watchdog (spindoctor toolkit\r\n"
    "; hyperspin-watchdog). Read when it starts, which is when HyperSpin starts.\r\n"
    ";\r\n"
    "; HyperSpin is a 32-bit program: it can use 2 GB of memory, or 4 GB once\r\n"
    "; spindoctor toolkit hyperspin-4gb --apply has marked HyperSpin.exe. Hours of\r\n"
    "; idle mode fill that up, and then its screen turns white with a gray \"!\".\r\n"
    "; The watchdog restarts HyperSpin before that, at a quiet moment.\r\n"
    "[HyperSpinWatchdog]\r\n"
    "; 0 switches the watchdog off without touching the Startup Script.\r\n"
    "Enabled=1\r\n"
    + SETTING_TEXT +
    "; 0 = only watch and log (to ~/.spindoctor/toolkit.log), never restart:\r\n"
    "; for learning how long HyperSpin lasts on this cabinet.\r\n"
    "Restart=1\r\n"
    "; Restart HyperSpin once it uses this much of its memory limit, right after\r\n"
    "; one of its idle spins lands (nobody is using the controls then) ...\r\n"
    "RestartAtPercent=75\r\n"
    "; ... and at once past this, without waiting for an idle spin. Never while a\r\n"
    "; game runs or while HyperSpin isn't the front window.\r\n"
    "ForceAtPercent=85\r\n"
    "; How often it looks at HyperSpin's memory, in minutes: every MaxCheckMinutes\r\n"
    "; at first, then more often as the restart line nears (at half the time it\r\n"
    "; works out is left), but never more often than every MinCheckMinutes.\r\n"
    "MaxCheckMinutes=30\r\n"
    "MinCheckMinutes=1\r\n"
    "; HyperSpin in front, no game, and nothing in its log.txt for this many\r\n"
    "; minutes (at least 5 more than its idle Time): its screen has died, so it\r\n"
    "; is restarted too. 0 = off.\r\n"
    "QuietMinutes=15\r\n"
    "; Never restart a HyperSpin that started less than this many minutes ago.\r\n"
    "MinUptimeMinutes=30\r\n"
)


def _number(raw: str, default: float) -> float:
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def read_settings(path: Optional[Path]) -> Settings:
    """The settings in *path*'s ``[HyperSpinWatchdog]`` section, read the way
    Windows reads an INI (names in any case); defaults for anything missing
    or bad.  Percentages are kept between 10 and 99, ``ForceAtPercent`` at
    least ``RestartAtPercent``, and ``MinCheckMinutes`` between 0.25 and
    ``MaxCheckMinutes``."""
    if path is None:
        return Settings()
    from .rocketlauncher import _read_rl_ini

    values = _read_rl_ini(Path(path)).get(SECTION.lower(), {})
    d = Settings()

    def num(key: str, default: float) -> float:
        return _number(values[key], default) if key in values else default

    restart_at = min(99.0, max(10.0, num("restartatpercent", d.restart_at_percent)))
    force_at = min(99.0, max(restart_at, num("forceatpercent", d.force_at_percent)))
    max_check = max(0.25, num("maxcheckminutes", d.max_check_minutes))
    min_check = min(max_check, max(0.25, num("mincheckminutes", d.min_check_minutes)))
    return Settings(
        enabled=bool(num("enabled", 1)),
        restart=bool(num("restart", 1)),
        restart_at_percent=restart_at,
        force_at_percent=force_at,
        max_check_minutes=max_check,
        min_check_minutes=min_check,
        quiet_minutes=num("quietminutes", d.quiet_minutes),
        min_uptime_minutes=num("minuptimeminutes", d.min_uptime_minutes),
    )


def settings_location(config) -> Optional[Path]:
    """The settings file the installed watchdog reads: beside the
    ``HyperSpin Watchdog.bat`` HyperSpin's Startup Script starts, else in
    install-tools' default folder; ``None`` with neither.  The file itself
    may not exist yet."""
    from . import startup_script as ss
    from . import toolkit_helpers as th

    return ss.helper_settings_path(config, f"{th.find('hyperspin-watchdog').name}.bat",
                                   SETTINGS_FILE)


# ─── HyperSpin.exe's header ───────────────────────────────────────────────────

class ExeHeader(NamedTuple):
    """The two fields of a Windows program's COFF header that say how much
    memory it may use."""
    machine: int
    characteristics: int
    offset: int          # where ``characteristics`` sits in the file

    @property
    def is_32bit(self) -> bool:
        return self.machine == IMAGE_FILE_MACHINE_I386

    @property
    def large_address_aware(self) -> bool:
        return bool(self.characteristics & IMAGE_FILE_LARGE_ADDRESS_AWARE)


def read_exe_header(path) -> Optional[ExeHeader]:
    """*path*'s machine type and characteristics; ``None`` when it isn't a
    Windows program (or can't be read)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return None
    if len(head) < 0x40 or head[:2] != b"MZ":
        return None
    (pe,) = struct.unpack_from("<I", head, 0x3C)
    if pe + 24 > len(head) or head[pe:pe + 4] != b"PE\0\0":
        return None
    (machine,) = struct.unpack_from("<H", head, pe + 4)
    (characteristics,) = struct.unpack_from("<H", head, pe + 22)
    return ExeHeader(machine, characteristics, pe + 22)


def set_large_address_aware(path, on: bool = True) -> bool:
    """Mark *path* large-address-aware (or clear the mark), changing only
    those two bytes of its header.  True when the file changed.  Raises
    ``ValueError`` for a file that isn't a 32-bit Windows program."""
    header = read_exe_header(path)
    if header is None:
        raise ValueError(f"{path} is not a Windows program")
    if not header.is_32bit:
        raise ValueError(f"{path} is not a 32-bit program (machine 0x{header.machine:04X})")
    want = (header.characteristics | IMAGE_FILE_LARGE_ADDRESS_AWARE if on
            else header.characteristics & ~IMAGE_FILE_LARGE_ADDRESS_AWARE)
    if want == header.characteristics:
        return False
    with open(path, "r+b") as fh:
        fh.seek(header.offset)
        fh.write(struct.pack("<H", want))
    after = read_exe_header(path)
    if after is None or after.characteristics != want:
        raise OSError(f"{path} didn't keep the change")
    return True


def memory_limit_mb(is_32bit: bool, windows_64bit: bool, large_address_aware: bool) -> Optional[int]:
    """The address space a program gets: 4 GB for a large-address-aware
    32-bit program on 64-bit Windows, else 2 GB; ``None`` for a 64-bit
    program, which this limit doesn't touch.  (32-bit Windows booted with
    /3GB isn't counted: 2 GB is the safe side.)"""
    if not is_32bit:
        return None
    return LIMIT_LAA_MB if windows_64bit and large_address_aware else LIMIT_MB


# ─── the schedule ─────────────────────────────────────────────────────────────

class Sample(NamedTuple):
    at: float            # seconds (the watchdog's clock)
    used_mb: float


def growth_mb_per_hour(samples: List[Sample], started: float) -> Optional[float]:
    """MB per hour HyperSpin's memory grows by, from *samples* taken at least
    :data:`WARMUP_MINUTES` after it *started*: the steeper of the whole span
    and the last step (when that step is 5 minutes or more), so a sudden climb
    isn't averaged away.  ``None`` until the span is
    :data:`GROWTH_SPAN_MINUTES` long."""
    usable = [s for s in samples if s.at - started >= WARMUP_MINUTES * 60]
    if len(usable) < 2:
        return None
    first, last = usable[0], usable[-1]
    span = last.at - first.at
    if span < GROWTH_SPAN_MINUTES * 60:
        return None
    rate = (last.used_mb - first.used_mb) / (span / 3600)
    before = usable[-2]
    step = last.at - before.at
    if step >= 5 * 60:
        rate = max(rate, (last.used_mb - before.used_mb) / (step / 3600))
    return rate


def next_look_minutes(headroom_mb: float, growth: Optional[float], settings: Settings) -> float:
    """Minutes to the next look: half the time *headroom_mb* lasts at
    *growth* (:data:`ASSUMED_GROWTH_MB_H` when unknown), between
    ``MinCheckMinutes`` and ``MaxCheckMinutes``."""
    rate = ASSUMED_GROWTH_MB_H if growth is None else growth
    minutes = settings.max_check_minutes if rate <= 0 else headroom_mb / rate * 60 / 2
    return min(max(minutes, settings.min_check_minutes), settings.max_check_minutes)


def _duration(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


# ─── the watchdog ─────────────────────────────────────────────────────────────

class Proc(NamedTuple):
    pid: int
    exe: str
    started: float       # the watchdog's clock


class Memory(NamedTuple):
    used_mb: float
    largest_free_mb: float


class Look(NamedTuple):
    """What one look saw."""
    at: float
    memory: Optional[Memory]
    limit_mb: Optional[int]
    growth: Optional[float]
    quiet_s: Optional[float]       # since HyperSpin last wrote to its log
    reached_wheel: bool
    games: int                     # launches logged since the last look
    in_front: bool
    game_running: bool
    uptime_s: float


class Plan(NamedTuple):
    action: str          # "wait", "restart" or "spin" (restart after the next idle spin)
    seconds: float = 0.0
    why: str = ""


class Watchdog:
    """The watchdog for one HyperSpin after another, one look per :meth:`look`."""

    def __init__(self, settings: Settings, ops, log: Callable[[str], None]) -> None:
        from .idle_tour import HyperSpinLog

        self.s = settings
        self.ops = ops
        self._log = log
        self.hlog = HyperSpinLog()
        self.proc: Optional[Proc] = None
        self.limit_mb: Optional[int] = None
        self.header: Optional[ExeHeader] = None
        self.samples: List[Sample] = []
        self.peak_mb = 0.0
        self.launch_seq = 0
        self.attract = True
        self.ledblinky = True
        self.idle_minutes = 5.0
        self.restarts = 0
        self._said: set = set()

    def log(self, line: str) -> None:
        self._log(f"watchdog: {line}")

    def once(self, key: str, line: str) -> None:
        """Log *line* only the first time for this HyperSpin."""
        if key not in self._said:
            self._said.add(key)
            self.log(line)

    # ── HyperSpin ─────────────────────────────────────────────────────────────

    def attach(self, proc: Proc) -> None:
        """Watch *proc*: its EXE's memory limit, its log and its idle mode."""
        from .idle_tour import hyperspin_setting

        self.proc = proc
        self.samples, self.peak_mb, self._said = [], 0.0, set()
        folder = Path(proc.exe).parent if proc.exe else None
        self.hlog.reset()
        self.hlog.path = folder / "log.txt" if folder else None
        self.hlog.read()
        self.launch_seq = self.hlog.launch_seq
        self.header = read_exe_header(proc.exe) if proc.exe else None
        is_32bit, windows_64bit = self.ops.bitness(proc.pid)
        laa = bool(self.header and self.header.large_address_aware)
        self.limit_mb = memory_limit_mb(is_32bit, windows_64bit, laa)
        if folder is not None:
            self.attract = hyperspin_setting(folder, "AttractMode", "Active").strip().lower() == "true"
            self.ledblinky = hyperspin_setting(folder, "LEDBlinky", "Active").strip().lower() == "true"
            self.idle_minutes = _number(hyperspin_setting(folder, "AttractMode", "Time") or "300", 300) / 60
        if self.limit_mb is None:
            what = "a 64-bit program: no memory limit to watch"
        else:
            restart_mb, force_mb = self.s.lines_mb(self.limit_mb)
            what = (f"{self.limit_mb // 1024} GB limit"
                    + (" (large-address-aware)" if self.limit_mb == LIMIT_LAA_MB else
                       " (spindoctor toolkit hyperspin-4gb --apply raises it to 4 GB)" if
                       is_32bit and windows_64bit and not laa else "")
                    + f", restart at {restart_mb:,.0f} MB, at once at {force_mb:,.0f} MB")
        self.log(f"watching HyperSpin (process {proc.pid}, {proc.exe or 'path unknown'}, up "
                 f"{_duration(self.ops.now() - proc.started)}): {what}")
        if not self.spins_logged:
            self.log("HyperSpin's idle spins aren't in its log ([AttractMode] and [LEDBlinky] "
                     "Active must both be true): only ForceAtPercent restarts it, and a quiet "
                     "log isn't taken for a dead screen")

    @property
    def spins_logged(self) -> bool:
        """HyperSpin's idle mode runs and logs each spin as LEDBlinky calls."""
        return self.attract and self.ledblinky

    def quiet_threshold_s(self) -> float:
        return max(self.s.quiet_minutes, self.idle_minutes + 5) * 60

    def _quiet_s(self, now: float) -> Optional[float]:
        if self.hlog.path is None:
            return None
        try:
            return max(0.0, now - os.stat(self.hlog.path).st_mtime)
        except OSError:
            return None

    # ── one look ──────────────────────────────────────────────────────────────

    def take_look(self) -> Look:
        """Measure HyperSpin and read its log, without logging or acting."""
        assert self.proc is not None
        now = self.ops.now()
        memory = self.ops.memory(self.proc.pid, self.limit_mb) if self.limit_mb else None
        if memory is not None:
            self.samples.append(Sample(now, memory.used_mb))
            self.peak_mb = max(self.peak_mb, memory.used_mb)
        self.hlog.read()
        games, self.launch_seq = self.hlog.launch_seq - self.launch_seq, self.hlog.launch_seq
        return Look(
            at=now, memory=memory, limit_mb=self.limit_mb,
            growth=growth_mb_per_hour(self.samples, self.proc.started),
            quiet_s=self._quiet_s(now), reached_wheel=bool(self.hlog.wheel),
            games=games, in_front=self.ops.in_front(self.proc.pid),
            game_running=self._busy(), uptime_s=now - self.proc.started,
        )

    def _busy(self) -> bool:
        """Whether a game runs, or a game test or recording is going on."""
        return self.ops.game_running() or self.ops.test_running()

    def screen_died(self, look: Look) -> bool:
        return (self.s.quiet_minutes > 0 and self.spins_logged and look.reached_wheel
                and look.quiet_s is not None and look.quiet_s >= self.quiet_threshold_s()
                and look.in_front and not look.game_running)

    def plan(self, look: Look) -> Plan:
        """What to do after *look*."""
        settled = look.uptime_s >= self.s.min_uptime_minutes * 60
        free_to_restart = look.in_front and not look.game_running
        if self.screen_died(look):
            why = (f"its log has been quiet for {_duration(look.quiet_s or 0)} with HyperSpin in "
                   "front and no game: its screen has likely died")
            if not self.s.restart:
                self.once("dead", f"{why} (Restart=0: left alone)")
            elif settled:
                return Plan("restart", why=why)
            else:
                self.once("dead-early", f"{why}, but HyperSpin started only "
                                        f"{_duration(look.uptime_s)} ago (MinUptimeMinutes)")
        if (not look.reached_wheel and look.uptime_s >= NO_WHEEL_MINUTES * 60
                and look.in_front and not look.game_running):
            self.once("no-wheel", f"HyperSpin hasn't reached a wheel {_duration(look.uptime_s)} after "
                                  "starting. An intro video it can't play (Settings.ini [IntroVideo]; "
                                  "it plays .mp4 and .flv) keeps it on a black screen until a key is "
                                  "pressed. Not restarted: it would play the same intro.")
        minutes = self.s.max_check_minutes
        if look.memory is not None and look.limit_mb:
            restart_mb, force_mb = self.s.lines_mb(look.limit_mb)
            used = look.memory.used_mb
            if used >= restart_mb:
                if not self.s.restart:
                    self.once("line", f"past the restart line ({restart_mb:,.0f} MB): Restart=0, only "
                                      "watching")
                    minutes = max(self.s.min_check_minutes, 5.0)
                elif not settled:
                    self.once("line-early", f"past the restart line, but HyperSpin started only "
                                            f"{_duration(look.uptime_s)} ago (MinUptimeMinutes)")
                    minutes = self.s.min_check_minutes
                elif used >= force_mb and free_to_restart:
                    return Plan("restart", why=f"{used:,.0f} MB in use, past ForceAtPercent "
                                               f"({force_mb:,.0f} MB)")
                else:
                    return Plan("spin", why=f"{used:,.0f} MB in use, past the restart line "
                                            f"({restart_mb:,.0f} MB)")
            else:
                minutes = next_look_minutes(restart_mb - used, look.growth, self.s)
        if (self.s.quiet_minutes > 0 and self.spins_logged and look.reached_wheel and look.quiet_s is not None
                and look.quiet_s >= QUIET_HINT_MINUTES * 60 and free_to_restart):
            left = (self.quiet_threshold_s() - look.quiet_s) / 60 + 0.5
            minutes = min(minutes, max(self.s.min_check_minutes, left))
        return Plan("wait", seconds=minutes * 60)

    def describe(self, look: Look, plan: Plan) -> str:
        parts = []
        if look.memory is not None and look.limit_mb:
            restart_mb, _force = self.s.lines_mb(look.limit_mb)
            used = look.memory.used_mb
            parts.append(f"{used:,.0f} MB of {look.limit_mb:,} MB in use "
                         f"({used / look.limit_mb:.0%}), largest free block "
                         f"{look.memory.largest_free_mb:,.0f} MB")
            if look.growth is None:
                parts.append("growth not measured yet")
            else:
                parts.append(f"growing {look.growth:+,.0f} MB/h")
                if look.growth > 0 and used < restart_mb:
                    parts.append(f"about {_duration((restart_mb - used) / look.growth * 3600)} "
                                 "to the restart line")
        elif look.limit_mb:
            parts.append("memory couldn't be read")
        parts.append(f"up {_duration(look.uptime_s)}")
        parts.append(f"{look.games} game(s) since the last look")
        if look.quiet_s is not None and look.quiet_s >= 60:
            parts.append(f"log quiet for {_duration(look.quiet_s)}")
        if plan.action == "wait":
            parts.append(f"next look in {_duration(plan.seconds)}")
        return "; ".join(parts)

    def look(self) -> Plan:
        """One logged look: measure, decide."""
        look = self.take_look()
        plan = self.plan(look)
        self.log(self.describe(look, plan))
        return plan

    # ── the loop ──────────────────────────────────────────────────────────────

    def run(self) -> int:
        """Watch HyperSpin, restarting it as needed, until it closes by itself;
        then 0 (1 when a restart couldn't start it again)."""
        self.log(f"started ({self.s.summary()})")
        while True:
            proc = self.ops.hyperspin() or self.wait_for_hyperspin(GONE_SECONDS)
            if proc is None:
                self.closed()
                return 0
            if self.proc is None or proc.pid != self.proc.pid:
                if self.proc is not None:
                    self.closed()
                self.attach(proc)
            plan = self.look()
            if plan.action == "spin":
                plan = self.wait_for_quiet_moment(plan)
            if plan.action == "restart":
                if not self.restart(plan.why):
                    return 1
                continue
            if plan.action == "wait":
                self.ops.wait_exit(self.proc.pid, plan.seconds)

    def wait_for_hyperspin(self, seconds: float) -> Optional[Proc]:
        end = self.ops.now() + seconds
        while self.ops.now() < end:
            self.ops.sleep(1.0)
            proc = self.ops.hyperspin()
            if proc is not None:
                return proc
        return None

    def wait_for_quiet_moment(self, plan: Plan) -> Plan:
        """Past the restart line: watch the log for HyperSpin's next idle spin
        and restart right after it lands, while looking at the memory every
        ``MinCheckMinutes`` for the force line or a dead screen.  Returns the
        plan to carry out: "restart", or "check" when HyperSpin has gone."""
        assert self.proc is not None
        self.once("spin", f"{plan.why}: restarting HyperSpin right after its next idle spin")
        landed = self.hlog.landing_seq
        next_look = self.ops.now() + self.s.min_check_minutes * 60
        next_log = self.ops.now() + WAIT_LOG_MINUTES * 60
        while True:
            if self.ops.wait_exit(self.proc.pid, SPIN_POLL):
                return Plan("check")
            self.hlog.read()
            if self.hlog.landing_seq != landed:
                landed = self.hlog.landing_seq
                if self.ops.in_front(self.proc.pid) and not self._busy():
                    return Plan("restart", why=f"{plan.why}; an idle spin just landed")
            now = self.ops.now()
            if now < next_look:
                continue
            next_look = now + self.s.min_check_minutes * 60
            look = self.take_look()
            again = self.plan(look)
            if now >= next_log:
                next_log = now + WAIT_LOG_MINUTES * 60
                self.log("still waiting for an idle spin: " + self.describe(look, again))
            if again.action == "restart":
                return again
            if again.action == "wait":      # below the line again (memory given back)
                self.log(self.describe(look, again))
                return Plan("wait", seconds=again.seconds)

    def restart(self, why: str) -> bool:
        """Close HyperSpin and start it again; False when it didn't start."""
        assert self.proc is not None
        old = self.proc
        self.log(f"restarting HyperSpin: {why}; it was up {_duration(self.ops.now() - old.started)}, "
                 f"peak {self.peak_mb:,.0f} MB")
        new = self.ops.restart(old.exe, self.log)
        self.restarts += 1
        self.proc = None
        if new is None:
            self.log("HyperSpin didn't start again: quitting")
            return False
        self.log(f"HyperSpin started again (restart {self.restarts})")
        self.attach(new)
        return True

    def closed(self) -> None:
        if self.proc is None:
            self.log("HyperSpin isn't running: quitting")
            return
        self.log(f"HyperSpin closed after {_duration(self.ops.now() - self.proc.started)}, peak "
                 f"{self.peak_mb:,.0f} MB" + (f" of {self.limit_mb:,} MB" if self.limit_mb else "")
                 + ": quitting")

    # ── self-test ─────────────────────────────────────────────────────────────

    def self_test(self) -> List[str]:
        """What the watchdog sees now and would do; nothing is restarted."""
        lines = [f"settings: {self.s.summary()}"]
        proc = self.ops.hyperspin()
        if proc is None:
            lines.append("HyperSpin: not running")
            return lines
        self._log = lambda line: None   # attach's and plan's own lines go in the report instead
        self.attach(proc)
        look = self.take_look()
        plan = self.plan(look)
        header = self.header
        if header is None:
            lines.append(f"HyperSpin: process {proc.pid}, {proc.exe or 'path unknown'}: its header "
                         "couldn't be read")
        else:
            lines.append(f"HyperSpin: process {proc.pid}, {proc.exe}: "
                         + ("32-bit" if header.is_32bit else f"machine 0x{header.machine:04X}")
                         + (", large-address-aware" if header.large_address_aware else
                            ", not large-address-aware" if header.is_32bit else ""))
        if self.limit_mb is None:
            lines.append("memory limit: none to watch (not a 32-bit program)")
        else:
            restart_mb, force_mb = self.s.lines_mb(self.limit_mb)
            lines.append(f"memory limit: {self.limit_mb:,} MB; restart line {restart_mb:,.0f} MB, "
                         f"force line {force_mb:,.0f} MB")
        lines.append("now: " + self.describe(look, plan))
        lines.append(f"log: {self.hlog.path}: " + (
            f"reached the {self.hlog.wheel} wheel" if look.reached_wheel else "no wheel reached yet"))
        lines.append("idle mode: " + (f"on, after {self.idle_minutes:g} min" if self.attract else
                                      "off ([AttractMode] Active isn't true)")
                     + ("" if self.ledblinky else "; its spins aren't logged ([LEDBlinky] Active "
                                                  "isn't true)"))
        lines.append(f"HyperSpin in front: {'yes' if look.in_front else 'no'}; a game or game test running: "
                     f"{'yes' if look.game_running else 'no'}")
        lines.append("would: " + {
            "wait": f"look again in {_duration(plan.seconds)}",
            "spin": f"restart right after the next idle spin ({plan.why})",
            "restart": f"restart now ({plan.why})",
        }.get(plan.action, plan.action))
        return lines


def run(config, settings_path: Optional[Path] = None, *, self_test: bool = False,
        ops=None, log: Optional[Callable[[str], None]] = None,
        echo: Optional[Callable[[str], None]] = None) -> int:
    """``spindoctor toolkit hyperspin-watchdog``: watch until HyperSpin closes.

    0 when HyperSpin closed, when switched off (``Enabled=0``) or when another
    copy already runs; 1 when a restart couldn't start HyperSpin again.
    *self_test* reports what the watchdog sees and returns.
    """
    from .cabinet_power import log_to_file

    log = log or log_to_file
    echo = echo or (lambda line: None)
    settings = read_settings(settings_path)
    ops = ops or WindowsWatchdogOps(config)
    dog = Watchdog(settings, ops, log)
    if self_test:
        dog.log(f"---- self-test (nothing is restarted; settings: {settings_path or 'built-in'})")
        for line in dog.self_test():
            log(f"watchdog: {line}")
            echo(line)
        return 0
    if not settings.enabled:
        echo(f"The HyperSpin watchdog is switched off (Enabled=0 in {settings_path}).")
        return 0
    if not ops.single_instance(MUTEX):
        echo("The HyperSpin watchdog is already running.")
        return 0
    return dog.run()


# ─── Windows ──────────────────────────────────────────────────────────────────

class WindowsWatchdogOps:
    """The process, memory and restart calls the watchdog needs, through ``ctypes``."""

    def __init__(self, config=None) -> None:
        import ctypes
        from ctypes import wintypes as w

        from .cabinet_power import WindowsOps

        self._config = config
        self._procs = WindowsOps()
        self._c, self._w = ctypes, w
        k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)

        class MEMORY_BASIC_INFORMATION(ctypes.Structure):
            # c_size_t's alignment puts the padding (and PartitionId) where
            # 64-bit Windows has it; on 32-bit there is none.
            _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                        ("AllocationProtect", w.DWORD), ("RegionSize", ctypes.c_size_t),
                        ("State", w.DWORD), ("Protect", w.DWORD), ("Type", w.DWORD)]

        self._MBI = MEMORY_BASIC_INFORMATION
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.CloseHandle.argtypes = [w.HANDLE]
        k.GetCurrentProcess.argtypes = []
        k.GetCurrentProcess.restype = w.HANDLE
        k.IsWow64Process.argtypes = [w.HANDLE, ctypes.POINTER(w.BOOL)]
        k.IsWow64Process.restype = w.BOOL
        k.VirtualQueryEx.argtypes = [w.HANDLE, ctypes.c_void_p,
                                     ctypes.POINTER(MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
        k.VirtualQueryEx.restype = ctypes.c_size_t
        k.CreateMutexW.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
        k.CreateMutexW.restype = w.HANDLE
        self._mutex = None

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def hyperspin(self) -> Optional[Proc]:
        from . import _win32

        pids = self._procs.pids(HYPERSPIN)
        if not pids:
            return None
        pid = pids[0]
        return Proc(pid, self._procs.image_path(pid) or "",
                    _win32.process_start_time(pid) or time.time())

    def _wow64(self, handle) -> bool:
        flag = self._w.BOOL(0)
        return bool(self._k.IsWow64Process(handle, self._c.byref(flag)) and flag.value)

    def bitness(self, pid: int) -> Tuple[bool, bool]:
        """(*pid* is a 32-bit program, Windows is 64-bit)."""
        windows_64bit = self._c.sizeof(self._c.c_void_p) == 8 or self._wow64(self._k.GetCurrentProcess())
        if not windows_64bit:
            return True, False
        handle = self._k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return True, True     # can't tell: HyperSpin 1.5 is 32-bit
        try:
            return self._wow64(handle), True
        finally:
            self._k.CloseHandle(handle)

    def memory(self, pid: int, limit_mb: Optional[int]) -> Optional[Memory]:
        """How much of *pid*'s address space below *limit_mb* is reserved or
        committed, and its largest free block; ``None`` when it can't be read."""
        if not limit_mb:
            return None
        c = self._c
        handle = self._k.OpenProcess(0x0400, False, pid)   # PROCESS_QUERY_INFORMATION
        if not handle:
            return None
        end = limit_mb * MB
        used = largest = address = 0
        info = self._MBI()
        try:
            while address < end:
                if not self._k.VirtualQueryEx(handle, c.c_void_p(address), c.byref(info), c.sizeof(info)):
                    break
                base = info.BaseAddress or 0
                if info.RegionSize == 0 or base + info.RegionSize <= address:
                    break
                top = min(base + info.RegionSize, end)
                size = top - max(base, address)
                if info.State == 0x10000:   # MEM_FREE
                    largest = max(largest, size)
                else:
                    used += size
                address = base + info.RegionSize
        finally:
            self._k.CloseHandle(handle)
        if address == 0:
            return None
        return Memory(used / MB, largest / MB)

    def game_running(self) -> bool:
        return bool(self._procs.pids(ROCKETLAUNCHER))

    def test_running(self) -> bool:
        from . import _testrun, _win32

        return _testrun.is_going_on({p.pid for p in _win32.list_processes()}, _win32.process_start_time)

    def in_front(self, pid: int) -> bool:
        from . import _win32

        return _win32.foreground_pid() == pid

    def wait_exit(self, pid: int, seconds: float) -> bool:
        return self._procs.wait_exit([pid], seconds)

    def single_instance(self, name: str) -> bool:
        """Hold the named mutex; False if another process already does."""
        self._mutex = self._k.CreateMutexW(None, False, name)
        if not self._mutex:
            return False
        return self._c.get_last_error() != 183  # ERROR_ALREADY_EXISTS

    # ── the restart ───────────────────────────────────────────────────────────

    def restart(self, exe: str, log: Callable[[str], None]) -> Optional[Proc]:
        """Close HyperSpin, let its exit programs and LEDBlinky finish, and
        start *exe* again, behind a black cover; the new HyperSpin, or None."""
        screen = None
        try:
            from .toolkit_screen import Screen

            screen = Screen("SpinDoctor")
            screen.show("Restarting HyperSpin…", "Back in a moment")
        except Exception as exc:  # noqa: BLE001 — no cover is no reason not to restart
            log(f"  no cover screen ({exc}); restarting without it")
            screen = None
        try:
            return screen.run(lambda: self._restart(exe, log)) if screen else self._restart(exe, log)
        finally:
            if screen is not None:
                screen.close()
            self._procs.activate(HYPERSPIN)

    def _restart(self, exe: str, log: Callable[[str], None]) -> Optional[Proc]:
        from .cabinet_power import (FORCE_WAIT, LEDBLINKY, STARTUP_SCRIPT, close_hyperspin,
                                    quit_ledblinky)

        closed = close_hyperspin(self._procs, log) or exe
        quit_ledblinky(self._procs, self._config, closed, log)
        script = self._procs.pids(STARTUP_SCRIPT)
        if script and not self._procs.wait_exit(script, STARTUP_SCRIPT_WAIT):
            log(f"  {STARTUP_SCRIPT} still running after {STARTUP_SCRIPT_WAIT:g} s")
        ledblinky = self._procs.pids(LEDBLINKY)
        if ledblinky and not self._procs.wait_exit(ledblinky, LEDBLINKY_QUIT_WAIT):
            for pid in ledblinky:
                self._procs.terminate(pid)
            self._procs.wait_exit(ledblinky, FORCE_WAIT)
            log(f"  ended LEDBlinky, still in its quit animation after {LEDBLINKY_QUIT_WAIT:g} s")
        if not closed or not os.path.isfile(closed):
            log(f"  no HyperSpin.exe to start ({closed or 'path unknown'})")
            return None
        log_txt = Path(closed).parent / "log.txt"
        started_at = time.time()
        try:
            self._procs.start(closed)
        except OSError as exc:
            log(f"  could not start {closed}: {exc}")
            return None
        log(f"  started {closed}")
        begin = time.monotonic()
        proc = None
        while time.monotonic() - begin < START_WAIT:
            time.sleep(0.5)
            proc = proc or self.hyperspin()
            if proc is not None and (time.monotonic() - begin >= COVER_WAIT
                                     or went_full_screen(log_txt, started_at)):
                return proc
        return proc


def went_full_screen(log_txt: Path, since: float) -> bool:
    """True once HyperSpin, started at *since*, has rewritten its log and says
    there that it went full screen (it rewrites ``log.txt`` at every start,
    so the old one's line doesn't count)."""
    try:
        if os.stat(log_txt).st_mtime < since - 1:
            return False
        with open(log_txt, "rb") as fh:
            return b"Going FullScreen" in fh.read(4096)
    except OSError:
        return False
