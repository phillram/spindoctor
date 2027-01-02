"""GUI logic tests use bare instances and explicit, narrow collaborators.

Real Tk remains for construction, layout, event/trace wiring, font metrics,
scrolling and Text-widget behavior. CI supplies xvfb on Linux.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import spindoctor.autostart as autostart_mod
from spindoctor import __app_name__, __version__
from spindoctor import gui


@pytest.fixture(autouse=True)
def _no_spindoctor_on_path(monkeypatch):
    """Keep a real ``spindoctor`` on PATH out of these tests.

    ``resolve_cli_command`` asks a PATH binary for its ``--version`` through
    ``subprocess.run``, once per session.  With a release's folder on PATH (a
    cabinet keeps one there for its ffmpeg), whichever test resolved a command
    first ran that program, and the tests that stand in for ``Popen`` failed
    when it was one of them.  Tests about PATH binaries set ``which`` themselves."""
    real_which = shutil.which
    monkeypatch.setattr(gui.shutil, "which",
                        lambda name, *a, **k: None if name in gui._DEV_MODULE_MAP else real_which(name, *a, **k))


_PAGE_ORDER = (
    "Setup", "Diagnostics", "Systems", "Games", "Metadata & Media", "Maintenance",
    "Custom Wheels", "Cabinet Tools", "Intro Video", "LEDBlinky", "Lightgun", "Test games", "Generate Media",
    "Backup & Restore", "Migration", "History", "Console",
)


def test_vertical_scrollbar_wires_widget_without_choosing_layout():
    from types import SimpleNamespace
    from unittest.mock import Mock

    app = object.__new__(gui._SpinDoctorGUI)
    scrollbar = Mock()
    app.ttk = SimpleNamespace(Scrollbar=Mock(return_value=scrollbar))
    parent, widget = object(), Mock()
    assert app._vertical_scrollbar(parent, widget) is scrollbar
    app.ttk.Scrollbar.assert_called_once_with(parent, orient="vertical", command=widget.yview)
    widget.configure.assert_called_once_with(yscrollcommand=scrollbar.set)
    scrollbar.pack.assert_not_called()
    scrollbar.grid.assert_not_called()


# ─── main() argument handling ─────────────────────────────────────────────────

def test_main_version_prints_and_exits_zero(capsys):
    rc = gui.main(["--version"])
    assert rc == 0
    out = capsys.readouterr().out
    assert __version__ in out
    assert __app_name__ in out


def test_main_help_prints_usage(capsys):
    rc = gui.main(["--help"])
    assert rc == 0
    assert "spindoctor-gui" in capsys.readouterr().out


def test_main_unknown_arg_returns_2(capsys):
    rc = gui.main(["--no-such-flag"])
    assert rc == 2
    assert "Unknown argument" in capsys.readouterr().err


# ─── resolve_cli_command ──────────────────────────────────────────────────────

def test_resolve_unknown_binary_raises():
    with pytest.raises(ValueError):
        gui.resolve_cli_command("not-a-real-binary")


def test_resolve_dev_install_falls_back_to_module(monkeypatch):
    """Without a frozen exe and without the binary on PATH, we should
    invoke the underlying module via `python -m`. This is the default
    code path for `pip install -e .` developer setups and for the
    headless CI smoke test."""
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(gui.shutil, "which", lambda _name: None)

    argv = gui.resolve_cli_command("spindoctor")
    assert argv[0] == sys.executable
    assert argv[1:] == ["-m", "spindoctor.cli"]


def test_resolve_dev_install_prefers_path_binary(monkeypatch, tmp_path):
    """If a real `spindoctor` is on PATH (e.g. installed via `pip install`
    rather than `-e .`), we should use it instead of falling back to
    `python -m` — both work, but the installed entry point is closer to
    what an end-user would invoke."""
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    fake = tmp_path / "spindoctor"
    fake.write_text("#!/bin/sh\necho ok\n")
    monkeypatch.setattr(gui.shutil, "which",
                        lambda name: str(fake) if name == "spindoctor" else None)
    monkeypatch.setattr(gui, "_path_binary_matches", lambda path: path == str(fake))

    argv = gui.resolve_cli_command("spindoctor")
    assert argv == [str(fake)]


def test_resolve_dev_install_skips_another_versions_path_binary(monkeypatch, tmp_path):
    """An older release's spindoctor.exe on PATH (left by a v3 install, or put
    there for its ffmpeg) lacks newer commands: the GUI's buttons then failed
    with "No such command". Its own code runs instead."""
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    old = tmp_path / "spindoctor.exe"
    old.write_bytes(b"")
    monkeypatch.setattr(gui.shutil, "which", lambda name: str(old) if name == "spindoctor" else None)
    gui._path_binary_matches.cache_clear()
    reported = []

    def run(argv, **kwargs):
        reported.append(argv)
        return _fake_completed(stdout="spindoctor, version 0.0.1\n")

    monkeypatch.setattr(gui.subprocess, "run", run)
    try:
        assert gui.resolve_cli_command("spindoctor") == [sys.executable, "-m", "spindoctor.cli"]
        gui.resolve_cli_command("spindoctor")
        assert reported == [[str(old), "--version"]]                     # asked once
        monkeypatch.setattr(gui.subprocess, "run",
                            lambda argv, **kw: _fake_completed(stdout=f"spindoctor, version {gui.__version__}\n"))
        gui._path_binary_matches.cache_clear()
        assert gui.resolve_cli_command("spindoctor") == [str(old)]         # the same version is used
        monkeypatch.setattr(gui.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
        gui._path_binary_matches.cache_clear()
        assert gui.resolve_cli_command("spindoctor")[0] == sys.executable  # can't say: not used
    finally:
        gui._path_binary_matches.cache_clear()


def test_resolve_frozen_ignores_stale_sibling(monkeypatch, tmp_path):
    """Always invoke the embedded worker, never an obsolete sibling."""
    fake_gui_exe = tmp_path / "spindoctor-gui"
    fake_gui_exe.write_bytes(b"")
    sibling = tmp_path / ("spindoctor.exe" if sys.platform == "win32" else "spindoctor")
    sibling.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_gui_exe))

    argv = gui.resolve_cli_command("spindoctor")
    assert argv == [str(fake_gui_exe), "--run-tool", "spindoctor"]


def test_resolve_frozen_needs_no_sibling_or_path(monkeypatch, tmp_path):
    """A frozen GUI is independently portable."""
    fake_gui_exe = tmp_path / "spindoctor-gui"
    fake_gui_exe.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_gui_exe))
    monkeypatch.setattr(gui.shutil, "which", lambda _: pytest.fail("must not consult PATH"))
    assert gui.resolve_cli_command("spindoctor-fav") == [
        str(fake_gui_exe), "--run-tool", "spindoctor-fav",
    ]


# ─── probe_cli_version / stale wheel-builder detection ────────────────────────

def _fake_completed(stdout="", stderr=""):
    import types
    return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=0)


def test_probe_cli_version_parses_reported_semver(monkeypatch):
    monkeypatch.setattr(gui, "resolve_cli_command", lambda _name: ["fake-bin"])
    monkeypatch.setattr(
        gui.subprocess, "run",
        lambda *a, **k: _fake_completed(
            stdout="spindoctor-recent (SpinDoctor) version 2.14.0\n"),
    )
    assert gui.probe_cli_version("spindoctor-recent") == "2.14.0"


def test_probe_cli_version_none_when_binary_missing(monkeypatch):
    def _raise(_name):
        raise gui.CliNotFoundError("nope")
    monkeypatch.setattr(gui, "resolve_cli_command", _raise)
    assert gui.probe_cli_version("spindoctor-recent") is None


def test_probe_cli_version_none_on_subprocess_error(monkeypatch):
    monkeypatch.setattr(gui, "resolve_cli_command", lambda _name: ["fake-bin"])

    def _boom(*a, **k):
        raise OSError("cannot exec")
    monkeypatch.setattr(gui.subprocess, "run", _boom)
    assert gui.probe_cli_version("spindoctor-recent") is None


def test_probe_cli_version_none_when_no_version_string(monkeypatch):
    # An older build predating --version prints usage/error with no X.Y.Z —
    # None, which callers treat as a mismatch.
    monkeypatch.setattr(gui, "resolve_cli_command", lambda _name: ["fake-bin"])
    monkeypatch.setattr(
        gui.subprocess, "run",
        lambda *a, **k: _fake_completed(
            stderr="usage: spindoctor-recent [-h] {rebuild,list,clear} ...\n"),
    )
    assert gui.probe_cli_version("spindoctor-recent") is None


# ─── _confirm_wheel_binary_versions (stale-builder guard) ─────────────────────

def _fake_version_gui(askyesno_answer):
    """Minimal stand-in for _SpinDoctorGUI carrying just what the guard uses."""
    import types
    appended: list[str] = []
    asked: list[str] = []

    def _askyesno(_title, message):
        asked.append(message)
        return askyesno_answer

    return types.SimpleNamespace(
        messagebox=types.SimpleNamespace(askyesno=_askyesno),
        _append_output=appended.append,
        _appended=appended,
        _asked=asked,
    )


def test_confirm_versions_proceeds_silently_when_all_match(monkeypatch):
    monkeypatch.setattr(gui, "probe_cli_version", lambda _name: __version__)
    fake = _fake_version_gui(True)
    ok = gui._SpinDoctorGUI._confirm_wheel_binary_versions(
        fake, ["spindoctor-recent", "spindoctor-stats"])
    assert ok is True
    assert fake._asked == []  # no dialog when every builder matches


def test_confirm_versions_warns_and_cancels_on_mismatch(monkeypatch):
    monkeypatch.setattr(
        gui, "probe_cli_version",
        lambda name: "2.9.0" if name == "spindoctor-recent" else __version__)
    fake = _fake_version_gui(False)  # user declines
    ok = gui._SpinDoctorGUI._confirm_wheel_binary_versions(
        fake, ["spindoctor-recent", "spindoctor-stats"])
    assert ok is False
    assert any("2.9.0" in m for m in fake._asked)
    assert any("canceled" in msg.lower() for msg in fake._appended)


def test_confirm_versions_warns_when_version_undeterminable(monkeypatch):
    # None (old build / unprobeable) is treated as a mismatch.
    monkeypatch.setattr(gui, "probe_cli_version", lambda _name: None)
    fake = _fake_version_gui(True)  # user proceeds anyway
    ok = gui._SpinDoctorGUI._confirm_wheel_binary_versions(fake, ["spindoctor-fav"])
    assert ok is True
    assert any("could not be determined" in m for m in fake._asked)


# ─── Backup tab presets ───────────────────────────────────────────────────────

def test_backup_components_match_cli_components():
    """The Backup tab's checklist must stay in sync with `backup.ALL_COMPONENTS`
    or the GUI will silently omit (or invent) components when building
    `--include`."""
    from spindoctor import backup as backup_mod
    gui_keys = tuple(key for key, _desc in gui._BACKUP_COMPONENTS)
    assert gui_keys == tuple(backup_mod.ALL_COMPONENTS)


@pytest.fixture
def backup_gui(monkeypatch, tmp_path, config_home):
    """Opens the Backup & Restore page, with the real CLI behind its lookups and a stand-in for its runs."""
    opened = []

    def open_page(**options):
        from click.testing import CliRunner
        from spindoctor.cli import cli

        app, _tk = _build_gui_for_test(monkeypatch)
        opened.append(app)

        def cli_json(args, timeout=30):
            result = CliRunner().invoke(cli, args)
            if result.exit_code:
                raise RuntimeError(result.output)
            return json.loads(result.output)

        monkeypatch.setattr(app, "_cli_json", cli_json)
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._run_cli = Mock()
        app._flash_validation = Mock()
        app.messagebox = SimpleNamespace(askyesno=Mock(return_value=options.get("answer", True)),
                                         showerror=Mock(), showinfo=Mock())
        app._ensure_page_built("Backup & Restore")
        app._backup_target_var.set(str(tmp_path / "out"))
        app._global_apply_var.set(options.get("apply", True))
        app.root.update()       # the work put off until the window is up
        app._refresh_backup_page()
        app._run_cli.reset_mock()
        return app

    yield open_page
    for app in opened:
        app.root.destroy()


def _backed_up(config_home, monkeypatch, tmp_path, parts=("roms", "emulators")):
    """A backup to restore."""
    from spindoctor import backup, config

    monkeypatch.setattr(backup, "CONFIG_DIR", config_home)
    for path in ("Emulators/mame.exe", "ROMs/pacman.zip"):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("saved")
    cfg = config.Config(emulators_dir=str(tmp_path / "Emulators"), roms_dir=str(tmp_path / "ROMs"))
    config.save_config(cfg)
    return backup.apply_backup(backup.plan_backup(cfg, tmp_path / "out", list(parts)), cfg)


def _rows(table):
    return [tuple(str(value) for value in table.tree.item(iid, "values")) for iid in table.tree.get_children()]


def _restore_window(app):
    app._open_restore()
    app.root.update()
    return app._restore_window


def test_the_backups_list_fills_itself_and_keeps_your_pick(monkeypatch, tmp_path, config_home, backup_gui):
    root = _backed_up(config_home, monkeypatch, tmp_path)
    cut_off = root.with_name("spindoctor-backup-20300101_081500")
    cut_off.mkdir()
    old = root.with_name("spindoctor-backup-20200101_000000-weekly")
    old.mkdir()
    (old / "manifest.json").write_text('{"items": []}')
    app = backup_gui()

    assert list(app._backup_entries) == [str(cut_off), str(root), str(old)]
    made, note, contains, _size, status = zip(*_rows(app._backup_table))
    assert made[0] == gui._when_text("2030-01-01 08:15") and made[1].startswith("Today ")
    assert note == ("", "", "weekly")
    assert contains[1] == "Games (ROMs) and Emulators"
    assert status == ("Not finished", "Complete", "Not checked")
    assert app._picked_backup()["path"] == str(root)        # the newest whole one

    app._pick_backup(str(cut_off))
    app.root.update()
    assert "cut off" in app._backup_note_label.cget("text")
    app._list_backups()
    assert app._picked_backup()["path"] == str(cut_off)     # your own pick stays
    app._open_restore()
    assert "can't be restored" in app.messagebox.showerror.call_args.args[1]

    app._backup_target_var.set(str(tmp_path / "empty"))
    app._list_backups()
    assert app._picked_backup() is None
    assert "No backups in" in app._backup_table._empty.cget("text")


def test_back_up_now_backs_up_what_is_chosen(monkeypatch, tmp_path, config_home, backup_gui):
    root = _backed_up(config_home, monkeypatch, tmp_path)
    app = backup_gui(apply=False)
    app._backup_target_var.set(f'"{tmp_path / "out"}"')     # as Windows' "Copy as path" gives it
    start = ["backup", "create", "--target", str(tmp_path / "out")]

    def ran(what):
        app._backup_what_var.set(what)
        app._show_backup_parts()
        app._run_backup_create()
        return app._run_cli.call_args.args[1]
    assert ran("small") == start + ["--include", "databases,settings"]      # a preview: no --apply
    assert ran("all") == start
    for key in ("roms", "media"):
        app._backup_component_vars[key].set(False)
    assert ran("some") == start + [
        "--include", "databases,hyperspin-app,emulators,rocketlauncher,ledblinky,settings"]
    for var in app._backup_component_vars.values():
        var.set(False)
    runs = app._run_cli.call_count
    app._run_backup_create()
    assert app._run_cli.call_count == runs and app._flash_validation.called

    app._global_apply_var.set(True)
    app._backup_label_var.set("before the move")
    assert ran("all") == start + ["--label", "before the move", "--apply"]
    newer = root.with_name("spindoctor-backup-20300101_081500")
    shutil.copytree(root, newer)
    (newer / "manifest.json").write_text(
        (root / "manifest.json").read_text().replace('"timestamp": "2', '"timestamp": "3', 1))
    app._run_cli.call_args.kwargs["on_complete"](0)
    assert app._picked_backup()["path"] == str(newer)       # the one just made
    assert app._backup_label_var.get() == ""


def test_the_sizes_are_counted_once_with_the_small_choice_first(monkeypatch, tmp_path, config_home, backup_gui):
    _backed_up(config_home, monkeypatch, tmp_path)
    app = backup_gui()
    asked, real = [], app._cli_json
    monkeypatch.setattr(app, "_cli_json", lambda args, timeout=30: asked.append(args) or real(args))
    app._backup_measured.clear()
    app._refresh_backup_page()
    app._refresh_backup_page()
    counted = [args[args.index("--include") + 1] for args in asked if args[:2] == ["backup", "create"]]
    assert counted == ["databases,settings", ",".join(key for key, _name in gui._BACKUP_COMPONENTS)]
    assert app._backup_part_boxes["roms"].cget("text") == "Games (ROMs)  (5 B)"
    assert app._backup_part_boxes["media"].cget("text") == "Artwork and videos  (0 B)"
    assert "counting" not in str([button.cget("text") for button in app._backup_what_buttons.values()])


def test_a_backup_from_elsewhere_joins_the_list(monkeypatch, tmp_path, config_home, backup_gui):
    root = _backed_up(config_home, monkeypatch, tmp_path)
    usb = tmp_path / "USB" / "spindoctor-backup-20240101_000000"
    shutil.copytree(root, usb)
    app = backup_gui()
    picked = [str(tmp_path / "ROMs"), str(usb)]
    app.filedialog = SimpleNamespace(askdirectory=lambda **_k: picked.pop(0))
    app._open_backup_elsewhere()
    assert "no SpinDoctor backup" in app._flash_validation.call_args.args[0]
    app._open_backup_elsewhere()
    assert app._picked_backup()["path"] == str(usb)
    app._refresh_backup_page()
    assert set(app._backup_entries) == {str(root), str(usb)}


def test_restore_over_the_backups_own_folder_says_to_move_it(monkeypatch, tmp_path, config_home, backup_gui):
    root = _backed_up(config_home, monkeypatch, tmp_path)
    root.rename(tmp_path / "Emulators" / root.name)
    app = backup_gui()
    app._backup_target_var.set(str(tmp_path / "Emulators"))
    app._list_backups()
    window = _restore_window(app)
    window._restore()
    message = app.messagebox.showerror.call_args.args[1]
    assert "emulators" in message and "Move the backup" in message
    app._run_cli.assert_not_called()


def test_the_restore_window_says_what_each_part_replaces(monkeypatch, tmp_path, config_home, backup_gui):
    _backed_up(config_home, monkeypatch, tmp_path)
    (tmp_path / "Emulators" / "mame.exe").write_text("changed since")
    (tmp_path / "Emulators" / "hiscore.dat").write_text("only here")
    app = backup_gui(apply=False)
    window = _restore_window(app)
    assert [row[1:] for row in _rows(window.table)] == [
        ("Games (ROMs)", "5 B", "1 file, 0 changed", str(tmp_path / "ROMs")),
        ("Emulators", "5 B", "1 file, 1 changed", str(tmp_path / "Emulators"))]
    window.table.tree.selection_set("emulators")
    app.root.update()
    assert "Keeps 1 file the backup doesn't have" in window._detail.cget("text")
    assert not window._keep_box.winfo_manager()     # SpinDoctor's settings aren't in this one
    app._picked_backup()["left_out"] = ["D:/More: Saturn's games are there"]
    texts = [w.cget("text") for w in _descendants(_restore_window(app).win) if w.winfo_class() == "TLabel"]
    assert "Never in it:\nD:/More: Saturn's games are there" in texts
    window = app._restore_window

    window._restore()
    args = app._run_cli.call_args.args[1]
    assert "--apply" not in args and "--include" not in args
    app.messagebox.askyesno.assert_not_called()
    assert window.win.winfo_exists()        # to restore the same once Apply changes is on
    window.table.set_checked("roms", False)
    window.table.set_checked("emulators", False)
    window._checked()
    assert "disabled" in window.button.state()


@pytest.mark.parametrize("answer", [True, False])
def test_restore_question_names_what_will_be_restored(monkeypatch, tmp_path, config_home, backup_gui, answer):
    _backed_up(config_home, monkeypatch, tmp_path)
    (tmp_path / "Emulators" / "mame.exe").write_text("changed since")
    (tmp_path / "Emulators" / "hiscore.dat").write_text("only here")
    app = backup_gui(answer=answer)
    window = _restore_window(app)
    window.table.set_checked("roms", False)

    window._restore()

    question = app.messagebox.askyesno.call_args.args[1]
    parts = [line for line in question.splitlines() if line.startswith("•")]
    assert parts == [f"• Emulators, to {tmp_path / 'Emulators'}: replaces 1 file (not the same as the "
                     "backup's: 1), keeps 1 file the backup doesn't have"]
    assert "because you left them out: Games (ROMs)" in question
    assert "can't be brought back" in question
    assert app._run_cli.called is answer
    assert bool(window.win.winfo_exists()) is not answer
    if answer:
        args = app._run_cli.call_args.args[1]
        assert args[-1] == "--apply" and args[args.index("--include") + 1] == "emulators"


def test_the_restore_question_says_ledblinkys_files_are_saved_first():
    plan = {"backup": "E:/Backups/one", "status": "complete", "status_note": "", "skipped": [], "not_chosen": [],
            "notes": [], "saved_first": ["ledblinky"],
            "parts": [{"component": "ledblinky", "to": "C:/LEDBlinky", "replaced": 3, "changed": 1, "newer": 0,
                       "kept": 0}]}
    question = gui._SpinDoctorGUI._restore_question(plan)
    assert "The files of LEDBlinky are saved first, as a new backup beside this one." in question
    assert "Replaced files can't" in gui._SpinDoctorGUI._restore_question({**plan, "saved_first": []})


def test_a_restore_goes_to_the_folders_in_use_now_unless_you_say_otherwise(monkeypatch, tmp_path, config_home,
                                                                           backup_gui):
    from spindoctor.config import load_config, save_config

    _backed_up(config_home, monkeypatch, tmp_path)
    (tmp_path / "New").mkdir()
    moved = load_config()
    moved.roms_dir = str(tmp_path / "New")
    save_config(moved)
    app = backup_gui(apply=False)
    window = _restore_window(app)

    def goes_to():
        return [row[-1] for row in _rows(window.table)]
    assert goes_to() == [str(tmp_path / "New"), str(tmp_path / "Emulators")]
    window._restore()
    assert "--use-current-paths" in app._run_cli.call_args.args[1]
    window._where.set("then")
    window._look_up()
    assert goes_to() == [str(tmp_path / "ROMs"), str(tmp_path / "Emulators")]
    window._restore()
    assert "--use-current-paths" not in app._run_cli.call_args.args[1]


def test_a_restore_keeps_favorites_added_since_unless_you_say_otherwise(monkeypatch, tmp_path, config_home,
                                                                        backup_gui):
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "favorites.json").write_text("{}")
    _backed_up(config_home, monkeypatch, tmp_path, parts=("roms", "settings"))
    (config_home / "favorites.json").write_text('{"added": "since"}')
    os.utime(config_home / "favorites.json", (4e9, 4e9))
    app = backup_gui()
    window = _restore_window(app)
    assert "favorites.json" in window._keep_box.cget("text")
    window._restore()
    assert "--keep-newer" in app._run_cli.call_args.args[1]
    assert "keeps 1 file newer than the backup's" in app.messagebox.askyesno.call_args.args[1]

    window = _restore_window(app)
    window._keep_newer.set(False)
    window._look_up()
    window._restore()
    assert "--keep-newer" not in app._run_cli.call_args.args[1]
    assert "newer" not in app.messagebox.askyesno.call_args.args[1]


def test_restore_is_asked_about_once(monkeypatch, tmp_path, config_home, backup_gui):
    """Comparing the files can take minutes, time enough to click again or start something else."""
    _backed_up(config_home, monkeypatch, tmp_path)
    app = backup_gui()
    window = _restore_window(app)
    app._run_background = Mock()
    app._refused_as_busy = Mock(return_value=True)
    window._restore()
    app._run_background.assert_not_called()

    app._refused_as_busy.return_value = False
    window._restore()
    window._restore()
    app._run_background.assert_called_once()
    _work, done, _failed = app._run_background.call_args.args
    done(None)
    window._restore()
    assert app._run_background.call_count == 2


def test_enter_in_the_backup_folder_reads_it_once(monkeypatch, tmp_path, backup_gui):
    app = backup_gui()
    waiting = {}
    monkeypatch.setattr(app.root, "after", lambda _ms, run: waiting.update(typed=run) or "typed")
    monkeypatch.setattr(app.root, "after_cancel", waiting.pop)
    app._backup_target_var.set(str(tmp_path / "other"))
    assert list(waiting) == ["typed"]
    app._backup_folder_changed()        # what Enter does, before the typing has settled
    assert waiting == {}


def test_the_restore_window_looks_one_thing_up_at_a_time(monkeypatch, tmp_path, config_home, backup_gui):
    _backed_up(config_home, monkeypatch, tmp_path, parts=("roms", "settings"))
    app = backup_gui()
    later = _Later(monkeypatch, app)
    window = _restore_window(app)
    assert "counting" in str(_rows(window.table))
    window._keep_newer.set(False)
    window._look_up()
    assert len(later.jobs) == 1
    later.finish()                      # the answer for the old choice isn't shown
    assert "counting" in str(_rows(window.table)) and len(later.jobs) == 1
    window.close()
    later.finish()                      # and an answer after the window closed does no harm
    assert later.jobs == []


def test_restore_that_cant_be_looked_up_shows_why_and_changes_nothing(monkeypatch, tmp_path, config_home, backup_gui):
    root = _backed_up(config_home, monkeypatch, tmp_path)
    app = backup_gui()
    shutil.rmtree(root)     # the drive was unplugged, say
    window = _restore_window(app)
    assert "couldn't be looked up" in window._notes.cget("text")
    window._restore()
    app.messagebox.askyesno.assert_not_called()
    assert app._run_cli.call_args.args[1] == ["backup", "restore", "--backup", str(root), "--overwrite"]


def test_undo_lists_copies_and_puts_each_kind_back(monkeypatch, tmp_path, config_home, backup_gui):
    from spindoctor.config import Config, save_config

    menu = tmp_path / "HyperSpin" / "Databases" / "Main Menu" / "Main Menu.xml"
    menu.parent.mkdir(parents=True)
    menu.write_text("<menu/>")
    bak = menu.with_name("Main Menu.20260105_201000.bak")
    bak.write_text("<menu/>")
    lost = tmp_path / "out" / "HyperSpin" / "Gone.20260104_201000.bak"      # there is no Gone.xml
    lost.parent.mkdir(parents=True)
    lost.write_text("<menu/>")
    reset = tmp_path / "out" / "scrub-20260103_201000"
    reset.mkdir()
    led = {"kind": "ledblinky", "path": str(tmp_path / "led"), "file": "", "what": "LEDBlinky's files",
           "when": "2026-01-02T20:10:00", "size": 1}
    save_config(Config(hyperspin_dir=str(tmp_path / "HyperSpin"), backup_dir=str(tmp_path / "out")))
    app = backup_gui(apply=False)
    assert _rows(app._undo_table) == [
        (gui._when_text("2026-01-05 20:10"), "Main Menu"), (gui._when_text("2026-01-04 20:10"), "Gone")]
    app._undo_copies.update({str(reset): {**led, "kind": "reset", "path": str(reset), "what": "Your favorites"},
                             led["path"]: led})
    app._undo_table.fill([(path, ("", copy["what"])) for path, copy in app._undo_copies.items()])

    def put_back(path):
        app._run_cli.reset_mock()
        app._undo_table.tree.selection_set(str(path))
        app._put_copy_back()
        return app._run_cli.call_args.args[1] if app._run_cli.called else None
    expected = {
        bak: ["backup", "sidecar", "restore", str(menu), "--from", str(bak)],
        reset: ["scrub-restore", str(reset)],
        led["path"]: ["backup", "restore", "--backup", led["path"], "--include", "ledblinky", "--overwrite"],
    }
    for path, args in expected.items():
        assert put_back(path) == args
    app.messagebox.askyesno.assert_not_called()         # these were previews
    assert put_back(lost) is None
    assert str(lost) in app.messagebox.showinfo.call_args.args[1]

    app._global_apply_var.set(True)
    for path, args in expected.items():
        assert put_back(path) == args + ["--apply"]
    app._mm_dirty, app._mm_refresh = True, Mock()
    put_back(bak)
    assert "aren't saved yet" in app.messagebox.askyesno.call_args.args[1]
    app._ensure_page_built("Systems")
    app._run_cli.call_args.kwargs["on_complete"](0)
    app._mm_refresh.assert_called_with(discard=True)    # its table shows the old order until then
    app.messagebox.askyesno.return_value = False
    assert put_back(bak) is None


# ─── Migrate tab presets ──────────────────────────────────────────────────────

def test_migrate_components_match_cli_components():
    """Keep the GUI's checkbox list in sync with `migrate.ALL_COMPONENTS`,
    or `--include` will reference components the CLI doesn't recognize."""
    from spindoctor import migrate as migrate_mod
    gui_keys = tuple(key for key, _desc in gui._MIGRATE_COMPONENTS)
    assert gui_keys == migrate_mod.ALL_COMPONENTS


def _migrate_gui(**options):
    """The Migration page's handlers, without its widgets."""
    app = object.__new__(gui._SpinDoctorGUI)
    names = [name for _key, name in gui._MIGRATE_COMPONENTS]
    folders = dict(zip((key for key, _name in gui._MIGRATE_COMPONENTS), names))
    app._migrate_table = SimpleNamespace(
        checked=lambda: options.get("folders", list(folders)),
        tree=SimpleNamespace(item=lambda key, _what: ("x", folders[key], f"D:\\Arcade\\{key}")))
    app._migrate_systems = SimpleNamespace(
        checked=lambda: options.get("systems", []),
        tree=SimpleNamespace(get_children=lambda: ("MAME", "NES", "Dot, Dash")))
    app._migrate_target_var = _Value(options.get("target", "E:\\NewCab"))
    for name in ("keep_source", "verify", "no_update_config", "preserve_names"):
        setattr(app, f"_migrate_{name}_var", _Value(options.get(name, False)))
    app._fix_from_var, app._fix_to_var = _Value("D:\\Arcade"), _Value('"E:\\New Cab"')
    app._global_apply_var, app._global_verbose_var = _Value(options.get("apply", False)), _Value(False)
    app.messagebox = SimpleNamespace(askyesno=Mock(return_value=options.get("answer", True)))
    app._run_cli = Mock()
    app._flash_validation = Mock()
    return app


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("picked,named,does", [
    (0, "moved Games to F:", "Move these folders back"),
    (1, "changed paths from D: to E:", "Change these paths back"),
])
def test_migrate_undo_names_the_run_before_it_starts(picked, named, does, answer):
    """Undo has no dry run, so with Apply changes off these moved files unasked. And a failed
    run was "latest", so a second click undid an older move."""
    app = _migrate_gui(answer=answer)
    app._migrate_runs = [{"name": "migrate-2.json", "run": "moved Games to F:"},
                         {"name": "fix-paths-1.json", "run": "changed paths from D: to E:"}]
    app._migrate_undo_combo = SimpleNamespace(current=lambda: picked)

    app._run_migrate_undo()

    app.messagebox.askyesno.assert_called_once()
    question = app.messagebox.askyesno.call_args.args[1]
    assert named in question and does in question
    ran = [run.args for run in app._run_cli.call_args_list]
    assert ran == ([("spindoctor", ["migrate", "--undo", app._migrate_runs[picked]["name"]])] if answer else [])


@pytest.mark.parametrize("systems,sent", [
    (["MAME", "NES", "Dot, Dash"], []), (["NES", "Dot, Dash"], ["--systems", "NES", "--systems", "Dot, Dash"])])
def test_a_copy_with_every_system_ticked_takes_the_whole_folder(systems, sent):
    """Sending every name left the settings on the emptied games folder."""
    app = _migrate_gui(systems=systems, keep_source=True)
    app._run_migrate()
    assert app._run_cli.call_args.args == (
        "spindoctor", ["migrate", "--target", "E:\\NewCab", "--keep-source", *sent])


def test_a_move_leaves_out_what_only_a_copy_can_do():
    """Ticked for a copy, then hidden by choosing Move: the systems made the CLI refuse the move."""
    app = _migrate_gui(systems=["NES"], verify=True, no_update_config=True, folders=["roms", "hyperspin"])
    app._run_migrate()
    assert app._run_cli.call_args.args[1] == [
        "migrate", "--target", "E:\\NewCab", "--include", "roms,hyperspin", "--no-update-config"]


@pytest.mark.parametrize("options,says", [
    ({"target": " "}, "new folder"), ({"folders": []}, "at least one folder")])
def test_a_move_needs_a_folder_and_a_place(options, says):
    app = _migrate_gui(**options)
    app._run_migrate()
    app._run_cli.assert_not_called()
    assert says in app._flash_validation.call_args.args[0]


@pytest.mark.parametrize("unchecked", [False, True])
def test_the_question_before_a_move_follows_the_options(unchecked):
    """It names the folders that go, that the old ones are deleted, and the way back."""
    app = _migrate_gui(apply=True, no_update_config=not unchecked, folders=["roms", "hyperspin"])

    app._run_migrate()

    title, question = app.messagebox.askyesno.call_args.args
    assert title == "Move the library?"
    assert "Games: D:\\Arcade\\roms\nHyperSpin (the whole folder): D:\\Arcade\\hyperspin\n\n" in question
    assert "old folders are deleted" in question and "Undo on this page moves everything back" in question
    assert ("SpinDoctor's settings get the new folders" in question) is unchecked
    assert "--apply" in app._run_cli.call_args.args[1]


def test_the_question_before_a_copy_says_the_originals_stay():
    app = _migrate_gui(apply=True, keep_source=True, systems=["NES"], answer=False)
    app._run_migrate()
    title, question = app.messagebox.askyesno.call_args.args
    assert title == "Copy the library?"
    assert "originals stay" in question and "only the 1 system(s) you ticked" in question
    app._run_cli.assert_not_called()


@pytest.mark.parametrize("apply,answer,sent", [(False, False, True), (True, True, True), (True, False, False)])
def test_fix_paths_previews_until_apply_changes_is_on(apply, answer, sent):
    app = _migrate_gui(apply=apply, answer=answer)
    app._run_fix_paths()
    assert app.messagebox.askyesno.called is apply
    assert [run.args[1] for run in app._run_cli.call_args_list] == (
        [["fix-paths", "--from", "D:\\Arcade", "--to", "E:\\New Cab"] + ["--apply"] * apply] if sent else [])


# ─── custom-command presets ───────────────────────────────────────────────────

def test_custom_command_presets_contains_canonical_examples():
    presets = set(gui._CUSTOM_COMMAND_PRESETS)
    # Spot-check a representative slice across each major command family
    # so the ready-made lines stay useful without enumerating every entry.
    for expected in (
        "doctor",
        "audit --all",
        "fav rebuild --apply",
        "mainmenu show",
        "backup create --target <PATH>",
        "migrate --target <PATH> --apply",
        "introvideo list",
        "introvideo add <PATH> --apply",
    ):
        assert expected in presets, f"missing preset: {expected}"


def test_custom_command_presets_are_unique():
    # A duplicate would just be visual noise in the list,
    # but it usually means a copy-paste error during edits — fail loud.
    presets = list(gui._CUSTOM_COMMAND_PRESETS)
    assert len(presets) == len(set(presets))


@pytest.mark.parametrize("s,expected", [
    ("1024x768", True),
    ("1280x800+120+60", True),
    ("960x720+0+0", True),
    ("1920x1080-50+200", True),       # negative X offset (multi-monitor)
    ("1920x1080+50-200", True),       # negative Y offset
    ("960x720+-30+-40", True),        # the form Tk emits for negative offsets
    # rejections
    ("", False),
    ("garbage", False),
    ("x", False),
    ("1024", False),                  # no height
    ("1024x", False),
    ("1024x800x", False),             # trailing junk
    ("1x1", False),                   # too small (require 2+ digits)
    ("100000x100000", False),         # implausibly huge
])
def test_is_plausible_geometry(s, expected):
    """Persisted geometry strings are revalidated on launch — a
    hand-corrupted config.json must not be able to raise TclError out
    of the splash path."""
    assert gui._is_plausible_geometry(s) is expected


def test_custom_command_presets_match_actual_cli_syntax():
    """Preset hints must use real flag names — `media-add` was shipped
    with `--source` in earlier presets even though the CLI flag is
    `--file`. Fail loud if a similar drift happens again.
    """
    presets = set(gui._CUSTOM_COMMAND_PRESETS)
    media_add = next((p for p in presets if p.startswith("media-add")), None)
    assert media_add is not None
    # The CLI is `media-add --system X --game Y --type Z --file PATH`;
    # if a future refactor renames any of these flags the preset will
    # be wrong again. Pin the current shape.
    assert "--file" in media_add
    assert "--game" in media_add
    assert "--type" in media_add
    assert "--source" not in media_add  # the old, wrong flag name


def test_presets_give_everything_their_command_needs():
    """23 presets couldn't work as offered: a required value was missing, or the
    command stopped at a question the GUI can't answer."""
    import click

    from spindoctor.cli import cli

    problems = []
    for preset in gui._CUSTOM_COMMAND_PRESETS:
        if preset.startswith((gui._PRESET_SECTION_HEADER_PREFIX, "--")):
            continue
        tokens, command, path = preset.replace('"', "").split(), cli, []
        while isinstance(command, click.Group) and tokens and tokens[0] in command.commands:
            path.append(tokens[0])
            command = command.commands[tokens.pop(0)]
        if isinstance(command, click.Group):
            continue
        name = " ".join(path)
        given, _, _ = command.make_parser(click.Context(command)).parse_args(list(tokens))
        options = {opt for param in command.params for opt in param.opts}

        # What the command needs; the second half it only checks once it runs.
        incomplete = any(p.required and not given.get(p.name) for p in command.params) or {
            "media-scan": not given.get("source_dir"),
            "report": given.get("fmt") == "csv" and not given.get("output"),
            "install-tools": not given.get("tools"),
            "batch-edit": len(tokens) < 3,
        }.get(name, False)
        if incomplete:
            problems.append(f"{preset}: incomplete")

        writes = "--apply" in tokens or "--apply" not in options
        asks = (
            name in ("config init", "mainmenu edit")
            or ("--no-interactive" in options and "--no-interactive" not in tokens)
            or ("--yes" in options and "--yes" not in tokens and writes
                and (name != "curate" or given.get("action") == "delete"))
        )
        if asks:
            problems.append(f"{preset}: asks a question")
    assert problems == []


# ─── _is_read_only_invocation ─────────────────────────────────────────────────


@pytest.mark.parametrize("args", [
    # doctor has --apply for safe repairs, but the GUI only ever calls
    # `doctor` with no --apply.  Showing "DRY RUN" for a health check
    # misleads the user, so doctor stays in the read-only set.
    ("doctor",),
    ("audit", "--all"),
    ("find-dupes", "--all"),
    ("preview",),
    # "mainmenu show" with no system arg just renders a table — read-only.
    # The variant "mainmenu show SYSTEM --apply" writes, but the GUI never
    # generates that form; only Custom Command users would type it.
    ("mainmenu", "show"),
    ("mainmenu", "edit"),
    ("backup", "list", "--target", "/x"),
    ("fav", "list"),
    ("curate", "--list-manifests"),
    ("rename", "--list-manifests"),
    ("batch-edit", "--system", "NES", "--list-manifests"),
    ("config", "show"),
    # lightgun detect scans for hardware — diagnostic, not a write preview.
    ("lightgun", "detect"),
    ("ledblinky", "undo", "--json"),
])
def test_read_only_invocations_are_recognized(args):
    """Read-only commands must NOT get the DRY RUN banner.

    Regressions here either drown the user in fake "preview" banners
    on read-only checks (annoying) or, the other direction, hide the
    DRY RUN banner on a real preview run (dangerous — the user could
    think `cleanup run` without --apply was a real apply).
    """
    assert gui._is_read_only_invocation(args) is True


@pytest.mark.parametrize("args", [
    # match list is read-only — match clear isn't (it deletes cache
    # files), but the GUI invokes it with --yes so the confirmation
    # dialog the GUI shows is the only safety gate. The DRY RUN banner
    # would only confuse users since --yes already commits.
    ("match", "list"),
    ("organize", "MAME"),  # a preview: sort wheels wait for --apply too
])
def test_extra_read_only_invocations(args):
    # Confirms _is_read_only_invocation handles both shapes.
    if args[0] == "match":
        assert gui._is_read_only_invocation(args) is True
    else:
        # Bare `organize` previews the sort wheels, so it gets the DRY RUN banner.
        assert gui._is_read_only_invocation(args) is False


@pytest.mark.parametrize("args", [
    # Commands that *do* accept --apply must be flagged as dry-run-able
    # so the banner appears for their preview invocations.
    ("cleanup", "run"),
    ("mainmenu", "sort", "alpha"),
    ("mainmenu", "reorder", "SNES", "3"),
    ("fav", "rebuild"),
    ("recent", "rebuild"),
    ("backup", "create", "--target", "/x"),
    ("migrate", "--target", "/x"),
    ("theme-apply", "/some/pack"),
    ("rename", "--system", "MAME", "--game", "x", "--to", "y"),
    ("clone", "--system", "MAME", "--game", "x", "--to", "y"),
    ("add-system", "NES"),
    ("add-pc-system", "Steam"),
    ("pc-rename", "Old", "New"),
    ("batch-edit", "--system", "MAME"),
    ("ledblinky", "fix"),
    ("organize", "--all"),
    ("media-scan", "--all"),
    ("fetch-meta", "--all"),
])
def test_dry_run_capable_invocations_are_not_read_only(args):
    assert gui._is_read_only_invocation(args) is False


@pytest.mark.parametrize("apply_on", [False, True])
def test_build_sort_wheels_follows_apply_changes(monkeypatch, apply_on):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Systems")
        calls = []
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, **_k: calls.append(list(args)))
        app._global_apply_var.set(apply_on)
        app._organize_system_var.set("MAME")
        app._organize_overwrite_sort_var.set(True)
        app._run_organize()
        assert calls == [["organize", "MAME", "--overwrite-sort"] + ["--apply"] * apply_on]
    finally:
        app.root.destroy()


@pytest.mark.parametrize("apply_on, answer, runs", [(True, True, True), (True, False, False), (False, None, True)])
def test_restructure_asks_before_it_moves_rom_files(monkeypatch, apply_on, answer, runs):
    app = _process_gui(monkeypatch)
    app._run_cli = Mock()
    app.messagebox.askyesno = Mock(return_value=answer)
    app._organize_system_var = _Value("Sega Saturn")
    app._global_apply_var = _Value(apply_on)
    app._run_restructure()
    assert app._run_cli.called is runs
    if runs:
        assert app._run_cli.call_args.args[1] == [
            "organize", "Sega Saturn", "--no-sort", "--restructure"] + ["--apply"] * apply_on
    assert app.messagebox.askyesno.called is apply_on
    if apply_on:
        assert "moves the ROM files of 'Sega Saturn'" in app.messagebox.askyesno.call_args.args[1]


def test_the_override_form_never_saves_one_systems_values_to_another(monkeypatch, config_home):
    from spindoctor import config

    config.save_config(config.Config(system_overrides={
        "Sega Saturn": {"emulator": "SSF", "rom_path": "J:/Saturn"}, "MAME": {"emulator": "MAME"}}))
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Systems")
        calls, notes = [], []
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, on_complete=None: (
            calls.append(list(args)), on_complete(0)))
        monkeypatch.setattr(app, "_flash_status", lambda text, **_k: notes.append(text))
        app._current_system_var.set("Sega Saturn")
        app._push_current_system()
        assert (app._ovr_emulator_var.get(), app._ovr_rom_path_var.get()) == ("SSF", "J:/Saturn")

        app._ovr_emulator_var.set("Mednafen")
        app._current_system_var.set("MAME")
        app._push_current_system()
        assert (app._ovr_emulator_var.get(), app._ovr_rom_path_var.get()) == ("MAME", "")
        assert "What you typed for Sega Saturn isn't saved" in notes[-1]
        app._save_system_override()
        assert calls == [] and "no field was changed" in notes[-1]

        # What was typed for it is there again. Undo puts back what is saved.
        app._ovr_system_var.set("Sega Saturn")
        assert app._ovr_emulator_var.get() == "Mednafen"
        app._ovr_undo()
        assert app._ovr_emulator_var.get() == "SSF"
        # A changed field is saved, a blanked one is removed, the others aren't sent.
        app._ovr_rom_path_var.set("")
        app._ovr_layout_var.set(dict(app._LAYOUT_NAMES)["flat"])
        app._save_system_override()
        assert calls == [["config", "system", "set", "Sega Saturn", "--layout", "flat", "--rom-path", ""]]
        app._save_system_override()
        assert len(calls) == 1
    finally:
        app.root.destroy()


@pytest.mark.parametrize("label, command", [
    ("Restore RocketLauncher settings", ["rl-settings", "--restore"]),
    ("Fix lost play times", ["play-times"]),
    ("Make safe repairs", ["doctor", "--repairs"]),
    ("Fix videos", ["check-videos", "--system", "NES"]),
    ("Move misplaced games", ["find-misplaced", "--system", "NES"]),
])
@pytest.mark.parametrize("apply_on", [False, True])
def test_repair_buttons_follow_apply_changes(monkeypatch, apply_on, label, command):
    """Diagnostics' repairs only preview with Apply changes off."""
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Diagnostics")
        calls = []
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, **_k: calls.append(list(args)))
        app._global_apply_var.set(apply_on)
        app._system_var.set("NES")

        def buttons(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "TButton":
                    yield child
                yield from buttons(child)

        page = app.root.nametowidget(app._nb.select())
        [button] = [b for b in buttons(page) if b.cget("text") == label]
        button.invoke()
        assert calls == [command + ["--apply"] * apply_on]
    finally:
        app.root.destroy()


def test_only_commands_with_a_dry_run_get_the_dry_run_banner():
    """Save override wrote the setting and then said "nothing was written"."""
    import click

    from spindoctor.cli import cli

    def leaves(command, path=()):
        if isinstance(command, click.Group):
            for name, sub in command.commands.items():
                yield from leaves(sub, (*path, name))
        else:
            yield path, command

    mislabeled = [
        " ".join(path) for path, command in leaves(cli)
        if not any("--apply" in p.opts for p in command.params)
        and not gui._is_read_only_invocation(path)
    ]
    assert mislabeled == []


# ─── Custom Command Console ───────────────────────────────────────────────────

@pytest.mark.parametrize("typed, expected", [
    ('emulator-title set "Daphne" "SDL_app"', ["emulator-title", "set", "Daphne", "SDL_app"]),
    ("emulator-title set 'Daphne' 'SDL_app'", ["emulator-title", "set", "Daphne", "SDL_app"]),
    ("emulator-title set \u201cDaphne\u201d \u2018SDL_app\u2019", ["emulator-title", "set", "Daphne", "SDL_app"]),
    # Behind an =, where the quotes went into the database.
    ('batch-edit --set genre="Beat \'em up"', ["batch-edit", "--set", "genre=Beat 'em up"]),
    ("batch-edit --set genre=\u201cBeat em up\u201d", ["batch-edit", "--set", "genre=Beat em up"]),
    (r'report --output="D:\My Reports\r.csv" --all', ["report", r"--output=D:\My Reports\r.csv", "--all"]),
    # A backslash is part of a path, also right before the closing quote.
    (r'config set roms_dir "D:\My Games\ROMs\"', ["config", "set", "roms_dir", "D:\\My Games\\ROMs\\"]),
    (r"config set roms_dir D:\Games\ROMs" + "\\", ["config", "set", "roms_dir", "D:\\Games\\ROMs\\"]),
    (r'config set roms_dir D:\"My Games"\ROMs', ["config", "set", "roms_dir", r"D:\My Games\ROMs"]),
    ('patch-settings --fe-lwa ""', ["patch-settings", "--fe-lwa", ""]),
    # An apostrophe in a name is no quote.
    ("find-global Ghosts'n", ["find-global", "Ghosts'n"]),
    ('find-global "Ghosts \'n Goblins"', ["find-global", "Ghosts 'n Goblins"]),
])
def test_console_quotes_group_words_and_are_never_part_of_a_value(typed, expected):
    assert gui._split_command(typed) == expected


@pytest.mark.parametrize("typed, where", [
    ('config set theme 12" wide', "The quote before 'wide' isn't closed"),
    ('config set theme 12"', "The quote at the end isn't closed"),
])
def test_console_says_which_quote_isnt_closed(typed, where):
    with pytest.raises(ValueError, match=where):
        gui._split_command(typed)


def test_console_hides_a_password_with_a_space_whole():
    for typed in ('--ss-pass="my secret"', "--ss-pass 'my secret'", "--ss-pass=\u201cmy secret\u201d"):
        shown, _hidden = gui._hide_secrets(gui._split_command("config verify-credentials " + typed))
        assert "secret" not in " ".join(shown), typed


def _console(monkeypatch, command):
    """The Console with *command* typed in; ``_run_cli`` is a mock."""
    app = _process_gui(monkeypatch)
    app._custom_var = _Value(command)
    app._flash_validation = Mock()
    app._report_action_error = Mock()
    app._run_cli = Mock(return_value=True)
    app.messagebox = Mock()
    app.messagebox.askyesno.return_value = False
    return app


@pytest.mark.parametrize("command, left", [
    ("mainmenu add MAME> --apply", "MAME>"),
    ("mainmenu add <SYSTEM> --apply", "<SYSTEM>"),
    ("batch-edit --system NES --filter \"name=*<QUERY*\" --set genre=Puzzle --apply", "name=*<QUERY*"),
    ("report --all --output=<PATH>", "--output=<PATH>"),
    ("ledblinky colors randomize --seed <N> --apply", "<N>"),
])
def test_console_refuses_what_is_left_of_a_placeholder(monkeypatch, command, left):
    """``mainmenu add MAME> --apply`` added a wheel called "MAME>"."""
    app = _console(monkeypatch, command)
    app._run_custom()
    app._run_cli.assert_not_called()
    assert f'"{left}"' in app._flash_validation.call_args.args[0]


@pytest.mark.parametrize("command", [c for c in gui._CUSTOM_COMMAND_PRESETS if "<" in c])
def test_console_refuses_every_preset_as_it_is(monkeypatch, command):
    app = _console(monkeypatch, command)
    app._run_custom()
    app._run_cli.assert_not_called()


@pytest.mark.parametrize("command, says", [
    ("curate --all --action delete --apply --yes", "every system"),
    ("curate --system NES --action=delete --apply --yes", "ROMs of NES"),
    ("curate -sNES --action delete --apply --yes", "ROMs of NES"),
    ("cleanup run --include db-backups --apply --yes", "db-backups"),
    ("cleanup run -i all --include-unsafe --apply -y", "backups and undo records"),
    ("cleanup run -iall --apply -y", "categories: all"),
    ("cleanup run -yiall --apply", "categories you named"),
    ("fetch-media --all --overwrite --apply", "media files every system has now"),
    ("fetch-steam-media -s PC -g Boat --overwrite --apply", "Boat on PC"),
    ("media-add -s NES -g Alpha --type wheel --file a.png --overwrite --apply", "Alpha on NES"),
    ("scrub --stats --apply", "Recently Played and Most Played wheels, with everything in their media folders"),
    ("scrub --stats --system NES --apply", "play statistics of the wheels or games you named. It"),
    ("scrub --apply", "the Favorites wheel, with everything in its media folder"),
    ("ignore clear --yes", "ignore list"),
    ("match clear --yes --system NES", "NES"),
    ("find-orphan-media --system NES --apply --yes", "leftover art and videos of NES"),
])
def test_console_asks_before_it_deletes_for_good(monkeypatch, command, says):
    """The pages ask; a preset in Console deleted ROMs at one click."""
    app = _console(monkeypatch, command)
    app._run_custom()
    app._run_cli.assert_not_called()
    assert says in app.messagebox.askyesno.call_args.args[1]
    app.messagebox.askyesno.return_value = True
    app._run_custom()
    app._run_cli.assert_called_once_with("spindoctor", command.split())


@pytest.mark.parametrize("command", [
    "curate --all", "curate --all --apply --yes", "curate --all --action delete", "fav clear",
    "cleanup run --include safe", "scrub --stats --apply --backup-dir D:\\Backups", "curate --help",
    "fetch-media --all --apply", "fetch-media --all --overwrite", "fetch-media --all --overwrite --apply --output-dir D:\\New",
    "game remove Boat --system PC --remove-pclauncher --apply",     # backs up the INI first
    "fav clear --apply", "recent clear --apply", "stats-report clear-wheel --apply",    # and the wheel
    # Not what is left of a placeholder: those are in capitals.
    'batch-edit --system NES --set description="I <3 Cats"', 'batch-edit --system NES --append description=" -> beta"',
    'batch-edit --system NES --set description="A <b>bold</b> move"',
])
def test_console_runs_what_can_be_undone_without_a_question(monkeypatch, command):
    app = _console(monkeypatch, command)
    app._run_custom()
    app.messagebox.askyesno.assert_not_called()
    app._run_cli.assert_called_once()


@pytest.mark.parametrize("command,says", [
    ("fav clear --apply", "favorites"),
    ("recent clear --apply", "the Recently Played wheel"),
    ("stats-report clear-wheel --apply --target-system Top", "the Top wheel"),
])
def test_console_asks_before_it_clears_a_wheel_without_a_backup(monkeypatch, command, says):
    monkeypatch.setattr(gui, "load_config", lambda: SimpleNamespace(backup_before_modify=False))
    app = _console(monkeypatch, command)
    app._run_custom()
    app._run_cli.assert_not_called()
    assert says in app.messagebox.askyesno.call_args.args[1]


@pytest.mark.parametrize("typed, args", [
    ("spindoctor doctor", ["doctor"]),
    ("$ SpinDoctor.exe find-global spindoctor", ["find-global", "spindoctor"]),
    (f'$ "D:\\My Arcade\\SpinDoctor.exe" {gui.WORKER_FLAG} spindoctor audit --all', ["audit", "--all"]),
    ("doctor\n", ["doctor"]),
])
def test_console_runs_a_command_copied_whole(monkeypatch, typed, args):
    """The docs and Output show commands with the program's name in front."""
    app = _console(monkeypatch, typed)
    app._run_custom()
    app._run_cli.assert_called_once_with("spindoctor", args)


def test_console_refuses_two_lines_at_once(monkeypatch):
    """They were joined into one command."""
    app = _console(monkeypatch, "spindoctor audit --all\nspindoctor doctor")
    app._run_custom()
    app._run_cli.assert_not_called()
    assert "has 2 lines" in app._flash_validation.call_args.args[0]


def test_run_custom_dequotes_emulator_title_command(monkeypatch):
    """End-to-end regression for the bug: typing a quoted emulator-title
    command in the Console must reach _run_cli with clean argv, not argv
    containing literal quote characters (which silently corrupted the
    stored config key — see CHANGELOG).
    """
    captured = {}

    class _FakeGui:
        _custom_var = type("V", (), {"get": staticmethod(lambda: (
            'emulator-title set "Daphne" "SDL_app"'
        ))})()

        def _flash_validation(self, *_a, **_k):
            raise AssertionError("should not hit a validation error")

        def _run_cli(self, binary, args, **_k):
            captured["binary"] = binary
            captured["args"] = args

    monkeypatch.setattr(gui.sys, "platform", "win32")
    gui._SpinDoctorGUI._run_custom(_FakeGui())
    assert captured["binary"] == "spindoctor"
    assert captured["args"] == ["emulator-title", "set", "Daphne", "SDL_app"]


@pytest.fixture(scope="module")
def commands():
    """What Console reads with ``spindoctor commands --json``."""
    from spindoctor.cli import cli
    from spindoctor.command_list import describe

    return {entry["command"]: entry for entry in describe(cli)}


def _effect(commands, typed):
    return gui._what_happens(gui._ConsoleLine(typed, commands))


@pytest.mark.parametrize("typed, first", [
    ("favorites", "fav add"), ("FAV add", "fav add"), ("list backups", "backup list"),
    ("main menu up", "mainmenu up"),        # the words of its group count too
])
def test_console_finds_a_command_by_its_words(commands, typed, first):
    found = [entry["command"] for entry in gui._find_commands(commands.values(), typed)]
    assert found and found[0] == first
    assert gui._find_commands(commands.values(), "favorites xylophone") == []
    assert len(gui._find_commands(commands.values(), " ")) == len(commands)


def test_console_keeps_every_ready_made_line(commands):
    """They moved from one long dropdown to the command they belong to."""
    ready = gui._ready_made_lines(commands)
    offered = {tuple(sorted(gui._ConsoleLine(line, commands).with_apply(on).split()))
               for lines in ready.values() for line in lines for on in (False, True)}
    offered |= {(name,) for name, _does in gui._LINES_WITHOUT_COMMAND}
    presets = [p for p in gui._CUSTOM_COMMAND_PRESETS if not p.startswith(gui._PRESET_SECTION_HEADER_PREFIX)]
    assert [p for p in presets if tuple(sorted(p.split())) not in offered] == []


@pytest.mark.parametrize("command, line", [
    ("fav add", "fav add <SYSTEM> <ROM>"),
    ("audit", "audit --system <SYSTEM>"),                       # not --all, which comes first in the list
    ("wheel-start", "wheel-start --system <SYSTEM>"),           # without a ready-made line
    ("game save-order", "game save-order --system <SYSTEM> --order-file <ORDER_FILE>"),
    ("config system clear", "config system clear <SYSTEM>"),
    ("fav list", "fav list"),
    ("--version", "--version"),
])
def test_console_starts_a_command_with_what_it_needs(commands, command, line):
    ready = gui._ready_made_lines(commands)
    assert gui._first_line(command, commands, ready.get(command, ())) == line


def test_console_starts_no_command_with_something_it_refuses(commands):
    ready = gui._ready_made_lines(commands)
    for name in commands:
        line = gui._ConsoleLine(gui._first_line(name, commands, ready.get(name, ())), commands)
        assert (line.name, line.refused) == (name, ""), line.raw
        given = [o["names"][0] for o in commands[name]["options"] if o["required"]]
        assert set(given) <= set(line.given), line.raw


def test_console_calls_nothing_harmless_that_may_change_files(commands):
    """Over every command: each starting line, each ready-made line, and each option alone.

    Harmless is a command that only reports, or a preview: one that has --apply, without it.
    """
    ready = gui._ready_made_lines(commands)
    problems = []
    for name, entry in commands.items():
        first = gui._first_line(name, commands, ready.get(name, ()))
        lines = [first, *ready.get(name, ())]
        for option in entry["options"]:
            for alias in option["names"] + option["off"]:
                lines.append(f"{first} {alias}" + (" 1" if option["takes"] else ""))
        has_apply = any("--apply" in option["names"] for option in entry["options"])
        for typed in lines:
            line = gui._ConsoleLine(typed, commands)
            harmless = _effect(commands, typed)[0] == "Ok.TLabel"
            reports = (name in gui._REPORT_COMMANDS or name == "ledblinky admin-leds"
                       or typed in ("toolkit idle-tour-settings", "toolkit idle-tour-settings --settings 1"))
            if harmless and not reports and not (has_apply and "--apply" not in line.given):
                problems.append(typed)
            if harmless and {"--undo", "--revert-system", "--fix", "--recover", "--clear-cache"} & set(line.given) \
                    and name not in ("check-videos", "play-times"):     # their --undo previews
                problems.append(typed)
            if has_apply and _effect(commands, line.with_apply(True))[0] == "Ok.TLabel" \
                    and "--apply" in line.with_apply(True).split():
                problems.append(line.with_apply(True))
    assert problems == []


@pytest.mark.parametrize("typed, style, says", [
    ("", "Dim.TLabel", "Pick a command"),
    ("audit --all", "Ok.TLabel", "Only a report. Your files stay as they are."),
    ("audit --all --report a.csv", "Ok.TLabel", "replaces one with that name"),
    ("report --all --output a.csv", "Ok.TLabel", "replaces one with that name"),
    ("fav add NES Boat", "Ok.TLabel", "Preview only. Nothing will change."),
    ("spindoctor fav add NES Boat", "Ok.TLabel", "Preview only"),
    ("stats-report --top 5 clear-wheel", "Ok.TLabel", "Preview only"),
    ("fav add NES Boat --apply", "Warn.TLabel", "This changes files."),
    ("stats-report --top 5 build-wheel --apply", "Warn.TLabel", "This changes files."),
    ("fav add NES -- --apply", "Warn.TLabel", ""),                 # when in doubt
    ("config set theme dark", "Warn.TLabel", "right away"),
    ("toolkit shutdown", "Warn.TLabel", "right away"),
    ("curate --system NES --undo", "Warn.TLabel", "undoes an earlier run right away"),
    ("fetch-meta --all --clear-cache", "Warn.TLabel", "deletes saved downloads right away"),
    ("config init", "Warn.TLabel", "Setup page"),
    ("spindoctor find-orphan-media -s 'Sega CD' --apply", "Warn.TLabel",
     "add --yes to the command and run it again"),
    ("curate --all --action delete --apply", "Warn.TLabel", "add --yes"),
    ("curate --all --action delete --apply --yes", "Bad.TLabel", "can't be undone. Run asks first."),
    ("curate --all --action delete", "Ok.TLabel", "Preview only"),
    ("fetch-media --all --overwrite --apply", "Bad.TLabel", "can't be undone"),
    ("test --system NES --apply", "Warn.TLabel", "opens games"),
    ("fav", "Ok.TLabel", "only shows"),
    ("curate --all --action delete --apply --help", "Ok.TLabel", "only shows"),
    ("docter", "Warn.TLabel", "isn't a command"),
    ("fav add NES Boat --aply", "Warn.TLabel", "fav add has no option --aply."),
    ("fav list -q", "Warn.TLabel", "has no option -q"),
    ("audit --all --system", "Warn.TLabel", "--system needs a value"),
    ('fav add "NES Boat', "Warn.TLabel", "isn't closed"),
    ("audit --all\ndoctor", "Warn.TLabel", "one command at a time"),
])
def test_console_says_what_run_does(commands, typed, style, says):
    shown = _effect(commands, typed)
    assert shown[0] == style and says in shown[1], shown


@pytest.mark.parametrize("typed", ["doctor", "audit --all", "fav add NES Boat", "toolkit shutdown"])
def test_console_calls_nothing_harmless_before_it_knows_the_commands(typed):
    assert _effect({}, typed)[0] == "Warn.TLabel"


@pytest.mark.parametrize("typed, switched_on", [
    ("fav add NES Boat", "fav add NES Boat --apply"),
    ('fav add "Sega  Genesis" <ROM>', 'fav add "Sega  Genesis" <ROM> --apply'),
    ("spindoctor fav sync -v", "spindoctor fav sync -v --apply"),
    ("fav add NES -- -Boat", "fav add NES --apply -- -Boat"),
    ("curate --all --action", "curate --all --apply --action"),        # a value is still to come
    ("rl-settings --restore", "rl-settings --restore --apply"),
    ("mainmenu show NES", "mainmenu show NES --apply"),
])
def test_apply_changes_is_written_in_the_console_line(commands, typed, switched_on):
    line = gui._ConsoleLine(typed, commands)
    assert line.with_apply(True) == switched_on
    assert gui._ConsoleLine(switched_on, commands).with_apply(False) == typed
    assert gui._ConsoleLine(switched_on, commands).with_apply(True) == switched_on
    assert line.with_apply(False) == typed


@pytest.mark.parametrize("typed", [
    "audit --all", "fav list", "fav add --help", "docter", "", "rl-settings", "mainmenu show",
    'batch-edit --system NES --set description=" --apply "  --undo --apply',   # the value of --undo
    'fav add "NES',
])
def test_apply_changes_leaves_a_console_line_that_doesnt_take_it(commands, typed):
    line = gui._ConsoleLine(typed, commands)
    if "--undo" not in typed:
        assert line.with_apply(True) == typed
    assert line.with_apply(False) == typed


@pytest.mark.parametrize("name", ["NES", "Sega Genesis", "Beat 'em Up", "'88 Games", "D:\\My Games\\"])
def test_a_name_put_in_the_console_line_stays_one_argument(name):
    assert gui._split_command(f"fav add {gui._quoted(name)} x") == ["fav", "add", name, "x"]


def _console_page(monkeypatch, commands, system="Sega Genesis"):
    """The window on Console, with the commands read."""
    app, _tk = _build_gui_for_test(monkeypatch)
    app._cli_json = Mock(return_value=list(commands.values()))
    app._run_background = _run_now
    app._custom_system_var.set(system)
    app._run_cli = Mock(return_value=True)
    app._select_page("Console")
    app._custom_read_commands()
    app.root.update()
    return app


def _pick_command(app, name):
    app._custom_table.tree.selection_set(name)
    app.root.update()


def _selected_text(app):
    entry = app._custom_entry
    return entry.get()[entry.index("sel.first"):entry.index("sel.last")] if entry.selection_present() else ""


def test_console_fills_the_line_for_a_picked_command(monkeypatch, commands):
    app = _console_page(monkeypatch, commands)
    try:
        assert [call.args[0] for call in app._cli_json.call_args_list].count(["commands", "--json"]) == 1
        app._custom_find_var.set("favorites")
        assert "fav add" in app._custom_table.tree.get_children()
        assert "audit" not in app._custom_table.tree.get_children()
        _pick_command(app, "fav add")
        assert app._custom_var.get() == 'fav add "Sega Genesis" <ROM>'
        assert _selected_text(app) == "<ROM>"
        assert app._custom_effect.cget("text").startswith("Preview only.")

        # The line as it was filled follows the sidebar.
        app._custom_system_var.set("MAME")
        app._custom_system_changed()
        assert app._custom_var.get() == "fav add MAME <ROM>"

        # Enter goes to what is left to fill in, and then runs the line.
        app._custom_entry.selection_clear()
        app._custom_enter()
        app._run_cli.assert_not_called()
        assert _selected_text(app) == "<ROM>"
        app._custom_var.set("fav add MAME pacman")
        app._custom_enter()
        app._run_cli.assert_called_once_with("spindoctor", ["fav", "add", "MAME", "pacman"])

        # A new system's name isn't the one in the sidebar.
        app._custom_find_var.set("")
        _pick_command(app, "add-system")
        assert app._custom_var.get() == "add-system <SYSTEM>"
    finally:
        app.root.destroy()


def test_console_gives_back_a_line_you_typed(monkeypatch, commands):
    app = _console_page(monkeypatch, commands)
    try:
        back = app._custom_back_btn
        _pick_command(app, "fav list")
        _pick_command(app, "fav add")
        assert not back.winfo_manager()         # nothing of yours was replaced
        app._custom_var.set("fav add MAME pacman")
        app._custom_system_var.set("MAME")
        app._custom_system_changed()
        app._custom_find_var.set("fav")         # fills the table again
        app.root.update()
        assert app._custom_var.get() == "fav add MAME pacman"

        _pick_command(app, "fav sync")
        _pick_command(app, "fav rebuild")
        assert app._custom_var.get() == "fav rebuild" and back.winfo_manager()
        back.invoke()
        assert app._custom_var.get() == "fav add MAME pacman"
        assert not back.winfo_manager()

        app._custom_take_line("fav sync")
        app._custom_var.set("fav sync -v")
        back.invoke()
        back.invoke()                           # what you changed since isn't lost either
        assert app._custom_var.get() == "fav sync -v"
    finally:
        app.root.destroy()


def test_apply_changes_and_the_console_line_agree(monkeypatch, commands):
    app = _console_page(monkeypatch, commands)
    try:
        _pick_command(app, "fav sync")
        app._global_apply_var.set(True)
        assert app._custom_var.get() == "fav sync --apply"
        assert app._custom_effect.cget("text") == "This changes files."
        _pick_command(app, "fav rebuild")
        assert app._custom_var.get() == "fav rebuild --apply"
        app._custom_var.set("fav rebuild")      # taken out by hand: it stays out
        app._custom_find_var.set("fav")
        assert app._custom_var.get() == "fav rebuild"
        assert "add --apply" in app._custom_effect.cget("text")
        app._run_custom()
        app._run_cli.assert_called_once_with("spindoctor", ["fav", "rebuild"])

        app._global_apply_var.set(False)
        app._custom_var.set("fav rebuild --apply")      # and typed by hand with the switch off
        app._run_custom()
        app._run_cli.assert_called_with("spindoctor", ["fav", "rebuild", "--apply"])
        app._global_apply_var.set(True)
        app._global_apply_var.set(False)
        assert app._custom_var.get() == "fav rebuild"
        _pick_command(app, "fav list")
        app._global_apply_var.set(True)
        assert app._custom_var.get() == "fav list"
    finally:
        app.root.destroy()


def test_console_shows_the_options_and_lines_of_the_command(monkeypatch, commands):
    app = _console_page(monkeypatch, commands)
    try:
        _pick_command(app, "curate")
        app._custom_options_btn.invoke()
        shown = app._custom_options.get("1.0", "end")
        assert "--action" in shown and commands["curate"]["help"][0] in shown
        app._custom_var.set("fav add MAME pacman")      # it follows the line, also a typed one
        assert commands["fav add"]["help"][0] in app._custom_options.get("1.0", "end")
        app._custom_options_btn.invoke()
        assert not app._custom_options.master.winfo_manager()

        app._custom_var.set("curate")
        lines = dict(app._custom_ready_items())
        assert "curate --all --action delete --yes" in lines
        lines["curate --all --action delete --yes"]()
        assert app._custom_var.get() == "curate --all --action delete --yes"
    finally:
        app.root.destroy()


def test_console_works_without_the_list_of_commands(monkeypatch, commands):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._run_background = lambda _work, _done, failed: failed(OSError("no CLI"))
        app._run_cli = Mock(return_value=True)
        app._custom_commands = {}
        app._custom_read_commands()
        assert "couldn't be read" in app._custom_table._empty.cget("text")
        app._custom_var.set("doctor")
        assert app._custom_effect.cget("text") == "This may change files."
        app._run_custom()
        app._run_cli.assert_called_once_with("spindoctor", ["doctor"])
        # The next visit tries again.
        app._cli_json = Mock(return_value=list(commands.values()))
        app._run_background = _run_now
        app._custom_read_commands()
        assert "Only a report" in app._custom_effect.cget("text")
    finally:
        app.root.destroy()


def test_messages_name_pages_that_exist():
    """Messages sent people to the Audit, Logs, Diagnose and Backup tabs, which are gone."""
    import ast
    pages = set(_PAGE_ORDER)
    named = re.compile(r"\b(?:the|or|GUI's|GUI:) ([A-Z][A-Za-z]+(?: (?:& )?[A-Z][A-Za-z]+)*)(?:'s)? tabs?\b")
    wrong = []
    for source in Path(gui.__file__).parent.glob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)
        }
        wrong += [
            f"{source.name}:{node.lineno}: {page}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
            for page in named.findall(node.value) if page not in pages
        ]
    assert wrong == []


def test_the_message_after_setup_names_a_button_that_is_there(monkeypatch):
    """It once said "Try Audit → Run doctor next": there was no such page or button."""
    source = Path(gui.__file__).read_text(encoding="utf-8")
    button, = re.search(r'were found\. Try (.+?) next\.', source).groups()
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Setup")

        def labels(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "TButton":
                    yield child.cget("text")
                yield from labels(child)

        assert button in set(labels(app.root.nametowidget(app._nb.select())))
    finally:
        app.root.destroy()


# ─── Folder-open helpers ──────────────────────────────────────────────────────

def test_open_path_uses_platform_specific_command(monkeypatch, tmp_path):
    """`_open_path` must dispatch to the right OS-native opener.

    We don't actually launch the file explorer — that would pop up a
    real Finder/Explorer window on the dev machine — so the test
    swaps `subprocess.Popen` and `os.startfile` for capturing stubs.
    """
    real_dir = tmp_path / "spindoctor"
    real_dir.mkdir()

    captured: dict = {}

    class _FakeApp:
        # Minimal stand-in for `_SpinDoctorGUI` — just enough for
        # `_open_path` to bind self.messagebox and call the right
        # platform branch.
        messagebox = type("M", (), {
            "showwarning": staticmethod(lambda *_a, **_k: None),
            "showerror": staticmethod(lambda *_a, **_k: None),
        })

        def _open_path(self, path, *, missing_label):  # noqa: D401
            return gui._SpinDoctorGUI._open_path(self, path, missing_label=missing_label)

    monkeypatch.setattr(
        gui.subprocess, "Popen",
        lambda args, *a, **k: captured.setdefault("popen", list(args)),
    )
    # os.startfile only exists on Windows; patching it onto gui.os here
    # lets the win32 branch run on macOS / Linux CI without blowing up
    # before reaching our capture.
    monkeypatch.setattr(
        gui.os, "startfile", lambda p: captured.setdefault("startfile", p),
        raising=False,
    )

    for platform, expected_key in (
        ("win32", "startfile"),
        ("darwin", "popen"),
        ("linux", "popen"),
    ):
        captured.clear()
        monkeypatch.setattr(gui.sys, "platform", platform)
        _FakeApp()._open_path(real_dir, missing_label="ignored")
        assert expected_key in captured, f"{platform}: nothing captured"
        if expected_key == "popen":
            tool = captured["popen"][0]
            expected_tool = "open" if platform == "darwin" else "xdg-open"
            assert tool == expected_tool


def test_open_path_warns_on_missing(monkeypatch, tmp_path):
    """If the path doesn't exist, no OS call should fire — the user
    gets a status-bar validation flash instead. Saves us from confusing
    'silently nothing happened' behavior on Windows when a stale config
    points at an unmounted drive."""
    captured: dict = {}

    class _FakeApp:
        def _flash_validation(self, msg):
            captured["warning"] = msg

        def _open_path(self, path, *, missing_label):
            return gui._SpinDoctorGUI._open_path(self, path, missing_label=missing_label)

    monkeypatch.setattr(
        gui.subprocess, "Popen",
        lambda *a, **k: pytest.fail("Popen should not run for missing paths"),
    )
    _FakeApp()._open_path(tmp_path / "nope", missing_label="thing")
    assert "warning" in captured


# ─── log viewer helpers ───────────────────────────────────────────────────────

def test_format_bytes_bucketing():
    """Sanity check the byte formatter — same intent as backup.format_bytes
    but inlined to keep the GUI module light."""
    fb = gui._SpinDoctorGUI._format_bytes
    assert fb(0) == "0 B"
    assert fb(1023) == "1023 B"
    assert fb(1024) == "1.0 KB"
    assert fb(1024 * 1024) == "1.0 MB"
    assert fb(5 * 1024 * 1024 * 1024) == "5.0 GB"


# ─── _RunRecord (Logs tab buffer) ─────────────────────────────────────────────

@pytest.mark.parametrize("dry_run,exit_code,expected", [
    # A dry run that ended well is labeled "preview" so the Logs tab can distinguish
    # "preview, nothing changed" from "applied, succeeded".
    pytest.param(True, 0, "preview", id="dry-run"),
    pytest.param(False, 0, "done", id="applied-ok"),
    pytest.param(True, 2, "failed", id="failed"),
    # Before the subprocess exits, exit_code is None and the row shows
    # "running" so users can tell what's still in flight.
    pytest.param(True, None, "running", id="running"),
])
def test_run_record_tag(dry_run, exit_code, expected):
    rec = gui._RunRecord(started_at="2026-05-08 12:00:00",
                         argv_str="spindoctor audit --all", dry_run=dry_run)
    rec.exit_code = exit_code
    assert rec.tag() == expected


def test_run_record_joined_output_concatenates_fragments():
    rec = gui._RunRecord(started_at="t", argv_str="cmd", dry_run=False)
    rec.append("line1\n")
    rec.append("line2\n")
    # Per-line fragments are joined on demand — keeping them as a
    # list avoids O(n²) reallocation on long-running commands.
    assert rec.joined_output() == "line1\nline2\n"


def test_a_long_run_keeps_its_start_and_end_and_is_saved_whole(monkeypatch, tmp_path):
    """Only the end was kept, and the saved log was cut in the same way."""
    monkeypatch.setattr(gui, "_RUN_OUTPUT_CHARS", 400)
    record = gui._RunRecord("now", "command", False)
    lines = ["the plan\n"] + [f"line {n} é\n" for n in range(1000)] + ["final status\n"]
    for line in lines:
        record.append(line)
    shown = record.joined_output()
    assert len(shown) <= 400 + len(gui._MIDDLE_LEFT_OUT)
    assert shown.startswith("the plan\nline 0 é\n") and gui._MIDDLE_LEFT_OUT in shown
    assert shown.endswith("line 999 é\nfinal status\n")
    gui._write_run_log(record, tmp_path / "run.txt")
    record.append("later\n")
    gui._write_run_log(record, tmp_path / "later.txt")
    for name, end in (("run.txt", ""), ("later.txt", "later\n")):
        assert (tmp_path / name).read_text(encoding="utf-8").partition("\n\n")[2] == "".join(lines) + end

    record = gui._RunRecord("now", "command", False)
    monkeypatch.setattr(gui.tempfile, "TemporaryFile", Mock(side_effect=OSError("disk full")))
    for line in lines:
        record.append(line)
    assert "".join(record.whole_output()) == record.joined_output() == shown


def test_run_record_bounds_fragment_count(monkeypatch):
    monkeypatch.setattr(gui, "_RUN_OUTPUT_FRAGMENTS", 5)
    record = gui._RunRecord("now", "command", False)
    for _ in range(100):
        record.append("x")
        record.append("")
    assert len(record.output) <= 5
    assert record.joined_output() == "x" * 100


def test_pump_bounds_newline_free_chunks_and_preserves_completion_order():
    import io
    import queue
    import threading
    from types import SimpleNamespace

    app = gui._SpinDoctorGUI.__new__(gui._SpinDoctorGUI)
    app._line_queue = queue.Queue(maxsize=2)
    text = "x" * (gui._OUTPUT_CHUNK_CHARS * 5 + 7)
    proc = SimpleNamespace(stdout=io.StringIO(text), wait=lambda: 3)
    callback = lambda rc: None
    worker = threading.Thread(target=app._pump_output, args=(proc, callback), daemon=True)
    worker.start()
    received = []
    while True:
        item = app._line_queue.get(timeout=5)
        if isinstance(item, gui._DoneMarker):
            assert item.rc == 3
            assert item.callback is callback
            break
        assert len(item) <= gui._OUTPUT_CHUNK_CHARS
        received.append(item)
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert "".join(received) == text + "\n[exit code 3]\n"


# ─── _write_run_log / _default_run_log_filename (Save… on History) ───────────

def test_a_saved_log_has_a_header_and_the_output(tmp_path):
    rec = gui._RunRecord(started_at="2026-06-16 12:00:00",
                         argv_str="spindoctor audit --all", dry_run=True)
    rec.append("doing the thing\n")
    rec.exit_code = 0
    gui._write_run_log(rec, tmp_path / "log.txt")
    text = (tmp_path / "log.txt").read_text(encoding="utf-8")
    assert "\nStarted: 2026-06-16 12:00:00\n" in text
    assert "\nPreview\n" in text
    assert "spindoctor audit --all" in text
    assert text.endswith("doing the thing\n")


@pytest.mark.parametrize("slug,expected", [
    pytest.param("audit", "2026-06-16_12-00-00_audit.txt", id="command-slug"),
    # Empty slug (e.g. synthetic record not created via _run_cli) → "run".
    pytest.param("", "2026-06-16_12-00-00_run.txt", id="no-slug-falls-back"),
])
def test_default_run_log_filename(slug, expected):
    rec = gui._RunRecord(started_at="2026-06-16 12:00:00",
                         argv_str="spindoctor audit --all", dry_run=True)
    rec.command_slug = slug
    assert gui._default_run_log_filename(rec) == expected


# ─── _typeahead_find_match (dropdown letter-key jump) ─────────────────────────

@pytest.mark.parametrize("values,query,expected", [
    pytest.param(["Atari", "Genesis", "MAME", "NES", "SNES"], "g", 1,
                 id="jumps-to-first-letter"),
    pytest.param(["Atari", "Genesis", "MAME"], "G", 1, id="case-insensitive"),
    pytest.param(["Atari", "MAME"], "z", None, id="no-match-returns-none"),
    pytest.param([], "a", None, id="empty-values-returns-none"),
])
def test_typeahead_find_match(values, query, expected):
    assert gui._typeahead_find_match(values, query, 0) == expected


def test_typeahead_find_match_cycles_to_next_match_on_repeat():
    """Repeat presses of the same letter should advance past the
    previous match instead of always landing on the first one."""
    values = ["Game Boy", "Game Gear", "Genesis"]
    first = gui._typeahead_find_match(values, "g", 0)
    assert first == 0
    second = gui._typeahead_find_match(values, "g", first + 1)
    assert second == 1
    # Wraps back around to the first match once the list is exhausted.
    third = gui._typeahead_find_match(values, "g", second + 1)
    assert third == 2
    fourth = gui._typeahead_find_match(values, "g", third + 1)
    assert fourth == 0


# ─── _format_argv ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("argv,expected", [
    pytest.param(["spindoctor", "audit", "--system", "Sega Naomi"],
                 'spindoctor audit --system "Sega Naomi"', id="quotes-args-with-spaces"),
    pytest.param(["spindoctor", "doctor"], "spindoctor doctor",
                 id="simple-args-unquoted"),
])
def test_format_argv(argv, expected):
    assert gui._format_argv(argv) == expected


# ─── Tk-session guard ─────────────────────────────────────────────────────────


@pytest.fixture(scope="module", autouse=True)
def _keep_tcl_alive():
    """Prevent Tcl_Finalize() from being called between Tk tests.

    On Windows, destroying the last live tk.Tk() root causes _tkinter to call
    Tcl_Finalize().  A subsequent tk.Tk() call then fails because Tcl cannot
    be re-initialized in the same process (confirmed: smoke test destroys its
    root, GC finalizes the TkApp, Tcl is finalized, menu test's tk.Tk() then
    raises TclError — 1 failed, 135 passed on windows-2022 / Python 3.12).
    Keeping one hidden root alive for the entire module means individual tests
    can freely create and destroy their own roots without triggering
    finalization.  Does nothing if tkinter or Tk itself is unavailable.
    """
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
    except Exception:
        yield
        return
    yield
    try:
        root.destroy()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _inline_background_work(monkeypatch):
    """Run GUI background work inline so a test's patched boundaries
    (e.g. ``autostart.task_exists``) are still in effect when it executes."""
    monkeypatch.setattr(
        gui._SpinDoctorGUI, "_run_background",
        lambda self, work, on_done, on_error: _run_now(work, on_done, on_error),
    )


# ─── Tk-construction smoke test ───────────────────────────────────────────────


def _shared_grid_cells(widget):
    """Pairs of gridded widgets under *widget* that cover one cell of the same parent."""
    shared, taken = [], {}
    for child in widget.grid_slaves():
        info = child.grid_info()
        for row in range(int(info["row"]), int(info["row"]) + int(info["rowspan"])):
            for col in range(int(info["column"]), int(info["column"]) + int(info["columnspan"])):
                other = taken.setdefault((row, col), child)
                if other is not child:
                    names = {str(w.cget("text")) if "text" in w.keys() else str(w) for w in (other, child)}
                    if (row, names) not in shared:
                        shared.append((row, names))
    for child in widget.winfo_children():
        shared += _shared_grid_cells(child)
    return shared


def test_gui_constructs_against_real_tk(monkeypatch):
    """Actually instantiate the GUI against a Tk root.

    This is the regression guard for whole-class bugs that only surface
    once the layout is built — e.g. tab builders referencing widgets
    that don't exist yet (the ``_output`` AttributeError, shipped in
    v1.7.0, fixed in v1.7.1), or ttk widgets configured with options
    they don't accept (the Checkbutton ``-foreground`` TclError,
    shipped in v1.7.2, fixed in v1.8.0).
    Both bugs slipped through earlier because every other test stops
    short of constructing a window. Skips only if tkinter itself is not
    installed; CI provides xvfb on Linux and sets TCL_LIBRARY on Windows.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError:
        pytest.skip("Tkinter not available")

    # The startup update check runs on an untracked daemon thread; stub the
    # starter so no real api.github.com request can escape the test.
    monkeypatch.setattr(gui._SpinDoctorGUI, "_start_update_check", lambda self: None)
    # Both wheel-refresh and intro-video status query this Windows boundary.
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)

    app = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
    # Pages build lazily on first selection; force them all so the
    # assertions below (and the builder-crash regression guard) still
    # cover every tab.
    app._build_all_pages()

    try:
        app.root.update_idletasks()
        # Sanity: every tab builder ran without exception, including the
        # Maintenance tab (foreground TclError) and the Systems tab
        # (_output AttributeError). 16 = the documented tab count.
        assert len(app._tab_base_names) == 17
        # Pin the workflow-oriented order so a drive-by reorder doesn't
        # regress UX without anyone noticing. See `_build_layout` for
        # the rationale behind the sequencing.
        assert app._tab_base_names == list(_PAGE_ORDER)
        # Two sections in one grid cell: the later one hides the other.
        assert _shared_grid_cells(app._nb) == []
        # The hoisted widgets that have crashed in past releases:
        assert app._output is not None
        assert app._status_var is not None

        # Letter-key type-ahead must reach every *readonly* Combobox via
        # the walker (not a per-call-site attach) — check one so a future
        # tab that forgets to opt in still gets it.
        assert getattr(
            app._current_system_combo, "_spindoctor_typeahead_attached", False,
        )
        # Editable Comboboxes (free-text entry, e.g. the Game filter here
        # or the Console tab's command field) must NOT get type-ahead —
        # it would swallow every keystroke via `return "break"` instead
        # of letting the user type, which is exactly the bug this pins.
        assert not getattr(
            app._meta_game_combo, "_spindoctor_typeahead_attached", False,
        )

        # v1.9: live UI-scale changes must not raise and must round-trip
        # back to the named-font sizes. Pick a non-default scale, then
        # reset — we only care that the API works without exceptions.
        app._set_ui_scale(0.8)
        app.root.update_idletasks()
        assert abs(app._ui_scale - 0.8) < 1e-6
        app._set_ui_scale(1.25)
        app.root.update_idletasks()
        assert abs(app._ui_scale - 1.25) < 1e-6
        app._set_ui_scale(1.0)

        # Output pane toggle must flip both ways; the status-bar
        # "Show output" button exists only while the panel is hidden.
        assert app._output_visible is True
        assert app._output_toggle_btn.winfo_manager() == ""
        app._toggle_output(False)
        assert app._output_visible is False
        assert app._output_toggle_btn.winfo_manager() == "grid"
        app._toggle_output(True)
        assert app._output_visible is True
        assert app._output_toggle_btn.winfo_manager() == ""

        # "Show passwords" shows all three, and hides them again.
        pw_entry = app._cred_entries["screenscraper_pass"]
        hidden = [key for key, entry in app._cred_entries.items() if str(entry.cget("show")) == "*"]
        assert hidden == ["screenscraper_pass", "screenscraper_devpassword", "thegamesdb_key"]
        for shown in (True, False):
            app._show_passwords_var.set(shown)
            app._show_passwords()
            assert {str(app._cred_entries[key].cget("show")) for key in hidden} == {"" if shown else "*"}

        # Right-click context menu must be attached to credential
        # entries (covered by the walker, not a per-call-site attach).
        assert getattr(pw_entry, "_spindoctor_ctxmenu_attached", False)
    finally:
        app.root.destroy()

def test_pages_build_lazily_on_first_selection(monkeypatch):
    """Pages other than the opening one defer widget construction.

    Startup cost is the whole point of the deferral, so pin both halves:
    unvisited pages have no widgets yet, and selecting a page (by
    sidebar/keyboard path or by a direct notebook tab click) builds it
    exactly once before the autoload/sidebar-sync handlers run.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError:
        pytest.skip("Tkinter not available")

    monkeypatch.setattr(gui._SpinDoctorGUI, "_start_update_check", lambda self: None)
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)

    app = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
    try:
        assert len(app._tab_base_names) == 17
        opening = app._tab_base_names[int(app._nb.index("current"))]
        # History fills its own space so it stays eager; everything else
        # except the opening page is deferred.
        assert set(app._lazy_pages) == (
            set(app._tab_base_names) - {opening, "History"}
        )
        assert not hasattr(app, "_gwm_system_var")

        # Sidebar / Ctrl+N / nav path.
        app._select_page("Games")
        assert "Games" not in app._lazy_pages
        assert app._gwm_system_var is not None
        built_tree = app._gwm_tree
        app._select_page(opening)
        app._select_page("Games")
        # Re-selecting does not rebuild the page's widgets.
        assert app._gwm_tree is built_tree

        # A direct notebook tab click takes the tab-change binding.
        idx = app._tab_base_names.index("Metadata & Media")
        app._nb.select(idx)
        app.root.update()
        assert "Metadata & Media" not in app._lazy_pages
        assert app._meta_system_var is not None
    finally:
        app.root.destroy()

def test_gui_menu_commands_are_safe_to_invoke(monkeypatch):
    """Walk every File / View / Help menu entry and invoke it.

    Regression guard for menu commands that reference widgets or
    methods that don't exist — same class of bug as v1.7.0's `_output`
    AttributeError, but for the menubar rather than tab builders. The
    base smoke test exercises construction; this one proves every
    menu item can actually be clicked.

    External side effects are stubbed at the module level (``gui.os``,
    ``gui.subprocess``), heavy Toplevel-opening handlers that scan
    the filesystem are stubbed on the instance, and ``Exit`` is
    skipped (it destroys ``root`` and would tear down the test).
    """
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError:
        pytest.skip("Tkinter not available")

    # Patch external surfaces before the GUI is constructed so the
    # post-construction startup checks don't fire real OS commands.
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: None)
    monkeypatch.setattr(gui.os, "startfile",
                        lambda *_a, **_k: None, raising=False)
    from spindoctor import update_check
    monkeypatch.setattr(update_check, "check_for_update", lambda _v: None)
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)
    # The heavy Toplevel-opening menu commands spawn worker threads
    # that hit the filesystem and call ``root.after`` — neither is
    # safe in a unit test that destroys the root immediately after.
    # Stub them out on the CLASS *before* construction so the
    # ``command=self._show_…`` references the menu captures point at
    # the no-op, not the real method.
    # ``_manual_update_check`` spawns a worker thread that calls
    # ``root.after(...)`` to marshal its result back to the main loop;
    # if that thread fires after the test destroys ``root`` it leaks
    # a thread-level exception. The dedicated
    # ``test_manual_update_check_does_not_block_main_thread`` already
    # covers the behavior — here we only need the menu command to
    # resolve without blowing up.
    monkeypatch.setattr(gui._SpinDoctorGUI,
                        "_manual_update_check", lambda self: None)

    app = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
    # Menu commands must work against fully built pages.
    app._build_all_pages()
    callback_errors = []
    monkeypatch.setattr(
        app.root, "report_callback_exception",
        lambda *exc: callback_errors.append(exc),
    )

    try:
        # Silence the messagebox dialogs that some handlers open — they
        # would otherwise block until the user clicks OK.
        for fn in ("showinfo", "showwarning", "showerror"):
            monkeypatch.setattr(app.messagebox, fn,
                                lambda *_a, **_k: None, raising=False)
        monkeypatch.setattr(app.messagebox, "askyesno",
                            lambda *_a, **_k: False, raising=False)
        # Suppress preference persistence — the View menu's UI-scale
        # radiobuttons and "Show output pane" checkbutton would
        # otherwise write to the real ``~/.spindoctor/config.json``,
        # leaking state into subsequent tests that read it back.
        monkeypatch.setattr(app, "_persist_ui_pref", lambda **_k: None)

        # Walk the menubar and invoke every command-bearing entry.
        # ``Menu.invoke`` is the documented way to fire a menu entry
        # from code — it's exactly what Tk does on a real click.
        menubar = app.root.nametowidget(app.root.cget("menu"))
        invoked = 0
        for sub_name in menubar.children:
            submenu = menubar.children[sub_name]
            last = submenu.index("end")
            if last is None:
                continue
            for i in range(last + 1):
                entry_type = submenu.type(i)
                if entry_type not in ("command", "checkbutton", "radiobutton"):
                    continue
                # Skip Exit — it destroys root and would kill the test.
                try:
                    label = submenu.entrycget(i, "label")
                except tk.TclError:
                    label = ""
                if label == "Exit":
                    continue
                submenu.invoke(i)
                invoked += 1
        # Sanity: at least every File/Help/View entry minus Exit got
        # invoked. If this drops to a tiny number the walker is silently
        # skipping things.
        assert invoked >= 10, f"only invoked {invoked} menu entries"
        # Pump the loop so background `root.after(0, …)` callbacks
        # (e.g. the manual update check's result handler) run before
        # we destroy the root.
        app.root.update_idletasks()
        app.root.update()
        assert callback_errors == [], callback_errors
    finally:
        app.root.destroy()


def test_manual_update_check_does_not_block_main_thread():
    """`_manual_update_check` must run the network call on a worker
    thread so a slow GitHub doesn't freeze the GUI.

    Regression guard: the original implementation called
    ``update_check.check_for_update`` synchronously on the menu-click
    handler. With urllib's 5 s timeout that meant the entire window
    hung for up to 5 s on offline machines (the exact target user is
    cabinet owners with intermittent network). Make this test fail if
    anyone "simplifies" the helper back to a synchronous call.
    """
    import threading
    import time
    from spindoctor import update_check

    # Stub the GUI's external surfaces just enough that the handler
    # can run without a real Tk root.
    class _Root:
        def after(self, _delay, func, *args):
            # Run the marshaled callback inline so the worker's
            # "hop back to the main thread" path completes promptly —
            # we're testing that the *outer* call doesn't block, not
            # the after-marshal mechanics.
            func(*args)

    class _Messagebox:
        @staticmethod
        def showinfo(*_a, **_k):
            pass

        @staticmethod
        def askyesno(*_a, **_k):
            return False

    worker_done = threading.Event()
    started = threading.Event()
    finish_check = threading.Event()

    stub = type("Stub", (), {})()
    stub.root = _Root()
    stub.messagebox = _Messagebox
    stub._set_status = lambda _msg: None
    stub._open_url = lambda _u: None
    # Run the worker's hand-off to the Tk thread inline.
    stub._call_on_tk = lambda fn, *args: fn(*args)
    # The worker hits one of these after ``check_for_update`` returns;
    # provide no-op stubs so the worker thread doesn't raise on exit.
    stub._on_manual_update_result = lambda _r: worker_done.set()
    stub._on_manual_update_failed = lambda _m: worker_done.set()
    stub._on_manual_update_disabled = lambda _m: worker_done.set()

    def slow_check(_version):
        started.set()
        # Block until the test releases us — proves the call is on a
        # worker thread, not the test thread.
        finish_check.wait(timeout=5.0)
        return None

    original = update_check.check_for_update
    update_check.check_for_update = slow_check
    try:
        t0 = time.monotonic()
        gui._SpinDoctorGUI._manual_update_check(stub)
        elapsed = time.monotonic() - t0
        # Must return promptly — if it blocked on the network call
        # this would be ≥ 5 s. Even a generous bound catches the
        # regression while staying robust on slow CI.
        assert elapsed < 0.5, f"_manual_update_check blocked for {elapsed:.2f}s"
        # And the worker thread must have actually been started.
        assert started.wait(timeout=2.0), "worker thread never started"
    finally:
        finish_check.set()
        # Wait for the worker to drain so it doesn't surface as an
        # unhandled thread exception after the test returns.
        worker_done.wait(timeout=2.0)
        update_check.check_for_update = original


def test_gui_survives_missing_keysym_in_bind_all(monkeypatch):
    """Simulate a Tk build whose keysym table is missing ``grave`` — the
    exact failure mode that shipped to Windows users on v1.9.0, where
    the Python 3.8 Tcl/Tk that PyInstaller bundles doesn't know the X11
    ``grave`` keysym and ``bind_all("<Control-grave>", ...)`` raised
    ``TclError: bad event type or keysym "grave"``, crashing startup
    before the main window appeared.

    Windows CI runs Python 3.12 (a newer Tk that *does* recognize
    ``grave``), so the smoke test above passes on Windows even though
    the frozen 3.8 build is broken. This test patches ``bind_all`` to
    reject any "grave-ish" keysym and asserts the GUI still constructs
    — proving keyboard shortcuts degrade gracefully instead of taking
    the whole app down with them.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError:
        pytest.skip("Tkinter not available")

    root_probe = tk.Tk()
    root_probe.destroy()

    # Same daemon-thread update check as the construction smoke: no network.
    monkeypatch.setattr(gui._SpinDoctorGUI, "_start_update_check", lambda self: None)
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)

    original_bind_all = tk.Misc.bind_all

    # Simulate every X11-only keysym we use in shortcut bindings —
    # any of these may be absent from the Tcl/Tk that ships with
    # Python 3.8 on Windows. The GUI must degrade gracefully on all
    # of them, not just `grave`.
    missing = ("grave", "quoteleft", "asciigrave", "KP_Add", "KP_Subtract")

    def picky_bind_all(self, sequence=None, func=None, add=None):
        if sequence and any(name in sequence for name in missing):
            raise tk.TclError(f'bad event type or keysym in "{sequence}"')
        return original_bind_all(self, sequence, func, add)

    tk.Misc.bind_all = picky_bind_all
    try:
        app = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
        try:
            app.root.update_idletasks()
            # Every tab built despite the missing keysyms. The exact tab
            # order is pinned once, in the construction smoke above.
            assert len(app._tab_base_names) == 17
        finally:
            app.root.destroy()
    finally:
        tk.Misc.bind_all = original_bind_all


def test_safe_bind_all_swallows_tclerror():
    """Pure-unit guard: ``_safe_bind_all`` must never propagate a
    ``TclError`` to the caller, regardless of which keysym Tk rejects.

    The whole-GUI smoke above is the integration check; this one runs
    everywhere (no display required) and protects the helper itself
    from being "simplified" back into a bare ``bind_all`` during a
    future refactor.
    """
    class _FakeTclError(Exception):
        pass

    class _FakeTk:
        TclError = _FakeTclError

    class _FakeRoot:
        def __init__(self):
            self.accepted = []

        def bind_all(self, sequence, callback):
            if "grave" in sequence:
                raise _FakeTclError('bad event type or keysym "grave"')
            self.accepted.append(sequence)

    stub = type("Stub", (), {})()
    stub.tk = _FakeTk
    stub.root = _FakeRoot()

    # Bound method invocation mirrors how `_build_layout` calls it.
    assert gui._SpinDoctorGUI._safe_bind_all(
        stub, "<Control-Key-1>", lambda _e: None) is True
    assert gui._SpinDoctorGUI._safe_bind_all(
        stub, "<Control-grave>", lambda _e: None) is False
    assert stub.root.accepted == ["<Control-Key-1>"]


# ─── module-level helpers reachable without Tk ────────────────────────────────

def test_clamp_ui_scale_clamps_extremes():
    assert gui._clamp_ui_scale(0.1) == gui.UI_SCALE_MIN
    assert gui._clamp_ui_scale(5.0) == gui.UI_SCALE_MAX
    assert gui._clamp_ui_scale(1.0) == 1.0
    assert gui._clamp_ui_scale("garbage") == 1.0


def test_ui_scale_presets_includes_1x():
    # The reset action snaps to 1.0; if the presets ever lose that entry
    # the View menu radio would have no preset corresponding to "default".
    assert 1.0 in gui.UI_SCALE_PRESETS


# ─── 2.0-era surfaces with no smoke coverage before now ──────────────────────
#
# The GUI features added during the 2.0 cycle — the Output
# find bar, the check buttons,
# and the drag-and-drop folder hook — multi-widget surfaces that are
# *exactly* the shape of bug the project memory flags as having shipped
# twice already (the v1.7.0 `_output` AttributeError, the v1.7.2
# Checkbutton `-foreground` TclError). The construction smoke at the
# top of this file catches whole-window failures; these tests pin the
# specific construct / invoke / teardown paths for each surface so a
# refactor can't silently break them.



class _Value:
    """Only the get/set contract needed by logic methods; no implicit traces."""

    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def _override_gui():
    """Shared header and ID form, without system/game-change Tk traces."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._meta_scope_var = _Value("this")
    app._meta_system_var = _Value()
    app._meta_game_var = _Value()
    app._gameovr_ss_id_var = _Value()
    app._gameovr_tgdb_id_var = _Value()
    app._gameovr_steam_id_var = _Value()
    app._steam_url_var = _Value()
    app._flash_validation = Mock()
    app._set_status = Mock()
    return app


def _steam_gui():
    """Steam callback state; widget mocks expose only configure()."""
    app = _override_gui()
    media_types = ("video", "snap", "background", "artwork", "wheel")
    app._steam_cands = {}
    app._steam_target = app._steam_request = None
    app._global_apply_var = _Value(True)
    app._steam_pick_vars = {mt: _Value("— scan first —") for mt in media_types}
    app._steam_pick_combos = {mt: Mock(spec=["configure"]) for mt in media_types}
    app._steam_preview_btns = {mt: Mock(spec=["configure"]) for mt in media_types}
    app._steam_store_btn = Mock(spec=["configure"])
    app._steam_quality_var = _Value("Best (1080p)")
    app._steam_overwrite_var = _Value(False)
    app._flash_status = Mock()
    # A swallowed callback error must fail happy-path tests, not turn into
    # a false pass after the guard resets the pickers.
    app._report_action_error = Mock(side_effect=AssertionError("unexpected Steam error"))
    return app


def _process_gui(monkeypatch):
    """Process lifecycle state, isolating widget rendering and reader threads."""
    import queue

    monkeypatch.setattr(gui.threading, "Thread", Mock())
    app = object.__new__(gui._SpinDoctorGUI)
    app._proc = None
    app._current_run = None
    app._run_history = []
    app._line_queue = queue.Queue()
    app._stop_btn = Mock(spec=["configure"])
    app.messagebox = SimpleNamespace(showinfo=Mock(), showerror=Mock())
    app._append_output = Mock()
    app._set_status = Mock()
    app._set_busy = Mock()
    app._refresh_logs_tab = Mock()
    return app


def _build_gui_for_test(monkeypatch):
    """Construct a real `_SpinDoctorGUI` for the 2.0-surface tests.

    Constructs a real ``_SpinDoctorGUI`` for the 2.0-surface tests. Skips
    only if tkinter itself is not installed; CI provides xvfb on Linux and
    sets TCL_LIBRARY on Windows. Mirrors the harness used by
    ``test_gui_constructs_against_real_tk`` and
    ``test_gui_menu_commands_are_safe_to_invoke``.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError:
        pytest.skip("Tkinter not available")

    # Stub the subprocess + startfile surfaces so any post-construction
    # callbacks (notably the manual update check on first paint) can't
    # touch the real shell. The startup update check runs on an untracked
    # daemon thread — stub its starter so no real api.github.com request
    # can escape into a later test's network-guard window.
    monkeypatch.setattr(gui._SpinDoctorGUI, "_start_update_check", lambda self: None)
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: None)
    monkeypatch.setattr(gui.os, "startfile",
                        lambda *_a, **_k: None, raising=False)
    from spindoctor import update_check
    monkeypatch.setattr(update_check, "check_for_update", lambda _v: None)
    # Intro Video tab construction queries Task Scheduler autorun status,
    # which on Windows shells out to real schtasks.exe via the stubbed
    # Popen above (raising TypeError there) — stub it like test_introvideo*.
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)

    # A real message box waits for a click that never comes, and the run hangs.
    def unanswered(title=None, message=None, **_options):
        raise AssertionError(f"a message box opened that the test doesn't answer: {title}: {message}")
    for name in ("showinfo", "showwarning", "showerror", "askyesno", "askyesnocancel",
                 "askokcancel", "askquestion", "askretrycancel"):
        monkeypatch.setattr(messagebox, name, unanswered)

    # The app's variables go to the first Tk root there is. With the one that
    # _keep_tcl_alive holds open, they never see what a test types in a field.
    monkeypatch.setattr(tk, "_default_root", None)
    app = gui._SpinDoctorGUI(tk, ttk, filedialog, messagebox, scrolledtext)
    # Tests reach page widgets directly; build every page up front.
    app._build_all_pages()
    return app, tk


def test_no_second_window_stays_when_drag_and_drop_cannot_load(monkeypatch):
    """tkinterdnd2 opens its window first, and the app's fields then went to that empty one."""
    import types

    def dnd_window():
        import tkinter
        opened.append(tkinter.Tk())
        raise RuntimeError("Unable to load tkdnd library.")
    opened = []
    fake = types.ModuleType("tkinterdnd2")
    fake.TkinterDnD = SimpleNamespace(Tk=dnd_window)
    monkeypatch.setitem(sys.modules, "tkinterdnd2", fake)
    app, tk = _build_gui_for_test(monkeypatch)
    try:
        assert tk._default_root is app.root and not app._dnd_available
        with pytest.raises(tk.TclError):
            opened[0].winfo_exists()
    finally:
        app.root.destroy()


def test_custom_wheels_has_no_manual_setup_panel(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        frames = [w for w in descendants(app._nb) if w.winfo_class() == "TLabelframe"]
        assert {"Favorites", "Tools on a wheel", "Beside HyperSpin"} <= {str(w.cget("text")) for w in frames}
        assert not any("Manual setup" in str(w.cget("text")) for w in frames)
    finally:
        app.root.destroy()


def test_output_widget_trims_chars_lines_and_invalidates_find_indices(monkeypatch):
    monkeypatch.setattr(gui, "_WIDGET_OUTPUT_CHARS", 200)
    monkeypatch.setattr(gui, "_WIDGET_OUTPUT_LINES", 10)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._line_queue.maxsize == gui._OUTPUT_QUEUE_ITEMS
        app._find_matches = ["1.0"]
        app._find_cursor = 0
        app._append_output("x" * 1000)
        text = app._output.get("1.0", "end-1c")
        assert len(text) <= 200
        assert text.startswith(gui._OUTPUT_TRUNCATED)
        assert app._find_matches == []
        assert app._find_cursor == -1
        app._append_output("line\n" * 50 + "final status")
        text = app._output.get("1.0", "end-1c")
        assert len(text) <= 200
        assert len(text.splitlines()) <= 10
        assert text.endswith("final status")
        app._clear_output()
        app._append_output("")
        assert app._output.get("1.0", "end-1c") == ""
    finally:
        app.root.destroy()


def test_find_bar_open_navigates_and_close(monkeypatch):
    """Open the find bar, seed the Output buffer, walk matches, close.

    Regression guard for `_find_open` / `_refresh_find_matches` /
    `_find_next` / `_find_prev` / `_find_close` — multi-widget
    construction in `_build_layout` plus runtime tag-management against
    the ScrolledText. Previously zero coverage despite being a primary
    Ctrl+F-driven UX surface.
    """
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        # Seed the Output panel with content the find bar can scan over.
        # Use `_append_output` so the same insert path users hit is
        # exercised (write to a disabled Text widget via re-enable hack).
        app._append_output(
            "Audit complete: nes ok\nAudit complete: snes ok\n"
            "Audit complete: gba failed\n"
        )

        # Open: the find bar should be packed (manager set to 'pack'),
        # the entry focused, and `_refresh_find_matches` should have
        # run (empty query → 0 matches).
        app._find_open()
        app.root.update_idletasks()
        app.root.update()
        assert app._find_bar.winfo_manager() == "pack"
        assert app._find_match_var.get() == ""

        # Typing a query updates the count via the StringVar trace.
        app._find_var.set("Audit")
        app.root.update_idletasks()
        assert app._find_matches, "expected matches for 'Audit'"
        assert "of" in app._find_match_var.get()

        # Next/Prev rotate the cursor through the match list without raising.
        starting_cursor = app._find_cursor
        app._find_next()
        assert app._find_cursor != starting_cursor or len(app._find_matches) == 1
        app._find_prev()
        # Prev from the original position wraps; either way it must not raise.

        # Close clears highlights and unpacks the bar (no manager).
        app._find_close()
        app.root.update_idletasks()
        assert app._find_bar.winfo_manager() == ""
        assert app._find_matches == []
        assert app._find_match_var.get() == ""
    finally:
        app.root.destroy()


def test_find_counts_what_arrives_after_the_search(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    later = []
    try:
        monkeypatch.setattr(app.root, "after", lambda _ms, call=None: later.append(call) or "id")
        app._append_output("one wheel\nno hit\ntwo wheel\n")
        assert not later                    # Find is closed
        app._find_open()
        app._find_var.set("wheel")
        app._find_next()
        assert app._find_match_var.get() == "2 of 2"
        seen = Mock()
        monkeypatch.setattr(app._output, "see", seen)
        monkeypatch.setattr(app, "_output_tail_visible", lambda: False)
        monkeypatch.setattr(app._output, "winfo_ismapped", lambda: True)
        app._append_output("three wheel\n")
        app._append_output("four wheel\n")
        [count] = later                     # once for both
        count()
        assert app._find_match_var.get() == "2 of 4"
        seen.assert_not_called()            # the view stays where you read
        # The match you were at is trimmed away: the next one is the first again.
        app._clear_output()
        app._append_output("five wheel\n")
        later[-1]()
        assert app._find_match_var.get() == "1 match"
        app._find_next()
        assert app._find_match_var.get() == "1 of 1"
        app._find_close()
        app._find_bar.pack_forget()         # which a window that isn't shown skips
        app._append_output("six wheel\n")
        assert len(later) == 2
    finally:
        app.root.destroy()


def test_right_click_pastes_in_the_console_box(monkeypatch):
    """The guide promises the menu for text fields; the box you type commands in had none."""
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Console")
        app.root.update_idletasks()
        gui._walk_attach_context_menus(app.root, app.tk)
        boxes = [w for w in _descendants(app.root) if w.winfo_class() == "TCombobox"]
        console = app._custom_entry
        assert all(bool(w.bind("<Button-3>")) is (str(w.cget("state")) != "readonly") for w in boxes)
        menus = []
        monkeypatch.setattr(app.tk.Menu, "tk_popup", lambda menu, *_a: menus.append(menu))
        gui._attach_context_menu(console, app.tk)
        app.root.clipboard_clear()
        app.root.clipboard_append("doctor")
        app._custom_var.set("")
        console.event_generate("<Button-3>", x=1, y=1)
        [menu] = menus
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) == "command"]
        assert labels == ["Cut", "Copy", "Paste", "Select all"]
        menu.invoke(labels.index("Paste"))
        assert app._custom_var.get() == "doctor"
    finally:
        app.root.destroy()


def test_right_click_on_a_setup_folder_opens_it(monkeypatch, tmp_path):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Setup")
        box, = (w for w in _descendants(app.root) if w.winfo_class() == "TEntry"
                and str(w.cget("textvariable")) == str(app._setup_vars["roms_dir"]))
        app._setup_vars["roms_dir"].set(str(tmp_path))
        app._open_path = Mock()
        menus = []
        monkeypatch.setattr(app.tk.Menu, "tk_popup", lambda menu, *_a: menus.append(menu))
        gui._attach_context_menu(box, app.tk)
        box.event_generate("<Button-3>", x=1, y=1)
        assert menus[0].entrycget(0, "label") == "Open folder"
        menus[0].invoke(0)
        assert app._open_path.call_args.args[0] == tmp_path
    finally:
        app.root.destroy()


def test_find_bar_handles_no_matches_gracefully(monkeypatch):
    """A query that matches nothing should report '0 matches' and not
    crash subsequent Next/Prev calls (they're guarded against empty match lists).
    """
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._append_output("only the lonely\n")
        app._find_open()
        app._find_var.set("zzz-never-matches")
        app.root.update_idletasks()
        assert app._find_match_var.get() == "0 matches"
        # Both navigation calls should no-op rather than raise.
        app._find_next()
        app._find_prev()
        app._find_close()
    finally:
        app.root.destroy()


def test_help_dialogs_construct(monkeypatch):
    """Help-menu Toplevels build cleanly.

    Construction-time bugs in these dialogs are the precise shape of the
    AttributeError-on-missing-widget class the project memory warns about.
    The menu-walk test invokes the same menu entries, but Tk routes handler
    exceptions to report_callback_exception, so invocation alone cannot
    prove the window was actually built — assert existence here.
    """
    app, tk_mod = _build_gui_for_test(monkeypatch)
    try:
        # Each opener builds a modal Toplevel; snapshot the root's children
        # before/after to capture it, assert on its title, then destroy it.
        for opener, title_fragment in (
            (app._show_keyboard_shortcuts, "Keyboard shortcuts"),
        ):
            before = set(app.root.winfo_children())
            opener()
            app.root.update_idletasks()
            new_windows = [
                w for w in (set(app.root.winfo_children()) - before)
                if isinstance(w, tk_mod.Toplevel)
            ]
            titles = [w.title() for w in new_windows]
            assert any(title_fragment in t for t in titles), titles
            for w in new_windows:
                w.destroy()
    finally:
        app.root.destroy()


def _end_step(app, output="", rc=0):
    """End the command that is running, with *output* and exit code *rc*."""
    app._current_run.append(output)
    app._on_proc_done(gui._DoneMarker(rc, app._proc_on_complete, app._proc))


def _checking_gui(monkeypatch, *ticked, every=True, **options):
    """A GUI on Diagnostics, with the checks *ticked*."""
    app = _running_gui(monkeypatch)
    app._show_findings = Mock()
    app._system_var, app._check_every_var = _Value("NES"), _Value(every)
    app._game_check_vars = {key: _Value(key in ticked) for key, _label, _command in gui._GAME_CHECKS}
    app._audit_no_media_var = _Value(options.get("no_media", False))
    app._audit_detailed_var = _Value(options.get("detailed", False))
    return app


def _sent(app):
    return [call.args[0][1:] for call in app.started.call_args_list]


_ATTENTION = "Needs attention:\n  {} {}\n      Fix: Games → Remove\n"


@pytest.mark.parametrize("audit, dupes, tag, verdict, found", [
    ((_ATTENTION.format("✗", "3 games have no ROM"), 0), ("", 0), "found problems", "1 thing needs attention.", 1),
    ((_ATTENTION.format("⚠", "9 games miss art"), 0), (_ATTENTION.format("⚠", "1 game has copies"), 0), "done",
     "Nothing is broken. 2 things could be better.", 2),
    (("", 1), (_ATTENTION.format("✗", "1 game has copies"), 0), "failed",
     "Missing games, info, and art couldn't finish: Output says why. 1 thing needs attention.", 1),
    (("", 0), ("", 0), "done", "No problems found.", 0),
])
def test_check_games_says_what_each_check_found(monkeypatch, audit, dupes, tag, verdict, found):
    """Goes on after a check that fails, and the exit code alone never counts as fine."""
    app = _checking_gui(monkeypatch, "missing", "duplicates")
    app._run_game_checks()
    _end_step(app, *audit)
    _end_step(app, *dupes)
    assert _sent(app) == [["audit", "--all"], ["find-dupes", "--all", "--cross-systems"]]
    row = app._run_history[-1]
    assert row.argv_str == "Check games, every system" and row.tag() == tag
    assert verdict in row.joined_output() and row.joined_output() in app._append_output.call_args.args[0]
    line, rows = app._show_findings.call_args.args[:2]
    assert line == f"Check games, every system: {verdict}"
    assert len(rows) == found and all((row.page, row.button) == ("Games", "Remove") for row in rows)
    assert app._chain_progress is None


def test_check_games_sends_the_ticked_checks_for_one_system(monkeypatch):
    """None of them is a preview of something, so they don't end with "turn on Apply changes"."""
    app = _checking_gui(monkeypatch, *(key for key, _label, _command in gui._GAME_CHECKS), every=False,
                        no_media=True, detailed=True)
    app._global_apply_var = _Value(True)
    app._run_game_checks()
    for _ in gui._GAME_CHECKS:
        _end_step(app)
    one = ["--system", "NES"]
    assert _sent(app) == [["audit", *one, "--no-media", "--detailed"], ["find-dupes", *one], ["find-misplaced", *one],
                          ["find-orphan-media", *one], ["check-discs", *one], ["check-videos", *one],
                          ["check-archive-ext", *one]]
    assert {record.tag() for record in app._run_history} == {"done"}
    from spindoctor.cli import cli
    for args in _sent(app):
        cli.commands[args[0]].make_context(args[0], args[1:])


def test_check_my_cabinet_reads_only_also_with_apply_changes_on(monkeypatch):
    """With Apply changes on it also wrote settings files and themes."""
    app = _checking_gui(monkeypatch)
    app._global_apply_var = _Value(True)
    app._run_cabinet_check()
    _end_step(app, _ATTENTION.format("✗", "No ROMs folder"), 2)
    assert _sent(app) == [["doctor"]]
    assert [record.tag() for record in app._run_history] == ["found problems"]     # no second row for one check
    assert app._show_findings.call_args.args[0] == "Check my cabinet: 1 thing needs attention."


@pytest.mark.parametrize("step", [1, 2])
def test_a_stopped_check_is_not_a_failed_check(monkeypatch, step):
    app = _checking_gui(monkeypatch, "missing", "duplicates")
    app._run_game_checks()
    for _ in range(step - 1):
        _end_step(app)
    app._stop_requested = True
    _end_step(app, rc=-15)
    assert app.started.call_count == step and app._chain_progress is None
    assert [r.tag() for r in app._run_history][-1] == "stopped"
    assert f"You stopped this check at {step} of 2" in app._run_history[-1].joined_output()
    assert "you stopped it" in app._show_findings.call_args.args[0]


def test_save_as_csv_gives_each_check_its_own_file(monkeypatch, tmp_path):
    """Their columns differ. A file that is there already stays."""
    (tmp_path / "games-duplicates.csv").write_text("mine", encoding="utf-8")
    for ticked, names in ((("missing",), ["games.csv"]),
                          (("missing", "duplicates"), ["games-missing.csv", "games-duplicates_2.csv"])):
        app = _checking_gui(monkeypatch, *ticked)
        monkeypatch.setattr(gui, "load_config", lambda: SimpleNamespace(output_dir=str(tmp_path)))
        app.filedialog = Mock()
        app.filedialog.asksaveasfilename.return_value = ""
        app._save_game_checks()
        app.started.assert_not_called()
        app.filedialog.asksaveasfilename.return_value = str(tmp_path / "games.csv")
        app._save_game_checks()
        for _ in ticked:
            _end_step(app)
        assert [args[args.index("--report") + 1] for args in _sent(app)] == [str(tmp_path / name) for name in names]


def test_every_fix_a_check_names_is_on_its_page(monkeypatch):
    """A page or a button that got another name left the list of problems pointing at nothing."""
    from spindoctor import _findings

    places = {(page, button) for _start, page, button in _findings._BUTTONS}
    for name in ("cli.py", "_findings.py"):
        source = (Path(gui.__file__).parent / name).read_text(encoding="utf-8")
        places |= set(re.findall(r'"?page"?[=:] ?"([^"]+)",\s*"?button"?[=:] ?"([^"]+)"', source))
        places |= set(re.findall(r'^\s+"([A-Z][^"]+)", "([A-Z][^"]+)", minor=True', source, re.M))
    assert ("Games", "Remove from wheel…") in places and ("Diagnostics", "Fix videos") in places
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        missing = []
        for page, button in sorted(places):
            app._select_page(page)
            if app._find_control(button) is None:
                missing.append(f"{page}: {button}")
        assert missing == []
    finally:
        app.root.destroy()


def test_a_finding_leads_to_its_button(monkeypatch):
    """Also to one in a fold, in a menu, or a box named by a label."""
    from spindoctor._findings import COMMAND_PAGE, Finding
    from spindoctor.gui_parts import Fold, menu_button

    app, tk = _build_gui_for_test(monkeypatch)
    focused = []
    monkeypatch.setattr(tk.Misc, "focus_set", lambda widget: focused.append(widget))
    try:
        for page in ("Games", "Diagnostics"):
            app._select_page(page)
        page = app.root.nametowidget(app._nb.tabs()[app._tab_base_names.index("Games")])
        fold = Fold(app, page, "Clean up")
        fold.frame.pack()
        menu = menu_button(app, fold.body, "More", (("Take out…", lambda: None), None))
        app.ttk.Label(fold.body, text="Where it is:").pack()
        box = app.ttk.Entry(fold.body)
        box.pack()
        menu.pack()
        other = Fold(app, page, "Settings for NES (2)")
        other.frame.pack()
        app._show_findings("2 things", [
            Finding("Minor", COMMAND_PAGE, 'pc-rename "PC Games"', minor=True), Finding("A", "Games", "Take out"),
            Finding("B", "Games", "Where it is"), Finding("C", "Games", "Clean up"),
            Finding("D", "Diagnostics", "Fix videos"), Finding("E", by_hand="Plug it in")])
        tree = app._attention_table.tree
        assert tree.item("0", "values") == ("A", "Games: Take out") and tree.selection() == ("0",)
        assert str(tree.item("5", "tags")[0]) == "warn"
        for at, expected in (("0", menu), ("1", box), ("2", fold.button)):
            fold.close()
            app._select_page("Diagnostics")
            tree.selection_set(at)
            app.root.update()
            app._attention_go.invoke()
            assert app._nb.index("current") == app._tab_base_names.index("Games")
            assert focused[-1] is expected
            assert fold.is_open
        app._show_control("Games", "Settings for the system")
        assert focused[-1] is other.button and other.is_open
        tree.selection_set("3")
        app.root.update()
        app._attention_go.invoke()
        assert focused[-1].cget("text") == "Fix videos"
        tree.selection_set("4")
        app.root.update()
        assert app._attention_go.instate(["disabled"]) and "Plug it in" in app._attention_fix.cget("text")
        tree.selection_set("5")
        app.root.update()
        app._attention_go.invoke()
        assert app.root.clipboard_get() == 'spindoctor pc-rename "PC Games"'
    finally:
        app.root.destroy()


@pytest.mark.parametrize("stopped, says", [(False, "failed (exit code 3)"), (True, "You stopped this")])
def test_history_says_why_a_chain_of_commands_ended(monkeypatch, stopped, says):
    """It was only said in Output, and the same way for a step you stopped."""
    app = _running_gui(monkeypatch)
    app._global_apply_var = _Value(True)
    app._wheels_table = SimpleNamespace(checked=lambda: ["recent", "played"])
    app._wheel_names = {"recent": "Recently Played", "played": "Most Played"}
    app._refresh_autorefresh_status = Mock()
    app._register_wheels_in_main_menu()
    app._stop_requested = stopped
    _end_step(app, rc=3)
    assert app.started.call_count == 1
    assert says in app._run_history[-1].joined_output()


@pytest.mark.parametrize("error", [gui.CliNotFoundError("no such program"), OSError("access denied")])
def test_history_says_why_a_command_could_not_start(monkeypatch, error):
    app = _running_gui(monkeypatch)
    if isinstance(error, OSError):
        app.started.side_effect = error
    else:
        monkeypatch.setattr(gui, "resolve_cli_command", Mock(side_effect=error))
    app._run_cli("spindoctor", ["config", "set", "screenscraper_pass", "hunter22"])
    [row] = app._run_history
    assert row.tag() == "failed" and str(error) in row.joined_output()
    assert "hunter22" not in row.argv_str


def _logs_page(app):
    """Everything History shows: the rows as (what, result), and the text of the picked one."""
    tree = app._logs_tree
    return ([tuple(map(str, tree.item(iid, "values")))[1:] for iid in tree.get_children()],
            app._logs_viewer.get("1.0", "end-1c"))


def test_history_keeps_the_picked_row_and_follows_it_while_it_runs(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
        monkeypatch.setattr(app, "_check_stuck_proc", lambda: None)
        monkeypatch.setattr(gui.threading, "Thread", Mock())
        monkeypatch.setattr(gui, "resolve_cli_command", lambda binary: ["C:\\Arcade\\SpinDoctor.exe", "--run", binary])
        app._run_cli("spindoctor", ["doctor"])
        [doctor] = app._logs_tree.get_children()
        app._logs_tree.selection_set(doctor)
        app.root.update()
        app._tell("Checking.\n")
        rows, text = _logs_page(app)
        assert rows == [("Check my cabinet", "Running")] and text.endswith("Checking.\n")
        assert "SpinDoctor.exe" in text     # the list leaves the path out, the details don't
        _end_step(app, "Overall: FAIL\n", 2)
        rows, text = _logs_page(app)
        assert rows == [("Check my cabinet", "Found problems")]
        assert re.search(r"\nFound problems, took \d+ s\n", text) and text.endswith("Overall: FAIL\n")
        # Other runs leave the picked one picked.
        app._run_cli("spindoctor", ["audit", "--all"])
        assert app._logs_tree.selection() == (doctor,)
        _end_step(app)
        assert app._logs_tree.selection() == (doctor,) and _logs_page(app)[1] == text
        assert _logs_page(app)[0] == [("Check games: missing games, info, and art, every system", "Done"),
                                      ("Check my cabinet", "Found problems")]
    finally:
        app.root.destroy()


@pytest.fixture
def history(monkeypatch, config_home, tmp_path):
    """History over made-up undo records: ``(app, rows, pick)``. ``pick(text)``
    selects a row and returns what the right side shows."""
    from spindoctor import config, edit, themes

    def record(folder, name, data):
        path = config_home / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    for module, attr, folder in ((edit, "RENAME_DIR", "renames"), (edit, "EDIT_DIR", "edits"),
                                 (themes, "THEMES_DIR", "themes")):
        monkeypatch.setattr(module, attr, config_home / folder)
    there = tmp_path / "Orbit 2.nes"
    there.write_bytes(b"rom")
    record("renames", "rename-20261103_100000.json", {
        "timestamp": "20261103_100000", "old_name": "Orbit", "new_name": "Orbit 2",
        "moves": [{"src": str(tmp_path / "Orbit.nes"), "dest": str(there)}]})
    record("themes/theme-apply-20261102_100000", "manifest.json", {"timestamp": "20261102_100000", "swaps": [
        {"target": str(tmp_path / f"{system}.png"), "backup": "b", "target_scope": system} for system in ("NES", "SNES")]})
    record("edits", "edit-20261101_100000.json", '{"games": [')
    config.save_config(config.Config())
    monkeypatch.setattr(gui, "CONFIG_DIR", config_home)
    app, _tk = _build_gui_for_test(monkeypatch)
    for name in ("showerror", "askyesno"):
        monkeypatch.setattr(app.messagebox, name, Mock(return_value=True))
    tree = app._logs_tree

    def rows():
        return [tuple(map(str, tree.item(iid, "values")))[1:] for iid in tree.get_children()]

    def pick(text):
        tree.selection_set(next(iid for iid in tree.get_children() if text in tree.item(iid, "values")[1]))
        app.root.update()
        return app._logs_viewer.get("1.0", "end-1c")

    app._select_page("History")
    app._on_tab_changed()       # Tk sends this event late to a window that isn't on screen
    yield app, rows, pick
    try:
        app.root.destroy()
    except _tk.TclError:
        pass        # the test closed it


def _past_run(app, args, when, output="", **fields):
    """A run that ended, *when* (``2026-11-03 10:00:00``) it started."""
    record = gui._RunRecord(when, "spindoctor " + " ".join(args), False if "--apply" in args else None)
    record.args = args
    record.started = gui.datetime.strptime(when, "%Y-%m-%d %H:%M:%S").timestamp()
    record.append(output)
    record.finish(fields.pop("code", 0))
    record.ended = record.started + 2
    app._run_history.append(record)
    return record


def test_history_has_the_runs_and_every_change_that_can_be_undone(history):
    """Undo was in a window of its own, sorted by folder name."""
    app, rows, pick = history
    _past_run(app, ["audit", "--system", "NES"], "2026-11-04 10:00:00")
    _past_run(app, ["rename", "--system", "NES", "--game", "Orbit", "--apply"], "2026-11-03 09:59:59", "Renamed\n")
    app._read_history()
    rename = ("Rename Orbit, NES", "Done")
    assert rows() == [("Check games: missing games, info, and art, NES", "Done"), rename,
                      ("Theme pack, NES and SNES", "Done"), ("Edit info (damaged record)", "Damaged")]
    text = pick("Rename")
    assert "Changed: 1 file. Undo brings it back." in text and text.endswith("Renamed\n")
    assert app._history_undo_btn.instate(["!disabled"])
    assert "Undoing it would:\n  Put back " in pick("Theme pack")      # it has no output of its own
    pick("Check games")
    assert app._history_undo_btn.instate(["disabled"])

    app._show_undo_list()
    assert len(rows()) == 3 and rename in rows()
    app._history_find.set("theme")
    assert rows() == [("Theme pack, NES and SNES", "Done")]
    app._history_find.set("nothing like it")
    assert not rows() and app._logs_table._empty.cget("text") == "Nothing matches."


def test_undo_on_history_previews_then_asks(history, monkeypatch):
    """It had no preview: it restored right away, also with Apply changes off."""
    app, _rows, pick = history
    monkeypatch.setattr(app, "_run_cli", Mock())
    name = "renames/rename-20261103_100000.json"
    pick("Rename")
    app._undo_selected()
    assert app._run_cli.call_args.args[1] == ["undo", name]
    app.messagebox.askyesno.assert_not_called()

    app._global_apply_var.set(True)
    app.messagebox.askyesno.return_value = False
    app._run_cli.reset_mock()
    app._undo_selected()
    question = app.messagebox.askyesno.call_args.args[1]
    assert "Rename Orbit to Orbit 2" in question and "2 changes" in question and "Orbit.nes" in question
    app._run_cli.assert_not_called()
    app.messagebox.askyesno.return_value = True
    app._undo_selected()
    assert app._run_cli.call_args.args[1] == ["undo", name, "--apply"]

    # A run of several systems: all of them, or only one.
    menus = []
    monkeypatch.setattr(app.tk.Menu, "tk_popup", lambda menu, *_at: menus.append(menu))
    pick("Theme pack")
    app._undo_selected()
    assert [menus[0].entrycget(at, "label") for at in range(3)] == ["All 2 systems", "Only NES", "Only SNES"]
    menus[0].invoke(1)
    assert app._run_cli.call_args.args[1] == ["undo", "themes/theme-apply-20261102_100000", "--system", "NES", "--apply"]
    assert "1 change:" in app.messagebox.askyesno.call_args.args[1]

    app._run_cli.reset_mock()
    pick("Edit info")
    app._undo_selected()
    app._run_cli.assert_not_called()
    assert "is damaged" in app.messagebox.showerror.call_args.args[1]


@pytest.mark.parametrize("command, undone", [
    (["undo", "renames/rename-20261103_100000.json", "--apply"], True), (["rename", "--undo", "latest"], True),
    (["undo", "themes/other", "--apply"], False), ((), False)])
def test_a_run_that_was_undone_says_so(history, config_home, command, undone):
    app, rows, pick = history
    _past_run(app, ["rename", "--game", "Orbit", "--apply"], "2026-11-03 10:00:00")
    app._read_history()
    pick("Rename")
    (config_home / "renames" / "rename-20261103_100000.json").unlink()
    app._read_history(command)
    assert ("Rename Orbit", "Undone" if undone else "Done") in rows()
    assert app._history_undo_btn.instate(["disabled"])


def test_runs_stay_after_the_app_closes(history, monkeypatch, config_home):
    from spindoctor import config

    config.save_config(config.Config(screenscraper_pass="hunt er22"))
    app, rows, _pick = history
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
    monkeypatch.setattr(gui, "resolve_cli_command", lambda binary: [binary])
    monkeypatch.setattr(app, "_pump_output", lambda *_a: None)
    monkeypatch.setattr(app, "_check_stuck_proc", lambda: None)
    app._run_cli("spindoctor", ["stats"])
    _end_step(app, "login hunt er22\n")
    app._run_cli("spindoctor", ["audit", "--all"])      # still running when the window closes
    monkeypatch.setattr(gui, "stop_worker", Mock())
    app._on_close()
    saved = "".join(p.read_text(encoding="utf-8") for p in (config_home / "history").iterdir())
    assert "login ***" in saved and "hunt" not in saved

    later, _tk = _build_gui_for_test(monkeypatch)
    try:
        later._record_action("newer", "")
        later._run_writer.finish(5)     # on disk before the page is first shown
        later._select_page("History")
        later._on_tab_changed()
        tree = later._logs_tree
        assert [tree.item(iid, "values")[1:] for iid in tree.get_children()][:3] == [
            ("newer", "Done"), ("Check games: missing games, info, and art, every system", "Stopped"),
            ("Totals for each system", "Done")]
        later._read_history()       # each time the page is shown: the runs come in once
        assert len(later._run_history) == 3

        later.messagebox.askyesno = Mock(return_value=False)
        later._clear_logs()
        assert len(later._run_history) == 3 and "all 3 runs" in later.messagebox.askyesno.call_args.args[1]
        later.messagebox.askyesno.return_value = True
        later._clear_logs()
        later._run_writer.finish(5)
        assert not later._run_history and not list((config_home / "history").iterdir())
        assert "Theme pack" in str([tree.item(iid, "values") for iid in tree.get_children()])
    finally:
        later.root.destroy()


def test_history_that_cannot_be_written_stops_nothing(history, config_home):
    app, rows, _pick = history
    (config_home / "history").write_text("in the way", encoding="utf-8")
    for name in ("one", "two"):
        app._record_action(name, "")
        app._run_writer.finish(5)
    app._refresh_logs_tab()
    assert [row[0] for row in rows()][:2] == ["two", "one"]
    assert "won't be here next time" in app._history_note.cget("text")
    app._on_close()
    with pytest.raises(Exception):
        app.root.winfo_exists()


@pytest.mark.parametrize("bad, ending", [
    ((), "Wheel refresh complete."),
    (("spindoctor-fav", "spindoctor-stats"), "Wheel refresh finished with problems: Favorites and Most Played."),
])
def test_one_failing_wheel_does_not_stop_the_others(monkeypatch, bad, ending):
    app = object.__new__(gui._SpinDoctorGUI)
    app._proc = None
    app._append_output, app._set_status = Mock(), Mock()
    app._global_verbose_var, app._global_apply_var = _Value(False), _Value(True)
    app._wheels_table = SimpleNamespace(checked=lambda: ["favorites", "recent", "played"])
    app._wheel_names = {"favorites": "Favorites", "recent": "Recently Played", "played": "Most Played"}
    app._refresh_autorefresh_status, app._refresh_favorites = Mock(), Mock()
    monkeypatch.setattr(app, "_confirm_wheel_binary_versions", lambda _binaries: True)
    ran = []

    def run_cli(binary, _args, on_complete):
        ran.append((binary, app._chain_progress))
        on_complete(1 if binary in bad else 0)
    monkeypatch.setattr(app, "_run_cli", run_cli)
    app._refresh_all_wheels()
    assert ran == [("spindoctor-fav", (1, 3)), ("spindoctor-recent", (2, 3)), ("spindoctor-stats", (3, 3))]
    assert app._set_status.call_args.args[0].startswith(ending)
    assert app._chain_progress is None
    app._refresh_autorefresh_status.assert_called_once_with()       # the page shows the new numbers
    app._refresh_favorites.assert_called_once_with()


def test_register_path_drop_target_no_op_without_tkdnd(monkeypatch):
    """When `tkinterdnd2` isn't available, `_register_path_drop_target`
    must silently no-op rather than raising. This is the most common
    code path for the binary install (where tkdnd ships) and for the
    pip install (where it doesn't ship unless `[gui]` or `[all]` was
    specified) — both have to behave.
    """
    app = object.__new__(gui._SpinDoctorGUI)
    # Force the "no tkdnd" branch even on a machine that has it.
    app._dnd_available = False
    app._tkdnd = None
    # A dummy widget with no drop_target_register attribute would
    # crash a non-defensive implementation. The function must
    # short-circuit before touching the widget.

    class _DummyWidget:
        def drop_target_register(self, *_a, **_k):  # pragma: no cover
            raise AssertionError(
                "drop_target_register called when tkdnd is unavailable"
            )

    dummy_var = _Value()
    # Should return without raising and without touching the widget.
    app._register_path_drop_target(_DummyWidget(), dummy_var, "roms_dir", "ROMs folder")


def test_register_path_drop_target_wires_callback_when_tkdnd_present(monkeypatch):
    """With a fake tkdnd module, `_register_path_drop_target` should
    register the widget for DND_FILES and bind a `<<Drop>>` callback
    whose body sets the StringVar from a parsed event payload.
    """
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        registered: list[object] = []
        bindings: dict[str, object] = {}

        class _FakeTkDnd:
            DND_FILES = "DND_Files"

        class _FakeWidget:
            def drop_target_register(self, *types):
                registered.append(types)

            def dnd_bind(self, sequence, callback):
                bindings[sequence] = callback

        app._dnd_available = True
        app._tkdnd = _FakeTkDnd()
        var = app.tk.StringVar()
        widget = _FakeWidget()
        app._register_path_drop_target(widget, var, "roms_dir", "ROMs folder")

        assert registered == [("DND_Files",)]
        assert "<<Drop>>" in bindings

        # Simulate a drop event with a brace-quoted path containing spaces.
        class _Event:
            data = "{C:/Games/My ROMs}"
            action = "copy"

        callback = bindings["<<Drop>>"]
        result = callback(_Event())
        assert result == "copy"
        assert var.get() == str(Path("C:/Games/My ROMs"))

        # And a plain (non-brace) drop with a file:// scheme prefix.
        class _Event2:
            data = "file:///tmp/MyFolder"
            action = "link"

        callback(_Event2())
        assert var.get() == str(Path("/tmp/MyFolder"))
    finally:
        app.root.destroy()


# ─── 2.0 polish: What's-new + keyboard shortcuts dialogs ──────────────────────


# ─── 2.0 follow-up fixes ──────────────────────────────────────────────────────


# ─── 2.0 loose-ends bundle ────────────────────────────────────────────────────


def test_meta_game_selection_clears_when_system_changes(monkeypatch, tmp_path):
    """Switching the System dropdown on Metadata & Media must blank the
    Game field — a stale game name from the previous system is at best
    meaningless and at worst silently scopes a command to the wrong
    title if both systems happen to share a game name.
    """
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(tmp_path)
        monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)

        class _FakeDB:
            def __init__(self, names):
                self._names = names

            def games(self):
                return {n: object() for n in self._names}

        dbs = {
            "MAME": _FakeDB(["Galaga", "Pac-Man"]),
            "Sega Naomi": _FakeDB(["Crazy Taxi"]),
        }
        monkeypatch.setattr(
            "spindoctor.gui.load_database",
            lambda system, _dir: dbs[system],
        )

        app._meta_system_var.set("MAME")
        app._meta_game_var.set("Pac-Man")
        assert app._meta_game_var.get() == "Pac-Man"

        app._meta_system_var.set("Sega Naomi")
        assert app._meta_game_var.get() == ""
        assert list(app._meta_game_combo["values"]) == ["Crazy Taxi"]
    finally:
        app.root.destroy()


def test_main_menu_hide_and_save_writes_enabled_attribute(monkeypatch, tmp_path):
    """Hiding a Main Menu item and saving must write HyperSpin's native
    minimal format: ``enabled="False"`` only on the hidden entry, no
    ``enabled`` attribute on visible entries, no ``<enabled>`` child,
    and no XML declaration. This is what HyperSpin itself ships.
    """
    import xml.etree.ElementTree as ET
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hyperspin = tmp_path / "HyperSpin"
        (hyperspin / "Databases" / "Main Menu").mkdir(parents=True)
        xml_path = hyperspin / "Databases" / "Main Menu" / "Main Menu.xml"
        xml_path.write_text(
            "<?xml version=\"1.0\"?>\n"
            "<menu>\n"
            "  <header><listname>Main Menu</listname></header>\n"
            "  <game name=\"MAME\">\n"
            "    <description>MAME</description>\n"
            "    <enabled>Yes</enabled>\n"
            "  </game>\n"
            "  <game name=\"Sony Playstation\">\n"
            "    <description>Sony Playstation</description>\n"
            "    <enabled>Yes</enabled>\n"
            "  </game>\n"
            "</menu>\n",
            encoding="utf-8",
        )

        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(hyperspin)
        cfg.backup_before_modify = False
        monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)
        # No confirmation prompt; auto-approve.
        monkeypatch.setattr(
            app.messagebox, "askyesno", lambda *_a, **_k: True,
        )

        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()
        assert any(d["system"] == "Sony Playstation" for d in app._mm_data)
        # Internal model still uses Yes/No regardless of on-disk form.
        for entry in app._mm_data:
            assert entry["enabled"] in ("Yes", "No"), entry

        # Hide Sony Playstation (index 1 in original order).
        for i, entry in enumerate(app._mm_data):
            if entry["system"] == "Sony Playstation":
                app._mm_tree.selection_set(str(i + 1))
                break
        app._mm_toggle_visible()

        # Save synchronously through the background-work boundary.
        captured: list = []

        def inline(work, on_done, on_error):
            captured.append("started")
            _run_now(work, on_done, on_error)

        monkeypatch.setattr(app, "_run_background", inline)

        app._reload_changed_views = Mock()
        app._global_apply_var.set(True)
        app._mm_save_order()
        assert captured == ["started"]
        # The other lists are read again, and a read from before the save is dropped.
        app._reload_changed_views.assert_called_once_with()

        # Round-trip: re-read the file. Visible entries carry no enabled
        # attribute; hidden entries carry enabled="False". No <enabled>
        # child element appears anywhere — HyperSpin's Main Menu loader
        # reads the attribute form only.
        re_root = ET.parse(xml_path).getroot()
        for game in re_root.findall("game"):
            assert game.find("enabled") is None, (
                "writer should not emit <enabled> child for Main Menu "
                f"<game name='{game.get('name')}'>"
            )
        sony = next(
            g for g in re_root.findall("game")
            if g.get("name") == "Sony Playstation"
        )
        assert sony.get("enabled") == "False"
        mame = next(
            g for g in re_root.findall("game")
            if g.get("name") == "MAME"
        )
        assert mame.get("enabled") is None, (
            "visible Main Menu entries must not carry an enabled attribute"
        )

        # Pretty-print sanity: not collapsed to one line.
        raw = xml_path.read_bytes()
        assert raw.count(b"\n") >= 4, raw
    finally:
        app.root.destroy()


def test_main_menu_save_migrates_legacy_enabled_child(monkeypatch, tmp_path):
    """A file written by an older SpinDoctor uses the ``<enabled>`` child
    element. Re-saving from the GUI must migrate to HyperSpin's native
    minimal format: drop the ``<enabled>`` child, write ``enabled="False"``
    only on hidden entries, leave visible entries with no enabled attribute.
    """
    import xml.etree.ElementTree as ET
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hyperspin = tmp_path / "HyperSpin"
        (hyperspin / "Databases" / "Main Menu").mkdir(parents=True)
        xml_path = hyperspin / "Databases" / "Main Menu" / "Main Menu.xml"
        xml_path.write_text(
            "<menu>\n"
            "  <header><listname>Main Menu</listname></header>\n"
            "  <game name=\"MAME\">\n"
            "    <description>MAME</description>\n"
            "    <enabled>Yes</enabled>\n"
            "  </game>\n"
            "  <game name=\"Sony Playstation\">\n"
            "    <description>Sony Playstation</description>\n"
            "    <enabled>No</enabled>\n"
            "  </game>\n"
            "</menu>\n",
            encoding="utf-8",
        )

        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(hyperspin)
        cfg.backup_before_modify = False
        monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)
        monkeypatch.setattr(
            app.messagebox, "askyesno", lambda *_a, **_k: True,
        )

        # Legacy child element should still be honored on load.
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()
        sony_idx = next(
            i for i, d in enumerate(app._mm_data)
            if d["system"] == "Sony Playstation"
        )
        assert app._mm_data[sony_idx]["enabled"] == "No"

        app._global_apply_var.set(True)
        app._mm_save_order()

        re_root = ET.parse(xml_path).getroot()
        for game in re_root.findall("game"):
            assert game.find("enabled") is None, (
                "legacy <enabled> child must be removed on save"
            )
        sony = next(
            g for g in re_root.findall("game")
            if g.get("name") == "Sony Playstation"
        )
        assert sony.get("enabled") == "False"
        mame = next(
            g for g in re_root.findall("game")
            if g.get("name") == "MAME"
        )
        assert mame.get("enabled") is None, (
            "visible entries must not carry an enabled attribute"
        )
    finally:
        app.root.destroy()


def test_main_menu_parse_error_surfaces_error_dialog(monkeypatch, tmp_path):
    """A malformed Main Menu.xml must surface a routed error (Output panel +
    Logs tab + a status-bar flash with a bell) so the user actually notices —
    not just a silent line in the Output pane.
    """
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hyperspin = tmp_path / "HyperSpin"
        (hyperspin / "Databases" / "Main Menu").mkdir(parents=True)
        xml = hyperspin / "Databases" / "Main Menu" / "Main Menu.xml"
        xml.write_text("<menu><game name=", encoding="utf-8")  # malformed

        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(hyperspin)

        monkeypatch.setattr(
            "spindoctor.gui.load_config", lambda: cfg,
        )

        errors: list[tuple] = []
        monkeypatch.setattr(
            app, "_report_action_error",
            lambda *a: errors.append(a),
        )

        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()

        assert errors, "malformed XML must surface a routed error"
        # _report_action_error(argv_str, summary, detail)
        _argv, summary, *rest = errors[0]
        body = rest[0] if rest else ""
        assert "Main Menu.xml" in summary or "Main Menu.xml" in body
        # The Treeview must reset so the user doesn't see stale rows.
        assert app._mm_data == []
        assert "can't be read" in str(app._mm_table._empty.cget("text"))
    finally:
        app.root.destroy()


def test_diagnostics_more_menu_sends_whole_commands(monkeypatch):
    """Generate report left out --all, so it stopped with "Specify --system NAME
    or --all." on every press."""
    from spindoctor.cli import cli

    # Before the page is built, which hands them to its menu: two of them open a file dialog.
    for name in ("_run_preview", "_run_verify", "_open_audit_media_folder", "_open_audit_roms_folder"):
        monkeypatch.setattr(gui._SpinDoctorGUI, name, lambda _self: None)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        ran = {}
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, **_k: ran.setdefault(label, args))
        [menu] = [w._spindoctor_menu for w in _page_widgets(app, "Diagnostics") if hasattr(w, "_spindoctor_menu")]
        for at in range(menu.index("end") + 1):
            if menu.type(at) == "command":
                label = menu.entrycget(at, "label")
                menu.invoke(at)
        # "Stats — playtime overview" ran `stats`, which has no playtime in it.
        assert ran == {"Play time totals": ["stats-report"], "Totals for each system": ["stats"],
                       "Library report": ["report", "--all"], "Other arcade programs on this PC": ["tools-audit"]}
        for args in ran.values():
            cli.commands[args[0]].make_context(args[0], args[1:])
    finally:
        app.root.destroy()


# ─── status-bar flash helpers (replaces routine showinfo popups) ─────────────


def test_flash_status_sets_message_and_schedules_revert(monkeypatch):
    """_flash_status updates the status bar and schedules a revert to Ready."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._status_var = _Value()
    app.root = SimpleNamespace(after=Mock(), bell=Mock())
    scheduled = []
    monkeypatch.setattr(
        app.root, "after",
        lambda ms, fn: scheduled.append((ms, fn)),
    )
    app._flash_status("Configuration saved.")
    assert app._status_var.get() == "Configuration saved."
    assert scheduled, "_flash_status must schedule a revert"
    assert scheduled[0][0] >= 1000  # in milliseconds — not microseconds by accident
    scheduled[0][1]()
    assert app._status_var.get() == "Ready."

    # A newer flash invalidates the old callback rather than clearing it.
    app._flash_status("Older")
    app._flash_status("Newer", revert_after_ms=1234)
    scheduled[-2][1]()
    assert app._status_var.get() == "Newer"
    assert scheduled[-1][0] == 1234
    scheduled[-1][1]()
    assert app._status_var.get() == "Ready."

    # Nor does it clear a plain status set since.
    app._flash_status("Saved.")
    app._set_status("Running: spindoctor audit")
    scheduled[-1][1]()
    assert app._status_var.get() == "Running: spindoctor audit"

    # While a command runs, what is running comes back.
    app._proc, app._running_status = object(), "Running: spindoctor audit"
    app._flash_status("Copied.")
    scheduled[-1][1]()
    assert app._status_var.get() == "Running: spindoctor audit"

    # An error waits for the next message.
    timers = len(scheduled)
    app._flash_status("Save failed", revert_after_ms=None)
    assert len(scheduled) == timers


def test_flash_validation_rings_bell_and_sets_status(monkeypatch):
    """_flash_validation calls bell() AND updates status, so users notice
    the validation message even if focused on a form widget."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._status_var = _Value()
    app.root = SimpleNamespace(after=Mock(), bell=Mock())
    bells: list[bool] = []
    monkeypatch.setattr(app.root, "bell", lambda: bells.append(True))
    app._flash_validation("Pick a system first.")
    assert bells == [True], "validation flash must ring the bell"
    assert app._status_var.get() == "Pick a system first."


# ─── auto-run keeps the wait it was set to ───────────────────────────────────


def test_turning_it_on_keeps_the_wait_set_before(monkeypatch, tmp_path):
    from spindoctor import autorefresh, introvideo

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    introvideo._write_swap_bat(2.5)
    autorefresh.write_bat(7)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_cli_json", lambda _args: {
            "wheels": [], "problem": "", "login_refresh": autorefresh.status()._asdict()})
        monkeypatch.setattr(app, "_run_cli", Mock())
        app._refresh_autorefresh_status()
        app._refresh_introvideo_autorun_status()
        app._introvideo_install_autorun()
        assert app._run_cli.call_args.args[1] == ["introvideo", "install-autorun", "--delay-minutes", "2.5"]
        app._global_apply_var.set(True)
        app._schedule_autorefresh()
        assert app._run_cli.call_args.args[1] == ["autorefresh", "schedule", "--delay-minutes", "7", "--apply"]
    finally:
        app.root.destroy()


# ─── auto-run status must not read "enabled" after a failed enable ───────────


def _run_now(work, on_done, on_error):
    try:
        result = work()
    except Exception as exc:  # noqa: BLE001
        on_error(exc)
    else:
        on_done(result)


@pytest.mark.parametrize("left_over", [True, False])
@pytest.mark.parametrize("kind", ["autorefresh", "introvideo"])
def test_login_row_never_reads_on_after_a_failed_try(monkeypatch, kind, left_over):
    """A failed try can't replace a task left from an earlier one, so Windows
    still has it: the row read "enabled" all the same."""
    from spindoctor import introvideo

    monkeypatch.setattr(introvideo, "autorun_status", lambda: introvideo.AutorunStatus(left_over, False))
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_cli_json", lambda _args: {"wheels": [], "problem": "", "login_refresh": {
            "registered": left_over, "stale": False, "minutes": 2.0}})
        app._global_apply_var.set(True)
        monkeypatch.setattr(app, "_run_cli", lambda _binary, _args, on_complete: on_complete(1))
        row, press = ((app._wheels_login, app._schedule_autorefresh) if kind == "autorefresh"
                      else (app._introvideo_login, app._introvideo_install_autorun))
        press()
        assert row.state.cget("text") == "Couldn't be turned on."
        assert row.save.cget("text") == "Turn on" and "administrator" in row._note.cget("text")
        assert bool(row.turn_off.winfo_manager()) is left_over

        # A preview that was refused changed nothing.
        app._global_apply_var.set(False)
        press()
        assert row.state.cget("text") != "Couldn't be turned on." and not row._note.winfo_manager()
    finally:
        app.root.destroy()


def test_intro_video_page_follows_the_folders_set_on_setup():
    """The start-up logos kept the list of the old folder until Refresh."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._backup_dir_boxes, app._source_boxes, app._lazy_pages = [], [], {"LEDBlinky": None}
    app._introvideo_shown_for, app._boot_intros_shown_for = ("pool", "Intro.mp4"), ("RL", "")
    app._refresh_introvideo_list, app._refresh_boot_intros_list = Mock(), Mock()
    cfg = gui.Config(intro_randomizer_dir="pool", intro_video_target="Intro.mp4", rocketlauncher_dir="RL", emulators_dir="")
    app._show_new_folders(cfg)
    app._refresh_introvideo_list.assert_not_called()
    app._refresh_boot_intros_list.assert_not_called()
    cfg.rocketlauncher_dir = "New RL"
    app._show_new_folders(cfg)
    app._refresh_introvideo_list.assert_not_called()
    app._refresh_boot_intros_list.assert_called_once()
    cfg.intro_randomizer_dir = "new pool"
    app._show_new_folders(cfg)
    app._refresh_introvideo_list.assert_called_once()


@pytest.mark.parametrize("kind", ["autorefresh", "introvideo"])
def test_autorun_status_reports_scheduler_launch_failure(monkeypatch, kind):
    from spindoctor import introvideo

    blocked = "Could not run schtasks.exe: blocked"
    monkeypatch.setattr(introvideo, "autorun_status", Mock(side_effect=RuntimeError(blocked)))
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_cli_json", lambda _args: {
            "wheels": [], "login_refresh": None, "problem": blocked})
        row = app._wheels_login if kind == "autorefresh" else app._introvideo_login
        app._refresh_autorefresh_status()
        app._refresh_introvideo_autorun_status()
        assert "Couldn't check" in row.state.cget("text") and row._note.cget("text") == blocked
    finally:
        app.root.destroy()


# ─── PR E: pc-rename arity fix + friendly schtasks errors ────────────────────


def test_pc_scan_passes_single_positional_arg(monkeypatch):
    """Scan calls add-pc-system, not pc-rename, so that new games are added to
    the HyperSpin XML database and appear in the wheel."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._systems_old_var = _Value()
    app._global_apply_var, app._pc_remove_missing_var = _Value(False), _Value(False)
    app._systems_old_var.set("PC Games")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_k: ran.append(args))
    monkeypatch.setattr(app, "_cli_json", Mock(return_value=["PC Games"]))
    monkeypatch.setattr(app, "_run_background", lambda work, done, error: done(work()))

    app._run_pc_scan()

    app._cli_json.assert_called_once_with(["systems", "--pc-only", "--json"])
    assert len(ran) == 1
    argv = ran[0]
    # Command must be add-pc-system (not pc-rename) so the XML database
    # is written and new games appear in the HyperSpin wheel.
    assert argv[0] == "add-pc-system"
    # Single positional: the system name. No second positional.
    assert argv[1] == "PC Games"
    # All further args must be options (start with --).
    for a in argv[2:]:
        assert a.startswith("--"), f"unexpected positional: {a!r}"
    # Must skip the wheel carousel, system media, and game media steps —
    # this button is only for updating the database + PCLauncher INIs.
    assert "--no-menu" in argv
    assert "--no-system-media" in argv
    assert "--no-game-media" in argv
    # GUI must pass --no-interactive so the title-review input() loop
    # never blocks the subprocess.
    assert "--no-interactive" in argv


def test_pc_scan_validates_system_picked(monkeypatch):
    """Empty system → flash a validation prompt, don't shell out."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._systems_old_var = _Value()
    app._global_apply_var = _Value(False)
    app._systems_old_var.set("   ")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args: ran.append(args))
    flashed: list[str] = []
    monkeypatch.setattr(app, "_flash_validation", lambda msg: flashed.append(msg))

    app._run_pc_scan()

    assert ran == []
    assert flashed and "system" in flashed[0].lower()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("failure", [None, RuntimeError("settings unavailable")])
def test_pc_scan_rejects_non_pc_or_unreadable_systems(monkeypatch, apply, failure):
    app = object.__new__(gui._SpinDoctorGUI)
    app._systems_old_var = _Value("Nintendo Entertainment System")
    app._global_apply_var, app._pc_remove_missing_var = _Value(apply), _Value(False)
    app._run_cli = Mock()
    app._flash_validation = Mock()
    app._cli_json = Mock(return_value=["PC Games"], side_effect=failure)

    def background(work, done, error):
        try:
            result = work()
        except Exception as exc:
            error(exc)
        else:
            done(result)

    monkeypatch.setattr(app, "_run_background", background)
    app._run_pc_scan()
    app._run_cli.assert_not_called()
    app._flash_validation.assert_called_once()
    message = app._flash_validation.call_args[0][0]
    assert ("settings unavailable" if failure else "New ROMs") in message


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_pc_scan_captures_selection_and_flags_before_background_check(apply, missing):
    app = object.__new__(gui._SpinDoctorGUI)
    app._systems_old_var = _Value("PC Games")
    app._global_apply_var = _Value(apply)
    app._pc_remove_missing_var = _Value(missing)
    app._run_cli, app.messagebox = Mock(), Mock()
    app._run_background = Mock()
    app._run_pc_scan()
    app._systems_old_var.set("Nintendo Entertainment System")
    app._global_apply_var.set(not apply)
    app._pc_remove_missing_var.set(not missing)
    app._run_background.call_args[0][1]((["PC Games"], ["Gone Game"]))
    if apply and missing:           # the program of this one is gone: it is named first
        assert "• Gone Game" in app.messagebox.askyesno.call_args.args[1]
    args = app._run_cli.call_args[0][1]
    assert args[1] == "PC Games"
    assert ("--apply" in args) == apply
    assert ("--remove-missing" in args) == missing


def test_show_its_files_runs_a_command_the_cli_accepts():
    """The picked game was passed without --game, so the button always failed."""
    from spindoctor.cli import cli

    app = object.__new__(gui._SpinDoctorGUI)
    app._inspect_system_var = _Value("Atari 7800")
    app._inspect_rom_var = _Value("")
    app._run_cli = Mock()
    app._flash_validation = Mock()

    app._run_inspect()
    app._run_cli.assert_not_called()        # it isn't "every game" there
    app._inspect_rom_var.set("Ace of Aces (USA)")
    app._run_inspect()

    args = app._run_cli.call_args.args[1]
    assert args == ["inspect", "--system", "Atari 7800", "--game", "Ace of Aces (USA)"]
    cli.commands["inspect"].make_context("inspect", args[1:])


# ─── Per-game overrides (Metadata & Media, advanced) ──────────────────────────

def test_save_game_override_requires_system_and_game(monkeypatch):
    """Blank Game means 'all games' everywhere else on this tab — for a
    single-game ID override that's nonsensical, so it must warn instead
    of shelling out."""
    app = _override_gui()
    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args: ran.append(args))
    warned: list[str] = []
    monkeypatch.setattr(
        app, "_flash_validation", lambda msg: warned.append(msg),
    )

    app._save_game_override()

    assert ran == []
    assert warned


def test_save_game_override_builds_expected_argv(monkeypatch):
    app = _override_gui()
    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("Golden Sun - Dark Dawn (USA)")
    app._gameovr_ss_id_var.set("5775")
    app._gameovr_tgdb_id_var.set("11251")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))

    app._save_game_override()

    assert len(ran) == 1
    argv = ran[0]
    assert argv[:4] == [
        "config", "game-override", "set", "Nintendo DS",
    ]
    assert argv[4] == "Golden Sun - Dark Dawn (USA)"
    assert "--screenscraper-id" in argv and "5775" in argv
    assert "--thegamesdb-id" in argv and "11251" in argv


def test_save_game_override_says_which_system_it_was_for(monkeypatch):
    app = _override_gui()
    app._refresh_meta_saved = lambda: None
    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("Golden Sun")
    app._gameovr_ss_id_var.set("5775")
    app._flash_status = Mock()
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, on_complete=None: on_complete(0))
    app._save_game_override()
    said = app._flash_status.call_args.args[0]
    assert "Golden Sun on Nintendo DS" in said


def test_save_game_override_flashes_when_both_ids_blank(monkeypatch):
    app = _override_gui()
    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("Golden Sun - Dark Dawn (USA)")
    app._gameovr_ss_id_var.set("")
    app._gameovr_tgdb_id_var.set("")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))
    flashed: list[str] = []
    monkeypatch.setattr(app, "_flash_validation", lambda msg: flashed.append(msg))

    app._save_game_override()

    assert ran == []
    assert flashed


def test_save_game_override_passes_raw_value_to_cli(monkeypatch):
    # The GUI no longer validates SS/TGDB ID format — it accepts full URLs too,
    # so raw values are forwarded to the CLI which handles extraction/validation.
    app = _override_gui()
    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("Golden Sun - Dark Dawn (USA)")
    url = "https://www.screenscraper.fr/gameinfos.php?gameid=5775"
    app._gameovr_ss_id_var.set(url)
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))

    app._save_game_override()

    assert len(ran) == 1
    argv = ran[0]
    assert "--screenscraper-id" in argv
    assert url in argv


def test_save_game_override_includes_steam_app_id(monkeypatch):
    app = _override_gui()
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    app._gameovr_steam_id_var.set("1145360")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))

    app._save_game_override()

    assert len(ran) == 1
    argv = ran[0]
    assert "--steam-app-id" in argv and "1145360" in argv


def test_save_game_override_steam_url_passed_raw(monkeypatch):
    # Full Steam store URL is forwarded as-is; the CLI strips the App ID.
    app = _override_gui()
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    url = "https://store.steampowered.com/app/1145360/Hades/"
    app._gameovr_steam_id_var.set(url)
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))

    app._save_game_override()

    assert len(ran) == 1
    argv = ran[0]
    assert "--steam-app-id" in argv and url in argv


def test_clear_game_override_builds_expected_argv_and_resets_form(monkeypatch):
    app = _override_gui()
    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("Golden Sun - Dark Dawn (USA)")
    app._gameovr_ss_id_var.set("5775")
    app._gameovr_tgdb_id_var.set("11251")
    app._gameovr_steam_id_var.set("1145360")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))

    app._clear_game_override()

    assert ran == [[
        "config", "game-override", "clear", "Nintendo DS",
        "Golden Sun - Dark Dawn (USA)",
    ]]
    assert app._gameovr_ss_id_var.get() == ""
    assert app._gameovr_tgdb_id_var.get() == ""
    assert app._gameovr_steam_id_var.get() == ""


def test_picking_a_game_shows_its_saved_ids(monkeypatch):
    app = _steam_gui()
    app._meta_game_combo = {"values": ("Golden Sun - Dark Dawn (USA)", "Hades")}
    from spindoctor import config as cfg_mod

    cfg = cfg_mod.Config()
    cfg.game_overrides = {
        "Nintendo DS": {
            "Golden Sun - Dark Dawn (USA)": {
                "screenscraper_id": 5775, "thegamesdb_id": 11251,
            },
        },
        "PC Games": {
            "Hades": {"steam_app_id": "1145360"},
        },
    }
    monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)
    monkeypatch.setattr("spindoctor.config.load_config", lambda: cfg)

    app._meta_system_var.set("Nintendo DS")
    app._meta_game_var.set("Golden Sun - Dark Dawn (USA)")
    app._show_saved_ids()
    assert app._gameovr_ss_id_var.get() == "5775"
    assert app._gameovr_tgdb_id_var.get() == "11251"
    assert app._gameovr_steam_id_var.get() == ""

    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    app._show_saved_ids()
    assert app._gameovr_steam_id_var.get() == "1145360"
    assert app._steam_url_var.get() == "1145360"
    assert app._gameovr_ss_id_var.get() == ""
    assert app._gameovr_tgdb_id_var.get() == ""


def test_a_picked_game_shows_its_saved_ids_and_one_can_be_removed(monkeypatch):
    from spindoctor import config as cfg_mod

    cfg = cfg_mod.Config(game_overrides={
        "Nintendo DS": {"Golden Sun": {"screenscraper_id": 5775, "thegamesdb_id": 11251}}})
    monkeypatch.setattr("spindoctor.config.load_config", lambda: cfg)
    app = _steam_gui()
    app._meta_game_combo = {"values": ("", "Golden Sun", "Hades")}
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args, **_kw: ran.append(args))

    def pick(name):
        app._meta_game_var.set(name)
        app._show_saved_ids()           # what the Game field's trace does
        return app._gameovr_ss_id_var.get(), app._gameovr_tgdb_id_var.get()

    app._meta_system_var.set("Nintendo DS")
    assert pick("Golden Sun") == ("5775", "11251")
    app._gameovr_tgdb_id_var.set("")
    app._save_game_override()
    assert ran.pop()[5:] == ["--screenscraper-id", "5775", "--thegamesdb-id", ""]

    assert pick("Golden S") == ("", "")         # still being typed
    app._gameovr_ss_id_var.set("1")
    app._save_game_override()
    assert ran.pop()[5:] == ["--screenscraper-id", "1"]
    assert pick("Hades") == ("", "")


# ─── PR D: async startup + persistent non-destructive selections ─────────────


def test_initial_scan_runs_refresh_and_health_checks(monkeypatch):
    """The startup work that used to run synchronously must still run —
    just deferred behind after_idle so the window paints first."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._append_output = Mock()
    calls: list[str] = []
    monkeypatch.setattr(app, "_refresh_systems", lambda *a, **k: calls.append("refresh"))
    monkeypatch.setattr(app, "_startup_health_checks", lambda _found: calls.append("health"))
    app._initial_scan()
    assert calls == ["refresh", "health"]


def test_initial_scan_swallows_refresh_exception_but_still_runs_health(monkeypatch):
    """A library scan exception must not prevent the health pass."""
    app = object.__new__(gui._SpinDoctorGUI)
    app._append_output = Mock()
    calls: list[str] = []

    def _boom(*_a, **_k):
        calls.append("refresh-boom")
        raise OSError("simulated NAS timeout")

    monkeypatch.setattr(app, "_refresh_systems", _boom)
    monkeypatch.setattr(app, "_startup_health_checks", lambda _found: calls.append("health"))
    app._initial_scan()
    assert calls == ["refresh-boom", "health"]


class _Later:
    """A ``_run_background`` whose work is done when the test says so."""

    def __init__(self, monkeypatch, app):
        self.jobs = []
        monkeypatch.setattr(app, "_run_background", lambda *job: self.jobs.append(job))

    def finish(self):
        """Do the oldest job there is."""
        _run_now(*self.jobs.pop(0))


def test_startup_reads_the_systems_and_settings_in_the_background(monkeypatch):
    app = object.__new__(gui._SpinDoctorGUI)
    later = _Later(monkeypatch, app)
    shown = []
    monkeypatch.setattr(app, "_scan_systems", lambda cfg=None: (["NES"], {"nes"}, ""))
    monkeypatch.setattr(app, "_startup_problems", lambda: (["a path is missing"], ""))
    monkeypatch.setattr(app, "_refresh_systems", lambda scan=None: shown.append(scan))
    monkeypatch.setattr(app, "_startup_health_checks", lambda found: shown.append(found))
    app._initial_scan()
    assert shown == []          # the window is free until the disk has answered
    later.finish()
    assert shown == [(["NES"], {"nes"}, ""), (["a path is missing"], "")]


def test_a_slow_startup_scan_never_replaces_a_newer_one(monkeypatch):
    app = object.__new__(gui._SpinDoctorGUI)
    later = _Later(monkeypatch, app)
    systems = [["Old"], ["New"]]
    monkeypatch.setattr(app, "_scan_systems", lambda cfg=None: (systems.pop(0), set(), ""))
    monkeypatch.setattr(app, "_startup_problems", lambda: (["old"], ""))
    for name in ("_fill_migrate_systems", "_apply_system_filter"):
        monkeypatch.setattr(app, name, lambda **_k: None)
    checked = []
    monkeypatch.setattr(app, "_startup_health_checks", checked.append)
    app._initial_scan()
    work, done, _failed = later.jobs.pop()
    found = work()
    app._refresh_systems()      # Setup was saved while the first scan ran
    done(found)
    assert app._system_scan == (("New",), frozenset())
    assert checked == [None]    # the settings are checked again, not as they were


def _games_page(monkeypatch, tmp_path, system="PC Games"):
    """The Games page over the sample cabinet, with *system* picked and read."""
    from tests.harness.cabinet import build_cabinet, write_config

    cab = build_cabinet(tmp_path / "Cab")
    write_config(cab)
    app, _tk = _build_gui_for_test(monkeypatch)
    app.root.update()                       # the startup checks pick their page first
    monkeypatch.setattr(app, "_run_background", _run_now)
    app._select_page("Games")
    app._refresh_systems()
    _pick_system(app, system)
    app.ran = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args, on_complete=None: (
        app.ran.append(list(args)), on_complete and on_complete(0)) and True)
    return app, cab


def _pick_system(app, system):
    app._current_system_var.set(system)
    app._push_current_system()
    app.root.update()


def _pick_game(app, *names):
    rows = [str(i) for i, game in enumerate(app._gwm_data, 1) if game["name"] in names]
    app._gwm_tree.selection_set(rows)
    app._gwm_tree.focus(rows[0])
    app.root.update()


def _pc_start(app):
    """What the PC box says the picked game starts, without the wait for the arrow keys."""
    if app._pc_job is not None:
        app.root.after_cancel(app._pc_job)
        app._pc_show_game()
    return str(app._pc_starts.cget("text"))


def test_the_pc_box_is_for_systems_that_start_pc_games(monkeypatch, tmp_path, config_home):
    app, cab = _games_page(monkeypatch, tmp_path)
    try:
        assert app._pc_box.winfo_manager() == "pack"
        _pick_game(app, "Tiny Racer")
        assert _pc_start(app) == str(cab.root / "PC" / "Tiny Racer" / "TinyRacer.exe")
        (cab.root / "PC" / "Tiny Racer" / "TinyRacer.exe").unlink()
        app._pc_show_game()
        assert "isn't there any more" in str(app._pc_starts.cget("text"))
        assert str(app._pc_starts.cget("style")) == "Bad.TLabel"

        _pick_system(app, "MAME")
        assert not app._pc_box.winfo_manager()
        later = _Later(monkeypatch, app)
        _pick_system(app, "PC Games")
        assert not app._pc_box.winfo_manager()          # not read yet
        pending = list(later.jobs)
        _pick_system(app, "MAME")                       # a late answer is for the last system
        for job in pending:
            _run_now(*job)
        assert not app._pc_box.winfo_manager()
    finally:
        app.root.destroy()


def test_a_new_pc_game_is_named_until_it_is_on_the_wheel(monkeypatch, tmp_path, config_home):
    app, cab = _games_page(monkeypatch, tmp_path)
    try:
        assert str(app._pc_new.cget("text")) == "Every game found is on the wheel, and none is missing."
        folder = Path(gui.load_config().roms_dir) / "PC Games" / "Moon Base"
        folder.mkdir(parents=True)
        (folder / "moon.exe").write_bytes(b"MZ")
        app._pc_refresh()
        assert str(app._pc_new.cget("text")) == "Not on the wheel yet: Moon Base."
        (cab.root / "PC" / "Tiny Racer" / "TinyRacer.exe").unlink()
        app._pc_refresh()
        assert "the program is gone: Tiny Racer." in str(app._pc_new.cget("text"))
    finally:
        app.root.destroy()


def test_changing_how_a_pc_game_starts_keeps_to_that_game(monkeypatch, tmp_path, config_home):
    app, cab = _games_page(monkeypatch, tmp_path)
    try:
        _pick_game(app, "Tiny Racer")
        app._pc_change_start()
        window = app._pc_window
        assert window.program.get() == str(cab.root / "PC" / "Tiny Racer" / "TinyRacer.exe")
        save = _button(window.win, "Save")
        save.invoke()
        assert app.ran == [] and "nothing was changed" in str(window.note.cget("text"))

        _pick_game(app, "Space Garden")         # the window stays with the game it was opened for
        window.program.set("D:/Games/other.exe")
        window.vars["Parameters"].set("-fullscreen")
        window.vars["ExitMethod"].set("Press Alt+F4")
        save.invoke()
        assert app.ran == [
            ["pc-fix-exe", "PC Games", "Tiny Racer", "--exe", "D:/Games/other.exe"],
            ["pc-set", "PC Games", "Tiny Racer", "--set", "Parameters=-fullscreen", "--set", "ExitMethod=Send Alt+F4"]]
        assert "nothing was changed" in str(window.note.cget("text"))
        app._global_apply_var.set(True)
        save.invoke()
        assert app.ran[2] == app.ran[0][:3] + ["--apply"] + app.ran[0][3:] and app.ran[3] == app.ran[1] + ["--apply"]
    finally:
        app.root.destroy()


def test_what_the_pc_window_sends_is_what_it_reads_again(monkeypatch, tmp_path, config_home):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    app, cab = _games_page(monkeypatch, tmp_path)
    try:
        def run(_binary, args, on_complete=None):
            result = CliRunner().invoke(cli, args)
            assert result.exit_code == 0, result.output
            on_complete(0)
            return True
        monkeypatch.setattr(app, "_run_cli", run)
        app._global_apply_var.set(True)
        _pick_game(app, "Tiny Racer")
        app._pc_change_start()
        other = cab.root / "PC" / "Space Garden" / "SpaceGarden.exe"
        app._pc_window.program.set(str(other))
        app._pc_window.vars["AppWaitExe"].set("Racer.exe")
        app._pc_window.save()
        assert str(app._pc_window.note.cget("style")) == "Ok.TLabel"
        assert _pc_start(app) == str(other)
        app._pc_change_start()                  # opened again
        assert app._pc_window.vars["AppWaitExe"].get() == "Racer.exe"
        app._pc_window.vars["AppWaitExe"].set("")
        app._pc_window.save()
        app._pc_change_start()
        assert app._pc_window.vars["AppWaitExe"].get() == ""
    finally:
        app.root.destroy()


def _cute_gui(monkeypatch):
    app = object.__new__(gui._SpinDoctorGUI)
    app._led_cute_data, app._led_cute_loading, app._led_cute_then = None, False, None
    app._led_cute_theme_combo, app._led_cute_blurb = Mock(), Mock()
    app._led_cute_theme_var = _Value()
    app._global_apply_var = _Value(False)
    app._set_status = Mock()
    app._flash_validation = Mock()
    monkeypatch.setattr(app, "_cli_json", lambda _args: {"themes": []})
    monkeypatch.setattr(app, "_apply_led_cute_data", lambda data: setattr(app, "_led_cute_data", data))
    monkeypatch.setattr(app, "_led_cute_args", lambda apply: ["cute"] + ["--apply"] * apply)
    runs = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: runs.append(args))
    return app, runs, _Later(monkeypatch, app)


def test_a_cute_press_before_the_themes_are_in_runs_once_as_it_was_pressed(monkeypatch):
    app, runs, later = _cute_gui(monkeypatch)
    app._load_led_cute_themes()                 # the page was opened
    app._run_led_lwax_cute()
    app._run_led_lwax_cute()
    assert runs == [] and len(later.jobs) == 1
    app._global_apply_var.set(True)             # Apply goes on after the press: it stays a preview
    later.finish()
    assert runs == [["cute"]] and later.jobs == []
    app._run_led_lwax_cute()
    assert runs[1:] == [["cute", "--apply"]]


def test_a_cute_press_says_when_the_themes_cant_be_loaded(monkeypatch):
    app, runs, later = _cute_gui(monkeypatch)
    monkeypatch.setattr(app, "_cli_json", Mock(side_effect=OSError("no CLI")))
    app._run_led_lwax_cute()
    later.finish()
    assert runs == [] and "no CLI" in app._flash_validation.call_args.args[0]
    app._load_led_cute_themes()                 # shown again later: that isn't a press
    later.finish()
    assert runs == [] and app._flash_validation.call_count == 1


def test_theme_browser_says_when_its_scan_fails_and_can_be_closed_early(monkeypatch):
    from spindoctor import themes

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update()
        workers, failed = [], []
        monkeypatch.setattr(gui.threading, "Thread",
                            lambda target, **_kw: SimpleNamespace(start=lambda: workers.append(target)))
        monkeypatch.setattr(app, "_call_on_tk", lambda fn, *args: fn(*args))
        monkeypatch.setattr(app, "_report_action_error", lambda *args: failed.append(args[-1]))
        monkeypatch.setattr(themes, "has_swf_themes", lambda _cfg: False)
        monkeypatch.setattr(themes, "scan_frontend_art", Mock(side_effect=OSError("drive asleep")))
        app._show_theme_browser()
        win = app.root.winfo_children()[-1]
        [refresh] = [w for w in _descendants(win) if w.winfo_class() == "TButton" and w.cget("text") == "Refresh"]

        def count():
            return [str(w.cget("text")) for w in _descendants(win) if w.winfo_class() == "TLabel"][-1]

        workers.pop()()
        assert count() == "The scan failed" and "drive asleep" in failed[0]
        refresh.invoke()
        assert count() == "Loading"
        monkeypatch.setattr(themes, "scan_frontend_art", lambda _cfg: [])
        workers.pop()()
        assert count() == "0 of 0 file(s)"

        refresh.invoke()
        win.destroy()                       # closed before the scan is done
        workers.pop()()
        assert len(failed) == 1
    finally:
        app.root.destroy()


def test_theme_plan_runs_in_the_background_with_apply_off(monkeypatch, tmp_path):
    from spindoctor import themes

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        for name in ("showinfo", "showwarning", "showerror", "askyesno"):   # a real one waits for a click
            monkeypatch.setattr(app.messagebox, name, Mock())
        # Typing wouldn't do: _keep_tcl_alive's window holds the variables.
        monkeypatch.setattr(app, "_browse_backup_dir", lambda var, _title: var.set(str(tmp_path)))
        app.root.update()                       # the startup scan is done before the first plan
        later = _Later(monkeypatch, app)
        app._show_theme_apply()
        win = app.root.winfo_children()[-1]

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)
        buttons = {w.cget("text"): w for w in widgets(win) if w.winfo_class() == "TButton"}
        buttons["Browse"].invoke()
        plan = SimpleNamespace(source=tmp_path / "logo.png", target=tmp_path / "hs" / "logo.png",
                               target_scope="Frontend", target_bucket="Images")
        monkeypatch.setattr(themes, "plan_apply", lambda *_a, **_k: [plan])
        [tree] = [w for w in widgets(win) if w.winfo_class() == "Treeview"]
        buttons["Plan"].invoke()
        assert [str(buttons[b].cget("state")) for b in ("Plan", "Apply")] == ["disabled"] * 2
        assert tree.get_children() == ()
        later.finish()
        assert [str(buttons[b].cget("state")) for b in ("Plan", "Apply")] == ["normal"] * 2
        assert len(tree.get_children()) == 1

        asked = []

        def no(*_args, **_kwargs):
            # Neither button works behind the question: a plan would turn Apply on again.
            asked.append([str(buttons[b].cget("state")) for b in ("Plan", "Apply")])
            return False
        monkeypatch.setattr(app.messagebox, "askyesno", no)
        buttons["Apply"].invoke()
        assert not asked and "Turn on Apply changes" in app.messagebox.showinfo.call_args.args[1]
        app._global_apply_var.set(True)
        buttons["Apply"].invoke()
        assert asked == [["disabled"] * 2]
        assert [str(buttons[b].cget("state")) for b in ("Plan", "Apply")] == ["normal"] * 2

        monkeypatch.setattr(themes, "plan_apply", Mock(side_effect=OSError("drive asleep")))
        buttons["Plan"].invoke()
        later.finish()
        assert "drive asleep" in app.messagebox.showerror.call_args.args[1]
        assert str(buttons["Plan"].cget("state")) == "normal"

        buttons["Plan"].invoke()
        win.destroy()                           # closed before the plan is in: nothing to show
        later.finish()
        assert app.messagebox.showerror.call_count == 1
    finally:
        app.root.destroy()


def test_theme_window_applies_only_the_plan_it_shows_and_names_what_failed(monkeypatch, tmp_path):
    """An old plan was applied after the folder or the scope changed, and a
    file that stayed as it was counted as done."""
    from spindoctor import themes

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        for name in ("showinfo", "showwarning", "showerror"):
            monkeypatch.setattr(app.messagebox, name, Mock())
        monkeypatch.setattr(app.messagebox, "askyesno", Mock(return_value=True))
        folder = [tmp_path]
        monkeypatch.setattr(app, "_browse_backup_dir", lambda var, _title: var.set(str(folder[0])))
        plan = SimpleNamespace(source=tmp_path / "logo.png", target=tmp_path / "hs" / "logo.png",
                               target_scope="Frontend", target_bucket="Images")
        monkeypatch.setattr(themes, "plan_apply", lambda *_a, **_k: [plan])
        monkeypatch.setattr(themes, "scopes_without_art", lambda _cfg, names: names)
        applied = Mock(return_value=themes.ApplyResult(swapped=0, skipped=[(plan.target, "in use")]))
        monkeypatch.setattr(themes, "apply_plan", applied)
        monkeypatch.setattr(app, "_run_background", _run_now)
        monkeypatch.setattr(app, "_call_on_tk", lambda callback, *args: callback(*args))
        monkeypatch.setattr(gui.threading, "Thread",
                            lambda target, **_kw: SimpleNamespace(start=target))
        app._global_apply_var.set(True)
        app._show_theme_apply()
        win = app.root.winfo_children()[-1]
        buttons = {w.cget("text"): w for w in _descendants(win) if w.winfo_class() == "TButton"}
        [scope] = [w for w in _descendants(win) if w.winfo_class() == "TCombobox"]
        assert not any("<" in choice for choice in scope["values"])
        buttons["Browse"].invoke()
        scope.set("Nintndo")
        buttons["Plan"].invoke()
        assert "Nintndo. Check the spelling" in app._output.get("1.0", "end")

        folder.append(folder.pop() / "other")
        buttons["Browse"].invoke()
        buttons["Apply"].invoke()
        assert app.messagebox.showinfo.call_args.args[0] == "Plan again"
        folder.append(tmp_path)
        folder.pop(0)
        buttons["Browse"].invoke()
        scope.set("all")
        buttons["Apply"].invoke()
        assert app.messagebox.showinfo.call_count == 2 and not applied.called

        scope.set("Nintndo")
        buttons["Apply"].invoke()
        applied.assert_called_once_with([plan])
        message = app.messagebox.showwarning.call_args.args[1]
        assert "logo.png: in use" in message and "logo.png: in use" in app._output.get("1.0", "end")
        assert app._run_history[-1].exit_code == 1
    finally:
        app.root.destroy()


def test_rescrape_and_bypass_cache_are_off_after_a_restart(monkeypatch, config_home):
    """Left on once, they replaced edited values in every later session."""
    from spindoctor import config

    config.CONFIG_FILE.parent.mkdir(parents=True)
    config.CONFIG_FILE.write_text('{"gui_meta_all_games": true, "gui_meta_no_cache": true}', encoding="utf-8")
    monkeypatch.setattr(gui, "CONFIG_FILE", config.CONFIG_FILE)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        for var in (app._meta_all_games_var, app._meta_no_cache_var):
            assert var.get() is False
            var.set(True)
        assert not {"gui_meta_all_games", "gui_meta_no_cache"} & set(vars(config.load_config()))
    finally:
        app.root.destroy()


def test_persist_meta_pref_writes_to_config(monkeypatch, tmp_path):
    """_persist_meta_pref must round-trip a value through save_config."""
    from spindoctor import config as cfg_mod
    from spindoctor import gui as gui_mod

    cfg_dir = tmp_path / ".spindoctor"
    cfg_file = cfg_dir / "config.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(gui_mod, "CONFIG_FILE", cfg_file)
    cfg_mod.reset_override_cache()
    try:
        app = object.__new__(gui._SpinDoctorGUI)
        app._persist_meta_pref("gui_meta_auto_best", False)
        cfg = cfg_mod.load_config()
        assert cfg.gui_meta_auto_best is False

        app._persist_meta_pref("gui_meta_subset", ["MAME", "SNES"])
        cfg = cfg_mod.load_config()
        assert cfg.gui_meta_subset == ["MAME", "SNES"]
    finally:
        cfg_mod.reset_override_cache()


def test_persist_meta_pref_swallows_save_errors(monkeypatch):
    """A real save attempt fails without disrupting the user's workflow."""
    from spindoctor import config as cfg_mod

    app = object.__new__(gui._SpinDoctorGUI)
    cfg = cfg_mod.Config()
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    save = Mock(side_effect=OSError("disk full"))
    monkeypatch.setattr(gui, "save_config", save)
    app._persist_meta_pref("gui_meta_auto_best", False)
    save.assert_called_once_with(cfg)
    assert cfg.gui_meta_auto_best is False


def test_restore_from_backup_window_shows_its_buttons(monkeypatch):
    """The list took the whole window, so Restore and Cancel were cut off below it."""
    app, tk_mod = _build_gui_for_test(monkeypatch)
    try:
        seen = {}

        def inspect_window(win):
            win.update()
            stack = [win]
            while stack:
                widget = stack.pop()
                stack.extend(widget.winfo_children())
                if widget.winfo_class() == "TButton":
                    bottom = widget.winfo_rooty() - win.winfo_rooty() + widget.winfo_height()
                    seen[widget.cget("text")] = (
                        widget.winfo_viewable() and 1 < bottom <= win.winfo_height()
                    )
            win.destroy()
        monkeypatch.setattr(app.root, "wait_window", inspect_window)
        backups = [
            {"path": f"b{i}.bak", "name": f"Main Menu.{i}.bak", "size": 336, "mtime": 0}
            for i in range(30)
        ]

        app._ask_pick_sidecar("Main Menu.xml", backups)

        assert seen == {"Restore": True, "Cancel": True}
    finally:
        app.root.destroy()


# ─── Post-audit fixes ────────────────────────────────────────────────────────


def test_flash_status_revert_survives_destroyed_root():
    """A failed status write during teardown is actually attempted and guarded."""
    from tkinter import TclError

    app = object.__new__(gui._SpinDoctorGUI)
    app._set_status = Mock()
    app.root = SimpleNamespace(after=Mock())
    app._flash_status("Saved.")
    app._set_status.assert_called_once_with("Saved.")
    callback = app.root.after.call_args[0][1]
    app._set_status.side_effect = TclError("application has been destroyed")
    callback()
    assert app._set_status.call_args_list[-1].args == ("Ready.",)
    assert app._set_status.call_count == 2


def test_startup_health_focuses_setup_tab_on_fresh_install(monkeypatch, tmp_path):
    """When no config.json exists yet, the Setup tab should be selected
    automatically so a brand-new cabinet owner has somewhere to look."""
    from spindoctor import config as cfg_mod
    from spindoctor import gui as gui_mod

    # Point CONFIG_FILE at a path that doesn't exist.
    fake_config = tmp_path / "config.json"
    assert not fake_config.exists()
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", fake_config)
    monkeypatch.setattr(gui_mod, "CONFIG_FILE", fake_config)

    app = object.__new__(gui._SpinDoctorGUI)
    app._tab_base_names = ["Setup", "Custom Wheels"]
    app._nb = SimpleNamespace(select=Mock())
    app._set_status = Mock()
    # Move focus elsewhere first so the assertion below is meaningful.
    tools_idx = app._tab_base_names.index("Custom Wheels")
    app._nb.select(tools_idx)
    app._nb.select.reset_mock()
    # Now run startup health checks — should snap back to Setup.
    app._startup_health_checks()
    app._nb.select.assert_called_once_with(app._tab_base_names.index("Setup"))
    assert "choose your four folders on this page" in app._set_status.call_args.args[0]


def test_startup_health_does_not_force_focus_when_config_exists(monkeypatch, tmp_path):
    """An existing user shouldn't have their last-active tab overridden. One who
    skipped the wizard has a config.json too: closing the window saves its size."""
    from spindoctor import config as cfg_mod
    from spindoctor import gui as gui_mod

    existing_config = tmp_path / "config.json"
    existing_config.write_text('{"roms_dir": "C:/Games"}', encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", existing_config)
    monkeypatch.setattr(gui_mod, "CONFIG_FILE", existing_config)

    app = object.__new__(gui._SpinDoctorGUI)
    app._tab_base_names = ["Setup", "Custom Wheels"]
    app._nb = SimpleNamespace(select=Mock())
    app._set_status = Mock()
    tools_idx = app._tab_base_names.index("Custom Wheels")
    app._nb.select(tools_idx)
    app._nb.select.reset_mock()
    app._startup_health_checks()
    # Tab choice preserved.
    app._nb.select.assert_not_called()

    existing_config.write_text('{"gui_window_geometry": "800x600+1+1"}', encoding="utf-8")
    app._startup_health_checks()
    app._nb.select.assert_called_once_with(app._tab_base_names.index("Setup"))
    assert "choose your four folders on this page" in app._set_status.call_args.args[0]


def test_tab_labels_carry_no_status_glyphs(monkeypatch):
    """Tab titles are plain base names — the old run (⟳/✓/✗) and health
    (⚠/✗) badge systems were removed. Guard against a regression that
    re-introduces glyphs onto the tab strip.

    Also runs the startup health check (which used to stamp health
    badges) to prove it no longer decorates any tab.
    """
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._startup_health_checks()
        app.root.update_idletasks()
        glyphs = "⟳✓✗⚠·"
        for idx, base in enumerate(app._tab_base_names):
            shown = app._nb.tab(idx, "text")
            assert shown == base, f"tab {idx} shows {shown!r}, expected {base!r}"
            assert not any(g in shown for g in glyphs), (
                f"tab {idx} label {shown!r} still carries a status glyph"
            )
    finally:
        app.root.destroy()


def test_sidebar_lists_every_page_once_and_tracks_selection(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update_idletasks()
        assert sorted(app._nav_buttons) == sorted(app._tab_base_names)
        assert app._nb.tab(0, "text") == "Setup"
        tab_layout = app._ttk_style.layout("Sidebar.TNotebook.Tab")
        assert all(element == "null" for element, _opts in tab_layout)

        app._nav_buttons["LEDBlinky"].invoke()
        assert app._nb.index("current") == app._tab_base_names.index("LEDBlinky")

        app._select_tab(1)
        app.root.update()
        assert app._nav_var.get() == 1
    finally:
        app.root.destroy()


def test_sidebar_apply_switch_is_loud_and_drives_global_apply(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        btn = app._apply_toggle_btn
        assert app._global_apply_var.get() is False
        assert btn.cget("text") == "Apply changes: OFF"
        assert btn.cget("style") == "ApplyOff.TButton"

        btn.invoke()
        assert app._global_apply_var.get() is True
        assert btn.cget("text") == "Apply changes: ON"
        assert btn.cget("style") == "ApplyOn.TButton"
        assert app._apply_hint.cget("style") == "SidebarHintOn.TLabel"

        app._global_apply_var.set(False)
        assert btn.cget("style") == "ApplyOff.TButton"

        bar_texts = {
            w.cget("text") for w in app._status_bar_frame.winfo_children()
            if w.winfo_class() == "TCheckbutton"
        }
        assert bar_texts == set()
    finally:
        app.root.destroy()


def _view_menu(app):
    menubar = app.root.nametowidget(app.root.cget("menu"))
    for i in range(menubar.index("end") + 1):
        if menubar.type(i) == "cascade" and menubar.entrycget(i, "label") == "View":
            return app.root.nametowidget(menubar.entrycget(i, "menu"))
    raise AssertionError("no View menu")


def test_run_settings_live_in_view_menu_with_sidebar_cue(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        # No checkbuttons left in the sidebar.
        assert not [
            w for w in app._sidebar.winfo_children()
            if w.winfo_class() == "TCheckbutton"
        ]
        menu = _view_menu(app)
        entries = {
            menu.entrycget(i, "label"): str(menu.entrycget(i, "variable"))
            for i in range(menu.index("end") + 1)
            if menu.type(i) == "checkbutton"
        }
        # Same BooleanVars every command reads.
        assert entries["Verbose output"] == str(app._global_verbose_var)
        assert entries["Show help text"] == str(app._show_help_var)

        cue = app._run_settings_cue
        assert cue.winfo_manager() == ""
        app._global_verbose_var.set(True)
        assert cue.winfo_manager() == "pack"
        assert cue.cget("text") == "On: Verbose output (View menu)"
        app._global_verbose_var.set(False)
        assert cue.winfo_manager() == ""
    finally:
        app.root.destroy()


def test_sidebar_groups_and_advanced_order():
    titles = [title for title, _names in gui._SIDEBAR_GROUPS]
    assert "Safety" not in titles
    assert ("Backup & move", ("Backup & Restore", "Migration")) in gui._SIDEBAR_GROUPS
    assert gui._SIDEBAR_GROUPS[-1] == ("Advanced", ("History", "Console"))


def test_output_header_holds_panel_buttons(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        header_texts = [
            w.cget("text") for w in app._out_header.winfo_children()
            if w.winfo_class() == "TButton"
        ]
        assert sorted(header_texts) == ["Clear", "Copy", "Find", "Hide"]
        # None of the panel's buttons are left in the status bar.
        status_texts = {
            w.cget("text")
            for w in app._status_right.winfo_children()
            if w.winfo_manager()
        }
        assert status_texts == set()

        hide = next(
            w for w in app._out_header.winfo_children()
            if w.winfo_class() == "TButton" and w.cget("text") == "Hide"
        )
        hide.invoke()
        assert app._output_visible is False
        app._output_toggle_btn.invoke()
        assert app._output_visible is True
    finally:
        app.root.destroy()


def test_stop_shows_beside_busy_bar_only_while_running(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._stop_btn.winfo_manager() == ""
        assert app._busy_bar.winfo_manager() == ""
        app._set_busy(True)
        assert app._stop_btn.winfo_manager() == "grid"
        assert app._busy_bar.winfo_manager() == "grid"
        # Busy bar sits directly left of Stop.
        assert (
            int(app._busy_bar.grid_info()["column"]) + 1
            == int(app._stop_btn.grid_info()["column"])
        )
        app._set_busy(False)
        assert app._stop_btn.winfo_manager() == ""
        assert app._busy_bar.winfo_manager() == ""
        # The emptied cluster shrinks instead of leaving a blank gap.
        app.root.update_idletasks()
        assert app._status_right.winfo_reqwidth() <= 1
    finally:
        app.root.destroy()


def test_update_download_button_works_while_stop_is_hidden(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._stop_btn.winfo_manager() == ""
        app._show_update_download_button("https://example.invalid/release")
        btn = app._update_download_btn
        assert btn.winfo_manager() == "grid"
        # Leftmost slot, ahead of the busy bar and Stop when they show.
        assert int(btn.grid_info()["column"]) == 0
    finally:
        app.root.destroy()


def test_sidebar_system_picker_drives_every_section(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        calls = []
        monkeypatch.setattr(app, "_on_games_system_change", lambda: calls.append("games"))
        app._current_system_combo["values"] = ["MAME", "Nintendo 64"]
        app._current_system_var.set("Nintendo 64" + gui._NOT_IN_WHEEL_SUFFIX)
        app._push_current_system()
        assert app._current_system_var.get() == "Nintendo 64"
        for var_attr, _refresh in gui._SYSTEM_FOLLOWERS:
            assert getattr(app, var_attr).get() == "Nintendo 64", var_attr
        # Pin this newer follower independently of the registry under test.
        assert app._test_system_var.get() == "Nintendo 64"
        assert calls == ["games"]

        app._curate_system_var.set("MAME")
        app._current_system_var.set("Nintendo 64")
        app._push_current_system(only_blank=True)
        assert app._curate_system_var.get() == "MAME"
    finally:
        app.root.destroy()


def _page_widgets(app, name):
    page = app._nb.nametowidget(app._nb.tabs()[app._tab_base_names.index(name)])

    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from descendants(child)

    return list(descendants(page))


def test_sidebar_following_pages_have_no_system_dropdown(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        for attr in ("_system_combo", "_verify_system_combo",
                     "_inspect_system_combo", "_meta_system_combo",
                     "_curate_system_combo"):
            assert not hasattr(app, attr), attr
        texts = {
            w.cget("text") for w in _page_widgets(app, "Diagnostics")
            if w.winfo_class() in ("TButton", "TLabel")
        }
        assert "Reload list" not in texts
        assert "(change it in the sidebar)" in texts

        # Metadata and Curate can work on all systems; the label then says so.
        def shown_system(page):
            heading = [
                w for w in _page_widgets(app, page)
                if w.winfo_class() == "TLabel" and str(w.cget("textvariable"))
            ]
            shown = set()
            for w in heading:
                try:
                    shown.add(app.root.globalgetvar(str(w.cget("textvariable"))))
                except _tk.TclError:  # var never written yet
                    pass
            return shown

        app._current_system_combo["values"] = ["MAME", "Nintendo 64"]
        app._current_system_var.set("Nintendo 64")
        app._push_current_system()
        assert "Nintendo 64" in shown_system("Metadata & Media")
        app._meta_scope_var.set("all")
        assert "All systems" in shown_system("Metadata & Media")
        assert "Nintendo 64" in shown_system("Maintenance")
        app._curate_all_var.set(True)
        assert "All systems" in shown_system("Maintenance")
    finally:
        app.root.destroy()


def test_sidebar_change_blanks_metadata_game(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._current_system_combo["values"] = ["MAME", "Nintendo 64"]
        app._current_system_var.set("MAME")
        app._push_current_system()
        app._meta_game_var.set("pacman")
        app._current_system_var.set("Nintendo 64")
        app._push_current_system()
        assert app._meta_game_var.get() == ""
    finally:
        app.root.destroy()


def _metadata_page(monkeypatch, games, replies):
    """The page with *games* on MAME, and ``ran``, the commands it starts.
    *replies* answer what it reads, by the first words of the command."""
    app, _tk = _build_gui_for_test(monkeypatch)
    monkeypatch.setattr(app, "_load_games_for_system", lambda system: games if system == "MAME" else [])
    app._run_background = _run_now
    app._cli_json = lambda args, timeout=30: next(
        reply for words, reply in replies.items() if " ".join(args).startswith(words))
    ran = []
    app._run_cli = lambda _program, args, on_complete=None: (
        ran.append(args), on_complete and on_complete(0), True)[-1]
    app._current_system_combo["values"] = ["MAME", "Nintendo 64"]
    app._current_system_var.set("MAME")
    app._push_current_system()
    return app, ran


_NOTHING_SAVED = {"config game-override list": {}, "match list": {}}


def _all_widgets(window):
    widgets = [window]
    for widget in widgets:
        widgets.extend(widget.winfo_children())
    return widgets


def _button(window, text):
    return next(w for w in _all_widgets(window) if w.winfo_class() == "TButton" and w.cget("text") == text)


def test_the_line_says_what_the_next_metadata_run_covers(monkeypatch):
    """One game is of one system, so choosing more systems clears it."""
    app, _ran = _metadata_page(monkeypatch, ["pacman", "galaga"], _NOTHING_SAVED)
    try:
        says = lambda: app._meta_line.cget("text")      # noqa: E731
        assert says() == "MAME, all games. Nothing you have is replaced." and not app._meta_fix_fold.is_open
        app._meta_game_var.set("pacman")
        assert says().startswith("pacman on MAME.") and app._meta_fix_fold.is_open
        app._meta_scope_var.set("all")
        assert says().startswith("All systems, all games.") and app._meta_game_var.get() == ""
        app._meta_game_var.set("galaga")
        assert says().startswith("galaga on MAME.") and app._meta_scope_var.get() == "this"
        app._meta_game_var.set("")
        app._meta_overwrite_var.set(True)
        app._meta_remove_orphans_var.set(True)
        assert says() == "MAME, all games. Replaces media you have. Removes games with no ROM."
        app._meta_media_var.set(False)
        assert "Nothing you have is replaced." in says()
        assert all("disabled" in button.state() for button in app._meta_type_buttons)
    finally:
        app.root.destroy()


def test_an_unsure_match_is_picked_by_hand_and_a_saved_one_removed(monkeypatch):
    found = {"errors": [], "games": [
        {"choice": "screenscraper:5775", "name": "Puck Man", "year": "1980", "maker": "Namco", "alike": 0.71,
         "source": "ScreenScraper", "link": ""}]}
    app, ran = _metadata_page(monkeypatch, ["pacman", "galaga"], {
        "match candidates --system MAME --game pacman": found,
        "config game-override list": {"MAME": {"galaga": {"steam_app_id": "77"}}},
        "match list": {"MAME": {"pacman": "skip"}}})
    try:
        app._meta_game_var.set("pacman")
        app._find_online_matches()
        assert app._match_table.tree.item("screenscraper:5775", "values")[:4] == ("Puck Man", "1980", "Namco", "71%")
        app._use_match()
        assert not ran and "Find matches" in app._status_var.get()
        app._match_table.tree.selection_set("screenscraper:5775")
        app._use_match()
        assert ran.pop() == ["match", "set", "--system", "MAME", "--game", "pacman", "screenscraper:5775"]
        app._meta_game_var.set("galaga")
        assert not app._match_table.tree.get_children()      # they were another game's

        saved = app._meta_saved_table.tree
        assert {saved.set(iid, "game"): saved.set(iid, "saved") for iid in saved.get_children()} == {
            "galaga": "Steam ID 77", "pacman": "Left out of downloads"}
        for iid in saved.get_children():
            saved.selection_set(iid)
            app._remove_saved()
        assert ran == [["config", "game-override", "clear", "MAME", "galaga"],
                       ["match", "clear", "--system", "MAME", "--game", "pacman", "--yes"]]
    finally:
        app.root.destroy()


def test_what_is_missing_lists_the_games_and_picks_one_to_fix(monkeypatch):
    app, _ran = _metadata_page(monkeypatch, ["pacman", "galaga", "xevious"], {**_NOTHING_SAVED, "audit --system MAME": [{
        "system": "MAME", "games": 3, "new_roms": ["frogger"], "without_rom": [], "missing": [
            {"game": "pacman", "info": ["year"], "media": ["wheel", "video"]},
            {"game": "xevious", "info": [], "media": ["video"]}]}]})
    try:
        app._show_missing()
        window = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
        widgets = _all_widgets(window)
        tree = next(w for w in widgets if w.winfo_class() == "Treeview")
        rows = [tree.item(iid, "values") for iid in tree.get_children()]
        assert rows == [("pacman", "year", "wheel")]        # video isn't checked on the page
        assert any("aren't in the database: 1" in str(w.cget("text")) for w in widgets if w.winfo_class() == "TLabel")
        tree.selection_set(tree.get_children()[0])
        _button(window, "Fix this game").invoke()
        assert not window.winfo_exists() and app._meta_game_var.get() == "pacman"
    finally:
        app.root.destroy()


def test_games_list_loads_when_games_page_is_open(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        loads = []

        def fake_load():
            loads.append(app._gwm_system_var.get())
            app._gwm_loaded_system = app._gwm_system_var.get()

        monkeypatch.setattr(app, "_gwm_load", fake_load)
        monkeypatch.setattr(app, "_pc_refresh", lambda: None)
        app._current_system_combo["values"] = ["MAME", "Nintendo 64"]

        # Another page open: the pick doesn't load in the background.
        app._nb.select(app._tab_base_names.index("Setup"))
        app.root.update()
        app._current_system_var.set("MAME")
        app._push_current_system()
        assert loads == []
        # Opening Games loads it, once.
        app._nb.select(app._tab_base_names.index("Games"))
        app.root.update()
        assert loads == ["MAME"]
        app._nb.select(app._tab_base_names.index("Setup"))
        app.root.update()
        app._nb.select(app._tab_base_names.index("Games"))
        app.root.update()
        assert loads == ["MAME"]
        # Changing system while on Games loads straight away.
        app._current_system_var.set("Nintendo 64")
        app._push_current_system()
        assert loads == ["MAME", "Nintendo 64"]
        texts = {
            w.cget("text") for w in _page_widgets(app, "Games")
            if w.winfo_class() == "TButton"
        }
        assert "Load games" not in texts
    finally:
        app.root.destroy()


def test_failed_games_autoload_is_not_retried_on_every_visit(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        loads = []
        # A load that fails leaves _gwm_loaded_system blank.
        monkeypatch.setattr(app, "_gwm_load", lambda: loads.append(1))
        monkeypatch.setattr(app, "_pc_refresh", lambda: None)
        app._current_system_combo["values"] = ["MAME", "Nintendo 64"]
        games = app._tab_base_names.index("Games")
        setup = app._tab_base_names.index("Setup")
        app._nb.select(games)
        app.root.update()
        app._current_system_var.set("MAME")
        app._push_current_system()
        for _ in range(3):
            app._nb.select(setup)
            app.root.update()
            app._nb.select(games)
            app.root.update()
        assert len(loads) == 1
        # A new system gets a fresh attempt.
        app._current_system_var.set("Nintendo 64")
        app._push_current_system()
        assert len(loads) == 2
    finally:
        app.root.destroy()


def test_reorder_tables_share_toolbar_layout(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        def toolbar(page):
            row = next(
                w for w in _page_widgets(app, page)
                if w.winfo_class() == "TButton" and w.cget("text") == "Move up"
            ).master
            return [
                w.cget("text") for w in row.pack_slaves()
                if w.pack_info()["side"] == "left"
                and w.winfo_class() in ("TButton", "TLabel", "TMenubutton")
            ]

        for page, save in (("Systems", "Save changes"), ("Games", "Save order")):
            assert toolbar(page) == ["Move up", "Move down", "Move to #", "Go", "Sort"], page
            button = next(w for w in _page_widgets(app, page)
                          if w.winfo_class() == "TButton" and w.cget("text") == save)
            assert str(button.cget("style")) == "Main.TButton", page
        assert "Jump to #" not in {
            w.cget("text") for w in _page_widgets(app, "Games")
            if w.winfo_class() == "TLabel"
        }

        history = {
            w.cget("text") for w in _page_widgets(app, "History")
            if w.winfo_class() == "TButton"
        }
        assert {"Undo…", "Copy", "Save…"} <= history
        assert "Refresh" not in history
    finally:
        app.root.destroy()


def test_repeated_controls_appear_once(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        def page_buttons(name):
            page = app._nb.nametowidget(app._nb.tabs()[app._tab_base_names.index(name)])
            return [
                w.cget("text") for w in descendants(page)
                if w.winfo_class() == "TButton"
            ]

        health = [
            name for name in app._tab_base_names
            if "Check my cabinet" in page_buttons(name)
        ]
        assert health == ["Setup", "Diagnostics"]
        assert page_buttons("Metadata & Media").count("Restore the game list…") == 1
        led = page_buttons("LEDBlinky")
        assert led.count("Convert old colors") == 1
        assert "Create backup now" not in page_buttons("Migration")
        assert "Back up…" in page_buttons("Migration")
        assert not hasattr(app, "_games_system_combo")
    finally:
        app.root.destroy()


# ─── audit 2026-06-11: preset validity + dry-run classification ───────────────


def test_every_custom_command_preset_is_a_valid_cli_invocation():
    """Each preset must name a real command and use only flags that
    command accepts (with valid values for Choice options). A preset
    with a stale flag fails at runtime with an unknown-option error —
    exactly what happened with `install-tools --apply` once before."""
    import click

    from spindoctor.cli import cli as cli_root

    problems: list[str] = []
    for preset in gui._CUSTOM_COMMAND_PRESETS:
        if preset.startswith(gui._PRESET_SECTION_HEADER_PREFIX):
            continue
        if preset in ("--help", "--version"):
            continue
        toks = preset.split()
        cmd, i = cli_root, 0
        while (
            i < len(toks)
            and isinstance(cmd, click.Group)
            and toks[i] in cmd.commands
        ):
            cmd = cmd.commands[toks[i]]
            i += 1
        if cmd is cli_root:
            problems.append(f"unknown command: {preset!r}")
            continue
        if isinstance(cmd, click.Group) and not cmd.invoke_without_command:
            problems.append(f"group without subcommand: {preset!r}")
            continue
        opts: dict = {}
        for p in cmd.params:
            if isinstance(p, click.Option):
                for o in list(p.opts) + list(p.secondary_opts):
                    opts[o] = p
        j = 0
        rest = toks[i:]
        while j < len(rest):
            tok = rest[j]
            if tok.startswith("--"):
                base = tok.split("=")[0]
                if base not in opts:
                    problems.append(f"{preset!r}: unknown flag {base}")
                else:
                    p = opts[base]
                    if (
                        not p.is_flag
                        and j + 1 < len(rest)
                        and isinstance(p.type, click.Choice)
                    ):
                        val = rest[j + 1].strip('"')
                        if not val.startswith("<") and val not in p.type.choices:
                            problems.append(
                                f"{preset!r}: {val} not in {p.type.choices}"
                            )
                        j += 1
            j += 1
    assert not problems, "\n".join(problems)


def test_write_always_commands_are_classified_not_dry_run():
    """Write-always commands (no --apply concept) must be in
    _READ_ONLY_COMMANDS so the GUI doesn't show a DRY RUN banner for
    a command that writes immediately — the banner would be a lie
    (the original uninstall-tools bug class)."""
    for args in (
        ("ignore", "add", "MAME", "pacman"),
        ("ignore", "remove", "MAME", "pacman"),
        ("ignore", "clear", "--yes"),
        ("match", "clear", "--yes"),
        ("emulator-title", "set", "Demul", "title"),
        ("emulator-title", "remove", "Demul"),
        ("emulator-title", "list"),
        ("self-doctor",),
        ("config", "verify-credentials"),
    ):
        assert gui._is_read_only_invocation(args), args


def test_fav_add_and_remove_preview_like_other_cabinet_writers():
    """They take --apply now, so the GUI must show its DRY RUN banner for them."""
    assert not gui._is_read_only_invocation(("fav", "add", "MAME", "pacman"))
    assert not gui._is_read_only_invocation(("fav", "remove", "MAME", "pacman"))
    assert not gui._is_read_only_invocation(("fav", "sync"))


def test_three_token_read_only_commands_match():
    assert gui._is_read_only_invocation(("backup", "sidecar", "list"))
    assert gui._is_read_only_invocation(("ledblinky", "colors", "list"))
    assert gui._is_read_only_invocation(("autorefresh", "status"))
    # …but their write siblings must NOT match.
    assert not gui._is_read_only_invocation(
        ("backup", "sidecar", "restore", "<PATH>")
    )
    assert not gui._is_read_only_invocation(
        ("ledblinky", "colors", "randomize")
    )
    assert not gui._is_read_only_invocation(("autorefresh", "schedule"))
    # toolkit's other actions have no preview; this one has.
    assert not gui._is_read_only_invocation(("toolkit", "hyperspin-4gb"))


# ─── _apply_steam_selection ──────────────────────────────────────────────────


def _setup_steam_apply(monkeypatch, app, video_label="1. Hades Trailer  (MP4 — may be highlight clip)"):
    """Configure app state for _apply_steam_selection tests."""
    from spindoctor.scraper import MediaCandidate
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    app._steam_url_var.set("1145360")
    app._steam_target = ("PC Games", "Hades", "1145360")
    cand = MediaCandidate(url="https://cdn/trailer.mp4", source_type="trailer", format="mp4")
    app._steam_cands["video"] = [cand]
    app._steam_pick_vars["video"].set(video_label)
    app._steam_pick_combos["video"].configure(values=[video_label], state="readonly")


def test_apply_steam_selection_builds_correct_args(monkeypatch):
    """Valid selection with one video candidate must produce --video-index 1 and --types video."""
    app = _steam_gui()
    _setup_steam_apply(monkeypatch, app)
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: ran.append(list(args)))

    app._apply_steam_selection()

    assert len(ran) == 1
    args = ran[0]
    assert "--video-index" in args
    assert args[args.index("--video-index") + 1] == "1"
    assert "--types" in args
    assert "video" in args[args.index("--types") + 1].split(",")
    assert "--apply" in args


def test_apply_steam_selection_follows_the_apply_switch(monkeypatch):
    app = _steam_gui()
    _setup_steam_apply(monkeypatch, app)
    app._global_apply_var.set(False)
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: ran.append(list(args)))

    app._apply_steam_selection()

    assert ran[0][0] == "fetch-steam-media"
    assert "--apply" not in ran[0]


def _steam_workers(monkeypatch, app, metas):
    """Run Find and Scan against *metas* (App ID → game), holding each worker
    back: returns the list its ``start`` lands in."""
    from spindoctor import scraper
    workers = []
    monkeypatch.setattr(gui.threading, "Thread",
                        lambda target, daemon=None: SimpleNamespace(start=lambda: workers.append(target)))
    app._call_on_tk = lambda fn, *args: fn(*args)
    monkeypatch.setattr(scraper.SteamClient, "fetch_by_app_id", lambda self, app_id: metas[app_id])
    return workers


def _steam_meta_with_art(name):
    from spindoctor.scraper import MediaCandidate
    return _make_steam_meta(name=name, artwork_cands=[
        MediaCandidate(url="https://cdn/header.jpg", source_type="header_image", format="jpg")])


def test_apply_steam_selection_saves_to_the_game_that_was_scanned(monkeypatch):
    """The fields can name another game or App ID by the time of Apply."""
    app = _steam_gui()
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    app._steam_url_var.set("1145360")
    workers = _steam_workers(monkeypatch, app, {"1145360": _steam_meta_with_art("Hades")})
    app._scan_steam()
    workers.pop()()
    app._meta_game_var.set("Celeste")
    app._steam_url_var.set("504230")

    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: ran.append(list(args)))
    app._apply_steam_selection()

    args = ran[0]
    assert args[args.index("--game") + 1] == "Hades"
    assert args[args.index("--steam-id") + 1] == "1145360"


def test_an_answer_for_a_game_no_longer_selected_is_dropped(monkeypatch):
    """Find, then another game picked while it searches: the other game must
    not get the first one's App ID, nor its pictures."""
    from spindoctor import scraper

    app = _steam_gui()
    app._steam_source_url = ""
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    workers = _steam_workers(monkeypatch, app, {"1145360": _steam_meta_with_art("Hades")})
    monkeypatch.setattr(scraper.SteamClient, "search", lambda self, name: [
        {"appid": "1145361", "name": f"{name} Soundtrack"}, {"appid": "1145360", "name": name}])

    app._find_steam_app()
    app._meta_game_var.set("Celeste")
    app._clear_steam_media_panel()       # what the Game field's trace does
    workers.pop()()

    assert app._steam_url_var.get() == ""
    assert not workers and app._steam_cands == {}

    app._steam_url_var.set("1145360")
    app._scan_steam()
    app._clear_steam_media_panel()
    workers.pop()()
    assert app._steam_cands == {} and app._steam_target is None


def test_apply_steam_selection_skips_sentinel_type(monkeypatch):
    """A picker set to '— do not download —' must be excluded from --types."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    app._steam_url_var.set("1145360")
    app._steam_target = ("PC Games", "Hades", "1145360")

    # video: real candidate; snap: sentinel
    video_cand = MediaCandidate(url="https://cdn/t.mp4", source_type="trailer", format="mp4")
    snap_cand = MediaCandidate(url="https://cdn/s.jpg", source_type="screenshot", format="jpg")
    app._steam_cands["video"] = [video_cand]
    app._steam_cands["snap"] = [snap_cand]
    app._steam_pick_vars["video"].set("1. trailer  (MP4 — may be highlight clip)")
    app._steam_pick_vars["snap"].set("— do not download —")

    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: ran.append(list(args)))

    app._apply_steam_selection()

    assert len(ran) == 1
    args = ran[0]
    types = args[args.index("--types") + 1].split(",")
    assert "video" in types
    assert "snap" not in types, "snap was set to sentinel and must be skipped"
    assert "--snap-index" not in args


def test_apply_steam_selection_all_sentinels_shows_warning(monkeypatch):
    """When all pickers are set to the sentinel, a validation flash fires and no CLI call is made."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    app._steam_url_var.set("1145360")
    app._steam_target = ("PC Games", "Hades", "1145360")
    for mt in ("video", "snap", "background", "artwork", "wheel"):
        cand = MediaCandidate(url="https://cdn/x", source_type="x", format="jpg")
        app._steam_cands[mt] = [cand]
        app._steam_pick_vars[mt].set("— do not download —")

    ran: list = []
    warnings: list = []
    monkeypatch.setattr(app, "_run_cli", lambda *_a, **_k: ran.append(True))
    monkeypatch.setattr(app, "_flash_validation",
                        lambda msg: warnings.append(msg))

    app._apply_steam_selection()

    assert not ran, "no CLI call expected when all types are set to sentinel"
    assert warnings, "expected a validation flash"


def test_apply_steam_selection_quality_480p_adds_hls_quality_flag(monkeypatch):
    """Quality dropdown set to 480p must append --hls-quality 480p to the CLI args."""
    app = _steam_gui()
    _setup_steam_apply(monkeypatch, app)
    app._steam_quality_var.set("480p")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: ran.append(list(args)))

    app._apply_steam_selection()

    assert len(ran) == 1
    args = ran[0]
    assert "--hls-quality" in args
    assert args[args.index("--hls-quality") + 1] == "480p"


def test_apply_steam_selection_quality_best_omits_hls_quality_flag(monkeypatch):
    """Quality dropdown at default 'Best (1080p)' must not add --hls-quality to the CLI args."""
    app = _steam_gui()
    _setup_steam_apply(monkeypatch, app)
    app._steam_quality_var.set("Best (1080p)")
    ran: list[list[str]] = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args: ran.append(list(args)))

    app._apply_steam_selection()

    assert len(ran) == 1
    assert "--hls-quality" not in ran[0]


def test_on_steam_quality_changed_updates_video_labels(monkeypatch):
    """Changing Quality dropdown must update video candidate labels with quality-specific sizes."""
    from spindoctor.scraper import MediaCandidate
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        # Set up an HLS candidate with per-quality size data.
        cand = MediaCandidate(
            url="https://cdn/master.m3u8", source_type="trailer", format="m3u8",
            duration_secs=74.0,
            size_by_height={1080: 50_000_000, 720: 25_000_000, 480: 12_000_000, 360: 6_000_000},
            estimated_bytes=50_000_000,
        )
        app._steam_cands["video"] = [cand]
        app._steam_pick_vars["video"].set("1. trailer  1:14  ~50 MB  (HLS — full length, needs ffmpeg)")
        app._steam_pick_combos["video"].configure(
            values=["— do not download —", "1. trailer  1:14  ~50 MB  (HLS — full length, needs ffmpeg)"],
            state="readonly",
        )

        app._steam_quality_var.set("480p")
        label = app._steam_pick_vars["video"].get()
        assert "~12 MB" in label, f"expected 480p size in label, got: {label!r}"

        app._steam_quality_var.set("Best (1080p)")
        label = app._steam_pick_vars["video"].get()
        assert "~50 MB" in label, f"expected 1080p size in label, got: {label!r}"
    finally:
        app.root.destroy()


def test_on_steam_quality_changed_preserves_skip_sentinel(monkeypatch):
    """When the video picker is set to '— do not download —', quality changes must leave it there."""
    from spindoctor.scraper import MediaCandidate
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        cand = MediaCandidate(
            url="https://cdn/master.m3u8", source_type="trailer", format="m3u8",
            duration_secs=74.0, size_by_height={1080: 50_000_000, 480: 12_000_000},
        )
        app._steam_cands["video"] = [cand]
        app._steam_pick_vars["video"].set("— do not download —")

        app._steam_quality_var.set("480p")
        assert app._steam_pick_vars["video"].get() == "— do not download —"
    finally:
        app.root.destroy()


# ─── _preview_steam_candidate ────────────────────────────────────────────────


def test_preview_steam_candidate_sentinel_label_no_url_opened(monkeypatch):
    """'— do not download —' sentinel must prevent _open_url from being called."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    cand = MediaCandidate(url="https://cdn/shot.jpg", source_type="screenshot", format="jpg")
    app._steam_cands["snap"] = [cand]
    app._steam_pick_vars["snap"].set("— do not download —")

    opened: list = []
    monkeypatch.setattr(app, "_open_url", lambda url: opened.append(url))

    app._preview_steam_candidate("snap")
    assert not opened


def test_preview_steam_candidate_empty_cands_no_url_opened(monkeypatch):
    """No candidates → _open_url must not be called."""
    app = _steam_gui()
    app._steam_cands["snap"] = []
    opened: list = []
    monkeypatch.setattr(app, "_open_url", lambda url: opened.append(url))
    app._preview_steam_candidate("snap")
    assert not opened


def test_preview_steam_candidate_image_opens_direct_url(monkeypatch):
    """For image types (snap/background/artwork/wheel), the candidate's direct URL must be opened."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    cand = MediaCandidate(url="https://cdn/shot.jpg", source_type="screenshot", format="jpg")
    app._steam_cands["snap"] = [cand]
    app._steam_pick_vars["snap"].set("1. screenshot")

    opened: list = []
    monkeypatch.setattr(app, "_open_url", lambda url: opened.append(url))

    app._preview_steam_candidate("snap")
    assert opened == ["https://cdn/shot.jpg"]


def test_preview_steam_candidate_video_opens_direct_url(monkeypatch):
    """For video, the candidate's direct URL must be opened (not the store page)."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    cand = MediaCandidate(url="https://cdn/trailer.mp4", source_type="trailer", format="mp4")
    app._steam_cands["video"] = [cand]
    app._steam_pick_vars["video"].set("1. Hades Trailer  (MP4 — may be highlight clip)")
    app._steam_source_url = "https://store.steampowered.com/app/1145360/"

    opened: list = []
    monkeypatch.setattr(app, "_open_url", lambda url: opened.append(url))

    app._preview_steam_candidate("video")
    assert opened == ["https://cdn/trailer.mp4"]


def test_gated_commands_not_classified_read_only():
    """media-add and pc-rename now support --apply (dry-run by default),
    so they must NOT be in _READ_ONLY_COMMANDS — the DRY RUN banner is
    correct for them."""
    assert not gui._is_read_only_invocation(
        ("media-add", "--system", "nes", "--game", "mario")
    )
    assert not gui._is_read_only_invocation(("pc-rename", "PC Games"))


# ─── _on_steam_scan_done callback ────────────────────────────────────────────
#
# These tests cover the main-thread callback that populates the Steam picker
# dropdowns after a scan.  This is the code path that froze on "scanning…"
# twice (PR #349 — _fmt_duration scope bug; originally the same silent-freeze
# failure mode each time) because Tk swallows exceptions inside root.after()
# callbacks.  The guard wrapper in _on_steam_scan_done now makes failures
# visible; these tests pin both the happy path and the guard behavior.


def _make_steam_meta(name="Hades", video_cands=None, snap_cands=None,
                     artwork_cands=None, wheel_cands=None):
    """Build a minimal GameMetadata fixture for Steam scan tests."""
    from spindoctor.scraper import GameMetadata
    meta = GameMetadata(name=name, source_url="https://store.steampowered.com/app/1145360/")
    meta.media_candidates = {
        "video":   video_cands   or [],
        "snap":    snap_cands    or [],
        "artwork": artwork_cands or [],
        "wheel":   wheel_cands   or [],
    }
    return meta


def test_on_steam_scan_done_populates_dropdowns(monkeypatch):
    """Happy path: candidates land in the right comboboxes."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    meta = _make_steam_meta(
        snap_cands=[MediaCandidate(url="https://cdn/shot.jpg",
                                   source_type="screenshot", format="jpg")],
        artwork_cands=[MediaCandidate(url="https://cdn/header.jpg",
                                      source_type="header_image", format="jpg")],
    )
    app._on_steam_scan_done("1145360", meta)

    assert app._steam_pick_vars["snap"].get().startswith("1.")
    assert app._steam_pick_vars["artwork"].get().startswith("1.")
    # No video candidates → disabled sentinel
    assert app._steam_pick_vars["video"].get() == "— none —"
    # '— do not download —' is the first value in a populated combo;
    # the default selection is the first *real* candidate, not it.
    assert app._steam_pick_combos["snap"].configure.call_args.kwargs["values"][0] == "— do not download —"
    assert app._steam_pick_vars["snap"].get() != "— do not download —"


def test_on_steam_scan_done_hls_duration_label(monkeypatch):
    """HLS candidate with duration_secs must show M:SS in the dropdown label.

    Regression guard for the _fmt_duration NameError that froze the UI in
    PR #349: _fmt_duration was imported inside _scan_steam (the button handler)
    but used inside _on_steam_scan_done (a separate method with no access to
    that local).  The NameError was silently swallowed by Tk, leaving every
    dropdown frozen on 'scanning…' with no visible error.
    """
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    hls_cand = MediaCandidate(
        url="https://cdn/trailer.m3u8",
        source_type="trailer", format="m3u8",
        version="Hades Trailer",
        duration_secs=74.0,  # 1:14
    )
    meta = _make_steam_meta(video_cands=[hls_cand])
    app._on_steam_scan_done("1145360", meta)

    label = app._steam_pick_vars["video"].get()
    assert "1:14" in label, f"duration not in label: {label!r}"
    assert "HLS" in label, f"format hint not in label: {label!r}"


def test_on_steam_scan_done_shows_the_scans_logo_notes():
    """A Steam logo left out as empty (SteamClient.notes) is named on the
    status line, and the banner is the wheel pick."""
    from spindoctor.scraper import MediaCandidate
    app = _steam_gui()
    app._set_status = Mock()
    note = "Steam's clear logo shows nothing, so it isn't offered: https://cdn/logo.png"
    meta = _make_steam_meta(wheel_cands=[MediaCandidate(
        url="https://cdn/header.jpg", source_type="header", format="jpg")])
    app._on_steam_scan_done("1206070", meta, [note])

    assert app._steam_pick_vars["wheel"].get() == "1. header (jpg)"
    status = app._set_status.call_args.args[0]
    assert status.startswith("Steam: Hades")
    assert status.endswith(f"'Apply selected'.  {note}")


def test_scan_steam_passes_the_clients_notes_on(monkeypatch):
    """The scan worker hands SteamClient.notes to the main-thread callback."""
    from spindoctor import scraper
    app = _steam_gui()
    app._gameovr_selection = lambda: ("PC Games", "Phonopolis")
    app._steam_url_var = _Value("1206070")
    app._set_status = Mock()
    app._call_on_tk = lambda fn, *args: fn(*args)
    monkeypatch.setattr(gui.threading, "Thread",
                        lambda target, daemon=None: SimpleNamespace(start=target))
    meta = _make_steam_meta(name="Phonopolis")

    def fetch_by_app_id(self, app_id):
        self.notes = ["a note"]
        return meta

    monkeypatch.setattr(scraper.SteamClient, "fetch_by_app_id", fetch_by_app_id)
    got = []
    monkeypatch.setattr(app, "_on_steam_scan_done", lambda *a: got.append(a))
    app._scan_steam()

    assert got == [("1206070", meta, ["a note"])]


def test_on_steam_scan_done_none_meta_shows_not_found(monkeypatch):
    """meta=None (App ID not found) must set all video/snap/background/artwork to '— not found —'."""
    app = _steam_gui()
    shown: list[str] = []
    monkeypatch.setattr(app, "_flash_status",
                        lambda msg, **_k: shown.append(msg))
    app._on_steam_scan_done("9999999", None)

    for mt in ("video", "snap", "background", "artwork"):
        assert app._steam_pick_vars[mt].get() == "— not found —", mt
    assert shown, "expected a status-bar flash"


@pytest.mark.parametrize("answer, shown", [
    (None, "— not found —"), (OSError("offline"), "— scan failed —"), ("MetadataError", "— scan failed —")])
def test_a_failed_steam_scan_leaves_nothing_of_the_last_one(monkeypatch, answer, shown):
    """The boxes stayed on "scanning", and View and Store page opened the
    pictures and the page of the game scanned before."""
    from spindoctor import scraper

    app = _steam_gui()
    app._meta_system_var.set("PC Games")
    app._meta_game_var.set("Hades")
    workers = _steam_workers(monkeypatch, app, {"1145360": _steam_meta_with_art("Hades")})
    app._steam_url_var.set("1145360")
    app._scan_steam()
    workers.pop()()
    assert app._steam_source_url and app._steam_cands["artwork"]

    def fails(_self, _app_id):
        if answer is None:
            return None
        raise scraper.MetadataError("offline") if answer == "MetadataError" else answer

    monkeypatch.setattr(scraper.SteamClient, "fetch_by_app_id", fails)
    app._report_action_error = Mock()
    app._steam_url_var.set("999")
    app._scan_steam()
    workers.pop()()

    assert {var.get() for var in app._steam_pick_vars.values()} == {shown}
    assert app._steam_source_url == "" and app._steam_cands == {}
    for button in (app._steam_store_btn, *app._steam_preview_btns.values()):
        assert button.configure.call_args.kwargs["state"] == "disabled"


def test_on_steam_scan_done_error_guard_resets_ui(monkeypatch):
    """Any exception inside _on_steam_scan_done_inner must reset dropdowns to
    '— scan error —' and surface a routed error (Output + Logs + flash)
    instead of silently freezing.

    This is the structural guard added after the second 'frozen on scanning…'
    incident.  Tk swallows exceptions inside root.after() callbacks, making
    any bug in the callback produce identical 'stuck UI' symptoms with no
    visible error.  The wrapper in _on_steam_scan_done catches everything and
    surfaces it to the user.
    """
    app = _steam_gui()
    # Force _on_steam_scan_done_inner to blow up.
    monkeypatch.setattr(app, "_on_steam_scan_done_inner",
                        lambda *_: (_ for _ in ()).throw(RuntimeError("injected failure")))

    errors: list = []
    monkeypatch.setattr(app, "_report_action_error",
                        lambda *a: errors.append(a))

    # Pre-set dropdowns to "scanning…" as _scan_steam would.
    for mt in app._steam_pick_vars:
        app._steam_pick_vars[mt].set("scanning…")

    app._on_steam_scan_done("1145360", object())  # meta value irrelevant

    # All dropdowns must be reset — none left on "scanning…".
    for mt, var in app._steam_pick_vars.items():
        assert var.get() == "— scan error —", (
            f"{mt} dropdown still shows {var.get()!r} after error — "
            "silent freeze not prevented"
        )
    # User must see the routed error.
    assert errors, "expected _report_action_error after callback exception"


def test_led_restore_button_can_replace_the_ledblinky_folder(monkeypatch, tmp_path):
    """It asked to replace the files, then stopped because the folder exists."""
    from click.testing import CliRunner

    from spindoctor import cli as cli_mod
    from spindoctor import config as cfg_mod
    from spindoctor.backup import apply_backup, plan_backup

    live = tmp_path / "LEDBlinky"
    live.mkdir()
    (live / "Settings.ini").write_text("saved", encoding="utf-8")
    cfg = cfg_mod.Config(ledblinky_dir=str(live))
    plan = plan_backup(cfg, tmp_path / "backups", components=["ledblinky"])
    apply_backup(plan, cfg)
    (live / "Settings.ini").write_text("changed", encoding="utf-8")

    app = object.__new__(gui._SpinDoctorGUI)
    app._global_apply_var = _Value(True)
    app._global_verbose_var = _Value(False)
    app.messagebox = SimpleNamespace(askyesno=Mock(return_value=True))
    app._run_cli = Mock()

    app._run_led_restore(str(plan.backup_root))

    app.messagebox.askyesno.assert_called_once()
    result = CliRunner().invoke(cli_mod.cli, app._run_cli.call_args.args[1])
    assert result.exit_code == 0, result.output
    assert (live / "Settings.ini").read_text(encoding="utf-8") == "saved"


# ─── game remove --remove-pclauncher GUI wiring ───────────────────────────────


def _answer_remove(monkeypatch, app, *ticks, answer="Remove"):
    """Answer the remove question: tick the boxes that start with *ticks*. Gives what it said."""
    said = []

    def wait(win):
        said.extend(str(w.cget("text")) for w in _widgets(win) if w.winfo_class() in ("TLabel", "TCheckbutton"))
        for box in [w for w in _widgets(win) if w.winfo_class() == "TCheckbutton"]:
            if str(box.cget("text")).startswith(ticks or ("-",)):
                box.invoke()
        _button(win, answer).invoke()
    monkeypatch.setattr(app.root, "wait_window", wait)
    return said


def test_removing_games_names_them_and_asks(monkeypatch, tmp_path, config_home):
    app, _cab = _games_page(monkeypatch, tmp_path)
    try:
        app._global_apply_var.set(True)
        _pick_game(app, "Space Garden", "Tiny Racer")
        said = _answer_remove(monkeypatch, app, answer="Cancel")
        app._gwm_remove()
        assert said[0] == "Remove 2 games from the PC Games wheel?\n\n• Space Garden\n• Tiny Racer"
        assert app.ran == [] and len(app._gwm_data) == 2

        _answer_remove(monkeypatch, app, "Ignore", "Also delete")
        app._gwm_remove()
        # Ignored last: a game that couldn't be removed isn't ignored either.
        assert app.ran == [
            ["game", "remove", "--system", "PC Games", "Space Garden", "Tiny Racer",
             "--apply", "--verbose", "--remove-pclauncher"],
            ["ignore", "add", "--system", "PC Games", "Space Garden", "Tiny Racer"]]
        assert app._gwm_data == []

        # The boxes are for one removal: the next game would lose its launch file too.
        app._gwm_load()
        app.ran.clear()
        _answer_remove(monkeypatch, app)
        _pick_game(app, "Tiny Racer")
        app._gwm_remove()
        assert app.ran == [["game", "remove", "--system", "PC Games", "Tiny Racer", "--apply", "--verbose"]]
        # Another game isn't picked in its place: the next Remove would take that one.
        assert [g["name"] for g in app._gwm_data] == ["Space Garden"] and app._gwm_picked() == []

        # No launch files where no emulator of PC games is used.
        _pick_system(app, "MAME")
        _pick_game(app, app._gwm_data[0]["name"])
        said = _answer_remove(monkeypatch, app, answer="Cancel")
        app._gwm_remove()
        assert "Ignore it, so a sync or scan leaves it out" in said and "launch file" not in "".join(said)
    finally:
        app.root.destroy()


def test_many_games_fit_on_a_windows_command_line():
    names = [f"A game with quite a long name for its row {i:04}" for i in range(1000)]
    batches = gui._SpinDoctorGUI._in_batches(names)
    assert [name for batch in batches for name in batch] == names
    assert len(batches) > 1 and all(len(subprocess.list2cmdline(batch)) < 30000 for batch in batches)


def test_picking_a_row_picks_the_game_to_rename_and_fix(monkeypatch, tmp_path, config_home):
    """With one game highlighted, Rename and Apply fix acted on another. And a
    name typed for one game must not be given to the next one picked."""
    app, _cab = _games_page(monkeypatch, tmp_path)
    try:
        said = []
        monkeypatch.setattr(app, "_flash_status", lambda text, **_k: said.append(text))
        monkeypatch.setattr("spindoctor.edit.plan_rename", lambda *_a, **_k: SimpleNamespace(warnings=[]))
        _pick_game(app, "Space Garden")
        assert (app._rename_to_var.get(), app._rename_title_var.get()) == ("Space Garden", "Space Garden")
        app._run_rename_or_clone("rename")
        assert app.ran == [] and "Change the ROM name or the title first" in said[-1]

        app._rename_to_var.set("Moon Garden")
        _pick_game(app, "Tiny Racer")
        assert app._rename_to_var.get() == "Tiny Racer"
        assert said[-1] == "The name you typed for Space Garden was cleared: you picked another game."
        assert app._last_game("PC Games") == "Tiny Racer"

        app._rename_to_var.set("Tiny Racer II")
        app._run_rename_or_clone("rename")
        app._rename_title_var.set("Tiny Racer 2")
        app._run_rename_or_clone("clone")
        app._rename_to_var.set("Tiny Racer")            # the title alone
        app._run_rename_or_clone("rename")
        app._run_rename_or_clone("clone")
        assert "Type another ROM name for the copy" in said[-1]
        named = ["--system", "PC Games", "--game", "Tiny Racer"]
        assert app.ran == [
            ["rename", *named, "--to", "Tiny Racer II"],
            ["clone", *named, "--to", "Tiny Racer II", "--display-name", "Tiny Racer 2"],
            ["batch-edit", *named, "--set", "description=Tiny Racer 2"]]

        _pick_game(app, "Space Garden", "Tiny Racer")   # which one would get the name?
        app.ran.clear()
        app._run_rename_or_clone("rename")
        app._pc_change_start()
        assert app.ran == [] and "Pick one game in the list first." in said[-1]
    finally:
        app.root.destroy()


def test_a_renamed_game_stays_picked_also_in_an_unsaved_order(monkeypatch, tmp_path, config_home):
    app, _cab = _games_page(monkeypatch, tmp_path)
    try:
        monkeypatch.setattr("spindoctor.edit.plan_rename", lambda *_a, **_k: SimpleNamespace(warnings=[]))
        app._global_apply_var.set(True)
        _pick_game(app, "Space Garden")
        app._gwm_move_down()
        app._rename_to_var.set("Moon Garden")
        app._run_rename_or_clone("rename")
        assert app.ran[-1][-1] == "--apply"
        assert [g["name"] for g in app._gwm_data] == ["Tiny Racer", "Moon Garden"] and app._gwm_dirty
        assert app._gwm_picked() == ["Moon Garden"] and app._rename_game_var.get() == "Moon Garden"
        app._rename_to_var.set("Sun Garden")
        app._run_rename_or_clone("clone")
        assert [g["name"] for g in app._gwm_data] == ["Tiny Racer", "Moon Garden", "Sun Garden"]
    finally:
        app.root.destroy()


def test_find_shows_the_games_that_match_and_keeps_their_places(monkeypatch, tmp_path, config_home):
    app, _cab = _games_page(monkeypatch, tmp_path, "MAME")
    try:
        names = [g["name"] for g in app._gwm_data]
        last = names[-1]
        app._gwm_find_var.set(last.upper())
        app._gwm_find_first()
        rows = app._gwm_tree.get_children()
        assert rows[0] == str(len(names)) and app._gwm_picked() == [last]
        assert app._rename_game_var.get() == last
        assert f"of {len(names)} games" in str(app._gwm_count_label.cget("text"))
        app._gwm_goto_var.set("1")
        app._gwm_move_to_pos()                  # its place among all games, not among those found
        assert [g["name"] for g in app._gwm_data] == [last] + names[:-1]
        assert "order not saved" in str(app._gwm_count_label.cget("text"))
        app._gwm_find_var.set("")
        app._gwm_find_now()
        assert len(app._gwm_tree.get_children()) == len(names) and app._gwm_picked() == [last]
    finally:
        app.root.destroy()


def test_picked_rows_move_together(monkeypatch, tmp_path, config_home):
    app, _cab = _games_page(monkeypatch, tmp_path, "MAME")
    try:
        said = []
        monkeypatch.setattr(app, "_set_status", said.append)
        app._gwm_data = [{"name": n, "description": n} for n in "abcde"]
        app._gwm_repopulate_tree(("b", "d"))

        def order():
            return "".join(g["name"] for g in app._gwm_data)
        app._gwm_move_up()
        assert order() == "badce" and app._gwm_picked() == ["b", "d"]
        app._gwm_move_up()
        assert order() == "badce" and said[-1] == "Already at the top."
        app._gwm_goto_var.set("4")
        app._gwm_move_to_pos()
        assert order() == "acebd" and app._gwm_picked() == ["b", "d"]
        assert [app._gwm_tree.set(str(i), "name") for i in range(1, 6)] == list("acebd")
    finally:
        app.root.destroy()


def test_a_games_page_preview_runs_the_command(monkeypatch, tmp_path, config_home):
    """The page wrote its own previews, so they never reached History."""
    app, _cab = _games_page(monkeypatch, tmp_path)
    try:
        told = []
        monkeypatch.setattr(app, "_append_output", told.append)
        _pick_game(app, "Tiny Racer")
        _answer_remove(monkeypatch, app, "Ignore", "Also delete", answer="Show what would happen")
        app._gwm_remove()
        app._gwm_dirty = True
        app._gwm_save_order()
        assert app.ran[0] == ["game", "remove", "--system", "PC Games", "Tiny Racer", "--verbose", "--remove-pclauncher"]
        assert app.ran[1][:5] == ["game", "save-order", "--system", "PC Games", "--order-file"]
        assert "--apply" not in app.ran[1] and len(app.ran) == 2
        # `ignore add` has no preview, so what it would do is said instead.
        assert "ignore list: Tiny Racer" in "".join(told)
        # Nothing was removed or saved.
        assert len(app._gwm_data) == 2 and app._gwm_dirty
    finally:
        app.root.destroy()


@pytest.mark.parametrize("answer", [True, False])
def test_rename_asks_when_the_game_may_not_start_after_it(monkeypatch, tmp_path, config_home, answer):
    from tests.harness.cabinet import build_cabinet, write_config

    write_config(build_cabinet(tmp_path / "Cab"))
    app = _process_gui(monkeypatch)
    monkeypatch.setattr(app, "_run_background", _run_now)
    app._rename_system_var, app._rename_game_var, app._rename_to_var = _Value("MAME"), _Value("pacman"), _Value("Pac Man")
    app._rename_title_var, app._gwm_names_for = _Value("Pac-Man"), ("pacman", "Pac-Man")
    app._global_apply_var, app._run_cli = _Value(True), Mock()
    app.messagebox.askyesno = Mock(return_value=answer)
    app._run_rename_or_clone("rename")
    assert "MAME knows a game by the name of its zip file" in app.messagebox.askyesno.call_args.args[1]
    assert app._run_cli.called is answer
    app._run_cli.reset_mock()
    app.messagebox.askyesno.reset_mock()
    app._rename_system_var.set("Nintendo Entertainment System")
    app._rename_game_var.set("Pixel Rally (Europe)")
    app._run_rename_or_clone("rename")
    app.messagebox.askyesno.assert_not_called()
    assert app._run_cli.call_args.args[1][-1] == "--apply"


@pytest.mark.parametrize("press, command", [
    (lambda app: app._gwm_remove(), ["game", "remove", "--system", "-sys", "--apply", "--verbose", "--", "-game"]),
    (lambda app: app._fav_add(), ["fav", "add", "--wheel", "own", "--apply", "--", "-sys", "-game"]),
    (lambda app: app._run_mainmenu_action("add", ["-sys"]), ["mainmenu", "add", "--apply", "--", "-sys"]),
    (lambda app: app._run_organize_undo(), ["organize", "--undo", "--", "-sys"]),
])
def test_a_name_that_starts_with_a_dash_is_no_option(monkeypatch, press, command):
    app = _process_gui(monkeypatch)
    for name in ("fav_system", "organize_system"):
        setattr(app, f"_{name}_var", _Value("-sys"))
    app._fav_rom_var, app._pc_games = _Value("-game"), False
    app._ask_remove_games = lambda *_a, **_k: (False, False)
    app._fav_wheel_var = _Value("Game's own wheel")
    app._gwm_tree = SimpleNamespace(selection=lambda: ("1",))
    app._gwm_data, app._gwm_loaded_system = [{"name": "-game", "description": ""}], "-sys"
    app._global_apply_var, app.messagebox.askyesno = _Value(True), lambda *_a, **_k: True
    app._run_cli = Mock()
    press(app)
    assert app._run_cli.call_args.args[1] == command


def test_sidebar_help_toggle_shows_and_hides_every_help_text(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("1200x800")
        app.root.update()
        assert len(app._help_bodies) >= 40
        assert all(body.winfo_manager() == "" for _f, body in app._help_bodies)

        app._show_help_var.set(True)
        app.root.update()
        assert all(body.winfo_manager() == "pack" for _f, body in app._help_bodies)
        frame, body = next(
            (f, b) for f, b in app._help_bodies if b.winfo_ismapped()
        )
        assert int(body.cget("wraplength")) == body.winfo_width() - 4

        app._show_help_var.set(False)
        app.root.update()
        assert all(body.winfo_manager() == "" for _f, body in app._help_bodies)
        assert frame.winfo_height() <= 2
    finally:
        app.root.destroy()


def test_pages_show_titles_and_safety_warnings_without_help_buttons(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        widgets = list(descendants(app._nb))
        assert not [
            w for w in widgets
            if w.winfo_class() == "TButton"
            and w.cget("text") in ("Show help", "Hide help")
        ]
        titles = {
            w.cget("text") for w in widgets
            if w.winfo_class() == "TLabel" and w.cget("style") == "PageTitle.TLabel"
        }
        assert titles == set(app._tab_base_names)
        assert set(gui._PAGE_SUMMARIES) == set(app._tab_base_names)
        labels = [
            w for w in widgets
            if w.winfo_class() in ("TLabel", "TLabelframe")
        ]
        for warning in ("Permanently deletes", "Move also removes the source", "Replace puts a file where"):
            matches = [w for w in labels if warning in str(w.cget("text"))]
            assert matches, warning
            assert all(w.winfo_manager() for w in matches)
    finally:
        app.root.destroy()


def test_short_pages_cannot_scroll_above_their_content(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("1200x900")
        # Let the deferred startup scan run first: with no config.json it
        # switches to Setup, which would leave Console unmapped (1px tall).
        app.root.update()
        idx = app._tab_base_names.index("Console")
        app._nb.select(idx)
        app.root.update()
        assert app._nb.index("current") == idx
        container = app._nb.nametowidget(app._nb.tabs()[idx])
        canvas = next(w for w in container.winfo_children() if w.winfo_class() == "Canvas")
        canvas.yview_scroll(-10, "units")
        app.root.update()
        assert canvas.canvasy(0) == 0
        assert canvas.yview() == (0.0, 1.0)
    finally:
        app.root.destroy()


def test_window_title_has_no_version(monkeypatch):
    # The version lives in Help → About, not the title bar.
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app.root.title() == __app_name__
        assert __version__ not in app.root.title()
    finally:
        app.root.destroy()


def test_setup_paths_start_blank_with_helper_text(monkeypatch):
    # No made-up default paths: an unset field is blank and says so.
    from spindoctor.config import load_config

    for _key, _label, hint, _allow_blank in gui._SETUP_FIELDS:
        assert ":\\" not in hint and ":/" not in hint
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        cfg = load_config()
        for key, _label, _hint, allow_blank in gui._SETUP_FIELDS:
            if getattr(cfg, key, ""):
                continue
            assert app._setup_vars[key].get() == "", key
            label = app._setup_hint_labels[key]
            assert label.winfo_manager() == "grid", key
            text = label.cget("text")
            assert text.startswith("Not set." if allow_blank else "Required, not set yet."), key
        key = next(k for k, *_ in gui._SETUP_FIELDS if not getattr(cfg, k, ""))
        app._setup_vars[key].set(r"X:\Somewhere")
        assert app._setup_hint_labels[key].winfo_manager() == ""
        app._setup_vars[key].set("")
        assert app._setup_hint_labels[key].winfo_manager() == "grid"
    finally:
        app.root.destroy()


def test_rescale_geometry_scales_size_and_position():
    assert gui._rescale_geometry("960x720+100+50", 1.5) == "1440x1080+150+75"
    assert gui._rescale_geometry("960x720", 1.0) == "960x720"
    assert gui._rescale_geometry("1440x1080-10+20", 2 / 3) == "960x720-7+13"


def test_treeview_rows_grow_with_the_font(monkeypatch):
    # A fixed rowheight clipped text at UI scale 1.5×/2× and on high-DPI
    # displays; rows now follow the font.
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_persist_ui_pref", lambda **_k: None)

        def rowheight():
            return int(app._ttk_style.lookup("Treeview", "rowheight"))

        def line():
            return int(app._named_font("TkDefaultFont").metrics("linespace"))

        assert rowheight() >= max(app._px(22), line())
        app._set_ui_scale(2.0)
        app.root.update_idletasks()
        assert rowheight() >= line() + app._px(6)
        app._set_ui_scale(1.0)
        assert rowheight() >= max(app._px(22), line())
    finally:
        app.root.destroy()


def test_ui_scale_changes_only_its_own_windows_fonts(monkeypatch):
    # tkinter's nametofont() goes to the first root still open, so each new
    # window scaled that window's fonts again: by a test's 17th window its
    # Treeview rows were 2 million pixels tall and Tk could not draw them.
    first, _tk = _build_gui_for_test(monkeypatch)
    try:
        before = first._named_font("TkDefaultFont").cget("size")
        second, _tk = _build_gui_for_test(monkeypatch)
        try:
            monkeypatch.setattr(second, "_persist_ui_pref", lambda **_k: None)
            second._set_ui_scale(2.0)
            assert first._named_font("TkDefaultFont").cget("size") == before
            assert abs(second._named_font("TkDefaultFont").cget("size")) > abs(before)
            assert int(second._ttk_style.lookup("Treeview", "rowheight")) < second._px(200)
        finally:
            second.root.destroy()
    finally:
        first.root.destroy()


def test_saved_geometry_records_its_dpi_scale(monkeypatch):
    from spindoctor.config import load_config

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._save_gui_state()
        assert load_config().gui_window_dpi_scale == round(app._dpi_scale, 3)
    finally:
        app.root.destroy()


# ── Bugs found in the GUI review ─────────────────────────────────────────


class _FakeProc:
    stdout = None

    def poll(self):
        return 0

    def wait(self):
        return 0


def test_undo_runs_are_recorded_as_writes_not_dry_runs(monkeypatch):
    app = _process_gui(monkeypatch)
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
    for args, dry_run in [
        (["curate", "--undo"], False),
        (["theme-apply", "--undo=latest"], False),
        (["theme-apply", "--revert-system", "MAME"], False),
        (["check-videos", "--undo"], True),   # the one that waits for --apply
        (["check-videos", "--undo", "--apply"], False),
        (["fetch-meta", "--all", "--clear-cache"], False),
        (["curate", "--help"], None),
        (["curate", "--all", "--apply", "--help"], None),
        (["media-scan", "D:\\Media", "--apply", "--list-manifests"], None),
    ]:
        app._proc = None
        app._run_cli("spindoctor", args)
        assert app._run_history[-1].dry_run is dry_run, args


def test_sidecar_restore_with_apply_off_is_a_preview(monkeypatch, tmp_path):
    import json as _json

    app = object.__new__(gui._SpinDoctorGUI)
    app._global_apply_var = _Value(False)
    app.messagebox = SimpleNamespace(askyesno=Mock())
    target = tmp_path / "Main Menu.xml"
    target.write_text("<menu/>", encoding="utf-8")
    listing = _json.dumps([{"path": str(tmp_path / "x.bak")}])
    monkeypatch.setattr(
        gui.subprocess, "run",
        lambda *_a, **_k: type("R", (), {"stdout": listing})(),
    )
    monkeypatch.setattr(app, "_ask_pick_sidecar", lambda *_a: str(tmp_path / "x.bak"))
    monkeypatch.setattr(app, "_run_background", _run_now, raising=False)
    titles, runs, flashes, page_done = [], [], [], []
    monkeypatch.setattr(app.messagebox, "askyesno",
                        lambda title, *_a, **_k: titles.append(title) or True)
    monkeypatch.setattr(app, "_run_cli",
                        lambda _b, args, on_complete=None: runs.append((args, on_complete)))
    monkeypatch.setattr(app, "_flash_status", lambda text, **_k: flashes.append(text))
    app._global_apply_var.set(False)
    app._restore_sidecar(target, on_complete=page_done.append)
    args, done = runs[-1]
    assert "--apply" not in args
    assert titles[-1] == "Preview restore"
    done(0)
    assert page_done == []  # the page's "restored" follow-up didn't run
    assert flashes and flashes[-1].startswith("Preview only")

    app._global_apply_var.set(True)
    app._restore_sidecar(target, on_complete=page_done.append)
    args, done = runs[-1]
    assert "--apply" in args and titles[-1] == "Confirm restore"
    done(0)
    assert page_done == [0]


@pytest.mark.parametrize("all_systems", [False, True])
@pytest.mark.parametrize("restore", ["_meta_restore_db_from_backup", "_meta_restore_rl_ini_from_backup"])
def test_restoring_a_backup_names_its_system_when_all_systems_is_on(monkeypatch, config_home, all_systems, restore):
    from spindoctor.config import Config, save_config

    save_config(Config(hyperspin_dir=str(config_home / "hs"), rocketlauncher_dir=str(config_home / "rl")))
    app = _override_gui()
    app._meta_scope_var.set("all" if all_systems else "this")
    app._meta_system_var.set("Sega Genesis")
    app._global_apply_var = _Value(True)
    app._cli_json = lambda _args: [{"path": "x.bak"}]
    app._ask_pick_sidecar = lambda *_a: "x.bak"
    app._run_background = _run_now
    app.messagebox = SimpleNamespace(askyesno=Mock(return_value=False))
    getattr(app, restore)()
    question = app.messagebox.askyesno.call_args.args[1]
    assert ("More systems are picked, but this is only for Sega Genesis" in question) is all_systems


def test_saved_folders_show_on_the_setup_page(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._setup_start_label.winfo_manager()       # nothing is set: it says where to start
        app._sync_setup_form({"roms_dir": r"X:\ROMs", "hyperspin_dir": r"X:\HyperSpin"})
        assert app._setup_vars["roms_dir"].get() == r"X:\ROMs"
        assert app._setup_vars["hyperspin_dir"].get() == r"X:\HyperSpin"
        assert app._setup_dirty is False
        assert not app._setup_start_label.winfo_manager()
    finally:
        app.root.destroy()


def test_setup_says_which_folders_are_there_and_opens_what_needs_a_look(monkeypatch, tmp_path):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_run_background", _run_now)
        for name in ("Games", "HyperSpin/Databases", "Empty"):
            (tmp_path / name).mkdir(parents=True)
        typed = {"hyperspin_dir": tmp_path / "HyperSpin", "roms_dir": tmp_path / "Games",
                 "emulators_dir": tmp_path / "Emulatrs", "rocketlauncher_dir": "RocketLauncher",
                 "output_dir": tmp_path / "New"}
        for key, value in typed.items():
            app._setup_vars[key].set(str(value))
        app._check_setup_folders()

        def shown(key):
            return app._setup_status[key].cget("text")
        assert [shown(key) for key in typed] == ["✓", "✓", "not found", "check this", "not made yet"]
        assert "isn't a full path" in app._setup_hint_labels["rocketlauncher_dir"].cget("text")
        assert app._setup_found_label.cget("text") == "2 of 4 folders found"
        assert not app._setup_more.is_open

        app._setup_vars["hyperspin_dir"].set(str(tmp_path / "Empty"))
        app._setup_vars["mame_executable"].set(str(tmp_path / "mame.exe"))
        app._check_setup_folders()
        assert "has no Databases folder" in app._setup_hint_labels["hyperspin_dir"].cget("text")
        assert app._setup_more.is_open and app._setup_more._hint.cget("text") == "MAME program not found"

        app._setup_more.close()         # closed by hand, it stays closed while nothing else goes wrong
        app._check_setup_folders()
        assert not app._setup_more.is_open
    finally:
        app.root.destroy()


def test_typing_in_a_folder_box_looks_for_the_folder(monkeypatch, tmp_path):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._setup_vars["roms_dir"].set(str(tmp_path))
        waited = time.time() + 5
        while app._setup_status["roms_dir"].cget("text") != "✓" and time.time() < waited:
            app.root.update()
            time.sleep(0.01)
        assert app._setup_status["roms_dir"].cget("text") == "✓"
    finally:
        app.root.destroy()


def test_setup_says_which_download_accounts_are_filled_in(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        def hint():
            return app._setup_accounts._hint.cget("text")
        assert hint() == "TheGamesDB not set, ScreenScraper not set"
        assert app._setup_vars["screenscraper_devid"].get() == ""   # the stand-in that never worked
        assert app._setup_dirty is False
        app._setup_vars["thegamesdb_key"].set("made-up")
        assert not app._setup_accounts.is_open
        app._setup_vars["screenscraper_user"].set("player1")
        app._setup_vars["screenscraper_pass"].set("made-up")
        assert hint() == "TheGamesDB set, ScreenScraper still needs the developer ID and developer password"
        assert app._setup_accounts.is_open
    finally:
        app.root.destroy()


def test_other_settings_are_listed_and_saved_through_the_cli(monkeypatch):
    from spindoctor.config import Config
    from spindoctor.setting_info import report

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_run_background", _run_now)
        now = Config(thegamesdb_key="hunter2", test_helper_processes=["-a.exe", "b.exe"])
        monkeypatch.setattr(app, "_cli_json", lambda args, timeout=30: report(now))
        app._read_other_settings()
        tree = app._other_table.tree
        listed = set(tree.get_children())
        # Folders and accounts have a place on the page, and the window keeps its own.
        on_page = {field[0] for field in gui._SETUP_FIELDS + gui._CRED_FIELDS}
        assert listed == {e["key"] for e in report(now) if not e["own"]} - on_page
        assert "hunter2" not in str([tree.item(key, "values") for key in listed])

        ran = []
        monkeypatch.setattr(app, "_run_cli", lambda _program, args, on_complete=None: ran.append(args) or True)
        app._flash_validation = Mock()
        for key, typed in (("backup_before_modify", "Off"), ("test_game_seconds", "45"),
                           ("test_helper_processes", "-a.exe")):
            tree.selection_set(key)
            app.root.update()
            app._other_var.set(typed)
            app._save_other_setting()
        assert ran == [["config", "set", "backup_before_modify", "Off"],
                       ["config", "set", "test_game_seconds", "45"],
                       ["config", "set", "--", "test_helper_processes", "-a.exe"]]
        app._save_other_setting(default=True)
        assert ran[3:] == [["config", "set", "test_helper_processes", ""]]
        app._other_var.set("-a.exe, b.exe")     # as it is
        app._save_other_setting()
        assert len(ran) == 4
        app._flash_validation.assert_called_once()
    finally:
        app.root.destroy()


def test_the_settings_on_the_page_have_the_names_the_list_has():
    from spindoctor.setting_info import BY_KEY

    for key, label, *_rest in gui._SETUP_FIELDS + gui._CRED_FIELDS:
        assert BY_KEY[key].name == label


def _fake_systems(monkeypatch, systems, wheel=None):
    from spindoctor import mainmenu

    monkeypatch.setattr(gui, "get_systems", lambda _cfg: list(systems))

    def _no_menu(_cfg):
        raise OSError("no Main Menu.xml")

    if wheel is None:
        monkeypatch.setattr(mainmenu, "load_main_menu", _no_menu)
    else:
        entries = [type("E", (), {"system": s})() for s in wheel]
        monkeypatch.setattr(mainmenu, "load_main_menu",
                            lambda _cfg: type("M", (), {"entries": entries})())


def test_system_filter_narrows_the_dropdowns(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        _fake_systems(monkeypatch, ["MAME", "Nintendo 64", "Sega Genesis"])
        app._system_filter_var.set("mame")
        app._refresh_systems()
        assert list(app._current_system_combo["values"]) == ["MAME"]
        app._system_filter_var.set("")
        app._refresh_systems()
        assert len(app._current_system_combo["values"]) == 3
    finally:
        app.root.destroy()


def test_main_menu_folder_is_not_badged_as_missing_from_the_wheel(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        _fake_systems(monkeypatch, ["MAME", "Main Menu", "Orphan"], wheel=["MAME"])
        app._refresh_systems()
        assert list(app._current_system_combo["values"]) == [
            "MAME", "Main Menu", "Orphan" + gui._NOT_IN_WHEEL_SUFFIX,
        ]
    finally:
        app.root.destroy()


def test_startup_fills_section_game_lists(monkeypatch):
    # Section vars were set straight to systems[0], so the sidebar push
    # skipped them and their game lists stayed empty.
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        _fake_systems(monkeypatch, ["MAME", "Nintendo 64"], wheel=["MAME", "Nintendo 64"])
        calls = []
        for name in ("_refresh_fav_games", "_refresh_ignore_games"):
            monkeypatch.setattr(app, name, lambda n=name: calls.append(n))
        for var_attr, _r in gui._SYSTEM_FOLLOWERS:
            getattr(app, var_attr).set("")
        app._current_system_var.set("")
        app._refresh_systems()
        assert app._fav_system_var.get() == "MAME"
        assert sorted(calls) == [
            "_refresh_fav_games", "_refresh_ignore_games",
        ]
    finally:
        app.root.destroy()


def test_game_lists_load_for_a_not_in_wheel_system(monkeypatch):
    app = object.__new__(gui._SpinDoctorGUI)
    seen = []

    class _Db:
        def games(self):
            return {}

    def _load(name, _dir):
        seen.append(name)
        return _Db()

    monkeypatch.setattr(gui, "load_database", _load)
    app._load_games_for_system("Orphan" + gui._NOT_IN_WHEEL_SUFFIX)
    assert seen == ["Orphan"]


def test_the_badge_binding_of_a_system_list_is_added_once(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        combo = app._current_system_combo
        _fake_systems(monkeypatch, ["MAME"])
        app._refresh_systems()
        before = combo.bind("<<ComboboxSelected>>")
        for _ in range(3):
            app._refresh_systems()
        assert combo.bind("<<ComboboxSelected>>") == before
    finally:
        app.root.destroy()


def test_stale_done_marker_is_ignored(monkeypatch):
    app = _process_gui(monkeypatch)
    current, old = _FakeProc(), _FakeProc()
    app._proc = current
    called = []
    app._on_proc_done(gui._DoneMarker(0, called.append, old))
    assert called == [] and app._proc is current
    app._on_proc_done(gui._DoneMarker(0, called.append, current))
    assert called == [0] and app._proc is None


def test_chain_does_not_start_while_busy(monkeypatch):
    app = _process_gui(monkeypatch)
    monkeypatch.setattr(app.messagebox, "showinfo", lambda *_a, **_k: None)
    app._proc = _FakeProc()
    assert app._chain_start(3) is False
    assert getattr(app, "_chain_progress", None) is None
    app._proc = None
    assert app._chain_start(3) is True
    app._chain_end()


def test_stop_ends_a_chained_workflow(monkeypatch):
    app = _process_gui(monkeypatch)
    launched = []
    monkeypatch.setattr(gui.subprocess, "Popen",
                        lambda *_a, **_k: launched.append(1) or _FakeProc())
    proc = _FakeProc()
    app._proc = proc
    app._chain_progress = (1, 3)
    app._stop_requested = True  # what _stop_running sets
    app._on_proc_done(gui._DoneMarker(
        1, lambda _rc: app._run_cli("spindoctor", ["tools-audit"]), proc,
    ))
    assert launched == []
    assert app._chain_progress is None
    assert app._proc is None and app._stop_requested is False
    # The next command the user starts runs normally.
    app._run_cli("spindoctor", ["doctor"])
    assert launched == [1]


def test_find_keeps_the_output_divider_and_sits_above_the_text(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._output_visible
        toggles = []
        monkeypatch.setattr(app, "_toggle_output", lambda **k: toggles.append(k))
        app._find_open()
        app.root.update_idletasks()
        assert toggles == []
        assert str(app._find_bar.pack_info()["in"]) == str(app._out_frame)
        app._find_close()
    finally:
        app.root.destroy()


def test_dialogs_scale_with_the_display():
    app = object.__new__(gui._SpinDoctorGUI)
    app.root = SimpleNamespace(winfo_screenwidth=lambda: 3840, winfo_screenheight=lambda: 2160)
    app._dpi_scale = 1.5
    win = Mock(spec=["geometry", "bind", "destroy"])
    app._fit_geometry(win, 640, 480)
    win.geometry.assert_called_once_with("960x720")
    win.bind.assert_called_once()
    assert win.bind.call_args.args[0] == "<Escape>"
    win.bind.call_args.args[1](object())
    win.destroy.assert_called_once()

    app.root = SimpleNamespace(winfo_screenwidth=lambda: 1024, winfo_screenheight=lambda: 768)
    app._fit_geometry(win, 1200, 900)
    assert win.geometry.call_args.args == ("964x648",)


def test_run_cli_reports_whether_it_started(monkeypatch):
    app = _process_gui(monkeypatch)
    busy, launched = [], []
    monkeypatch.setattr(app.messagebox, "showinfo",
                        lambda title, *_a, **_k: busy.append(title))
    monkeypatch.setattr(gui.subprocess, "Popen",
                        lambda *_a, **_k: launched.append(1) or _FakeProc())
    assert app._run_cli("spindoctor", ["doctor"]) is True
    # An exited-but-unfinalized proc (done marker not yet processed)
    # still blocks the next launch: no Popen, "Busy" dialog shown.
    assert app._run_cli("spindoctor", ["doctor"]) is False
    assert busy == ["Busy"]
    assert launched == [1]


def test_migration_updates_rom_paths_and_nothing_else(monkeypatch):
    """Its button added and removed Main Menu wheels."""
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._global_apply_var.set(True)
        app._run_cli = Mock()
        widgets = [app._nb.nametowidget(app._nb.tabs()[app._tab_base_names.index("Migration")])]
        for widget in widgets:
            widgets.extend(widget.winfo_children())
        next(w for w in widgets if w.winfo_class() == "TButton"
             and w.cget("text") == "Update RocketLauncher INIs").invoke()
        app._run_cli.assert_called_once_with(
            "spindoctor", ["generate-config", "--no-main-menu", "--no-global-emulators", "--apply"])
    finally:
        app.root.destroy()


def test_migration_shows_folders_systems_and_runs_by_itself(monkeypatch, tmp_path):
    """Its systems follow the scan, not the sidebar's filter, and keep their ticks; its folders
    and runs are read again each time the page is shown."""
    build_all = gui._SpinDoctorGUI._build_all_pages
    monkeypatch.setattr(gui._SpinDoctorGUI, "_build_all_pages", lambda _self: None)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        # The startup scan runs before the page exists.
        _fake_systems(monkeypatch, ["MAME", "Main Menu", "Orphan"], wheel=["MAME"])
        app._refresh_systems()
        build_all(app)
        systems = app._migrate_systems
        assert [systems.tree.item(name, "values")[1:] for name in systems.tree.get_children()] == [
            ("MAME", ""), ("Main Menu", ""), ("Orphan", "Not in wheel")]
        systems.set_checked("Orphan", True)
        _fake_systems(monkeypatch, ["Atari 2600", "MAME", "Orphan"], wheel=["MAME", "Orphan"])
        app._system_filter_var.set("mame")
        app._refresh_systems()
        assert list(app._current_system_combo["values"]) == ["MAME"]
        assert systems.tree.get_children() == ("Atari 2600", "MAME", "Orphan") and systems.checked() == ["Orphan"]

        for folder in ("ROMs", "HyperSpin"):
            (tmp_path / "Arcade" / folder).mkdir(parents=True)
        config = gui.Config()
        config.roms_dir, config.hyperspin_dir = str(tmp_path / "Arcade" / "ROMs"), str(tmp_path / "Arcade" / "HyperSpin")
        config.emulators_dir = str(tmp_path / "Arcade" / "Gone")
        monkeypatch.setattr(gui, "load_config", lambda: config)
        monkeypatch.setattr(app, "_run_background", lambda work, done, failed: done(work()))
        runs = [{"name": "migrate-1.json", "run": "older"}, {"name": "migrate-2.json", "run": "newer"}]
        monkeypatch.setattr(app, "_cli_json", lambda _args: list(runs))
        app._refresh_migration()
        now = {key: app._migrate_table.tree.item(key, "values")[2] for key in app._migrate_table.tree.get_children()}
        assert now == {"roms": config.roms_dir, "hyperspin": config.hyperspin_dir,
                       "emulators": f"{config.emulators_dir} (not found)",
                       "rocketlauncher": "Not set on the Setup page", "ledblinky": "Not set on the Setup page"}
        assert app._selected_migrate_components() is None
        assert app._fix_from_var.get() == str(tmp_path / "Arcade")
        assert app._migrate_undo_combo.get() == "newer"
        app._migrate_undo_combo.current(1)
        app._migrate_table.set_checked("ledblinky", False)
        runs.append({"name": "migrate-3.json", "run": "newest"})
        app._refresh_migration()
        assert app._migrate_undo_combo.get() == "older"
        assert app._selected_migrate_components() == "roms,hyperspin,emulators,rocketlauncher"
        runs.clear()
        app._refresh_migration()
        assert app._migrate_undo_combo.get() == "Nothing to undo" and "disabled" in app._migrate_undo_btn.state()
    finally:
        app._system_filter_var.set("")
        app.root.destroy()


def test_a_slow_read_doesnt_bring_an_undone_run_back(monkeypatch):
    app = object.__new__(gui._SpinDoctorGUI)
    later = _Later(monkeypatch, app)
    app._migrate_runs = []
    app._show_migrate_runs = lambda runs, _none: shown.append([run["name"] for run in runs])
    shown, answers = [], [[], [{"name": "migrate-1.json"}]]
    app._cli_json = lambda _args: answers.pop()
    app._refresh_migration()        # when the page opens
    app._refresh_migration()        # when an undo is done
    opened, after = later.jobs[1], later.jobs[3]
    shown.clear()
    for work, done, _failed in (opened, after):
        done(work())
    assert shown == [[]]


def test_migration_shows_one_job_and_says_what_its_buttons_do(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        move, fix = app._migrate_jobs["move"], app._migrate_jobs["fix"]
        assert move.winfo_manager() and not fix.winfo_manager()
        assert app._migrate_for_move.winfo_manager() and not app._migrate_for_copy.winfo_manager()
        assert (app._migrate_go.cget("text"), app._fix_go.cget("text")) == ("Preview move", "Preview paths")

        app._global_apply_var.set(True)
        assert (app._migrate_go.cget("text"), app._fix_go.cget("text")) == ("Move now", "Fix paths now")
        app._migrate_keep_source_var.set(True)
        app._show_migrate_mode()
        assert app._migrate_go.cget("text") == "Copy now"
        assert app._migrate_for_copy.winfo_manager() and not app._migrate_for_move.winfo_manager()
        app._migrate_job.set("fix")
        app._show_migrate_job()
        assert fix.winfo_manager() and not move.winfo_manager()
    finally:
        app.root.destroy()


def test_gui_output_drain_yields_and_preserves_completion_order():
    import queue
    from types import SimpleNamespace
    from spindoctor import gui
    q = queue.Queue()
    lines = [f"line {n}\n" for n in range(501)]
    for line in lines:
        q.put(line)
    q.put(gui._DoneMarker(0, None))
    output, recorded, done, scheduled, stuck_checks = [], [], [], [], []
    app = SimpleNamespace(
        _line_queue=q, _tell=lambda text: (output.append(text), recorded.append(text)),
        _on_proc_done=lambda marker: done.append("".join(output)),
        _check_stuck_proc=lambda: stuck_checks.append(True),
        _run_tk_calls=lambda: None,
        root=SimpleNamespace(after=lambda delay, callback: scheduled.append(delay)),
    )
    app._drain_queue = lambda: gui._SpinDoctorGUI._drain_queue(app)
    app._drain_queue()
    assert q.qsize() == 302
    assert len(output) == 1
    assert not done and not stuck_checks and scheduled
    assert scheduled == [1]
    app._drain_queue()
    app._drain_queue()
    assert done == ["".join(lines)]
    assert "".join(recorded) == "".join(lines)
    assert len(output) == 3
    assert scheduled == [1, 1, 50]


# ─── Test games page (spindoctor test) ────────────────────────────────────────

def _test_page_app(monkeypatch, tmp_path, **cfg_values):
    """The GUI with SpinDoctor's folder and test runs inside *tmp_path*."""
    import spindoctor.config as config_mod
    from spindoctor.config import Config

    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "home")
    cfg = Config(test_results_dir=str(tmp_path / "runs"), **cfg_values)
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    monkeypatch.setattr(gui._SpinDoctorGUI, "_run_background",
                        lambda self, work, on_done, on_error: on_done(work()))
    app, tk = _build_gui_for_test(monkeypatch)
    return app, cfg


def test_test_games_sidebar_group_and_writing_summary():
    # The construction smoke already pins the actual 17-page order.
    assert ("Wheels & cabinet", ("Custom Wheels", "Cabinet Tools", "Intro Video", "LEDBlinky", "Lightgun",
                                 "Test games", "Generate Media")) in gui._SIDEBAR_GROUPS
    assert "Nothing on this page changes files" not in gui._PAGE_SUMMARIES["Test games"]


def test_test_games_starts_with_the_saved_settings(monkeypatch, tmp_path):
    app, _cfg = _test_page_app(monkeypatch, tmp_path, test_per_system=5,
                              test_game_seconds=11, test_cleanup="remove")
    try:
        app._new_test_seed = lambda: "7"
        app._test_system_var.set("Nintendo 64")
        listed = ["test", "--system", "Nintendo 64", "--per-system", "5", "--seed", "7",
                  "--seconds", "11", "--cleanup", "remove"]
        assert app._test_args() == listed
        assert "removes new files" in str(app._test_more._hint.cget("text"))    # said while it is closed
        # Show games only lists them, with Apply changes on, too.
        app._run_cli = Mock()
        app._global_apply_var.set(True)
        app._test_show_btn.invoke()
        app._run_cli.assert_called_once_with("spindoctor", listed, on_complete=app._test_done)
    finally:
        app.root.destroy()


def test_typing_in_a_choices_box_picks_that_choice(monkeypatch, tmp_path):
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    try:
        app._test_games_var.set("orbit | pix*")
        assert app._test_pick_var.get() == "names"
        app._test_n_var.set("5")
        assert app._test_pick_var.get() == "random"
    finally:
        app.root.destroy()


def test_several_systems_are_tested_in_one_run(monkeypatch, tmp_path):
    """It took All systems, or a run for each."""
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    try:
        app._test_system_var.set("MAME")
        app._test_all_var.set(True)
        app._test_pick_var.set("all")
        app._test_set_systems(["NES", "SNES"])
        assert app._test_args()[:5] == ["test", "--system", "NES", "--system", "SNES"]
        assert app._test_systems_var.get() == "NES and SNES"
        app._test_set_systems([])
        assert app._test_args()[:4] == ["test", "--system", "MAME", "--all"]
    finally:
        app.root.destroy()


def test_lightgun_target_does_not_follow_to_another_system(monkeypatch, tmp_path):
    """Configure wrote the first system's target into the next one's settings."""
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    try:
        app._run_cli = Mock()
        app._select_page("Lightgun")
        app._lg_system_var.set("Sega Model 2")
        app._lg_target_var.set("model2")
        app._lg_extra_args_var.set("-nocrosshair")
        app._lg_system_var.set("Sega Model 2")              # the same one
        app._run_lg_configure()
        assert "model2" in app._run_cli.call_args.args[1]
        app._current_system_var.set("Sega Naomi")
        app._push_current_system()
        app._run_lg_configure()
        assert app._run_cli.call_args.args[1] == ["lightgun", "configure", "--system", "Sega Naomi"]
    finally:
        app.root.destroy()


def _test_logic_app(monkeypatch):
    """Test-games handlers, without Tk traces or background workers."""
    from spindoctor.config import Config

    app = _process_gui(monkeypatch)
    cfg = Config()
    values = {
        "system": "", "genre": "Any", "games": "", "like": "", "all": False, "pick": "random", "total": False,
        "n": str(cfg.test_per_system), "seconds": str(cfg.test_game_seconds),
        "hs": False, "intro": False, "leave_hs": False, "skipped": False,
        "cleanup": gui._TEST_CLEANUPS[cfg.test_cleanup or "report"],
    }
    for name, value in values.items():
        setattr(app, "_test_" + name + "_var", _Value(value))
    app._test_systems = []
    app._global_apply_var = _Value(False)
    app._global_verbose_var = _Value(False)
    app._flash_validation = Mock()
    app._refresh_test_results = Mock()
    app._run_background = lambda work, on_done, on_error: on_done(work())
    app._cli_json = Mock(return_value={"games": [], "skipped_systems": []})
    seeds = iter("123456789")
    app._new_test_seed = lambda: next(seeds)
    return app


def test_test_games_args_from_the_page(monkeypatch):
    app = _test_logic_app(monkeypatch)
    app._test_system_var.set("Nintendo 64")
    assert app._test_args() == ["test", "--system", "Nintendo 64", "--per-system", "3", "--seed", "1",
                                "--seconds", "20", "--cleanup", "report"]
    app._test_all_var.set(True)
    app._test_genre_var.set("Shoot*")
    app._test_like_var.set("Galaga | Pac*")
    app._test_total_var.set(True)
    app._test_n_var.set("8")
    app._test_hs_var.set(True)
    app._test_intro_var.set(True)
    app._test_skipped_var.set(True)
    app._test_cleanup_var.set(gui._TEST_CLEANUPS["remove"])
    assert app._test_args() == [
        "test", "--all-systems", "--genre", "Shoot*", "--game", "Galaga", "--game", "Pac*",
        "--count", "8", "--include-skipped", "--seed", "2", "--seconds", "20", "--with-hyperspin",
        "--play-intro", "--cleanup", "remove"]
    app._test_hs_var.set(False)                 # the intro is HyperSpin's
    app._test_pick_var.set("all")
    assert app._test_args() == ["test", "--all-systems", "--genre", "Shoot*", "--all", "--include-skipped",
                                "--seconds", "20", "--cleanup", "remove"]
    app._test_pick_var.set("names")
    assert app._test_args() is None             # none typed
    app._flash_validation.reset_mock()
    app._test_games_var.set("orbit | pix*")
    assert app._test_args()[4:9] == ["--game", "orbit", "--game", "pix*", "--all"]
    for bad in ("0", "²"):
        app._test_seconds_var.set(bad)
        assert app._test_args() is None
    assert app._flash_validation.call_count == 2


def test_test_games_needs_a_system_or_a_pattern(monkeypatch):
    app = _test_logic_app(monkeypatch)
    assert app._test_args() is None
    app._flash_validation.assert_called_once()
    app._test_genre_var.set("Shooter")
    assert app._test_args()[:3] == ["test", "--genre", "Shooter"]


def test_test_games_launch_adds_apply_and_marks_the_run(monkeypatch):
    app = _test_logic_app(monkeypatch)
    app._run_cli = Mock(return_value=True)
    args = ["test", "--resume"]
    app._test_launch(args)
    app._run_cli.assert_called_once_with("spindoctor", args, on_complete=app._test_done)
    app._global_apply_var.set(True)
    app._test_launch(args)
    assert app._run_cli.call_args.args == ("spindoctor", args + ["--apply"])
    assert args == ["test", "--resume"]
    app._run_cli.call_args.kwargs["on_complete"](0)
    app._refresh_test_results.assert_called_once()


def test_launch_games_asks_first_and_launches_what_show_games_listed(monkeypatch):
    """Nothing asked, and each button drew its own random games."""
    app = _test_logic_app(monkeypatch)
    app._run_cli = Mock(return_value=True)
    app._test_system_var.set("NES")
    app._test_run()
    shown = app._run_cli.call_args.args[1]
    app._global_apply_var.set(True)
    app._cli_json.return_value = {
        "games": [{"System": "NES", "Game": "Alpha", "Reason": ""}, {"System": "NES", "Game": "Bravo", "Reason": ""},
                  {"System": "NES", "Game": "Gone", "Reason": "game file not found"}],
        "skipped_systems": [], "about_seconds": 70, "cleanup": "report", "resumes": ""}
    app.messagebox.askyesno = Mock(return_value=False)
    app._run_cli.reset_mock()
    app._test_run()
    question = app.messagebox.askyesno.call_args.args[1]
    assert "Launch 2 games on NES?" in question and "1m 10s" in question and "removed" not in question
    app._run_cli.assert_not_called()
    app.messagebox.askyesno.return_value = True
    app._test_run()
    assert app._run_cli.call_args.args[1] == shown + ["--apply"]
    app._run_cli.call_args.kwargs["on_complete"](2)         # one game failed
    assert app._test_args() != shown                        # the next run draws other games
    app._cli_json.return_value.update(resumes="NES started 2026-11-22 10:00", cleanup="remove")
    app._test_launch(["test", "--resume"])
    question = app.messagebox.askyesno.call_args.args[1]
    assert "Carry on the test of NES started 2026-11-22 10:00? It has 2 games left" in question
    assert "backed up, then removed" in question


def test_retest_failed_uses_the_pages_settings(monkeypatch):
    """A slow game failed again at 20 seconds, whatever the page said."""
    app = _test_logic_app(monkeypatch)
    app._run_cli = Mock(return_value=True)
    app._test_seconds_var.set("60")
    app._test_hs_var.set(True)
    app._test_cleanup_var.set(gui._TEST_CLEANUPS["remove"])
    app._test_shown_run = Path("runs") / "2026-11-06_120000"        # an older one, picked in the list
    app._test_again_failed()
    options = ["--seconds", "60", "--with-hyperspin", "--cleanup", "remove"]
    assert app._run_cli.call_args.args[1] == ["test", "--only-failed", "--run", "2026-11-06_120000"] + options
    app._test_row = lambda: {"System": "NES", "Game": "Bravo [T+Eng]"}
    app._test_again()
    assert app._run_cli.call_args.args[1] == ["test", "--system", "NES", "--game", "Bravo [T+Eng]"] + options


def test_a_genre_the_new_system_lacks_is_cleared(monkeypatch):
    app = _test_logic_app(monkeypatch)
    app._test_genre_combo = Mock()
    monkeypatch.setattr(gui, "load_config", lambda: SimpleNamespace(databases_dir=Path("db")))
    app._database_summary = lambda _system, _db: ([], ["Shooter", "Puzzle"], [])
    app._test_system_var.set("NES")
    for genre, left in (("shoot*", "shoot*"), ("Puzzle", "Puzzle"), ("Maze", "Any")):
        app._test_genre_var.set(genre)
        app._refresh_test_genres()
        assert app._test_genre_var.get() == left


def test_an_interrupted_recording_is_called_one_and_a_running_test_is_not_interrupted(monkeypatch, tmp_path):
    from spindoctor import gametest

    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    states = [("running", "test"), ("interrupted", "capture"), ("", "")]
    monkeypatch.setattr(gametest, "active_state", lambda: states[0])
    try:
        app._select_page("Test games")
        for state, managed in (("", ""), ("A recording was cut off", "pack"), ("", "")):
            app._select_page("Migration")
            app.root.update()
            app._select_page("Test games")          # coming back to the page looks again
            app.root.update()
            assert app._test_notice.notice.winfo_manager() == managed
            assert state in app._test_notice.label.cget("text")
            del states[0]
            states.append(("", ""))
    finally:
        app.root.destroy()


@pytest.mark.parametrize("command, launches", [
    ("test --system NES --count 2 --apply", True),
    ("generate-media record --system NES --apply --yes", True),
    ("test --system NES --count 2", False),
    ("generate-media put-in --all --apply", False),
])
def test_any_run_that_launches_games_is_stopped_gently(monkeypatch, command, launches):
    """A run started in Console, too: Stop closes its game and puts the play
    statistics back. Only the pages' own runs did."""
    app = _process_gui(monkeypatch)
    monkeypatch.setattr(gui, "resolve_cli_command", lambda _binary: ["spindoctor"])
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: Mock(**{"poll.return_value": None}))
    asked, ended = Mock(return_value=True), []
    app._test_request_stop = asked
    monkeypatch.setattr(gui.threading, "Thread",
                        lambda target, **_k: Mock(start=lambda: ended.append(target)))
    app._custom_var = _Value(command)
    app._run_custom()
    ended.clear()                                   # the output reader's own thread
    app._stop_running()
    assert asked.called == launches
    assert ended == [app._stop_test_worker if launches else gui.stop_worker]
    app._on_proc_done(gui._DoneMarker(0, None, app._proc))
    assert not app._test_run_active                 # the next run starts afresh


@pytest.mark.parametrize("page", ["Test games", "Generate Media"])
def test_a_refused_second_start_leaves_the_run_stoppable(monkeypatch, page):
    """Record games while a recording ran said "Busy", and Stop then ended the
    recorder at once, with the game open and the play statistics not back."""
    app = _genmedia_logic_app(monkeypatch, apply=True) if page == "Generate Media" else _test_logic_app(monkeypatch)
    app.__dict__.pop("_run_cli", None)
    app._global_apply_var = _Value(True)
    app.messagebox = Mock()
    app._gm_refresh_stages = Mock()
    monkeypatch.setattr(gui, "resolve_cli_command", lambda _binary: ["spindoctor"])
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: Mock(**{"poll.return_value": None}))
    start = app._gm_record if page == "Generate Media" else lambda: app._test_launch(["test", "--system", "NES"])
    start()
    running = app._proc
    assert running is not None
    start()
    app.messagebox.showinfo.assert_called_once()    # "Busy"
    assert app._proc is running
    app._test_request_stop = Mock(return_value=True)
    app._stop_running()
    app._test_request_stop.assert_called_once()


def test_stop_asks_a_test_run_to_stop_before_ending_it(monkeypatch, tmp_path, config_home):
    from spindoctor import _testrun, gametest
    from spindoctor.config import Config

    app = _test_logic_app(monkeypatch)
    cfg = Config(test_close_timeout=7)
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    _testrun.set_active(run_dir, {"pid": 1})
    proc = Mock()
    proc.poll.return_value = None
    app._proc = proc
    app._test_run_active = True
    killed = Mock()
    monkeypatch.setattr(gui, "stop_worker", killed)
    # One left over from before: the new run hasn't begun, so there's no game to close.
    assert not app._test_request_stop() and not list(run_dir.iterdir())
    monkeypatch.setattr(gametest, "active_state", lambda: ("running", "test"))
    app._test_stop_after_game()
    assert [p.name for p in run_dir.iterdir()] == [_testrun.STOP_AFTER_GAME]
    app._stop_running()
    assert (run_dir / _testrun.STOP_NOW).exists()
    thread = gui.threading.Thread
    thread.assert_called_once_with(target=app._stop_test_worker, args=(proc,), daemon=True)
    thread.return_value.start.assert_called_once()
    # Exercise the scheduled worker without a racing daemon or a polling sleep.
    app._stop_test_worker(proc)
    proc.wait.assert_called_once_with(timeout=82)
    killed.assert_not_called()
    assert app._stop_requested
    app._stop_btn.configure.assert_called_once_with(state="disabled")


def _a_test_run(folder, results, *, planned=(), **info):
    """A saved ``spindoctor test`` run with *results* ``(system, game, status, reason, more)``."""
    from spindoctor import gametest

    folder.mkdir(parents=True)
    gametest._save_run(folder, {"started": "2026-11-06T12:00:00", "finished": True, **info})
    rows = [{"System": system, "Game": game, "Status": status, "Reason": reason, **more}
            for system, game, status, reason, more in results]
    gametest._write_csv(folder / "results.csv", gametest.RESULT_FIELDS, rows)
    gametest._write_csv(folder / "plan.csv", gametest.PLAN_FIELDS, [
        *({"System": r["System"], "Game": r["Game"]} for r in rows), *({"System": "NES", "Game": g} for g in planned)])
    return folder


def test_test_games_shows_a_run_and_the_clean_up_notice(monkeypatch, tmp_path):
    from spindoctor import _testrun

    reason = "Pop-up window appeared: 'Error'"
    run_dir = _a_test_run(tmp_path / "runs" / "2026-11-06_120000", [
        ("NES", "Alpha", "PASS", "Opened and ran normally", {}),
        ("NES", "Bravo", "FAIL", reason, {"Screenshot": "screenshots/NES/Bravo.png", "Log": "logs/NES/Bravo.log",
                                         "Details": reason + "\nThe exit key didn't close it"}),
    ], planned=["Charlie"], finished=False)
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    monkeypatch.setattr(app, "_flash_validation", Mock())
    try:
        rows = [app._test_tree.item(i, "values") for i in app._test_tree.get_children()]
        assert [(r[0], r[2]) for r in rows] == [("Failed", "Bravo"), ("Passed", "Alpha")]
        assert "1 failed of 2, stopped after 2 of 3" in app._test_runs_combo.get()
        # The failed game is picked: its whole reason, what to try, and what else was seen.
        said = str(app._test_why.cget("text")).splitlines()
        assert said[1] == reason and said[2].startswith("What to try: ") and said[3] == "The exit key didn't close it"
        app._test_open_screenshot()
        app._test_open_log()
        app._test_open_report()
        said = [call.args[0] for call in app._flash_validation.call_args_list]
        for text, file in zip(said, ("screenshots/NES/Bravo.png", "logs/NES/Bravo.log", "report.html")):
            assert str(run_dir / file) in text
        assert "Setup" not in "".join(said)         # no folder set there is at fault
        assert app._test_notice.notice.winfo_manager() == ""
        with open(run_dir / "results.csv", "ab") as fh:
            fh.write(b"NES,Ch\xff\0\0\0")  # a power cut
        _testrun.set_active(run_dir, {"pid": 1})
        app._refresh_test_results()
        assert app._test_notice.notice.winfo_manager() == "pack"
        assert "A test on NES was cut off after 2 of 3 games" in app._test_notice.label.cget("text")
        assert len(app._test_tree.get_children()) == 2
        assert "1 damaged line left out" in app._test_runs_combo.get()
    finally:
        app.root.destroy()


def test_test_games_lists_every_past_run(monkeypatch, tmp_path):
    """Only the newest run could be looked at, continued, or tested again."""
    older = _a_test_run(tmp_path / "runs" / "2026-11-05_120000", [("SNES", "Delta", "PASS", "", {})],
                        planned=["Echo"], finished=False, started="2026-11-05T09:05:00")
    _a_test_run(tmp_path / "runs" / "2026-11-06_120000", [("NES", "Alpha", "PASS", "", {})])
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    app._run_cli = Mock()
    games = lambda: [app._test_tree.set(i, "game") for i in app._test_tree.get_children()]  # noqa: E731
    try:
        newest, before = app._test_runs_combo["values"]
        assert "NES, 1 game passed" in newest and "5 Nov" in before and "stopped after 1 of 2" in before
        assert games() == ["Alpha"] and not app._test_continue_btn.winfo_manager()
        app._test_runs_combo.current(1)
        app._test_runs_combo.event_generate("<<ComboboxSelected>>")
        assert games() == ["Delta"] and app._test_continue_btn.winfo_manager() == "pack"
        app._test_continue_btn.invoke()
        assert app._run_cli.call_args.args[1] == ["test", "--resume", "--run", older.name]
        # A look at the page again keeps the picked run, until a new one comes.
        app._refresh_test_results()
        assert games() == ["Delta"]
        _a_test_run(tmp_path / "runs" / "2026-11-07_120000", [("NES", "Foxtrot", "PASS", "", {})])
        app._refresh_test_results()
        assert games() == ["Foxtrot"]
    finally:
        app.root.destroy()


def test_past_runs_that_cannot_be_read_say_so(monkeypatch, tmp_path):
    from spindoctor import gametest

    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    monkeypatch.setattr(gametest, "list_runs", Mock(side_effect=OSError("the drive is away")))

    def run(work, on_done, on_error):
        try:
            found = work()
        except OSError as exc:
            on_error(exc)
        else:
            on_done(found)

    app._run_background = run
    try:
        app._refresh_test_results()
        assert "the drive is away" in app._test_table._empty.cget("text")
    finally:
        app.root.destroy()


def test_stop_after_this_game_shows_only_on_the_page_whose_games_run(monkeypatch, tmp_path):
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    monkeypatch.setattr(gui, "resolve_cli_command", lambda _binary: ["spindoctor"])
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: Mock(**{"poll.return_value": None}))
    monkeypatch.setattr(gui.threading, "Thread", Mock())
    shown = lambda: (app._test_stop_btn.winfo_manager(), app._gm_stop_btn.winfo_manager())  # noqa: E731
    try:
        for command, expected in (("test", ("pack", "")), ("generate-media record", ("", "pack"))):
            assert shown() == ("", "")
            app._run_cli("spindoctor", [*command.split(), "--apply"])
            assert shown() == expected
            app._on_proc_done(gui._DoneMarker(0, None, app._proc))
        assert shown() == ("", "")
    finally:
        app.root.destroy()


def test_last_page_is_saved_and_restored_by_name(monkeypatch, tmp_path):
    saved = []
    app, cfg = _test_page_app(monkeypatch, tmp_path, gui_last_active_page="Backup & Restore")
    monkeypatch.setattr(gui, "save_config", saved.append)
    try:
        assert app._tab_base_names[app._nb.index("current")] == "Backup & Restore"
        app._select_page("Test games")
        app._save_gui_state()
        assert saved and cfg.gui_last_active_page == "Test games"
        app._select_page("Migration")
        app._save_gui_state()
        assert cfg.gui_last_active_page == "Migration"
    finally:
        app.root.destroy()


# ─── Generate Media page (spindoctor generate-media) ─────────────────────────

class _BatchTable:
    """The Generate Media page's table and its tree, as the handlers use them."""

    def __init__(self):
        self.rows, self.tags, self.picked, self.empty = {}, {}, (), ""

    def fill(self, rows, tags=None):
        self.rows, self.tags = dict(rows), tags or {}
        self.picked = tuple(name for name in self.picked if name in self.rows)

    def set_empty(self, text):
        self.empty = text

    def selection(self):
        return self.picked

    def selection_set(self, name):
        self.picked = (name,)

    def see(self, _name):
        pass


def _genmedia_logic_app(monkeypatch, apply=False):
    """Generate Media handlers, without Tk traces or background workers."""
    app = _process_gui(monkeypatch)
    values = {"system": "NES", "all": False, "games": "", "details": False, "style": "chrome",
              "copy": True, "hidden": False, "redraw": False, "count": "5", "seconds": "35", "wait": "20", "settle": "40", "minutes": "30",
              "sound": True, "skip_stills": False, "crop": "Cut off black bars", "record_size": "640x480",
              "kind": "clip", "background": "blue", "press": "", "play": "", "keys_file": "", "font": "(heavy default)",
              "effect": "shadow", "glow_color": "#00ffe2", "preview_text": "",
              "background_choice": "Dark and light", "part_copy": True, "make": "wheels", "menu_what": "logo",
              "menu_from": "8", "menu_wide": False, "launch_picture": "", "launch_art": True, "launch_wheel": True,
              "again": False, "putin": False, "overwrite": False, "put_only": False}
    for name, value in values.items():
        setattr(app, "_gm_" + name + "_var", _Value(value))
    app._gm_color_vars = [_Value(c) for c in ("#ffffff", "#aacdf0", "#3c6ebe")]     # chrome's
    app._gm_font_paths = {}
    app._gm_table = app._gm_tree = _BatchTable()
    app._gm_batches, app._gm_last_put_in = {}, {}
    app._gm_notice = Mock()
    app._gm_show_resume = Mock()
    app._global_apply_var = _Value(apply)
    app._flash_validation = Mock()
    app._run_cli = Mock(return_value=True)
    app.messagebox = Mock()
    app._run_background = lambda work, done, _failed: done(work())
    resumed = "Carrying on the recording of NES started 2026-11-20 10:00: 3 game(s) left."
    monkeypatch.setattr(gui.subprocess, "run", Mock(return_value=SimpleNamespace(stdout=resumed)))
    return app


def _pick_batch(app, name):
    from spindoctor import genmedia

    app._gm_root().mkdir(parents=True, exist_ok=True)
    app._gm_batches = {s.name: genmedia.summarize_stage(s) for s in genmedia.list_stages(app._gm_root())}
    app._gm_tree.selection_set(name)


def _genmedia_args(app):
    (program, args), kwargs = app._run_cli.call_args
    assert program == "spindoctor" and args[0] == "generate-media" and kwargs == {"on_complete": app._gm_done}
    return args[1:]


def test_generate_media_draws_its_own_titles_again_only_when_asked(monkeypatch):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_wheel_pictures()
    assert "--redraw" not in _genmedia_args(app)
    app._gm_redraw_var.set(True)
    app._gm_wheel_pictures()
    assert _genmedia_args(app) == ["wheel-pictures", "--system", "NES", "--style", "chrome", "--redraw", "--apply"]


def test_generate_media_pictures_and_list(monkeypatch):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_list()
    assert _genmedia_args(app) == ["list", "--system", "NES"]  # never --apply
    app._gm_wheel_pictures()
    assert _genmedia_args(app) == ["wheel-pictures", "--system", "NES", "--style", "chrome", "--apply"]
    app._gm_all_var.set(True)
    app._gm_games_var.set("Alpha | Br*")
    app._gm_copy_var.set(False)
    app._gm_hidden_var.set(True)
    app._gm_details_var.set(True)
    app._global_apply_var.set(False)
    app._gm_wheel_pictures()
    assert _genmedia_args(app) == ["wheel-pictures", "--all", "--game", "Alpha", "--game", "Br*",
                                   "--style", "chrome", "--no-copy", "--show-hidden"]
    app._gm_list()
    assert _genmedia_args(app)[-1] == "--details"


def test_generate_media_puts_each_batch_in_when_asked(monkeypatch):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_putin_var.set(True)
    app._gm_wheel_pictures()
    assert _genmedia_args(app)[-2:] == ["--put-in", "--apply"]
    app._gm_placeholders()
    assert _genmedia_args(app)[-2:] == ["--put-in", "--apply"]
    app.messagebox.askyesno.return_value = True
    app._gm_record()
    assert _genmedia_args(app)[-3:] == ["--yes", "--put-in", "--apply"]
    app._gm_resume()
    assert _genmedia_args(app) == ["record", "--resume", "--yes", "--put-in", "--apply"]
    app._gm_menu_video()
    assert _genmedia_args(app) == ["menu-video", "--system", "NES", "--put-in", "--apply"]
    app._gm_put_in_all()
    assert _genmedia_args(app) == ["put-in", "--all", "--apply"]    # never for put-in itself
    app._global_apply_var.set(False)
    app._gm_wheel_pictures()
    assert "--put-in" not in _genmedia_args(app)                     # a dry run puts nothing in


def test_generate_media_menu_video_size_and_start(monkeypatch):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_menu_video()
    assert _genmedia_args(app) == ["menu-video", "--system", "NES", "--apply"]          # 640x480, as before
    app._gm_menu_wide_var.set(True)
    app._gm_menu_from_var.set("20")
    app._gm_menu_video()
    assert _genmedia_args(app) == ["menu-video", "--system", "NES", "--from", "20", "--size", "1280x720", "--apply"]
    app._run_cli.reset_mock()
    app._gm_menu_from_var.set("soon")
    app._gm_menu_video()
    app._run_cli.assert_not_called()


def test_generate_media_launch_screens(monkeypatch, tmp_path):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_launch_screens()
    assert _genmedia_args(app) == ["launch-screens", "--system", "NES", "--apply"]    # each game's own picture
    app._gm_launch_picture_var.set(str(tmp_path))
    app._gm_launch_art_var.set(False)
    app._gm_launch_wheel_var.set(False)
    app._gm_putin_var.set(True)
    app._gm_overwrite_var.set(True)
    app._gm_launch_screens()
    assert _genmedia_args(app) == ["launch-screens", "--system", "NES", "--picture", str(tmp_path), "--art", "none",
                                   "--no-wheel-screen", "--put-in", "--apply"]
    app.filedialog = Mock()
    app.filedialog.askopenfilename.return_value = "C:/Pictures/screen.png"
    app._gm_browse_launch_picture()
    assert app._gm_launch_picture_var.get() == str(Path("C:/Pictures/screen.png"))
    app.filedialog.askdirectory.return_value = ""
    app._gm_browse_launch_folder()                                   # canceled: kept
    assert app._gm_launch_picture_var.get() == str(Path("C:/Pictures/screen.png"))
    app._global_apply_var.set(False)
    app._gm_launch_screens()
    assert _genmedia_args(app)[-1] == "--no-wheel-screen"            # a dry run, never --put-in


def test_generate_media_replace_changes_only_what_put_in_does(monkeypatch):
    """Replacing drew titles over every real logo and recorded games that have
    a video, at one click with "Put in as soon as it's made"."""
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app.messagebox.askyesno.return_value = True
    app._gm_overwrite_var.set(True)
    app._gm_putin_var.set(True)
    for make in (app._gm_wheel_pictures, app._gm_record, app._gm_launch_screens, app._gm_placeholders):
        make()
        assert "--overwrite" not in _genmedia_args(app)
    app._gm_all_var.set(True)
    app._gm_menu_video()
    assert "--overwrite" not in _genmedia_args(app)
    app._global_apply_var.set(False)
    app._gm_put_in_all()
    assert _genmedia_args(app) == ["put-in", "--all", "--overwrite"]    # the dry run shows what it would replace


@pytest.mark.parametrize("make, option", [
    ("wheels", "--overwrite"), ("videos", "--overwrite"), ("screenshots", "--overwrite"), ("logo", "--overwrite"),
    ("menu video", "--overwrite"), ("launch", "--overwrite"), ("placeholders", "--redo")])
def test_generate_media_makes_again_what_is_there_only_when_asked(monkeypatch, make, option):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    records = make in ("videos", "screenshots")
    app._gm_make_var.set("menu" if make in ("logo", "menu video") else make)
    app._gm_menu_what_var.set("video" if make == "menu video" else "logo")
    app.messagebox.askyesno.return_value = True
    app._gm_make()
    assert option not in _genmedia_args(app)
    app._gm_again_var.set(True)
    app._gm_make()
    assert option in _genmedia_args(app)
    assert app.messagebox.askyesno.call_count == (2 if records else 0)      # it only waits in a batch
    if make == "placeholders":
        return      # one never replaces real media
    app._gm_putin_var.set(True)
    app.messagebox.askyesno.return_value = False
    calls = app._run_cli.call_count
    app._gm_make()
    assert app._run_cli.call_count == calls
    asked = app.messagebox.askyesno.call_args.args[1]
    assert ("replaces what the games have now" if records else "replace the ones there are now") in asked


def test_generate_media_put_in_says_how_many_files_it_replaces_and_asks(monkeypatch, tmp_path):
    from spindoctor import genmedia
    from spindoctor.config import Config

    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    games = ("Alpha", "Bravo", "Charlie")
    xml = cfg.databases_dir / "NES" / "NES.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text("<menu>" + "".join(f'<game name="{g}"/>' for g in games) + "</menu>", encoding="utf-8")
    video = cfg.media_dir / "NES" / "Video"
    video.mkdir(parents=True)
    for game in games[:2]:
        (video / f"{game}.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2 real")
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    for game in games:
        stage.add(stage.new_item("NES", game, game, "video", "recorded", game, ".mp4"), data=b"new")
    stage.save()

    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_overwrite_var.set(True)
    _pick_batch(app, stage.name)
    app.messagebox.askyesno.return_value = False
    for put_in in (app._gm_put_in, app._gm_put_in_all):
        put_in()
        assert "2 files" in app.messagebox.askyesno.call_args.args[1]
    assert f"with files from:\n\n{stage.name} (2)\n" in app.messagebox.askyesno.call_args.args[1]
    app._run_cli.assert_not_called()
    app.messagebox.askyesno.return_value = True
    app._gm_put_in()
    assert _genmedia_args(app) == ["put-in", stage.name, "--overwrite", "--apply"]
    for game in games[:2]:
        (video / f"{game}.mp4").unlink()
    app.messagebox.askyesno.reset_mock()
    app._gm_put_in_all()
    app.messagebox.askyesno.assert_not_called()     # it replaces nothing
    assert _genmedia_args(app) == ["put-in", "--all", "--overwrite", "--apply"]
    # Checked only while the files are counted: it isn't what was asked about.
    app._gm_overwrite_var.set(False)
    app._run_background = lambda work, done, _failed: (app._gm_overwrite_var.set(True), done(work()))
    app._gm_put_in()
    assert _genmedia_args(app) == ["put-in", stage.name, "--apply"]
    # Only some games: only they are counted, and only they go in.
    app._run_background = lambda work, done, _failed: done(work())
    for game in games[:2]:
        (video / f"{game}.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2 real")
    app._gm_put_only_var.set(True)
    calls = app._run_cli.call_count
    app._gm_put_in()                    # no game is named
    assert app._run_cli.call_count == calls and app._flash_validation.called
    app._gm_games_var.set("Bravo | Charlie")
    for put_in, batch in ((app._gm_put_in, stage.name), (app._gm_put_in_all, "--all")):
        put_in()
        assert "1 file" in app.messagebox.askyesno.call_args.args[1]
        assert _genmedia_args(app) == ["put-in", batch, "--game", "Bravo", "--game", "Charlie", "--overwrite",
                                       "--apply"]
    app._gm_put_only_var.set(False)
    # Not counted: nothing goes in unasked.
    app._run_background = lambda _work, _done, failed: failed(OSError("The drive isn't there"))
    app._report_action_error = Mock()
    calls = app._run_cli.call_count
    app._gm_put_in_all()
    assert app._run_cli.call_count == calls and app._report_action_error.called


def test_generate_media_names_at_most_ten_batches(monkeypatch):
    from spindoctor import genmedia

    found = {f"batch {n}": [Path("a.mp4")] for n in range(12)}
    monkeypatch.setattr(genmedia, "replaced_by_put_in", lambda *_args, **_kwargs: found)
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_overwrite_var.set(True)
    app._gm_put_in_all()
    asked = app.messagebox.askyesno.call_args.args[1]
    assert "12 files" in asked and "batch 9 (1)\nand 2 more\n" in asked and "batch 10" not in asked


def test_generate_media_asks_before_it_replaces_the_no_video_clip(monkeypatch, tmp_path):
    """HyperSpin's own clip was replaced unasked with the Replace box off."""
    from spindoctor import genmedia
    from spindoctor.config import Config

    cfg = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "No Video clip")
    stage.add(stage.new_item("Frontend", "No Video", "No video found", "video", "clip", "No Video", ".flv"), data=b"new")
    stage.save()
    app = _genmedia_logic_app(monkeypatch, apply=True)
    _pick_batch(app, stage.name)
    app._gm_putin_var.set(True)
    ways = ((app._gm_put_in, ["put-in", stage.name, "--apply"]),
            (app._gm_frontend, ["placeholders", "--no-video-clip", "--background", "blue", "--put-in", "--apply"]))
    for press, args in ways:        # there is none yet
        press()
        assert _genmedia_args(app) == args
    app.messagebox.askyesno.assert_not_called()
    clip = genmedia.no_video_clip(cfg)
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"my own")
    app._run_cli.reset_mock()
    app.messagebox.askyesno.return_value = False
    for press, _args in ways:
        press()
        assert "the No Video clip HyperSpin has now" in app.messagebox.askyesno.call_args.args[1]
    app._run_cli.assert_not_called()
    app.messagebox.askyesno.return_value = True
    for press, args in ways:
        press()
        assert _genmedia_args(app) == args
    asked = app.messagebox.askyesno.call_count
    app._gm_putin_var.set(False)    # it only waits in staging
    app._gm_frontend()
    assert app.messagebox.askyesno.call_count == asked


def test_generate_media_title_look_passes_only_what_differs_from_the_style(monkeypatch, tmp_path):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_wheel_pictures()
    assert _genmedia_args(app) == ["wheel-pictures", "--system", "NES", "--style", "chrome", "--apply"]
    # vfd with its own colors, its glow and glow color: nothing more than the style.
    app._gm_style_var.set("vfd")
    for var, c in zip(app._gm_color_vars, ("#d6fffa", "#4cecde", "#009caa")):
        var.set(c)
    app._gm_effect_var.set("glow")
    app._gm_glow_color_var.set("#00ffe2")
    app._gm_wheel_pictures()
    assert _genmedia_args(app)[-3:] == ["--style", "vfd", "--apply"]
    # Own colors, another glow color, a font from the list.
    app._gm_color_vars[0].set("#FF0000")
    app._gm_glow_color_var.set("#00ff00")
    app._gm_font_paths = {"Bebas Neue": tmp_path / "BebasNeue.ttf"}
    app._gm_font_var.set("Bebas Neue")
    app._gm_wheel_pictures()
    assert _genmedia_args(app) == ["wheel-pictures", "--system", "NES", "--style", "vfd",
                                   "--font", str(tmp_path / "BebasNeue.ttf"),
                                   "--colors", "#ff0000,#4cecde,#009caa", "--glow-color", "#00ff00", "--apply"]
    # Flat instead of the glow: the glow color no longer matters.
    app._gm_effect_var.set("flat")
    app._gm_wheel_pictures()
    assert _genmedia_args(app)[-3:] == ["--effect", "flat", "--apply"] and "--glow-color" not in _genmedia_args(app)
    # The wheel's own Main Menu logo.
    app._gm_make_var.set("menu")
    app._gm_style_var.set("chrome")
    for var, c in zip(app._gm_color_vars, ("#ffffff", "#aacdf0", "#3c6ebe")):
        var.set(c)
    app._gm_effect_var.set("shadow")
    app._gm_font_var.set("(heavy default)")
    app._gm_wheel_pictures()
    # Designing the logo draws it again over one drawn before.
    # It never copies an old picture with a similar name instead.
    assert app._gm_copy_var.get()
    assert _genmedia_args(app) == ["wheel-pictures", "--system", "Main Menu", "--game", "NES",
                                   "--style", "chrome", "--redraw", "--no-copy", "--apply"]
    app._gm_all_var.set(True)           # every wheel's logo, and not the picked one's alone
    app._gm_wheel_pictures()
    assert _genmedia_args(app) == ["wheel-pictures", "--system", "Main Menu",
                                   "--style", "chrome", "--redraw", "--no-copy", "--apply"]
    app._gm_color_vars[1].set("not a color")
    calls = app._run_cli.call_count
    app._gm_wheel_pictures()
    assert app._run_cli.call_count == calls and app._flash_validation.called


def test_generate_media_follows_verbose_output(monkeypatch):
    """A preview of more than 20 files named none of them, whatever the View menu said."""
    app = _genmedia_logic_app(monkeypatch)
    app._global_verbose_var = _Value(True)
    app._gm_put_in_all()
    assert _genmedia_args(app) == ["put-in", "--all", "--verbose"]
    app._gm_list()
    assert _genmedia_args(app) == ["list", "--system", "NES"]       # has no such option


def test_look_at_it_makes_the_page_a_cut_off_run_did_not(monkeypatch, tmp_path):
    from spindoctor import genmedia

    app = _genmedia_logic_app(monkeypatch)
    stage = genmedia.Stage.create(tmp_path, "recordings")
    stage.add(stage.new_item("NES", "Alpha", "Alpha Force", "video", "recorded", "Alpha", ".mp4"), data=b"video")
    stage.save()
    app._gm_root = lambda: tmp_path
    _pick_batch(app, stage.name)
    opened = []
    app._open_path = lambda path, **_kw: opened.append(path)
    app._gm_review()
    app._gm_open_folder()
    assert opened == [stage.folder / "review.html", stage.folder]
    assert "Alpha Force" in opened[0].read_text(encoding="utf-8")


def test_generate_media_refuses_a_number_that_is_none(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_seconds_var.set("3²")
    assert app._gm_record_args() is None
    app._flash_validation.assert_called_once_with("Seconds each must be a whole number from 5 to 600.")


def test_generate_media_follows_the_picked_system_and_an_undo_in_history(monkeypatch, tmp_path):
    from spindoctor import genmedia

    app, cfg = _test_page_app(monkeypatch, tmp_path, output_dir=str(tmp_path / "out"))
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "pictures")
    stage.add(stage.new_item("NES", "Alpha", "Alpha", "wheel", "drawn", "Alpha", ".png"), data=b"x")
    stage.data["put_in"] = "2026-01-01T00:00:00"
    stage.save()
    try:
        app.root.update()       # start-up's own page change would undo the next one
        app._select_page("Generate Media")
        app.root.update()
        shown = lambda: [app._gm_tree.set(name, "state") for name in app._gm_tree.selection()]  # noqa: E731
        assert shown() == ["put in"]
        stage.mark_undone("")
        stage.save()
        app._select_page("Migration")
        app.root.update()
        app._select_page("Generate Media")
        app.root.update()
        assert shown() == ["waiting"]
        # The logo preview kept the name of the wheel picked before.
        app._gm_make_var.set("menu")
        app._gm_kind_picked()
        drawn = []
        app._gm_preview = lambda: drawn.append(app._gm_system_var.get())
        app.root.after = lambda _ms, run: run()
        app._current_system_var.set("SNES")
        app._push_current_system()
        assert drawn == ["SNES"]
    finally:
        app.root.destroy()


def test_generate_media_color_dialog_is_tks_own():
    """No tkinter.colorchooser: it isn't in every Tk build SpinDoctor runs with, and clicks did nothing."""
    calls = []

    class Root:
        class tk:
            @staticmethod
            def call(*args):
                calls.append(args)
                return "#123456"

        def __str__(self):
            return "."

    app = gui._SpinDoctorGUI.__new__(gui._SpinDoctorGUI)
    app.root = Root()
    app.tk = __import__("tkinter")
    assert app._gm_ask_color("#ffffff", "Top letter color") == "#123456"
    assert calls == [("tk_chooseColor", "-initialcolor", "#ffffff", "-title", "Top letter color", "-parent", ".")]
    Root.tk.call = staticmethod(lambda *args: "")
    assert app._gm_ask_color("#ffffff", "Glow color") == ""          # canceled


def test_generate_media_title_designer_previews_and_lists_fonts(monkeypatch, tmp_path):
    from spindoctor import titleart

    if not titleart.pillow_available():
        pytest.skip("previews need Pillow")
    monkeypatch.setattr(titleart, "installed_fonts", lambda: {"Some Font": tmp_path / "some.ttf"})
    app, _cfg = _test_page_app(monkeypatch, tmp_path, output_dir=str(tmp_path / "out"))
    try:
        app._select_page("Generate Media")
        # The background choice says what it is with help text off; its note, when on, has a line of its own
        # (beside other widgets in a row, a wrapping help label got no width and never showed).
        labels = {str(w.cget("text")): w for w in _widgets(app._gm_preview_label.master)
                  if w.winfo_class() == "TLabel"}
        assert "Background (preview only)" in labels
        note = next(text for text in labels if text.startswith("The background is only for the preview"))
        assert labels[note].master.master is app._gm_preview_label.master
        app._gm_style_var.set("neon")
        app._gm_style_picked()
        assert app._gm_effect_var.get() == "glow"
        assert app._gm_color_vars[1].get() == titleart.color_text(titleart.STYLES["neon"][1])
        assert str(app._gm_glow_button.cget("state")) == "normal"
        # A color button opens the color dialog, and what is picked shows on the button and in the preview.
        monkeypatch.setattr(app, "_gm_ask_color", lambda current, title: "#ff0000")
        app._gm_color_buttons[0].invoke()
        assert app._gm_color_vars[0].get() == "#ff0000" and app._gm_color_buttons[0].cget("bg") == "#ff0000"
        app._gm_effect_var.set("flat")
        app._gm_paint_color_buttons()
        assert str(app._gm_glow_button.cget("state")) == "disabled"
        app._gm_preview_text_var.set("Handheld Electronic")
        for background in app._GM_BACKGROUNDS:
            app._gm_background_choice_var.set(background)
            app._gm_preview()
            assert str(app._gm_preview_label.cget("image")) and app._gm_preview_image.width() == 400
        assert "A batch gives all its titles the same letter size" in app._gm_preview_label.cget("text")
        app._gm_load_fonts()
        assert tuple(app._gm_font_box.cget("values")) == ("(heavy default)", "Some Font")
        app._gm_color_vars[0].set("nope")
        app._gm_preview()
        assert "isn't a color" in str(app._gm_preview_label.cget("text"))
    finally:
        app.root.destroy()


def test_a_new_system_is_added_in_a_window_that_says_what_is_next(monkeypatch, tmp_path):
    app, _cfg = _test_page_app(monkeypatch, tmp_path)
    try:
        ran = []
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, on_complete=None: (
            ran.append(list(args)), on_complete(0)) and True)
        app._select_page("Systems")
        next(b for b in _buttons(app.root) if str(b.cget("text")) == "New system…").invoke()
        app.root.update()
        win = app._new_system_win
        add = next(b for b in _buttons(win) if str(b.cget("text")) == "Add system")
        note = app._new_system_note
        add.invoke()
        assert ran == [] and "Type a system name" in str(note.cget("text"))

        app._systems_name_var.set("Sega Saturn")
        add.invoke()
        assert ran == [["add-system", "Sega Saturn"]]
        assert "nothing was added" in str(note.cget("text"))
        app._global_apply_var.set(True)
        app._systems_game_media_var.set(False)
        add.invoke()
        assert ran[-1] == ["add-system", "Sega Saturn", "--no-game-media", "--apply"]
        # A ROM system can't start its games before these.
        text = str(note.cget("text"))
        assert text.index("Put its ROMs in") < text.index("New ROMs") < text.index("Update RocketLauncher INIs")
        assert any(str(b.cget("text")) == "Open Metadata & Media" and b.winfo_manager() for b in _buttons(win))

        app._new_system_pc_var.set(True)
        app._add_pc_overwrite_var.set(True)
        app._systems_game_media_var.set(True)
        app._systems_sys_media_var.set(False)
        app._systems_name_var.set("PC Classics")
        add.invoke()
        # The title review asks on stdin, which a window hasn't got.
        assert ran[-1] == ["add-pc-system", "PC Classics", "--no-system-media", "--no-interactive",
                           "--overwrite-pclauncher", "--apply"]
        assert "Scan for new and missing games" in str(note.cget("text"))
    finally:
        app.root.destroy()


def _widgets(widget):
    """Every widget under *widget*."""
    for child in widget.winfo_children():
        yield child
        yield from _widgets(child)


def _buttons(widget):
    """Every button under *widget*."""
    return (child for child in _widgets(widget) if child.winfo_class() in ("TButton", "Button"))


@pytest.mark.parametrize("apply", [False, True])
def test_every_generate_media_button_runs_without_an_error(monkeypatch, tmp_path, apply):
    """Press each button on the page, as a click does, with Apply off and on: none may fail."""
    from spindoctor import genmedia, titleart

    monkeypatch.setattr(titleart, "installed_fonts", lambda: {})
    app, cfg = _test_page_app(monkeypatch, tmp_path, output_dir=str(tmp_path / "out"))
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    stage.add(stage.new_item("NES", "Alpha", "Alpha", "video", "recorded", "Alpha", ".mp4"), data=b"x")
    stage.save()
    errors = []
    try:
        app.root.update()       # start-up's own page change would undo the next one
        app.root.report_callback_exception = lambda *exc: errors.append(exc)
        app._select_page("Generate Media")
        app._global_apply_var.set(apply)
        app._gm_system_var.set("NES")
        ran = []
        monkeypatch.setattr(app, "_run_cli", lambda program, args, **kw: ran.append(args) or True)
        monkeypatch.setattr(app, "_gm_ask_color", lambda current, title: "#00ff00")
        monkeypatch.setattr(app, "_open_path", lambda *a, **kw: None)
        app.messagebox = Mock()
        app.messagebox.askyesno.return_value = True
        app._flash_validation = Mock()
        keys = tmp_path / "keys.txt"
        keys.write_text("bmsoccer --press 2:B\n", encoding="utf-8")
        app.filedialog = Mock()                          # Browse… would open a real file dialog
        app.filedialog.askopenfilename.return_value = str(keys)
        app.filedialog.askdirectory.return_value = str(tmp_path)
        monkeypatch.setattr(app, "_cli_preview", lambda args: "3 file(s) would be deleted.")
        pressed = 0
        page = app._gm_make_row.master.master           # the page with its three boxes
        for button in _buttons(page):
            if str(button.cget("state")) == "disabled" or button is app._gm_make_btn:
                continue
            button.invoke()
            app.root.update()
            pressed += 1
        for kind, what in (*((kind, "logo") for kind, _text in gui._GM_KINDS), ("menu", "video")):
            app._gm_make_var.set(kind)
            app._gm_menu_what_var.set(what)
            app._gm_kind_picked()
            app._gm_make_btn.invoke()
        for _label, undo in app._gm_undo_items():
            undo()
        assert pressed >= 15 and not errors, errors
        sent = {args[1] for args in ran if args[0] == "generate-media"}
        assert sent == {"list", "wheel-pictures", "record", "menu-video", "launch-screens", "placeholders", "remove",
                        "put-in", "undo", "delete"}
        assert app._gm_keys_file_var.get() == str(keys)
        assert any("--keys-file" in args for args in ran if args[:2] == ["generate-media", "record"])
    finally:
        app.root.destroy()


def test_generate_media_needs_a_system(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_system_var.set("")
    for action in (app._gm_list, app._gm_wheel_pictures, app._gm_record, app._gm_placeholders, app._gm_remove):
        action()
    app._gm_all_var.set(True)
    app._gm_record()  # one wheel at a time
    assert app._flash_validation.call_count == 6
    app._run_cli.assert_not_called()


def test_generate_media_recording_asks_first_and_stops_like_a_test_run(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_record()
    assert _genmedia_args(app) == ["record", "--system", "NES", "--count", "5", "--seconds", "35",
                                   "--wait", "20", "--settle", "40", "--minutes", "30", "--crop", "auto"]
    app.messagebox.askyesno.assert_not_called()
    app._global_apply_var.set(True)
    app.messagebox.askyesno.return_value = False
    calls = app._run_cli.call_count
    app._gm_record()
    app._gm_resume()
    assert app._run_cli.call_count == calls
    app.messagebox.askyesno.return_value = True
    app._gm_sound_var.set(False)
    app._gm_record()
    assert _genmedia_args(app)[-5:] == ["--no-sound", "--crop", "auto", "--yes", "--apply"]
    # Screenshots take no seconds, no sound, and no "skip what has a screenshot".
    app._gm_make_var.set("screenshots")
    app._gm_skip_stills_var.set(True)
    app._gm_crop_var.set("Middle 4:3 part")
    app._gm_record()
    assert _genmedia_args(app) == ["record", "--system", "NES", "--count", "5", "--wait", "20", "--settle", "40",
                                   "--minutes", "30", "--screenshots", "--crop", "4:3", "--yes", "--apply"]
    app._gm_refresh_stages = Mock()
    app._gm_done(0)
    app._gm_refresh_stages.assert_called_once()
    app._gm_resume()
    assert _genmedia_args(app) == ["record", "--resume", "--yes", "--apply"]


def test_generate_media_recording_can_launch_later_disks_too(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_record()
    assert "--no-copy" not in _genmedia_args(app)
    app._gm_part_copy_var.set(False)
    app._gm_record()
    assert "--no-copy" in _genmedia_args(app)


def test_generate_media_recording_size(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_record()
    assert "--size" not in _genmedia_args(app)          # 640x480, as before
    app._gm_record_size_var.set("1280x720")
    app._gm_record()
    assert _genmedia_args(app)[-4:] == ["--crop", "auto", "--size", "1280x720"]


def test_generate_media_recording_passes_keys_for_games_that_wait_to_be_played(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_press_var.set(" 2:5, 3:1 ")
    app._gm_play_var.set("  Up Down A  ")
    app._gm_record()
    args = _genmedia_args(app)
    assert args[-8:] == ["--press", "2:5", "--press", "3:1", "--play", "Up Down A", "--crop", "auto"]


def test_generate_media_recording_passes_the_games_own_keys_file(monkeypatch, tmp_path):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_keys_file_var.set(str(tmp_path / "missing.txt"))
    app._gm_record()
    app._flash_validation.assert_called_once()
    app._run_cli.assert_not_called()
    keys = tmp_path / "handheld keys.txt"
    keys.write_text("bmsoccer --press 2:B --press 3:B\n", encoding="utf-8")
    app._gm_keys_file_var.set(f' "{keys}" ')
    app._gm_record()
    assert _genmedia_args(app)[-4:] == ["--keys-file", str(keys), "--crop", "auto"]


@pytest.mark.parametrize("name, bad", [("count", "0"), ("seconds", "4"), ("wait", "x"), ("settle", "601"),
                                       ("minutes", "-1")])
def test_generate_media_recording_numbers_are_checked(monkeypatch, name, bad):
    app = _genmedia_logic_app(monkeypatch)
    getattr(app, f"_gm_{name}_var").set(bad)
    app._gm_record()
    app._flash_validation.assert_called_once()
    app._run_cli.assert_not_called()


def test_generate_media_placeholders(monkeypatch):
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_kind_var.set("picture")
    app._gm_background_var.set("snow")
    app._gm_placeholders()
    assert _genmedia_args(app) == ["placeholders", "--system", "NES", "--kind", "picture",
                                   "--background", "snow", "--apply"]
    app._gm_frontend()
    assert _genmedia_args(app) == ["placeholders", "--no-video-clip", "--background", "snow", "--apply"]
    app._gm_undo()
    assert _genmedia_args(app) == ["undo", "--apply"]


@pytest.mark.parametrize("kind, what, args", [
    ("", "clips", ["remove", "--system", "NES"]),
    ("drawn", "wheel pictures SpinDoctor drew", ["remove", "--system", "NES", "--kind", "drawn"])])
def test_generate_media_remove_counts_and_asks(monkeypatch, kind, what, args):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_remove(kind)
    assert _genmedia_args(app) == args                  # a preview asks nothing
    app.messagebox.askyesno.assert_not_called()
    app._global_apply_var.set(True)
    app._cli_preview = Mock(return_value="NES: 12 in C:\\x\n[DRY RUN] 12 file(s) would be deleted. Re-run")
    app.messagebox.askyesno.return_value = False
    app._run_cli.reset_mock()
    app._gm_remove(kind)
    app._run_cli.assert_not_called()
    app._cli_preview.assert_called_once_with(["generate-media"] + args)
    asked = app.messagebox.askyesno.call_args.args[1]
    assert asked.startswith("Delete 12 ") and what in asked and "from NES" in asked
    app.messagebox.askyesno.return_value = True
    app._gm_remove(kind)
    assert _genmedia_args(app) == args + ["--apply"]
    # Without a count nothing is deleted unasked.
    app._cli_preview = Mock(return_value="No placeholders to remove.")
    app.messagebox.askyesno.reset_mock()
    app._gm_remove(kind)
    app.messagebox.askyesno.assert_not_called()
    assert _genmedia_args(app) == args


def test_generate_media_undoes_only_the_games_named(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    app._gm_undo_games()            # no game names
    app._gm_games_var.set("Bug Out | Mad*")
    app._gm_all_var.set(True)
    app._gm_undo_games()            # not one system
    assert app._flash_validation.call_count == 2
    app._run_cli.assert_not_called()
    app._gm_all_var.set(False)
    app._gm_undo_games()
    assert _genmedia_args(app) == ["undo", "--system", "NES", "--game", "Bug Out", "--game", "Mad*"]
    app._global_apply_var.set(True)
    app._gm_undo_games()
    assert _genmedia_args(app)[-1] == "--apply"


def test_generate_media_batches_waiting_come_first(monkeypatch, tmp_path):
    from spindoctor import genmedia
    from spindoctor.config import Config

    cfg = Config(output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._gm_refresh_stages()
    assert app._gm_tree.selection() == () and "Nothing is made yet" in app._gm_table.empty
    app._gm_put_in()
    app._flash_validation.assert_called_once()
    root = genmedia.stage_root(cfg)
    for what, put_in in (("wheel pictures", ""), ("placeholders", "2026-11-22T12:00:00")):
        stage = genmedia.Stage.create(root, what)
        stage.add(stage.new_item("NES", "Alpha", "Alpha", "wheel", "drawn", "Alpha", ".png"), data=b"x")
        stage.data["put_in"] = put_in
        stage.save()
    app._gm_refresh_stages()
    shown = list(app._gm_table.rows)
    assert [(row[1], row[2], row[3], row[4]) for row in app._gm_table.rows.values()] == [
        ("Wheel pictures", "NES", 1, "waiting"), ("Placeholders", "NES", 1, "put in")]
    assert [app._gm_table.tags[name] for name in shown] == ["", "dim"]
    app._gm_put_in()
    assert _genmedia_args(app) == ["put-in", shown[0], "--apply"]
    app._gm_put_in_all()
    assert _genmedia_args(app) == ["put-in", "--all", "--apply"]
    app._gm_tree.selection_set(shown[1])
    app._open_path = Mock()
    app._gm_review()
    assert app._open_path.call_args.args[0] == root / shown[1] / "review.html"
    # A folder that can't be read says so instead of looking empty.
    app._run_background = lambda _work, _done, failed: failed(OSError("The drive isn't there"))
    app._gm_refresh_stages()
    assert not app._gm_table.rows and "The drive isn't there" in app._gm_table.empty


def test_generate_media_delete_batch_says_what_it_deletes(monkeypatch, tmp_path):
    from spindoctor import genmedia
    from spindoctor.config import Config

    cfg = Config(output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    stage = genmedia.Stage.create(genmedia.stage_root(cfg), "recordings")
    for game in ("Alpha", "Bravo", "Charlie"):
        stage.add(stage.new_item("NES", game, game, "video", "recorded", game, ".mp4"), data=b"x")
    stage.data["put_in_files"] = {"m": [stage.items[0].file]}
    stage.save()
    app = _genmedia_logic_app(monkeypatch)
    app._gm_delete()
    assert app._flash_validation.called                 # nothing is picked
    app._gm_refresh_stages()
    app._gm_delete()
    assert _genmedia_args(app) == ["delete", stage.name]        # a preview asks nothing
    app.messagebox.askyesno.assert_not_called()
    app._global_apply_var.set(True)
    app.messagebox.askyesno.return_value = False
    app._run_cli.reset_mock()
    app._gm_delete()
    app._run_cli.assert_not_called()
    asked = app.messagebox.askyesno.call_args.args[1]
    assert "3 files" in asked and "Recordings, NES" in asked and "2 of them are not in HyperSpin yet" in asked
    assert "What was put in from it stays" in asked
    app.messagebox.askyesno.return_value = True
    app._gm_delete()
    assert _genmedia_args(app) == ["delete", stage.name, "--apply"]


def test_generate_media_undo_says_what_it_takes_out(monkeypatch):
    app = _genmedia_logic_app(monkeypatch)
    assert [text for text, _do in app._gm_undo_items()] == [
        "Show the last put-in", "Show only the games named in step 1"]
    app._global_apply_var.set(True)
    app._gm_last_put_in = {"files": 31, "when": "2020-06-03 14:39", "batch": "x"}
    app._gm_games_var.set("Alpha | Bravo")
    assert [text for text, _do in app._gm_undo_items()] == [
        "Take out the last put-in (31 files, 3 Jun 2020 14:39)", "Take out only Alpha and Bravo"]


def test_generate_media_keeps_the_batch_you_look_at(monkeypatch, tmp_path):
    """After a preview of an older batch the list went back to the newest, so
    Put in acted on that one."""
    from spindoctor import genmedia
    from spindoctor.config import Config

    cfg = Config(output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    app = _genmedia_logic_app(monkeypatch)

    def make(name):
        stage = genmedia.Stage(genmedia.stage_root(cfg) / name, {"what": "x", "put_in": ""})
        stage.add(stage.new_item("NES", "Alpha", "Alpha", "wheel", "drawn", "Alpha", ".png"), data=b"x")
        stage.save()
        return stage

    old, _new = make("2026-11-20 old"), make("2026-11-21 new")
    app._gm_refresh_stages()
    app._gm_tree.selection_set(old.name)
    app._gm_put_in()
    app._gm_done(0)                                     # the preview ended
    assert app._gm_tree.selection() == (old.name,)
    app._global_apply_var.set(True)
    app._gm_put_in()
    assert _genmedia_args(app) == ["put-in", old.name, "--apply"]
    old.data["put_in"] = "2026-11-22T12:00:00"
    old.save()
    app._gm_done(0)                                     # it is in: on to the newest waiting
    assert app._gm_tree.selection() == ("2026-11-21 new",)
    make("2026-11-23 just made")
    app._gm_done(0)
    assert app._gm_tree.selection() == ("2026-11-23 just made",)


@pytest.mark.parametrize("said, asks, sent", [
    ("Carrying on the recording of Sega Naomi started 2026-11-20 10:00: 3 game(s) left.  C:\\runs\\a\n",
     "Sega Naomi started 2026-11-20 10:00: 3 game(s) left", ["record", "--resume", "--yes", "--apply"]),
    ("Carrying on the recording of NES started 2026-11-20 10:00: 0 game(s) left.  C:\\runs\\a\n",
     "", ["record", "--resume", "--apply"]),
    ("There's no unfinished recording to carry on.\n", "", ["record", "--resume", "--apply"]),
])
def test_generate_media_carry_on_says_which_recording(monkeypatch, said, asks, sent):
    """The question didn't say which wheel's games would open."""
    app = _genmedia_logic_app(monkeypatch, apply=True)
    ran = Mock(return_value=SimpleNamespace(stdout=said))
    monkeypatch.setattr(gui.subprocess, "run", ran)
    app.messagebox.askyesno.return_value = False
    app._gm_resume()
    assert ran.call_args.args[0][-3:] == ["generate-media", "record", "--resume"]     # only a preview
    assert app.messagebox.askyesno.called == bool(asks) != app._run_cli.called
    if asks:
        assert asks in app.messagebox.askyesno.call_args.args[1]
        app.messagebox.askyesno.return_value = True
        app._gm_resume()
    assert _genmedia_args(app) == sent


def test_generate_media_shows_only_the_picked_kinds_options(monkeypatch, tmp_path):
    app, _cfg = _test_page_app(monkeypatch, tmp_path, output_dir=str(tmp_path / "out"))
    shown = lambda: {name for name, box in app._gm_kind_boxes.items() if box.winfo_manager()}  # noqa: E731
    try:
        app._select_page("Generate Media")
        for kind, what, boxes, show, make in (
                ("wheels", "logo", {"design", "more wheels"}, "Show wheel pictures", "Make wheel pictures"),
                ("videos", "logo", {"record", "more record"}, "Show games to record", "Record videos…"),
                ("screenshots", "logo", {"record", "more record"}, "Show games to open", "Take screenshots…"),
                ("menu", "logo", {"menu", "design"}, "Show Main Menu logo", "Make Main Menu logo"),
                ("menu", "video", {"menu", "video"}, "Show Main Menu video clips", "Make Main Menu video"),
                ("launch", "logo", {"launch"}, "Show launch screens", "Make launch screens"),
                ("placeholders", "logo", {"placeholders", "more placeholders"}, "Show placeholders",
                 "Make placeholders")):
            app._gm_again_var.set(True)
            app._gm_make_var.set(kind)
            app._gm_menu_what_var.set(what)
            app._gm_kind_picked()
            assert shown() == boxes, kind
            assert bool(app._gm_more.frame.winfo_manager()) == any(name.startswith("more") for name in boxes)
            assert bool(app._gm_video_only.winfo_manager()) == (kind == "videos")
            assert app._gm_make_btn.cget("text") == show
            app._global_apply_var.set(True)
            assert app._gm_make_btn.cget("text") == make
            app._global_apply_var.set(False)
            # It was about the kind shown before; the logo and the video are one kind.
            assert app._gm_again_var.get() == (kind == "wheels" or what == "video"), kind
        assert app._gm_put_btn.cget("text") == "Show what goes in"
        assert app._gm_put_all_btn.cget("text") == "Show all waiting"
        app._global_apply_var.set(True)
        assert app._gm_put_btn.cget("text") == "Put in"
        assert app._gm_put_all_btn.cget("text") == "Put in all waiting"
    finally:
        app.root.destroy()


def test_generate_media_remembers_the_title_design_and_recording_settings(monkeypatch, tmp_path):
    font = tmp_path / "some.ttf"
    font.write_bytes(b"x")
    saved = []
    monkeypatch.setattr(gui, "save_config", lambda cfg: saved.append(cfg))
    app, cfg = _test_page_app(
        monkeypatch, tmp_path, output_dir=str(tmp_path / "out"),
        gui_gm_title_design={"style": "neon", "font": "Some Font", "font_file": str(font), "effect": "flat",
                             "top": "#ff0000", "middle": "nope", "glow": 5},
        gui_gm_recording={"count": "12", "seconds": "9999", "wait": 30, "sound": "no", "part_copy": "perhaps",
                          "crop": "4:3", "size": "1x1", "press": "3:Enter"})
    try:
        from spindoctor import titleart

        assert (app._gm_style_var.get(), app._gm_font_var.get(), app._gm_effect_var.get()) == (
            "neon", "Some Font", "flat")
        # What isn't valid is left at the style's own color, or the default.
        assert [var.get() for var in app._gm_color_vars] == [
            "#ff0000", *(titleart.color_text(c) for c in titleart.STYLES["neon"][1:])]
        app._gm_system_var.set("NES")
        app._gm_make_var.set("videos")
        assert app._gm_record_args() == ["record", "--system", "NES", "--count", "12", "--seconds", "35", "--wait", "20",
                                         "--settle", "40", "--minutes", "30", "--no-sound", "--press", "3:Enter",
                                         "--crop", "4:3"]
        assert app._gm_look_args() == ["--style", "neon", "--font", str(font), "--colors",
                                       ",".join(var.get() for var in app._gm_color_vars), "--effect", "flat"]
        app._gm_save_settings()
        assert not saved                                    # nothing changed
        app._gm_seconds_var.set("60")
        app._gm_crop_var.set("Everything")
        app._save_gui_state()                               # closed before the short wait was over
        assert cfg.gui_gm_recording["seconds"] == "60" and cfg.gui_gm_recording["crop"] == "full"
        assert cfg.gui_gm_recording["count"] == "12" and cfg.gui_gm_title_design["middle"] == "nope"
        app._gm_font_var.set("(heavy default)")
        app._gm_save_settings()
        assert cfg.gui_gm_title_design["font"] == cfg.gui_gm_title_design["font_file"] == ""
        assert cfg.gui_gm_title_design["style"] == "neon"
    finally:
        app.root.destroy()


def test_generate_media_offers_continue_and_clean_up_only_when_there_is_something(monkeypatch, tmp_path):
    from spindoctor import gamecapture, gametest

    app, _cfg = _test_page_app(monkeypatch, tmp_path, output_dir=str(tmp_path / "out"))
    run = {"systems": ["NES"], "tested": 2, "planned": 5}
    found, cut_off = [], [""]
    monkeypatch.setattr(gamecapture, "unfinished_run", lambda _cfg: found[0] if found else None)
    monkeypatch.setattr(gametest, "summarize_run", lambda *_a: dict(run))
    app._cut_off_text = lambda: cut_off[0]
    seen = lambda: (bool(app._gm_resume_row.winfo_manager()), bool(app._gm_notice.notice.winfo_manager()))  # noqa: E731
    try:
        app._gm_make_var.set("videos")
        app._gm_kind_picked()
        app._gm_refresh_stages()
        assert seen() == (False, False)
        found.append((tmp_path, {}))
        cut_off[0] = "A recording was cut off."
        app._gm_refresh_stages()
        assert seen() == (True, True)
        assert app._gm_resume_label.cget("text") == "NES: 2 of 5 games done"
        app._gm_make_var.set("launch")      # it isn't about recording
        app._gm_kind_picked()
        assert seen() == (False, True)
        app._gm_make_var.set("screenshots")
        app._gm_kind_picked()
        run["tested"] = 5                   # every game had its turn
        app._gm_refresh_stages()
        assert seen() == (False, True)
    finally:
        app.root.destroy()


def test_generate_media_offers_the_last_game_and_does_not_fill_it_in(monkeypatch, tmp_path):
    app, _cfg = _test_page_app(monkeypatch, tmp_path, output_dir=str(tmp_path / "out"))
    try:
        app._load_games_for_system = lambda system: ["Alpha", "Bravo"] if system == "NES" else []
        app._last_game = lambda system: "Bravo" if system == "NES" else ""
        app._gm_system_var.set("NES")
        app._gm_games_var.set("Al*")
        app._gm_system_changed()
        assert app._gm_games_var.get() == "Al*"         # no game means every game, and a pattern stays
        assert app._gm_games_combo.cget("values") == ("Alpha", "Bravo")
        button = app._last_game_buttons["_gm_games_combo"][0]
        assert button.winfo_manager() and button.cget("text") == "Use Bravo"
        button.invoke()
        assert app._gm_games_var.get() == "Bravo" and not button.winfo_manager()
    finally:
        app.root.destroy()


def test_generate_media_read_only_forms():
    assert gui._is_read_only_invocation(("generate-media", "list", "--all"))
    assert gui._is_read_only_invocation(("generate-media", "stages"))
    for command in ("wheel-pictures", "record", "placeholders", "remove", "put-in", "undo", "delete"):
        assert not gui._is_read_only_invocation(("generate-media", command))


def test_test_command_read_only_forms():
    assert gui._is_read_only_invocation(("test", "--list-runs"))
    assert not gui._is_read_only_invocation(("test", "--system", "NES"))
    assert not gui._is_read_only_invocation(("test", "--recover"))


def test_sidebar_navigation_is_reachable_in_a_small_window(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("960x540")
        app.root.update()
        canvas = app._nav_canvas
        assert canvas.yview()[1] < 1
        app._select_page("Console")
        app.root.update()
        button = app._nav_buttons["Console"]
        assert button.winfo_rooty() >= canvas.winfo_rooty()
        assert button.winfo_rooty() + button.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()
        assert app._apply_toggle_btn.winfo_ismapped()
    finally:
        app.root.destroy()


def test_page_scrolling_preserves_other_global_wheel_bindings(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update()
        container = app._nb.nametowidget(app._nb.tabs()[0])
        canvas = next(w for w in container.winfo_children() if w.winfo_class() == "Canvas")
        app.root.bind_all("<MouseWheel>", lambda _e: None)
        binding = app.root.bind_all("<MouseWheel>")
        canvas.event_generate("<Enter>")
        assert app.root.bind_all("<MouseWheel>") == binding
        canvas.event_generate("<Leave>")
        assert app.root.bind_all("<MouseWheel>") == binding
    finally:
        app.root.unbind_all("<MouseWheel>")
        app.root.destroy()


def test_page_wheel_scrolls_over_child_labels_but_not_nested_lists(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("960x540")
        app.root.update()
        app._select_page("Systems")
        for fold in (app._ovr_fold, app._organize_fold, app._boot_intros_fold):
            fold.open()
        app.root.update()
        container = app._nb.nametowidget(app._nb.select())
        canvas = next(w for w in container.winfo_children() if w.winfo_class() == "Canvas")
        header = next(w for w in _descendants(container) if w.winfo_class() == "TLabel")
        canvas.yview_moveto(0)
        header.event_generate("<MouseWheel>", delta=-240)
        app.root.update()
        assert canvas.yview()[0] > 0
        canvas.yview_moveto(0)
        position = canvas.yview()
        nested = app._mm_tree
        nested.delete(*nested.get_children())
        for i in range(50):
            nested.insert("", "end", values=(i, str(i), "yes"))
        app.root.update()
        nested.event_generate("<MouseWheel>", delta=-120)
        assert nested.yview()[0] > 0
        assert canvas.yview() == position
    finally:
        app.root.destroy()


def test_wide_page_content_has_a_horizontal_scrollbar(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("960x540")
        app.root.update()
        app._select_page("Metadata & Media")
        container = app._nb.nametowidget(app._nb.select())
        canvas = next(w for w in container.winfo_children() if w.winfo_class() == "Canvas")
        app.ttk.Frame(canvas.winfo_children()[0], width=2000, height=1).pack()
        app.root.update()
        assert canvas.xview()[1] < 1
        horizontal = [w for w in container.winfo_children()
                      if w.winfo_class() == "TScrollbar" and str(w.cget("orient")) == "horizontal"]
        assert len(horizontal) == 1 and horizontal[0].winfo_ismapped()
        canvas.xview_moveto(1)
        assert canvas.xview()[0] > 0
    finally:
        app.root.destroy()


def _descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from _descendants(child)


def test_streaming_output_does_not_interrupt_reading_earlier_lines(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update()
        app._clear_output()
        app._append_output("".join("line {}\n".format(i) for i in range(300)))
        app.root.update()
        app._output.yview_moveto(0)
        app._append_output("new output\n")
        app.root.update()
        assert app._output.yview()[0] == 0
        app._output.see("end")
        app._append_output("more output\n")
        app.root.update()
        assert app._output.yview()[1] == 1
    finally:
        app.root.destroy()


def _last_output_line_on_screen(app):
    return app._output.dlineinfo("end-1c") is not None


def test_output_keeps_following_while_the_stop_button_shows(monkeypatch):
    # Starting a run grids the progress bar and Stop button into the status
    # bar, which grows and shrinks the Output panel by a few pixels. That
    # used to leave the last line partly hidden, and every later line of
    # every later run scrolled off the bottom of the panel.
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("1280x800")
        app.root.update()
        app._clear_output()
        for run in range(3):
            app._append_output("\n$ spindoctor doctor\n")
            app._set_busy(True)
            app.root.update()
            for line in range(12):
                app._append_output("run {} line {}\n".format(run, line))
                app.root.update()
            assert _last_output_line_on_screen(app), "run {}".format(run)
            app._set_busy(False)
            app.root.update()
            assert _last_output_line_on_screen(app), "run {}".format(run)
    finally:
        app.root.destroy()


def test_output_stays_on_the_newest_lines_when_the_panel_shrinks(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("1280x800")
        app.root.update()
        app._clear_output()
        app._append_output("".join("line {}\n".format(i) for i in range(300)))
        app.root.update()
        paned = app._main_paned
        paned.sashpos(0, paned.sashpos(0) + app._px(80))
        app.root.update()
        assert _last_output_line_on_screen(app)
        # Someone reading earlier lines keeps their place through a resize.
        app._output.yview_moveto(0)
        app.root.update()
        paned.sashpos(0, paned.sashpos(0) - app._px(40))
        app.root.update()
        assert app._output.yview()[0] == 0
    finally:
        app.root.destroy()


def test_new_command_output_jumps_to_the_end(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update()
        app._clear_output()
        app._append_output("".join("line {}\n".format(i) for i in range(300)))
        app.root.update()
        app._output.yview_moveto(0)
        app.root.update()
        app._append_output("\n$ spindoctor doctor\n", follow=True)
        app.root.update()
        assert _last_output_line_on_screen(app)
    finally:
        app.root.destroy()


def test_run_cli_banner_follows_the_output(monkeypatch):
    app = _process_gui(monkeypatch)
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
    app._run_cli("spindoctor", ["doctor"])
    banner = app._append_output.call_args_list[0]
    assert "$ " in banner.args[0]
    assert banner.kwargs == {"follow": True}


@pytest.mark.parametrize("command, says", [("find-orphan-media", "Nothing was deleted")])
def test_scans_say_that_they_only_report(monkeypatch, command, says):
    """They ended with "turn on Apply changes and run it again", which did nothing."""
    app = _process_gui(monkeypatch)
    app._reload_changed_views = Mock()
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
    for args, footer in (([command, "--all"], says), (["update-db", "--all"], "turn on Apply changes")):
        app._run_cli("spindoctor", args)
        app._append_output.reset_mock()
        app._on_proc_done(gui._DoneMarker(0, None, app._proc))
        shown = app._append_output.call_args.args[0]
        assert footer in shown
        assert ("turn on Apply changes" in shown) == (args[0] == "update-db")


def test_a_dat_check_asks_for_the_file(monkeypatch):
    app = _process_gui(monkeypatch)
    app._run_cli, app.filedialog = Mock(), Mock()
    app._system_var = _Value("NES")
    app.filedialog.askopenfilename.return_value = ""
    app._run_verify()
    app._run_cli.assert_not_called()
    app.filedialog.askopenfilename.return_value = "/My DATs/NES.dat"
    app._run_verify()
    assert app._run_cli.call_args.args[1] == ["verify", "--system", "NES", "--dat", str(Path("/My DATs/NES.dat"))]


def test_open_roms_folder_follows_rocketlauncher(monkeypatch, tmp_path, config_home):
    """It opened <roms_dir>\\<system> also when the games are somewhere else."""
    from spindoctor.config import Config

    rl, games = tmp_path / "RL", tmp_path / "Other drive" / "NES games"
    cfg = Config(roms_dir=str(tmp_path / "roms"), rocketlauncher_dir=str(rl))
    (tmp_path / "roms" / "NES").mkdir(parents=True)
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    app = _process_gui(monkeypatch)
    app._system_var, app._open_path = _Value("NES"), Mock()
    app._open_audit_roms_folder()
    assert app._open_path.call_args.args[0] == tmp_path / "roms" / "NES"
    settings = rl / "Settings" / "NES" / "Emulators.ini"
    settings.parent.mkdir(parents=True)
    settings.write_text(f"[ROMS]\nDefault_Emulator=Emu\nRom_Path={tmp_path / 'unplugged'}|{games}\n", encoding="utf-8")
    for there in (False, True):     # the first folder that is there, else the one to say is missing
        if there:
            games.mkdir(parents=True)
        app._open_audit_roms_folder()
        assert app._open_path.call_args.args[0] == (games if there else tmp_path / "unplugged")


def test_remove_game_completion_does_not_edit_a_different_system(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._global_apply_var.set(True)
        app._gwm_loaded_system = "MAME"
        app._gwm_data = [{"name": "shared", "description": "Old system"}]
        app._gwm_repopulate_tree()
        app._gwm_tree.selection_set("1")
        monkeypatch.setattr(app, "_ask_remove_games", lambda *a, **k: (False, False))
        callbacks = []
        monkeypatch.setattr(app, "_run_cli", lambda *a, **k: callbacks.append(k["on_complete"]))
        app._gwm_remove()
        app._gwm_loaded_system = "NES"
        app._gwm_data = [{"name": "shared", "description": "New system"}]
        app._gwm_repopulate_tree()
        callbacks[0](0)
        assert app._gwm_data == [{"name": "shared", "description": "New system"}]
    finally:
        app.root.destroy()


def test_apply_off_hint_explains_its_limits(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hint = app._apply_hint.cget("text")
        assert "Nothing on disk changes" not in hint
        assert "Console" in hint and "save" in hint.lower()
    finally:
        app.root.destroy()


@pytest.mark.parametrize("scale", [0.8, 1.25, 2.0])
def test_sidebar_scrolls_to_keyboard_focus_at_different_scales(monkeypatch, scale):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        # Saving the scale would start every later test's window at it.
        monkeypatch.setattr(app, "_persist_ui_pref", lambda **_k: None)
        app._set_ui_scale(scale)
        app.root.geometry("960x540")
        app.root.update()
        canvas = app._nav_canvas
        if not canvas.winfo_ismapped():
            # This platform's fonts make the page too big for the window, and
            # pack leaves the sidebar out (Windows at 2.0).
            pytest.skip("the sidebar doesn't fit a 960x540 window at this scale here")
        canvas.yview_moveto(0)
        button = app._nav_buttons["Console"]
        # The FocusIn Tk sends when the button takes the keyboard focus, without
        # asking the window manager: Windows won't hand a test window the focus
        # while another program has it, and focus_force crashed Tk under Xvfb.
        monkeypatch.setattr(button, "focus_get", lambda: button)
        button.event_generate("<FocusIn>")
        app.root.update()
        assert canvas.winfo_height() > button.winfo_height()
        assert button.winfo_rooty() >= canvas.winfo_rooty()
        assert button.winfo_rooty() + button.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()
    finally:
        app.root.destroy()


@pytest.mark.parametrize("page,button_text", [
    ("Intro Video", "↻"),
    ("Custom Wheels", "Refresh checked"),
])
def test_first_button_focus_on_a_page_does_not_jump_to_the_bottom(monkeypatch, page, button_text):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("960x540")
        app.root.update()
        app._nav_buttons[page].focus_force()
        app._select_page(page)
        app.root.update()
        container = app._nb.nametowidget(app._nb.select())
        canvas = next(w for w in container.winfo_children() if w.winfo_class() == "Canvas")
        button = next(w for w in _descendants(container)
                      if w.winfo_class() == "TButton" and w.cget("text") == button_text)
        canvas.yview_moveto(0)
        app._reveal_in_scroll_frame(button)
        app.root.update()
        assert canvas.yview()[1] < 1
        assert button.winfo_rooty() >= canvas.winfo_rooty()
        assert button.winfo_rooty() + button.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()
        position = canvas.yview()
        # A first click focuses the button and sends FocusIn to its ancestors,
        # including the full-height page frames, before the button itself.
        button.focus_force()
        app.root.update()
        assert app.root.focus_get() == button
        assert canvas.yview() == position
    finally:
        app.root.destroy()


def test_page_focus_reveals_only_the_actual_focus_target():
    app = object.__new__(gui._SpinDoctorGUI)
    app._reveal_in_scroll_frame = Mock()
    button = Mock()
    button.focus_get.return_value = button
    ancestor = Mock()
    ancestor.focus_get.return_value = button
    app._reveal_page_focus(SimpleNamespace(widget=ancestor))
    app._reveal_in_scroll_frame.assert_not_called()
    app._reveal_page_focus(SimpleNamespace(widget=button))
    app._reveal_in_scroll_frame.assert_called_once_with(button)


@pytest.mark.parametrize("delta,num,expected", [(240, None, -2), (-360, None, 3),
                                               (1, None, -1), (0, 4, -1), (0, 5, 1)])
def test_page_wheel_preserves_notches_and_supports_linux(delta, num, expected):
    app = object.__new__(gui._SpinDoctorGUI)
    canvas = SimpleNamespace(
        _spindoctor_scroll_canvas=True, winfo_class=lambda: "Canvas",
        yview=lambda: (0.1, 0.5), yview_scroll=Mock(),
    )
    app._scroll_page_wheel(SimpleNamespace(widget=canvas, delta=delta, num=num))
    canvas.yview_scroll.assert_called_once_with(expected, "units")


def test_global_ignore_accepts_a_typed_game_name(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert str(app._ignore_game_combo.cget("state")) == "normal"
        app._ignore_system_var.set("")
        app._ignore_game_var.set("Example game")
        run = Mock()
        monkeypatch.setattr(app, "_run_cli", run)
        app._add_ignored()
        run.assert_not_called()         # on which wheel?
        app._ignore_every_var.set(True)
        app._add_ignored()
        assert run.call_args.args == ("spindoctor", ["ignore", "add", "Example game"])
    finally:
        app.root.destroy()


@pytest.mark.parametrize("label,wheel", [
    (None, "own"),
    ("Game's own wheel", "own"),
    ("Favorites wheel", "favorites"),
    ("Both", "both"),
])
def test_fav_add_sends_the_picked_wheel(monkeypatch, label, wheel):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._fav_wheel_var.get() == "Game's own wheel"
        if label is not None:
            app._fav_wheel_var.set(label)
        app._fav_system_var.set("Doom")
        app._fav_rom_var.set("Doom II")
        run = Mock()
        monkeypatch.setattr(app, "_run_cli", run)
        app._global_apply_var.set(False)
        app._fav_add()
        assert run.call_args.args == ("spindoctor", ["fav", "add", "Doom", "Doom II", "--wheel", wheel])
    finally:
        app.root.destroy()


def test_main_menu_buttons_ask_only_when_they_write(monkeypatch, config_home):
    app = _process_gui(monkeypatch)
    app._global_apply_var = _Value(False)
    app._run_cli = Mock()
    app.messagebox.askyesno = Mock(return_value=False)
    app._run_mainmenu_action("add", ["NES"])
    app.messagebox.askyesno.assert_not_called()
    assert app._run_cli.call_args.args == ("spindoctor", ["mainmenu", "add", "NES"])
    app._global_apply_var.set(True)
    app._run_mainmenu_action("add", ["NES"])
    app._run_mainmenu_action("remove", ["NES", "MAME"])
    asked = [call.args[1] for call in app.messagebox.askyesno.call_args_list]
    assert asked[0].startswith("Put 'NES' on the main menu?")
    assert asked[1].startswith("Take 'NES' and 'MAME' off the main menu?")
    assert app._run_cli.call_count == 1


def test_system_pickers_leave_out_what_has_no_games(monkeypatch):
    app = _process_gui(monkeypatch)
    app._push_current_system = Mock()
    app._system_scan = (("Favorites", "Main Menu", "NES", "Toolkit"), frozenset({"nes", "favorites", "toolkit"}))
    combos = {}
    for name in ("current", "tools_wheel"):
        combos[name] = {}
        combo = Mock(spec=["bind", "__setitem__"])
        combo.__setitem__ = lambda _self, _key, values, into=combos[name]: into.update(values=values)
        middle = "" if name == "tools_wheel" else "_system"
        setattr(app, f"_{name}{middle}_combo", combo)
        setattr(app, f"_{name}{middle}_var", _Value(""))
    app._apply_system_filter()
    offered = {name: list(found["values"]) for name, found in combos.items()}
    assert "Main Menu" in offered["current"]            # its themes and media are edited there
    assert offered["tools_wheel"] == ["Favorites", "NES", "Toolkit"]
    assert app._tools_wheel_var.get() == "Toolkit"

    # No Toolkit wheel: none is picked.
    app._system_scan = (("Main Menu", "NES"), frozenset({"nes", "main menu"}))
    app._tools_wheel_var.set("")
    app._apply_system_filter()
    assert app._tools_wheel_var.get() == ""


@pytest.mark.parametrize("raw, minutes", [
    ("", None), ("2", 2), ("1.5", 1.5), ("1440", 1440), ("1441", -1), ("99999", -1), ("²", -1), ("-1", -1),
])
def test_the_wait_is_minutes_the_command_takes(monkeypatch, raw, minutes):
    app = _process_gui(monkeypatch)
    app._flash_validation = Mock()
    assert app._parse_autorun_delay(_Value(raw)) == minutes
    assert app._flash_validation.called is (minutes == -1)


@pytest.mark.parametrize("hyperspin_dir, says", [("", "Set the HyperSpin folder"), ("cab", "There is no ")])
def test_an_empty_main_menu_table_says_why(monkeypatch, config_home, tmp_path, hyperspin_dir, says):
    from spindoctor import config

    config.save_config(config.Config(hyperspin_dir=hyperspin_dir and str(tmp_path / hyperspin_dir)))
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()
        assert app._mm_tree.get_children() == ()
        assert str(app._mm_table._empty.cget("text")).startswith(says)
    finally:
        app.root.destroy()


@pytest.mark.parametrize("background", [gui._DARK_BG, gui._DARK_BG_RAISE, gui._DARK_BG_INPUT])
def test_secondary_text_has_readable_contrast(background):
    def luminance(color):
        values = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in values]
        return sum(weight * value for weight, value in zip((0.2126, 0.7152, 0.0722), linear))

    contrast = (luminance(gui._FG_DIMMER) + 0.05) / (luminance(background) + 0.05)
    assert contrast >= 4.5


def test_diagnostics_summary_says_which_part_changes_files():
    assert "Only Repairs changes anything" in gui._PAGE_SUMMARIES["Diagnostics"]


def test_a_second_window_does_not_scale_tk_twice(monkeypatch):
    """Tk keeps one ``tk scaling`` per display, shared by every root on the
    thread; reading it back after a scaled window multiplied it again, and a
    few windows later Tk could not draw the giant window at all."""
    from spindoctor import config as cfg_mod

    cfg = cfg_mod.Config()
    cfg.ui_scale = 2.0
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    scalings, sizes = [], []
    for _ in range(3):
        app, _tk = _build_gui_for_test(monkeypatch)
        try:
            app.root.withdraw()
            scalings.append(float(app.root.tk.call("tk", "scaling")))
            sizes.append(app._px(960))
        finally:
            app.root.destroy()
    assert scalings[0] == scalings[1] == scalings[2]
    assert sizes[0] == sizes[1] == sizes[2]


def test_diagnostics_preview_asks_for_a_folder_and_sends_it(monkeypatch, tmp_path):
    from spindoctor.cli import cli
    app = object.__new__(gui._SpinDoctorGUI)
    monkeypatch.setattr(gui, "load_config", lambda: SimpleNamespace(output_dir=str(tmp_path)))
    app.filedialog = Mock()
    app._run_cli = Mock()

    app.filedialog.askdirectory.return_value = ""
    app._run_preview()
    app._run_cli.assert_not_called()                     # canceled: nothing runs

    out = tmp_path / "Preview"
    app.filedialog.askdirectory.return_value = str(out)
    app._run_preview()
    assert app.filedialog.askdirectory.call_args.kwargs["initialdir"] == str(tmp_path)
    program, args = app._run_cli.call_args.args
    assert program == "spindoctor"
    assert args == ["preview", "--all", "--output-dir", str(out), "--open"]
    preview = cli.get_command(None, "preview")
    preview.make_context("preview", list(args[1:]))      # raises if a required option is missing


def test_file_exit_closes_like_the_window_close_button(monkeypatch):
    """File > Exit saves window state and stops a running worker, like the X button."""
    app, tk = _build_gui_for_test(monkeypatch)
    saved, stopped = Mock(), Mock()
    monkeypatch.setattr(app, "_save_gui_state", saved)
    monkeypatch.setattr(gui, "stop_worker", stopped)
    proc = Mock()
    proc.poll.return_value = None
    app._proc = proc
    app.messagebox.askyesno = Mock(return_value=True)   # "Close anyway?"
    file_menu = app.root.nametowidget(app.root.cget("menu")).nametowidget(
        app.root.nametowidget(app.root.cget("menu")).entrycget("File", "menu"))
    exit_index = next(i for i in range(file_menu.index("end") + 1)
                      if file_menu.type(i) == "command" and file_menu.entrycget(i, "label") == "Exit")
    try:
        file_menu.invoke(exit_index)
        saved.assert_called_once_with()
        stopped.assert_called_once_with(proc, timeout=3.0)
        with pytest.raises(tk.TclError):
            app.root.winfo_exists()
    finally:
        app._proc = None
        try:
            app.root.destroy()
        except tk.TclError:
            pass


def test_unsaved_game_order_survives_a_system_round_trip(monkeypatch, tmp_path):
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        databases = tmp_path / "HyperSpin" / "Databases"
        for system, names in (("MAME", ("orbit", "pixel")), ("NES", ("quest", "rally"))):
            (databases / system).mkdir(parents=True)
            (databases / system / f"{system}.xml").write_text(
                "<menu>" + "".join(f'<game name="{n}"><description>{n}</description></game>' for n in names)
                + "</menu>", encoding="utf-8")
        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(tmp_path / "HyperSpin")
        monkeypatch.setattr(gui, "load_config", lambda: cfg)
        asks = []
        monkeypatch.setattr(app.messagebox, "askyesno", lambda *a, **k: asks.append(a) or False)
        app._current_system_combo["values"] = ["MAME", "NES"]
        app.root.withdraw()                              # nothing here needs drawing
        app.root.update()                                # lets the startup checks pick their page first
        app._select_page("Games")
        app.root.update()
        assert app._tab_base_names[int(app._nb.index("current"))] == "Games"
        app._current_system_var.set("MAME")
        app._push_current_system()
        assert [g["name"] for g in app._gwm_data] == ["orbit", "pixel"]
        app._gwm_tree.selection_set("1")
        app._gwm_move_down()
        assert [g["name"] for g in app._gwm_data] == ["pixel", "orbit"]

        for system in ("NES", "MAME"):
            app._current_system_var.set(system)
            app._push_current_system()
        assert [g["name"] for g in app._gwm_data] == ["pixel", "orbit"]
        assert app._gwm_loaded_system == "MAME"
        # Reloading asks first, and saying no keeps the unsaved order.
        app._gwm_load()
        assert len(asks) == 1
        assert [g["name"] for g in app._gwm_data] == ["pixel", "orbit"]
        monkeypatch.setattr(app.messagebox, "askyesno", lambda *a, **k: True)
        app._gwm_load()
        assert [g["name"] for g in app._gwm_data] == ["orbit", "pixel"]
        assert not app._gwm_dirty
    finally:
        app.root.destroy()


def test_alt_arrow_keys_move_only_the_row(monkeypatch):
    """Tk's own arrow key ran too, from the row clicked last: after Move up or Go
    that was another game, which the next Alt+Down then moved."""
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update()
        app._gwm_data = [{"name": n, "description": n} for n in "abcd"]
        app._mm_data = [{"system": n, "enabled": "Yes"} for n in "abcd"]
        for prefix in ("gwm", "mm"):
            getattr(app, f"_{prefix}_repopulate_tree")()
            tree = getattr(app, f"_{prefix}_tree")
            tree.selection_set("1")
            tree.focus("1")                         # as a click does
            getattr(app, f"_{prefix}_goto_var").set("3")
            getattr(app, f"_{prefix}_move_to_pos")()
            for key, row in (("<Alt-Up>", "2"), ("<Alt-Down>", "3")):
                handler = re.search(r"\[(\S+)", tree.bind(key)).group(1)
                assert tree.tk.call(handler, "event") == "break"
                assert tree.selection() == (row,) and tree.focus() == row
                assert tree.item(row, "values")[1] == "a"
    finally:
        app.root.destroy()


def test_main_menu_refresh_asks_before_dropping_unsaved_changes(monkeypatch, tmp_path):
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hyperspin = tmp_path / "HyperSpin"
        (hyperspin / "Databases" / "Main Menu").mkdir(parents=True)
        (hyperspin / "Databases" / "Main Menu" / "Main Menu.xml").write_text(
            '<menu><game name="MAME"/><game name="NES"/></menu>', encoding="utf-8")
        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(hyperspin)
        monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)
        answers = []
        monkeypatch.setattr(app.messagebox, "askyesno", lambda *a, **k: answers.pop(0))
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()
        app._mm_tree.selection_set("1")
        app._mm_move_down()
        assert [d["system"] for d in app._mm_data] == ["NES", "MAME"]

        answers.append(False)
        app._mm_refresh()
        assert [d["system"] for d in app._mm_data] == ["NES", "MAME"]

        answers.append(True)
        app._mm_refresh()
        assert [d["system"] for d in app._mm_data] == ["MAME", "NES"]
        app._mm_refresh()                                # nothing unsaved: no question
        assert answers == []
    finally:
        app.root.destroy()


def test_main_menu_save_never_overlaps_another_write(monkeypatch, tmp_path):
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hyperspin = tmp_path / "HyperSpin"
        (hyperspin / "Databases" / "Main Menu").mkdir(parents=True)
        (hyperspin / "Databases" / "Main Menu" / "Main Menu.xml").write_text(
            '<menu><game name="MAME"/><game name="NES"/></menu>', encoding="utf-8")
        cfg = cfg_mod.Config()
        cfg.hyperspin_dir = str(hyperspin)
        cfg.backup_before_modify = False
        monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)
        monkeypatch.setattr(app.messagebox, "askyesno", lambda *a, **k: True)
        busy = Mock()
        monkeypatch.setattr(app.messagebox, "showinfo", busy)
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()
        workers = []
        def hold(work, on_done, on_error):
            workers.append(lambda: _run_now(work, on_done, on_error))

        monkeypatch.setattr(app, "_run_background", hold)
        monkeypatch.setattr(app, "_reload_changed_views", Mock())

        app._global_apply_var.set(True)
        # Another command is running: nothing starts.
        app._proc = Mock()
        app._mm_save_order()
        app._proc = None
        assert workers == [] and busy.call_count == 1

        # A second click while the first save is still writing starts nothing.
        app._mm_save_order()
        app._mm_save_order()
        assert len(workers) == 1 and busy.call_count == 2
        # Nor can a command that may write the same file start meanwhile.
        assert app._run_cli("spindoctor", ["mainmenu", "sort", "alpha", "--apply"]) is False
        assert busy.call_count == 3

        workers[0]()                                     # the first save finishes
        app._mm_save_order()
        assert len(workers) == 2
    finally:
        app._proc = None
        app.root.destroy()


def test_save_order_says_when_the_menus_comments_go(monkeypatch, tmp_path):
    from spindoctor import config as cfg_mod

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        path = tmp_path / "HyperSpin" / "Databases" / "Main Menu" / "Main Menu.xml"
        path.parent.mkdir(parents=True)
        path.write_text('<menu><!-- arcade --><game name="MAME"/><game name="NES"/></menu>', encoding="utf-8")
        cfg = cfg_mod.Config(hyperspin_dir=str(tmp_path / "HyperSpin"), backup_before_modify=False)
        monkeypatch.setattr("spindoctor.gui.load_config", lambda: cfg)
        asked, output = [], []
        monkeypatch.setattr(app.messagebox, "askyesno", lambda _title, text, **_k: asked.append(text))
        monkeypatch.setattr(app, "_append_output", output.append)
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()

        # Hiding a wheel moves none.
        app._mm_tree.selection_set("1")
        app._mm_toggle_visible()
        for moved in (False, True):
            if moved:
                app._mm_move_down()
            app._global_apply_var.set(False)
            app._mm_save_order()
            app._global_apply_var.set(True)
            app._mm_save_order()
            assert ("the comments in the file would be removed" in output[-1]) is moved
            assert ("the comments in the file will be removed" in asked[-1]) is moved
    finally:
        app.root.destroy()


def _capture_background_on_real_thread(monkeypatch, app):
    """Run work on a real thread; hold completion until the test delivers it."""
    import threading

    completions = []

    def run(work, on_done, on_error):
        result = []

        def worker():
            try:
                result.append((True, work()))
            except Exception as exc:
                result.append((False, exc))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive(), "background work touched Tk or failed to finish"
        ok, value = result[0]
        completions.append(lambda: (on_done if ok else on_error)(value))

    monkeypatch.setattr(app, "_run_background", run)
    return completions


@pytest.mark.parametrize("failure", [None, "locked", "invalid"])
def test_main_menu_save_delivers_worker_result_on_tk_thread(monkeypatch, tmp_path, failure):
    import errno
    from spindoctor import config, mainmenu

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        hs = tmp_path / "HyperSpin"
        xml = hs / "Databases" / "Main Menu" / "Main Menu.xml"
        xml.parent.mkdir(parents=True)
        xml.write_text('<menu><game name="MAME"/><game name="NES"/></menu>', encoding="utf-8")
        cfg = config.Config(hyperspin_dir=str(hs), backup_before_modify=False)
        monkeypatch.setattr(gui, "load_config", lambda: cfg)
        monkeypatch.setattr(app.messagebox, "askyesno", lambda *a, **k: True)
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._mm_refresh()
        if failure:
            def fail(*args, **kwargs):
                if failure == "locked":
                    raise PermissionError(errno.EACCES, "locked", str(xml))
                raise ValueError("invalid menu")
            monkeypatch.setattr(mainmenu, "save_main_menu", fail)
        completions = _capture_background_on_real_thread(monkeypatch, app)
        app._global_apply_var.set(True)
        app._mm_save_order()
        assert app._mm_save_running
        assert len(completions) == 1
        record = app._run_history[-1]
        assert record.exit_code is None
        completions.pop()()
        assert not app._mm_save_running
        assert record.exit_code == (1 if failure else 0)
        if failure:
            expected = "permission denied" if failure == "locked" else "invalid menu"
            assert expected in "".join(record.output).lower()
    finally:
        app.root.destroy()


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("close_early", [False, True])
def test_curate_preview_worker_handles_completion_and_closed_window(monkeypatch, failure, close_early):
    from spindoctor import curate

    app, tk = _build_gui_for_test(monkeypatch)
    try:
        app._curate_all_var.set(False)
        app._curate_system_var.set("NES")

        def scan(*args, **kwargs):
            if failure:
                raise ValueError("scan failed")
            return []

        monkeypatch.setattr(curate, "curate_system", scan)
        completions = _capture_background_on_real_thread(monkeypatch, app)
        app._show_extra_copies()
        assert len(completions) == 1
        win = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
        if close_early:
            win.destroy()
        completions.pop()()
        if not close_early:
            said = " ".join(str(w.cget("text")) for w in _all_widgets(win) if w.winfo_class() == "TLabel")
            assert ("NES (scan failed)" if failure else "No game has extra copies") in said
            assert "disabled" in _button(win, "Archive 0 checked files").state()
    finally:
        app.root.destroy()


def test_worker_callbacks_run_on_the_tk_thread_in_order():
    """Workers hand results over with _call_on_tk; root.after from a worker
    thread raises "main thread is not in main loop" or crashes Tcl."""
    import queue
    import threading
    from types import SimpleNamespace

    from spindoctor import gui

    ran, errors = [], []
    app = SimpleNamespace(_tk_calls=queue.Queue(), _append_output=errors.append)
    app._call_on_tk = lambda fn, *a: gui._SpinDoctorGUI._call_on_tk(app, fn, *a)

    def worker():
        app._call_on_tk(ran.append, (threading.current_thread().name, 1))
        app._call_on_tk(lambda: 1 / 0)
        app._call_on_tk(ran.append, (threading.current_thread().name, 2))

    t = threading.Thread(target=worker, name="worker")
    t.start()
    t.join()
    assert ran == []
    gui._SpinDoctorGUI._run_tk_calls(app)
    assert ran == [("worker", 1), ("worker", 2)]
    assert errors and "ZeroDivisionError" in errors[0]


@pytest.mark.parametrize("apply_on", [False, True])
def test_removing_every_saved_match_follows_apply_changes(monkeypatch, apply_on):
    app = _process_gui(monkeypatch)
    app._meta_system_var, app._global_apply_var = _Value("NES"), _Value(apply_on)
    app._run_cli, app._flash_status = Mock(), Mock()
    app.messagebox.askyesno = Mock(return_value=True)
    app._clear_saved_matches()
    assert app.messagebox.askyesno.called is apply_on
    app._run_cli.assert_called_once()
    assert app._run_cli.call_args.args == (
        "spindoctor", ["match", *(["clear", "--yes"] if apply_on else ["list"]), "--system", "NES"])


# ─── LEDBlinky: animations, and questions before a big change ─────────────────


def test_patch_settings_sends_only_what_changed_in_the_form(tmp_path):
    """All three values were written back, over a change made in LEDBlinky since."""
    (tmp_path / "lwa").mkdir()
    for name in ("Fade.lwa", "Saver.lwa"):
        (tmp_path / "lwa" / name).touch()
    settings = tmp_path / "Settings.ini"
    app = object.__new__(gui._SpinDoctorGUI)
    for which in ("fe", "ss", "game"):
        setattr(app, f"_led_{which}_lwa_var", _Value(gui._LED_NO_CHANGE))
        setattr(app, f"_led_{which}_lwa_combo", {})
    app._global_apply_var, app._global_verbose_var = _Value(True), _Value(False)
    app._run_cli, app._flash_status = Mock(), Mock()

    def page_shown(led_dir=str(tmp_path)):
        app._show_led_animations(*app._read_led_animations(gui.Config(ledblinky_dir=led_dir)))

    page_shown("")                                 # before the folder is set
    settings.write_text("[GameOptions]\nGamePlayLWAFile=<Random>\n[FEOptions]\nFELWAFile=Fade.lwa\n", encoding="utf-8")
    app._run_led_patch_settings()
    app._run_cli.assert_not_called()               # nothing was picked, so nothing is cleared
    app._flash_status.assert_called_once()

    page_shown()
    assert (app._led_fe_lwa_var.get(), app._led_ss_lwa_var.get(), app._led_game_lwa_var.get()) == (
        "Fade.lwa", gui._LED_NO_CHANGE, "Random")
    app._led_fe_lwa_var.set("Saver.lwa")
    page_shown()                                   # another command ran before it was saved
    app._run_led_patch_settings()
    assert app._run_cli.call_args.args[1] == ["ledblinky", "patch-settings", "--fe-lwa", "Saver.lwa", "--apply"]

    # What was written is where the next change starts from.
    settings.write_text(settings.read_text(encoding="utf-8").replace("Fade.lwa", "Saver.lwa"), encoding="utf-8")
    page_shown()
    app._led_game_lwa_var.set("None")
    app._led_ss_lwa_var.set("Random montage")
    app._run_led_patch_settings()
    assert app._run_cli.call_args.args[1] == [
        "ledblinky", "patch-settings", "--ss-lwa", "<Random Montage>", "--game-lwa", "", "--apply"]


# ─── LEDBlinky: what is set now, and undo ─────────────────────────────────────


def _led_page(monkeypatch, tmp_path):
    """The LEDBlinky page, with its folder and two systems. Returns (app, folder, what was run)."""
    from spindoctor import config
    from tests.harness.cabinet import build_cabinet, write_config

    cab = build_cabinet(tmp_path / "Cab")
    write_config(cab, backup_dir=str(tmp_path / "Backups"))
    (cab.ledblinky / "Color-RGB.ini").write_text("[Colors]\nRed=48,0,0\nBlue=0,0,48\nBlack=0,0,0\n", encoding="utf-8")
    (cab.ledblinky / "Colors.ini").write_text("[pacman]\nP1_BUTTON1=Red\n", encoding="utf-8")
    monkeypatch.setattr(gui, "CONFIG_FILE", config.CONFIG_FILE)
    app, _tk = _build_gui_for_test(monkeypatch)
    app.root.update()
    app._load_led_cute_themes = Mock()
    app._run_background = _run_now
    ran = []
    app._run_cli = lambda _binary, args, on_complete=None: ran.append(args)
    app._refresh_systems()
    _pick_in_sidebar(app, "MAME")
    app._select_page("LEDBlinky")
    app.root.update()
    return app, cab.ledblinky, ran


def _pick_in_sidebar(app, system):
    app._current_system_var.set(system)
    app._current_system_combo.event_generate("<<ComboboxSelected>>")
    app.root.update()


def _wait_for(app, text):
    """The line under the Game box is read a moment after the last key."""
    end = time.monotonic() + 5
    while app._led_now_label.cget("text") != text and time.monotonic() < end:
        app.root.update()
        time.sleep(0.01)
    assert app._led_now_label.cget("text") == text


def test_led_page_follows_the_sidebar_and_says_what_is_set_now(monkeypatch, config_home, tmp_path):
    app, led, ran = _led_page(monkeypatch, tmp_path)
    try:
        assert app._system_heading.cget("text") == "SYSTEM"
        assert app._uc_system_var.get() == "MAME" and "pacman" in app._uc_game_combo["values"]
        assert app._led_scope_label.cget("text") == "For every game on MAME"
        app._uc_game_var.set("pacman")
        _wait_for(app, "Now: Red")
        assert app._led_scope_label.cget("text") == "For pacman on MAME"

        # A command changed the file, and the page shows it.
        (led / "Colors.ini").write_text("[pacman]\nP1_BUTTON1=Blue\nP1_BUTTON2=Blue\n", encoding="utf-8")
        app._show_new_folders(gui.load_config())
        assert "Blue" in app._led_now_label.cget("text")

        # Another system starts with every game: no game of MAME's is left in the box.
        _pick_in_sidebar(app, "Nintendo Entertainment System")
        assert app._uc_game_var.get() == gui._UC_EVERY_GAME and "pacman" not in app._uc_game_combo["values"]

        app._uc_every_var.set(True)
        app._led_scope_changed()
        assert app._uc_game_combo.instate(["disabled"])
        assert app._led_scope_label.cget("text") == "For every game on every wheel"
        assert app._uc_color_combo["values"] == ("Red", "Blue")        # Black would dim every button
    finally:
        app.root.destroy()


def test_led_undo_lists_every_copy_and_puts_the_picked_one_back(monkeypatch, config_home, tmp_path):
    from click.testing import CliRunner

    from spindoctor import cli as cli_mod
    from spindoctor import ledblinky
    from spindoctor.backup import apply_backup, plan_backup

    app, led, ran = _led_page(monkeypatch, tmp_path)
    try:
        app._cli_json = lambda args, timeout=None: json.loads(CliRunner().invoke(cli_mod.cli, args).output)
        app._run_led_undo()
        assert ran == [] and "No copies yet" in app._led_copies_var.get()

        cfg = gui.load_config()
        original = (led / "Colors.ini").read_bytes()
        ledblinky.unify_colors(cfg, "Blue", system="MAME", dry_run=False)
        ledblinky.scale_colors_brightness(cfg, 50, dry_run=False)
        app._show_new_folders(cfg)
        titles = app._led_copies_combo["values"]
        assert len(titles) == 2 and app._led_copies_combo.current() == 0
        older = next(i for i, title in enumerate(titles) if title.endswith('before "One color: Blue (MAME)"'))
        app._led_copies_combo.current(older)
        app._led_copies_combo.event_generate("<<ComboboxSelected>>")
        app.root.update()
        assert "Colors.ini" in app._led_copy_label.cget("text")

        # A newer copy doesn't change what is picked.
        plan = plan_backup(cfg, tmp_path / "Backups", components=["ledblinky"])
        apply_backup(plan, cfg)
        app._show_new_folders(cfg)
        assert app._led_copies_combo.get() == titles[older]
        answers = [False, True]
        asked = []
        app.messagebox = SimpleNamespace(askyesno=lambda _title, text: asked.append(text) or answers.pop(0))
        app._global_apply_var.set(True)
        app._run_led_undo()
        assert ran == [] and "Colors.ini" in asked[0]
        app._run_led_undo()
        assert CliRunner().invoke(cli_mod.cli, ran.pop()).exit_code == 0
        assert (led / "Colors.ini").read_bytes() == original

        # The full backup is in the list too, and is restored as a backup.
        row = next(i for i, title in enumerate(app._led_copies_combo["values"]) if title.endswith("full backup"))
        app._led_copies_combo.current(row)
        app._global_apply_var.set(False)
        app._run_led_undo()
        assert ran == [["backup", "restore", "--backup", str(plan.backup_root), "--include", "ledblinky", "--overwrite"]]
    finally:
        app.root.destroy()


# ─── LED animations (.lwax) ───────────────────────────────────────────────────

_CUTE_JSON = {
    "patterns": [
        {"key": "koi_pond", "family": "Koi pond", "uses_seed": False, "slots": [
            {"flag": "--color", "meaning": "first fish", "count": "exactly 2", "min": 2, "max": 2},
            {"flag": "--color2", "meaning": "second fish", "count": "exactly 2", "min": 2, "max": 2},
            None,
        ]},
        {"key": "firefly_meadow", "family": "Firefly meadow", "uses_seed": True, "slots": [
            {"flag": "--color", "meaning": "glow colors", "count": "1 or more", "min": 1, "max": None},
            None, None,
        ]},
    ],
    "themes": [
        {"name": "cute_koi_pond", "title": "Original", "blurb": "Two fish.", "pattern": "koi_pond",
         "colors": [["FF0000", "00FF00"], ["0000FF", "FFFFFF"], []], "seed": 0},
        {"name": "cute_firefly_meadow", "title": "Original", "blurb": "", "pattern": "firefly_meadow",
         "colors": [["FFD400"], [], []], "seed": 7},
    ],
}


def _lwax_gui(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    app._select_page("LEDBlinky")
    asked = []

    def fake_json(args):
        asked.append(list(args))
        return _CUTE_JSON

    monkeypatch.setattr(app, "_cli_json", fake_json)
    calls = []
    monkeypatch.setattr(app, "_run_cli", lambda _bin, args, **_k: calls.append(list(args)))
    warnings = []
    monkeypatch.setattr(app, "_flash_validation", warnings.append)
    app._load_led_cute_themes()
    assert asked == [["ledblinky", "lwax", "cute", "--list", "--json"]]
    return app, calls, warnings


def _pick_cute(app, name):
    text = next(t for t, theme in app._led_cute_themes.items() if theme["name"] == name)
    app._led_cute_theme_var.set(text)
    app._on_led_cute_theme_selected()


@pytest.mark.parametrize("apply_on", [False, True])
def test_cute_theme_as_listed_sends_only_the_theme(monkeypatch, apply_on):
    app, calls, _w = _lwax_gui(monkeypatch)
    try:
        app._global_apply_var.set(apply_on)
        _pick_cute(app, "cute_koi_pond")
        assert app._led_cute_slot_vars[0].get() == "FF0000, 00FF00"
        assert app._led_cute_slot_vars[2].get() == ""
        app._run_led_lwax_cute()
        assert calls == [["ledblinky", "lwax", "cute", "--theme", "cute_koi_pond"] + ["--apply"] * apply_on]
    finally:
        app.root.destroy()


def test_cute_sends_only_the_changed_slot_seed_and_name(monkeypatch):
    app, calls, _w = _lwax_gui(monkeypatch)
    try:
        _pick_cute(app, "cute_koi_pond")
        app._led_cute_slot_vars[1].set("#ff9fff d435ff")
        app._led_cute_name_var.set("koi_mine")
        app._run_led_lwax_cute()
        _pick_cute(app, "cute_firefly_meadow")
        assert app._led_cute_seed_var.get() == "7"
        app._led_cute_seed_var.set("42")
        app._run_led_lwax_cute()
        assert calls == [
            ["ledblinky", "lwax", "cute", "--theme", "cute_koi_pond",
             "--color2", "FF9FFF", "--color2", "D435FF", "--name", "koi_mine"],
            ["ledblinky", "lwax", "cute", "--theme", "cute_firefly_meadow", "--seed", "42", "--name", "koi_mine"],
        ]
    finally:
        app.root.destroy()


@pytest.mark.parametrize("slot, value, seed", [
    (0, "FF0000", None),       # koi needs exactly 2
    (0, "FF00", None),         # not hex RRGGBB
    (0, "", None),
])
def test_cute_bad_input_sends_nothing(monkeypatch, slot, value, seed):
    app, calls, warnings = _lwax_gui(monkeypatch)
    try:
        _pick_cute(app, "cute_koi_pond")
        app._led_cute_slot_vars[slot].set(value)
        app._run_led_lwax_cute()
        assert calls == [] and warnings
    finally:
        app.root.destroy()


def test_cute_bad_seed_sends_nothing(monkeypatch):
    app, calls, warnings = _lwax_gui(monkeypatch)
    try:
        _pick_cute(app, "cute_firefly_meadow")
        app._led_cute_seed_var.set("lots")
        app._run_led_lwax_cute()
        assert calls == [] and warnings == ["Seed must be a whole number."]
    finally:
        app.root.destroy()


@pytest.mark.parametrize("apply_on", [False, True])
def test_lwax_fade_and_calibrate_follow_apply(monkeypatch, apply_on):
    app, calls, _w = _lwax_gui(monkeypatch)
    try:
        app._global_apply_var.set(apply_on)
        app._led_lwax_fade_var.set("ff0000, 0000ff")
        app._led_lwax_fade_name_var.set("red_blue")
        app._run_led_lwax_fade()
        app._led_lwax_cal_labels_var.set(" P1B1, P1B2 ,")
        app._run_led_lwax_calibrate()
        app._led_lwax_cal_labels_var.set("")
        app._run_led_lwax_calibrate()
        tail = ["--apply"] * apply_on
        assert calls == [
            ["ledblinky", "lwax", "fade", "--color", "FF0000", "--color", "0000FF", "--name", "red_blue"] + tail,
            ["ledblinky", "lwax", "calibrate", "--labels", "P1B1,P1B2"] + tail,
            ["ledblinky", "lwax", "calibrate"] + tail,
        ]
    finally:
        app.root.destroy()


def test_lwax_flash_check_is_read_only_and_needs_a_path(monkeypatch, tmp_path):
    app, calls, warnings = _lwax_gui(monkeypatch)
    try:
        app._global_apply_var.set(True)
        app._run_led_lwax_flash_check()
        app._led_lwax_check_var.set(str(tmp_path / "missing"))
        app._run_led_lwax_flash_check()
        app._led_lwax_check_var.set(str(tmp_path))
        app._run_led_lwax_flash_check()
        assert len(warnings) == 2
        assert calls == [["ledblinky", "lwax", "flash-check", str(tmp_path)]]
        assert gui._is_read_only_invocation(("ledblinky", "lwax", "flash-check"))
    finally:
        app.root.destroy()


def test_cute_press_before_themes_load_loads_them_first(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("LEDBlinky")
        monkeypatch.setattr(app, "_cli_json", lambda args: _CUTE_JSON)
        calls = []
        monkeypatch.setattr(app, "_run_cli", lambda _bin, args, **_k: calls.append(list(args)))
        assert app._led_cute_data is None
        app._run_led_lwax_cute()
        assert calls == [["ledblinky", "lwax", "cute", "--theme", "cute_koi_pond"]]
    finally:
        app.root.destroy()


def _setup_gui(monkeypatch, config_home, **settings):
    """The Setup form filled in from saved *settings*, without its widgets."""
    from spindoctor import config

    monkeypatch.setattr(gui, "CONFIG_FILE", config.CONFIG_FILE)
    config.save_config(config.Config(**settings))
    app = _process_gui(monkeypatch)
    saved = config.load_config()
    fields = [f[0] for f in gui._SETUP_FIELDS] + [f[0] for f in gui._CRED_FIELDS]
    app._setup_loaded = {key: getattr(saved, key) for key in fields}
    app._setup_vars = {key: _Value(value) for key, value in app._setup_loaded.items()}
    app._setup_dirty = False
    app._flash_status = Mock()
    app._refresh_systems = Mock()
    app._run_background = _run_now
    app.messagebox = Mock()
    return app


def test_setup_save_keeps_paths_a_migration_changed(monkeypatch, config_home):
    from spindoctor.config import load_config, save_config

    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games", mame_executable="C:/mame.exe")
    migrated = load_config()
    migrated.roms_dir = "E:/Games"
    save_config(migrated)
    app._setup_vars["mame_executable"].set("D:/mame.exe")

    app._save_setup()

    saved = load_config()
    assert (saved.roms_dir, saved.mame_executable) == ("E:/Games", "D:/mame.exe")
    assert app._setup_vars["roms_dir"].get() == "E:/Games"


def test_setup_saves_paths_without_quotes_and_refuses_part_of_one(monkeypatch, config_home):
    from spindoctor.config import load_config

    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games", backup_dir="old/relative")
    app.messagebox = Mock()
    app._setup_vars["roms_dir"].set('"D:\\My Games"')
    app._save_setup()
    assert load_config().roms_dir == app._setup_vars["roms_dir"].get() == "D:\\My Games"
    assert load_config().backup_dir == "old/relative"      # not touched, so not a reason to refuse
    app.messagebox.showerror.assert_not_called()

    app._setup_vars["roms_dir"].set("Games")
    app._save_setup()
    assert load_config().roms_dir == "D:\\My Games"
    assert "ROMs folder: Games isn't a full path" in app.messagebox.showerror.call_args[0][1]


@pytest.mark.parametrize("step", ["load_config", "save_config"])
@pytest.mark.parametrize("error", [PermissionError(13, "Permission denied"), RuntimeError("something else")])
def test_a_setup_save_that_fails_says_so(monkeypatch, config_home, step, error):
    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games")
    app.messagebox = Mock()
    app._setup_vars["roms_dir"].set("D:/Games")
    monkeypatch.setattr(gui, step, Mock(side_effect=error))
    app._save_setup()
    app.messagebox.showerror.assert_called_once()
    app._flash_status.assert_not_called()


def test_setup_says_it_saved_a_folder_that_needs_a_login(monkeypatch, config_home):
    from spindoctor import config

    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games")
    app._setup_vars["roms_dir"].set("//nas/Share/Games")
    real = config.Path.exists

    def exists(self):
        if self.name == "Games":
            raise PermissionError(13, "The user name or password is incorrect")
        return real(self)
    monkeypatch.setattr(config.Path, "exists", exists)
    app._save_setup()
    assert config.load_config().roms_dir == "//nas/Share/Games"
    assert "ROMs folder can't be opened" in app._flash_status.call_args[0][0]
    app._refresh_systems.assert_called_once()


def test_setup_saves_wrong_folders_and_names_each(monkeypatch, config_home, tmp_path):
    from spindoctor.config import load_config

    folders = {name: tmp_path / name for name in ("Games", "HyperSpin", "Emulators", "RocketLauncher")}
    for folder in (*folders.values(), tmp_path / "HyperSpin" / "Databases"):
        folder.mkdir()
    (tmp_path / "file").write_text("x")
    keys = ("roms_dir", "hyperspin_dir", "emulators_dir", "rocketlauncher_dir")
    app = _setup_gui(monkeypatch, config_home, **dict(zip(keys, map(str, folders.values()))))
    intro = str(tmp_path / "HyperSpin" / "Intro.mp4")      # the first swap makes it
    app._setup_vars["intro_video_target"].set(intro)
    app._save_setup()
    app.messagebox.showwarning.assert_not_called()

    wrong = {"roms_dir": (tmp_path / "file", "ROMs folder is a file"),
             "hyperspin_dir": (folders["Games"], "HyperSpin folder has no Databases folder"),
             "emulators_dir": (tmp_path / "Gone", "Emulators folder does not exist"),
             "rocketlauncher_dir": ("", "RocketLauncher folder is not set"),
             "mame_executable": (tmp_path, "MAME program is a folder")}
    for key, (value, _problem) in wrong.items():
        app._setup_vars[key].set(str(value))
    app._save_setup()
    assert load_config().roms_dir == str(tmp_path / "file")
    warning = app.messagebox.showwarning.call_args[0][1]
    assert warning.count("• ") == len(wrong)
    for _value, problem in wrong.values():
        assert problem in warning and problem in app._flash_status.call_args[0][0]


def test_saving_setup_does_not_wait_for_the_drive(monkeypatch, config_home):
    from spindoctor.config import load_config

    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games")
    waiting = []
    app._run_background = lambda work, done, _failed: waiting.append((work, done))
    for folder in ("D:/Games", "E:/Games"):
        app._setup_vars["roms_dir"].set(folder)
        app._save_setup()
        assert load_config().roms_dir == folder
    app._refresh_systems.assert_not_called()
    for work, done in reversed(waiting):        # the first save's answer comes last
        done(work())
    assert app._refresh_systems.call_count == 1
    assert "E:/Games" in app._flash_status.call_args[0][0]


def test_the_unsaved_mark_goes_when_the_edit_is_undone(monkeypatch, config_home):
    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games")
    app._setup_unsaved_label = label = Mock()
    for typed, shown in (("C:/Game", label.pack), ("C:/Games", label.pack_forget)):
        app._setup_vars["roms_dir"].set(typed)
        app._setup_mark_dirty()
        assert label.method_calls[-1][0] == shown._mock_name


@pytest.mark.parametrize("key,dropped,taken", [
    ("roms_dir", "Games", True), ("roms_dir", "mame.exe", False),
    ("mame_executable", "mame.exe", True), ("mame_executable", "Games", False),
])
def test_a_dropped_file_never_fills_a_folder_box(monkeypatch, tmp_path, key, dropped, taken):
    (tmp_path / "Games").mkdir()
    (tmp_path / "mame.exe").write_text("x")
    app = _process_gui(monkeypatch)
    app._flash_validation = Mock()
    var = _Value("before")
    app._take_dropped_path(str(tmp_path / dropped), var, key, "The box")
    assert var.get() == (str(tmp_path / dropped) if taken else "before")
    assert app._flash_validation.called is not taken


def test_setup_opens_the_folder_of_an_intro_video_that_is_not_there_yet(monkeypatch, tmp_path):
    app = _process_gui(monkeypatch)
    app._open_path = Mock()
    app._open_setup_path(_Value(str(tmp_path / "Intro.mp4")), "intro_video_target")
    assert app._open_path.call_args[0][0] == tmp_path
    app._open_setup_path(_Value("mame.exe"), "mame_executable")     # a program on PATH
    assert app._open_path.call_args[0][0] == Path("mame.exe")


@pytest.mark.parametrize("cleared", ["screenscraper_pass", "screenscraper_devid", "thegamesdb_key"])
def test_test_credentials_tests_a_cleared_field_as_blank(monkeypatch, config_home, cleared):
    flags = {"screenscraper_pass": "--ss-pass", "screenscraper_devid": "--ss-devid", "thegamesdb_key": "--tgdb-key"}
    app = _setup_gui(monkeypatch, config_home, screenscraper_user="me", screenscraper_pass="made-up",
                     screenscraper_devid="dev", screenscraper_devpassword="made-up", thegamesdb_key="made-up")
    app._cred_test_btn = Mock()
    app._run_cli = Mock(return_value=True)
    app._setup_vars[cleared].set("")
    app._test_credentials()
    args = app._run_cli.call_args[0][1]
    assert args[args.index(flags[cleared]) + 1] == ""

    for key in ("screenscraper_user", "screenscraper_pass", "thegamesdb_key"):
        app._setup_vars[key].set("")
    app._test_credentials()
    app._run_cli.call_args[1]["on_complete"](0)
    assert "nothing was tested" in app._set_status.call_args[0][0]


def test_opening_setup_shows_what_was_saved_elsewhere(monkeypatch, config_home):
    from spindoctor.config import load_config, save_config

    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games", mame_executable="C:/mame.exe")
    migrated = load_config()
    migrated.roms_dir, migrated.mame_executable = "E:/Games", "E:/mame.exe"
    save_config(migrated)
    app._setup_vars["mame_executable"].set("D:/mame.exe")  # typed, not saved
    app._tab_base_names = ["Setup"]
    app._nb = SimpleNamespace(index=lambda _which: 0)
    app._ensure_page_built = Mock()
    app._when_shown("Setup", app._refresh_setup_form)

    app._on_tab_changed()

    assert app._setup_vars["roms_dir"].get() == "E:/Games"
    assert app._setup_vars["mame_executable"].get() == "D:/mame.exe"


def test_gui_never_saves_over_a_config_it_cant_read(monkeypatch, config_home):
    """Closing the window saves its size, and every save writes all settings."""
    from spindoctor import config

    app = _setup_gui(monkeypatch, config_home, roms_dir="C:/Games")
    broken = '{"roms_dir": "C:/Games",}'
    config.CONFIG_FILE.write_text(broken, encoding="utf-8")

    app._setup_vars["mame_executable"].set("D:/mame.exe")
    app._save_setup()
    assert config.CONFIG_FILE.read_text(encoding="utf-8") == broken
    assert app.messagebox.showerror.call_args.args[0] == "Could not save config"
    assert app._setup_vars["mame_executable"].get() == "D:/mame.exe"

    app.root = Mock()
    app.root.geometry.return_value = "800x600+10+10"
    app._on_close()
    app.root.destroy.assert_called_once()
    assert config.CONFIG_FILE.read_text(encoding="utf-8") == broken


def test_gui_says_at_start_that_the_settings_cant_be_read(monkeypatch, config_home):
    from spindoctor import config

    app = _setup_gui(monkeypatch, config_home)
    config.CONFIG_FILE.write_text('{"roms_dir": "C:/Games",}', encoding="utf-8")
    app._tab_base_names = ["Diagnostics", "Setup"]
    app._nb = SimpleNamespace(select=Mock())
    app._startup_health_checks()
    assert "line 1, column" in app.messagebox.showerror.call_args.args[1]
    app._nb.select.assert_called_once_with(1)


@pytest.mark.parametrize("args", [
    ["config", "verify-credentials", "--ss-user", "me", "--ss-pass", "hunter2", "--ss-devpassword", "hunter2",
     "--tgdb-key=hunter2"],
    ["config", "set", "thegamesdb_key", "hunter2"],
    ["config", "set", "screenscraper_pass", "--", "-hunter2"],
    # Typed in the Console, with a slip or without quotes.
    ["config", "set", "screenscraper_pass=hunter2"],
    ["config", "set", "screenscraper_pass=hunter2", "word"],
    ["config", "set", "ScreenScraper_Pass", "hunter2"],
    ["config", "set", "screenscraper-pas", "hunter2"],
    ["config", "set", "screenscraper_pass hunter2"],
    ["config", "thegamesdb_key", "hunter2"],
    ["config", "set", "thegamesdb_key", "my", "hunter2"],
    ["config", "verify-credentials", "--ss-pas", "hunter2"],
    ["config", "verify-credentials", "--SS-PASS=hunter2"],
    ["config", "verify-credentials", "--ss-dev", "hunter2"],
    ["config", "verify-credentials", "--ss-password", "my", "hunter2", "--json"],
    ["--tgdb-key=hunter2"],
])
def test_passwords_and_keys_stay_out_of_everything_a_run_shows(monkeypatch, tmp_path, args):
    started = []
    app = _process_gui(monkeypatch)
    proc = _FakeProc()
    proc.stdout = io.StringIO(f"Error: Got unexpected extra arguments ({' '.join(args)})\nand {args[-1]!r}\n")
    monkeypatch.setattr(gui.subprocess, "Popen", lambda argv, **_k: started.append(argv) or proc)

    assert app._run_cli("spindoctor", args)

    assert started[0][-len(args):] == args  # the command itself gets the real ones
    reader = gui.threading.Thread.call_args.kwargs
    reader["target"](*reader["args"])
    printed = [app._line_queue.get() for _ in range(app._line_queue.qsize())]
    assert "Got unexpected extra arguments" in printed[0] and "hunter2" not in "".join(map(str, printed))
    assert "hunter2" not in app._run_label
    record = app._run_history[-1]
    shown = [record.argv_str, record.joined_output(), record.command_slug,
             gui._default_run_log_filename(record), repr(app._append_output.call_args_list),
             repr(app._set_status.call_args_list)]
    assert "hunter2" not in "".join(shown)
    assert "***" in record.argv_str


@pytest.mark.parametrize("args", [
    ["config", "verify-credentials", "--ss-user", "me", "--ss-devid", "dev", "--json"],
    ["config", "set", "screenscraper_user", "me"],
    ["config", "set", "roms_dir", "C:\\Games"],
    ["enable", "Sega Pass", "-s", "SNES", "--themes", "x"],
])
def test_what_isnt_a_password_still_shows(args):
    assert gui._hide_secrets(args) == (args, [])


def test_no_other_option_counts_as_a_mistyped_password():
    from spindoctor.cli import cli

    def options(command):
        own = {opt for param in command.params for opt in param.opts if opt.startswith("-")}
        return own.union(*map(options, getattr(command, "commands", {}).values()))

    assert {opt for opt in options(cli) if gui._names_a_secret(opt)} == {
        "--ss-pass", "--ss-devpassword", "--tgdb-key"}


# ─── Shared by every page: wheel, closing, errors, results, and refreshing ───

def test_the_wheel_over_a_dropdown_or_number_box_scrolls_the_page(monkeypatch):
    # It stepped the value: scrolling a page turned a preset into another
    # command, and picked another system in the sidebar.
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.geometry("960x540")
        app.root.update()
        app._select_page("Custom Wheels")
        app.root.update()
        container = app._nb.nametowidget(app._nb.select())
        canvas = next(w for w in container.winfo_children() if w.winfo_class() == "Canvas")
        boxes = [w for w in _descendants(app.root) if w.winfo_class() in ("TCombobox", "TSpinbox")]
        assert {w.winfo_class() for w in boxes} == {"TCombobox", "TSpinbox"}
        for box in boxes:
            if box.winfo_class() == "TCombobox":
                box["values"] = ("one", "two", "three")
                box.set("two")
            before = box.get()
            for delta in (-120, 120):
                box.event_generate("<MouseWheel>", delta=delta)
            for button in (4, 5):
                box.event_generate(f"<Button-{button}>")
            assert box.get() == before, box
        canvas.yview_moveto(0)
        box = next(w for w in _descendants(container) if w.winfo_class() == "TCombobox")
        box.event_generate("<MouseWheel>", delta=-240)
        app.root.update()
        assert canvas.yview()[0] > 0
    finally:
        app.root.destroy()


def _running_gui(monkeypatch):
    """A `_process_gui` whose commands start and finish without a real process."""
    app = _process_gui(monkeypatch)
    app.started = Mock(side_effect=lambda *_a, **_k: _FakeProc())
    monkeypatch.setattr(gui, "resolve_cli_command", lambda binary: [binary])
    monkeypatch.setattr(gui.subprocess, "Popen", app.started)
    return app


def _closing_gui(monkeypatch, config_home, answer):
    app = _setup_gui(monkeypatch, config_home, mame_executable="C:/mame.exe")
    app.root = Mock()
    app.root.geometry.return_value = "800x600+10+10"
    app.messagebox.askyesno = Mock(return_value=answer)
    return app


@pytest.mark.parametrize("answer", [True, False])
def test_closing_asks_before_it_loses_changes(monkeypatch, config_home, answer):
    app = _closing_gui(monkeypatch, config_home, answer)
    app._setup_vars["mame_executable"].set("D:/mame.exe")
    app._mm_dirty = True
    app._gwm_dirty, app._gwm_loaded_system, app._gwm_drafts = True, "MAME", {"Atari 2600": []}
    app._ws_pending, app._ws_rows = {"nes": "first"}, [SimpleNamespace(name="NES")]
    app._on_close()
    message = app.messagebox.askyesno.call_args.args[1]
    assert "Setup: 1 field\n" in message
    assert "main menu" in message and "where NES starts" in message
    assert "the game order of Atari 2600, MAME" in message
    assert app.root.destroy.called is answer


@pytest.mark.parametrize("state,shown", [
    (dict(_proc=SimpleNamespace(poll=lambda: None, terminate=Mock()), _run_label="spindoctor migrate"),
     "spindoctor migrate"),
    (dict(_mm_save_running=True), "Saving Main Menu.xml"),
    (dict(_file_job="Applying a theme pack"), "Applying a theme pack"),
])
def test_closing_asks_while_files_are_being_changed(monkeypatch, config_home, state, shown):
    app = _closing_gui(monkeypatch, config_home, False)
    for name, value in state.items():
        setattr(app, name, value)
    app._on_close()
    assert f"Still running: {shown}\n" in app.messagebox.askyesno.call_args.args[1]
    app.root.destroy.assert_not_called()
    if "_proc" in state:
        state["_proc"].terminate.assert_not_called()


def test_closing_with_nothing_to_lose_does_not_ask(monkeypatch, config_home):
    app = _closing_gui(monkeypatch, config_home, False)
    app._on_close()
    app.messagebox.askyesno.assert_not_called()
    app.root.destroy.assert_called_once()


def test_a_job_of_the_window_itself_blocks_a_command(monkeypatch):
    app = _running_gui(monkeypatch)
    app._file_job = "Applying a theme pack"
    assert app._run_cli("spindoctor", ["theme-apply", "--undo", "latest"]) is False
    assert "Applying a theme pack" in app.messagebox.showinfo.call_args.args[1]
    app.started.assert_not_called()


def test_an_error_in_a_click_is_shown_once(monkeypatch, capsys):
    app = _process_gui(monkeypatch)
    app.root = Mock()
    app._status_var = _Value()
    error = ValueError("broken button")
    for _ in range(3):   # a resize can repeat it many times a second
        app._show_unexpected_error(ValueError, error, None)
    assert len(app._run_history) == 1
    assert app._run_history[0].tag() == "failed"
    assert "ValueError: broken button" in app._run_history[0].joined_output()
    assert "ValueError: broken button" in capsys.readouterr().err


def test_a_page_that_cannot_be_built_says_why_and_can_be_tried_again(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        inner = app.ttk.Frame(app.root)
        tries = []

        def build(parent):
            tries.append(1)
            if len(tries) == 1:
                raise OSError("the drive is gone")
            return app.ttk.Frame(parent)

        app._lazy_pages["Extra"] = (inner, build)
        app._ensure_page_built("Extra")
        assert any("the drive is gone" in str(w.cget("text")) for w in _descendants(inner)
                   if w.winfo_class() == "TLabel")
        assert "the drive is gone" in app._run_history[-1].joined_output()
        next(w for w in _descendants(inner) if w.winfo_class() == "TButton").invoke()
        assert len(tries) == 2
        assert "Extra" not in app._lazy_pages
        assert not [w for w in _descendants(inner) if w.winfo_class() == "TButton"]

        # A click that fails goes the same way.
        app.root.after(0, lambda: 1 / 0)
        app.root.update()
        assert "ZeroDivisionError" in app._run_history[-1].joined_output()
    finally:
        app.root.destroy()


def test_the_window_opens_when_the_settings_file_is_locked(monkeypatch):
    from spindoctor.config import Config

    first = []

    def load_config():
        if not first:
            first.append(1)
            raise PermissionError("in use by another program")
        return Config()

    monkeypatch.setattr(gui, "load_config", load_config)
    app, _tk = _build_gui_for_test(monkeypatch)
    app.root.destroy()


@pytest.mark.parametrize("args,rc,stopped,tag,status", [
    (["curate", "--all"], 0, False, "preview", "preview done"),
    (["curate", "--all", "--apply"], 0, False, "done", "— done"),
    (["curate", "--all"], 1, False, "failed", "(exit code 1)"),
    (["curate", "--all"], -15, True, "stopped", "stopped"),
    (["curate", "--all", "--apply"], 1, True, "stopped", "stopped"),
    (["doctor"], 2, False, "found problems", "found problems"),
    (["test", "--all", "--apply"], 2, False, "found problems", "found problems"),
    (["doctor"], 1, False, "failed", "(exit code 1)"),
    (["audit"], 2, False, "failed", "(exit code 2)"),
])
def test_a_run_ends_with_what_happened(monkeypatch, args, rc, stopped, tag, status):
    app = _running_gui(monkeypatch)
    app._run_cli("spindoctor", args)
    app._stop_requested = stopped
    app._on_proc_done(gui._DoneMarker(rc, None, app._proc))
    record = app._run_history[-1]
    assert record.tag() == tag
    assert any(status in str(call) for call in app._set_status.call_args_list)
    # Some previews save a list or a report, so it can't say that nothing was written.
    assert "nothing was written" not in record.joined_output()
    assert ("turn on Apply changes" in record.joined_output()) is (tag == "preview")


@pytest.mark.parametrize("args", [["doctor", "--nope"], ["docter"], ["audit", "--system", "Old", "Console"]])
def test_a_mistyped_command_is_a_failure_not_a_finding_or_a_dry_run(monkeypatch, args):
    app = _running_gui(monkeypatch)
    app._run_cli("spindoctor", args)
    _end_step(app, "\nUsage: spindoctor [OPTIONS]\nError: No such option or command\n", 2)
    record = app._run_history[-1]
    assert record.tag() == "failed" and record.dry_run is None
    assert "Nothing ran" in record.joined_output() and "needs quotes" in record.joined_output()


@pytest.mark.parametrize("args, output, rc, says", [
    (["config", "init"], "ROMs directory: Aborted!\n", 1, "Setup page"),
    (["mainmenu", "edit"], "\nAborted.\n", 0, "Systems page"),
    (["ignore", "clear"], "Clear all ignore entries? [y/N]: Aborted!\n", 1, "add --yes"),
    (["curate", "--all", "--action", "delete", "--apply"], "Continue? [y/N]: Aborted!\n", 1, "add --yes"),
    (["find-orphan-media", "--all", "--apply"], "Delete? [y/N]: Aborted!\n", 1, "add --yes"),
    (["rename"], "Aborted: the ROM is in use\n", 1, ""),
])
def test_a_command_that_wanted_an_answer_says_what_to_do(monkeypatch, args, output, rc, says):
    """They only ended with "Aborted!"."""
    app = _running_gui(monkeypatch)
    app._run_cli("spindoctor", args)
    _end_step(app, output, rc)
    text = app._run_history[-1].joined_output()
    assert ("asks a question" in text) is bool(says) and says in text


def test_the_commands_that_need_yes_have_it():
    from spindoctor.cli import cli

    for name in gui._ASKS_WITHOUT_YES:
        command = cli
        for word in name.split():
            command = command.commands[word]
        assert any("--yes" in p.opts for p in command.params), name


def test_commands_are_told_the_width_of_the_output_panel(monkeypatch):
    app = _running_gui(monkeypatch)
    app._px = lambda n: n
    app._output = SimpleNamespace(winfo_width=lambda: 1016)
    app._named_font = lambda _name: SimpleNamespace(measure=lambda _c: 10)
    app._run_cli("spindoctor", ["stats"])
    env = app.started.call_args.kwargs["env"]
    assert env["COLUMNS"] == "100"
    assert env["SPINDOCTOR_PROGRESS"] == "lines"


def _rename_in(path, old, new):
    text = path.read_text(encoding="utf-8")
    assert f'name="{old}"' in text
    path.write_text(text.replace(f'name="{old}"', f'name="{new}"'), encoding="utf-8")


def test_lists_and_folders_follow_a_command_or_a_setup_save(monkeypatch, tmp_path, config_home):
    from spindoctor import config, mainmenu
    from tests.harness.cabinet import build_cabinet, write_config

    cab = build_cabinet(tmp_path / "Cab")
    before, after = str(tmp_path / "Backups"), str(tmp_path / "New backups")
    write_config(cab, backup_dir=before)
    monkeypatch.setattr(gui, "CONFIG_FILE", config.CONFIG_FILE)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app.root.update()
        monkeypatch.setattr(app, "_run_background", _run_now)
        app._refresh_systems()
        app._mm_refresh()
        app._gwm_system_var.set("MAME")
        app._gwm_load()
        names = [row["name"] for row in app._gwm_data]
        gone, kept = names[0], names[1]
        app._gwm_tree.selection_set("2")
        app.root.update()
        menu = [row["system"] for row in app._mm_data]
        typed, followed = app._scrub_backup_var, app._backup_target_var
        assert followed.get() == before
        typed.set("D:/Mine")

        database = cab.hyperspin / "Databases" / "MAME" / "MAME.xml"
        _rename_in(database, gone, "zz renamed")
        cfg = config.load_config()
        main_menu = mainmenu.load_main_menu(cfg)
        mainmenu.remove_system(main_menu, menu[-1])
        mainmenu.save_main_menu(main_menu, cfg)
        cfg.backup_dir = after
        config.save_config(cfg)
        app._reload_changed_views()

        assert [row["system"] for row in app._mm_data] == menu[:-1]
        assert [row["name"] for row in app._gwm_data] == ["zz renamed"] + names[1:]
        assert app._gwm_data[app._gwm_selected_index()]["name"] == kept
        assert app._rename_game_var.get() == kept
        assert followed.get() == after
        assert typed.get() == "D:/Mine"

        # Empty means every game on these two, so a game that is gone keeps its name.
        for system_var, combo, game_var in [
                (app._meta_system_var, app._meta_game_combo, app._meta_game_var),
                (app._uc_system_var, app._uc_game_combo, app._uc_game_var)]:
            system_var.set("MAME")
            combo["values"] = [*combo["values"][:1], "zz renamed"]
            game_var.set("zz renamed")
        app._gwm_tree.selection_set("1")
        app.root.update()
        assert app._rename_game_var.get() == "zz renamed"
        _rename_in(database, "zz renamed", "zz again")
        app._reload_changed_views()
        app.root.update()
        # Not the next game in the list: that one would be renamed instead.
        assert app._rename_game_var.get() == "" and app._gwm_selected_index() == -1
        for combo, game_var in [(app._meta_game_combo, app._meta_game_var),
                                (app._uc_game_combo, app._uc_game_var)]:
            assert "zz again" in combo["values"] and "zz renamed" not in combo["values"]
            assert game_var.get() == "zz renamed"
        _rename_in(database, "zz again", "zz renamed")
        app._reload_changed_views()

        # A choice made for the selected wheels and not applied yet stays.
        app._ws_refresh()
        row = next(row for row in app._ws_rows if row.path is not None)
        picked = row.name
        app._mm_pick_rows([picked])
        app.root.update()
        chosen = "last" if row.mode != "last" else "random"
        app._ws_choose(chosen)
        main_menu = mainmenu.load_main_menu(config.load_config())
        mainmenu.remove_system(main_menu, app._ws_rows[-1].name)
        mainmenu.save_main_menu(main_menu, config.load_config())
        app._reload_changed_views()
        app.root.update()
        assert app._mm_picked() == [picked]
        assert app._ws_pending == {picked.lower(): chosen}

        # A settings file that can't be read gives the defaults: nothing is emptied.
        saved = config.CONFIG_FILE.read_text(encoding="utf-8")
        before = (list(app._mm_data), list(app._gwm_data), followed.get())
        config.CONFIG_FILE.write_text('{"roms_dir": "C:/Games",}', encoding="utf-8")
        app._reload_changed_views()
        assert (list(app._mm_data), list(app._gwm_data), followed.get()) == before
        config.CONFIG_FILE.write_text(saved, encoding="utf-8")

        # Nothing of the old folders stays listed once they are gone from Setup.
        app._select_page("LEDBlinky")
        app._color_tree.insert("", "end", iid="Old color")
        cfg = config.load_config()
        cfg.ledblinky_dir = str(tmp_path / "No colors here")
        config.save_config(cfg)
        app._reload_changed_views()
        assert app._color_tree.get_children() == ()
        assert app._led_game_lwa_var.get() == gui._LED_NO_CHANGE

        # An order that isn't saved yet stays.
        app._gwm_data.reverse()
        app._gwm_dirty = app._mm_dirty = True
        unsaved = list(app._gwm_data)
        _rename_in(database, "zz renamed", gone)
        app._reload_changed_views()
        assert app._gwm_data == unsaved
    finally:
        app.root.destroy()


def test_the_color_list_keeps_the_picked_row_and_follows_its_file(monkeypatch, config_home, tmp_path):
    """A preview emptied the selection, so Apply asked for a color again. And a
    brightness change or a restore showed the old colors until a restart."""
    from spindoctor import config

    led = tmp_path / "LEDBlinky"
    led.mkdir()
    palette = led / "Color-RGB.ini"
    palette.write_text("[Colors]\nRed=48,0,0\n007=0,48,0\nRed=1,1,1\n", encoding="utf-8")
    cfg = config.Config(ledblinky_dir=str(led))
    config.save_config(cfg)
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._load_led_cute_themes = Mock()
        app._run_background = lambda work, on_done, _on_error: on_done(work())
        app.root.update()
        app._select_page("LEDBlinky")
        app.root.update()
        tree = app._color_tree
        ran = []
        app._run_cli = lambda _binary, args, on_complete=None: (ran.append(args), on_complete and on_complete(0))
        tree.selection_set("007")
        app.root.update()
        assert app._color_new_name_var.get() == "007"
        app._color_new_name_var.set("Lime")
        app._run_color_edit()                                       # a preview
        app.root.update()
        assert tree.selection() == ("007",) and app._color_new_name_var.get() == "Lime"
        palette.write_text("[Colors]\nRed=48,0,0\nLime=0,48,0\n", encoding="utf-8")
        app._global_apply_var.set(True)
        app._run_color_edit()
        app.root.update()
        assert ran[1] == ran[0] + ["--apply"]
        assert tree.selection() == ("Lime",) and tree.get_children() == ("Red", "Lime")

        # Another command changed the file.
        palette.write_text("[Colors]\nRed=24,0,0\nLime=0,24,0\n", encoding="utf-8")
        app._show_new_folders(config.load_config())
        assert str(tree.set("Lime", "g")) == "24" and tree.selection() == ("Lime",)

        palette.unlink()
        app._show_new_folders(config.load_config())
        assert tree.get_children() == ()
        assert app._color_table._empty.cget("text") == "No colors: the LEDBlinky folder has no Color-RGB.ini."
        app._run_color_edit()
        assert len(ran) == 2
    finally:
        app.root.destroy()


def test_lists_are_read_again_after_a_write_not_after_a_preview(monkeypatch):
    app = _running_gui(monkeypatch)
    app._reload_changed_views = Mock()
    for args, rc, reloads in [(["curate", "--all"], 0, 0), (["curate", "--all", "--apply"], 1, 1)]:
        app._run_cli("spindoctor", args)
        app._on_proc_done(gui._DoneMarker(rc, None, app._proc))
        assert app._reload_changed_views.call_count == reloads, args


def test_lists_wait_until_an_open_dropdown_is_closed(monkeypatch):
    # Tk picks by position from the list it opened with: refilled meanwhile,
    # a click took the game next to it.
    app = _process_gui(monkeypatch)
    app._current_system_combo = object()
    later = []
    app.root = SimpleNamespace(after=lambda _ms, fn, *args: later.append(lambda: fn(*args)))
    app._dropdown_open = Mock(side_effect=[True, True, False])
    app._run_background = lambda _work, on_done, _on_error: on_done(
        (None, ([], set()), None, None, {}))
    app._lazy_pages = {"Systems": None, "Games": None}
    app._system_scan = ((), frozenset())
    app._show_game_names, app._show_new_folders = Mock(), Mock()
    app._reload_changed_views()
    later.pop()()
    app._show_game_names.assert_not_called()
    later.pop()()
    app._show_game_names.assert_called_once()
    assert not later


def test_an_open_dropdown_is_noticed(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._select_page("Games")
        app.root.update()
        assert not app._dropdown_open()
        combo = app._current_system_combo
        combo["values"] = ("one", "two")
        app.root.tk.call("ttk::combobox::Post", combo)
        app.root.update()
        if not combo.instate(["pressed"]):
            pytest.skip("this desktop doesn't open dropdowns from a script")
        assert app._dropdown_open()
        app.root.tk.call("ttk::combobox::Unpost", combo)
        app.root.update()
        assert not app._dropdown_open()
    finally:
        app.root.destroy()


def test_a_saved_order_is_not_called_unsaved_after_another_system_is_picked(monkeypatch):
    app = _running_gui(monkeypatch)
    app.messagebox.askyesno = Mock(return_value=True)
    app._global_apply_var = _Value(True)
    rows = [{"name": "b", "description": ""}, {"name": "a", "description": ""}]
    app._gwm_loaded_system, app._gwm_data, app._gwm_dirty, app._gwm_drafts = "MAME", rows, True, {}
    app._gwm_save_order()
    # Picking another system while it is being saved keeps the order aside.
    app._gwm_drafts["MAME"] = rows
    app._gwm_loaded_system, app._gwm_data, app._gwm_dirty = "Atari 2600", [], False
    app._on_proc_done(gui._DoneMarker(0, app._proc_on_complete, app._proc))
    assert app._unsaved_changes() == []


# ─── Maintenance: nothing goes that wasn't shown and confirmed ───────────────


def _maintenance_gui(monkeypatch, config_home, apply_on, answer=True):
    app = _setup_gui(monkeypatch, config_home)
    app.messagebox.askyesno = Mock(return_value=answer)
    app._global_apply_var = _Value(apply_on)
    app._flash_validation = Mock()
    app._run_cli = Mock(return_value=True)
    return app


@pytest.mark.parametrize("apply_on, answer, sent", [(False, True, False), (True, False, None), (True, True, True)])
def test_archiving_follows_apply_and_sends_only_checked_files(
        monkeypatch, config_home, tmp_path, apply_on, answer, sent):
    """The window deleted ROMs with Apply changes off."""
    app = _maintenance_gui(monkeypatch, config_home, apply_on, answer)
    app._refresh_curate_undo = Mock()
    going = tmp_path / "Rally (Europe).nes"
    win = Mock()
    listed = []
    app._run_cli.side_effect = lambda _binary, args, on_complete: listed.append(
        Path(args[-1]).read_text(encoding="utf-8-sig")) or on_complete(0) or True

    app._archive_copies(win, ["curate", "--system", "NES", "--prefer-revision", "latest"], [going])
    assert app.messagebox.askyesno.called is apply_on
    if sent is None:
        app._run_cli.assert_not_called()
        return
    assert not apply_on or "moves 1 file into" in app.messagebox.askyesno.call_args.args[1]
    args = app._run_cli.call_args.args[1]
    assert args[:-1] == ["curate", "--system", "NES", "--prefer-revision", "latest",
                         *(["--yes", "--apply"] if sent else []), "--files-from"]
    assert listed == [str(going)] and not Path(args[-1]).exists()
    assert win.destroy.called is sent


def _copies(tmp_path, system, *names):
    from spindoctor.config import Config, save_config

    for name in names:
        rom = tmp_path / "roms" / system / name
        rom.parent.mkdir(parents=True, exist_ok=True)
        rom.write_text(f'FILE "{rom.stem}.bin" BINARY\n' if rom.suffix == ".cue" else "x", encoding="utf-8")
    save_config(Config(roms_dir=str(tmp_path / "roms")))
    return tmp_path / "roms" / system


def _open_copies(app):
    """The window with the extra copies: itself, its list, and the rows that can go."""
    app._run_background = _run_now
    app._show_extra_copies()
    win = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
    tree = next(w for w in _all_widgets(win) if w.winfo_class() == "Treeview")
    return win, tree, [row for row in tree.get_children() if tree.set(row, "_check")]


def test_an_extra_copy_that_was_unchecked_stays_the_next_time_too(monkeypatch, config_home, tmp_path):
    """The page's own button archived a game that was unticked in the preview."""
    from spindoctor.config import load_config

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        roms = _copies(tmp_path, "Sony PlayStation", *(
            f"Rally ({region}).{ext}" for region in ("USA", "Europe") for ext in ("cue", "bin")))
        app._curate_system_var.set("Sony PlayStation")

        win, tree, rows = _open_copies(app)
        assert [tree.set(row, "what") for row in rows] == ["Goes", "Goes"] and len(tree.get_children()) == 4
        tree.selection_set(tree.get_children()[1], rows[0])     # with the copy that stays, which has no box
        tree._spindoctor_table._space(None)
        # the whole disc game stays, not one of its files
        assert [tree.set(row, "what") for row in rows] == ["Stays, your choice"] * 2
        assert tree._spindoctor_table.checked() == []
        kept = {"Sony PlayStation": ["Rally (Europe).bin", "Rally (Europe).cue"]}
        assert load_config().curate_keep_files == kept
        win.destroy()
        win, tree, rows = _open_copies(app)
        assert [tree.set(row, "what") for row in rows] == ["Stays, your choice"] * 2
        # a second list that is open saves only what is changed in it
        app._remember_curate_choices("Sony PlayStation", {roms / "Golf (Japan).cue": False})
        assert load_config().curate_keep_files["Sony PlayStation"] == [*kept["Sony PlayStation"], "Golf (Japan).cue"]
        app._remember_curate_choices("Sony PlayStation", {roms / "Golf (Japan).cue": True})
        assert load_config().curate_keep_files == kept
        # checked again, it may go
        tree.selection_set(rows[0])
        tree._spindoctor_table._space(None)
        assert [tree.set(row, "what") for row in rows] == ["Goes", "Goes"]
        assert load_config().curate_keep_files == {}
    finally:
        app.root.destroy()


def test_the_extra_copies_of_all_systems_are_listed_and_archived_as_shown(monkeypatch, config_home, tmp_path):
    """All systems went without a list."""
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        nes = _copies(tmp_path, "NES", "Golf (USA).nes", "Golf (Japan).nes")
        snes = _copies(tmp_path, "SNES", "Kart (USA).sfc", "Kart (Europe).sfc")
        app._curate_all_var.set(True)
        app.messagebox = SimpleNamespace(askyesno=Mock(return_value=True))
        sent = []
        app._run_cli = lambda _program, args, on_complete=None: sent.append(
            (args[:-1], Path(args[-1]).read_text(encoding="utf-8-sig").splitlines())) or True
        win, tree, rows = _open_copies(app)
        assert [tree.set(row, "file").strip() for row in tree.get_children()] == [
            "golf  (NES)", "Golf (USA).nes", "Golf (Japan).nes", "kart  (SNES)", "Kart (USA).sfc", "Kart (Europe).sfc"]
        tree.selection_set(rows[0])
        tree._spindoctor_table._space(None)
        app._global_apply_var.set(True)
        _button(win, "Archive 1 checked file").invoke()
        assert sent == [(["curate", "--all", "--prefer-revision", "latest", "--yes", "--apply", "--files-from"],
                         [str(snes / "Kart (Europe).sfc")])] and nes.is_dir()
    finally:
        app.root.destroy()


def test_the_region_order_is_kept_as_it_was_set(monkeypatch, config_home):
    from spindoctor.config import load_config

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        assert app._curate_line.cget("text") == "Keep first: USA, World, Europe, Japan."
        assert "--regions" not in app._curate_options()

        def change(*buttons, region=""):
            app._show_curate_order()
            win = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
            tree = next(w for w in _all_widgets(win) if w.winfo_class() == "Treeview")
            if region:
                tree.selection_set(region)
            for text in (*buttons, "Use these"):
                _button(win, text).invoke()

        change("Up", "Up", "Up", region="Japan")
        assert app._curate_line.cget("text") == "Keep first: Japan, USA, World, Europe."
        assert app._curate_options()[-2:] == ["--regions", "Japan"]
        assert load_config().gui_curate_regions == ["Japan"]
        change("Usual order")
        assert load_config().gui_curate_regions == [] and "--regions" not in app._curate_options()
    finally:
        app.root.destroy()


@pytest.mark.parametrize("answer", [True, False])
def test_undo_curate_names_what_comes_back(monkeypatch, config_home, answer):
    import json

    from spindoctor import curate

    monkeypatch.setattr(curate, "CURATION_DIR", config_home / "curation")
    app = _maintenance_gui(monkeypatch, config_home, False, answer)
    app.root = None
    app._run_curate_undo()
    app._run_cli.assert_not_called()
    (config_home / "curation").mkdir()
    (config_home / "curation" / "curate-20260612_101500.json").write_text(json.dumps(
        {"timestamp": "20260612_101500", "system": "SNES", "action": "archive", "moves": [{}, {}]}), encoding="utf-8")
    app._run_curate_undo()
    assert "SNES, 2 file(s) archived 2026-06-12 10:15" in app.messagebox.askyesno.call_args.args[1]
    assert [call.args for call in app._run_cli.call_args_list] == (
        [("spindoctor", ["curate", "--undo"])] if answer else [])


def test_undo_says_which_run_it_takes_back_and_can_take_one_system(monkeypatch, config_home):
    import json

    from spindoctor import curate

    monkeypatch.setattr(curate, "CURATION_DIR", config_home / "curation")
    (config_home / "curation").mkdir(parents=True)
    for stamp, system, run, files in (("20250101_144000", "NES", "one", 12), ("20250203_091500", "NES", "two", 1),
                                      ("20250203_091501", "SNES", "two", 2)):
        (config_home / "curation" / f"curate-{stamp}.json").write_text(json.dumps(
            {"timestamp": stamp, "system": system, "action": "archive", "run": run, "moves": [{}] * files}),
            encoding="utf-8")
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._run_background = _run_now
        app.messagebox = SimpleNamespace(askyesno=Mock(return_value=True))
        app._run_cli = Mock()
        app._refresh_curate_undo()
        assert app._curate_undo_btn.cget("text") == "Undo: 2 systems, 3 Feb 2025 09:15, 3 files"
        app._show_curate_runs()
        win = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
        tree = next(w for w in _all_widgets(win) if w.winfo_class() == "Treeview")
        rows = tree.get_children()
        assert [tree.item(row, "values") for row in rows] == [
            ("SNES", "3 Feb 2025 09:15", "2"), ("NES", "3 Feb 2025 09:15", "1"), ("NES", "1 Jan 2025 14:40", "12")]
        tree.selection_set(rows[2])
        _button(win, "Undo this one").invoke()
        assert "NES, 12 file(s)" in app.messagebox.askyesno.call_args.args[1]
        assert app._run_cli.call_args.args[1] == [
            "curate", "--undo", "--manifest", str(config_home / "curation" / "curate-20250101_144000.json")]
    finally:
        app.root.destroy()


def test_ignored_games_are_listed_and_several_can_be_removed(monkeypatch, config_home):
    from spindoctor.config import Config

    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        monkeypatch.setattr(gui, "load_config", lambda: Config(ignore_lists={
            "_global": ["Pixel Rally"], "NES": ["Orbit Runner (USA)", "-1 Up"], "SNES": []}))
        app._run_background = _run_now
        ran = []
        app._run_cli = lambda _program, args, on_complete=None: ran.append(args) or on_complete(0) or True
        app._chain_start, app._chain_end, app._chain_advance = lambda _n: True, lambda: None, lambda _n: None
        app._refresh_ignored()
        tree = app._ignored_table.tree
        assert [tree.item(row, "values") for row in tree.get_children()] == [
            ("-1 Up", "NES"), ("Orbit Runner (USA)", "NES"), ("Pixel Rally", "Every wheel")]
        tree.selection_set(tree.get_children())
        app._remove_ignored()
        assert ran == [["ignore", "remove", "--system", "NES", "--", "-1 Up", "Orbit Runner (USA)"],
                       ["ignore", "remove", "Pixel Rally"]]
        app._ignore_system_var.set("NES")
        app._ignore_game_var.set("Golf")
        app._add_ignored()
        assert ran[-1] == ["ignore", "add", "Golf", "--system", "NES"] and app._ignore_game_var.get() == ""
    finally:
        app.root.destroy()


_COUNTED = [{"key": "metadata-cache", "files": 1200, "bytes": 2048}, {"key": "db-backups", "files": 0, "bytes": 0},
            {"key": "backup-folder", "files": 3, "bytes": 1024}, {"key": "match-cache", "files": 0, "bytes": 0}]


@pytest.mark.parametrize("lines, older, keep, answer, kinds, sent, says", [
    ([0], "30", "", True, "metadata-cache,listxml-cache", ["--older-than", "30"],
     ["1,200 files (2.0 KB)", "Downloaded game info: 1,200", "older than 30 days"]),
    ([0, 2], "0", "5", True, "ledblinky-backups,backup-folder", ["--keep-recent", "5", "--include-unsafe"],
     ["1,203 files", "Copies in your backup folder: 3", "can't be undone", "any age", "newest 5"]),
    ([2], "30", "", False, "", None, ["3 files"]),
    ([1], "30", "", None, "", None, []),        # there are none
    ([0], "", "", None, "", None, []), ([], "30", "", None, "", None, []),
])
def test_cleanup_says_how_much_it_deletes_before_it_does(
        monkeypatch, lines, older, keep, answer, kinds, sent, says):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        groups = list(gui._CLEANUP_GROUPS)
        app._run_background = _run_now
        app._cli_json = Mock(return_value=_COUNTED)
        app.messagebox = SimpleNamespace(askyesno=Mock(return_value=answer))
        app._run_cli = Mock()
        app._global_apply_var.set(True)
        app._cleanup_older_var.set(older)
        app._cleanup_keep_var.set(keep)
        app._show_cleanup_rows([groups[line] for line in lines])
        app._run_cleanup()
        assert app.messagebox.askyesno.called is (answer is not None)
        for text in says:
            assert text in app.messagebox.askyesno.call_args.args[1]
        if sent is None:
            app._run_cli.assert_not_called()
            return
        args = app._run_cli.call_args.args[1]
        assert args[:3] == ["cleanup", "run", "--include"] and kinds in args[3]
        assert args[4:] == [*sent, "--apply", "--yes"]
        assert app._cli_json.call_args.args[0] == [
            "cleanup", "audit", *[arg for arg in sent if arg != "--include-unsafe"], "--json"]
    finally:
        app.root.destroy()


def test_single_kinds_of_files_can_be_picked_for_cleanup(monkeypatch):
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._run_cli = Mock()
        app._show_cleanup_choice()
        win = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
        table = next(w for w in _all_widgets(win) if w.winfo_class() == "Treeview")._spindoctor_table
        assert set(table.checked()) == set(gui._CLEANUP_GROUPS["Downloaded info and temporary files"])
        for kind in table.checked():
            table.set_checked(kind, False)
        table.set_checked("db-backups", True)
        _button(win, "Use these").invoke()
        page = app._cleanup_table
        assert page.checked() == ["Backups and undo records"]
        assert page.tree.set("Backups and undo records", "what") == "Backups and undo records (1 of 6 kinds)"
        app._run_cleanup()
        assert app._run_cli.call_args.args[1] == [
            "cleanup", "run", "--include", "db-backups", "--older-than", "30", "--include-unsafe"]
    finally:
        app.root.destroy()


@pytest.mark.parametrize("apply_on", [False, True])
def test_leftover_media_is_listed_and_only_what_is_checked_goes(monkeypatch, apply_on):
    """It needed a terminal, and deleted everything it found."""
    app, _tk = _build_gui_for_test(monkeypatch)
    try:
        app._run_background = _run_now
        app._cli_json = Mock(return_value=[
            {"system": "NES", "skipped": "", "videos_skipped": "",
             "files": [{"type": "wheel", "path": "/m/NES/Old.png"}, {"type": "video", "path": "/m/NES/Old.mp4"}]},
            {"system": "SNES", "skipped": "its ROM folder is missing", "videos_skipped": "", "files": []}])
        app.messagebox = SimpleNamespace(askyesno=Mock(return_value=True))
        sent = []
        app._run_cli = lambda _program, args, on_complete=None: sent.append(
            (args[:-1], Path(args[-1]).read_text(encoding="utf-8-sig"))) or True
        app._global_apply_var.set(apply_on)
        app._curate_system_var.set("NES")
        app._show_leftovers()
        assert app._cli_json.call_args.args[0] == ["find-orphan-media", "--system", "NES", "--json"]
        win = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
        next(w for w in _all_widgets(win) if w.winfo_class() == "TRadiobutton" and w.cget("text") == "All systems").invoke()
        said = " ".join(str(w.cget("text")) for w in _all_widgets(win) if w.winfo_class() == "TLabel")
        assert "Not checked: SNES (its ROM folder is missing)" in said
        tree = next(w for w in _all_widgets(win) if w.winfo_class() == "Treeview")
        tree.selection_set("/m/NES/Old.mp4")
        tree._spindoctor_table._space(None)
        _button(win, "Delete 1 checked file").invoke()
        assert sent == [(["find-orphan-media", "--all", *(["--yes", "--apply"] if apply_on else []), "--files-from"],
                         "/m/NES/Old.png")]
        assert app.messagebox.askyesno.called is apply_on
        if apply_on:
            question = app.messagebox.askyesno.call_args.args[1]
            assert "deletes 1 file for good" in question and "NES: 1" in question
    finally:
        app.root.destroy()


