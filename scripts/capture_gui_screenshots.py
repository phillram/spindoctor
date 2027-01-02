"""Capture the real GUI with synthetic data, never the user's cabinet.

Authoring tool only: Windows 10+, Python 3.10+, Pillow 11.2.1+ and an installed
source checkout are required. Run from a fresh Python process. No scraper,
hardware, scheduled-task modification or Apply command is invoked.
"""
from __future__ import annotations

import argparse
import inspect
import os
from pathlib import Path
import re
import string
import struct
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from xml.sax.saxutils import escape


def _prepare_emulators(emulators: Path) -> None:
    """Fill the "Console start-up logos" list: file names only, no real program or BIOS."""
    placeholder = "Sample file for documentation screenshots.\n"
    for name, text in (
        ("RetroArch/retroarch.exe", placeholder),
        ("RetroArch/cores/gambatte_libretro.dll", placeholder),
        ("RetroArch/cores/genesis_plus_gx_libretro.dll", placeholder),
        ("RetroArch/system/gb_bios.bin", placeholder),
        ("RetroArch/system/bios_MD.bin", placeholder),
        ("RetroArch/config/Gambatte/Gambatte.opt", 'gambatte_gb_bootloader = "enabled"\n'),
        ("RetroArch/config/Genesis Plus GX/Genesis Plus GX.opt",
         'genesis_plus_gx_bios = "disabled"\n'),
        ("Flycast/flycast.exe", placeholder),
        ("Flycast/emu.cfg", "[config]\n"),
        ("Flycast/data/dc_boot.bin", placeholder),
    ):
        path = emulators / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _spare_drive() -> str:
    """A drive letter this PC doesn't use. The sample gets one of its own for as
    long as the pages are captured: they show full paths, and the real one names
    the person who runs this."""
    for letter in reversed(string.ascii_uppercase):
        if not os.path.exists(letter + ":\\"):
            return letter + ":"
    raise RuntimeError("No drive letter is free")


def _program_header() -> bytes:
    """The start of a 32-bit Windows program, and nothing that could run."""
    data = bytearray(512)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HH", data, 0x84, 0x014C, 0)       # Intel 386, no sections
    struct.pack_into("<H", data, 0x96, 0x010F)           # an executable, for 2 GB
    return bytes(data)


def _prepare_sample(root: Path, cabinet: Path) -> None:
    """Create original sample titles and empty folders, not real ROMs."""
    from spindoctor.config import Config, save_config

    systems = ("MAME", "Nintendo Entertainment System", "PC Games")
    titles = ("Orbit Runner", "Pixel Rally", "Sample Quest")
    for folder in ("HyperSpin", "ROMs", "Emulators", "RocketLauncher",
                   "LEDBlinky", "Output", "Backups", "Intros", "AuditExports", "Temp"):
        (cabinet / folder).mkdir(parents=True, exist_ok=True)
    for program in ("HyperSpin/HyperSpin.exe", "RocketLauncher/RocketLauncher.exe",
                    "LEDBlinky/LEDBlinky.exe", "Emulators/MAME/mame.exe"):
        path = cabinet / program
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_program_header())
    (cabinet / "HyperSpin" / "Media" / "Frontend").mkdir(parents=True)
    database = cabinet / "HyperSpin" / "Databases"
    (database / "Main Menu").mkdir(parents=True)
    menu = "".join(
        '<game name="{}"><description>{}</description></game>'.format(
            escape(system), escape(system),
        ) for system in systems
    )
    (database / "Main Menu" / "Main Menu.xml").write_text(
        "<menu>{}</menu>".format(menu), encoding="utf-8",
    )
    for system in systems:
        settings = cabinet / "HyperSpin" / "Settings"
        settings.mkdir(exist_ok=True)
        (settings / (system + ".ini")).write_text(
            "[navigation]\nrandom_game=false\nuse_last_game=false\n",
            encoding="utf-8",
        )
        (database / system).mkdir()
        (cabinet / "ROMs" / system).mkdir()
        games = "".join(
            '<game name="{0}"><description>{0}</description><year>2026</year>'
            "<manufacturer>Example Studio</manufacturer><genre>Sample</genre>"
            "</game>".format(escape(title)) for title in titles
        )
        (database / system / (system + ".xml")).write_text(
            "<menu>{}</menu>".format(games), encoding="utf-8",
        )
        (cabinet / "HyperSpin" / "Media" / system).mkdir(parents=True)
    for title in titles:
        (cabinet / "ROMs" / "PC Games" / title).mkdir()
    _prepare_emulators(cabinet / "Emulators")
    cfg = Config(
        roms_dir=str(cabinet / "ROMs"),
        hyperspin_dir=str(cabinet / "HyperSpin"),
        emulators_dir=str(cabinet / "Emulators"),
        rocketlauncher_dir=str(cabinet / "RocketLauncher"),
        ledblinky_dir=str(cabinet / "LEDBlinky"),
        mame_executable=str(cabinet / "Emulators" / "MAME" / "mame.exe"),
        output_dir=str(cabinet / "Output"),
        backup_dir=str(cabinet / "Backups"),
        auto_audit_export_dir=str(cabinet / "AuditExports"),
        atomic_tmp_dir=str(cabinet / "Temp"),
        intro_randomizer_dir=str(cabinet / "Intros"),
        intro_video_target=str(cabinet / "HyperSpin" / "Media" / "Frontend" / "Intro.mp4"),
        screenscraper_devid="",
        screenscraper_devpassword="",
        ui_scale=1.25,
        output_visible=False,
    )
    save_config(cfg)
    assert Path.home() == root


# Every display gives the same images: 150 % display scaling, whatever this PC
# uses, and a window that may be larger than the screen (see _grab_window).
DISPLAY_SCALE = 1.5
WINDOW = (2520, 1590)

# Boxes below the fold that a guide shows on their own: file name suffix, page,
# first box and last box (cropped from the top of one to the bottom of the other).
SECTIONS = (
    ("start-up-logos", "Systems", "Console start-up logos", "Console start-up logos"),
    ("reset", "Custom Wheels", "Reset favorites or play statistics", "Reset favorites or play statistics"),
    ("idle-tour", "Cabinet Tools", "Idle Tour settings", "Idle Tour settings"),
    ("wheel-pictures", "Generate Media", "2. What to make", "2. What to make"),
    ("put-in", "Generate Media", "3. Check and put in", "3. Check and put in"),
)


def _pump(root, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)


def _resize(root, width: int, height: int) -> None:
    for _ in range(3):  # the first try can miss the height of the menu bar
        root.geometry("{}x{}+0+0".format(width, height))
        _pump(root, 0.3)
        if (root.winfo_width(), root.winfo_height()) == (width, height):
            return
    raise RuntimeError("Windows did not give the window {}x{}, but {}x{}".format(
        width, height, root.winfo_width(), root.winfo_height()))


def _grab_window(root):
    """The window's content as an image, also where it's larger than the screen.

    Windows paints only what is on the screen, so the window is moved around
    and the parts that are visible each time are put together.
    """
    from PIL import Image, ImageGrab

    # Pillow's HWND capture targets this window, not the desktop.
    hwnd = int(root.wm_frame(), 0)
    if not hwnd:
        raise RuntimeError("Tk returned no application window handle")
    width, height = root.winfo_width(), root.winfo_height()
    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    image = Image.new("RGB", (width, height))
    top = 0
    while top < height:
        left = 0
        while left < width:
            # Offset from the frame's position to the content's, then put the
            # content's (left, top) in the screen's top left corner.
            frame_x = root.winfo_rootx() - root.winfo_x()
            frame_y = root.winfo_rooty() - root.winfo_y()
            root.geometry("+{}+{}".format(-left - frame_x, -top - frame_y))
            _pump(root, 0.25)
            x, y = root.winfo_rootx(), root.winfo_rooty()
            right, bottom = min(width, screen_w - x), min(height, screen_h - y)
            if -x > left or -y > top or right <= left or bottom <= top:
                raise RuntimeError("The window did not move to where it was sent")
            part = ImageGrab.grab(window=hwnd)
            if part.size != (width, height):
                raise RuntimeError("Capture is {}x{}, but the window is {}x{}".format(
                    *part.size, width, height))
            box = (left, top, right, bottom)
            image.paste(part.crop(box), box)
            left = right
        top = bottom
    return image


def _find_box(parent, title: str):
    """The LabelFrame or fold called *title* under *parent*; a fold is opened."""
    for child in parent.winfo_children():
        fold = getattr(child, "_spindoctor_fold", None)
        if fold is not None and fold.title == title:
            fold.open()
            child.update_idletasks()
            return child
        if child.winfo_class() == "TLabelframe" and str(child.cget("text")) == title:
            return child
        found = _find_box(child, title)
        if found is not None:
            return found
    return None


def _grab_section(app, first: str, last: str):
    """The current page from the top of box *first* to the bottom of box *last*."""
    page = app.root.nametowidget(app._nb.select())
    canvas = next(c for c in page.winfo_children()
                  if getattr(c, "_spindoctor_scroll_canvas", False))
    boxes = [_find_box(page, title) for title in (first, last)]
    if None in boxes:
        raise RuntimeError("No such box on the page: {} / {}".format(first, last))
    _pump(app.root, 1)   # a fold that was just opened reads its list in the background

    def span():
        return boxes[0].winfo_rooty(), boxes[1].winfo_rooty() + boxes[1].winfo_height()

    # Make the window tall enough to show the whole section at once.
    top, bottom = span()
    missing = bottom - top + 20 - canvas.winfo_height()
    if missing > 0:
        _resize(app.root, app.root.winfo_width(), app.root.winfo_height() + missing)
    region = float(canvas.cget("scrollregion").split()[3])
    offset = span()[0] - canvas.winfo_rooty() + canvas.canvasy(0)
    canvas.yview_moveto(max(0.0, offset - 10) / region)
    _pump(app.root, 0.2)
    image = _grab_window(app.root)
    top, bottom = span()
    x, y = app.root.winfo_rootx(), app.root.winfo_rooty()
    left = boxes[0].winfo_rootx()
    crop = (left - x - 8, top - y - 8,
            left + boxes[0].winfo_width() - x + 8, bottom - y + 8)
    if top < canvas.winfo_rooty() or bottom > canvas.winfo_rooty() + canvas.winfo_height():
        raise RuntimeError("{} is not fully in view".format(first))
    return image.crop(crop)


def _save(image, path: Path) -> None:
    """Save *image*, refusing one with an unpainted (white) row or column."""
    white = (255, 255, 255)
    pixels = image.load()
    width, height = image.size
    if any(all(pixels[x, y] == white for x in range(0, width, 7)) for y in range(height)) \
            or any(all(pixels[x, y] == white for y in range(0, height, 7)) for x in range(width)):
        raise RuntimeError("{} has a blank strip".format(path.name))
    image.save(path, optimize=True)
    print("{}: {}x{}".format(path.name, width, height))


def _capture(output: Path, pages: list[str]) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    from spindoctor import gui

    # Without this, a display scaled in Windows gives stretched, blurry text.
    gui._enable_windows_dpi_awareness()
    # The app reads the display's scaling here instead of from Tk.
    probe = tk.Tk()
    gui._DISPLAY_TK_SCALING[str(probe.winfo_screen())] = DISPLAY_SCALE * 96 / 72
    probe.destroy()

    def unexpected_dialog(title, message, **kwargs):
        raise RuntimeError("Unexpected GUI dialog: {}: {}".format(title, message))

    def sample_cli(name):
        return [sys.executable, "-m", gui._DEV_MODULE_MAP[name]]

    real_format_argv = gui._format_argv

    def display_argv(argv):
        # Execute the real interpreter, but keep the developer's absolute
        # interpreter path out of the displayed command.
        argv = list(argv)
        if argv and argv[0] == sys.executable:
            argv[0] = "python"
        return real_format_argv(argv)

    # Avoid network checks and querying the real cabinet's scheduled tasks.
    # The task fixture represents a sample cabinet with no auto-run installed.
    with patch.object(gui._SpinDoctorGUI, "_start_update_check"), \
            patch.object(gui, "resolve_cli_command", sample_cli), \
            patch.object(gui, "_format_argv", display_argv), \
            patch("spindoctor.autostart.task_exists", return_value=False), \
            patch.object(messagebox, "showerror", unexpected_dialog), \
            patch.object(messagebox, "showwarning", unexpected_dialog), \
            patch.object(messagebox, "showinfo", unexpected_dialog):
        app = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
        try:
            # No clicks or tooltips from the real mouse pointer while it's open.
            app.root.attributes("-disabled", True)
            app.root.maxsize(WINDOW[0], 10000)
            _resize(app.root, *WINDOW)
            app._build_all_pages()  # pages build on first visit; the calls below need theirs now
            app._refresh_systems()  # as the sidebar's refresh button; fills Migration's list
            app._mm_refresh()
            app._on_games_system_change()
            app._gwm_load()
            _pump(app.root, 1)   # both lists are read in the background
            app._run_cli("spindoctor", ["systems"])
            deadline = time.monotonic() + 30
            while app._current_run is not None and app._current_run.exit_code is None:
                if time.monotonic() > deadline:
                    raise RuntimeError("Sample systems command did not finish")
                _pump(app.root, 0.05)
            if not app._run_history or app._run_history[-1].exit_code != 0:
                detail = app._run_history[-1].joined_output() if app._run_history else "No run record"
                raise RuntimeError("Sample systems command failed:\n" + detail)
            rows = app._logs_tree.get_children()
            app._logs_tree.selection_set(rows[0])
            app._logs_tree.event_generate("<<TreeviewSelect>>")
            app.root.lift()
            unknown = set(pages) - set(app._tab_base_names)
            if unknown:
                raise RuntimeError("No such page: " + ", ".join(sorted(unknown)))
            for index, label in enumerate(app._tab_base_names):
                if pages and label not in pages:
                    continue
                app._nb.select(index)
                show_output = label in ("Diagnostics", "Console")
                if app._output_visible != show_output:
                    app._toggle_output(show_output)
                _pump(app.root, 1)   # a page reads its lists in the background
                if show_output:
                    app._main_paned.sashpos(0, app._main_paned.winfo_height() - 230)
                    _pump(app.root, 0.1)
                slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
                filename = "{:02d}-{}.png".format(index + 1, slug)
                _save(_grab_window(app.root), output / filename)
                for suffix, page, first, last in SECTIONS:
                    if page == label:
                        image = _grab_section(app, first, last)
                        _save(image, output / "{}-{}.png".format(filename[:-4], suffix))
                        _resize(app.root, *WINDOW)
        finally:
            if app._proc is not None and app._proc.poll() is None:
                app._proc.terminate()
                app._proc.wait(timeout=10)
            app.root.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("docs/screenshots"))
    parser.add_argument("--page", action="append", default=[], metavar="NAME",
                        help="Capture only this page (repeatable), to try a change out")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Window-only capture currently requires Windows")
    from PIL import ImageGrab
    if "window" not in inspect.signature(ImageGrab.grab).parameters:
        parser.error("Window-only capture requires Pillow 11.2.1 or newer")
    if "spindoctor.config" in sys.modules:
        parser.error("Run in a fresh process so config isolation happens before import")
    repo = Path(__file__).resolve().parent.parent
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(repo))
    old_cwd = Path.cwd()
    keys = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PYTHONPATH")
    previous = {key: os.environ.get(key) for key in keys}
    with tempfile.TemporaryDirectory(prefix="gui-docs-", dir=str(repo / "build")) as folder:
        root = Path(folder)
        try:
            os.environ["HOME"] = os.environ["USERPROFILE"] = str(root)
            os.environ["HOMEDRIVE"] = root.drive
            os.environ["HOMEPATH"] = str(root)[len(root.drive):]
            os.environ["PYTHONPATH"] = str(repo) + os.pathsep + os.environ.get("PYTHONPATH", "")
            os.chdir(root)
            drive = _spare_drive()
            subprocess.run(["subst", drive, str(root)], check=True)
            try:
                _prepare_sample(root, Path(drive + "\\Arcade"))
                _capture(output, args.page)
            finally:
                subprocess.run(["subst", drive, "/D"], check=False)
        finally:
            os.chdir(old_cwd)
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


if __name__ == "__main__":
    main()
