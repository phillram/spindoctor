# Windows builds

Each release has four zips: GUI/CLI for Win7 and Win10. Each contains one
independent EXE with runtime, workers and deployment media:

| EXE | Entry point |
|---|---|
| `spindoctor.exe` | `spindoctor.gui:main`, windowed |
| `spindoctor-cli.exe` | `spindoctor._runtime:cli_main`, console |

Both dispatch embedded workers via `--run-tool`. No shared runtime directory
or helper EXEs are required.

## Build and smoke-test

Use Windows and the matching interpreter/toolchain:

```text
python -m pip install --require-hashes --only-binary :all: -r build/lock-win7.txt
python -m pip install --no-deps --no-build-isolation -e .
python build/build_windows.py
python build/smoke_standalone.py dist
```

Win7: Python 3.8.10/PyInstaller 5.13.2, output `dist/`.
Modern: Python 3.12/PyInstaller 6.x, install `build/lock-win10.txt`, build with
`--modern`, smoke-test `dist/spindoctor-win10`. The modern bootloader requires Windows 8.1+.
Do not change Win7 pins without validation on Win7 SP1.

The driver generates shims and invokes one-file PyInstaller per target.
Only top-level active assets are bundled, never `assets/archive`.
A one-file EXE unpacks its data files at every start, so only `UNPACKED_ASSETS`
are data files. Each other asset becomes a Python module, which stays inside the
EXE: read it through `spindoctor/_bundled.py`, never by its path.
Inspect `TARGETS`, `HIDDEN_IMPORTS` and `iter_bundle_assets` when adding workers
or assets. Do not assume a successful Python-source test validates bundling.

The smoke harness copies each EXE alone into an isolated folder with stripped
PATH and checks worker dispatch, exit codes, media, BAT waiting, GUI readiness
and worker cleanup using bounded waits.
It also prints how long each EXE takes to start and how much a start unpacks.

## Lock files

`lock-win7.txt` and `lock-win10.txt` pin every package in the EXEs, with its
hash, so a release contains what CI tested and nothing newer. They don't update
themselves. Refresh them before a release, after changing a dependency in
`pyproject.toml` or `requirements-build*.txt`, and when the `pip-audit (released
EXEs)` check fails. With [uv](https://docs.astral.sh/uv/), on any system:

```text
uv pip compile --upgrade --python-version 3.8 --python-platform windows --extra all --generate-hashes --allow-unsafe --only-binary :all: pyproject.toml build/requirements-build.txt -o build/lock-win7.txt
uv pip compile --upgrade --python-version 3.12 --python-platform windows --extra all --generate-hashes --allow-unsafe --only-binary :all: pyproject.toml build/requirements-build-modern.txt -o build/lock-win10.txt
```

The Win7 packages have known vulnerabilities with no fix for Python 3.8, so that
check only reports them.

## Assets

Toolkit logos are committed `assets/toolkit_<key>.png` files. On Windows with
Pillow and Impact installed, regenerate a helper logo using:

```text
python build/make_toolkit_art.py --only <key>
```

Replace `<key>` with the helper key. `tests/test_toolkit_wheel_art.py` verifies
coverage. Runtime users need neither the drawing font nor Pillow for these logos.

Toolkit videos are committed too: `assets/toolkit_<key>.mp4` for each wheel helper
and `assets/video_Toolkit.mp4` for the main menu. A replacement must be H.264 Main
profile, level 4.0 at most, without B-frames, with AAC sound and `+faststart`;
`tests/test_toolkit_videos.py` checks that and that every wheel helper has one.

## Release

The tag-triggered `release.yml` builds/smokes both toolchains, packages separate
GUI/CLI zips, combines SHA-256 sums and publishes after both succeed. Only the
publish job, which installs nothing, may write to the repository and sign the
build provenance.
`package_windows.py` and `extract_changelog.py` are the packaging/note sources.

Before tagging: update version metadata and the dated CHANGELOG section, verify
`python build/extract_changelog.py vX.Y.Z`, review CI, then follow the project's
release process. A `v`-prefixed tag publishes externally; do not use it as a
local test or bypass failing checks.
