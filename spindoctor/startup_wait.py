"""Hold a job that starts with the cabinet until HyperSpin's intro has ended.

Four jobs start by themselves around the time HyperSpin does: the Idle Tour
and the HyperSpin Watchdog (from HyperSpin's Startup Script), and the intro
swap and the wheel refresh (Windows logon tasks).  Each loads SpinDoctor's
one-file EXE, which unpacks tens of MB from disk, and HyperSpin's intro video
stutters while that goes on.  A delay counted from the log-on can't avoid it:
intro clips run from seconds to minutes.

So the wait is in the ``.bat`` that starts the job, before SpinDoctor loads: a
short PowerShell command (part of Windows since 7) looks at HyperSpin's
``log.txt`` every two seconds.  HyperSpin writes "Playing intro video" when
the clip starts and nothing more until it ends or is skipped; the next lines
are "Menu Mode is ..." and the main menu loading, with or without an intro.
The minutes count from the time on that line, so a job that starts looking
late doesn't wait longer.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Optional

#: Minutes between the end of the intro and the job, unless set otherwise.
DEFAULT_MINUTES = 2.0
MAX_MINUTES = 1440.0

#: The key in a startup helper's settings file (Idle Tour, HyperSpin Watchdog).
#: Its .bat reads it each time, so changing it needs no reinstall.
SETTING_KEY = "StartAfterIntroMinutes"

#: What install-tools writes about it in those settings files.
SETTING_TEXT = (
    "; Minutes to wait after HyperSpin's intro video ends (or is skipped) before\r\n"
    "; this starts, so loading it doesn't make the video stutter. 0 = as soon as\r\n"
    "; the intro is over. Read each time HyperSpin starts.\r\n"
    f"{SETTING_KEY}={DEFAULT_MINUTES:g}\r\n"
)

#: The wait's exit code for "HyperSpin closed first": a startup helper then ends.
CLOSED = 3

# One line, in double quotes in a .bat: no double quote and no percent sign.
# Written for PowerShell 2 (Windows 7).
#   * No HyperSpin: a startup helper ends after a minute, a logon task runs
#     after 10 (this cabinet doesn't start HyperSpin at log-on).
#   * 32-bit PowerShell (from the 32-bit Startup Script) can't read a 64-bit
#     program's path; WMI can.
#   * The log counts only once this HyperSpin has written to it; until then it
#     is the last session's.
#   * An intro HyperSpin can't get past, or a log that can't be read, doesn't
#     hold the job for ever: 30 minutes.
_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue'; "
    "$ini=$env:SPINDOCTOR_WAIT_INI; $t=$env:SPINDOCTOR_WAIT; "
    f"$m={DEFAULT_MINUTES:g}; "
    "if($ini){$t=''; foreach($l in @(Get-Content -LiteralPath $ini)){"
    f"if($l -match '^\\s*{SETTING_KEY}\\s*=\\s*([0-9]+(\\.[0-9]+)?)\\s*$'){{$t=$matches[1]; break}}}}}}; "
    f"if($t){{$m=[Math]::Min([double]$t,{MAX_MINUTES:g})}}; "
    "$look=10; if($ini){$look=1}; $stop=(Get-Date).AddMinutes($look); $p=$null; "
    "while(!$p -and (Get-Date) -lt $stop){"
    "$p=Get-Process HyperSpin | Sort-Object StartTime | Select-Object -Last 1; "
    "if(!$p){Start-Sleep 2}}; "
    f"if(!$p){{if($ini){{exit {CLOSED}}}; exit 0}}; "
    "$exe=$p.Path; if(!$exe){$exe=(Get-WmiObject Win32_Process -Filter ('ProcessId='+$p.Id)).ExecutablePath}; "
    "$log=$null; if($exe){$log=Join-Path (Split-Path $exe) 'log.txt'}; "
    "$end=$null; $stop=(Get-Date).AddMinutes(30); "
    "while(!$end -and $log -and !$p.HasExited -and (Get-Date) -lt $stop){"
    "if((Get-Item -LiteralPath $log).LastWriteTime -ge $p.StartTime){"
    "foreach($l in @(Get-Content -LiteralPath $log)){"
    "if($l -match 'Menu Mode is|wheel loaded successfully'){"
    "$end=Get-Date; $x=$null; "
    "$x=[datetime]::Parse($l.Split('|')[0],[Globalization.CultureInfo]::InvariantCulture); "
    "if($x -gt $end){$x=$x.AddDays(-1)}; "
    "if($x -and $x -ge $p.StartTime.AddSeconds(-1)){$end=$x}; break}}}; "
    "if(!$end){Start-Sleep 2}}; "
    "if(!$end){$end=Get-Date}; $go=$end.AddMinutes($m); "
    "while((Get-Date) -lt $go -and !($ini -and $p.HasExited)){Start-Sleep 2}; "
    f"if($ini -and $p.HasExited){{exit {CLOSED}}}; exit 0"
)

_RUN = f'start "" /LOW /B /WAIT powershell -NoProfile -NonInteractive -Command "{_SCRIPT}"\r\n'


def check_minutes(value: Optional[float]) -> float:
    """*value* as minutes to wait (the default for ``None``); ``ValueError``
    unless it is from 0 to :data:`MAX_MINUTES`."""
    if value is None:
        return DEFAULT_MINUTES
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= MAX_MINUTES:
        raise ValueError(f"the wait after the intro must be 0 to {MAX_MINUTES:g} minutes")
    return number


def minutes_text(value: float) -> str:
    """*value* as the wait reads it: plain digits, never an exponent."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def task_lines(minutes: Optional[float] = None) -> str:
    """``.bat`` lines that hold a logon task until *minutes* after the intro.

    It runs whatever happens: with no HyperSpin after 10 minutes, or when
    HyperSpin closes first, there is no intro to disturb.
    """
    return (
        "REM Wait until this many minutes after HyperSpin's intro video ends.\r\n"
        "set SPINDOCTOR_WAIT_INI=\r\n"
        f"set SPINDOCTOR_WAIT={minutes_text(check_minutes(minutes))}\r\n"
        f"{_RUN}"
    )


def bat_minutes(bat: Path) -> float:
    """The wait a logon task's *bat* was written with; the default when it
    has none (from before the wait) or can't be read."""
    try:
        text = Path(bat).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return DEFAULT_MINUTES
    found = re.search(r"^set SPINDOCTOR_WAIT=([0-9]+(?:\.[0-9]+)?)\s*$", text, re.MULTILINE)
    return min(float(found.group(1)), MAX_MINUTES) if found else DEFAULT_MINUTES


def helper_lines(settings_file: str) -> str:
    """``.bat`` lines that hold a startup helper until :data:`SETTING_KEY`
    minutes (in *settings_file*, beside the ``.bat``) after the intro, and end
    it if HyperSpin closes first."""
    return (
        f"REM Wait after HyperSpin's intro video ends: {SETTING_KEY} in the settings.\r\n"
        f"set SPINDOCTOR_WAIT_INI=%~dp0{settings_file}\r\n"
        f"{_RUN}"
        f"if %errorlevel%=={CLOSED} exit\r\n"
    )


def set_minutes_text(text: str, section: str, minutes: float) -> str:
    """*text* (a startup helper's settings file) with :data:`SETTING_KEY` set
    in ``[section]``.  Only that value changes; a file from before the setting
    gets it as the section's last line."""
    from .idle_tour import set_settings_text

    return set_settings_text(text, {SETTING_KEY: minutes_text(check_minutes(minutes))},
                             section=section)
