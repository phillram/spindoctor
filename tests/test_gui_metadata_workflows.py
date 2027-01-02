"""Logic-only coverage for what the Metadata & Media page runs, and what it asks first."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.gui import _SpinDoctorGUI
from tests.helpers import build_nes_library
from tests.test_media_scan import PNG


class _Var:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


_OFF = ("_meta_all_games_var", "_meta_overwrite_var", "_meta_no_cache_var", "_meta_remove_orphans_var",
        "_meta_strip_variant_var", "_import_replace_var")


def _gui(apply_changes=True, *, answer=True, game="mario", **picked):
    """The page for mario on nes, as it opens. ``app.asked`` gets each question,
    answered with *answer*, and ``app.said`` each message. *picked* sets fields by
    their name without ``_meta_`` and ``_var``."""
    launched = []
    app = _SpinDoctorGUI.__new__(_SpinDoctorGUI)
    fields = {"scope": "this", "system": "nes", "game": game, "new_roms": True, "info": True, "media": True,
              "unsure": "Take the best one", "threshold": "", "source": "TheGamesDB", **dict.fromkeys(
                  ("all_games", "overwrite", "no_cache", "remove_orphans", "strip_variant"), False)}
    for name, value in {**fields, **picked}.items():
        setattr(app, f"_meta_{name}_var", _Var(value))
    app._meta_type_vars = {"wheel": _Var(True), "video": _Var(False)}
    app._meta_subset = []
    app._meta_go_btn = SimpleNamespace(configure=lambda **_options: None)
    app._global_verbose_var, app._global_apply_var = _Var(False), _Var(apply_changes)
    app._import_path_var, app._import_kind_var, app._import_action_var, app._import_replace_var = (
        _Var("media"), _Var("Every kind"), _Var("copy"), _Var(False))
    app._edit_filter_rows = []
    app._batch_edit_field_var, app._batch_edit_value_var, app._batch_edit_report_var = (
        _Var("Rating"), _Var("5"), _Var(""))
    app.asked, app.said = [], []
    app.messagebox = SimpleNamespace(askyesno=lambda _title, text: app.asked.append(text) or answer)
    app._flash_validation = app.said.append
    app._append_output = app.said.append
    app._refused_as_busy = lambda: False
    app._chain_start = lambda _total: True
    app._chain_end = app._show_meta_line = app._meta_scope_changed = lambda: None
    app._chain_advance = app._set_status = lambda _what: None

    def background(work, on_done, on_error):
        try:
            found = work()
        except Exception as exc:  # noqa: BLE001
            on_error(exc)
        else:
            on_done(found)

    def run(_program, args, on_complete=None):
        launched.append(args)
        if on_complete:
            on_complete(0)
        return True

    app._run_background, app._run_cli = background, run
    app._cli_json = lambda args, timeout=30: json.loads(CliRunner().invoke(cli, args, catch_exceptions=False).stdout)
    return app, launched


def _cabinet(tmp_path):
    """nes with three games, snes, and what SpinDoctor and HyperSpin add."""
    cfg = build_nes_library(tmp_path)
    for name in ("snes", "Favorites", "My Mix", "Toolkit", "Main Menu"):
        (cfg.databases_dir / name).mkdir()
    (cfg.databases_dir / "My Mix" / ".spindoctor-synthetic").touch()
    save_config(cfg)
    return cfg


# ─── Get what's missing ───────────────────────────────────────────────────────

@pytest.mark.parametrize("game, apply_changes, steps", [
    ("mario", True, ["update-db", "fetch-meta", "fetch-media"]),
    ("mario", False, ["update-db", "fetch-meta", "fetch-media"]),
    ("metroid", True, ["update-db", "fetch-meta", "fetch-media"]),
    ("metroid", False, ["update-db"]),      # a preview adds nothing the downloads could find
])
def test_new_games_are_added_before_they_are_looked_up(isolated_config, tmp_path, game, apply_changes, steps):
    _cabinet(tmp_path)
    app, launched = _gui(apply_changes, game=game)
    app._run_get_missing()

    assert [args[0] for args in launched] == steps
    assert all(args[1:5] == ["--system", "nes", "--game", game] for args in launched)
    assert ("looked up once they are in the database" in app.said[-1]) is not apply_changes


def test_nothing_is_replaced_removed_or_asked_about_unless_an_option_says_so(isolated_config, tmp_path):
    _cabinet(tmp_path)
    app, launched = _gui(game="")
    app._run_get_missing()
    nes = ["--system", "nes"]
    assert not app.asked and launched == [
        ["update-db", *nes, "--apply"],
        ["fetch-meta", *nes, "--auto-best", "--source", "thegamesdb", "--apply"],
        ["fetch-media", *nes, "--auto-best", "--source", "thegamesdb", "--types", "wheel", "--apply"]]


@pytest.mark.parametrize("parts, commands", [
    ({"info": False, "media": False}, [["update-db"]]),
    ({"new_roms": False, "media": False}, [["fetch-meta"]]),
    ({"new_roms": False, "info": False}, [["fetch-media"]]),
    ({"new_roms": False, "info": False, "media": False, "remove_orphans": True},
     [["update-db", "--no-add-missing", "--remove-orphans"]]),
])
def test_one_part_runs_alone_when_the_others_are_unchecked(isolated_config, parts, commands):
    app, launched = _gui(False, **parts)
    app._run_get_missing()
    parted = ("update-db", "fetch-meta", "fetch-media", "--no-add-missing", "--remove-orphans")
    assert [[arg for arg in args if arg in parted] for args in launched] == commands


@pytest.mark.parametrize("fields, says", [
    ({"new_roms": False, "info": False, "media": False}, "New ROMs, Game info, and Media"),
    ({"threshold": "80"}, "from 0 to 1"), ({"threshold": "nan"}, "from 0 to 1"),
    ({"system": ""}, "Pick a system"),
])
def test_a_run_that_cant_work_says_why(fields, says):
    app, launched = _gui(**fields)
    app._run_get_missing()
    assert not launched and says in app.said[0]


def test_media_needs_a_kind():
    """No kind checked downloaded every kind."""
    app, launched = _gui()
    app._meta_type_vars["wheel"].set(False)
    app._run_get_missing()
    assert not launched and "kind of media" in app.said[0]


@pytest.mark.parametrize("unsure, threshold, expected", [
    ("Take the best one", "", ["--auto-best"]),
    ("Leave it out", "0.9", ["--skip-ambiguous", "--threshold", "0.9"]),
])
def test_both_downloads_decide_on_unsure_matches_alike(unsure, threshold, expected):
    app, launched = _gui(new_roms=False, unsure=unsure, threshold=threshold)
    app._run_get_missing()
    for args in launched:
        assert [a for a in args if a in expected] == expected, args[0]
    assert len(launched) == 2


@pytest.mark.parametrize("setting, ticked, option", [
    (False, False, []), (False, True, ["--strip-variant-tags"]),
    (True, True, ["--strip-variant-tags"]), (True, False, ["--keep-variant-tags"])])
def test_the_strip_tags_box_decides_whatever_the_setting(isolated_config, setting, ticked, option):
    save_config(Config(strip_variant_tags_in_display_name=setting))
    app, launched = _gui(strip_variant=ticked)
    app._run_get_missing()
    assert [arg for arg in launched[0] if "variant" in arg] == option


def test_an_option_that_replaces_says_how_much_and_counts_for_one_run(isolated_config, tmp_path):
    """Left on, it replaced edited values in every later run."""
    cfg = _cabinet(tmp_path)
    (cfg.media_dir / "nes" / "Images" / "Wheel" / "contra.png").unlink()
    (Path(cfg.roms_dir) / "nes" / "zelda.nes").unlink()
    options = {"all_games": True, "overwrite": True, "no_cache": True, "remove_orphans": True}

    app, launched = _gui(answer=False, game="", **options)
    app._run_get_missing()
    says = app.asked[0]
    assert not launched and "nes, all games" in says
    assert "info of up to 3 games" in says and "up to 2 media files" in says and "2 wheel" in says
    assert "Asks the sources again for up to 3 games" in says and "Removes 1 game with no ROM" in says and "zelda" in says
    assert app._meta_overwrite_var.get()        # No leaves them for another try

    app, launched = _gui(game="", **options)
    app._run_get_missing()
    assert ["--remove-orphans" in launched[0], "--all-games" in launched[1], "--overwrite" in launched[2],
            *("--no-cache" in args for args in launched[1:])] == [True] * 5
    assert not any(getattr(app, name).get() for name in _OFF)

    app, launched = _gui(False, game="", **options)
    app._run_get_missing()
    assert not app.asked and len(launched) == 3 and app._meta_overwrite_var.get()   # a preview changes nothing


def test_a_run_that_replaces_still_asks_when_it_cant_be_counted():
    app, launched = _gui(answer=False, overwrite=True)

    def broken(*_args, **_options):
        raise ValueError("no answer")

    app._cli_json = broken
    app._run_get_missing()
    assert not launched and "couldn't be counted" in app.asked[0] and "mario on nes" in app.asked[0]


def test_chosen_systems_run_one_after_another_as_they_were_started(isolated_config, tmp_path):
    """Merged wheels have no games of their own, and stopped the run. Apply, or
    another option, switched while the first system runs is for the next run."""
    _cabinet(tmp_path)
    app, launched = _gui(game="", scope="chosen", new_roms=False, media=False)
    app._meta_subset = ["Favorites", "nes", "My Mix", "snes"]
    run = app._run_cli

    def run_then_switch(program, args, on_complete=None):
        app._global_apply_var.set(False)
        app._meta_threshold_var.set("0.1")
        return run(program, args, on_complete=on_complete)

    app._run_cli = run_then_switch
    app._run_get_missing()
    assert "covers 2 systems: nes, snes" in app.asked[0] and "Nothing you have is replaced" in app.asked[0]
    assert launched == [["fetch-meta", "--system", name, "--auto-best", "--source", "thegamesdb", "--apply"]
                        for name in ("nes", "snes")]


def test_all_systems_are_named_before_a_run_that_writes(isolated_config, tmp_path):
    _cabinet(tmp_path)
    for apply_changes, answer in ((True, False), (True, True), (False, False)):
        app, launched = _gui(apply_changes, answer=answer, game="", scope="all")
        app._run_get_missing()
        assert ["2 systems: nes, snes" in text for text in app.asked] == [True] * apply_changes
        assert [args[1] for args in launched] == ["--all"] * (3 if answer or not apply_changes else 0)


@pytest.mark.parametrize("configured, shown, passed", [
    ("auto", "Automatic", "both"),
    ("both", "Automatic", "both"),
    ("thegamesdb", "TheGamesDB", "thegamesdb"),
    ("launchbox, thegamesdb", "LaunchBox, then TheGamesDB", "launchbox,thegamesdb"),
    ("libretro,arcadedb", "libretro,arcadedb", "libretro,arcadedb"),
])
def test_the_source_box_follows_the_default_source(configured, shown, passed):
    values = {"untouched": _Var("Automatic"), "picked": _Var("LaunchBox")}
    app, launched = _gui(new_roms=False)
    app._backup_dir_boxes, app._lazy_pages = [], {"Systems", "Intro Video", "LEDBlinky"}
    app._source_boxes = [[var, "Automatic"] for var in values.values()]
    app._show_new_folders(Config(default_metadata_source=configured))
    assert [var.get() for var in values.values()] == [shown, "LaunchBox"]

    app._meta_source_var = values["untouched"]
    app._run_get_missing()
    assert [args[args.index("--source") + 1] for args in launched] == [passed] * 2


def test_systems_to_pick_leave_out_what_has_no_games_of_its_own(isolated_config, tmp_path):
    """"Select all" included Favorites, where the run then stopped."""
    assert _SpinDoctorGUI._systems_to_scrape(_cabinet(tmp_path)) == ["nes", "snes"]


# ─── the other sections ───────────────────────────────────────────────────────

@pytest.mark.parametrize("game", ["mario", ""])
@pytest.mark.parametrize("run", ["_run_theme_fill", "_run_theme_default", "_run_import"])
def test_a_run_that_ignores_the_picked_game_asks_first(tmp_path, run, game):
    for apply_changes, answer in ((True, False), (True, True), (False, False)):
        app, launched = _gui(apply_changes, answer=answer, game=game)
        app._import_path_var.set(str(tmp_path))
        getattr(app, run)()
        asks = bool(game) and apply_changes
        assert ["all of nes" in text and "mario" in text for text in app.asked] == [True] * asks
        assert len(launched) == (answer or not asks)


def test_a_folder_of_one_kind_goes_to_every_chosen_system(isolated_config, tmp_path):
    _cabinet(tmp_path)
    app, launched = _gui(False, game="", scope="chosen")
    app._meta_subset = ["nes", "snes"]
    app._import_path_var.set(str(tmp_path))
    app._import_kind_var.set("wheel")
    app._import_action_var.set("move")
    app._run_import()
    assert launched == [["media-scan", str(tmp_path), "--system", name, "--action", "move", "--types", "wheel"]
                        for name in ("nes", "snes")]


def test_an_import_that_replaces_says_how_many_files_and_counts_for_one_run(isolated_config, tmp_path):
    cfg = _cabinet(tmp_path)
    (cfg.media_dir / "nes" / "Images" / "Wheel" / "mario.png").write_bytes(PNG + b"old")
    new = tmp_path / "new" / "Wheels"
    new.mkdir(parents=True)
    for name in ("mario.png", "zelda.png"):
        (new / name).write_bytes(b"new")
    for answer in (False, True):
        app, launched = _gui(answer=answer, game="")
        app._import_path_var.set(str(new.parent))
        app._import_replace_var.set(True)
        app._run_import()
        assert "replaces 1 file, and keeps a copy" in app.asked[0]
        assert bool(launched) is answer and app._import_replace_var.get() is not answer
    assert "--overwrite" in launched[0] and "--apply" in launched[0]


def test_one_file_goes_to_the_picked_game(tmp_path):
    picture = tmp_path / "logo.png"
    picture.write_bytes(b"art")
    app, launched = _gui()
    app._import_path_var.set(str(picture))
    app._run_import()
    assert not launched and "what kind of file" in app.said.pop()

    app._import_kind_var.set("wheel")
    app._run_import()
    assert launched == [["media-add", "--system", "nes", "--game", "mario", "--type", "wheel", "--file", str(picture),
                         "--apply"]]
    app._meta_game_var.set("")
    app._run_import()
    assert len(launched) == 1 and "a game at the top" in app.said.pop()


def test_bulk_edit_changes_the_picked_game_or_asks_about_every_one(isolated_config, tmp_path):
    _cabinet(tmp_path)
    app, launched = _gui()
    app._run_batch_edit()
    assert not app.asked and launched.pop() == [
        "batch-edit", "--system", "nes", "--game", "mario", "--set", "rating=5", "--apply"]

    for answer in (False, True):
        app, launched = _gui(answer=answer, game="")
        app._run_batch_edit()
        assert "all 3 games of nes" in app.asked[0] and bool(launched) is answer

    app, launched = _gui(apply_changes=False, game="")
    app._run_batch_edit()
    assert launched and not app.asked


@pytest.mark.parametrize("filters, which", [
    ([], "every game, on"),
    ([("Genre", "Action"), ("Missing", "Maker")], "every game that matches genre=Action, missing=manufacturer, on")])
def test_bulk_edit_of_all_systems_names_them_and_asks(isolated_config, tmp_path, filters, which):
    _cabinet(tmp_path)
    for apply_changes, answer in ((True, False), (True, True), (False, False)):
        app, launched = _gui(apply_changes, answer=answer, game="", scope="all")
        app._edit_filter_rows = [(_Var(field), _Var(value)) for field, value in [*filters, ("", "")]]
        app._run_batch_edit()
        assert [which in text and "2 systems: nes, snes" in text for text in app.asked] == [True] * apply_changes
        assert bool(launched) is (answer or not apply_changes)
        assert not launched or launched[0].count("--filter") == len(filters)


@pytest.mark.parametrize("filters, says", [
    ([("Genre", "")], "both boxes"), ([("", "Action")], "both boxes"),
    ([("Genre", "Action"), ("Genre", "Puzzle")], "two conditions")])
def test_a_half_filled_condition_edits_nothing(filters, says):
    app, launched = _gui()
    app._edit_filter_rows = [(_Var(field), _Var(value)) for field, value in filters]
    app._run_batch_edit()
    assert not launched and says in app.said[0]


def test_emptying_a_field_asks_also_when_a_condition_is_set():
    app, launched = _gui(answer=False)
    app._batch_edit_value_var.set("")
    app._edit_filter_rows = [(_Var("Genre"), _Var("Action"))]
    app._run_batch_edit()
    assert not launched and "empties Rating" in app.asked[0]
