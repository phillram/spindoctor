"""``spindoctor generate-media launch-screens``: RocketLauncher launch screens
(its fade layers) made from each game's own media.

RocketLauncher looks for a game's Layer 1 and Layer 2 pictures in
``Media\\Fade\\<System>\\<game>``, then the parent's folder for a clone, then
the wheel's ``_Default``; Layer 2 by the name ``Fade_Layer_2_Prefix`` gives
(cabinets often set ``Extra Layer 1 - Console``).  A screen made for "Layer 2"
on such a cabinet would never show.

No test here needs Windows, ffmpeg or a network: ffmpeg is a stand-in that
writes small pictures.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import clips, genmedia, launchscreen, media_scan
from spindoctor.cli import cli
from spindoctor.config import Config, save_config

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
PREFIX = "Extra Layer 1 - Console"
SIZE = (320, 180)       # the fade base resolution of the test cabinet: small, so drawing is quick


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("generate-media used the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _picture(path: Path, size=(64, 48), color=(200, 40, 40, 255)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", size, color)
    (img.convert("RGB") if path.suffix.lower() == ".jpg" else img).save(path)
    return path


def _wheel(cfg: Config, system: str, games, ini: str = "") -> None:
    rows = "".join(f'<game name="{n}"><description>{n} (USA)</description>{extra}</game>' for n, extra in games)
    _file(cfg.databases_dir / system / f"{system}.xml", f"<menu>{rows}</menu>".encode())
    if ini:
        _file(Path(cfg.hyperspin_dir) / "Settings" / f"{system}.ini", ini.encode())


@pytest.fixture
def cfg(tmp_path, monkeypatch) -> Config:
    """NES: Alpha has a background picture, box and cartridge; Bravo a still;
    Charlie a video; Delta is Alpha's clone; Echo already has a launch screen;
    Foxtrot nothing.  Hidden hides games without a wheel picture.
    RocketLauncher's Global settings name Layer 2 "Extra Layer 1 - Console"."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr(genmedia, "CONFIG_DIR", home)
    monkeypatch.setattr(media_scan, "MANIFEST_DIR", home / "media_imports")
    config = Config(hyperspin_dir=str(tmp_path / "hs"), output_dir=str(tmp_path / "out"),
                    rocketlauncher_dir=str(tmp_path / "rl"))
    _file(config.databases_dir / "Main Menu" / "Main Menu.xml",
          b'<menu><game name="NES"/><game name="Hidden"/></menu>')
    _wheel(config, "NES", [("Alpha", ""), ("Bravo", ""), ("Charlie", ""), ("Delta", "<cloneof>Alpha</cloneof>"),
                           ("Echo", ""), ("Foxtrot", "")], "[filters]\nwheels_only=false\n")
    _wheel(config, "Hidden", [("Golf", ""), ("Hotel", "")], "[filters]\nwheels_only=true\n")
    nes = config.media_dir / "NES"
    for game in ("Alpha", "Bravo", "Charlie", "Echo", "Foxtrot"):
        _picture(nes / "Images" / "Wheel" / f"{game}.png", (120, 50), (250, 250, 250, 255))
    _picture(nes / "Images" / "Backgrounds" / "Alpha.png", (160, 90), (30, 90, 200, 255))
    _picture(nes / "Images" / "Artwork3" / "Alpha.png", (60, 80), (200, 200, 0, 255))
    _picture(nes / "Images" / "Artwork4" / "Alpha.png", (50, 40), (0, 200, 0, 255))
    _picture(nes / "Video" / "Bravo.png", (64, 48), (120, 0, 120, 255))
    _file(nes / "Video" / "Charlie.mp4", MP4 + b"a video")
    _picture(config.media_dir / "Main Menu" / "Images" / "Wheel" / "NES.png", (200, 80))
    _picture(config.media_dir / "Hidden" / "Images" / "Wheel" / "Golf.png", (120, 50))
    rl = Path(config.rocketlauncher_dir)
    _file(rl / "Settings" / "Global RocketLauncher.ini",
          f"[Fade]\nFade_Layer_2_Prefix={PREFIX}\nFade_Base_Resolution_Width={SIZE[0]}\n"
          f"Fade_Base_Resolution_Height={SIZE[1]}\n".encode())
    _file(rl / "Settings" / "NES" / "RocketLauncher.ini", b"[Fade]\nFade_Layer_2_Prefix=use_global\n")
    _picture(rl / "Media" / "Fade" / "NES" / "Echo" / "Layer 1.png", (32, 18))
    save_config(config)
    return config


def _fade(cfg, system="NES"):
    return launchscreen.fade_settings(Path(cfg.rocketlauncher_dir), system)


def _plan(cfg, system="NES", **kwargs):
    return genmedia.plan_launch_screens(genmedia.wheel_state(cfg, system), _fade(cfg, system), **kwargs)


def _fade_dir(cfg) -> Path:
    return Path(cfg.rocketlauncher_dir) / "Media" / "Fade"


class FakeTools:
    """clips.Tools whose video is gray except at 60 s, where it is colorful."""

    def __init__(self):
        self.asked: list = []

    def clip_info(self, path):
        return 100.0, True

    def make_frame(self, video, out, at):
        self.asked.append(at)
        img = Image.new("RGB", (64, 36), (90, 90, 90))
        if at == 60.0:
            for x in range(64):
                for y in range(36):
                    img.putpixel((x, y), (255, 30, 30) if (x // 8 + y // 8) % 2 else (30, 220, 60))
        img.save(out)
        return out


# ─── RocketLauncher's settings ────────────────────────────────────────────────

def test_layer_2_is_named_as_rocketlauncher_reads_it(cfg):
    """The wheel says use_global, so Global RocketLauncher.ini's prefix and base resolution count."""
    fade = _fade(cfg)
    assert fade.layer2 == PREFIX
    assert fade.size == SIZE
    assert fade.fade_dir == _fade_dir(cfg)


def test_a_wheels_own_setting_wins_and_rocketlaunchers_default_is_layer_2(cfg):
    rl = Path(cfg.rocketlauncher_dir)
    _file(rl / "Settings" / "NES" / "RocketLauncher.ini", b"[FADE]\nfade_layer_2_prefix=Logo\n")
    assert _fade(cfg).layer2 == "Logo"
    (rl / "Settings" / "Global RocketLauncher.ini").unlink()
    fade = _fade(cfg, "Hidden")
    assert (fade.layer2, fade.size) == ("Layer 2", (1920, 1080))


def test_rocketlauncher_media_path_moves_the_fade_folder(cfg, tmp_path):
    rl = Path(cfg.rocketlauncher_dir)
    _file(rl / "Settings" / "RocketLauncher.ini", b"[Settings]\nRocketLauncher_Media_Path=..\\RL Media\n")
    fade_dir = _fade(cfg).fade_dir
    assert fade_dir.name == "Fade" and fade_dir.parent.resolve() == (tmp_path / "RL Media").resolve()


def test_layer_files_match_the_prefix_in_any_case(tmp_path):
    for name in ("layer 1.PNG", "Layer 1 - b.jpg", "Layer 10.txt", "Layer 2.png", "Background.png"):
        _file(tmp_path / name, b"x")
    assert [p.name for p in launchscreen.layer_files(tmp_path, "Layer 1")] == ["Layer 1 - b.jpg", "layer 1.PNG"]
    assert launchscreen.layer_files(tmp_path / "missing", "Layer 1") == []


# ─── what is made ─────────────────────────────────────────────────────────────

def test_each_game_gets_its_own_picture_as_background(cfg):
    plan = _plan(cfg)
    by_name = {j.name: j for j in plan.jobs}
    assert set(by_name) == {"Alpha", "Bravo", "Charlie", "Foxtrot", "_Default"}
    assert by_name["Alpha"].source.kind == "background"
    assert by_name["Bravo"].source.kind == "still"
    assert by_name["Charlie"].source.kind == "video"
    assert by_name["Foxtrot"].source.kind == ""
    assert [p.parent.name for p in by_name["Alpha"].art] == ["Artwork3", "Artwork4"]
    assert by_name["Alpha"].logo.name == "Alpha.png"
    assert by_name["_Default"].logo.parent.parent.parent.name == "Main Menu"
    assert (plan.have, plan.from_parent) == (1, 1)      # Echo has one; Delta shows Alpha's


def test_your_picture_wins_one_for_all_or_a_folder_by_name(cfg, tmp_path):
    one = _picture(tmp_path / "mine.png")
    plan = _plan(cfg, pictures=launchscreen.Pictures.from_option(str(one)))
    assert {j.source.kind for j in plan.jobs} == {"yours"}
    folder = tmp_path / "pictures"
    _picture(folder / "Charlie.jpg")
    _picture(folder / "NES.png")
    plan = _plan(cfg, pictures=launchscreen.Pictures.from_option(str(folder)))
    kinds = {j.name: j.source.kind for j in plan.jobs}
    assert (kinds["Charlie"], kinds["_Default"], kinds["Alpha"]) == ("yours", "yours", "background")
    with pytest.raises(launchscreen.LaunchScreenError):
        launchscreen.Pictures.from_option(str(tmp_path / "nothing here"))


def test_hidden_games_clones_and_named_games(cfg):
    assert [j.name for j in _plan(cfg, "Hidden").jobs] == ["Golf", "_Default"]
    assert _plan(cfg, "Hidden").hidden == 1
    plan = _plan(cfg, games=["Delta"])
    assert [j.name for j in plan.jobs] == ["Delta"]      # its parent has none: Delta gets its own
    plan = _plan(cfg, games=["Alpha", "Echo"])
    assert [j.name for j in plan.jobs] == ["Alpha"]      # no wheel screen with --game
    _picture(_fade_dir(cfg) / "NES" / "Alpha" / "Layer 1.jpg", (32, 18))
    assert "Delta" not in [j.name for j in _plan(cfg).jobs]
    assert {j.name for j in _plan(cfg, overwrite=True).jobs} >= {"Alpha", "Echo"}


def test_the_wheel_screen_is_left_alone_when_it_has_one(cfg):
    _picture(_fade_dir(cfg) / "NES" / "_Default" / "Horizontal" / "Layer 1 - mine.png", (32, 18))
    plan = _plan(cfg)
    assert plan.wheel_has and "_Default" not in [j.name for j in plan.jobs]
    assert "_Default" not in [j.name for j in _plan(cfg, "Hidden", wheel_screen=False).jobs]


def test_layers_are_drawn_at_the_base_resolution(cfg, tmp_path):
    stage = genmedia.Stage.create(tmp_path / "stage", "test")
    jobs = [j for j in _plan(cfg).jobs if j.name in ("Alpha", "Foxtrot", "_Default")]
    assert genmedia.make_launch_screens(stage, jobs, {"NES": _fade(cfg)}) == []
    stage.finish()
    files = sorted(i.file for i in stage.items)
    assert files == ["RocketLauncher/Fade/NES/Alpha/Extra Layer 1 - Console.png",
                     "RocketLauncher/Fade/NES/Alpha/Layer 1.jpg",
                     "RocketLauncher/Fade/NES/Foxtrot/Extra Layer 1 - Console.png",
                     "RocketLauncher/Fade/NES/Foxtrot/Layer 1.jpg",
                     "RocketLauncher/Fade/NES/_Default/Extra Layer 1 - Console.png",
                     "RocketLauncher/Fade/NES/_Default/Layer 1.jpg"]
    with Image.open(stage.folder / files[1]) as layer1:
        assert (layer1.format, layer1.size) == ("JPEG", SIZE)
    with Image.open(stage.folder / files[0]) as layer2:
        layer2 = layer2.convert("RGBA")
        assert layer2.size == SIZE
        alpha = layer2.getchannel("A")
        assert alpha.getpixel((SIZE[0] // 2, SIZE[1] // 2)) == 0          # the middle is left to the loading bar
        assert alpha.getpixel((SIZE[0] - 20, SIZE[1] - 20)) == 0          # and the bottom right to Layer 4
        assert alpha.crop((0, 0, SIZE[0], SIZE[1] // 3)).getextrema()[1] == 255     # the wheel picture
        assert alpha.crop((0, SIZE[1] * 2 // 3, SIZE[0] // 3, SIZE[1])).getextrema()[1] == 255   # box, cart
    with Image.open(stage.folder / files[2]) as empty:                   # Foxtrot has nothing but a wheel picture
        assert empty.convert("RGBA").getchannel("A").crop((0, SIZE[1] // 2, SIZE[0], SIZE[1])).getextrema() == (0, 0)
    review = (stage.folder / "review.html").read_text(encoding="utf-8")
    assert review.count("class='pic screen'") == 3
    assert "Layer%201.jpg" in review and "Extra%20Layer%201%20-%20Console.png" in review


def test_a_video_gives_its_liveliest_frame_or_the_one_asked_for(cfg, tmp_path):
    stage = genmedia.Stage.create(tmp_path / "stage", "test")
    charlie = [j for j in _plan(cfg).jobs if j.name == "Charlie"]
    tools = FakeTools()
    assert genmedia.make_launch_screens(stage, charlie, {"NES": _fade(cfg)}, tools=tools) == []
    assert tools.asked == [20.0, 40.0, 60.0, 80.0]
    assert "Charlie.mp4, 60 s in" in stage.items[0].note
    tools = FakeTools()
    genmedia.make_launch_screens(genmedia.Stage.create(tmp_path / "stage", "again"), charlie,
                                 {"NES": _fade(cfg)}, tools=tools, frame_at=12.5)
    assert tools.asked == [12.5]


def test_without_ffmpeg_only_the_screens_from_a_video_are_left_out(cfg, tmp_path):
    stage = genmedia.Stage.create(tmp_path / "stage", "test")
    jobs = [j for j in _plan(cfg).jobs if j.name in ("Bravo", "Charlie")]
    errors = genmedia.make_launch_screens(stage, jobs, {"NES": _fade(cfg)})
    assert len(errors) == 1 and "Charlie" in errors[0] and "ffmpeg" in errors[0]
    assert {i.game for i in stage.items} == {"Bravo"}


def test_black_bars_are_cut_off_but_a_dark_scene_is_kept():
    framed = Image.new("RGB", (160, 90), (0, 0, 0))
    framed.paste(Image.new("RGB", (120, 90), (20, 140, 60)), (20, 0))       # a 4:3 game in a 16:9 video
    assert launchscreen.without_bars(framed).size == (120, 90)
    dark = Image.new("RGB", (160, 90), (0, 0, 0))
    dark.paste(Image.new("RGB", (30, 20), (200, 200, 200)), (60, 30))      # a lamp in a dark room
    assert launchscreen.without_bars(dark).size == (160, 90)
    assert launchscreen.without_bars(Image.new("RGB", (16, 9))).size == (16, 9)


def test_frame_command_reads_one_frame():
    cmd = clips.frame_command("ffmpeg", Path("a.mp4"), Path("a.png"), 12.5)
    assert cmd[cmd.index("-ss") + 1] == "12.500" and cmd[cmd.index("-frames:v") + 1] == "1"
    assert cmd.index("-ss") < cmd.index("-i")


# ─── the command, putting in and undo ─────────────────────────────────────────

def _run(*args):
    return CliRunner().invoke(cli, ["generate-media", *args])


def test_dry_run_says_where_they_go_and_what_layer_2_is_called(cfg):
    result = _run("launch-screens", "-s", "NES")
    assert result.exit_code == 0, result.output
    assert "4 game(s)" in result.output and "1 have their own" in result.output
    assert "1 clone(s) show their parent's" in result.output and "the wheel's own screen" in result.output
    assert f'Layer 2 named "{PREFIX}"' in result.output
    assert "5 launch screen(s) to make" in result.output and "DRY RUN" in result.output
    assert not (Path(cfg.output_dir) / "generated-media").exists()


def test_needs_rocketlauncher(cfg):
    cfg.rocketlauncher_dir = ""
    save_config(cfg)
    result = _run("launch-screens", "-s", "NES", "--apply")
    assert result.exit_code == 1 and "rocketlauncher_dir" in result.output


def test_made_put_in_and_taken_out_again(cfg, monkeypatch):
    monkeypatch.setattr(clips, "find_tools", lambda _config: FakeTools())
    result = _run("launch-screens", "-s", "NES", "--put-in", "--apply")
    assert result.exit_code == 0, result.output
    assert "10 file(s) made" in result.output and "10 file(s) put in" in result.output
    fade = _fade_dir(cfg) / "NES"
    for folder in ("Alpha", "Bravo", "Charlie", "Foxtrot", "_Default"):
        assert sorted(p.name for p in (fade / folder).iterdir()) == [f"{PREFIX}.png", "Layer 1.jpg"]
    assert [p.name for p in (fade / "Echo").iterdir()] == ["Layer 1.png"]     # left alone
    assert not (fade / "Delta").exists()                                      # shows Alpha's
    # Taking one game back out finds its title in the batch.
    found = genmedia.find_put_in_files(["NES"], ["Alpha*"], media_scan.MANIFEST_DIR)
    assert sorted(f.dest.name for f in found) == [f"{PREFIX}.png", "Layer 1.jpg"]
    assert {f.title for f in found} == {"Alpha"} and found[0].batch.endswith("launch screens")
    result = _run("undo", "--apply")
    assert result.exit_code == 0, result.output
    assert not list(fade.glob("*/Layer 1.jpg"))
    assert (fade / "Echo" / "Layer 1.png").is_file()


def test_put_in_leaves_a_screen_made_since_and_overwrite_replaces_only_its_own_name(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(clips, "find_tools", lambda _config: FakeTools())
    assert _run("launch-screens", "-s", "NES", "-g", "Alpha", "-g", "Foxtrot", "--apply").exit_code == 0
    stage = genmedia.list_stages(genmedia.stage_root(cfg))[0]
    fade = _fade_dir(cfg) / "NES"
    _picture(fade / "Alpha" / "Layer 1.jpg", (32, 18))
    _picture(fade / "Foxtrot" / "Layer 1 - mine.png", (32, 18))
    plan = {(p.item.game, Path(p.item.file).name): p for p in genmedia.plan_put_in(cfg, stage)}
    assert plan[("Alpha", "Layer 1.jpg")].action == "skip"
    # A screen goes in whole: the batch's Layer 2 would go over Alpha's own background.
    assert plan[("Alpha", f"{PREFIX}.png")].action == "skip"
    assert "goes in whole" in plan[("Alpha", f"{PREFIX}.png")].why
    plan = {(p.item.game, Path(p.item.file).name): p for p in genmedia.plan_put_in(cfg, stage, overwrite=True)}
    assert plan[("Alpha", "Layer 1.jpg")].action == "replace"
    assert plan[("Alpha", f"{PREFIX}.png")].action == "new"
    assert plan[("Foxtrot", "Layer 1.jpg")].action == "skip"
    assert "by hand" in plan[("Foxtrot", "Layer 1.jpg")].why
    assert plan[("Foxtrot", f"{PREFIX}.png")].action == "skip"
    before = (fade / "Alpha" / "Layer 1.jpg").read_bytes()
    result = genmedia.put_in(cfg, stage, list(plan.values()), overwrite=True)
    assert (fade / "Alpha" / "Layer 1.jpg").read_bytes() != before
    assert genmedia.undo_put_in()[1]["errors"] == []
    assert (fade / "Alpha" / "Layer 1.jpg").read_bytes() == before
    assert result.manifest_path is not None


def test_a_screen_left_out_replaces_nothing_until_its_batch_is_named(cfg):
    assert _run("launch-screens", "-s", "NES", "-g", "Bravo", "--apply").exit_code == 0
    root = genmedia.stage_root(cfg)
    [stage] = genmedia.list_stages(root)
    own = _picture(_fade_dir(cfg) / "NES" / "Bravo" / "Layer 1.jpg", (32, 18))
    _run("put-in", stage.name, "--apply")
    assert len(genmedia.Stage.load(stage.folder).left_out) == 2     # the whole screen
    assert genmedia.replaced_by_put_in(cfg, root) == {}
    assert genmedia.replaced_by_put_in(cfg, root, stage.name) == {stage.name: [own]}


def test_a_batch_made_for_another_layer_2_name_is_not_put_in(cfg, monkeypatch):
    assert _run("launch-screens", "-s", "NES", "-g", "Bravo", "--apply").exit_code == 0
    stage = genmedia.list_stages(genmedia.stage_root(cfg))[0]
    _file(Path(cfg.rocketlauncher_dir) / "Settings" / "Global RocketLauncher.ini", b"[Fade]\n")
    plan = {Path(p.item.file).name: p for p in genmedia.plan_put_in(cfg, stage)}
    assert plan[f"{PREFIX}.png"].action == "skip" and "make it again" in plan[f"{PREFIX}.png"].why
    assert plan["Layer 1.jpg"].action == "skip"                  # the screen goes in whole


def test_a_layer_deleted_from_the_batch_does_not_hold_the_other_back(cfg):
    assert _run("launch-screens", "-s", "NES", "-g", "Bravo", "--apply").exit_code == 0
    stage = genmedia.list_stages(genmedia.stage_root(cfg))[0]
    (stage.folder / "RocketLauncher" / "Fade" / "NES" / "Bravo" / f"{PREFIX}.png").unlink()
    plan = {Path(p.item.file).name: p for p in genmedia.plan_put_in(cfg, stage)}
    assert plan["Layer 1.jpg"].action == "new"
    assert plan[f"{PREFIX}.png"].action == "skip"


def test_put_in_without_rocketlauncher_skips_with_a_reason(cfg):
    assert _run("launch-screens", "-s", "NES", "-g", "Bravo", "--apply").exit_code == 0
    stage = genmedia.list_stages(genmedia.stage_root(cfg))[0]
    cfg.rocketlauncher_dir = ""
    plan = genmedia.plan_put_in(cfg, stage)
    assert {p.action for p in plan} == {"skip"} and "rocketlauncher_dir" in plan[0].why
    assert json.loads((stage.folder / genmedia.STAGE_FILE).read_text(encoding="utf-8"))["items"]


def _damaged_png(path: Path) -> Path:
    """A PNG whose picture data breaks off at a chunk with no name in it: a
    bad copy or a failing drive.  Pillow raises SyntaxError for it."""
    import random
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    dots = random.Random(1)
    rows = zlib.compress(b"".join(b"\0" + bytes(dots.randrange(256) for _ in range(64 * 4)) for _ in range(48)))
    return _file(path, b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 48, 8, 6, 0, 0, 0))
                 + chunk(b"IDAT", rows[:6000]) + chunk(b"\1\2\3\4", rows[6000:]))


def test_a_damaged_picture_only_costs_its_own_screen(cfg, tmp_path):
    _damaged_png(cfg.media_dir / "NES" / "Images" / "Artwork3" / "Alpha.png")
    stage = genmedia.Stage.create(tmp_path / "stage", "screens")
    jobs = [job for job in _plan(cfg).jobs if job.name in ("Alpha", "Bravo")]
    assert [job.name for job in jobs] == ["Alpha", "Bravo"]
    (error,) = genmedia.make_launch_screens(stage, jobs, {"NES": _fade(cfg)})
    assert error.startswith("NES > Alpha: Alpha.png can't be read: ")
    assert {item.game for item in stage.items} == {"Bravo"}
