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
    monkeypatch.setattr(gui, "load_config", lambda: SimpleNamespace(intro_randomizer_dir="pool"))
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
    app._run_cli.assert_called_once_with(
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
