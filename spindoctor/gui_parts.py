"""Parts the window's pages are built from: folds, tables and menu buttons.

Each takes the running ``_SpinDoctorGUI`` as *app*, for its Tk modules and its
pixel and font helpers. Nothing here reads or changes the cabinet.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Callable, Iterable, Optional, Sequence, Tuple, Union

CHECKED = "☑"
UNCHECKED = "☐"
# Row colors by state. The state is always in words too, never in color alone.
ROW_COLORS = {"ok": "#8fd18f", "bad": "#ff8f8f", "warn": "#ffb070", "dim": "#aaaaaa"}


def day_and_time(when: datetime, today: Optional[date] = None) -> str:
    """*when* the way a list says it: "Today 14:40", "Yesterday 09:05", "3 June 14:40", "3 June 2024"."""
    today = today or date.today()
    days = (today - when.date()).days
    if days not in (0, 1) and when.year != today.year:
        return f"{when.day} {when:%B} {when.year}"
    day = ("Today", "Yesterday")[days] if days in (0, 1) else f"{when.day} {when:%B}"
    return f"{day} {when:%H:%M}"


class Fold:
    """A titled part of a page that stays closed until it is clicked.

    Pack ``frame`` on the page and put the widgets in ``body``. *hint* says what
    is inside; :meth:`set_hint` changes it, in the warning color when something
    inside needs attention. *on_open* runs the first time the fold opens, for
    content that takes time to read.
    """

    def __init__(self, app, parent, title: str, *, hint: str = "", opened: bool = False,
                 on_open: Optional[Callable[[], None]] = None) -> None:
        self.title = title
        self.is_open = False
        self._on_open = on_open
        self.frame = app.ttk.Frame(parent)
        self.frame._spindoctor_fold = self
        app.ttk.Separator(self.frame).pack(fill="x", pady=(8, 2))
        header = app.ttk.Frame(self.frame)
        header.pack(fill="x")
        self.button = app.ttk.Button(header, style="Fold.TButton", command=self.toggle)
        self.button.pack(side="left")
        self._hint = app._responsive_label(header, text=hint)
        self._hint.configure(style="Dim.TLabel")
        self._hint.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self._hint.bind("<Button-1>", lambda _e: self.toggle())
        self.body = app.ttk.Frame(self.frame, padding=(18, 2, 0, 4))
        self.body._spindoctor_section = title
        self._show()
        if opened:
            self.open()

    def _show(self) -> None:
        self.button.configure(text=("▾ " if self.is_open else "▸ ") + self.title)

    def set_title(self, title: str) -> None:
        """Show *title* from now on, for a fold that names what is picked elsewhere on the page."""
        if title != self.title:
            self.title = title
            self._show()

    def set_hint(self, text: str, *, attention: bool = False) -> None:
        self._hint.configure(text=text, style="Warn.TLabel" if attention else "Dim.TLabel")

    def open(self) -> None:
        if self.is_open:
            return
        self.is_open = True
        self.body.pack(fill="x")
        self._show()
        on_open, self._on_open = self._on_open, None
        if on_open is not None:
            on_open()

    def close(self) -> None:
        if self.is_open:
            self.is_open = False
            self.body.pack_forget()
            self._show()

    def toggle(self) -> None:
        self.close() if self.is_open else self.open()


class Table:
    """A list with named columns, a scrollbar, and a line that says why it is empty.

    *columns* are ``(key, heading, width)`` or ``(key, heading, width, stretch)``,
    with the width in 96-DPI pixels. A column that doesn't stretch grows to twice
    that for a longer text. The list is as tall as its rows, between two and *height*. With *checks*, a first column of boxes is toggled by a click or
    the space bar, and ``checked()`` gives the ids of the checked rows. With
    *can_clear*, a second click on the picked row, a click below the rows, or Esc
    picks nothing again, for a list where no row picked means something too.

    Pack ``frame``; ``tree`` is the Treeview.
    """

    def __init__(self, app, parent, columns: Sequence[Tuple], *, height: int = 8,
                 selectmode: str = "browse", empty: str = "", checks: bool = False,
                 on_check: Optional[Callable[[], None]] = None, can_clear: bool = False) -> None:
        self.checks, self._on_check, self._height = checks, on_check, max(2, height)
        keys = (["_check"] if checks else []) + [column[0] for column in columns]
        self._app, self._columns, self._longest = app, [], {}
        self.frame = app.ttk.Frame(parent)
        # A Treeview asks for the widths its columns were stretched to: the page
        # could then never get narrower again, and scrolled sideways instead.
        self.frame.pack_propagate(False)
        self.tree = app.ttk.Treeview(
            self.frame, columns=keys, show="headings", height=2, selectmode=selectmode,
        )
        self.tree._spindoctor_table = self
        if checks:
            width = app._cell_width(CHECKED)
            self.tree.heading("_check", text="")
            self.tree.column("_check", width=width, minwidth=width, stretch=False, anchor="center")
        for key, heading, width, *stretch in columns:
            stretches = bool(stretch[0]) if stretch else False
            self.tree.heading(key, text=heading, anchor="w")
            self.tree.column(key, stretch=stretches)
            self._columns.append((key, heading, width, stretches))
        for state, color in ROW_COLORS.items():
            self.tree.tag_configure(state, foreground=color)
        self._bar = app._vertical_scrollbar(self.frame, self.tree)
        self.tree.pack(side="left", fill="both", expand=True)
        self._empty = app.ttk.Label(self.frame, style="TableEmpty.TLabel", text=empty,
                                    justify="left", anchor="w")
        self.tree.bind("<Configure>", self._wrap_empty, add="+")
        self.tree.bind("<<ThemeChanged>>", lambda _e: self._size(), add="+")     # another UI scale
        self._widths: dict = {}
        if checks:
            self.tree.bind("<Button-1>", self._clicked, add="+")
            self.tree.bind("<space>", self._space, add="+")
        if can_clear:
            self.tree.bind("<Button-1>", self._click_clears, add="+")
            self.tree.bind("<Escape>", self._escape_clears, add="+")
        self._fit()

    # -- rows --------------------------------------------------------------
    def fill(self, rows: Iterable[Tuple[str, Sequence]], *, tags: Optional[dict] = None,
             checked: Iterable[str] = (), plain: Iterable[str] = ()) -> None:
        """Show *rows* (``(id, values)``), keeping the selection and the view.

        *tags* maps an id to a row state of :data:`ROW_COLORS`. The rows in *plain*,
        such as headings, get no box.
        """
        rows = list(rows)
        picked, top = set(self.tree.selection()), self.tree.yview()[0]
        checked, plain, tags = set(checked), set(plain), tags or {}
        self.tree.delete(*self.tree.get_children())
        for iid, values in rows:
            box = ["" if iid in plain else CHECKED if iid in checked else UNCHECKED] if self.checks else []
            self.tree.insert("", "end", iid=iid, values=box + list(values),
                             tags=(tags[iid],) if tags.get(iid) else ())
        for place, (key, *_column) in enumerate(self._columns):
            texts = {str(values[place]) for _iid, values in rows if len(values) > place}
            self._longest[key] = sorted(texts, key=len)[-3:]
        self._fit()
        kept = [iid for iid, _values in rows if iid in picked]
        if kept:
            self.tree.selection_set(kept)
            self.tree.focus(kept[0])
        self.tree.yview_moveto(top)

    def set_empty(self, text: str) -> None:
        """The line shown while there are no rows, such as "Reading…" or why none were found."""
        self._empty.configure(text=text)
        self._fit()

    def checked(self) -> "list[str]":
        return [iid for iid in self.tree.get_children() if self.tree.set(iid, "_check") == CHECKED]

    def set_checked(self, iid: str, on: bool) -> None:
        self.tree.set(iid, "_check", CHECKED if on else UNCHECKED)

    # -- looks -------------------------------------------------------------
    def _fit(self) -> None:
        count = len(self.tree.get_children())
        self.tree.configure(height=min(max(2, count), self._height))
        if count > self._height:
            if not self._bar.winfo_manager():
                self._bar.pack(side="right", fill="y", before=self.tree)
        else:
            self._bar.pack_forget()
        if count or not str(self._empty.cget("text")):
            self._empty.place_forget()
        else:
            self._empty.place(in_=self.tree, relx=0, rely=0.5, x=10, y=8, anchor="w")
        self._size()

    def _size(self) -> None:
        """Make the columns fit their text, and ask for that much room."""
        measure, scaled = self._app._cell_width, self._app._px
        total = self._app._px(4) + (int(self.tree.column("_check", "width")) if self.checks else 0)
        for key, heading, width, stretches in self._columns:
            least, wanted = measure(heading), scaled(width)
            if not stretches:
                wanted = max([wanted] + [min(measure(text), 2 * wanted) for text in self._longest.get(key, ())])
            wanted = max(wanted, least)
            if self._widths.get(key) != wanted:     # else it stays as it was dragged
                self._widths[key] = wanted
                self.tree.column(key, width=wanted, minwidth=least)
            total += wanted
        if self._bar.winfo_manager():
            total += self._bar.winfo_reqwidth()
        self.frame.configure(width=total, height=self.tree.winfo_reqheight())

    def _wrap_empty(self, event) -> None:
        self._empty.configure(wraplength=max(1, event.width - 20))

    # -- picking nothing ---------------------------------------------------
    def _click_clears(self, event):
        row = self.tree.identify_row(event.y)
        picked = self.tree.selection()
        if row:
            # With Shift or Ctrl held, the click changes a longer selection.
            again = picked == (row,) and not event.state & 0x0005
        else:
            again = bool(picked) and self.tree.identify_region(event.x, event.y) == "nothing"
        if not again:
            return None
        self.tree.focus_set()
        self.tree.selection_remove(*picked)
        return "break"

    def _escape_clears(self, _event):
        picked = self.tree.selection()
        if not picked:
            return None
        self.tree.selection_remove(*picked)
        return "break"

    # -- check boxes -------------------------------------------------------
    def _toggle(self, iids: Sequence[str]) -> None:
        iids = [iid for iid in iids if self.tree.set(iid, "_check")]
        if not iids:
            return
        on = not all(self.tree.set(iid, "_check") == CHECKED for iid in iids)
        for iid in iids:
            self.set_checked(iid, on)
        if self._on_check is not None:
            self._on_check()

    def _clicked(self, event):
        if self.tree.identify_column(event.x) != "#1" or self.tree.identify_region(event.x, event.y) != "cell":
            return None
        iid = self.tree.identify_row(event.y)
        if not iid:
            return None
        self.tree.focus_set()
        self._toggle([iid])
        return "break"          # the box only: the selected row stays as it is

    def _space(self, _event):
        iids = self.tree.selection() or ((self.tree.focus(),) if self.tree.focus() else ())
        if iids:
            self._toggle(iids)
        return "break"


class LoginTask:
    """A row that turns on and off what Windows runs after each login.

    It reads ``<on or off> [minutes] <after> [Turn on, Save, or Update] [Turn off]``,
    with a line below for what went wrong, and says only *elsewhere* where there
    is no Windows. ``minutes`` is the box's variable: it follows what :meth:`show`
    gets until somebody types in it.
    """

    def __init__(self, app, parent, *, on: str, off: str, elsewhere: str, after: str,
                 save: Callable[[], None], turn_off: Callable[[], None]) -> None:
        self._on, self._off, self._elsewhere, self._given = on, off, elsewhere, ""
        self.frame = app.ttk.Frame(parent)
        row = app.ttk.Frame(self.frame)
        row.pack(fill="x")
        self.state = app.ttk.Label(row, text="Checking what Windows runs at login…")
        self.state.pack(side="left")
        self._controls = app.ttk.Frame(row)
        self.minutes = app.tk.StringVar(master=app.root)
        box = app.ttk.Spinbox(self._controls, from_=0, to=60, textvariable=self.minutes, width=5)
        box.pack(side="left", padx=6)
        box.bind("<Return>", lambda _e: save())
        app.ttk.Label(self._controls, text=after).pack(side="left")
        self.save = app.ttk.Button(self._controls, text="Turn on", command=save)
        self.save.pack(side="left", padx=(8, 0))
        self.turn_off = app.ttk.Button(self._controls, text="Turn off", command=turn_off)
        self._note = app._responsive_label(self.frame, text="")
        self._note.configure(style="Warn.TLabel")

    def show(self, *, registered: bool = False, stale: bool = False, minutes: Optional[float] = None,
             problem: str = "", failed: bool = False) -> None:
        """*problem* is why the task can't be read, and *failed* says that the
        last try to turn it on didn't work: then it never reads as on."""
        if minutes is not None:
            if self.minutes.get() == self._given:
                self.minutes.set(f"{minutes:g}")
            self._given = f"{minutes:g}"
        windows_only = problem == "Windows only"
        note = ""
        if problem:
            text = self._elsewhere if windows_only else "Couldn't check what Windows runs at login."
            note = "" if windows_only else problem
        elif failed:
            text = "Couldn't be turned on."
            note = ("Output says why. If Windows refused it, close SpinDoctor, right-click it, pick Run as "
                    "administrator, and try again.")
        elif registered:
            text = self._on
            if stale:
                note = "It is out of date: SpinDoctor was moved or updated since. Click Update."
        else:
            text = self._off
        self.state.configure(text=text, style="Dim.TLabel" if windows_only else "TLabel")
        self.save.configure(text="Update" if stale and not failed else "Save" if registered and not failed
                            else "Turn on")
        if registered or (problem and not windows_only):
            self.turn_off.pack(side="left", padx=(6, 0))
        else:
            self.turn_off.pack_forget()
        if windows_only:
            self._controls.pack_forget()
        else:
            self._controls.pack(side="left")
        self._note.configure(text=note)
        if note:
            self._note.pack(fill="x", pady=(2, 0))
        else:
            self._note.pack_forget()


MenuItems = Sequence[Optional[Tuple[str, Callable[[], None]]]]


def menu_button(app, parent, text: str, items: Union[MenuItems, Callable[[], MenuItems]]):
    """A button that opens a list of actions. *items* are ``(label, command)``, or None
    for a line between two groups; a callable is asked each time the list opens."""
    button = app.ttk.Menubutton(parent, text=text)
    menu = app.tk.Menu(button, tearoff=0)
    button.configure(menu=menu)
    button._spindoctor_menu = menu

    def fill() -> None:
        menu.delete(0, "end")
        for item in items() if callable(items) else items:
            if item is None:
                menu.add_separator()
            else:
                menu.add_command(label=item[0], command=item[1])

    fill()
    if callable(items):
        menu.configure(postcommand=fill)
    return button


def name_list(names: Sequence[str], most: int = 3) -> str:
    """"NES", "NES and SNES", "NES, SNES, and 4 more": at most *most* names."""
    shown = list(names[:most]) + ([f"{len(names) - most} more"] if len(names) > most else [])
    if len(shown) < 3:
        return " and ".join(shown)
    return ", ".join(shown[:-1]) + ", and " + shown[-1]


def pick_names(app, title: str, text: str, names: Sequence[str], picked: Iterable[str],
               on_ok: Callable[["list[str]"], None]):
    """A window with a list of *names* to check, such as systems. *on_ok* gets
    the checked ones, in list order. Returns the window."""
    win = app.tk.Toplevel(app.root)
    win.title(title)
    win.transient(app.root)
    app._fit_geometry(win, 380, 520)
    app._responsive_label(win, text=text).pack(fill="x", padx=12, pady=(10, 6))
    buttons = app.ttk.Frame(win, padding=12)
    buttons.pack(side="bottom", fill="x")
    table = Table(app, win, (("name", "Name", 260, True),), height=18, checks=True, empty="Nothing to pick from.")
    table.fill([(name, (name,)) for name in names], checked=picked)
    table.frame.pack(fill="both", expand=True, padx=12)

    def check_all(on: bool) -> None:
        for name in names:
            table.set_checked(name, on)

    def ok() -> None:
        chosen = table.checked()
        win.destroy()
        on_ok(chosen)

    app.ttk.Button(buttons, text="Check all", command=lambda: check_all(True)).pack(side="left")
    app.ttk.Button(buttons, text="Clear", command=lambda: check_all(False)).pack(side="left", padx=6)
    app.ttk.Button(buttons, text="OK", style="Main.TButton", command=ok).pack(side="right")
    app.ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="right", padx=6)
    win.bind("<Return>", lambda _e: ok())
    win.bind("<Escape>", lambda _e: win.destroy())
    table.tree.focus_set()
    if names:
        table.tree.focus(names[0])
        table.tree.selection_set(names[0])
    return win
