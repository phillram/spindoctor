"""Tests for the `doctor` check of themes' video boxes against their videos' shape.

HyperSpin 1.5 lays a theme out on a 1024x768 canvas and stretches it to the
screen; with ``forceaspect="both"``, ``"none"`` or ``"horizontal"`` the video
fills its ``<video>`` box, and with no ``forceaspect`` it keeps its own shape
on the canvas.  A box that isn't the videos' shape on screen plays every clip
too wide or too tall.  A wheel's main theme (``Themes/Default.zip``) is judged
by the videos of the games that use it, and a game's own theme
(``Themes/<game>.zip``) by its video; the Main Menu the same way, its games
being the wheels.  A ``.png`` still in a Video slot counts as the game's clip,
and a picture at a console's own pixel grid as the 4:3 it was made for.  A
theme with no ``<video>`` at all shows no clip: a WARN for a main theme that
games with a clip use, an INFO naming the games whose own theme has none.

Also :func:`spindoctor.introvideo.video_frame_size`, which reads the size from
an MP4 track header (with the pixel shape from its sample entry) or an FLV's
``onMetaData``.

Each test builds a small cabinet in a temp dir, with header-only video files.
"""
from __future__ import annotations

import struct
import zipfile

from spindoctor import health
from spindoctor.config import Config
from spindoctor.introvideo import video_frame_size

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

FULL_SCREEN = {"w": "1024", "h": "768", "x": "512", "y": "384"}
# On a 1920x1080 screen one canvas unit is 1.875 px across and 1.406 down.
BOX_4X3 = {"w": "480", "h": "480"}   # 900 x 675 px
BOX_3X4 = {"w": "270", "h": "480"}   # 506 x 675 px


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _tkhd(width: int, height: int, version: int = 0) -> bytes:
    if version == 1:   # 64-bit times: 88 bytes before the size
        head = b"\x01\x00\x00\x00" + b"\x00" * 32
    else:              # 76 bytes before the size
        head = b"\x00\x00\x00\x00" + b"\x00" * 20
    return _box(b"tkhd", head + b"\x00" * 16 + b"\x00" * 36 + struct.pack(">II", width << 16, height << 16))


def _sample_entry(width: int, height: int, boxes: bytes = b"") -> bytes:
    """A track's ``mdia/minf/stbl/stsd`` with one ``avc1`` entry of the stored
    picture's size, holding *boxes* (``pasp``, ``avcC``)."""
    visual = (b"\x00" * 6 + b"\x00\x01" + b"\x00" * 16 + struct.pack(">HH", width, height)
              + b"\x00\x48\x00\x00" * 2 + b"\x00" * 4 + b"\x00\x01" + b"\x00" * 32 + b"\x00\x18\xff\xff")
    stsd = _box(b"stsd", b"\x00" * 4 + struct.pack(">I", 1) + _box(b"avc1", visual + boxes))
    return _box(b"mdia", _box(b"minf", _box(b"stbl", stsd)))


def _pasp(h: int, v: int) -> bytes:
    return _box(b"pasp", struct.pack(">II", h, v))


class _BitWriter:
    """Writes an H.264 parameter set bit by bit."""

    def __init__(self):
        self.bits = []

    def u(self, n: int, value: int) -> "_BitWriter":
        self.bits += [(value >> (n - 1 - i)) & 1 for i in range(n)]
        return self

    def ue(self, value: int) -> "_BitWriter":
        code = value + 1
        return self.u(code.bit_length() - 1, 0).u(code.bit_length(), code)

    def se(self, value: int) -> "_BitWriter":
        return self.ue(2 * value - 1 if value > 0 else -2 * value)

    def rbsp(self) -> bytes:
        bits = self.bits + [1] + [0] * (-(len(self.bits) + 1) % 8)
        raw = bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))
        out, zeros = bytearray(), 0          # emulation prevention: 00 00 0x -> 00 00 03 0x
        for byte in raw:
            if zeros >= 2 and byte <= 3:
                out.append(3)
                zeros = 0
            out.append(byte)
            zeros = zeros + 1 if byte == 0 else 0
        return bytes(out)


def _avcc(pixel: "tuple[int, int] | int | None", profile: int = 66) -> bytes:
    """An ``avcC`` box whose sequence parameter set (1280x720) gives *pixel*:
    an ``aspect_ratio_idc`` (int), its own ratio (tuple, idc 255), or no VUI."""
    b = _BitWriter().u(8, profile).u(8, 0).u(8, 31).ue(0)
    if profile == 100:
        # 4:2:0, 8-bit, and a scaling matrix whose first list ends at once (delta -8).
        b.ue(1).ue(0).ue(0).u(1, 0).u(1, 1).u(1, 1).se(-8)
        for _ in range(7):
            b.u(1, 0)
    b.ue(0).ue(0).ue(0)                       # frame_num, poc type 0, its lsb
    b.ue(1).u(1, 0).ue(79).ue(44)             # refs, gaps, 80 x 45 macroblocks
    b.u(1, 1).u(1, 1).u(1, 0)                 # frame_mbs_only, direct_8x8, no cropping
    if pixel is None:
        b.u(1, 0)
    elif isinstance(pixel, tuple):
        b.u(1, 1).u(1, 1).u(8, 255).u(16, pixel[0]).u(16, pixel[1])
    else:
        b.u(1, 1).u(1, 1).u(8, pixel)
    b.u(1, 0).u(1, 0).u(1, 0).u(1, 0).u(1, 0)  # rest of the VUI: nothing
    sps = b"\x67" + b.rbsp()
    pps = b"\x68\xce\x38\x80"
    return _box(b"avcC", bytes([1, profile, 0, 31, 0xFF, 0xE1]) + struct.pack(">H", len(sps)) + sps
                + b"\x01" + struct.pack(">H", len(pps)) + pps)


def _mp4(width: int, height: int, version: int = 0, audio_first: bool = False, mdat_first: bool = True,
         entry: bytes = b"") -> bytes:
    tracks = _box(b"trak", _tkhd(width, height, version) + entry)
    if audio_first:
        tracks = _box(b"trak", _tkhd(0, 0)) + tracks
    moov = _box(b"moov", _box(b"mvhd", b"\x00" * 100) + tracks)
    mdat = _box(b"mdat", b"\x00" * 64)
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00")
    return ftyp + (mdat + moov if mdat_first else moov + mdat)


def _flv(width: float, height: float) -> bytes:
    meta = (b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x03"
            b"\x00\x08duration\x00" + struct.pack(">d", 30.0)
            + b"\x00\x05width\x00" + struct.pack(">d", width)
            + b"\x00\x06height\x00" + struct.pack(">d", height) + b"\x00\x00\x09")
    return b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00\x12" + struct.pack(">I", len(meta))[1:] + b"\x00" * 7 + meta


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def _theme_zip(path, attrs, forceaspect="both", name="Theme.xml", extra=()):
    """A theme zip whose *name* entry has a ``<video>`` with *attrs*
    (``forceaspect`` added unless None); *extra* is (name, attrs) of more
    ``Theme.xml`` entries written before it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for entry, more in list(extra) + [(name, attrs)]:
            more = dict(more)
            if forceaspect is not None:
                more.setdefault("forceaspect", forceaspect)
            video = " ".join(f'{k}="{v}"' for k, v in more.items())
            zf.writestr(entry, f'<Theme>\r\n    <video {video} type="none"/>\r\n</Theme>\r\n')
    return path


def _png(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + _box(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))


def _cabinet(tmp_path, wheels, hidden=(), resolution=(1920, 1080), menu=None):
    """A HyperSpin folder.  *wheels* maps wheel name -> dict with ``box``
    (the main theme's ``<video>`` attributes, or None for no theme),
    ``forceaspect`` (None: no attribute), ``videos`` (file name -> bytes),
    ``own`` (game name -> ``<video>`` attributes of its own
    ``Themes/<game>.zip``), ``art`` (games with wheel art), and the
    database: ``games`` (names), ``db`` (its XML games, or None for no
    database), else one game per video.  *menu* is the Main Menu's media,
    a dict with ``box`` (its ``Default.zip``), ``own`` (wheel name ->
    ``<video>`` attributes) and ``videos``."""
    hs = tmp_path / "HyperSpin"
    listed = "".join(f'<game name="{w}" enabled="False"/>' if w in hidden else f'<game name="{w}"/>'
                     for w in wheels)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{listed}</menu>")
    _write(hs / "Settings" / "Settings.ini",
           "[Main]\nMenu_Mode=hyperspin\n\n"
           + (f"[Resolution]\nFullScreen=true\nWidth={resolution[0]}\nHeight={resolution[1]}\n"
              if resolution else ""))
    for wheel, spec in wheels.items():
        if "db" in spec:
            db = spec["db"]
        else:
            names = spec.get("games") or sorted({v.rsplit(".", 1)[0] for v in spec.get("videos", {})}) or ["g1"]
            db = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in names)
        if db is not None:
            _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{db}</menu>")
        _write(hs / "Settings" / f"{wheel}.ini", spec.get("ini", "[filters]\nwheels_only=false\n"))
        if spec.get("box") is not None:
            _theme_zip(hs / "Media" / wheel / "Themes" / spec.get("zip_name", "Default.zip"),
                       spec["box"], spec.get("forceaspect", "both"))
        for game, attrs in spec.get("own", {}).items():
            _theme_zip(hs / "Media" / wheel / "Themes" / f"{game}.zip", attrs)
        for name, data in spec.get("videos", {}).items():
            _write(hs / "Media" / wheel / "Video" / name, data)
        for game in spec.get("art", ()):
            _write(hs / "Media" / wheel / "Images" / "Wheel" / f"{game}.png", b"")
    menu_media = hs / "Media" / "Main Menu"
    for key, spec in (menu or {}).items():
        if key == "box":
            _theme_zip(menu_media / "Themes" / "Default.zip", spec)
        elif key == "own":
            for wheel, attrs in spec.items():
                _theme_zip(menu_media / "Themes" / f"{wheel}.zip", attrs)
        else:
            for name, data in spec.items():
                _write(menu_media / "Video" / name, data)
    return Config(roms_dir=str(tmp_path / "Games"), hyperspin_dir=str(hs)), hs


def _node(chk, system):
    return next(c for c in chk.children if c.name == system)


# ── video_frame_size ────────────────────────────────────────────────────────

def test_frame_size_from_an_mp4_track_header(tmp_path):
    assert video_frame_size(_write(tmp_path / "a.mp4", _mp4(256, 384))) == (256, 384)
    assert video_frame_size(_write(tmp_path / "b.mp4", _mp4(640, 480, version=1))) == (640, 480)
    assert video_frame_size(_write(tmp_path / "c.mov", _mp4(240, 288, mdat_first=False))) == (240, 288)


def test_frame_size_skips_a_track_with_no_size(tmp_path):
    assert video_frame_size(_write(tmp_path / "a.m4v", _mp4(320, 240, audio_first=True))) == (320, 240)


def test_frame_size_from_flv_metadata(tmp_path):
    assert video_frame_size(_write(tmp_path / "a.flv", _flv(320.0, 240.0))) == (320, 240)


def test_frame_size_unknown(tmp_path):
    assert video_frame_size(_write(tmp_path / "a.avi", _mp4(320, 240))) is None
    assert video_frame_size(_write(tmp_path / "b.mp4", b"not a video at all")) is None
    assert video_frame_size(_write(tmp_path / "c.flv", b"FLV\x01" + b"\x00" * 60)) is None
    assert video_frame_size(_write(tmp_path / "d.mp4", _mp4(0, 0))) is None
    assert video_frame_size(tmp_path / "missing.mp4") is None


# ── Theme video shape ───────────────────────────────────────────────────────

def test_full_screen_box_with_tall_handheld_videos_warns(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Nintendo DSi": {
        "box": FULL_SCREEN, "videos": {f"g{i}.mp4": _mp4(256, 384) for i in range(3)}}})
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "Nintendo DSi")
    assert chk.status == WARN and node.status == WARN
    assert node.detail == ("its videos play 2.66x too wide: the theme's video box is 16:9 on the "
                           "1920x1080 screen, its videos are 2:3 (the usual shape of 3 read)")
    assert str(hs / "Media" / "Nintendo DSi" / "Themes" / "Default.zip") in node.fix
    assert 'w x 1.875 : h x 1.406 = video width : height (now w="1024" h="768")' in node.fix
    assert 'for 2:3 videos w="384" h="768" is the largest such box inside it' in node.fix
    assert chk.detail == "1 of 1 wheel theme checked stretches the videos out of shape"


def test_box_in_the_videos_shape_on_screen_is_ok(tmp_path):
    # 313.6 x 501.8 canvas units = 588 x 705.7 px on a 1920x1080 screen: 5:6, as 240x288 clips.
    cfg, _hs = _cabinet(tmp_path, {"Nintendo 3DS": {
        "box": {"w": "313.6", "h": "501.8", "x": "280", "y": "420.1"},
        "videos": {"a.mp4": _mp4(240, 288), "b.mp4": _mp4(240, 288)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail == "the video box of 1 wheel theme matches the videos' shape"


def test_4x3_videos_full_screen_depend_on_the_screen(tmp_path):
    wheels = {"Atari 2600": {"box": FULL_SCREEN, "videos": {"a.mp4": _mp4(640, 480)}}}
    cfg, _hs = _cabinet(tmp_path / "wide", wheels)
    node = _node(health.check_theme_video_shape(cfg), "Atari 2600")
    assert node.status == WARN and node.detail.startswith("its videos play 1.33x too wide:")
    cfg, _hs = _cabinet(tmp_path / "square", wheels, resolution=(1024, 768))
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children


def test_wide_videos_in_a_tall_box_are_too_tall(tmp_path):
    # The Virtual Boy has a screen of its own, so its 384x224 picture keeps its shape.
    cfg, _hs = _cabinet(tmp_path, {"Nintendo Virtual Boy": {
        "box": {"w": "404", "h": "411"}, "videos": {"a.mp4": _mp4(384, 224)}}})
    node = _node(health.check_theme_video_shape(cfg), "Nintendo Virtual Boy")
    assert node.status == WARN and node.detail.startswith("its videos play 1.30x too tall:")


def test_small_differences_pass(tmp_path):
    # 206 x 400 units = 0.69:1 on screen for 2:3 clips: 3% wide, under 5%.
    cfg, _hs = _cabinet(tmp_path, {"Nintendo DS": {
        "box": {"w": "206", "h": "400"}, "videos": {"a.mp4": _mp4(256, 384)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children


def test_the_usual_shape_wins(tmp_path):
    videos = {f"g{i}.mp4": _mp4(256, 384) for i in range(5)}
    videos["odd.mp4"] = _mp4(720, 480)
    videos["odd.flv"] = _flv(720, 480)
    cfg, _hs = _cabinet(tmp_path, {"Nintendo DSi": {"box": FULL_SCREEN, "videos": videos}})
    node = _node(health.check_theme_video_shape(cfg), "Nintendo DSi")
    # One video per game (the .flv before the .mp4), so 6 games' videos.
    assert "its videos are 2:3 (the usual shape of 6 read)" in node.detail
    assert ('Not all its videos are that shape (1 of the 6 read is 3:2: "odd"), and one box '
            "can't fit them all: give those games their own copy of the theme") in node.fix


def test_flv_videos_are_read(tmp_path):
    cfg, _hs = _cabinet(tmp_path, {"Old Wheel": {"box": FULL_SCREEN, "videos": {"a.flv": _flv(320, 240)}}})
    node = _node(health.check_theme_video_shape(cfg), "Old Wheel")
    assert "its videos are 4:3" in node.detail


def test_video_folder_redirect_is_followed(tmp_path):
    shared = tmp_path / "Shared Video"
    _write(shared / "a.mp4", _mp4(256, 384))
    cfg, _hs = _cabinet(tmp_path, {"Nintendo DSi": {
        "box": FULL_SCREEN, "games": ["a"], "ini": f"[video defaults]\npath={shared}\n"}})
    assert _node(health.check_theme_video_shape(cfg), "Nintendo DSi").status == WARN


def test_skipped_wheels(tmp_path):
    tall = {"a.mp4": _mp4(256, 384)}
    cfg, _hs = _cabinet(tmp_path, {
        "No Theme": {"videos": tall},
        # Not a forceaspect HyperSpin was seen to draw, so not judged.
        "Other Aspect": {"box": FULL_SCREEN, "forceaspect": "vertical", "videos": tall},
        "No Videos": {"box": FULL_SCREEN},
        "Unreadable": {"box": FULL_SCREEN, "videos": {"a.mp4": b"junk"}},
        "Bad Box": {"box": {"w": "wide", "h": "768"}, "videos": tall},
        "Hidden": {"box": FULL_SCREEN, "videos": tall},
        # g1's own theme, but g1 has no video (a.mp4 is no game's).
        "Game Theme Only": {"box": FULL_SCREEN, "zip_name": "g1.zip", "games": ["g1"], "videos": tall},
    }, hidden=("Hidden",))
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail == "no theme with a video box to judge and readable videos or stills to check"


def test_theme_names_and_attributes_in_any_case(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Nintendo DSi": {"videos": {"a.mp4": _mp4(256, 384)}}})
    zf = hs / "Media" / "Nintendo DSi" / "Themes" / "default.ZIP"
    _theme_zip(zf, {"W": "1024", "H": "768"}, forceaspect="Both", name="theme.XML")
    node = _node(health.check_theme_video_shape(cfg), "Nintendo DSi")
    assert node.status == WARN and str(zf) in node.fix


def test_no_resolution_or_no_hyperspin_is_info(tmp_path):
    cfg, _hs = _cabinet(tmp_path / "a", {"X": {"box": FULL_SCREEN, "videos": {"a.mp4": _mp4(256, 384)}}},
                        resolution=None)
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == INFO and "no [Resolution] Width / Height" in chk.detail
    chk = health.check_theme_video_shape(Config(roms_dir=str(tmp_path / "G"), hyperspin_dir=str(tmp_path / "none")))
    assert chk.status == INFO and "skipping" in chk.detail


# ── which games use which theme ─────────────────────────────────────────────

def test_main_theme_no_game_uses_is_skipped(tmp_path):
    # Every game has its own theme in its video's shape, so nobody sees the full-screen main theme.
    cfg, _hs = _cabinet(tmp_path, {"Nintendo 3DS": {
        "box": FULL_SCREEN,
        "own": {"a": {"w": "313.6", "h": "501.8"}, "b": {"w": "313.6", "h": "501.8"}},
        "videos": {"a.mp4": _mp4(240, 288), "b.mp4": _mp4(240, 288)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail == ("the video box of 2 game themes match the videos' shape; "
                          "1 wheel theme that no game uses (each has its own) was skipped")


def test_main_theme_is_judged_by_the_games_that_use_it(tmp_path):
    # Two 4:3 games on the 4:3 main theme; five tall games with tall themes of their own.
    tall = {f"t{i}": BOX_3X4 for i in range(5)}
    videos = {f"t{i}.mp4": _mp4(480, 640) for i in range(5)}
    videos.update({"a.mp4": _mp4(640, 480), "b.flv": _flv(640, 480)})
    cfg, _hs = _cabinet(tmp_path, {"CAVE": {"box": BOX_4X3, "own": tall, "videos": videos}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail == "the video box of 1 wheel theme and 5 game themes match the videos' shape"
    node, why = health._main_theme_shape(cfg, "CAVE", (1920, 1080), ["a.mp4", "b.flv"])
    assert node.status == OK and why == "ok" and "its videos are 4:3 (the usual shape of 2 read)" in node.detail
    # By all its videos (the usual shape 3:4), the same main theme would look 1.8x too wide.
    assert health._main_theme_shape(cfg, "CAVE", (1920, 1080))[0].status == WARN


def test_a_game_theme_that_stretches_its_video_warns(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Sega Naomi": {
        "own": {"wide": FULL_SCREEN, "right": BOX_4X3, "tall": BOX_4X3,
                "other aspect": dict(FULL_SCREEN, forceaspect="vertical"), "no video": FULL_SCREEN},
        "games": ["wide", "right", "tall", "other aspect", "no video"],
        "videos": {"wide.mp4": _mp4(640, 480), "right.mp4": _mp4(640, 480), "tall.mp4": _mp4(480, 640),
                   "other aspect.mp4": _mp4(640, 480)}}})
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "Sega Naomi (games' own themes)")
    assert chk.status == WARN and node.status == WARN and len(chk.children) == 1
    assert node.detail == ("2 of 3 games' own themes stretch their video: "
                           '"wide" (1.33x too wide), "tall" (1.77x too wide)')
    assert str(hs / "Media" / "Sega Naomi" / "Themes") + "\\<game>.zip" in node.fix
    assert "give <video> its video's shape on screen, w x 1.875 : h x 1.406 = video width : height" in node.fix
    assert chk.detail == "2 of 3 game themes checked stretch the videos out of shape"


def test_one_game_theme_reads_in_the_singular(tmp_path):
    cfg, _hs = _cabinet(tmp_path, {"Nintendo Game Boy Color": {
        "own": {"zelda": FULL_SCREEN}, "videos": {"zelda.mp4": _mp4(534, 480)}}})
    chk = health.check_theme_video_shape(cfg)
    assert _node(chk, "Nintendo Game Boy Color (games' own themes)").detail == (
        "1 of 1 game's own theme stretches its video: \"zelda\" (1.59x too wide)")
    assert chk.detail == "1 of 1 game theme checked stretches the videos out of shape"


def test_games_not_on_the_wheel_dont_count(tmp_path):
    # Commented out, switched off, or (wheels_only) without wheel art: only "a" is on the wheel,
    # and it has its own theme, so the full-screen main theme is skipped.
    db = ('<game name="a"><description>A</description></game>'
          '<!-- <game name="gone"><description>Gone</description></game> -->'
          '<game name="off"><description>Off</description><enabled>No</enabled></game>'
          '<game name="no art"><description>No art</description></game>')
    tall = _mp4(256, 384)
    cfg, _hs = _cabinet(tmp_path, {"Nintendo DSi": {
        "box": FULL_SCREEN, "db": db, "own": {"a": {"w": "250", "h": "500"}, "no art": FULL_SCREEN},
        "art": ["a", "off"], "ini": "[filters]\nwheels_only=true\n",
        "videos": {"a.mp4": tall, "gone.mp4": tall, "off.mp4": tall, "no art.mp4": tall}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail.endswith("1 wheel theme that no game uses (each has its own) was skipped")


def test_clones_use_their_parents_theme_and_video_when_set(tmp_path):
    db = ('<game name="pac"><description>P</description></game>'
          '<game name="pacc"><description>C</description><cloneof>pac</cloneof></game>')
    spec = {"box": BOX_3X4, "db": db, "own": {"pac": FULL_SCREEN}, "videos": {"pac.mp4": _mp4(640, 480)}}
    on = dict(spec, ini="[themes]\nuse_parent_vids=true\nuse_parent_themes=true\n")
    cfg, _hs = _cabinet(tmp_path / "on", {"MAME": on})
    chk = health.check_theme_video_shape(cfg)
    assert _node(chk, "MAME (games' own themes)").detail.startswith(
        '2 of 2 games\' own themes stretch their video: "pac" (1.33x too wide), "pacc" (1.33x too wide)')
    assert chk.detail.endswith("1 wheel theme that no game uses (each has its own) was skipped")
    # Off: the clone has no video of its own, so only the parent's theme is judged.
    cfg, _hs = _cabinet(tmp_path / "off", {"MAME": spec})
    chk = health.check_theme_video_shape(cfg)
    assert chk.detail == "1 of 1 game theme checked stretches the videos out of shape"
    # Videos only (any case): the clone plays the parent's 4:3 video in the tall main theme.
    vids = dict(spec, ini="[Themes]\nUse_Parent_Vids=TRUE\n")
    cfg, _hs = _cabinet(tmp_path / "vids", {"MAME": vids})
    node = _node(health.check_theme_video_shape(cfg), "MAME")
    assert node.status == WARN and node.detail.startswith("its videos play 1.77x too tall")


def test_videos_of_another_shape_on_the_main_theme_are_info(tmp_path):
    videos = {f"w{i}.mp4": _mp4(640, 480) for i in range(5)}
    videos.update({"Tall B.mp4": _mp4(480, 640), "tall a.mp4": _mp4(480, 640)})
    cfg, hs = _cabinet(tmp_path, {"Nintendo Arcade Systems": {"box": BOX_4X3, "videos": videos}})
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "Nintendo Arcade Systems")
    assert chk.status == INFO and node.status == INFO
    assert node.detail == ('some videos are another shape and play stretched (2 of the 7 read are 3:4: '
                           '"tall a", "Tall B"); the theme\'s video box is 4:3 on the 1920x1080 screen, '
                           "its videos are 4:3 (the usual shape of 7 read)")
    assert node.fix == ("One box can't fit videos of two shapes: give those games their own copy of the theme, "
                        f"{hs / 'Media' / 'Nintendo Arcade Systems' / 'Themes'}\\<game>.zip, with a box of "
                        "their shape (w x 1.875 : h x 1.406 = video width : height)")
    assert chk.detail == ("the video box of 1 wheel theme matches the videos' shape; "
                          "1 wheel theme also stretches the videos of another shape than most")


def test_no_database_judges_the_main_theme_by_all_videos(tmp_path):
    cfg, _hs = _cabinet(tmp_path, {"Nintendo DSi": {
        "box": FULL_SCREEN, "db": None, "videos": {"x.mp4": _mp4(256, 384), "y.mp4": _mp4(256, 384)}}})
    node = _node(health.check_theme_video_shape(cfg), "Nintendo DSi")
    assert node.status == WARN and "(the usual shape of 2 read)" in node.detail


# ── every forceaspect HyperSpin draws ───────────────────────────────────────

def test_none_and_horizontal_fill_the_box_like_both(tmp_path):
    wheels = {name: {"box": FULL_SCREEN, "forceaspect": aspect, "videos": {"a.mp4": _mp4(640, 480)}}
              for name, aspect in (("Super Nintendo", "none"), ("NES", "Horizontal"), ("SNES", "both"))}
    chk = health.check_theme_video_shape(_cabinet(tmp_path, wheels)[0])
    for name in wheels:
        node = _node(chk, name)
        assert node.status == WARN and node.detail.startswith(
            "its videos play 1.33x too wide: the theme's video box is 16:9 on the 1920x1080 screen")
    assert chk.detail == "3 of 3 wheel themes checked stretch the videos out of shape"


def test_no_forceaspect_keeps_the_clip_shape_on_the_canvas(tmp_path):
    # A box already 4:3 on screen, but with no forceaspect HyperSpin keeps the clip's 4:3 on the
    # 4:3 canvas, and the 16:9 screen draws that a third wider.
    wheels = {"Sega Model 2": {"box": BOX_4X3, "forceaspect": None, "videos": {"a.mp4": _mp4(640, 480)},
                               "games": ["a", "b"]}}
    cfg, hs = _cabinet(tmp_path / "wide", wheels)
    # b's own theme, with no forceaspect either.
    _theme_zip(hs / "Media" / "Sega Model 2" / "Themes" / "b.zip", BOX_4X3, forceaspect=None)
    _write(hs / "Media" / "Sega Model 2" / "Video" / "b.mp4", _mp4(640, 480))
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "Sega Model 2")
    assert node.status == WARN
    assert node.detail == ("its videos play 1.33x too wide: the theme's <video> has no forceaspect, so each "
                           "video keeps its own shape on the 1024x768 canvas, which the 1920x1080 screen draws "
                           "1.33x as wide; its videos are 4:3 (the usual shape of 1 read)")
    assert ('(now w="480" h="480" and no forceaspect), and forceaspect="both": '
            'for 4:3 videos w="480" h="480" is the largest such box inside it') in node.fix
    assert _node(chk, "Sega Model 2 (games' own themes)").detail == (
        "1 of 1 game's own theme stretches its video: \"b\" (1.33x too wide)")
    # 16:10: the canvas is drawn 1.2x as wide; 4:3: not stretched at all.
    cfg, _hs = _cabinet(tmp_path / "1610", wheels, resolution=(1920, 1200))
    assert _node(health.check_theme_video_shape(cfg), "Sega Model 2").detail.startswith(
        "its videos play 1.20x too wide")
    cfg, _hs = _cabinet(tmp_path / "43", wheels, resolution=(1600, 1200))
    assert health.check_theme_video_shape(cfg).status == OK


# ── the Main Menu ───────────────────────────────────────────────────────────

def test_main_menu_themes_are_checked(tmp_path):
    menu = {"own": {"Nintendo DS": dict(FULL_SCREEN, forceaspect="none"),
                    "Sega Genesis": dict(BOX_4X3, forceaspect="both"),
                    "Hidden Wheel": dict(FULL_SCREEN, forceaspect="both")},
            "videos": {"Nintendo DS.mp4": _mp4(256, 384), "Sega Genesis.mp4": _mp4(640, 480),
                       "Hidden Wheel.mp4": _mp4(256, 384)}}
    cfg, hs = _cabinet(tmp_path, {"Nintendo DS": {}, "Sega Genesis": {}, "Hidden Wheel": {}},
                       hidden=("Hidden Wheel",), menu=menu)
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "Main Menu (wheels' own themes)")
    assert chk.status == WARN and node.status == WARN and len(chk.children) == 1
    assert node.detail == "1 of 2 wheels' own themes stretches its video: \"Nintendo DS\" (2.66x too wide)"
    assert str(hs / "Media" / "Main Menu" / "Themes") + "\\<wheel>.zip" in node.fix
    assert chk.detail == "1 of 2 Main Menu themes checked stretches the videos out of shape"


def test_main_menu_default_theme_is_judged_by_the_wheels_on_it(tmp_path):
    menu = {"box": FULL_SCREEN, "own": {"Nintendo DS": {"w": "250", "h": "500", "forceaspect": "both"}},
            "videos": {"Atari 2600.mp4": _mp4(640, 480), "Atari 7800.flv": _flv(640, 480),
                       "Nintendo DS.mp4": _mp4(256, 384)}}
    wheels = {"Atari 2600": {"box": BOX_4X3, "videos": {"a.mp4": _mp4(640, 480)}},
              "Atari 7800": {}, "Nintendo DS": {}}
    chk = health.check_theme_video_shape(_cabinet(tmp_path, wheels, menu=menu)[0])
    node = _node(chk, "Main Menu")
    assert node.status == WARN and node.detail.startswith("its videos play 1.33x too wide:")
    assert "(the usual shape of 2 read)" in node.detail
    # The Main Menu's Default.zip and the DS's own Main Menu theme; Atari 2600's own 4:3 wheel theme.
    assert chk.detail == ("1 of 2 Main Menu themes and 0 of 1 wheel theme checked stretch the videos "
                          "out of shape")


# ── stills in Video slots ───────────────────────────────────────────────────

def test_png_stills_in_video_slots_are_judged(tmp_path):
    cfg, _hs = _cabinet(tmp_path, {"Casino": {
        "box": FULL_SCREEN, "videos": {"a.png": _png(640, 480), "b.png": _png(640, 480), "c.png": b"junk"}}})
    node = _node(health.check_theme_video_shape(cfg), "Casino")
    assert node.status == WARN
    assert node.detail.startswith("its videos play 1.33x too wide:")
    assert "its videos are 4:3 (the usual shape of 2 read)" in node.detail


def test_a_video_is_played_before_a_still(tmp_path):
    # Each game's own 4:3 theme: right for its 4:3 video, but its 3:4 still would be stretched.
    cfg, _hs = _cabinet(tmp_path, {"Apple II": {
        "own": {"g": BOX_4X3, "h": BOX_4X3}, "games": ["g", "h"],
        "videos": {"g.png": _png(480, 640), "g.mp4": _mp4(640, 480),
                   "h.png": _png(480, 640), "h.flv": _flv(640, 480)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail == "the video box of 2 game themes match the videos' shape"


# ── the real shape of a clip ────────────────────────────────────────────────

def test_clip_shape_of_pixel_grids(tmp_path):
    def shape(name, data, system="MAME"):
        found = health._clip_shape(_write(tmp_path / name, data), system)
        return tuple(round(s, 3) for s in found)

    assert shape("mame.png", _png(304, 224)) == (1.357, 1.333)        # an arcade snap: 4:3
    assert shape("cps.png", _png(384, 224)) == (1.714, 1.333)
    assert shape("pac.png", _png(224, 288)) == (0.778, 0.75)          # a vertical game: 3:4
    assert shape("williams.png", _png(292, 240)) == (1.217, 1.333)
    assert shape("c64.png", _png(320, 200), "Commodore 64") == (1.6, 1.333)   # 200 lines
    assert shape("c64b.mp4", _mp4(384, 272), "Commodore 64") == (1.412, 1.333)
    assert shape("snes.mp4", _mp4(512, 448), "Super Nintendo") == (1.143, 1.333)
    assert shape("ntsc.mp4", _mp4(720, 480), "Commodore 64") == (1.5, 1.333)
    assert shape("pal.mp4", _mp4(704, 576), "Amiga") == (1.222, 1.333)
    # Not a grid: a picture of its own shape, a wide or nearly square one.
    assert shape("hd.mp4", _mp4(1280, 720)) == (1.778, 1.778)
    assert shape("wide.mp4", _mp4(426, 240)) == (1.775, 1.775)
    assert shape("square.png", _png(240, 240)) == (1.0, 1.0)
    # A wheel with a screen of its own keeps its clips' shape, whatever their size.
    assert shape("gba.mp4", _mp4(720, 480), "Nintendo Game Boy Advance") == (1.5, 1.5)
    assert shape("ds.mp4", _mp4(256, 384), "Nintendo DS") == (0.667, 0.667)
    assert shape("3ds.png", _png(400, 240), "Nintendo 3DS") == (1.667, 1.667)
    assert shape("ngage.mp4", _mp4(240, 292), "Nokia N-Gage") == (0.822, 0.822)
    assert shape("vb.mp4", _mp4(384, 224), "Nintendo Virtual Boy") == (1.714, 1.714)
    # On the Main Menu a clip is its wheel's (the file's name).
    assert shape("Nintendo Game Boy Advance.mp4", _mp4(720, 480), "Main Menu") == (1.5, 1.5)
    assert shape("Commodore 64.png", _png(320, 200), "Main Menu") == (1.6, 1.333)
    assert health._clip_shape(_write(tmp_path / "bad.png", b"junk")) is None


def test_pixel_grid_pictures_are_judged_as_4x3(tmp_path):
    videos = {"a.png": _png(320, 200), "b.png": _png(320, 200), "c.mp4": _mp4(384, 272)}
    cfg, _hs = _cabinet(tmp_path / "box43", {"Commodore 64": {"box": BOX_4X3, "videos": videos}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    # A full-screen box: 1.33x too wide (by the files' own 16:10 it would look only 1.11x).
    cfg, _hs = _cabinet(tmp_path / "full", {"Commodore 64": {"box": FULL_SCREEN, "videos": videos}})
    node = _node(health.check_theme_video_shape(cfg), "Commodore 64")
    assert node.detail.startswith("its videos play 1.33x too wide:")
    # A vertical arcade snap in a 3:4 box; a 3:2 Game Boy Advance clip in a 3:2 box.
    cfg, _hs = _cabinet(tmp_path / "more", {
        "PacMAME": {"box": BOX_3X4, "videos": {"a.png": _png(224, 256)}},
        "Nintendo Game Boy Advance": {"box": {"w": "450", "h": "400"}, "videos": {"a.mp4": _mp4(720, 480)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children


def test_frame_size_applies_the_pixel_shape(tmp_path):
    def size(name, data):
        return video_frame_size(_write(tmp_path / name, data))

    # The track header gives the stored size; the sample entry's pasp box gives 3:4 pixels.
    assert size("a.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720, _pasp(3, 4)))) == (960, 720)
    # The header already gives the display size: kept.
    assert size("b.mp4", _mp4(960, 720, entry=_sample_entry(1280, 720, _pasp(3, 4)))) == (960, 720)
    assert size("c.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720, _pasp(1, 1)))) == (1280, 720)
    assert size("d.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720))) == (1280, 720)
    # No pasp: the H.264 picture's own aspect_ratio_idc (255 = its own ratio, 14 = 4:3).
    assert size("e.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720, _avcc((3, 4))))) == (960, 720)
    assert size("f.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720, _avcc(14, profile=100)))) == (1707, 720)
    assert size("g.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720, _avcc(None)))) == (1280, 720)
    assert size("h.mp4", _mp4(1280, 720, entry=_sample_entry(1280, 720, _avcc(1)))) == (1280, 720)
    # A cut-off parameter set is ignored.
    broken = _sample_entry(1280, 720, _box(b"avcC", bytes([1, 66, 0, 31, 0xFF, 0xE1, 0, 3, 0x67, 66, 0])))
    assert size("i.mp4", _mp4(1280, 720, entry=broken)) == (1280, 720)


def test_pixel_shape_counts_in_the_check(tmp_path):
    # 1280x720 pictures with 3:4 pixels are 4:3: right in a 4:3 box.
    clip = _mp4(1280, 720, entry=_sample_entry(1280, 720, _pasp(3, 4)))
    cfg, _hs = _cabinet(tmp_path, {"Flash Games": {"box": BOX_4X3, "videos": {"a.mp4": clip}}})
    assert health.check_theme_video_shape(cfg).status == OK


# ── which Theme.xml ─────────────────────────────────────────────────────────

def test_the_root_theme_xml_is_read(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Sega Hikaru": {"videos": {"a.mp4": _mp4(640, 480)}}})
    theme = hs / "Media" / "Sega Hikaru" / "Themes" / "Default.zip"
    # An unused copy in a folder comes first in the zip; HyperSpin reads the root one.
    _theme_zip(theme, BOX_4X3, extra=[("Old/Theme.xml", FULL_SCREEN)])
    assert health.check_theme_video_shape(cfg).status == OK
    # With none at the root, the one in a folder is read.
    _theme_zip(theme, FULL_SCREEN, name="Sega Hikaru/Theme.xml")
    assert _node(health.check_theme_video_shape(cfg), "Sega Hikaru").status == WARN


# ── the 10% line ────────────────────────────────────────────────────────────

def test_ten_percent_warns_and_five_to_nine_is_listed(tmp_path):
    # 4:3 clips; on screen a w x 400 box is w/400 x 1.333 wide: 440 is 10% too wide, 428 7%, 412 3%.
    videos = {f"{g}.mp4": _mp4(640, 480) for g in ("a", "b", "c")}
    own = {"a": {"w": "440", "h": "400"}, "b": {"w": "428", "h": "400"}, "c": {"w": "412", "h": "400"}}
    cfg, _hs = _cabinet(tmp_path / "own", {"Neo Geo": {"own": own, "videos": videos}})
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "Neo Geo (games' own themes)")
    assert node.status == WARN
    assert node.detail == ('1 of 3 games\' own themes stretches its video: "a" (1.10x too wide); '
                           '1 more plays its video a little out of shape (5-9%): "b" (1.07x too wide)')
    assert chk.detail == ("1 of 3 game themes checked stretches the videos out of shape; "
                          "1 theme shows the videos a little out of shape (5-9%)")
    # 5-9% only: listed as INFO.
    cfg, _hs = _cabinet(tmp_path / "slight", {"Neo Geo": {"own": {"b": own["b"]}, "videos": {"b.mp4": _mp4(640, 480)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == INFO
    assert _node(chk, "Neo Geo (games' own themes)").detail == (
        '1 of 1 game\'s own theme plays its video a little out of shape (5-9%): "b" (1.07x too wide)')
    assert chk.detail == ("the video box of 1 game theme is within 10% of the videos' shape; "
                          "1 theme shows the videos a little out of shape (5-9%)")
    # A main theme 7% out: INFO, with the box to aim for.
    cfg, _hs = _cabinet(tmp_path / "main", {"Neo Geo": {"box": own["b"], "videos": videos}})
    node, why = health._main_theme_shape(cfg, "Neo Geo", (1920, 1080))
    assert node.status == INFO and why == "slight"
    assert node.detail.startswith("its videos play 1.07x too wide, 7% out of shape (under 10%): "
                                  "the theme's video box is 1.43:1 on the 1920x1080 screen")
    assert 'for 4:3 videos w="400" h="400" is the largest such box inside it' in node.fix
    # Under 5%: OK.
    cfg, _hs = _cabinet(tmp_path / "ok", {"Neo Geo": {"box": own["c"], "videos": videos}})
    assert health.check_theme_video_shape(cfg).status == OK
    # 9.7% is under the line, and says so (cut to 1.09x, not rounded up to 1.10x).
    cfg, _hs = _cabinet(tmp_path / "line", {"Neo Geo": {"own": {"d": {"w": "438.8", "h": "400"}},
                                                        "videos": {"d.mp4": _mp4(640, 480)}}})
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == INFO and '"d" (1.09x too wide)' in chk.children[0].detail


# ── themes with no video box ────────────────────────────────────────────────

def _theme_without_video(path, body='<artwork1 x="512" y="384" type="fade" start="none" rest="none"/>',
                         name="Theme.xml", extra=()):
    """A theme zip whose *name* entry has *body* (by default one artwork,
    no ``<video>``); *extra* is (name, text) of entries written before it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for entry, text in extra:
            zf.writestr(entry, text)
        zf.writestr(name, f"<Theme>\r\n    {body}\r\n</Theme>\r\n")
        zf.writestr("Artwork1.png", _png(10, 10))
    return path


def test_a_main_theme_with_no_video_box_warns(tmp_path):
    # Two videos and a still at the NES's 256x240 pixel grid (4:3), none of them shown.
    cfg, hs = _cabinet(tmp_path, {"NES Hacks": {
        "videos": {"a.mp4": _mp4(256, 240), "b.flv": _flv(256, 240), "c.png": _png(256, 240)}}})
    theme = _theme_without_video(hs / "Media" / "NES Hacks" / "Themes" / "Default.zip")
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "NES Hacks")
    assert chk.status == WARN and node.status == WARN and len(chk.children) == 1
    assert node.detail == ("its theme has no <video> element, so HyperSpin shows no video or still with it, "
                           "though 3 games that use it have one")
    assert node.fix == (f"Add a <video> box to Theme.xml in {theme}, the videos' shape on screen "
                        "(w x 1.875 : h x 1.406 = video width : height; its videos are 4:3), "
                        'with forceaspect="both"; x and y are the box\'s center on the 1024x768 canvas. '
                        "Or use a theme made for this system")
    assert chk.detail == "1 wheel theme has no video box, so 3 videos or stills aren't shown"


def test_a_theme_with_no_video_box_and_nothing_to_show_is_quiet(tmp_path):
    cfg, hs = _cabinet(tmp_path, {
        "No Clips": {"games": ["a", "b"]},
        # Its only game has its own theme, so nobody sees the main one.
        "All Own": {"own": {"a": BOX_4X3}, "videos": {"a.mp4": _mp4(640, 480)}},
        # Not a theme HyperSpin can read.
        "No Theme XML": {"videos": {"a.mp4": _mp4(640, 480)}}})
    for wheel in ("No Clips", "All Own"):
        _theme_without_video(hs / "Media" / wheel / "Themes" / "Default.zip")
    with zipfile.ZipFile(_write(hs / "Media" / "No Theme XML" / "Themes" / "Default.zip", b""), "w") as zf:
        zf.writestr("Artwork1.png", _png(10, 10))
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == OK and not chk.children
    assert chk.detail == "the video box of 1 game theme matches the videos' shape"


def _damage(path):
    """Break the packed data of a one-file theme zip, leaving its file list whole."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Theme.xml", "<Theme><video/></Theme>" * 50)
    data = bytearray(path.read_bytes())
    start = 30 + len("Theme.xml")
    data[start:start + 8] = b"\xff" * 8
    path.write_bytes(bytes(data))


def test_a_damaged_theme_is_named_and_the_others_are_still_checked(tmp_path):
    tall, clip = {"w": "270", "h": "480"}, _mp4(640, 480)
    cfg, hs = _cabinet(tmp_path, {
        "MAME": {"own": {"broken": tall, "stretched": tall}, "videos": {"broken.mp4": clip, "stretched.mp4": clip}},
        "NES": {"box": tall, "videos": {"a.mp4": clip}},
        "SNES": {"box": FULL_SCREEN, "videos": {"a.mp4": clip}}})
    _damage(hs / "Media" / "MAME" / "Themes" / "broken.zip")
    _write(hs / "Media" / "NES" / "Themes" / "Default.zip", b"junk")
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == WARN
    node = _node(chk, "MAME (damaged themes)")
    assert node.status == WARN and node.detail.startswith("1 theme zip can't be read, so it wasn't checked: broken.zip (")
    assert str(hs / "Media" / "MAME" / "Themes") in node.fix
    assert "Default.zip (File is not a zip file)" in _node(chk, "NES (damaged themes)").detail
    assert '"stretched"' in _node(chk, "MAME (games' own themes)").detail
    assert _node(chk, "SNES").status == WARN
    assert chk.detail.endswith("; 2 theme zips can't be read")


def test_games_own_themes_with_no_video_box_are_listed(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"MAME": {
        "own": {"ok": BOX_4X3}, "games": ["ok", "sf", "kof", "none"],
        "videos": {"ok.mp4": _mp4(640, 480), "sf.mp4": _mp4(384, 224), "kof.png": _png(304, 224)}}})
    themes = hs / "Media" / "MAME" / "Themes"
    for game in ("sf", "kof", "none"):        # "none" has no video or still: nothing to miss.
        _theme_without_video(themes / f"{game}.zip")
    chk = health.check_theme_video_shape(cfg)
    node = _node(chk, "MAME (games' own themes with no video box)")
    # Only listed: a game's own theme may be made without a video on purpose.
    assert chk.status == INFO and node.status == INFO and len(chk.children) == 1
    assert node.detail == ("2 of 3 games' own themes have no <video> element, so their videos or stills "
                           'never show: "sf", "kof"')
    assert node.fix == (f"Add a <video> box to Theme.xml in each one's {themes}\\<game>.zip, its video's shape "
                        "on screen (w x 1.875 : h x 1.406 = video width : height), with forceaspect=\"both\", "
                        "or take that zip out of Themes so the game uses the wheel's theme. "
                        "A theme made without a video on purpose can stay as it is")
    assert chk.detail == ("2 game themes have no video box, so 2 videos or stills aren't shown; "
                          "the video box of 1 game theme matches the videos' shape")
    # One alone reads in the singular.
    cfg, hs = _cabinet(tmp_path / "one", {"Zinc": {"games": ["tgm"], "videos": {"tgm.mp4": _mp4(640, 480)}}})
    _theme_without_video(hs / "Media" / "Zinc" / "Themes" / "tgm.zip")
    chk = health.check_theme_video_shape(cfg)
    assert _node(chk, "Zinc (games' own themes with no video box)").detail == (
        '1 of 1 game\'s own theme has no <video> element, so its video or still never shows: "tgm"')
    assert chk.detail == "1 game theme has no video box, so 1 video or still isn't shown"


def test_parent_videos_and_themes_count_for_a_theme_with_no_video_box(tmp_path):
    db = ('<game name="pac"><description>P</description></game>'
          '<game name="pacc"><description>C</description><cloneof>pac</cloneof></game>')
    videos = {"pac.mp4": _mp4(640, 480)}
    # use_parent_vids: the clone plays its parent's video, so both games lose one.
    cfg, hs = _cabinet(tmp_path / "vids", {"MAME": {"db": db, "videos": videos,
                                                    "ini": "[themes]\nuse_parent_vids=true\n"}})
    _theme_without_video(hs / "Media" / "MAME" / "Themes" / "Default.zip")
    chk = health.check_theme_video_shape(cfg)
    assert _node(chk, "MAME").detail.endswith("though 2 games that use it have one")
    assert chk.detail == "1 wheel theme has no video box, so 2 videos or stills aren't shown"
    # Off: only the parent has a video.
    cfg, hs = _cabinet(tmp_path / "off", {"MAME": {"db": db, "videos": videos}})
    _theme_without_video(hs / "Media" / "MAME" / "Themes" / "Default.zip")
    chk = health.check_theme_video_shape(cfg)
    assert _node(chk, "MAME").detail.endswith("though 1 game that uses it has one")
    assert chk.detail == "1 wheel theme has no video box, so 1 video or still isn't shown"
    # use_parent_themes too: the clone uses its parent's own theme, which has no video box.
    cfg, hs = _cabinet(tmp_path / "themes", {"MAME": {
        "db": db, "videos": videos, "box": BOX_4X3,
        "ini": "[themes]\nuse_parent_vids=true\nuse_parent_themes=true\n"}})
    _theme_without_video(hs / "Media" / "MAME" / "Themes" / "pac.zip")
    chk = health.check_theme_video_shape(cfg)
    assert _node(chk, "MAME (games' own themes with no video box)").detail.endswith(': "pac", "pacc"')
    assert chk.detail == ("2 game themes have no video box, so 2 videos or stills aren't shown; "
                          "1 wheel theme that no game uses (each has its own) was skipped")


def test_main_menu_themes_with_no_video_box(tmp_path):
    menu = {"videos": {"Atari 2600.mp4": _mp4(640, 480), "Atari 7800.mp4": _mp4(640, 480),
                       "Nintendo DS.mp4": _mp4(256, 384)}}
    cfg, hs = _cabinet(tmp_path, {"Atari 2600": {}, "Atari 7800": {}, "Nintendo DS": {}}, menu=menu)
    themes = hs / "Media" / "Main Menu" / "Themes"
    _theme_without_video(themes / "Default.zip")
    _theme_without_video(themes / "Nintendo DS.zip")
    chk = health.check_theme_video_shape(cfg)
    assert chk.status == WARN
    main = _node(chk, "Main Menu")
    assert main.status == WARN and main.detail.endswith("though 2 wheels that use it have one")
    assert "its videos are 4:3" in main.fix
    own = _node(chk, "Main Menu (wheels' own themes with no video box)")
    assert own.status == INFO
    assert own.detail == ('1 of 1 wheel\'s own theme has no <video> element, so its video or still never shows: '
                          '"Nintendo DS"')
    assert f"{themes}\\<wheel>.zip" in own.fix and "so the wheel uses the Main Menu's theme" in own.fix
    assert chk.detail == "2 Main Menu themes have no video box, so 3 videos or stills aren't shown"


def test_a_video_box_inside_a_comment_does_not_count(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"Sega Hikaru": {"videos": {"a.mp4": _mp4(640, 480)}}})
    theme = hs / "Media" / "Sega Hikaru" / "Themes" / "Default.zip"
    old = '<!-- <video w="1024" h="768" x="512" y="384" forceaspect="both"/> -->'
    _theme_without_video(theme, body=old)
    node = _node(health.check_theme_video_shape(cfg), "Sega Hikaru")
    assert node.status == WARN and node.detail.startswith("its theme has no <video> element")
    # The box after the comment is the one HyperSpin draws: 4:3, right for 4:3 videos.
    _theme_without_video(theme, body=old + '\r\n    <video w="480" h="480" x="512" y="384" forceaspect="both"/>')
    assert health.check_theme_video_shape(cfg).status == OK


def test_only_the_root_theme_xml_counts_for_a_video_box(tmp_path):
    # A copy in a folder has a video box, but HyperSpin reads the root Theme.xml, which has none.
    cfg, hs = _cabinet(tmp_path, {"Slots": {"videos": {"a.mp4": _mp4(640, 480)}}})
    _theme_without_video(hs / "Media" / "Slots" / "Themes" / "Default.zip",
                         extra=[("Slots/Theme.xml", '<Theme><video w="480" h="480" forceaspect="both"/></Theme>')])
    node = _node(health.check_theme_video_shape(cfg), "Slots")
    assert node.status == WARN and node.detail.startswith("its theme has no <video> element")


def test_no_database_counts_every_clip_for_a_theme_with_no_video_box(tmp_path):
    cfg, hs = _cabinet(tmp_path, {"NES Hacks": {
        "db": None, "videos": {"x.mp4": _mp4(256, 240), "y.png": _png(256, 240)}}})
    _theme_without_video(hs / "Media" / "NES Hacks" / "Themes" / "Default.zip")
    node = _node(health.check_theme_video_shape(cfg), "NES Hacks")
    assert node.status == WARN and node.detail.endswith("though 2 games that use it have one")


def test_registered_in_doctor():
    import inspect

    assert 'check_theme_video_shape(config)' in inspect.getsource(health.run_health_checks)
