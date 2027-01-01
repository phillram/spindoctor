"""Logic-only coverage for shared metadata/media command composition."""
from types import SimpleNamespace

import pytest

from spindoctor.gui import _SpinDoctorGUI


def _var(value):
    return SimpleNamespace(get=lambda: value)


def _gui(apply_changes=True):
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
def test_full_refresh_preserves_media_options(apply_changes):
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

    assert "DRY RUN" in asked[0]
    assert launched == [
        ["fetch-meta", "--system", name, "--auto-best"] for name in ("NES", "SNES")
    ]
