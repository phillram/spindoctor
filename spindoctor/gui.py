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
from .pc_setup import PcSetup
from .rocketlauncher import list_exe_candidates
from ._findings import read_back
from ._utils import format_bytes as _format_bytes_util, numbered_path_key, unique_path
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

# Sentinel shown in the LedBlinky FE/screen-saver animation comboboxes to mean
# "don't touch this Settings.ini key at all" (patch_ledblinky_settings's
# fe_lwa_file/ss_lwa_file=None). Deliberately distinct from the literal string
# "<Random>", which LedBlinky itself treats as a real value meaning "pick a
# random animation" — conflating the two used to make "<Random>" unselectable
# as an actual choice.
_LWA_LEAVE_UNCHANGED = "(leave unchanged)"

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
    ("_match_system_var", ""),
    ("_games_system_var", "_on_games_system_change"),
    ("_organize_system_var", ""),
    ("_madd_system_var", "_refresh_madd_games"),
    ("_ovr_system_var", ""),
    ("_curate_system_var", ""),
    ("_ignore_system_var", "_refresh_ignore_games"),
    ("_repath_system_var", ""),
    ("_lg_system_var", ""),
    ("_test_system_var", "_refresh_test_genres"),
    ("_gm_system_var", "_gm_preview_soon"),
    ("_custom_system_var", "_custom_system_changed"),
)
# Each game dropdown with its system: (system var, dropdown, game var, whether
# an empty box is safe, fields typed for that game). Where an empty box isn't
# safe, no game means every game.
_GAME_PICKERS: tuple[tuple[str, str, str, bool, tuple[str, ...]], ...] = (
    ("_rename_system_var", "_rename_game_combo", "_rename_game_var", True, ("_rename_to_var",)),
    ("_fav_system_var", "_fav_rom_combo", "_fav_rom_var", True, ()),
    ("_inspect_system_var", "_inspect_rom_combo", "_inspect_rom_var", True, ()),
    ("_madd_system_var", "_madd_game_combo", "_madd_game_var", True, ("_madd_file_var",)),
    ("_ignore_system_var", "_ignore_game_combo", "_ignore_game_var", True, ()),
    ("_meta_system_var", "_meta_game_combo", "_meta_game_var", False, ()),
    ("_uc_system_var", "_uc_game_combo", "_uc_game_var", False, ()),
)
# Pages that do nothing with the system picked in the sidebar.
_PAGES_WITHOUT_SYSTEM = frozenset({
    "Setup", "Intro Video", "LEDBlinky", "Backup & Restore", "History",
})
# One-line description shown under each page's title.
_PAGE_SUMMARIES = {
    "Setup": "Tell SpinDoctor where your HyperSpin, ROM and emulator folders are.",
    "Diagnostics": "Check for problems without changing your library. Reports and caches may be saved.",
    "Systems": "Add, sort and organize the systems on the HyperSpin main menu.",
    "Games": "Reorder, rename, clone and fix the games in one system.",
    "Metadata & Media": "Download game info and artwork, import local media, and keep databases in sync with your ROMs.",
    "Maintenance": "Remove duplicate games, clear caches and manage the ignore list.",
    "Custom Wheels": "Build and refresh the Favorites, Recently Played and Most Played wheels.",
    "Intro Video": "Choose which intro videos HyperSpin plays at startup, and whether consoles show their own start-up logos.",
    "LEDBlinky": "Set up LEDBlinky and manage button colors, brightness and animations.",
    "Lightgun": "Find your light gun software, and set up systems to start DemulShooter.",
    "Test games": "Launch games through RocketLauncher, one after another, and see which ones break.",
    "Generate Media": "Make the wheel pictures, videos and screenshots a wheel is missing. Works without internet.",
    "Backup & Restore": "Back up your setup, or restore it from an earlier backup.",
    "Migration": "Move your library to a new drive. Work through the steps in order.",
    "Console": "Do anything SpinDoctor can do, including what has no button.",
    "History": "Every command run this session, with its full output.",
}

# Sidebar pages follow notebook order, so Ctrl+1..9 keep pointing at the
# same pages.  The last page is saved by name (gui_last_active_page).
_SIDEBAR_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Get started", ("Setup", "Diagnostics")),
    ("Library", ("Systems", "Games", "Metadata & Media", "Maintenance")),
    ("Wheels & cabinet", ("Custom Wheels", "Intro Video", "LEDBlinky", "Lightgun", "Test games",
                          "Generate Media")),
    ("Backup & move", ("Backup & Restore", "Migration")),
    ("Advanced", ("History", "Console")),
)

# Suffix appended to system names in all dropdowns when the system exists on
# disk (roms_dir / databases_dir) but is absent from Main Menu.xml.  The GUI
# strips this suffix before passing the name to any CLI command so it never
# appears in file paths or output.
_NOT_IN_WHEEL_SUFFIX = " (Not in wheel)"
#: The row that says why the LEDBlinky color list is empty. No color has a "=".
_NO_COLORS_ROW = "="

# "Whole scope" entries in the LEDBlinky page's one-color Wheel / Game pickers.
_UC_EVERY_WHEEL = "(every wheel)"
_UC_EVERY_GAME = "(every game)"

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
        # eyeball toggle's `entry.config(show="")` immediately enables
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

# Path fields on the Setup tab and in the first-run wizard. Mirrors
# `_INIT_FIELDS` in cli.py so the windowed setup matches what
# `spindoctor config init` asks for. No field has a default path: an unset
# field stays blank and shows its hint instead, so nothing is saved that
# the user didn't choose.
# (key, label, hint shown while blank, allow_blank)
_SETUP_FIELDS: tuple[tuple[str, str, str, bool], ...] = (
    ("roms_dir",              "ROMs directory",              "The folder with one sub-folder of ROMs per system.", False),
    ("hyperspin_dir",         "HyperSpin directory",         "Your HyperSpin folder, the one holding Databases and Media.", False),
    ("emulators_dir",         "Emulators directory",         "The folder your emulators are installed in.", False),
    ("rocketlauncher_dir",    "RocketLauncher directory",    "Your RocketLauncher folder.", False),
    ("ledblinky_dir",         "LEDBlinky install directory", "Your LEDBlinky folder. Needed for the LEDBlinky page.", True),
    ("mame_executable",       "MAME executable",             "Your mame.exe. Needed for the LEDBlinky page's MAME setup.", True),
    ("output_dir",            "Default output directory",    "Where saved logs and generated files go.", True),
    ("auto_audit_export_dir", "Auto-audit export directory", "Where automatic audit reports are saved.", True),
    ("backup_dir",            "Backup root directory",       "Where backups go. Blank keeps each backup next to the file it backs up.", True),
    ("atomic_tmp_dir",        "Atomic write temp directory", "Blank writes temporary files next to the file being saved.", True),
    ("intro_randomizer_dir",  "Intro video pool directory",  "The folder of intro videos to pick from. Needed for the Intro Video page.", True),
    ("intro_video_target",    "Intro video target file",     "The intro video HyperSpin plays at startup. Needed for the Intro Video page.", True),
)


def _setup_hint_text(hint: str, allow_blank: bool) -> str:
    """Helper text shown under an empty Setup path field."""
    return ("Not set. " if allow_blank else "Required, not set yet. ") + hint

# Scraper credential fields shown below the path fields in the Setup tab.
# Tuples: (config_key, label, is_password)
_CRED_FIELDS: tuple[tuple[str, str, bool], ...] = (
    ("screenscraper_user",        "ScreenScraper username",     False),
    ("screenscraper_pass",        "ScreenScraper password",     True),
    ("screenscraper_devid",       "ScreenScraper devid",        False),
    ("screenscraper_devpassword", "ScreenScraper devpassword",  True),
    ("thegamesdb_key",            "TheGamesDB API key",         True),
)

# Values that should display as "not set" even though they're technically
# stored. ``SpinDoctor`` is the historical placeholder for the dev
# credentials — it never authenticated against the live API, so showing
# it as "saved" misleads the user into thinking everything is wired up.
_CRED_PLACEHOLDER_VALUES: frozenset = frozenset({"SpinDoctor"})

# Metadata / media "Source" choices; the first word is passed as --source.
_SOURCE_CHOICES: tuple[str, ...] = (
    "both (SS primary)", "screenscraper", "thegamesdb", "launchbox", "libretro",
    "arcadedb", "launchbox,thegamesdb (LaunchBox first)",
    "launchbox,libretro,thegamesdb (free sources first)",
    "arcadedb,launchbox (arcade wheels)",
)


def _source_choice(configured: str) -> str:
    """What a Source box shows for Setup's default_metadata_source. A list that
    isn't among the choices shows as it is, and runs the same."""
    wanted = ",".join(part.strip() for part in (configured or "").lower().split(","))
    if wanted in ("", "auto", "combined"):
        return _SOURCE_CHOICES[0]
    return next((choice for choice in _SOURCE_CHOICES if choice.split()[0] == wanted), wanted)


# Custom Wheels → Manage favorites "Add to" choices → `fav add --wheel`.
_FAV_WHEEL_LABELS: tuple[tuple[str, str], ...] = (
    ("Game's own wheel", "own"),
    ("Favorites wheel", "favorites"),
    ("Both", "both"),
)


def _format_secret_hint(value: str, key: str = "") -> str:
    """Render a status hint next to a saved credential field.

    The previous design showed ``"…abcd"`` — the last 4 characters of
    the stored secret — to help users tell a populated field from an
    empty one. That reads as cryptic random text on reopen ("what does
    `…WBfo` mean?"), so we now surface a plain-language status:
    ``"(saved)"`` when populated, ``"(not set)"`` when blank. The
    follow-up labels ``"(edited — not yet saved)"`` and
    ``"(cleared — not saved)"`` come from the live-edit trace.

    ``key`` is consulted only to treat the bundled developer-credential
    placeholder ``"SpinDoctor"`` as "not set" for the dev fields, since
    that literal value never authenticates upstream.
    """
    if not value:
        return "(not set)"
    if key.startswith("screenscraper_dev") and value in _CRED_PLACEHOLDER_VALUES:
        return "(not set — bundled placeholder)"
    return "(saved)"


# Components offered as checkboxes on the Backup tab. Mirrors
# `backup.ALL_COMPONENTS` and the `--include` choices in
# `spindoctor backup create`. Kept here as a static tuple so the GUI
# module stays import-light (it doesn't pull `spindoctor.backup` until
# the user actually runs a command). HyperSpin itself (`hyperspin-app`) has no
# checkbox: it goes with all of them.
_BACKUP_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("roms",            "ROM / game files"),
    ("databases",       "HyperSpin database XMLs"),
    ("media",           "HyperSpin media (wheels, snaps, video, themes)"),
    ("emulators",       "Emulator binaries"),
    ("rocketlauncher",  "RocketLauncher install"),
    ("ledblinky",       "LEDBlinky install"),
    ("settings",        "SpinDoctor config & state (~/.spindoctor/)"),
)


# Components offered as checkboxes on the Migration tab. Mirrors
# `migrate.ALL_COMPONENTS` (only 5 entries — `databases`/`media`
# collapse into `hyperspin` here, unlike the Backup tab which lists
# them separately).
_MIGRATE_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("roms",            "ROM / game files"),
    ("hyperspin",       "HyperSpin install (Databases + Media + bin)"),
    ("emulators",       "Emulator binaries"),
    ("rocketlauncher",  "RocketLauncher install"),
    ("ledblinky",       "LEDBlinky install"),
)

# Reset wheel data: which play statistics the Games field picks
# (every game, `scrub --game`, `scrub --keep-game`).
_SCRUB_STATS_MODES: tuple[str, ...] = (
    "Every game",
    "Only these games",
    "Every game except these",
)

# Cleanup categories exposed as checkboxes on the Curate tab.
# Each entry: (cli-key, friendly-label, safe-by-default).
# Safe categories are pre-checked; unsafe ones start unchecked with a
# warning that they remove undo/recovery options.
_CLEANUP_CATEGORIES: tuple[tuple[str, str, bool], ...] = (
    ("metadata-cache",        "Scraper API responses",          True),
    ("match-cache",           "Match decisions",                True),
    ("media-pick-cache",      "Media picker decisions",         True),
    ("pc-titles-cache",       "PC/Steam title confirmations",   True),
    ("listxml-cache",         "MAME -listxml cache",            True),
    ("preview-temp",          "Preview thumbnails",             True),
    ("partial-downloads",     "Interrupted downloads",          True),
    ("misplaced-manifests",   "Misplaced-ROM undo manifests",   False),
    ("audit-exports",         "Audit CSV exports",              True),
    ("migration-manifests",   "Migration undo manifests",       False),
    ("restructure-manifests", "Restructure undo manifests",     False),
    ("db-backups",            "HyperSpin DB backups",           False),
    ("ledblinky-backups",     "LEDBlinky file backups",         False),
)
# In the first group, but not ticked: a choice made by hand is asked again.
_HAND_MADE_CATEGORIES = ("match-cache", "media-pick-cache", "pc-titles-cache")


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
    "ignore list", "match list",
    "fav list", "recent list", "boot-intros list",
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
    "match clear",
    "emulator-title set", "emulator-title remove",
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
        "Nothing was deleted: the Diagnostics page only reports, also with Apply changes on. Deleting "
        "can't be undone and asks first, so it needs a terminal: "
        "spindoctor find-orphan-media --all --apply\n"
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
    "curate", "ignore clear", "cleanup run", "match clear", "generate-media record"})


# Two-token subcommand pairs that ARE dry-run-capable (they support --apply)
# even though their parent verb is in _READ_ONLY_COMMANDS.  Checked before
# the single-token lookup so the more-specific rule wins.
_WRITE_SUBCOMMAND_PAIRS: frozenset[str] = frozenset({
    "stats-report build-wheel",
    "stats-report clear-wheel",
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
    return line.name in _ASKS_WITHOUT_YES or line.name == "find-orphan-media"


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

        self._ttk_style.configure("Unsafe.TCheckbutton", foreground=_FG_DIMMER)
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
        # The backup the LEDBlinky page's restore box was last given; None once
        # it isn't to follow the newest one.
        self._led_restore_given: Optional[str] = None
        # ((folder, its date), the newest backup in it with LEDBlinky's files)
        self._led_newest_backup: tuple = (None, "")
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
        # First-run wizard is opt-in via the Setup-tab button and the
        # Help menu — no longer auto-fires at launch. Cabinet owners who
        # already approved the upgrade by launching the binary don't
        # need a modal in their face on first paint; `_startup_health_
        # checks` already surfaces missing-config problems in the
        # status bar, and the Setup tab is the natural starting point.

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

    def _initial_scan(self, when_fine: str = "") -> None:
        """Deferred startup work: populate system pickers, run health
        checks. Runs from ``after_idle`` so the first frame paints
        immediately, and reads the disk off the Tk thread: a slow
        NAS-mounted library must not freeze the window. The wizard runs it
        again; *when_fine* is its message for when nothing is wrong.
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
            if when_fine and not problems[0]:
                self._set_status(when_fine)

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
                "and saves nothing. Setup has a button that opens the file.",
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
        # the new user lands on the form that needs filling in. (Only
        # on a true fresh install: once any config has been saved we
        # keep whatever tab was last active per `gui_last_active_page`.)
        # Closing the window saves its size, so the file alone doesn't tell.
        try:
            if unreadable or not CONFIG_FILE.exists() or not self._any_folder_set():
                setup_idx = self._tab_base_names.index("Setup")
                self._select_tab(setup_idx)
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
                problems.append(
                    f"Setup incomplete — {len(bad)} path(s) need "
                    "attention. Check the Setup tab."
                )
        except Exception as exc:  # noqa: BLE001 — surface in UI
            problems.append(f"Could not read config: {exc}")

        try:
            resolve_cli_command("spindoctor")
        except CliNotFoundError as exc:
            problems.append(f"spindoctor CLI not found — {exc}")
        return problems, unreadable

    # ── First-run wizard ──────────────────────────────────────────────────────

    def _show_first_run_wizard(self) -> None:
        """Three-step modal: welcome → pick paths → run doctor."""
        try:
            cfg = load_config()
            problem = cfg.load_error
        except Exception as exc:  # noqa: BLE001
            problem = self._settings_error(exc)
        if problem:
            # With blank boxes instead, a save would put the blanks over the good folders.
            self.messagebox.showerror("Settings couldn't be read", problem)
            return

        win = self.tk.Toplevel(self.root)
        win.title(f"Welcome to {__app_name__}")
        win.transient(self.root)
        self._fit_geometry(win, 640, 480)
        try:
            win.grab_set()
        except Exception:  # noqa: BLE001 - WM that can't grab is fine
            pass

        # Stepped container — only one ttk.Frame is packed at a time;
        # navigation buttons swap which one is visible.
        step_holder = self.ttk.Frame(win, padding=18)
        step_holder.pack(fill="both", expand=True)

        nav = self.ttk.Frame(win, padding=(18, 8))
        nav.pack(fill="x")

        state: dict = {
            "step": 0,
            "frames": [],
            "path_vars": {},
            "saved": {},        # each path as config.json has it
            "doctor_run": None,     # the newest health check; an older one is ignored
        }

        def show_step(idx: int) -> None:
            for f in state["frames"]:
                f.pack_forget()
            state["frames"][idx].pack(fill="both", expand=True)
            state["step"] = idx
            for child in nav.winfo_children():
                child.destroy()
            _nav_buttons(idx)

        # ── step 0: welcome ──────────────────────────────────────────────────
        welcome = self.ttk.Frame(step_holder)
        state["frames"].append(welcome)
        self.ttk.Label(
            welcome, text=f"Welcome to {__app_name__}!",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        self.ttk.Label(
            welcome,
            text=(
                "Looks like this is your first run. Let's set up the "
                "paths SpinDoctor needs, then run a quick health check. "
                "Takes about 90 seconds.\n\n"
                "You can change everything later from the Setup tab, "
                "and re-open this wizard from Help → First-run setup"
            ),
            wraplength=self._px(560), justify="left",
        ).pack(anchor="w", pady=(0, 8))

        # ── step 1: pick the two main folders ────────────────────────────────
        paths = self.ttk.Frame(step_holder)
        state["frames"].append(paths)
        self.ttk.Label(
            paths, text="Step 1 / 2 — Pick your cabinet folders",
            font=("TkDefaultFont", 12, "bold"),
        ).pack(anchor="w", pady=(0, 6))
        self.ttk.Label(
            paths,
            text=("Start with these two. SpinDoctor also needs your "
                  "Emulators and RocketLauncher folders: fill those in "
                  "on the Setup page afterwards. The rest is optional."),
            wraplength=self._px(560), justify="left", foreground=_FG_DIM,
        ).pack(anchor="w", pady=(0, 8))

        for key, label, hint, _allow_blank in _SETUP_FIELDS:
            if key not in ("roms_dir", "hyperspin_dir"):
                continue
            initial = getattr(cfg, key, "") or ""
            var = self.tk.StringVar(value=initial)
            state["path_vars"][key] = var
            state["saved"][key] = initial
            row = self.ttk.Frame(paths)
            row.pack(fill="x", pady=(4, 0))
            self.ttk.Label(row, text=label, width=18).pack(side="left")
            # Before the box, which takes what is left: with large text it
            # would push the button out of the window.
            self.ttk.Button(
                row, text="Browse",
                command=lambda v=var, k=key: self._browse_dir(v, k),
            ).pack(side="right")
            self.ttk.Entry(row, textvariable=var, width=40).pack(
                side="left", padx=6, fill="x", expand=True,
            )
            self.ttk.Label(
                paths, text=hint, foreground=_FG_DIM,
            ).pack(anchor="w", padx=(self._px(150), 0), pady=(0, 4))

        # ── step 2: doctor output ────────────────────────────────────────────
        doctor = self.ttk.Frame(step_holder)
        state["frames"].append(doctor)
        self.ttk.Label(
            doctor, text="Step 2 / 2 — Health check",
            font=("TkDefaultFont", 12, "bold"),
        ).pack(anchor="w", pady=(0, 6))
        self.ttk.Label(
            doctor,
            text=("Running spindoctor doctor — checks every dependency "
                  "and reports anything missing. Read the results below; "
                  "you can re-run this any time from the Diagnostics tab."),
            wraplength=self._px(560), justify="left", foreground=_FG_DIM,
        ).pack(anchor="w", pady=(0, 6))
        doctor_txt = self._make_scrolled_text(
            doctor, height=14, wrap="word", font="TkFixedFont",
        )
        doctor_txt.pack(fill="both", expand=True, pady=(0, 4))
        doctor_txt.configure(state="disabled")

        # ── nav-button factory (rebuilt on each step transition) ─────────────
        def _save_paths() -> bool:
            changed = self._save_wizard_paths(
                state["saved"], {k: v.get() for k, v in state["path_vars"].items()},
            )
            if changed is None:
                return False
            state["saved"].update(changed)
            for key, value in changed.items():
                state["path_vars"][key].set(value)
            return True

        def _leave() -> None:
            typed = {k: v.get().strip() for k, v in state["path_vars"].items()}
            if typed == state["saved"] or self.messagebox.askyesno(
                "Leave without saving?", "The folders you typed are not saved. Leave anyway?",
                parent=win, default="no",
            ):
                _close(saved=False)

        def _save_and_close() -> None:
            if _save_paths():
                _close(saved=True)

        def _close(saved: bool) -> None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass
            # Refresh tabs that depend on config (system pickers, etc.)
            self._initial_scan("Setup saved. Try Diagnostics → Run health check next." if saved else "")
            self._reload_changed_views()

        def _run_doctor_async(run: object) -> None:
            from . import health
            try:
                cfg2 = load_config()
                report = health.run_health_checks(
                    cfg2, fix=False,
                    on_slow=lambda name: self._call_on_tk(_doctor_slow, run, name),
                )
            except Exception as exc:  # noqa: BLE001
                self._call_on_tk(_doctor_done, run, f"Could not run doctor: {exc}\n")
                return
            # Render a tiny summary the user can act on.
            lines: list[str] = []
            symbol = {
                health.Status.OK: "✓",
                health.Status.WARN: "⚠",
                health.Status.FAIL: "✗",
                health.Status.INFO: "·",
            }
            for c in report.checks:
                lines.append(
                    f"{symbol.get(c.status, '·')} {c.name}: {c.detail}"
                )
                for child in c.children:
                    lines.append(
                        f"    {symbol.get(child.status, '·')} "
                        f"{child.name}: {child.detail}"
                    )
            text = "\n".join(lines) + "\n"
            self._call_on_tk(_doctor_done, run, text)

        def _doctor_slow(run: object, name: str) -> None:
            if state["doctor_run"] is not run:
                return
            try:
                doctor_txt.configure(state="normal")
                doctor_txt.insert("end", f"  still checking: {name}\n")
                doctor_txt.see("end")
                doctor_txt.configure(state="disabled")
            except Exception:  # noqa: BLE001 — the wizard was closed meanwhile
                pass

        def _doctor_done(run: object, text: str) -> None:
            # The wizard may have been closed while the check ran, or gone
            # back and started another one.
            try:
                if state["doctor_run"] is not run or not doctor_txt.winfo_exists():
                    return
            except Exception:  # noqa: BLE001
                return
            doctor_txt.configure(state="normal")
            doctor_txt.delete("1.0", "end")
            doctor_txt.insert("end", text)
            doctor_txt.configure(state="disabled")

        def _nav_buttons(idx: int) -> None:
            if idx == 0:
                self.ttk.Button(
                    nav, text="Skip", command=_leave,
                ).pack(side="left")
                self.ttk.Button(
                    nav, text="Next →", command=lambda: show_step(1),
                ).pack(side="right")
            elif idx == 1:
                self.ttk.Button(
                    nav, text="← Back", command=lambda: show_step(0),
                ).pack(side="left")
                self.ttk.Button(
                    nav, text="Skip", command=_leave,
                ).pack(side="left", padx=8)
                self.ttk.Button(
                    nav, text="Save and continue →",
                    command=lambda: (
                        _save_paths_and_advance()
                    ),
                ).pack(side="right")
            elif idx == 2:
                self.ttk.Button(
                    nav, text="← Back", command=lambda: show_step(1),
                ).pack(side="left")
                self.ttk.Button(
                    nav, text="Finish", command=_save_and_close,
                ).pack(side="right")

        def _save_paths_and_advance() -> None:
            # Persist the two paths immediately so the doctor run sees
            # them — without this, doctor would re-read the OLD config
            # from disk and complain about missing roms_dir/hyperspin_dir.
            if not _save_paths():
                return
            show_step(2)
            state["doctor_run"] = run = object()
            doctor_txt.configure(state="normal")
            doctor_txt.delete("1.0", "end")
            doctor_txt.insert("end", "Checking. A large library can take several minutes.\n")
            doctor_txt.configure(state="disabled")
            threading.Thread(target=_run_doctor_async, args=(run,), daemon=True).start()

        show_step(0)
        win.bind("<Escape>", lambda _e: _leave())
        win.protocol("WM_DELETE_WINDOW", _leave)

    @staticmethod
    def _settings_error(exc: Exception) -> str:
        from ._errors import humanize_oserror

        # An error that save_config explained already has no number.
        return humanize_oserror(exc, action="open config.json") if getattr(exc, "errno", None) else str(exc)

    def _save_wizard_paths(self, saved: "dict[str, str]", typed: "dict[str, str]") -> "Optional[dict[str, str]]":
        """Save the folders in *typed* that differ from *saved*, and return
        them; None when they weren't, which a message says."""
        labels = {field[0]: field[1] for field in _SETUP_FIELDS}
        changed = {}
        try:
            cfg = load_config()
            for key, text in typed.items():
                if text.strip() == saved[key]:
                    continue
                try:
                    changed[key] = cfg.clean_folder(key, text)
                except ValueError as exc:
                    self.messagebox.showerror(
                        "Could not save config",
                        f"{labels[key]}: {exc}\n\nPick the folder with Browse, or click Skip to leave "
                        "your settings as they are.",
                    )
                    return None
                setattr(cfg, key, changed[key])
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001
            self.messagebox.showerror("Could not save config", self._settings_error(exc))
            return None
        self._sync_setup_form(changed)
        return changed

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

    def _reorder_toolbar(self, row, move_up, move_down, move_to, *, save):
        """Fill *row* with the shared reorder controls of a table.

        Left: ``Move up | Move down | Move to # [ ] Go``. Right: ``Save
        order``, so the commit button is in the same place on every
        reorderable table. Callers pack their row actions after this.
        Returns the position entry's StringVar.
        """
        self.ttk.Button(row, text="Save order", command=save).pack(side="right")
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

    def _sidebar_system_row(self, parent, var, *, all_var=None):
        """``System: MAME  (change it in the sidebar)`` for a section that follows the sidebar.

        *var* is the section's follower var from ``_SYSTEM_FOLLOWERS``.
        With *all_var* (an "All systems" checkbox), the label reads
        "All systems" while it's checked, since the system is then ignored.
        """
        row = self.ttk.Frame(parent)
        self.ttk.Label(row, text="System:").pack(side="left")
        shown = var
        if all_var is not None:
            shown = self.tk.StringVar(master=self.root)

            def _sync(*_a):
                shown.set("All systems" if all_var.get() else var.get())

            var.trace_add("write", _sync)
            all_var.trace_add("write", _sync)
            _sync()
        self.ttk.Label(row, textvariable=shown, font="TkHeadingFont").pack(
            side="left", padx=(6, 0),
        )
        self.ttk.Label(
            row, text="(change it in the sidebar)", foreground=_FG_DIM,
        ).pack(side="left", padx=(8, 0))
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
        # wheels (Custom Wheels), then peripheral hardware (LEDBlinky /
        # Lightgun), then infrastructure (Backup → Migration), and finally
        # the session log (History), checked after every run, then the
        # power-user escape hatch (Console) at the very end.
        self._add_scrollable_tab(nb, self._build_setup_tab,        "Setup")
        self._add_scrollable_tab(nb, self._build_diagnostics_tab,  "Diagnostics")
        self._add_scrollable_tab(nb, self._build_systems_tab,      "Systems")
        self._add_scrollable_tab(nb, self._build_games_tab,        "Games")
        self._add_scrollable_tab(nb, self._build_metadata_tab,     "Metadata & Media")
        self._add_scrollable_tab(nb, self._build_maintenance_tab,  "Maintenance")
        self._add_scrollable_tab(nb, self._build_tools_tab,        "Custom Wheels")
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
            blank_scopes = getattr(self, "_blank_system_scopes", set())
            if only_blank and var_attr in blank_scopes:
                continue
            if only_blank and follower.get():
                continue
            blank_scopes.discard(var_attr)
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
        # all 16 pages up front costs ~0.5s of Tk layout before the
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
        file_menu.add_command(
            label="Browse HyperSpin themes",
            command=self._show_theme_browser,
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
        help_menu.add_command(
            label="First-run setup", command=self._show_first_run_wizard,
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
                "hyperspin_dir not set. Fill in the HyperSpin directory "
                "on the Setup tab before browsing media."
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
        intro_text = "Set your library paths and click Save. You can change them at any time."
        if getattr(self, "_dnd_available", False):
            intro_text += " Drag a folder onto a path field to fill it in."
        intro = self._help_text(frame, text=intro_text)
        intro.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))

        # First-run wizard CTA — the friendliest entry point for a brand-
        # new cabinet owner, so it sits at the very top of the very first
        # tab rather than buried in the button row at the bottom (where
        # it previously lived, after Save). Also reachable any time from
        # Help → First-run setup.
        wizard_row = self.ttk.Frame(frame)
        wizard_row.grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 10))
        self.ttk.Button(
            wizard_row, text="Run first-run wizard",
            command=self._show_first_run_wizard,
        ).pack(side="left", padx=(8, 0))

        cfg = load_config()
        # Tracks whether any setup field has been edited since last save.
        # The Save button label flips to "Save configuration *" when True
        # so the user gets immediate feedback that there are pending edits
        # — switching tabs without clicking Save used to silently lose
        # changes.
        self._setup_dirty = False

        # Path rows use a running row counter so the required/optional
        # group headers can be interleaved without grid arithmetic.
        row = 2

        def _add_path_row(key, label, hint, allow_blank):
            nonlocal row
            existing = getattr(cfg, key, "") or ""
            var = self.tk.StringVar(value=existing)
            self._setup_vars[key] = var
            self._setup_loaded[key] = existing
            var.trace_add("write", lambda *_a, k=key: self._setup_mark_dirty())
            self.ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=2)
            entry = self.ttk.Entry(frame, textvariable=var, width=60)
            entry.grid(row=row, column=1, sticky="ew", padx=6, pady=2)
            # Register the Entry as a drop target if tkinterdnd2 loaded
            # at startup. Dropping a folder from Explorer/Finder fills
            # the path field with the dropped folder's absolute path —
            # massively shorter than the typical "click Browse, navigate
            # through five levels, click OK" flow.
            self._register_path_drop_target(entry, var, key, label)
            btn_cell = self.ttk.Frame(frame)
            btn_cell.grid(row=row, column=2, sticky="w", pady=2)
            self.ttk.Button(
                btn_cell, text="Browse",
                command=lambda v=var, k=key: self._browse_dir(v, k),
            ).pack(side="left")
            # Open-folder button — lets the user verify what they
            # configured by jumping to it in Explorer/Finder. Common
            # post-setup workflow: "did I really pick the right HyperSpin
            # folder?" Previously required clicking Browse and reading
            # the dialog's current selection. Disabled visually-only via
            # the `?` label when the path is blank.
            self.ttk.Button(
                btn_cell, text="Open",
                command=lambda v=var, k=key: self._open_setup_path(v, k),
            ).pack(side="left", padx=(4, 0))
            # Helper text under the entry while it's blank, so an unset
            # path reads as unset instead of showing a made-up example.
            # Spans the entry and button columns and wraps, so a long hint
            # is never cut off on a narrow window.
            hint_label = self._responsive_label(
                frame, text=_setup_hint_text(hint, allow_blank),
            )
            hint_label.configure(
                style="Help.TLabel" if allow_blank else "Warn.TLabel",
            )
            hint_label.grid(
                row=row + 1, column=1, columnspan=2, sticky="ew",
                padx=6, pady=(0, 2),
            )
            self._setup_hint_labels[key] = hint_label

            def _sync_hint(*_a, v=var, lbl=hint_label):
                if v.get().strip():
                    lbl.grid_remove()
                else:
                    lbl.grid()

            var.trace_add("write", _sync_hint)
            _sync_hint()
            row += 2

        def _add_group_header(text, subtitle=None, separator=False):
            nonlocal row
            if separator:
                self.ttk.Separator(frame, orient="horizontal").grid(
                    row=row, column=0, columnspan=3, sticky="ew", pady=(10, 4)
                )
                row += 1
            self.ttk.Label(
                frame, text=text, font=("TkDefaultFont", 9, "bold"),
            ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 2))
            row += 1
            if subtitle:
                self._help_text(
                    frame, text=subtitle,
                ).grid(row=row, column=0, columnspan=3, sticky="ew", pady=(0, 4))
                row += 1

        # The _allow_blank flag in _SETUP_FIELDS doubles as the
        # required/optional split: blank-not-allowed fields are the core
        # cabinet paths every feature relies on; the rest only matter to
        # specific features and stay blank on most cabinets.
        core_fields = [f for f in _SETUP_FIELDS if not f[3]]
        optional_fields = [f for f in _SETUP_FIELDS if f[3]]

        self._setup_hint_labels: dict = {}
        _add_group_header("Core paths")
        for key, label, hint, allow_blank in core_fields:
            _add_path_row(key, label, hint, allow_blank)

        _add_group_header(
            "Optional paths",
            subtitle="Used by specific features (LEDBlinky tab, backups, "
                     "audit exports). Fine to leave blank until you need them.",
            separator=True,
        )
        for key, label, hint, allow_blank in optional_fields:
            _add_path_row(key, label, hint, allow_blank)

        # ── Scraper credentials ───────────────────────────────────────────────
        cred_sep_row = row
        self.ttk.Separator(frame, orient="horizontal").grid(
            row=cred_sep_row, column=0, columnspan=3, sticky="ew", pady=(10, 4)
        )
        self.ttk.Label(
            frame, text="Scraper credentials (optional)",
            font=("TkDefaultFont", 9, "bold"),
        ).grid(row=cred_sep_row + 1, column=0, columnspan=3, sticky="w", pady=(0, 4))
        self._help_text(
            frame,
            text="Optional credentials for metadata and media downloads. ScreenScraper also needs a developer ID and password, which it gives a program's developer on request through its forum (https://www.screenscraper.fr/forumsujets.php?frub=12); a member account is only the user login, and the bundled placeholders do not authenticate.",
        ).grid(row=cred_sep_row + 2, column=0, columnspan=3, sticky="ew", pady=(0, 6))

        # Track credential entries so the eyeball toggle and the Test
        # credentials button can address them by key. Built lazily so a
        # second build (e.g. tab re-render) doesn't leak old references.
        self._cred_entries: dict = {}
        self._cred_pw_shown: dict = {}
        # ``key → StringVar`` for the next-to-the-entry "last-4-chars"
        # hint that tells the user whether a masked field has a stale
        # saved value behind the dots. Seeded from the saved config at
        # build time; flipped to "(edited — not yet saved)" the moment
        # the entry text changes.
        self._cred_hint_vars: dict = {}

        for j, (key, label, is_password) in enumerate(_CRED_FIELDS):
            row = cred_sep_row + 3 + j
            existing = getattr(cfg, key, "") or ""
            var = self.tk.StringVar(value=existing)
            self._setup_vars[key] = var
            self._setup_loaded[key] = existing
            var.trace_add("write", lambda *_a, k=key: self._setup_mark_dirty())
            self.ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=2)
            entry = self.ttk.Entry(
                frame, textvariable=var, width=60,
                show="*" if is_password else "",
            )
            entry.grid(row=row, column=1, sticky="ew", padx=6, pady=2)
            self._cred_entries[key] = entry

            # Per-credential controls live in a small frame in column 2
            # so eyeball / hint / Clear stack horizontally and don't
            # fight with the existing grid column layout.
            ctrl_cell = self.ttk.Frame(frame)
            ctrl_cell.grid(row=row, column=2, sticky="w", pady=2)

            # Status hint — tells the user at a glance whether the
            # field has a saved value behind it. Sits leftmost in the
            # control cell so the eye matches the field it describes
            # before the user reaches the Show / Clear buttons.
            # ``_format_secret_hint`` returns ``"(saved)"`` / ``"(not set)"``.
            # Flips to ``"(edited — not yet saved)"`` on the first keystroke.
            hint_var = self.tk.StringVar(value=_format_secret_hint(existing, key))
            self._cred_hint_vars[key] = hint_var
            hint_label = self.ttk.Label(
                ctrl_cell, textvariable=hint_var, foreground=_FG_DIM,
                width=22, anchor="w",
            )
            hint_label.pack(side="left")
            # First-keystroke trace flips the hint to "edited". Tracked
            # via a per-key one-shot so subsequent edits don't churn.
            self._install_cred_hint_trace(key, var, hint_var, existing)

            if is_password:
                # Eyeball toggle — Show button starts on "Show" (entry
                # is masked); clicking flips both the entry's `show`
                # option and the label.
                self._cred_pw_shown[key] = False
                btn = self.ttk.Button(
                    ctrl_cell, text="Show", width=6,
                    command=lambda k=key: self._toggle_password_visibility(k),
                )
                btn.pack(side="left", padx=(6, 0))
                # Stash the button on the entry so the toggle handler
                # can flip its label without a second lookup table.
                entry._spindoctor_eye_btn = btn  # type: ignore[attr-defined]
            else:
                # Non-masked rows (username, devid) reserve a button-
                # width spacer so the [status] [Show] [Clear] columns
                # line up across every credential row. Without this,
                # the username row's Clear button sits where password
                # rows' Show button sits, and the layout looks ragged.
                spacer = self.ttk.Frame(ctrl_cell, width=self._px(48), height=1)
                spacer.pack(side="left", padx=(6, 0))
                spacer.pack_propagate(False)

            # Clear button — wipes the in-memory StringVar (does NOT
            # touch disk; the user still has to click Save
            # configuration). After Clear the hint reads "(cleared —
            # not saved)" so the user can definitively test the "no
            # API key set" scenario.
            self.ttk.Button(
                ctrl_cell, text="Clear", width=6,
                command=lambda k=key: self._clear_cred_field(k),
            ).pack(side="left", padx=(6, 0))

        frame.columnconfigure(1, weight=1)

        btn_row = self.ttk.Frame(frame)
        btn_row_index = cred_sep_row + 3 + len(_CRED_FIELDS)
        btn_row.grid(row=btn_row_index, column=0, columnspan=3, sticky="w", pady=(12, 0))
        # Save button label gets a trailing " *" when any field is dirty
        # so the user can tell at a glance that there are unsaved edits.
        # See _setup_mark_dirty below.
        self._setup_save_btn = self.ttk.Button(
            btn_row, text="Save configuration", command=self._save_setup,
        )
        self._setup_save_btn.pack(side="left")
        # Test credentials — pings ScreenScraper + TheGamesDB with the
        # values currently in the entries (not from disk) so the user
        # can verify a key before Saving. Async to keep the UI snappy.
        self._cred_test_btn = self.ttk.Button(
            btn_row, text="Test credentials", command=self._test_credentials,
        )
        self._cred_test_btn.pack(side="left", padx=6)
        # (The first-run wizard button lives at the top of this tab —
        # it's the new-user entry point, so it leads rather than trails.)
        # Folder shortcuts — same actions are also under File menu, but
        # surfacing them here saves a click for the Setup-tab use case
        # ("opened the GUI to fix a bad path, want to peek at the
        # current value on disk").
        self.ttk.Button(
            btn_row, text="Open config.json",
            command=self._open_config_file,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Open ~/.spindoctor",
            command=self._open_spindoctor_folder,
        ).pack(side="left", padx=6)

        return frame

    def _open_setup_path(self, var, key: str) -> None:
        """Open the path currently in *var* in Explorer / Finder.

        Mirrors the Browse button next to it, but for verification:
        a cabinet owner who has just typed (or pasted) a path can
        confirm visually that it points where they expect — no need
        to re-open the file dialog.
        """
        path = var.get().strip().strip('"')
        if not path:
            self._flash_validation(
                f"The {key} field is empty — use Browse or type a "
                "path first."
            )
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
        # mame_executable / intro_video_target are files, not directories;
        # everything else in _SETUP_FIELDS is a dir.
        if key == "mame_executable":
            path = self.filedialog.askopenfilename(
                title="Select MAME executable",
                initialdir=initial,
            )
        elif key == "intro_video_target":
            path = self.filedialog.askopenfilename(
                title="Select the intro video file HyperSpin plays on boot",
                initialdir=initial,
            )
        else:
            path = self.filedialog.askdirectory(
                title=f"Select {key}",
                initialdir=initial,
            )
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
        """Show on the Save button whether there are unsaved edits.

        Called from a write-trace on every Setup tab StringVar. We only
        re-configure the button when the state actually changes, since
        keystrokes fire the trace on every character.
        """
        dirty = any(map(self._setup_field_edited, self._setup_vars))
        if dirty == self._setup_dirty:
            return
        self._setup_dirty = dirty
        btn = getattr(self, "_setup_save_btn", None)
        if btn is not None:
            btn.configure(text="Save configuration" + " *" * dirty)

    def _sync_setup_form(self, values: dict) -> None:
        """Show saved *values* on the Setup page."""
        setup_vars = getattr(self, "_setup_vars", None)
        if not setup_vars:
            return
        for key, value in values.items():
            var = setup_vars.get(key)
            if var is None:
                continue
            self._setup_loaded[key] = value
            state = getattr(self, "_cred_hint_state", {}).get(key)
            if state is not None:
                # Before the field changes, so its hint doesn't call this an edit.
                state["initial"], state["edited"] = value, False
                self._cred_hint_vars[key].set(_format_secret_hint(value, key))
            if var.get() != value:
                var.set(value)
        self._setup_mark_dirty()

    def _setup_field_edited(self, key: str) -> bool:
        return self._setup_vars[key].get() != self._setup_loaded[key]

    def _refresh_setup_form(self) -> None:
        """Show what a migration, the wizard, or a command saved since the form was filled in.

        Fields with unsaved edits keep them.
        """
        cfg = load_config()
        if not cfg.load_error:
            self._sync_setup_form({key: getattr(cfg, key, "") or "" for key in self._setup_vars
                                   if not self._setup_field_edited(key)})

    def _toggle_password_visibility(self, key: str) -> None:
        """Flip the show=* mask on a credential Entry and its button label.

        Used by the eyeball-style toggle on the Setup tab so the user can
        verify what they pasted into a password / API-key field without
        having to clear and re-type.
        """
        entry = self._cred_entries.get(key)
        if entry is None:
            return
        shown = self._cred_pw_shown.get(key, False)
        if shown:
            entry.configure(show="*")
            self._cred_pw_shown[key] = False
        else:
            entry.configure(show="")
            self._cred_pw_shown[key] = True
        btn = getattr(entry, "_spindoctor_eye_btn", None)
        if btn is not None:
            btn.configure(text=("Hide" if self._cred_pw_shown[key] else "Show"))

    def _install_cred_hint_trace(
        self, key: str, var, hint_var, initial: str,
    ) -> None:
        """Wire the masked-cred Entry's StringVar to the hint label.

        The hint shows last-4-chars of the saved value at build time;
        the first user keystroke flips it to "(edited — not yet saved)"
        so the user knows the saved value is no longer what they're
        about to test. ``_sync_setup_form`` resets the hint.
        """
        # One-shot flag — subsequent edits don't re-render the hint.
        state = {"edited": False, "initial": initial}

        def _on_change(*_args: object) -> None:
            if state["edited"]:
                return
            try:
                current = var.get()
            except Exception:  # noqa: BLE001 — Tk teardown race
                return
            if current == state["initial"]:
                return
            state["edited"] = True
            try:
                hint_var.set("(edited — not yet saved)")
            except Exception:  # noqa: BLE001
                pass

        var.trace_add("write", _on_change)
        # Stash the state so ``_sync_setup_form`` / ``_clear_cred_field`` can
        # reset it after a save / clear.
        if not hasattr(self, "_cred_hint_state"):
            self._cred_hint_state: dict = {}
        self._cred_hint_state[key] = state

    def _clear_cred_field(self, key: str) -> None:
        """Empty a credential field's in-memory value (does not save).

        Used by the per-field Clear button on the Setup tab. The user
        still has to click Save configuration to persist the clear to
        disk — until then ``config.json`` keeps the old value (and any
        ``spindoctor`` subprocess launched from the GUI will still use
        the old value). The hint label says so explicitly.
        """
        var = self._setup_vars.get(key)
        if var is None:
            return
        var.set("")
        hint_var = self._cred_hint_vars.get(key)
        if hint_var is not None:
            hint_var.set("(cleared — not saved)")
        # Mark the field as edited so the hint trace doesn't fight back.
        state = getattr(self, "_cred_hint_state", {}).get(key)
        if state is not None:
            state["edited"] = True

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
        saved_user = (getattr(saved_cfg, "screenscraper_user", "") or "").strip()
        saved_pass = (getattr(saved_cfg, "screenscraper_pass", "") or "").strip()
        saved_devid = (getattr(saved_cfg, "screenscraper_devid", "") or "").strip()
        saved_devpassword = (getattr(saved_cfg, "screenscraper_devpassword", "") or "").strip()
        saved_key = (getattr(saved_cfg, "thegamesdb_key", "") or "").strip()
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
                "until you click Save configuration.\n"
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
        # ScreenScraper's API requires a registered developer-account
        # devid/devpassword PAIR in addition to the user account. The
        # bundled "SpinDoctor" placeholder doesn't authenticate — without
        # real dev credentials, every probe returns HTTP 403 regardless
        # of how correct the user creds are. Surface this state plainly.
        devid_label = ss_devid or "(not set)"
        if ss_devid in _CRED_PLACEHOLDER_VALUES:
            devid_label = f"{ss_devid} (bundled placeholder — won't authenticate)"
        self._append_output(
            f"ScreenScraper devid: {_source(ss_devid, saved_devid)}"
            f" — {devid_label}\n"
        )
        self._append_output(
            f"ScreenScraper devpassword: {_source(ss_devpassword, saved_devpassword)}"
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
                btn.configure(state="normal", text="Test credentials")
            except Exception:  # noqa: BLE001
                pass
            # The run's own line says how it went, except that it had nothing to do.
            if nothing_to_test and not rc:
                self._set_status("No account is filled in, so nothing was tested.")

        if not self._run_cli("spindoctor", args, on_complete=_on_done):
            btn.configure(state="normal", text="Test credentials")

    def _save_setup(self) -> None:
        labels = {field[0]: field[1] for field in _SETUP_FIELDS}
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
        self._set_status("Configuration saved. Checking the folders.")
        self._setup_saves = save = getattr(self, "_setup_saves", 0) + 1

        def checked(found) -> None:
            problems, scan = found
            if self._setup_saves == save:       # else a later save knows better
                self._show_setup_saved([f"{labels[key]} {problem}" for key, problem in problems.items()
                                        if key in labels], scan)

        def failed(exc) -> None:
            self._flash_status(f"Configuration saved, but the folders could not be checked: {exc}",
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
            outcome = "Configuration saved, but check these: " + "; ".join(problems)
        else:
            outcome = "Configuration saved."
            record.append("All folders and files were found.\n")
            self._append_output("All folders and files were found. Try the Diagnostics tab next.\n")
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

    # ── Favorites controls (Custom Wheels page) ──────────────────────────────────

    def _fav_add(self) -> None:
        sys_ = self._fav_system_var.get().strip()
        rom = self._fav_rom_var.get().strip()
        if not sys_ or not rom:
            self._flash_validation("Pick a system and select a game.")
            return
        var = getattr(self, "_fav_wheel_var", None)
        wheel = dict(_FAV_WHEEL_LABELS).get(var.get() if var is not None else "", "own")
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        self._run_cli("spindoctor", _with_names(["fav", "add"], [sys_, rom], ["--wheel", wheel] + apply_flag))

    def _fav_remove(self) -> None:
        sys_ = self._fav_system_var.get().strip()
        rom = self._fav_rom_var.get().strip()
        if not sys_ or not rom:
            self._flash_validation("Pick a system and select a game.")
            return
        if self._global_apply_var.get() and not self.messagebox.askyesno(
            "Remove favorite?",
            f"Remove {rom!r} from the {sys_} wheel's favorites and from the Favorites wheel?\n\n"
            "It leaves the Favorites wheel the next time that wheel is refreshed. "
            "Add puts the game back.",
        ):
            return
        # Both lists: a game left on its wheel's own list comes back to
        # the Favorites wheel at the next rebuild.
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        self._run_cli("spindoctor", _with_names(["fav", "remove"], [sys_, rom], ["--wheel", "both"] + apply_flag))

    def _fav_list(self) -> None:
        self._run_cli("spindoctor", ["fav", "list"])

    def _register_wheels_in_main_menu(self) -> None:
        # Each `mainmenu add` runs only after the previous one finishes so
        # the underlying XML write doesn't race with itself.
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        steps = [
            ("Favorites",        ["mainmenu", "add", "Favorites"]       + apply_flag),
            ("Recently Played",  ["mainmenu", "add", "Recently Played"] + apply_flag),
            ("Most Played",      ["mainmenu", "add", "Most Played"]     + apply_flag),
        ]
        total = len(steps)
        if not self._chain_start(total):
            return

        def run_next(remaining, rc: int) -> None:
            if rc != 0:
                self._skip_rest_of_chain(rc)
                return
            if not remaining:
                self._chain_end()
                self._append_output("\nWheels registered in Main Menu.\n")
                return
            step_num = total - len(remaining) + 1
            self._chain_advance(step_num)
            _label, args = remaining[0]
            self._run_cli(
                "spindoctor", args,
                on_complete=lambda code: run_next(remaining[1:], code),
            )

        run_next(steps, 0)

    def _refresh_all_wheels(self) -> None:
        extra = ["--verbose"] if self._global_verbose_var.get() else []
        apply_flag = ["--apply"] if self._global_apply_var.get() else []
        all_steps: list[tuple[str, str, list[str]]] = [
            ("Favorites",        "spindoctor-fav",    ["rebuild"]     + apply_flag + extra),
            ("Recently Played",  "spindoctor-recent", ["rebuild"]     + apply_flag + extra),
            ("Most Played",      "spindoctor-stats",  ["build-wheel"] + apply_flag + extra),
        ]
        check_vars = [self._wheel_fav_var, self._wheel_recent_var, self._wheel_stats_var]
        steps = [
            (name, binary, args)
            for (name, binary, args), var in zip(all_steps, check_vars)
            if var.get()
        ]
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
                return
            step_num = total - len(remaining) + 1
            self._chain_advance(step_num)
            name, binary, args = remaining[0]

            def on_complete(code: int) -> None:
                if getattr(self, "_in_stopped_callback", False):
                    self._skip_rest_of_chain(code)
                    return
                if code != 0:
                    failed.append(name)
                run_next(remaining[1:])

            self._run_cli(binary, args, on_complete=on_complete)

        run_next(steps)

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
                "roms_dir not set. Fill in the ROMs directory on the Setup tab first."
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
        starts_shown = getattr(self, "_ws_tree", None) is not None
        pc_system = ""
        if getattr(self, "_fixexe_game_combo", None) is not None:
            pc_system = self._fixexe_system_var.get().strip()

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
            pc_games = self._scan_fixexe_games(pc_system) if pc_system else None
            return (cfg, self._scan_systems(cfg), menu, self._ws_read(cfg) if starts_shown else None,
                    games, pc_games)

        def show(found) -> None:
            if self._view_reloads != reload:
                return  # a later one is on its way
            if self._dropdown_open():
                self.root.after(200, show, found)
                return
            cfg, scan, menu, starts, games, pc_games = found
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
            if pc_games is not None and self._fixexe_system_var.get().strip() == pc_system:
                self._show_pc_games(*pc_games)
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
        if (rows is None or getattr(self, "_mm_tree", None) is None or self._mm_dirty
                or getattr(self, "_mm_save_running", False) or rows == self._mm_data):
            return
        index = self._mm_selected_index()
        picked = self._mm_data[index]["system"] if index >= 0 else None
        self._mm_data, self._mm_loaded = rows, [dict(row) for row in rows]
        self._mm_repopulate_tree()
        self._select_wheel_row("mm", "system", picked)

    def _show_game_rows(self, system: str, rows) -> None:
        if self._gwm_dirty or self._gwm_loaded_system != system or rows == self._gwm_data:
            return
        index = self._gwm_selected_index()
        picked = self._gwm_data[index]["name"] if index >= 0 else None
        self._gwm_data = rows
        self._gwm_repopulate_tree()
        self._gwm_count_label.configure(text=f"{len(rows)} game{'s' if len(rows) != 1 else ''}")
        self._select_wheel_row("gwm", "name", picked)

    def _select_wheel_row(self, prefix: str, key: str, name) -> None:
        for i, row in enumerate(getattr(self, f"_{prefix}_data"), start=1):
            if row[key] == name:
                tree = getattr(self, f"_{prefix}_tree")
                tree.selection_set(str(i))
                tree.see(str(i))
                return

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
            if self._boot_intros_shown_for != (cfg.rocketlauncher_dir, cfg.emulators_dir):
                self._refresh_boot_intros_list()
        if "LEDBlinky" not in self._lazy_pages:
            self._reload_led_lists(cfg)

    @staticmethod
    def _led_files(cfg) -> tuple:
        """The LEDBlinky folder, and the date and size of the files its page shows."""
        def stamp(name):
            try:
                found = (Path(cfg.ledblinky_dir) / name).stat()
            except OSError:
                return None
            return found.st_mtime_ns, found.st_size

        folder = cfg.ledblinky_dir or ""
        names = ("Color-RGB.ini", "LEDBlinkyControls.xml", "Settings.ini") if folder else ()
        return (folder, *(stamp(name) for name in names))

    def _find_newest_led_backup(self, folder: str) -> tuple:
        """What `_led_newest_backup` holds, for *folder* as it is now."""
        try:
            seen = (folder, os.stat(folder).st_mtime_ns)
        except OSError:
            return (folder, None), ""
        if seen == self._led_newest_backup[0]:
            return self._led_newest_backup
        try:
            backups = self._cli_json(["backup", "list", "--target", folder, "--json"])
        except Exception:  # noqa: BLE001 - the box stays as it is, and is filled another time
            return self._led_newest_backup
        newest = {b["status"]: b["path"] for b in backups if "ledblinky" in b["components"]}
        return seen, newest.get("complete") or newest.get("unchecked") or ""

    def _reload_led_lists(self, cfg) -> None:
        """Read the LEDBlinky page's lists again when a command changed their
        files, and put the newest backup in its restore box."""
        folder = self._led_backup_dir_var.get().strip()

        def show(found) -> None:
            if self._dropdown_open():
                self.root.after(200, show, found)
                return
            files, self._led_newest_backup = found
            if files != self._led_files_shown:
                self._refresh_color_list()
                self._refresh_led_lwa_list()
            if self._led_restore_path_var.get() == self._led_restore_given:
                self._led_restore_given = self._led_newest_backup[1]
                self._led_restore_path_var.set(self._led_restore_given)

        self._run_background(lambda: (self._led_files(cfg), self._find_newest_led_backup(folder)),
                             show, lambda _exc: None)

    def _fill_migrate_systems(self) -> None:
        """Fill Migration's systems list from the latest scan, keeping the selection."""
        lb = getattr(self, "_migrate_systems_lb", None)
        if lb is None:
            return  # page not built yet; its builder calls this
        systems, wheel = getattr(self, "_system_scan", ((), frozenset()))

        # The badge can come or go between scans, so match on the bare name.
        def _bare(name):
            if name.endswith(_NOT_IN_WHEEL_SUFFIX):
                return name[:-len(_NOT_IN_WHEEL_SUFFIX)]
            return name

        selected = {_bare(lb.get(i)) for i in lb.curselection()}
        lb.delete(0, self.tk.END)
        for i, name in enumerate(systems):
            display = name
            if wheel and name.lower() not in wheel and name.lower() != "main menu":
                display += _NOT_IN_WHEEL_SUFFIX
            lb.insert(self.tk.END, display)
            if name in selected:
                lb.selection_set(i)

    def _apply_system_filter(self, *, notify: bool = False, initialize: bool = False) -> None:
        systems, _wheel = getattr(self, "_system_scan", ((), frozenset()))
        looking = getattr(self, "_fixexe_looking", None)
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

        # Built after the filter, so the dropdowns actually narrow.
        display_systems = _badged(systems)

        # Every tab that has a system picker. Attributes may not exist yet
        # on the first call (tabs build lazily), so we guard with getattr.
        combos_and_vars = [
            ("_current_system_combo",  "_current_system_var",  None),
            ("_mainmenu_system_combo", "_mainmenu_system_var", None),
            ("_fav_system_combo",      "_fav_system_var",      None),
            ("_match_system_combo",    "_match_system_var",    None),
            ("_organize_system_combo", "_organize_system_var", None),
            ("_madd_system_combo",     "_madd_system_var",     None),
            ("_ovr_system_combo",      "_ovr_system_var",      None),
            ("_ignore_system_combo",   "_ignore_system_var",   None),
            ("_repath_system_combo",   "_repath_system_var",   None),
            # _led_system_combo removed — Step 1 is MAME-only, hardcoded in _run_led_generate/_run_led_audit
            ("_lg_system_combo",       "_lg_system_var",       None),
            ("_tools_wheel_combo",     "_tools_wheel_var",     "Toolkit"),
        ]
        left_out = {
            # HyperSpin's own menu is no system of its own. Still listed for the
            # page that can take it off the menu, if it is on it.
            **dict.fromkeys(("_ovr_system_combo", "_organize_system_combo", "_tools_wheel_combo"), {"main menu"}),
            "_mainmenu_system_combo": {"main menu"} - _wheel,
            # Nor do the wheels SpinDoctor builds have games of their own.
            "_fav_system_combo": {"main menu", "toolkit", *(n.lower() for n in DEFAULT_SYNTHETIC_NAMES)},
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
            optional_scope = combo_attr in ("_ignore_system_combo", "_match_system_combo")
            offered = [s for s in systems if s.lower() not in left_out.get(combo_attr, ())]
            combo["values"] = ([""] if optional_scope else []) + _badged(offered)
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
                def _strip_badge(event, _v=var, _attr=var_attr, _optional=optional_scope):
                    val = _v.get()
                    if val.endswith(_NOT_IN_WHEEL_SUFFIX):
                        _v.set(val[:-len(_NOT_IN_WHEEL_SUFFIX)])
                    if _optional:
                        scopes = getattr(self, "_blank_system_scopes", set())
                        self._blank_system_scopes = scopes
                        if val:
                            scopes.discard(_attr)
                        else:
                            scopes.add(_attr)
                combo.bind("<<ComboboxSelected>>", _strip_badge, add=True)

        self._push_current_system(only_blank=True)

        # Auto-populate the fixexe game list when the section is first built
        # with a pre-selected system.  Setting a var via .set() does NOT fire
        # <<ComboboxSelected>>, so the game list would otherwise stay empty
        # until the user manually picks a system from the dropdown.
        # Not when the push above began to read it; one begun earlier may be
        # reading a folder that Setup has just replaced.
        fixexe_game_combo = getattr(self, "_fixexe_game_combo", None)
        if (initialize and fixexe_game_combo is not None and not fixexe_game_combo["values"]
                and getattr(self, "_fixexe_looking", None) is looking):
            if getattr(self, "_games_system_var", None) and self._games_system_var.get():
                self._refresh_fixexe_games()

        # LEDBlinky one-color wheel picker: every wheel first, never auto-select.
        uc_combo = getattr(self, "_uc_system_combo", None)
        if uc_combo is not None:
            uc_combo["values"] = [_UC_EVERY_WHEEL] + [
                s for s in systems if s.lower() != "main menu"
            ]

        # Fill Defaults system combo — populate values but never auto-select;
        # blank = all systems is the intended default.
        fd_combo = getattr(self, "_fd_system_combo", None)
        if fd_combo is not None:
            fd_combo["values"] = [""] + display_systems
            if "_fd_system_combo" not in _badge_bound:
                _badge_bound.add("_fd_system_combo")
                _fd_var = getattr(self, "_fd_system_var", None)
                if _fd_var is not None:
                    def _strip_fd(event, _v=_fd_var):
                        val = _v.get()
                        if val.endswith(_NOT_IN_WHEEL_SUFFIX):
                            _v.set(val[:-len(_NOT_IN_WHEEL_SUFFIX)])
                    fd_combo.bind("<<ComboboxSelected>>", _strip_fd, add=True)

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
                        "Type the whole path of the report CSV, with its folder, or set the "
                        "Default output directory on the Setup page."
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
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 1 — Target folder & components ─────────────────────────────
        cfg_frame = self.ttk.LabelFrame(
            frame, text="Backup folder and components",
        )
        cfg_frame.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 4))
        cfg_frame.columnconfigure(1, weight=1)

        self.ttk.Label(cfg_frame, text="Target folder").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._backup_target_var = self._backup_dir_var()
        self.ttk.Entry(cfg_frame, textvariable=self._backup_target_var, width=60).grid(
            row=0, column=1, columnspan=2, sticky="ew", padx=6, pady=2,
        )
        self.ttk.Button(
            cfg_frame, text="Browse",
            command=lambda: self._browse_backup_dir(self._backup_target_var,
                                                   "Pick backup target folder"),
        ).grid(row=0, column=3, sticky="w", pady=2)

        # Components — default to "everything" so a click-and-go user gets
        # a full backup. Cabinet owners who want a partial backup can uncheck.
        self._backup_component_vars: dict[str, "self.tk.BooleanVar"] = {}
        for i, (key, desc) in enumerate(_BACKUP_COMPONENTS):
            var = self.tk.BooleanVar(value=True)
            self._backup_component_vars[key] = var
            self.ttk.Checkbutton(
                cfg_frame, text=f"{key}  —  {desc}", variable=var,
            ).grid(row=i + 1, column=0, columnspan=4, sticky="w", padx=6, pady=1)

        # Preset shortcut buttons — quick selections for common use cases.
        preset_row = self.ttk.Frame(cfg_frame)
        preset_row.grid(
            row=len(_BACKUP_COMPONENTS) + 1, column=0, columnspan=4,
            sticky="w", padx=6, pady=(6, 4),
        )
        self.ttk.Label(preset_row, text="Presets:").pack(side="left", padx=(0, 6))

        _config_snapshot_btn = self.ttk.Button(
            preset_row,
            text="Config snapshot",
            command=self._preset_config_snapshot,
        )
        _config_snapshot_btn.pack(side="left", padx=(0, 4))
        _attach_tooltip(
            _config_snapshot_btn,
            "Selects settings + databases only.\n\n"
            "A lightweight snapshot of your SpinDoctor configuration "
            "(~/.spindoctor/config.json — all configured paths) and your "
            "HyperSpin game-list XMLs. Ideal before moving files to a new "
            "drive: the snapshot is small (kilobytes, not gigabytes) and "
            "lets you restore SpinDoctor's path configuration and game "
            "lists without copying ROMs or media.",
            self.tk,
        )

        _full_backup_btn = self.ttk.Button(
            preset_row,
            text="Everything",
            command=self._preset_full_backup,
        )
        _full_backup_btn.pack(side="left", padx=(0, 4))
        _attach_tooltip(
            _full_backup_btn,
            "Checks all components for a complete library backup.",
            self.tk,
        )

        # ── Step 2 — Create backup ────────────────────────────────────────────
        create_frame = self.ttk.LabelFrame(frame, text="Create a backup")
        create_frame.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        create_frame.columnconfigure(1, weight=1)

        self.ttk.Label(create_frame, text="Label (optional)").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._backup_label_var = self.tk.StringVar()
        self.ttk.Entry(create_frame, textvariable=self._backup_label_var, width=30).grid(
            row=0, column=1, sticky="w", padx=6, pady=2,
        )

        bk_btn_row = self.ttk.Frame(create_frame)
        bk_btn_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            bk_btn_row, text="Create backup",
            command=self._run_backup_create,
        ).pack(side="left")
        self.ttk.Button(
            bk_btn_row, text="List backups under target",
            command=self._run_backup_list,
        ).pack(side="left", padx=(10, 0))

        # ── (removed standalone List section — now a button inside Step 2) ──
        # ── Step 3 — Restore from a backup ───────────────────────────────────
        restore_frame = self.ttk.LabelFrame(frame, text="Restore from a backup")
        restore_frame.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        restore_frame.columnconfigure(1, weight=1)

        self.ttk.Label(restore_frame, text="Backup folder").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._backup_restore_path_var = self.tk.StringVar(value="")
        self._backup_restore_combo = self.ttk.Combobox(
            restore_frame, textvariable=self._backup_restore_path_var, width=48,
        )
        self._backup_restore_combo.grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        restore_btn_frame = self.ttk.Frame(restore_frame)
        restore_btn_frame.grid(row=0, column=2, sticky="w", padx=(0, 6), pady=2)
        self._backup_scan_btn = self.ttk.Button(
            restore_btn_frame, text="Scan",
            command=self._scan_backup_folders,
        )
        self._backup_scan_btn.pack(side="left", padx=(0, 4))
        self.ttk.Button(
            restore_btn_frame, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._backup_restore_path_var, "Pick backup folder to restore",
            ),
        ).pack(side="left")

        self._backup_use_current_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            restore_frame,
            text="Use current config paths (drive letters changed since backup)",
            variable=self._backup_use_current_var,
        ).grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=2)

        self._backup_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            restore_frame,
            text="Overwrite existing folders at the destination",
            variable=self._backup_overwrite_var,
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=2)

        # Two button rows: read-only inspection on top, destructive
        # action (Restore) on its own row beneath a Separator. Sharing
        # the row with Info / Compare made it easy to fat-finger Restore
        # while reaching for a safe button.
        btn_row = self.ttk.Frame(restore_frame)
        btn_row.grid(row=4, column=0, columnspan=3, sticky="w", padx=6, pady=(4, 2))
        self.ttk.Button(
            btn_row, text="Show backup info",
            command=self._run_backup_info,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Compare to live",
            command=self._run_backup_diff,
        ).pack(side="left", padx=6)

        self.ttk.Separator(restore_frame, orient="horizontal").grid(
            row=5, column=0, columnspan=3, sticky="ew", padx=6, pady=(4, 4),
        )
        destructive_row = self.ttk.Frame(restore_frame)
        destructive_row.grid(row=6, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 6))
        self.ttk.Button(
            destructive_row, text="Restore backup",
            command=self._run_backup_restore,
        ).pack(side="left")

        frame.columnconfigure(1, weight=1)

        return frame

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

    def _scan_backup_folders(self) -> None:
        """Populate the restore Combobox by shelling out to ``backup list --json``.

        The GUI used to walk the target directory inline — a second
        implementation of what ``spindoctor backup list`` already does.
        That kind of drift is exactly the bug pattern that corrupted
        Main Menu.xml: two implementations diverge silently. The CLI is
        now the single source of truth for "which SpinDoctor backups
        exist under <target>"; the GUI just renders the result.
        """
        target = _typed_folder(self._backup_target_var)
        if not target:
            self._flash_validation(
                "Set the backup target folder at the top of this tab first."
            )
            return
        target_path = Path(target)
        if not target_path.exists():
            self._show_scanned_backups([])
            self._flash_validation(
                f"Backup target folder does not exist: {target_path}"
            )
            return
        button = getattr(self, "_backup_scan_btn", None)
        if getattr(self, "_backup_scan_running", False):
            return
        self._backup_scan_running = True
        if button is not None:
            button.configure(state="disabled")

        def finish():
            self._backup_scan_running = False
            if button is not None:
                button.configure(state="normal")
            return _typed_folder(self._backup_target_var) == target

        def failed(exc):
            if not finish():
                return
            self._show_scanned_backups([])
            if isinstance(exc, json.JSONDecodeError):
                message = (
                    f"`spindoctor backup list --json` produced unparseable "
                    f"output:\n\n{exc}\n\n{exc.doc!r}"
                )
            else:
                message = (
                    f"Failed to enumerate backups via "
                    f"`spindoctor backup list`:\n\n{exc}"
                )
            self._report_action_error("backup scan", "Could not list backups", message)

        def done(entries):
            if not finish():
                return
            backups = [e for e in entries if isinstance(e, dict) and "path" in e]
            self._show_scanned_backups(backups)
            if not backups:
                self._flash_validation(
                    f"No SpinDoctor backups in {target_path}."
                )
                return
            bad = sum(e.get("status", "complete") not in ("complete", "unchecked") for e in backups)
            self._set_status(
                f"Found {len(backups)} backup(s) in {target_path.name}"
                + (f", {bad} of them not complete." if bad else ".")
            )

        self._run_background(
            lambda: self._cli_json(["backup", "list", "--target", str(target_path), "--json"]),
            done, failed,
        )

    def _show_scanned_backups(self, backups: list) -> None:
        """Fill the restore list, newest first, and pick from it unless the
        backup that is picked is in it. One that isn't complete says so."""
        shown: dict[str, str] = {}
        complete: list[str] = []
        unchecked: list[str] = []
        for entry in reversed(backups):
            status = entry.get("status", "complete")
            label = entry["path"] if status == "complete" else f"{entry['path']}  ({status})"
            shown[label] = entry["path"]
            if status == "complete":
                complete.append(label)
            elif status == "unchecked":
                unchecked.append(label)
        picked = self._picked_backup()
        self._backup_scanned = shown
        self._backup_restore_combo["values"] = list(shown)
        # Browse… gives a path with other slashes than the list has.
        same = [label for label, path in shown.items() if picked and os.path.normcase(
            os.path.normpath(path)) == os.path.normcase(os.path.normpath(picked))]
        self._backup_restore_path_var.set((same or complete or unchecked or list(shown) or [""])[0])

    def _picked_backup(self) -> str:
        """The folder of the backup in the restore box, without its status."""
        text = _typed_folder(self._backup_restore_path_var)
        return getattr(self, "_backup_scanned", {}).get(text, text)

    def _preset_config_snapshot(self) -> None:
        """Check settings + databases only; uncheck everything else.

        A config snapshot is a lightweight alternative to a full backup —
        it saves SpinDoctor's path configuration (config.json) and the
        HyperSpin game-list XMLs without touching ROMs, media, or
        emulator binaries. Ideal before moving files to a new drive.
        """
        snapshot_components = {"settings", "databases"}
        for key, var in self._backup_component_vars.items():
            var.set(key in snapshot_components)
        # Pre-fill a descriptive label so the resulting folder is
        # self-documenting (e.g. spindoctor-backup-20260521_143012-config).
        if not self._backup_label_var.get():
            self._backup_label_var.set("config")
        self._set_status(
            "Config snapshot preset: settings + databases selected. "
            "Set a target folder, then click Create backup."
        )

    def _preset_full_backup(self) -> None:
        """Check all components for a complete library backup."""
        for var in self._backup_component_vars.values():
            var.set(True)
        if self._backup_label_var.get() == "config":    # the other preset's, not one you typed
            self._backup_label_var.set("")
        self._set_status("All components selected for a full backup.")

    @staticmethod
    def _selected_components(variables, total) -> Optional[str]:
        selected = [key for key, var in variables.items() if var.get()]
        return None if len(selected) == total else ",".join(selected)

    def _selected_backup_components(self) -> Optional[str]:
        """Return a comma-separated `--include` value, or None for "all".

        ``None`` lets the underlying CLI pick its default ("all"), which
        matches what most users want and avoids re-listing every component
        in the argv.
        """
        return self._selected_components(self._backup_component_vars, len(_BACKUP_COMPONENTS))

    def _run_backup_create(self) -> None:
        target = _typed_folder(self._backup_target_var)
        if not target:
            self._flash_validation(
                "Pick the folder where backups should be written before "
                "running Create."
            )
            return
        include = self._selected_backup_components()
        if include == "":
            self._flash_validation("Check at least one component to back up.")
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
            if applied and rc == 0:
                self._scan_backup_folders()     # so the new backup can be picked below

        self._run_cli("spindoctor", args, on_complete=done)

    def _run_backup_list(self) -> None:
        target = _typed_folder(self._backup_target_var)
        if not target:
            self._flash_validation(
                "Pick the folder where backups live before listing."
            )
            return
        self._run_cli("spindoctor", ["backup", "list", "--target", target])

    def _run_backup_info(self) -> None:
        backup_path = self._picked_backup()
        if not backup_path:
            self._flash_validation(
                "Pick a backup folder first (one that was produced by "
                "`backup create`)."
            )
            return
        self._run_cli("spindoctor", ["backup", "info", "--backup", backup_path])

    def _run_backup_diff(self) -> None:
        """Run `spindoctor diff <backup>` against the current selection.

        Surfaces the existing CLI-only `diff` subcommand alongside the
        Show backup info / Restore controls — same picker, no extra
        config required. Pure read-only command, so no confirmation
        and no Apply check.
        """
        backup_path = self._picked_backup()
        if not backup_path:
            self._flash_validation(
                "Pick a backup folder first — diff compares its "
                "contents against the live cabinet tree."
            )
            return
        self._run_cli("spindoctor", ["diff", backup_path])

    def _run_backup_restore(self) -> None:
        backup_path = self._picked_backup()
        if not backup_path:
            self._flash_validation(
                "Pick the backup folder you want to restore from."
            )
            return
        include = self._selected_backup_components()
        if include == "":
            self._flash_validation("Check at least one component to restore.")
            return
        args = ["backup", "restore", "--backup", backup_path]
        if include is not None:
            args += ["--include", include]
        if self._backup_use_current_var.get():
            args.append("--use-current-paths")
        if self._backup_overwrite_var.get():
            args.append("--overwrite")
        if self._global_verbose_var.get():
            args.append("--verbose")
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
            if plan["in_the_way"]:
                self.messagebox.showerror(
                    "Folders are in the way",
                    "These already exist:\n" + "\n".join(plan["in_the_way"])
                    + "\n\nTo replace the files in them, check \"Overwrite existing folders at the "
                    "destination\" and restore again.",
                )
                return
            if self.messagebox.askyesno("Restore backup?", self._restore_question(plan)):
                self._run_cli("spindoctor", args + ["--apply"])

        # No time limit: every file is compared, which can take minutes.
        self._run_background(lambda: self._cli_json(args + ["--json"], timeout=None), done, failed)

    @staticmethod
    def _restore_question(plan: dict) -> str:
        """What ``backup restore --json`` says will happen, as a question."""
        def files(count: int) -> str:
            return f"{count:,} file{'' if count == 1 else 's'}"

        lines = [f"This restores these parts from\n{plan['backup']}\n"]
        if plan["status"] != "complete":
            lines.insert(0, f"This backup is {plan['status']}. {plan['status_note']}\n")
        for part in plan["parts"]:
            app = part["component"] == "hyperspin-app"
            what = f"• {'HyperSpin itself' if app else part['component']}, to {part['to']}: "
            what += f"replaces {files(part['replaced'])} (not the same as the backup's: {part['changed']:,})"
            if part["newer"]:
                what += f", keeps {files(part['newer'])} newer than the backup's"
            what += (", keeps the rest of that folder" if app else
                     f", keeps {files(part['kept'])} the backup doesn't have")
            lines.append(what)
        if plan["skipped"]:
            lines.append("\nNot restored, because this backup doesn't have them: "
                         + ", ".join(part.split(":")[0] for part in plan["skipped"]))
        if plan["not_chosen"]:
            lines.append("\nNot restored, because not every box at the top of this page is checked: "
                         + ", ".join(plan["not_chosen"]))
        if plan["notes"]:
            lines.append("\n" + "\n".join(plan["notes"]))
        lines.append("\nReplaced files can't be brought back. Continue?")
        return "\n".join(lines)

    # ── Migrate tab ───────────────────────────────────────────────────────────

    def _build_migrate_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 1 — Current configuration ───────────────────────────────────
        cur_cfg_frame = self.ttk.LabelFrame(frame, text="Step 1 — Current configuration")
        cur_cfg_frame.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        self.ttk.Label(
            cur_cfg_frame,
            text="Check what paths are currently configured before migrating.",
            foreground=_FG_DIM,
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 2))
        cur_cfg_btn_row = self.ttk.Frame(cur_cfg_frame)
        cur_cfg_btn_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(2, 6))
        self.ttk.Button(
            cur_cfg_btn_row, text="Show current paths",
            command=lambda: self._run_cli("spindoctor", ["config", "show"]),
        ).pack(side="left")

        # ── Step 2 — Backup before migrating ─────────────────────────────────
        pre_bkp_frame = self.ttk.LabelFrame(frame, text="Step 2 — Backup before migrating")
        pre_bkp_frame.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        pre_bkp_frame.columnconfigure(0, weight=1)
        self._responsive_label(
            pre_bkp_frame,
            text="Back up your setup first so you can restore it if needed.",
        ).grid(row=0, column=0, sticky="ew", padx=6, pady=(4, 2))
        self.ttk.Button(
            pre_bkp_frame, text="Open Backup & Restore",
            command=lambda: self._select_page("Backup & Restore"),
        ).grid(row=1, column=0, sticky="w", padx=6, pady=(2, 6))

        # ── Step 3 — Migration settings (target, components, options) ────────
        mig_frame = self.ttk.LabelFrame(
            frame, text="Step 3 — Migration settings",
        )
        mig_frame.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        mig_frame.columnconfigure(1, weight=1)

        # Target root
        self.ttk.Label(mig_frame, text="Target root").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._migrate_target_var = self.tk.StringVar()
        self.ttk.Entry(mig_frame, textvariable=self._migrate_target_var, width=60).grid(
            row=0, column=1, columnspan=2, sticky="ew", padx=6, pady=2,
        )
        self.ttk.Button(
            mig_frame, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._migrate_target_var, "Pick migration target root",
            ),
        ).grid(row=0, column=3, sticky="w", pady=2)

        # Components
        self.ttk.Label(mig_frame, text="Components:").grid(
            row=1, column=0, columnspan=4, sticky="w", padx=6, pady=(6, 0),
        )
        self._migrate_component_vars: dict = {}
        for i, (key, desc) in enumerate(_MIGRATE_COMPONENTS):
            var = self.tk.BooleanVar(value=True)
            self._migrate_component_vars[key] = var
            self.ttk.Checkbutton(
                mig_frame, text=f"{key}  —  {desc}", variable=var,
            ).grid(row=i + 2, column=0, columnspan=4, sticky="w", padx=6, pady=1)

        _comp_row_end = 2 + len(_MIGRATE_COMPONENTS)

        # Systems filter
        self.ttk.Label(
            mig_frame,
            text="Systems filter (optional — only applies to roms component):",
        ).grid(row=_comp_row_end, column=0, columnspan=4, sticky="w", padx=6, pady=(8, 0))
        migrate_list_frame = self.ttk.Frame(mig_frame)
        migrate_list_frame.grid(
            row=_comp_row_end + 1, column=0, columnspan=4,
            sticky="ew", padx=6, pady=(2, 0),
        )
        migrate_list_frame.columnconfigure(0, weight=1)
        self._migrate_systems_lb = self.tk.Listbox(
            migrate_list_frame,
            selectmode=self.tk.MULTIPLE,
            height=5,
            exportselection=False,
        )
        migrate_lb_vsb = self._vertical_scrollbar(migrate_list_frame, self._migrate_systems_lb)
        self._migrate_systems_lb.grid(row=0, column=0, sticky="ew")
        migrate_lb_vsb.grid(row=0, column=1, sticky="ns")
        # The startup scan ran before this page existed.
        self._fill_migrate_systems()
        migrate_lb_btns = self.ttk.Frame(mig_frame)
        migrate_lb_btns.grid(
            row=_comp_row_end + 2, column=0, columnspan=4,
            sticky="w", padx=6, pady=(2, 4),
        )
        self.ttk.Button(
            migrate_lb_btns, text="Select all",
            command=lambda: self._migrate_systems_lb.selection_set(0, self.tk.END),
        ).pack(side="left")
        self.ttk.Button(
            migrate_lb_btns, text="Clear",
            command=lambda: self._migrate_systems_lb.selection_clear(0, self.tk.END),
        ).pack(side="left", padx=6)
        self.ttk.Label(
            migrate_lb_btns,
            text="(nothing selected = migrate all systems)",
            foreground=_FG_DIM,
        ).pack(side="left", padx=4)

        # Options
        self.ttk.Label(mig_frame, text="Options:").grid(
            row=_comp_row_end + 3, column=0, columnspan=4,
            sticky="w", padx=6, pady=(8, 0),
        )
        self._migrate_keep_source_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            mig_frame, text="Copy instead of move (keep source files)",
            variable=self._migrate_keep_source_var,
        ).grid(row=_comp_row_end + 4, column=0, columnspan=4, sticky="w", padx=6, pady=2)

        self._migrate_verify_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            mig_frame,
            text="SHA1-verify each file after copying (Copy mode only)",
            variable=self._migrate_verify_var,
        ).grid(row=_comp_row_end + 5, column=0, columnspan=4, sticky="w", padx=6, pady=2)

        self._migrate_no_update_config_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            mig_frame,
            text="Don't update config.json with the new paths",
            variable=self._migrate_no_update_config_var,
        ).grid(row=_comp_row_end + 6, column=0, columnspan=4, sticky="w", padx=6, pady=2)

        self._migrate_preserve_names_var = self.tk.BooleanVar(value=False)
        _mig_preserve = self.ttk.Checkbutton(
            mig_frame,
            text="Keep original folder names",
            variable=self._migrate_preserve_names_var,
        )
        _mig_preserve.grid(row=_comp_row_end + 7, column=0, columnspan=4,
                           sticky="w", padx=6, pady=2)
        _attach_tooltip(
            _mig_preserve,
            "Default off: the migrated layout uses canonical folder "
            "names (Games / HyperSpin / Emulators / RocketLauncher / "
            "LEDBlinky) under the target root regardless of what your "
            "source folders were called. Check to carry the exact source "
            "folder names through — useful when scripts elsewhere on "
            "the cabinet reference those names by path.",
            self.tk,
        )

        self.ttk.Button(
            mig_frame, text="Start migration", command=self._run_migrate,
        ).grid(row=_comp_row_end + 8, column=0, columnspan=4,
               sticky="w", padx=6, pady=(4, 6))

        # ── Step 4 — Undo a previous migration ───────────────────────────────
        undo_frame = self.ttk.LabelFrame(frame, text="Step 4 — Undo a previous migration")
        undo_frame.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        undo_frame.columnconfigure(1, weight=1)

        self.ttk.Label(undo_frame, text="Manifest").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._migrate_undo_var = self.tk.StringVar(value="latest")
        self._migrate_undo_combo = self.ttk.Combobox(
            undo_frame, textvariable=self._migrate_undo_var, width=50,
        )
        self._migrate_undo_combo.grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Button(
            undo_frame, text="Refresh",
            command=self._refresh_migrate_manifests,
        ).grid(row=0, column=2, sticky="w", padx=(0, 6), pady=2)
        self._help_text(
            undo_frame,
            text="Select a manifest, or use latest. Refresh reloads the list.",
        ).grid(row=1, column=0, columnspan=3, sticky="ew", padx=6)

        btn_row = self.ttk.Frame(undo_frame)
        btn_row.grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            btn_row, text="List manifests",
            command=lambda: self._run_cli(
                "spindoctor", ["migrate", "--list-manifests"],
            ),
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Undo", command=self._run_migrate_undo,
        ).pack(side="left", padx=6)

        # ── Step 5 — Update RocketLauncher after migration ───────────────────
        post_frame = self.ttk.LabelFrame(
            frame, text="Step 5 — Update RocketLauncher after migration",
        )
        post_frame.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        self._help_text(
            post_frame,
            text="Update RocketLauncher Rom_Path values after moving your ROMs. Emulator assignments are preserved.",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", padx=6, pady=(4, 4))
        self.ttk.Button(
            post_frame, text="Update RocketLauncher INIs",
            command=self._run_migrate_rom_paths,
        ).grid(row=1, column=0, sticky="w", padx=6, pady=(0, 6))
        self.ttk.Label(
            post_frame,
            text="Tip: turn on Apply changes (top left) to write the updated INIs.",
            foreground=_FG_DIM,
        ).grid(row=1, column=1, sticky="w", padx=6, pady=(0, 6))

        # ── Step 6 — Repath a PCLauncher system ──────────────────────────────
        repath_frame = self.ttk.LabelFrame(
            frame, text="Step 6 — Re-prefix game paths after a drive change",
        )
        repath_frame.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        repath_frame.columnconfigure(1, weight=1)
        self._help_text(
            repath_frame,
            text="Repair paths after moving a system outside SpinDoctor. Updates PCLauncher Application and WorkingFolder, and RocketLauncher Rom_Path; other settings stay unchanged.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(4, 4))

        self.ttk.Label(repath_frame, text="System").grid(
            row=1, column=0, sticky="w", padx=6, pady=2,
        )
        self._repath_system_var = self.tk.StringVar()
        self._repath_system_combo = self.ttk.Combobox(
            repath_frame, textvariable=self._repath_system_var,
            state="readonly", width=28,
        )
        self._repath_system_combo.grid(row=1, column=1, sticky="w", padx=6, pady=2)

        self.ttk.Label(repath_frame, text="New game folder").grid(
            row=2, column=0, sticky="w", padx=6, pady=2,
        )
        self._repath_path_var = self.tk.StringVar()
        self.ttk.Entry(
            repath_frame, textvariable=self._repath_path_var, width=60,
        ).grid(row=2, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Button(
            repath_frame, text="Browse",
            command=self._browse_repath_path,
        ).grid(row=2, column=2, sticky="w", pady=2)

        repath_btn_row = self.ttk.Frame(repath_frame)
        repath_btn_row.grid(row=3, column=0, columnspan=3, sticky="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            repath_btn_row, text="Preview",
            command=lambda: self._run_repath_system(apply=False),
        ).pack(side="left")
        self.ttk.Button(
            repath_btn_row, text="Apply",
            command=lambda: self._run_repath_system(apply=True),
        ).pack(side="left", padx=6)

        frame.columnconfigure(1, weight=1)
        return frame

    def _selected_migrate_components(self) -> Optional[str]:
        """Return a comma-separated `--include` value, or None for "all"."""
        return self._selected_components(self._migrate_component_vars, len(_MIGRATE_COMPONENTS))

    def _run_migrate(self) -> None:
        target = self._migrate_target_var.get().strip()
        if not target:
            self._flash_validation(
                "Pick the destination root folder before running migrate."
            )
            return
        include = self._selected_migrate_components()
        if include == "":
            self._flash_validation("Check at least one component to migrate.")
            return
        args = ["migrate", "--target", target]
        if include is not None:
            args += ["--include", include]
        selected_indices = self._migrate_systems_lb.curselection()
        # Every system selected is the same as none: the whole games folder.
        if selected_indices and len(selected_indices) < self._migrate_systems_lb.size():
            # No str.removesuffix: it needs Python 3.9 and the floor is 3.8.
            for n in map(self._migrate_systems_lb.get, selected_indices):
                args += ["--systems", n[:-len(_NOT_IN_WHEEL_SUFFIX)] if n.endswith(_NOT_IN_WHEEL_SUFFIX) else n]
        if self._migrate_keep_source_var.get():
            args.append("--keep-source")
        if self._migrate_verify_var.get():
            args.append("--verify")
        if self._migrate_no_update_config_var.get():
            args.append("--no-update-config")
        if self._migrate_preserve_names_var.get():
            args.append("--preserve-names")
        if self._global_apply_var.get():
            keep_source = self._migrate_keep_source_var.get()
            if keep_source:
                msg = (
                    f"Migrate library to:\n{target}\n\n"
                    "This will copy the selected components to the new "
                    "drive. The originals stay in place. "
                    "Reversible by deleting the destination copy.\n\n"
                    "Continue?"
                )
            else:
                msg = (
                    f"Migrate library to:\n{target}\n\n"
                    "This will MOVE the selected components — the "
                    "originals will be removed from their current "
                    "location. "
                    + ("SpinDoctor's settings keep naming the old folders, "
                       "because \"Don't update config.json\" is checked.\n\n"
                       if self._migrate_no_update_config_var.get() else
                       "Config paths will be updated to point at the new drive.\n\n")
                    + ("SHA1-verify does nothing for a move: it checks "
                       "only copies.\n\n" if self._migrate_verify_var.get() else "") +
                    "Reversible only via the matching undo manifest "
                    "(History tab → Browse manifests / undo → Undo this run, or "
                    "`spindoctor migrate --undo`).\n\n"
                    "Continue?"
                )
            if not self.messagebox.askyesno("Migrate library?", msg):
                return
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _run_migrate_undo(self) -> None:
        manifest = self._migrate_undo_var.get().strip()
        if not manifest:
            self._flash_validation(
                "Select a manifest or type 'latest' before running Undo."
            )
            return
        if getattr(self, "_reading_migrations", False):
            return  # clicked again before the question came up
        self._reading_migrations = True

        def ask(runs) -> None:
            self._reading_migrations = False
            run = next((r for r in reversed(runs) if manifest in ("latest", r["name"])), None)
            which = f"{run['name']}\n{run['run']}" if run else manifest
            if not self.messagebox.askyesno(
                "Undo migration?",
                "Move the folders of this migration back and restore the settings "
                f"from before it?\n\nMigration: {which}\n\n"
                "If it copied them instead of moving them, the copies are deleted, "
                "except any whose originals are gone or different now.\n\n"
                "This happens right away, even with Apply changes off: undo has "
                "no preview.",
            ):
                return
            # By name: "latest" can be another run by the time this one starts.
            args = ["migrate", "--undo", run["name"] if run else manifest]
            if self._global_verbose_var.get():
                args.append("--verbose")
            self._run_cli("spindoctor", args)

        self._run_background(
            lambda: self._cli_json(["migrate", "--list-manifests", "--json"]), ask, lambda _exc: ask([]))

    def _run_migrate_rom_paths(self) -> None:
        """ROM paths only: no Main Menu wheels, and no options from other pages."""
        args = ["generate-config", "--no-main-menu", "--no-global-emulators"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_repath_system(self, apply: bool = False) -> None:
        system = self._repath_system_var.get().strip()
        new_path = self._repath_path_var.get().strip()
        if not system:
            self._flash_validation("Select a system before re-pathing.")
            return
        if not new_path:
            self._flash_validation(
                "Enter the new absolute path to the system's game folder."
            )
            return
        args = ["repath-system", system, "--rom-path", new_path]
        # The Apply button writes only when Apply changes is on, like every
        # other button; with it off it previews instead of changing the INIs.
        if apply and not self._global_apply_var.get():
            self._flash_status(
                "Apply changes is off, so this only previews the new game paths. "
                "Turn on Apply changes and click Apply again to write them."
            )
            apply = False
        if apply:
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _browse_repath_path(self) -> None:
        path = self.filedialog.askdirectory(title="Select new game folder for this system")
        if path:
            self._repath_path_var.set(str(Path(path)))

    def _refresh_migrate_manifests(self) -> None:
        """Populate the undo Combobox with manifests from the migrations dir."""
        from .config import CONFIG_DIR
        migrations_dir = CONFIG_DIR / "migrations"
        manifests = sorted(migrations_dir.glob("migrate-*.json"), key=numbered_path_key, reverse=True)
        names = ["latest"] + [p.name for p in manifests]
        self._migrate_undo_combo["values"] = names
        if not self._migrate_undo_var.get():
            self._migrate_undo_var.set("latest")

    def _on_games_system_change(self) -> None:
        """Shared system picker on the Games tab changed.

        Cascades to all four steps: clears the game-wheel table so stale
        entries from the previous system don't linger, and refreshes both
        the rename/clone and fix-exe game dropdowns for the new system.
        """
        self._gwm_on_system_change()
        self._refresh_rename_games()
        self._refresh_fixexe_games()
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

    def _build_games_tab(self, parent):  # noqa: PLR0915
        frame = self.ttk.Frame(parent, padding=12)

        # Every section on this page uses the sidebar's System picker.
        self._games_system_var = self.tk.StringVar()
        # Aliases so every existing handler reads the same StringVar without
        # needing individual changes — one picker drives all four steps.
        self._gwm_system_var = self._games_system_var
        self._rename_system_var = self._games_system_var
        self._fixexe_system_var = self._games_system_var
        self._systems_old_var = self._games_system_var

        self._sidebar_system_row(frame, self._games_system_var).pack(
            fill="x", pady=(0, 10),
        )

        # ── Step 1 — Manage the game wheel ───────────────────────────────────
        self._gwm_data: list[dict] = []
        self._gwm_loaded_system: str = ""
        self._gwm_dirty = False
        # Unsaved orders of other systems, put back when their system is picked again.
        self._gwm_drafts: dict[str, list[dict]] = {}
        # System the automatic load last tried, so a failing database is
        # reported once rather than on every visit to the page.
        self._gwm_autoload_system: str = ""

        gwm_lf = self.ttk.LabelFrame(
            frame, text="Manage the game wheel",
        )
        gwm_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            gwm_lf,
            text="The list loads when you open this page. Reorder with the buttons or Alt+Up/Down, then Save order. Remove game removes the database entry, not ROMs or media. The optional PCLauncher checkbox also removes its launcher INI.",
        ).pack(fill="x", padx=6, pady=(4, 2))

        gwm_load_row = self.ttk.Frame(gwm_lf)
        gwm_load_row.pack(fill="x", padx=6, pady=(0, 4))
        self._gwm_count_label = self.ttk.Label(
            gwm_load_row, text="", foreground=_FG_DIM,
        )
        self._gwm_count_label.pack(side="left")
        # Reload from disk, e.g. after another tool edited the database.
        reload_btn = self.ttk.Button(
            gwm_load_row, text="↻", width=3, command=self._gwm_load,
        )
        reload_btn.pack(side="left", padx=(8, 0))
        _attach_tooltip(
            reload_btn, "Reload the game list from the database, "
            "discarding unsaved order changes.", self.tk,
        )

        gwm_tree_frame = self.ttk.Frame(gwm_lf)
        gwm_tree_frame.pack(fill="both", expand=True, padx=6, pady=(0, 4))
        gwm_tree_frame.columnconfigure(0, weight=1)
        gwm_tree_frame.rowconfigure(0, weight=1)

        self._gwm_tree = self.ttk.Treeview(
            gwm_tree_frame,
            columns=("pos", "name", "desc"),
            show="headings",
            selectmode="browse",
            height=14,
        )
        self._gwm_tree.heading("pos",  text="#",             anchor="center")
        self._gwm_tree.heading("name", text="ROM Name",      anchor="w")
        self._gwm_tree.heading("desc", text="Display Title", anchor="w")
        self._gwm_tree.column("pos",  width=self._px(50),  stretch=False, anchor="center")
        self._gwm_tree.column("name", width=self._px(280), stretch=True,  anchor="w")
        self._gwm_tree.column("desc", width=self._px(320), stretch=True,  anchor="w")

        gwm_vsb = self._vertical_scrollbar(gwm_tree_frame, self._gwm_tree)
        self._gwm_tree.grid(row=0, column=0, sticky="nsew")
        gwm_vsb.grid(row=0, column=1, sticky="ns")
        self._gwm_tree.bind("<Alt-Up>",   lambda e: self._gwm_move_up() or "break")
        self._gwm_tree.bind("<Alt-Down>", lambda e: self._gwm_move_down() or "break")
        self._gwm_tree.bind("<<TreeviewSelect>>", lambda e: self._gwm_pick_game(), add=True)

        # Same toolbar layout as Systems → Main menu order: row edits,
        # then row actions on the left; Save order alone on the right.
        gwm_reorder_row = self.ttk.Frame(gwm_lf)
        gwm_reorder_row.pack(fill="x", padx=6, pady=(4, 2))
        self._gwm_goto_var = self._reorder_toolbar(
            gwm_reorder_row, self._gwm_move_up, self._gwm_move_down,
            self._gwm_move_to_pos, save=self._gwm_save_order,
        )
        self.ttk.Button(
            gwm_reorder_row, text="Remove game", command=self._gwm_remove,
        ).pack(side="left", padx=(14, 0))
        self._gwm_remove_pclauncher_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            gwm_reorder_row,
            text="Also remove PCLauncher INI (PC systems only)",
            variable=self._gwm_remove_pclauncher_var,
        ).pack(side="left", padx=(6, 0))

        # Whole-list reorders on their own row.
        gwm_sort_row = self.ttk.Frame(gwm_lf)
        gwm_sort_row.pack(fill="x", padx=6, pady=(2, 8))
        self.ttk.Button(
            gwm_sort_row, text="Sort A→Z (by title)",
            command=lambda: self._gwm_sort("description"),
        ).pack(side="left")
        self.ttk.Button(
            gwm_sort_row, text="Sort A→Z (by ROM name)",
            command=lambda: self._gwm_sort("name"),
        ).pack(side="left", padx=(4, 0))

        # ── Step 2 — Rename or clone a game ──────────────────────────────────
        rc_lf = self.ttk.LabelFrame(frame, text="Rename or clone a game")
        rc_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            rc_lf,
            text="Rename moves the ROM, database entry and media, and carries favorites and play statistics, with an undo manifest. Clone copies them under a new name.",
        ).pack(fill="x", padx=6, pady=(4, 2))

        rc_row = self.ttk.Frame(rc_lf)
        rc_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(rc_row, text="Game").pack(side="left")
        self._rename_game_var = self.tk.StringVar()
        self._rename_game_combo = self.ttk.Combobox(
            rc_row, textvariable=self._rename_game_var,
            state="readonly", width=34,
        )
        self._rename_game_combo.pack(side="left", padx=6)
        self._rename_game_combo.bind("<<ComboboxSelected>>", lambda _e: self._gwm_highlight(
            lambda name: name == self._rename_game_var.get()))
        self.ttk.Button(
            rc_row, text="↻", width=3,
            command=self._refresh_rename_games,
        ).pack(side="left")
        self.ttk.Label(rc_row, text="→ New name").pack(
            side="left", padx=(10, 0),
        )
        self._rename_to_var = self.tk.StringVar()
        self.ttk.Entry(
            rc_row, textvariable=self._rename_to_var, width=26,
        ).pack(side="left", padx=6, fill="x", expand=True)

        rc_btns = self.ttk.Frame(rc_lf)
        rc_btns.pack(anchor="w", padx=6, pady=(4, 8))
        self.ttk.Button(
            rc_btns, text="Rename game",
            command=lambda: self._run_rename_or_clone("rename"),
        ).pack(side="left")
        self.ttk.Button(
            rc_btns, text="Clone game",
            command=lambda: self._run_rename_or_clone("clone"),
        ).pack(side="left", padx=6)

        # ── Step 3 — Add new PC games / refresh ──────────────────────────────
        pc_lf = self.ttk.LabelFrame(
            frame, text="Add new PC games",
        )
        pc_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            pc_lf,
            text="For PC systems only: scan install folders and add missing games and PCLauncher INIs. No game is removed. For ROM-based systems, use Metadata & Media > Sync DB to ROMs.",
        ).pack(fill="x", padx=6, pady=(4, 2))

        self._responsive_label(
            pc_lf,
            text="Overwrite replaces the program in all existing PCLauncher INIs, after a backup. Their other settings stay. Leave it off to add missing entries only.",
        ).pack(fill="x", padx=6, pady=(4, 0))
        self._pc_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            pc_lf,
            text="Overwrite existing PCLauncher INIs",
            variable=self._pc_overwrite_var,
        ).pack(anchor="w", padx=6, pady=(2, 2))

        pc_btns = self.ttk.Frame(pc_lf)
        pc_btns.pack(anchor="w", padx=6, pady=(4, 8))
        self.ttk.Button(
            pc_btns, text="Scan and add new games",
            command=self._run_pc_rename,
        ).pack(side="left")

        # ── Step 4 — Fix a game's executable ─────────────────────────────────
        fixexe_lf = self.ttk.LabelFrame(
            frame, text="Fix a game that launches the wrong program",
        )
        fixexe_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            fixexe_lf,
            text="Select a game and scan its folder for launchers, ranked with executables first, then AHK scripts and batch files. Pick the correct file and apply the fix. Other PCLauncher settings are preserved. Works with any PCLauncher-backed system.",
        ).pack(fill="x", padx=6, pady=(4, 2))

        fixexe_game_row = self.ttk.Frame(fixexe_lf)
        fixexe_game_row.pack(fill="x", padx=6, pady=(0, 4))
        self.ttk.Label(fixexe_game_row, text="Game").pack(side="left")
        self._fixexe_game_var = self.tk.StringVar()
        self._fixexe_game_combo = self.ttk.Combobox(
            fixexe_game_row, textvariable=self._fixexe_game_var,
            state="readonly", width=36,
        )
        self._fixexe_game_combo.pack(side="left", padx=6)
        self._fixexe_game_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._fixexe_load_candidates(),
        )
        self._fixexe_game_combo.bind("<<ComboboxSelected>>", lambda _e: self._gwm_highlight(
            lambda name: self._folder_name(name) == self._folder_name(
                self._fixexe_game_var.get().replace(_NOT_IN_WHEEL_SUFFIX, ""))), add=True)
        self.ttk.Button(
            fixexe_game_row, text="↻", width=3,
            command=self._refresh_fixexe_games,
        ).pack(side="left")

        self.ttk.Label(
            fixexe_lf,
            text="Candidates in game folder and subfolders (ranked — real .exe files first):",
        ).pack(anchor="w", padx=6, pady=(4, 0))
        fixexe_lb_frame = self.ttk.Frame(fixexe_lf)
        fixexe_lb_frame.pack(fill="x", padx=6, pady=(2, 4))
        self._fixexe_listbox = self.tk.Listbox(
            fixexe_lb_frame, height=5, selectmode="single",
            activestyle="none",
        )
        fixexe_lb_vsb = self._vertical_scrollbar(fixexe_lb_frame, self._fixexe_listbox)
        self._fixexe_listbox.pack(side="left", fill="both", expand=True)
        fixexe_lb_vsb.pack(side="right", fill="y")
        self._fixexe_listbox.bind(
            "<<ListboxSelect>>", lambda _e: self._fixexe_on_select(),
        )

        fixexe_path_row = self.ttk.Frame(fixexe_lf)
        fixexe_path_row.pack(fill="x", padx=6, pady=(0, 4))
        self.ttk.Label(fixexe_path_row, text="Executable path:").pack(side="left")
        self._fixexe_path_var = self.tk.StringVar()
        self.ttk.Entry(
            fixexe_path_row, textvariable=self._fixexe_path_var, width=55,
        ).pack(side="left", padx=6, fill="x", expand=True)
        self.ttk.Button(
            fixexe_path_row, text="Browse",
            command=self._fixexe_browse,
        ).pack(side="left", padx=(0, 2))

        fixexe_btns = self.ttk.Frame(fixexe_lf)
        fixexe_btns.pack(anchor="w", padx=6, pady=(0, 8))
        self.ttk.Button(
            fixexe_btns, text="Apply fix",
            command=self._run_fixexe,
        ).pack(side="left")
        self.ttk.Label(
            fixexe_btns,
            text="Updates Application= and WorkingFolder= in the PCLauncher INI.",
            foreground=_FG_DIM,
        ).pack(side="left", padx=10)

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

    def _mm_refresh(self, *, discard: bool = False) -> None:
        """Re-read Main Menu.xml via :mod:`spindoctor.mainmenu`.

        Going through the shared module (rather than parsing the XML
        in-process) ensures the GUI sees the file the same way the CLI
        does — there's only one reader, so the GUI can't disagree with
        ``spindoctor mainmenu`` about whether a system is hidden, which
        previously corrupted Main Menu.xml on save.

        Unsaved moves and visibility changes are only thrown away after
        the user agrees, unless *discard* says the file was just replaced.
        """
        if getattr(self, "_mm_dirty", False) and not discard and not self.messagebox.askyesno(
            "Discard unsaved changes?",
            "The Main Menu table has changes that are not saved yet.\n\n"
            "Reload Main Menu.xml and lose them?",
        ):
            return
        self._mm_dirty = False
        xml_path = self._mm_xml_path()
        if xml_path is None:
            self._mm_data = []
            self._mm_repopulate_tree()
            self._append_output(
                "Main Menu: HyperSpin directory not configured — "
                "set it in the Setup tab first.\n"
            )
            self._flash_status("The main menu table is empty: set the HyperSpin folder in Setup first.",
                               revert_after_ms=None)
            return
        if not xml_path.exists():
            self._mm_data = []
            self._mm_repopulate_tree()
            self._append_output(f"Main Menu.xml not found: {xml_path}\n")
            self._flash_status(
                f"The main menu table is empty: there is no {xml_path}. Check the HyperSpin folder in Setup.",
                revert_after_ms=None)
            return
        try:
            from . import mainmenu as _mm_mod
            cfg = load_config()
            menu = _mm_mod.load_main_menu(cfg)
        except Exception as exc:  # noqa: BLE001 — surface every parse error
            # Reset to an empty Treeview so the user doesn't see stale
            # rows from the last successful load, then surface the error
            # via the Output pane + Logs tab + a status-bar flash (with a
            # bell so they actually notice) — no modal to click through.
            self._mm_data = []
            self._mm_repopulate_tree()
            self._append_output(
                f"Error reading Main Menu.xml: {exc}\n"
                f"  Path: {xml_path}\n"
            )
            self._report_action_error(
                "mainmenu refresh",
                "Main Menu.xml could not be parsed",
                f"Could not read Main Menu.xml:\n  {xml_path}\n\n"
                f"{exc}\n\n"
                "Common causes: the file is open in another editor, the "
                "XML is malformed (re-save it from HyperHQ if so), or the "
                "file was truncated mid-write. The Output pane has the "
                "raw error if you need to share it.",
            )
            return
        self._mm_data = [
            {"system": entry.system, "enabled": entry.enabled or "Yes"}
            for entry in menu.entries
        ]
        self._mm_loaded = [dict(row) for row in self._mm_data]
        self._mm_repopulate_tree()
        self._append_output(
            f"Main Menu loaded: {len(self._mm_data)} system(s) from {xml_path}\n"
        )

    def _mm_repopulate_tree(self) -> None:
        self._mm_tree.delete(*self._mm_tree.get_children())
        for i, entry in enumerate(self._mm_data, start=1):
            visible = "Yes" if entry["enabled"].strip().lower() != "no" else "No"
            tag = "hidden" if visible == "No" else ""
            self._mm_tree.insert(
                "", "end", iid=str(i),
                values=(i, entry["system"], visible),
                tags=(tag,),
            )

    def _mm_selected_index(self) -> int:
        """Return 0-based index of the selected row, or -1 if nothing selected."""
        sel = self._mm_tree.selection()
        if not sel:
            return -1
        values = self._mm_tree.item(sel[0], "values")
        return int(values[0]) - 1  # values[0] is 1-based position

    def _move_wheel_row(self, prefix: str, step=None) -> None:
        idx = getattr(self, f"_{prefix}_selected_index")()
        if idx < 0:
            noun = "row" if prefix == "mm" else "game"
            self._set_status(f"Select a {noun} in the table first.")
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
        else:
            target = idx + step
            if target < 0:
                self._set_status("Already at the top.")
                return
            if target >= len(data):
                self._set_status("Already at the bottom.")
                return
        if target == idx:
            return
        data.insert(target, data.pop(idx))
        setattr(self, f"_{prefix}_dirty", True)
        tree = getattr(self, f"_{prefix}_tree")
        # Row IIDs are positions, so only the rows between the two ends change.
        for pos in range(min(idx, target), max(idx, target) + 1):
            entry = data[pos]
            if prefix == "mm":
                visible = "Yes" if entry["enabled"].strip().lower() != "no" else "No"
                tree.item(
                    str(pos + 1), values=(pos + 1, entry["system"], visible),
                    tags=("hidden" if visible == "No" else "",),
                )
            else:
                tree.item(str(pos + 1), values=(pos + 1, entry["name"], entry["description"]))
        iid = str(target + 1)
        tree.selection_set(iid)
        tree.focus(iid)     # the arrow keys go on from here
        tree.see(iid)

    def _mm_move_up(self) -> None:
        self._move_wheel_row("mm", -1)

    def _mm_move_down(self) -> None:
        self._move_wheel_row("mm", 1)

    def _mm_move_to_pos(self) -> None:
        self._move_wheel_row("mm")

    def _mm_toggle_visible(self) -> None:
        idx = self._mm_selected_index()
        if idx < 0:
            self._set_status("Select a row in the table first.")
            return
        current = self._mm_data[idx]["enabled"].strip().lower()
        self._mm_data[idx]["enabled"] = "No" if current != "no" else "Yes"
        self._mm_dirty = True
        self._mm_repopulate_tree()
        iid = str(idx + 1)
        self._mm_tree.selection_set(iid)
        self._mm_tree.see(iid)

    def _mm_save_order(self) -> None:
        """Persist the table's current order + visibility via
        :func:`spindoctor.mainmenu.save_main_menu`.

        Single canonical writer (the one the CLI uses) handles backup,
        XML declaration, comments (kept until wheels move), and the legacy
        ``enabled``-attribute self-heal in
        :func:`spindoctor.database._update_game_element`. The GUI just
        composes the desired :class:`MainMenu` state and hands it off.
        """
        xml_path = self._mm_xml_path()
        if xml_path is None or not xml_path.exists():
            self._flash_validation(
                "Main Menu.xml not found. Refresh the tab after configuring "
                "HyperSpin directory in Setup."
            )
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
                "Turn on Apply changes and click Save order to commit."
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
            return
        # Two writers would each read, change and rewrite Main Menu.xml, and
        # the last one to finish would silently undo the other's changes.
        if self._refused_as_busy():
            return
        if not self.messagebox.askyesno(
            "Save Main Menu order",
            f"This will overwrite {xml_path.name} with the current table order "
            "and visibility settings.\n\n"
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
        if self._mm_data != shown:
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
                "HyperSpin directory is not configured — set it in the "
                "Setup tab first."
            )
            return
        self._restore_sidecar(
            xml_path,
            no_backups_hint=(
                f"No .YYYYMMDD_HHMMSS.bak sidecars exist next to "
                f"{xml_path.name}.\n\nSpinDoctor writes one before every "
                f"Save Order when config.backup_before_modify is on "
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

    def _run_mainmenu_sort(self) -> None:
        strategy = self._mainmenu_sort_var.get()
        args = ["mainmenu", "sort", strategy]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_mainmenu_action(self, sub: str) -> None:
        system = self._mainmenu_system_var.get().strip()
        if not system:
            self._flash_validation(
                "Select a system from the dropdown before clicking Add or Remove."
            )
            return
        what = f"Add '{system}' to" if sub == "add" else f"Remove '{system}' from"
        if self._global_apply_var.get() and not self.messagebox.askyesno(
            "Add to main menu?" if sub == "add" else "Remove from main menu?",
            f"{what} the main menu?\n\nThis writes Main Menu.xml right away."
            + (" A backup is made first." if load_config().backup_before_modify else ""),
        ):
            return
        self._run_cli("spindoctor", _with_names(
            ["mainmenu", sub], [system], ["--apply"] if self._global_apply_var.get() else []))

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

        # Shared system field — every command on this tab takes one.
        sys_row = self.ttk.Frame(frame)
        sys_row.pack(fill="x", pady=(0, 6))
        self._meta_system_var = self.tk.StringVar()
        self._meta_all_var = self.tk.BooleanVar(value=False)
        self._sidebar_system_row(
            sys_row, self._meta_system_var, all_var=self._meta_all_var,
        ).pack(side="left")
        self.ttk.Checkbutton(
            sys_row, text="All systems", variable=self._meta_all_var,
        ).pack(side="left", padx=6)

        # Multi-system selector — for cabinets with 20+ systems where
        # the user wants to refresh metadata for an arbitrary subset
        # (often "the 5 systems whose scraper data just got better"),
        # neither single-pick nor --all is right. The button opens a
        # multi-select Listbox; on OK the subset is stored and a
        # "Run fetch-meta on subset" button below chains a per-system
        # invocation. Empty subset = button hidden, normal single/all
        # behavior applies.
        # Restore the last-picked subset from config so cabinet owners
        # who refresh "the same 5 systems" don't re-check every launch.
        try:
            _persisted_subset = list(
                getattr(load_config(), "gui_meta_subset", []) or []
            )
        except Exception:  # noqa: BLE001
            _persisted_subset = []
        self._meta_subset: list[str] = _persisted_subset
        self.ttk.Button(
            sys_row, text="Pick subset",
            command=self._pick_meta_subset,
        ).pack(side="left", padx=(10, 6))
        self._meta_subset_label_var = self.tk.StringVar(
            value=(
                f"{len(self._meta_subset)} system(s) picked"
                if self._meta_subset else ""
            )
        )
        self.ttk.Label(
            sys_row, textvariable=self._meta_subset_label_var,
            foreground=_FG_DIM,
        ).pack(side="left")

        # ── Per-game & override (Optional) ───────────────────────────────────
        # Combined game selector + forced scraper IDs, placed before the step
        # buttons so it's clear this targets every operation below.
        gameovr_frame = self.ttk.LabelFrame(
            frame, text="Per-game & override (Optional)",
        )
        gameovr_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            gameovr_frame,
            text="Leave Game blank for all games. To force a match, paste a game ID or full URL from ScreenScraper or TheGamesDB.",
        ).pack(fill="x", padx=6, pady=(4, 2))

        # Game row — populated automatically when a system is selected.
        game_row = self.ttk.Frame(gameovr_frame)
        game_row.pack(fill="x", padx=6, pady=(2, 0))
        self.ttk.Label(game_row, text="Game (blank = all games)").pack(side="left")
        self._meta_game_var = self.tk.StringVar()
        self._meta_game_combo = self.ttk.Combobox(
            game_row, textvariable=self._meta_game_var,
            state="normal", width=40,
        )
        self._meta_game_combo.pack(side="left", padx=6)
        self.ttk.Button(
            game_row, text="✕",
            command=lambda: self._meta_game_var.set(""),
            width=2,
        ).pack(side="left")
        self._last_game_button(game_row, "_meta_game_combo").pack(side="left", padx=(6, 0))
        # Populate game list when the system selection changes.
        self._meta_system_var.trace_add(
            "write", lambda *_: self._populate_meta_game_list()
        )

        # Override ID fields.
        gameovr_form = self.ttk.Frame(gameovr_frame)
        gameovr_form.pack(fill="x", padx=6, pady=(6, 2))
        self.ttk.Label(gameovr_form, text="ScreenScraper ID").grid(
            row=0, column=0, sticky="w", padx=(0, 6), pady=2,
        )
        self._gameovr_ss_id_var = self.tk.StringVar()
        self.ttk.Entry(
            gameovr_form, textvariable=self._gameovr_ss_id_var, width=18,
        ).grid(row=0, column=1, sticky="w", pady=2)
        self.ttk.Label(gameovr_form, text="TheGamesDB ID").grid(
            row=0, column=2, sticky="w", padx=(16, 6), pady=2,
        )
        self._gameovr_tgdb_id_var = self.tk.StringVar()
        self.ttk.Entry(
            gameovr_form, textvariable=self._gameovr_tgdb_id_var, width=18,
        ).grid(row=0, column=3, sticky="w", pady=2)
        self.ttk.Label(gameovr_form, text="Steam App ID").grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=2,
        )
        self._gameovr_steam_id_var = self.tk.StringVar()
        self.ttk.Entry(
            gameovr_form, textvariable=self._gameovr_steam_id_var, width=40,
        ).grid(row=1, column=1, columnspan=3, sticky="w", pady=2)
        self.ttk.Label(
            gameovr_form,
            text="← bare ID or full store URL",
            foreground=_FG_DIMMER,
        ).grid(row=1, column=4, sticky="w", padx=(6, 0), pady=2)

        # System changes also fire this trace because _populate_meta_game_list
        # calls _meta_game_var.set(""), which counts as a write.
        self._meta_game_var.trace_add("write", lambda *_: self._show_saved_ids())

        gameovr_btns = self.ttk.Frame(gameovr_frame)
        gameovr_btns.pack(anchor="w", padx=6, pady=(4, 2))
        self.ttk.Button(
            gameovr_btns, text="Load current override",
            command=self._load_game_override,
        ).pack(side="left")
        self.ttk.Button(
            gameovr_btns, text="Save override",
            command=self._save_game_override,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            gameovr_btns, text="Clear override",
            command=self._clear_game_override,
        ).pack(side="left")

        # ── Steam media panel ─────────────────────────────────────────────────
        # One-off per-game tool: paste a Steam store URL or App ID, scan for
        # available media, pick which video / screenshot / artwork to download.
        # Only useful for PC/Steam games that SS/TGDB don't cover well.
        steam_sep = self.ttk.Separator(gameovr_frame, orient="horizontal")
        steam_sep.pack(fill="x", padx=6, pady=(8, 0))

        steam_hdr = self.ttk.Frame(gameovr_frame)
        steam_hdr.pack(fill="x", padx=6, pady=(6, 2))
        self.ttk.Label(
            steam_hdr,
            text="Steam media  (optional, PC games only)",
            font=("", 0, "bold"),
        ).pack(side="left")
        self.ttk.Label(
            steam_hdr,
            text="— click Find to look up the App ID, or paste a URL and click Scan",
            foreground=_FG_DIM,
        ).pack(side="left", padx=(6, 0))

        steam_url_row = self.ttk.Frame(gameovr_frame)
        steam_url_row.pack(fill="x", padx=6, pady=(2, 4))
        self.ttk.Label(steam_url_row, text="Steam URL / App ID").pack(side="left")
        self._steam_url_var = self.tk.StringVar()
        self.ttk.Entry(
            steam_url_row, textvariable=self._steam_url_var, width=52,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            steam_url_row, text="Find",
            command=self._find_steam_app,
        ).pack(side="left", padx=(0, 4))
        self.ttk.Button(
            steam_url_row, text="Scan",
            command=self._scan_steam,
        ).pack(side="left")
        self._steam_store_btn = self.ttk.Button(
            steam_url_row, text="Store page",
            state="disabled",
            command=lambda: self._open_url(self._steam_source_url),
        )
        self._steam_store_btn.pack(side="left", padx=(4, 0))

        # Per-type candidate pickers (populated by _scan_steam).
        steam_pick_frame = self.ttk.Frame(gameovr_frame)
        steam_pick_frame.pack(fill="x", padx=6, pady=(0, 4))
        self._steam_cands: dict[str, list] = {}  # filled by _scan_steam
        # (system, game, App ID) the candidates are for; the fields above can
        # say something else by the time they are applied.
        self._steam_target: Optional[tuple[str, str, str]] = None
        self._steam_request: Optional[object] = None
        self._steam_pick_vars: dict[str, "tk.StringVar"] = {}  # noqa: F821 - string annotation, runtime is self.tk
        self._steam_pick_combos: dict[str, "ttk.Combobox"] = {}  # noqa: F821 - string annotation, runtime is self.ttk
        self._steam_preview_btns: dict[str, "ttk.Button"] = {}  # noqa: F821 - string annotation, runtime is self.ttk
        self._steam_source_url: str = ""  # Steam store page URL, set by _on_steam_scan_done

        _picker_layout = [
            ("video",      "Video",      0, 0),
            ("snap",       "Screenshot", 0, 1),
            ("background", "Background", 1, 0),
            ("artwork",    "Artwork",    2, 0),
            ("wheel",      "Wheel",      2, 1),
        ]
        _cb_widths = {"video": 60}
        for mt, lbl_text, row, col in _picker_layout:
            self.ttk.Label(steam_pick_frame, text=lbl_text).grid(
                row=row, column=col * 3, sticky="w",
                padx=(0 if col == 0 else 12, 4), pady=(0 if row == 0 else 4, 0),
            )
            var = self.tk.StringVar(value="— scan first —")
            cb = self.ttk.Combobox(
                steam_pick_frame, textvariable=var,
                state="disabled", width=_cb_widths.get(mt, 30),
            )
            cb.grid(row=row, column=col * 3 + 1, sticky="w",
                    padx=(0, 0), pady=(0 if row == 0 else 4, 0))
            self._steam_pick_vars[mt] = var
            self._steam_pick_combos[mt] = cb
            preview_btn = self.ttk.Button(
                steam_pick_frame, text="View",
                state="disabled",
                command=lambda m=mt: self._preview_steam_candidate(m),
            )
            preview_btn.grid(row=row, column=col * 3 + 2, sticky="w",
                             padx=(4, 0), pady=(0 if row == 0 else 4, 0))
            self._steam_preview_btns[mt] = preview_btn

        self._steam_overwrite_var = self.tk.BooleanVar(value=False)
        self._steam_quality_var = self.tk.StringVar(value="Best (1080p)")
        self._steam_quality_var.trace_add("write", self._on_steam_quality_changed)
        steam_apply_row = self.ttk.Frame(gameovr_frame)
        steam_apply_row.pack(anchor="w", padx=6, pady=(2, 8))
        self.ttk.Button(
            steam_apply_row, text="Apply selected",
            command=self._apply_steam_selection,
        ).pack(side="left")
        self.ttk.Checkbutton(
            steam_apply_row, text="Overwrite existing",
            variable=self._steam_overwrite_var,
        ).pack(side="left", padx=10)
        self.ttk.Label(steam_apply_row, text="Quality:").pack(side="left", padx=(10, 2))
        self.ttk.Combobox(
            steam_apply_row, textvariable=self._steam_quality_var,
            values=["Best (1080p)", "720p", "480p", "360p"],
            state="readonly", width=12,
        ).pack(side="left")

        # ── Step 1 — Full metadata refresh ───────────────────────────────────
        full_frame = self.ttk.LabelFrame(
            frame, text="Full metadata refresh",
        )
        full_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            full_frame,
            text="Adds new ROMs to the database, then downloads game info and media. Stops on the first error; use the sections below to run one step.",
        ).pack(fill="x", padx=6, pady=(4, 2))
        full_chain_row = self.ttk.Frame(full_frame)
        full_chain_row.pack(anchor="w", padx=6, pady=(2, 6))
        self.ttk.Button(
            full_chain_row, text="Run full metadata refresh",
            command=self._run_full_metadata_refresh,
        ).pack(side="left")
        self.ttk.Label(
            full_chain_row,
            text="  — database sync + game info + media in one click",
            foreground=_FG_DIM,
        ).pack(side="left")

        # ── Step 2 — Fetch metadata ──────────────────────────────────────────
        meta_frame = self.ttk.LabelFrame(frame, text="Fetch metadata")
        meta_frame.pack(fill="x", pady=(4, 4))
        # Defaults to True: the GUI cannot drive an interactive `input()`
        # prompt, so the alternative used to be a frozen subprocess. The
        # unchecked path now passes --skip-ambiguous instead so ambiguous
        # matches are logged and surfaced in the next audit pass rather
        # than hanging the GUI. Hydrated from config so the user's last
        # choice persists across launches.
        try:
            _meta_cfg = load_config()
            _ab_default = bool(getattr(_meta_cfg, "gui_meta_auto_best", True))
        except Exception:  # noqa: BLE001
            _ab_default = True
        self._meta_auto_best_var = self.tk.BooleanVar(value=_ab_default)
        self._meta_auto_best_var.trace_add(
            "write", lambda *_a: self._persist_meta_pref(
                "gui_meta_auto_best", self._meta_auto_best_var.get(),
            ),
        )
        _meta_ab = self.ttk.Checkbutton(
            meta_frame, text="Auto-pick best match for ambiguous results",
            variable=self._meta_auto_best_var,
        )
        _meta_ab.pack(anchor="w", padx=6, pady=2)
        _attach_tooltip(
            _meta_ab,
            "When the scraper returns multiple candidates, pick the "
            "highest-confidence one automatically. Fast for big "
            "libraries; risks the occasional wrong match — review the "
            "audit afterward. A best match that looks too different (less "
            "than 60% alike) is left out and listed, unless ScreenScraper "
            "has the game under the same file name. Uncheck to leave out "
            "every game without a sure match: the output lists each one with "
            "its closest matches and their IDs. To use one, paste its ID at the "
            "top of this page, save it, and run this again. "
            "This and the threshold below also decide which game media is "
            "downloaded for.",
            self.tk,
        )
        # This and Bypass cache are for one run: kept on after a restart, they
        # replaced edited values and used up the day's lookups unnoticed.
        self._meta_all_games_var = self.tk.BooleanVar(value=False)
        _meta_ag = self.ttk.Checkbutton(
            meta_frame,
            text="Re-scrape already-complete entries too",
            variable=self._meta_all_games_var,
        )
        _meta_ag.pack(anchor="w", padx=6, pady=2)
        _attach_tooltip(
            _meta_ag,
            "By default only the empty fields of games are filled in. Check "
            "this to re-scrape every game, overwriting existing metadata "
            "(useful when scraper data improves). Off again after a restart.",
            self.tk,
        )
        self._meta_no_cache_var = self.tk.BooleanVar(value=False)
        _meta_nc = self.ttk.Checkbutton(
            meta_frame,
            text="Bypass cache — hit the scraper API fresh for every game",
            variable=self._meta_no_cache_var,
        )
        _meta_nc.pack(anchor="w", padx=6, pady=2)
        _attach_tooltip(
            _meta_nc,
            "Bypass the local metadata cache for this run. Slower and "
            "uses more API quota; use when you suspect the cache holds "
            "stale data from a scraper outage. The new answers are saved, so "
            "later runs use them. Off again after a restart.",
            self.tk,
        )
        # Source + threshold inputs sit in their own row so the
        # checkbox column above doesn't get visually crowded.
        meta_opts_row = self.ttk.Frame(meta_frame)
        meta_opts_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(meta_opts_row, text="Source").pack(side="left")
        self._meta_source_var = self._source_var()
        self.ttk.Combobox(
            meta_opts_row, textvariable=self._meta_source_var,
            values=list(_SOURCE_CHOICES),
            state="readonly", width=24,
        ).pack(side="left", padx=6)
        self.ttk.Label(meta_opts_row, text="Threshold").pack(
            side="left", padx=(10, 0),
        )
        self._meta_threshold_var = self.tk.StringVar(value="")
        self.ttk.Entry(
            meta_opts_row, textvariable=self._meta_threshold_var, width=6,
        ).pack(side="left", padx=6)
        self.ttk.Label(
            meta_opts_row,
            text="(0.0–1.0, blank = config default)",
            foreground=_FG_DIMMER,
        ).pack(side="left")
        meta_run_row = self.ttk.Frame(meta_frame)
        meta_run_row.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            meta_run_row, text="Download game info",
            command=self._run_fetch_meta,
        ).pack(side="left")
        self.ttk.Button(
            meta_run_row, text="Download for selected systems",
            command=self._run_fetch_meta_subset,
        ).pack(side="left", padx=6)

        # ── fetch-media ──────────────────────────────────────────────────────
        media_frame = self.ttk.LabelFrame(frame, text="Fetch media")
        media_frame.pack(fill="x", pady=(4, 4))
        self.ttk.Label(
            media_frame,
            text="Media types to fetch (check none to fetch all of them, and artwork):",
            foreground=_FG_DIM,
        ).pack(anchor="w", padx=6, pady=(4, 2))
        types_grid = self.ttk.Frame(media_frame)
        types_grid.pack(anchor="w", padx=6, pady=(0, 2))
        _MEDIA_TYPES = [
            "wheel", "background", "snap", "video",
            "trailer", "title", "theme", "fade", "sound",
        ]
        _MEDIA_DEFAULTS = {"wheel", "background"}
        self._meta_type_vars: dict[str, "tk_mod.BooleanVar"] = {}  # noqa: F821 - string annotation, runtime is self.tk.BooleanVar
        for col, mtype in enumerate(_MEDIA_TYPES):
            var = self.tk.BooleanVar(value=(mtype in _MEDIA_DEFAULTS))
            self._meta_type_vars[mtype] = var
            self.ttk.Checkbutton(
                types_grid, text=mtype, variable=var,
            ).grid(row=0, column=col, sticky="w", padx=(0, 8))
        media_opts_row = self.ttk.Frame(media_frame)
        media_opts_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(media_opts_row, text="Source").pack(side="left")
        self._media_source_var = self._source_var()
        self.ttk.Combobox(
            media_opts_row, textvariable=self._media_source_var,
            values=list(_SOURCE_CHOICES),
            state="readonly", width=24,
        ).pack(side="left", padx=6)
        self._meta_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            media_frame, text="Overwrite existing files",
            variable=self._meta_overwrite_var,
        ).pack(anchor="w", padx=6, pady=2)
        self.ttk.Button(
            media_frame, text="Download media files",
            command=self._run_fetch_media,
        ).pack(anchor="w", padx=6, pady=(4, 6))

        # ── media-scan ───────────────────────────────────────────────────────
        scan_frame = self.ttk.LabelFrame(frame, text="Scan a local media folder")
        scan_frame.pack(fill="x", pady=(4, 4))
        scan_row = self.ttk.Frame(scan_frame)
        scan_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(scan_row, text="Source folder").pack(side="left")
        self._meta_scan_dir_var = self.tk.StringVar()
        self.ttk.Entry(
            scan_row, textvariable=self._meta_scan_dir_var,
        ).pack(side="left", fill="x", expand=True, padx=6)
        self.ttk.Button(
            scan_row, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._meta_scan_dir_var, "Pick media folder to scan",
            ),
        ).pack(side="left")
        self.ttk.Label(scan_row, text="Action").pack(side="left", padx=(10, 0))
        self._meta_scan_action_var = self.tk.StringVar(value="copy")
        self.ttk.Combobox(
            scan_row, textvariable=self._meta_scan_action_var,
            values=["copy", "move", "link"],
            state="readonly", width=8,
        ).pack(side="left", padx=4)
        self._meta_scan_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            scan_frame,
            text="Overwrite existing files",
            variable=self._meta_scan_overwrite_var,
        ).pack(anchor="w", padx=6, pady=2)
        self.ttk.Button(
            scan_frame, text="Import local media",
            command=self._run_media_scan,
        ).pack(anchor="w", padx=6, pady=(4, 6))

        # ── update-db ────────────────────────────────────────────────────────
        db_frame = self.ttk.LabelFrame(frame, text="Sync database to ROMs")
        db_frame.pack(fill="x", pady=(4, 4))
        self._meta_remove_orphans_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            db_frame, text="Remove database entries that have no matching ROM",
            variable=self._meta_remove_orphans_var,
        ).pack(anchor="w", padx=6, pady=2)
        self._meta_strip_variant_var = self.tk.BooleanVar(
            value=bool(load_config().strip_variant_tags_in_display_name))
        self.ttk.Checkbutton(
            db_frame, text="Strip region/version tags from display names",
            variable=self._meta_strip_variant_var,
        ).pack(anchor="w", padx=6, pady=2)
        self._generate_overwrite_global_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            db_frame,
            text="Overwrite RocketLauncher global emulator config",
            variable=self._generate_overwrite_global_var,
        ).pack(anchor="w", padx=6, pady=2)
        btn_row = self.ttk.Frame(db_frame)
        btn_row.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            btn_row, text="Sync database to ROMs",
            command=self._run_update_db,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Update RocketLauncher INIs",
            command=self._run_rl_ini_update,
        ).pack(side="left", padx=6)
        self._sidecar_meta_restore_db_from_backup_btn = self.ttk.Button(
            btn_row, text="Restore DB backup",
            command=self._meta_restore_db_from_backup,
        )
        self._sidecar_meta_restore_db_from_backup_btn.pack(side="left", padx=(18, 0))
        self._sidecar_restore_buttons = getattr(self, "_sidecar_restore_buttons", [])
        self._sidecar_restore_buttons.append(self._sidecar_meta_restore_db_from_backup_btn)
        self._sidecar_meta_restore_rl_ini_from_backup_btn = self.ttk.Button(
            btn_row, text="Restore RL INI backup",
            command=self._meta_restore_rl_ini_from_backup,
        )
        self._sidecar_meta_restore_rl_ini_from_backup_btn.pack(side="left", padx=6)
        self._sidecar_restore_buttons = getattr(self, "_sidecar_restore_buttons", [])
        self._sidecar_restore_buttons.append(self._sidecar_meta_restore_rl_ini_from_backup_btn)

        # ── batch-edit ───────────────────────────────────────────────────────
        # Minimal exposure of the batch-edit CLI command — one filter,
        # one set clause, optional CSV report path. Power users with
        # multiple filters / sets can still drop into Custom Command.
        be_frame = self.ttk.LabelFrame(frame, text="Batch edit metadata")
        be_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            be_frame,
            text="Bulk-edit fields for the selected system, or for every one with All systems on. Examples: filter year=1980-1989 and set genre=Action; filter missing=rating and set rating=3. Leave Set blank to list the games that match, and nothing changes.",
        ).pack(fill="x", padx=6, pady=(4, 2))

        be_grid = self.ttk.Frame(be_frame)
        be_grid.pack(fill="x", padx=6, pady=(0, 4))
        self.ttk.Label(be_grid, text="Filter (e.g. genre=Action)").grid(
            row=0, column=0, sticky="w", pady=2
        )
        self._batch_edit_filter_var = self.tk.StringVar()
        self.ttk.Entry(
            be_grid, textvariable=self._batch_edit_filter_var, width=40,
        ).grid(row=0, column=1, sticky="ew", padx=6, pady=2)

        self.ttk.Label(be_grid, text="Set (e.g. rating=5)").grid(
            row=1, column=0, sticky="w", pady=2
        )
        self._batch_edit_set_var = self.tk.StringVar()
        self.ttk.Entry(
            be_grid, textvariable=self._batch_edit_set_var, width=40,
        ).grid(row=1, column=1, sticky="ew", padx=6, pady=2)

        self.ttk.Label(be_grid, text="Report CSV (optional path)").grid(
            row=2, column=0, sticky="w", pady=2
        )
        self._batch_edit_report_var = self.tk.StringVar()
        self.ttk.Entry(
            be_grid, textvariable=self._batch_edit_report_var, width=40,
        ).grid(row=2, column=1, sticky="ew", padx=6, pady=2)
        be_grid.columnconfigure(1, weight=1)

        self.ttk.Button(
            be_frame, text="Run bulk edit",
            command=self._run_batch_edit,
        ).pack(anchor="w", padx=6, pady=(2, 6))

        # ── media-add ────────────────────────────────────────────────────────
        # `media-add` registers ONE local file (wheel/snap/trailer/etc.)
        # for ONE game by copying it into the correct HyperSpin Media
        # folder. Common workflow: user grabs a trailer manually, or
        # repairs a missing wheel — they shouldn't have to drop to the
        # terminal for a one-shot media file.
        madd_frame = self.ttk.LabelFrame(frame, text="Add one local media file")
        madd_frame.pack(fill="x", pady=(4, 4))
        self._responsive_label(
            madd_frame,
            text="Copies one file into HyperSpin media. Turn on Apply changes to write; without it, you see what would happen. Move also removes the source.",
        ).pack(fill="x", padx=6, pady=(2, 4))

        madd_row1 = self.ttk.Frame(madd_frame)
        madd_row1.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(madd_row1, text="System").pack(side="left")
        self._madd_system_var = self.tk.StringVar()
        self._madd_system_combo = self.ttk.Combobox(
            madd_row1, textvariable=self._madd_system_var,
            state="readonly", width=22,
        )
        self._madd_system_combo.pack(side="left", padx=6)
        self._madd_system_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._refresh_madd_games(),
        )
        self.ttk.Label(madd_row1, text="Game").pack(side="left", padx=(8, 0))
        self._madd_game_var = self.tk.StringVar()
        self._madd_game_combo = self.ttk.Combobox(
            madd_row1, textvariable=self._madd_game_var,
            state="readonly", width=20,
        )
        self._madd_game_combo.pack(side="left", padx=6)
        self.ttk.Button(
            madd_row1, text="↻", width=3,
            command=self._refresh_madd_games,
        ).pack(side="left")
        self.ttk.Label(madd_row1, text="Type").pack(side="left", padx=(8, 0))
        self._madd_type_var = self.tk.StringVar(value="wheel")
        self.ttk.Combobox(
            madd_row1, textvariable=self._madd_type_var,
            values=["wheel", "background", "artwork", "title", "snap",
                    "fade", "video", "trailer", "sound", "theme"],
            state="readonly", width=10,
        ).pack(side="left", padx=6)

        madd_row2 = self.ttk.Frame(madd_frame)
        madd_row2.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(madd_row2, text="File").pack(side="left")
        self._madd_file_var = self.tk.StringVar()
        self.ttk.Entry(
            madd_row2, textvariable=self._madd_file_var,
        ).pack(side="left", fill="x", expand=True, padx=6)
        self.ttk.Button(
            madd_row2, text="Browse",
            command=self._browse_media_file,
        ).pack(side="left")

        madd_opts = self.ttk.Frame(madd_frame)
        madd_opts.pack(fill="x", padx=6, pady=2)
        self._madd_move_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            madd_opts, text="Move (remove source after copy)",
            variable=self._madd_move_var,
        ).pack(side="left")
        self._madd_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            madd_opts, text="Overwrite if target exists",
            variable=self._madd_overwrite_var,
        ).pack(side="left", padx=10)

        madd_btns = self.ttk.Frame(madd_frame)
        madd_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            madd_btns, text="Add media file",
            command=self._run_media_add,
        ).pack(side="left")

        # ── Fill theme zips ────────────────────────────────────────────────────
        fill_frame = self.ttk.LabelFrame(frame, text="Fill theme zips")
        fill_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            fill_frame,
            text="Install blank themes that play each video as large as the screen allows, in its own shape (sized for HyperSpin's [Resolution]). Fill missing game themes adds one per video; Fill console default theme provides the fallback. Existing themes are preserved. Turn on Apply changes to write.",
        ).pack(fill="x", padx=6, pady=(4, 4))
        fill_btns = self.ttk.Frame(fill_frame)
        fill_btns.pack(anchor="w", padx=6, pady=(0, 6))
        self.ttk.Button(
            fill_btns, text="Fill missing game themes",
            command=self._run_theme_fill,
        ).pack(side="left")
        self.ttk.Button(
            fill_btns, text="Fill console default theme",
            command=self._run_theme_default,
        ).pack(side="left", padx=(8, 0))

        return frame

    def _browse_media_file(self) -> None:
        path = self.filedialog.askopenfilename(
            title="Pick a media file",
            initialdir=str(Path.home()),
            filetypes=[("All files", "*.*")],
        )
        if path:
            self._madd_file_var.set(str(Path(path)))

    def _run_media_add(self) -> None:
        sys_ = self._madd_system_var.get().strip()
        game = self._madd_game_var.get().strip()
        path = self._madd_file_var.get().strip()
        if not (sys_ and game and path):
            self._flash_validation("Pick a system, select a game, and pick a file.")
            return
        if not Path(path).exists():
            self._flash_validation(f"File not found: {path}")
            return
        args = [
            "media-add",
            "--system", sys_,
            "--game", game,
            "--type", self._madd_type_var.get(),
            "--file", path,
        ]
        if self._madd_move_var.get():
            args.append("--move")
        if self._madd_overwrite_var.get():
            args.append("--overwrite")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _confirm_covers_more(self, action: str, sys_args: list[str]) -> bool:
        """Whether to go on with *action*, which can't be limited to one game.

        Asks when a game is picked and Apply changes is on.
        """
        game_args = self._meta_game_args()
        if not (game_args and self._global_apply_var.get()):
            return True
        scope = "every system" if sys_args == ["--all"] else f"all of {sys_args[1]}"
        return self.messagebox.askyesno(
            f"{action}?",
            f"{action} can't be limited to one game: it covers {scope}, "
            f"not only {game_args[1]}.\n\nContinue?",
        )

    def _run_theme_fill(self) -> None:
        sys_args = self._meta_system_args()
        if sys_args is None or not self._confirm_covers_more("Fill missing game themes", sys_args):
            return
        args = ["theme-fill"] + sys_args
        if self._global_verbose_var.get():
            args.append("--verbose")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_theme_default(self) -> None:
        sys_args = self._meta_system_args()
        if sys_args is None or not self._confirm_covers_more("Fill console default theme", sys_args):
            return
        args = ["theme-fill", "--default"] + sys_args
        if self._global_verbose_var.get():
            args.append("--verbose")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_batch_edit(self) -> None:
        sys_args = self._meta_system_args()
        if sys_args is None:
            return
        filter_clause = self._batch_edit_filter_var.get().strip()
        set_clause = self._batch_edit_set_var.get().strip()
        report = self._batch_edit_report_var.get().strip()
        if not filter_clause and not set_clause and not report:
            self._flash_validation(
                "Provide at least one of: filter clause, set clause, "
                "or report path."
            )
            return
        game_args = self._meta_game_args()
        applying = self._global_apply_var.get()
        if not self._one_game_fits(sys_args, game_args):
            return
        if applying and set_clause and sys_args == ["--all"]:
            which = f"every game that matches {filter_clause}" if filter_clause else "every game"
            if not self.messagebox.askyesno(
                "Edit games of every system?",
                f"All systems is on, so this sets {set_clause} for {which}, on "
                f"{self._systems_text(self._systems_to_scrape(load_config()))}.\n\nContinue?",
            ):
                return
        elif applying and set_clause and not filter_clause and not game_args:
            system = sys_args[1]
            try:
                count = f"all {len(load_database(system, load_config().databases_dir).games())} games"
            except (OSError, ValueError):   # the run says what is wrong with it
                count = "every game"
            if not self.messagebox.askyesno(
                "Edit every game?",
                f"The filter is empty, so this sets {set_clause} for {count} of {system}.\n\nContinue?",
            ):
                return
        args = ["batch-edit", *sys_args, *game_args]
        if filter_clause:
            args += ["--filter", filter_clause]
        if set_clause:
            args += ["--set", set_clause]
        if report:
            args += ["--report", report]
        if applying:
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _populate_meta_game_list(self) -> None:
        """Clear the previous system's game selection and refill suggestions."""
        self._fill_game_combo(
            self._meta_system_var.get().strip(),
            self._meta_game_combo, self._meta_game_var, select_first=False,
        )

    def _meta_system_args(self) -> Optional[list[str]]:
        """Return the `--system X` or `--all` argv tail, or None on error."""
        if self._meta_all_var.get():
            return ["--all"]
        system = self._meta_system_var.get().strip()
        if not system:
            self._flash_validation(
                "Pick a system in the sidebar or check All systems."
            )
            return None
        return ["--system", system]

    def _meta_game_args(self) -> list[str]:
        """Return `["--game", name]` if a single game is selected, else []."""
        game = self._meta_game_var.get().strip()
        return ["--game", game] if game else []

    def _gameovr_selection(self) -> Optional[tuple[str, str]]:
        """Return (system, game) from the shared header, or None + a warning.

        Per-game overrides need both — a blank Game means "all games",
        which doesn't make sense for a single-game ID override.
        """
        sys_ = self._meta_system_var.get().strip()
        game_ = self._meta_game_var.get().strip()
        if not sys_ or not game_:
            self._flash_validation(
                "Pick a System above and select a Game in the optional "
                "override box — a per-game override needs to know exactly "
                "which game."
            )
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
        """The game selection changed: empty the ID boxes and the Steam panel,
        so nothing of another game lingers, then show the IDs this one has."""
        self._gameovr_shown = {}
        self._fill_id_boxes({})
        self._clear_steam_media_panel()
        game = self._meta_game_var.get().strip()
        if not game or game not in [str(name) for name in self._meta_game_combo["values"]]:
            return      # none picked, or a name still being typed
        try:
            self._fill_id_boxes(self._saved_ids(self._meta_system_var.get().strip(), game))
        except Exception:  # noqa: BLE001 - "Load current override" says what is wrong
            pass

    def _load_game_override(self) -> None:
        """Populate the override form from the saved override for the
        System/Game currently selected in the optional override box."""
        selection = self._gameovr_selection()
        if selection is None:
            return
        sys_, game_ = selection
        try:
            current = self._saved_ids(sys_, game_)
        except Exception as exc:  # noqa: BLE001
            self._report_action_error("override load", "Could not load override", str(exc))
            return
        self._fill_id_boxes(current)
        if not current:
            self._set_status(
                f"No override saved for '{game_}' on {sys_} yet — fill the "
                "form and click Save."
            )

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
                "Nothing to save — fill in at least one of ScreenScraper ID "
                "/ TheGamesDB ID / Steam App ID first."
            )
            return
        self._run_override(args, "Saved", sys_, game_)

    def _clear_game_override(self) -> None:
        """Build a `config game-override clear` argv from the optional
        override box selection and run it."""
        selection = self._gameovr_selection()
        if selection is None:
            return
        sys_, game_ = selection
        self._run_override(["config", "game-override", "clear", sys_, game_], "Cleared", sys_, game_)
        self._gameovr_ss_id_var.set("")
        self._gameovr_tgdb_id_var.set("")
        self._gameovr_steam_id_var.set("")

    def _run_override(self, args: list[str], done: str, sys_: str, game_: str) -> None:
        note = " All systems is on, but an override is for one system." if self._meta_all_var.get() else ""

        def finished(rc: int) -> None:
            if rc != 0:
                return
            self._flash_status(f"{done} the override for {game_} on {sys_}.{note}")
            if (self._meta_system_var.get().strip(), self._meta_game_var.get().strip()) == (sys_, game_):
                try:
                    self._saved_ids(sys_, game_)
                except Exception:  # noqa: BLE001 - it was saved; only the next Save needs this
                    self._gameovr_shown = {}

        self._run_cli("spindoctor", args, on_complete=finished)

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
        if self._steam_overwrite_var.get():
            args.append("--overwrite")
        quality = self._steam_quality_var.get()
        if quality != "Best (1080p)":
            args += ["--hls-quality", quality.lower()]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _match_args(self) -> Optional[list[str]]:
        """How `fetch-meta` and `fetch-media` decide on an unsure match.

        Returns None if the threshold field fails validation (already shown).
        """
        # GUI can't satisfy an interactive `input()` prompt — the
        # subprocess would hang. Skip mode logs ambiguous matches
        # and surfaces them in the next audit instead.
        args = ["--auto-best" if self._meta_auto_best_var.get() else "--skip-ambiguous"]
        thresh = self._meta_threshold_var.get().strip()
        if thresh:
            try:
                t = float(thresh)
            except ValueError:
                self._flash_validation(
                    f"Threshold must be a number between 0.0 and 1.0; "
                    f"got {thresh!r}."
                )
                return None
            if not (0.0 <= t <= 1.0):
                self._flash_validation(
                    f"Threshold must be between 0.0 and 1.0; got {t}."
                )
                return None
            args += ["--threshold", str(t)]
        return args

    def _build_fetch_meta_args(self, sys_args: list[str]) -> Optional[list[str]]:
        """Compose the full `fetch-meta` argv given a system selector.

        Shared by the single-system Run button and the multi-system
        subset chainer so they always feed the same flags to the CLI.
        Returns None if the threshold field fails validation (caller
        renders the error and aborts).
        """
        match_args = self._match_args()
        if match_args is None:
            return None
        args = ["fetch-meta", *sys_args, *self._meta_game_args(), *match_args]
        if self._meta_all_games_var.get():
            args.append("--all-games")
        if self._meta_no_cache_var.get():
            args.append("--no-cache")
        source = self._meta_source_var.get().strip()
        source_cli = source.split()[0] if source else ""
        if source_cli:
            args += ["--source", source_cli]
        if self._global_apply_var.get():
            args.append("--apply")
        return args

    def _run_fetch_meta(self) -> None:
        sys_args = self._meta_system_args()
        if sys_args is None:
            return
        args = self._build_fetch_meta_args(sys_args)
        if args is None or not self._confirm_replacing("Download game info?", sys_args, args):
            return
        self._run_cli("spindoctor", args)

    def _run_fetch_meta_subset(self) -> None:
        """Chain `fetch-meta --system X` once per system in the picked subset.

        Aborts the chain on the first non-zero exit code — failing fast
        is friendlier than silently rolling through 20 systems while
        only the first one produced useful output.
        """
        if not self._meta_subset:
            self._flash_validation(
                "No subset picked — click 'Pick subset' first, then "
                "try again."
            )
            return
        # A subset saved by an earlier version can name merged wheels, which
        # have no games of their own: the run stopped at the first one.
        from ._wheels import systems_with_games

        subset = systems_with_games(load_config(), self._meta_subset)
        left_out = [name for name in self._meta_subset if name not in subset]
        if not subset:
            self._flash_validation(
                f"Nothing to download: none of the picked systems has games of its own ({', '.join(left_out)}).")
            return

        # Confirm before launching — chained fetch-meta on 20 systems
        # can take an hour, and the apply toggle is easy to miss.
        # Every step's command is settled here: changing Apply, or the
        # subset, while the chain runs must not change what it does.
        queue: list[tuple[str, list[str]]] = []
        for system in subset:
            args = self._build_fetch_meta_args(["--system", system])
            if args is None:
                return   # the threshold check already said why
            queue.append((system, args))
        n = total = len(queue)
        mode = "WRITING (--apply)" if "--apply" in queue[0][1] else "DRY RUN"
        if not self.messagebox.askyesno(
            "Run fetch-meta on subset?",
            f"Run fetch-meta on {n} system(s) sequentially, in "
            f"{mode} mode?\n\n"
            + "\n".join(f"  · {s}" for s in subset[:10])
            + (f"\n  (+{n - 10} more)" if n > 10 else "")
            + (f"\n\nLeft out, without games of their own: {', '.join(left_out)}." if left_out else "")
            + "".join(f"\n\n{text}." for option, text in self._REPLACING_OPTIONS if option in queue[0][1])
            + "\n\nThe chain stops on the first failure.",
        ):
            return

        def run_next(remaining: list[tuple[str, list[str]]], rc: int) -> None:
            if rc != 0:
                self._skip_rest_of_chain(rc)
                return
            if not remaining:
                self._append_output(
                    f"\nfetch-meta subset chain complete ({total} system(s)).\n"
                )
                self._set_status(
                    f"fetch-meta on {total} system(s) done."
                )
                return
            (head, args), *rest = remaining
            step_num = total - len(remaining) + 1
            self._set_status(f"Step {step_num}/{total}: {head}")
            self._run_cli(
                "spindoctor", args,
                on_complete=lambda code: run_next(rest, code),
            )

        run_next(queue, 0)

    @staticmethod
    def _systems_to_scrape(cfg) -> list[str]:
        """The systems ``fetch-meta --all`` covers."""
        from ._wheels import systems_with_games

        return systems_with_games(cfg, get_systems(cfg))

    def _pick_meta_subset(self) -> None:
        """Modal Listbox picker for the multi-system fetch-meta selector."""
        try:
            systems = self._systems_to_scrape(load_config())
        except Exception as exc:  # noqa: BLE001 - surface in dialog
            self._report_action_error("systems list", "Could not list systems", str(exc))
            return
        if not systems:
            self._flash_validation(
                "No systems found — configure the Setup tab first."
            )
            return

        win = self.tk.Toplevel(self.root)
        win.title("Pick systems for fetch-meta")
        win.transient(self.root)
        self._fit_geometry(win, 360, 520)
        try:
            win.grab_set()
        except Exception:  # noqa: BLE001
            pass

        self.ttk.Label(
            win, padding=(12, 8, 12, 4),
            text=(
                "Check the systems you want to refresh. The run chains "
                "them sequentially; on the first failure it stops so "
                "you can fix the cause before continuing."
            ),
            wraplength=self._px(320), justify="left",
        ).pack(anchor="w")

        lb_frame = self.ttk.Frame(win, padding=(12, 4))
        lb_frame.pack(fill="both", expand=True)
        lb = self.tk.Listbox(
            lb_frame, selectmode="extended", height=14,
            exportselection=False,
        )
        sb = self._vertical_scrollbar(lb_frame, lb)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for s in systems:
            lb.insert("end", s)
        # Pre-select whatever the user picked last time.
        for i, s in enumerate(systems):
            if s in self._meta_subset:
                lb.selection_set(i)

        btns = self.ttk.Frame(win, padding=(12, 4, 12, 12))
        btns.pack(fill="x")

        def _select_all() -> None:
            lb.selection_set(0, "end")

        def _clear_all() -> None:
            lb.selection_clear(0, "end")

        def _commit() -> None:
            picks = [lb.get(i) for i in lb.curselection()]
            self._meta_subset = picks
            if picks:
                self._meta_subset_label_var.set(
                    f"({len(picks)} picked)"
                )
            else:
                self._meta_subset_label_var.set("")
            # Persist so the same subset is pre-selected next launch.
            self._persist_meta_pref("gui_meta_subset", list(picks))
            win.destroy()

        self.ttk.Button(btns, text="Select all", command=_select_all).pack(
            side="left",
        )
        self.ttk.Button(btns, text="Clear", command=_clear_all).pack(
            side="left", padx=6,
        )
        self.ttk.Button(btns, text="Cancel", command=win.destroy).pack(
            side="right",
        )
        self.ttk.Button(btns, text="OK", command=_commit).pack(
            side="right", padx=6,
        )

    def _build_fetch_media_args(self, sys_args: list[str]) -> Optional[list[str]]:
        """Use the same media selection for standalone and chained refreshes.

        Returns None if the threshold field fails validation.
        """
        match_args = self._match_args()
        if match_args is None:
            return None
        args = ["fetch-media", *sys_args, *self._meta_game_args(), *match_args]
        selected_types = ",".join(
            t for t, v in self._meta_type_vars.items() if v.get()
        )
        if selected_types:
            args += ["--types", selected_types]
        source = self._media_source_var.get().strip()
        source_cli = source.split()[0] if source else ""
        if source_cli:
            args += ["--source", source_cli]
        if self._meta_overwrite_var.get():
            args.append("--overwrite")
        if self._global_verbose_var.get():
            args.append("--verbose")
        if self._global_apply_var.get():
            args.append("--apply")
        return args

    def _run_fetch_media(self) -> None:
        sys_args = self._meta_system_args()
        if sys_args is None:
            return
        args = self._build_fetch_media_args(sys_args)
        if args is None or not self._confirm_replacing("Download media files?", sys_args, args):
            return
        self._run_cli("spindoctor", args)

    def _run_media_scan(self) -> None:
        source = self._meta_scan_dir_var.get().strip()
        if not source:
            self._flash_validation("Pick the media folder to scan first.")
            return
        sys_args = self._meta_system_args()
        if sys_args is None:
            return
        if not self._confirm_covers_more("Import local media", sys_args):
            return
        args = ["media-scan", source, *sys_args, "--action", self._meta_scan_action_var.get()]
        if self._meta_scan_overwrite_var.get():
            args.append("--overwrite")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _build_update_db_args(self, sys_args: list[str]) -> list[str]:
        """Keep database synchronization within the selected game scope."""
        args = ["update-db", *sys_args, *self._meta_game_args()]
        if self._meta_remove_orphans_var.get():
            args.append("--remove-orphans")
        if self._meta_strip_variant_var.get():
            args.append("--strip-variant-tags")
        elif load_config().strip_variant_tags_in_display_name:
            args.append("--keep-variant-tags")      # the box says so, the setting doesn't
        if self._global_apply_var.get():
            args.append("--apply")
        return args

    def _run_update_db(self) -> None:
        sys_args = self._meta_system_args()
        if sys_args is None:
            return
        args = self._build_update_db_args(sys_args)
        self._run_cli("spindoctor", args)

    def _run_rl_ini_update(self) -> None:
        """The Metadata page's Update RocketLauncher INIs: the chosen system,
        or with All systems every one and the Main Menu's list."""
        sys_args = self._meta_system_args()
        if sys_args is None or not self._confirm_covers_more("Update RocketLauncher INIs", sys_args):
            return
        if sys_args != ["--all"]:
            self._run_generate_config([*sys_args, "--no-main-menu"])
        elif not self._global_apply_var.get() or self._meta_game_args() or self.messagebox.askyesno(
            "Update RocketLauncher INIs?",
            "All systems is on, so this updates the RocketLauncher settings of every system, and the "
            "list of wheels on the Main Menu.\n\nContinue?",
        ):
            self._run_generate_config()

    def _run_generate_config(self, scope: Iterable[str] = ()) -> None:
        args = ["generate-config", *scope]
        if getattr(self, "_generate_overwrite_global_var", None) and self._generate_overwrite_global_var.get():
            args.append("--overwrite-global")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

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
            note=f"All systems is on, but this is only for {sys_name}." if self._meta_all_var.get() else "",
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
                "RocketLauncher not configured — set rocketlauncher_dir in "
                "the Setup tab first."
            )
            return
        settings_dir = Path(cfg.rocketlauncher_dir) / "Settings"
        folder_ini = settings_dir / sys_name / "Emulators.ini"
        flat_ini = settings_dir / f"{sys_name}.ini"
        ini_path = folder_ini if folder_ini.exists() else flat_ini
        self._restore_sidecar(
            ini_path,
            note=f"All systems is on, but this is only for {sys_name}." if self._meta_all_var.get() else "",
        )

    # What the Metadata page's options do to what is there already.
    _REPLACING_OPTIONS = (
        ("--all-games", "Re-scrape already-complete entries too: replaces values that are filled in"),
        ("--overwrite", "Overwrite existing files: replaces the media that is there, and keeps no copy of it"),
        ("--remove-orphans", "Remove database entries that have no matching ROM"),
        ("--strip-variant-tags", "Strip region/version tags from display names of new entries"),
    )

    def _one_game_fits(self, sys_args: list[str], game_args: list[str]) -> bool:
        """False, and say why, when a game is picked while All systems is on."""
        if sys_args != ["--all"] or not game_args:
            return True
        self._flash_validation(
            f"All systems is on, but one game is picked ({game_args[1]}). Turn off All systems, or clear the game.")
        return False

    @staticmethod
    def _systems_text(systems: list[str]) -> str:
        return f"{len(systems)} system{'s' if len(systems) != 1 else ''}: {', '.join(systems[:10])}" + (
            f" (+{len(systems) - 10} more)" if len(systems) > 10 else "")

    def _confirm_replacing(self, title: str, sys_args: list[str], args: list[str],
                           *, always: bool = False) -> bool:
        """Ask before *args* writes with an option that replaces or removes
        something (or *always*), naming those options, set elsewhere on the
        page, and the systems it covers."""
        game_args = self._meta_game_args()
        if not self._one_game_fits(sys_args, game_args):
            return False
        options = [text for option, text in self._REPLACING_OPTIONS if option in args]
        if "--apply" not in args or not (options or always):
            return True
        if sys_args != ["--all"]:
            scope = f"{game_args[1]} on {sys_args[1]}" if game_args else f"every game of {sys_args[1]}"
        else:
            scope = self._systems_text(self._systems_to_scrape(load_config()))
        return self.messagebox.askyesno(
            title,
            f"Apply changes is on. This covers {scope}.\n\n" + (
                "These options are on:\n" + "\n".join(f"  · {o}" for o in options) if options
                else "It only adds what is missing: no option that replaces or removes is on.")
            + "\n\nContinue?",
        )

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

    def _run_full_metadata_refresh(self) -> None:
        """Chain update-db → fetch-meta → fetch-media, stopping on first error.

        The database comes first: both downloads look up what it lists.
        """
        sys_args = self._meta_system_args()
        if sys_args is None:
            return

        # Reuse the single-system Run path's builder so the chained
        # version honors --source, --threshold, and --no-cache too.
        # Earlier this composed a hand-rolled argv list that silently
        # dropped those flags — users who set them and clicked "Full
        # refresh" got a default-config run with no warning.
        fetch_meta_args = self._build_fetch_meta_args(sys_args)
        if fetch_meta_args is None:
            return

        fetch_media_args = self._build_fetch_media_args(sys_args)
        if fetch_media_args is None:
            return
        update_db_args = self._build_update_db_args(sys_args)
        if not self._confirm_replacing("Run full metadata refresh?", sys_args,
                                       [*fetch_meta_args, *fetch_media_args, *update_db_args], always=True):
            return

        step_defs: list[tuple[str, list[str]]] = [
            ("update-db",   update_db_args),
            ("fetch-meta",  fetch_meta_args),
            ("fetch-media", fetch_media_args),
        ]
        note = ""
        if "--apply" not in update_db_args:
            note = ("This preview leaves out games that are new: they are looked up once they are in the "
                    "database. To add them and download everything, turn on Apply changes.\n")
            if self._is_new_game(sys_args, self._meta_game_args()):
                del step_defs[1:]       # the downloads would only say that it isn't there
        total = len(step_defs)
        if not self._chain_start(total):
            return

        def run_next(remaining: list[tuple[str, list[str]]], rc: int) -> None:
            if rc != 0:
                self._skip_rest_of_chain(rc)
                return
            if not remaining:
                self._chain_end()
                self._append_output(f"\nFull metadata refresh complete.\n{note}")
                self._set_status("Full metadata refresh complete.")
                return
            step_num = total - len(remaining) + 1
            self._chain_advance(step_num)
            name, args = remaining[0]
            self._set_status(f"Step {step_num}/{total}: {name}")
            self._run_cli(
                "spindoctor", args,
                on_complete=lambda code: run_next(remaining[1:], code),
            )

        run_next(step_defs, 0)

    # ── Maintenance tab (formerly Curate) ─────────────────────────────────────

    def _build_maintenance_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 1 — Curate region/revision variants ─────────────────────────
        cur_frame = self.ttk.LabelFrame(frame, text="Remove duplicate region and revision variants")
        cur_frame.pack(fill="x", pady=(4, 4))

        cur_top = self.ttk.Frame(cur_frame)
        cur_top.pack(fill="x", padx=6, pady=2)
        self._curate_system_var = self.tk.StringVar()
        self._curate_all_var = self.tk.BooleanVar(value=False)
        self._sidebar_system_row(
            cur_top, self._curate_system_var, all_var=self._curate_all_var,
        ).pack(side="left")
        self.ttk.Checkbutton(
            cur_top, text="All systems", variable=self._curate_all_var,
        ).pack(side="left", padx=6)

        cur_regions_label = self.ttk.Frame(cur_frame)
        cur_regions_label.pack(fill="x", padx=6, pady=(4, 0))
        self.ttk.Label(
            cur_regions_label,
            text="Regions to prefer (none checked = use config default):",
        ).pack(side="left")
        cur_regions_grid = self.ttk.Frame(cur_frame)
        cur_regions_grid.pack(fill="x", padx=6, pady=(2, 2))
        _CURATE_REGIONS = [
            "USA", "World", "Europe", "Japan",
            "Korea", "Brazil", "Australia", "Spain",
            "France", "Germany", "Italy",
        ]
        # Restore the last-picked region set from config (non-destructive
        # preference). Empty list = no rows checked = fall back to
        # config.region_preferences at run time.
        try:
            _persisted_regions = set(
                getattr(load_config(), "gui_curate_regions", []) or []
            )
        except Exception:  # noqa: BLE001
            _persisted_regions = set()
        self._curate_region_vars: dict[str, "tk_mod.BooleanVar"] = {}  # noqa: F821
        for col, region in enumerate(_CURATE_REGIONS):
            var = self.tk.BooleanVar(value=region in _persisted_regions)
            self._curate_region_vars[region] = var
            var.trace_add(
                "write",
                lambda *_a: self._persist_meta_pref(
                    "gui_curate_regions",
                    [r for r, v in self._curate_region_vars.items() if v.get()],
                ),
            )
            self.ttk.Checkbutton(
                cur_regions_grid, text=region, variable=var,
            ).grid(row=0, column=col, sticky="w", padx=(0, 6))

        cur_opts = self.ttk.Frame(cur_frame)
        cur_opts.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(cur_opts, text="Prefer revision").pack(side="left")
        self._curate_revision_var = self.tk.StringVar(value="latest")
        self.ttk.Combobox(
            cur_opts, textvariable=self._curate_revision_var,
            values=["latest", "oldest"], state="readonly", width=8,
        ).pack(side="left", padx=4)

        cur_flags = self.ttk.Frame(cur_frame)
        cur_flags.pack(fill="x", padx=6, pady=2)
        self._curate_proto_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            cur_flags, text="Treat prototypes as candidates",
            variable=self._curate_proto_var,
        ).pack(side="left")
        self.ttk.Label(cur_flags, text="Action").pack(side="left", padx=(20, 0))
        self._curate_action_var = self.tk.StringVar(value="archive")
        _curate_action_combo = self.ttk.Combobox(
            cur_flags, textvariable=self._curate_action_var,
            values=["archive", "delete"], state="readonly", width=10,
        )
        _curate_action_combo.pack(side="left", padx=4)
        _attach_tooltip(
            _curate_action_combo,
            "archive (default, recommended): retired ROMs are moved to "
            "a _retired folder beside them, and 'Undo most recent curate' "
            "brings them back. "
            "delete: ROMs are permanently removed from disk with no "
            "undo path. Pick delete only when you've already curated "
            "the system once and confirmed the archive is correct.",
            self.tk,
        )
        self._responsive_label(
            cur_frame,
            text="Archive moves duplicates into the system's _retired folder, where Undo can bring them back. Delete permanently removes ROMs.",
        ).pack(fill="x", padx=6, pady=(0, 2))

        cur_btns = self.ttk.Frame(cur_frame)
        cur_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            cur_btns, text="Preview (interactive)",
            command=self._show_curate_preview,
        ).pack(side="left")
        self.ttk.Button(
            cur_btns, text="Archive or delete duplicates", command=self._run_curate,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            cur_btns, text="Undo most recent curate",
            command=self._run_curate_undo,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            cur_btns, text="List manifests",
            command=lambda: self._run_cli(
                "spindoctor", ["curate", "--list-manifests"],
            ),
        ).pack(side="left", padx=6)

        # ── cleanup ──────────────────────────────────────────────────────────
        cln_frame = self.ttk.LabelFrame(frame, text="Cache cleanup")
        cln_frame.pack(fill="x", pady=(4, 4))

        # Category checkboxes — safe ones pre-checked, unsafe unchecked.
        cln_cats_frame = self.ttk.Frame(cln_frame)
        cln_cats_frame.pack(fill="x", padx=6, pady=(4, 2))
        self._cleanup_cat_vars: dict[str, "tk.BooleanVar"] = {}  # noqa: F821
        safe_cats  = [(k, lbl) for k, lbl, s in _CLEANUP_CATEGORIES if s]
        unsafe_cats = [(k, lbl) for k, lbl, s in _CLEANUP_CATEGORIES if not s]
        cols = 3
        for i, (key, lbl) in enumerate(safe_cats):
            var = self.tk.BooleanVar(value=key not in _HAND_MADE_CATEGORIES)
            self._cleanup_cat_vars[key] = var
            self.ttk.Checkbutton(
                cln_cats_frame, text=lbl, variable=var,
            ).grid(row=i // cols, column=i % cols, sticky="w", padx=4, pady=1)

        unsafe_row = (len(safe_cats) + cols - 1) // cols
        self.ttk.Label(
            cln_cats_frame,
            text="Unsafe (removes undo/recovery options):",
            foreground=_FG_DIMMER,
        ).grid(row=unsafe_row, column=0, columnspan=cols, sticky="w",
               padx=4, pady=(6, 1))
        unsafe_row += 1
        for i, (key, lbl) in enumerate(unsafe_cats):
            var = self.tk.BooleanVar(value=False)
            self._cleanup_cat_vars[key] = var
            # ttk.Checkbutton has no `-foreground` constructor option;
            # the gray tint comes from the Unsafe.TCheckbutton style
            # configured in __init__.
            self.ttk.Checkbutton(
                cln_cats_frame, text=lbl, variable=var,
                style="Unsafe.TCheckbutton",
            ).grid(row=unsafe_row + i // cols, column=i % cols,
                   sticky="w", padx=4, pady=1)

        cln_opts = self.ttk.Frame(cln_frame)
        cln_opts.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(cln_opts, text="Older than (days, 0 = any age)").pack(
            side="left",
        )
        self._cleanup_older_var = self.tk.StringVar(value="30")
        self.ttk.Spinbox(
            cln_opts, from_=0, to=365, textvariable=self._cleanup_older_var,
            width=6,
        ).pack(side="left", padx=6)
        cln_reset_row = self.ttk.Frame(cln_frame)
        cln_reset_row.pack(anchor="w", padx=6, pady=(0, 2))
        self.ttk.Button(
            cln_reset_row, text="Reset to defaults",
            command=self._cleanup_reset_cats,
        ).pack(side="left")

        cln_btns = self.ttk.Frame(cln_frame)
        cln_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            cln_btns, text="Check cache status",
            command=lambda: self._run_cli("spindoctor", ["cleanup", "audit"]),
        ).pack(side="left")
        self.ttk.Button(
            cln_btns, text="Clean up caches",
            command=self._run_cleanup,
        ).pack(side="left", padx=6)

        # ── ignore ───────────────────────────────────────────────────────────
        ign_frame = self.ttk.LabelFrame(frame, text="Ignore list")
        ign_frame.pack(fill="x", pady=(4, 4))
        ign_top = self.ttk.Frame(ign_frame)
        ign_top.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(ign_top, text="System (blank = global)").pack(side="left")
        self._ignore_system_var = self.tk.StringVar()
        self._ignore_system_combo = self.ttk.Combobox(
            ign_top, textvariable=self._ignore_system_var,
            state="readonly", width=24,
        )
        self._ignore_system_combo.pack(side="left", padx=6)
        self._ignore_system_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._refresh_ignore_games(),
        )
        self.ttk.Label(ign_top, text="Game name").pack(side="left", padx=(10, 0))
        self._ignore_game_var = self.tk.StringVar()
        self._ignore_game_combo = self.ttk.Combobox(
            ign_top, textvariable=self._ignore_game_var,
            state="normal", width=30,
        )
        self._ignore_game_combo.pack(side="left", padx=6)
        self.ttk.Button(
            ign_top, text="↻", width=3,
            command=self._refresh_ignore_games,
        ).pack(side="left")

        ign_btns = self.ttk.Frame(ign_frame)
        ign_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            ign_btns, text="Add to ignore",
            command=lambda: self._run_ignore("add"),
        ).pack(side="left")
        self.ttk.Button(
            ign_btns, text="Remove from ignore",
            command=lambda: self._run_ignore("remove"),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            ign_btns, text="List entries",
            command=self._run_ignore_list,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            ign_btns, text="View / un-ignore",
            command=self._show_ignore_viewer,
        ).pack(side="left", padx=6)

        # ── match cache ──────────────────────────────────────────────────────
        # Cached scraper-match decisions live in ~/.spindoctor/match_cache/.
        # After fetch-meta the user's pick for each game is remembered so
        # re-running fetch-meta doesn't re-prompt. List shows the cache;
        # Clear wipes it so games get re-evaluated (e.g. after scraper
        # data improves). Doctor already prunes stale cache entries;
        # this surface is for deliberate full resets.
        match_frame = self.ttk.LabelFrame(frame, text="Metadata-match cache")
        match_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            match_frame,
            text="Clear saved scraper matches for one system or all systems to choose fresh results. Health Check repair already removes stale entries.",
        ).pack(fill="x", padx=6, pady=(2, 4))

        match_row = self.ttk.Frame(match_frame)
        match_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(match_row, text="System (blank = all)").pack(side="left")
        self._match_system_var = self.tk.StringVar()
        self._match_system_combo = self.ttk.Combobox(
            match_row, textvariable=self._match_system_var,
            state="readonly", width=24,
        )
        self._match_system_combo.pack(side="left", padx=6)

        match_btns = self.ttk.Frame(match_frame)
        match_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            match_btns, text="List cached matches",
            command=self._match_list,
        ).pack(side="left")
        self.ttk.Button(
            match_btns, text="Clear cache",
            command=self._match_clear,
        ).pack(side="left", padx=6)

        return frame

    def _refresh_fixexe_games(self) -> None:
        """List the selected system's game folders, read off the Tk thread."""
        combo = getattr(self, "_fixexe_game_combo", None)
        if combo is None:
            return
        system = self._fixexe_system_var.get().strip()
        # Nothing of the last system stays pickable while this one is read.
        combo["values"] = []
        self._fixexe_game_var.set("")
        self._fixexe_clear_candidates()
        # Strip badge on user selection (one-time binding per combo lifetime).
        if not getattr(combo, "_game_badge_bound", False):
            combo._game_badge_bound = True  # type: ignore[attr-defined]
            def _strip_game_badge(event, _v=self._fixexe_game_var):
                val = _v.get()
                if val.endswith(_NOT_IN_WHEEL_SUFFIX):
                    _v.set(val[:-len(_NOT_IN_WHEEL_SUFFIX)])
            combo.bind("<<ComboboxSelected>>", _strip_game_badge, add=True)
        if not system:
            return

        def show(found) -> None:
            games, listed = found
            combo["values"] = self._pc_game_labels(games, listed)
            # Keep the var clean so all three _fixexe_game_var.get() call sites
            # receive the raw game name without the badge.
            self._fixexe_game_var.set(games[0] if games else "")
            if games:
                self._fixexe_load_candidates()
            self._gwm_pick_game()

        self._fixexe_look(lambda: self._scan_fixexe_games(system), show)

    @staticmethod
    def _pc_game_labels(games, listed) -> "list[str]":
        return [g if g.lower() in listed else g + _NOT_IN_WHEEL_SUFFIX for g in games]

    def _show_pc_games(self, games, listed) -> None:
        """Fill the PC game picker again, keeping the picked game while it exists."""
        combo = self._fixexe_game_combo
        labels = self._pc_game_labels(games, listed)
        if [str(label) for label in combo["values"]] == labels:
            return
        combo["values"] = labels
        if self._fixexe_game_var.get() not in games:
            self._fixexe_game_var.set("")
            self._fixexe_clear_candidates()

    def _fixexe_look(self, work, show) -> None:
        """Run *work* off the Tk thread and *show* its result, unless another
        system or game has been picked by then."""
        look = self._fixexe_looking = object()

        def done(found) -> None:
            if self._fixexe_looking is look:
                self._fixexe_looking = None
                show(found)

        def failed(_exc) -> None:
            if self._fixexe_looking is look:
                self._fixexe_looking = None

        self._run_background(work, done, failed)

    @staticmethod
    def _scan_fixexe_games(system: str) -> "tuple[list[str], set[str]]":
        """*system*'s game folders and the other games PCLauncher starts, and the
        games in its database (lower case)."""
        # Scan the ROM directory so games that exist on disk but are not yet
        # in the HyperSpin XML (e.g. newly installed GOG titles) still appear.
        try:
            cfg = load_config()
            system_dir = Path(cfg.roms_dir) / system
            if not system_dir.exists():
                # Try a case-insensitive match in case the ROM folder name
                # differs in case from the selected system name.
                roms_root = Path(cfg.roms_dir)
                system_dir = next(
                    (p for p in roms_root.iterdir()
                     if p.is_dir() and p.name.lower() == system.lower()),
                    system_dir,
                )
            games = sorted(
                p.name for p in system_dir.iterdir() if p.is_dir()
            ) if system_dir.exists() else []
        except Exception:  # noqa: BLE001
            return [], set()
        try:
            setup = PcSetup(system, cfg)
            may_start_programs = setup.uses_pclauncher("") or bool(setup.overrides)
        except Exception:  # noqa: BLE001 - no RocketLauncher settings to go by
            setup, may_start_programs = None, False

        # The picker badges any game folder that has no matching entry in the
        # system's HyperSpin XML.  Other game pickers read from the XML directly
        # so all their entries are already in the database — only this picker
        # needs the annotation.
        listed: set[str] = set()
        if games or may_start_programs:
            try:
                names = list(load_database(system, cfg.databases_dir).games())
                listed = {n.lower() for n in names}
            except Exception:  # noqa: BLE001
                return games, listed  # missing / bad XML — skip annotation
            if may_start_programs:   # also the games installed somewhere else
                folders = {_SpinDoctorGUI._folder_name(g) for g in games}
                games = sorted(games + [
                    n for n in names if _SpinDoctorGUI._folder_name(n) not in folders and setup.uses_pclauncher(n)])
        return games, listed

    def _fixexe_clear_candidates(self) -> None:
        self._fixexe_looking = None
        lb = getattr(self, "_fixexe_listbox", None)
        if lb is not None:
            lb.delete(0, "end")
        self._fixexe_path_var.set("")

    def _fixexe_load_candidates(self) -> None:
        """Populate the exe listbox for the selected game, read off the Tk thread."""
        system = self._fixexe_system_var.get().strip()
        game = self._fixexe_game_var.get().strip()
        lb = getattr(self, "_fixexe_listbox", None)
        if lb is None:
            return
        self._fixexe_clear_candidates()
        if not (system and game):
            return

        def show(paths) -> None:
            for p in paths:
                lb.insert("end", str(p))
            # A program picked with Browse or typed in the meantime stays.
            if paths and not self._fixexe_path_var.get().strip():
                lb.selection_set(0)
                self._fixexe_path_var.set(str(paths[0]))

        def look():
            folder = PcSetup(system, load_config()).game_folder(game)
            return list_exe_candidates(folder, game) if folder is not None else []

        self._fixexe_look(look, show)

    def _fixexe_on_select(self) -> None:
        lb = getattr(self, "_fixexe_listbox", None)
        if lb is None:
            return
        sel = lb.curselection()
        if sel:
            self._fixexe_path_var.set(lb.get(sel[0]))

    def _run_fixexe(self) -> None:
        system = self._fixexe_system_var.get().strip()
        game = self._fixexe_game_var.get().strip()
        exe = self._fixexe_path_var.get().strip()
        if getattr(self, "_fixexe_looking", None) is not None and not exe:
            self._flash_validation("Still reading the game folders. Try again in a moment.")
            return
        if not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return
        if not game:
            self._flash_validation(
                "Pick a game first." if self._fixexe_game_combo["values"] else
                f"{system} has no game that PCLauncher starts, so there is nothing to fix here.")
            return
        options = ["--apply"] if self._global_apply_var.get() else []
        if exe:
            options += ["--exe", exe]
        self._run_cli("spindoctor", _with_names(["pc-fix-exe"], [system, game], options))

    def _fixexe_browse(self) -> None:
        """Open a native file browser to locate any executable on the system."""
        current = self._fixexe_path_var.get().strip()
        if current and Path(current).parent.exists():
            initial_dir = str(Path(current).parent)
        else:
            try:
                cfg = load_config()
                system = self._fixexe_system_var.get().strip()
                game = self._fixexe_game_var.get().strip()
                initial_dir = str(PcSetup(system, cfg).game_folder(game) or Path(cfg.roms_dir))
            except Exception:  # noqa: BLE001
                initial_dir = str(Path.home())
        path = self.filedialog.askopenfilename(
            title="Select executable",
            initialdir=initial_dir,
            filetypes=[
                    ("Executables & scripts", "*.exe;*.ahk;*.bat"),
                    ("AHK scripts", "*.ahk"),
                    ("Batch files", "*.bat"),
                    ("All files", "*.*"),
                ],
        )
        if path:
            # Normalize to native path separators (Tk returns POSIX-style on Windows).
            self._fixexe_path_var.set(str(Path(path)))

    def _match_list(self) -> None:
        args = ["match", "list"]
        system = self._match_system_var.get().strip()
        if system:
            args.extend(["--system", system])
        self._run_cli("spindoctor", args)

    def _match_clear(self) -> None:
        system = self._match_system_var.get().strip()
        only = ["--system", system] if system else []
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", ["match", "list", *only])
            self._flash_status("Apply changes is off, so this only lists what would be cleared. "
                               "Turn on Apply changes and click Clear cache again to clear it.")
            return
        scope = f"the '{system}' system" if system else "ALL systems"
        if not self.messagebox.askyesno(
            "Clear match cache?",
            f"This will delete cached scraper-match selections for "
            f"{scope}. The next 'fetch-meta' run will re-evaluate "
            "every game (and may re-prompt on ambiguous matches).\n\n"
            "Continue?",
        ):
            return
        self._run_cli("spindoctor", ["match", "clear", "--yes", *only])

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
        regions = ",".join(r for r, v in self._curate_region_vars.items() if v.get())
        if regions:
            args += ["--regions", regions]
        if self._curate_proto_var.get():
            args.append("--include-proto")
        return args

    def _run_curate(self) -> None:
        sys_args = self._curate_system_args()
        if sys_args is None:
            return
        args = ["curate", *sys_args, *self._curate_options()]
        regions = ",".join(
            r for r, v in self._curate_region_vars.items() if v.get()
        )
        action = self._curate_action_var.get()
        if action != "archive":
            args += ["--action", action]
        if self._global_apply_var.get():
            if action == "delete":
                system_label = (
                    "ALL systems" if self._curate_all_var.get()
                    else self._curate_system_var.get()
                )
                # Final-confirmation dialog. This is the ONLY destructive
                # confirm — the Apply checkbox is "I want to do this for
                # real" and Run is "execute"; this dialog is the last
                # gate before files are permanently removed (no undo for
                # delete-mode curate). Kept blunt and short so users who
                # already meant it can confirm fast.
                if not self.messagebox.askyesno(
                    "Permanently delete duplicate ROMs?",
                    f"Targeting: {system_label}\n"
                    f"Regions first: {regions or 'config default'}\n"
                    f"Revision preference: {self._curate_revision_var.get()}\n\n"
                    "All ROMs flagged for retirement will be permanently "
                    "DELETED from disk — there is no undo for delete "
                    "mode. (Use action=archive instead if you want a "
                    "reversible operation.)\n\n"
                    "Proceed?",
                ):
                    return
                args.append("--yes")
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _run_curate_undo(self) -> None:
        from . import curate as curate_mod

        manifests = curate_mod.latest_run_manifests()
        if not manifests:
            self._flash_validation(
                "Nothing to undo: no archived ROMs are on record. A delete can't be undone.")
            return
        if not self.messagebox.askyesno(
            "Undo most recent curate?",
            "Move the ROMs of the most recent archive run back to their system folders?\n\n"
            + "\n".join(f"• {curate_mod.describe_manifest(m)}" for m in manifests)
            + "\n\nA later run that deleted ROMs can't be undone.\n\n"
            "This happens right away, even with Apply changes off: undo has "
            "no preview.",
        ):
            return
        self._run_cli("spindoctor", ["curate", "--undo"])

    # ── Curate preview (interactive diff) ─────────────────────────────────────

    # Glyphs used in the per-row checkboxes. ☑ = retire, ☐ = keep
    # (i.e. user vetoed the retirement). Picked over Tk's `tristatevalue`
    # because it doesn't require a custom style and renders identically
    # across platforms.
    _CURATE_RETIRE_GLYPH = "☑"
    _CURATE_SKIP_GLYPH = "☐"

    def _show_curate_preview(self) -> None:
        """Open a Toplevel with the curate plan rendered as a tree.

        Each title is a parent row; under it the kept ROM appears with
        an unchecked status, and each retire candidate appears with a
        checkbox. Unticking one is remembered (``curate_keep_files``), so the
        page's own button and the CLI leave the file alone too. Apply hands
        the ticked files to ``curate --files-from``.
        """
        # Multi-system preview is unwieldy in a single tree and the
        # scan can take minutes. Force one-system-at-a-time here.
        if self._curate_all_var.get():
            self._flash_validation(
                "Preview handles one system at a time. Uncheck "
                "'All systems' and pick one in the sidebar."
            )
            return
        system = self._curate_system_var.get().strip()
        if not system:
            self._flash_validation("Pick a system in the sidebar first.")
            return

        regions = ",".join(
            r for r, v in self._curate_region_vars.items() if v.get()
        )
        options = self._curate_options()
        prefer_latest = self._curate_revision_var.get() == "latest"
        prefer_no_proto = not self._curate_proto_var.get()

        # ── Build the window shell synchronously, fill the tree async ───────
        win = self.tk.Toplevel(self.root)
        win.title(f"Curate preview — {system}")
        self._fit_geometry(win, 1100, 650)
        win.transient(self.root)

        status_var = self.tk.StringVar(
            value=f"Scanning {system} — this can take a while on large libraries",
        )
        # The label only names the Tcl variable; without a Python reference
        # the StringVar is collected (and its text cleared) once the scan ends.
        win._status_var = status_var
        self.ttk.Label(
            win, textvariable=status_var, padding=(10, 6),
            wraplength=self._px(1080), justify="left",
        ).pack(fill="x")

        tree_frame = self.ttk.Frame(win)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=4)
        tree = self.ttk.Treeview(
            tree_frame, columns=("status", "reason"),
            show="tree headings", selectmode="extended",
        )
        tree.heading("#0", text="Title / file")
        tree.heading("status", text="Action")
        tree.heading("reason", text="Reason")
        tree.column("#0", width=self._px(440), stretch=True)
        tree.column("status", width=self._px(110), stretch=False, anchor="w")
        tree.column("reason", width=self._px(420), stretch=True)
        scrollbar = self._vertical_scrollbar(tree_frame, tree)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.ttk.Label(
            win,
            text=(f"  {self._CURATE_RETIRE_GLYPH} = will be retired  "
                  f"  {self._CURATE_SKIP_GLYPH} = kept (vetoed)  "
                  "  — Click a retire row and press Space or double-click to toggle."),
            foreground=_FG_DIM,
        ).pack(anchor="w", padx=8, pady=(0, 2))

        # iid → (group_index, retire_path). Only retire rows are in here;
        # keep rows aren't toggleable so don't need an entry.
        retire_iids: dict[str, tuple] = {}
        # group_index → CurationGroup
        groups_by_idx: dict[int, object] = {}

        # Only the queue-based completion callbacks below may touch Tk.
        def worker():
            from . import curate as curate_mod
            cfg = load_config()
            return curate_mod.curate_system(
                system, cfg,
                preferences=curate_mod.parse_regions(regions),
                prefer_revision_latest=prefer_latest,
                prefer_no_proto=prefer_no_proto,
            )

        def failed(exc):
            if win.winfo_exists():
                status_var.set(f"Error scanning {system}: {exc}")

        def populate(groups) -> None:
            if not win.winfo_exists():
                return
            if not groups:
                status_var.set(
                    f"No multi-variant titles found for {system}. "
                    "Either every title has only one variant, or your "
                    "filters retired everything (try toggling "
                    "Treat prototypes as candidates).",
                )
                return
            total_retire = sum(len(g.retire) for g in groups)
            status_var.set(
                f"{len(groups)} title(s) with {total_retire} retire "
                "candidate(s). Click a row and press Space (or "
                "double-click) to toggle a retirement on/off. Then "
                "click Apply to commit only the rows still marked "
                f"{self._CURATE_RETIRE_GLYPH}."
            )
            for g_idx, g in enumerate(groups):
                groups_by_idx[g_idx] = g
                parent = tree.insert(
                    "", "end",
                    text=f"{g.title}  ({1 + len(g.retire) + len(g.spared)} variants)",
                    values=("", ""), open=False,
                )
                # Keep row first (no checkbox; can't be vetoed).
                tree.insert(
                    parent, "end",
                    text=f"      {g.keep.name}",
                    values=("KEEP", g.reasons.get(g.keep.name, "")),
                )
                for r in sorted([*g.retire, *g.spared], key=lambda p: p.name.lower()):
                    glyph, action = ((self._CURATE_SKIP_GLYPH, "SKIP") if r in g.spared
                                     else (self._CURATE_RETIRE_GLYPH, "RETIRE"))
                    iid = tree.insert(
                        parent, "end",
                        text=f"  {glyph}  {r.name}",
                        values=(action, g.reasons.get(r.name, "")),
                    )
                    retire_iids[iid] = (g_idx, r)

        def game_of(iid: str) -> tuple:
            g_idx, path = retire_iids[iid]
            return g_idx, groups_by_idx[g_idx].part_of.get(path, path)

        def toggle_selected(_evt=None) -> None:
            # A disc game goes or stays as a whole, tracks included.
            games = {game_of(iid) for iid in tree.selection() if iid in retire_iids}
            for iid in retire_iids:
                if game_of(iid) not in games:
                    continue
                text = tree.item(iid, "text")
                if self._CURATE_RETIRE_GLYPH in text:
                    new = text.replace(
                        self._CURATE_RETIRE_GLYPH,
                        self._CURATE_SKIP_GLYPH, 1,
                    )
                    tree.item(iid, text=new, values=("SKIP",
                              tree.item(iid, "values")[1]))
                elif self._CURATE_SKIP_GLYPH in text:
                    new = text.replace(
                        self._CURATE_SKIP_GLYPH,
                        self._CURATE_RETIRE_GLYPH, 1,
                    )
                    tree.item(iid, text=new, values=("RETIRE",
                              tree.item(iid, "values")[1]))
            if games:
                toggled = {path: self._CURATE_RETIRE_GLYPH in tree.item(iid, "text")
                           for iid, (_g_idx, path) in retire_iids.items() if game_of(iid) in games}
                self._remember_curate_choices(system, toggled)

        tree.bind("<space>", toggle_selected)
        tree.bind("<Double-Button-1>", toggle_selected)

        # ── Bottom bar ──────────────────────────────────────────────────────
        btn_row = self.ttk.Frame(win)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        self.ttk.Label(
            btn_row,
            text=("Action:"),
        ).pack(side="left")
        action_var = self.tk.StringVar(value=self._curate_action_var.get())
        self.ttk.Combobox(
            btn_row, textvariable=action_var,
            values=["archive", "delete"], state="readonly", width=10,
        ).pack(side="left", padx=4)

        def apply() -> None:
            self._apply_curate_preview(
                win, ["--system", system, *options], retire_iids, tree, action_var.get(),
            )

        self.ttk.Button(
            btn_row, text="Apply selected retirements",
            command=apply,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Toggle selected", command=toggle_selected,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Close", command=win.destroy,
        ).pack(side="right")

        self._run_background(worker, populate, failed)

    def _ticked_curate_files(self, retire_iids: dict, tree) -> list:
        return [path for iid, (_g_idx, path) in retire_iids.items()
                if self._CURATE_RETIRE_GLYPH in tree.item(iid, "text")]

    def _remember_curate_choices(self, system: str, toggled: dict) -> None:
        """Save for the next run which files were just ticked or unticked:
        ``{path: ticked}``. Only those: another open preview has its own."""
        names = {path.name.casefold() for path in toggled}
        try:
            cfg = load_config()
            keep = [name for name in cfg.curate_keep_files.pop(system, []) if name.casefold() not in names]
            keep += [path.name for path, ticked in toggled.items() if not ticked]
            if keep:
                cfg.curate_keep_files[system] = keep
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001 — the window's own Apply still follows the ticks
            self._report_action_error(
                "curate preview", "Your choice couldn't be saved",
                f"Archive or delete duplicates won't know about it. {type(exc).__name__}: {exc}",
            )

    def _apply_curate_preview(self, win, options: list[str], retire_iids: dict, tree, action: str) -> None:
        """Run ``curate`` for the files still ticked, as a preview or for real."""
        files = self._ticked_curate_files(retire_iids, tree)
        if not files:
            self._flash_validation(
                "Nothing to apply — every retirement is unchecked. "
                f"Toggle some rows back to {self._CURATE_RETIRE_GLYPH} "
                "and try again."
            )
            return
        if self._refused_as_busy():
            return

        args = ["curate", *options, "--action", action]
        applying = self._global_apply_var.get()
        if applying:
            # Confirm before destructive action — `delete` has no undo.
            if action == "delete":
                title, question = "Confirm DELETE", (
                    f"Delete {len(files)} ROM file(s)?\n\n"
                    "There is NO undo for delete. Use 'archive' if you "
                    "might want to recover them later.")
            else:
                title, question = "Confirm archive", (
                    f"Move {len(files)} ROM file(s) into a _retired folder beside each file?\n\n"
                    "'Undo most recent curate' on the Maintenance page brings them back.")
            if not self.messagebox.askyesno(title, question, parent=win):
                return
            args += ["--yes", "--apply"]

        handle, list_file = tempfile.mkstemp(prefix="spindoctor-curate-", suffix=".txt")
        with os.fdopen(handle, "w", encoding="utf-8-sig") as out:
            out.write("\n".join(str(path) for path in files))

        # The window can close before the run ends.
        atexit.register(Path(list_file).unlink, missing_ok=True)

        def done(_rc: int) -> None:
            Path(list_file).unlink()
            # What the window shows is no longer on disk.
            if applying and win.winfo_exists():
                win.destroy()

        if not self._run_cli("spindoctor", [*args, "--files-from", list_file], on_complete=done):
            Path(list_file).unlink()

    def _cleanup_reset_cats(self) -> None:
        for key, _lbl, safe in _CLEANUP_CATEGORIES:
            var = self._cleanup_cat_vars.get(key)
            if var is not None:
                var.set(safe and key not in _HAND_MADE_CATEGORIES)
        self._cleanup_older_var.set("30")

    def _run_cleanup(self) -> None:
        selected = [(key, label, safe and key not in _HAND_MADE_CATEGORIES)
                    for key, label, safe in _CLEANUP_CATEGORIES
                    if key in self._cleanup_cat_vars and self._cleanup_cat_vars[key].get()]
        if not selected:
            self._flash_validation(
                "Check at least one category before running cleanup."
            )
            return
        lasting = [label for _key, label, safe in selected if not safe]
        args = ["cleanup", "run", "--include", ",".join(key for key, _label, _safe in selected)]
        if lasting:
            args.append("--include-unsafe")
        older = self._cleanup_older_var.get().strip()
        if not (older.isascii() and older.isdigit()):
            self._flash_validation("Older than must be a number of days. 0 means any age.")
            return
        if int(older):
            args += ["--older-than", older]
        if self._global_apply_var.get():
            if lasting and not self.messagebox.askyesno(
                "Delete what can't be rebuilt?",
                "These are deleted for good, and nothing brings them back:\n\n"
                + "\n".join(f"• {label}" for label in lasting)
                + "\n\n" + (f"Only files older than {int(older)} days go." if int(older)
                             else "Files of any age go.")
                + " To see how many, turn off Apply changes and run this once.\n\nDelete them?",
            ):
                return
            args += ["--apply", "--yes"]
        self._run_cli("spindoctor", args)

    def _run_ignore(self, sub: str) -> None:
        game = self._ignore_game_var.get().strip()
        if not game:
            self._flash_validation(
                "Select a system first to load the game list, then pick a game."
            )
            return
        args = ["ignore", sub, game]
        system = self._ignore_system_var.get().strip()
        if system:
            args += ["--system", system]
        self._run_cli("spindoctor", args)

    def _run_ignore_list(self) -> None:
        args = ["ignore", "list"]
        system = self._ignore_system_var.get().strip()
        if system:
            args += ["--system", system]
        self._run_cli("spindoctor", args)

    # Sentinel value used by the ignore viewer's system dropdown for the
    # cross-system "_global" bucket. The CLI uses `_global` literally,
    # but a label is friendlier to a UI user who's never read the
    # config schema.
    _IGNORE_GLOBAL_LABEL = "_global  (cross-system)"

    def _show_ignore_viewer(self) -> None:
        """Open a Toplevel listing every ignored entry for the picked
        system, with a "Remove selected" button that updates config.

        Closes the loop with `audit` / `fetch-meta` skipping logic:
        you can finally see what's currently being skipped *and*
        un-ignore something with a click, without grepping
        ``~/.spindoctor/config.json``.
        """
        win = self.tk.Toplevel(self.root)
        win.title(f"{__app_name__} — Ignore list viewer")
        self._fit_geometry(win, 700, 520)
        win.transient(self.root)

        self.ttk.Label(
            win,
            text=("Every entry on the ignore list for the selected "
                  "system. The `_global` bucket applies cross-system "
                  "(matches `cfg.is_ignored(rom, system)` for every "
                  "system). Pick rows and click Remove selected to "
                  "un-ignore them — saves immediately to "
                  "~/.spindoctor/config.json."),
            wraplength=self._px(680), justify="left", padding=(10, 6),
        ).pack(fill="x")

        # ── System picker ──────────────────────────────────────────────
        picker_row = self.ttk.Frame(win)
        picker_row.pack(fill="x", padx=8, pady=2)
        self.ttk.Label(picker_row, text="System").pack(side="left")
        sys_var = self.tk.StringVar()
        sys_combo = self.ttk.Combobox(
            picker_row, textvariable=sys_var, state="readonly", width=40,
        )
        sys_combo.pack(side="left", padx=6, fill="x", expand=True)
        count_var = self.tk.StringVar(value="")
        self.ttk.Label(picker_row, textvariable=count_var, width=24).pack(
            side="right", padx=6,
        )

        # ── Listbox ────────────────────────────────────────────────────
        list_frame = self.ttk.Frame(win)
        list_frame.pack(fill="both", expand=True, padx=8, pady=4)
        listbox = self.tk.Listbox(list_frame, selectmode="extended")
        scrollbar = self._vertical_scrollbar(list_frame, listbox)
        listbox.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def picked_system() -> str:
            """Map the dropdown's display label back to the storage key."""
            label = sys_var.get()
            if label == self._IGNORE_GLOBAL_LABEL:
                return "_global"
            return label

        def refresh_systems() -> None:
            cfg = load_config()
            # Include every key with at least one entry, plus _global
            # always so the user can pick it even when empty (so they
            # can confirm "nothing's ignored cross-system").
            keys = [k for k, v in (cfg.ignore_lists or {}).items() if v]
            display = []
            if "_global" in keys:
                keys.remove("_global")
            display.append(self._IGNORE_GLOBAL_LABEL)
            display.extend(sorted(keys))
            sys_combo["values"] = display
            # Default selection: prefer the system field on the Curate
            # tab if it's filled and present, else the first non-_global,
            # else _global.
            preferred = self._ignore_system_var.get().strip()
            if preferred and preferred in keys:
                sys_var.set(preferred)
            elif keys:
                sys_var.set(sorted(keys)[0])
            else:
                sys_var.set(self._IGNORE_GLOBAL_LABEL)

        def refresh_list(_evt=None) -> None:
            listbox.delete(0, "end")
            cfg = load_config()
            entries = sorted(
                cfg.ignore_lists.get(picked_system(), []),
                key=str.lower,
            )
            for name in entries:
                listbox.insert("end", name)
            count_var.set(f"{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}")

        sys_combo.bind("<<ComboboxSelected>>", refresh_list)

        # ── Buttons ────────────────────────────────────────────────────
        btn_row = self.ttk.Frame(win)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))

        def remove_selected() -> None:
            selection = listbox.curselection()
            if not selection:
                self._flash_validation(
                    "Nothing selected — click one or more entries "
                    "first (Ctrl/Shift-click for multi-select)."
                )
                return
            target = picked_system()
            names = [listbox.get(i) for i in selection]
            if not self.messagebox.askyesno(
                "Remove from ignore list?",
                f"Remove {len(names)} entr{'y' if len(names) == 1 else 'ies'} "
                f"from the '{target}' ignore list?\n\n"
                + "\n".join(f"  · {n}" for n in names[:10])
                + (f"\n  (+{len(names) - 10} more)" if len(names) > 10 else "")
                + "\n\nAffects audit / fetch-meta skipping immediately.",
            ):
                return
            cfg = load_config()
            removed = 0
            for name in names:
                if cfg.remove_ignore(name, target):
                    removed += 1
            try:
                save_config(cfg)
            except OSError as exc:
                self._report_action_error(f"ignore remove {target}", "Could not save config", str(exc))
                return
            output_text = (
                f"\n[ignore viewer] removed {removed}/{len(names)} entr"
                f"{'y' if len(names) == 1 else 'ies'} from '{target}'.\n"
            )
            self._append_output(output_text)
            record = _RunRecord(
                started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                argv_str=f"ignore remove {target}",
                dry_run=False,
            )
            record.append(output_text)
            record.exit_code = 0
            self._run_history.append(record)
            self._refresh_logs_tab()
            self._set_status(
                f"Removed {removed} entr{'y' if removed == 1 else 'ies'} "
                f"from '{target}'."
            )
            refresh_systems()
            refresh_list()

        self.ttk.Button(
            btn_row, text="Remove selected", command=remove_selected,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Refresh",
            command=lambda: (refresh_systems(), refresh_list()),
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Open config.json",
            command=self._open_config_file,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Close", command=win.destroy,
        ).pack(side="right")

        refresh_systems()
        refresh_list()

    # ── Systems tab (Main menu carousel + system management) ─────────────────

    def _build_systems_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 1 — Main menu carousel (formerly Main Menu tab) ────────────
        # All I/O on Main Menu.xml goes through spindoctor.mainmenu —
        # the same module the CLI uses. The GUI never parses or writes
        # the XML itself; that would be a parallel implementation and
        # is exactly what caused the previous Main Menu corruption bug.
        self._mm_data: list[dict] = []  # [{system, enabled}]
        self._mm_loaded: list[dict] = []  # the same rows as the file had them
        self._mm_dirty = False

        mm_lf = self.ttk.LabelFrame(frame, text="Main menu order")
        mm_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            mm_lf,
            text="Refresh to load Main Menu.xml. Reorder with buttons, Alt+Up/Down or a position number. Toggle visible hides or shows a system. Save order writes the changes when Apply changes is on.",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", padx=6, pady=(6, 8))

        # Treeview
        tree_frame = self.ttk.Frame(mm_lf)
        tree_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=6, pady=(0, 4))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)

        self._mm_tree = self.ttk.Treeview(
            tree_frame,
            columns=("pos", "system", "visible"),
            show="headings",
            selectmode="browse",
            height=16,
        )
        self._mm_tree.heading("pos",     text="#",       anchor="center")
        self._mm_tree.heading("system",  text="System",  anchor="w")
        self._mm_tree.heading("visible", text="Visible", anchor="center")
        self._mm_tree.column("pos",     width=self._px(50),  stretch=False, anchor="center")
        self._mm_tree.column("system",  width=self._px(340), stretch=True,  anchor="w")
        self._mm_tree.column("visible", width=self._px(80),  stretch=False, anchor="center")
        self._mm_tree.tag_configure("hidden", foreground=_FG_DIMMER)

        vsb = self._vertical_scrollbar(tree_frame, self._mm_tree)
        self._mm_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self._mm_tree.bind("<Alt-Up>",   lambda e: self._mm_move_up() or "break")
        self._mm_tree.bind("<Alt-Down>", lambda e: self._mm_move_down() or "break")

        # Table action buttons
        # Same toolbar layout as the Games table: row edits, then row
        # actions on the left; Save order alone on the right. Restore is
        # a recovery action, so it sits apart from Save order.
        tbl_btn_row = self.ttk.Frame(mm_lf)
        tbl_btn_row.grid(row=2, column=0, columnspan=2, sticky="ew", padx=6, pady=(2, 8))
        self._mm_goto_var = self._reorder_toolbar(
            tbl_btn_row, self._mm_move_up, self._mm_move_down,
            self._mm_move_to_pos, save=self._mm_save_order,
        )
        self.ttk.Button(
            tbl_btn_row, text="Toggle visible",
            command=self._mm_toggle_visible,
        ).pack(side="left", padx=(14, 0))
        self.ttk.Separator(tbl_btn_row, orient="vertical").pack(
            side="left", fill="y", padx=10,
        )
        self.ttk.Button(
            tbl_btn_row, text="Refresh",
            command=self._mm_refresh,
        ).pack(side="left")
        self._sidecar_mm_restore_from_backup_btn = self.ttk.Button(
            tbl_btn_row, text="Restore from backup",
            command=self._mm_restore_from_backup,
        )
        self._sidecar_mm_restore_from_backup_btn.pack(side="left", padx=(6, 0))
        self._sidecar_restore_buttons = getattr(self, "_sidecar_restore_buttons", [])
        self._sidecar_restore_buttons.append(self._sidecar_mm_restore_from_backup_btn)

        # Sort
        sort_frame = self.ttk.LabelFrame(mm_lf, text="Sort all systems")
        sort_frame.grid(row=3, column=0, columnspan=2, sticky="ew", padx=6, pady=(0, 6))

        self.ttk.Label(sort_frame, text="Strategy").grid(
            row=0, column=0, sticky="w", padx=6, pady=4,
        )
        self._mainmenu_sort_var = self.tk.StringVar(value="alpha")
        self.ttk.Combobox(
            sort_frame, textvariable=self._mainmenu_sort_var,
            values=["alpha", "manufacturer", "year"],
            state="readonly", width=14,
        ).grid(row=0, column=1, sticky="w", padx=4)
        self.ttk.Button(
            sort_frame, text="Sort", command=self._run_mainmenu_sort,
        ).grid(row=0, column=2, sticky="w", padx=4, pady=4)

        # Add / remove an existing system on the main menu (not the same
        # as "Add a new system" below, which creates one).
        mgmt_frame = self.ttk.LabelFrame(mm_lf, text="Add or remove on main menu")
        mgmt_frame.grid(row=4, column=0, columnspan=2, sticky="ew", padx=6, pady=(0, 8))
        mgmt_frame.columnconfigure(1, weight=1)

        self.ttk.Label(mgmt_frame, text="System").grid(
            row=0, column=0, sticky="w", padx=6, pady=4,
        )
        self._mainmenu_system_var = self.tk.StringVar()
        self._mainmenu_system_combo = self.ttk.Combobox(
            mgmt_frame, textvariable=self._mainmenu_system_var,
            state="readonly", width=40,
        )
        self._mainmenu_system_combo.grid(row=0, column=1, sticky="ew", padx=6, pady=4)

        mgmt_btn_row = self.ttk.Frame(mgmt_frame)
        mgmt_btn_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 6))
        for label, sub in (
            ("Add to main menu", "add"), ("Remove from main menu", "remove"),
        ):
            self.ttk.Button(
                mgmt_btn_row, text=label,
                command=lambda s=sub: self._run_mainmenu_action(s),
            ).pack(side="left", padx=2)

        mm_lf.columnconfigure(0, weight=1)
        mm_lf.rowconfigure(1, weight=1)

        # Defer the XML parse + tree population until the rest of the
        # GUI has painted. Doing it inline used to delay first-paint by
        # 1–3 seconds on slow drives.
        self.root.after_idle(self._mm_refresh)

        self._build_wheel_start_frame(frame)

        # ── Step 2 — Add a new system ────────────────────────────────────────
        add_frame = self.ttk.LabelFrame(frame, text="Add a new system")
        add_frame.pack(fill="x", pady=(4, 4))
        add_row = self.ttk.Frame(add_frame)
        add_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(add_row, text="System name").pack(side="left")
        self._systems_name_var = self.tk.StringVar()
        self.ttk.Entry(
            add_row, textvariable=self._systems_name_var, width=40,
        ).pack(side="left", padx=6, fill="x", expand=True)

        flags_row = self.ttk.Frame(add_frame)
        flags_row.pack(fill="x", padx=6, pady=2)
        self._systems_no_sys_media_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            flags_row, text="Skip system artwork download",
            variable=self._systems_no_sys_media_var,
        ).pack(side="left")
        self._systems_no_game_media_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            flags_row, text="Skip per-game artwork download",
            variable=self._systems_no_game_media_var,
        ).pack(side="left", padx=10)
        self._add_pc_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            flags_row, text="Overwrite existing launcher configs",
            variable=self._add_pc_overwrite_var,
        ).pack(side="left", padx=10)

        add_btns = self.ttk.Frame(add_frame)
        add_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            add_btns, text="Add arcade system",
            command=lambda: self._run_add_system(False),
        ).pack(side="left")
        self.ttk.Button(
            add_btns, text="Add PC system",
            command=lambda: self._run_add_system(True),
        ).pack(side="left", padx=6)
        # Its own line: beside the buttons, in a row that doesn't fill, the
        # wrapping label got about one character's width and never showed.
        self._help_text(
            add_frame,
            text="PC System accepts the best game title automatically. To find new installs later, use Games > Add new PC games.",
        ).pack(fill="x", padx=6, pady=(0, 6))

        # ── Organize a system ────────────────────────────────────────────────
        # `organize` does two things: (a) writes sort wheels (per-axis
        # sub-databases under Databases/<sys>/{Genre,Year,...}) so
        # HyperSpin can show "Sort by …", (b) for systems that need
        # per-game folders (PS3, multi-disc PS2/Saturn/Dreamcast) plans
        # ROM restructuring with an undo manifest. Both wait for Apply changes.
        org_frame = self.ttk.LabelFrame(
            frame, text="Organize a system",
        )
        org_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            org_frame,
            text="Sort wheels group games by genre, year, letter or manufacturer without moving ROMs. Optional Restructure moves games into folders and creates an undo manifest. With Apply changes off, both only show what they would do.",
        ).pack(fill="x", padx=6, pady=(2, 4))

        org_row = self.ttk.Frame(org_frame)
        org_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(org_row, text="System").pack(side="left")
        self._organize_system_var = self.tk.StringVar()
        self._organize_system_combo = self.ttk.Combobox(
            org_row, textvariable=self._organize_system_var,
            state="readonly", width=24,
        )
        self._organize_system_combo.pack(side="left", padx=6)
        self._organize_no_sort_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            org_row, text="Skip sort wheels",
            variable=self._organize_no_sort_var,
        ).pack(side="left", padx=10)
        self._organize_restructure_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            org_row, text="Restructure ROMs into per-game subfolders",
            variable=self._organize_restructure_var,
        ).pack(side="left", padx=10)
        self._organize_overwrite_sort_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            org_row, text="Overwrite existing sort files",
            variable=self._organize_overwrite_sort_var,
        ).pack(side="left", padx=10)

        org_btns = self.ttk.Frame(org_frame)
        org_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            org_btns, text="Build sort wheels",
            command=self._run_organize,
        ).pack(side="left")
        self.ttk.Button(
            org_btns, text="Undo latest restructure",
            command=self._run_organize_undo,
        ).pack(side="left", padx=6)

        # ── Per-system overrides ─────────────────────────────────────────────
        # Surfaces `config system set` so users with niche systems
        # (homebrew consoles, PC libraries, custom MAME variants) can
        # configure scraper IDs, ROM extensions, layout, and emulator
        # without crafting an exact CLI invocation. Most cabinet owners
        # never need this — stock systems Just Work — but for the ~5%
        # who do, this was previously CLI-only territory.
        ovr_frame = self.ttk.LabelFrame(frame, text="Per-system overrides")
        ovr_frame.pack(fill="x", pady=(4, 4))
        self._help_text(
            ovr_frame,
            text="Override scraper IDs, extensions, layout, emulator or ROM path for one system. Blank fields inherit defaults. Show config lists saved values.",
        ).pack(fill="x", padx=6, pady=(2, 4))

        ovr_top = self.ttk.Frame(ovr_frame)
        ovr_top.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(ovr_top, text="System").pack(side="left")
        self._ovr_system_var = self.tk.StringVar()
        self._ovr_system_combo = self.ttk.Combobox(
            ovr_top, textvariable=self._ovr_system_var,
            state="readonly", width=28,
        )
        self._ovr_system_combo.pack(side="left", padx=6)
        self.ttk.Button(
            ovr_top, text="Load current values",
            command=self._load_system_override,
        ).pack(side="left", padx=10)

        ovr_form = self.ttk.Frame(ovr_frame)
        ovr_form.pack(fill="x", padx=6, pady=4)
        # Compact 2-column grid keeps the form scannable.
        self._ovr_ss_id_var = self.tk.StringVar()
        self._ovr_tgdb_id_var = self.tk.StringVar()
        self._ovr_exts_var = self.tk.StringVar()
        self._ovr_layout_var = self.tk.StringVar()
        self._ovr_emulator_var = self.tk.StringVar()
        self._ovr_rom_path_var = self.tk.StringVar()
        # The system the form was filled for, and what it was filled with.
        self._ovr_loaded: "tuple[str, dict[str, str]]" = ("", {})
        self._ovr_system_var.trace_add("write", lambda *_a: self._on_ovr_system_change())

        rows: list[tuple[str, "tk_mod.StringVar", str]] = [  # noqa: F821
            ("ScreenScraper ID (int)",   self._ovr_ss_id_var,    ""),
            ("TheGamesDB ID (int)",      self._ovr_tgdb_id_var,  ""),
            ("ROM extensions (csv)",     self._ovr_exts_var,
             "e.g. .ps7,iso  — leading dot optional"),
            ("Emulator",                 self._ovr_emulator_var,
             "RocketLauncher emulator name (RetroArch, Daphne, etc.)"),
            ("ROM folder path",          self._ovr_rom_path_var,
             "Overrides roms_dir\\<System> for generate-config (e.g. J:\\Games\\3DO)"),
        ]
        for r, (label, var, hint) in enumerate(rows):
            self.ttk.Label(ovr_form, text=label).grid(
                row=r, column=0, sticky="w", padx=(0, 6), pady=2,
            )
            self.ttk.Entry(
                ovr_form, textvariable=var, width=24,
            ).grid(row=r, column=1, sticky="w", pady=2)
            if hint:
                self.ttk.Label(
                    ovr_form, text=hint, foreground=_FG_DIMMER,
                ).grid(row=r, column=2, sticky="w", padx=8, pady=2)

        # Layout is a closed set; render as a Combobox so users don't
        # have to memorize the three valid strings.
        layout_row = len(rows)
        self.ttk.Label(ovr_form, text="Layout").grid(
            row=layout_row, column=0, sticky="w", padx=(0, 6), pady=2,
        )
        self.ttk.Combobox(
            ovr_form, textvariable=self._ovr_layout_var,
            values=["", "per-game-folder", "multi-disc-m3u", "flat"],
            state="readonly", width=22,
        ).grid(row=layout_row, column=1, sticky="w", pady=2)
        self.ttk.Label(
            ovr_form,
            text="(blank = inherit default; 'flat' disables a built-in rule)",
            foreground=_FG_DIMMER,
        ).grid(row=layout_row, column=2, sticky="w", padx=8, pady=2)

        ovr_btns = self.ttk.Frame(ovr_frame)
        ovr_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            ovr_btns, text="Save override",
            command=self._save_system_override,
        ).pack(side="left")
        self.ttk.Button(
            ovr_btns, text="Clear form",
            command=self._clear_system_override_form,
        ).pack(side="left", padx=6)

        # ── List existing systems ─────────────────────────────────────────────
        list_frame = self.ttk.LabelFrame(frame, text="Inspect")
        list_frame.pack(fill="x", pady=(4, 4))
        list_btns = self.ttk.Frame(list_frame)
        list_btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            list_btns, text="List systems",
            command=lambda: self._run_cli("spindoctor", ["systems"]),
        ).pack(side="left")
        self.ttk.Button(
            list_btns, text="Show config — system list",
            command=lambda: self._run_cli(
                "spindoctor", ["config", "system", "list"],
            ),
        ).pack(side="left", padx=6)

        return frame

    # ── Where wheels start ────────────────────────────────────────────────────
    # The table reads spindoctor.wheel_start.overview, the reader the CLI's
    # listing uses, and changes run `spindoctor wheel-start`, so the GUI and
    # the CLI can't disagree about a wheel.

    #: The Start on choices, in the order shown.
    _WHEEL_START_CHOICES = (
        ("first", "First game"),
        ("last", "Last game it was on"),
        ("random", "Random game"),
    )

    def _build_wheel_start_frame(self, parent) -> None:
        lf = self.ttk.LabelFrame(parent, text="Where wheels start")
        lf.pack(fill="x", pady=(4, 4))
        lf.columnconfigure(0, weight=1)
        self._help_text(
            lf,
            text="Each wheel opens on its first game, on the game it was on last time, or on a random game (a different letter every time). The table shows what each main-menu wheel's Settings\\<System>.ini asks for. Select wheels (Ctrl or Shift for more), pick Start on, then Set selected wheels, or Set all wheels for every wheel on the main menu. With Apply changes ON, each changed file is backed up and written; OFF shows what would change. Close HyperSpin first.",
        ).grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 8))

        tree_frame = self.ttk.Frame(lf)
        tree_frame.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 4))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self._ws_tree = self.ttk.Treeview(
            tree_frame, columns=("wheel", "start"), show="headings",
            selectmode="extended", height=10,
        )
        self._ws_tree.heading("wheel", text="Wheel", anchor="w")
        self._ws_tree.heading("start", text="Starts on", anchor="w")
        self._ws_tree.column("wheel", width=self._px(340), stretch=True, anchor="w")
        self._ws_tree.column("start", width=self._px(240), stretch=False, anchor="w")
        self._ws_tree.tag_configure("unset", foreground=_FG_DIMMER)
        vsb = self._vertical_scrollbar(tree_frame, self._ws_tree)
        self._ws_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self._ws_tree.bind("<<TreeviewSelect>>", lambda _e: self._ws_on_select())

        btn_row = self.ttk.Frame(lf)
        btn_row.grid(row=2, column=0, sticky="ew", padx=6, pady=(2, 4))
        self.ttk.Label(btn_row, text="Start on").pack(side="left")
        self._ws_mode_var = self.tk.StringVar()
        self._ws_mode_picked = False
        start_on = self.ttk.Combobox(
            btn_row, textvariable=self._ws_mode_var,
            values=[label for _mode, label in self._WHEEL_START_CHOICES],
            state="readonly", width=20,
        )
        start_on.pack(side="left", padx=6)
        start_on.bind("<<ComboboxSelected>>", lambda _e: setattr(self, "_ws_mode_picked", True))
        self.ttk.Button(
            btn_row, text="Set selected wheels",
            command=lambda: self._ws_apply(all_wheels=False),
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            btn_row, text="Set all wheels",
            command=lambda: self._ws_apply(all_wheels=True),
        ).pack(side="left", padx=(6, 0))
        self.ttk.Separator(btn_row, orient="vertical").pack(
            side="left", fill="y", padx=10,
        )
        self.ttk.Button(btn_row, text="Refresh", command=self._ws_refresh).pack(side="left")

        self._ws_summary_var = self.tk.StringVar()
        self.ttk.Label(
            lf, textvariable=self._ws_summary_var, foreground=_FG_DIMMER,
        ).grid(row=3, column=0, sticky="w", padx=6, pady=(0, 6))
        self._ws_rows: list = []
        self._ws_problem = ""
        self._ws_reads = 0
        # Read after first paint, like the main menu table above.
        self.root.after_idle(self._ws_refresh)

    @staticmethod
    def _ws_read(cfg) -> "tuple[list, str]":
        """Where each main-menu wheel starts, or why that can't be read. Safe off the Tk thread."""
        from . import wheel_start as _ws

        if not cfg.hyperspin_dir:
            return [], "Set the HyperSpin folder in Setup first."
        try:
            return _ws.overview(cfg), ""
        except Exception as exc:  # noqa: BLE001 — shown under the table
            return [], f"Can't read the main menu: {exc}"

    def _ws_refresh(self, found=None) -> None:
        """Show where each main-menu wheel starts, keeping the selection.

        *found* is what :meth:`_ws_read` returned; without it, it is read off
        the Tk thread and shown when it is there.
        """
        from . import wheel_start as _ws

        self._ws_reads = read = self._ws_reads + 1
        if found is None:
            if not self._ws_rows:
                self._ws_summary_var.set("Reading where the wheels start…")

            def show(result) -> None:
                if self._ws_reads == read:  # else a newer one is shown or on its way
                    self._ws_refresh(result)

            self._run_background(lambda: self._ws_read(load_config()), show,
                                 lambda exc: show(([], f"Can't read the main menu: {exc}")))
            return
        rows, problem = found
        tree = self._ws_tree
        keep = {self._ws_rows[int(i)].name.lower() for i in tree.selection()
                if int(i) < len(self._ws_rows)}
        tree.delete(*tree.get_children())
        self._ws_rows, self._ws_problem = rows, problem
        if problem:
            self._ws_summary_var.set(problem)
            return
        for i, row in enumerate(rows):
            if row.path is None:
                text, tags = "no settings file", ("unset",)
            elif row.mode is None:
                text, tags = f"can't read: {row.error}", ("unset",)
            else:
                text, tags = _ws.DESCRIPTIONS[row.mode], ()
            tree.insert("", "end", iid=str(i), values=(row.name, text), tags=tags)
            if row.name.lower() in keep:
                tree.selection_add(str(i))
        self._ws_on_select()

    def _ws_selected(self) -> list:
        return [self._ws_rows[int(i)] for i in self._ws_tree.selection()
                if int(i) < len(self._ws_rows)]

    def _ws_on_select(self) -> None:
        """Show the selected wheels' setting in Start on when they share one and
        nothing was picked there, and the counts under the table."""
        picked = self._ws_selected()
        labels = dict(self._WHEEL_START_CHOICES)
        modes = {r.mode for r in picked if r.mode is not None}
        names = {r.name for r in picked}
        # The table is also redrawn with the same wheels selected: a choice
        # made for them and not applied yet stays.
        if names != getattr(self, "_ws_mode_for", None):
            self._ws_mode_for = names
            if len(modes) == 1 and next(iter(modes)) in labels and not self._ws_mode_picked:
                self._ws_mode_var.set(labels[next(iter(modes))])
        counts: dict = {}
        for row in self._ws_rows:
            key = row.mode or "none"
            counts[key] = counts.get(key, 0) + 1
        names = (("first", "first game"), ("last", "last game"), ("random", "random"),
                 ("both", "both on"), ("none", "no settings file"))
        text = f"{len(self._ws_rows)} wheels on the main menu: " + ", ".join(
            f"{counts[key]} {name}" for key, name in names if key in counts)
        if picked:
            text += f". {len(picked)} selected."
        self._ws_summary_var.set(text if self._ws_rows else "No wheels on the main menu.")

    def _ws_apply(self, all_wheels: bool) -> None:
        """Run `spindoctor wheel-start --set` for the selected wheels, or all."""
        from . import wheel_start as _ws

        mode = {label: m for m, label in self._WHEEL_START_CHOICES}.get(self._ws_mode_var.get())
        if mode is None:
            self._flash_validation("Pick where the wheels start (Start on) first.")
            return
        args = ["wheel-start"]
        if all_wheels:
            args.append("--all")
            target = "every wheel on the main menu"
        else:
            picked = self._ws_selected()
            names = [r.name for r in picked if r.path is not None]
            if picked and not names:
                self._flash_validation(
                    f"No settings file in HyperSpin's Settings folder for {_listed([r.name for r in picked])}, "
                    "so there is nothing to change.")
                return
            if not names:
                self._flash_validation(
                    "Select one or more wheels in the table first, or use Set all wheels.")
                return
            for name in names:
                args += ["-s", name]
            target = names[0] if len(names) == 1 else f"{len(names)} wheels"
        args += ["--set", mode]
        if self._global_apply_var.get():
            if not self.messagebox.askyesno(
                "Change where wheels start",
                f"Set {target} to start on {_ws.DESCRIPTIONS[mode]}?\n\n"
                "Each changed Settings\\<System>.ini is backed up first. "
                "Close HyperSpin first: nothing is changed while it runs.",
            ):
                return
            args.append("--apply")

        def finished(rc: int) -> None:
            if rc == 0 and "--apply" in args:
                self._ws_mode_picked = False
            self._ws_refresh()

        self._run_cli("spindoctor", args, on_complete=finished)

    def _ovr_fields(self) -> "dict[str, tk_mod.StringVar]":  # noqa: F821
        """Each ``config system set`` option the override form fills in."""
        return {
            "--screenscraper-id": self._ovr_ss_id_var,
            "--thegamesdb-id": self._ovr_tgdb_id_var,
            "--rom-extensions": self._ovr_exts_var,
            "--layout": self._ovr_layout_var,
            "--emulator": self._ovr_emulator_var,
            "--rom-path": self._ovr_rom_path_var,
        }

    def _ovr_values(self) -> "dict[str, str]":
        return {option: var.get().strip() for option, var in self._ovr_fields().items()}

    def _ovr_edited(self) -> "dict[str, str]":
        """The form's values that differ from what it was filled with."""
        _system, filled = self._ovr_loaded
        return {option: value for option, value in self._ovr_values().items()
                if value != filled.get(option, "")}

    def _on_ovr_system_change(self) -> None:
        """Fill the form for the newly picked system, so Save can't write another system's values to it."""
        sys_ = self._ovr_system_var.get().strip()
        if sys_.endswith(_NOT_IN_WHEEL_SUFFIX):
            sys_ = sys_[:-len(_NOT_IN_WHEEL_SUFFIX)]
        previous = self._ovr_loaded[0]
        if not sys_ or sys_ == previous:
            return
        dropped = bool(self._ovr_edited())
        self._load_system_override()
        if dropped:
            of = f" for {previous}" if previous else ""
            self._flash_status(
                f"The override form now shows {sys_}. Your unsaved changes{of} were dropped.",
                revert_after_ms=15000,
            )

    def _load_system_override(self) -> None:
        """Populate the override form from the saved overrides for
        the currently-picked system."""
        sys_ = self._ovr_system_var.get().strip()
        if sys_.endswith(_NOT_IN_WHEEL_SUFFIX):
            sys_ = sys_[:-len(_NOT_IN_WHEEL_SUFFIX)]
        if not sys_:
            self._flash_validation("Choose a system from the dropdown first.")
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
        # Numeric IDs render as strings in the entry; blank if absent.
        ss = current.get("screenscraper_id")
        self._ovr_ss_id_var.set("" if ss is None else str(ss))
        tg = current.get("thegamesdb_id")
        self._ovr_tgdb_id_var.set("" if tg is None else str(tg))
        exts = current.get("rom_extensions") or []
        # Strip leading dots when displaying — the CLI accepts both
        # with and without; the form-builder reads them back the same.
        self._ovr_exts_var.set(",".join(
            e.lstrip(".") for e in exts
        ))
        self._ovr_layout_var.set(current.get("layout") or "")
        self._ovr_emulator_var.set(current.get("emulator") or "")
        self._ovr_rom_path_var.set(current.get("rom_path") or "")
        self._ovr_loaded = (sys_, self._ovr_values())
        if not current:
            self._set_status(
                f"No override saved for '{sys_}' yet — fill the form "
                "and click Save."
            )

    def _clear_system_override_form(self) -> None:
        for var in self._ovr_fields().values():
            var.set("")
        if self._ovr_edited():
            self._flash_status(
                f"Form cleared. Save override now removes the values saved for {self._ovr_loaded[0]}.")

    def _save_system_override(self) -> None:
        """Build a `config system set` argv from the form and run it.

        Only the fields that differ from what the form was filled with are
        sent: one left alone may have been changed by a command since. A
        field that was blanked is sent blank, which removes that override.
        """
        sys_ = self._ovr_system_var.get().strip()
        if not sys_:
            self._flash_validation("Choose a system from the dropdown first.")
            return
        edited = self._ovr_edited()
        for option, name in (("--screenscraper-id", "ScreenScraper"), ("--thegamesdb-id", "TheGamesDB")):
            value = edited.get(option)
            if value:
                try:
                    int(value)
                except ValueError:
                    self._flash_validation(
                        f"Invalid {name} ID — must be an integer; got {value!r}."
                    )
                    return
        if not edited:
            self._flash_validation("Nothing to save: no field was changed.")
            return
        saved = self._ovr_values()

        def _on_saved(rc: int) -> None:
            if rc == 0 and self._ovr_loaded[0] == sys_:
                self._ovr_loaded = (sys_, saved)

        self._run_cli(
            "spindoctor",
            _with_names(["config", "system", "set"], [sys_], [part for pair in edited.items() for part in pair]),
            on_complete=_on_saved,
        )

    def _run_organize(self) -> None:
        sys_ = self._organize_system_var.get().strip()
        if not sys_:
            self._flash_validation("Pick a system from the dropdown.")
            return
        args = []
        if self._organize_no_sort_var.get():
            args.append("--no-sort")
        if self._organize_overwrite_sort_var.get():
            args.append("--overwrite-sort")
        if self._organize_restructure_var.get():
            args.append("--restructure")
        # Sort wheels wait for Apply changes too: they used to be written with
        # it off, under a banner saying that nothing was written.
        if self._global_apply_var.get():
            if self._organize_restructure_var.get() and not self.messagebox.askyesno(
                "Move ROM files?",
                f"Restructure is ticked: it moves the ROM files of '{sys_}' into folders of "
                "their own. Undo latest restructure moves them back.\n\n"
                "To only build the sort wheels, choose No and untick Restructure.",
            ):
                return
            args.append("--apply")
        self._run_cli("spindoctor", _with_names(["organize"], [sys_], args))

    def _run_organize_undo(self) -> None:
        sys_ = self._organize_system_var.get().strip()
        if not sys_:
            self._flash_validation(
                "Pick the system whose restructure you want to undo."
            )
            return
        if not self.messagebox.askyesno(
            "Undo restructure?",
            f"Move the ROM files of '{sys_}' back to where they were before the latest restructure?\n\n"
            "This happens right away, even with Apply changes off: undo has no preview.",
        ):
            return
        self._run_cli("spindoctor", _with_names(["organize"], [sys_], ["--undo"]))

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
        self._gwm_repopulate_tree()
        self._gwm_count_label.configure(text="")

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
            self._gwm_data = self._gwm_drafts.pop(system)
            self._gwm_loaded_system = system
            self._gwm_dirty = True
            self._gwm_repopulate_tree()
            count = len(self._gwm_data)
            self._gwm_count_label.configure(text=f"{count} game{'s' if count != 1 else ''}")
            self._set_status(f"Back to your unsaved game order for {system}. Click Save order to write it.")
            return
        try:
            cfg = load_config()
            games = self._database_summary(system, cfg.databases_dir)[2]
        except Exception as exc:  # noqa: BLE001
            self._report_action_error("gwm load", "Load failed", str(exc))
            return
        self._gwm_data = [{"name": name, "description": desc} for name, desc in games]
        self._gwm_loaded_system = system
        self._gwm_dirty = False
        self._gwm_repopulate_tree()
        count = len(self._gwm_data)
        self._gwm_count_label.configure(text=f"{count} game{'s' if count != 1 else ''}")
        self._set_status(f"Loaded {count} games from {system}.")

    def _gwm_repopulate_tree(self) -> None:
        self._gwm_tree.delete(*self._gwm_tree.get_children())
        for i, entry in enumerate(self._gwm_data, 1):
            self._gwm_tree.insert("", "end", iid=str(i), values=(
                i, entry["name"], entry["description"],
            ))

    def _gwm_pick_game(self) -> None:
        """Have Rename and Fix act on the game highlighted in the table."""
        if getattr(self, "_gwm_tree", None) is None or self._gwm_loaded_system != self._gwm_system_var.get().strip():
            return
        idx = self._gwm_selected_index()
        if not 0 <= idx < len(self._gwm_data):
            return
        name = self._gwm_data[idx]["name"]
        self._rename_game_var.set(name)
        folder = self._fixexe_folder_of(name)
        # Empty, the folders are still being read, or the system has none.
        if self._fixexe_game_var.get() not in ("", folder):
            self._fixexe_game_var.set(folder)
            self._fixexe_load_candidates()

    def _fixexe_folder_of(self, name: str) -> str:
        """The game folder in the Fix box for *name*, or *name* when it has none."""
        folders = (str(label).replace(_NOT_IN_WHEEL_SUFFIX, "") for label in self._fixexe_game_combo["values"])
        return next((folder for folder in folders if folder.lower() == self._folder_name(name)), name)

    @staticmethod
    def _folder_name(name: str) -> str:
        """*name* in lower case without what Windows refuses: "Example: Two" is in "Example Two"."""
        return "".join(ch for ch in name if ch not in '<>:"/\\|?*').strip().lower()

    def _gwm_highlight(self, picked) -> None:
        """Highlight the game *picked* in a box below, so the table never shows another."""
        row = next((str(i) for i, entry in enumerate(self._gwm_data, 1) if picked(entry["name"])), None)
        self._gwm_tree.selection_set((row,) if row else ())
        if row:
            self._gwm_tree.see(row)

    def _gwm_selected_index(self) -> int:
        sel = self._gwm_tree.selection()
        if not sel:
            return -1
        return int(sel[0]) - 1  # iid is 1-based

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

        self._gwm_data.sort(key=lambda entry: game_sort_key(entry["name"], entry["description"], key))
        self._gwm_dirty = True
        self._gwm_repopulate_tree()
        self._set_status(f"Sorted {len(self._gwm_data)} games A→Z by {label}. Click Save order to write.")

    def _gwm_remove(self) -> None:
        idx = self._gwm_selected_index()
        if idx < 0:
            self._set_status("Select a game to remove.")
            return
        game_name = self._gwm_data[idx]["name"]
        system = self._gwm_loaded_system or self._gwm_system_var.get().strip()
        apply_ = self._global_apply_var.get()
        rm_pc = getattr(self, "_gwm_remove_pclauncher_var", None) and self._gwm_remove_pclauncher_var.get()

        if apply_ and not self.messagebox.askyesno(
            "Remove game?",
            f"Remove '{game_name}' from the {system} wheel database?\n\n"
            + ("The matching PCLauncher INI will also be deleted, after a backup. " if rm_pc else "")
            + "The game's files and media stay, so the next Sync DB to ROMs, or Scan and add new "
            "games, puts it back on the wheel. To keep it off, also add it under "
            "Maintenance > Ignore list.",
        ):
            return

        options = (["--apply"] if apply_ else []) + ["--verbose"]
        if rm_pc:
            options.append("--remove-pclauncher")

        def _on_done(rc: int) -> None:
            if not apply_:
                return
            if rm_pc:
                self._gwm_remove_pclauncher_var.set(False)   # for this game, not the next one
            if rc != 0 or self._gwm_loaded_system != system:
                return
            # Search by name in case the user reordered during the CLI run.
            for i, entry in enumerate(self._gwm_data):
                if entry["name"] == game_name:
                    self._gwm_data.pop(i)
                    break
            self._gwm_repopulate_tree()
            count = len(self._gwm_data)
            self._gwm_count_label.configure(text=f"{count} game{'s' if count != 1 else ''}")

        self._run_cli("spindoctor", _with_names(["game", "remove", "--system", system], [game_name], options),
                      on_complete=_on_done)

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

    def _refresh_rename_games(self) -> None:
        self._fill_game_combo(
            self._rename_system_var.get().strip(),
            getattr(self, "_rename_game_combo", None), self._rename_game_var,
        )
        self._gwm_pick_game()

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

    def _refresh_madd_games(self) -> None:
        self._fill_game_combo(
            self._madd_system_var.get().strip(),
            getattr(self, "_madd_game_combo", None), self._madd_game_var,
        )

    def _refresh_ignore_games(self) -> None:
        self._fill_game_combo(
            self._ignore_system_var.get().strip(),
            getattr(self, "_ignore_game_combo", None), self._ignore_game_var,
        )

    def _run_rename_or_clone(self, verb: str) -> None:
        """Shared dispatcher for the `rename` / `clone` buttons.

        Both CLI commands accept the same `--system / --game / --to`
        flag triple; only the verb differs.
        """
        sys_ = self._rename_system_var.get().strip()
        game = self._rename_game_var.get().strip()
        to = self._rename_to_var.get().strip()
        if not (sys_ and game and to):
            self._flash_validation(
                "Pick a system, select a game, and fill in New name."
            )
            return
        args = [verb, "--system", sys_, "--game", game, "--to", to]
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", args)
            return
        args.append("--apply")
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
                self._run_cli("spindoctor", args)

        # What stopped the plan stops the command too, and a preview says what it is.
        self._run_background(warnings, ask, lambda _exc: self._run_cli("spindoctor", args[:-1]))

    def _run_add_system(self, pc: bool) -> None:
        name = self._systems_name_var.get().strip()
        if not name:
            self._flash_validation(
                "Type a system name (e.g. 'Nintendo Entertainment "
                "System' or 'PC Games') first."
            )
            return
        args = []
        if self._systems_no_sys_media_var.get():
            args.append("--no-system-media")
        if self._systems_no_game_media_var.get():
            args.append("--no-game-media")
        if pc:
            # The CLI's title-review step calls input() on each game.
            # The GUI can't satisfy stdin, so always auto-accept the
            # proposed title. Users who want to curate titles can run
            # `spindoctor pc-rename <system>` from a terminal.
            args.append("--no-interactive")
            if getattr(self, "_add_pc_overwrite_var", None) and self._add_pc_overwrite_var.get():
                args.append("--overwrite-pclauncher")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", _with_names(["add-pc-system" if pc else "add-system"], [name], args))

    def _run_pc_rename(self) -> None:
        system = self._systems_old_var.get().strip()
        if not system:
            self._flash_validation(
                "Pick a PC system in the sidebar first."
            )
            return
        # Use add-pc-system with --no-menu/--no-system-media/--no-game-media so
        # only the database XML and PCLauncher INIs are updated (the wheel entry
        # and system artwork were already set up when the system was first added).
        # --no-interactive auto-accepts proposed titles so stdin is never needed.
        args = ["--no-menu", "--no-system-media", "--no-game-media", "--no-interactive"]
        if self._global_apply_var.get():
            args.append("--apply")
        if getattr(self, "_pc_overwrite_var", None) and self._pc_overwrite_var.get():
            args.append("--overwrite-pclauncher")

        def checked(pc_systems):
            if system not in pc_systems:
                self._flash_validation(
                    f"{system} is not configured to use PCLauncher. "
                    "Pick a PC system in the sidebar. For ROM-based systems, "
                    "use Metadata & Media > Sync DB to ROMs."
                )
                return
            self._run_cli("spindoctor", _with_names(["add-pc-system"], [system], args))

        self._run_background(
            lambda: self._cli_json(["systems", "--pc-only", "--json"]),
            checked,
            lambda exc: self._flash_validation(f"Could not check PC systems: {exc}"),
        )

    # ── LEDBlinky tab ─────────────────────────────────────────────────────────

    def _build_ledblinky_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 3 — MAME: Generate, Normalize & Sync Players ────────────────
        gen_frame = self.ttk.LabelFrame(
            frame, text="MAME controls and colors",
        )
        gen_frame.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        gen_frame.columnconfigure(1, weight=1)

        self._help_text(
            gen_frame,
            text="Full MAME Setup generates missing wheel-game entries and syncs player colors. Existing entries stay unless Overwrite is checked. Normalize Colors.ini is only for legacy hex Colors.ini files. Re-run setup after adding games; Prune archives entries absent from every wheel. Writes are backed up automatically. Audit shows missing control data.",
        ).grid(row=0, column=0, columnspan=4, sticky="ew", padx=6, pady=(6, 4))

        self._led_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            gen_frame, text="Overwrite existing entries (Generate step only)",
            variable=self._led_overwrite_var,
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=2)
        self._led_all_roms_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            gen_frame, text="Every MAME ROM file, not just wheel games",
            variable=self._led_all_roms_var,
        ).grid(row=1, column=2, columnspan=2, sticky="w", padx=6, pady=2)

        # Chain button — runs 3a + 3c via ledblinky setup
        gen_chain_row = self.ttk.Frame(gen_frame)
        gen_chain_row.grid(row=2, column=0, columnspan=4, sticky="w",
                           padx=6, pady=(6, 2))
        self.ttk.Button(
            gen_chain_row, text="Run full MAME setup",
            command=self._run_led_setup,
        ).pack(side="left")

        # Individual step buttons
        gen_btn_row = self.ttk.Frame(gen_frame)
        gen_btn_row.grid(row=3, column=0, columnspan=4, sticky="w",
                         padx=6, pady=(2, 4))
        self.ttk.Button(
            gen_btn_row, text="Generate controls and colors",
            command=self._run_led_generate,
        ).pack(side="left")
        self.ttk.Button(
            gen_btn_row, text="Normalize Colors.ini",
            command=self._run_color_normalize,
        ).pack(side="left", padx=(8, 0))
        self.ttk.Button(
            gen_btn_row, text="Sync player colors",
            command=self._run_led_sync_players,
        ).pack(side="left", padx=(8, 0))
        self.ttk.Button(
            gen_btn_row, text="Audit wheel coverage",
            command=self._run_led_audit,
        ).pack(side="left", padx=(8, 0))
        self.ttk.Button(
            gen_btn_row, text="Prune unused entries",
            command=self._run_led_prune,
        ).pack(side="left", padx=(8, 0))

        # Inspect ROM row
        gen_inspect_row = self.ttk.Frame(gen_frame)
        gen_inspect_row.grid(row=4, column=0, columnspan=4, sticky="w",
                             padx=6, pady=(2, 4))
        self.ttk.Label(gen_inspect_row, text="Inspect ROM:").pack(side="left")
        self._led_inspect_rom_var = self.tk.StringVar()
        self.ttk.Entry(
            gen_inspect_row, textvariable=self._led_inspect_rom_var, width=20,
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            gen_inspect_row, text="Inspect",
            command=self._run_led_inspect_rom,
        ).pack(side="left", padx=(6, 0))


        # ── Fill Defaults ────────────────────────────────────────────────────
        fd_frame = self.ttk.LabelFrame(
            frame, text="Fill default colors (MAME wheels)",
        )
        fd_frame.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        fd_frame.columnconfigure(1, weight=1)

        self._help_text(
            fd_frame,
            text="Add default colors for MAME games without LED mappings so their buttons stay lit. Run full MAME setup first: it gives new games their real buttons and colors, but skips games that are filled already. LEDBlinky uses these colors only for wheels with MAME in the name. For any other wheel, run ledblinky profiles on the Console page.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(6, 4))

        self.ttk.Label(fd_frame, text="Wheel").grid(
            row=1, column=0, sticky="w", padx=6, pady=2,
        )
        self._fd_system_var = self.tk.StringVar(value="")
        self._fd_system_combo = self.ttk.Combobox(
            fd_frame, textvariable=self._fd_system_var, width=24,
        )
        self._fd_system_combo.grid(row=1, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Label(
            fd_frame,
            text="(leave blank = all wheels incl. Favorites / Recently Played)",
            foreground=_FG_DIM,
        ).grid(row=1, column=2, sticky="w", padx=(0, 6))

        self.ttk.Label(fd_frame, text="Default color").grid(
            row=2, column=0, sticky="w", padx=6, pady=2,
        )
        self._fd_color_var = self.tk.StringVar(value="White")
        self._fd_color_combo = self.ttk.Combobox(
            fd_frame, textvariable=self._fd_color_var, width=16, state="readonly",
        )
        self._fd_color_combo.grid(row=2, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Button(
            fd_frame, text="Refresh colors",
            command=self._reread_colors,
        ).grid(row=2, column=2, sticky="w", padx=(0, 4), pady=2)

        self.ttk.Label(fd_frame, text="Buttons (1-8)").grid(
            row=3, column=0, sticky="w", padx=6, pady=2,
        )
        self._fd_buttons_var = self.tk.StringVar(value="6")
        self.ttk.Spinbox(
            fd_frame, textvariable=self._fd_buttons_var,
            from_=1, to=8, width=5,
        ).grid(row=3, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Label(
            fd_frame, text="per player", foreground=_FG_DIM,
        ).grid(row=3, column=2, sticky="w", padx=(0, 6))

        self.ttk.Label(fd_frame, text="Players (1-4)").grid(
            row=4, column=0, sticky="w", padx=6, pady=2,
        )
        self._fd_players_var = self.tk.StringVar(value="1")
        self.ttk.Spinbox(
            fd_frame, textvariable=self._fd_players_var,
            from_=1, to=4, width=5,
        ).grid(row=4, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Label(
            fd_frame,
            text="P1–P4 blocks, all mirrored to same color",
            foreground=_FG_DIM,
        ).grid(row=4, column=2, sticky="w", padx=(0, 6))

        self.ttk.Label(fd_frame, text="Admin buttons").grid(
            row=5, column=0, sticky="w", padx=6, pady=2,
        )
        _fd_admin_inner = self.ttk.Frame(fd_frame)
        _fd_admin_inner.grid(row=5, column=1, columnspan=2, sticky="w",
                             padx=6, pady=2)
        self._fd_admin_buttons_var = self.tk.StringVar(value="0")
        self.ttk.Spinbox(
            _fd_admin_inner, textvariable=self._fd_admin_buttons_var,
            from_=0, to=12, width=5,
        ).grid(row=0, column=0, sticky="w")
        self.ttk.Label(_fd_admin_inner, text="  Color:").grid(
            row=0, column=1, sticky="w",
        )
        self._fd_admin_color_var = self.tk.StringVar(value="White")
        self._fd_admin_color_combo = self.ttk.Combobox(
            _fd_admin_inner, textvariable=self._fd_admin_color_var,
            width=14, state="readonly",
        )
        self._fd_admin_color_combo.grid(row=0, column=2, sticky="w", padx=(4, 0))
        self.ttk.Label(
            _fd_admin_inner,
            text="  (0 = none; they go on the player after the last one)",
            foreground=_FG_DIM,
        ).grid(row=0, column=3, sticky="w", padx=(4, 0))

        # Override options
        _fd_override_inner = self.ttk.Frame(fd_frame)
        _fd_override_inner.grid(row=6, column=0, columnspan=3, sticky="w",
                                padx=6, pady=(4, 2))
        self._fd_override_uniform_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            _fd_override_inner,
            text="Override existing entries if all buttons are the same color",
            variable=self._fd_override_uniform_var,
        ).grid(row=0, column=0, sticky="w")
        self.ttk.Label(
            _fd_override_inner,
            text="  (mixed-color entries are never touched)",
            foreground=_FG_DIM,
        ).grid(row=0, column=1, sticky="w")

        self._fd_no_add_keys_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            _fd_override_inner,
            text="Don't add new keys when overriding",
            variable=self._fd_no_add_keys_var,
        ).grid(row=1, column=0, sticky="w")
        self.ttk.Label(
            _fd_override_inner,
            text="  (only update values of existing keys)",
            foreground=_FG_DIM,
        ).grid(row=1, column=1, sticky="w")

        self.ttk.Button(
            fd_frame, text="Fill default colors",
            command=self._run_fill_defaults,
        ).grid(row=7, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 8))

        # ── Step 3 — Randomize Entry Colors ─────────────────────────────────
        rz_frame = self.ttk.LabelFrame(frame, text="Randomize colors")
        rz_frame.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        rz_frame.columnconfigure(1, weight=1)

        self._help_text(
            rz_frame,
            text="Randomize existing button/joystick colors per game, with separate coin/start colors. Games with several colors keep several, and dark buttons stay dark. If entries are skipped, run Normalize Colors.ini in the MAME section. Leave Seed blank for a new shuffle, or use an integer to repeat it.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(6, 4))

        self.ttk.Label(rz_frame, text="Seed (optional)").grid(
            row=1, column=0, sticky="w", padx=6, pady=2,
        )
        self._rz_seed_var = self.tk.StringVar(value="")
        self.ttk.Entry(
            rz_frame, textvariable=self._rz_seed_var, width=12,
        ).grid(row=1, column=1, sticky="w", padx=6, pady=2)

        self.ttk.Button(
            rz_frame, text="Randomize colors",
            command=self._run_randomize_entry_colors,
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 8))

        # ── One color for a wheel or game ────────────────────────────────────
        # The opposite of Randomize: every lit button of the wheel / game in
        # one palette color (ledblinky colors unify). Only colors change.
        uc_frame = self.ttk.LabelFrame(frame, text="One color for a wheel or game")
        uc_frame.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        uc_frame.columnconfigure(1, weight=1)

        self._help_text(
            uc_frame,
            text="Light every lit button of a wheel, one game or every wheel in one color. Only colors change: no button is lit or turned off, and dark buttons stay dark. Restart LEDBlinky to see it.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(6, 4))

        self.ttk.Label(uc_frame, text="Wheel").grid(row=1, column=0, sticky="w", padx=6, pady=2)
        self._uc_system_var = self.tk.StringVar(value=_UC_EVERY_WHEEL)
        self._uc_system_combo = self.ttk.Combobox(
            uc_frame, textvariable=self._uc_system_var, width=30, state="readonly",
            values=[_UC_EVERY_WHEEL],
        )
        self._uc_system_combo.grid(row=1, column=1, sticky="w", padx=6, pady=2)
        self._uc_system_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._refresh_unify_games(), add=True,
        )

        self.ttk.Label(uc_frame, text="Game").grid(row=2, column=0, sticky="w", padx=6, pady=2)
        self._uc_game_var = self.tk.StringVar(value=_UC_EVERY_GAME)
        self._uc_game_combo = self.ttk.Combobox(
            uc_frame, textvariable=self._uc_game_var, width=40,
            values=[_UC_EVERY_GAME],
        )
        self._uc_game_combo.grid(row=2, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Label(
            uc_frame, text="(a game gets its own copy of the wheel's buttons)",
            foreground=_FG_DIM,
        ).grid(row=2, column=2, sticky="w", padx=(0, 6))
        self._last_game_button(uc_frame, "_uc_game_combo").grid(row=3, column=2, sticky="w")

        self.ttk.Label(uc_frame, text="Color").grid(row=3, column=0, sticky="w", padx=6, pady=2)
        self._uc_color_var = self.tk.StringVar(value="White")
        self._uc_color_combo = self.ttk.Combobox(
            uc_frame, textvariable=self._uc_color_var, width=16, state="readonly",
        )
        self._uc_color_combo.grid(row=3, column=1, sticky="w", padx=6, pady=2)

        self._uc_keep_admin_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            uc_frame, text="Leave the in-game Exit / Pause / Select colors as they are",
            variable=self._uc_keep_admin_var,
        ).grid(row=4, column=0, columnspan=3, sticky="w", padx=6, pady=2)

        self.ttk.Button(
            uc_frame, text="Make them one color",
            command=self._run_unify_colors,
        ).grid(row=5, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 8))

        # ── Step 4 — Admin Button Colors ─────────────────────────────────────
        # In-game admin buttons — the always-on Exit/Pause/Select LEDs lit
        # DURING gameplay, driven by the UI_* controls in LEDBlinkyControls.xml.
        # (The old Colors.ini "P3 admin buttons" block was removed: on cabinets
        # like this one — where admin buttons are UI controls, not a player slot
        # — it had no in-game effect. The `ledblinky admin-buttons set` CLI
        # command still exists for cabinets that do map admin to a player slot.)
        ab_frame = self.ttk.LabelFrame(
            frame, text="In-game admin buttons (Exit / Pause / Select)",
        )
        ab_frame.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(12, 0))

        self._help_text(
            ab_frame,
            text="Choose in-game Exit, Pause and Select colors, or off (dark). Select one console or all consoles, and optionally one game. Restart LEDBlinky to reload.",
        ).grid(row=0, column=0, columnspan=9, sticky="ew", padx=6, pady=(6, 6))

        self._led_ingame_vars = {}
        self._led_ingame_combos = {}
        for i, (friendly, label) in enumerate(
            (("exit", "Exit"), ("pause", "Pause"), ("select", "Select")),
        ):
            self.ttk.Label(ab_frame, text=f"{label}:").grid(
                row=1, column=i * 2, sticky="e", padx=(8 if i == 0 else 4, 2), pady=2,
            )
            var = self.tk.StringVar(value="(leave unchanged)")
            combo = self.ttk.Combobox(ab_frame, textvariable=var, width=14, state="readonly")
            combo.grid(row=1, column=i * 2 + 1, sticky="w", padx=(0, 4), pady=2)
            self._led_ingame_vars[friendly] = var
            self._led_ingame_combos[friendly] = combo

        # Secondary (optional) row — Search / mouse buttons. These aren't their
        # own LED control (their key rides on another admin control), so they
        # can only be turned off (dark) or on (lit, in the Pause control's
        # color), not independently colored.
        self.ttk.Label(
            ab_frame, text="Search / mouse (optional):", foreground=_FG_DIM,
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=(8, 2), pady=(4, 0))
        self._led_ingame_off_vars = {}
        for i, (friendly, label) in enumerate(
            (("search", "Search"), ("lmouse", "Left Mouse"), ("rmouse", "Right Mouse")),
        ):
            self.ttk.Label(ab_frame, text=f"{label}:").grid(
                row=3, column=i * 2, sticky="e", padx=(8 if i == 0 else 4, 2), pady=2,
            )
            v = self.tk.StringVar(value="(leave unchanged)")
            self.ttk.Combobox(
                ab_frame, textvariable=v, width=13, state="readonly",
                values=["(leave unchanged)", "off (dark)", "on (lit)"],
            ).grid(row=3, column=i * 2 + 1, sticky="w", padx=(0, 4), pady=2)
            self._led_ingame_off_vars[friendly] = v

        # Console scope: apply to all consoles, or just one (per-console
        # coloration). Populated from LEDBlinkyControls.xml on refresh.
        self.ttk.Label(ab_frame, text="Console:").grid(
            row=4, column=0, sticky="e", padx=(8, 2), pady=2,
        )
        self._led_ingame_emu_var = self.tk.StringVar(value="(all consoles)")
        self._led_ingame_emu_combo = self.ttk.Combobox(
            ab_frame, textvariable=self._led_ingame_emu_var, width=22, state="readonly",
            values=["(all consoles)"],
        )
        self._led_ingame_emu_combo.grid(row=4, column=1, columnspan=2, sticky="w",
                                        padx=(0, 4), pady=2)
        self.ttk.Button(
            ab_frame, text="Refresh consoles / colors",
            command=self._reread_colors,
        ).grid(row=4, column=3, sticky="w", padx=(4, 4), pady=2)

        # Optional one-game scope (needs a console): the game gets its own
        # copy of the console's DEFAULT group, so only it changes.
        self.ttk.Label(ab_frame, text="Game:").grid(
            row=5, column=0, sticky="e", padx=(8, 2), pady=2,
        )
        self._led_ingame_game_var = self.tk.StringVar(value="")
        self.ttk.Entry(
            ab_frame, textvariable=self._led_ingame_game_var, width=30,
        ).grid(row=5, column=1, columnspan=2, sticky="w", padx=(0, 4), pady=2)
        self.ttk.Label(
            ab_frame, text="(optional, as the wheel lists it)", foreground=_FG_DIM,
        ).grid(row=5, column=3, columnspan=3, sticky="w", padx=(4, 4), pady=2)

        self._led_ingame_add_missing_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(
            ab_frame, text="Light a button in games that have no control for it yet",
            variable=self._led_ingame_add_missing_var,
        ).grid(row=6, column=0, columnspan=6, sticky="w", padx=6, pady=2)

        self.ttk.Button(
            ab_frame, text="Apply in-game admin buttons",
            command=self._run_admin_leds,
        ).grid(row=7, column=0, columnspan=4, sticky="w", padx=6, pady=(6, 8))

        # ── Step 5 — Brightness ───────────────────────────────────────────────
        br2_frame = self.ttk.LabelFrame(frame, text="Brightness")
        br2_frame.grid(row=8, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        br2_frame.columnconfigure(1, weight=1)

        self._help_text(
            br2_frame,
            text="Dim every color by the same share: 100% is your own colors, 50% is half as bright, 10% is dim, and 0% turns the lights off.",
        ).grid(row=0, column=0, columnspan=4, sticky="ew", padx=6, pady=(6, 4))

        self.ttk.Label(br2_frame, text="Brightness %").grid(
            row=1, column=0, sticky="w", padx=6, pady=4,
        )
        self._led_brightness_var = self.tk.IntVar(value=100)
        self.ttk.Scale(
            br2_frame, from_=0, to=100,
            variable=self._led_brightness_var, orient="horizontal",
            command=lambda _: self._led_brightness_label.config(
                text=f"{self._led_brightness_var.get()}%"
            ),
        ).grid(row=1, column=1, sticky="ew", padx=6, pady=4)
        self._led_brightness_label = self.ttk.Label(br2_frame, text="100%", width=6)
        self._led_brightness_label.grid(row=1, column=2, sticky="w", padx=(0, 6))

        self.ttk.Button(
            br2_frame, text="Scale brightness",
            command=self._run_led_brightness,
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 8))

        # ── Step 6 — Settings.ini Patch ───────────────────────────────────────
        sp_frame = self.ttk.LabelFrame(frame, text="Settings.ini (one-time setup)")
        sp_frame.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        sp_frame.columnconfigure(1, weight=1)

        self._help_text(
            sp_frame,
            text="Set animations for frontend browsing and unused in-game buttons.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(6, 4))

        self.ttk.Label(sp_frame, text="FE active animation").grid(
            row=1, column=0, sticky="w", padx=6, pady=2,
        )
        self._led_fe_lwa_var = self.tk.StringVar(value=_LWA_LEAVE_UNCHANGED)
        self._led_fe_lwa_combo = self.ttk.Combobox(
            sp_frame, textvariable=self._led_fe_lwa_var, width=36,
        )
        self._led_fe_lwa_combo.grid(row=1, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Button(
            sp_frame, text="Refresh list",
            command=self._refresh_led_lwa_list,
        ).grid(row=1, column=2, sticky="w", padx=(0, 6), pady=2)

        self._help_text(
            sp_frame,
            text="Frontend animation: blank uses static colors; Random picks an animation; Audio Animation follows audio. Refresh list loads files from your LEDBlinky folder.",
        ).grid(row=2, column=0, columnspan=3, sticky="ew", padx=6, pady=(0, 4))

        self.ttk.Label(sp_frame, text="Screen saver animation").grid(
            row=3, column=0, sticky="w", padx=6, pady=2,
        )
        self._led_ss_lwa_var = self.tk.StringVar(value=_LWA_LEAVE_UNCHANGED)
        self._led_ss_lwa_combo = self.ttk.Combobox(
            sp_frame, textvariable=self._led_ss_lwa_var, width=36,
        )
        self._led_ss_lwa_combo.grid(row=3, column=1, sticky="ew", padx=6, pady=2)

        self._help_text(
            sp_frame,
            text="Screen saver: blank disables animation; Random picks a file; "
                 "Random Montage combines files. Choose a file for a fixed animation, "
                 f"or {_LWA_LEAVE_UNCHANGED} to keep the saved setting.",
        ).grid(row=4, column=0, columnspan=3, sticky="ew", padx=6, pady=(0, 4))

        self.ttk.Label(sp_frame, text="In-game unused buttons").grid(
            row=5, column=0, sticky="w", padx=6, pady=2,
        )
        self._led_game_lwa_var = self.tk.StringVar(value=_LWA_LEAVE_UNCHANGED)
        self._led_game_lwa_combo = self.ttk.Combobox(
            sp_frame, textvariable=self._led_game_lwa_var, width=36,
        )
        self._led_game_lwa_combo.grid(row=5, column=1, sticky="ew", padx=6, pady=2)

        self._help_text(
            sp_frame,
            text="Unused in-game buttons: blank turns them off; Random or a file animates them. Applies to all games.",
        ).grid(row=6, column=0, columnspan=3, sticky="ew", padx=6, pady=(0, 4))

        self.ttk.Button(
            sp_frame, text="Patch Settings.ini",
            command=self._run_led_patch_settings,
        ).grid(row=7, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 8))

        # Populate .lwa list immediately if ledblinky_dir is already set
        self._refresh_led_lwa_list()

        # ── Overlay Hooks (one-time fix) ──────────────────────────────────────
        oh_frame = self.ttk.LabelFrame(
            frame, text="Overlay hook fix (one-time setup)",
        )
        oh_frame.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 0))
        oh_frame.columnconfigure(0, weight=1)

        self._help_text(
            oh_frame,
            text="Find and turn off LEDBlinky process hooks in HyperSpin's Search menu settings (the lines that start or stop LEDBlinky as the menu opens or closes). Writes to the configured HyperSpin folder, not the output folder.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(6, 4))

        oh_btn_row = self.ttk.Frame(oh_frame)
        oh_btn_row.grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=(2, 8))
        self.ttk.Button(
            oh_btn_row, text="Check overlay hooks",
            command=lambda: self._run_cli("spindoctor", ["ledblinky", "check"]),
        ).pack(side="left")
        self.ttk.Button(
            oh_btn_row, text="Fix overlay hooks",
            command=self._run_led_fix,
        ).pack(side="left", padx=(8, 0))

        # ── Color Definitions (advanced) ──────────────────────────────────────
        self._color_original_hex: str = ""   # set when a row is selected

        cd_frame = self.ttk.LabelFrame(
            frame, text="Color definitions (Color-RGB.ini)",
        )
        cd_frame.grid(row=9, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        cd_frame.columnconfigure(0, weight=1)

        self._help_text(
            cd_frame,
            text="Select a palette color to edit and rename it, or enter a new name and color to add one. Renames update Color-RGB.ini, Colors.ini and LEDBlinkyControls.xml together.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(6, 4))

        # Treeview + vertical scrollbar
        tree_outer = self.ttk.Frame(cd_frame)
        tree_outer.grid(row=1, column=0, columnspan=3, sticky="ew", padx=6, pady=(0, 2))
        tree_outer.columnconfigure(0, weight=1)

        _led_cols = ("name", "r", "g", "b", "hex")
        self._color_tree = self.ttk.Treeview(
            tree_outer, columns=_led_cols, show="headings",
            height=6, selectmode="browse",
        )
        for _col, _heading, _w, _stretch in [
            ("name", "Name",     110, True),
            ("r",    "R (0-48)",  70, False),
            ("g",    "G (0-48)",  70, False),
            ("b",    "B (0-48)",  70, False),
            ("hex",  "Hex",       86, False),
        ]:
            self._color_tree.heading(_col, text=_heading)
            self._color_tree.column(_col, width=_w, stretch=_stretch)
        _led_vsb = self._vertical_scrollbar(tree_outer, self._color_tree)
        self._color_tree.grid(row=0, column=0, sticky="nsew")
        _led_vsb.grid(row=0, column=1, sticky="ns")
        self._color_tree.bind("<<TreeviewSelect>>", self._on_color_tree_select)

        self.ttk.Button(
            cd_frame, text="Refresh list",
            command=self._reread_colors,
        ).grid(row=2, column=0, sticky="w", padx=6, pady=(2, 4))

        # Edit fields
        edit_f = self.ttk.Frame(cd_frame)
        edit_f.grid(row=3, column=0, columnspan=3, sticky="ew", padx=6, pady=2)

        self.ttk.Label(edit_f, text="New name:").grid(
            row=0, column=0, sticky="w", padx=(0, 4),
        )
        self._color_new_name_var = self.tk.StringVar()
        self.ttk.Entry(
            edit_f, textvariable=self._color_new_name_var, width=16,
        ).grid(row=0, column=1, sticky="w")

        self.ttk.Label(edit_f, text="New color (#RRGGBB):").grid(
            row=0, column=2, sticky="w", padx=(14, 4),
        )
        self._color_hex_var = self.tk.StringVar()
        self.ttk.Entry(
            edit_f, textvariable=self._color_hex_var, width=10,
        ).grid(row=0, column=3, sticky="w")

        # Plain tk.Label so background= is honored (ttk.Label uses styles)
        self._color_preview = self.tk.Label(
            edit_f, text="  ", background="#FFFFFF",
            relief="solid", width=3,
        )
        self._color_preview.grid(row=0, column=4, sticky="w", padx=(4, 0))
        self._color_hex_var.trace_add("write", self._update_color_preview)

        cd_btn_row = self.ttk.Frame(cd_frame)
        cd_btn_row.grid(row=4, column=0, columnspan=3, sticky="w", padx=6, pady=(2, 8))

        self.ttk.Button(
            cd_btn_row, text="Add new color",
            command=self._run_color_add,
        ).pack(side="left", padx=(0, 8))

        self.ttk.Button(
            cd_btn_row, text="Update and rename",
            command=self._run_color_edit,
        ).pack(side="left")

        # Populate immediately if ledblinky_dir is already configured
        self._refresh_color_list()

        # ── Backup / Restore ─────────────────────────────────────────────────
        br_frame = self.ttk.LabelFrame(frame, text="Back up and restore LEDBlinky files")
        br_frame.grid(row=10, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        br_frame.columnconfigure(1, weight=1)

        self.ttk.Label(br_frame, text="Backup folder").grid(
            row=0, column=0, sticky="w", padx=6, pady=2,
        )
        self._led_backup_dir_var = self._backup_dir_var()
        self.ttk.Entry(
            br_frame, textvariable=self._led_backup_dir_var, width=48,
        ).grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Button(
            br_frame, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._led_backup_dir_var, "Pick LEDBlinky backup folder",
            ),
        ).grid(row=0, column=2, sticky="w", padx=(0, 6), pady=2)

        self.ttk.Button(
            br_frame, text="Create backup",
            command=self._run_led_backup,
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 6))

        self.ttk.Separator(br_frame, orient="horizontal").grid(
            row=2, column=0, columnspan=3, sticky="ew", padx=6, pady=(0, 4),
        )

        self.ttk.Label(br_frame, text="Restore from").grid(
            row=3, column=0, sticky="w", padx=6, pady=2,
        )
        self._led_restore_path_var = self.tk.StringVar(value="")
        self._led_restore_given = ""
        self._reload_led_lists(load_config())     # fills it with the newest backup
        self.ttk.Entry(
            br_frame, textvariable=self._led_restore_path_var, width=48,
        ).grid(row=3, column=1, sticky="ew", padx=6, pady=2)
        self.ttk.Button(
            br_frame, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._led_restore_path_var, "Pick LEDBlinky backup to restore",
            ),
        ).grid(row=3, column=2, sticky="w", padx=(0, 6), pady=2)

        self.ttk.Button(
            br_frame, text="Restore backup",
            command=self._run_led_restore,
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 6))

        # ── LED Animations (.lwax) ───────────────────────────────────────────
        # Every control here runs a `ledblinky lwax` command; the theme list
        # comes from `lwax cute --list --json`.
        anim_frame = self.ttk.LabelFrame(
            frame, text="LED animations (.lwax)",
        )
        anim_frame.grid(row=11, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        anim_frame.columnconfigure(1, weight=1)

        self._help_text(
            anim_frame,
            text="Make animations for LEDBlinky. New animations go to the output folder's LEDBlinky\\lwax folder; the pattern library goes to Downloads\\spindoctor-lwax-patterns. Each new animation gets a flash check. For a calm animation with no flashing, pick a cute theme. Writing needs Apply.",
        ).grid(row=0, column=0, columnspan=4, sticky="ew", padx=6, pady=(6, 4))

        # Cute animation: a built-in theme, optionally recolored.
        self.ttk.Label(anim_frame, text="Cute theme:").grid(
            row=1, column=0, sticky="w", padx=6, pady=2)
        self._led_cute_theme_var = self.tk.StringVar()
        self._led_cute_theme_combo = self.ttk.Combobox(
            anim_frame, textvariable=self._led_cute_theme_var,
            state="readonly", width=48, values=[],
        )
        self._led_cute_theme_combo.grid(row=1, column=1, columnspan=3, sticky="ew", padx=6, pady=2)
        self._led_cute_theme_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._on_led_cute_theme_selected())
        self._led_cute_blurb = self._responsive_label(anim_frame, text="")
        self._led_cute_blurb.grid(row=2, column=1, columnspan=3, sticky="ew", padx=6)

        # One row per color slot (what the pattern uses it for beside it);
        # a pattern's unused slots are hidden.
        self._led_cute_slot_vars = []
        self._led_cute_slot_widgets = []
        self._led_cute_slot_meanings = []
        for i in range(3):
            label = self.ttk.Label(anim_frame, text=("Colors:", "Colors 2:", "Colors 3:")[i])
            var = self.tk.StringVar()
            entry = self.ttk.Entry(anim_frame, textvariable=var, width=40)
            meaning = self.ttk.Label(anim_frame, text="", foreground=_FG_DIM)
            label.grid(row=3 + i, column=0, sticky="w", padx=6, pady=2)
            entry.grid(row=3 + i, column=1, sticky="ew", padx=6, pady=2)
            meaning.grid(row=3 + i, column=2, columnspan=2, sticky="w", padx=(0, 6), pady=2)
            for widget in (label, entry, meaning):
                widget.grid_remove()
            self._led_cute_slot_vars.append(var)
            self._led_cute_slot_widgets.append((label, entry, meaning))
            self._led_cute_slot_meanings.append(meaning)

        cute_row = self.ttk.Frame(anim_frame)
        cute_row.grid(row=6, column=0, columnspan=4, sticky="w", padx=6, pady=(2, 2))
        self._led_cute_seed_label = self.ttk.Label(cute_row, text="Seed:")
        self._led_cute_seed_var = self.tk.StringVar()
        self._led_cute_seed_entry = self.ttk.Entry(
            cute_row, textvariable=self._led_cute_seed_var, width=8)
        self._led_cute_name_label = self.ttk.Label(cute_row, text="File name:")
        self._led_cute_name_label.pack(side="left")
        self._led_cute_name_var = self.tk.StringVar()
        self.ttk.Entry(cute_row, textvariable=self._led_cute_name_var, width=24).pack(
            side="left", padx=(6, 0))
        self.ttk.Button(
            cute_row, text="Make cute animation",
            command=self._run_led_lwax_cute,
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            cute_row, text="Reset colors",
            command=self._on_led_cute_theme_selected,
        ).pack(side="left", padx=(6, 0))
        self._responsive_label(
            anim_frame,
            text="Colors are hex (RRGGBB), separated by commas. Change any color to make a new colorway; leave File name blank to use the theme's name (or <theme>_custom once changed).",
        ).grid(row=7, column=0, columnspan=4, sticky="ew", padx=6, pady=(0, 4))

        self.ttk.Separator(anim_frame).grid(
            row=8, column=0, columnspan=4, sticky="ew", padx=6, pady=4)

        # Color fade: every lit control cycles through the colors together.
        self.ttk.Label(anim_frame, text="Fade colors:").grid(
            row=9, column=0, sticky="w", padx=6, pady=2)
        fade_row = self.ttk.Frame(anim_frame)
        fade_row.grid(row=9, column=1, columnspan=3, sticky="w", padx=6, pady=2)
        self._led_lwax_fade_var = self.tk.StringVar(value="FF0000,00FF00,0000FF")
        self.ttk.Entry(
            fade_row, textvariable=self._led_lwax_fade_var, width=28,
        ).pack(side="left")
        self.ttk.Label(fade_row, text="File name:").pack(side="left", padx=(6, 0))
        self._led_lwax_fade_name_var = self.tk.StringVar(value="fade")
        self.ttk.Entry(fade_row, textvariable=self._led_lwax_fade_name_var, width=16).pack(
            side="left", padx=(6, 0))
        self.ttk.Button(
            fade_row, text="Make fade",
            command=self._run_led_lwax_fade,
        ).pack(side="left", padx=(6, 0))

        # Button map test: each control lit a different named color.
        self.ttk.Label(anim_frame, text="Button map test:").grid(
            row=10, column=0, sticky="w", padx=6, pady=2)
        cal_row = self.ttk.Frame(anim_frame)
        cal_row.grid(row=10, column=1, columnspan=3, sticky="w", padx=6, pady=2)
        self._led_lwax_cal_labels_var = self.tk.StringVar()
        self.ttk.Entry(
            cal_row, textvariable=self._led_lwax_cal_labels_var, width=28,
        ).pack(side="left")
        self.ttk.Button(
            cal_row, text="Make test animation",
            command=self._run_led_lwax_calibrate,
        ).pack(side="left", padx=(6, 0))
        self._responsive_label(
            anim_frame,
            text="Control labels separated by commas (e.g. P1B1,P1B2); blank lights the admin row. The output lists which color went to which control, so you can see which physical button is which.",
        ).grid(row=11, column=0, columnspan=4, sticky="ew", padx=6, pady=(0, 4))

        # Pattern library: the whole batch.
        lib_row = self.ttk.Frame(anim_frame)
        lib_row.grid(row=12, column=0, columnspan=4, sticky="w", padx=6, pady=(2, 2))
        self.ttk.Button(
            lib_row, text="Make pattern library",
            command=self._run_led_lwax_batch,
        ).pack(side="left")
        self.ttk.Label(
            lib_row,
            text="  — about 280 animations, including every cute theme. Files you signed or changed are kept.",
            foreground=_FG_DIM,
        ).pack(side="left")

        self.ttk.Separator(anim_frame).grid(
            row=13, column=0, columnspan=4, sticky="ew", padx=6, pady=4)

        # Flash check: read-only, so it runs whether or not Apply is on.
        self.ttk.Label(anim_frame, text="Flash check folder:").grid(
            row=14, column=0, sticky="w", padx=6, pady=2)
        self._led_lwax_check_var = self.tk.StringVar()
        self.ttk.Entry(
            anim_frame, textvariable=self._led_lwax_check_var, width=48,
        ).grid(row=14, column=1, sticky="ew", padx=6, pady=2)
        check_btns = self.ttk.Frame(anim_frame)
        check_btns.grid(row=14, column=2, columnspan=2, sticky="w", padx=(0, 6), pady=2)
        self.ttk.Button(
            check_btns, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._led_lwax_check_var, "Pick a folder of .lwax animations",
            ),
        ).pack(side="left")
        self.ttk.Button(
            check_btns, text="Check",
            command=self._run_led_lwax_flash_check,
        ).pack(side="left", padx=(6, 0))
        self._responsive_label(
            anim_frame,
            text="Rates each .lwax file in a folder (or one file, if you type its path) from worst to calmest: Strobe, Fast blink, Borderline, Fast motion, Smooth. Works on signed and unsigned files. Reads only.",
        ).grid(row=15, column=0, columnspan=4, sticky="ew", padx=6, pady=(0, 4))

        self._responsive_label(
            anim_frame,
            text="New animations must be signed before LEDBlinky loads them: open each in LEDBlinkyAnimationEditor (in LEDBlinky's Plugins\\LEDBlinky folder), choose Animation > Save As without editing, then copy the saved file into LEDBlinky's lwa folder and pick it in the Settings.ini section above.",
        ).grid(row=16, column=0, columnspan=4, sticky="ew", padx=6, pady=(2, 6))

        # Loaded the first time the picker is on screen, not while the page is
        # built: that runs the CLI, which a page nobody opens shouldn't cost.
        self._led_cute_data = None
        self._led_cute_loading = False
        self._led_cute_then: "Optional[Callable[[], None]]" = None
        self._led_cute_theme_combo.bind("<Map>", lambda _e: self._load_led_cute_themes(), add="+")
        self._led_cute_theme_combo.configure(postcommand=self._load_led_cute_themes)

        frame.columnconfigure(1, weight=1)
        return frame

    def _run_led_setup(self) -> None:
        """Run ledblinky setup (3a generate + 3c sync-players) in one step."""
        args = ["ledblinky", "setup"]
        if self._led_all_roms_var.get():
            args.append("--all-roms")
        if self._led_overwrite_var.get():
            args.append("--overwrite")
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _run_led_inspect_rom(self) -> None:
        """Run ledblinky inspect-rom to diagnose a specific ROM."""
        rom = self._led_inspect_rom_var.get().strip()
        if not rom:
            self._flash_validation("Enter a ROM name to inspect.")
            return
        self._run_cli("spindoctor", ["ledblinky", "inspect-rom", rom])

    def _run_led_generate(self) -> None:
        # Every wheel that uses MAME ROM names; --all-roms for the MAME ROM folder.
        args = ["ledblinky", "generate"]
        if self._led_all_roms_var.get():
            args.append("--all-roms")
        if self._led_overwrite_var.get():
            args.append("--overwrite")
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _run_led_audit(self) -> None:
        args = ["ledblinky", "audit"]
        if self._led_all_roms_var.get():
            args.append("--all-roms")
        self._run_cli("spindoctor", args)

    def _run_led_prune(self) -> None:
        """Remove entries for games in no wheel (saved to the library first)."""
        args = ["ledblinky", "prune"]
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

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

    def _run_led_backup(self) -> None:
        target = self._led_backup_dir_var.get().strip()
        if not target:
            self._flash_validation(
                "Pick the folder where the backup should be written."
            )
            return
        args = ["backup", "create", "--target", target, "--include", "ledblinky"]
        if self._global_apply_var.get():
            args.append("--apply")
            self._led_restore_given = self._led_restore_path_var.get()     # to follow the new one
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _run_led_restore(self) -> None:
        backup_path = self._led_restore_path_var.get().strip()
        if not backup_path:
            self._flash_validation("Pick the backup folder to restore from.")
            return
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
        args = ["backup", "restore", "--backup", backup_path, "--include", "ledblinky", "--overwrite"]
        if self._global_apply_var.get():
            args.append("--apply")
            # The newest backup is then the copy of what this one replaces.
            self._led_restore_given = None
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

    def _refresh_led_lwa_list(self) -> None:
        """Populate the FE, screen saver, and in-game animation comboboxes from ledblinky_dir.

        Also reads Settings.ini and pre-selects each combobox to the currently
        configured value so the GUI reflects what is actually set on disk.
        """
        try:
            from . import ledblinky as lb
            cfg = load_config()
            lwa_files = lb.list_lwa_files(cfg)
            current = lb.read_ledblinky_settings_keys(cfg)
        except Exception:
            lwa_files = []
            current = {}
        # Blank (silence/static) and <Random> (LedBlinky's own "pick a
        # different animation each time" value) are always offered alongside
        # whatever .lwa/.lwax files are on disk. <Random Montage> (string
        # several animations together) and <Audio Animation> (sync to audio)
        # are additional literal values LedBlinky recognizes, but only for
        # specific keys per LedBlinky's own docs — Random Montage for the
        # screen saver, Audio Animation for FE active — so each combo only
        # pre-populates the one(s) that key actually supports; either can
        # still be typed into any combo by hand since they're editable.
        # Each also offers the "leave unchanged" sentinel, which is where a
        # box starts when its key can't be read from Settings.ini.
        base_values = [_LWA_LEAVE_UNCHANGED, "", "<Random>"] + lwa_files
        fe_values = [_LWA_LEAVE_UNCHANGED, "", "<Random>", "<Audio Animation>"] + lwa_files
        ss_values = [_LWA_LEAVE_UNCHANGED, "", "<Random>", "<Random Montage>"] + lwa_files
        self._led_fe_lwa_combo["values"] = fe_values
        if hasattr(self, "_led_ss_lwa_combo"):
            self._led_ss_lwa_combo["values"] = ss_values
        if hasattr(self, "_led_game_lwa_combo"):
            self._led_game_lwa_combo["values"] = base_values
        # Pre-select current values from Settings.ini.
        boxes = {"--fe-lwa": (self._led_fe_lwa_var, "FELWAFile"),
                 "--ss-lwa": (self._led_ss_lwa_var, "FEScreenSaverLWAFile"),
                 "--game-lwa": (self._led_game_lwa_var, "GamePlayLWAFile")}
        self._led_lwa_loaded = {}
        for option, (var, key) in boxes.items():
            self._led_lwa_loaded[option] = (var, current.get(key, _LWA_LEAVE_UNCHANGED))
            var.set(self._led_lwa_loaded[option][1])

    def _run_led_patch_settings(self) -> None:
        """Run ``ledblinky patch-settings`` for the boxes changed since they
        were filled in: LEDBlinky's own program may have changed the others."""
        args = ["ledblinky", "patch-settings"]
        for option, (var, loaded) in self._led_lwa_loaded.items():
            value = var.get().strip()
            # "<Random>" is a real value that goes into Settings.ini as it is
            # (see docs/cabinet-architecture-reference.md); only the
            # "(leave unchanged)" text isn't.
            if value not in (loaded.strip(), _LWA_LEAVE_UNCHANGED):
                args += [option, value]
        if len(args) == 2:
            self._flash_validation("Nothing to patch. Pick another animation first.")
            return
        apply = self._global_apply_var.get()
        if apply:
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda rc: self._refresh_led_lwa_list() if apply and rc == 0 else None,
        )

    # ── Color Definitions helpers ─────────────────────────────────────────────

    def _reread_colors(self) -> None:
        """A Refresh button: read the colors again, and say why there are none."""
        problem = self._refresh_color_list()
        if problem:
            self._flash_validation(problem)

    def _refresh_color_list(self, select: str = "") -> str:
        """Load Color-RGB.ini into the color list and the color pickers.

        The picked row stays picked, with what is typed for it, unless
        *select* names another. Returns why there are no colors, if so."""
        from . import ledblinky as lb

        cfg = load_config()
        self._led_files_shown = self._led_files(cfg)
        entries, problem = [], ""
        if not cfg.ledblinky_dir:
            problem = "No colors: the LEDBlinky folder isn't set in Setup."
        else:
            try:
                _, entries = lb.parse_color_rgb_ini(Path(cfg.ledblinky_dir) / lb.COLOR_RGB_NAME)
            except FileNotFoundError:
                problem = f"No colors: the LEDBlinky folder has no {lb.COLOR_RGB_NAME}."
            except Exception as exc:  # noqa: BLE001 - locked, or not a text file
                problem = f"No colors: {lb.COLOR_RGB_NAME} can't be read ({exc})."
            else:
                problem = "" if entries else f"No colors: {lb.COLOR_RGB_NAME} lists none."
        tree = self._color_tree
        color_names: list[str] = []
        for e in entries:
            if not e.name or e.name in color_names:
                continue        # a hand-edited file can have a name twice
            row = (e.name, e.r, e.g, e.b, e.to_hex())
            if tree.exists(e.name):
                tree.item(e.name, values=row)
                tree.move(e.name, "", len(color_names))
            else:
                tree.insert("", len(color_names), iid=e.name, values=row)
            color_names.append(e.name)
        tree.delete(*[row for row in tree.get_children() if row not in color_names])
        if problem:
            tree.insert("", "end", iid=_NO_COLORS_ROW, values=(problem, "", "", "", ""))
        if select in color_names:
            tree.selection_set(select)
            tree.see(select)
            self._on_color_tree_select()
        elif self._picked_color():
            hex_now = tree.set(self._picked_color(), "hex").lstrip("#")
            if self._color_hex_var.get().strip().lstrip("#") == self._color_original_hex:
                self._color_hex_var.set(hex_now)
            self._color_original_hex = hex_now
        # Also populate the Fill Defaults color dropdowns (default + admin)
        dark = lb._dark_color_test(cfg) if entries else None
        lit_names = [n for n in color_names if not dark(n)]
        uc_combo = getattr(self, "_uc_color_combo", None)
        if uc_combo is not None:
            # One color: only colors that light (Black would dim every button).
            uc_combo["values"] = lit_names
            if lit_names and self._uc_color_var.get() not in lit_names:
                self._uc_color_var.set("White" if "White" in lit_names else lit_names[0])
        for combo_attr, var_attr in (
            ("_fd_color_combo", "_fd_color_var"),
            ("_fd_admin_color_combo", "_fd_admin_color_var"),
        ):
            combo = getattr(self, combo_attr, None)
            var = getattr(self, var_attr, None)
            if combo is not None and var is not None:
                combo["values"] = color_names
                if color_names and var.get() not in color_names:
                    var.set("White" if "White" in color_names else color_names[0])

        # In-game admin LED combos: leave-unchanged + off + every palette color.
        for combo in getattr(self, "_led_ingame_combos", {}).values():
            combo["values"] = ["(leave unchanged)", "off (dark)"] + color_names
        # Console scope dropdown: (all) + every emulator in LEDBlinkyControls.xml.
        emu_combo = getattr(self, "_led_ingame_emu_combo", None)
        if emu_combo is not None:
            try:
                emus = lb.list_admin_led_emulators(cfg)
            except Exception:
                emus = []
            emu_combo["values"] = ["(all consoles)"] + emus
        return problem

    def _picked_color(self) -> str:
        """The name of the color picked in the list. Its row id, because Tk
        gives a name such as 007 back as a number."""
        sel = self._color_tree.selection()
        return sel[0] if sel and sel[0] != _NO_COLORS_ROW else ""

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
            on_complete=lambda rc: self._refresh_color_list(name) if apply and rc == 0 else None,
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
            on_complete=lambda rc: self._refresh_color_list(new_name) if apply and rc == 0 else None,
        )

    def _run_color_normalize(self) -> None:
        """Run ``ledblinky colors normalize`` to convert hex entries to named format."""
        args = ["ledblinky", "colors", "normalize"]
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda rc: self._refresh_color_list() if rc == 0 else None,
        )

    def _run_led_sync_players(self) -> None:
        """Mirror P1 colors to all additional players (P2, P3, P4, …) based on controls.ini."""
        args = ["ledblinky", "colors", "sync-players"]
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        self._run_cli("spindoctor", args)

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
        system = self._fd_system_var.get().strip()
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

    def _run_randomize_entry_colors(self) -> None:
        """Run ``ledblinky colors randomize`` to assign random colors per game."""
        args = ["ledblinky", "colors", "randomize"]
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
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", args)
            return

        def count():
            from . import ledblinky as lb
            return lb.randomize_entry_colors(load_config())

        def question(result):
            n, wheels = result.sections_updated, len(result.wheels)
            where = f", used by {self._wheels(wheels)}," if wheels else ""
            return n and (f"{self._games(n)} in Colors.ini{where} will get new random colors, including any you "
                          "colored yourself.")

        self._ask_then_run("Randomize colors?", count, question, args)

    def _run_admin_leds(self) -> None:
        """Run ``ledblinky admin-leds set`` for the in-game admin LEDs."""
        args = ["ledblinky", "admin-leds", "set"]
        for friendly, var in self._led_ingame_vars.items():
            value = var.get().strip()
            if not value or value == "(leave unchanged)":
                continue
            cli_value = "off" if value == "off (dark)" else value
            args += [f"--{friendly}", cli_value]
        # Optional secondary-row Search / mouse on|off toggles.
        for friendly, var in self._led_ingame_off_vars.items():
            choice = var.get().strip()
            if choice.startswith("off"):
                args.append(f"--{friendly}-off")
            elif choice.startswith("on"):
                args.append(f"--{friendly}-on")
        if len(args) == 3:
            self._flash_validation(
                "Pick a color, off, or on for at least one button.",
            )
            return
        emu = self._led_ingame_emu_var.get().strip()
        game = getattr(self, "_led_ingame_game_var", None)
        game = game.get().strip() if game is not None else ""
        if game and (not emu or emu == "(all consoles)"):
            self._flash_validation("Pick the game's console first, then the game.")
            return
        if emu and emu != "(all consoles)":
            args += ["--emulator", emu]
        if game:
            args += ["--game", game]
        add_missing = getattr(self, "_led_ingame_add_missing_var", None)
        if add_missing is not None and add_missing.get():
            args.append("--add-missing")
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli("spindoctor", args)

    def _refresh_unify_games(self) -> None:
        """Fill the one-color Game picker with the chosen wheel's games."""
        system = self._uc_system_var.get().strip()
        games: list[str] = []
        if system and system != _UC_EVERY_WHEEL:
            try:
                cfg = load_config()
                games = list(self._database_summary(system, cfg.databases_dir)[0])
            except Exception:  # noqa: BLE001 - missing / bad XML: no game list
                games = []
        self._uc_game_combo["values"] = [_UC_EVERY_GAME] + sorted(games, key=str.lower)
        self._uc_game_var.set(_UC_EVERY_GAME)

    def _run_unify_colors(self) -> None:
        """Run ``ledblinky colors unify`` for the chosen wheel / game."""
        color = self._uc_color_var.get().strip()
        if not color:
            self._flash_validation("Pick a color.")
            return
        system = self._uc_system_var.get().strip()
        if system.endswith(_NOT_IN_WHEEL_SUFFIX):
            system = system[: -len(_NOT_IN_WHEEL_SUFFIX)]
        game = self._uc_game_var.get().strip()
        if game == _UC_EVERY_GAME:
            game = ""
        if system == _UC_EVERY_WHEEL:
            system = ""
        if game and not system:
            self._flash_validation("Pick the game's wheel first, then the game.")
            return
        args = ["ledblinky", "colors", "unify", "--color", color]
        if system:
            args += ["--system", system]
        if game:
            args += ["--game", game]
        keep_admin = self._uc_keep_admin_var.get()
        if keep_admin:
            args.append("--keep-admin")
        if self._global_apply_var.get():
            args.append("--apply")
        if self._global_verbose_var.get():
            args.append("--verbose")
        if game or not self._global_apply_var.get():
            self._run_cli("spindoctor", args)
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

        self._ask_then_run("Make them one color?", count, question, args)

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
        self._when_shown("Test games", self._refresh_test_results)
        cfg = load_config()
        frame = self.ttk.Frame(parent, padding=12)
        self._help_text(
            frame,
            text=("Launches each picked game through RocketLauncher, the way HyperSpin does, lets it "
                  "run, and judges it: it didn't start or closed by itself, an error pop-up, a Windows "
                  "crash report, not responding, errors in RocketLauncher's log, or a black screen. "
                  "With Apply changes off, Show games lists the picked games with their file check "
                  "and doctor notes and launches nothing."),
        ).pack(fill="x", pady=(0, 4))
        self._test_warning = self.ttk.Label(
            frame, style="Warn.TLabel", justify="left", wraplength=self._px(860),
            text=("Games open full screen: leave the cabinet alone while a test runs. "
                  "RocketLauncher's play statistics are put back after every game, so test "
                  "launches stay out of Recently Played and Most Played. Stop after this game "
                  "lets the open game finish its test first; Stop closes it at once."),
        )
        self._test_warning.pack(anchor="w", pady=(0, 8))

        # A run the Stop button or a crash ended before it could tidy up.
        self._test_banner = self.ttk.Frame(frame)
        self._test_banner_label = self.ttk.Label(
            self._test_banner, style="Warn.TLabel", justify="left", wraplength=self._px(700),
        )
        self._test_banner_label.pack(side="left")
        self.ttk.Button(self._test_banner, text="Recover now",
                        command=self._test_recover).pack(side="left", padx=8)

        pick = self.ttk.LabelFrame(frame, text="Games to test")
        pick.pack(fill="x", pady=(0, 8))
        sys_row = self.ttk.Frame(pick)
        sys_row.pack(fill="x", padx=6, pady=(4, 4))
        self._test_system_var = self.tk.StringVar()
        self._test_all_var = self.tk.BooleanVar(value=False)
        self._sidebar_system_row(sys_row, self._test_system_var,
                                 all_var=self._test_all_var).pack(side="left")
        self.ttk.Checkbutton(sys_row, text="All systems", variable=self._test_all_var).pack(
            side="left", padx=6)

        grid = self.ttk.Frame(pick)
        grid.pack(fill="x", padx=6, pady=(0, 4))
        self.ttk.Label(grid, text="Genre").grid(row=0, column=0, sticky="w", pady=2)
        self._test_genre_var = self.tk.StringVar()
        self._test_genre_combo = self.ttk.Combobox(grid, textvariable=self._test_genre_var, width=32)
        self._test_genre_combo.grid(row=0, column=1, sticky="w", padx=6, pady=2)
        self.ttk.Label(grid, text="Game names").grid(row=1, column=0, sticky="w", pady=2)
        self._test_games_var = self.tk.StringVar()
        self.ttk.Entry(grid, textvariable=self._test_games_var, width=48).grid(
            row=1, column=1, sticky="w", padx=6, pady=2)
        self._help_text(
            grid, text="Genre and names take * and ? wildcards; separate several names with |. A name "
                       "without wildcards is always tested; the random number is for the rest.",
        ).grid(row=2, column=1, sticky="ew", padx=6)

        count_row = self.ttk.Frame(pick)
        count_row.pack(fill="x", padx=6, pady=(0, 4))
        self._test_pick_var = self.tk.StringVar(value="per")
        self._test_n_var = self.tk.StringVar(value=str(cfg.test_per_system))
        for value, label in (("per", "Random, per system:"), ("count", "Random, in total:"),
                             ("all", "Every game")):
            self.ttk.Radiobutton(count_row, text=label, value=value,
                                 variable=self._test_pick_var).pack(side="left", padx=(0, 6))
        self.ttk.Spinbox(count_row, from_=1, to=100000, width=6,
                         textvariable=self._test_n_var).pack(side="left", padx=(0, 12))
        self.ttk.Label(count_row, text="Seconds per game").pack(side="left")
        self._test_seconds_var = self.tk.StringVar(value=str(cfg.test_game_seconds))
        self.ttk.Spinbox(count_row, from_=1, to=3600, width=5,
                         textvariable=self._test_seconds_var).pack(side="left", padx=6)

        opt_row = self.ttk.Frame(pick)
        opt_row.pack(fill="x", padx=6, pady=(0, 6))
        self._test_hs_var = self.tk.BooleanVar(value=False)
        self._test_skipped_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(opt_row, text="Open HyperSpin first",
                             variable=self._test_hs_var).pack(side="left")
        self.ttk.Checkbutton(opt_row, text="Include skipped wheels and PCLauncher games",
                             variable=self._test_skipped_var).pack(side="left", padx=12)
        self.ttk.Label(opt_row, text="Files the games create").pack(side="left")
        self._test_cleanup_var = self.tk.StringVar(value=cfg.test_cleanup or "report")
        self.ttk.Combobox(opt_row, textvariable=self._test_cleanup_var, state="readonly", width=8,
                          values=("report", "remove", "off")).pack(side="left", padx=6)

        btn_row = self.ttk.Frame(frame)
        btn_row.pack(fill="x", pady=(0, 8))
        self._test_run_btn = self.ttk.Button(btn_row, width=16, command=self._test_run)
        self._test_run_btn.pack(side="left")
        self.ttk.Button(btn_row, text="Resume last run",
                        command=lambda: self._test_launch(["test", "--resume"])).pack(side="left", padx=6)
        self.ttk.Button(btn_row, text="Re-test failed",
                        command=self._test_again_failed).pack(side="left")
        self.ttk.Button(btn_row, text="Stop after this game",
                        command=self._test_stop_after_game).pack(side="left", padx=6)
        self._global_apply_var.trace_add("write", lambda *_a: self._label_test_run_btn())
        self._label_test_run_btn()

        last = self.ttk.LabelFrame(frame, text="Last run")
        last.pack(fill="both", expand=True)
        head = self.ttk.Frame(last)
        head.pack(fill="x", padx=6, pady=(4, 4))
        self._test_run_label = self.ttk.Label(head, text="", foreground=_FG_DIM)
        self._test_run_label.pack(side="left")
        self.ttk.Button(head, text="Open report", command=self._test_open_report).pack(side="right")
        self.ttk.Button(head, text="Open run folder",
                        command=self._test_open_folder).pack(side="right", padx=6)
        tree_frame = self.ttk.Frame(last)
        tree_frame.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        tree_frame.columnconfigure(0, weight=1)
        self._test_tree = self.ttk.Treeview(
            tree_frame, columns=("status", "system", "game", "reason", "seconds"),
            show="headings", selectmode="browse", height=10)
        for col, text, width, stretch in (("status", "Result", 70, False), ("system", "System", 170, False),
                                          ("game", "Game", 240, False), ("reason", "Why", 380, True),
                                          ("seconds", "s", 40, False)):
            self._test_tree.heading(col, text=text, anchor="w")
            self._test_tree.column(col, width=self._px(width), stretch=stretch, anchor="w")
        self._test_tree.tag_configure("FAIL", foreground="#d04040")
        self._test_tree.tag_configure("WARN", foreground="#c07000")
        self._test_tree.tag_configure("SKIPPED", foreground=_FG_DIMMER)
        vsb = self._vertical_scrollbar(tree_frame, self._test_tree)
        self._test_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self._test_tree.bind("<Double-Button-1>", self._test_open_screenshot)
        self._test_tree.bind("<Return>", self._test_open_screenshot)
        self._test_rows: dict[str, dict] = {}
        self._test_last_run: Optional[Path] = None

        self._refresh_test_genres()
        self._refresh_test_results()
        return frame

    def _label_test_run_btn(self) -> None:
        apply = bool(self._global_apply_var.get())
        self._test_run_btn.configure(text="Launch games" if apply else "Show games")

    def _refresh_test_genres(self) -> None:
        """Fill the genre list from the sidebar system's database, and clear a
        genre that system doesn't have (it would match no game), but not a
        typed pattern."""
        genres: set[str] = set()
        system = self._test_system_var.get().strip()
        if system:
            try:
                genres = set(self._database_summary(system, load_config().databases_dir)[1])
            except Exception:  # noqa: BLE001 - a missing database just means no suggestions
                genres = set()
        self._test_genre_combo.configure(values=[""] + sorted(genres, key=str.lower))
        picked = self._test_genre_var.get().strip()
        if (picked and genres and not self._test_all_var.get() and not set("*?") & set(picked)
                and picked.lower() not in {genre.strip().lower() for genre in genres}):
            self._test_genre_var.set("")

    def _test_run_options(self) -> Optional[list[str]]:
        """``--seconds``, ``--with-hyperspin``, and ``--cleanup`` as chosen;
        None (after saying why) when the seconds aren't a number."""
        seconds = _whole_number(self._test_seconds_var.get(), 1, 3600)
        if seconds is None:
            self._flash_validation("Seconds per game must be a whole number from 1 to 3600.")
            return None
        return (["--seconds", str(seconds)] + (["--with-hyperspin"] if self._test_hs_var.get() else [])
                + ["--cleanup", self._test_cleanup_var.get() or "report"])

    def _test_args(self) -> Optional[list[str]]:
        """``spindoctor test`` arguments for the page's choices (without --apply)."""
        args = ["test"]
        system = self._test_system_var.get().strip()
        genre = self._test_genre_var.get().strip()
        names = [n.strip() for n in self._test_games_var.get().split("|") if n.strip()]
        if self._test_all_var.get():
            args.append("--all-systems")
        elif system:
            args += ["--system", system]
        elif not (genre or names):
            self._flash_validation("Pick a system in the sidebar or check All systems.")
            return None
        if genre:
            args += ["--genre", genre]
        for name in names:
            args += ["--game", name]
        pick = self._test_pick_var.get()
        if pick == "all":
            args.append("--all")
        else:
            n = _whole_number(self._test_n_var.get(), 1)
            if n is None:
                self._flash_validation("The number of games must be a whole number, 1 or more.")
                return None
            args += ["--count" if pick == "count" else "--per-system", str(n)]
        if self._test_skipped_var.get():
            args.append("--include-skipped")
        if pick != "all":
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

    def _test_run(self) -> None:
        args = self._test_args()
        if args is not None:
            self._test_launch(args)

    def _test_again_failed(self) -> None:
        options = self._test_run_options()
        if options is not None:
            self._test_launch(["test", "--only-failed"] + options)

    def _test_launch(self, args: list[str]) -> None:
        """List the games ``spindoctor ARGS`` picks.  With Apply changes on,
        count them, ask, and launch them."""
        args = list(args)
        if self._global_verbose_var is not None and self._global_verbose_var.get():
            args.append("--verbose")
        if not self._global_apply_var.get():
            self._run_cli("spindoctor", args, on_complete=self._test_done)
            return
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
                 "Stop ends it at any time.")
        if plan.get("cleanup") == "remove":
            text += "\n\nNew files the games create are backed up, then removed."
        return text

    def _test_done(self, _rc: int) -> None:
        self._refresh_test_results()

    def _test_recover(self) -> None:
        self._run_cli("spindoctor", ["test", "--recover"], on_complete=self._test_done)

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

    def _refresh_test_results(self) -> None:
        """Show the newest run's results, and the banner when a run is unfinished."""
        from . import _testrun, gametest

        cfg = load_config()
        state, kind = gametest.active_state()
        if state == "interrupted" and not getattr(self, "_test_run_active", False):
            self._test_banner_label.configure(
                text=f"{'A recording' if kind == 'capture' else 'A test run'} was interrupted. Its game may "
                     "still be open, and RocketLauncher's play statistics may still count its last launch.")
            self._test_banner.pack(fill="x", pady=(0, 8), after=self._test_warning)
        else:
            self._test_banner.pack_forget()
        selected = [(self._test_last_run, r.get("System"), r.get("Game"))
                    for r in map(self._test_rows.get, self._test_tree.selection()) if r]
        self._test_tree.delete(*self._test_tree.get_children())
        self._test_rows = {}
        runs = gametest.list_runs(_testrun.tests_dir(cfg))
        if not runs:
            self._test_last_run = None
            self._test_run_label.configure(text="No test runs yet.")
            return
        run_dir, info = runs[0]
        self._test_last_run = run_dir
        damaged: list[str] = []
        rows = gametest.read_csv(run_dir / "results.csv", damaged)
        order = {"FAIL": 0, "WARN": 1, "PASS": 2, "SKIPPED": 3}
        rows.sort(key=lambda r: (order.get(r.get("Status", ""), 4), r.get("System", ""), r.get("Game", "")))
        for i, r in enumerate(rows):
            iid = str(i)
            self._test_rows[iid] = r
            self._test_tree.insert("", "end", iid=iid, tags=(r.get("Status", ""),), values=(
                r.get("Status", ""), r.get("System", ""), r.get("Game", ""), r.get("Reason", ""),
                r.get("Seconds", "")))
            if (run_dir, r.get("System"), r.get("Game")) in selected:
                self._test_tree.selection_set(iid)
        tally: dict[str, int] = {}
        for r in rows:
            tally[r.get("Status", "")] = tally.get(r.get("Status", ""), 0) + 1
        state = "finished" if info.get("finished") else "not finished"
        counts = ", ".join(f"{n} {s.lower()}" for s, n in sorted(tally.items())) or "no games"
        if damaged:
            counts += f" ({gametest.damaged_lines(len(damaged))} left out)"
        self._test_run_label.configure(text=f"{run_dir.name} ({state}): {counts}")

    def _test_open_screenshot(self, _event=None) -> None:
        sel = self._test_tree.selection()
        row = self._test_rows.get(sel[0]) if sel else None
        if row is None or self._test_last_run is None:
            return
        if row.get("Screenshot"):
            self._open_path(self._test_last_run / row["Screenshot"], missing_label="The screenshot",
                            hint="it was moved or deleted.")
        else:
            self._flash_validation(f"No screenshot for {row.get('Game', 'this game')}.")

    def _test_open_report(self) -> None:
        if self._test_last_run is None:
            self._flash_validation("No test runs yet.")
            return
        self._open_path(self._test_last_run / "report.html", missing_label="The report",
                        hint="a run writes it when it ends. Resume last run finishes one that was cut off.")

    def _test_open_folder(self) -> None:
        if self._test_last_run is None:
            self._flash_validation("No test runs yet.")
            return
        self._open_path(self._test_last_run, missing_label="The run folder", hint="it was moved or deleted.")

    # ── Generate Media tab ────────────────────────────────────────────────────

    def _build_genmedia_tab(self, parent):
        self._when_shown("Generate Media", self._gm_refresh_stages)     # History's undo lets a batch wait again
        frame = self.ttk.Frame(parent, padding=12)
        self._help_text(
            frame,
            text=("Finds what a wheel is missing the way HyperSpin looks for it, and makes it on this PC: "
                  "no internet, no artwork service. Everything made waits in a staging folder; nothing "
                  "goes into HyperSpin before Put in, which fills only empty places and can be undone. "
                  "With Apply changes off, each button only lists what it would do."),
        ).pack(fill="x", pady=(0, 4))

        pick = self.ttk.LabelFrame(frame, text="1. What is missing")
        pick.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(pick)
        row.pack(fill="x", padx=6, pady=(4, 2))
        self._gm_system_var = self.tk.StringVar()
        self._gm_all_var = self.tk.BooleanVar(value=False)
        self._sidebar_system_row(row, self._gm_system_var, all_var=self._gm_all_var).pack(side="left")
        self.ttk.Checkbutton(row, text="All systems (not for recording)",
                             variable=self._gm_all_var).pack(side="left", padx=6)
        row = self.ttk.Frame(pick)
        row.pack(fill="x", padx=6, pady=(0, 6))
        self.ttk.Label(row, text="Game names").pack(side="left")
        self._gm_games_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._gm_games_var, width=40).pack(side="left", padx=6)
        self._gm_details_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="List the games", variable=self._gm_details_var).pack(side="left", padx=6)
        self.ttk.Button(row, text="Show what's missing", command=self._gm_list).pack(side="left", padx=6)
        self._help_text(
            pick, text="Leave the names empty for every game that is missing something. Names and titles "
                       "take * and ? wildcards; separate several with |.",
        ).pack(fill="x", padx=6)

        box = self.ttk.LabelFrame(frame, text="2. Wheel pictures")
        box.pack(fill="x", pady=(0, 8))
        self._build_gm_title_designer(box)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 0))
        self._gm_redraw_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Draw again the titles SpinDoctor drew before, in this design",
                             variable=self._gm_redraw_var).pack(side="left", padx=6)
        self._help_text(
            box, text="Titles SpinDoctor drew are left as they are unless this is checked; real pictures are "
                      "never drawn over. The Main Menu logo is always drawn again: designing it is what that "
                      "choice is for.",
        ).pack(fill="x", padx=6)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 6))
        self._gm_copy_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(row, text="Reuse pictures already on this PC",
                             variable=self._gm_copy_var).pack(side="left", padx=6)
        self._gm_hidden_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Also games the wheel hides (they appear once they have one)",
                             variable=self._gm_hidden_var).pack(side="left", padx=6)
        self._gm_wheel_btn = self.ttk.Button(row, command=self._gm_wheel_pictures)
        self._gm_wheel_btn.pack(side="left", padx=6)

        box = self.ttk.LabelFrame(frame, text="3. Videos and screenshots, recorded from the games")
        box.pack(fill="x", pady=(0, 8))
        self.ttk.Label(
            box, style="Warn.TLabel", justify="left", wraplength=self._px(860),
            text=("Games open full screen: leave the cabinet alone while it records. Any key, panel button, "
                  "or mouse click stops it, except one on Stop after this game. It won't start while HyperSpin or a game is open."),
        ).pack(anchor="w", padx=6, pady=(4, 2))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self._gm_count_var = self.tk.StringVar(value="5")
        self._gm_seconds_var = self.tk.StringVar(value="35")
        self._gm_wait_var = self.tk.StringVar(value="20")
        self._gm_settle_var = self.tk.StringVar(value="40")
        self._gm_minutes_var = self.tk.StringVar(value="30")
        for label, var, low, high in (("Games at most", self._gm_count_var, 1, 100000),
                                      ("Seconds", self._gm_seconds_var, 5, 600),
                                      ("Wait first", self._gm_wait_var, 1, 600),
                                      ("Then for a picture", self._gm_settle_var, 0, 600),
                                      ("Stop after minutes (0 = don't)", self._gm_minutes_var, 0, 10000)):
            self.ttk.Label(row, text=label).pack(side="left")
            self.ttk.Spinbox(row, from_=low, to=high, width=6, textvariable=var).pack(side="left", padx=(4, 12))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self._gm_sound_var = self.tk.BooleanVar(value=True)
        self._gm_still_var = self.tk.BooleanVar(value=False)
        self._gm_skip_stills_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="Sound", variable=self._gm_sound_var).pack(side="left")
        self.ttk.Checkbutton(row, text="Screenshots only", variable=self._gm_still_var).pack(side="left", padx=12)
        self.ttk.Checkbutton(row, text="Skip games with a still",
                             variable=self._gm_skip_stills_var).pack(side="left", padx=(0, 12))
        self.ttk.Label(row, text="Picture").pack(side="left")
        self._gm_crop_var = self.tk.StringVar(value="auto")
        self.ttk.Combobox(row, textvariable=self._gm_crop_var, state="readonly", width=6,
                          values=("auto", "4:3", "full")).pack(side="left", padx=6)
        self.ttk.Label(row, text="Size").pack(side="left", padx=(6, 0))
        self._gm_record_size_var = self.tk.StringVar(value="640x480")
        self.ttk.Combobox(row, textvariable=self._gm_record_size_var, state="readonly", width=9,
                          values=("640x480", "1280x720")).pack(side="left", padx=6)
        self._gm_part_copy_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(row, text="Later disks and sides get the first one's video",
                             variable=self._gm_part_copy_var).pack(side="left", padx=(6, 0))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(row, text="Keys after it opens").pack(side="left")
        self._gm_press_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._gm_press_var, width=18).pack(side="left", padx=(4, 12))
        self.ttk.Label(row, text="Play with").pack(side="left")
        self._gm_play_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._gm_play_var, width=30).pack(side="left", padx=4)
        self._help_text(
            box, text="Leave both empty for games that show their own demo. For games that do nothing until "
                      "played (handheld games, many computer games): Keys after it opens, as SECONDS:KEY, "
                      "like 3:Enter for Start or 2:5 3:1 for a coin and Start; Play with, keys pressed at "
                      "random while it records, like Up Down Left Right A B. Join keys with + to hold them "
                      "together, like 2:Left+R. Click@X%,Y% clicks that point of the game's window, in "
                      "percent across and down (a tap on a DS, 3DS or Vita touch screen), like "
                      "30:Click@50%,75%; RightClick@ uses the right button.",
        ).pack(fill="x", padx=6)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(row, text="Games' own keys (file)").pack(side="left")
        self._gm_keys_file_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._gm_keys_file_var, width=40).pack(side="left", padx=4)
        self.ttk.Button(row, text="Browse…", command=self._gm_browse_keys_file).pack(side="left", padx=4)
        self._help_text(
            box, text="A text file, one game per line: its name or title, then --press and --play as above, "
                      "like: mcompgin --press 2:D --play \"A B C D\". Those games get their own "
                      "keys; the rest get the fields above.",
        ).pack(fill="x", padx=6)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(2, 6))
        self._gm_record_btn = self.ttk.Button(row, command=self._gm_record)
        self._gm_record_btn.pack(side="left")
        self.ttk.Button(row, text="Carry on last recording",
                        command=self._gm_resume).pack(side="left", padx=6)
        self.ttk.Button(row, text="Stop after this game",
                        command=self._test_stop_after_game).pack(side="left")
        self._gm_menu_btn = self.ttk.Button(row, command=self._gm_menu_video)
        self._gm_menu_btn.pack(side="left", padx=(18, 0))
        self._gm_menu_wide_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(row, text="16:9", variable=self._gm_menu_wide_var).pack(side="left", padx=6)
        self._help_text(
            box, text="Main Menu video: a few seconds of 8 of the wheel's own videos, one after another, "
                      "for the wheel on the Main Menu. Put its recordings in first. 16:9 makes it 1280x720 "
                      "(not 640x480), for a Main Menu theme whose video fills the screen, like the blank one "
                      "Theme Fill installs.",
        ).pack(fill="x", padx=6, pady=(0, 4))

        box = self.ttk.LabelFrame(frame, text="4. Placeholders for games with no video and no picture")
        box.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 2))
        self._gm_kind_var = self.tk.StringVar(value="clip")
        for value, label in (("clip", '"No video found" clip'), ("picture", '"No screenshot found" picture')):
            self.ttk.Radiobutton(row, text=label, value=value, variable=self._gm_kind_var).pack(
                side="left", padx=(0, 8))
        self.ttk.Label(row, text="Background").pack(side="left")
        self._gm_background_var = self.tk.StringVar(value="blue")
        self.ttk.Combobox(row, textvariable=self._gm_background_var, state="readonly", width=6,
                          values=("blue", "snow")).pack(side="left", padx=6)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(2, 6))
        self._gm_holder_btn = self.ttk.Button(row, command=self._gm_placeholders)
        self._gm_holder_btn.pack(side="left")
        self.ttk.Button(row, text="Remove placeholders", command=self._gm_remove).pack(side="left", padx=6)
        self.ttk.Button(row, text="New \"No Video\" clip for every wheel",
                        command=self._gm_frontend).pack(side="left")
        self._help_text(
            box, text="HyperSpin already plays one clip of its own, No Video.flv, for every game without a "
                      "video: a new one covers the whole cabinet with one file. Placeholders carry the "
                      "game's title instead. Games with one still count as missing their video, and a real "
                      "video replaces it.",
        ).pack(fill="x", padx=6)

        box = self.ttk.LabelFrame(frame, text="5. Launch screens (RocketLauncher)")
        box.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(row, text="Picture").pack(side="left")
        self._gm_launch_picture_var = self.tk.StringVar()
        self.ttk.Entry(row, textvariable=self._gm_launch_picture_var, width=40).pack(side="left", padx=4)
        self.ttk.Button(row, text="Picture…", command=self._gm_browse_launch_picture).pack(side="left", padx=(4, 0))
        self.ttk.Button(row, text="Folder…", command=self._gm_browse_launch_folder).pack(side="left", padx=4)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(2, 6))
        self._gm_launch_btn = self.ttk.Button(row, command=self._gm_launch_screens)
        self._gm_launch_btn.pack(side="left")
        self._gm_launch_art_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(row, text="Box and cartridge", variable=self._gm_launch_art_var).pack(side="left", padx=6)
        self._gm_launch_wheel_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(row, text="Also the wheel's own screen",
                             variable=self._gm_launch_wheel_var).pack(side="left")
        self._help_text(
            box, text="The screen RocketLauncher shows while a game starts: the game's own picture, blurred "
                      "and darkened, with its wheel picture at the top and its box and cartridge (Artwork3 "
                      "and Artwork4) bottom left. The picture is the game's background picture, else its "
                      "still, else a frame of its video; Picture gives one of yours for every game, Folder "
                      "one per game named like it. Games with a launch screen are left alone. They go in "
                      "RocketLauncher's Media\\Fade folder.",
        ).pack(fill="x", padx=6, pady=(0, 4))

        box = self.ttk.LabelFrame(frame, text="6. Put it in")
        box.pack(fill="x", pady=(0, 8))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 6))
        self.ttk.Label(row, text="Batch").pack(side="left")
        self._gm_stage_var = self.tk.StringVar()
        self._gm_stage_combo = self.ttk.Combobox(row, textvariable=self._gm_stage_var, state="readonly", width=40)
        self._gm_stage_combo.pack(side="left", padx=6)
        self.ttk.Button(row, text="Refresh", command=self._gm_refresh_stages).pack(side="left")
        self.ttk.Button(row, text="Look at it", command=self._gm_review).pack(side="left", padx=6)
        self._gm_put_btn = self.ttk.Button(row, command=self._gm_put_in)
        self._gm_put_btn.pack(side="left")
        self._gm_put_all_btn = self.ttk.Button(row, command=self._gm_put_in_all)
        self._gm_put_all_btn.pack(side="left", padx=(6, 0))
        self.ttk.Button(row, text="Undo last", command=self._gm_undo).pack(side="left", padx=6)
        self.ttk.Button(row, text="Undo these games", command=self._gm_undo_games).pack(side="left")
        self._gm_putin_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Put each new batch in when it's made (pictures, recordings, placeholders, "
                                       "Main Menu videos, launch screens)",
                             variable=self._gm_putin_var).pack(anchor="w", padx=6)
        self._gm_overwrite_var = self.tk.BooleanVar(value=False)
        self.ttk.Checkbutton(box, text="Replace media the games already have (not with placeholders; Undo last puts "
                                       "the old files back)",
                             variable=self._gm_overwrite_var).pack(anchor="w", padx=6)
        self._help_text(
            box,
            text="All waiting: every batch not put in yet, at once. Each game gets the best file of them all "
                 "(real media over a drawn title or placeholder, a video over a still, then the newest), "
                 "so the order batches were made in doesn't matter. Undo last takes them all out again. "
                 "Undo these games takes out only the system's games named in Game names above, from "
                 "whichever put-in brought them; the rest stays in. "
                 "Replace media is for Put in, which then says how many files it replaces and asks. Pictures, "
                 "recordings, and launch screens are still made only for games that lack them; only a Main Menu "
                 "logo or video for the system you picked is made again.",
        ).pack(fill="x", padx=6, pady=(0, 4))

        self._gm_stage_names: list[str] = []
        self._global_apply_var.trace_add("write", lambda *_a: self._gm_label_buttons())
        self._gm_label_buttons()
        self._gm_refresh_stages()
        return frame

    def _gm_label_buttons(self) -> None:
        apply = bool(self._global_apply_var.get())
        for button, show, do in ((self._gm_wheel_btn, "Show wheel pictures", "Make wheel pictures"),
                                 (self._gm_record_btn, "Show games to record", "Record games"),
                                 (self._gm_menu_btn, "Show Main Menu video clips", "Make Main Menu video"),
                                 (self._gm_holder_btn, "Show placeholders", "Make placeholders"),
                                 (self._gm_launch_btn, "Show launch screens", "Make launch screens"),
                                 (self._gm_put_btn, "Show what goes in", "Put in"),
                                 (self._gm_put_all_btn, "Show all waiting", "Put in all waiting")):
            button.configure(text=do if apply else show)

    def _gm_selection(self, *, all_systems: bool = True) -> Optional[list[str]]:
        """``--system`` / ``--all`` and ``--game`` arguments, or None (after
        saying why) without a system."""
        args: list[str] = []
        system = self._gm_system_var.get().strip()
        if all_systems and self._gm_all_var.get():
            args.append("--all")
        elif system:
            args += ["--system", system]
        else:
            self._flash_validation("Pick a system in the sidebar"
                                   + (" or check All systems." if all_systems else " to record."))
            return None
        for name in self._gm_games_var.get().split("|"):
            if name.strip():
                args += ["--game", name.strip()]
        return args

    def _gm_run(self, args: list[str], *, apply: bool = True) -> None:
        """Run ``spindoctor generate-media``, with ``--apply`` when it is on."""
        args = ["generate-media"] + args
        live = apply and bool(self._global_apply_var.get())
        verbose = getattr(self, "_global_verbose_var", None)
        if (verbose is not None and verbose.get()
                and args[1] in ("wheel-pictures", "record", "placeholders", "launch-screens", "put-in")):
            args.append("--verbose")
        putin = getattr(self, "_gm_putin_var", None)
        if (live and args[1] in ("wheel-pictures", "record", "placeholders", "menu-video", "launch-screens")
                and putin is not None and putin.get()):
            args.append("--put-in")
        if live:
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=self._gm_done)

    def _gm_replaces(self) -> bool:
        """Whether "Replace media the games already have" is checked."""
        var = getattr(self, "_gm_overwrite_var", None)
        return var is not None and bool(var.get())

    def _gm_remake(self, what: str) -> Optional[list[str]]:
        """``--overwrite`` when the picked wheel's Main Menu *what* is made
        although there may be one (Replace media is checked), ``[]`` when not,
        or None when the user doesn't want it replaced."""
        if not self._gm_replaces():
            return []
        putin = getattr(self, "_gm_putin_var", None)
        if self._global_apply_var.get() and putin is not None and putin.get() and not self.messagebox.askyesno(
            "Replace media",
            f"The new Main Menu {what} goes in when it is made. If the wheel has one now, that 1 file is "
            "replaced. It is kept, and Undo last puts it back.\n\nMake it?",
        ):
            return None
        return ["--overwrite"]

    def _gm_done(self, _rc: int) -> None:
        self._gm_refresh_stages()

    def _gm_list(self) -> None:
        args = self._gm_selection()
        if args is not None:
            self._gm_run(["list"] + args + (["--details"] if self._gm_details_var.get() else []), apply=False)

    # ── title designer ───────────────────────────────────────────────────────

    _GM_DEFAULT_FONT = "(heavy default)"
    _GM_BACKGROUNDS = ("Dark and light", "Dark", "Light", "Checkerboard")

    def _build_gm_title_designer(self, box) -> None:
        """What to draw (the wheel's games, or its Main Menu logo), how
        (style, any installed font, own colors, an effect) and a live preview."""
        from . import titleart

        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 2))
        self._gm_target_var = self.tk.StringVar(value="games")
        for value, text in (("games", "The wheel's games"), ("logo", "The wheel's own Main Menu logo")):
            self.ttk.Radiobutton(row, text=text, value=value, variable=self._gm_target_var,
                                 command=self._gm_preview_soon).pack(side="left", padx=(0, 10))
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(row, text="Style").pack(side="left")
        self._gm_style_var = self.tk.StringVar(value=titleart.DEFAULT_STYLE)
        style_box = self.ttk.Combobox(row, textvariable=self._gm_style_var, state="readonly", width=8,
                                      values=tuple(titleart.STYLES))
        style_box.pack(side="left", padx=6)
        style_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_style_picked())
        self.ttk.Label(row, text="Font").pack(side="left", padx=(8, 0))
        self._gm_font_var = self.tk.StringVar(value=self._GM_DEFAULT_FONT)
        self._gm_font_paths: dict = {}
        self._gm_font_box = self.ttk.Combobox(row, textvariable=self._gm_font_var, state="readonly", width=26,
                                              values=(self._GM_DEFAULT_FONT,), postcommand=self._gm_load_fonts)
        self._gm_font_box.pack(side="left", padx=6)
        self._gm_font_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_preview_soon())
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(row, text="Colors (click to change)").pack(side="left")
        self._gm_color_vars = [self.tk.StringVar() for _ in range(3)]
        self._gm_color_buttons = []
        for i, where in enumerate(("Top", "Middle", "Bottom")):
            button = self.tk.Button(row, text=where, width=7, relief="raised", cursor="hand2",
                                    command=lambda i=i: self._gm_pick_color(i))
            button.pack(side="left", padx=2)
            self._gm_color_buttons.append(button)
        self.ttk.Label(row, text="Effect").pack(side="left", padx=(12, 0))
        self._gm_effect_var = self.tk.StringVar(value=titleart.default_effect(titleart.DEFAULT_STYLE))
        effect_box = self.ttk.Combobox(row, textvariable=self._gm_effect_var, state="readonly", width=7,
                                       values=titleart.EFFECTS)
        effect_box.pack(side="left", padx=6)
        effect_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_paint_color_buttons() or self._gm_preview_soon())
        self._gm_glow_color_var = self.tk.StringVar(value="#00ffe2")
        self._gm_glow_button = self.tk.Button(row, text="Glow color", width=10, relief="raised", cursor="hand2",
                                              command=self._gm_pick_glow_color)
        self._gm_glow_button.pack(side="left", padx=2)
        row = self.ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(row, text="Preview with").pack(side="left")
        self._gm_preview_text_var = self.tk.StringVar(value="")
        entry = self.ttk.Entry(row, textvariable=self._gm_preview_text_var, width=28)
        entry.pack(side="left", padx=6)
        entry.bind("<KeyRelease>", lambda _e: self._gm_preview_soon())
        # Named for what it is: with help text off (View menu) this label is all that explains it.
        self.ttk.Label(row, text="Background (preview only)").pack(side="left", padx=(6, 0))
        self._gm_background_choice_var = self.tk.StringVar(value=self._GM_BACKGROUNDS[0])
        background_box = self.ttk.Combobox(row, textvariable=self._gm_background_choice_var, state="readonly",
                                           width=14, values=self._GM_BACKGROUNDS)
        background_box.pack(side="left", padx=6)
        background_box.bind("<<ComboboxSelected>>", lambda _e: self._gm_preview_soon())
        # Its own line: a wrapping help label packed beside other widgets in a row gets no width to show in.
        self._help_text(box, text="The background is only for the preview: the picture itself is see-through, "
                                  "and shows on the theme behind it.").pack(fill="x", padx=6)
        self._gm_preview_label = self.ttk.Label(box)
        self._gm_preview_label.pack(anchor="w", padx=6, pady=(2, 4))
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

        if self._gm_font_paths or not titleart.pillow_available():
            return
        try:
            self._gm_font_paths = dict(titleart.installed_fonts())
        except titleart.TitleArtError:
            return
        self._gm_font_box.configure(values=(self._GM_DEFAULT_FONT,) + tuple(self._gm_font_paths))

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
        if getattr(self, "_gm_preview_label", None) is None:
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
            text = (self._gm_system_var.get().strip() or "Your Wheel") if self._gm_target_var.get() == "logo" \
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
        if self._gm_target_var.get() != "logo":
            notes.append("A batch gives all its titles the same letter size, so a short one can come out smaller "
                         "than here.")
        self._gm_preview_label.configure(image=self._gm_preview_image, text="\n".join(notes), compound="top")

    def _gm_wheel_pictures(self) -> None:
        logo = self._gm_target_var.get() == "logo"
        every = bool(self._gm_all_var.get())
        if logo and every:
            args = ["--system", "Main Menu"]
        elif logo:
            system = self._gm_system_var.get().strip()
            if not system:
                self._flash_validation("Pick the wheel in the sidebar: its Main Menu logo is drawn.")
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
        # (a real logo stays unless "Replace media" is checked), and never
        # copying a picture with a similar name.
        if logo or self._gm_redraw_var.get():
            args.append("--redraw")
        if logo or not self._gm_copy_var.get():
            args.append("--no-copy")
        if self._gm_hidden_var.get():
            args.append("--show-hidden")
        again = self._gm_remake("logo") if logo and not every else []
        if again is not None:
            self._gm_run(args + again)

    def _gm_record_args(self) -> Optional[list[str]]:
        args = self._gm_selection(all_systems=False)
        if args is None:
            return None
        args = ["record"] + args
        for option, var, label, low, high in (
                ("--count", self._gm_count_var, "Games at most", 1, 100000),
                ("--seconds", self._gm_seconds_var, "Seconds", 5, 600),
                ("--wait", self._gm_wait_var, "Wait first", 1, 600),
                ("--settle", self._gm_settle_var, "Then for a picture", 0, 600),
                ("--minutes", self._gm_minutes_var, "Stop after minutes", 0, 10000)):
            text = var.get().strip()
            if _whole_number(text, low, high) is None:
                self._flash_validation(f"{label} must be a whole number from {low} to {high}.")
                return None
            args += [option, text]
        if not self._gm_part_copy_var.get():
            args.append("--no-copy")
        if not self._gm_sound_var.get():
            args.append("--no-sound")
        if self._gm_still_var.get():
            args.append("--screenshots")
        if self._gm_skip_stills_var.get():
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
        args += ["--crop", self._gm_crop_var.get() or "auto"]
        # 1280x720 for a theme with a large 16:9 video box; 640x480 (the default) passes nothing.
        size = getattr(self, "_gm_record_size_var", None)
        if size is not None and size.get() not in ("", "640x480"):
            args += ["--size", size.get()]
        return args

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
            if not self._gm_confirm_recording():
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
            "Any key, panel button or mouse click stops it. Start?",
        ))

    def _gm_menu_video(self) -> None:
        args = self._gm_selection()
        if args is None:
            return
        wide = getattr(self, "_gm_menu_wide_var", None)
        if wide is not None and wide.get():
            args += ["--size", "1280x720"]
        again = [] if self._gm_all_var.get() else self._gm_remake("video")
        if again is not None:
            self._gm_run(["menu-video"] + args + again)

    def _gm_placeholders(self) -> None:
        args = self._gm_selection()
        if args is None:
            return
        self._gm_run(["placeholders"] + args + ["--kind", self._gm_kind_var.get() or "clip",
                                                "--background", self._gm_background_var.get() or "blue"])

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
        self._gm_run(["launch-screens"] + args)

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

        putin = getattr(self, "_gm_putin_var", None)
        if (self._global_apply_var.get() and putin is not None and putin.get()
                and genmedia.no_video_clip(load_config()).exists() and not self.messagebox.askyesno(
                    "Replace the No Video clip",
                    "The new clip goes in when it is made, and replaces the No Video clip HyperSpin has now. That "
                    "one is kept, and Undo last puts it back.\n\nMake it?")):
            return
        self._gm_run(["placeholders", "--no-video-clip", "--background", self._gm_background_var.get() or "blue"])

    def _gm_remove(self) -> None:
        args = self._gm_selection()
        if args is None:
            return
        if self._global_apply_var.get() and not self.messagebox.askyesno(
            "Remove placeholders",
            "Delete the \"No video found\" clips and \"No screenshot found\" pictures SpinDoctor put in? "
            "Only files that haven't changed since are deleted. They can be made again.",
        ):
            return
        self._gm_run(["remove"] + args)

    def _gm_root(self) -> Path:
        from . import genmedia

        return genmedia.stage_root(load_config())

    def _gm_refresh_stages(self) -> None:
        """Fill the batch list: the ones waiting first, newest first."""
        from . import genmedia

        try:
            stages = [s for s in genmedia.list_stages(self._gm_root()) if s.items]
        except Exception:  # noqa: BLE001 - an unreadable folder just means no batches
            stages = []
        stages.sort(key=lambda s: bool(s.put_in_at))
        before, self._gm_stage_names = self._gm_stage_names, [s.name for s in stages]
        shown = [s.name + (" (put in)" if s.put_in_at else "") for s in stages]
        combo = getattr(self, "_gm_stage_combo", None)
        if combo is None:
            return
        combo.configure(values=shown)
        # The batch just looked at stays picked, for Put in to act on, unless
        # a new one was made or it went in.
        was = self._gm_stage_var.get()
        made = any(s.name not in before and not s.put_in_at for s in stages)
        keep = [s for s in shown if s == was or s + " (put in)" == was]
        self._gm_stage_var.set(keep[0] if keep and not made else shown[0] if shown else "")

    def _gm_chosen_stage(self) -> str:
        """The chosen batch's name, or "" (after saying so)."""
        shown = self._gm_stage_var.get()
        for name in self._gm_stage_names:
            if shown in (name, name + " (put in)"):
                return name
        self._flash_validation("No batch is waiting: make something first.")
        return ""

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
        whatever Replace media says, count the files first and ask."""
        from . import genmedia

        replaces = self._gm_replaces()      # read once: what is asked about is what runs
        args = ["put-in", batch or "--all"] + (["--overwrite"] if replaces else [])
        if not (self._global_apply_var.get() and (replaces or batch)):
            self._gm_run(args)
            return
        if getattr(self, "_gm_counting", False) or self._refused_as_busy():
            return

        def count() -> tuple[dict, bool]:
            config = load_config()
            found = genmedia.replaced_by_put_in(config, self._gm_root(), batch, overwrite=replaces)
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
                f"and Undo last puts {'it' if n == 1 else 'them'} back.\n\nPut it in?",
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

    def _gm_undo(self) -> None:
        self._gm_run(["undo"])

    def _gm_undo_games(self) -> None:
        """``undo --system --game``: the games named above, from any put-in."""
        system = self._gm_system_var.get().strip()
        names = [name.strip() for name in self._gm_games_var.get().split("|") if name.strip()]
        if not system or self._gm_all_var.get() or not names:
            self._flash_validation("Pick one system in the sidebar and type the games to take out in "
                                   "Game names.")
            return
        args = ["undo", "--system", system]
        for name in names:
            args += ["--game", name]
        self._gm_run(args)

    # ── Tools tab (Custom wheels + Install wheel helpers) ─────────────────────

    def _build_tools_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)

        # ── Step 1 — Import HyperSpin favorites (optional) ───────────────────
        # fav sync must run BEFORE the wheel rebuild reads the store, so
        # it leads the tab. It used to live inside the register section
        # (after the rebuild) while its own tooltip said "run this before
        # Refresh selected" — the layout contradicted the instructions.
        sync_lf = self.ttk.LabelFrame(
            frame, text="Import HyperSpin favorites (optional)",
        )
        sync_lf.pack(fill="x", pady=(0, 8))
        self._help_text(
            sync_lf,
            text="Import HyperSpin F-key favorites before refreshing. Skip this if you manage favorites only in SpinDoctor.",
        ).pack(fill="x", padx=6, pady=(4, 4))
        sync_btn = self.ttk.Button(
            sync_lf, text="Sync favorites from HyperSpin", width=28,
            command=lambda: self._run_cli(
                "spindoctor", ["fav", "sync"] + (["--apply"] if self._global_apply_var.get() else [])),
        )
        sync_btn.pack(anchor="w", padx=6, pady=(0, 6))
        _attach_tooltip(
            sync_btn,
            "Reads HyperSpin's per-system F-key favorites and imports them "
            "into SpinDoctor's store. Run this before 'Refresh selected' "
            "if you use HyperSpin's F-key favorites.",
            self.tk,
        )

        # ── Step 2 — Refresh custom wheels ───────────────────────────────────
        rebuild_lf = self.ttk.LabelFrame(
            frame, text="Refresh custom wheels",
        )
        rebuild_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            rebuild_lf,
            text="Rebuild selected wheels after changing games or favorites. To refresh at login, enable auto-run below.",
        ).pack(fill="x", padx=6, pady=(4, 6))

        wheels_checks = self.ttk.Frame(rebuild_lf)
        wheels_checks.pack(anchor="w", padx=6, pady=(0, 4))
        self._wheel_fav_var    = self.tk.BooleanVar(value=True)
        self._wheel_recent_var = self.tk.BooleanVar(value=True)
        self._wheel_stats_var  = self.tk.BooleanVar(value=True)
        for var, label in (
            (self._wheel_fav_var,    "Favorites"),
            (self._wheel_recent_var, "Recently Played"),
            (self._wheel_stats_var,  "Most Played"),
        ):
            self.ttk.Checkbutton(
                wheels_checks, text=label, variable=var,
            ).pack(anchor="w", pady=2)

        self.ttk.Button(
            rebuild_lf, text="Refresh selected", width=28,
            command=self._refresh_all_wheels,
        ).pack(anchor="w", padx=6, pady=(0, 6))

        # ── Step 3 — Register in HyperSpin main menu ─────────────────────────
        register_lf = self.ttk.LabelFrame(
            frame, text="Add to the HyperSpin main menu",
        )
        register_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            register_lf,
            text="Add wheels to the main menu, or repair their RocketLauncher settings and bundled media. Most Played registers automatically; Favorites and Recently Played do not.",
        ).pack(fill="x", padx=6, pady=(4, 6))

        reg_btn_row = self.ttk.Frame(register_lf)
        reg_btn_row.pack(anchor="w", padx=6, pady=(0, 6))
        self.ttk.Button(
            reg_btn_row, text="Add wheels to Main Menu", width=28,
            command=self._register_wheels_in_main_menu,
        ).pack(side="left")

        # ── Step 4 — Manage favorites ─────────────────────────────────────────
        fav_lf = self.ttk.LabelFrame(
            frame, text="Manage favorites",
        )
        fav_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            fav_lf,
            text="Add puts the game on its own wheel's HyperSpin favorites (the Favorites button inside that wheel), the Favorites wheel or both; Remove takes it off both. Refresh the Favorites wheel above to update it.",
        ).pack(fill="x", padx=6, pady=(4, 4))

        fav_row = self.ttk.Frame(fav_lf)
        fav_row.pack(fill="x", padx=6, pady=(2, 6))
        self.ttk.Label(fav_row, text="System").pack(side="left")
        self._fav_system_var = self.tk.StringVar()
        self._fav_system_combo = self.ttk.Combobox(
            fav_row, textvariable=self._fav_system_var,
            state="readonly", width=22,
        )
        self._fav_system_combo.pack(side="left", padx=6)
        self._fav_system_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._refresh_fav_games(),
        )
        self.ttk.Label(fav_row, text="Game").pack(side="left", padx=(8, 0))
        self._fav_rom_var = self.tk.StringVar()
        self._fav_rom_combo = self.ttk.Combobox(
            fav_row, textvariable=self._fav_rom_var,
            state="readonly",
        )
        self._fav_rom_combo.pack(side="left", fill="x", expand=True, padx=6)
        self._fav_rom_combo.bind("<Return>", lambda _e: self._fav_add())
        self.ttk.Button(
            fav_row, text="↻", width=3,
            command=self._refresh_fav_games,
        ).pack(side="left", padx=(0, 6))
        self.ttk.Button(
            fav_row, text="Add", command=self._fav_add,
        ).pack(side="left")
        self.ttk.Button(
            fav_row, text="Remove", command=self._fav_remove,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            fav_row, text="List", command=self._fav_list,
        ).pack(side="left")

        fav_to_row = self.ttk.Frame(fav_lf)
        fav_to_row.pack(fill="x", padx=6, pady=(0, 6))
        self.ttk.Label(fav_to_row, text="Add to").pack(side="left")
        self._fav_wheel_var = self.tk.StringVar(value=_FAV_WHEEL_LABELS[0][0])
        fav_wheel_combo = self.ttk.Combobox(
            fav_to_row, textvariable=self._fav_wheel_var,
            values=[label for label, _wheel in _FAV_WHEEL_LABELS],
            state="readonly", width=18,
        )
        fav_wheel_combo.pack(side="left", padx=6)
        _attach_tooltip(
            fav_wheel_combo,
            "Game's own wheel: HyperSpin's favorites list for that wheel "
            "(Databases\\<System>\\favorites.txt); the Favorites wheel adds "
            "it at its next refresh. Favorites wheel: only the cross-system "
            "wheel. Both: both at once.",
            self.tk,
        )

        # ── Cabinet tools for HyperSpin (optional) ───────────────────────────
        helpers_lf = self.ttk.LabelFrame(frame, text="Cabinet tools for HyperSpin (optional)")
        helpers_lf.pack(fill="x", pady=(0, 8))

        self._help_text(
            helpers_lf,
            text="SpinDoctor tools for the cabinet: entries on a wheel such as Toolkit, and helpers that run beside HyperSpin. Check the ones you want, then use the buttons under that list; tools you leave unchecked are never touched. With Apply changes off, the wheel and startup buttons only show what they would change.",
        ).pack(fill="x", padx=6, pady=(4, 6))

        from .toolkit_helpers import STARTUP_HELPERS, WHEEL_HELPERS

        self._tools_pick_vars = {}
        self._tools_status_labels = {}

        # Wheel entries (e.g. the user's 'Toolkit' wheel)
        wheel_frame = self.ttk.LabelFrame(helpers_lf, text="Wheel entries")
        wheel_frame.pack(fill="x", padx=6, pady=(2, 8))

        sys_row = self.ttk.Frame(wheel_frame)
        sys_row.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(sys_row, text="Wheel").pack(side="left")
        self._tools_wheel_var = self.tk.StringVar()  # Toolkit, once a scan finds it
        self._tools_wheel_combo = self.ttk.Combobox(
            sys_row, textvariable=self._tools_wheel_var,
            state="readonly", width=30,
        )
        self._tools_wheel_combo.pack(side="left", padx=6)
        self._responsive_label(
            sys_row,
            text="Each tool you install becomes an entry on this wheel, which RocketLauncher's PCLauncher runs.",
        ).pack(side="left", fill="x", expand=True, padx=(6, 0))
        self._help_text(
            wheel_frame,
            text="The wheel must already exist and use PCLauncher, as a Toolkit wheel does. Its other entries stay as they are.",
        ).pack(fill="x", padx=6, pady=(0, 2))

        self._build_tool_checklist(wheel_frame, WHEEL_HELPERS)

        wheel_btns = self.ttk.Frame(wheel_frame)
        wheel_btns.pack(fill="x", padx=6, pady=(2, 6))
        self._tools_wheel_install_btn = self.ttk.Button(
            wheel_btns, text="Install into wheel",
            command=self._run_install_tools_into_wheel,
        )
        self._tools_wheel_install_btn.pack(side="left")
        self._tools_wheel_uninstall_btn = self.ttk.Button(
            wheel_btns, text="Uninstall from wheel",
            command=self._run_uninstall_tools_from_wheel,
        )
        self._tools_wheel_uninstall_btn.pack(side="left", padx=6)
        self.ttk.Button(
            wheel_btns, text="Check status", command=self._refresh_tool_status,
        ).pack(side="left")

        # HyperHQ → Tools menu, instead of a wheel
        hhq_frame = self.ttk.LabelFrame(wheel_frame, text="Or for HyperHQ's Tools menu")
        hhq_frame.pack(fill="x", padx=6, pady=(2, 8))
        self._help_text(
            hhq_frame,
            text="With Apply changes on, writes the tools checked above as .bat files to this folder, for you to add in HyperHQ > Tools; no wheel is changed. Blank uses <rocketlauncher_dir>/Modules/HyperLaunch/Tools/spindoctor.",
        ).pack(fill="x", padx=6, pady=(2, 4))

        out_row = self.ttk.Frame(hhq_frame)
        out_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(out_row, text="Folder").pack(side="left", padx=(0, 6))
        self._tools_outdir_var = self.tk.StringVar(value=load_config().tools_menu_dir)
        self.ttk.Entry(
            out_row, textvariable=self._tools_outdir_var,
        ).pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.ttk.Button(
            out_row, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._tools_outdir_var, "Pick output directory",
            ),
        ).pack(side="left")
        self.ttk.Button(
            hhq_frame, text="Install for the Tools menu",
            command=self._run_install_tools,
        ).pack(anchor="w", padx=6, pady=(4, 6))

        # Helpers HyperSpin's Startup Script starts: never wheel entries.
        startup_frame = self.ttk.LabelFrame(helpers_lf, text="Start with HyperSpin")
        startup_frame.pack(fill="x", padx=6, pady=(2, 8))
        self._responsive_label(
            startup_frame,
            text="These run beside HyperSpin while it is open, never from a wheel: installing one adds it to HyperSpin's Startup Script.",
        ).pack(fill="x", padx=6, pady=(4, 2))
        self._help_text(
            startup_frame,
            text="Their .bat and settings files go to the Tools-menu folder above (blank: the default one).",
        ).pack(fill="x", padx=6, pady=(0, 2))

        self._build_tool_checklist(startup_frame, STARTUP_HELPERS)

        # Blank keeps what each one's settings file has (2 in a new one).
        wait_row = self.ttk.Frame(startup_frame)
        wait_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(wait_row, text="Minutes after the intro video ends:").pack(side="left")
        self._startup_wait_var = self.tk.StringVar(value="")
        self.ttk.Spinbox(
            wait_row, from_=0, to=60, textvariable=self._startup_wait_var, width=6,
        ).pack(side="left", padx=6)
        self._help_text(
            wait_row, text="Blank: keep the current setting (2 when new).",
        ).pack(side="left", fill="x", expand=True)

        startup_btns = self.ttk.Frame(startup_frame)
        startup_btns.pack(fill="x", padx=6, pady=(2, 6))
        self.ttk.Button(
            startup_btns, text="Add to HyperSpin's startup",
            command=self._run_install_startup_tools,
        ).pack(side="left")
        self.ttk.Button(
            startup_btns, text="Remove from HyperSpin's startup",
            command=self._run_uninstall_startup_tools,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            startup_btns, text="Check status", command=self._refresh_tool_status,
        ).pack(side="left")

        # The Idle Tour's own settings file, as a form.
        self._build_idle_tour_settings(helpers_lf)

        # The buttons name the wheel, and the statuses follow it.
        self._tools_wheel_var.trace_add("write", lambda *_a: self._on_tools_wheel_changed())
        self._on_tools_wheel_changed()

        # Auto-refresh on cabinet startup
        sched_frame = self.ttk.LabelFrame(
            helpers_lf, text="Auto-refresh on cabinet startup",
        )
        sched_frame.pack(fill="x", padx=6, pady=(2, 8))
        if sys.platform == "win32":
            self._help_text(
                sched_frame,
                text="Refresh all wheels at Windows login as the current user, without a console or UAC prompt. It waits for HyperSpin's intro video to end first. A new number of minutes counts once you click Enable auto-run again.",
            ).pack(fill="x", padx=6, pady=(2, 4))

            delay_row = self.ttk.Frame(sched_frame)
            delay_row.pack(fill="x", padx=6, pady=2)
            self.ttk.Label(delay_row, text="Minutes after the intro video ends:").pack(
                side="left",
            )
            from .startup_wait import bat_minutes
            self._tools_delay_var = self.tk.StringVar(
                value=f"{bat_minutes(self._refresh_bat_path()):g}",
            )
            self.ttk.Spinbox(
                delay_row, from_=0, to=60, textvariable=self._tools_delay_var,
                width=6,
            ).pack(side="left", padx=6)

            status_row = self.ttk.Frame(sched_frame)
            status_row.pack(anchor="w", padx=6, pady=(0, 4))
            self._autorefresh_status_label = self.ttk.Label(
                status_row, text="Status: checking…",
            )
            self._autorefresh_status_label.pack(side="left")

            sched_btns = self.ttk.Frame(sched_frame)
            sched_btns.pack(fill="x", padx=6, pady=(4, 6))
            self.ttk.Button(
                sched_btns, text="Enable auto-run",
                command=self._schedule_autorefresh,
            ).pack(side="left")
            self.ttk.Button(
                sched_btns, text="Disable auto-run",
                command=self._remove_autorefresh,
            ).pack(side="left", padx=6)
        else:
            self._responsive_label(
                sched_frame,
                text="Automatic startup refresh is available on Windows only.",
            ).pack(fill="x", padx=6, pady=(2, 6))

        # ── Scrub wheel data ───────────────────────────────────────────────────
        scrub_lf = self.ttk.LabelFrame(frame, text="Reset wheel data (scrub)")
        scrub_lf.pack(fill="x", pady=(0, 8))

        self._responsive_label(
            scrub_lf,
            text="Permanently deletes selected favorites or play statistics. Statistics cannot be regenerated. Choose a backup folder first, so Restore can put everything back.",
        ).pack(fill="x", padx=6, pady=(4, 6))

        # What to scrub
        scrub_what_row = self.ttk.Frame(scrub_lf)
        scrub_what_row.pack(anchor="w", padx=6, pady=2)
        self.ttk.Label(scrub_what_row, text="What to clear:").pack(side="left")
        self._scrub_favorites_var = self.tk.BooleanVar(value=True)
        self._scrub_stats_var = self.tk.BooleanVar(value=True)
        self._scrub_hs_favorites_var = self.tk.BooleanVar(value=False)
        _scrub_fav_chk = self.ttk.Checkbutton(
            scrub_what_row, text="Favorites", variable=self._scrub_favorites_var,
        )
        _scrub_fav_chk.pack(side="left", padx=(10, 4))
        _attach_tooltip(
            _scrub_fav_chk,
            "Empties ~/.spindoctor/favorites.json and removes:\n"
            "  • Databases/Favorites/Favorites.xml\n"
            "  • Media/Favorites/ (all files)\n"
            "  • Modules/PCLauncher/Favorites/ (all .ini launchers)\n\n"
            "Does NOT touch per-system HyperSpin favorites\n"
            "(<System>_Favorites.ini / favorites.txt). Check\n"
            "'HyperSpin per-system favorites' below to clear those too.",
            self.tk,
        )
        _scrub_stats_chk = self.ttk.Checkbutton(
            scrub_what_row, text="Play statistics", variable=self._scrub_stats_var,
        )
        _scrub_stats_chk.pack(side="left", padx=4)
        _attach_tooltip(
            _scrub_stats_chk,
            "Deletes all RocketLauncher Statistics.ini files. Scans:\n"
            "  • Settings/Global Statistics/<System>.ini  (classic)\n"
            "  • Settings/<System>/Statistics.ini  (legacy)\n"
            "  • Data/Statistics/<System>.ini  (newer RL)\n\n"
            "Also removes the Recently Played and Most Played wheel content.\n\n"
            "Pick games or wheels below to clear only their statistics\n"
            "and keep the rest.\n\n"
            "WARNING: Statistics.ini files cannot be regenerated — use\n"
            "'Backup first' below before scrubbing.",
            self.tk,
        )

        # Second row: HyperSpin per-system favorites (separate row — longer label)
        scrub_hs_row = self.ttk.Frame(scrub_lf)
        scrub_hs_row.pack(anchor="w", padx=6, pady=(0, 2))
        _scrub_hs_chk = self.ttk.Checkbutton(
            scrub_hs_row,
            text="HyperSpin per-system favorites (start fresh for fav sync)",
            variable=self._scrub_hs_favorites_var,
        )
        _scrub_hs_chk.pack(side="left", padx=(10, 4))
        _attach_tooltip(
            _scrub_hs_chk,
            "Clears the favorites that HyperSpin's F-key writes on a\n"
            "per-console basis. Three sources are removed:\n"
            "  • Databases/<System>/<System>_Favorites.ini\n"
            "  • Databases/<System>/favorites.txt\n"
            "  • favorite=\"1\" attributes in <System>.xml databases\n\n"
            "Use this when you want 'fav sync' to start from a blank\n"
            "slate — e.g. after curating your library and wanting only\n"
            "the games you still have to appear as favorites.\n\n"
            "Not checked by default — must be requested explicitly.\n"
            "Backupable via 'Backup first'.",
            self.tk,
        )

        # Which statistics: every wheel and game, or picked ones (edits, not deletes)
        scrub_pick_row = self.ttk.Frame(scrub_lf)
        scrub_pick_row.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(scrub_pick_row, text="Play statistics of:").pack(side="left")
        self._scrub_stats_mode_var = self.tk.StringVar(value=_SCRUB_STATS_MODES[0])
        self.ttk.Combobox(
            scrub_pick_row, textvariable=self._scrub_stats_mode_var,
            values=_SCRUB_STATS_MODES, state="readonly", width=26,
        ).pack(side="left", padx=6)
        scrub_names_row = self.ttk.Frame(scrub_lf)
        scrub_names_row.pack(fill="x", padx=6, pady=2)
        self.ttk.Label(scrub_names_row, text="Games:").pack(side="left")
        self._scrub_games_var = self.tk.StringVar()
        self.ttk.Entry(scrub_names_row, textvariable=self._scrub_games_var, width=34).pack(
            side="left", padx=6, fill="x", expand=True,
        )
        self.ttk.Label(scrub_names_row, text="Wheels:").pack(side="left")
        self._scrub_wheels_var = self.tk.StringVar()
        self.ttk.Entry(scrub_names_row, textvariable=self._scrub_wheels_var, width=24).pack(
            side="left", padx=6, fill="x", expand=True,
        )
        self._help_text(
            scrub_lf,
            text="Leave Wheels empty for every wheel. Names take * and ? wildcards; separate "
                 "several with |. Game names are the ones RocketLauncher records, as in the "
                 "wheel's database. Picking games or wheels clears only their statistics: "
                 "the files are edited, not deleted, and the Recently Played and Most Played "
                 "wheels keep their games until you refresh them on Custom Wheels.",
        ).pack(fill="x", padx=6)

        # Optional backup directory
        scrub_bk_row = self.ttk.Frame(scrub_lf)
        scrub_bk_row.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(scrub_bk_row, text="Backup to:").pack(side="left")
        self._scrub_backup_var = self._backup_dir_var()
        self.ttk.Entry(scrub_bk_row, textvariable=self._scrub_backup_var, width=50).pack(
            side="left", padx=6, fill="x", expand=True,
        )
        self.ttk.Button(
            scrub_bk_row, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._scrub_backup_var, "Pick folder to save scrub backup"
            ),
        ).pack(side="left")

        self._responsive_label(
            scrub_lf,
            text="Leave Backup blank to skip it, which is not recommended for statistics.",
        ).pack(fill="x", padx=6, pady=(0, 4))

        # Scrub button
        scrub_btn_row = self.ttk.Frame(scrub_lf)
        scrub_btn_row.pack(anchor="w", padx=6, pady=(2, 6))
        self.ttk.Button(
            scrub_btn_row, text="Scrub",
            command=self._run_scrub,
        ).pack(side="left")

        # Restore section
        scrub_restore_lf = self.ttk.LabelFrame(scrub_lf, text="Restore from scrub backup")
        scrub_restore_lf.pack(fill="x", padx=6, pady=(8, 6))

        scrub_restore_path_row = self.ttk.Frame(scrub_restore_lf)
        scrub_restore_path_row.pack(fill="x", padx=6, pady=(4, 2))
        self.ttk.Label(scrub_restore_path_row, text="Backup folder:").pack(side="left")
        self._scrub_restore_path_var = self._backup_dir_var()
        self.ttk.Entry(
            scrub_restore_path_row, textvariable=self._scrub_restore_path_var, width=50,
        ).pack(side="left", padx=6, fill="x", expand=True)
        self.ttk.Button(
            scrub_restore_path_row, text="Browse",
            command=lambda: self._browse_backup_dir(
                self._scrub_restore_path_var,
                "Pick scrub backup folder (scrub-<timestamp>)",
            ),
        ).pack(side="left")

        scrub_restore_btn_row = self.ttk.Frame(scrub_restore_lf)
        scrub_restore_btn_row.pack(anchor="w", padx=6, pady=(2, 6))
        self.ttk.Button(
            scrub_restore_btn_row, text="Restore",
            command=self._run_scrub_restore,
        ).pack(side="left")

        self._refresh_autorefresh_status()
        return frame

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
        """Idle Tour's settings file as a form. Load reads it here; Save runs
        `toolkit idle-tour-settings`, which changes only those keys."""
        lf = self.ttk.LabelFrame(parent, text="Idle Tour settings")
        lf.pack(fill="x", padx=6, pady=(2, 8))
        self._help_text(
            lf,
            text="While HyperSpin's own idle mode runs, Idle Tour changes wheels as a video ends: back to the main menu after the games or minutes in a console, and into the console just shown after the consoles or minutes on the main menu, whichever comes first (0 switches one off). On a game or console with no video, where HyperSpin would wait its whole idle time, it presses Down after the seconds set (0 = wait), and with its box checked also on a video that has already played since it came into the wheel, after the repeated-video seconds, so one clip copied to many games plays once per visit. Back on the main menu, where HyperSpin shows the console just left again, it steps that many places on at once, to a random console it may open, instead of playing that console's video a second time (0 = no step). If nothing has moved for the minutes set and the video is over, it presses Down once, so it can't stand still on one item for good (0 = off). Checked consoles are never opened. It keeps touring for as long as HyperSpin runs; its key presses count as input to Windows, so to let Windows turn the screen off, set Stop touring after to a number of minutes. Save writes these values to Idle Tour settings.ini at once and leaves the rest of the file as it is; the tour reads them when HyperSpin starts.",
        ).pack(fill="x", padx=6, pady=(2, 4))
        self._idle_tour_file_label = self.ttk.Label(lf, text="", foreground=_FG_DIM)
        self._idle_tour_file_label.pack(anchor="w", padx=6, pady=(0, 2))

        form = self.ttk.Frame(lf)
        form.pack(fill="x", padx=6, pady=2)
        self._idle_tour_enabled_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(
            form, text="Enabled", variable=self._idle_tour_enabled_var,
        ).grid(row=0, column=0, columnspan=5, sticky="w", pady=2)
        self._idle_tour_vars = {n[0]: self.tk.StringVar() for n in self._IDLE_TOUR_NUMBERS}
        layout = (
            ("In a console", (("games_per_console", "games"), ("console_minutes", "minutes"))),
            ("On the main menu", (("consoles_on_main_menu", "consoles"), ("main_menu_minutes", "minutes"))),
            ("Stop touring after", (("tour_max_minutes", "minutes (0 = never)"),)),
            ("No video: Down after", (("no_video_seconds", "seconds (0 = wait for HyperSpin)"),)),
        )
        tops = {n[0]: n[3] for n in self._IDLE_TOUR_NUMBERS}
        tops["repeat_seconds"] = 3600
        self._idle_tour_repeat_secs_var = self.tk.StringVar()
        boxes_vars = dict(self._idle_tour_vars, repeat_seconds=self._idle_tour_repeat_secs_var)

        def number_row(row, label, boxes):
            self.ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            for col, (field, unit) in enumerate(boxes):
                self.ttk.Spinbox(
                    form, from_=0, to=tops[field], textvariable=boxes_vars[field], width=6,
                ).grid(row=row, column=1 + 2 * col, sticky="w", pady=2)
                self.ttk.Label(form, text=unit).grid(
                    row=row, column=2 + 2 * col, sticky="w", padx=(4, 16), pady=2,
                )

        for row, (label, boxes) in enumerate(layout, start=1):
            number_row(row, label, boxes)
        self._idle_tour_repeats_var = self.tk.BooleanVar(value=True)
        self.ttk.Checkbutton(
            form, text="Down on a video that already played in this wheel "
                       "(the same file under another game's name, or the same game again)",
            variable=self._idle_tour_repeats_var,
        ).grid(row=len(layout) + 1, column=0, columnspan=5, sticky="w", pady=2)
        number_row(len(layout) + 2, "Repeated video: Down after",
                   (("repeat_seconds", "seconds (empty = as with no video)"),))
        number_row(len(layout) + 3, "Back on the main menu, step",
                   (("return_spin_min", "to"), ("return_spin_max", "places on (0 = no step)")))
        number_row(len(layout) + 4, "Nothing moves: Down after",
                   (("stall_minutes", "minutes (0 = off)"),))

        self.ttk.Label(lf, text="Never open these consoles:").pack(anchor="w", padx=6, pady=(4, 0))
        skip_frame, skip_rows, skip_canvas = self._make_scrollable_frame(lf, horizontal=False)
        skip_frame.pack(fill="x", padx=6, pady=(2, 2))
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
            text="Check a console to keep the tour out of it. The list is HyperSpin's main menu; names on the skip list that aren't on it stay at the end. Wheels with no database are never opened either.",
        ).pack(fill="x", padx=6, pady=(0, 2))

        btns = self.ttk.Frame(lf)
        btns.pack(anchor="w", padx=6, pady=(4, 6))
        self.ttk.Button(
            btns, text="Load current settings",
            command=self._load_idle_tour_settings,
        ).pack(side="left")
        self.ttk.Button(
            btns, text="Save settings",
            command=self._save_idle_tour_settings,
        ).pack(side="left", padx=6)
        self._load_idle_tour_settings(announce=False)

    def _idle_tour_settings_path(self) -> Optional[Path]:
        from .idle_tour import settings_location

        try:
            return settings_location(load_config())
        except Exception:  # noqa: BLE001 — an unreadable Startup Script reads as "not installed"
            return None

    def _load_idle_tour_settings(self, announce: bool = True) -> None:
        """Fill the form from the settings file (the defaults while there is
        none yet) and the skip list from Main Menu.xml."""
        from . import idle_tour as it

        path = self._idle_tour_settings_path()
        exists = path is not None and path.is_file()
        settings = it.read_settings(path if exists else None)
        kinds = {e.field: e.kind for e in it.EDITABLE}
        self._idle_tour_enabled_var.set(settings.enabled)
        self._idle_tour_repeats_var.set(settings.skip_repeat_videos)
        for field, var in self._idle_tour_vars.items():
            var.set(it.setting_text(kinds[field], getattr(settings, field)))
        self._idle_tour_repeat_secs_var.set(it.setting_text(kinds["repeat_seconds"], settings.repeat_seconds))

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
        text = self._show_idle_tour_file(path)
        if announce:
            self._set_status("Idle Tour settings loaded." if exists else text)

    def _show_idle_tour_file(self, path: Optional[Path]) -> str:
        if path is None:
            text = "Set the HyperSpin and RocketLauncher folders on the Setup tab first."
        elif path.is_file():
            text = f"File: {path}"
        else:
            text = (f"Not installed yet ({path}): install Idle Tour above first; "
                    "until then these are the defaults.")
        self._idle_tour_file_label.configure(text=text)
        return text

    def _idle_tour_form(self) -> list:
        """What the form holds, to tell whether something was typed since it was filled."""
        return [v.get() for v in (self._idle_tour_enabled_var, self._idle_tour_repeats_var,
                                  self._idle_tour_repeat_secs_var, *self._idle_tour_vars.values(),
                                  *self._idle_tour_skip_vars.values())]

    def _on_startup_tools_changed(self, _rc: int) -> None:
        self._refresh_tool_status()
        if self._idle_tour_form() == self._idle_tour_loaded:
            self._load_idle_tour_settings(announce=False)
        else:
            self._show_idle_tour_file(self._idle_tour_settings_path())

    def _save_idle_tour_settings(self) -> None:
        path = self._idle_tour_settings_path()
        if path is None or not path.is_file():
            self._flash_validation(
                "Install Idle Tour first (check it, then Add to HyperSpin's startup): "
                "that writes its settings file."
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
            on_complete=lambda rc: rc == 0 and self._load_idle_tour_settings(announce=False),
        )

    def _build_tool_checklist(self, parent, helpers) -> None:
        """One row per tool: its checkbox, what it does and where it is
        installed, all shown without hovering."""
        grid = self.ttk.Frame(parent)
        grid.pack(fill="x", padx=6, pady=(2, 4))
        grid.columnconfigure(1, weight=3)
        grid.columnconfigure(2, weight=2)
        for column, heading in enumerate(("Tool", "What it does", "Status")):
            self.ttk.Label(grid, text=heading, style="Help.TLabel").grid(
                row=0, column=column, sticky="w", padx=(0, 12), pady=(0, 2),
            )
        for row, helper in enumerate(helpers, start=1):
            var = self.tk.BooleanVar(value=False)
            self._tools_pick_vars[helper.key] = var
            self.ttk.Checkbutton(grid, text=helper.name, variable=var).grid(
                row=row, column=0, sticky="nw", padx=(0, 12), pady=1,
            )
            self._responsive_label(
                grid, text=self._tool_description(helper),
            ).grid(row=row, column=1, sticky="new", padx=(0, 12), pady=1)
            status = self._responsive_label(grid, text="")
            status.grid(row=row, column=2, sticky="new", pady=1)
            self._tools_status_labels[helper.key] = status

    @staticmethod
    def _tool_description(helper) -> str:
        """The helper's summary as a sentence; the group heading already says
        a startup tool starts with HyperSpin."""
        text = helper.summary.replace(" (starts with HyperSpin)", "")
        return text[:1].upper() + text[1:] + "."

    def _tools_wheel_name(self) -> str:
        wheel = self._tools_wheel_var.get().strip()
        if wheel.endswith(_NOT_IN_WHEEL_SUFFIX):
            wheel = wheel[:-len(_NOT_IN_WHEEL_SUFFIX)].strip()
        return wheel

    def _on_tools_wheel_changed(self) -> None:
        wheel = self._tools_wheel_name()
        target = f"{wheel} wheel" if wheel else "wheel"
        self._tools_wheel_install_btn.configure(text=f"Install into {target}")
        self._tools_wheel_uninstall_btn.configure(text=f"Uninstall from {target}")
        self._refresh_tool_status()

    def _refresh_tool_status(self) -> None:
        """Show where each tool is installed (read-only)."""
        labels = getattr(self, "_tools_status_labels", None)
        if not labels:
            return
        from .toolkit_status import NOT_INSTALLED, statuses

        try:
            outdir = self._tools_outdir_var.get().strip()
            found = statuses(load_config(), self._tools_wheel_name(),
                             Path(outdir) if outdir else None)
        except Exception as exc:  # noqa: BLE001 - no config yet, etc.: say so in the list
            found = {key: f"couldn't check: {exc}" for key in labels}
        for key, label in labels.items():
            text = found.get(key, "")
            if text.startswith(NOT_INSTALLED):
                style = "Help.TLabel"
            elif text.startswith(("files only", "couldn't")) or ", but " in text:
                style = "Warn.TLabel"
            else:
                style = "TLabel"
            try:
                label.configure(text=text, style=style)
            except Exception:  # noqa: BLE001 - the page is being torn down
                return

    def _checked_tool_helpers(self, button: str, helpers=None):
        """The tools checked among *helpers* (default: all), or None (after a
        status-bar prompt) when none are."""
        from .toolkit_helpers import HELPERS

        pool = HELPERS if helpers is None else helpers
        picked = [h for h in pool if self._tools_pick_vars[h.key].get()]
        if not picked:
            others = [h for h in HELPERS if h not in pool and self._tools_pick_vars[h.key].get()]
            if others and all(h.startup for h in others):
                self._flash_validation(
                    "Idle Tour and HyperSpin Watchdog start with HyperSpin, not from a "
                    "wheel: use Add to HyperSpin's startup for them."
                )
            elif others:
                self._flash_validation(
                    f"{button} is for Idle Tour and HyperSpin Watchdog: check them under "
                    "Start with HyperSpin. Wheel tools go in with the buttons under their list."
                )
            else:
                self._flash_validation(f"Check at least one tool before clicking {button}.")
            return None
        return picked

    @staticmethod
    def _tool_args(picked) -> "list[str]":
        return ["--tool", ",".join(h.key for h in picked)]

    def _tools_apply(self) -> bool:
        apply_var = self._global_apply_var
        return bool(apply_var is not None and apply_var.get())

    def _run_install_tools(self) -> None:
        from .toolkit_helpers import WHEEL_HELPERS

        picked = self._checked_tool_helpers("Install for the Tools menu", WHEEL_HELPERS)
        if picked is None:
            return
        args = ["install-tools"] + self._tool_args(picked)
        outdir = self._tools_outdir_var.get().strip()
        if outdir:
            args += ["--output-dir", outdir]
        # Without --apply install-tools only shows what it would write.
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=lambda _rc: self._refresh_tool_status())

    def _run_install_startup_tools(self) -> None:
        from .toolkit_helpers import STARTUP_HELPERS

        picked = self._checked_tool_helpers("Add to HyperSpin's startup", STARTUP_HELPERS)
        if picked is None:
            return
        wait = self._parse_autorun_delay(self._startup_wait_var)
        if wait == -1:
            return
        args = ["install-tools"] + self._tool_args(picked)
        outdir = self._tools_outdir_var.get().strip()
        if outdir:
            args += ["--output-dir", outdir]
        if wait is not None:
            args += ["--after-intro-minutes", str(wait)]
        # Without --apply nothing is written, the Startup Script included.
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=self._on_startup_tools_changed)

    def _run_uninstall_startup_tools(self) -> None:
        from .toolkit_helpers import STARTUP_HELPERS

        picked = self._checked_tool_helpers("Remove from HyperSpin's startup", STARTUP_HELPERS)
        if picked is None:
            return
        if self._tools_apply() and not self.messagebox.askyesno(
            "Confirm removal",
            "Stop starting these with HyperSpin?\n\n"
            + "\n".join(f"  • {h.name}" for h in picked) + "\n\n"
            "This takes their entries out of HyperSpin's Startup Script (after a "
            "backup) and deletes their .bat and settings files.",
        ):
            return
        args = ["uninstall-tools"] + self._tool_args(picked)
        outdir = self._tools_outdir_var.get().strip()
        if outdir:
            args += ["--output-dir", outdir]
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=self._on_startup_tools_changed)

    def _run_install_tools_into_wheel(self) -> None:
        from .toolkit_helpers import WHEEL_HELPERS

        wheel = self._tools_wheel_name()
        if not wheel:
            self._flash_validation(
                "Pick the wheel to install into (e.g. 'Toolkit') first."
            )
            return
        picked = self._checked_tool_helpers(f"Install into {wheel} wheel", WHEEL_HELPERS)
        if picked is None:
            return
        args = ["install-tools"] + self._tool_args(picked) + ["--add-to-system", wheel]
        # Without --apply install-tools only shows what it would change.
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=lambda _rc: self._refresh_tool_status())

    def _run_uninstall_tools_from_wheel(self) -> None:
        from .toolkit_helpers import WHEEL_HELPERS

        wheel = self._tools_wheel_name()
        if not wheel:
            self._flash_validation(
                "Pick the wheel to uninstall from (e.g. 'Toolkit') first."
            )
            return
        picked = self._checked_tool_helpers(f"Uninstall from {wheel} wheel", WHEEL_HELPERS)
        if picked is None:
            return
        if self._tools_apply() and not self.messagebox.askyesno(
            "Confirm uninstall",
            f"Remove these SpinDoctor tools from the '{wheel}' wheel?\n\n"
            + "\n".join(f"  • {h.name}" for h in picked) + "\n\n"
            "This deletes their .bat and .ini files from the PCLauncher "
            "folder and removes their <game> entries from "
            f"{wheel}.xml. This cannot be undone (except by installing "
            "them again).",
        ):
            return
        args = ["uninstall-tools"] + self._tool_args(picked) + ["--add-to-system", wheel]
        if self._tools_apply():
            args.append("--apply")
        self._run_cli("spindoctor", args, on_complete=lambda _rc: self._refresh_tool_status())

    # ── Auto-refresh on startup (Windows Task Scheduler) ──────────────────────

    def _refresh_bat_path(self) -> Path:
        """Path the refresh bat lives (or would live) at — always
        ``~/.spindoctor/spindoctor-refresh-wheels.bat``. Does NOT create
        the directory; only :func:`_write_refresh_bat` does that, so
        computing this path for a staleness check never touches disk."""
        return Path.home() / ".spindoctor" / "spindoctor-refresh-wheels.bat"

    def _refresh_exe_refs(self) -> "tuple[str, str, str]":
        """Command tokens for fav/recent/stats against the *currently
        running* install — frozen: this EXE's embedded workers; source:
        bare command names. Shared by :func:`_write_refresh_bat` and the
        staleness check in :func:`_refresh_autorefresh_status` so the two
        can never drift out of sync with each other."""
        from ._runtime import tool_command_text

        return tuple(tool_command_text(name) for name in (
            "spindoctor-fav", "spindoctor-recent", "spindoctor-stats",
        ))

    def _write_refresh_bat(self, after_intro_minutes: Optional[float] = None) -> Path:
        """Write spindoctor-refresh-wheels.bat and return its path.

        It first waits until *after_intro_minutes* (default 2) after
        HyperSpin's intro has ended (:mod:`spindoctor.startup_wait`), before
        any SpinDoctor EXE loads.

        Always written to ``~/.spindoctor/`` — the same stable location
        ``config.json`` already uses — regardless of frozen/source
        install. NOT next to the frozen exe: portable Windows installs
        unzip each release into its own version-numbered folder (e.g.
        ``spindoctor-win10-v2.11.0\\``), so a bat/vbs pair stored there
        gets silently orphaned the next time the cabinet owner upgrades
        into a new folder — the registered Task Scheduler entry would
        keep pointing at a script that may no longer exist. Writing here
        instead means the Task Scheduler task's target path never needs
        to change across upgrades; only its *contents* (which reference
        the executable's embedded workers on a frozen install) need a refresh
        — re-click "Enable auto-run" once after upgrading.

        Each sub-command is wrapped with ``START /LOW /B /WAIT`` so the
        spindoctor executables run at Windows IDLE process priority — they
        only consume CPU cycles that HyperSpin and RocketLauncher don't
        need, keeping the cabinet fully responsive during the refresh.
        Tracks a FAILED flag across all three steps (rather than just the
        last command's errorlevel) and exits with it, so Task Scheduler's
        Last Result reflects a failure in *any* step, not only the last.
        On a frozen install it first quits quietly if the EXE is gone:
        otherwise each ``start`` makes Windows show "Windows cannot find
        ..." on the cabinet screen at every log on (three of them).
        """
        from . import autostart
        from ._runtime import missing_exe_guard
        from .startup_wait import task_lines

        bat_dir = Path.home() / ".spindoctor"
        bat_dir.mkdir(parents=True, exist_ok=True)
        fav, recent, stats = self._refresh_exe_refs()
        lines = (
            "@echo off\r\n"
            f"{missing_exe_guard()}"
            f"{task_lines(after_intro_minutes)}"
            "set FAILED=0\r\n"
            f'start /LOW /B /WAIT "" {fav} rebuild --apply\r\n'
            "if errorlevel 1 set FAILED=1\r\n"
            f'start /LOW /B /WAIT "" {recent} rebuild --apply\r\n'
            "if errorlevel 1 set FAILED=1\r\n"
            f'start /LOW /B /WAIT "" {stats} build-wheel --apply\r\n'
            "if errorlevel 1 set FAILED=1\r\n"
            "exit /b %FAILED%\r\n"
        )
        bat_path = self._refresh_bat_path()
        autostart.write_task_bat(bat_path, lines)
        return bat_path

    def _write_vbs_shim(self, bat_path: Path) -> Path:
        """Write a VBScript shim that invokes *bat_path* in a hidden window.

        ``wscript.exe //B shim.vbs`` is the task's actual /TR command.  The
        VBS calls ``WshShell.Run(bat, 0, True)`` — window style 0 = hidden,
        bWaitOnReturn = True — so no cmd.exe console window ever surfaces on
        the cabinet screen during the scheduled refresh.

        Embeds *bat_path*'s full, already-known absolute path directly
        rather than having the VBS re-derive its own folder at runtime —
        the previous approach had a real, confirmed-on-a-real-cabinet bug
        (see ``spindoctor/introvideo.py``'s ``_write_swap_vbs``, which had
        the identical pattern): a backslash-escaping mistake in the
        Python source building the VBS's `InStrRev` search argument made
        it search for two consecutive backslashes instead of one, which
        never matches a normal single-backslash Windows path, so the
        computed bat path silently collapsed to a bare filename with no
        folder. That only "worked" when double-clicked (Explorer sets the
        working directory to the file's own folder) and silently failed
        every time Task Scheduler ran the identical command (which does
        not use that folder as an action's working directory). Embedding
        the full path removes the dependency on working directory, and
        this whole class of bug, entirely. Also captures ``ws.Run``'s
        return value and exits with it via ``WScript.Quit`` so Task
        Scheduler's Last Result reflects whether the refresh actually
        succeeded, instead of always reporting 0.
        """
        from . import autostart

        vbs_content = (
            "' SpinDoctor wheel-refresh hidden launcher\r\n"
            "' Generated by spindoctor-gui — do not edit.\r\n"
            'Set ws = CreateObject("WScript.Shell")\r\n'
            f'rc = ws.Run(Chr(34) & "{bat_path}" & Chr(34), 0, True)\r\n'
            "WScript.Quit(rc)\r\n"
        )
        return autostart.write_task_vbs(bat_path, vbs_content)

    def _autorefresh_command(self, vbs_path: Path) -> str:
        # schtasks /TR has a 261-character hard limit.  Embedding three
        # full exe paths in a PowerShell one-liner easily blows past that
        # on cabinet installs where the SpinDoctor folder lives under a
        # long user path.  Solution: write a companion bat + VBS pair and
        # point the task at the VBS.
        # "wscript.exe //B path" is ~24 chars + the vbs path — stays
        # short regardless of install location.
        # //B suppresses any MsgBox / InputBox dialogs the script might
        # accidentally trigger; the VBS itself uses ws.Run(..., 0, True)
        # so no console window ever appears on the cabinet screen.
        return f'wscript.exe //B "{vbs_path}"'

    def _repair_refresh_task(self) -> bool:
        """Point the wheel-refresh logon task at this EXE when the one it runs is gone.

        Same rule as :func:`spindoctor.introvideo.repair_autorun`: frozen
        installs only, and only when the program the ``.bat`` runs no longer
        exists, so two installs side by side never take the task from each
        other. Rewrites the ``.bat`` and ``.vbs`` in place, keeping its wait;
        the task still runs the same ``.vbs``, so Task Scheduler is left
        alone. A ``.vbs`` that can't find the ``.bat`` is rewritten alone.
        Returns True when it rewrote either.
        """
        from . import autostart
        from .startup_wait import bat_minutes

        if not getattr(sys, "frozen", False):
            return False
        bat_path = self._refresh_bat_path()
        exe_gone = autostart.runs_missing_exe(bat_path)
        if not exe_gone and not autostart.vbs_misses_bat(bat_path):
            return False
        if not autostart.task_exists():
            return False
        if exe_gone:
            self._write_refresh_bat(bat_minutes(bat_path))
        self._write_vbs_shim(bat_path)
        return True

    def _repair_logon_tasks(self) -> None:
        """At launch, point the wheel-refresh and intro-video logon tasks at
        this EXE when Windows can't find what they run, and say so in Output and
        the status bar. Runs off the Tk thread: each check may start
        ``schtasks.exe``. Without it, an upgrade that renamed or moved the EXE
        (3.4.0 renamed ``spindoctor-gui.exe``) left Windows showing "Windows
        cannot find ..." at every log on, once per command the tasks run,
        until the owner found and re-clicked Enable auto-run."""
        if not getattr(sys, "frozen", False):
            return

        def work():
            from . import introvideo

            fixed = []
            for name, repair in (
                ("wheel refresh", self._repair_refresh_task),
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

    def _refresh_autorefresh_status(self, *, op_failed: bool = False) -> None:
        """Update the always-visible status label without requiring a click —
        mirrors the Intro Video tab's auto-run status label. Guarded with
        getattr since the label only exists on win32 (see _build_tools_tab).

        Also detects a stale registration: the task is enabled, but the
        generated .bat no longer reflects the currently-running install
        (missing outright, or — frozen installs only — doesn't reference
        this executable's embedded workers, e.g.
        after upgrading into a new version folder without re-clicking
        Enable auto-run), or its .vbs can't find the .bat. The first isn't
        checked on a source install: the .bat calls bare command names
        there, nothing version-specific to go stale.

        `op_failed=True` is passed by the Enable path when registration just
        failed (e.g. access denied without admin). A failed `/Create` can't
        overwrite a task left over from an earlier attempt, so
        `task_exists()` would still report it and the label would misleadingly
        read "enabled". When the enable failed we never show plain "enabled":
        a lingering task is reported as "Outdated" (needs re-running as admin),
        and no task as "disabled".
        """
        label = getattr(self, "_autorefresh_status_label", None)
        if label is None:
            return
        request_attr = "_autorefresh_status_label_request"
        request = getattr(self, request_attr, 0) + 1
        setattr(self, request_attr, request)

        def work():
            from . import autostart
            try:
                registered = autostart.task_exists()
            except autostart.NotSupportedError:
                return dict(text="Status: not available (Windows only)", style="TLabel")
            except RuntimeError as exc:
                return dict(text=f"Status: unknown ({exc})", style="Warn.TLabel")
            if not registered:
                return dict(text="Status: disabled", style="TLabel")
            if op_failed:
                return dict(
                    text="Outdated: run Enable auto-run as Administrator",
                    style="Warn.TLabel",
                )
            bat_path = self._refresh_bat_path()
            stale = autostart.vbs_misses_bat(bat_path)
            if not stale and getattr(sys, "frozen", False):
                if not bat_path.exists():
                    stale = True
                else:
                    bat_text = autostart.read_task_bat(bat_path)
                    stale = not all(ref in bat_text for ref in self._refresh_exe_refs())
            if stale:
                return dict(
                    text="Outdated: Enable auto-run to fix",
                    style="Warn.TLabel",
                )
            else:
                return dict(text="Status: enabled", style="TLabel")

        def done(options):
            if getattr(self, request_attr, None) == request:
                label.configure(**options)

        self._run_background(work, done, lambda _exc: None)

    def _parse_delay_minutes(self) -> "Optional[float]":
        return self._parse_autorun_delay(self._tools_delay_var)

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

    def _schedule_autorefresh(self) -> None:
        from . import autostart
        from .startup_wait import bat_minutes
        delay = self._parse_delay_minutes()
        if delay == -1:
            return
        if delay is None:
            delay = bat_minutes(self._refresh_bat_path())
        if not self._global_apply_var.get():
            bat_path = self._refresh_bat_path()
            self._preview_autorefresh(
                f"autorefresh schedule --delay-minutes {delay:g}",
                f"Would write {bat_path} and {bat_path.with_suffix('.vbs')}\n"
                f"Would register Task Scheduler task '{autostart.DEFAULT_LOGON_TASK}', which refreshes the "
                f"wheels {delay:g} minute(s) after HyperSpin's intro video ends.\n")
            return
        # Build a command string that mirrors the Intro Video auto-run row
        # in the Logs tab: a verb + the delay argument, echoed as a `$ …`
        # header before the operational output. Keeps the two auto-run
        # features visually consistent in the history even though this one
        # runs in-process rather than shelling out to the CLI.
        argv_str = f"autorefresh schedule --delay-minutes {delay:g}"
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        record = _RunRecord(
            started_at=started_at,
            argv_str=argv_str,
            dry_run=False,
        )
        record.command_slug = "autorefresh_schedule"
        header = f"$ {argv_str}\n"
        self._append_output(header)
        record.append(header)
        try:
            bat_path = self._write_refresh_bat(delay)
            vbs_path = self._write_vbs_shim(bat_path)
            bat_text = (
                f"[Auto-refresh] wrote launcher bat → {bat_path}\n"
                f"[Auto-refresh] wrote hidden-run shim → {vbs_path}\n"
            )
            self._append_output(bat_text)
            record.append(bat_text)
            result = autostart.create_logon_task(
                self._autorefresh_command(vbs_path),
            )
        except autostart.NotSupportedError as exc:
            self._flash_validation(str(exc))
            return
        except (ValueError, RuntimeError, OSError) as exc:
            summary = (
                "Could not write bat/vbs file"
                if isinstance(exc, OSError)
                else "Could not schedule task"
            )
            # Route to the Output panel + History (failed run) instead of a
            # modal dialog — the error stays visible in the log, and the
            # status label is refreshed with op_failed so it never reads
            # "enabled" when registration actually failed.
            err_text = f"[error] {summary}: {exc}\n"
            self._append_output(err_text)
            record.append(err_text)
            record.exit_code = 1
            self._run_history.append(record)
            self._refresh_logs_tab()
            self._flash_status(f"{summary} — see Output/Logs.")
            self._refresh_autorefresh_status(op_failed=True)
            return
        task_text = (
            f"[Task Scheduler] created '{result.name}' → "
            f"{result.command}\n{result.output}\n"
            f"Launcher bat: {bat_path}\n"
            f"Hidden-run shim: {vbs_path}\n"
            "Reboot or log out and back in to activate it.\n"
        )
        self._append_output(task_text)
        record.append(task_text)
        record.exit_code = 0
        self._run_history.append(record)
        self._refresh_logs_tab()
        self._flash_status(f"Auto-refresh task '{result.name}' registered.")
        self._refresh_autorefresh_status()

    def _preview_autorefresh(self, argv_str: str, text: str) -> None:
        """Say in Output and History what an auto-run button would do with Apply changes on."""
        record = _RunRecord(
            started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), argv_str=argv_str, dry_run=True)
        record.command_slug = argv_str.split(" --")[0].replace(" ", "_")
        text = f"[DRY RUN] {argv_str}\n{text}Nothing written: Apply changes is off.\n"
        self._append_output(text)
        record.append(text)
        record.exit_code = 0
        self._run_history.append(record)
        self._refresh_logs_tab()
        self._flash_status("[DRY RUN] Nothing changed. Turn on Apply changes and click again to commit.")

    def _remove_autorefresh(self) -> None:
        from . import autostart
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            if not autostart.task_exists():
                self._flash_status(
                    f"No task named '{autostart.DEFAULT_LOGON_TASK}' is "
                    "registered — nothing to remove.",
                )
                return
            if not self._global_apply_var.get():
                self._preview_autorefresh(
                    "autorefresh remove",
                    f"Would remove Task Scheduler task '{autostart.DEFAULT_LOGON_TASK}'.\n")
                return
            output = autostart.delete_logon_task()
        except autostart.NotSupportedError as exc:
            self._flash_validation(str(exc))
            return
        except RuntimeError as exc:
            self._report_action_error(
                "autorefresh remove", "Could not remove task", str(exc),
            )
            return
        header = "$ autorefresh remove\n"
        output_text = f"[Task Scheduler] removed task.\n{output}\n"
        self._append_output(header + output_text)
        record = _RunRecord(
            started_at=started_at,
            argv_str="autorefresh remove",
            dry_run=False,
        )
        record.command_slug = "autorefresh_remove"
        record.append(header + output_text)
        record.exit_code = 0
        self._run_history.append(record)
        self._refresh_logs_tab()
        self._flash_status("Auto-refresh task deleted.")
        self._refresh_autorefresh_status()

    # ── Intro Video tab ───────────────────────────────────────────────────────

    def _build_introvideo_tab(self, parent):
        frame = self.ttk.Frame(parent, padding=12)
        self._help_text(
            frame,
            text="The pool folder on Setup contains enabled intro videos. Add copies videos in; Remove moves them to Disabled; Restore enables them again. Use Ctrl/Shift to select several. Use selected makes the video selected in the list the intro; Swap now picks a random enabled one. Auto-run picks a random one too, so disable it to keep the video you chose.",
        ).pack(fill="x", pady=(0, 10))

        self._introvideo_setup_note = self.ttk.Label(
            frame, text="", foreground=_FG_DIM, wraplength=self._px(860), justify="left",
        )

        list_lf = self._introvideo_list_frame = self.ttk.LabelFrame(frame, text="Videos")
        list_lf.pack(fill="both", expand=True, pady=(0, 8))

        tree_frame = self.ttk.Frame(list_lf)
        tree_frame.pack(fill="both", expand=True, padx=6, pady=(6, 4))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)

        columns = ("status", "length", "plays")
        tree = self.ttk.Treeview(
            tree_frame, columns=columns, show="tree headings", height=12,
            selectmode="extended",
        )
        tree.heading("#0", text="File")
        tree.heading("status", text="Status")
        tree.heading("length", text="Length")
        tree.heading("plays", text="Plays in HyperSpin")
        tree.column("#0", width=self._px(380))
        tree.column("status", width=self._px(100), anchor="center")
        tree.column("length", width=self._px(90), anchor="e")
        tree.column("plays", width=self._px(320))
        tscroll = self._vertical_scrollbar(tree_frame, tree)
        tree.grid(row=0, column=0, sticky="nsew")
        tscroll.grid(row=0, column=1, sticky="ns")
        self._introvideo_tree = tree

        btn_row = self.ttk.Frame(list_lf)
        btn_row.pack(anchor="w", padx=6, pady=(0, 8))
        self.ttk.Button(
            btn_row, text="↻ Refresh",
            command=self._refresh_introvideo_list,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Add video(s)",
            command=self._introvideo_add,
        ).pack(side="left", padx=6)
        self.ttk.Button(
            btn_row, text="Remove selected",
            command=self._introvideo_remove,
        ).pack(side="left")
        self.ttk.Button(
            btn_row, text="Restore selected",
            command=self._introvideo_restore,
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            btn_row, text="Use selected",
            command=self._introvideo_use_selected,
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            btn_row, text="Swap now",
            command=self._introvideo_swap,
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            btn_row, text="Convert unplayable",
            command=self._introvideo_convert,
        ).pack(side="left", padx=(6, 0))

        # ── Auto-run on Windows login ─────────────────────────────────────
        autorun_lf = self.ttk.LabelFrame(frame, text="Auto-run on Windows login")
        autorun_lf.pack(fill="x", pady=(0, 8))
        self._help_text(
            autorun_lf,
            text="Swap the intro video after each Windows login, once HyperSpin's intro has ended (0 = as soon as it has); the new one plays the next time HyperSpin starts. Changes take effect when you click Enable auto-run.",
        ).pack(fill="x", padx=6, pady=(6, 6))
        delay_row = self.ttk.Frame(autorun_lf)
        delay_row.pack(anchor="w", padx=6, pady=(0, 6))
        self.ttk.Label(delay_row, text="Minutes after the intro video ends:").pack(side="left")
        from . import introvideo
        self._introvideo_autorun_delay_var = self.tk.StringVar(
            value=f"{introvideo.autorun_minutes():g}",
        )
        self.ttk.Spinbox(
            delay_row, from_=0, to=60,
            textvariable=self._introvideo_autorun_delay_var, width=6,
        ).pack(side="left", padx=(6, 0))
        status_row = self.ttk.Frame(autorun_lf)
        status_row.pack(anchor="w", padx=6, pady=(0, 8))
        self._introvideo_autorun_status_label = self.ttk.Label(
            status_row, text="Status: checking…",
        )
        self._introvideo_autorun_status_label.pack(side="left")
        self.ttk.Button(
            status_row, text="Enable auto-run",
            command=self._introvideo_install_autorun,
        ).pack(side="left", padx=(12, 0))
        self.ttk.Button(
            status_row, text="Disable auto-run",
            command=self._introvideo_uninstall_autorun,
        ).pack(side="left", padx=(6, 0))

        # ── Console start-up logos (emulators' boot ROM / BIOS intros) ────
        logos_lf = self.ttk.LabelFrame(frame, text="Console start-up logos")
        logos_lf.pack(fill="both", expand=True, pady=(0, 8))
        self._help_text(
            logos_lf,
            text="The emulators here can play a console's own start-up logo (Game Boy, PlayStation, Dreamcast…) before each game, so the logo can be turned on and off. Below the list are the ones that can't turn it on yet, such as one without the boot ROM or BIOS it needs. Close the emulators first.",
        ).pack(fill="x", padx=6, pady=(6, 6))
        logos_frame = self.ttk.Frame(logos_lf)
        logos_frame.pack(fill="both", expand=True, padx=6, pady=(0, 4))
        logos_frame.columnconfigure(0, weight=1)
        logos_frame.rowconfigure(0, weight=1)
        logos_tree = self.ttk.Treeview(
            logos_frame, columns=("consoles", "logo"),
            show="tree headings", height=8, selectmode="extended",
        )
        logos_tree.heading("#0", text="Emulator")
        logos_tree.heading("consoles", text="Consoles")
        logos_tree.heading("logo", text="Start-up logo now")
        logos_tree.column("#0", width=self._px(300))
        logos_tree.column("consoles", width=self._px(300))
        logos_tree.column("logo", width=self._px(130), anchor="center")
        logos_scroll = self._vertical_scrollbar(logos_frame, logos_tree)
        logos_tree.grid(row=0, column=0, sticky="nsew")
        logos_scroll.grid(row=0, column=1, sticky="ns")
        self._boot_intros_tree = logos_tree
        self._boot_intros_names: dict[str, str] = {}
        self._boot_intros_note = self.ttk.Label(
            logos_lf, text="", foreground=_FG_DIM, wraplength=self._px(860), justify="left",
        )
        self._boot_intros_note.pack(anchor="w", padx=6, pady=(0, 4))
        logos_btns = self.ttk.Frame(logos_lf)
        logos_btns.pack(anchor="w", padx=6, pady=(0, 8))
        self.ttk.Button(
            logos_btns, text="↻ Refresh", command=self._refresh_boot_intros_list,
        ).pack(side="left")
        self.ttk.Button(
            logos_btns, text="Turn on selected",
            command=lambda: self._boot_intros_set(True, selected=True),
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            logos_btns, text="Turn off selected",
            command=lambda: self._boot_intros_set(False, selected=True),
        ).pack(side="left", padx=(6, 0))
        self.ttk.Button(
            logos_btns, text="All on",
            command=lambda: self._boot_intros_set(True, selected=False),
        ).pack(side="left", padx=(12, 0))
        self.ttk.Button(
            logos_btns, text="All off",
            command=lambda: self._boot_intros_set(False, selected=False),
        ).pack(side="left", padx=(6, 0))

        self._refresh_introvideo_list()
        self._refresh_introvideo_autorun_status()
        self._refresh_boot_intros_list()
        return frame

    def _refresh_boot_intros_list(self) -> None:
        tree = getattr(self, "_boot_intros_tree", None)
        if tree is None:
            return
        from .boot_intros import survey

        cfg = load_config()
        self._boot_intros_shown_for = (cfg.rocketlauncher_dir, cfg.emulators_dir)
        request = self._boot_intros_request = getattr(self, "_boot_intros_request", 0) + 1
        note = getattr(self, "_boot_intros_note", None)
        if not tree.get_children():
            tree.insert("", "end", text="Reading the emulators' settings…", values=("", ""))

        def done(found):
            if request != self._boot_intros_request:
                return
            old = getattr(self, "_boot_intros_names", {})
            picked = {old.get(iid) for iid in tree.selection()} - {None}
            tree.delete(*tree.get_children())
            self._boot_intros_names = {}
            if isinstance(found, Exception):  # a broken settings file must not break the page
                tree.insert("", "end", text=f"Could not read emulator settings: {found}", values=("", ""))
                if note is not None:
                    note.configure(text="")
                return
            # What can be switched now. A logo that is on without its file counts:
            # turning it off is what lets those games start again.
            shown = [t for t in found.targets if t.switchable or (not t.problem and t.state is not False)]
            if not shown:
                tree.insert("", "end", text="No emulator here can turn its start-up logo on and off",
                            values=("", ""))
            for t in shown:
                logo = {True: "On", False: "Off", None: "Mixed"}[t.state]
                if t.waits_for:
                    logo += ", file missing"
                iid = tree.insert("", "end", text=t.label, values=(t.setting.consoles, logo))
                # The label is what 'boot-intros on/off' picks this row alone by.
                self._boot_intros_names[iid] = t.label
            again = [iid for iid, label in self._boot_intros_names.items() if label in picked]
            if again:
                tree.selection_set(again)
            waiting = [f"{t.label}: {t.waits_for}." for t in found.targets if t.waits_for]
            if note is not None:
                note.configure(text="Can't turn the logo on yet. " + " ".join(waiting) if waiting else "")

        self._run_background(lambda: survey(cfg), done, done)

    def _boot_intros_set(self, turn_on: bool, *, selected: bool) -> None:
        args = ["boot-intros", "on" if turn_on else "off"]
        tree = getattr(self, "_boot_intros_tree", None)
        rows = (tree.selection() if tree else ()) if selected else list(self._boot_intros_names)
        names = [self._boot_intros_names[i] for i in rows if i in self._boot_intros_names]
        if not names:
            self._flash_validation("Pick one or more emulators in the list first." if selected
                                   else "No emulator here can turn its start-up logo on and off.")
            return
        # "All" means the rows listed, never an emulator still missing its file.
        args += names
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda _rc: self._refresh_boot_intros_list(),
        )

    def _show_introvideo_setup_note(self, cfg, problem: Optional[str] = None) -> None:
        """Name the intro settings still to be filled in on Setup, if any, or
        say that HyperSpin can't play the intro it has now (*problem*)."""
        missing = [label for label, value in (
            ("'Intro video pool directory'", cfg.intro_randomizer_dir),
            ("'Intro video target file'", cfg.intro_video_target),
        ) if not (value or "").strip()]
        note = self._introvideo_setup_note
        if missing:
            note.configure(text=f"Set {' and '.join(missing)} on the Setup tab first.")
        elif problem:
            note.configure(text=f"HyperSpin can't play the intro it has now: {Path(cfg.intro_video_target).name} "
                                f"is {problem}. It may stay on a black screen until a key is pressed. Turn on "
                                "Apply changes and click Swap now to put in one it can play.")
        if missing or problem:
            note.pack(anchor="w", pady=(0, 10), before=self._introvideo_list_frame)
        else:
            note.pack_forget()

    def _refresh_introvideo_list(self) -> None:
        tree = getattr(self, "_introvideo_tree", None)
        if tree is None:
            return
        from .introvideo import list_videos, target_problem
        from .scraper import _fmt_duration

        config = load_config()
        self._introvideo_shown_for = (config.intro_randomizer_dir, config.intro_video_target)
        request = self._introvideo_request = getattr(self, "_introvideo_request", 0) + 1
        if not tree.get_children():
            tree.insert("", "end", text="Reading the videos…", values=("", ""))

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
            old = getattr(self, "_introvideo_videos", {})
            picked = {(old[iid].filename, old[iid].enabled) for iid in tree.selection() if iid in old}
            tree.delete(*tree.get_children())
            self._introvideo_videos = {}
            if isinstance(videos, Exception):
                tree.insert("", "end", text=str(videos), values=("", ""))
                return
            if not videos:
                tree.insert(
                    "", "end", text=f"No videos found in {config.intro_randomizer_dir}",
                    values=("", ""),
                )
                return
            for v in videos:
                status = "enabled" if v.enabled else "disabled"
                length = _fmt_duration(v.seconds) if v.seconds is not None else "-"
                plays = "yes" if v.problem is None else f"no: {v.problem}"
                iid = tree.insert("", "end", text=v.filename, values=(status, length, plays))
                self._introvideo_videos[iid] = v
            again = [iid for iid, v in self._introvideo_videos.items() if (v.filename, v.enabled) in picked]
            if again:
                tree.selection_set(again)
                tree.see(again[0])

        self._run_background(work, done, lambda exc: done((exc, None)))

    def _refresh_introvideo_autorun_status(self, *, op_failed: bool = False) -> None:
        # op_failed=True is passed after a failed Enable auto-run (e.g. access
        # denied without admin). A failed install can't overwrite a leftover
        # task from an earlier attempt, so task_exists() would still report it
        # and the label would misleadingly read "enabled". When the enable
        # failed we never show plain "enabled": a lingering task is reported as
        # "Outdated" (re-run as admin), and no task as "disabled". Mirrors
        # _refresh_autorefresh_status.
        label = getattr(self, "_introvideo_autorun_status_label", None)
        if label is None:
            return
        request_attr = "_introvideo_autorun_status_label_request"
        request = getattr(self, request_attr, 0) + 1
        setattr(self, request_attr, request)

        def work():
            from . import autostart
            from .introvideo import autorun_status
            try:
                status = autorun_status()
            except autostart.NotSupportedError:
                return dict(text="Status: not available (Windows only)", style="TLabel")
            except RuntimeError as exc:
                return dict(text=f"Status: unknown ({exc})", style="Warn.TLabel")
            if not status.registered:
                return dict(text="Status: disabled", style="TLabel")
            elif op_failed:
                return dict(
                    text="Outdated: run Enable auto-run as Administrator",
                    style="Warn.TLabel",
                )
            elif status.stale:
                return dict(
                    text="Outdated: Enable auto-run to fix",
                    style="Warn.TLabel",
                )
            else:
                return dict(text="Status: enabled", style="TLabel")

        def done(options):
            if getattr(self, request_attr, None) == request:
                label.configure(**options)

        self._run_background(work, done, lambda _exc: None)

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

    def _introvideo_remove(self) -> None:
        tree = getattr(self, "_introvideo_tree", None)
        if tree is None:
            return
        videos = getattr(self, "_introvideo_videos", {})
        filenames = [videos[iid].filename for iid in tree.selection()
                     if iid in videos and videos[iid].enabled]
        if not filenames:
            self._flash_validation("Pick one or more enabled videos in the list first.")
            return
        # No confirmation dialog: the global Apply checkbox is the gate —
        # unchecked runs a dry-run preview in the Output panel first, same
        # as every other command this tab shells out to. Removing only
        # moves the file into Disabled\ — it's never deleted, and
        # 'Restore selected' reverses it.
        self._run_cli(
            "spindoctor", self._introvideo_args("remove", filenames),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_restore(self) -> None:
        tree = getattr(self, "_introvideo_tree", None)
        if tree is None:
            return
        videos = getattr(self, "_introvideo_videos", {})
        filenames = [videos[iid].filename for iid in tree.selection()
                     if iid in videos and not videos[iid].enabled]
        if not filenames:
            self._flash_validation("Pick one or more disabled videos in the list first.")
            return
        self._run_cli(
            "spindoctor", self._introvideo_args("restore", filenames),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_use_selected(self) -> None:
        """Copy the one selected video over the target file, instead of
        the random pick "Swap now" makes."""
        tree = getattr(self, "_introvideo_tree", None)
        if tree is None:
            return
        videos = getattr(self, "_introvideo_videos", {})
        picked = [videos[iid] for iid in tree.selection() if iid in videos]
        if len(picked) != 1:
            self._flash_validation("Pick one video in the list first.")
            return
        if not picked[0].enabled:
            self._flash_validation("That video is disabled. Click Restore selected first.")
            return
        self._run_cli(
            "spindoctor", self._introvideo_args("swap", [picked[0].filename]),
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_swap(self) -> None:
        """Manually trigger one swap right now — pick a random enabled
        video and copy it over the target file. The quickest way to verify
        the pool/target config actually works without waiting for a
        reboot or the scheduled logon task to fire.
        """
        args = ["introvideo", "swap"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _introvideo_convert(self) -> None:
        """Convert the enabled videos HyperSpin can't play (the list's
        "Plays in HyperSpin" column) into MP4s it plays; with Apply off,
        only print what would be done."""
        args = ["introvideo", "convert"]
        if self._global_apply_var.get():
            args.append("--apply")
        self._run_cli(
            "spindoctor", args,
            on_complete=lambda _rc: self._refresh_introvideo_list(),
        )

    def _parse_introvideo_delay_minutes(self) -> "Optional[float]":
        return self._parse_autorun_delay(self._introvideo_autorun_delay_var)

    def _introvideo_install_autorun(self) -> None:
        delay = self._parse_introvideo_delay_minutes()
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
                "\n[Save Log] output_dir is not set — configure a "
                "Default output directory on the Setup tab to enable "
                "automatic log saving.\n"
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
