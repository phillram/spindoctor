"""The Intro Video page: what its list says, and which videos its buttons send."""
from unittest.mock import Mock

import pytest

from spindoctor import gui, introvideo


@pytest.fixture
def app(monkeypatch):
    from tests.test_gui import _build_gui_for_test, _run_now

    app, _tk = _build_gui_for_test(monkeypatch)
    app._flash_validation, app._run_cli = Mock(), Mock()
    app._run_background = _run_now
    monkeypatch.setattr(gui, "load_config", lambda: gui.Config(intro_randomizer_dir="pool"))
    yield app
    app.root.destroy()


def _show(app, monkeypatch, *videos):
    """Show *videos*, and give their row ids by file name."""
    monkeypatch.setattr(introvideo, "list_videos", lambda _cfg: list(videos))
    app._refresh_introvideo_list()
    return {v.filename: iid for iid, v in app._introvideo_videos.items()}


def _video(name, enabled=True, **more):
    return introvideo.VideoStatus(name, enabled, 1024, **more)


def _pick(app, *iids):
    app._introvideo_tree.selection_set(iids)
    app.root.update()


@pytest.mark.parametrize("problem", ["empty", "error", "none picked"])
def test_disable_needs_a_picked_video(app, monkeypatch, problem):
    def listing(_cfg):
        if problem == "error":
            raise introvideo.IntroVideoError("pool is not configured")
        return [_video("Intro.mp4")] if problem == "none picked" else []

    monkeypatch.setattr(introvideo, "list_videos", listing)
    app._refresh_introvideo_list()
    assert app._introvideo_toggle_btn.instate(["disabled"])
    app._introvideo_toggle()
    app._run_cli.assert_not_called()
    app._flash_validation.assert_called_once()


@pytest.mark.parametrize("apply", [False, True])
def test_a_mixed_selection_is_disabled_first_and_then_enabled(app, monkeypatch, apply):
    videos = [_video("Intro One.mp4"), _video("Intro Three.mp4"), _video("Intro Two.mp4", False)]
    _show(app, monkeypatch, *videos)
    app._global_apply_var.set(apply)
    flag = ["--apply"] if apply else []
    _pick(app, *app._introvideo_tree.get_children())
    assert app._introvideo_toggle_btn.cget("text") == "Disable"
    app._introvideo_toggle_btn.invoke()
    assert app._run_cli.call_args.args == (
        "spindoctor", ["introvideo", "remove", "Intro One.mp4", "Intro Three.mp4"] + flag)

    # Done: they are still picked, so the next click takes them all.
    monkeypatch.setattr(introvideo, "list_videos", lambda _cfg: [_video(v.filename, False) for v in videos])
    app._run_cli.call_args.kwargs["on_complete"](0)
    app.root.update()
    assert app._introvideo_toggle_btn.cget("text") == "Enable"
    app._introvideo_toggle_btn.invoke()
    assert app._run_cli.call_args.args[1] == [
        "introvideo", "restore", "Intro One.mp4", "Intro Three.mp4", "Intro Two.mp4"] + flag
    app._flash_validation.assert_not_called()


@pytest.mark.parametrize("apply", [False, True])
def test_play_next_takes_the_picked_video_or_a_random_one(app, monkeypatch, apply):
    rows = _show(app, monkeypatch, _video("Intro One.mp4"), _video("Intro Two.mp4"))
    app._global_apply_var.set(apply)
    flag = ["--apply"] if apply else []
    button = app._introvideo_play_btn
    assert button.cget("text") == "Play a random one next"
    button.invoke()
    assert app._run_cli.call_args.args[1] == ["introvideo", "swap"] + flag

    _pick(app, rows["Intro Two.mp4"])
    assert button.cget("text") == "Play this next"
    button.invoke()
    assert app._run_cli.call_args.args[1] == ["introvideo", "swap", "Intro Two.mp4"] + flag

    app._introvideo_table._escape_clears(None)
    app.root.update()
    assert button.cget("text") == "Play a random one next"
    app._flash_validation.assert_not_called()


@pytest.mark.parametrize("names", [("Intro One.mp4", "Intro Two.mp4"), ("Off.mp4",)], ids=["several", "disabled"])
def test_play_next_takes_one_enabled_video_at_most(app, monkeypatch, names):
    rows = _show(app, monkeypatch, _video("Intro One.mp4"), _video("Intro Two.mp4"), _video("Off.mp4", False))
    _pick(app, *(rows[name] for name in names))
    app._introvideo_play_next()
    app._run_cli.assert_not_called()
    app._flash_validation.assert_called_once()


def test_a_preview_keeps_the_selection_and_a_dash_is_no_option(app, monkeypatch):
    """The same click with Apply on said "Pick one or more"."""
    _show(app, monkeypatch, _video("-One.mp4"), _video("Two.mp4"))
    _pick(app, *app._introvideo_tree.get_children())
    for apply in (False, True):
        app._global_apply_var.set(apply)
        app._introvideo_toggle()
        assert app._run_cli.call_args.args[1] == [
            "introvideo", "remove", *(["--apply"] if apply else []), "--", "-One.mp4", "Two.mp4"]
        app._run_cli.call_args.kwargs["on_complete"](0)
    app._flash_validation.assert_not_called()


def test_convert_works_on_the_picked_videos_that_need_it(app, monkeypatch):
    """It always took every one of them."""
    rows = _show(app, monkeypatch, _video("Film.mkv", problem="an MKV file"), _video("Good.mp4"),
                 _video("Old.avi", problem="an AVI file"), _video("Off.mkv", False, problem="an MKV file"))
    button = app._introvideo_convert_btn
    assert button.cget("text") == "Convert 2 videos"
    button.invoke()
    assert app._run_cli.call_args.args[1] == ["introvideo", "convert"]      # none picked: all of them
    _pick(app, rows["Old.avi"], rows["Good.mp4"])
    assert button.cget("text") == "Convert 1 video"
    button.invoke()
    assert app._run_cli.call_args.args[1] == ["introvideo", "convert", "Old.avi"]
    for name in ("Good.mp4", "Off.mkv"):        # a disabled one isn't converted: enable it first
        _pick(app, rows[name])
        assert button.instate(["disabled"])
    assert app._run_cli.call_count == 2


def test_one_column_says_what_plays_next_and_what_cannot(app, monkeypatch, tmp_path):
    target = tmp_path / "Intro.mp4"
    target.write_bytes(b"")
    monkeypatch.setattr(introvideo, "target_problem", lambda _cfg: None)
    monkeypatch.setattr(gui, "load_config", lambda: gui.Config(
        intro_randomizer_dir="pool", intro_video_target=str(target)))
    _show(app, monkeypatch, _video("Film.mkv", problem="an MKV file"), _video("Off.mp4", False),
          _video("Next.mp4", seconds=92.0, plays_next=True), _video("Other.mp4", seconds=3725.0))
    tree = app._introvideo_tree
    assert [tree.item(iid, "values") for iid in tree.get_children()] == [
        ("Film.mkv", "-", "Can't play: an MKV file"), ("Off.mp4", "-", "Disabled"),
        ("Next.mp4", "1:32", "Plays next"), ("Other.mp4", "1:02:05", "In rotation")]
    assert app._introvideo_next_label.cget("text") == "Plays next: Next.mp4 (1:32)"
    assert app._introvideo_count_label.cget("text") == "2 in rotation, 1 can't play, 1 disabled"
    _show(app, monkeypatch, _video("Other.mp4"))
    assert app._introvideo_next_label.cget("text") == "Plays next: a video that isn't in this list"
    target.unlink()
    app._refresh_introvideo_list()
    assert app._introvideo_next_label.cget("text") == "Plays next: no video yet"


def test_a_pool_that_cant_be_read_is_named_and_an_unplayable_intro_too(app, monkeypatch, tmp_path):
    """The page stayed blank until a restart."""
    cfg = gui.Config(intro_randomizer_dir=str(tmp_path), intro_video_target=str(tmp_path / "Intro.mp4"))
    monkeypatch.setattr(gui, "load_config", lambda: cfg)
    (tmp_path / "Intro.mp4").write_bytes(b"\x1aE\xdf\xa3" + bytes(40))

    def denied(self):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(introvideo.Path, "iterdir", denied)
    app._refresh_introvideo_list()
    assert app._introvideo_table._empty.cget("text") == f"Can't read the folder {tmp_path} (Access is denied)."
    note = app._introvideo_setup_note
    assert note.winfo_manager() and "MKV" in note.cget("text")
