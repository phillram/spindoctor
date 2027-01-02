"""default_metadata_source: "auto" uses both scrapers when both are configured.

The old default "screenscraper" was written into every saved config, so a
configured TheGamesDB key was never used unless --source both was passed,
though the docs promised both sources whenever both are configured.
"""
from __future__ import annotations

import pytest

from spindoctor import config as config_mod
from spindoctor.config import Config
from spindoctor.scraper import (
    CombinedMetadataClient,
    MetadataError,
    ScreenScraperClient,
    TheGamesDBClient,
    build_client,
    sources_used,
)

SS = {"screenscraper_user": "u", "screenscraper_pass": "p"}
TGDB = {"thegamesdb_key": "k"}


@pytest.mark.parametrize("creds,expected", [
    ({**SS, **TGDB}, CombinedMetadataClient),
    (SS, ScreenScraperClient),
    (TGDB, TheGamesDBClient),
])
def test_auto_default_uses_what_is_configured(creds, expected):
    client = build_client(Config(**creds), use_cache=False)
    assert type(client) is expected


@pytest.mark.parametrize("creds, expected", [(SS, ["ScreenScraper"]), (TGDB, ["TheGamesDB"]),
                                             ({**SS, **TGDB}, ["ScreenScraper", "TheGamesDB"])])
def test_both_uses_the_logins_there_are(creds, expected):
    """The app's default is "both", which failed with one login."""
    assert sources_used(build_client(Config(**creds), "both", use_cache=False)) == expected


def test_both_without_a_login_says_what_to_set():
    with pytest.raises(MetadataError, match="[Nn]o|not configured"):
        build_client(Config(), "both", use_cache=False)


def test_explicit_screenscraper_stays_screenscraper_only():
    cfg = Config(default_metadata_source="screenscraper", **SS, **TGDB)
    assert type(build_client(cfg, use_cache=False)) is ScreenScraperClient


def test_saved_source_is_kept_as_written():
    saved = {"default_metadata_source": "screenscraper", "metadata_source_migrated": True}
    assert Config.from_dict(saved).default_metadata_source == "screenscraper"
    assert Config.from_dict({}).default_metadata_source == "auto"


@pytest.fixture
def isolated_config(config_home_factory, tmp_path):
    return config_home_factory(tmp_path)


def test_config_set_rejects_unknown_source(isolated_config):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    result = CliRunner().invoke(cli, ["config", "set", "default_metadata_source", "screenscaper"])
    assert result.exit_code != 0
    assert "expected one of" in result.output
    result = CliRunner().invoke(cli, ["config", "set", "default_metadata_source", "Both"])
    assert result.exit_code == 0, result.output
    assert config_mod.load_config().default_metadata_source == "both"
