"""SpinDoctor GUI — Tkinter front-end for the CLI.

A double-clickable launcher for cabinet owners who don't want to drop into
``cmd.exe``. Wraps the most common SpinDoctor operations behind tabs and
forms, and runs the CLI in isolated background worker processes
so output streams into the window without blocking the UI.

The GUI deliberately does not duplicate command logic — it just builds an
argv and re-launches its own frozen executable in command-worker mode.
Source installs use the installed CLI or Python modules. Two side benefits:

* The frozen GUI includes its workers, dependencies and media in one file.
* Behavior stays identical to the CLI, so a bug fix in either surface
  never has to be ported to the other.

Run via:

    spindoctor-gui                 # console-script entry point
    python -m spindoctor.gui       # module form
    spindoctor.exe                 # frozen Windows GUI binary
"""
from __future__ import annotations

import atexit
import difflib
import os
import queue
import random
import re
import shutil
import functools
import json
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, Iterable, Optional, Sequence

from . import __app_name__, __version__
from ._wheels import DEFAULT_SYNTHETIC_NAMES
from .config import (
    CONFIG_DIR, CONFIG_FILE, FILE_SETTINGS, REQUIRED_FOLDERS, Config, get_systems, load_config, save_config,
)
from .database import game_sort_key, load_database
from .gui_parts import Fold, LoginTask, Table, day_and_time, menu_button
from .pc_setup import PcSetup, scan_wheel
from .rocketlauncher import list_exe_candidates
from ._findings import read_back
from ._utils import format_bytes as _format_bytes_util, free_bytes, numbered_path_key, unique_path
from ._runtime import (
    TOOL_MODULES, WORKER_FLAG, dispatch_worker, ensure_worker_stdio, remember_exe,
    frozen_tool_command, stop_worker,
)


# ─── Subprocess plumbing (importable without Tk) ──────────────────────────────

# CREATE_NO_WINDOW (Windows-only) keeps subprocess invocations from popping a
# second cmd window when the GUI shells out — without it, every Run click
# briefly flashes a console window on top of the GUI.
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# Bound both queued and retained output, including commands with no newlines.
_OUTPUT_CHUNK_CHARS = 8192
_OUTPUT_QUEUE_ITEMS = 256
_RUN_OUTPUT_CHARS = 256 * 1024
_RUN_OUTPUT_FRAGMENTS = 4096
_WIDGET_OUTPUT_CHARS = 1024 * 1024
_WIDGET_OUTPUT_LINES = 10000
# Tk lays out a line as a whole: one of 100,000 characters froze the window for seconds.
_WIDGET_LINE_CHARS = 2000
_OUTPUT_TRUNCATED = "[Earlier output truncated]\n"
_MIDDLE_LEFT_OUT = "\n[... The middle of this long output is left out here. Save selected writes all of it. ...]\n"

# Map "console script name" → "module to run with -m" for dev installs where
# the frozen exes don't exist. Mirrors [project.scripts] in pyproject.toml.
_DEV_MODULE_MAP = TOOL_MODULES


class CliNotFoundError(RuntimeError):
    """Compatibility exception for callers that report CLI launch failures."""


def resolve_cli_command(name: str) -> list[str]:
    """Return the argv prefix that invokes the named SpinDoctor binary.

    *name* is one of the keys in :data:`_DEV_MODULE_MAP` (``"spindoctor"``,
    ``"spindoctor-fav"``, ``"spindoctor-recent"``, ``"spindoctor-stats"``).

    Resolution order:

    1. **Frozen GUI** — this same executable in embedded-worker mode.
       No sibling executables, PATH entries or Python install are needed.
    2. **PATH lookup** — for users who installed the binaries via a package
       manager or symlinked them somewhere on ``PATH``, as long as the one
       found is this GUI's own version (:func:`_path_binary_matches`).
       Another install's ``spindoctor`` left on ``PATH`` (another release's EXE
       folder, say) would run other code, without the commands this GUI's
       buttons call.
    3. **Dev install** — fall back to ``sys.executable -m <module>``: the
       code this GUI runs, so ``pip install -e .`` checkouts work without
       first running the build.
    """
    if name not in _DEV_MODULE_MAP:
        raise ValueError(f"Unknown SpinDoctor binary: {name!r}")

    if getattr(sys, "frozen", False):
        return frozen_tool_command(name)

    on_path = shutil.which(name)
    if on_path and _path_binary_matches(on_path):
        return [on_path]
    return [sys.executable, "-m", _DEV_MODULE_MAP[name]]


@functools.lru_cache(maxsize=16)
def _path_binary_matches(path: str) -> bool:
    """Whether the program at *path* reports this GUI's version.  Asked once
    per program and GUI session; one that can't say (an old build without
    ``--version``) doesn't match."""
    try:
        proc = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=15, creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    match = _CLI_VERSION_RE.search(f"{proc.stdout or ''}\n{proc.stderr or ''}")
    return bool(match) and match.group(1) == __version__


_CLI_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


def probe_cli_version(name: str) -> Optional[str]:
    """Return the ``X.Y.Z`` version reported by the resolved *name* binary.

    Runs ``<binary> --version`` (added to every wheel-builder exe) and pulls
    the first semantic-version string out of its output. Returns ``None`` when
    the binary can't be resolved, doesn't understand ``--version`` (an older
    build that predates the flag), times out, or prints nothing parseable —
    each of which is itself evidence the exe is stale, so callers treat
    ``None`` the same as a mismatch.

    Frozen workers are embedded and always match this GUI. Source installs
    still probe their separately installed commands before refreshing.
    """
    if getattr(sys, "frozen", False):
        return __version__ if name in TOOL_MODULES else None
    try:
        argv = resolve_cli_command(name) + ["--version"]
    except (CliNotFoundError, ValueError):
        return None
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = _CLI_VERSION_RE.search(f"{proc.stdout or ''}\n{proc.stderr or ''}")
    return match.group(1) if match else None


# ─── Dark-mode palette (module-level so tests can reach in too) ───────────────
#
# Hand-picked from the VS Code Dark+ ecosystem so the colors have already
# been validated for readability and color-blind contrast. Apply with
# :func:`_SpinDoctorGUI._apply_dark_theme`. There is no light-mode toggle —
# everywhere that previously hard-coded "#444" / "#666" / "#888" / "gray"
# for dimmed text is now redirected at ``_FG_DIM`` / ``_FG_DIMMER`` so the
# values stay readable against the dark background.

_DARK_BG          = "#1e1e1e"  # primary window background
_DARK_BG_RAISE    = "#252526"  # raised panels (LabelFrame, status bar, tab strip)
_DARK_BG_INPUT    = "#2d2d30"  # Entry, Combobox, Text, Listbox
_DARK_BG_BUTTON   = "#3a3a3c"  # ttk.Button face
_DARK_BG_ACTIVE   = "#505052"  # hover / pressed
_DARK_BG_SELECT   = "#094771"  # selection highlight (VS Code blue)
_DARK_FG          = "#dcdcdc"  # primary text
_FG_DIM           = "#aaaaaa"  # subdued text (replaces #444 / #666 on light)
_FG_DIMMER        = "#969696"  # secondary text: >=4.5:1 on all three dark surfaces
_DARK_BORDER      = "#3c3c3c"
_DARK_ACCENT      = "#007acc"  # focus ring / progress bar / hyperlink-ish

# The LEDBlinky page's choices that aren't a color or a file. "No change" leaves
# the setting out of the command, unlike the values LEDBlinky itself has a
# meaning for, which are shown by these names.
_LED_NO_CHANGE = "No change"
_LED_OFF, _LED_ON = "Off", "On"
_LWA_NAMES = {"": "None", "<Random>": "Random", "<Random Montage>": "Random montage",
              "<Audio Animation>": "Follow the sound"}

# Scrollbar thumb (the draggable rectangle) needs noticeably more contrast
# against the trough than the regular button face — picked by eye so the
# thumb reads as "obviously the grabby part" without yelling.
_DARK_SCROLL_THUMB        = "#6a6a6e"  # rests well above _DARK_BG_RAISE trough
_DARK_SCROLL_THUMB_ACTIVE = "#8a8a8e"  # hover / pressed
_APPLY_ON_BG        = "#b34700"  # Apply switch while changes will be written
_APPLY_ON_BG_ACTIVE = "#cc5a10"
_APPLY_ON_HINT_FG   = "#ffb070"
_PREVIEW_FG         = "#8fd18f"  # Apply switch while in safe preview mode
_MAIN_BG            = "#0e639c"  # a section's main button
_MAIN_BG_ACTIVE     = "#1a78b8"

# Unscaled ``tk scaling`` per screen, read before SpinDoctor first changes it.
_DISPLAY_TK_SCALING: dict[str, float] = {}

# Per-section system variables that follow the sidebar's System picker,
# with the refresher a manual pick in that section's dropdown would fire.
_SYSTEM_FOLLOWERS: tuple[tuple[str, str], ...] = (
    ("_system_var", ""),
    ("_meta_system_var", ""),
    ("_verify_system_var", ""),
    ("_inspect_system_var", "_refresh_inspect_games"),
    ("_fav_system_var", "_refresh_fav_games"),
    ("_games_system_var", "_on_games_system_change"),
    ("_ovr_system_var", "_follow_sidebar_system"),
    ("_curate_system_var", ""),
    ("_ignore_system_var", "_refresh_ignore_games"),
    ("_lg_system_var", ""),
    ("_test_system_var", "_refresh_test_genres"),
    ("_gm_system_var", "_gm_system_changed"),
    ("_custom_system_var", "_custom_system_changed"),
    ("_uc_system_var", "_refresh_unify_games"),
)
# Each game dropdown with its system: (system var, dropdown, game var, whether
# an empty box is safe, fields typed for that game). Where an empty box isn't
# safe, no game means every game.
_GAME_PICKERS: tuple[tuple[str, str, str, bool, tuple[str, ...]], ...] = (
    ("_fav_system_var", "_fav_rom_combo", "_fav_rom_var", True, ()),
    ("_inspect_system_var", "_inspect_rom_combo", "_inspect_rom_var", True, ()),
    ("_ignore_system_var", "_ignore_game_combo", "_ignore_game_var", True, ()),
    ("_meta_system_var", "_meta_game_combo", "_meta_game_var", False, ()),
    ("_uc_system_var", "_uc_game_combo", "_uc_game_var", False, ()),
    ("_gm_system_var", "_gm_games_combo", "_gm_games_var", False, ()),
)
# Pages that do nothing with the system picked in the sidebar.
_PAGES_WITHOUT_SYSTEM = frozenset({
    "Setup", "Intro Video", "Backup & Restore", "Migration", "History", "Cabinet Tools",
})
# One-line description shown under each page's title.
_PAGE_SUMMARIES = {
    "Setup": "Tell SpinDoctor where everything is.",
    "Diagnostics": "Check for problems without changing your library. Reports and caches may be saved.",
    "Systems": "Add, sort, and organize the systems on the HyperSpin main menu.",
    "Games": "Order, rename, and fix the games in one system.",
    "Metadata & Media": "Get missing info and artwork.",
    "Maintenance": "Remove extra copies, and free up space.",
    "Custom Wheels": "Favorites, Recently Played, and Most Played.",
    "Cabinet Tools": "Helper programs that run on the cabinet.",
    "Intro Video": "Choose what HyperSpin plays when it starts.",
    "LEDBlinky": "Button colors and light animations.",
    "Lightgun": "Find your light gun software, and set up systems to start DemulShooter.",
    "Test games": "Launch games through RocketLauncher, one after another, and see which ones break.",
    "Generate Media": "Make pictures and videos for games that have none.",
    "Backup & Restore": "Copy your setup, and put it back.",
    "Migration": "Move your library to another drive, or fix the paths after you moved it yourself.",
    "Console": "Do anything SpinDoctor can do, including what has no button.",
    "History": "Every command run this session, with its full output.",
}

# Sidebar pages follow notebook order, so Ctrl+1..9 keep pointing at the
# same pages.  The last page is saved by name (gui_last_active_page).
_SIDEBAR_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Get started", ("Setup", "Diagnostics")),
    ("Library", ("Systems", "Games", "Metadata & Media", "Maintenance")),
    ("Wheels & cabinet", ("Custom Wheels", "Cabinet Tools", "Intro Video", "LEDBlinky", "Lightgun",
                          "Test games", "Generate Media")),
    ("Backup & move", ("Backup & Restore", "Migration")),
    ("Advanced", ("History", "Console")),
)

# Suffix appended to system names in all dropdowns when the system exists on
# disk (roms_dir / databases_dir) but is absent from Main Menu.xml.  The GUI
# strips this suffix before passing the name to any CLI command so it never
# appears in file paths or output.
_NOT_IN_WHEEL_SUFFIX = " (Not in wheel)"
# The "whole system" entry of the LEDBlinky page's Game box.
_UC_EVERY_GAME = "(every game)"

# The Test games page: the genre box's "no genre", the words for --cleanup, and
# each result in words with its row color.
_ANY_GENRE = "Any"
_TEST_CLEANUPS = {"report": "List them in the report", "remove": "Back them up and remove them",
                  "off": "Don't look for them"}
_TEST_RESULTS = {"FAIL": ("Failed", "bad"), "WARN": ("Warning", "warn"), "PASS": ("Passed", "ok"),
                 "SKIPPED": ("Skipped", "dim")}

# The Generate Media page: what it makes, its main button for each with Apply
# changes off and on, and the words for record --crop.
_GM_KINDS = (("wheels", "Wheel pictures"), ("videos", "Videos"), ("screenshots", "Screenshots"),
             ("menu", "Main Menu logo and video"), ("launch", "Launch screens"), ("placeholders", "Placeholders"))
_GM_MAKES = {
    "wheels": ("Show wheel pictures", "Make wheel pictures"),
    "videos": ("Show games to record", "Record videos…"),
    "screenshots": ("Show games to open", "Take screenshots…"),
    "logo": ("Show Main Menu logo", "Make Main Menu logo"),
    "video": ("Show Main Menu video clips", "Make Main Menu video"),
    "launch": ("Show launch screens", "Make launch screens"),
    "placeholders": ("Show placeholders", "Make placeholders"),
}
_GM_CROPS = {"auto": "Cut off black bars", "4:3": "Middle 4:3 part", "full": "Everything"}

# ─── UI scale helpers (module-level for test access) ──────────────────────────

# Hard clamp for `ui_scale`. Below 0.6 the UI is unreadable; above 2.0 the
# layout starts overflowing minsize on most cabinet displays.
UI_SCALE_MIN = 0.6
UI_SCALE_MAX = 2.0
UI_SCALE_PRESETS: tuple[float, ...] = (0.8, 0.9, 1.0, 1.1, 1.25, 1.5)


def _clamp_ui_scale(value: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 1.0
    return max(UI_SCALE_MIN, min(UI_SCALE_MAX, round(f, 2)))


# Matches Tk's "WIDTHxHEIGHT" or "WIDTHxHEIGHT+X+Y" / "...-X-Y" geometry
# string form. Used to validate persisted geometry before handing it
# back to Tk on the next launch — a malformed string would raise
# `TclError` and break the splash, so we'd rather drop the saved value
# and use the scaled default.
_GEOMETRY_RE = re.compile(
    r"^\d{2,5}x\d{2,5}([+-]-?\d{1,5}[+-]-?\d{1,5})?$"
)


def _is_plausible_geometry(s: str) -> bool:
    """True iff *s* looks like a Tk geometry string we'd be safe to apply."""
    return bool(_GEOMETRY_RE.match(s or ""))


def _enable_windows_dpi_awareness() -> None:
    """Tell Windows this process draws at the monitor's real resolution.

    Without it, Windows renders the window at 96 DPI and stretches the
    bitmap to the display's scaling (150 %, 200 % on 4K panels), which
    makes all text blurry. Must run before the first Tk window exists;
    calling it again later is harmless. "System aware" (1) rather than
    per-monitor, because Tk 8.6 doesn't re-layout when moved between
    monitors. Windows 7/8.0 lack shcore, so fall back to the older
    user32 call there.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            return
        except (AttributeError, OSError):
            pass
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001 - cosmetic; never block startup
        pass


def _rescale_geometry(geom: str, factor: float) -> str:
    """Scale every number in a Tk geometry string (``WxH+X+Y``) by *factor*.

    Used when a saved window size was recorded at a different DPI scale
    (for example, before SpinDoctor was DPI-aware, when sizes were in
    96-DPI logical pixels).
    """
    if abs(factor - 1.0) < 0.01:
        return geom
    return re.sub(r"\d+", lambda m: str(int(round(int(m.group()) * factor))), geom)


def _is_maximized(root) -> bool:
    """Return True when *root* is currently maximized (cross-platform)."""
    try:
        if sys.platform == "win32":
            return root.state() == "zoomed"
        return bool(root.wm_attributes("-zoomed"))
    except Exception:  # noqa: BLE001
        return False


def _set_maximized(root) -> None:
    """Maximize *root* in a cross-platform way."""
    try:
        if sys.platform == "win32":
            root.state("zoomed")
        else:
            root.wm_attributes("-zoomed", True)
    except Exception:  # noqa: BLE001
        pass


# Named Tk fonts whose sizes we scale alongside `ui_scale`. Keeping the
# list central means any widget that uses a non-default font (e.g. the
# bold headings) opts into scaling just by referencing the right name.
_SCALED_FONT_NAMES: tuple[str, ...] = (
    "TkDefaultFont",
    "TkTextFont",
    "TkFixedFont",
    "TkMenuFont",
    "TkHeadingFont",
    "TkSmallCaptionFont",
    "TkCaptionFont",
    "TkTooltipFont",
    "TkIconFont",
)


# ─── Tk context-menu helper (module-level so smoke tests can call it) ─────────

def _attach_context_menu(widget, tk_mod) -> None:
    """Attach a Cut/Copy/Paste/Select-All right-click context menu.

    Behavior rules:

    * Read-only ``Text`` widgets (``state="disabled"``) and password
      ``Entry`` widgets (``show="*"``) get a stripped-down menu — no
      Cut/Paste for read-only, no Copy/Cut for masked fields (so the
      mask can't be trivially bypassed via right-click).
    * A widget's ``_spindoctor_menu_extra``, ``(label, command)`` pairs, come
      first.
    * Binds both ``<Button-3>`` (Linux/Windows + modern macOS) and
      ``<Button-2>`` (legacy macOS / some trackpad configs).
    * Idempotent: tagging widgets we've already handled with a custom
      attribute keeps the tree walker from double-binding.
    """
    if getattr(widget, "_spindoctor_ctxmenu_attached", False):
        return

    def _post(event):
        # Build the menu lazily so widget state (show=, state=) is read
        # at popup time rather than at attach time — that way the
        # "Show passwords" tick's `entry.config(show="")` immediately enables
        # Copy without the entry having to be re-attached.
        try:
            cls = type(widget).__name__
        except Exception:  # noqa: BLE001
            cls = ""

        # A dropdown you can type in, such as Console's, edits like a text field.
        is_entry = cls in ("Entry", "TEntry", "Combobox")
        is_text = cls in ("Text", "ScrolledText")
        try:
            state = str(widget.cget("state"))
        except tk_mod.TclError:
            state = "normal"
        editable = state not in ("disabled", "readonly")
        masked = bool(is_entry and cls != "Combobox" and widget.cget("show"))

        menu = tk_mod.Menu(widget, tearoff=0)
        for label, command in getattr(widget, "_spindoctor_menu_extra", ()):
            menu.add_command(label=label, command=command)
        if menu.index("end") is not None:
            menu.add_separator()
        if editable and not masked:
            menu.add_command(
                label="Cut",
                command=lambda: widget.event_generate("<<Cut>>"),
            )
        if not masked:
            menu.add_command(
                label="Copy",
                command=lambda: widget.event_generate("<<Copy>>"),
            )
        if editable:
            menu.add_command(
                label="Paste",
                command=lambda: widget.event_generate("<<Paste>>"),
            )
        if menu.index("end") is not None:
            menu.add_separator()
        menu.add_command(
            label="Select all",
            command=lambda: _select_all(widget, is_entry=is_entry, is_text=is_text),
        )
        try:
            widget.focus_set()
        except tk_mod.TclError:
            pass
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # Button-3 covers Win/Linux/modern macOS; Button-2 catches legacy mac.
    widget.bind("<Button-3>", _post, add="+")
    widget.bind("<Button-2>", _post, add="+")
    # macOS sometimes reports right-click as Control-Button-1.
    widget.bind("<Control-Button-1>", _post, add="+")
    widget._spindoctor_ctxmenu_attached = True  # type: ignore[attr-defined]


def _select_all(widget, *, is_entry: bool, is_text: bool) -> None:
    """Best-effort 'Select All' that works for both Entry and Text."""
    try:
        if is_entry:
            widget.select_range(0, "end")
            widget.icursor("end")
        elif is_text:
            widget.tag_add("sel", "1.0", "end-1c")
        else:
            widget.event_generate("<<SelectAll>>")
    except Exception:  # noqa: BLE001
        pass


def _attach_tooltip(widget, text: str, tk_mod) -> None:
    """Show *text* in a floating Label while the cursor hovers over *widget*.

    Implemented with a single hidden ``Toplevel`` per attachment, shown
    on ``<Enter>`` (after a 500 ms grace period so cursors merely
    passing through don't flash) and destroyed on ``<Leave>`` or
    ``<ButtonPress>``. No third-party tooltip library — the cabinet
    target ships a frozen exe and every extra dependency bloats the
    install.
    """
    if not text:
        return
    state = {"tip": None, "after_id": None}

    def _show(_event=None):
        if state["tip"] is not None:
            return
        try:
            x = widget.winfo_rootx() + 20
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            tip = tk_mod.Toplevel(widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(f"+{x}+{y}")
            # Match the dark palette without importing the color
            # constants — the literals here mirror _DARK_BG_RAISE +
            # _DARK_FG so the tooltip blends with the rest of the UI.
            lbl = tk_mod.Label(
                tip, text=text, justify="left",
                background="#2d2d30", foreground="#dcdcdc",
                relief="solid", borderwidth=1,
                padx=6, pady=3,
                # 360 px at 96 DPI; tk scaling is pixels per point (96/72).
                wraplength=int(360 * max(1.0, float(tip.tk.call("tk", "scaling")) * 72 / 96)),
            )
            lbl.pack()
            state["tip"] = tip
        except Exception:  # noqa: BLE001 - never block UI on tooltip failure
            state["tip"] = None

    def _schedule(event=None):
        # 500 ms feels right — long enough that drive-by hover doesn't
        # flicker, short enough that an intentional pause produces help
        # before the user gives up.
        _cancel()
        try:
            state["after_id"] = widget.after(500, _show)
        except Exception:  # noqa: BLE001
            state["after_id"] = None

    def _cancel(_event=None):
        aid = state["after_id"]
        if aid is not None:
            try:
                widget.after_cancel(aid)
            except Exception:  # noqa: BLE001
                pass
            state["after_id"] = None

    def _hide(_event=None):
        _cancel()
        tip = state["tip"]
        if tip is not None:
            try:
                tip.destroy()
            except Exception:  # noqa: BLE001
                pass
            state["tip"] = None

    widget.bind("<Enter>", _schedule, add="+")
    widget.bind("<Leave>", _hide, add="+")
    widget.bind("<ButtonPress>", _hide, add="+")


def _walk_attach_context_menus(root_widget, tk_mod) -> None:
    """Recursively attach the context menu to every descendant that takes text.

    Called once after the whole window is built; future-proofs new
    fields because nothing has to be wired up at construction time.
    """
    try:
        cls = type(root_widget).__name__
    except Exception:  # noqa: BLE001
        cls = ""
    if cls in ("Entry", "TEntry", "Text", "ScrolledText") or (
            cls == "Combobox" and str(root_widget.cget("state")) != "readonly"):
        _attach_context_menu(root_widget, tk_mod)
    try:
        children = root_widget.winfo_children()
    except Exception:  # noqa: BLE001
        children = []
    for child in children:
        _walk_attach_context_menus(child, tk_mod)


def _typeahead_find_match(
    values: Sequence[str], ch: str, start: int,
) -> Optional[int]:
    """Return the index of the first ``values`` entry starting with ``ch``.

    Searches cyclically beginning at ``start`` (not just index 0) so a
    repeat press of the same letter can resume after the previous
    match instead of always landing back on the first one. Comparison
    is case-insensitive. Returns ``None`` if nothing matches or
    ``values`` is empty.
    """
    if not values:
        return None
    ch_lower = ch.lower()
    for offset in range(len(values)):
        idx = (start + offset) % len(values)
        if values[idx].lower().startswith(ch_lower):
            return idx
    return None


def _attach_combobox_typeahead(combo) -> None:
    """Bind letter-key type-ahead to a single Combobox.

    Pressing a letter jumps the selection to the next value starting
    with that letter, cycling to the next match on repeat presses
    within a second (mirrors the native OS combobox behavior the
    dark ttk theme's custom rendering otherwise loses — readonly
    Comboboxes only cycle on Up/Down without this). Long system/game
    lists (hundreds of entries) are otherwise a scroll-fest.
    """
    if getattr(combo, "_spindoctor_typeahead_attached", False):
        return
    state = {"char": None, "index": -1, "at": 0.0}

    def _on_key(event):
        ch = event.char
        if not ch or not ch.isalnum():
            return None
        try:
            values = list(combo["values"])
        except Exception:  # noqa: BLE001
            return None
        now = time.monotonic()
        repeat = ch.lower() == state["char"] and now - state["at"] < 1.0
        start = state["index"] + 1 if repeat else 0
        state["char"] = ch.lower()
        state["at"] = now
        idx = _typeahead_find_match(values, ch, start)
        if idx is None:
            return None
        state["index"] = idx
        combo.set(values[idx])
        combo.event_generate("<<ComboboxSelected>>")
        return "break"

    combo.bind("<KeyPress>", _on_key, add="+")
    combo._spindoctor_typeahead_attached = True  # type: ignore[attr-defined]


def _walk_attach_combobox_typeahead(root_widget) -> None:
    """Recursively attach letter-key type-ahead to every readonly Combobox.

    Called once after the whole window is built, same pattern as
    ``_walk_attach_context_menus``, so every System/Game dropdown
    across every tab gets it for free — including ones added later.

    Skips editable (``state="normal"``) Comboboxes such as the Console
    tab's command field or the metadata Game filter: those need every
    keystroke to reach the text field untouched. Type-ahead intercepting
    a "s" keypress there would silently discard it and jump to a preset
    instead of letting the user type — only readonly Comboboxes (which
    can't otherwise be typed into at all) should get this behavior.
    """
    try:
        cls = type(root_widget).__name__
    except Exception:  # noqa: BLE001
        cls = ""
    if cls in ("Combobox", "TCombobox"):
        try:
            is_readonly = str(root_widget.cget("state")) == "readonly"
        except Exception:  # noqa: BLE001
            is_readonly = False
        if is_readonly:
            _attach_combobox_typeahead(root_widget)
    try:
        children = root_widget.winfo_children()
    except Exception:  # noqa: BLE001
        children = []
    for child in children:
        _walk_attach_combobox_typeahead(child)


# ─── Tk GUI (lazy imports so the helpers above stay test-importable) ──────────

# The folders and files on the Setup page, each with the name it has in
# `config show --json`. No field has a default path: an unset field stays blank
# and shows its hint instead, so nothing is saved that the user didn't choose.
# (key, label, hint shown while blank, allow_blank)
_SETUP_FIELDS: tuple[tuple[str, str, str, bool], ...] = (
    ("hyperspin_dir",         "HyperSpin folder",       "The folder that has Databases and Media in it.", False),
    ("rocketlauncher_dir",    "RocketLauncher folder",  "Your RocketLauncher folder.", False),
    ("roms_dir",              "ROMs folder",            "The folder with one folder of games for each system.", False),
    ("emulators_dir",         "Emulators folder",       "The folder your emulators are in.", False),
    ("ledblinky_dir",         "LEDBlinky folder",       "The LEDBlinky page needs it.", True),
    ("mame_executable",       "MAME program",           "Your mame.exe. The LEDBlinky page's MAME setup needs it.", True),
    ("backup_dir",            "Backup folder",          "The copy of a changed file goes next to that file.", True),
    ("intro_randomizer_dir",  "Intro videos folder",    "The videos the Intro Video page picks from.", True),
    ("intro_video_target",    "Video HyperSpin plays at startup", "The file the Intro Video page replaces.", True),
    ("output_dir",            "Saved logs and generated files",   "No logs are saved.", True),
    ("auto_audit_export_dir", "Audit report after changes",
     "Off. With a folder here, an audit report is saved in it after each change.", True),
    ("atomic_tmp_dir",        "Temporary files folder", "They go next to the file being saved.", True),
)


def _setup_hint_text(hint: str, allow_blank: bool) -> str:
    """Helper text shown under an empty Setup path field."""
    return ("Not set. " if allow_blank else "Required, not set yet. ") + hint


def _folder_state(cfg, key: str) -> "tuple[str, str]":
    """A word for the folder or file *key* names, and a sentence when one word
    doesn't say what to do. Waits for a drive that is slow."""
    value = getattr(cfg, key) or ""
    problem = cfg.path_problem(key)
    if problem.startswith("does not exist"):
        return "not found", ""
    if problem == "is not set":
        return "not set", ""
    if problem:
        return "check this", f"This {problem.replace(f': {value}', '')}".rstrip(".") + "."
    try:
        # A program's name alone was found on PATH.
        there = not value or value == Path(value).name or Path(value).exists()
    except OSError:
        there = False
    return ("✓" if value else "") if there else "not made yet", ""


_FOLDER_STATE_STYLES = {"✓": "Ok.TLabel", "not found": "Bad.TLabel", "not set": "Bad.TLabel",
                        "check this": "Warn.TLabel"}

# The download accounts on the Setup page: (config_key, label, is_password)
_CRED_FIELDS: tuple[tuple[str, str, bool], ...] = (
    ("screenscraper_user",        "ScreenScraper user name",          False),
    ("screenscraper_pass",        "ScreenScraper password",           True),
    ("screenscraper_devid",       "ScreenScraper developer ID",       False),
    ("screenscraper_devpassword", "ScreenScraper developer password", True),
    ("thegamesdb_key",            "TheGamesDB API key",               True),
)

# ``SpinDoctor`` is the historical placeholder for the developer ID and
# password. It never authenticated, so it shows as blank.
_CRED_PLACEHOLDER_VALUES: frozenset = frozenset({"SpinDoctor"})


def _setup_shown(key: str, saved: str) -> str:
    """What the Setup page shows for the *saved* value of *key*."""
    return "" if key.startswith("screenscraper_dev") and saved in _CRED_PLACEHOLDER_VALUES else saved


def _setting_text(value) -> str:
    """A setting's value as it is shown, and typed, in Setup's list of settings."""
    if isinstance(value, bool):
        return "On" if value else "Off"
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False) if any("," in item for item in value) else ", ".join(value)
    return f"{value:g}" if isinstance(value, float) else str(value)


# Metadata & Media "From" choices, each with what is passed as --source.
_SOURCE_CHOICES: tuple[tuple[str, str], ...] = (
    ("Automatic", "both"), ("ScreenScraper", "screenscraper"), ("TheGamesDB", "thegamesdb"),
    ("LaunchBox", "launchbox"), ("libretro (pictures only)", "libretro"), ("ArcadeDB (arcade games)", "arcadedb"),
    ("LaunchBox, then TheGamesDB", "launchbox,thegamesdb"),
    ("LaunchBox, libretro, then TheGamesDB", "launchbox,libretro,thegamesdb"),
    ("ArcadeDB, then LaunchBox", "arcadedb,launchbox"),
)
_UNSURE_LEAVE_OUT, _UNSURE_TAKE_BEST = "Leave it out", "Take the best one"
# Every kind of media, the common ones first.
_META_KINDS = ("wheel", "background", "snap", "video", "artwork", "title", "fade", "trailer", "sound", "theme")
_ANY_KIND = "Every kind"
# Edit info for many games: words on the page, and what `batch-edit` calls them.
_EDIT_FILTERS = {"Name": "name", "Genre": "genre", "Maker": "manufacturer", "Year": "year", "Missing": "missing"}
_EDIT_FIELDS = {"Title": "description", "Genre": "genre", "Year": "year", "Maker": "manufacturer",
                "Rating": "rating", "Players": "players"}
_EDIT_NOTHING = "Nothing (only list)"
_PACK_SCOPES = ("Everything", "The front end only", "This system only")
_ID_NAMES = {"screenscraper_id": "ScreenScraper", "thegamesdb_id": "TheGamesDB", "steam_app_id": "Steam"}


def _source_choice(configured: str) -> str:
    """What a From box shows for Setup's default_metadata_source. A list that
    isn't among the choices shows as it is, and runs the same."""
    wanted = ",".join(part.strip() for part in (configured or "").lower().split(","))
    if wanted in ("", "auto", "combined"):
        return _SOURCE_CHOICES[0][0]
    return next((label for label, value in _SOURCE_CHOICES if value == wanted), wanted)


def _source_value(choice: str) -> str:
    """The ``--source`` of what a From box shows."""
    return dict(_SOURCE_CHOICES).get(choice, choice)


def _cli_failure(exc: Exception) -> str:
    """Why a command a page reads from failed, in one line."""
    said = " ".join(str(getattr(exc, "stderr", "") or "").split())
    if isinstance(exc, subprocess.TimeoutExpired):
        said = "it took too long."
    return said[-300:] or str(exc)


def _age_in_days(day: str) -> str:
    """How long ago the date *day* (YYYY-MM-DD) is."""
    try:
        days = (datetime.now() - datetime.strptime(day, "%Y-%m-%d")).days
    except ValueError:
        return "of an unknown date"
    return "from today" if days < 1 else f"{days} day{'' if days == 1 else 's'} old"


# Custom Wheels → Favorites "Add to" choices → `fav add --wheel`.
_FAV_WHEEL_LABELS: tuple[tuple[str, str], ...] = (
    ("Game's own wheel", "own"),
    ("Favorites wheel", "favorites"),
    ("Both", "both"),
)
# Wheels the sidebar can pick whose games are other systems' games.
_WHEELS_WITHOUT_GAMES = frozenset({"main menu", "toolkit", *(name.lower() for name in DEFAULT_SYNTHETIC_NAMES)})


# The parts of a backup, as the Backup & Restore page names them. Mirrors
# `backup.ALL_COMPONENTS` and the `--include` choices in `spindoctor backup
# create`. Kept here as a static tuple so the GUI module stays import-light.
_BACKUP_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("roms",            "Games (ROMs)"),
    ("databases",       "Game lists"),
    ("media",           "Artwork and videos"),
    ("hyperspin-app",   "HyperSpin program and settings"),
    ("emulators",       "Emulators"),
    ("rocketlauncher",  "RocketLauncher"),
    ("ledblinky",       "LEDBlinky"),
    ("settings",        "SpinDoctor settings"),
)
_PART_NAMES = dict(_BACKUP_COMPONENTS)
# What "Settings and game lists" backs up.
_SMALL_BACKUP = ("databases", "settings")
# {a backup's status: (the word for it, the color of its row)}
_BACKUP_STATUS = {"complete": ("Complete", ""), "incomplete": ("Incomplete", "warn"),
                  "unfinished": ("Not finished", "bad"), "damaged": ("Damaged", "bad"),
                  "unchecked": ("Not checked", "dim")}
# "Undo one change" lists this many of the newest copies.
_MOST_COPIES = 300


def _when_text(iso: str) -> str:
    """"Today 13:22" for a time as the CLI's JSON has it."""
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return iso or "Unknown"
    days = (datetime.now().date() - when.date()).days
    day = {0: "Today", 1: "Yesterday"}.get(days) or f"{when:%Y-%m-%d}"
    return f"{day} {when:%H:%M}"


def _backup_time(entry: dict) -> str:
    """When a backup was made; from its folder's name when it was cut off."""
    if entry["timestamp"]:
        return entry["timestamp"]
    found = re.search(r"(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)", entry["name"])
    return "{}-{}-{}T{}:{}:{}".format(*found.groups()) if found else ""


def _backup_contents(components: Sequence[str]) -> str:
    """What is in a backup, in words."""
    missing = [name for key, name in _BACKUP_COMPONENTS if key not in components]
    if not missing:
        return "Everything"
    if len(missing) < 3:
        return f"Everything except {_listed(missing)}"
    return _listed([_PART_NAMES.get(key, key) for key in components])


def _files(count: int) -> str:
    return f"{count:,} file{'' if count == 1 else 's'}"


def _lookup_error(exc: Exception) -> str:
    """Why a command the window asked for an answer failed, in the command's own words."""
    said = (getattr(exc, "stderr", "") or "").strip().splitlines()
    return said[-1] if said else str(exc)


# The folders Migration can move, and what the page calls them. Mirrors
# `migrate.ALL_COMPONENTS`: HyperSpin's menus and media, two parts on Backup &
# Restore, are one folder here.
_MIGRATE_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("roms",            "Games"),
    ("hyperspin",       "HyperSpin (the whole folder)"),
    ("emulators",       "Emulators"),
    ("rocketlauncher",  "RocketLauncher"),
    ("ledblinky",       "LEDBlinky"),
)

# Reset wheel data: which play statistics the Games field picks
# (every game, `scrub --game`, `scrub --keep-game`).
_SCRUB_STATS_MODES: tuple[str, ...] = (
    "Every game",
    "Only these games",
    "Every game except these",
)

# Cleanup categories exposed as checkboxes on the Curate tab.
# Each entry: (cli-key, name on the page, safe: nothing is lost that can't be made again).
_CLEANUP_CATEGORIES: tuple[tuple[str, str, bool], ...] = (
    ("metadata-cache",        "Downloaded game info",                True),
    ("listxml-cache",         "MAME's list of games",                True),
    ("preview-temp",          "Preview pictures",                    True),
    ("partial-downloads",     "Downloads that never finished",       True),
    ("stale-atomic-writes",   "Temporary files left by a crash",     True),
    ("audit-exports",         "Reports saved as CSV",                True),
    ("match-cache",           "Matches you picked",                  True),
    ("media-pick-cache",      "Pictures and videos you picked",      True),
    ("pc-titles-cache",       "PC game titles you confirmed",        True),
    ("misplaced-manifests",   "Undo records of moved ROMs",          False),
    ("migration-manifests",   "Undo records of migrations",          False),
    ("restructure-manifests", "Undo records of folder restructures", False),
    ("db-backups",            "Copies of game lists",                False),
    ("ledblinky-backups",     "Copies of LEDBlinky files",           False),
    ("backup-folder",         "Copies in your backup folder",        False),
)
# Safe too, but a choice made by hand is asked again.
_HAND_MADE_CATEGORIES = ("match-cache", "media-pick-cache", "pc-titles-cache")
# Maintenance, Free up space: each line, and the kinds of files in it.
_CLEANUP_GROUPS: dict[str, tuple[str, ...]] = {
    "Downloaded info and temporary files": tuple(
        key for key, _label, safe in _CLEANUP_CATEGORIES if safe and key not in _HAND_MADE_CATEGORIES),
    "Choices you made by hand": _HAND_MADE_CATEGORIES,
    "Backups and undo records": tuple(key for key, _label, safe in _CLEANUP_CATEGORIES if not safe),
}
_CLEANUP_NOTES = dict(zip(_CLEANUP_GROUPS, (
    "They are downloaded or made again.", "You are asked again.", "Those changes can't be undone.")))
# Maintenance, Which copy to keep: what a file name can say beside the usual four.
_CURATE_REGIONS = ("USA", "World", "Europe", "Japan",
                   "Australia", "Brazil", "France", "Germany", "Italy", "Korea", "Spain")


def _cleanup_question(kinds: Sequence[str], sizes: Optional[dict], filters: Sequence[str]) -> str:
    """What to ask before the files of *kinds* are deleted, or "" when there are none.

    *sizes* is ``{kind: (files, bytes)}``, or None when they couldn't be counted.
    """
    labels = {key: label for key, label, _safe in _CLEANUP_CATEGORIES}
    if sizes is None:
        listed = list(kinds)
        says = ["These files are deleted for good. How many there are couldn't be counted.",
                "\n".join(f"• {labels[kind]}" for kind in listed)]
    else:
        listed = [kind for kind in kinds if sizes.get(kind, (0, 0))[0]]
        if not listed:
            return ""
        count, size = (sum(part) for part in zip(*(sizes[kind] for kind in listed)))
        says = [f"This deletes {_number_of(count, 'file')} ({_format_bytes_util(size)}) for good:",
                "\n".join(f"• {labels[kind]}: {sizes[kind][0]:,}, {_format_bytes_util(sizes[kind][1])}"
                          for kind in listed)]
    if set(listed).intersection(_HAND_MADE_CATEGORIES):
        says.append("You are asked again for what you picked by hand.")
    if set(listed).intersection(_CLEANUP_GROUPS["Backups and undo records"]):
        says.append("Without these backups and undo records, those earlier changes can't be undone.")
    limits = [f"Only files older than {filters[filters.index('--older-than') + 1]} days go."
              if "--older-than" in filters else "Files of any age go."]
    if "--keep-recent" in filters:
        limits.append(f"The newest {filters[filters.index('--keep-recent') + 1]} of each stay.")
    return "\n\n".join([*says, " ".join(limits), "Delete them?"])


def _number_of(count: int, what: str) -> str:
    return f"{count:,} {what}{'' if count == 1 else 's'}"


def _run_time(stamp: str) -> str:
    """When a run was, from the ``YYYYMMDD_HHMMSS`` of its record."""
    try:
        when = datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    except ValueError:
        return "unknown date"
    year = "" if when.year == datetime.now().year else f" {when.year}"
    return f"{when.day} {when:%b}{year} {when:%H:%M}"


def _undo_text(runs: Sequence[dict]) -> str:
    """What the Undo button takes back, from the records of one run, one per system."""
    if not runs:
        return "Nothing to undo"
    count = sum(run["count"] for run in runs)
    where = runs[0]["system"] or "unknown system" if len(runs) == 1 else f"{len(runs)} systems"
    return f"Undo: {where}, {_run_time(runs[0]['timestamp'])}, {_number_of(count, 'file')}"


# Verbs that never modify disk state and therefore never accept --apply.
# Used to suppress the "DRY RUN" banner the GUI prepends to commands that
# lack --apply — the banner would mislead users into thinking a read-only
# check (e.g. `audit`) was a preview of something that could be committed.
#
# Single-token entries match `args[0]`. Two-token entries (e.g.
# "mainmenu show") match `"args[0] args[1]"`. Verbs that *do* have an
# --apply mode (e.g. `cleanup run`, `mainmenu sort`) are deliberately
# absent so the banner still appears for their preview invocations.
# Commands (or "verb subverb" pairs) that are always non-dry-run:
# either genuinely read-only (audit, inspect, …) or write-always with
# no --apply flag (install-tools, config set, …).  Commands that have
# an --apply flag must NOT appear here — when run without --apply they
# ARE dry-runs and the GUI must label them as such.
#
# Confirmed --apply commands removed from this set (DRY RUN banner is correct
# for these when called without --apply — they are previewing real writes):
#   generate-config  find-misplaced  find-orphan-media
#   lightgun configure
#
# Commands intentionally kept even though they technically have --apply:
#   doctor          — Without --apply it is a health diagnostic, not a
#                     preview of writes: showing "DRY RUN" for a health check
#                     actively misleads the user.  The health check button
#                     never adds --apply; typed in Console, doctor --apply makes
#                     its safe fixes (missing Rom_Extension types, wheel wiring, …).
#   lightgun detect — Same reasoning: detect scans for hardware, it isn't
#                     a preview of config writes.
#   mainmenu show   — No-arg form (the only form the GUI generates) is
#                     genuinely display-only.  The write variant
#                     "mainmenu show SYSTEM --apply" is Custom-Command-only.
#
# NOTE: `stats-report` appears here but its write subcommands
# (build-wheel, clear-wheel) are listed in _WRITE_SUBCOMMAND_PAIRS below so
# they are correctly classified as dry-run-capable rather than read-only.
#
# They come in two kinds, which Console tells apart: a new command without
# --apply goes in the list that is true for it.
# These only report, and change nothing of the library or the settings.
_REPORT_COMMANDS: frozenset[str] = frozenset({
    "--help", "--version", "commands",
    "tools-audit", "systems", "report", "preview",
    "audit", "inspect", "find-dupes",
    "check-discs", "check-archive-ext", "verify", "stats",
    "find-global", "theme-scan", "diff",
    "stats-report", "self-doctor",
    "cleanup categories", "cleanup audit",
    "ignore list", "match list", "match candidates",
    "fav list", "recent list", "autorefresh status", "boot-intros list",
    "mainmenu show",
    "test --list-runs",
    "game list", "generate-media fonts", "generate-media list", "generate-media stages",
    "introvideo list", "launchbox-db status", "mame-inputs",
    "ledblinky audit", "ledblinky check", "ledblinky inspect-rom",
    "ledblinky admin-leds show", "ledblinky colors list", "ledblinky lwax flash-check",
    "lightgun audit", "lightgun detect",
    "doctor",
    "config show", "config verify-credentials", "config game-override list", "config system list",
    "backup list", "backup info", "backup sidecar list",
    "emulator-title list",
})
# These act as soon as they run (no --apply concept: mostly single-record
# mutations of SpinDoctor's own store / config). Listing them here suppresses
# the DRY RUN banner, which would otherwise lie. The Logs tab shows
# "# Dry-run: N/A" for them.
_AT_ONCE_COMMANDS: frozenset[str] = frozenset({
    "toolkit",  # cabinet actions (shutdown, …): a countdown instead
    "theme-pack-create",  # copies the art out of HyperSpin into a folder of its own
    "config init", "config set", "config system",
    "config game-override set", "config game-override clear",
    "mainmenu edit",
    "ignore add", "ignore remove", "ignore clear",
    "match clear", "emulator-title set", "emulator-title remove", "match set",
})
_READ_ONLY_COMMANDS: frozenset[str] = _REPORT_COMMANDS | _AT_ONCE_COMMANDS

# How a scan that the GUI never applies ends, instead of "turn on Apply
# changes and run it again".
_SCAN_ONLY_FOOTERS: dict[str, str] = {
    "spindoctor find-misplaced": (
        "\n=== SCAN COMPLETE ===\n"
        "Nothing was moved: the Diagnostics page only reports, also with Apply changes on. To move the "
        "games, run find-misplaced --all --apply in Console. find-misplaced --undo puts them back.\n"
    ),
    "spindoctor find-orphan-media": (
        "\n=== SCAN COMPLETE ===\n"
        "Nothing was deleted. To delete them, use Find leftover art and videos on Maintenance, with "
        "Apply changes on.\n"
    ),
}

# Commands that end with 2 when they ran fine and found something wrong.
_CHECK_COMMANDS: frozenset[str] = frozenset({"doctor", "self-doctor", "test"})


def _whole_number(text: str, low: int, high: Optional[int] = None) -> Optional[int]:
    """*text* as a whole number from *low* to *high*, else None.  ``isdigit``
    alone also takes "²", which ``int`` refuses."""
    text = text.strip()
    if not (text.isascii() and text.isdigit()) or int(text) < low or (high is not None and int(text) > high):
        return None
    return int(text)


def _only_shows(args: Sequence[str]) -> bool:
    """Whether an option in *args* makes any command print something and stop,
    also with ``--apply``."""
    return "--help" in args or "--list-manifests" in args


def _launches_games(args: Sequence[str]) -> bool:
    """Whether the command opens games.  Stop then asks it to close its game
    and put the play statistics back, instead of ending it at once."""
    return "--apply" in args and (list(args[:1]) == ["test"] or list(args[:2]) == ["generate-media", "record"])


# Commands that ask before they change something, unless they get --yes.
_ASKS_WITHOUT_YES: frozenset[str] = frozenset({
    "curate", "ignore clear", "cleanup run", "match clear", "generate-media record", "find-orphan-media"})


# Two-token subcommand pairs that ARE dry-run-capable (they support --apply)
# even though their parent verb is in _READ_ONLY_COMMANDS.  Checked before
# the single-token lookup so the more-specific rule wins.
_WRITE_SUBCOMMAND_PAIRS: frozenset[str] = frozenset({
    "stats-report build-wheel",
    "stats-report clear-wheel",
    "toolkit hyperspin-4gb",
})


def _is_read_only_invocation(args: tuple) -> bool:
    if not args or _only_shows(args):
        return True
    # Two-token write subcommands override a read-only parent verb.
    if len(args) >= 2 and f"{args[0]} {args[1]}" in _WRITE_SUBCOMMAND_PAIRS:
        return False
    if args[0] in _READ_ONLY_COMMANDS:
        return True
    if len(args) >= 2 and f"{args[0]} {args[1]}" in _READ_ONLY_COMMANDS:
        return True
    # Three-token leaf commands (e.g. "backup sidecar list",
    # "ledblinky colors list") — exact-form entries only.
    if len(args) >= 3 and f"{args[0]} {args[1]} {args[2]}" in _READ_ONLY_COMMANDS:
        return True
    # With no copy named, it lists them.
    if tuple(args[:2]) == ("ledblinky", "undo") and all(a.startswith("-") for a in args[2:]):
        return True
    return False


def _is_dry_run(args: Sequence[str]) -> Optional[bool]:
    """Whether the command only previews: True for a preview, False when it
    writes, None when it has no preview (a report, or a command without --apply).

    The --apply check comes first so commands that are read-only *without* the
    flag but write *with* it (doctor --apply, lightgun detect --apply) count as
    writes. --undo (and theme-apply's --revert-system) restores files immediately
    in every CLI command that has it, except check-videos; the others don't wait
    for --apply. `test --recover` puts a stopped test run's files back right away
    too, and `fetch-meta --clear-cache` deletes the saved downloads and ends.
    """
    if not _only_shows(args) and (
        "--apply" in args
        or (args and args[0] != "check-videos"
            and any(a.partition("=")[0] in ("--undo", "--revert-system") for a in args))
        or (args and args[0] == "self-doctor" and "--fix" in args)
        or (args and args[0] == "test" and "--recover" in args)
        or (args and args[0] == "fetch-meta" and "--clear-cache" in args)
    ):
        return False
    return None if _is_read_only_invocation(tuple(args)) else True


# What closes each quote mark.  A web page or Word pastes the curly ones.
_DOUBLE_QUOTES = {'"': '"', "\u201c": "\u201c\u201d", "\u201d": "\u201c\u201d", "\u201e": "\u201c\u201d"}
_SINGLE_QUOTES = {"'": "'", "\u2018": "\u2018\u2019", "\u2019": "\u2018\u2019", "\u201a": "\u2018\u2019"}


def _typed_folder(var) -> str:
    """The folder in a box, without the quotes Windows' "Copy as path" puts around it."""
    return var.get().strip().strip('"').strip()


def _common_folder(folders: Iterable[str]) -> str:
    """The folder that all of *folders* are in; "" when there is none."""
    given = [folder for folder in folders if folder]
    try:
        common = os.path.commonpath(given) if len(given) > 1 else ""
    except ValueError:      # on different drives
        return ""
    return "" if common == "/" else common


def _split_command(raw: str) -> list[str]:
    """The arguments of a command typed in Console."""
    return [arg for arg, _start, _end in _split_spans(raw)]


def _split_spans(raw: str) -> list[tuple[str, int, int]]:
    """The arguments of a command typed in Console, each with where it stands.

    Not ``shlex``: in its Windows mode quotes stay in a value (``--set
    genre="Fighting"`` wrote them into the database), and in the other one
    backslashes vanish.  Here quotes only group words, wherever they are, and
    a backslash is always itself, so ``"D:\\My Games\\"`` is whole.  A single
    quote counts only around a whole value, so ``Ghosts'n`` stays as it is.
    Raises ValueError for a double quote that isn't closed."""
    def ends_value(at: int) -> bool:
        return not raw[at:at + 1].strip()

    args: list[tuple[str, int, int]] = []
    arg: Optional[str] = None
    i = start = 0
    while i < len(raw):
        ch, close = raw[i], -1
        if ch.isspace():
            if arg is not None:
                args.append((arg, start, i))
            arg = None
            i += 1
            continue
        if arg is None:
            start = i
        if ch in _DOUBLE_QUOTES:
            close = next((n for n in range(i + 1, len(raw)) if raw[n] in _DOUBLE_QUOTES[ch]), -1)
            if close < 0:
                after = raw[i + 1:i + 21].strip()
                raise ValueError(f"The quote before {after!r} isn't closed" if after
                                 else "The quote at the end isn't closed")
        elif ch in _SINGLE_QUOTES and (arg is None or arg.endswith("=")):
            close = next((n for n in range(i + 1, len(raw))
                          if raw[n] in _SINGLE_QUOTES[ch] and ends_value(n + 1)), -1)
        arg = (arg or "") + (ch if close < 0 else raw[i + 1:close])
        i = (i if close < 0 else close) + 1
    if arg is not None:
        args.append((arg, start, len(raw)))
    return args


def _quoted(value: str) -> str:
    """*value* as it has to be typed in Console to stay one argument."""
    plain = value and not any(ch.isspace() or ch in _DOUBLE_QUOTES for ch in value) and value[0] not in _SINGLE_QUOTES
    return value if plain else f'"{value}"'


def _listed(names: Sequence[str]) -> str:
    if len(names) < 3:
        return " and ".join(names)
    return ", ".join(names[:-1]) + ", and " + names[-1]


def _with_names(command: Sequence[str], names: Sequence[str], options: Sequence[str] = ()) -> list[str]:
    """*command* with *names* and *options*. A name that starts with "-" goes last,
    behind "--": the command would take it for an option."""
    if any(name.startswith("-") for name in names):
        return [*command, *options, "--", *names]
    return [*command, *names, *options]


def _without_program(args: list[str]) -> list[str]:
    """*args* without the program they begin with, as in a command copied from
    the docs (``spindoctor doctor``) or Output (``$ D:\\SpinDoctor.exe --run-tool spindoctor doctor``)."""
    if args[:1] == ["$"]:
        args = args[1:]
    if args and re.search(r"(?i)(^|[\\/])spindoctor(\.exe)?$", args[0]):
        args = args[1:]
        if args[:2] == [WORKER_FLAG, "spindoctor"]:
            args = args[2:]
    return args


def _option_values(args: Sequence[str], *names: str) -> list[str]:
    """The values *args* gives the option *names* (``--system X``,
    ``--system=X``, ``-s X`` or ``-sX``)."""
    values = []
    for i, arg in enumerate(args):
        name, equals, value = arg.partition("=")
        if name in names:
            values.append(value if equals else "".join(args[i + 1:i + 2]))
        elif arg[:1] == "-" and arg[1:2] != "-" and arg[:2] in names:
            values.append(arg[2:])
    return values


def _deletes_for_good(args: Sequence[str]) -> str:
    """What this command deletes without a question and with no undo, or "".

    The CLI asks before some of these unless it gets ``--yes``, and a command
    the GUI runs can't be answered, so the GUI has to ask."""
    if "--help" in args:
        return ""
    command = " ".join(args[:2])
    apply, yes = "--apply" in args, "--yes" in args
    systems = ", ".join(_option_values(args, "--system", "-s"))
    if args[:1] == ["curate"] and apply and yes and _option_values(args, "--action")[-1:] == ["delete"]:
        return f"the ROMs of {systems or 'every system'} that curate doesn't keep"
    if command == "cleanup run" and apply and (yes or any(a[:2] == "-y" for a in args)):
        kinds = ", ".join(_option_values(args, "--include", "-i"))
        unsafe = ", with the backups and undo records" if "--include-unsafe" in args else ""
        return (f"the files in these cleanup categories: {kinds}{unsafe}" if kinds
                else f"the files in the cleanup categories you named{unsafe}")
    if command == "ignore clear" and yes:
        return f"the ignore list of {systems}" if systems else "every ignore list"
    if command == "match clear" and yes:
        return f"the saved match choices of {systems or 'every system'}"
    if args[:1] == ["find-orphan-media"] and apply and yes:
        return f"the leftover art and videos of {systems or 'every system'}"
    if command == "self-doctor --fix":
        return "old rescue copies of SpinDoctor's settings and downloads that never finished"
    if not apply:
        return ""
    if (command in ("fav clear", "recent clear", "stats-report clear-wheel")
            and load_config().backup_before_modify):
        return ""       # scrub-restore puts it back
    if command == "fav clear":
        return "your favorites list and the Favorites wheel, with everything in its media folder"
    if command in ("recent clear", "stats-report clear-wheel"):
        wheel = "".join(_option_values(args, "--target-system")[-1:]) or (
            "Recently Played" if args[0] == "recent" else "Most Played")
        return f"the {wheel} wheel, with everything in its media folder"
    if (args[:1] and args[0] in ("fetch-media", "fetch-steam-media", "media-add") and "--overwrite" in args
            and not _option_values(args, "--output-dir")):
        game = "".join(_option_values(args, "--game", "-g")[-1:])
        return (f"the media files {game + ' on ' if game else ''}{systems or 'every system'} has now, wherever a "
                "new one comes in")
    if command == "generate-media delete":
        return f"the batch {' '.join(a for a in args[2:] if a[:1] != '-')}, with every file in its folder"
    if command == "generate-media remove":
        return f"the placeholders SpinDoctor put in for {systems or 'every wheel'}"
    if args[:1] == ["uninstall-tools"]:
        return "the SpinDoctor tools' .bat files, settings, and wheel entries"
    if args[:1] == ["scrub"] and not _option_values(args, "--backup-dir"):
        ending = ". It makes no backup without --backup-dir"
        if systems or _option_values(args, "--game", "-g", "--keep-game"):
            return f"play statistics of the wheels or games you named{ending}"     # the wheels stay
        lists = {"--favorites": "your favorites list and the Favorites wheel, with everything in its media folder",
                 "--stats": "play statistics and the Recently Played and Most Played wheels, with everything in "
                            "their media folders",
                 "--hs-favorites": "HyperSpin's own favorites lists"}
        # Without one of these, scrub clears the first two.
        picked = [k for k in lists if k in args] or ["--favorites", "--stats"]
        return "; ".join(lists[k] for k in picked) + ending
    return ""


def _instead_of_answering(args: Sequence[str], typed: str) -> str:
    """What to do about a command that asks a question, which a run from the GUI can't answer."""
    command = " ".join(args[:2])
    if command == "config init":
        return "Fill in the Setup page instead."
    if command == "mainmenu edit":
        return "Use the Systems page instead."
    if _ASKS_WITHOUT_YES.intersection((command, *args[:1])):
        return "If you are sure, add --yes to the command and run it again."
    return f"Run it in a terminal instead: {typed}"


# A name to fill in, whole or half removed.  They are all in capitals;
# "I <3 Cats" and "A <b>" are real values.
_BLANK = re.compile(r"<[A-Z][A-Z0-9_]*>|<[A-Z][A-Z0-9_]+\b|\b[A-Z][A-Z0-9_]+>")
# What --apply needs beside it: the command refuses it, or it does nothing, without.
_APPLY_GOES_WITH = {"rl-settings": "--restore"}
# Options whose value is a file the command saves its report in, also in a preview.
_REPORT_FILE_OPTIONS = ("--report", "--export", "--csv", "--json")
_HELP_OPTION = {"names": ["--help"], "off": [], "takes": ""}


class _ConsoleLine:
    """The line in Console, read the way Click reads it.

    *commands* has the entries of ``spindoctor commands --json`` by name. While
    it is empty only ``args`` and ``error`` are known.
    """

    def __init__(self, raw: str, commands: dict) -> None:
        self.raw, self.commands = raw, commands
        self.error = ""             # a quote that isn't closed, or more than one line
        self.args: list[str] = []
        self.name = ""              # the command, as the list names it
        self.info: Optional[dict] = None
        self.given: dict[str, str] = {}     # each option by its first name, and its value
        self.others: list[str] = []         # the arguments that are no options
        self.refused = ""           # why Click wouldn't run it
        self._apply_at: list[tuple[int, int]] = []
        self._room_at = len(raw)    # where another option can stand
        try:
            spans = _split_spans(raw)
        except ValueError as exc:
            self.error = str(exc)
            return
        lines = sum(1 for line in raw.splitlines() if line.strip())
        if lines > 1:
            self.error = f"This is {lines} lines. Run one command at a time"
            return
        words = [arg for arg, _start, _end in spans]
        self.args = _without_program(words)
        self._spans = spans[len(words) - len(self.args):]
        self._read()

    def _read(self) -> None:
        args, at = self.args, 0
        for n in range(1, len(args) + 1):
            if any(ch.isspace() for ch in args[n - 1]):
                break
            if " ".join(args[:n]) in self.commands:
                self.name, at = " ".join(args[:n]), n
        if not self.name:
            return
        self._use(self.name)
        while at < len(args):
            arg, last = args[at], at
            if arg == "--":
                self._room_at = self._spans[at][1]
                self.others += args[at + 1:]
                return
            if arg.startswith("--"):
                last = self._long_option(at)
            elif arg.startswith("-") and len(arg) > 1:
                last = self._short_options(at)
            elif not self.others and f"{self.name} {arg}" in self.commands:
                self._use(f"{self.name} {arg}")     # behind its group's own options
            else:
                self.others.append(arg)
            at = last + 1

    def _use(self, name: str) -> None:
        self.name, self.info = name, self.commands[name]
        self._options = {alias: option for option in [_HELP_OPTION, *self.info["options"]]
                         for alias in option["names"] + option["off"]}

    def _value_after(self, at: int, option: str) -> tuple[str, int]:
        if at + 1 < len(self.args):
            return self.args[at + 1], at + 1
        self.refused = self.refused or f"{option} needs a value after it."
        self._room_at = self._spans[at][1]
        return "", at

    def _long_option(self, at: int) -> int:
        name, equals, value = self.args[at].partition("=")
        option = self._options.get(name)
        if option is None or (equals and not option["takes"]):
            self.refused = self.refused or (
                f"{self.name} has no option {name}." if option is None else f"{name} takes no value.")
            return at
        last = at
        if option["takes"] and not equals:
            value, last = self._value_after(at, name)
        self.given[name if name in option["off"] else option["names"][0]] = value
        if name == "--apply":
            self._apply_at.append(self._spans[at][1:])
        return last

    def _short_options(self, at: int) -> int:
        letters = self.args[at][1:]
        for n, letter in enumerate(letters, 1):
            option = self._options.get("-" + letter)
            if option is None:
                self.refused = self.refused or f"{self.name} has no option -{letter}."
                return at
            if option["takes"]:
                value, last = (letters[n:], at) if letters[n:] else self._value_after(at, "-" + letter)
                self.given[option["names"][0]] = value
                return last
            self.given[option["names"][0]] = ""
        return at

    # -- what it is about --------------------------------------------------
    def has(self, option: str) -> bool:
        """Whether the command has *option*, given or not."""
        return self.info is not None and option in self._options

    def group(self) -> str:
        """The group the line names and nothing else, such as "fav", which shows its commands."""
        words = self.args[:-1] if self.args[-1:] == ["--help"] else self.args
        name = " ".join(words)
        return name if words and any(known.startswith(name + " ") for known in self.commands) else ""

    def with_apply(self, on: bool) -> str:
        """The line with --apply put in or taken out, if the command has it."""
        raw = self.raw
        if not on:
            for start, end in reversed(self._apply_at):
                raw = f"{raw[:start].rstrip()} {raw[end:].lstrip()}".strip()
            return raw
        needs = _APPLY_GOES_WITH.get(self.name)
        if (not self.has("--apply") or self._apply_at or {"--help", "--list-manifests"} & set(self.given)
                or (needs and needs not in self.given) or (self.name == "mainmenu show" and not self.others)):
            return raw
        before, after = raw[:self._room_at].rstrip(), raw[self._room_at:].strip()
        return f"{before} --apply {after}".rstrip()


def _stops_at_a_question(line: _ConsoleLine) -> bool:
    """Whether the command waits for an answer, which a run from the GUI can't give."""
    if line.name in ("config init", "mainmenu edit"):
        return True
    if "--yes" in line.given or (line.has("--apply") and "--apply" not in line.given):
        return False
    if line.name == "curate":
        return line.given.get("--action") == "delete"
    return line.name in _ASKS_WITHOUT_YES


def _what_happens(line: _ConsoleLine) -> tuple[str, str]:
    """What Run does with the line in Console: the label style, and the sentence.

    Only ``Ok.TLabel`` calls it harmless, and only for what is known to be: a
    command that no list here knows "may change files".
    """
    args, given = line.args, line.given
    if line.error:
        return "Warn.TLabel", f"{line.error}."
    if not args:
        return "Dim.TLabel", "Pick a command above, or type one."
    if args[0] in ("--help", "--version") or "--help" in given or line.group():
        return "Ok.TLabel", "This only shows something. Your files stay as they are."
    if line.commands and line.info is None:
        return "Warn.TLabel", f"{args[0]} isn't a command in the list above. Check how it is spelled."
    if line.refused:
        return "Warn.TLabel", f"{line.refused} Show options lists what it takes."
    deletes = _deletes_for_good(args)
    if deletes:
        return "Bad.TLabel", f"This deletes {deletes}. It can't be undone. Run asks first."
    if _stops_at_a_question(line):
        return "Warn.TLabel", ("This asks a question, which can't be answered here. "
                               + _instead_of_answering(args, " ".join(["spindoctor", *map(_quoted, args)])))
    if _launches_games(args):
        return "Warn.TLabel", "This opens games on this PC."
    dry_run = _is_dry_run(args)
    if "--undo" in given or "--revert-system" in given:
        if dry_run is False:
            return "Warn.TLabel", "This undoes an earlier run right away. It has no preview."
    elif dry_run is False and "--apply" in args:
        return "Warn.TLabel", "This changes files."
    # It deletes what was downloaded and ends, with or without --apply.
    elif line.name == "fetch-meta" and "--clear-cache" in given:
        return "Warn.TLabel", "This deletes saved downloads right away. It has no preview."
    report = (line.name in _REPORT_COMMANDS or line.name == "ledblinky admin-leds"
              or (line.name == "toolkit idle-tour-settings" and not set(given) - {"--settings"}))
    words = line.name.split()
    at_once = any(" ".join(words[:n]) in _AT_ONCE_COMMANDS for n in range(1, len(words) + 1))
    if dry_run is False or (at_once and not report and not line.has("--apply")):
        return "Warn.TLabel", "This takes effect right away. It has no preview."
    if not report and (not line.has("--apply") or "--apply" in given):
        return "Warn.TLabel", "This may change files."
    files = _REPORT_FILE_OPTIONS + (("--output", "--output-dir") if report else ())
    if any(given.get(name) for name in files):
        return "Ok.TLabel", (("Only a report." if report else "Preview only.")
                             + " It saves a file where the line says, and replaces one with that name.")
    return "Ok.TLabel", ("Only a report. Your files stay as they are." if report
                         else "Preview only. Nothing will change.")


# The ready-made lines of the commands in Console: each is what the user would
# type after `spindoctor`, in canonical form, with placeholders (<SYSTEM>,
# <PATH>, ...) for what only the user knows. "─── Name ───" strings separate
# the sections, for readers of this list. Within each section the entries are
# sorted alphabetically by full command text.
# The GUI can't answer a question, so a command that asks one needs its
# --yes / --no-interactive here, or no entry at all (config init, mainmenu edit).
_PRESET_SECTION_HEADER_PREFIX = "───"
_CUSTOM_COMMAND_PRESETS: tuple[str, ...] = (
    "--help",
    "--version",
    # ── Health & Discovery ────────────────────────────────────────────────────
    "─── Health & Discovery ───",
    "doctor",
    "doctor --apply",
    "self-doctor",
    "self-doctor --fix",
    "systems",
    "tools-audit",
    "tools-audit --extra-path <PATH>",
    "tools-audit --show-unknown",
    # ── Reports & Stats ───────────────────────────────────────────────────────
    "─── Reports & Stats ───",
    "preview --all --output-dir <PATH>",
    "preview --system <SYSTEM> --output-dir <PATH>",
    "preview --system <SYSTEM> --output-dir <PATH> --format png",
    "preview --system <SYSTEM> --output-dir <PATH> --open",
    "report --all",
    "report --all --format csv --output <PATH>",
    "report --all --no-media",
    "report --system <SYSTEM>",
    "stats",
    "stats --all",
    "stats --system <SYSTEM>",
    "stats-report",
    "stats-report --by-system",
    "stats-report --export <PATH>",
    "stats-report --recent",
    "stats-report --top 20",
    "stats-report build-wheel --apply",
    "stats-report build-wheel --limit 30 --apply",
    "stats-report clear-wheel",
    "stats-report clear-wheel --apply",
    # ── Audit & Inspect ───────────────────────────────────────────────────────
    "─── Audit & Inspect ───",
    "audit --all",
    "audit --all --detailed",
    "audit --all --no-media",
    "audit --all --report <PATH>",
    "audit --system <SYSTEM>",
    "audit --system <SYSTEM> --detailed",
    "check-discs --all",
    "check-discs --system <SYSTEM>",
    "find-dupes --all",
    "find-dupes --all --by-content",
    "find-dupes --all --cross-systems",
    "find-dupes --system <SYSTEM>",
    "find-misplaced --all",
    "find-misplaced --all --apply",
    "find-misplaced --all --verbose --apply",
    "find-misplaced --system <SYSTEM>",
    "find-orphan-media --all",
    "find-orphan-media --system <SYSTEM>",
    "inspect --system <SYSTEM>",
    "inspect --system <SYSTEM> --all",
    "inspect --system <SYSTEM> --all --format csv",
    "inspect --system <SYSTEM> --game <ROM>",
    "verify --system <SYSTEM> --dat <DAT_PATH>",
    "verify --system <SYSTEM> --dat <DAT_PATH> --show-good",
    # ── Curate & Cleanup ──────────────────────────────────────────────────────
    "─── Curate & Cleanup ───",
    "cleanup audit",
    "cleanup categories",
    "cleanup run --include safe",
    "cleanup run --include <CATEGORY> --apply --yes",
    "curate --all",
    "curate --all --action delete --apply --yes",
    "curate --all --apply",
    "curate --all --apply --yes",
    "curate --all --regions \"USA,EUR,JPN\" --apply",
    "curate --system <SYSTEM>",
    "ignore add <ROM>",
    "ignore add <ROM> --system <SYSTEM>",
    "ignore clear --system <SYSTEM> --yes",
    "ignore clear --yes",
    "ignore list",
    "ignore remove <ROM> --system <SYSTEM>",
    "match clear --yes",
    "match list",
    # ── Metadata & Media ──────────────────────────────────────────────────────
    "─── Metadata & Media ───",
    "fetch-media --all",
    "fetch-media --all --apply",
    "fetch-media --all --source screenscraper --apply",
    "fetch-media --all --source thegamesdb --apply",
    "fetch-media --system <SYSTEM> --apply",
    "fetch-media --system <SYSTEM> --overwrite --apply",
    "fetch-media --system <SYSTEM> --types video --apply",
    "fetch-media --system <SYSTEM> --types wheel,background --apply",
    "fetch-meta --all",
    "fetch-meta --all --all-games --apply",
    "fetch-meta --all --apply",
    "fetch-meta --all --source screenscraper --apply",
    "fetch-meta --all --source thegamesdb --apply",
    "fetch-meta --system <SYSTEM> --apply",
    "fetch-meta --system <SYSTEM> --no-cache --apply",
    "generate-media delete <BATCH>",
    "generate-media launch-screens --system <SYSTEM> --apply",
    "generate-media list --all",
    "generate-media list --system <SYSTEM> --details",
    "generate-media placeholders --no-video-clip --apply",
    "generate-media menu-video --system <SYSTEM> --apply",
    "generate-media placeholders --system <SYSTEM> --apply",
    "generate-media put-in",
    "generate-media put-in --apply",
    "generate-media put-in --all --apply",
    "generate-media record --system <SYSTEM> --count 5",
    "generate-media remove --system <SYSTEM> --apply",
    "generate-media stages",
    "generate-media undo --apply",
    "generate-media wheel-pictures --system <SYSTEM> --apply",
    "media-add --system <SYSTEM> --game <ROM> --type video --file <PATH> --apply",
    "media-add --system <SYSTEM> --game <ROM> --type wheel --file <PATH> --apply",
    "media-scan <SOURCE_DIR> --all",
    "media-scan <SOURCE_DIR> --all --action move --apply",
    "media-scan <SOURCE_DIR> --all --apply",
    "media-scan <SOURCE_DIR> --all --detail",
    "media-scan <SOURCE_DIR> --all --overwrite --apply",
    "media-scan <SOURCE_DIR> --system <SYSTEM> --apply",
    # ── Database ──────────────────────────────────────────────────────────────
    "─── Database ───",
    "batch-edit --system <SYSTEM> --filter \"name=*<QUERY>*\" --set genre=<GENRE> --apply",
    "batch-edit --system <SYSTEM> --list-manifests",
    "batch-edit --system <SYSTEM> --set genre=<GENRE> --apply",
    "batch-edit --system <SYSTEM> --undo <MANIFEST>",
    "update-db --all",
    "update-db --all --add-missing --remove-orphans --apply",
    "update-db --all --apply",
    "update-db --system <SYSTEM>",
    "update-db --system <SYSTEM> --add-missing --apply",
    "update-db --system <SYSTEM> --apply",
    "update-db --system <SYSTEM> --remove-orphans --apply",
    # ── Wheels ────────────────────────────────────────────────────────────────
    "─── Wheels ───",
    "fav add <SYSTEM> <ROM>",
    "fav add <SYSTEM> <ROM> --apply",
    "fav clear",
    "fav clear --apply",
    "fav list",
    "fav rebuild --apply",
    "fav remove <SYSTEM> <ROM>",
    "fav remove <SYSTEM> <ROM> --apply",
    "fav sync",
    "fav sync --apply",
    "recent clear",
    "recent clear --apply",
    "recent list",
    "recent rebuild --apply",
    # ── Main Menu ─────────────────────────────────────────────────────────────
    "─── Main Menu ───",
    "mainmenu add <SYSTEM> --apply",
    "mainmenu hide <SYSTEM> --apply",
    "mainmenu remove <SYSTEM> --apply",
    "mainmenu reorder <SYSTEM> <POSITION> --apply",
    "mainmenu show",
    "mainmenu sort alpha --apply",
    "mainmenu sort manufacturer --apply",
    "mainmenu sort year --apply",
    # ── Generate & Organize ───────────────────────────────────────────────────
    "─── Generate & Organize ───",
    "generate-config",
    "generate-config --all --apply",
    "generate-config --all --no-main-menu --apply",
    "generate-config --all --no-rl --apply",
    "generate-config --system <SYSTEM> --apply",
    "organize <SYSTEM>",
    "organize <SYSTEM> --apply",
    "organize <SYSTEM> --overwrite-sort --apply",
    "organize <SYSTEM> --restructure --apply",
    "organize <SYSTEM> --restructure --undo",
    # ── Add & Bootstrap ───────────────────────────────────────────────────────
    "─── Add & Bootstrap ───",
    "add-pc-system <SYSTEM> --no-interactive",
    "add-pc-system <SYSTEM> --no-interactive --apply",
    "add-pc-system <SYSTEM> --no-interactive --no-game-media --apply",
    "add-system <SYSTEM>",
    "add-system <SYSTEM> --apply",
    "add-system <SYSTEM> --no-game-media --apply",
    "pc-rename <SYSTEM> --no-interactive",
    "pc-rename <SYSTEM> --no-interactive --apply",
    # ── Rename & Clone ────────────────────────────────────────────────────────
    "─── Rename & Clone ───",
    "clone --list-manifests",
    "clone --system <SYSTEM> --game <ROM> --to <NEW_ROM>",
    "clone --system <SYSTEM> --game <ROM> --to <NEW_ROM> --apply",
    "find-global <QUERY>",
    "find-global <QUERY> --exact",
    "rename --list-manifests",
    "rename --system <SYSTEM> --game <ROM> --to <NEW_ROM>",
    "rename --system <SYSTEM> --game <ROM> --to <NEW_ROM> --apply",
    # ── Intro Video pool ──────────────────────────────────────────────────────
    "─── Intro Video ───",
    "introvideo list",
    "introvideo add <PATH>",
    "introvideo add <PATH> --apply",
    "introvideo add <PATH> <PATH> --apply",
    "introvideo remove <FILENAME>",
    "introvideo remove <FILENAME> --apply",
    "introvideo restore <FILENAME>",
    "introvideo restore <FILENAME> --apply",
    "introvideo swap",
    "introvideo swap --apply",
    "introvideo swap <FILENAME>",
    "introvideo swap <FILENAME> --apply",
    "introvideo convert",
    "introvideo convert --apply",
    "introvideo install-autorun",
    "introvideo install-autorun --apply",
    "introvideo uninstall-autorun",
    "introvideo uninstall-autorun --apply",
    "boot-intros list",
    "boot-intros off",
    "boot-intros off --apply",
    "boot-intros off <NAME> --apply",
    "boot-intros on",
    "boot-intros on --apply",
    "boot-intros on <NAME> --apply",
    # ── LEDBlinky ─────────────────────────────────────────────────────────────
    "─── LEDBlinky ───",
    "ledblinky admin-buttons set --player 3 --colors \"<C1,C2,C3,C4,C5,C6>\" --apply",
    "ledblinky audit",
    "ledblinky audit --system MAME",
    "ledblinky audit --all-roms",
    "ledblinky audit --report <PATH>",
    "ledblinky check",
    "ledblinky colors brightness --scale 100",
    "ledblinky colors brightness --scale 100 --apply",
    "ledblinky colors brightness --scale <PCT> --apply",
    "ledblinky colors edit <NAME> --hex <RRGGBB> --apply",
    "ledblinky colors edit <NAME> --name <NEW_NAME> --apply",
    "ledblinky colors list",
    "ledblinky colors normalize",
    "ledblinky colors normalize --apply",
    "ledblinky colors normalize --apply --verbose",
    "ledblinky colors randomize",
    "ledblinky colors randomize --apply",
    "ledblinky colors randomize --seed <N> --apply",
    "ledblinky colors randomize --system <SYSTEM>",
    "ledblinky colors randomize --system <SYSTEM> --apply",
    "ledblinky colors randomize --system <SYSTEM> --game <ROM> --apply",
    "ledblinky colors randomize --every-wheel --apply",
    "ledblinky colors unify --color <COLOR> --system <SYSTEM>",
    "ledblinky colors unify --color <COLOR> --system <SYSTEM> --apply",
    "ledblinky colors unify --color <COLOR> --system <SYSTEM> --game <ROM> --apply",
    "ledblinky colors sync-players",
    "ledblinky colors sync-players --apply",
    "ledblinky colors sync-players --apply --verbose",
    "ledblinky colors sync-players --apply --override",
    "ledblinky colors sync-players --apply --override --verbose",
    "ledblinky fill-defaults",
    "ledblinky fill-defaults --admin-buttons 6 --admin-color <COLOR> --apply",
    "ledblinky fill-defaults --apply",
    "ledblinky fill-defaults --color <COLOR> --buttons 6 --players 2 --apply",
    "ledblinky fill-defaults --override-uniform --apply",
    "ledblinky fill-defaults --override-uniform --no-add-keys --apply",
    "ledblinky fill-defaults --system <SYSTEM> --apply",
    "ledblinky fix",
    "ledblinky fix --apply",
    "ledblinky setup --all-steps",
    "ledblinky setup --all-steps --apply",
    "ledblinky setup",
    "ledblinky setup --apply",
    "ledblinky setup --apply --verbose",
    "ledblinky setup --overwrite --apply",
    "ledblinky setup --all-roms --apply",
    "ledblinky generate",
    "ledblinky generate --apply",
    "ledblinky generate --overwrite --apply",
    "ledblinky generate --system MAME --apply",
    "ledblinky generate --all-roms --apply",
    "ledblinky prune",
    "ledblinky prune --apply",
    "ledblinky prune --verbose",
    "ledblinky undo",
    "ledblinky undo latest",
    "ledblinky undo latest --apply",
    "ledblinky inspect-rom <ROM>",
    "ledblinky profiles",
    "ledblinky profiles --apply",
    "ledblinky profiles --verbose",
    "ledblinky patch-settings",
    "ledblinky patch-settings --apply",
    "ledblinky patch-settings --fe-lwa \"\" --apply",
    "ledblinky patch-settings --fe-lwa \"<FILE>\" --apply",
    "ledblinky patch-settings --ss-lwa \"<FILE>\" --apply",
    "ledblinky patch-settings --game-lwa \"<FILE>\" --apply",
    "ledblinky lwax fade --color FF0000 --color 00FF00 --color 0000FF",
    "ledblinky lwax fade --color FF0000 --color 0000FF --apply",
    "ledblinky lwax batch",
    "ledblinky lwax batch --apply",
    "ledblinky lwax cute --list",
    "ledblinky lwax cute --theme <THEME>",
    "ledblinky lwax cute --theme <THEME> --apply",
    "ledblinky lwax flash-check <PATH>",
    # ── Lightgun ──────────────────────────────────────────────────────────────
    "─── Lightgun ───",
    "lightgun audit",
    "lightgun configure --system <SYSTEM>",
    "lightgun configure --system <SYSTEM> --apply",
    "lightgun detect",
    # ── Emulator Titles ───────────────────────────────────────────────────────
    "─── Emulator Titles ───",
    "emulator-title list",
    "emulator-title remove <EMULATOR>",
    "emulator-title set <EMULATOR> <WINDOW_TITLE>",
    # ── Backup & Migration ────────────────────────────────────────────────────
    "─── Backup & Migration ───",
    "backup create --target <PATH>",
    "backup create --target <PATH> --apply",
    "backup info --backup <PATH>",
    "backup list --target <PATH>",
    "backup restore --backup <PATH> --apply",
    "backup restore --backup <PATH> --overwrite --apply",
    "diff <BACKUP_FOLDER>",
    "diff <BACKUP_FOLDER> --component databases",
    "diff <BACKUP_FOLDER> --component media",
    "diff <BACKUP_FOLDER> --component roms",
    "fix-paths --from <OLD_FOLDER> --to <NEW_FOLDER>",
    "fix-paths --from <OLD_FOLDER> --to <NEW_FOLDER> --apply",
    "fix-paths --undo latest --apply",
    "migrate --list-manifests",
    "migrate --target <PATH>",
    "migrate --target <PATH> --apply",
    "migrate --target <PATH> --apply --keep-source",
    "migrate --undo latest --apply",
    # ── Scrub & Restore ───────────────────────────────────────────────────────
    "─── Scrub & Restore ───",
    "scrub --favorites",
    "scrub --favorites --apply",
    "scrub --hs-favorites --apply",
    "scrub --stats",
    "scrub --stats --apply",
    "scrub --stats --keep-game <GAME>",
    "scrub --stats --system <SYSTEM> --game <GAME>",
    "scrub-restore <BACKUP_PATH>",
    "scrub-restore <BACKUP_PATH> --apply",
    # ── Themes ────────────────────────────────────────────────────────────────
    "─── Themes ───",
    "theme-apply --list-manifests",
    "theme-apply --undo latest",
    "theme-apply --undo latest --revert-system <SYSTEM>",
    "theme-apply <SOURCE_DIR>",
    "theme-apply <SOURCE_DIR> --apply",
    "theme-apply <SOURCE_DIR> --systems \"<SYSTEM1,SYSTEM2>\" --apply",
    "theme-apply <SOURCE_DIR> --target frontend --apply",
    "theme-pack-create <OUTPUT_DIR>",
    "theme-pack-create <OUTPUT_DIR> --target frontend",
    "theme-scan",
    "theme-scan --keyword xbox",
    "theme-scan --output <PATH>",
    "theme-scan --system <SYSTEM>",
    "theme-fill --system <SYSTEM>",
    "theme-fill --system <SYSTEM> --apply",
    "theme-fill --all",
    "theme-fill --all --apply",
    # ── Tools ─────────────────────────────────────────────────────────────────
    "─── Tools ───",
    "install-tools --tool <NAME>",
    "install-tools --tool <NAME> --add-to-system <SYSTEM>",
    "uninstall-tools --apply",
    "uninstall-tools --tool <NAME> --apply",
    # ── Config ────────────────────────────────────────────────────────────────
    "─── Config ───",
    "config set <KEY> <VALUE>",
    "config set hyperspin_dir <PATH>",
    "config set ledblinky_dir <PATH>",
    "config set rocketlauncher_dir <PATH>",
    # ScreenScraper per-app developer credentials. The "SpinDoctor" defaults
    # in `Config` are kept for backward-compat; override these if ScreenScraper
    # has issued you a real registered developer credential or rejects the
    # defaults with HTTP 403. Surfaces only here in the dropdown.
    "config set screenscraper_devid <VALUE>",
    "config set screenscraper_devpassword <VALUE>",
    "config show",
    "config system list",
    "config system set <SYSTEM> --layout flat",
    "config verify-credentials",
)


# What the lines above that belong to no command do.
_LINES_WITHOUT_COMMAND = (
    ("--help", "Show the commands and what they do."),
    ("--version", "Show which version of SpinDoctor this is."),
)
# Commands that make a new system: the sidebar's has its name already.
_NEW_SYSTEM_COMMANDS = ("add-system", "add-pc-system")
# --system means nothing here without --game.
_SYSTEM_NEEDS_A_GAME = ("generate-media undo",)


def _ready_made_lines(commands: dict) -> dict[str, list[str]]:
    """The ready-made lines of each command in *commands*, without --apply, which Apply changes puts in."""
    found: dict[str, list[str]] = {}
    for preset in _CUSTOM_COMMAND_PRESETS:
        line = _ConsoleLine(preset, commands)
        if line.name:
            lines = found.setdefault(line.name, [])
            if line.with_apply(False) not in lines:
                lines.append(line.with_apply(False))
    return found


def _first_line(name: str, commands: dict, ready: Sequence[str]) -> str:
    """The line a picked command starts with: one system where it takes one, and a
    placeholder for everything else it needs."""
    info = commands.get(name)
    if info is None:
        return name
    usual = [line for line in ready if not {"--list-manifests", "--undo"} & set(_ConsoleLine(line, commands).given)]
    one_system = [line for line in usual if line.startswith(f"{name} <SYSTEM>") or "--system <SYSTEM>" in line]
    if usual:
        text = (one_system or usual)[0]
    else:
        needed = [option for option in info["options"] if option["required"]]
        needed.sort(key=lambda option: "--system" not in option["names"])
        words = [name]
        for option in needed:
            words += [option["names"][0], "<" + option["names"][0].strip("-").replace("-", "_").upper() + ">"]
        for argument in info["arguments"]:
            if argument["required"]:
                words.append("<SYSTEM>" if argument["name"] == "SYSTEM_NAME" else f"<{argument['name']}>")
        text = " ".join(words)
    line = _ConsoleLine(text, commands)
    if line.has("--system") and not {"--system", "--all"} & set(line.given) and name not in _SYSTEM_NEEDS_A_GAME:
        text += " --system <SYSTEM>"
    return text


def _find_commands(commands: Iterable[dict], typed: str) -> list[dict]:
    """The commands that have every word of *typed* in their name, in what they
    do, or in what their group is for; the best matches first."""
    words = typed.lower().split()

    def rank(entry: dict) -> Optional[int]:
        text = ""
        for n, part in enumerate((entry["command"], entry["does"], entry["about"])):
            text += " " + part.lower()
            if all(word in text for word in words):
                return n
        return None

    ranked = [(rank(entry), entry) for entry in commands]
    return [entry for _n, entry in sorted((pair for pair in ranked if pair[0] is not None), key=lambda pair: pair[0])]


_HELP_TEXT = (
    f"{__app_name__} GUI {__version__} — Tkinter launcher for the SpinDoctor CLI.\n"
    "\n"
    "Usage:\n"
    "  spindoctor-gui              Open the windowed launcher.\n"
    "  spindoctor-gui --version    Print the version and exit.\n"
    "  spindoctor-gui --help       Print this help and exit.\n"
    "\n"
    "The frozen GUI includes every command worker and all bundled media.\n"
    "No sibling EXEs or runtime/media folders are needed.\n"
    "  spindoctor-gui --run-tool spindoctor COMMAND ...    Run an embedded command.\n"
)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point referenced by the ``spindoctor-gui`` console script.

    Accepts ``--version`` / ``--help`` so the release smoke test can verify
    the frozen exe loads without spawning a real Tk window on the CI runner.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == [WORKER_FLAG]:
        return dispatch_worker(args[1:])
    if args:
        ensure_worker_stdio()
    if args and args[0] in ("-h", "--help"):
        print(_HELP_TEXT)
        return 0
    if args and args[0] in ("-V", "--version"):
        print(f"{__app_name__} GUI, version {__version__}")
        return 0
    if args:
        print(f"Unknown argument: {args[0]}", file=sys.stderr)
        print(_HELP_TEXT, file=sys.stderr)
        return 2

    # Imported lazily so unit tests can import the module on headless CI
    # (where Tk's display init would otherwise fail) and so `--version`
    # works on a frozen exe even if Tk's runtime files are missing.
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError as exc:  # pragma: no cover — stdlib on supported platforms
        print(
            f"Tkinter is not available in this Python install: {exc}\n"
            "On Linux, install the python3-tk package; on Windows the "
            "standard python.org installer ships it.",
            file=sys.stderr,
        )
        return 1

    from ._singleton import SingletonLock, default_lock_path

    lock = SingletonLock(default_lock_path())
    if not lock.acquire():
        try:
            import tkinter as _tk_warn
            from tkinter import messagebox as _mb_warn

            _enable_windows_dpi_awareness()
            _root = _tk_warn.Tk()
            _root.withdraw()
            _mb_warn.showwarning(
                f"{__app_name__} already running",
                f"Another {__app_name__} window is already open on this "
                "machine. Two GUIs editing the same HyperSpin XML at the "
                "same time can corrupt your library. Bring the existing "
                "window to the front instead, or close it and re-launch.",
            )
            _root.destroy()
        except Exception:  # noqa: BLE001 — last-ditch user notice
            print(
                f"{__app_name__} is already running on this machine.",
                file=sys.stderr,
            )
        return 1

    remember_exe()
    try:
        app = _SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
        app.mainloop()
    finally:
        lock.release()
    return 0


class _SpinDoctorGUI:
    """The Tkinter window. Constructed via :func:`main`."""

    def __init__(self, tk_mod, ttk_mod, filedialog_mod, messagebox_mod, scrolledtext_mod):
        self.tk = tk_mod
        self.ttk = ttk_mod
        self.filedialog = filedialog_mod
        self.messagebox = messagebox_mod

        # Before the root window exists, or Windows bitmap-stretches the
        # whole UI on high-DPI displays and text comes out blurry.
        _enable_windows_dpi_awareness()

        # Use tkinterdnd2's TkinterDnD.Tk() when available so Setup-tab
        # path Entries can accept dragged folders from Explorer/Finder.
        # Falls back to plain tk.Tk() when the dependency isn't
        # installed — DnD is a nice-to-have, not a hard requirement.
        # Detected once, cached on self so _build_setup_tab knows
        # whether to register drop targets.
        self._dnd_available = False
        before_dnd = getattr(tk_mod, "_default_root", None)
        try:
            from tkinterdnd2 import TkinterDnD  # type: ignore

            self.root = TkinterDnD.Tk()
            self._dnd_available = True
            # Stash the module ref so the Setup tab can call
            # `tkinterdnd2.DND_FILES` without re-importing.
            self._tkdnd = __import__("tkinterdnd2")
        except Exception:  # noqa: BLE001 - any import failure → no DnD
            # TkinterDnD.Tk() opens its window before it loads tkdnd, and that
            # empty window would stay, with every field of the app tied to it.
            leftover = getattr(tk_mod, "_default_root", None)
            if leftover is not None and before_dnd is None:
                leftover.destroy()
            self.root = tk_mod.Tk()
        # Version lives in Help → About, not the title bar.
        self.root.title(__app_name__)

        # Load persisted GUI prefs once, before any widgets are built —
        # tk scaling and the initial geometry both have to honor the
        # saved ui_scale, and tk scaling MUST be applied before widget
        # construction to take effect on geometry metrics.
        _bootstrap_cfg = Config()
        try:
            _bootstrap_cfg = load_config()
            self._ui_scale = _clamp_ui_scale(getattr(_bootstrap_cfg, "ui_scale", 1.0))
            self._output_visible = bool(getattr(_bootstrap_cfg, "output_visible", True))
        except Exception:  # noqa: BLE001 — never let a bad config block launch
            self._ui_scale = 1.0
            self._output_visible = True

        # Named-font baseline (captured once so subsequent zooms don't
        # compound rounding error). Filled in by _apply_ui_scale().
        self._base_font_sizes: dict[str, int] = {}
        self._base_tk_scaling: float = 1.0
        self._apply_ui_scale(self._ui_scale, initial=True)

        # Physical pixels per 96-DPI pixel (1.0 on a 100 % display, 1.5 or
        # 2.0 on a scaled 4K one). Fonts follow DPI on their own via tk
        # scaling; pixel sizes such as the window size go through _px().
        # Derived from Tk's startup scaling (pixels per point, so 96 DPI is
        # 96/72), not from winfo_fpixels: _apply_ui_scale has already
        # multiplied tk scaling by the UI scale, which must not count twice.
        try:
            self._dpi_scale = max(1.0, self._base_tk_scaling * 72.0 / 96.0)
        except Exception:  # noqa: BLE001
            self._dpi_scale = 1.0

        # Geometry honors the persisted scale so 1.5× on a small screen
        # still opens to a usable size, not a Postage-stamp.
        base_w, base_h = self._px(960), self._px(720)
        min_w, min_h = self._px(720), self._px(540)
        scaled_w = max(min_w, int(base_w * self._ui_scale))
        scaled_h = max(min_h, int(base_h * self._ui_scale))
        # If the user resized / moved the window last session, restore
        # that geometry instead of the scaled default. Validate it's a
        # plausible "WxH+X+Y" or "WxH" string so a hand-corrupted
        # config.json can't pass garbage to Tk.
        restored = False
        saved_geom = getattr(_bootstrap_cfg, "gui_window_geometry", "") or ""
        # A size saved at another DPI scale (including every size saved
        # before SpinDoctor was DPI-aware, which defaults to 1.0) is
        # converted so the window keeps the same physical size.
        try:
            saved_dpi = float(getattr(_bootstrap_cfg, "gui_window_dpi_scale", 1.0) or 1.0)
        except (TypeError, ValueError):
            saved_dpi = 1.0
        # Only Windows stretched non-DPI-aware windows; elsewhere Tk sizes
        # were always physical pixels, so there is nothing to convert.
        if sys.platform == "win32" and saved_geom and _is_plausible_geometry(saved_geom):
            saved_geom = _rescale_geometry(saved_geom, self._dpi_scale / saved_dpi)
        if saved_geom and _is_plausible_geometry(saved_geom):
            try:
                self.root.geometry(saved_geom)
                restored = True
            except Exception:  # noqa: BLE001 - Tk rejects malformed strings
                restored = False
        if not restored:
            self.root.geometry(f"{scaled_w}x{scaled_h}")
        self.root.minsize(min_w, min_h)
        # Restore maximized state after the normal geometry is set so
        # un-maximizing later snaps back to the saved window size.
        if getattr(_bootstrap_cfg, "gui_window_maximized", False):
            self.root.after_idle(lambda: _set_maximized(self.root))
        # Stash the persisted last-active page for _build_layout to read
        # after the notebook is built.
        self._restore_page = str(getattr(_bootstrap_cfg, "gui_last_active_page", "") or "")

        # Window icon — cosmetic, must never block startup.
        self._load_window_icon()

        # ttk widgets (Checkbutton, Radiobutton, Button, …) don't accept
        # `foreground=` as a direct constructor option — it must come
        # from a named ttk.Style. Define the styles we need up front so
        # tab builders can reference them by name (`style="Unsafe…"`).
        self._ttk_style = ttk_mod.Style(self.root)

        # Apply dark theme BEFORE any tab builders run so every widget
        # they create inherits the palette. _apply_dark_theme installs
        # the ttk style overrides AND the option_add defaults that
        # non-ttk widgets (Menu, Listbox, Text, Canvas, PanedWindow,
        # Toplevel) read at construction time.
        self._apply_dark_theme()

        # Amber warning text for status labels that need attention without
        # being a hard error (e.g. a stale auto-run task) — style, not a
        # direct `foreground=` constructor kwarg, per the ttk widget rule
        # above; toggle back to plain "TLabel" to reset to theme default.
        self._ttk_style.configure("Warn.TLabel", foreground="#c07000")
        self._configure_sidebar_styles()

        self._proc: Optional[subprocess.Popen] = None
        self._line_queue = queue.Queue(maxsize=_OUTPUT_QUEUE_ITEMS)
        # Callbacks that worker threads hand to the Tk thread (_call_on_tk);
        # _drain_queue runs them. Tk must only be touched from its own thread.
        self._tk_calls: "queue.Queue" = queue.Queue()
        self._reader_thread: Optional[threading.Thread] = None
        # First monotonic time we saw ``_proc.poll()`` return non-None
        # without a DoneMarker landing in the queue. The stuck detector
        # in ``_drain_queue`` uses this to synthesize a marker when the
        # subprocess has exited but its stdout pipe never produced EOF
        # (a known Rich-progress-in-pipe-mode failure mode).
        self._stuck_check_since: Optional[float] = None

        # Chained-workflow state. None means "single command — show the
        # indeterminate spinner"; a (step, total) tuple means "switch
        # the progress bar to determinate at step/total of the way". See
        # `_chain_start` / `_chain_advance` / `_chain_end`.
        self._chain_progress: Optional[tuple[int, int]] = None

        # Per-run history buffered for the Logs tab. The Output panel
        # at the bottom of the window only shows the current run; the
        # Logs tab indexes everything since launch so you can scroll
        # back to "what did that dry-run say?" without re-running.
        # 200 is hours of cabinet use — more than the user scrolls; the
        # bounded deque caps memory without explicit pop(0) calls.
        self._run_history: Deque[_RunRecord] = deque(maxlen=200)
        self._current_run: Optional[_RunRecord] = None

        # Base label per tab index. Used for index lookups (auto-select
        # the Setup tab on a fresh install, restore-selection). Tabs no
        # longer carry status glyphs — the old run/health badges were a
        # guided-setup aid that outlived its usefulness once cabinets are
        # configured and owners return only to tweak things.
        self._tab_base_names: list[str] = []
        # Pages defer their widget construction until first selected —
        # {label: (inner_frame, builder)}. See _ensure_page_built.
        self._lazy_pages: dict = {}
        # {label: the message shown on a page that couldn't be built}
        self._page_errors: dict = {}
        # [var, folder it was last given] for each box made by _backup_dir_var.
        self._backup_dir_boxes: list = []
        # The same for the Source boxes and the default source.
        self._source_boxes: list = []
        # The settings the intro and color lists were read with, once they were.
        self._introvideo_shown_for: Optional[tuple] = None
        self._led_files_shown: Optional[tuple] = None
        # ((folder, its date), the backups in it with LEDBlinky's files)
        self._led_full_backups: tuple = (None, [])
        self._boot_intros_shown_for: Optional[tuple] = None

        # Setup-tab field vars; populated in _build_setup_tab().
        self._setup_vars: dict[str, "tk_mod.StringVar"] = {}
        # The saved value each Setup field was last filled with; a field that
        # differs from it was edited and not saved yet.
        self._setup_loaded: dict[str, str] = {}

        # Global Apply / Verbose flags — shared across all tabs.
        # The actual BooleanVar objects are initialized inside _build_layout()
        # (they need self.tk to exist and the root window to be ready).
        # Declare as None here so type-checkers and any early references
        # survive without AttributeError.
        self._global_apply_var = None  # type: ignore[assignment]
        self._global_verbose_var = None  # type: ignore[assignment]

        self._build_layout()
        self.root.report_callback_exception = self._show_unexpected_error
        # Defer the system scan and health checks until after the first
        # paint. They touch disk (HyperSpin databases dir) and spawn a
        # subprocess (resolve_cli_command), which on a slow NAS or
        # large library can stall the window for noticeable beats.
        # Status-bar message keeps the user informed; the work then
        # populates the system combos and writes the real status when
        # done. See _initial_scan for the orchestration.
        self._set_status("Scanning library")
        self.root.after_idle(self._initial_scan)
        # 50 ms polling is fast enough to feel real-time without busy-looping.
        # Track the `after` id so _on_close can cancel it; otherwise the
        # callback re-fires on a destroyed root and raises TclError.
        self._drain_after_id: Optional[str] = self.root.after(
            50, self._drain_queue
        )
        try:
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        except Exception:  # noqa: BLE001 - protocol() can fail in test stubs
            pass
        # Kick off the GitHub release-tag check on a background thread
        # so a slow / unreachable GitHub doesn't delay the first paint.
        # Result lands in the status bar via _on_update_check_done.
        self._start_update_check()
        # After an upgrade that renamed or moved the EXE, point the logon
        # tasks at this one before the next log on shows "Windows cannot
        # find ..." for each command they run.
        self._repair_logon_tasks()

    # ── Dark theme ────────────────────────────────────────────────────────────

    def _configure_sidebar_styles(self) -> None:
        s = self._ttk_style
        s.configure("Sidebar.TFrame", background=_DARK_BG_RAISE)
        s.configure("PageTitle.TLabel", font=("TkHeadingFont", 14, "bold"))
        s.configure("Help.TLabel", foreground=_FG_DIM)
        s.configure("Dim.TLabel", foreground=_FG_DIM)
        s.configure("Ok.TLabel", foreground=_PREVIEW_FG)
        s.configure("Bad.TLabel", foreground="#ff8f8f")
        s.configure("TableEmpty.TLabel", background=_DARK_BG_INPUT, foreground=_FG_DIM)
        # The one button of a section that does what the section is for.
        s.configure("Main.TButton", background=_MAIN_BG, foreground="#ffffff",
                    lightcolor=_MAIN_BG, darkcolor=_MAIN_BG)
        s.map("Main.TButton",
              background=[("disabled", _DARK_BG_RAISE), ("pressed", _MAIN_BG_ACTIVE),
                          ("active", _MAIN_BG_ACTIVE)],
              foreground=[("disabled", _FG_DIMMER)])
        s.configure("Fold.TButton", background=_DARK_BG, bordercolor=_DARK_BG,
                    lightcolor=_DARK_BG, darkcolor=_DARK_BG, relief="flat",
                    anchor="w", padding=(2, 3))
        s.map("Fold.TButton", background=[("active", _DARK_BG_ACTIVE), ("pressed", _DARK_BG_ACTIVE)])
        s.configure("SidebarGroup.TLabel", background=_DARK_BG_RAISE,
                    foreground=_FG_DIMMER, font="TkSmallCaptionFont")
        s.configure("SidebarHint.TLabel", background=_DARK_BG_RAISE,
                    foreground=_FG_DIM)
        s.configure("SidebarHintOn.TLabel", background=_DARK_BG_RAISE,
                    foreground=_APPLY_ON_HINT_FG)
        s.configure("Nav.Toolbutton", background=_DARK_BG_RAISE,
                    foreground=_FG_DIM, anchor="w", padding=(12, 4),
                    relief="flat", borderwidth=0)
        s.map("Nav.Toolbutton",
              background=[("selected", _DARK_BG_SELECT),
                          ("active", _DARK_BG_ACTIVE)],
              foreground=[("selected", _DARK_FG), ("active", _DARK_FG)])
        s.configure("ApplyOff.TButton", background=_DARK_BG_BUTTON,
                    foreground=_PREVIEW_FG, lightcolor=_DARK_BG_BUTTON,
                    darkcolor=_DARK_BG_BUTTON, font="TkHeadingFont",
                    padding=(8, 8))
        s.map("ApplyOff.TButton", background=[("active", _DARK_BG_ACTIVE)])
        s.configure("ApplyOn.TButton", background=_APPLY_ON_BG,
                    foreground="#ffffff", lightcolor=_APPLY_ON_BG,
                    darkcolor=_APPLY_ON_BG, font="TkHeadingFont",
                    padding=(8, 8))
        s.map("ApplyOn.TButton",
              background=[("active", _APPLY_ON_BG_ACTIVE),
                          ("pressed", _APPLY_ON_BG_ACTIVE)])
        # The sidebar replaces the tab strip; the notebook still owns the pages.
        try:
            s.layout("Sidebar.TNotebook.Tab", [])
            s.configure("Sidebar.TNotebook", tabmargins="0", borderwidth=0)
        except self.tk.TclError:
            pass

    def _apply_dark_theme(self) -> None:
        """Apply the dark palette to ttk styles and tk widget defaults.

        Two pieces:

        * ``ttk.Style`` overrides — themed widgets read these.
        * ``option_add`` defaults for ``Menu`` / ``Listbox`` / ``Text`` /
          ``Canvas`` / ``Toplevel`` — these are classic Tk widgets that
          ttk doesn't theme. The defaults take effect for any widget
          *constructed after* ``option_add`` runs, which is why this
          method must run before the tab builders touch anything.

        Idempotent: safe to call more than once. There's no light-mode
        toggle — dark is always on. The native macOS menubar can't be
        themed by Tk; that's an OS limitation.
        """
        # Force the `clam` theme as the base — it's the only stock Tk
        # theme that fully respects custom backgrounds across all
        # widgets (the platform-native themes "aqua" / "vista" /
        # "winnative" override our colors on buttons, scrollbars, and
        # combobox internals).
        try:
            self._ttk_style.theme_use("clam")
        except self.tk.TclError:
            pass

        s = self._ttk_style

        # Tk 8.5 (Python 3.8 on Win7 cabinets) doesn't recognize some
        # clam-theme style options that landed in 8.6 — `arrowcolor` is
        # the one we use. Passing it to `style.configure` on 8.5 raises
        # a TclError mid-init and the rest of the theming below would
        # never apply, leaving the window with default colors. Wrap
        # the at-risk configures so we strip the unknown key and retry,
        # rather than letting the whole dark theme silently break.
        def _safe_configure(style_name, **kwargs):
            try:
                s.configure(style_name, **kwargs)
            except self.tk.TclError:
                kwargs.pop("arrowcolor", None)
                try:
                    s.configure(style_name, **kwargs)
                except self.tk.TclError:
                    pass

        # ── Root + every container ──────────────────────────────────────────
        self.root.configure(background=_DARK_BG)
        s.configure(".", background=_DARK_BG, foreground=_DARK_FG,
                    fieldbackground=_DARK_BG_INPUT, bordercolor=_DARK_BORDER,
                    lightcolor=_DARK_BG_RAISE, darkcolor=_DARK_BORDER,
                    troughcolor=_DARK_BG_RAISE, insertcolor=_DARK_FG,
                    selectbackground=_DARK_BG_SELECT, selectforeground=_DARK_FG)
        s.configure("TFrame", background=_DARK_BG)
        s.configure("TLabel", background=_DARK_BG, foreground=_DARK_FG)
        s.configure("TLabelframe", background=_DARK_BG,
                    bordercolor=_DARK_BORDER)
        s.configure("TLabelframe.Label", background=_DARK_BG,
                    foreground=_DARK_FG)
        s.configure("TSeparator", background=_DARK_BORDER)

        # ── Buttons ──────────────────────────────────────────────────────────
        s.configure("TButton", background=_DARK_BG_BUTTON,
                    foreground=_DARK_FG, bordercolor=_DARK_BORDER,
                    lightcolor=_DARK_BG_BUTTON, darkcolor=_DARK_BG_BUTTON,
                    focusthickness=1, focuscolor=_DARK_ACCENT, padding=4)
        s.map("TButton",
              background=[("active", _DARK_BG_ACTIVE),
                          ("pressed", _DARK_BG_ACTIVE),
                          ("disabled", _DARK_BG_RAISE)],
              foreground=[("disabled", _FG_DIMMER)])

        _safe_configure("TMenubutton", background=_DARK_BG_BUTTON,
                        foreground=_DARK_FG, bordercolor=_DARK_BORDER,
                        lightcolor=_DARK_BG_BUTTON, darkcolor=_DARK_BG_BUTTON,
                        arrowcolor=_DARK_FG, padding=4)
        s.map("TMenubutton",
              background=[("disabled", _DARK_BG_RAISE), ("active", _DARK_BG_ACTIVE)],
              foreground=[("disabled", _FG_DIMMER)])

        # ── Entry / Combobox / Spinbox ───────────────────────────────────────
        s.configure("TEntry", fieldbackground=_DARK_BG_INPUT,
                    foreground=_DARK_FG, bordercolor=_DARK_BORDER,
                    insertcolor=_DARK_FG, lightcolor=_DARK_BORDER,
                    darkcolor=_DARK_BORDER)
        s.map("TEntry",
              fieldbackground=[("disabled", _DARK_BG_RAISE)],
              foreground=[("disabled", _FG_DIMMER)])
        _safe_configure("TCombobox", fieldbackground=_DARK_BG_INPUT,
                        background=_DARK_BG_BUTTON, foreground=_DARK_FG,
                        arrowcolor=_DARK_FG, bordercolor=_DARK_BORDER,
                        lightcolor=_DARK_BORDER, darkcolor=_DARK_BORDER,
                        insertcolor=_DARK_FG)
        s.map("TCombobox",
              fieldbackground=[("readonly", _DARK_BG_INPUT),
                               ("disabled", _DARK_BG_RAISE)],
              foreground=[("disabled", _FG_DIMMER)],
              selectbackground=[("readonly", _DARK_BG_SELECT)],
              selectforeground=[("readonly", _DARK_FG)])
        _safe_configure("TSpinbox", fieldbackground=_DARK_BG_INPUT,
                        foreground=_DARK_FG, bordercolor=_DARK_BORDER,
                        arrowcolor=_DARK_FG)

        # ── Check / Radio buttons ────────────────────────────────────────────
        s.configure("TCheckbutton", background=_DARK_BG, foreground=_DARK_FG,
                    indicatorbackground=_DARK_BG_INPUT,
                    indicatorforeground=_DARK_FG, focuscolor=_DARK_ACCENT)
        s.map("TCheckbutton",
              background=[("active", _DARK_BG)],
              indicatorbackground=[("selected", _DARK_BG_SELECT),
                                   ("pressed", _DARK_BG_ACTIVE)])
        s.configure("TRadiobutton", background=_DARK_BG, foreground=_DARK_FG,
                    indicatorbackground=_DARK_BG_INPUT,
                    indicatorforeground=_DARK_FG)
        s.map("TRadiobutton",
              background=[("active", _DARK_BG)],
              indicatorbackground=[("selected", _DARK_BG_SELECT)])

        # ── Notebook (tab strip) ─────────────────────────────────────────────
        # Pass tabmargins as a space-joined string rather than a tuple
        # — some older Tk 8.5 builds (Python 3.8 on Win7) reject the
        # tuple form with `bad screen distance`; the string form is
        # accepted everywhere.
        s.configure("TNotebook", background=_DARK_BG, borderwidth=0,
                    tabmargins="2 4 2 0")
        s.configure("TNotebook.Tab", background=_DARK_BG_RAISE,
                    foreground=_FG_DIM, padding=(10, 4),
                    bordercolor=_DARK_BORDER, lightcolor=_DARK_BG_RAISE)
        s.map("TNotebook.Tab",
              background=[("selected", _DARK_BG),
                          ("active", _DARK_BG_ACTIVE)],
              foreground=[("selected", _DARK_FG),
                          ("active", _DARK_FG)],
              expand=[("selected", (1, 1, 1, 0))])

        # ── Scrollbars / Progressbar / Separator ─────────────────────────────
        # Thumb (_DARK_SCROLL_THUMB) is deliberately much lighter than the
        # trough (_DARK_BG_RAISE) so the draggable part is obvious. Letting
        # clam draw its native lightcolor / darkcolor bevel keeps a faint
        # 3-D edge that helps the thumb pop without looking cartoonish.
        _safe_configure("Vertical.TScrollbar",
                        background=_DARK_SCROLL_THUMB,
                        troughcolor=_DARK_BG_RAISE,
                        bordercolor=_DARK_BORDER, arrowcolor=_DARK_FG)
        _safe_configure("Horizontal.TScrollbar",
                        background=_DARK_SCROLL_THUMB,
                        troughcolor=_DARK_BG_RAISE,
                        bordercolor=_DARK_BORDER, arrowcolor=_DARK_FG)
        s.map("Vertical.TScrollbar",
              background=[("active", _DARK_SCROLL_THUMB_ACTIVE)])
        s.map("Horizontal.TScrollbar",
              background=[("active", _DARK_SCROLL_THUMB_ACTIVE)])
        s.configure("TProgressbar", background=_DARK_ACCENT,
                    troughcolor=_DARK_BG_RAISE, bordercolor=_DARK_BORDER,
                    lightcolor=_DARK_ACCENT, darkcolor=_DARK_ACCENT)

        # ── Treeview (Logs tab, Main Menu, Log viewer dialog) ────────────────
        s.configure("Treeview", background=_DARK_BG_INPUT,
                    fieldbackground=_DARK_BG_INPUT, foreground=_DARK_FG,
                    bordercolor=_DARK_BORDER)
        self._sync_treeview_rowheight()
        s.map("Treeview",
              background=[("selected", _DARK_BG_SELECT)],
              foreground=[("selected", _DARK_FG)])
        s.configure("Treeview.Heading", background=_DARK_BG_RAISE,
                    foreground=_DARK_FG, bordercolor=_DARK_BORDER,
                    relief="flat")
        s.map("Treeview.Heading",
              background=[("active", _DARK_BG_ACTIVE)])

        # ── PanedWindow sash (themed indirectly via Tk options) ──────────────
        s.configure("TPanedwindow", background=_DARK_BG)
        s.configure("Sash", background=_DARK_BORDER, sashthickness=6)

        # ── option_add defaults for the classic-Tk widgets ───────────────────
        # These take effect at widget construction time, so the call MUST
        # run before _build_layout(). That's enforced by the call site in
        # __init__.
        opts = {
            "*background": _DARK_BG,
            "*foreground": _DARK_FG,
            "*Toplevel.background": _DARK_BG,
            "*Menu.background": _DARK_BG_RAISE,
            "*Menu.foreground": _DARK_FG,
            "*Menu.activeBackground": _DARK_BG_SELECT,
            "*Menu.activeForeground": _DARK_FG,
            "*Menu.selectColor": _DARK_FG,
            "*Menu.borderWidth": 0,
            "*Menu.relief": "flat",
            "*Menubutton.background": _DARK_BG_RAISE,
            "*Menubutton.foreground": _DARK_FG,
            "*Listbox.background": _DARK_BG_INPUT,
            "*Listbox.foreground": _DARK_FG,
            "*Listbox.selectBackground": _DARK_BG_SELECT,
            "*Listbox.selectForeground": _DARK_FG,
            "*Listbox.highlightBackground": _DARK_BORDER,
            "*Listbox.highlightColor": _DARK_ACCENT,
            "*Listbox.borderWidth": 1,
            "*Listbox.relief": "flat",
            "*Text.background": _DARK_BG_INPUT,
            "*Text.foreground": _DARK_FG,
            "*Text.selectBackground": _DARK_BG_SELECT,
            "*Text.selectForeground": _DARK_FG,
            "*Text.insertBackground": _DARK_FG,
            "*Text.highlightBackground": _DARK_BORDER,
            "*Text.highlightColor": _DARK_ACCENT,
            "*Text.borderWidth": 1,
            "*Text.relief": "flat",
            "*Canvas.background": _DARK_BG,
            "*Canvas.highlightBackground": _DARK_BG,
            "*Entry.background": _DARK_BG_INPUT,
            "*Entry.foreground": _DARK_FG,
            "*Entry.insertBackground": _DARK_FG,
            "*Entry.selectBackground": _DARK_BG_SELECT,
            "*Entry.selectForeground": _DARK_FG,
            "*PanedWindow.background": _DARK_BORDER,
            "*PanedWindow.sashRelief": "flat",
            # ScrolledText is two widgets stacked — these set the *frame*
            # backgrounds; the inner Text widget picks up *Text.* above.
            "*ScrolledText.background": _DARK_BG,
            "*Frame.background": _DARK_BG,
            "*LabelFrame.background": _DARK_BG,
            "*Label.background": _DARK_BG,
            "*Label.foreground": _DARK_FG,
        }
        for key, value in opts.items():
            try:
                self.root.option_add(key, value)
            except self.tk.TclError:
                pass

    # ── UI scale ──────────────────────────────────────────────────────────────

    def _px(self, n: int) -> int:
        """*n* 96-DPI pixels in physical pixels on this display."""
        return int(round(n * getattr(self, "_dpi_scale", 1.0)))

    def _cell_width(self, text: str) -> int:
        """How wide a table column must be for *text*."""
        return self._named_font("TkDefaultFont").measure(text) + self._px(16)

    def _named_font(self, name: str):
        """Tk's named font *name* in this window's own interpreter."""
        from tkinter import font as tkfont

        # nametofont() asks tkinter's default root, which is another
        # window's interpreter once a second Tk root exists: its fonts were
        # scaled again on every new window until Treeview rows (sized from
        # the font) needed pixmaps Tk could not create.
        return tkfont.Font(root=self.root, name=name, exists=True)

    def _sync_treeview_rowheight(self) -> None:
        """Size Treeview rows to the current font.

        ttk's rowheight is in pixels and doesn't follow the font, so a
        fixed value clips text once the font grows: at View → UI scale
        1.5× / 2× or on a high-DPI display. Keeps the old 22 px minimum,
        so a 100 % display at 1.0× looks the same as before. The boxes of
        check and radio buttons and the arrows don't follow it either: at
        1.5× they were a quarter of the height of their text.
        """
        style = getattr(self, "_ttk_style", None)
        if style is None:
            return
        try:
            line = int(self._named_font("TkDefaultFont").metrics("linespace"))
        except Exception:  # noqa: BLE001
            return
        try:
            style.configure("Treeview", rowheight=max(self._px(22), line + self._px(6)))
            for kind in ("TCheckbutton", "TRadiobutton"):
                style.configure(kind, indicatorsize=max(10, line * 2 // 3))
            style.configure("TCombobox", arrowsize=max(14, line))
            style.configure("TSpinbox", arrowsize=max(10, line // 2))    # two, one above the other
        except Exception:  # noqa: BLE001
            pass

    def _apply_ui_scale(self, scale: float, *, initial: bool = False) -> None:
        """Apply ``scale`` to named fonts (live) and tk scaling (initial only).

        See the plan: ``tk scaling`` only takes effect when applied before
        widget construction, so we set it once during __init__ and never
        again. Mid-session zoom updates only touch the named-font sizes,
        which Tk's geometry managers pick up on the next idle tick.
        """
        scale = _clamp_ui_scale(scale)

        # Capture baselines on first call so repeated zooms stay precise.
        if not self._base_font_sizes:
            for name in _SCALED_FONT_NAMES:
                try:
                    f = self._named_font(name)
                    size = int(f.cget("size"))
                except Exception:  # noqa: BLE001
                    continue
                # Tk reports negative sizes when the font was created in
                # pixels rather than points; preserve sign on rescale.
                self._base_font_sizes[name] = size if size != 0 else 9

        if initial:
            try:
                # Tk keeps one scaling per display, shared by every root on
                # this thread, so a later window would read the already
                # scaled value back and multiply it again.
                screen = str(self.root.winfo_screen())
                if screen not in _DISPLAY_TK_SCALING:
                    _DISPLAY_TK_SCALING[screen] = float(self.root.tk.call("tk", "scaling"))
                self._base_tk_scaling = _DISPLAY_TK_SCALING[screen]
                self.root.tk.call(
                    "tk", "scaling", self._base_tk_scaling * scale,
                )
            except Exception:  # noqa: BLE001
                self._base_tk_scaling = 1.0

        for name, base in self._base_font_sizes.items():
            try:
                f = self._named_font(name)
            except Exception:  # noqa: BLE001
                continue
            sign = -1 if base < 0 else 1
            new = int(round(abs(base) * scale)) * sign
            if abs(new) < 6:
                new = 6 * sign
            try:
                f.configure(size=new)
            except Exception:  # noqa: BLE001
                continue

        self._ui_scale = scale
        if not initial:
            self._sync_treeview_rowheight()
            # Force pending geometry recomputations to flush now so the
            # window resizes immediately rather than on the next event.
            try:
                self.root.update_idletasks()
            except Exception:  # noqa: BLE001
                pass

    def _set_ui_scale(self, scale: float) -> None:
        """Apply a new scale, refresh the View menu radio, and persist."""
        scale = _clamp_ui_scale(scale)
        if abs(scale - self._ui_scale) < 1e-3:
            # Still refresh the radio var in case the user clicked the
            # currently-active preset — keeps the UI consistent.
            if hasattr(self, "_ui_scale_var"):
                self._ui_scale_var.set(f"{scale:g}")
            return
        self._apply_ui_scale(scale)
        if hasattr(self, "_ui_scale_var"):
            self._ui_scale_var.set(f"{scale:g}")
        self._persist_ui_pref(ui_scale=scale)
        self._set_status(f"UI scale set to {scale:g}\u00d7.")

    def _ui_scale_step(self, delta: float) -> None:
        """Bump scale by ``delta`` (clamped). Snaps to one decimal place."""
        new = round(self._ui_scale + delta, 1)
        self._set_ui_scale(new)

    def _persist_ui_pref(self, **kwargs) -> None:
        """Save one or more GUI preferences back to config.json.

        Read-modify-write so we don't clobber settings other tabs may
        have just changed — the Setup tab writes the full config, but
        the View menu only touches its own keys.
        """
        try:
            cfg = load_config()
            for key, value in kwargs.items():
                if hasattr(cfg, key):
                    setattr(cfg, key, value)
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001 — non-critical
            self._append_output(
                f"Note: could not persist UI preference: {exc}\n"
            )

    # ── Output pane toggle ────────────────────────────────────────────────────

    def _register_path_drop_target(self, widget, var, key: str, label: str) -> None:
        """Wire a Setup-tab path Entry as a drag-drop target for its folder or file.

        No-op when ``tkinterdnd2`` isn't installed — the GUI still
        works, the user just has to type / paste / Browse like before.
        Available everywhere when the optional dep is installed; on
        Windows the user can drag a folder from Explorer onto the
        Entry and the absolute path lands in the StringVar.
        """
        if not getattr(self, "_dnd_available", False):
            return
        tkdnd = getattr(self, "_tkdnd", None)
        if tkdnd is None:
            return
        try:
            widget.drop_target_register(tkdnd.DND_FILES)
        except Exception:  # noqa: BLE001 - tkdnd APIs vary across versions
            return

        def _on_drop(event, _var=var):
            # event.data is a brace-quoted string for paths with spaces:
            #   "{C:/Games/My ROMs}" or "C:/Games/ROMs"
            # Tk's splitlist handles both shapes.
            try:
                parts = self.root.tk.splitlist(event.data)
            except Exception:  # noqa: BLE001
                parts = [event.data]
            if not parts:
                return event.action
            path = str(parts[0]).strip()
            # Strip the file:// URI scheme some platforms wrap around it.
            if path.startswith("file://"):
                from urllib.parse import unquote
                path = re.sub(r"^/(?=[A-Za-z]:)", "", unquote(path[len("file://"):]))
            self._take_dropped_path(path, _var, key, label)
            return event.action

        try:
            widget.dnd_bind("<<Drop>>", _on_drop)
        except Exception:  # noqa: BLE001
            pass

    def _take_dropped_path(self, path: str, var, key: str, label: str) -> None:
        dropped = Path(path)
        if key in FILE_SETTINGS and dropped.is_dir():
            self._flash_validation(f"{label} needs a file. {dropped} is a folder.")
            return
        if key not in FILE_SETTINGS and dropped.is_file():
            self._flash_validation(f"{label} needs a folder. {dropped} is a file.")
            return
        var.set(str(dropped))

    def _toggle_system_filter(self) -> None:
        """Show / hide the system quick-filter bar.

        Toggle via Ctrl+Shift+F (Cmd+Shift+F on macOS). On open the bar
        is added above the notebook (the PanedWindow keeps the
        notebook + output panel below it pushed down), the Entry takes
        focus, and any existing filter is preserved. On close the
        filter pattern is cleared so the next launch starts with a
        full system list.
        """
        paned = getattr(self, "_main_paned", None)
        frame = getattr(self, "_system_filter_frame", None)
        if paned is None or frame is None:
            return
        if self._system_filter_visible:
            try:
                paned.forget(frame)
            except self.tk.TclError:
                pass
            self._system_filter_visible = False
            # Clear the filter on close so re-opening starts fresh.
            try:
                self._system_filter_var.set("")
            except self.tk.TclError:
                pass
            return
        try:
            # Insert at index 0 so the filter sits above the notebook.
            # ttk.PanedWindow uses ``insert`` for positional inserts; the
            # filter row carries weight=0 so the notebook + output panel
            # below it keep their share of the vertical real estate.
            paned.insert(0, frame, weight=0)
        except self.tk.TclError:
            return
        self._system_filter_visible = True
        try:
            self._system_filter_entry.focus_set()
        except self.tk.TclError:
            pass

    def _toggle_output(self, visible: Optional[bool] = None) -> None:
        """Show/hide the bottom Output panel.

        Called from the status-bar button, the View menu checkbutton, and
        the Ctrl+\\` shortcut. State is persisted so it survives restarts.
        """
        if visible is None:
            visible = not self._output_visible

        out_frame = getattr(self, "_out_frame", None)
        paned = getattr(self, "_main_paned", None)
        if out_frame is None or paned is None:
            return

        try:
            if visible:
                # paned.add() is a no-op if the pane is already managed.
                try:
                    paned.add(out_frame, weight=1)
                except self.tk.TclError:
                    pass
                # Restore the saved sash position after a short delay so
                # Tk has time to lay out the re-added pane before we move
                # the sash.  after_idle fires too early (before relayout),
                # so after(100) is used instead.
                target = getattr(self, "_output_saved_sash", None)
                def _restore_sash():
                    try:
                        h = paned.winfo_height()
                        pos = target if target is not None else max(self._px(200), h - self._px(160))
                        paned.sashpos(0, pos)
                    except self.tk.TclError:
                        pass
                self.root.after(100, _restore_sash)
            else:
                # Capture the current sash so re-showing puts the output
                # back at the same height the user dragged it to.
                try:
                    pos = paned.sashpos(0)
                    if pos:
                        self._output_saved_sash = int(pos)
                except self.tk.TclError:
                    pass
                try:
                    paned.forget(out_frame)
                except self.tk.TclError:
                    pass
        finally:
            self._output_visible = bool(visible)

        # The status-bar "Show output" button only exists while the panel
        # is hidden; keep it and the View menu checkbox in lockstep.
        btn = getattr(self, "_output_toggle_btn", None)
        if btn is not None:
            if visible:
                btn.grid_remove()
                self._shrink_status_right()
            else:
                btn.grid(row=0, column=3, padx=(6, 0))
        var = getattr(self, "_output_visible_var", None)
        if var is not None:
            var.set(bool(visible))

        self._persist_ui_pref(output_visible=bool(visible))

    # ── Window icon ───────────────────────────────────────────────────────────

    def _load_window_icon(self) -> None:
        """Set the window icon if an asset is shipped with the package.

        Pure cosmetic — never propagate a failure. Stash the PhotoImage
        on ``self`` so Python's GC doesn't reclaim it (a classic Tk
        footgun: drop the reference and the icon disappears).
        """
        icon_dir = Path(__file__).parent / "assets"
        try:
            if sys.platform == "win32":
                ico = icon_dir / "icon.ico"
                if ico.exists():
                    # Pass the path positionally rather than via
                    # `default=` — older Tk 8.5 builds (Python 3.8.10
                    # for some Win7 cabinet setups) silently ignore
                    # the `default=` keyword and the icon never sets.
                    self.root.iconbitmap(str(ico))
                    return
            png = icon_dir / "icon.png"
            if png.exists():
                self._icon_photo = self.tk.PhotoImage(file=str(png))
                self.root.iconphoto(True, self._icon_photo)
        except self.tk.TclError:
            pass

    def _initial_scan(self) -> None:
        """Deferred startup work: populate system pickers, run health
        checks. Runs from ``after_idle`` so the first frame paints
        immediately, and reads the disk off the Tk thread: a slow
        NAS-mounted library must not freeze the window.
        """
        scans = getattr(self, "_system_scans", 0)

        def done(found) -> None:
            scan, problems = found
            # A refresh made meanwhile (Setup saved, say) knows better.
            newest = getattr(self, "_system_scans", 0) == scans
            try:
                if newest:
                    self._refresh_systems(scan=scan)
            except Exception as exc:  # noqa: BLE001 — never let scan errors kill the GUI
                self._append_output(f"[startup scan] error: {exc}\n")
            self._startup_health_checks(problems if newest else None)

        def failed(exc) -> None:
            self._append_output(f"[startup scan] error: {exc}\n")
            self._startup_health_checks()

        self._run_background(lambda: (self._scan_systems(), self._startup_problems()), done, failed)

    def _startup_health_checks(self, found: "Optional[tuple[list[str], str]]" = None) -> None:
        """Surface obvious environment problems at first paint.

        Two problems used to hide until the user tried to do something:

        - Config paths missing / unset. Previously silent — the user
          only saw the error when they clicked Run on a tab that needed
          the missing path. Now we look at the required folders at startup
          and report any errors in the status bar.
        - An unavailable source CLI installation. Previously raised CliNotFoundError
          on the user's first Run click. Now we probe at startup and
          surface a persistent status message.

        *found* is :meth:`_startup_problems`'s answer, when it has been asked.
        """
        problems, unreadable = self._startup_problems() if found is None else found
        if unreadable:
            self.messagebox.showerror(
                "Settings couldn't be read",
                f"{unreadable}\n\nUntil then SpinDoctor shows default settings "
                "and saves nothing. File → Open config.json opens the file.",
            )

        if problems:
            # If there's more than one problem, join them with ' · '.
            # The status bar is a single line so a longer string gets
            # truncated visually, but the user can still hover or copy.
            self._set_status(" · ".join(problems))
        elif getattr(self, "_proc", None) is None:    # a command may have been started meanwhile
            self._set_status("Ready.")

        # Fresh install — no config.json on disk at all — has nothing
        # to read in the status bar at the bottom of the window and no
        # context on which tab to click. Auto-select the Setup tab so
        # the new user lands on the form that needs filling in, and say
        # what to do there. (Only
        # on a true fresh install: once any config has been saved we
        # keep whatever tab was last active per `gui_last_active_page`.)
        # Closing the window saves its size, so the file alone doesn't tell.
        try:
            if unreadable or not CONFIG_FILE.exists() or not self._any_folder_set():
                setup_idx = self._tab_base_names.index("Setup")
                self._select_tab(setup_idx)
                if not unreadable:
                    self._set_status("Start here: choose your four folders on this page, then click Save.")
        except Exception:  # noqa: BLE001 — best-effort focus only
            pass

    @staticmethod
    def _any_folder_set() -> bool:
        cfg = load_config()
        return any(getattr(cfg, key) for key in REQUIRED_FOLDERS)

    @staticmethod
    def _startup_problems() -> "tuple[list[str], str]":
        """What is wrong with the settings and the CLI, and the error when
        config.json can't be read. Safe off the Tk thread: a path on a
        sleeping drive can take seconds to answer."""
        problems: list[str] = []
        unreadable = ""
        try:
            cfg = load_config()
            unreadable = cfg.load_error
            bad = [key for key in REQUIRED_FOLDERS if cfg.path_problem(key)]
            if unreadable:
                problems.append("Your settings couldn't be read, so these are the defaults.")
            elif bad:
                problems.append(f"{len(bad)} of your {len(REQUIRED_FOLDERS)} main folders "
                                f"{'need' if len(bad) > 1 else 'needs'} attention. See the Setup page.")
        except Exception as exc:  # noqa: BLE001 — surface in UI
            problems.append(f"Could not read config: {exc}")

        try:
            resolve_cli_command("spindoctor")
        except CliNotFoundError as exc:
            problems.append(f"spindoctor CLI not found — {exc}")
        return problems, unreadable

    @staticmethod
    def _settings_error(exc: Exception) -> str:
        from ._errors import humanize_oserror

        # An error that save_config explained already has no number.
        return humanize_oserror(exc, action="open config.json") if getattr(exc, "errno", None) else str(exc)

    def _vertical_scrollbar(self, parent, widget):
        """Wire a themed scrollbar without changing the caller's layout."""
        scrollbar = self.ttk.Scrollbar(parent, orient="vertical", command=widget.yview)
        widget.configure(yscrollcommand=scrollbar.set)
        return scrollbar

    # ── themed scrolled text ──────────────────────────────────────────────────

    def _make_scrolled_text(self, parent, **text_options):
        """Build a Text + ttk.Scrollbar pair inside a Frame.

        ``scrolledtext.ScrolledText`` from the stdlib embeds a classic
        ``tk.Scrollbar``, which on Windows renders with the platform-native
        Win7 chrome and ignores our clam-based dark theme. This helper
        replaces it with a themed equivalent: a ``ttk.Frame`` containing
        a ``tk.Text`` plus a ``ttk.Scrollbar``. The Text widget is
        ``pack``-ed into the frame and is returned so call sites can
        keep their existing API (``insert`` / ``delete`` / ``see`` /
        ``configure`` / ``tag_configure`` / ``yview`` etc.). The owning
        frame is exposed via ``widget.master`` for layout calls (each
        call site already uses ``widget.pack(fill="both", …)``, which
        works because the frame fills its parent and the Text fills the
        frame).
        """
        # Outer frame holds the Text + Scrollbar so call sites get a
        # single widget to ``pack`` / ``grid``. ``ttk.Frame`` so the
        # background matches the dark theme without needing option_add.
        container = self.ttk.Frame(parent)
        text = self.tk.Text(container, **text_options)
        vsb = self._vertical_scrollbar(container, text)
        vsb.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        # Stash the frame on the text so callers that want to ``pack``
        # the *outer* container (e.g. the Output panel's
        # ``fill="both", expand=True``) can do so via the same
        # variable they already hold. Tk's pack/grid on the Text widget
        # would only fill the inner cell, so we proxy those calls.
        text._spindoctor_outer_frame = container  # type: ignore[attr-defined]
        # The Output panel wraps the scrollbar's callback to track whether
        # the reader is following the newest lines.
        text._spindoctor_scrollbar = vsb  # type: ignore[attr-defined]
        # Override pack / grid / place / pack_forget / grid_forget on
        # the text widget to operate on the *outer frame* instead, so
        # the four call sites that previously used a single ScrolledText
        # don't need to learn about the frame. This mirrors the
        # stdlib's own ScrolledText approach.
        for geom in ("pack", "grid", "place", "pack_forget", "grid_forget"):
            outer_method = getattr(container, geom)
            setattr(text, geom, outer_method)
        return text

    # ── layout ────────────────────────────────────────────────────────────────

    def _responsive_label(self, parent, *, text):
        """Wrap to the allocated width without setting the form's minimum width."""
        label = self.ttk.Label(parent, text=text, justify="left", anchor="w", width=1)
        label.bind(
            "<Configure>",
            lambda event: label.configure(wraplength=max(1, event.width - 4)),
            add="+",
        )
        return label

    def _reorder_toolbar(self, row, move_up, move_down, move_to, *, save=None):
        """Fill *row* with the shared reorder controls of a table.

        Left: ``Move up | Move down | Move to # [ ] Go``. Right, with *save*:
        ``Save order``. Callers pack their row actions after this.
        Returns the position entry's StringVar.
        """
        if save is not None:
            self.ttk.Button(row, text="Save order", style="Main.TButton", command=save).pack(side="right")
        self.ttk.Button(row, text="Move up", command=move_up).pack(side="left")
        self.ttk.Button(row, text="Move down", command=move_down).pack(
            side="left", padx=(4, 0),
        )
        goto = self.tk.StringVar(master=self.root)
        self.ttk.Label(row, text="Move to #").pack(side="left", padx=(10, 2))
        entry = self.ttk.Entry(row, textvariable=goto, width=5)
        entry.pack(side="left", padx=(0, 2))
        entry.bind("<Return>", lambda _e: move_to())
        self.ttk.Button(row, text="Go", command=move_to, width=4).pack(side="left")
        return goto

    def _sidebar_system_row(self, parent, var, *, all_var=None, all_text="All systems", instead=None):
        """``System: MAME  (change it in the sidebar)`` for a section that follows the sidebar.

        *var* is the section's follower var from ``_SYSTEM_FOLLOWERS``.
        With *all_var* (an "All systems" checkbox), the label reads
        *all_text* while it's checked, since the system is then ignored.
        With *instead*, its text (systems picked on the page) is shown in place of
        the sidebar's system, unless it is blank.
        """
        row = self.ttk.Frame(parent)
        self.ttk.Label(row, text="System:").pack(side="left")
        shown = var
        hint = self.ttk.Label(row, text="(change it in the sidebar)", foreground=_FG_DIM)
        if all_var is not None or instead is not None:
            shown = self.tk.StringVar(master=self.root)

            def _sync(*_a):
                every = all_text if all_var is not None and all_var.get() else ""
                here = instead.get() if instead is not None else ""
                shown.set(every or here or var.get())
                hint.configure(text="(picked here)" if here and not every else "(change it in the sidebar)")

            for watched in filter(None, (var, all_var, instead)):
                watched.trace_add("write", _sync)
            _sync()
        self.ttk.Label(row, textvariable=shown, font="TkHeadingFont").pack(
            side="left", padx=(6, 0),
        )
        hint.pack(side="left", padx=(8, 0))
        return row

    def _help_text(self, parent, *, text):
        """Optional guidance, shown or hidden together by View → Show help text."""
        frame = self.ttk.Frame(parent)
        body = self._responsive_label(frame, text=text)
        body.configure(style="Help.TLabel")
        self._help_bodies.append((frame, body))
        self._set_help_body_visible(frame, body, self._show_help_var.get())
        return frame

    @staticmethod
    def _set_help_body_visible(frame, body, visible: bool) -> None:
        if visible:
            body.pack(fill="x", pady=(0, 4))
        else:
            body.pack_forget()
            # pack keeps a master's last size once its only slave is
            # forgotten; an explicit height lets the empty frame collapse.
            frame.configure(height=1)

    def _apply_help_visibility(self) -> None:
        visible = bool(self._show_help_var.get())
        alive = []
        for frame, body in self._help_bodies:
            try:
                if not frame.winfo_exists():
                    continue
            except self.tk.TclError:
                continue
            self._set_help_body_visible(frame, body, visible)
            alive.append((frame, body))
        self._help_bodies = alive

    def _page_header(self, parent, name: str):
        header = self.ttk.Frame(parent, padding=(12, 12, 12, 0))
        self.ttk.Label(header, text=name, style="PageTitle.TLabel").pack(anchor="w")
        summary = _PAGE_SUMMARIES.get(name, "")
        if summary:
            self._responsive_label(header, text=summary).pack(fill="x", pady=(2, 0))
        self.ttk.Separator(header).pack(fill="x", pady=(8, 0))
        return header

    def _build_layout(self) -> None:
        # Toplevel bindings receive descendant events without replacing
        # application-wide bindings or stealing a nested list's wheel.
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind(sequence, self._scroll_page_wheel, add="+")
        self._stop_wheel_changing_values()
        self.root.bind("<FocusIn>", self._reveal_page_focus, add="+")

        # Shared run settings. Created before the menubar, whose View menu
        # binds Verbose / Save log / Show help text to them, and before
        # the page builders, which register their help text.
        self._global_apply_var = self.tk.BooleanVar(master=self.root, value=False)
        self._global_verbose_var = self.tk.BooleanVar(master=self.root, value=False)
        self._global_savelog_var = self.tk.BooleanVar(master=self.root, value=False)
        self._show_help_var = self.tk.BooleanVar(master=self.root, value=False)
        self._build_menubar()

        # Use grid on the root so the status bar (row 1, weight=0) is
        # ALWAYS allocated its natural height — pack's expand=True can
        # race with side=bottom items and push the bar off-screen on
        # smaller displays. Grid separates the concerns completely.
        self.root.rowconfigure(0, weight=1)   # main_paned grows/shrinks
        self.root.rowconfigure(1, weight=0)   # bar: fixed height, never hidden
        self.root.columnconfigure(0, weight=0)   # sidebar
        self.root.columnconfigure(1, weight=1)

        # Vertical PanedWindow splits the tab notebook (top) from the
        # Output panel (bottom). ttk.PanedWindow picks up the dark
        # ``TPanedwindow`` / ``Sash`` style so the sash matches the rest
        # of the theme instead of rendering with native Win7 chrome.
        main_paned = self.ttk.PanedWindow(self.root, orient="vertical")
        main_paned.grid(row=0, column=1, sticky="nsew", padx=8, pady=(8, 4))
        # Stash the paned window so _toggle_output can forget/add the
        # output pane and restore the sash on demand.
        self._main_paned = main_paned

        # System quick-filter bar. Hidden by default; toggled via
        # Ctrl+Shift+F / Cmd+Shift+F. When visible, typing into it
        # narrows every system combobox across every tab to entries
        # whose name contains the filter text (case-insensitive). Lives
        # above the notebook so it's discoverable but doesn't steal
        # vertical space when not in use. The trace on the var calls
        # `_apply_system_filter` so the dropdowns update live as the user
        # types — no commit-and-search step.
        self._system_filter_var = self.tk.StringVar(value="")
        self._system_filter_frame = self.ttk.Frame(main_paned)
        self._system_filter_visible = False
        self.ttk.Label(
            self._system_filter_frame,
            text="Filter systems: ", foreground=_FG_DIM,
        ).pack(side="left", padx=(8, 4))
        self._system_filter_entry = self.ttk.Entry(
            self._system_filter_frame,
            textvariable=self._system_filter_var,
            width=32,
        )
        self._system_filter_entry.pack(side="left", fill="x", expand=True)
        self.ttk.Button(
            self._system_filter_frame, text="Clear",
            command=lambda: self._system_filter_var.set(""),
        ).pack(side="left", padx=(4, 4))
        self.ttk.Button(
            self._system_filter_frame, text="Close",
            command=self._toggle_system_filter,
        ).pack(side="left", padx=(0, 8))
        # Filter the last scan without re-reading the cabinet.
        self._system_filter_var.trace_add(
            "write", lambda *_a: self._apply_system_filter(),
        )
        self._system_filter_entry.bind(
            "<Escape>", lambda _e: self._toggle_system_filter(),
        )

        nb = self.ttk.Notebook(main_paned, style="Sidebar.TNotebook")
        self._help_bodies: list[tuple[object, object]] = []
        self._nb = nb
        # First tab-change binding, so deferred pages exist before the
        # later add="+" handlers (autoload, sidebar sync) touch them.
        nb.bind("<<NotebookTabChanged>>", self._on_tab_changed, add="+")

        # StringVar backing the status bar label — created early so
        # tab builders can safely call self._set_status() during
        # construction, mirroring the self._output hoist below.
        self._status_var = self.tk.StringVar(value="")

        # Create the Output panel widget BEFORE any tab builders run.
        # Tab builders (e.g. Main Menu's _mm_refresh) may call
        # self._append_output during construction; if self._output
        # doesn't exist yet, that raises AttributeError and the GUI
        # never paints. See also the matching note at _append_output.
        out_frame = self.ttk.Frame(main_paned)
        self._out_frame = out_frame

        # Header row: title on the left, the buttons that act on the
        # panel on the right. They live here rather than in the status
        # bar so they hide along with the panel they act on.
        out_header = self.ttk.Frame(out_frame)
        out_header.pack(fill="x", padx=4, pady=(2, 0))
        self._out_header = out_header
        # Plain label, matching the section-frame titles on every page.
        self.ttk.Label(out_header, text="Output").pack(side="left")
        for text, command in (
            ("Hide", lambda: self._toggle_output(visible=False)),
            ("Clear", self._clear_output),
            ("Copy", self._copy_output),
            ("Find", self._find_open),
        ):
            self.ttk.Button(
                out_header, text=text, command=command, width=6,
            ).pack(side="right", padx=(6, 0))

        # Find bar — hidden by default; toggled via Ctrl+F / Cmd+F.
        # Lives ABOVE the ScrolledText so showing it doesn't shrink the
        # output area (just nudges it down by one row).
        self._find_bar = self.ttk.Frame(out_frame)
        self.ttk.Label(self._find_bar, text="Find:").pack(side="left", padx=(4, 2))
        self._find_var = self.tk.StringVar(value="")
        self._find_entry = self.ttk.Entry(
            self._find_bar, textvariable=self._find_var, width=30,
        )
        self._find_entry.pack(side="left", padx=2)
        self._find_entry.bind("<Return>", lambda _e: self._find_next())
        self._find_entry.bind("<Shift-Return>", lambda _e: self._find_prev())
        self._find_entry.bind("<Escape>", lambda _e: self._find_close())
        # Refresh match highlights as the user types so the count
        # updates live. Trace on the StringVar fires on every change,
        # including programmatic ones (so the seed-from-selection in
        # _find_open also triggers a refresh).
        self._find_var.trace_add(
            "write", lambda *_a: self._refresh_find_matches(),
        )
        self.ttk.Button(
            self._find_bar, text="Next",
            command=self._find_next,
        ).pack(side="left", padx=2)
        self.ttk.Button(
            self._find_bar, text="Prev",
            command=self._find_prev,
        ).pack(side="left", padx=2)
        self._find_match_var = self.tk.StringVar(value="")
        self.ttk.Label(
            self._find_bar, textvariable=self._find_match_var,
            foreground=_FG_DIM,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            self._find_bar, text="✕",
            width=3, command=self._find_close,
        ).pack(side="right", padx=4)
        # Find-bar is packed/unpacked lazily by _find_open/_find_close.

        # Use TkFixedFont so the Output panel honors the UI scale knob
        # alongside the rest of the window. The named-font path also
        # picks up platform-appropriate monospace defaults (Consolas on
        # Windows, Menlo on macOS) without us hardcoding family names.
        self._output = self._make_scrolled_text(
            out_frame, height=14, wrap="word", font="TkFixedFont",
        )
        # Tags for find-bar match highlighting. Configured here so the
        # palette stays consistent with the dark theme without needing
        # to know which theme is active at tag-create time.
        self._output.tag_configure(
            "find-match", background="#503010", foreground=_DARK_FG,
        )
        self._output.tag_configure(
            "find-current", background="#a06000", foreground="#ffffff",
        )
        self._output.configure(state="disabled")
        self._output.pack(fill="both", expand=True, padx=4, pady=4)
        # A Text keeps its top line when its height changes, so any shrink
        # (Stop button and progress bar appearing in the status bar, the
        # Find bar, a sash drag, a window resize) pushes the newest lines
        # out of view. Track whether the reader is following the end and
        # put it back on screen after each resize.
        self._output_follow = True
        self._output_height: Optional[int] = None
        output_scrollbar = self._output._spindoctor_scrollbar

        def _on_output_yscroll(first, last):
            output_scrollbar.set(first, last)
            if self._output.winfo_height() == self._output_height:
                # Same size, so the reader or new text moved the view.
                self._output_follow = self._output_tail_visible()

        self._output.configure(yscrollcommand=_on_output_yscroll)
        self._output.bind("<Configure>", self._on_output_resized, add="+")

        # Wrap each tab in a Canvas + always-visible Scrollbar so
        # cabinet owners on smaller screens (1024×768, 1280×720) can
        # still reach widgets that overflow the window. Each tab
        # builder creates its frame as before; the helper just bolts
        # a vertical scrollbar onto whichever container holds it.
        # Tab order follows the new-user journey: configure paths first
        # (Setup), then confirm the cabinet is healthy (Diagnostics is
        # read-only, so it's safe to explore before touching anything),
        # then build out systems (Systems), enrich metadata
        # (Metadata & Media), curate (Maintenance), manage cross-system
        # wheels (Custom Wheels), what runs on the cabinet (Cabinet Tools,
        # Intro Video), then peripheral hardware (LEDBlinky /
        # Lightgun), then infrastructure (Backup → Migration), and finally
        # the session log (History), checked after every run, then the
        # power-user escape hatch (Console) at the very end.
        self._add_scrollable_tab(nb, self._build_setup_tab,        "Setup")
        self._add_scrollable_tab(nb, self._build_diagnostics_tab,  "Diagnostics")
        self._add_scrollable_tab(nb, self._build_systems_tab,      "Systems")
        self._add_scrollable_tab(nb, self._build_games_tab,        "Games")
        self._add_scrollable_tab(nb, self._build_metadata_tab,     "Metadata & Media")
        self._add_scrollable_tab(nb, self._build_maintenance_tab,  "Maintenance")
        self._add_scrollable_tab(nb, self._build_custom_wheels_tab, "Custom Wheels")
        self._add_scrollable_tab(nb, self._build_cabinet_tools_tab, "Cabinet Tools")
        self._add_scrollable_tab(nb, self._build_introvideo_tab,   "Intro Video")
        self._add_scrollable_tab(nb, self._build_ledblinky_tab,    "LEDBlinky")
        self._add_scrollable_tab(nb, self._build_lightgun_tab,     "Lightgun")
        self._add_scrollable_tab(nb, self._build_test_games_tab,   "Test games")
        self._add_scrollable_tab(nb, self._build_genmedia_tab,     "Generate Media")
        self._add_scrollable_tab(nb, self._build_backup_tab,       "Backup & Restore")
        self._add_scrollable_tab(nb, self._build_migrate_tab,      "Migration")
        # History tab is the only one that intentionally fills its own
        # vertical space (tree + viewer panes), so it doesn't need
        # the wrapping scrollbar.
        history = self.ttk.Frame(nb)
        self._page_header(history, "History").pack(fill="x")
        self._build_logs_tab(history).pack(fill="both", expand=True)
        nb.add(history, text="History")
        self._tab_base_names.append("History")
        self._add_scrollable_tab(nb, self._build_custom_tab,       "Console")
        main_paned.add(nb, weight=4)
        main_paned.add(out_frame, weight=1)

        # Set initial sash position after the window has been painted so
        # we know the real allocated height. Target: output panel gets
        # ~160 px; notebook takes the rest. ttk.PanedWindow uses
        # ``sashpos`` (not the classic ``sash_place``).
        def _place_initial_sash():
            try:
                h = main_paned.winfo_height()
                if h > self._px(300):
                    main_paned.sashpos(0, max(self._px(200), h - self._px(160)))
            except Exception:  # noqa: BLE001 - widget race during teardown
                pass
        self.root.after(100, _place_initial_sash)

        # Status bar — grid row 1, always visible.
        # NB: self._status_var is created earlier in this method so
        # tab builders can call _set_status() during construction.
        bar = self.ttk.Frame(self.root)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 8))
        self._status_bar_frame = bar
        # width=1 prevents the label from demanding wide space when the
        # status text is long (e.g. a full CLI command string). fill="x"
        # + expand=True still give it all remaining space after the
        # right-side widgets. _set_status() truncates the text so the
        # checkboxes and buttons are never hidden.
        self._status_label = self.ttk.Label(
            bar, textvariable=self._status_var, anchor="w", width=1,
        )
        self._status_label.pack(side="left", fill="x", expand=True)
        # Right-hand controls sit in fixed grid columns so their order
        # never depends on when each one was shown:
        #   0 update Download (lazy)  1 busy bar  2 Stop  3 Show output
        # Each is gridded only while it applies, and grid_remove() keeps
        # its slot so showing it again needs no re-layout bookkeeping.
        right = self.ttk.Frame(bar)
        right.pack(side="right")
        self._status_right = right
        # Progress bar + Stop appear only while a command runs
        # (_set_busy). Without the bar the only cue that a long
        # migrate/audit is working is the streaming Output panel — a
        # hung process and a quiet one are indistinguishable.
        self._busy_bar = self.ttk.Progressbar(
            right, mode="indeterminate", length=self._px(120),
        )
        self._stop_btn = self.ttk.Button(
            right, text="Stop", command=self._stop_running, state="disabled"
        )
        # Shown only while the Output panel is hidden; when it's visible
        # its own header has a Hide button.
        self._output_toggle_btn = self.ttk.Button(
            right, text="Show output",
            command=lambda: self._toggle_output(visible=True),
        )
        if not self._output_visible:
            self._output_toggle_btn.grid(row=0, column=3, padx=(6, 0))

        self._build_sidebar(nb)

        # Ctrl+1..9 jump to notebook tabs by 1-based index. Cabinet
        # owners on touchscreens benefit from a keyboard fallback, and
        # 15 tabs means a lot of clicking otherwise. bind_all so the
        # shortcut works from any focused widget.
        for n in range(1, 10):
            self._safe_bind_all(
                f"<Control-Key-{n}>",
                lambda _evt, idx=n - 1: self._select_tab(idx),
            )

        # UI-scale keyboard shortcuts.
        # Ctrl++ / Ctrl+= → zoom in; Ctrl+- → zoom out; Ctrl+0 → reset.
        # bind_all so the shortcut works from any focused widget.
        self._safe_bind_all(
            "<Control-equal>", lambda _e: self._ui_scale_step(+0.1),
        )
        self._safe_bind_all(
            "<Control-plus>", lambda _e: self._ui_scale_step(+0.1),
        )
        self._safe_bind_all(
            "<Control-KP_Add>", lambda _e: self._ui_scale_step(+0.1),
        )
        self._safe_bind_all(
            "<Control-minus>", lambda _e: self._ui_scale_step(-0.1),
        )
        self._safe_bind_all(
            "<Control-KP_Subtract>", lambda _e: self._ui_scale_step(-0.1),
        )
        self._safe_bind_all(
            "<Control-Key-0>", lambda _e: self._set_ui_scale(1.0),
        )

        # Ctrl+` → toggle the Output panel — standard "show/hide terminal"
        # shortcut (VS Code, JetBrains). The backtick key has different
        # keysym names across Tk builds (X11 ships `grave`; some Windows
        # Tk builds, notably the Tcl/Tk that ships with Python 3.8, only
        # know `quoteleft` or `asciigrave`). Try each so the binding
        # lands on whichever the running Tk recognizes.
        for _seq in ("<Control-grave>", "<Control-quoteleft>",
                     "<Control-asciigrave>"):
            self._safe_bind_all(_seq, lambda _e: self._toggle_output())

        # Ctrl+Shift+F (Cmd+Shift+F on macOS) → toggle the system
        # quick-filter bar at the top of the window. Narrows every
        # system combobox across every tab. The shortcut is distinct
        # from Ctrl+F (output find bar) and Ctrl+1..9 (jump-to-tab) so
        # there's no muscle-memory collision.
        self._safe_bind_all(
            "<Control-F>", lambda _e: self._toggle_system_filter(),
        )
        self._safe_bind_all(
            "<Command-F>", lambda _e: self._toggle_system_filter(),
        )

        # Ctrl+F (Cmd+F on macOS) → toggle the Output panel's find bar.
        # Standard text-editor shortcut — same key opens it and Esc
        # closes it. The bind_all path means the user can be focused
        # anywhere (a tab's Entry, the Custom Command field, …) and
        # still pull the find bar up; the entry steals focus on open.
        self._safe_bind_all(
            "<Control-f>", lambda _e: self._find_open(),
        )
        self._safe_bind_all(
            "<Command-f>", lambda _e: self._find_open(),
        )

        # If the user previously hid the output pane, honor that
        # preference now (after the initial sash placement runs).
        if not self._output_visible:
            # Defer slightly so the placement helper has set the sash;
            # otherwise the captured "saved sash" would be the
            # uninitialized default.
            self.root.after(150, lambda: self._toggle_output(visible=False))

        # Right-click context menus on every Entry/Text widget — walked
        # post-construction so future tabs pick this up for free without
        # touching every call site.
        try:
            _walk_attach_context_menus(self.root, self.tk)
        except Exception:  # noqa: BLE001 — never block startup
            pass

        # Letter-key type-ahead on every dropdown — same walk-once
        # pattern as the context menus above. Cabinet systems can have
        # hundreds of games in a single Combobox; this lets a key press
        # jump straight to it instead of scrolling.
        try:
            _walk_attach_combobox_typeahead(self.root)
        except Exception:  # noqa: BLE001 — never block startup
            pass

        # If the previous session saved a last-active tab, restore it
        # now. Done at the end of layout so every tab builder has run
        # (touching a not-yet-built tab is fine — the notebook can
        # select an unrealized pane — but the user-visible result is
        # cleaner when we restore after all pages exist).
        if self._restore_page in self._tab_base_names:
            try:
                self._select_page(self._restore_page)
            except Exception:  # noqa: BLE001 - guard against teardown races
                pass
        # Build the page the session opens on (the restored page, or
        # Setup by default); every other page builds on first visit.
        try:
            self._ensure_page_built(
                self._tab_base_names[int(self._nb.index("current"))]
            )
        except Exception:  # noqa: BLE001 - page builds on next selection
            pass

    def _build_sidebar(self, nb) -> None:
        side = self.ttk.Frame(self.root, style="Sidebar.TFrame", padding=8)
        side.grid(row=0, column=0, sticky="ns", padx=(8, 0), pady=(8, 4))
        self._sidebar = side

        self._apply_toggle_btn = self.ttk.Button(
            side, command=self._toggle_apply_mode,
        )
        self._apply_toggle_btn.pack(fill="x")
        _attach_tooltip(
            self._apply_toggle_btn,
            "Controls actions that support preview / --apply. "
            "Configuration, lists and helper files can save in either mode. "
            "In Console it puts --apply in the line, or takes it out, where you can see it.",
            self.tk,
        )
        # Everything below the Apply button scrolls as one: packed beside it,
        # the page list came last and a short window (or a large UI scale)
        # squeezed it off the bottom entirely.
        nav_frame, nav_inner, self._nav_canvas = self._make_scrollable_frame(
            side, horizontal=False, style="Sidebar.TFrame",
        )
        nav_frame.pack(fill="both", expand=True)
        self._apply_hint = self._responsive_label(nav_inner, text="")
        self._apply_hint.pack(fill="x", pady=(4, 0))
        # Verbose / Save log / Show help text live in the View menu. While
        # Verbose or Save log is on, this reminder shows so it isn't
        # forgotten; packed only while it has something to say.
        self._run_settings_cue = self._responsive_label(nav_inner, text="")
        self._run_settings_cue.configure(style="SidebarHintOn.TLabel")
        self._system_heading = self.ttk.Label(
            nav_inner, text="SYSTEM", style="SidebarGroup.TLabel",
        )
        self._system_heading.pack(anchor="w", pady=(10, 1))
        self._current_system_var = self.tk.StringVar(master=self.root, value="")
        system_row = self.ttk.Frame(nav_inner, style="Sidebar.TFrame")
        system_row.pack(fill="x")
        self._current_system_combo = self.ttk.Combobox(
            system_row, textvariable=self._current_system_var,
            state="readonly", width=16,
        )
        self._current_system_combo.pack(side="left", fill="x", expand=True)
        refresh_btn = self.ttk.Button(
            system_row, text="↻", width=3,
            command=self._reload_library,
        )
        refresh_btn.pack(side="left", padx=(4, 0))
        _attach_tooltip(
            refresh_btn,
            "Reload the systems and games, e.g. after changing them outside SpinDoctor.",
            self.tk,
        )
        self._current_system_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._push_current_system(),
        )
        _attach_tooltip(
            self._current_system_combo,
            "Selects this system in every section. The few sections "
            "with their own System dropdown can still pick a different one.",
            self.tk,
        )
        self.ttk.Separator(nav_inner).pack(fill="x", pady=(8, 2))

        index_of = {name: i for i, name in enumerate(self._tab_base_names)}
        groups = [
            (title, [n for n in names if n in index_of])
            for title, names in _SIDEBAR_GROUPS
        ]
        grouped = {n for _title, names in groups for n in names}
        leftover = [n for n in self._tab_base_names if n not in grouped]
        if leftover:
            groups.append(("More", leftover))

        self._nav_var = self.tk.IntVar(master=self.root, value=0)
        self._nav_buttons: dict[str, object] = {}
        for title, names in groups:
            if not names:
                continue
            self.ttk.Label(
                nav_inner, text=title.upper(), style="SidebarGroup.TLabel",
            ).pack(anchor="w", pady=(8, 1))
            for name in names:
                btn = self.ttk.Radiobutton(
                    nav_inner, text=name, value=index_of[name],
                    variable=self._nav_var, style="Nav.Toolbutton",
                    command=lambda: self._select_tab(self._nav_var.get()),
                )
                btn.pack(fill="x")
                self._nav_buttons[name] = btn

        nb.bind("<<NotebookTabChanged>>", self._sync_nav_to_tab, add="+")
        nb.bind("<<NotebookTabChanged>>", self._gwm_autoload, add="+")
        self._global_apply_var.trace_add(
            "write", lambda *_a: self._refresh_apply_toggle(),
        )
        self._show_help_var.trace_add(
            "write", lambda *_a: self._apply_help_visibility(),
        )
        for var in (self._global_verbose_var, self._global_savelog_var):
            var.trace_add("write", lambda *_a: self._refresh_run_settings_cue())
        self._refresh_apply_toggle()
        self._refresh_run_settings_cue()

    def _refresh_run_settings_cue(self) -> None:
        on = [
            label for label, var in (
                ("Verbose output", self._global_verbose_var),
                ("Save log file", self._global_savelog_var),
            ) if var.get()
        ]
        cue = self._run_settings_cue
        if on:
            cue.configure(text="On: " + ", ".join(on) + " (View menu)")
            if not cue.winfo_manager():
                cue.pack(fill="x", pady=(4, 0), before=self._system_heading)
        else:
            cue.configure(text="")
            cue.pack_forget()

    def _push_current_system(self, *, only_blank: bool = False) -> None:
        var = getattr(self, "_current_system_var", None)
        if var is None:
            return
        system = var.get()
        if system.endswith(_NOT_IN_WHEEL_SUFFIX):
            system = system[:-len(_NOT_IN_WHEEL_SUFFIX)]
            var.set(system)
        if not system:
            return
        for var_attr, refresh_attr in _SYSTEM_FOLLOWERS:
            follower = getattr(self, var_attr, None)
            if follower is None or follower.get() == system:
                continue
            if only_blank and follower.get():
                continue
            follower.set(system)
            if refresh_attr:
                try:
                    getattr(self, refresh_attr)()
                except Exception:  # noqa: BLE001 - a stale section must not block the rest
                    pass

    def _sync_nav_to_tab(self, _event=None) -> None:
        try:
            idx = int(self._nb.index("current"))
            self._nav_var.set(idx)
            self._reveal_in_scroll_frame(self._nav_buttons[self._tab_base_names[idx]])
        except Exception:  # noqa: BLE001 - widget race during teardown
            pass

    def _toggle_apply_mode(self) -> None:
        self._global_apply_var.set(not self._global_apply_var.get())

    def _refresh_apply_toggle(self) -> None:
        if self._global_apply_var.get():
            self._apply_toggle_btn.configure(
                text="Apply changes: ON", style="ApplyOn.TButton",
            )
            self._apply_hint.configure(
                text="Supported actions write changes.\nConsole runs the line as you see it.",
                style="SidebarHintOn.TLabel",
            )
        else:
            self._apply_toggle_btn.configure(
                text="Apply changes: OFF", style="ApplyOff.TButton",
            )
            self._apply_hint.configure(
                text="Supported actions preview.\nSettings and lists can still save.\nConsole runs the line as you see it.",
                style="SidebarHint.TLabel",
            )

    def _safe_bind_all(self, sequence: str, callback) -> bool:
        """Best-effort ``root.bind_all`` that never crashes startup.

        Different Tk builds ship different keysym tables — most painfully,
        the Tcl/Tk bundled with Python 3.8 on Windows (which the frozen
        cabinet build still uses) doesn't recognize the X11 keysym
        ``grave`` for the backtick key, so a bare ``bind_all`` raises
        ``TclError`` and the whole GUI fails to construct. Keyboard
        shortcuts are conveniences, not load-bearing; swallow the error
        and let the rest of the layout finish. Returns True if the
        binding was accepted.
        """
        try:
            self.root.bind_all(sequence, callback)
            return True
        except self.tk.TclError:
            return False

    def _select_page(self, name: str) -> None:
        if name in self._tab_base_names:
            self._ensure_page_built(name)
            self._nb.select(self._tab_base_names.index(name))

    def _select_tab(self, idx: int) -> None:
        """Switch to tab at zero-based index, ignoring out-of-range."""
        if 0 <= idx < len(self._tab_base_names):
            self._ensure_page_built(self._tab_base_names[idx])
            self._nb.select(idx)

    def _on_tab_changed(self, _event=None) -> None:
        """Build a deferred page before other tab-change handlers run.

        Bound first on the notebook, so handlers bound later with
        ``add=\"+\"`` (game-wheel autoload, sidebar sync) always see the
        selected page's widgets.
        """
        try:
            page = self._tab_base_names[int(self._nb.index("current"))]
            # _select_page has tried a page that failed already; once more
            # would show its error twice.
            if page not in getattr(self, "_page_errors", {}):
                self._ensure_page_built(page)
            for refresh in getattr(self, "_page_shown", {}).get(page, ()):
                refresh()
            self._take_last_game()
            self._system_heading.configure(
                text="SYSTEM (not used here)" if page in _PAGES_WITHOUT_SYSTEM else "SYSTEM")
        except Exception:  # noqa: BLE001 - widget race during teardown
            pass

    def _when_shown(self, page: str, refresh) -> None:
        """Call *refresh* each time *page* is shown, for what other pages or programs change."""
        hooks = self.__dict__.setdefault("_page_shown", {}).setdefault(page, [])
        if refresh not in hooks:        # a page that failed is built again
            hooks.append(refresh)

    def _ensure_page_built(self, name: str) -> None:
        """Construct a deferred page's widgets the first time it is shown.

        A page that can't be built says why, and is tried again on the next visit.
        """
        if name not in (getattr(self, "_lazy_pages", None) or {}):
            return
        try:
            self._build_page(name)
        except Exception as exc:  # noqa: BLE001 - shown on the page, in Output, and in History
            self._show_page_error(name, exc)

    def _show_page_error(self, name: str, exc: Exception) -> None:
        inner, _builder = self._lazy_pages[name]
        box = self.ttk.Frame(inner, padding=12)
        self._responsive_label(
            box, text=f"This page couldn't be opened.\n{type(exc).__name__}: {exc}",
        ).pack(fill="x", pady=(0, 8))
        self.ttk.Button(
            box, text="Try again", command=lambda: self._ensure_page_built(name),
        ).pack(anchor="w")
        box.pack(fill="both", expand=True)
        self._page_errors[name] = box
        self._show_unexpected_error(type(exc), exc, exc.__traceback__)

    def _build_page(self, name: str) -> None:
        inner, builder = self._lazy_pages.pop(name)
        failed = getattr(self, "_page_errors", {}).pop(name, None)
        if failed is not None:
            failed.destroy()
        try:
            builder(inner).pack(fill="both", expand=True)
        except Exception:
            # What was built so far stays, unseen: other pages may refer to it.
            self._lazy_pages[name] = (inner, builder)
            raise
        # Eagerly built pages get context menus and type-ahead from the
        # window-wide walks at the end of _build_layout; a lazily built
        # page missed those, so scope the same walks to it now.
        try:
            _walk_attach_context_menus(inner, self.tk)
            _walk_attach_combobox_typeahead(inner)
        except Exception:  # noqa: BLE001 - cosmetic affordances only
            pass
        self._watch_game_pickers()
        # Sync the new page's pickers with the latest system scan/filter
        # and its help text with the View-menu toggle.
        try:
            self._apply_system_filter()
        except Exception:  # noqa: BLE001 - next scan repopulates
            pass
        if self._show_help_var.get():
            self._apply_help_visibility()

    def _build_all_pages(self) -> None:
        """Build every deferred page now (tests, whole-window walks)."""
        for name in list(getattr(self, "_lazy_pages", {})):
            self._build_page(name)

    def _copy_output(self) -> None:
        """Copy the current Output panel contents to the clipboard."""
        try:
            text = self._output.get("1.0", "end-1c")
        except self.tk.TclError:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        # update() forces the X11/Win32 clipboard owner to update before
        # the Tk window deletes the buffer on exit. Otherwise on Linux
        # the clipboard goes empty as soon as the GUI closes.
        self.root.update()
        self._set_status(f"Copied {len(text)} char(s) from output.")

    def _stop_wheel_changing_values(self) -> None:
        """Let the page scroll when the pointer passes a closed dropdown or number box.

        Tk's own bindings step the value instead, so scrolling a page edited
        it, or picked another system. They go for every window; an opened
        dropdown's list is a Listbox and still scrolls.
        """
        for widget_class in ("TCombobox", "TSpinbox"):
            for sequence in self.root.bind_class(widget_class):
                if any(part in sequence for part in ("Wheel", "Touchpad", "Button-4", "Button-5")):
                    self.root.unbind_class(widget_class, sequence)

    def _scroll_page_wheel(self, event):
        """Route wheels over page children, leaving native scroll controls alone."""
        widget = event.widget
        while hasattr(widget, "winfo_class"):
            if widget.winfo_class() in ("Text", "Listbox", "Treeview"):
                return
            if getattr(widget, "_spindoctor_scroll_canvas", False):
                delta = getattr(event, "delta", 0)
                if delta:
                    # Preserve multi-notch Windows wheels; macOS sends small deltas.
                    step = -int(delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
                else:
                    step = {4: -1, 5: 1}.get(getattr(event, "num", None), 0)
                if step and widget.yview() != (0.0, 1.0):
                    widget.yview_scroll(step, "units")
                    return "break"
                return
            widget = getattr(widget, "master", None)

    def _reveal_page_focus(self, event) -> None:
        # Tk also sends FocusIn to ancestors of the newly focused control.
        # Revealing a full-height page frame scrolls to its bottom before the
        # control's own event, so a first click in each section jumps the page.
        if event.widget == event.widget.focus_get():
            self._reveal_in_scroll_frame(event.widget)

    @staticmethod
    def _reveal_in_scroll_frame(widget) -> None:
        """Keep keyboard-focused controls and selected sidebar pages in view."""
        child = widget
        while hasattr(child, "master"):
            canvas = child.master
            if getattr(canvas, "_spindoctor_scroll_canvas", False):
                if not canvas.winfo_ismapped() or not widget.winfo_ismapped():
                    return
                # Measure the settled layout: a pending resize (a label
                # rewrapping at a new UI scale) would leave the control
                # short of the edge by however much it moves.
                canvas.update_idletasks()
                bounds = tuple(float(n) for n in canvas.cget("scrollregion").split())
                if len(bounds) != 4:
                    return
                for axis, total, viewport, start, size, view, move in (
                    ("y", bounds[3], canvas.winfo_height(),
                     widget.winfo_rooty() - canvas.winfo_rooty(), widget.winfo_height(),
                     canvas.yview, canvas.yview_moveto),
                    ("x", bounds[2], canvas.winfo_width(),
                     widget.winfo_rootx() - canvas.winfo_rootx(), widget.winfo_width(),
                     canvas.xview, canvas.xview_moveto),
                ):
                    if total <= viewport or (axis == "x" and size > viewport):
                        continue
                    offset = start if start < 0 else max(0, start + size - viewport)
                    if offset:
                        move(max(0, view()[0] + offset / total))
                # Go on up: a list that scrolls by itself can be out of
                # view on a page that scrolls too.
            child = canvas

    def _make_scrollable_frame(self, parent, *, horizontal=True, style="TFrame"):
        """Shared overflow handling for long pages and the sidebar's navigation."""
        container = self.ttk.Frame(parent, style=style)
        canvas = self.tk.Canvas(
            container, highlightthickness=0, width=1, height=1,
            background=self._ttk_style.lookup(style, "background"),
        )
        canvas._spindoctor_scroll_canvas = True
        vsb = self._vertical_scrollbar(container, canvas)
        vsb.pack(side="right", fill="y")
        hsb = self.ttk.Scrollbar(container, orient="horizontal", command=canvas.xview) if horizontal else None
        if hsb is not None:
            canvas.configure(xscrollcommand=hsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        inner = self.ttk.Frame(canvas, style=style)
        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def update_region(_event=None):
            width = max(canvas.winfo_width(), inner.winfo_reqwidth()) if horizontal else canvas.winfo_width()
            canvas.itemconfigure(inner_id, width=width)
            if not horizontal:
                # The nav labels set the sidebar's natural width, not its height.
                canvas.configure(width=inner.winfo_reqwidth())
            height = max(inner.winfo_reqheight(), canvas.winfo_height())
            canvas.configure(scrollregion=(0, 0, width, height))
            if height <= canvas.winfo_height():
                canvas.yview_moveto(0)
            if hsb is not None:
                if width > canvas.winfo_width():
                    if not hsb.winfo_manager():
                        hsb.pack(side="bottom", fill="x", before=canvas)
                else:
                    hsb.pack_forget()
                    canvas.xview_moveto(0)

        inner.bind("<Configure>", update_region)
        canvas.bind("<Configure>", update_region)
        return container, inner, canvas

    def _add_scrollable_tab(self, nb, builder, label: str) -> None:
        """Add a lazily built Notebook page with shared overflow handling.

        ``builder`` is one of the existing ``_build_*_tab`` callables —
        each takes a parent and returns a Frame. We wrap the result in
        a Canvas + Scrollbar so cabinet owners on 1024×768 / 1280×720
        screens can still reach options at the bottom of long tabs
        (Migrate, Curate, Tools have ~10+ rows of widgets).
        """
        container, inner, _canvas = self._make_scrollable_frame(nb)
        self._page_header(inner, label).pack(fill="x")
        # The page's own widgets are built on first selection — building
        # all 17 pages up front costs ~0.5s of Tk layout before the
        # window can paint. Cross-page readers guard with getattr for
        # exactly this reason.
        self._lazy_pages[label] = (inner, builder)

        nb.add(container, text=label)
        self._tab_base_names.append(label)

    # ── Logs tab ──────────────────────────────────────────────────────────────

    def _build_logs_tab(self, parent):
        """Persistent timeline of every command run since GUI launch.

        The bottom Output panel only shows the *current* run; it scrolls
        away the moment the next command starts. This tab keeps every
        run's full output addressable by row, so cabinet owners can
        answer "what did that dry-run actually say?" without re-running.

        Layout: tree on the left (newest first, with status / time /
        command columns), read-only viewer on the right showing the
        full output of the selected row.
        """
        frame = self.ttk.Frame(parent, padding=4)

        # The page summary already says what this is; one line covers
        # how to read it. Undo history is behind "Browse manifests / undo".
        intro = self._responsive_label(
            frame,
            text=("Click a row to see its output. Preview = it only showed what it would do, "
                  "done = finished, found problems = a check found something, "
                  "stopped = you stopped it, failed = an error. Cleared when "
                  "you close SpinDoctor."),
        )
        intro.pack(fill="x", padx=6, pady=(4, 0))

        paned = self.ttk.PanedWindow(frame, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=4, pady=4)

        # Left pane: tree of runs.
        tree_frame = self.ttk.Frame(paned)
        tree = self.ttk.Treeview(
            tree_frame, columns=("status", "time", "command"),
            show="headings", selectmode="browse",
        )
        tree.heading("status", text="Status")
        tree.heading("time", text="Started")
        tree.heading("command", text="Command")
        for column, longest in (("status", FOUND_PROBLEMS), ("time", "2000-00-00 00:00:00")):
            tree.column(column, width=self._cell_width(longest), stretch=False)
        tree.column("command", width=self._px(420), stretch=True)
        tscroll = self._vertical_scrollbar(tree_frame, tree)
        tree.pack(side="left", fill="both", expand=True)
        tscroll.pack(side="right", fill="y")
        paned.add(tree_frame, weight=1)

        # Right pane: full output of the selected run.
        viewer_frame = self.ttk.Frame(paned)
        viewer = self._make_scrolled_text(
            viewer_frame, wrap="word", font="TkFixedFont",
        )
        viewer.configure(state="disabled")
        viewer.pack(fill="both", expand=True, padx=4, pady=4)
        paned.add(viewer_frame, weight=2)

        # Stash widgets so _refresh_logs_tab() can update them.
        self._logs_tree = tree
        self._logs_viewer = viewer
        # Row → its run. A row stays while its run is in _run_history, so the
        # picked one stays picked when another command starts or ends.
        self._logs_records: "dict[str, _RunRecord]" = {}
        # The run the viewer shows, and its status when it was drawn.
        self._logs_shown: "tuple[Optional[_RunRecord], str]" = (None, "")

        def on_select(_evt) -> None:
            record = self._logs_records.get("".join(tree.selection()[:1]))
            if record is not None and record is not self._logs_shown[0]:
                self._show_record(record)

        tree.bind("<<TreeviewSelect>>", on_select)

        btn_row = self.ttk.Frame(frame)
        btn_row.pack(fill="x", padx=4, pady=(0, 4))
        # No Refresh button: the tree re-renders whenever a run starts
        # or finishes (_refresh_logs_tab).
        self.ttk.Button(
            btn_row, text="Copy selected",
            command=self._copy_selected_log,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Save selected",
            command=self._save_selected_log,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Clear in-memory log",
            command=self._clear_logs,
        ).pack(side="left", padx=6)
        # The in-memory log doesn't track manifest paths, but the
        # File → View logs & manifests modal does — and it has the
        # "Undo this run" button per manifest. Surface a shortcut here
        # so users discovering the Logs tab for the first time don't
        # have to hunt through the menu for the undo workflow.
        self.ttk.Separator(btn_row, orient="vertical").pack(
            side="left", fill="y", padx=6,
        )
        self.ttk.Button(
            btn_row, text="Browse manifests / undo",
            command=self._show_log_viewer,
        ).pack(side="left")

        # First paint.
        self._refresh_logs_tab()
        return frame

    def _refresh_logs_tab(self) -> None:
        """Bring the Logs tab tree up to date with ``self._run_history``.

        Called whenever a run starts or finishes so the tree updates
        live. Rows that are still there are changed in place, or the
        picked one would be dropped each time.
        """
        tree = getattr(self, "_logs_tree", None)
        if tree is None:
            # Tab hasn't been built yet (first call from _run_cli
            # during construction). Will catch up on next refresh.
            return
        # Newest first — cabinet owners want "what did I just do?"
        # not "what did I do an hour ago?".
        records = {f"run{id(record)}": record for record in reversed(self._run_history)}
        tree.delete(*(iid for iid in tree.get_children() if records.get(iid) is not self._logs_records[iid]))
        for at, (iid, record) in enumerate(records.items()):
            values = (record.tag(), record.started_at, record.title or record.argv_str)
            if tree.exists(iid):
                tree.item(iid, values=values)
            else:
                tree.insert("", at, iid=iid, values=values)
        self._logs_records = records
        shown, tag = self._logs_shown
        if shown is not None and shown.tag() != tag:
            self._show_record(shown)        # it has ended

    def _show_record(self, record: "_RunRecord") -> None:
        """Show *record*'s run in History. One shown again stays where you read."""
        viewer = self._logs_viewer
        again = record is self._logs_shown[0]
        at_end = viewer.yview()[1] >= 1 if again else record.exit_code is None
        top = viewer.index("@0,0") if again else "1.0"
        viewer.configure(state="normal")
        viewer.delete("1.0", "end")
        viewer.insert("end", _run_log_header(record) + _fold_long_lines(record.joined_output()))
        viewer.configure(state="disabled")
        viewer.yview(top)
        if at_end:
            viewer.see("end")
        self._logs_shown = (record, record.tag())
        self._logs_added = 0        # characters put in the viewer since

    def _add_to_record(self, record: "_RunRecord", text: str) -> None:
        """Keep *text* as output of *record*'s run, and show it when History shows that run."""
        record.append(text)
        if getattr(self, "_logs_shown", (None, ""))[0] is not record:
            return
        viewer = self._logs_viewer
        self._logs_added += len(text)
        if self._logs_added > _RUN_OUTPUT_CHARS:
            self._show_record(record)       # draws only what the record keeps
            return
        at_end = viewer.yview()[1] >= 1
        viewer.configure(state="normal")
        viewer.insert("end", _fold_long_lines(text, int(viewer.index("end-1c").split(".")[1])))
        viewer.configure(state="disabled")
        if at_end:
            viewer.see("end")

    def _selected_record(self, what: str) -> "Optional[_RunRecord]":
        tree = getattr(self, "_logs_tree", None)
        if tree is None:
            return None
        sel = tree.selection()
        if not sel:
            self._flash_validation(f"Select a row in the list, then click {what} selected.")
            return None
        return self._logs_records.get(sel[0])

    def _copy_selected_log(self) -> None:
        record = self._selected_record("Copy")
        if record is None:
            return
        text = (
            f"# {record.started_at}  [{record.tag()}]  "
            f"{record.argv_str}\n\n{record.joined_output()}"
        )
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._set_status(
            f"Copied {len(text)} characters to clipboard."
        )

    def _save_selected_log(self) -> None:
        """Write the selected log entry to a .txt file chosen by the user."""
        record = self._selected_record("Save")
        if record is None:
            return
        from tkinter import filedialog
        default_name = _default_run_log_filename(record)
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
            initialfile=default_name,
            title="Save log output",
        )
        if not path:
            return
        try:
            _write_run_log(record, Path(path))
            self._set_status(f"Saved log to {path}")
            self._record_action(f"logs export → {Path(path).name}", f"$ logs export\n  saved: {path}\n",
                                show=False)
        except OSError as exc:
            self._report_action_error("logs export", "Save failed", str(exc))

    def _clear_logs(self) -> None:
        if self._proc is not None:
            self._flash_validation(
                "A command is still running — wait for it (or Stop) "
                "before clearing the log."
            )
            return
        runs = len(self._run_history)
        if not runs or not self.messagebox.askyesno(
            "Clear the log?",
            f"This removes the {runs} row{'' if runs == 1 else 's'} in this list, with "
            f"{'its' if runs == 1 else 'their'} output. It can't be undone.\n\n"
            "Saved log files and the records that Browse manifests / undo lists stay.",
        ):
            return
        self._run_history.clear()
        self._logs_shown = (None, "")
        self._refresh_logs_tab()
        viewer = getattr(self, "_logs_viewer", None)
        if viewer is not None:
            viewer.configure(state="normal")
            viewer.delete("1.0", "end")
            viewer.configure(state="disabled")

    # ── Menubar / About / cross-tab folder helpers ────────────────────────────

    def _build_menubar(self) -> None:
        # Tk's Menu sits in a `Menu` subwidget rather than a `ttk.Menu`
        # (which doesn't exist) — but a plain Tk Menu is fine here, the
        # rest of the UI doesn't visually clash with native menubars.
        menubar = self.tk.Menu(self.root)

        file_menu = self.tk.Menu(menubar, tearoff=0)
        file_menu.add_command(
            label="Open config.json", command=self._open_config_file,
        )
        file_menu.add_command(
            label="Open SpinDoctor folder (~/.spindoctor)",
            command=self._open_spindoctor_folder,
        )
        file_menu.add_command(
            label="Open HyperSpin folder", command=self._open_hyperspin_folder,
        )
        file_menu.add_command(
            label="Open ROMs folder", command=self._open_roms_folder,
        )
        file_menu.add_separator()
        file_menu.add_command(
            label="View logs & manifests", command=self._show_log_viewer,
        )
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        # ── View menu ────────────────────────────────────────────────────────
        # UI scale + output-pane visibility. Both also have keyboard
        # shortcuts; the menu exists for discoverability.
        view_menu = self.tk.Menu(menubar, tearoff=0)

        # Output pane visibility (checkbutton, two-way bound).
        self._output_visible_var = self.tk.BooleanVar(value=self._output_visible)
        view_menu.add_checkbutton(
            label="Show output pane",
            variable=self._output_visible_var,
            command=lambda: self._toggle_output(
                visible=self._output_visible_var.get(),
            ),
            accelerator="Ctrl+`",
        )
        view_menu.add_separator()
        # Shared run settings, rarely changed, so they live here rather
        # than crowding the sidebar (which shows a reminder while Verbose
        # or Save log is on).
        for label, var in (
            ("Verbose output", self._global_verbose_var),
            ("Save log file", self._global_savelog_var),
            ("Show help text", self._show_help_var),
        ):
            view_menu.add_checkbutton(label=label, variable=var)
        view_menu.add_separator()

        # UI-scale presets (radio group). The radio var stores the scale
        # as a string ("1.0", "1.25", ...) so radiobuttons can compare it
        # by value reliably across platforms.
        self._ui_scale_var = self.tk.StringVar(value=f"{self._ui_scale:g}")
        scale_menu = self.tk.Menu(view_menu, tearoff=0)
        for preset in UI_SCALE_PRESETS:
            scale_menu.add_radiobutton(
                label=f"{preset:g}\u00d7",
                value=f"{preset:g}",
                variable=self._ui_scale_var,
                command=lambda p=preset: self._set_ui_scale(p),
            )
        view_menu.add_cascade(label="UI scale", menu=scale_menu)
        view_menu.add_command(
            label="Zoom in", accelerator="Ctrl+=",
            command=lambda: self._ui_scale_step(+0.1),
        )
        view_menu.add_command(
            label="Zoom out", accelerator="Ctrl+-",
            command=lambda: self._ui_scale_step(-0.1),
        )
        view_menu.add_command(
            label="Reset zoom", accelerator="Ctrl+0",
            command=lambda: self._set_ui_scale(1.0),
        )
        menubar.add_cascade(label="View", menu=view_menu)

        help_menu = self.tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="About SpinDoctor", command=self._show_about)
        help_menu.add_command(
            label="Keyboard shortcuts", command=self._show_keyboard_shortcuts,
        )
        help_menu.add_command(
            label="Check for updates", command=self._manual_update_check,
        )
        menubar.add_cascade(label="Help", menu=help_menu)

        self.root.configure(menu=menubar)

    def _show_about(self) -> None:
        # Plain modal — Tkinter's `Toplevel` is enough; we don't need
        # platform-native About panels (and can't easily get them through
        # tkinter without trading portability).
        win = self.tk.Toplevel(self.root)
        win.title(f"About {__app_name__}")
        win.transient(self.root)
        win.resizable(False, False)
        win.bind("<Escape>", lambda _e: win.destroy())

        body = self.ttk.Frame(win, padding=18)
        body.pack(fill="both", expand=True)

        # Show the app icon next to the title if the PNG icon loaded at
        # startup. The .ico path used on Windows won't help here — Tk's
        # PhotoImage doesn't read .ico — but the PNG fallback does.
        icon = getattr(self, "_icon_photo", None)
        header = self.ttk.Frame(body)
        header.pack(anchor="w", fill="x")
        if icon is not None:
            try:
                self.ttk.Label(header, image=icon).pack(side="left", padx=(0, 10))
            except self.tk.TclError:
                pass
        self.ttk.Label(
            header, text=f"{__app_name__}",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(side="left", anchor="w")
        self.ttk.Label(body, text=f"version {__version__}").pack(
            anchor="w", pady=(0, 8),
        )
        self.ttk.Label(
            body,
            text=("A librarian for HyperSpin + RocketLauncher arcade "
                  "cabinets — full CLI plus this Tkinter GUI launcher.\n\n"
                  "SpinDoctor is a librarian, not an installer: it does "
                  "not install HyperSpin, RocketLauncher, or any "
                  "emulator, and it does not download ROMs or BIOS."),
            wraplength=self._px(420), justify="left",
        ).pack(anchor="w")

        link_row = self.ttk.Frame(body)
        link_row.pack(anchor="w", pady=(12, 4))
        self.ttk.Button(
            link_row, text="Open project on GitHub",
            command=lambda: self._open_url(
                "https://github.com/phillram/spindoctor",
            ),
        ).pack(side="left")
        self.ttk.Button(
            link_row, text="Latest release",
            command=lambda: self._open_url(
                "https://github.com/phillram/spindoctor/releases/latest",
            ),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            link_row, text="CHANGELOG",
            command=lambda: self._open_url(
                "https://github.com/phillram/spindoctor/blob/main/CHANGELOG.md",
            ),
        ).pack(side="left", padx=6)

        self.ttk.Button(body, text="Close", command=win.destroy).pack(
            anchor="e", pady=(12, 0),
        )

    # ── Keyboard shortcuts ────────────────────────────────────────────────────

    def _show_keyboard_shortcuts(self) -> None:
        win = self.tk.Toplevel(self.root)
        win.title("Keyboard shortcuts")
        win.transient(self.root)
        win.bind("<Escape>", lambda _e: win.destroy())
        self._fit_geometry(win, 520, 460)

        body = self.ttk.Frame(win, padding=18)
        body.pack(fill="both", expand=True)

        self.ttk.Label(
            body, text="Keyboard shortcuts",
            font=("TkDefaultFont", 13, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        shortcuts = [
            ("Ctrl+1 – Ctrl+9", "Jump to sidebar page 1–9"),
            ("Ctrl+=  /  Ctrl++", "Zoom in (larger UI)"),
            ("Ctrl+-", "Zoom out (smaller UI)"),
            ("Ctrl+0", "Reset zoom to 1.0×"),
            ("Ctrl+`", "Show or hide the Output panel"),
            ("Ctrl+F", "Open the Output find bar"),
            ("Ctrl+Shift+F", "Toggle the system quick-filter bar"),
            ("Esc", "Close any open dialog"),
        ]

        grid = self.ttk.Frame(body)
        grid.pack(fill="both", expand=True, pady=(4, 0))
        for row, (keys, desc) in enumerate(shortcuts):
            self.ttk.Label(
                grid, text=keys, font=("TkFixedFont", 10, "bold"),
            ).grid(row=row, column=0, sticky="w", padx=(0, 18), pady=2)
            self.ttk.Label(grid, text=desc).grid(
                row=row, column=1, sticky="w", pady=2,
            )

        self.ttk.Button(body, text="Close", command=win.destroy).pack(
            anchor="e", pady=(12, 0),
        )

    # ── Update check ──────────────────────────────────────────────────────────

    def _run_background(self, work, on_done, on_error) -> None:
        """Run blocking work off-thread; deliver its result only through Tk."""
        results = queue.Queue(maxsize=1)

        def worker():
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - delivered on the Tk thread
                results.put((False, exc))
            else:
                results.put((True, result))

        def poll():
            try:
                if not self.root.winfo_exists():
                    return
            except Exception:  # noqa: BLE001 - window already destroyed
                return
            try:
                ok, value = results.get_nowait()
            except queue.Empty:
                self.root.after(30, poll)
                return
            (on_done if ok else on_error)(value)

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(30, poll)

    @staticmethod
    def _cli_json(args, timeout: Optional[float] = 30):
        argv = resolve_cli_command("spindoctor") + args
        proc = subprocess.run(
            argv, check=True, capture_output=True, text=True,
            timeout=timeout, creationflags=_CREATE_NO_WINDOW,
        )
        return json.loads(proc.stdout or "[]")

    def _start_update_check(self) -> None:
        """Kick off the GitHub release-tag check on a background thread.

        Runs at GUI launch — silently no-ops on opt-out via the
        ``SPINDOCTOR_NO_UPDATE_CHECK`` env var, on offline machines, on
        GitHub outages, and on any other failure. The thread is
        daemonic so it won't keep the process alive after the user
        closes the window.
        """
        # Imported lazily so the module's import cost stays out of the
        # GUI launch critical path on machines that opt out via env.
        from . import update_check

        def worker() -> None:
            try:
                result = update_check.check_for_update(__version__)
            except update_check.UpdateCheckDisabled:
                return
            except Exception:  # noqa: BLE001 — never let this kill the UI
                return
            if result is not None:
                try:
                    # Hop back to the Tk main loop before touching widgets.
                    self._call_on_tk(self._on_update_check_done, result)
                except Exception:  # noqa: BLE001 — root may be destroyed (test teardown)
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_check_done(self, result) -> None:
        if result.newer_available:
            self._set_status(
                f"Update available: {result.latest} "
                f"(running {result.current}). Help → Check for updates."
            )
            self._append_output(
                f"\n[update check] {__app_name__} {result.latest} is "
                f"available. Current: {__version__}.\n"
                f"  {result.release_url or 'https://github.com/phillram/spindoctor/releases'}\n"
            )
            # Surface a one-click Download button in the status bar so
            # users don't have to dig through the Help menu. Removed
            # automatically the first time `_set_status` runs without
            # an update message — see _clear_update_download_button.
            self._show_update_download_button(
                result.release_url
                or "https://github.com/phillram/spindoctor/releases/latest"
            )
        # When the user is up to date, stay quiet — no point cluttering
        # the output panel with an "all good" line on every launch.

    def _show_update_download_button(self, url: str) -> None:
        # Lazily-created — only built when an update is actually
        # available, so no widget overhead on up-to-date launches.
        existing = getattr(self, "_update_download_btn", None)
        if existing is not None:
            try:
                existing.destroy()
            except Exception:  # noqa: BLE001 - widget race during teardown
                pass
        btn = self.ttk.Button(
            self._status_right,
            text="Download",
            command=lambda u=url: self._open_url(u),
        )
        # Leftmost slot of the right-hand cluster, so it's the first
        # thing the eye lands on when checking the bottom bar.
        btn.grid(row=0, column=0, padx=(6, 0))
        self._update_download_btn = btn

    def _manual_update_check(self) -> None:
        """Help → Check for updates: background variant with feedback.

        The launch check runs silently on success, but a manual
        invocation should always tell the user *something* — otherwise
        clicking the menu entry feels broken when the user is up to
        date. Runs the network call on a worker thread so a slow or
        unreachable GitHub doesn't freeze the Tk main loop (a 5 s
        urllib timeout is plenty of time for the window to feel hung).
        """
        from . import update_check

        self._set_status("Checking for updates")

        def worker() -> None:
            try:
                result = update_check.check_for_update(__version__)
            except update_check.UpdateCheckDisabled as exc:
                # Capture into the closure so the main-thread handler
                # can render the messagebox without re-raising.
                self.root.after(
                    0, self._on_manual_update_disabled, str(exc),
                )
                return
            except Exception as exc:  # noqa: BLE001 — surface in UI
                self.root.after(
                    0, self._on_manual_update_failed, str(exc),
                )
                return
            self._call_on_tk(self._on_manual_update_result, result)

        threading.Thread(target=worker, daemon=True).start()

    def _on_manual_update_disabled(self, message: str) -> None:
        self._set_status("Ready.")
        self._flash_status(message)

    def _on_manual_update_failed(self, _message: str) -> None:
        self._set_status("Ready.")
        self._flash_status(
            "Update check failed: could not reach GitHub. Check your "
            "connection and try again, or visit "
            "https://github.com/phillram/spindoctor/releases/latest manually."
        )

    def _on_manual_update_result(self, result) -> None:
        self._set_status("Ready.")
        if result is None:
            self._flash_status(
                "Update check failed: could not reach GitHub. Check your "
                "connection and try again, or visit "
                "https://github.com/phillram/spindoctor/releases/latest manually."
            )
            return
        if result.newer_available:
            if self.messagebox.askyesno(
                "Update available",
                f"{__app_name__} {result.latest} is available.\n"
                f"You're running {result.current}.\n\n"
                "Open the release page in your browser?",
            ):
                self._open_url(
                    result.release_url
                    or "https://github.com/phillram/spindoctor/releases/latest",
                )
        else:
            # "You're on the latest version" doesn't need a click-through
            # — the status bar conveys it just as well.
            self._flash_status(
                f"{__app_name__} {result.current} is the latest release."
            )

    def _open_url(self, url: str) -> None:
        # webbrowser.open hands off to the OS default browser without
        # blocking the Tk main loop, so the GUI stays responsive while
        # the browser is starting up.
        import webbrowser
        webbrowser.open(url)

    def _open_path(self, path: Path, *, missing_label: str,
                   hint: str = "set the corresponding path in the Setup tab first.") -> None:
        """Open *path* in the OS's file explorer / Finder / xdg-open.

        Falls back to a warning dialog when the path doesn't exist —
        better than asking the OS to open `D:\\Arcade` on a machine
        where that drive isn't mounted, which silently no-ops on
        Windows and pops a Finder error on macOS.
        """
        if not path.exists():
            self._flash_validation(
                f"{missing_label} doesn't exist on disk: {path} — {hint}"
            )
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # noqa: S606 — user-initiated open
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])  # noqa: S603,S607
            else:
                subprocess.Popen(["xdg-open", str(path)])  # noqa: S603,S607
        except OSError as exc:
            self._report_action_error(
                "open folder",
                "Could not open folder",
                f"OS refused to open {path}:\n{exc}",
            )

    def _open_config_file(self) -> None:
        if not CONFIG_FILE.exists():
            self._flash_validation("There is no config.json yet. Saving your settings in Setup makes it.")
            return
        self._open_path(CONFIG_FILE, missing_label="config.json")

    def _open_spindoctor_folder(self) -> None:
        self._open_path(CONFIG_DIR, missing_label="~/.spindoctor")

    def _open_hyperspin_folder(self) -> None:
        cfg = load_config()
        if not cfg.hyperspin_dir:
            self._flash_validation(
                "hyperspin_dir is unset. Fill it in on the Setup tab."
            )
            return
        self._open_path(Path(cfg.hyperspin_dir), missing_label="hyperspin_dir")

    def _open_roms_folder(self) -> None:
        cfg = load_config()
        if not cfg.roms_dir:
            self._flash_validation(
                "roms_dir is unset. Fill it in on the Setup tab."
            )
            return
        self._open_path(Path(cfg.roms_dir), missing_label="roms_dir")

    def _open_system_media_folder(self, system: str) -> None:
        """Open `<hyperspin>/Media/<system>/` so the user can eyeball art.

        Used by the Audit tab so a cabinet owner spotting "missing
        wheel" or "wrong title" output can jump straight to the
        offending folder without copy-pasting paths into Explorer.
        """
        cfg = load_config()
        if not cfg.hyperspin_dir:
            self._flash_validation(
                "Set the HyperSpin folder on the Setup page first."
            )
            return
        media_dir = Path(cfg.hyperspin_dir) / "Media" / system
        self._open_path(media_dir, missing_label=f"Media/{system}")

    # ── Log / manifest viewer ─────────────────────────────────────────────────

    # Where SpinDoctor's apply-mode commands write their per-run
    # manifests. Tuple is (label, dirname under ~/.spindoctor/) — order
    # matters: newest-style categories near the top so they win the
    # default selection. The viewer scans whichever of these exist on
    # disk; users without `migrate` history just see fewer rows.
    # (label, dirname, depth) — depth=0 means "files directly inside
    # the dir"; depth=1 means "manifest.json one level deep" which is
    # how theme-apply organizes a run-folder per swap. Adding categories
    # at unusual depths is rare enough that we keep the populator
    # simple instead of accepting a callable. find-misplaced writes its
    # records into roms_dir instead, so "misplaced" is no folder.
    _LOG_CATEGORIES: tuple[tuple[str, str, int], ...] = (
        ("Migrations",     "migrations",     0),
        ("Curation",       "curation",       0),
        ("Edits",          "edits",          0),
        ("Renames",        "renames",        0),
        ("Media imports",  "media_imports",  0),
        ("Theme swaps",    "themes",         1),
        ("Misplaced ROMs", "misplaced",      0),
    )

    # Per-category undo recipes for the "Undo this run" button on the
    # Logs & Manifests viewer. Each entry maps a manifest dir name to a
    # callable that builds the argv (without the leading `spindoctor`)
    # for the matching `--undo` invocation. Each one names the manifest:
    # `--undo` alone takes the newest run, which may not be the row picked.
    _UNDO_RECIPES: dict = {
        "migrations": lambda path: ["migrate", "--undo", str(path)],
        "curation": lambda path: ["curate", "--undo", "--manifest", str(path)],
        "edits": lambda path: ["batch-edit", "--undo", str(path)],
        "renames": lambda path: ["rename", "--undo", str(path)],
        "media_imports": lambda path: ["media-scan", "--undo", "--manifest", str(path)],
        "themes": lambda path: ["theme-apply", "--undo", str(path)],
        "misplaced": lambda path: ["find-misplaced", "--undo", "--manifest", str(path)],
    }

    def _show_log_viewer(self) -> None:
        """Open a Toplevel window listing recent manifests on the left
        and showing the selected file's contents on the right.

        SpinDoctor's destructive commands write JSON / NDJSON manifests
        under ~/.spindoctor/<category>/ for `--undo` to consume. They
        also serve as an audit trail — but until now the only way to
        browse them was a file explorer + a text editor. This window
        is a quick read-only viewer for that pile.
        """
        win = self.tk.Toplevel(self.root)
        win.title(f"{__app_name__} — Logs & Manifests")
        self._fit_geometry(win, 960, 600)
        win.transient(self.root)

        # Top description so first-time users understand what the panel
        # is showing — these aren't application logs (SpinDoctor doesn't
        # have a logfile), they're per-run manifests.
        self.ttk.Label(
            win,
            text=("Per-run manifests written by SpinDoctor's apply-mode "
                  "commands (curate, migrate, batch-edit, rename, clone, "
                  "media-scan, check-videos, theme-apply, and find-misplaced). Each one is the "
                  "file `--undo` reads to reverse a run. Read-only — "
                  "use the file menu's 'Open ~/.spindoctor' to edit."),
            wraplength=self._px(920), justify="left", padding=(10, 6),
        ).pack(fill="x")

        paned = self.ttk.PanedWindow(win, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=8, pady=4)

        # ── Left pane: tree ──────────────────────────────────────────────────
        tree_frame = self.ttk.Frame(paned)
        tree = self.ttk.Treeview(
            tree_frame, columns=("modified", "size"), show="tree headings",
            selectmode="browse",
        )
        tree.heading("#0", text="File")
        tree.heading("modified", text="Modified")
        tree.heading("size", text="Size")
        tree.column("#0", width=self._px(320), stretch=True)
        tree.column("modified", width=self._px(160), stretch=False, anchor="w")
        tree.column("size", width=self._px(80), stretch=False, anchor="e")
        scrollbar = self._vertical_scrollbar(tree_frame, tree)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        paned.add(tree_frame, weight=1)

        # ── Right pane: viewer ───────────────────────────────────────────────
        viewer_frame = self.ttk.Frame(paned)
        # TkFixedFont resolves to the platform monospace default and
        # honors the user's ui_scale setting (Consolas/Menlo hard-codes
        # bypass the scale knob — papercut from earlier releases).
        viewer = self._make_scrolled_text(
            viewer_frame, wrap="none", font="TkFixedFont",
        )
        viewer.configure(state="disabled")
        viewer.pack(fill="both", expand=True, padx=4, pady=4)
        paned.add(viewer_frame, weight=2)

        # Path → file text. Cached so re-clicking a row doesn't re-read
        # disk, until Refresh: an undo can write to a manifest.
        loaded: dict[str, str] = {}
        # Tree iid → (manifest path, category dirname).
        item_meta: dict[str, tuple] = {}

        def add_group(at, label: str, dirname: str, files: list[tuple]) -> None:
            """Show *files*, ``(path, its stat)`` each, as the group at index *at*."""
            from . import themes as themes_mod

            if not files:
                return
            cat_iid = tree.insert(
                "", at, text=f"{label}  ({len(files)})",
                values=("", ""), open=True,
            )
            for f, stat in files:
                undone = dirname == "themes" and themes_mod.is_undone(f)
                iid = tree.insert(
                    cat_iid, "end", text=self._manifest_label(f) + (" (undone)" if undone else ""),
                    values=(
                        self._format_mtime(stat.st_mtime),
                        self._format_bytes(stat.st_size),
                    ),
                )
                item_meta[iid] = (f, dirname)
                if f == picked[0]:
                    tree.selection_set(iid)

        def misplaced_records() -> list[tuple]:
            from .misplaced import list_misplaced_manifests

            roms_dir = load_config().roms_dir
            files = [(p, p.stat()) for p in list_misplaced_manifests(Path(roms_dir))] if roms_dir else []
            return sorted(files, key=lambda f: f[1].st_mtime, reverse=True)

        asked = [0]     # which populate() the rows are for
        picked: list = [None]       # the record whose row stays picked

        def populate(_rc=None) -> None:
            if not win.winfo_exists():
                return      # closed while an undo ran
            picked[0] = item_meta.get((tree.selection() or [""])[0], (None,))[0]
            viewer.configure(state="normal")
            viewer.delete("1.0", "end")
            viewer.configure(state="disabled")
            tree.delete(*tree.get_children())
            item_meta.clear()
            loaded.clear()
            asked[0] += 1
            this = asked[0]

            def add_misplaced(at, label: str, files: list[tuple]) -> None:
                if asked[0] != this or not win.winfo_exists():
                    return
                add_group(at, label, "misplaced", files)
                if not tree.get_children():
                    tree.insert(
                        "", "end",
                        text="No manifests yet — run something with --apply.",
                        values=("", ""),
                    )

            for label, dirname, depth in self._LOG_CATEGORIES:
                cat_dir = CONFIG_DIR / dirname
                if dirname == "misplaced":
                    # In the ROM folder, maybe on a network drive that is asleep.
                    add = functools.partial(add_misplaced, len(tree.get_children()), label)
                    self._run_background(misplaced_records, add, lambda _exc, add=add: add([]))
                    continue
                elif not cat_dir.exists():
                    continue
                elif depth == 0:
                    candidates = (p for p in cat_dir.iterdir()
                                  if p.is_file())
                else:
                    # depth=1: subdir-per-run with a manifest.json
                    # inside (theme-apply layout). The manifest.json
                    # is what the Undo command consumes, so that's
                    # what the user sees in the tree.
                    candidates = (sub / "manifest.json"
                                  for sub in cat_dir.iterdir()
                                  if sub.is_dir()
                                  and (sub / "manifest.json").exists())
                files = sorted(
                    candidates,
                    # A theme run's undo writes to its manifest.
                    key=(lambda p: numbered_path_key(p.parent)) if depth else (lambda p: p.stat().st_mtime),
                    reverse=True,
                )
                add_group("end", label, dirname, [(f, f.stat()) for f in files])

        def on_select(_evt) -> None:
            sel = tree.selection()
            if not sel:
                return
            meta = item_meta.get(sel[0])
            if meta is None:
                return
            path, _dirname = meta
            key = str(path)
            if key not in loaded:
                try:
                    loaded[key] = path.read_text(
                        encoding="utf-8", errors="replace",
                    )
                except OSError as exc:
                    loaded[key] = f"[could not read {path}]\n{exc}"
            viewer.configure(state="normal")
            viewer.delete("1.0", "end")
            # Header line shows the absolute path so the viewer pane is
            # self-describing if the user takes a screenshot.
            viewer.insert("end", f"# {path}\n\n")
            viewer.insert("end", loaded[key])
            viewer.configure(state="disabled")

        tree.bind("<<TreeviewSelect>>", on_select)

        # ── Bottom button row ────────────────────────────────────────────────
        btn_row = self.ttk.Frame(win)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        self.ttk.Button(
            btn_row, text="Refresh", command=populate,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Undo this run",
            command=lambda: self._undo_selected_manifest(tree, item_meta, populate),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Show diff",
            command=lambda: self._show_manifest_diff(tree, item_meta),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Revert just <SYSTEM>",
            command=lambda: self._revert_system_from_manifest(tree, item_meta, populate),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Open in file explorer",
            command=lambda: self._open_selected_manifest_in_explorer(
                tree, item_meta,
            ),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Open ~/.spindoctor",
            command=self._open_spindoctor_folder,
        ).pack(side="left", padx=6)
        self.ttk.Button(btn_row, text="Close", command=win.destroy).pack(
            side="right",
        )
        needed = sum(b.winfo_reqwidth() + 12 for b in btn_row.winfo_children()) + self._px(20)
        if needed > self._px(960):      # large text
            self._fit_geometry(win, needed * 1000 // self._px(1000), 600)

        populate()

    def _selected_manifest(self, tree, item_meta, *, title, message):
        sel = tree.selection()
        if not sel:
            self.messagebox.showinfo(title, message)
            return None
        meta = item_meta.get(sel[0])
        if meta is None:
            self.messagebox.showinfo(
                "Pick a file",
                "Selected row is a category folder. Pick a specific "
                "manifest underneath it.",
            )
        return meta

    @staticmethod
    def _manifest_label(path: Path) -> str:
        """What tells *path*'s run from the others: every theme run's record
        has the same file name, in a folder of its own."""
        return path.parent.name if path.name == "manifest.json" else path.name

    def _undo_record(self, path: Path, key: Optional[str], title: str) -> Optional[dict]:
        """The undo record at *path*, or None after a message that says why not."""
        from ._undo import read_record

        try:
            return read_record(path, key)
        except FileNotFoundError:
            self.messagebox.showinfo(
                "Nothing to undo",
                f"The record of this run is gone: {self._manifest_label(path)}\n\n"
                "A run that was undone has no record any more. Click Refresh to update the list.",
            )
        except (OSError, ValueError) as exc:
            self.messagebox.showerror(title, str(exc))
        return None

    def _undo_selected_manifest(self, tree, item_meta: dict, refresh=None) -> None:
        """Run the matching `--undo` command for the selected manifest, from
        the recipe in ``_UNDO_RECIPES`` for its category."""
        from . import themes as themes_mod

        meta = self._selected_manifest(
            tree, item_meta, title="Nothing selected",
            message="Pick a manifest from the tree first.",
        )
        if meta is None:
            return
        path, dirname = meta
        recipe = self._UNDO_RECIPES.get(dirname)
        if recipe is None:
            self.messagebox.showwarning(
                "No undo for this category",
                f"Undo isn't wired up for the '{dirname}' manifest "
                "type. Open the file in your editor and reverse the "
                "changes manually, or see Help → About for where to "
                "find the documentation.",
            )
            return
        name = self._manifest_label(path)
        record = self._undo_record(path, "moves" if dirname == "curation" else None, "Can't undo this run")
        if record is None:
            return
        if dirname == "themes" and themes_mod.is_undone(path):
            self.messagebox.showinfo("Nothing to undo", f"This run was undone already: {name}")
            return
        if dirname == "curation":
            what = (f"Put back the {len(record.get('moves') or [])} file(s) that this run took out of "
                    f"{record.get('system') or 'a system it does not name'}?\n\nRecord: {name}")
        else:
            what = f"Run the matching `--undo` command for {name}?"
        if not self.messagebox.askyesno(
            "Confirm undo",
            f"{what}\n\n"
            "This restores files right away, even with Apply changes "
            "off: undo has no preview. "
            "Output streams to the panel below the tree window. "
            "Most undos are themselves reversible by re-running the "
            "original apply, but back up first if you're unsure.",
        ):
            return
        argv = recipe(path)
        if self._global_apply_var.get():
            argv = argv + ["--apply"]
        self._run_cli("spindoctor", argv, on_complete=refresh)

    def _open_selected_manifest_in_explorer(
        self, tree, item_meta: dict,
    ) -> None:
        sel = tree.selection()
        if not sel:
            return
        meta = item_meta.get(sel[0])
        if meta is None:
            return
        path, _dirname = meta
        if path is None or not path.exists():
            return
        # Open the *parent* — the file selected handler already showed
        # the contents, so what's useful here is "show me where this
        # lives so I can poke around its siblings".
        self._open_path(path.parent, missing_label=str(path.parent))

    def _show_manifest_diff(self, tree, item_meta: dict) -> None:
        """Render the selected manifest's recorded changes as a readable
        before/after table instead of raw JSON.

        Handles theme-apply manifests (source → target swaps) and
        migration manifests (component → from/to moves). Other manifest
        types fall back to a nicely formatted JSON view.
        """
        import json as _json

        meta = self._selected_manifest(
            tree, item_meta, title="Pick a row first",
            message="Select a manifest from the tree, then click Show diff.",
        )
        if meta is None:
            return
        path, dirname = meta
        data = self._undo_record(
            path, {"themes": "swaps", "migrations": "moves"}.get(dirname), "Could not read manifest")
        if data is None:
            return

        win = self.tk.Toplevel(self.root)
        win.title(f"Diff — {path.name}")
        self._fit_geometry(win, 960, 540)
        win.transient(self.root)

        self.ttk.Label(
            win,
            text=f"Changes recorded in {path.name}",
            font=("TkDefaultFont", 10, "bold"),
            padding=(10, 6),
        ).pack(anchor="w")
        self.ttk.Label(
            win,
            text=f"Timestamp: {data.get('timestamp', 'unknown')}",
            foreground=_FG_DIM, padding=(10, 0),
        ).pack(anchor="w")

        tree_frame = self.ttk.Frame(win)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=4)

        if dirname == "themes" and "swaps" in data:
            cols = ("scope", "bucket", "source", "target")
            diff_tree = self.ttk.Treeview(
                tree_frame, columns=cols, show="headings",
            )
            diff_tree.heading("scope", text="Scope")
            diff_tree.heading("bucket", text="Bucket")
            diff_tree.heading("source", text="Source file")
            diff_tree.heading("target", text="Target path (overwritten)")
            diff_tree.column("scope", width=self._px(120), stretch=False)
            diff_tree.column("bucket", width=self._px(110), stretch=False)
            diff_tree.column("source", width=self._px(200), stretch=False)
            diff_tree.column("target", width=self._px(460), stretch=True)
            for swap in data["swaps"]:
                diff_tree.insert("", "end", values=(
                    swap.get("target_scope", ""),
                    swap.get("target_bucket", ""),
                    Path(swap.get("source", "")).name,
                    swap.get("target", ""),
                ))
            n = len(data["swaps"])
            self.ttk.Label(
                win, text=f"{n} swap(s) recorded.",
                padding=(10, 4),
            ).pack(anchor="w")

        elif dirname == "migrations" and "moves" in data:
            cols = ("component", "from_path", "to_path")
            diff_tree = self.ttk.Treeview(
                tree_frame, columns=cols, show="headings",
            )
            diff_tree.heading("component", text="Component")
            diff_tree.heading("from_path", text="From")
            diff_tree.heading("to_path", text="To")
            diff_tree.column("component", width=self._px(120), stretch=False)
            diff_tree.column("from_path", width=self._px(380), stretch=True)
            diff_tree.column("to_path", width=self._px(380), stretch=True)
            for move in data["moves"]:
                diff_tree.insert("", "end", values=(
                    move.get("component", ""),
                    move.get("src", ""),
                    move.get("dest", ""),
                ))

        else:
            # Generic: render keys as rows.
            cols = ("key", "value")
            diff_tree = self.ttk.Treeview(
                tree_frame, columns=cols, show="headings",
            )
            diff_tree.heading("key", text="Field")
            diff_tree.heading("value", text="Value")
            diff_tree.column("key", width=self._px(180), stretch=False)
            diff_tree.column("value", width=self._px(720), stretch=True)
            for k, v in data.items():
                if isinstance(v, (list, dict)):
                    display = _json.dumps(v, indent=2)[:200]
                else:
                    display = str(v)
                diff_tree.insert("", "end", values=(k, display))

        vsb = self._vertical_scrollbar(tree_frame, diff_tree)
        diff_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.ttk.Button(win, text="Close", command=win.destroy).pack(
            anchor="e", padx=8, pady=(0, 8),
        )

    def _revert_system_from_manifest(self, tree, item_meta: dict, refresh=None) -> None:
        """Open a dialog to pick one system from a theme-apply manifest
        and revert only that system's swaps, leaving all other wheels
        untouched.

        Only available for Theme swaps manifests — other manifest types
        don't have per-system scope so the button shows an info message
        for those.
        """
        meta = self._selected_manifest(
            tree, item_meta, title="Pick a row first",
            message="Select a theme-apply manifest from the tree first.",
        )
        if meta is None:
            return
        path, dirname = meta
        if dirname != "themes":
            self.messagebox.showinfo(
                "Theme manifests only",
                "Per-system revert is only available for Theme swaps "
                "manifests. Select a row under the 'Theme swaps' category.",
            )
            return

        if self._undo_record(path, "swaps", "Could not read manifest") is None:
            return
        from . import themes as themes_mod
        systems = themes_mod.list_systems_in_manifest(path)
        if not systems:
            self.messagebox.showwarning(
                "No systems found",
                f"Could not read system names from {self._manifest_label(path)}.",
            )
            return

        # Small dialog: label + listbox + OK/Cancel.
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Revert just one system")
        self._fit_geometry(dialog, 380, 260)
        dialog.transient(self.root)
        dialog.resizable(False, False)

        self.ttk.Label(
            dialog,
            text=(f"Pick the system to revert from\n{self._manifest_label(path)}.\n\n"
                  "Only that system's files will be restored from the\n"
                  "backup — all other wheels are left as-is."),
            wraplength=self._px(350), justify="left", padding=(12, 8),
        ).pack(fill="x")

        lb_frame = self.ttk.Frame(dialog)
        lb_frame.pack(fill="both", expand=True, padx=12)
        lb = self.tk.Listbox(lb_frame, selectmode="single", height=6)
        for s in systems:
            lb.insert("end", s)
        lb.selection_set(0)
        lb_sb = self._vertical_scrollbar(lb_frame, lb)
        lb.pack(side="left", fill="both", expand=True)
        lb_sb.pack(side="right", fill="y")

        chosen: list = []

        def _ok() -> None:
            sel_idx = lb.curselection()
            if not sel_idx:
                return
            chosen.append(lb.get(sel_idx[0]))
            dialog.destroy()

        btn_row = self.ttk.Frame(dialog)
        btn_row.pack(fill="x", padx=12, pady=(4, 10))
        self.ttk.Button(btn_row, text="Revert", command=_ok).pack(side="left")
        self.ttk.Button(
            btn_row, text="Cancel", command=dialog.destroy,
        ).pack(side="left", padx=6)

        dialog.wait_window()

        if not chosen:
            return
        system = chosen[0]
        if not self.messagebox.askyesno(
            "Confirm per-system revert",
            f"Revert '{system}' files from {self._manifest_label(path)}?\n\n"
            "Only that system's overwritten files will be restored. "
            "Other wheels are untouched.",
        ):
            return
        self._run_cli(
            "spindoctor",
            ["theme-apply", "--undo", str(path), "--revert-system", system],
            on_complete=refresh,
        )

    @staticmethod
    def _format_mtime(ts: float) -> str:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _format_bytes(n: int) -> str:
        return _format_bytes_util(n)

    # ── Theme browser ─────────────────────────────────────────────────────────

    def _show_theme_browser(self) -> None:
        """Open a Toplevel window inventorying HyperSpin frontend art.

        Shells out to ``spindoctor.themes.scan_frontend_art`` so the
        scanner logic stays testable without Tk. Each row is a
        :class:`ThemeAsset`; double-clicking (or Enter) opens the
        file in the OS image viewer so users can eyeball whether
        a "specialA1.png" really is the Xbox glyph they want to swap.
        """
        win = self.tk.Toplevel(self.root)
        win.title(f"{__app_name__} — HyperSpin theme browser")
        self._fit_geometry(win, 1080, 600)
        win.transient(self.root)

        self.ttk.Label(
            win,
            text=("Inventory of HyperSpin frontend overlay art — the "
                  "controller-hint glyphs at the bottom of the cabinet UI. "
                  "Walks <hyperspin>/Media/Frontend/Images/ and every "
                  "system's Special A / Special B folders. Double-click "
                  "(or press Enter) to open the file in your OS image "
                  "viewer. Use Filter to narrow the list — type 'xbox', "
                  "'arcade', etc."),
            wraplength=self._px(1060), justify="left", padding=(10, 6),
        ).pack(fill="x")

        # ── Filter row ────────────────────────────────────────────────
        filter_row = self.ttk.Frame(win)
        filter_row.pack(fill="x", padx=8, pady=2)
        self.ttk.Label(filter_row, text="Filter").pack(side="left")
        filter_var = self.tk.StringVar()
        filter_entry = self.ttk.Entry(
            filter_row, textvariable=filter_var,
        )
        filter_entry.pack(side="left", fill="x", expand=True, padx=6)
        count_var = self.tk.StringVar(value="Loading")
        self.ttk.Label(filter_row, textvariable=count_var, width=24).pack(
            side="right",
        )

        # ── Tree ──────────────────────────────────────────────────────
        tree_frame = self.ttk.Frame(win)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=4)
        tree = self.ttk.Treeview(
            tree_frame,
            columns=("scope", "bucket", "kind", "size", "modified"),
            show="tree headings", selectmode="browse",
        )
        tree.heading("#0", text="File")
        tree.heading("scope", text="Scope")
        tree.heading("bucket", text="Bucket")
        tree.heading("kind", text="Kind")
        tree.heading("size", text="Size")
        tree.heading("modified", text="Modified")
        tree.column("#0", width=self._px(320), stretch=True)
        tree.column("scope", width=self._px(140), stretch=False)
        tree.column("bucket", width=self._px(140), stretch=False)
        tree.column("kind", width=self._px(60), stretch=False, anchor="w")
        tree.column("size", width=self._px(80), stretch=False, anchor="e")
        tree.column("modified", width=self._px(140), stretch=False, anchor="w")
        scrollbar = self._vertical_scrollbar(tree_frame, tree)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # iid → ThemeAsset, used by the open-in-viewer / open-folder
        # handlers. Tree text is the file *name* not the full path so
        # the column width stays manageable; we look the path back up
        # from this dict on selection.
        item_assets: dict = {}
        # All assets, unfiltered. Re-rendered when the filter box
        # changes — no re-scan needed since this is a pure in-memory
        # filter pass.
        all_assets: list = []

        def render(filtered) -> None:
            tree.delete(*tree.get_children())
            item_assets.clear()
            for a in filtered:
                iid = tree.insert(
                    "", "end", text=a.path.name,
                    values=(
                        a.scope, a.bucket, a.kind,
                        self._format_bytes(a.size_bytes),
                        a.modified.strftime("%Y-%m-%d %H:%M"),
                    ),
                )
                item_assets[iid] = a
            count_var.set(
                f"{len(filtered)} of {len(all_assets)} file(s)"
            )

        filter_state = {"timer": None, "text": None}

        def apply_filter(_evt=None) -> None:
            from . import themes as themes_mod
            filter_state["timer"] = None
            kw = filter_var.get().strip()
            filter_state["text"] = kw
            filtered = themes_mod.filter_assets(all_assets, keyword=kw or None)
            render(filtered)

        def schedule_filter(_evt=None) -> None:
            if filter_state["timer"] is not None:
                win.after_cancel(filter_state["timer"])
                filter_state["timer"] = None
            if filter_var.get().strip() != filter_state["text"]:
                filter_state["timer"] = win.after(120, apply_filter)

        filter_entry.bind("<KeyRelease>", schedule_filter)

        def open_selected(_evt=None) -> None:
            sel = tree.selection()
            if not sel:
                return
            asset = item_assets.get(sel[0])
            if asset is None:
                return
            # Re-uses the same cross-platform opener as the File menu
            # shortcuts; the OS picks the right image viewer.
            self._open_path(asset.path, missing_label=str(asset.path))

        def open_folder() -> None:
            sel = tree.selection()
            if not sel:
                self.messagebox.showinfo(
                    "Pick a row first",
                    "Click a row in the table, then click Open folder.",
                )
                return
            asset = item_assets.get(sel[0])
            if asset is None:
                return
            self._open_path(
                asset.path.parent, missing_label=str(asset.path.parent),
            )

        tree.bind("<Double-Button-1>", open_selected)
        tree.bind("<Return>", open_selected)

        # ── Worker thread for the scan itself ─────────────────────────
        def worker() -> None:
            from . import themes as themes_mod
            try:
                cfg = load_config()
                assets = themes_mod.scan_frontend_art(cfg)
                has_swfs = themes_mod.has_swf_themes(cfg)
            except Exception as exc:  # noqa: BLE001 — surface in UI
                self._call_on_tk(on_scan_failed, str(exc) or type(exc).__name__)
                return
            self._call_on_tk(on_scan_done, assets, has_swfs)

        def on_scan_failed(why: str) -> None:
            if not win.winfo_exists():
                return
            count_var.set("The scan failed")
            self._report_action_error(
                "theme browser", "Could not list the theme art",
                f"{why}\n\nCheck the HyperSpin folder in Setup, then click Refresh.",
            )

        def on_scan_done(assets, has_swfs) -> None:
            if not win.winfo_exists():
                return
            all_assets.clear()
            all_assets.extend(assets)
            apply_filter()
            if not assets:
                self._append_output(
                    "\n[theme browser] No PNG/JPG/etc. overlays found "
                    "under <hyperspin>/Media/Frontend or any "
                    "<system>/Images/Special A|B folder.\n"
                )
            if has_swfs:
                self._append_output(
                    "\n[theme browser] Heads-up: your Main Menu folder "
                    "contains .swf / .zip theme files — those embed "
                    "glyph art that SpinDoctor can't edit.\n"
                )

        def start_scan() -> None:
            count_var.set("Loading")
            threading.Thread(target=worker, daemon=True).start()

        # ── Bottom button row ─────────────────────────────────────────
        btn_row = self.ttk.Frame(win)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        self.ttk.Button(
            btn_row, text="Open in image viewer",
            command=open_selected,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Open containing folder",
            command=open_folder,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Apply replacement pack",
            command=self._show_theme_apply,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Refresh", command=start_scan,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Close", command=win.destroy,
        ).pack(side="right")

        start_scan()

    def _show_theme_apply(self) -> None:
        """Open a Toplevel that runs `theme-apply` against a user-picked
        source directory.

        Two-step UI: pick a folder + scope, click Plan to see the dry-
        run table, then Apply to commit. Apply writes a manifest under
        ``~/.spindoctor/themes/`` that the Logs & Manifests viewer's
        Undo this run button can reverse later.
        """
        win = self.tk.Toplevel(self.root)
        win.title(f"{__app_name__} — Apply theme replacement pack")
        self._fit_geometry(win, 960, 600)
        win.transient(self.root)

        self.ttk.Label(
            win,
            text=("Replace HyperSpin frontend overlay art with a "
                  "community pack. Pick the folder containing the "
                  "replacement images (PNGs/JPGs etc.); SpinDoctor "
                  "looks up each filename in the cabinet's Frontend / "
                  "Special A / Special B folders and copies the "
                  "source over each match. Every overwritten file is "
                  "backed up so the run is reversible via the Logs & "
                  "Manifests viewer."),
            wraplength=self._px(940), justify="left", padding=(10, 6),
        ).pack(fill="x")

        # ── Source folder picker ──────────────────────────────────────
        src_row = self.ttk.Frame(win)
        src_row.pack(fill="x", padx=8, pady=2)
        self.ttk.Label(src_row, text="Source folder").pack(side="left")
        src_var = self.tk.StringVar()
        self.ttk.Entry(
            src_row, textvariable=src_var,
        ).pack(side="left", fill="x", expand=True, padx=6)
        self.ttk.Button(
            src_row, text="Browse",
            command=lambda: self._browse_backup_dir(
                src_var, "Pick theme replacement folder",
            ),
        ).pack(side="left")

        # ── Target scope ──────────────────────────────────────────────
        scope_row = self.ttk.Frame(win)
        scope_row.pack(fill="x", padx=8, pady=2)
        self.ttk.Label(scope_row, text="Target scope").pack(side="left")
        scope_var = self.tk.StringVar(value="all")
        self.ttk.Combobox(
            scope_row, textvariable=scope_var,
            values=["all", "frontend", *getattr(self, "_system_scan", ((), frozenset()))[0]],
            state="normal", width=28,
        ).pack(side="left", padx=6)
        self.ttk.Label(
            scope_row,
            text=("'all' = every match; 'frontend' = only "
                  "Media/Frontend/Images; a system name = that "
                  "system's Special A/B; comma-separated names = "
                  "multiple systems at once (e.g. 'MAME,Sega Naomi')."),
            foreground=_FG_DIM, wraplength=self._px(580), justify="left",
        ).pack(side="left", padx=6)

        # ── Plan tree ─────────────────────────────────────────────────
        tree_frame = self.ttk.Frame(win)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=4)
        tree = self.ttk.Treeview(
            tree_frame, columns=("scope", "bucket", "target"),
            show="tree headings",
        )
        tree.heading("#0", text="Source filename")
        tree.heading("scope", text="Scope")
        tree.heading("bucket", text="Bucket")
        tree.heading("target", text="Target path")
        tree.column("#0", width=self._px(240), stretch=True)
        tree.column("scope", width=self._px(140), stretch=False)
        tree.column("bucket", width=self._px(130), stretch=False)
        tree.column("target", width=self._px(420), stretch=True)
        tscroll = self._vertical_scrollbar(tree_frame, tree)
        tree.pack(side="left", fill="both", expand=True)
        tscroll.pack(side="right", fill="y")

        status_var = self.tk.StringVar(
            value="Pick a source folder and click Plan to preview the swaps.",
        )
        self.ttk.Label(
            win, textvariable=status_var, padding=(10, 4),
            wraplength=self._px(940), justify="left",
        ).pack(fill="x")

        # State carried between Plan and Apply.
        plans_holder: list = []
        planned_for: list = []      # the source folder and scope as typed then

        def run_plan() -> None:
            from . import themes as themes_mod
            src = src_var.get().strip()
            if not src:
                self.messagebox.showwarning(
                    "Source folder required",
                    "Pick the folder containing the replacement images "
                    "first (Browse).",
                )
                return
            src_path = Path(src)
            if not src_path.exists():
                self.messagebox.showerror(
                    "Folder not found",
                    f"{src_path} doesn't exist.",
                )
                return

            cfg = load_config()
            scope = scope_var.get().strip()
            # Comma-separated → multi-system; "frontend"/"all"/blank → target.
            systems_arg = None
            target_arg = None
            if scope.lower() not in ("", "all"):
                if scope.lower() == "frontend":
                    target_arg = "frontend"
                elif "," in scope:
                    systems_arg = [s.strip() for s in scope.split(",") if s.strip()]
                else:
                    target_arg = scope

            # Both folders are read off the Tk thread. Until the plan is in,
            # Apply would still carry out the last one.
            plan_btn.configure(state="disabled")
            apply_btn.configure(state="disabled")
            status_var.set("Looking for matching files")

            def finish(show, value) -> None:
                if not win.winfo_exists():
                    return
                plan_btn.configure(state="normal")
                apply_btn.configure(state="normal")
                show(value)

            def failed(exc) -> None:
                status_var.set("The plan failed.")
                self.messagebox.showerror(
                    "Plan failed", f"{type(exc).__name__}: {exc}",
                )

            def look() -> tuple:
                named = systems_arg or ([target_arg] if target_arg else [])
                return (themes_mod.plan_apply(cfg, src_path, target=target_arg, systems=systems_arg),
                        themes_mod.scopes_without_art(cfg, named))

            self._run_background(
                look,
                lambda found: finish(lambda value: show_plan(*value, src_path, scope), found),
                lambda exc: finish(failed, exc),
            )

        def show_plan(plans, unknown: list, src_path: Path, scope: str) -> None:
            tree.delete(*tree.get_children())
            plans_holder.clear()
            plans_holder.extend(plans)
            planned_for[:] = [str(src_path), scope]
            left_out = (
                f"Left out, as the cabinet has no Special A or Special B pictures under this name: "
                f"{', '.join(unknown)}. Check the spelling."
            ) if unknown else ""
            to_commit = ("Click Apply to commit" if self._global_apply_var.get()
                         else "To commit, turn on Apply changes and click Apply")
            for p in plans:
                tree.insert(
                    "", "end", text=p.source.name,
                    values=(p.target_scope, p.target_bucket,
                            str(p.target)),
                )
            if plans:
                status_var.set(
                    f"{len(plans)} swap(s) planned. {to_commit} — every "
                    f"overwritten file is backed up first. {left_out}"
                )
            else:
                status_var.set(
                    f"{left_out} "
                    "No filename matches between the source pack and "
                    "your cabinet's frontend art. Either the pack is "
                    "for a different layout or the filenames don't "
                    "line up. Open the Theme browser to see what your "
                    "cabinet has."
                )

            # Mirror plan results to the Output panel and Logs tab so
            # users can answer "what would that plan have swapped?" after
            # closing this window, and the row shows in the Logs timeline.
            scope_label = scope or "all"
            argv_display = f"theme-apply plan ← {src_path.name}  (scope: {scope_label})"
            record = _RunRecord(
                started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                argv_str=argv_display,
                dry_run=True,
            )
            header = (
                f"\n=== DRY RUN ===\n"
                f"$ theme-apply plan ← {src_path}\n"
                f"Target scope: {scope_label}\n\n"
                + (f"{left_out}\n\n" if left_out else "")
            )
            self._append_output(header)
            record.append(header)
            if plans:
                for p in plans:
                    line = (
                        f"  {p.source.name}  →  {p.target}"
                        f"  [{p.target_scope} / {p.target_bucket}]\n"
                    )
                    self._append_output(line)
                    record.append(line)
                footer = (
                    f"\n=== DRY RUN COMPLETE ({len(plans)} swap(s) planned) — "
                    f"nothing written. {to_commit}. ===\n"
                )
            else:
                footer = "\n=== DRY RUN COMPLETE — no matches. ===\n"
            self._append_output(footer)
            record.append(footer)
            record.exit_code = 0
            self._run_history.append(record)
            self._refresh_logs_tab()
            self._set_status(
                f"Dry run: {len(plans)} swap(s) planned. "
                "View details in Output or the History tab."
            )

        def run_apply() -> None:
            from . import themes as themes_mod
            if not plans_holder:
                self.messagebox.showinfo(
                    "Nothing to apply",
                    "Click Plan first. If the planned table is empty, "
                    "there are no matches to apply.",
                )
                return
            src = src_var.get().strip()
            if planned_for != [str(Path(src)) if src else "", scope_var.get().strip()]:
                self.messagebox.showinfo(
                    "Plan again",
                    "The source folder or the target scope is not the one this plan was made for. "
                    "Click Plan to see what would be replaced now.",
                )
                return
            if not self._global_apply_var.get():
                self.messagebox.showinfo(
                    "Apply changes is off",
                    "Nothing was written. Turn on Apply changes (top left of the main window), "
                    "then click Apply again.",
                )
                return
            if self._refused_as_busy():
                return
            # Guard against double-click: the messagebox spins the event loop,
            # so a second click could register before the first run's worker
            # thread starts. Two concurrent threads doing file copies
            # would corrupt the manifest. Disabled before the question;
            # re-enabled on No, or in _on_done's finally clause. Plan too:
            # when it's done it re-enables Apply.
            apply_btn.configure(state="disabled")
            plan_btn.configure(state="disabled")
            if not self.messagebox.askyesno(
                "Confirm apply",
                f"Replace {len(plans_holder)} file(s) on disk? Every "
                "overwritten file is backed up under "
                "~/.spindoctor/themes/ — reversible via the Logs & "
                "Manifests viewer (or `theme-apply --undo latest`).",
            ):
                apply_btn.configure(state="normal")
                plan_btn.configure(state="normal")
                return
            # apply_plan does the actual disk copies — on a big theme pack
            # this can take many seconds. Run it on a worker thread so
            # the Tk event loop keeps drawing; marshal results back to
            # the main thread via _call_on_tk(…) (Tk widget calls are
            # only safe from the main thread).
            self._set_status(
                f"Applying {len(plans_holder)} theme swap(s)"
            )
            _apply_started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._file_job = "Applying a theme pack"

            def _worker(plans=list(plans_holder)):
                try:
                    return themes_mod.apply_plan(plans), None
                except Exception as exc:  # noqa: BLE001 — surface in UI
                    return None, exc

            def _on_done(result, exc):
                self._file_job = ""
                record = _RunRecord(
                    started_at=_apply_started,
                    argv_str="theme-apply apply",
                    dry_run=False,
                )
                try:
                    if exc is not None:
                        err_text = f"\n[theme-apply] apply FAILED: {type(exc).__name__}: {exc}\n"
                        record.append(err_text)
                        record.exit_code = 1
                        self._set_status("Theme apply failed.")
                        self.messagebox.showerror(
                            "Apply failed", f"{type(exc).__name__}: {exc}",
                        )
                        return
                    skipped = [f"{path}: {why}" for path, why in result.skipped]
                    output_text = (
                        f"\n[theme-apply] swapped {result.swapped} file(s)"
                        + (f", skipped {len(skipped)}" if skipped else "")
                        + "".join(f"\n  not replaced: {line}" for line in skipped)
                        + (f"\n  manifest: {result.manifest_path}"
                           if result.manifest_path else "")
                        + "\n"
                    )
                    self._append_output(output_text)
                    record.append(output_text)
                    record.exit_code = 1 if skipped else 0
                    self._set_status(
                        f"Theme apply: swapped {result.swapped} file(s)"
                        + (f", {len(skipped)} could not be replaced." if skipped else ".")
                    )
                    show = self.messagebox.showwarning if skipped else self.messagebox.showinfo
                    show(
                        "Some files were not replaced" if skipped else "Theme applied",
                        f"Swapped {result.swapped} file(s).\n\n"
                        + (f"{len(skipped)} file(s) could not be replaced:\n"
                           + "\n".join(f"  · {line}" for line in skipped[:10])
                           + (f"\n  (+{len(skipped) - 10} more, in the Output panel)" if len(skipped) > 10 else "")
                           + "\n\n" if skipped else "")
                        + (f"Manifest: {result.manifest_path}\n"
                           "Undo via File → View logs & manifests → Theme "
                           "swaps → Undo this run."
                           if result.manifest_path else
                           "No manifest written."),
                    )
                    win.destroy()
                finally:
                    self._run_history.append(record)
                    self._refresh_logs_tab()
                    # Re-enable so the user can retry (e.g. after fixing a
                    # write-protected source) without reopening the dialog.
                    try:
                        apply_btn.configure(state="normal")
                        plan_btn.configure(state="normal")
                    except Exception:  # noqa: BLE001 - window may be destroyed
                        pass

            def _run_in_thread():
                result, exc = _worker()
                self._call_on_tk(_on_done, result, exc)

            threading.Thread(target=_run_in_thread, daemon=True).start()

        btn_row = self.ttk.Frame(win)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        plan_btn = self.ttk.Button(
            btn_row, text="Plan", command=run_plan,
        )
        plan_btn.pack(side="left")
        apply_btn = self.ttk.Button(
            btn_row, text="Apply", command=run_apply,
        )
        apply_btn.pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Close", command=win.destroy,
        ).pack(side="right")

    # ── Setup tab ─────────────────────────────────────────────────────────────

    def _build_setup_tab(self, parent):
        self._when_shown("Setup", self._refresh_setup_form)
        frame = self.ttk.Frame(parent, padding=12)
        cfg = load_config()
        self._setup_dirty = False
        self._setup_status: dict = {}
        self._setup_hint_labels: dict = {}
        self._setup_why: dict = {}

        top = self.ttk.Frame(frame)
        top.pack(fill="x", pady=(0, 4))
        self._setup_found_label = self.ttk.Label(top, text="Looking for the folders…", style="Dim.TLabel")
        self._setup_found_label.pack(side="right", anchor="n")
        start = "Start here: choose the four folders with Browse, then click Save. The rest can wait."
        if getattr(self, "_dnd_available", False):
            start += " You can also drag a folder onto its box."
        self._setup_start_label = self._responsive_label(top, text=start)
        core = [field for field in _SETUP_FIELDS if not field[3]]
        more = [field for field in _SETUP_FIELDS if field[3]]
        self._setup_path_rows(frame, core, cfg)

        self._setup_more_usual = "LEDBlinky, MAME, backups, intro video"
        self._setup_more_bad: list = []
        self._setup_more = Fold(self, frame, f"More folders ({len(more)})", hint=self._setup_more_usual)
        self._setup_more.frame.pack(fill="x")
        self._setup_path_rows(self._setup_more.body, more, cfg)

        self._setup_accounts = Fold(self, frame, "Download accounts")
        self._setup_accounts.frame.pack(fill="x")
        self._build_setup_accounts(self._setup_accounts.body, cfg)

        self._other_settings: dict = {}
        others = Fold(self, frame, "All other settings", hint="name, value, and what each one does",
                      on_open=self._read_other_settings)
        others.frame.pack(fill="x")
        self._build_other_settings(others.body)

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(14, 0))
        self.ttk.Button(row, text="Save", style="Main.TButton", command=self._save_setup).pack(side="left")
        self.ttk.Button(row, text="Run health check", command=self._run_health_check).pack(side="left", padx=6)
        self._setup_unsaved_label = self.ttk.Label(row, text="Unsaved changes", style="Dim.TLabel")
        self._show_setup_start()
        self._show_accounts_hint()
        return frame

    def _setup_var(self, key: str, cfg):
        saved = _setup_shown(key, getattr(cfg, key, "") or "")
        var = self.tk.StringVar(master=self.root, value=saved)
        self._setup_vars[key], self._setup_loaded[key] = var, saved
        var.trace_add("write", lambda *_a: self._setup_mark_dirty())
        return var

    def _setup_path_rows(self, parent, fields, cfg) -> None:
        """One row for each folder: its name, the field, whether it is there, and Browse."""
        grid = self.ttk.Frame(parent)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        for row, (key, label, hint, allow_blank) in enumerate(fields):
            var = self._setup_var(key, cfg)
            self.ttk.Label(grid, text=label).grid(row=2 * row, column=0, sticky="w", pady=2)
            entry = self.ttk.Entry(grid, textvariable=var, width=11)
            entry.grid(row=2 * row, column=1, sticky="ew", padx=8, pady=2)
            entry.bind("<Return>", lambda _e: self._save_setup())
            entry._spindoctor_menu_extra = [
                ("Open folder", lambda v=var, k=key: self._open_setup_path(v, k))]
            _attach_tooltip(entry, "Right-click to open this folder.", self.tk)
            self._register_path_drop_target(entry, var, key, label)
            status = self.ttk.Label(grid, width=11, style="Dim.TLabel")
            status.grid(row=2 * row, column=2, sticky="w")
            self._setup_status[key] = status
            self.ttk.Button(
                grid, text="Browse", command=lambda v=var, k=key: self._browse_dir(v, k),
            ).grid(row=2 * row, column=3, sticky="e", pady=2)
            # While the field is blank, what it is for. Else what is wrong, when
            # that takes more than a word.
            hint_label = self._responsive_label(grid, text="")
            hint_label.grid(row=2 * row + 1, column=1, columnspan=3, sticky="ew", padx=8, pady=(0, 2))
            self._setup_hint_labels[key] = hint_label

            def show_hint(*_a, k=key, v=var, lbl=hint_label, text=_setup_hint_text(hint, allow_blank),
                          optional=allow_blank) -> None:
                blank = not v.get().strip()
                text = text if blank else self._setup_why.get(k, "")
                lbl.configure(text=text, style="Help.TLabel" if blank and optional else "Warn.TLabel")
                if text:
                    lbl.grid()
                else:
                    lbl.grid_remove()

            hint_label._spindoctor_show = show_hint
            var.trace_add("write", show_hint)
            var.trace_add("write", lambda *_a: self._check_setup_folders_soon())
            show_hint()

    def _check_setup_folders_soon(self) -> None:
        """Look for the folders once the typing stops."""
        if getattr(self, "_setup_check_after", None) is not None:
            self.root.after_cancel(self._setup_check_after)
        self._setup_check_after = self.root.after(400, self._check_setup_folders)

    def _check_setup_folders(self) -> None:
        """Show beside each folder on the page whether it is there. A drive can
        take seconds to answer, so this looks off the Tk thread."""
        self._setup_check_after = None
        if not getattr(self, "_setup_status", None):
            return
        self._setup_checks = check = getattr(self, "_setup_checks", 0) + 1
        typed = {key: self._setup_vars[key].get() for key in self._setup_status}

        def read() -> dict:
            cfg, found = Config(), {}
            for key, text in typed.items():
                try:
                    setattr(cfg, key, cfg.clean_value(key, text))
                except ValueError as exc:
                    found[key] = ("check this", str(exc))
            return {key: found.get(key) or _folder_state(cfg, key) for key in typed}

        def show(found: dict) -> None:
            if self._setup_checks == check:     # else newer typing is being looked at
                self._show_setup_folders(found)

        self._run_background(read, show, lambda exc: self._setup_found_label.configure(
            text=f"The folders couldn't be checked: {exc}", style="Warn.TLabel"))

    def _show_setup_folders(self, found: "dict[str, tuple[str, str]]") -> None:
        for key, (word, why) in found.items():
            self._setup_status[key].configure(text=word, style=_FOLDER_STATE_STYLES.get(word, "Dim.TLabel"))
            self._setup_why[key] = why
            self._setup_hint_labels[key]._spindoctor_show()
        there = sum(found[key][0] == "✓" for key in REQUIRED_FOLDERS)
        self._setup_found_label.configure(
            text=f"{there} of {len(REQUIRED_FOLDERS)} folders found",
            style="Ok.TLabel" if there == len(REQUIRED_FOLDERS) else "Warn.TLabel")
        bad = [f"{label} {found[key][0]}" if found[key][0] == "not found" else f"{label}: {found[key][0]}"
               for key, label, _hint, optional in _SETUP_FIELDS
               if optional and found[key][0] in ("not found", "check this")]
        self._setup_more.set_hint(", ".join(bad) or self._setup_more_usual, attention=bool(bad))
        if set(bad) - set(self._setup_more_bad):
            self._setup_more.open()
        self._setup_more_bad = bad

    def _show_setup_start(self) -> None:
        """What to do first, until one of the main folders is saved."""
        label = getattr(self, "_setup_start_label", None)
        if label is None:
            return
        if any(self._setup_loaded[key] for key in REQUIRED_FOLDERS):
            label.pack_forget()
        else:
            label.pack(side="left", fill="x", expand=True, padx=(0, 12))

    def _build_setup_accounts(self, body, cfg) -> None:
        self._responsive_label(
            body, text="For game info and artwork. ScreenScraper also needs a developer ID and password, which "
                       "it gives on request in its forum: https://www.screenscraper.fr/forumsujets.php?frub=12\n"
                       "Everything here is saved in config.json as plain text.",
        ).pack(fill="x", pady=(0, 4))
        grid = self.ttk.Frame(body)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        self._cred_entries: dict = {}
        for row, (key, label, is_password) in enumerate(_CRED_FIELDS):
            var = self._setup_var(key, cfg)
            var.trace_add("write", lambda *_a: self._show_accounts_hint())
            self.ttk.Label(grid, text=label).grid(row=row, column=0, sticky="w", pady=2)
            entry = self.ttk.Entry(grid, textvariable=var, width=12, show="*" if is_password else "")
            entry.grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=2)
            entry.bind("<Return>", lambda _e: self._save_setup())
            self._cred_entries[key] = entry
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(4, 0))
        self._cred_test_btn = self.ttk.Button(row, text="Test accounts", command=self._test_credentials)
        self._cred_test_btn.pack(side="left")
        self._show_passwords_var = self.tk.BooleanVar(master=self.root, value=False)
        self.ttk.Checkbutton(
            row, text="Show passwords", variable=self._show_passwords_var, command=self._show_passwords,
        ).pack(side="left", padx=12)

    def _show_passwords(self) -> None:
        for key, _label, is_password in _CRED_FIELDS:
            if is_password:
                self._cred_entries[key].configure(show="" if self._show_passwords_var.get() else "*")

    def _show_accounts_hint(self) -> None:
        fold = getattr(self, "_setup_accounts", None)
        if fold is None or any(key not in self._setup_vars for key, *_rest in _CRED_FIELDS):
            return
        typed = {key: self._setup_vars[key].get().strip() for key, *_rest in _CRED_FIELDS}
        blank = [label[len("ScreenScraper "):] for key, label, _password in _CRED_FIELDS
                 if key.startswith("screenscraper_") and not typed[key]]
        partly = 0 < len(blank) < 4
        fold.set_hint(
            f"TheGamesDB {'set' if typed['thegamesdb_key'] else 'not set'}, ScreenScraper "
            + (f"still needs the {_listed(blank)}" if partly else "not set" if blank else "set"), attention=partly)
        if partly and not getattr(self, "_setup_accounts_partly", False):
            fold.open()
        self._setup_accounts_partly = partly

    # The settings that have no place of their own on the page.

    def _build_other_settings(self, body) -> None:
        self._other_table = Table(
            self, body, (("name", "Setting", 220), ("value", "Value", 120), ("about", "What it does", 180, True)),
            height=10, empty="Reading the settings…",
        )
        self._other_table.frame.pack(fill="x")
        tree = self._other_table.tree
        tree.bind("<<TreeviewSelect>>", lambda _e: self._show_other_setting())
        self._other_about = self._responsive_label(body, text="Select a setting to change it.")
        self._other_about.pack(fill="x", pady=(4, 0))
        self._other_row = self.ttk.Frame(body)
        self._other_var = self.tk.StringVar(master=self.root)
        buttons = self.ttk.Frame(self._other_row)
        buttons.pack(side="right")
        self._other_browse = self.ttk.Button(buttons, text="Browse", command=self._browse_other_setting)
        self._other_default = self.ttk.Button(
            buttons, text="Use the default", command=lambda: self._save_other_setting(default=True))
        self._other_default.pack(side="right", padx=(6, 0))
        self.ttk.Button(buttons, text="Save this setting", command=self._save_other_setting).pack(side="right")
        self._other_entry = self.ttk.Entry(self._other_row, textvariable=self._other_var, width=20)
        self._other_choice = self.ttk.Combobox(self._other_row, textvariable=self._other_var, width=20)
        for field in (self._other_entry, self._other_choice):
            field.bind("<Return>", lambda _e: self._save_other_setting())
        for sequence in ("<Return>", "<Double-1>"):
            tree.bind(sequence, lambda _e: self._other_field().focus_set())

    def _read_other_settings(self) -> None:
        on_page = {field[0] for field in _SETUP_FIELDS + _CRED_FIELDS}

        def show(found) -> None:
            # A password is never shown, or sent back as the stars that stand for it.
            self._other_settings = {entry["key"]: entry for entry in found
                                    if not entry["own"] and not entry["secret"] and entry["key"] not in on_page}
            self._other_table.fill([
                (key, (entry["name"], _setting_text(entry["value"]) or "not set", entry["about"].replace("`", "")))
                for key, entry in self._other_settings.items()
            ])
            self._show_other_setting()

        self._run_background(
            lambda: self._cli_json(["config", "show", "--json"]), show,
            lambda exc: self._other_table.set_empty(f"The settings couldn't be read: {exc}"))

    def _other_setting(self) -> "Optional[dict]":
        picked = self._other_table.tree.selection()
        return self._other_settings.get(picked[0]) if picked else None

    def _other_field(self):
        return self._other_choice if self._other_choice.winfo_manager() else self._other_entry

    def _show_other_setting(self) -> None:
        """Put the selected setting in the field under the list."""
        entry = self._other_setting()
        if entry is None:
            self._other_about.configure(text="Select a setting to change it.")
            self._other_row.pack_forget()
            return
        about, default = [entry["about"].replace("`", "")], _setting_text(entry["default"])
        if entry["kind"] == "list":
            about.append("Put commas between them.")
        if entry["low"] is not None:
            about.append(f"From {entry['low']:g} to {entry['high']:g}.")
        if default:
            about.append(f"The default is {default}.")
        self._other_about.configure(text=" ".join(about))
        choices = ["On", "Off"] if entry["kind"] == "on/off" else entry["choices"]
        shown, hidden = self._other_entry, self._other_choice
        if choices:
            shown, hidden = hidden, shown
            shown.configure(values=choices, state="readonly" if entry["kind"] in ("on/off", "choice") else "normal")
        hidden.pack_forget()
        shown.pack(side="left", fill="x", expand=True, padx=(0, 6))
        if entry["kind"] in ("file", "folder"):
            self._other_browse.pack(side="left", padx=(0, 6))
        else:
            self._other_browse.pack_forget()
        self._other_default.state(["disabled" if entry["value"] == entry["default"] else "!disabled"])
        self._other_var.set(_setting_text(entry["value"]))
        self._other_row.pack(fill="x", pady=(4, 0))

    def _browse_other_setting(self) -> None:
        entry = self._other_setting()
        if entry is not None:
            self._browse_dir(self._other_var, entry["key"])

    def _save_other_setting(self, *, default: bool = False) -> None:
        """`config set`, also with Apply changes off: a setting changes no game."""
        entry = self._other_setting()
        if entry is None:
            self._flash_validation("Select a setting first.")
            return
        value = _setting_text(entry["default"]) if default else self._other_var.get().strip()
        if value == _setting_text(entry["value"]):
            self._flash_validation(f"{entry['name']} already has this value.")
            return
        self._run_cli(
            "spindoctor", _with_names(["config", "set"], [entry["key"], value]),
            on_complete=lambda rc: None if rc else self._read_other_settings(),
        )

    def _open_setup_path(self, var, key: str) -> None:
        """Open the path currently in *var* in Explorer / Finder, from the
        field's right-click menu."""
        path = var.get().strip().strip('"')
        if not path:
            self._flash_validation("This box is empty. Use Browse, or type the folder first.")
            return
        target = Path(path)
        # For file paths open the containing folder instead — most users
        # want to see "where is this exe?" not "launch it". The intro video
        # may not be there yet.
        if target.is_file() or (key in FILE_SETTINGS and target.parent.name and not target.is_dir()):
            target = target.parent
        self._open_path(target, missing_label=key)

    def _browse_dir(self, var, key: str) -> None:
        initial = self._resolve_initialdir(var.get())
        name = next((field[1] for field in _SETUP_FIELDS if field[0] == key), "")
        ask = self.filedialog.askopenfilename if key in FILE_SETTINGS else self.filedialog.askdirectory
        path = ask(title=f"Choose the {name or ('program' if key in FILE_SETTINGS else 'folder')}",
                   initialdir=initial)
        if path:
            # Tk's filedialog returns POSIX-style separators even on Windows
            # ("D:/Arcade"). Normalize to native separators so the saved
            # config matches what Windows tools expect ("D:\Arcade") and
            # downstream path comparisons don't trip over the mix.
            var.set(str(Path(path)))

    @staticmethod
    def _resolve_initialdir(path_str: str) -> str:
        """Find a real directory to point a file dialog at.

        Passing a nonexistent initialdir (an unfilled field's hardcoded
        Windows default, a typo, a drive that isn't mounted) makes
        askdirectory/askopenfilename silently fall back to whatever
        directory the dialog last happened to be in — that's what reads
        as "Browse opens a random folder". Walk up to the nearest
        existing ancestor instead, falling back to the home directory
        if nothing in the chain exists.
        """
        candidate = Path(path_str) if path_str else None
        while candidate is not None:
            if candidate.is_dir():
                return str(candidate)
            parent = candidate.parent
            candidate = parent if parent != candidate else None
        return str(Path.home())

    def _setup_mark_dirty(self) -> None:
        """Say beside Save whether there are unsaved edits."""
        dirty = any(map(self._setup_field_edited, self._setup_vars))
        if dirty == self._setup_dirty:
            return
        self._setup_dirty = dirty
        label = getattr(self, "_setup_unsaved_label", None)
        if label is None:
            return
        if dirty:
            label.pack(side="left", padx=6)
        else:
            label.pack_forget()

    def _sync_setup_form(self, values: dict) -> None:
        """Show saved *values* on the Setup page."""
        setup_vars = getattr(self, "_setup_vars", None)
        if not setup_vars:
            return
        for key, value in values.items():
            var = setup_vars.get(key)
            if var is None:
                continue
            self._setup_loaded[key] = value = _setup_shown(key, value)
            if var.get() != value:
                var.set(value)
        self._setup_mark_dirty()
        self._show_setup_start()

    def _setup_field_edited(self, key: str) -> bool:
        return self._setup_vars[key].get() != self._setup_loaded[key]

    def _refresh_setup_form(self) -> None:
        """Show what a migration or a command saved since the form was filled in.

        Fields with unsaved edits keep them.
        """
        cfg = load_config()
        if not cfg.load_error:
            self._sync_setup_form({key: getattr(cfg, key, "") or "" for key in self._setup_vars
                                   if not self._setup_field_edited(key)})
        self._check_setup_folders()
        if getattr(self, "_other_settings", None):
            self._read_other_settings()

    def _test_credentials(self) -> None:
        """Ping ScreenScraper and TheGamesDB to verify the entered creds.

        Reads from the in-memory Setup vars (NOT disk) so users can test
        a value they haven't saved yet. Runs on a worker thread; results
        marshal back to the Tk main thread via ``root.after``. Output
        is dual-written to the bottom Output panel **and** the Logs
        tab's per-run buffer, matching the in-process pattern used by
        theme-apply — so test output lives where every other run's
        output lives instead of stuck inline in the Setup form.
        """
        btn = getattr(self, "_cred_test_btn", None)
        if btn is None:
            return

        # Snapshot the values up-front so the worker doesn't touch Tk vars
        # from a non-main thread.
        ss_user = (self._setup_vars.get("screenscraper_user")
                   or self.tk.StringVar()).get().strip()
        ss_pass = (self._setup_vars.get("screenscraper_pass")
                   or self.tk.StringVar()).get().strip()
        ss_devid = (self._setup_vars.get("screenscraper_devid")
                    or self.tk.StringVar()).get().strip()
        ss_devpassword = (self._setup_vars.get("screenscraper_devpassword")
                          or self.tk.StringVar()).get().strip()
        tgdb_key = (self._setup_vars.get("thegamesdb_key")
                    or self.tk.StringVar()).get().strip()

        # Diff the in-memory Setup vars against the saved config so the
        # user can see whether the values they're testing are what the
        # CLI will actually use. Resolves the user's "are GUI/CLI creds
        # actually being used?" confusion at the source.
        try:
            saved_cfg = load_config()
        except Exception:  # noqa: BLE001
            saved_cfg = None

        def _saved(key: str) -> str:
            return _setup_shown(key, (getattr(saved_cfg, key, "") or "").strip())

        saved_user, saved_pass = _saved("screenscraper_user"), _saved("screenscraper_pass")
        saved_devid, saved_devpassword = _saved("screenscraper_devid"), _saved("screenscraper_devpassword")
        saved_key = _saved("thegamesdb_key")
        diverges = (
            ss_user != saved_user
            or ss_pass != saved_pass
            or ss_devid != saved_devid
            or ss_devpassword != saved_devpassword
            or tgdb_key != saved_key
        )

        if diverges:
            self._append_output(
                "\n⚠ These values differ from saved config — "
                "metadata download / curate will still use the SAVED values "
                "until you click Save.\n"
            )

        def _source(current: str, saved: str) -> str:
            if not current:
                return "(empty)"
            if current == saved:
                return "from saved config"
            return "from Setup form (unsaved)"

        self._append_output(
            f"ScreenScraper user: {_source(ss_user, saved_user)}"
            + (f" — '{ss_user}'\n" if ss_user else "\n")
        )
        self._append_output(
            f"ScreenScraper password: {_source(ss_pass, saved_pass)}"
            f" (set: {'yes' if ss_pass else 'no'})\n"
        )
        # ScreenScraper's API requires a registered developer-account ID and
        # password in addition to the user account.
        self._append_output(
            f"ScreenScraper developer ID: {_source(ss_devid, saved_devid)}"
            f" — {ss_devid or '(not set)'}\n"
        )
        self._append_output(
            f"ScreenScraper developer password: {_source(ss_devpassword, saved_devpassword)}"
            f" (set: {'yes' if ss_devpassword else 'no'})\n"
        )
        self._append_output(
            f"TheGamesDB API key: {_source(tgdb_key, saved_key)}"
            f" (set: {'yes' if tgdb_key else 'no'})\n"
        )

        # Delegate the actual probes to the CLI. The shared
        # ``spindoctor.scraper.verify_*`` functions are called from one
        # place (the CLI subcommand) — no parallel implementation in
        # the GUI. ``_run_cli`` handles streaming output to the Output
        # panel, recording in the Logs tab, and finalizing busy state.
        args = ["config", "verify-credentials"]
        # Pass unsaved Setup-form values as overrides so the user can
        # test creds before saving. Without a flag the CLI takes the saved
        # value, so a field that was cleared is passed as blank.
        for flag, typed, saved in (
            ("--ss-user", ss_user, saved_user),
            ("--ss-pass", ss_pass, saved_pass),
            ("--ss-devid", ss_devid, saved_devid),
            ("--ss-devpassword", ss_devpassword, saved_devpassword),
            ("--tgdb-key", tgdb_key, saved_key),
        ):
            if typed or saved:
                args += [flag, typed]
        nothing_to_test = not (ss_user or ss_pass or tgdb_key)

        btn.configure(state="disabled", text="Testing\u2026")
        self._set_status("Contacting ScreenScraper and TheGamesDB")

        def _on_done(rc: int) -> None:
            try:
                btn.configure(state="normal", text="Test accounts")
            except Exception:  # noqa: BLE001
                pass
            # The run's own line says how it went, except that it had nothing to do.
            if nothing_to_test and not rc:
                self._set_status("No account is filled in, so nothing was tested.")

        if not self._run_cli("spindoctor", args, on_complete=_on_done):
            btn.configure(state="normal", text="Test accounts")

    def _save_setup(self) -> None:
        labels = {field[0]: field[1] for field in _SETUP_FIELDS + _CRED_FIELDS}
        try:
            cfg = load_config()
            # Only the edited fields: a migration or a command may have changed the
            # others since the form was filled in.
            for key, var in self._setup_vars.items():
                if not self._setup_field_edited(key):
                    continue
                try:
                    setattr(cfg, key, cfg.clean_value(key, var.get()))
                except ValueError as exc:
                    self.messagebox.showerror("Could not save config",
                                              f"{labels.get(key, key)}: {exc}\n\nNothing was saved.")
                    return
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001
            self.messagebox.showerror("Could not save config", self._settings_error(exc))
            return
        self._sidecar_target_generation = getattr(self, "_sidecar_target_generation", 0) + 1
        self._sync_setup_form({key: getattr(cfg, key, "") or "" for key in self._setup_vars})
        self._append_output(f"Saved {CONFIG_FILE}\n")
        self._set_status("Settings saved. Checking the folders.")
        self._check_setup_folders()
        self._setup_saves = save = getattr(self, "_setup_saves", 0) + 1

        def checked(found) -> None:
            problems, scan = found
            if self._setup_saves == save:       # else a later save knows better
                self._show_setup_saved([f"{labels[key]} {problem}" for key, problem in problems.items()
                                        if key in labels], scan)

        def failed(exc) -> None:
            self._flash_status(f"Settings saved, but the folders could not be checked: {exc}",
                               revert_after_ms=None)

        # Off the Tk thread: a network drive can take seconds to answer.
        self._run_background(lambda: (cfg.path_problems(), self._scan_systems(cfg)), checked, failed)

    def _show_setup_saved(self, problems: "list[str]", scan) -> None:
        record = _RunRecord(
            started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            argv_str=f"setup save-configuration → {CONFIG_FILE}",
            dry_run=False,
        )
        record.append(f"$ setup save-configuration\n  saved: {CONFIG_FILE}\n")
        if problems:
            outcome = "Settings saved, but check these: " + "; ".join(problems)
        else:
            outcome = "Settings saved."
            record.append("All folders and files were found.\n")
            self._append_output("All folders and files were found. Try Run health check next.\n")
        for problem in problems:
            record.append(f"  ! {problem}\n")
            self._append_output(f"  ! {problem}\n")
        record.exit_code = 1 if problems else 0
        self._run_history.append(record)
        self._refresh_logs_tab()
        # System dropdown depends on roms_dir/hyperspin_dir; refresh it.
        self._refresh_systems(scan=scan)
        self._reload_changed_views()
        # After the refresh, which may have a message of its own.
        self._flash_status(outcome, revert_after_ms=None if problems else 6000)
        if problems:
            self.messagebox.showwarning(
                "Saved, but check these",
                "Your settings are saved. These don't look right:\n\n"
                + "\n".join(f"• {problem}" for problem in problems)
                + "\n\nIf a drive isn't connected now, you can leave it as it is.",
            )

    def _confirm_wheel_binary_versions(self, binaries: Iterable[str]) -> bool:
        """Warn if any wheel-builder exe's version differs from this GUI's.

        Probes each distinct *binary* via :func:`probe_cli_version` and, when
        one reports a different version (or can't be identified — typically an
        old build predating ``--version``), pops a confirm dialog explaining
        the stale-binary risk. Returns ``True`` to proceed with the refresh
        and ``False`` if the user cancels. A clean, all-matching set proceeds
        silently.
        """
        mismatches: list[str] = []
        for binary in dict.fromkeys(binaries):  # de-dup, preserve order
            reported = probe_cli_version(binary)
            if reported is None:
                mismatches.append(
                    f"• {binary}: version could not be determined "
                    f"(likely an older build that predates --version)."
                )
            elif reported != __version__:
                mismatches.append(
                    f"• {binary}: reports {reported}, but this GUI is {__version__}."
                )
        if not mismatches:
            return True
        proceed = self.messagebox.askyesno(
            "Wheel builder version mismatch",
            f"The program(s) the GUI runs to build wheels don't all match this "
            f"GUI (version {__version__}):\n\n"
            + "\n".join(mismatches)
            + "\n\nAn out-of-date builder rebuilds wheels with old logic — for "
            "example rendering Recently Played / Most Played alphabetically "
            "instead of by recency / play count. Update your source installation "
            "with `pip install -U spindoctor`, then refresh again. Standalone "
            "executables already include matching workers.\n\nRefresh anyway?",
        )
        if not proceed:
            self._append_output(
                "\nRefresh canceled — wheel-builder version mismatch "
                "(see the dialog for which exe is out of date).\n"
            )
        return proceed

    def _run_rl_settings_restore(self) -> None:
        """`rl-settings --restore`: with Apply changes off it checks
        RocketLauncher.ini and says what it would put back; on, it writes."""
        self._run_cli("spindoctor", ["rl-settings", "--restore"]
                      + (["--apply"] if self._global_apply_var.get() else []))

    def _run_health_check(self) -> None:
        """`doctor`, never with --apply: this button only checks."""
        def done(_rc: int) -> None:
            found = read_back(self._current_run.joined_output()) if self._current_run else None
            if found and any(found):
                self._tell(
                    "\nThis was only a check, also with Apply changes on. SpinDoctor can repair some of it: run "
                    "doctor --apply in Console. That creates missing media folders, writes missing HyperSpin and "
                    "RocketLauncher settings files and default themes, adds missing file types to the emulators' "
                    "settings, and clears saved match choices of games that are gone. It never deletes games, "
                    "databases, or media.\n"
                )

        self._run_cli("spindoctor", ["doctor"], on_complete=done)

    def _run_play_times(self) -> None:
        """`play-times`: previews with Apply changes off; on, it writes."""
        self._run_cli("spindoctor", ["play-times"]
                      + (["--apply"] if self._global_apply_var.get() else []))

    def _run_preflight(self) -> None:
        """One-button "is the cabinet ready for guests?" health check.

        Chains the three high-signal read-only commands — `doctor`,
        `tools-audit`, `audit --all` — through the existing chained-
        workflow infrastructure (so the user sees a determinate "step
        2 of 3" progress bar). The verdict comes from what each one says
        it found: their exit codes only say whether they could run.

        The chain continues past a non-zero exit code (unlike the wheel
        workflows) because a partial cab state is still informative:
        if `tools-audit` reports missing MAME, the user wants to know
        about that *and* whether `audit --all` flagged broken media too.
        Cabinet owners about to ship cabs to LAN events have repeatedly
        asked for "one button that tells me everything's OK" — this is
        that button.
        """
        steps: list[tuple[str, list[str]]] = [
            ("doctor",      ["doctor"]),
            ("tools-audit", ["tools-audit"]),
            ("audit --all", ["audit", "--all"]),
        ]
        total = len(steps)
        if not self._chain_start(total):
            return
        results: list[tuple[str, int, Optional[tuple[str, str]]]] = []

        self._append_output(
            "\n=== Preflight check — running "
            f"{total} read-only diagnostics. ===\n"
        )

        def run_next(remaining: list[tuple[str, list[str]]], last_rc: int) -> None:
            if not remaining:
                self._chain_end()
                self._summarize_preflight(results)
                return
            step_num = total - len(remaining) + 1
            self._chain_advance(step_num)
            name, args = remaining[0]
            self._set_status(f"Preflight step {step_num}/{total}: {name}")
            self._append_output(
                f"\n--- Preflight {step_num}/{total}: spindoctor {name} ---\n"
            )

            def on_complete(code: int, _name=name) -> None:
                if getattr(self, "_in_stopped_callback", False):
                    self._chain_end()
                    self._tell(f"\nYou stopped the Preflight check at step {step_num} of {total}, {_name}.\n")
                    return
                run = getattr(self, "_current_run", None)
                results.append((_name, code, read_back(run.joined_output()) if run is not None else None))
                # Continue past failures — partial cab health is still
                # information the user needs to act on.
                run_next(remaining[1:], code)

            self._run_cli(
                "spindoctor", args, on_complete=on_complete,
            )

        run_next(steps, 0)

    def _summarize_preflight(self, results: "list[tuple[str, int, Optional[tuple[str, str]]]]") -> None:
        """Say what the checks found, as the last lines of Output and as a row in History.

        Each of *results* is a check's name, its exit code, and what it found
        (:func:`read_back`).
        """
        lines, broken, problems, minor = [], 0, 0, 0
        for name, code, found in results:
            if code and not (found and found[0]):
                broken += 1
                lines.append(f"  ✗ {name} couldn't finish (exit code {code}). Its output says why.")
            for what, mark in zip(found or (), ("✗", "·")):
                if what:
                    lines.append(f"  {mark} {name}: {what}")
            problems += bool(found and found[0])
            minor += bool(found and found[1])
        if broken or problems:
            verdict = "The cabinet needs attention."
        elif minor:
            verdict = "Nothing stops your games from starting. Some things could be better."
        else:
            verdict = "No problems found. The cabinet is ready."
        details = "The output of each check is above, and in History.\n" if lines else ""
        self._record_action(
            "Preflight check",
            "\n".join([f"\n=== Preflight complete: {verdict} ===", *lines, details]),
            exit_code=1 if broken else 0, outcome=FOUND_PROBLEMS if problems and not broken else "",
        )
        self._set_status(f"Preflight: {verdict}" + (" See the end of Output." if lines else ""))

    # ── Diagnostics tab (combines Audit & Doctor + Diagnose) ─────────────────

    def _build_diagnostics_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # Audit, Verify and Inspect all use the sidebar's System picker.
        self._system_var = self.tk.StringVar()
        self._verify_system_var = self.tk.StringVar()
        self._inspect_system_var = self.tk.StringVar()
        self._sidebar_system_row(frame, self._system_var).pack(
            fill="x", pady=(0, 10),
        )

        # ── Step 1 — Cabinet health check ────────────────────────────────────
        # The one-click "is my cab OK?" surface leads the tab: a brand-new
        # user lands here straight after Setup, and these three buttons
        # need no inputs at all. The per-system audit (which needs a
        # system picked first) follows as Step 2.
        health_lf = self.ttk.LabelFrame(
            frame, text="Cabinet health check",
        )
        health_lf.pack(fill="x", pady=(0, 8))
        self._help_text(
            health_lf,
            text="Health Check validates paths and installs. Installed Tools inventories cabinet utilities. Preflight runs both plus a full library audit.",
        ).pack(fill="x", padx=6, pady=(4, 4))
        health_row = self.ttk.Frame(health_lf)
        health_row.pack(anchor="w", padx=6, pady=(0, 6))
        self.ttk.Button(
            health_row, text="Preflight check",
            command=self._run_preflight,
        ).pack(side="left")
        self.ttk.Button(health_row, text="Run health check",
                        command=self._run_health_check,
                        ).pack(side="left", padx=6)
        self.ttk.Button(health_row, text="Check installed tools",
                        command=lambda: self._run_cli("spindoctor", ["tools-audit"])
                        ).pack(side="left", padx=6)
        # RocketLauncher.ini applies to every system; when the health check
        # finds it damaged, this puts back the copy a wheel rebuild saved.
        rl_row = self.ttk.Frame(health_lf)
        rl_row.pack(anchor="w", padx=6, pady=(0, 6))
        self.ttk.Button(rl_row, text="Restore RocketLauncher settings",
                        command=self._run_rl_settings_restore,
                        ).pack(side="left")
        self.ttk.Label(
            rl_row, text="Puts back the good copy of RocketLauncher.ini saved at the last wheel rebuild.",
            foreground=_FG_DIM,
        ).pack(side="left", padx=6)
        times_row = self.ttk.Frame(health_lf)
        times_row.pack(anchor="w", padx=6, pady=(0, 6))
        self.ttk.Button(times_row, text="Fix lost play times",
                        command=self._run_play_times,
                        ).pack(side="left")
        self.ttk.Label(
            times_row, text="Stops a failed launch from erasing a game's play time, and repairs blank ones.",
            foreground=_FG_DIM,
        ).pack(side="left", padx=6)

        # ── Step 2 — Audit a system ──────────────────────────────────────────
        audit_lf = self.ttk.LabelFrame(frame, text="Audit a system")
        audit_lf.pack(fill="x", pady=(0, 8))

        btn_row = self.ttk.Frame(audit_lf)
        btn_row.grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=(6, 2))
        self.ttk.Button(btn_row, text="Audit selected system",
                        command=self._run_audit).pack(side="left")
        self.ttk.Button(btn_row, text="Audit all systems",
                        command=self._run_audit_all,
                        ).pack(side="left", padx=6)

        browse_row = self.ttk.Frame(audit_lf)
        browse_row.grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=(2, 2))
        self.ttk.Label(
            browse_row, text="Browse on disk:",
            foreground=_FG_DIM,
        ).pack(side="left")
        self.ttk.Button(
            browse_row, text="Open Media folder",
            command=self._open_audit_media_folder,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            browse_row, text="Open ROMs folder",
            command=self._open_audit_roms_folder,
        ).pack(side="left", padx=6)

        opts_row = self.ttk.Frame(audit_lf)
        opts_row.grid(row=3, column=0, columnspan=3, sticky="w", padx=6, pady=(4, 2))
        self.ttk.Label(opts_row, text="Report CSV (optional)").pack(side="left")
        self._audit_report_var = self.tk.StringVar()
        _rep_entry = self.ttk.Entry(
            opts_row, textvariable=self._audit_report_var, width=42,
        )
        _rep_entry.pack(side="left", padx=6, fill="x", expand=True)
        self.ttk.Button(
            opts_row, text="Browse",
            command=self._browse_audit_report,
        ).pack(side="left")

        flags_row = self.ttk.Frame(audit_lf)
        flags_row.grid(row=4, column=0, columnspan=3, sticky="w", padx=6, pady=(2, 6))
        self._audit_no_media_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            flags_row, text="Skip media checks",
            variable=self._audit_no_media_var,
        ).pack(side="left")
        self._audit_detailed_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            flags_row, text="Show detailed output",
            variable=self._audit_detailed_var,
        ).pack(side="left", padx=10)

        # ── Step 3 — Library-wide scans ──────────────────────────────────────
        scans_lf = self.ttk.LabelFrame(frame, text="Library-wide scans")
        scans_lf.pack(fill="x", pady=(0, 8))

        rows_scan: list[tuple[str, object]] = [
            ("Find duplicate ROMs",        ["find-dupes", "--all"]),
            ("Find cross-system dupes",    ["find-dupes", "--all", "--cross-systems"]),
            ("Find misplaced ROMs",        ["find-misplaced", "--all"]),
            ("Find orphan media",          ["find-orphan-media", "--all"]),
            ("Check disc-set consistency", ["check-discs", "--all"]),
            ("Check archive extensions",   ["check-archive-ext", "--all"]),
            ("Generate report",            ["report", "--all"]),
            ("Preview HyperSpin XML",      lambda: self._run_preview()),
            ("Coverage by system",         ["stats"]),
            ("Playtime overview",          ["stats-report"]),
        ]
        scan_grid = self.ttk.Frame(scans_lf)
        scan_grid.pack(anchor="w", padx=6, pady=(0, 6))

        for i, (label, args) in enumerate(rows_scan):
            r, c = divmod(i, 2)
            command = args if callable(args) else (
                lambda a=args: self._run_cli("spindoctor", a)
            )
            self.ttk.Button(
                scan_grid, text=label, width=32, command=command,
            ).grid(row=r, column=c, sticky="w", padx=4, pady=2)

        # ── Step 4 — Search & verify ─────────────────────────────────────────
        sv_lf = self.ttk.LabelFrame(frame, text="Search and verify")
        sv_lf.pack(fill="x", pady=(0, 8))

        # Global search
        self.ttk.Label(
            sv_lf, text="Global search",
            font=("TkDefaultFont", 10, "bold"),
        ).pack(anchor="w", padx=6, pady=(6, 2))
        self.ttk.Label(
            sv_lf,
            text="Search every system's database for a ROM or display name.",
            foreground=_FG_DIM,
        ).pack(anchor="w", padx=6, pady=(0, 4))
        search_row = self.ttk.Frame(sv_lf)
        search_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(search_row, text="Query").pack(side="left")
        self._diagnose_query_var = self.tk.StringVar()
        _search_entry = self.ttk.Entry(
            search_row, textvariable=self._diagnose_query_var,
        )
        _search_entry.pack(side="left", fill="x", expand=True, padx=6)
        _search_entry.bind("<Return>", lambda _e: self._run_find_global())
        self.ttk.Button(
            search_row, text="Search", command=self._run_find_global,
        ).pack(side="left")

        # Verify against a DAT
        self.ttk.Separator(sv_lf, orient="horizontal").pack(fill="x", padx=6, pady=8)
        self.ttk.Label(
            sv_lf, text="Verify ROMs against a DAT file",
            font=("TkDefaultFont", 10, "bold"),
        ).pack(anchor="w", padx=6, pady=(0, 4))

        verify_row = self.ttk.Frame(sv_lf)
        verify_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(verify_row, text="DAT path").pack(side="left")
        self._verify_dat_var = self.tk.StringVar()
        _verify_entry = self.ttk.Entry(
            verify_row, textvariable=self._verify_dat_var,
        )
        _verify_entry.pack(side="left", fill="x", expand=True, padx=6)
        _verify_entry.bind("<Return>", lambda _e: self._run_verify())
        self.ttk.Button(
            verify_row, text="Browse",
            command=self._browse_verify_dat,
        ).pack(side="left")
        self.ttk.Button(
            verify_row, text="Verify",
            command=self._run_verify,
        ).pack(side="left", padx=6)

        # Inspect a single game
        self.ttk.Separator(sv_lf, orient="horizontal").pack(fill="x", padx=6, pady=8)
        self.ttk.Label(
            sv_lf, text="Inspect a single game (or whole system)",
            font=("TkDefaultFont", 10, "bold"),
        ).pack(anchor="w", padx=6, pady=(0, 4))
        self._help_text(
            sv_lf,
            text="Leave ROM blank to inspect every game in the system.",
        ).pack(fill="x", padx=6, pady=(0, 4))
        inspect_row = self.ttk.Frame(sv_lf)
        inspect_row.pack(fill="x", padx=6, pady=(2, 8))
        self.ttk.Label(inspect_row, text="ROM (optional)").pack(side="left")
        self._inspect_rom_var = self.tk.StringVar()
        self._inspect_rom_combo = self.ttk.Combobox(
            inspect_row, textvariable=self._inspect_rom_var,
            state="readonly",
        )
        self._inspect_rom_combo.pack(side="left", fill="x", expand=True, padx=6)
        self._inspect_rom_combo.bind("<Return>", lambda _e: self._run_inspect())
        self.ttk.Button(
            inspect_row, text="↻", width=3,
            command=self._refresh_inspect_games,
        ).pack(side="left")
        self.ttk.Button(
            inspect_row, text="Inspect", command=self._run_inspect,
        ).pack(side="left", padx=(6, 0))

        return frame

    def _browse_audit_report(self) -> None:
        path = self.filedialog.asksaveasfilename(
            title="Save audit CSV as",
            defaultextension=".csv",
            initialfile="audit.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if path:
            self._audit_report_var.set(str(Path(path)))

    def _open_audit_media_folder(self) -> None:
        system = self._system_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        self._open_system_media_folder(system)

    def _open_audit_roms_folder(self) -> None:
        system = self._system_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        from .audit import system_rom_folders

        folders = system_rom_folders(system, load_config())
        if not folders:
            self._flash_validation(
                "Set the ROMs folder on the Setup page first."
            )
            return
        folder = next((f for f in folders if f.is_dir()), folders[0])
        self._open_path(folder, missing_label=str(folder))

    @staticmethod
    def _scan_systems(cfg=None) -> "tuple[list[str], set[str], str]":
        """The systems, the ones on HyperSpin's wheel (lower case), and why
        they couldn't be listed, if so. Reads the disk only: safe off the Tk thread."""
        problem = ""
        try:
            _cfg = load_config() if cfg is None else cfg
            systems = get_systems(_cfg)
        except Exception as exc:  # noqa: BLE001 — surface any config error to UI
            _cfg = None
            systems = []
            problem = f"Could not list systems: {exc}"

        # Build the set of system names that are on the HyperSpin wheel so we
        # can badge any orphan folders with "(Not in wheel)" in every dropdown.
        # Failures (missing Main Menu.xml, bad config) silently skip annotation
        # — the badge is cosmetic and should never block normal operation.
        _wheel: set[str] = set()
        if _cfg is not None:
            try:
                from . import mainmenu as _mm_mod
                _mm = _mm_mod.load_main_menu(_cfg)
                _wheel = {e.system.lower() for e in _mm.entries}
            except Exception:  # noqa: BLE001
                pass
        return systems, _wheel, problem

    def _refresh_systems(self, *, notify: bool = False, scan=None) -> None:
        """Fill every system picker, from *scan* (:meth:`_scan_systems`) or a new one."""
        self._system_scans = getattr(self, "_system_scans", 0) + 1
        systems, _wheel, problem = self._scan_systems() if scan is None else scan
        if problem:
            self._set_status(problem)
        self._system_scan = (tuple(systems), frozenset(_wheel))
        self._fill_migrate_systems()
        self._apply_system_filter(notify=notify, initialize=True)
        self._mm_repopulate_tree()      # also lists the systems that aren't on the menu

    def _reload_library(self) -> None:
        self._refresh_systems(notify=True)
        self._reload_changed_views()

    def _reload_changed_views(self) -> None:
        """Bring the pickers, tables, and folder boxes up to date after a command or a Setup save.

        Reads off the Tk thread and redraws only what differs, so a selection
        or an order you haven't saved stays.
        """
        if getattr(self, "_current_system_combo", None) is None:
            return  # no window yet
        self._view_reloads = reload = getattr(self, "_view_reloads", 0) + 1
        scans = getattr(self, "_system_scans", 0)
        systems = {getattr(self, system_var).get().strip() for system_var, combo, *_rest in _GAME_PICKERS
                   if getattr(self, combo, None) is not None}
        loaded = getattr(self, "_gwm_loaded_system", "")
        starts_shown = getattr(self, "_mm_table", None) is not None

        def read():
            from . import mainmenu as _mm_mod

            cfg = load_config()
            if cfg.load_error:
                # These are the defaults: they would empty every list and box.
                raise ValueError(cfg.load_error)
            try:
                menu = [{"system": e.system, "enabled": e.enabled or "Yes"}
                        for e in _mm_mod.load_main_menu(cfg).entries]
            except Exception:  # noqa: BLE001 - keep the table; the page's own reload says what is wrong
                menu = None
            if not cfg.hyperspin_dir:
                menu = []
            games = {}
            for system in (systems | {loaded}) - {""}:
                try:
                    names, _genres, rows = self._database_summary(system, cfg.databases_dir)
                except Exception:  # noqa: BLE001 - no database, or a damaged one
                    continue
                games[system] = (list(names), [{"name": n, "description": d} for n, d in rows])
            return cfg, self._scan_systems(cfg), menu, self._ws_read(cfg) if starts_shown else None, games

        def show(found) -> None:
            if self._view_reloads != reload:
                return  # a later one is on its way
            if self._dropdown_open():
                self.root.after(200, show, found)
                return
            cfg, scan, menu, starts, games = found
            if (getattr(self, "_system_scans", 0) == scans
                    and (tuple(scan[0]), frozenset(scan[1])) != getattr(self, "_system_scan", None)):
                self._refresh_systems(scan=scan)
            if "Systems" not in self._lazy_pages:
                self._show_main_menu_rows(menu)
                if starts is not None and starts != (self._ws_rows, self._ws_problem):
                    self._ws_refresh(starts)
            if loaded in games and "Games" not in self._lazy_pages:
                self._show_game_rows(loaded, games[loaded][1])
            self._show_game_names({system: names for system, (names, _rows) in games.items()})
            if loaded and "Games" not in self._lazy_pages:
                self._pc_refresh()
            self._show_new_folders(cfg)

        self._run_background(read, show, lambda _exc: None)

    def _dropdown_open(self) -> bool:
        """Whether a dropdown's list is open. Tk picks from it by position, so
        with the values changed underneath, a click would take a neighbour."""
        try:
            return ".popdown" in str(self.root.tk.call("grab", "current"))
        except Exception:  # noqa: BLE001 - the window is closing
            return False

    def _show_main_menu_rows(self, rows) -> None:
        """Show the main menu as it is in the file now. With changes that aren't
        saved, only what was added to it or taken off it since."""
        if rows is None or getattr(self, "_mm_table", None) is None or getattr(self, "_mm_save_running", False):
            return
        if not self._mm_dirty:
            if rows == self._mm_data:
                return
            self._mm_data, self._mm_loaded = rows, [dict(row) for row in rows]
        else:
            now = {row["system"].lower() for row in rows}
            was = {row["system"].lower() for row in self._mm_loaded}
            added = [row for row in rows if row["system"].lower() not in was]
            if now == was:
                return
            for name in ("_mm_data", "_mm_loaded"):
                kept = [row for row in getattr(self, name) if row["system"].lower() in now]
                have = {row["system"].lower() for row in kept}
                setattr(self, name, kept + [dict(row) for row in added if row["system"].lower() not in have])
            self._mm_changed()
            return
        self._mm_repopulate_tree()

    def _show_game_rows(self, system: str, rows) -> None:
        if self._gwm_dirty or self._gwm_loaded_system != system or rows == self._gwm_data:
            return
        picked = self._gwm_picked()
        self._gwm_data = rows
        self._gwm_repopulate_tree(picked)

    def _show_game_names(self, games: "dict[str, list[str]]") -> None:
        """Fill the game pickers again. A picked game that is gone leaves the box
        empty: the next one in the list could be renamed or removed by mistake.
        Where an empty box means every game, its name stays, and the command
        says that there is no such game."""
        for system_var, combo_attr, game_var, can_be_empty, _typed in _GAME_PICKERS:
            combo = getattr(self, combo_attr, None)
            if combo is None:
                continue
            names = games.get(getattr(self, system_var).get().strip())
            shown = [str(name) for name in combo["values"]]
            if names is None:
                continue
            if shown[:1] == [_UC_EVERY_GAME]:
                values = [_UC_EVERY_GAME] + sorted(names, key=str.lower)
            else:
                values = ([""] if shown[:1] == [""] else []) + names
            if shown == values:
                continue
            combo["values"] = values
            var = getattr(self, game_var)
            if can_be_empty and var.get() in shown and var.get() not in names:
                var.set("")

    def _show_new_folders(self, cfg) -> None:
        for box in self._backup_dir_boxes:
            var, given = box
            if (cfg.backup_dir or "") != given and var.get() == given:
                box[1] = cfg.backup_dir or ""
                var.set(box[1])
        for box in self._source_boxes:
            var, given = box
            if _source_choice(cfg.default_metadata_source) != given and var.get() == given:
                box[1] = _source_choice(cfg.default_metadata_source)
                var.set(box[1])
        if "Intro Video" not in self._lazy_pages:
            if self._introvideo_shown_for != (cfg.intro_randomizer_dir, cfg.intro_video_target):
                self._refresh_introvideo_list()
        if "Systems" not in self._lazy_pages:
            # None: its fold wasn't opened yet, which reads it.
            if self._boot_intros_shown_for not in (None, (cfg.rocketlauncher_dir, cfg.emulators_dir)):
                self._refresh_boot_intros_list()
        if "LEDBlinky" not in self._lazy_pages:
            self._refresh_led_page(cfg=cfg)

    def _fill_migrate_systems(self) -> None:
        """Fill Migration's list of systems to copy from the latest scan, keeping the ticks."""
        table = getattr(self, "_migrate_systems", None)
        if table is None:
            return  # page not built yet; its builder calls this
        systems, wheel = getattr(self, "_system_scan", ((), frozenset()))
        note = _NOT_IN_WHEEL_SUFFIX.strip(" ()")
        table.set_empty("" if systems else "No systems were found in the games folder.")
        table.fill([(name, (name, note if wheel and name.lower() not in wheel and name.lower() != "main menu" else ""))
                    for name in systems], checked=table.checked())

    def _apply_system_filter(self, *, notify: bool = False, initialize: bool = False) -> None:
        systems, _wheel = getattr(self, "_system_scan", ((), frozenset()))
        # Case-insensitive substring match against the system name.
        # When the filter is empty, every system shows — matches the
        # behavior before the filter existed.
        def _badged(names):
            # "Main Menu" is HyperSpin's own database folder, never a wheel
            # entry, so it isn't badged as missing from the wheel.
            return [
                s if (not _wheel or s.lower() in _wheel or s.lower() == "main menu")
                else s + _NOT_IN_WHEEL_SUFFIX
                for s in names
            ]

        filter_pattern = ""
        try:
            filter_pattern = self._system_filter_var.get().strip().lower()
        except Exception:  # noqa: BLE001 - var may not exist on early calls
            filter_pattern = ""
        if filter_pattern:
            unfiltered_count = len(systems)
            systems = [s for s in systems if filter_pattern in s.lower()]
            # Cheap user feedback: show what's actually visible vs hidden.
            if notify or unfiltered_count != len(systems):
                self._set_status(
                    f"System filter: {filter_pattern!r} → "
                    f"{len(systems)} of {unfiltered_count} systems shown."
                )

        # Every tab that has a system picker. Attributes may not exist yet
        # on the first call (tabs build lazily), so we guard with getattr.
        combos_and_vars = [
            ("_current_system_combo",  "_current_system_var",  None),
            ("_lg_system_combo",       "_lg_system_var",       None),
            ("_tools_wheel_combo",     "_tools_wheel_var",     "Toolkit"),
        ]
        left_out = {
            # HyperSpin's own menu is no system of its own.
            "_tools_wheel_combo": {"main menu"},
        }
        # Track which combos already have the badge-stripping binding so we
        # don't accumulate duplicate bindings across repeated _refresh_systems()
        # calls (tabs build lazily, so combos may be created mid-session).
        _badge_bound: set[str] = getattr(self, "_system_badge_bound", set())
        self._system_badge_bound = _badge_bound
        followers = {var_attr for var_attr, _refresh in _SYSTEM_FOLLOWERS}

        for combo_attr, var_attr, default in combos_and_vars:
            combo = getattr(self, combo_attr, None)
            if combo is None:
                continue
            offered = [s for s in systems if s.lower() not in left_out.get(combo_attr, ())]
            combo["values"] = _badged(offered)
            var = getattr(self, var_attr, None)
            if var is None:
                continue
            if offered and not var.get() and var_attr not in followers:
                # Sidebar-following vars are left to _push_current_system
                # below, which also runs their refresher (game lists);
                # setting them here made it skip them.
                # Never set the var to a value that isn't in the dropdown, or
                # the user sees a system that doesn't exist and the resulting
                # argv references it. Without its *default*, a picker that has
                # one stays empty: another system would be a guess.
                var.set(offered[0] if default is None
                        else next((s for s in offered if s.lower() == default.lower()), ""))
            # Add a one-time binding that strips the "(Not in wheel)" badge
            # from the var the moment the user picks from the dropdown so that
            # every downstream CLI call always receives the clean system name.
            if combo_attr not in _badge_bound:
                _badge_bound.add(combo_attr)
                def _strip_badge(event, _v=var):
                    val = _v.get()
                    if val.endswith(_NOT_IN_WHEEL_SUFFIX):
                        _v.set(val[:-len(_NOT_IN_WHEEL_SUFFIX)])
                combo.bind("<<ComboboxSelected>>", _strip_badge, add=True)

        self._push_current_system(only_blank=True)

        if notify:
            if systems:
                self._set_status(f"Reloaded {len(systems)} system(s).")
            else:
                self._set_status("No systems found — check paths in the Setup tab.")

    def _run_audit_all(self) -> None:
        args = ["audit", "--all"]
        if self._audit_args_extend(args):
            self._run_cli("spindoctor", args)

    def _run_audit(self) -> None:
        system = self._system_var.get().strip()
        if not system:
            self._flash_validation(
                "Pick a system in the sidebar (or click ↻ next to it "
                "after configuring paths in the Setup tab)."
            )
            return
        args = ["audit", "--system", system]
        if self._audit_args_extend(args):
            self._run_cli("spindoctor", args)

    def _audit_args_extend(self, args: list[str]) -> bool:
        """Append the shared audit-options row's flags to *args*.

        Used by both `Audit selected system` and `Audit all systems`
        so the CSV / no-media / detailed toggles work for either.
        False, after saying why, when there is no folder for the CSV.
        """
        report = getattr(self, "_audit_report_var", None)
        if report is not None:
            path = report.get().strip()
            if path and not os.path.isabs(path):
                # The command would save it in the folder the GUI runs from.
                folder = load_config().output_dir
                if not folder:
                    self._flash_validation(
                        "Type the whole path of the report CSV, with its folder, or set the folder for "
                        "'Saved logs and generated files' on the Setup page."
                    )
                    return False
                path = str(Path(folder) / path)
            if path:
                args += ["--report", path]
        no_media = getattr(self, "_audit_no_media_var", None)
        if no_media is not None and no_media.get():
            args.append("--no-media")
        detailed = getattr(self, "_audit_detailed_var", None)
        if detailed is not None and detailed.get():
            args.append("--detailed")
        return True

    # ── Backup & Restore tab ──────────────────────────────────────────────────

    def _build_backup_tab(self, parent):
        self._when_shown("Backup & Restore", self._refresh_backup_page)
        frame = self.ttk.Frame(parent, padding=12)

        where = self.ttk.Frame(frame)
        where.pack(fill="x", pady=(0, 6))
        self.ttk.Label(where, text="Backup folder").pack(side="left")
        self._backup_target_var = self._backup_dir_var()
        self._backup_room_label = self.ttk.Label(where, style="Dim.TLabel")
        self._backup_room_label.pack(side="right", padx=(8, 0))
        self.ttk.Button(
            where, text="Browse",
            command=lambda: self._browse_backup_dir(self._backup_target_var, "Choose the folder for backups"),
        ).pack(side="right")
        folder = self.ttk.Entry(where, textvariable=self._backup_target_var, width=20)
        folder.pack(side="left", fill="x", expand=True, padx=8)
        folder.bind("<Return>", lambda _e: self._backup_folder_changed())
        self._backup_list_after = None
        self._backup_target_var.trace_add("write", lambda *_a: self._list_backups_soon())

        self._build_backup_create(frame)
        self._build_backup_list(frame)
        self._build_undo_list(frame)
        return frame

    def _build_backup_create(self, parent) -> None:
        box = self.ttk.LabelFrame(parent, text="Make a backup", padding=(8, 4))
        box.pack(fill="x", pady=4)
        self._backup_what_var = self.tk.StringVar(master=self.root, value="small")
        self._backup_sizes: dict[str, int] = {}
        self._backup_measured: set = set()
        self._backup_what_buttons: dict = {}
        self._backup_component_vars: dict[str, "self.tk.BooleanVar"] = {}
        self._backup_part_boxes: dict = {}
        for key in ("small", "all", "some"):
            button = self.ttk.Radiobutton(
                box, variable=self._backup_what_var, value=key, command=self._show_backup_parts)
            button.pack(anchor="w", pady=1)
            self._backup_what_buttons[key] = button
        self._backup_parts_frame = parts = self.ttk.Frame(box, padding=(24, 0, 0, 4))
        for i, (key, name) in enumerate(_BACKUP_COMPONENTS):
            var = self.tk.BooleanVar(master=self.root, value=True)
            self._backup_component_vars[key] = var
            tick = self.ttk.Checkbutton(parts, text=name, variable=var, command=self._show_backup_sizes)
            tick.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 24), pady=1)
            self._backup_part_boxes[key] = tick
        self._backup_create_row = row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(6, 2))
        self.ttk.Label(row, text="Note").pack(side="left")
        self.ttk.Button(
            row, text="Back up now", style="Main.TButton", command=self._run_backup_create,
        ).pack(side="right")
        self._backup_label_var = self.tk.StringVar(master=self.root)
        note = self.ttk.Entry(row, textvariable=self._backup_label_var, width=20)
        note.pack(side="left", fill="x", expand=True, padx=8)
        note.bind("<Return>", lambda _e: self._run_backup_create())
        self._show_backup_sizes()

    def _build_backup_list(self, parent) -> None:
        box = self.ttk.LabelFrame(parent, text="Your backups", padding=(8, 4))
        box.pack(fill="x", pady=4)
        self._backup_entries: dict[str, dict] = {}
        self._backup_elsewhere: list[str] = []
        self._backup_table = Table(
            self, box, (("made", "Made", 130), ("note", "Note", 120), ("contains", "Contains", 150, True),
                        ("size", "Size", 75), ("status", "Status", 95)),
            height=6, empty="Looking for backups…",
        )
        self._backup_table.frame.pack(fill="x")
        tree = self._backup_table.tree
        tree.bind("<<TreeviewSelect>>", lambda _e: self._show_backup_note())
        for sequence in ("<Return>", "<Double-1>"):
            tree.bind(sequence, lambda _e: self._open_restore() if self._picked_backup() else None)
        self._backup_note_label = self._responsive_label(box, text="")
        self._backup_note_label.configure(style="Dim.TLabel")
        self._backup_note_label.pack(fill="x", pady=(4, 0))
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(4, 2))
        for text, command in (("Restore…", self._open_restore), ("See what changed", self._run_backup_diff),
                              ("Open a backup elsewhere…", self._open_backup_elsewhere)):
            self.ttk.Button(row, text=text, command=command).pack(side="left", padx=(0, 6))

    def _build_undo_list(self, parent) -> None:
        box = self.ttk.LabelFrame(parent, text="Undo one change", padding=(8, 4))
        box.pack(fill="x", pady=4)
        self._undo_copies: dict[str, dict] = {}
        self._undo_table = Table(
            self, box, (("when", "When", 130), ("what", "What", 300, True)),
            height=6, empty="Looking for copies…",
        )
        self._undo_table.frame.pack(fill="x")
        self._undo_table.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_undo_note())
        self._undo_table.tree.bind("<Return>", lambda _e: self._put_copy_back() if self._picked_copy() else None)
        self._undo_note_label = self._responsive_label(box, text="")
        self._undo_note_label.configure(style="Dim.TLabel")
        self._undo_note_label.pack(fill="x", pady=(4, 0))
        self.ttk.Button(box, text="Put this copy back", command=self._put_copy_back).pack(anchor="w", pady=(4, 2))

    def _run_scrub(self) -> None:
        do_fav = self._scrub_favorites_var.get()
        do_stats = self._scrub_stats_var.get()
        do_hs_fav = self._scrub_hs_favorites_var.get()
        if not do_fav and not do_stats and not do_hs_fav:
            self._flash_validation("Check at least one option to scrub.")
            return
        backup_dir = self._scrub_backup_var.get().strip()
        apply_ = self._global_apply_var.get()
        if not do_stats and (self._scrub_games_var.get().strip(" |") or self._scrub_wheels_var.get().strip(" |")):
            self._flash_validation(
                "The wheels and games typed are for play statistics: check Play statistics, or empty them."
            )
            return
        picked = self._scrub_picked_stats_args() if do_stats else []
        if picked is None:
            return
        if picked:
            self._run_scrub_picked(picked, backup_dir, apply_, do_fav or do_hs_fav)
            return
        if apply_ and not backup_dir and do_stats:
            if not self.messagebox.askyesno(
                "No backup configured",
                "You are about to permanently delete Statistics.ini files "
                "with no backup.\n\n"
                "Statistics cannot be regenerated by SpinDoctor — all play "
                "history will be lost permanently.\n\n"
                "Continue without a backup?",
            ):
                return
        if apply_:
            what = []
            if do_fav:
                what.append("favorites store")
            if do_stats:
                what.append("play statistics")
            if do_hs_fav:
                what.append("HyperSpin per-system favorites")
            if not self.messagebox.askyesno(
                "Confirm scrub",
                f"This will permanently delete: {' + '.join(what)}.\n\n"
                + ("A backup is made first, and Restore puts everything back. Continue?"
                   if backup_dir else "This cannot be undone. Continue?"),
            ):
                return
        args = ["scrub"]
        # Build flag list — when both fav+stats but not hs_fav, omit flags
        # (scrub defaults to both). Always pass explicit flags when hs_fav
        # is involved, since it never defaults on.
        if do_hs_fav or not (do_fav and do_stats):
            if do_fav:
                args.append("--favorites")
            if do_stats:
                args.append("--stats")
            if do_hs_fav:
                args.append("--hs-favorites")
        if backup_dir:
            args += ["--backup-dir", backup_dir]
        if apply_:
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _scrub_picked_stats_args(self) -> Optional[list[str]]:
        """``--system`` / ``--game`` / ``--keep-game`` from Reset wheel data:
        ``[]`` for every game on every wheel, None (after saying why) when the
        form doesn't add up."""
        mode = self._scrub_stats_mode_var.get()
        wheels = [n.strip() for n in self._scrub_wheels_var.get().split("|") if n.strip()]
        games = [n.strip() for n in self._scrub_games_var.get().split("|") if n.strip()]
        if mode not in _SCRUB_STATS_MODES[1:]:
            if games:
                self._flash_validation(
                    "To use the game names, pick 'Only these games' or "
                    "'Every game except these' in Play statistics of, or empty Games."
                )
                return None
            flag = ""
        elif not games:
            self._flash_validation(
                "Type the names of the games to "
                + ("clear." if mode == _SCRUB_STATS_MODES[1] else "keep.")
            )
            return None
        else:
            flag = "--game" if mode == _SCRUB_STATS_MODES[1] else "--keep-game"
        args: list[str] = []
        for name in wheels:
            args += ["--system", name]
        for name in games:
            args += [flag, name]
        return args

    def _run_scrub_picked(self, picked: list[str], backup_dir: str, apply_: bool,
                          favorites_checked: bool) -> None:
        """``scrub --stats`` for picked wheels / games: edits the statistics."""
        # Favorites starts out checked, so it isn't a reason to refuse the pick.
        favorites_stay = ("Your favorites stay as they are: a run for picked wheels or games only "
                          "clears play statistics.\n\n" if favorites_checked else "")
        if apply_:
            mode = self._scrub_stats_mode_var.get()
            wheels = [picked[i + 1] for i in range(0, len(picked), 2) if picked[i] == "--system"]
            games = [picked[i + 1] for i in range(0, len(picked), 2) if picked[i] != "--system"]
            if mode == _SCRUB_STATS_MODES[1]:
                what = "these games: " + ", ".join(games)
            elif mode == _SCRUB_STATS_MODES[2]:
                what = "every game except " + ", ".join(games)
            else:
                what = "every game"
            where = ("on " + ", ".join(wheels)) if wheels else "on every wheel"
            if not self.messagebox.askyesno(
                "Confirm scrub",
                f"This will clear the play statistics of {what}, {where}.\n\n{favorites_stay}"
                + ("The files it changes are backed up first; Restore puts them back.\n\n"
                   if backup_dir else
                   "No backup is set, so this can't be undone.\n\n")
                + "Continue?",
            ):
                return
        if favorites_stay:
            self._append_output(f"\n{favorites_stay.strip()}\n")
        args = ["scrub", "--stats"] + picked
        if backup_dir:
            args += ["--backup-dir", backup_dir]
        if apply_:
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_scrub_restore(self) -> None:
        path = self._scrub_restore_path_var.get().strip()
        if not path:
            self._flash_validation(
                "Pick the scrub backup folder to restore from "
                "(a scrub-<timestamp> folder, or the folder it is in for the newest one)."
            )
            return
        options = []
        if self._global_apply_var.get():
            if not self.messagebox.askyesno(
                "Confirm restore",
                f"Restore files from:\n{path}\n\n"
                "If this folder holds several scrub backups, the newest is used; run it with "
                "Apply changes off to see which.\n\n"
                "Files that changed since are copied to a folder beside the backup first, "
                "then replaced. Continue?",
            ):
                return
            options = ["--apply"]
        self._run_cli("spindoctor", _with_names(["scrub-restore"], [path], options))

    def _backup_dir_var(self):
        """A box that shows Setup's backup folder, and follows it until you pick another."""
        folder = load_config().backup_dir or ""
        var = self.tk.StringVar(value=folder)
        self._backup_dir_boxes.append([var, folder])
        return var

    def _source_var(self):
        """A Source box's choice: the default source, and it follows it until you pick another."""
        choice = _source_choice(load_config().default_metadata_source)
        var = self.tk.StringVar(value=choice)
        self._source_boxes.append([var, choice])
        return var

    def _browse_backup_dir(self, var, title: str) -> None:
        path = self.filedialog.askdirectory(
            title=title, initialdir=var.get() or str(Path.home()),
        )
        if path:
            # Match the Setup tab: keep separators native to the OS so
            # paths copy-pasted into a Windows shell don't trip on
            # forward slashes.
            var.set(str(Path(path)))

    def _refresh_backup_page(self) -> None:
        self._backup_folder_changed()
        self._list_saved_copies()

    # -- make a backup

    def _show_backup_parts(self) -> None:
        if self._backup_what_var.get() == "some":
            self._backup_parts_frame.pack(fill="x", before=self._backup_create_row)
        else:
            self._backup_parts_frame.pack_forget()

    def _show_backup_sizes(self) -> None:
        """Put the size of each part behind its name, as far as they are known."""
        def size(keys) -> str:
            # A part that isn't set up has none.
            if not any(set(keys) <= done for done in self._backup_measured):
                return "  (counting…)" if getattr(self, "_backup_measuring", False) else ""
            return f"  ({_format_bytes_util(sum(self._backup_sizes.get(key, 0) for key in keys))})"

        for what, text, keys in (("small", "Settings and game lists", _SMALL_BACKUP),
                                 ("all", "Everything", tuple(_PART_NAMES))):
            self._backup_what_buttons[what].configure(text=text + size(keys))
        ticked = [key for key, var in self._backup_component_vars.items() if var.get()]
        known = size(ticked) if ticked and self._backup_what_var.get() == "some" else ""
        self._backup_what_buttons["some"].configure(text="Choose parts…" + known)
        for key, tick in self._backup_part_boxes.items():
            tick.configure(text=_PART_NAMES[key] + size((key,)))

    def _measure_backup(self) -> None:
        """Find out how large a backup gets. Counting a big library takes
        minutes, so it is done once, with the small choice first."""
        target = _typed_folder(self._backup_target_var)
        todo = next((keys for keys in (_SMALL_BACKUP, tuple(_PART_NAMES))
                     if frozenset(keys) not in self._backup_measured), None)
        if todo is None or not target or getattr(self, "_backup_measuring", False):
            return
        args = ["backup", "create", "--target", target, "--include", ",".join(todo), "--json"]
        self._backup_measuring = True
        self._show_backup_sizes()

        def done(plan) -> None:
            self._backup_measuring = False
            self._backup_sizes.update({part["component"]: part["size_bytes"] for part in plan["parts"]})
            self._backup_measured.add(frozenset(todo))
            self._measure_backup()
            self._show_backup_sizes()

        def failed(_exc) -> None:
            self._backup_measuring = False      # the next visit tries again
            self._show_backup_sizes()

        self._run_background(lambda: self._cli_json(args, timeout=None), done, failed)

    @staticmethod
    def _selected_components(variables, total) -> Optional[str]:
        selected = [key for key, var in variables.items() if var.get()]
        return None if len(selected) == total else ",".join(selected)

    def _selected_backup_components(self) -> Optional[str]:
        """Return a comma-separated `--include` value, or None for "all".

        ``None`` lets the underlying CLI pick its default ("all"), which
        avoids re-listing every component in the argv.
        """
        what = self._backup_what_var.get()
        if what == "some":
            return self._selected_components(self._backup_component_vars, len(_BACKUP_COMPONENTS))
        return ",".join(_SMALL_BACKUP) if what == "small" else None

    def _run_backup_create(self) -> None:
        target = _typed_folder(self._backup_target_var)
        if not target:
            self._flash_validation("Choose the backup folder first.")
            return
        include = self._selected_backup_components()
        if include == "":
            self._flash_validation("Tick at least one part to back up.")
            return
        args = ["backup", "create", "--target", target]
        if include is not None:
            args += ["--include", include]
        label = self._backup_label_var.get().strip()
        if label:
            args += ["--label", label]
        applied = self._global_apply_var.get()
        if applied:
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")

        def done(rc: int) -> None:
            if not applied:
                return
            if rc == 0:
                self._backup_label_var.set("")      # it was this backup's
            self._list_backups(pick_newest=rc == 0)     # one that is incomplete is listed too

        self._run_cli("spindoctor", args, on_complete=done)

    # -- your backups

    def _list_backups_soon(self) -> None:
        """Look in the backup folder once the typing stops."""
        if self._backup_list_after is not None:
            self.root.after_cancel(self._backup_list_after)
        self._backup_list_after = self.root.after(600, self._backup_folder_changed)

    def _backup_folder_changed(self) -> None:
        if self._backup_list_after is not None:
            self.root.after_cancel(self._backup_list_after)
            self._backup_list_after = None
        self._list_backups()
        self._measure_backup()

    def _list_backups(self, *, pick_newest: bool = False) -> None:
        """Fill the list from ``backup list --json``, off the Tk thread."""
        target = _typed_folder(self._backup_target_var)
        elsewhere = list(self._backup_elsewhere)
        self._backup_listing = listing = getattr(self, "_backup_listing", 0) + 1

        def read():
            found = []
            for folder in ([target] if target else []) + elsewhere:
                found += self._cli_json(["backup", "list", "--target", folder, "--json"], timeout=120)
            return found, free_bytes(Path(target)) if target else 0

        def done(answer) -> None:
            if self._backup_listing != listing:
                return      # a later one is on its way
            found, free = answer
            self._backup_room_label.configure(text=f"{_format_bytes_util(free)} free" if free else "")
            self._backup_table.set_empty(
                f"No backups in {target} yet." if target else "Choose the backup folder above to see what is in it.")
            self._show_backups(found, pick_newest=pick_newest)

        def failed(exc) -> None:
            if self._backup_listing == listing:
                self._show_backups([])
                self._backup_table.set_empty(f"The backups couldn't be listed: {_lookup_error(exc)}")

        self._run_background(read, done, failed)

    def _show_backups(self, found: "list[dict]", *, pick_newest: bool = False) -> None:
        """Newest first. The picked one stays; else the newest whole one is picked."""
        entries = {os.path.normcase(os.path.normpath(entry["path"])): entry for entry in found}
        newest_first = sorted(entries.values(), key=_backup_time, reverse=True)
        self._backup_entries = {entry["path"]: entry for entry in newest_first}
        rows, colors = [], {}
        for path, entry in self._backup_entries.items():
            word, colors[path] = _BACKUP_STATUS.get(entry["status"], (entry["status"], ""))
            rows.append((path, (
                _when_text(_backup_time(entry)), entry["label"], _backup_contents(entry["components"]),
                _format_bytes_util(entry["size_bytes"]) if entry["size_bytes"] else "", word)))
        self._backup_table.fill(rows, tags=colors)
        if pick_newest or self._picked_backup() is None:
            best = [[path for path, entry in self._backup_entries.items() if entry["status"] == status]
                    for status in ("complete", "unchecked")]
            self._pick_backup((best[0] or best[1] or list(self._backup_entries) or [""])[0])
        self._show_backup_note()

    def _pick_backup(self, path: str) -> None:
        if path:
            tree = self._backup_table.tree
            tree.selection_set(path)
            tree.focus(path)
            tree.see(path)

    def _picked_backup(self) -> "Optional[dict]":
        picked = self._backup_table.tree.selection()
        return self._backup_entries.get(picked[0]) if picked else None

    def _show_backup_note(self) -> None:
        """Where the selected backup is, and what is wrong with it."""
        entry = self._picked_backup()
        lines = [] if entry is None else [
            entry["path"], entry["status_note"], *entry["problems"][:3],
            f"and {len(entry['problems']) - 3} more. The backup's manifest.json has them all."
            if len(entry["problems"]) > 3 else ""]
        self._backup_note_label.configure(
            text="\n".join(filter(None, lines)),
            style="Warn.TLabel" if entry and entry["status"] not in ("complete", "unchecked") else "Dim.TLabel")

    def _open_backup_elsewhere(self) -> None:
        """Add a backup, or the backups in a folder, that isn't in the backup folder to the list."""
        picked = self.filedialog.askdirectory(
            title="Choose a backup, or a folder with backups",
            initialdir=self._resolve_initialdir(_typed_folder(self._backup_target_var)))
        if not picked:
            return
        folder = str(Path(picked))

        def done(found) -> None:
            if not found:
                self._flash_validation(f"There is no SpinDoctor backup in {folder}.")
                return
            if folder not in self._backup_elsewhere:
                self._backup_elsewhere.append(folder)
            self._show_backups(list(self._backup_entries.values()) + found)
            self._pick_backup(found[-1]["path"])

        self._run_background(
            lambda: self._cli_json(["backup", "list", "--target", folder, "--json"], timeout=120), done,
            lambda exc: self._flash_validation(f"{folder} couldn't be read: {_lookup_error(exc)}"))

    def _run_backup_diff(self) -> None:
        entry = self._picked_backup()
        if entry is None:
            self._flash_validation("Select a backup in the list first.")
            return
        self._run_cli("spindoctor", ["diff", entry["path"]])

    # -- restore

    def _open_restore(self) -> None:
        entry = self._picked_backup()
        if entry is None:
            self._flash_validation("Select a backup in the list first.")
            return
        if not entry["parts"]:
            self.messagebox.showerror(
                "This backup can't be restored",
                "\n".join(entry["problems"]) or "There is nothing in it that SpinDoctor can restore.")
            return
        opened = getattr(self, "_restore_window", None)
        if opened is not None:
            opened.close()
        self._restore_window = _RestoreWindow(self, entry)

    def _run_backup_restore(self, args: "list[str]", on_start: Callable[[], None] = lambda: None) -> None:
        """`backup restore` with *args*; with Apply changes on, after a question that says what it replaces."""
        if self._global_verbose_var.get():
            args = args + ["--verbose"]
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", args)
            return
        if self._refused_as_busy() or getattr(self, "_backup_restore_checking", False):
            return
        self._backup_restore_checking = True
        self._set_status("Checking what this restore would change. A large library takes a while.")

        def failed(_exc):
            self._backup_restore_checking = False
            # The preview fails the same way, and says why.
            self._run_cli("spindoctor", args)

        def done(plan):
            self._backup_restore_checking = False
            self._set_status("Ready.")
            if not isinstance(plan, dict) or not plan.get("parts"):
                self._run_cli("spindoctor", args)
                return
            if plan["overlaps"]:
                self.messagebox.showerror("Move the backup first", "\n\n".join(plan["overlaps"]))
                return
            if plan["shortage"]:
                self.messagebox.showerror("Not enough room", plan["shortage"])
                return
            if self.messagebox.askyesno("Restore backup?", self._restore_question(plan)):
                on_start()
                self._run_cli("spindoctor", args + ["--apply"],
                              on_complete=lambda _rc: self._refresh_backup_page())

        # No time limit: every file is compared, which can take minutes.
        self._run_background(lambda: self._cli_json(args + ["--json"], timeout=None), done, failed)

    @staticmethod
    def _restore_question(plan: dict) -> str:
        """What ``backup restore --json`` says will happen, as a question."""
        def names(parts) -> str:
            return ", ".join(_PART_NAMES.get(part, part) for part in parts)

        lines = [f"This restores these parts from\n{plan['backup']}\n"]
        if plan["status"] != "complete":
            lines.insert(0, f"This backup is {plan['status']}. {plan['status_note']}\n")
        for part in plan["parts"]:
            what = f"• {names([part['component']])}, to {part['to']}: "
            what += f"replaces {_files(part['replaced'])} (not the same as the backup's: {part['changed']:,})"
            if part["newer"]:
                what += f", keeps {_files(part['newer'])} newer than the backup's"
            what += (", keeps the rest of that folder" if part["component"] == "hyperspin-app" else
                     f", keeps {_files(part['kept'])} the backup doesn't have")
            lines.append(what)
        if plan["skipped"]:
            lines.append("\nNot restored, because this backup doesn't have them: "
                         + names(part.split(":")[0] for part in plan["skipped"]))
        if plan["not_chosen"]:
            lines.append("\nNot restored, because you left them out: " + names(plan["not_chosen"]))
        if plan["notes"]:
            lines.append("\n" + "\n".join(plan["notes"]))
        saved = names(plan["saved_first"])
        lines.append((f"\nThe files of {saved} are saved first, as a new backup beside this one. Other replaced"
                      if saved else "\nReplaced") + " files can't be brought back. Continue?")
        return "\n".join(lines)

    # -- undo one change

    def _list_saved_copies(self) -> None:
        """Fill the list from ``backup sidecar list --json``, one at a time: it
        looks through every folder SpinDoctor changes files in."""
        if getattr(self, "_undo_listing", False):
            self._undo_again = True
            return
        self._undo_listing, self._undo_again = True, False

        def finish() -> None:
            self._undo_listing = False
            if self._undo_again:
                self._list_saved_copies()

        def done(found) -> None:
            self._undo_table.set_empty(
                "No copies yet. SpinDoctor makes one before it changes a file, while "
                "'Back up files before changing them' is on in Setup.")
            self._undo_older = len(found) - _MOST_COPIES
            self._undo_copies = {copy["path"]: copy for copy in found[:_MOST_COPIES]}
            self._undo_table.fill([(path, (_when_text(copy["when"]), copy["what"]))
                                   for path, copy in self._undo_copies.items()])
            self._show_undo_note()
            finish()

        def failed(exc) -> None:
            self._undo_table.set_empty(f"The copies couldn't be listed: {_lookup_error(exc)}")
            finish()

        self._run_background(
            lambda: self._cli_json(["backup", "sidecar", "list", "--json"], timeout=None), done, failed)

    def _picked_copy(self) -> "Optional[dict]":
        picked = self._undo_table.tree.selection()
        return self._undo_copies.get(picked[0]) if picked else None

    def _show_undo_note(self) -> None:
        copy = self._picked_copy()
        text = copy["path"] if copy else ""
        if not copy and getattr(self, "_undo_older", 0) > 0:
            text = (f"These are the newest {_MOST_COPIES}. {self._undo_older:,} older ones are listed by "
                    "'backup sidecar list' in Console.")
        self._undo_note_label.configure(text=text)

    def _put_copy_back(self) -> None:
        copy = self._picked_copy()
        if copy is None:
            self._flash_validation("Select a change in the list first.")
            return
        path, options = copy["path"], []
        if copy["kind"] == "ledblinky":
            args = ["backup", "restore", "--backup", path, "--include", "ledblinky", "--overwrite"]
            lost = ("The LEDBlinky folder's files are replaced, including anything changed since. They are "
                    "saved first, as a new backup next to this one.")
        elif copy["kind"] == "reset":
            args = ["scrub-restore", path]
            lost = "Files that changed since are copied to a folder beside this one first, then replaced."
        elif copy["file"]:
            args = ["backup", "sidecar", "restore", copy["file"], "--from", path]
            lost = (f"This replaces\n{copy['file']}\n\nAll changes since then go. The file as it is now is "
                    "copied first, so this can be undone here too.")
        else:
            self.messagebox.showinfo(
                "Which file is it?",
                "SpinDoctor can't tell which file this is a copy of: more than one file has its name, or none "
                f"has now. To use it, copy it by hand:\n{path}")
            return
        main_menu = self._is_main_menu(copy["file"])
        if self._global_apply_var.get():
            if main_menu and getattr(self, "_mm_dirty", False):
                lost += "\n\nThe Systems page has changes that aren't saved yet. They go too."
            if not self.messagebox.askyesno(
                    "Put this copy back?",
                    f"{copy['what']}, as it was: {_when_text(copy['when'])}."
                    f"\n\n{lost}\n\nContinue?"):
                return
            options = ["--apply"]
            if copy["kind"] == "ledblinky":
                # The newest backup is then the copy of what this one replaces.
                self._led_restore_given = None

        def done(rc: int) -> None:
            if not options:
                return
            self._list_saved_copies()
            self._list_backups()
            if main_menu and getattr(self, "_mm_tree", None) is not None:
                self._mm_restore_done(rc)

        self._run_cli("spindoctor", args + options, on_complete=done)

    def _is_main_menu(self, file: str) -> bool:
        menu = self._mm_xml_path() if file else None
        return menu is not None and os.path.normcase(os.path.normpath(file)) == os.path.normcase(
            os.path.normpath(str(menu)))

    # ── Migrate tab ───────────────────────────────────────────────────────────

    def _build_migrate_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        self._migrate_job = self.tk.StringVar(master=self.root, value="move")
        for job, text in (("move", "Move or copy my library"),
                          ("fix", "Fix paths: I moved it, or a drive letter changed")):
            self.ttk.Radiobutton(frame, text=text, value=job, variable=self._migrate_job,
                                 command=self._show_migrate_job).pack(anchor="w", pady=1)
        jobs = self.ttk.Frame(frame)
        jobs.pack(fill="x", pady=(8, 0))
        self._migrate_jobs = {"move": self._build_migrate_move(jobs), "fix": self._build_migrate_fix(jobs)}

        undo = self.ttk.LabelFrame(frame, text="Undo")
        undo.pack(fill="x", pady=(10, 0))
        undo.columnconfigure(0, weight=1)
        self._migrate_runs: list = []
        self._migrate_undo_combo = self.ttk.Combobox(undo, state="readonly", width=20)
        self._migrate_undo_combo.grid(row=0, column=0, sticky="ew", padx=6, pady=6)
        self._migrate_undo_btn = self.ttk.Button(undo, text="Undo", command=self._run_migrate_undo)
        self._migrate_undo_btn.grid(row=0, column=1, padx=(0, 6), pady=6)

        self._global_apply_var.trace_add("write", lambda *_a: self._label_migrate_buttons())
        self._show_migrate_job()
        self._show_migrate_mode()
        self._when_shown("Migration", self._refresh_migration)
        return frame

    def _build_migrate_move(self, parent):
        box = self.ttk.LabelFrame(parent, text="Move or copy")
        self._migrate_target_var = self.tk.StringVar(master=self.root)
        self._migrate_folder_rows(box, [("New folder", self._migrate_target_var, "Pick the new folder")],
                                  self._run_migrate)
        self._migrate_table = Table(
            self, box, [("part", "Part", 180), ("now", "Now", 200, True)],
            height=len(_MIGRATE_COMPONENTS), checks=True, empty="Reading your folders…")
        self._migrate_table.frame.pack(fill="x", padx=6, pady=(4, 6))

        self._migrate_keep_source_var = self.tk.BooleanVar(master=self.root, value=False)
        modes = self.ttk.Frame(box)
        modes.pack(fill="x", padx=6)
        for value, text in ((False, "Move"), (True, "Copy, and keep the old folders")):
            self.ttk.Radiobutton(modes, text=text, value=value, variable=self._migrate_keep_source_var,
                                 command=self._show_migrate_mode).pack(side="left", padx=(0, 16))

        self._migrate_more = Fold(self, box, "More options")
        self._migrate_more.frame.pack(fill="x", padx=6)
        more = self._migrate_more.body
        self._migrate_preserve_names_var = self.tk.BooleanVar(master=self.root, value=False)
        names = self.ttk.Checkbutton(more, text="Keep the names my folders have now",
                                     variable=self._migrate_preserve_names_var)
        names.pack(anchor="w", pady=1)
        _attach_tooltip(
            names,
            "Off: the new folders are called Games, HyperSpin, Emulators, RocketLauncher, and LEDBlinky, "
            "whatever yours are called now. Turn it on when scripts of your own use the old names.",
            self.tk,
        )
        self._migrate_for_move = self.ttk.Frame(more)
        self._migrate_no_update_config_var = self.tk.BooleanVar(master=self.root, value=False)
        self.ttk.Checkbutton(self._migrate_for_move, text="Don't change the folders in SpinDoctor's settings",
                             variable=self._migrate_no_update_config_var).pack(anchor="w", pady=1)
        self._migrate_for_copy = self.ttk.Frame(more)
        self._migrate_verify_var = self.tk.BooleanVar(master=self.root, value=False)
        self.ttk.Checkbutton(self._migrate_for_copy, text="Read every copied file again to check it (slow)",
                             variable=self._migrate_verify_var).pack(anchor="w", pady=1)
        self._responsive_label(
            self._migrate_for_copy, text="To copy only some systems' games, tick them here. None ticked copies all.",
        ).pack(fill="x", pady=(6, 2))
        self._migrate_systems = Table(
            self, self._migrate_for_copy, [("system", "System", 240, True), ("note", "", 110)],
            height=6, checks=True)
        self._migrate_systems.frame.pack(fill="x")
        buttons = self.ttk.Frame(self._migrate_for_copy)
        buttons.pack(fill="x", pady=(4, 0))
        for text, on in (("Tick all", True), ("Untick all", False)):
            self.ttk.Button(buttons, text=text, command=lambda on=on: self._tick_migrate_systems(on)).pack(
                side="left", padx=(0, 6))
        # The startup scan ran before this page existed.
        self._fill_migrate_systems()

        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(8, 8))
        self._migrate_go = self.ttk.Button(row, style="Main.TButton", command=self._run_migrate)
        self._migrate_go.pack(side="left")
        self.ttk.Label(row, text="Close HyperSpin first.", style="Dim.TLabel").pack(side="left", padx=8)
        self.ttk.Button(row, text="Back up…", command=lambda: self._select_page("Backup & Restore")).pack(side="left")
        return box

    def _build_migrate_fix(self, parent):
        box = self.ttk.LabelFrame(parent, text="Fix paths")
        self._responsive_label(
            box, text="Changes the old folder to the new one in the settings of SpinDoctor, HyperSpin, RocketLauncher, "
                      "and LEDBlinky. It moves no files. For a new drive letter, type only the drives, such as D: and E:.",
        ).pack(fill="x", padx=6, pady=(4, 2))
        self._fix_from_var = self.tk.StringVar(master=self.root)
        self._fix_to_var = self.tk.StringVar(master=self.root)
        self._migrate_folder_rows(box, [("Old folder", self._fix_from_var, "Pick the old folder"),
                                        ("New folder", self._fix_to_var, "Pick the folder it is in now")],
                                  self._run_fix_paths)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 8))
        self._fix_go = self.ttk.Button(row, style="Main.TButton", command=self._run_fix_paths)
        self._fix_go.pack(side="left")
        self.ttk.Label(row, text="Close HyperSpin first.", style="Dim.TLabel").pack(side="left", padx=8)
        self.ttk.Separator(box).pack(fill="x", padx=6)
        self._responsive_label(
            box, text="If RocketLauncher looks for games in the wrong place, this gives it each system's games folder "
                      "from SpinDoctor's settings. Its emulators stay as they are.",
        ).pack(fill="x", padx=6, pady=(6, 2))
        self.ttk.Button(box, text="Update RocketLauncher INIs", command=self._run_migrate_rom_paths).pack(
            anchor="w", padx=6, pady=(2, 8))
        return box

    def _migrate_folder_rows(self, parent, rows, run) -> None:
        """A label, a box, and Browse for each of *rows*; Enter in a box does *run*."""
        grid = self.ttk.Frame(parent)
        grid.pack(fill="x", padx=6, pady=(6, 2))
        grid.columnconfigure(1, weight=1)
        for number, (label, var, title) in enumerate(rows):
            self.ttk.Label(grid, text=label).grid(row=number, column=0, sticky="w", pady=2)
            entry = self.ttk.Entry(grid, textvariable=var, width=20)
            entry.grid(row=number, column=1, sticky="ew", padx=6, pady=2)
            entry.bind("<Return>", lambda _e: run())
            self.ttk.Button(grid, text="Browse", command=lambda var=var, title=title: self._browse_backup_dir(
                var, title)).grid(row=number, column=2, pady=2)

    def _show_migrate_job(self) -> None:
        for job, box in self._migrate_jobs.items():
            if job == self._migrate_job.get():
                box.pack(fill="x")
            else:
                box.pack_forget()

    def _show_migrate_mode(self) -> None:
        """Only the options that do something for a move, or for a copy."""
        copying = self._migrate_keep_source_var.get()
        (self._migrate_for_move if copying else self._migrate_for_copy).pack_forget()
        (self._migrate_for_copy if copying else self._migrate_for_move).pack(fill="x")
        self._migrate_more.set_hint("folder names, a check of the copy, and single systems" if copying
                                    else "folder names, and SpinDoctor's settings")
        self._label_migrate_buttons()

    def _label_migrate_buttons(self) -> None:
        now = self._global_apply_var.get()
        job = "copy" if self._migrate_keep_source_var.get() else "move"
        self._migrate_go.configure(text=f"{job.capitalize()} now" if now else f"Preview {job}")
        self._fix_go.configure(text="Fix paths now" if now else "Preview paths")

    def _tick_migrate_systems(self, on: bool) -> None:
        for name in self._migrate_systems.tree.get_children():
            self._migrate_systems.set_checked(name, on)

    def _refresh_migration(self) -> None:
        """Read where the folders are, and which runs can be undone."""
        self._migrate_reads = read = getattr(self, "_migrate_reads", 0) + 1

        def newest(show):
            """*show*, unless the page was read again since: a slow read would bring old rows back."""
            return lambda found: show(found) if read == self._migrate_reads else None

        def read_folders():
            cfg = load_config()
            folders = {key: getattr(cfg, f"{key}_dir") or "" for key, _name in _MIGRATE_COMPONENTS}
            return folders, {key for key, folder in folders.items() if os.path.isdir(folder)}

        def show_folders(found) -> None:
            folders, there = found
            table, rows = self._migrate_table, []
            for key, name in _MIGRATE_COMPONENTS:
                now = folders[key] or "Not set on the Setup page"
                rows.append((key, (name, now if key in there or not folders[key] else f"{now} (not found)")))
            table.fill(rows, tags={key: "warn" if folders[key] else "dim" for key in folders if key not in there},
                       checked=table.checked() if table.tree.get_children() else folders)
            if not self._fix_from_var.get().strip():
                self._fix_from_var.set(_common_folder(folders.values()))

        self._run_background(
            read_folders, newest(show_folders),
            newest(lambda exc: self._migrate_table.set_empty(f"Your folders couldn't be read: {exc}")))
        if not self._migrate_runs:
            self._show_migrate_runs([], "Reading…")
        self._run_background(
            lambda: self._cli_json(["migrate", "--list-manifests", "--json"]),
            newest(lambda runs: self._show_migrate_runs(runs[::-1], "Nothing to undo")),
            newest(lambda exc: self._show_migrate_runs([], f"The list couldn't be read: {exc}")))

    def _show_migrate_runs(self, runs: list, none: str) -> None:
        picked = self._migrate_undo_combo.current()
        name = self._migrate_runs[picked]["name"] if picked > 0 else ""     # the first is only the newest
        self._migrate_runs = runs
        self._migrate_undo_combo.configure(values=[run["run"] for run in runs], state="readonly" if runs else "disabled")
        self._migrate_undo_btn.configure(state="normal" if runs else "disabled")
        if runs:
            self._migrate_undo_combo.current(next((n for n, run in enumerate(runs) if run["name"] == name), 0))
        else:
            self._migrate_undo_combo.set(none)

    def _selected_migrate_components(self) -> Optional[str]:
        """Return a comma-separated `--include` value, or None for "all"."""
        checked = self._migrate_table.checked()
        return None if len(checked) == len(_MIGRATE_COMPONENTS) else ",".join(checked)

    def _run_migrate(self) -> None:
        target = _typed_folder(self._migrate_target_var)
        if not target:
            self._flash_validation("Fill in the new folder first.")
            return
        include = self._selected_migrate_components()
        if include == "":
            self._flash_validation("Tick at least one folder first.")
            return
        args = ["migrate", "--target", target]
        if include is not None:
            args += ["--include", include]
        copying = self._migrate_keep_source_var.get()
        if copying:
            args.append("--keep-source")
            systems = self._migrate_systems.checked()
            # Every system ticked is the same as none: the whole games folder.
            if len(systems) < len(self._migrate_systems.tree.get_children()):
                for name in systems:
                    args += ["--systems", name]
            if self._migrate_verify_var.get():
                args.append("--verify")
        elif self._migrate_no_update_config_var.get():
            args.append("--no-update-config")
        if self._migrate_preserve_names_var.get():
            args.append("--preserve-names")
        if self._global_apply_var.get():
            if not self.messagebox.askyesno(*self._migrate_question(target, args)):
                return
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args, on_complete=lambda _code: self._refresh_migration())

    def _migrate_question(self, target: str, args: Sequence[str]) -> tuple[str, str]:
        table = self._migrate_table
        folders = "\n".join("{}: {}".format(*table.tree.item(key, "values")[1:]) for key in table.checked())
        some = args.count("--systems")
        if "--keep-source" in args:
            return ("Copy the library?",
                    f"Copy these folders to {target}?\n\n{folders}\n\n"
                    + (f"Of the games, only the {some} system(s) you ticked are copied.\n\n" if some else "")
                    + "The originals stay, and everything keeps using them. Undo on this page deletes the copy.")
        return ("Move the library?",
                f"Move these folders to {target}?\n\n{folders}\n\n"
                "The old folders are deleted once everything is in the new place. "
                + ("SpinDoctor's settings keep naming the old folders, because you chose not to change them. "
                   if "--no-update-config" in args else "SpinDoctor's settings get the new folders. ")
                + "The paths in HyperSpin's, RocketLauncher's, and LEDBlinky's settings change too, after a backup."
                "\n\nUndo on this page moves everything back.")

    def _run_fix_paths(self) -> None:
        old, new = _typed_folder(self._fix_from_var), _typed_folder(self._fix_to_var)
        if not old or not new:
            self._flash_validation("Fill in the old and the new folder first.")
            return
        args = ["fix-paths", "--from", old, "--to", new]
        if self._global_apply_var.get():
            if not self.messagebox.askyesno(
                "Fix the paths?",
                f"Change {old} to {new} in the settings of SpinDoctor, HyperSpin, RocketLauncher, and LEDBlinky?\n\n"
                "No files are moved. Every settings file is backed up first, and Undo on this page takes it back.",
            ):
                return
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=lambda _code: self._refresh_migration())

    def _run_migrate_undo(self) -> None:
        picked = self._migrate_undo_combo.current()
        if not 0 <= picked < len(self._migrate_runs):
            self._flash_validation("There is nothing to undo.")
            return
        run = self._migrate_runs[picked]
        what = ("Change these paths back in every settings file? A path that was changed again since stays as it is."
                if run["name"].startswith("fix-paths-") else
                "Move these folders back, and restore the settings and paths from before?\n\n"
                "If they were copied, the copies are deleted, except any whose originals are gone or different now.")
        if not self.messagebox.askyesno(
            "Undo this run?",
            f"{run['run']}\n\n{what}\n\n"
            "This happens right away, even with Apply changes off: undo has no preview.",
        ):
            return
        args = ["migrate", "--undo", run["name"]]
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args, on_complete=lambda _code: self._refresh_migration())

    def _run_migrate_rom_paths(self) -> None:
        """ROM paths only: no Main Menu wheels, and no options from other pages."""
        args = ["generate-config", "--no-main-menu", "--no-global-emulators"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _on_games_system_change(self) -> None:
        """Another system was picked: its games and its PC box are read when the page is open."""
        self._gwm_on_system_change()
        self._pc_forget()
        self._gwm_autoload()

    def _gwm_autoload(self, _event=None) -> None:
        """Load the game-wheel table when the Games page is open.

        Runs on a system change and on every page switch, so a sidebar
        pick made on another page loads when you next open Games. It
        doesn't load in the background, which would also put "Loaded N
        games" in the status bar while you work on a different page.
        """
        nb = getattr(self, "_nb", None)
        names = getattr(self, "_tab_base_names", [])
        if nb is None or "Games" not in names:
            return
        try:
            if int(nb.index("current")) != names.index("Games"):
                return
        except Exception:  # noqa: BLE001 - notebook not realized yet
            return
        system = self._gwm_system_var.get().strip()
        if not system or system in (
            self._gwm_loaded_system, self._gwm_autoload_system,
        ):
            return
        self._gwm_autoload_system = system
        self._gwm_load()
        self._pc_refresh()

    def _build_games_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # Every part of this page is about the sidebar's system.
        self._games_system_var = self.tk.StringVar()
        self._gwm_system_var = self._games_system_var
        self._rename_system_var = self._games_system_var
        self._fixexe_system_var = self._games_system_var
        self._systems_old_var = self._games_system_var

        self._gwm_data: list[dict] = []
        self._gwm_loaded_system: str = ""
        self._gwm_dirty = False
        # Unsaved orders of other systems, put back when their system is picked again.
        self._gwm_drafts: dict[str, list[dict]] = {}
        # System the automatic load last tried, so a failing database is
        # reported once rather than on every visit to the page.
        self._gwm_autoload_system: str = ""
        self._gwm_find_job = None
        self._pc_job = None
        self._pc_games = False              # the system starts PC games
        self._pc_looks = {}

        self._sidebar_system_row(frame, self._games_system_var).pack(fill="x", pady=(0, 6))
        self._help_text(
            frame,
            text="Pick a game in the list: the boxes below are about that game. Ctrl or Shift picks several, to move or remove them together. Save order writes the order when Apply changes is on. Remove from wheel keeps the ROM and its media.",
        ).pack(fill="x")

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 4))
        self.ttk.Label(row, text="Find").pack(side="left")
        self._gwm_find_var = self.tk.StringVar()
        find = self.ttk.Entry(row, textvariable=self._gwm_find_var, width=26)
        find.pack(side="left", padx=(6, 0))
        find.bind("<Return>", lambda _e: self._gwm_find_first())
        find.bind("<Escape>", lambda _e: self._gwm_find_var.set(""))
        self._gwm_find_var.trace_add("write", lambda *_a: self._gwm_find_soon())
        reload_btn = self.ttk.Button(row, text="↻", width=3, command=self._gwm_load)
        reload_btn.pack(side="right")
        _attach_tooltip(
            reload_btn, "Read the games again. Asks first when the order isn't saved.", self.tk)
        self._gwm_count_label = self._responsive_label(row, text="")
        self._gwm_count_label.configure(style="Dim.TLabel")
        self._gwm_count_label.pack(side="left", fill="x", expand=True, padx=(12, 6))

        table = self._gwm_table = Table(self, frame, (
            ("pos", "#", 54), ("desc", "Title", 320, True), ("name", "ROM name", 260, True),
        ), height=13, selectmode="extended", empty="Pick a system in the sidebar.")
        table.frame.pack(fill="x", pady=(0, 6))
        tree = self._gwm_tree = table.tree
        tree.bind("<Alt-Up>",   lambda e: self._gwm_move_up() or "break")
        tree.bind("<Alt-Down>", lambda e: self._gwm_move_down() or "break")
        tree.bind("<<TreeviewSelect>>", lambda e: self._gwm_pick_game(), add=True)

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 8))
        self._gwm_goto_var = self._reorder_toolbar(
            row, self._gwm_move_up, self._gwm_move_down,
            self._gwm_move_to_pos, save=self._gwm_save_order,
        )
        menu_button(self, row, "Sort", (
            ("By title", lambda: self._gwm_sort("description")),
            ("By ROM name", lambda: self._gwm_sort("name")),
        )).pack(side="left", padx=(8, 0))

        box = self._gwm_box = self.ttk.LabelFrame(frame, text="No game picked")
        box.pack(fill="x", pady=(0, 8))
        self._help_text(
            box,
            text="Rename changes the ROM's file name, the game's entry, and its media, and carries its favorites and play statistics. Clone makes a copy under another ROM name. A rename or clone can be undone with the command that Output names.",
        ).pack(fill="x", padx=6, pady=(4, 0))
        # The picked game, and the names the boxes were filled with.
        self._rename_game_var = self.tk.StringVar()
        self._rename_to_var = self.tk.StringVar()
        self._rename_title_var = self.tk.StringVar()
        self._gwm_names_for = ("", "")
        form = self.ttk.Frame(box)
        form.pack(fill="x", padx=6, pady=(4, 2))
        form.columnconfigure(1, weight=1)
        self._rename_boxes = []
        for at, (label, var) in enumerate((("ROM name", self._rename_to_var), ("Title", self._rename_title_var))):
            self.ttk.Label(form, text=label).grid(row=at, column=0, sticky="w", padx=(0, 8), pady=2)
            entry = self.ttk.Entry(form, textvariable=var)
            entry.grid(row=at, column=1, sticky="ew", pady=2)
            entry.bind("<Return>", lambda _e: self._run_rename_or_clone("rename"))
            self._rename_boxes.append(entry)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(2, 8))
        self.ttk.Button(row, text="Rename", command=lambda: self._run_rename_or_clone("rename")).pack(side="left")
        self.ttk.Button(row, text="Clone", command=lambda: self._run_rename_or_clone("clone")).pack(
            side="left", padx=(6, 0))
        self.ttk.Button(row, text="Remove from wheel…", command=self._gwm_remove).pack(side="left", padx=(20, 0))

        box = self._pc_box = self.ttk.LabelFrame(frame, text="PC games")       # packed for a PC system
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(6, 2))
        self.ttk.Label(row, text="Starts").pack(side="left", anchor="n")
        self._pc_starts = self._responsive_label(row, text="")
        self._pc_starts.pack(side="left", fill="x", expand=True, padx=(8, 0))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(2, 8))
        self.ttk.Button(row, text="Change how it starts…", command=self._pc_change_start).pack(side="left")
        self.ttk.Separator(box).pack(fill="x", padx=6)
        self._pc_new = self._responsive_label(box, text="")
        self._pc_new.pack(fill="x", padx=6, pady=(6, 2))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(2, 8))
        self.ttk.Button(row, text="Scan for new and missing games", command=self._run_pc_scan).pack(side="left")
        self._pc_remove_missing_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Also take off the games whose program is gone",
                             variable=self._pc_remove_missing_var).pack(side="left", padx=(10, 0))

        self._when_shown("Games", self._games_shown)
        return frame

    # ── Main Menu table helpers ───────────────────────────────────────────────

    def _mm_xml_path(self):
        """Return the Path to Main Menu.xml, or None if hyperspin_dir unset."""
        cfg = load_config()
        hdir = (cfg.hyperspin_dir or "").strip()
        if not hdir:
            return None
        from pathlib import Path as _Path
        return _Path(hdir) / "Databases" / "Main Menu" / "Main Menu.xml"

    @staticmethod
    def _read_main_menu(cfg) -> "tuple[list, str, bool]":
        """The main menu's rows, why there are none, and whether its file is damaged.
        Safe off the Tk thread."""
        from . import mainmenu as _mm_mod

        if cfg.load_error:
            return [], f"SpinDoctor's settings can't be read: {cfg.load_error}", False
        if not (cfg.hyperspin_dir or "").strip():
            return [], "Set the HyperSpin folder in Setup first.", False
        path = cfg.databases_dir / "Main Menu" / "Main Menu.xml"
        if not path.exists():
            return [], f"There is no {path}. Check the HyperSpin folder in Setup.", False
        try:
            menu = _mm_mod.load_main_menu(cfg)
        except Exception as exc:  # noqa: BLE001 — every parse error is shown
            return [], f"Main Menu.xml can't be read: {exc}\n{path}", True
        return [{"system": e.system, "enabled": e.enabled or "Yes"} for e in menu.entries], "", False

    def _mm_refresh(self, *, discard: bool = False) -> None:
        """Read the main menu again in place of what the table shows.

        Changes that aren't saved only go after the user agrees, unless
        *discard* says the file was just replaced.
        """
        if not discard:
            count = self._mm_unsaved()
            if count and not self.messagebox.askyesno(
                "Undo changes?",
                f"The list has {count} change{'s' if count != 1 else ''} that {'are' if count != 1 else 'is'} "
                "not saved yet.\n\nLose them, and show what is saved?",
            ):
                return
            self._ws_pending = {}
        self._mm_dirty = False
        self._mm_read(replace=True)

    def _mm_undo(self) -> None:
        if not self._mm_unsaved():
            self._flash_status("There are no changes to undo.")
        self._mm_refresh()

    def _mm_read(self, *, replace: bool = False) -> None:
        """Read the main menu off the Tk thread and show what differs, or with
        *replace* all of it. Goes through :mod:`spindoctor.mainmenu`, like the CLI."""
        self._mm_reads = read = getattr(self, "_mm_reads", 0) + 1

        def show(found) -> None:
            if self._mm_reads != read or getattr(self, "_mm_save_running", False):
                return      # a newer one is on its way, or a save, which reads it again
            rows, problem, damaged = found
            if damaged and problem != self._mm_problem:
                self._report_action_error("mainmenu read", "Main Menu.xml could not be read", (
                    f"{problem}\n\nIt may be open in another program, or damaged. To put a copy back, use More > "
                    "Restore the menu from a backup on Systems."))
            self._mm_problem = problem
            if not problem and not replace:
                self._show_main_menu_rows(rows)
            elif replace or not self._mm_dirty:
                self._mm_data, self._mm_loaded = rows, [dict(row) for row in rows]
            self._mm_repopulate_tree()

        self._run_background(lambda: self._read_main_menu(load_config()), show,
                             lambda exc: show(([], f"The main menu can't be read: {exc}", False)))

    @staticmethod
    def _mm_visible(row: dict) -> bool:
        return (row["enabled"] or "Yes").strip().lower() != "no"

    def _mm_entry(self, system: str) -> Optional[dict]:
        """The main menu's row for *system*, or None when it isn't on the menu."""
        return next((row for row in self._mm_data if row["system"].lower() == system.lower()), None)

    def _mm_off_menu(self) -> "list[str]":
        """The systems with folders on the disk that the main menu doesn't have."""
        on_menu = {row["system"].lower() for row in self._mm_data} | {"main menu"}
        return [name for name in getattr(self, "_system_scan", ((), ()))[0] if name.lower() not in on_menu]

    def _mm_unsaved(self) -> int:
        """How many changes aren't saved: the order counts as one, and so does each
        system shown or hidden, and each new start."""
        count = len(self._ws_pending)
        if self._mm_dirty:
            was = {row["system"]: self._mm_visible(row) for row in self._mm_loaded}
            count += [row["system"] for row in self._mm_data] != [row["system"] for row in self._mm_loaded]
            count += sum(was.get(row["system"], True) != self._mm_visible(row) for row in self._mm_data)
        return count

    def _mm_changed(self) -> None:
        """Show the table after an edit, and whether it still differs from the file."""
        self._mm_dirty = (
            [(row["system"], self._mm_visible(row)) for row in self._mm_data]
            != [(row["system"], self._mm_visible(row)) for row in self._mm_loaded])
        self._mm_repopulate_tree()

    def _mm_repopulate_tree(self) -> None:
        from . import wheel_start as _ws

        if getattr(self, "_mm_table", None) is None:
            return
        first = not self._mm_shown
        picked = self._mm_picked()
        labels = dict(self._WHEEL_START_CHOICES)
        starts = {row.name.lower(): row for row in self._ws_rows}
        was = {row["system"]: self._mm_visible(row) for row in self._mm_loaded}
        rows, tags, self._mm_shown = [], {}, {}
        for i, entry in enumerate(self._mm_data, start=1):
            name, visible = entry["system"], self._mm_visible(entry)
            start, pending = starts.get(name.lower()), self._ws_pending.get(name.lower())
            if pending:
                text = f"{labels[pending]}, not saved"
            elif start is None:
                text = "–" if starts else ""
            elif start.path is None:
                text = "No settings file"
            elif start.mode is None:
                text = f"Can't read it: {start.error}"
            else:
                text = labels.get(start.mode) or _ws.DESCRIPTIONS[start.mode]
            rows.append((str(i), (i, name, "Yes" if visible else "Hidden", text)))
            if pending or was.get(name, visible) != visible:
                tags[str(i)] = "warn"
            elif not visible:
                tags[str(i)] = "dim"
            self._mm_shown[str(i)] = name
        for i, name in enumerate(self._mm_off_menu()):
            rows.append((f"off{i}", ("–", f"{name}, not on the menu", "", "")))
            tags[f"off{i}"] = "dim"
            self._mm_shown[f"off{i}"] = name
        self._mm_table.fill(rows, tags=tags)
        self._mm_table.set_empty(self._mm_problem or "No systems found. Press New system… to add the first one.")
        self._mm_pick_rows(picked or ([self._ovr_system_var.get()] if first else []), see=first)
        count = self._mm_unsaved()
        if count:
            self._mm_note.configure(text=f"{count} unsaved change{'s' if count != 1 else ''}", style="Warn.TLabel")
        else:
            self._mm_note.configure(text=self._mm_problem if rows else "", style="Warn.TLabel")

    def _mm_selected(self) -> "list[int]":
        """The 0-based positions of the picked systems that are on the menu."""
        return sorted(int(iid) - 1 for iid in self._mm_tree.selection() if iid.isdigit())

    def _move_wheel_row(self, prefix: str, step=None) -> None:
        """Move the picked rows one up (*step* -1) or down (1), or to the number
        typed beside Go. Several picked rows move together."""
        picked = getattr(self, f"_{prefix}_selected")()
        if not picked:
            self._set_status("Select a row in the table first." if prefix == "mm" else "Select a game in the table first.")
            return
        data = getattr(self, f"_{prefix}_data")
        if step is None:
            raw = getattr(self, f"_{prefix}_goto_var").get().strip()
            try:
                target = int(raw) - 1
            except ValueError:
                self._set_status("Enter a valid position number.")
                return
            if not 0 <= target < len(data):
                self._set_status(f"Position must be between 1 and {len(data)}.")
                return
            going, taken = [data[i] for i in picked], set(picked)
            rest = [row for i, row in enumerate(data) if i not in taken]
            target = min(target, len(rest))
            data[:] = rest[:target] + going + rest[target:]
            now = list(range(target, target + len(going)))
        else:
            if picked[0] + step < 0:
                self._set_status("Already at the top.")
                return
            if picked[-1] + step >= len(data):
                self._set_status("Already at the bottom.")
                return
            for i in picked if step < 0 else reversed(picked):
                data.insert(i + step, data.pop(i))
            now = [i + step for i in picked]
        if now == picked:
            return
        tree = getattr(self, f"_{prefix}_tree")
        if prefix == "mm":
            self._mm_changed()
        else:
            self._gwm_rows_moved(min(picked[0], now[0]), max(picked[-1], now[-1]))
        rows = [str(i + 1) for i in now if tree.exists(str(i + 1))]
        tree.selection_set(rows)
        if rows:
            tree.focus(rows[0])     # the arrow keys go on from here
            tree.see(rows[-1 if (step or 0) > 0 else 0])

    def _mm_move_up(self) -> None:
        self._move_wheel_row("mm", -1)

    def _mm_move_down(self) -> None:
        self._move_wheel_row("mm", 1)

    def _mm_move_to_pos(self) -> None:
        self._move_wheel_row("mm")

    def _mm_toggle_visible(self) -> None:
        """Hide the picked systems, or show them when the first one is hidden."""
        picked = self._mm_selected()
        if not picked:
            self._flash_validation("Pick a system that is on the menu first.")
            return
        enabled = "No" if self._mm_visible(self._mm_data[picked[0]]) else "Yes"
        for i in picked:
            self._mm_data[i]["enabled"] = enabled
        self._mm_changed()
        self._systems_row_picked()

    def _mm_save(self) -> None:
        """Save the order, what is hidden, and where wheels start."""
        if self._mm_dirty:
            self._mm_save_order()
        elif self._ws_pending:
            if self._global_apply_var.get() and not self.messagebox.askyesno(
                    "Save changes?", self._mm_save_question(0)):
                return
            self._ws_save()
        else:
            self._flash_status("There are no changes to save.")

    def _mm_save_question(self, systems: int) -> str:
        """What a save changes. *systems* is how many go in Main Menu.xml, or 0 when it stays."""
        from . import wheel_start as _ws

        lines = []
        if systems:
            lines.append(f"• Main Menu.xml: the order and visibility of {systems} systems, as in the list")
        for mode, wheels in self._ws_steps():
            lines.append(f"• Start on {_ws.DESCRIPTIONS[mode]}: {_listed(wheels)}")
        return "Save these changes?\n\n" + "\n".join(lines) + "\n\n" + (
            "Each Settings\\<System>.ini is backed up first. Close HyperSpin first: where wheels start isn't "
            "changed while it runs.\n\n" if self._ws_pending else "")

    def _mm_save_order(self) -> None:
        """Save the table's order and visibility via
        :func:`spindoctor.mainmenu.save_main_menu`, then where wheels start.

        Single canonical writer (the one the CLI uses) handles backup,
        XML declaration, comments (kept until wheels move), and the legacy
        ``enabled``-attribute self-heal in
        :func:`spindoctor.database._update_game_element`. The GUI just
        composes the desired :class:`MainMenu` state and hands it off.
        """
        xml_path = self._mm_xml_path()
        if xml_path is None or not xml_path.exists():
            self._flash_validation("There is no Main Menu.xml to save to. Check the HyperSpin folder in Setup.")
            return
        if not self._mm_data:
            self._flash_validation("No systems loaded.")
            return
        # Snapshot the table data BEFORE leaving the main thread — Tk
        # vars can't be touched from a worker.
        data_snapshot = [dict(entry) for entry in self._mm_data]

        loaded, table = ([(row["system"], row["enabled"] or "Yes") for row in rows]
                         for rows in (self._mm_loaded, data_snapshot))

        from . import mainmenu as _mm_mod

        def as_in_table():
            """The menu as it is now with the table's changes, and what else changed."""
            menu = _mm_mod.load_main_menu(load_config())
            return menu, _mm_mod.apply_table(menu, loaded, table)

        try:
            menu, found = as_in_table()
            comments_go, rows, notes = _mm_mod.drops_comments(menu), menu.entries, self._mm_save_notes(found)
        except (OSError, ValueError):
            # the save itself says what is wrong
            comments_go, rows, notes = False, [_mm_mod.MainMenuEntry(*row) for row in table], ""
        if not self._global_apply_var.get():
            self._set_status(
                f"[DRY RUN] Would save the Main Menu order ({len(rows)} systems). "
                "Turn on Apply changes and press Save changes to write it."
            )
            self._record_action(
                f"mainmenu save-order → {xml_path.name}",
                f"[DRY RUN] mainmenu save-order: {xml_path}\n"
                f"  New order ({len(rows)} systems):\n"
                + "".join(
                    f"  {i:>4}  {row.system}{'' if row.visible else ' (hidden)'}\n"
                    for i, row in enumerate(rows, start=1)
                )
                + notes
                + ("  Wheels move, so the comments in the file would be removed.\n" if comments_go else "")
                + "  Nothing written: Apply changes is off.\n",
                dry_run=True,
            )
            if self._ws_steps():
                self._ws_save()
            return
        # Two writers would each read, change and rewrite Main Menu.xml, and
        # the last one to finish would silently undo the other's changes.
        if self._refused_as_busy():
            return
        if not self.messagebox.askyesno(
            "Save changes?",
            self._mm_save_question(len(rows))
            + (f"{notes}\n" if notes else "")
            + ("Wheels move, so the comments in the file will be removed.\n\n" if comments_go else "")
            + "Continue?",
        ):
            return
        self._set_status(f"Saving {xml_path.name}")

        record = _RunRecord(
            started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            argv_str=f"mainmenu save-order → {xml_path.name}",
            dry_run=False,
        )
        record.append(f"$ mainmenu save-order\n  target: {xml_path}\n")
        self._run_history.append(record)
        self._refresh_logs_tab()

        def _worker():
            menu, found = as_in_table()
            saved_to = _mm_mod.save_main_menu(menu, load_config())
            return saved_to, self._mm_save_notes(found), [{"system": e.system, "enabled": e.enabled or "Yes"} for e in menu.entries]

        def failed(exc):
            if isinstance(exc, OSError):
                from ._errors import humanize_oserror
                message = humanize_oserror(exc, action="save Main Menu.xml")
            else:
                message = str(exc)
            self._mm_save_failed(record, message)

        self._mm_save_running = True
        try:
            self._run_background(
                _worker,
                lambda result: self._mm_save_succeeded(record, data_snapshot, *result),
                failed,
            )
        except Exception:
            self._mm_save_running = False
            raise

    @staticmethod
    def _mm_save_notes(found) -> str:
        """What a save of the Main Menu table keeps or replaces that changed
        somewhere else since the table was loaded (``mainmenu.TableSave``)."""
        return "".join(line for line, show in (
            (f"Kept at the end, not in the table when it was loaded: {', '.join(found.at_end)}\n", found.at_end),
            (f"Shown or hidden somewhere else since, and kept that way: {', '.join(found.kept)}\n", found.kept),
            ("The order was also changed somewhere else since; the order in the table replaces it.\n",
             found.other_order),
        ) if show)

    def _mm_save_succeeded(self, record: "_RunRecord", saved, xml_path, notes, rows) -> None:
        """*saved* is the table as it was when the save began, *notes* what the
        save kept or replaced, and *rows* the menu as written."""
        self._mm_save_running = False
        shown = [dict(row) for row in self._mm_data]
        if saved == shown:
            self._mm_dirty = False
            self._mm_data = [dict(row) for row in rows]
        else:
            # Rows changed while the save ran are still unsaved; the others are as written.
            was = {row["system"]: row["enabled"] for row in saved}
            written = {row["system"]: row["enabled"] for row in rows}
            for row in self._mm_data:
                if row["enabled"] == was.get(row["system"]):
                    row["enabled"] = written.get(row["system"], row["enabled"])
        self._mm_loaded = [dict(row) for row in rows]
        self._mm_repopulate_tree()
        if notes:
            record.append(notes)
            self._append_output(notes)
        record.append(f"Main Menu order saved to {xml_path}\n")
        record.exit_code = 0
        self._append_output(f"Main Menu order saved to {xml_path}\n")
        self._flash_status(f"Saved {xml_path.name}.")
        self._refresh_logs_tab()
        # Also drops a reload that read the menu before this save.
        self._reload_changed_views()
        if self._ws_steps():
            self._ws_save()

    def _mm_save_failed(self, record: "_RunRecord", msg: str) -> None:
        self._mm_save_running = False
        record.append(f"ERROR: {msg}\n")
        record.exit_code = 1
        self._set_status("Save failed.")
        self._refresh_logs_tab()
        self._report_action_error("mainmenu save", "Save failed", msg)

    def _restore_sidecar(
        self,
        target: "Path",
        *,
        no_backups_hint: str = "",
        on_complete=None,
        note: str = "",
    ) -> None:
        """List .bak sidecars for *target* via CLI, let user pick, then restore.

        *note* comes first in the question and in the "no backups" message.

        Shells out to ``spindoctor backup sidecar list --json`` and
        ``spindoctor backup sidecar restore --apply`` so all file I/O
        stays in the CLI — no drift between GUI and CLI paths.
        """
        if getattr(self, "_sidecar_scan_running", False):
            return
        self._sidecar_scan_running = True
        variables = [
            getattr(self, name, None)
            for name in ("_current_system_var", "_meta_system_var", "_games_system_var")
        ]
        selection = tuple(var.get() if var is not None else None for var in variables)
        generation = getattr(self, "_sidecar_target_generation", 0)
        buttons = getattr(self, "_sidecar_restore_buttons", ())
        for button in buttons:
            button.configure(state="disabled")

        def finish():
            self._sidecar_scan_running = False
            for button in buttons:
                button.configure(state="normal")
            return generation == getattr(self, "_sidecar_target_generation", 0) and selection == tuple(
                var.get() if var is not None else None for var in variables
            )

        def failed(exc):
            if not finish():
                return
            if isinstance(exc, json.JSONDecodeError):
                message = (
                    f"`spindoctor backup sidecar list --json` produced "
                    f"unparseable output:\n\n{exc}\n\n{exc.doc!r}"
                )
            else:
                message = (
                    f"Failed to enumerate backups via "
                    f"`spindoctor backup sidecar list`:\n\n{exc}"
                )
            self._report_action_error("sidecar list", "Could not list backups", message)

        def done(backups):
            if not finish():
                return
            if not backups:
                msg = no_backups_hint or (
                    f"No .YYYYMMDD_HHMMSS.bak sidecars exist next to "
                    f"{target.name}. SpinDoctor writes one before every "
                    f"in-place write when config.backup_before_modify is on "
                    f"(the default)."
                )
                self._flash_status(f"{note} {msg}".strip())
                return
            chosen = self._ask_pick_sidecar(target.name, backups)
            if chosen is None:
                return
            applying = bool(self._global_apply_var.get())
            lead = f"{note}\n\n" if note else ""
            if applying:
                confirmed = self.messagebox.askyesno(
                    "Confirm restore",
                    f"{lead}Replace {target.name} with the contents of "
                    f"{Path(chosen).name}?\n\nThe current file will itself be "
                    f"backed up as a new .YYYYMMDD_HHMMSS.bak first, so this "
                    f"action is undoable via the same Restore button.",
                )
            else:
                confirmed = self.messagebox.askyesno(
                    "Preview restore",
                    f"{lead}Apply changes is off, so this only previews restoring "
                    f"{target.name} from {Path(chosen).name}. Nothing is "
                    f"replaced.\n\nPreview it?",
                )
            if not confirmed:
                return
            args = ["backup", "sidecar", "restore", str(target), "--from", str(chosen)]
            if applying:
                args.append("--apply")

            def _done(rc: int) -> None:
                # A preview changes nothing, so the page's "restored"
                # follow-up (refresh + success message) mustn't run.
                if not applying:
                    if rc == 0:
                        self._flash_status(
                            "Preview only. Turn on Apply changes to restore "
                            f"{target.name}."
                        )
                    return
                if on_complete is not None:
                    on_complete(rc)

            self._run_cli("spindoctor", args, on_complete=_done)

        self._run_background(
            lambda: self._cli_json(["backup", "sidecar", "list", str(target), "--json"]),
            done, failed,
        )

    def _mm_restore_from_backup(self) -> None:
        """Pick a sidecar ``.YYYYMMDD_HHMMSS.bak`` of Main Menu.xml and restore it."""
        xml_path = self._mm_xml_path()
        if xml_path is None:
            self._flash_validation(
                "Set the HyperSpin folder on the Setup page first."
            )
            return
        self._restore_sidecar(
            xml_path,
            no_backups_hint=(
                f"No .YYYYMMDD_HHMMSS.bak sidecars exist next to "
                f"{xml_path.name}.\n\nSpinDoctor writes one each time it "
                f"saves the menu when config.backup_before_modify is on "
                f"(the default)."
            ),
            on_complete=self._mm_restore_done,
        )

    def _mm_restore_done(self, rc: int) -> None:
        if rc == 0:
            self._mm_refresh(discard=True)
            self._flash_status("Main Menu.xml restored from backup.")
        # Non-zero rc — _on_proc_done already showed the error in
        # status + output; no extra dialog needed.

    def _ask_pick_sidecar(self, file_name: str, backups: list[dict]) -> Optional[str]:
        """Modal listing the available sidecar backups; returns chosen path."""
        win = self.tk.Toplevel(self.root)
        win.title(f"Restore {file_name} from backup")
        win.transient(self.root)
        win.grab_set()
        self._fit_geometry(win, 720, 320)

        self.ttk.Label(
            win,
            text=(f"Pick a backup of {file_name} to restore. Newest "
                  f"first. The current file will be saved as a fresh "
                  f"sidecar first so you can re-restore it if needed."),
            wraplength=self._px(680), justify="left", padding=(10, 8),
        ).pack(fill="x")

        # Packed before the list: the list asks for more height than the
        # window has, and whatever is packed last is what gets cut off.
        btn_row = self.ttk.Frame(win, padding=(10, 8))
        btn_row.pack(side="bottom", fill="x")

        list_frame = self.ttk.Frame(win, padding=(10, 4))
        list_frame.pack(fill="both", expand=True)
        tree = self.ttk.Treeview(
            list_frame, columns=("when", "size"),
            show="tree headings", selectmode="browse",
        )
        tree.heading("#0", text="File")
        tree.heading("when", text="Modified")
        tree.heading("size", text="Size")
        tree.column("#0", width=self._px(380), stretch=True)
        tree.column("when", width=self._px(180), stretch=False, anchor="w")
        tree.column("size", width=self._px(90), stretch=False, anchor="e")
        vsb = self._vertical_scrollbar(list_frame, tree)
        tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        # ``backups`` shape: [{path, name, size, mtime}, ...]
        iid_to_path: dict[str, str] = {}
        for i, b in enumerate(backups):
            iid = str(i)
            when = datetime.fromtimestamp(b["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
            tree.insert(
                "", "end", iid=iid, text=b["name"],
                values=(when, f"{b['size']:,} B"),
            )
            iid_to_path[iid] = b["path"]
        if iid_to_path:
            first = next(iter(iid_to_path))
            tree.selection_set(first)
            tree.see(first)

        choice: dict = {"path": None}

        def _ok() -> None:
            sel = tree.selection()
            if sel:
                choice["path"] = iid_to_path.get(sel[0])
            win.destroy()

        def _cancel() -> None:
            win.destroy()

        self.ttk.Button(btn_row, text="Restore", command=_ok).pack(side="right")
        self.ttk.Button(btn_row, text="Cancel", command=_cancel).pack(
            side="right", padx=(0, 6),
        )
        tree.bind("<Double-Button-1>", lambda _e: _ok())
        win.bind("<Escape>", lambda _e: _cancel())
        win.bind("<Return>", lambda _e: _ok())

        self.root.wait_window(win)
        return choice["path"]

    def _run_mainmenu_sort(self, strategy: str) -> None:
        """Run `mainmenu sort`, which sorts the saved menu."""
        count = self._mm_unsaved()
        if count:
            self._flash_validation(f"Sorting works on the saved menu. Save or undo your {count} unsaved "
                                   f"change{'s' if count != 1 else ''} first.")
            return
        args = ["mainmenu", "sort", strategy]
        if self._global_apply_var.get():
            by = {"alpha": "from A to Z", "manufacturer": "by maker", "year": "by year"}[strategy]
            if not self.messagebox.askyesno(
                "Sort the main menu?",
                f"Put the systems on the main menu in order {by}? The order it has now is replaced right away."
                + (" A backup is made first." if load_config().backup_before_modify else ""),
            ):
                return
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _mm_put_on_or_take_off(self) -> None:
        """Take the picked systems off the menu, or put them on when none is on it."""
        picked = self._mm_picked()
        if not picked:
            self._flash_validation("Pick one or more systems in the list first.")
            return
        on_menu = [name for name in picked if self._mm_entry(name) is not None]
        self._run_mainmenu_action("remove" if on_menu else "add", on_menu or picked)

    def _run_mainmenu_action(self, sub: str, systems: "list[str]") -> None:
        """Run `mainmenu add` or `remove` for each of *systems*."""
        applied, names = self._global_apply_var.get(), _listed([f"'{name}'" for name in systems])
        what = f"Put {names} on the main menu?" if sub == "add" else f"Take {names} off the main menu?"
        if applied and not self.messagebox.askyesno(
            "Put on the menu?" if sub == "add" else "Take off the menu?",
            f"{what}\n\nThis writes Main Menu.xml right away."
            + ("" if sub == "add" else " The games and files stay.")
            + (" A backup is made first." if load_config().backup_before_modify else ""),
        ):
            return
        self._run_steps([(name, _with_names(["mainmenu", sub], [name], ["--apply"] if applied else []))
                         for name in systems], "The main menu is done.")

    def _run_inspect(self) -> None:
        system = self._inspect_system_var.get().strip()
        rom = self._inspect_rom_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        args = ["inspect", "--system", system]
        args += ["--game", rom] if rom else ["--all"]
        self._run_cli("spindoctor", args)

    def _browse_verify_dat(self) -> None:
        path = self.filedialog.askopenfilename(
            title="Pick a DAT file",
            initialdir=str(Path.home()),
            filetypes=[("DAT files", "*.dat *.xml"), ("All files", "*.*")],
        )
        if path:
            self._verify_dat_var.set(str(Path(path)))

    def _run_preview(self) -> None:
        """Ask where the preview pages go, then render every system's wheels there."""
        cfg = load_config()
        path = self.filedialog.askdirectory(
            title="Pick a folder for the preview pages",
            initialdir=self._resolve_initialdir(cfg.output_dir or ""),
        )
        if not path:
            return
        self._run_cli(
            "spindoctor",
            ["preview", "--all", "--output-dir", str(Path(path)), "--open"],
        )

    def _run_find_global(self) -> None:
        query = self._diagnose_query_var.get().strip()
        if not query:
            self._flash_validation("Type something to search for first.")
            return
        self._run_cli("spindoctor", ["find-global", query])

    def _run_verify(self) -> None:
        system = self._verify_system_var.get().strip()
        dat = self._verify_dat_var.get().strip().strip('"')     # "Copy as path" adds quotes
        if not system or not dat:
            self._flash_validation(
                "Verify needs both a system name and a DAT file path."
            )
            return
        self._run_cli(
            "spindoctor", ["verify", "--system", system, "--dat", dat],
        )

    # ── Metadata & Media tab ──────────────────────────────────────────────────

    def _build_metadata_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        self._build_meta_scope(frame)
        self._build_meta_fetch(frame)
        for build in (self._build_meta_fix, self._build_meta_import, self._build_meta_edit,
                      self._build_meta_themes, self._build_meta_backups):
            build(frame)
        self._meta_scope_changed()
        self._when_shown("Metadata & Media", self._refresh_meta_lists)
        return frame

    def _build_meta_scope(self, frame) -> None:
        """Which systems, and which game, the page works on."""
        self._meta_system_var = self.tk.StringVar()
        self._meta_game_var = self.tk.StringVar()
        self._meta_scope_var = self.tk.StringVar(value="this")
        self._meta_instead_var = self.tk.StringVar()
        try:
            self._meta_subset = list(load_config().gui_meta_subset or [])
        except Exception:  # noqa: BLE001 - a broken config is reported by the run
            self._meta_subset = []

        row = self.ttk.Frame(frame)
        row.pack(fill="x")
        self._sidebar_system_row(row, self._meta_system_var, instead=self._meta_instead_var).pack(side="left")
        for value, text, command in (("this", "This one", ""), ("chosen", "Chosen…", self._pick_meta_subset),
                                     ("all", "All systems", "")):
            button = self.ttk.Radiobutton(
                row, text=text, value=value, variable=self._meta_scope_var, command=command)
            button.pack(side="left", padx=(12, 0))
            if value == "chosen":
                self._meta_chosen_btn = button

        game_row = self.ttk.Frame(frame)
        game_row.pack(fill="x", pady=(6, 6))
        self.ttk.Label(game_row, text="Game (empty: all games)").pack(side="left")
        self._meta_game_combo = self.ttk.Combobox(
            game_row, textvariable=self._meta_game_var, state="normal", width=36)
        self._meta_game_combo.pack(side="left", padx=6)
        self.ttk.Button(game_row, text="Clear", command=lambda: self._meta_game_var.set("")).pack(side="left")
        self._last_game_button(game_row, "_meta_game_combo").pack(side="left", padx=(6, 0))

        self._meta_system_var.trace_add("write", lambda *_: self._populate_meta_game_list())
        self._meta_scope_var.trace_add("write", lambda *_: self._meta_scope_changed())
        self._meta_game_var.trace_add("write", lambda *_: self._meta_game_changed())

    def _build_meta_fetch(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Get what's missing", padding=(8, 4, 8, 6))
        box.pack(fill="x")
        what = self.ttk.Frame(box)
        what.pack(fill="x", pady=2)
        self._meta_new_roms_var = self.tk.BooleanVar(value=True)
        self._meta_info_var = self.tk.BooleanVar(value=True)
        self._meta_media_var = self.tk.BooleanVar(value=True)
        for text, var, tip in (
            ("New ROMs", self._meta_new_roms_var,
             "Adds ROMs that aren't in the database yet. They go first, so the same run finds info and media for them."),
            ("Game info", self._meta_info_var, "Fills in the maker, year, genre, rating, and number of players."),
            ("Media:", self._meta_media_var, "Downloads the kinds of artwork, videos, and sounds checked below."),
        ):
            button = self.ttk.Checkbutton(what, text=text, variable=var)
            button.pack(side="left", padx=(0, 14))
            _attach_tooltip(button, tip, self.tk)

        self._meta_type_vars: dict = {}
        self._meta_type_buttons = []
        rows = []
        for kinds in (_META_KINDS[:4], _META_KINDS[4:]):
            row = self.ttk.Frame(box)
            rows.append(row)
            for kind in kinds:
                var = self._meta_type_vars[kind] = self.tk.BooleanVar(value=kind in ("wheel", "background"))
                button = self.ttk.Checkbutton(row, text=kind, variable=var)
                button.pack(side="left", padx=(0, 10))
                self._meta_type_buttons.append(button)
        rows[0].pack(fill="x", padx=(18, 0))

        def show_more() -> None:
            shown = bool(rows[1].winfo_manager())
            if shown:
                rows[1].pack_forget()
            else:
                rows[1].pack(fill="x", padx=(18, 0), after=rows[0])
            more.configure(text="More" if shown else "Fewer")

        more = self.ttk.Button(rows[0], text="More", command=show_more)
        more._spindoctor_fills_a_box = True
        more.pack(side="left", padx=(4, 0))

        how = self.ttk.Frame(box)
        how.pack(fill="x", pady=(6, 2))
        self.ttk.Label(how, text="From").pack(side="left")
        self._meta_source_var = self._source_var()
        source = self.ttk.Combobox(how, textvariable=self._meta_source_var, state="readonly", width=35,
                                   values=[label for label, _value in _SOURCE_CHOICES])
        source.pack(side="left", padx=(6, 16))
        _attach_tooltip(
            source, "Automatic asks ScreenScraper first, and TheGamesDB for what it doesn't have. With one login "
            "in Setup, it asks that one only. LaunchBox needs its database: see Databases and backups.", self.tk)
        self.ttk.Label(how, text="Unsure match").pack(side="left")
        try:
            take_best = bool(load_config().gui_meta_auto_best)
        except Exception:  # noqa: BLE001
            take_best = True
        self._meta_unsure_var = self.tk.StringVar(value=_UNSURE_TAKE_BEST if take_best else _UNSURE_LEAVE_OUT)
        self._meta_unsure_var.trace_add("write", lambda *_a: self._persist_meta_pref(
            "gui_meta_auto_best", self._meta_unsure_var.get() == _UNSURE_TAKE_BEST))
        unsure = self.ttk.Combobox(how, textvariable=self._meta_unsure_var, state="readonly", width=16,
                                   values=[_UNSURE_LEAVE_OUT, _UNSURE_TAKE_BEST])
        unsure.pack(side="left", padx=6)
        _attach_tooltip(
            unsure, "What to do with a game when no online game clearly matches it. Take the best uses the closest "
            "one if it is at least 60% alike. Leave it out lists the game with its closest matches: pick the right "
            "one in Fix one game.", self.tk)

        go = self.ttk.Frame(box)
        go.pack(fill="x", pady=(8, 2))
        self._meta_go_btn = self.ttk.Button(
            go, text="Get what's missing", style="Main.TButton", command=self._run_get_missing)
        self._meta_go_btn.pack(side="left")
        self.ttk.Button(go, text="Show what's missing", command=self._show_missing).pack(side="left", padx=(6, 10))
        self._meta_line = self._responsive_label(go, text="")
        self._meta_line.configure(style="Dim.TLabel")
        self._meta_line.pack(side="left", fill="x", expand=True)

        more_fold = Fold(self, box, "More options",
                         hint="replace info or media, ask the sources again, remove games with no ROM")
        more_fold.frame.pack(fill="x")
        self._build_meta_options(more_fold.body)

        for var in (self._meta_info_var, self._meta_media_var, self._meta_new_roms_var, *self._meta_type_vars.values()):
            var.trace_add("write", lambda *_a: self._show_meta_line())

    def _build_meta_options(self, body) -> None:
        self._meta_all_games_var = self.tk.BooleanVar(value=False)
        self._meta_overwrite_var = self.tk.BooleanVar(value=False)
        self._meta_no_cache_var = self.tk.BooleanVar(value=False)
        self._meta_remove_orphans_var = self.tk.BooleanVar(value=False)
        self._meta_strip_variant_var = self.tk.BooleanVar(
            value=bool(load_config().strip_variant_tags_in_display_name))
        self._meta_threshold_var = self.tk.StringVar(value="")
        self._responsive_label(
            body, text="These count for one run with Apply changes on, and then go back to how they were.",
        ).pack(fill="x", pady=(0, 2))
        for text, var in (
            ("Replace info that is filled in", self._meta_all_games_var),
            ("Replace media that is there", self._meta_overwrite_var),
            ("Ask the sources again, instead of using their saved answers", self._meta_no_cache_var),
            ("Remove games with no ROM from the database", self._meta_remove_orphans_var),
            ("Leave region and version tags out of the names of new games", self._meta_strip_variant_var),
        ):
            self.ttk.Checkbutton(body, text=text, variable=var).pack(anchor="w", pady=1)
            var.trace_add("write", lambda *_a: self._show_meta_line())
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(4, 0))
        self.ttk.Label(row, text="A match is sure from").pack(side="left")
        entry = self.ttk.Entry(row, textvariable=self._meta_threshold_var, width=6)
        entry.pack(side="left", padx=6)
        entry.bind("<Return>", lambda _e: self._run_get_missing())
        self.ttk.Label(row, text="(0 to 1; empty: as in the settings file)", style="Dim.TLabel").pack(side="left")

    # ── which systems and which game ──────────────────────────────────────────

    def _meta_scope_changed(self) -> None:
        """One game is of one system, so choosing several clears it."""
        scope = self._meta_scope_var.get()
        if scope != "this" and self._meta_game_var.get():
            self._meta_game_var.set("")
        count = len(self._meta_subset)
        self._meta_instead_var.set({"all": "All systems", "chosen": f"{count} chosen"}.get(scope, ""))
        self._meta_chosen_btn.configure(text=f"Chosen ({count})…" if count else "Chosen…")
        self._show_meta_line()

    def _meta_game_changed(self) -> None:
        if self._meta_game_var.get().strip() and self._meta_scope_var.get() != "this":
            self._meta_scope_var.set("this")
        self._show_saved_ids()
        self._show_meta_line()

    def _pick_meta_game(self, game: str) -> None:
        """As if *game* was picked in the Game box."""
        self._meta_game_var.set(game)
        self._meta_game_combo.event_generate("<<ComboboxSelected>>")
        self._meta_fix_fold.open()

    def _populate_meta_game_list(self) -> None:
        """Clear the previous system's game selection and refill suggestions."""
        self._fill_game_combo(
            self._meta_system_var.get().strip(),
            self._meta_game_combo, self._meta_game_var, select_first=False,
        )
        self._show_meta_line()
        self._refresh_meta_lists()

    def _meta_scopes(self) -> Optional[list[list[str]]]:
        """The ``--system X`` or ``--all`` of each command a run needs, or None
        and a message when nothing is picked."""
        scope = self._meta_scope_var.get()
        if scope == "all":
            return [["--all"]]
        if scope == "chosen":
            # One saved by an earlier version can name merged wheels, which have no games of their own.
            from ._wheels import systems_with_games

            systems = systems_with_games(load_config(), self._meta_subset)
            if not systems:
                self._flash_validation("None of the chosen systems has games of its own. Click Chosen… and pick some.")
                return None
            if systems != self._meta_subset:
                self._meta_subset = systems
                self._meta_scope_changed()      # the line counted them too
            return [["--system", name] for name in systems]
        system = self._meta_system_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar, or click All systems.")
            return None
        return [["--system", system]]

    def _meta_game_args(self) -> list[str]:
        """Return `["--game", name]` if a single game is selected, else []."""
        game = self._meta_game_var.get().strip()
        return ["--game", game] if game else []

    def _meta_covers(self, *, one_game: bool = True) -> str:
        """What a run covers, in words. Without *one_game*, for the sections that
        can't be limited to the picked game."""
        scope, game = self._meta_scope_var.get(), self._meta_game_var.get().strip()
        system = self._meta_system_var.get().strip() or "No system"
        if scope == "this" and game and one_game:
            return f"{game} on {system}"
        count = len(self._meta_subset)
        where = {"all": "All systems", "chosen": _number_of(count, "chosen system")}.get(scope, system)
        return f"{where}, all games"

    def _show_meta_line(self) -> None:
        """Say beside each button what the next run covers, and what it replaces."""
        if getattr(self, "_meta_edit_line", None) is None:
            return          # the page is being built
        replaces = [what for what, on in (
            ("info", self._meta_info_var.get() and self._meta_all_games_var.get()),
            ("media", self._meta_media_var.get() and self._meta_overwrite_var.get())) if on]
        said = [f"{self._meta_covers()}.",
                f"Replaces {' and '.join(replaces)} you have." if replaces else "Nothing you have is replaced."]
        if self._meta_no_cache_var.get():
            said.append("Asks the sources again.")
        if self._meta_remove_orphans_var.get():
            said.append("Removes games with no ROM.")
        self._meta_line.configure(
            text=" ".join(said), style="Warn.TLabel" if replaces or self._meta_remove_orphans_var.get() else "Dim.TLabel")
        for button in self._meta_type_buttons:
            button.state(["!disabled" if self._meta_media_var.get() else "disabled"])
        game = self._meta_game_var.get().strip()
        every = self._meta_covers(one_game=False)
        self._meta_import_line.configure(
            text=f"A folder: {every}. One file: {self._meta_covers() if game else 'pick its game at the top'}.")
        self._meta_edit_line.configure(text=f"{self._meta_covers()}.")
        self._meta_themes_line.configure(text=f"{every}. Themes you have stay.")
        system = self._meta_system_var.get().strip() or "the system in the sidebar"
        self._meta_backups_line.configure(text=f"Put an earlier copy back, for {system}:")
        self._meta_fix_line.configure(
            text=f"{self._meta_covers()}." if game else "Pick a game at the top of the page first.")

    def _pick_meta_subset(self) -> None:
        """Choose the systems of a run. Cancel goes back to what was picked before."""
        try:
            systems = self._systems_to_scrape(load_config())
        except Exception as exc:  # noqa: BLE001 - surface in dialog
            self._report_action_error("systems list", "Could not list systems", str(exc))
            systems = []
        else:
            if not systems:
                self._flash_validation("No systems found. Set your folders in Setup first.")
        if not systems:
            self._meta_scope_var.set("this")
            return

        win = self.tk.Toplevel(self.root)
        win.title("Choose systems")
        win.transient(self.root)
        self._fit_geometry(win, 520, 520)
        try:
            win.grab_set()
        except Exception:  # noqa: BLE001
            pass
        self.ttk.Label(
            win, padding=(12, 8, 12, 4), justify="left", wraplength=self._px(490),
            text="The run does these systems one after another, and stops at the first one that fails.",
        ).pack(anchor="w")
        table = Table(self, win, [("system", "System", 220, True)], height=14, selectmode="extended", checks=True)
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")
        table.frame.pack(fill="both", expand=True, padx=12, pady=4)
        table.fill([(name, (name,)) for name in systems], checked=self._meta_subset)

        def check_all(on: bool) -> None:
            for name in systems:
                table.set_checked(name, on)

        def done() -> None:
            picks = table.checked()
            if not picks:
                self._flash_validation("Check at least one system.")
                return
            self._meta_subset = picks
            self._persist_meta_pref("gui_meta_subset", list(picks))
            win.destroy()
            self._meta_scope_changed()

        def closed(event) -> None:
            if event.widget is win and not self._meta_subset:
                self._meta_scope_var.set("this")

        win.bind("<Destroy>", closed, add="+")
        self.ttk.Button(btns, text="All", command=lambda: check_all(True)).pack(side="left")
        self.ttk.Button(btns, text="None", command=lambda: check_all(False)).pack(side="left", padx=6)
        self.ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        self.ttk.Button(btns, text="Use these", style="Main.TButton", command=done).pack(side="right", padx=6)
        table.tree.focus_set()

    @staticmethod
    def _systems_to_scrape(cfg) -> list[str]:
        """The systems ``fetch-meta --all`` covers."""
        from ._wheels import systems_with_games

        return systems_with_games(cfg, get_systems(cfg))

    @staticmethod
    def _systems_text(systems: list[str]) -> str:
        return f"{len(systems)} system{'s' if len(systems) != 1 else ''}: {', '.join(systems[:10])}" + (
            f" (+{len(systems) - 10} more)" if len(systems) > 10 else "")

    # ── get what's missing ────────────────────────────────────────────────────

    def _match_args(self) -> Optional[list[str]]:
        """How `fetch-meta` and `fetch-media` decide on an unsure match.

        Returns None if the threshold field fails validation (already shown).
        """
        # A run can't ask in the window, so it takes the best match or leaves the game out.
        args = ["--auto-best" if self._meta_unsure_var.get() == _UNSURE_TAKE_BEST else "--skip-ambiguous"]
        thresh = self._meta_threshold_var.get().strip()
        if thresh:
            try:
                sure = float(thresh)
            except ValueError:
                sure = -1.0
            if not 0.0 <= sure <= 1.0:
                self._flash_validation(f"\"A match is sure from\" must be a number from 0 to 1, not {thresh}.")
                return None
            args += ["--threshold", str(sure)]
        return args

    def _lookup_args(self) -> Optional[list[str]]:
        """What both downloads share: how to match, and where to look."""
        args = self._match_args()
        if args is None:
            return None
        if self._meta_no_cache_var.get():
            args.append("--no-cache")
        source = _source_value(self._meta_source_var.get().strip())
        return args + (["--source", source] if source else [])

    def _build_fetch_meta_args(self, sys_args: list[str], lookup: list[str]) -> list[str]:
        args = ["fetch-meta", *sys_args, *self._meta_game_args(), *lookup]
        if self._meta_all_games_var.get():
            args.append("--all-games")
        if self._global_apply_var.get():
            args.append("--apply")
        return args

    def _build_fetch_media_args(self, sys_args: list[str], lookup: list[str], kinds: list[str]) -> list[str]:
        args = ["fetch-media", *sys_args, *self._meta_game_args(), *lookup, "--types", ",".join(kinds)]
        if self._meta_overwrite_var.get():
            args.append("--overwrite")
        if self._global_verbose_var.get():
            args.append("--verbose")
        if self._global_apply_var.get():
            args.append("--apply")
        return args

    def _build_update_db_args(self, sys_args: list[str]) -> list[str]:
        """Keep database synchronization within the selected game scope."""
        args = ["update-db", *sys_args, *self._meta_game_args()]
        if not self._meta_new_roms_var.get():
            args.append("--no-add-missing")
        if self._meta_remove_orphans_var.get():
            args.append("--remove-orphans")
        if self._meta_strip_variant_var.get():
            args.append("--strip-variant-tags")
        elif load_config().strip_variant_tags_in_display_name:
            args.append("--keep-variant-tags")      # the box says so, the setting doesn't
        if self._global_apply_var.get():
            args.append("--apply")
        return args

    @staticmethod
    def _is_new_game(sys_args: list[str], game_args: list[str]) -> bool:
        """Whether the picked game isn't in its system's database yet."""
        if not game_args or sys_args == ["--all"]:
            return False
        try:
            games = load_database(sys_args[1], load_config().databases_dir).games()
        except (OSError, ValueError):       # the run says what is wrong with it
            return False
        return game_args[1] not in games

    def _meta_kinds(self) -> list[str]:
        return [kind for kind, var in self._meta_type_vars.items() if var.get()]

    def _meta_steps(self, scopes: list[list[str]]) -> Optional[list[tuple[str, list[str]]]]:
        """The commands of the next run, each with a name, or None and a message.

        The database comes first: both downloads look up what it lists.
        """
        info, media = self._meta_info_var.get(), self._meta_media_var.get()
        database = self._meta_new_roms_var.get() or self._meta_remove_orphans_var.get()
        kinds = self._meta_kinds()
        if not (database or info or media):
            self._flash_validation("Check at least one of New ROMs, Game info, and Media.")
            return None
        if media and not kinds:
            self._flash_validation("Check at least one kind of media, or uncheck Media.")
            return None
        lookup = self._lookup_args()
        if lookup is None:
            return None
        steps = []
        for scope in scopes:
            where = f"{scope[1]}: " if len(scopes) > 1 else ""
            if database:
                steps.append((where + "database", self._build_update_db_args(scope)))
            if info:
                steps.append((where + "game info", self._build_fetch_meta_args(scope, lookup)))
            if media:
                steps.append((where + "media", self._build_fetch_media_args(scope, lookup, kinds)))
        return steps

    def _run_get_missing(self) -> None:
        """Add new ROMs, then get info and media, in one run."""
        if getattr(self, "_meta_counting", False):
            return
        scopes = self._meta_scopes()
        steps = self._meta_steps(scopes) if scopes is not None else None
        if steps is None or self._refused_as_busy():
            return
        note = ""
        applying = self._global_apply_var.get()
        if not applying and self._meta_new_roms_var.get():
            note = ("This preview leaves out games that are new: they are looked up once they are in the "
                    "database. To add them and download everything, turn on Apply changes.\n")
            if self._is_new_game(scopes[0], self._meta_game_args()):
                del steps[1:]       # the downloads would only say that it isn't there

        def start() -> None:
            if self._run_steps(steps, "Get what's missing: done.", note) and applying:
                self._reset_meta_options()

        what = [option for option, on in (
            ("info", self._meta_info_var.get() and self._meta_all_games_var.get()),
            ("media", self._meta_media_var.get() and self._meta_overwrite_var.get()),
            ("again", self._meta_no_cache_var.get() and (self._meta_info_var.get() or self._meta_media_var.get())),
            ("no rom", self._meta_remove_orphans_var.get())) if on]
        several = len(scopes) > 1 or scopes[0] == ["--all"]
        if not applying or not (what or several):
            start()
        elif not what:
            if self._ask_meta_run(scopes, ["Nothing you have is replaced."]):
                start()
        else:
            self._count_meta_run(scopes, what, start)

    def _count_meta_run(self, scopes: list[list[str]], what: list[str], start) -> None:
        """Ask before a run that replaces or removes, and say how much it is."""
        game = (self._meta_game_args() or ["", ""])[1]
        kinds = self._meta_kinds()
        skip = [] if "media" in what else ["--no-media"]
        self._meta_counting = True
        self._meta_go_btn.configure(state="disabled")
        self._set_status("Counting what this run would replace or remove")

        def count() -> list:
            return [system for scope in scopes
                    for system in self._cli_json(["audit", *scope, *skip, "--json"], timeout=None)]

        def finish(says: list[str]) -> None:
            self._meta_counting = False
            self._meta_go_btn.configure(state="normal")
            self._set_status("Ready.")
            if self._ask_meta_run(scopes, says):
                start()

        def failed(_exc) -> None:
            finish(["It replaces or removes what the options say, but how much couldn't be counted."])

        self._run_background(count, lambda found: finish(self._meta_run_says(found, what, kinds, game)), failed)

    @staticmethod
    def _meta_run_says(found: list, what: list[str], kinds: list[str], game: str) -> list[str]:
        """What a run replaces and removes, from the ``audit --json`` of its systems."""
        total = 1 if game else sum(system["games"] for system in found)
        lacking = [entry for system in found for entry in system["missing"] if not game or entry["game"] == game]
        says = []
        if "info" in what:
            says.append(f"Replaces the info of up to {_number_of(total, 'game')}.")
        if "media" in what:
            there = {kind: total - sum(kind in entry["media"] for entry in lacking) for kind in kinds}
            said = [f"{count} {kind}" for kind, count in there.items() if count > 0]
            says.append(f"Replaces up to {_number_of(sum(there.values()), 'media file')}, and keeps no copy of them: "
                        f"{', '.join(said)}." if said else "Replaces no media: none of the checked kinds is there yet.")
        if "again" in what:
            says.append(f"Asks the sources again for up to {_number_of(total, 'game')}, which counts toward their daily limit.")
        if "no rom" in what:
            gone = [name for system in found for name in system["without_rom"] if not game or name == game]
            says.append(f"Removes {_number_of(len(gone), 'game')} with no ROM from the database"
                        + (f": {', '.join(gone[:10])}" + (f" (+{len(gone) - 10} more)" if len(gone) > 10 else "")
                           if gone else "") + ".")
        return says

    def _ask_meta_run(self, scopes: list[list[str]], says: list[str]) -> bool:
        if scopes == [["--all"]]:
            covers = self._systems_text(self._systems_to_scrape(load_config()))
        elif len(scopes) > 1:
            covers = self._systems_text([scope[1] for scope in scopes])
        else:
            covers = self._meta_covers()
        return self.messagebox.askyesno(
            "Get what's missing?",
            f"Apply changes is on. This run covers {covers}.\n\n" + "\n\n".join(says) + "\n\nContinue?")

    def _reset_meta_options(self) -> None:
        """The options that replace, remove, or ask again are for one run: kept
        on, they replaced edited values and used up the day's lookups unnoticed."""
        for var in (self._meta_all_games_var, self._meta_overwrite_var, self._meta_no_cache_var,
                    self._meta_remove_orphans_var):
            var.set(False)
        self._meta_strip_variant_var.set(bool(load_config().strip_variant_tags_in_display_name))

    def _run_steps(self, steps: list[tuple[str, list[str]]], done: str, note: str = "",
                   after: Optional[Callable[[int], None]] = None) -> bool:
        """Run *steps* (name, arguments) one after another, and stop at the first
        that fails. *after* gets how many worked, at the end or where it stopped.
        Returns whether the first one started."""
        after = after or (lambda _worked: None)
        if len(steps) == 1:
            def finished(rc: int) -> None:
                if rc == 0 and note:
                    self._append_output(f"\n{note}")
                after(int(rc == 0))

            return self._run_cli("spindoctor", steps[0][1], on_complete=finished)
        total = len(steps)
        if not self._chain_start(total):
            return False

        def run_next(number: int, rc: int) -> bool:
            if rc != 0:
                self._skip_rest_of_chain(rc)
                after(number - 2)
                return False
            if number > total:
                self._chain_end()
                self._append_output(f"\n{done}\n{note}")
                self._set_status(done)
                after(total)
                return True
            self._chain_advance(number)
            name, args = steps[number - 1]
            self._set_status(f"Step {number} of {total}: {name}")
            return self._run_cli("spindoctor", args, on_complete=lambda code: run_next(number + 1, code))

        return run_next(1, 0)

    def _show_missing(self) -> None:
        """List the games that lack info, or a checked kind of media."""
        scopes = self._meta_scopes()
        if scopes is None:
            return
        kinds, game = self._meta_kinds(), self._meta_game_var.get().strip()
        several = len(scopes) > 1 or scopes[0] == ["--all"]
        win = self.tk.Toplevel(self.root)
        win.title(f"What's missing: {self._meta_covers()}")
        win.transient(self.root)
        self._fit_geometry(win, 760, 520)
        line = self._responsive_label(win, text="")
        line.pack(fill="x", padx=12, pady=(10, 4))
        columns = [("game", "Game", 260, True), ("info", "Missing info", 170), ("media", "Missing media", 200)]
        table = Table(self, win, ([("system", "System", 140)] if several else []) + columns,
                      height=16, empty="Looking through the databases and media folders…")
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")
        table.frame.pack(fill="both", expand=True, padx=12, pady=4)
        rows: dict = {}

        def pick(_event=None) -> None:
            picked = table.tree.selection()
            if not picked:
                self._flash_validation("Click a game in the list first.")
                return
            system, name = rows[picked[0]]
            win.destroy()
            if system != self._meta_system_var.get().strip():
                self._current_system_var.set(system)
                self._push_current_system()
            self._pick_meta_game(name)

        table.tree.bind("<Double-Button-1>", pick)
        table.tree.bind("<Return>", pick)
        self.ttk.Button(btns, text="Fix this game", command=pick).pack(side="left")
        self.ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")

        def show(found: list) -> None:
            if not win.winfo_exists():
                return
            listed, new, no_rom = [], 0, 0
            for system in found:
                new += len(system["new_roms"])
                no_rom += len(system["without_rom"])
                for entry in system["missing"]:
                    media = [kind for kind in entry["media"] if kind in kinds]
                    if (entry["info"] or media) and game in ("", entry["game"]):
                        iid = str(len(rows))
                        rows[iid] = (system["system"], entry["game"])
                        listed.append((iid, ([system["system"]] if several else [])
                                       + [entry["game"], ", ".join(entry["info"]), ", ".join(media)]))
            table.set_empty("Nothing is missing.")
            table.fill(listed)
            line.configure(text=(
                f"{len(listed):,} of {_number_of(sum(system['games'] for system in found), 'game')} lack something. Of the media, "
                f"only the kinds checked on the page count ({', '.join(kinds) or 'none'}). "
                f"ROMs that aren't in the database: {new}. Games with no ROM: {no_rom}."))

        def failed(exc) -> None:
            if win.winfo_exists():
                table.set_empty(f"Could not look: {_cli_failure(exc)}")

        self._run_background(
            lambda: [system for scope in scopes for system in self._cli_json(["audit", *scope, "--json"], timeout=None)],
            show, failed)

    # ── fix one game ──────────────────────────────────────────────────────────

    def _build_meta_fix(self, frame) -> None:
        fold = self._meta_fix_fold = Fold(
            self, frame, "Fix one game", hint="its IDs, the right match, and Steam media", on_open=self._refresh_meta_saved)
        fold.frame.pack(fill="x")
        body = fold.body
        self._meta_fix_line = self._responsive_label(body, text="")
        self._meta_fix_line.pack(fill="x", pady=(0, 4))

        ids = self.ttk.LabelFrame(body, text="Its IDs", padding=(8, 2, 8, 6))
        ids.pack(fill="x", pady=(0, 6))
        self._help_text(
            ids, text="With an ID, downloads use exactly that game instead of searching by name. Paste the ID, or "
                      "the address of the game's page.").pack(fill="x")
        self._gameovr_ss_id_var = self.tk.StringVar()
        self._gameovr_tgdb_id_var = self.tk.StringVar()
        self._gameovr_steam_id_var = self.tk.StringVar()
        row = self.ttk.Frame(ids)
        row.pack(fill="x", pady=2)
        for text, var in (("ScreenScraper", self._gameovr_ss_id_var), ("TheGamesDB", self._gameovr_tgdb_id_var),
                          ("Steam", self._gameovr_steam_id_var)):
            self.ttk.Label(row, text=text).pack(side="left", padx=(0, 4))
            entry = self.ttk.Entry(row, textvariable=var, width=12)
            entry.pack(side="left", padx=(0, 10), fill="x", expand=True)
            entry.bind("<Return>", lambda _e: self._save_game_override())
        row = self.ttk.Frame(ids)
        row.pack(fill="x", pady=(4, 0))
        self.ttk.Button(row, text="Save IDs", command=self._save_game_override).pack(side="left")
        self.ttk.Button(row, text="Remove IDs", command=self._clear_game_override).pack(side="left", padx=6)

        match = self.ttk.LabelFrame(body, text="Pick the right match", padding=(8, 2, 8, 6))
        match.pack(fill="x", pady=(0, 6))
        self._help_text(
            match, text="When a run was unsure, or found the wrong game: list what the game could be, and pick one. "
                        "Your choice is saved, and every later run uses it.").pack(fill="x")
        row = self.ttk.Frame(match)
        row.pack(fill="x", pady=(2, 4))
        self._match_find_btn = self.ttk.Button(row, text="Find matches", command=self._find_online_matches)
        self._match_find_btn.pack(side="left")
        self._match_table = Table(
            self, match, [("name", "Online game", 240, True), ("year", "Year", 50), ("maker", "Made by", 120),
                          ("alike", "Alike", 50), ("source", "From", 150)],
            height=6, empty="Click Find matches to ask the sources in From.")
        self._match_table.frame.pack(fill="x")
        self._match_found: dict = {}
        self._match_table.tree.bind("<Return>", lambda _e: self._use_match())
        row = self.ttk.Frame(match)
        row.pack(fill="x", pady=(4, 0))
        self.ttk.Button(row, text="Use this match", command=self._use_match).pack(side="left")
        self.ttk.Button(row, text="Open its page", command=self._open_match).pack(side="left", padx=6)
        self.ttk.Button(row, text="None of these: leave the game out",
                        command=lambda: self._save_match("skip")).pack(side="left")

        self._build_steam_media(body)

        saved = self.ttk.LabelFrame(body, text="Saved IDs and choices", padding=(8, 4, 8, 6))
        saved.pack(fill="x", pady=(6, 0))
        self._meta_saved_table = Table(
            self, saved, [("game", "Game", 260, True), ("saved", "Saved", 300)], height=6, empty="Reading…")
        self._meta_saved_table.frame.pack(fill="x")
        self._meta_saved_table.tree.bind("<Return>", lambda _e: self._use_saved_game())
        self._meta_saved_table.tree.bind("<Delete>", lambda _e: self._remove_saved())
        row = self.ttk.Frame(saved)
        row.pack(fill="x", pady=(4, 0))
        self.ttk.Button(row, text="Go to this game", command=self._use_saved_game).pack(side="left")
        self.ttk.Button(row, text="Remove selected", command=self._remove_saved).pack(side="left", padx=6)
        self.ttk.Button(row, text="Remove every saved match", command=self._clear_saved_matches).pack(side="left")

    def _build_steam_media(self, parent) -> None:
        """One game's media from its Steam page: find it, scan it, and pick what to download."""
        fold = Fold(self, parent, "Steam media", hint="videos and pictures of a PC game, from its Steam page")
        fold.frame.pack(fill="x")
        body = fold.body
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(2, 4))
        self.ttk.Label(row, text="Steam page or ID").pack(side="left")
        self._steam_url_var = self.tk.StringVar()
        entry = self.ttk.Entry(row, textvariable=self._steam_url_var, width=20)
        entry.pack(side="left", padx=6, fill="x", expand=True)
        entry.bind("<Return>", lambda _e: self._scan_steam())
        self.ttk.Button(row, text="Find by name", command=self._find_steam_app).pack(side="left", padx=(0, 4))
        self.ttk.Button(row, text="Scan", command=self._scan_steam).pack(side="left")
        self._steam_store_btn = self.ttk.Button(
            row, text="Store page", state="disabled", command=lambda: self._open_url(self._steam_source_url))
        self._steam_store_btn.pack(side="left", padx=(4, 0))

        self._steam_cands: dict[str, list] = {}  # filled by _scan_steam
        # (system, game, App ID) the candidates are for; the fields above can
        # say something else by the time they are applied.
        self._steam_target: Optional[tuple[str, str, str]] = None
        self._steam_request: Optional[object] = None
        self._steam_pick_vars: dict = {}
        self._steam_pick_combos: dict = {}
        self._steam_preview_btns: dict = {}
        self._steam_source_url: str = ""  # Steam store page URL, set by _on_steam_scan_done
        grid = self.ttk.Frame(body)
        grid.pack(fill="x", pady=(0, 4))
        grid.columnconfigure(1, weight=1)
        for number, (kind, text) in enumerate((("video", "Video"), ("snap", "Screenshot"), ("background", "Background"),
                                               ("artwork", "Artwork"), ("wheel", "Wheel"))):
            self.ttk.Label(grid, text=text).grid(row=number, column=0, sticky="w", padx=(0, 6), pady=2)
            var = self._steam_pick_vars[kind] = self.tk.StringVar(value="— scan first —")
            combo = self._steam_pick_combos[kind] = self.ttk.Combobox(
                grid, textvariable=var, state="disabled", width=30)
            combo.grid(row=number, column=1, sticky="ew", pady=2)
            view = self._steam_preview_btns[kind] = self.ttk.Button(
                grid, text="View", state="disabled", command=lambda k=kind: self._preview_steam_candidate(k))
            view.grid(row=number, column=2, padx=(4, 0), pady=2)

        self._steam_overwrite_var = self.tk.BooleanVar(value=False)
        self._steam_quality_var = self.tk.StringVar(value="Best (1080p)")
        self._steam_quality_var.trace_add("write", self._on_steam_quality_changed)
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(2, 4))
        self.ttk.Button(row, text="Download these", command=self._apply_steam_selection).pack(side="left")
        self.ttk.Label(row, text="Video quality").pack(side="left", padx=(12, 4))
        self.ttk.Combobox(row, textvariable=self._steam_quality_var, values=list(self._STEAM_QUALITY_MAP),
                          state="readonly", width=12).pack(side="left")
        self.ttk.Checkbutton(row, text="Replace what is there (once)", variable=self._steam_overwrite_var).pack(
            side="left", padx=(12, 0))

    def _gameovr_selection(self) -> Optional[tuple[str, str]]:
        """Return (system, game) from the top of the page, or None and a message."""
        sys_ = self._meta_system_var.get().strip()
        game_ = self._meta_game_var.get().strip()
        if not sys_ or not game_:
            self._flash_validation("Pick a system in the sidebar, and a game at the top of this page.")
            return None
        return sys_, game_

    def _saved_ids(self, sys_: str, game_: str) -> dict:
        """The game's saved IDs, read from disk. The boxes show them from here
        on, so Save can tell an emptied box from one that never had an ID."""
        from .config import get_game_override, reset_override_cache

        reset_override_cache()
        self._gameovr_shown = dict(get_game_override(sys_, game_))
        return self._gameovr_shown

    def _fill_id_boxes(self, saved: dict) -> None:
        for key, var in (("screenscraper_id", self._gameovr_ss_id_var),
                         ("thegamesdb_id", self._gameovr_tgdb_id_var),
                         ("steam_app_id", self._gameovr_steam_id_var)):
            var.set("" if saved.get(key) is None else str(saved[key]))
        # Also pre-fill the Steam scan URL box so Scan works right away.
        if saved.get("steam_app_id"):
            self._steam_url_var.set(str(saved["steam_app_id"]))

    def _show_saved_ids(self) -> None:
        """The game selection changed: empty the ID boxes, the matches, and the
        Steam panel, so nothing of another game lingers, then show what this one has."""
        self._gameovr_shown = {}
        self._fill_id_boxes({})
        self._clear_matches()
        self._clear_steam_media_panel()
        game = self._meta_game_var.get().strip()
        if not game or game not in [str(name) for name in self._meta_game_combo["values"]]:
            return      # none picked, or a name still being typed
        try:
            self._fill_id_boxes(self._saved_ids(self._meta_system_var.get().strip(), game))
        except Exception:  # noqa: BLE001 - saving says what is wrong with the settings
            pass
        fold = getattr(self, "_meta_fix_fold", None)
        if fold is not None:
            fold.open()

    def _save_game_override(self) -> None:
        """Build a `config game-override set` argv from the form and run it."""
        selection = self._gameovr_selection()
        if selection is None:
            return
        sys_, game_ = selection
        args = ["config", "game-override", "set", sys_, game_]
        shown = getattr(self, "_gameovr_shown", {})
        for key, option, var in (
            ("screenscraper_id", "--screenscraper-id", self._gameovr_ss_id_var),
            ("thegamesdb_id", "--thegamesdb-id", self._gameovr_tgdb_id_var),
            ("steam_app_id", "--steam-app-id", self._gameovr_steam_id_var),
        ):
            value = var.get().strip()
            if value or shown.get(key):
                args += [option, value]     # an emptied box removes its ID
        if len(args) == 5:
            self._flash_validation(
                "Nothing to save. Fill in at least one ID first."
            )
            return
        self._run_override(args, "Saved", sys_, game_)

    def _clear_game_override(self) -> None:
        """Take every saved ID off the picked game."""
        selection = self._gameovr_selection()
        if selection is None:
            return
        sys_, game_ = selection
        self._run_override(["config", "game-override", "clear", sys_, game_], "Removed", sys_, game_)
        self._gameovr_ss_id_var.set("")
        self._gameovr_tgdb_id_var.set("")
        self._gameovr_steam_id_var.set("")

    def _run_override(self, args: list[str], done: str, sys_: str, game_: str) -> None:
        def finished(rc: int) -> None:
            if rc != 0:
                return
            self._flash_status(f"{done} the IDs of {game_} on {sys_}.")
            if (self._meta_system_var.get().strip(), self._meta_game_var.get().strip()) == (sys_, game_):
                try:
                    self._saved_ids(sys_, game_)
                except Exception:  # noqa: BLE001 - it was saved; only the next Save needs this
                    self._gameovr_shown = {}
            self._refresh_meta_saved()

        self._run_cli("spindoctor", args, on_complete=finished)

    # the right match, picked by hand

    def _clear_matches(self, text: str = "Click Find matches to ask the sources in From.") -> None:
        self._match_request = None
        self._match_found = {}
        table = getattr(self, "_match_table", None)
        if table is not None:
            table.set_empty(text)
            table.fill([])
            self._match_find_btn.configure(state="normal")

    def _find_online_matches(self) -> None:
        selection = self._gameovr_selection()
        if selection is None:
            return
        system, game = selection
        args = ["match", "candidates", "--system", system, "--game", game, "--json"]
        source = _source_value(self._meta_source_var.get().strip())
        if source:
            args += ["--source", source]
        self._clear_matches("Asking the sources…")
        request = self._match_request = object()
        self._match_find_btn.configure(state="disabled")

        def done(found: dict) -> None:
            if self._match_request is not request:
                return      # another game was picked since
            self._clear_matches("No online game looks like this one. Change its title, or save its ID above.")
            self._match_found = {entry["choice"]: entry for entry in found["games"]}
            self._match_table.fill([(choice, (
                entry["name"], entry["year"], entry["maker"], f"{entry['alike']:.0%}", entry["source"],
            )) for choice, entry in self._match_found.items()])
            if found["errors"]:
                self._flash_status(" ".join(found["errors"]))

        def failed(exc) -> None:
            if self._match_request is request:
                self._clear_matches(f"Could not ask: {_cli_failure(exc)}")

        self._run_background(lambda: self._cli_json(args, timeout=180), done, failed)

    def _picked_match(self) -> Optional[dict]:
        picked = self._match_table.tree.selection()
        if not picked:
            self._flash_validation("Click Find matches, and then the right game in the list.")
            return None
        return self._match_found[picked[0]]

    def _open_match(self) -> None:
        match = self._picked_match()
        if match is not None:
            if match["link"]:
                self._open_url(match["link"])
            else:
                self._flash_status(f"{match['source']} has no page for this game.")

    def _use_match(self) -> None:
        match = self._picked_match()
        if match is not None:
            self._save_match(match["choice"])

    def _save_match(self, choice: str) -> None:
        selection = self._gameovr_selection()
        if selection is None:
            return
        system, game = selection

        def finished(rc: int) -> None:
            if rc != 0:
                return
            if (self._meta_system_var.get().strip(), self._meta_game_var.get().strip()) == selection:
                try:
                    self._fill_id_boxes(self._saved_ids(system, game))
                except Exception:  # noqa: BLE001 - it was saved; only the boxes need this
                    pass
            self._flash_status(f"Saved for {game}. The next run uses it: click Get what's missing."
                               if choice != "skip" else f"Saved: downloads leave {game} out.")
            self._refresh_meta_saved()

        self._run_cli("spindoctor", ["match", "set", "--system", system, "--game", game, choice], on_complete=finished)

    # what is saved for the system

    def _refresh_meta_lists(self) -> None:
        """Bring the lists in the open folds up to date; a closed one reads when it opens."""
        if getattr(self, "_meta_backups_fold", None) is None:
            return          # the page is being built
        if self._meta_fix_fold.is_open:
            self._refresh_meta_saved()
        if self._meta_backups_fold.is_open:
            self._refresh_launchbox_age()

    def _refresh_meta_saved(self) -> None:
        system = self._meta_system_var.get().strip()
        table = self._meta_saved_table
        request = self._meta_saved_request = object()
        if not system:
            table.fill([])
            table.set_empty("Pick a system in the sidebar.")
            return

        def read() -> tuple:
            return (self._cli_json(["config", "game-override", "list", "--system", system, "--json"]),
                    self._cli_json(["match", "list", "--system", system, "--json"]))

        def show(found: tuple) -> None:
            if self._meta_saved_request is not request:
                return
            ids, choices = (part.get(system, {}) for part in found)
            rows = [(f"id:{game}", (game, ", ".join(
                f"{_ID_NAMES.get(key, key)} ID {value}" for key, value in saved.items()))) for game, saved in ids.items()]
            rows += [(f"match:{game}", (game, "Left out of downloads" if choice == "skip" else f"Match {choice}"))
                     for game, choice in choices.items()]
            table.set_empty(f"Nothing is saved for {system}.")
            table.fill(sorted(rows, key=lambda row: row[1][0].casefold()))

        def failed(exc) -> None:
            if self._meta_saved_request is request:
                table.fill([])
                table.set_empty(f"Could not read them: {_cli_failure(exc)}")

        self._run_background(read, show, failed)

    def _picked_saved(self) -> Optional[tuple[str, str]]:
        """What kind of saved entry is selected, and its game."""
        picked = self._meta_saved_table.tree.selection()
        if not picked:
            self._flash_validation("Click a line in Saved IDs and choices first.")
            return None
        kind, _, game = picked[0].partition(":")
        return kind, game

    def _use_saved_game(self) -> None:
        picked = self._picked_saved()
        if picked is not None:
            self._pick_meta_game(picked[1])

    def _remove_saved(self) -> None:
        picked = self._picked_saved()
        if picked is None:
            return
        kind, game = picked
        system = self._meta_system_var.get().strip()
        if kind == "match":
            self._run_cli("spindoctor", ["match", "clear", "--system", system, "--game", game, "--yes"],
                          on_complete=lambda rc: self._refresh_meta_saved() if rc == 0 else None)
            return
        self._run_override(["config", "game-override", "clear", system, game], "Removed", system, game)
        if game == self._meta_game_var.get().strip():
            self._fill_id_boxes({})

    def _clear_saved_matches(self) -> None:
        """Forget every saved match of the system. Its IDs stay."""
        system = self._meta_system_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", ["match", "list", "--system", system])
            self._flash_status("Apply changes is off, so this only lists them. Turn it on and click again to remove them.")
            return
        if self.messagebox.askyesno(
            "Remove every saved match?",
            f"This removes every match saved for the games of {system}, also where you left a game out. Their saved "
            "IDs stay. The next run looks for a match again.\n\nContinue?",
        ):
            self._run_cli("spindoctor", ["match", "clear", "--yes", "--system", system],
                          on_complete=lambda rc: self._refresh_meta_saved() if rc == 0 else None)

    def _clear_steam_media_panel(self) -> None:
        """Reset the Steam scan panel to its initial empty state.

        Called whenever the system or game selection changes so results from
        a previous scan don't persist for the newly-selected game.
        """
        if not hasattr(self, "_steam_url_var"):
            return  # called before the panel is built (system-change trace on init)
        self._steam_url_var.set("")
        self._steam_target = self._steam_request = None
        self._reset_steam_pickers("— scan first —")

    def _reset_steam_pickers(self, text: str) -> None:
        """Show *text* in each picker, with nothing of an earlier scan left to
        pick, view, or open."""
        self._steam_source_url = ""
        self._steam_cands = {}
        for mt in self._steam_pick_vars:
            self._steam_pick_vars[mt].set(text)
            self._steam_pick_combos[mt].configure(values=[], state="disabled")
            self._steam_preview_btns[mt].configure(state="disabled")
        self._steam_store_btn.configure(state="disabled")

    def _start_steam_request(self):
        """Start a Find or Scan, which replaces an unfinished one.

        Returns how its worker runs something on the main thread: not at all
        once a newer one started or the game selection changed, as the answer
        is then for a game that is no longer shown.
        """
        request = self._steam_request = object()
        return lambda callback: self._call_on_tk(
            lambda: callback() if self._steam_request is request else None
        )

    def _find_steam_app(self) -> None:
        """Search the Steam store by the selected game name and auto-populate
        the Steam URL / App ID field with the best matching result.

        Runs the search on a background thread; updates the URL entry on the
        main thread when done.
        """
        selection = self._gameovr_selection()
        if selection is None:
            return
        _sys, game_name = selection
        if not game_name:
            self._flash_validation("Select a game from the Game dropdown first.")
            return

        self._set_status(f"Searching Steam for '{game_name}'")
        if any(var.get() == "scanning" for var in self._steam_pick_vars.values()):
            self._reset_steam_pickers("— scan first —")     # the search replaces that scan
        _done = self._start_steam_request()

        def _worker() -> None:
            try:
                from .scraper import SteamClient

                games = SteamClient().search(game_name)
                if not games:
                    _done(lambda: (
                        self._set_status(f"Steam: no results for '{game_name}'"),
                        self._flash_status(
                            f"Steam returned no results for '{game_name}'. "
                            "Try a shorter or variant title."
                        ),
                    ))
                    return

                from .romutils import similarity
                best = max(games, key=lambda i: similarity(i["name"], game_name))
                app_id = best["appid"]
                store_url = f"https://store.steampowered.com/app/{app_id}/"
                label = best["name"]
                _done(lambda u=store_url, n=label, a=app_id: (
                    self._steam_url_var.set(u),
                    self._set_status(f"Steam: found '{n}' (App {a}) — scanning"),
                    self._scan_steam(selection),
                ))
            except Exception as exc:  # noqa: BLE001
                _done(lambda e=exc: (
                    self._set_status(f"Steam search error: {e}"),
                    self._report_action_error("steam search", "Steam search error", str(e)),
                ))

        threading.Thread(target=_worker, daemon=True).start()

    def _scan_steam(self, selection: Optional[tuple[str, str]] = None) -> None:
        """Fetch Steam media candidates for *selection* (default: the current
        System/Game) and the URL field, and populate the per-type picker
        dropdowns.

        Runs the Steam API call on a background thread so the GUI stays
        responsive; updates the comboboxes on the main thread when done.
        """
        selection = selection or self._gameovr_selection()
        if selection is None:
            return
        sys_, game_ = selection

        raw = self._steam_url_var.get().strip()
        if not raw:
            self._flash_validation(
                "Paste a Steam store URL or App ID into the Steam URL field first."
            )
            return

        from .scraper import extract_steam_app_id as _extract, SteamClient, MetadataError

        app_id = _extract(raw)
        if app_id is None:
            self._report_action_error(
                "steam scan",
                "Cannot parse App ID",
                f"Could not extract a Steam App ID from:\n{raw}\n\n"
                "Paste the full store URL (e.g. store.steampowered.com/app/1145360/Hades/) "
                "or just the numeric App ID.",
            )
            return

        self._set_status(f"Scanning Steam App {app_id}")
        self._reset_steam_pickers("scanning")
        self._steam_target = (sys_, game_, app_id)
        _done = self._start_steam_request()

        def _worker():
            client = SteamClient()
            try:
                meta = client.fetch_by_app_id(app_id)
            except MetadataError as exc:
                _done(lambda e=exc: (
                    self._reset_steam_pickers("— scan failed —"),
                    self._set_status(f"Steam scan failed: {e}"),
                    self._report_action_error("steam scan", "Steam scan failed", str(e)),
                ))
                return
            except Exception as exc:  # noqa: BLE001 — surface unexpected errors
                _done(lambda e=exc: (
                    self._reset_steam_pickers("— scan failed —"),
                    self._set_status(f"Steam scan error: {e}"),
                    self._report_action_error("steam scan", "Steam scan error", str(e)),
                ))
                return
            _done(lambda m=meta, n=list(client.notes):
                  self._on_steam_scan_done(app_id, m, n))

        threading.Thread(target=_worker, daemon=True).start()

    # Maps Quality dropdown label → resolution height (None = best available).
    _STEAM_QUALITY_MAP: dict[str, Optional[int]] = {
        "Best (1080p)": None, "720p": 720, "480p": 480, "360p": 360,
    }

    def _steam_video_label(self, c, i: int) -> str:
        """Build a video candidate dropdown label reflecting the current Quality selection."""
        from .scraper import _fmt_duration
        dur = f"  {_fmt_duration(c.duration_secs)}" if c.duration_secs else ""
        height = self._STEAM_QUALITY_MAP.get(self._steam_quality_var.get())
        if c.size_by_height:
            if height is None:
                sz_bytes = c.size_by_height.get(max(c.size_by_height))
            else:
                # Exact match or closest smaller variant (e.g. 720p requested but only 480p exists).
                candidates = sorted(k for k in c.size_by_height if k <= height)
                sz_bytes = c.size_by_height[candidates[-1]] if candidates else None
        else:
            sz_bytes = c.estimated_bytes
        sz = f"  ~{sz_bytes / 1_000_000:.0f} MB" if sz_bytes else ""
        if c.format == "m3u8":
            suffix = f"{dur}{sz}  (HLS — full length, needs ffmpeg)"
        else:
            suffix = f"{dur}{sz}  (MP4 — may be highlight clip)"
        return f"{i}. {c.version or c.source_type}{suffix}"

    def _on_steam_quality_changed(self, *_) -> None:
        """Refresh video candidate labels when the Quality dropdown changes."""
        cands = self._steam_cands.get("video", [])
        if not cands:
            return
        _SKIP = "— do not download —"
        var = self._steam_pick_vars.get("video")
        cb = self._steam_pick_combos.get("video")
        if not var or not cb:
            return
        # Preserve the selected index so the same clip stays chosen after label rebuild.
        old_label = var.get()
        try:
            old_idx = int(old_label.split(".")[0].strip()) if old_label not in (_SKIP, "") else 0
        except (ValueError, IndexError):
            old_idx = 0
        new_labels = [self._steam_video_label(c, i) for i, c in enumerate(cands, 1)]
        cb.configure(values=[_SKIP] + new_labels)
        if old_label == _SKIP:
            var.set(_SKIP)
        elif 1 <= old_idx <= len(new_labels):
            var.set(new_labels[old_idx - 1])

    def _on_steam_scan_done(self, app_id: str, meta, notes=()) -> None:
        """Called on the main thread when the Steam scan worker finishes.

        *notes* are the scan's lines about its wheel candidates
        (``SteamClient.notes``), shown on the status line.

        Wrapped in a broad try/except so any unexpected exception resets the
        dropdowns and shows a visible error instead of silently freezing on
        'scanning'.  Tkinter swallows exceptions thrown inside root.after()
        callbacks, making silent failures indistinguishable from a hung thread.
        """
        try:
            self._on_steam_scan_done_inner(app_id, meta, notes)
        except Exception as exc:  # noqa: BLE001
            import traceback
            detail = traceback.format_exc()
            self._reset_steam_pickers("— scan error —")
            self._set_status(f"Steam scan error (App {app_id}): {exc}")
            self._report_action_error(
                "steam scan",
                "Steam scan error",
                f"An unexpected error occurred while processing Steam results "
                f"for App {app_id}:\n\n{exc}\n\nSee the History tab for the full "
                f"traceback.",
            )
            import logging as _logging
            _logging.getLogger(__name__).error(
                "_on_steam_scan_done crashed for App %s:\n%s", app_id, detail,
            )

    def _on_steam_scan_done_inner(self, app_id: str, meta, notes=()) -> None:
        if meta is None:
            self._set_status(f"Steam App {app_id} not found.")
            self._flash_status(
                f"Steam App ID {app_id} returned no data — verify the ID at "
                f"store.steampowered.com/app/{app_id}/"
            )
            self._reset_steam_pickers("— not found —")
            return

        self._steam_cands = {}
        self._steam_source_url = meta.source_url or ""
        if self._steam_source_url:
            self._steam_store_btn.configure(state="normal")

        label_map = {
            "video":      self._steam_video_label,
            "snap":       lambda c, i: f"{i}. {c.version or c.source_type}",
            "background": lambda c, i: f"{i}. {c.version or c.source_type}",
            "artwork":    lambda c, i: f"{i}. {c.source_type} ({c.format})",
            "wheel":      lambda c, i: f"{i}. {c.source_type} ({c.format})",
        }
        _SKIP = "— do not download —"
        any_found = False
        for mt in ("video", "snap", "background", "artwork", "wheel"):
            cands = meta.media_candidates.get(mt, [])
            self._steam_cands[mt] = cands
            cb = self._steam_pick_combos[mt]
            var = self._steam_pick_vars[mt]
            if cands:
                real_labels = [label_map[mt](c, i) for i, c in enumerate(cands, 1)]
                # Prepend skip sentinel; default to first real candidate so
                # existing workflows are unchanged — user can set to skip.
                cb.configure(values=[_SKIP] + real_labels, state="readonly")
                var.set(real_labels[0])
                self._steam_preview_btns[mt].configure(state="normal")
                any_found = True
            else:
                cb.configure(values=[], state="disabled")
                var.set("— none —")
                self._steam_preview_btns[mt].configure(state="disabled")

        found_parts = []
        for mt in ("video", "snap", "background", "artwork", "wheel"):
            n = len(self._steam_cands.get(mt, []))
            if n:
                found_parts.append(f"{n} {mt}")
        summary = ", ".join(found_parts) if found_parts else "no media"
        self._set_status(
            f"Steam: {meta.name}  —  {summary}. "
            "Pick candidates then click 'Apply selected'."
            + "".join(f"  {note}" for note in notes)
        )
        if not any_found:
            self._flash_status(
                f"Steam returned no video, screenshot, or artwork for App {app_id}."
            )

    def _preview_steam_candidate(self, mt: str) -> None:
        """Open the selected candidate's direct URL in the system browser."""
        cands = self._steam_cands.get(mt, [])
        if not cands:
            return
        label = self._steam_pick_vars[mt].get()
        if label.startswith("—"):
            return
        try:
            idx = int(label.split(".")[0].strip()) - 1
            cand = cands[idx]
        except (ValueError, IndexError):
            return
        if cand.url:
            self._open_url(cand.url)

    def _apply_steam_selection(self) -> None:
        """Shell out to fetch-steam-media with the currently selected candidates,
        for the game they were scanned for."""
        nothing_picked = ("Scan first, then pick at least one video, screenshot, "
                          "background, artwork, or wheel.")
        if self._steam_target is None:
            if self._gameovr_selection() is not None:
                self._flash_validation(nothing_picked)
            return
        sys_, game_, app_id = self._steam_target

        args = [
            "fetch-steam-media",
            "--system", sys_,
            "--game", game_,
            "--steam-id", app_id,
        ]
        _SKIP = "— do not download —"
        types_to_fetch = []
        for mt in ("video", "snap", "background", "artwork", "wheel"):
            cands = self._steam_cands.get(mt, [])
            if not cands:
                continue
            label = self._steam_pick_vars[mt].get()
            if label == _SKIP:
                continue
            # Label format: "1. <description>" — extract 1-based index.
            try:
                idx = int(label.split(".")[0].strip())
            except (ValueError, IndexError):
                continue
            if 1 <= idx <= len(cands):
                types_to_fetch.append(mt)
                args += [f"--{mt}-index", str(idx)]

        if not types_to_fetch:
            self._flash_validation(nothing_picked)
            return

        args += ["--types", ",".join(types_to_fetch)]
        replacing, applying = self._steam_overwrite_var.get(), self._global_apply_var.get()
        if replacing:
            args.append("--overwrite")
        quality = self._steam_quality_var.get()
        if quality != "Best (1080p)":
            args += ["--hls-quality", quality.lower()]
        if applying:
            args.append("--apply")
        if replacing and applying and not self.messagebox.askyesno(
                "Replace media?",
                f"This replaces up to {len(types_to_fetch)} files of {game_} on {sys_} ({', '.join(types_to_fetch)}), "
                "and keeps no copy of them.\n\nContinue?"):
            return
        if self._run_cli("spindoctor", args) and applying:
            self._steam_overwrite_var.set(False)

    # ── add media from this PC ────────────────────────────────────────────────

    def _build_meta_import(self, frame) -> None:
        fold = Fold(self, frame, "Add media from this PC", hint="a folder of artwork or videos, or one file")
        fold.frame.pack(fill="x")
        body = fold.body
        self._meta_import_line = self._responsive_label(body, text="")
        self._meta_import_line.pack(fill="x", pady=(0, 4))
        self._help_text(
            body, text="In a folder, each file goes to the game it is named after, and its kind comes from the folder "
                       "it is in, such as Wheels or Videos. An import can be undone in History.").pack(fill="x")
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Folder or file").pack(side="left")
        self._import_path_var = self.tk.StringVar()
        entry = self.ttk.Entry(row, textvariable=self._import_path_var)
        entry.pack(side="left", fill="x", expand=True, padx=6)
        entry.bind("<Return>", lambda _e: self._run_import())
        self.ttk.Button(row, text="Folder…", command=lambda: self._browse_backup_dir(
            self._import_path_var, "Pick the folder with the media")).pack(side="left")
        self.ttk.Button(row, text="File…", command=self._browse_media_file).pack(side="left", padx=(4, 0))
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Kind").pack(side="left")
        self._import_kind_var = self.tk.StringVar(value=_ANY_KIND)
        self.ttk.Combobox(row, textvariable=self._import_kind_var, values=[_ANY_KIND, *_META_KINDS],
                          state="readonly", width=14).pack(side="left", padx=(6, 16))
        self.ttk.Label(row, text="How").pack(side="left")
        self._import_action_var = self.tk.StringVar(value="copy")
        self.ttk.Combobox(row, textvariable=self._import_action_var, values=["copy", "move", "link"],
                          state="readonly", width=8).pack(side="left", padx=(6, 16))
        self._import_replace_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Replace what is there (once)", variable=self._import_replace_var).pack(side="left")
        self._responsive_label(
            body, text="Move also removes the source files. Replace puts a file where a game has one already: "
                       "a folder import keeps a copy of the old one, a single file doesn't.",
        ).pack(fill="x", pady=(2, 0))
        self.ttk.Button(body, text="Add media", style="Main.TButton", command=self._run_import).pack(
            anchor="w", pady=(4, 2))

    def _browse_media_file(self) -> None:
        path = self.filedialog.askopenfilename(
            title="Pick a media file", initialdir=str(Path.home()), filetypes=[("All files", "*.*")])
        if path:
            self._import_path_var.set(str(Path(path)))

    def _run_import(self) -> None:
        path = self._import_path_var.get().strip()
        if not path:
            self._flash_validation("Pick a folder or a file first.")
        elif Path(path).is_dir():
            self._import_folder(path)
        elif Path(path).is_file():
            self._import_file(path)
        else:
            self._flash_validation(f"Not found: {path}")

    def _import_file(self, path: str) -> None:
        """Give the picked game one file (`media-add`)."""
        selection = self._gameovr_selection()
        if selection is None:
            return
        system, game = selection
        kind, action = self._import_kind_var.get(), self._import_action_var.get()
        if kind == _ANY_KIND:
            self._flash_validation("Pick what kind of file it is, such as wheel, in Kind.")
            return
        if action == "link":
            self._flash_validation("One file can be copied or moved. Linking works for a folder.")
            return
        args = ["media-add", "--system", system, "--game", game, "--type", kind, "--file", path]
        if action == "move":
            args.append("--move")
        replacing, applying = self._import_replace_var.get(), self._global_apply_var.get()
        if replacing:
            args.append("--overwrite")
        if applying:
            args.append("--apply")
        if replacing and applying and not self.messagebox.askyesno(
                "Replace 1 file?", f"This replaces the {kind} of {game} on {system}, if it has one, and keeps no "
                                   "copy of it.\n\nContinue?"):
            return
        if self._run_cli("spindoctor", args) and applying:
            self._import_replace_var.set(False)

    def _import_folder(self, path: str) -> None:
        """Match a folder's files to the games (`media-scan`), one system after another."""
        scopes = self._meta_scopes()
        if scopes is None or not self._confirm_covers_more("Adding a folder", scopes[0]):
            return
        kind = self._import_kind_var.get()
        base = ["--types", kind] if kind != _ANY_KIND else []
        replacing, applying = self._import_replace_var.get(), self._global_apply_var.get()
        options = ["--action", self._import_action_var.get(), *base] + (["--overwrite"] if replacing else []) + (
            ["--apply"] if applying else [])
        steps = [(scope[-1], ["media-scan", path, *scope, *options]) for scope in scopes]

        def start() -> None:
            if self._run_steps(steps, "The media is added.") and applying:
                self._import_replace_var.set(False)

        if not (replacing and applying):
            start()
            return
        if self._refused_as_busy():
            return
        self._set_status("Counting the files this would replace")

        def ask(how_many: str) -> None:
            self._set_status("Ready.")
            if self.messagebox.askyesno(
                    "Replace media?", f"This covers {self._meta_covers(one_game=False)}. It replaces {how_many}, and "
                                      "keeps a copy of each, so the import can be undone in History.\n\nContinue?"):
                start()

        self._run_background(
            lambda: sum(self._cli_json(["media-scan", path, *scope, *base, "--json"], timeout=None)["replaces"]
                        for scope in scopes),
            lambda count: ask(_number_of(count, "file")),
            lambda _exc: ask("files that are there (how many couldn't be counted)"))

    def _confirm_covers_more(self, action: str, sys_args: list[str]) -> bool:
        """Whether to go on with *action*, which can't be limited to one game.

        Asks when a game is picked and Apply changes is on.
        """
        game_args = self._meta_game_args()
        if not (game_args and self._global_apply_var.get()):
            return True
        return self.messagebox.askyesno(
            f"{action}?",
            f"{action} can't be limited to one game: it covers all of {sys_args[1]}, "
            f"not only {game_args[1]}.\n\nContinue?",
        )

    # ── edit info for many games ──────────────────────────────────────────────

    def _build_meta_edit(self, frame) -> None:
        fold = Fold(self, frame, "Edit info for many games", hint="change a field of every game that matches")
        fold.frame.pack(fill="x")
        body = fold.body
        self._meta_edit_line = self._responsive_label(body, text="")
        self._meta_edit_line.pack(fill="x", pady=(0, 4))
        self._help_text(
            body, text="Examples: games where Year is 1980-1989, set Genre to Action. Or games where Missing is "
                       "Rating, set Rating to 3. Name and Genre take * for any text. An edit can be undone in "
                       "History.").pack(fill="x")
        self._edit_filter_rows: list[tuple] = []
        filters = self.ttk.Frame(body)
        filters.pack(fill="x")

        def add_filter() -> None:
            row = self.ttk.Frame(filters)
            row.pack(fill="x", pady=2)
            self.ttk.Label(row, text="and where" if self._edit_filter_rows else "Games where", width=12).pack(side="left")
            field, value = self.tk.StringVar(), self.tk.StringVar()
            self.ttk.Combobox(row, textvariable=field, values=["", *_EDIT_FILTERS], state="readonly", width=10).pack(
                side="left")
            self.ttk.Label(row, text="is").pack(side="left", padx=6)
            box = self.ttk.Combobox(row, textvariable=value, width=28)
            box.pack(side="left")
            box.bind("<Return>", lambda _e: self._run_batch_edit())
            field.trace_add("write", lambda *_a: box.configure(
                values=list(_EDIT_FIELDS) if field.get() == "Missing" else []))
            self._edit_filter_rows.append((field, value))
            if len(self._edit_filter_rows) == len(_EDIT_FILTERS):
                another.configure(state="disabled")

        row = self.ttk.Frame(body)
        another = self.ttk.Button(row, text="Another condition", command=add_filter)
        another._spindoctor_fills_a_box = True
        another.pack(side="left")
        add_filter()
        row.pack(fill="x", pady=2)
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Set", width=12).pack(side="left")
        self._batch_edit_field_var = self.tk.StringVar(value=_EDIT_NOTHING)
        self.ttk.Combobox(row, textvariable=self._batch_edit_field_var, values=[_EDIT_NOTHING, *_EDIT_FIELDS],
                          state="readonly", width=20).pack(side="left")
        self.ttk.Label(row, text="to").pack(side="left", padx=6)
        self._batch_edit_value_var = self.tk.StringVar()
        entry = self.ttk.Entry(row, textvariable=self._batch_edit_value_var, width=26)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self._run_batch_edit())
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Save as CSV", width=12).pack(side="left")
        self._batch_edit_report_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._batch_edit_report_var).pack(
            side="left", fill="x", expand=True, padx=(0, 6))
        self.ttk.Button(row, text="Browse", command=self._browse_edit_report).pack(side="left")
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(4, 2))
        self.ttk.Button(row, text="Edit info", style="Main.TButton", command=self._run_batch_edit).pack(side="left")
        button = self.ttk.Button(row, text="Use a CSV file…", command=self._run_csv_edit)
        button.pack(side="left", padx=6)
        _attach_tooltip(
            button, "Gives each game its own values. The file needs a column named game, and one per field, such as "
            "genre or year. An empty cell changes nothing. Save as CSV, with nothing under Set, makes such a file.",
            self.tk)

    def _browse_edit_report(self) -> None:
        path = self.filedialog.asksaveasfilename(
            title="Save the list as CSV", defaultextension=".csv", filetypes=[("CSV files", "*.csv")])
        if path:
            self._batch_edit_report_var.set(str(Path(path)))

    def _edit_filters(self) -> Optional[list[str]]:
        """The conditions as ``--filter`` clauses, or None and a message."""
        clauses, used = [], set()
        for field_var, value_var in self._edit_filter_rows:
            field, value = field_var.get().strip(), value_var.get().strip()
            if not field and not value:
                continue
            if not field or not value:
                self._flash_validation("Fill in both boxes of each condition, or empty both.")
                return None
            if field in used:
                self._flash_validation(f"{field} is in two conditions. Each can be used once.")
                return None
            used.add(field)
            if field == "Missing":
                value = _EDIT_FIELDS.get(value, value.lower())
            clauses.append(f"{_EDIT_FILTERS[field]}={value}")
        return clauses

    def _run_batch_edit(self) -> None:
        scopes = self._meta_scopes()
        filters = self._edit_filters() if scopes is not None else None
        if filters is None:
            return
        field = _EDIT_FIELDS.get(self._batch_edit_field_var.get())
        value = self._batch_edit_value_var.get().strip()
        report = self._batch_edit_report_var.get().strip()
        if not field and value:
            self._flash_validation("Pick the field to set, or empty the box after \"to\".")
            return
        if not filters and not field and not report:
            self._flash_validation("Fill in a condition, or pick a field to set.")
            return
        game_args, applying = self._meta_game_args(), self._global_apply_var.get()
        several = len(scopes) > 1 or scopes[0] == ["--all"]
        if report and len(scopes) > 1:
            self._flash_validation("Save as CSV works for one system, or for All systems.")
            return
        if applying and field and (several or not value or not (filters or game_args)):
            what = f"sets {self._batch_edit_field_var.get()} to {value}" if value else (
                f"empties {self._batch_edit_field_var.get()}")
            which = f"every game that matches {', '.join(filters)}" if filters else "every game"
            if several:
                names = (self._systems_to_scrape(load_config()) if scopes[0] == ["--all"]
                         else [scope[1] for scope in scopes])
                which += f", on {self._systems_text(names)}"
            elif game_args:
                which = f"{game_args[1]} on {scopes[0][1]}"
            elif filters:
                which += f", on {scopes[0][1]}"
            else:
                try:
                    count = len(load_database(scopes[0][1], load_config().databases_dir).games())
                    which = f"all {count} games of {scopes[0][1]}"
                except (OSError, ValueError):   # the run says what is wrong with it
                    which = f"every game of {scopes[0][1]}"
            if not self.messagebox.askyesno("Edit many games?", f"This {what} for {which}.\n\nContinue?"):
                return
        options = [part for clause in filters for part in ("--filter", clause)]
        if field:
            options += ["--set", f"{field}={value}"] if value else ["--clear", field]
        if report:
            options += ["--report", report]
        if applying:
            options.append("--apply")
        self._run_steps([(scope[-1], ["batch-edit", *scope, *game_args, *options]) for scope in scopes],
                        "The edit is done.")

    def _run_csv_edit(self) -> None:
        """Give each game its own values, from a CSV file (`batch-edit --from-csv`)."""
        scopes = self._meta_scopes()
        if scopes is None:
            return
        if len(scopes) > 1 or scopes[0] == ["--all"]:
            self._flash_validation("A CSV file is for one system. Click This one, and pick it in the sidebar.")
            return
        path = self.filedialog.askopenfilename(
            title="Pick the CSV file with the values", filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        applying = self._global_apply_var.get()
        if applying and not self.messagebox.askyesno(
                "Edit the games in the file?", f"This gives the games of {scopes[0][1]} the values in "
                                               f"{Path(path).name}. It can be undone in History.\n\nContinue?"):
            return
        report = self._batch_edit_report_var.get().strip()
        self._run_cli("spindoctor", ["batch-edit", *scopes[0], "--from-csv", str(Path(path))]
                      + (["--report", report] if report else []) + (["--apply"] if applying else []))

    # ── themes ────────────────────────────────────────────────────────────────

    def _build_meta_themes(self, frame) -> None:
        fold = Fold(self, frame, "Themes", hint="blank themes, and packs of HyperSpin's own art")
        fold.frame.pack(fill="x")
        body = fold.body
        fill = self.ttk.LabelFrame(body, text="Blank themes that play the video", padding=(8, 2, 8, 6))
        fill.pack(fill="x", pady=(0, 6))
        self._help_text(
            fill, text="A blank theme plays the video as large as the screen allows, in its own shape. Fill missing "
                       "themes makes one for each video without a theme. The system's own theme is used for every "
                       "game without one.").pack(fill="x")
        self._meta_themes_line = self._responsive_label(fill, text="")
        self._meta_themes_line.configure(style="Dim.TLabel")
        self._meta_themes_line.pack(fill="x", pady=(0, 4))
        row = self.ttk.Frame(fill)
        row.pack(fill="x")
        self.ttk.Button(row, text="Fill missing themes", command=self._run_theme_fill).pack(side="left")
        self.ttk.Button(row, text="Fill the system's own theme", command=self._run_theme_default).pack(
            side="left", padx=6)

        packs = self.ttk.LabelFrame(body, text="HyperSpin's own art, such as the button hints", padding=(8, 2, 8, 6))
        packs.pack(fill="x")
        row = self.ttk.Frame(packs)
        row.pack(fill="x", pady=(2, 4))
        self.ttk.Button(row, text="Look through the art…", command=self._show_theme_browser).pack(side="left")
        self.ttk.Button(row, text="Use a theme pack…", command=self._show_theme_apply).pack(side="left", padx=6)
        row = self.ttk.Frame(packs)
        row.pack(fill="x")
        self.ttk.Button(row, text="Make a theme pack…", command=self._make_theme_pack).pack(side="left")
        self.ttk.Label(row, text="from").pack(side="left", padx=6)
        self._theme_pack_var = self.tk.StringVar(value=_PACK_SCOPES[0])
        self.ttk.Combobox(row, textvariable=self._theme_pack_var, values=list(_PACK_SCOPES), state="readonly",
                          width=24).pack(side="left")
        self.ttk.Label(row, text="Copies the art to a new folder.", style="Dim.TLabel").pack(side="left", padx=(10, 0))

    def _run_theme_fill(self, *, default: bool = False) -> None:
        scopes = self._meta_scopes()
        if scopes is None or not self._confirm_covers_more(
                "Filling the system's own theme" if default else "Filling missing themes", scopes[0]):
            return
        options = [option for option, on in (("--verbose", self._global_verbose_var.get()),
                                             ("--apply", self._global_apply_var.get())) if on]
        self._run_steps([(scope[-1], ["theme-fill", *(["--default"] if default else []), *scope, *options])
                         for scope in scopes], "The themes are filled.")

    def _run_theme_default(self) -> None:
        self._run_theme_fill(default=True)

    def _make_theme_pack(self) -> None:
        """Copy HyperSpin's own art into a new folder (`theme-pack-create`). An
        export: it changes nothing in the cabinet, so it doesn't wait for Apply changes."""
        chosen = self._theme_pack_var.get()
        system = self._meta_system_var.get().strip()
        if chosen == _PACK_SCOPES[2] and not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        folder = self.filedialog.askdirectory(
            title="Pick where to put the new theme pack", initialdir=str(Path.home()))
        if not folder:
            return
        from ._utils import unique_path

        target = {_PACK_SCOPES[1]: "frontend", _PACK_SCOPES[2]: system}.get(chosen, "")
        pack = unique_path(Path(folder) / " ".join(filter(None, ("HyperSpin art", target))))
        self._run_cli("spindoctor", ["theme-pack-create", str(pack)] + (["--target", target] if target else []))

    # ── databases and backups ─────────────────────────────────────────────────

    def _build_meta_backups(self, frame) -> None:
        fold = self._meta_backups_fold = Fold(
            self, frame, "Databases and backups", hint="the LaunchBox database, and earlier copies of a game list",
            on_open=self._refresh_launchbox_age)
        fold.frame.pack(fill="x")
        body = fold.body
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="LaunchBox database:").pack(side="left")
        self.ttk.Button(row, text="Update", command=self._run_launchbox_update).pack(side="right")
        self._launchbox_age = self._responsive_label(row, text="Reading…")
        self._launchbox_age.pack(side="left", fill="x", expand=True, padx=6)
        self._meta_backups_line = self._responsive_label(body, text="")
        self._meta_backups_line.pack(fill="x", pady=(8, 2))
        row = self.ttk.Frame(body)
        row.pack(fill="x")
        self._sidecar_restore_buttons = getattr(self, "_sidecar_restore_buttons", [])
        for text, command in (("Restore the game list…", self._meta_restore_db_from_backup),
                              ("Restore RocketLauncher settings…", self._meta_restore_rl_ini_from_backup)):
            button = self.ttk.Button(row, text=text, command=command)
            button.pack(side="left", padx=(0, 6))
            self._sidecar_restore_buttons.append(button)

    def _refresh_launchbox_age(self) -> None:
        def show(status: dict) -> None:
            saved, index = status.get("zip"), status.get("index")
            if status.get("index_error"):
                text = "It can't be read. Click Update to download it again."
            elif not index:
                text = "Not downloaded yet. Lookups in LaunchBox need it (about 100 MB, no login)."
            else:
                built = str((saved or {}).get("modified") or index.get("built") or "")[:10]
                text = f"{int(index.get('games', 0)):,} games, {_age_in_days(built)}."
            self._launchbox_age.configure(text=text)

        self._run_background(
            lambda: self._cli_json(["launchbox-db", "status", "--json"]), show,
            lambda exc: self._launchbox_age.configure(text=f"Could not look: {_cli_failure(exc)}"))

    def _run_launchbox_update(self) -> None:
        self._run_cli(
            "spindoctor", ["launchbox-db", "update"] + (["--apply"] if self._global_apply_var.get() else []),
            on_complete=lambda rc: self._refresh_launchbox_age() if rc == 0 else None)

    def _meta_restore_db_from_backup(self) -> None:
        """Restore the selected system's HyperSpin XML database from a .bak sidecar.

        Delegates entirely to ``spindoctor backup sidecar list/restore`` —
        no file I/O in the GUI.  Covers databases written by fetch-meta,
        update-db, and batch-edit.
        """
        sys_name = self._meta_system_var.get().strip()
        if not sys_name:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        try:
            cfg = load_config()
        except Exception as exc:  # noqa: BLE001
            self._report_action_error("db restore", "Config error", str(exc))
            return
        xml_path = Path(cfg.databases_dir) / sys_name / f"{sys_name}.xml"
        self._restore_sidecar(
            xml_path,
            note=f"More systems are picked, but this is only for {sys_name}."
            if self._meta_scope_var.get() != "this" else "",
        )

    def _meta_restore_rl_ini_from_backup(self) -> None:
        """Restore the selected system's RocketLauncher INI from a .bak sidecar.

        Delegates entirely to ``spindoctor backup sidecar list/restore`` —
        no file I/O in the GUI.  Covers INIs written by generate-config.

        Detects which layout the system uses before resolving the path:

        - **Folder layout** (HyperHQ): ``Settings/<system>/Emulators.ini``
        - **Flat layout**: ``Settings/<system>.ini``
        """
        sys_name = self._meta_system_var.get().strip()
        if not sys_name:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        try:
            cfg = load_config()
        except Exception as exc:  # noqa: BLE001
            self._report_action_error("rl-ini restore", "Config error", str(exc))
            return
        if not cfg.rocketlauncher_dir:
            self._flash_validation(
                "Set the RocketLauncher folder in Setup first."
            )
            return
        settings_dir = Path(cfg.rocketlauncher_dir) / "Settings"
        folder_ini = settings_dir / sys_name / "Emulators.ini"
        flat_ini = settings_dir / f"{sys_name}.ini"
        ini_path = folder_ini if folder_ini.exists() else flat_ini
        self._restore_sidecar(
            ini_path,
            note=f"More systems are picked, but this is only for {sys_name}."
            if self._meta_scope_var.get() != "this" else "",
        )

    # ── Maintenance tab (formerly Curate) ─────────────────────────────────────

    def _build_maintenance_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        self._build_extra_copies(frame)
        self._build_ignored_games(frame)
        self._build_free_space(frame)
        self._when_shown("Maintenance", self._refresh_maintenance)
        return frame

    def _refresh_maintenance(self) -> None:
        self._refresh_curate_undo()
        self._refresh_ignored()

    def _run_with_file_list(self, args: list[str], files: Iterable, done: Callable[[int], None]) -> bool:
        """Run *args* for exactly *files*, which ``--files-from`` reads from a list."""
        handle, list_file = tempfile.mkstemp(prefix="spindoctor-files-", suffix=".txt")
        with os.fdopen(handle, "w", encoding="utf-8-sig") as out:
            out.write("\n".join(str(path) for path in files))
        atexit.register(Path(list_file).unlink, missing_ok=True)

        def finished(rc: int) -> None:
            Path(list_file).unlink()
            done(rc)

        if self._run_cli("spindoctor", [*args, "--files-from", list_file], on_complete=finished):
            return True
        Path(list_file).unlink()
        return False

    # ── extra copies of the same game ─────────────────────────────────────────

    def _build_extra_copies(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Extra copies of the same game", padding=(8, 4, 8, 6))
        box.pack(fill="x", pady=(0, 8))
        self._curate_system_var = self.tk.StringVar()
        self._curate_all_var = self.tk.BooleanVar(value=False)
        self._curate_revision_var = self.tk.StringVar(value="latest")
        self._curate_proto_var = self.tk.BooleanVar(value=False)
        try:
            self._curate_regions = list(load_config().gui_curate_regions or [])
        except Exception:  # noqa: BLE001 - a broken config is reported by the run
            self._curate_regions = []

        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self._sidebar_system_row(row, self._curate_system_var, all_var=self._curate_all_var).pack(side="left")
        self.ttk.Checkbutton(row, text="All systems", variable=self._curate_all_var).pack(side="left", padx=12)
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self.ttk.Button(row, text="Change…", command=self._show_curate_order).pack(side="right")
        self._curate_line = self._responsive_label(row, text="")
        self._curate_line.pack(side="left", fill="x", expand=True)
        self._show_curate_line()
        self._help_text(
            box, text="Of each game with several copies, such as one per region, the best one stays. You see the "
                      "others in a list first. They move to a _retired folder beside them, and Undo brings them back.",
        ).pack(fill="x")
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(6, 2))
        self.ttk.Button(row, text="Find extra copies", style="Main.TButton", command=self._show_extra_copies).pack(
            side="left")
        self._curate_undo_btn = self.ttk.Button(
            row, text="Undo", state="disabled", command=self._run_curate_undo)
        self._curate_undo_btn.pack(side="left", padx=6)
        self._curate_runs_btn = self.ttk.Button(
            row, text="Earlier runs…", state="disabled", command=self._show_curate_runs)
        self._curate_runs_btn.pack(side="left")

    def _curate_region_list(self, picked: Iterable[str]) -> list[str]:
        """Every region in the order copies are kept, with *picked* first."""
        from . import curate as curate_mod

        order = curate_mod.region_order(picked, load_config())
        # Curate goes by the file name where it has no order, and so by the alphabet.
        return order + [region for region in _CURATE_REGIONS if region not in order]

    def _show_curate_line(self) -> None:
        text = f"Keep first: {', '.join(self._curate_region_list(self._curate_regions)[:4])}."
        if self._curate_revision_var.get() == "oldest":
            text += " Then the oldest version."
        if self._curate_proto_var.get():
            text += " Prototypes count too."
        self._curate_line.configure(text=text)

    def _show_curate_order(self) -> None:
        """Choose which copy of a game stays."""
        win = self.tk.Toplevel(self.root)
        win.title("Which copy to keep")
        win.transient(self.root)
        self._fit_geometry(win, 460, 520)
        self.ttk.Label(
            win, padding=(12, 10, 12, 4), justify="left", wraplength=self._px(430),
            text="Of each game, the copy from the region highest on this list stays. A copy your wheel lists goes "
                 "before one it doesn't.").pack(anchor="w")
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")
        revision = self.tk.StringVar(
            master=win, value="Oldest" if self._curate_revision_var.get() == "oldest" else "Newest")
        proto = self.tk.BooleanVar(master=win, value=self._curate_proto_var.get())
        self.ttk.Checkbutton(
            win, text="A prototype, demo, or beta can be the one that stays", variable=proto,
        ).pack(side="bottom", anchor="w", padx=12, pady=(2, 6))
        row = self.ttk.Frame(win)
        row.pack(side="bottom", fill="x", padx=12, pady=2)
        self.ttk.Label(row, text="Of two versions from one region, keep the").pack(side="left")
        self.ttk.Combobox(row, textvariable=revision, values=["Newest", "Oldest"], state="readonly", width=9).pack(
            side="left", padx=6)
        middle = self.ttk.Frame(win)
        middle.pack(fill="both", expand=True, padx=12, pady=4)
        table = Table(self, middle, [("region", "Region", 200, True)], height=14)
        side = self.ttk.Frame(middle)
        side.pack(side="right", fill="y", padx=(6, 0))
        table.frame.pack(side="left", fill="both", expand=True)
        order = self._curate_region_list(self._curate_regions)

        def show(pick: str = "") -> None:
            table.fill([(region, (f"{number}. {region}",)) for number, region in enumerate(order, 1)])
            if pick:
                table.tree.selection_set(pick)
                table.tree.focus(pick)
                table.tree.see(pick)

        def move(by: int) -> None:
            picked = table.tree.selection()
            if not picked:
                self._flash_validation("Click a region in the list first.")
                return
            at = order.index(picked[0])
            order.insert(min(max(at + by, 0), len(order) - 1), order.pop(at))
            show(picked[0])

        def usual() -> None:
            order[:] = self._curate_region_list([])
            show()

        def done() -> None:
            # Only as many as it takes: the rest follows by itself.
            self._curate_regions = next(
                (order[:count] for count in range(len(order)) if self._curate_region_list(order[:count]) == order), order)
            self._persist_meta_pref("gui_curate_regions", list(self._curate_regions))
            self._curate_revision_var.set("oldest" if revision.get() == "Oldest" else "latest")
            self._curate_proto_var.set(proto.get())
            self._show_curate_line()
            win.destroy()

        show(order[0])
        for text, command in (("Up", lambda: move(-1)), ("Down", lambda: move(1)), ("Usual order", usual)):
            self.ttk.Button(side, text=text, command=command).pack(fill="x", pady=(0, 4))
        self.ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        self.ttk.Button(btns, text="Use these", style="Main.TButton", command=done).pack(side="right", padx=6)
        table.tree.focus_set()

    def _curate_system_args(self) -> Optional[list[str]]:
        if self._curate_all_var.get():
            return ["--all"]
        system = self._curate_system_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar or check All systems first.")
            return None
        return ["--system", system]

    def _curate_options(self) -> list[str]:
        args = ["--prefer-revision", self._curate_revision_var.get()]
        if self._curate_regions:
            args += ["--regions", ",".join(self._curate_regions)]
        if self._curate_proto_var.get():
            args.append("--include-proto")
        return args

    def _show_extra_copies(self) -> None:
        """List what ``curate`` would take away, and archive the files still checked.

        Unchecking one is remembered (``curate_keep_files``), so the CLI leaves
        that file alone too.
        """
        sys_args = self._curate_system_args()
        if sys_args is None:
            return
        every, args = sys_args == ["--all"], ["curate", *sys_args, *self._curate_options()]
        picks = {"preferences": list(self._curate_regions),
                 "prefer_revision_latest": self._curate_revision_var.get() == "latest",
                 "prefer_no_proto": not self._curate_proto_var.get()}
        win = self.tk.Toplevel(self.root)
        win.title(f"Extra copies: {'all systems' if every else sys_args[1]}")
        self._fit_geometry(win, 900, 600)
        win.transient(self.root)
        line = self._responsive_label(win, text="This can take a while with many games.")
        line.pack(fill="x", padx=12, pady=(10, 4))
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")
        # {row: (system, game, file)}: a disc game goes or stays as a whole.
        extra: dict[str, tuple] = {}
        going: dict[str, bool] = {}

        def said(row: str) -> str:
            return "Goes" if going[row] else "Stays, your choice"

        def why(group, path: Path) -> str:
            # Without the "keep" or "retire" in front, which the column before says.
            return group.reasons.get(path.name, "").partition(" — ")[2]

        def count() -> None:
            go.configure(text=f"Archive {_number_of(sum(going.values()), 'checked file')}")

        def ticked() -> None:
            on = set(table.checked())
            games = {extra[row][:2] for row in extra if (row in on) != going[row]}
            toggled: dict[str, dict] = {}
            for row, (system, game, path) in extra.items():
                if (system, game) in games:
                    going[row] = not going[row]
                    table.set_checked(row, going[row])
                    table.tree.set(row, "what", said(row))
                    toggled.setdefault(system, {})[path] = going[row]
            for system, files in toggled.items():
                self._remember_curate_choices(system, files)
            count()

        table = Table(self, win, [("file", "File", 380, True), ("what", "What happens", 130), ("why", "Why", 300)],
                      height=18, selectmode="extended", checks=True, on_check=ticked, empty="Looking for extra copies…")
        table.frame.pack(fill="both", expand=True, padx=12, pady=4)
        go = self.ttk.Button(btns, text="Archive checked files", style="Main.TButton", state="disabled",
                             command=lambda: self._archive_copies(win, args, [extra[r][2] for r in extra if going[r]]))
        go.pack(side="left")
        self.ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")

        def work() -> tuple:
            from . import curate as curate_mod

            cfg = load_config()
            systems = self._systems_to_scrape(cfg) if every else [sys_args[1]]
            return curate_mod.find_extra_copies(cfg, systems, **picks)

        def show(result: tuple) -> None:
            if not win.winfo_exists():
                return
            found, unread = result
            rows, plain, tags = [], [], {}
            for number, (system, group) in enumerate(found):
                rows.append((f"title{number}", (f"{group.title}  ({system})" if every else group.title, "", "")))
                rows.append((f"keep{number}", (f"      {group.keep.name}", "Stays", why(group, group.keep))))
                plain += [f"title{number}", f"keep{number}"]
                tags[f"keep{number}"] = "ok"
                for path in sorted([*group.retire, *group.spared], key=lambda p: p.name.lower()):
                    row = f"extra{len(extra)}"
                    extra[row] = (system, (number, group.part_of.get(path, path)), path)
                    going[row] = path in group.retire
                    rows.append((row, (f"      {path.name}", said(row), why(group, path))))
            table.set_empty("No game has extra copies." if not unread else "Nothing could be looked through.")
            table.fill(rows, checked=[row for row in going if going[row]], plain=plain, tags=tags)
            text = (f"{_number_of(len(found), 'game')} with extra copies. The checked files move to a "
                    "_retired folder beside them. Uncheck a file to keep it: that is remembered." if found else "")
            if unread:
                text += (" " if text else "") + "Left alone, as these can't be read: " + "; ".join(
                    f"{system} ({why})" for system, why in unread.items())
            line.configure(text=text)
            count()
            go.configure(state="normal" if extra else "disabled")

        def failed(exc) -> None:
            if win.winfo_exists():
                line.configure(text="")
                table.set_empty(f"Could not look: {exc}")

        self._run_background(work, show, failed)

    def _remember_curate_choices(self, system: str, toggled: dict) -> None:
        """Save for the next run which files were just ticked or unticked:
        ``{path: ticked}``. Only those: another open list has its own."""
        names = {path.name.casefold() for path in toggled}
        try:
            cfg = load_config()
            keep = [name for name in cfg.curate_keep_files.pop(system, []) if name.casefold() not in names]
            keep += [path.name for path, ticked in toggled.items() if not ticked]
            if keep:
                cfg.curate_keep_files[system] = keep
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001 — the window's own button still follows the ticks
            self._report_action_error(
                "extra copies", "Your choice couldn't be saved",
                f"The next list won't know about it. {type(exc).__name__}: {exc}",
            )

    def _archive_copies(self, win, args: list[str], files: list) -> None:
        """Run ``curate`` for exactly *files*, as a preview or for real."""
        if not files:
            self._flash_validation("Nothing is checked. Check the files that may go.")
            return
        if self._refused_as_busy():
            return
        applying = self._global_apply_var.get()
        if applying:
            if not self.messagebox.askyesno(
                "Archive the extra copies?",
                f"This moves {_number_of(len(files), 'file')} into a _retired folder beside "
                f"{'it' if len(files) == 1 else 'them'}. Undo on the Maintenance page brings them back.\n\nContinue?",
                parent=win,
            ):
                return
            args = [*args, "--yes", "--apply"]

        def done(_rc: int) -> None:
            if not applying:
                return
            self._refresh_curate_undo()
            if win.winfo_exists():
                win.destroy()       # what it shows is no longer on disk

        self._run_with_file_list(args, files, done)

    # undo an archive run

    def _refresh_curate_undo(self) -> None:
        def read() -> tuple:
            from . import curate as curate_mod

            return ([curate_mod.manifest_summary(path) for path in curate_mod.latest_run_manifests()],
                    len(curate_mod.list_manifests()))

        def show(found: tuple) -> None:
            last, count = found
            self._curate_undo_btn.configure(text=_undo_text(last), state="normal" if last else "disabled")
            self._curate_runs_btn.configure(state="normal" if count else "disabled")

        self._run_background(
            read, show, lambda _exc: self._curate_undo_btn.configure(text="Undo: could not read the record"))

    def _run_curate_undo(self) -> None:
        from . import curate as curate_mod

        self._undo_curate(curate_mod.latest_run_manifests(), ["curate", "--undo"], self._refresh_curate_undo)

    def _undo_curate(self, manifests: list, args: list[str], done: Callable[[], None], parent=None) -> None:
        from . import curate as curate_mod

        if not manifests:
            self._flash_validation("Nothing to undo: no archived ROMs are on record.")
            return
        if self.messagebox.askyesno(
            "Put these back?",
            "This moves the archived files back to their system folders:\n\n"
            + "\n".join(f"• {curate_mod.describe_manifest(m)}" for m in manifests)
            + "\n\nIt happens right away, also with Apply changes off: undo has no preview.\n\nContinue?",
            parent=parent or self.root,
        ):
            self._run_cli("spindoctor", args, on_complete=lambda _rc: done())

    def _show_curate_runs(self) -> None:
        """Every archive run that can be undone, one line per system."""
        win = self.tk.Toplevel(self.root)
        win.title("Earlier runs")
        win.transient(self.root)
        self._fit_geometry(win, 560, 420)
        self.ttk.Label(
            win, padding=(12, 10, 12, 4), justify="left", wraplength=self._px(530),
            text="A run that covered several systems has a line for each. Undo takes back the line you click.",
        ).pack(anchor="w")
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")
        table = Table(self, win, [("system", "System", 240, True), ("when", "When", 140), ("files", "Files", 70)],
                      height=14, empty="Reading…")
        table.frame.pack(fill="both", expand=True, padx=12, pady=4)

        def read() -> list:
            from . import curate as curate_mod

            return [(str(path), curate_mod.manifest_summary(path)) for path in reversed(curate_mod.list_manifests())]

        def show(runs: list) -> None:
            if win.winfo_exists():
                table.set_empty("Nothing is left to undo.")
                table.fill([(path, (info["system"] or "Unknown", _run_time(info["timestamp"]), info["count"]))
                            for path, info in runs])

        def refresh() -> None:
            self._refresh_curate_undo()
            self._run_background(read, show, lambda exc: table.set_empty(f"Could not read them: {exc}"))

        def undo(_event=None) -> None:
            picked = table.tree.selection()
            if not picked:
                self._flash_validation("Click a run in the list first.")
                return
            self._undo_curate([Path(picked[0])], ["curate", "--undo", "--manifest", picked[0]], refresh, win)

        table.tree.bind("<Return>", undo)
        self.ttk.Button(btns, text="Undo this one", style="Main.TButton", command=undo).pack(side="left")
        self.ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        refresh()

    # ── ignored games ─────────────────────────────────────────────────────────

    def _build_ignored_games(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Ignored games", padding=(8, 4, 8, 6))
        box.pack(fill="x", pady=(0, 8))
        self._help_text(
            box, text="Checks and downloads leave these games out, and they never count as an extra copy.",
        ).pack(fill="x")
        self._ignored_table = Table(
            self, box, [("game", "Game", 320, True), ("system", "System", 220)], height=8, selectmode="extended",
            empty="Reading…")
        self._ignored_table.frame.pack(fill="x", pady=(2, 4))
        self._ignored_table.tree.bind("<Delete>", lambda _e: self._remove_ignored())
        self.ttk.Button(box, text="Remove selected", command=self._remove_ignored).pack(anchor="w", pady=2)
        self._ignore_system_var = self.tk.StringVar()
        self._ignore_game_var = self.tk.StringVar()
        self._ignore_every_var = self.tk.BooleanVar(value=False)
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(8, 2))
        self.ttk.Label(row, text="Game").pack(side="left")
        self._ignore_game_combo = self.ttk.Combobox(row, textvariable=self._ignore_game_var, state="normal", width=42)
        self._ignore_game_combo.pack(side="left", padx=6)
        self._ignore_game_combo.bind("<Return>", lambda _e: self._add_ignored())
        self.ttk.Button(row, text="Add", command=self._add_ignored).pack(side="left")
        every = self.ttk.Checkbutton(box, variable=self._ignore_every_var)
        every.pack(anchor="w", pady=(2, 0))

        def name_system(*_a) -> None:
            system = self._ignore_system_var.get()
            every.configure(text="On every wheel" + (f", not only {system}" if system else ""))

        self._ignore_system_var.trace_add("write", name_system)
        name_system()

    def _refresh_ignored(self) -> None:
        def show(lists: dict) -> None:
            self._ignored_table.set_empty("No game is ignored.")
            self._ignored_table.fill([
                (f"{system}:{game}", (game, "Every wheel" if system == "_global" else system))
                for system in sorted(lists, key=lambda name: (name == "_global", name.casefold()))
                for game in sorted(lists[system], key=str.casefold)])

        self._run_background(
            lambda: load_config().ignore_lists, show,
            lambda exc: self._ignored_table.set_empty(f"Could not read them: {exc}"))

    def _add_ignored(self) -> None:
        game = self._ignore_game_var.get().strip()
        system = self._ignore_system_var.get().strip()
        if not game:
            self._flash_validation("Pick or type a game first.")
            return
        if not system and not self._ignore_every_var.get():
            self._flash_validation("Pick a system in the sidebar, or check On every wheel.")
            return
        where = [] if self._ignore_every_var.get() else ["--system", system]

        def done(rc: int) -> None:
            if rc == 0:
                self._ignore_game_var.set("")
                self._refresh_ignored()

        self._run_cli("spindoctor", _with_names(["ignore", "add"], [game], where), on_complete=done)

    def _remove_ignored(self) -> None:
        picked: dict[str, list[str]] = {}
        for row in self._ignored_table.tree.selection():
            system, _, game = row.partition(":")
            picked.setdefault(system, []).append(game)
        if not picked:
            self._flash_validation("Click a game in the list first.")
            return
        steps = [("ignored games", _with_names(
            ["ignore", "remove"], games, [] if system == "_global" else ["--system", system]))
            for system, games in picked.items()]
        self._run_steps(steps, "The games are no longer ignored.", after=lambda _worked: self._refresh_ignored())

    # ── free up space ─────────────────────────────────────────────────────────

    def _build_free_space(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Free up space", padding=(8, 4, 8, 6))
        box.pack(fill="x")
        self._cleanup_older_var = self.tk.StringVar(value="30")
        self._cleanup_keep_var = self.tk.StringVar(value="")
        # {group: the kinds picked in it}, and {kind: (files, bytes)} once they are counted.
        self._cleanup_picked = {group: set(kinds) for group, kinds in _CLEANUP_GROUPS.items()}
        self._cleanup_sizes: dict[str, tuple] = {}
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Older than").pack(side="left")
        days = self.ttk.Spinbox(row, from_=0, to=365, textvariable=self._cleanup_older_var, width=6)
        days.pack(side="left", padx=6)
        days.bind("<Return>", lambda _e: self._check_cleanup_sizes())
        self.ttk.Label(row, text="days (0: any age)").pack(side="left")
        self._cleanup_check_btn = self.ttk.Button(row, text="Check sizes", command=self._check_cleanup_sizes)
        self._cleanup_check_btn.pack(side="left", padx=12)
        self._cleanup_table = Table(
            self, box, [("what", "What", 250), ("size", "Size", 90), ("note", "If you delete them", 260, True)],
            height=3, checks=True)
        self._cleanup_table.frame.pack(fill="x", pady=(2, 4))
        self._show_cleanup_rows(checked=[next(iter(_CLEANUP_GROUPS))])
        for var in (self._cleanup_older_var, self._cleanup_keep_var):
            var.trace_add("write", lambda *_a: self._forget_cleanup_sizes())
        self._responsive_label(
            box, text="Backups and undo records includes the dated .bak files in your backup folder. Full backups stay.",
        ).pack(fill="x", pady=(0, 2))
        self._cleanup_keep_line = self._responsive_label(box, text="")
        self._cleanup_keep_line.configure(style="Dim.TLabel")
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(2, 0))
        self._cleanup_go_row = row
        self.ttk.Button(row, text="Clean up checked", style="Main.TButton", command=self._run_cleanup).pack(side="left")
        self.ttk.Button(row, text="Choose…", command=self._show_cleanup_choice).pack(side="left", padx=6)
        self.ttk.Button(row, text="Find leftover art and videos…", command=self._show_leftovers).pack(side="left")

    def _show_cleanup_rows(self, checked: Optional[Iterable[str]] = None) -> None:
        rows = []
        for group, kinds in _CLEANUP_GROUPS.items():
            picked = self._cleanup_picked[group]
            part = f" ({len(picked)} of {len(kinds)} kinds)" if len(picked) < len(kinds) else ""
            sizes = [self._cleanup_sizes[kind] for kind in picked if kind in self._cleanup_sizes]
            rows.append((group, (group + part, self._format_bytes(sum(size for _files, size in sizes)) if sizes else "",
                                 _CLEANUP_NOTES[group])))
        self._cleanup_table.fill(rows, checked=self._cleanup_table.checked() if checked is None else checked)

    def _forget_cleanup_sizes(self) -> None:
        """The sizes were for another age."""
        self._cleanup_sizes = {}
        self._show_cleanup_rows()
        keep = self._cleanup_keep_var.get().strip()
        if keep:
            self._cleanup_keep_line.configure(text=f"The newest {keep} of each stay, whatever their age.")
            self._cleanup_keep_line.pack(fill="x", before=self._cleanup_go_row)
        else:
            self._cleanup_keep_line.pack_forget()

    def _cleanup_filters(self) -> Optional[list[str]]:
        """The age and number to keep as options, or None and a message."""
        older = _whole_number(self._cleanup_older_var.get(), 0)
        if older is None:
            self._flash_validation("Older than must be a number of days. 0 means any age.")
            return None
        keep = self._cleanup_keep_var.get().strip()
        return (["--older-than", str(older)] if older else []) + (["--keep-recent", keep] if keep else [])

    def _count_cleanup(self, filters: list[str], done: Callable[[Optional[dict]], None]) -> None:
        """Hand ``{kind: (files, bytes)}`` to *done*, or None when they can't be counted."""
        def show(found: list) -> None:
            self._cleanup_sizes = {kind["key"]: (kind["files"], kind["bytes"]) for kind in found}
            self._show_cleanup_rows()
            done(self._cleanup_sizes)

        def failed(exc) -> None:
            self._flash_status(f"Could not check the sizes: {_cli_failure(exc)}")
            done(None)

        self._run_background(
            lambda: self._cli_json(["cleanup", "audit", *filters, "--json"], timeout=None), show, failed)

    def _check_cleanup_sizes(self) -> None:
        filters = self._cleanup_filters()
        if filters is None:
            return
        self._cleanup_check_btn.configure(state="disabled", text="Checking…")
        self._count_cleanup(
            filters, lambda _sizes: self._cleanup_check_btn.configure(state="normal", text="Check sizes"))

    def _run_cleanup(self) -> None:
        kinds = [kind for group in self._cleanup_table.checked() for kind in _CLEANUP_GROUPS[group]
                 if kind in self._cleanup_picked[group]]
        filters = self._cleanup_filters()
        if filters is None:
            return
        if not kinds:
            self._flash_validation("Check at least one line first.")
            return
        args = ["cleanup", "run", "--include", ",".join(kinds), *filters]
        if any(kind in _HAND_MADE_CATEGORIES or not safe for kind, _label, safe in _CLEANUP_CATEGORIES if kind in kinds):
            args.append("--include-unsafe")
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", args)
            return
        if self._refused_as_busy():
            return
        self._set_status("Counting what this would delete")

        def ask(sizes: Optional[dict]) -> None:
            self._set_status("Ready.")
            says = _cleanup_question(kinds, sizes, filters)
            if not says:
                self._flash_status("Nothing to clean up: no file is old enough.")
            elif self.messagebox.askyesno("Delete these files?", says):
                self._run_cli("spindoctor", [*args, "--apply", "--yes"],
                              on_complete=lambda _rc: self._count_cleanup(filters, lambda _sizes: None))

        self._count_cleanup(filters, ask)

    def _show_cleanup_choice(self) -> None:
        """Pick single kinds of files, and how many of each to keep."""
        win = self.tk.Toplevel(self.root)
        win.title("What to clean up")
        win.transient(self.root)
        self._fit_geometry(win, 560, 560)
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")
        row = self.ttk.Frame(win)
        row.pack(side="bottom", fill="x", padx=12, pady=4)
        keep = self.tk.StringVar(master=win, value=self._cleanup_keep_var.get())
        self.ttk.Label(row, text="Always keep the newest").pack(side="left")
        self.ttk.Spinbox(row, from_=1, to=99, textvariable=keep, width=5).pack(side="left", padx=6)
        self.ttk.Label(row, text="of each, whatever their age (empty: off)").pack(side="left")
        table = Table(self, win, [("what", "What", 320, True), ("size", "Size", 90)], height=20, checks=True,
                      selectmode="extended")
        table.frame.pack(fill="both", expand=True, padx=12, pady=(12, 4))
        labels = {kind: label for kind, label, _safe in _CLEANUP_CATEGORIES}
        rows, on = [], self._cleanup_table.checked()
        for group, kinds in _CLEANUP_GROUPS.items():
            rows.append((group, (group, "")))
            for kind in kinds:
                size = self._cleanup_sizes.get(kind)
                rows.append((kind, (f"      {labels[kind]}", self._format_bytes(size[1]) if size else "")))
        table.fill(rows, plain=_CLEANUP_GROUPS, tags=dict.fromkeys(_CLEANUP_GROUPS, "dim"),
                   checked=[kind for group in on for kind in self._cleanup_picked[group]])

        def done() -> None:
            if keep.get().strip() and _whole_number(keep.get(), 1) is None:
                self._flash_validation("How many to keep must be a whole number from 1.")
                return
            picked, checked = set(table.checked()), []
            for group, kinds in _CLEANUP_GROUPS.items():
                some = picked.intersection(kinds)
                self._cleanup_picked[group] = some or set(kinds)
                checked += [group] if some else []
            self._show_cleanup_rows(checked)
            if keep.get().strip() != self._cleanup_keep_var.get():
                self._cleanup_keep_var.set(keep.get().strip())
            win.destroy()

        self.ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        self.ttk.Button(btns, text="Use these", style="Main.TButton", command=done).pack(side="right", padx=6)
        table.tree.focus_set()

    # leftover art and videos

    def _show_leftovers(self) -> None:
        """List the media of games that are gone (`find-orphan-media`), and delete the checked files."""
        system = self._curate_system_var.get().strip()
        win = self.tk.Toplevel(self.root)
        win.title("Leftover art and videos")
        win.transient(self.root)
        self._fit_geometry(win, 820, 560)
        scope = self.tk.StringVar(master=win, value=system or "--all")
        row = self.ttk.Frame(win)
        row.pack(fill="x", padx=12, pady=(10, 2))
        line = self._responsive_label(win, text="")
        line.pack(fill="x", padx=12, pady=(2, 4))
        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(side="bottom", fill="x")

        def count() -> None:
            go.configure(text=f"Delete {_number_of(len(table.checked()), 'checked file')}")

        table = Table(self, win, [("file", "File", 380, True), ("kind", "Kind", 100), ("system", "System", 200)],
                      height=16, selectmode="extended", checks=True, on_check=count)
        table.frame.pack(fill="both", expand=True, padx=12, pady=4)
        reading: dict = {}

        def where() -> list[str]:
            return ["--all"] if scope.get() == "--all" else ["--system", scope.get()]

        def read() -> None:
            asked = reading["now"] = object()
            table.fill([])
            table.set_empty("Looking through the media folders…")
            line.configure(text="")
            go.configure(state="disabled", text="Delete checked files")

            def show(found: list) -> None:
                if not win.winfo_exists() or reading["now"] is not asked:
                    return
                rows = [(entry["path"], (Path(entry["path"]).name, entry["type"], wheel["system"]))
                        for wheel in found for entry in wheel["files"]]
                table.set_empty("No leftover art or videos.")
                table.fill(rows, checked=[path for path, _values in rows])
                skipped = [f"{wheel['system']} ({wheel['skipped'] or 'videos: ' + wheel['videos_skipped']})"
                           for wheel in found if wheel["skipped"] or wheel["videos_skipped"]]
                line.configure(text=" ".join(filter(None, (
                    "These belong to no game in the database or the ROM folders. Uncheck what you want to keep."
                    if rows else "",
                    f"Not checked: {'; '.join(skipped)}." if skipped else ""))))
                count()
                go.configure(state="normal" if rows else "disabled")

            def failed(exc) -> None:
                if win.winfo_exists() and reading["now"] is asked:
                    table.set_empty(f"Could not look: {_cli_failure(exc)}")

            args = ["find-orphan-media", *where(), "--json"]
            self._run_background(lambda: self._cli_json(args, timeout=None), show, failed)

        for text, value in ((system, system), ("All systems", "--all")):
            if value:
                self.ttk.Radiobutton(row, text=text, value=value, variable=scope, command=read).pack(
                    side="left", padx=(0, 12))
        go = self.ttk.Button(btns, style="Main.TButton", command=lambda: self._delete_leftovers(
            win, where(), {path: table.tree.set(path, "system") for path in table.checked()}, read))
        go.pack(side="left")
        self.ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        read()

    def _delete_leftovers(self, win, where: list[str], files: dict[str, str], read: Callable[[], None]) -> None:
        """Delete *files* (path: system), or preview it."""
        if not files:
            self._flash_validation("Nothing is checked. Check the files that may go.")
            return
        if self._refused_as_busy():
            return
        args, applying = ["find-orphan-media", *where], self._global_apply_var.get()
        if applying:
            count = {system: list(files.values()).count(system) for system in files.values()}
            if not self.messagebox.askyesno(
                f"Delete {_number_of(len(files), 'file')}?",
                f"This deletes {_number_of(len(files), 'file')} for good, and nothing brings them back:\n\n" + "\n".join(f"• {system}: {number}" for system, number in list(count.items())[:15])
                + (f"\n(+{len(count) - 15} more systems)" if len(count) > 15 else "") + "\n\nDelete them?",
                parent=win,
            ):
                return
            args += ["--yes", "--apply"]

        def done(_rc: int) -> None:
            if applying and win.winfo_exists():
                read()

        self._run_with_file_list(args, files, done)


    # ── Systems tab ───────────────────────────────────────────────────────────
    # One table: the main menu's systems, then the systems that aren't on it.
    # The order, what is hidden, and where a wheel starts wait for Save changes.
    # The folds are about the one system picked in the table.

    #: Where a wheel can start, in the order shown.
    _WHEEL_START_CHOICES = (
        ("first", "First game"),
        ("last", "Last game it was on"),
        ("random", "Random game"),
    )
    #: The ROM folder layouts ``config system set --layout`` takes, in words.
    _LAYOUT_NAMES = (
        ("", "Standard for this system"),
        ("per-game-folder", "A folder for each game"),
        ("multi-disc-m3u", "Discs, with a playlist (.m3u) for each game"),
        ("flat", "All games in one folder"),
    )

    def _build_systems_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        # Everything in Main Menu.xml is read and written by spindoctor.mainmenu,
        # the module the CLI uses. A second reader once disagreed with it about
        # what is hidden, and a save then damaged the file.
        self._mm_data: list[dict] = []      # [{system, enabled}]
        self._mm_loaded: list[dict] = []    # the same rows as the file had them
        self._mm_dirty = False              # the order, or what is hidden, isn't saved
        self._mm_shown: dict[str, str] = {}     # table row -> system
        self._mm_problem = ""
        self._ws_rows: list = []
        self._ws_problem = ""
        self._ws_pending: dict[str, str] = {}   # system in lower case -> start, not saved yet
        self._systems_pick_job = None

        self._help_text(
            frame,
            text="Pick one or more systems (Ctrl or Shift for more), then use the buttons under the list. The order, Hide, and Start on wait until you press Save changes with Apply changes on. Take off menu keeps the system's games and files. Close HyperSpin before you save where wheels start.",
        ).pack(fill="x")

        table = self._mm_table = Table(self, frame, (
            ("pos", "#", 44), ("system", "System", 300, True),
            ("visible", "Visible", 80), ("start", "Starts on", 190),
        ), height=14, selectmode="extended", empty="Reading the main menu…")
        table.frame.pack(fill="x", pady=(0, 6))
        tree = self._mm_tree = table.tree
        tree.bind("<Alt-Up>",   lambda e: self._mm_move_up() or "break")
        tree.bind("<Alt-Down>", lambda e: self._mm_move_down() or "break")
        tree.bind("<<TreeviewSelect>>", lambda _e: self._systems_row_picked(), add="+")

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 4))
        self._mm_goto_var = self._reorder_toolbar(
            row, self._mm_move_up, self._mm_move_down, self._mm_move_to_pos)
        menu_button(self, row, "Sort", (
            ("A to Z", lambda: self._run_mainmenu_sort("alpha")),
            ("By maker", lambda: self._run_mainmenu_sort("manufacturer")),
            ("By year", lambda: self._run_mainmenu_sort("year")),
        )).pack(side="left", padx=(8, 0))
        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 8))
        self._mm_hide_btn = self.ttk.Button(row, text="Hide", command=self._mm_toggle_visible)
        self._mm_hide_btn.pack(side="left")
        self._mm_on_menu_btn = self.ttk.Button(
            row, text="Take off menu", width=13, command=self._mm_put_on_or_take_off)
        self._mm_on_menu_btn.pack(side="left", padx=(4, 0))
        menu_button(self, row, "Start on", [
            (label, lambda m=mode: self._ws_choose(m)) for mode, label in self._WHEEL_START_CHOICES
        ]).pack(side="left", padx=(4, 0))
        self.ttk.Button(row, text="New system…", command=self._open_new_system).pack(
            side="left", padx=(14, 0))
        more = menu_button(self, row, "More", (
            ("Pick every system on the menu", self._mm_pick_all),
            ("Restore the menu from a backup…", self._mm_restore_from_backup),
            None,
            ("List systems", lambda: self._run_cli("spindoctor", ["systems"])),
            ("Show the settings saved for every system",
             lambda: self._run_cli("spindoctor", ["config", "system", "list"])),
        ))
        more.pack(side="left", padx=(4, 0))
        self._sidecar_restore_buttons = getattr(self, "_sidecar_restore_buttons", [])
        self._sidecar_restore_buttons.append(more)

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 2))
        self.ttk.Button(row, text="Save changes", style="Main.TButton", command=self._mm_save).pack(side="left")
        self.ttk.Button(row, text="Undo changes", command=self._mm_undo).pack(side="left", padx=(6, 0))
        self._mm_note = self._responsive_label(row, text="")
        self._mm_note.pack(side="left", fill="x", expand=True, padx=(10, 0))

        self._build_system_settings(frame)
        self._build_system_folders(frame)
        self._build_boot_intros(frame)
        self._when_shown("Systems", self._systems_shown)
        return frame

    def _build_system_settings(self, parent) -> None:
        fold = self._ovr_fold = Fold(self, parent, "Settings")
        fold.frame.pack(fill="x")
        self._help_text(
            fold.body,
            text="Only for a system that needs something other than the standard. A blank box means the standard. These save when you press Save settings, even with Apply changes off.",
        ).pack(fill="x")
        self._ovr_system_var = self.tk.StringVar()
        self._ovr_ss_id_var = self.tk.StringVar()
        self._ovr_tgdb_id_var = self.tk.StringVar()
        self._ovr_exts_var = self.tk.StringVar()
        self._ovr_layout_var = self.tk.StringVar()
        self._ovr_emulator_var = self.tk.StringVar()
        self._ovr_rom_path_var = self.tk.StringVar()
        self._ovr_launchbox_var = self.tk.StringVar()
        self._ovr_libretro_var = self.tk.StringVar()
        self._ovr_title_emulator_var = self.tk.StringVar()
        self._ovr_title_var = self.tk.StringVar()
        # The system the boxes were filled for, and what they were filled with.
        self._ovr_loaded: "tuple[str, dict[str, str]]" = ("", {})
        # What was typed for other systems and isn't saved yet.
        self._ovr_drafts: "dict[str, dict[str, str]]" = {}
        # Each emulator's window title, and the ones typed and not saved yet.
        self._ovr_titles: "dict[str, str]" = {}
        self._ovr_title_edits: "dict[str, str]" = {}

        form = self.ttk.Frame(fold.body)
        form.pack(fill="x")
        form.columnconfigure(1, weight=2, minsize=self._px(180))
        form.columnconfigure(3, weight=3, minsize=self._px(140))

        def row(at, label, hint, widget, extra=None):
            self.ttk.Label(form, text=label).grid(row=at, column=0, sticky="w", padx=(0, 8), pady=2)
            widget.grid(row=at, column=1, sticky="ew", pady=2, columnspan=1 if extra else 2)
            if extra is not None:
                extra.grid(row=at, column=2, sticky="w", padx=(4, 0))
            note = self._responsive_label(form, text=hint)
            note.configure(style="Dim.TLabel")
            note.grid(row=at, column=3, sticky="ew", padx=(10, 0))

        def entry(var):
            box = self.ttk.Entry(form, textvariable=var, width=20)
            box.bind("<Return>", lambda _e: self._save_system_override())
            return box

        row(0, "Emulator", "Its name in RocketLauncher, such as RetroArch.", entry(self._ovr_emulator_var))
        row(1, "ROM folder", "Only when it isn't the system's folder in your ROM folder.",
            entry(self._ovr_rom_path_var),
            self.ttk.Button(form, text="Browse…", command=self._ovr_browse_roms))
        row(2, "ROM file types", "Such as zip, 7z, iso.", entry(self._ovr_exts_var))
        row(3, "Folder layout", "How the ROMs are kept on the disk.", self.ttk.Combobox(
            form, textvariable=self._ovr_layout_var, state="readonly", width=20,
            values=[name for _layout, name in self._LAYOUT_NAMES]))
        row(4, "ScreenScraper number", "The system's number at ScreenScraper, for downloads.",
            entry(self._ovr_ss_id_var))
        row(5, "TheGamesDB number", "The same at TheGamesDB.", entry(self._ovr_tgdb_id_var))
        row(6, "Name at LaunchBox", "For artwork downloads. Put a ; between several names.",
            entry(self._ovr_launchbox_var))
        row(7, "Name at libretro", "Such as Nintendo - Nintendo DS. Put a ; between several names.",
            entry(self._ovr_libretro_var))
        titles = self.ttk.Frame(form)
        titles.columnconfigure(1, weight=1)
        self._ovr_title_combo = self.ttk.Combobox(
            titles, textvariable=self._ovr_title_emulator_var, state="readonly", width=12)
        self._ovr_title_combo.grid(row=0, column=0, sticky="w")
        self._ovr_title_combo.bind("<<ComboboxSelected>>", lambda _e: self._ovr_show_title())
        box = self._ovr_title_entry = self.ttk.Entry(titles, textvariable=self._ovr_title_var, width=10)
        box.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        box.bind("<Return>", lambda _e: self._save_system_override())
        row(8, "Window title of", "What the emulator's window says, when that isn't the emulator's name. "
            "The Favorites and Recently Played wheels wait for that window.", titles)

        buttons = self.ttk.Frame(fold.body)
        buttons.pack(anchor="w", pady=(6, 2))
        self.ttk.Button(buttons, text="Save settings", style="Main.TButton",
                        command=self._save_system_override).pack(side="left")
        self.ttk.Button(buttons, text="Undo typing", command=self._ovr_undo).pack(side="left", padx=(6, 0))
        self.ttk.Button(buttons, text="Clear all settings…", command=self._clear_system_override).pack(
            side="left", padx=(6, 0))

        self._ovr_filling = False
        for var in self._ovr_fields().values():
            var.trace_add("write", lambda *_a: self._ovr_show_state())
        self._ovr_title_var.trace_add("write", lambda *_a: self._ovr_title_typed())
        self._ovr_system_var.trace_add("write", lambda *_a: self._on_ovr_system_change())
        self._ovr_show_state()

    def _build_system_folders(self, parent) -> None:
        # Two parts of `organize`: the wheels HyperSpin's "Sort by …" opens
        # (Databases/<system>/Genre and so on), and a folder for each game where
        # the system needs one, which `organize --undo` takes back.
        fold = self._organize_fold = Fold(
            self, parent, "Folders and sort wheels",
            hint="A folder for each game, and wheels by genre, year, letter, and maker.")
        fold.frame.pack(fill="x")
        self._organize_system_var = self._ovr_system_var
        self._responsive_label(
            fold.body,
            text="Some systems need a folder for each game, such as PlayStation 3, or PlayStation 2 with several discs.",
        ).pack(fill="x")
        row = self.ttk.Frame(fold.body)
        row.pack(anchor="w", pady=(4, 8))
        self.ttk.Button(row, text="Move each game into its own folder",
                        command=self._run_restructure).pack(side="left")
        self.ttk.Button(row, text="Undo the last move", command=self._run_organize_undo).pack(
            side="left", padx=(6, 0))
        self._responsive_label(
            fold.body,
            text="Sort wheels let HyperSpin show the games by genre, year, letter, or maker. No ROM is moved.",
        ).pack(fill="x")
        row = self.ttk.Frame(fold.body)
        row.pack(anchor="w", pady=(4, 2))
        self.ttk.Button(row, text="Build sort wheels", command=self._run_organize).pack(side="left")
        self._organize_overwrite_sort_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Replace the ones it has",
                             variable=self._organize_overwrite_sort_var).pack(side="left", padx=(10, 0))

    def _build_boot_intros(self, parent) -> None:
        fold = self._boot_intros_fold = Fold(
            self, parent, "Console start-up logos", on_open=self._refresh_boot_intros_list,
            hint="The logo a console shows when it is switched on, such as on a PlayStation.")
        fold.frame.pack(fill="x")
        self._help_text(
            fold.body,
            text="The emulators here can play a console's own start-up logo (Game Boy, PlayStation, Dreamcast…) before each game. Under the list are the ones that can't yet, such as one without the boot ROM or BIOS it needs. Close the emulators first.",
        ).pack(fill="x")
        table = self._boot_intros_table = Table(self, fold.body, (
            ("name", "Emulator", 210, True), ("consoles", "Consoles", 200, True),
            ("logo", "Logo now", 110), ("games", "Games set apart", 130),
        ), height=8, selectmode="extended", empty="Reading the emulators' settings…")
        table.frame.pack(fill="x", pady=(0, 4))
        self._boot_intros_tree = table.tree
        self._boot_intros_names: dict[str, str] = {}
        self._boot_intros_note = self._responsive_label(fold.body, text="")
        self._boot_intros_note.configure(style="Dim.TLabel")
        self._boot_intros_note.pack(fill="x", pady=(0, 4))
        self._boot_intros_games_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            fold.body, text="Also change the games that have their own setting",
            variable=self._boot_intros_games_var,
        ).pack(anchor="w", pady=(0, 4))
        buttons = self.ttk.Frame(fold.body)
        buttons.pack(anchor="w", pady=(0, 2))
        for i, (text, on, selected) in enumerate((
                ("Turn on", True, True), ("Turn off", False, True),
                ("Turn all on", True, False), ("Turn all off", False, False))):
            self.ttk.Button(
                buttons, text=text, command=lambda o=on, s=selected: self._boot_intros_set(o, selected=s),
            ).pack(side="left", padx=(14 if i == 2 else 6 if i else 0, 0))

    # ── the system picked in the table ────────────────────────────────────────

    def _systems_shown(self) -> None:
        """Read again what other pages and programs change. What isn't saved stays."""
        self._mm_read()
        self._ws_refresh()
        if not self._ovr_edited():
            self._load_system_override()
        if self._boot_intros_shown_for is not None:     # its fold was opened before
            self._refresh_boot_intros_list()

    def _systems_row_picked(self) -> None:
        """Name the buttons for the picked rows, and work with a picked system once
        the arrow keys rest on it."""
        picked = self._mm_picked()
        on_menu = [name for name in picked if self._mm_entry(name) is not None]
        hidden = bool(on_menu) and not self._mm_visible(self._mm_entry(on_menu[0]))
        self._mm_hide_btn.configure(text="Show" if hidden else "Hide")
        self._mm_on_menu_btn.configure(text="Put on menu" if picked and not on_menu else "Take off menu")
        if self._systems_pick_job is not None:
            self.root.after_cancel(self._systems_pick_job)
            self._systems_pick_job = None
        if len(picked) == 1 and picked[0].lower() != self._ovr_system_var.get().lower():
            self._systems_pick_job = self.root.after(300, self._use_picked_system, picked[0])

    def _use_picked_system(self, name: str) -> None:
        self._systems_pick_job = None
        known = {system.lower(): system for system in getattr(self, "_system_scan", ((), ()))[0]}
        if name.lower() in known:
            self._current_system_var.set(known[name.lower()])
            self._push_current_system()
        else:       # a menu entry with no folders, such as Search: only this page can use it
            self._ovr_system_var.set(name)

    def _follow_sidebar_system(self) -> None:
        """Pick the sidebar's system in the table too."""
        if self._systems_pick_job is not None:
            self.root.after_cancel(self._systems_pick_job)
            self._systems_pick_job = None
        system = self._ovr_system_var.get()
        if [name.lower() for name in self._mm_picked()] != [system.lower()]:
            self._mm_pick_rows([system])

    def _mm_picked(self) -> "list[str]":
        """The systems of the picked rows, from the top."""
        picked = set(self._mm_tree.selection())
        return [name for iid, name in self._mm_shown.items() if iid in picked]

    def _mm_pick_rows(self, names, *, see: bool = True) -> None:
        wanted = {name.lower() for name in names}
        rows = [iid for iid, name in self._mm_shown.items() if name.lower() in wanted]
        self._mm_tree.selection_set(rows)
        if rows:
            self._mm_tree.focus(rows[0])
            if see:
                self._mm_tree.see(rows[0])

    def _mm_pick_all(self) -> None:
        self._mm_tree.selection_set([iid for iid in self._mm_shown if iid.isdigit()])

    # ── where wheels start ────────────────────────────────────────────────────
    # Read with spindoctor.wheel_start.overview, the reader of the CLI's listing,
    # and changed with `spindoctor wheel-start`.

    @staticmethod
    def _ws_read(cfg) -> "tuple[list, str]":
        """Where each main-menu wheel starts, or why that can't be read. Safe off the Tk thread."""
        from . import wheel_start as _ws

        if not cfg.hyperspin_dir:
            return [], "Set the HyperSpin folder in Setup first."
        try:
            return _ws.overview(cfg), ""
        except Exception as exc:  # noqa: BLE001 — shown beside the table
            return [], f"Can't read the main menu: {exc}"

    def _ws_refresh(self, found=None) -> None:
        """Show where each main-menu wheel starts.

        *found* is what :meth:`_ws_read` returned; without it, it is read off
        the Tk thread and shown when it is there.
        """
        self._ws_reads = read = getattr(self, "_ws_reads", 0) + 1
        if found is None:
            def show(result) -> None:
                if self._ws_reads == read:  # else a newer one is shown or on its way
                    self._ws_refresh(result)

            self._run_background(lambda: self._ws_read(load_config()), show,
                                 lambda exc: show(([], f"Can't read the main menu: {exc}")))
            return
        self._ws_rows, self._ws_problem = found
        if self._ws_rows:
            modes = {row.name.lower(): row.mode for row in self._ws_rows}
            self._ws_pending = {key: mode for key, mode in self._ws_pending.items()
                                if modes.get(key, mode) != mode}
        self._mm_repopulate_tree()

    def _ws_choose(self, mode: str) -> None:
        """Have the picked wheels start on *mode*, once the changes are saved."""
        picked = self._mm_picked()
        if not picked:
            self._flash_validation("Pick one or more systems in the list first.")
            return
        rows = {row.name.lower(): row for row in self._ws_rows}
        left = []
        for name in picked:
            row = rows.get(name.lower())
            if row is None or row.path is None:
                left.append(name)
            elif row.mode == mode:
                self._ws_pending.pop(name.lower(), None)
            else:
                self._ws_pending[name.lower()] = mode
        self._mm_repopulate_tree()
        if left:
            self._flash_validation(
                f"Where {_listed(left)} {'starts' if len(left) == 1 else 'start'} can't be set: it has to be on "
                "the menu, with a settings file in HyperSpin's Settings folder.")

    def _ws_steps(self) -> "list[tuple[str, list[str]]]":
        """Each start that isn't saved yet, with the wheels that get it."""
        names = {row.name.lower(): row.name for row in self._ws_rows}
        found = []
        for mode, _label in self._WHEEL_START_CHOICES:
            wheels = [names[key] for key, wanted in self._ws_pending.items() if wanted == mode and key in names]
            if wheels:
                found.append((mode, wheels))
        return found

    def _ws_save(self) -> None:
        """Run `spindoctor wheel-start --set` for every start that isn't saved yet."""
        steps = self._ws_steps()
        applied = self._global_apply_var.get()

        def done(worked: int) -> None:
            if applied:
                for mode, wheels in steps[:worked]:
                    for name in wheels:
                        if self._ws_pending.get(name.lower()) == mode:
                            del self._ws_pending[name.lower()]
            self._ws_refresh()

        self._run_steps([
            (_listed(wheels), ["wheel-start", *(part for name in wheels for part in ("-s", name)), "--set", mode]
             + (["--apply"] if applied else [])) for mode, wheels in steps], "Where the wheels start is done.", after=done)

    # ── settings of one system ────────────────────────────────────────────────

    def _ovr_fields(self) -> "dict[str, tk_mod.StringVar]":  # noqa: F821
        """Each ``config system set`` option the settings fill in."""
        return {
            "--screenscraper-id": self._ovr_ss_id_var,
            "--thegamesdb-id": self._ovr_tgdb_id_var,
            "--rom-extensions": self._ovr_exts_var,
            "--layout": self._ovr_layout_var,
            "--emulator": self._ovr_emulator_var,
            "--rom-path": self._ovr_rom_path_var,
            "--launchbox-platform": self._ovr_launchbox_var,
            "--libretro-system": self._ovr_libretro_var,
        }

    def _ovr_values(self) -> "dict[str, str]":
        layouts = {name: layout for layout, name in self._LAYOUT_NAMES}
        values = {option: var.get().strip() for option, var in self._ovr_fields().items()}
        values["--layout"] = layouts.get(values["--layout"], values["--layout"])
        return values

    def _ovr_show(self, values: "dict[str, str]") -> None:
        """Put *values* (option: value) in their boxes."""
        layouts = dict(self._LAYOUT_NAMES)
        fields = self._ovr_fields()
        self._ovr_filling = True
        try:
            for option, value in values.items():
                fields[option].set(layouts.get(value, value) if option == "--layout" else value)
        finally:
            self._ovr_filling = False
        self._ovr_show_state()

    def _ovr_edited(self) -> "dict[str, str]":
        """The values that differ from what the boxes were filled with."""
        _system, filled = self._ovr_loaded
        return {option: value for option, value in self._ovr_values().items()
                if value != filled.get(option, "")}

    def _ovr_unsaved(self) -> "list[str]":
        """The systems with settings that aren't saved yet."""
        systems = set(self._ovr_drafts)
        if self._ovr_loaded[0] and self._ovr_edited():
            systems.add(self._ovr_loaded[0])
        return sorted(systems, key=str.lower)

    def _ovr_show_state(self) -> None:
        if self._ovr_filling:
            return
        system = self._ovr_loaded[0]
        self._ovr_fold.set_title(f"Settings for {system}" if system else "Settings")
        self._organize_title()
        unsaved = self._ovr_unsaved()
        if unsaved or self._ovr_title_edits:
            parts = ([f"the settings of {_listed(unsaved)}"] if unsaved else []) + (
                [f"the window title of {_listed(sorted(self._ovr_title_edits))}"] if self._ovr_title_edits else [])
            self._ovr_fold.set_hint(f"Not saved yet: {_listed(parts)}.", attention=True)
        else:
            self._ovr_fold.set_hint("Emulator, ROM folder, file types, folder layout, and names for downloads.")

    def _organize_title(self) -> None:
        fold, system = getattr(self, "_organize_fold", None), self._ovr_loaded[0]
        if fold is not None:
            fold.set_title(f"Folders and sort wheels for {system}" if system else "Folders and sort wheels")

    def _on_ovr_system_change(self) -> None:
        """Fill the settings for the newly picked system, so Save can't write another
        system's values to it. What was typed for the last one is kept for it."""
        sys_ = self._ovr_system_var.get().strip()
        if sys_.endswith(_NOT_IN_WHEEL_SUFFIX):
            sys_ = sys_[:-len(_NOT_IN_WHEEL_SUFFIX)]
        previous = self._ovr_loaded[0]
        if not sys_ or sys_ == previous:
            return
        edited = self._ovr_edited()
        if previous and edited:
            self._ovr_drafts[previous] = edited
            self._flash_status(f"What you typed for {previous} isn't saved. It is kept until you pick {previous} "
                               "again.", revert_after_ms=15000)
        self._load_system_override()

    def _load_system_override(self) -> None:
        """Fill the settings with what is saved for the picked system, and with
        what was typed for it before."""
        sys_ = self._ovr_system_var.get().strip()
        if sys_.endswith(_NOT_IN_WHEEL_SUFFIX):
            sys_ = sys_[:-len(_NOT_IN_WHEEL_SUFFIX)]
        if not sys_:
            return
        try:
            from .config import get_system_overrides, reset_override_cache
            reset_override_cache()  # force re-read from disk
            current = get_system_overrides().get(sys_, {})
        except Exception as exc:  # noqa: BLE001
            self._report_action_error(
                "override load", "Could not load overrides", str(exc),
            )
            current = {}

        def text(key: str) -> str:
            value = current.get(key)
            if isinstance(value, (list, tuple)):
                return "; ".join(str(part) for part in value)
            return "" if value is None else str(value)

        self._ovr_loaded = (sys_, {})
        self._ovr_show({
            "--screenscraper-id": text("screenscraper_id"),
            "--thegamesdb-id": text("thegamesdb_id"),
            "--rom-extensions": ",".join(e.lstrip(".") for e in current.get("rom_extensions") or []),
            "--layout": text("layout"),
            "--emulator": text("emulator"),
            "--rom-path": text("rom_path"),
            "--launchbox-platform": text("launchbox_platform"),
            "--libretro-system": text("libretro_system"),
        })
        self._ovr_loaded = (sys_, self._ovr_values())
        self._ovr_show(self._ovr_drafts.pop(sys_, {}))
        self._ovr_read_titles(sys_)

    def _ovr_read_titles(self, system: str) -> None:
        """Offer the emulators *system* uses, each with its window title."""
        def read():
            from .rocketlauncher import EMULATOR_WINDOW_TITLES

            cfg = load_config()
            setup = PcSetup(system, cfg)
            used = [setup.emulator(""), *(emulator for emulator, _system in setup.overrides.values()),
                    (cfg.system_overrides.get(system) or {}).get("emulator") or ""]
            return ([name for name in dict.fromkeys(used) if name],
                    {**EMULATOR_WINDOW_TITLES, **cfg.emulator_window_titles}, set(cfg.emulator_window_titles))

        def show(found) -> None:
            if self._ovr_loaded[0] != system:
                return
            emulators, self._ovr_titles, self._ovr_own_titles = found
            self._ovr_title_combo["values"] = emulators
            if self._ovr_title_emulator_var.get() not in emulators:
                self._ovr_title_emulator_var.set(emulators[0] if emulators else "")
            self._ovr_show_title()

        self._run_background(read, show, lambda _exc: show(([], {}, set())))

    def _ovr_show_title(self) -> None:
        emulator = self._ovr_title_emulator_var.get()
        self._ovr_title_entry.configure(state="normal" if emulator else "disabled")
        self._ovr_title_var.set(self._ovr_title_edits.get(emulator, self._ovr_titles.get(emulator, "")))

    def _ovr_title_typed(self) -> None:
        emulator, title = self._ovr_title_emulator_var.get(), self._ovr_title_var.get().strip()
        if emulator and title != self._ovr_titles.get(emulator, ""):
            self._ovr_title_edits[emulator] = title
        else:
            self._ovr_title_edits.pop(emulator, None)
        self._ovr_show_state()

    def _ovr_browse_roms(self) -> None:
        folder = self._ovr_rom_path_var.get().strip()
        path = self.filedialog.askdirectory(
            title="Pick the ROM folder", initialdir=folder if folder and Path(folder).is_dir() else load_config().roms_dir)
        if path:
            self._ovr_rom_path_var.set(str(Path(path)))

    def _ovr_undo(self) -> None:
        """Put back what is saved for the picked system."""
        if not self._ovr_edited() and not self._ovr_title_edits:
            self._flash_status("Nothing was typed that isn't saved.")
            return
        self._ovr_title_edits.clear()
        self._load_system_override()

    def _save_system_override(self) -> None:
        """Run `config system set` with what was changed for the picked system, then
        `emulator-title` for its emulators' window titles.

        Only the fields that differ from what the boxes were filled with are
        sent: one left alone may have been changed by a command since. A
        field that was blanked is sent blank, which removes that setting.
        """
        sys_ = self._ovr_system_var.get().strip()
        if not sys_:
            self._flash_validation("Pick a system in the list first.")
            return
        edited = self._ovr_edited()
        for option, name in (("--screenscraper-id", "ScreenScraper"), ("--thegamesdb-id", "TheGamesDB")):
            value = edited.get(option)
            if value:
                try:
                    int(value)
                except ValueError:
                    self._flash_validation(f"The {name} number has to be a whole number, not {value!r}.")
                    return
        titles = dict(self._ovr_title_edits)
        if not edited and not titles:
            self._flash_validation("Nothing to save: no field was changed.")
            return
        saved = self._ovr_values()
        options = []
        for option, value in edited.items():
            several = option in ("--launchbox-platform", "--libretro-system")
            for part in ([name.strip() for name in value.split(";") if name.strip()] if several else []) or [value]:
                options += [option, part]
        steps = [(sys_, _with_names(["config", "system", "set"], [sys_], options))] if edited else []
        for emulator, title in titles.items():
            if title:
                steps.append((emulator, _with_names(["emulator-title", "set"], [emulator, title])))
            elif emulator in self._ovr_own_titles:
                steps.append((emulator, _with_names(["emulator-title", "remove"], [emulator])))
        if not steps:       # a built-in title was blanked: there is nothing of yours to remove
            self._ovr_title_edits.clear()
            self._ovr_show_title()
            self._flash_validation(f"SpinDoctor's own title for {_listed(sorted(titles))} can't be removed. "
                                   "Type another one to use that.")
            return

        def done(worked: int) -> None:
            if edited and worked and self._ovr_loaded[0] == sys_:
                self._ovr_loaded = (sys_, saved)
            elif edited and worked:
                self._ovr_drafts.pop(sys_, None)
            if titles and worked == len(steps):
                for emulator, title in titles.items():
                    if self._ovr_title_edits.get(emulator) == title:
                        del self._ovr_title_edits[emulator]
                self._ovr_read_titles(self._ovr_loaded[0])
            self._ovr_show_state()

        self._run_steps(steps, f"The settings for {sys_} are done.", after=done)

    def _clear_system_override(self) -> None:
        """Run `config system clear` for the picked system."""
        sys_ = self._ovr_loaded[0]
        if not sys_:
            self._flash_validation("Pick a system in the list first.")
            return
        if not any(self._ovr_loaded[1].values()):
            self._flash_validation(f"No settings are saved for {sys_}, so there is nothing to clear.")
            return
        if not self.messagebox.askyesno(
            "Clear all settings?",
            f"Remove every setting saved for {sys_}: its emulator, ROM folder, file types, folder layout, numbers, "
            "and names at LaunchBox and libretro? The standard ones are used again. "
            "The window titles of its emulators stay.\n\n"
            "This happens right away, even with Apply changes off.",
        ):
            return

        def done(rc: int) -> None:
            if rc != 0:
                return
            self._ovr_drafts.pop(sys_, None)
            if self._ovr_loaded[0] == sys_:
                self._load_system_override()

        self._run_cli("spindoctor", _with_names(["config", "system", "clear"], [sys_]), on_complete=done)

    # ── folders and sort wheels ───────────────────────────────────────────────

    def _run_organize(self) -> None:
        sys_ = self._organize_system_var.get().strip()
        if not sys_:
            self._flash_validation("Pick a system in the list first.")
            return
        # Sort wheels wait for Apply changes too: they used to be written with
        # it off, under a banner saying that nothing was written.
        self._run_cli("spindoctor", _with_names(
            ["organize"], [sys_], ["--overwrite-sort"] * bool(self._organize_overwrite_sort_var.get())
            + ["--apply"] * bool(self._global_apply_var.get())))

    def _run_restructure(self) -> None:
        sys_ = self._organize_system_var.get().strip()
        if not sys_:
            self._flash_validation("Pick a system in the list first.")
            return
        args = ["--no-sort", "--restructure"]
        if self._global_apply_var.get():
            if not self.messagebox.askyesno(
                "Move ROM files?",
                f"This moves the ROM files of '{sys_}' into a folder for each game. "
                "Undo the last move puts them back.\n\nContinue?",
            ):
                return
            args.append("--apply")
        self._run_cli("spindoctor", _with_names(["organize"], [sys_], args))

    def _run_organize_undo(self) -> None:
        sys_ = self._organize_system_var.get().strip()
        if not sys_:
            self._flash_validation("Pick the system whose ROMs were moved.")
            return
        if not self.messagebox.askyesno(
            "Undo the last move?",
            f"Move the ROM files of '{sys_}' back to where they were before they were last put into folders?\n\n"
            "This happens right away, even with Apply changes off: undo has no preview.",
        ):
            return
        self._run_cli("spindoctor", _with_names(["organize"], [sys_], ["--undo"]))

    # ── console start-up logos ────────────────────────────────────────────────

    def _refresh_boot_intros_list(self) -> None:
        from .boot_intros import survey

        cfg = load_config()
        self._boot_intros_shown_for = (cfg.rocketlauncher_dir, cfg.emulators_dir)
        request = self._boot_intros_request = getattr(self, "_boot_intros_request", 0) + 1
        table, note = self._boot_intros_table, self._boot_intros_note

        def done(found):
            if request != self._boot_intros_request:
                return
            picked = {self._boot_intros_names.get(iid) for iid in table.tree.selection()}
            if isinstance(found, Exception):  # a broken settings file must not break the page
                self._boot_intros_names = {}
                table.fill([])
                table.set_empty(f"Could not read emulator settings: {found}")
                note.configure(text="")
                return
            # What can be switched now. A logo that is on without its file counts:
            # turning it off is what lets those games start again.
            shown = [t for t in found.targets if t.switchable or (not t.problem and t.state is not False)]
            rows, apart = [], []
            # The label is what 'boot-intros on/off' picks this row alone by.
            self._boot_intros_names = {str(i): t.label for i, t in enumerate(shown)}
            for i, t in enumerate(shown):
                logo = {True: "On", False: "Off", None: "Mixed"}[t.state]
                if t.waits_for:
                    logo += ", file missing"
                off, on = t.games_off_on()
                rows.append((str(i), (t.label, t.setting.consoles, logo, ", ".join(
                    f"{len(paths)} {state}" for paths, state in ((on, "on"), (off, "off")) if paths))))
                own, state = (off, "off") if t.state else (on, "on")
                if own:
                    names = [path.stem for path in own[:5]] + ([f"{len(own) - 5} more"] if len(own) > 5 else [])
                    apart.append(f"{t.label}: {_listed(names)} {'has' if len(own) == 1 else 'have'} the logo {state}, "
                                 "set for the game itself.")
            table.fill(rows)
            table.set_empty("No emulator here can turn its start-up logo on and off.")
            table.tree.selection_set([iid for iid, label in self._boot_intros_names.items() if label in picked])
            waiting = [f"{t.label}: {t.waits_for}." for t in found.targets if t.waits_for]
            note.configure(text="\n".join(
                apart + (["Can't turn the logo on yet. " + " ".join(waiting)] if waiting else [])))

        self._run_background(lambda: survey(cfg), done, done)

    def _boot_intros_set(self, turn_on: bool, *, selected: bool) -> None:
        args = ["boot-intros", "on" if turn_on else "off"]
        rows = self._boot_intros_tree.selection() if selected else list(self._boot_intros_names)
        names = [self._boot_intros_names[i] for i in rows if i in self._boot_intros_names]
        if not names:
            self._flash_validation("Pick one or more emulators in the list first." if selected
                                   else "No emulator here can turn its start-up logo on and off.")
            return
        # "All" means the rows listed, never an emulator still missing its file.
        args += names
        if self._boot_intros_games_var.get():
            args.append("--game-files")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda _rc: self._refresh_boot_intros_list(),
        )

    # ── new system ────────────────────────────────────────────────────────────

    def _open_new_system(self) -> None:
        """The window that adds a system, and then says what is left to do."""
        win = getattr(self, "_new_system_win", None)
        if win is not None and win.winfo_exists():
            win.lift()
            win.focus_force()
            return
        win = self._new_system_win = self.tk.Toplevel(self.root)
        win.title("New system")
        win.transient(self.root)
        self._fit_geometry(win, 620, 440)
        buttons = self.ttk.Frame(win, padding=(12, 8))
        buttons.pack(side="bottom", fill="x")
        body = self.ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)

        row = self.ttk.Frame(body)
        row.pack(fill="x")
        self.ttk.Label(row, text="System name").pack(side="left")
        self._systems_name_var = self.tk.StringVar(master=win)
        name = self.ttk.Entry(row, textvariable=self._systems_name_var)
        name.pack(side="left", fill="x", expand=True, padx=(8, 0))
        name.bind("<Return>", lambda _e: self._run_add_system())
        name.focus_set()
        self._responsive_label(
            body, text="Use the name HyperSpin artwork packs use, such as Sega Saturn or PC Games.",
        ).pack(fill="x", pady=(2, 8))

        self._new_system_pc_var = self.tk.BooleanVar(master=win, value=False)
        self._add_pc_overwrite_var = self.tk.BooleanVar(master=win, value=False)
        overwrite = self.ttk.Checkbutton(
            body, text="Set the program again in the launch files it has, after a backup",
            variable=self._add_pc_overwrite_var)

        def kind() -> None:
            overwrite.configure(state="normal" if self._new_system_pc_var.get() else "disabled")

        for text, pc in (("Games that an emulator plays (ROMs)", False), ("PC games and programs", True)):
            self.ttk.Radiobutton(body, text=text, variable=self._new_system_pc_var, value=pc,
                                 command=kind).pack(anchor="w")
        self._systems_sys_media_var = self.tk.BooleanVar(master=win, value=True)
        self.ttk.Checkbutton(body, text="Download the system's artwork",
                             variable=self._systems_sys_media_var).pack(anchor="w", pady=(8, 0))
        self._systems_game_media_var = self.tk.BooleanVar(master=win, value=True)
        self.ttk.Checkbutton(body, text="Download artwork for its games",
                             variable=self._systems_game_media_var).pack(anchor="w")
        overwrite.pack(anchor="w")
        kind()
        self._new_system_note = self._responsive_label(body, text="")
        self._new_system_note.pack(fill="x", pady=(10, 0))

        self.ttk.Button(buttons, text="Add system", style="Main.TButton",
                        command=self._run_add_system).pack(side="left")
        self.ttk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        self._new_system_next = self.ttk.Button(
            buttons, text="Open Metadata & Media", command=lambda: self._select_page("Metadata & Media"))

    def _run_add_system(self) -> None:
        name, pc = self._systems_name_var.get().strip(), self._new_system_pc_var.get()
        if not name:
            self._flash_validation("Type a system name first, such as Sega Saturn or PC Games.")
            self._new_system_note.configure(text="Type a system name first.", style="Warn.TLabel")
            return
        args = []
        if not self._systems_sys_media_var.get():
            args.append("--no-system-media")
        if not self._systems_game_media_var.get():
            args.append("--no-game-media")
        if pc:
            # The title review asks about each game on stdin, which a window
            # hasn't got: take the titles it proposes.
            args.append("--no-interactive")
            if self._add_pc_overwrite_var.get():
                args.append("--overwrite-pclauncher")
        applied = bool(self._global_apply_var.get())
        if applied:
            args.append("--apply")
        note, following = self._new_system_note, self._new_system_next

        def done(rc: int) -> None:
            if not note.winfo_exists():
                return
            text, state = self._new_system_outcome(name, pc, applied, rc)
            note.configure(text=text, style=state)
            if applied and rc == 0 and not pc and not following.winfo_manager():
                following.pack(side="left", padx=(6, 0))

        note.configure(text=f"Adding {name}…" if applied else f"Looking at what adding {name} would do…",
                       style="Dim.TLabel")
        if self._run_cli("spindoctor", _with_names(["add-pc-system" if pc else "add-system"], [name], args),
                         on_complete=done) is False:
            note.configure(text="Another command is still running. Try again when it is done.", style="Warn.TLabel")

    @staticmethod
    def _new_system_outcome(name: str, pc: bool, applied: bool, rc: int) -> "tuple[str, str]":
        """What the New system window says once the command is done, and its style."""
        if rc != 0:
            return f"Adding {name} didn't work, or not all of it. Output says what went wrong.", "Bad.TLabel"
        if not applied:
            return ("This was a preview: nothing was added. Output shows what would happen. To add it, turn on Apply "
                    "changes in the main window, then press Add system again."), "Warn.TLabel"
        folder = Path(load_config().roms_dir or "ROMs") / name
        if pc:
            return (f"{name} was added. Next:\n"
                    f"1. Put each new game in a folder of its own in {folder}.\n"
                    "2. On Games, pick the system, then press Scan for new and missing games.\n"
                    "3. If a game starts the wrong program, pick it on Games, then press Change how it starts."
                    ), "Ok.TLabel"
        return (f"{name} was added. Next:\n"
                f"1. Put its ROMs in {folder}.\n"
                "2. On Metadata & Media, check New ROMs, then press Get what's missing to put them on the wheel.\n"
                "3. On Migration, press Update RocketLauncher INIs, so RocketLauncher can start them.\n"
                "4. Start one on Test games."), "Ok.TLabel"

    def _database_summary(self, system: str, databases_dir):
        from .database import find_database

        path = Path(databases_dir) / system / f"{system}.xml"
        if not path.is_file():
            path = find_database(system, Path(databases_dir)) or path
        try:
            stat = path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        cache = getattr(self, "_database_summaries", {})
        self._database_summaries = cache
        cached = cache.get(path)
        if signature is not None and cached is not None:
            if cached[0] == signature and cached[1] is load_database:
                return cached[2]
        db = load_database(system, databases_dir)
        games = db.games()
        names = tuple(sorted(games))
        genres = tuple(sorted(
            {genre.strip() for g in games.values() if (genre := getattr(g, "genre", "")) and genre.strip()},
            key=str.lower,
        ))
        entries = tuple(
            (g.name, g.description) for g in db.iter_xml_order()
        ) if hasattr(db, "iter_xml_order") else ()
        summary = (names, genres, entries)
        if signature is not None:
            if len(cache) >= 16:
                cache.pop(next(iter(cache)), None)
            cache[path] = (signature, load_database, summary)
        return summary

    def _load_games_for_system(self, system: str) -> list:
        # A section's own <<ComboboxSelected>> refresher can run before the
        # binding that strips "(Not in wheel)" from its var.
        if system.endswith(_NOT_IN_WHEEL_SUFFIX):
            system = system[:-len(_NOT_IN_WHEEL_SUFFIX)]
        try:
            cfg = load_config()
            return list(self._database_summary(system, cfg.databases_dir)[0])
        except Exception as exc:  # noqa: BLE001
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "_load_games_for_system(%r): %s", system, exc,
            )
            return []

    # ── Game Wheel Manager handlers ──────────────────────────────────────────

    def _gwm_on_system_change(self) -> None:
        """Clear loaded game data when the sidebar system changes.

        An unsaved order is kept aside and comes back with its system.
        """
        if self._gwm_dirty and self._gwm_loaded_system:
            self._gwm_drafts[self._gwm_loaded_system] = self._gwm_data
            self._set_status(
                f"The unsaved game order for {self._gwm_loaded_system} is kept "
                "until you pick that system again."
            )
        self._gwm_dirty = False
        self._gwm_data = []
        self._gwm_loaded_system = ""
        self._gwm_autoload_system = ""
        self._gwm_reads = getattr(self, "_gwm_reads", 0) + 1       # one on its way is for the last system
        self._gwm_find_var.set("")
        self._gwm_repopulate_tree(())

    def _games_shown(self) -> None:
        """Start on the game last picked on any page, and show what changed on the disk."""
        system = self._gwm_system_var.get().strip()
        if not system or self._gwm_loaded_system != system:
            return
        last = self._last_game(system)
        if (last and self._gwm_picked() != [last] and not self._gwm_names_typed()
                and any(entry["name"] == last for entry in self._gwm_data)):
            self._gwm_repopulate_tree((last,))
            self._gwm_see_picked()
        self._run_background(
            lambda: self._read_games(system), lambda rows: self._show_game_rows(system, rows), lambda _exc: None)
        self._pc_refresh()

    def _read_games(self, system: str) -> "list[dict]":
        """*system*'s games in the order of its database. Safe off the Tk thread."""
        return [{"name": name, "description": desc}
                for name, desc in self._database_summary(system, load_config().databases_dir)[2]]

    def _gwm_load(self) -> None:
        system = self._gwm_system_var.get().strip()
        if not system:
            self._set_status("Select a system first.")
            return
        if self._gwm_dirty and self._gwm_loaded_system == system:
            if not self.messagebox.askyesno(
                "Discard unsaved order?",
                f"The game order for {system} has changes that are not saved yet.\n\n"
                "Reload it from the database and lose them?",
            ):
                return
        elif system in self._gwm_drafts:
            self._gwm_show(system, self._gwm_drafts.pop(system), dirty=True)
            self._set_status(f"Back to your unsaved game order for {system}. Click Save order to write it.")
            return
        self._gwm_reads = read = getattr(self, "_gwm_reads", 0) + 1
        self._gwm_table.set_empty(f"Reading the games of {system}…")

        def show(rows) -> None:
            if self._gwm_reads == read:     # else another system was picked, or it is read again
                self._gwm_show(system, rows)
                self._set_status(f"Loaded {len(rows)} games from {system}.")

        def failed(exc) -> None:
            if self._gwm_reads == read:
                self._gwm_table.set_empty(f"The games of {system} can't be read: {exc}")
                self._report_action_error("gwm load", "Load failed", str(exc))

        self._run_background(lambda: self._read_games(system), show, failed)

    def _gwm_show(self, system: str, rows: "list[dict]", *, dirty: bool = False) -> None:
        """Show *rows* as the games of *system*, starting on the game picked last."""
        picked = self._gwm_picked() if self._gwm_loaded_system == system else []
        self._gwm_data, self._gwm_loaded_system, self._gwm_dirty = rows, system, dirty
        names = [entry["name"] for entry in rows]
        last = self._last_game(system)
        picked = [name for name in picked if name in names] or ([last] if last in names else [])
        if not picked and names:
            picked = names[:1]
            self._gwm_first_row = (system, names[0])    # nobody picked it
        self._gwm_table.set_empty(f"{system} has no games yet. New ROMs on Metadata & Media adds them.")
        self._gwm_repopulate_tree(picked)
        self._gwm_see_picked()

    def _gwm_repopulate_tree(self, picked=None) -> None:
        """Show the games that match Find, with the games *picked* (default: the
        ones picked now) picked."""
        picked = set(self._gwm_picked() if picked is None else picked)
        find = self._gwm_find_var.get().strip().lower()
        shown = [(str(i), (i, entry["description"], entry["name"])) for i, entry in enumerate(self._gwm_data, 1)
                 if not find or find in entry["name"].lower() or find in (entry["description"] or "").lower()]
        self._gwm_table.fill(shown)
        rows = [iid for iid, (_i, _title, name) in shown if name in picked]
        self._gwm_tree.selection_set(rows)
        if rows:
            self._gwm_tree.focus(rows[0])
        self._gwm_show_count(len(shown) if find else None)
        self._gwm_pick_game()

    def _gwm_show_count(self, found: Optional[int] = None) -> None:
        count = len(self._gwm_data)
        text = f"{count:,} game{'s' if count != 1 else ''}" if self._gwm_loaded_system else ""
        if found is not None and text:
            text = f"{found:,} of {text}"
        if self._gwm_dirty:
            text += ", order not saved"
        self._gwm_count_label.configure(text=text, style="Warn.TLabel" if self._gwm_dirty else "Dim.TLabel")

    def _gwm_find_soon(self) -> None:
        if self._gwm_find_job is not None:
            self.root.after_cancel(self._gwm_find_job)
        self._gwm_find_job = self.root.after(200, self._gwm_find_now)

    def _gwm_find_now(self) -> None:
        if self._gwm_find_job is not None:
            self.root.after_cancel(self._gwm_find_job)
        self._gwm_find_job = None
        self._gwm_repopulate_tree()

    def _gwm_find_first(self) -> None:
        """Enter in Find: pick the first game it found."""
        self._gwm_find_now()
        rows = self._gwm_tree.get_children()
        if rows:
            self._gwm_tree.selection_set(rows[0])
            self._gwm_tree.focus(rows[0])
            self._gwm_tree.focus_set()
            self._gwm_pick_game()

    def _gwm_see_picked(self) -> None:
        rows = self._gwm_tree.selection()
        if rows:
            self._gwm_tree.see(rows[0])

    def _gwm_selected(self) -> "list[int]":
        """The 0-based positions of the picked games, from the top."""
        return sorted(int(iid) - 1 for iid in self._gwm_tree.selection())

    def _gwm_picked(self) -> "list[str]":
        """The names of the picked games, from the top."""
        return [self._gwm_data[i]["name"] for i in self._gwm_selected() if i < len(self._gwm_data)]

    def _gwm_names_typed(self) -> bool:
        """Whether the name boxes hold something else than the picked game's names."""
        return (self._rename_to_var.get(), self._rename_title_var.get()) != self._gwm_names_for

    def _gwm_pick_game(self) -> None:
        """Make the picked row the game of everything below the table.

        A name typed for the last game goes, and the status bar says so: it
        must never be given to another one.
        """
        picked, previous = self._gwm_picked(), self._rename_game_var.get()
        game = picked[0] if len(picked) == 1 else ""
        title = next((e["description"] or "" for e in self._gwm_data if e["name"] == game), "") if game else ""
        if len(picked) > 1:
            heading = f"Selected: {len(picked)} games"
        elif game:
            heading = f"Selected: {title or game}"
        else:
            heading = "No game picked"
        self._gwm_box.configure(text=heading if len(heading) <= 70 else heading[:69] + "…")
        if game == previous and (not game or self._gwm_names_typed() or self._gwm_names_for == (game, title)):
            return
        if previous and game != previous and self._gwm_names_typed():
            self._flash_status(f"The name you typed for {previous} was cleared: you picked another game.",
                               revert_after_ms=15000)
        self._rename_game_var.set(game)
        self._gwm_names_for = (game, title)
        self._rename_to_var.set(game)
        self._rename_title_var.set(title)
        for box in self._rename_boxes:
            box.configure(state="normal" if game else "disabled")
        system = self._gwm_loaded_system
        if game and getattr(self, "_gwm_first_row", None) != (system, game):
            self._gwm_first_row = None
            self._remember_game(system, game)
        self._pc_show_soon()

    def _gwm_selected_index(self) -> int:
        """The 0-based position of the picked game, or -1 unless exactly one is picked."""
        picked = self._gwm_selected()
        return picked[0] if len(picked) == 1 else -1

    def _gwm_rows_moved(self, first: int, last: int) -> None:
        """Show the games from *first* to *last* (0-based) in their new order."""
        self._gwm_dirty = True
        if self._gwm_find_var.get().strip():
            self._gwm_repopulate_tree(())
            return
        # Row ids are positions, so only the rows between the two ends change.
        for pos in range(first, last + 1):
            entry = self._gwm_data[pos]
            self._gwm_tree.item(str(pos + 1), values=(pos + 1, entry["description"], entry["name"]))
        self._gwm_show_count()

    def _gwm_move_up(self) -> None:
        self._move_wheel_row("gwm", -1)

    def _gwm_move_down(self) -> None:
        self._move_wheel_row("gwm", 1)

    def _gwm_move_to_pos(self) -> None:
        self._move_wheel_row("gwm")

    def _gwm_sort(self, key: str) -> None:
        """Sort the in-memory game list by *key* ('description' or 'name'), as `game sort` does."""
        if not self._gwm_data:
            self._set_status("Load a system's games first.")
            return
        label = "title" if key == "description" else "ROM name"
        picked = self._gwm_picked()
        self._gwm_data.sort(key=lambda entry: game_sort_key(entry["name"], entry["description"], key))
        self._gwm_dirty = True
        self._gwm_repopulate_tree(picked)
        self._set_status(f"Sorted {len(self._gwm_data)} games A→Z by {label}. Click Save order to write.")

    def _ask_remove_games(self, system: str, names: "list[str]", *, applied: bool,
                          pc: bool) -> "Optional[tuple[bool, bool]]":
        """Ask before *names* leave the wheel. Gives whether to ignore them and
        whether their launch files go too, or None for no."""
        win = self.tk.Toplevel(self.root)
        count = f"{len(names)} games" if len(names) > 1 else "this game"
        win.title("Remove from the wheel?")
        win.transient(self.root)
        self._fit_geometry(win, 520, 300 + 18 * min(len(names), 10))
        body = self.ttk.Frame(win, padding=12)
        buttons = self.ttk.Frame(win, padding=(12, 8))
        buttons.pack(side="bottom", fill="x")
        body.pack(fill="both", expand=True)
        listed = names[:10] + ([f"and {len(names) - 10} more"] if len(names) > 10 else [])
        self._responsive_label(
            body, text=f"Remove {count} from the {system} wheel?\n\n" + "\n".join(f"• {name}" for name in listed),
        ).pack(fill="x")
        self._responsive_label(
            body, text=("The ROMs and media stay on the disk, so the next sync or scan can put them back."
                        if len(names) > 1 else
                        "The ROM and its media stay on the disk, so the next sync or scan can put it back."),
        ).pack(fill="x", pady=(8, 6))
        ignore = self.tk.BooleanVar(master=win, value=False)
        self.ttk.Checkbutton(
            body, text=f"Ignore {'them' if len(names) > 1 else 'it'}, so a sync or scan leaves "
            f"{'them' if len(names) > 1 else 'it'} out", variable=ignore).pack(anchor="w")
        launch = self.tk.BooleanVar(master=win, value=False)
        if pc:
            self.ttk.Checkbutton(
                body, text="Also delete the launch file, after a backup" if len(names) == 1
                else "Also delete their launch files, after a backup", variable=launch).pack(anchor="w")
        if not applied:
            self._responsive_label(
                body, text="Apply changes is off, so this only shows what would happen.",
            ).pack(fill="x", pady=(8, 0))
        answer = []

        def yes() -> None:
            answer.append((bool(ignore.get()), bool(launch.get())))
            win.destroy()

        self.ttk.Button(buttons, text="Remove" if applied else "Show what would happen", style="Main.TButton",
                        command=yes).pack(side="right")
        cancel = self.ttk.Button(buttons, text="Cancel", command=win.destroy)
        cancel.pack(side="right", padx=(0, 6))
        cancel.focus_set()
        win.grab_set()
        self.root.wait_window(win)
        return answer[0] if answer else None

    @staticmethod
    def _in_batches(names: "list[str]", most: int = 16000) -> "list[list[str]]":
        """*names* in lists short enough for Windows' limit on a command line."""
        batches, length = [], 0
        for name in names:
            if not batches or length + len(name) + 3 > most:
                batches.append([])
                length = 0
            batches[-1].append(name)
            length += len(name) + 3
        return batches

    def _gwm_remove(self) -> None:
        names = self._gwm_picked()
        if not names:
            self._flash_validation("Pick one or more games in the list first.")
            return
        system = self._gwm_loaded_system or self._gwm_system_var.get().strip()
        applied = bool(self._global_apply_var.get())
        choice = self._ask_remove_games(system, names, applied=applied, pc=self._pc_games)
        if choice is None:
            return
        ignore, launch_files = choice
        options = (["--apply"] if applied else []) + ["--verbose"] + (
            ["--remove-pclauncher"] if launch_files else [])
        batches = self._in_batches(names)
        steps = [("games", _with_names(["game", "remove", "--system", system], batch, options)) for batch in batches]
        if ignore and applied:
            # Last: a game that couldn't be removed isn't ignored either.
            steps += [("ignored games", _with_names(["ignore", "add", "--system", system], batch)) for batch in batches]

        def done(worked: int) -> None:
            if not applied:
                if ignore and worked:
                    self._tell(f"\nWith Apply changes on, this also goes on the ignore list: {_listed(names)}\n")
                return
            gone = {name for batch in batches[:worked] for name in batch}
            if gone and self._gwm_loaded_system == system:
                self._gwm_data = [entry for entry in self._gwm_data if entry["name"] not in gone]
                self._gwm_repopulate_tree(())
            draft = self._gwm_drafts.get(system)
            if gone and draft is not None:
                self._gwm_drafts[system] = [entry for entry in draft if entry["name"] not in gone]

        self._run_steps(steps, "The games are done.", after=done)

    def _gwm_save_order(self) -> None:
        system = self._gwm_loaded_system
        if not system:
            self._set_status("Load a system's games first.")
            return
        if not self._gwm_data:
            self._set_status(f"{system} has no games.")
            return

        apply_ = self._global_apply_var.get()
        names = [entry["name"] for entry in self._gwm_data]

        if apply_ and not self.messagebox.askyesno(
            "Save game order?",
            f"Write the new game order for {system} to its XML database?\n\n"
            f"{len(names)} games will be saved in the current table order.",
        ):
            return

        # Write names to a temp file so we stay within Win7's ~32 KB
        # command-line limit even for systems with thousands of ROMs.
        tmp = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".txt", delete=False,
        )
        tmp.write("\n".join(names))
        tmp.close()
        tmp_path = tmp.name

        def _cleanup(rc: int) -> None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
            if rc != 0 or not apply_:
                return
            if (self._gwm_loaded_system == system
                    and [entry["name"] for entry in self._gwm_data] == names):
                self._gwm_dirty = False
                self._gwm_repopulate_tree()
            # Another system was picked while it was being saved.
            draft = self._gwm_drafts.get(system)
            if draft is not None and [entry["name"] for entry in draft] == names:
                del self._gwm_drafts[system]

        args = ["game", "save-order", "--system", system,
                "--order-file", tmp_path] + (["--apply"] if apply_ else [])
        if not self._run_cli("spindoctor", args, on_complete=_cleanup):
            _cleanup(1)

    def _fill_game_combo(
        self, system, combo, var, *, blank_entry=False, select_first=True,
    ) -> None:
        if combo is None:
            return
        games = self._load_games_for_system(system) if system else []
        combo["values"] = ([""] + games) if blank_entry else games
        last = self._last_game(system)
        var.set((last if last in games else games[0]) if select_first and games else "")

    # ── the game last picked ──────────────────────────────────────────────────

    def _last_game(self, system: str) -> str:
        """The game last picked for *system* on any page."""
        return getattr(self, "_last_games", {}).get(system, "")

    def _remember_game(self, system: str, game: str) -> None:
        """Let the other pages start with *game*.

        They take it when they are shown, except where no game means every
        game: there it is offered on a button (``_last_game_button``), since
        filling it in would quietly cut the next run down to one game.
        """
        if system and game and game != _UC_EVERY_GAME:
            self._last_games = getattr(self, "_last_games", {})
            self._last_games[system] = game
            self._refresh_last_game_buttons()

    def _watch_game_pickers(self) -> None:
        """Remember what is picked in every game dropdown built so far."""
        watched = self._watched_game_pickers = getattr(self, "_watched_game_pickers", set())
        for system_var, combo_attr, game_var, *_rest in _GAME_PICKERS:
            combo = getattr(self, combo_attr, None)
            if combo is None or combo_attr in watched:
                continue
            watched.add(combo_attr)
            combo.bind("<<ComboboxSelected>>", lambda _e, s=system_var, g=game_var: self._remember_game(
                getattr(self, s).get().strip(), getattr(self, g).get().strip()), add="+")

    def _take_last_game(self) -> None:
        """Show the game last picked in the dropdowns of the page being shown.

        One with something typed for its game keeps that game.
        """
        page = self._nb.select()
        for system_var, combo_attr, game_var, can_be_empty, typed in _GAME_PICKERS:
            combo = getattr(self, combo_attr, None)
            if combo is None or not can_be_empty or not str(combo).startswith(page + "."):
                continue
            game = self._last_game(getattr(self, system_var).get().strip())
            names = [str(name) for name in combo["values"]]
            # A list with an empty line offers "no game" as a choice of its own.
            if (not game or getattr(self, game_var).get() == game
                    or game not in names or "" in names
                    or any(getattr(self, name).get().strip() for name in typed)):
                continue
            getattr(self, game_var).set(game)
            combo.event_generate("<<ComboboxSelected>>")
        self._refresh_last_game_buttons()

    def _last_game_button(self, parent, combo_attr: str):
        """A "Use <game>" button for a picker where no game means every game."""
        system_var, game_var = next((s, g) for s, c, g, *_rest in _GAME_PICKERS if c == combo_attr)

        def use() -> None:
            getattr(self, game_var).set(self._last_game(getattr(self, system_var).get().strip()))
            getattr(self, combo_attr).event_generate("<<ComboboxSelected>>")
            self._refresh_last_game_buttons()

        # In a frame of its own, which keeps its place while the button is away.
        holder = self.ttk.Frame(parent)
        button = self.ttk.Button(holder, command=use)
        button._spindoctor_fills_a_box = True
        self._last_game_buttons = getattr(self, "_last_game_buttons", {})
        self._last_game_buttons[combo_attr] = (button, system_var, game_var)
        getattr(self, game_var).trace_add("write", lambda *_a: self._refresh_last_game_buttons())
        return holder

    def _refresh_last_game_buttons(self) -> None:
        for combo_attr, (button, system_var, game_var) in getattr(self, "_last_game_buttons", {}).items():
            game = self._last_game(getattr(self, system_var).get().strip())
            names = [str(name) for name in getattr(self, combo_attr)["values"]]
            if game and game in names and getattr(self, game_var).get().strip() != game:
                button.configure(text="Use " + (game if len(game) <= 32 else game[:31] + "…"))
                if not button.winfo_manager():
                    button.pack()
            elif button.winfo_manager():
                button.pack_forget()
                button.master.configure(width=1)        # pack keeps the last size

    def _refresh_fav_games(self) -> None:
        self._fill_game_combo(
            self._fav_system_var.get().strip(),
            getattr(self, "_fav_rom_combo", None), self._fav_rom_var,
        )

    def _refresh_inspect_games(self) -> None:
        self._fill_game_combo(
            self._inspect_system_var.get().strip(),
            getattr(self, "_inspect_rom_combo", None), self._inspect_rom_var, blank_entry=True, select_first=False,
        )

    def _refresh_ignore_games(self) -> None:
        self._fill_game_combo(
            self._ignore_system_var.get().strip(),
            getattr(self, "_ignore_game_combo", None), self._ignore_game_var, select_first=False,
        )

    def _run_rename_or_clone(self, verb: str) -> None:
        """Run `rename` or `clone` with the names in the boxes, or for a new title
        alone `batch-edit`, which is what changes a title."""
        sys_ = self._rename_system_var.get().strip()
        game = self._rename_game_var.get().strip()
        to = self._rename_to_var.get().strip()
        title, old_title = self._rename_title_var.get().strip(), self._gwm_names_for[1].strip()
        if not (sys_ and game):
            self._flash_validation("Pick one game in the list first.")
            return
        if not to or (old_title and not title):
            self._flash_validation(f"The {'ROM name' if not to else 'title'} can't be empty.")
            return
        if verb == "clone" and to == game:
            self._flash_validation("Type another ROM name for the copy first.")
            return
        if to == game and title == old_title:
            self._flash_validation("Change the ROM name or the title first.")
            return
        applied = bool(self._global_apply_var.get())
        if to == game:
            args = ["batch-edit", "--system", sys_, "--game", game, "--set", f"description={title}"]
        else:
            args = [verb, "--system", sys_, "--game", game, "--to", to]
            if title != old_title:
                args += ["--display-name", title]

        def done(rc: int) -> None:
            if rc == 0 and applied:
                self._gwm_renamed(sys_, game, to, title, clone=verb == "clone")

        if not applied:
            self._run_cli("spindoctor", args, on_complete=done)
            return
        args.append("--apply")
        if to == game:
            self._run_cli("spindoctor", args, on_complete=done)
            return
        if self._refused_as_busy():
            return

        def warnings():
            from .edit import plan_rename
            return plan_rename(load_config(), sys_, game, to, clone=verb == "clone").warnings

        def ask(found) -> None:
            if not found or self.messagebox.askyesno(
                f"{verb.capitalize()} game?",
                "\n\n".join(found) + f"\n\n{verb.capitalize()} '{game}' to '{to}' anyway?",
            ):
                self._run_cli("spindoctor", args, on_complete=done)

        # What stopped the plan stops the command too, and a preview says what it is.
        self._run_background(warnings, ask, lambda _exc: self._run_cli("spindoctor", args[:-1]))

    def _gwm_renamed(self, system: str, game: str, to: str, title: str, *, clone: bool) -> None:
        """Show a game's new names at once, also in an order that isn't saved yet."""
        for rows in [self._gwm_drafts.get(system)] + [self._gwm_data] * (self._gwm_loaded_system == system):
            at = next((i for i, entry in enumerate(rows or ()) if entry["name"] == game), None)
            if at is None:
                continue
            if clone:
                rows.append({"name": to, "description": title or to})
            else:
                rows[at] = {"name": to, "description": title or to}
        if self._gwm_loaded_system == system:
            if self._rename_game_var.get() == game:
                self._gwm_names_for = (self._rename_to_var.get(), self._rename_title_var.get())
                self._gwm_repopulate_tree((to,))
                self._gwm_see_picked()
            else:
                self._gwm_repopulate_tree()

    # ── PC games ──────────────────────────────────────────────────────────────

    def _pc_forget(self) -> None:
        """Hide the PC box until the system is known to start PC games."""
        self._pc_looks: "dict[str, object]" = {}
        self._pc_games = False
        self._pc_box.pack_forget()

    def _pc_look(self, what: str, work, show) -> None:
        """Run *work* off the Tk thread and *show* its result or exception, unless
        another system was picked by then, or *what* is being read again."""
        looks = self._pc_looks
        look = looks[what] = object()

        def done(found) -> None:
            if self._pc_looks is looks and looks.get(what) is look:
                show(found)

        self._run_background(work, done, done)

    def _pc_refresh(self) -> None:
        """Show the PC box for a system that starts PC games, and what it found."""
        system = self._fixexe_system_var.get().strip()
        if not system:
            return

        def show(starts) -> None:
            if starts is not True:      # no, or its settings can't be read
                self._pc_forget()
                return
            self._pc_games = True
            if not self._pc_box.winfo_manager():
                self._pc_new.configure(text="Looking for games that aren't on the wheel yet…")
                self._pc_box.pack(fill="x", pady=(0, 8))
            self._pc_show_game()
            self._pc_look("scan", lambda: scan_wheel(system, load_config()), self._pc_show_scan)

        self._pc_look("system", lambda: PcSetup(system, load_config()).starts_programs(), show)

    def _pc_show_scan(self, found) -> None:
        if isinstance(found, Exception):
            self._pc_new.configure(text=f"Can't look for new games: {found}")
            return

        def some(names) -> str:
            return _listed(names[:3] + ([f"{len(names) - 3} more"] if len(names) > 3 else []))

        lines = []
        if found.new:
            lines.append(f"Not on the wheel yet: {some(found.new)}.")
        if found.gone:
            lines.append(f"On the wheel, but the program is gone: {some(found.gone)}.")
        self._pc_new.configure(text="\n".join(lines) or "Every game found is on the wheel, and none is missing.")

    def _pc_show_soon(self) -> None:
        """Show how the picked game starts once the arrow keys rest on it."""
        if self._pc_job is not None:
            self.root.after_cancel(self._pc_job)
            self._pc_job = None
        if self._pc_games:
            self._pc_starts.configure(text="", style="Dim.TLabel")
            self._pc_job = self.root.after(250, self._pc_show_game)

    def _pc_show_game(self) -> None:
        self._pc_job = None
        system, game = self._fixexe_system_var.get().strip(), self._rename_game_var.get().strip()
        if not game:
            self._pc_starts.configure(text="Pick one game in the list to see what it starts.", style="Dim.TLabel")
            return

        def show(found) -> None:
            text, style = (f"Can't read it: {found}", "Bad.TLabel") if isinstance(found, Exception) else found
            self._pc_starts.configure(text=text, style=style)

        self._pc_look("game", lambda: self._read_pc_start(system, game), show)

    @staticmethod
    def _read_pc_start(system: str, game: str) -> "tuple[str, str]":
        """What *game* starts, in words, and the label style for it. Safe off the Tk thread."""
        from . import pc_setup

        setup = PcSetup(system, load_config())
        if setup.uses_pclauncher(game) is False:
            return f"{setup.emulator(game) or 'another system'}, so there is no program to change here.", "Dim.TLabel"
        program = setup.setting(game, "DiscImage") or setup.setting(game, "Application")
        state = setup.state(game)
        if setup.setting(game, "SteamID"):
            program = f"Steam game {setup.setting(game, 'SteamID')}"
        elif not program and state == pc_setup.STARTS:
            program = "a game from Origin"
        if state == pc_setup.NOT_SET_UP:
            return "nothing yet: no program is set for it.", "Warn.TLabel"
        if state == pc_setup.GONE:
            return f"{program}\nThat file isn't there any more.", "Bad.TLabel"
        if state == pc_setup.UNKNOWN:
            return f"{program}\nIts drive isn't connected, so SpinDoctor can't check it.", "Warn.TLabel"
        return program, "TLabel"

    def _pc_change_start(self) -> None:
        game = self._rename_game_var.get().strip()
        if not game:
            self._flash_validation("Pick one game in the list first.")
            return
        old = getattr(self, "_pc_window", None)
        if old is not None and old.win.winfo_exists():
            old.win.destroy()
        self._pc_window = _PcStartWindow(self, self._fixexe_system_var.get().strip(), game)

    def _run_pc_scan(self) -> None:
        system = self._systems_old_var.get().strip()
        if not system:
            self._flash_validation(
                "Pick a PC system in the sidebar first."
            )
            return
        # Only the database and the launch files: the wheel's entry and its
        # artwork were set up when the system was added. --no-interactive takes
        # the titles it proposes, as a window has no stdin to ask on.
        args = ["--no-menu", "--no-system-media", "--no-game-media", "--no-interactive"]
        applied, missing = bool(self._global_apply_var.get()), bool(self._pc_remove_missing_var.get())
        if applied:
            args.append("--apply")
        if missing:
            args.append("--remove-missing")

        def read():
            return (self._cli_json(["systems", "--pc-only", "--json"]),
                    scan_wheel(system, load_config()).gone if applied and missing else [])

        def checked(found):
            pc_systems, gone = found
            if system not in pc_systems:
                self._flash_validation(
                    f"{system} is not configured to use PCLauncher. "
                    "Pick a PC system in the sidebar. For ROM-based systems, "
                    "use New ROMs on Metadata & Media."
                )
                return
            if gone and not self.messagebox.askyesno(
                "Take off missing games?",
                f"The program of {len(gone)} game{'s' if len(gone) != 1 else ''} on the {system} wheel is gone:\n\n"
                + "\n".join(f"• {name}" for name in gone[:10])
                + (f"\n• and {len(gone) - 10} more" if len(gone) > 10 else "")
                + "\n\nTake them off the wheel, and delete their launch files after a backup? New games are added too.",
            ):
                return
            self._run_cli("spindoctor", _with_names(["add-pc-system"], [system], args),
                          on_complete=lambda rc: rc == 0 and applied and self._pc_remove_missing_var.set(False))

        self._run_background(
            read, checked,
            lambda exc: self._flash_validation(f"Could not check PC systems: {exc}"),
        )

    # ── LEDBlinky tab ─────────────────────────────────────────────────────────

    def _build_ledblinky_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        self._build_led_colors(frame)
        self._build_led_admin(frame)
        self._build_led_animations(frame)
        self._build_led_undo(frame)
        self._build_led_setup(frame)
        self._build_led_palette(frame)
        self._build_led_repairs(frame)
        self._led_scope_changed()
        self._when_shown("LEDBlinky", self._refresh_led_page)
        return frame

    def _led_note(self, parent, text: str = ""):
        """A quieter line that says what the control beside it or above it does."""
        label = self._responsive_label(parent, text=text)
        label.configure(style="Dim.TLabel")
        return label

    def _build_led_colors(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Colors", padding=(8, 4))
        box.pack(fill="x")
        self._help_text(
            box,
            text="Only colors change: no button is lit or turned off, and dark buttons stay dark. A picked game gets "
                 "colors of its own, and the rest of its system keeps its colors. Random colors come out the same "
                 "again for the same Seed number. Restart LEDBlinky to see the change.",
        ).pack(fill="x")

        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 4))
        self._uc_system_var = self.tk.StringVar()
        self._uc_every_var = self.tk.BooleanVar(value=False)
        self._sidebar_system_row(
            row, self._uc_system_var, all_var=self._uc_every_var, all_text="Every wheel",
        ).pack(side="left")
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 4))
        self.ttk.Checkbutton(
            row, text="Every wheel", variable=self._uc_every_var, command=self._led_scope_changed,
        ).pack(side="left")
        self.ttk.Label(row, text="Game").pack(side="left", padx=(16, 6))
        self._uc_game_var = self.tk.StringVar(value=_UC_EVERY_GAME)
        self._uc_game_combo = self.ttk.Combobox(
            row, textvariable=self._uc_game_var, width=24, values=[_UC_EVERY_GAME],
        )
        self._uc_game_combo.pack(side="left", fill="x", expand=True)
        self._last_game_button(row, "_uc_game_combo").pack(side="left", padx=(6, 0))

        self._led_now_label = self._led_note(box, "Reading…")
        self._led_now_label.pack(fill="x", pady=(0, 6))

        self._led_color_mode_var = self.tk.StringVar(value="one")
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 4))
        self.ttk.Radiobutton(
            row, text="One color", value="one", variable=self._led_color_mode_var,
        ).pack(side="left")
        self._uc_color_var = self.tk.StringVar(value="White")
        self._uc_color_combo = self.ttk.Combobox(
            row, textvariable=self._uc_color_var, width=14, state="readonly",
        )
        self._uc_color_combo.pack(side="left", padx=(6, 0))
        self._uc_keep_admin_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            box, text="Leave Exit, Pause, and Select as they are", variable=self._uc_keep_admin_var,
        ).pack(anchor="w", padx=(18, 0), pady=(0, 4))

        row = self.ttk.Frame(box)
        row.pack(fill="x")
        self.ttk.Radiobutton(
            row, text="Random per game", value="random", variable=self._led_color_mode_var,
        ).pack(side="left")
        self.ttk.Label(row, text="Seed (optional)").pack(side="left", padx=(12, 6))
        self._rz_seed_var = self.tk.StringVar()
        seed = self.ttk.Entry(row, textvariable=self._rz_seed_var, width=8)
        seed.pack(side="left")
        # A choice made in an option's own box picks that option.
        self._uc_color_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._led_color_mode_var.set("one"), add="+")
        self._rz_seed_var.trace_add(
            "write", lambda *_a: self._rz_seed_var.get().strip() and self._led_color_mode_var.set("random"))

        self.ttk.Button(
            box, text="Set colors", style="Main.TButton", command=self._run_led_colors,
        ).pack(anchor="w", pady=(6, 2))
        for entry in (self._uc_game_combo, seed):
            entry.bind("<Return>", lambda _e: self._run_led_colors())
        self._uc_game_var.trace_add("write", lambda *_a: self._led_scope_soon())

    def _build_led_admin(self, frame) -> None:
        # These always-on lights are the UI_* controls in LEDBlinkyControls.xml.
        # A panel that has them as a player's buttons needs the
        # `ledblinky admin-buttons set` command instead.
        box = self.ttk.LabelFrame(frame, text="Exit, Pause, and Select in a game", padding=(8, 4))
        box.pack(fill="x", pady=(10, 0))
        self._led_scope_label = self._led_note(box)
        self._led_scope_label.pack(fill="x", pady=(0, 4))
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 4))
        self._led_ingame_vars = {}
        self._led_ingame_combos = {}
        for friendly, label in (("exit", "Exit"), ("pause", "Pause"), ("select", "Select")):
            self.ttk.Label(row, text=label).pack(side="left", padx=(12 if self._led_ingame_vars else 0, 4))
            var = self._led_ingame_vars[friendly] = self.tk.StringVar(value=_LED_NO_CHANGE)
            combo = self._led_ingame_combos[friendly] = self.ttk.Combobox(
                row, textvariable=var, width=11, state="readonly", values=[_LED_NO_CHANGE, _LED_OFF],
            )
            combo.pack(side="left")

        row = self.ttk.Frame(box)
        row.pack(fill="x")
        self.ttk.Button(row, text="Set buttons", command=self._run_admin_leds).pack(side="left")
        self._led_ingame_add_missing_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            row, text="Also where a game has none", variable=self._led_ingame_add_missing_var,
        ).pack(side="left", padx=(12, 0))

        # Search and the mouse buttons have no light control of their own: their
        # key rides on Pause's, so they are only on or off.
        fold = Fold(self, box, "Search and mouse buttons", hint="they light with Pause, in its color")
        fold.frame.pack(fill="x")
        self._led_ingame_off_vars = {}
        for line, (friendly, label) in enumerate((
                ("search", "Search"), ("lmouse", "Left mouse"), ("rmouse", "Right mouse"))):
            self.ttk.Label(fold.body, text=label).grid(row=line, column=0, sticky="w", padx=(0, 8), pady=2)
            var = self._led_ingame_off_vars[friendly] = self.tk.StringVar(value=_LED_NO_CHANGE)
            self.ttk.Combobox(
                fold.body, textvariable=var, width=11, state="readonly",
                values=[_LED_NO_CHANGE, _LED_OFF, _LED_ON],
            ).grid(row=line, column=1, pady=2)

    def _build_led_animations(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Animations", padding=(8, 4))
        box.pack(fill="x", pady=(10, 0))
        self._help_text(
            box,
            text="None in the menus keeps the buttons in steady colors, and Follow the sound moves with it. For the "
                 "screen saver and for unused buttons, None turns them off. Random montage joins several animations. "
                 "The animations are those in LEDBlinky's lwa folder.",
        ).pack(fill="x")
        rows = self.ttk.Frame(box)
        rows.pack(fill="x")
        rows.columnconfigure(1, weight=1)
        for line, (which, label) in enumerate((
                ("fe", "In the menus"), ("ss", "Screen saver"), ("game", "Unused buttons in a game"))):
            self.ttk.Label(rows, text=label).grid(row=line, column=0, sticky="w", padx=(0, 8), pady=2)
            var = self.tk.StringVar(value=_LED_NO_CHANGE)
            combo = self.ttk.Combobox(rows, textvariable=var, width=16)
            combo.grid(row=line, column=1, sticky="ew", pady=2)
            combo.bind("<Return>", lambda _e: self._run_led_patch_settings())
            setattr(self, f"_led_{which}_lwa_var", var)
            setattr(self, f"_led_{which}_lwa_combo", combo)
        self.ttk.Button(rows, text="Save", command=self._run_led_patch_settings).grid(
            row=2, column=2, sticky="e", padx=(8, 0), pady=2)
        make = Fold(self, box, "Make or check an animation", hint="themes, fades, a button test, and a flash check")
        make.frame.pack(fill="x")
        self._build_led_make_animation(make.body)

    def _build_led_make_animation(self, body) -> None:
        # Every control here runs a `ledblinky lwax` command; the theme list
        # comes from `lwax cute --list --json`.
        body.columnconfigure(1, weight=1)
        self._responsive_label(
            body,
            text="New animations go to the LEDBlinky\\lwax folder in your output folder. To use one, copy it into "
                 "LEDBlinky's lwa folder, and pick it above. Each new one is checked for flashing; the cute themes "
                 "are calm.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 4))

        self.ttk.Label(body, text="Cute theme").grid(row=1, column=0, sticky="w", pady=2)
        self._led_cute_theme_var = self.tk.StringVar()
        self._led_cute_theme_combo = self.ttk.Combobox(
            body, textvariable=self._led_cute_theme_var, state="readonly", width=30, values=[],
        )
        self._led_cute_theme_combo.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=2)
        self._led_cute_theme_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._on_led_cute_theme_selected())
        self._led_cute_blurb = self._led_note(body)
        self._led_cute_blurb.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(8, 0))

        # One row per color slot (what the pattern uses it for beside it);
        # a pattern's unused slots are hidden.
        self._led_cute_slot_vars = []
        self._led_cute_slot_widgets = []
        self._led_cute_slot_meanings = []
        for i in range(3):
            label = self.ttk.Label(body, text=self._led_cute_slot_name(i))
            var = self.tk.StringVar()
            entry = self.ttk.Entry(body, textvariable=var, width=18)
            meaning = self.ttk.Label(body, text="", style="Dim.TLabel")
            label.grid(row=3 + i, column=0, sticky="w", pady=2)
            entry.grid(row=3 + i, column=1, sticky="ew", padx=(8, 0), pady=2)
            meaning.grid(row=3 + i, column=2, sticky="w", padx=(6, 0), pady=2)
            for widget in (label, entry, meaning):
                widget.grid_remove()
            self._led_cute_slot_vars.append(var)
            self._led_cute_slot_widgets.append((label, entry, meaning))
            self._led_cute_slot_meanings.append(meaning)

        row = self.ttk.Frame(body)
        row.grid(row=6, column=0, columnspan=3, sticky="w", pady=2)
        self._led_cute_seed_label = self.ttk.Label(row, text="Seed")
        self._led_cute_seed_var = self.tk.StringVar()
        self._led_cute_seed_entry = self.ttk.Entry(row, textvariable=self._led_cute_seed_var, width=8)
        self._led_cute_name_label = self.ttk.Label(row, text="File name")
        self._led_cute_name_label.pack(side="left")
        self._led_cute_name_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._led_cute_name_var, width=18).pack(side="left", padx=(6, 0))
        self._led_note(
            body,
            "Colors are hex codes such as FF9FFF, with commas between them. With no file name, it gets the "
            "theme's name.",
        ).grid(row=7, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        row = self.ttk.Frame(body)
        row.grid(row=8, column=0, columnspan=3, sticky="w", pady=2)
        self.ttk.Button(row, text="Make cute animation", command=self._run_led_lwax_cute).pack(
            side="left")
        self.ttk.Button(row, text="Reset colors", command=self._on_led_cute_theme_selected).pack(
            side="left", padx=(6, 0))
        self.ttk.Separator(body).grid(row=9, column=0, columnspan=3, sticky="ew", pady=4)

        # Color fade: every lit control cycles through the colors together.
        self.ttk.Label(body, text="Fade colors").grid(row=10, column=0, sticky="w", pady=2)
        self._led_lwax_fade_var = self.tk.StringVar(value="FF0000,00FF00,0000FF")
        self.ttk.Entry(body, textvariable=self._led_lwax_fade_var, width=18).grid(
            row=10, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=2)
        row = self.ttk.Frame(body)
        row.grid(row=11, column=0, columnspan=3, sticky="w", pady=2)
        self.ttk.Label(row, text="File name").pack(side="left")
        self._led_lwax_fade_name_var = self.tk.StringVar(value="fade")
        self.ttk.Entry(row, textvariable=self._led_lwax_fade_name_var, width=18).pack(side="left", padx=(6, 0))
        self.ttk.Button(row, text="Make fade", command=self._run_led_lwax_fade).pack(side="left", padx=(6, 0))
        self.ttk.Separator(body).grid(row=12, column=0, columnspan=3, sticky="ew", pady=4)

        # Button map test: each control lit a different named color.
        self.ttk.Label(body, text="Button test").grid(row=13, column=0, sticky="w", pady=2)
        row = self.ttk.Frame(body)
        row.grid(row=13, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=2)
        self._led_lwax_cal_labels_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._led_lwax_cal_labels_var, width=12).pack(
            side="left", fill="x", expand=True)
        self.ttk.Button(row, text="Make test animation", command=self._run_led_lwax_calibrate).pack(
            side="left", padx=(6, 0))
        self._led_note(
            body,
            "Lights each button in a color of its own, and lists which is which. Type names such as P1B1,P1B2, "
            "or nothing for the Exit, Pause, and Select row.",
        ).grid(row=14, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        self.ttk.Separator(body).grid(row=15, column=0, columnspan=3, sticky="ew", pady=4)

        row = self.ttk.Frame(body)
        row.grid(row=16, column=0, columnspan=3, sticky="ew", pady=2)
        self.ttk.Button(row, text="Make the library", command=self._run_led_lwax_batch).pack(side="left")
        self._led_note(
            row,
            "About 280 animations, with every cute theme, in Downloads\\spindoctor-lwax-patterns. Files you "
            "signed or changed are kept.",
        ).pack(side="left", fill="x", expand=True, padx=(8, 0))
        self.ttk.Separator(body).grid(row=17, column=0, columnspan=3, sticky="ew", pady=4)

        # Flash check: read-only, so it runs whether or not Apply is on.
        self.ttk.Label(body, text="Flash check").grid(row=18, column=0, sticky="w", pady=2)
        row = self.ttk.Frame(body)
        row.grid(row=18, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=2)
        self._led_lwax_check_var = self.tk.StringVar()
        check = self.ttk.Entry(row, textvariable=self._led_lwax_check_var, width=10)
        check.pack(side="left", fill="x", expand=True)
        check.bind("<Return>", lambda _e: self._run_led_lwax_flash_check())
        self.ttk.Button(
            row, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._led_lwax_check_var, "Pick a folder of .lwax animations"),
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(row, text="Check", command=self._run_led_lwax_flash_check).pack(side="left", padx=(6, 0))
        self._led_note(
            body, "Rates each .lwax file in a folder, or the one you type, from Strobe to Smooth. It only reads."
        ).grid(row=19, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        self._responsive_label(
            body,
            text="Signing is optional: an animation plays without it. To sign one, open it in "
                 "LEDBlinkyAnimationEditor (in LEDBlinky's Plugins\\LEDBlinky folder), and choose Animation > "
                 "Save As without changing anything.",
        ).grid(row=20, column=0, columnspan=3, sticky="ew", pady=(2, 2))

        # Loaded the first time the picker is on screen, not while the page is
        # built: that runs the CLI, which a page nobody opens shouldn't cost.
        self._led_cute_data = None
        self._led_cute_loading = False
        self._led_cute_then: "Optional[Callable[[], None]]" = None
        self._led_cute_theme_combo.bind("<Map>", lambda _e: self._load_led_cute_themes(), add="+")
        self._led_cute_theme_combo.configure(postcommand=self._load_led_cute_themes)

    def _build_led_undo(self, frame) -> None:
        box = self.ttk.LabelFrame(frame, text="Undo", padding=(8, 4))
        box.pack(fill="x", pady=(10, 0))
        self._led_copies: list = []
        self._led_copy_picked = ""      # "" follows the newest one
        self._led_copies_var = self.tk.StringVar(value="Reading…")
        self._led_copies_combo = self.ttk.Combobox(
            box, textvariable=self._led_copies_var, state="readonly", width=40)
        self._led_copies_combo.pack(fill="x", pady=(0, 2))
        self._led_copies_combo.bind("<<ComboboxSelected>>", self._on_led_copy_picked)
        self._led_copy_label = self._led_note(box)
        self._led_copy_label.pack(fill="x", pady=(0, 4))
        row = self.ttk.Frame(box)
        row.pack(fill="x")
        self._led_backup_dir_var = self._backup_dir_var()
        self.ttk.Button(row, text="Put this copy back", command=self._run_led_undo).pack(side="left")
        self.ttk.Button(row, text="Back up everything", command=self._run_led_backup).pack(
            side="left", padx=(6, 0))
        menu_button(self, row, "More", (
            ("Back up to another folder…", self._pick_led_backup_folder),
            ("Restore a backup from another folder…", self._pick_led_restore_folder),
        )).pack(side="left", padx=(6, 0))
        note = self._led_note(box)
        note.pack(fill="x", pady=(4, 0))

        def show_folder(*_a) -> None:
            folder = self._led_backup_dir_var.get().strip()
            note.configure(text=f"Full backups go to {folder}" if folder else "Set a Backup folder on the Setup page.")

        self._led_backup_dir_var.trace_add("write", show_folder)
        show_folder()

    def _build_led_setup(self, frame) -> None:
        fold = Fold(self, frame, "Set up lights", hint="once, and after adding games")
        fold.frame.pack(fill="x", pady=(6, 0))
        self._responsive_label(
            fold.body,
            text="1.  Keep LEDBlinky running when HyperSpin's Search menu opens.\n"
                 "2.  Add buttons and colors for the MAME games that have none.\n"
                 "3.  Give players 2 to 4 the colors of player 1.\n"
                 "4.  Make button profiles, so that every game lights only the buttons it uses.\n"
                 "5.  List the MAME games that still have no lights.",
        ).pack(fill="x")
        self._led_note(
            fold.body, "It stops at the first step that fails. Colors you set yourself stay, and Undo puts "
                       "everything one run changed back."
        ).pack(fill="x", pady=(2, 4))
        self._led_all_roms_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            fold.body, text="Every MAME ROM file, not just the games in your wheels",
            variable=self._led_all_roms_var,
        ).pack(anchor="w")
        self._led_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            fold.body, text="Replace the buttons and colors MAME games have already",
            variable=self._led_overwrite_var,
        ).pack(anchor="w")
        row = self.ttk.Frame(fold.body)
        row.pack(fill="x", pady=(6, 2))
        self.ttk.Button(
            row, text="Set up lights", style="Main.TButton", command=self._run_led_setup,
        ).pack(side="left")
        menu_button(self, row, "Run one step", (
            ("Fix the Search menu", self._run_led_fix),
            ("Add missing MAME games", self._run_led_generate),
            ("Copy player 1's colors", self._run_led_sync_players),
            ("Make button profiles", self._run_led_profiles),
            ("List games with no lights", self._run_led_audit),
        )).pack(side="left", padx=(6, 0))

    def _build_led_palette(self, frame) -> None:
        fold = Fold(self, frame, "Color names and brightness", hint="what Red is, and how bright")
        fold.frame.pack(fill="x")
        body = fold.body
        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(0, 2))
        self.ttk.Label(row, text="Brightness").pack(side="left")
        self._led_brightness_var = self.tk.IntVar(value=100)
        self.ttk.Scale(
            row, from_=0, to=100, variable=self._led_brightness_var, orient="horizontal",
            command=lambda _v: self._led_brightness_label.configure(text=f"{self._led_brightness_var.get()}%"),
        ).pack(side="left", fill="x", expand=True, padx=(8, 0))
        self._led_brightness_label = self.ttk.Label(row, text="100%", width=6)
        self._led_brightness_label.pack(side="left", padx=6)
        self.ttk.Button(row, text="Set brightness", command=self._run_led_brightness).pack(side="left")
        self._led_note(
            body, "Dims every color by the same share: 100% is your own colors, 50% is half as bright, and 0% "
                  "turns the lights off."
        ).pack(fill="x", pady=(0, 6))

        self._color_original_hex = ""   # set when a row is selected
        self._color_table = Table(
            self, body,
            (("name", "Name", 120, True), ("r", "R (0-48)", 70), ("g", "G (0-48)", 70), ("b", "B (0-48)", 70),
             ("hex", "Hex", 86)),
            height=6, empty="Reading…")
        self._color_table.frame.pack(fill="x")
        self._color_tree = self._color_table.tree
        self._color_tree.bind("<<TreeviewSelect>>", self._on_color_tree_select)

        row = self.ttk.Frame(body)
        row.pack(fill="x", pady=(6, 4))
        self.ttk.Label(row, text="Name").pack(side="left", padx=(0, 4))
        self._color_new_name_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._color_new_name_var, width=14).pack(side="left")
        self.ttk.Label(row, text="New color (#RRGGBB)").pack(side="left", padx=(12, 4))
        self._color_hex_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._color_hex_var, width=9).pack(side="left")
        # Plain tk.Label so background= is honored (ttk.Label uses styles)
        self._color_preview = self.tk.Label(row, text="  ", background="#FFFFFF", relief="solid", width=3)
        self._color_preview.pack(side="left", padx=(4, 0))
        self._color_hex_var.trace_add("write", self._update_color_preview)
        row = self.ttk.Frame(body)
        row.pack(fill="x")
        self.ttk.Button(row, text="Change the picked color", command=self._run_color_edit).pack(side="left")
        self.ttk.Button(row, text="Add as a new color", command=self._run_color_add).pack(side="left", padx=(6, 0))
        self._led_note(row, "A new name also changes in every game that uses it.").pack(
            side="left", fill="x", expand=True, padx=(8, 0))

    def _build_led_repairs(self, frame) -> None:
        fold = Fold(self, frame, "Repairs", hint="old color codes, unused entries, and games with no colors")
        fold.frame.pack(fill="x")
        rows = self.ttk.Frame(fold.body)
        rows.pack(fill="x")
        rows.columnconfigure(1, weight=1)
        for line, (text, command, does) in enumerate((
                ("Check the Search menu", lambda: self._run_cli("spindoctor", ["ledblinky", "check"]),
                 "Says whether HyperSpin's Search menu still stops or starts LEDBlinky."),
                ("Convert old colors", self._run_color_normalize,
                 "Turns the color codes an old version wrote in Colors.ini into names, which LEDBlinky can read."),
                ("Remove unused entries", self._run_led_prune,
                 "Takes games in no wheel out of LEDBlinky's files, so that it starts sooner. SpinDoctor keeps "
                 "them for when a game comes back."))):
            self.ttk.Button(rows, text=text, command=command).grid(row=line, column=0, sticky="ew", pady=2)
            self._led_note(rows, does).grid(row=line, column=1, sticky="ew", padx=(8, 0), pady=2)
        row = self.ttk.Frame(fold.body)
        row.pack(fill="x", pady=(2, 0))
        self.ttk.Label(row, text="MAME ROM or game").pack(side="left")
        self._led_inspect_rom_var = self.tk.StringVar()
        rom = self.ttk.Entry(row, textvariable=self._led_inspect_rom_var, width=16)
        rom.pack(side="left", padx=(6, 0))
        rom.bind("<Return>", lambda _e: self._run_led_inspect_rom())
        self.ttk.Button(row, text="Show its lights", command=self._run_led_inspect_rom).pack(
            side="left", padx=(6, 0))
        self._led_note(fold.body, "Lists the buttons and colors LEDBlinky has for that one game.").pack(
            fill="x", pady=(2, 0))
        self._build_led_fill(fold.body)

    def _build_led_fill(self, parent) -> None:
        box = self.ttk.LabelFrame(parent, text="Fill in MAME games with no colors", padding=(8, 4))
        box.pack(fill="x", pady=(8, 0))
        self._led_note(
            box,
            "Set up lights comes first: it gives games their real buttons, and skips the ones filled in here. "
            "LEDBlinky uses these colors only for wheels with MAME in their name.",
        ).pack(fill="x", pady=(0, 4))
        self._fd_every_var = self.tk.BooleanVar(value=True)
        self._sidebar_system_row(
            box, self._uc_system_var, all_var=self._fd_every_var, all_text="Every wheel",
        ).pack(fill="x")
        self.ttk.Checkbutton(box, text="Every wheel", variable=self._fd_every_var).pack(anchor="w", pady=(0, 4))

        fields = self.ttk.Frame(box)
        fields.pack(fill="x", pady=(0, 2))

        def label(line: int, column: int, text: str) -> None:
            self.ttk.Label(fields, text=text).grid(
                row=line, column=column, sticky="w", padx=(16 if column else 0, 6), pady=2)

        def color(line: int, text: str, which: str) -> None:
            label(line, 0, text)
            var = self.tk.StringVar(value="White")
            combo = self.ttk.Combobox(fields, textvariable=var, width=12, state="readonly")
            combo.grid(row=line, column=1, sticky="w", pady=2)
            setattr(self, f"_fd_{which}color_var", var)
            setattr(self, f"_fd_{which}color_combo", combo)

        def number(line: int, column: int, text: str, which: str, start: str, low: int, high: int) -> None:
            label(line, column, text)
            var = self.tk.StringVar(value=start)
            setattr(self, f"_fd_{which}_var", var)
            self.ttk.Spinbox(fields, textvariable=var, from_=low, to=high, width=4).grid(
                row=line, column=column + 1, sticky="w", pady=2)

        color(0, "Color", "")
        number(0, 2, "Buttons (1-8)", "buttons", "6", 1, 8)
        number(1, 0, "Players (1-4)", "players", "1", 1, 4)
        number(1, 2, "Admin buttons (0-12)", "admin_buttons", "0", 0, 12)
        color(2, "Their color", "admin_")
        self._led_note(box, "Admin buttons go on the player after the last one, in their own color.").pack(fill="x", pady=(0, 4))

        self._fd_override_uniform_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            box, text="Also change games whose buttons all have one color now",
            variable=self._fd_override_uniform_var,
        ).pack(anchor="w")
        self._fd_no_add_keys_var = self.tk.BooleanVar(value=False)
        only = self.ttk.Checkbutton(
            box, text="In those games, add no buttons: only change the colors", variable=self._fd_no_add_keys_var)
        only.pack(anchor="w", padx=(18, 0))

        def sync(*_a) -> None:
            only.state(["!disabled" if self._fd_override_uniform_var.get() else "disabled"])

        self._fd_override_uniform_var.trace_add("write", sync)
        sync()
        self.ttk.Button(box, text="Fill in colors", command=self._run_fill_defaults).pack(anchor="w", pady=(6, 2))

    # ── what the page shows ───────────────────────────────────────────────────

    @staticmethod
    def _led_files(cfg) -> tuple:
        """The LEDBlinky folder, and the date and size of the files its page shows."""
        from . import ledblinky as lb

        def stamp(path):
            try:
                found = path.stat()
            except OSError:
                return None
            return found.st_mtime_ns, found.st_size

        if not cfg.ledblinky_dir:
            return ("",)
        folder = Path(cfg.ledblinky_dir)
        return (str(folder), stamp(lb.ledblinky_file(folder, "Colors.ini")), *(
            stamp(folder / name) for name in ("Color-RGB.ini", "LEDBlinkyControls.xml", "Settings.ini")))

    def _refresh_led_page(self, select: str = "", *, cfg=None) -> None:
        """Read the page's lists off the Tk thread, and show what changed.

        *select* is the color to pick in the list of colors afterwards."""
        self._led_select = select or getattr(self, "_led_select", "")
        self._led_reads = this_read = getattr(self, "_led_reads", 0) + 1
        shown, folder = self._led_files_shown, self._led_backup_dir_var.get().strip()

        def read():
            now = cfg or load_config()
            if now.load_error:
                raise ValueError(now.load_error)     # these are the defaults, with no folder
            files = self._led_files(now)
            return (files, self._read_led_palette(now) if files != shown else None,
                    self._read_led_animations(now), self._read_led_copies(now, folder))

        def show(found) -> None:
            if self._led_reads != this_read:
                return      # a later one is on its way
            if self._dropdown_open():
                self.root.after(200, show, found)
                return
            files, palette, animations, copies = found
            if palette is not None:
                self._led_files_shown = files
                self._show_led_palette(*palette)
                self._refresh_led_now()
            self._show_led_animations(*animations)
            self._show_led_copies(*copies)

        def failed(exc) -> None:
            if self._led_files_shown is None:
                self._color_table.set_empty(f"The colors couldn't be read: {exc}")
                self._led_now_label.configure(text=f"LEDBlinky's files couldn't be read: {exc}", style="Warn.TLabel")
                self._led_copies_var.set("The copies couldn't be read.")

        self._run_background(read, show, failed)

    @staticmethod
    def _read_led_palette(cfg) -> tuple:
        """Color-RGB.ini's colors, those that light, and why there are none, if so."""
        from . import ledblinky as lb

        if not cfg.ledblinky_dir:
            return [], [], "No colors: the LEDBlinky folder isn't set in Setup."
        try:
            _, entries = lb.parse_color_rgb_ini(Path(cfg.ledblinky_dir) / lb.COLOR_RGB_NAME)
            dark = lb._dark_color_test(cfg)
        except FileNotFoundError:
            return [], [], f"No colors: the LEDBlinky folder has no {lb.COLOR_RGB_NAME}."
        except Exception as exc:  # noqa: BLE001 - locked, or not a text file
            return [], [], f"No colors: {lb.COLOR_RGB_NAME} can't be read ({exc})."
        by_name: dict = {}
        for entry in entries:
            if entry.name:
                by_name.setdefault(entry.name, entry)       # a hand-edited file can have a name twice
        colors = [(e.name, e.r, e.g, e.b, e.to_hex()) for e in by_name.values()]
        return (colors, [name for name in by_name if not dark(name)],
                "" if colors else f"No colors: {lb.COLOR_RGB_NAME} lists none.")

    def _show_led_palette(self, colors, lit: "list[str]", problem: str) -> None:
        """Fill the list of colors and every color dropdown.

        The picked row stays picked, with what is typed for it, unless
        ``_led_select`` names another."""
        tree, names = self._color_tree, [color[0] for color in colors]
        for place, row in enumerate(colors):
            if tree.exists(row[0]):
                tree.item(row[0], values=row)
                tree.move(row[0], "", place)
            else:
                tree.insert("", place, iid=row[0], values=row)
        tree.delete(*[row for row in tree.get_children() if row not in names])
        self._color_table.set_empty(problem)
        select, self._led_select = self._led_select, ""
        if select in names:
            tree.selection_set(select)
            tree.see(select)
            self._on_color_tree_select()
        elif self._picked_color():
            hex_now = tree.set(self._picked_color(), "hex").lstrip("#")
            if self._color_hex_var.get().strip().lstrip("#") == self._color_original_hex:
                self._color_hex_var.set(hex_now)
            self._color_original_hex = hex_now
        # One color takes only colors that light: Black would dim every button.
        for combo, var, offered in ((self._uc_color_combo, self._uc_color_var, lit),
                                    (self._fd_color_combo, self._fd_color_var, names),
                                    (self._fd_admin_color_combo, self._fd_admin_color_var, names)):
            combo["values"] = offered
            if offered and var.get() not in offered:
                var.set("White" if "White" in offered else offered[0])
        for combo in self._led_ingame_combos.values():
            combo["values"] = [_LED_NO_CHANGE, _LED_OFF] + names

    @staticmethod
    def _read_led_animations(cfg) -> tuple:
        """The animation files, and the three animations LEDBlinky plays now."""
        from . import ledblinky as lb

        try:
            return lb.list_lwa_files(cfg), lb.read_ledblinky_settings_keys(cfg)
        except Exception:  # noqa: BLE001 - an unreadable folder or file: nothing to offer, nothing to change
            return [], {}

    def _show_led_animations(self, files: "list[str]", current: "dict[str, str]") -> None:
        """Fill the animation boxes. A choice that isn't saved yet stays."""
        # LEDBlinky knows Random Montage only for the screen saver, and Audio
        # Animation only for the menus.
        shown = getattr(self, "_led_lwa_loaded", {})
        self._led_lwa_loaded = {}
        for option, which, key, only_here in (
                ("--fe-lwa", "fe", "FELWAFile", "<Audio Animation>"),
                ("--ss-lwa", "ss", "FEScreenSaverLWAFile", "<Random Montage>"),
                ("--game-lwa", "game", "GamePlayLWAFile", None)):
            var = getattr(self, f"_led_{which}_lwa_var")
            values = ["", "<Random>"] + ([only_here] if only_here else [])
            getattr(self, f"_led_{which}_lwa_combo")["values"] = (
                [_LED_NO_CHANGE] + [_LWA_NAMES[value] for value in values] + files)
            now = current.get(key)
            now = _LED_NO_CHANGE if now is None else _LWA_NAMES.get(now.strip(), now)
            if var.get() == shown.get(option, (var, _LED_NO_CHANGE))[1]:
                var.set(now)
            self._led_lwa_loaded[option] = (var, now)

    def _read_led_copies(self, cfg, folder: str) -> tuple:
        """Every automatic copy and every full backup in *folder*, newest first,
        as ``(key, title, what putting it back does, the entry or folder)``,
        and what is wrong, if so."""
        from . import ledblinky as lb

        found, problem = [], ""
        try:
            for entry in lb.undo_entries(cfg):
                names = list(dict.fromkeys(path.name for path, _copy in entry.files))
                one = len(names) == 1
                found.append((entry.when, entry.id, entry.title,
                              f"Puts {lb.and_list(names)} back as {'it was' if one else 'they were'} then. Later "
                              f"changes to {'it' if one else 'them'} go too.", entry))
        except OSError as exc:
            problem = f"The copies couldn't be read: {exc}"
        for backup in self._find_led_backups(folder):
            try:
                when = datetime.fromisoformat(backup["timestamp"]).replace(tzinfo=None)
            except ValueError:
                continue
            found.append((when, backup["path"], f"{lb.short_time(when)}, full backup",
                          f"Puts the whole LEDBlinky folder back from {backup['name']}.", backup["path"]))
        found.sort(key=lambda row: row[0], reverse=True)
        return [row[1:] for row in found], problem

    def _find_led_backups(self, folder: str) -> "list[dict]":
        """The backups in *folder* that have LEDBlinky's files and can be restored."""
        if not folder:
            return []
        try:
            seen = (folder, os.stat(folder).st_mtime_ns)
        except OSError:
            return []
        if seen != self._led_full_backups[0]:
            try:
                backups = self._cli_json(["backup", "list", "--target", folder, "--json"])
            except Exception:  # noqa: BLE001 - listed another time
                return self._led_full_backups[1]
            self._led_full_backups = (seen, [b for b in backups if "ledblinky" in b["components"]
                                             and b["status"] in ("complete", "unchecked")])
        return self._led_full_backups[1]

    def _show_led_copies(self, copies, problem: str = "") -> None:
        self._led_copies = copies
        self._led_copies_combo["values"] = [title for _key, title, _does, _what in copies]
        if copies:
            keys = [key for key, *_rest in copies]
            self._led_copies_combo.current(keys.index(self._led_copy_picked) if self._led_copy_picked in keys else 0)
        else:
            self._led_copies_var.set(problem or "No copies yet: the first change makes one.")
        self._show_led_copy()

    def _picked_led_copy(self) -> "Optional[tuple]":
        at = self._led_copies_combo.current() if self._led_copies else -1
        return self._led_copies[at] if at >= 0 else None

    def _on_led_copy_picked(self, _event=None) -> None:
        at = self._led_copies_combo.current()
        self._led_copy_picked = self._led_copies[at][0] if at > 0 else ""
        self._show_led_copy()

    def _show_led_copy(self) -> None:
        picked = self._picked_led_copy()
        self._led_copy_label.configure(text=picked[2] if picked else "")

    def _led_scope(self) -> "Optional[tuple[str, str]]":
        """The system and game picked in Colors: "" for every wheel, and for every
        game. None, after saying so, when there is no system."""
        if self._uc_every_var.get():
            return "", ""
        system, game = self._uc_system_var.get().strip(), self._uc_game_var.get().strip()
        if system.endswith(_NOT_IN_WHEEL_SUFFIX):
            system = system[:-len(_NOT_IN_WHEEL_SUFFIX)]
        if not system:
            self._flash_validation("Pick a system in the sidebar first, or check Every wheel.")
            return None
        return system, "" if game == _UC_EVERY_GAME else game

    def _led_scope_soon(self) -> None:
        """:meth:`_led_scope_changed` once a name typed in the Game box is finished."""
        self._forget_led_scope_pending()
        self._led_scope_pending = self.root.after(200, self._led_scope_changed)

    def _forget_led_scope_pending(self) -> None:
        pending, self._led_scope_pending = getattr(self, "_led_scope_pending", None), None
        if pending is not None:
            self.root.after_cancel(pending)

    def _led_scope_changed(self) -> None:
        """Say what a click changes now, and which colors that has."""
        self._forget_led_scope_pending()
        every = bool(self._uc_every_var.get())
        self._uc_game_combo.state(["disabled" if every else "!disabled"])
        system, game = self._uc_system_var.get().strip(), self._uc_game_var.get().strip()
        if every:
            text = "For every game on every wheel"
        elif not system:
            text = ""
        else:
            text = f"For {'every game' if game in ('', _UC_EVERY_GAME) else game} on {system}"
        self._led_scope_label.configure(text=text)
        self._refresh_led_now()

    def _refresh_led_now(self) -> None:
        """Show the colors that are set for the picked system or game."""
        self._led_now_reads = this_read = getattr(self, "_led_now_reads", 0) + 1
        system, game = self._uc_system_var.get().strip(), self._uc_game_var.get().strip()
        game = "" if game == _UC_EVERY_GAME else game

        def show(found) -> None:
            if self._led_now_reads == this_read:
                text, attention = found
                self._led_now_label.configure(text=text, style="Warn.TLabel" if attention else "Dim.TLabel")

        if self._uc_every_var.get():
            show(("Uncheck Every wheel to see the colors one system has now.", False))
        elif not system:
            show(("Pick a system in the sidebar to see its colors.", False))
        else:
            self._run_background(
                lambda: self._read_led_now(load_config(), system, game), show,
                lambda exc: show((f"The colors set now couldn't be read: {exc}", True)))

    @staticmethod
    def _read_led_now(cfg, system: str, game: str) -> "tuple[str, bool]":
        """The line that says which colors are set now, and whether it is a warning."""
        from . import ledblinky as lb

        if not cfg.ledblinky_dir:
            return "Set the LEDBlinky folder on the Setup page first.", True
        now = lb.colors_now(cfg, system, game or None)
        if now.old_format:
            return ("Now: color codes from an old version, which LEDBlinky can't read. Convert old colors, under "
                    "Repairs, turns them into names."), True
        if not now.text:
            return (f"Now: no colors are set for this {'game' if game else 'system'} yet. Set up lights, below, "
                    "adds them."), False
        text = f"Now: {'' if now.colors else 'no button colors. '}{now.text}"
        if game and not now.own:
            text += f" (the same as {system})"
        elif now.games_with_own:
            n = now.games_with_own
            text += f". {n:,} {'game has' if n == 1 else 'games have'} colors of {'its' if n == 1 else 'their'} own"
        return text, False

    def _run_led_setup(self) -> None:
        """Run every set-up step in order, for every wheel."""
        self._run_led_entries(["ledblinky", "setup", "--all-steps"])

    def _run_led_entries(self, args: "list[str]") -> None:
        """Run a step that makes MAME games' entries, with the two boxes about them."""
        if self._led_all_roms_var.get():
            args.append("--all-roms")
        if self._led_overwrite_var.get():
            args.append("--overwrite")
            if self._global_apply_var.get() and not self.messagebox.askyesno(
                    "Replace the buttons and colors?",
                    "Every MAME game gets its buttons and colors anew, and loses the ones it has now, including "
                    "any you set yourself.\n\nSpinDoctor saves a copy of each file it changes first.\n\nContinue?"):
                return
        self._run_led_writer(args)

    def _run_led_writer(self, args: "list[str]") -> None:
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _run_led_profiles(self) -> None:
        """Give every game a profile that lights only the buttons it uses."""
        self._run_led_writer(["ledblinky", "profiles"])

    def _run_led_inspect_rom(self) -> None:
        """Run ledblinky inspect-rom to diagnose a specific ROM."""
        rom = self._led_inspect_rom_var.get().strip()
        if not rom:
            self._flash_validation("Enter a ROM name to inspect.")
            return
        self._run_cli("spindoctor", ["ledblinky", "inspect-rom", rom])

    def _run_led_generate(self) -> None:
        # Every wheel that uses MAME ROM names; --all-roms for the MAME ROM folder.
        self._run_led_entries(["ledblinky", "generate"])

    def _run_led_audit(self) -> None:
        args = ["ledblinky", "audit"]
        if self._led_all_roms_var.get():
            args.append("--all-roms")
        self._run_cli("spindoctor", args)

    def _run_led_prune(self) -> None:
        """Remove entries for games in no wheel (saved to the library first)."""
        args = ["ledblinky", "prune"]
        if not self._global_apply_var.get():
            self._run_led_writer(args)
            return

        def question(found) -> str:
            counts = [f"{len(names):,} in {file}" for file, names in found["removed"].items() if names]
            return counts and (
                f"Entries for games in no wheel will be removed: {' and '.join(counts)}. SpinDoctor keeps them, and "
                "Set up lights puts one back when its game is in a wheel again.")

        self._ask_then_run("Remove unused entries?", lambda: self._cli_json(args[:2] + ["--json"], timeout=300),
                           question, args + ["--apply"] + ["--verbose"] * bool(self._global_verbose_var.get()))

    def _run_led_lwax_batch(self) -> None:
        """Generate the whole .lwax pattern library (respects Apply checkbox)."""
        args = ["ledblinky", "lwax", "batch"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    @staticmethod
    def _parse_hex_list(raw: str) -> "Optional[list[str]]":
        """Comma/space separated RRGGBB colors, or None if any is malformed."""
        colors = [c.strip().lstrip("#") for c in raw.replace(" ", ",").split(",") if c.strip()]
        if not all(len(c) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in c) for c in colors):
            return None
        return [c.upper() for c in colors]

    def _run_led_lwax_fade(self) -> None:
        """Generate a single .lwax color-cycle fade from comma-separated hex."""
        colors = self._parse_hex_list(self._led_lwax_fade_var.get())
        if colors is None or len(colors) < 2:
            self._flash_validation("Enter at least 2 hex colors, e.g. FF0000,00FF00.")
            return
        args = ["ledblinky", "lwax", "fade"]
        for c in colors:
            args += ["--color", c]
        name = self._led_lwax_fade_name_var.get().strip()
        if name and name != "fade":
            args += ["--name", name]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_led_lwax_calibrate(self) -> None:
        """Build the button-mapping animation (respects Apply checkbox)."""
        args = ["ledblinky", "lwax", "calibrate"]
        labels = ",".join(
            part.strip() for part in self._led_lwax_cal_labels_var.get().split(",") if part.strip())
        if labels:
            args += ["--labels", labels]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_led_lwax_flash_check(self) -> None:
        """Score .lwax files for flashing. Read-only, so Apply doesn't matter."""
        path = self._led_lwax_check_var.get().strip()
        if not path:
            self._flash_validation("Pick a folder or .lwax file to check.")
            return
        if not Path(path).exists():
            self._flash_validation(f"Not found: {path}")
            return
        self._run_cli("spindoctor", ["ledblinky", "lwax", "flash-check", path])

    # ── Cute animations ──────────────────────────────────────────────────────

    _LED_CUTE_LIST = ["ledblinky", "lwax", "cute", "--list", "--json"]

    def _load_led_cute_themes(self, then: "Optional[Callable[[], None]]" = None) -> None:
        """Fill the theme picker from `lwax cute --list --json`, off the Tk thread.

        Runs once: later calls (each time the picker is shown) do nothing.
        *then* is called once the picker is filled; only the last one given is.
        """
        if self._led_cute_data is not None:
            return
        if then is not None:
            self._led_cute_then = then
        if self._led_cute_loading:
            return
        self._led_cute_loading = True

        def loaded(data):
            self._led_cute_loading = False
            if self._led_cute_data is None:
                self._apply_led_cute_data(data)
            waiting, self._led_cute_then = self._led_cute_then, None
            if waiting is not None:
                waiting()

        def failed(exc):
            self._led_cute_loading = False  # the next time it's shown tries again
            waiting, self._led_cute_then = self._led_cute_then, None
            if self._led_cute_data is not None:
                return
            if waiting is not None:
                self._flash_validation(f"Could not load the cute themes: {exc}")
            try:
                self._led_cute_theme_combo.configure(values=[])
                self._led_cute_theme_var.set("")
                self._led_cute_blurb.configure(text=f"Could not load the cute themes: {exc}")
            except Exception:  # noqa: BLE001 - window closed while loading
                pass

        self._run_background(lambda: self._cli_json(self._LED_CUTE_LIST), loaded, failed)

    def _apply_led_cute_data(self, data) -> None:
        """Put the listed patterns and themes in the picker; select the first theme."""
        self._led_cute_data = data
        patterns = {p["key"]: p for p in data.get("patterns", [])}
        self._led_cute_patterns = patterns
        self._led_cute_themes = {}
        values = []
        for theme in data.get("themes", []):
            family = patterns.get(theme["pattern"], {}).get("family", theme["pattern"])
            text = f"{family}: {theme['title'] or theme['name']}  ({theme['name']})"
            self._led_cute_themes[text] = theme
            values.append(text)
        try:
            self._led_cute_theme_combo.configure(values=values)
            if values and self._led_cute_theme_var.get() not in self._led_cute_themes:
                self._led_cute_theme_var.set(values[0])
                self._on_led_cute_theme_selected()
        except Exception:  # noqa: BLE001 - window closed while loading
            pass

    def _selected_led_cute_theme(self) -> "Optional[dict]":
        return getattr(self, "_led_cute_themes", {}).get(self._led_cute_theme_var.get())

    def _on_led_cute_theme_selected(self) -> None:
        """Show the theme's color slots, filled with its own colors."""
        theme = self._selected_led_cute_theme()
        if theme is None:
            return
        pattern = self._led_cute_patterns.get(theme["pattern"], {})
        self._led_cute_blurb.configure(text=theme.get("blurb") or "")
        for i, slot in enumerate(pattern.get("slots", [None, None, None])):
            widgets = self._led_cute_slot_widgets[i]
            if slot is None:
                self._led_cute_slot_vars[i].set("")
                for widget in widgets:
                    widget.grid_remove()
                continue
            self._led_cute_slot_meanings[i].configure(text=f"{slot['meaning']} ({slot['count']})")
            self._led_cute_slot_vars[i].set(", ".join(theme["colors"][i]))
            for widget in widgets:
                widget.grid()
        if pattern.get("uses_seed"):
            self._led_cute_seed_var.set(str(theme.get("seed", 0)))
            self._led_cute_seed_label.pack(side="left", before=self._led_cute_name_label)
            self._led_cute_seed_entry.pack(side="left", padx=(6, 12), before=self._led_cute_name_label)
        else:
            self._led_cute_seed_var.set("")
            self._led_cute_seed_label.pack_forget()
            self._led_cute_seed_entry.pack_forget()

    @staticmethod
    def _led_cute_slot_name(index: int) -> str:
        return ("Colors", "Colors 2", "Colors 3")[index]

    def _led_cute_args(self, apply: bool) -> "Optional[list[str]]":
        """The `lwax cute` command line for the picker, or None after a validation message.

        Only changed slots are passed: the listed hex is rounded from LEDBlinky's
        0-48 scale, so sending an untouched slot back could shift its colors.
        """
        theme = self._selected_led_cute_theme()
        if theme is None:
            self._flash_validation("Pick a cute theme first.")
            return None
        pattern = self._led_cute_patterns.get(theme["pattern"], {})
        args = ["ledblinky", "lwax", "cute", "--theme", theme["name"]]
        for i, slot in enumerate(pattern.get("slots", [None, None, None])):
            if slot is None:
                continue
            colors = self._parse_hex_list(self._led_cute_slot_vars[i].get())
            if colors is None or not colors:
                self._flash_validation(f"{self._led_cute_slot_name(i)}: enter hex colors like FF9FFF, D435FF.")
                return None
            if colors == [c.upper() for c in theme["colors"][i]]:
                continue
            n = len(colors)
            if n < slot["min"] or (slot["max"] is not None and n > slot["max"]):
                self._flash_validation(f"{self._led_cute_slot_name(i)} ({slot['meaning']}) needs {slot['count']} color(s), got {n}.")
                return None
            for c in colors:
                args += [slot["flag"], c]
        if pattern.get("uses_seed"):
            raw = self._led_cute_seed_var.get().strip()
            try:
                seed = int(raw)
            except ValueError:
                self._flash_validation("Seed must be a whole number.")
                return None
            if seed != theme.get("seed"):
                args += ["--seed", str(seed)]
        name = self._led_cute_name_var.get().strip()
        if name:
            args += ["--name", name]
        if apply:
            args.append("--apply")
        return args

    def _run_led_lwax_cute(self) -> None:
        """Build one cute animation, or a new colorway of one (respects Apply)."""
        self._build_led_cute(bool(self._global_apply_var.get()))

    def _build_led_cute(self, apply: bool) -> None:
        if self._led_cute_data is None:
            # Pressed before the themes were in, or after they failed to load.
            # Apply stays as it was at the press.
            self._set_status("Loading the cute themes")
            self._load_led_cute_themes(then=lambda: self._build_led_cute(apply))
            return
        args = self._led_cute_args(apply)
        if args is not None:
            self._run_cli("spindoctor", args)

    def _run_led_fix(self) -> None:
        # `ledblinky fix` is a writer; it respects --apply, so we forward
        # the same Apply checkbox the Generate path uses.
        args = ["ledblinky", "fix"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_led_undo(self) -> None:
        """Put the picked copy back: one change's files, or a whole LEDBlinky folder."""
        picked = self._picked_led_copy()
        if picked is None:
            self._flash_validation("There is no copy to put back yet: the first change makes one.")
            return
        key, title, does, what = picked
        if isinstance(what, str):
            self._run_led_restore(what)
            return
        if self._global_apply_var.get() and not self.messagebox.askyesno(
                "Put this copy back?",
                f"{title}\n\n{does}\n\nThe files as they are now are copied first, so this can be undone too."
                "\n\nContinue?"):
            return
        self._run_cli("spindoctor", ["ledblinky", "undo", key] + ["--apply"] * bool(self._global_apply_var.get()))

    def _pick_led_backup_folder(self) -> None:
        """Back up everything to a folder picked now. Its backups are then in the list."""
        before = self._led_backup_dir_var.get()
        self._browse_backup_dir(self._led_backup_dir_var, "Pick the folder for LEDBlinky backups")
        if self._led_backup_dir_var.get() != before:
            self._refresh_led_page()
            self._run_led_backup()

    def _pick_led_restore_folder(self) -> None:
        folder = self.filedialog.askdirectory(
            title="Pick the LEDBlinky backup to restore",
            initialdir=self._led_backup_dir_var.get() or str(Path.home()))
        if folder:
            self._run_led_restore(str(Path(folder)))

    def _run_led_backup(self) -> None:
        target = self._led_backup_dir_var.get().strip()
        if not target:
            self._flash_validation(
                "Set a Backup folder on the Setup page first, or pick one under More."
            )
            return
        self._run_led_writer(["backup", "create", "--target", target, "--include", "ledblinky"])

    def _run_led_restore(self, backup_path: str) -> None:
        if self._global_apply_var.get():
            if not self.messagebox.askyesno(
                "Restore LEDBlinky backup?",
                f"This will restore LEDBlinky files from:\n{backup_path}\n\n"
                "The current LEDBlinky folder is replaced, including anything "
                "changed since that backup. Its files are saved first, as a new "
                "backup next to that one.\n\nContinue?",
            ):
                return
        # LEDBlinky's folder always exists here, and without --overwrite the
        # restore stops at any folder that does.
        self._run_led_writer(
            ["backup", "restore", "--backup", backup_path, "--include", "ledblinky", "--overwrite"])

    def _run_led_patch_settings(self) -> None:
        """Save the animation boxes changed since they were filled in:
        LEDBlinky's own program may have changed the others."""
        args = ["ledblinky", "patch-settings"]
        raw = {shown: value for value, shown in _LWA_NAMES.items()}
        for option, (var, loaded) in self._led_lwa_loaded.items():
            value = var.get().strip()
            value = raw.get(value, value)
            if value not in (raw.get(loaded.strip(), loaded.strip()), _LED_NO_CHANGE):
                args += [option, value]
        if len(args) == 2:
            self._flash_validation("Nothing to save. Pick another animation first.")
            return
        self._run_led_writer(args)

    # ── Color Definitions helpers ─────────────────────────────────────────────

    def _picked_color(self) -> str:
        """The name of the color picked in the list. Its row id, because Tk
        gives a name such as 007 back as a number."""
        sel = self._color_tree.selection()
        return sel[0] if sel else ""

    def _on_color_tree_select(self, _event=None) -> None:
        """Populate the edit fields when the user clicks a color row."""
        name = self._picked_color()
        if name:
            self._color_new_name_var.set(name)
            clean = self._color_tree.set(name, "hex").lstrip("#")
            self._color_original_hex = clean
            self._color_hex_var.set(clean)

    def _update_color_preview(self, *_) -> None:
        """Update the color swatch when the hex entry changes."""
        raw = self._color_hex_var.get().strip().lstrip("#")
        if len(raw) == 6:
            try:
                int(raw, 16)   # validate before applying
                try:
                    self._color_preview.configure(background=f"#{raw}")
                except Exception:
                    pass
            except ValueError:
                pass

    def _run_color_add(self) -> None:
        """Run ``ledblinky colors add`` from the New name + New color fields."""
        name = self._color_new_name_var.get().strip()
        hex_val = self._color_hex_var.get().strip().lstrip("#")
        if not name:
            self.messagebox.showwarning(
                "Name required", "Enter a New name for the color to add.",
            )
            return
        import re as _re
        if not _re.fullmatch(r"[0-9A-Fa-f]{6}", hex_val):
            self.messagebox.showwarning(
                "Color required",
                "Enter a New color as 6 hex characters (e.g. 06BEE1 for turquoise).",
            )
            return
        args = ["ledblinky", "colors", "add", name, "--hex", hex_val]
        apply = self._global_apply_var.get()
        if apply:
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda rc: self._refresh_led_page(name) if apply and rc == 0 else None,
        )

    def _run_color_edit(self) -> None:
        """Run ``ledblinky colors edit`` for the selected color."""
        old_name = self._picked_color()
        if not old_name:
            self._flash_validation(
                "Click a color row in the list, then edit its name or value."
            )
            return
        new_name = self._color_new_name_var.get().strip()
        hex_val = self._color_hex_var.get().strip().lstrip("#")

        if not new_name:
            self._flash_validation("Enter a name for the color.")
            return

        name_changed = (new_name != old_name)
        hex_changed = (len(hex_val) == 6 and hex_val != self._color_original_hex)

        # Validate hex string before sending to CLI
        if len(hex_val) > 0 and len(hex_val) != 6:
            self._flash_validation(
                f"Invalid hex color: '{hex_val}' must be exactly 6 hex "
                "characters (e.g. FF0000 for red)."
            )
            return
        if hex_changed:
            import re as _re
            if not _re.fullmatch(r"[0-9A-Fa-f]{6}", hex_val):
                self._flash_validation(
                    f"Invalid hex color: '{hex_val}' contains non-hex "
                    "characters. Use digits 0-9 and letters A-F only "
                    "(e.g. FF0000 for red)."
                )
                return

        if not name_changed and not hex_changed:
            self._flash_status(
                "Change the name or the hex color value to make an edit."
            )
            return

        args = ["ledblinky", "colors", "edit", old_name]
        if name_changed:
            args += ["--name", new_name]
        if hex_changed and len(hex_val) == 6:
            args += ["--hex", hex_val]
        apply = self._global_apply_var.get()
        if apply:
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda rc: self._refresh_led_page(new_name) if apply and rc == 0 else None,
        )

    def _run_color_normalize(self) -> None:
        """Turn the hex colors of an old Colors.ini into names."""
        self._run_led_writer(["ledblinky", "colors", "normalize"])

    def _run_led_sync_players(self) -> None:
        """Give players 2, 3, and 4 the colors of player 1, where Controls.ini lists their buttons."""
        self._run_led_writer(["ledblinky", "colors", "sync-players"])

    def _led_whole_number(self, var, label: str, blank: int, low: int, high: int):
        """The number typed in *var* (*blank* when empty), or None after telling
        the user it can't be used: running with another number would change
        thousands of entries in a way they didn't ask for."""
        raw = var.get().strip()
        try:
            value = int(raw) if raw else blank
        except ValueError:
            value = low - 1
        if low <= value <= high:
            return value
        self._flash_validation(f"{label} must be a whole number from {low} to {high}; got {raw!r}.")
        return None

    def _run_fill_defaults(self) -> None:
        """Run ``ledblinky fill-defaults`` to add default entries for unmapped ROMs."""
        args = ["ledblinky", "fill-defaults"]
        color = self._fd_color_var.get().strip()
        if color and color != "White":
            args += ["--color", color]
        n = self._led_whole_number(self._fd_buttons_var, "Buttons per player", 6, 1, 8)
        players = self._led_whole_number(self._fd_players_var, "Players", 1, 1, 4)
        admin_n = self._led_whole_number(self._fd_admin_buttons_var, "Admin buttons", 0, 0, 12)
        if n is None or players is None or admin_n is None:
            return
        if n != 6:
            args += ["--buttons", str(n)]
        if players != 1:
            args += ["--players", str(players)]
        if admin_n > 0:
            args += ["--admin-buttons", str(admin_n)]
            admin_color = self._fd_admin_color_var.get().strip()
            if admin_color and admin_color != "White":
                args += ["--admin-color", admin_color]
        system = "" if self._fd_every_var.get() else self._uc_system_var.get().strip()
        if not system and not self._fd_every_var.get():
            self._flash_validation("Pick a system in the sidebar first, or check Every wheel.")
            return
        if system:
            args += ["--system", system]
        if self._fd_override_uniform_var.get():
            args.append("--override-uniform")
            if self._fd_no_add_keys_var.get():
                args.append("--no-add-keys")
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        if not (self._global_apply_var.get() and self._fd_override_uniform_var.get()):
            self._run_cli("spindoctor", args)
            return

        def count():
            from . import ledblinky as lb
            return lb.fill_default_colors(
                load_config(), default_color=color or "White", override_uniform=True, system=system or None)

        def question(result):
            n = sum(result.overridden_colors.values())
            return n and (
                f"{self._games(n)} whose buttons all have one other color will become {color or 'White'}, "
                f"including any you colored yourself: {result.colors_lost}.")

        self._ask_then_run("Replace these colors?", count, question, args)

    def _run_led_brightness(self) -> None:
        """Run ``ledblinky colors brightness`` to scale Color-RGB.ini values."""
        try:
            scale = int(self._led_brightness_var.get())
        except (ValueError, AttributeError):
            scale = 100
        args = ["ledblinky", "colors", "brightness", "--scale", str(scale)]
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    @staticmethod
    def _games(n: int) -> str:
        return f"{n:,} game" + ("" if n == 1 else "s")

    @staticmethod
    def _wheels(n: int) -> str:
        return f"{n:,} wheel" + ("" if n == 1 else "s")

    def _ask_then_run(self, title: str, count, question, args) -> None:
        """Run *args* once the user agreed to lose the colors *count* finds.

        *count* is the command's own dry run; *question* words its result, or
        returns nothing when no color is lost."""
        def ask(result) -> None:
            text = question(result)
            if not text or self.messagebox.askyesno(
                    title, f"{text}\n\nSpinDoctor saves a copy of each file it changes first.\n\nContinue?"):
                self._run_cli("spindoctor", args)

        # What stopped the count stops the command too. A preview says what it
        # is, and can't change anything unasked if the trouble has passed.
        preview = [a for a in args if a != "--apply"]
        self._run_background(count, ask, lambda _exc: self._run_cli("spindoctor", preview))

    def _run_led_colors(self) -> None:
        """Set colors, the way that is picked."""
        if self._led_color_mode_var.get() == "random":
            self._run_randomize_entry_colors()
        else:
            self._run_unify_colors()

    def _run_randomize_entry_colors(self) -> None:
        """Give the picked game, each game of the system, or each game there is random colors."""
        scope = self._led_scope()
        if scope is None:
            return
        system, game = scope
        args = ["ledblinky", "colors", "randomize"]
        if system:
            args += ["--system", system] + (["--game", game] if game else [])
        else:
            args.append("--every-wheel")
        seed_raw = self._rz_seed_var.get().strip()
        if seed_raw:
            try:
                int(seed_raw)
            except ValueError:
                self._flash_validation(
                    f"Seed must be a whole number, or blank for a new shuffle; got {seed_raw!r}."
                )
                return
            args += ["--seed", seed_raw]
        if game or not self._global_apply_var.get():
            self._run_led_writer(args)
            return

        def count():
            from . import ledblinky as lb
            return lb.randomize_entry_colors(load_config(), system=system or None, every_wheel=not system)

        def question(result):
            who = self._games(result.games_changed) if result.games_changed else "Every game"
            return result.changes and (
                f"{who} on {f'the {system} wheel' if system else self._wheels(result.wheels_changed)} will get new "
                "random colors, including any you colored yourself. Games that share their system's colors share "
                "the new ones too.")

        self._ask_then_run("Randomize colors?", count, question, args + ["--apply"]
                           + ["--verbose"] * bool(self._global_verbose_var.get()))

    def _run_admin_leds(self) -> None:
        """Set the in-game Exit, Pause, and Select lights of what is picked in Colors."""
        scope = self._led_scope()
        if scope is None:
            return
        system, game = scope
        args, updates, off, on = ["ledblinky", "admin-leds", "set"], {}, [], []
        for friendly, var in self._led_ingame_vars.items():
            value = var.get().strip()
            if value and value != _LED_NO_CHANGE:
                updates[friendly] = "off" if value == _LED_OFF else value
                args += [f"--{friendly}", updates[friendly]]
        for friendly, var in self._led_ingame_off_vars.items():
            choice = var.get().strip()
            if choice == _LED_OFF:
                off.append(friendly)
                args.append(f"--{friendly}-off")
            elif choice == _LED_ON:
                on.append(friendly)
                args.append(f"--{friendly}-on")
        if len(args) == 3:
            self._flash_validation(
                "Pick a color, Off, or On for at least one button.",
            )
            return
        if system:
            args += ["--system", system] + (["--game", game] if game else [])
        add_missing = bool(self._led_ingame_add_missing_var.get())
        if add_missing:
            args.append("--add-missing")
        if self._global_apply_var.get():
            args.append("--apply")
        if system or not self._global_apply_var.get():
            self._run_cli("spindoctor", args)
            return

        def count():
            from . import ledblinky as lb
            return lb.set_admin_led_controls(
                load_config(), updates, off_buttons=off, on_buttons=on, add_missing=add_missing)

        def question(result):
            names = {"lmouse": "Left mouse", "rmouse": "Right mouse"}
            picked = ", ".join(f"{names.get(name, name.capitalize())} {value}" for name, value in
                               [*updates.items(), *((b, "off") for b in off), *((b, "on") for b in on)])
            return result.groups_changed and (
                f"Every game on every wheel gets: {picked}. Games where you set these buttons yourself "
                "change too.")

        self._ask_then_run("Change every wheel?", count, question, args)

    def _refresh_unify_games(self) -> None:
        """Fill the Game box with the sidebar system's games, off the Tk thread."""
        system = self._uc_system_var.get().strip()
        self._uc_game_combo["values"] = [_UC_EVERY_GAME]
        self._uc_game_var.set(_UC_EVERY_GAME)
        self._led_scope_changed()

        def show(games) -> None:
            if self._uc_system_var.get().strip() == system:
                self._uc_game_combo["values"] = [_UC_EVERY_GAME] + sorted(games, key=str.lower)
                self._refresh_last_game_buttons()

        if system:
            self._run_background(
                lambda: self._database_summary(system, load_config().databases_dir)[0], show,
                lambda _exc: None)      # no database, or a damaged one: no games to list

    def _run_unify_colors(self) -> None:
        """Run ``ledblinky colors unify`` for the picked system or game."""
        color = self._uc_color_var.get().strip()
        if not color:
            self._flash_validation("Pick a color.")
            return
        scope = self._led_scope()
        if scope is None:
            return
        system, game = scope
        args = ["ledblinky", "colors", "unify", "--color", color]
        if system:
            args += ["--system", system]
        if game:
            args += ["--game", game]
        keep_admin = self._uc_keep_admin_var.get()
        if keep_admin:
            args.append("--keep-admin")
        if game or not self._global_apply_var.get():
            self._run_led_writer(args)
            return

        def count():
            from . import ledblinky as lb
            return lb.unify_colors(load_config(), color, system=system or None, keep_admin=keep_admin)

        def question(result):
            n = result.own_color_games
            count = self._games(result.games_changed)
            if not system:
                count += f" on {self._wheels(result.wheels_changed)}"
            return result.changes and (
                f"Every lit button{' except Exit, Pause, and Select' if keep_admin else ''} will be {color} "
                f"for every game on {'the ' + system + ' wheel' if system else 'every wheel'}"
                + (f": {count}." if result.games_changed else ".")
                + (f" {self._games(n)} with colors of {'its' if n == 1 else 'their'} own will lose them." if n else ""))

        self._ask_then_run("Make them one color?", count, question, args + ["--apply"]
                           + ["--verbose"] * bool(self._global_verbose_var.get()))

    # ── Lightgun tab ──────────────────────────────────────────────────────────

    def _build_lightgun_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 1 — Detect & audit ──────────────────────────────────────────
        det_frame = self.ttk.LabelFrame(frame, text="Detect and audit")
        det_frame.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 4))

        btn_row = self.ttk.Frame(det_frame)
        btn_row.grid(row=0, column=0, columnspan=4, sticky="w", padx=6, pady=(2, 6))
        self.ttk.Button(
            btn_row, text="Detect installed gear",
            command=self._run_lg_detect,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Audit wiring",
            command=lambda: self._run_cli(
                "spindoctor", ["lightgun", "audit"],
            ),
        ).pack(side="left", padx=6)

        # ── Step 2 — Configure one system ───────────────────────────────────
        cfg_frame = self.ttk.LabelFrame(
            frame, text="Configure one system",
        )
        cfg_frame.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        cfg_frame.columnconfigure(1, weight=1)

        self.ttk.Label(cfg_frame, text="System").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._lg_system_var = self.tk.StringVar()
        self._lg_system_combo = self.ttk.Combobox(
            cfg_frame, textvariable=self._lg_system_var,
            state="readonly", width=30,
        )
        self._lg_system_combo.grid(row=0, column=1, sticky="w", padx=6, pady=2)

        self.ttk.Label(cfg_frame, text="Target (optional)").grid(
            row=1, column=0, sticky="w", padx=6, pady=2,
        )
        self._lg_target_var = self.tk.StringVar()
        from .lightgun import demulshooter_default_targets
        _DEMUL_TARGETS = [""] + demulshooter_default_targets()
        self.ttk.Combobox(
            cfg_frame, textvariable=self._lg_target_var,
            values=_DEMUL_TARGETS, width=28,
        ).grid(row=1, column=1, sticky="w", padx=6, pady=2)
        self._help_text(
            cfg_frame,
            text="Target is DemulShooter's name for the system: leave it blank to pick it from the system name. Extra args are added to the default ones (-noresize).",
        ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=6)

        self.ttk.Label(cfg_frame, text="Extra args (optional)").grid(
            row=3, column=0, sticky="w", padx=6, pady=2,
        )
        self._lg_extra_args_var = self.tk.StringVar()
        self.ttk.Entry(
            cfg_frame, textvariable=self._lg_extra_args_var, width=30,
        ).grid(row=3, column=1, sticky="w", padx=6, pady=2)
        self._lg_args_system = ""
        self._lg_system_var.trace_add("write", self._clear_lg_args)

        self.ttk.Button(
            cfg_frame, text="Configure system",
            command=self._run_lg_configure,
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 6))

        return frame

    def _clear_lg_args(self, *_args) -> None:
        """Another system: one system's target is never written to the next."""
        system = self._lg_system_var.get()
        if system.endswith(_NOT_IN_WHEEL_SUFFIX):
            system = system[:-len(_NOT_IN_WHEEL_SUFFIX)]
        if system != self._lg_args_system:
            self._lg_args_system = system
            self._lg_target_var.set("")
            self._lg_extra_args_var.set("")

    def _run_lg_detect(self) -> None:
        args = ["lightgun", "detect"]
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _run_lg_configure(self) -> None:
        system = self._lg_system_var.get().strip()
        if not system:
            self._flash_validation(
                "Configure needs a system name (e.g. 'Sega Naomi')."
            )
            return
        args = ["lightgun", "configure", "--system", system]
        target = self._lg_target_var.get().strip()
        if target:
            args += ["--target", target]
        extra = self._lg_extra_args_var.get().strip()
        if extra:
            args += ["--extra-args", extra]
        verbose = ["--verbose"] if self._global_verbose_var.get() else []
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", args + verbose)
            return
        if getattr(self, "_lg_looking", False) or self._refused_as_busy():
            return

        def ask(said: str) -> None:
            self._lg_looking = False
            self._set_status("Ready.")
            hooks = re.findall(r"Existing (Pre|Post)_Launch_App will be replaced \(was: (.+?)\)\."
                               r"(?= RocketLauncher will no longer run |\s*$)", said, re.MULTILINE)
            now = "\n".join(f"{'Before' if when == 'Pre' else 'After'} a game: {was}" for when, was in hooks)
            kept = " The settings file is backed up first." if "backed up first" in said else ""
            if not hooks or self.messagebox.askyesno(
                "Replace what RocketLauncher starts",
                f"RocketLauncher starts this for {system} now:\n\n{now}\n\n"
                f"DemulShooter's command goes there instead, so this no longer runs.{kept}\n\nReplace it?",
            ):
                self._run_cli("spindoctor", args + ["--apply"] + verbose)

        def failed(exc: Exception) -> None:
            self._lg_looking = False
            self._set_status("Ready.")
            self._report_action_error("lightgun configure", "Nothing was changed",
                                      f"Couldn't look up what {system} starts now: {exc}")

        self._lg_looking = True
        self._set_status(f"Looking up what {system} starts now")
        self._run_background(lambda: self._cli_preview(args), ask, failed)

    # ── Test games page (spindoctor test) ─────────────────────────────────────

    def _build_test_games_tab(self, parent):
        from .gui_parts import Fold, Table

        self._when_shown("Test games", self._refresh_test_results)
        cfg = load_config()
        frame = self.ttk.Frame(parent, padding=12)
        self._help_text(
            frame,
            text=("Each game starts through RocketLauncher, the way HyperSpin starts it. SpinDoctor lets it "
                  "run, then looks for what went wrong: it didn't start or closed by itself, a pop-up, a "
                  "crash, an error in RocketLauncher's log, or a black screen. Show games lists the games "
                  "Launch games would start, and launches nothing. With Apply changes off, Launch games does "
                  "the same."),
        ).pack(fill="x", pady=(0, 4))
        self._test_notice = self._cut_off_notice(frame)

        pick = self.ttk.LabelFrame(frame, text="What to test", padding=(8, 4))
        pick.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(pick)
        row.pack(fill="x", pady=(0, 4))
        self._test_system_var = self.tk.StringVar()
        self._test_all_var = self.tk.BooleanVar(value=False)
        self._test_systems: list[str] = []
        self._test_systems_var = self.tk.StringVar()
        self._sidebar_system_row(row, self._test_system_var, all_var=self._test_all_var,
                                 instead=self._test_systems_var).pack(side="left")
        self.ttk.Checkbutton(row, text="All systems", variable=self._test_all_var,
                             command=self._refresh_test_genres).pack(side="left", padx=(12, 6))
        self.ttk.Button(row, text="Pick several…", command=self._test_pick_systems).pack(side="left")

        row = self.ttk.Frame(pick)
        row.pack(fill="x", pady=(0, 4))
        self._test_pick_var = self.tk.StringVar(value="random")
        self._test_n_var = self.tk.StringVar(value=str(cfg.test_per_system))
        self._test_games_var = self.tk.StringVar()
        self.ttk.Label(row, text="Games").pack(side="left", padx=(0, 6))
        self.ttk.Radiobutton(row, text="Random:", value="random",
                             variable=self._test_pick_var).pack(side="left")
        number = self.ttk.Spinbox(row, from_=1, to=100000, width=5, textvariable=self._test_n_var)
        number.pack(side="left", padx=(2, 12))
        self.ttk.Radiobutton(row, text="Every game", value="all",
                             variable=self._test_pick_var).pack(side="left", padx=(0, 12))
        self.ttk.Radiobutton(row, text="These:", value="names",
                             variable=self._test_pick_var).pack(side="left")
        these = self.ttk.Entry(row, textvariable=self._test_games_var, width=12)
        these.pack(side="left", fill="x", expand=True, padx=(2, 0))
        # Typing in a choice's own box picks that choice.
        self._test_n_var.trace_add("write", lambda *_a: self._test_pick_var.set("random"))
        self._test_games_var.trace_add(
            "write", lambda *_a: self._test_games_var.get().strip() and self._test_pick_var.set("names"))
        self._help_text(
            pick, text="Put | between two names. * stands for any text, and ? for one letter: orbit | pix*",
        ).pack(fill="x")

        row = self.ttk.Frame(pick)
        row.pack(fill="x", pady=(0, 2))
        self.ttk.Label(row, text="Genre").pack(side="left", padx=(0, 6))
        self._test_genre_var = self.tk.StringVar(value=_ANY_GENRE)
        self._test_genre_combo = self.ttk.Combobox(row, textvariable=self._test_genre_var, width=22)
        self._test_genre_combo.pack(side="left", padx=(0, 16))
        self.ttk.Label(row, text="Run each for").pack(side="left")
        self._test_seconds_var = self.tk.StringVar(value=str(cfg.test_game_seconds))
        seconds = self.ttk.Spinbox(row, from_=1, to=3600, width=5, textvariable=self._test_seconds_var)
        seconds.pack(side="left", padx=4)
        self.ttk.Label(row, text="seconds").pack(side="left")
        for box in (number, these, self._test_genre_combo, seconds):
            box.bind("<Return>", lambda _e: self._test_show())

        more = self._test_more = Fold(self, pick, "More options")
        more.frame.pack(fill="x")
        row = self.ttk.Frame(more.body)
        row.pack(fill="x", pady=(0, 4))
        self._test_hs_var = self.tk.BooleanVar(value=False)
        self._test_intro_var = self.tk.BooleanVar(value=False)
        self._test_leave_hs_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Open HyperSpin first", variable=self._test_hs_var).pack(side="left")
        self._test_hs_options = [
            self.ttk.Checkbutton(row, text="Play its intro", variable=self._test_intro_var),
            self.ttk.Checkbutton(row, text="Leave it open at the end", variable=self._test_leave_hs_var),
        ]
        for box in self._test_hs_options:
            box.pack(side="left", padx=(12, 0))
        self._test_skipped_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(more.body, text="Include skipped systems and PCLauncher games",
                             variable=self._test_skipped_var).pack(anchor="w", pady=(0, 4))
        row = self.ttk.Frame(more.body)
        row.pack(fill="x", pady=(0, 4))
        self.ttk.Label(row, text="New files the games make").pack(side="left")
        self._test_cleanup_var = self.tk.StringVar(
            value=_TEST_CLEANUPS.get(cfg.test_cleanup, _TEST_CLEANUPS["report"]))
        self.ttk.Combobox(row, textvariable=self._test_cleanup_var, state="readonly", width=29,
                          values=tuple(_TEST_CLEANUPS.values())).pack(side="left", padx=6)
        self._test_total_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(more.body, text="Share the random number between the systems, instead of that many for each",
                             variable=self._test_total_var).pack(anchor="w", pady=(0, 4))
        row = self.ttk.Frame(more.body)
        row.pack(fill="x")
        self.ttk.Label(row, text="Random games only from names like").pack(side="left")
        self._test_like_var = self.tk.StringVar()
        like = self.ttk.Entry(row, textvariable=self._test_like_var, width=16)
        like.pack(side="left", padx=6)
        like.bind("<Return>", lambda _e: self._test_show())
        for var in (self._test_hs_var, self._test_skipped_var, self._test_cleanup_var, self._test_total_var,
                    self._test_like_var):
            var.trace_add("write", lambda *_a: self._show_test_options())
        self._show_test_options()

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 8))
        self._test_show_btn = self.ttk.Button(row, text="Show games", command=self._test_show)
        self._test_show_btn.pack(side="left")
        self._test_run_btn = self.ttk.Button(row, text="Launch games…", style="Main.TButton",
                                             command=self._test_run)
        self._test_run_btn.pack(side="left", padx=6)
        self._test_stop_btn = self.ttk.Button(row, text="Stop after this game",
                                              command=self._test_stop_after_game)

        results = self.ttk.LabelFrame(frame, text="Results", padding=(8, 4))
        results.pack(fill="both", expand=True)
        row = self.ttk.Frame(results)
        row.pack(fill="x", pady=(0, 6))
        self.ttk.Button(row, text="Open folder", command=self._test_open_folder).pack(side="right")
        self.ttk.Button(row, text="Open report", command=self._test_open_report).pack(side="right", padx=6)
        self._test_continue_btn = self.ttk.Button(row, text="Continue", command=self._test_continue)
        self._test_runs_combo = self.ttk.Combobox(row, state="readonly", width=20)
        self._test_runs_combo.pack(side="left", fill="x", expand=True)
        self._test_runs_combo.bind("<<ComboboxSelected>>", self._test_run_picked)
        self._test_table = Table(
            self, results, (("status", "Result", 76), ("system", "System", 150), ("game", "Game", 200),
                            ("reason", "Why", 220, True)),
            height=9, empty="Reading…")
        self._test_table.frame.pack(fill="x")
        self._test_tree = self._test_table.tree
        self._test_tree.bind("<<TreeviewSelect>>", self._show_test_row)
        self._test_tree.bind("<Double-Button-1>", self._test_open_screenshot)
        self._test_tree.bind("<Return>", self._test_open_screenshot)
        self._test_why = self._responsive_label(results, text="")
        self._test_why.pack(fill="x", pady=(6, 6))
        row = self.ttk.Frame(results)
        row.pack(fill="x", pady=(0, 2))
        for text, command in (("Test again", self._test_again), ("Test all failed", self._test_again_failed),
                              ("Screenshot", self._test_open_screenshot), ("RocketLauncher log", self._test_open_log)):
            self.ttk.Button(row, text=text, command=command).pack(side="left", padx=(0, 6))
        self._test_rows: dict[str, dict] = {}
        self._test_runs: list[tuple[Path, dict]] = []
        self._test_shown_run: Optional[Path] = None

        self._show_stop_after_game()
        self._refresh_test_genres()
        self._refresh_test_results()
        return frame

    def _cut_off_notice(self, parent):
        """A line, shown only while it says something, about a test or a
        recording that ended before it could tidy up, with Clean up now.
        Returns ``show(text)``."""
        place = self.ttk.Frame(parent, height=1)
        place.pack(fill="x")
        notice = self.ttk.Frame(place)
        self.ttk.Button(notice, text="Clean up now", command=self._test_recover).pack(side="right", padx=(8, 0))
        label = self._responsive_label(notice, text="")
        label.configure(style="Warn.TLabel")
        label.pack(side="left", fill="x", expand=True)

        def show(text: str) -> None:
            label.configure(text=text)
            if text and not getattr(self, "_test_run_active", False):
                notice.pack(fill="x", pady=(0, 8))
            else:
                notice.pack_forget()
                place.configure(height=1)       # pack keeps the last size

        show.notice, show.label = notice, label
        return show

    @staticmethod
    def _cut_off_text() -> str:
        """What :meth:`_cut_off_notice` says now; "" when nothing was cut off."""
        from . import _testrun, gametest
        from .gui_parts import name_list

        state, kind = gametest.active_state()
        if state != "interrupted":
            return ""
        what, where, far = ("recording" if kind == "capture" else "test"), "", ""
        folder = Path((_testrun.active_run() or {}).get("run_dir") or "")
        if (folder / "run.json").is_file():
            run = gametest.summarize_run(folder, gametest.read_run(folder))
            where = f" on {name_list(run['systems'])}" if run["systems"] else ""
            if run["planned"]:
                far = f" after {run['tested']} of {run['planned']} game{'' if run['planned'] == 1 else 's'}"
        return (f"A {what}{where} was cut off{far}. Its game may still be open, and RocketLauncher may "
                "still count that launch as played.")

    def _show_stop_after_game(self) -> None:
        """Show each page's Stop after this game only while its own kind of run is going."""
        going = getattr(self, "_games_command", "") if getattr(self, "_test_run_active", False) else ""
        for command, attr in (("test", "_test_stop_btn"), ("generate-media", "_gm_stop_btn")):
            button = getattr(self, attr, None)
            if button is None:
                continue
            if command == going:
                button.pack(side="left", padx=(0, 6))
            else:
                button.pack_forget()
                if not button.master.pack_slaves():
                    button.master.configure(height=1)       # pack keeps the last size
        if hasattr(self, "_gm_resume_row"):
            self._gm_show_resume()

    def _show_test_options(self) -> None:
        """Gray out what needs HyperSpin, and name the options in use on the closed fold."""
        hs = bool(self._test_hs_var.get())
        for box in self._test_hs_options:
            box.state(["!disabled" if hs else "disabled"])
        removes = self._test_cleanup() == "remove"
        used = [text for on, text in (
            (hs, "opens HyperSpin first"), (self._test_skipped_var.get(), "skipped systems too"),
            (removes, "removes new files"), (self._test_total_var.get(), "shared random number"),
            (self._test_like_var.get().strip(), f"random from {self._test_like_var.get().strip()}")) if on]
        self._test_more.set_hint(", ".join(used) or "HyperSpin, skipped systems, new files, and random games",
                                 attention=removes)

    def _test_cleanup(self) -> str:
        """The ``--cleanup`` value for the words picked."""
        picked = self._test_cleanup_var.get()
        return next((mode for mode, words in _TEST_CLEANUPS.items() if words == picked), "report")

    def _test_pick_systems(self) -> None:
        """Pick several systems for one run, instead of the sidebar's."""
        from .gui_parts import pick_names

        def work():
            return get_systems(load_config())

        def done(systems: list[str]) -> None:
            pick_names(self, "Systems to test",
                       "Check the systems to test in one run. With none checked, the system in the sidebar is tested.",
                       systems, self._test_systems, self._test_set_systems)

        self._run_background(work, done, lambda exc: self._report_action_error(
            "systems list", "Could not list systems", str(exc)))

    def _test_set_systems(self, systems: list[str]) -> None:
        from .gui_parts import name_list

        self._test_systems = list(systems)
        self._test_systems_var.set(name_list(self._test_systems))
        if systems:
            self._test_all_var.set(False)
        self._refresh_test_genres()

    def _refresh_test_genres(self) -> None:
        """Fill the genre list from the picked systems' databases, and clear a
        genre they don't have (it would match no game), but not a typed pattern."""
        def picked_systems() -> list[str]:
            return list(self._test_systems) or [self._test_system_var.get().strip()]

        systems = picked_systems()

        def read() -> set[str]:
            genres: set[str] = set()
            for name in filter(None, systems):
                try:
                    genres |= set(self._database_summary(name, load_config().databases_dir)[1])
                except Exception:  # noqa: BLE001 - a missing database just means no suggestions
                    continue
            return genres

        def show(genres: set[str]) -> None:
            if systems != picked_systems():
                return      # another system was picked meanwhile, and its own list is coming
            self._test_genre_combo.configure(values=[_ANY_GENRE] + sorted(genres, key=str.lower))
            picked = self._test_genre()
            if (picked and genres and not self._test_all_var.get() and not set("*?") & set(picked)
                    and picked.lower() not in {genre.strip().lower() for genre in genres}):
                self._test_genre_var.set(_ANY_GENRE)

        self._run_background(read, show, lambda _exc: None)

    def _test_genre(self) -> str:
        genre = self._test_genre_var.get().strip()
        return "" if genre.lower() == _ANY_GENRE.lower() else genre

    def _test_run_options(self) -> Optional[list[str]]:
        """``--seconds``, the HyperSpin options, and ``--cleanup`` as chosen;
        None (after saying why) when the seconds aren't a number."""
        seconds = _whole_number(self._test_seconds_var.get(), 1, 3600)
        if seconds is None:
            self._flash_validation("Seconds per game must be a whole number from 1 to 3600.")
            return None
        args = ["--seconds", str(seconds)]
        if self._test_hs_var.get():
            args.append("--with-hyperspin")
            args += ["--play-intro"] if self._test_intro_var.get() else []
            args += ["--leave-hyperspin-open"] if self._test_leave_hs_var.get() else []
        return args + ["--cleanup", self._test_cleanup()]

    def _test_args(self) -> Optional[list[str]]:
        """``spindoctor test`` arguments for the page's choices (without --apply)."""
        args = ["test"]
        system, pick = self._test_system_var.get().strip(), self._test_pick_var.get()
        genre = self._test_genre()
        typed = {"names": self._test_games_var, "random": self._test_like_var}.get(pick)
        names = [n.strip() for n in typed.get().split("|") if n.strip()] if typed is not None else []
        if pick == "names" and not names:
            self._flash_validation("Type the names of the games to test, or pick another choice.")
            return None
        if self._test_all_var.get():
            args.append("--all-systems")
        elif self._test_systems:
            for name in self._test_systems:
                args += ["--system", name]
        elif system:
            args += ["--system", system]
        elif not (genre or names):
            self._flash_validation("Pick a system in the sidebar or check All systems.")
            return None
        if genre:
            args += ["--genre", genre]
        for name in names:
            args += ["--game", name]
        if pick == "random":
            n = _whole_number(self._test_n_var.get(), 1)
            if n is None:
                self._flash_validation("The number of games must be a whole number, 1 or more.")
                return None
            args += ["--count" if self._test_total_var.get() else "--per-system", str(n)]
        else:
            args.append("--all")
        if self._test_skipped_var.get():
            args.append("--include-skipped")
        if pick == "random":
            # The same seed while the choices stay the same: Launch games then
            # launches the random games Show games listed.
            if getattr(self, "_test_seed", ([], ""))[0] != args:
                self._test_seed = (list(args), self._new_test_seed())
            args += ["--seed", self._test_seed[1]]
        options = self._test_run_options()
        return None if options is None else args + options

    @staticmethod
    def _new_test_seed() -> str:
        return str(random.randrange(1, 1000000))

    def _test_show(self) -> None:
        """List the games Launch games would start, also with Apply changes on."""
        args = self._test_args()
        if args is not None:
            self._test_list(args)

    def _test_run(self) -> None:
        args = self._test_args()
        if args is not None:
            self._test_launch(args)

    def _test_again(self) -> None:
        """Launch only the picked game again."""
        row, options = self._test_row(), self._test_run_options()
        if row is None:
            self._flash_validation("Pick a game in the results first.")
        elif options is not None:
            self._test_launch(["test", "--system", row["System"], "--game", row["Game"]] + options)

    def _test_again_failed(self) -> None:
        if self._test_shown_run is None:
            self._flash_validation("No test runs yet.")
            return
        options = self._test_run_options()
        if options is not None:
            self._test_launch(["test", "--only-failed", "--run", self._test_shown_run.name] + options)

    def _test_continue(self) -> None:
        if self._test_shown_run is not None:
            self._test_launch(["test", "--resume", "--run", self._test_shown_run.name])

    def _test_list(self, args: list[str]) -> None:
        verbose = self._global_verbose_var is not None and self._global_verbose_var.get()
        self._run_cli("spindoctor", args + (["--verbose"] if verbose else []), on_complete=self._test_done)

    def _test_launch(self, args: list[str]) -> None:
        """List the games ``spindoctor ARGS`` picks.  With Apply changes on,
        count them, ask, and launch them."""
        args = list(args)
        if not self._global_apply_var.get():
            self._test_list(args)
            return
        if self._global_verbose_var is not None and self._global_verbose_var.get():
            args.append("--verbose")
        if getattr(self, "_test_counting", False) or self._refused_as_busy():
            return

        def launched(rc: int) -> None:
            if "--seed" in args and rc in (0, 2):
                self._test_seed = ([], "")      # other random games next time
            self._test_done(rc)

        def ask(plan: dict) -> None:
            self._test_counting = False
            self._set_status("Ready.")
            # With no game to launch, the command says why.
            if not any(not g["Reason"] for g in plan["games"]) or self.messagebox.askyesno(
                    "Launch games", self._test_question(plan, failed="--only-failed" in args)):
                self._run_cli("spindoctor", args + ["--apply"], on_complete=launched)

        def failed(_exc: Exception) -> None:
            self._test_counting = False
            self._set_status("Ready.")
            self._run_cli("spindoctor", args, on_complete=self._test_done)      # launches nothing, and says what is wrong

        self._test_counting = True
        self._set_status("Counting the games to launch")
        self._run_background(lambda: self._cli_json(args + ["--json"], timeout=None), ask, failed)

    @staticmethod
    def _test_question(plan: dict, *, failed: bool = False) -> str:
        """What to ask before the games of *plan* (``test --json``) are launched."""
        from .playtime import format_duration

        games = [g for g in plan["games"] if not g["Reason"]]
        n, systems = len(games), sorted({g["System"] for g in games}, key=str.lower)
        where = ", ".join(systems) if len(systems) <= 3 else f"{len(systems)} systems"
        which = f"{n} game{'' if n == 1 else 's'}"
        if plan.get("resumes"):
            text = f"Carry on the test of {plan['resumes']}? It has {which} left"
        elif failed:
            text = f"Launch again the {which} that failed ({where})? That takes"
        else:
            text = f"Launch {which} on {where}? That takes"
        text += (", " if plan.get("resumes") else " ") + f"about {format_duration(plan['about_seconds'])}."
        text += ("\n\nThey open full screen, one after another, so leave the cabinet alone meanwhile. "
                 "Stop ends it at any time, and Stop after this game lets the open game finish first."
                 "\n\nRocketLauncher's play counts are put back after every game, so a test stays out of "
                 "Recently Played and Most Played.")
        if plan.get("cleanup") == "remove":
            text += "\n\nNew files the games create are backed up, then removed."
        return text

    def _test_done(self, _rc: int) -> None:
        self._refresh_test_results()

    def _test_recover(self) -> None:
        def done(rc: int) -> None:
            self._test_done(rc)
            if hasattr(self, "_gm_notice"):
                self._gm_refresh_stages()

        self._run_cli("spindoctor", ["test", "--recover"], on_complete=done)

    def _test_request_stop(self, *, after_game: bool = False) -> bool:
        """Ask the running test to close its game and stop, or with
        *after_game* to stop once that game has its result; False when there's
        no run to ask (a new one may not have begun, and an old one be left)."""
        from . import _testrun, gametest

        run = _testrun.active_run()
        if not run or not run.get("run_dir") or gametest.active_state()[0] != "running":
            return False
        name = _testrun.STOP_AFTER_GAME if after_game else _testrun.STOP_NOW
        try:
            (Path(run["run_dir"]) / name).write_text("", encoding="utf-8")
        except OSError:
            return False
        return True

    def _test_stop_after_game(self) -> None:
        if getattr(self, "_test_run_active", False) and self._test_request_stop(after_game=True):
            self._set_status("Stopping after this game")
        else:
            # Generate Media's recordings use this button too, so name both.
            self._flash_validation("Nothing is launching games: no test run or recording is going.")

    def _stop_test_worker(self, proc) -> None:
        """Give a stopping test run time to close its game and HyperSpin (up to
        25 and 40 seconds more when they don't react), then end it."""
        try:
            grace = load_config().test_close_timeout + 75
        except Exception:  # noqa: BLE001
            grace = 100
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            stop_worker(proc)

    # ── Test games: results ───────────────────────────────────────────────────

    def _read_test_runs(self, shown: Optional[Path], newest: Optional[Path]):
        """Every past run with what it holds, newest first, the one to show
        (*shown*, unless a newer one than *newest* came), and that one's games."""
        from . import _testrun, gametest

        known, self._test_summaries = getattr(self, "_test_summaries", {}), {}
        runs = []
        for folder, info in gametest.list_runs(_testrun.tests_dir(load_config())):
            stamp = []
            for name in ("run.json", "plan.csv", "results.csv"):
                try:
                    found = (folder / name).stat()
                    stamp.append((found.st_mtime_ns, found.st_size))
                except OSError:
                    stamp.append((0, 0))
            kept = known.get(folder)
            summary = kept[1] if kept and kept[0] == stamp else gametest.summarize_run(folder, info)
            self._test_summaries[folder] = (stamp, summary)
            runs.append((folder, {**info, **summary}))
        folders = [folder for folder, _run in runs]
        show = shown if shown in folders and folders[0] == newest else folders[0] if folders else None
        return runs, show, gametest.read_csv(show / "results.csv") if show else [], self._cut_off_text()

    def _refresh_test_results(self) -> None:
        """Fill the list of past runs and the picked run's games, and say when a run was cut off."""
        token = self._test_reading = object()
        newest = self._test_runs[0][0] if self._test_runs else None

        def show(found) -> None:
            if self._test_reading is token:     # not a slower, older reading
                self._show_test_results(*found)

        def failed(exc: Exception) -> None:
            if self._test_reading is token:
                self._test_table.fill([])
                self._test_table.set_empty(f"Couldn't read the past test runs: {exc}")

        shown = self._test_shown_run
        self._run_background(lambda: self._read_test_runs(shown, newest), show, failed)

    def _test_run_picked(self, _event=None) -> None:
        index = self._test_runs_combo.current()
        if 0 <= index < len(self._test_runs):
            self._test_shown_run = self._test_runs[index][0]
            self._refresh_test_results()

    def _show_test_results(self, runs, shown: Optional[Path], rows: list[dict], cut_off: str) -> None:
        self._test_runs, self._test_shown_run = runs, shown
        self._test_notice(cut_off)
        self._test_runs_combo.configure(values=[self._test_run_line(folder, run) for folder, run in runs])
        picked = next((i for i, (folder, _run) in enumerate(runs) if folder == shown), None)
        if picked is None:
            self._test_runs_combo.set("")
        else:
            self._test_runs_combo.current(picked)
        going = getattr(self, "_test_run_active", False)
        if picked is not None and runs[picked][1]["state"] != "finished" and not going:
            self._test_continue_btn.pack(side="right", before=self._test_runs_combo)
        else:
            self._test_continue_btn.pack_forget()

        order = {"FAIL": 0, "WARN": 1, "PASS": 2, "SKIPPED": 3}
        rows = sorted(rows, key=lambda r: (order.get(r.get("Status", ""), 4), r.get("System", ""), r.get("Game", "")))
        self._test_rows, listed, tags = {}, [], {}
        for r in rows:
            iid = f"{r.get('System', '')}|{r.get('Game', '')}"
            while iid in self._test_rows:
                iid += "|"
            self._test_rows[iid] = r
            word, tags[iid] = _TEST_RESULTS.get(r.get("Status", ""), (r.get("Status", ""), ""))
            listed.append((iid, (word, r.get("System", ""), r.get("Game", ""), r.get("Reason", ""))))
        several = len({r.get("System", "") for r in rows}) > 1
        self._test_tree.configure(
            displaycolumns=("status", "system", "game", "reason") if several else ("status", "game", "reason"))
        self._test_table.set_empty("This run has no results yet." if runs else
                                   "No test runs yet. Choose Launch games to start one.")
        self._test_table.fill(listed, tags=tags)
        if listed and not self._test_tree.selection():
            self._test_tree.selection_set(listed[0][0])
        self._show_test_row()

    @staticmethod
    def _test_run_line(folder: Path, run: dict) -> str:
        """One past run in the list: "Today 14:40, MAME, 1 failed of 3"."""
        from . import gametest
        from .gui_parts import day_and_time, name_list

        try:
            when = day_and_time(datetime.fromisoformat(str(run.get("started") or "")))
        except ValueError:
            when = folder.name
        counts, tested = run["counts"], run["tested"]
        bad = [f"{counts[status]} {word}" for status, word in (
            ("FAIL", "failed"), ("WARN", "with a warning" if counts.get("WARN") == 1 else "with warnings"))
            if counts.get(status)]
        if not tested:
            said = "no games launched"
        elif bad:
            said = " and ".join(bad) + f" of {tested}"
        else:
            said = "1 game passed" if tested == 1 else f"all {tested} passed"
        line = ", ".join(filter(None, (when, name_list(run["systems"]), said)))
        if run["state"] != "finished":
            line += f", stopped after {tested} of {run['planned']}"
        if run["damaged"]:
            line += f" ({gametest.damaged_lines(run['damaged'])} left out)"
        return line

    def _test_row(self) -> Optional[dict]:
        picked = self._test_tree.selection()
        return self._test_rows.get(picked[0]) if picked else None

    def _show_test_row(self, _event=None) -> None:
        """Under the table: why the picked game got its result, and what to try."""
        from . import gametest

        row = self._test_row()
        if row is None:
            self._test_why.configure(text="")
            return
        word = _TEST_RESULTS.get(row.get("Status", ""), (row.get("Status", ""), ""))[0]
        after = f" after {row['Seconds']} seconds" if row.get("Seconds") not in (None, "", "0") else ""
        lines = [f"{row.get('Game', '')} on {row.get('System', '')}: {word.lower()}{after}", row.get("Reason", "")]
        fix = gametest.suggested_fix(row)
        if fix:
            lines.append(f"What to try: {fix}")
        if row.get("Doctor"):
            lines.append(f"Also found: {row['Doctor']}")
        # The reason is the first of the details, or begins with it.
        more = [line for line in (row.get("Details") or "").splitlines()
                if line.strip() and not row.get("Reason", "").startswith(line)]
        lines += more[:6] + ([f"{len(more) - 6} more in the report."] if len(more) > 6 else [])
        self._test_why.configure(text="\n".join(line for line in lines if line))

    def _test_open_file(self, column: str, label: str) -> None:
        """Open the file in *column* (Screenshot, Log) of the picked game's row."""
        row = self._test_row()
        if row is None or self._test_shown_run is None:
            self._flash_validation("Pick a game in the results first.")
        elif row.get(column):
            self._open_path(self._test_shown_run / row[column], missing_label=f"The {label}",
                            hint="it was moved or deleted.")
        else:
            self._flash_validation(f"No {label} for {row.get('Game', 'this game')}.")

    def _test_open_screenshot(self, _event=None) -> None:
        self._test_open_file("Screenshot", "screenshot")

    def _test_open_log(self) -> None:
        self._test_open_file("Log", "RocketLauncher log")

    def _test_open_report(self) -> None:
        if self._test_shown_run is None:
            self._flash_validation("No test runs yet.")
            return
        self._open_path(self._test_shown_run / "report.html", missing_label="The report",
                        hint="a run writes it when it ends. Continue finishes one that was cut off.")

    def _test_open_folder(self) -> None:
        if self._test_shown_run is None:
            self._flash_validation("No test runs yet.")
            return
        self._open_path(self._test_shown_run, missing_label="The run folder", hint="it was moved or deleted.")

    # ── Generate Media tab ────────────────────────────────────────────────────

    def _build_genmedia_tab(self, parent):
        from .gui_parts import Fold, Table, menu_button

        self._when_shown("Generate Media", self._gm_refresh_stages)     # History's undo lets a batch wait again
        self._gm_batches: dict[str, dict] = {}
        self._gm_last_put_in: dict = {}
        cfg = load_config()
        frame = self.ttk.Frame(parent, padding=12)
        self._help_text(
            frame,
            text=("Finds what a system is missing the way HyperSpin looks for it, and makes it on this PC, "
                  "without internet. What is made waits in a batch until you put it in, which fills only "
                  "empty places and can be undone. With Apply changes off, each button only lists what it "
                  "would do."),
        ).pack(fill="x", pady=(0, 4))
        self._gm_notice = self._cut_off_notice(frame)

        pick = self.ttk.LabelFrame(frame, text="1. Which games", padding=(8, 4))
        pick.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(pick)
        row.pack(fill="x", pady=(0, 4))
        self._gm_system_var = self.tk.StringVar()
        self._gm_all_var = self.tk.BooleanVar(value=False)
        self._sidebar_system_row(row, self._gm_system_var, all_var=self._gm_all_var).pack(side="left")
        self.ttk.Checkbutton(row, text="All systems", variable=self._gm_all_var).pack(side="left", padx=(12, 0))
        row = self.ttk.Frame(pick)
        row.pack(fill="x", pady=(0, 4))
        self.ttk.Label(row, text="Only these games").pack(side="left")
        self._gm_games_var = self.tk.StringVar()
        self._gm_games_combo = self.ttk.Combobox(row, textvariable=self._gm_games_var, width=24)
        self._gm_games_combo.bind("<Return>", lambda _e: self._gm_list())
        self._last_game_button(row, "_gm_games_combo").pack(side="right")
        self._gm_games_combo.pack(side="left", fill="x", expand=True, padx=6)
        self._help_text(
            pick, text="Leave it empty for every game that is missing something. Put | between two names. "
                       "* stands for any text, and ? for one letter: orbit | pix*",
        ).pack(fill="x")
        row = self.ttk.Frame(pick)
        row.pack(fill="x", pady=(0, 2))
        self.ttk.Button(row, text="Show what's missing", command=self._gm_list).pack(side="left")
        self._gm_details_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Name the games", variable=self._gm_details_var).pack(side="left", padx=8)

        box = self.ttk.LabelFrame(frame, text="2. What to make", padding=(8, 4))
        box.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 6))
        self._gm_make_var = self.tk.StringVar(value="wheels")
        for i, (kind, text) in enumerate(_GM_KINDS):
            self.ttk.Radiobutton(row, text=text, value=kind, variable=self._gm_make_var,
                                 command=self._gm_kind_picked).grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 16))
        self._gm_kind_boxes = {}        # the options of each kind, of which only one's show
        options = self.ttk.Frame(box)
        options.pack(fill="x")
        for name, build in (("menu", self._build_gm_menu_choice), ("design", self._build_gm_title_designer),
                            ("video", self._build_gm_menu_video), ("record", self._build_gm_recording),
                            ("launch", self._build_gm_launch_screens), ("placeholders", self._build_gm_placeholders)):
            self._gm_kind_boxes[name] = self.ttk.Frame(options)
            build(self._gm_kind_boxes[name])
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(4, 0))
        self._gm_copy_var = self.tk.BooleanVar(value=True)
        self._gm_copy_box = self.ttk.Checkbutton(row, text="Reuse pictures on this PC", variable=self._gm_copy_var)
        self._gm_again_var = self.tk.BooleanVar(value=False)
        self._gm_again_box = self.ttk.Checkbutton(row, text="Also games that have one", variable=self._gm_again_var)
        self._gm_again_box.pack(side="left")
        self._gm_hidden_var = self.tk.BooleanVar(value=False)
        self._gm_more = Fold(self, box, "More options")
        for name, build in (("more wheels", self._build_gm_more_wheels), ("more record", self._build_gm_more_recording),
                            ("more placeholders", self._build_gm_more_placeholders)):
            self._gm_kind_boxes[name] = self.ttk.Frame(self._gm_more.body)
            build(self._gm_kind_boxes[name])
        self._gm_make_row = self.ttk.Frame(box)
        self._gm_make_row.pack(fill="x", pady=(8, 2))
        self._gm_make_btn = self.ttk.Button(self._gm_make_row, style="Main.TButton", command=self._gm_make)
        self._gm_make_btn.pack(side="left")
        self._gm_putin_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(self._gm_make_row, text="Put in as soon as it's made",
                             variable=self._gm_putin_var).pack(side="left", padx=10)
        # Empty, and no taller than that, while nothing is recorded or left to record.
        row = self.ttk.Frame(box, height=1)
        row.pack(fill="x")
        self._gm_resume_row = self.ttk.Frame(row)
        self.ttk.Button(self._gm_resume_row, text="Continue last recording",
                        command=self._gm_resume).pack(side="left", padx=(0, 6))
        self._gm_resume_label = self._responsive_label(self._gm_resume_row, text="")
        self._gm_resume_label.configure(style="Dim.TLabel")
        self._gm_resume_label.pack(side="left", fill="x", expand=True)
        row = self.ttk.Frame(box, height=1)
        row.pack(fill="x")
        self._gm_stop_btn = self.ttk.Button(row, text="Stop after this game", command=self._test_stop_after_game)

        box = self.ttk.LabelFrame(frame, text="3. Check and put in", padding=(8, 4))
        box.pack(fill="x", pady=(0, 8))
        self._gm_table = Table(
            self, box, (("made", "Made", 118), ("what", "What", 118), ("systems", "Systems", 104, True),
                        ("files", "Files", 44), ("state", "State", 72)),
            height=7, empty="Reading…")
        self._gm_table.frame.pack(fill="x", pady=(0, 6))
        self._gm_tree = self._gm_table.tree
        self._gm_tree.bind("<Double-Button-1>", lambda _e: self._gm_tree.selection() and self._gm_review())
        self._gm_tree.bind("<Return>", lambda _e: self._gm_review())
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 6))
        self.ttk.Button(row, text="Look at it", command=self._gm_review).pack(side="left")
        self._gm_put_btn = self.ttk.Button(row, style="Main.TButton", command=self._gm_put_in)
        self._gm_put_btn.pack(side="left", padx=6)
        self._gm_put_all_btn = self.ttk.Button(row, command=self._gm_put_in_all)
        self._gm_put_all_btn.pack(side="left")
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 4))
        self.ttk.Button(row, text="Open folder", command=self._gm_open_folder).pack(side="left")
        menu_button(self, row, "Undo", self._gm_undo_items).pack(side="left", padx=6)
        self.ttk.Button(row, text="Delete batch…", command=self._gm_delete).pack(side="left")
        self._gm_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Replace what the games already have",
                             variable=self._gm_overwrite_var).pack(anchor="w")
        self._gm_put_only_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Put in only the games named in step 1",
                             variable=self._gm_put_only_var).pack(anchor="w")
        self._help_text(
            box,
            text="Put in all waiting takes every batch that isn't in yet. Each game then gets the best file of "
                 "them all: a real one before a drawn title or a placeholder, a video before a picture, then the "
                 "newest. Replacing says how many files it replaces, and asks. The old files are kept, and Undo "
                 "puts them back. A placeholder never replaces a real video or picture.",
        ).pack(fill="x", pady=(4, 0))

        self._gm_restore_settings(cfg)
        self._global_apply_var.trace_add("write", lambda *_a: self._gm_label_buttons())
        self._gm_kind_picked()
        self._show_stop_after_game()
        self._gm_system_changed()
        self._gm_refresh_stages()
        return frame

    # ── Generate Media: each kind's options ──────────────────────────────────

    def _build_gm_menu_choice(self, box) -> None:
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 4))
        self._gm_menu_what_var = self.tk.StringVar(value="logo")
        for value, text in (("logo", "The system's logo"), ("video", "The system's video")):
            self.ttk.Radiobutton(row, text=text, value=value, variable=self._gm_menu_what_var,
                                 command=self._gm_kind_picked).pack(side="left", padx=(0, 16))

    def _build_gm_menu_video(self, box) -> None:
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 2))
        self._gm_menu_from_var = self.tk.StringVar(value="8")
        self.ttk.Label(row, text="Start each clip at").pack(side="left")
        self.ttk.Spinbox(row, from_=0, to=600, width=5, textvariable=self._gm_menu_from_var).pack(side="left", padx=4)
        self.ttk.Label(row, text="seconds into the game's video").pack(side="left")
        self._gm_menu_wide_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Wide (16:9), for a theme whose video fills the screen",
                             variable=self._gm_menu_wide_var).pack(anchor="w")
        self._help_text(
            box, text="A few seconds of 8 of the system's own videos, one after another, for its place on the "
                      "Main Menu. Put its recordings in first. Start the clips later when the recordings open "
                      "on menus. Wide makes it 1280x720 instead of 640x480, for a theme like the blank one "
                      "Theme Fill installs.",
        ).pack(fill="x")

    def _build_gm_recording(self, box) -> None:
        warning = self._responsive_label(
            box, text="Games open full screen: leave the cabinet alone while it records. Any key, panel button, or "
                      "mouse click stops it, except one on Stop after this game. It won't start while HyperSpin or "
                      "a game is open.")
        warning.configure(style="Warn.TLabel")
        warning.pack(fill="x", pady=(0, 4))
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 2))
        self._gm_count_var = self.tk.StringVar(value="5")
        self._gm_seconds_var = self.tk.StringVar(value="35")
        self._gm_sound_var = self.tk.BooleanVar(value=True)
        self.ttk.Label(row, text="Games at most").pack(side="left")
        number = self.ttk.Spinbox(row, from_=1, to=100000, width=6, textvariable=self._gm_count_var)
        number.pack(side="left", padx=(4, 12))
        self._gm_video_only = self.ttk.Frame(row)
        self.ttk.Label(self._gm_video_only, text="Seconds each").pack(side="left")
        seconds = self.ttk.Spinbox(self._gm_video_only, from_=5, to=600, width=5, textvariable=self._gm_seconds_var)
        seconds.pack(side="left", padx=(4, 12))
        self.ttk.Checkbutton(self._gm_video_only, text="Sound", variable=self._gm_sound_var).pack(side="left")
        for entry in (number, seconds):
            entry.bind("<Return>", lambda _e: self._gm_make())

    def _build_gm_more_recording(self, box) -> None:
        self._gm_wait_var = self.tk.StringVar(value="20")
        self._gm_settle_var = self.tk.StringVar(value="40")
        self._gm_minutes_var = self.tk.StringVar(value="30")
        grid = self.ttk.Frame(box)
        grid.pack(fill="x")
        for i, (label, var, low, high, after) in enumerate((
                ("Let the game run for", self._gm_wait_var, 1, 600, "seconds first"),
                ("Wait for a moving picture", self._gm_settle_var, 0, 600, "seconds more at most"),
                ("Stop after", self._gm_minutes_var, 0, 10000, "minutes (0 = don't)"))):
            self.ttk.Label(grid, text=label).grid(row=i, column=0, sticky="w", pady=1)
            self.ttk.Spinbox(grid, from_=low, to=high, width=6, textvariable=var).grid(row=i, column=1, padx=6, pady=1)
            self.ttk.Label(grid, text=after).grid(row=i, column=2, sticky="w", pady=1)
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Picture").pack(side="left")
        self._gm_crop_var = self.tk.StringVar(value=_GM_CROPS["auto"])
        self.ttk.Combobox(row, textvariable=self._gm_crop_var, state="readonly", width=20,
                          values=tuple(_GM_CROPS.values())).pack(side="left", padx=(6, 12))
        self.ttk.Label(row, text="Size").pack(side="left")
        self._gm_record_size_var = self.tk.StringVar(value="640x480")
        self.ttk.Combobox(row, textvariable=self._gm_record_size_var, state="readonly", width=9,
                          values=("640x480", "1280x720")).pack(side="left", padx=6)
        self._gm_part_copy_var = self.tk.BooleanVar(value=True)
        self._gm_skip_stills_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Later disks and sides get the first one's video",
                             variable=self._gm_part_copy_var).pack(anchor="w")
        self._gm_skip_stills_box = self.ttk.Checkbutton(box, text="Skip games that have a screenshot",
                                                        variable=self._gm_skip_stills_var)
        self._gm_skip_stills_box.pack(anchor="w")
        self.ttk.Checkbutton(box, text="Also games the wheel hides", variable=self._gm_hidden_var).pack(anchor="w")
        grid = self.ttk.Frame(box)
        grid.pack(fill="x", pady=2)
        grid.columnconfigure(1, weight=1)
        self._gm_press_var, self._gm_play_var = self.tk.StringVar(), self.tk.StringVar()
        self._gm_keys_file_var = self.tk.StringVar()
        for i, (label, var) in enumerate((("Press these keys", self._gm_press_var), ("Play with", self._gm_play_var),
                                          ("Games' own keys (file)", self._gm_keys_file_var))):
            self.ttk.Label(grid, text=label).grid(row=i, column=0, sticky="w", pady=1)
            self.ttk.Entry(grid, textvariable=var, width=20).grid(row=i, column=1, sticky="ew", padx=6, pady=1)
        self.ttk.Button(grid, text="Browse…", command=self._gm_browse_keys_file).grid(row=2, column=2)
        self._help_text(
            box, text="Leave these empty for games that show their own demo. For games that do nothing until "
                      "played, such as handheld games and many computer games: Press these keys, as SECONDS:KEY "
                      "after the game opens, like 3:Enter for Start, or 2:5 3:1 for a coin and Start. Play with "
                      "presses its keys at random while it records, like Up Down Left Right A B. Join keys with "
                      "+ to hold them together, like 2:Left+R. Click@X%,Y% clicks that point of the game's "
                      "window, in percent across and down (a tap on a DS, 3DS, or Vita touch screen), like "
                      "30:Click@50%,75%. RightClick@ uses the right button.",
        ).pack(fill="x")
        self._help_text(
            box, text="Games' own keys is a text file with one game per line: its name or title, then --press and "
                      "--play as above, like: mcompgin --press 2:D --play \"A B C D\". Those games get their own "
                      "keys, and the rest get the fields above.",
        ).pack(fill="x")

    def _build_gm_more_wheels(self, box) -> None:
        self._gm_redraw_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Draw again the titles SpinDoctor drew before",
                             variable=self._gm_redraw_var).pack(anchor="w")
        self.ttk.Checkbutton(box, text="Also games the wheel hides (they appear once they have a picture)",
                             variable=self._gm_hidden_var).pack(anchor="w")
        self.ttk.Button(box, text="Remove the drawn pictures…",
                        command=lambda: self._gm_remove("drawn")).pack(anchor="w", pady=(4, 0))
        self._help_text(
            box, text="Titles SpinDoctor drew stay as they are unless you draw them again. Real pictures are "
                      "never drawn over, unless Also games that have one is checked.",
        ).pack(fill="x")

    def _build_gm_placeholders(self, box) -> None:
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 2))
        self._gm_kind_var = self.tk.StringVar(value="clip")
        for value, label in (("clip", '"No video found" clip'), ("picture", '"No screenshot found" picture')):
            self.ttk.Radiobutton(row, text=label, value=value, variable=self._gm_kind_var).pack(
                side="left", padx=(0, 12))
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 2))
        self.ttk.Label(row, text="Background").pack(side="left")
        self._gm_background_var = self.tk.StringVar(value="blue")
        self.ttk.Combobox(row, textvariable=self._gm_background_var, state="readonly", width=6,
                          values=("blue", "snow")).pack(side="left", padx=6)
        self._help_text(
            box, text="For games with no video and no picture. A placeholder carries the game's title. The game "
                      "still counts as missing its video, and a real one replaces the placeholder.",
        ).pack(fill="x")

    def _build_gm_more_placeholders(self, box) -> None:
        row = self.ttk.Frame(box)
        row.pack(fill="x")
        self.ttk.Button(row, text="New \"No Video\" clip for every system", command=self._gm_frontend).pack(side="left")
        self.ttk.Button(row, text="Remove placeholders…", command=self._gm_remove).pack(side="left", padx=6)
        self._help_text(
            box, text="HyperSpin plays one clip of its own, No Video.flv, for every game without a video. A new "
                      "one covers the whole cabinet with one file.",
        ).pack(fill="x")

    def _build_gm_launch_screens(self, box) -> None:
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=(0, 2))
        self.ttk.Label(row, text="Background").pack(side="left")
        self._gm_launch_picture_var = self.tk.StringVar()
        self.ttk.Button(row, text="Folder…", command=self._gm_browse_launch_folder).pack(side="right")
        self.ttk.Button(row, text="Picture…", command=self._gm_browse_launch_picture).pack(side="right", padx=4)
        self.ttk.Entry(row, textvariable=self._gm_launch_picture_var, width=20).pack(
            side="left", fill="x", expand=True, padx=6)
        hint = self._responsive_label(box, text="Empty uses each game's own picture. Picture gives one for every "
                                                "game, and Folder one for each game named like it.")
        hint.configure(style="Dim.TLabel")
        hint.pack(fill="x", pady=(0, 2))
        row = self.ttk.Frame(box)
        row.pack(fill="x")
        self._gm_launch_art_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(row, text="Box and cartridge", variable=self._gm_launch_art_var).pack(side="left")
        self._gm_launch_wheel_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(row, text="Also the system's own screen",
                             variable=self._gm_launch_wheel_var).pack(side="left", padx=12)
        self._help_text(
            box, text="The screen RocketLauncher shows while a game starts: the game's picture, blurred and "
                      "darkened, with its wheel picture at the top and its box and cartridge at the bottom left. "
                      "The picture is the game's background picture, else its screenshot, else a frame of its "
                      "video. They go in RocketLauncher's Media\\Fade folder.",
        ).pack(fill="x")

    def _gm_draws_logo(self) -> bool:
        return self._gm_make_var.get() == "menu" and self._gm_menu_what_var.get() == "logo"

    def _gm_kind_picked(self) -> None:
        """Show the picked kind's own options, and no other's."""
        kind = self._gm_make_var.get()
        if kind != getattr(self, "_gm_shown_kind", kind):
            self._gm_again_var.set(False)       # it was about the kind shown before
        self._gm_shown_kind = kind
        logo = self._gm_draws_logo()
        shown = {"wheels": ("design", "more wheels"), "menu": ("menu", "design" if logo else "video"),
                 "videos": ("record", "more record"), "screenshots": ("record", "more record"),
                 "launch": ("launch",), "placeholders": ("placeholders", "more placeholders")}[kind]
        for name, box in self._gm_kind_boxes.items():
            box.pack_forget()
        for name in shown:
            self._gm_kind_boxes[name].pack(fill="x")
        if any(name.startswith("more ") for name in shown):
            self._gm_more.frame.pack(fill="x", before=self._gm_make_row)
        else:
            self._gm_more.frame.pack_forget()
        if kind == "wheels":
            self._gm_copy_box.pack(side="left", padx=(0, 16), before=self._gm_again_box)
        else:
            self._gm_copy_box.pack_forget()
        self._gm_again_box.configure(text={"menu": f"Also when the system has a {'logo' if logo else 'video'}",
                                           "placeholders": "Make again the ones that are there"}.get(
                                               kind, "Also games that have one"))
        if kind == "videos":
            self._gm_video_only.pack(side="left")
            self._gm_skip_stills_box.state(["!disabled"])
        else:
            self._gm_video_only.pack_forget()
            self._gm_skip_stills_box.state(["disabled"])
        self._gm_show_resume()
        self._gm_show_options_hint()
        self._gm_label_buttons()
        if "design" in shown:
            self._gm_preview_soon()

    def _gm_show_options_hint(self) -> None:
        """Name, on the closed fold, what it holds, or the keys it will press."""
        if self._gm_make_var.get() in ("videos", "screenshots"):
            keys = [text.format(var.get().strip()) for var, text in (
                (self._gm_press_var, "presses {}"), (self._gm_play_var, "plays with {}"),
                (self._gm_keys_file_var, "games' own keys from {}")) if var.get().strip()]
            hint = ", ".join(keys) or "Waits, picture, size, and keys"
        else:
            hint = {"wheels": "Drawing again, hidden games, and cleaning up",
                    "placeholders": "HyperSpin's own \"No Video\" clip, and cleaning up"}.get(self._gm_make_var.get(), "")
        self._gm_more.set_hint(hint)

    def _gm_label_buttons(self) -> None:
        apply = bool(self._global_apply_var.get())
        kind = self._gm_make_var.get()
        if kind == "menu":
            kind = "logo" if self._gm_draws_logo() else "video"
        for button, (show, do) in ((self._gm_make_btn, _GM_MAKES[kind]),
                                   (self._gm_put_btn, ("Show what goes in", "Put in")),
                                   (self._gm_put_all_btn, ("Show all waiting", "Put in all waiting"))):
            button.configure(text=do if apply else show)

    def _gm_make(self) -> None:
        """The main button: make what is picked in step 2."""
        kind = self._gm_make_var.get()
        if kind == "wheels" or self._gm_draws_logo():
            self._gm_wheel_pictures()
        else:
            {"videos": self._gm_record, "screenshots": self._gm_record, "menu": self._gm_menu_video,
             "launch": self._gm_launch_screens, "placeholders": self._gm_placeholders}[kind]()

    def _gm_system_changed(self) -> None:
        """Another system in the sidebar: its games to pick from, and its name in the preview."""
        self._gm_preview_soon()
        system = self._gm_system_var.get().strip()

        def show(games: list) -> None:
            if system == self._gm_system_var.get().strip():
                self._gm_games_combo.configure(values=games)
                self._refresh_last_game_buttons()

        self._run_background(lambda: self._load_games_for_system(system) if system else [], show, lambda _exc: None)

    # ── Generate Media: settings kept between starts ─────────────────────────

    def _gm_recording_settings(self) -> dict:
        """Each recording setting kept in ``config.gui_gm_recording``: its
        variable, and what reads a saved text (None for one that isn't valid)."""
        def number(low, high):
            return lambda text: text if _whole_number(text, low, high) is not None else None

        def one_of(*texts):
            return lambda text: text if text in texts else None

        flag = {"yes": True, "no": False}.get
        return {
            "count": (self._gm_count_var, number(1, 100000)), "seconds": (self._gm_seconds_var, number(5, 600)),
            "wait": (self._gm_wait_var, number(1, 600)), "settle": (self._gm_settle_var, number(0, 600)),
            "minutes": (self._gm_minutes_var, number(0, 10000)),
            "sound": (self._gm_sound_var, flag), "skip_stills": (self._gm_skip_stills_var, flag),
            "part_copy": (self._gm_part_copy_var, flag), "crop": (self._gm_crop_var, _GM_CROPS.get),
            "size": (self._gm_record_size_var, one_of("640x480", "1280x720")),
            "press": (self._gm_press_var, str), "play": (self._gm_play_var, str),
            "keys_file": (self._gm_keys_file_var, str),
        }

    def _gm_recording_to_save(self) -> "dict[str, str]":
        saved = {}
        for name, (var, _read) in self._gm_recording_settings().items():
            value = var.get()
            saved[name] = ("yes" if value else "no") if isinstance(value, bool) else str(value)
        saved["crop"] = self._gm_crop()
        return saved

    def _gm_design_to_save(self) -> "dict[str, str]":
        font = self._gm_font_var.get()
        return {
            "style": self._gm_style_var.get(), "font": "" if font == self._GM_DEFAULT_FONT else font,
            "font_file": str(self._gm_font_paths.get(font, "")), "effect": self._gm_effect_var.get(),
            **{where: var.get() for where, var in zip(("top", "middle", "bottom"), self._gm_color_vars)},
            "glow": self._gm_glow_color_var.get(),
        }

    def _gm_restore_settings(self, cfg) -> None:
        """Start with the title design and recording settings used last, and
        save them whenever they change.  One that isn't valid is left at its default."""
        from . import titleart

        saved = cfg.gui_gm_recording if isinstance(cfg.gui_gm_recording, dict) else {}
        for name, (var, read) in self._gm_recording_settings().items():
            value = read(saved[name]) if isinstance(saved.get(name), str) else None
            if value is not None:
                var.set(value)
        saved = cfg.gui_gm_title_design if isinstance(cfg.gui_gm_title_design, dict) else {}
        saved = {name: text for name, text in saved.items() if isinstance(text, str)}
        if saved.get("style") in titleart.STYLES:
            self._gm_style_var.set(saved["style"])
            self._gm_style_picked()
        for var, name in zip([*self._gm_color_vars, self._gm_glow_color_var], ("top", "middle", "bottom", "glow")):
            try:
                var.set(titleart.color_text(titleart.parse_color(saved.get(name, ""))))
            except titleart.TitleArtError:
                continue
        if saved.get("effect") in titleart.EFFECTS:
            self._gm_effect_var.set(saved["effect"])
        if saved.get("font") and saved.get("font_file") and Path(saved["font_file"]).is_file():
            self._gm_font_paths = {saved["font"]: Path(saved["font_file"])}
            self._gm_font_var.set(saved["font"])
        self._gm_paint_color_buttons()

        self._gm_saved = (self._gm_design_to_save(), self._gm_recording_to_save())
        self._gm_save_job = None
        for var in (self._gm_style_var, self._gm_font_var, *self._gm_color_vars, self._gm_effect_var,
                    self._gm_glow_color_var, *(var for var, _read in self._gm_recording_settings().values())):
            var.trace_add("write", lambda *_a: self._gm_save_soon())
        for var in (self._gm_press_var, self._gm_play_var, self._gm_keys_file_var):
            var.trace_add("write", lambda *_a: self._gm_show_options_hint())

    def _gm_save_soon(self) -> None:
        if self._gm_save_job is not None:
            self.root.after_cancel(self._gm_save_job)
        self._gm_save_job = self.root.after(700, self._gm_save_settings)

    def _gm_save_settings(self) -> None:
        """Save the title design and recording settings that changed."""
        if getattr(self, "_gm_save_job", None) is None:
            return
        self.root.after_cancel(self._gm_save_job)
        self._gm_save_job = None
        now = (self._gm_design_to_save(), self._gm_recording_to_save())
        for key, before, value in zip(("gui_gm_title_design", "gui_gm_recording"), self._gm_saved, now):
            if value != before:
                self._persist_meta_pref(key, value)
        self._gm_saved = now

    def _gm_crop(self) -> str:
        """The ``--crop`` value for the words picked."""
        picked = self._gm_crop_var.get()
        return next((crop for crop, words in _GM_CROPS.items() if words == picked), "auto")

    # ── Generate Media: making ───────────────────────────────────────────────

    def _gm_typed_games(self) -> list[str]:
        return [name.strip() for name in self._gm_games_var.get().split("|") if name.strip()]

    def _gm_selection(self, *, all_systems: bool = True) -> Optional[list[str]]:
        """``--system`` / ``--all`` and ``--game`` arguments, or None (after
        saying why) without a system."""
        args: list[str] = []
        system = self._gm_system_var.get().strip()
        if self._gm_all_var.get() and not all_systems:
            self._flash_validation("Recording does one system at a time: uncheck All systems.")
            return None
        if self._gm_all_var.get():
            args.append("--all")
        elif system:
            args += ["--system", system]
        else:
            self._flash_validation("Pick a system in the sidebar"
                                   + (" or check All systems." if all_systems else " to record."))
            return None
        for name in self._gm_typed_games():
            args += ["--game", name]
        return args

    def _gm_run(self, args: list[str], *, apply: bool = True) -> None:
        """Run ``spindoctor generate-media``, with ``--apply`` when it is on."""
        args = ["generate-media"] + args
        live = apply and bool(self._global_apply_var.get())
        verbose = getattr(self, "_global_verbose_var", None)
        if (verbose is not None and verbose.get()
                and args[1] in ("wheel-pictures", "record", "placeholders", "launch-screens", "put-in")):
            args.append("--verbose")
        if (live and args[1] in ("wheel-pictures", "record", "placeholders", "menu-video", "launch-screens")
                and self._gm_putin_var.get()):
            args.append("--put-in")
        if live:
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=self._gm_done)

    def _gm_goes_in_over(self) -> bool:
        """Whether what is made now replaces what the games have as soon as it is made."""
        return bool(self._gm_again_var.get() and self._gm_putin_var.get() and self._global_apply_var.get())

    def _gm_again_args(self, what: str) -> Optional[list[str]]:
        """``--overwrite`` when *what* is made also where there is one, ``[]``
        when not, or None when that would replace some at once and the user
        doesn't want it."""
        if not self._gm_again_var.get():
            return []
        if self._gm_goes_in_over() and not self.messagebox.askyesno(
            "Replace media",
            f"The new {what} go in as soon as they are made, and replace the ones there are now. The old files "
            "are kept, and Undo puts them back.\n\nMake them?",
        ):
            return None
        return ["--overwrite"]

    def _gm_done(self, _rc: int) -> None:
        self._gm_refresh_stages()

    def _gm_list(self) -> None:
        args = self._gm_selection()
        if args is not None:
            self._gm_run(["list"] + args + (["--details"] if self._gm_details_var.get() else []), apply=False)

    # ── Generate Media: title designer ───────────────────────────────────────

    _GM_DEFAULT_FONT = "(heavy default)"
    _GM_BACKGROUNDS = ("Dark and light", "Dark", "Light", "Checkerboard")

    def _build_gm_title_designer(self, box) -> None:
        """How a title is drawn (style, any installed font, own colors, an
        effect), with a live preview."""
        from . import titleart

        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Style").pack(side="left")
        self._gm_style_var = self.tk.StringVar(value=titleart.DEFAULT_STYLE)
        style_box = self.ttk.Combobox(row, textvariable=self._gm_style_var, state="readonly", width=8,
                                      values=tuple(titleart.STYLES))
        style_box.pack(side="left", padx=6)
        style_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_style_picked())
        self.ttk.Label(row, text="Font").pack(side="left", padx=(8, 0))
        self._gm_font_var = self.tk.StringVar(value=self._GM_DEFAULT_FONT)
        self._gm_font_paths: dict = {}
        self._gm_font_box = self.ttk.Combobox(row, textvariable=self._gm_font_var, state="readonly", width=20,
                                              values=(self._GM_DEFAULT_FONT,), postcommand=self._gm_load_fonts)
        self._gm_font_box.pack(side="left", padx=6)
        self._gm_font_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_preview_soon())
        self.ttk.Label(row, text="Effect").pack(side="left", padx=(8, 0))
        self._gm_effect_var = self.tk.StringVar(value=titleart.default_effect(titleart.DEFAULT_STYLE))
        effect_box = self.ttk.Combobox(row, textvariable=self._gm_effect_var, state="readonly", width=7,
                                       values=titleart.EFFECTS)
        effect_box.pack(side="left", padx=(6, 0))
        effect_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_paint_color_buttons() or self._gm_preview_soon())
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Colors").pack(side="left", padx=(0, 4))
        self._gm_color_vars = [self.tk.StringVar() for _ in range(3)]
        self._gm_color_buttons = []
        for i, where in enumerate(("Top", "Middle", "Bottom")):
            button = self.tk.Button(row, text=where, width=7, relief="raised", cursor="hand2",
                                    command=lambda i=i: self._gm_pick_color(i))
            button.pack(side="left", padx=2)
            self._gm_color_buttons.append(button)
        self._gm_glow_color_var = self.tk.StringVar(value="#00ffe2")
        self._gm_glow_button = self.tk.Button(row, text="Glow color", width=10, relief="raised", cursor="hand2",
                                              command=self._gm_pick_glow_color)
        self._gm_glow_button.pack(side="left", padx=2)
        row = self.ttk.Frame(box)
        row.pack(fill="x", pady=2)
        self.ttk.Label(row, text="Preview with").pack(side="left")
        self._gm_preview_text_var = self.tk.StringVar(value="")
        entry = self.ttk.Entry(row, textvariable=self._gm_preview_text_var, width=14)
        entry.pack(side="left", padx=6)
        entry.bind("<KeyRelease>", lambda _e: self._gm_preview_soon())
        # Named for what it is: with help text off (View menu) this label is all that explains it.
        self.ttk.Label(row, text="Background (preview only)").pack(side="left")
        self._gm_background_choice_var = self.tk.StringVar(value=self._GM_BACKGROUNDS[0])
        background_box = self.ttk.Combobox(row, textvariable=self._gm_background_choice_var, state="readonly",
                                           width=13, values=self._GM_BACKGROUNDS)
        background_box.pack(side="left", padx=6)
        background_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_preview_soon())
        # Its own line: a wrapping help label packed beside other widgets in a row gets no width to show in.
        self._help_text(box, text="The background is only for the preview: the picture itself is see-through, "
                                  "and shows on the theme behind it.").pack(fill="x")
        self._gm_preview_label = self.ttk.Label(box, justify="left")
        self._gm_preview_label.pack(anchor="w", pady=(2, 4))
        box.bind("<Configure>", lambda event: self._gm_preview_label.configure(
            wraplength=max(200, event.width - 8)), add="+")
        self._gm_preview_job = None
        self._gm_preview_image = None
        self._gm_style_picked()

    def _gm_style_picked(self) -> None:
        """A style fills in its own colors and effect, to change from there."""
        from . import titleart

        style = self._gm_style_var.get() or titleart.DEFAULT_STYLE
        for var, rgb in zip(self._gm_color_vars, titleart.STYLES.get(style, titleart.STYLES["chrome"])):
            var.set(titleart.color_text(rgb))
        self._gm_effect_var.set(titleart.default_effect(style))
        glow = titleart.GLOWS.get(style)
        self._gm_glow_color_var.set(titleart.color_text(glow) if glow else self._gm_color_vars[1].get())
        self._gm_paint_color_buttons()
        self._gm_preview_soon()

    @staticmethod
    def _gm_text_color(hex_color: str) -> str:
        """Black or white, whichever reads on *hex_color*."""
        try:
            r, g, b = (int(hex_color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            return "black"
        return "black" if 0.299 * r + 0.587 * g + 0.114 * b > 140 else "white"

    def _gm_paint_color_buttons(self) -> None:
        """Each color button shows its color; the glow color only matters with a glow."""
        for button, var in zip(getattr(self, "_gm_color_buttons", []), self._gm_color_vars):
            button.configure(bg=var.get(), activebackground=var.get(), fg=self._gm_text_color(var.get()))
        glow_button = getattr(self, "_gm_glow_button", None)
        if glow_button is not None:
            color = self._gm_glow_color_var.get()
            glow_button.configure(bg=color, activebackground=color, fg=self._gm_text_color(color),
                                  state="normal" if self._gm_effect_var.get() == "glow" else "disabled")

    def _gm_ask_color(self, current: str, title: str) -> str:
        """Tk's own color dialog (the native one on Windows): the chosen #rrggbb, or "" when canceled."""
        try:
            picked = self.root.tk.call("tk_chooseColor", "-initialcolor", current, "-title", title,
                                       "-parent", str(self.root))
        except self.tk.TclError:
            picked = self.root.tk.call("tk_chooseColor", "-title", title, "-parent", str(self.root))
        return str(picked or "")

    def _gm_pick_color(self, i: int) -> None:
        color = self._gm_ask_color(self._gm_color_vars[i].get(), ("Top", "Middle", "Bottom")[i] + " letter color")
        if color:
            self._gm_color_vars[i].set(color)
            self._gm_paint_color_buttons()
            self._gm_preview_soon()

    def _gm_pick_glow_color(self) -> None:
        color = self._gm_ask_color(self._gm_glow_color_var.get(), "Glow color")
        if color:
            self._gm_glow_color_var.set(color)
            self._gm_paint_color_buttons()
            self._gm_preview_soon()

    def _gm_load_fonts(self) -> None:
        """Every font installed on this PC, read the first time the list opens."""
        from . import titleart

        if getattr(self, "_gm_fonts_read", False) or not titleart.pillow_available():
            return
        try:
            self._gm_font_paths = {**titleart.installed_fonts(), **self._gm_font_paths}
        except titleart.TitleArtError:
            return
        self._gm_fonts_read = True
        self._gm_font_box.configure(
            values=(self._GM_DEFAULT_FONT,) + tuple(sorted(self._gm_font_paths, key=str.casefold)))

    def _gm_title_look(self):
        """``(style, font path or None, colors, effect, glow color)`` as chosen."""
        from . import titleart

        style = self._gm_style_var.get() or titleart.DEFAULT_STYLE
        font = self._gm_font_paths.get(self._gm_font_var.get()) if self._gm_font_var.get() != self._GM_DEFAULT_FONT else None
        colors = tuple(titleart.parse_color(v.get()) for v in self._gm_color_vars)
        effect = self._gm_effect_var.get() or titleart.default_effect(style)
        glow = titleart.parse_color(self._gm_glow_color_var.get()) if effect == "glow" else None
        return style, font, colors, effect, glow

    def _gm_look_args(self) -> list[str]:
        """``--style`` and only what differs from it: ``--font``, ``--colors``, ``--effect``, ``--glow-color``."""
        from . import titleart

        style, font, colors, effect, glow = self._gm_title_look()
        args = ["--style", style]
        if font is not None:
            args += ["--font", str(font)]
        if colors != titleart.STYLES[style]:
            args += ["--colors", ",".join(titleart.color_text(c) for c in colors)]
        if effect != titleart.default_effect(style):
            args += ["--effect", effect]
        if glow is not None and glow != titleart.GLOWS.get(style, colors[1]):
            args += ["--glow-color", titleart.color_text(glow)]
        return args

    def _gm_preview_soon(self) -> None:
        if getattr(self, "_gm_preview_label", None) is None or not self._gm_kind_boxes["design"].winfo_manager():
            return
        if self._gm_preview_job is not None:
            self.root.after_cancel(self._gm_preview_job)
        self._gm_preview_job = self.root.after(150, self._gm_preview)

    def _gm_preview_background(self, size):
        """What the preview is drawn on (never part of the picture)."""
        from PIL import Image

        dark, light = (20, 26, 48, 255), (150, 160, 176, 255)
        choice = self._gm_background_choice_var.get()
        back = Image.new("RGBA", size, light if choice == "Light" else dark)
        if choice == "Dark and light":
            back.paste(light, (size[0] // 2, 0, size[0], size[1]))
        elif choice == "Checkerboard":
            back = Image.new("RGBA", size, (255, 255, 255, 255))
            for y in range(0, size[1], 16):
                for x in range((y // 16) % 2 * 16, size[0], 32):
                    back.paste((204, 204, 204, 255), (x, y, x + 16, y + 16))
        return back

    def _gm_preview(self) -> None:
        """Draw the title as chosen, on the chosen background, into the preview."""
        import base64
        import io

        from . import titleart

        self._gm_preview_job = None
        if not titleart.pillow_available():
            self._gm_preview_label.configure(text="Previews need Pillow.", image="")
            return
        from PIL import Image

        text = self._gm_preview_text_var.get().strip()
        if not text:
            text = (self._gm_system_var.get().strip() or "Your Wheel") if self._gm_draws_logo() \
                else "Sample Game Title"
        try:
            style, font, colors, effect, glow = self._gm_title_look()
            png = titleart.draw_title(text, style, titleart.DEFAULT_SIZE, font, colors=colors, effect=effect,
                                      glow_color=glow)
        except titleart.TitleArtError as exc:
            self._gm_preview_label.configure(text=str(exc), image="")
            return
        pic = Image.open(io.BytesIO(png)).convert("RGBA")
        back = self._gm_preview_background(pic.size)
        back.alpha_composite(pic)
        out = io.BytesIO()
        back.convert("RGB").save(out, "PNG")
        self._gm_preview_image = self.tk.PhotoImage(master=self.root,
                                                    data=base64.b64encode(out.getvalue()).decode("ascii"))
        notes = []
        if font is not None and titleart.lacks_letters(font, text.upper()):
            notes.append(f"{self._gm_font_var.get()} doesn't have all of these letters, so another font on this PC "
                         "is used where it has them.")
        if not self._gm_draws_logo():
            notes.append("A batch gives all its titles the same letter size, so a short one can come out smaller "
                         "than here.")
        self._gm_preview_label.configure(image=self._gm_preview_image, text="\n".join(notes), compound="top")

    def _gm_wheel_pictures(self) -> None:
        logo = self._gm_draws_logo()
        every = bool(self._gm_all_var.get())
        if logo and every:
            args = ["--system", "Main Menu"]
        elif logo:
            system = self._gm_system_var.get().strip()
            if not system:
                self._flash_validation("Pick a system in the sidebar: its Main Menu logo is drawn.")
                return
            args = ["--system", "Main Menu", "--game", system]
        else:
            args = self._gm_selection()
            if args is None:
                return
        try:
            look = self._gm_look_args()
        except Exception as exc:  # noqa: BLE001 - a typed color that isn't one
            self._flash_validation(str(exc))
            return
        args = ["wheel-pictures"] + args + look
        # Designing the logo means drawing it, also over a logo drawn before
        # (a real one stays unless _gm_again_var is set), and never copying a
        # picture with a similar name.
        if logo or self._gm_redraw_var.get():       # the box only shows for wheel pictures
            args.append("--redraw")
        if logo or not self._gm_copy_var.get():
            args.append("--no-copy")
        if self._gm_hidden_var.get() and not logo:
            args.append("--show-hidden")
        again = self._gm_again_args("logos" if logo else "pictures")
        if again is not None:
            self._gm_run(args + again)

    def _gm_record_args(self) -> Optional[list[str]]:
        args = self._gm_selection(all_systems=False)
        if args is None:
            return None
        args = ["record"] + args
        video = self._gm_make_var.get() != "screenshots"
        for option, var, label, low, high in (
                ("--count", self._gm_count_var, "Games at most", 1, 100000),
                *((("--seconds", self._gm_seconds_var, "Seconds each", 5, 600),) if video else ()),
                ("--wait", self._gm_wait_var, "Let the game run for", 1, 600),
                ("--settle", self._gm_settle_var, "Wait for a moving picture", 0, 600),
                ("--minutes", self._gm_minutes_var, "Stop after", 0, 10000)):
            text = var.get().strip()
            if _whole_number(text, low, high) is None:
                self._flash_validation(f"{label} must be a whole number from {low} to {high}.")
                return None
            args += [option, text]
        if not self._gm_part_copy_var.get():
            args.append("--no-copy")
        if not video:
            args.append("--screenshots")
        elif not self._gm_sound_var.get():
            args.append("--no-sound")
        if video and self._gm_skip_stills_var.get():
            args.append("--skip-stills")
        if self._gm_hidden_var.get():
            args.append("--show-hidden")
        from .gamecapture import split_keys

        for press in split_keys(self._gm_press_var.get()):  # a click keeps its own comma
            args += ["--press", press]
        if self._gm_play_var.get().strip():
            args += ["--play", self._gm_play_var.get().strip()]
        keys_file = self._gm_keys_file_var.get().strip().strip('"')
        if keys_file:
            if not Path(keys_file).is_file():
                self._flash_validation(f"The keys file isn't there: {keys_file}")
                return None
            args += ["--keys-file", keys_file]
        args += ["--crop", self._gm_crop()]
        # 1280x720 for a theme with a large 16:9 video box; 640x480 (the default) passes nothing.
        if self._gm_record_size_var.get() not in ("", "640x480"):
            args += ["--size", self._gm_record_size_var.get()]
        return args + (["--overwrite"] if self._gm_again_var.get() else [])

    def _gm_browse_keys_file(self) -> None:
        path = self.filedialog.askopenfilename(
            title="Pick the file of games' own keys",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if path:
            self._gm_keys_file_var.set(str(Path(path)))

    def _gm_record(self) -> None:
        args = self._gm_record_args()
        if args is None:
            return
        if self._global_apply_var.get():
            if not self._gm_confirm_recording(
                    "What it records goes in as soon as it is made, and replaces what the games have now. The old "
                    "files are kept, and Undo puts them back.\n\n" if self._gm_goes_in_over() else ""):
                return
            args.append("--yes")
        self._gm_run(args)

    @staticmethod
    def _cli_preview(args: list[str]) -> str:
        """What the preview ``spindoctor ARGS`` prints, each message on one line."""
        return subprocess.run(
            resolve_cli_command("spindoctor") + args,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, creationflags=_CREATE_NO_WINDOW,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "1000"},
        ).stdout

    def _gm_resume(self) -> None:
        """Carry on the last recording, after the preview has said which one it
        is and the user has agreed to that one."""
        args = ["record", "--resume"]
        if not self._global_apply_var.get():
            self._gm_run(args)
            return
        if getattr(self, "_gm_counting", False) or self._refused_as_busy():
            return

        def ask(said: str) -> None:
            self._gm_counting = False
            self._set_status("Ready.")
            found = re.search(r"Carrying on the recording of (.+: (\d+) game\(s\) left)", said)
            if found and found.group(2) != "0":
                if not self._gm_confirm_recording(f"This carries on the recording of {found.group(1)}. "):
                    return
                args.append("--yes")
            self._gm_run(args)      # without --yes no game opens: it says why there is nothing to do

        def failed(_exc: Exception) -> None:
            self._gm_counting = False
            self._set_status("Ready.")
            if self._gm_confirm_recording():
                self._gm_run(args + ["--yes"])

        self._gm_counting = True
        self._set_status("Looking up the last recording")
        self._run_background(lambda: self._cli_preview(["generate-media"] + args), ask, failed)

    def _gm_confirm_recording(self, which: str = "") -> bool:
        return bool(self.messagebox.askyesno(
            "Record games",
            which
            + "Games will open full screen, one after another, until they are recorded or the time is up. "
            "It starts once nobody has touched the keyboard or mouse for 15 seconds.\n\n"
            "Any key, panel button, or mouse click stops it, except one on Stop after this game. Start?",
        ))

    def _gm_menu_video(self) -> None:
        args = self._gm_selection()
        if args is None:
            return
        start = self._gm_menu_from_var.get().strip()
        if _whole_number(start, 0, 600) is None:
            self._flash_validation("Start each clip at must be a whole number from 0 to 600.")
            return
        if int(start) != 8:         # the default passes nothing
            args += ["--from", start]
        if self._gm_menu_wide_var.get():
            args += ["--size", "1280x720"]
        again = self._gm_again_args("videos")
        if again is not None:
            self._gm_run(["menu-video"] + args + again)

    def _gm_placeholders(self) -> None:
        args = self._gm_selection()
        if args is None:
            return
        self._gm_run(["placeholders"] + args + ["--kind", self._gm_kind_var.get() or "clip",
                                                "--background", self._gm_background_var.get() or "blue"]
                     + (["--redo"] if self._gm_again_var.get() else []))

    def _gm_launch_screens(self) -> None:
        args = self._gm_selection()
        if args is None:
            return
        picture = self._gm_launch_picture_var.get().strip()
        if picture:
            args += ["--picture", picture]
        if not self._gm_launch_art_var.get():
            args += ["--art", "none"]
        if not self._gm_launch_wheel_var.get():
            args.append("--no-wheel-screen")
        again = self._gm_again_args("launch screens")
        if again is not None:
            self._gm_run(["launch-screens"] + args + again)

    def _gm_browse_launch_picture(self) -> None:
        path = self.filedialog.askopenfilename(
            title="A picture for every launch screen",
            filetypes=[("Pictures", "*.png *.jpg *.jpeg *.bmp *.gif *.webp"), ("All files", "*.*")])
        if path:
            self._gm_launch_picture_var.set(str(Path(path)))

    def _gm_browse_launch_folder(self) -> None:
        path = self.filedialog.askdirectory(title="A folder of pictures named like the games")
        if path:
            self._gm_launch_picture_var.set(str(Path(path)))

    def _gm_frontend(self) -> None:
        from . import genmedia

        if (self._global_apply_var.get() and self._gm_putin_var.get()
                and genmedia.no_video_clip(load_config()).exists() and not self.messagebox.askyesno(
                    "Replace the No Video clip",
                    "The new clip goes in when it is made, and replaces the No Video clip HyperSpin has now. That "
                    "one is kept, and Undo puts it back.\n\nMake it?")):
            return
        self._gm_run(["placeholders", "--no-video-clip", "--background", self._gm_background_var.get() or "blue"])

    def _gm_remove(self, kind: str = "") -> None:
        """Take placeholders, or with *kind* "drawn" the drawn wheel pictures, out of HyperSpin again."""
        args = self._gm_selection()
        if args is None:
            return
        args = ["remove"] + args + (["--kind", kind] if kind else [])
        if not self._global_apply_var.get():
            self._gm_run(args)
            return
        if getattr(self, "_gm_counting", False) or self._refused_as_busy():
            return
        what = ("wheel pictures SpinDoctor drew" if kind
                else "\"No video found\" clips and \"No screenshot found\" pictures SpinDoctor made")
        where = "every system" if self._gm_all_var.get() else self._gm_system_var.get().strip()

        def ask(said: str) -> None:
            self._gm_counting = False
            self._set_status("Ready.")
            found = re.search(r"(\d+) file\(s\) would be deleted", said)
            if not found:       # nothing to delete, or a problem: the preview says which
                self._gm_run(args, apply=False)
            elif self.messagebox.askyesno(
                "Remove the drawn pictures" if kind else "Remove placeholders",
                f"Delete {found.group(1)} {what}, from {where}? Only files that haven't changed since are "
                "deleted. They can be made again.",
            ):
                self._gm_run(args)

        def failed(exc: Exception) -> None:
            self._gm_counting = False
            self._set_status("Ready.")
            self._report_action_error("generate-media remove", "Nothing was deleted",
                                      f"Couldn't count what it would delete: {exc}")

        self._gm_counting = True
        self._set_status("Counting the files to delete")
        self._run_background(lambda: self._cli_preview(["generate-media"] + args), ask, failed)

    def _gm_root(self) -> Path:
        from . import genmedia

        return genmedia.stage_root(load_config())

    # ── Generate Media: batches ──────────────────────────────────────────────

    def _gm_read_batches(self):
        """The batches (the ones waiting first, newest first), the last
        put-in, the recording that can go on, and what was cut off."""
        from . import gamecapture, gametest, genmedia

        batches = [genmedia.summarize_stage(s) for s in genmedia.list_stages(self._gm_root()) if s.items]
        batches.sort(key=lambda batch: bool(batch["put_in"]))
        unfinished = gamecapture.unfinished_run(load_config())
        recording = gametest.summarize_run(*unfinished) if unfinished else {}
        return batches, genmedia.describe_last_put_in(), recording, self._cut_off_text()

    def _gm_refresh_stages(self) -> None:
        """Fill the table of batches, and show what can be continued or cleaned up."""
        token = self._gm_reading = object()

        def show(found) -> None:
            if self._gm_reading is token:       # not a slower, older reading
                self._gm_show_batches(*found)

        def failed(exc: Exception) -> None:
            if self._gm_reading is token:
                self._gm_table.fill([])
                self._gm_batches = {}
                self._gm_table.set_empty(f"Couldn't read the batches: {exc}")

        self._run_background(self._gm_read_batches, show, failed)

    def _gm_show_batches(self, batches: list[dict], last_put_in: dict, recording: dict, cut_off: str) -> None:
        before, self._gm_batches = self._gm_batches, {batch["name"]: batch for batch in batches}
        self._gm_last_put_in, self._gm_unfinished = last_put_in, recording
        self._gm_notice(cut_off)
        self._gm_show_resume()
        rows, tags = [], {}
        for batch in batches:
            rows.append((batch["name"], self._gm_batch_row(batch)))
            tags[batch["name"]] = "dim" if batch["put_in"] else ""
        picked = self._gm_tree.selection()
        self._gm_table.set_empty("Nothing is made yet. What you make shows here, to look at before it goes in.")
        self._gm_table.fill(rows, tags=tags)
        # The batch just looked at stays picked, for Put in to act on, unless
        # a new one was made or it went in.
        kept = picked[0] if picked and picked[0] in self._gm_batches else ""
        made = any(name not in before and not batch["put_in"] for name, batch in self._gm_batches.items())
        went_in = kept and self._gm_batches[kept]["put_in"] and not before.get(kept, {}).get("put_in")
        if rows and (made or went_in or not kept):
            self._gm_tree.selection_set(rows[0][0])
            self._gm_tree.see(rows[0][0])

    @staticmethod
    def _gm_batch_row(batch: dict) -> tuple:
        from . import genmedia
        from .gui_parts import day_and_time, name_list

        try:
            made = day_and_time(datetime.fromisoformat(batch["made"]))
        except ValueError:
            made = batch["name"][:16]
        what = {"menu videos": "Main Menu videos"}.get(batch["what"]) or batch["what"][:1].upper() + batch["what"][1:]
        systems = ["every system" if name == genmedia.FRONTEND else name for name in batch["systems"]]
        state = ("put in" if batch["put_in"] else "waiting" if batch["waiting"] == batch["files"]
                 else f"{batch['waiting']} waiting")
        return made, what, name_list(systems), batch["files"], state

    def _gm_show_resume(self) -> None:
        """Offer Continue last recording only while one can go on, and where recording is picked."""
        run = getattr(self, "_gm_unfinished", {})
        if (run and run["tested"] < run["planned"] and not getattr(self, "_test_run_active", False)
                and self._gm_make_var.get() in ("videos", "screenshots")):
            from .gui_parts import name_list

            self._gm_resume_label.configure(
                text=f"{name_list(run['systems'])}: {run['tested']} of {run['planned']} games done")
            self._gm_resume_row.pack(fill="x", pady=(4, 2))
        else:
            self._gm_resume_row.pack_forget()
            self._gm_resume_row.master.configure(height=1)      # pack keeps the last size

    def _gm_chosen_stage(self) -> str:
        """The chosen batch's name, or "" (after saying so)."""
        picked = self._gm_tree.selection()
        if picked:
            return picked[0]
        self._flash_validation("Pick a batch first." if self._gm_batches
                               else "No batch is waiting: make something first.")
        return ""

    def _gm_open_folder(self) -> None:
        name = self._gm_chosen_stage()
        if name:
            self._open_path(self._gm_root() / name, missing_label="The batch's folder",
                            hint="it was moved or deleted.")

    def _gm_delete(self) -> None:
        """Delete the picked batch, after saying what that deletes."""
        name = self._gm_chosen_stage()
        if not name:
            return
        if self._global_apply_var.get():
            batch = self._gm_batches[name]
            made, what, systems, files, _state = self._gm_batch_row(batch)
            waiting = batch["waiting"]
            text = (f"Delete this batch, and the {files} file{'' if files == 1 else 's'} in its folder?\n\n"
                    f"{what}, {systems}, made {made}\n\n")
            if waiting:
                text += (f"{waiting} of them {'is' if waiting == 1 else 'are'} not in HyperSpin yet, and can't be "
                         "brought back. ")
            if files > waiting:
                text += "What was put in from it stays in HyperSpin, and Undo can still take it out."
            if not self.messagebox.askyesno("Delete batch", text.strip()):
                return
        self._gm_run(["delete", name])

    def _gm_review(self) -> None:
        from . import genmedia

        name = self._gm_chosen_stage()
        if not name:
            return
        page = self._gm_root() / name / genmedia.REVIEW_FILE
        try:
            if not page.is_file():      # a run that was cut off didn't get to it
                genmedia.Stage.load(page.parent).write_review()
        except (genmedia.GenMediaError, OSError) as exc:
            self._report_action_error("generate-media look", "Couldn't make the review page", str(exc))
            return
        self._open_path(page, missing_label="The review page")

    def _gm_put_in(self) -> None:
        name = self._gm_chosen_stage()
        if name:
            self._gm_ask_put_in(name)

    def _gm_put_in_all(self) -> None:
        self._gm_ask_put_in()

    def _gm_ask_put_in(self, batch: str = "") -> None:
        """Put *batch* (or every waiting one) in.  When that may replace the
        games' own media, or HyperSpin's own No Video clip, which goes in
        whatever the Replace box says, count the files first and ask."""
        from . import genmedia

        replaces = bool(self._gm_overwrite_var.get())       # read once: what is asked about is what runs
        games = self._gm_typed_games() if self._gm_put_only_var.get() else []
        if self._gm_put_only_var.get() and not games:
            self._flash_validation("Type the games to put in under Only these games, in step 1.")
            return
        args = ["put-in", batch or "--all"]
        for name in games:
            args += ["--game", name]
        args += ["--overwrite"] if replaces else []
        if not (self._global_apply_var.get() and (replaces or batch)):
            self._gm_run(args)
            return
        if getattr(self, "_gm_counting", False) or self._refused_as_busy():
            return

        def count() -> tuple[dict, bool]:
            config = load_config()
            found = genmedia.replaced_by_put_in(config, self._gm_root(), batch, overwrite=replaces, games=games)
            return ({name: len(paths) for name, paths in found.items()},
                    [genmedia.no_video_clip(config)] in found.values())

        def ask(counted: tuple[dict, bool]) -> None:
            self._gm_counting = False
            self._set_status("Ready.")
            found, clip = counted
            n = sum(found.values())
            what = ("the No Video clip HyperSpin has now" if clip
                    else f"{n} file{'' if n == 1 else 's'} the games have now")
            if batch:
                what += ". "
            else:
                lines = [f"{name} ({files})" for name, files in found.items()]
                lines[10:] = [f"and {len(lines) - 10} more"] if len(lines) > 10 else []
                what += ", with files from:\n\n" + "\n".join(lines) + "\n\n"
            if not n or self.messagebox.askyesno(
                "Replace media",
                f"This replaces {what}{'The old file is' if n == 1 else 'The old files are'} kept, "
                f"and Undo puts {'it' if n == 1 else 'them'} back.\n\nPut it in?",
            ):
                self._gm_run(args)

        def failed(exc: Exception) -> None:
            self._gm_counting = False
            self._set_status("Ready.")
            self._report_action_error("generate-media put-in", "Nothing was put in",
                                      f"Couldn't count what it would replace: {exc}")

        self._gm_counting = True
        self._set_status("Counting the files this replaces")
        self._run_background(count, ask, failed)

    def _gm_undo_items(self) -> list:
        """What Undo offers, each saying what it takes out."""
        from .gui_parts import day_and_time, name_list

        last, names = self._gm_last_put_in, self._gm_typed_games()
        do = "Take out" if self._global_apply_var.get() else "Show"
        what = "the last put-in"
        if last:
            try:
                when = day_and_time(datetime.strptime(last["when"], "%Y-%m-%d %H:%M"))
            except ValueError:
                when = last["when"]
            what += f" ({last['files']} file{'' if last['files'] == 1 else 's'}, {when})"
        return [(f"{do} {what}", self._gm_undo),
                (f"{do} only {name_list(names) if names else 'the games named in step 1'}", self._gm_undo_games)]

    def _gm_undo(self) -> None:
        self._gm_run(["undo"])

    def _gm_undo_games(self) -> None:
        """``undo --system --game``: the games named above, from any put-in."""
        system, names = self._gm_system_var.get().strip(), self._gm_typed_games()
        if not system or self._gm_all_var.get() or not names:
            self._flash_validation("Pick one system in the sidebar, and type the games to take out under Only "
                                   "these games.")
            return
        args = ["undo", "--system", system]
        for name in names:
            args += ["--game", name]
        self._gm_run(args)

    # ── Tools tab (Custom wheels + Install wheel helpers) ─────────────────────

    # ── Custom Wheels page ────────────────────────────────────────────────────

    def _build_custom_wheels_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        self._build_wheels_table(frame)
        self._build_favorites_box(frame)

        self._recent_fold = Fold(
            self, frame, "Recently played games", hint="The games you played last, and when.",
            on_open=self._refresh_recent_games,
        )
        self._recent_fold.frame.pack(fill="x")
        self._recent_table = Table(self, self._recent_fold.body, (
            ("game", "Game", 230, True), ("system", "System", 180), ("when", "Last played", 150),
            ("plays", "Times played", 100),
        ), height=10, empty="Reading the play statistics…")
        self._recent_table.frame.pack(fill="x", pady=(2, 4))

        reset = Fold(self, frame, "Reset favorites or play statistics",
                     hint="Delete them for good, or put back what an earlier reset deleted.")
        reset.frame.pack(fill="x")
        self._build_reset_form(reset.body)

        self._when_shown("Custom Wheels", self._refresh_custom_wheels)
        return frame

    #: (row id, the CLI's wheel builder, its command), in the order of the JSON report.
    _WHEEL_BUILDERS = (
        ("favorites", "spindoctor-fav", "rebuild"),
        ("recent", "spindoctor-recent", "rebuild"),
        ("played", "spindoctor-stats", "build-wheel"),
    )

    def _build_wheels_table(self, parent) -> None:
        self._help_text(
            parent,
            text="Refresh these after you play, or after you change games or favorites. A refresh of Favorites also takes over what you marked or took off in HyperSpin. To show a wheel in HyperSpin, add it to the main menu once; a wheel you take off stays off.",
        ).pack(fill="x", pady=(0, 2))
        table = self._wheels_table = Table(self, parent, (
            ("wheel", "Wheel", 170, True), ("games", "Games", 100), ("refreshed", "Refreshed", 160),
            ("menu", "Main menu", 140),
        ), height=3, checks=True)
        table.frame.pack(fill="x")
        self._wheel_names = {"favorites": "Favorites", "recent": "Recently Played", "played": "Most Played"}
        table.fill([(key, (name, "…", "…", "…")) for key, name in self._wheel_names.items()],
                   checked=self._wheel_names)
        self._wheels_note = self._responsive_label(parent, text="")
        self._wheels_note.configure(style="Warn.TLabel")
        buttons = self._wheels_buttons = self.ttk.Frame(parent)
        buttons.pack(fill="x", pady=(6, 0))
        self.ttk.Button(
            buttons, text="Refresh checked", style="Main.TButton", command=self._refresh_all_wheels,
        ).pack(side="left")
        self.ttk.Button(
            buttons, text="Add checked to main menu", command=self._register_wheels_in_main_menu,
        ).pack(side="left", padx=6)
        self._wheels_login = LoginTask(
            self, parent, on="At Windows login: on,", off="At Windows login: off.",
            elsewhere="At Windows login: this works only in Windows.",
            after="minutes after the intro", save=self._schedule_autorefresh, turn_off=self._remove_autorefresh,
        )
        self._wheels_login.frame.pack(fill="x", pady=(8, 2))

    def _refresh_custom_wheels(self) -> None:
        """Read the page's lists again."""
        self._refresh_autorefresh_status()
        self._refresh_favorites()
        if self._recent_fold.is_open:
            self._refresh_recent_games()

    def _refresh_autorefresh_status(self, *, op_failed: bool = False) -> None:
        """Show the three wheels, and whether the login refresh is on.

        *op_failed*: turning it on just failed. A task left from an earlier try
        would still be there, so the row must not read "on" because of it.
        """
        table = getattr(self, "_wheels_table", None)
        if table is None:
            return
        request = self._wheels_request = getattr(self, "_wheels_request", 0) + 1

        def show(report) -> None:
            if request != self._wheels_request:
                return
            rows, tags = [], {}
            for (key, _binary, _command), wheel in zip(self._WHEEL_BUILDERS, report["wheels"]):
                self._wheel_names[key] = wheel["name"]
                when = wheel["refreshed"]
                rows.append((key, (
                    wheel["name"],
                    "not built yet" if when is None else "can't be read" if wheel["games"] is None else wheel["games"],
                    day_and_time(datetime.fromisoformat(when)) if when else "never",
                    {"yes": "yes", "no": "no", "hidden": "yes, but hidden"}.get(wheel["main_menu"], "can't tell"),
                )))
                if when is not None and wheel["games"] is None:
                    tags[key] = "warn"
            table.fill(rows, tags=tags, checked=table.checked())
            self._show_wheels_note("")
            self._wheels_login.show(**(report["login_refresh"] or {}), problem=report["problem"], failed=op_failed)

        def failed(exc) -> None:
            if request == self._wheels_request:
                self._show_wheels_note(f"Couldn't read the wheels: {exc}")
                self._wheels_login.show(problem=str(exc))

        self._run_background(lambda: self._cli_json(["autorefresh", "status", "--json"]), show, failed)

    def _show_wheels_note(self, text: str) -> None:
        self._wheels_note.configure(text=text)
        if text:
            self._wheels_note.pack(fill="x", pady=(4, 0), before=self._wheels_buttons)
        else:
            self._wheels_note.pack_forget()

    # ── favorites ─────────────────────────────────────────────────────────────

    def _build_favorites_box(self, parent) -> None:
        box = self.ttk.LabelFrame(parent, text="Favorites")
        box.pack(fill="x", pady=(8, 0))
        self._favorites_rows: dict[str, dict] = {}
        table = self._favorites_table = Table(self, box, (
            ("game", "Game", 200, True), ("system", "System", 180), ("hyperspin", "HyperSpin's list", 110),
            ("wheel", "Favorites wheel", 160),
        ), height=9, selectmode="extended", empty="Reading your favorites…")
        table.frame.pack(fill="x", padx=6, pady=(4, 0))
        table.tree.bind("<Delete>", lambda _e: self._fav_remove())
        self._favorites_note = self._responsive_label(box, text="")
        self._favorites_note.configure(style="Warn.TLabel")
        buttons = self._favorites_buttons = self.ttk.Frame(box)
        buttons.pack(fill="x", padx=6, pady=(6, 4))
        self.ttk.Button(buttons, text="Remove selected", command=self._fav_remove).pack(side="left")
        self._help_text(
            buttons, text="Takes them off HyperSpin's list and the Favorites wheel. No game is deleted.",
        ).pack(side="left", fill="x", expand=True, padx=(8, 0))

        self.ttk.Separator(box).pack(fill="x", padx=6, pady=(2, 4))
        self._fav_system_var = self.tk.StringVar()
        self._sidebar_system_row(box, self._fav_system_var).pack(fill="x", padx=6)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 6))
        self.ttk.Label(row, text="Game").pack(side="left")
        self._fav_rom_var = self.tk.StringVar()
        # Packed last, so that a narrow window takes its width from this one.
        combo = self._fav_rom_combo = self.ttk.Combobox(row, textvariable=self._fav_rom_var, state="readonly", width=12)
        combo.bind("<Return>", lambda _e: self._fav_add())
        to = self.ttk.Label(row, text="Add to")
        self._fav_wheel_var = self.tk.StringVar(value=_FAV_WHEEL_LABELS[0][0])
        where = self.ttk.Combobox(
            row, textvariable=self._fav_wheel_var, values=[label for label, _wheel in _FAV_WHEEL_LABELS],
            state="readonly", width=18,
        )
        add = self.ttk.Button(row, text="Add", command=self._fav_add)
        add.pack(side="right")
        where.pack(side="right", padx=6)
        to.pack(side="right", padx=(8, 0))
        combo.pack(side="left", fill="x", expand=True, padx=(6, 0))
        _attach_tooltip(
            where,
            "Game's own wheel: the game's favorites list in HyperSpin; the "
            "Favorites wheel takes it from there at its next refresh. "
            "Favorites wheel: only that wheel. Both: both at once.",
            self.tk,
        )

    _FAVORITE_ON_WHEEL = {
        "on": ("yes", ""), "joins": ("from the next refresh", "dim"),
        "leaves": ("until the next refresh", "dim"), "gone": ("no, the game is gone", "warn"),
    }

    def _refresh_favorites(self) -> None:
        table = getattr(self, "_favorites_table", None)
        if table is None:
            return
        request = self._favorites_request = getattr(self, "_favorites_request", 0) + 1

        def show(report) -> None:
            if request != self._favorites_request:
                return
            self._favorites_rows = {f"{f['system']}|{f['rom_name']}": f for f in report["favorites"]}
            rows, tags = [], {}
            for iid, fav in self._favorites_rows.items():
                on_wheel, tags[iid] = self._FAVORITE_ON_WHEEL[fav["on_wheel"]]
                rows.append((iid, (fav["display_name"], fav["system"], "yes" if fav["in_hyperspin"] else "no",
                                   on_wheel)))
            table.set_empty("No favorites yet. Add one below, or mark one in HyperSpin.")
            table.fill(rows, tags=tags)
            self._show_favorites_note("\n".join(report["notes"]))

        def failed(exc) -> None:
            if request == self._favorites_request:
                table.set_empty(f"Couldn't read your favorites: {exc}")
                self._show_favorites_note(f"Couldn't read your favorites again: {exc}" if self._favorites_rows else "")

        self._run_background(lambda: self._cli_json(["fav", "list", "--json"]), show, failed)

    def _show_favorites_note(self, text: str) -> None:
        self._favorites_note.configure(text=text)
        if text:
            self._favorites_note.pack(fill="x", padx=6, pady=(4, 0), before=self._favorites_buttons)
        else:
            self._favorites_note.pack_forget()

    def _fav_add(self) -> None:
        sys_ = self._fav_system_var.get().strip()
        rom = self._fav_rom_var.get().strip()
        if not sys_ or not rom:
            self._flash_validation("Pick a system in the sidebar, and then a game.")
            return
        if sys_.lower() in _WHEELS_WITHOUT_GAMES:
            self._flash_validation(f"{sys_} has no games of its own. Pick the game's own system in the sidebar.")
            return
        wheel = dict(_FAV_WHEEL_LABELS).get(self._fav_wheel_var.get(), "own")
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        self._run_cli("spindoctor", _with_names(["fav", "add"], [sys_, rom], ["--wheel", wheel] + apply_flag),
                      on_complete=lambda _rc: self._refresh_favorites())

    def _fav_remove(self) -> None:
        picked = [self._favorites_rows[iid] for iid in self._favorites_table.tree.selection()
                  if iid in self._favorites_rows]
        if not picked:
            self._flash_validation("Pick one or more favorites in the list first.")
            return
        count = "1 favorite" if len(picked) == 1 else f"{len(picked)} favorites"
        if self._global_apply_var.get() and not self.messagebox.askyesno(
            "Remove favorites?",
            f"Remove {count}?\n\n"
            + "\n".join(f"  • {fav['display_name']} ({fav['system']})" for fav in picked[:12])
            + (f"\n  • and {len(picked) - 12} more" if len(picked) > 12 else "")
            + "\n\nThey leave HyperSpin's list now, and the Favorites wheel the next time it is refreshed. "
              "No game is deleted, and Add puts a favorite back.",
        ):
            return
        # Both lists: a game left on HyperSpin's comes back at the next refresh.
        options = ["--wheel", "both"] + (["--apply"] if self._global_apply_var.get() else [])
        self._run_in_turn(
            [("spindoctor", _with_names(["fav", "remove"], [fav["system"], fav["rom_name"]], options))
             for fav in picked],
            self._refresh_favorites,
        )

    def _run_in_turn(self, commands: "list[tuple[str, list[str]]]", done: Callable[[], None]) -> None:
        """Run *commands* one after another, up to the first that fails; then *done*."""
        if not self._chain_start(len(commands)):
            return

        def run(step: int, rc: int) -> None:
            if rc != 0 or step == len(commands):
                if rc != 0:
                    self._skip_rest_of_chain(rc)
                else:
                    self._chain_end()
                done()
                return
            self._chain_advance(step + 1)
            binary, args = commands[step]
            self._run_cli(binary, args, on_complete=lambda code: run(step + 1, code))

        run(0, 0)

    def _refresh_recent_games(self) -> None:
        table = self._recent_table
        request = self._recent_request = getattr(self, "_recent_request", 0) + 1

        def show(report) -> None:
            if request != self._recent_request:
                return
            table.set_empty(" ".join(report["warnings"]) or "No game has play statistics yet.")
            table.fill([(f"{g['system']}|{g['rom_name']}", (
                g["rom_name"], g["system"],
                day_and_time(datetime.fromisoformat(g["last_played"])) if g["last_played"] else "-",
                g["plays"])) for g in report["games"]])

        def failed(exc) -> None:
            if request == self._recent_request:
                table.fill([])
                table.set_empty(f"Couldn't read the play statistics: {exc}")

        self._run_background(lambda: self._cli_json(["recent", "list", "--json"]), show, failed)

    # ── main menu and refresh ─────────────────────────────────────────────────

    def _register_wheels_in_main_menu(self) -> None:
        names = [self._wheel_names[key] for key in self._wheels_table.checked()]
        if not names:
            self._flash_validation("Check at least one wheel to add to the main menu.")
            return
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        # One at a time: each writes Main Menu.xml.
        self._run_in_turn([("spindoctor", _with_names(["mainmenu", "add"], [name], apply_flag)) for name in names],
                          self._refresh_autorefresh_status)

    def _refresh_all_wheels(self) -> None:
        extra = ["--verbose"] if self._global_verbose_var.get() else []
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        checked = self._wheels_table.checked()
        steps = [(self._wheel_names[key], binary, [command] + apply_flag + extra)
                 for key, binary, command in self._WHEEL_BUILDERS if key in checked]
        if not steps:
            self._flash_validation("Check at least one wheel to refresh.")
            return

        # Source-installed builders may be stale. Embedded frozen workers
        # always match this GUI.
        if not self._confirm_wheel_binary_versions(binary for _n, binary, _a in steps):
            return

        total = len(steps)
        if not self._chain_start(total):
            return
        failed: list[str] = []

        def run_next(remaining: list[tuple[str, str, list[str]]]) -> None:
            if not remaining:
                self._chain_end()
                # One wheel's trouble doesn't keep the others from being built.
                result = (f"Wheel refresh finished with problems: {_listed(failed)}. "
                          "See the lines above, or the History page."
                          if failed else "Wheel refresh complete.")
                self._append_output(f"\n{result}\n")
                self._set_status(result)
                self._refresh_autorefresh_status()
                self._refresh_favorites()
                return
            step_num = total - len(remaining) + 1
            self._chain_advance(step_num)
            name, binary, args = remaining[0]

            def on_complete(code: int) -> None:
                if getattr(self, "_in_stopped_callback", False):
                    self._skip_rest_of_chain(code)
                    self._refresh_autorefresh_status()
                    self._refresh_favorites()
                    return
                if code != 0:
                    failed.append(name)
                run_next(remaining[1:])

            self._run_cli(binary, args, on_complete=on_complete)

        run_next(steps)

    # ── the refresh at Windows login ──────────────────────────────────────────

    def _schedule_autorefresh(self) -> None:
        delay = self._parse_autorun_delay(self._wheels_login.minutes)
        if delay == -1:
            return
        args = ["autorefresh", "schedule"]
        if delay is not None:
            args += ["--delay-minutes", str(delay)]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda rc: self._refresh_autorefresh_status(
                op_failed=(rc != 0 and "--apply" in args),      # a refused preview changed nothing
            ),
        )

    def _remove_autorefresh(self) -> None:
        self._run_cli("spindoctor", ["autorefresh", "remove"] + (["--apply"] if self._global_apply_var.get() else []),
                      on_complete=lambda _rc: self._refresh_autorefresh_status())

    # ── reset favorites or play statistics ────────────────────────────────────

    def _build_reset_form(self, parent) -> None:
        self._responsive_label(
            parent,
            text="Permanently deletes what you check. Play statistics can't be made again, so pick a backup folder first: Restore puts everything back from it.",
        ).pack(fill="x", pady=(2, 4))
        what = self.ttk.Frame(parent)
        what.pack(anchor="w", pady=2)
        self._scrub_favorites_var = self.tk.BooleanVar(value=True)
        self._scrub_stats_var = self.tk.BooleanVar(value=True)
        self._scrub_hs_favorites_var = self.tk.BooleanVar(value=False)
        for text, var, tip in (
            ("Favorites", self._scrub_favorites_var,
             "Empties the list above and deletes the Favorites wheel:\n"
             "  • Databases\\Favorites\\Favorites.xml\n"
             "  • Media\\Favorites (all files)\n"
             "  • Modules\\PCLauncher\\Favorites (all .ini files)\n\n"
             "What you marked in HyperSpin itself stays, and comes back at\n"
             "the next refresh. To clear that too, check the third box."),
            ("Play statistics", self._scrub_stats_var,
             "Deletes RocketLauncher's play statistics:\n"
             "  • Settings\\Global Statistics\\<System>.ini\n"
             "  • Settings\\<System>\\Statistics.ini\n"
             "  • Data\\Statistics\\<System>.ini\n\n"
             "The Recently Played and Most Played wheels are emptied too.\n"
             "Type games or wheels below to clear only their statistics."),
            ("Favorites marked in HyperSpin", self._scrub_hs_favorites_var,
             "Clears the favorites you marked in each wheel in HyperSpin:\n"
             "  • Databases\\<System>\\<System>_Favorites.ini\n"
             "  • Databases\\<System>\\favorites.txt\n"
             "  • favorite=\"1\" in each <System>.xml"),
        ):
            check = self.ttk.Checkbutton(what, text=text, variable=var)
            check.pack(side="left", padx=(0, 12))
            _attach_tooltip(check, tip, self.tk)

        form = self.ttk.Frame(parent)
        form.pack(fill="x", pady=(4, 0))
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)
        self.ttk.Label(form, text="Play statistics of:").grid(row=0, column=0, sticky="w", pady=2)
        self._scrub_stats_mode_var = self.tk.StringVar(value=_SCRUB_STATS_MODES[0])
        self.ttk.Combobox(
            form, textvariable=self._scrub_stats_mode_var, values=_SCRUB_STATS_MODES, state="readonly", width=24,
        ).grid(row=0, column=1, sticky="w", padx=6, pady=2)
        self._scrub_games_var = self.tk.StringVar()
        self._scrub_wheels_var = self.tk.StringVar()
        self.ttk.Label(form, text="Games:").grid(row=1, column=0, sticky="w", pady=2)
        self.ttk.Entry(form, textvariable=self._scrub_games_var, width=20).grid(
            row=1, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Label(form, text="Wheels:").grid(row=1, column=2, sticky="w", padx=(6, 0), pady=2)
        self.ttk.Entry(form, textvariable=self._scrub_wheels_var, width=16).grid(
            row=1, column=3, sticky="ew", padx=(6, 0), pady=2)
        self._help_text(
            form,
            text="No wheels means every wheel. Separate names with |, and use * and ? for any letters. Type a game's name as it is in the wheel's database. With games or wheels typed, only their statistics are cleared, and the Recently Played and Most Played wheels keep their games until you refresh them.",
        ).grid(row=2, column=0, columnspan=4, sticky="ew", pady=(2, 0))

        backup = self.ttk.Frame(parent)
        backup.pack(fill="x", pady=(2, 0))
        self.ttk.Label(backup, text="Backup folder:").pack(side="left")
        self._scrub_backup_var = self._backup_dir_var()
        self.ttk.Entry(backup, textvariable=self._scrub_backup_var, width=24).pack(
            side="left", padx=6, fill="x", expand=True)
        self.ttk.Button(
            backup, text="Browse",
            command=lambda: self._browse_backup_dir(self._scrub_backup_var, "Pick the folder for the backup"),
        ).pack(side="left")
        self.ttk.Button(parent, text="Reset checked", command=self._run_scrub).pack(anchor="w", pady=(6, 4))

        restore = self.ttk.LabelFrame(parent, text="Put back what a reset deleted")
        restore.pack(fill="x", pady=(4, 2))
        row = self.ttk.Frame(restore)
        row.pack(fill="x", padx=6, pady=(4, 6))
        self.ttk.Label(row, text="Backup folder:").pack(side="left")
        self._scrub_restore_path_var = self._backup_dir_var()
        self.ttk.Entry(row, textvariable=self._scrub_restore_path_var, width=24).pack(
            side="left", padx=6, fill="x", expand=True)
        self.ttk.Button(
            row, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._scrub_restore_path_var, "Pick the backup of the reset (scrub-<date>)"),
        ).pack(side="left")
        self.ttk.Button(row, text="Restore", command=self._run_scrub_restore).pack(side="left", padx=(6, 0))

    # ── Cabinet Tools page ────────────────────────────────────────────────────

    def _build_cabinet_tools_tab(self, parent):
        from .toolkit_helpers import STARTUP_HELPERS, WHEEL_HELPERS

        frame = self.ttk.Frame(parent, padding=12)
        box = self.ttk.LabelFrame(frame, text="Tools on a wheel")
        box.pack(fill="x")
        self._help_text(
            box,
            text="Each tool becomes an entry you start from HyperSpin with the joystick. The wheel must be there already and run Windows programs, as a Toolkit wheel does; its other entries stay as they are. In a folder writes the tools as .bat files instead, for you to add in HyperHQ > Tools.",
        ).pack(fill="x", padx=6, pady=(4, 2))
        where = self.ttk.Frame(box)
        where.pack(fill="x", padx=6)
        where.columnconfigure(1, weight=1)
        self._tools_where_var = self.tk.StringVar(value="wheel")
        self.ttk.Radiobutton(
            where, text="On the wheel", value="wheel", variable=self._tools_where_var,
        ).grid(row=0, column=0, sticky="w", pady=2)
        self._tools_wheel_var = self.tk.StringVar()  # Toolkit, once a scan finds it
        self._tools_wheel_combo = self.ttk.Combobox(
            where, textvariable=self._tools_wheel_var, state="readonly", width=26,
        )
        self._tools_wheel_combo.grid(row=0, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Radiobutton(
            where, text="In a folder", value="folder", variable=self._tools_where_var,
        ).grid(row=1, column=0, sticky="w", pady=2)
        self._tools_outdir_var = self.tk.StringVar(value=load_config().tools_menu_dir)
        folder = self.ttk.Entry(where, textvariable=self._tools_outdir_var, width=30)
        folder.grid(row=1, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Button(
            where, text="Browse",
            command=lambda: self._browse_backup_dir(self._tools_outdir_var, "Pick the folder for the tools"),
        ).grid(row=1, column=2, pady=2)
        self._help_text(
            where, text="Blank: SpinDoctor's own folder in RocketLauncher (Modules\\HyperLaunch\\Tools\\spindoctor).",
        ).grid(row=2, column=1, columnspan=2, sticky="ew", padx=6)
        # Picking a place for the tools is choosing that place.
        self._tools_wheel_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._tools_where_var.set("wheel"), add="+")
        folder.bind("<KeyRelease>", lambda _e: self._tools_outdir_var.get().strip()
                    and self._tools_where_var.set("folder"), add="+")

        self._tools_table = self._tool_table(box, WHEEL_HELPERS, height=9)
        buttons = self.ttk.Frame(box)
        buttons.pack(fill="x", padx=6, pady=(4, 6))
        self.ttk.Button(
            buttons, text="Install checked", style="Main.TButton", command=self._install_checked_tools,
        ).pack(side="left")
        self.ttk.Button(
            buttons, text="Uninstall checked", command=self._uninstall_checked_tools,
        ).pack(side="left", padx=6)

        beside = self.ttk.LabelFrame(frame, text="Beside HyperSpin")
        beside.pack(fill="x", pady=(8, 0))
        self._help_text(
            beside,
            text="These start with HyperSpin and run while it is open. Their files go to the folder above.",
        ).pack(fill="x", padx=6, pady=(4, 2))
        self._startup_table = self._tool_table(beside, STARTUP_HELPERS, height=2)
        row = self.ttk.Frame(beside)
        row.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(row, text="Start").pack(side="left")
        self._startup_wait_var = self.tk.StringVar(value="")
        self.ttk.Spinbox(row, from_=0, to=60, textvariable=self._startup_wait_var, width=5).pack(side="left", padx=6)
        self.ttk.Label(row, text="minutes after the intro").pack(side="left")
        self.ttk.Button(row, text="Add to startup", command=self._run_install_startup_tools).pack(
            side="left", padx=(12, 0))
        self.ttk.Button(row, text="Remove", command=self._run_uninstall_startup_tools).pack(side="left", padx=6)
        self._help_text(
            beside, text="Blank minutes keep the wait each one has now, or 2 for a new one.",
        ).pack(fill="x", padx=6, pady=(0, 2))

        memory = self.ttk.LabelFrame(frame, text="HyperSpin's memory")
        memory.pack(fill="x", pady=(8, 0))
        self._help_text(
            memory,
            text="HyperSpin shows a white screen with a gray \"!\" when its memory runs out, mostly after hours of idle mode. With 4 GB that comes about twice as late. Close HyperSpin first. HyperSpin.exe is backed up before it is changed.",
        ).pack(fill="x", padx=6, pady=(4, 2))
        row = self.ttk.Frame(memory)
        row.pack(fill="x", padx=6, pady=(0, 6))
        self._memory_btn = self.ttk.Button(row, text="Let it use 4 GB", command=self._change_hyperspin_memory)
        self._memory_btn.pack(side="left")
        self._memory_label = self._responsive_label(row, text="Checking HyperSpin.exe…")
        self._memory_label.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self._memory_gb: Optional[int] = None

        fold = self._idle_tour_fold = Fold(
            self, frame, "Idle Tour settings", hint="How long it stays in a console, and which ones it never opens.",
        )
        fold.frame.pack(fill="x")
        self._build_idle_tour_settings(fold.body)

        self._tools_wheel_var.trace_add("write", lambda *_a: self._refresh_tool_status())
        self._when_shown("Cabinet Tools", self._refresh_cabinet_tools)
        return frame

    _TOOL_IN_SHORT = {
        "refresh-favorites": "Refreshes the Favorites wheel",
        "refresh-recently-played": "Refreshes the Recently Played wheel",
        "refresh-most-played": "Refreshes the Most Played wheel",
        "refresh-all": "Refreshes the three wheels",
        "shut-down-cabinet": "Closes HyperSpin and shuts down Windows",
        "restart-cabinet": "Closes HyperSpin and restarts Windows",
        "exit-to-windows": "Closes HyperSpin and shows Windows",
        "restart-button-lights": "Frees lights that blink or are stuck",
        "set-windows-resolution": "Puts back HyperSpin's screen size",
        "idle-tour": "Shows other consoles in idle mode",
        "hyperspin-watchdog": "Restarts HyperSpin before it runs full",
    }

    def _tool_table(self, parent, helpers, *, height: int) -> Table:
        """The check list of *helpers*, with a line below that says more about
        the row picked."""
        table = Table(self, parent, (
            ("tool", "Tool", 180), ("does", "What it does", 250, True), ("status", "Installed", 170),
        ), height=height, checks=True)
        table.frame.pack(fill="x", padx=6, pady=(4, 0))
        table.fill([(h.key, (h.name, self._TOOL_IN_SHORT.get(h.key) or self._tool_description(h), "…"))
                    for h in helpers])
        full = {h.key: self._tool_description(h) for h in helpers}
        line = self._responsive_label(parent, text="Click a tool to read more about it here.")
        line.configure(style="Dim.TLabel")
        line.pack(fill="x", padx=6, pady=(2, 0))

        def show_picked(_event=None) -> None:
            picked = table.tree.selection()
            if picked:
                status = table.tree.set(picked[0], "status")
                line.configure(text=f"{table.tree.set(picked[0], 'tool')}: {full[picked[0]]} "
                                    f"{status[:1].upper()}{status[1:]}.")

        table.tree.bind("<<TreeviewSelect>>", show_picked, add="+")
        table.show_picked = show_picked
        return table

    def _refresh_cabinet_tools(self) -> None:
        """Read again what is installed, and the settings nobody is changing."""
        self._refresh_tool_status()
        self._refresh_hyperspin_memory()
        if self._idle_tour_form() == self._idle_tour_loaded:
            self._load_idle_tour_settings()

    # ── HyperSpin's memory ────────────────────────────────────────────────────

    def _refresh_hyperspin_memory(self) -> None:
        def show(report) -> None:
            self._memory_gb = report["memory_gb"]
            if self._memory_gb is None:
                text = ("Set the HyperSpin folder on Setup first." if not report["exe"]
                        else f"Couldn't check: {report['problem']}.")
            else:
                text = f"It can use {self._memory_gb} GB now."
            self._memory_label.configure(text=text, style="Warn.TLabel" if self._memory_gb is None else "TLabel")
            self._memory_btn.configure(text="Put it back to 2 GB" if self._memory_gb == 4 else "Let it use 4 GB")
            self._memory_btn.state(["!disabled" if report["can_change"] else "disabled"])

        def failed(exc) -> None:
            self._memory_label.configure(text=f"Couldn't check HyperSpin.exe: {exc}", style="Warn.TLabel")

        self._run_background(lambda: self._cli_json(["toolkit", "hyperspin-4gb", "--json"]), show, failed)

    def _change_hyperspin_memory(self) -> None:
        self._run_cli(
            "spindoctor", ["toolkit", "hyperspin-4gb"] + (["--off"] if self._memory_gb == 4 else [])
            + (["--apply"] if self._global_apply_var.get() else []),
            on_complete=lambda _rc: self._refresh_hyperspin_memory(),
        )

    # ── Idle Tour settings ────────────────────────────────────────────────────

    #: (Settings field, CLI option, what the status bar calls it, the CLI's
    #: top value, whole numbers only) per number box.
    _IDLE_TOUR_NUMBERS = (
        ("games_per_console", "--games-per-console", "Games in a console", 9999, True),
        ("console_minutes", "--console-minutes", "Minutes in a console", 1440, False),
        ("consoles_on_main_menu", "--consoles-on-main-menu", "Consoles on the main menu", 9999, True),
        ("main_menu_minutes", "--main-menu-minutes", "Minutes on the main menu", 1440, False),
        ("tour_max_minutes", "--tour-max-minutes", "Tour limit", 1440, False),
        ("no_video_seconds", "--no-video-seconds", "Seconds on an item with no video", 3600, False),
        ("return_spin_min", "--return-spin-min", "Fewest places stepped back on the main menu", 99, True),
        ("return_spin_max", "--return-spin-max", "Most places stepped back on the main menu", 99, True),
        ("stall_minutes", "--stall-minutes", "Minutes with nothing moving", 1440, False),
    )

    def _build_idle_tour_settings(self, parent) -> None:
        """Idle Tour's settings file as a form, read when the page is shown. Save runs
        `toolkit idle-tour-settings`, which changes only those keys."""
        lf = parent
        self._help_text(
            lf,
            text="While HyperSpin's own idle mode runs, Idle Tour changes wheels as a video ends. It leaves a console after the games or minutes below, and opens a random one after the consoles or minutes on the main menu, whichever comes first. 0 turns a limit off. Its key presses count as input to Windows, so the screen never turns off by itself while it tours: for that, fill in Stop touring after.",
        ).pack(fill="x", pady=(2, 2))
        self._idle_tour_file_label = self._responsive_label(lf, text="Reading the settings…")
        self._idle_tour_file_label.configure(style="Dim.TLabel")
        self._idle_tour_file_label.pack(fill="x", pady=(0, 2))

        form = self.ttk.Frame(lf)
        form.pack(fill="x", pady=2)
        self._idle_tour_enabled_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(
            form, text="Tour while HyperSpin's idle mode runs", variable=self._idle_tour_enabled_var,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        self._idle_tour_vars = {n[0]: self.tk.StringVar() for n in self._IDLE_TOUR_NUMBERS}
        layout = (
            ("In a console", (("games_per_console", "games"), ("console_minutes", "minutes"))),
            ("On the main menu", (("consoles_on_main_menu", "consoles"), ("main_menu_minutes", "minutes"))),
            ("Stop touring after", (("tour_max_minutes", "minutes (0 = never)"),)),
            ("On an item with no video, go on after", (("no_video_seconds", "seconds (0 = wait for HyperSpin)"),)),
        )
        tops = {n[0]: n[3] for n in self._IDLE_TOUR_NUMBERS}
        tops["repeat_seconds"] = 3600
        self._idle_tour_repeat_secs_var = self.tk.StringVar()
        boxes_vars = dict(self._idle_tour_vars, repeat_seconds=self._idle_tour_repeat_secs_var)

        def number_row(row, label, boxes):
            self.ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            cell = self.ttk.Frame(form)
            cell.grid(row=row, column=1, sticky="w", pady=2)
            for field, unit in boxes:
                self.ttk.Spinbox(
                    cell, from_=0, to=tops[field], textvariable=boxes_vars[field], width=6,
                ).pack(side="left")
                self.ttk.Label(cell, text=unit).pack(side="left", padx=(4, 12))

        for row, (label, boxes) in enumerate(layout, start=1):
            number_row(row, label, boxes)
        self._idle_tour_repeats_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(
            form, text="Go on too when a video has already played on this visit to the wheel",
            variable=self._idle_tour_repeats_var,
        ).grid(row=len(layout) + 1, column=0, columnspan=2, sticky="w", pady=2)
        number_row(len(layout) + 2, "On such a repeat, go on after",
                   (("repeat_seconds", "seconds (empty = as with no video)"),))
        number_row(len(layout) + 3, "Back on the main menu, move",
                   (("return_spin_min", "to"), ("return_spin_max", "places on (0 = don't move)")))
        number_row(len(layout) + 4, "When nothing moves, go on after",
                   (("stall_minutes", "minutes (0 = off)"),))

        self.ttk.Label(lf, text="Never open these consoles:").pack(anchor="w", pady=(4, 0))
        skip_frame, skip_rows, skip_canvas = self._make_scrollable_frame(lf, horizontal=False)
        skip_frame.pack(fill="x", pady=(2, 2))
        self._idle_tour_skip_rows = skip_rows
        # Name -> its checkbox's variable, in the order shown.
        self._idle_tour_skip_vars: dict = {}

        def fit_skip_list(_event=None):
            # Eight rows at the current text size, fewer if the menu is shorter.
            rows = len(self._idle_tour_skip_vars)
            if rows:
                canvas_height = skip_rows.winfo_reqheight() * min(rows, 8) // rows
                skip_canvas.configure(height=canvas_height)

        skip_rows.bind("<Configure>", fit_skip_list, add="+")
        self._help_text(
            lf,
            text="The list is HyperSpin's main menu, and then the names you skip that aren't on it. Wheels with no database are never opened either.",
        ).pack(fill="x", pady=(0, 2))

        buttons = self.ttk.Frame(lf)
        buttons.pack(fill="x", pady=(4, 2))
        self.ttk.Button(
            buttons, text="Save settings", command=self._save_idle_tour_settings,
        ).pack(side="left")
        self._help_text(
            buttons, text="Saves at once, with Apply changes off too. The tour reads it when HyperSpin starts.",
        ).pack(side="left", fill="x", expand=True, padx=(8, 0))
        self._idle_tour_loaded = self._idle_tour_form()

    def _idle_tour_settings_path(self) -> Optional[Path]:
        from .idle_tour import settings_location

        try:
            return settings_location(load_config())
        except Exception:  # noqa: BLE001 — an unreadable Startup Script reads as "not installed"
            return None

    def _load_idle_tour_settings(self) -> None:
        """Fill the form from the settings file (the defaults while there is
        none yet) and the skip list from Main Menu.xml."""
        from . import idle_tour as it

        request = self._idle_tour_request = getattr(self, "_idle_tour_request", 0) + 1

        def work():
            path = self._idle_tour_settings_path()
            exists = path is not None and path.is_file()
            settings = it.read_settings(path if exists else None)
            cfg = load_config()
            on_menu: list = []
            if (cfg.hyperspin_dir or "").strip():
                try:
                    from . import mainmenu as _mm_mod
                    on_menu = [e.system for e in _mm_mod.load_main_menu(cfg).entries]
                except Exception:  # noqa: BLE001 — no Main Menu.xml: only the skip list
                    on_menu = []
            names: list = []
            known: set = set()
            for name in on_menu + list(settings.skip):   # each once, ignoring case
                if name.casefold() not in known:
                    known.add(name.casefold())
                    names.append(name)
            return self._idle_tour_file_text(path, exists), settings, names

        def show(found) -> None:
            if request != self._idle_tour_request:
                return
            text, settings, names = found
            kinds = {e.field: e.kind for e in it.EDITABLE}
            self._idle_tour_enabled_var.set(settings.enabled)
            self._idle_tour_repeats_var.set(settings.skip_repeat_videos)
            for field, var in self._idle_tour_vars.items():
                var.set(it.setting_text(kinds[field], getattr(settings, field)))
            self._idle_tour_repeat_secs_var.set(it.setting_text(kinds["repeat_seconds"], settings.repeat_seconds))
            if names != list(self._idle_tour_skip_vars):
                for row in self._idle_tour_skip_rows.winfo_children():
                    row.destroy()
                self._idle_tour_skip_vars.clear()
                for name in names:
                    var = self.tk.BooleanVar(master=self.root, value=False)
                    self._idle_tour_skip_vars[name] = var
                    self.ttk.Checkbutton(
                        self._idle_tour_skip_rows, text=name, variable=var,
                    ).pack(anchor="w", padx=4)
            for name, var in self._idle_tour_skip_vars.items():
                var.set(settings.skips(name))
            self._idle_tour_loaded = self._idle_tour_form()
            self._idle_tour_file_label.configure(text=text)

        self._run_background(work, show, lambda exc: self._idle_tour_file_label.configure(
            text=f"Couldn't read the settings: {exc}"))

    @staticmethod
    def _idle_tour_file_text(path: Optional[Path], exists: bool) -> str:
        if path is None:
            return "Set the HyperSpin and RocketLauncher folders on Setup first."
        if exists:
            return f"File: {path}"
        return ("Idle Tour isn't installed yet, so these are its defaults. Check it in Beside HyperSpin, "
                "and click Add to startup.")

    def _idle_tour_form(self) -> list:
        """What the form holds, to tell whether something was typed since it was filled."""
        return [v.get() for v in (self._idle_tour_enabled_var, self._idle_tour_repeats_var,
                                  self._idle_tour_repeat_secs_var, *self._idle_tour_vars.values(),
                                  *self._idle_tour_skip_vars.values())]

    def _on_startup_tools_changed(self, _rc: int) -> None:
        self._refresh_tool_status()
        if self._idle_tour_form() == self._idle_tour_loaded:
            self._load_idle_tour_settings()
        else:       # what was typed stays; only the line with the file is read again
            path = self._idle_tour_settings_path()
            self._idle_tour_file_label.configure(
                text=self._idle_tour_file_text(path, path is not None and path.is_file()))

    def _save_idle_tour_settings(self) -> None:
        path = self._idle_tour_settings_path()
        if path is None or not path.is_file():
            self._flash_validation(
                "Install Idle Tour first: check it in Beside HyperSpin, and click Add to startup. "
                "That writes its settings file."
            )
            return
        args = ["toolkit", "idle-tour-settings", "--settings", str(path),
                "--enabled" if self._idle_tour_enabled_var.get() else "--disabled"]
        for field, option, label, top, whole in self._IDLE_TOUR_NUMBERS:
            raw = self._idle_tour_vars[field].get().strip()
            try:
                value = int(raw) if whole else float(raw)
            except ValueError:
                value = -1
            if not 0 <= value <= top:          # also refuses nan
                self._flash_validation(
                    f"{label} must be {'a whole number' if whole else 'a number'} "
                    f"from 0 to {top} (0 switches it off); got {raw!r}."
                )
                return
            args += [option, raw]
        args.append("--skip-repeat-videos" if self._idle_tour_repeats_var.get() else "--play-repeat-videos")
        raw = self._idle_tour_repeat_secs_var.get().strip()
        try:
            value = float(raw) if raw else 0.0         # empty: the same as with no video
        except ValueError:
            value = -1
        if not 0 <= value <= 3600:                     # also refuses nan
            self._flash_validation(
                "Seconds on a repeated video must be a number from 0 to 3600 "
                f"(0 = play repeats; empty = as with no video); got {raw!r}."
            )
            return
        args += ["--repeat-seconds", raw]
        args += ["--skip", "|".join(name for name, var in self._idle_tour_skip_vars.items() if var.get())]
        self._run_cli(
            "spindoctor", args,
            # A save that failed leaves the form as typed, to try again.
            on_complete=lambda rc: rc == 0 and self._load_idle_tour_settings(),
        )

    @staticmethod
    def _tool_description(helper) -> str:
        """The helper's summary as a sentence; the box a startup tool is in
        already says that it starts with HyperSpin."""
        text = helper.summary.replace(" (starts with HyperSpin)", "")
        return text[:1].upper() + text[1:] + "."

    def _tools_wheel_name(self) -> str:
        wheel = self._tools_wheel_var.get().strip()
        if wheel.endswith(_NOT_IN_WHEEL_SUFFIX):
            wheel = wheel[:-len(_NOT_IN_WHEEL_SUFFIX)].strip()
        return wheel

    def _refresh_tool_status(self) -> None:
        """Show where each tool is installed (read-only)."""
        tables = [t for t in (getattr(self, "_tools_table", None), getattr(self, "_startup_table", None)) if t]
        if not tables:
            return
        from .toolkit_status import NOT_INSTALLED, statuses

        request = self._tool_status_request = getattr(self, "_tool_status_request", 0) + 1
        wheel, outdir = self._tools_wheel_name(), self._tools_outdir_var.get().strip()

        def show(found) -> None:
            if request != self._tool_status_request:
                return
            for table in tables:
                for key in table.tree.get_children():
                    text = f"couldn't check: {found}" if isinstance(found, Exception) else found.get(key, "")
                    if text.startswith(NOT_INSTALLED):
                        tags = ()
                    elif text.startswith(("files only", "couldn't")) or ", but " in text:
                        tags = ("warn",)
                    else:
                        tags = ("ok",)
                    table.tree.set(key, "status", text)
                    table.tree.item(key, tags=tags)
                table.show_picked()

        self._run_background(lambda: statuses(load_config(), wheel, Path(outdir) if outdir else None), show, show)

    def _checked_tools(self, table: Table, helpers):
        """The tools checked in *table*, or None (after a status-bar prompt) when none are."""
        keys = set(table.checked())
        picked = [h for h in helpers if h.key in keys]
        if not picked:
            self._flash_validation("Check at least one tool in the list above the button first.")
            return None
        return picked

    @staticmethod
    def _tool_args(picked) -> "list[str]":
        return ["--tool", ",".join(h.key for h in picked)]

    def _tools_apply(self) -> bool:
        apply_var = self._global_apply_var
        return bool(apply_var is not None and apply_var.get())

    def _tools_folder_args(self) -> "list[str]":
        outdir = self._tools_outdir_var.get().strip()
        return ["--output-dir", outdir] if outdir else []

    def _tools_target_args(self) -> "Optional[list[str]]":
        """The options for where the wheel tools go, or None (after a prompt) without a wheel."""
        if self._tools_where_var.get() == "folder":
            return self._tools_folder_args()
        wheel = self._tools_wheel_name()
        if not wheel:
            self._flash_validation("Pick the wheel first, such as Toolkit, or pick In a folder.")
            return None
        return ["--add-to-system", wheel]

    def _install_checked_tools(self) -> None:
        from .toolkit_helpers import WHEEL_HELPERS

        picked = self._checked_tools(self._tools_table, WHEEL_HELPERS)
        target = None if picked is None else self._tools_target_args()
        if target is None:
            return
        # Without --apply install-tools only shows what it would change.
        self._run_cli("spindoctor", ["install-tools"] + self._tool_args(picked) + target
                      + (["--apply"] if self._tools_apply() else []),
                      on_complete=lambda _rc: self._refresh_tool_status())

    def _uninstall_checked_tools(self) -> None:
        from .toolkit_helpers import WHEEL_HELPERS

        picked = self._checked_tools(self._tools_table, WHEEL_HELPERS)
        target = None if picked is None else self._tools_target_args()
        if target is None:
            return
        on_wheel = self._tools_where_var.get() != "folder"
        wheel = self._tools_wheel_name()
        if self._tools_apply() and not self.messagebox.askyesno(
            "Uninstall these tools?",
            (f"Take {'this tool' if len(picked) == 1 else f'these {len(picked)} tools'} off the {wheel} wheel?\n\n"
             if on_wheel else
             f"Delete the files of {'this tool' if len(picked) == 1 else f'these {len(picked)} tools'} from the "
             "folder?\n\n")
            + "\n".join(f"  • {h.name}" for h in picked) + "\n\n"
            + ("Their .bat and .ini files are deleted, and their entries leave the wheel. "
               if on_wheel else "If you added them in HyperHQ > Tools, take them off there too. ")
            + "Install checked puts them back.",
        ):
            return
        self._run_cli("spindoctor", ["uninstall-tools"] + self._tool_args(picked) + target
                      + (["--apply"] if self._tools_apply() else []),
                      on_complete=lambda _rc: self._refresh_tool_status())

    def _run_install_startup_tools(self) -> None:
        from .toolkit_helpers import STARTUP_HELPERS

        picked = self._checked_tools(self._startup_table, STARTUP_HELPERS)
        if picked is None:
            return
        wait = self._parse_autorun_delay(self._startup_wait_var)
        if wait == -1:
            return
        args = ["install-tools"] + self._tool_args(picked) + self._tools_folder_args()
        if wait is not None:
            args += ["--after-intro-minutes", str(wait)]
        # Without --apply nothing is written, the Startup Script included.
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=self._on_startup_tools_changed)

    def _run_uninstall_startup_tools(self) -> None:
        from .toolkit_helpers import STARTUP_HELPERS

        picked = self._checked_tools(self._startup_table, STARTUP_HELPERS)
        if picked is None:
            return
        if self._tools_apply() and not self.messagebox.askyesno(
            "Stop starting these with HyperSpin?",
            "Stop starting these with HyperSpin?\n\n"
            + "\n".join(f"  • {h.name}" for h in picked) + "\n\n"
            "This takes their entries out of HyperSpin's Startup Script (after a "
            "backup) and deletes their .bat and settings files.",
        ):
            return
        args = ["uninstall-tools"] + self._tool_args(picked) + self._tools_folder_args()
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=self._on_startup_tools_changed)

    # ── What Windows runs at login ────────────────────────────────────────────

    def _repair_logon_tasks(self) -> None:
        """At launch, point the wheel-refresh and intro-video logon tasks at
        this EXE when Windows can't find what they run, and say so in Output and
        the status bar. Runs off the Tk thread: each check may start
        ``schtasks.exe``. Without it, an upgrade that renamed or moved the EXE
        (3.4.0 renamed ``spindoctor-gui.exe``) left Windows showing "Windows
        cannot find ..." at every log on, once per command the tasks run,
        until the owner found the page and turned it on again."""
        if not getattr(sys, "frozen", False):
            return

        def work():
            from . import autorefresh, introvideo

            fixed = []
            for name, repair in (
                ("wheel refresh", autorefresh.repair),
                ("intro video", introvideo.repair_autorun),
            ):
                try:
                    if repair():
                        fixed.append(name)
                except Exception:  # noqa: BLE001 - one task must not stop the other
                    pass
            return fixed

        def done(fixed):
            if not fixed:
                return
            message = (
                f"Windows couldn't run the {' and '.join(fixed)} logon task(s). "
                f"Updated from {sys.executable}."
            )
            self._append_output(message + "\n")
            self._set_status(message)
            self._refresh_autorefresh_status()
            self._refresh_introvideo_autorun_status()

        self._run_background(work, done, lambda _exc: None)

    def _parse_autorun_delay(self, var) -> "Optional[float]":
        from .startup_wait import MAX_MINUTES

        raw = var.get().strip()
        if not raw:
            return None
        # The CLI takes parts of a minute, so a wait read back may have some.
        if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw) or float(raw) > MAX_MINUTES:
            self._flash_validation(f"The wait must be a number of minutes from 0 to {MAX_MINUTES:g}.")
            return -1  # sentinel: caller should bail
        return float(raw) if "." in raw else int(raw)

    # ── Intro Video tab ───────────────────────────────────────────────────────

    def _build_introvideo_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        top = self.ttk.Frame(frame)
        top.pack(fill="x")
        self.ttk.Button(top, text="↻", width=3, command=self._refresh_introvideo).pack(side="right")
        self._introvideo_next_label = self._responsive_label(top, text="Plays next: reading the videos…")
        self._introvideo_next_label.configure(font="TkHeadingFont")
        self._introvideo_next_label.pack(side="left", fill="x", expand=True)
        self._introvideo_count_label = self._responsive_label(frame, text="")
        self._introvideo_count_label.configure(style="Dim.TLabel")
        self._introvideo_count_label.pack(fill="x", pady=(2, 4))
        self._introvideo_setup_note = self._responsive_label(frame, text="")
        self._introvideo_setup_note.configure(style="Warn.TLabel")

        table = self._introvideo_table = Table(self, frame, (
            ("file", "File", 340, True), ("length", "Length", 80), ("state", "State", 260),
        ), height=12, selectmode="extended", empty="Reading the videos…", can_clear=True)
        self._introvideo_list_frame = table.frame
        table.frame.pack(fill="x")
        self._introvideo_tree = table.tree
        self._introvideo_videos: dict[str, object] = {}
        table.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_introvideo_buttons(), add="+")
        hint = self._responsive_label(
            frame, text="No video picked: the button plays a random one. To pick none again, click the picked video a second time, click below the list, or press Esc. Ctrl or Shift picks several.",
        )
        hint.configure(style="Dim.TLabel")
        hint.pack(fill="x", pady=(4, 0))

        buttons = self.ttk.Frame(frame)
        buttons.pack(fill="x", pady=(6, 8))
        self.ttk.Button(buttons, text="Add videos", command=self._introvideo_add).pack(side="left")
        self._introvideo_play_btn = self.ttk.Button(
            buttons, style="Main.TButton", command=self._introvideo_play_next)
        self._introvideo_play_btn.pack(side="left", padx=(6, 0))
        self._introvideo_toggle_btn = self.ttk.Button(buttons, command=self._introvideo_toggle)
        self._introvideo_toggle_btn.pack(side="left", padx=(6, 0))
        self._introvideo_convert_btn = self.ttk.Button(buttons, command=self._introvideo_convert)
        self._introvideo_convert_btn.pack(side="left", padx=(6, 0))
        self._show_introvideo_buttons()

        login = self.ttk.LabelFrame(frame, text="New intro after each login")
        login.pack(fill="x", pady=(0, 8))
        self._introvideo_login = LoginTask(
            self, login, on="On: picks a random video", off="Off.", elsewhere="This works only in Windows.",
            after="minutes after the intro ends",
            save=self._introvideo_install_autorun, turn_off=self._introvideo_uninstall_autorun,
        )
        self._introvideo_login.frame.pack(fill="x", padx=6, pady=(4, 2))
        self._help_text(
            login,
            text="The new one plays the next time HyperSpin starts. Turn this off to keep a video you picked yourself.",
        ).pack(fill="x", padx=6)

        self._when_shown("Intro Video", self._refresh_introvideo)
        return frame

    def _show_introvideo_setup_note(self, cfg, problem: Optional[str] = None) -> None:
        """Name the intro settings still to be filled in on Setup, if any, or
        say that HyperSpin can't play the intro it has now (*problem*)."""
        missing = [label for label, value in (
            ("'Intro videos folder'", cfg.intro_randomizer_dir),
            ("'Video HyperSpin plays at startup'", cfg.intro_video_target),
        ) if not (value or "").strip()]
        note = self._introvideo_setup_note
        if missing:
            note.configure(text=f"Set {' and '.join(missing)} on the Setup tab first.")
        elif problem:
            note.configure(text=f"HyperSpin can't play the intro it has now: {Path(cfg.intro_video_target).name} "
                                f"is {problem}. It may stay on a black screen until a key is pressed. Turn on "
                                "Apply changes, pick no video, and click Play a random one next to put in one it "
                                "can play.")
        if missing or problem:
            note.pack(fill="x", pady=(0, 6), before=self._introvideo_list_frame)
        else:
            note.pack_forget()

    def _refresh_introvideo(self) -> None:
        self._refresh_introvideo_list()
        self._refresh_introvideo_autorun_status()

    def _refresh_introvideo_list(self) -> None:
        table = getattr(self, "_introvideo_table", None)
        if table is None:
            return
        from .introvideo import list_videos, target_problem

        config = load_config()
        self._introvideo_shown_for = (config.intro_randomizer_dir, config.intro_video_target)
        request = self._introvideo_request = getattr(self, "_introvideo_request", 0) + 1

        def work():
            problem = target_problem(config) if config.intro_video_target else None
            try:
                return list_videos(config), problem
            except Exception as exc:  # noqa: BLE001 - shown in the list
                return exc, problem

        def done(result):
            if request != self._introvideo_request:
                return
            videos, problem = result
            self._show_introvideo_setup_note(config, problem)
            picked = {iid: self._introvideo_videos[iid].filename for iid in table.tree.selection()}
            error = str(videos) if isinstance(videos, Exception) else ""
            videos = [] if error else videos
            table.set_empty(error or f"No videos found in {config.intro_randomizer_dir}. Click Add videos.")
            self._introvideo_videos = {("on:" if v.enabled else "off:") + v.filename: v for v in videos}
            rows, tags = [], {}
            for iid, v in self._introvideo_videos.items():
                state, tags[iid] = self._introvideo_state(v)
                rows.append((iid, (v.filename, self._introvideo_length(v) or "-", state)))
            table.fill(rows, tags=tags)
            # One that was just disabled or enabled has another id now: it stays picked.
            moved = {name for iid, name in picked.items() if iid not in self._introvideo_videos}
            again = [iid for iid, v in self._introvideo_videos.items() if v.filename in moved]
            if again:
                table.tree.selection_add(*again)
                table.tree.see(again[0])
            self._show_introvideo_next(config, error)
            self._show_introvideo_buttons()

        self._run_background(work, done, lambda exc: done((exc, None)))

    @staticmethod
    def _introvideo_length(video) -> str:
        from .scraper import _fmt_duration

        return _fmt_duration(video.seconds) if video.seconds is not None else ""

    @staticmethod
    def _introvideo_state(video) -> "tuple[str, str]":
        """What the State column says of *video*, and its color."""
        if video.plays_next:
            return ("Plays next" + ("" if video.enabled else ", and is disabled after that"), "ok"
                    ) if video.problem is None else (f"Plays next, but can't play: {video.problem}", "warn")
        if not video.enabled:
            return "Disabled", "dim"
        if video.problem is not None:
            return f"Can't play: {video.problem}", "warn"
        return "In rotation", ""

    def _show_introvideo_next(self, config, error: str) -> None:
        videos = self._introvideo_videos.values()
        now = next((v for v in videos if v.plays_next), None)
        if now is not None:
            length = self._introvideo_length(now)
            text = now.filename + (f" ({length})" if length else "")
        elif not (config.intro_video_target or "").strip():
            text = "no video is set on Setup yet"
        elif Path(config.intro_video_target).is_file():
            text = "a video that isn't in this list"
        else:
            text = "no video yet"
        self._introvideo_next_label.configure(text=f"Plays next: {text}")
        enabled = [v for v in videos if v.enabled]
        cant = sum(1 for v in enabled if v.problem is not None)
        disabled = len(videos) - len(enabled)
        self._introvideo_count_label.configure(text="" if error else ", ".join(
            [f"{len(enabled) - cant} in rotation"] + ([f"{cant} can't play"] if cant else [])
            + ([f"{disabled} disabled"] if disabled else [])))

    def _introvideo_picked(self) -> list:
        return [self._introvideo_videos[iid] for iid in self._introvideo_tree.selection()
                if iid in self._introvideo_videos]

    def _introvideo_unplayable(self) -> "list[str]":
        """What Convert works on: the picked videos that need it, or all of them with none picked."""
        return [v.filename for v in self._introvideo_picked() or self._introvideo_videos.values()
                if v.enabled and v.problem is not None]

    def _show_introvideo_buttons(self) -> None:
        """Make the buttons say what they do with the videos picked now."""
        picked = self._introvideo_picked()
        self._introvideo_play_btn.configure(text="Play this next" if picked else "Play a random one next")
        self._introvideo_toggle_btn.configure(
            text="Enable" if picked and not any(v.enabled for v in picked) else "Disable")
        self._introvideo_toggle_btn.state(["!disabled" if picked else "disabled"])
        count = len(self._introvideo_unplayable())
        self._introvideo_convert_btn.configure(
            text=f"Convert {count} video{'' if count == 1 else 's'}" if count else "Convert videos")
        self._introvideo_convert_btn.state(["!disabled" if count else "disabled"])

    def _refresh_introvideo_autorun_status(self, *, op_failed: bool = False) -> None:
        """Show whether Windows picks a new intro after each login.

        *op_failed*: turning it on just failed. A task left from an earlier try
        would still be there, so the row must not read "on" because of it.
        """
        row = getattr(self, "_introvideo_login", None)
        if row is None:
            return
        request = self._introvideo_login_request = getattr(self, "_introvideo_login_request", 0) + 1

        def work():
            from . import autostart, introvideo

            minutes = introvideo.autorun_minutes()
            try:
                status = introvideo.autorun_status()
            except autostart.NotSupportedError:
                return dict(problem="Windows only", minutes=minutes)
            except RuntimeError as exc:
                return dict(problem=str(exc), minutes=minutes)
            return dict(registered=status.registered, stale=status.stale, minutes=minutes, failed=op_failed)

        def done(found) -> None:
            if request == self._introvideo_login_request:
                row.show(**found)

        self._run_background(work, done, lambda exc: done(dict(problem=str(exc))))

    def _introvideo_args(self, command: str, filenames: "list[str]") -> "list[str]":
        """*command* for *filenames*; one that starts with a dash would be read as an option."""
        apply = ["--apply"] if self._global_apply_var.get() else []
        if any(name.startswith("-") for name in filenames):
            return ["introvideo", command, *apply, "--", *filenames]
        return ["introvideo", command, *filenames, *apply]

    def _introvideo_add(self) -> None:
        from .introvideo import VIDEO_EXTENSIONS

        cfg = load_config()
        folder = cfg.intro_randomizer_dir
        paths = self.filedialog.askopenfilenames(
            title="Select intro video(s) to add",
            initialdir=folder if folder else str(Path.home()),
            filetypes=[
                ("Video files", " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS))),
                ("All files", "*.*"),
            ],
        )
        if not paths:
            return
        self._run_cli(
            "spindoctor", self._introvideo_args("add", [str(Path(p)) for p in paths]),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_toggle(self) -> None:
        """Disable the picked videos, or enable them when all are disabled. Of a
        mixed selection the enabled ones are disabled; a second click enables all."""
        picked = self._introvideo_picked()
        if not picked:
            self._flash_validation("Pick one or more videos in the list first.")
            return
        enabled = [v.filename for v in picked if v.enabled]
        # No question first: a disabled video moves to Disabled\ and is never deleted.
        self._run_cli(
            "spindoctor",
            self._introvideo_args("remove", enabled) if enabled
            else self._introvideo_args("restore", [v.filename for v in picked]),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_play_next(self) -> None:
        """Put in the picked video, or a random one with none picked."""
        picked = self._introvideo_picked()
        if len(picked) > 1:
            self._flash_validation("Pick one video, or none for a random one.")
            return
        if picked and not picked[0].enabled:
            self._flash_validation("That video is disabled. Click Enable first.")
            return
        self._run_cli(
            "spindoctor", self._introvideo_args("swap", [v.filename for v in picked]),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_convert(self) -> None:
        """Convert the picked videos HyperSpin can't play, or all of them with
        none picked, into MP4s it plays; with Apply off, only print what would be done."""
        names = self._introvideo_unplayable()
        if not names:
            self._flash_validation("HyperSpin can play all of these: there is nothing to convert.")
            return
        self._run_cli(
            "spindoctor", self._introvideo_args("convert", names if self._introvideo_picked() else []),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_install_autorun(self) -> None:
        delay = self._parse_autorun_delay(self._introvideo_login.minutes)
        if delay == -1:
            return
        args = ["introvideo", "install-autorun"]
        if delay is not None:
            args += ["--delay-minutes", str(delay)]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda rc: self._refresh_introvideo_autorun_status(
                op_failed=(rc != 0 and "--apply" in args),      # a refused preview changed nothing
            ),
        )

    def _introvideo_uninstall_autorun(self) -> None:
        args = ["introvideo", "uninstall-autorun"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda _rc: self._refresh_introvideo_autorun_status(),
        )

    # ── Custom command tab ────────────────────────────────────────────────────

    def _build_custom_tab(self, parent):
        from .gui_parts import Table, menu_button

        frame = self.ttk.Frame(parent, padding=12)
        self._help_text(
            frame,
            text="Say what you want to do under Find, and pick a command. Put a real value in place of each name "
                 "between < and >, such as <ROM>: Enter goes to the next one, and runs the line when none is left. "
                 "Put quotes around a value with spaces.",
        ).pack(fill="x", pady=(0, 8))

        self._custom_commands: dict = {}        # each command's entry by name, once they are read
        self._custom_ready: dict = {}
        self._custom_reading = False
        self._custom_picked = ""                # the row that filled the line
        self._custom_template = ""              # what it filled the line with, before the system went in
        self._custom_filled = ""                # the line as this page wrote it
        self._custom_kept = ""                  # a line you typed that a pick replaced
        self._custom_system_var = self.tk.StringVar(master=self.root)

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 6))
        self.ttk.Label(row, text="Find").pack(side="left")
        self._custom_find_var = self.tk.StringVar(master=self.root)
        find = self.ttk.Entry(row, textvariable=self._custom_find_var)
        find.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self._custom_find_var.trace_add("write", lambda *_a: self._custom_fill_table())

        self._custom_table = Table(
            self, frame, [("command", "Command", 205), ("does", "What it does", 245, True)],
            height=10, empty="Reading the commands…",
        )
        self._custom_table.frame.pack(fill="x")
        tree = self._custom_table.tree
        tree.bind("<<TreeviewSelect>>", lambda _e: self._custom_pick_row())
        tree.bind("<ButtonRelease-1>", self._custom_row_clicked)
        tree.bind("<Return>", lambda _e: self._custom_take_row())
        find.bind("<Return>", lambda _e: self._custom_take_row())
        find.bind("<Down>", lambda _e: self._custom_to_table())

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(10, 4))
        self.ttk.Label(row, text="spindoctor").pack(side="left")
        self._custom_var = self.tk.StringVar(master=self.root)
        self._custom_entry = self.ttk.Entry(row, textvariable=self._custom_var)
        self._custom_entry.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self._custom_entry.bind("<Return>", lambda _e: self._custom_enter())

        row = self.ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 6))
        self._custom_effect = self._responsive_label(row, text="")
        self._custom_effect.pack(side="left", fill="x", expand=True)
        # Packed only while there is a typed line to put back.
        self._custom_back_btn = self.ttk.Button(row, text="Put my line back", command=self._custom_put_back)

        row = self.ttk.Frame(frame)
        row.pack(fill="x")
        self.ttk.Button(row, text="Run", style="Main.TButton", command=self._run_custom).pack(side="left")
        self._custom_options_btn = self.ttk.Button(row, text="Show options", command=self._custom_toggle_options)
        self._custom_options_btn.pack(side="left", padx=(6, 0))
        self._custom_ready_btn = menu_button(self, row, "Ready-made lines", self._custom_ready_items)
        self._custom_ready_btn.pack(side="left", padx=(6, 0))

        self._custom_options = self._make_scrolled_text(
            frame, width=20, height=14, wrap="word", font="TkDefaultFont")
        self._custom_options.tag_configure("name", font="TkFixedFont", spacing1=self._px(6))
        for tag in ("about", "text"):
            indent = self._px(18) if tag == "about" else 0
            self._custom_options.tag_configure(tag, lmargin1=indent, lmargin2=indent)
        self._custom_options.tag_configure("as_written", font="TkFixedFont", wrap="none")
        self._custom_options.configure(state="disabled")
        # Tk would put a tab in the text, and the keyboard couldn't get out again.
        for key, step in (("<Tab>", "tk_focusNext"), ("<Shift-Tab>", "tk_focusPrev")):
            self._custom_options.bind(
                key, lambda event, step=step: (getattr(event.widget, step)().focus_set(), "break")[1])
        self._custom_options_open = False
        self._custom_options_for = None

        self._custom_var.trace_add("write", lambda *_a: self._custom_line_changed())
        self._global_apply_var.trace_add("write", lambda *_a: self._custom_apply_changed())
        self._custom_line_changed()
        self._when_shown("Console", self._custom_read_commands)
        return frame

    # -- the list of commands ------------------------------------------------
    def _custom_read_commands(self) -> None:
        """Read the list once. It comes from the CLI, in a process of its own: loading
        the CLI here would hold up the window."""
        if self._custom_commands or self._custom_reading:
            return
        self._custom_reading = True
        self._custom_table.set_empty("Reading the commands…")

        def done(entries):
            self._custom_reading = False
            self._custom_commands = {entry["command"]: entry for entry in entries}
            self._custom_ready = _ready_made_lines(self._custom_commands)
            self._custom_fill_table()
            self._custom_line_changed()

        def failed(_exc):
            self._custom_reading = False
            self._custom_table.set_empty(
                "The commands couldn't be read. Open this page again to try once more. You can still type one below.")

        self._run_background(lambda: self._cli_json(["commands", "--json"], timeout=120), done, failed)

    def _custom_fill_table(self) -> None:
        if not self._custom_commands:
            return
        others = [{"command": name, "does": does, "about": ""} for name, does in _LINES_WITHOUT_COMMAND]
        found = _find_commands([*self._custom_commands.values(), *others], self._custom_find_var.get())
        self._custom_table.set_empty("No command has all of these words. Try fewer, or another one.")
        self._custom_table.fill((entry["command"], [entry["command"], entry["does"]]) for entry in found)
        if not self._custom_table.tree.selection():
            self._custom_table.tree.yview_moveto(0)

    def _custom_to_table(self) -> str:
        """From Find down to the rows, as in a dropdown."""
        tree = self._custom_table.tree
        rows = tree.get_children()
        if rows:
            tree.focus_set()
            if not tree.selection():
                tree.focus(rows[0])
                tree.selection_set(rows[0])
        return "break"

    def _custom_pick_row(self) -> None:
        """Fill the line for the row that was picked. Filling the table again keeps
        its row picked, which is no new pick."""
        row = "".join(self._custom_table.tree.selection()[:1])
        if row and row != self._custom_picked:
            self._custom_picked = row
            self._custom_put_in(_first_line(row, self._custom_commands, self._custom_ready.get(row, ())))

    def _custom_row_clicked(self, event) -> None:
        if self._custom_table.tree.identify_row(event.y):
            self._custom_take_row()

    def _custom_take_row(self) -> str:
        """Go on to the line, with the picked row's command in it: the first row when none is picked."""
        tree = self._custom_table.tree
        rows = tree.get_children()
        row = "".join(tree.selection()[:1]) or (rows[0] if rows else "")
        if row:
            tree.focus(row)
            tree.selection_set(row)
            self._custom_picked = row
            self._custom_put_in(_first_line(row, self._custom_commands, self._custom_ready.get(row, ())))
            self._custom_entry.focus_set()
        return "break"

    # -- the line ------------------------------------------------------------
    def _custom_line(self, text: Optional[str] = None) -> _ConsoleLine:
        return _ConsoleLine(self._custom_var.get() if text is None else text, self._custom_commands)

    def _custom_put_in(self, template: str) -> None:
        """Fill the line from *template*, with the sidebar's system and Apply changes in
        it, and select what is left to fill in. A line you typed can be put back."""
        text, system = template, self._custom_system_var.get().strip()
        if system and self._custom_line(template).name not in _NEW_SYSTEM_COMMANDS:
            text = text.replace("<SYSTEM>", _quoted(system))
        if self._global_apply_var.get():
            text = self._custom_line(text).with_apply(True)
        before = self._custom_var.get()
        if before.strip() and before not in (self._custom_filled, text):
            self._custom_kept = before
            self._custom_back_btn.pack(side="right", padx=(6, 0), before=self._custom_effect)
        self._custom_template = template
        self._custom_write(text)

    def _custom_write(self, text: str) -> None:
        self._custom_filled = text
        self._custom_var.set(text)
        self._custom_select_blank()

    def _custom_select_blank(self) -> None:
        """Select the first placeholder, to type over it; without one, go to the end."""
        entry = getattr(self, "_custom_entry", None)
        if entry is None:
            return
        blank = _BLANK.search(self._custom_var.get())
        entry.selection_clear()
        entry.icursor(blank.end() if blank else "end")
        if blank:
            entry.selection_range(blank.start(), blank.end())
        entry.xview(max(0, blank.start() - 30) if blank else "end")

    def _custom_enter(self) -> str:
        """Enter in the line: on to the next placeholder, and run it once none is left."""
        entry = self._custom_entry
        blank = _BLANK.search(self._custom_var.get())
        if blank and not (entry.selection_present() and entry.index("sel.first") == blank.start()):
            self._custom_select_blank()
        else:
            self._run_custom()
        return "break"

    def _custom_put_back(self) -> None:
        """Swap the line with the one you typed before; a second press swaps back
        what you changed in the meantime."""
        line, now = self._custom_kept, self._custom_var.get()
        self._custom_kept = "" if now == self._custom_filled else now
        if not self._custom_kept:
            self._custom_back_btn.pack_forget()
        self._custom_var.set(line)
        self._custom_entry.focus_set()
        self._custom_entry.icursor("end")

    def _custom_system_changed(self) -> None:
        """Another system in the sidebar: a line that is still as it was filled follows it."""
        if self._custom_template and self._custom_var.get() == self._custom_filled:
            self._custom_put_in(self._custom_template)

    def _custom_apply_changed(self) -> None:
        """Apply changes was switched: put --apply in the line, or take it out. What you
        type yourself stays until the next switch."""
        before = self._custom_var.get()
        after = self._custom_line().with_apply(bool(self._global_apply_var.get()))
        if before == self._custom_filled:
            self._custom_filled = after
        if after != before:
            self._custom_var.set(after)
        else:
            self._custom_line_changed()

    def _custom_line_changed(self) -> None:
        """Say what Run does with the line as it is now."""
        line = self._custom_line()
        style, text = _what_happens(line)
        if (style == "Ok.TLabel" and self._global_apply_var.get() and "--apply" not in line.given
                and line.with_apply(True) != line.raw):
            text += " To make the changes, add --apply."
        self._custom_effect.configure(style=style, text=text)
        ready = self._custom_ready.get(line.name, [])
        more = ready and ready != [_first_line(line.name, self._custom_commands, ready)]
        self._custom_ready_btn.state(["!disabled" if more else "disabled"])
        if self._custom_options_open:
            self._custom_show_options(line)

    def _custom_ready_items(self) -> list:
        return [(text, lambda text=text: self._custom_take_line(text))
                for text in self._custom_ready.get(self._custom_line().name, ())]

    def _custom_take_line(self, text: str) -> None:
        self._custom_put_in(text)
        self._custom_entry.focus_set()

    # -- what a command takes ------------------------------------------------
    def _custom_toggle_options(self) -> None:
        self._custom_options_open = not self._custom_options_open
        self._custom_options_btn.configure(text="Hide options" if self._custom_options_open else "Show options")
        if self._custom_options_open:
            self._custom_options.pack(fill="both", expand=True, pady=(8, 0))
            self._custom_show_options(self._custom_line())
        else:
            self._custom_options.pack_forget()

    def _custom_show_options(self, line: _ConsoleLine) -> None:
        """The help of the command in the line: what it does, and each thing it takes."""
        if self._custom_options_for == (line.name, bool(self._custom_commands)):
            return
        self._custom_options_for = (line.name, bool(self._custom_commands))
        box = self._custom_options
        box.configure(state="normal")
        box.delete("1.0", "end")
        if line.info is None:
            box.insert("end", "Pick a command above, or type one, to see what it takes." if self._custom_commands
                       else "The commands aren't read yet.", "text")
        else:
            for paragraph in line.info["help"]:
                box.insert("end", paragraph + "\n\n", "as_written" if "\n" in paragraph else "text")
            for argument in line.info["arguments"]:
                box.insert("end", argument["name"] + "\n", "name")
                box.insert("end", ("Needed." if argument["required"] else "Can be left out.") + "\n", "about")
            for option in line.info["options"]:
                names = ", ".join(option["names"] + option["off"]) + (f" {option['takes']}" if option["takes"] else "")
                box.insert("end", names + "\n", "name")
                about = " ".join(filter(None, ["Needed." if option["required"] else "", option["help"]]))
                box.insert("end", (about or "No description.") + "\n", "about")
        box.configure(state="disabled")
        box.yview_moveto(0)

    def _run_custom(self) -> None:
        raw = self._custom_var.get().strip()
        if not raw:
            self._flash_validation("Pick a command first, or type one.")
            return
        lines = [line for line in raw.splitlines() if line.strip()]
        if len(lines) > 1:
            self._flash_validation(f"The text in the box has {len(lines)} lines. Run one command at a time, "
                                   "and put a long one on one line.")
            return
        try:
            args = _without_program(_split_command(raw))
        except ValueError as exc:
            self._report_action_error(
                "custom parse",
                "Couldn't parse arguments",
                f"Could not split your command into arguments:\n  {exc}\n\n"
                "Common cause: an unmatched quote — make sure every "
                '"" or \'\' you opened is closed.',
            )
            return
        # Before we shell out: some commands take the name as it is ("mainmenu add MAME>").
        unfilled = [a for a in args if _BLANK.search(a)]
        if unfilled:
            self._custom_select_blank()
            self._flash_validation(
                " and ".join(f'"{a}"' for a in unfilled)
                + (" still has" if len(unfilled) == 1 else " still have")
                + " a placeholder in it. Put a real value there, without the < and >, then click Run."
            )
            return
        deletes = _deletes_for_good(args)
        if deletes and not self.messagebox.askyesno(
            "Delete for good?",
            f"This deletes {deletes}. It can't be undone.\n\nRun it?",
        ):
            return
        self._run_cli("spindoctor", args)

    # ── Subprocess execution ──────────────────────────────────────────────────

    def _refused_as_busy(self) -> bool:
        """Say so, and return True, while something else is changing files.

        Two at once could each write over what the other changed.
        """
        if getattr(self, "_mm_save_running", False):
            message = "Main Menu.xml is still being saved. Try again when it finishes."
        elif getattr(self, "_file_job", ""):
            message = f"{self._file_job} is still running. Try again when it finishes."
        elif getattr(self, "_proc", None) is not None:
            message = ("Another command is still running. Wait for it to finish or "
                       "click Stop in the bottom bar.")
        else:
            return False
        self.messagebox.showinfo("Busy", message)
        return True

    def _run_cli(
        self,
        binary: str,
        args: Sequence[str],
        on_complete: Optional[Callable[[int], None]] = None,
    ) -> bool:
        """Spawn `binary args…` in the background and stream output to the panel.

        Returns True if the command started. On False (busy, CLI missing,
        launch failed) *on_complete* never runs, so callers that set
        something up for it must undo that themselves.
        """
        # A chained step started from the done callback of a run the user
        # stopped: end the chain here instead of running the next step.
        if getattr(self, "_in_stopped_callback", False):
            self._chain_end()
            self._set_status("Stopped. The remaining steps were skipped.")
            return False
        # _proc stays set until _on_proc_done finalizes the run, so this
        # also covers a process that has exited while its output and done
        # marker are still queued; starting another run then would let
        # the old marker finalize the new one.
        if self._refused_as_busy():
            return False
        try:
            argv = resolve_cli_command(binary) + list(args)
        except CliNotFoundError as exc:
            self._record_action(_format_argv([binary] + _hide_secrets(args)[0]),
                                f"\n[error] It couldn't start: {exc}\n", exit_code=1)
            # CliNotFoundError already carries an actionable message
            # explaining where the binary was looked for; surface that
            # plus the most common fix (pip install -e .) for dev
            # checkouts and (keep all 5 exes in one folder) for frozen
            # builds.
            self.messagebox.showerror(
                "SpinDoctor CLI not found",
                f"{exc}\n\n"
                "Common fixes:\n"
                "• Frozen / Windows binary install: re-download the standalone "
                "GUI EXE if it is damaged.\n"
                "• Source install: re-run `pip install -e .` from the "
                "repo root so the console scripts get registered.",
            )
            self._chain_end()
            return False

        # Tag the run so the Logs tab can label it, and prepend a banner to the
        # streaming output so the user can't miss "this was a preview, not a
        # real change".
        is_dry_run = _is_dry_run(args)
        shown_args, hidden = _hide_secrets(args)
        argv_str = _format_argv(argv[:len(argv) - len(shown_args)] + shown_args)
        record = _RunRecord(
            started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            argv_str=argv_str,
            dry_run=is_dry_run,
        )
        record.is_check = bool(args) and args[0] in _CHECK_COMMANDS
        record.args = shown_args
        # Build a human-readable slug from the binary tag + positional args
        # so auto-saved log files get a meaningful name (e.g. "recent_rebuild"
        # rather than "--apply" or "--verbose").
        _bin_tag = binary[len("spindoctor-"):] if binary.startswith("spindoctor-") else ""
        _positional = [a for a in shown_args if not a.startswith("-")]
        _slug_parts = ([_bin_tag] if _bin_tag else []) + _positional
        record.command_slug = "_".join(_slug_parts) if _slug_parts else "run"
        # With the EXE, argv starts with its whole path, which fills the column.
        record.title = _format_argv([binary] + shown_args)
        # _run_history is a bounded deque(maxlen=200) — append is O(1)
        # and oldest entries are evicted automatically.
        self._run_history.append(record)
        self._current_run = record

        banner = "\n=== DRY RUN ===\n" if is_dry_run else ""
        # A new command always shows its own output, even if the reader
        # had scrolled up through an earlier run.
        self._append_output(f"{banner}\n$ {argv_str}\n", follow=True)
        record.append(f"$ {argv_str}\n")
        # Monotonic clock so we can report "OK in 3s" / "FAILED in 12s"
        # when the run finishes, without being skewed by wall-clock
        # adjustments during a long migration.
        self._run_started_monotonic = time.monotonic()
        self._run_label = f"{binary} {shown_args[0] if args else ''}".strip()
        self._running_status = (
            f"{'[DRY RUN] ' if is_dry_run else ''}Running: "
            f"{binary} {' '.join(shown_args)}"
        )
        self._set_status(self._running_status)
        self._stop_btn.configure(state="normal")
        self._set_busy(True)
        # Logs tab refreshes itself from _run_history when it's open;
        # nudge it now so the new row appears immediately.
        self._refresh_logs_tab()

        # Force unbuffered output from the child so progress bars / per-row
        # status lines arrive in real time. PyInstaller-frozen Click apps
        # otherwise buffer aggressively when stdout isn't a tty.
        env = os.environ.copy()
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # Without a terminal, tables are drawn 80 columns wide and progress
        # bars not at all.
        env["COLUMNS"] = str(self._output_columns())
        env["SPINDOCTOR_PROGRESS"] = "lines"

        try:
            self._proc = subprocess.Popen(
                argv,
                # DEVNULL, not inherit: when the GUI is launched from a
                # terminal the child would otherwise share that terminal's
                # stdin, and any prompt (mainmenu edit, config init, an
                # unexpected picker) would block forever waiting for input
                # the GUI window can't supply. With /dev/null the prompt
                # sees EOF and the CLI aborts cleanly instead of hanging.
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError as exc:
            from ._errors import humanize_oserror
            why = humanize_oserror(exc, action=f"launch {argv[0]}")
            self._tell(f"\n[error] It couldn't start: {why}\n")
            self.messagebox.showerror("Could not launch", why)
            self._stop_btn.configure(state="disabled")
            self._set_busy(False)
            # Clear the per-run timing state before bailing — otherwise
            # the next successful run's _on_proc_done picks up the
            # stale monotonic timestamp and reports a hugely inflated
            # "OK in N s" elapsed.
            self._run_started_monotonic = None
            self._run_label = ""
            # The record was already added to History; don't leave it
            # showing "running" forever.
            if self._current_run is not None:
                self._current_run.exit_code = 1
                self._current_run = None
                self._refresh_logs_tab()
            self._chain_end()
            self._set_status("Ready.")
            return False

        self._proc_on_complete = on_complete
        # Only once it runs: a start refused as busy must leave the running one's.
        self._test_run_active = _launches_games(args)
        self._games_command = args[0] if args else ""
        self._show_stop_after_game()
        self._reader_thread = threading.Thread(
            target=self._pump_output,
            args=(self._proc, on_complete, hidden),
            daemon=True,
        )
        self._reader_thread.start()
        return True

    def _output_columns(self) -> int:
        """How many characters fit across the Output panel, from 80 to 120.

        No more than that: History shows the same text in a narrower box.
        """
        try:
            font = self._named_font("TkFixedFont")
            columns = (self._output.winfo_width() - 2 * self._px(8)) // font.measure("0")
        except Exception:  # noqa: BLE001 - not drawn yet
            return 80
        return max(80, min(120, columns))

    def _pump_output(
        self,
        proc: subprocess.Popen,
        on_complete: Optional[Callable[[int], None]],
        hidden: Sequence[str] = (),
    ) -> None:
        # Runs on a worker thread; everything it touches goes through the queue
        # so the Tk main loop stays the only thread mutating widgets.
        # Explicit guard rather than `assert` — assertions are stripped
        # under `python -O` (used in some PyInstaller builds) and the
        # NoneType iteration below would otherwise throw a confusing
        # AttributeError into the worker.
        if proc.stdout is None:
            self._line_queue.put(_DoneMarker(proc.wait(), on_complete, proc))
            return
        try:
            while True:
                line = proc.stdout.readline(_OUTPUT_CHUNK_CHARS)
                if not line:
                    break
                self._line_queue.put(_without(hidden, line))
        finally:
            rc = proc.wait()
            self._line_queue.put(f"\n[exit code {rc}]\n")
            # Sentinel — the queue drain handler uses this to flip UI state
            # back to idle and fire the optional completion callback.
            self._line_queue.put(_DoneMarker(rc, on_complete, proc))

    def _call_on_tk(self, fn, *args) -> None:
        """Run ``fn(*args)`` on the Tk thread. Safe from any thread, unlike
        ``root.after``, which fails or crashes Tcl when called from a worker."""
        self._tk_calls.put((fn, args))

    def _run_tk_calls(self) -> None:
        for _ in range(100):
            try:
                fn, args = self._tk_calls.get_nowait()
            except queue.Empty:
                return
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001 - one bad callback must not stop the loop
                try:
                    self._append_output(f"\n[background task error: {exc!r}]\n")
                except Exception:  # noqa: BLE001
                    pass

    def _drain_queue(self) -> None:
        # CRITICAL: this loop is the only path that transitions the GUI
        # out of the "running" state. If anything inside raises and
        # propagates, the ``root.after(50, …)`` re-registration at the
        # bottom never runs, and the user is left with a permanently
        # busy GUI (the symptom: backup finishes, files appear in the
        # destination, but the tab badge / Stop button / status bar
        # never clear). Wrap *everything* in try/except so the loop
        # always re-arms.
        pending = []

        def flush_output():
            if pending:
                text = "".join(pending)
                pending.clear()
                self._tell(text)

        self._run_tk_calls()
        try:
            # Bound each tick and batch widget inserts so verbose commands
            # cannot starve redraws or the Stop button.
            for _ in range(200):
                try:
                    item = self._line_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    if isinstance(item, _DoneMarker):
                        flush_output()
                        self._on_proc_done(item)
                    else:
                        pending.append(item)
                except Exception as exc:  # noqa: BLE001 — never break drain
                    try:
                        self._append_output(
                            f"\n[drain error: {exc!r}]\n"
                        )
                    except Exception:  # noqa: BLE001
                        pass

            # Stuck detector. If the subprocess has exited (poll() is
            # non-None) but no DoneMarker has shown up after a couple of
            # drain ticks, Rich's pipe-mode progress output may have
            # buffered without a trailing newline and the
            # ``for line in proc.stdout`` loop in _pump_output is still
            # waiting on EOF. Synthesize a marker so we don't sit in
            # the running state forever.
            flush_output()
            if self._line_queue.empty():
                self._check_stuck_proc()
            else:
                self._stuck_check_since = None
        except Exception as exc:  # noqa: BLE001 — outer guard
            try:
                self._append_output(f"\n[drain error: {exc!r}]\n")
            except Exception:  # noqa: BLE001
                pass

        # Always re-arm, even if the body above raised.
        try:
            delay = 1 if not self._line_queue.empty() else 50
            self._drain_after_id = self.root.after(delay, self._drain_queue)
        except Exception:  # noqa: BLE001 — root may be destroyed
            self._drain_after_id = None

    def _check_stuck_proc(self) -> None:
        """Detect a subprocess that exited but never sent a DoneMarker.

        Rich's ``Progress`` in non-tty (pipe) mode can leave the
        ``for line in proc.stdout`` iterator in ``_pump_output`` waiting
        on a missing trailing newline, so the ``finally`` block that
        enqueues the DoneMarker never runs. When we detect that
        ``self._proc`` has exited but no marker has been processed for
        ≥ 2 drain ticks (~100 ms), synthesize one so the UI un-sticks.
        """
        proc = self._proc
        if proc is None:
            self._stuck_check_since = None
            return
        try:
            rc = proc.poll()
        except Exception:  # noqa: BLE001
            self._stuck_check_since = None
            return
        if rc is None:
            # Still running — no stuck condition.
            self._stuck_check_since = None
            return

        now = time.monotonic()
        first_seen = getattr(self, "_stuck_check_since", None)
        if first_seen is None:
            self._stuck_check_since = now
            return
        if now - first_seen < 0.1:
            return
        # Subprocess has been exited for at least 100 ms with no
        # DoneMarker. Force a finalization. Reset the marker first so
        # we don't re-fire if a real marker shows up later.
        self._stuck_check_since = None
        try:
            self._append_output(
                "\n[recovered: subprocess exited but stdout did not "
                "close cleanly — finalizing run anyway]\n"
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            # Keep the run's callback, or a chained workflow loses its
            # next step; the real marker, if it still arrives, is then
            # ignored as stale.
            self._on_proc_done(
                _DoneMarker(rc, getattr(self, "_proc_on_complete", None), proc),
            )
        except Exception:  # noqa: BLE001
            pass

    def _unsaved_changes(self) -> list[str]:
        """What closing would lose, one line for each page that has some."""
        found = []
        fields = sum(self._setup_field_edited(key) for key in getattr(self, "_setup_vars", {}))
        if fields:
            found.append(f"Setup: {fields} field{'s' if fields != 1 else ''}")
        if getattr(self, "_mm_dirty", False):
            found.append("Systems: the order or visibility of the main menu")
        if getattr(self, "_ws_pending", {}):
            names = {row.name.lower(): row.name for row in self._ws_rows}
            found.append(f"Systems: where {_listed([names.get(key, key) for key in self._ws_pending])} "
                         f"{'starts' if len(self._ws_pending) == 1 else 'start'}")
        if getattr(self, "_ovr_fold", None) is not None:
            if self._ovr_unsaved():
                found.append(f"Systems: the settings of {_listed(self._ovr_unsaved())}")
            if self._ovr_title_edits:
                found.append(f"Systems: the window title of {_listed(sorted(self._ovr_title_edits))}")
        orders = set(getattr(self, "_gwm_drafts", {}))
        if getattr(self, "_gwm_dirty", False):
            orders.add(self._gwm_loaded_system)
        if orders:
            found.append(f"Games: the game order of {', '.join(sorted(orders))}")
        return found

    def _running_job(self) -> str:
        """What closing would cut short, or ""."""
        proc = getattr(self, "_proc", None)
        if proc is not None and proc.poll() is None:
            return getattr(self, "_run_label", "") or "A command"
        if getattr(self, "_mm_save_running", False):
            return "Saving Main Menu.xml"
        return getattr(self, "_file_job", "")

    def _close_confirmed(self) -> bool:
        """Ask before closing loses something; True when it's fine to close."""
        parts = []
        unsaved, job = self._unsaved_changes(), self._running_job()
        if unsaved:
            parts.append("These changes are not saved:\n" + "\n".join(f"• {line}" for line in unsaved))
        if job:
            parts.append(f"Still running: {job}\nClosing stops it, and its work can be left half done.")
        return not parts or bool(self.messagebox.askyesno(
            "Close SpinDoctor?", "\n\n".join(parts + ["Close anyway?"]), icon="warning", default="no",
        ))

    def _on_close(self) -> None:
        """Ask first if closing loses something. Then persist GUI state,
        cancel the pending _drain_queue, terminate any running child, and
        let the window destroy.

        Without the after-cancel guard, the next ``after`` callback fires
        on a destroyed root and raises ``TclError`` on stderr, which
        startles users closing the GUI while a command is mid-stream.

        Without the process terminate, closing the window while a
        multi-minute audit or migrate is mid-stream leaves the child
        running headless on Windows (the reader thread is daemonic, so
        its parent GUI process exits cleanly, but the orphan
        ``spindoctor.exe`` keeps eating CPU until it finishes on its own).

        Window geometry and the last-active tab are saved here (not on
        every Configure / TabChanged event) so we don't thrash
        config.json during a window-edge drag.
        """
        try:
            if not self._close_confirmed():
                return
        except Exception:  # noqa: BLE001 - a failed check must not keep the window open
            pass
        # Best-effort save — never block close on an I/O error.
        try:
            self._save_gui_state()
        except Exception:  # noqa: BLE001 - persistence is non-load-bearing
            pass
        try:
            if getattr(self, "_drain_after_id", None) is not None:
                self.root.after_cancel(self._drain_after_id)
                self._drain_after_id = None
        except Exception:  # noqa: BLE001 - after_cancel can race on destroy
            pass
        # Stop a still-running worker so it can't keep changing files after
        # the window is gone. The reader thread is daemonic, so any output
        # still in flight is dropped.
        proc = getattr(self, "_proc", None)
        if proc is not None and proc.poll() is None:
            # A game test gets a few seconds to close its game and put the
            # play statistics back; `spindoctor test --recover` does the rest.
            if getattr(self, "_test_run_active", False) and self._test_request_stop():
                try:
                    proc.wait(timeout=10)
                except (subprocess.TimeoutExpired, OSError, AttributeError):
                    pass
            try:
                stop_worker(proc, timeout=3.0)
            except (OSError, AttributeError):
                pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _save_gui_state(self) -> None:
        """Persist window geometry, maximized state, and last-active tab into config.json.

        Called from `_on_close` only — not on every <Configure> event —
        so the save happens once per session and config.json doesn't
        thrash during a window-edge drag.

        Geometry is only updated when the window is *not* maximized so
        the saved normal-state size is preserved for when the user later
        un-maximizes the window.
        """
        self._gm_save_settings()
        maximized = _is_maximized(self.root)
        if not maximized:
            try:
                geom = self.root.geometry()
            except Exception:  # noqa: BLE001
                geom = ""
        else:
            geom = getattr(load_config(), "gui_window_geometry", "") or ""
        try:
            page = self._tab_base_names[int(self._nb.index("current"))]
        except Exception:  # noqa: BLE001
            page = ""
        cfg = load_config()
        dpi = round(getattr(self, "_dpi_scale", 1.0), 3)
        if (
            getattr(cfg, "gui_window_geometry", "") == geom
            and getattr(cfg, "gui_window_maximized", False) == maximized
            and getattr(cfg, "gui_last_active_page", "") == page
            and getattr(cfg, "gui_window_dpi_scale", 1.0) == dpi
        ):
            return
        cfg.gui_window_geometry = geom
        cfg.gui_window_maximized = maximized
        cfg.gui_last_active_page = page
        cfg.gui_window_dpi_scale = dpi
        save_config(cfg)

    def _on_proc_done(self, marker: "_DoneMarker") -> None:
        # CRITICAL: every transition out of the "running" UI state lives
        # in this method. If any single step raises (e.g. ``_refresh_logs_tab``
        # after a tab swap, ``_set_busy`` on a destroyed widget),
        # the rest of the cleanup is skipped and the GUI stays busy
        # forever. Wrap the body in try/finally and re-do the essentials
        # in ``finally`` so the user always escapes the running state.
        #
        # Chaining guard: if marker.callback calls _run_cli (the normal
        # pattern for multi-step workflows like _refresh_all_wheels), that
        # call stores the *next* Popen into self._proc before this
        # finally block runs.  We must NOT overwrite that with None or
        # call _set_busy(False) — doing so disconnects the GUI from the
        # new subprocess and leaves it stuck in the "running" state with
        # no DoneMarker ever arriving.  Snapshot self._proc here; the
        # finally block only tears down state when self._proc is still the
        # same object (i.e. the callback did NOT start a new process).
        if marker.proc is not None and marker.proc is not self._proc:
            return  # stale: that run was already finalized
        old_proc = self._proc
        stopped = bool(getattr(self, "_stop_requested", False))
        was_dry_run = False
        try:
            # Stamp the result on the run record + emit a closing banner for
            # a finished preview. It says how to go ahead, not that nothing
            # was written: some previews do save a list or a report. Real
            # applies don't get a banner — the output panel already shows
            # command-specific success messages.
            outcome = STOPPED if stopped else ""
            if self._current_run is not None:
                self._current_run.finish(marker.rc, stopped=stopped)
                outcome = self._current_run.outcome
                was_dry_run = self._current_run.dry_run
                if was_dry_run and marker.rc == 0 and not stopped:
                    footer = _SCAN_ONLY_FOOTERS.get(getattr(self, "_run_label", ""), (
                        "\n=== DRY RUN COMPLETE ===\n"
                        "This was a preview. To make the changes, turn on Apply changes and "
                        "run it again.\n"
                    ))
                    self._tell(footer)
                elif not stopped and self._current_run.why_nothing_ran():
                    self._tell(f"\n{self._current_run.why_nothing_ran()}\n")
                self._maybe_save_run_log(self._current_run)

            # Compute elapsed wall-clock for the status bar summary.
            # Falls back to '' if _run_cli wasn't called via the normal path
            # (e.g. older code paths that didn't stamp the monotonic clock).
            start = getattr(self, "_run_started_monotonic", None)
            elapsed_str = ""
            if start is not None:
                elapsed = time.monotonic() - start
                if elapsed < 60:
                    elapsed_str = f" in {elapsed:.1f}s"
                else:
                    mins, secs = divmod(int(elapsed), 60)
                    elapsed_str = f" in {mins}m{secs:02d}s"
            label = getattr(self, "_run_label", "") or "Last command"

            if outcome == STOPPED:
                self._set_status(f"{label} — {STOPPED}{elapsed_str}.")
            elif outcome == FOUND_PROBLEMS:
                self._set_status(f"{label} — {FOUND_PROBLEMS}{elapsed_str}. See Output or the History page.")
            elif marker.rc == 0 and was_dry_run:
                self._set_status(f"{label} — {PREVIEW} {DONE}{elapsed_str}. See Output or the History page.")
            elif marker.rc == 0:
                self._set_status(f"{label} — {DONE}{elapsed_str}.")
            else:
                self._set_status(f"{label} — {FAILED}{elapsed_str} (exit code {marker.rc}). "
                                 "See Output or the History page.")

            # Re-render the Logs tab so the row's exit-code column updates.
            try:
                self._refresh_logs_tab()
            except Exception:  # noqa: BLE001 — widget race
                pass

            # Cleared first so a chained step's _run_cli isn't refused as
            # Busy. After Stop, _stop_requested makes that _run_cli end the
            # chain instead of starting the next step.
            self._proc = None
            self._proc_on_complete = None
            self._test_run_active = False
            self._show_stop_after_game()
            self._in_stopped_callback = stopped
            if marker.callback is not None:
                try:
                    marker.callback(marker.rc)
                except Exception as exc:  # noqa: BLE001 — never let a callback crash the UI
                    self._append_output(f"\n[callback error: {exc}]\n")
        except Exception as exc:  # noqa: BLE001 — surface but never swallow cleanup
            try:
                self._append_output(
                    f"\n[internal error finalizing run: {exc!r}]\n"
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            # The stuck-checker is per-subprocess; always reset it.
            self._stuck_check_since = None
            self._in_stopped_callback = False
            if stopped:
                self._stop_requested = False
            # Only tear down the running state when the callback did NOT
            # start a new process.  If it did, _run_cli has already set up
            # fresh state (new _RunRecord, busy=True, etc.) and we must
            # leave it intact so the next subprocess gets its own
            # DoneMarker. (_proc was cleared before the callback.)
            chain_started = self._proc is not None and self._proc is not old_proc
            if not chain_started:
                # Guarantee the GUI leaves the running state regardless of
                # what raised above. Each of these is individually guarded
                # because a TclError on one widget shouldn't stop the others.
                self._proc = None
                self._test_run_active = False
                self._show_stop_after_game()
                self._current_run = None
                self._run_started_monotonic = None
                self._run_label = ""
                try:
                    self._stop_btn.configure(state="disabled")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self._set_busy(False)
                except Exception:  # noqa: BLE001
                    pass
                # After the last step of a chain, and also after a stop or an
                # error: part of the work may be done.
                if not was_dry_run:
                    try:
                        self._reload_changed_views()
                    except Exception:  # noqa: BLE001
                        pass

    def _maybe_save_run_log(self, record: "_RunRecord") -> None:
        """Back up a finished run's exact output to output_dir as a .txt file.

        Only fires when the "Save Log" checkbox is checked. The Logs tab
        already keeps this same content in memory for the session — this
        is purely a durable copy for cabinet owners who want to keep or
        share a record after the GUI closes.
        """
        if not self._global_savelog_var.get():
            return
        cfg = load_config()
        if not cfg.output_dir:
            self._append_output(
                "\n[Save Log] No log was saved: set the folder for 'Saved logs and generated "
                "files' on the Setup page first.\n"
            )
            return
        out_dir = Path(cfg.output_dir)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            # Two runs of one command can start within a second.
            path = unique_path(out_dir / _default_run_log_filename(record))
            _write_run_log(record, path)
            self._append_output(f"\n[Save Log] wrote {path}\n")
        except OSError as exc:
            from ._errors import humanize_oserror
            self._append_output(
                f"\n[Save Log] failed: "
                f"{humanize_oserror(exc, action='write log file')}\n"
            )

    def _stop_running(self) -> None:
        if self._proc is None or self._proc.poll() is not None:
            return
        # Off the Tk thread: stop_worker waits briefly for a one-file
        # launcher to clean up after its worker is ended.  A game test asks
        # the run to stop first (it closes the game and puts RocketLauncher's
        # statistics back), and is only ended if it doesn't in time.
        if getattr(self, "_test_run_active", False) and self._test_request_stop():
            threading.Thread(target=self._stop_test_worker, args=(self._proc,), daemon=True).start()
        else:
            threading.Thread(target=stop_worker, args=(self._proc,), daemon=True).start()
        # Chained workflows (Preflight, Full metadata refresh, wheel
        # refreshes) start their next step from the done callback; this
        # makes that start end the chain instead.
        self._stop_requested = True
        self._running_status = "Stopping"
        self._set_status(self._running_status)
        # Disable Stop immediately so a frantic double-click doesn't
        # land on the next process before it's even spawned. The
        # eventual _on_proc_done sets state back to disabled too, but
        # without this the button stays "armed" while we wait for the
        # 50 ms drain to deliver the DoneMarker.
        self._stop_btn.configure(state="disabled")

    def _shrink_status_right(self) -> None:
        """Let the status bar's right cluster shrink after hiding a widget.

        Tk keeps a grid master at its old size once its last slave is
        removed, which would leave a blank gap where Stop used to be.
        Resetting the frame's own size fixes that; with slaves still
        gridded, propagation overrides it, so it's always safe to call.
        """
        right = getattr(self, "_status_right", None)
        if right is not None:
            right.configure(width=1, height=1)

    def _set_busy(self, busy: bool) -> None:
        """Show / hide the progress bar and Stop button in the status bar.

        Called by ``_run_cli`` when a subprocess is launched and by
        ``_on_proc_done`` when it exits. Defaults to the indeterminate
        spinner; when ``_chain_progress`` is set (active chained workflow,
        e.g. Full Metadata Refresh's fetch-meta → fetch-media → update-db),
        switches to a determinate bar so the user can see "step 2 of 3"
        progress visually, not just in the status text.

        Chained workflows start their next step from the done callback,
        before the previous step's teardown, so this stays True between
        steps and Stop doesn't flicker.

        Failures are swallowed because Tk widgets can race with window
        destruction during shutdown.
        """
        bar = getattr(self, "_busy_bar", None)
        if bar is None:
            return
        stop = getattr(self, "_stop_btn", None)
        try:
            if busy:
                chain = getattr(self, "_chain_progress", None)
                bar.grid(row=0, column=1, padx=(6, 0))
                if stop is not None:
                    stop.grid(row=0, column=2, padx=(6, 0))
                if chain is not None:
                    step, total = chain
                    # Determinate fill: the bar advances at the *start*
                    # of each step (step-1)/total → step/total just
                    # before _on_proc_done would tick it forward. So at
                    # step 2 of 3 we show ~33% (the previous step
                    # finished), filling toward 67% as the user waits.
                    bar.stop()  # in case it was already animating
                    bar.configure(mode="determinate", maximum=total)
                    bar["value"] = max(0, step - 1)
                else:
                    bar.configure(mode="indeterminate")
                    bar.start(80)
            else:
                bar.stop()
                bar.grid_remove()
                if stop is not None:
                    stop.grid_remove()
                self._shrink_status_right()
        except Exception:  # noqa: BLE001 - widget race during teardown
            pass

    def _chain_start(self, total: int) -> bool:
        """Open a chained-workflow progress session.

        Records the total step count so subsequent `_run_cli` calls
        in the chain render a determinate progress bar instead of an
        indeterminate spinner. Cleared by `_chain_end`.

        Returns False (and starts nothing) while another command runs;
        otherwise the first step's _run_cli was refused as Busy and the
        progress state stayed set for every later command.
        """
        if self._refused_as_busy():
            return False
        self._stop_requested = False
        self._chain_progress = (0, max(1, total))
        return True

    def _chain_advance(self, step: int) -> None:
        """Move the chained progress bar to *step* / total."""
        chain = getattr(self, "_chain_progress", None)
        if chain is None:
            return
        _, total = chain
        self._chain_progress = (min(step, total), total)

    def _chain_end(self) -> None:
        """Close a chained-workflow progress session.

        Reverts `_set_busy(True)` to the indeterminate spinner so the
        next standalone command's bar behaves normally.
        """
        self._chain_progress = None

    # ── output panel helpers ──────────────────────────────────────────────────

    def _output_tail_visible(self) -> bool:
        """Whether the Output panel's last line is at least partly on screen.

        Tested in pixels, not as a ``yview()`` fraction: shrinking the
        panel by a few pixels leaves the last line only partly hidden,
        and a fraction cut-off took that for "the reader scrolled away"
        and stopped following for the rest of the session.
        """
        return self._output.dlineinfo("end-1c") is not None

    def _on_output_resized(self, event) -> None:
        """Keep the newest lines on screen when a followed panel resizes."""
        self._output_height = event.height
        if self._output_follow:
            self._output.see("end")

    def _append_output(self, text: str, *, follow: bool = False) -> None:
        # Follow a live log only while the reader is already at its end,
        # or when *follow* asks to (a command the user just started).
        # Hidden output should still open on the newest results.
        follow_tail = (
            follow
            or not self._output.winfo_ismapped()
            or self._output_tail_visible()
        )
        self._output.configure(state="normal")
        truncated = len(text) > _WIDGET_OUTPUT_CHARS
        self._output.insert("end", _fold_long_lines(
            text[-_WIDGET_OUTPUT_CHARS:], int(self._output.index("end-1c").split(".")[1])))
        lines = int(self._output.index("end-1c").split(".")[0])
        if lines >= _WIDGET_OUTPUT_LINES:
            self._output.delete("1.0", f"{lines - _WIDGET_OUTPUT_LINES + 2}.0")
            truncated = True
        counts = self._output.count("1.0", "end-1c", "chars")
        chars = counts[0] if counts else 0
        if chars > _WIDGET_OUTPUT_CHARS - len(_OUTPUT_TRUNCATED):
            excess = max(len(_OUTPUT_TRUNCATED), chars - _WIDGET_OUTPUT_CHARS + len(_OUTPUT_TRUNCATED))
            self._output.delete("1.0", f"1.0+{excess}c")
            truncated = True
        if truncated:
            self._output.insert("1.0", _OUTPUT_TRUNCATED)
            # Trimming invalidates saved Text indices used by Find.
            self._find_matches = []
            self._find_cursor = -1
        if follow_tail:
            self._output.see("end")
        self._output.configure(state="disabled")
        self._recount_find_matches_soon()

    def _clear_output(self) -> None:
        self._output.configure(state="normal")
        self._output.delete("1.0", "end")
        self._output.configure(state="disabled")
        # If the find bar is open, drop its match state — the indices
        # captured for the old buffer are stale now.
        self._find_matches = []
        self._find_cursor = -1
        if getattr(self, "_find_match_var", None) is not None:
            self._find_match_var.set("")

    # ── find-in-output ────────────────────────────────────────────────────────

    _find_matches: list[str] = []  # list of "line.col" start indices
    _find_cursor: int = -1
    _find_recount_id = None
    _find_recount_ms = 300

    def _recount_find_matches_soon(self) -> None:
        """Count new output in Find, too, once for many lines: a count reads all of Output."""
        bar = getattr(self, "_find_bar", None)
        if bar is None or self._find_recount_id or not bar.winfo_manager() or not self._find_var.get():
            return

        def recount() -> None:
            self._find_recount_id = None
            if bar.winfo_manager():
                start = time.monotonic()
                self._refresh_find_matches(move=False)
                self._find_recount_ms = max(300, int((time.monotonic() - start) * 10_000))

        self._find_recount_id = self.root.after(self._find_recount_ms, recount)

    def _find_open(self) -> None:
        """Show the find bar above the Output panel and focus its Entry.

        If the panel is currently hidden (Ctrl+`), reveal it first so
        the find bar isn't operating on an invisible widget. Pre-fills
        the entry with the user's current text selection when one
        exists — matches the find-on-selection idiom of every text
        editor since the 90s.
        """
        # Only reveal a hidden panel: re-showing a visible one moved the
        # divider the user had dragged and rewrote config.json.
        if not self._output_visible:
            try:
                self._toggle_output(visible=True)
            except Exception:  # noqa: BLE001 - toggle_output is defensive enough
                pass
        if not self._find_bar.winfo_ismapped():
            # Before the text's outer frame (text + scrollbar), not the
            # text itself, or the bar lands beside the scrollbar.
            self._find_bar.pack(
                fill="x", padx=4, pady=(4, 0),
                before=getattr(self._output, "_spindoctor_outer_frame", self._output),
            )
        try:
            seed = self._output.get("sel.first", "sel.last")
        except Exception:  # noqa: BLE001 - no selection is fine
            seed = ""
        if seed and "\n" not in seed:
            self._find_var.set(seed)
        self._find_entry.focus_set()
        self._find_entry.selection_range(0, "end")
        self._refresh_find_matches()

    def _find_close(self) -> None:
        """Hide the find bar and remove every highlight tag."""
        try:
            self._output.tag_remove("find-match", "1.0", "end")
            self._output.tag_remove("find-current", "1.0", "end")
        except Exception:  # noqa: BLE001 - widget race during teardown
            pass
        self._find_matches = []
        self._find_cursor = -1
        if getattr(self, "_find_match_var", None) is not None:
            self._find_match_var.set("")
        if self._find_bar.winfo_ismapped():
            self._find_bar.pack_forget()
        # Return focus to the output panel so the user can keep
        # scrolling with the keyboard.
        try:
            self._output.focus_set()
        except Exception:  # noqa: BLE001
            pass

    def _refresh_find_matches(self, *, move: bool = True) -> None:
        """Re-scan the Output buffer for the current query string.

        Called on every keystroke in the find Entry (via a trace), and with
        *move* off when output was added: the view and the match you are at
        then stay.
        """
        query = self._find_var.get()
        current = None
        try:
            if not move:
                current = next(iter(self._output.tag_ranges("find-current")), None)
            self._output.tag_remove("find-match", "1.0", "end")
            self._output.tag_remove("find-current", "1.0", "end")
        except Exception:  # noqa: BLE001
            pass
        if not query:
            self._find_matches = []
            self._find_cursor = -1
            self._find_match_var.set("")
            return

        # Walk the buffer with Text.search(); each match advances `pos`
        # by the match length to avoid infinite loops on overlapping
        # patterns (the Tk text widget allows them, we don't want them).
        matches: list[str] = []
        pos = "1.0"
        count_var = self.tk.IntVar()
        while True:
            try:
                idx = self._output.search(
                    query, pos, stopindex="end",
                    nocase=1, count=count_var,
                )
            except Exception:  # noqa: BLE001
                break
            if not idx:
                break
            length = count_var.get() or len(query)
            end_idx = f"{idx}+{length}c"
            try:
                self._output.tag_add("find-match", idx, end_idx)
            except Exception:  # noqa: BLE001
                break
            matches.append(idx)
            pos = end_idx

        self._find_matches = matches
        if not matches:
            self._find_cursor = -1
            self._find_match_var.set("0 matches")
            return
        if not move:
            self._find_cursor = matches.index(str(current)) if str(current) in matches else -1
            if self._find_cursor < 0:       # the next one is then the first
                self._find_match_var.set(f"{len(matches)} match" + ("" if len(matches) == 1 else "es"))
                return
        # Re-center on first match (or preserve cursor if it's still valid).
        if self._find_cursor < 0 or self._find_cursor >= len(matches):
            self._find_cursor = 0
        self._highlight_current_match(see=move)

    def _highlight_current_match(self, *, see: bool = True) -> None:
        if not self._find_matches:
            return
        try:
            self._output.tag_remove("find-current", "1.0", "end")
        except Exception:  # noqa: BLE001
            return
        idx = self._find_matches[self._find_cursor]
        query = self._find_var.get()
        end_idx = f"{idx}+{len(query)}c"
        try:
            self._output.tag_add("find-current", idx, end_idx)
            if see:
                self._output.see(idx)
        except Exception:  # noqa: BLE001
            pass
        self._find_match_var.set(
            f"{self._find_cursor + 1} of {len(self._find_matches)}"
        )

    def _find_next(self) -> None:
        if not self._find_matches:
            self._refresh_find_matches()
            if not self._find_matches:
                return
        self._find_cursor = (self._find_cursor + 1) % len(self._find_matches)
        self._highlight_current_match()

    def _find_prev(self) -> None:
        if not self._find_matches:
            self._refresh_find_matches()
            if not self._find_matches:
                return
        self._find_cursor = (max(self._find_cursor, 0) - 1) % len(self._find_matches)
        self._highlight_current_match()

    def _persist_meta_pref(self, key: str, value) -> None:
        """Save a non-destructive GUI preference back into config.json.

        Wraps the load → setattr → save sequence with broad error
        suppression: persistence failure must never disrupt the user's
        workflow. Used by tabs that persist UI state (system pickers,
        non-destructive checkboxes).
        """
        try:
            cfg = load_config()
            setattr(cfg, key, value)
            save_config(cfg)
        except Exception:  # noqa: BLE001 — best-effort save
            pass

    def _set_status(self, text: str) -> None:
        """Update the status bar text, hard-truncating if wider than the allocated space.

        Long CLI command strings (e.g. ``Running: spindoctor add-pc-system --system ...``) can
        overflow the status label and hide the right-side checkboxes and buttons.
        We measure the label's current rendered width and binary-search for the
        longest prefix that fits. Falls back to the raw text when the label
        hasn't been mapped yet (early construction calls) or when font metrics
        are unavailable.
        """
        try:
            lbl = self._status_label
            avail_w = lbl.winfo_width()
            # avail_w is 1 (unmapped) or 0 during construction — skip truncation.
            if avail_w > 20 and len(text) > 10:
                try:
                    font = self._named_font(str(lbl.cget("font")) or "TkDefaultFont")
                except Exception:  # noqa: BLE001
                    font = self._named_font("TkDefaultFont")
                if font.measure(text) > avail_w:
                    # Binary search for the longest prefix that fits within avail_w.
                    lo, hi = 0, len(text)
                    while hi - lo > 1:
                        mid = (lo + hi) // 2
                        if font.measure(text[:mid]) <= avail_w:
                            lo = mid
                        else:
                            hi = mid
                    text = text[:lo].rstrip()
        except Exception:  # noqa: BLE001 — widget not ready yet or font query failed
            pass
        # An older flash's "Ready." must not replace this.
        self._flash_token = None
        self._status_var.set(text)

    def _flash_validation(self, text: str) -> None:
        """Status-bar variant of `_flash_status` for "click again with X
        filled in" prompts. Adds an audible bell so the user notices
        the bottom-of-window status update even when they're focused
        on a form widget at the top of the window.
        """
        try:
            self.root.bell()
        except Exception:  # noqa: BLE001 — silent terminals are fine
            pass
        self._flash_status(text)

    def _flash_status(self, text: str, *, revert_after_ms: Optional[int] = 6000) -> None:
        """Show a transient status-bar message that reverts to "Ready." after a few seconds.

        While a command runs it reverts to what is running. With
        ``revert_after_ms=None``, for errors, it stays until the next message.

        Used in place of `messagebox.showinfo` for routine outcomes
        ("Saved", "Removed", "Up to date") so the user isn't forced to
        click through a dialog for normal happy-path work. Reverts to
        the standard "Ready." idle text after `revert_after_ms` so the
        bar doesn't get stuck on the last operation's name.
        """
        self._set_status(text)
        if revert_after_ms is None:
            return
        token = object()
        self._flash_token = token

        def revert():
            # The window may have been destroyed between schedule and
            # fire (cabinet owner closed it inside the 6 s window).
            # `_status_var.set` on a dead StringVar raises TclError;
            # swallow it so the unraisable hook doesn't surface a
            # noise traceback. The `_flash_token` identity check also
            # short-circuits if a newer flash superseded this one.
            if getattr(self, "_flash_token", None) is not token:
                return
            running = getattr(self, "_proc", None) is not None and getattr(self, "_running_status", "")
            try:
                self._set_status(running or "Ready.")
            except Exception:  # noqa: BLE001 — widget gone, nothing to do
                pass

        try:
            self.root.after(revert_after_ms, revert)
        except Exception:  # noqa: BLE001 — Tk teardown or no main loop
            pass

    def _show_unexpected_error(self, exc_type, exc, tb) -> None:
        """Tk's handler for an error in a click or another event.

        Tk only prints it, and the EXE has nowhere to print to, so a button
        that failed looked like one that did nothing.
        """
        import traceback

        details = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
        try:
            print(details, file=sys.stderr)
        except (OSError, ValueError):
            pass
        # An event that keeps firing, such as a resize, would fill the panel.
        last, self._last_unexpected_error = getattr(self, "_last_unexpected_error", None), (details, time.monotonic())
        if last is not None and last[0] == details and time.monotonic() - last[1] < 2:
            return
        try:
            self._report_action_error(
                "unexpected error", "That didn't work: SpinDoctor ran into an error.", details,
            )
        except Exception:  # noqa: BLE001 - the window is closing
            pass

    def _tell(self, text: str) -> None:
        """Show *text* in Output and in the History row of the run it is about:
        the one that is running, or whose done callback this is."""
        self._append_output(text)
        if getattr(self, "_current_run", None) is not None:
            self._add_to_record(self._current_run, text)

    def _record_action(self, name: str, text: str, *, dry_run: Optional[bool] = None,
                       exit_code: int = 0, outcome: str = "", show: bool = True) -> None:
        """Give something the window did itself a row in History, and *show* its text in Output."""
        if show:
            self._append_output(text)
        record = _RunRecord(
            started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), argv_str=name, dry_run=dry_run,
        )
        record.append(text)
        record.exit_code = exit_code
        record.outcome = outcome
        self._run_history.append(record)
        self._refresh_logs_tab()

    def _skip_rest_of_chain(self, rc: int) -> None:
        """End a chain of commands after a step that failed with *rc*, or that the user stopped."""
        self._chain_end()
        self._tell(
            "\nYou stopped this. Any steps left were skipped.\n" if getattr(self, "_in_stopped_callback", False)
            else f"\nThe step above failed (exit code {rc}). Any steps left were skipped.\n"
        )

    def _report_action_error(
        self, argv_str: str, summary: str, detail: str = "",
    ) -> None:
        """Route an action failure to the Output panel + Logs tab instead of a
        modal dialog.

        Used in place of `messagebox.showerror` for operation failures so the
        error stays visible in the Output panel and the History tab (as a
        failed `_RunRecord`, exit code 1) rather than forcing the user to
        dismiss a popup that vanishes the moment they click OK. `summary` is a
        one-line headline; `detail` is the optional longer body (e.g. an
        exception string or raw CLI output).
        """
        body = summary if not detail else f"{summary}\n{detail}"
        self._record_action(argv_str, f"\n[error] {body}\n", exit_code=1)
        try:
            self.root.bell()
        except Exception:  # noqa: BLE001 — silent terminals are fine
            pass
        self._flash_status(summary, revert_after_ms=None)

    def _fit_geometry(self, win, ideal_w: int, ideal_h: int) -> None:
        """Set dialog geometry capped to the current screen size minus margins.

        Hard-coded pixel values (960x600, 1100x650 …) overflow on arcade
        cabinet monitors at 1024×768. This method uses the real screen
        dimensions so dialogs are always fully on-screen and resizable.

        Also wires Escape → destroy so every Toplevel that calls this
        method (which is all of them in this codebase) can be dismissed
        from the keyboard — previously dialogs only closed via the OS
        window-manager close box.
        """
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        # Callers pass 96-DPI sizes; on a scaled display the content
        # inside is scaled (_px, fonts), so the dialog must be too.
        w = min(self._px(ideal_w), sw - self._px(40))
        h = min(self._px(ideal_h), sh - self._px(80))
        win.geometry(f"{w}x{h}")
        try:
            win.bind("<Escape>", lambda _e, _w=win: _w.destroy())
        except Exception:  # noqa: BLE001 - bind() can race during teardown
            pass

    def mainloop(self) -> None:
        self.root.mainloop()


class _RestoreWindow:
    """What is in one backup, what each part would replace, and where it goes.

    It stays open after a preview, so that the same choice can be restored once
    Apply changes is on.
    """

    def __init__(self, app: "_SpinDoctorGUI", entry: dict) -> None:
        self.app, self.entry = app, entry
        self._plans: dict = {}      # what `backup restore --json` said, by the options it was asked with
        self._asking = False
        self._has_settings = "settings" in entry["components"]
        tk, ttk = app.tk, app.ttk
        win = self.win = tk.Toplevel(app.root)
        win.title("Restore a backup")
        win.transient(app.root)
        app._fit_geometry(win, 780, 600)
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)

        # First, so that a small screen cuts off the list and not the buttons.
        row = ttk.Frame(body)
        row.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Button(row, text="Close", command=self.close).pack(side="right")
        self.button = ttk.Button(row, text="Restore", style="Main.TButton", command=self._restore)
        self.button.pack(side="right", padx=6)
        self._apply_label = app._responsive_label(row, text="")
        self._apply_label.configure(style="Dim.TLabel")
        self._apply_label.pack(side="left", fill="x", expand=True)

        note = f": {entry['label']}" if entry["label"] else ""
        ttk.Label(body, text=f"{_when_text(_backup_time(entry))}{note}", font="TkHeadingFont").pack(anchor="w")
        app._responsive_label(body, text=entry["path"]).pack(fill="x", pady=(0, 6))
        for lead, lines in ((entry["status_note"], entry["problems"]), ("Never in it:", entry["left_out"])):
            if lines or lead == entry["status_note"] != "":
                more = [f"and {len(lines) - 3} more. The backup's manifest.json has them all."] * (len(lines) > 3)
                label = app._responsive_label(body, text="\n".join([lead, *lines[:3], *more]).strip())
                label.configure(style="Warn.TLabel")
                label.pack(fill="x", pady=(0, 6))

        self._where = tk.StringVar(master=app.root, value="now")
        if entry["moved"]:
            self._say_what_moved(body)
        self.table = Table(
            app, body, (("part", "Part", 190), ("size", "Size", 75), ("replaces", "Replaces", 190),
                        ("to", "Goes to", 180, True)),
            height=len(_BACKUP_COMPONENTS), checks=True, on_check=self._checked,
        )
        self.table.frame.pack(fill="x")
        self.table.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())
        self.table.fill([(part["component"], self._row(part, None)) for part in entry["parts"]],
                        checked=entry["components"])
        self._detail = app._responsive_label(body, text="")
        self._detail.configure(style="Dim.TLabel")
        self._detail.pack(fill="x", pady=(4, 0))
        self._keep_newer = tk.BooleanVar(master=app.root, value=True)
        self._keep_box = ttk.Checkbutton(
            body, text="Keep SpinDoctor's own files that are newer than the backup's",
            variable=self._keep_newer, command=self._look_up)
        if self._has_settings:
            self._keep_box.pack(anchor="w", pady=(6, 0))
        self._notes = app._responsive_label(body, text="")
        self._notes.pack(fill="x", pady=(6, 0))

        self._apply_trace = app._global_apply_var.trace_add("write", lambda *_a: self._show_apply())
        win.bind("<Destroy>", self._destroyed, add="+")
        self._show_apply()
        self._look_up()
        self.table.tree.focus_set()

    def _say_what_moved(self, body) -> None:
        moved = self.entry["moved"]
        lines = [f"{place['was']} is now {place['now']}" for place in moved[:4]]
        if len(moved) > 4:
            lines.append(f"and {len(moved) - 4} more")
        label = self.app._responsive_label(body, text="Folders moved since this backup:\n" + "\n".join(lines))
        label.configure(style="Warn.TLabel")
        label.pack(fill="x")
        for value, text in (("now", "Restore to the folders SpinDoctor uses now"),
                            ("then", "Restore to the folders the backup was made from")):
            self.app.ttk.Radiobutton(
                body, text=text, variable=self._where, value=value, command=self._look_up,
            ).pack(anchor="w", pady=1)
        self.app.ttk.Frame(body, height=6).pack()

    def _destroyed(self, event) -> None:
        if event.widget is self.win:
            self.app._global_apply_var.trace_remove("write", self._apply_trace)

    def close(self) -> None:
        if self.win.winfo_exists():
            self.win.destroy()

    def _show_apply(self) -> None:
        on = self.app._global_apply_var.get()
        self._apply_label.configure(
            text="" if on else "Apply changes is off, so Restore only shows what would happen.")

    def _options(self) -> "list[str]":
        # Always over what is there: the list says what that replaces.
        options = ["--overwrite"]
        if self._has_settings and self._keep_newer.get():
            options.append("--keep-newer")
        if self.entry["moved"] and self._where.get() == "now":
            options.append("--use-current-paths")
        return options

    def _look_up(self) -> None:
        """Compare the backup with what is there now, for the options as they are."""
        options = tuple(self._options())
        plan = self._plans.get(options)
        self._show(plan)
        if plan is not None or self._asking:
            return      # one at a time: a large library takes minutes
        self._asking = True
        args = ["backup", "restore", "--backup", self.entry["path"], *options, "--json"]

        def answered(found) -> None:
            self._asking = False
            self._plans[options] = found
            if self.win.winfo_exists():
                self._look_up()

        self.app._run_background(
            lambda: self.app._cli_json(args, timeout=None), answered,
            lambda exc: answered({"parts": [], "error": _lookup_error(exc)}))

    @staticmethod
    def _row(part: dict, planned: "Optional[dict]", unknown: str = "counting…") -> tuple:
        name, size = _PART_NAMES.get(part["component"], part["component"]), _format_bytes_util(part["size_bytes"])
        if planned is None:
            return name, size, unknown, ""
        replaces = f"{_files(planned['replaced'])}, {planned['changed']:,} changed" if planned["replaced"] else "nothing"
        return name, size, replaces, planned["to"]

    def _show(self, plan: "Optional[dict]") -> None:
        self._plan = plan
        planned = {part["component"]: part for part in (plan or {"parts": []})["parts"]}
        checked = self.table.checked()
        self.table.fill([(part["component"], self._row(
            part, planned.get(part["component"]), "counting…" if plan is None else "not known"))
            for part in self.entry["parts"]], checked=checked)
        self._show_detail()
        if plan is None:
            self._notes.configure(text="Comparing the backup with what is there now. A large library takes a while.",
                                  style="Dim.TLabel")
            return
        if plan.get("error"):
            self._notes.configure(text=f"What this replaces couldn't be looked up: {plan['error']}",
                                  style="Warn.TLabel")
            return
        newer = plan["newer_settings"]
        if newer:
            some = _listed(newer[:3]) if len(newer) < 4 else ", ".join(newer[:3]) + f", and {len(newer) - 3} more"
            self._keep_box.configure(text=f"Keep SpinDoctor's own files that are newer than the backup's: {some}")
        self._notes.configure(
            text="\n".join(plan["overlaps"] + [plan["shortage"]] * bool(plan["shortage"]) + plan["notes"]),
            style="Warn.TLabel")

    def _show_detail(self) -> None:
        """The whole folders of the selected part, and what stays."""
        picked = self.table.tree.selection()
        planned = next((part for part in (self._plan or {"parts": []})["parts"] if part["component"] in picked), None)
        text = "Select a part to see its folders."
        if planned is not None:
            text = f"From {planned['from']}\nTo {planned['to']}\n"
            stays = [f"{_files(planned['newer'])} newer than the backup's"] if planned["newer"] else []
            stays.append("the rest of that folder" if planned["component"] == "hyperspin-app" else
                         f"{_files(planned['kept'])} the backup doesn't have")
            text += f"Keeps {_listed(stays)}."
        self._detail.configure(text=text)

    def _checked(self) -> None:
        self.button.state(["!disabled" if self.table.checked() else "disabled"])

    def _restore(self) -> None:
        chosen = self.table.checked()
        args = ["backup", "restore", "--backup", self.entry["path"]]
        if len(chosen) < len(self.entry["parts"]):
            args += ["--include", ",".join(chosen)]
        self.app._run_backup_restore(args + self._options(), on_start=self.close)




class _PcStartWindow:
    """The window that changes which program one PC game starts, and how.

    It keeps its own game: picking another one on Games doesn't change what it
    saves. The program goes through ``pc-fix-exe``, the rest through ``pc-set``.
    """

    #: PCLauncher's ways to close a game, in words.
    CLOSE = (
        ("", "Standard: close its first window"),
        ("InGame", "I quit inside the game"),
        ("Process Close Application", "End the program"),
        ("WinClose Application", "Close the window with the title below"),
        ("Process Close AppWaitExe", "End the program it waits for"),
        ("WinClose AppWaitExe", "Close the window of the program it waits for"),
        ("Send Alt+F4", "Press Alt+F4"),
    )
    KEYS = ("Parameters", "ExitMethod", "AppWaitExe", "FadeTitle")

    def __init__(self, app, system: str, game: str) -> None:
        self.app, self.system, self.game = app, system, game
        self.filled: "Optional[dict[str, str]]" = None      # None until the settings are read
        tk, ttk = app.tk, app.ttk
        win = self.win = tk.Toplevel(app.root)
        win.title(f"How {game} starts")
        win.transient(app.root)
        app._fit_geometry(win, 700, 540)
        buttons = ttk.Frame(win, padding=(12, 8))
        buttons.pack(side="bottom", fill="x")
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)

        app._responsive_label(body, text="Programs in its folder, the likeliest first. Pick one, or press Browse.").pack(
            fill="x", pady=(0, 4))
        self.table = Table(app, body, (("program", "Program", 200, True), ("folder", "Folder", 360, True)),
                           height=6, empty="Reading the game's folder…")
        self.table.frame.pack(fill="x", pady=(0, 8))
        self.table.tree.bind("<<TreeviewSelect>>", lambda _e: self._picked(), add="+")

        self.program = tk.StringVar(master=win)
        self.vars = {key: tk.StringVar(master=win) for key in self.KEYS}
        form = ttk.Frame(body)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        browse = ttk.Button(form, text="Browse…", command=self._browse)
        rows = (
            ("Program", self.program, "", browse),
            ("Start with", self.vars["Parameters"], "Options for the program, such as -fullscreen.", None),
            ("Wait for", self.vars["AppWaitExe"], "The real game, when the program only launches it. Such as Game.exe.", None),
            ("To close it", self.vars["ExitMethod"], "", None),
            ("Window title", self.vars["FadeTitle"], "What the game's window says.", None),
        )
        for at, (label, var, hint, extra) in enumerate(rows):
            ttk.Label(form, text=label).grid(row=2 * at, column=0, sticky="w", padx=(0, 8), pady=(4, 0))
            if label == "To close it":
                box = ttk.Combobox(form, textvariable=var, state="readonly", values=[text for _m, text in self.CLOSE])
            else:
                box = ttk.Entry(form, textvariable=var)
                box.bind("<Return>", lambda _e: self.save())
            box.grid(row=2 * at, column=1, sticky="ew", pady=(4, 0), columnspan=1 if extra else 2)
            if extra is not None:
                extra.grid(row=2 * at, column=2, padx=(4, 0), pady=(4, 0))
            if hint:
                note = app._responsive_label(form, text=hint)
                note.configure(style="Dim.TLabel")
                note.grid(row=2 * at + 1, column=1, columnspan=2, sticky="ew")
        self.note = app._responsive_label(body, text="")
        self.note.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Save", style="Main.TButton", command=self.save).pack(side="left")
        ttk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        app._run_background(self._read, self._show, lambda exc: self._show(exc))

    def _read(self) -> "tuple[dict[str, str], list[Path]]":
        setup = PcSetup(self.system, load_config())
        values = {key: setup.setting(self.game, key) for key in ("Application", *self.KEYS)}
        folder = setup.game_folder(self.game)
        return values, list_exe_candidates(folder, self.game) if folder is not None else []

    def _show(self, found) -> None:
        if not self.win.winfo_exists():
            return
        if isinstance(found, Exception):
            self.table.set_empty(f"Can't read the game's settings: {found}")
            return
        values, paths = found
        values["Application"] = values["Application"].strip('"').strip()
        self.paths = [str(path) for path in paths]
        self.table.fill([(str(i), (path.name, str(path.parent))) for i, path in enumerate(paths)])
        self.table.set_empty("No program was found in the game's folder. Press Browse to pick one.")
        typed, self.filled = self._values(), values
        words = dict(self.CLOSE)
        if not self.program.get():      # what was typed or picked while it was read stays
            self.program.set(values["Application"])
        for key, var in self.vars.items():
            if not typed[key]:
                var.set(words.get(values[key], values[key]) if key == "ExitMethod" else values[key])

    def _values(self) -> "dict[str, str]":
        methods = {text: method for method, text in self.CLOSE}
        values = {key: var.get().strip() for key, var in self.vars.items()}
        values["ExitMethod"] = methods.get(values["ExitMethod"], values["ExitMethod"])
        return {"Application": self.program.get().strip().strip('"').strip(), **values}

    def _picked(self) -> None:
        rows = self.table.tree.selection()
        if rows:
            self.program.set(self.paths[int(rows[0])])

    def _browse(self) -> None:
        current = self.program.get().strip()
        folder = Path(current).parent if current and Path(current).parent.is_dir() else (
            Path(self.paths[0]).parent if getattr(self, "paths", None) else Path(load_config().roms_dir or Path.home()))
        path = self.app.filedialog.askopenfilename(
            parent=self.win, title="Pick the program", initialdir=str(folder),
            filetypes=[("Programs and scripts", "*.exe;*.ahk;*.bat"), ("All files", "*.*")],
        )
        if path:
            self.program.set(str(Path(path)))       # Tk returns it with "/" on Windows

    def _say(self, text: str, style: str = "Warn.TLabel") -> None:
        self.note.configure(text=text, style=style)

    def save(self) -> None:
        if self.filled is None:
            self._say("The game's settings are still being read. Try again in a moment.")
            return
        values = self._values()
        changed = {key: value for key, value in values.items() if value != self.filled[key]}
        if not changed and values["Application"]:
            self._say("Nothing to save: nothing was changed.")
            return
        applied = bool(self.app._global_apply_var.get())
        names, apply = [self.system, self.game], ["--apply"] * applied
        steps = []
        if "Application" in changed or not values["Application"]:
            # Without a program it picks the likeliest itself.
            exe = ["--exe", values["Application"]] if values["Application"] else []
            steps.append(("program", _with_names(["pc-fix-exe"], names, apply + exe)))
        keys = [part for key in self.KEYS if key in changed for part in ("--set", f"{key}={values[key]}")]
        if keys:
            steps.append(("settings", _with_names(["pc-set"], names, keys + apply)))

        def done(worked: int) -> None:
            if applied and worked:
                self.app._pc_show_game()
            if not self.win.winfo_exists():
                return
            if worked < len(steps):
                self._say("That didn't work, or not all of it. Output says what went wrong.", "Bad.TLabel")
            elif applied:
                self._say("Saved. Start it on Test games to check it.", "Ok.TLabel")
                self.app._run_background(self._read, self._saved, lambda _exc: None)
            else:
                self._say("This was a preview: nothing was changed. Output shows what would be. To save it, turn on "
                          "Apply changes in the main window, then press Save again.")

        self.app._run_steps(steps, f"{self.game} is done.", after=done)

    def _saved(self, found) -> None:
        """Take over what the files hold after a save."""
        self.filled, _paths = found
        self.filled["Application"] = self.filled["Application"].strip('"').strip()
        if not self.win.winfo_exists():
            return
        if not self.program.get():
            self.program.set(self.filled["Application"])


class _DoneMarker:
    """Sentinel pushed onto the line queue when a subprocess exits."""

    __slots__ = ("rc", "callback", "proc")

    def __init__(
        self,
        rc: int,
        callback: Optional[Callable[[int], None]],
        proc: Optional[object] = None,
    ) -> None:
        self.rc = rc
        self.callback = callback
        # The process this marker finishes. _on_proc_done ignores a marker
        # for any process other than the current one (a stale marker from
        # a run that was already finalized).
        self.proc = proc


# The one set of words for how a run ended, in History and the status bar.
DONE, PREVIEW, FOUND_PROBLEMS, STOPPED, FAILED = "done", "preview", "found problems", "stopped", "failed"


class _RunRecord:
    """One historical command run captured for the Logs tab.

    The Output panel at the bottom of the window shows whichever
    command is *currently* running — useful while watching progress,
    useless for "what did I do an hour ago?". The Logs tab solves
    that by keeping a per-run buffer indexed by start time.

    ``dry_run`` is a three-value flag:
    - ``True``  — dry-run preview (command supports --apply, flag not passed)
    - ``False`` — actual write (--apply was passed)
    - ``None``  — N/A (read-only command; dry-run concept doesn't apply)
    """

    __slots__ = ("started_at", "argv_str", "title", "args", "command_slug", "output", "exit_code", "dry_run",
                 "is_check", "outcome", "_start", "_output_chars", "_truncated", "_whole")

    def __init__(self, started_at: str, argv_str: str, dry_run: Optional[bool]) -> None:
        self.started_at = started_at
        self.argv_str = argv_str
        self.title: str = ""   # what History's list shows instead, without the program's path
        self.args: list[str] = []
        self.command_slug: str = ""
        self.output: Deque[str] = deque()
        self._start = ""       # the first part of a run too long to keep whole
        self._output_chars = 0
        self._truncated = False
        self._whole = None     # a temporary file with all of it, then
        self.exit_code: Optional[int] = None
        self.dry_run = dry_run
        self.is_check = False  # one of _CHECK_COMMANDS
        self.outcome = ""      # STOPPED or FOUND_PROBLEMS, where the exit code alone would mislead

    def finish(self, exit_code: int, *, stopped: bool = False) -> None:
        self.exit_code = exit_code
        if stopped:
            self.outcome = STOPPED
        elif self._mistyped():
            self.dry_run = None     # not a preview: nothing ran
        elif self.is_check and exit_code == 2:
            self.outcome = FOUND_PROBLEMS

    def _mistyped(self) -> bool:
        """Whether click refused the command: that ends with 2, as a check
        that found something does, and prints the usage line."""
        return self.exit_code == 2 and "\nUsage: " in self.joined_output()

    def why_nothing_ran(self) -> str:
        """What to do about a command that was mistyped or wanted an answer, or ""."""
        if self._mistyped():
            return ("Nothing ran: SpinDoctor doesn't know this command the way it is typed. A name with spaces "
                    "needs quotes around it. --help lists the commands, and --help after one shows what it takes.")
        if not self.joined_output().rstrip().endswith(("Aborted!", "Aborted.")):
            return ""
        instead = _instead_of_answering(self.args, self.title)
        return f"This command asks a question, which can't be answered here. {instead}"

    def append(self, text: str) -> None:
        if not text:
            return
        if self._truncated:
            self._keep_whole(text)
        self.output.append(text)
        self._output_chars += len(text)
        if self._output_chars <= _RUN_OUTPUT_CHARS and len(self.output) <= _RUN_OUTPUT_FRAGMENTS:
            return
        kept = "".join(self.output)
        self.output.clear()
        if not self._truncated and len(kept) > _RUN_OUTPUT_CHARS:
            # What a run began with (its plan, its options) matters as much as how it ended.
            self._truncated = True
            self._keep_whole(kept)
            self._start = kept[:_RUN_OUTPUT_CHARS // 4]
            kept = kept[len(self._start):]
        if self._truncated:
            # Half, so that this isn't done again for every line that follows.
            kept = kept[-(_RUN_OUTPUT_CHARS // 2):]
        self.output.append(kept)
        self._output_chars = len(self._start) + len(kept)

    def _keep_whole(self, text: str) -> None:
        """Write *text* to the file with the whole output, for a saved log."""
        try:
            if self._whole is None:
                if self._start:
                    return      # it failed before, so the file would have a gap
                self._whole = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace", newline="")
            self._whole.write(text)
        except OSError:         # a full disk: the log then has the start and the end
            self.close()

    def close(self) -> None:
        if self._whole is not None:
            try:
                self._whole.close()
            except OSError:
                pass
            self._whole = None

    def __del__(self) -> None:
        self.close()

    def joined_output(self) -> str:
        """The output, without the middle of a very long one."""
        return self._start + (_MIDDLE_LEFT_OUT if self._truncated else "") + "".join(self.output)

    def whole_output(self) -> "Iterable[str]":
        """All of the output, in parts."""
        if self._whole is None:
            yield self.joined_output()
            return
        self._whole.seek(0)
        try:
            yield from iter(lambda: self._whole.read(1024 * 1024), "")
        finally:
            self._whole.seek(0, os.SEEK_END)

    def tag(self) -> str:
        """Short label for the Logs tree's leftmost column."""
        if self.exit_code is None:
            return "running"
        if self.outcome:
            return self.outcome
        if self.exit_code == 0:
            return PREVIEW if self.dry_run is True else DONE
        return FAILED


def _run_log_header(record: "_RunRecord") -> str:
    """The lines above a run's output, in History and in a saved log."""
    _dr = ("N/A" if record.dry_run is None
           else ("Yes" if record.dry_run else "No"))
    return (
        f"# Started: {record.started_at}\n"
        f"# Status:  {record.tag()}\n"
        f"# Dry-run: {_dr}\n"
        f"# Command: {record.argv_str}\n\n"
    )


def _write_run_log(record: "_RunRecord", path: Path) -> None:
    """Save all of a run's output, with its header, at *path*."""
    with open(path, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(_run_log_header(record))
        fh.writelines(record.whole_output())


def _fold_long_lines(text: str, column: int = 0) -> str:
    """*text* with its very long lines broken, for a Text widget whose last
    line is *column* characters long so far."""
    if column + len(text) <= _WIDGET_LINE_CHARS:
        return text
    lines = text.split("\n")
    for i, line in enumerate(lines):
        room = max(0, _WIDGET_LINE_CHARS - (0 if i else column))
        if len(line) > room:
            lines[i] = "\n".join([line[:room]] + [
                line[at:at + _WIDGET_LINE_CHARS] for at in range(room, len(line), _WIDGET_LINE_CHARS)])
    return "\n".join(lines)


def _default_run_log_filename(record: "_RunRecord") -> str:
    """Filesystem-safe default filename for a run record's log file."""
    action = getattr(record, "command_slug", "") or "run"
    safe_action = re.sub(r'[\\/:*?"<>|]', "_", action)[:80]
    return (
        record.started_at.replace(":", "-").replace(" ", "_")
        + "_" + safe_action
        + ".txt"
    )


# The passwords and keys `config set` takes, and the options of
# `config verify-credentials` for them.
_SECRET_NAMES = tuple(key for key, _label, is_password in _CRED_FIELDS if is_password) + (
    "ss_pass", "ss_devpassword", "tgdb_key")
# The names a mistyped one may be instead. What follows these can be shown.
_SHOWN_NAMES = tuple(key for key, _label, is_password in _CRED_FIELDS if not is_password) + (
    "ss_user", "ss_devid", "ss_lwa", "screen", "thegamesdb_id")


def _names_a_secret(name: str, exact: bool = False) -> bool:
    """Whether *name* is the option or setting of a password or key. Unless
    *exact*, one that is mistyped or cut short counts too."""
    name = name.lstrip("-").lower().replace("-", "_")
    if exact or name in _SECRET_NAMES + _SHOWN_NAMES:
        return name in _SECRET_NAMES
    if len(name) > 2 and any(secret.startswith(name) for secret in _SECRET_NAMES):
        return True
    nearest = difflib.get_close_matches(name, _SECRET_NAMES + _SHOWN_NAMES, n=1)
    return bool(nearest) and nearest[0] in _SECRET_NAMES


def _hide_secrets(args: Sequence[str]) -> tuple[list[str], list[str]]:
    """*args* as they may be shown and logged, with passwords and keys as
    ``***``, and the texts that this hid."""
    shown: list[str] = []
    hidden: list[str] = []
    words: list[str] = []
    # "one": the next argument is the value, whatever it looks like. "more":
    # so are the ones up to the next option (a value with spaces and no
    # quotes). "rest": so are all the others.
    hiding = ""
    for arg in args:
        if hiding in ("one", "rest") or (hiding == "more" and not re.match("--[A-Za-z]", arg)):
            shown.append("***")
            hidden.append(arg)
            hiding = "more" if hiding == "one" else hiding
            continue
        hiding = ""
        name, mark, value = re.match(r"([^=:\s]*)([=:\s]*)(.*)", arg, re.DOTALL).groups()
        if arg.startswith("-"):
            if _names_a_secret(name):
                hiding = "more" if value else "one"
        else:
            in_config_set = words[-1:] == ["config"] or words[-2:] == ["config", "set"]
            if _names_a_secret(name, exact=not in_config_set):
                hiding = "rest"
            words.append(arg.lower())
        if hiding and value:
            hidden.append(value)
            arg = f"{name}{mark}***"
        shown.append(arg)
    return shown, [text for text in hidden if text.strip("-")]


def _without(hidden: Sequence[str], text: str) -> str:
    """*text* with each of *hidden* as ``***``: a command's error can repeat
    the arguments it got."""
    for secret in sorted(hidden, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", "***", text)
    return text


def _format_argv(argv: Sequence[str]) -> str:
    """Render argv for display in the output panel — quotes spaces, nothing more."""
    parts = []
    for a in argv:
        if any(c.isspace() for c in a):
            parts.append(f'"{a}"')
        else:
            parts.append(a)
    return " ".join(parts)


if __name__ == "__main__":
    sys.exit(main())
