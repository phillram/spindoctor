"""Observe what every GUI button and Console preset really does, as a baseline.

``collect()`` builds two copies of the synthetic cabinet: the GUI works on
one, and every command it sends runs for real (sandboxed, see
``cli_runner``) against a fresh copy of the other. The result is one plain
dict, normalized so it is the same on every machine, that
``tests/gui_baseline.json`` pins:

* per button (``Page / Section / Label``) and Apply state: what happened
  (``command`` / ``validation`` / ``window`` / ``ui`` / ...), the exact
  command lines sent with each one's exit code, the validation message, the
  windows opened and any of their buttons cut off;
* per Console preset: its exit code.

A crash (Python traceback) is never pinned: the test fails on every crash.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .cabinet import Cabinet, build_cabinet, write_config
from .cli_runner import CHAIN, Run, Sandbox, discard

SYSTEM = "Nintendo Entertainment System"
BASELINE = Path(__file__).resolve().parents[1] / "gui_baseline.json"


def _placeholders(cab: Cabinet) -> Dict[str, str]:
    staging = str(cab.root / "Staging")
    system = getattr(cab, "sample_system", SYSTEM)
    game = getattr(cab, "sample_game", "") or "Orbit Runner (USA)"
    return {
        "<SYSTEM>": system, "<GAME>": game, "<ROM>": game,
        "<NEW_ROM>": game + " II", "<NEW_NAME>": game + " II", "<NAME>": "Example",
        "<PATH>": staging, "<OUTPUT_DIR>": staging, "<SOURCE_DIR>": staging, "<BACKUP_FOLDER>": str(cab.root / "Backups"),
        "<BACKUP_PATH>": str(cab.root / "Backups"), "<MANIFEST>": "latest", "<DAT_PATH>": str(cab.sample_file("dat")),
        "<FILE>": str(cab.sample_file("png")), "<FILENAME>": "Intro One.mp4", "<CATEGORY>": "metadata-cache",
        "<COLOR>": "Red", "<RRGGBB>": "FF0000", "<EMULATOR>": "Nestopia", "<GENRE>": "Action", "<KEY>": "output_dir",
        "<VALUE>": staging, "<N>": "3", "<PCT>": "50", "<POSITION>": "1", "<QUERY>": game.split()[0], "<THEME>": "Default",
        "<WINDOW_TITLE>": "Nestopia", "<C1,C2,C3,C4,C5,C6>": "Red,Green,Blue,Yellow,White,Cyan",
        "<SYSTEM1,SYSTEM2>": "{},MAME".format(system), "<STAGING>": staging,
        "<OLD_FOLDER>": str(cab.root), "<NEW_FOLDER>": staging,
    }


# Options whose value is a file SpinDoctor writes: a folder there is refused.
_REPORT_OPTIONS = {"--output", "-o", "--report", "-r", "--export", "--csv", "--json"}


def _cabinet_names(cab: Cabinet) -> Dict[str, str]:
    """Names that exist on *cab*, so a preset reaches its real work instead of
    stopping at "not found"."""
    from spindoctor.lwax_cute import CUTE_THEMES
    from spindoctor.rocketlauncher import _read_system_default_emulator

    names = {"boot_intro": "dolphin", "pc_system": getattr(cab, "sample_system", SYSTEM),
             "theme": CUTE_THEMES[0].name, "lwax_dir": str(cab.root / "Staging"),
             "lwax_file": str(cab.sample_file("png"))}
    try:
        from spindoctor import boot_intros

        from .real_cabinet import RealCabinet, config_for as real_config_for
        from .cabinet import config_for

        cfg = real_config_for(cab) if isinstance(cab, RealCabinet) else config_for(cab)
        ids = sorted(t.setting.id for t in boot_intros.survey(cfg).targets)
        if ids:
            names["boot_intro"] = ids[0]
    except Exception:  # noqa: BLE001 - a cabinet without boot intros keeps the default
        pass
    dbs = cab.hyperspin / "Databases"
    pcs = sorted(d.name for d in dbs.iterdir() if d.is_dir()
                 and _read_system_default_emulator(d.name, cab.rocketlauncher).lower() == "pclauncher") \
        if dbs.is_dir() else []
    if pcs:
        names["pc_system"] = pcs[0]
    from spindoctor.lightgun import guess_demulshooter_target, no_demulshooter_reason

    guns = sorted(d.name for d in dbs.iterdir() if d.is_dir() and guess_demulshooter_target(d.name)
                  and not no_demulshooter_reason(d.name)) if dbs.is_dir() else []
    names["lightgun_system"] = guns[0] if guns else names["pc_system"]
    lwax = sorted(cab.ledblinky.rglob("*.lwax")) if cab.ledblinky.is_dir() else []
    if lwax:
        names["lwax_dir"], names["lwax_file"] = str(lwax[0].parent), str(lwax[0])
    return names


def _value(placeholder: str, preset: str, before: str, nth: int, cab: Cabinet,
           values: Dict[str, str], names: Dict[str, str]) -> str:
    """What *placeholder* stands for in *preset*; *before* is the option in front of it."""
    staging = Path(values["<STAGING>"])
    if placeholder == "<PATH>":
        if before in _REPORT_OPTIONS:
            return str(staging / ("report.json" if before == "--json" else "report.csv"))
        if preset.startswith("media-add"):
            return str(cab.sample_file("png" if "--type wheel" in preset else "video"))
        if preset.startswith("introvideo add"):
            return str(cab.sample_file("video" if nth == 0 else "video2"))
        if preset.startswith("ledblinky lwax flash-check"):
            return names["lwax_dir"]
    if placeholder == "<NAME>":
        if preset.startswith("boot-intros"):
            return names["boot_intro"]
        if preset.startswith("ledblinky colors edit"):
            return "Red"
        if preset.startswith(("install-tools", "uninstall-tools")):
            return "refresh-favorites"
    if placeholder == "<NEW_NAME>" and preset.startswith("ledblinky colors edit"):
        return "Crimson"
    if placeholder == "<THEME>":
        return names["theme"]
    if placeholder == "<SYSTEM>" and preset.startswith("add-pc-system"):
        return names["pc_system"]
    if placeholder == "<SYSTEM>" and preset.startswith("lightgun configure"):
        return names["lightgun_system"]
    if placeholder == "<FILE>" and "lwa" in before:
        return names["lwax_file"]
    return values[placeholder]


_BACKUP = (["backup", "create", "--target", "<STAGING>", "--apply"],
           "<NEWEST:root:Staging/spindoctor-backup-*>")


def _setup_for(preset: str):
    """Setup steps a preset needs (something to restore, undo or compare) and
    what its placeholder becomes once they have run; ``None`` for none."""
    if preset.startswith(("backup info --backup", "backup restore --backup")):
        return [_BACKUP[0]], {"<PATH>": _BACKUP[1]}
    if preset.startswith("diff <BACKUP_FOLDER>"):
        return [_BACKUP[0]], {"<BACKUP_FOLDER>": _BACKUP[1]}
    if preset.startswith("scrub-restore"):
        return ([["scrub", "--stats", "--backup-dir", "<STAGING>/Scrub", "--apply"]],
                {"<BACKUP_PATH>": "<NEWEST:root:Staging/Scrub/scrub-*>"})
    if "--undo <MANIFEST>" in preset and preset.startswith("batch-edit"):
        return ([["batch-edit", "--system", "<SYSTEM>", "--set", "genre=Harness Check", "--apply"]],
                {"<MANIFEST>": "<NEWEST:home:.spindoctor/edits/*.json>"})
    if preset.startswith("migrate --undo latest"):
        return [["migrate", "--target", "<STAGING>/Migrated", "--apply"]], {}
    if preset.startswith("fix-paths --undo latest"):
        return [["fix-paths", "--from", "<OLD_FOLDER>", "--to", "<NEW_FOLDER>", "--apply"]], {}
    return None


def _fill(text: str, cab: Cabinet, values: Dict[str, str], names: Dict[str, str],
          preset: str, fixed: Dict[str, str]) -> List[str]:
    import shlex

    counts: Dict[str, int] = {}

    def sub(m):
        ph = m.group(0)
        if ph in fixed:
            return fixed[ph]
        if ph not in values:
            return ph
        words = text[:m.start()].split()
        before = words[-1] if words else ""
        value = _value(ph, preset, before, counts.get(ph, 0), cab, values, names)
        counts[ph] = counts.get(ph, 0) + 1
        inside_quotes = text[:m.start()].count('"') % 2 == 1
        return '"{}"'.format(value) if " " in value and not inside_quotes else value

    filled = re.sub(r"<[A-Z0-9_,]+>", sub, text)
    # shlex eats backslashes, so split with forward slashes and give
    # cabinet paths back their native form.
    posix_root = cab.root.as_posix()
    return [str(Path(t)) if t.startswith(posix_root) else t for t in shlex.split(filled.replace("\\", "/"))]


def preset_commands(cab: Cabinet) -> List[Tuple[str, List[str]]]:
    """Every Console preset as (preset text, argv) with placeholders filled.

    A preset that needs something made first (a backup, an undo manifest) gets
    an argv of ``[CHAIN, step, ...]``: see ``cli_runner.chain``."""
    from spindoctor.gui import _CUSTOM_COMMAND_PRESETS, _PRESET_SECTION_HEADER_PREFIX

    from .cli_runner import chain

    values = _placeholders(cab)
    names = _cabinet_names(cab)
    out = []
    for preset in _CUSTOM_COMMAND_PRESETS:
        if preset.startswith(_PRESET_SECTION_HEADER_PREFIX):
            continue
        setup = _setup_for(preset)
        if setup is None:
            out.append((preset, _fill(preset, cab, values, names, preset, {})))
            continue
        steps, fixed = setup
        filled = [["spindoctor"] + _fill(" ".join(shlex_quote(a) for a in step), cab, values, names, preset, {})
                  for step in steps]
        filled.append(["spindoctor"] + _fill(preset, cab, values, names, preset, fixed))
        marker, encoded = chain(*filled)
        out.append((preset, [marker] + encoded))
    return out


def _preset_key(argv: List[str]) -> Tuple[str, Tuple[str, ...]]:
    """(binary, args) for the sandbox: a chain runs as one item."""
    from .cli_runner import CHAIN

    if argv and argv[0] == CHAIN:
        return CHAIN, tuple(argv[1:])
    return "spindoctor", tuple(argv)


def shlex_quote(arg: str) -> str:
    return '"{}"'.format(arg) if " " in arg else arg


class _Normalizer:
    def __init__(self, pairs: List[Tuple[str, str]]):
        # Longest first so a cabinet path wins over the HOME it sits in.
        self.pairs = sorted(pairs, key=lambda p: -len(p[0]))

    def __call__(self, text: str) -> str:
        for raw, token in self.pairs:
            for variant in {raw, raw.replace("\\", "/"), raw.replace("\\", "\\\\")}:
                text = text.replace(variant, token)
        text = re.sub(r"tmp[a-z0-9_]{6,}", "<TMP>", text)
        # A copy made by an earlier press, which "Put this copy back" names.
        text = re.sub(r"\.\d{8}_\d{6}(?:_\d+)?\.bak\b", ".<WHEN>.bak", text)
        # Python's own files (tracebacks) and any user profile: never a user name in a baseline.
        for prefix in {sys.base_prefix, sys.prefix, sys.exec_prefix}:
            for variant in {prefix, prefix.replace("\\", "/"), prefix.replace("\\", "\\\\")}:
                text = text.replace(variant, "<PYTHON>")
        text = re.sub(r"([A-Za-z]:(?:\\\\|\\|/)+(?:Users|home)(?:\\\\|\\|/)+)[^\\/\"'\s<>]+",
                      r"\1<USER>", text, flags=re.I)
        # One spelling of a path on every platform: forward slashes after a placeholder.
        # One in double quotes, as a command line has it, can hold spaces.
        text = re.sub(r'(?:(?<=")<(?:CAB|HOME|CAPTURE|SANDBOX|TEMP)>[^"\n]*(?="))'
                      r"|<(?:CAB|HOME|CAPTURE|SANDBOX|TEMP)>[^\s\"']*",
                      lambda m: m.group().replace("\\\\", "/").replace("\\", "/"), text)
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


# Where a preview (Apply changes off) may write: its own reports and SpinDoctor's
# settings folder. Anything else it changes is a preview that isn't one.
# E/spindoctor/ is where the cabinet's own config keeps output, audits and backups.
_PREVIEW_MAY_WRITE = ("Output/", "Staging/", "Temp/", "Backups/", "~/", "E/spindoctor/")


def _summarize_changes(changes: List[str], limit: int = 40) -> List[str]:
    """Long change lists become per-folder counts, so a command that writes
    thousands of files keeps the baseline readable (and still pinned).

    Names that differ only by timestamp are already the same line here; count
    them once, or the total depends on how many seconds the command took."""
    changes = sorted(set(changes))
    if len(changes) <= limit:
        return changes
    counts: Dict[str, int] = {}
    for line in changes:
        kind, path = line.split(" ", 1)
        folder = "/".join(path.split("/")[:4])
        key = "{} {}/".format(kind, folder)
        counts[key] = counts.get(key, 0) + 1
    return ["{} ({} files)".format(k, n) for k, n in sorted(counts.items())]


# At most this many differing commands are run again in new copies (see collect).
RECHECK_LIMIT = 10


def recheck(first: dict, pinned: dict, again) -> Tuple[List[str], Dict[str, List[str]]]:
    """Buttons and presets in *first* that differ from *pinned* run their
    commands again (``again(command indexes)`` returns the entries rebuilt from
    new copies of the cabinet). A rebuilt entry that matches *pinned* replaces
    the first one. Returns the names that matched that way and, for each, how
    its first result differed (``lines_of_change``: cabinet files, private).

    Only entries in both are compared: a new or removed button is a real change.
    More than ``RECHECK_LIMIT`` commands at once is too: nothing runs again."""
    differ = [(kind, k) for kind in ("buttons", "presets") for k, v in first[kind].items()
              if k in pinned.get(kind, {}) and pinned[kind][k] != v]
    commands = sorted({i for kind, key in differ for i in first["commands"].get((kind, key), [])})
    if not commands or len(commands) > RECHECK_LIMIT:
        return [], {}
    second = again(commands)
    matched, first_try = [], {}
    for kind, key in differ:
        if second[kind][key] == pinned[kind][key]:
            first_try[key] = lines_of_change(pinned[kind][key], first[kind][key])
            first[kind][key] = second[kind][key]
            matched.append(key)
    return sorted(matched), first_try

SHARD_ENV = "SPINDOCTOR_CABINET_SHARD"
WORKERS_ENV = "SPINDOCTOR_CABINET_WORKERS"
Part = Optional[Tuple[int, int]]


def shard_from_env() -> Part:
    """``SPINDOCTOR_CABINET_SHARD=i/n``: run only part *i* of *n* (CI runs the
    parts on separate machines at once); ``None`` for everything."""
    raw = os.environ.get(SHARD_ENV, "").strip()
    if not raw:
        return None
    i, n = (int(x) for x in raw.split("/"))
    if not 0 <= i < n:
        raise ValueError("{}={}: need 0 <= i < n".format(SHARD_ENV, raw))
    return i, n


def part_key(key: str) -> str:
    """The name a button or preset is split and timed by: a button's repeats
    (``key #2``) and its press with its section filled in (``key [filled]``) go with it."""
    return re.sub(r"( \[filled\])?( #\d+)?$", "", key)


Plan = Optional[Dict[str, int]]


def shares_backup(key: str) -> bool:
    """A preset that starts by making a backup (``_BACKUP``): these run one after
    another in one part, so all but the first can take a backup already made."""
    setup = _setup_for(key)
    return bool(setup) and setup[0] == [_BACKUP[0]]


def plan_parts(seconds: Dict[str, float], n: int) -> Dict[str, int]:
    """Which of *n* parts each timed button or preset goes in, so the parts
    take about as long: the slowest first, each to the part with the least so far.

    The presets that start with a backup (:func:`shares_backup`) stay together,
    counted as one backup plus each one's own time."""
    group = sorted(k for k in seconds if shares_backup(k))
    items = {k: v for k, v in seconds.items() if k not in group}
    if len(group) > 1:
        backup = min(seconds.get("backup create --target <PATH> --apply", 0.0), min(seconds[k] for k in group))
        items[" ".join(group)] = sum(seconds[k] for k in group) - backup * (len(group) - 1)
    elif group:
        items[group[0]] = seconds[group[0]]
    load = [0.0] * n
    plan = {}
    for key, cost in sorted(items.items(), key=lambda kv: (-kv[1], kv[0])):
        i = min(range(n), key=lambda j: (load[j], j))
        for member in (group if len(group) > 1 and key == " ".join(group) else [key]):
            plan[member] = i
        load[i] += cost
    return plan


def seconds_path() -> Optional[Path]:
    """``seconds.json`` beside the private baseline: how long each button and preset took."""
    from .real_cabinet import checkout

    root = checkout()
    return root / "seconds.json" if root is not None else None


def load_seconds() -> Dict[str, float]:
    import json

    path = seconds_path()
    if path is None or not path.is_file():
        return {}
    return {k: float(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}


def plan_for(part: Part) -> Plan:
    """The real cabinet's split into *part*'s parts by the recorded times, or
    ``None`` (split by name) with no times recorded."""
    if part is None:
        return None
    seconds = load_seconds()
    return plan_parts(seconds, part[1]) if seconds else None


ONLY_ENV = "SPINDOCTOR_CABINET_ONLY"
_ONLY_CACHE: Dict[str, Tuple[str, set]] = {}


def only_from_env() -> Optional[set]:
    """``SPINDOCTOR_CABINET_ONLY=<file>``: run and check only the buttons and
    presets the file names, one per line (``#`` starts a comment), to try a fix
    in minutes instead of a full run. ``None`` (everything) when unset or the
    file doesn't exist."""
    raw = os.environ.get(ONLY_ENV, "").strip()
    if not raw or not Path(raw).is_file():
        return None
    text = Path(raw).read_text(encoding="utf-8")
    if _ONLY_CACHE.get(raw, (None,))[0] != text:
        names = [line.split("#", 1)[0].strip() for line in text.splitlines()]
        _ONLY_CACHE[raw] = (text, {part_key(n) for n in names if n})
    return _ONLY_CACHE[raw][1]


def in_part(key: str, part: Part, plan: Plan = None) -> bool:
    """Whether the button or preset *key* is in *part*: by *plan* (the recorded
    times, :func:`plan_for`) when it has the key, else by a hash of its name,
    so each always lands in the same part. With :func:`only_from_env`, only
    the keys it names are in any part."""
    only = only_from_env()
    key = part_key(key)
    if only is not None and key not in only:
        return False
    if part is None:
        return True
    if plan is not None and key in plan:
        return plan[key] == part[0]
    return zlib.crc32(key.encode("utf-8")) % part[1] == part[0]


def restrict(data: dict, part: Part, plan: Plan = None) -> dict:
    """*data* (a baseline) cut down to what *part* runs."""
    if part is None and only_from_env() is None:
        return data
    out = dict(data)
    out["buttons"] = {k: v for k, v in data.get("buttons", {}).items() if in_part(k, part, plan)}
    out["presets"] = {k: v for k, v in data.get("presets", {}).items() if in_part(k, part, plan)}
    out["preview_writes"] = {k: v for k, v in data.get("preview_writes", {}).items() if in_part(k, part, plan)}
    runs = {cmd["run"] for states in out["buttons"].values() for entry in states.values()
            for cmd in entry.get("commands", [])}
    runs |= {entry["run"] for entry in out["presets"].values()}
    out["damaged_files"] = {k: v for k, v in data.get("damaged_files", {}).items() if k in runs}
    return out


# Top-level folders as the harness names them (never the cabinet's own names).
_AREAS = ("Arcade", "E", "Staging", "Output", "Backups", "Temp")


def _changes_by_area(entry: dict) -> dict:
    """{(state, kind, area): [change lines]} for a button or preset entry, with
    (state, "exit", codes), (state, "outcome", outcome) and (state, "run", "")
    holding what isn't a change. For :func:`shape_of_change`; nothing here is printed."""
    out: dict = {}
    states = entry.items() if "changes" not in entry and "run" not in entry else [("", entry)]
    for state, value in states:
        if not isinstance(value, dict):
            continue
        commands = value.get("commands", [value] if "run" in value else [])
        out[(state, "exit", ",".join(str(c.get("exit")) for c in commands))] = []
        out[(state, "outcome", value.get("outcome", ""))] = []
        out[(state, "run", "")] = [c.get("run", "") for c in commands]
        for cmd in commands:
            for line in cmd.get("changes", []):
                kind, _, path = line.partition(" ")
                head = path.split("/", 1)[0]
                area = "~" if path.startswith("~/") else head if head in _AREAS else "other"
                out.setdefault((state, kind, area), []).append(line)
    return out


def _files(lines: List[str]) -> int:
    return sum(int(m.group(1)) if m else 1 for m in (re.search(r" \((\d+) files\)$", l) for l in lines))


def _how_lines_differ(was: List[str], now: List[str]) -> str:
    """What sets two lists of lines apart, without showing them."""
    only_was = sorted(set(was) - set(now))
    only_now = sorted(set(now) - set(was))
    if not only_was and not only_now:
        return "the same lines in another order" if was != now else ""
    def same(f):
        return sorted(map(f, only_was)) == sorted(map(f, only_now))
    if not only_was or not only_now:
        why = "lines missing" if only_was else "lines added"
    elif same(str.lower):
        why = "letter case only"
    elif same(lambda l: re.sub(r" \(\d+ files\)$", "", l)):
        why = "how many files per folder"
    elif same(lambda l: re.sub(r"\d+", "#", l)):
        why = "digits only (dates, numbers)"
    elif same(lambda l: l.replace("\\", "/")):
        why = "slashes only"
    elif same(lambda l: re.sub(r"[^/]+", "x", l)):
        why = "names (same depths)"
    else:
        why = "names and depths"
    depth = sorted({l.count("/") for l in only_was + only_now})
    return "{} only in the baseline, {} only now: {} (depth {})".format(
        len(only_was), len(only_now), why, ",".join(map(str, depth)))


def shape_of_change(old: dict, new: dict) -> list:
    """How a changed button or preset differs, in counts and kinds of
    difference only (never a name): safe for a public log."""
    a, b = _changes_by_area(old), _changes_by_area(new)
    lines = []
    for key in sorted(set(a) | set(b)):
        state, kind, area = key
        where = "[{}] ".format(state) if state else ""
        if kind in ("exit", "outcome"):
            if (key in a) != (key in b):
                lines.append("{}{} {}: {}".format(where, kind, area or "-", "baseline" if key in a else "now"))
            continue
        was, now = a.get(key, []), b.get(key, [])
        if was == now:
            continue
        if kind == "run":
            lines.append("{}command line: {}".format(where, _how_lines_differ(was, now)))
            continue
        how = _how_lines_differ(was, now)
        lines.append("{}{} {}: {} files in {} lines, now {} in {}{}".format(
            where, kind, area, _files(was), len(was), _files(now), len(now), "; " + how if how else ""))
    for field in sorted(set(old) | set(new)):  # anything else in a preset entry
        if field not in ("changes", "exit", "run", "dry", "apply") and old.get(field) != new.get(field):
            lines.append("{} differs".format(field))
    return lines or ["no difference found in changes, exit codes or command lines"]


def lines_of_change(old: dict, new: dict) -> List[str]:
    """The lines that set a changed button or preset apart: ``- `` only in the
    baseline, ``+ `` only now. Names cabinet files: never for a public log."""
    import json

    def flat(entry: dict) -> List[str]:
        out = []
        for (state, kind, area), lines in _changes_by_area(entry).items():
            tag = "[{}] ".format(state) if state else ""
            if kind in ("exit", "outcome"):
                out.append("{}{} {}".format(tag, kind, area))
            elif kind == "run":
                out += ["{}run {}".format(tag, line) for line in lines]
            else:
                out += [tag + line for line in lines]
        states = entry.items() if "changes" not in entry and "run" not in entry else [("", entry)]
        for state, value in states:
            tag = "[{}] ".format(state) if state else ""
            for field, item in sorted(value.items()) if isinstance(value, dict) else ():
                if field not in ("commands", "outcome", "changes", "exit", "run"):
                    out.append("{}{}: {}".format(tag, field, json.dumps(item, ensure_ascii=False, sort_keys=True)))
        return out

    a, b = flat(old), flat(new)
    return (["- " + line for line in sorted(set(a) - set(b))]
            + ["+ " + line for line in sorted(set(b) - set(a))])


def collect(work: Optional[Path] = None, presets: bool = True, progress=None, real: bool = False,
            part: Part = None, plan: Plan = None, pinned: Optional[dict] = None) -> dict:
    """Press everything, run everything, return the normalized observation.

    With *real*, the cabinet is the owner's (``real_cabinet``), each command's
    file changes are recorded, and previews that change the cabinet are listed
    under ``preview_writes``. With *part*, only that part's buttons and presets
    run (:func:`in_part`, split by *plan* when given); every button is still
    pressed, as a button can depend on what the ones before it left.

    ``seconds`` says how long each button and preset took and ``phases`` how
    long each step did (names and times only, safe for a public log).

    With *pinned* (the baseline), a button or preset whose result differs runs
    its commands again, each in a new copy of the cabinet. If that matches the
    baseline, the first result was the test's own doing (something left in a
    reused copy), not SpinDoctor's: the match is kept and the name listed under
    ``rechecked``. SpinDoctor does the same thing every time, so a real change
    differs again and is reported. The GUI press itself isn't repeated."""
    import time

    from spindoctor import config as config_mod

    from .gui_driver import GuiDriver

    if work is None and real:
        from .real_cabinet import new_workdir
        work = new_workdir("sd-baseline-")
    work = Path(work or tempfile.mkdtemp(prefix="sd-baseline-"))
    started = time.monotonic()
    tpl_home = work / "template-home"
    gui_home = work / "gui-home"
    if real:
        from . import real_cabinet

        template = real_cabinet.materialize(work / "template" / "Cabinet")
        gui_cab = real_cabinet.materialize(work / "gui" / "Cabinet")
        configure = real_cabinet.write_config
    else:
        template = build_cabinet(work / "template" / "Arcade Cabinet")
        gui_cab = build_cabinet(work / "gui" / "Arcade Cabinet")
        configure = write_config
    phases = {"copy the cabinet": time.monotonic() - started}
    system = getattr(template, "sample_system", SYSTEM)
    restore = []
    try:
        for home, cab in ((tpl_home, template), (gui_home, gui_cab)):
            restore += _point_config_at(home / ".spindoctor")
            configure(cab)

        presses = []
        started = time.monotonic()
        driver = GuiDriver(gui_cab)
        try:
            for apply_on in (False, True):
                driver.app._global_apply_var.set(apply_on)
                # Every part presses every button (a press depends on the ones before it)
                # and runs only its own buttons' commands.
                for press in driver.press_all(system=system, progress=progress):
                    presses.append((apply_on, press))
        finally:
            driver.close()
        phases["press the buttons"] = time.monotonic() - started
    finally:
        for module, name, value in reversed(restore):
            setattr(module, name, value)
        config_mod.reset_override_cache()

    if real:
        from .real_cabinet import RevertingSandbox, normalize_change, normalize_damage

        # SPINDOCTOR_CABINET_WORKERS: more cabinet copies at once on a machine with the cores and disk.
        workers = int(os.environ.get(WORKERS_ENV) or max(2, min(6, (os.cpu_count() or 4) - 1)))
        box = RevertingSandbox(template.root, tpl_home, workers=workers)
    else:
        box = Sandbox(template.root, tpl_home)
    try:
        to_run, index = [], {}
        gui_to_template = [(str(gui_cab.root), str(template.root))]
        if getattr(gui_cab, "e_dir", None) and getattr(template, "e_dir", None):
            gui_to_template.insert(0, (str(gui_cab.e_dir), str(template.e_dir)))

        def to_template(arg: str) -> str:
            for gui_path, template_path in gui_to_template:
                arg = arg.replace(gui_path, template_path)
            return arg

        presses = [(apply_on, press) for apply_on, press in presses if in_part(press.key, part, plan)]
        for _apply, press in presses:
            for binary, args in press.commands:
                args = [to_template(a) for a in args]
                key = (binary, tuple(args))
                if key not in index:
                    index[key] = len(to_run)
                    to_run.append(key)
        preset_runs = [(text, argv) for text, argv in (preset_commands(template) if presets else [])
                       if in_part(text, part, plan)]
        for _text, argv in preset_runs:
            key = _preset_key(argv)
            if key not in index:
                index[key] = len(to_run)
                to_run.append(key)
        # Slowest first (by the recorded times), so a long one doesn't start last.
        known = load_seconds() if real else {}
        cost = [0.0] * len(to_run)
        for _apply, press in presses:
            for binary, args in press.commands:
                i = index[(binary, tuple(to_template(a) for a in args))]
                cost[i] = max(cost[i], known.get(part_key(press.key), 0.0))
        for text, argv in preset_runs:
            i = index[_preset_key(argv)]
            cost[i] = max(cost[i], known.get(text, 0.0))
        order = sorted(range(len(to_run)), key=lambda i: -cost[i])
        started = time.monotonic()
        # The presets that start with a backup go one after another on a worker of
        # their own, so each after the first takes the backup the one before made.
        from .real_cabinet import backup_setup

        shared = [i for i in order if real and to_run[i][0] == CHAIN and backup_setup(to_run[i][1])]
        if len(shared) > 1:
            from concurrent.futures import ThreadPoolExecutor

            rest = [i for i in order if i not in set(shared)]
            with ThreadPoolExecutor(max_workers=1) as one:
                in_turn = one.submit(box.run_many, [(to_run[i][0], list(to_run[i][1])) for i in shared], workers=1)
                ran_rest = box.run_many([(to_run[i][0], list(to_run[i][1])) for i in rest],
                                        workers=max(1, box.workers - 1)) if rest else []
                by_index = dict(zip(shared, in_turn.result()))
            by_index.update(zip(rest, ran_rest))
            ran = [by_index[i] for i in order]
        else:
            ran = box.run_many([(to_run[i][0], list(to_run[i][1])) for i in order])
        phases["run the commands"] = time.monotonic() - started
        if getattr(box, "backups_made", 0) or getattr(box, "backups_reused", 0):
            sys.stderr.write("[harness] backups for the backup presets: {} made, {} reused\n".format(
                box.backups_made, box.backups_reused))
        if getattr(box, "slot_seconds", None):
            phases["of which copying the cabinet per worker"] = sum(box.slot_seconds) / max(1, box.workers)
        runs: List[Run] = [None] * len(to_run)  # type: ignore[list-item]
        for i, run in zip(order, ran):
            runs[i] = run

        # A cabinet's E:\ on another drive reads as <CAB>/E, as when it sits inside the copy.
        edrives = [(str(c.e_dir), "<CAB>\\E") for c in (gui_cab, template) if getattr(c, "e_dir", None)]
        norm = _Normalizer(edrives + [
            (str(gui_cab.root), "<CAB>"), (str(template.root), "<CAB>"),
            (str(work / "gui" / "captured"), "<CAPTURE>"), (str(gui_home), "<HOME>"), (str(tpl_home), "<HOME>"),
            (str(box.base), "<SANDBOX>"), (tempfile.gettempdir(), "<TEMP>"),
        ])

        def command_index(binary, args) -> int:
            return index[(binary, tuple(to_template(a) for a in args))]

        def run_for(binary, args) -> Run:
            return runs[command_index(binary, args)]

        def unrelocate(run: Run, text: str) -> str:
            """A run's paths as template paths: its cabinet copy, HOME and E: copy."""
            for slot_path, template_path in getattr(run, "unrelocate", []):
                text = text.replace(slot_path, template_path)
            return (text.replace(str(run.workdir / template.root.name), str(template.root))
                    .replace(str(run.workdir / "home"), str(tpl_home)))

        def run_line(run: Run) -> str:
            return norm(unrelocate(run, run.line))

        def build(chosen: List[Run]) -> dict:
            """The entries for *chosen* runs (one per command, as *runs*)."""

            def pick(binary, args) -> Run:
                return chosen[command_index(binary, args)]

            crashes: Dict[str, str] = {}
            outputs: Dict[str, str] = {}
            damaged: Dict[str, List[str]] = {}

            def describe(run: Run) -> dict:
                line = run_line(run)
                entry = {"run": line, "exit": run.exit_code}
                if real:
                    changes = [normalize_change(k, r) for k, r in getattr(run, "changes", [])
                               if not r.startswith(("~/.spindoctor/logs", "~/.spindoctor/spindoctor-path.txt"))]
                    entry["changes"] = _summarize_changes(changes)
                    broken = sorted({normalize_damage(d) for d in getattr(run, "damaged", [])})
                    if broken:
                        damaged[line] = broken
                if run.crashed or run.exit_code != 0:
                    tail = norm(unrelocate(run, run.output))
                    tail = "\n".join(tail.strip().splitlines()[-6:])
                    outputs[line] = tail
                    if run.crashed:
                        crashes[line] = tail
                return entry

            preview_writes: Dict[str, List[str]] = {}
            commands_of: Dict[Tuple[str, str], List[int]] = {}  # (kind, key) -> its commands
            buttons: Dict[str, dict] = {}
            seen: Dict[Tuple[bool, str], int] = {}
            for apply_on, press in presses:
                n = seen[(apply_on, press.key)] = seen.get((apply_on, press.key), 0) + 1
                key = press.key if n == 1 else "{} #{}".format(press.key, n)
                entry = {"outcome": press.outcome()}
                if press.filled:
                    entry["filled"] = [norm(f) for f in press.filled]
                if press.commands:
                    commands_of.setdefault(("buttons", key), []).extend(command_index(b, a) for b, a in press.commands)
                    entry["commands"] = [describe(pick(b, a)) for b, a in press.commands]
                    if real and not apply_on:
                        wrote = [c for cmd in entry["commands"] for c in cmd.get("changes", [])
                                 if not c.split(" ", 1)[1].startswith(_PREVIEW_MAY_WRITE)]
                        if wrote:
                            preview_writes[key] = wrote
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
                commands_of[("presets", text)] = [command_index(*_preset_key(argv))]
                preset_out[text] = describe(pick(*_preset_key(argv)))
            return {"buttons": buttons, "presets": preset_out, "crashes": crashes, "outputs": outputs,
                    "preview_writes": preview_writes, "damaged": damaged,
                    "commands": commands_of}

        first = build(runs)
        rechecked: List[str] = []
        first_try: Dict[str, List[str]] = {}
        if pinned is not None and real:
            def again_in_new_copies(commands: List[int]) -> dict:
                from concurrent.futures import ThreadPoolExecutor

                started = time.monotonic()
                retried = list(runs)
                with ThreadPoolExecutor(max_workers=max(1, box.workers)) as pool:
                    fresh = list(pool.map(lambda i: box.run(to_run[i][0], list(to_run[i][1]), fresh=True), commands))
                for i, run in zip(commands, fresh):
                    retried[i] = run
                phases["run differing commands again in new copies"] = time.monotonic() - started
                return build(retried)

            rechecked, first_try = recheck(first, pinned, again_in_new_copies)
        buttons, preset_out = first["buttons"], first["presets"]
        crashes, outputs = first["crashes"], first["outputs"]
        preview_writes, damaged = first["preview_writes"], first["damaged"]
        # How long each took: its commands, putting the cabinet back included.
        seconds: Dict[str, float] = {}
        for _apply, press in presses:
            key = part_key(press.key)
            seconds[key] = seconds.get(key, 0.0) + sum(run_for(b, a).seconds for b, a in press.commands)
        for text, argv in preset_runs:
            seconds[text] = seconds.get(text, 0.0) + run_for(*_preset_key(argv)).seconds
        # "outputs" (the end of each failing command's output) is for
        # failure messages only; the baseline file doesn't keep it.
        name = "part {}/{}".format(part[0], part[1]) if part is not None else "whole"
        result = {"buttons": buttons, "presets": preset_out, "crashes": crashes, "outputs": outputs,
                  "seconds": {k: round(v, 1) for k, v in seconds.items()},
                  "phases": {name: {k: round(v, 1) for k, v in phases.items()}}}
        if real:
            result["preview_writes"] = preview_writes
            result["damaged_files"] = damaged
        if pinned is not None:
            result["rechecked"] = sorted(rechecked)
            result["first_try"] = first_try
        return result
    finally:
        box.cleanup()
        for cab in (template, gui_cab):
            if getattr(cab, "e_dir", None):  # E: copies on the other drive
                discard(cab.e_dir.parent)
        if work.name.startswith("sd-baseline-"):
            discard(work)


def environment_note() -> str:
    """Tools that change command outcomes, recorded beside the baseline."""
    return "ffmpeg={}".format("yes" if shutil.which("ffmpeg") else "no")


def merge_parts(parts: List[dict]) -> dict:
    """One observation from the observations of every part (:func:`in_part`)."""
    out: dict = {}
    for data in parts:
        for key, value in data.items():
            if isinstance(value, dict):
                out.setdefault(key, {}).update(value)
            else:
                out[key] = value
    return out


def _collect_in_parts(n: int, real: bool) -> dict:
    """Run the *n* parts as separate processes at once and merge them. Each
    process checks and puts back its own cabinet copies, which one process
    can't do for many copies at a time."""
    import json
    import subprocess

    total = int(os.environ.get(WORKERS_ENV) or max(2, min(6, (os.cpu_count() or 4) - 1)))
    folder = Path(tempfile.mkdtemp(prefix="sd-baseline-parts-"))
    try:
        procs = []
        for i in range(n):
            env = dict(os.environ, **{SHARD_ENV: "{}/{}".format(i, n), WORKERS_ENV: str(max(1, total // n))})
            out = folder / "part{}.json".format(i)
            cmd = [sys.executable, "-m", "tests.harness.baseline", "--json-out", str(out)] + (["--real"] if real else [])
            procs.append((subprocess.Popen(cmd, env=env, cwd=str(Path(__file__).resolve().parents[2])), out))
        failed = [i for i, (proc, _out) in enumerate(procs) if proc.wait() != 0]
        if failed:
            raise SystemExit("parts {} of {} failed".format(failed, n))
        return merge_parts([json.loads(out.read_text(encoding="utf-8")) for _proc, out in procs])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def baseline_text(data: dict) -> Tuple[str, Dict[str, float], dict]:
    """*data* (an observation) as ``baseline.json`` text, plus the ``seconds``
    and ``phases`` it held, which the baseline file doesn't keep."""
    import json

    data = dict(data)
    data.pop("outputs", None)
    seconds, phases = data.pop("seconds", {}), data.pop("phases", {})
    data.setdefault("environment", environment_note())
    return json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", seconds, phases


def merge_into(folder: Path, files: List[Path]) -> dict:
    """``baseline.json`` and ``seconds.json`` in *folder* from every part's
    ``--json-out`` file: CI regenerates the baseline this way, each part on its
    own machine. Refuses an incomplete set (a part missing)."""
    import json

    parts = [json.loads(Path(f).read_text(encoding="utf-8")) for f in files]
    names = sorted(name for data in parts for name in data.get("phases", {}))
    found = [tuple(int(x) for x in name[len("part "):].split("/")) for name in names if name.startswith("part ")]
    sizes = {n for _i, n in found}
    complete = len(sizes) == 1 and sorted(i for i, _n in found) == list(range(next(iter(sizes))))
    if names != ["whole"] and (not complete or len(found) != len(names)):
        raise SystemExit("need every part's file once, got: {}".format(", ".join(names) or "none"))
    data = merge_parts(parts)
    text, seconds, _phases = baseline_text(data)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "baseline.json").write_text(text, encoding="utf-8")
    (folder / "seconds.json").write_text(
        json.dumps(seconds, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def write_seconds(seconds: Dict[str, float]) -> Path:
    """``seconds.json`` beside the private baseline, which :func:`plan_for` splits the parts by."""
    import json

    target = seconds_path()
    if target is None:
        raise SystemExit("set SPINDOCTOR_CABINET to the private cabinet checkout")
    target.write_text(json.dumps(seconds, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def main() -> None:  # python -m tests.harness.baseline [--real] [--write] [--parts N] [--json-out FILE]
    #                       | --seconds-from FILE... | --merge-into FOLDER FILE...
    import json
    import sys
    import time

    t0 = time.monotonic()
    if "--seconds-from" in sys.argv:
        # The test's SPINDOCTOR_HARNESS_TIMINGS files from CI (or --json-out files).
        seconds: Dict[str, float] = {}
        for arg in sys.argv[sys.argv.index("--seconds-from") + 1:]:
            seconds.update(json.loads(Path(arg).read_text(encoding="utf-8")).get("seconds", {}))
        print("wrote", write_seconds(seconds))
        return
    if "--merge-into" in sys.argv:
        i = sys.argv.index("--merge-into")
        data = merge_into(Path(sys.argv[i + 1]), [Path(a) for a in sys.argv[i + 2:]])
        print("{} buttons, {} presets, {} crashes".format(len(data["buttons"]), len(data["presets"]), len(data["crashes"])))
        return
    os.environ.setdefault("SPINDOCTOR_HARNESS_PROGRESS", "1")  # say how far along it is (parts inherit it)
    real = "--real" in sys.argv
    parts = int(sys.argv[sys.argv.index("--parts") + 1]) if "--parts" in sys.argv else 1
    if shard_from_env() is not None and ("--write" in sys.argv or parts > 1):
        raise SystemExit("unset {}: the baseline holds every button and preset".format(SHARD_ENV))
    if only_from_env() is not None and ("--write" in sys.argv or "--json-out" in sys.argv):
        raise SystemExit("unset {}: the baseline holds every button and preset".format(ONLY_ENV))
    part = shard_from_env()
    data = (_collect_in_parts(parts, real) if parts > 1
            else collect(progress=None, real=real, part=part, plan=plan_for(part) if real else None))
    if "--json-out" in sys.argv:  # one part (for _collect_in_parts, or CI's rebaseline): everything it observed
        data["environment"] = environment_note()
        Path(sys.argv[sys.argv.index("--json-out") + 1]).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return
    text, seconds, phases = baseline_text(data)
    if "--write" in sys.argv:
        target = BASELINE
        if real:
            from .real_cabinet import baseline_path

            target = baseline_path()
        target.write_text(text, encoding="utf-8")
        print("wrote", target)
        if real:
            print("wrote", write_seconds(seconds))
    else:
        sys.stdout.write(text)
    print("{} buttons, {} presets, {} crashes, {:.0f}s".format(
        len(data["buttons"]), len(data["presets"]), len(data["crashes"]), time.monotonic() - t0), file=sys.stderr)
    for name, steps in sorted(phases.items()):
        print("  {}: {}".format(name, ", ".join("{} {:.0f}s".format(k, v) for k, v in steps.items())), file=sys.stderr)


if __name__ == "__main__":
    if "spindoctor.config" in __import__("sys").modules:
        raise SystemExit("run in a fresh process")
    home = Path(tempfile.mkdtemp(prefix="sd-baseline-home-"))
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    os.environ["HOMEDRIVE"], os.environ["HOMEPATH"] = home.drive, str(home)[len(home.drive):] or os.sep
    try:
        main()
    finally:
        shutil.rmtree(home, ignore_errors=True)
