"""Tests for the video box of the plain themes ``theme-fill`` writes.

HyperSpin 1.5 stretches a theme's 1024x768 canvas to the screen, and with
``forceaspect="both"`` a video fills its ``<video>`` box.  The bundled
``theme_blank.zip`` had the whole canvas as its box, so on a 16:9 screen a
4:3 video or still in it played a third too wide.  ``theme-fill`` now gives
each theme the largest box of its video's shape on HyperSpin's screen
(:mod:`spindoctor.video_box`), and ``--refit`` re-sizes the plain themes an
earlier run wrote.

Each test builds a small cabinet in a temp dir, with header-only videos and
stills.
"""
from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import video_box
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.rocketlauncher import fill_default_theme, fill_missing_themes

BUNDLED = Path(__file__).parent.parent / "spindoctor" / "assets" / "theme_blank.zip"
HD = (1920, 1080)


# ── fixtures ──────────────────────────────────────────────────────────────────

def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _mp4(width: int, height: int) -> bytes:
    """An MP4 with only a video track header (``tkhd``) giving its size."""
    tkhd = _box(b"tkhd", b"\x00" * 24 + b"\x00" * 16 + b"\x00" * 36
                + struct.pack(">II", width << 16, height << 16))
    moov = _box(b"moov", _box(b"mvhd", b"\x00" * 100) + _box(b"trak", tkhd))
    return _box(b"ftyp", b"isom\x00\x00\x02\x00") + _box(b"mdat", b"\x00" * 64) + moov


def _flv(width: float, height: float) -> bytes:
    meta = (b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x02"
            + b"\x00\x05width\x00" + struct.pack(">d", width)
            + b"\x00\x06height\x00" + struct.pack(">d", height) + b"\x00\x00\x09")
    return b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00\x12" + struct.pack(">I", len(meta))[1:] + b"\x00" * 7 + meta


def _png(width: int, height: int) -> bytes:
    """A PNG header (signature and IHDR) of *width* x *height*."""
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0) + b"\x00" * 4)


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _cabinet(tmp_path: Path, system: str, media: dict, games=None, resolution=HD) -> Path:
    """A HyperSpin folder with *system*'s *media* (file name -> bytes) in its
    Video folder, a database of *games* (default: one per file) and HyperSpin's
    screen *resolution* in ``Settings\\Settings.ini`` (None: no [Resolution])."""
    hs = tmp_path / "HyperSpin"
    names = games if games is not None else sorted({n.rsplit(".", 1)[0] for n in media})
    if system == "Main Menu":
        _write(hs / "Databases" / "Main Menu" / "Main Menu.xml",
               ("<menu>" + "".join(f'<game name="{g}"/>' for g in names) + "</menu>").encode())
    else:
        _write(hs / "Databases" / system / f"{system}.xml",
               ("<menu>" + "".join(f'<game name="{g}"><description>{g}</description></game>' for g in names)
                + "</menu>").encode())
    ini = "[Main]\nMenu_Mode=hyperspin\n\n"
    if resolution:
        ini += f"[Resolution]\nFullScreen=true\nWidth={resolution[0]}\nHeight={resolution[1]}\n"
    _write(hs / "Settings" / "Settings.ini", ini.encode())
    for name, data in media.items():
        _write(hs / "Media" / system / "Video" / name, data)
    return hs


def _video_tag(theme: Path) -> str:
    """The ``<video ...>`` tag of a theme zip's Theme.xml."""
    with zipfile.ZipFile(theme) as zf:
        text = zf.read("Theme.xml").decode("ascii")
    start = text.index("<video")
    return text[start:text.index(">", start) + 1]


def _attrs(theme: Path) -> dict:
    import re
    return dict(re.findall(r'(\w+)="([^"]*)"', _video_tag(theme)))


def _shown(box) -> float:
    """The shape a box shows on a 1920x1080 screen."""
    return (box[0] * 1920 / 1024) / (box[1] * 1080 / 768)


# ── video_box: shapes and boxes ───────────────────────────────────────────────

@pytest.mark.parametrize("shape, screen, expected", [
    (4 / 3, HD, (768, 768)),             # pillarboxed: 1440 x 1080 px
    (3 / 4, HD, (432, 768)),             # a vertical arcade game: 810 x 1080 px
    (16 / 9, HD, (1024, 768)),           # the screen's own shape: the whole canvas
    (2.0, HD, (1024, 682.7)),            # wider than the screen: letterboxed
    (4 / 3, (1024, 768), (1024, 768)),   # a 4:3 screen
    (16 / 9, (1280, 1024), (1024, 540)),
    (4 / 3, (1080, 1920), (1024, 324)),  # a screen on its side
])
def test_fit_is_the_largest_box_of_the_shape(shape, screen, expected):
    w, h = video_box.fit(shape, screen)
    assert (round(w, 1), round(h, 1)) == pytest.approx(expected)
    assert w <= 1024.001 and h <= 768.001
    assert (w * screen[0] / 1024) / (h * screen[1] / 768) == pytest.approx(shape)


@pytest.mark.parametrize("width, height, system, shape", [
    (640, 480, "Atari 2600", 4 / 3),
    (304, 224, "MAME", 4 / 3),                       # arcade board grids on a 4:3 monitor
    (320, 224, "Sega Genesis", 4 / 3),
    (256, 240, "Nintendo Entertainment System", 4 / 3),
    (320, 200, "Commodore 64", 4 / 3),
    (384, 272, "Commodore 64", 4 / 3),
    (512, 448, "Super Nintendo Entertainment System", 4 / 3),
    (640, 400, "Microsoft MS-DOS", 4 / 3),
    (720, 480, "Sony Playstation 2", 4 / 3),         # an NTSC frame
    (704, 576, "Atari Jaguar", 4 / 3),               # a PAL frame
    (224, 288, "MAME", 3 / 4),                       # a monitor on its side
    (448, 576, "PacMAME", 3 / 4),
    (1280, 720, "PC Games", 16 / 9),
    (854, 480, "Sony PSP Minis", 854 / 480),
    (426, 240, "Anything", 426 / 240),               # wider than a grid: a wide picture
    (680, 480, "Pinball", 680 / 480),                # 480 lines but scaled: its own shape
    (576, 576, "Atari ST", 1.0),                     # nearly square: its own shape
    (240, 160, "Anything", 1.5),                     # a Game Boy Advance's lines aren't a TV's
    (720, 480, "Nintendo Game Boy Advance", 1.5),    # own screen: 3x the LCD, not a TV frame
    (256, 384, "Nintendo DS", 256 / 384),
    (320, 288, "Nintendo Game Boy", 320 / 288),
    (400, 240, "Nintendo 3DS", 400 / 240),
    (384, 224, "Nintendo Virtual Boy", 384 / 224),
    (480, 604, "GCE Vectrex", 480 / 604),
])
def test_real_shape(width, height, system, shape):
    assert video_box.real_shape(width, height, system) == pytest.approx(shape)


@pytest.mark.parametrize("system, own", [
    ("Nintendo Game Boy Advance", True), ("Nintendo DSi", True), ("Nintendo DS", True),
    ("Nintendo 3DS", True), ("Nokia N-Gage 2.0", True), ("Sega Game Gear", True), ("Atari Lynx", True),
    ("Tiger Game.com", True), ("Nintendo Game & Watch", True), ("Handheld Electronic", True),
    ("Sony PSP", True), ("Sony PlayStation Vita", True), ("Nintendo Pokemon Mini", True),
    ("MAME", False), ("Nintendo Entertainment System", False), ("Super Nintendo Entertainment System", False),
    ("Sony Playstation 2", False), ("Commodore 64", False), ("Casino", False), ("Sega Saturn", False),
])
def test_own_screen_systems(system, own):
    assert video_box.own_screen(system) is own


def test_media_shape_reads_videos_and_stills(tmp_path):
    assert video_box.media_shape(_write(tmp_path / "a.mp4", _mp4(304, 224)), "MAME") == pytest.approx(4 / 3)
    assert video_box.media_shape(_write(tmp_path / "b.flv", _flv(1280.0, 720.0))) == pytest.approx(16 / 9)
    assert video_box.media_shape(_write(tmp_path / "c.png", _png(224, 288)), "MAME") == pytest.approx(3 / 4)
    assert video_box.media_shape(_write(tmp_path / "d.png", b"not a picture")) is None
    assert video_box.media_shape(_write(tmp_path / "e.avi", _mp4(640, 480))) is None
    assert video_box.media_shape(tmp_path / "missing.mp4") is None


def test_a_main_menu_video_is_judged_as_its_own_wheel(tmp_path):
    # The same 720x480 frame: 3x a Game Boy Advance's LCD, or an NTSC frame.
    gba = _write(tmp_path / "Nintendo Game Boy Advance.mp4", _mp4(720, 480))
    ps2 = _write(tmp_path / "Sony Playstation 2.mp4", _mp4(720, 480))
    assert video_box.media_shape(gba, "Main Menu") == pytest.approx(1.5)
    assert video_box.media_shape(ps2, "Main Menu") == pytest.approx(4 / 3)


def test_usual_shape_is_the_biggest_group():
    assert video_box.usual_shape([4 / 3] * 5 + [3 / 4] * 3 + [1.5]) == pytest.approx(4 / 3)
    assert video_box.usual_shape([1.32, 1.333, 1.34, 0.75]) == pytest.approx(4 / 3)
    assert video_box.usual_shape([]) is None


def test_wheel_shape_reads_a_sample(tmp_path):
    files = [_write(tmp_path / f"g{n:03}.png", _png(320, 224)) for n in range(60)]
    shape, read = video_box.wheel_shape(files, "Casino")
    assert shape == pytest.approx(4 / 3)
    assert read == video_box.WHEEL_SAMPLE


# ── video_box: the theme zip ──────────────────────────────────────────────────

def test_theme_with_box_changes_only_the_video_box():
    template = BUNDLED.read_bytes()
    new = video_box.theme_with_box(template, video_box.box_for(3 / 4, HD))
    old_zip, new_zip = zipfile.ZipFile(io.BytesIO(template)), zipfile.ZipFile(io.BytesIO(new))
    assert [i.filename for i in new_zip.infolist()] == [i.filename for i in old_zip.infolist()]
    old_xml, new_xml = old_zip.read("Theme.xml").decode(), new_zip.read("Theme.xml").decode()
    # Only the video box's width changes (its height is the canvas's); the
    # background keeps the whole canvas, and every other byte stays.
    assert '<video w="432"' in new_xml
    assert new_xml.replace('<video w="432"', '<video w="1024"', 1) == old_xml
    assert new_zip.getinfo("Theme.xml").date_time == old_zip.getinfo("Theme.xml").date_time


def test_theme_with_box_numbers_and_forceaspect(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Theme.xml", '<Theme>\r\n  <video w="1024" h="768" x="512" y="384" below="false"/>\r\n</Theme>\r\n')
        zf.writestr("Background.png", b"picture")
    new = video_box.theme_with_box(buf.getvalue(), video_box.VideoBox(196.94, 350.0, 0.75))
    theme = _write(tmp_path / "t.zip", new)
    assert _attrs(theme) == {"w": "196.9", "h": "350", "x": "512", "y": "384", "below": "false",
                             "forceaspect": "both"}
    with zipfile.ZipFile(theme) as zf:
        assert zf.read("Background.png") == b"picture"
        assert zf.read("Theme.xml").endswith(b"\r\n</Theme>\r\n")


def test_theme_with_box_needs_a_root_theme_xml_with_a_video():
    def zipped(name, text):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, text)
        return buf.getvalue()

    box = video_box.box_for(4 / 3, HD)
    assert video_box.theme_with_box(zipped("Theme.xml", "<Theme><background w='1'/></Theme>"), box) is None
    assert video_box.theme_with_box(zipped("Old/Theme.xml", '<Theme><video w="1"/></Theme>'), box) is None
    assert video_box.theme_with_box(b"not a zip", box) is None


def test_is_plain_theme():
    template = BUNDLED.read_bytes()
    sized = video_box.theme_with_box(template, video_box.box_for(4 / 3, HD))
    assert video_box.is_plain_theme(template, template)
    assert video_box.is_plain_theme(sized, template)
    # A box moved off center is someone's own theme.
    xml = zipfile.ZipFile(io.BytesIO(sized)).read("Theme.xml")
    at = xml.index(b"<video")
    moved = io.BytesIO()
    with zipfile.ZipFile(moved, "w") as dst:
        dst.writestr("Theme.xml", xml[:at] + xml[at:].replace(b'x="512"', b'x="500"', 1))
    assert not video_box.is_plain_theme(moved.getvalue(), template)
    extra = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(sized)) as src, zipfile.ZipFile(extra, "w") as dst:
        dst.writestr("Theme.xml", src.read("Theme.xml"))
        dst.writestr("Artwork1.png", b"picture")
    assert not video_box.is_plain_theme(extra.getvalue(), template)
    assert not video_box.is_plain_theme(b"not a zip", template)


def _old_look(theme: bytes) -> bytes:
    """*theme* as builds up to 4.0.0 wrote it: playing at once, in front of the list."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(theme)) as src, zipfile.ZipFile(out, "w") as dst:
        xml = src.read("Theme.xml")
        for new, old in ((b'time="1"', b'time="0"'), (b'delay="0.5"', b'delay="0"'),
                         (b' below="true"', b' below="false"')):
            assert xml.count(new) == 1
            xml = xml.replace(new, old)
        dst.writestr("Theme.xml", xml)
    return out.getvalue()


def test_blank_theme_leaves_the_game_list_readable(tmp_path):
    # HyperSpin fades the game list out as the video comes in, and draws a
    # below="false" video over it (both seen on HyperSpin 1.5.1).
    hs = _cabinet(tmp_path, "SNES", {"Game.mp4": _mp4(640, 480)})
    fill_missing_themes(hs, "SNES")
    fill_default_theme(hs, "SNES")
    for name in ("Game", "default"):
        attrs = _attrs(hs / "Media" / "SNES" / "Themes" / f"{name}.zip")
        assert (attrs["time"], attrs["delay"], attrs["below"]) == ("1", "0.5", "true")


@pytest.mark.parametrize("name", ["Favorites", "Most_Played", "Recently_Played", "Recompiled"])
def test_bundled_main_menu_themes_keep_the_video_behind_the_wheel(name):
    assert _attrs(BUNDLED.with_name(f"theme_{name}.zip"))["below"] == "true"


def test_is_plain_theme_knows_the_old_look():
    template = BUNDLED.read_bytes()
    sized = video_box.theme_with_box(template, video_box.box_for(4 / 3, HD))
    assert video_box.is_plain_theme(_old_look(template), template)
    assert video_box.is_plain_theme(_old_look(sized), template)
    # Someone's own timing is their own theme.
    mine = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(sized)) as src, zipfile.ZipFile(mine, "w") as dst:
        dst.writestr("Theme.xml", src.read("Theme.xml").replace(b'time="1"', b'time="3"'))
    assert not video_box.is_plain_theme(mine.getvalue(), template)


def test_refit_updates_the_old_look_even_when_the_box_is_right(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Game.mp4": _mp4(640, 480)})
    themes = hs / "Media" / "SNES" / "Themes"
    sized = video_box.theme_with_box(BUNDLED.read_bytes(), video_box.box_for(4 / 3, HD))
    for name in ("Game", "default"):
        _write(themes / f"{name}.zip", _old_look(sized))
    assert fill_missing_themes(hs, "SNES") == {"Game": "skipped"}
    assert fill_missing_themes(hs, "SNES", refit=True) == {"Game": "refitted"}
    assert fill_default_theme(hs, "SNES", refit=True) == "refitted"
    for name in ("Game", "default"):
        assert video_box.same_theme((themes / f"{name}.zip").read_bytes(), sized)
    assert fill_missing_themes(hs, "SNES", refit=True) == {"Game": "skipped"}
    assert fill_default_theme(hs, "SNES", refit=True) == "skipped"


# ── fill_missing_themes ───────────────────────────────────────────────────────

def test_a_4_3_video_gets_a_4_3_box_on_a_16_9_screen(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Super Mario World.mp4": _mp4(512, 448), "Gradius III.mp4": _mp4(640, 480)})
    boxes = {}
    assert fill_missing_themes(hs, "SNES", boxes=boxes) == {"Gradius III": "installed",
                                                            "Super Mario World": "installed"}
    for game in ("Gradius III", "Super Mario World"):
        theme = hs / "Media" / "SNES" / "Themes" / f"{game}.zip"
        attrs = _attrs(theme)
        assert (attrs["w"], attrs["h"], attrs["x"], attrs["y"], attrs["forceaspect"]) == (
            "768", "768", "512", "384", "both")
        assert _shown((768, 768)) == pytest.approx(4 / 3)
        assert boxes[game] == (768.0, 768.0, pytest.approx(4 / 3), 1)


def test_vertical_and_wide_videos(tmp_path):
    hs = _cabinet(tmp_path, "MAME", {"pacman.mp4": _mp4(224, 288), "wide.flv": _flv(1280.0, 720.0)})
    assert fill_missing_themes(hs, "MAME") == {"pacman": "installed", "wide": "installed"}
    themes = hs / "Media" / "MAME" / "Themes"
    assert (_attrs(themes / "pacman.zip")["w"], _attrs(themes / "pacman.zip")["h"]) == ("432", "768")
    # A 16:9 video on a 16:9 screen fills it: the bundled theme, byte for byte.
    assert (themes / "wide.zip").read_bytes() == BUNDLED.read_bytes()


def test_a_game_with_an_mp4_and_an_flv_gets_the_flvs_box(tmp_path):
    # HyperSpin plays the .flv when a game has both (seen on HyperSpin 1.5.1),
    # so the 4:3 .flv sets the box, not the 16:9 .mp4.
    hs = _cabinet(tmp_path, "SNES", {"Game.flv": _flv(640.0, 480.0), "Game.mp4": _mp4(1280, 720)})
    boxes = {}
    assert fill_missing_themes(hs, "SNES", dry_run=True, boxes=boxes) == {"Game": "dry_run"}
    assert boxes["Game"] == (768.0, 768.0, pytest.approx(4 / 3), 1)
    assert fill_missing_themes(hs, "SNES") == {"Game": "installed"}
    attrs = _attrs(hs / "Media" / "SNES" / "Themes" / "Game.zip")
    assert (attrs["w"], attrs["h"]) == ("768", "768")

def test_unread_video_or_unknown_screen_keeps_the_whole_canvas(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Unread.mp4": b"fake", "Square.mp4": _mp4(640, 480)}, resolution=None)
    boxes = {}
    assert fill_missing_themes(hs, "SNES", boxes=boxes) == {"Square": "installed", "Unread": "installed"}
    themes = hs / "Media" / "SNES" / "Themes"
    assert (themes / "Unread.zip").read_bytes() == BUNDLED.read_bytes()
    assert (themes / "Square.zip").read_bytes() == BUNDLED.read_bytes()
    assert boxes == {}


def test_screen_argument_wins(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Square.mp4": _mp4(640, 480)}, resolution=None)
    assert fill_missing_themes(hs, "SNES", screen=HD) == {"Square": "installed"}
    assert _attrs(hs / "Media" / "SNES" / "Themes" / "Square.zip")["w"] == "768"
    # On a 4:3 screen a 4:3 video fills it.
    hs2 = _cabinet(tmp_path / "b", "SNES", {"Square.mp4": _mp4(640, 480)})
    fill_missing_themes(hs2, "SNES", screen=(1600, 1200))
    assert (hs2 / "Media" / "SNES" / "Themes" / "Square.zip").read_bytes() == BUNDLED.read_bytes()


def test_dry_run_reports_boxes_but_writes_nothing(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Square.mp4": _mp4(640, 480)})
    boxes = {}
    assert fill_missing_themes(hs, "SNES", dry_run=True, boxes=boxes) == {"Square": "dry_run"}
    assert boxes["Square"].w == 768
    assert not (hs / "Media" / "SNES" / "Themes").exists()


def test_main_menu_entries(tmp_path):
    hs = _cabinet(tmp_path, "Main Menu", {
        "Nintendo DSi.mp4": _mp4(640, 480),
        "Nokia N-Gage 2.0.mp4": _mp4(640, 480),
        "Nintendo Game Boy Advance.mp4": _mp4(720, 480),
        "Sony Playstation 2.mp4": _mp4(720, 480),
        "Sony PlayStation Vita.mp4": _mp4(1280, 720),
    })
    assert set(fill_missing_themes(hs, "Main Menu").values()) == {"installed"}
    themes = hs / "Media" / "Main Menu" / "Themes"
    sizes = {p.stem: (_attrs(p)["w"], _attrs(p)["h"]) for p in themes.iterdir()}
    assert sizes == {"Nintendo DSi": ("768", "768"), "Nokia N-Gage 2.0": ("768", "768"),
                     "Nintendo Game Boy Advance": ("864", "768"), "Sony Playstation 2": ("768", "768"),
                     "Sony PlayStation Vita": ("1024", "768")}


def test_refit_resizes_plain_themes_only(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Old.mp4": _mp4(640, 480), "Mine.mp4": _mp4(640, 480),
                                     "Unread.mp4": b"fake"})
    themes = hs / "Media" / "SNES" / "Themes"
    _write(themes / "Old.zip", BUNDLED.read_bytes())          # an earlier theme-fill's
    _write(themes / "Unread.zip", BUNDLED.read_bytes())
    custom = io.BytesIO()
    with zipfile.ZipFile(custom, "w") as zf:
        zf.writestr("Theme.xml", '<Theme><video w="1024" h="768" x="512" y="384" forceaspect="both"/></Theme>')
        zf.writestr("Artwork1.png", b"art")
    _write(themes / "Mine.zip", custom.getvalue())

    # Without --refit nothing existing is touched (as before).
    assert fill_missing_themes(hs, "SNES") == {"Mine": "skipped", "Old": "skipped", "Unread": "skipped"}
    assert (themes / "Old.zip").read_bytes() == BUNDLED.read_bytes()

    boxes = {}
    assert fill_missing_themes(hs, "SNES", refit=True, dry_run=True, boxes=boxes) == {
        "Mine": "skipped", "Old": "dry_run_refit", "Unread": "skipped"}
    assert list(boxes) == ["Old"]
    assert (themes / "Old.zip").read_bytes() == BUNDLED.read_bytes()

    assert fill_missing_themes(hs, "SNES", refit=True) == {"Mine": "skipped", "Old": "refitted",
                                                           "Unread": "skipped"}
    assert (_attrs(themes / "Old.zip")["w"], _attrs(themes / "Old.zip")["h"]) == ("768", "768")
    assert (themes / "Mine.zip").read_bytes() == custom.getvalue()
    assert (themes / "Unread.zip").read_bytes() == BUNDLED.read_bytes()
    # Already right: nothing more to do.
    assert fill_missing_themes(hs, "SNES", refit=True)["Old"] == "skipped"


def test_refit_leaves_a_right_box_alone_however_the_zip_was_packed(tmp_path):
    # A plain theme someone (or another tool) already gave the right box,
    # zipped with other settings: same content, other bytes.
    hs = _cabinet(tmp_path, "Main Menu", {"Nintendo DSi.mp4": _mp4(640, 480)})
    sized = video_box.theme_with_box(BUNDLED.read_bytes(), video_box.box_for(4 / 3, HD))
    repacked = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(sized)) as src, zipfile.ZipFile(repacked, "w", zipfile.ZIP_STORED) as dst:
        dst.writestr(zipfile.ZipInfo("Theme.xml", date_time=(2026, 12, 1, 14, 3, 0)), src.read("Theme.xml"))
    theme = _write(hs / "Media" / "Main Menu" / "Themes" / "Nintendo DSi.zip", repacked.getvalue())
    assert repacked.getvalue() != sized
    assert fill_missing_themes(hs, "Main Menu", refit=True) == {"Nintendo DSi": "skipped"}
    assert theme.read_bytes() == repacked.getvalue()


def test_refit_follows_a_video_that_changed_shape(tmp_path):
    hs = _cabinet(tmp_path, "SNES", {"Game.mp4": _mp4(640, 480)})
    fill_missing_themes(hs, "SNES")
    theme = hs / "Media" / "SNES" / "Themes" / "Game.zip"
    assert _attrs(theme)["w"] == "768"
    _write(hs / "Media" / "SNES" / "Video" / "Game.mp4", _mp4(1920, 1080))
    assert fill_missing_themes(hs, "SNES") == {"Game": "skipped"}
    assert fill_missing_themes(hs, "SNES", refit=True) == {"Game": "refitted"}
    assert theme.read_bytes() == BUNDLED.read_bytes()


def test_refit_does_not_read_big_themes(tmp_path, monkeypatch):
    hs = _cabinet(tmp_path, "SNES", {"Big.mp4": _mp4(640, 480)})
    big = _write(hs / "Media" / "SNES" / "Themes" / "Big.zip", b"PK" + b"\x00" * 200_000)
    read = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: read.append(self.name) or real(self))
    assert fill_missing_themes(hs, "SNES", refit=True) == {"Big": "skipped"}
    assert big.name not in read


# ── fill_default_theme ────────────────────────────────────────────────────────

def test_default_theme_takes_the_wheels_usual_shape(tmp_path):
    # A wheel of 4:3 stills (and one vertical game) plays them in a 4:3 box.
    media = {f"game{n}.png": _png(320, 224) for n in range(6)}
    media["tall.png"] = _png(224, 288)
    media["game0.mp4"] = _mp4(320, 224)   # a video and a still of one game: one counts
    hs = _cabinet(tmp_path, "Casino", media)
    boxes = {}
    assert fill_default_theme(hs, "Casino", boxes=boxes) == "installed"
    theme = hs / "Media" / "Casino" / "Themes" / "default.zip"
    assert (_attrs(theme)["w"], _attrs(theme)["h"], _attrs(theme)["forceaspect"]) == ("768", "768", "both")
    assert boxes["default"].read == 7


def test_default_theme_counts_only_the_wheels_games(tmp_path):
    media = {"a.png": _png(640, 480), "b.png": _png(640, 480)}
    media.update({f"other{n}.png": _png(224, 288) for n in range(5)})
    hs = _cabinet(tmp_path, "Casino", media, games=["a", "b"])
    fill_default_theme(hs, "Casino")
    assert _attrs(hs / "Media" / "Casino" / "Themes" / "default.zip")["w"] == "768"


def test_default_theme_without_media_is_the_bundled_one(tmp_path):
    hs = _cabinet(tmp_path, "MAME", {})
    assert fill_default_theme(hs, "MAME") == "installed"
    assert (hs / "Media" / "MAME" / "Themes" / "default.zip").read_bytes() == BUNDLED.read_bytes()


def test_default_theme_refit(tmp_path):
    hs = _cabinet(tmp_path, "Casino", {"a.png": _png(640, 480)})
    dest = _write(hs / "Media" / "Casino" / "Themes" / "default.zip", BUNDLED.read_bytes())
    assert fill_default_theme(hs, "Casino") == "skipped"
    assert fill_default_theme(hs, "Casino", refit=True, dry_run=True) == "dry_run_refit"
    assert dest.read_bytes() == BUNDLED.read_bytes()
    assert fill_default_theme(hs, "Casino", refit=True) == "refitted"
    assert _attrs(dest)["w"] == "768"
    assert fill_default_theme(hs, "Casino", refit=True) == "skipped"
    _write(dest, b"user-placed-default")
    assert fill_default_theme(hs, "Casino", refit=True) == "skipped"
    assert dest.read_bytes() == b"user-placed-default"


# ── the command ───────────────────────────────────────────────────────────────

def _run(hs: Path, config_home, *args):
    (hs.parent / "roms").mkdir(exist_ok=True)
    save_config(Config(roms_dir=str(hs.parent / "roms"), hyperspin_dir=str(hs)))
    return CliRunner().invoke(cli, ["theme-fill", *args], catch_exceptions=False, env={"COLUMNS": "200"})


def test_command_names_the_screen_and_the_boxes(tmp_path, config_home):
    hs = _cabinet(tmp_path, "MAME", {"galaga.mp4": _mp4(224, 288), "sf2.mp4": _mp4(384, 224),
                                     "unread.avi": b"fake"})
    result = _run(hs, config_home, "--system", "MAME")
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "each video's own shape on the 1920x1080 screen (HyperSpin's Settings.ini, [Resolution])" in out
    assert "3:4 box 432x768" in out and "4:3 box 768x768" in out
    assert "video boxes: 1 3:4, 1 4:3, 1 size not read (whole canvas)" in out
    assert not (hs / "Media" / "MAME" / "Themes").exists()


def test_command_without_videos_says_where_it_looked(tmp_path, config_home):
    out = " ".join(_run(_cabinet(tmp_path, "SNES", {}), config_home, "--system", "SNES").output.split())
    assert "No video files found in Media\\SNES\\Video — nothing to do." in out      # no stray tag


def test_command_screen_option(tmp_path, config_home):
    hs = _cabinet(tmp_path, "SNES", {"Square.mp4": _mp4(640, 480)}, resolution=None)
    out = " ".join(_run(hs, config_home, "--system", "SNES").output.split())
    assert "Screen size unknown (no [Resolution] Width / Height" in out
    result = _run(hs, config_home, "--system", "SNES", "--screen", "1920X1080", "--apply")
    assert result.exit_code == 0, result.output
    assert "on the 1920x1080 screen (--screen)" in " ".join(result.output.split())
    assert _attrs(hs / "Media" / "SNES" / "Themes" / "Square.zip")["w"] == "768"
    for bad in ("1920", "wide", "0x1080", "1920x"):
        result = CliRunner().invoke(cli, ["theme-fill", "--system", "SNES", "--screen", bad])
        assert result.exit_code == 2, (bad, result.output)
        assert "--screen" in result.output


def test_command_default_and_refit(tmp_path, config_home):
    hs = _cabinet(tmp_path, "Casino", {"a.png": _png(320, 224), "b.png": _png(320, 224)})
    out = " ".join(_run(hs, config_home, "--system", "Casino", "--default").output.split())
    assert "would install, 4:3 box 768x768 (the usual shape of 2 video(s) or still(s) read)" in out
    _write(hs / "Media" / "Casino" / "Themes" / "default.zip", BUNDLED.read_bytes())
    out = " ".join(_run(hs, config_home, "--system", "Casino", "--default", "--refit", "--apply").output.split())
    assert "default.zip: blank theme updated, 4:3 box 768x768" in out
    hs2 = _cabinet(tmp_path / "mm", "Main Menu", {"Nintendo DSi.mp4": _mp4(640, 480)})
    _write(hs2 / "Media" / "Main Menu" / "Themes" / "Nintendo DSi.zip", BUNDLED.read_bytes())
    out = " ".join(_run(hs2, config_home, "--system", "Main Menu", "--refit", "--apply").output.split())
    assert "0 theme(s) installed, 0 already present, 1 updated; video boxes: 1 4:3." in out
