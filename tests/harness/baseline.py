"""Observe what every GUI button and Console preset really does, as a baseline.

``collect()`` builds two copies of the synthetic cabinet: the GUI works on
one, and every command it sends runs for real (sandboxed, see
``cli_runner``) against a fresh copy of the other. The result is one plain
dict, normalised so it is the same on every machine, that
``tests/gui_baseline.json`` pins:

* per button (``Page / Section / Label``) and Apply state: what happened
  (``command`` / ``validation`` / ``window`` / ``ui`` / ...), the exact
  command lines sent with each one's exit code, the validation message, the
  windows opened and any of their buttons cut off;
* per Console preset: its exit code.

A crash (Python traceback) is never pinned: the test fails on it unless it
is listed in ``known_bugs.py``.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .cabinet import Cabinet, build_cabinet, write_config
from .cli_runner import Run, Sandbox

SYSTEM = "Nintendo Entertainment System"
BASELINE = Path(__file__).resolve().parents[1] / "gui_baseline.json"


def _placeholders(cab: Cabinet) -> Dict[str, str]:
    staging = str(cab.root / "Staging")
    return {
        "<SYSTEM>": SYSTEM, "<GAME>": "Orbit Runner (USA)", "<ROM>": "Orbit Runner (USA)",
        "<NEW_ROM>": "Orbit Runner II (USA)", "<NEW_NAME>": "Orbit Runner II (USA)", "<NAME>": "Example",
        "<PATH>": staging, "<OUTPUT_DIR>": staging, "<SOURCE_DIR>": staging, "<BACKUP_FOLDER>": str(cab.root / "Backups"),
        "<BACKUP_PATH>": str(cab.root / "Backups"), "<MANIFEST>": "latest", "<DAT_PATH>": str(cab.sample_file("dat")),
        "<FILE>": str(cab.sample_file("png")), "<FILENAME>": "Intro One.mp4", "<CATEGORY>": "metadata-cache",
        "<COLOR>": "Red", "<RRGGBB>": "FF0000", "<EMULATOR>": "Nestopia", "<GENRE>": "Action", "<KEY>": "output_dir",
        "<VALUE>": staging, "<N>": "3", "<PCT>": "50", "<POSITION>": "1", "<QUERY>": "Orbit", "<THEME>": "Default",
        "<WINDOW_TITLE>": "Nestopia",
    }


def preset_commands(cab: Cabinet) -> List[Tuple[str, List[str]]]:
    """Every Console preset as (preset text, argv) with placeholders filled."""
    import shlex

    from spindoctor.gui import _CUSTOM_COMMAND_PRESETS, _PRESET_SECTION_HEADER_PREFIX

    values = _placeholders(cab)
    out = []
    for preset in _CUSTOM_COMMAND_PRESETS:
        if preset.startswith(_PRESET_SECTION_HEADER_PREFIX):
            continue
        filled = preset
        for key, value in values.items():
            filled = filled.replace(key, '"{}"'.format(value) if " " in value else value)
        # shlex eats backslashes, so split with forward slashes and give
        # cabinet paths back their native form.
        posix_root = cab.root.as_posix()
        out.append((preset, [str(Path(t)) if t.startswith(posix_root) else t
                             for t in shlex.split(filled.replace("\\", "/"))]))
    return out


class _Normaliser:
    def __init__(self, pairs: List[Tuple[str, str]]):
        # Longest first so a cabinet path wins over the HOME it sits in.
        self.pairs = sorted(pairs, key=lambda p: -len(p[0]))

    def __call__(self, text: str) -> str:
        for raw, token in self.pairs:
            for variant in {raw, raw.replace("\\", "/"), raw.replace("\\", "\\\\")}:
                text = text.replace(variant, token)
        text = re.sub(r"tmp[a-z0-9_]{6,}", "<TMP>", text)
        # One spelling of a path on every platform: forward slashes after a placeholder.
        text = re.sub(r"(<(?:CAB|HOME|CAPTURE|SANDBOX|TEMP)>)([^\s\"']*)",
                      lambda m: m.group(1) + m.group(2).replace("\\\\", "/").replace("\\", "/"), text)
        return text


def _point_config_at(folder: Path):
    """Re-point every loaded SpinDoctor module's copy of the config location.

    Modules copy ``CONFIG_DIR`` / ``CONFIG_FILE`` when imported (``from .config
    import CONFIG_FILE``), so patching ``spindoctor.config`` alone leaves the
    GUI reading whatever HOME was current when it was first imported."""
    import sys

    from spindoctor import config as config_mod

    targets = {"CONFIG_DIR": folder, "CONFIG_FILE": folder / "config.json"}
    changed = []
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "spindoctor" or name.startswith("spindoctor.")):
            continue
        for attr, target in targets.items():
            value = getattr(module, attr, None)
            if isinstance(value, Path) and value.name == target.name:
                changed.append((module, attr, value))
                setattr(module, attr, target)
    config_mod.reset_override_cache()
    return changed


def collect(work: Optional[Path] = None, presets: bool = True, progress=None) -> dict:
    """Press everything, run everything, return the normalised observation."""
    from spindoctor import config as config_mod

    from .gui_driver import GuiDriver

    work = Path(work or tempfile.mkdtemp(prefix="sd-baseline-"))
    tpl_home = work / "template-home"
    gui_home = work / "gui-home"
    template = build_cabinet(work / "template" / "Arcade Cabinet")
    gui_cab = build_cabinet(work / "gui" / "Arcade Cabinet")
    restore = []
    try:
        for home, cab in ((tpl_home, template), (gui_home, gui_cab)):
            restore += _point_config_at(home / ".spindoctor")
            write_config(cab)

        presses = []
        driver = GuiDriver(gui_cab)
        try:
            for apply_on in (False, True):
                driver.app._global_apply_var.set(apply_on)
                for press in driver.press_all(system=SYSTEM, progress=progress):
                    presses.append((apply_on, press))
        finally:
            driver.close()
    finally:
        for module, name, value in reversed(restore):
            setattr(module, name, value)
        config_mod.reset_override_cache()

    box = Sandbox(template.root, tpl_home)
    try:
        to_run, index = [], {}
        for _apply, press in presses:
            for binary, args in press.commands:
                args = [a.replace(str(gui_cab.root), str(template.root)) for a in args]
                key = (binary, tuple(args))
                if key not in index:
                    index[key] = len(to_run)
                    to_run.append(key)
        preset_runs = preset_commands(template) if presets else []
        for _text, argv in preset_runs:
            key = ("spindoctor", tuple(argv))
            if key not in index:
                index[key] = len(to_run)
                to_run.append(key)
        runs = box.run_many([(b, list(a)) for b, a in to_run])

        norm = _Normaliser([
            (str(gui_cab.root), "<CAB>"), (str(template.root), "<CAB>"),
            (str(work / "gui" / "captured"), "<CAPTURE>"), (str(gui_home), "<HOME>"), (str(tpl_home), "<HOME>"),
            (str(box.base), "<SANDBOX>"), (tempfile.gettempdir(), "<TEMP>"),
        ])

        def run_for(binary, args) -> Run:
            args = [a.replace(str(gui_cab.root), str(template.root)) for a in args]
            return runs[index[(binary, tuple(args))]]

        def run_line(run: Run) -> str:
            return norm(run.line.replace(str(run.workdir / template.root.name), str(template.root))
                        .replace(str(run.workdir / "home"), str(tpl_home)))

        crashes: Dict[str, str] = {}
        outputs: Dict[str, str] = {}

        def describe(run: Run) -> dict:
            line = run_line(run)
            if run.crashed or run.exit_code != 0:
                tail = norm(run.output.replace(str(run.workdir / template.root.name), str(template.root))
                            .replace(str(run.workdir / "home"), str(tpl_home)))
                tail = "\n".join(tail.strip().splitlines()[-6:])
                outputs[line] = tail
                if run.crashed:
                    crashes[line] = tail
            return {"run": line, "exit": run.exit_code}

        buttons: Dict[str, dict] = {}
        seen: Dict[Tuple[bool, str], int] = {}
        for apply_on, press in presses:
            n = seen[(apply_on, press.key)] = seen.get((apply_on, press.key), 0) + 1
            key = press.key if n == 1 else "{} #{}".format(press.key, n)
            entry = {"outcome": press.outcome()}
            if press.commands:
                entry["commands"] = [describe(run_for(b, a)) for b, a in press.commands]
            if press.validations:
                entry["validation"] = norm(press.validations[0])
            if press.errors:
                entry["errors"] = [norm(e) for e in press.errors]
            if press.exception:
                entry["exception"] = norm(press.exception.strip().splitlines()[-1])
            if press.windows:
                entry["windows"] = [w.title for w in press.windows]
                clipped = sorted({b for w in press.windows for b in w.clipped})
                if clipped:
                    entry["clipped"] = clipped
            buttons.setdefault(key, {})["apply" if apply_on else "dry"] = entry

        preset_out = {}
        for text, argv in preset_runs:
            preset_out[text] = describe(run_for("spindoctor", argv))
        # "outputs" (the end of each failing command's output) is for
        # failure messages only; the baseline file doesn't keep it.
        return {"buttons": buttons, "presets": preset_out, "crashes": crashes, "outputs": outputs}
    finally:
        box.cleanup()
        if work.name.startswith("sd-baseline-"):
            shutil.rmtree(work, ignore_errors=True)


def environment_note() -> str:
    """Tools that change command outcomes, recorded beside the baseline."""
    return "ffmpeg={}".format("yes" if shutil.which("ffmpeg") else "no")


def main() -> None:  # python -m tests.harness.baseline [--write]
    import json
    import sys
    import time

    t0 = time.monotonic()
    data = collect(progress=None)
    data.pop("outputs", None)
    data["environment"] = environment_note()
    text = json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    if "--write" in sys.argv:
        BASELINE.write_text(text, encoding="utf-8")
        print("wrote", BASELINE)
    else:
        sys.stdout.write(text)
    print("{} buttons, {} presets, {} crashes, {:.0f}s".format(
        len(data["buttons"]), len(data["presets"]), len(data["crashes"]), time.monotonic() - t0), file=sys.stderr)


if __name__ == "__main__":
    if "spindoctor.config" in __import__("sys").modules:
        raise SystemExit("run in a fresh process")
    home = Path(tempfile.mkdtemp(prefix="sd-baseline-home-"))
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    os.environ["HOMEDRIVE"], os.environ["HOMEPATH"] = home.drive, str(home)[len(home.drive):] or os.sep
    main()
