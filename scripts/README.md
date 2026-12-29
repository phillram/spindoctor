# Scripts

Developer tools. Run from a checkout with dependencies installed.

| Script | Purpose |
|---|---|
| `capture_gui_screenshots.py` | Actual GUI pages using isolated synthetic data |
| `generate_command_reference.py` | Compact Click-derived command index; `--check` detects drift |
| `check_changelog_unreleased.py` | One unreleased changelog section, no hard-wrapped entries |
| `gen_rom_extensions.py` | Regenerate `spindoctor/_rom_extensions_esde.py` from ES-DE's `es_systems.xml` and `LICENSE` |
| `gen_theme_zips.py`, `make_icon.py` | Developer asset generation |

```text
python scripts/generate_command_reference.py --check
```

Wheel refresh `.bat` files come from `install-tools`, which points them at your
installation ([helper setup](../docs/standalone-tools.md)). The LED pattern
library comes from `spindoctor ledblinky lwax batch`.

Screenshot requirements and privacy boundaries:
[GUI screenshot maintenance](../docs/gui.md#refreshing-screenshots).
