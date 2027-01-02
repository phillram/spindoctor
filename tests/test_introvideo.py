"""Intro Video pool — folder-as-database add/remove/restore/list/swap,
plus the Windows logon auto-run install/uninstall."""
from __future__ import annotations

import random
import shutil
import sys
import time
from pathlib import Path

import pytest

import spindoctor.autostart as autostart_mod
from spindoctor.config import Config
from spindoctor.introvideo import (
    AUTORUN_TASK_NAME,
    IntroVideoError,
    SWAP_BAT_FILENAME,
    SWAP_RETRY_ATTEMPTS,
    add_videos,
    autorun_status,
    install_autorun,
    list_videos,
    remove_videos,
    restore_videos,
    swap_video,
    uninstall_autorun,
)
from tests.test_videoflags import MAIN, _box, mp4

# Real MP4s (H.264 video, AAC sound): the swap only picks what HyperSpin plays.
CAPCOM = mp4(MAIN) + _box(b"free", bytes(100))
FF16 = mp4(MAIN) + _box(b"free", bytes(200))


@pytest.fixture
def layout(tmp_path):
    pool_dir = tmp_path / "Intro Video Randomizer"
    pool_dir.mkdir(parents=True)
    (pool_dir / "Capcom Intro.mp4").write_bytes(CAPCOM)
    (pool_dir / "FF16 Victory Theme.mp4").write_bytes(FF16)
    target = tmp_path / "Intro.mp4"
    cfg = Config()
    cfg.intro_randomizer_dir = str(pool_dir)
    cfg.intro_video_target = str(target)
    return cfg, pool_dir, target


# ── pool management ──────────────────────────────────────────────────────────

def test_list_videos_requires_pool_dir():
    with pytest.raises(IntroVideoError):
        list_videos(Config())


def test_list_videos_shows_enabled(layout):
    cfg, _pool_dir, _target = layout
    videos = list_videos(cfg)
    names = {v.filename: v.enabled for v in videos}
    assert names == {"Capcom Intro.mp4": True, "FF16 Victory Theme.mp4": True}


def test_list_videos_shows_disabled_separately(layout):
    cfg, pool_dir, _target = layout
    remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)[0]
    videos = list_videos(cfg)
    names = {v.filename: v.enabled for v in videos}
    assert names == {"Capcom Intro.mp4": False, "FF16 Victory Theme.mp4": True}


def test_list_videos_marks_the_one_that_plays_next(layout):
    cfg, pool_dir, target = layout
    assert not any(v.plays_next for v in list_videos(cfg))      # no intro there yet
    target.write_bytes(FF16)
    assert [v.filename for v in list_videos(cfg) if v.plays_next] == ["FF16 Victory Theme.mp4"]
    remove_videos(cfg, ["FF16 Victory Theme.mp4"], apply=True)  # out of rotation, and still next
    assert [v.filename for v in list_videos(cfg) if v.plays_next] == ["FF16 Victory Theme.mp4"]


def test_add_video_dry_run_does_not_copy(layout, tmp_path):
    cfg, pool_dir, _target = layout
    source = tmp_path / "new.mp4"
    source.write_bytes(b"new")
    result = add_videos(cfg, [source], apply=False)[0]
    assert result.copied is True  # preview: "would copy"
    assert not (pool_dir / "new.mp4").exists()


def test_add_video_apply_copies(layout, tmp_path):
    cfg, pool_dir, _target = layout
    source = tmp_path / "new.mp4"
    source.write_bytes(b"new")
    result = add_videos(cfg, [source], apply=True)[0]
    assert result.copied is True
    assert (pool_dir / "new.mp4").read_bytes() == b"new"


@pytest.mark.parametrize("disabled", [False, True])
def test_a_video_with_a_taken_name_is_added_under_a_free_one(layout, tmp_path, disabled):
    cfg, pool_dir, _target = layout
    if disabled:
        remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)
    source = tmp_path / "capcom intro.mp4"
    source.write_bytes(b"different bytes")
    first, again = (add_videos(cfg, [source], apply=True)[0] for _ in range(2))
    assert first.copied and first.dest.name == "capcom intro_2.mp4"
    assert (pool_dir / "capcom intro_2.mp4").read_bytes() == b"different bytes"
    assert again.already_present and not again.copied       # the same video isn't added twice
    assert ((pool_dir / "Disabled" if disabled else pool_dir) / "Capcom Intro.mp4").read_bytes() == CAPCOM


def test_add_video_missing_source_raises(layout, tmp_path):
    cfg, _pool_dir, _target = layout
    with pytest.raises(IntroVideoError):
        add_videos(cfg, [tmp_path / "nope.mp4"], apply=True)[0]


def test_add_videos_batch_validates_all_before_copying(layout, tmp_path):
    cfg, pool_dir, _target = layout
    good = tmp_path / "good.mp4"
    good.write_bytes(b"g")
    with pytest.raises(IntroVideoError):
        add_videos(cfg, [good, tmp_path / "missing.mp4"], apply=True)
    assert not (pool_dir / "good.mp4").exists()


def test_a_webm_is_listed_and_a_file_that_is_no_video_is_refused(layout, tmp_path):
    """Both were copied in, and then no list showed them."""
    cfg, pool_dir, _target = layout
    for name in ("New.webm", "notes.txt"):
        (tmp_path / name).write_bytes(b"x" * 10)
    with pytest.raises(IntroVideoError, match="notes.txt isn't a video SpinDoctor takes, so nothing was added"):
        add_videos(cfg, [tmp_path / "New.webm", tmp_path / "notes.txt"], apply=True)
    assert not (pool_dir / "New.webm").exists()
    add_videos(cfg, [tmp_path / "New.webm"], apply=True)
    assert "New.webm" in [v.filename for v in list_videos(cfg)]


def test_remove_video_dry_run_does_not_move(layout):
    cfg, pool_dir, _target = layout
    result = remove_videos(cfg, ["Capcom Intro.mp4"], apply=False)[0]
    assert result.moved is True  # preview: "would move"
    assert (pool_dir / "Capcom Intro.mp4").exists()
    assert not (pool_dir / "Disabled" / "Capcom Intro.mp4").exists()


def test_remove_video_apply_moves_to_disabled(layout):
    cfg, pool_dir, _target = layout
    result = remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)[0]
    assert result.moved is True
    assert not (pool_dir / "Capcom Intro.mp4").exists()
    assert (pool_dir / "Disabled" / "Capcom Intro.mp4").read_bytes() == CAPCOM


def test_remove_video_not_found(layout):
    cfg, _pool_dir, _target = layout
    result = remove_videos(cfg, ["Ghost.mp4"], apply=True)[0]
    assert result.moved is False
    assert result.reason == "not_found"


def test_remove_video_case_insensitive(layout):
    cfg, pool_dir, _target = layout
    result = remove_videos(cfg, ["capcom intro.mp4"], apply=True)[0]
    assert result.moved is True
    assert (pool_dir / "Disabled" / "Capcom Intro.mp4").exists()


def test_restore_video_moves_back(layout):
    cfg, pool_dir, _target = layout
    remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)[0]
    result = restore_videos(cfg, ["Capcom Intro.mp4"], apply=True)[0]
    assert result.moved is True
    assert (pool_dir / "Capcom Intro.mp4").exists()
    assert not (pool_dir / "Disabled" / "Capcom Intro.mp4").exists()


def test_restore_video_not_found(layout):
    cfg, _pool_dir, _target = layout
    result = restore_videos(cfg, ["Ghost.mp4"], apply=True)[0]
    assert result.moved is False
    assert result.reason == "not_found"


def test_remove_never_deletes_the_file(layout):
    cfg, pool_dir, _target = layout
    remove_videos(cfg, ["Capcom Intro.mp4", "FF16 Victory Theme.mp4"], apply=True)
    disabled = pool_dir / "Disabled"
    assert {p.name for p in disabled.iterdir()} == {
        "Capcom Intro.mp4", "FF16 Victory Theme.mp4",
    }


@pytest.mark.parametrize("move, folder", [(remove_videos, "Disabled"), (restore_videos, "")])
def test_two_videos_of_one_name_can_be_removed_and_restored(layout, move, folder):
    cfg, pool_dir, _target = layout
    remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)
    (pool_dir / "Capcom Intro.mp4").write_bytes(b"another video")
    preview = move(cfg, ["Capcom Intro.mp4"])[0]
    result = move(cfg, ["Capcom Intro.mp4"], apply=True)[0]
    assert result.moved and result.new_name == preview.new_name == "Capcom Intro_2.mp4"
    both = [pool_dir / folder / name for name in ("Capcom Intro.mp4", "Capcom Intro_2.mp4")]
    assert {p.read_bytes() for p in both} == {b"another video", CAPCOM}


# ── swap ──────────────────────────────────────────────────────────────────────

def test_swap_video_requires_target(tmp_path):
    cfg = Config()
    cfg.intro_randomizer_dir = str(tmp_path)
    with pytest.raises(IntroVideoError):
        swap_video(cfg, apply=True)


def test_swap_video_empty_pool_is_clean_noop(tmp_path):
    cfg = Config()
    cfg.intro_randomizer_dir = str(tmp_path / "empty")
    (tmp_path / "empty").mkdir()
    cfg.intro_video_target = str(tmp_path / "Intro.mp4")
    result = swap_video(cfg, apply=True)
    assert result.picked is None
    assert result.pool_size == 0
    assert not Path(cfg.intro_video_target).exists()


def test_swap_video_dry_run_does_not_copy(layout):
    cfg, _pool_dir, target = layout
    result = swap_video(cfg, apply=False)
    assert result.picked in {"Capcom Intro.mp4", "FF16 Victory Theme.mp4"}
    assert not target.exists()


def test_swap_video_apply_copies_picked_file(layout):
    cfg, pool_dir, target = layout
    result = swap_video(cfg, apply=True, rng=random.Random(1))
    assert target.read_bytes() == (pool_dir / result.picked).read_bytes()


def test_the_first_swap_keeps_an_intro_the_pool_does_not_have(layout):
    cfg, pool_dir, target = layout
    target.write_bytes(b"the intro HyperSpin came with")
    kept = pool_dir / "Disabled" / "Intro.mp4"
    assert swap_video(cfg).kept == kept and not kept.exists()
    assert swap_video(cfg, apply=True).kept == kept
    assert kept.read_bytes() == b"the intro HyperSpin came with"
    # From now on the target is a copy of a pool video.
    assert swap_video(cfg, apply=True).kept is None
    # Another intro called the same gets its own copy.
    target.write_bytes(b"an intro put there by hand")
    assert swap_video(cfg, apply=True).kept.name == "Intro_2.mp4"
    assert kept.read_bytes() == b"the intro HyperSpin came with"


def test_a_target_inside_the_pool_is_kept_and_never_picked(layout):
    cfg, pool_dir, _target = layout
    own = mp4(MAIN) + _box(b"free", bytes(300))
    target = pool_dir / "Intro.mp4"
    target.write_bytes(own)
    cfg.intro_video_target = str(target)
    assert {swap_video(cfg, rng=random.Random(n)).picked for n in range(20)} == {
        "Capcom Intro.mp4", "FF16 Victory Theme.mp4"}
    swap_video(cfg, apply=True)
    assert target.read_bytes() in (CAPCOM, FF16)
    assert (pool_dir / "Disabled" / "Intro.mp4").read_bytes() == own


def test_swap_video_only_considers_enabled_videos(layout):
    cfg, pool_dir, target = layout
    remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)[0]
    result = swap_video(cfg, apply=True, rng=random.Random(1))
    assert result.picked == "FF16 Victory Theme.mp4"
    assert result.pool_size == 1


@pytest.mark.parametrize("name, data", [("Capcom Intro.mp4", CAPCOM), ("ff16 victory theme.MP4", FF16)])
def test_swap_video_copies_the_named_video(layout, name, data):
    cfg, _pool_dir, target = layout
    for seed in range(5):
        result = swap_video(cfg, name, apply=True, rng=random.Random(seed))
        assert result.picked.lower() == name.lower()
        assert target.read_bytes() == data


@pytest.mark.parametrize("name, message", [
    ("Capcom Intro.mp4", "is disabled"),
    ("Gone.mp4", "is not a video in"),
    ("Renamed.mp4", "can't play Renamed.mp4"),
    ("../Outside.mp4", "is not a video in"),
])
def test_swap_video_named_video_it_cant_use_leaves_the_target(layout, name, message):
    cfg, pool_dir, target = layout
    remove_videos(cfg, ["Capcom Intro.mp4"], apply=True)
    (pool_dir / "Renamed.mp4").write_bytes(b"not a video")
    (pool_dir.parent / "Outside.mp4").write_bytes(CAPCOM)
    target.write_bytes(b"current intro")
    with pytest.raises(IntroVideoError, match=message):
        swap_video(cfg, name, apply=True)
    assert target.read_bytes() == b"current intro"


def test_swap_video_uses_rng_for_reproducibility(layout):
    cfg, _pool_dir, _target = layout
    picks = {swap_video(cfg, apply=False, rng=random.Random(seed)).picked for seed in range(20)}
    # Both files should show up across enough seeds — proves it's a real
    # pick over the pool, not always returning the same/first entry.
    assert picks == {"Capcom Intro.mp4", "FF16 Victory Theme.mp4"}


@pytest.mark.parametrize("apply", [False, True])
def test_swap_video_fails_at_once_without_the_targets_folder(layout, tmp_path, monkeypatch, apply):
    """It tried for 3 minutes, then asked "still in use?"."""
    cfg, _pool_dir, _target = layout
    monkeypatch.setattr("spindoctor.introvideo.time.sleep", lambda _s: pytest.fail("waited"))
    cfg.intro_video_target = str(tmp_path / "Gone" / "Intro.mp4")
    with pytest.raises(IntroVideoError, match="Gone doesn't exist"):
        swap_video(cfg, apply=apply)
    cfg.intro_video_target = str(tmp_path)
    with pytest.raises(IntroVideoError, match="is a folder, not a video file"):
        swap_video(cfg, apply=apply)


def test_swap_video_retries_past_a_transient_lock(layout, monkeypatch):
    # Regression: intro_video_target can be briefly locked at boot (e.g.
    # HyperSpin still playing the *previous* intro when the logon-triggered
    # swap runs). The first two attempts fail with a sharing violation;
    # the third succeeds — swap_video must not give up early.
    cfg, pool_dir, target = layout
    real_copy2 = shutil.copy2
    calls = {"copy": 0, "sleep": 0}

    def _flaky_copy2(src, dst):
        calls["copy"] += 1
        if calls["copy"] < 3:
            raise PermissionError(13, "The process cannot access the file")
        return real_copy2(src, dst)

    monkeypatch.setattr(shutil, "copy2", _flaky_copy2)
    monkeypatch.setattr(time, "sleep", lambda _s: calls.__setitem__("sleep", calls["sleep"] + 1))

    result = swap_video(cfg, apply=True, rng=random.Random(1))

    assert calls["copy"] == 3
    assert calls["sleep"] == 2  # slept after each of the two failures, not after the success
    assert target.read_bytes() == (pool_dir / result.picked).read_bytes()


def test_swap_video_raises_intro_video_error_when_lock_never_clears(layout, monkeypatch):
    cfg, _pool_dir, target = layout
    calls = {"copy": 0, "sleep": 0}

    def _always_locked(src, dst):
        calls["copy"] += 1
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(shutil, "copy2", _always_locked)
    monkeypatch.setattr(time, "sleep", lambda _s: calls.__setitem__("sleep", calls["sleep"] + 1))

    with pytest.raises(IntroVideoError):
        swap_video(cfg, apply=True, rng=random.Random(1))

    assert calls["copy"] == SWAP_RETRY_ATTEMPTS
    assert calls["sleep"] == SWAP_RETRY_ATTEMPTS - 1  # no sleep after the final failed attempt
    assert not target.exists()


# ── Windows logon auto-run ───────────────────────────────────────────────────

def test_install_autorun_dry_run_does_not_touch_autostart(layout, monkeypatch):
    cfg, _pool_dir, _target = layout

    def _boom(*a, **k):
        raise AssertionError("dry-run must not touch Task Scheduler")
    monkeypatch.setattr(autostart_mod, "create_logon_task", _boom)

    result = install_autorun(cfg, apply=False)
    assert result.registered is False
    assert result.task_name == AUTORUN_TASK_NAME


def test_install_autorun_requires_pool_and_target():
    with pytest.raises(IntroVideoError):
        install_autorun(Config(), apply=False)


def test_install_autorun_apply_writes_bat_and_vbs_and_registers(layout, tmp_path, monkeypatch):
    cfg, _pool_dir, _target = layout
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    calls = {}

    def _fake_create(command, *, name, delay_minutes=None):
        calls["command"] = command
        calls["name"] = name
        calls["delay_minutes"] = delay_minutes
        return autostart_mod.TaskCreateResult(name=name, command=command, output="SUCCESS")
    monkeypatch.setattr(autostart_mod, "create_logon_task", _fake_create)

    result = install_autorun(cfg, apply=True, delay_minutes=2)
    assert result.registered is True
    assert result.bat_path.exists()
    assert result.vbs_path.exists()
    bat_text = result.bat_path.read_text()
    vbs_text = result.vbs_path.read_text(encoding="utf-16")
    assert "introvideo swap --apply" in bat_text
    assert calls["name"] == AUTORUN_TASK_NAME
    # The .bat waits for HyperSpin's intro to end, not Task Scheduler for a time.
    assert calls["delay_minutes"] is None and "set SPINDOCTOR_WAIT=2" in bat_text
    assert "wscript.exe" in calls["command"]

    # Regression: the bat must propagate spindoctor.exe's exit code as its
    # own, and the vbs must propagate that via WScript.Quit — otherwise
    # Task Scheduler's Last Result always reports 0 (success) even when
    # the swap actually failed, which is exactly what made a real swap
    # failure invisible in the field.
    assert "exit /b %errorlevel%" in bat_text
    assert "ws.Run(" in vbs_text
    assert "WScript.Quit(rc)" in vbs_text

    # Regression: the vbs must embed the bat's full, already-known path
    # directly — NOT re-derive its own folder at runtime from
    # WScript.ScriptFullName. That runtime derivation had a real,
    # confirmed-on-a-real-cabinet bug (a backslash-escaping mistake made
    # its InStrRev search string never match a real Windows path, so the
    # computed bat path silently collapsed to a bare filename with no
    # folder — which only happened to work when double-clicked, because
    # Explorer's working directory is the file's own folder; every
    # Task-Scheduler-triggered run silently failed to even find the .bat,
    # regardless of delay). Embedding the full path removes the
    # dependency on the caller's working directory — and this whole
    # class of bug — entirely.
    assert str(result.bat_path) in vbs_text
    assert "ScriptFullName" not in vbs_text
    assert "InStrRev" not in vbs_text


def test_install_autorun_bat_dir_is_stable_even_when_frozen(layout, tmp_path, monkeypatch):
    """Regression: the bat/vbs must always land in ~/.spindoctor/ — the
    same stable location config.json uses — even on a frozen (packaged
    .exe) install, NOT next to sys.executable. Portable Windows installs
    unzip each release into its own version-numbered folder, so a
    next-to-the-exe location would silently orphan the registered Task
    Scheduler entry on every upgrade.
    """
    cfg, _pool_dir, _target = layout
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    # Simulate a frozen install with sys.executable living somewhere
    # completely different from the stable ~/.spindoctor/ location.
    fake_exe_dir = tmp_path / "spindoctor-win10-v2.11.0"
    fake_exe_dir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe_dir / "spindoctor-gui.exe"))
    monkeypatch.setattr(autostart_mod, "create_logon_task", lambda *a, **k: autostart_mod.TaskCreateResult(
        name=AUTORUN_TASK_NAME, command="", output="SUCCESS",
    ))

    result = install_autorun(cfg, apply=True)

    assert result.bat_path.parent == fake_home / ".spindoctor"
    assert result.vbs_path.parent == fake_home / ".spindoctor"
    assert fake_exe_dir not in result.bat_path.parents


def test_uninstall_autorun_dry_run_reports_status_without_deleting(monkeypatch):
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)

    def _boom(*a, **k):
        raise AssertionError("dry-run must not delete the task")
    monkeypatch.setattr(autostart_mod, "delete_logon_task", _boom)

    result = uninstall_autorun(apply=False)
    assert result.registered is True


def test_uninstall_autorun_apply_deletes_when_registered(monkeypatch):
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)
    calls = {}

    def _fake_delete(name):
        calls["name"] = name
        return "SUCCESS"
    monkeypatch.setattr(autostart_mod, "delete_logon_task", _fake_delete)

    result = uninstall_autorun(apply=True)
    assert result.registered is False
    assert calls["name"] == AUTORUN_TASK_NAME


def test_uninstall_autorun_apply_noop_when_not_registered(monkeypatch):
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)

    def _boom(*a, **k):
        raise AssertionError("must not call delete when nothing is registered")
    monkeypatch.setattr(autostart_mod, "delete_logon_task", _boom)

    result = uninstall_autorun(apply=True)
    assert result.registered is False


def test_autorun_status_reflects_task_exists(monkeypatch):
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)
    assert autorun_status().registered is True
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: False)
    status = autorun_status()
    assert status.registered is False
    assert status.stale is False  # never stale when not even registered


def test_autorun_status_not_supported_propagates(monkeypatch):
    def _raise(name=None):
        raise autostart_mod.NotSupportedError("Windows only")
    monkeypatch.setattr(autostart_mod, "task_exists", _raise)
    with pytest.raises(autostart_mod.NotSupportedError):
        autorun_status()


@pytest.mark.parametrize("broken", ["", "no vbs", "no bat", "no wait"])
def test_autorun_status_on_a_source_install(layout, tmp_path, monkeypatch, broken):
    """A task from 5.0.0, which doesn't wait for the intro, and one whose .vbs
    is gone both read "enabled"."""
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)
    monkeypatch.setattr(autostart_mod, "create_logon_task", lambda command, name: autostart_mod.TaskCreateResult(
        name=name, command=command, output=""))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fakehome")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    task = install_autorun(layout[0], apply=True)
    if broken == "no wait":
        task.bat_path.write_text('@echo off\r\nstart /LOW /B /WAIT "" spindoctor introvideo swap --apply\r\n')
    elif broken:
        (task.vbs_path if broken == "no vbs" else task.bat_path).unlink()
    assert autorun_status().stale is bool(broken)


def test_autorun_status_stale_when_bat_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fakehome")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "v2.11.0" / "spindoctor-gui.exe"))

    status = autorun_status()
    assert status.registered is True
    assert status.stale is True


def test_autorun_status_stale_when_bat_references_old_install(tmp_path, monkeypatch):
    fake_home = tmp_path / "fakehome"
    new_exe_dir = tmp_path / "v2.12.0"
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(new_exe_dir / "spindoctor-gui.exe"))
    # Simulate a bat written by an OLDER version of spindoctor (v2.11.0),
    # sitting in the stable ~/.spindoctor/ location.
    bat_dir = fake_home / ".spindoctor"
    bat_dir.mkdir(parents=True)
    old_exe = tmp_path / "v2.11.0" / "spindoctor.exe"
    (bat_dir / SWAP_BAT_FILENAME).write_text(
        f'@echo off\r\nstart /LOW /B /WAIT "" "{old_exe}" introvideo swap --apply\r\n'
        "exit /b %errorlevel%\r\n",
        encoding="utf-8",
    )

    assert autorun_status().stale is True


def test_autorun_status_not_stale_when_bat_matches_current_install(tmp_path, monkeypatch):
    fake_home = tmp_path / "fakehome"
    exe_dir = tmp_path / "v2.11.0"
    monkeypatch.setattr(autostart_mod, "task_exists", lambda name=None: True)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "spindoctor-gui.exe"))

    bat_dir = fake_home / ".spindoctor"
    bat_dir.mkdir(parents=True)
    (bat_dir / SWAP_BAT_FILENAME).write_text(
        "@echo off\r\nset SPINDOCTOR_WAIT=2\r\n"
        f'start /LOW /B /WAIT "" "{exe_dir / "spindoctor-gui.exe"}" --run-tool spindoctor introvideo swap --apply\r\n'
        "exit /b %errorlevel%\r\n",
        encoding="utf-8",
    )
    (bat_dir / SWAP_BAT_FILENAME).with_suffix(".vbs").write_text("")

    assert autorun_status().stale is False
