"""Tests for bundled synthetic-wheel asset installers.

Covers install_system_wheel_art, install_system_background, install_system_music,
install_system_video, install_system_theme, and install_bundled_system_assets.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from spindoctor import _bundled
from spindoctor.rocketlauncher import (
    _BACKGROUND_ASSETS,
    _VIDEO_ASSETS,
    fill_default_theme,
    fill_missing_themes,
    install_bundled_system_assets,
    install_system_background,
    install_system_music,
    install_system_navigate_sound,
    install_system_theme,
    install_system_video,
    install_system_wheel_art,
    install_toolkit_wheel_art,
    remove_toolkit_wheel_art,
)

SYNTHETIC = ("Favorites", "Most Played", "Recently Played", "Recompiled")
NON_SYNTHETIC = "MAME"


# ── helpers ────────────────────────────────────────────────────────────────────

def _hs_dir(tmp_path: Path) -> Path:
    """Return a minimal HyperSpin root under tmp_path."""
    d = tmp_path / "HyperSpin"
    d.mkdir()
    return d


# ── install_system_theme ───────────────────────────────────────────────────────

class TestInstallSystemTheme:

    def test_installs_zip_to_correct_path(self, tmp_path):
        hs = _hs_dir(tmp_path)
        for system_name in SYNTHETIC:
            path, status = install_system_theme(hs, system_name, dry_run=False)
            dest = hs / "Media" / "Main Menu" / "Themes" / f"{system_name}.zip"
            assert status == "installed", f"{system_name}: expected 'installed', got {status!r}"
            assert dest.exists(), f"Theme zip not found at {dest}"
            assert path == dest

    def test_zip_contains_only_theme_xml(self, tmp_path):
        """Zip must contain exactly Theme.xml and nothing else (matches reference)."""
        hs = _hs_dir(tmp_path)
        for system_name in SYNTHETIC:
            install_system_theme(hs, system_name, dry_run=False)
            dest = hs / "Media" / "Main Menu" / "Themes" / f"{system_name}.zip"
            with zipfile.ZipFile(dest) as zf:
                names = zf.namelist()
            assert names == ["Theme.xml"], \
                f"{system_name}: expected ['Theme.xml'], got {names}"

    def test_theme_xml_has_video_element(self, tmp_path):
        hs = _hs_dir(tmp_path)
        for system_name in SYNTHETIC:
            install_system_theme(hs, system_name, dry_run=False)
            dest = hs / "Media" / "Main Menu" / "Themes" / f"{system_name}.zip"
            with zipfile.ZipFile(dest) as zf:
                xml = zf.read("Theme.xml").decode("utf-8")
            assert "<video" in xml.lower(), f"{system_name}: Theme.xml missing <video> element"

    def test_theme_xml_video_is_fullscreen(self, tmp_path):
        """Video element must be full-screen (1024×768) centered at (512, 384)."""
        hs = _hs_dir(tmp_path)
        install_system_theme(hs, "Favorites", dry_run=False)
        dest = hs / "Media" / "Main Menu" / "Themes" / "Favorites.zip"
        with zipfile.ZipFile(dest) as zf:
            xml = zf.read("Theme.xml").decode("utf-8")
        assert 'w="1024"' in xml, "Video element width must be 1024 (full screen)"
        assert 'h="768"'  in xml, "Video element height must be 768 (full screen)"
        assert 'x="512"'  in xml, "Video element x must be 512 (centered)"
        assert 'y="384"'  in xml, "Video element y must be 384 (centered)"
        assert 'forceaspect="both"' in xml, "forceaspect must be 'both'"

    def test_skips_when_exists_and_overwrite_false(self, tmp_path):
        hs = _hs_dir(tmp_path)
        dest = hs / "Media" / "Main Menu" / "Themes" / "Favorites.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"user-placed-theme")

        _, status = install_system_theme(hs, "Favorites", dry_run=False, overwrite=False)
        assert status == "skipped"
        assert dest.read_bytes() == b"user-placed-theme", "Existing file was overwritten unexpectedly"

    def test_overwrites_when_overwrite_true(self, tmp_path):
        hs = _hs_dir(tmp_path)
        dest = hs / "Media" / "Main Menu" / "Themes" / "Favorites.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"user-placed-theme")

        _, status = install_system_theme(hs, "Favorites", dry_run=False, overwrite=True)
        assert status == "overwritten"
        # Should now be a real zip, not the placeholder bytes
        with zipfile.ZipFile(dest) as zf:
            assert "Theme.xml" in zf.namelist()

    def test_dry_run_does_not_write(self, tmp_path):
        hs = _hs_dir(tmp_path)
        path, status = install_system_theme(hs, "Favorites", dry_run=True)
        assert status == "dry_run"
        dest = hs / "Media" / "Main Menu" / "Themes" / "Favorites.zip"
        assert not dest.exists(), "dry_run must not write the file"

    def test_no_asset_for_non_synthetic_system(self, tmp_path):
        hs = _hs_dir(tmp_path)
        path, status = install_system_theme(hs, NON_SYNTHETIC)
        assert status == "no_asset"
        assert path is None


# ── install_bundled_system_assets ──────────────────────────────────────────────

class TestInstallBundledSystemAssets:

    def test_returns_all_keys(self, tmp_path):
        hs = _hs_dir(tmp_path)
        result = install_bundled_system_assets(hs, "Favorites", dry_run=True)
        assert set(result) == {"wheel_art", "background", "music", "video", "theme", "navigate_sound"}

    def test_all_assets_installed_for_synthetic(self, tmp_path):
        hs = _hs_dir(tmp_path)
        result = install_bundled_system_assets(hs, "Favorites", dry_run=False)
        expected = {
            "wheel_art":      "installed",
            "background":     "installed",
            "music":          "installed",
            "video":          "installed",
            "theme":          "installed",
            "navigate_sound": "installed",
        }
        for key, expected_status in expected.items():
            _, status = result[key]
            assert status == expected_status, f"Key {key!r}: expected {expected_status!r}, got {status!r}"

    def test_theme_overwritten_when_overwrite_true(self, tmp_path):
        hs = _hs_dir(tmp_path)
        # First install
        install_bundled_system_assets(hs, "Favorites")
        # Second install with overwrite
        result = install_bundled_system_assets(hs, "Favorites", overwrite=True)
        assert result["theme"][1] == "overwritten"

    def test_theme_skipped_when_overwrite_false(self, tmp_path):
        hs = _hs_dir(tmp_path)
        install_bundled_system_assets(hs, "Favorites")
        result = install_bundled_system_assets(hs, "Favorites", overwrite=False)
        assert result["theme"][1] == "skipped"

    def test_non_synthetic_returns_no_asset_for_theme(self, tmp_path):
        hs = _hs_dir(tmp_path)
        result = install_bundled_system_assets(hs, NON_SYNTHETIC)
        assert result["theme"][1] == "no_asset"


# ── other individual installers smoke-test ─────────────────────────────────────

@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_wheel_art_installs(tmp_path, system_name):
    hs = _hs_dir(tmp_path)
    _, status = install_system_wheel_art(hs, system_name)
    assert status == "installed"
    dest = hs / "Media" / "Main Menu" / "Images" / "Wheel" / f"{system_name}.png"
    assert dest.exists()


@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_background_installs(tmp_path, system_name):
    hs = _hs_dir(tmp_path)
    _, status = install_system_background(hs, system_name)
    assert status == "installed"


@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_music_installs(tmp_path, system_name):
    hs = _hs_dir(tmp_path)
    _, status = install_system_music(hs, system_name)
    assert status == "installed"


@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_video_installs(tmp_path, system_name):
    hs = _hs_dir(tmp_path)
    _, status = install_system_video(hs, system_name)
    assert status == "installed"


# ── bundled video codec compliance ──────────────────────────────────────────────
#
# docs/synthetic-wheel-media.md documents that HyperSpin's Windows 7 Adobe AIR
# runtime can only decode H.264 up to Main Profile, Level 4.0 — anything higher
# (e.g. High Profile, or Level 5.0 forced by a >1920x1080 source) drops the video
# track while audio keeps playing, or on some setups starts 1-2s late. A synthetic-
# wheel media refresh once re-bundled all four videos at High Profile / Level 5.0,
# regressing exactly this. Pinned here so a future media refresh can't repeat it.
#
# Separately, B-frames cause their own startup latency at these videos' low
# (2 fps) frame rate: a decoder with a 3-frame reorder buffer must hold back
# ~1.5s of playback before it can display frame 0. That's a second, independent
# way to reproduce "audio starts immediately, video is late" even on a fully
# compatible profile/level, so it's pinned here too (`has_b_frames == 0`).

_FFPROBE = shutil.which("ffprobe")


@pytest.mark.skipif(_FFPROBE is None, reason="ffprobe not available")
@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_bundled_video_is_windows7_compatible_h264(system_name):
    asset_path = Path(__file__).parent.parent / "spindoctor" / "assets" / _VIDEO_ASSETS[system_name]
    assert asset_path.exists(), f"bundled asset missing: {asset_path}"
    out = subprocess.run(
        [
            _FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,profile,level,width,height,has_b_frames",
            "-of", "json", str(asset_path),
        ],
        capture_output=True, text=True, check=True,
    )
    stream = json.loads(out.stdout)["streams"][0]
    assert stream["codec_name"] == "h264"
    assert stream["has_b_frames"] == 0, (
        f"{system_name}: has_b_frames is {stream['has_b_frames']}, must be 0 — "
        "B-frames force decoder reorder buffering that, at this video's low "
        "frame rate, delays the first displayed frame by up to ~1.5s"
    )
    assert stream["profile"] == "Main", (
        f"{system_name}: profile is {stream['profile']!r}, must be Main — "
        "Windows 7's Adobe AIR runtime silently drops High Profile video"
    )
    assert stream["level"] <= 40, (
        f"{system_name}: level is {stream['level']}, must be <=40 (4.0) — "
        "higher levels silently drop the video track on Windows 7"
    )
    assert stream["width"] <= 1920 and stream["height"] <= 1080, (
        f"{system_name}: resolution {stream['width']}x{stream['height']} exceeds "
        "1920x1080, which forces a level above 4.0"
    )


# ── bundled background image resolution ─────────────────────────────────────────
#
# HyperSpin's Main Menu renders the background PNG at 1:1 pixels rather than
# scaling it to fit the screen, so a source image larger than the display
# resolution only shows its top-left corner. A synthetic-wheel media refresh
# once restored the raw (2752x1536) source exports over the resized (1920x1080)
# assets, silently reintroducing this crop for two of the four wheels. Pinned
# here so a future media refresh can't repeat it.

@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_bundled_background_is_1920x1080(system_name):
    from PIL import Image

    asset_path = Path(__file__).parent.parent / "spindoctor" / "assets" / _BACKGROUND_ASSETS[system_name]
    assert asset_path.exists(), f"bundled asset missing: {asset_path}"
    with Image.open(asset_path) as im:
        assert im.size == (1920, 1080), (
            f"{system_name}: background is {im.size}, must be 1920x1080 — "
            "HyperSpin renders backgrounds at 1:1 px, so a larger source image "
            "only shows its top-left corner on screen"
        )


@pytest.mark.parametrize("system_name", SYNTHETIC)
def test_navigate_sound_installs_as_wheel_click(tmp_path, system_name):
    hs = _hs_dir(tmp_path)
    dest, status = install_system_navigate_sound(hs, system_name)
    assert status == "installed"
    assert dest == hs / "Media" / system_name / "Sound" / "Wheel Click.mp3"
    assert dest.exists()


# ── fill_missing_themes ────────────────────────────────────────────────────────

class TestFillMissingThemes:

    def _make_video(self, hs: Path, system: str, name: str) -> None:
        video_dir = hs / "Media" / system / "Video"
        video_dir.mkdir(parents=True, exist_ok=True)
        (video_dir / f"{name}.mp4").write_bytes(b"fake")

    def _make_theme(self, hs: Path, system: str, name: str) -> None:
        themes_dir = hs / "Media" / system / "Themes"
        themes_dir.mkdir(parents=True, exist_ok=True)
        (themes_dir / f"{name}.zip").write_bytes(b"fake")

    def test_dry_run_does_not_write(self, tmp_path):
        hs = _hs_dir(tmp_path)
        self._make_video(hs, "MAME", "Galaga")
        results = fill_missing_themes(hs, "MAME", dry_run=True)
        assert results["Galaga"] == "dry_run"
        assert not (hs / "Media" / "MAME" / "Themes" / "Galaga.zip").exists()

    def test_empty_when_no_video_dir(self, tmp_path):
        hs = _hs_dir(tmp_path)
        results = fill_missing_themes(hs, "MAME", dry_run=False)
        assert results == {}

    def test_mixed_existing_and_missing(self, tmp_path):
        hs = _hs_dir(tmp_path)
        self._make_video(hs, "SNES", "Donkey Kong Country")
        self._make_video(hs, "SNES", "Super Mario World")
        self._make_theme(hs, "SNES", "Super Mario World")
        results = fill_missing_themes(hs, "SNES", dry_run=False)
        assert results["Donkey Kong Country"] == "installed"
        assert results["Super Mario World"] == "skipped"
        # The new theme is a byte-for-byte copy of the bundled blank zip...
        new_theme = hs / "Media" / "SNES" / "Themes" / "Donkey Kong Country.zip"
        bundled = Path(__file__).parent.parent / "spindoctor" / "assets" / "theme_blank.zip"
        assert new_theme.read_bytes() == bundled.read_bytes()
        # ...and the pre-existing theme is left untouched.
        existing = hs / "Media" / "SNES" / "Themes" / "Super Mario World.zip"
        assert existing.read_bytes() == b"fake"

    def test_only_games_in_the_database_get_a_theme(self, tmp_path):
        # A real cabinet's Main Menu Video folder also holds "Driving Games.alt"
        # and "Sharp X68000 (cine theme)": no wheel is called that, so no theme.
        hs = _hs_dir(tmp_path)
        db = hs / "Databases" / "Main Menu" / "Main Menu.xml"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text('<menu><game name="Driving Games"/><game name="Nokia N-Gage 2.0" enabled="False"/></menu>',
                      encoding="utf-8")
        for name in ("Driving Games", "Driving Games.alt", "nokia n-gage 2.0", "Sharp X68000 (cine theme)"):
            self._make_video(hs, "Main Menu", name)
        results = fill_missing_themes(hs, "Main Menu", dry_run=False)
        assert results == {"Driving Games": "installed", "Driving Games.alt": "not_a_game",
                           "nokia n-gage 2.0": "installed", "Sharp X68000 (cine theme)": "not_a_game"}
        themes = hs / "Media" / "Main Menu" / "Themes"
        assert sorted(p.name for p in themes.iterdir()) == ["Driving Games.zip", "nokia n-gage 2.0.zip"]

    def test_an_empty_database_leaves_every_video_out(self, tmp_path):
        hs = _hs_dir(tmp_path)
        db = hs / "Databases" / "SNES" / "SNES.xml"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text("<menu/>", encoding="utf-8")
        self._make_video(hs, "SNES", "Old Game")
        assert fill_missing_themes(hs, "SNES", dry_run=False) == {"Old Game": "not_a_game"}
        assert not (hs / "Media" / "SNES" / "Themes").exists()

    @pytest.mark.parametrize("name, stem", [
        ("Sample: Quest", "Sample Quest"),
        ("Some Hack V2 ", "Some Hack V2 "),
    ])
    def test_games_use_their_hyperspin_media_names(self, tmp_path, name, stem):
        hs = _hs_dir(tmp_path)
        db = hs / "Databases" / "SNES" / "SNES.xml"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text(f'<menu><game name="{name}"/></menu>', encoding="utf-8")
        self._make_video(hs, "SNES", stem)
        assert fill_missing_themes(hs, "SNES", dry_run=False) == {stem: "installed"}
        assert (hs / "Media" / "SNES" / "Themes" / f"{stem}.zip").is_file()

    def test_an_unreadable_database_leaves_every_video_counted(self, tmp_path):
        hs = _hs_dir(tmp_path)
        db = hs / "Databases" / "SNES" / "SNES.xml"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text("<menu><game name=", encoding="utf-8")
        self._make_video(hs, "SNES", "Anything")
        assert fill_missing_themes(hs, "SNES", dry_run=True) == {"Anything": "dry_run"}


# ── fill_default_theme ─────────────────────────────────────────────────────────

class TestFillDefaultTheme:

    def _default_path(self, hs: Path, system: str) -> Path:
        return hs / "Media" / system / "Themes" / "default.zip"

    def test_installs_default_when_absent(self, tmp_path):
        hs = _hs_dir(tmp_path)
        # No Media/MAME/Themes/ directory exists yet — install must create it.
        assert not (hs / "Media" / "MAME" / "Themes").exists()
        status = fill_default_theme(hs, "MAME", dry_run=False)
        assert status == "installed"
        assert self._default_path(hs, "MAME").exists()

    def test_skips_when_default_present(self, tmp_path):
        hs = _hs_dir(tmp_path)
        dest = self._default_path(hs, "MAME")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"user-placed-default")
        status = fill_default_theme(hs, "MAME", dry_run=False)
        assert status == "skipped"
        assert dest.read_bytes() == b"user-placed-default", "Existing default.zip was overwritten"

    def test_dry_run_does_not_write(self, tmp_path):
        hs = _hs_dir(tmp_path)
        status = fill_default_theme(hs, "MAME", dry_run=True)
        assert status == "dry_run"
        assert not self._default_path(hs, "MAME").exists()


# ── a one-file EXE, where the media are modules ────────────────────────────────

ASSETS = Path(__file__).resolve().parent.parent / "spindoctor" / "assets"


@pytest.fixture
def packed(tmp_path, monkeypatch):
    """The small media as build_windows.py puts them in an EXE, with no files left
    to fall back on.  Returns the names of the modules read."""
    spec = importlib.util.spec_from_file_location(
        "build_windows", Path(__file__).resolve().parent.parent / "build" / "build_windows.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    small = tmp_path / "small"
    small.mkdir()
    for name in ("navigate_sound.mp3", "theme_Favorites.zip", "music_Favorites.mp3", "toolkit_refresh-all.png"):
        shutil.copy2(ASSETS / name, small / name)
    monkeypatch.setattr(build, "ASSETS_DIR", small)
    build.write_media_modules(tmp_path / "media")
    monkeypatch.syspath_prepend(str(tmp_path / "media"))
    monkeypatch.setattr(_bundled, "ASSETS", tmp_path / "nothing-unpacked")
    read = []
    real = importlib.import_module
    monkeypatch.setattr(_bundled.importlib, "import_module", lambda name: read.append(name) or real(name))
    return read


def test_media_in_an_exe_are_installed_byte_for_byte(tmp_path, packed):
    hs = _hs_dir(tmp_path)
    dest, status = install_system_navigate_sound(hs, "Favorites")
    assert status == "installed" and dest.read_bytes() == (ASSETS / "navigate_sound.mp3").read_bytes()
    dest, status = install_system_music(hs, "Favorites")
    assert status == "installed" and dest.name == "Favorites.mp3"
    assert dest.read_bytes() == (ASSETS / "music_Favorites.mp3").read_bytes()
    assert install_system_video(hs, "Favorites") == (None, "no_asset")      # not one of this EXE's
    assert not [name for name in sys.modules if name.startswith("spindoctor_media_")]    # none stays in memory


def test_media_in_an_exe_are_read_only_to_be_written(tmp_path, packed):
    hs = _hs_dir(tmp_path)
    assert install_system_theme(hs, "Favorites", dry_run=True)[1] == "dry_run"
    own = hs / "Media" / "Main Menu" / "Themes" / "Favorites.zip"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"the cabinet's own")
    assert install_system_theme(hs, "Favorites")[1] == "skipped"
    assert packed == [] and own.read_bytes() == b"the cabinet's own"


def test_an_exe_removes_only_its_own_logo(tmp_path, packed):
    hs = _hs_dir(tmp_path)
    helper = SimpleNamespace(key="refresh-all", name="Refresh All")
    logo, status = install_toolkit_wheel_art(hs, "Toolkit", helper)
    assert status == "installed"
    assert remove_toolkit_wheel_art(hs, "Toolkit", helper, apply=True) == logo and not logo.exists()
    logo.write_bytes(b"the cabinet's own")
    assert remove_toolkit_wheel_art(hs, "Toolkit", helper, apply=True) is None and logo.exists()
