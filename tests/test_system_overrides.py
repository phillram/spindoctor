"""User-supplied system overrides extend the four hardcoded lookups."""
from __future__ import annotations


import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, get_rom_extensions, load_config, save_config
from spindoctor.organize import required_layout
from spindoctor.rocketlauncher import guess_emulator
from spindoctor.scraper import ScreenScraperClient


@pytest.fixture
def isolated_config(config_home_factory, tmp_path):
    config_home_factory(tmp_path)


def _save_overrides(overrides):
    cfg = Config()
    cfg.system_overrides = overrides
    save_config(cfg)


def test_rom_extensions_uses_override(isolated_config):
    _save_overrides({"Sony Playstation 7": {"rom_extensions": ["ps7", ".iso"]}})
    exts = get_rom_extensions("Sony Playstation 7")
    # Both forms (with and without leading dot) get normalized.
    assert exts == [".ps7", ".iso"]


def test_rom_extensions_falls_back_to_default(isolated_config):
    exts = get_rom_extensions("Unknown System")
    assert ".zip" in exts
    assert ".7z" in exts
    assert ".iso" in exts
    assert ".chd" in exts


def test_required_layout_uses_override(isolated_config):
    _save_overrides({"Sony Playstation 7": {"layout": "per-game-folder"}})
    assert required_layout("Sony Playstation 7") == "per-game-folder"


def test_required_layout_flat_disables_builtin_rule(isolated_config):
    # Sega Saturn has built-in multi-disc-m3u layout — override to "flat".
    _save_overrides({"Sega Saturn": {"layout": "flat"}})
    assert required_layout("Sega Saturn") is None


def test_emulator_uses_override(isolated_config):
    _save_overrides({"Sony Playstation 7": {"emulator": "RPCS7"}})
    assert guess_emulator("Sony Playstation 7") == "RPCS7"


def test_emulator_falls_back(isolated_config):
    # Built-in default for unknown systems is RetroArch.
    assert guess_emulator("Unknown System") == "RetroArch"


def test_screenscraper_id_uses_override(isolated_config):
    _save_overrides({"Sony Playstation 7": {"screenscraper_id": 999}})
    client = ScreenScraperClient("u", "p")
    assert client._system_id("Sony Playstation 7") == 999


def test_save_config_invalidates_override_cache(isolated_config):
    # First lookup with no overrides
    assert guess_emulator("New Console") == "RetroArch"
    # Now save overrides — the cache must drop, so the next lookup sees them.
    _save_overrides({"New Console": {"emulator": "CustomEmu"}})
    assert guess_emulator("New Console") == "CustomEmu"


def test_a_blank_value_removes_only_that_override(isolated_config):
    _save_overrides({"Sony Playstation 7": {
        "screenscraper_id": 999, "layout": "flat", "emulator": "RPCS7", "rom_path": "J:/Games/PS7",
        "rom_extensions": [".ps7"], "launchbox_platform": "Sony PS7", "lightgun": True,
    }})
    blank = ["--screenscraper-id", "", "--layout", "", "--rom-path", "", "--rom-extensions", "",
             "--launchbox-platform", ""]
    result = CliRunner().invoke(cli, ["config", "system", "set", "Sony Playstation 7", *blank])
    assert result.exit_code == 0, result.output
    assert load_config().system_overrides == {"Sony Playstation 7": {"emulator": "RPCS7", "lightgun": True}}
    assert "it was J:/Games/PS7" in result.output


def test_removing_the_last_override_removes_the_system(isolated_config):
    _save_overrides({"Sony Playstation 7": {"emulator": "RPCS7"}})
    args = ["config", "system", "set", "Sony Playstation 7", "--emulator", ""]
    assert CliRunner().invoke(cli, args).exit_code == 0
    assert load_config().system_overrides == {}
