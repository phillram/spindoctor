"""`install-tools` / `uninstall-tools --tool`: each helper picked on its own.

`install-tools` used to write the four Refresh helpers as one bundle.  Now it
writes only the helpers ``--tool`` names (and lists them when none is
given), leaves helpers an earlier run installed alone, and keeps the rest of
a wheel's PCLauncher module INI byte for byte.  `uninstall-tools --tool`
removes just those helpers; `doctor`'s fix names the helpers to re-install;
the GUI shows the same list as a checklist.

Every test builds its own cabinet under tmp_path.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import health
from spindoctor import toolkit_helpers as th
from spindoctor.cli import cli
from spindoctor.config import Config
from spindoctor.database import HyperspinDatabase
from spindoctor.rocketlauncher import strip_toolkit_sections, write_toolkit_module_ini

REFRESH = ("Refresh Favorites", "Refresh Recently Played", "Refresh Most Played", "Refresh All")


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    config_mod.reset_override_cache()
    hs = tmp_path / "hyperspin"
    rl = tmp_path / "rocketlauncher"
    for d in (tmp_path / "roms", hs / "Databases" / "Toolkit", hs / "Media", rl / "Settings"):
        d.mkdir(parents=True)
    (hs / "Databases" / "Toolkit" / "Toolkit.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<menu></menu>\n', encoding="utf-8")
    config_mod.save_config(Config(
        roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield {"hs": hs, "rl": rl,
           "menu": rl / "Modules" / "HyperLaunch" / "Tools" / "spindoctor",
           "pcl": rl / "Modules" / "PCLauncher" / "Toolkit",
           "module": rl / "Modules" / "PCLauncher" / "Toolkit.ini",
           "db": hs / "Databases" / "Toolkit" / "Toolkit.xml"}
    config_mod.reset_override_cache()


def _run(*args):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


def _games(cab):
    db = HyperspinDatabase("Toolkit", cab["db"])
    db.load()
    return set(db.games())


# ── the helper list ──────────────────────────────────────────────────────────

def test_every_helper_has_a_unique_name_and_key():
    names = [h.name for h in th.HELPERS]
    assert len(set(names)) == len(names)
    assert len({h.key for h in th.HELPERS}) == len(names)
    assert names[:4] == list(REFRESH)
    assert th.find("Refresh All").key == "refresh-all"
    assert all(h.summary and h.body for h in th.HELPERS)
    assert th.ALL_NAMES == set(names) | {"Reset Button Lights"}
    assert "Refresh Both" not in th.ALL_NAMES
    assert not set(th.MERGED) & set(names)
    assert th.replaced_by(["Refresh All"]) == []
    assert th.replaced_by(["Restart Button Lights"]) == ["Reset Button Lights"]


def test_pick_takes_keys_names_commas_and_repeats_in_list_order():
    picked = th.pick(["refresh-all", "Refresh Favorites, refresh_most_played", "REFRESH-ALL"])
    assert [h.name for h in picked] == ["Refresh Favorites", "Refresh Most Played", "Refresh All"]
    assert th.pick([]) == [] and th.pick([" , "]) == []


def test_pick_names_every_unknown_value():
    with pytest.raises(ValueError) as exc:
        th.pick(["refresh-all,refresh-everything", "Refresh Both"])
    assert "refresh-everything" in str(exc.value) and "Refresh Both" in str(exc.value)


def test_tool_option_round_trips_through_pick():
    option = th.tool_option(th.HELPERS)
    assert option.startswith("--tool ") and " " not in option[len("--tool "):]
    assert th.pick([option[len("--tool "):]]) == list(th.HELPERS)


# ── install-tools ────────────────────────────────────────────────────────────

def test_no_pick_lists_the_helpers_and_writes_nothing(cabinet):
    result = _run("install-tools")
    assert result.exit_code == 2
    for h in th.HELPERS:
        assert h.key in result.output and h.name in result.output
    assert "--tool" in result.output
    assert not cabinet["menu"].exists()


def test_an_unknown_helper_stops_before_writing(cabinet):
    result = _run("install-tools", "--tool", "refresh-all,refresh-everything")
    assert result.exit_code == 2
    assert "refresh-everything" in result.output
    assert not cabinet["menu"].exists()


def test_only_the_picked_helpers_are_written(cabinet):
    result = _run("install-tools", "--tool", "refresh-all", "--apply")
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in cabinet["menu"].iterdir()) == ["Refresh All.bat"]
    assert "Refresh All.bat" in result.output


def test_repeated_and_comma_separated_picks_combine(cabinet):
    result = _run("install-tools", "--tool", "refresh-favorites", "--tool",
                  "Refresh Most Played,refresh-favorites", "--apply")
    assert result.exit_code == 0, result.output
    assert sorted(p.stem for p in cabinet["menu"].iterdir()) == ["Refresh Favorites", "Refresh Most Played"]


def test_helpers_not_picked_this_time_are_left_alone(cabinet):
    assert _run("install-tools", "--tool", ",".join(th.find(n).key for n in REFRESH), "--apply").exit_code == 0
    kept = cabinet["menu"] / "Refresh Favorites.bat"
    kept.write_bytes(b"@echo off\r\nREM edited by hand\r\n")
    assert _run("install-tools", "--tool", "refresh-all", "--apply").exit_code == 0
    assert sorted(p.stem for p in cabinet["menu"].iterdir()) == sorted(REFRESH)
    assert kept.read_bytes() == b"@echo off\r\nREM edited by hand\r\n"


def test_bat_files_end_lines_with_one_cr(cabinet):
    assert _run("install-tools", "--tool", "refresh-all,refresh-favorites", "--apply").exit_code == 0
    for bat in cabinet["menu"].iterdir():
        data = bat.read_bytes()
        assert b"\r\r\n" not in data, bat.name
        assert data.endswith(b"\r\n") and data.count(b"\n") == data.count(b"\r\n"), bat.name


def test_add_to_system_adds_only_the_picked_entries_and_keeps_earlier_ones(cabinet):
    keys = ",".join(th.find(n).key for n in REFRESH[:3])
    assert _run("install-tools", "--tool", keys, "--add-to-system", "Toolkit", "--apply").exit_code == 0
    assert _games(cabinet) == set(REFRESH[:3])
    result = _run("install-tools", "--tool", "refresh-all", "--add-to-system", "Toolkit", "--apply")
    assert result.exit_code == 0, result.output
    assert _games(cabinet) == set(REFRESH)
    module = cabinet["module"].read_text(encoding="utf-8")
    for name in REFRESH:
        assert module.count(f"[{name}]") == 1, name
    assert sorted(p.name for p in cabinet["pcl"].iterdir()) == sorted(
        [f"{n}.bat" for n in REFRESH] + [f"{n}.ini" for n in REFRESH])


def test_add_to_system_dry_run_names_only_the_picked_entries(cabinet):
    result = _run("install-tools", "--tool", "refresh-most-played", "--add-to-system", "Toolkit")
    assert result.exit_code == 0, result.output
    assert "Refresh Most Played" in result.output and "Refresh All" not in result.output
    assert _games(cabinet) == set()


# ── the PCLauncher module INI ────────────────────────────────────────────────

def test_module_ini_keeps_everything_else_byte_for_byte(tmp_path):
    rl = tmp_path / "rl"
    module = rl / "Modules" / "PCLauncher" / "Toolkit.ini"
    module.parent.mkdir(parents=True)
    head = ("\ufeff[Example]\r\nApplication=\r\n\r\n[exit]\r\nApplication=..\\Tools\\exit.exe\r\n"
            "Parameters=desktop\r\n").encode("utf-8")
    old_ours = b"[refresh all]\r\nApplication=C:\\old\\Refresh All.bat\r\n"
    kept_ours = b"[Refresh Favorites]\r\nApplication=C:\\old\\Refresh Favorites.bat\r\n"
    tail = "[caf\u00e9]\r\nApplication=..\\Tools\\caf\u00e9.exe\r\n".encode("utf-8")
    module.write_bytes(head + old_ours + kept_ours + tail)
    bat = tmp_path / "Toolkit" / "Refresh All.bat"
    write_toolkit_module_ini("Toolkit", [("Refresh All", bat)], rl)
    data = module.read_bytes()
    assert data.startswith(head + kept_ours + tail)
    added = data[len(head + kept_ours + tail):].decode("utf-8")
    assert added == f"[Refresh All]\r\nApplication={bat}\r\nWorkingFolder={bat.parent}\r\n\r\n"
    assert b"C:\\old\\Refresh All.bat" not in data


def test_module_ini_keeps_lf_newlines(tmp_path):
    rl = tmp_path / "rl"
    module = rl / "Modules" / "PCLauncher" / "Toolkit.ini"
    module.parent.mkdir(parents=True)
    module.write_bytes(b"[Gun]\nApplication=gun.exe\n")
    bat = tmp_path / "Toolkit" / "Refresh Favorites.bat"
    write_toolkit_module_ini("Toolkit", [("Refresh Favorites", bat)], rl)
    text = module.read_bytes().decode("utf-8")
    assert "\r" not in text
    assert text.startswith("[Gun]\nApplication=gun.exe\n[Refresh Favorites]\n")


def test_strip_toolkit_sections_reads_names_the_way_rocketlauncher_does():
    text = ("[Keep]\na=1\n[ Refresh All ] ; ours\nApplication=x.bat\n"
            "[REFRESH FAVORITES]\nApplication=y.bat\n[Refresh All Wheels]\nb=2\n")
    kept, found = strip_toolkit_sections(text, ["Refresh All", "Refresh Favorites"])
    assert kept == "[Keep]\na=1\n[Refresh All Wheels]\nb=2\n"
    assert found == ["Refresh All", "REFRESH FAVORITES"]


# ── uninstall-tools --tool ───────────────────────────────────────────────────

def test_uninstall_tool_removes_only_that_helper_from_the_tools_menu(cabinet):
    assert _run("install-tools", "--tool", "refresh-all,refresh-favorites", "--apply").exit_code == 0
    result = _run("uninstall-tools", "--tool", "refresh-all", "--apply")
    assert result.exit_code == 0, result.output
    assert [p.name for p in cabinet["menu"].iterdir()] == ["Refresh Favorites.bat"]


def test_uninstall_tool_from_a_wheel_removes_only_that_helper(cabinet):
    keys = ",".join(th.find(n).key for n in REFRESH)
    assert _run("install-tools", "--tool", keys, "--add-to-system", "Toolkit", "--apply").exit_code == 0
    module_before = cabinet["module"].read_bytes()
    result = _run("uninstall-tools", "--tool", "refresh-most-played", "--add-to-system", "Toolkit", "--apply")
    assert result.exit_code == 0, result.output
    assert _games(cabinet) == set(REFRESH) - {"Refresh Most Played"}
    assert not (cabinet["pcl"] / "Refresh Most Played.bat").exists()
    assert not (cabinet["pcl"] / "Refresh Most Played.ini").exists()
    assert (cabinet["pcl"] / "Refresh All.bat").exists()
    module = cabinet["module"].read_bytes()
    assert b"[Refresh Most Played]" not in module and b"[Refresh All]" in module
    kept, _found = strip_toolkit_sections(module_before.decode("utf-8"), ["Refresh Most Played"])
    assert module.decode("utf-8") == kept


def test_uninstall_without_a_pick_still_removes_every_helper(cabinet):
    assert _run("install-tools", "--tool", "refresh-all,refresh-favorites", "--apply").exit_code == 0
    assert _run("uninstall-tools", "--apply").exit_code == 0
    assert list(cabinet["menu"].iterdir()) == []


def test_install_without_a_pick_shows_a_command_that_installs(cabinet):
    result = _run("install-tools")
    assert result.exit_code == 2
    assert "refresh-favorites,refresh-recently-played --apply" in " ".join(result.output.split())


def test_uninstall_unknown_helper_exits_2(cabinet):
    result = _run("uninstall-tools", "--tool", "refresh-everything", "--apply")
    assert result.exit_code == 2 and "refresh-everything" in result.output


# ── doctor ───────────────────────────────────────────────────────────────────

def test_doctor_fix_names_the_helpers_in_that_folder(tmp_path):
    rl = tmp_path / "RocketLauncher"
    menu = rl / "Modules" / "HyperLaunch" / "Tools" / "spindoctor"
    menu.mkdir(parents=True)
    old = tmp_path / "old" / "spindoctor-gui.exe"
    for stem in ("Refresh Most Played", "Refresh All"):
        (menu / f"{stem}.bat").write_text(
            f'start "" /B /WAIT "{old}" --run-tool spindoctor-stats build-wheel --apply\r\n',
            encoding="utf-8")
    chk = health.check_refresh_helpers(Config(rocketlauncher_dir=str(rl)))
    assert chk.name == "SpinDoctor helpers"
    row = chk.children[0]
    assert row.fix == "spindoctor install-tools --tool refresh-most-played,refresh-all --apply"
    assert _picks_are_valid(row.fix)


def _picks_are_valid(fix):
    value = fix.split("--tool ", 1)[1].split(" ", 1)[0]
    return bool(th.pick([value]))


# ── the Cabinet Tools page ───────────────────────────────────────────────────

@pytest.fixture
def tools_page(monkeypatch):
    from tests.test_gui import _build_gui_for_test, _run_now

    app, _tk = _build_gui_for_test(monkeypatch)
    app.ran, app.prompts, app.asked = [], [], []
    app._run_background = _run_now
    app._cli_json = lambda _args: {"exe": "", "memory_gb": None, "can_change": False, "problem": "not set"}
    app._run_cli = lambda _bin, args, on_complete=None: app.ran.append(list(args))
    app._flash_validation = app.prompts.append
    monkeypatch.setattr(app.messagebox, "askyesno", lambda _title, text: app.asked.append(text) or True)
    app._refresh_cabinet_tools()
    yield app
    app.root.destroy()


def test_gui_checklist_passes_the_checked_helpers(tools_page):
    app = tools_page
    assert app._tools_table.tree.get_children() == tuple(h.key for h in th.WHEEL_HELPERS)
    assert app._startup_table.tree.get_children() == tuple(h.key for h in th.STARTUP_HELPERS)
    app._tools_wheel_var.set("Toolkit")
    app._install_checked_tools()  # nothing checked
    app._run_install_startup_tools()
    assert app.ran == [] and all("Check at least one tool" in prompt for prompt in app.prompts)

    for key in ("refresh-favorites", "refresh-all"):
        app._tools_table.set_checked(key, True)
    picked = ["--tool", "refresh-favorites,refresh-all"]
    on_wheel = ["--add-to-system", "Toolkit"]
    app._install_checked_tools()
    app._uninstall_checked_tools()
    # A preview needs no confirmation; a real uninstall does.
    assert app.asked == []
    app._global_apply_var.set(True)
    app._install_checked_tools()
    app._uninstall_checked_tools()
    assert app.ran == [["install-tools", *picked, *on_wheel], ["uninstall-tools", *picked, *on_wheel],
                       ["install-tools", *picked, *on_wheel, "--apply"],
                       ["uninstall-tools", *picked, *on_wheel, "--apply"]]
    assert len(app.asked) == 1 and "these 2 tools off the Toolkit wheel" in app.asked[0]


@pytest.mark.parametrize("folder, option", [("", []), ("D:/Tools", ["--output-dir", "D:/Tools"])])
def test_gui_tools_in_a_folder_can_be_uninstalled_too(tools_page, folder, option):
    """Only the CLI could take them out of the Tools-menu folder again."""
    app = tools_page
    app._tools_wheel_var.set("Toolkit")
    app._tools_where_var.set("folder")
    app._tools_outdir_var.set(folder)
    app._tools_table.set_checked("refresh-all", True)
    app._global_apply_var.set(True)
    app._install_checked_tools()
    app._uninstall_checked_tools()
    assert app.ran == [["install-tools", "--tool", "refresh-all", *option, "--apply"],
                       ["uninstall-tools", "--tool", "refresh-all", *option, "--apply"]]
    assert "HyperHQ" in app.asked[0]


def test_gui_needs_a_wheel_to_put_the_tools_on(tools_page):
    app = tools_page
    app._tools_wheel_var.set("")
    app._tools_table.set_checked("refresh-all", True)
    app._install_checked_tools()
    assert app.ran == [] and "Pick the wheel" in app.prompts[-1]
    app._tools_wheel_var.set("Maintenance (Not in wheel)")
    app._install_checked_tools()
    assert app.ran[-1][-2:] == ["--add-to-system", "Maintenance"]


def test_gui_says_what_each_tool_does_and_where_it_is(tools_page, monkeypatch):
    from spindoctor import toolkit_status

    app = tools_page
    found = {h.key: toolkit_status.NOT_INSTALLED for h in th.HELPERS}
    found["refresh-all"] = "on the Toolkit wheel"
    found["idle-tour"] = "starts with HyperSpin, but its .bat file is missing"
    asked_for = []
    monkeypatch.setattr(toolkit_status, "statuses", lambda _cfg, wheel, folder: asked_for.append(wheel) or found)
    app._tools_wheel_var.set("Toolkit")             # the statuses follow the wheel
    assert asked_for == ["Toolkit"]
    for table, helpers in ((app._tools_table, th.WHEEL_HELPERS), (app._startup_table, th.STARTUP_HELPERS)):
        for h in helpers:
            assert all(table.tree.set(h.key, column) for column in ("tool", "does", "status")), h.name
    assert app._tools_table.tree.set("refresh-all", "status") == "on the Toolkit wheel"
    assert app._tools_table.tree.item("refresh-all", "tags") == ("ok",)
    assert app._startup_table.tree.item("idle-tour", "tags") == ("warn",)
    assert "(starts with HyperSpin)" not in app._tool_description(th.pick(["hyperspin-watchdog"])[0])

    # The picked row is there in full, as the columns cut it off.
    app._startup_table.tree.selection_set("idle-tour")
    app.root.update()
    from tests.test_gui import _descendants

    lines = [str(w.cget("text")) for w in _descendants(app._startup_table.frame.master)
             if w.winfo_class() == "TLabel"]
    assert any(line.startswith("Idle Tour: While HyperSpin's idle mode runs, open random consoles")
               and line.endswith("Starts with HyperSpin, but its .bat file is missing.") for line in lines)


def test_gui_idle_tour_form_follows_an_install_and_keeps_a_failed_save(cabinet, monkeypatch, tmp_path):
    """It said "Not installed yet" after installing, and lost what was typed when a save failed."""
    from tests.test_gui import _build_gui_for_test, _run_now

    tools = tmp_path / "Tools"
    _run("install-tools", "--tool", "refresh-all", "--output-dir", str(tools), "--apply")
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._run_background = _run_now
        monkeypatch.setattr(app, "_cli_json", lambda _args: {
            "exe": "", "memory_gb": None, "can_change": False, "problem": "not set"})
        app._refresh_cabinet_tools()
        assert app._tools_outdir_var.get() == str(tools)        # kept since the last start
        assert "isn't installed yet" in app._idle_tour_file_label.cget("text")
        done = []
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, on_complete=None: done.append((args, on_complete)))
        games = app._idle_tour_vars["games_per_console"]
        games.set("7")
        app._startup_table.set_checked("idle-tour", True)
        app._run_install_startup_tools()
        cabinet["menu"].mkdir(parents=True)
        (cabinet["menu"] / "Idle Tour settings.ini").write_text("[IdleTour]\nGamesPerConsole=3\n", encoding="utf-8")
        done.pop()[1](0)
        assert app._idle_tour_file_label.cget("text").startswith("File: ") and games.get() == "7"
        app._refresh_cabinet_tools()                            # the page is shown again
        assert games.get() == "7"
        app._save_idle_tour_settings()
        done.pop()[1](1)
        assert games.get() == "7"
        app._save_idle_tour_settings()
        done.pop()[1](0)
        assert games.get() == "3"                               # what the file has

        app._run_uninstall_startup_tools()
        assert done.pop()[0] == ["uninstall-tools", "--tool", "idle-tour", "--output-dir", str(tools)]
    finally:
        app.root.destroy()


def test_gui_startup_tools_have_their_own_buttons(tools_page):
    app = tools_page
    app._tools_wheel_var.set("Toolkit")
    app._tools_outdir_var.set("")
    app._startup_table.set_checked("hyperspin-watchdog", True)
    app._install_checked_tools()             # a wheel button: not for it
    assert app.ran == [] and app.prompts

    app._run_install_startup_tools()
    app._global_apply_var.set(True)
    app._run_install_startup_tools()
    app._run_uninstall_startup_tools()
    assert app.ran == [
        ["install-tools", "--tool", "hyperspin-watchdog"],
        ["install-tools", "--tool", "hyperspin-watchdog", "--apply"],
        ["uninstall-tools", "--tool", "hyperspin-watchdog", "--apply"],
    ]
    assert len(app.asked) == 1
    app._startup_wait_var.set("5")
    app._run_install_startup_tools()
    assert app.ran.pop() == ["install-tools", "--tool", "hyperspin-watchdog",
                             "--after-intro-minutes", "5", "--apply"]
    app._startup_wait_var.set("soon")
    app._run_install_startup_tools()
    assert len(app.ran) == 3
    app._startup_wait_var.set("")

    # A wheel tool checked alone is not added to the Startup Script.
    app._startup_table.set_checked("hyperspin-watchdog", False)
    app._tools_table.set_checked("refresh-all", True)
    app._run_install_startup_tools()
    assert len(app.ran) == 3 and "Check at least one tool" in app.prompts[-1]


@pytest.mark.parametrize("gb, can_change, button, says, sends", [
    (2, True, "Let it use 4 GB", "2 GB now", []),
    (4, True, "Put it back to 2 GB", "4 GB now", ["--off"]),
    (None, False, "Let it use 4 GB", "is not there", None),
])
def test_gui_changes_how_much_memory_hyperspin_can_use(tools_page, gb, can_change, button, says, sends):
    app = tools_page
    app._cli_json = lambda args: {"exe": "D:/HyperSpin.exe", "memory_gb": gb, "can_change": can_change,
                                  "problem": "" if gb else "D:/HyperSpin.exe is not there"}
    app._refresh_hyperspin_memory()
    assert app._memory_btn.cget("text") == button and says in app._memory_label.cget("text")
    app._global_apply_var.set(True)
    app._memory_btn.invoke()
    assert app.ran == ([] if sends is None else [["toolkit", "hyperspin-4gb", *sends, "--apply"]])
