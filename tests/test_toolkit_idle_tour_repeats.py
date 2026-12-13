"""`toolkit idle-tour`: a video that already played in this wheel is stepped past.

These run against the fake HyperSpin of ``test_toolkit_idle_tour.py`` (a real
``log.txt``, real movie headers, a fake clock).  Its ``_mp4()`` writes the
same bytes for the same length, so two games given one length share one video
file, as on a cabinet where one clip was copied under many game names, and two
lengths give two different files of the very same size.
"""
from __future__ import annotations

from spindoctor import idle_tour as it
from tests.test_toolkit_idle_tour import (
    DOWN, EXIT, MAIN, START, _assert_safe, _at, _drive, _joystick_tour, _settings, _tour,
)


def _repeat_tour(tmp_path, **kw):
    """Down past items with no video (and repeats) after 8 s; HyperSpin itself
    waits its idle Time (5 minutes) on an item with no video."""
    kw.setdefault("no_video_seconds", 8)
    kw.setdefault("games_per_console", 0)
    tour, fake, lines = _tour(tmp_path, _settings(**kw))
    fake.interval = 300_000
    return tour, fake, lines


def _console(fake, games, videos):
    """HyperSpin's idle mode already running in Atari 2600, on Pitfall! (a
    9-second video); the next spins land on *games* in turn.  *videos*: game
    -> the length of its video."""
    fake.lists["Atari 2600"] = list(games)
    for game, seconds in videos.items():
        fake.video("Atari 2600", game, seconds)
    fake.video("Atari 2600", "Pitfall!", 9)
    fake.load("Atari 2600", "Pitfall!")


def test_a_video_copied_under_another_name_gets_a_down_like_no_video(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path)
    _console(fake, ["Combat", "Adventure", "Breakout"], {"Combat": 20, "Adventure": 20, "Breakout": 25})
    video = fake.folder / "Media" / "Atari 2600" / "Video"
    assert (video / "Combat.mp4").read_bytes() == (video / "Adventure.mp4").read_bytes()
    _drive(tour, fake, 100)
    # Combat lands at 14 s and plays its 20 s.  Adventure, the same file, lands
    # at 39 s: Down 8 s later, onto Breakout (25 s).  The spin after it lands on
    # Combat again at ~77.6 s, whose video already played: Down, onto Adventure.
    assert [(p.vk, p.selection) for p in fake.presses][:3] == [
        (DOWN, "Adventure"), (DOWN, "Combat"), (DOWN, "Adventure")]
    assert 47_200 <= _at(fake, 0) <= 48_200
    assert 85_000 <= _at(fake, 1) <= 87_200
    assert "idle-tour:   Atari 2600: game 1 is Combat" in lines
    assert "idle-tour:   Atari 2600: game 2 is Adventure (same video as Combat: stepping on in 8 s)" in lines
    assert "idle-tour:   Atari 2600: game 3 is Breakout" in lines
    assert "idle-tour:   Atari 2600: game 4 is Combat (its video already played here: stepping on in 8 s)" in lines
    assert not any("Down again" in line for line in lines)
    _assert_safe(fake, tour)


def test_different_videos_of_one_size_are_not_repeats(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path)
    _console(fake, ["Combat", "Adventure"], {"Combat": 20, "Adventure": 21})
    video = fake.folder / "Media" / "Atari 2600" / "Video"
    assert (video / "Combat.mp4").stat().st_size == (video / "Adventure.mp4").stat().st_size
    _drive(tour, fake, 60)              # Combat from 14 s, Adventure from 39 s
    assert fake.presses == []
    assert lines[-1] == "idle-tour:   Atari 2600: game 2 is Adventure"


def test_repeat_of_matches_copies_by_size_and_both_ends(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path)
    video = fake.folder / "Media" / "Doom" / "Video"
    video.mkdir(parents=True)
    clip = bytes(range(256)) * 1000                     # 256,000 bytes: more than both 64 KB ends
    (video / "A.mp4").write_bytes(clip)
    (video / "B.mp4").write_bytes(clip)                 # a copy
    (video / "C.mp4").write_bytes(clip[:-1] + b"x")     # the same size, another end
    (video / "D.mp4").write_bytes(b"x" + clip[1:])      # the same size, another start
    (video / "E.flv").write_bytes(clip)                 # HyperSpin plays .flv too
    fake.load("Doom", "A")
    tour.hs.read()
    assert tour.repeat_of("Doom", "A") == ""            # the first: remembered
    assert tour.repeat_of("Doom", "B") == "A"
    assert tour.repeat_of("Doom", "C") == "" and tour.repeat_of("Doom", "D") == ""
    assert tour.repeat_of("Doom", "E") == "A"
    assert tour.repeat_of("Doom", "A") == "A"           # the same game again
    assert tour.repeat_of("Doom", "C") == "C"
    # No video, an odd name, a name the log's code page couldn't hold: never a repeat.
    assert tour.repeat_of("Doom", "missing") == "" == tour.repeat_of("Doom", "missing")
    assert tour.repeat_of("Doom", "bad|name") == "" and tour.repeat_of("Doom", "Pok�mon") == ""
    # A repeat no longer than the Down's wait just plays.
    assert tour.repeat_of("Doom", "B", seconds=8) == "" and tour.repeat_of("Doom", "B", seconds=8.5) == "A"
    # Another wheel, or the tour counting again, starts a new list.
    fake.load("Atari 2600", "Pitfall!")
    tour.hs.read()
    assert tour.repeat_of("Doom", "B") == ""
    assert tour.repeat_of("Doom", "A") == "B"
    tour.restart()
    assert tour.repeat_of("Doom", "A") == ""


def test_a_repeat_as_the_last_game_changes_wheels_after_no_video_seconds(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path, games_per_console=2)
    _console(fake, ["Combat", "Adventure"], {"Combat": 20, "Adventure": 20})
    _drive(tour, fake, 60)
    assert [(p.vk, p.selection) for p in fake.presses] == [(EXIT, "Adventure")]
    assert 47_200 <= _at(fake) <= 48_200          # Adventure landed at 39 s, + 8 s, + 0.3 s of quiet
    assert "idle-tour:   Atari 2600: game 2 is Adventure (same video as Combat): leaving in 8 s" in lines
    assert fake.wheel == MAIN
    _assert_safe(fake, tour)


def test_the_list_starts_over_with_each_visit(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path, games_per_console=2, consoles_on_main_menu=1)
    fake.lists[MAIN] = ["Atari 2600"]
    fake.lists["Atari 2600"] = ["Combat", "Adventure"]
    fake.video(MAIN, "Atari 2600", 40)
    for game in ("Atari 2600 game 1", "Combat", "Adventure"):     # one clip under three names
        fake.video("Atari 2600", game, 20)
    _drive(tour, fake, 240)
    # Each visit: the first game (the one HyperSpin shows on opening) plays the
    # clip, and the next one, the same clip again, leaves 8 s after it lands.
    assert [(p.vk, p.selection) for p in fake.presses] == [
        (START, "Atari 2600"), (EXIT, "Combat"), (START, "Atari 2600"), (EXIT, "Adventure")]
    assert lines.count("idle-tour:   Atari 2600: game 1 is Atari 2600 game 1") == 2
    assert "idle-tour:   Atari 2600: game 2 is Combat (same video as Atari 2600 game 1): leaving in 8 s" in lines
    assert "idle-tour:   Atari 2600: game 2 is Adventure (same video as Atari 2600 game 1): leaving in 8 s" in lines
    _assert_safe(fake, tour)


def test_a_repeat_no_longer_than_no_video_seconds_just_plays(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path)
    _console(fake, ["Combat", "Adventure"], {"Combat": 6, "Adventure": 6})
    _drive(tour, fake, 60)
    assert fake.presses == []
    assert "idle-tour:   Atari 2600: game 2 is Adventure" in lines
    assert "idle-tour:   Atari 2600: game 3 is Combat" in lines
    assert not any("same video" in line or "already played" in line for line in lines)


def test_repeats_play_when_switched_off_with_no_down_or_with_a_joystick(tmp_path):
    for i, kw in enumerate((dict(skip_repeat_videos=False), dict(no_video_seconds=0))):
        tour, fake, lines = _repeat_tour(tmp_path / str(i), **kw)
        _console(fake, ["Combat", "Adventure"], {"Combat": 20, "Adventure": 20})
        _drive(tour, fake, 100)
        assert fake.presses == [], i
        assert "idle-tour:   Atari 2600: game 2 is Adventure" in lines, i
        assert not any("same video" in line or "already played" in line for line in lines), i
    # A joystick HyperSpin reads itself: no Down at all (see down_past_no_video).
    tour, fake, lines = _joystick_tour(tmp_path / "joystick", no_video_seconds=8, games_per_console=0)
    _console(fake, ["Combat", "Adventure"], {"Combat": 20, "Adventure": 20})
    _drive(tour, fake, 100)
    assert fake.presses == []
    assert not any("same video" in line for line in lines)


def test_a_skipped_console_whose_video_already_played_gets_a_down(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path, consoles_on_main_menu=3)
    fake.lists[MAIN] = ["Atari 2600", "Toolkit"]
    fake.video(MAIN, "Atari 2600", 40)
    fake.video(MAIN, "Toolkit", 40)                     # the same clip
    _drive(tour, fake, 100)
    # Atari 2600 lands at 35 s and plays; Toolkit (skipped, the same clip) lands
    # at 80 s: Down 8 s later, back onto Atari 2600, console 3 and the last,
    # whose video already played: Start 8 s after it appeared.
    assert [(p.vk, p.selection) for p in fake.presses] == [(DOWN, "Toolkit"), (START, "Atari 2600")]
    assert 88_200 <= _at(fake, 0) <= 89_200
    assert 96_300 <= _at(fake, 1) <= 97_800
    assert ("idle-tour: main menu: console 2 is Toolkit (skipped, not opened; same video as Atari 2600, "
            "stepping on in 8 s)") in lines
    assert ("idle-tour: main menu: console 3 is Atari 2600 (its video already played here): "
            "opening it in 8 s") in lines
    _assert_safe(fake, tour)


def test_a_wheel_change_waiting_for_a_spin_steps_past_a_skipped_repeat(tmp_path):
    # Atari 2600 is due, but its video ends sooner than its file says, so the
    # change waits for the next spin.  That lands on Toolkit (skipped) whose
    # clip is Atari 2600's: Down, as for one with no video, onto Sega Genesis,
    # which is opened as its video ends.
    tour, fake, lines = _repeat_tour(tmp_path, consoles_on_main_menu=1)
    fake.lists[MAIN] = ["Atari 2600", "Toolkit", "Sega Genesis"]
    fake.video(MAIN, "Atari 2600", 40, plays=30)
    fake.video(MAIN, "Toolkit", 40)                     # the same file
    fake.video(MAIN, "Sega Genesis", 25)
    _drive(tour, fake, 120)
    assert "idle-tour:   the video ended early; changing wheels right after the next spin lands" in lines
    assert ("idle-tour: main menu: console 2 is Toolkit (skipped, not opened; same video as Atari 2600): "
            "stepping on in 8 s") in lines
    # (Then Sega Genesis game 1, which has no video, gets its own Down.)
    assert [(p.vk, p.selection) for p in fake.presses][:2] == [(DOWN, "Toolkit"), (START, "Sega Genesis")]
    assert 78_200 <= _at(fake, 0) <= 79_200             # Toolkit landed at 70 s
    _assert_safe(fake, tour)


def test_a_long_tour_with_one_clip_under_many_names_only_ever_presses_safely(tmp_path):
    tour, fake, lines = _repeat_tour(tmp_path, games_per_console=10, consoles_on_main_menu=1)
    fake.lists[MAIN] = ["Toolkit", "Atari 2600", "Sega Genesis"]
    fake.video(MAIN, "Atari 2600", 30)
    fake.video(MAIN, "Sega Genesis", 30)                # the same clip as Atari 2600's
    for i in range(1, 30):                              # two games in three share one clip
        fake.video("Atari 2600", f"Atari 2600 game {i}", 40 if i % 3 else 15 + i)
    _drive(tour, fake, 60 * 60)
    _assert_safe(fake, tour)
    assert {START, EXIT, DOWN} <= {p.vk for p in fake.presses}
    assert sum("same video as" in line for line in lines) >= 10
    # Each Down comes after its item has been up a while: never two within 8 s.
    downs = [p.at for p in fake.presses if p.vk == DOWN]
    assert all(b - a >= 8_000 for a, b in zip(downs, downs[1:]))


def test_the_setting_is_read_and_changed_like_the_others(tmp_path):
    assert it.Settings().skip_repeat_videos is True
    assert ", and past repeated videos after 8 s;" in it.Settings().summary()
    path = tmp_path / it.SETTINGS_FILE
    path.write_bytes(it.DEFAULT_SETTINGS_TEXT.encode("utf-8"))
    assert b"\r\nSkipRepeatVideos=1\r\n" in path.read_bytes() and it.read_settings(path).skip_repeat_videos
    assert it.change_settings(path, skip_repeat_videos=False) == [it.SettingChange("SkipRepeatVideos", "1", "0")]
    assert not it.read_settings(path).skip_repeat_videos
    # A settings file from before the key: on, and the key goes in when it changes.
    path.write_bytes(b"[IdleTour]\r\nEnabled=1\r\n")
    assert it.read_settings(path).skip_repeat_videos
    assert it.change_settings(path, skip_repeat_videos=True) == []
    assert it.change_settings(path, skip_repeat_videos=False) == [it.SettingChange("SkipRepeatVideos", "1", "0")]
    assert path.read_bytes() == b"[IdleTour]\r\nEnabled=1\r\nSkipRepeatVideos=0\r\n"
    path.write_bytes(b"[idletour]\r\nskiprepeatvideos = 0 \r\n")
    assert not it.read_settings(path).skip_repeat_videos
    assert [e.key for e in it.EDITABLE if e.kind == "flag"] == ["Enabled", "SkipRepeatVideos"]
