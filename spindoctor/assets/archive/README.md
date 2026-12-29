# Asset Archive

Historical reference material. Files here are **not installed** by SpinDoctor
and are **not shipped** in the pip package (`pyproject.toml` package-data globs use
`assets/*.ext`, which is non-recursive and excludes this subdirectory).

## Emulator modules (reference copies)

These AHK files are historical reference copies of customized RocketLauncher modules,
not evidence of any user's current installation. Example paths correspond to the
[cabinet reference](../../../docs/cabinet-architecture-reference.md).

| File | Cabinet path | Status |
|------|-------------|--------|
| `Phoenix.ahk` | `<rocketlauncher_dir>\Modules\Phoenix\Phoenix.ahk` | Reference for the Atari Jaguar Dump-path rewrite described in the cabinet guide. |

## Superseded media

The old backgrounds, videos and wheel art, plus music identical to the active
copies, were removed from this directory. They remain available in Git history.
Current media lives directly in `spindoctor/assets/`; see
[synthetic wheel media](../../../docs/synthetic-wheel-media.md).
The removed media was already excluded from wheels and Windows EXEs.
