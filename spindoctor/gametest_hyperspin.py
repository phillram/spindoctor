"""HyperSpin itself, for ``spindoctor test --with-hyperspin``.

:func:`start_and_check` opens ``<hyperspin_dir>\\HyperSpin.exe`` and judges its
startup from its ``log.txt``: it must log ``wheel loaded successfully`` within
``test_hyperspin_timeout`` seconds, show no error dialog and not close.  The
intro video is skipped the way a player would, by pressing a key while
HyperSpin's log says ``Playing intro video`` (HyperSpin's own
``[IntroVideo] Stop_On_Keypress=true``); Space, because no HyperSpin control
uses it, so a press that lands as the intro ends does nothing.  :func:`close`
leaves through HyperSpin's exit menu (Esc, then Enter) when
``Settings\\Settings.ini`` says that menu only quits HyperSpin
(:func:`exit_menu_quits`: with ``[Main] Exit_Action=shutdown`` its Yes turns
the PC off).  Otherwise, or when the menu doesn't work, it closes HyperSpin's
window or ends it, then tells LEDBlinky the frontend quit as HyperSpin would
have.

HyperSpin 1.5 logs ``Error intializing joysticks`` (its own spelling) at every
start, right after the intro video, whatever is plugged in: its own joystick
reader doesn't start.  That only matters when HyperSpin reads a joystick
itself, so the line is left out while ``Settings\\Settings.ini`` has
``[P1 Joystick]`` and ``[P2 Joystick]`` ``Enabled=false``
(:func:`joystick_settings`); with either on it stays, with a hint.

HyperSpin reacts to keys sent the way .NET's ``SendKeys`` sends them (down and
up at once, :func:`spindoctor._win32.type_keys`), not to the held raw key
events games get, so this module uses ``platform.type_keys``.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Optional

from .config import Config
from .rocketlauncher import _read_rl_ini

VK_RETURN, VK_ESCAPE, VK_SPACE = 0x0D, 0x1B, 0x20
_LOADED = "wheel loaded successfully"
_INTRO = "playing intro video"
_ERROR_LINE = re.compile(r"error|fail|unable|cannot|could not|not found|missing|exception", re.I)
_JOYSTICK_LINE = re.compile(r"error ini?tiali[sz]ing joysticks", re.I)  # 1.5 writes "intializing"
_JOYSTICKS = ("P1 Joystick", "P2 Joystick")
#: ``[Main]`` of ``Settings\\Settings.ini`` when Esc, then Enter, only quits
#: HyperSpin: leaving is allowed, the exit menu opens on Yes, and Yes exits.
_MENU_QUITS = (("enable_exit", "true"), ("exit_default", "yes"), ("exit_action", "exit"))


def exit_menu_quits(hs_dir: Path) -> bool:
    """True when HyperSpin's exit menu, Esc then Enter, does nothing but quit it.

    ``[Main] Exit_Action`` in ``Settings\\Settings.ini`` decides what the menu's
    Yes does: ``exit`` quits HyperSpin, ``shutdown`` turns the PC off.  With
    ``Enable_Exit=false`` Esc does nothing, so the Enter would open the selected
    wheel; with ``Exit_Default=no`` the menu opens on No.  So it needs
    ``Enable_Exit=true``, ``Exit_Default=yes`` and ``Exit_Action=exit`` (any
    case): any other or missing value is False, and the caller closes
    HyperSpin from outside instead.
    """
    main = _read_rl_ini(hs_dir / "Settings" / "Settings.ini").get("main", {})
    return all(main.get(key, "").strip().lower() == value for key, value in _MENU_QUITS)


def joystick_settings(hs_dir: Path) -> dict[str, str]:
    """``Enabled=`` of HyperSpin's own joystick reading, ``[P1 Joystick]`` and
    ``[P2 Joystick]`` in ``Settings\\Settings.ini``, lower-cased; ``""`` when
    the section or key isn't there."""
    ini = _read_rl_ini(hs_dir / "Settings" / "Settings.ini")
    return {name: ini.get(name.lower(), {}).get("enabled", "").strip().lower() for name in _JOYSTICKS}


def _joystick_hint(joysticks: dict[str, str]) -> str:
    on = [f"[{name}]" for name, enabled in joysticks.items() if enabled == "true"]
    if not on:
        return ""
    return (f"'Error intializing joysticks' means HyperSpin's own joystick reader didn't start, "
            f"so the {' and '.join(on)} controls in its Settings.ini won't work")


def hyperspin_pid(platform) -> int:
    """The running HyperSpin's PID, 0 when it isn't running."""
    return next((p.pid for p in platform.list_processes() if p.name.lower() == "hyperspin.exe"), 0)


def _main_window(platform, pid: int):
    wins = [w for w in platform.list_windows() if w.pid == pid]
    return max(wins, key=lambda w: w.width * w.height) if wins else None


def _type_into(platform, pid: int, vks: list[int]) -> bool:
    """Send *vks* to HyperSpin; False when its window couldn't be brought to the front."""
    if platform.foreground_pid() != pid:
        win = _main_window(platform, pid)
        if win is not None:
            platform.bring_to_front(win.hwnd)
            platform.sleep(0.3)
    if platform.foreground_pid() != pid:
        return False
    platform.type_keys(vks)
    return True


def _wait_gone(platform, pid: int, timeout: float) -> bool:
    end = platform.now() + timeout
    while any(p.pid == pid for p in platform.list_processes()):
        if platform.now() >= end:
            return False
        platform.sleep(0.5)
    return True


def _screenshot(platform, run_dir: Path, width: int) -> str:
    from .gametest import encode_image

    try:
        shot = platform.capture(width)
    except OSError:
        return ""
    if shot is None:
        return ""
    data, ext = encode_image(shot.thumb_width, shot.thumb_height, shot.thumb)
    rel = f"screenshots/HyperSpin.{ext}"
    try:
        (run_dir / "screenshots").mkdir(parents=True, exist_ok=True)
        (run_dir / rel).write_bytes(data)
    except OSError:
        return ""
    return rel


def start_and_check(config: Config, settings, platform, run_dir: Path, journal,
                    play_intro: bool = False,
                    stop_requested: Callable[[], bool] = lambda: False) -> Optional[dict]:
    """Open HyperSpin and judge its startup (the tester's ``Invoke-HyperSpinCheck``).

    Returns ``{"status", "reason", "details", "screenshot", "seconds"}``, or
    None when *stop_requested* ended it: HyperSpin is then closed again.  The
    journal's ``hyperspin`` entry names the process while it runs, so a
    killed run's :func:`spindoctor.gametest.recover` can close it."""
    from .gametest import FAIL, PASS, WARN, read_log

    res = {"status": PASS, "reason": "", "details": [], "screenshot": "", "seconds": 0}
    if hyperspin_pid(platform):
        res["reason"] = "HyperSpin was already open, so its startup was not tested"
        return res
    hs_dir = Path(config.hyperspin_dir)
    log = hs_dir / "log.txt"
    skip = settings.skip_intro and not play_intro
    t0 = platform.now()
    journal.data["hyperspin"] = {"name": "HyperSpin.exe", "pid": 0, "started": None,
                                 "launch_at": t0, "started_by_us": True}
    journal.save()
    try:
        proc = platform.start([str(hs_dir / "HyperSpin.exe")], str(hs_dir))
    except OSError as exc:
        journal.data["hyperspin"] = {}
        journal.save()
        res.update(status=FAIL, reason=f"Couldn't start HyperSpin: {exc}")
        return res
    journal.data["hyperspin"].update(pid=proc.pid, started=platform.start_time(proc.pid))
    journal.save()

    loaded = False
    loaded_at = last_press = intro_seen = None
    popup = ""
    presses = 0
    deadline = t0 + settings.hyperspin_timeout
    while platform.now() < deadline:
        platform.sleep(1)
        if proc.poll() is not None:
            break
        if stop_requested():
            platform.terminate(proc.pid)
            journal.data["hyperspin"] = {}
            journal.save()
            return None
        popup = next((w.title for w in platform.list_windows()
                      if w.pid == proc.pid and w.cls == "#32770"), "")
        if popup:
            break
        text = read_log(log, since=t0)
        if _LOADED in text.lower():
            loaded, loaded_at = True, platform.now()
            break
        lines = text.rstrip().splitlines()
        if skip and lines and _INTRO in lines[-1].lower():
            now = platform.now()
            if intro_seen is None:
                intro_seen = now
            if presses < 5 and now >= intro_seen + 2 + 3 * presses:  # the video needs a moment to start
                presses += 1
                if _type_into(platform, proc.pid, [VK_SPACE]):
                    last_press = platform.now()
    res["seconds"] = seconds = int(platform.now() - t0)
    note = ""
    if intro_seen is not None:
        if loaded and last_press is not None and loaded_at - last_press <= 6:
            note = " (intro video skipped)"
        elif last_press is not None:
            note = " (HyperSpin ignored the key press meant to skip its intro video)"
        elif presses:
            note = " (the intro video wasn't skipped: HyperSpin's window couldn't be brought to the front)"

    if loaded:
        platform.sleep(3)  # let the Main Menu settle before the screenshot
    text = read_log(log, since=t0)
    if text:
        try:
            (run_dir / "HyperSpin log.txt").write_text(text, encoding="utf-8")
        except OSError:
            pass
    ignore = [i.lower() for i in settings.ignore_hyperspin_log]
    joysticks = joystick_settings(hs_dir)
    joysticks_off = all(enabled == "false" for enabled in joysticks.values())
    res["details"] = [line.strip() for line in text.splitlines()
                      if _ERROR_LINE.search(line) and not any(i in line.lower() for i in ignore)
                      and not (joysticks_off and _JOYSTICK_LINE.search(line))]
    hint = ""

    if proc.poll() is not None:
        res.update(status=FAIL, reason=f"HyperSpin closed by itself {seconds} seconds after opening")
        journal.data["hyperspin"] = {}
    elif popup or not loaded:
        res["status"] = FAIL
        res["reason"] = (f"HyperSpin showed a pop-up: '{popup}'" if popup else
                         f"HyperSpin didn't finish loading the Main Menu within "
                         f"{settings.hyperspin_timeout} seconds")
        res["screenshot"] = _screenshot(platform, run_dir, settings.screenshot_width)
        platform.terminate(proc.pid)
        journal.data["hyperspin"] = {}
    else:
        res["screenshot"] = _screenshot(platform, run_dir, settings.screenshot_width)
        res["reason"] = f"HyperSpin opened and loaded the Main Menu in {seconds} seconds"
        if res["details"]:
            res["status"] = WARN
            res["reason"] += f", but its log has {len(res['details'])} error line(s)"
            if any(_JOYSTICK_LINE.search(line) for line in res["details"]):
                hint = _joystick_hint(joysticks)
    journal.save()
    res["reason"] += note
    if hint:
        res["reason"] += f". {hint}"
    return res


def close(config: Config, platform, entry: Optional[dict] = None) -> str:
    """Close HyperSpin (the tester's ``Stop-HyperSpin``): its exit menu (Esc,
    then Enter once the menu has animated in) when :func:`exit_menu_quits`,
    else close its window, else end it.  When the menu might do more than quit
    (``Exit_Action=shutdown`` turns the PC off), no key is sent: closing the
    window doesn't run HyperSpin's own exit steps.  Returns how: ``exit menu``,
    ``window``, ``killed`` or ``gone``."""
    pid = (entry or {}).get("pid") or hyperspin_pid(platform)
    if not pid or not any(p.pid == pid for p in platform.list_processes()):
        return "gone"
    win = _main_window(platform, pid)
    use_menu = exit_menu_quits(Path(config.hyperspin_dir))
    if use_menu and platform.foreground_pid() != pid and win is not None:
        platform.bring_to_front(win.hwnd)
        platform.sleep(0.7)
    if use_menu and platform.foreground_pid() == pid:
        platform.type_keys([VK_ESCAPE])
        platform.sleep(3.5)  # the menu ignores Enter while it is still animating in
        if platform.foreground_pid() == pid:
            platform.type_keys([VK_RETURN])
        if _wait_gone(platform, pid, 20):
            return "exit menu"
    how = "window"
    if win is not None:
        platform.close_window(win.hwnd)
    if not _wait_gone(platform, pid, 10):
        platform.terminate(pid)
        _wait_gone(platform, pid, 5)
        how = "killed"
    _tell_ledblinky(config, platform)
    return how


def _tell_ledblinky(config: Config, platform) -> None:
    """HyperSpin didn't run its own exit steps: tell LEDBlinky the frontend
    quit (``LEDBlinky.exe 2``), as HyperSpin's ``[LEDBlinky]`` settings would."""
    hs_dir = Path(config.hyperspin_dir)
    section = _read_rl_ini(hs_dir / "Settings" / "Settings.ini").get("ledblinky", {})
    if section.get("active", "").strip().lower() != "true":
        return
    folder = Path(section.get("path", "").strip().strip('"'))
    if not folder.is_absolute():
        folder = hs_dir / folder
    exe = folder / "LEDBlinky.exe"
    if exe.is_file():
        try:
            platform.start([str(exe), "2"], str(folder))
        except OSError:
            pass
