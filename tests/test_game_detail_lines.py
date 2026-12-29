"""``inspect`` and ``audit --detailed`` print each game as aligned lines."""
from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

from rich.console import Console

from spindoctor import cli as cli_mod
from spindoctor.config import MEDIA_TYPES
from spindoctor.fileinfo import FileDetail, GameFileReport


def _report(tmp_path: Path) -> GameFileReport:
    media = {t: FileDetail(path=tmp_path / "Media" / t / "Contra [b].png", media_type=t) for t in MEDIA_TYPES}
    media["wheel"] = FileDetail(path=tmp_path / "Media" / "wheel" / "Contra [b].png", media_type="wheel",
                                exists=True, size_bytes=12_600, extension=".png", width=400, height=175,
                                modified=datetime(2026, 1, 2, 10, 30))
    media["video"].placeholder = True
    rom = FileDetail(path=tmp_path / "roms" / "Contra [b].nes", media_type="rom", exists=True,
                     size_bytes=131_072, extension=".nes", modified=datetime(2025, 5, 6, 7, 8))
    return GameFileReport(game_name="Contra [b]", system_name="NES", db_description="Contra",
                          db_year="1988", db_manufacturer="Konami", rom=rom, media=media)


def _printed(monkeypatch, report, **kw) -> list[str]:
    buf = io.StringIO()
    monkeypatch.setattr(cli_mod, "console", Console(file=buf, width=60, color_system=None))
    cli_mod._print_game_detail(report, **kw)
    return buf.getvalue().splitlines()


def test_each_file_is_one_line_with_its_details(tmp_path, monkeypatch):
    lines = _printed(monkeypatch, _report(tmp_path))
    assert lines[0] == "Contra [b]  NES"  # square brackets are names, not markup
    assert lines[1] == "  Contra · Year 1988 · Publisher Konami"
    assert lines[2].startswith("  On disk ") and "Media 1/" in lines[2] and f"Missing {len(MEDIA_TYPES) - 1}" in lines[2]
    rom = next(line for line in lines if line.startswith("  ROM "))
    for part in ("✓", ".nes", "2025-05-06 07:08", str(tmp_path / "roms" / "Contra [b].nes")):
        assert part in rom
    wheel = next(line for line in lines if line.startswith("  wheel "))
    assert "400×175" in wheel and ".png" in wheel and wheel.endswith(str(tmp_path / "Media" / "wheel" / "Contra [b].png"))
    video = next(line for line in lines if line.startswith("  video "))
    assert "✗" in video and "missing" in video and video.endswith("(only a SpinDoctor placeholder)")
    # One line per file, never wrapped, however narrow the console: paths line up.
    assert len(lines) == 3 + 1 + len(MEDIA_TYPES)
    assert len({line.index(str(tmp_path)) for line in lines[3:]}) == 1


def test_no_path_shows_file_names(tmp_path, monkeypatch):
    lines = _printed(monkeypatch, _report(tmp_path), verbose_path=False)
    assert str(tmp_path) not in "\n".join(lines)
    assert next(line for line in lines if line.startswith("  ROM ")).endswith("Contra [b].nes")


def test_no_database_entry_and_no_rom(tmp_path, monkeypatch):
    report = GameFileReport(game_name="Lost", system_name="NES")
    lines = _printed(monkeypatch, report)
    assert lines[1] == "  (no database entry)"
    rom = next(line for line in lines if line.startswith("  ROM "))
    assert "✗" in rom and "missing" in rom and rom.endswith("—")
