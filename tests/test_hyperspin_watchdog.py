"""The HyperSpin watchdog: its schedule, when it restarts HyperSpin, the 4 GB
mark, and installing it.

The watchdog is driven with a fake HyperSpin whose memory grows on a fake
clock; HyperSpin's ``log.txt`` and ``Settings.ini`` are real files under
tmp_path, so the log is read the way the cabinet's is.
"""
from __future__ import annotations

import json
import os
import struct
import sys

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import _testrun, _win32
from spindoctor import hyperspin_watchdog as hw
from spindoctor import startup_script as ss
from spindoctor import toolkit_helpers as th
from spindoctor.cli import cli
from spindoctor.config import Config

START = 1_800_000_000.0     # the fake clock's start, in seconds
H = 3600.0


def _exe(path, machine=hw.IMAGE_FILE_MACHINE_I386, characteristics=0x010F):
    """A file with just enough of a Windows program's header."""
    data = bytearray(0x200)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x84, machine)
    struct.pack_into("<H", data, 0x80 + 22, characteristics)
    path.write_bytes(bytes(data))
    return path


def _hyperspin(tmp_path, *, attract="true", ledblinky="true", laa=True):
    hs = tmp_path / "hyperspin"
    (hs / "Settings").mkdir(parents=True)
    (hs / "Settings" / "Settings.ini").write_bytes(
        f"[Main]\r\nExit_Action=shutdown\r\n[AttractMode]\r\nActive={attract}\r\nTime=300\r\n"
        f"[LEDBlinky]\r\nActive={ledblinky}\r\n".encode("utf-8"))
    _exe(hs / "HyperSpin.exe", characteristics=0x012F if laa else 0x010F)
    return hs


class FakeHyperSpin:
    """HyperSpin, its memory and its log, on a fake clock.

    Memory grows *growth* MB an hour from *base* MB.  While *idle* is set it
    "spins" every *spin_every* seconds: the log gets an idle spin (LEDBlinky
    5, 6 and the 9 of its landing) and its time moves on.
    """

    def __init__(self, hs, *, base=900.0, growth=135.0, uptime=H, idle=True, spin_every=60.0,
                 bits=(True, True)):
        self.hs, self.log_path = hs, hs / "log.txt"
        self.base, self.growth = base, growth
        self.t = START
        self.pid = 100
        self.started = START - uptime
        self.idle, self.spin_every, self.last_spin = idle, spin_every, START
        self.bits = bits
        self.front, self.game = True, False
        self.processes = {}            # other running processes: PID -> when it started
        self.alive = True
        self.gone_at = None            # fake time HyperSpin closes by itself
        self.waits, self.restarts, self.lines = [], [], []
        self.mem_override = None
        self.log_path.write_bytes(b"")
        self.write("Going FullScreen")
        self.write("Main Menu wheel loaded successfully")
        self.write('Sending "D:\\LEDBlinky\\LEDBlinky.exe" 9 "Nintendo 64" "Main Menu"')

    # the log
    def write(self, text):
        with open(self.log_path, "ab") as fh:
            fh.write(f"{self.t:.0f} | {text}\r\n".encode("cp1252"))
        os.utime(self.log_path, (self.t, self.t))

    def spin(self):
        for line in ('Sending "D:\\LEDBlinky\\LEDBlinky.exe" 5',
                     'Sending "D:\\LEDBlinky\\LEDBlinky.exe" 6',
                     'Sending "D:\\LEDBlinky\\LEDBlinky.exe" 9 "SNES" "Main Menu"'):
            self.write(line)

    def advance(self, seconds):
        end = self.t + seconds
        while self.idle and self.alive and self.last_spin + self.spin_every <= end:
            self.last_spin += self.spin_every
            self.t = self.last_spin
            self.spin()
        self.t = end
        if self.gone_at is not None and self.t >= self.gone_at:
            self.alive = False

    # the ops
    def now(self):
        return self.t

    def sleep(self, seconds):
        self.advance(seconds)

    def hyperspin(self):
        if not self.alive:
            return None
        return hw.Proc(self.pid, str(self.hs / "HyperSpin.exe"), self.started)

    def bitness(self, pid):
        return self.bits

    def used(self):
        if self.mem_override is not None:
            return self.mem_override
        return self.base + self.growth * (self.t - self.started) / H

    def memory(self, pid, limit_mb):
        return hw.Memory(self.used(), max(0.0, limit_mb - self.used()))

    def game_running(self):
        return self.game

    def test_running(self):
        return _testrun.is_going_on(self.processes, self.processes.get)

    def in_front(self, pid):
        return self.front

    def wait_exit(self, pid, seconds):
        self.waits.append(seconds)
        if self.gone_at is not None:
            seconds = min(seconds, max(0.0, self.gone_at - self.t))
        self.advance(seconds)
        return not self.alive or pid != self.pid

    def single_instance(self, name):
        return True

    def restart(self, exe, log):
        self.restarts.append((self.t, self.used()))
        self.waits_before_restart = list(self.waits)
        log("  (fake restart)")
        self.pid += 1
        self.started = self.t
        self.last_spin = self.t
        self.mem_override = None
        self.log_path.write_bytes(b"")
        self.write("Going FullScreen")
        self.write("Main Menu wheel loaded successfully")
        if self.on_restart:
            self.on_restart(self)
        return self.hyperspin()

    on_restart = None


def _dog(fake, settings=None):
    lines = []
    dog = hw.Watchdog(settings or hw.Settings(), fake, lines.append)
    return dog, lines


def _close_after_first_restart(fake):
    fake.gone_at = fake.t + 60


# ── settings ─────────────────────────────────────────────────────────────────

def test_settings_default_without_a_file_and_from_the_default_text(tmp_path):
    assert hw.read_settings(None) == hw.Settings()
    path = tmp_path / hw.SETTINGS_FILE
    path.write_bytes(hw.DEFAULT_SETTINGS_TEXT.encode("utf-8"))
    assert hw.read_settings(path) == hw.Settings()
    assert b"\r\n" in path.read_bytes() and b"\n" not in path.read_bytes().replace(b"\r\n", b"")


def test_settings_are_read_in_any_case_and_kept_in_range(tmp_path):
    path = tmp_path / "s.ini"
    path.write_text("[hyperspinwatchdog]\nENABLED=0\nRestart=0\nRestartAtPercent=5\n"
                    "ForceAtPercent=3\nMaxCheckMinutes=20\nMinCheckMinutes=45\nQuietMinutes=abc\n"
                    "MinUptimeMinutes=-4\n", encoding="utf-8")
    s = hw.read_settings(path)
    assert not s.enabled and not s.restart
    assert (s.restart_at_percent, s.force_at_percent) == (10.0, 10.0)
    assert (s.max_check_minutes, s.min_check_minutes) == (20.0, 20.0)
    assert s.quiet_minutes == 15.0 and s.min_uptime_minutes == 30.0


# ── HyperSpin.exe's header ───────────────────────────────────────────────────

def test_large_address_aware_changes_only_the_two_bytes(tmp_path):
    exe = _exe(tmp_path / "HyperSpin.exe")
    before = exe.read_bytes()
    header = hw.read_exe_header(exe)
    assert header.is_32bit and not header.large_address_aware and header.offset == 0x96
    assert hw.set_large_address_aware(exe) is True
    after = exe.read_bytes()
    assert [i for i in range(len(before)) if before[i] != after[i]] == [0x96]
    assert after[0x96:0x98] == b"\x2f\x01" and hw.read_exe_header(exe).large_address_aware
    assert hw.set_large_address_aware(exe) is False
    assert hw.set_large_address_aware(exe, on=False) is True and exe.read_bytes() == before


def test_header_of_other_files(tmp_path):
    assert hw.read_exe_header(tmp_path / "missing.exe") is None
    (tmp_path / "text.exe").write_bytes(b"not a program")
    assert hw.read_exe_header(tmp_path / "text.exe") is None
    with pytest.raises(ValueError):
        hw.set_large_address_aware(tmp_path / "text.exe")
    exe64 = _exe(tmp_path / "x64.exe", machine=0x8664)
    with pytest.raises(ValueError, match="not a 32-bit"):
        hw.set_large_address_aware(exe64)


def test_memory_limit():
    assert hw.memory_limit_mb(True, True, True) == 4096
    assert hw.memory_limit_mb(True, True, False) == 2048
    assert hw.memory_limit_mb(True, False, True) == 2048
    assert hw.memory_limit_mb(False, True, False) is None


# ── the schedule ─────────────────────────────────────────────────────────────

def test_growth_skips_the_warmup_and_needs_twenty_minutes():
    started = 0.0
    s = [hw.Sample(5 * 60, 700), hw.Sample(12 * 60, 800), hw.Sample(27 * 60, 830)]
    assert hw.growth_mb_per_hour(s, started) is None          # 15 minutes past the warmup
    s.append(hw.Sample(42 * 60, 860))
    assert hw.growth_mb_per_hour(s, started) == pytest.approx(60 / 0.5)   # 800 → 860 in 30 min


def test_growth_takes_a_sudden_climb_over_the_average():
    s = [hw.Sample(10 * 60, 800), hw.Sample(70 * 60, 830), hw.Sample(80 * 60, 930)]
    assert hw.growth_mb_per_hour(s, 0.0) == pytest.approx(100 * 6)       # the last 10 minutes


def test_next_look_is_half_the_time_left_between_the_limits():
    s = hw.Settings()
    assert hw.next_look_minutes(2000, 135, s) == 30          # hours away
    assert hw.next_look_minutes(90, 135, s) == pytest.approx(20)   # 40 min left
    assert hw.next_look_minutes(10, 135, s) == pytest.approx(10 / 135 * 30)
    assert hw.next_look_minutes(1, 135, s) == 1               # never more often than a minute
    assert hw.next_look_minutes(100, None, s) == pytest.approx(100 / 300 * 30)
    assert hw.next_look_minutes(100, -20, s) == 30            # shrinking


# ── the watchdog ─────────────────────────────────────────────────────────────

def test_looks_every_30_minutes_then_closer_and_restarts_after_an_idle_spin(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), base=900, growth=135)
    fake.on_restart = _close_after_first_restart
    dog, lines = _dog(fake)
    assert dog.run() == 0
    looks = [w for w in fake.waits_before_restart if w > hw.SPIN_POLL]
    assert looks[:29] == [30 * 60] * 29                       # far from the line: every 30 min
    tail = looks[29:]
    assert tail == sorted(tail, reverse=True) and min(looks) == 60   # closer, never under a minute
    assert len(tail) <= 10
    assert len(fake.restarts) == 1
    at, used = fake.restarts[0]
    assert used >= 0.75 * 4096 and used < 0.85 * 4096
    # 3,072 MB at 135 MB/h from 900 MB: about 16 hours.
    assert 15.5 * H < at - (START - H) < 16.5 * H
    text = "\n".join(lines)
    assert "4 GB limit (large-address-aware), restart at 3,072 MB" in text
    assert "restarting HyperSpin right after its next idle spin" in text
    assert "an idle spin just landed" in text and "HyperSpin started again (restart 1)" in text
    assert "next look in 30 min" in text and "growing +135 MB/h" in text
    assert text.splitlines()[-1].endswith("quitting")


def test_without_the_4gb_mark_the_line_is_at_1536_mb(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path, laa=False), base=900, growth=135)
    fake.on_restart = _close_after_first_restart
    dog, lines = _dog(fake)
    dog.run()
    assert 1536 <= fake.restarts[0][1] < 1741
    assert "hyperspin-4gb --apply raises it to 4 GB" in "\n".join(lines)


def test_never_restarts_during_a_game_or_with_hyperspin_behind(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * H)
    fake.mem_override = 3200                                   # past the line …
    fake.game = True                                           # … but a game runs
    dog, _ = _dog(fake)
    dog.attach(fake.hyperspin())
    assert dog.look().action == "spin"
    for _ in range(5):                                        # spins land, but the game runs
        fake.spin()
        dog.hlog.read()
    fake.mem_override = 3600                                   # past the force line
    look = dog.take_look()
    assert dog.plan(look).action == "spin"
    fake.game, fake.front = False, False                       # back at the desktop
    assert dog.plan(dog.take_look()).action == "spin"
    fake.front = True
    assert dog.plan(dog.take_look()).action == "restart"


def test_never_restarts_during_a_game_test(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "home")
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * H)
    fake.mem_override = 3600                                  # past the force line
    dog, _ = _dog(fake)
    dog.attach(fake.hyperspin())
    fake.processes[4000] = 1234.5                             # the test's worker, between two games
    _testrun.set_active(tmp_path / "run", {"pid": 4000, "started": 1234.5})
    assert dog.plan(dog.take_look()).action == "spin"
    spins = iter(range(3))

    def spin_then_the_test_is_killed(pid, seconds, real=fake.wait_exit):
        fake.spin()
        if next(spins) == 2:
            del fake.processes[4000]
        return real(pid, seconds)

    fake.wait_exit = spin_then_the_test_is_killed
    assert dog.wait_for_quiet_moment(hw.Plan("spin", why="test")).action == "restart"
    assert len(fake.waits) == 3


@pytest.mark.parametrize("pointer", [
    '{"run_dir": "x", "worker": {"pid": 4000, "started": 1234.5}}',   # its PID is another program's now
    '{"run_dir": "x", "worker": {"pid": 4001, "started": 1234.5}}',
    "not json",
])
def test_a_game_test_that_died_doesnt_switch_the_watchdog_off(tmp_path, monkeypatch, pointer):
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "home")
    (tmp_path / "home" / "tests").mkdir(parents=True)
    _testrun.active_file().write_text(pointer, encoding="utf-8")
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * H)
    fake.mem_override, fake.processes = 3600, {4000: 9999.0}
    dog, _ = _dog(fake)
    dog.attach(fake.hyperspin())
    assert dog.plan(dog.take_look()).action == "restart"


def test_windows_finds_the_test_run_by_its_workers_pid_and_start(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "home")
    monkeypatch.setattr(_win32, "list_processes", lambda: [_win32.ProcInfo(4000, 1, "spindoctor-cli.exe")])
    monkeypatch.setattr(_win32, "process_start_time", {4000: 1234.5}.get)
    running = hw.WindowsWatchdogOps.test_running
    assert running(None) is False
    _testrun.set_active(tmp_path / "run", {"pid": 4000, "started": 1234.5})
    assert running(None) is True


def test_waiting_for_a_spin_restarts_only_when_free(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * H, idle=False)
    fake.mem_override = 3200
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    fake.game = True

    def spin_then_game_ends():
        fake.spin()                    # a landing while the game runs: not this one
        yield
        fake.game = False
        yield
        fake.spin()                    # the next one counts
        yield

    steps = spin_then_game_ends()
    original = fake.wait_exit

    def wait_exit(pid, seconds):
        next(steps, None)
        return original(pid, seconds)

    fake.wait_exit = wait_exit
    plan = dog.wait_for_quiet_moment(hw.Plan("spin", why="test"))
    assert plan.action == "restart" and "an idle spin just landed" in plan.why
    assert len(fake.waits) == 3


def test_not_in_hyperspins_first_minutes(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * 60)
    fake.mem_override = 3700
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    plan = dog.look()
    assert plan.action == "wait" and plan.seconds == 60
    assert "MinUptimeMinutes" in "\n".join(lines)


def test_restart_0_only_watches(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), base=900, growth=400)
    fake.gone_at = START + 12 * H
    dog, lines = _dog(fake, hw.Settings(restart=False))
    assert dog.run() == 0
    assert fake.restarts == []
    text = "\n".join(lines)
    assert "Restart=0, only watching" in text
    assert "HyperSpin closed after 13 h 00 min, peak" in text


def test_a_dead_screen_is_restarted(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=2 * H, idle=False)
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    fake.advance(6 * 60)
    plan = dog.look()
    assert plan.action == "wait" and plan.seconds == pytest.approx((15 - 6 + 0.5) * 60)
    fake.advance(plan.seconds)
    plan = dog.look()
    assert plan.action == "restart" and "screen has likely died" in plan.why


def test_a_quiet_log_is_no_dead_screen_without_logged_spins(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path, ledblinky="false"), uptime=2 * H, idle=False)
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    fake.advance(H)
    assert dog.look().action == "wait"
    assert "idle spins aren't in its log" in "\n".join(lines)


def test_a_quiet_log_is_no_dead_screen_at_the_desktop_or_in_a_game(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=2 * H, idle=False)
    dog, _ = _dog(fake)
    dog.attach(fake.hyperspin())
    fake.advance(H)
    fake.game = True
    assert dog.look().action == "wait"
    fake.game, fake.front = False, False
    assert dog.look().action == "wait"


def test_stuck_before_a_wheel_is_reported_not_restarted(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=H, idle=False)
    fake.log_path.write_bytes(b"Playing intro video\r\n")
    os.utime(fake.log_path, (fake.t - H, fake.t - H))
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    assert dog.look().action == "wait"
    assert dog.look().action == "wait"
    text = "\n".join(lines)
    assert text.count("hasn't reached a wheel") == 1 and "intro video" in text


def test_games_are_counted_between_looks(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path))
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    dog.look()
    fake.write("Launching Game")
    fake.write("Launching Game")
    dog.look()
    assert "2 game(s) since the last look" in lines[-1]


def test_hyperspin_closing_by_itself_ends_the_watchdog(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path))
    fake.gone_at = START + 45 * 60
    dog, lines = _dog(fake)
    assert dog.run() == 0
    assert fake.restarts == [] and fake.waits[0] == 30 * 60
    assert "HyperSpin closed after 1 h 45 min" in lines[-1]


def test_a_64bit_hyperspin_has_no_limit_to_watch(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), bits=(False, True))
    dog, lines = _dog(fake)
    dog.attach(fake.hyperspin())
    assert dog.look() == hw.Plan("wait", seconds=30 * 60)
    assert "64-bit program" in lines[0]


def test_a_failed_restart_ends_with_1(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * H)
    fake.mem_override = 3700
    fake.restart = lambda exe, log: None
    dog, lines = _dog(fake)
    assert dog.run() == 1
    assert "didn't start again" in lines[-1]


# ── run() ────────────────────────────────────────────────────────────────────

def test_run_switched_off_or_already_running(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path))
    off = tmp_path / "off.ini"
    off.write_text("[HyperSpinWatchdog]\nEnabled=0\n", encoding="utf-8")
    said = []
    assert hw.run(Config(), off, ops=fake, log=lambda line: None, echo=said.append) == 0
    assert "switched off" in said[0] and fake.waits == []
    fake.single_instance = lambda name: False
    assert hw.run(Config(), None, ops=fake, log=lambda line: None, echo=said.append) == 0
    assert "already running" in said[1] and fake.waits == []


def test_self_test_reports_and_restarts_nothing(tmp_path):
    fake = FakeHyperSpin(_hyperspin(tmp_path), uptime=10 * H)
    fake.mem_override = 3700
    said, logged = [], []
    assert hw.run(Config(), None, self_test=True, ops=fake, log=logged.append, echo=said.append) == 0
    text = "\n".join(said)
    assert "32-bit, large-address-aware" in text and "memory limit: 4,096 MB" in text
    assert "would: restart now" in text and "reached the Main Menu wheel" in text
    assert fake.restarts == [] and fake.waits == []
    assert logged[0].startswith("watchdog: ---- self-test")


def test_went_full_screen_needs_the_new_log(tmp_path):
    log = tmp_path / "log.txt"
    log.write_bytes(b"12:00 | Going FullScreen\r\n")
    os.utime(log, (START - 60, START - 60))
    assert not hw.went_full_screen(log, START)
    os.utime(log, (START + 2, START + 2))
    assert hw.went_full_screen(log, START)
    assert not hw.went_full_screen(tmp_path / "missing.txt", START)


# ── installing ───────────────────────────────────────────────────────────────

@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    config_mod.reset_override_cache()
    hs = _hyperspin(tmp_path, laa=False)
    rl = tmp_path / "rocketlauncher"
    script_dir = hs / "Utilities" / "Startup and Exit"
    for d in (tmp_path / "roms", hs / "Databases", script_dir, rl / "Settings"):
        d.mkdir(parents=True)
    settings = hs / "Settings" / "Settings.ini"
    settings.write_bytes(settings.read_bytes()
                         + b"[Startup Program]\r\nExecutable=HyperSpin Startup Script.exe\r\n"
                         + f"Working_Directory={script_dir}\\\r\n".encode("utf-8"))
    (script_dir / "HyperSpin Startup Script.exe").write_bytes(b"MZ")
    ini = script_dir / "HyperSpin Startup Script.ini"
    ini.write_bytes(
        ("[Startup]\r\n"
         "Program_To_Run_Target_1=HyperSearch.exe\r\n"
         f"Program_To_Run_Working_Dir_1={hs}\\Utilities\\HyperSearch\r\n"
         "Program_To_Run_MaxMinHide_1=Hide\r\n"
         "Program_To_Run_Target_2=Wake ROM Drives.ahk\r\n"
         f"Program_To_Run_Working_Dir_2={hs}\\Utilities\r\n"
         "Program_To_Run_MaxMinHide_2=Hide\r\n"
         "[Exit]\r\n"
         "Program_To_Run_Target_1=ExitScript.bat\r\n").encode("utf-8"))
    config_mod.save_config(Config(
        roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield {"hs": hs, "ini": ini, "script_dir": script_dir, "settings": settings,
           "menu": rl / "Modules" / "HyperLaunch" / "Tools" / "spindoctor"}
    config_mod.reset_override_cache()


def _run(*args):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


def test_the_watchdog_is_a_helper_that_starts_with_hyperspin():
    helper = th.find("hyperspin-watchdog")
    assert helper.name == "HyperSpin Watchdog" and helper.startup
    assert helper in th.STARTUP_HELPERS and helper not in th.WHEEL_HELPERS
    body = helper.body()
    assert ('toolkit hyperspin-watchdog --settings "%~dp0HyperSpin Watchdog settings.ini"\r\n'
            in body) and body.endswith("exit\r\n")


def test_install_previews_then_adds_the_entry(cabinet):
    before = cabinet["ini"].read_bytes()
    result = _run("install-tools", "--tool", "hyperspin-watchdog")
    assert result.exit_code == 0, result.output
    # A preview writes nothing: not the helper, its settings or the script.
    assert not cabinet["menu"].exists() or not any(cabinet["menu"].iterdir())
    assert cabinet["ini"].read_bytes() == before
    output = unstyle(result.output)
    assert "Would add [Startup] entry 3" in output
    assert "hyperspin-4gb --apply lets it use 4 GB" in output     # this HyperSpin.exe isn't marked
    assert "another idle tour" not in output
    result = _run("install-tools", "--tool", "hyperspin-watchdog", "--apply")
    assert result.exit_code == 0, result.output
    assert [(e.number, e.target) for e in ss.entries(cabinet["ini"].read_text(encoding="utf-8"))] == [
        (1, "HyperSearch.exe"), (2, "Wake ROM Drives.ahk"), (3, "HyperSpin Watchdog.bat")]
    assert "added [Startup] entry 3" in unstyle(result.output)
    assert sorted(p.name for p in cabinet["menu"].iterdir()) == [
        "HyperSpin Watchdog settings.ini", "HyperSpin Watchdog.bat"]
    assert (cabinet["menu"] / hw.SETTINGS_FILE).read_bytes() == hw.DEFAULT_SETTINGS_TEXT.encode("utf-8")
    assert hw.settings_location(config_mod.load_config()) == (
        cabinet["menu"].resolve() / hw.SETTINGS_FILE)


def test_install_both_startup_helpers_previews_two_entries(cabinet):
    result = _run("install-tools", "--tool", "idle-tour,hyperspin-watchdog")
    assert result.exit_code == 0, result.output
    output = unstyle(result.output)
    assert "Would add [Startup] entry 3" in output and "Would add [Startup] entry 4" in output
    assert not cabinet["menu"].exists() or not any(cabinet["menu"].iterdir())
    result = _run("install-tools", "--tool", "idle-tour,hyperspin-watchdog", "--apply")
    assert result.exit_code == 0, result.output
    names = sorted(p.name for p in cabinet["menu"].iterdir())
    assert "Idle Tour settings.ini" in names and "HyperSpin Watchdog settings.ini" in names
    targets = [e.target for e in ss.entries(cabinet["ini"].read_text(encoding="utf-8"))]
    assert targets[2:] == ["Idle Tour.bat", "HyperSpin Watchdog.bat"]


def test_install_warns_when_idle_spins_arent_logged(cabinet):
    cabinet["settings"].write_bytes(cabinet["settings"].read_bytes().replace(
        b"[LEDBlinky]\r\nActive=true", b"[LEDBlinky]\r\nActive=false"))
    result = CliRunner().invoke(cli, ["install-tools", "--tool", "hyperspin-watchdog"],
                                catch_exceptions=False)
    assert "[LEDBlinky] Active=false" in unstyle(result.output)
    assert "the watchdog sees HyperSpin's idle spins" in unstyle(result.output)


def test_uninstall_removes_the_watchdog_its_settings_and_its_entry(cabinet):
    assert _run("install-tools", "--tool", "hyperspin-watchdog,idle-tour", "--apply").exit_code == 0
    result = _run("uninstall-tools", "--tool", "hyperspin-watchdog", "--apply")
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in cabinet["menu"].iterdir()) == ["Idle Tour settings.ini", "Idle Tour.bat"]
    assert [e.target for e in ss.entries(cabinet["ini"].read_text(encoding="utf-8"))] == [
        "HyperSearch.exe", "Wake ROM Drives.ahk", "Idle Tour.bat"]


# ── toolkit hyperspin-4gb ────────────────────────────────────────────────────

def test_hyperspin_4gb_previews_applies_with_a_backup_and_undoes(cabinet):
    exe = cabinet["hs"] / "HyperSpin.exe"
    before = exe.read_bytes()
    result = _run("toolkit", "hyperspin-4gb")
    assert result.exit_code == 0 and "[DRY RUN]" in result.output and exe.read_bytes() == before
    assert "0x010F → 0x012F" in unstyle(result.output)
    report = {"exe": str(exe), "memory_gb": 2, "can_change": True, "problem": ""}
    assert json.loads(_run("toolkit", "hyperspin-4gb", "--json").output) == report
    result = _run("toolkit", "hyperspin-4gb", "--apply")
    assert result.exit_code == 0, result.output
    assert hw.read_exe_header(exe).large_address_aware
    backups = list(cabinet["hs"].glob("HyperSpin.*.bak"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert "next time HyperSpin starts" in unstyle(result.output)
    again = _run("toolkit", "hyperspin-4gb", "--apply")
    assert "already use 4 GB" in unstyle(again.output)
    assert json.loads(_run("toolkit", "hyperspin-4gb", "--json").output) == dict(report, memory_gb=4)
    off = _run("toolkit", "hyperspin-4gb", "--off", "--apply")
    assert off.exit_code == 0 and exe.read_bytes() == before


def test_hyperspin_4gb_leaves_other_programs_alone(cabinet, tmp_path):
    exe64 = _exe(tmp_path / "HyperSpin64.exe", machine=0x8664)
    result = _run("toolkit", "hyperspin-4gb", "--exe", str(exe64), "--apply")
    assert result.exit_code == 0 and "not a 32-bit program" in unstyle(result.output)
    (tmp_path / "junk.exe").write_bytes(b"junk")
    result = CliRunner().invoke(cli, ["toolkit", "hyperspin-4gb", "--exe", str(tmp_path / "junk.exe")])
    assert result.exit_code == 1 and "Not a Windows program" in result.output

    def report(exe):
        found = json.loads(_run("toolkit", "hyperspin-4gb", "--exe", str(exe), "--json").output)
        return found["memory_gb"], found["can_change"], bool(found["problem"])

    assert report(exe64) == (4, False, False)
    assert report(tmp_path / "junk.exe") == report(tmp_path / "gone.exe") == (None, False, True)


class _RestartProcs:
    """The processes of a real restart: HyperSpin closes when asked, and
    LEDBlinky plays its quit animation for *animation* seconds."""

    def __init__(self, exe, animation):
        self.exe, self.animation = str(exe), animation
        self.running = {"HyperSpin.exe": [100], "LEDBlinky.exe": [101]}
        self.calls = []

    def pids(self, name):
        return list(self.running.get(name, []))

    def image_path(self, pid):
        return self.exe if pid == 100 else r"Z:\NoSuchCabinet\LEDBlinky\LEDBlinky.exe"

    def post_close(self, pids):
        self.running.pop("HyperSpin.exe")

    def wait_exit(self, pids, timeout):
        if pids == self.running.get("LEDBlinky.exe"):
            self.calls.append(("wait for LEDBlinky", timeout))
            if self.animation <= timeout:
                self.running.pop("LEDBlinky.exe")
        return not any(pids == p for p in self.running.values())

    def terminate(self, pid):
        self.calls.append(("end", pid))
        self.running = {n: p for n, p in self.running.items() if p != [pid]}

    def start(self, exe, args=()):
        self.calls.append(("start", exe.replace("\\", "/").rsplit("/", 1)[-1], *args))
        if not args:
            assert "LEDBlinky.exe" not in self.running   # never beside the old one
            self.running["HyperSpin.exe"] = [200]


@pytest.mark.parametrize("animation, ended", [(2.0, False), (25.0, True)])
def test_a_restart_does_not_sit_through_ledblinkys_quit_animation(tmp_path, monkeypatch, animation, ended):
    exe = tmp_path / "HyperSpin.exe"
    exe.write_bytes(b"MZ")
    ops, lines = object.__new__(hw.WindowsWatchdogOps), []
    ops._procs, ops._config = _RestartProcs(exe, animation), None
    monkeypatch.setattr(ops, "hyperspin", lambda: hw.Proc(200, str(exe), 0.0), raising=False)
    monkeypatch.setattr(hw, "went_full_screen", lambda log_txt, since: True)
    assert ops._restart(str(exe), lines.append).pid == 200
    calls = ops._procs.calls
    assert calls[:2] == [("start", "LEDBlinky.exe", "2"), ("wait for LEDBlinky", hw.LEDBLINKY_QUIT_WAIT)]
    assert (("end", 101) in calls) is ended
    assert calls[-1] == ("start", "HyperSpin.exe")
    assert hw.LEDBLINKY_QUIT_WAIT <= 5
    assert any("ended LEDBlinky" in line for line in lines) is ended


@pytest.mark.skipif(sys.platform != "win32", reason="the watchdog runs on Windows only")
def test_toolkit_hyperspin_watchdog_self_test_without_hyperspin(cabinet, monkeypatch):
    monkeypatch.setattr(hw.WindowsWatchdogOps, "hyperspin", lambda self: None)
    result = _run("toolkit", "hyperspin-watchdog", "--self-test")
    assert result.exit_code == 0
    assert "HyperSpin: not running" in result.output
