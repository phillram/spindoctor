"""DAT-based ROM integrity verification."""
from __future__ import annotations

import hashlib
import zipfile
import zlib

import pytest

from spindoctor import verify as verify_mod
from spindoctor.verify import verify_system


def _write_dat(path, entries):
    """*entries* is a list of (game_name, rom_name, size, crc, sha1)."""
    lines = ['<?xml version="1.0"?>', "<datafile>"]
    for name, rom, size, crc, sha1 in entries:
        lines.append(f'  <game name="{name}">')
        lines.append(
            f'    <rom name="{rom}" size="{size}" '
            f'crc="{crc or ""}" sha1="{sha1 or ""}"/>'
        )
        lines.append("  </game>")
    lines.append("</datafile>")
    path.write_text("\n".join(lines), encoding="utf-8")


def test_good_match(tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"perfect bytes" * 100
    (sys_dir / "Mario.nes").write_bytes(payload)

    sha1 = hashlib.sha1(payload).hexdigest()
    crc = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [("Mario", "Mario.nes", len(payload), crc, sha1)])

    report = verify_system("nes", dat, tmp_path / "roms")
    assert report.summary == {"good": 1}


def test_renamed_file_classified(tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"perfect bytes" * 100
    (sys_dir / "Mario_Bad_Name.nes").write_bytes(payload)

    sha1 = hashlib.sha1(payload).hexdigest()
    crc = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [("Mario", "Mario.nes", len(payload), crc, sha1)])

    report = verify_system("nes", dat, tmp_path / "roms")
    assert report.summary == {"renamed": 1}
    assert report.entries[0].expected_name == "Mario.nes"


def test_bad_dump_classified(tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    correct = b"correct bytes" * 100
    bad = b"corrupted bx!" * 100   # same length, different content
    (sys_dir / "Mario.nes").write_bytes(bad)

    sha1 = hashlib.sha1(correct).hexdigest()
    crc = f"{zlib.crc32(correct) & 0xFFFFFFFF:08x}"
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [("Mario", "Mario.nes", len(correct), crc, sha1)])

    report = verify_system("nes", dat, tmp_path / "roms")
    assert report.summary == {"bad": 1}


def test_unknown_file_classified(tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    (sys_dir / "Homebrew.nes").write_bytes(b"x" * 999)

    dat = tmp_path / "nes.dat"
    _write_dat(dat, [("Mario", "Mario.nes", 1234, "deadbeef",
                      "0" * 40)])

    report = verify_system("nes", dat, tmp_path / "roms")
    assert report.summary == {"unknown": 1}


# ─── dual-mode (inner / wrapper / auto) archive matching ────────────────────


def _make_zip(zpath, inner_name, payload):
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(inner_name, payload)


def test_auto_falls_back_to_wrapper_for_tosec_style_dat(tmp_path):
    """TOSEC-style DAT — sha1 is over the .zip wrapper bytes."""
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"inner rom payload" * 200
    zpath = sys_dir / "Mario.zip"
    _make_zip(zpath, "Mario.nes", payload)

    wrapper_bytes = zpath.read_bytes()
    wrapper_sha1 = hashlib.sha1(wrapper_bytes).hexdigest()
    wrapper_crc = f"{zlib.crc32(wrapper_bytes) & 0xFFFFFFFF:08x}"
    dat = tmp_path / "tosec.dat"
    _write_dat(dat, [("Mario", "Mario.zip", len(wrapper_bytes),
                      wrapper_crc, wrapper_sha1)])

    report = verify_system("nes", dat, tmp_path / "roms")
    assert report.summary == {"good": 1}
    assert "(wrapper match)" in report.entries[0].detail


def test_inner_only_mode_does_not_fall_back(tmp_path):
    """`inner` mode must not consult wrapper bytes — TOSEC DAT stays unknown."""
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"inner rom payload" * 200
    zpath = sys_dir / "Mario.zip"
    _make_zip(zpath, "Mario.nes", payload)

    wrapper_bytes = zpath.read_bytes()
    wrapper_sha1 = hashlib.sha1(wrapper_bytes).hexdigest()
    dat = tmp_path / "tosec.dat"
    _write_dat(dat, [("Mario", "Mario.zip", len(wrapper_bytes),
                      "00000000", wrapper_sha1)])

    report = verify_system("nes", dat, tmp_path / "roms", match_mode="inner")
    assert report.summary == {"unknown": 1}


def test_inner_dat_classifies_under_all_modes(tmp_path):
    """No-Intro-style DAT — sha1 is over the inner ROM bytes."""
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"inner rom payload" * 200
    zpath = sys_dir / "Mario.zip"
    _make_zip(zpath, "Mario.nes", payload)

    inner_sha1 = hashlib.sha1(payload).hexdigest()
    inner_crc = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
    dat = tmp_path / "nointro.dat"
    _write_dat(dat, [("Mario", "Mario.nes", len(payload), inner_crc, inner_sha1)])

    # inner: hits via inner content
    r_inner = verify_system("nes", dat, tmp_path / "roms", match_mode="inner")
    assert r_inner.summary == {"good": 1}

    # auto: same — inner succeeds, no fallback
    r_auto = verify_system("nes", dat, tmp_path / "roms", match_mode="auto")
    assert r_auto.summary == {"good": 1}
    assert "(wrapper match)" not in r_auto.entries[0].detail

    # wrapper: doesn't match (DAT carries inner sha1, file size differs)
    r_wrap = verify_system("nes", dat, tmp_path / "roms", match_mode="wrapper")
    assert r_wrap.summary == {"unknown": 1}


def test_neither_mode_matches_when_dat_has_neither(tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"inner rom payload" * 200
    zpath = sys_dir / "Mario.zip"
    _make_zip(zpath, "Mario.nes", payload)

    # DAT with a totally unrelated entry (different size + hashes)
    dat = tmp_path / "other.dat"
    _write_dat(dat, [("Other", "Other.nes", 9999, "deadbeef", "0" * 40)])

    for mode in ("inner", "wrapper", "auto"):
        report = verify_system("nes", dat, tmp_path / "roms", match_mode=mode)
        assert report.summary == {"unknown": 1}, mode


def test_wrapper_mode_skips_archive_parsing(tmp_path, monkeypatch):
    """`wrapper` mode must not invoke `archives.extract_inner_hash`."""
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    payload = b"inner rom payload" * 200
    zpath = sys_dir / "Mario.zip"
    _make_zip(zpath, "Mario.nes", payload)

    wrapper_bytes = zpath.read_bytes()
    wrapper_sha1 = hashlib.sha1(wrapper_bytes).hexdigest()
    dat = tmp_path / "tosec.dat"
    _write_dat(dat, [("Mario", "Mario.zip", len(wrapper_bytes),
                      "00000000", wrapper_sha1)])

    calls = {"n": 0}

    def boom(_path):
        calls["n"] += 1
        raise AssertionError("wrapper mode must not parse archive contents")

    monkeypatch.setattr(verify_mod.archives, "extract_inner_hash", boom)

    report = verify_system("nes", dat, tmp_path / "roms", match_mode="wrapper")
    assert report.summary == {"good": 1}
    assert calls["n"] == 0


def test_skips_spindoctor_manifests(tmp_path):
    sys_dir = tmp_path / "roms" / "nes"
    sys_dir.mkdir(parents=True)
    (sys_dir / "_spindoctor-misplaced-20240101.json").write_text("{}", encoding="utf-8")
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [])
    report = verify_system("nes", dat, tmp_path / "roms")
    assert report.entries == []


@pytest.mark.parametrize("crc_only", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("archived", [False, True])
def test_hash_aliases_prefer_matching_names(tmp_path, crc_only, reverse, archived):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    payload = b"shared ROM data" * 20
    crc = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
    sha1 = None if crc_only else hashlib.sha1(payload).hexdigest()
    entries = [(name, name + ".nes", len(payload), crc, sha1) for name in ("A", "B")]
    dat = tmp_path / "nes.dat"
    _write_dat(dat, list(reversed(entries)) if reverse else entries)
    for name in ("A", "B"):
        if archived:
            _make_zip(folder / (name + ".zip"), name + ".nes", payload)
        else:
            (folder / (name + ".nes")).write_bytes(payload)
    report = verify_system("nes", dat, tmp_path / "roms", match_mode="inner")
    assert report.summary == {"good": 2}
    assert [entry.expected_name for entry in report.entries] == ["A.nes", "B.nes"]


def test_archive_hash_alias_can_match_wrapper_name(tmp_path):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    payload = b"shared ROM data"
    _make_zip(folder / "A.zip", "unlabeled.bin", payload)
    sha1 = hashlib.sha1(payload).hexdigest()
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [(name, name + ".nes", len(payload), None, sha1)
                     for name in ("A", "B")])
    entry = verify_system("nes", dat, tmp_path / "roms").entries[0]
    assert entry.status == "good"
    assert entry.expected_name == "A.nes"


def _machine_dat(path, sets):
    """A MAME DAT; *sets* is {name: (attributes, {rom name: data, or None for no dump})}."""
    lines = ['<?xml version="1.0"?>', "<datafile>"]
    for name, (attrs, roms) in sets.items():
        lines.append(f'<machine name="{name}"{attrs}>')
        for rom, data in roms.items():
            lines.append(f'<rom name="{rom}" size="4" status="nodump"/>' if data is None else
                         f'<rom name="{rom}" size="{len(data)}" crc="{zlib.crc32(data):08x}" '
                         f'sha1="{hashlib.sha1(data).hexdigest()}"/>')
        lines.append("</machine>")
    path.write_text("\n".join(lines + ["</datafile>"]), encoding="utf-8")


@pytest.mark.parametrize("archive,files,status", [
    ("puck", {"a.1": b"AAAA", "b.2": b"BBBB"}, "good"),
    ("puck", {"a.1": b"AAAA"}, "good"),                                         # split set
    ("puck", {"a.1": b"AAAA", "readme.txt": b"hi", "pal.3": b"????"}, "good"),  # no dump
    ("puck", {"a.1": b"AAAA", "b.2": b"BxBB"}, "bad"),
    ("puck", {"a.1": b"AAAA", "b.2": b"BBBB", "c.3": b"CCCC"}, "good"),         # merged set
    ("puck", {"a.1": b"AAAA", "b.2": b"BBBB", "puckj/c.3": b"CxCC"}, "bad"),
    ("other name", {"a.1": b"AAAA", "b.2": b"BxBB"}, "bad"),
])
def test_mame_set_with_a_corrupt_rom_is_bad(tmp_path, archive, files, status):
    folder = tmp_path / "roms" / "MAME"
    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / f"{archive}.zip", "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    dat = tmp_path / "mame.dat"
    _machine_dat(dat, {
        "puck": ("", {"a.1": b"AAAA", "b.2": b"BBBB", "pal.3": None}),
        "puckj": (' cloneof="puck"', {"b.2": b"BBBB", "c.3": b"CCCC"}),
    })

    entry, = verify_system("MAME", dat, tmp_path / "roms").entries

    assert entry.status == status, entry.detail


@pytest.mark.parametrize("archived", [False, True])
def test_hashless_dat_falls_back_to_size_and_name(tmp_path, archived, monkeypatch):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    payload = b"ROM with no supported DAT hash"
    if archived:
        _make_zip(folder / "Mario.zip", "Mario.nes", payload)
    else:
        (folder / "Mario.nes").write_bytes(payload)

    def unexpected_hash(*args):
        pytest.fail("a hashless wrapper entry should not require hashing")

    monkeypatch.setattr(verify_mod, "_hash_file", unexpected_hash)
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [("Mario", "Mario.nes", len(payload), None, None)])
    entry = verify_system("nes", dat, tmp_path / "roms").entries[0]
    assert entry.status == "good"
    assert entry.expected_name == "Mario.nes"
    assert "content not verified" in entry.detail


@pytest.mark.parametrize("name,size_delta,status", [
    ("Mario.nes", 1, "bad"),
    ("Other.nes", 0, "unknown"),
])
def test_hashless_fallback_requires_size_and_name(tmp_path, name, size_delta, status):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    payload = b"unverified ROM"
    (folder / name).write_bytes(payload)
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [("Mario", "Mario.nes", len(payload) + size_delta, None, None)])
    assert verify_system("nes", dat, tmp_path / "roms").entries[0].status == status


def test_hashless_peer_does_not_hide_named_hash_mismatch(tmp_path):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    (folder / "Mario.nes").write_bytes(b"bad")
    dat = tmp_path / "nes.dat"
    _write_dat(dat, [
        ("Other", "Other.nes", 3, None, None),
        ("Mario", "Mario.nes", 3, None, hashlib.sha1(b"rom").hexdigest()),
    ])
    assert verify_system("nes", dat, tmp_path / "roms").entries[0].status == "bad"


@pytest.mark.parametrize("content,expected", [
    ('clrmamepro (\n\tname "Atari - 7800"\n)\n', "Text DATs"),
    ("", "isn't an XML DAT file"),
    ('<menu><game name="Ace"/></menu>', "doesn't list any ROMs"),
])
def test_a_file_that_is_no_dat_gets_a_message_not_a_traceback(tmp_path, monkeypatch, content, expected):
    from click.testing import CliRunner

    from spindoctor import cli as cli_mod
    from spindoctor.config import Config

    (tmp_path / "roms" / "nes").mkdir(parents=True)
    (tmp_path / "roms" / "nes" / "a.nes").write_bytes(b"x")
    dat = tmp_path / "picked.dat"
    dat.write_text(content, encoding="utf-8")
    folder = CliRunner().invoke(cli_mod.cli, ["verify", "--system", "nes", "--dat", str(tmp_path)])
    assert folder.exit_code == 2 and isinstance(folder.exception, SystemExit)
    monkeypatch.setattr(cli_mod, "_checked_cfg", lambda: Config(roms_dir=str(tmp_path / "roms")))

    result = CliRunner().invoke(cli_mod.cli, ["verify", "--system", "nes", "--dat", str(dat)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert expected in " ".join(result.output.split())
