"""The Custom Wheels page: what its lists show, and what its buttons send."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from spindoctor import favorites, gui
from tests.test_gui import _build_gui_for_test, _inline_background_work  # noqa: F401 - a fixture

TODAY = datetime.now().replace(hour=14, minute=2, second=0, microsecond=0)


def _wheel(name, games=20, refreshed=TODAY, main_menu="yes"):
    return {"name": name, "games": games, "refreshed": refreshed and refreshed.isoformat(), "main_menu": main_menu}


def _favorite(name, on_wheel="on", in_hyperspin=True, system="MAME"):
    return {"system": system, "rom_name": name.lower(), "display_name": name, "in_hyperspin": in_hyperspin,
            "on_wheel": on_wheel}


@pytest.fixture
def app(monkeypatch):
    window, _tk = _build_gui_for_test(monkeypatch)
    window.reports = {
        "autorefresh status --json": {
            "wheels": [_wheel("Stars", 23), _wheel("Recently Played", None, None, "no"),
                       _wheel("Most Played", None, TODAY - timedelta(days=1), "hidden")],
            "login_refresh": {"registered": True, "stale": False, "minutes": 3.0}, "problem": ""},
        "fav list --json": {"wheel": "Stars", "notes": [], "favorites": [
            _favorite("Pixel Rally"), _favorite("Old Game", "gone", False),
            _favorite("New Game", "joins"), _favorite("Left Game", "leaves", False)]},
        "recent list --json": {"warnings": [], "games": [
            {"system": "MAME", "rom_name": "pixral", "last_played": TODAY.isoformat(), "plays": 5}]},
    }

    def cli_json(args, timeout=30):
        report = window.reports[" ".join(args)]
        if isinstance(report, Exception):
            raise report
        return report

    window._cli_json = cli_json
    window._run_cli = Mock()
    window._flash_validation = Mock()
    window._refresh_custom_wheels()
    yield window
    window.root.destroy()


def _rows(table):
    return [table.tree.item(iid, "values") for iid in table.tree.get_children()]


def _sent(app):
    return [call.args for call in app._run_cli.call_args_list]


def _finish(app, rc=0):
    app._run_cli.call_args.kwargs["on_complete"](rc)


def test_the_wheels_say_when_they_were_refreshed_and_if_they_are_on_the_menu(app):
    assert [row[1:] for row in _rows(app._wheels_table)] == [
        ("Stars", "23", "Today 14:02", "yes"),
        ("Recently Played", "not built yet", "never", "no"),
        ("Most Played", "can't be read", "Yesterday 14:02", "yes, but hidden")]
    assert app._wheels_table.checked() == ["favorites", "recent", "played"]
    assert app._wheels_login.state.cget("text") == "At Windows login: on,"

    # What was unchecked stays so when the list is read again, also after a read that failed.
    app._wheels_table.set_checked("recent", False)
    app.reports["autorefresh status --json"] = OSError("no CLI")
    app._refresh_custom_wheels()
    assert "no CLI" in app._wheels_note.cget("text") and app._wheels_note.winfo_manager()
    assert app._wheels_table.checked() == ["favorites", "played"] and _rows(app._wheels_table)[0][2] == "23"


@pytest.mark.parametrize("apply", [False, True])
def test_only_the_checked_wheels_are_added_to_the_main_menu(app, apply):
    app._global_apply_var.set(apply)
    flag = ["--apply"] if apply else []
    app._wheels_table.set_checked("recent", False)
    app._register_wheels_in_main_menu()
    _finish(app)
    _finish(app)
    assert _sent(app) == [("spindoctor", ["mainmenu", "add", "Stars"] + flag),
                          ("spindoctor", ["mainmenu", "add", "Most Played"] + flag)]
    assert app._chain_progress is None

    for key in ("favorites", "played"):
        app._wheels_table.set_checked(key, False)
    app._register_wheels_in_main_menu()
    app._refresh_all_wheels()
    assert app._run_cli.call_count == 2 and app._flash_validation.call_count == 2


def test_refresh_builds_only_the_checked_wheels(app, monkeypatch):
    monkeypatch.setattr(app, "_confirm_wheel_binary_versions", lambda _binaries: True)
    app._wheels_table.set_checked("favorites", False)
    app._refresh_all_wheels()
    _finish(app)
    _finish(app)
    assert _sent(app) == [("spindoctor-recent", ["rebuild"]), ("spindoctor-stats", ["build-wheel"])]


def test_the_favorites_list_marks_games_that_are_gone(app):
    table = app._favorites_table
    assert _rows(table) == [
        ("Pixel Rally", "MAME", "yes", "yes"), ("Old Game", "MAME", "no", "no, the game is gone"),
        ("New Game", "MAME", "yes", "from the next refresh"), ("Left Game", "MAME", "no", "until the next refresh")]
    assert table.tree.item("MAME|old game", "tags") == ("warn",)
    assert not app._favorites_note.winfo_manager()

    app.reports["fav list --json"] = {"wheel": "Stars", "favorites": [], "notes": ["Kept: the drive isn't there."]}
    app._refresh_favorites()
    assert "No favorites yet" in table._empty.cget("text")
    assert app._favorites_note.cget("text") == "Kept: the drive isn't there."
    app.reports["fav list --json"] = OSError("no CLI")
    app._refresh_favorites()
    assert "no CLI" in table._empty.cget("text")


@pytest.mark.parametrize("apply", [False, True])
def test_removing_favorites_asks_once_and_names_them(app, monkeypatch, apply):
    asked = []
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _title, text: asked.append(text) or True)
    app._global_apply_var.set(apply)
    flag = ["--apply"] if apply else []
    app._fav_remove()
    assert app._flash_validation.call_count == 1 and not app._run_cli.called

    app._favorites_table.tree.selection_set("MAME|pixel rally", "MAME|old game")
    app._fav_remove()
    _finish(app)
    _finish(app)
    # Both lists: a game left on HyperSpin's comes back at the next refresh.
    assert _sent(app) == [("spindoctor", ["fav", "remove", "MAME", name, "--wheel", "both"] + flag)
                          for name in ("pixel rally", "old game")]
    if apply:
        assert len(asked) == 1 and "2 favorites" in asked[0] and "Old Game (MAME)" in asked[0]
    else:
        assert asked == []      # a preview removes nothing


def test_a_favorite_named_like_an_option_is_still_a_name(app, monkeypatch):
    app._favorites_rows = {"x": _favorite("-game", system="-sys")}
    app._favorites_table.fill([("x", ("-game", "-sys", "", ""))])
    app._favorites_table.tree.selection_set("x")
    app._fav_remove()
    assert _sent(app) == [("spindoctor", ["fav", "remove", "--wheel", "both", "--", "-sys", "-game"])]


def test_a_wheel_of_other_systems_games_has_none_to_add(app):
    app._fav_rom_var.set("pixral")
    for system in ("Favorites", "Main Menu"):
        app._fav_system_var.set(system)
        app._fav_add()
        assert system in app._flash_validation.call_args.args[0]
    app._run_cli.assert_not_called()
    app._fav_system_var.set("MAME")
    app._fav_add()
    app.reports["fav list --json"]["favorites"] = []
    _finish(app)
    assert _rows(app._favorites_table) == []        # read again


def test_recently_played_games_are_read_when_their_list_is_opened(app):
    assert _rows(app._recent_table) == []
    app._recent_fold.open()
    assert _rows(app._recent_table) == [("pixral", "MAME", "Today 14:02", "5")]
    app.reports["recent list --json"] = {"games": [], "warnings": ["The RocketLauncher folder isn't set."]}
    app._refresh_custom_wheels()
    assert _rows(app._recent_table) == [] and "isn't set" in app._recent_table._empty.cget("text")


@pytest.mark.parametrize("apply", [False, True])
def test_the_login_refresh_is_turned_on_and_off_by_the_command(app, apply):
    app._global_apply_var.set(apply)
    flag = ["--apply"] if apply else []
    row = app._wheels_login
    assert (row.minutes.get(), row.save.cget("text")) == ("3", "Save")
    row.minutes.set("10")
    row.save.invoke()
    row.turn_off.invoke()
    assert _sent(app) == [("spindoctor", ["autorefresh", "schedule", "--delay-minutes", "10"] + flag),
                          ("spindoctor", ["autorefresh", "remove"] + flag)]
    app._refresh_autorefresh_status()
    assert row.minutes.get() == "10"                # typed, and not saved yet
    row.minutes.set("soon")
    row.save.invoke()
    assert app._run_cli.call_count == 2


def test_every_state_of_a_favorite_has_words():
    assert set(gui._SpinDoctorGUI._FAVORITE_ON_WHEEL) == {
        favorites.ROW_ON, favorites.ROW_JOINS, favorites.ROW_LEAVES, favorites.ROW_GONE}
