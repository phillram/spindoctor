"""Credentials, executable previews and empty media names stay contained."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from spindoctor import matcher, media, medialink, scraper
from spindoctor.config import Config


class _FakeResponse:
    def __init__(self, status_code: int, text: str = ""):
        self.status_code = status_code
        self.text = text

    def json(self):
        raise ValueError("no json body")


def test_redact_text_masks_raw_and_percent_encoded_secrets():
    params = {"sspassword": "a+b&c d", "apikey": "k3y"}
    text = "pw a+b&c d / a%2Bb%26c%20d / a%2Bb%26c+d / key k3y"
    out = scraper._redact_text(text, params)
    assert "a+b" not in out and "a%2B" not in out and "k3y" not in out


def test_redact_text_masks_query_secrets_without_params():
    url = "https://x/api?devid=SpinDoctor&devpassword=dp1&ssid=u&sspassword=sp1&apikey=ak1"
    out = scraper._redact_text(f"Max retries exceeded with url: {url}")
    assert "dp1" not in out and "sp1" not in out and "ak1" not in out
    assert "devid=SpinDoctor" in out and "sspassword=***" in out


def test_metadata_error_message_never_carries_query_secrets():
    err = scraper.MetadataError(
        "ScreenScraper fetch failed: HTTPSConnectionPool: /api2/jeuInfos.php?sspassword=hunter2&x=1"
    )
    assert "hunter2" not in str(err)


def test_verify_screenscraper_network_error_hides_password():
    boom = requests.ConnectionError(
        "Max retries exceeded with url: /api2/ssuserInfos.php?sspassword=pa%24%24word&devpassword=dpw"
    )
    with patch.object(scraper, "request_get", side_effect=boom):
        ok, msg = scraper.verify_screenscraper("testuser", "pa$$word", devid="d", devpassword="dpw")
    assert ok is False
    assert "pa%24%24word" not in msg and "pa$$word" not in msg and "dpw" not in msg


def test_verify_thegamesdb_redacts_key_echoed_in_body():
    with patch.object(scraper, "request_get",
                      return_value=_FakeResponse(401, "bad key: secretkey123")):
        ok, msg = scraper.verify_thegamesdb("secretkey123")
    assert ok is False
    assert "secretkey123" not in msg


def test_preview_refuses_non_media_extension(tmp_path):
    dl = media.MediaDownloader(Config())
    opened, fetched = [], []
    cand = SimpleNamespace(url="https://media.example/boxart.bat", format="exe", source_type="box-2D")
    with patch.object(media, "_open_in_default_app", side_effect=opened.append), \
            patch.object(dl, "download_to_path", side_effect=lambda *a, **k: fetched.append(a)):
        assert dl.preview_candidate(cand, 0) is None
    assert opened == [] and fetched == []


def test_preview_still_opens_images(tmp_path, monkeypatch):
    monkeypatch.setattr(media.tempfile, "gettempdir", lambda: str(tmp_path))
    dl = media.MediaDownloader(Config())
    opened = []

    def fake_download(path, url, **kwargs):
        path.write_bytes(b"\x89PNG")
        return SimpleNamespace(success=True)

    for i, url in enumerate(("https://media.example/mediaJeu.php?id=1",
                             "https://media.example/boxart.bat")):
        cand = SimpleNamespace(url=url, format="PNG", source_type="ss")
        with patch.object(media, "_open_in_default_app", side_effect=opened.append), \
                patch.object(dl, "download_to_path", side_effect=fake_download):
            path = dl.preview_candidate(cand, i)
        assert path is not None and path.suffix == ".png"
        assert opened[-1] == path


def test_remove_target_ignores_names_that_normalize_to_nothing(tmp_path):
    sub = medialink.MEDIA_DIR_SUBDIRS[0]
    keep = tmp_path / "Favorites" / sub / "Other Game"
    keep.mkdir(parents=True)
    for name in ("..", ".", "...", "  "):
        assert medialink.remove_target(tmp_path, "Favorites", name) == 0
    assert keep.is_dir()


# ─── the ScreenScraper account in media URLs ──────────────────────────────────

_PASSWORD = "p&ss w0rd"
_MEDIA = "https://www.screenscraper.fr/api2/mediaJeu.php?systemeid=3&jeuid=7&media=wheel(us)"
_LOGIN = "&devid=mydev&devpassword=devsecret&softname=SpinDoctor&ssid=myname&sspassword="
_SECRETS = ("mydev", "devsecret", "myname", "p&ss", "p%26ss", "w0rd")
# As ScreenScraper sends it: unencoded in some answers, encoded in others.
_ACCOUNT_URLS = [_MEDIA + _LOGIN + _PASSWORD, _MEDIA + _LOGIN + "p%26ss%20w0rd"]


def _account():
    return Config(screenscraper_user="myname", screenscraper_pass=_PASSWORD,
                  screenscraper_devid="mydev", screenscraper_devpassword="devsecret")


def _assert_no_secrets(text):
    assert not [secret for secret in _SECRETS if secret in text]


@pytest.mark.parametrize("url", _ACCOUNT_URLS)
def test_a_lookup_keeps_the_account_out_of_media_urls_and_the_cache(tmp_path, monkeypatch, url):
    client = scraper.ScreenScraperClient(
        "myname", _PASSWORD, devid="mydev", devpassword="devsecret",
        cache=scraper.MetadataCache(root=tmp_path / "cache"))
    monkeypatch.setattr(client._limiter, "wait", lambda: None)
    body = {"header": {"success": "true"}, "response": {"jeu": {
        "id": "7", "noms": [{"region": "us", "text": "Zelda"}],
        "medias": [{"type": "wheel", "region": "us", "url": url, "format": "png"}]}}}
    monkeypatch.setattr(client._session, "get", lambda *_a, **_k: SimpleNamespace(
        status_code=200, text="", json=lambda: body, raise_for_status=lambda: None))

    found = client.fetch_with_search("Zelda", "NES")

    assert found[0].wheel_url.startswith(_MEDIA)
    _assert_no_secrets(repr(found))
    saved = list((tmp_path / "cache").rglob("*.json"))
    assert len(saved) == 1
    _assert_no_secrets(saved[0].read_text(encoding="utf-8"))


def test_the_account_is_added_back_for_the_download(tmp_path, monkeypatch):
    config = _account()
    config.hyperspin_dir = str(tmp_path)
    downloader = media.MediaDownloader(config)
    asked = []

    def refuse(url, **_kwargs):
        asked.append(url)
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(downloader._session, "get", refuse)
    results = [downloader.download("Zelda", "NES", "wheel", url, max_retries=1)
               for url in (_MEDIA, "https://example.invalid/wheel.png",
                           "https://example.invalid/api2/screenscraper.fr.png")]

    sent = requests.utils.urlparse(asked[0]).query
    sent = dict(part.split("=", 1) for part in sent.split("&"))
    assert sent["ssid"] == "myname" and sent["sspassword"] == "p%26ss+w0rd"
    assert sent["devid"] == "mydev" and sent["devpassword"] == "devsecret"
    assert sent["jeuid"] == "7"
    for url in asked[1:]:       # no other site gets it
        _assert_no_secrets(url)
    for result in results:
        assert not result.success
        _assert_no_secrets(result.error)


@pytest.mark.parametrize("status", [403, 404])
def test_a_refused_download_doesnt_show_the_account(tmp_path, monkeypatch, status):
    config = _account()
    config.hyperspin_dir = str(tmp_path)
    downloader = media.MediaDownloader(config)

    def answer(url, **_kwargs):
        reply = requests.Response()
        reply.status_code, reply.url, reply.reason = status, url, "Refused"
        reply.raw = io.BytesIO()
        return reply

    monkeypatch.setattr(downloader._session, "get", answer)
    result = downloader.download("Zelda", "NES", "wheel", _ACCOUNT_URLS[1], max_retries=1)

    assert str(status) in result.error
    _assert_no_secrets(result.error)


def _old_metadata_cache(root, url):
    """A cache file as a released version saved it."""
    cache = scraper.MetadataCache(root=root)
    cache.put("screenscraper", "NES", "Zelda", [scraper.GameMetadata(
        name="Zelda", source="screenscraper", source_id="7", match_score=1.0, wheel_url=url,
        media_candidates={"wheel": [scraper.MediaCandidate(url=url, source_type="wheel")]})])
    path = cache._path("screenscraper", "NES", "Zelda")
    assert "devsecret" in path.read_text(encoding="utf-8")
    return cache, path


def test_an_old_cached_answer_still_works_and_loses_the_account(tmp_path):
    cache, path = _old_metadata_cache(tmp_path, _ACCOUNT_URLS[1])

    found = cache.get("screenscraper", "NES", "Zelda")

    assert found[0].wheel_url == _MEDIA + "&softname=SpinDoctor"
    assert found[0].media_candidates["wheel"][0].url == found[0].wheel_url
    _assert_no_secrets(path.read_text(encoding="utf-8"))


def test_an_old_saved_media_pick_still_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(matcher, "MEDIA_CACHE_DIR", tmp_path)
    saved = tmp_path / "NES.json"
    saved.write_text(json.dumps({"Zelda::wheel": _ACCOUNT_URLS[1]}), encoding="utf-8")
    first = scraper.MediaCandidate(url=_MEDIA.replace("(us)", "(jp)") + "&softname=SpinDoctor")
    picked = scraper.MediaCandidate(url=_MEDIA + "&softname=SpinDoctor")
    monkeypatch.setattr("builtins.input", lambda *_a: pytest.fail("a saved pick must not prompt"))

    assert matcher.pick_media("Zelda", "wheel", [first, picked], "NES") is picked
    _assert_no_secrets(saved.read_text(encoding="utf-8"))


@pytest.mark.parametrize("url", _ACCOUNT_URLS)
def test_cache_files_nobody_reads_again_lose_the_account_too(tmp_path, monkeypatch, url):
    metadata, picks = tmp_path / "metadata", tmp_path / "picks"
    monkeypatch.setattr(scraper, "METADATA_CACHE_DIR", metadata)
    monkeypatch.setattr(matcher, "MEDIA_CACHE_DIR", picks)
    _cache, answer = _old_metadata_cache(metadata, url)
    picks.mkdir()
    pick = picks / "NES.json"
    pick.write_text(json.dumps({"Zelda::wheel": url, "Mario::wheel": "__skip__"}), encoding="utf-8")
    broken = picks / "Broken.json"
    broken.write_text("{not json", encoding="utf-8")

    scraper.build_client(_account(), "screenscraper")

    for path in (answer, pick):
        _assert_no_secrets(path.read_text(encoding="utf-8"))
    assert json.loads(pick.read_text(encoding="utf-8"))["Mario::wheel"] == "__skip__"
    assert broken.read_text(encoding="utf-8") == "{not json"
