"""Only real videos in the appropriate state may reach remove/restore."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spindoctor import gui, introvideo


@pytest.fixture
def app(monkeypatch):
    tk = pytest.importorskip("tkinter")
    from tkinter import ttk

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(str(exc))
    root.withdraw()
    app = object.__new__(gui._SpinDoctorGUI)
    app._introvideo_tree = ttk.Treeview(root)
    app._global_apply_var = tk.BooleanVar(root, value=False)
    app._flash_validation = Mock()
    app._run_cli = Mock()
    app._run_background = lambda work, on_done, _on_error: on_done(work())
    app._show_introvideo_setup_note = Mock()
    monkeypatch.setattr(gui, "load_config", lambda: SimpleNamespace(
        intro_randomizer_dir="pool", intro_video_target=""))
    try:
        yield app
    finally:
        del app._global_apply_var
        root.destroy()


@pytest.mark.parametrize("operation", ["remove", "restore"])
@pytest.mark.parametrize("state", ["empty", "error", "unselected", "wrong-state"])
def test_non_video_or_wrong_state_selection_never_runs_cli(app, monkeypatch, operation, state):
    def listing(config):
        if state == "error":
            raise introvideo.IntroVideoError("pool is not configured")
        if state == "empty":
            return []
        return [introvideo.VideoStatus("Intro.mp4", operation == "restore", 1024)]

    monkeypatch.setattr(introvideo, "list_videos", listing)
    app._refresh_introvideo_list()
    if state != "unselected":
        app._introvideo_tree.selection_set(app._introvideo_tree.get_children())
    getattr(app, "_introvideo_" + operation)()
    app._run_cli.assert_not_called()
    app._flash_validation.assert_called_once()


@pytest.mark.parametrize("operation", ["remove", "restore"])
@pytest.mark.parametrize("apply", [False, True])
def test_mixed_selection_sends_only_matching_videos(app, monkeypatch, operation, apply):
    videos = [
        introvideo.VideoStatus("Intro One.mp4", True, 1024),
        introvideo.VideoStatus("Intro Two.mp4", False, 2048),
        introvideo.VideoStatus("Intro Three.mp4", True, 4096),
    ]
    monkeypatch.setattr(introvideo, "list_videos", lambda cfg: videos)
    app._refresh_introvideo_list()
    tree = app._introvideo_tree
    tree.insert("", "end", text="No videos found in pool")
    tree.selection_set(tree.get_children())
    app._global_apply_var.set(apply)
    getattr(app, "_introvideo_" + operation)()
    expected = ["Intro One.mp4", "Intro Three.mp4"] if operation == "remove" else ["Intro Two.mp4"]
    app._run_cli.assert_called_once()
    assert app._run_cli.call_args[0] == (
        "spindoctor", ["introvideo", operation] + expected + (["--apply"] if apply else []),
    )
    app._flash_validation.assert_not_called()
    app._run_cli.call_args[1]["on_complete"](0)
    assert len(app._introvideo_videos) == 3


@pytest.mark.parametrize("apply", [False, True])
def test_use_selected_swaps_in_that_video(app, monkeypatch, apply):
    monkeypatch.setattr(introvideo, "list_videos", lambda cfg: [
        introvideo.VideoStatus("Intro One.mp4", True, 1024),
        introvideo.VideoStatus("Intro Two.mp4", True, 1024),
    ])
    app._refresh_introvideo_list()
    app._introvideo_tree.selection_set(app._introvideo_tree.get_children()[1])
    app._global_apply_var.set(apply)
    app._introvideo_use_selected()
    assert app._run_cli.call_args.args == (
        "spindoctor", ["introvideo", "swap", "Intro Two.mp4"] + (["--apply"] if apply else []))
    app._flash_validation.assert_not_called()


@pytest.mark.parametrize("rows", [[], [0, 1], [2]], ids=["none", "several", "disabled"])
def test_use_selected_needs_one_enabled_video(app, monkeypatch, rows):
    monkeypatch.setattr(introvideo, "list_videos", lambda cfg: [
        introvideo.VideoStatus("Intro One.mp4", True, 1024),
        introvideo.VideoStatus("Intro Two.mp4", True, 1024),
        introvideo.VideoStatus("Off.mp4", False, 1024),
    ])
    app._refresh_introvideo_list()
    items = app._introvideo_tree.get_children()
    app._introvideo_tree.selection_set([items[i] for i in rows])
    app._introvideo_use_selected()
    app._run_cli.assert_not_called()
    app._flash_validation.assert_called_once()


def test_a_preview_keeps_the_selection_and_a_dash_is_no_option(app, monkeypatch):
    """The same click with Apply on said "Pick one or more"."""
    monkeypatch.setattr(introvideo, "list_videos", lambda cfg: [
        introvideo.VideoStatus(name, True, 1024) for name in ("-One.mp4", "Two.mp4")])
    app._refresh_introvideo_list()
    app._introvideo_tree.selection_set(app._introvideo_tree.get_children())
    for apply in (False, True):
        app._global_apply_var.set(apply)
        app._introvideo_remove()
        assert app._run_cli.call_args.args[1] == [
            "introvideo", "remove", *(["--apply"] if apply else []), "--", "-One.mp4", "Two.mp4"]
        app._run_cli.call_args.kwargs["on_complete"](0)
    app._flash_validation.assert_not_called()


def test_a_pool_that_cant_be_read_is_named_and_an_unplayable_intro_too(app, monkeypatch, tmp_path):
    """The page stayed blank until a restart."""
    cfg = SimpleNamespace(intro_randomizer_dir=str(tmp_path), intro_video_target=str(tmp_path / "Intro.mp4"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    (tmp_path / "Intro.mp4").write_bytes(b"\x1aE\xdf\xa3" + bytes(40))

    def denied(self):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(introvideo.Path, "iterdir", denied)
    app._refresh_introvideo_list()
    (row,) = app._introvideo_tree.get_children()
    assert app._introvideo_tree.item(row, "text") == f"Can't read the folder {tmp_path} (Access is denied)."
    shown_cfg, problem = app._show_introvideo_setup_note.call_args.args
    assert shown_cfg is cfg and "MKV" in problem


def test_refresh_clears_previous_video_identities(app, monkeypatch):
    monkeypatch.setattr(introvideo, "list_videos",
                        lambda cfg: [introvideo.VideoStatus("Intro.mp4", True, 1024)])
    app._refresh_introvideo_list()
    assert app._introvideo_videos
    monkeypatch.setattr(introvideo, "list_videos", lambda cfg: [])
    app._refresh_introvideo_list()
    assert app._introvideo_videos == {}


def test_list_shows_each_videos_length(app, monkeypatch):
    monkeypatch.setattr(introvideo, "list_videos", lambda cfg: [
        introvideo.VideoStatus("Short.mp4", True, 1024, seconds=35.2),
        introvideo.VideoStatus("Long.mp4", False, 1024, seconds=3725.0),
        introvideo.VideoStatus("Unknown.avi", True, 1024, problem="not an MP4"),
    ])
    app._refresh_introvideo_list()
    tree = app._introvideo_tree
    assert [tree.item(i, "values")[1] for i in tree.get_children()] == ["0:35", "1:02:05", "-"]
