"""Press every button in the real GUI and record what each one does.

The GUI does its work by running CLI commands through ``_run_cli``. This
driver builds the real window (every page, real Tk), presses each button
with a cabinet system selected and the first row of every list picked, and
records per button: the CLI commands it asked for, validation prompts,
error reports, message boxes, windows it opened (with their layout) and any
exception. Nothing is executed: commands are only recorded, so tests decide
how to run them.
"""
from __future__ import annotations

import os
import re
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from unittest import mock

from . import openers
from .cabinet import Cabinet

BUTTON_CLASSES = ("TButton", "Button")
# Buttons that end the app or the run rather than doing work.
_SKIP_LABELS = {"Quit", "Exit"}
# Windows whose button runs a command: a pattern for the title, and the button's labels.
_WINDOW_ACTIONS = (
    (r"^New system$", ("Add system",)),
    (r"^How .+ starts$", ("Save",)),
    (r"^Remove from the wheel\?$", ("Remove", "Show what would happen")),
)


@dataclass
class Window:
    title: str
    width: int
    height: int
    buttons: List[str]
    clipped: List[str]  # buttons not fully inside the window


@dataclass
class Press:
    page: str
    label: str
    widget: str
    section: str = ""
    commands: List[Tuple[str, List[str]]] = field(default_factory=list)
    validations: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    dialogs: List[Tuple[str, str, str]] = field(default_factory=list)
    windows: List[Window] = field(default_factory=list)
    opened: List[str] = field(default_factory=list)  # URLs / files handed to the OS
    exception: Optional[str] = None
    filled: List[str] = field(default_factory=list)  # "field=value" the driver typed before pressing

    @property
    def key(self) -> str:
        parts = [self.page, self.section, self.label]
        key = " / ".join(p for p in parts if p)
        return key + " [filled]" if self.filled else key

    def outcome(self) -> str:
        if self.exception:
            return "exception"
        if self.commands:
            return "command"
        if self.errors:
            return "error"
        if self.windows:
            return "window"
        if self.validations:
            return "validation"
        if self.dialogs:
            return "dialog"
        if self.opened:
            return "opened"
        return "ui"


class _Messagebox:
    """Stands in for tkinter.messagebox: answers yes, records everything."""

    def __init__(self, sink: Callable[[str, str, str], None]):
        self._sink = sink

    def _record(self, kind, answer):
        def call(title="", message="", **_kw):
            self._sink(kind, str(title), str(message))
            return answer
        return call

    def __getattr__(self, name):
        if name.startswith("ask"):
            return self._record(name, "yes" if name == "askquestion" else True)
        return self._record(name, "ok")


class _Filedialog:
    """Stands in for tkinter.filedialog, returning real cabinet paths."""

    def __init__(self, cab: Cabinet, sink: Callable[[str, str, str], None]):
        self._cab = cab
        self._sink = sink

    def _pick(self, kw) -> Path:
        types = " ".join(str(t) for t in kw.get("filetypes", ())).lower()
        title = str(kw.get("title", "")).lower()
        for key, words in (("keys", ("keys", ".txt")), ("video", ("mp4", "video")), ("dat", (".dat", " dat")),
                           ("csv", ("csv",)),
                           ("exe", (".exe", "program")), ("xml", ("xml",)), ("zip", ("zip",)),
                           ("png", ("png", "image", "picture"))):
            if any(w in types or w in title for w in words):
                return self._cab.sample_file(key)
        return self._cab.sample_file("png")

    def askopenfilename(self, **kw):
        self._sink("askopenfilename", str(kw.get("title", "")), "")
        return str(self._pick(kw))

    def askopenfilenames(self, **kw):
        self._sink("askopenfilenames", str(kw.get("title", "")), "")
        return (str(self._pick(kw)),)

    def asksaveasfilename(self, **kw):
        self._sink("asksaveasfilename", str(kw.get("title", "")), "")
        ext = kw.get("defaultextension") or ".txt"
        return str(self._cab.root / "Output" / ("saved" + ext))

    def askdirectory(self, **kw):
        self._sink("askdirectory", str(kw.get("title", "")), "")
        if "old folder" in str(kw.get("title", "")).lower():
            return str(self._cab.root)
        # Browsing to the folder a field already holds, as a person checking
        # a path does; a fresh pick lands in a scratch folder.
        initial = str(kw.get("initialdir") or "")
        # The cabinet copy, and its E: when that sits on another drive.
        roots = [self._cab.root] + [r for r in (getattr(self._cab, "e_dir", None),) if r]
        if initial and Path(initial).is_dir() and any(r in Path(initial).parents for r in roots):
            return initial
        return str(self._cab.root / "Staging")


class MenuEntry:
    """One action of a menu button, pressed like a button of its own."""

    def __init__(self, button, index: int):
        self.master, self._button, self._index = button.master, button, index
        menu = button._spindoctor_menu
        self._text = "{} > {}".format(button.cget("text"), menu.entrycget(index, "label"))

    def cget(self, option: str) -> str:
        return self._text if option == "text" else self._button.cget(option)

    def winfo_exists(self):
        return self._button.winfo_exists()

    def invoke(self):
        self._button._spindoctor_menu.invoke(self._index)

    def __str__(self):
        return "{}#{}".format(self._button, self._index)


class IntroButton:
    """A button of Intro Video with the rows it is pressed with: what it says and
    does follows them. *enabled* is None for no rows."""

    def __init__(self, app, button, enabled: Optional[bool]):
        self.master, self._app, self._button, self._enabled = button.master, app, button, enabled

    def pick(self):
        self._app._introvideo_tree.selection_set([
            iid for iid, video in self._app._introvideo_videos.items() if video.enabled == self._enabled])

    def __getattr__(self, name):
        return getattr(self._button, name)

    def __str__(self):
        return "{}#{}".format(self._button, self._enabled)


def _intro_buttons(app, widget) -> List[object]:
    """*widget*, or one entry for each thing it can do."""
    if widget is app._introvideo_play_btn:
        return [IntroButton(app, widget, None), IntroButton(app, widget, True)]
    if widget is app._introvideo_toggle_btn:
        return [IntroButton(app, widget, True), IntroButton(app, widget, False)]
    return [IntroButton(app, widget, None)] if widget is app._introvideo_convert_btn else [widget]


def _menu_entries(widget) -> List[MenuEntry]:
    menu = getattr(widget, "_spindoctor_menu", None)
    if menu is None:
        return []
    if str(menu.cget("postcommand")):
        menu.tk.call(menu.cget("postcommand"))
    last = menu.index("end")
    return [MenuEntry(widget, i) for i in range(0 if last is None else last + 1) if menu.type(i) == "command"]


class KindButton:
    """Generate Media's main button with another kind picked than the page opens with."""

    def __init__(self, app, button, kind: str, what: str):
        self.master, self._app, self._button, self._kind, self._what = button.master, app, button, kind, what

    def _pick(self, kind: str, what: str) -> None:
        self._app._gm_make_var.set(kind)
        self._app._gm_menu_what_var.set(what)
        self._app._gm_kind_picked()

    def cget(self, option: str) -> str:
        self._pick(self._kind, self._what)
        try:
            return self._button.cget(option)
        finally:
            self._pick("wheels", "logo")

    def winfo_exists(self):
        return self._button.winfo_exists()

    def invoke(self):
        self._pick(self._kind, self._what)
        try:
            self._button.invoke()
        finally:
            self._pick("wheels", "logo")

    def __str__(self):
        return "{}#{} {}".format(self._button, self._kind, self._what)


def _kind_buttons(app, widget) -> List[KindButton]:
    if widget is not getattr(app, "_gm_make_btn", None):
        return []
    return [KindButton(app, widget, kind, what) for kind, what in (
        ("videos", "logo"), ("screenshots", "logo"), ("menu", "logo"), ("menu", "video"), ("launch", "logo"),
        ("placeholders", "logo"))]


def _open_folds(container) -> None:
    """Open every fold, so that its buttons are pressed as a person would see them."""
    for w in list(_walk(container)):
        fold = getattr(w, "_spindoctor_fold", None)
        if fold is not None:
            fold.open()


def _is_fold_header(widget) -> bool:
    return str(widget.cget("style")) == "Fold.TButton" if widget.winfo_class() == "TButton" else False


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _label(widget) -> str:
    try:
        text = str(widget.cget("text")).strip()
    except Exception:
        text = ""
    return " ".join(text.split()) or "<{}>".format(str(widget).rsplit(".", 1)[-1])


def _section_frame(widget):
    w = widget.master
    while w is not None:
        try:
            if w.winfo_class() in ("TLabelframe", "Labelframe") or getattr(w, "_spindoctor_section", ""):
                return w
        except Exception:
            pass
        w = w.master
    return None


def _field_hint(entry) -> str:
    """The text of the label beside an entry (same grid row, column to the left),
    else the closest label before it among its siblings."""
    parent = entry.master
    try:
        info = entry.grid_info()
    except Exception:
        info = {}
    siblings = parent.winfo_children()
    if info:
        row, col = int(info.get("row", -1)), int(info.get("column", -1))
        for w in siblings:
            try:
                gi = w.grid_info()
                if gi and int(gi.get("row", -2)) == row and int(gi.get("column", -2)) < col \
                        and w.winfo_class() in ("TLabel", "Label"):
                    return str(w.cget("text"))
            except Exception:
                continue
    before = siblings[:siblings.index(entry)] if entry in siblings else []
    for w in reversed(before):
        if w.winfo_class() in ("TLabel", "Label"):
            return str(w.cget("text"))
    return ""


def _safe(call):
    try:
        return call()
    except Exception:  # noqa: BLE001 - a widget gone or disabled
        return None


def _unset(value) -> bool:
    """Blank, or a "No change" or "(leave unchanged)"-style placeholder choice."""
    text = str(value).strip()
    return not text or text == "No change" or (text.startswith("(") and text.endswith(")"))


def filled_tick(filled) -> bool:
    return any(f.startswith("checked ") for f in filled)


def _section(widget) -> str:
    """Text of the nearest labelled frame around *widget*, to tell apart
    buttons that share a label on one page (several Browse / Refresh)."""
    w = widget.master
    while w is not None:
        try:
            if w.winfo_class() in ("TLabelframe", "Labelframe"):
                text = " ".join(str(w.cget("text")).split())
                if text:
                    return text
            if getattr(w, "_spindoctor_section", ""):
                return w._spindoctor_section
        except Exception:
            pass
        w = w.master
    return ""


def window_layout(win) -> Window:
    """Which of a window's buttons are not fully visible inside it."""
    win.update_idletasks()
    win.update()
    wx, wy = win.winfo_rootx(), win.winfo_rooty()
    ww, wh = win.winfo_width(), win.winfo_height()
    buttons, clipped = [], []
    for w in _walk(win):
        if w.winfo_class() not in BUTTON_CLASSES or not w.winfo_ismapped():
            continue
        label = _label(w)
        buttons.append(label)
        x, y = w.winfo_rootx() - wx, w.winfo_rooty() - wy
        if x < 0 or y < 0 or x + w.winfo_width() > ww or y + w.winfo_height() > wh:
            clipped.append(label)
    try:
        title = win.title()
    except Exception:
        title = ""
    return Window(title=title, width=ww, height=wh, buttons=buttons, clipped=clipped)


class GuiDriver:
    def __init__(self, cab: Cabinet, size: str = "1600x1000", scale: Optional[float] = None):
        import tkinter as tk
        from tkinter import scrolledtext, ttk

        from spindoctor import gui

        self.cab = cab
        self.captured = cab.root.parent / "captured"
        self.tk = tk
        self.current: Optional[Press] = None
        self._depth = 0
        driver = self

        class RecordingGUI(gui._SpinDoctorGUI):
            def _run_cli(self, binary, args, on_complete=None, **_options):
                press = driver.current
                if press is not None:
                    press.commands.append((binary, [driver._capture(str(a)) for a in args]))
                if on_complete is not None and driver._depth < 8:     # Check games has seven steps
                    driver._depth += 1
                    try:
                        on_complete(0)
                    finally:
                        driver._depth -= 1
                return True

            def _flash_validation(self, text):
                if driver.current is not None:
                    driver.current.validations.append(str(text))

            def _report_action_error(self, argv_str, summary, detail=""):
                if driver.current is not None:
                    driver.current.errors.append("{}: {}".format(summary, detail).strip())

            def _run_background(self, work, on_done, on_error):
                try:
                    result = work()
                except Exception as exc:  # noqa: BLE001
                    on_error(exc)
                else:
                    on_done(result)

            def _new_test_seed(self):
                return "1"      # a random one would change the recorded command

            def _start_update_check(self):
                return None

            def _on_close(self, *a, **k):
                if driver.current is not None:
                    driver.current.dialogs.append(("close", "", ""))

        self._patches = [
            # CLI reads launched by the GUI must see the synthetic config too.
            mock.patch.dict(os.environ, {
                "HOME": str(gui.CONFIG_DIR.parent),
                "USERPROFILE": str(gui.CONFIG_DIR.parent),
            }),
            mock.patch("spindoctor.autostart.task_exists", return_value=False),
            mock.patch.object(tk.Misc, "wait_window", self._wait_window),
            mock.patch.object(tk.Misc, "grab_set", lambda *a, **k: None),
        ]
        for p in self._patches:
            p.start()
        self._openers = openers.redirect(self._opened)
        self._openers.__enter__()
        self.app = RecordingGUI(tk, ttk, _Filedialog(cab, self._dialog), _Messagebox(self._dialog), scrolledtext)
        self.root = self.app.root
        self._stub_native_dialogs()
        self.root.geometry(size)
        if scale is not None and hasattr(self.app, "_apply_ui_scale"):
            self.app._apply_ui_scale(scale)
        self.app._build_all_pages()
        self.root.update()

    def close(self):
        try:
            self.root.destroy()
        finally:
            self._openers.__exit__(None, None, None)
            for p in reversed(self._patches):
                p.stop()

    def _stub_native_dialogs(self):
        """Replace Tk's native dialogs, which block until a person answers.

        Code that bypasses the injected messagebox / filedialog (a module-level
        ``filedialog`` import, ``tk_chooseColor`` through ``tk.call``) still lands
        here, so no press can hang the run.
        """
        answers = {
            "tk_chooseColor": lambda: "#ff8800",
            "tk_getOpenFile": lambda: str(self.cab.sample_file("png")),
            "tk_getSaveFile": lambda: str(self.cab.root / "Output" / "saved.txt"),
            "tk_chooseDirectory": lambda: str(self.cab.root / "Staging"),
            "tk_messageBox": lambda: "yes",
        }

        def make(name):
            def native(*args):
                self._dialog(name, " ".join(map(str, args)), "")
                return answers[name]()
            return native

        tcl = self.root.tk
        for name in answers:
            tcl.createcommand("sd_" + name, make(name))
            tcl.eval("rename ::{0} ::sd_orig_{0}".format(name) if tcl.eval("info commands ::{}".format(name)) else "")
            tcl.eval("proc ::{0} args {{ return [sd_{0} {{*}}$args] }}".format(name))

    # -- recorders ---------------------------------------------------------
    def _capture(self, arg: str) -> str:
        """Keep a temporary file the GUI hands a command (an order file),
        which the GUI deletes once the run ends: the recorder ends runs at
        once, so the file must outlive the press for the command to run."""
        try:
            path = Path(arg)
            if (len(arg) < 260 and path.is_absolute() and path.is_file()
                    and self.cab.root not in path.parents):
                import shutil
                self.captured.mkdir(parents=True, exist_ok=True)
                dest = self.captured / path.name
                shutil.copyfile(str(path), str(dest))
                return str(dest)
        except (OSError, ValueError):
            pass
        return arg

    def _dialog(self, kind, title, message):
        if self.current is not None:
            self.current.dialogs.append((kind, title, message))

    def _opened(self, target):
        if self.current is not None:
            self.current.opened.append(target)

    def _wait_window(self, widget=None, *a, **k):
        win = widget if widget is not None else None
        if win is None:
            return
        try:
            win = win.winfo_toplevel()
            if self.current is not None:
                self.current.windows.append(window_layout(win))
            self._press_in_window(win)
            win.destroy()
        except self.tk.TclError:
            pass

    # -- state -------------------------------------------------------------
    def _press_in_window(self, win):
        """Press the button that runs the command of a window in :data:`_WINDOW_ACTIONS`."""
        action = next((a for title, a in _WINDOW_ACTIONS if re.search(title, str(win.title()))), None)
        if action is None or self.current is None:
            return
        for w in _walk(win):
            if w.winfo_class() == "TEntry" and "disabled" not in str(w.cget("state")) and not w.get():
                w.insert(0, self._value_for(" ".join(_field_hint(w).split())))
        if str(win.title()).startswith("How "):
            # Another program than it has, which pc-fix-exe sets.
            self.app._pc_window.program.set(str(self.cab.root / "PC" / "Tiny Racer" / "TinyRacer.exe"))
        self.root.update()
        next(w for w in _walk(win) if w.winfo_class() in BUTTON_CLASSES and _label(w) in action).invoke()
        self.root.update()

    def select_system(self, system: str):
        self.app._current_system_var.set(system)
        self.app._push_current_system()
        self.root.update()

    def _pc_system(self) -> str:
        """A system RocketLauncher runs through PCLauncher (the PC-only tools need one)."""
        if not hasattr(self, "_pc_system_name"):
            from .baseline import _cabinet_names

            self._pc_system_name = _cabinet_names(self.cab)["pc_system"]
        return self._pc_system_name

    def _pick_rows(self, container):
        """Select the first row of every table that has rows and no selection,
        and let the selection handlers run (they fill the fields a button reads).
        Listboxes are left alone: there an empty selection often means "all",
        so ``fill_section`` picks them only when asked."""
        for w in _walk(container):
            if w.winfo_class() == "Treeview":
                rows = w.get_children()
                if rows and not w.selection():
                    w.selection_set(rows[0])
                    w.focus(rows[0])
        self.root.update()

    def _toplevels(self):
        return [w for w in self.root.winfo_children() if isinstance(w, self.tk.Toplevel)]

    def buttons(self) -> List[Tuple[str, object]]:
        """(page, widget) for every button; pages first, then the window chrome."""
        found, seen = [], set()
        for name in self.app._tab_base_names:
            self.app._select_page(name)
            self.root.update()
            page = self.root.nametowidget(self.app._nb.select())
            _open_folds(page)
            self.root.update()
            for w in _walk(page):
                if w.winfo_class() in BUTTON_CLASSES:
                    seen.add(str(w))
                    # One that only fills in a box would change what later presses do.
                    if not _is_fold_header(w) and not getattr(w, "_spindoctor_fills_a_box", False):
                        found.extend((name, b) for b in (_intro_buttons(self.app, w) if name == "Intro Video" else [w]))
                found.extend((name, entry) for entry in _menu_entries(w))
                found.extend((name, entry) for entry in _kind_buttons(self.app, w))
        for w in _walk(self.root):
            if w.winfo_class() in BUTTON_CLASSES and str(w) not in seen and not isinstance(
                    w.winfo_toplevel(), self.tk.Toplevel):
                found.append(("Window", w))
        return found

    def press(self, page: str, widget, system: Optional[str] = None) -> Press:
        press = Press(page=page, label=_label(widget), widget=str(widget), section=_section(widget))
        if press.label in _SKIP_LABELS:
            press.dialogs.append(("skipped", "", "ends the app"))
            return press
        if page != "Window":
            self.app._select_page(page)
        if system:
            self.select_system(system)
        if page == "Games" and press.label in ("Scan for new and missing games", "Change how it starts…"):
            self.select_system(self._pc_system())
        if page == "Games" and press.label in ("Rename", "Clone", "Remove from wheel…"):
            # A press only records its command, so the list can hold names that an
            # earlier Rename or Clone gave and the database doesn't have.
            self.app._gwm_dirty = False
            self.app._gwm_drafts.clear()
            self.app._gwm_load()
        self._pick_rows(self.root)
        if isinstance(widget, IntroButton):
            widget.pick()
            self.root.update()
            press.label = _label(widget)
        if page == "Games" and press.label in ("Rename", "Clone"):
            # The boxes hold the picked game's own names, which leaves nothing to do.
            self.app._rename_to_var.set(self.app._rename_game_var.get() + " II")
        checks = getattr(self.app, "_game_check_vars", {}) if press.label == "Check games" else {}
        ticked = [(var, var.get()) for var in checks.values()]
        for var, _on in ticked:     # each check runs a command of its own
            var.set(True)
        # History undoes what left a record, and the recorder runs nothing that leaves one.
        record = self._pick_a_change() if page == "History" and press.label == "Undo…" else None
        before = set(map(str, self._toplevels()))
        self.current = press
        try:
            widget.invoke()
            self.root.update()
        except Exception:  # noqa: BLE001
            press.exception = traceback.format_exc(limit=6)
        finally:
            for win in self._toplevels():
                if str(win) not in before:
                    try:
                        press.windows.append(window_layout(win))
                        self._press_in_window(win)
                        win.destroy()
                    except self.tk.TclError:
                        pass
            self.current = None
            for var, on in ticked:
                var.set(on)
            if record is not None:
                record.unlink()
        return press

    def _pick_a_change(self) -> Path:
        """Leave an undo record, and pick its row in History."""
        from spindoctor import media_scan

        record = media_scan.MANIFEST_DIR / "import-20260101_100000.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text('{"timestamp": "20260101_100000", "imports": [{"src": "a.png", "dest": "b.png"}]}',
                          encoding="utf-8")
        self.app._read_history()
        self.app._logs_tree.selection_set("undo media_imports/import-20260101_100000.json")
        self.root.update()
        return record

    def _value_for(self, hint: str) -> str:
        game = getattr(self.cab, "sample_game", "") or "Orbit Runner (USA)"
        h = hint.lower()
        example = re.search(r"\(e\.g\.\s*([^)]+)\)", hint)
        if example and "/" not in example.group(1) and "\\" not in example.group(1):
            return example.group(1).strip().strip("'\"")
        if any(w in h for w in ("csv", "report", "save as")):
            return str(self.cab.root / "Staging" / "report.csv")
        mame_rom = self.cab.sample_file("zip").stem
        for words, value in (
                (("new name", "rename", "clone"), game + " II"),
                (("(int)", " id", "app id"), "3"),
                (("extension",), "zip"), (("emulator",), "MAME"),
                (("executable", ".exe", "program"), str(self.cab.sample_file("exe"))),
                (("dat",), str(self.cab.sample_file("dat"))),
                (("inspect rom", "mame rom"), mame_rom),
                (("search", "query", "find", "keyword"), game.split()[0]),
                (("system name", "new system", "wheel name"), "Harness Test System"),
                (("rom",), game), (("game",), game),
                (("old folder",), str(self.cab.root)),
                (("folder", "path", "file", "output", "directory"), str(self.cab.root / "Staging")),
                (("rgb", "hex", "value"), "FF0000"), (("color", "colour"), "Red"),
                (("seed", "number", "count", "seconds", "minutes", "%", "percent", "size", "position"), "3"),
                (("filter", "where"), "genre=Action"), (("set",), "genre=Action")):
            if any(w in h for w in words):
                return value
        return game

    def fill_section(self, widget, message: str) -> List[str]:
        """Fill what a validation message asks for in the button's section:
        empty entries and comboboxes, and one checkbox when it asks for one checked (older
        messages said "tick", so that word still counts)."""
        frame = _section_frame(widget) or widget.master
        filled = []
        undo = self._undo = []
        for w in _walk(frame):
            if w.winfo_class() == "Listbox" and not _safe(w.curselection) and _safe(w.size):
                w.selection_set(0)
                w.event_generate("<<ListboxSelect>>")
                undo.append(lambda w=w: w.selection_clear(0, "end"))
                filled.append("selected {}".format(w.get(0)))
        self.root.update()
        tick = any(w in message.lower() for w in ("tick", "check "))
        for w in _walk(frame):
            cls = w.winfo_class()
            try:
                state = str(w.cget("state"))
            except Exception:
                state = ""
            if "disabled" in state:
                continue
            if cls in ("TEntry", "Entry") and not str(w.get()).strip() and state != "readonly":
                hint = " ".join(_field_hint(w).split()).rstrip(":")
                value = self._value_for(hint)
                w.insert(0, value)
                undo.append(lambda w=w: w.delete(0, "end"))
                filled.append("{}={}".format(hint or "entry", value))
            elif cls == "TCombobox" and _unset(w.get()):
                # The first real choice: some lists start with a blank or "(leave unchanged)".
                choice = next((str(v) for v in (w.cget("values") or ()) if not _unset(v)), "")
                if choice:
                    undo.append(lambda w=w, before=w.get(): w.set(before))
                    w.set(choice)
                    w.event_generate("<<ComboboxSelected>>")
                    filled.append("{}={}".format(" ".join(_field_hint(w).split()).rstrip(":") or "choice", choice))
            elif cls == "Text" and "disabled" not in state and not w.get("1.0", "end").strip():
                hint = " ".join(_field_hint(w).split()).rstrip(":")
                value = self._value_for(hint)
                w.insert("1.0", value)
                undo.append(lambda w=w: w.delete("1.0", "end"))
                filled.append("{}={}".format(hint or "text", value))
            elif tick and cls == "Treeview" and getattr(w, "_spindoctor_table", None) is not None \
                    and w._spindoctor_table.checks and not filled_tick(filled):
                rows = w.get_children()
                if rows and not w._spindoctor_table.checked():
                    w._spindoctor_table.set_checked(rows[0], True)
                    undo.append(lambda w=w, row=rows[0]: w._spindoctor_table.set_checked(row, False))
                    filled.append("checked {}".format(rows[0]))
            elif tick and cls in ("TCheckbutton", "Checkbutton") and not filled_tick(filled):
                try:
                    var = w.cget("variable")
                    if var and self.root.getvar(str(var)) not in (1, "1", True):
                        w.invoke()
                        undo.append(lambda w=w: w.invoke())
                        filled.append("checked {}".format(_label(w)))
                except Exception:
                    pass
        if not filled:
            filled = self._fill_named_on_page(message)
        self.root.update()
        return filled

    def _fill_named_on_page(self, message: str) -> List[str]:
        """When the section held nothing to fill: the field the message names
        elsewhere on the page ("type the games ... in Game names")."""
        filled, undo, low = [], self._undo, message.lower()
        page = self.root.nametowidget(self.app._nb.select())
        for w in _walk(page):
            cls = w.winfo_class()
            typed = cls == "TCombobox" and str(w.cget("state")) != "readonly"
            if cls not in ("TEntry", "Entry", "Text") and not typed:
                continue
            hint = " ".join(_field_hint(w).split()).rstrip(":")
            if len(hint) < 4 or hint.lower() not in low or "disabled" in str(w.cget("state")):
                continue
            value = self._value_for(hint)
            if cls == "Text":
                if w.get("1.0", "end").strip():
                    continue
                w.insert("1.0", value)
                undo.append(lambda w=w: w.delete("1.0", "end"))
            else:
                if str(w.get()).strip():
                    continue
                w.insert(0, value)
                undo.append(lambda w=w: w.delete(0, "end"))
            filled.append("{}={}".format(hint, value))
        return filled

    def press_all(self, system: Optional[str] = None, progress=None) -> List[Press]:
        """Press every button, in order. Never skip some: a press can depend on
        what earlier ones left in the GUI (a folder filled in, a box checked)."""
        results = []
        for page, widget in self.buttons():
            if progress is not None:
                progress("{} / {}".format(page, _label(widget)))
            try:
                exists = bool(widget.winfo_exists())
            except self.tk.TclError:
                exists = False
            if not exists:
                continue
            press = self.press(page, widget, system)
            results.append(press)
            # A button stopped by validation is pressed again with its section
            # filled in, so its command really runs; both outcomes are kept.
            if press.outcome() == "validation":
                filled = self.fill_section(widget, press.validations[0])
                if filled:
                    again = self.press(page, widget, system)
                    again.filled = filled
                    results.append(again)
                # Put the fields back, so the next press starts from the page as it was.
                for step in reversed(getattr(self, "_undo", [])):
                    try:
                        step()
                    except Exception:  # noqa: BLE001 - widget gone after the press
                        pass
                self._undo = []
                self.root.update()
        return results
