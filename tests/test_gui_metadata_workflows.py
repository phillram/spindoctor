"""Logic-only coverage for shared metadata/media command composition."""
from types import SimpleNamespace

import pytest

from spindoctor.config import Config, save_config
from spindoctor.gui import _SpinDoctorGUI
from tests.helpers import build_nes_library


def _var(value):
    return SimpleNamespace(get=lambda: value)


def _gui(apply_changes=True, *, answer=True):
    """The page for mario on nes. ``app.asked`` gets each question, which is
    answered with *answer*."""
    launched = []
    app = _SpinDoctorGUI.__new__(_SpinDoctorGUI)
    app._meta_system_args = lambda: ["--system", "nes"]
    app._meta_game_args = lambda: ["--game", "mario"]
    app._build_fetch_meta_args = lambda scope: ["fetch-meta", *scope, "--game", "mario"]
    app._meta_type_vars = {"wheel": _var(True), "video": _var(False)}
    app._meta_auto_best_var = _var(True)
    app._meta_threshold_var = _var("")
    app._media_source_var = _var("thegamesdb (only)")
    app._meta_overwrite_var = _var(True)
    app._meta_remove_orphans_var = _var(True)
    app._meta_strip_variant_var = _var(True)
    app._global_verbose_var = _var(True)
    app._global_apply_var = _var(apply_changes)
    app._batch_edit_filter_var = app._batch_edit_report_var = _var("")
    app._batch_edit_set_var = _var("rating=5")
    app._meta_scan_dir_var = _var("media")
    app._meta_scan_action_var = _var("copy")
    app._meta_scan_overwrite_var = app._generate_overwrite_global_var = _var(False)
    app.asked = []
    app.messagebox = SimpleNamespace(askyesno=lambda _title, text: app.asked.append(text) or answer)
    app._chain_start = lambda _total: True
    app._chain_end = lambda: None
    app._chain_advance = lambda _number: None
    app._set_status = lambda _message: None
    app._append_output = lambda _message: None

    def run(_program, args, on_complete=None):
        launched.append(args)
        if on_complete:
            on_complete(0)
        return True

    app._run_cli = run
    return app, launched


@pytest.mark.parametrize("apply_changes", [False, True])
def test_full_refresh_preserves_media_options(isolated_config, tmp_path, apply_changes):
    _cabinet(tmp_path)
    app, launched = _gui(apply_changes)
    app._run_fetch_media()
    standalone = launched.pop()

    app._run_full_metadata_refresh()

    media = next(args for args in launched if args[0] == "fetch-media")
    assert media == standalone
    assert media[media.index("--source") + 1] == "thegamesdb"


@pytest.mark.parametrize("full_refresh", [False, True])
def test_update_db_keeps_selected_game_scope(full_refresh):
    app, launched = _gui()

    if full_refresh:
        app._run_full_metadata_refresh()
    else:
        app._run_update_db()

    update = next(args for args in launched if args[0] == "update-db")
    assert "--game" in update
    assert update[update.index("--game") + 1] == "mario"
    assert "--remove-orphans" in update


@pytest.mark.parametrize("auto_best, threshold, expected", [
    (True, "", ["--auto-best"]),
    (False, "0.9", ["--skip-ambiguous", "--threshold", "0.9"]),
])
def test_fetch_media_decides_on_unsure_matches_as_fetch_meta_does(auto_best, threshold, expected):
    app, launched = _gui()
    del app._build_fetch_meta_args
    app._meta_auto_best_var = _var(auto_best)
    app._meta_threshold_var = _var(threshold)
    app._meta_all_games_var = app._meta_no_cache_var = _var(False)
    app._meta_source_var = _var("")

    app._run_fetch_media()
    app._run_fetch_meta()

    for args in launched:
        assert [a for a in args if a in expected] == expected, args[0]


def test_fetch_media_isnt_run_with_a_bad_threshold():
    app, launched = _gui()
    app._meta_threshold_var = _var("80")
    shown = []
    app._flash_validation = shown.append

    app._run_fetch_media()

    assert not launched and "Threshold" in shown[0]


def test_subset_run_keeps_the_settings_it_was_started_with():
    """Apply, or another option, switched while the first system runs."""
    app, launched = _gui(apply_changes=False)
    del app._build_fetch_meta_args
    app._meta_game_args = lambda: []
    app._meta_all_games_var = app._meta_no_cache_var = _var(False)
    app._meta_source_var = _var("")
    app._meta_subset = ["NES", "SNES"]
    asked = []
    app.messagebox = SimpleNamespace(askyesno=lambda _title, text: asked.append(text) or True)
    run = app._run_cli

    def run_then_switch(program, args, on_complete=None):
        app._global_apply_var = _var(True)
        app._meta_threshold_var = _var("0.1")
        return run(program, args, on_complete=on_complete)

    app._run_cli = run_then_switch
    app._run_fetch_meta_subset()

    assert "DRY RUN" in asked[0] and "Re-scrape" not in asked[0]
    assert launched == [
        ["fetch-meta", "--system", name, "--auto-best"] for name in ("NES", "SNES")
    ]


# ─── what a run covers ────────────────────────────────────────────────────────

def _cabinet(tmp_path):
    """nes with three games, snes, and what SpinDoctor and HyperSpin add."""
    cfg = build_nes_library(tmp_path)
    for name in ("snes", "Favorites", "My Mix", "Toolkit", "Main Menu"):
        (cfg.databases_dir / name).mkdir()
    (cfg.databases_dir / "My Mix" / ".spindoctor-synthetic").touch()
    save_config(cfg)
    return cfg


@pytest.mark.parametrize("game", ["mario", ""])
@pytest.mark.parametrize("run", ["_run_theme_fill", "_run_theme_default", "_run_media_scan", "_run_rl_ini_update"])
def test_a_run_that_ignores_the_picked_game_asks_first(run, game):
    for apply_changes, answer in ((True, False), (True, True), (False, False)):
        app, launched = _gui(apply_changes, answer=answer)
        app._meta_game_args = lambda: ["--game", game] if game else []
        getattr(app, run)()
        asks = bool(game) and apply_changes
        assert ["all of nes" in text and "mario" in text for text in app.asked] == [True] * asks
        assert len(launched) == (answer or not asks)


@pytest.mark.parametrize("all_systems", [False, True])
def test_rocketlauncher_inis_are_updated_for_the_chosen_system(all_systems):
    for answer in (False, True):
        app, launched = _gui(answer=answer)
        app._meta_game_args = lambda: []
        if all_systems:
            app._meta_system_args = lambda: ["--all"]
        app._run_rl_ini_update()
        assert ["every system" in text and "Main Menu" in text for text in app.asked] == [True] * all_systems
        assert launched == ([["generate-config", "--apply"]] if all_systems and answer else
                            [] if all_systems else
                            [["generate-config", "--system", "nes", "--no-main-menu", "--apply"]])


def test_bulk_edit_changes_the_picked_game_or_asks_about_every_one(isolated_config, tmp_path):
    _cabinet(tmp_path)
    app, launched = _gui()
    app._run_batch_edit()
    assert not app.asked and launched.pop() == [
        "batch-edit", "--system", "nes", "--game", "mario", "--set", "rating=5", "--apply"]

    for answer in (False, True):
        app, launched = _gui(answer=answer)
        app._meta_game_args = lambda: []
        app._run_batch_edit()
        assert "all 3 games of nes" in app.asked[0] and bool(launched) is answer

    app, launched = _gui(apply_changes=False)
    app._meta_game_args = lambda: []
    app._run_batch_edit()
    assert launched and not app.asked


@pytest.mark.parametrize("filter_clause, which", [("", "every game, on"),
                                                  ("genre=Action", "every game that matches genre=Action, on")])
def test_bulk_edit_of_all_systems_names_them_and_asks(isolated_config, tmp_path, filter_clause, which):
    _cabinet(tmp_path)
    for apply_changes, answer in ((True, False), (True, True), (False, False)):
        app, launched = _gui(apply_changes, answer=answer)
        app._meta_system_args = lambda: ["--all"]
        app._meta_game_args = lambda: []
        app._batch_edit_filter_var = _var(filter_clause)
        app._run_batch_edit()
        assert [which in text and "2 systems: nes, snes" in text for text in app.asked] == [True] * apply_changes
        assert bool(launched) is (answer or not apply_changes)


@pytest.mark.parametrize("game, apply_changes, steps", [
    ("mario", True, ["update-db", "fetch-meta", "fetch-media"]),
    ("mario", False, ["update-db", "fetch-meta", "fetch-media"]),
    ("metroid", True, ["update-db", "fetch-meta", "fetch-media"]),
    ("metroid", False, ["update-db"]),      # a preview adds nothing the downloads could find
])
def test_a_full_refresh_adds_new_games_before_it_looks_them_up(
    isolated_config, tmp_path, game, apply_changes, steps,
):
    _cabinet(tmp_path)
    app, launched = _gui(apply_changes)
    app._meta_game_args = lambda: ["--game", game]
    shown = []
    app._append_output = shown.append
    app._run_full_metadata_refresh()

    assert [args[0] for args in launched] == steps
    assert ("looked up once they are in the database" in shown[-1]) is not apply_changes


def test_a_saved_subset_leaves_out_merged_wheels(isolated_config, tmp_path):
    """The run stopped at the first one."""
    _cabinet(tmp_path)
    app, launched = _gui()
    app._meta_subset = ["Favorites", "nes", "My Mix"]
    app._run_fetch_meta_subset()
    assert [args[2] for args in launched] == ["nes"]
    assert "Left out, without games of their own: Favorites, My Mix." in app.asked[0]


def test_a_preview_of_an_import_says_what_it_would_do_with_the_files():
    app, launched = _gui(apply_changes=False)
    app._meta_scan_action_var = _var("move")
    app._run_media_scan()
    assert launched == [["media-scan", "media", "--system", "nes", "--action", "move"]]


@pytest.mark.parametrize("setting, ticked, option", [
    (False, False, []), (False, True, ["--strip-variant-tags"]),
    (True, True, ["--strip-variant-tags"]), (True, False, ["--keep-variant-tags"])])
def test_the_strip_tags_box_decides_whatever_the_setting(isolated_config, setting, ticked, option):
    save_config(Config(strip_variant_tags_in_display_name=setting))
    app, launched = _gui()
    app._meta_strip_variant_var = _var(ticked)
    app._run_update_db()
    assert [arg for arg in launched[0] if "variant" in arg] == option


@pytest.mark.parametrize("configured, shown, passed", [
    ("auto", "both (SS primary)", "both"),
    ("both", "both (SS primary)", "both"),
    ("thegamesdb", "thegamesdb", "thegamesdb"),
    ("launchbox, thegamesdb", "launchbox,thegamesdb (LaunchBox first)", "launchbox,thegamesdb"),
    ("libretro,arcadedb", "libretro,arcadedb", "libretro,arcadedb"),
])
def test_the_source_boxes_follow_the_default_source(configured, shown, passed):
    app, launched = _gui()
    values = {name: "both (SS primary)" for name in ("untouched", "picked")}
    values["picked"] = "launchbox"
    app._backup_dir_boxes, app._lazy_pages = [], {"Intro Video", "LEDBlinky"}
    app._source_boxes = [
        [SimpleNamespace(get=lambda n=name: values[n], set=lambda v, n=name: values.update({n: v})),
         "both (SS primary)"] for name in values]
    app._show_new_folders(Config(default_metadata_source=configured))
    assert values == {"untouched": shown, "picked": "launchbox"}

    app._media_source_var = _var(shown)
    app._run_fetch_media()
    assert launched[0][launched[0].index("--source") + 1] == passed


@pytest.mark.parametrize("options", [False, True])
def test_a_full_refresh_that_writes_asks_and_names_what_it_replaces(isolated_config, tmp_path, options):
    _cabinet(tmp_path)
    app, launched = _gui(answer=False)
    app._meta_overwrite_var = app._meta_remove_orphans_var = app._meta_strip_variant_var = _var(options)
    app._run_full_metadata_refresh()
    app._meta_system_args = lambda: ["--all"]
    app._meta_game_args = lambda: []
    app._run_full_metadata_refresh()

    assert not launched
    one, every = app.asked
    assert "mario on nes" in one and "covers 2 systems: nes, snes" in every
    for text in app.asked:
        assert [o in text for o in ("Overwrite existing files", "Remove database entries", "Strip region")
                ] == [options] * 3


@pytest.mark.parametrize("run, option, says", [
    ("_run_fetch_meta", "_meta_all_games_var", "Re-scrape already-complete entries"),
    ("_run_fetch_media", "_meta_overwrite_var", "Overwrite existing files"),
])
def test_a_download_that_replaces_asks_first(run, option, says):
    """It replaced the values, or the media, without asking."""
    for apply_changes, replaces, answer in ((True, True, False), (True, True, True), (True, False, False),
                                            (False, True, False)):
        app, launched = _gui(apply_changes, answer=answer)
        del app._build_fetch_meta_args
        app._meta_source_var = _var("")
        app._meta_all_games_var = app._meta_no_cache_var = app._meta_overwrite_var = _var(False)
        setattr(app, option, _var(replaces))
        getattr(app, run)()
        asks = apply_changes and replaces
        assert ["mario on nes" in text and says in text for text in app.asked] == [True] * asks
        assert len(launched) == (answer or not asks)


def test_a_download_for_several_systems_says_what_it_replaces():
    app, launched = _gui(answer=False)
    del app._build_fetch_meta_args
    app._meta_subset = ["nes", "snes"]
    app._meta_source_var = _var("")
    app._meta_no_cache_var = _var(False)
    for replaces in (False, True):
        app._meta_all_games_var = _var(replaces)
        app._run_fetch_meta_subset()
    assert ["Re-scrape already-complete entries" in text for text in app.asked] == [False, True] and not launched


@pytest.mark.parametrize("run", ["_run_fetch_meta", "_run_fetch_media", "_run_full_metadata_refresh",
                                 "_run_batch_edit"])
def test_one_game_of_all_systems_is_turned_down_without_a_question(run):
    """The CLI can't look up one game on every system, so step 1 failed."""
    app, launched = _gui()
    app._meta_system_args = lambda: ["--all"]
    shown = []
    app._flash_validation = shown.append
    getattr(app, run)()
    assert not launched and not app.asked and "mario" in shown[0]


def test_systems_to_pick_leave_out_what_has_no_games_of_its_own(isolated_config, tmp_path):
    """"Select all" included Favorites, where the run then stopped."""
    assert _SpinDoctorGUI._systems_to_scrape(_cabinet(tmp_path)) == ["nes", "snes"]
