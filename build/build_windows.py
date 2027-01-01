"""Build independent one-file Windows GUI and CLI executables.

Both Windows targets embed their runtime, workers and deployment media.
--modern selects the Python 3.12/PyInstaller 6 output directory, not an
external shared runtime. The default toolchain remains Python 3.8/PyInstaller
5 for Windows 7 SP1. No output-directory cleanup is performed here.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from spindoctor._bundled import media_module  # noqa: E402

DIST = ROOT / "dist"
BUILD = ROOT / "build" / "_pyinstaller"
ICON = ROOT / "spindoctor" / "assets" / "icon.ico"
ASSETS_DIR = ROOT / "spindoctor" / "assets"

# Read by path while SpinDoctor runs, so these are unpacked at every start.
# Everything else in assets is only read through spindoctor/_bundled.py.
UNPACKED_ASSETS = {"icon.ico", "icon.png", "theme_blank.zip"}

# (entry point, executable name, windowed?)
TARGETS = [
    ("spindoctor._runtime:cli_main", "spindoctor-cli", False),
    ("spindoctor.gui:main", "spindoctor", True),
]

_CORE_CLI = [
    "spindoctor", "spindoctor.update_check", "spindoctor._runtime", "spindoctor.cli", "spindoctor.favorites",
    "spindoctor.recent", "spindoctor.playtime", "rich.logging",
    "lxml._elementpath", "lxml.etree", "PIL.Image", "py7zr", "rarfile",
]
HIDDEN_IMPORTS = {
    "spindoctor-cli": _CORE_CLI,
    "spindoctor": _CORE_CLI + ["spindoctor.gui", "tkinterdnd2"],
}



def write_shim(entry: str, name: str) -> Path:
    """Use a distinct shim filename so it cannot shadow the package."""
    module, attr = entry.split(":")
    shim_dir = BUILD / "shims"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / f"_{name.replace('-', '_')}_entry.py"
    shim.write_text(
        "import sys\n"
        f"from {module} import {attr}\n"
        "if __name__ == '__main__':\n"
        f"    sys.exit({attr}() or 0)\n",
        encoding="utf-8",
    )
    return shim


def iter_bundle_assets() -> list[Path]:
    """Only top-level files: never bundle reference subdirectories."""
    if not ASSETS_DIR.exists():
        return []
    return [path for path in sorted(ASSETS_DIR.iterdir()) if path.is_file()]


def write_media_modules(media_dir: Path) -> list[str]:
    """Write each wheel media file as a module and return their names.

    A one-file EXE unpacks every data file at each start, even for --version.
    Modules stay inside the EXE until they're imported.
    """
    media_dir.mkdir(parents=True, exist_ok=True)
    names = []
    for asset in iter_bundle_assets():
        if asset.name in UNPACKED_ASSETS:
            continue
        name = media_module(asset.name)
        if name in names:
            raise SystemExit(f"Two files in {ASSETS_DIR} would both be the module {name}: rename {asset.name}.")
        (media_dir / f"{name}.py").write_text(f"DATA = {asset.read_bytes()!r}\n", encoding="ascii")
        names.append(name)
    return names


def run_pyinstaller(shim: Path, name: str, windowed: bool, *, out_dir: Path = None) -> None:
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
        "--windowed" if windowed else "--console", "--name", name,
        "--paths", str(ROOT), "--distpath", str(out_dir or DIST),
        "--workpath", str(BUILD / "work"), "--specpath", str(BUILD / "specs"),
    ]
    if ICON.exists():
        cmd += ["--icon", str(ICON)]
    for asset in iter_bundle_assets():
        if asset.name in UNPACKED_ASSETS:
            cmd += ["--add-data", f"{asset}{os.pathsep}spindoctor/assets"]
    media_dir = BUILD / "media"
    cmd += ["--paths", str(media_dir)]
    for module in HIDDEN_IMPORTS[name] + write_media_modules(media_dir):
        cmd += ["--hidden-import", module]
    # Test builds only: the harness's guard (tests/harness/frozen_guard_hook.py). Releases never set it.
    hook = os.environ.get("SPINDOCTOR_BUILD_RUNTIME_HOOK", "").strip()
    if hook:
        cmd += ["--runtime-hook", hook]

    cmd.append(str(shim))
    print("$", " ".join(cmd), flush=True)
    subprocess.check_call(cmd)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build independent one-file SpinDoctor GUI and CLI executables.")
    parser.add_argument(
        "--modern", action="store_true",
        help="Use the modern output directory (dist/spindoctor-win10/); still builds one-file EXEs.",
    )

    args = parser.parse_args()
    out_dir = DIST / "spindoctor-win10" if args.modern else DIST
    out_dir.mkdir(parents=True, exist_ok=True)
    for entry, name, windowed in TARGETS:
        run_pyinstaller(write_shim(entry, name), name, windowed, out_dir=out_dir)
    print("\nBuilt independent one-file executables:")
    suffix = ".exe" if sys.platform == "win32" else ""
    for _, name, _ in TARGETS:
        exe = out_dir / f"{name}{suffix}"
        if exe.exists():
            print(f"  {exe} ({exe.stat().st_size / (1024 * 1024):.1f} MiB)")
    print("Each EXE works alone. No sibling executables, runtime or media folders are required.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
