"""``curate`` goes by ``(v1.1)`` tags as well as ``(Rev 1)`` and ``(Rev A)`` ones."""
from __future__ import annotations

import pytest

from spindoctor.config import Config, save_config
from spindoctor.curate import curate_system


@pytest.mark.parametrize("names, latest, oldest", [
    # the names are the real cabinet's
    (("FF IX (USA).nes", "FF IX (USA) (v1.1).nes"), "FF IX (USA) (v1.1).nes", "FF IX (USA).nes"),
    (("Taisen (USA) (v1.5).nes", "Taisen (USA) (v1.6).nes"), "Taisen (USA) (v1.6).nes", "Taisen (USA) (v1.5).nes"),
    (("Game (USA) (v1.2).nes", "Game (USA) (v1.10).nes"), "Game (USA) (v1.10).nes", "Game (USA) (v1.2).nes"),
    (("Game (USA) (v1.0a).nes", "Game (USA) (v1.0b).nes"), "Game (USA) (v1.0b).nes", "Game (USA) (v1.0a).nes"),
    (("Game (USA) (Rev A).nes", "Game (USA) (Rev B).nes"), "Game (USA) (Rev B).nes", "Game (USA) (Rev A).nes"),
    (("Game (USA) (Rev B).nes", "Game (USA) (Rev 1).nes"), "Game (USA) (Rev 1).nes", "Game (USA) (Rev B).nes"),
    (("Game (USA) (Rev 1.1).nes", "Game (USA) (Rev 1.2).nes"),
     "Game (USA) (Rev 1.2).nes", "Game (USA) (Rev 1.1).nes"),
    (("Game (USA) (Rev 9).nes", "Game (USA) (Rev 10).nes"), "Game (USA) (Rev 10).nes", "Game (USA) (Rev 9).nes"),
    (("Game (USA) (Revision 1).nes", "Game (USA) (Revision 2).nes"),
     "Game (USA) (Revision 2).nes", "Game (USA) (Revision 1).nes"),
    # the region still comes first
    (("Game (USA).nes", "Game (Japan) (v1.1).nes"), "Game (USA).nes", "Game (USA).nes"),
])
def test_version_tags_follow_the_revision_choice(isolated_config, tmp_path, names, latest, oldest):
    folder = tmp_path / "roms" / "nes"
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).write_text("x", encoding="utf-8")
    cfg = Config(roms_dir=str(tmp_path / "roms"))
    save_config(cfg)
    for want, prefer_latest in ((latest, True), (oldest, False)):
        group, = curate_system("nes", cfg, ["USA", "Japan"], prefer_revision_latest=prefer_latest)
        assert group.keep.name == want
