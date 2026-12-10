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
