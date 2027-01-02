"""The folds, tables and menu buttons pages are built from, and the game pages share."""
from __future__ import annotations

from datetime import date, datetime
from unittest.mock import Mock

import pytest

from spindoctor import autostart, gui, gui_parts


@pytest.fixture
def app(monkeypatch, config_home, tmp_path):
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError:
        pytest.skip("Tkinter not available")
    from tests.harness.cabinet import build_cabinet, write_config

    write_config(build_cabinet(tmp_path / "Cab"))
    monkeypatch.setattr(gui._SpinDoctorGUI, "_start_update_check", lambda self: None)
    monkeypatch.setattr(autostart, "task_exists", lambda name=None: False)
    monkeypatch.setattr(gui._SpinDoctorGUI, "_run_background",
                        lambda self, work, on_done, on_error: on_done(work()))
    window = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
    window.root.update()
    yield window
    window.root.destroy()


def test_a_fold_shows_its_content_only_while_open(app):
    read = Mock()
    fold = gui_parts.Fold(app, app.root, "More folders", hint="LEDBlinky, MAME", on_open=read)
    inside = app.ttk.Label(fold.body, text="inside")
    inside.pack()
    assert not fold.body.winfo_manager() and "▸ More folders" in str(fold.button.cget("text"))
    read.assert_not_called()

    fold.button.invoke()
    assert fold.body.winfo_manager() == "pack" and "▾" in str(fold.button.cget("text"))
    fold.button.invoke()
    fold.button.invoke()
    read.assert_called_once_with()          # what it holds is read once

    section = fold.body._spindoctor_section
    fold.set_title("More folders for MAME")
    assert "▾ More folders for MAME" in str(fold.button.cget("text"))
    assert fold.body._spindoctor_section == section     # what it is called doesn't follow the picked system

    fold.set_hint("1 folder not found", attention=True)
    assert str(fold._hint.cget("style")) == "Warn.TLabel"


def test_a_table_keeps_the_picked_row_when_it_is_filled_again(app):
    table = gui_parts.Table(app, app.root, [("name", "Game", 120, True)], empty="No games yet.", height=3)
    assert table._empty.winfo_manager() == "place"
    table.fill([("a", ["Orbit Runner"]), ("b", ["Pixel Rally"])], tags={"b": "warn"})
    assert not table._empty.winfo_manager() and int(table.tree.cget("height")) == 2
    table.tree.selection_set("b")
    table.fill([("c", ["New"]), ("b", ["Pixel Rally"]), ("d", ["D"]), ("e", ["E"])])
    assert table.tree.selection() == ("b",)
    assert int(table.tree.cget("height")) == 3 and table._bar.winfo_manager()
    table.fill([])
    assert table._empty.winfo_manager() == "place" and not table._bar.winfo_manager()


def test_a_table_fits_its_text_and_never_holds_the_page_wide(app):
    table = gui_parts.Table(app, app.root, [("name", "Game", 120, True), ("state", "State", 40)], height=3)
    asked = int(table.frame.cget("width"))
    table.fill([("a", ["Orbit Runner", "not built yet"])])
    assert int(table.tree.column("state", "width")) >= min(app._cell_width("not built yet"), 2 * app._px(40))
    table.tree.column("name", width=900)        # as when the window is wide
    table.fill([(str(n), ["Orbit Runner", "ok"]) for n in range(9)])
    assert int(table.frame.cget("width")) < asked + 100
    assert int(table.frame.cget("height")) == table.tree.winfo_reqheight()


def test_the_space_bar_checks_every_picked_row(app):
    seen = Mock()
    table = gui_parts.Table(app, app.root, [("name", "Part", 120)], checks=True, selectmode="extended",
                            on_check=seen)
    table.fill([("a", ["Games"]), ("b", ["HyperSpin"]), ("c", ["RocketLauncher"])], checked=["b"])
    assert table.checked() == ["b"]
    table.tree.selection_set("a", "b")
    table._space(None)
    assert table.checked() == ["a", "b"]    # some were off: all go on
    table._space(None)
    assert table.checked() == [] and seen.call_count == 2

    table.fill([("title", ["Folders"]), ("a", ["Games"])], plain=["title"])
    table.tree.selection_set("title", "a")
    table._space(None)
    table._space(None)
    assert table.checked() == [] and table.tree.set("title", "_check") == ""     # a heading has no box
    table.tree.selection_set("title")
    table._space(None)
    assert seen.call_count == 4


@pytest.mark.parametrize("row, region, state, picked", [
    ("a", "cell", 0, ()),               # a second click on the picked row
    ("b", "cell", 0, ("a",)),           # another row: Tk picks it
    ("", "nothing", 0, ()),             # below the rows
    ("", "heading", 0, ("a",)),
    ("a", "cell", 0x0001, ("a",)),      # Shift: part of a longer selection
])
def test_a_click_picks_nothing_again(app, monkeypatch, row, region, state, picked):
    table = gui_parts.Table(app, app.root, [("name", "File", 120)], can_clear=True)
    table.fill([("a", ["One.mp4"]), ("b", ["Two.mp4"])])
    table.tree.selection_set("a")
    monkeypatch.setattr(table.tree, "identify_row", lambda _y: row)
    monkeypatch.setattr(table.tree, "identify_region", lambda _x, _y: region)
    stopped = table._click_clears(Mock(x=1, y=1, state=state))
    assert table.tree.selection() == picked and stopped == (None if picked else "break")
    table._escape_clears(None)
    assert table.tree.selection() == ()


@pytest.mark.parametrize("found, state, button, can_turn_off", [
    (dict(registered=False, minutes=2.0), "Login: off.", "Turn on", False),
    (dict(registered=True, minutes=5.5), "Login: on,", "Save", True),
    (dict(registered=True, stale=True, minutes=5.5), "Login: on,", "Update", True),
])
def test_a_login_task_says_what_its_buttons_do(app, found, state, button, can_turn_off):
    row = gui_parts.LoginTask(app, app.root, on="Login: on,", off="Login: off.", elsewhere="Only in Windows.",
                              after="minutes", save=Mock(), turn_off=Mock())
    row.show(**found)
    assert (row.state.cget("text"), row.save.cget("text")) == (state, button)
    assert bool(row.turn_off.winfo_manager()) is can_turn_off
    assert row.minutes.get() == f"{found['minutes']:g}"
    assert bool(row._note.winfo_manager()) is bool(found.get("stale"))

    row.minutes.set("30")                       # typed: reading it again doesn't take it away
    row.show(**found)
    assert row.minutes.get() == "30"
    row.show(problem="Windows only")
    assert row.state.cget("text") == "Only in Windows." and not row._controls.winfo_manager()


@pytest.mark.parametrize("when, said", [
    (datetime(2026, 1, 2, 0, 5), "Today 00:05"), (datetime(2026, 1, 1, 23, 59), "Yesterday 23:59"),
    (datetime(2025, 12, 31, 9, 5), "31 December 2025"), (datetime(2026, 1, 3, 1, 0), "3 January 01:00")])
def test_a_list_says_the_day_in_words(when, said):
    assert gui_parts.day_and_time(when, today=date(2026, 1, 2)) == said


@pytest.mark.parametrize("names, said", [
    ([], ""), (["NES"], "NES"), (["NES", "SNES"], "NES and SNES"), (["A", "B", "C"], "A, B, and C"),
    (["A", "B", "C", "D", "E"], "A, B, C, and 2 more")])
def test_a_few_names_read_as_a_sentence(names, said):
    assert gui_parts.name_list(names) == said


def test_picking_names_gives_the_checked_ones_in_list_order(app):
    got = Mock()

    def window(picked):
        return gui_parts.pick_names(app, "Systems", "Which?", ["NES", "MAME", "SNES"], picked, got)

    def press(win, text):
        todo = [win]
        while todo:
            widget = todo.pop()
            if widget.winfo_class() == "TButton" and widget.cget("text") == text:
                return widget.invoke()
            todo += widget.winfo_children()

    win = window(["SNES", "NES"])
    press(win, "OK")
    got.assert_called_once_with(["NES", "SNES"])
    assert not win.winfo_exists()
    got.reset_mock()
    win = window([])
    press(win, "Check all")
    press(win, "Cancel")
    got.assert_not_called()
    assert not win.winfo_exists()


def test_a_menu_button_asks_for_its_actions_each_time_it_opens(app):
    files = ["one"]
    picked = Mock()
    button = gui_parts.menu_button(app, app.root, "More", lambda: [(f, lambda f=f: picked(f)) for f in files])
    files.append("two")
    app.root.tk.call(button._spindoctor_menu.cget("postcommand"))
    button._spindoctor_menu.invoke(1)
    picked.assert_called_once_with("two")


def _pick(app, combo, var, game):
    var.set(game)
    combo.event_generate("<<ComboboxSelected>>")
    app.root.update()


def test_the_game_picked_on_one_page_is_picked_on_the_next(app):
    app._select_page("Games")
    app.root.update()
    system = app._rename_system_var.get()
    games = [game["name"] for game in app._gwm_data]
    assert len(games) > 1 and app._rename_game_var.get() == games[0]
    app._gwm_tree.selection_set("2")
    app.root.update()

    app._select_page("Custom Wheels")       # built now: it starts with that game
    app.root.update()
    assert (app._fav_system_var.get(), app._fav_rom_var.get()) == (system, games[1])
    _pick(app, app._fav_rom_combo, app._fav_rom_var, games[0])

    app._select_page("Games")
    app.root.update()
    assert app._rename_game_var.get() == games[0] and app._gwm_tree.selection() == ("1",)


def test_a_game_with_a_name_typed_for_it_stays_picked(app):
    app._select_page("Games")
    app.root.update()
    games = [game["name"] for game in app._gwm_data]
    app._rename_to_var.set("Orbit Runner II")
    app._remember_game(app._rename_system_var.get(), games[1])
    app._select_page("Setup")
    app._select_page("Games")
    app.root.update()
    assert app._rename_game_var.get() == games[0] and app._rename_to_var.get() == "Orbit Runner II"


def test_where_no_game_means_every_game_the_last_one_is_only_offered(app):
    app._select_page("Metadata & Media")
    app.root.update()
    games = [str(name) for name in app._meta_game_combo["values"]]
    button = app._last_game_buttons["_meta_game_combo"][0]
    assert not button.winfo_manager()
    app._remember_game(app._meta_system_var.get(), games[1])
    assert app._meta_game_var.get() == "" and button.winfo_manager()
    assert games[1][:20] in str(button.cget("text"))
    button.invoke()
    assert app._meta_game_var.get() == games[1] and not button.winfo_manager()


def test_the_sidebar_says_where_its_system_is_not_used(app):
    heading = lambda: str(app._system_heading.cget("text"))        # noqa: E731
    for page, text in (("Games", "SYSTEM"), ("History", "SYSTEM (not used here)"), ("Maintenance", "SYSTEM")):
        app._select_page(page)
        app.root.update()
        assert heading() == text
