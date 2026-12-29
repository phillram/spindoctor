"""Saved metadata decisions outrank new scores in every CLI selection mode."""
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from spindoctor import matcher, scraper
from spindoctor.cli import cli
from spindoctor.database import load_database
from spindoctor.scraper import GameMetadata
from tests.helpers import build_nes_library


@pytest.mark.parametrize("score", [.5, .99])
@pytest.mark.parametrize("mode", ["--interactive", "--auto-best", "--skip-ambiguous"])
@pytest.mark.parametrize("choice", ["second", matcher.SKIP_SENTINEL])
def test_fetch_meta_respects_saved_choice_and_skip(
    isolated_config, tmp_path, monkeypatch, score, mode, choice,
):
    cfg = build_nes_library(tmp_path)
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    candidates = [
        GameMetadata(name="First", source_id="first", year="2000", match_score=score),
        GameMetadata(name="Second", source_id="second", year="1999", match_score=.4),
    ]
    if choice == "second":
        choice = f"{candidates[1].source}:second"
    matcher.save_cache("nes", {"mario": choice})
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: candidates,
    ))
    monkeypatch.setattr(matcher, "_prompt", lambda *args: pytest.fail("saved choices must not prompt"))
    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--game", "mario",
                                     "--all-games", mode, "--apply"])
    assert result.exit_code == 0, result.output
    expected_year = "1985" if choice == matcher.SKIP_SENTINEL else "1999"
    assert load_database("nes", cfg.databases_dir).games()["mario"].year == expected_year


def test_missing_cached_candidate_is_unresolved():
    assert matcher.cached_match("game", [GameMetadata(name="New", source_id="new")],
                                {"game": "old"}) == (False, None)


def test_prompted_choice_keeps_provider_when_ids_collide(tmp_path, monkeypatch):
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path)
    candidates = [
        GameMetadata(name="First", source="screenscraper", source_id="42"),
        GameMetadata(name="Second", source="thegamesdb", source_id="42"),
    ]
    monkeypatch.setattr("builtins.input", lambda *args: "2")
    assert matcher.choose_match("game", candidates, "nes") is candidates[1]
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("saved choice must not prompt"))
    assert matcher.choose_match("game", candidates, "nes") is candidates[1]


def test_legacy_unqualified_choice_is_not_trusted_when_providers_collide():
    candidates = [
        GameMetadata(name="First", source="screenscraper", source_id="42"),
        GameMetadata(name="Second", source="thegamesdb", source_id="42"),
    ]
    assert matcher.cached_match("game", candidates, {"game": "42"}) == (False, None)
