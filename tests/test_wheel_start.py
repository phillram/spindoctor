"""`wheel-start`: where HyperSpin wheels start (first, last or random game).

HyperSpin reads ``random_game`` and ``use_last_game`` from the ``[navigation]``
section of ``Settings\\<System>.ini``.  The command shows them per wheel and
sets them, changing only those two values (every other byte of the file
stays), with a backup first.  Every cabinet is built under tmp_path.
"""
from __future__ import annotations

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import wheel_start as ws
from spindoctor.backup import find_sidecars
from spindoctor.cli import cli
from spindoctor.config import Config

NES = "Nintendo Entertainment System"

# The shape HyperHQ writes, CRLF, with a blank line inside [navigation].
NES_INI = (
    b"[exe info]\r\n"
    b"path=\r\n"
    b"hyperlaunch=true\r\n"
    b"\r\n"
    b"[navigation]\r\n"
    b"game_jump=50\r\n"
    b"use_indexes=false\r\n"
    b"use_last_game=false\r\n"
    b"last_game=Some Game (USA)\r\n"
    b"random_game=true\r\n"
    b"\r\n"
    b"start_on_favorites=false\r\n"
    b"\r\n"
    b"[special art a]\r\n"
    b"default=true\r\n"
)

GENESIS_INI = (
    b"[navigation]\r\n"
    b"use_last_game=true\r\n"
    b"last_game=Other Game\r\n"
    b"random_game=false\r\n"
)

MAIN_MENU = (
    '<?xml version="1.0"?>\n<menu>\n'
    f'  <game name="{NES}"/>\n'
    '  <game name="Sega Genesis"/>\n'
    '  <game name="Search" exe="true"/>\n'
    '  <game name="No Settings Wheel"/>\n'
    '</menu>\n'
)


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    config_mod.reset_override_cache()
    monkeypatch.setattr(ws, "hyperspin_running", lambda: False)
    hs = tmp_path / "hyperspin"
    settings = hs / "Settings"
    menu = hs / "Databases" / "Main Menu"
    for d in (settings, menu, tmp_path / "roms"):
        d.mkdir(parents=True)
    (menu / "Main Menu.xml").write_text(MAIN_MENU, encoding="utf-8")
    (settings / f"{NES}.ini").write_bytes(NES_INI)
    (settings / "Sega Genesis.ini").write_bytes(GENESIS_INI)
    (settings / "Search.ini").write_bytes(b"[navigation]\r\nrandom_game=true\r\n")
    (settings / "Settings.ini").write_bytes(b"[Main]\r\nUse_Last_Game=false\r\n")
    backups = tmp_path / "backups"
    config_mod.save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(hs),
                                  backup_dir=str(backups)))
    yield {"hs": hs, "settings": settings, "backups": backups,
           "nes": settings / f"{NES}.ini", "genesis": settings / "Sega Genesis.ini"}
    config_mod.reset_override_cache()


def _run(*args):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


# ── reading ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("body, mode", [
    ("random_game=true\nuse_last_game=false\n", "random"),
    ("random_game=false\nuse_last_game=true\n", "last"),
    ("random_game=false\nuse_last_game=false\n", "first"),
    ("game_jump=50\n", "first"),                         # missing keys are off
    ("random_game=true\nuse_last_game=true\n", "both"),
    ("Random_Game = TRUE\n", "random"),                  # any case, spaces round =
    ("random_game=yes\n", "first"),                      # only "true" is on
])
def test_read_text_gives_the_mode(body, mode):
    assert ws.read_text("[navigation]\n" + body).mode == mode


def test_read_text_only_reads_the_navigation_section():
    text = ("[wheel]\nrandom_game=true\n[NAVIGATION]\n; random_game=true\n"
            "use_last_game=true\n[filters]\nrandom_game=true\n")
    assert ws.read_text(text) == ws.WheelStart(False, True)


def test_read_text_uses_the_first_copy_of_a_key():
    text = "[navigation]\nrandom_game=true\n[navigation]\nrandom_game=false\n"
    assert ws.read_text(text).random_game is True


# ── writing the text ──────────────────────────────────────────────────────────

def test_set_text_changes_only_the_two_values():
    text = NES_INI.decode("ascii")
    out = ws.set_text(text, "first")
    assert out == text.replace("random_game=true", "random_game=false")
    out = ws.set_text(text, "last")
    assert out == (text.replace("random_game=true", "random_game=false")
                   .replace("use_last_game=false", "use_last_game=true"))


def test_set_text_keeps_spelling_spacing_and_line_ends():
    text = "[Navigation]\r\nRandom_Game = TRUE  \r\nUSE_LAST_GAME= false\r\n"
    assert ws.set_text(text, "first") == (
        "[Navigation]\r\nRandom_Game = false  \r\nUSE_LAST_GAME= false\r\n")


def test_set_text_leaves_a_file_that_already_asks_for_the_mode():
    text = NES_INI.decode("ascii")
    assert ws.set_text(text, "random") == text


def test_set_text_sets_every_copy():
    text = "[navigation]\nrandom_game=true\n[wheel]\nx=1\n[navigation]\nrandom_game=true\n"
    out = ws.set_text(text, "first")
    assert out.count("random_game=false") == 2 and "random_game=true" not in out
    assert out.count("use_last_game=false") == 1           # added once, to the first section


def test_set_text_adds_missing_keys_after_the_sections_last_line():
    text = "[navigation]\r\ngame_jump=50\r\n\r\n[filters]\r\nparents_only=false\r\n"
    assert ws.set_text(text, "random") == (
        "[navigation]\r\ngame_jump=50\r\nrandom_game=true\r\nuse_last_game=false\r\n"
        "\r\n[filters]\r\nparents_only=false\r\n")


def test_set_text_adds_the_section_at_the_end():
    text = "[exe info]\nhyperlaunch=true\n\n[filters]\nparents_only=false"   # no last line end
    assert ws.set_text(text, "last") == (
        "[exe info]\nhyperlaunch=true\n\n[filters]\nparents_only=false\n"
        "\n[navigation]\nrandom_game=false\nuse_last_game=true\n")
    assert ws.set_text("", "random") == "[navigation]\r\nrandom_game=true\r\nuse_last_game=false\r\n"


def test_set_text_adds_a_key_to_a_last_section_with_no_line_end():
    assert ws.set_text("[navigation]\nrandom_game=true", "first") == (
        "[navigation]\nrandom_game=false\nuse_last_game=false\n")


@pytest.mark.parametrize("mode", ws.MODES)
def test_set_text_round_trips(mode):
    for text in (NES_INI.decode("ascii"), GENESIS_INI.decode("ascii"), "", "[wheel]\nx=1\n"):
        assert ws.read_text(ws.set_text(text, mode)).mode == mode


# ── the file ──────────────────────────────────────────────────────────────────

def test_set_wheel_start_keeps_every_other_byte_and_backs_up(cabinet):
    cfg = config_mod.load_config()
    change = ws.set_wheel_start(cabinet["nes"], "first", cfg)
    assert (change.old, change.new) == ("random", "first")
    assert cabinet["nes"].read_bytes() == NES_INI.replace(b"random_game=true", b"random_game=false")
    assert change.backup.parent == cabinet["backups"] / "HyperSpin"
    assert change.backup.name.startswith(f"{NES}.ini.") and change.backup.read_bytes() == NES_INI
    assert ws.set_wheel_start(cabinet["nes"], "first", cfg) is None          # nothing to do


def test_set_wheel_start_keeps_a_bom_and_legacy_bytes(tmp_path):
    path = tmp_path / "Wheel.ini"
    path.write_bytes(b"\xef\xbb\xbf[navigation]\r\nlast_game=Pok\xc3\xa9mon\r\nrandom_game=true\r\n")
    ws.set_wheel_start(path, "first")
    assert path.read_bytes() == (b"\xef\xbb\xbf[navigation]\r\nlast_game=Pok\xc3\xa9mon\r\n"
                                 b"random_game=false\r\nuse_last_game=false\r\n")
    path.write_bytes(b"[navigation]\r\nlast_game=Pok\xe9mon\r\nrandom_game=true\r\n")   # cp1252
    ws.set_wheel_start(path, "first")
    assert path.read_bytes() == (b"[navigation]\r\nlast_game=Pok\xe9mon\r\n"
                                 b"random_game=false\r\nuse_last_game=false\r\n")


def test_set_wheel_start_refuses_an_unknown_mode(tmp_path):
    path = tmp_path / "Wheel.ini"
    path.write_bytes(NES_INI)
    with pytest.raises(ValueError):
        ws.set_wheel_start(path, "both")
    assert path.read_bytes() == NES_INI


def test_backup_follows_the_config(tmp_path):
    path = tmp_path / "Settings" / "Wheel.ini"
    path.parent.mkdir()
    path.write_bytes(NES_INI)
    beside = ws.backup_settings_file(path, Config())
    assert beside.parent == path.parent and beside.name.startswith("Wheel.ini.")
    assert ws.backup_settings_file(path, Config(backup_before_modify=False)) is None
    assert ws.backup_settings_file(path, None) is None
    again = ws.backup_settings_file(path, Config())
    assert again != beside and again.exists()                  # never over the first one


def test_backups_are_found_for_the_ini_not_the_wheels_database(cabinet):
    cfg = config_mod.load_config()
    backup = ws.set_wheel_start(cabinet["nes"], "first", cfg).backup
    assert backup in find_sidecars(cabinet["nes"], cfg)
    xml = cabinet["hs"] / "Databases" / NES / f"{NES}.xml"
    assert backup not in find_sidecars(xml, cfg)


def test_hyperspin_running_reads_the_process_list(monkeypatch):
    from spindoctor import _win32

    class Proc:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(_win32, "list_processes", lambda: [Proc("explorer.exe"), Proc("HyperSpin.exe")])
    assert ws.hyperspin_running() is True
    monkeypatch.setattr(_win32, "list_processes", lambda: [Proc("explorer.exe")])
    assert ws.hyperspin_running() is False

    def unsupported():
        raise _win32.UnsupportedPlatform("this needs Windows")

    monkeypatch.setattr(_win32, "list_processes", unsupported)
    assert ws.hyperspin_running() is False


# ── the command ───────────────────────────────────────────────────────────────

def test_command_lists_the_main_menu_wheels(cabinet):
    result = _run("wheel-start")
    assert result.exit_code == 0, result.output
    out = unstyle(result.output)
    assert NES in out and "a random game" in out
    assert "Sega Genesis" in out and "the last game it was on" in out
    assert "No Settings Wheel" in out and "no settings file" in out
    assert "Search" not in out                                  # runs a program, not a wheel
    assert "1 last, 1 random" in out


def test_command_lists_named_wheels_in_any_case(cabinet):
    result = _run("wheel-start", "-s", NES.upper())
    assert result.exit_code == 0 and NES in result.output and "Genesis" not in result.output


def test_set_needs_the_wheels_named(cabinet):
    result = _run("wheel-start", "--set", "first")
    assert result.exit_code == 2 and "--system" in result.output
    result = _run("wheel-start", "-s", NES, "--all", "--set", "first")
    assert result.exit_code == 2 and "not both" in result.output


def test_set_is_a_dry_run_without_apply(cabinet):
    result = _run("wheel-start", "-s", NES, "--set", "first")
    assert result.exit_code == 0, result.output
    assert "would change" in result.output and "Dry run" in result.output
    assert cabinet["nes"].read_bytes() == NES_INI
    assert not cabinet["backups"].exists()


def test_set_apply_changes_the_named_wheel(cabinet):
    result = _run("wheel-start", "-s", NES, "--set", "FIRST", "--apply")
    assert result.exit_code == 0, result.output
    assert "a random game → the first game" in result.output and "1 changed" in result.output
    assert cabinet["nes"].read_bytes() == NES_INI.replace(b"random_game=true", b"random_game=false")
    assert cabinet["genesis"].read_bytes() == GENESIS_INI
    assert len(list((cabinet["backups"] / "HyperSpin").iterdir())) == 1


def test_set_all_changes_every_main_menu_wheel(cabinet):
    result = _run("wheel-start", "--all", "--set", "random", "--apply")
    assert result.exit_code == 0, result.output
    assert "1 changed, 1 already start on a random game, 1 with no settings file" in result.output
    assert ws.read_wheel_start(cabinet["genesis"]).mode == "random"
    assert cabinet["nes"].read_bytes() == NES_INI                            # already random
    assert (cabinet["settings"] / "Search.ini").read_bytes() == b"[navigation]\r\nrandom_game=true\r\n"


def test_set_refuses_while_hyperspin_runs(cabinet, monkeypatch):
    monkeypatch.setattr(ws, "hyperspin_running", lambda: True)
    result = _run("wheel-start", "-s", NES, "--set", "first", "--apply")
    assert result.exit_code == 1 and "HyperSpin is running" in result.output
    assert cabinet["nes"].read_bytes() == NES_INI
    assert _run("wheel-start", "-s", NES, "--set", "first").exit_code == 0   # a dry run is fine


def test_set_refuses_an_unknown_wheel_before_writing(cabinet):
    result = _run("wheel-start", "-s", NES, "-s", "Nintendo Entertainment Sytem", "--set", "first", "--apply")
    assert result.exit_code == 1 and "No HyperSpin settings file" in result.output
    assert cabinet["nes"].read_bytes() == NES_INI


def test_set_refuses_hyperspins_own_settings(cabinet):
    result = _run("wheel-start", "-s", "Settings", "--set", "last", "--apply")
    assert result.exit_code == 1 and "not a game wheel" in result.output
    assert (cabinet["settings"] / "Settings.ini").read_bytes() == b"[Main]\r\nUse_Last_Game=false\r\n"


# ── the shared reader ─────────────────────────────────────────────────────────

def test_overview_lists_each_wheel_once_in_order(cabinet):
    cfg = config_mod.load_config()
    rows = ws.overview(cfg)
    assert [(r.name, r.mode) for r in rows] == [
        (NES, "random"), ("Sega Genesis", "last"), ("No Settings Wheel", None)]
    assert rows[0].path == cabinet["nes"] and rows[2].path is None
    rows = ws.overview(cfg, ["sega genesis", "SEGA GENESIS", NES])      # each once, any case
    assert [(r.name, r.mode) for r in rows] == [("Sega Genesis", "last"), (NES, "random")]


def test_a_file_that_cant_be_read_is_reported_and_left(cabinet, monkeypatch):
    real = ws.read_wheel_start

    def read(path):
        if path.name == "Sega Genesis.ini":
            raise PermissionError("Access is denied")
        return real(path)

    monkeypatch.setattr(ws, "read_wheel_start", read)
    row = ws.overview(config_mod.load_config())[1]
    assert row.mode is None and "Access is denied" in row.error
    assert "can't read" in unstyle(_run("wheel-start").output)
    result = _run("wheel-start", "--all", "--set", "first", "--apply")
    assert result.exit_code == 1 and "1 changed" in unstyle(result.output)
    assert "1 failed" in unstyle(result.output)
    assert cabinet["genesis"].read_bytes() == GENESIS_INI
    assert ws.read_text(cabinet["nes"].read_text(encoding="utf-8")).mode == "first"


# ── the GUI: Starts on, in the list on Systems ────────────────────────────────

@pytest.fixture
def systems(cabinet, monkeypatch):
    """The Systems page over *cabinet*. ``ran`` has the commands, which the CLI runs here."""
    from tests.test_gui import _build_gui_for_test

    app, _tk = _build_gui_for_test(monkeypatch)
    monkeypatch.setattr(app, "_run_background", lambda work, done, _error: done(work()))
    app.ran = []

    def run(_binary, args, on_complete=None):
        app.ran.append(list(args))
        rc = _run(*args).exit_code
        if on_complete is not None:
            on_complete(rc)
        return True
    monkeypatch.setattr(app, "_run_cli", run)
    app.root.update()                       # the startup checks pick their page first
    app._refresh_systems()
    app._select_page("Systems")
    app.root.update()
    yield app
    app.root.destroy()


def _table(app):
    """(system, starts on) for each row."""
    return [(app._mm_tree.set(i, "system"), app._mm_tree.set(i, "start")) for i in app._mm_tree.get_children()]


def _note(app):
    return str(app._mm_note.cget("text"))


def test_gui_table_shows_and_sets_where_wheels_start(systems, cabinet, monkeypatch):
    app = systems
    assert _table(app) == [(NES, "Random game"), ("Sega Genesis", "Last game it was on"),
                           ("Search", "–"), ("No Settings Wheel", "No settings file")]

    # Nothing is written before Save changes. What can't be set is named.
    prompts = []
    monkeypatch.setattr(app, "_flash_validation", prompts.append)
    app._ws_choose("first")
    assert "Pick one or more systems" in prompts[-1]
    app._mm_pick_all()
    app._ws_choose("first")
    assert "Search and No Settings Wheel" in prompts[-1]
    assert _table(app)[:2] == [(NES, "First game, not saved"), ("Sega Genesis", "First game, not saved")]
    assert app.ran == [] and _note(app) == "2 unsaved changes"
    app._mm_pick_rows(["Sega Genesis"])
    app._ws_choose("last")                  # what it is now: nothing to save for it
    assert _note(app) == "1 unsaved change"
    app._ws_choose("random")

    # Apply changes off: a preview, no question, and the choices stay.
    app._mm_save()
    assert app.ran == [["wheel-start", "-s", NES, "--set", "first"],
                       ["wheel-start", "-s", "Sega Genesis", "--set", "random"]]
    assert _note(app) == "2 unsaved changes" and cabinet["nes"].read_bytes() == NES_INI

    # Apply changes on: it asks first, and No runs nothing.
    app._global_apply_var.set(True)
    asked = []
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _t, msg: asked.append(msg) or False)
    app._mm_save()
    assert len(app.ran) == 2
    assert f"the first game: {NES}" in asked[-1] and "a random game: Sega Genesis" in asked[-1]
    assert "Close HyperSpin first" in asked[-1]
    monkeypatch.setattr(app.messagebox, "askyesno", lambda *_a: True)
    app._mm_save()
    assert app.ran[2:] == [step + ["--apply"] for step in app.ran[:2]]
    assert _table(app)[:2] == [(NES, "First game"), ("Sega Genesis", "Random game")]
    assert _note(app) == "" and app._unsaved_changes() == []


def test_gui_keeps_a_start_that_could_not_be_saved(systems, cabinet, monkeypatch):
    app = systems
    monkeypatch.setattr(app.messagebox, "askyesno", lambda *_a: True)
    monkeypatch.setattr(ws, "hyperspin_running", lambda: True)
    app._global_apply_var.set(True)
    app._mm_pick_rows([NES])
    app._ws_choose("first")
    app._mm_save()
    assert app.ran and cabinet["nes"].read_bytes() == NES_INI
    assert _table(app)[0] == (NES, "First game, not saved")


def test_gui_saves_the_order_and_the_starts_together(systems, cabinet, monkeypatch):
    app = systems
    asked = []
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _t, msg: asked.append(msg) or True)
    app._mm_pick_rows(["Sega Genesis"])
    app._mm_move_up()
    app._mm_toggle_visible()
    app._ws_choose("first")
    assert _note(app) == "3 unsaved changes"
    app._global_apply_var.set(True)
    app._mm_save()
    assert len(asked) == 1 and "Main Menu.xml" in asked[0] and "the first game: Sega Genesis" in asked[0]
    menu = (cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml").read_text(encoding="utf-8")
    assert menu.index("Sega Genesis") < menu.index(NES) and 'enabled="False"' in menu
    assert ws.read_text(cabinet["genesis"].read_text(encoding="utf-8")).mode == "first"
    assert _note(app) == ""


def test_gui_undo_takes_back_every_change(systems, monkeypatch):
    app = systems
    before = _table(app)
    app._mm_pick_rows(["Sega Genesis"])
    app._mm_move_up()
    app._mm_toggle_visible()
    app._ws_choose("first")
    asked = []
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _t, msg: asked.append(msg) or len(asked) > 1)
    app._mm_undo()
    assert "3 changes" in asked[0] and _note(app) == "3 unsaved changes"
    app._mm_undo()
    assert _table(app) == before and _note(app) == ""
    assert {app._mm_tree.set(i, "visible") for i in app._mm_tree.get_children()} == {"Yes"}


def test_gui_keeps_unsaved_changes_over_a_page_switch_and_a_refresh(systems, cabinet):
    app = systems
    app._mm_pick_rows([NES])
    app._mm_move_down()
    app._mm_toggle_visible()
    app._ws_choose("first")
    changed = _table(app)
    menu = cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml"
    menu.write_text(MAIN_MENU.replace("</menu>", '  <game name="New Wheel"/>\n</menu>')
                    .replace('  <game name="No Settings Wheel"/>\n', ""), encoding="utf-8")
    app._select_page("Setup")
    app.root.update()
    app._select_page("Systems")
    app.root.update()
    # Added and taken off elsewhere: in the list too, without losing what isn't saved.
    assert changed[0] == ("Sega Genesis", "Last game it was on") and changed[1] == (NES, "First game, not saved")
    assert _table(app) == changed[:-1] + [("New Wheel", "No settings file")]
    app._reload_changed_views()
    assert _table(app)[:3] == changed[:3] and _note(app) == "3 unsaved changes"
    assert app._mm_picked() == [NES]


def test_gui_reads_where_wheels_start_off_the_tk_thread(systems, monkeypatch):
    app = systems
    waiting = []
    monkeypatch.setattr(app, "_run_background", lambda work, done, _error: waiting.append((work, done)))
    app._ws_rows = []
    app._ws_refresh()
    app._ws_refresh()
    assert app._ws_rows == []
    (_old, show_old), (read, show) = waiting
    show(read())
    assert _table(app)[0] == (NES, "Random game")
    show_old(([], "older"))                 # finished late: the newer one stays
    assert _table(app)[0] == (NES, "Random game")


def test_gui_table_says_why_it_is_empty(systems, cabinet, monkeypatch):
    app = systems
    said = []
    monkeypatch.setattr(app, "_report_action_error", lambda *args: said.append(args))

    def empty():
        app._systems_shown()
        return app._mm_tree.get_children() == () and str(app._mm_table._empty.cget("text"))
    menu = cabinet["hs"] / "Databases" / "Main Menu" / "Main Menu.xml"
    menu.write_text("<menu><game name=", encoding="utf-8")            # cut short
    assert "Main Menu.xml can't be read" in empty() and len(said) == 1
    assert empty() and len(said) == 1                                   # said once, not on each visit
    menu.write_text("<menu></menu>", encoding="utf-8")
    assert "New system…" in empty()
    cfg = config_mod.load_config()
    cfg.hyperspin_dir = ""
    config_mod.save_config(cfg)
    assert empty() == "Set the HyperSpin folder in Setup first."


# ── the GUI: the system picked in the list on Systems ─────────────────────────

def _rest_on(app, name):
    """Pick *name* in the list and wait as long as the page does."""
    app._mm_pick_rows([name])
    app.root.update()
    if app._systems_pick_job is not None:
        app.root.after_cancel(app._systems_pick_job)
        app._use_picked_system(name)
    app.root.update()


def test_gui_the_panel_and_the_sidebar_follow_the_picked_row(systems, cabinet, monkeypatch):
    app = systems
    for name in (NES, "Sega Genesis", "Atari 2600"):
        (cabinet["hs"] / "Databases" / name).mkdir(exist_ok=True)
        (cabinet["hs"] / "Databases" / name / f"{name}.xml").write_text("<menu/>", encoding="utf-8")
    app._refresh_systems()
    # A system that isn't on the menu is listed below the ones that are.
    assert _table(app)[-1] == ("Atari 2600, not on the menu", "")
    app._mm_pick_rows(["Sega Genesis"])
    app.root.update()
    assert app._current_system_var.get() != "Sega Genesis"      # the arrow keys may go on
    _rest_on(app, "Sega Genesis")
    assert app._current_system_var.get() == app._ovr_system_var.get() == "Sega Genesis"
    assert app._ovr_fold.title == "Settings for Sega Genesis"
    _rest_on(app, "Atari 2600")
    assert app._current_system_var.get() == "Atari 2600"
    assert str(app._mm_on_menu_btn.cget("text")) == "Put on menu"
    # And the other way around.
    app._current_system_var.set(NES)
    app._push_current_system()
    app.root.update()
    assert app._mm_picked() == [NES] and app._systems_pick_job is None
    assert str(app._mm_on_menu_btn.cget("text")) == "Take off menu"
    # Only on the menu, with no folders: this page's own panel alone follows it.
    _rest_on(app, "Search")
    assert app._ovr_system_var.get() == "Search" and app._current_system_var.get() == NES


def test_gui_puts_systems_on_the_menu_and_takes_them_off(systems, cabinet, monkeypatch):
    app = systems
    (cabinet["hs"] / "Databases" / "Atari 2600").mkdir()
    (cabinet["hs"] / "Databases" / "Atari 2600" / "Atari 2600.xml").write_text("<menu/>", encoding="utf-8")
    app._refresh_systems()
    asked = []
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _t, msg: asked.append(msg) or True)
    app._global_apply_var.set(True)
    app._mm_pick_rows(["Atari 2600"])
    app._mm_put_on_or_take_off()
    app._systems_shown()
    assert app._mm_entry("Atari 2600") and "Put 'Atari 2600' on the main menu?" in asked[-1]
    app._mm_pick_rows(["Atari 2600", "Search"])
    app._mm_put_on_or_take_off()
    app._systems_shown()
    assert app.ran[-2:] == [["mainmenu", "remove", "Search", "--apply"], ["mainmenu", "remove", "Atari 2600", "--apply"]]
    assert "Take 'Search' and 'Atari 2600' off the main menu?" in asked[-1]
    assert app._mm_entry("Atari 2600") is None and app._mm_entry("Search") is None


def test_gui_sorts_only_what_is_saved(systems, monkeypatch):
    app = systems
    prompts = []
    monkeypatch.setattr(app, "_flash_validation", prompts.append)
    app._mm_pick_rows([NES])
    app._mm_move_down()
    app._run_mainmenu_sort("alpha")
    assert app.ran == [] and "1 unsaved change" in prompts[-1]
    monkeypatch.setattr(app.messagebox, "askyesno", lambda *_a: True)
    app._mm_undo()
    app._run_mainmenu_sort("year")
    assert app.ran == [["mainmenu", "sort", "year"]]


def test_gui_saves_names_and_window_titles_of_a_system(systems, cabinet, monkeypatch):
    """Only the CLI had these."""
    app = systems
    rl = cabinet["hs"].parent / "rl" / "Settings" / NES
    rl.mkdir(parents=True)
    (rl / "Emulators.ini").write_text("[ROMS]\nDefault_Emulator=Nestopia\n", encoding="utf-8")
    cfg = config_mod.load_config()
    cfg.rocketlauncher_dir = str(cabinet["hs"].parent / "rl")
    config_mod.save_config(cfg)
    _rest_on(app, NES)
    app._load_system_override()
    assert app._ovr_title_emulator_var.get() == "Nestopia"
    app._ovr_launchbox_var.set("Nintendo Entertainment System; Nintendo Famicom Disk System")
    app._ovr_libretro_var.set("Nintendo - Nintendo Entertainment System")
    app._ovr_title_var.set("Nestopia UE")
    assert any("window title of Nestopia" in line for line in app._unsaved_changes())
    app._save_system_override()
    assert app._unsaved_changes() == []
    saved = config_mod.load_config()
    assert saved.system_overrides[NES] == {
        "launchbox_platform": ["Nintendo Entertainment System", "Nintendo Famicom Disk System"],
        "libretro_system": "Nintendo - Nintendo Entertainment System"}
    assert saved.emulator_window_titles == {"Nestopia": "Nestopia UE"}
    assert app._ovr_launchbox_var.get() == "Nintendo Entertainment System; Nintendo Famicom Disk System"

    app._ovr_title_var.set("")
    app._ovr_launchbox_var.set("")
    app._save_system_override()
    saved = config_mod.load_config()
    assert saved.emulator_window_titles == {} and "launchbox_platform" not in saved.system_overrides[NES]

    asked = []
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _t, msg: asked.append(msg) or True)
    app._clear_system_override()
    assert NES in asked[-1] and NES not in config_mod.load_config().system_overrides
    assert app._ovr_libretro_var.get() == ""
    app.ran.clear()
    app._clear_system_override()                # nothing left to clear
    assert app.ran == []
